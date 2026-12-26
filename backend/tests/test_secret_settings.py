"""Passwords among the general settings: encrypted in the database, never shown."""
from sqlalchemy import select

from app import main
from app.models.settings import GeneralSetting
from app.services import alerts
from app.services.storage import decrypt_value
from tests.test_security import c  # noqa: F401

URL = '/api/admin/settings'


async def stored(app):
    async with app.sessions() as db:
        return (await db.execute(select(GeneralSetting.value).where(
            GeneralSetting.key == 'smtp_password'))).scalar_one()


async def test_password_is_encrypted_and_hidden(c):  # noqa: F811
    boss = await c.headers('boss')
    r = await c.http.put(f'{URL}/smtp_password', json={'value': 'pa ss'}, headers=boss)
    assert r.status_code == 200 and r.json()['value'] == '********'
    assert 'pa ss' not in await stored(c) and decrypt_value(await stored(c)) == 'pa ss'
    listing = await c.http.get(URL, headers=boss)
    assert 'pa ss' not in listing.text and await stored(c) not in listing.text
    async with c.sessions() as db:
        assert (await alerts._get_smtp_settings(db))['smtp_password'] == 'pa ss'
    r = await c.http.put(f'{URL}/smtp_password', json={'value': ''}, headers=boss)
    assert r.json()['value'] == '' and await stored(c) == ''
    r = await c.http.put(f'{URL}/smtp_password', json={'value': 'x' * 900}, headers=boss)
    assert r.status_code == 400 and await stored(c) == ''
    r = await c.http.put(f'{URL}/smtp_host', json={'value': 'mail'}, headers=boss)
    assert r.json()['value'] == 'mail'


async def test_password_of_an_older_version_is_encrypted_once(c, monkeypatch):  # noqa: F811
    monkeypatch.setattr(main, 'AsyncSessionLocal', c.sessions)
    async with c.sessions() as db:
        db.add_all([GeneralSetting(key='smtp_password', value='old'), GeneralSetting(key='smtp_host', value='mail')])
        await db.commit()
    await main.encrypt_old_settings()
    first = await stored(c)
    await main.encrypt_old_settings()
    assert decrypt_value(first) == 'old' and await stored(c) == first
