"""Backups that copy only changed pieces: they must equal a full copy, always."""
import os
import random
import shutil

import pytest

from app.models.backup import JobStatus, JobType
from app.services import transfer
from tests.fakes import MB, VM
from tests.test_backup_integrity import env  # noqa: F401
from tests.test_restore_retention import restore

KB = 1024
PIECE = 256 * KB        # the 2 MB test disk has 8 pieces


@pytest.fixture
async def cbt(env, monkeypatch):  # noqa: F811
    monkeypatch.setattr(transfer, 'PIECE_SIZE', PIECE)
    monkeypatch.setattr(transfer, 'CHUNK_SIZE', 64 * KB)
    await env.use_cbt()
    env.vm.write_disk(bytes(random.Random(1).randbytes(2 * MB)))
    return env


def patch(env, offset, data):  # noqa: F811
    old = env.store.files[VM.F]
    env.vm.write_disk(old[:offset] + data + old[offset + len(data):])


def shared(env, a, b):  # noqa: F811
    return [os.path.samefile(x, y) for x, y in zip(env.pieces(a), env.pieces(b))]


async def test_only_changed_pieces_are_read_and_stored(cbt):
    env = cbt  # noqa: F811
    first = await env.run()
    before = env.data(first)
    assert before == env.store.files[VM.F] and len(env.pieces(first)) == 8
    patch(env, PIECE - 10, b'x' * 20)          # across pieces 0 and 1
    patch(env, 5 * PIECE, b'y')
    env.store.gets.clear()
    second = await env.run(JobType.incremental)
    assert second.status == JobStatus.success, second.error_message
    assert env.data(second) == env.store.files[VM.F] and env.data(first) == before
    assert shared(env, first, second) == [False, False, True, True, True, False, True, True]
    assert env.store.ranges == [(VM.F, 0, 2 * PIECE), (VM.F, 5 * PIECE, 6 * PIECE)]
    assert second.size_bytes < 4 * PIECE and second.total_size_bytes >= 2 * MB
    full = await env.run(JobType.full)
    assert env.data(full) == env.store.files[VM.F] and not any(shared(env, second, full))


async def test_long_chain_survives_deleting_old_backups(cbt):
    env, rnd = cbt, random.Random(7)  # noqa: F811
    jobs = [await env.run()]
    contents = [env.store.files[VM.F]]
    for _ in range(6):
        for _ in range(rnd.randint(0, 3)):
            n = rnd.choice([1, 5000, 200 * KB])
            offset = rnd.randrange(2 * MB - n)
            patch(env, offset, rnd.choice([bytes(n), rnd.randbytes(n)]))
        jobs.append(await env.run(JobType.incremental))
        contents.append(env.store.files[VM.F])
    assert [env.data(j) for j in jobs] == contents
    async with env.sessions() as db:
        for j in jobs[:-1]:
            await env.service.delete_job_files(db, j.id)
    assert env.data(jobs[-1]) == contents[-1]
    env.vm.write_disk(b'ruined')
    job = await restore(env, jobs[-1])
    assert job.status == JobStatus.success, job.error_message
    assert env.store.files[VM.F] == contents[-1]


async def test_zeroed_piece_replaces_old_data(cbt):
    env = cbt  # noqa: F811
    await env.run()
    patch(env, 2 * PIECE, bytes(PIECE))
    job = await env.run(JobType.incremental)
    assert env.data(job) == env.store.files[VM.F]
    assert env.pieces(job)[2].read_bytes() == bytes(PIECE)


@pytest.mark.parametrize('problem', ['cbt error', 'piece missing', 'piece short', 'folder gone',
                                     'other piece size', 'disk grown', 'gap in reply'])
async def test_any_doubt_copies_the_whole_disk(cbt, problem, monkeypatch):
    env = cbt  # noqa: F811
    first = await env.run()
    patch(env, 0, b'z')
    if problem == 'cbt error':
        env.vm.cbt_error = True
    elif problem == 'piece missing':
        env.pieces(first)[3].unlink()
    elif problem == 'piece short':
        os.truncate(env.pieces(first)[3], 10)
    elif problem == 'folder gone':
        shutil.rmtree(env.folder(first))
    elif problem == 'other piece size':
        monkeypatch.setattr(transfer, 'PIECE_SIZE', PIECE // 2)
    elif problem == 'disk grown':
        env.store.files[VM.F] += b'q' * PIECE
    else:
        real = env.vm.QueryChangedDiskAreas

        def gap(*a):
            info = real(*a)
            info.startOffset += 1
            return info
        env.vm.QueryChangedDiskAreas = gap
    job = await env.run(JobType.incremental)
    assert job.status == JobStatus.success, job.error_message
    assert env.data(job) == env.store.files[VM.F] and env.store.ranges == []


async def test_failed_linking_falls_back_to_copying(cbt, monkeypatch):
    env = cbt  # noqa: F811
    await env.run()

    def half(self, source, target, names):
        for n in names[:3]:
            os.link(f'{source}/{n}', f'{target}/{n}')
        raise OSError('too many links')
    monkeypatch.setattr(transfer.LocalDestination, '_link', half)
    monkeypatch.setattr(transfer.SSHDestination, '_link', half)
    job = await env.run(JobType.incremental)
    assert job.status == JobStatus.success and env.data(job) == env.store.files[VM.F]


async def test_server_that_ignores_ranges(cbt):
    env = cbt  # noqa: F811
    await env.run()
    env.store.support_range = False
    patch(env, 6 * PIECE, b'new')
    job = await env.run(JobType.incremental)
    assert job.status == JobStatus.success and env.data(job) == env.store.files[VM.F]


async def test_cut_off_partial_download_fails_and_keeps_the_old_backup(cbt):
    env = cbt  # noqa: F811
    first = await env.run()
    before = env.data(first)
    patch(env, 3 * PIECE, b'new')
    env.store.truncate.add(VM.F)
    job = await env.run(JobType.incremental)
    assert job.status == JobStatus.failed and 'Incomplete download' in job.error_message
    assert not env.folder(job).exists() and env.data(first) == before


@pytest.mark.parametrize('damage', ['first', 'middle', 'last', 'short'])
async def test_damaged_pieces_are_noticed_before_a_restore(cbt, damage):
    env = cbt  # noqa: F811
    good = await env.run()
    pieces = env.pieces(good)
    if damage == 'short':
        os.truncate(pieces[4], 10)
    else:
        pieces[{'first': 0, 'middle': 4, 'last': -1}[damage]].unlink()
    before = env.store.files[VM.F]
    job = await restore(env, good)
    assert job.status == JobStatus.failed and 'backup' in job.error_message
    assert env.vm.runtime.powerState == 'poweredOn' and env.store.files[VM.F] == before


async def test_backup_after_restore_copies_everything(cbt):
    env = cbt  # noqa: F811
    first = await env.run()
    patch(env, 0, b'later')
    await env.run(JobType.incremental)
    assert (await restore(env, first)).status == JobStatus.success
    job = await env.run(JobType.incremental)    # CBT didn't see the restore
    assert env.data(job) == env.store.files[VM.F] == env.data(first)


async def test_first_backup_after_the_upgrade(cbt):
    env = cbt  # noqa: F811
    first = await env.run()
    whole = env.data(first)                     # as stored by the previous version
    shutil.rmtree(env.folder(first) / 'web-flat.vmdk.pieces')
    env.disk(first).write_bytes(whole)
    patch(env, 0, b'later')
    job = await env.run(JobType.incremental)
    assert job.status == JobStatus.success and env.data(job) == env.store.files[VM.F]
    assert (await restore(env, first)).status == JobStatus.success
    assert env.store.files[VM.F] == whole
