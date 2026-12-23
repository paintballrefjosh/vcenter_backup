"""
Copying a VM's files from the vCenter datastore to a backup destination.

Rules this module enforces, because breaking any of them produces a backup that
looks successful but cannot be trusted:

* A disk may only be hardlinked from the previous backup when Changed Block
  Tracking proves it has not changed. File size proves nothing: virtual disks
  have a fixed size.
* Every file must arrive complete. A short download, a missing disk or a stored
  file of the wrong size is an error, never a success.
* A job always writes into an empty directory. Files left by an earlier attempt
  may be hardlinks into an older backup, so they are unlinked and never opened
  for writing.

Everything here is synchronous and runs in an executor thread.
"""
import http.client
import io
import os
import re
import shlex
import shutil
import ssl
import stat
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from typing import Callable, List, Optional

from app.services.storage import (
    _smb_connect, _smb_makedirs, _sftp_makedirs, _sftp_rm_recursive, _ssh_connect,
)

CHUNK_SIZE = 1024 * 1024
_ZERO_CHUNK = bytes(CHUNK_SIZE)

# Format marker for BackupJob.cbt_change_ids. Records written before this format
# existed belong to backups made with size-based matching, whose disk contents
# can't be trusted, so they must never be used as a base for deduplication.
CBT_FORMAT_VERSION = 2


# ── Planning: which files make up the VM ──────────────────────────────────────

@dataclass
class BackupFile:
    vmware_path: str                    # "[datastore] folder/file.vmdk"
    size: int                           # size reported by vSphere (estimate)
    required: bool = True               # a 404 fails the backup
    device_key: Optional[int] = None    # set for disk data (extent) files only

    @property
    def filename(self) -> str:
        return os.path.basename(split_datastore_path(self.vmware_path)[1])


@dataclass
class DiskInfo:
    device_key: int
    descriptor: str                     # datastore path of the frozen descriptor
    capacity: int
    change_id: Optional[str]


def split_datastore_path(vmware_path: str) -> tuple[str, str]:
    """'[ds] a/b.vmdk' → ('ds', 'a/b.vmdk')"""
    end = vmware_path.find(']')
    if not vmware_path.startswith('[') or end < 0:
        raise Exception(f"Unrecognised datastore path: {vmware_path}")
    return vmware_path[1:end], vmware_path[end + 1:].lstrip()


def _virtual_disks(config) -> list:
    # Virtual disks are the only devices that carry a capacity.
    return [d for d in config.hardware.device if hasattr(d, 'capacityInKB')]


def disks_running_on_snapshots(vm) -> List[str]:
    """
    Paths of disks whose current state lives in a snapshot delta. The base
    files of such a disk hold old data, so backing them up is not a backup of
    the VM as it is now.
    """
    return [
        d.backing.fileName for d in _virtual_disks(vm.config)
        if getattr(d.backing, 'parent', None) is not None
    ]


def get_snapshot_disks(snapshot_ref) -> List[DiskInfo]:
    """The VM's disks exactly as frozen by the snapshot."""
    disks = []
    for d in _virtual_disks(snapshot_ref.config):
        disks.append(DiskInfo(
            device_key=d.key,
            descriptor=d.backing.fileName,
            capacity=getattr(d, 'capacityInBytes', None) or d.capacityInKB * 1024,
            change_id=getattr(d.backing, 'changeId', None) or None,
        ))
    return disks


def plan_backup(vm, disks: List[DiskInfo]) -> List[BackupFile]:
    """
    List every file needed for the backup. Raises if any disk's files can't be
    located, or if two files would be stored under the same name.
    """
    layout = vm.layoutEx
    by_key = {f.key: f for f in layout.file}
    plan: List[BackupFile] = []
    planned: set[str] = set()

    def add(item: BackupFile) -> None:
        if item.vmware_path not in planned:
            planned.add(item.vmware_path)
            plan.append(item)

    for f in layout.file:
        if f.type not in ('config', 'nvram') or 'snapshot' in os.path.basename(f.name).lower():
            continue
        add(BackupFile(f.name, f.size or 0, required=f.name.lower().endswith('.vmx')))

    disk_layouts = {d.key: d for d in (layout.disk or [])}
    for disk in disks:
        # The chain has one unit per snapshot level. Pick the unit that holds
        # the frozen descriptor, rather than guessing from file names.
        unit = None
        if disk.device_key in disk_layouts:
            for candidate in disk_layouts[disk.device_key].chain:
                files = [by_key[k] for k in candidate.fileKey if k in by_key]
                if any(f.name == disk.descriptor for f in files):
                    unit = files
                    break
        if not unit:
            raise Exception(f"vSphere does not list the files for disk {disk.descriptor}")

        extents = 0
        for f in unit:
            if f.name.lower().endswith('-ctk.vmdk'):
                continue  # change-tracking data, only meaningful to the live VM
            if f.type == 'diskExtent':
                extents += 1
                add(BackupFile(f.name, f.size or 0, device_key=disk.device_key))
            elif f.type == 'diskDescriptor':
                add(BackupFile(f.name, f.size or 0))
        if not extents:
            raise Exception(f"No data file found for disk {disk.descriptor}")

    names: dict[str, str] = {}
    for item in plan:
        other = names.setdefault(item.filename.lower(), item.vmware_path)
        if other != item.vmware_path:
            raise Exception(
                f"Cannot back up this VM safely: '{other}' and '{item.vmware_path}' "
                "have the same file name and would overwrite each other"
            )
    return plan


# ── Changed Block Tracking ────────────────────────────────────────────────────

def disk_unchanged(vm, snapshot_ref, disk: DiskInfo, prev_change_id: str) -> bool:
    """
    True only if vSphere confirms that no block of the disk changed since
    prev_change_id. Any doubt or error means False, i.e. copy the disk.
    """
    try:
        offset = 0
        # One reply may describe only part of a disk, so walk to the end.
        while offset < disk.capacity:
            info = vm.QueryChangedDiskAreas(snapshot_ref, disk.device_key, offset, prev_change_id)
            if info.changedArea:
                return False
            next_offset = info.startOffset + info.length
            if next_offset <= offset:
                return False
            offset = next_offset
        return disk.capacity > 0
    except Exception as e:
        print(f"CBT query failed for {disk.descriptor}, copying the whole disk: {e}")
        return False


def build_cbt_record(disks: List[DiskInfo]) -> Optional[dict]:
    """Value to store in BackupJob.cbt_change_ids after a verified backup."""
    ids = {d.descriptor: [d.device_key, d.change_id] for d in disks if d.change_id}
    return {"version": CBT_FORMAT_VERSION, "disks": ids} if ids else None


def previous_change_id(record, disk: DiskInfo) -> Optional[str]:
    """Look up a disk's change ID in a stored record; None if not usable."""
    if not isinstance(record, dict) or record.get("version") != CBT_FORMAT_VERSION:
        return None
    entry = (record.get("disks") or {}).get(disk.descriptor)
    if not entry or entry[0] != disk.device_key:
        return None
    return entry[1]


# ── Source: vCenter datastore over HTTPS ──────────────────────────────────────

class DatastoreSource:
    def __init__(self, base_url: str, cookie: str, dc_name: str):
        self.base_url = base_url
        self.cookie = cookie
        self.dc_name = dc_name
        self.ctx = ssl.create_default_context()
        self.ctx.check_hostname = False
        self.ctx.verify_mode = ssl.CERT_NONE

    def _request(self, vmware_path: str, method: str) -> urllib.request.Request:
        ds_name, rel_path = split_datastore_path(vmware_path)
        url = (
            f"{self.base_url}/folder/" + urllib.parse.quote(rel_path)
            + "?dcPath=" + urllib.parse.quote(self.dc_name)
            + "&dsName=" + urllib.parse.quote(ds_name)
        )
        return urllib.request.Request(url, method=method, headers={'Cookie': self.cookie})

    def open(self, vmware_path: str):
        return urllib.request.urlopen(
            self._request(vmware_path, 'GET'), context=self.ctx, timeout=7200)

    def size(self, vmware_path: str) -> int:
        """Content-Length from a HEAD request, 0 if unknown."""
        try:
            with urllib.request.urlopen(
                self._request(vmware_path, 'HEAD'), context=self.ctx, timeout=30
            ) as resp:
                return int(resp.headers.get('Content-Length') or 0)
        except Exception:
            return 0


    def put(self, vmware_path: str, reader, size: int, on_bytes: Callable[[int], None]) -> None:
        """Overwrite a datastore file with exactly `size` bytes from reader."""
        url = urllib.parse.urlsplit(self._request(vmware_path, 'PUT').full_url)
        if url.scheme == 'https':
            conn = http.client.HTTPSConnection(url.netloc, context=self.ctx, timeout=7200)
        else:
            conn = http.client.HTTPConnection(url.netloc, timeout=7200)
        name = os.path.basename(url.path)
        try:
            conn.putrequest('PUT', f"{url.path}?{url.query}")
            conn.putheader('Cookie', self.cookie)
            conn.putheader('Content-Type', 'application/octet-stream')
            conn.putheader('Content-Length', str(size))
            conn.endheaders()
            sent = 0
            while sent < size:
                chunk = reader.read(min(CHUNK_SIZE, size - sent))
                if not chunk:
                    raise Exception(f"Backup file for {name} ended after {sent} of {size} bytes")
                conn.send(chunk)
                sent += len(chunk)
                on_bytes(len(chunk))
            resp = conn.getresponse()
            resp.read()
            if resp.status not in (200, 201, 204):
                raise Exception(f"Upload of {name} failed: HTTP {resp.status} {resp.reason}")
        finally:
            conn.close()


# ── Destinations ──────────────────────────────────────────────────────────────
#
# Interface:
#   prepare()               make the job directory exist and be empty
#   create(name)            start a new file; returns a writer with
#                           write_at(offset, data) and finish(total_size)
#   stored_size(name)       size of a file in this job's directory
#   link_previous(name, n)  hardlink from the previous backup if it holds this
#                           file with exactly n bytes; False if not possible
#   list_files()            {name: size} of the files in this job's directory
#   open_read(name)         object with read(n) and close()
#   close()

class _FileWriter:
    """Sparse writer over any seekable file object (local or SFTP)."""
    def __init__(self, f):
        self.f = f
        self.pos = 0

    def write_at(self, offset: int, data: bytes) -> None:
        if self.pos != offset:
            self.f.seek(offset)
        self.f.write(data)
        self.pos = offset + len(data)

    def finish(self, total_size: int) -> None:
        self.f.flush()
        self.f.truncate(total_size)  # materialise a trailing hole
        self.f.close()

    def abort(self) -> None:
        self.f.close()


class LocalDestination:
    def __init__(self, job_dir: str, prev_dir: Optional[str] = None):
        self.job_dir = job_dir
        self.prev_dir = prev_dir

    def prepare(self) -> None:
        if os.path.isdir(self.job_dir):
            shutil.rmtree(self.job_dir)
        os.makedirs(self.job_dir)

    def create(self, name: str) -> _FileWriter:
        # 'x' refuses to open an existing file, which could be a hardlink.
        return _FileWriter(open(os.path.join(self.job_dir, name), 'xb'))

    def stored_size(self, name: str) -> int:
        return os.path.getsize(os.path.join(self.job_dir, name))

    def link_previous(self, name: str, size: int) -> bool:
        if not self.prev_dir:
            return False
        prev = os.path.join(self.prev_dir, name)
        try:
            if os.path.getsize(prev) != size:
                return False
            os.link(prev, os.path.join(self.job_dir, name))
            return True
        except OSError:
            return False

    def list_files(self) -> dict[str, int]:
        with os.scandir(self.job_dir) as it:
            return {e.name: e.stat().st_size for e in it if e.is_file()}

    def open_read(self, name: str):
        return open(os.path.join(self.job_dir, name), 'rb')

    def close(self) -> None:
        pass


class _SFTPReader:
    """Sequential reader that fetches a bounded window of blocks in parallel."""
    WINDOW = 16

    def __init__(self, f, size: int):
        self.f, self.size, self.pos = f, size, 0
        self.buf = b''

    def read(self, n: int) -> bytes:
        if not self.buf and self.pos < self.size:
            end = min(self.size, self.pos + self.WINDOW * CHUNK_SIZE)
            blocks = [(o, min(CHUNK_SIZE, end - o)) for o in range(self.pos, end, CHUNK_SIZE)]
            self.buf = memoryview(b''.join(self.f.readv(blocks)))
            self.pos = end
        out, self.buf = self.buf[:n], self.buf[n:]
        return bytes(out)

    def close(self) -> None:
        self.f.close()


class SSHDestination:
    def __init__(self, host: str, username: str, password: str,
                 job_dir: str, prev_dir: Optional[str] = None):
        self.job_dir = job_dir.rstrip('/')
        self.prev_dir = prev_dir.rstrip('/') if prev_dir else None
        self.client = _ssh_connect(host, username, password)
        self.client.get_transport().set_keepalive(30)
        self.sftp = self.client.open_sftp()

    def prepare(self) -> None:
        _sftp_rm_recursive(self.sftp, self.job_dir)
        _sftp_makedirs(self.sftp, self.job_dir)

    def create(self, name: str) -> _FileWriter:
        # 'x' refuses to open an existing file, which could be a hardlink.
        return _FileWriter(self.sftp.file(f"{self.job_dir}/{name}", 'wbx'))

    def stored_size(self, name: str) -> int:
        return self.sftp.stat(f"{self.job_dir}/{name}").st_size

    def link_previous(self, name: str, size: int) -> bool:
        if not self.prev_dir:
            return False
        prev = f"{self.prev_dir}/{name}"
        try:
            if self.sftp.stat(prev).st_size != size:
                return False
        except FileNotFoundError:
            return False
        _, stdout, _ = self.client.exec_command(
            f"ln -- {shlex.quote(prev)} {shlex.quote(f'{self.job_dir}/{name}')}"
        )
        return stdout.channel.recv_exit_status() == 0

    def list_files(self) -> dict[str, int]:
        return {a.filename: a.st_size for a in self.sftp.listdir_attr(self.job_dir)
                if stat.S_ISREG(a.st_mode)}

    def open_read(self, name: str) -> _SFTPReader:
        return _SFTPReader(self.sftp.file(f"{self.job_dir}/{name}", 'rb'), self.stored_size(name))

    def close(self) -> None:
        for conn in (self.sftp, self.client):
            try:
                conn.close()
            except Exception:
                pass


class _SMBWriter:
    """Buffers contiguous data and writes it at its offset, leaving zeros out."""
    MAX_BUFFER = 64 * 1024 * 1024

    def __init__(self, conn, share: str, path: str):
        self.conn, self.share, self.path = conn, share, path
        self.buf = io.BytesIO()
        self.buf_start = 0
        self.written_end = 0
        conn.storeFile(share, path, io.BytesIO(b''))

    def _flush(self) -> None:
        length = self.buf.tell()
        if length:
            self.buf.seek(0)
            self.conn.storeFileFromOffset(self.share, self.path, self.buf, self.buf_start)
            self.written_end = self.buf_start + length
            self.buf = io.BytesIO()

    def write_at(self, offset: int, data: bytes) -> None:
        if self.buf.tell() and self.buf_start + self.buf.tell() != offset:
            self._flush()
        if not self.buf.tell():
            self.buf_start = offset
        self.buf.write(data)
        if self.buf.tell() >= self.MAX_BUFFER:
            self._flush()

    def finish(self, total_size: int) -> None:
        self._flush()
        # Only extend when the file ends in a hole; otherwise this would
        # overwrite the last byte of real data.
        if total_size > self.written_end:
            self.conn.storeFileFromOffset(
                self.share, self.path, io.BytesIO(b'\x00'), total_size - 1)

    def abort(self) -> None:
        pass


class _SMBReader:
    def __init__(self, conn, share: str, path: str):
        self.conn, self.share, self.path, self.pos = conn, share, path, 0

    def read(self, n: int) -> bytes:
        buf = io.BytesIO()
        self.conn.retrieveFileFromOffset(self.share, self.path, buf, self.pos, n)
        self.pos += buf.tell()
        return buf.getvalue()

    def close(self) -> None:
        pass


class SMBDestination:
    def __init__(self, host: str, username: str, password: str, share: str, job_dir: str):
        self.share = share
        self.job_dir = job_dir.rstrip('/')
        self.conn = _smb_connect(host, username, password)

    def prepare(self) -> None:
        _smb_makedirs(self.conn, self.share, self.job_dir)
        for entry in self.conn.listPath(self.share, self.job_dir):
            if entry.filename not in ('.', '..'):
                self.conn.deleteFiles(self.share, f"{self.job_dir}/{entry.filename}")

    def create(self, name: str) -> _SMBWriter:
        return _SMBWriter(self.conn, self.share, f"{self.job_dir}/{name}")

    def stored_size(self, name: str) -> int:
        return self.conn.getAttributes(self.share, f"{self.job_dir}/{name}").file_size

    def link_previous(self, name: str, size: int) -> bool:
        return False  # not supported over SMB

    def list_files(self) -> dict[str, int]:
        return {e.filename: e.file_size for e in self.conn.listPath(self.share, self.job_dir)
                if not e.isDirectory}

    def open_read(self, name: str) -> _SMBReader:
        return _SMBReader(self.conn, self.share, f"{self.job_dir}/{name}")

    def close(self) -> None:
        try:
            self.conn.close()
        except Exception:
            pass


# ── Copying ───────────────────────────────────────────────────────────────────

def _copy_file(source: DatastoreSource, dest, item: BackupFile,
               on_bytes: Callable[[int], None]) -> tuple[int, int]:
    """
    Copy one file and verify it arrived whole.
    Returns (logical size, bytes actually written excluding zero blocks).
    """
    with source.open(item.vmware_path) as resp:
        header = resp.headers.get('Content-Length')
        expected = int(header) if header is not None else None
        writer = dest.create(item.filename)
        received = written = 0
        try:
            while True:
                chunk = resp.read(CHUNK_SIZE)
                if not chunk:
                    break
                if chunk != _ZERO_CHUNK[:len(chunk)]:
                    writer.write_at(received, chunk)
                    written += len(chunk)
                received += len(chunk)
                on_bytes(len(chunk))
            # A dropped connection just looks like end-of-file, so compare.
            if expected is not None and received != expected:
                raise Exception(
                    f"Incomplete download of {item.filename}: "
                    f"got {received} of {expected} bytes"
                )
            writer.finish(received)
        except BaseException:
            try:
                writer.abort()
            except Exception:
                pass
            raise

    stored = dest.stored_size(item.filename)
    if stored != received:
        raise Exception(
            f"Stored file {item.filename} is {stored} bytes, expected {received}"
        )
    return received, written


def run_backup(source: DatastoreSource, dest, vm, snapshot_ref,
               disks: List[DiskInfo], plan: List[BackupFile],
               tracker=None, prev_cbt_record=None) -> int:
    """
    Copy all planned files to dest and verify them. Returns the bytes written.

    prev_cbt_record is the CBT record of the backup dest can link from. Pass
    None to copy everything.
    """
    def on_bytes(n: int) -> None:
        if tracker:
            tracker.bytes_done += n

    linkable: set[int] = set()
    for disk in disks:
        prev_id = previous_change_id(prev_cbt_record, disk)
        if prev_id and disk_unchanged(vm, snapshot_ref, disk, prev_id):
            linkable.add(disk.device_key)

    dest.prepare()
    written_total = 0
    disk_bytes = {d.device_key: 0 for d in disks}

    for item in plan:
        if item.device_key in linkable:
            size = source.size(item.vmware_path)
            if size > 0 and dest.link_previous(item.filename, size):
                disk_bytes[item.device_key] += size
                on_bytes(size)
                if tracker:
                    tracker.linked_bytes += size
                continue
        try:
            size, written = _copy_file(source, dest, item, on_bytes)
        except urllib.error.HTTPError as e:
            if e.code == 404 and not item.required:
                print(f"Optional file not on datastore, skipped: {item.vmware_path}")
                continue
            raise Exception(f"Could not download {item.vmware_path}: HTTP {e.code} {e.reason}") from e
        written_total += written
        if item.device_key is not None:
            disk_bytes[item.device_key] += size

    for disk in disks:
        if disk_bytes[disk.device_key] < disk.capacity:
            raise Exception(
                f"Backup of disk {disk.descriptor} is incomplete: "
                f"{disk_bytes[disk.device_key]} of {disk.capacity} bytes"
            )
    return written_total


# ── Restoring ─────────────────────────────────────────────────────────────────

_DISK_DATA = re.compile(r'-(flat|rdm|rdmp)\.vmdk$', re.IGNORECASE)


@dataclass
class RestoreItem:
    backup_name: str        # file in the backup folder
    vmware_path: str        # disk data file of the VM to overwrite
    size: int


def plan_restore(vm, backup_files: dict[str, int]) -> List[RestoreItem]:
    """
    Pair every disk in the backup with a disk of the VM. Changes nothing, and
    raises unless each pairing is certain and the sizes are identical.

    Only disk contents are restored. The VM keeps its own .vmx and disk
    descriptors: those in the backup describe the VM while it was on the
    backup's snapshot, or belong to another VM altogether.
    """
    backup = {n: size for n, size in backup_files.items() if _DISK_DATA.search(n)}
    if not backup:
        raise Exception("The backup contains no disk data")
    for name in backup_files:
        # Every descriptor must come with its data file.
        if name.lower().endswith('.vmdk') and not _DISK_DATA.search(name) \
                and not re.search(r'-(ctk|delta|sesparse)\.vmdk$|-\d{6}\.vmdk$', name, re.IGNORECASE) \
                and not any(_DISK_DATA.sub('', d) == name[:-5] for d in backup):
            raise Exception(f"The backup is incomplete: disk data for {name} is missing")

    disks = get_snapshot_disks(vm)
    capacity = {d.device_key: d.capacity for d in disks}
    extents = [f for f in plan_backup(vm, disks) if f.device_key is not None]
    if len(extents) != len(disks):
        raise Exception("The VM has a disk made of several files, which can't be restored")
    current = {f.filename: f for f in extents}

    if all(name in current for name in backup):
        pairs = {name: current[name] for name in backup}
    else:
        # Other VM, or files renamed since: pair by size if that is unambiguous.
        sizes = sorted(backup.values())
        if sizes != sorted(capacity.values()) or len(set(sizes)) != len(sizes):
            raise Exception(
                "Can't tell which backup disk belongs to which VM disk. The VM needs the "
                "same number of disks with the same, distinct sizes. "
                f"Backup: {backup}. VM: { {f.filename: capacity[f.device_key] for f in extents} }"
            )
        by_size = {capacity[f.device_key]: f for f in extents}
        pairs = {name: by_size[size] for name, size in backup.items()}

    for name, f in pairs.items():
        if backup[name] != capacity[f.device_key]:
            raise Exception(
                f"Disk {f.filename} is {capacity[f.device_key]} bytes but its backup is "
                f"{backup[name]} bytes. Set the disk to its old size, then retry."
            )
    return [RestoreItem(n, f.vmware_path, backup[n]) for n, f in sorted(pairs.items())]


def run_restore(source: DatastoreSource, storage, items: List[RestoreItem], tracker=None) -> int:
    """Upload the planned disks. Returns the bytes uploaded."""
    def on_bytes(n: int) -> None:
        if tracker:
            tracker.bytes_done += n

    for item in items:
        reader = storage.open_read(item.backup_name)
        try:
            source.put(item.vmware_path, reader, item.size, on_bytes)
        finally:
            reader.close()
        size = source.size(item.vmware_path)
        if size != item.size:
            raise Exception(
                f"{item.vmware_path} is {size} bytes after upload, expected {item.size}")
    return sum(i.size for i in items)
