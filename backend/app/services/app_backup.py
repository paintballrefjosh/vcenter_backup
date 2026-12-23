"""
Daily copies of the application's own database on every backup target.

Without them, losing this machine would leave the stored backups without the
groups, schedules and job history that say what they are.
"""
import asyncio
import gzip
import hashlib
import os
import re
import subprocess
import time
from datetime import datetime, timedelta
from typing import Dict, Optional

from sqlalchemy import func, select
from sqlalchemy.engine import make_url

from app.config import settings
from app.database import AsyncSessionLocal
from app.models.backup import BackupJob
from app.models.settings import AlertType, BackupTarget, GeneralSetting, TargetType
from app.services.alerts import notify, resolve
from app.services.backup import backup_service
from app.services.transfer import _hash_reader

FOLDER = "_app-database"
DEFAULT_KEEP = 30
EVERY = timedelta(hours=24)
RETRY_AFTER = 3600
_NAME = re.compile(r"vcenter-backup_\d{8}T\d{6}Z\.sql\.gz")
# Job numbers name the folders of backups. After going back to an older copy,
# numbers already used since then must not be handed out again.
ID_GAP = 10000


def dump_database(last_job_id: int) -> bytes:
    """The whole database as compressed SQL."""
    url = make_url(settings.DATABASE_URL)
    done = subprocess.run(
        ["mariadb-dump", f"--host={url.host}", f"--port={url.port or 3306}", f"--user={url.username}",
         "--single-transaction", "--quick", "--hex-blob", "--default-character-set=utf8mb4",
         # As the application's own connection, which doesn't use TLS
         "--skip-ssl", url.database],
        env={"PATH": os.environ.get("PATH", ""), "MYSQL_PWD": url.password or ""},
        capture_output=True, timeout=600)
    if done.returncode != 0:
        raise RuntimeError(f"mariadb-dump failed: {done.stderr.decode(errors='replace').strip()[:500]}")
    if b"-- Dump completed" not in done.stdout[-200:]:
        raise RuntimeError("mariadb-dump ended early")
    return gzip.compress(
        done.stdout + f"\nALTER TABLE `backup_jobs` AUTO_INCREMENT = {last_job_id + ID_GAP};\n".encode())


def store(connect, data: bytes, name: str, keep: int) -> None:
    """Write a copy, make sure it can be read back, then remove the oldest ones."""
    dest = connect()
    try:
        dest.make_folder()
        part = name + ".part"
        for leftover in [n for n in dest.list_files() if n.endswith(".part") and _NAME.fullmatch(n[:-5])]:
            dest.delete(leftover)
        writer = dest.create(part)
        try:
            dest.make_private(part)  # it holds password hashes
            writer.write_at(0, data)
            writer.finish(len(data))
        except BaseException:
            writer.abort()
            raise
        reader = dest.open_file(part)
        try:
            same = _hash_reader(reader) == hashlib.sha256(data).hexdigest()
        finally:
            reader.close()
        if not same:
            raise RuntimeError("the stored copy differs from what was sent")
        dest.rename(part, name)
        copies = sorted(n for n in dest.list_files() if _NAME.fullmatch(n))
        for old in copies[:-keep]:
            dest.delete(old)
    finally:
        dest.close()


class AppBackup:
    def __init__(self):
        self._lock = asyncio.Lock()
        self._retry_at: Dict[int, float] = {}

    async def _keep(self, db) -> int:
        value = (await db.execute(select(GeneralSetting.value).where(
            GeneralSetting.key == "app_backup_keep"))).scalar_one_or_none()
        try:
            return int(value) if value else DEFAULT_KEEP
        except ValueError:
            return DEFAULT_KEEP

    async def save(self, target_id: int) -> Optional[str]:
        """Store a copy on a target. Returns the error if that failed."""
        async with self._lock:
            async with AsyncSessionLocal() as db:
                target = await db.get(BackupTarget, target_id)
                if not target:
                    return "The target no longer exists"
                keep = await self._keep(db)
                if keep <= 0:
                    return "Copies of the database are turned off (app_backup_keep is 0)"
                last_id = (await db.execute(select(func.max(BackupJob.id)))).scalar() or 0
                error = None
                try:
                    _, connect = backup_service.storage_folder(target, FOLDER)
                    now = datetime.utcnow()

                    def work():
                        store(connect, dump_database(last_id), f"vcenter-backup_{now:%Y%m%dT%H%M%SZ}.sql.gz", keep)
                    await asyncio.get_running_loop().run_in_executor(None, work)
                    target.app_backup_at = now
                    self._retry_at.pop(target_id, None)
                except Exception as e:
                    error = (str(e) or type(e).__name__)[:1000]
                    self._retry_at[target_id] = time.monotonic() + RETRY_AFTER
                target.app_backup_error = error
                await db.commit()
                name = target.name
        key = f"app-backup:{target_id}"
        if error:
            print(f"Could not save the application's database to {name}: {error}")
            await notify(AlertType.backup_failed, f"Application database not saved: {name}",
                         f"{error}. This is the copy of the application's own settings and job history, "
                         "VM backups are not affected. It is tried again every hour.", key=key)
        else:
            await resolve(key, AlertType.backup_failed, f"Application database saved again: {name}",
                          "The problem reported earlier is over.")
        return error

    async def run_once(self) -> None:
        """Save to every active target whose last copy is a day old."""
        async with AsyncSessionLocal() as db:
            if await self._keep(db) <= 0:
                return
            targets = (await db.execute(select(BackupTarget).where(
                BackupTarget.is_active.is_(True), BackupTarget.type != TargetType.s3))).scalars().all()
        for t in targets:
            due = not t.app_backup_at or datetime.utcnow() - t.app_backup_at.replace(tzinfo=None) >= EVERY
            if due and t.path and self._retry_at.get(t.id, 0) <= time.monotonic():
                await self.save(t.id)

    async def run(self) -> None:
        while True:
            await asyncio.sleep(60)
            try:
                await self.run_once()
            except Exception as e:
                print(f"Application database backup error: {e}")


app_backup = AppBackup()
