"""The daily summary email."""
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import select

from app.models.backup import BackupGroup, BackupJob, JobStatus, JobType, VMBackupAssignment
from app.models.settings import AlertConfig, AlertType, GeneralSetting, Notification
from app.models.vcenter import VCenterServer
from app.services import alerts, summary
from tests.test_security import c  # noqa: F401

# 14:00 UTC is 08:00 in Chicago in winter
EIGHT = datetime(2026, 1, 10, 14, 0, tzinfo=timezone.utc)


@pytest.fixture
async def app(c, monkeypatch):  # noqa: F811
    monkeypatch.setattr(summary, 'AsyncSessionLocal', c.sessions)
    monkeypatch.setattr(alerts, 'AsyncSessionLocal', c.sessions)
    c.mails, c.error = [], None

    async def send(db, to, title, body):
        if not c.error:
            c.mails.append((to, title, body))
        return c.error
    monkeypatch.setattr(summary, 'send_email', send)
    async with c.sessions() as db:
        db.add_all([
            VCenterServer(id=1, name='vc', host='h', username='u', password='x'), BackupGroup(id=1, name='a'),
            GeneralSetting(key='timezone', value='America/Chicago'),
            GeneralSetting(key='daily_summary', value='true'),
            GeneralSetting(key='daily_summary_time', value='08:00'),
            GeneralSetting(key='smtp_host', value='mail'),
            AlertConfig(type=AlertType.backup_failed, enabled=True, email_recipients='a@x.org, b@x.org', threshold_percent=80),
            AlertConfig(type=AlertType.storage_warning, enabled=True, email_recipients='b@x.org', threshold_percent=80),
            AlertConfig(type=AlertType.backup_complete, enabled=False, email_recipients='off@x.org', threshold_percent=80)])
        await db.commit()
    return c


async def set_(app, key, value):
    async with app.sessions() as db:
        (await db.execute(select(GeneralSetting).where(GeneralSetting.key == key))).scalar_one().value = value
        await db.commit()


async def backup(app, name, hours=2.0, now=None, **kw):
    now = (now or datetime.now(timezone.utc)).replace(tzinfo=None)
    async with app.sessions() as db:
        if not (await db.execute(select(VMBackupAssignment).where(VMBackupAssignment.vm_id == name))).scalars().first():
            db.add(VMBackupAssignment(vm_id=name, vm_name=name, vcenter_id=1, group_id=1))
        end = now - timedelta(hours=hours)
        db.add(BackupJob(**{**dict(
            vm_id=name, vm_name=name, vcenter_id=1, group_id=1, type=JobType.incremental, status=JobStatus.success,
            verified=True, size_bytes=5_200_000_000, start_time=end - timedelta(minutes=12), end_time=end), **kw}))
        await db.commit()


async def text(app):
    async with app.sessions() as db:
        return await summary.build(db, datetime.now(timezone.utc))


@pytest.mark.parametrize('value, ok', [
    ('08:00', True), ('8:05', True), (' 23:59 ', True), ('', False), (None, False), ('24:00', False), ('8', False), ('8:60', False)])
def test_time(value, ok):
    assert bool(summary.parse_time(value) is not None) == ok


async def test_sent_once_a_day_at_that_time(app):
    s = summary.DailySummary()
    await s.run_once(EIGHT + timedelta(hours=3))  # set up at 11:00: not today any more
    assert app.mails == []
    day = timedelta(days=1)
    for at in (EIGHT + day - timedelta(minutes=1), EIGHT + day, EIGHT + day + timedelta(minutes=1),
               EIGHT + day + timedelta(hours=15), EIGHT + 2 * day - timedelta(minutes=1)):
        await s.run_once(at)
    assert len(app.mails) == 1 and app.mails[0][0] == 'a@x.org, b@x.org'
    # Another start of the application remembers it; one that was down sends late
    await summary.DailySummary().run_once(EIGHT + day + timedelta(hours=2))
    assert len(app.mails) == 1
    await summary.DailySummary().run_once(EIGHT + 2 * day + timedelta(hours=5))
    assert len(app.mails) == 2


async def test_set_up_before_that_time_sends_the_same_day(app):
    s = summary.DailySummary()
    await s.run_once(EIGHT - timedelta(hours=1))
    await s.run_once(EIGHT)
    assert len(app.mails) == 1


@pytest.mark.parametrize('key, value', [('daily_summary', 'false'), ('smtp_host', '')])
async def test_off(app, key, value):
    await set_(app, key, value)
    s = summary.DailySummary()
    for d in range(3):
        await s.run_once(EIGHT + timedelta(days=d))
    assert app.mails == []


async def test_turned_off_and_on_again(app):
    s = summary.DailySummary()
    await s.run_once(EIGHT - timedelta(hours=1))
    await set_(app, 'daily_summary', 'false')
    await s.run_once(EIGHT)
    await set_(app, 'daily_summary', 'true')
    await s.run_once(EIGHT + timedelta(hours=2))  # turning it on doesn't send one right away
    await s.run_once(EIGHT + timedelta(hours=3))
    assert app.mails == []
    await s.run_once(EIGHT + timedelta(days=1))
    assert len(app.mails) == 1


async def test_failure_is_reported_and_tried_again(app):
    s = summary.DailySummary()
    await s.run_once(EIGHT - timedelta(hours=1))
    app.error = 'no answer'
    await s.run_once(EIGHT)
    async with app.sessions() as db:
        assert (await db.execute(select(Notification.title))).scalars().all() == ['Daily summary not sent']
    app.error = None
    await s.run_once(EIGHT + timedelta(minutes=10))
    assert app.mails == []
    await s.run_once(EIGHT + timedelta(minutes=31))
    assert len(app.mails) == 1
    async with app.sessions() as db:
        assert (await db.execute(select(Notification.key))).scalars().all() == [None]


async def test_all_good(app):
    await backup(app, 'web')
    await backup(app, 'db', type=JobType.full)
    await backup(app, 'db', hours=30)
    title, body = await text(app)
    assert title == 'Backups OK: all 2 VMs'
    assert '2 backups finished, 10.4 GB copied' in body and 'full, 5.2 GB in 12 min' in body
    assert 'No recent backup' not in body and 'Open problems' not in body


async def test_problems_come_first(app):
    await backup(app, 'web')
    await backup(app, 'db', hours=80)
    await backup(app, 'db', hours=1, status=JobStatus.failed, error_message='disk full\nmore')
    await backup(app, 'new', status=JobStatus.failed, error_message='boom')
    await alerts.notify(AlertType.storage_warning, 'Storage almost full: nas', 'x', key='storage:1')
    title, body = await text(app)
    assert title == 'Backups: 2 VMs without a recent backup'
    assert body.startswith('1 of 3 VMs have a recent backup.')
    assert body.index('No recent backup') < body.index('Open problems') < body.index('Last 24 hours')
    assert 'new: last good backup never' in body and '    disk full\n' in body
    assert 'Storage almost full: nas' in body and '2 backups failed: db, new' in body


async def test_failed_then_successful_is_mentioned(app):
    await backup(app, 'web', hours=3, status=JobStatus.failed, error_message='x')
    await backup(app, 'web', hours=1)
    title, body = await text(app)
    assert title == 'Backups: all VMs backed up, with problems' and '1 backup failed: web' in body


async def test_empty(app):
    assert (await text(app))[0] == 'Backups: no VMs are set up'


async def test_setting(app):
    h, url = await app.headers('boss'), '/api/admin/settings'
    assert (await app.http.put(f'{url}/daily_summary_time', json={'value': '25:00'}, headers=h)).status_code == 400
    assert (await app.http.put(f'{url}/daily_summary_time', json={'value': ''}, headers=h)).status_code == 400
    for good in ('7:30', '19:05'):
        assert (await app.http.put(f'{url}/daily_summary_time', json={'value': good}, headers=h)).status_code == 200
    await summary.DailySummary().run_once(EIGHT)
    keys = [s['key'] for s in (await app.http.get(url, headers=h)).json()]
    assert 'daily_summary_time' in keys and not any(k.startswith('_') for k in keys)


async def test_last_restore_test_is_included(app):
    async with app.sessions() as db:
        assert 'restore test' not in (await summary.build(db, EIGHT))[1].lower()
        for id, ok, days in ((1, True, 9), (2, False, 2), (3, None, 1)):
            db.add(VMBackupAssignment(
                id=id, vm_id=f'u{id}', vm_name=f'vm{id}', vcenter_id=1, group_id=1, restore_test_ok=ok,
                restore_tested_at=EIGHT.replace(tzinfo=None) - timedelta(days=days), restore_test_text=f'text{id}'))
        await db.commit()
        text = (await summary.build(db, EIGHT))[1]
    assert 'vm2: FAILED' in text and 'text2' in text
    assert 'vm1: passed' not in text and 'text3' not in text
