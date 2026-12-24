"""End-to-end job runs against a fake vCenter, on local and SSH destinations."""
import asyncio
import json
import os
import threading
from types import SimpleNamespace as NS

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.database import Base
from app.models.backup import BackupGroup, BackupJob, JobStatus, JobType
from app.models.settings import BackupTarget, TargetType
from app.models.vcenter import VCenterServer
from app.services import alerts, backup, transfer, vcenter
from tests.fakes import MB, VM, Datastore, SSHServer


class Env:
    def __init__(self, tmp_path, sessions, store, vm):
        self.root, self.sessions, self.store, self.vm = tmp_path / 'backups', sessions, store, vm
        self.service = backup.BackupService()

    async def add_job(self, type=JobType.full):
        async with self.sessions() as db:
            job = BackupJob(group_id=1, vm_name='web', vm_id='uuid-1', vcenter_id=1, type=type)
            db.add(job)
            await db.commit()
            return job.id

    async def execute(self, job_id):
        async with self.sessions() as db:
            await self.service.execute_job(db, job_id)
        return await self.job(job_id)

    async def run(self, type=JobType.full):
        return await self.execute(await self.add_job(type))

    async def job(self, job_id):
        async with self.sessions() as db:
            return (await db.execute(select(BackupJob).where(BackupJob.id == job_id))).scalar_one()

    async def use_cbt(self):
        async with self.sessions() as db:
            (await db.execute(select(BackupGroup))).scalar_one().use_cbt = True
            await db.commit()

    def folder(self, job): return self.root / 'web' / f'job_{job.id}'
    def disk(self, job): return self.folder(job) / 'web-flat.vmdk'
    def pieces(self, job): return sorted((self.folder(job) / 'web-flat.vmdk.pieces').iterdir())

    def data(self, job) -> bytes:
        """The backed up disk, whichever way it is stored."""
        if self.disk(job).exists():
            return self.disk(job).read_bytes()
        return b''.join(p.read_bytes() for p in self.pieces(job))


@pytest.fixture(params=['local', 'ssh'])
async def env(request, tmp_path, monkeypatch):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path}/t.db")
    async with engine.begin() as c:
        await c.run_sync(Base.metadata.create_all)
    sessions = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    store = Datastore()
    vm = VM(store)
    e = Env(tmp_path, sessions, store, vm)
    e.root.mkdir()
    async with sessions() as db:
        db.add_all([
            VCenterServer(id=1, name='vc', host='vc', username='u', password='x'),
            BackupTarget(id=1, name='t', type=TargetType(request.param), path=str(e.root), is_active=True),
            BackupGroup(id=1, name='g', target_id=1),
        ])
        await db.commit()

    si = NS(_stub=NS(host='vc:443', cookie='c'), RetrieveContent=lambda: None, CurrentTime=lambda: None)

    async def connect(server): return si
    monkeypatch.setattr(vcenter.vcenter_service, 'connect', connect)
    monkeypatch.setattr(backup, 'AsyncSessionLocal', sessions)
    monkeypatch.setattr(alerts, 'AsyncSessionLocal', sessions)
    monkeypatch.setattr(backup, '_find_vm_by_id', lambda si, vm_id: vm)
    monkeypatch.setattr(backup, '_find_datacenter_name', lambda content, vm: 'dc')
    real_source = transfer.DatastoreSource
    monkeypatch.setattr(transfer, 'DatastoreSource', lambda url, *a: real_source(store.url, *a))
    ssh = None
    if request.param == 'ssh':
        ssh = SSHServer()
        monkeypatch.setattr(transfer, '_ssh_connect', ssh.connect)
        monkeypatch.setattr(backup, '_ssh_connect', ssh.connect)
    yield e
    store.close()
    if ssh:
        ssh.close()
    await engine.dispose()


async def test_backup_is_complete_and_snapshot_removed(env):
    job = await env.run()
    assert job.status == JobStatus.success, job.error_message
    assert env.data(job) == env.store.files[VM.F]      # incl. trailing zeros
    assert sorted(os.listdir(env.folder(job))) == ['SHA256SUMS', 'web-flat.vmdk', 'web.vmdk', 'web.vmx']
    assert job.size_bytes >= MB
    assert env.vm.snaps == []


@pytest.mark.parametrize('type', [JobType.full, JobType.incremental])
async def test_changed_disk_of_same_size_is_copied(env, type):
    first = await env.run()
    env.vm.write_disk(b'B' * MB)
    second = await env.run(type)
    assert second.status == JobStatus.success
    assert env.data(second)[:MB] == b'B' * MB
    assert env.data(first)[:MB] == b'A' * MB


async def test_cbt_links_only_unchanged_disks_and_only_for_incrementals(env):
    await env.use_cbt()
    first = await env.run()
    same = await env.run(JobType.incremental)
    assert os.path.samefile(env.pieces(first)[0], env.pieces(same)[0])
    env.vm.write_disk(b'B' * MB)
    changed = await env.run(JobType.incremental)
    assert env.data(changed)[:MB] == b'B' * MB
    full = await env.run(JobType.full)
    assert not os.path.samefile(env.pieces(changed)[0], env.pieces(full)[0])


async def test_cbt_change_in_later_part_of_disk_is_seen(env):
    await env.use_cbt()
    env.vm.cbt_reply_length = MB
    await env.run()
    env.vm.write_disk(b'A' * MB + b'B' * MB)
    job = await env.run(JobType.incremental)
    assert env.data(job)[MB:] == b'B' * MB


async def test_backups_made_by_the_old_code_are_never_linked(env):
    await env.use_cbt()
    first = await env.run()
    async with env.sessions() as db:
        row = (await db.execute(select(BackupJob).where(BackupJob.id == first.id))).scalar_one()
        row.cbt_change_ids = json.dumps({'web.vmdk': [2000, 'id/1'], 'web-flat.vmdk': [2000, 'id/1']})
        await db.commit()
    second = await env.run(JobType.incremental)
    assert second.status == JobStatus.success
    assert not os.path.samefile(env.pieces(first)[0], env.pieces(second)[0])


async def test_cut_off_download_fails_and_cleans_up(env):
    env.store.truncate.add(VM.F)
    job = await env.run()
    assert job.status == JobStatus.failed and 'Incomplete download' in job.error_message
    assert env.vm.snaps == [] and not env.folder(job).exists()


async def test_missing_disk_fails(env):
    del env.store.files[VM.F]
    job = await env.run()
    assert job.status == JobStatus.failed and '404' in job.error_message
    assert env.vm.snaps == []


async def test_rerun_does_not_touch_older_backup_through_hardlink(env):
    await env.use_cbt()
    first = await env.run()
    job_id = await env.add_job(JobType.incremental)
    folder = env.root / 'web' / f'job_{job_id}'
    (folder / 'web-flat.vmdk.pieces').mkdir(parents=True)
    # left by an interrupted run
    os.link(env.pieces(first)[0], folder / 'web-flat.vmdk.pieces' / '0000000')
    env.vm.write_disk(b'B' * MB)
    job = await env.execute(job_id)
    assert job.status == JobStatus.success
    assert env.data(first)[:MB] == b'A' * MB
    assert env.data(job)[:MB] == b'B' * MB


async def test_leftover_snapshot_is_removed(env):
    env.vm.CreateSnapshot_Task('vcbackup-999')
    job = await env.run()
    assert job.status == JobStatus.success and env.vm.snaps == []


async def test_user_snapshot_is_kept_and_backup_refused(env):
    env.vm.CreateSnapshot_Task('vcbackup-before-upgrade')
    job = await env.run()
    assert job.status == JobStatus.failed and 'running on a snapshot' in job.error_message
    assert [s.name for s in env.vm.snaps] == ['vcbackup-before-upgrade']


async def test_snapshot_removal_retries_then_warns(env):
    env.vm.fail_removals = 1
    job = await env.run()
    assert job.status == JobStatus.success and env.vm.snaps == [] and job.error_message is None
    env.vm.fail_removals = 2
    job = await env.run()
    assert job.status == JobStatus.success and 'could not be removed' in job.error_message
    assert env.disk(job).exists()


async def test_stopped_job_stays_stopped(env):
    job_id = await env.add_job()
    started, release = asyncio.Event(), threading.Event()
    loop = asyncio.get_running_loop()

    def on_get(name):
        if name == VM.F:
            loop.call_soon_threadsafe(started.set)
            release.wait(10)
    env.store.on_get = on_get
    run = asyncio.create_task(env.execute(job_id))
    await asyncio.wait_for(started.wait(), 10)
    async with env.sessions() as db:
        row = (await db.execute(select(BackupJob).where(BackupJob.id == job_id))).scalar_one()
        row.status, row.error_message = JobStatus.failed, 'Cancelled by user'
        await db.commit()
    release.set()
    job = await run
    assert (job.status, job.error_message) == (JobStatus.failed, 'Cancelled by user')
    assert env.vm.snaps == [] and not env.folder(job).exists()


async def test_only_failed_jobs_can_be_retried(env):
    job = await env.run()
    async with env.sessions() as db:
        with pytest.raises(ValueError):
            await env.service.retry_job(db, job.id)


def test_same_file_name_on_two_datastores_is_refused():
    f = lambda key, name, type: NS(key=key, name=name, type=type, size=1)
    layout = NS(
        file=[f(1, '[a] v/v.vmdk', 'diskDescriptor'), f(2, '[a] v/v-flat.vmdk', 'diskExtent'),
              f(3, '[b] v/v.vmdk', 'diskDescriptor'), f(4, '[b] v/v-flat.vmdk', 'diskExtent')],
        disk=[NS(key=1, chain=[NS(fileKey=[1, 2])]), NS(key=2, chain=[NS(fileKey=[3, 4])])])
    disks = [transfer.DiskInfo(1, '[a] v/v.vmdk', 1, None), transfer.DiskInfo(2, '[b] v/v.vmdk', 1, None)]
    with pytest.raises(Exception, match='overwrite each other'):
        transfer.plan_backup(NS(layoutEx=layout), disks)


@pytest.mark.parametrize('chunks', [[b'x' * 10], [b'x' * 10, None], [None, b'x' * 10], [None]])
def test_smb_writer_preserves_every_byte(chunks):
    class Conn:
        data = bytearray()
        def storeFile(self, share, path, f): self.data = bytearray(f.read())
        def storeFileFromOffset(self, share, path, f, offset):
            b = f.read()
            self.data.extend(bytes(max(0, offset + len(b) - len(self.data))))
            self.data[offset:offset + len(b)] = b
    conn = Conn()
    w = transfer._SMBWriter(conn, 's', 'p')
    for i, c in enumerate(chunks):
        if c:
            w.write_at(i * 10, c)
    w.finish(len(chunks) * 10)
    assert bytes(conn.data) == b''.join(c or bytes(10) for c in chunks)


async def test_writable_vss_snapshot_is_replaced(env):
    env.vm.vss = True
    job = await env.run()
    assert job.status == JobStatus.success, job.error_message
    assert env.vm.quiesced == [True, False] and env.vm.snaps == []
    assert (env.folder(job) / 'web.vmx').read_bytes() == b'config'
    again = await env.run(JobType.incremental)
    assert again.status == JobStatus.success and env.vm.quiesced == [True, False] * 2


async def test_writable_snapshot_that_cannot_be_removed_fails_the_backup(env):
    env.vm.vss, env.vm.fail_removals = True, 1
    job = await env.run()
    assert job.status == JobStatus.failed and env.vm.quiesced == [True]
    assert env.vm.snaps == []


async def test_normal_snapshot_stays_quiesced(env):
    assert (await env.run()).status == JobStatus.success
    assert env.vm.quiesced == [True]
