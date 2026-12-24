"""
Reading files out of backed-up disks: disk → partitions and LVM → file system.

Everything here only reads. It parses data that a VM wrote, with a C library,
so it runs in a process of its own (file_worker) and never in the application.
"""
import re
import struct
from collections import OrderedDict
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Callable, Dict, Iterator, List, Optional

import pytsk3

from app.services.transfer import _DISK_DATA, piece_path

BLOCK = 256 * 1024          # divides the size of a piece
READ_AHEAD = 32             # blocks, when reading on where the last read ended
CACHED_BLOCKS = 256
OPEN_FILES = 8
MAX_ENTRIES = 5000
COPY_SIZE = 1024 * 1024
SECTOR = 512


class DiskReader:
    """Random access to a backed-up disk, whether it is one file or pieces."""
    def __init__(self, dest, name: str, size: int):
        self.dest, self.name, self.size = dest, name, size
        self.piece = 0
        if dest.supports_pieces:
            try:
                self.piece = max(dest.piece_sizes(name).values(), default=0)
            except FileNotFoundError:
                pass
        self.files: "OrderedDict[str, object]" = OrderedDict()
        self.cache: "OrderedDict[int, bytes]" = OrderedDict()
        self.expected = -1  # the block after the last one read
        self.streak = 0     # how often a read went on there

    def _file(self, path: str):
        f = self.files.pop(path, None) or self.dest.open_random(path)
        self.files[path] = f
        if len(self.files) > OPEN_FILES:
            self.files.popitem(last=False)[1].close()
        return f

    def _load(self, first: int, last: int) -> None:
        wanted: Dict[str, List[tuple]] = {}
        for b in range(first, last + 1):
            if b in self.cache:
                self.cache.move_to_end(b)
                continue
            offset = b * BLOCK
            length = min(BLOCK, self.size - offset)
            path, start = self.name, offset
            if self.piece:
                path, start = piece_path(self.name, offset // self.piece), offset % self.piece
            wanted.setdefault(path, []).append((b, start, length))
        for path, blocks in wanted.items():
            data = self._file(path).read_ranges([(start, length) for _, start, length in blocks])
            for (b, _, length), content in zip(blocks, data):
                if len(content) != length:
                    raise IOError(f"{path} is shorter than expected")
                self.cache[b] = content

    def read(self, offset: int, length: int) -> bytes:
        length = min(length, self.size - offset)
        if offset < 0 or length <= 0:
            return b''
        first, last = offset // BLOCK, (offset + length - 1) // BLOCK
        if first == self.expected:
            self.streak += 1
        elif first != self.expected - 1:
            self.streak = 0
        ahead = min(READ_AHEAD, 4 ** self.streak) if self.streak else 0
        self._load(first, last)
        if ahead and last + 1 not in self.cache:
            self._load(last + 1, min(last + ahead, (self.size - 1) // BLOCK))
        self.expected = last + 1
        data = b''.join(self.cache[b] for b in range(first, last + 1))
        while len(self.cache) > CACHED_BLOCKS:
            self.cache.popitem(last=False)
        start = offset - first * BLOCK
        return data[start:start + length]


class _Image(pytsk3.Img_Info):
    """Presents a part of a disk, or a logical volume, to the library."""
    def __init__(self, read: Callable[[int, int], bytes], size: int):
        self._read, self._size = read, size
        self.failure: Optional[Exception] = None
        super().__init__(url="", type=pytsk3.TSK_IMG_TYPE_EXTERNAL)

    def close(self):
        pass

    def read(self, offset, size):
        # The library can turn a failed read into zeros, so it is remembered here
        try:
            data = self._read(offset, size)
            if len(data) != min(size, self._size - offset):
                raise IOError("the disk in the backup ends early")
            return data
        except Exception as e:
            self.failure = e
            raise

    def get_size(self):
        return self._size


@dataclass
class Region:
    """A stretch of a disk that may hold a file system."""
    id: str
    label: str
    size: int
    read: Callable[[int, int], bytes]


# ── LVM ───────────────────────────────────────────────────────────────────────

_TOKEN = re.compile(r'\s*(?:#[^\n]*|("(?:\\.|[^"\\])*")|([\w.+\-/]+)|([={}\[\],]))')


def parse_lvm_config(text: str) -> dict:
    """LVM's metadata: name = value, name = [list], name { section }"""
    tokens = [m.group(1) or m.group(2) or m.group(3) for m in _TOKEN.finditer(text)]
    tokens = [t for t in tokens if t]
    pos = 0

    def value():
        nonlocal pos
        t = tokens[pos]
        pos += 1
        if t == '[':
            found = []
            while tokens[pos] != ']':
                if tokens[pos] == ',':
                    pos += 1
                else:
                    found.append(value())
            pos += 1
            return found
        if t.startswith('"'):
            return re.sub(r'\\(.)', r'\1', t[1:-1])
        return int(t) if re.fullmatch(r'-?\d+', t) else t

    def section(nested: bool) -> dict:
        nonlocal pos
        found = {}
        while pos < len(tokens) and tokens[pos] != '}':
            name = tokens[pos]
            pos += 1
            if tokens[pos] == '{':
                pos += 1
                found[name] = section(True)
            elif tokens[pos] == '=':
                pos += 1
                found[name] = value()
            else:
                raise ValueError("unexpected LVM metadata")
        if nested:
            if pos >= len(tokens):
                raise ValueError("LVM metadata ends early")
            pos += 1
        return found
    return section(False)


def read_lvm_label(region: Region) -> Optional[tuple[str, dict]]:
    """(id of the physical volume, metadata of its volume group), or None if it isn't one"""
    head = region.read(0, 4 * SECTOR)
    for i in range(4):
        label = head[i * SECTOR:(i + 1) * SECTOR]
        if label[:8] == b'LABELONE' and label[24:32] == b'LVM2 001':
            break
    else:
        return None
    at = struct.unpack_from('<I', label, 20)[0]
    pv_id = label[at:at + 32].decode('ascii')
    at += 40
    areas: List[List[tuple]] = [[], []]             # data, metadata
    for kind in areas:
        while at + 16 <= SECTOR:
            offset, size = struct.unpack_from('<QQ', label, at)
            at += 16
            if not offset:
                break
            kind.append((offset, size))
    for start, area_size in areas[1]:
        header = region.read(start, SECTOR)
        if header[4:20] != b' LVM2 x[5A%r0N*>':
            continue
        offset, size = struct.unpack_from('<QQ', header, 40)
        if not size:
            continue
        # The metadata wraps around inside its area, after the header
        first = min(size, area_size - offset)
        text = region.read(start + offset, first)
        if first < size:
            text += region.read(start + SECTOR, size - first)
        return pv_id, parse_lvm_config(text.rstrip(b'\0').decode('utf-8', 'replace'))
    return pv_id, {}


def _logical_volume(vg_name: str, vg: dict, name: str, lv: dict, disks: Dict[str, Region]) -> Region:
    extent = vg['extent_size'] * SECTOR
    pieces = []                                     # (start, length, stripe size, [(region, offset)])
    for i in range(1, lv['segment_count'] + 1):
        seg = lv[f'segment{i}']
        if seg.get('type') != 'striped':
            raise ValueError(f"LVM volumes of type {seg.get('type')} can't be read")
        places = []
        for pv_name, pv_extent in zip(seg['stripes'][::2], seg['stripes'][1::2]):
            pv = vg['physical_volumes'][pv_name]
            region = disks.get(pv['id'].replace('-', ''))
            if region is None:
                raise ValueError("a disk of this LVM group is not in the backup")
            places.append((region, (pv['pe_start'] * SECTOR) + pv_extent * extent))
        pieces.append((seg['start_extent'] * extent, seg['extent_count'] * extent,
                       seg.get('stripe_size', 0) * SECTOR, places))
    size = max(start + length for start, length, _, _ in pieces)

    def read(offset: int, length: int) -> bytes:
        found = []
        end = min(offset + length, size)
        while offset < end:
            start, seg_length, stripe, places = next(p for p in pieces if p[0] <= offset < p[0] + p[1])
            inner = offset - start
            n = min(end - offset, seg_length - inner)
            region, base = places[0]
            if len(places) > 1:
                row, within = divmod(inner, stripe)
                region, base = places[row % len(places)]
                n = min(n, stripe - within)
                inner = (row // len(places)) * stripe + within
            data = region.read(base + inner, n)
            if len(data) != n:
                raise IOError("the LVM volume is incomplete")
            found.append(data)
            offset += n
        return b''.join(found)
    return Region(f"lvm:{vg_name}/{name}", f"LVM {vg_name}/{name}", size, read)


# ── File systems ──────────────────────────────────────────────────────────────

_NAMES = {'EXT2': 'ext2', 'EXT3': 'ext3', 'EXT4': 'ext4', 'NTFS': 'NTFS', 'FAT12': 'FAT', 'FAT16': 'FAT',
          'FAT32': 'FAT', 'EXFAT': 'exFAT', 'HFS': 'HFS+', 'FFS1': 'UFS', 'FFS1B': 'UFS', 'FFS2': 'UFS',
          'ISO9660': 'ISO 9660', 'YAFFS2': 'YAFFS2'}
_BY_TYPE = {int(getattr(pytsk3, f'TSK_FS_TYPE_{key}')): name for key, name in _NAMES.items()}


def _unreadable(region: Region) -> Optional[str]:
    """What is there, if it is something known that can't be opened."""
    head = region.read(0, 72 * 1024)
    if not any(head[:4096]) and b'pool_guid' in head:
        return "ZFS"
    for at, magic, name in (
            (0, b'LUKS\xba\xbe', "encrypted (LUKS)"), (3, b'-FVE-FS-', "encrypted (BitLocker)"),
            (4086, b'SWAPSPACE2', "swap"), (0, b'XFSB', "XFS"), (65600, b'_BHRfS_M', "Btrfs"),
            (0, b'hsqs', "SquashFS"), (1024, b'\xe2\xe1\xf5\xe0', "EROFS")):
        if head[at:at + len(magic)] == magic:
            return name
    return None


@dataclass
class Volume:
    id: str
    label: str
    size: int
    file_system: Optional[str] = None
    mounted_at: Optional[str] = None    # where the VM last had it, if it says so
    note: Optional[str] = None          # why it can't be opened
    fs: object = None
    image: Optional[_Image] = None

    def shown(self) -> dict:
        return {k: getattr(self, k) for k in ('id', 'label', 'size', 'file_system', 'mounted_at', 'note')}


def _part(reader: DiskReader, start: int, size: int) -> Callable[[int, int], bytes]:
    return lambda offset, length: reader.read(start + offset, min(length, size - offset)) if offset < size else b''


def _regions(number: int, reader: DiskReader) -> Iterator[Region]:
    whole = Region(f"disk{number}", f"Disk {number}", reader.size, _part(reader, 0, reader.size))
    if read_lvm_label(whole):
        yield whole
        return
    try:
        table = pytsk3.Volume_Info(_Image(whole.read, whole.size))
    except (OSError, RuntimeError):
        yield whole
        return
    n = 0
    for part in table:
        if int(part.flags) != int(pytsk3.TSK_VS_PART_FLAG_ALLOC):
            continue
        n += 1
        start, size = part.start * table.info.block_size, part.len * table.info.block_size
        yield Region(f"disk{number}p{n}", f"Disk {number}, partition {n}", size, _part(reader, start, size))


def _open(region: Region) -> Volume:
    volume = Volume(region.id, region.label, region.size)
    try:
        known = _unreadable(region)
        if known:
            volume.note = f"{known}, can't be opened"
            return volume
        volume.image = _Image(region.read, region.size)
        volume.fs = pytsk3.FS_Info(volume.image)
        volume.file_system = _BY_TYPE.get(int(volume.fs.info.ftype), 'unknown')
        if volume.file_system.startswith('ext'):
            last = region.read(1024 + 136, 64).split(b'\0')[0].decode('utf-8', 'replace')
            volume.mounted_at = last if last.startswith('/') else None
    except (OSError, RuntimeError):
        failed = volume.image and volume.image.failure
        volume.fs = None
        volume.note = f"Could not be read: {failed}" if failed else "No known file system"
    return volume


def open_volumes(dest) -> List[Volume]:
    regions: List[Region] = []
    disks = sorted((n, s) for n, s in dest.list_files().items() if _DISK_DATA.search(n))
    if not disks:
        raise ValueError("The backup contains no disk data")
    for number, (name, size) in enumerate(disks, 1):
        regions.extend(_regions(number, DiskReader(dest, name, size)))

    volumes: List[Volume] = []
    groups: Dict[str, dict] = {}
    members: Dict[str, Region] = {}
    for region in regions:
        try:
            label = read_lvm_label(region)
        except (ValueError, IndexError, KeyError, struct.error, UnicodeDecodeError):
            volumes.append(Volume(region.id, region.label, region.size, note="LVM, but its description is damaged"))
            continue
        if not label:
            volumes.append(_open(region))
            continue
        members[label[0]] = region
        for name, vg in label[1].items():
            if isinstance(vg, dict) and 'physical_volumes' in vg:
                if vg.get('seqno', 0) >= groups.get(name, {}).get('seqno', 0):
                    groups[name] = vg
    for vg_name, vg in sorted(groups.items()):
        for name, lv in sorted(vg.get('logical_volumes', {}).items()):
            if 'VISIBLE' not in lv.get('status', []):
                continue
            try:
                volumes.append(_open(_logical_volume(vg_name, vg, name, lv, members)))
            except (ValueError, KeyError, TypeError) as e:
                volumes.append(Volume(f"lvm:{vg_name}/{name}", f"LVM {vg_name}/{name}", 0, note=str(e)))
    return volumes


# ── Files ─────────────────────────────────────────────────────────────────────

_FOLDER, _FILE, _LINK = 'folder', 'file', 'link'


def _kind(meta) -> Optional[str]:
    kinds = {int(pytsk3.TSK_FS_META_TYPE_DIR): _FOLDER, int(pytsk3.TSK_FS_META_TYPE_REG): _FILE,
             int(pytsk3.TSK_FS_META_TYPE_LNK): _LINK}
    return kinds.get(int(meta.type))


# Attributes of NTFS files
_INDEX_ROOT, _INDEX_ALLOCATION, _REPARSE_POINT, _DATA = 0x90, 0xA0, 0xC0, 0x80
_SYMLINK_TAGS = (0xA000000C, 0xA0000003)


def _attributes(f) -> Dict[int, object]:
    """By type; without the named streams, except for those of folders ($I30)."""
    found = {}
    for attr in f:
        name = attr.info.name
        if not name or name in (b'$I30', '$I30', b'N/A', 'N/A'):
            found.setdefault(int(attr.info.type), attr.info)
    return found


def _index_entries(node: bytes) -> Iterator[tuple[Optional[int], bytes, int]]:
    """(block below, file name record, file number) for the entries of an index node"""
    at, end = struct.unpack_from('<II', node, 0)
    while at + 16 <= min(end, len(node)):
        number, length, content, flags = struct.unpack_from('<QHHI', node, at)
        if length < 16 or at + length > len(node):
            raise IOError("the folder is damaged")
        below = struct.unpack_from('<Q', node, at + length - 8)[0] if flags & 1 else None
        last = flags & 2
        yield below, b'' if last else node[at + 16:at + 16 + content], number & 0xFFFFFFFFFFFF
        if last:
            return
        at += length


def _list_ntfs(volume: Volume, inode: int, at_top: bool) -> List[dict]:
    """
    From the folder's own index. The library would first go through the file
    table of the whole disk, to look for deleted files.
    """
    f = volume.fs.open_meta(inode=inode)
    attributes = _attributes(f)
    if _INDEX_ROOT not in attributes:
        raise ValueError("This is not a folder")
    root, blocks = attributes[_INDEX_ROOT], attributes.get(_INDEX_ALLOCATION)
    top = f.read_random(0, root.size, int(root.type), root.id)
    block_size = struct.unpack_from('<I', top, 8)[0]
    cluster = volume.fs.info.block_size
    unit = cluster if block_size >= cluster else SECTOR
    entries, todo, seen = [], [top[16:]], set()
    while todo:
        for below, record, number in _index_entries(todo.pop()):
            if below is not None and below not in seen:
                seen.add(below)
                block = bytearray(f.read_random(below * unit, block_size, int(blocks.type), blocks.id))
                if block[:4] != b'INDX' or len(block) != block_size:
                    raise IOError("the folder is damaged")
                # The end of each sector is stored at the start of the block
                fix, count = struct.unpack_from('<HH', block, 4)
                for i in range(1, count):
                    end = i * SECTOR
                    if block[end - 2:end] != block[fix:fix + 2]:
                        raise IOError("the folder is damaged")
                    block[end - 2:end] = block[fix + 2 * i:fix + 2 * i + 2]
                todo.append(bytes(block[24:]))
            if not record:
                continue
            modified, size, flags = struct.unpack_from('<Q', record, 16)[0], *struct.unpack_from('<QI', record, 48)
            length, kind_of_name = record[64], record[65]
            if kind_of_name == 2 or (at_top and number < 24):
                continue  # the short name of an entry that has a long one; NTFS's own files
            kind = _FOLDER if flags & 0x10000000 else _FILE
            if flags & 0x400 and kind == _FOLDER:
                kind = _LINK
            entries.append({
                'name': record[66:66 + 2 * length].decode('utf-16-le', 'replace'), 'inode': number, 'kind': kind,
                'size': size, 'modified': max(0, modified // 10_000_000 - 11644473600) or None})
    return entries


def _refuse_special(f) -> None:
    """Files whose visible contents aren't what is stored would come out as zeros."""
    attributes = _attributes(f)
    if _REPARSE_POINT in attributes:
        point = attributes[_REPARSE_POINT]
        tag = struct.unpack('<I', f.read_random(0, 4, int(point.type), point.id))[0]
        raise ValueError("This is a link" if tag in _SYMLINK_TAGS else
                         "Windows stored this file in a special form (deduplicated, compacted or in the cloud) "
                         "that can't be read here. Restore the whole VM to get it")
    if _DATA in attributes and int(attributes[_DATA].flags) & int(pytsk3.TSK_FS_ATTR_ENC):
        raise ValueError("Windows encrypted this file (EFS)")


def _check(volume: Volume) -> None:
    failure, volume.image.failure = volume.image.failure, None
    if failure:
        raise IOError(f"a part of the disk could not be read: {failure}")


@contextmanager
def _reading(volume: Volume):
    """Turns a failed read into an IOError, however the library reports it."""
    volume.image.failure = None
    try:
        yield
    except RuntimeError:
        _check(volume)
        raise
    _check(volume)


def list_folder(volume: Volume, inode: Optional[int]) -> List[dict]:
    """The files and folders in a folder; without an inode, in the top one."""
    with _reading(volume):
        return _list(volume, inode)


def _list(volume: Volume, inode: Optional[int]) -> List[dict]:
    root = volume.fs.info.root_inum
    if volume.file_system == 'NTFS':
        at_top = inode is None or inode == root
        entries = _list_ntfs(volume, root if at_top else inode, at_top)
        entries.sort(key=lambda e: (e['kind'] != _FOLDER, e['name'].lower(), e['name']))
        return entries
    folder = volume.fs.open_dir(inode=root if inode is None else inode)
    entries, seen = [], set()
    for item in folder:
        name_info, meta = item.info.name, item.info.meta
        if name_info is None or name_info.name is None or meta is None:
            continue
        if int(name_info.flags) & int(pytsk3.TSK_FS_NAME_FLAG_UNALLOC) or not int(meta.flags) & int(pytsk3.TSK_FS_META_FLAG_ALLOC):
            continue  # deleted
        name = name_info.name.decode('utf-8', 'replace')
        kind = _kind(meta)
        at_top = inode is None or inode == root
        if name in ('.', '..') or not kind or name in seen or (at_top and name.startswith('$')):
            continue  # including what only the file system itself uses
        seen.add(name)
        entry = {'name': name, 'inode': meta.addr, 'kind': kind, 'size': meta.size, 'modified': meta.mtime or None}
        if kind == _LINK and meta.link:
            entry['link'] = meta.link.decode('utf-8', 'replace') if isinstance(meta.link, bytes) else str(meta.link)
        entries.append(entry)
    entries.sort(key=lambda e: (e['kind'] != _FOLDER, e['name'].lower(), e['name']))
    return entries


def read_file(volume: Volume, inode: int) -> tuple[int, Iterator[bytes]]:
    """(size, contents). Raises IOError at the first part that can't be read."""
    with _reading(volume):
        f = volume.fs.open_meta(inode=inode)
        if _kind(f.info.meta) != _FILE:
            raise ValueError("This is not a file")
        if volume.file_system == 'NTFS':
            _refuse_special(f)
    size = f.info.meta.size

    def content():
        done = 0
        while done < size:
            with _reading(volume):
                data = f.read_random(done, min(COPY_SIZE, size - done))
            if not data:
                raise IOError("a part of the file could not be read")
            done += len(data)
            yield data
    return size, content()


def walk(volume: Volume, inode: Optional[int]) -> Iterator[tuple[str, dict]]:
    """Everything below a folder, as (path, entry)."""
    todo, seen = [('', inode)], {inode}
    while todo:
        path, folder = todo.pop()
        for entry in list_folder(volume, folder):
            name = entry['name'].replace('/', '_').replace('\\', '_')
            where = f"{path}{name}"
            yield where, entry
            if entry['kind'] == _FOLDER and entry['inode'] not in seen:
                seen.add(entry['inode'])
                todo.append((where + '/', entry['inode']))
