"""Tests against the real FastAPI app with a temporary database."""
import re
import asyncio
import json

import httpx
import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app import main
from app.database import Base, get_db
from app.models.backup import BackupJob, JobStatus, JobType
from app.models.user import User
from app.services import auth
from app.websockets import manager


class Client:
    def __init__(self, http, sessions):
        self.http, self.sessions = http, sessions

    async def login(self, name, password='pw', ip='1.1.1.1'):
        return await self.http.post('/api/auth/login', headers={'X-Real-IP': ip},
                                    json={'username': name, 'password': password})

    async def headers(self, name):
        return {'Authorization': f"Bearer {(await self.login(name)).json()['access_token']}"}


@pytest.fixture
async def c(tmp_path, monkeypatch):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path}/t.db")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    sessions = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    hashed = auth.pwd_context.using(bcrypt__rounds=4).hash('pw')
    async with sessions() as db:
        db.add_all([User(id=1, username='boss', hashed_password=hashed, is_admin=True),
                    User(id=2, username='viewer', hashed_password=hashed, is_admin=False),
                    BackupJob(id=1, vm_name='v', vm_id='v', status=JobStatus.failed, type=JobType.restore)])
        await db.commit()

    async def db_override():
        async with sessions() as db:
            yield db
    main.app.dependency_overrides[get_db] = db_override
    monkeypatch.setattr(manager, 'AsyncSessionLocal', sessions)
    monkeypatch.setattr(auth.login_limiter, '_failures', {})
    transport = httpx.ASGITransport(app=main.app)
    async with httpx.AsyncClient(transport=transport, base_url='http://t') as http:
        yield Client(http, sessions)
    main.app.dependency_overrides.clear()
    await engine.dispose()


async def test_every_route_needs_a_login(c):
    public = {('POST', '/api/auth/login'), ('POST', '/api/auth/refresh'), ('GET', '/health'),
              ('GET', '/api/backups/download/{key}')}          # needs a key that works once
    checked = 0
    for route, methods in main.app.openapi()['paths'].items():
        for method in (m.upper() for m in methods):
            if (method, route) in public:
                continue
            res = await c.http.request(method, re.sub(r'{\w+}', '1', route))
            assert res.status_code == 401, (method, route, res.status_code)
            checked += 1
    assert checked > 35


async def test_viewers_can_look_but_not_change(c):
    h = await c.headers('viewer')
    for path in ('/api/backups/jobs', '/api/backups/groups', '/api/dashboard/overview',
                 '/api/dashboard/timezone'):
        assert (await c.http.get(path, headers=h)).status_code == 200
    for method, path in [
        ('POST', '/api/backups/jobs/1/restore'), ('POST', '/api/backups/jobs/1/stop'),
        ('POST', '/api/backups/jobs/1/retry'),       # job 1 is a restore
        ('DELETE', '/api/backups/jobs/1'), ('POST', '/api/backups/jobs/1/compact'),
        ('POST', '/api/backups/groups'), ('PUT', '/api/backups/groups/1'), ('DELETE', '/api/backups/groups/1'),
        ('POST', '/api/backups/assignments'), ('PUT', '/api/backups/assignments/1'),
        ('DELETE', '/api/backups/assignments/1'), ('GET', '/api/users'), ('GET', '/api/admin/settings'),
    ]:
        res = await c.http.request(method, path, headers=h, json={} if method in ('POST', 'PUT') else None)
        assert res.status_code == 403, (method, path, res.status_code)
    assert (await c.http.post('/api/backups/jobs/1/retry', headers=await c.headers('boss'))).status_code == 200


async def test_refresh_token_only_refreshes(c):
    t = (await c.login('boss')).json()
    use = lambda tok: c.http.get('/api/auth/me', headers={'Authorization': f'Bearer {tok}'})
    refresh = lambda tok: c.http.post('/api/auth/refresh', json={'refresh_token': tok})
    assert (await use(t['access_token'])).status_code == 200
    assert (await use(t['refresh_token'])).status_code == 401
    assert (await refresh(t['access_token'])).status_code == 401
    assert (await refresh(t['refresh_token'])).status_code == 200


async def test_password_change_signs_out_other_sessions(c):
    old = (await c.login('viewer')).json()
    boss = await c.headers('boss')
    assert (await c.http.put('/api/users/2/password', headers=boss, json={'password': 'new'})).status_code == 200
    assert (await c.http.get('/api/auth/me', headers={'Authorization': f"Bearer {old['access_token']}"})).status_code == 401
    assert (await c.http.post('/api/auth/refresh', json={'refresh_token': old['refresh_token']})).status_code == 401
    assert (await c.login('viewer', 'new')).status_code == 200


async def test_admin_cannot_lock_themselves_out(c):
    res = await c.http.put('/api/users/1', headers=await c.headers('boss'), json={'is_admin': False})
    assert res.status_code == 400


async def test_repeated_failures_are_blocked(c, monkeypatch):
    for _ in range(5):
        assert (await c.login('boss', 'wrong')).status_code == 401
    blocked = await c.login('boss')                       # even with the right password
    assert blocked.status_code == 429 and int(blocked.headers['Retry-After']) > 0
    assert (await c.login('boss', ip='2.2.2.2')).status_code == 200     # others aren't locked out
    for i in range(20):
        await c.login(f'user{i}', 'wrong', ip='3.3.3.3')
    assert (await c.login('boss', ip='3.3.3.3')).status_code == 429     # password spraying
    monkeypatch.setattr(auth.LoginLimiter, 'WINDOW', 0)
    assert (await c.login('boss')).status_code == 200


class Socket:
    def __init__(self, first=None):
        self.first, self.closed, self.sent = first, None, []

    async def accept(self): pass

    async def receive_text(self):
        if self.first is None:
            await asyncio.sleep(60)
        return self.first

    async def close(self, code): self.closed = code
    async def send_text(self, text): self.sent.append(text)


async def test_live_feeds_need_a_valid_token(c, monkeypatch):
    monkeypatch.setattr(manager, 'AUTH_TIMEOUT', 0.05)
    t = (await c.login('viewer')).json()
    m = manager.ConnectionManager()
    for first in [None, 'junk', '[]', '{"type":"pong"}', '{"type":"auth","token":null}',
                  json.dumps({'type': 'auth', 'token': t['refresh_token']})]:
        ws = Socket(first)
        assert await m.connect(ws, 'x') is None and ws.closed == 4401
        await m.broadcast('data', {})
        assert not ws.sent, first
    ws = Socket(json.dumps({'type': 'auth', 'token': t['access_token']}))
    token = await m.connect(ws, 'x')
    assert token and await m.still_allowed(ws, 'x', token)
    async with c.sessions() as db:
        (await db.get(User, 2)).is_active = False
        await db.commit()
    assert not await m.still_allowed(ws, 'x', token) and ws.closed == 4401


@pytest.mark.parametrize('value, expected', [('0', 30), ('-5', 30), ('5', 5)])
def test_tokens_never_expire_at_once(monkeypatch, value, expected):
    from app.config import Settings
    monkeypatch.setenv('ACCESS_TOKEN_EXPIRE_MINUTES', value)
    monkeypatch.setenv('REFRESH_TOKEN_EXPIRE_DAYS', value)
    s = Settings()
    assert s.ACCESS_TOKEN_EXPIRE_MINUTES == s.REFRESH_TOKEN_EXPIRE_DAYS == expected
