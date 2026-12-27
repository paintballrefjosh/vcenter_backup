"""
Proving that backups can be restored: a backup is restored into a temporary VM
without a network, which is started, watched until its operating system reports,
and deleted.

The original VM is only looked at. A VM is only ever deleted if it has both the
name and the hidden mark this module gave it, and only files of its own.
"""
import asyncio
import time
from datetime import datetime, timedelta
from typing import Callable, List, NamedTuple, Optional

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import AsyncSessionLocal
from app.models.backup import BackupGroup, BackupJob, JobStatus, JobType, VMBackupAssignment
from app.models.settings import AlertType, BackupTarget, GeneralSetting, TargetType
from app.models.vcenter import VCenterServer
from app.services import transfer
from app.services.alerts import notify, resolve
from app.services.backup import (
    JobCancelled, ProgressTracker, _find_datacenter_name, _find_vm_by_id, _keep_session_alive,
    _power_off_vm, _power_on_vm, _wait_for_task, backup_service,
)
from app.services.vcenter import TEST_VM_PREFIX, ssl_context, vcenter_service

try:
    from pyVmomi import vim
except ImportError:
    vim = None

MARK = "vcbackup.restore-test"  # in the VM's advanced settings, with its name as the value
DEFAULT_DAYS = 7
START_TIMEOUT = 600   # seconds for the operating system to report
QUIET_TIME = 120      # seconds to watch a VM that doesn't run VMware Tools
RETRY_AFTER = 3600
MAX_CPUS, MAX_MEMORY_MB = 4, 8192
POLL = 5


class Unsuitable(Exception):
    """This VM can't be tested, or not now. Says nothing about its backup."""


class Outcome(NamedTuple):
    ok: Optional[bool]  # None: could not be tested
    text: str


# ── vCenter, synchronous ─────────────────────────────────────────────────────

def _slot(vm, disk) -> tuple:
    """Where a disk is connected: the same in the original and the temporary VM."""
    controller = next(d for d in vm.config.hardware.device if d.key == disk.controllerKey)
    return type(controller).__name__, controller.busNumber, disk.unitNumber


def _disks(vm) -> list:
    return [d for d in vm.config.hardware.device if isinstance(d, vim.vm.device.VirtualDisk)]


def build_spec(vm, name: str, datastore: str):
    """A VM like the original, with empty disks and without a network."""
    dev = vim.vm.device
    config = vm.config
    if getattr(config, "keyId", None) or any(isinstance(d, dev.VirtualTPM) for d in config.hardware.device):
        raise Unsuitable("The VM is encrypted or has a virtual TPM, which a temporary copy can't have")
    changes, keys = [], {}
    disks = _disks(vm)
    used = {d.controllerKey for d in disks}
    for c in config.hardware.device:
        if c.key not in used:
            continue
        if isinstance(c, dev.VirtualIDEController):
            keys[c.key] = c.key  # every VM has these two
            continue
        copy = type(c)(key=-100 - len(keys), busNumber=c.busNumber)
        if isinstance(c, dev.VirtualSCSIController):
            copy.sharedBus = "noSharing"
        keys[c.key] = copy.key
        changes.append(dev.VirtualDeviceSpec(operation="add", device=copy))
    for i, d in enumerate(disks):
        changes.append(dev.VirtualDeviceSpec(
            operation="add", fileOperation="create",
            device=dev.VirtualDisk(
                key=-200 - i, controllerKey=keys[d.controllerKey], unitNumber=d.unitNumber,
                capacityInKB=d.capacityInKB, capacityInBytes=d.capacityInBytes,
                backing=dev.VirtualDisk.FlatVer2BackingInfo(
                    fileName="", diskMode="persistent", thinProvisioned=True))))
    spec = vim.vm.ConfigSpec(
        name=name, guestId=config.guestId, version=config.version, firmware=config.firmware,
        numCPUs=min(config.hardware.numCPU, MAX_CPUS), numCoresPerSocket=1,
        memoryMB=min(config.hardware.memoryMB, MAX_MEMORY_MB),
        files=vim.vm.FileInfo(vmPathName=f"[{datastore}]"),
        annotation="Temporary VM of vCenter Backup Manager, to test a restore. It is deleted automatically.",
        extraConfig=[vim.option.OptionValue(key=MARK, value=name)],
        deviceChange=changes)
    if config.firmware == "efi" and config.bootOptions:
        spec.bootOptions = vim.vm.BootOptions(
            efiSecureBootEnabled=bool(config.bootOptions.efiSecureBootEnabled))
    return spec


def is_ours(vm) -> bool:
    name = vm.name
    if not name.startswith(TEST_VM_PREFIX) or not vm.config:
        return False
    return any(o.key == MARK and o.value == name for o in vm.config.extraConfig or [])


def _remove_empty_folder(si, datastore, folder: str) -> None:
    """On NFS, vCenter can leave the folder of a VM that it deleted."""
    place, name = transfer.split_datastore_path(folder.rstrip("/"))
    if "/" in name or not name.startswith(TEST_VM_PREFIX):
        return
    datacenter = datastore.parent
    while not isinstance(datacenter, vim.Datacenter):
        datacenter = datacenter.parent
    spec = vim.host.DatastoreBrowser.SearchSpec
    for _ in range(3):
        task = datastore.browser.SearchDatastore_Task(f"[{place}]", spec(matchPattern=[name]))
        _wait_for_task(task, poll_interval=1)
        if not any(f.path == name for f in task.info.result.file):
            return
        task = datastore.browser.SearchDatastore_Task(f"[{place}] {name}", spec(matchPattern=["*", ".*"]))
        _wait_for_task(task, poll_interval=1)
        if not task.info.result.file:
            _wait_for_task(si.RetrieveContent().fileManager.DeleteDatastoreFile_Task(f"[{place}] {name}", datacenter))
        time.sleep(POLL)
    print(f"The folder [{place}] {name} of a temporary VM is still there")


def remove(si, vm) -> None:
    """Delete a temporary VM with its files. Refuses any other VM."""
    if not is_ours(vm):
        raise Exception(f"{vm.name} is not a temporary VM of this application")
    folder = vm.config.files.vmPathName.rsplit("/", 1)[0] + "/"
    for d in _disks(vm):
        if not d.backing.fileName.startswith(folder) or getattr(d.backing, "parent", None):
            raise Exception(f"{vm.name} has a disk that this application didn't give it")
    place = transfer.split_datastore_path(folder)[0]
    datastore = next((d for d in vm.datastore if d.name == place), None)
    _power_off_vm(vm)
    for attempt in (1, 2, 3):
        try:
            _wait_for_task(vm.Destroy_Task())
            break
        except Exception:
            if attempt == 3:
                raise
            time.sleep(POLL)
    try:
        if datastore:
            _remove_empty_folder(si, datastore, folder)
    except Exception as e:  # an empty folder is no reason to call a test failed
        print(f"Could not remove the folder {folder}: {e}")


def remove_leftovers(si) -> None:
    """Delete temporary VMs that remained because the application was stopped."""
    content = si.RetrieveContent()
    view = content.viewManager.CreateContainerView(content.rootFolder, [vim.VirtualMachine], True)
    try:
        vms = []
        for vm in view.view:
            try:
                if is_ours(vm):
                    vms.append(vm)
            except Exception:
                continue  # deleted meanwhile
    finally:
        view.Destroy()
    for vm in vms:
        print(f"Removing temporary VM {vm.name} of an earlier restore test")
        remove(si, vm)


def watch_start(vm, original, should_stop: Callable[[], bool]) -> Outcome:
    """Wait until the operating system of a started VM reports through VMware Tools."""
    has_tools = original.guest.toolsRunningStatus == "guestToolsRunning"
    began = time.monotonic()
    while True:
        if should_stop():
            raise JobCancelled()
        passed = time.monotonic() - began
        if vm.guest.toolsRunningStatus == "guestToolsRunning":
            # Its name follows a little later
            until = time.monotonic() + 60
            while not vm.guest.hostName and time.monotonic() < until and not should_stop():
                time.sleep(POLL)
            called = f" and reported as {vm.guest.hostName}" if vm.guest.hostName else ""
            return Outcome(True, f"The operating system started after {passed:.0f} seconds{called}")
        if vm.runtime.question:
            return Outcome(False, f"The VM did not start. vCenter asks: {vm.runtime.question.text}")
        if vm.runtime.powerState != "poweredOn":
            return Outcome(False, "The VM switched itself off while starting")
        if not has_tools and passed >= QUIET_TIME:
            return Outcome(None, "All data was restored and the VM stayed on, but VMware Tools don't run "
                                 "in the original, so it can't be seen whether the operating system started")
        if passed >= START_TIMEOUT:
            return Outcome(False, "All data was restored and the VM was switched on, but its operating "
                                  f"system didn't report within {START_TIMEOUT // 60} minutes")
        time.sleep(POLL)


def run_test(si, vm_id: str, open_storage: Callable, ctx, name: str, tracker: ProgressTracker,
             step: Callable[[str], None]) -> Outcome:
    original = _find_vm_by_id(si, vm_id)
    if not original:
        raise Unsuitable("The VM no longer exists in vCenter, and the test copies its hardware from there")
    if original.snapshot or transfer.disks_running_on_snapshots(original):
        raise Unsuitable("The VM has a snapshot. Remove it, then test again")
    storage = open_storage()
    temporary = None
    try:
        step("Checking")
        items = transfer.plan_restore(original, storage.list_files())
        extents = {f.vmware_path: f.device_key for f in transfer.plan_backup(
            original, transfer.get_snapshot_disks(original)) if f.device_key is not None}
        slots = {d.key: _slot(original, d) for d in _disks(original)}
        wanted = {slots[extents[i.vmware_path]]: i for i in items}
        if len(items) != len(slots):
            raise Unsuitable("The backup doesn't have all disks that the VM has now")

        place, _ = transfer.split_datastore_path(original.config.files.vmPathName)
        datastore = next(d for d in original.datastore if d.name == place)
        total = sum(i.size for i in items)
        free = datastore.summary.freeSpace
        if free - total < datastore.summary.capacity / 10:
            raise Unsuitable(f"Datastore {place} would have less than 10% free during the test")
        tracker.total_bytes = total

        step("Creating a temporary VM")
        task = original.parent.CreateVM_Task(
            config=build_spec(original, name, place), pool=original.resourcePool, host=original.runtime.host)
        _wait_for_task(task)
        temporary = task.info.result
        if not is_ours(temporary):
            raise Exception("vCenter returned another VM than the one that was created")
        if any(isinstance(d, vim.vm.device.VirtualEthernetCard) for d in temporary.config.hardware.device):
            raise Exception("The temporary VM has a network card, so it was not started")

        temporary.RefreshStorageInfo()  # so that it lists the new files

        step("Restoring")
        new_slots = {d.key: _slot(temporary, d) for d in _disks(temporary)}
        copies: List[transfer.RestoreItem] = []
        for f in transfer.plan_backup(temporary, transfer.get_snapshot_disks(temporary)):
            if f.device_key is not None:
                item = wanted.pop(new_slots[f.device_key])
                copies.append(transfer.RestoreItem(item.backup_name, f.vmware_path, item.size))
        if wanted:
            raise Exception("The temporary VM doesn't have the same disks")
        source = transfer.DatastoreSource(
            f"https://{si._stub.host.split(':')[0]}", si._stub.cookie,
            _find_datacenter_name(si.RetrieveContent(), temporary), ctx)
        transfer.run_restore(source, storage, copies, tracker)

        step("Starting")
        _power_on_vm(temporary)
        return watch_start(temporary, original, tracker.should_stop)
    finally:
        storage.close()
        if temporary is not None:
            step("Deleting the temporary VM")
            remove(si, temporary)


# ── Which backup, and when ───────────────────────────────────────────────────

class RestoreTester:
    """Tests one backup at a time, started while no backup or restore is running."""

    def __init__(self):
        self._requested: List[int] = []         # assignment ids
        self._current: Optional[int] = None
        self._step = ""
        self._tracker = ProgressTracker()
        self._stop = False
        self._retry_at = 0.0
        self._cleaned = False

    def status(self) -> dict:
        total = self._tracker.total_bytes
        percent = int(self._tracker.bytes_done / total * 100) if total and self._step == "Restoring" else None
        return {
            "running": {"assignment_id": self._current, "step": self._step, "percent": percent}
            if self._current is not None else None,
            "waiting": list(self._requested),
        }

    @staticmethod
    async def _backup(db: AsyncSession, a: VMBackupAssignment) -> Optional[BackupJob]:
        """The newest backup of a VM that should be good."""
        return (await db.execute(select(BackupJob).where(
            BackupJob.vm_id == a.vm_id, BackupJob.vcenter_id == a.vcenter_id, BackupJob.group_id == a.group_id,
            BackupJob.status == JobStatus.success, BackupJob.type != JobType.restore,
            BackupJob.verified.is_(True), BackupJob.damage.is_(None),
        ).order_by(BackupJob.id.desc()).limit(1))).scalar_one_or_none()

    async def request(self, db: AsyncSession, assignment: VMBackupAssignment) -> bool:
        """Test this VM's newest backup soon. False if it has none."""
        if not await self._backup(db, assignment):
            return False
        if assignment.id != self._current and assignment.id not in self._requested:
            self._requested.append(assignment.id)
        return True

    def stop(self, assignment_id: int) -> None:
        self._requested = [i for i in self._requested if i != assignment_id]
        if self._current == assignment_id:
            self._stop = True

    async def _next(self, db: AsyncSession) -> Optional[VMBackupAssignment]:
        while self._requested:
            a = await db.get(VMBackupAssignment, self._requested.pop(0))
            if a:
                return a
        settings = dict((await db.execute(select(GeneralSetting.key, GeneralSetting.value).where(
            GeneralSetting.key.in_(["restore_test", "restore_test_days"])))).all())
        if settings.get("restore_test") != "true" or time.monotonic() < self._retry_at:
            return None
        try:
            days = max(1, int(settings.get("restore_test_days") or DEFAULT_DAYS))
        except ValueError:
            days = DEFAULT_DAYS
        # An hour early, so that a daily test doesn't start later every day
        since = datetime.utcnow() - timedelta(days=days) + timedelta(hours=1)
        everyone = (await db.execute(select(VMBackupAssignment))).scalars().all()

        def tested(a):
            return a.restore_tested_at.replace(tzinfo=None) if a.restore_tested_at else datetime.min
        if any(tested(a) > since and a.restore_test_ok is not None for a in everyone):
            return None
        for a in sorted(everyone, key=lambda a: (tested(a), a.id)):
            if tested(a) <= since and await self._backup(db, a):
                return a
        return None

    async def run_once(self) -> bool:
        if backup_service._active_jobs:
            return False
        if not self._cleaned:
            self._cleaned = await self._clean_up()
        async with AsyncSessionLocal() as db:
            a = await self._next(db)
            job = await self._backup(db, a) if a else None
            if not job:
                return False
            backup_service.testing = {job.id}
            server = await db.get(VCenterServer, a.vcenter_id)
            group = await db.get(BackupGroup, a.group_id)
            target = await db.get(BackupTarget, group.target_id) if group and group.target_id else None
        self._current, self._stop, self._step = a.id, False, "Connecting"
        self._tracker = ProgressTracker(should_stop=lambda: self._stop)
        try:
            outcome = await self._test(a, job, server, target)
            await self._save(a, job, outcome)
        except JobCancelled:
            await self._save(a, job, Outcome(None, "The test was stopped"))
        finally:
            backup_service.testing = set()
            self._current = None
        return True

    async def _test(self, a, job, server, target) -> Outcome:
        if not target or not target.path or not target.is_active or target.type == TargetType.s3:
            self._retry_at = time.monotonic() + RETRY_AFTER
            return Outcome(None, "The backup target is not available")
        si = await vcenter_service.connect(server)
        if not si:
            self._retry_at = time.monotonic() + RETRY_AFTER
            return Outcome(None, f"Could not connect to vCenter {server.host}")
        alive = asyncio.create_task(_keep_session_alive(si))
        try:
            open_storage = backup_service._storage_for(target, job)[1]
            ctx = ssl_context(server.ssl_verify, server.ca_certificate)

            def step(text: str) -> None:
                self._step = text
            return await asyncio.get_running_loop().run_in_executor(
                None, run_test, si, a.vm_id, open_storage, ctx,
                f"{TEST_VM_PREFIX}{job.id}", self._tracker, step)
        except JobCancelled:
            raise
        except Unsuitable as e:
            return Outcome(None, str(e))
        except Exception as e:
            self._cleaned = False  # in case the temporary VM is still there
            return Outcome(False, f"{str(e) or type(e).__name__}")
        finally:
            alive.cancel()

    async def _save(self, a: VMBackupAssignment, job: BackupJob, outcome: Outcome) -> None:
        async with AsyncSessionLocal() as db:
            await db.execute(update(VMBackupAssignment).where(VMBackupAssignment.id == a.id).values(
                restore_tested_at=datetime.utcnow(), restore_test_ok=outcome.ok,
                restore_test_text=outcome.text[:1000], restore_test_job_id=job.id))
            await db.commit()
        print(f"Restore test of {a.vm_name}, job #{job.id}: {outcome.ok} {outcome.text}")
        key = f"restore-test:{a.vcenter_id}:{a.vm_id}"
        if outcome.ok is False:
            await notify(AlertType.backup_failed, f"Restore test failed: {a.vm_name}",
                         f"Backup job #{job.id} was restored into a temporary VM as a test, and that failed. "
                         f"{outcome.text}. The original VM was not touched.", key=key)
        elif outcome.ok:
            await resolve(key)

    async def _clean_up(self) -> bool:
        async with AsyncSessionLocal() as db:
            servers = (await db.execute(select(VCenterServer).where(
                VCenterServer.is_active.is_(True)))).scalars().all()
        for server in servers:
            si = await vcenter_service.connect(server)
            if not si:
                return False
            try:
                await asyncio.get_running_loop().run_in_executor(None, remove_leftovers, si)
                await resolve("restore-test-leftover")
            except Exception as e:
                await notify(AlertType.backup_failed, "Temporary VM not deleted",
                             f"A VM named {TEST_VM_PREFIX}... of a restore test could not be deleted: {e}. "
                             "It has no network. Delete it in vCenter.", key="restore-test-leftover")
        return True

    async def run(self) -> None:
        try:
            while True:
                await asyncio.sleep(60)
                try:
                    while await self.run_once():
                        pass
                except Exception as e:
                    print(f"Restore test error: {type(e).__name__}: {e}")
        finally:
            self._stop = True  # ends the thread, which deletes the temporary VM


restore_tester = RestoreTester()
