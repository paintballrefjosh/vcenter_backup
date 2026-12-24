"""Browsing the files in a backup and downloading them."""
import asyncio
import json
import secrets
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import AsyncIterator, Dict, Optional

from app.services.backup import backup_service

IDLE_SECONDS = 300
ANSWER_SECONDS = 50         # nginx gives up after 60
TICKET_SECONDS = 60
MAX_WORKERS = 6
LINE_LIMIT = 16 * 1024 * 1024
CHUNK = 256 * 1024
_ROOT = Path(__file__).resolve().parents[2]


class FileRestoreError(Exception):
    pass


class _Worker:
    """One file_worker process. Its backup isn't deleted while it runs."""
    def __init__(self, owner: "FileRestore", job_id: int):
        self.owner, self.job_id = owner, job_id
        self.lock = asyncio.Lock()
        self.used = time.monotonic()
        self.process: Optional[asyncio.subprocess.Process] = None
        self.open = True
        owner.workers.append(self)
        backup_service.browsing[job_id] += 1

    async def start(self, spec: dict) -> None:
        self.process = await asyncio.create_subprocess_exec(
            sys.executable, "-m", "app.services.file_worker", cwd=_ROOT, limit=LINE_LIMIT,
            stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE)
        self.process.stdin.write(json.dumps(spec).encode() + b"\n")

    async def ask(self, request: dict) -> dict:
        async with self.lock:
            self.used = time.monotonic()
            try:
                self.process.stdin.write(json.dumps(request).encode() + b"\n")
                await self.process.stdin.drain()
            except (BrokenPipeError, ConnectionResetError):
                pass  # it may have left an explanation
            try:
                line = await asyncio.wait_for(self.process.stdout.readline(), ANSWER_SECONDS)
            except asyncio.TimeoutError:
                self.stop()
                raise FileRestoreError("Reading the backup took too long")
            self.used = time.monotonic()
        if not line:
            self.stop()
            raise FileRestoreError("The disk in this backup could not be read")
        answer = json.loads(line)
        if answer.get("ended"):
            self.stop()
        if "error" in answer:
            raise FileRestoreError(answer["error"])
        return answer

    def stop(self) -> None:
        if self.open:
            self.open = False
            self.owner.workers.remove(self)
            backup_service.browsing[self.job_id] -= 1
        if self.process and self.process.returncode is None:
            try:
                self.process.kill()
            except ProcessLookupError:
                pass


@dataclass
class _Ticket:
    job_id: int
    spec: dict
    request: dict
    name: str
    expires: float


class FileRestore:
    def __init__(self):
        self.workers: list[_Worker] = []
        self._browsers: Dict[int, _Worker] = {}
        self._starting = asyncio.Lock()
        self._tickets: Dict[str, _Ticket] = {}

    def _new_worker(self, job_id: int) -> _Worker:
        if len(self.workers) >= MAX_WORKERS:
            idle = [w for w in self._browsers.values() if w.open and not w.lock.locked()]
            if not idle:
                raise FileRestoreError("Too many files are being read at the moment. Try again later.")
            min(idle, key=lambda w: w.used).stop()
        return _Worker(self, job_id)

    async def browse(self, job_id: int, spec: dict, request: dict) -> dict:
        async with self._starting:
            worker = self._browsers.get(job_id)
            if not worker or not worker.open or worker.process.returncode is not None:
                if worker:
                    worker.stop()
                worker = self._new_worker(job_id)
                try:
                    await worker.start(spec)
                except BaseException:
                    worker.stop()
                    raise
                self._browsers[job_id] = worker
        try:
            return await worker.ask(request)
        finally:
            if worker.process.returncode is not None:
                worker.stop()

    def ticket(self, job_id: int, spec: dict, request: dict, name: str) -> str:
        """
        A browser can't send the login along with a download, so it gets an
        address that works once, for a minute.
        """
        now = time.monotonic()
        self._tickets = {k: t for k, t in self._tickets.items() if t.expires > now}
        key = secrets.token_urlsafe(32)
        self._tickets[key] = _Ticket(job_id, spec, request, name, now + TICKET_SECONDS)
        return key

    async def download(self, key: str) -> Optional[tuple[str, Optional[int], AsyncIterator[bytes]]]:
        """(name, size if known, contents), or None if there is no such ticket"""
        ticket = self._tickets.pop(key, None)
        if not ticket or ticket.expires <= time.monotonic():
            return None
        worker = self._new_worker(ticket.job_id)
        try:
            await worker.start(ticket.spec)
            size = (await worker.ask(ticket.request))["size"]
        except BaseException:
            worker.stop()
            raise

        async def content():
            try:
                while data := await worker.process.stdout.read(CHUNK):
                    yield data
                if await worker.process.wait() != 0:
                    # Breaks the connection, so the browser reports a failed download
                    raise FileRestoreError(f"The download of {ticket.name} from backup {ticket.job_id} is incomplete")
            finally:
                worker.stop()
        return ticket.name, size, content()

    async def run(self) -> None:
        """Ends the processes nobody uses any more."""
        try:
            while True:
                await asyncio.sleep(30)
                for job_id, worker in list(self._browsers.items()):
                    if worker.open and not worker.lock.locked() and time.monotonic() - worker.used > IDLE_SECONDS:
                        worker.stop()
                    if not worker.open:
                        del self._browsers[job_id]
        finally:
            for worker in list(self.workers):
                worker.stop()


file_restore = FileRestore()
