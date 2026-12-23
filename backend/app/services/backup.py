import http.client as _http_client
import json
import os
import re
import shutil
import ssl
import subprocess
import tempfile
import time
import urllib.parse
from typing import List, Optional
from datetime import datetime, timezone
import asyncio
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select, func, delete, update
from app.database import AsyncSessionLocal
from app.models.backup import BackupJob, BackupGroup, VMBackupAssignment, JobStatus, JobType
from app.models.vcenter import VCenterServer
from app.models.settings import BackupTarget, TargetType
from app.schemas.backup import BackupOverview, BackupJobRead, TriggerBackupRequest
from app.services.storage import (
    _smb_connect, decrypt_value, _ssh_connect, _sftp_rm_recursive,
)
from app.services import transfer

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


class ProgressTracker:
    """Thread-safe-enough byte counter shared between executor threads and the async loop."""
    __slots__ = ("bytes_done", "total_bytes")

    def __init__(self, total_bytes: int = 0):
        self.bytes_done: int = 0
        self.total_bytes: int = total_bytes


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


def _remove_all_snapshots(vm):
    """Remove all snapshots from a VM (no-op if there are none)."""
    if not vm.snapshot:
        return
    task = vm.RemoveAllSnapshots_Task()
    _wait_for_task(task)


def _take_snapshot(vm, snapshot_name: str):
    """
    Create a snapshot and wait for completion.
    Attempts a quiesced snapshot first (requires VMware Tools + guest support).
    Falls back to a crash-consistent snapshot if quiescing fails, which is
    safe for most workloads and always works regardless of guest OS state.
    """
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
            task = vm.CreateSnapshot_Task(
                name=snapshot_name,
                description="vcbackup automated (crash-consistent)",
                memory=False,
                quiesce=False,
            )
            _wait_for_task(task)
        else:
            raise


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


def _find_vm_by_name(si, vm_name: str):
    """Find a VM by display name (first match)."""
    content = si.RetrieveContent()
    container = content.viewManager.CreateContainerView(
        content.rootFolder, [vim.VirtualMachine], True
    )
    found = None
    for vm in container.view:
        try:
            if vm.name == vm_name:
                found = vm
                break
        except Exception:
            continue
    container.Destroy()
    return found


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


def _collect_vm_files(vm) -> list[tuple[str, int]]:
    """Return [(vmware_path, file_size_bytes), ...] for all base VM files."""
    result = []
    seen: set[str] = set()
    for f in vm.layoutEx.file:
        if f.type not in ('config', 'diskDescriptor', 'diskExtent', 'nvram'):
            continue
        name: str = f.name
        if name in seen:
            continue
        base = os.path.basename(name)
        if re.search(r'-\d{6}(-delta)?\.vmdk$', base, re.IGNORECASE):
            continue
        if 'snapshot' in base.lower():
            continue
        seen.add(name)
        result.append((name, getattr(f, 'size', 0) or 0))
    return result


def _put_file_to_vcenter(vcenter_host: str, cookie: str, ctx,
                          dc_name: str, ds_name: str, rel_path: str,
                          file_obj, file_size: int,
                          tracker: ProgressTracker | None = None,
                          tracker_base: int = 0) -> int:
    """PUT a file to vCenter's datastore HTTP API. Returns bytes sent."""
    path_with_params = (
        "/folder/" + urllib.parse.quote(rel_path)
        + "?dcPath=" + urllib.parse.quote(dc_name)
        + "&dsName=" + urllib.parse.quote(ds_name)
    )
    conn = _http_client.HTTPSConnection(vcenter_host, context=ctx, timeout=7200)
    conn.connect()
    try:
        conn.putrequest('PUT', path_with_params)
        conn.putheader('Cookie', cookie)
        conn.putheader('Content-Type', 'application/octet-stream')
        conn.putheader('Content-Length', str(file_size))
        conn.endheaders()
        sent = 0
        while True:
            chunk = file_obj.read(1024 * 1024)
            if not chunk:
                break
            conn.send(chunk)
            sent += len(chunk)
            if tracker:
                tracker.bytes_done = tracker_base + sent
        resp = conn.getresponse()
        resp.read()
        if resp.status not in (200, 201):
            raise Exception(f"PUT {os.path.basename(rel_path)} failed: {resp.status} {resp.reason}")
        return sent
    finally:
        conn.close()


def _restore_vm_local(si, vm, backup_dir: str, tracker: ProgressTracker | None = None,
                      alt_datastore: str | None = None) -> int:
    """
    Upload all files from a local backup directory back to the vCenter
    datastore using HTTP PUT.  Returns total bytes uploaded.

    If alt_datastore is given, all files are uploaded to that datastore
    (same relative path, different datastore name).
    """
    vcenter_host = si._stub.host.split(':')[0]
    cookie = si._stub.cookie
    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    content = si.RetrieveContent()
    dc_name = _find_datacenter_name(content, vm)

    # Map filename → (ds_name, rel_path) from VM's current layout
    vcenter_path_map: dict[str, tuple[str, str]] = {}
    for vmware_path, _ in _collect_vm_files(vm):
        try:
            bracket_end = vmware_path.index(']')
            ds_name = vmware_path[1:bracket_end]
            rel_path = vmware_path[bracket_end + 2:]
            if alt_datastore:
                ds_name = alt_datastore
            vcenter_path_map[os.path.basename(rel_path)] = (ds_name, rel_path)
        except (ValueError, IndexError):
            continue

    uploaded_bytes = 0
    for filename in os.listdir(backup_dir):
        local_path = os.path.join(backup_dir, filename)
        if not os.path.isfile(local_path):
            continue
        if filename not in vcenter_path_map:
            continue
        ds_name, rel_path = vcenter_path_map[filename]
        file_size = os.path.getsize(local_path)
        with open(local_path, 'rb') as f:
            sent = _put_file_to_vcenter(
                vcenter_host, cookie, ctx, dc_name, ds_name, rel_path,
                f, file_size, tracker, uploaded_bytes,
            )
            uploaded_bytes += sent

    return uploaded_bytes


def _restore_vm_smb(si, vm, host: str, username: str, password: str,
                    share: str, smb_job_path: str,
                    tracker: ProgressTracker | None = None,
                    alt_datastore: str | None = None) -> int:
    """
    Download each file from an SMB backup path into a temp buffer, then
    upload it to the vCenter datastore via HTTP PUT.
    Returns total bytes uploaded.
    """
    vcenter_host = si._stub.host.split(':')[0]
    cookie = si._stub.cookie
    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    content = si.RetrieveContent()
    dc_name = _find_datacenter_name(content, vm)

    vcenter_path_map: dict[str, tuple[str, str]] = {}
    for vmware_path, _ in _collect_vm_files(vm):
        try:
            bracket_end = vmware_path.index(']')
            ds_name = vmware_path[1:bracket_end]
            rel_path = vmware_path[bracket_end + 2:]
            if alt_datastore:
                ds_name = alt_datastore
            vcenter_path_map[os.path.basename(rel_path)] = (ds_name, rel_path)
        except (ValueError, IndexError):
            continue

    conn = _smb_connect(host, username, password)
    uploaded_bytes = 0
    try:
        entries = conn.listPath(share, smb_job_path)
        for entry in entries:
            if entry.filename in ('.', '..'):
                continue
            filename = entry.filename
            if filename not in vcenter_path_map:
                continue
            ds_name, rel_path = vcenter_path_map[filename]
            with tempfile.TemporaryFile() as tmp:
                conn.retrieveFile(share, f"{smb_job_path}/{filename}", tmp)
                file_size = tmp.seek(0, 2)
                tmp.seek(0)
                sent = _put_file_to_vcenter(
                    vcenter_host, cookie, ctx, dc_name, ds_name, rel_path,
                    tmp, file_size, tracker, uploaded_bytes,
                )
                uploaded_bytes += sent
    finally:
        try:
            conn.close()
        except Exception:
            pass

    return uploaded_bytes


def _restore_vm_ssh(si, vm, host: str, username: str, password: str,
                    remote_dir: str, tracker: ProgressTracker | None = None,
                    alt_datastore: str | None = None) -> int:
    """
    Download each file from a remote SSH backup directory into a temp file,
    then upload it to the vCenter datastore via HTTP PUT.
    Returns total bytes uploaded.
    """
    vcenter_host = si._stub.host.split(':')[0]
    cookie = si._stub.cookie
    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    content = si.RetrieveContent()
    dc_name = _find_datacenter_name(content, vm)

    vcenter_path_map: dict[str, tuple[str, str]] = {}
    for vmware_path, _ in _collect_vm_files(vm):
        try:
            bracket_end = vmware_path.index(']')
            ds_name = vmware_path[1:bracket_end]
            rel_path = vmware_path[bracket_end + 2:]
            if alt_datastore:
                ds_name = alt_datastore
            vcenter_path_map[os.path.basename(rel_path)] = (ds_name, rel_path)
        except (ValueError, IndexError):
            continue

    client = _ssh_connect(host, username, password)
    sftp = client.open_sftp()
    uploaded_bytes = 0

    try:
        try:
            entries = sftp.listdir(remote_dir)
        except FileNotFoundError:
            raise Exception(f"Backup directory not found on SSH server: {remote_dir}")

        for filename in entries:
            if filename not in vcenter_path_map:
                continue
            ds_name, rel_path = vcenter_path_map[filename]
            remote_path = f"{remote_dir.rstrip('/')}/{filename}"
            file_size = sftp.stat(remote_path).st_size
            with tempfile.TemporaryFile() as tmp:
                sftp.getfo(remote_path, tmp)
                tmp.seek(0)
                sent = _put_file_to_vcenter(
                    vcenter_host, cookie, ctx, dc_name, ds_name, rel_path,
                    tmp, file_size, tracker, uploaded_bytes,
                )
                uploaded_bytes += sent
    finally:
        try:
            sftp.close()
        except Exception:
            pass
        try:
            client.close()
        except Exception:
            pass

    return uploaded_bytes


# ── BackupService ─────────────────────────────────────────────────────────────

class JobCancelled(Exception):
    """The job's status was changed (e.g. by Stop) while it was running."""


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


class BackupService:
    def __init__(self):
        # Jobs executing in this process, including ones the user has stopped
        # but whose copy has not finished yet.
        self._active_jobs: set[int] = set()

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
            select(BackupJob).order_by(BackupJob.created_at.desc()).limit(20)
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
        """Update job progress message and commit."""
        job.progress_message = msg
        await db.commit()

    async def execute_job(self, db: AsyncSession, job_id: int) -> None:
        # A job that was stopped and retried may still be winding down. Leave it
        # pending; the executor picks it up again on a later cycle.
        if job_id in self._active_jobs:
            return
        self._active_jobs.add(job_id)
        try:
            await self._execute_job(db, job_id)
        finally:
            self._active_jobs.discard(job_id)

    async def _execute_job(self, db: AsyncSession, job_id: int) -> None:
        from app.services.vcenter import vcenter_service

        # 1. Load job; skip if not found or not pending
        result = await db.execute(select(BackupJob).where(BackupJob.id == job_id))
        job = result.scalar_one_or_none()
        if not job or job.status != JobStatus.pending:
            return

        # 2. Mark as running
        job.status = JobStatus.running
        job.start_time = datetime.now(timezone.utc)
        job.progress_message = "Starting..."
        await db.commit()
        await db.refresh(job)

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
                )
                total = sum(src.size(f.vmware_path) or f.size for f in files)
                return ref, vm_disks, files, src, total

            snapshot_ref, disks, plan, source, total_expected = (
                await loop.run_in_executor(None, _prepare))
            tracker = ProgressTracker(total_bytes=total_expected)
            job.total_size_bytes = total_expected
            await db.commit()

            # 11. An incremental may reuse disks from the previous backup, but
            #     only where CBT proves them unchanged. Fulls copy everything.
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
                if prev_job and prev_job.cbt_change_ids:
                    try:
                        prev_record = json.loads(prev_job.cbt_change_ids)
                    except ValueError:
                        prev_record = None

            def _job_folder(name: str, jid: int) -> str:
                safe_name = re.sub(r'[^\w\-.]', '_', name)
                return f"{safe_name}/job_{jid}"

            folder = _job_folder(job.vm_name, job.id)
            prev_folder = _job_folder(prev_job.vm_name, prev_job.id) if prev_job else None
            host = target.host or ""
            username = target.username or ""
            password = decrypt_value(target.password) if target.password else ""
            base = (target.path or "").rstrip("/")

            if target.type == TargetType.smb:
                share, _, subpath = (target.path or "").strip("/").partition("/")
                smb_dir = (f"/{subpath}" if subpath else "") + f"/{folder}"
                location = f"/{share}{smb_dir}"

                def _open_destination():
                    return transfer.SMBDestination(host, username, password, share, smb_dir)
            elif target.type == TargetType.ssh:
                location = f"{base}/{folder}"

                def _open_destination():
                    return transfer.SSHDestination(
                        host, username, password, location,
                        f"{base}/{prev_folder}" if prev_folder else None)
            elif target.type in (TargetType.local, TargetType.nfs):
                location = f"{base}/{folder}"

                def _open_destination():
                    return transfer.LocalDestination(
                        location, f"{base}/{prev_folder}" if prev_folder else None)
            else:
                raise Exception(f"Backing up to {target.type.value} targets is not supported")

            # 12. Copy and verify
            await self._progress(
                db, job,
                f"Backing up VM files to {target.name}...\n"
                f"server:{host or 'local'}\n"
                f"folder:{location}"
            )

            def _copy() -> int:
                dest = _open_destination()
                try:
                    return transfer.run_backup(
                        source, dest, vm, snapshot_ref, disks, plan, tracker, prev_record)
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

            # 14. Mark success, unless the job was stopped in the meantime
            await db.refresh(job)
            if job.status != JobStatus.running:
                raise JobCancelled()
            job.status = JobStatus.success
            job.end_time = datetime.now(timezone.utc)
            job.size_bytes = size_bytes
            job.error_message = f"Warning: {snapshot_error}"[:1024] if snapshot_error else None
            job.progress_message = None
            job.speed_samples = None
            cbt_record = transfer.build_cbt_record(disks) if group.use_cbt else None
            job.cbt_change_ids = json.dumps(cbt_record) if cbt_record else None
            await db.commit()

        except Exception as e:
            cancelled = isinstance(e, JobCancelled)
            error = str(e) or type(e).__name__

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
                    return  # status already set by whoever stopped the job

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
                from app.services.alerts import fire_alert
                from app.models.settings import AlertType
                await fire_alert(
                    db, AlertType.backup_failed,
                    f"Backup Failed: {job.vm_name}",
                    f"Job #{job.id} ({job.type.value}) failed at step:\n{job.progress_message or 'unknown'}\n\nError: {error[:512]}",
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
                            type=job.type,
                            retry_count=1,
                        ))
                        await db.commit()
                        print(f"Auto-retry queued for {job.vm_name} (job #{job.id})")
            except Exception as inner_e:
                print(f"Failed to record job failure for job {job_id}: {inner_e}")
            return

        # Outside the try: an alert problem must not undo a finished backup.
        try:
            from app.services.alerts import fire_alert
            from app.models.settings import AlertType
            body = (f"Job #{job.id} ({job.type.value}) completed successfully.\n"
                    f"Written: {size_bytes / 1073741824:.1f} GB")
            if snapshot_error:
                body += f"\n\nWarning: {snapshot_error}"
            await fire_alert(db, AlertType.backup_complete, f"Backup Complete: {job.vm_name}", body)
        except Exception as alert_err:
            print(f"Completion alert failed for job {job_id}: {alert_err}")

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
            remote_dir = f"{(target.path or '').rstrip('/')}/{safe_name}/job_{job.id}"

            def _list_ssh():
                import stat as _stat
                client = _ssh_connect(host, username, password)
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
        job.status = JobStatus.pending
        job.error_message = None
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
            job_remote_dir = f"{(target.path or '').rstrip('/')}/{safe_name}/job_{job.id}"

            def _delete_ssh():
                try:
                    client = _ssh_connect(host, username, password)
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
        from app.services.vcenter import vcenter_service

        result = await db.execute(select(BackupJob).where(BackupJob.id == job_id))
        job = result.scalar_one_or_none()
        if not job or job.status != JobStatus.pending:
            return

        job.status = JobStatus.running
        job.start_time = datetime.now(timezone.utc)
        job.progress_message = "Starting restore..."
        await db.commit()

        if not PYVMOMI_AVAILABLE:
            job.status = JobStatus.failed
            job.error_message = "pyVmomi is not installed; cannot execute restore"
            job.end_time = datetime.now(timezone.utc)
            await db.commit()
            return

        try:
            # Load source backup job
            if job.source_job_id is None:
                raise Exception("Restore job has no source_job_id")
            source_result = await db.execute(
                select(BackupJob).where(BackupJob.id == job.source_job_id)
            )
            source_job = source_result.scalar_one_or_none()
            if not source_job:
                raise Exception(f"Source backup job {job.source_job_id} not found")

            # Load vCenter server
            if job.vcenter_id is None:
                raise Exception("No vCenter server associated with this job")
            server_result = await db.execute(
                select(VCenterServer).where(VCenterServer.id == job.vcenter_id)
            )
            server = server_result.scalar_one_or_none()
            if not server:
                raise Exception(f"vCenter server with id={job.vcenter_id} not found")

            # Load group + target from the source job
            if source_job.group_id is None:
                raise Exception("Source backup job has no backup group")
            group_result = await db.execute(
                select(BackupGroup).where(BackupGroup.id == source_job.group_id)
            )
            group = group_result.scalar_one_or_none()
            if not group or not group.target_id:
                raise Exception("Source job's backup group has no target configured")
            target_result = await db.execute(
                select(BackupTarget).where(BackupTarget.id == group.target_id)
            )
            target = target_result.scalar_one_or_none()
            if not target or not target.path:
                raise Exception("Backup target not found or has no path configured")

            # Connect to vCenter
            await self._progress(db, job, f"Connecting to vCenter {server.host}...")
            si = await vcenter_service.connect(server)
            if not si:
                raise Exception(f"Could not connect to vCenter: {server.host}")

            loop = asyncio.get_event_loop()

            # Determine restore target VM (alternate or original)
            alt_vm_name = job.restore_vm_name
            alt_datastore = job.restore_datastore or None
            target_vm_name = alt_vm_name or job.vm_name

            if alt_vm_name:
                await self._progress(db, job, f"Locating alternate VM {alt_vm_name}...")
                vm = await loop.run_in_executor(None, lambda: _find_vm_by_name(si, alt_vm_name))
                if not vm:
                    raise Exception(f"Alternate VM '{alt_vm_name}' not found in vCenter {server.host}")
            else:
                await self._progress(db, job, f"Locating VM {job.vm_name}...")
                vm = await loop.run_in_executor(None, lambda: _find_vm_by_id(si, job.vm_id))
                if not vm:
                    raise Exception(f"VM id={job.vm_id} not found in vCenter {server.host}")

            # Power off VM
            await self._progress(db, job, f"Powering off VM {target_vm_name}...")
            await loop.run_in_executor(None, lambda: _power_off_vm(vm))

            # Remove all snapshots so disk pointers are clean
            await self._progress(db, job, "Removing all snapshots...")
            await loop.run_in_executor(None, lambda: _remove_all_snapshots(vm))

            # A restore overwrites disks behind CBT's back, so change IDs recorded
            # before it can no longer show what differs. Force a fresh copy next time.
            vm_ids = await loop.run_in_executor(
                None, lambda: [vm.summary.config.uuid, str(vm._moId)])
            await db.execute(
                update(BackupJob).where(BackupJob.vm_id.in_(vm_ids)).values(cbt_change_ids=None))
            await db.commit()

            tracker = ProgressTracker()

            async def _poll_progress():
                while True:
                    await asyncio.sleep(3)
                    job.size_bytes = tracker.bytes_done
                    await db.commit()

            src_safe = re.sub(r'[^\w\-.]', '_', source_job.vm_name)
            safe_name = src_safe  # backup files are stored under source VM's safe name

            if target.type == TargetType.smb:
                smb_host = target.host or ""
                smb_user = target.username or ""
                smb_pass = decrypt_value(target.password) if target.password else ""
                parts = (target.path or "").lstrip("/").split("/", 1)
                smb_share = parts[0]
                smb_base = (
                    ("/" + parts[1] if len(parts) > 1 else "")
                    + f"/{safe_name}/job_{source_job.id}"
                )
                await self._progress(db, job, f"Restoring VM files from {target.name}...")
                poll_task = asyncio.create_task(_poll_progress())
                try:
                    uploaded = await loop.run_in_executor(
                        None,
                        lambda: _restore_vm_smb(
                            si, vm, smb_host, smb_user, smb_pass, smb_share, smb_base,
                            tracker, alt_datastore
                        ),
                    )
                finally:
                    poll_task.cancel()
            elif target.type == TargetType.ssh:
                ssh_host = target.host or ""
                ssh_user = target.username or ""
                ssh_pass = decrypt_value(target.password) if target.password else ""
                ssh_backup_dir = f"{(target.path or '').rstrip('/')}/{safe_name}/job_{source_job.id}"
                await self._progress(db, job, f"Restoring VM files from {target.name}...")
                poll_task = asyncio.create_task(_poll_progress())
                try:
                    uploaded = await loop.run_in_executor(
                        None,
                        lambda: _restore_vm_ssh(
                            si, vm, ssh_host, ssh_user, ssh_pass, ssh_backup_dir,
                            tracker, alt_datastore
                        ),
                    )
                finally:
                    poll_task.cancel()
            else:
                backup_dir = os.path.join(target.path, safe_name, f"job_{source_job.id}")
                if not os.path.isdir(backup_dir):
                    raise Exception(f"Backup directory not found: {backup_dir}")
                await self._progress(db, job, f"Restoring VM files from {target.name}...")
                poll_task = asyncio.create_task(_poll_progress())
                try:
                    uploaded = await loop.run_in_executor(
                        None, lambda: _restore_vm_local(si, vm, backup_dir, tracker, alt_datastore)
                    )
                finally:
                    poll_task.cancel()

            # Mark success
            job.status = JobStatus.success
            job.end_time = datetime.now(timezone.utc)
            job.size_bytes = uploaded
            job.error_message = None
            job.progress_message = None
            await db.commit()

        except Exception as e:
            try:
                result2 = await db.execute(select(BackupJob).where(BackupJob.id == job_id))
                job = result2.scalar_one_or_none()
                if job:
                    job.status = JobStatus.failed
                    job.error_message = str(e)[:1024]
                    job.end_time = datetime.now(timezone.utc)
                    await db.commit()
            except Exception as inner_e:
                print(f"Failed to record restore failure for job {job_id}: {inner_e}")

    async def enforce_retention(self, db: AsyncSession, group_id: int, vm_id: str) -> None:
        """
        Delete old backup jobs (and their files) that exceed the group's retention policy.
        Enforces both max_backups count and retention_days age, whichever is stricter.
        Only applies to completed (success) non-restore jobs.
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
        q = select(BackupJob).order_by(BackupJob.created_at.desc())
        if vm_name:
            q = q.where(BackupJob.vm_name == vm_name)
        else:
            q = q.limit(limit).offset(offset)
        result = await db.execute(q)
        return result.scalars().all()

    def get_bandwidth_metrics(self):
        return {"data": []}


backup_service = BackupService()
