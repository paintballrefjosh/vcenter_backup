"""
Copying a VM's files from the vCenter datastore to a backup destination.

Rules this module enforces, because breaking any of them produces a backup that
looks successful but cannot be trusted:

* Data may only be hardlinked from the previous backup when Changed Block
  Tracking proves it has not changed. File size proves nothing: virtual disks
  have a fixed size.
* Every file must arrive complete. A short download, a missing disk or a stored
  file of the wrong size is an error, never a success.
* A job always writes into an empty directory. Files left by an earlier attempt
  may be hardlinks into an older backup, so they are unlinked and never opened
  for writing.

With Changed Block Tracking, a disk is stored as a folder of pieces instead of
one file: "web-flat.vmdk.pieces/0000000", "0000001" and so on. Joined in order
they are the disk. Each backup has every piece, so it is complete by itself;
unchanged pieces are hardlinks to those of the previous backup.

Every backup has a list of checksums, taken from the data as it arrived. For
linked pieces they come from the previous backup. services/checks.py uses them.

Everything here is synchronous and runs in an executor thread.
"""
import hashlib
import http.client
import io
import os
import queue
import re
import shlex
import shutil
import ssl
import stat
import threading
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from typing import Callable, List, Optional

from app.services.storage import (
    _smb_connect, _smb_makedirs, _sftp_makedirs, _sftp_rm_recursive, _ssh_connect,
)

CHUNK_SIZE = 1024 * 1024

# Size of a stored piece. May be changed: a backup whose pieces have another
# size is still restored, but not linked from.
PIECE_SIZE = 64 * 1024 * 1024
PIECES_SUFFIX = '.pieces'

# In the format of the sha256sum command: "cd job_1 && sha256sum -c SHA256SUMS"
SUMS_FILE = 'SHA256SUMS'
_SUMS_LINE = re.compile(r'([0-9a-f]{64}) [ *](.+)')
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
            if re.search(r'-ctk\.vmdk[^/]*$', f.name, re.IGNORECASE):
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

def changed_areas(vm, snapshot_ref, disk: DiskInfo, prev_change_id: str) -> Optional[List[tuple]]:
    """
    The (offset, length) areas of the disk written since prev_change_id. None if
    vSphere can't say for sure, in which case the whole disk must be copied.
    """
    try:
        areas = []
        offset = 0
        # One reply may describe only part of a disk, so walk to the end.
        while offset < disk.capacity:
            info = vm.QueryChangedDiskAreas(snapshot_ref, disk.device_key, offset, prev_change_id)
            areas += [(a.start, a.length) for a in info.changedArea or []]
            next_offset = info.startOffset + info.length
            if info.startOffset > offset or next_offset <= offset:
                return None
            offset = next_offset
        return areas if disk.capacity > 0 else None
    except Exception as e:
        print(f"CBT query failed for {disk.descriptor}, copying the whole disk: {e}")
        return None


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

class _ReadAhead:
    """
    Keeps reading in a thread while the caller stores what has arrived, so that
    neither waits for the other. Holds at most DEPTH + 2 chunks in memory.
    With a length, reads that much of the response and ignores the rest.
    """
    DEPTH = 16

    def __init__(self, resp, length: Optional[int] = None):
        self.headers = getattr(resp, 'headers', None)
        self._resp, self._length = resp, length
        self._queue: queue.Queue = queue.Queue(self.DEPTH)
        self._stop = threading.Event()
        self._buf = memoryview(b'')
        self._ended = False
        self._thread = threading.Thread(target=self._fetch, daemon=True)
        self._thread.start()

    def _put(self, item) -> None:
        while not self._stop.is_set():
            try:
                return self._queue.put(item, timeout=0.5)
            except queue.Full:
                pass

    def _fetch(self) -> None:
        left = self._length
        try:
            while left != 0 and not self._stop.is_set():
                chunk = self._resp.read(CHUNK_SIZE if left is None else min(CHUNK_SIZE, left))
                if not chunk:
                    break
                if left is not None:
                    left -= len(chunk)
                self._put(chunk)
            self._put(b'')
        except BaseException as e:
            self._put(e)
        finally:
            # Here, as closing it from another thread would wait for the read
            self._resp.close()

    def read(self, n: int) -> bytes:
        """Up to n bytes, b'' at the end."""
        if not self._buf and not self._ended:
            item = self._queue.get()
            if isinstance(item, BaseException):
                self._ended = True
                raise item
            self._ended = not item
            self._buf = memoryview(item)
        out, self._buf = self._buf[:n], self._buf[n:]
        return bytes(out)

    def __enter__(self):
        return self

    def __exit__(self, *_) -> None:
        self._stop.set()
        self._thread.join(10)


class DatastoreSource:
    def __init__(self, base_url: str, cookie: str, dc_name: str, ctx: ssl.SSLContext):
        self.base_url = base_url
        self.cookie = cookie
        self.dc_name = dc_name
        self.ctx = ctx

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

    def open_at(self, vmware_path: str, offset: int, length: int, size: int):
        """
        Read `length` bytes from `offset` of a file that must be `size` bytes.
        The response may contain more than that.
        """
        name = os.path.basename(vmware_path)
        request = self._request(vmware_path, 'GET')
        if length != size:
            request.add_header('Range', f'bytes={offset}-{offset + length - 1}')
        resp = urllib.request.urlopen(request, context=self.ctx, timeout=7200)
        try:
            if resp.status == 206:
                expected = f'bytes {offset}-{offset + length - 1}/{size}'
                got = resp.headers.get('Content-Range')
                if got != expected:
                    raise Exception(f"Asked for '{expected}' of {name}, got '{got}'")
            else:
                # The whole file: skip to the part we want
                total = resp.headers.get('Content-Length')
                if total is not None and int(total) != size:
                    raise Exception(f"{name} is {total} bytes, expected {size}")
                while offset > 0:
                    skipped = len(resp.read(min(CHUNK_SIZE, offset)))
                    if not skipped:
                        raise Exception(f"Incomplete download of {name}")
                    offset -= skipped
        except BaseException:
            resp.close()
            raise
        return resp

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
#   list_files()            {name: size} of the files in this job's directory,
#                           with a disk stored in pieces listed as one file
#   open_read(name)         object with read(n) and close()
#   open_file(path)         the same, for one stored file such as a piece
#   inventory()             {path: (identity, size)} of every stored file. Paths
#                           with the same identity are hardlinks to the same data;
#                           None if that isn't known
#   hash_files(paths)       {path: SHA-256, or None if it can't be read}
#   close()
#
# and if supports_pieces:
#   start_pieces(name)          make the folder for a disk's pieces
#   create(piece_path(name, i)) start a piece, as above
#   piece_sizes(name)           {piece name: size}
#   link_pieces(name, sizes)    hardlink the given pieces from the previous
#                               backup. Returns the names that are in place;
#                               the caller has to copy the others

def piece_name(index: int) -> str:
    return f"{index:07d}"


def piece_path(name: str, index: int) -> str:
    return f"{name}{PIECES_SUFFIX}/{piece_name(index)}"


def read_sums(dest, previous: bool = False) -> dict[str, str]:
    """
    {path: SHA-256} of a backup's files. Raises FileNotFoundError if it has no
    list, and ValueError if that is damaged.
    """
    reader = dest.open_file(SUMS_FILE, previous=True) if previous else dest.open_file(SUMS_FILE)
    try:
        data = b''
        while chunk := reader.read(CHUNK_SIZE):
            data += chunk
    finally:
        reader.close()
    sums = {}
    for line in data.decode('utf-8').splitlines():
        match = _SUMS_LINE.fullmatch(line)
        if not match:
            raise ValueError("unreadable line")
        sums[match[2]] = match[1]
    if not sums:
        raise ValueError("empty")
    return sums


def _write_sums(dest, sums: dict[str, str]) -> None:
    data = ''.join(f"{digest}  {path}\n" for path, digest in sorted(sums.items())).encode()
    writer = dest.create(SUMS_FILE)
    writer.write_at(0, data)
    writer.finish(len(data))
    if dest.stored_size(SUMS_FILE) != len(data):
        raise Exception("The list of checksums was not stored completely")


def _hash_reader(reader) -> str:
    digest = hashlib.sha256()
    while chunk := reader.read(CHUNK_SIZE):
        digest.update(chunk)
    return digest.hexdigest()


def pieces_total(name: str, sizes: dict[str, int]) -> int:
    """Size of the disk these pieces add up to. Raises if one is missing or damaged."""
    names = sorted(sizes)
    if not names or names != [piece_name(i) for i in range(len(names))]:
        raise Exception(f"The backup is damaged: pieces of {name} are missing")
    full = sizes[names[0]]
    if any(sizes[n] != full for n in names[:-1]) or not 0 < sizes[names[-1]] <= full:
        raise Exception(f"The backup is damaged: a piece of {name} has the wrong size")
    return sum(sizes.values())


class _PiecesReader:
    """Reads the pieces of a disk as if they were one file."""
    def __init__(self, dest, name: str):
        self.dest, self.name = dest, name
        self.count = len(dest.piece_sizes(name))
        self.next = 0
        self.current = None

    def read(self, n: int) -> bytes:
        while True:
            if self.current is None:
                if self.next >= self.count:
                    return b''
                self.current = self.dest.open_file(piece_path(self.name, self.next))
                self.next += 1
            data = self.current.read(n)
            if data:
                return data
            self.close()

    def close(self) -> None:
        if self.current is not None:
            self.current.close()
            self.current = None


class _PiecesMixin:
    """What the destinations that can store pieces have in common."""
    supports_pieces = True

    def list_files(self) -> dict[str, int]:
        files, folders = self._scan()
        for folder in folders:
            if folder.endswith(PIECES_SUFFIX):
                name = folder[:-len(PIECES_SUFFIX)]
                files[name] = pieces_total(name, self.piece_sizes(name))
        return files

    def open_read(self, name: str):
        if name + PIECES_SUFFIX in self._scan()[1]:
            return _PiecesReader(self, name)
        return self.open_file(name)

    def link_pieces(self, name: str, sizes: dict[str, int]) -> set[str]:
        if not self.prev_dir or not sizes:
            return set()
        try:
            self._link(f"{self.prev_dir}/{name}{PIECES_SUFFIX}",
                       f"{self.job_dir}/{name}{PIECES_SUFFIX}", sorted(sizes))
        except OSError as e:
            print(f"Could not reuse pieces of {name}: {e}")
        # Whatever happened, only count what is really there
        stored = self.piece_sizes(name)
        wrong = {n: size for n, size in stored.items() if size != sizes.get(n)}
        if wrong:
            raise Exception(f"Unexpected pieces of {name} in the new backup: {sorted(wrong)[:5]}")
        return set(stored)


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


class _SFTPWriter(_FileWriter):
    """
    Sends blocks without waiting for the server to confirm each one, which is
    several times faster. finish() checks all of the confirmations: paramiko
    itself drops those still outstanding when a file is closed, so a full disk
    would go unnoticed, and truncate() would even give the file the right size.
    """
    def __init__(self, f):
        super().__init__(f)
        f.set_pipelined(True)

    def finish(self, total_size: int) -> None:
        self.f.flush()
        while self.f._reqs:
            # Raises an error if that block was not stored
            self.f.sftp._read_response(self.f._reqs.popleft())
        self.f.set_pipelined(False)
        super().finish(total_size)


class _LocalRandom:
    """Reads any part of a file. The other destinations have the same."""
    def __init__(self, path: str):
        self.f = open(path, 'rb')

    def read_ranges(self, ranges: List[tuple[int, int]]) -> List[bytes]:
        return [os.pread(self.f.fileno(), length, offset) for offset, length in ranges]

    def close(self) -> None:
        self.f.close()


class LocalDestination(_PiecesMixin):
    def __init__(self, job_dir: str, prev_dir: Optional[str] = None):
        self.job_dir = job_dir
        self.prev_dir = prev_dir

    def prepare(self) -> None:
        if os.path.isdir(self.job_dir):
            shutil.rmtree(self.job_dir)
        os.makedirs(self.job_dir)

    def make_folder(self) -> None:
        os.makedirs(self.job_dir, exist_ok=True)

    def make_private(self, name: str) -> None:
        os.chmod(os.path.join(self.job_dir, name), 0o600)

    def rename(self, name: str, new_name: str) -> None:
        os.rename(os.path.join(self.job_dir, name), os.path.join(self.job_dir, new_name))

    def delete(self, name: str) -> None:
        os.remove(os.path.join(self.job_dir, name))

    def create(self, name: str) -> _FileWriter:
        # 'x' refuses to open an existing file, which could be a hardlink.
        return _FileWriter(open(os.path.join(self.job_dir, name), 'xb'))

    def stored_size(self, name: str) -> int:
        return os.path.getsize(os.path.join(self.job_dir, name))

    def _scan(self) -> tuple[dict[str, int], List[str]]:
        with os.scandir(self.job_dir) as it:
            entries = list(it)
        return ({e.name: e.stat().st_size for e in entries if e.is_file()},
                [e.name for e in entries if e.is_dir()])

    def start_pieces(self, name: str) -> None:
        os.mkdir(os.path.join(self.job_dir, name + PIECES_SUFFIX))

    def piece_sizes(self, name: str, previous: bool = False) -> dict[str, int]:
        folder = os.path.join(self.prev_dir if previous else self.job_dir, name + PIECES_SUFFIX)
        with os.scandir(folder) as it:
            return {e.name: e.stat().st_size for e in it}

    def _link(self, source: str, target: str, names: List[str]) -> None:
        for n in names:
            os.link(f"{source}/{n}", f"{target}/{n}")

    def open_random(self, name: str) -> _LocalRandom:
        return _LocalRandom(os.path.join(self.job_dir, name))

    def open_file(self, name: str, previous: bool = False):
        return open(os.path.join(self.prev_dir if previous else self.job_dir, name), 'rb')

    def inventory(self) -> dict[str, tuple]:
        if not os.path.isdir(self.job_dir):
            raise FileNotFoundError(self.job_dir)
        found = {}
        for folder, _, names in os.walk(self.job_dir):
            for n in names:
                path = os.path.join(folder, n)
                st = os.stat(path)
                found[os.path.relpath(path, self.job_dir)] = ((st.st_dev, st.st_ino), st.st_size)
        return found

    def hash_files(self, paths: List[str]) -> dict[str, Optional[str]]:
        hashes = {}
        for path in paths:
            try:
                with self.open_file(path) as f:
                    hashes[path] = _hash_reader(f)
            except OSError:
                os.listdir(self.job_dir)  # raises if it's the whole storage that is gone
                hashes[path] = None
        return hashes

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


class _SSHStream:
    """
    Reads files through a command on the server. Faster than SFTP, where every
    32 KB is a request of its own.
    """
    def __init__(self, client, command: str, name: str):
        self.name = name
        self.channel = client.get_transport().open_session()
        self.channel.exec_command(f"{command} 2>/dev/null")
        self.first = self._recv(CHUNK_SIZE)

    def _recv(self, n: int) -> bytes:
        data = bytearray()
        while len(data) < n:
            part = self.channel.recv(n - len(data))
            if not part:
                # The end, a file that can't be read, or a lost connection
                if self.channel.recv_exit_status() != 0:
                    raise OSError(f"Reading {self.name} from the backup server failed")
                break
            data += part
        return bytes(data)

    def read(self, n: int) -> bytes:
        if self.first:
            out, self.first = self.first[:n], self.first[n:]
            return out
        return self._recv(n)

    def close(self) -> None:
        self.channel.close()


class _SFTPRandom:
    def __init__(self, f):
        self.f = f

    def read_ranges(self, ranges: List[tuple[int, int]]) -> List[bytes]:
        return [bytes(b) for b in self.f.readv(ranges)]

    def close(self) -> None:
        self.f.close()


class SSHDestination(_PiecesMixin):
    def __init__(self, host: str, username: str, password: str, host_key: Optional[str],
                 job_dir: str, prev_dir: Optional[str] = None):
        self.job_dir = job_dir.rstrip('/')
        self.prev_dir = prev_dir.rstrip('/') if prev_dir else None
        self.client = _ssh_connect(host, username, password, host_key)
        self.client.get_transport().set_keepalive(30)
        self.sftp = self.client.open_sftp()

    def prepare(self) -> None:
        _sftp_rm_recursive(self.sftp, self.job_dir)
        _sftp_makedirs(self.sftp, self.job_dir)

    def make_folder(self) -> None:
        _sftp_makedirs(self.sftp, self.job_dir)

    def make_private(self, name: str) -> None:
        self.sftp.chmod(f"{self.job_dir}/{name}", 0o600)

    def rename(self, name: str, new_name: str) -> None:
        self.sftp.rename(f"{self.job_dir}/{name}", f"{self.job_dir}/{new_name}")

    def delete(self, name: str) -> None:
        self.sftp.remove(f"{self.job_dir}/{name}")

    def create(self, name: str) -> _FileWriter:
        # 'x' refuses to open an existing file, which could be a hardlink.
        return _SFTPWriter(self.sftp.file(f"{self.job_dir}/{name}", 'wbx'))

    def stored_size(self, name: str) -> int:
        return self.sftp.stat(f"{self.job_dir}/{name}").st_size

    def _scan(self) -> tuple[dict[str, int], List[str]]:
        entries = self.sftp.listdir_attr(self.job_dir)
        return ({a.filename: a.st_size for a in entries if stat.S_ISREG(a.st_mode)},
                [a.filename for a in entries if stat.S_ISDIR(a.st_mode)])

    def start_pieces(self, name: str) -> None:
        self.sftp.mkdir(f"{self.job_dir}/{name}{PIECES_SUFFIX}")

    def piece_sizes(self, name: str, previous: bool = False) -> dict[str, int]:
        folder = self.prev_dir if previous else self.job_dir
        return {a.filename: a.st_size
                for a in self.sftp.listdir_attr(f"{folder}/{name}{PIECES_SUFFIX}")}

    def _link(self, source: str, target: str, names: List[str]) -> None:
        # In batches, to stay well below the limit for a command's length
        for i in range(0, len(names), 1000):
            _, stdout, _ = self.client.exec_command(
                f"cd {shlex.quote(source)} && ln -- {' '.join(names[i:i + 1000])} {shlex.quote(target)}/")
            code = stdout.channel.recv_exit_status()
            if code != 0:
                raise OSError(f"ln ended with status {code}")

    def open_random(self, name: str) -> _SFTPRandom:
        return _SFTPRandom(self.sftp.file(f"{self.job_dir}/{name}", 'rb'))

    def open_file(self, name: str, previous: bool = False) -> _SFTPReader:
        path = f"{self.prev_dir if previous else self.job_dir}/{name}"
        return _SFTPReader(self.sftp.file(path, 'rb'), self.sftp.stat(path).st_size)

    def open_read(self, name: str):
        stored = shlex.quote(f"{self.job_dir}/{name}")
        command = f"cat -- {stored}"
        if name + PIECES_SUFFIX in self._scan()[1]:
            # In order, as all names have 7 digits
            command = f"cd -- {shlex.quote(f'{self.job_dir}/{name}{PIECES_SUFFIX}')} && cat {'[0-9]' * 7}"
        try:
            stream = _SSHStream(self.client, command, name)
            if stream.first:
                return stream
            stream.close()
        except Exception as e:  # for example a server that only allows SFTP
            print(f"Reading {name} over SFTP instead: {e}")
        return super().open_read(name)

    def _run(self, command: str) -> tuple[int, bytes]:
        """Run a command on the backup server. Returns its exit status and output."""
        _, stdout, _ = self.client.exec_command(f"{command} 2>/dev/null")
        output = stdout.read()
        code = stdout.channel.recv_exit_status()
        if code < 0:
            raise ConnectionError("Lost the connection to the backup server")
        return code, output

    def inventory(self) -> dict[str, tuple]:
        self.sftp.stat(self.job_dir)  # raises FileNotFoundError
        code, output = self._run(
            f"cd {shlex.quote(self.job_dir)} && find . -type f -printf '%D:%i %s %P\\0'")
        if code == 0:
            entries = [e.split(' ', 2) for e in output.decode('utf-8', 'surrogateescape').split('\0') if e]
            return {path: (identity, int(size)) for identity, size, path in entries}
        # No GNU find there
        files, folders = self._scan()
        found = {n: (None, size) for n, size in files.items()}
        for folder in folders:
            for a in self.sftp.listdir_attr(f"{self.job_dir}/{folder}"):
                found[f"{folder}/{a.filename}"] = (None, a.st_size)
        return found

    def hash_files(self, paths: List[str]) -> dict[str, Optional[str]]:
        # The server reads its own disks, so nothing crosses the network. At the
        # lowest priority, to stay out of the way of everything else it does.
        code, output = self._run(
            f"cd {shlex.quote(self.job_dir)} && "
            "nice -n 19 $(command -v ionice >/dev/null && echo ionice -c 3) "
            f"sha256sum -- {' '.join(shlex.quote(p) for p in paths)}")
        hashes: dict[str, Optional[str]] = dict.fromkeys(paths)
        if code <= 1:  # 1: some of the files could not be read
            for line in output.decode('utf-8', 'surrogateescape').splitlines():
                match = _SUMS_LINE.fullmatch(line)
                if match and match[2] in hashes:
                    hashes[match[2]] = match[1]
            return hashes
        # No sha256sum there: read the files from here
        for path in paths:
            try:
                reader = self.open_file(path)
            except FileNotFoundError:
                continue
            try:
                hashes[path] = _hash_reader(reader)
            finally:
                reader.close()
        return hashes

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


class _SMBRandom:
    def __init__(self, conn, share: str, path: str):
        self.conn, self.share, self.path = conn, share, path

    def read_ranges(self, ranges: List[tuple[int, int]]) -> List[bytes]:
        found = []
        for offset, length in ranges:
            buf = io.BytesIO()
            self.conn.retrieveFileFromOffset(self.share, self.path, buf, offset, length)
            found.append(buf.getvalue())
        return found

    def close(self) -> None:
        pass


class SMBDestination:
    supports_pieces = False

    def __init__(self, host: str, username: str, password: str, share: str, job_dir: str):
        self.share = share
        self.job_dir = job_dir.rstrip('/')
        self.conn = _smb_connect(host, username, password)

    def prepare(self) -> None:
        _smb_makedirs(self.conn, self.share, self.job_dir)
        for entry in self.conn.listPath(self.share, self.job_dir):
            if entry.filename not in ('.', '..'):
                self.conn.deleteFiles(self.share, f"{self.job_dir}/{entry.filename}")

    def make_folder(self) -> None:
        _smb_makedirs(self.conn, self.share, self.job_dir)

    def make_private(self, name: str) -> None:
        pass  # up to the share's permissions

    def rename(self, name: str, new_name: str) -> None:
        self.conn.rename(self.share, f"{self.job_dir}/{name}", f"{self.job_dir}/{new_name}")

    def delete(self, name: str) -> None:
        self.conn.deleteFiles(self.share, f"{self.job_dir}/{name}")

    def create(self, name: str) -> _SMBWriter:
        return _SMBWriter(self.conn, self.share, f"{self.job_dir}/{name}")

    def stored_size(self, name: str) -> int:
        return self.conn.getAttributes(self.share, f"{self.job_dir}/{name}").file_size

    def list_files(self) -> dict[str, int]:
        return {e.filename: e.file_size for e in self.conn.listPath(self.share, self.job_dir)
                if not e.isDirectory}

    def open_read(self, name: str) -> _SMBReader:
        return _SMBReader(self.conn, self.share, f"{self.job_dir}/{name}")

    open_file = open_read

    def open_random(self, name: str) -> _SMBRandom:
        return _SMBRandom(self.conn, self.share, f"{self.job_dir}/{name}")

    def inventory(self) -> dict[str, tuple]:
        parent, _, folder = self.job_dir.rpartition('/')
        if folder not in [e.filename for e in self.conn.listPath(self.share, parent or '/')]:
            raise FileNotFoundError(self.job_dir)
        return {n: (None, size) for n, size in self.list_files().items()}

    def hash_files(self, paths: List[str]) -> dict[str, Optional[str]]:
        return {p: _hash_reader(self.open_file(p)) for p in paths}

    def close(self) -> None:
        try:
            self.conn.close()
        except Exception:
            pass


def open_storage(spec: dict):
    """Connect to a folder on a target. The spec is plain data, so it can go to another process."""
    kind, folder = spec["type"], spec["folder"]
    if kind == "local":
        return LocalDestination(folder, spec.get("prev_folder"))
    login = spec["host"], spec["username"], spec["password"]
    if kind == "ssh":
        return SSHDestination(*login, spec["host_key"], folder, spec.get("prev_folder"))
    return SMBDestination(*login, spec["share"], folder)


# ── Copying ───────────────────────────────────────────────────────────────────

def _copy_file(source: DatastoreSource, dest, item: BackupFile,
               on_bytes: Callable[[int], None], sums: dict[str, str]) -> tuple[int, int]:
    """
    Copy one file, verify it arrived whole and add its checksum to sums.
    Returns (logical size, bytes actually written excluding zero blocks).
    """
    with _ReadAhead(source.open(item.vmware_path)) as resp:
        header = resp.headers.get('Content-Length')
        expected = int(header) if header is not None else None
        writer = dest.create(item.filename)
        received = written = 0
        digest = hashlib.sha256()
        try:
            while True:
                chunk = resp.read(CHUNK_SIZE)
                if not chunk:
                    break
                if chunk != _ZERO_CHUNK[:len(chunk)]:
                    writer.write_at(received, chunk)
                    written += len(chunk)
                digest.update(chunk)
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
    sums[item.filename] = digest.hexdigest()
    return received, written


def _reusable_pieces(dest, name: str, size: int, areas: Optional[List[tuple]]) -> dict[str, int]:
    """
    {piece name: size} of the pieces the previous backup holds unchanged. Empty
    unless it has the complete disk, in pieces of the current size.
    """
    if areas is None or not dest.prev_dir:
        return {}
    wanted = {piece_name(i): min(PIECE_SIZE, size - start)
              for i, start in enumerate(range(0, size, PIECE_SIZE))}
    try:
        if dest.piece_sizes(name, previous=True) != wanted:
            return {}
    except OSError:
        return {}
    for start, length in areas:
        if length > 0:
            for i in range(start // PIECE_SIZE, (start + length - 1) // PIECE_SIZE + 1):
                wanted.pop(piece_name(i), None)
    return wanted


def _copy_pieces(source: DatastoreSource, dest, item: BackupFile, size: int,
                 areas: Optional[List[tuple]], on_bytes: Callable[[int], None],
                 on_linked: Callable[[int], None], sums: dict[str, str],
                 prev_sums: dict[str, str]) -> int:
    """
    Store a disk of `size` bytes in pieces, copying only what isn't known to be
    unchanged. Adds the checksums of the pieces to sums, except of linked ones
    that prev_sums doesn't have. Returns the bytes written excluding zero blocks.
    """
    name = item.filename
    dest.start_pieces(name)
    linked = dest.link_pieces(name, _reusable_pieces(dest, name, size, areas))
    count = (size + PIECE_SIZE - 1) // PIECE_SIZE
    on_linked(sum(min(PIECE_SIZE, size - i * PIECE_SIZE)
                  for i in range(count) if piece_name(i) in linked))

    for i in range(count):
        path = piece_path(name, i)
        if piece_name(i) in linked and path in prev_sums:
            sums[path] = prev_sums[path]

    # Neighbouring pieces are read in one request
    runs: List[List[int]] = []
    for i in range(count):
        if piece_name(i) in linked:
            continue
        if runs and runs[-1][1] == i:
            runs[-1][1] = i + 1
        else:
            runs.append([i, i + 1])

    written = 0
    for first, end in runs:
        start = first * PIECE_SIZE
        length = min(size, end * PIECE_SIZE) - start
        with _ReadAhead(source.open_at(item.vmware_path, start, length, size), length) as resp:
            for i in range(first, end):
                piece_size = min(PIECE_SIZE, size - i * PIECE_SIZE)
                writer = dest.create(piece_path(name, i))
                digest = hashlib.sha256()
                try:
                    pos = 0
                    while pos < piece_size:
                        chunk = resp.read(min(CHUNK_SIZE, piece_size - pos))
                        if not chunk:  # a dropped connection looks like end-of-file
                            raise Exception(
                                f"Incomplete download of {name}: got "
                                f"{i * PIECE_SIZE + pos} of {size} bytes")
                        if chunk != _ZERO_CHUNK[:len(chunk)]:
                            writer.write_at(pos, chunk)
                            written += len(chunk)
                        digest.update(chunk)
                        pos += len(chunk)
                        on_bytes(len(chunk))
                    writer.finish(piece_size)
                except BaseException:
                    try:
                        writer.abort()
                    except Exception:
                        pass
                    raise
                sums[piece_path(name, i)] = digest.hexdigest()

    stored = dest.piece_sizes(name)
    if len(stored) != count or pieces_total(name, stored) != size:
        raise Exception(f"The stored pieces of {name} don't add up to {size} bytes")
    return written


def run_backup(source: DatastoreSource, dest, vm, snapshot_ref,
               disks: List[DiskInfo], plan: List[BackupFile],
               tracker=None, prev_cbt_record=None, pieces: bool = False) -> int:
    """
    Copy all planned files to dest and verify them. Returns the bytes written.

    With pieces, disks are stored in pieces if dest supports that, and those
    unchanged since the backup with prev_cbt_record are linked from it. Pass
    None as the record to copy everything.
    """
    def on_bytes(n: int) -> None:
        if tracker:
            tracker.bytes_done += n
            tracker.check()

    def on_linked(n: int) -> None:
        on_bytes(n)
        if tracker:
            tracker.linked_bytes += n

    pieces = pieces and dest.supports_pieces
    by_key = {d.device_key: d for d in disks}
    extents = [item.device_key for item in plan if item.device_key is not None]

    dest.prepare()
    sums: dict[str, str] = {}
    prev_sums: dict[str, str] = {}
    if pieces and prev_cbt_record and dest.prev_dir:
        try:
            prev_sums = read_sums(dest, previous=True)
        except (OSError, ValueError) as e:
            print(f"No checksums for data reused from the previous backup: {e}")
    written_total = 0
    disk_bytes = {d.device_key: 0 for d in disks}

    for item in plan:
        try:
            if pieces and item.device_key is not None:
                disk = by_key[item.device_key]
                size = source.size(item.vmware_path) or disk.capacity
                areas = None
                prev_id = previous_change_id(prev_cbt_record, disk)
                # vSphere reports offsets in the disk. They are only offsets in
                # the file if that file is the whole disk.
                if prev_id and size == disk.capacity and extents.count(disk.device_key) == 1:
                    areas = changed_areas(vm, snapshot_ref, disk, prev_id)
                written = _copy_pieces(source, dest, item, size, areas, on_bytes, on_linked,
                                        sums, prev_sums)
            else:
                size, written = _copy_file(source, dest, item, on_bytes, sums)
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
    _write_sums(dest, sums)
    return written_total


# ── Restoring ─────────────────────────────────────────────────────────────────

# Disks can have been renamed, for example to "web.vmdk-new" with "web-flat.vmdk-new"
_DISK_DATA = re.compile(r'-(flat|rdm|rdmp)(\.vmdk[^/]*)$', re.IGNORECASE)
_DESCRIPTOR = re.compile(r'\.vmdk[^/]*$', re.IGNORECASE)
_NOT_A_DISK = re.compile(r'-(ctk|delta|sesparse)\.vmdk[^/]*$|-\d{6}\.vmdk[^/]*$', re.IGNORECASE)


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
        if _DESCRIPTOR.search(name) and not _DISK_DATA.search(name) and not _NOT_A_DISK.search(name) \
                and not any(_DISK_DATA.sub(r'\2', d) == name for d in backup):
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
            tracker.check()

    for item in items:
        with _ReadAhead(storage.open_read(item.backup_name), item.size) as reader:
            source.put(item.vmware_path, reader, item.size, on_bytes)
        size = source.size(item.vmware_path)
        if size != item.size:
            raise Exception(
                f"{item.vmware_path} is {size} bytes after upload, expected {item.size}")
    return sum(i.size for i in items)
