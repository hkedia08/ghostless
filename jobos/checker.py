"""Resolve public job identifiers against fixed ATS APIs, never against submitted URLs."""

from __future__ import annotations

import json
import logging
import re
import threading
import time
from collections import OrderedDict
from dataclasses import asdict, dataclass, replace
from datetime import UTC, datetime
from functools import lru_cache
from html import escape
from urllib.parse import parse_qs, urlsplit

import httpx
from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from pydantic import BaseModel, Field

from . import analytics, cards, history, saas, seo
from .db import utc_now
from .ghost_xray import GHOST_AGE_THRESHOLD_DAYS, compute_ghost_xray, parse_iso_datetime, validate_ats_url
from .http_policy import career_host, client_ip, require_origin
from .live_index import MAX_BOARD_BYTES, load_public_catalog

router = APIRouter()
logger = logging.getLogger(__name__)
_APIS = {
    "greenhouse": "https://boards-api.greenhouse.io/v1/boards/{slug}/jobs/{job_id}",
    "lever": "https://api.lever.co/v0/postings/{slug}/{job_id}",
    "smartrecruiters": "https://api.smartrecruiters.com/v1/companies/{slug}/postings/{job_id}",
    "ashby": "https://api.ashbyhq.com/posting-api/job-board/{slug}",
}
_HOSTS = {"boards.greenhouse.io": "greenhouse", "job-boards.greenhouse.io": "greenhouse",
          "jobs.lever.co": "lever", "jobs.ashbyhq.com": "ashby", "jobs.smartrecruiters.com": "smartrecruiters"}
_LISTINGS = {
    "greenhouse": "https://job-boards.greenhouse.io/{slug}/jobs/{job_id}",
    "ashby": "https://jobs.ashbyhq.com/{slug}/{job_id}",
    "lever": "https://jobs.lever.co/{slug}/{job_id}",
    "smartrecruiters": "https://jobs.smartrecruiters.com/{slug}/{job_id}",
}
_UUID = re.compile(r"[a-fA-F0-9]{8}-(?:[a-fA-F0-9]{4}-){3}[a-fA-F0-9]{12}")
_NUMERIC = re.compile(r"[0-9]{1,30}")
_SLUG = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,79}")
_INVALID = ("This isn’t a supported job link. On LinkedIn, Indeed, Workday or the company site, click Apply. "
            "If it opens Greenhouse, Lever, Ashby or SmartRecruiters, copy that HTTPS job link here.")
MAX_DISCOVERED_BOARDS = 5000
_NOT_FOUND = ("The ATS did not return this listing. Search the employer’s careers site for the job ID. "
              "This does not prove the role closed.")


@lru_cache(maxsize=1)
def _catalog():
    return {(b["ats_type"], b["slug"].lower()): b for b in load_public_catalog()}


def _identifier(ats: str, slug: str, job_id: str) -> tuple[str, str, str]:
    pattern = _UUID if ats in ("ashby", "lever") else _NUMERIC
    if ats not in _APIS or not _SLUG.fullmatch(slug) or not pattern.fullmatch(job_id):
        raise ValueError(_INVALID)
    board = _catalog().get((ats, slug.lower()))
    return ats, board["slug"] if board else slug, job_id.lower()


def parse_job_url(value: str, *, greenhouse_links=None) -> tuple[str, str, str]:
    if not value or len(value) > 2048 or re.search(r'[\s\\<>"\x00-\x1f\x7f]', value):
        raise ValueError(_INVALID)
    parts = urlsplit(value)
    if parts.scheme != "https" or not parts.hostname or parts.netloc.lower() != parts.hostname:
        raise ValueError(_INVALID)
    ats = _HOSTS.get(parts.hostname)
    path = parts.path.removesuffix("/").split("/")
    if ats == "greenhouse" and len(path) == 4 and path[2] == "jobs":
        return _identifier(ats, path[1], path[3])
    if ats in ("lever", "ashby", "smartrecruiters") and len(path) == 3:
        job_id = path[2]
        if ats == "smartrecruiters":
            job_id = job_id.partition("-")[0] if re.fullmatch(r"[0-9]+-[A-Za-z0-9-]+", job_id) else job_id
        return _identifier(ats, path[1], job_id)
    ids = parse_qs(parts.query, keep_blank_values=True).get("gh_jid", [])
    if not ats and len(ids) == 1:
        if greenhouse_links is None:
            snap = seo.get_seo_snapshot()
            greenhouse_links = snap.greenhouse_links if snap else {}
        slug = greenhouse_links.get((parts.hostname, ids[0]))
        if slug and ("greenhouse", slug.lower()) in _catalog():
            return _identifier("greenhouse", slug, ids[0])
        for (kind, _), board in _catalog().items():
            if kind == "greenhouse" and parts.hostname == urlsplit(board.get("career_url") or "").hostname:
                return _identifier(kind, board["slug"], ids[0])
    raise ValueError(_INVALID)


@dataclass(frozen=True)
class Observation:
    first_seen_at: str
    observed_days: int
    lineage_first_seen_at: str | None
    reappearance_count: int
    lineage_repost_count: int
    updated_at_changes: int
    company_median_close_days: float | None
    company_closed_90d_count: int | None

    def summary(self) -> str:
        subject = "Matching title and location" if self.lineage_first_seen_at else "This ID"
        text = f"{subject} first seen {self.observed_days}d ago"
        if self.reappearance_count:
            text += f" · Same ID reappeared {self.reappearance_count}×"
        if self.lineage_repost_count:
            text += f" · Relisted {self.lineage_repost_count}× (possible matches)"
        return text


@dataclass(frozen=True)
class Verdict:
    ats: str
    slug: str
    job_id: str
    path: str
    company: str
    title: str
    published: str
    updated: str
    days_open: int | None
    tier: str
    verdict: str
    checked_at: str
    history: Observation | None = None


def _date(value) -> str:
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        value = datetime.fromtimestamp(value / 1000, UTC).isoformat()
    dt = parse_iso_datetime(value) if isinstance(value, str) else None
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ") if dt and dt <= datetime.now(UTC) else ""


def _verdict(ats: str, slug: str, job_id: str, item: dict) -> Verdict:
    title_key, first, last = {
        "greenhouse": ("title", "first_published", "updated_at"),
        "lever": ("text", "createdAt", "updatedAt"),
        "ashby": ("title", "publishedAt", "updatedAt"),
        "smartrecruiters": ("name", "releasedDate", "updatedDate"),
    }[ats]
    title = item.get(title_key)
    if not isinstance(title, str) or not title.strip() or str(item.get("id")).lower() != job_id:
        raise ValueError("Invalid ATS listing")
    published, updated = _date(item.get(first)), _date(item.get(last))
    signal = compute_ghost_xray(published, updated, None)
    tier, days = signal["freshness_tier"], signal["days_open"]
    if days is None:
        label = "Age unknown"
    elif not published:
        label = f"Updated {days}d ago · publication unknown"
    elif days > GHOST_AGE_THRESHOLD_DAYS:
        label = f"Open {days:,} days"
    elif tier == "GHOST":
        label = f"Refreshed +{signal['repost_gap_days']}d after publish"
    else:
        label = f"{tier} · {days}d"
    company = _catalog().get((ats, slug.lower()), {}).get("name", slug)
    return Verdict(ats, slug, job_id, f"/check/{ats}/{slug}/{job_id}", company, " ".join(title.split())[:240],
                   published, updated, days if published else None, tier if published else "UNKNOWN", label, utc_now())


def _fetch(url: str) -> dict:
    with httpx.Client(timeout=8, trust_env=False, follow_redirects=False) as client:
        with client.stream("GET", validate_ats_url(url), headers={"Accept-Encoding": "identity"}) as resp:
            if resp.status_code in (404, 410):
                raise HTTPException(404, _NOT_FOUND)
            resp.raise_for_status()
            if int(resp.headers.get("content-length", "0")) > MAX_BOARD_BYTES:
                raise ValueError("ATS response too large")
            body = bytearray()
            for chunk in resp.iter_bytes(chunk_size=65536):
                if len(body) + len(chunk) > MAX_BOARD_BYTES or resp.num_bytes_downloaded > MAX_BOARD_BYTES:
                    raise ValueError("ATS response too large")
                body.extend(chunk)
    data = json.loads(body)
    if not isinstance(data, dict):
        raise ValueError("Invalid ATS response")
    return data


# Cache only successful public evidence. History and per-request permissions stay outside.
_cache: OrderedDict[tuple[str, str, str], tuple[float, Verdict]] = OrderedDict()
_CACHE_TTL = 600
_CACHE_LIMIT = 500
_lock = threading.Lock()
_fetch_locks = [threading.Lock() for _ in range(32)]


def lookup(ats: str, slug: str, job_id: str, request: Request, *, submitted: bool = False) -> Verdict:
    job = _lookup_ats(ats, slug, job_id, request, submitted=submitted)
    observation = history.lookup_job_history(job.ats, job.slug, job.job_id)
    return replace(job, history=Observation(**observation)) if observation else job


def _lookup_ats(ats: str, slug: str, job_id: str, request: Request, *, submitted: bool) -> Verdict:
    ip = client_ip(request)
    try:
        ats, slug, job_id = _identifier(ats, slug, job_id)
    except ValueError as exc:
        raise HTTPException(404, _INVALID) from exc
    key = (ats, slug.lower(), job_id)
    if _catalog().get(key[:2], {}).get("link_only"):
        raise HTTPException(422, "Careers link only. Automatic listing checks are unavailable for this employer.")
    # Coalesce simultaneous misses; Ashby returns a whole board for every ID.
    lane = key[:2] if ats == "ashby" else key
    with _fetch_locks[hash(lane) % len(_fetch_locks)]:
        with _lock:
            hit = _cache.get(key)
            if hit and hit[0] > time.monotonic():
                _cache.move_to_end(key)
                return hit[1]
        if not submitted:
            saas.RUNTIME.throttle("url_check", ip, 20)
        result = _fetch_verdicts(ats, slug, job_id)
        if job_id not in result:
            raise HTTPException(404, _NOT_FOUND)
        with _lock:
            expiry = time.monotonic() + _CACHE_TTL
            for identifier, verdict in result.items():
                entry = (ats, slug.lower(), identifier)
                _cache[entry] = (expiry, verdict)
                _cache.move_to_end(entry)
            _cache.move_to_end(key)
            while len(_cache) > _CACHE_LIMIT:
                _cache.popitem(last=False)
    if submitted:
        _record_discovery(ats, slug)
    return result[job_id]


def _fetch_verdicts(ats: str, slug: str, job_id: str) -> dict[str, Verdict]:
    url = _APIS[ats].format(slug=slug, job_id=job_id)
    try:
        data = _fetch(url)
        if ats == "ashby":
            jobs = data.get("jobs")
            if not isinstance(jobs, list):
                raise ValueError("Invalid Ashby jobs")
            result = {}
            for job in jobs:
                if isinstance(job, dict) and isinstance(job.get("id"), str) and _UUID.fullmatch(job["id"]):
                    key = job["id"].lower()
                    result[key] = _verdict(ats, slug, key, job)
        else:
            result = {job_id: _verdict(ats, slug, job_id, data)}
    except (httpx.HTTPError, ValueError, TypeError, OSError, OverflowError, RecursionError) as exc:
        logger.warning("Job date lookup unavailable (%s)", type(exc).__name__)
        raise HTTPException(502, "The ATS could not be checked. Please try again later.") from exc
    return result


def _record_discovery(ats: str, slug: str) -> None:
    db = saas.RUNTIME.db
    slug = slug.lower()
    if not db or not db.postgres or (ats, slug) in _catalog():
        return
    from psycopg import Error

    try:
        with db.tx() as tx:
            tx.run("SELECT pg_advisory_xact_lock(?)", (7262_0003,))
            if not tx.run("UPDATE discovered_boards SET check_count=check_count+1,last_seen_at=? WHERE ats=? AND slug=?",
                          (utc_now(), ats, slug)):
                tx.run("INSERT INTO discovered_boards(ats,slug,last_seen_at) SELECT ?,?,?"
                       " WHERE (SELECT COUNT(*) FROM discovered_boards) < ?", (ats, slug, utc_now(), MAX_DISCOVERED_BOARDS))
    except Error as exc:
        logger.warning("Could not record board discovery (%s)", type(exc).__name__)


class Submission(BaseModel):
    url: str = Field(max_length=2048)


@router.post("/api/check-url")
def check_url(request: Request, body: Submission):
    require_origin(request, saas.RUNTIME.config.public_origin if saas.RUNTIME.ready else "")
    saas.RUNTIME.throttle("url_check", client_ip(request), 20)
    try:
        ats, slug, job_id = parse_job_url(body.url.strip())
    except ValueError as exc:
        if not analytics.is_bot(request):
            analytics.buffer.record("check_url", "unsupported")
        raise HTTPException(422, _INVALID) from exc
    if not analytics.is_bot(request):
        analytics.buffer.record("check_url", ats)
    result = lookup(ats, slug, job_id, request, submitted=True)
    saas.RUNTIME.record_event("url_checks")
    return asdict(result)


@router.get("/check")
def landing(url: str | None = None):
    tip = ""
    if url is not None:
        try:
            parts = parse_job_url(url.strip())
        except ValueError:
            host = career_host(url.strip())
            if host == "myworkdayjobs.com" or host.endswith(".myworkdayjobs.com"):
                tip = seo.WORKDAY_CHECK_GUIDE
            else:
                tip = """<div class="check-guide"><strong>Find the official job link</strong>
                <ol><li>On the listing, click Apply / View job.</li>
                <li>If it opens Greenhouse, Lever, Ashby, or SmartRecruiters, paste that URL here.</li></ol> <a href="/companies">Browse the company directory ↗</a></div>"""
        else:
            return RedirectResponse("/check/" + "/".join(parts), status_code=302, headers={"Cache-Control": "no-store"})
    snap = seo.get_seo_snapshot()
    examples = snap.check_examples if snap else {}
    buttons = "".join(f'<a class="action" data-example="{escape(label)}" href="{path}">{escape(label)}</a>'
                      for label, path in examples.items())
    intro = "Try a real listing from the latest index:" if buttons else "Live examples will appear after the next successful refresh."
    content = f"""<p>Paste a Greenhouse, Lever, Ashby or SmartRecruiters posting. We look up the listing
        on the official ATS API, not the pasted page. Tracking parameters are not shared.</p>
        <form class="check-form" method="post"><div class="entry"><input type="url" required name="url" maxlength="2048"
        aria-label="Job URL" placeholder="https://boards.greenhouse.io/…"><button class="primary">Check real age</button></div>
        <div role="status">{tip}</div></form><p>{intro}</p><div class="cta">{buttons}</div>
        {seo.company_request_form()}
        <p>{seo.DISCLAIMER}</p>"""
    return HTMLResponse(seo.public_page("/check", "Check a job URL", "Check public ATS posting dates and updates.", content))


@lru_cache(maxsize=128)
def _png(result: Verdict, site: str) -> bytes:
    return cards.job_card(result, site)


@router.get("/check/{ats}/{slug}/{job_id}/card.png")
@router.get("/check/{ats}/{slug}/{job_id}")
def receipt(request: Request, ats: str, slug: str, job_id: str):
    image = request.url.path.endswith("/card.png")
    try:
        job = lookup(ats, slug, job_id, request)
    except HTTPException as exc:
        if image:
            raise
        recovery = ""
        board = _catalog().get((ats, slug.lower()))
        if board and exc.detail != _INVALID and career_host(board.get("career_url", "")):
            recovery = (f'<p>Job ID: {escape(job_id)} · <a href="{escape(board["career_url"])}" '
                        f'target="_blank" rel="noopener noreferrer nofollow">Search {escape(board["name"])} careers ↗</a></p>')
        title = "Listing not returned" if exc.detail == _NOT_FOUND else "Could not verify this link"
        return HTMLResponse(seo.public_page("/check", title, "Job date check unavailable",
                            f'<p>{escape(exc.detail)}</p>{recovery}<a href="/check">Check another link</a>', noindex=True),
                            status_code=exc.status_code, headers={"Cache-Control": "no-store", **(exc.headers or {})})
    known = (job.ats, job.slug.lower()) in _catalog()
    if image:
        png = _png(job, urlsplit(seo._public_base_url()).netloc)
        response = seo._cached(request, Response(png, media_type="image/png"), 1800)
        if not known:
            response.headers["X-Robots-Tag"] = "noindex, nofollow"
        return response
    label = f"{job.company} · {job.title}"
    summary = f"{label}: {job.verdict}. ATS date signals, not proof of fake jobs."
    markdown = f"**{job.verdict}** · {job.company} ({seo.PLATFORMS[ats]}). ATS date signals only."
    query = " ".join(job.title.split()[:4])[:100]
    alert = seo.alert_form("company", job.company, f"Get fresh ≤72h roles at {job.company}") if known else (
        seo.alert_form("query", query, f"This board isn’t indexed. Watch indexed boards for: {query}"))
    refreshed = job.tier == "GHOST" and job.days_open is not None and job.days_open <= GHOST_AGE_THRESHOLD_DAYS
    tone = {"FRESH": "fresh", "ACTIVE": "active", "AGING": "warn",
            "GHOST": "refreshed" if refreshed else "bad"}.get(job.tier, "neutral")
    stats = "".join([
        seo.stat("Employer posted", job.published[:10]),
        seo.stat("ATS update", job.updated[:10] if job.updated > job.published else ""),
        seo.stat("Age since posting (days)", str(job.days_open) if job.days_open is not None else "", tone),
        seo.stat("Last successful verification", job.checked_at[:16].replace("T", " ") + " UTC"),
    ])
    # Reconstruct from the validated identity, never a user-supplied redirect or arbitrary ATS field.
    official = _LISTINGS[job.ats].format(slug=job.slug, job_id=job.job_id)
    observed = ""
    if job.history:
        observed = f'<details class="history-note"><summary>{escape(job.history.summary())}</summary><p>'
        if job.history.lineage_repost_count:
            observed += "A different ID with a matching title and location left the feed. It may be a separate opening. "
        if job.history.updated_at_changes:
            observed += f"ATS timestamp advances of at least 24 hours: {job.history.updated_at_changes}. "
        observed += "Disappearance from a feed does not confirm a hire.</p></details>"
    body = f"""<span class="badge">{seo.PLATFORMS[job.ats]}</span>
        <h2 class="badge signal fx-{'refreshed' if refreshed else job.tier.lower()}">{escape(job.verdict)}</h2>
        <dl class="stats receipt-stats">{stats}</dl>
        {seo.receipt_timeline(job.published, job.updated, job.checked_at, job.history.first_seen_at if job.history else "")}
        {observed}
        <p>ATS date signals, not proof of fake jobs. A refresh can be an edit.
        Confirm availability with the employer.</p>
        <div class="cta"><a class="action primary" href="{escape(official)}" target="_blank" rel="noopener noreferrer nofollow"
        data-event="apply">Open Official Listing ↗</a>{seo.share_x(job.path, summary)}
        {seo._share_links(job.path, "Download PNG", markdown, "Copy Markdown")}
        <a href="/check">Check another link</a></div>{alert}"""
    response = seo._cached(request, HTMLResponse(seo.public_page(job.path, label, summary, body, noindex=not known)), 1800)
    if not known:
        response.headers["X-Robots-Tag"] = "noindex, nofollow"
    return response
