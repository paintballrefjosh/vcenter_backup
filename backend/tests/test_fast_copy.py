"""Reading ahead, and writing to an SSH server without waiting for each reply."""
import io
import os
import time

import pytest

from app.models.backup import BackupJob, JobStatus, JobType
from app.services import transfer
from app.services.transfer import CHUNK_SIZE, SSHDestination, _ReadAhead
from tests import fakes
from tests.fakes import MB, VM, SSHServer
from tests.test_backup_integrity import env  # noqa: F401


@pytest.fixture(autouse=True)
def healthy_server(monkeypatch):
    monkeypatch.setattr(fakes._Handle, 'full_at', None)
    monkeypatch.setattr(fakes._Handle, 'on_write', None)


@pytest.fixture
def server():
    s = SSHServer()
    yield s
    s.close()


@pytest.fixture
def dest(server, tmp_path, monkeypatch):
    monkeypatch.setattr(transfer, '_ssh_connect', server.connect)
    d = SSHDestination('h', 'u', 'p', None, str(tmp_path / 'job'))
    d.prepare()
    yield d
    d.close()


def store(dest, name, data, step=MB):
    w = dest.create(name)
    for o in range(0, len(data), step):
        w.write_at(o, data[o:o + step])
    w.finish(len(data))


# ── Writing ──

def test_contents_and_holes(dest, tmp_path):
    data = os.urandom(9 * MB + 12345)
    store(dest, 'a', data)
    w = dest.create('b')
    w.write_at(0, data[:MB])
    w.write_at(5 * MB, data[5 * MB:6 * MB])
    w.finish(8 * MB)
    assert (tmp_path / 'job/a').read_bytes() == data
    assert (tmp_path / 'job/b').read_bytes() == (
        data[:MB] + bytes(4 * MB) + data[5 * MB:6 * MB] + bytes(2 * MB))


@pytest.mark.parametrize('size, full_at', [
    (9 * MB, 0), (9 * MB, 4 * MB), (9 * MB, 9 * MB - 1),  # the first, a middle and the very last block
    (100, 0)])
def test_full_disk_is_an_error(dest, monkeypatch, size, full_at):
    monkeypatch.setattr(fakes._Handle, 'full_at', full_at)
    with pytest.raises(OSError):
        store(dest, 'a', os.urandom(size))


@pytest.mark.parametrize('at', [0, 4 * MB, 9 * MB - 32768])
def test_lost_connection_is_an_error(dest, server, monkeypatch, at):
    def drop(offset):
        if offset >= at:
            for t in server.transports:
                t.close()
    monkeypatch.setattr(fakes._Handle, 'on_write', staticmethod(drop))
    with pytest.raises(Exception):
        store(dest, 'a', os.urandom(9 * MB))


def test_next_file_is_not_confused_by_a_failed_one(dest, tmp_path, monkeypatch):
    data = os.urandom(5 * MB)
    monkeypatch.setattr(fakes._Handle, 'full_at', MB)
    w = dest.create('a')
    with pytest.raises(OSError):
        for o in range(0, len(data), MB):
            w.write_at(o, data[o:o + MB])
        w.finish(len(data))
    w.abort()
    monkeypatch.setattr(fakes._Handle, 'full_at', None)
    store(dest, 'b', data)
    assert (tmp_path / 'job/b').read_bytes() == data


@pytest.mark.parametrize('cbt', [False, True])
async def test_backup_to_a_full_disk_fails(env, monkeypatch, cbt):  # noqa: F811
    if not await _is_ssh(env):
        pytest.skip('only the SSH server can be made full')
    if cbt:
        await env.use_cbt()
    env.vm.write_disk(os.urandom(2 * MB))
    monkeypatch.setattr(fakes._Handle, 'full_at', 2 * MB - 1)  # the disk's last block
    job = await env.run()
    assert job.status == JobStatus.failed and env.vm.snaps == []
    monkeypatch.setattr(fakes._Handle, 'full_at', None)
    job = await env.run(JobType.incremental)
    assert job.status == JobStatus.success and env.data(job) == env.store.files[VM.F]


async def _is_ssh(env):  # noqa: F811
    from app.models.settings import BackupTarget, TargetType
    async with env.sessions() as db:
        return (await db.get(BackupTarget, 1)).type == TargetType.ssh


# ── Reading backups back ──

@pytest.fixture(params=[True, False])
def commands(request, monkeypatch):
    monkeypatch.setattr(fakes._Auth, 'commands', request.param)
    return request.param


def read_back(dest, name):
    r = dest.open_read(name)
    try:
        assert isinstance(r, transfer._SSHStream) == fakes._Auth.commands
        return drain(r, 300_000)
    finally:
        r.close()


def test_stored_file_reads_back(dest, commands):
    data = os.urandom(3 * MB + 5)
    store(dest, "it's $x;.vmdk", data)
    assert read_back(dest, "it's $x;.vmdk") == data


def test_pieces_read_back_in_order(dest, commands):
    parts = [os.urandom(100_000 + i) for i in range(12)]
    dest.start_pieces('d')
    for i in reversed(range(12)):
        store(dest, transfer.piece_path('d', i), parts[i])
    assert read_back(dest, 'd') == b''.join(parts)


def test_empty_file_reads_back(dest):
    store(dest, 'a', b'')
    r = dest.open_read('a')
    assert r.read(10) == b''


def test_connection_lost_while_reading_is_an_error(dest, server, monkeypatch):
    store(dest, 'a', os.urandom(40 * MB))
    r = dest.open_read('a')
    r.read(MB)
    for t in server.transports:
        t.close()
    with pytest.raises(OSError):
        drain(r, MB)


@pytest.mark.parametrize('cbt', [False, True])
async def test_restore_both_ways(env, commands, cbt):  # noqa: F811
    if cbt:
        await env.use_cbt()
    env.vm.write_disk(os.urandom(2 * MB))
    want = env.store.files[VM.F]
    source = await env.run()
    env.vm.write_disk(b'ruined')
    async with env.sessions() as db:
        db.add(BackupJob(id=99, group_id=1, vm_name='web', vm_id='uuid-1', vcenter_id=1,
                         type=JobType.restore, source_job_id=source.id))
        await db.commit()
        await env.service.execute_restore(db, 99)
    job = await env.job(99)
    assert job.status == JobStatus.success, job.error_message
    assert env.store.files[VM.F] == want


# ── Reading ahead ──

class Resp(io.BytesIO):
    headers = {}
    fail_at = None

    def read(self, n):
        if self.fail_at is not None and self.tell() >= self.fail_at:
            raise ConnectionResetError('gone')
        return super().read(n)


def drain(r, n):
    out = b''
    while chunk := r.read(n):
        assert len(chunk) <= n
        out += chunk
    return out


@pytest.mark.parametrize('length', [None, 0, 1, 3 * MB, 3 * MB + 7])
@pytest.mark.parametrize('n', [CHUNK_SIZE, 300_000])
def test_same_bytes(length, n):
    data = os.urandom(4 * MB + 99)
    resp = Resp(data)
    with _ReadAhead(resp, length) as r:
        assert drain(r, n) == data[:length] and r.read(n) == b''
    assert resp.closed


def test_read_error_arrives_after_the_data_before_it():
    resp = Resp(bytes(5 * MB))
    resp.fail_at = 2 * MB
    with _ReadAhead(resp) as r:
        assert len(r.read(MB)) == len(r.read(MB)) == MB
        with pytest.raises(ConnectionResetError):
            r.read(MB)
    assert resp.closed


def test_memory_is_bounded_and_giving_up_ends_the_thread():
    resp = Resp(bytes(60 * MB))
    with pytest.raises(ValueError):
        with _ReadAhead(resp) as r:
            r.read(MB)
            time.sleep(0.5)
            assert resp.tell() <= (r.DEPTH + 2) * MB
            raise ValueError
    assert not r._thread.is_alive() and resp.closed


# ── New encryption keys while a command ends ──

@pytest.mark.parametrize('limit', [60_000, 120_000, 150_000, 180_000, 199_000])
def test_connection_survives_new_keys_at_the_end_of_a_command(dest, limit):
    """paramiko used to wait for itself when both happened together."""
    data = os.urandom(200_000)
    store(dest, 'a', data)
    transport = dest.client.get_transport()
    transport.clear_to_send_timeout = 2
    transport.packetizer.REKEY_BYTES = limit
    for _ in range(6):
        r = dest.open_read('a')
        assert isinstance(r, transfer._SSHStream)
        assert drain(r, 50_000) == data
        time.sleep(.05)
        r.close()
    assert transport.is_active()
