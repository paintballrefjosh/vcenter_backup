"""Backup hours, backing up a whole group, and adding new VMs by themselves."""
import asyncio
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace as NS
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import select

from app import main
from app.models.backup import BackupGroup, BackupJob, JobStatus, JobType, VMBackupAssignment
from app.models.vcenter import VCenterServer
from app.schemas.vcenter import VMInfo
from app.services import schedule
from app.services.schedule import closed_hours, is_due, may_start
from tests.test_security import c  # noqa: F401

TZ = ZoneInfo('America/Chicago')
DAY = timedelta(days=1)


def at(day, hour, minute=0, month=6):
    return datetime(2026, month, day, hour, minute, tzinfo=TZ).astimezone(timezone.utc)


def group(start=22, end=6):
    return BackupGroup(window_start=start, window_end=end)


def ran(start, hours=0.5):
    # Naive UTC, as MariaDB returns it
    return NS(start_time=start.replace(tzinfo=None), end_time=(start + timedelta(hours=hours)).replace(tzinfo=None))


@pytest.mark.parametrize('start, end, open_at, closed_at', [
    (22, 6, (22, 23, 0, 5), (6, 12, 21)),
    (1, 5, (1, 4), (0, 5, 23)),
    (0, 12, (0, 11), (12, 23)),
    (None, None, (0, 12), ()),
    (3, 3, (0, 3, 12), ()),
])
def test_hours(start, end, open_at, closed_at):
    g = group(start, end)
    assert all(may_start(g, at(10, h), TZ) for h in open_at)
    assert not any(may_start(g, at(10, h), TZ) for h in closed_at)
    assert not may_start(group(), at(10, 21, 59), TZ) and may_start(group(), at(10, 5, 59), TZ)
    assert closed_hours(group()) == 16 and closed_hours(group(None, None)) == 0


def test_hours_follow_daylight_saving():
    # 22:00 Central is 03:00 UTC in summer and 04:00 UTC in winter
    utc = timezone.utc
    assert may_start(group(), datetime(2026, 7, 1, 3, 30, tzinfo=utc), TZ)
    assert not may_start(group(), datetime(2026, 12, 1, 3, 30, tzinfo=utc), TZ)


def test_due_without_hours():
    g, last = group(None, None), ran(at(10, 9), 0)
    assert is_due(g, None, DAY, at(10, 9), TZ)
    assert not is_due(g, last, DAY, at(11, 8, 59), TZ) and is_due(g, last, DAY, at(11, 9), TZ)


@pytest.mark.parametrize('every, first, hours, expected', [
    (DAY, at(10, 22), 0.5, 7),
    (DAY, at(10, 22), 7.9, 7),              # long backups don't drift out of the hours
    (DAY, at(11, 5, 50), 0.5, 7),           # nor does a late start skip a night
    (2 * DAY, at(10, 22), 0.5, 3),
    (timedelta(hours=6), at(10, 22), 0.5, 14),
])
def test_simulated_week(every, first, hours, expected):
    """Runs the schedule minute by minute for 7 days after the first backup."""
    g, last, starts = group(), ran(first, hours), []
    now = first + timedelta(hours=hours)
    for _ in range(0, 7 * 24 * 60, 5):
        now += timedelta(minutes=5)
        busy = _aware(last.end_time) > now
        if not busy and is_due(g, last, every, now, TZ):
            starts.append(now)
            last = ran(now, hours)
    assert all(may_start(g, s, TZ) for s in starts)
    assert abs(len(starts) - expected) <= (1 if every < DAY else 0), [s.astimezone(TZ) for s in starts]


def _aware(d):
    return d.replace(tzinfo=timezone.utc)


# ── In the application ────────────────────────────────────────────────────────

@pytest.fixture
async def app(c, monkeypatch):  # noqa: F811
    async with c.sessions() as db:
        db.add_all([VCenterServer(id=1, name='vc', host='h', username='u', password='x'),
                    BackupGroup(id=1, name='a'), BackupGroup(id=2, name='b')])
        db.add_all(VMBackupAssignment(id=i, vm_id=v, vm_name=v, vcenter_id=1, group_id=1)
                   for i, v in enumerate('pqrs', 1))
        await db.commit()
    monkeypatch.setattr(main, 'AsyncSessionLocal', c.sessions)
    return c


async def jobs(app):
    async with app.sessions() as db:
        return (await db.execute(select(BackupJob).where(BackupJob.vm_id != 'v').order_by(BackupJob.id))).scalars().all()


async def add_job(app, vm, **kw):
    async with app.sessions() as db:
        job = BackupJob(vm_id=vm, vm_name=vm, vcenter_id=1, group_id=1, **{'type': JobType.full, **kw})
        db.add(job)
        await db.commit()
        return job.id


def outside_hours():
    hour = datetime.now(schedule.ZoneInfo('UTC')).hour
    return {'window_start': (hour + 5) % 24, 'window_end': (hour + 6) % 24}


async def set_group(app, **kw):
    r = await app.http.put('/api/backups/groups/1', json=kw, headers=await app.headers('boss'))
    assert r.status_code == 200, r.text
    return r.json()


async def test_back_up_group(app):
    boss, viewer = await app.headers('boss'), await app.headers('viewer')
    await add_job(app, 'p', status=JobStatus.success, verified=True)
    await add_job(app, 'q', status=JobStatus.running)
    held = await add_job(app, 'r', status=JobStatus.pending, scheduled=True)
    assert (await app.http.post('/api/backups/groups/1/run', headers=viewer)).status_code == 403
    assert (await app.http.post('/api/backups/groups/9/run', headers=boss)).status_code == 404
    r = await app.http.post('/api/backups/groups/1/run', headers=boss)
    assert r.json() == {'queued': 3, 'skipped': 1}
    waiting = {j.vm_id: j for j in await jobs(app) if j.status == JobStatus.pending}
    assert {v: j.type for v, j in waiting.items()} == {
        'p': JobType.incremental, 'r': JobType.full, 's': JobType.full}
    assert waiting['r'].id == held and not any(j.scheduled for j in waiting.values())
    r = await app.http.post('/api/backups/groups/1/run', headers=boss)
    assert r.json() == {'queued': 0, 'skipped': 4}


async def schedule_once(monkeypatch):
    calls = []

    async def sleep(_):
        calls.append(1)
        if len(calls) > 1:
            raise asyncio.CancelledError
    monkeypatch.setattr(main.asyncio, 'sleep', sleep)
    with pytest.raises(asyncio.CancelledError):
        await main.backup_scheduler()
    monkeypatch.undo()


async def test_schedule_respects_hours(app, monkeypatch):
    await set_group(app, **outside_hours())
    await schedule_once(monkeypatch)
    assert await jobs(app) == []
    monkeypatch.setattr(main, 'AsyncSessionLocal', app.sessions)
    await set_group(app, window_start=None, window_end=None)
    await schedule_once(monkeypatch)
    assert [(j.vm_id, j.scheduled) for j in await jobs(app)] == [(v, True) for v in 'pqrs']


async def test_deleted_full_backup_still_counts(app, monkeypatch):
    """Keeping 2 backups with a full one every 7 days used to give a full one every other day."""
    async def no_files(db, job_id):
        pass
    monkeypatch.setattr(main.backup_service, 'delete_job_files', no_files)
    await set_group(app, max_backups=2, full_freq_days=7, incremental_freq_hours=24)
    async with app.sessions() as db:
        for i in (2, 3, 4):
            await db.delete(await db.get(VMBackupAssignment, i))
        await db.commit()
    kinds = []
    for _ in range(16):                                      # a day passes, then the scheduler looks twice
        async with app.sessions() as db:
            for j in (await db.execute(select(BackupJob).where(BackupJob.vm_id == 'p'))).scalars():
                j.start_time -= DAY
                j.end_time -= DAY
            a = await db.get(VMBackupAssignment, 1)
            if a.last_full_end:
                a.last_full_start -= DAY
                a.last_full_end -= DAY
            await db.commit()
        monkeypatch.setattr(main, 'AsyncSessionLocal', app.sessions)
        monkeypatch.setattr(main.backup_service, 'delete_job_files', no_files)
        await schedule_once(monkeypatch)
        new, = [j for j in await jobs(app) if j.status == JobStatus.pending]
        kinds.append(new.type.value[0])
        async with app.sessions() as db:
            j = await db.get(BackupJob, new.id)
            j.status, j.verified = JobStatus.success, True
            j.start_time = j.end_time = datetime.now(timezone.utc).replace(tzinfo=None)
            await db.commit()
        monkeypatch.setattr(main, 'AsyncSessionLocal', app.sessions)
        monkeypatch.setattr(main.backup_service, 'delete_job_files', no_files)
        await schedule_once(monkeypatch)
        kept = await jobs(app)
        assert len(kept) <= 2 and not any(j.status == JobStatus.pending for j in kept)
    assert ''.join(kinds) == 'fiiiiiifiiiiiifi'


async def test_damaged_full_backup_does_not_count(app, monkeypatch):
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    ran_now = {'status': JobStatus.success, 'verified': True, 'start_time': now, 'end_time': now}
    await add_job(app, 'p', damage='piece 3', **ran_now)
    await add_job(app, 'p', type=JobType.incremental, **ran_now)
    async with app.sessions() as db:
        (await db.get(VMBackupAssignment, 1)).last_full_end = now
        await db.commit()
    await schedule_once(monkeypatch)
    assert [j.type for j in await jobs(app) if j.vm_id == 'p' and j.status == JobStatus.pending] == [JobType.full]


async def test_waiting_jobs_start_in_their_hours_and_hold_no_slot(app, monkeypatch):
    started = []

    async def fake_run(job_id):
        started.append(job_id)
    monkeypatch.setattr(main, '_run_job', fake_run)
    held = [await add_job(app, v, status=JobStatus.pending, scheduled=True) for v in 'pqr']
    manual = await add_job(app, 's', status=JobStatus.pending)
    await set_group(app, **outside_hours())

    async def cycle():
        await main.start_pending_jobs({})
        await asyncio.sleep(0.01)
    await cycle()
    assert started == [manual]
    h = await app.headers('viewer')
    rows = (await app.http.get('/api/dashboard/vm-health', headers=h)).json()
    assert [r['latest_job']['waiting_for_hours'] for r in rows] == [True, True, True, False]
    r = await app.http.post('/api/backups/assignments/1/run', headers=h)   # don't wait for this one
    assert r.json()['id'] == held[0] and len(await jobs(app)) == 4
    started.clear()
    await cycle()
    assert started == [held[0], manual]
    await set_group(app, window_start=None, window_end=None)
    started.clear()
    await cycle()
    assert started == held[:2]


async def test_hours_come_in_pairs(app):
    boss = await app.headers('boss')
    for body in ({'window_start': 3}, {'window_start': 24, 'window_end': 3}):
        assert (await app.http.put('/api/backups/groups/1', json=body, headers=boss)).status_code == 422


async def test_only_new_vms_are_added(app, monkeypatch):
    seen = []

    def vm(vm_id, **kw):
        return VMInfo(vm_id=vm_id, name=kw.pop('name', vm_id), power_state='poweredOn', memory_mb=1,
                      cpu_count=1, vcenter_id=1, vcenter_name='vc', **kw)

    async def get_vms(server):
        return list(seen)
    monkeypatch.setattr(main.vcenter_service, 'get_vms', get_vms)

    async def members():
        async with app.sessions() as db:
            return {(a.vm_id, a.group_id) for a in (await db.execute(select(VMBackupAssignment))).scalars()}
    before = await members()
    assert (await set_group(app, auto_add=True))['auto_add']
    seen += [vm('p'), vm('old')]
    await main.add_new_vms()
    await main.add_new_vms()
    assert await members() == before                       # already there: left alone
    seen += [vm('new'), vm('x', name='vCLS-1'), vm('tpl', is_template=True)]
    await main.add_new_vms()
    assert await members() - before == {('new', 1)}
    async with app.sessions() as db:                       # removed by hand: stays removed
        await db.delete((await db.execute(
            select(VMBackupAssignment).where(VMBackupAssignment.vm_id == 'new'))).scalar_one())
        await db.commit()
    kept, seen[:] = list(seen), []                         # vCenter doesn't answer for a while
    await main.add_new_vms()
    seen += kept
    await main.add_new_vms()
    assert await members() == before
    boss = await app.headers('boss')
    await app.http.put('/api/backups/groups/2', json={'auto_add': True}, headers=boss)
    groups = (await app.http.get('/api/backups/groups', headers=boss)).json()
    assert [g['auto_add'] for g in groups] == [False, True]
    seen.append(vm('new2'))
    await main.add_new_vms()
    assert await members() - before == {('new2', 2)}
