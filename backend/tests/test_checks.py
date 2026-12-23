"""Finding damage in stored backups."""
import asyncio
import subprocess
from datetime import timedelta

import pytest
from sqlalchemy import select

from app.models.backup import BackupJob, JobStatus, JobType
from app.models.settings import BackupTarget, GeneralSetting, Notification
from app.services import checks, transfer
from tests.fakes import VM
from tests.test_backup_integrity import env  # noqa: F401
from tests.test_changed_blocks import cbt as big, patch  # noqa: F401


@pytest.fixture
def checker(env, monkeypatch):  # noqa: F811
    monkeypatch.setattr(checks, 'AsyncSessionLocal', env.sessions)
    monkeypatch.setattr(checks, 'backup_service', env.service)
    return checks.BackupChecker()


def corrupt(path, at=100):
    data = bytearray(path.read_bytes())
    data[at] ^= 1
    path.write_bytes(data)      # same inode, so every backup that links it is hit


async def notes(env):  # noqa: F811
    async with env.sessions() as db:
        return (await db.execute(select(Notification))).scalars().all()


async def later(env, days):  # noqa: F811
    """Make the last checks this much older."""
    async with env.sessions() as db:
        for j in (await db.execute(select(BackupJob).where(BackupJob.checked_at.is_not(None)))).scalars():
            j.checked_at -= timedelta(days=days)
        await db.commit()


async def chain(env):  # noqa: F811
    """A full backup and two incrementals that share all pieces but the first."""
    first = await env.run()
    patch(env, 0, b'B')
    second = await env.run(JobType.incremental)
    patch(env, 0, b'C')
    return first, second, await env.run(JobType.incremental)


async def test_checksums_work_with_the_standard_tool(env, big):  # noqa: F811
    for job in await chain(env):
        done = subprocess.run(['sha256sum', '--strict', '-c', 'SHA256SUMS'], cwd=env.folder(job), capture_output=True, text=True)
        stored = [p for p in env.folder(job).rglob('*') if p.is_file() and p.name != 'SHA256SUMS']
        assert done.returncode == 0 and done.stdout.count(': OK') == len(stored)


async def test_good_backups_pass_and_shared_data_is_read_once(env, checker, big, monkeypatch):  # noqa: F811
    jobs = await chain(env)
    read = []
    for cls in (transfer.LocalDestination, transfer.SSHDestination):
        def spy(self, paths, real=cls.hash_files):
            read.extend(paths)
            return real(self, paths)
        monkeypatch.setattr(cls, 'hash_files', spy)
    assert await checker.run_once()
    for j in jobs:
        j = await env.job(j.id)
        assert j.checked_at and j.damage is None
    count = len(env.pieces(jobs[0]))
    assert count > 2 and sum('.pieces/' in p for p in read) == count + 2
    assert await notes(env) == [] and not env.service.checking
    assert not await checker.run_once()                  # not due
    await env.run(JobType.incremental)
    assert not await checker.run_once()                  # nor because of a new backup
    await later(env, 8)
    assert await checker.run_once()


async def test_damage_to_shared_data_hits_every_backup_that_has_it(env, checker, big):  # noqa: F811
    first, second, third = await chain(env)
    corrupt(env.pieces(second)[0])       # only in the second
    corrupt(env.pieces(third)[-1])       # in all three
    await checker.run_once()
    damage = [(await env.job(j.id)).damage for j in (first, second, third)]
    assert [d.split(' ')[1] for d in damage] == ['1', '2', '1'], damage
    assert all('web-flat.vmdk' in d and 'different' in d for d in damage)
    note, = await notes(env)
    assert note.title == 'Damaged backup: web' and '3 of 3' in note.body


@pytest.mark.parametrize('how, says', [
    ('piece', 'missing'), ('sums', 'checksums'), ('garbage', 'checksums'), ('folder', 'folder is missing'),
    ('short', 'different'), ('small file', 'web.vmx: 1 part different')])
async def test_kinds_of_damage(env, checker, big, how, says):  # noqa: F811
    job = await env.run()
    folder = env.folder(job)
    if how == 'piece':
        env.pieces(job)[1].unlink()
    elif how == 'sums':
        (folder / 'SHA256SUMS').unlink()
    elif how == 'garbage':
        (folder / 'SHA256SUMS').write_text('oops')
    elif how == 'folder':
        folder.rename(folder.with_name('gone'))
    elif how == 'short':
        env.pieces(job)[0].write_bytes(b'A')
    else:
        corrupt(folder / 'web.vmx', 0)
    await checker.run_once()
    assert says in (await env.job(job.id)).damage


async def test_next_backup_does_not_build_on_damage_and_it_clears_up(env, checker, big):  # noqa: F811
    _, _, third = await chain(env)
    piece = env.pieces(third)[-1]
    corrupt(piece)
    await checker.run_once()
    fresh = await env.run(JobType.incremental)
    assert not any(p.samefile(q) for p, q in zip(env.pieces(fresh), env.pieces(third)))
    assert env.data(fresh) == env.store.files[VM.F]
    corrupt(piece)                                        # flips the same bit back
    await later(env, 8)
    await checker.run_once()
    assert (await env.job(third.id)).damage is None
    assert all(n.key is None for n in await notes(env))   # the problem is over


async def test_unreachable_storage_is_not_damage(env, checker, monkeypatch):  # noqa: F811
    job = await env.run()

    def lost(*a, **kw):
        raise ConnectionError('gone')
    for cls in (transfer.LocalDestination, transfer.SSHDestination):
        monkeypatch.setattr(cls, 'hash_files', lost)
    assert await checker.run_once()
    row = await env.job(job.id)
    assert row.damage is None and row.checked_at is None and await notes(env) == []
    assert not env.service.checking and not await checker.run_once()      # waits before trying again
    async with env.sessions() as db:
        (await db.execute(select(BackupTarget))).scalar_one().is_active = False
        assert await checker.request(db, 1, 'uuid-1')
        await db.commit()
    assert not await checker.run_once()


async def test_backups_come_first_and_checked_ones_are_kept(env, checker, monkeypatch):  # noqa: F811
    job = await env.run()
    env.service._active_jobs.add(99)
    assert not await checker.run_once()
    env.service._active_jobs.clear()
    seen = []
    for cls in (transfer.LocalDestination, transfer.SSHDestination):
        def spy(self, paths, real=cls.hash_files):
            env.service._active_jobs.add(99)
            seen.append(set(env.service.checking))
            return real(self, paths)
        monkeypatch.setattr(cls, 'hash_files', spy)
    monkeypatch.setattr(checks, 'BATCH_FILES', 1)
    task = asyncio.create_task(checker.run_once())
    await asyncio.sleep(1.5)
    assert len(seen) == 1 and seen[0] == {job.id} and checker.status()['running']['vm_id'] == 'uuid-1'
    async with env.sessions() as db:
        assert job.id in await env.service.backups_in_use(db)

    async def finish():
        while not task.done():
            env.service._active_jobs.clear()
            await asyncio.sleep(0.05)
    await asyncio.wait_for(finish(), 20)
    assert (await env.job(job.id)).damage is None and checker.status()['running'] is None


async def test_settings_and_requests(env, checker):  # noqa: F811
    async with env.sessions() as db:
        assert not await checker.request(db, 1, 'uuid-1')      # nothing to check
        db.add(GeneralSetting(key='backup_check_days', value='0'))
        await db.commit()
    job = await env.run()
    assert not await checker.run_once()                        # turned off
    async with env.sessions() as db:
        assert await checker.request(db, 1, 'uuid-1') and await checker.request(db, 1, 'uuid-1')
    assert len(checker.status()['waiting']) == 1
    assert await checker.run_once() and (await env.job(job.id)).checked_at
    async with env.sessions() as db:                           # a backup without checksums is left alone
        (await db.get(BackupJob, job.id)).has_checksums = False
        await db.commit()
        assert not await checker.request(db, 1, 'uuid-1')


async def test_pieces_reused_from_a_backup_without_checksums(env, checker, big):  # noqa: F811
    first = await env.run()
    (env.folder(first) / 'SHA256SUMS').unlink()
    async with env.sessions() as db:
        (await db.get(BackupJob, first.id)).has_checksums = False
        await db.commit()
    patch(env, 0, b'B')
    second = await env.run(JobType.incremental)
    sums = (env.folder(second) / 'SHA256SUMS').read_text()
    assert second.status == JobStatus.success and sums.count('.pieces/') == 1
    await checker.run_once()
    assert (await env.job(second.id)).damage is None


async def test_retention_keeps_the_newest_good_backup(env, checker, big):  # noqa: F811
    from app.models.backup import BackupGroup
    async with env.sessions() as db:
        (await db.execute(select(BackupGroup))).scalar_one().max_backups = 1
        await db.commit()
    good, bad = await env.run(), await env.run()
    async with env.sessions() as db:
        (await db.get(BackupJob, bad.id)).damage = 'x'
        await db.commit()
        await env.service.enforce_retention(db, 1, 'uuid-1')
    assert env.folder(good).exists() and env.folder(bad).exists()


@pytest.mark.parametrize('env', ['ssh'], indirect=True)
async def test_server_without_the_tools(env, checker, big, monkeypatch):  # noqa: F811
    job = await env.run()
    real = transfer.SSHDestination._run
    monkeypatch.setattr(transfer.SSHDestination, '_run', lambda self, c: (127, b''))
    corrupt(env.pieces(job)[0])
    await checker.run_once()
    monkeypatch.setattr(transfer.SSHDestination, '_run', real)
    assert (await env.job(job.id)).damage.startswith('web-flat.vmdk: 1 part different')
