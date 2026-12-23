"""Bell notifications, email/webhook delivery, and what triggers them."""
import json
import threading
from datetime import datetime, timedelta
from http.server import BaseHTTPRequestHandler, HTTPServer
from types import SimpleNamespace as NS

import pytest
from sqlalchemy import select

from app import main
from app.models.backup import JobStatus
from app.models.settings import AlertConfig, AlertType, Notification
from app.services import alerts, backup, vcenter
from tests.fakes import VM
from tests.test_backup_integrity import env  # noqa: F401
from tests.test_security import c  # noqa: F401

GB = 1024 ** 3


@pytest.fixture
async def bell(c, monkeypatch):  # noqa: F811
    """The app with a temporary database, and a list of what was sent out."""
    monkeypatch.setattr(alerts, 'AsyncSessionLocal', c.sessions)
    c.sent = []

    async def deliver(db, alert, title, body):
        c.sent.append(title)
        return []
    monkeypatch.setattr(alerts, 'deliver', deliver)
    async with c.sessions() as db:
        db.add_all([AlertConfig(type=t, enabled=True, threshold_percent=80.0) for t in AlertType])
        await db.commit()
    return c


async def entries(sessions):
    async with sessions() as db:
        return (await db.execute(select(Notification).order_by(Notification.id))).scalars().all()


async def test_unread_count_is_per_user(bell):
    boss, viewer = await bell.headers('boss'), await bell.headers('viewer')
    get = lambda h: bell.http.get('/api/notifications', headers=h)
    assert (await get(boss)).json() == {'unread': 0, 'items': []}
    await alerts.notify(AlertType.backup_failed, 'one', 'x')
    await alerts.notify(AlertType.backup_failed, 'two', 'x')
    listed = (await get(boss)).json()
    assert listed['unread'] == 2 and [i['title'] for i in listed['items']] == ['two', 'one']
    # An id from the future must not hide later notifications
    await bell.http.post('/api/notifications/read', headers=boss, json={'up_to_id': 999})
    assert (await get(boss)).json()['unread'] == 0
    assert (await get(viewer)).json()['unread'] == 2
    await alerts.notify(AlertType.backup_failed, 'three', 'x')
    assert (await get(boss)).json()['unread'] == 1


async def test_repeating_problem_is_one_entry_and_sent_once_a_day(bell):
    for _ in range(3):
        await alerts.notify(AlertType.backup_failed, 'failed', 'x', key='k')
    rows = await entries(bell.sessions)
    assert len(rows) == 1 and rows[0].count == 3 and bell.sent == ['failed']
    async with bell.sessions() as db:
        (await db.get(Notification, rows[0].id)).last_sent_at = datetime.utcnow() - timedelta(hours=25)
        await db.commit()
    await alerts.notify(AlertType.backup_failed, 'failed', 'x', key='k')
    assert bell.sent == ['failed'] * 2
    await alerts.resolve('k')
    await alerts.notify(AlertType.backup_failed, 'failed', 'x', key='k')
    assert [r.count for r in await entries(bell.sessions)] == [4, 1] and len(bell.sent) == 3


async def test_disabled_alert_is_not_sent_but_still_in_the_bell(bell):
    async with bell.sessions() as db:
        for a in (await db.execute(select(AlertConfig))).scalars():
            a.enabled = False
        await db.commit()
    await alerts.notify(AlertType.backup_failed, 'failed', 'x')
    assert bell.sent == [] and len(await entries(bell.sessions)) == 1


async def test_outages_are_reported_once_and_when_they_end(bell):
    tracker = main.ConditionTracker()

    async def poll(status='connected', used=50, error=None):
        async with bell.sessions() as db:
            await main.check_conditions(
                tracker, db, [NS(id=1, name='vc', host='h', status=status)],
                [NS(id=1, name='nas', validation_error=error, utilization_percent=used,
                    total_bytes=100, used_bytes=used)])
    await poll()
    await poll('disconnected')
    await poll()
    assert bell.sent == []                      # a single blip isn't reported
    for _ in range(4):
        await poll('disconnected')
    assert bell.sent == ['vCenter unreachable: vc']
    await poll()
    assert bell.sent.pop() == 'vCenter reachable again: vc'
    bell.sent.clear()
    for used in (85, 85, 85, 78, 85, 78):       # hovering around the limit
        await poll(used=used)
    assert bell.sent == ['Storage almost full: nas']
    # Still full after a restart: not sent again. Then freed.
    tracker = main.ConditionTracker()
    await poll(used=85)
    await poll(used=85)
    assert len(bell.sent) == 1
    await poll(used=60)
    assert bell.sent[-1] == 'Storage has space again: nas' and len(bell.sent) == 2
    await poll(error='gone')
    await poll(error='gone')
    assert bell.sent[-1] == 'Backup target unavailable: nas'


async def test_threshold_setting_is_used(bell):
    async with bell.sessions() as db:
        (await db.execute(select(AlertConfig).where(
            AlertConfig.type == AlertType.storage_warning))).scalar_one().threshold_percent = 95
        await db.commit()
    tracker = main.ConditionTracker()
    for used in (90, 90, 96, 96):
        assert bell.sent == []
        async with bell.sessions() as db:
            await main.check_conditions(tracker, db, [], [NS(
                id=1, name='nas', validation_error=None, utilization_percent=used,
                total_bytes=100, used_bytes=used)])
    assert bell.sent == ['Storage almost full: nas']


async def test_test_button_reports_what_happened(c):  # noqa: F811
    got = []

    class Hook(BaseHTTPRequestHandler):
        def do_POST(self):
            got.append(json.loads(self.rfile.read(int(self.headers['Content-Length']))))
            self.send_response(500 if self.path == '/bad' else 200)
            self.end_headers()

        def log_message(self, *a): pass
    server = HTTPServer(('127.0.0.1', 0), Hook)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    url = f'http://127.0.0.1:{server.server_port}'
    async with c.sessions() as db:
        db.add(AlertConfig(id=1, type=AlertType.backup_failed, enabled=True))
        await db.commit()
    boss = await c.headers('boss')

    async def attempt(webhook, email=None):
        async with c.sessions() as db:
            a = await db.get(AlertConfig, 1)
            a.webhook_url, a.email_recipients = webhook, email
            await db.commit()
        return await c.http.post('/api/admin/alerts/1/test', headers=boss)
    try:
        assert (await attempt(None)).status_code == 400
        assert (await attempt(url)).status_code == 204 and 'Test alert' in json.dumps(got[0])
        assert '500' in (await attempt(url + '/bad')).json()['detail']
        assert 'http' in (await attempt('file:///etc/passwd')).json()['detail']
        assert 'SMTP' in (await attempt(None, 'a@example.com')).json()['detail']
        viewer = await c.headers('viewer')
        assert (await c.http.post('/api/admin/alerts/1/test', headers=viewer)).status_code == 403
    finally:
        server.shutdown()
        server.server_close()


def test_size_warning():
    warn = backup._size_warning
    assert warn(100 * GB, 50 * GB, 55 * GB) is None
    assert 'data was found' in warn(100 * GB, 0, None)
    assert 'less than half' in warn(100 * GB, 20 * GB, 50 * GB)
    assert warn(0, 0, None) is None             # every disk reused
    assert warn(1024, 0, None) is None          # tiny disks


async def test_failed_backup_shows_once_and_clears_after_success(env):  # noqa: F811
    env.store.truncate.add(VM.F)
    for _ in range(2):
        assert (await env.run()).status == JobStatus.failed
    [row] = await entries(env.sessions)
    assert row.title == 'Backup failed: web' and row.count == 2 and row.key
    env.store.truncate.clear()
    assert (await env.run()).status == JobStatus.success
    [row] = await entries(env.sessions)
    assert row.key is None


async def test_small_backup_is_flagged_but_kept(env, monkeypatch):  # noqa: F811
    monkeypatch.setattr(backup, '_size_warning', lambda *a: 'too small')
    job = await env.run()
    assert job.status == JobStatus.success and 'too small' in job.error_message
    [row] = await entries(env.sessions)
    assert row.level == 'warning' and row.title == 'Backup needs checking: web'


async def test_broken_alerts_do_not_break_a_backup(env, monkeypatch):  # noqa: F811
    def broken():
        raise RuntimeError('no database')
    monkeypatch.setattr(alerts, 'AsyncSessionLocal', broken)
    assert (await env.run()).status == JobStatus.success


async def test_dead_connection_is_noticed(monkeypatch):
    service = vcenter.VCenterService()
    server = NS(id=1)

    def dead():
        raise ConnectionError
    service._connections[1] = NS(CurrentTime=dead)

    async def connect(server): return None
    monkeypatch.setattr(service, 'connect', connect)
    assert await service._live_connection(server) is None and 1 not in service._connections
    alive = service._connections[1] = NS(CurrentTime=lambda: None)
    assert await service._live_connection(server) is alive
