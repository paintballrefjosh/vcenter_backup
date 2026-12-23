"""
Checking stored backups for damage, by comparing them with the checksums taken
when they were made.

Backups of a VM share data through hardlinks, so they are checked together:
shared data is read once, and damage to it counts for every backup that has it.
"""
import asyncio
import re
import time
from datetime import datetime, timedelta
from typing import Callable, Dict, List, Optional, Tuple

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import AsyncSessionLocal
from app.models.backup import BackupGroup, BackupJob, JobStatus, JobType
from app.models.settings import AlertType, BackupTarget, GeneralSetting
from app.services import transfer
from app.services.alerts import notify, resolve
from app.services.backup import backup_service

DEFAULT_DAYS = 7
RETRY_AFTER = 3600      # seconds, when a check could not be done
BATCH_FILES = 64
BATCH_BYTES = 4 * 1024 ** 3

VMKey = Tuple[int, str]  # vCenter id, VM id

MISSING, UNREADABLE, CHANGED = 'missing', 'unreadable', 'different from when they were stored'


def _describe(problems: Dict[str, str]) -> str:
    """Sums up {path: what is wrong}, counting the pieces of a disk together."""
    counts: Dict[Tuple[str, str], int] = {}
    for path, reason in problems.items():
        name = re.sub(re.escape(transfer.PIECES_SUFFIX) + r'/\d+$', '', path)
        counts[name, reason] = counts.get((name, reason), 0) + 1
    parts = [f"{name}: {n} part{'s' if n > 1 else ''} {reason}" for (name, reason), n in sorted(counts.items())]
    more = f" and {len(parts) - 5} more" if len(parts) > 5 else ""
    return ("; ".join(parts[:5]) + more)[:1000]


def check_backups(backups: List[Tuple[int, Callable]], pause: Callable[[], None],
                  progress: Callable[[int, int], None]) -> Dict[int, Optional[str]]:
    """
    Check backups, given as (id, function that opens its storage). Returns what
    is wrong with each, or None. Raises if the storage can't be reached, which
    says nothing about the backups. Synchronous.

    pause is called between batches, and may block or raise.
    """
    problems: Dict[int, Dict[str, str]] = {}
    result: Dict[int, Optional[str]] = {}
    # Stored data → the backups' files that are that data, and its size
    data: Dict[tuple, Tuple[List[Tuple[int, str, str]], int]] = {}
    for backup_id, open_storage in backups:
        storage = open_storage()
        try:
            stored = storage.inventory()
            sums = transfer.read_sums(storage) if transfer.SUMS_FILE in stored else None
        except FileNotFoundError:
            result[backup_id] = "The backup's folder is missing"
            continue
        except ValueError:
            sums = None
        finally:
            storage.close()
        if sums is None:
            result[backup_id] = "Its list of checksums is missing or damaged"
            continue
        problems[backup_id] = {path: MISSING for path in sums if path not in stored}
        for path, expected in sums.items():
            if path in stored:
                identity, size = stored[path]
                key = ('data', identity) if identity is not None else ('file', backup_id, path)
                data.setdefault(key, ([], size))[0].append((backup_id, path, expected))

    total = sum(size for _, size in data.values())
    done = 0
    progress(0, total)
    for backup_id, open_storage in backups:
        # The first backup that has some data reads it for the others
        mine = [(uses, size) for uses, size in data.values() if uses[0][0] == backup_id]
        mine.sort(key=lambda m: m[0][0][1])
        if not mine:
            continue
        pause()
        storage = open_storage()
        try:
            while mine:
                pause()
                batch, size = [], 0
                while mine and len(batch) < BATCH_FILES and (not batch or size + mine[0][1] <= BATCH_BYTES):
                    size += mine[0][1]
                    batch.append(mine.pop(0)[0])
                hashes = storage.hash_files([uses[0][1] for uses in batch])
                for uses in batch:
                    actual = hashes[uses[0][1]]
                    for owner, path, expected in uses:
                        if actual != expected:
                            problems[owner][path] = UNREADABLE if actual is None else CHANGED
                done += size
                progress(done, total)
        finally:
            storage.close()
    for backup_id, found in problems.items():
        result[backup_id] = _describe(found) if found else None
    return result


class _Stopped(Exception):
    pass


class BackupChecker:
    """Checks one VM's backups at a time, while no backup or restore is running."""

    def __init__(self):
        self._requested: List[VMKey] = []
        self._current: Optional[VMKey] = None
        self._percent = 0
        self._retry_at: Dict[VMKey, float] = {}
        self._stopped = False

    def status(self) -> dict:
        def vm(key: VMKey) -> dict:
            return {"vcenter_id": key[0], "vm_id": key[1]}
        return {
            "running": {**vm(self._current), "percent": self._percent} if self._current else None,
            "waiting": [vm(k) for k in self._requested],
        }

    @staticmethod
    async def _checkable(db: AsyncSession, *where) -> List[BackupJob]:
        return (await db.execute(
            select(BackupJob).where(
                BackupJob.status == JobStatus.success, BackupJob.type != JobType.restore,
                BackupJob.has_checksums.is_(True), BackupJob.vcenter_id.is_not(None), *where)
            .order_by(BackupJob.id.desc()))).scalars().all()

    async def request(self, db: AsyncSession, vcenter_id: int, vm_id: str) -> bool:
        """Check this VM's backups soon. False if none of them has checksums."""
        if not await self._checkable(db, BackupJob.vcenter_id == vcenter_id, BackupJob.vm_id == vm_id):
            return False
        key = (vcenter_id, vm_id)
        if key != self._current and key not in self._requested:
            self._requested.append(key)
        return True

    async def _next(self, db: AsyncSession) -> Tuple[Optional[VMKey], List[BackupJob]]:
        """The VM to check now, with its backups."""
        by_vm: Dict[VMKey, List[BackupJob]] = {}
        for job in await self._checkable(db):
            by_vm.setdefault((job.vcenter_id, job.vm_id), []).append(job)
        self._requested = [k for k in self._requested if k in by_vm]
        if self._requested:
            key = self._requested.pop(0)
            return key, by_vm[key]

        value = (await db.execute(select(GeneralSetting.value).where(
            GeneralSetting.key == "backup_check_days"))).scalar_one_or_none()
        try:
            days = int(value or DEFAULT_DAYS)
        except ValueError:
            days = DEFAULT_DAYS
        if days <= 0:
            return None, []
        never = datetime.min
        # A new backup doesn't make its VM due: that would read everything daily
        last = {k: max((j.checked_at.replace(tzinfo=None) if j.checked_at else never) for j in jobs)
                for k, jobs in by_vm.items() if self._retry_at.get(k, 0) <= time.monotonic()}
        if not last:
            return None, []
        key = min(last, key=last.get)
        if last[key] != never and datetime.utcnow() - last[key] < timedelta(days=days):
            return None, []
        return key, by_vm[key]

    async def run_once(self) -> bool:
        """Check the next VM, if there is one and nothing else is running."""
        if backup_service._active_jobs:
            return False
        async with AsyncSessionLocal() as db:
            key, jobs = await self._next(db)
            if not key:
                return False
            # Until this has succeeded or been retried, others go first
            self._retry_at[key] = time.monotonic() + RETRY_AFTER
            groups = {g.id: g for g in (await db.execute(select(BackupGroup))).scalars()}
            targets = {t.id: t for t in (await db.execute(select(BackupTarget))).scalars()}
            backups = []
            for job in jobs:
                group = groups.get(job.group_id)
                target = targets.get(group.target_id) if group else None
                if target and target.path and target.is_active:
                    backups.append((job.id, backup_service._storage_for(target, job)[1]))
        if not backups:
            return False
        self._current, self._percent = key, 0
        backup_service.checking = {i for i, _ in backups}
        try:
            result = await asyncio.get_running_loop().run_in_executor(
                None, check_backups, backups, self._pause, self._progress)
            await self._save(key, jobs[0].vm_name, jobs, result)
            self._retry_at.pop(key, None)
        except _Stopped:
            pass
        except Exception as e:
            print(f"Could not check the backups of {jobs[0].vm_name}: {type(e).__name__}: {e}")
        finally:
            backup_service.checking = set()
            self._current = None
        return True

    def _pause(self) -> None:
        # Backups come first
        while backup_service._active_jobs and not self._stopped:
            time.sleep(1)
        if self._stopped:
            raise _Stopped()

    def _progress(self, done: int, total: int) -> None:
        self._percent = int(done / total * 100) if total else 100

    async def _save(self, key: VMKey, vm_name: str, jobs: List[BackupJob],
                    result: Dict[int, Optional[str]]) -> None:
        async with AsyncSessionLocal() as db:
            for job_id, damage in result.items():
                await db.execute(update(BackupJob).where(BackupJob.id == job_id).values(
                    checked_at=datetime.utcnow(), damage=damage))
            await db.commit()
        alert = f"damage:{key[0]}:{key[1]}"
        damaged = [j for j in jobs if result.get(j.id)]
        if not damaged:
            await resolve(alert)
            return
        lines = "\n".join(f"Job #{j.id}: {result[j.id]}" for j in damaged)
        good = len(result) - len(damaged)
        await notify(
            AlertType.backup_failed, f"Damaged backup: {vm_name}",
            f"{len(damaged)} of {len(result)} backups of {vm_name} are damaged on the backup target, "
            f"{good} {'is' if good == 1 else 'are'} good. The next backup won't build on a damaged one. "
            f"Check the target's disks for errors.\n\n{lines}", key=alert)

    async def run(self) -> None:
        try:
            while True:
                await asyncio.sleep(60)
                try:
                    while await self.run_once():
                        pass
                except Exception as e:
                    print(f"Backup check error: {e}")
        finally:
            self._stopped = True  # ends the thread


backup_checker = BackupChecker()
