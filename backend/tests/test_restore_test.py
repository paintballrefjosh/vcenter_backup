"""Restore tests: a temporary VM is made, started and deleted, and nothing else is touched."""
from datetime import datetime, timedelta
from types import SimpleNamespace as NS

import pytest
from pyVmomi import vim
from sqlalchemy import select

from app.models.backup import BackupJob, JobStatus, JobType, VMBackupAssignment
from app.models.settings import AlertConfig, AlertType, GeneralSetting, Notification
from app.services import restore_test as rt
from app.services import vcenter
from tests.fakes import MB, VM, task
from tests.test_backup_integrity import env  # noqa: F401

DEV = vim.vm.device


def disk(key, path, controller=1000, unit=0):
    return DEV.VirtualDisk(
        key=key, controllerKey=controller, unitNumber=unit, capacityInKB=2048, capacityInBytes=2 * MB,
        backing=DEV.VirtualDisk.FlatVer2BackingInfo(fileName=path, changeId='id/1', diskMode='persistent'))


class Original(VM):
    """The VM of the other tests, with real vSphere device types."""
    devices = ()
    tools = 'guestToolsRunning'
    keyId = None

    def make_config(self, on_snapshot):
        return NS(
            name=self.name, changeTrackingEnabled=True, guestId='ubuntu64Guest', version='vmx-14', firmware='efi',
            keyId=self.keyId, bootOptions=NS(efiSecureBootEnabled=True), extraConfig=[],
            files=NS(vmPathName='[ds1] web/web.vmx'),
            hardware=NS(numCPU=32, memoryMB=65536, device=[
                DEV.ParaVirtualSCSIController(key=1000, busNumber=0), disk(2000, self.D),
                DEV.VirtualVmxnet3(key=4000), *self.devices]))

    @property
    def guest(self): return NS(toolsRunningStatus=self.tools, hostName='web')

    def Destroy_Task(self): raise AssertionError('the original must never be deleted')


class Temporary:
    """What vCenter makes of the ConfigSpec."""
    def __init__(self, center, spec):
        self.center, self.name, self.spec = center, spec.name, spec
        self.runtime = NS(powerState='poweredOff', question=None)
        self.destroyed, self.refuse = 0, 0
        self.guest = NS(toolsRunningStatus='guestToolsNotRunning', hostName=None)
        self.path = f'[ds1] {spec.name}/{spec.name}'
        devices, keys = [], {}
        for change in spec.deviceChange:
            d = change.device
            if isinstance(d, DEV.VirtualDisk):
                d = disk(2000 + d.unitNumber, f'{self.path}.vmdk', keys.get(d.controllerKey, d.controllerKey), d.unitNumber)
                center.store.files[f'{self.path}-flat.vmdk'] = bytes(2 * MB)
            else:
                keys[d.key] = d.key = 1000 + d.busNumber
            devices.append(d)
        self.config = NS(extraConfig=spec.extraConfig, files=NS(vmPathName=f'{self.path}.vmx'),
                         hardware=NS(device=devices + center.extra_devices))
        f = lambda key, name, type: NS(key=key, name=name, type=type, size=1)  # noqa: E731
        self.layoutEx = NS(
            file=[f(2, f'{self.path}.vmdk', 'diskDescriptor'), f(3, f'{self.path}-flat.vmdk', 'diskExtent')],
            disk=[NS(key=2000, chain=[NS(fileKey=[2, 3])])])

    datastore = property(lambda self: [self.center.datastore])

    def RefreshStorageInfo(self): pass

    def PowerOn(self):
        self.runtime.powerState = 'poweredOn'
        self.data = self.center.store.files[f'{self.path}-flat.vmdk']
        self.center.on_start(self)
        return task()

    def PowerOff(self):
        self.runtime.powerState = 'poweredOff'
        return task()

    def Destroy_Task(self):
        assert self.runtime.powerState == 'poweredOff'
        if self.refuse:
            self.refuse -= 1
            return task('folder not empty')
        self.destroyed += 1
        self.center.vms.remove(self)
        self.center.folders[self.name] = list(self.center.remains)
        return task()


class Center:
    def __init__(self, env):
        self.store, self.vms, self.made, self.extra_devices = env.store, [env.vm], [], []
        self.space = NS(freeSpace=80 * MB, capacity=100 * MB)
        self.refuse = 0
        # What is left in the folder of a deleted VM, and how often deleting it has no effect
        self.folders, self.remains, self.stubborn = {}, [], 0
        self.datastore = NS(name='ds1', parent=NS(parent=vim.Datacenter('dc-1')), browser=NS(SearchDatastore_Task=self.search))
        self.on_start = self.boots
        env.vm.__class__ = Original
        env.vm.parent = NS(CreateVM_Task=self.create)
        env.vm.resourcePool = 'pool'
        env.vm.runtime.host = 'host'
        env.vm.datastore = [NS(name='ds1', summary=self.space)]
        content = NS(rootFolder=None, fileManager=NS(DeleteDatastoreFile_Task=self.delete), viewManager=NS(
            CreateContainerView=lambda *a: NS(view=list(self.vms), Destroy=lambda: None)))
        self.si = NS(_stub=NS(host='vc:443', cookie='c'), RetrieveContent=lambda: content, CurrentTime=lambda: None)

    def search(self, path, spec):
        name = path.removeprefix('[ds1]').strip()
        found = self.folders[name] if name else [n for n in self.folders if n in spec.matchPattern]
        t = task()
        t.info.result = NS(file=[NS(path=f) for f in found])
        return t

    def delete(self, path, datacenter):
        name = path.removeprefix('[ds1] ')
        assert name.startswith(rt.TEST_VM_PREFIX) and self.folders[name] == []
        if self.stubborn:
            self.stubborn -= 1
        else:
            del self.folders[name]
        return task()

    @staticmethod
    def boots(vm): vm.guest = NS(toolsRunningStatus='guestToolsRunning', hostName='web')

    def create(self, config, pool, host):
        vm = Temporary(self, config)
        vm.refuse = self.refuse
        self.vms.append(vm)
        self.made.append(vm)
        t = task()
        t.info.result = vm
        return t


@pytest.fixture
async def lab(env, monkeypatch):  # noqa: F811
    center = Center(env)

    async def connect(server): return center.si
    monkeypatch.setattr(vcenter.vcenter_service, 'connect', connect)
    monkeypatch.setattr(rt, 'AsyncSessionLocal', env.sessions)
    monkeypatch.setattr(rt, '_find_vm_by_id', lambda si, vm_id: env.vm if env.vm in center.vms else None)
    monkeypatch.setattr(rt, '_find_datacenter_name', lambda content, vm: 'dc')
    for name, value in (('POLL', 0), ('START_TIMEOUT', .3), ('QUIET_TIME', .1)):
        monkeypatch.setattr(rt, name, value)
    async with env.sessions() as db:
        db.add_all([
            VMBackupAssignment(id=1, vm_id='uuid-1', vm_name='web', vcenter_id=1, group_id=1),
            AlertConfig(type=AlertType.backup_failed, enabled=True, threshold_percent=80),
            GeneralSetting(key='restore_test', value='false'), GeneralSetting(key='restore_test_days', value='7')])
        await db.commit()
    center.env, center.tester = env, rt.RestoreTester()
    center.backup = await env.run()
    env.vm.write_disk(b'B' * MB)      # the VM has changed since
    center.before = dict(env.store.files)

    async def test():
        async with env.sessions() as db:
            assert await center.tester.request(db, await db.get(VMBackupAssignment, 1))
        assert await center.tester.run_once()
        # Whatever happened, the original is as it was, and nothing remains
        assert {k: env.store.files[k] for k in center.before} == center.before
        assert env.vm.runtime.powerState == 'poweredOn' and env.vm in center.vms
        async with env.sessions() as db:
            return await db.get(VMBackupAssignment, 1)
    center.test = test
    return center


async def alerts_of(lab):
    async with lab.env.sessions() as db:
        return [n.title for n in (await db.execute(select(Notification))).scalars()]


async def test_backup_is_restored_started_and_deleted(lab):
    a = await lab.test()
    vm, = lab.made
    assert a.restore_test_ok is True and 'reported as web' in a.restore_test_text, a.restore_test_text
    assert a.restore_test_job_id == lab.backup.id and a.restore_tested_at
    assert vm.data == b'A' * MB + bytes(MB)            # the backup, not the VM as it is now
    assert vm.destroyed == 1 and lab.vms == [lab.env.vm]
    assert await alerts_of(lab) == [] and lab.tester.status() == {'running': None, 'waiting': []}


async def test_temporary_vm_is_alike_but_small_and_without_network(lab):
    await lab.test()
    spec = lab.made[0].spec
    devices = [c.device for c in spec.deviceChange]
    assert [type(d) for d in devices] == [DEV.ParaVirtualSCSIController, DEV.VirtualDisk]
    assert spec.numCPUs == 4 and spec.memoryMB == 8192
    assert (spec.guestId, spec.firmware, spec.version) == ('ubuntu64Guest', 'efi', 'vmx-14')
    assert spec.bootOptions.efiSecureBootEnabled


async def test_network_card_means_it_is_not_started(lab):
    lab.extra_devices = [DEV.VirtualE1000(key=4000)]
    a = await lab.test()
    assert a.restore_test_ok is False and 'network card' in a.restore_test_text
    assert not hasattr(lab.made[0], 'data') and lab.made[0].destroyed


def asks(vm): vm.runtime.question = NS(text='Which disk?')
def switches_off(vm): vm.runtime.powerState = 'poweredOff'
def hangs(vm): pass


@pytest.mark.parametrize('start, text', [(asks, 'Which disk?'), (switches_off, 'switched itself off'), (hangs, "didn't report")])
async def test_vm_that_does_not_start_is_an_alert(lab, start, text):
    lab.on_start = start
    a = await lab.test()
    assert a.restore_test_ok is False and text in a.restore_test_text
    assert lab.made[0].destroyed and await alerts_of(lab) == ['Restore test failed: web']


async def test_failed_upload_is_an_alert(lab):
    lab.env.store.fail_put.add(f'[ds1] {rt.TEST_VM_PREFIX}{lab.backup.id}/{rt.TEST_VM_PREFIX}{lab.backup.id}-flat.vmdk')
    a = await lab.test()
    assert a.restore_test_ok is False and lab.made[0].destroyed
    assert not hasattr(lab.made[0], 'data')            # not started


async def test_without_tools_there_is_no_verdict(lab):
    Original.tools, lab.on_start = 'guestToolsNotRunning', hangs
    try:
        a = await lab.test()
    finally:
        Original.tools = 'guestToolsRunning'
    assert a.restore_test_ok is None and await alerts_of(lab) == [] and lab.made[0].destroyed


async def test_full_datastore_and_tpm_are_refused_before_anything_is_made(lab, monkeypatch):
    lab.space.freeSpace = 11 * MB
    a = await lab.test()
    assert a.restore_test_ok is None and '10% free' in a.restore_test_text
    lab.space.freeSpace = 80 * MB
    monkeypatch.setattr(Original, 'devices', [DEV.VirtualTPM(key=11000)])
    a = await lab.test()
    assert a.restore_test_ok is None and 'TPM' in a.restore_test_text
    assert lab.made == [] and await alerts_of(lab) == []


async def test_stop_ends_the_test_and_deletes_the_vm(lab):
    def stop(vm): lab.tester.stop(1)
    lab.on_start = stop
    a = await lab.test()
    assert a.restore_test_ok is None and 'stopped' in a.restore_test_text
    assert lab.made[0].destroyed and await alerts_of(lab) == []


async def test_deleting_is_tried_again(lab):
    lab.refuse = 2
    assert (await lab.test()).restore_test_ok is True
    assert lab.made[0].destroyed


async def test_undeletable_vm_is_reported_and_deleted_later(lab):
    lab.refuse = 3
    a = await lab.test()
    assert a.restore_test_ok is False and not lab.made[0].destroyed
    assert not await lab.tester.run_once()             # nothing to test, but it cleans up
    assert lab.made[0].destroyed and lab.vms == [lab.env.vm]


async def test_only_marked_vms_are_ever_deleted(lab):
    def named(name, mark):
        return NS(name=name, config=NS(extraConfig=[NS(key=rt.MARK, value=mark)] if mark else []))
    mine = rt.TEST_VM_PREFIX + '7'
    foreign = [named(mine, None), named('web2', mine), named(mine + '-copy', mine), NS(name=mine, config=None)]
    lab.vms += foreign
    for vm in [lab.env.vm, *foreign]:
        assert not rt.is_ours(vm)
        with pytest.raises(Exception, match='not a temporary VM'):
            rt.remove(lab.si, vm)
    rt.remove_leftovers(lab.si)
    assert lab.vms == [lab.env.vm, *foreign]


async def test_vm_with_a_disk_from_elsewhere_is_not_deleted(lab):
    await lab.test()
    vm = lab.made[0]
    vm.config.hardware.device.append(disk(2001, VM.D, unit=1))
    lab.vms.append(vm)
    with pytest.raises(Exception, match="didn't give it"):
        rt.remove(lab.si, vm)
    assert vm.destroyed == 1


async def test_ide_and_several_disks_keep_their_places(lab):
    class Two(Original):
        def make_config(self, on_snapshot):
            c = super().make_config(on_snapshot)
            c.hardware.device = [
                DEV.VirtualIDEController(key=200, busNumber=0), DEV.VirtualLsiLogicController(key=1001, busNumber=1),
                DEV.VirtualCdrom(key=3000, controllerKey=200), disk(2000, 'a', 200, 1), disk(2016, 'b', 1001, 3)]
            return c
    lab.env.vm.__class__ = Two
    devices = [c.device for c in rt.build_spec(lab.env.vm, 'n', 'ds1').deviceChange]
    controller, a, b = devices
    assert controller.busNumber == 1 and controller.sharedBus == 'noSharing'
    assert (a.controllerKey, a.unitNumber) == (200, 1) and (b.controllerKey, b.unitNumber) == (controller.key, 3)
    assert a.backing.thinProvisioned and a.backing.fileName == ''


async def test_backup_under_test_is_kept(lab):
    seen = []

    async def look():
        async with lab.env.sessions() as db:
            seen.append(await lab.env.service.backups_in_use(db))
    import asyncio
    loop = asyncio.get_running_loop()

    def start(vm):
        lab.boots(vm)
        asyncio.run_coroutine_threadsafe(look(), loop).result()
    lab.on_start = start
    real, rt.backup_service.testing = rt.backup_service, set()
    lab.env.service.testing = set()
    rt.backup_service = lab.env.service
    try:
        await lab.test()
    finally:
        rt.backup_service = real
    assert seen == [{lab.backup.id}] and lab.env.service.testing == set()


async def test_schedule(lab):
    env, t = lab.env, lab.tester
    async with env.sessions() as db:
        db.add_all([VMBackupAssignment(id=2, vm_id='uuid-2', vm_name='b', vcenter_id=1, group_id=1),
                    VMBackupAssignment(id=3, vm_id='uuid-3', vm_name='never', vcenter_id=1, group_id=1),
                    BackupJob(id=50, vm_id='uuid-2', vm_name='b', vcenter_id=1, group_id=1, verified=True,
                              type=JobType.full, status=JobStatus.success)])
        await db.commit()

        async def due(on='true', **tested):
            (await db.execute(select(GeneralSetting).where(GeneralSetting.key == 'restore_test'))).scalar_one().value = on
            for id, (days, ok) in tested.items():
                a = await db.get(VMBackupAssignment, int(id[1:]))
                a.restore_tested_at, a.restore_test_ok = datetime.utcnow() - timedelta(days=days), ok
            await db.commit()
            a = await t._next(db)
            return a and a.id
        assert await due('false') is None
        assert await due() == 1
        assert await due(_1=(1, True)) is None         # one was tested this week
        assert await due(_1=(1, None)) == 2            # but that gave no result, so another
        assert await due(_1=(8, True)) == 2            # never tested before tested long ago
        assert await due(_1=(9, True), _2=(8, False)) == 1
        job = await db.get(BackupJob, 50)
        job.damage = 'x'
        await db.commit()
        assert await due(_1=(1, None), _2=(30, True)) is None   # no good backup


async def test_waits_for_running_backups(lab, monkeypatch):
    monkeypatch.setattr(rt.backup_service, '_active_jobs', {5: 1})
    async with lab.env.sessions() as db:
        await lab.tester.request(db, await db.get(VMBackupAssignment, 1))
    assert not await lab.tester.run_once() and lab.made == []
    assert lab.tester.status()['waiting'] == [1]
    lab.tester.stop(1)
    assert lab.tester.status()['waiting'] == []


@pytest.mark.parametrize('stubborn', [0, 2])
async def test_empty_folder_is_removed_too(lab, stubborn):
    lab.stubborn = stubborn
    assert (await lab.test()).restore_test_ok is True
    assert lab.folders == {}


async def test_folder_with_something_in_it_is_kept(lab):
    lab.remains = ['someone-elses.vmdk']
    assert (await lab.test()).restore_test_ok is True
    assert list(lab.folders.values()) == [['someone-elses.vmdk']]


async def test_other_folders_are_never_removed(lab):
    lab.folders = {'web': [], rt.TEST_VM_PREFIX + '1': []}
    for folder in ('[ds1] web/', f'[ds1] web/{rt.TEST_VM_PREFIX}1/', '[ds1] /'):
        rt._remove_empty_folder(lab.si, lab.datastore, folder)
    assert len(lab.folders) == 2
