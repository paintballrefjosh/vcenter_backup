"""
Warns before a certificate expires: of each vCenter, and of this application's
own HTTPS address. Works whether or not certificates are being verified.
"""
import asyncio
import math
import socket
import ssl
from datetime import datetime, timedelta, timezone
from typing import Optional

from cryptography import x509
from sqlalchemy import select

from app.config import settings
from app.database import AsyncSessionLocal
from app.models.settings import AlertType, Notification
from app.models.vcenter import VCenterServer
from app.services.alerts import notify, resolve
from app.services.vcenter import ssl_context

CHECK_EVERY = 6 * 3600  # seconds
STAGES = ("early", "late", "expired")

RENEW_VCENTER = (
    "Renew it in the vSphere Client under Administration > Certificates > Certificate "
    "Management. That restarts vCenter's services, so pick a time without backups.")
RENEW_OWN = "Replace the certificate file you gave the application."


def read_certificate(host: str, port: int) -> Optional[x509.Certificate]:
    """The certificate a server presents, whatever its state. None if there is no answer."""
    try:
        with socket.create_connection((host, port), timeout=10) as sock:
            with ssl_context(False).wrap_socket(sock, server_hostname=host) as tls:
                return x509.load_der_x509_certificate(tls.getpeercert(binary_form=True))
    except (OSError, ssl.SSLError, ValueError):
        return None  # an unreachable vCenter is reported elsewhere


def stage_of(cert: x509.Certificate, now: datetime, early_days: int = 30) -> Optional[str]:
    left = cert.not_valid_after_utc - now
    # Some certificates only live for days, and would always be "about to expire"
    lifetime = cert.not_valid_after_utc - cert.not_valid_before_utc
    if left <= timedelta():
        return "expired"
    if left <= min(timedelta(days=7), lifetime / 6):
        return "late"
    if left <= min(timedelta(days=early_days), lifetime / 3):
        return "early"
    return None


async def report(key: str, name: str, cert: x509.Certificate, stage: Optional[str],
                 now: datetime, consequence: str, advice: str) -> None:
    """Report each stage once. The open notifications remember what was reported."""
    async with AsyncSessionLocal() as db:
        known = set((await db.execute(select(Notification.key).where(
            Notification.key.in_([f"{key}:{s}" for s in STAGES])))).scalars())
    end = f"{cert.not_valid_after_utc:%B} {cert.not_valid_after_utc.day}, {cert.not_valid_after_utc.year}"

    current = f"{key}:{stage}"
    over = sorted(known - {current})
    for i, old in enumerate(over):
        if stage is None and i == 0:
            await resolve(old, AlertType.vcenter_disconnected,
                          f"Certificate renewed: {name}", f"The new one is valid until {end}.")
        else:
            await resolve(old)
    if stage is None or current in known:
        return

    if stage == "expired":
        title, when = f"Certificate has expired: {name}", f"expired on {end}"
    else:
        days = math.ceil((cert.not_valid_after_utc - now) / timedelta(days=1))
        left = f"{days} day{'' if days == 1 else 's'}"
        title, when = f"Certificate expires in {left}: {name}", f"expires on {end}"
    await notify(
        AlertType.vcenter_disconnected, title,
        f"The certificate of {name} {when} (UTC). {consequence} {advice}",
        key=current, level="warning" if stage == "early" else "error")


async def check_certificates() -> None:
    loop = asyncio.get_running_loop()
    async with AsyncSessionLocal() as db:
        servers = (await db.execute(
            select(VCenterServer).where(VCenterServer.is_active.is_(True)))).scalars().all()
    for s in servers:
        cert = await loop.run_in_executor(None, read_certificate, s.host, s.port)
        if not cert:
            continue
        now = datetime.now(timezone.utc)
        consequence = (
            "Once it has expired, backups fail because \"Verify certificate\" is on, and so can "
            "vCenter's own backup." if s.ssl_verify else
            "Once it has expired, vCenter's own backup can fail.")
        await report(f"certificate:vcenter:{s.id}", f"vCenter {s.name}", cert,
                     stage_of(cert, now), now, consequence, RENEW_VCENTER)

    host, _, port = settings.OWN_HTTPS_ADDRESS.rpartition(":")
    cert = await loop.run_in_executor(None, read_certificate, host, int(port)) if host else None
    if cert:
        now = datetime.now(timezone.utc)
        # The certificate the application makes itself is replaced within a day
        # of having 30 days left (frontend/https.sh), so don't warn about that one
        await report("certificate:own", "this application", cert,
                     stage_of(cert, now, early_days=28), now,
                     "Once it has expired, browsers refuse or warn about this application.",
                     RENEW_OWN)


async def run() -> None:
    await asyncio.sleep(60)  # after a restart, the web server may still be starting
    while True:
        try:
            await check_certificates()
        except Exception as e:
            print(f"Certificate check error: {e}")
        await asyncio.sleep(CHECK_EVERY)
