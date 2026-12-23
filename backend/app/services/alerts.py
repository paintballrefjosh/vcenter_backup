"""
Alert delivery service — email (SMTP) and webhook (HTTP POST).

Callers import `fire_alert` and await it; delivery is non-blocking (errors
are printed but never re-raised so they cannot break backup execution).
"""
import json
import smtplib
import ssl
import urllib.request
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText

import asyncio
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select

from app.models.settings import AlertConfig, AlertType, GeneralSetting


async def fire_alert(
    db: AsyncSession,
    alert_type: AlertType,
    subject: str,
    body: str,
) -> None:
    """Fire an alert if the corresponding AlertConfig is enabled and configured."""
    result = await db.execute(
        select(AlertConfig).where(
            AlertConfig.type == alert_type,
            AlertConfig.enabled == True,  # noqa: E712
        )
    )
    alert = result.scalar_one_or_none()
    if not alert:
        return

    loop = asyncio.get_event_loop()

    if alert.webhook_url:
        url = alert.webhook_url
        try:
            await loop.run_in_executor(None, lambda: _send_webhook(url, subject, body))
        except Exception as e:
            print(f"Alert webhook failed ({alert_type}): {e}")

    if alert.email_recipients:
        recipients = alert.email_recipients
        try:
            smtp = await _get_smtp_settings(db)
            if smtp.get("smtp_host"):
                await loop.run_in_executor(None, lambda: _send_email(smtp, recipients, subject, body))
        except Exception as e:
            print(f"Alert email failed ({alert_type}): {e}")


# ── Delivery helpers (run in executor — synchronous) ──────────────────────────

def _send_webhook(url: str, subject: str, body: str) -> None:
    payload = json.dumps({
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
    port = int(smtp.get("smtp_port") or 587)
    from_addr = smtp.get("smtp_from") or smtp.get("smtp_username", "")
    username = smtp.get("smtp_username", "")
    password = smtp.get("smtp_password", "")
    to_list = [r.strip() for r in recipients.split(",") if r.strip()]

    msg = MIMEMultipart()
    msg["From"] = from_addr
    msg["To"] = ", ".join(to_list)
    msg["Subject"] = subject
    msg.attach(MIMEText(body, "plain"))

    ctx = ssl.create_default_context()
    if port == 465:
        with smtplib.SMTP_SSL(host, port, context=ctx) as server:
            if username:
                server.login(username, password)
            server.sendmail(from_addr, to_list, msg.as_string())
    else:
        with smtplib.SMTP(host, port, timeout=20) as server:
            server.starttls(context=ctx)
            if username:
                server.login(username, password)
            server.sendmail(from_addr, to_list, msg.as_string())


async def _get_smtp_settings(db: AsyncSession) -> dict:
    keys = ["smtp_host", "smtp_port", "smtp_from", "smtp_username", "smtp_password"]
    result = await db.execute(
        select(GeneralSetting).where(GeneralSetting.key.in_(keys))
    )
    return {s.key: (s.value or "") for s in result.scalars().all()}
