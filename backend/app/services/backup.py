import http.client as _http_client
import io
import json
import os
import re
import shlex
import shutil
import ssl
import subprocess
import tempfile
import time
import urllib.request
import urllib.parse
from typing import List, Optional
from datetime import datetime, timezone
import asyncio
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select, func, delete
from app.models.backup import BackupJob, BackupGroup, VMBackupAssignment, JobStatus, JobType
from app.models.vcenter import VCenterServer
from app.models.settings import BackupTarget, TargetType
from app.schemas.backup import BackupOverview, BackupJobRead, TriggerBackupRequest
from app.services.storage import (
    _smb_connect, _smb_makedirs, decrypt_value,
    _ssh_connect, _sftp_makedirs, _sftp_rm_recursive,
)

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


def _find_snapshot(vm, snapshot_name: str):
    """Return the snapshot moRef if a snapshot with this name exists, else None."""
    def search(snap_tree):
        for snap in snap_tree:
            if snap.name == snapshot_name:
                return snap.snapshot
            found = search(snap.childSnapshotList)
            if found:
                return found
        return None

    if not vm.snapshot:
        return None
    return search(vm.snapshot.rootSnapshotList)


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
        _wait_for_task(task)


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


def _get_snapshot_disk_info(snapshot_ref) -> dict:
    """
    Returns {basename(filename): [device_key, change_id]} for all VirtualDisk
    devices in the snapshot's VM config. Returns empty dict if CBT unavailable.
    """
    result = {}
    try:
        for device in snapshot_ref.config.hardware.device:
            if not isinstance(device, vim.vm.device.VirtualDisk):
                continue
            backing = device.backing
            change_id = getattr(backing, 'changeId', None)
            if not change_id:
                continue
            fname = os.path.basename(backing.fileName)
            result[fname] = [device.key, change_id]
    except Exception:
        pass
    return result


def _disk_has_changes(snapshot_ref, device_key: int, prev_change_id: str) -> bool:
    """
    Use CBT QueryChangedDiskAreas to check if any blocks changed since prev_change_id.
    Returns True if changed, or True if query fails (conservative fallback).
    """
    try:
        info = snapshot_ref.QueryChangedDiskAreas(device_key, 0, prev_change_id)
        return bool(info.changedArea)
    except Exception:
        return True  # conservative: assume changed if CBT query fails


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


def _get_http_file_size(url: str, cookie: str, ctx) -> int:
    """Send a HEAD request and return Content-Length (0 on failure)."""
    try:
        req = urllib.request.Request(url, method='HEAD')
        req.add_header('Cookie', cookie)
        with urllib.request.urlopen(req, context=ctx, timeout=30) as resp:
            return int(resp.headers.get('Content-Length', 0) or 0)
    except Exception:
        return 0


def _get_vm_actual_total_bytes(si, vm) -> int:
    """
    Use HTTP HEAD requests against vCenter's datastore API to get the real
    file sizes (i.e. the full virtual-disk extent, not thin-provisioned used).
    Falls back to layoutEx.size if HEAD fails.
    """
    files_info = _collect_vm_files(vm)
    vcenter_host = si._stub.host.split(':')[0]
    cookie = si._stub.cookie
    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    content = si.RetrieveContent()
    dc_name = _find_datacenter_name(content, vm)
    total = 0
    for vmware_path, fallback_size in files_info:
        try:
            bracket_end = vmware_path.index(']')
            ds_name = vmware_path[1:bracket_end]
            rel_path = vmware_path[bracket_end + 2:]
        except (ValueError, IndexError):
            total += fallback_size
            continue
        url = (
            f"https://{vcenter_host}/folder/"
            + urllib.parse.quote(rel_path)
            + "?dcPath=" + urllib.parse.quote(dc_name)
            + "&dsName=" + urllib.parse.quote(ds_name)
        )
        size = _get_http_file_size(url, cookie, ctx)
        total += size if size > 0 else fallback_size
    return total


def _backup_vm(si, vm, output_dir: str, tracker: ProgressTracker | None = None,
               prev_dir: str | None = None, snapshot_ref=None,
               prev_disk_info: dict | None = None) -> tuple[int, dict]:
    """
    Download the VM's base disk and config files from vCenter's datastore
    HTTP service. Uses sparse file writing: zero-filled 1 MB blocks are
    skipped (seek over them), drastically reducing stored size for thin-
    provisioned disks.

    If prev_dir is supplied, deduplication is applied:
    - With snapshot_ref + prev_disk_info (CBT mode): uses QueryChangedDiskAreas to
      detect unchanged disks — hardlinks them instead of downloading.
    - Otherwise: compares file sizes via HTTP HEAD for hardlink decisions.

    Returns (written_bytes, new_disk_info) where new_disk_info is
    {basename: [device_key, change_id]} from the snapshot (empty if no CBT).
    """
    os.makedirs(output_dir, exist_ok=True)

    vcenter_host = si._stub.host.split(':')[0]
    cookie = si._stub.cookie

    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE

    content = si.RetrieveContent()
    dc_name = _find_datacenter_name(content, vm)

    files_to_get = _collect_vm_files(vm)

    # Collect new CBT disk info from snapshot (empty if CBT not enabled)
    new_disk_info = _get_snapshot_disk_info(snapshot_ref) if snapshot_ref else {}

    downloaded_bytes = 0   # total bytes from HTTP (drives progress bar)
    written_bytes = 0      # non-zero bytes actually stored on disk

    for vmware_path, _ in files_to_get:
        try:
            bracket_end = vmware_path.index(']')
            ds_name = vmware_path[1:bracket_end]
            rel_path = vmware_path[bracket_end + 2:]
        except (ValueError, IndexError):
            continue

        url = (
            f"https://{vcenter_host}/folder/"
            + urllib.parse.quote(rel_path)
            + "?dcPath=" + urllib.parse.quote(dc_name)
            + "&dsName=" + urllib.parse.quote(ds_name)
        )

        req = urllib.request.Request(url)
        req.add_header('Cookie', cookie)

        filename = os.path.basename(rel_path)
        file_out = os.path.join(output_dir, filename)

        # --- Deduplication against previous backup (CBT or size-based) ---
        if prev_dir:
            prev_file = os.path.join(prev_dir, filename)
            if os.path.isfile(prev_file):
                unchanged = False
                if snapshot_ref and prev_disk_info and filename in prev_disk_info:
                    # CBT mode: query changed disk areas
                    prev_key, prev_cid = prev_disk_info[filename]
                    new_info = new_disk_info.get(filename)
                    if new_info:
                        new_key = new_info[0]
                        unchanged = not _disk_has_changes(snapshot_ref, new_key, prev_cid)
                else:
                    # Size-based fallback
                    content_length = _get_http_file_size(url, cookie, ctx)
                    if content_length > 0 and os.path.getsize(prev_file) == content_length:
                        unchanged = True
                        downloaded_bytes += content_length

                if unchanged:
                    os.link(prev_file, file_out)
                    if not (snapshot_ref and prev_disk_info and filename in prev_disk_info):
                        pass  # downloaded_bytes already updated above for size-based
                    else:
                        # For CBT path, use prev file size for progress tracking
                        downloaded_bytes += os.path.getsize(prev_file)
                    if tracker:
                        tracker.bytes_done = downloaded_bytes
                    continue  # skip full download — file is unchanged

        try:
            with urllib.request.urlopen(req, context=ctx, timeout=7200) as resp:
                with open(file_out, 'wb') as f:
                    file_pos = 0
                    while True:
                        chunk = resp.read(1024 * 1024)
                        if not chunk:
                            break
                        downloaded_bytes += len(chunk)
                        if tracker:
                            tracker.bytes_done = downloaded_bytes
                        # Sparse write: skip zero-filled blocks
                        if chunk == _ZERO_1MB[:len(chunk)]:
                            file_pos += len(chunk)
                        else:
                            if f.tell() != file_pos:
                                f.seek(file_pos)
                            f.write(chunk)
                            written_bytes += len(chunk)
                            file_pos += len(chunk)
                    # Ensure file is truncated/extended to the correct logical size
                    f.truncate(file_pos)
        except urllib.error.HTTPError as e:
            if e.code == 404:
                continue
            raise

    return written_bytes, new_disk_info


class _CountingReader:
    """Wraps a readable to count bytes as pysmb streams it to the share."""
    def __init__(self, source, tracker: ProgressTracker | None = None, base: int = 0):
        self.source = source
        self.tracker = tracker
        self.base = base   # bytes already transferred before this file
        self.total = 0

    def read(self, n=-1):
        chunk = self.source.read(n)
        self.total += len(chunk)
        if self.tracker:
            self.tracker.bytes_done = self.base + self.total
        return chunk


def _backup_vm_smb(si, vm, host: str, username: str, password: str,
                   share: str, base_subpath: str,
                   tracker: ProgressTracker | None = None) -> int:
    """
    Stream VM files from vCenter directly to an SMB share via pysmb.
    Uses sparse SMB writes: contiguous non-zero regions are buffered (up to
    64 MB) then written at the correct offset via storeFileFromOffset.
    Zero-only blocks are skipped; after all chunks the file is extended to
    its correct logical size by writing one byte at the final position.

    Returns bytes actually written (excluding zero holes).
    """
    vcenter_host = si._stub.host.split(':')[0]
    cookie = si._stub.cookie

    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE

    content = si.RetrieveContent()
    dc_name = _find_datacenter_name(content, vm)

    files_to_get = _collect_vm_files(vm)

    conn = _smb_connect(host, username, password)
    _smb_makedirs(conn, share, base_subpath)

    downloaded_bytes = 0
    written_bytes = 0
    _MAX_BUF = 64 * 1024 * 1024  # flush non-zero buffer at 64 MB

    try:
        for vmware_path, _ in files_to_get:
            try:
                bracket_end = vmware_path.index(']')
                ds_name = vmware_path[1:bracket_end]
                rel_path = vmware_path[bracket_end + 2:]
            except (ValueError, IndexError):
                continue

            url = (
                f"https://{vcenter_host}/folder/"
                + urllib.parse.quote(rel_path)
                + "?dcPath=" + urllib.parse.quote(dc_name)
                + "&dsName=" + urllib.parse.quote(ds_name)
            )
            req = urllib.request.Request(url)
            req.add_header('Cookie', cookie)

            filename = os.path.basename(rel_path)
            smb_file_path = f"{base_subpath.rstrip('/')}/{filename}"

            try:
                with urllib.request.urlopen(req, context=ctx, timeout=7200) as resp:
                    file_offset = 0        # current logical position in the file
                    buf = io.BytesIO()     # buffer for current non-zero region
                    buf_start = None       # file offset where this buffer starts
                    file_logical_size = 0  # total logical size seen so far

                    def _flush_buf():
                        nonlocal written_bytes
                        if buf_start is not None and buf.tell() > 0:
                            data = buf.getvalue()
                            conn.storeFileFromOffset(share, smb_file_path,
                                                     io.BytesIO(data), buf_start)
                            written_bytes += len(data)
                            buf.seek(0); buf.truncate()

                    while True:
                        chunk = resp.read(1024 * 1024)
                        if not chunk:
                            break
                        downloaded_bytes += len(chunk)
                        if tracker:
                            tracker.bytes_done = downloaded_bytes

                        is_zero = (chunk == _ZERO_1MB[:len(chunk)])
                        if is_zero:
                            _flush_buf()
                            buf_start = None
                        else:
                            if buf_start is None:
                                buf_start = file_offset
                            buf.write(chunk)
                            if buf.tell() >= _MAX_BUF:
                                _flush_buf()
                                buf_start = None

                        file_offset += len(chunk)
                        file_logical_size = file_offset

                    _flush_buf()

                    # Extend file to correct logical size if last region was zeros
                    if file_logical_size > 0:
                        conn.storeFileFromOffset(share, smb_file_path,
                                                 io.BytesIO(b'\x00'),
                                                 file_logical_size - 1)

            except urllib.error.HTTPError as e:
                if e.code == 404:
                    continue
                raise
    finally:
        try:
            conn.close()
        except Exception:
            pass

    return written_bytes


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


def _backup_vm_ssh(si, vm, host: str, username: str, password: str,
                   remote_dir: str, tracker: ProgressTracker | None = None,
                   prev_remote_dir: str | None = None, snapshot_ref=None,
                   prev_disk_info: dict | None = None) -> tuple[int, dict]:
    """
    Stream VM files from vCenter directly to a remote server via SFTP.
    Uses sparse writes: zero 1 MB blocks are skipped using seek() so the
    remote filesystem can store them as holes if supported.

    If prev_remote_dir is supplied, unchanged files are hardlinked on the
    remote server (via `ln`). With snapshot_ref + prev_disk_info (CBT mode),
    CBT is used for change detection instead of file-size comparison.

    Returns (written_bytes, new_disk_info).
    """
    vcenter_host = si._stub.host.split(':')[0]
    cookie = si._stub.cookie

    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE

    content = si.RetrieveContent()
    dc_name = _find_datacenter_name(content, vm)
    files_to_get = _collect_vm_files(vm)

    client = _ssh_connect(host, username, password)
    sftp = client.open_sftp()
    _sftp_makedirs(sftp, remote_dir)

    # Collect new CBT disk info from snapshot (empty if CBT not enabled)
    new_disk_info = _get_snapshot_disk_info(snapshot_ref) if snapshot_ref else {}

    downloaded_bytes = 0
    written_bytes = 0

    try:
        for vmware_path, _ in files_to_get:
            try:
                bracket_end = vmware_path.index(']')
                ds_name = vmware_path[1:bracket_end]
                rel_path = vmware_path[bracket_end + 2:]
            except (ValueError, IndexError):
                continue

            url = (
                f"https://{vcenter_host}/folder/"
                + urllib.parse.quote(rel_path)
                + "?dcPath=" + urllib.parse.quote(dc_name)
                + "&dsName=" + urllib.parse.quote(ds_name)
            )
            req = urllib.request.Request(url)
            req.add_header('Cookie', cookie)

            filename = os.path.basename(rel_path)
            remote_path = f"{remote_dir.rstrip('/')}/{filename}"

            # --- Deduplication against previous backup (CBT or size-based) ---
            if prev_remote_dir:
                prev_remote_path = f"{prev_remote_dir.rstrip('/')}/{filename}"
                try:
                    prev_stat = sftp.stat(prev_remote_path)
                    unchanged = False

                    if snapshot_ref and prev_disk_info and filename in prev_disk_info:
                        # CBT mode
                        prev_key, prev_cid = prev_disk_info[filename]
                        new_info = new_disk_info.get(filename)
                        if new_info:
                            unchanged = not _disk_has_changes(snapshot_ref, new_info[0], prev_cid)
                    else:
                        # Size-based fallback
                        content_length = _get_http_file_size(url, cookie, ctx)
                        if content_length > 0 and prev_stat.st_size == content_length:
                            unchanged = True
                            downloaded_bytes += content_length

                    if unchanged:
                        _, stdout, _ = client.exec_command(
                            f"ln -- {shlex.quote(prev_remote_path)} {shlex.quote(remote_path)}"
                        )
                        if stdout.channel.recv_exit_status() == 0:
                            if not (snapshot_ref and prev_disk_info and filename in prev_disk_info):
                                pass  # downloaded_bytes already updated for size-based
                            else:
                                downloaded_bytes += prev_stat.st_size or 0
                            if tracker:
                                tracker.bytes_done = downloaded_bytes
                            continue  # skip full download — file is unchanged
                except Exception:
                    pass  # fall through to full download

            try:
                with urllib.request.urlopen(req, context=ctx, timeout=7200) as resp:
                    file_pos = 0
                    with sftp.file(remote_path, 'wb') as f:
                        while True:
                            chunk = resp.read(1024 * 1024)
                            if not chunk:
                                break
                            downloaded_bytes += len(chunk)
                            if tracker:
                                tracker.bytes_done = downloaded_bytes

                            if chunk == _ZERO_1MB[:len(chunk)]:
                                file_pos += len(chunk)
                            else:
                                if f.tell() != file_pos:
                                    f.seek(file_pos)
                                f.write(chunk)
                                written_bytes += len(chunk)
                                file_pos += len(chunk)

                        # Ensure the file has the correct logical size
                        if file_pos > 0:
                            f.truncate(file_pos)

            except urllib.error.HTTPError as e:
                if e.code == 404:
                    continue
                raise
    finally:
        try:
            sftp.close()
        except Exception:
            pass
        try:
            client.close()
        except Exception:
            pass

    return written_bytes, new_disk_info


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

class BackupService:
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
        vm = None
        si = None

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

            # 7. Enable CBT if configured (must happen before snapshot)
            if group.use_cbt:
                await self._progress(db, job, "Enabling Changed Block Tracking (CBT)...")
                try:
                    await loop.run_in_executor(None, lambda: _enable_cbt(vm))
                except Exception as cbt_err:
                    # CBT failure is non-fatal; log and continue without CBT
                    print(f"CBT enable warning for {job.vm_name}: {cbt_err}")

            # 8. Create or reuse snapshot (reuse if container restarted mid-job)
            existing_snap = await loop.run_in_executor(None, lambda: _find_snapshot(vm, snapshot_name))
            if existing_snap:
                await self._progress(db, job, f"Resuming from existing snapshot {snapshot_name}...")
            else:
                await self._progress(db, job, f"Creating VMware snapshot {snapshot_name}...")
                await loop.run_in_executor(None, lambda: _take_snapshot(vm, snapshot_name))

            # Get snapshot reference for CBT queries
            snapshot_ref = await loop.run_in_executor(None, lambda: _find_snapshot(vm, snapshot_name))

            # 9. Get actual total size via HTTP HEAD (accounts for thin→thick expansion)
            await self._progress(db, job, "Calculating backup size...")
            total_expected = await loop.run_in_executor(
                None, lambda: _get_vm_actual_total_bytes(si, vm)
            )
            tracker = ProgressTracker(total_bytes=total_expected)
            job.total_size_bytes = total_expected
            await db.commit()

            # 10. Download base disk + config files to the destination target
            safe_name = re.sub(r'[^\w\-.]', '_', job.vm_name)

            # Find previous successful job for hardlink-based deduplication
            prev_job_result = await db.execute(
                select(BackupJob).where(
                    BackupJob.vm_id == job.vm_id,
                    BackupJob.group_id == job.group_id,
                    BackupJob.status == JobStatus.success,
                    BackupJob.type != JobType.restore,
                ).order_by(BackupJob.end_time.desc()).limit(1)
            )
            prev_job = prev_job_result.scalar_one_or_none()

            # Load previous CBT disk info for CBT-aware incremental deduplication
            prev_disk_info = None
            if group.use_cbt and prev_job and prev_job.cbt_change_ids:
                try:
                    prev_disk_info = json.loads(prev_job.cbt_change_ids)
                except Exception:
                    prev_disk_info = None

            async def _poll_progress():
                """Commit tracker.bytes_done + speed samples to DB every 3 seconds."""
                samples: list = []
                while True:
                    await asyncio.sleep(3)
                    now = int(time.time())
                    bytes_done = tracker.bytes_done
                    job.size_bytes = bytes_done
                    samples.append([now, bytes_done])
                    if len(samples) > 20:
                        samples = samples[-20:]
                    job.speed_samples = json.dumps(samples)
                    await db.commit()

            if target.type == TargetType.smb:
                smb_host = target.host or ""
                smb_user = target.username or ""
                smb_pass = decrypt_value(target.password) if target.password else ""
                parts = (target.path or "").lstrip("/").split("/", 1)
                smb_share = parts[0]
                smb_base = ("/" + parts[1] if len(parts) > 1 else "") + f"/{safe_name}/job_{job.id}"
                await self._progress(
                    db, job,
                    f"Backing up VM files to {target.name}...\n"
                    f"server:{smb_host}\n"
                    f"folder:/{smb_share}{smb_base}"
                )
                poll_task = asyncio.create_task(_poll_progress())
                try:
                    size_bytes = await loop.run_in_executor(
                        None,
                        lambda: _backup_vm_smb(si, vm, smb_host, smb_user, smb_pass, smb_share, smb_base, tracker),
                    )
                    new_disk_info = {}  # SMB has no hardlink dedup; no CBT disk info stored
                finally:
                    poll_task.cancel()
            elif target.type == TargetType.ssh:
                ssh_host = target.host or ""
                ssh_user = target.username or ""
                ssh_pass = decrypt_value(target.password) if target.password else ""
                remote_dir = f"{(target.path or '').rstrip('/')}/{safe_name}/job_{job.id}"
                prev_safe = re.sub(r'[^\w\-.]', '_', prev_job.vm_name) if prev_job else None
                prev_remote_dir = (
                    f"{(target.path or '').rstrip('/')}/{prev_safe}/job_{prev_job.id}"
                    if prev_job else None
                )
                await self._progress(
                    db, job,
                    f"Backing up VM files to {target.name}...\n"
                    f"server:{ssh_host}\n"
                    f"folder:{remote_dir}"
                )
                poll_task = asyncio.create_task(_poll_progress())
                try:
                    size_bytes, new_disk_info = await loop.run_in_executor(
                        None,
                        lambda: _backup_vm_ssh(
                            si, vm, ssh_host, ssh_user, ssh_pass, remote_dir, tracker,
                            prev_remote_dir, snapshot_ref, prev_disk_info,
                        ),
                    )
                finally:
                    poll_task.cancel()
            else:
                output_dir = os.path.join(target.path, safe_name, f"job_{job.id}")
                prev_safe = re.sub(r'[^\w\-.]', '_', prev_job.vm_name) if prev_job else None
                prev_dir = (
                    os.path.join(target.path, prev_safe, f"job_{prev_job.id}")
                    if prev_job else None
                )
                server_label = target.host or "local"
                await self._progress(
                    db, job,
                    f"Backing up VM files to {target.name}...\n"
                    f"server:{server_label}\n"
                    f"folder:{output_dir}"
                )
                poll_task = asyncio.create_task(_poll_progress())
                try:
                    size_bytes, new_disk_info = await loop.run_in_executor(
                        None, lambda: _backup_vm(
                            si, vm, output_dir, tracker, prev_dir, snapshot_ref, prev_disk_info
                        )
                    )
                finally:
                    poll_task.cancel()

            # 11. Remove the snapshot now that download is complete
            await self._progress(db, job, f"Removing snapshot {snapshot_name}...")
            await loop.run_in_executor(None, lambda: _remove_snapshot_by_name(vm, snapshot_name))

            # 12. Mark success
            job.status = JobStatus.success
            job.end_time = datetime.now(timezone.utc)
            job.size_bytes = size_bytes
            job.error_message = None
            job.progress_message = None
            job.speed_samples = None
            # Store CBT change IDs for next incremental
            if group.use_cbt and new_disk_info:
                job.cbt_change_ids = json.dumps(new_disk_info)
            await db.commit()

            from app.services.alerts import fire_alert
            from app.models.settings import AlertType
            size_str = f"{size_bytes / 1073741824:.1f} GB" if size_bytes else "deduplicated"
            await fire_alert(
                db, AlertType.backup_complete,
                f"Backup Complete: {job.vm_name}",
                f"Job #{job.id} ({job.type}) completed successfully.\nSize: {size_str}",
            )

        except Exception as e:
            try:
                result2 = await db.execute(select(BackupJob).where(BackupJob.id == job_id))
                job = result2.scalar_one_or_none()
                if job:
                    job.status = JobStatus.failed
                    job.error_message = str(e)[:1024]
                    job.end_time = datetime.now(timezone.utc)
                    await db.commit()
                    from app.services.alerts import fire_alert
                    from app.models.settings import AlertType
                    await fire_alert(
                        db, AlertType.backup_failed,
                        f"Backup Failed: {job.vm_name}",
                        f"Job #{job.id} ({job.type}) failed at step:\n{job.progress_message or 'unknown'}\n\nError: {str(e)[:512]}",
                    )
                    # Auto-retry: create a new pending job if group.auto_retry and first attempt
                    if job.retry_count < 1:
                        try:
                            grp_result = await db.execute(
                                select(BackupGroup).where(BackupGroup.id == job.group_id)
                            )
                            grp = grp_result.scalar_one_or_none()
                            if grp and grp.auto_retry:
                                retry = BackupJob(
                                    group_id=job.group_id,
                                    vm_name=job.vm_name,
                                    vm_id=job.vm_id,
                                    vcenter_id=job.vcenter_id,
                                    status=JobStatus.pending,
                                    type=job.type,
                                    retry_count=1,
                                )
                                db.add(retry)
                                await db.commit()
                                print(f"Auto-retry queued for {job.vm_name} (job #{job.id})")
                        except Exception as re_err:
                            print(f"Auto-retry scheduling error: {re_err}")
            except Exception as inner_e:
                print(f"Failed to record job failure for job {job_id}: {inner_e}")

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
