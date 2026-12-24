"""
The process that reads files out of one backup. Started by file_restore.

It gets JSON lines on stdin, first where the backup is, then requests. It
answers `volumes` and `list` with a JSON line each. `file` and `folder` are
answered with one JSON line followed by the contents, and end the process: an
exit code other than 0 means that the contents are incomplete.
"""
import json
import os
import sys
import time
import zipfile

from app.services import disk_image
from app.services.transfer import open_storage


def zip_folder(volume, inode, out) -> None:
    skipped = []
    with zipfile.ZipFile(out, 'w', zipfile.ZIP_DEFLATED, compresslevel=1) as archive:
        for path, entry in disk_image.walk(volume, inode):
            when = time.gmtime(max(entry['modified'] or 0, 315532800))  # ZIP starts in 1980
            info = zipfile.ZipInfo(path, when[:6])
            info.compress_type = zipfile.ZIP_DEFLATED
            if entry['kind'] == 'folder':
                archive.writestr(zipfile.ZipInfo(path + '/', when[:6]), b'')
                continue
            if entry['kind'] == 'link':
                skipped.append(f"{path}: link to {entry.get('link', '?')}")
                continue
            try:
                size, content = disk_image.read_file(volume, entry['inode'])
                first = next(content, b'')
            except (OSError, ValueError) as e:
                skipped.append(f"{path}: can't be read ({e})")
                continue
            with archive.open(info, 'w', force_zip64=True) as f:
                f.write(first)
                for data in content:
                    f.write(data)
        if skipped:
            archive.writestr("_not_included.txt", "\n".join(skipped) + "\n")


def main() -> int:
    # Nothing but answers may get into the output
    out = os.fdopen(os.dup(1), 'wb')
    os.dup2(2, 1)

    def answer(data: dict) -> None:
        out.write(json.dumps(data).encode() + b'\n')
        out.flush()

    try:
        dest = open_storage(json.loads(sys.stdin.readline()))
        volumes = {v.id: v for v in disk_image.open_volumes(dest)}
    except FileNotFoundError:
        answer({'error': "The files of this backup are not on the target any more", 'ended': True})
        return 1
    except Exception as e:
        answer({'error': str(e) or type(e).__name__, 'ended': True})
        return 1

    for line in sys.stdin:
        request = json.loads(line)
        try:
            if request['do'] == 'volumes':
                answer({'volumes': [v.shown() for v in volumes.values()]})
                continue
            volume = volumes.get(request['volume'])
            if volume is None or volume.fs is None:
                raise ValueError("This volume can't be opened")
            if request['do'] == 'list':
                entries = disk_image.list_folder(volume, request['inode'])
                answer({'entries': entries[:disk_image.MAX_ENTRIES], 'total': len(entries)})
                continue
            if request['do'] == 'file':
                size, content = disk_image.read_file(volume, request['inode'])
                answer({'size': size})
                for data in content:
                    out.write(data)
            else:
                disk_image.list_folder(volume, request['inode'])  # raises if it isn't one
                answer({'size': None})
                zip_folder(volume, request['inode'], out)
            out.flush()
            return 0
        except BrokenPipeError:
            return 1  # the download was cancelled
        except Exception as e:
            if request['do'] not in ('volumes', 'list'):
                print(f"Reading a file from a backup failed: {e}", file=sys.stderr)
            answer({'error': str(e) or type(e).__name__})
            if request['do'] not in ('volumes', 'list'):
                return 1
    return 0


if __name__ == '__main__':
    code = main()
    sys.stderr.flush()
    os._exit(code)  # without waiting for the connection's threads
