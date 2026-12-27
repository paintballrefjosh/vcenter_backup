import json
import os
import re
import shutil
import subprocess
import time
from typing import List, Optional
from collections import Counter
from datetime import datetime, timezone
import asyncio
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select, func, delete, update
from app.database import AsyncSessionLocal
from app.models.backup import BackupJob, BackupGroup, VMBackupAssignment, JobStatus, JobType
from app.models.vcenter import VCenterServer
from app.models.settings import AlertType, BackupTarget, TargetType
from app.schemas.backup import BackupOverview, BackupJobRead, TriggerBackupRequest
from app.services.storage import (
    _smb_connect, decrypt_value, _ssh_connect, _sftp_rm_recursive,
)
from app.services import transfer
from app.services.alerts import notify, resolve

try:
    from pyVmomi import vim
    PYVMOMI_AVAILABLE = True
except ImportError:
    PYVMOMI_AVAILABLE = False


# 1 MB block of zeros used for sparse-write detection
_ZERO_1MB = bytes(1024 * 1024)


def _compact_file_sync(filepath: str) -> int:
    """
    Punch holes over zero-filled 1 MB regions to convert a regular file into
    a sparse file without changing its logical content or size.

    Strategy:
      1. Try `fallocate --dig-holes` (util-linux) — fastest, kernel does the work.
      2. Fall back to Python fcntl.fallocate with FALLOC_FL_PUNCH_HOLE.

    Returns approximate bytes freed (block-count delta × 512).
    """
    try:
        blocks_before = os.stat(filepath).st_blocks
    except OSError:
        return 0

    # --- strategy 1: fallocate --dig-holes -----------------------------------
    try:
        r = subprocess.run(
            ['fallocate', '--dig-holes', filepath],
            capture_output=True, timeout=600,
        )
        if r.returncode == 0:
            return max(0, (blocks_before - os.stat(filepath).st_blocks) * 512)
    except (FileNotFoundError, subprocess.TimeoutExpired):
        pass

    # --- strategy 2: Python fcntl.fallocate (PUNCH_HOLE) ---------------------
    try:
        import fcntl
        _PUNCH = 0x02 | 0x01  # FALLOC_FL_PUNCH_HOLE | FALLOC_FL_KEEP_SIZE
        with open(filepath, 'r+b') as f:
            pos = 0
            while True:
                chunk = f.read(1024 * 1024)
                if not chunk:
                    break
                if chunk == _ZERO_1MB[:len(chunk)]:
                    try:
                        fcntl.fallocate(f.fileno(), _PUNCH, pos, len(chunk))
                    except OSError:
                        pass
                pos += len(chunk)
        return max(0, (blocks_before - os.stat(filepath).st_blocks) * 512)
    except Exception:
        return 0


class JobCancelled(Exception):
    """The job was stopped while it was running."""


CANCELLED_MESSAGE = "Cancelled by user"
PARTIAL_RESTORE_MESSAGE = (
    "The VM's disks are only partly restored. It has been left powered "
    "off: do not start it. Retry this restore to finish.")


class ProgressTracker:
    """Thread-safe-enough byte counter shared between executor threads and the async loop."""
    __slots__ = ("bytes_done", "total_bytes", "linked_bytes", "should_stop")

    def __init__(self, total_bytes: int = 0, should_stop=lambda: False):
        self.should_stop = should_stop
        self.bytes_done: int = 0
        self.total_bytes: int = total_bytes
        self.linked_bytes: int = 0  # reused from the previous backup, not copied

    def check(self) -> None:
        """Called by the copy for every block, so that Stop ends it quickly."""
        if self.should_stop():
            raise JobCancelled()


# ── pyVmomi synchronous helpers (called via run_in_executor) ──────────────────

def _wait_for_task(task, timeout_seconds: int = 600, poll_interval: float = 2.0):
    """Poll a vim.Task until it reaches success or error state."""
    elapsed = 0.0
    while elapsed < timeout_seconds:
        state = task.info.state
        if str(state) == "success":
            return
        if str(state) == "error":
            raise Exception(f"Task failed: {task.info.error.msg if task.info.error else 'unknown error'}")
        time.sleep(poll_interval)
        elapsed += poll_interval
    raise Exception(f"Task timed out after {timeout_seconds} seconds")


def _find_vm_by_id(si, vm_id: str):
    """Find a VM by UUID or moId."""
    content = si.RetrieveContent()
    container = content.viewManager.CreateContainerView(
        content.rootFolder, [vim.VirtualMachine], True
    )
    found = None
    for vm in container.view:
        try:
            cfg = vm.summary.config
            if cfg.uuid == vm_id or str(vm._moId) == vm_id:
                found = vm
                break
        except Exception:
            continue
    container.Destroy()
    return found


def _power_off_vm(vm):
    """Power off a VM if it is not already powered off."""
    if str(vm.runtime.powerState) == 'poweredOff':
        return
    task = vm.PowerOff()
    _wait_for_task(task)


def _power_on_vm(vm):
    """Power on a VM if it is not already running."""
    if str(vm.runtime.powerState) == 'poweredOn':
        return
    _wait_for_task(vm.PowerOn(), timeout_seconds=300)


def _take_snapshot(vm, snapshot_name: str):
    """
    Create a snapshot and wait for completion.
    Attempts a quiesced snapshot first (requires VMware Tools + guest support).
    Falls back to a crash-consistent snapshot if quiescing fails, which is
    safe for most workloads and always works regardless of guest OS state.

    With some Windows guests a quiesced snapshot is writable: VSS changes it
    after it was taken, and those changes are in a second delta. Its disks
    can't be copied as plain files, so it is replaced by a crash-consistent one.
    """
    def crash_consistent():
        _wait_for_task(vm.CreateSnapshot_Task(
            name=snapshot_name,
            description="vcbackup automated (crash-consistent)",
            memory=False,
            quiesce=False,
        ))

    # The VM isn't running on a snapshot, so this is what has to be frozen
    before = {d.descriptor for d in transfer.get_snapshot_disks(vm)}
    try:
        task = vm.CreateSnapshot_Task(
            name=snapshot_name,
            description="vcbackup automated",
            memory=False,
            quiesce=True,
        )
        _wait_for_task(task)
    except Exception as e:
        err = str(e).lower()
        if 'quiesce' in err or 'quiescing' in err or 'vmware tools' in err or 'freeze' in err:
            crash_consistent()
            return
        raise

    _, frozen = _snapshot_disks(vm, snapshot_name)
    if {d.descriptor for d in frozen} != before:
        print(f"{vm.name}: replacing the writable (VSS) snapshot with a crash-consistent one")
        _remove_snapshot_by_name(vm, snapshot_name)
        crash_consistent()


# Merging a snapshot that grew during a long copy can take hours.
_SNAPSHOT_REMOVE_TIMEOUT = 6 * 3600


def _snapshot_disks(vm, snapshot_name: str) -> tuple:
    """Return (snapshot moRef, its disks) for the named snapshot."""
    def search(tree):
        for snap in tree:
            if snap.name == snapshot_name:
                return snap.snapshot
            found = search(snap.childSnapshotList)
            if found:
                return found
        return None

    ref = search(vm.snapshot.rootSnapshotList) if vm.snapshot else None
    if ref is None:
        raise Exception(f"Snapshot {snapshot_name} not found after creation")
    return ref, transfer.get_snapshot_disks(ref)


def _remove_leftover_snapshots(vm, active_job_ids: set[int]) -> None:
    """
    Remove snapshots left behind by earlier jobs that failed or were
    interrupted. Snapshots of jobs still running in this process are kept, as
    is anything not named exactly like one of ours.
    """
    def names(tree):
        for snap in tree:
            yield snap.name
            yield from names(snap.childSnapshotList)

    if not vm.snapshot:
        return
    for name in list(names(vm.snapshot.rootSnapshotList)):
        m = re.fullmatch(r'vcbackup-(\d+)', name)
        if m and int(m.group(1)) not in active_job_ids:
            print(f"Removing leftover snapshot {name}")
            _remove_snapshot_by_name(vm, name)


def _remove_snapshot_by_name(vm, snapshot_name: str):
    """Find a snapshot by name and remove it."""
    def find_snapshot(snap_tree, name):
        for snap in snap_tree:
            if snap.name == name:
                return snap.snapshot
            found = find_snapshot(snap.childSnapshotList, name)
            if found:
                return found
        return None

    if not vm.snapshot:
        return
    snap_ref = find_snapshot(vm.snapshot.rootSnapshotList, snapshot_name)
    if snap_ref:
        task = snap_ref.RemoveSnapshot_Task(removeChildren=False)
        _wait_for_task(task, timeout_seconds=_SNAPSHOT_REMOVE_TIMEOUT)


def _find_vm_by_unique_name(si, vm_name: str):
    """Find a VM by display name. Raises if there is none, or more than one."""
    content = si.RetrieveContent()
    container = content.viewManager.CreateContainerView(
        content.rootFolder, [vim.VirtualMachine], True
    )
    try:
        found = [vm for vm in container.view if vm.name == vm_name]
    finally:
        container.Destroy()
    if not found:
        raise Exception(f"VM '{vm_name}' not found in vCenter")
    if len(found) > 1:
        raise Exception(f"{len(found)} VMs are named '{vm_name}'; rename one so the target is clear")
    return found[0]


def _enable_cbt(vm):
    """Enable Changed Block Tracking on a VM. No-op if already enabled."""
    try:
        if vm.config.changeTrackingEnabled:
            return
        spec = vim.vm.ConfigSpec(changeTrackingEnabled=True)
        task = vm.ReconfigVM_Task(spec=spec)
        _wait_for_task(task)
    except Exception as e:
        raise Exception(f"Failed to enable CBT: {e}")


def _find_datacenter_name(content, vm) -> str:
    """Return the name of the datacenter that contains the given VM."""
    def folder_has_vm(folder) -> bool:
        try:
            for child in folder.childEntity:
                if child == vm:
                    return True
                if hasattr(child, 'childEntity') and folder_has_vm(child):
                    return True
        except Exception:
            pass
        return False

    try:
        for entity in content.rootFolder.childEntity:
            if isinstance(entity, vim.Datacenter) and folder_has_vm(entity.vmFolder):
                return entity.name
    except Exception:
        pass
    return "ha-datacenter"


# ── BackupService ─────────────────────────────────────────────────────────────

async def _poll_backup_progress(job_id: int, tracker: ProgressTracker) -> None:
    """
    Save progress every 3 seconds until cancelled. Uses its own sessions: the
    job's session must not be shared between two tasks.
    """
    samples: list = []
    while True:
        await asyncio.sleep(3)
        samples = (samples + [[int(time.time()), tracker.bytes_done]])[-20:]
        try:
            async with AsyncSessionLocal() as db:
                await db.execute(
                    update(BackupJob)
                    .where(BackupJob.id == job_id, BackupJob.status == JobStatus.running)
                    .values(size_bytes=tracker.bytes_done, speed_samples=json.dumps(samples))
                )
                await db.commit()
        except Exception as e:
            print(f"Progress update failed for job {job_id}: {e}")


async def _keep_session_alive(si) -> None:
    """vCenter drops sessions idle for 30 minutes; a disk copy can take longer."""
    loop = asyncio.get_event_loop()
    while True:
        await asyncio.sleep(300)
        try:
            await loop.run_in_executor(None, si.CurrentTime)
        except Exception as e:
            print(f"vCenter keep-alive failed: {e}")


def _size_warning(copied: int, written: int, usual: Optional[int]) -> Optional[str]:
    """
    Spot a backup that holds far less data than it should.
    copied: size of the disks read, written: what was left after skipping empty
    blocks, usual: the same for the VM's previous full copy, if comparable.
    """
    gib = 1024 ** 3
    if copied >= gib and written < copied * 0.01:
        return (f"Only {written / gib:.2f} GB of data was found on {copied / gib:.1f} GB of disks. "
                "Check that this VM's disks are really this empty.")
    if usual and usual >= gib and written < usual / 2:
        return (f"This backup holds {written / gib:.1f} GB, less than half of the previous "
                f"full copy ({usual / gib:.1f} GB).")
    return None


class BackupService:
    def __init__(self):
        # Jobs executing in this process, including ones the user has stopped
        # but whose copy has not finished yet.
        self._active_jobs: set[int] = set()
        # (vcenter id, VM moId) → job working on it. A VM must never be backed up
        # while it is being restored, or restored by two jobs at once.
        self._busy_vms: dict[tuple, int] = {}
        # Running restore job → the backup it reads from.
        self._restore_sources: dict[int, int] = {}
        # Active jobs the user wants to end. Read by the threads that copy.
        self._stopping: set[int] = set()
        # Backups being checked for damage. They must not be deleted meanwhile.
        self.checking: set[int] = set()
        # The backup of a running restore test
        self.testing: set[int] = set()
        self.browsing: Counter[int] = Counter()  # backups whose files are being read

    async def stop_job(self, db: AsyncSession, job_id: int) -> None:
        """
        End a job. One that is being worked on is only asked to: it stays
        "running" until its copy has ended and it has cleaned up after itself.
        Raises ValueError if the job isn't pending or running.
        """
        cancelled = dict(status=JobStatus.failed, error_message=CANCELLED_MESSAGE,
                         progress_message=None, end_time=datetime.now(timezone.utc))
        # Conditional, because the job may start or finish at this very moment
        result = await db.execute(
            update(BackupJob).where(BackupJob.id == job_id, BackupJob.status == JobStatus.pending)
            .values(**cancelled))
        if not result.rowcount:
            active = job_id in self._active_jobs
            if active:
                self._stopping.add(job_id)
            result = await db.execute(
                update(BackupJob).where(BackupJob.id == job_id, BackupJob.status == JobStatus.running)
                .values(**(dict(stop_requested=True) if active else cancelled)))
        await db.commit()
        if not result.rowcount:
            raise ValueError("Job is not pending or running")

    async def _start(self, db: AsyncSession, job_id: int, message: str) -> Optional[BackupJob]:
        """Mark a pending job as running. None if it was stopped or isn't there."""
        result = await db.execute(
            update(BackupJob).where(BackupJob.id == job_id, BackupJob.status == JobStatus.pending)
            .values(status=JobStatus.running, start_time=datetime.now(timezone.utc),
                    progress_message=message, stop_requested=False))
        await db.commit()
        if not result.rowcount:
            return None
        return await db.get(BackupJob, job_id, populate_existing=True)

    async def _end_cancelled(self, db: AsyncSession, job_id: int, note: Optional[str]) -> None:
        message = CANCELLED_MESSAGE + (f" | {note}" if note else "")
        await db.execute(
            update(BackupJob).where(BackupJob.id == job_id, BackupJob.status == JobStatus.running)
            .values(status=JobStatus.failed, error_message=message[:1024], progress_message=None,
                    speed_samples=None, end_time=datetime.now(timezone.utc)))
        await db.commit()

    def _claim_vm(self, vcenter_id: int, vm, job_id: int) -> None:
        owner = self._busy_vms.setdefault((vcenter_id, str(vm._moId)), job_id)
        if owner != job_id:
            raise Exception(f"Job #{owner} is already working on this VM")

    async def _run_exclusive(self, job_id: int, run) -> None:
        # A job that was stopped and retried may still be winding down. Leave it
        # pending; the executor picks it up again on a later cycle.
        if job_id in self._active_jobs:
            return
        self._active_jobs.add(job_id)
        try:
            await run()
        finally:
            self._active_jobs.discard(job_id)
            self._stopping.discard(job_id)
            self._restore_sources.pop(job_id, None)
            for key in [k for k, owner in self._busy_vms.items() if owner == job_id]:
                del self._busy_vms[key]

    async def backups_in_use(self, db: AsyncSession) -> set[int]:
        """IDs of backups that a check or test, or a queued or running restore, depends on."""
        result = await db.execute(
            select(BackupJob.source_job_id).where(
                BackupJob.type == JobType.restore,
                BackupJob.status.in_([JobStatus.pending, JobStatus.running]),
                BackupJob.source_job_id.is_not(None),
            ))
        return set(result.scalars().all()) | set(self._restore_sources.values()) | self.checking \
            | self.testing | {i for i, n in self.browsing.items() if n > 0}

    @staticmethod
    def _storage_for(target: BackupTarget, job: BackupJob, prev_job: Optional[BackupJob] = None):
        """
        Where a job's files live. Returns (display path, function that connects
        and returns the matching transfer.*Destination).
        """
        folder = BackupService.job_folder
        return BackupService.storage_folder(target, folder(job), folder(prev_job) if prev_job else None)

    @staticmethod
    def job_folder(job: BackupJob) -> str:
        safe_name = re.sub(r'[^\w\-.]', '_', job.vm_name)
        return f"{safe_name}/job_{job.id}"

    @staticmethod
    def storage_folder(target: BackupTarget, folder: str, prev_folder: Optional[str] = None):
        """A folder on a target, in the form _storage_for returns."""
        path, spec = BackupService.storage_spec(target, folder, prev_folder)
        return path, lambda: transfer.open_storage(spec)

    @staticmethod
    def storage_spec(target: BackupTarget, folder: str, prev_folder: Optional[str] = None) -> tuple[str, dict]:
        """(display path, what transfer.open_storage needs)"""
        spec = {
            "host": target.host or "",
            "username": target.username or "",
            "password": decrypt_value(target.password) if target.password else "",
        }
        if target.type == TargetType.smb:
            share, _, subpath = (target.path or "").strip("/").partition("/")
            smb_dir = (f"/{subpath}" if subpath else "") + f"/{folder}"
            return f"/{share}{smb_dir}", {**spec, "type": "smb", "share": share, "folder": smb_dir}

        base = (target.path or "").rstrip("/")
        path = f"{base}/{folder}"
        spec.update(folder=path, prev_folder=f"{base}/{prev_folder}" if prev_folder else None)
        if target.type == TargetType.ssh:
            return path, {**spec, "type": "ssh", "host_key": target.host_key}
        if target.type in (TargetType.local, TargetType.nfs):
            return path, {**spec, "type": "local"}
        raise Exception(f"{target.type.value} targets are not supported")

    async def _remove_job_snapshot(self, server, vm, vm_id: str, snapshot_name: str) -> Optional[str]:
        """
        Remove a job's snapshot, reconnecting once if the session was lost.
        Returns an error message if it could not be removed.
        """
        from app.services.vcenter import vcenter_service
        loop = asyncio.get_event_loop()
        try:
            await loop.run_in_executor(None, lambda: _remove_snapshot_by_name(vm, snapshot_name))
            return None
        except Exception as first_error:
            print(f"Removing {snapshot_name} failed, reconnecting: {first_error}")
        try:
            si = await vcenter_service.connect(server)
            if not si:
                raise Exception(f"could not reconnect to vCenter {server.host}")
            fresh_vm = await loop.run_in_executor(None, lambda: _find_vm_by_id(si, vm_id))
            if not fresh_vm:
                raise Exception("VM not found")
            await loop.run_in_executor(
                None, lambda: _remove_snapshot_by_name(fresh_vm, snapshot_name))
            return None
        except Exception as e:
            print(f"Could not remove snapshot {snapshot_name}: {e}")
            return f"Snapshot {snapshot_name} could not be removed: {e}"

    async def get_jobs_overview(self, db: AsyncSession) -> BackupOverview:
        vm_count_result = await db.execute(select(func.count(VMBackupAssignment.id)))
        total_vms = vm_count_result.scalar() or 0

        statuses = [JobStatus.running, JobStatus.failed, JobStatus.success, JobStatus.pending]
        counts = {}
        for s in statuses:
            result = await db.execute(
                select(func.count(BackupJob.id)).where(BackupJob.status == s)
            )
            counts[s] = result.scalar() or 0

        recent_result = await db.execute(
            select(BackupJob).order_by(BackupJob.id.desc()).limit(20)
        )
        recent_jobs = recent_result.scalars().all()

        pending_result = await db.execute(
            select(BackupJob)
            .where(BackupJob.status == JobStatus.pending)
            .order_by(BackupJob.created_at.asc())
        )
        pending_jobs_list = pending_result.scalars().all()

        return BackupOverview(
            total_vms=total_vms,
            active_jobs=counts[JobStatus.running],
            failed_jobs=counts[JobStatus.failed],
            success_jobs=counts[JobStatus.success],
            pending_jobs=counts[JobStatus.pending],
            recent_jobs=[BackupJobRead.model_validate(j) for j in recent_jobs],
            pending_jobs_list=[BackupJobRead.model_validate(j) for j in pending_jobs_list],
        )

    async def _progress(self, db: AsyncSession, job: BackupJob, msg: str) -> None:
        """Update job progress message and commit. Ends the job if it was stopped."""
        if job.id in self._stopping:
            raise JobCancelled()
        job.progress_message = msg
        await db.commit()

    async def execute_job(self, db: AsyncSession, job_id: int) -> None:
        await self._run_exclusive(job_id, lambda: self._execute_job(db, job_id))

    async def _execute_job(self, db: AsyncSession, job_id: int) -> None:
        from app.services.vcenter import ssl_context, vcenter_service

        # 1. Load job; skip if not found or not pending
        # 2. Mark as running
        job = await self._start(db, job_id, "Starting...")
        if not job:
            return

        if not PYVMOMI_AVAILABLE:
            job.status = JobStatus.failed
            job.error_message = "pyVmomi is not installed; cannot execute backup"
            job.end_time = datetime.now(timezone.utc)
            await db.commit()
            return

        snapshot_name = f"vcbackup-{job.id}"
        vm_id = job.vm_id
        vm = None
        server = None
        snapshot_exists = False
        files_started = False

        try:
            # 3. Load vCenter server
            if job.vcenter_id is None:
                raise Exception("No vCenter server associated with this job")
            server_result = await db.execute(
                select(VCenterServer).where(VCenterServer.id == job.vcenter_id)
            )
            server = server_result.scalar_one_or_none()
            if not server:
                raise Exception(f"vCenter server with id={job.vcenter_id} not found")

            # 4. Load backup group and validate destination target
            if job.group_id is None:
                raise Exception("No backup group associated with this job")
            group_result = await db.execute(
                select(BackupGroup).where(BackupGroup.id == job.group_id)
            )
            group = group_result.scalar_one_or_none()
            if not group:
                raise Exception(f"Backup group id={job.group_id} not found")
            if not group.target_id:
                raise Exception(
                    "No backup destination configured for this group. "
                    "Edit the group and select a destination target."
                )
            target_result = await db.execute(
                select(BackupTarget).where(BackupTarget.id == group.target_id)
            )
            target = target_result.scalar_one_or_none()
            if not target:
                raise Exception(f"Backup destination id={group.target_id} not found")
            if not target.is_active:
                raise Exception(
                    f"Backup destination '{target.name}' is currently unreachable or disabled"
                )
            if not target.path:
                raise Exception(f"Backup destination '{target.name}' has no path configured")

            # 5. Connect to vCenter
            await self._progress(db, job, f"Connecting to vCenter {server.host}...")
            si = await vcenter_service.connect(server)
            if not si:
                raise Exception(f"Could not connect to vCenter: {server.host}")

            loop = asyncio.get_event_loop()

            # 6. Find the VM
            await self._progress(db, job, f"Locating VM {job.vm_name}...")
            vm = await loop.run_in_executor(None, lambda: _find_vm_by_id(si, job.vm_id))
            if not vm:
                raise Exception(f"VM id={job.vm_id} not found in vCenter {server.host}")

            self._claim_vm(server.id, vm, job_id)

            # 7. Clear snapshots leaked by earlier jobs, then make sure the base
            #    disks we are about to copy really are the VM's current disks.
            await self._progress(db, job, "Checking for leftover snapshots...")
            others = self._active_jobs - {job_id}
            await loop.run_in_executor(None, lambda: _remove_leftover_snapshots(vm, others))
            on_snapshots = await loop.run_in_executor(
                None, lambda: transfer.disks_running_on_snapshots(vm))
            if on_snapshots:
                raise Exception(
                    "VM is running on a snapshot, so its base disks are out of date and "
                    "backing them up would save old data. Remove the VM's snapshots and "
                    f"retry. Affected: {', '.join(on_snapshots)}"
                )

            # 8. Enable CBT if configured (must happen before snapshot)
            if group.use_cbt:
                await self._progress(db, job, "Enabling Changed Block Tracking (CBT)...")
                try:
                    await loop.run_in_executor(None, lambda: _enable_cbt(vm))
                except Exception as cbt_err:
                    # CBT failure is non-fatal; without it every disk is copied
                    print(f"CBT enable warning for {job.vm_name}: {cbt_err}")

            # 9. Snapshot, so the base disks stop changing while we copy them
            await self._progress(db, job, f"Creating VMware snapshot {snapshot_name}...")
            snapshot_exists = True  # set first: a failed attempt may still leave one
            await loop.run_in_executor(None, lambda: _take_snapshot(vm, snapshot_name))

            # 10. Work out exactly which files make up the VM
            await self._progress(db, job, "Calculating backup size...")

            def _prepare():
                ref, vm_disks = _snapshot_disks(vm, snapshot_name)
                files = transfer.plan_backup(vm, vm_disks)
                src = transfer.DatastoreSource(
                    f"https://{si._stub.host.split(':')[0]}", si._stub.cookie,
                    _find_datacenter_name(si.RetrieveContent(), vm),
                    ssl_context(server.ssl_verify, server.ca_certificate),
                )
                total = sum(src.size(f.vmware_path) or f.size for f in files)
                return ref, vm_disks, files, src, total

            snapshot_ref, disks, plan, source, total_expected = (
                await loop.run_in_executor(None, _prepare))
            tracker = ProgressTracker(
                total_bytes=total_expected, should_stop=lambda: job_id in self._stopping)
            job.total_size_bytes = total_expected
            await db.commit()

            # 11. An incremental may reuse data from the previous backup, but
            #     only where CBT proves it unchanged. Fulls copy everything.
            prev_job = None
            prev_record = None
            if group.use_cbt and job.type == JobType.incremental:
                prev_job_result = await db.execute(
                    select(BackupJob).where(
                        BackupJob.vm_id == job.vm_id,
                        BackupJob.group_id == job.group_id,
                        BackupJob.status == JobStatus.success,
                        BackupJob.type != JobType.restore,
                    ).order_by(BackupJob.end_time.desc()).limit(1)
                )
                prev_job = prev_job_result.scalar_one_or_none()
                # Never build on a damaged backup
                if prev_job and prev_job.cbt_change_ids and not prev_job.damage:
                    try:
                        prev_record = json.loads(prev_job.cbt_change_ids)
                    except ValueError:
                        prev_record = None

            location, open_destination = self._storage_for(target, job, prev_job)

            # 12. Copy and verify
            await self._progress(
                db, job,
                f"Backing up VM files to {target.name}...\n"
                f"server:{target.host or 'local'}\n"
                f"folder:{location}"
            )

            group_uses_cbt = bool(group.use_cbt)

            def _copy() -> int:
                dest = open_destination()
                try:
                    return transfer.run_backup(
                        source, dest, vm, snapshot_ref, disks, plan, tracker, prev_record,
                        pieces=group_uses_cbt)
                finally:
                    dest.close()

            helpers = [
                asyncio.create_task(_poll_backup_progress(job_id, tracker)),
                asyncio.create_task(_keep_session_alive(si)),
            ]
            files_started = True
            try:
                size_bytes = await loop.run_in_executor(None, _copy)
            finally:
                for t in helpers:
                    t.cancel()
                await asyncio.gather(*helpers, return_exceptions=True)

            # 13. The copy is complete and verified; the snapshot can go. If that
            #     fails the backup is still good, so report it without failing.
            await self._progress(db, job, f"Removing snapshot {snapshot_name}...")
            snapshot_error = await self._remove_job_snapshot(server, vm, vm_id, snapshot_name)
            snapshot_exists = False

            # Compare with the last backup that copied every disk. A backup that
            # reused data says nothing about the size of the whole.
            size_warning = None
            if not tracker.linked_bytes:
                usual = (await db.execute(
                    select(BackupJob.size_bytes).where(
                        BackupJob.vm_id == vm_id,
                        BackupJob.status == JobStatus.success,
                        BackupJob.verified == True,  # noqa: E712
                        BackupJob.type == JobType.full,
                    ).order_by(BackupJob.end_time.desc()).limit(1)
                )).scalar_one_or_none()
                size_warning = _size_warning(tracker.bytes_done, size_bytes, usual)
            warning = " | ".join(w for w in (size_warning, snapshot_error) if w)

            # 14. Mark success, unless the job was stopped in the meantime
            await db.refresh(job)
            if job.status != JobStatus.running or job_id in self._stopping:
                raise JobCancelled()
            job.status = JobStatus.success
            job.end_time = datetime.now(timezone.utc)
            job.size_bytes = size_bytes
            job.error_message = f"Warning: {warning}"[:1024] if warning else None
            job.progress_message = None
            job.speed_samples = None
            cbt_record = transfer.build_cbt_record(disks) if group.use_cbt else None
            job.cbt_change_ids = json.dumps(cbt_record) if cbt_record else None
            job.verified = True
            job.has_checksums = True
            await db.commit()

        except Exception as e:
            cancelled = isinstance(e, JobCancelled)
            error = str(e) or type(e).__name__
            snapshot_error = None

            # Never leave our snapshot behind: it grows until the datastore is
            # full and makes later backups see old disks.
            if snapshot_exists:
                snapshot_error = await self._remove_job_snapshot(server, vm, vm_id, snapshot_name)
                if snapshot_error:
                    error = f"{error[:700]} | {snapshot_error}"

            try:
                await db.rollback()
                if files_started:
                    # Partial files are useless and can be very large.
                    try:
                        await self.delete_job_files(db, job_id)
                    except Exception as del_err:
                        print(f"Could not delete partial files of job {job_id}: {del_err}")
                if cancelled:
                    await self._end_cancelled(db, job_id, snapshot_error)
                    return

                result2 = await db.execute(
                    select(BackupJob).where(BackupJob.id == job_id)
                    .execution_options(populate_existing=True))
                job = result2.scalar_one_or_none()
                if not job or job.status != JobStatus.running:
                    return
                job.status = JobStatus.failed
                job.error_message = error[:1024]
                job.end_time = datetime.now(timezone.utc)
                await db.commit()
                await notify(
                    AlertType.backup_failed, f"Backup failed: {job.vm_name}",
                    f"{error[:512]}\n\nJob #{job.id} ({job.type.value}), while: "
                    f"{(job.progress_message or 'starting').splitlines()[0]}",
                    key=f"backup-failed:{vm_id}",
                )
                # Auto-retry: create a new pending job if group.auto_retry and first attempt
                if job.retry_count < 1:
                    grp_result = await db.execute(
                        select(BackupGroup).where(BackupGroup.id == job.group_id)
                    )
                    grp = grp_result.scalar_one_or_none()
                    if grp and grp.auto_retry:
                        db.add(BackupJob(
                            group_id=job.group_id,
                            vm_name=job.vm_name,
                            vm_id=job.vm_id,
                            vcenter_id=job.vcenter_id,
                            status=JobStatus.pending,
                            scheduled=job.scheduled,
                            type=job.type,
                            retry_count=1,
                        ))
                        await db.commit()
                        print(f"Auto-retry queued for {job.vm_name} (job #{job.id})")
            except Exception as inner_e:
                print(f"Failed to record job failure for job {job_id}: {inner_e}")
            return

        await resolve(f"backup-failed:{vm_id}")
        summary = (f"Job #{job.id} ({job.type.value}) completed. "
                   f"Written: {size_bytes / 1073741824:.1f} GB")
        await notify(AlertType.backup_complete, f"Backup complete: {job.vm_name}", summary)
        if warning:
            await notify(AlertType.backup_failed, f"Backup needs checking: {job.vm_name}",
                         f"{warning}\n\n{summary}", key=f"backup-warning:{vm_id}", level="warning")
        else:
            await resolve(f"backup-warning:{vm_id}")

    async def trigger_backup(
        self, db: AsyncSession, request: TriggerBackupRequest,
        vm_name: str = "", vcenter_id: Optional[int] = None
    ) -> BackupJob:
        job = BackupJob(
            group_id=request.group_id,
            vm_name=vm_name or request.vm_id,
            vm_id=request.vm_id,
            vcenter_id=vcenter_id,
            status=JobStatus.pending,
            type=request.type,
            size_bytes=0,
        )
        db.add(job)
        await db.commit()
        await db.refresh(job)
        return job

    async def run_now(self, db: AsyncSession, assignments: List[VMBackupAssignment]) -> int:
        """
        Back up these VMs, regardless of backup hours. Copies only changes where
        there's a backup to build on. Leaves out VMs that already have a job
        waiting or running. Returns how many were queued.
        """
        queued = 0
        for a in assignments:
            of_vm = (BackupJob.vm_id == a.vm_id, BackupJob.vcenter_id == a.vcenter_id)
            active = (await db.execute(select(BackupJob).where(
                *of_vm, BackupJob.status.in_([JobStatus.pending, JobStatus.running])))).scalars().all()
            waiting = [j for j in active if j.status == JobStatus.pending and j.scheduled]
            for job in waiting:
                job.scheduled = False  # no longer waits for the backup hours
            queued += bool(waiting)
            if active:
                continue
            good = (await db.execute(select(BackupJob.id).where(
                *of_vm, BackupJob.group_id == a.group_id, BackupJob.type != JobType.restore,
                BackupJob.status == JobStatus.success, BackupJob.verified.is_(True),
                BackupJob.damage.is_(None)).limit(1))).first()
            db.add(BackupJob(
                group_id=a.group_id, vm_name=a.vm_name, vm_id=a.vm_id, vcenter_id=a.vcenter_id,
                status=JobStatus.pending, type=JobType.incremental if good else JobType.full))
            queued += 1
        await db.commit()
        return queued

    async def get_job_files(self, db: AsyncSession, job_id: int) -> List[dict]:
        """List files stored in a completed job's backup directory."""
        from app.models.settings import BackupTarget, TargetType

        result = await db.execute(select(BackupJob).where(BackupJob.id == job_id))
        job = result.scalar_one_or_none()
        if not job or not job.group_id:
            return []

        group_result = await db.execute(select(BackupGroup).where(BackupGroup.id == job.group_id))
        group = group_result.scalar_one_or_none()
        if not group or not group.target_id:
            return []

        target_result = await db.execute(
            select(BackupTarget).where(BackupTarget.id == group.target_id)
        )
        target = target_result.scalar_one_or_none()
        if not target:
            return []

        safe_name = re.sub(r'[^\w\-.]', '_', job.vm_name)

        if target.type in (TargetType.local, TargetType.nfs):
            job_dir = os.path.join(target.path, safe_name, f"job_{job.id}")
            if not os.path.isdir(job_dir):
                return []
            files = []
            for fname in os.listdir(job_dir):
                fpath = os.path.join(job_dir, fname)
                try:
                    st = os.stat(fpath)
                    files.append({
                        "name": fname,
                        "size_bytes": st.st_size,
                        "is_dir": os.path.isdir(fpath),
                    })
                except OSError:
                    pass
            return sorted(files, key=lambda f: f["name"])

        elif target.type == TargetType.ssh:
            host = target.host or ""
            username = target.username or ""
            password = decrypt_value(target.password) if target.password else ""
            host_key = target.host_key
            remote_dir = f"{(target.path or '').rstrip('/')}/{safe_name}/job_{job.id}"

            def _list_ssh():
                import stat as _stat
                client = _ssh_connect(host, username, password, host_key)
                try:
                    sftp = client.open_sftp()
                    try:
                        entries = sftp.listdir_attr(remote_dir)
                        return sorted([{
                            "name": e.filename,
                            "size_bytes": e.st_size or 0,
                            "is_dir": bool(_stat.S_ISDIR(e.st_mode or 0)),
                        } for e in entries], key=lambda f: f["name"])
                    finally:
                        sftp.close()
                finally:
                    client.close()

            loop = asyncio.get_event_loop()
            return await loop.run_in_executor(None, _list_ssh)

        elif target.type == TargetType.smb:
            host = target.host or ""
            username = target.username or ""
            password = decrypt_value(target.password) if target.password else ""
            parts = (target.path or "").lstrip("/").split("/", 1)
            share = parts[0]
            subpath = "/" + parts[1] if len(parts) > 1 else "/"
            smb_job_dir = f"{subpath.rstrip('/')}/{safe_name}/job_{job.id}"

            def _list_smb():
                conn = _smb_connect(host, username, password)
                try:
                    entries = conn.listPath(share, smb_job_dir)
                    return sorted([{
                        "name": e.filename,
                        "size_bytes": e.file_size,
                        "is_dir": e.isDirectory,
                    } for e in entries if e.filename not in ('.', '..')], key=lambda f: f["name"])
                finally:
                    conn.close()

            loop = asyncio.get_event_loop()
            return await loop.run_in_executor(None, _list_smb)

        return []

    async def retry_job(self, db: AsyncSession, job_id: int) -> Optional[BackupJob]:
        result = await db.execute(select(BackupJob).where(BackupJob.id == job_id))
        job = result.scalar_one_or_none()
        if not job:
            return None
        # A retry starts by clearing the job's folder, so retrying a successful
        # job would delete a good backup.
        if job.status != JobStatus.failed:
            raise ValueError("Only failed jobs can be retried")
        if job_id in self._active_jobs:
            raise ValueError("This job is still ending. Try again in a moment.")
        job.status = JobStatus.pending
        job.error_message = None
        job.has_checksums, job.checked_at, job.damage = False, None, None
        job.scheduled = False  # asked for by hand, so it needn't wait for backup hours
        job.start_time = None
        job.end_time = None
        await db.commit()
        await db.refresh(job)
        return job

    async def delete_job_files(self, db: AsyncSession, job_id: int) -> None:
        """
        Delete the backup files for a job from its target storage.
        Supports local, NFS, and SMB targets.
        Errors are logged but do not prevent the DB record from being removed —
        if the target is unreachable the caller should still proceed with deletion.
        Raises ValueError with a user-visible message only for hard errors
        (e.g. permission denied on local storage).
        """
        from app.models.settings import BackupTarget, TargetType

        result = await db.execute(select(BackupJob).where(BackupJob.id == job_id))
        job = result.scalar_one_or_none()
        if not job or not job.group_id:
            return

        group_result = await db.execute(
            select(BackupGroup).where(BackupGroup.id == job.group_id)
        )
        group = group_result.scalar_one_or_none()
        if not group or not group.target_id:
            return

        target_result = await db.execute(
            select(BackupTarget).where(BackupTarget.id == group.target_id)
        )
        target = target_result.scalar_one_or_none()
        if not target or not target.path:
            return

        safe_name = re.sub(r'[^\w\-.]', '_', job.vm_name)
        loop = asyncio.get_event_loop()

        if target.type in (TargetType.local, TargetType.nfs):
            job_dir = os.path.join(target.path, safe_name, f"job_{job.id}")

            def _delete_local():
                if os.path.isdir(job_dir):
                    shutil.rmtree(job_dir)

            try:
                await loop.run_in_executor(None, _delete_local)
            except PermissionError as e:
                raise ValueError(f"Permission denied deleting backup files: {e}") from e
            except OSError as e:
                print(f"Warning: could not delete backup files for job {job_id}: {e}")

        elif target.type == TargetType.smb:
            parts = (target.path or "").lstrip("/").split("/", 1)
            share = parts[0]
            subpath = "/" + parts[1] if len(parts) > 1 else ""
            job_smb_path = f"{subpath.rstrip('/')}/{safe_name}/job_{job.id}"
            host = target.host or ""
            username = target.username or ""
            password = decrypt_value(target.password) if target.password else ""

            def _delete_smb():
                try:
                    conn = _smb_connect(host, username, password)
                except Exception as e:
                    print(f"Warning: SMB connect failed for job {job_id} file deletion: {e}")
                    return
                try:
                    try:
                        entries = conn.listPath(share, job_smb_path)
                    except Exception:
                        return  # Directory doesn't exist — nothing to delete
                    for entry in entries:
                        if entry.filename in ('.', '..'):
                            continue
                        try:
                            conn.deleteFiles(share, f"{job_smb_path}/{entry.filename}")
                        except Exception as e:
                            print(f"Warning: could not delete SMB file "
                                  f"{job_smb_path}/{entry.filename}: {e}")
                    try:
                        conn.deleteDirectory(share, job_smb_path)
                    except Exception as e:
                        print(f"Warning: could not remove SMB directory "
                              f"{job_smb_path}: {e}")
                finally:
                    try:
                        conn.close()
                    except Exception:
                        pass

            try:
                await loop.run_in_executor(None, _delete_smb)
            except Exception as e:
                print(f"Warning: SMB file deletion failed for job {job_id}: {e}")

        elif target.type == TargetType.ssh:
            host = target.host or ""
            username = target.username or ""
            password = decrypt_value(target.password) if target.password else ""
            host_key = target.host_key
            job_remote_dir = f"{(target.path or '').rstrip('/')}/{safe_name}/job_{job.id}"

            def _delete_ssh():
                try:
                    client = _ssh_connect(host, username, password, host_key)
                except Exception as e:
                    print(f"Warning: SSH connect failed for job {job_id} file deletion: {e}")
                    return
                try:
                    sftp = client.open_sftp()
                    _sftp_rm_recursive(sftp, job_remote_dir)
                    sftp.close()
                except Exception as e:
                    print(f"Warning: SSH file deletion failed for job {job_id}: {e}")
                finally:
                    try:
                        client.close()
                    except Exception:
                        pass

            try:
                await loop.run_in_executor(None, _delete_ssh)
            except Exception as e:
                print(f"Warning: SSH file deletion failed for job {job_id}: {e}")

    async def compact_job_files(self, db: AsyncSession, job_id: int) -> dict:
        """
        Post-process a completed backup by punching holes over zero-filled
        blocks in every file inside the job directory.
        Only supported for local / NFS targets (files must be accessible
        on the local filesystem).
        Returns {'bytes_saved': N, 'files_processed': M}.
        """
        from app.models.settings import BackupTarget, TargetType

        result = await db.execute(select(BackupJob).where(BackupJob.id == job_id))
        job = result.scalar_one_or_none()
        if not job:
            raise ValueError(f"Job {job_id} not found")
        if job.status != JobStatus.success:
            raise ValueError("Can only compact completed (success) jobs")
        if not job.group_id:
            raise ValueError("Job has no backup group")

        group_result = await db.execute(select(BackupGroup).where(BackupGroup.id == job.group_id))
        group = group_result.scalar_one_or_none()
        if not group or not group.target_id:
            raise ValueError("Backup group has no destination target configured")

        target_result = await db.execute(
            select(BackupTarget).where(BackupTarget.id == group.target_id)
        )
        target = target_result.scalar_one_or_none()
        if not target:
            raise ValueError("Backup target not found")
        if target.type == TargetType.smb:
            raise ValueError(
                "Compaction is not supported for SMB targets — "
                "it would require a full download, rewrite, and re-upload"
            )
        if target.type == TargetType.ssh:
            raise ValueError(
                "Compaction is not supported for SSH targets — "
                "remote filesystem hole-punching requires direct SSH fallocate support"
            )
        if target.type == TargetType.s3:
            raise ValueError("Compaction is not supported for S3 targets")
        if not target.path:
            raise ValueError("Target has no path configured")

        safe_name = re.sub(r'[^\w\-.]', '_', job.vm_name)
        job_dir = os.path.join(target.path, safe_name, f"job_{job.id}")
        if not os.path.isdir(job_dir):
            raise ValueError(f"Backup directory not found: {job_dir}")

        loop = asyncio.get_event_loop()

        def _run():
            total_saved = 0
            processed = 0
            for fname in os.listdir(job_dir):
                fpath = os.path.join(job_dir, fname)
                if os.path.isfile(fpath):
                    total_saved += _compact_file_sync(fpath)
                    processed += 1
            return total_saved, processed

        bytes_saved, files_processed = await loop.run_in_executor(None, _run)
        return {"bytes_saved": bytes_saved, "files_processed": files_processed}

    async def execute_restore(self, db: AsyncSession, job_id: int) -> None:
        await self._run_exclusive(job_id, lambda: self._execute_restore(db, job_id))

    async def _execute_restore(self, db: AsyncSession, job_id: int) -> None:
        """
        Overwrite a VM's disks with those of a backup. Everything that can be
        checked is checked before the VM is touched.
        """
        from app.services.vcenter import ssl_context, vcenter_service

        job = await self._start(db, job_id, "Checking backup and VM...")
        if not job:
            return

        async def _stop_if_cancelled():
            await db.refresh(job)
            if job.status != JobStatus.running or job_id in self._stopping:
                raise JobCancelled()

        vm_label = job.restore_vm_name or job.vm_name
        powered_off = False
        overwriting = False
        loop = asyncio.get_event_loop()
        try:
            if not PYVMOMI_AVAILABLE:
                raise Exception("pyVmomi is not installed; cannot execute restore")
            if job.restore_datastore:
                raise Exception("Restoring to another datastore is not supported")

            # ── Checks: nothing below changes the VM's data ──
            if job.source_job_id is None:
                raise Exception("The backup for this restore no longer exists")
            self._restore_sources[job_id] = job.source_job_id
            source_job = await db.get(BackupJob, job.source_job_id)
            if not source_job or source_job.status != JobStatus.success:
                raise Exception(f"Backup job {job.source_job_id} is not available")
            server = await db.get(VCenterServer, job.vcenter_id) if job.vcenter_id else None
            if not server:
                raise Exception("No vCenter server associated with this job")
            group = await db.get(BackupGroup, source_job.group_id) if source_job.group_id else None
            target = await db.get(BackupTarget, group.target_id) if group and group.target_id else None
            if not target or not target.path:
                raise Exception("The backup's group has no destination configured")

            si = await vcenter_service.connect(server)
            if not si:
                raise Exception(f"Could not connect to vCenter: {server.host}")
            if job.restore_vm_name:
                name = job.restore_vm_name
                vm = await loop.run_in_executor(None, lambda: _find_vm_by_unique_name(si, name))
            else:
                vm_id = job.vm_id
                vm = await loop.run_in_executor(None, lambda: _find_vm_by_id(si, vm_id))
                if not vm:
                    raise Exception(f"VM id={vm_id} not found in vCenter {server.host}")
            self._claim_vm(server.id, vm, job_id)

            location, open_storage = self._storage_for(target, source_job)
            others = self._active_jobs - {job_id}

            def _check():
                storage = open_storage()
                try:
                    files = storage.list_files()
                except FileNotFoundError:
                    raise Exception(f"Backup folder not found: {location}")
                finally:
                    storage.close()
                _remove_leftover_snapshots(vm, others)
                if vm.snapshot or transfer.disks_running_on_snapshots(vm):
                    raise Exception(
                        "The VM has snapshots, which a restore would destroy. "
                        "Remove them in vCenter, then retry."
                    )
                items = transfer.plan_restore(vm, files)
                src = transfer.DatastoreSource(
                    f"https://{si._stub.host.split(':')[0]}", si._stub.cookie,
                    _find_datacenter_name(si.RetrieveContent(), vm),
                    ssl_context(server.ssl_verify, server.ca_certificate),
                )
                return items, src, [vm.summary.config.uuid, str(vm._moId)]

            items, source, vm_ids = await loop.run_in_executor(None, _check)
            tracker = ProgressTracker(
                total_bytes=sum(i.size for i in items), should_stop=lambda: job_id in self._stopping)
            job.total_size_bytes = tracker.total_bytes
            await db.commit()  # the refresh below would discard it
            await _stop_if_cancelled()

            # ── Point of no return ──
            await self._progress(db, job, "Powering off VM...")
            powered_off = True
            await loop.run_in_executor(None, lambda: _power_off_vm(vm))

            # A restore overwrites disks behind CBT's back, so change IDs recorded
            # before it can no longer show what differs. Force a fresh copy next time.
            await db.execute(
                update(BackupJob).where(BackupJob.vm_id.in_(vm_ids)).values(cbt_change_ids=None))
            await db.commit()

            await self._progress(
                db, job, f"Restoring {len(items)} disk(s) from {target.name}...\nfolder:{location}")

            def _upload() -> int:
                storage = open_storage()
                try:
                    return transfer.run_restore(source, storage, items, tracker)
                finally:
                    storage.close()

            helpers = [
                asyncio.create_task(_poll_backup_progress(job_id, tracker)),
                asyncio.create_task(_keep_session_alive(si)),
            ]
            overwriting = True
            try:
                uploaded = await loop.run_in_executor(None, _upload)
            finally:
                for t in helpers:
                    t.cancel()
                await asyncio.gather(*helpers, return_exceptions=True)
            overwriting = False

            # Too late to stop: the disks are complete
            await db.refresh(job)
            job.status = JobStatus.success
            job.end_time = datetime.now(timezone.utc)
            job.size_bytes = uploaded
            job.error_message = None
            job.progress_message = None
            job.speed_samples = None
            await db.commit()

            # Only after success is saved: if the app restarted in between, an
            # unfinished job would run again and overwrite the running VM.
            if job.restore_power_on and job_id not in self._stopping:
                try:
                    await loop.run_in_executor(None, lambda: _power_on_vm(vm))
                except Exception as e:
                    print(f"Power-on after restore job {job_id} failed: {e}")
                    job.error_message = (
                        f"Warning: the restore is complete, but the VM could not be powered on: {e}"
                    )[:1024]
                    await db.commit()

        except JobCancelled:
            await db.rollback()
            await self._end_cancelled(
                db, job_id,
                PARTIAL_RESTORE_MESSAGE if overwriting
                else "The VM was powered off, but its disks were not changed." if powered_off
                else "The VM was not changed.")
        except Exception as e:
            error = (str(e) or type(e).__name__)[:800]
            if overwriting:
                error += f" | {PARTIAL_RESTORE_MESSAGE}"
            try:
                await db.rollback()
                await db.execute(
                    update(BackupJob)
                    .where(BackupJob.id == job_id, BackupJob.status == JobStatus.running)
                    .values(status=JobStatus.failed, error_message=error[:1024],
                            end_time=datetime.now(timezone.utc)))
                await db.commit()
                await notify(AlertType.backup_failed, f"Restore failed: {vm_label}",
                             f"{error}\n\nJob #{job_id}")
            except Exception as inner_e:
                print(f"Failed to record restore failure for job {job_id}: {inner_e}")

    async def enforce_retention(self, db: AsyncSession, group_id: int, vm_id: str) -> None:
        """
        Delete old backup jobs (and their files) that exceed the group's retention policy.
        Enforces both max_backups count and retention_days age, whichever is stricter.
        Only applies to completed (success) non-restore jobs.

        Never deletes a VM's newest backup or its newest good backup, however
        old, so a VM whose backups stop working keeps something to restore from.
        Backups in use by a restore or check are left for a later pass.
        """
        from datetime import timedelta

        group_result = await db.execute(select(BackupGroup).where(BackupGroup.id == group_id))
        group = group_result.scalar_one_or_none()
        if not group:
            return

        jobs_result = await db.execute(
            select(BackupJob)
            .where(
                BackupJob.group_id == group_id,
                BackupJob.vm_id == vm_id,
                BackupJob.status == JobStatus.success,
                BackupJob.type != JobType.restore,
            )
            .order_by(BackupJob.end_time.desc())
        )
        jobs = list(jobs_result.scalars().all())

        to_delete: set[int] = set()

        # max_backups: keep only the N most recent
        if len(jobs) > group.max_backups:
            for job in jobs[group.max_backups:]:
                to_delete.add(job.id)

        # retention_days: delete anything older than the cutoff
        cutoff = datetime.utcnow() - timedelta(days=group.retention_days)
        for job in jobs:
            dt = job.end_time
            if dt is not None:
                if dt.tzinfo is not None:
                    dt = dt.replace(tzinfo=None)
                if dt < cutoff:
                    to_delete.add(job.id)

        if jobs:
            to_delete.discard(jobs[0].id)
        newest_good = next((j for j in jobs if j.verified and not j.damage), None)
        if newest_good:
            to_delete.discard(newest_good.id)
        if to_delete:
            to_delete -= await self.backups_in_use(db)

        for jid in to_delete:
            try:
                await self.delete_job_files(db, jid)
            except Exception as e:
                print(f"Retention: could not delete files for job {jid}: {e}")
            result = await db.execute(select(BackupJob).where(BackupJob.id == jid))
            old_job = result.scalar_one_or_none()
            if old_job:
                await db.delete(old_job)

        if to_delete:
            await db.commit()
            print(f"Retention: removed {len(to_delete)} old job(s) for vm_id={vm_id} group={group_id}")

        # Prune failed jobs. These are governed separately from successful
        # backups (which honour retention_days / max_backups above): a failing
        # schedule can accumulate large numbers of failed rows, and they hold no
        # backup files, so we delete the records directly. Keep the most recent
        # MAX_FAILED_JOBS_PER_VM and anything within FAILED_JOB_RETENTION_DAYS.
        from app.config import settings

        failed_result = await db.execute(
            select(BackupJob)
            .where(
                BackupJob.group_id == group_id,
                BackupJob.vm_id == vm_id,
                BackupJob.status == JobStatus.failed,
            )
            .order_by(BackupJob.created_at.desc())
        )
        failed_jobs = list(failed_result.scalars().all())

        failed_cutoff = datetime.utcnow() - timedelta(days=settings.FAILED_JOB_RETENTION_DAYS)
        failed_to_delete: set[int] = set()
        for idx, fjob in enumerate(failed_jobs):
            over_count = idx >= settings.MAX_FAILED_JOBS_PER_VM
            ref = fjob.end_time or fjob.created_at
            too_old = False
            if ref is not None:
                if ref.tzinfo is not None:
                    ref = ref.replace(tzinfo=None)
                too_old = ref < failed_cutoff
            if over_count or too_old:
                failed_to_delete.add(fjob.id)

        if failed_to_delete:
            await db.execute(
                delete(BackupJob).where(BackupJob.id.in_(failed_to_delete))
            )
            await db.commit()
            print(f"Retention: removed {len(failed_to_delete)} failed job(s) for vm_id={vm_id} group={group_id}")

    async def get_all_jobs(
        self, db: AsyncSession, limit: int = 100, offset: int = 0, vm_name: Optional[str] = None
    ) -> List[BackupJob]:
        q = select(BackupJob).order_by(BackupJob.id.desc())
        if vm_name:
            q = q.where(BackupJob.vm_name == vm_name)
        else:
            q = q.limit(limit).offset(offset)
        result = await db.execute(q)
        return result.scalars().all()

    def get_bandwidth_metrics(self):
        return {"data": []}


backup_service = BackupService()
