import asyncio

from app import main
from tests.test_backup_integrity import env  # noqa: F401


async def test_long_job_does_not_block_the_queue(env, monkeypatch):
    ids = [await env.add_job() for _ in range(4)]
    release = {i: asyncio.Event() for i in ids}
    started = []

    async def fake_run(job_id):
        started.append(job_id)
        await release[job_id].wait()
    monkeypatch.setattr(main, 'AsyncSessionLocal', env.sessions)
    monkeypatch.setattr(main, '_run_job', fake_run)
    running = {}

    async def cycle():
        await main.start_pending_jobs(running)
        await asyncio.sleep(0.01)

    await cycle()
    await cycle()
    assert started == ids[:2]           # limit of 2 respected, nothing started twice
    release[ids[1]].set()               # the first job is still running
    await asyncio.sleep(0.01)
    async with env.sessions() as db:
        (await db.get(main.BackupJob, ids[1])).status = main.JobStatus.success
        await db.commit()
    await cycle()
    assert started == ids[:3]
    for e in release.values():
        e.set()
    await asyncio.gather(*running.values())
