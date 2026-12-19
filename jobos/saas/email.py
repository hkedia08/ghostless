"""Opt-in, best-effort transactional mail. No identity claims or guest data are used."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import logging
import os
import re
import smtplib
import ssl
from dataclasses import dataclass
from datetime import timedelta
from email.message import EmailMessage
from email.utils import format_datetime
from urllib.parse import urlsplit

import httpx

from . import billing
from .config import clean_url, is_loopback_host
from .storage import Database, Tx, iso_now, now

logger = logging.getLogger(__name__)
TEST_COOLDOWN = timedelta(minutes=5)


@dataclass(frozen=True, repr=False)
class Config:
    provider: str
    sender: str
    host: str = ""
    key: str = ""
    port: int = 587
    username: str = ""
    tls: bool = True


def valid_address(value: str) -> bool:
    local, _, domain = value.partition("@")
    return (len(value) <= 254 and 0 < len(local) <= 64 and ".." not in local and not local.startswith(".")
            and not local.endswith(".") and bool(re.fullmatch(r"[a-zA-Z0-9.!#$%&'*+/=?^_`{|}~-]+", local))
            and "." in domain and all(re.fullmatch(r"[a-zA-Z0-9](?:[a-zA-Z0-9-]{0,61}[a-zA-Z0-9])?", label)
                                      for label in domain.split(".")))


def load() -> Config | None:
    provider = os.getenv("EMAIL_PROVIDER", "").strip()
    if not provider:
        if os.getenv("EMAIL_FROM"):
            logger.warning("Email disabled: EMAIL_PROVIDER")
        return None
    sender = os.getenv("EMAIL_FROM", "").strip()
    bad = [] if valid_address(sender) else ["EMAIL_FROM"]
    if provider == "acs":
        try:
            fields = dict(pair.split("=", 1) for pair in os.getenv("ACS_EMAIL_CONNECTION_STRING", "").split(";") if pair)
            host = clean_url(fields["endpoint"], allow_path=False)
            key = fields["accesskey"]
            if not host or not host.startswith("https://") or not base64.b64decode(key, validate=True):
                raise ValueError
            config = Config(provider, sender, host=host, key=key)
        except (KeyError, ValueError):
            bad.append("ACS_EMAIL_CONNECTION_STRING")
    elif provider == "resend":
        key = os.getenv("RESEND_API_KEY", "").strip()
        if not re.fullmatch(r"re_[a-zA-Z0-9_-]+", key):
            bad.append("RESEND_API_KEY")
        config = Config(provider, sender, key=key)
    elif provider == "smtp":
        host = os.getenv("SMTP_HOST", "").strip()
        port = os.getenv("SMTP_PORT", "587")
        tls = os.getenv("SMTP_TLS", "1")
        user = os.getenv("SMTP_USERNAME", "")
        password = os.getenv("SMTP_PASSWORD", "")
        if not re.fullmatch(r"[A-Za-z0-9.-]+", host):
            bad.append("SMTP_HOST")
        if not re.fullmatch(r"[0-9]{1,5}", port) or not 1 <= int(port) <= 65535:
            bad.append("SMTP_PORT")
        if tls not in ("0", "1") or (tls == "0" and not is_loopback_host(host)):
            bad.append("SMTP_TLS")
        for name, value in (("SMTP_USERNAME", user), ("SMTP_PASSWORD", password)):
            if not value.strip() or not value.isascii() or not value.isprintable():
                bad.append(name)
        if not bad:
            config = Config(provider, sender, host, password, int(port), user, tls == "1")
    else:
        bad.append("EMAIL_PROVIDER")
    if bad:
        logger.warning("Email disabled: %s", ", ".join(bad))
        return None
    return config


def allowed(db: Database, tx: Tx, account_id: str) -> bool:
    return db.email is not None and (
        not db.billing.requested or billing.entitlements(db, tx, account_id)["plan"] == "pro"
    )


def _b64(value: bytes) -> str:
    return base64.b64encode(value).decode("ascii")


def _acs(client: httpx.Client, cfg: Config, to: str, subject: str, text: str) -> httpx.Response:
    body = json.dumps({
        "senderAddress": cfg.sender, "recipients": {"to": [{"address": to}]},
        "content": {"subject": subject, "plainText": text},
        "userEngagementTrackingDisabled": True,
    }, separators=(",", ":")).encode()
    path = "/emails:send?api-version=2023-03-31"
    host = urlsplit(cfg.host).netloc
    date = format_datetime(now(), usegmt=True)
    digest = _b64(hashlib.sha256(body).digest())
    message = f"POST\n{path}\n{date};{host};{digest}".encode()
    signature = _b64(hmac.digest(base64.b64decode(cfg.key), message, "sha256"))
    headers = {
        "Content-Type": "application/json", "x-ms-date": date, "host": host, "x-ms-content-sha256": digest,
        "Authorization": f"HMAC-SHA256 SignedHeaders=x-ms-date;host;x-ms-content-sha256&Signature={signature}",
    }
    return client.post(cfg.host + path, content=body, headers=headers)


def _smtp(cfg: Config, to: str, subject: str, text: str) -> None:
    message = EmailMessage()
    message["From"], message["To"], message["Subject"] = cfg.sender, to, subject
    message.set_content(text)
    if cfg.tls and cfg.port == 465:
        smtp = smtplib.SMTP_SSL(cfg.host, cfg.port, timeout=10, context=ssl.create_default_context())
    else:
        smtp = smtplib.SMTP(cfg.host, cfg.port, timeout=10)
    with smtp:
        if cfg.tls and cfg.port != 465:
            smtp.starttls(context=ssl.create_default_context())
        smtp.login(cfg.username, cfg.key)
        smtp.send_message(message)


def send(cfg: Config, to: str, subject: str, text: str) -> None:
    if not valid_address(to):
        raise ValueError("Invalid recipient")
    if cfg.provider == "smtp":
        _smtp(cfg, to, subject, text)
        return
    with httpx.Client(timeout=10, trust_env=False, follow_redirects=False) as client:
        if cfg.provider == "acs":
            response = _acs(client, cfg, to, subject, text)
        elif cfg.provider == "resend":
            response = client.post(
                "https://api.resend.com/emails", headers={"Authorization": f"Bearer {cfg.key}"},
                json={"from": cfg.sender, "to": [to], "subject": subject, "text": text},
            )
        else:
            raise ValueError("Unsupported provider")
        response.raise_for_status()


def send_test(db: Database, account_id: str) -> tuple[int, str]:
    with db.tx() as tx:
        if not tx.lock_account(account_id) or not allowed(db, tx, account_id):
            return 403, "Email is not available for this account."
        row = tx.one("SELECT notification_email, email_test_at FROM profiles WHERE account_id = ?", (account_id,))
        if not row or not valid_address(row["notification_email"]):
            return 422, "Save a valid notification address first."
        if row["email_test_at"] and row["email_test_at"] > iso_now(-TEST_COOLDOWN):
            return 429, "Wait five minutes between test emails."
        tx.run("UPDATE profiles SET email_test_at = ? WHERE account_id = ?", (iso_now(), account_id))
    try:
        send(db.email, row["notification_email"], "Ghostless email test",
             "Your Ghostless test email arrived. This test does not turn on Scout digests.")
    except (httpx.HTTPError, OSError, ValueError, smtplib.SMTPException) as exc:
        logger.warning("Test email failed (%s)", type(exc).__name__)
        return 502, "The email provider could not accept the test. Try again in five minutes."
    return 200, "Test email accepted for delivery."


def digest(db: Database, account_id: str, jobs: list[dict]) -> None:
    if not db.email:
        return
    try:
        with db.tx() as tx:
            row = tx.one("SELECT notification_email FROM profiles WHERE account_id = ?"
                         " AND email_alerts_enabled = 1 AND inbox_enabled = 1", (account_id,))
            if not row or not allowed(db, tx, account_id) or not valid_address(row["notification_email"]):
                return
        count = len(jobs)
        subject = f"Ghostless: {count} new Scout match{'es' if count != 1 else ''}"
        lines = [" ".join(f"{job['title']} at {job['company_name']}".split())[:160] for job in jobs]
        text = "\n".join([subject, "", *("- " + line for line in lines), "",
                          "Review these listings in your Ghostless inbox and confirm availability with the employer.",
                          os.environ["SAAS_PUBLIC_ORIGIN"].rstrip("/") + "/?workspace=inbox",
                          "", "To stop Scout digests, turn off email alerts in Workspace > Profile & data."])
        send(db.email, row["notification_email"], subject, text)
    except Exception as exc:  # The inbox has committed. Never retry the insert or expose recipient/provider details.
        logger.warning("Scout email failed; inbox items preserved (%s)", type(exc).__name__)
