"""Opt-in transactional mail. Guest and Scout digests share a per-role delivery limit, not consent."""

from __future__ import annotations

import base64
import hashlib
import hmac
import ipaddress
import json
import logging
import os
import re
import secrets
import smtplib
import ssl
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import timedelta
from email.message import EmailMessage
from email.utils import format_datetime
from itertools import islice
from urllib.parse import urlsplit

import httpx

from ..scout_ai import PlannerError, resolve_pinned
from . import billing
from .config import clean_url, is_loopback_host
from .storage import Database, Tx, iso_now, now

logger = logging.getLogger(__name__)
TEST_COOLDOWN = timedelta(minutes=5)
DIGEST_RETENTION = timedelta(days=7)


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


def canonical_email_hash(address: str) -> str:
    """Group delivery budgets, never identity or consent, across common mailbox aliases."""
    local, _, domain = address.strip().lower().partition("@")
    local = local.partition("+")[0]
    if domain in {"gmail.com", "googlemail.com"}:
        local, domain = local.replace(".", ""), "gmail.com"
    return hashlib.sha256(f"{local}@{domain}".encode()).hexdigest()


def _role_key(email_hash: str, job_hash: str) -> str:
    # Neither a mailbox nor a listing can be looked up on its own.
    return hashlib.sha256(f"{email_hash}:{job_hash}".encode()).hexdigest()


def expire_digest_roles(tx: Tx) -> None:
    tx.run("DELETE FROM digest_roles_v1 WHERE sent_at<=?", (iso_now(-DIGEST_RETENTION),))


def unsent_roles(tx: Tx, email_hash: str, jobs: Iterable[dict], *, limit: int | None = None) -> list[dict]:
    """Under the quota lock, filter only this verified address's roles before truncation."""
    cutoff = iso_now(-DIGEST_RETENTION)
    # Guest marks from older v7 writers are still authoritative during an upgrade.
    seen = {r["job_hash"] for r in tx.all(
        "SELECT s.job_hash FROM email_alert_sent s JOIN email_alerts a ON a.id=s.alert_id"
        " WHERE a.email_hash=? AND a.verified_at IS NOT NULL AND s.sent_at>?", (email_hash, cutoff))}
    candidates = (j for j in jobs if j.get("job_hash") not in seen)
    selected = []
    while batch := list(islice(candidates, limit or 250)):
        keys = {j["job_hash"]: _role_key(email_hash, j["job_hash"]) for j in batch if j.get("job_hash")}
        if keys:
            claimed = {r["role_key"] for r in tx.all(
                f"SELECT role_key FROM digest_roles_v1 WHERE role_key IN ({','.join('?' * len(keys))}) AND sent_at>?",
                (*keys.values(), cutoff))}
            seen.update(role for role, key in keys.items() if key in claimed)
        for job in batch:
            # Legacy direct callers may have only a label. Never deduplicate by title.
            role = job.get("job_hash")
            if role in seen:
                continue
            if role:
                seen.add(role)
            selected.append(job)
            if len(selected) == limit:
                return selected
    return selected


def reserve_roles(tx: Tx, email_hash: str, jobs: list[dict], stamp: str) -> list[str]:
    """Commit only the displayed roles together with the channel's existing attempt receipt."""
    keys = [_role_key(email_hash, j["job_hash"]) for j in jobs if j.get("job_hash")]
    if keys:
        expire_digest_roles(tx)
        tx.run("INSERT INTO digest_roles_v1(role_key,sent_at) VALUES " + ",".join(["(?,?)"] * len(keys)),
               [value for key in keys for value in (key, stamp)])
    return keys


def release_roles(tx: Tx, keys: list[str], stamp: str) -> None:
    if keys:
        tx.run(f"DELETE FROM digest_roles_v1 WHERE sent_at=? AND role_key IN ({','.join('?' * len(keys))})",
               (stamp, *keys))


def rejected(exc: Exception) -> bool:
    # An interrupted response (including an SMTP disconnect on QUIT) is not a rejection.
    if isinstance(exc, httpx.HTTPStatusError):
        return exc.response.is_client_error and exc.response.status_code not in (408, 409)
    if isinstance(exc, smtplib.SMTPDataError):
        # After sending the body, smtplib can report a truncated 250 as 25 or a malformed reply as -1.
        return 400 <= exc.smtp_code < 600
    return type(exc) is ValueError or isinstance(exc, (
        ConnectionRefusedError, httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout,
        smtplib.SMTPConnectError, smtplib.SMTPHeloError, smtplib.SMTPAuthenticationError,
        smtplib.SMTPNotSupportedError, smtplib.SMTPSenderRefused, smtplib.SMTPRecipientsRefused,
    ))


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
            fields = {name.strip().lower(): value.strip() for name, value in (
                pair.split("=", 1) for pair in os.getenv("ACS_EMAIL_CONNECTION_STRING", "").split(";") if pair.strip()
            )}
            host = clean_url(fields["endpoint"], allow_path=False)
            key = fields["accesskey"]
            if (not host or not re.fullmatch(r"https://[a-zA-Z0-9-]+(?:\.[a-zA-Z0-9-]+)?\.communication\.azure\.com", host)
                    or not base64.b64decode(key, validate=True)):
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
        try:
            address = ipaddress.ip_address(host)
        except ValueError:
            address = None
        if (not re.fullmatch(r"[A-Za-z0-9.-]+", host) or is_loopback_host(host.lower().rstrip("."))
                or (address and (not address.is_global or address.is_multicast))):
            bad.append("SMTP_HOST")
        if not re.fullmatch(r"[0-9]{1,5}", port) or not 1 <= int(port) <= 65535:
            bad.append("SMTP_PORT")
        if tls != "1":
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


def _public_ip(host: str, port: int) -> str:
    if is_loopback_host(host.lower().rstrip(".")):
        raise ValueError("Mail service must resolve to public addresses")
    try:
        return resolve_pinned(host, port)[0][1][0]
    except PlannerError:
        raise ValueError("Mail service address is unavailable or not public") from None


def _unsubscribe(origin: str) -> dict:
    return {"List-Unsubscribe": f"<{origin}/?workspace=profile>"} if origin else {}


def _acs(client: httpx.Client, cfg: Config, to: str, subject: str, text: str, headers: dict) -> httpx.Response:
    body = json.dumps({
        "senderAddress": cfg.sender, "recipients": {"to": [{"address": to}]},
        "content": {"subject": subject, "plainText": text},
        "userEngagementTrackingDisabled": True,
        "headers": headers,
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
    address = _public_ip(host, 443)
    target = httpx.URL(cfg.host + path).copy_with(host=address)
    return client.post(target, content=body, headers=headers, extensions={"sni_hostname": host})


def _smtp(cfg: Config, to: str, subject: str, text: str, headers: dict) -> None:
    message = EmailMessage()
    message["From"], message["To"], message["Subject"] = cfg.sender, to, subject
    for key, value in headers.items():
        message[key] = value
    message.set_content(text)
    address = _public_ip(cfg.host, cfg.port)
    if cfg.port == 465:
        smtp = smtplib.SMTP_SSL(timeout=4, context=ssl.create_default_context())
    else:
        smtp = smtplib.SMTP(timeout=4)
    # connect() uses the vetted IP; smtplib uses _host for TLS server name validation.
    smtp._host = cfg.host
    smtp.connect(address, cfg.port)
    with smtp:
        if cfg.tls and cfg.port != 465:
            smtp.starttls(context=ssl.create_default_context())
        smtp.login(cfg.username, cfg.key)
        smtp.send_message(message)


def send(cfg: Config, to: str, subject: str, text: str, *, origin: str = "", unsubscribe: str = "") -> None:
    if not valid_address(to):
        raise ValueError("Invalid recipient")
    headers = _unsubscribe(origin)
    if unsubscribe:
        headers = {"List-Unsubscribe": f"<{unsubscribe}>", "List-Unsubscribe-Post": "List-Unsubscribe=One-Click"}
    if cfg.provider == "smtp":
        _smtp(cfg, to, subject, text, headers)
        return
    with httpx.Client(timeout=4, trust_env=False, follow_redirects=False) as client:
        if cfg.provider == "acs":
            response = _acs(client, cfg, to, subject, text, headers)
        elif cfg.provider == "resend":
            response = client.post(
                "https://api.resend.com/emails", headers={"Authorization": f"Bearer {cfg.key}"},
                json={"from": cfg.sender, "to": [to], "subject": subject, "text": text,
                      **({"headers": headers} if headers else {})},
            )
        else:
            raise ValueError("Unsupported provider")
        response.raise_for_status()


def confirm_primary(db: Database, account_id: str, address: str, *, new_account: bool = False) -> None:
    """Pre-fill once; never replace a different address or restore one the user cleared."""
    if valid_address(address):
        with db.tx() as tx:
            if tx.lock_account(account_id):
                tx.run("UPDATE profiles SET notification_email=?, notification_email_verified_at=?, verification_key=NULL"
                       " WHERE account_id=? AND notification_email_verified_at IS NULL"
                       " AND (notification_email=? OR (?=1 AND version=1 AND notification_email=''))",
                       (address, iso_now(), account_id, address, int(new_account)))


def _proof(key: str, account_id: str, address: str, stamp: str) -> str:
    return hmac.new(key.encode(), f"{account_id}:{stamp}:{address}".encode(), "sha256").hexdigest()


def request_verification(db: Database, account_id: str) -> tuple[int, str]:
    with db.tx() as tx:
        if not db.public_origin or not tx.lock_account(account_id) or not allowed(db, tx, account_id):
            return 403, "Email is not available for this account."
        row = tx.one("SELECT notification_email, notification_email_verified_at, verification_sent_at"
                     " FROM profiles WHERE account_id=?", (account_id,))
        if not row or not valid_address(row["notification_email"]) or row["notification_email_verified_at"]:
            return 422, "Save an unverified address first."
        if row["verification_sent_at"] and row["verification_sent_at"] > iso_now(-TEST_COOLDOWN):
            return 429, "Wait five minutes before requesting another verification email."
        key, stamp, address = secrets.token_hex(32), iso_now(), row["notification_email"]
        tx.run("UPDATE profiles SET verification_key=?, verification_sent_at=? WHERE account_id=?",
               (key, stamp, account_id))
    token = _proof(key, account_id, address, stamp)
    try:
        send(db.email, address, "Confirm your Ghostless email",
             "Confirm your address in your signed-in browser within 30 minutes:\n"
             f"{db.public_origin}/?workspace=profile#verify={token}\n\n"
             "This does not enable alerts. If you did not request verification, ignore this message.")
    except (httpx.HTTPError, OSError, ValueError, smtplib.SMTPException) as exc:
        logger.warning("Verification email failed (%s)", type(exc).__name__)
        return 502, "Verification email unavailable. Try again in five minutes."
    return 200, "Open the verification link in your signed-in browser within 30 minutes."


def verify(db: Database, account_id: str, token: str) -> bool:
    with db.tx() as tx:
        if not tx.lock_account(account_id):
            return False
        row = tx.one("SELECT notification_email, verification_key, verification_sent_at FROM profiles"
                     " WHERE account_id=?", (account_id,))
        if not row or not row["verification_key"] or row["verification_sent_at"] < iso_now(-timedelta(minutes=30)):
            return False
        expected = _proof(row["verification_key"], account_id, row["notification_email"], row["verification_sent_at"])
        if not token.isascii() or not hmac.compare_digest(token, expected):
            return False
        tx.run("UPDATE profiles SET notification_email_verified_at=?, verification_key=NULL, version=version+1"
               " WHERE account_id=?", (iso_now(), account_id))
        return True


def send_test(db: Database, account_id: str) -> tuple[int, str]:
    with db.tx() as tx:
        if not tx.lock_account(account_id) or not allowed(db, tx, account_id):
            return 403, "Email is not available for this account."
        row = tx.one("SELECT notification_email, email_test_at, notification_email_verified_at"
                     " FROM profiles WHERE account_id = ?", (account_id,))
        if not row or not valid_address(row["notification_email"]):
            return 422, "Save a valid notification address first."
        if not row["notification_email_verified_at"]:
            return 403, "Verify your notification email before testing."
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


def digest(db: Database, account_id: str, jobs: list[dict], *, sender: Callable[..., None] | None = None) -> None:
    from .data import token_hash

    if not db.email or not db.public_origin or not jobs:
        return
    try:
        with db.tx() as tx:
            if not tx.lock_account(account_id):
                return
            row = tx.one("SELECT notification_email FROM profiles WHERE account_id = ?"
                         " AND notification_email_verified_at IS NOT NULL"
                         " AND email_alerts_enabled = 1 AND inbox_enabled = 1", (account_id,))
            if not row or not allowed(db, tx, account_id) or not valid_address(row["notification_email"]):
                return
            tx.run("DELETE FROM digest_deliveries WHERE account_id=? AND sent_at<=?",
                   (account_id, iso_now(-timedelta(days=1))))
            if tx.one("SELECT COUNT(*) AS n FROM digest_deliveries WHERE account_id=?", (account_id,))["n"] >= 10:
                return
            recipient = canonical_email_hash(row["notification_email"])
            tx.lock_recipient(recipient)
            # Match Guest's email_hash, not the broader alias group used for abuse limits.
            email_hash = token_hash(row["notification_email"].strip().lower())
            jobs = unsent_roles(tx, email_hash, jobs)
            if not jobs:
                return
            stamp = iso_now()
            keys = reserve_roles(tx, email_hash, jobs[:25], stamp)
            tx.run("INSERT INTO digest_deliveries VALUES (?, ?)", (account_id, stamp))
        count = len(jobs)
        subject = f"Ghostless: {count} new Scout match{'es' if count != 1 else ''}"
        lines = [" ".join(f"{job['title']} at {job['company_name']}".split())[:160] for job in jobs[:25]]
        text = "\n".join([subject, "", *("- " + line for line in lines), "",
                          "Review these listings in your Ghostless inbox and confirm availability with the employer.",
                          db.public_origin + "/?workspace=inbox",
                          "", "To stop Scout digests, turn off email alerts in Workspace > Profile & data:",
                          db.public_origin + "/?workspace=profile"])
        deliver = send if sender is None else sender
        try:
            deliver(db.email, row["notification_email"], subject, text, origin=db.public_origin)
        except (httpx.HTTPError, OSError, ValueError, smtplib.SMTPException) as exc:
            if keys and rejected(exc):
                # Keep Scout's attempt charge and inbox; a separately eligible guest alert can still run.
                with db.tx() as tx:
                    tx.lock_recipient(recipient)
                    release_roles(tx, keys, stamp)
            raise
    except Exception as exc:  # The inbox has committed. Never retry the insert or expose recipient/provider details.
        logger.warning("Scout email failed; inbox items preserved (%s)", type(exc).__name__)
