"""Stopping jobs: quickly, cleanly, and without coming back."""
import asyncio
import threading

import pytest

from app import main
from app.models.backup import BackupJob, JobStatus, JobType
from app.services import transfer
from app.services.backup import CANCELLED_MESSAGE
from tests.fakes import MB, VM
from tests.test_backup_integrity import env  # noqa: F401
from tests.test_restore_retention import restore


async def stop(env, job_id):  # noqa: F811
    async with env.sessions() as db:
        await env.service.stop_job(db, job_id)


async def stop_during(env, monkeypatch, run, at=MB // 2):  # noqa: F811
    """Stop the job once `at` bytes have passed. Returns the bytes copied after that."""
    loop, reached, release = asyncio.get_running_loop(), asyncio.Event(), threading.Event()
    monkeypatch.setattr(transfer, 'CHUNK_SIZE', 64 * 1024)
    trackers = []
    from app.services import backup
    real = backup.ProgressTracker.check

    def check(self):
        if self.bytes_done >= at and not trackers:
            trackers.append((self, self.bytes_done))
            loop.call_soon_threadsafe(reached.set)
            release.wait(10)
        real(self)
    monkeypatch.setattr(backup.ProgressTracker, 'check', check)
    task = asyncio.create_task(run)
    await asyncio.wait_for(reached.wait(), 15)
    async with env.sessions() as db:
        job_id = next(iter(env.service._active_jobs))
        await env.service.stop_job(db, job_id)
    job = await env.job(job_id)
    assert job.status == JobStatus.running and job.stop_requested       # still cleaning up
    release.set()
    await task
    tracker, before = trackers[0]
    return await env.job(job_id), tracker.bytes_done - before


@pytest.mark.parametrize('cbt', [False, True])
async def test_running_backup_stops_at_once_and_cleans_up(env, monkeypatch, cbt):  # noqa: F811
    if cbt:
        await env.use_cbt()
    good = await env.run()
    before = env.data(good)
    job, extra = await stop_during(env, monkeypatch, env.run())
    assert extra == 0
    assert (job.status, job.error_message) == (JobStatus.failed, CANCELLED_MESSAGE)
    assert env.vm.snaps == [] and not env.folder(job).exists() and env.data(good) == before
    assert not env.service._active_jobs and not env.service._stopping and not env.service._busy_vms
    async with env.sessions() as db:                                     # and can be retried
        await env.service.retry_job(db, job.id)
    monkeypatch.undo()


async def test_stopped_restore_says_the_vm_is_unusable(env, monkeypatch):  # noqa: F811
    good = await env.run()
    job, extra = await stop_during(env, monkeypatch, restore(env, good, restore_power_on=True))
    assert job.status == JobStatus.failed and extra == 0
    assert CANCELLED_MESSAGE in job.error_message and 'partly restored' in job.error_message
    assert env.vm.runtime.powerState == 'poweredOff'


async def test_restore_stopped_during_its_checks_leaves_the_vm_alone(env, monkeypatch):  # noqa: F811
    good = await env.run()
    env.vm.write_disk(b'B' * MB)
    real = transfer.plan_restore

    def plan(*a):
        env.service._stopping |= env.service._active_jobs
        return real(*a)
    monkeypatch.setattr(transfer, 'plan_restore', plan)
    job = await restore(env, good)
    assert job.status == JobStatus.failed and 'not changed' in job.error_message
    assert env.vm.runtime.powerState == 'poweredOn' and env.store.files[VM.F][:1] == b'B'


async def test_pending_job_never_starts(env):  # noqa: F811
    job_id = await env.add_job()
    await stop(env, job_id)
    job = await env.execute(job_id)
    assert (job.status, job.error_message) == (JobStatus.failed, CANCELLED_MESSAGE)
    assert env.store.gets == []


async def test_finished_job_cannot_be_stopped(env):  # noqa: F811
    job = await env.run()
    with pytest.raises(ValueError):
        await stop(env, job.id)
    assert (await env.job(job.id)).status == JobStatus.success


async def test_restart_does_not_revive_a_stopped_job(env, monkeypatch):  # noqa: F811
    monkeypatch.setattr(main, 'AsyncSessionLocal', env.sessions)
    ids = [await env.add_job(), await env.add_job(), await env.add_job(JobType.restore)]
    async with env.sessions() as db:
        for i in ids:
            (await db.get(BackupJob, i)).status = JobStatus.running
        (await db.get(BackupJob, ids[1])).stop_requested = True
        (await db.get(BackupJob, ids[2])).stop_requested = True
        await db.commit()
    await main.reset_stuck_jobs()
    jobs = [await env.job(i) for i in ids]
    assert [j.status for j in jobs] == [JobStatus.pending, JobStatus.failed, JobStatus.failed]
    assert 'partly restored' in jobs[2].error_message
