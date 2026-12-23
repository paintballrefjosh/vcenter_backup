import asyncio
from contextlib import asynccontextmanager
from datetime import datetime, timedelta
from typing import Dict
from fastapi import FastAPI
from sqlalchemy import select
from app.config import settings
from app.database import init_db, AsyncSessionLocal
from app.models.user import User
from app.models.backup import BackupJob, BackupGroup, VMBackupAssignment, JobStatus, JobType
from app.models.settings import AlertConfig, AlertType, GeneralSetting
from app.services.alerts import notify, resolve
from app.services.auth import get_password_hash
from app.services.vcenter import vcenter_service
from app.services.backup import CANCELLED_MESSAGE, PARTIAL_RESTORE_MESSAGE, backup_service
from app.services.storage import storage_service
from app.websockets.manager import dashboard_manager, backup_manager
from app.routers import auth, dashboard, backups, admin, notifications, users

class ConditionTracker:
    """Reports a problem once it has been seen on two polls in a row, and when it ends."""
    def __init__(self):
        self._seen: Dict[str, int] = {}

    async def update(self, key: str, bad: bool, alert_type: AlertType,
                     title: str, body: str, resolved: str) -> None:
        if bad:
            self._seen[key] = self._seen.get(key, 0) + 1
            if self._seen[key] == 2:
                await notify(alert_type, title, body, key=key)
        elif self._seen.get(key) != 0:  # was bad, or first look since a restart
            self._seen[key] = 0
            await resolve(key, alert_type, resolved, "The problem reported earlier is over.")


async def check_conditions(tracker: ConditionTracker, db, connections, targets) -> None:
    for c in connections:
        await tracker.update(
            f"vcenter:{c.id}", c.status != "connected", AlertType.vcenter_disconnected,
            f"vCenter unreachable: {c.name}",
            f"Can't connect to {c.host}. Backups of its VMs will fail until this is fixed.",
            f"vCenter reachable again: {c.name}")

    config = (await db.execute(
        select(AlertConfig).where(AlertConfig.type == AlertType.storage_warning)
    )).scalar_one_or_none()
    limit = config.threshold_percent if config else 80.0
    for t in targets:
        await tracker.update(
            f"target:{t.id}", bool(t.validation_error), AlertType.storage_warning,
            f"Backup target unavailable: {t.name}",
            f"{t.validation_error}. Backups to it will fail until this is fixed.",
            f"Backup target available again: {t.name}")
        # Between the two limits nothing changes, so it can't flap
        used = t.utilization_percent
        if t.total_bytes and (used >= limit or used < limit - 5):
            await tracker.update(
                f"storage:{t.id}", used >= limit, AlertType.storage_warning,
                f"Storage almost full: {t.name}",
                f"{used:.0f}% used, {(t.total_bytes - t.used_bytes) / 1024 ** 4:.1f} TB free.",
                f"Storage has space again: {t.name}")


async def create_default_admin():
    """Create default admin user if no users exist."""
    async with AsyncSessionLocal() as db:
        result = await db.execute(select(User))
        existing = result.scalars().first()
        if not existing:
            admin_user = User(
                username="admin",
                email="admin@localhost",
                hashed_password=get_password_hash("admin"),
                is_active=True,
                is_admin=True,
            )
            db.add(admin_user)
            await db.commit()
            print("Default admin user created (username: admin, password: admin)")


async def background_poller():
    """
    Periodically:
      1. Poll all vCenter servers for connection status and VM inventory.
      2. Validate all backup targets (write/read/delete test file) and update
         their is_active / validation_error status in the database.
      3. Broadcast the refreshed dashboard payload to all connected clients.
    """
    conditions = ConditionTracker()
    while True:
        await asyncio.sleep(settings.VCENTER_POLL_INTERVAL)
        try:
            async with AsyncSessionLocal() as db:
                connections = await vcenter_service.get_all_connections(db)
                overview = await backup_service.get_jobs_overview(db)
                # Validate targets and persist results before broadcasting
                targets = await storage_service.check_and_update_all_targets(db)

                await check_conditions(conditions, db, connections, targets)

                bandwidth = backup_service.get_bandwidth_metrics()
                await dashboard_manager.broadcast(
                    "dashboard_update",
                    {
                        "overview": overview.model_dump(mode="json"),
                        "vcenter_connections": [c.model_dump(mode="json") for c in connections],
                        "storage": [t.model_dump(mode="json") for t in targets],
                        "bandwidth": bandwidth,
                    }
                )
        except Exception as e:
            print(f"Background poller error: {e}")


async def _run_job(job_id: int):
    try:
        async with AsyncSessionLocal() as db:
            result = await db.execute(select(BackupJob).where(BackupJob.id == job_id))
            job = result.scalar_one_or_none()
            is_restore = job and job.type == JobType.restore
        async with AsyncSessionLocal() as db:
            if is_restore:
                await backup_service.execute_restore(db, job_id)
            else:
                await backup_service.execute_job(db, job_id)
        async with AsyncSessionLocal() as db:
            overview = await backup_service.get_jobs_overview(db)
        await backup_manager.broadcast(
            "backup_status",
            {"overview": overview.model_dump(mode="json")},
        )
    except Exception as e:
        print(f"Job executor error for job {job_id}: {e}")


async def start_pending_jobs(running: Dict[int, asyncio.Task]) -> None:
    """
    Start pending jobs while there are free slots, without waiting for any to
    finish: a copy can take many hours and must not hold up other VMs.
    """
    for job_id in [i for i, task in running.items() if task.done()]:
        del running[job_id]

    async with AsyncSessionLocal() as db:
        setting_result = await db.execute(
            select(GeneralSetting).where(GeneralSetting.key == "max_concurrent_jobs")
        )
        setting = setting_result.scalar_one_or_none()
        max_concurrent = int(setting.value) if setting and setting.value else 2
        # Counts stopped jobs too, until their copy has really ended.
        slots = max_concurrent - len(running)
        if slots <= 0:
            return
        result = await db.execute(
            select(BackupJob.id)
            .where(BackupJob.status == JobStatus.pending, BackupJob.id.not_in(list(running)))
            .order_by(BackupJob.created_at.asc(), BackupJob.id.asc())
            .limit(slots)
        )
        for job_id in result.scalars().all():
            running[job_id] = asyncio.create_task(_run_job(job_id))


async def job_executor():
    """
    Pick up pending BackupJobs and execute them concurrently up to
    the max_concurrent_jobs general setting (default 2).
    """
    running: Dict[int, asyncio.Task] = {}
    try:
        while True:
            await asyncio.sleep(10)
            try:
                await start_pending_jobs(running)
            except Exception as e:
                print(f"Job executor loop error: {e}")
    finally:
        for task in running.values():
            task.cancel()


async def backup_scheduler():
    """
    Every minute, check every VM assignment against its group's schedule and
    create a pending BackupJob when one is due.

    Rules (per VM+group):
    - Skip if a pending or running job already exists for this VM.
    - If no successful backup exists at all → schedule a full backup.
    - If full_backup_enabled and last full backup is older than full_freq_days → schedule full.
    - Otherwise if last successful backup (any non-restore type) is older than
      incremental_freq_hours → schedule incremental.
    """
    while True:
        await asyncio.sleep(60)
        try:
            async with AsyncSessionLocal() as db:
                assignments_result = await db.execute(select(VMBackupAssignment))
                assignments = assignments_result.scalars().all()

                new_jobs = []
                for assignment in assignments:
                    group_result = await db.execute(
                        select(BackupGroup).where(BackupGroup.id == assignment.group_id)
                    )
                    group = group_result.scalar_one_or_none()
                    if not group:
                        continue

                    # Skip if there is already a pending or running job for this VM
                    active_result = await db.execute(
                        select(BackupJob.id).where(
                            BackupJob.vm_id == assignment.vm_id,
                            BackupJob.status.in_([JobStatus.pending, JobStatus.running]),
                        ).limit(1)
                    )
                    if active_result.scalar_one_or_none() is not None:
                        continue

                    now = datetime.utcnow()  # naive UTC — matches what MariaDB returns

                    # Failure backoff: if this VM+group's most recent job failed
                    # recently, hold off. Without this, a persistent failure
                    # (e.g. destination unreachable) re-queues every cycle and
                    # floods backup_jobs with failed rows.
                    last_job_result = await db.execute(
                        select(BackupJob).where(
                            BackupJob.vm_id == assignment.vm_id,
                            BackupJob.group_id == assignment.group_id,
                            BackupJob.type != JobType.restore,
                        ).order_by(BackupJob.created_at.desc()).limit(1)
                    )
                    last_job = last_job_result.scalar_one_or_none()
                    if last_job is not None and last_job.status == JobStatus.failed:
                        failed_at = last_job.end_time or last_job.created_at
                        if failed_at is not None:
                            if failed_at.tzinfo is not None:
                                failed_at = failed_at.replace(tzinfo=None)
                            cooldown = timedelta(minutes=settings.FAILED_RETRY_COOLDOWN_MINUTES)
                            if now - failed_at < cooldown:
                                continue

                    def _age_hours(dt) -> float:
                        """Hours since dt, treating naive datetimes as UTC."""
                        if dt is None:
                            return float('inf')
                        if dt.tzinfo is not None:
                            dt = dt.replace(tzinfo=None)
                        return (now - dt).total_seconds() / 3600

                    # Last successful full backup for this VM+group
                    last_full_result = await db.execute(
                        select(BackupJob).where(
                            BackupJob.vm_id == assignment.vm_id,
                            BackupJob.group_id == assignment.group_id,
                            BackupJob.status == JobStatus.success,
                            BackupJob.type == JobType.full,
                        ).order_by(BackupJob.end_time.desc()).limit(1)
                    )
                    last_full = last_full_result.scalar_one_or_none()

                    # Last successful backup of any type (excluding restore)
                    last_any_result = await db.execute(
                        select(BackupJob).where(
                            BackupJob.vm_id == assignment.vm_id,
                            BackupJob.group_id == assignment.group_id,
                            BackupJob.status == JobStatus.success,
                            BackupJob.type != JobType.restore,
                        ).order_by(BackupJob.end_time.desc()).limit(1)
                    )
                    last_any = last_any_result.scalar_one_or_none()

                    job_type = None

                    if last_any is None:
                        # No successful backup ever — start with a full
                        job_type = JobType.full
                    elif group.full_backup_enabled:
                        if last_full is None:
                            # Full backups are enabled but none exist yet
                            job_type = JobType.full
                        elif _age_hours(last_full.end_time) >= group.full_freq_days * 24:
                            job_type = JobType.full

                    if job_type is None:
                        if _age_hours(last_any.end_time) >= group.incremental_freq_hours:
                            job_type = JobType.incremental

                    if job_type:
                        new_job = BackupJob(
                            group_id=assignment.group_id,
                            vm_name=assignment.vm_name,
                            vm_id=assignment.vm_id,
                            vcenter_id=assignment.vcenter_id,
                            status=JobStatus.pending,
                            type=job_type,
                        )
                        db.add(new_job)
                        new_jobs.append(f"{job_type.value}:{assignment.vm_name}")

                if new_jobs:
                    await db.commit()
                    print(f"Backup scheduler queued: {', '.join(new_jobs)}")

                # Enforce retention for every assignment regardless of whether a new job was queued
                for assignment in assignments:
                    if assignment.group_id:
                        try:
                            await backup_service.enforce_retention(db, assignment.group_id, assignment.vm_id)
                        except Exception as re:
                            print(f"Retention error for {assignment.vm_name}: {re}")

        except Exception as e:
            print(f"Backup scheduler error: {e}")


async def reset_stuck_jobs():
    """Reset any jobs left in 'running' state from a previous container run."""
    async with AsyncSessionLocal() as db:
        result = await db.execute(
            select(BackupJob).where(BackupJob.status == JobStatus.running)
        )
        stuck = result.scalars().all()
        for job in stuck:
            if job.stop_requested:
                # It was being stopped, so it must not start again
                job.status = JobStatus.failed
                job.end_time = datetime.utcnow()
                job.progress_message = None
                job.error_message = CANCELLED_MESSAGE
                if job.type == JobType.restore:
                    # No telling how far it got
                    job.error_message += f" | {PARTIAL_RESTORE_MESSAGE}"
                else:
                    try:
                        await backup_service.delete_job_files(db, job.id)
                    except Exception as e:
                        print(f"Could not delete partial files of job {job.id}: {e}")
                continue
            job.status = JobStatus.pending
            job.progress_message = None
            print(f"Reset stuck running job {job.id} ({job.vm_name}) → pending")
        if stuck:
            await db.commit()


@asynccontextmanager
async def lifespan(app: FastAPI):
    # Startup
    await init_db()
    await create_default_admin()
    await reset_stuck_jobs()
    poller_task = asyncio.create_task(background_poller())
    executor_task = asyncio.create_task(job_executor())
    scheduler_task = asyncio.create_task(backup_scheduler())
    yield
    # Shutdown
    poller_task.cancel()
    executor_task.cancel()
    scheduler_task.cancel()
    for task in (poller_task, executor_task, scheduler_task):
        try:
            await task
        except asyncio.CancelledError:
            pass


app = FastAPI(
    title="vCenter Backup Manager",
    description="Comprehensive vCenter backup management API",
    version="1.0.0",
    lifespan=lifespan,
)

app.include_router(auth.router)
app.include_router(dashboard.router)
app.include_router(backups.router)
app.include_router(admin.router)
app.include_router(users.router)
app.include_router(notifications.router)


@app.get("/health")
async def health():
    return {"status": "ok"}
