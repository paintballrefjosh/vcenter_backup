"""Restore safety and retention, using the same fake vCenter as the backup tests."""
import asyncio
import shutil
import threading
from datetime import datetime, timedelta
from types import SimpleNamespace as NS

import pytest
from fastapi import HTTPException
from sqlalchemy import select

from app.models.backup import BackupGroup, BackupJob, JobStatus, JobType
from app.routers import backups as api
from app.schemas.backup import RestoreRequest
from app.services import backup, transfer
from tests.fakes import MB, VM
from tests.test_backup_integrity import env  # noqa: F401


async def restore(env, source, **kw):
    async with env.sessions() as db:
        job = BackupJob(group_id=1, vm_name='web', vm_id='uuid-1', vcenter_id=1,
                        type=JobType.restore, source_job_id=source.id, **kw)
        db.add(job)
        await db.commit()
    async with env.sessions() as db:
        await env.service.execute_restore(db, job.id)
    return await env.job(job.id)


async def assert_refused(env, job, text):
    """The restore failed before anything happened to the VM."""
    assert job.status == JobStatus.failed and text in job.error_message, job.error_message
    assert env.vm.runtime.powerState == 'poweredOn'
    assert env.store.files[VM.F][:MB] == b'B' * MB


async def test_restore_replaces_disk_contents_only(env):
    good = await env.run()
    env.vm.write_disk(b'B' * MB)
    env.store.files['[ds1] web/web.vmx'] = b'current settings'
    puts = []
    env.store.on_put = puts.append
    job = await restore(env, good)
    assert job.status == JobStatus.success, job.error_message
    assert env.store.files[VM.F] == b'A' * MB + bytes(MB)
    assert puts == [VM.F] and job.size_bytes == job.total_size_bytes == 2 * MB
    assert env.vm.runtime.powerState == 'poweredOff'


async def test_backup_after_restore_does_not_trust_old_change_ids(env):
    await env.use_cbt()
    good = await env.run()
    env.vm.write_disk(b'B' * MB)
    bad = await env.run()
    assert (await restore(env, good)).status == JobStatus.success
    after = await env.run(JobType.incremental)      # CBT itself reports "unchanged"
    assert env.data(bad)[:1] == b'B'
    assert env.data(after)[:1] == b'A'


async def test_missing_backup_leaves_vm_alone(env):
    good = await env.run()
    env.vm.write_disk(b'B' * MB)
    env.disk(good).unlink()
    await assert_refused(env, await restore(env, good), 'no disk data')
    shutil.rmtree(env.folder(good))
    await assert_refused(env, await restore(env, good), 'not found')


async def test_damaged_backup_leaves_vm_alone(env):
    good = await env.run()
    env.vm.write_disk(b'B' * MB)
    with open(env.disk(good), 'r+b') as f:
        f.truncate(MB)
    await assert_refused(env, await restore(env, good), 'its backup is')


async def test_user_snapshots_are_not_destroyed(env):
    good = await env.run()
    env.vm.write_disk(b'B' * MB)
    env.vm.CreateSnapshot_Task('before-upgrade')
    await assert_refused(env, await restore(env, good), 'has snapshots')
    assert [s.name for s in env.vm.snaps] == ['before-upgrade']


async def test_restore_into_another_vm(env, monkeypatch):
    good = await env.run()
    env.vm.write_disk(b'B' * MB)
    other = VM(env.store)
    other.D, other.F, other._moId = '[ds1] new/new.vmdk', '[ds1] new/new-flat.vmdk', 'vm-2'
    env.store.files.update({other.D: b'other descriptor', other.F: bytes(2 * MB)})
    env.store.files[VM.F] = b'B' * MB + bytes(MB)
    monkeypatch.setattr(backup, '_find_vm_by_unique_name', lambda si, name: other)
    job = await restore(env, good, restore_vm_name='new')
    assert job.status == JobStatus.success, job.error_message
    assert env.store.files[other.F] == b'A' * MB + bytes(MB)
    assert env.store.files[other.D] == b'other descriptor'
    assert env.store.files[VM.F][:1] == b'B' and env.vm.runtime.powerState == 'poweredOn'


async def test_power_on_after_restore(env):
    good = await env.run()
    job = await restore(env, good, restore_power_on=True)
    assert job.status == JobStatus.success and job.error_message is None
    assert env.vm.runtime.powerState == 'poweredOn'

    env.vm.fail_power_on = True
    job = await restore(env, good, restore_power_on=True)
    assert job.status == JobStatus.success and 'could not be powered on' in job.error_message
    assert env.vm.runtime.powerState == 'poweredOff'


async def test_failed_restore_is_never_powered_on(env):
    good = await env.run()
    env.store.fail_put.add(VM.F)
    job = await restore(env, good, restore_power_on=True)
    assert job.status == JobStatus.failed and env.vm.runtime.powerState == 'poweredOff'


async def test_failed_upload_says_so_and_can_be_retried(env):
    good = await env.run()
    env.vm.write_disk(b'B' * MB)
    env.store.fail_put.add(VM.F)
    job = await restore(env, good)
    assert job.status == JobStatus.failed and 'only partly restored' in job.error_message
    env.store.fail_put.clear()
    async with env.sessions() as db:
        await env.service.retry_job(db, job.id)
    async with env.sessions() as db:
        await env.service.execute_restore(db, job.id)
    assert (await env.job(job.id)).status == JobStatus.success
    assert env.store.files[VM.F][:1] == b'A'


async def test_during_restore_vm_is_not_backed_up_and_source_is_kept(env):
    good = await env.run()
    newer = await env.run()
    async with env.sessions() as db:
        (await db.get(BackupGroup, 1)).max_backups = 1
        await db.commit()
    started, release, loop = asyncio.Event(), threading.Event(), asyncio.get_running_loop()

    def on_put(name):
        loop.call_soon_threadsafe(started.set)
        release.wait(10)
    env.store.on_put = on_put
    run = asyncio.create_task(restore(env, good))
    await asyncio.wait_for(started.wait(), 10)
    clash = await env.run()
    async with env.sessions() as db:
        await env.service.enforce_retention(db, 1, 'uuid-1')
    kept = env.disk(good).exists()
    release.set()
    assert (await run).status == JobStatus.success
    assert clash.status == JobStatus.failed and 'already working on this VM' in clash.error_message
    assert kept
    async with env.sessions() as db:                 # afterwards it may go
        await env.service.enforce_retention(db, 1, 'uuid-1')
    assert not env.disk(good).exists() and env.disk(newer).exists()


async def test_api_requires_confirmation_for_unverified_backups(env):
    job = await env.run()
    assert job.verified
    async with env.sessions() as db:
        (await db.get(BackupJob, job.id)).verified = False
        await db.commit()
        with pytest.raises(HTTPException) as e:
            await api.restore_from_job(job.id, RestoreRequest(), None, db)
        assert e.value.status_code == 409
        with pytest.raises(HTTPException):
            await api.restore_from_job(
                job.id, RestoreRequest(allow_unverified=True, restore_datastore='x'), None, db)
        r = await api.restore_from_job(job.id, RestoreRequest(allow_unverified=True, power_on=True), None, db)
        assert r.status == JobStatus.pending and r.restore_power_on
        with pytest.raises(HTTPException, match='A restore, a test or a check is using'):
            await api.delete_job(job.id, None, db)


@pytest.mark.parametrize('ages,verified,max_backups,kept', [
    ([40, 50, 60], [1, 1, 1], 10, [0]),         # all expired: newest stays
    ([40, 50, 60], [0, 1, 0], 10, [0, 1]),      # ...and so does the newest verified
    ([1, 2, 40], [1, 1, 1], 10, [0, 1]),        # normal expiry
    ([1, 2, 3], [1, 1, 1], 2, [0, 1]),          # normal count limit
    ([1, 2, 3], [1, 1, 1], 0, [0]),             # a limit of 0 can't wipe everything
])
async def test_retention_keeps_something_to_restore(env, ages, verified, max_backups, kept):
    jobs = [await env.run() for _ in ages]
    async with env.sessions() as db:
        (await db.get(BackupGroup, 1)).max_backups = max_backups
        for job, age, ok in zip(jobs, ages, verified):
            row = await db.get(BackupJob, job.id)
            row.end_time, row.verified = datetime.utcnow() - timedelta(days=age), bool(ok)
        await db.commit()
        await env.service.enforce_retention(db, 1, 'uuid-1')
        left = set((await db.execute(select(BackupJob.id))).scalars())
    assert left == {jobs[i].id for i in kept}
    assert [env.disk(j).exists() for j in jobs] == [i in kept for i in range(len(jobs))]


class ManyDisks:
    def __init__(self, sizes):
        dev, files, disks = [], [], []
        for i, (name, size) in enumerate(sizes.items()):
            d, f = f'[d] v/{name}.vmdk', f'[d] v/{name}-flat.vmdk'
            dev.append(NS(key=i, capacityInKB=0, capacityInBytes=size, backing=NS(fileName=d)))
            files += [NS(key=2 * i, name=d, type='diskDescriptor', size=1),
                      NS(key=2 * i + 1, name=f, type='diskExtent', size=1)]
            disks.append(NS(key=i, chain=[NS(fileKey=[2 * i, 2 * i + 1])]))
        self.config = NS(hardware=NS(device=dev))
        self.layoutEx = NS(file=files, disk=disks)


def test_disks_are_paired_only_when_certain():
    vm = ManyDisks({'x': 10, 'y': 20})
    plan = transfer.plan_restore(vm, {'a-flat.vmdk': 20, 'b-flat.vmdk': 10, 'a.vmdk': 1})
    assert {(i.backup_name, i.vmware_path) for i in plan} == {
        ('a-flat.vmdk', '[d] v/y-flat.vmdk'), ('b-flat.vmdk', '[d] v/x-flat.vmdk')}
    for target, files in [
        (ManyDisks({'x': 10, 'y': 10}), {'a-flat.vmdk': 10, 'b-flat.vmdk': 10}),   # ambiguous
        (vm, {'a-flat.vmdk': 10}),                                                 # count differs
        (vm, {'x-flat.vmdk': 11, 'y-flat.vmdk': 20}),                              # resized
        (vm, {'x-flat.vmdk': 10, 'x.vmdk': 1, 'y.vmdk': 1}),                       # y data missing
    ]:
        with pytest.raises(Exception):
            transfer.plan_restore(target, files)


def test_smb_reader_reads_in_order():
    data = bytes(range(256)) * 10

    class Conn:
        def retrieveFileFromOffset(self, share, path, f, offset, n): f.write(data[offset:offset + n])
    r, out = transfer._SMBReader(Conn(), 's', 'p'), b''
    while chunk := r.read(100):
        out += chunk
    assert out == data


def test_renamed_disk_can_be_restored():
    from types import SimpleNamespace as NS
    from app.services import transfer
    d, f, ctk = '[ds1] a/a.vmdk-new', '[ds1] a/a-flat.vmdk-new', '[ds1] a/a-ctk.vmdk-new'
    vm = NS(
        layoutEx=NS(file=[NS(key=1, name=d, type='diskDescriptor', size=1), NS(key=2, name=f, type='diskExtent', size=9),
                          NS(key=3, name=ctk, type='diskExtent', size=1)],
                    disk=[NS(key=2000, chain=[NS(fileKey=[1, 2, 3])])]),
        config=NS(hardware=NS(device=[NS(key=2000, capacityInKB=1, capacityInBytes=1024, backing=NS(fileName=d))])))
    assert [i.vmware_path for i in transfer.plan_backup(vm, transfer.get_snapshot_disks(vm))] == [d, f]
    files = {'a.vmx': 3, 'a.vmdk-new': 1, 'a-flat.vmdk-new': 1024}
    item, = transfer.plan_restore(vm, files)
    assert (item.backup_name, item.vmware_path, item.size) == ('a-flat.vmdk-new', f, 1024)
    with pytest.raises(Exception, match='disk data for b.vmdk-new is missing'):
        transfer.plan_restore(vm, {**files, 'b.vmdk-new': 1})
    with pytest.raises(Exception, match='no disk data'):
        transfer.plan_restore(vm, {'a.vmdk-new': 1})
