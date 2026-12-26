"""
Notifications: the bell menu, email (SMTP) and webhooks (HTTP POST).

`notify` and `resolve` use their own database session and never raise, so a
delivery problem can't affect the backup that reports it.
"""
import asyncio
import json
import smtplib
import socket
import ssl
import urllib.request
from datetime import datetime, timedelta
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from email.utils import formatdate, make_msgid, parseaddr
from typing import List, Optional

from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import AsyncSessionLocal
from app.models.settings import AlertConfig, AlertType, GeneralSetting, Notification
from app.services.storage import decrypt_value

# An ongoing problem is emailed at most this often
REPEAT_AFTER = timedelta(hours=24)
MAX_NOTIFICATIONS = 500


async def notify(alert_type: AlertType, title: str, body: str,
                 key: Optional[str] = None, level: str = "error") -> None:
    """
    Report something. Successful backups are only sent out, everything else also
    appears in the bell menu. Pass a key for problems that can repeat.
    """
    try:
        async with AsyncSessionLocal() as db:
            now = datetime.utcnow()
            send = True
            if alert_type != AlertType.backup_complete:
                entry = Notification(key=key, level=level, title=title[:255], body=body,
                                     count=1, created_at=now, last_sent_at=now)
                if key:
                    previous = (await db.execute(
                        select(Notification).where(Notification.key == key)
                        .order_by(Notification.id.desc()).limit(1)
                    )).scalar_one_or_none()
                    if previous:
                        entry.count = previous.count + 1
                        if previous.last_sent_at and now - previous.last_sent_at < REPEAT_AFTER:
                            send = False
                            entry.last_sent_at = previous.last_sent_at
                        # Replaced, so the new id makes it unread again
                        await db.delete(previous)
                db.add(entry)
                await db.flush()
                newest = (await db.execute(select(func.max(Notification.id)))).scalar() or 0
                await db.execute(
                    delete(Notification).where(Notification.id <= newest - MAX_NOTIFICATIONS))
                await db.commit()
            if send:
                await _send(db, alert_type, title, body)
    except Exception as e:
        print(f"Notification failed ({title}): {e}")


async def resolve(key: str, alert_type: Optional[AlertType] = None,
                  title: str = "", body: str = "") -> None:
    """Mark a problem as over. With an alert_type, also tell people about it."""
    try:
        async with AsyncSessionLocal() as db:
            open_entries = (await db.execute(
                select(Notification).where(Notification.key == key))).scalars().all()
            for entry in open_entries:
                entry.key = None
            await db.commit()
        if open_entries and alert_type:
            await notify(alert_type, title, body, level="info")
    except Exception as e:
        print(f"Could not resolve notification {key}: {e}")


async def _send(db: AsyncSession, alert_type: AlertType, title: str, body: str) -> None:
    result = await db.execute(
        select(AlertConfig).where(
            AlertConfig.type == alert_type,
            AlertConfig.enabled == True,  # noqa: E712
        )
    )
    alert = result.scalar_one_or_none()
    if alert:
        for error in await deliver(db, alert, title, body):
            print(f"Alert not delivered ({alert_type.value}): {error}")


async def deliver(db: AsyncSession, alert: AlertConfig, title: str, body: str) -> List[str]:
    """Send to every destination of an alert. Returns the errors."""
    loop = asyncio.get_running_loop()
    errors = []
    if alert.webhook_url:
        url = alert.webhook_url
        try:
            await loop.run_in_executor(None, lambda: _send_webhook(url, title, body))
        except Exception as e:
            errors.append(f"Webhook: {e}")
    if alert.email_recipients:
        recipients = alert.email_recipients
        error = await send_email(db, recipients, title, body)
        if error:
            errors.append(f"Email: {error}")
    return errors


async def send_email(db: AsyncSession, recipients: str, title: str, body: str) -> Optional[str]:
    """Send with the server in the General settings. Returns what went wrong, if anything."""
    smtp = {}
    try:
        smtp = await _get_smtp_settings(db)
        if not smtp.get("smtp_host"):
            raise Exception("no SMTP server is set in General settings")
        await asyncio.get_running_loop().run_in_executor(
            None, lambda: _send_email(smtp, recipients, title, body))
    except Exception as e:
        return _explain(e, smtp)
    return None


def _explain(e: Exception, smtp: dict) -> str:
    server = f"{smtp.get('smtp_host')}:{smtp.get('smtp_port') or 587}"

    def said(code, message) -> str:
        text = message.decode(errors="replace") if isinstance(message, bytes) else str(message)
        return f"{code} {' '.join(text.split())}"

    if isinstance(e, smtplib.SMTPAuthenticationError):
        return f"{server} refused the username or password ({said(e.smtp_code, e.smtp_error)})"
    if isinstance(e, smtplib.SMTPRecipientsRefused):
        return "; ".join(f"the server refused {to} ({said(*why)})" for to, why in e.recipients.items())
    if isinstance(e, smtplib.SMTPSenderRefused):
        return f"the server refused the sender {e.sender} ({said(e.smtp_code, e.smtp_error)})"
    if isinstance(e, smtplib.SMTPResponseException):
        return f"the server answered {said(e.smtp_code, e.smtp_error)}"
    if isinstance(e, smtplib.SMTPServerDisconnected):
        return f"{server} closed the connection. Port 465 needs SSL, 587 and 25 don't start with it"
    if isinstance(e, ssl.SSLCertVerificationError):
        return f"the certificate of {server} was not accepted: {e.verify_message}. " \
               "If it is your own server, you can turn off smtp_verify_certificate"
    if isinstance(e, ssl.SSLError):
        return f"no secure connection to {server}. Check the port: 465 for SSL, 587 for STARTTLS"
    if isinstance(e, socket.gaierror):
        return f"the server name {smtp.get('smtp_host')} was not found"
    if isinstance(e, TimeoutError):
        return f"{server} did not answer. Check the port and any firewall"
    if isinstance(e, ConnectionRefusedError):
        return f"{server} refused the connection. Check the port"
    return str(e) or type(e).__name__


# ── Delivery helpers (run in executor — synchronous) ──────────────────────────

def _send_webhook(url: str, subject: str, body: str) -> None:
    if not url.lower().startswith(("http://", "https://")):
        raise ValueError("the address must start with http:// or https://")
    payload = json.dumps({
        "content": f"**{subject}**\n{body}"[:2000],  # Discord
        "text": f"*{subject}*\n{body}",
        "subject": subject,
        "body": body,
    }).encode()
    req = urllib.request.Request(
        url, data=payload,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    urllib.request.urlopen(req, timeout=10).read()


def _send_email(smtp: dict, recipients: str, subject: str, body: str) -> None:
    host = smtp.get("smtp_host", "")
    try:
        port = int(smtp.get("smtp_port") or 587)
    except ValueError:
        raise ValueError("smtp_port must be a number") from None
    from_addr = smtp.get("smtp_from") or smtp.get("smtp_username", "")
    username = smtp.get("smtp_username", "")
    password = smtp.get("smtp_password", "")
    to_list = [r.strip() for r in recipients.split(",") if r.strip()]

    msg = MIMEMultipart()
    msg["From"] = from_addr
    msg["To"] = ", ".join(to_list)
    msg["Subject"] = subject
    # Mail without these often ends up as spam
    msg["Date"] = formatdate(localtime=True)
    msg["Message-ID"] = make_msgid(domain=parseaddr(from_addr)[1].rpartition("@")[2] or None)
    msg.attach(MIMEText(body, "plain"))

    ctx = ssl.create_default_context()
    if smtp.get("smtp_verify_certificate") == "false":  # still encrypted
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
    if port == 465:
        with smtplib.SMTP_SSL(host, port, context=ctx, timeout=20) as server:
            if username:
                server.login(username, password)
            refused = server.sendmail(from_addr, to_list, msg.as_string())
    else:
        with smtplib.SMTP(host, port, timeout=20) as server:
            server.ehlo()
            encrypted = server.has_extn("starttls")
            if encrypted:
                server.starttls(context=ctx)
            if username:
                if not encrypted:
                    raise Exception("the server offers no encryption, so the password was not sent")
                server.login(username, password)
            refused = server.sendmail(from_addr, to_list, msg.as_string())

    if refused:  # the others did get it
        raise smtplib.SMTPRecipientsRefused(refused)


async def _get_smtp_settings(db: AsyncSession) -> dict:
    keys = ["smtp_host", "smtp_port", "smtp_from", "smtp_username", "smtp_password",
            "smtp_verify_certificate"]
    result = await db.execute(
        select(GeneralSetting).where(GeneralSetting.key.in_(keys))
    )
    values = {s.key: (s.value or "") for s in result.scalars().all()}
    if values.get("smtp_password"):
        values["smtp_password"] = decrypt_value(values["smtp_password"])
    return values
