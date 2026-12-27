"""Reading ahead, and writing to an SSH server without waiting for each reply."""
import io
import os
import threading
import time

import pytest

from app.models.backup import JobStatus, JobType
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
    before = threading.active_count()
    with pytest.raises(ValueError):
        with _ReadAhead(resp) as r:
            r.read(MB)
            time.sleep(0.5)
            assert resp.tell() <= (r.DEPTH + 2) * MB
            raise ValueError
    assert threading.active_count() == before and resp.closed
