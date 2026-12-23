"""Daily copies of the application's own database."""
import gzip
from datetime import datetime, timedelta

import pytest
from sqlalchemy import select

from app.config import settings
from app.models.settings import BackupTarget, GeneralSetting, Notification, TargetType
from app.services import app_backup, transfer
from app.services.storage import encrypt_value, storage_service
from tests.test_backup_integrity import env  # noqa: F401
from tests.test_security import c  # noqa: F401

DATA = gzip.compress(b'CREATE TABLE x;' * 1000)


@pytest.fixture
def saver(env, monkeypatch):  # noqa: F811
    monkeypatch.setattr(app_backup, 'AsyncSessionLocal', env.sessions)
    monkeypatch.setattr(app_backup, 'dump_database', lambda last_id: DATA)
    return app_backup.AppBackup()


def files(env):  # noqa: F811
    folder = env.root / app_backup.FOLDER
    return sorted(p.name for p in folder.iterdir()) if folder.exists() else []


async def target(env, **changes):  # noqa: F811
    async with env.sessions() as db:
        t = await db.get(BackupTarget, 1)
        for k, v in changes.items():
            setattr(t, k, v)
        await db.commit()
        return t


async def keep(env, n):  # noqa: F811
    async with env.sessions() as db:
        db.add(GeneralSetting(key='app_backup_keep', value=n))
        await db.commit()


async def test_saved_once_a_day(env, saver):  # noqa: F811
    await saver.run_once()
    name, = files(env)
    path = env.root / app_backup.FOLDER / name
    assert path.read_bytes() == DATA and path.stat().st_mode & 0o777 == 0o600
    await saver.run_once()
    assert files(env) == [name]
    path.rename(path.with_name('vcenter-backup_20200101T000000Z.sql.gz'))
    await target(env, app_backup_at=datetime.utcnow() - timedelta(hours=25))
    await saver.run_once()
    assert len(files(env)) == 2


async def test_only_its_own_oldest_copies_are_removed(env, saver):  # noqa: F811
    folder = env.root / app_backup.FOLDER
    folder.mkdir()
    for d in range(1, 6):
        (folder / f'vcenter-backup_2020010{d}T000000Z.sql.gz').write_bytes(b'x')
    (folder / 'vcenter-backup_20200109T000000Z.sql.gz.part').write_bytes(b'cut off')
    (folder / 'mine.sql.gz').write_bytes(b'x')
    await keep(env, '3')
    assert await saver.save(1) is None
    got = files(env)
    assert got[0] == 'mine.sql.gz' and got[1:3] == [
        'vcenter-backup_20200104T000000Z.sql.gz', 'vcenter-backup_20200105T000000Z.sql.gz'] and len(got) == 4


async def test_bad_copy_is_reported_and_old_ones_stay(env, saver, monkeypatch):  # noqa: F811
    await keep(env, '1')
    assert await saver.save(1) is None
    first = files(env)
    (env.root / app_backup.FOLDER / first[0]).rename(
        env.root / app_backup.FOLDER / 'vcenter-backup_20200101T000000Z.sql.gz')
    good = transfer._hash_reader
    monkeypatch.setattr(app_backup, '_hash_reader', lambda r: 'other')
    old = (await target(env, app_backup_at=datetime(2020, 1, 1))).app_backup_at
    await saver.run_once()
    t = await target(env)
    assert 'differs' in t.app_backup_error and t.app_backup_at == old
    assert 'vcenter-backup_20200101T000000Z.sql.gz' in files(env)
    async with env.sessions() as db:
        n, = (await db.execute(select(Notification))).scalars()
    assert n.key == 'app-backup:1' and 'not saved' in n.title

    monkeypatch.setattr(app_backup, '_hash_reader', good)
    await saver.run_once()                                 # waits an hour before the next try
    assert (await target(env)).app_backup_error
    saver._retry_at.clear()
    await saver.run_once()
    assert not (await target(env)).app_backup_error
    assert len(files(env)) == 1 and not files(env)[0].endswith('.part')
    async with env.sessions() as db:
        assert 'saved again' in (await db.execute(select(Notification.title).order_by(Notification.id.desc()))).scalars().first()


async def test_when_nothing_is_saved(env, saver):  # noqa: F811
    await target(env, is_active=False)
    await saver.run_once()
    await target(env, is_active=True)
    await keep(env, '0')
    await saver.run_once()
    assert 'turned off' in await saver.save(1)
    assert files(env) == []


async def test_save_now_is_for_admins(c, tmp_path, monkeypatch):  # noqa: F811
    monkeypatch.setattr(app_backup, 'AsyncSessionLocal', c.sessions)
    monkeypatch.setattr(app_backup, 'dump_database', lambda last_id: DATA)
    async with c.sessions() as db:
        db.add(BackupTarget(id=1, name='l', type=TargetType.local, path=str(tmp_path), is_active=True))
        await db.commit()
    url = '/api/admin/backup-targets/1/app-backup'
    assert (await c.http.post(url, headers=await c.headers('viewer'))).status_code == 403
    r = await c.http.post(url, headers=await c.headers('boss'))
    assert r.status_code == 200 and r.json()['app_backup_at']
    assert len(list((tmp_path / app_backup.FOLDER).iterdir())) == 1


async def test_password_can_be_entered_again_after_losing_the_secret_key(c, monkeypatch):  # noqa: F811
    async with c.sessions() as db:
        db.add(BackupTarget(id=1, name='n', type=TargetType.ssh, host='127.0.0.1', username='u', path='/b',
                            password=encrypt_value('p'), host_key='ssh-ed25519 AAAA', is_active=True))
        await db.commit()
    monkeypatch.setattr(settings, 'SECRET_KEY', 'another-secret-key-0123456789abcdef0123')
    boss = await c.headers('boss')
    assert (await c.http.get('/api/admin/backup-targets', headers=boss)).status_code == 200
    async with c.sessions() as db:
        t, = await storage_service.check_and_update_all_targets(db)
    assert not t.is_active and 'Enter the password again' in t.validation_error
    r = await c.http.put('/api/admin/backup-targets/1', json={'password': 'new'}, headers=boss)
    assert r.status_code == 200
    async with c.sessions() as db:
        ok, error = await storage_service.validate_target(await db.get(BackupTarget, 1))
    assert 'Enter the password' not in error
