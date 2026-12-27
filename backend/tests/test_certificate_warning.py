"""Warnings before a certificate expires."""
import datetime as dt

import pytest

from app.models.vcenter import VCenterServer
from app.services import certificates
from tests.test_alerts import bell, entries  # noqa: F401
from tests.test_certificates import NOW, issue, serve  # noqa: F401
from tests.test_security import c  # noqa: F401


@pytest.fixture
async def app(bell, monkeypatch):  # noqa: F811
    monkeypatch.setattr(certificates, 'AsyncSessionLocal', bell.sessions)
    monkeypatch.setattr(certificates.settings, 'OWN_HTTPS_ADDRESS', '')
    return bell


async def add_vcenter(app, port, **kw):
    async with app.sessions() as db:
        v = VCenterServer(name='vc', host='127.0.0.1', port=port, username='u', password='p', **kw)
        db.add(v)
        await db.commit()
        return v.id


async def move_to(app, server_id, port):
    async with app.sessions() as db:
        (await db.get(VCenterServer, server_id)).port = port
        await db.commit()


# These certificates started 60 days ago
@pytest.mark.parametrize('days, early, stage', [
    (100, 30, None), (31, 30, None), (29.9, 30, 'early'), (7.1, 30, 'early'), (6.9, 30, 'late'),
    (0.1, 30, 'late'), (-0.1, 30, 'expired'), (29, 28, None), (27, 28, 'early')])
def test_stages(days, early, stage):
    assert certificates.stage_of(issue('x', days=days)[0], NOW, early) == stage


def test_short_lived_certificate_is_not_always_about_to_expire():
    cert = issue('x', days=-54)[0]  # lives 6 days
    at = lambda d: certificates.stage_of(cert, cert.not_valid_before_utc + dt.timedelta(days=d))
    assert [at(d) for d in (0.1, 3.9, 4.1, 5.1, 6.1)] == [None, None, 'early', 'late', 'expired']


async def test_each_stage_is_sent_once_then_renewal(app, serve):  # noqa: F811
    vc = await add_vcenter(app, serve(days=25), ssl_verify=False)
    for _ in range(3):
        await certificates.check_certificates()
    assert app.sent == ['Certificate expires in 25 days: vCenter vc']
    for days in (5, -1, 300):
        await move_to(app, vc, serve(days=days))
        for _ in range(2):
            await certificates.check_certificates()
    assert app.sent[1:] == ['Certificate expires in 5 days: vCenter vc',
                            'Certificate has expired: vCenter vc',
                            'Certificate renewed: vCenter vc']
    rows = await entries(app.sessions)
    assert [r.level for r in rows] == ['warning', 'error', 'error', 'info']
    assert not any(r.key for r in rows)
    # The next certificate is reported again
    await move_to(app, vc, serve(days=25))
    await certificates.check_certificates()
    assert len(app.sent) == 5


async def test_text_says_what_will_fail(app, serve):  # noqa: F811
    await add_vcenter(app, serve(days=1), ssl_verify=True)
    await certificates.check_certificates()
    row = (await entries(app.sessions))[0]
    end = NOW + dt.timedelta(days=1)
    assert row.title == 'Certificate expires in 1 day: vCenter vc'
    assert f'{end:%B} {end.day}, {end.year}' in row.body and 'backups fail' in row.body


async def test_nothing_to_report(app, serve):  # noqa: F811
    await add_vcenter(app, serve(days=300))
    await add_vcenter(app, 1)  # no answer
    await add_vcenter(app, serve(days=5), is_active=False)
    await certificates.check_certificates()
    assert app.sent == [] and await entries(app.sessions) == []


async def test_own_certificate(app, serve, monkeypatch):  # noqa: F811
    monkeypatch.setattr(certificates.settings, 'OWN_HTTPS_ADDRESS', f'127.0.0.1:{serve(days=20)}')
    await certificates.check_certificates()
    assert app.sent == ['Certificate expires in 20 days: this application']
