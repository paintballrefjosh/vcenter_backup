"""
A daily email about the last day's backups. Alerts only report problems, so if
the whole application stops, nothing comes. Then the missing summary shows it.
"""
import asyncio
import re
from datetime import datetime, time, timedelta, timezone
from typing import List, Optional, Tuple
from zoneinfo import ZoneInfo

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import AsyncSessionLocal
from app.models.backup import BackupJob, JobStatus, JobType, VMBackupAssignment
from app.models.settings import AlertConfig, AlertType, BackupTarget, GeneralSetting, Notification
from app.services.alerts import notify, resolve, send_email
from app.services.backup import CANCELLED_MESSAGE
from app.services.schedule import _utc, get_timezone
from app.services.storage import storage_service

ON_KEY = "daily_summary"
TIME_KEY = "daily_summary_time"
DEFAULT_TIME = time(8, 0)
SENT_KEY = "_daily_summary_sent"  # the day of the last one; not shown in the settings
RETRY_AFTER = timedelta(minutes=30)
DAY = timedelta(hours=24)


def parse_time(value: Optional[str]) -> Optional[time]:
    """'8:00' or '08:00'. None if unreadable."""
    match = re.fullmatch(r"(\d{1,2}):(\d{2})", (value or "").strip())
    if not match or int(match[1]) > 23 or int(match[2]) > 59:
        return None
    return time(int(match[1]), int(match[2]))


def _size(n: float) -> str:
    for unit in ("bytes", "KB", "MB", "GB"):
        if n < 1000:
            return f"{n:.0f} {unit}" if n >= 100 or unit in ("bytes", "KB") else f"{n:.1f} {unit}"
        n /= 1000
    return f"{n:.1f} TB"


def _count(n: int, thing: str) -> str:
    return f"{n} {thing}{'' if n == 1 else 's'}"


def _when(value: Optional[datetime], tz: ZoneInfo) -> str:
    if not value:
        return "never"
    local = _utc(value).astimezone(tz)
    return f"{local:%a %b} {local.day}, {local.hour % 12 or 12}:{local:%M %p}"


def _length(job: BackupJob) -> str:
    minutes = round((_utc(job.end_time) - _utc(job.start_time)).total_seconds() / 60) if job.start_time else 0
    return f"{minutes // 60} h {minutes % 60} min" if minutes >= 60 else f"{max(1, minutes)} min"


async def build(db: AsyncSession, now: datetime) -> Tuple[str, str]:
    """Subject and text."""
    from app.routers.dashboard import vm_health

    tz = await get_timezone(db)
    since = (now - DAY).replace(tzinfo=None)
    vms = sorted(await vm_health(None, db), key=lambda v: v["vm_name"].lower())
    names = {v["vm_id"] for v in vms}
    late = [v for v in vms if v["is_overdue"]]
    jobs = (await db.execute(select(BackupJob).where(
        BackupJob.end_time >= since, BackupJob.type != JobType.restore,
        BackupJob.status.in_([JobStatus.success, JobStatus.failed])).order_by(BackupJob.id))).scalars().all()
    done = [j for j in jobs if j.status == JobStatus.success]
    failed = [j for j in jobs if j.status == JobStatus.failed and j.error_message != CANCELLED_MESSAGE]
    fine = len({v["vm_id"] for v in vms} - {v["vm_id"] for v in late})
    problems = (await db.execute(select(Notification).where(Notification.key.is_not(None))
                                 .order_by(Notification.id))).scalars().all()
    targets = await asyncio.get_running_loop().run_in_executor(
        None, lambda rows: [(t, storage_service._target_to_read(t)) for t in rows],
        (await db.execute(select(BackupTarget).order_by(BackupTarget.id))).scalars().all())

    lines: List[str] = []

    def section(title: str) -> None:
        lines.extend(["", title, "-" * len(title)])

    if late:
        section("No recent backup")
        for v in late:
            last = datetime.fromisoformat(v["last_backup_time"]) if v["last_backup_time"] else None
            lines.append(f"{v['vm_name']}: last good backup {_when(last, tz)}")
            latest = v["latest_job"]
            if latest and latest["status"] == JobStatus.failed and latest["error_message"]:
                lines.append(f"    {latest['error_message'].splitlines()[0][:200]}")
    if problems:
        section("Open problems")
        lines.extend(f"{p.title} (since {_when(p.created_at, tz)})" if p.count == 1 else
                     f"{p.title} ({p.count} times, last {_when(p.created_at, tz)})" for p in problems)

    section("Last 24 hours")
    copied = sum(j.size_bytes or 0 for j in done)
    lines.append(f"{_count(len(done), 'backup')} finished, {_size(copied)} copied" if done else "No backup finished")
    if failed:
        lines.append(f"{_count(len(failed), 'backup')} failed: "
                     + ", ".join(sorted({j.vm_name for j in failed})))
    for j in sorted(done, key=lambda j: j.vm_name.lower()):
        kind = "full" if j.type == JobType.full else "changes"
        gone = "" if j.vm_id in names else ", no longer in a group"
        lines.append(f"  {j.vm_name}: {_when(j.end_time, tz)}, {kind}, "
                     f"{_size(j.size_bytes or 0)} in {_length(j)}{gone}")

    test = (await db.execute(select(VMBackupAssignment).where(
        VMBackupAssignment.restore_test_ok.is_not(None))
        .order_by(VMBackupAssignment.restore_tested_at.desc()).limit(1))).scalar_one_or_none()
    if test:
        section("Last restore test")
        lines.append(f"{test.vm_name}: {'passed' if test.restore_test_ok else 'FAILED'}, "
                     f"{_when(test.restore_tested_at, tz)}")
        lines.append(f"    {test.restore_test_text}")

    section("Storage")
    for row, t in targets:
        if t.validation_error:
            lines.append(f"{t.name}: not available ({t.validation_error})")
        elif t.total_bytes:
            lines.append(f"{t.name}: {t.utilization_percent:.0f}% of {_size(t.total_bytes)} used")
        else:
            lines.append(f"{t.name}: free space unknown")
        if row.app_backup_at:
            lines.append(f"    Copy of the application's own database: {_when(row.app_backup_at, tz)}")
    if not targets:
        lines.append("No backup target is set up")

    total = len(names)
    if late:
        title = f"Backups: {_count(len({v['vm_id'] for v in late}), 'VM')} without a recent backup"
        first = f"{fine} of {_count(total, 'VM')} have a recent backup."
    elif problems or failed:
        title = "Backups: all VMs backed up, with problems"
        first = f"All {total} VMs have a recent backup, but there were problems."
    elif not total:
        title = first = "Backups: no VMs are set up"
    else:
        title = f"Backups OK: all {_count(total, 'VM')}"
        first = f"All {_count(total, 'VM')} have a recent backup."
    lines.insert(0, first)
    lines.extend(["", "If this daily email stops coming, check that vCenter Backup Manager is running.",
                  f"Times are in {tz.key}. Turn this email off or change its time under Settings > General."])
    return title, "\n".join(lines) + "\n"


class DailySummary:
    def __init__(self):
        self._retry_at: Optional[datetime] = None

    async def run_once(self, now: Optional[datetime] = None) -> None:
        now = now or datetime.now(timezone.utc)
        if self._retry_at and now < self._retry_at:
            return
        async with AsyncSessionLocal() as db:
            rows = {s.key: s for s in (await db.execute(select(GeneralSetting).where(
                GeneralSetting.key.in_([ON_KEY, TIME_KEY, SENT_KEY, "smtp_host"])))).scalars()}
            on = ON_KEY in rows and rows[ON_KEY].value != "false"
            at = (parse_time(rows[TIME_KEY].value) if TIME_KEY in rows else None) or DEFAULT_TIME
            host = rows["smtp_host"].value if "smtp_host" in rows else None
            alerts = (await db.execute(select(AlertConfig).where(
                AlertConfig.enabled.is_(True)))).scalars().all()
            to = list(dict.fromkeys(
                a.strip() for c in alerts for a in (c.email_recipients or "").split(",") if a.strip()))
            local = now.astimezone(await get_timezone(db))
            today = local.date().isoformat()
            sent = rows.get(SENT_KEY)
            if not on or not host or not to:
                if sent:
                    await db.delete(sent)
                    await db.commit()
                return
            if not sent:
                # Newly turned on: begin with the next one, not in the middle of a day
                begin = local.date() if local.time() < at else local.date() + DAY
                db.add(GeneralSetting(key=SENT_KEY, value=(begin - DAY).isoformat()))
                await db.commit()
                return
            if sent.value >= today or local.time() < at:
                return
            title, body = await build(db, now)
            error = await send_email(db, ", ".join(to), title, body)
            if not error:
                sent.value = today
                await db.commit()
        if error:
            self._retry_at = now + RETRY_AFTER
            print(f"Daily summary not sent: {error}")
            await notify(AlertType.backup_failed, "Daily summary not sent",
                         f"{error}. It is tried again every 30 minutes.", key="daily-summary", level="warning")
        else:
            self._retry_at = None
            await resolve("daily-summary")

    async def run(self) -> None:
        while True:
            await asyncio.sleep(60)
            try:
                await self.run_once()
            except Exception as e:
                print(f"Daily summary error: {e}")


daily_summary = DailySummary()
