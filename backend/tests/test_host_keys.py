"""The password and backups only go to the server a target was set up with."""
import paramiko
import pytest

from app.models.settings import BackupTarget, TargetType
from app.services import storage
from app.services.storage import _ssh_connect, fetch_host_key, host_key_fingerprint, storage_service
from tests.fakes import SSHServer
from tests.test_security import c  # noqa: F401

RSA = paramiko.RSAKey.generate(2048)
OTHER_RSA = paramiko.RSAKey.generate(2048)
ECDSA = paramiko.ECDSAKey.generate()


@pytest.fixture
def nas(monkeypatch):
    """Start (or replace) the server that answers at the target's address."""
    running = []

    def start(key):
        server = SSHServer(key)
        running.append(server)
        monkeypatch.setattr(storage, 'SSH_PORT', server.port)
        return server
    yield start
    for s in running:
        s.close()


@pytest.mark.parametrize('key', [RSA, ECDSA], ids=['rsa', 'ecdsa'])
def test_same_server_is_accepted(nas, key):
    server = nas(key)
    pinned = fetch_host_key('127.0.0.1')
    assert server.passwords == []                                  # learning doesn't sign in
    assert host_key_fingerprint(pinned) == key.fingerprint
    _ssh_connect('127.0.0.1', 'u', 'secret', pinned).close()
    assert server.passwords == ['secret']


@pytest.mark.parametrize('impostor', [OTHER_RSA, ECDSA], ids=['same type', 'other type'])
def test_other_server_never_gets_the_password(nas, impostor):
    nas(RSA)
    pinned = fetch_host_key('127.0.0.1')
    server = nas(impostor)
    with pytest.raises(OSError, match='identity has changed'):
        _ssh_connect('127.0.0.1', 'u', 'secret', pinned)
    assert server.passwords == []


def test_unknown_server_is_refused(nas):
    server = nas(RSA)
    with pytest.raises(OSError, match="isn't known yet"):
        _ssh_connect('127.0.0.1', 'u', 'secret', None)
    assert server.passwords == []


async def test_from_learning_to_approving(c, nas, tmp_path):  # noqa: F811
    boss, viewer = await c.headers('boss'), await c.headers('viewer')
    url = '/api/admin/backup-targets'
    nas(RSA)
    body = {'name': 'n', 'type': 'ssh', 'host': '127.0.0.1', 'username': 'u', 'password': 'p',
            'path': str(tmp_path / 'b')}
    t = (await c.http.post(url, json=body, headers=boss)).json()
    assert t['is_active'] and t['host_key_fingerprint'] == RSA.fingerprint and not t['identity_changed']
    one = f"{url}/{t['id']}"

    server = nas(OTHER_RSA)
    async with c.sessions() as db:                                 # what the poller does
        t, = await storage_service.check_and_update_all_targets(db)
    assert not t.is_active and t.identity_changed and t.host_key_fingerprint == RSA.fingerprint
    assert (await c.http.post(f'{one}/validate', headers=boss)).json()['identity_changed']
    r = await c.http.post(f'{url}/browse', headers=boss, json={k: body[k] for k in ('type', 'host', 'username', 'password')} | {'path': '/'})
    assert r.status_code == 400
    assert server.passwords == []
    # Editing something else doesn't slip the new identity in
    t = (await c.http.put(one, json={**body, 'name': 'n2'}, headers=boss)).json()
    assert t['identity_changed'] and server.passwords == []

    assert (await c.http.get(f'{one}/host-key', headers=viewer)).status_code == 403
    now = (await c.http.get(f'{one}/host-key', headers=boss)).json()
    assert now == {'type': 'ssh-rsa', 'fingerprint': OTHER_RSA.fingerprint}
    ok = {'fingerprint': now['fingerprint']}
    assert (await c.http.post(f'{one}/host-key', json=ok, headers=viewer)).status_code == 403
    r = await c.http.post(f'{one}/host-key', json={'fingerprint': RSA.fingerprint}, headers=boss)
    assert r.status_code == 409 and server.passwords == []         # not what was reviewed
    t = (await c.http.post(f'{one}/host-key', json=ok, headers=boss)).json()
    assert t['is_active'] and not t['identity_changed'] and t['host_key_fingerprint'] == OTHER_RSA.fingerprint
    # Another host is another server
    nas(ECDSA)
    t = (await c.http.put(one, json={**body, 'host': 'localhost'}, headers=boss)).json()
    assert t['is_active'] and t['host_key_fingerprint'] == ECDSA.fingerprint


async def test_existing_targets_learn_once(c, nas):  # noqa: F811
    nas(RSA)
    async with c.sessions() as db:
        db.add(BackupTarget(id=1, name='n', type=TargetType.ssh, host='127.0.0.1', path='/b', is_active=True))
        db.add(BackupTarget(id=2, name='l', type=TargetType.local, path='/b', is_active=True))
        await db.commit()
        await storage_service.learn_host_keys(db)
        nas(OTHER_RSA)
        await storage_service.learn_host_keys(db)
    async with c.sessions() as db:
        assert host_key_fingerprint((await db.get(BackupTarget, 1)).host_key) == RSA.fingerprint
        assert (await db.get(BackupTarget, 2)).host_key is None
