"""Guest alerts: confirm each scope, then send at most two coalesced digests per address per day."""

from __future__ import annotations

import json
import logging
import secrets
import smtplib
from contextlib import closing
from datetime import timedelta
from html import escape
from typing import Literal

import httpx
from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import HTMLResponse
from pydantic import BaseModel, Field

from .. import scout, seo
from ..db import get_conn
from ..ghost_xray import _safe_http_url, parse_iso_datetime
from . import email
from .data import token_hash
from .routes import NO_STORE, RUNTIME, _json
from .storage import Database, iso_now, now

router = APIRouter()
logger = logging.getLogger(__name__)
_MAIL_ERRORS = (httpx.HTTPError, OSError, ValueError, smtplib.SMTPException)
_TTL = timedelta(hours=24)
_PENDING = "Check your email to confirm. If this alert is already active, no action is needed."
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
        return kind, companies[value.lower()]
    if (kind == "region" and value in seo.REGIONS) or (kind == "segment" and value == "internships"):
        return kind, value
    if kind == "query" and (not body.loc or body.loc in seo.REGIONS) and (not body.company or body.company.lower() in companies):
        query = " ".join(value.lower().split())
        if body.company or body.loc:
            return "search", json.dumps([query, body.company.lower(), body.loc])
        if query:
            return kind, query
    raise HTTPException(422, "Choose a company, region, search or internship alert first.")


def _describe(kind: str, value: str) -> str:
    if kind == "search":
        return " · ".join(filter(None, json.loads(value)))
    return value


def _used(tx, key: str, kind: str, since: str) -> int:
    return tx.one("SELECT COUNT(*) AS n FROM alert_deliveries WHERE email_hash=? AND kind=? AND sent_at>?",
                  (key, kind, since))["n"]


@router.post("/api/alerts/subscribe")
def subscribe(request: Request, body: Subscription):
    db = RUNTIME.db
    if not RUNTIME.ready or not db.email or not seo.get_seo_snapshot():
        raise HTTPException(503, "Email alerts are unavailable right now. Try the RSS feed instead.")
    if request.headers.get("origin") not in (None, db.public_origin, seo._public_base_url()):
        raise HTTPException(403, "Submit this form from Ghostless.")
    RUNTIME.throttle("subscribe", request.client.host if request.client else "unknown", 5)
    address = body.email.strip().lower()
    if not email.valid_address(address):
        raise HTTPException(422, "Enter a valid email address.")
    kind, value = _scope(body)
    key = token_hash(address)
    verify, unsub, alert_id = (secrets.token_urlsafe(32) for _ in range(3))
    stamp = iso_now()
    with db.tx() as tx:
        tx.lock_recipient(key)
        tx.run("DELETE FROM email_alerts WHERE email_hash=? AND verified_at IS NULL AND created_at<=?",
               (key, iso_now(-_TTL)))
        existing = tx.all("SELECT id,scope_type,scope_value,verified_at,created_at FROM email_alerts WHERE email_hash=?", (key,))
        prior = next((r for r in existing if (r["scope_type"], r["scope_value"]) == (kind, value)), None)
        if not prior and len(existing) >= 3:
            return _json({"detail": _CAP, "workspace": "/auth/login?next=/?workspace=scouts"}, 409)
        if _used(tx, key, "verify", iso_now(-timedelta(minutes=15))) >= 3:
            return _json({"detail": "Please wait 15 minutes before requesting another alert."}, 429)
        tx.run("INSERT INTO alert_deliveries VALUES (?,?,'verify',?)", (token_hash(verify), key, stamp))
        if prior:
            if prior["verified_at"] or prior["created_at"] > iso_now(-timedelta(minutes=5)):
                return _json({"detail": _PENDING}, 202)
            tx.run("DELETE FROM email_alerts WHERE id=?", (prior["id"],))
        tx.run("INSERT INTO email_alerts(id,email,email_hash,scope_type,scope_value,verify_token_hash,unsub_token_hash,created_at)"
               " VALUES (?,?,?,?,?,?,?,?)", (alert_id, address, key, kind, value, token_hash(verify), token_hash(unsub), stamp))
    base = seo._public_base_url()
    stop = f"{base}/alerts/unsubscribe/{unsub}"
    text = (f"Confirm your Ghostless alert for {_describe(kind, value)} within 24 hours:\n"
            f"{base}/alerts/confirm/{verify}\n\nOnly roles posted within 72 hours. At most two digests a day.\n"
            f"Didn’t request this? Ignore this email or cancel the request:\n{stop}")
    try:
        email.send(db.email, address, "Confirm your Ghostless job alert", text, unsubscribe=stop)
    except _MAIL_ERRORS as exc:
        logger.warning("Alert confirmation failed (%s)", type(exc).__name__)
        with db.tx() as tx:
            tx.run("DELETE FROM email_alerts WHERE id=? AND verified_at IS NULL", (alert_id,))
        raise HTTPException(502, "The provider did not accept the email. Please try again later.") from exc
    RUNTIME.record_event("alert_subscribes")
    return _json({"detail": _PENDING}, 202)


def _fresh_jobs() -> list[dict]:
    moment = now()
    jobs = []
    with closing(get_conn()) as conn:
        for row in conn.execute("""
            SELECT j.job_hash,j.company_name,j.title,j.location,j.region,j.work_mode,j.url,
                   j.first_published_at,j.department,j.description_snippet,c.domain,c.slug,
                   j.last_seen_at,c.health_ok AS source_health_ok,c.last_checked_at AS source_last_checked_at
            FROM jobs j JOIN companies c ON c.name=j.company_name
            WHERE j.status='NEW' AND j.is_synthetic=0 AND j.date_known=1 AND j.freshness_tier IN ('FRESH','ACTIVE')
              AND j.days_open<=3 AND c.health_ok=1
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
        return bool(seo.STUDENT_ROLE.search(job["title"]))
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
    return all(term in job["text"] or term in {"bangalore", "bengaluru"} and
               any(city in job["text"] for city in ("bangalore", "bengaluru")) for term in query.split())


def _deliver(db: Database, key: str, jobs: list[dict], *, initial: str = "") -> bool:
    if not jobs or not db.email:
        return False
    stamp, unsub = iso_now(), secrets.token_urlsafe(32)
    with db.tx() as tx:
        tx.lock_recipient(key)
        if _used(tx, key, "digest", iso_now(-timedelta(days=1))) >= 2:
            return False
        alerts = tx.all("SELECT * FROM email_alerts WHERE email_hash=? AND verified_at IS NOT NULL", (key,))
        if initial:
            alerts = [a for a in alerts if a["id"] == initial]
        if not alerts:
            return False
        seen = {row["job_hash"] for row in tx.all(
            "SELECT job_hash FROM email_alert_sent s JOIN email_alerts a ON a.id=s.alert_id WHERE a.email_hash=?", (key,))}
        selected = []
        matched_ids = set()
        for job in jobs:
            if job["job_hash"] in seen:
                continue
            matching = [a for a in alerts if _matches(a, job)]
            if not matching:
                continue
            for alert in matching:
                tx.run("INSERT INTO email_alert_sent VALUES (?,?,?)", (alert["id"], job["job_hash"], stamp))
                matched_ids.add(alert["id"])
            selected.append(job)
            if len(selected) == (3 if initial else 10):
                break
        if not selected:
            return False
        for alert_id in matched_ids:
            tx.run("UPDATE email_alerts SET last_sent_at=? WHERE id=?", (stamp, alert_id))
        tx.run("INSERT INTO alert_deliveries VALUES (?,?,'digest',?)", (token_hash(unsub), key, stamp))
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
    try:
        email.send(db.email, alerts[0]["email"], "Fresh Ghostless job matches", "\n".join(lines), unsubscribe=stop)
    except _MAIL_ERRORS as exc:
        logger.warning("Guest digest failed; releasing matches for retry (%s)", type(exc).__name__)
        with db.tx() as tx:
            tx.lock_recipient(key)
            tx.run("DELETE FROM alert_deliveries WHERE token_hash=?", (token_hash(unsub),))
            for alert in alerts:
                tx.run("DELETE FROM email_alert_sent WHERE alert_id=? AND sent_at=?", (alert["id"], stamp))
                tx.run("UPDATE email_alerts SET last_sent_at=? WHERE id=? AND last_sent_at=?",
                       (alert["last_sent_at"], alert["id"], stamp))
        return False
    return True


def dispatch(db: Database) -> None:
    if not db.email:
        return
    with db.tx() as tx:
        tx.run("DELETE FROM email_alerts WHERE verified_at IS NULL AND created_at<=?", (iso_now(-_TTL),))
        tx.run("DELETE FROM alert_deliveries WHERE (kind='verify' AND sent_at<=?) OR sent_at<=?",
               (iso_now(-_TTL), iso_now(-timedelta(days=30))))
        tx.run("DELETE FROM email_alert_sent WHERE sent_at<=?", (iso_now(-timedelta(days=7)),))
        recipients = tx.all("SELECT DISTINCT email_hash FROM email_alerts WHERE verified_at IS NOT NULL")
    if recipients:
        jobs = _fresh_jobs()
        for recipient in recipients:
            _deliver(db, recipient["email_hash"], jobs)


def _page(title: str, message: str, status: int = 200) -> HTMLResponse:
    body = (f"<p>{escape(message)}</p>" '<div class="cta"><a class="action primary" href="/">Explore openings</a>'
            '<a href="/companies">Add another alert</a><a href="/report">Share the public report</a></div>')
    return HTMLResponse(seo.public_page("/", title, message, body, noindex=True), status, headers=NO_STORE)


@router.get("/alerts/confirm/{token}")
def confirm(token: str):
    db = RUNTIME.db
    if not db or not db.email:
        return _page("Alerts unavailable", "Please try again later.", 503)
    with db.tx() as tx:
        pending = tx.one("SELECT email_hash FROM email_alerts WHERE verify_token_hash=?", (token_hash(token),))
        if not pending:
            return _page("Link unavailable", "This confirmation link has expired or was already used.", 410)
        tx.lock_recipient(pending["email_hash"])
        row = tx.one("UPDATE email_alerts SET verified_at=?,verify_token_hash=NULL"
                     " WHERE verify_token_hash=? AND verified_at IS NULL AND created_at>?"
                     " RETURNING id,email_hash", (iso_now(), token_hash(token), iso_now(-_TTL)))
    if not row:
        return _page("Link unavailable", "This confirmation link has expired or was already used.", 410)
    sent = _deliver(db, row["email_hash"], _fresh_jobs(), initial=row["id"])
    return _page("Alert confirmed", "Your first matches are on their way." if sent else
                 "We’ll check for fresh matches in the background. Unsubscribe from any alert email.")


@router.get("/alerts/unsubscribe/{token}")
@router.post("/alerts/unsubscribe/{token}")
def unsubscribe(token: str):
    db = RUNTIME.db
    if not db:
        return _page("Alerts unavailable", "Please try again later.", 503)
    digest = token_hash(token)
    with db.tx() as tx:
        alert = tx.one("SELECT email_hash FROM email_alerts WHERE unsub_token_hash=?", (digest,))
        delivery = tx.one("SELECT email_hash,sent_at FROM alert_deliveries WHERE token_hash=? AND kind='digest'", (digest,))
        if alert or delivery:
            tx.lock_recipient((alert or delivery)["email_hash"])
            if alert:
                tx.run("DELETE FROM email_alerts WHERE unsub_token_hash=?", (digest,))
            else:
                tx.run("DELETE FROM email_alerts WHERE email_hash=? AND verified_at<=?",
                       (delivery["email_hash"], delivery["sent_at"]))
    if not alert and not delivery:
        return _page("Link unavailable", "This alert link is invalid or already removed.", 410)
    return _page("Unsubscribed", "These guest alerts have been removed. Workspace preferences are unchanged.")
