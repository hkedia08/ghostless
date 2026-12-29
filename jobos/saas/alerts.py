"""Guest alerts: confirm each scope, then send at most two coalesced digests per address per day."""

from __future__ import annotations

import json
import logging
import os
import re
import secrets
import smtplib
from contextlib import closing
from datetime import timedelta
from html import escape
from typing import Literal

import httpx
from fastapi import APIRouter, BackgroundTasks, HTTPException, Request
from fastapi.responses import HTMLResponse
from pydantic import BaseModel, Field

from .. import scout, seo
from ..db import get_conn
from ..ghost_xray import _safe_http_url, parse_iso_datetime
from ..http_policy import client_ip, require_origin
from ..scanner import is_tech_student, search_match, search_terms
from . import email
from .data import token_hash
from .routes import NO_STORE, RUNTIME, _json, _on_current_host
from .storage import Database, iso_now, now

router = APIRouter()
logger = logging.getLogger(__name__)
_MAIL_ERRORS = (httpx.HTTPError, OSError, ValueError, smtplib.SMTPException)
_TTL = timedelta(hours=24)
_PENDING = "Check your email to confirm. Existing alerts and addresses at the free limit need no action."
_CAP = "Three free alerts per address. Create a Workspace for more saved Scouts."


class Subscription(BaseModel):
    email: str = Field(max_length=254)
    scope_type: Literal["company", "region", "segment", "query"]
    scope_value: str = Field(max_length=160)
    freshness: Literal["fresh_72h"] = "fresh_72h"
    company: str = Field(default="", max_length=160)
    loc: str = Field(default="", max_length=16)


def _scope(body: Subscription) -> tuple[str, str]:
    kind, value = body.scope_type, body.scope_value.strip()
    if not value.isprintable() or not body.company.isprintable() or len(value.split()) > 10:
        raise HTTPException(422, "Choose a shorter, single-line alert.")
    snap = seo.get_seo_snapshot()
    companies = {c.name.lower(): c.name for c in snap.companies.values()} if snap else {}
    if kind == "company" and value.lower() in companies:
        if body.loc in seo.REGIONS:
            return "search", json.dumps(["", value.lower(), body.loc])
        return kind, companies[value.lower()]
    if (kind == "region" and value in seo.REGIONS) or (kind == "segment" and value == "internships"):
        return kind, value
    if kind == "query" and (not body.loc or body.loc in seo.REGIONS) and (not body.company or body.company.lower() in companies):
        if (not re.fullmatch(r"[A-Za-z0-9 +.#,/&-]{1,100}", body.scope_value) or not value
                or re.search(r"://|@|\b[a-z0-9-]+\.[a-z]{2,}\b", value, re.I)):
            raise HTTPException(422, "Use up to 100 characters of job keywords, without website or email addresses.")
        query = " ".join(value.lower().split())
        if body.company or body.loc:
            return "search", json.dumps([query, body.company.lower(), body.loc])
        if query:
            return kind, query
    raise HTTPException(422, "Choose a company, region, search or internship alert first.")


def _used(tx, key: str, kind: str, since: str) -> int:
    return tx.one("SELECT COUNT(*) AS n FROM alert_deliveries WHERE recipient_hash=? AND kind IN (?,?) AND sent_at>?",
                  (key, kind, "reserved" if kind == "verify" else kind, since))["n"]


def _global_limit(db: Database, tx) -> bool:
    if db.postgres:
        tx.run("SELECT pg_advisory_xact_lock(?)", (7262_0002,))
    for name, default, window in (("HOURLY", 60, timedelta(hours=1)), ("DAILY", 250, _TTL)):
        raw = os.getenv(f"SAAS_ALERT_GLOBAL_{name}_CAP", str(default))
        if not raw.isdecimal() or len(raw) > 9:
            raise HTTPException(503, "Alert delivery limits are misconfigured.")
        used = tx.one("SELECT COUNT(*) AS n FROM alert_deliveries WHERE kind IN ('verify','reserved') AND sent_at>?",
                      (iso_now(-window),))["n"]
        if used >= int(raw):
            return True
    return False


@router.post("/api/alerts/subscribe")
def subscribe(request: Request, body: Subscription, background: BackgroundTasks):
    db = RUNTIME.db
    if not RUNTIME.ready or not db.email or not seo.get_seo_snapshot():
        raise HTTPException(503, "Email alerts are unavailable right now. Try the RSS feed instead.")
    require_origin(request, db.public_origin)
    RUNTIME.throttle("subscribe", client_ip(request), 5)
    address = body.email.strip().lower()
    if not email.valid_address(address):
        raise HTTPException(422, "Enter a valid email address.")
    kind, value = _scope(body)
    key, recipient = token_hash(address), email.canonical_email_hash(address)
    verify, unsub, alert_id = (secrets.token_urlsafe(32) for _ in range(3))
    stamp = iso_now()
    with db.tx() as tx:
        tx.lock_recipient(recipient)
        if _used(tx, recipient, "verify", iso_now(-timedelta(minutes=15))) >= 3 or _global_limit(db, tx):
            return _json({"detail": _PENDING}, 202)
        tx.run("DELETE FROM email_alerts WHERE recipient_hash=? AND verified_at IS NULL AND created_at<=?",
               (recipient, iso_now(-_TTL)))
        existing = tx.all("SELECT id,email_hash,scope_type,scope_value,verified_at,created_at FROM email_alerts WHERE recipient_hash=?",
                          (recipient,))
        prior = next((r for r in existing if (r["email_hash"], r["scope_type"], r["scope_value"]) == (key, kind, value)), None)
        if sum(bool(r["verified_at"]) for r in existing) >= 3:
            return _json({"detail": _PENDING}, 202)
        if prior:
            if prior["verified_at"] or prior["created_at"] > iso_now(-timedelta(minutes=5)):
                return _json({"detail": _PENDING}, 202)
            tx.run("DELETE FROM email_alerts WHERE id=?", (prior["id"],))
        # Reserve both budgets atomically, but do not hold a database connection during delivery.
        tx.run("INSERT INTO alert_deliveries(token_hash,email_hash,kind,sent_at,recipient_hash) VALUES (?,?,'reserved',?,?)",
               (token_hash(verify), key, stamp, recipient))
        tx.run("INSERT INTO email_alerts(id,email,email_hash,scope_type,scope_value,verify_token_hash,unsub_token_hash,created_at,recipient_hash)"
               " VALUES (?,?,?,?,?,?,?,?,?)", (alert_id, address, key, kind, value, token_hash(verify), token_hash(unsub), stamp, recipient))
    background.add_task(_send_confirmation, db, alert_id, address, kind, value, verify, unsub)
    return _json({"detail": _PENDING}, 202)


def _send_confirmation(db: Database, alert_id: str, address: str, kind: str, value: str, verify: str, unsub: str) -> None:
    base = seo._public_base_url()
    stop = f"{base}/alerts/unsubscribe/{unsub}"
    description = "your custom search alert" if kind in {"search", "query"} else f"your alert for {value}"
    text = (f"Confirm {description} on Ghostless within 24 hours:\n"
            f"{base}/alerts/confirm/{verify}\n\nOnly roles posted within 72 hours. At most two digests a day.\n"
            f"Didn’t request this? Ignore this email or cancel the request:\n{stop}")
    try:
        email.send(db.email, address, "Confirm your Ghostless job alert", text, unsubscribe=stop)
    except _MAIL_ERRORS as exc:
        logger.warning("Alert confirmation failed (%s)", type(exc).__name__)
        with db.tx() as tx:
            tx.run("DELETE FROM email_alerts WHERE id=? AND verified_at IS NULL", (alert_id,))
            tx.run("DELETE FROM alert_deliveries WHERE token_hash=?", (token_hash(verify),))
        return
    with db.tx() as tx:
        tx.run("UPDATE alert_deliveries SET kind='verify' WHERE token_hash=?", (token_hash(verify),))
    RUNTIME.record_event("alert_subscribes")
    from .. import analytics
    analytics.buffer.record("alert_requested", kind)


def _fresh_jobs() -> list[dict]:
    moment = now()
    jobs = []
    with closing(get_conn()) as conn:
        for row in conn.execute("""
            SELECT j.job_hash,j.company_name,j.title,j.location,j.region,j.work_mode,j.url,
                   j.first_published_at,j.department,j.description_snippet,c.domain,c.slug,
                   j.last_seen_at,c.health_ok AS source_health_ok,c.last_checked_at AS source_last_checked_at
            FROM jobs j JOIN companies c ON c.name=j.company_name
            WHERE j.status='NEW' AND j.is_synthetic=0 AND j.inventory_visible=1
              AND j.date_known=1 AND j.freshness_tier IN ('FRESH','ACTIVE')
              AND j.days_open BETWEEN 0 AND 3 AND j.last_seen_at=c.last_checked_at
              AND c.health_ok=1 AND c.truncated=0 AND c.fail_streak=0
              AND c.check_status IN ('','complete')
            ORDER BY j.first_published_at DESC,j.fit_score DESC,j.job_hash
        """):
            published = parse_iso_datetime(row["first_published_at"])
            if not published or not moment - timedelta(hours=72) <= published <= moment or not _safe_http_url(row["url"]):
                continue
            job = dict(row)
            if not scout.source_verified(job, moment):
                continue
            job["hours"] = int((moment - published).total_seconds() // 3600)
            job["text"] = " ".join(row[k] or "" for k in ("title", "company_name", "location", "domain", "department")).lower()
            jobs.append(job)
    return jobs


def _matches(alert: dict, job: dict) -> bool:
    kind, value = alert["scope_type"], alert["scope_value"]
    if kind == "segment":
        return is_tech_student(job["title"])
    if kind == "company":
        return job["company_name"] == value
    query, company, loc = ("", "", value) if kind == "region" else (
        json.loads(value) if kind == "search" else (value, "", ""))
    if company and company != job["company_name"].lower():
        return False
    if loc and not seo.in_region(job, loc):
        return False
    if "," in query:
        # The local skills handoff uses an explicit comma-separated list of alternatives.
        text = job["text"] + " " + (job["description_snippet"] or "").lower()
        return any(term.strip() in text for term in query.split(",") if term.strip())
    return all(search_match(term, job["title"], job["company_name"], job["location"], job["domain"], job["department"])
               for term in search_terms(query))


def _verified(tx, key: str) -> list[dict]:
    return tx.all("SELECT * FROM email_alerts WHERE email_hash=? AND verified_at IS NOT NULL", (key,))


def _sent_jobs(tx, key: str) -> set[str]:
    return {row["job_hash"] for row in tx.all(
        "SELECT job_hash FROM email_alert_sent s JOIN email_alerts a ON a.id=s.alert_id WHERE a.email_hash=?", (key,))}


def _rejected(exc: Exception) -> bool:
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


def _deliver(db: Database, key: str, jobs: list[dict], *, initial: str = "", check_owner=None) -> bool:
    if not jobs or not db.email:
        return False
    unsub = secrets.token_urlsafe(32)
    claim = token_hash(unsub)
    with db.tx() as tx:
        row = tx.one("SELECT recipient_hash FROM email_alerts WHERE email_hash=? LIMIT 1", (key,))
        if not row:
            return False
        recipient = row["recipient_hash"]
        tx.lock_recipient(recipient)
        if _used(tx, recipient, "digest", iso_now(-_TTL)) >= 2:
            return False
        alerts = _verified(tx, key)
        if initial:
            alerts = [a for a in alerts if a["id"] == initial]
        if not alerts:
            return False
        seen = _sent_jobs(tx, key)
        selected = []
        matches: dict[str, list[str]] = {}
        for job in jobs:
            if job["job_hash"] in seen:
                continue
            matching = [a for a in alerts if _matches(a, job)]
            if not matching:
                continue
            for alert in matching:
                matches.setdefault(alert["id"], []).append(job["job_hash"])
            seen.add(job["job_hash"])
            selected.append(job)
            if len(selected) == (3 if initial else 10):
                break
        if not selected:
            return False
        alerts = [a for a in alerts if a["id"] in matches]
        # A new writer can supersede an unfinished draft immediately. Persist only
        # hashes and a timestamp, not the message, quota charge or sent marks.
        tx.run("DELETE FROM alert_deliveries WHERE email_hash=? AND kind='digest_pending'", (key,))
        tx.run("INSERT INTO alert_deliveries(token_hash,email_hash,kind,sent_at,recipient_hash) VALUES (?,?,'digest_pending',?,?)",
               (claim, key, iso_now(), recipient))
    base = seo._public_base_url()
    stop = f"{base}/alerts/unsubscribe/{unsub}"
    lines = ["New matches on Ghostless. Check availability on the employer’s site.", ""]
    for job in selected:
        label = " ".join(f"{job['title']} at {job['company_name']}".split())[:180]
        lines.extend([f"{label} · {job['hours']}h ago", job["url"], ""])
    slug = selected[0]["slug"]
    link = f"/companies/{slug}" if slug and len({j["company_name"] for j in selected}) == 1 else "/report"
    lines.extend(["Share this public listing-age report with a friend:", base + link, "",
                  "Stop all current guest alerts for this address:", stop])
    body = "\n".join(lines)
    if check_owner:
        check_owner()
    with db.tx() as tx:
        tx.lock_recipient(recipient)
        if tx.run("DELETE FROM alert_deliveries WHERE token_hash=? AND kind='digest_pending'", (claim,)) != 1:
            return False
        config = db.email
        if not config or _used(tx, recipient, "digest", iso_now(-_TTL)) >= 2:
            return False
        # Consent can be revoked, or a v7 writer can deliver while we prepare.
        current = _verified(tx, key)
        if any(a not in current for a in alerts) or not _sent_jobs(tx, key).isdisjoint(j["job_hash"] for j in selected):
            return False
        stamp = iso_now()
        for alert_id, hashes in matches.items():
            for job_hash in hashes:
                tx.run("INSERT INTO email_alert_sent VALUES (?,?,?)", (alert_id, job_hash, stamp))
            tx.run("UPDATE email_alerts SET last_sent_at=? WHERE id=?", (stamp, alert_id))
        tx.run("INSERT INTO alert_deliveries(token_hash,email_hash,kind,sent_at,recipient_hash) VALUES (?,?,'digest',?,?)",
               (claim, key, stamp, recipient))
    # From this commit on, a crash cannot be distinguished from provider acceptance.
    try:
        email.send(config, alerts[0]["email"], "Fresh Ghostless job matches", body, unsubscribe=stop)
    except _MAIL_ERRORS as exc:
        if not _rejected(exc):
            logger.warning("Guest digest delivery uncertain; not retrying (%s)", type(exc).__name__)
            return False
        logger.warning("Guest digest failed; releasing matches for retry (%s)", type(exc).__name__)
        with db.tx() as tx:
            tx.lock_recipient(recipient)
            if tx.run("DELETE FROM alert_deliveries WHERE token_hash=? AND kind='digest'", (claim,)) != 1:
                return False
            for alert in alerts:
                for job_hash in matches[alert["id"]]:
                    tx.run("DELETE FROM email_alert_sent WHERE alert_id=? AND job_hash=? AND sent_at=?",
                           (alert["id"], job_hash, stamp))
                tx.run("UPDATE email_alerts SET last_sent_at=? WHERE id=? AND last_sent_at=?"
                       " AND NOT EXISTS (SELECT 1 FROM email_alert_sent WHERE alert_id=? AND sent_at=?)",
                       (alert["last_sent_at"], alert["id"], stamp, alert["id"], stamp))
        return False
    return True


def dispatch(db: Database, *, check_owner=None) -> None:
    if not db.email:
        return
    with db.tx() as tx:
        tx.run("DELETE FROM email_alerts WHERE verified_at IS NULL AND created_at<=?", (iso_now(-_TTL),))
        tx.run("DELETE FROM alert_deliveries WHERE (kind IN ('verify','reserved','digest_pending') AND sent_at<=?) OR sent_at<=?",
               (iso_now(-_TTL), iso_now(-timedelta(days=30))))
        tx.run("DELETE FROM email_alert_sent WHERE sent_at<=?", (iso_now(-timedelta(days=7)),))
        recipients = tx.all("SELECT DISTINCT email_hash FROM email_alerts WHERE verified_at IS NOT NULL")
    if recipients:
        jobs = _fresh_jobs()
        for recipient in recipients:
            if check_owner:
                check_owner()
            _deliver(db, recipient["email_hash"], jobs, check_owner=check_owner)


def _page(title: str, message: str, status: int = 200, *, action: str = "", recovery: bool = False) -> HTMLResponse:
    body = (f"<p>{escape(message)}</p>" '<div class="cta"><a class="action primary" href="/">Explore openings</a>'
            '<a href="/companies">Add another alert</a><a href="/report">Share the public report</a></div>')
    if action:
        body = (f'<p>{escape(message)}</p><form method="post" action="{escape(action)}">'
                f'<button class="primary" type="submit">{escape(title)}</button></form>')
    elif recovery:
        body = (f'<p>{escape(message)}</p><div class="cta"><a class="action primary" '
                f'href="{escape(seo._public_base_url())}/" rel="noreferrer">Request a new alert</a></div>')
    # Form POSTs need an Origin header. Never send the token-bearing path as a referrer.
    headers = {**NO_STORE, "Referrer-Policy": "strict-origin" if action else "no-referrer"}
    return HTMLResponse(seo.public_page("/", title, message, body, noindex=True), status, headers=headers)


@router.get("/alerts/confirm/{token}")
@router.post("/alerts/confirm/{token}")
def confirm(token: str, request: Request):
    db = RUNTIME.db
    if not db or not db.email:
        return _page("Alerts unavailable", "Please try again later.", 503)
    if not _on_current_host(request, db.public_origin, allow_public=True):
        # Never forward a confirmation token across hosts or accept a retired Origin.
        return _page("Ghostless has moved", "This address cannot confirm alerts. Nothing was changed. "
                     "Repeat your search on the current site and choose Alerts. Wait at least five minutes "
                     "after your last request, then use the newest email.",
                     410 if request.method == "GET" else 403, recovery=True)
    if request.method == "POST":
        require_origin(request, db.public_origin)
    with db.tx(read_only=request.method == "GET") as tx:
        pending = tx.one("SELECT recipient_hash FROM email_alerts WHERE verify_token_hash=? AND created_at>?",
                         (token_hash(token), iso_now(-_TTL)))
        if not pending:
            return _page("Link unavailable", "This confirmation link has expired or was already used.", 410)
        if request.method == "GET":
            return _page("Confirm alert", "Confirm to receive fresh job matches by email.",
                         action=f"/alerts/confirm/{token}")
        tx.lock_recipient(pending["recipient_hash"])
        if tx.one("SELECT COUNT(*) AS n FROM email_alerts WHERE recipient_hash=? AND verified_at IS NOT NULL",
                  (pending["recipient_hash"],))["n"] >= 3:
            return _page("Alert limit reached", _CAP, 409)
        row = tx.one("UPDATE email_alerts SET verified_at=?,verify_token_hash=NULL"
                     " WHERE verify_token_hash=? AND verified_at IS NULL AND created_at>?"
                     " RETURNING id,email_hash,scope_type", (iso_now(), token_hash(token), iso_now(-_TTL)))
    if not row:
        return _page("Link unavailable", "This confirmation link has expired or was already used.", 410)
    from .. import analytics
    analytics.buffer.record("alert_confirmed", row["scope_type"])
    sent = _deliver(db, row["email_hash"], _fresh_jobs(), initial=row["id"])
    return _page("Alert confirmed", "Your first matches are on their way." if sent else
                 "We’ll check for fresh matches in the background. Unsubscribe from any alert email.")


@router.get("/alerts/unsubscribe/{token}")
@router.post("/alerts/unsubscribe/{token}")
def unsubscribe(token: str, request: Request):
    db = RUNTIME.db
    if not db:
        return _page("Alerts unavailable", "Please try again later.", 503)
    digest = token_hash(token)
    with db.tx(read_only=request.method == "GET") as tx:
        alert = tx.one("SELECT recipient_hash FROM email_alerts WHERE unsub_token_hash=?", (digest,))
        delivery = tx.one("SELECT email_hash,recipient_hash,sent_at FROM alert_deliveries WHERE token_hash=? AND kind='digest'", (digest,))
        if alert or delivery:
            if request.method == "GET":
                message = "Stop this guest alert." if alert else "Stop the guest alerts covered by this digest."
                return _page("Unsubscribe", message, action=f"/alerts/unsubscribe/{token}")
            tx.lock_recipient((alert or delivery)["recipient_hash"])
            if alert:
                tx.run("DELETE FROM email_alerts WHERE unsub_token_hash=?", (digest,))
            else:
                tx.run("DELETE FROM email_alerts WHERE email_hash=? AND verified_at<=?",
                       (delivery["email_hash"], delivery["sent_at"]))
    if not alert and not delivery:
        return _page("Link unavailable", "This alert link is invalid or already removed.", 410)
    return _page("Unsubscribed", "These guest alerts have been removed. Workspace preferences are unchanged.")
