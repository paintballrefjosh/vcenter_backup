"""A fake vCenter (VM objects + datastore HTTP) and a real in-process SFTP server."""
import http.server
import os
import socket
import subprocess
import threading
import urllib.parse
from types import SimpleNamespace as NS

import paramiko

from app.services.storage import SSHTransport

MB = 1024 * 1024


class Datastore:
    """Serves files over HTTP the way vCenter's /folder endpoint does."""
    def __init__(self):
        self.files: dict[str, bytes] = {}
        self.truncate: set[str] = set()   # names whose download is cut short
        self.on_put = None
        self.fail_put: set[str] = set()
        self.on_get = None                # callback(name) before a GET is answered
        self.gets: list[str] = []
        self.ranges: list[tuple] = []     # (name, start, end) of partial GETs
        self.support_range = True
        store = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def _reply(self, body):
                u = urllib.parse.urlparse(self.path)
                q = urllib.parse.parse_qs(u.query)
                name = f"[{q['dsName'][0]}] {urllib.parse.unquote(u.path)[len('/folder/'):]}"
                if body:
                    store.gets.append(name)
                    if store.on_get:
                        store.on_get(name)
                data = store.files.get(name)
                if data is None:
                    self.send_error(404)
                    return
                asked = self.headers.get('Range') if store.support_range else None
                total = len(data)
                if asked:
                    start, end = (int(n) for n in asked[len('bytes='):].split('-'))
                    store.ranges.append((name, start, end + 1))
                    data = data[start:end + 1]
                self.send_response(206 if asked else 200)
                if asked:
                    self.send_header('Content-Range', f'bytes {start}-{start + len(data) - 1}/{total}')
                self.send_header('Content-Length', str(len(data)))
                self.end_headers()
                if body:
                    self.wfile.write(data[:len(data) // 2] if name in store.truncate else data)

            def do_GET(self): self._reply(True)
            def do_HEAD(self): self._reply(False)

            def do_PUT(self):
                u = urllib.parse.urlparse(self.path)
                ds = urllib.parse.parse_qs(u.query)['dsName'][0]
                name = f"[{ds}] {urllib.parse.unquote(u.path)[len('/folder/'):]}"
                if store.on_put:
                    store.on_put(name)
                store.files[name] = self.rfile.read(int(self.headers['Content-Length']))
                self.send_response(500 if name in store.fail_put else 201)
                self.send_header('Content-Length', '0')
                self.end_headers()
            def log_message(self, *a): pass

        self.server = http.server.ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_port}"
        threading.Thread(target=self.server.serve_forever, args=(0.01,), daemon=True).start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()


def task(error=None):
    state = 'error' if error else 'success'
    return NS(info=NS(state=state, error=NS(msg=error) if error else None))


class Snapshot:
    def __init__(self, vm, name, writable=False):
        self.vm, self.name = vm, name
        self.snapshot, self.childSnapshotList = self, []
        self.config = vm.make_config(on_snapshot=False)
        if writable:                           # Windows with VSS: has a delta of its own
            disk = self.config.hardware.device[0]
            disk.backing = NS(fileName='[ds1] web/web-000002.vmdk', changeId=vm.change_id)

    def RemoveSnapshot_Task(self, removeChildren):
        if self.vm.fail_removals:
            self.vm.fail_removals -= 1
            return task('session lost')
        self.vm.snaps.remove(self)
        return task()


class VM:
    """One VM with a .vmx, an .nvram and a single 2 MB disk."""
    D = '[ds1] web/web.vmdk'
    F = '[ds1] web/web-flat.vmdk'

    def __init__(self, store):
        self.store, self.snaps, self.generation = store, [], 1
        self.fail_removals = 0
        self.vss = False
        self.quiesced = []                     # of each snapshot taken
        self.name = 'web'
        self.fail_power_on = False
        self.runtime = NS(powerState='poweredOn')
        self.history = {}                      # change ID: disk contents
        self.cbt_error = False
        self.cbt_reply_length = None
        self._moId = 'vm-1'
        self.summary = NS(config=NS(uuid='uuid-1'))
        store.files.update({
            '[ds1] web/web.vmx': b'config', self.D: b'descriptor',
            self.F: b'A' * MB + bytes(MB),
        })
        self.history[self.change_id] = store.files[self.F]

    def PowerOn(self):
        if self.fail_power_on:
            return task('no host available')
        self.runtime.powerState = 'poweredOn'
        return task()

    def PowerOff(self):
        self.runtime.powerState = 'poweredOff'
        return task()

    def write_disk(self, data: bytes):
        """Guest writes: same disk size, new contents."""
        self.generation += 1
        self.store.files[self.F] = data.ljust(2 * MB, b'\0')
        self.history[self.change_id] = self.store.files[self.F]

    @property
    def change_id(self): return f'id/{self.generation}'

    def make_config(self, on_snapshot):
        backing = NS(fileName=self.D, changeId=self.change_id, parent=None)
        if on_snapshot:
            backing = NS(fileName='[ds1] web/web-000001.vmdk', parent=backing)
        return NS(changeTrackingEnabled=True, hardware=NS(device=[
            NS(key=2000, capacityInKB=2048, capacityInBytes=2 * MB, backing=backing), NS(key=4000)]))

    @property
    def config(self): return self.make_config(bool(self.snaps))

    @property
    def snapshot(self): return NS(rootSnapshotList=list(self.snaps)) if self.snaps else None

    @property
    def layoutEx(self):
        f = lambda key, name, type: NS(key=key, name=name, type=type, size=1)
        files = [f(0, '[ds1] web/web.vmx', 'config'), f(1, '[ds1] web/web.nvram', 'nvram'),
                 f(2, self.D, 'diskDescriptor'), f(3, self.F, 'diskExtent'),
                 f(4, '[ds1] web/web-ctk.vmdk', 'diskExtent')]
        chain = [NS(fileKey=[2, 3, 4])]
        if self.snaps:
            files += [f(5, '[ds1] web/web-000001.vmdk', 'diskDescriptor'),
                      f(6, '[ds1] web/web-000001-sesparse.vmdk', 'diskExtent')]
            chain.append(NS(fileKey=[5, 6]))
        return NS(file=files, disk=[NS(key=2000, chain=chain)])

    def CreateSnapshot_Task(self, name, quiesce=False, **kw):
        assert not self.snaps, 'one snapshot at a time'
        self.quiesced.append(quiesce)
        self.snaps.append(Snapshot(self, name, writable=self.vss and quiesce))
        return task()

    def QueryChangedDiskAreas(self, snapshot, deviceKey, startOffset, changeId):
        assert isinstance(snapshot, Snapshot)
        if self.cbt_error:
            raise RuntimeError('change ID is not valid')
        block = 64 * 1024
        length = self.cbt_reply_length or 2 * MB
        old, new = self.history[changeId], self.history[self.change_id]
        return NS(startOffset=startOffset, length=length, changedArea=[
            NS(start=o, length=block) for o in range(startOffset, startOffset + length, block)
            if old[o:o + block] != new[o:o + block]])


# ── SFTP server ──────────────────────────────────────────────────────────────

class _Handle(paramiko.SFTPHandle):
    full_at = None   # the disk is full: blocks from this offset on are refused
    on_write = None  # callback(offset) before a block is stored

    def write(self, offset, data):
        if _Handle.on_write:
            _Handle.on_write(offset)
        if _Handle.full_at is not None and offset + len(data) > _Handle.full_at:
            return paramiko.SFTP_FAILURE
        return super().write(offset, data)

    def stat(self): return paramiko.SFTPAttributes.from_stat(os.fstat(self.writefile.fileno()))
    def chattr(self, attr):
        self.writefile.flush()
        os.ftruncate(self.writefile.fileno(), attr.st_size)
        return paramiko.SFTP_OK


def _guard(fn):
    def wrapped(*a):
        try:
            return fn(*a)
        except OSError as e:
            return paramiko.SFTPServer.convert_errno(e.errno)
    return wrapped


class _SFTP(paramiko.SFTPServerInterface):
    @_guard
    def open(self, path, flags, attr):
        fd = os.open(path, flags, 0o644)
        h = _Handle(flags)
        h.readfile = h.writefile = os.fdopen(fd, 'wb' if flags & os.O_WRONLY else 'rb')
        return h

    @_guard
    def list_folder(self, path):
        out = []
        for n in os.listdir(path):
            a = paramiko.SFTPAttributes.from_stat(os.lstat(os.path.join(path, n)))
            a.filename = n
            out.append(a)
        return out

    @_guard
    def stat(self, path): return paramiko.SFTPAttributes.from_stat(os.stat(path))
    lstat = stat

    @_guard
    def remove(self, path): os.remove(path); return paramiko.SFTP_OK
    @_guard
    def mkdir(self, path, attr): os.mkdir(path); return paramiko.SFTP_OK
    @_guard
    def rmdir(self, path): os.rmdir(path); return paramiko.SFTP_OK
    @_guard
    def rename(self, old, new): os.rename(old, new); return paramiko.SFTP_OK
    @_guard
    def chattr(self, path, attr): os.chmod(path, attr.st_mode); return paramiko.SFTP_OK


class _Auth(paramiko.ServerInterface):
    def __init__(self, passwords): self.passwords = passwords

    def check_auth_password(self, u, p):
        self.passwords.append(p)
        return paramiko.AUTH_SUCCESSFUL

    def get_allowed_auths(self, u): return 'password'
    def check_channel_request(self, kind, chanid): return paramiko.OPEN_SUCCEEDED

    commands = True   # False: only SFTP is allowed

    def check_channel_exec_request(self, channel, command):
        if not _Auth.commands:
            return False

        def run():
            done = subprocess.run(command, shell=True, stdout=subprocess.PIPE)
            channel.sendall(done.stdout)
            channel.send_exit_status(done.returncode)
            channel.close()
        threading.Thread(target=run, daemon=True).start()
        return True


_HOST_KEY = paramiko.RSAKey.generate(2048)   # slow, so shared by all tests


class SSHServer:
    def __init__(self, key=None):
        self.key = key or _HOST_KEY
        self.passwords = []
        self.sock = socket.create_server(('127.0.0.1', 0))
        self.port = self.sock.getsockname()[1]
        self.transports = []
        threading.Thread(target=self._serve, daemon=True).start()

    def _serve(self):
        while True:
            try:
                conn, _ = self.sock.accept()
            except OSError:
                return
            t = paramiko.Transport(conn)
            t.add_server_key(self.key)
            t.set_subsystem_handler('sftp', paramiko.SFTPServer, _SFTP)
            self.transports.append(t)
            try:
                t.start_server(server=_Auth(self.passwords))
            except (paramiko.SSHException, EOFError, OSError):
                pass  # the client hung up, for example over the host key

    def connect(self, host, username, password, host_key=None):
        c = paramiko.SSHClient()
        c.set_missing_host_key_policy(paramiko.AutoAddPolicy())
        c.connect('127.0.0.1', port=self.port, username='u', password='p',
                  look_for_keys=False, allow_agent=False, transport_factory=SSHTransport)
        return c

    def close(self):
        self.sock.close()
        for t in self.transports:
            t.close()
