"""Resolve public job identifiers against fixed ATS APIs, never against submitted URLs."""

from __future__ import annotations

import json
import logging
import re
import threading
import time
from collections import OrderedDict
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from functools import lru_cache
from html import escape
from urllib.parse import parse_qs, urlsplit

import httpx
from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import HTMLResponse, Response
from pydantic import BaseModel, Field

from . import cards, saas, seo
from .db import utc_now
from .ghost_xray import GHOST_AGE_THRESHOLD_DAYS, compute_ghost_xray, parse_iso_datetime, validate_ats_url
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
_UUID = re.compile(r"[a-fA-F0-9]{8}-(?:[a-fA-F0-9]{4}-){3}[a-fA-F0-9]{12}")
_NUMERIC = re.compile(r"[0-9]{1,30}")
_SLUG = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,79}")
_INVALID = "Paste an HTTPS job link from Greenhouse, Lever, Ashby or SmartRecruiters."
_NOT_FOUND = "The ATS did not return this listing. Check the job link; this does not prove the role closed."


@lru_cache(maxsize=1)
def _catalog():
    return {(b["ats_type"], b["slug"].lower()): b for b in load_public_catalog()}


def _identifier(ats: str, slug: str, job_id: str) -> tuple[str, str, str]:
    pattern = _UUID if ats in ("ashby", "lever") else _NUMERIC
    if ats not in _APIS or not _SLUG.fullmatch(slug) or not pattern.fullmatch(job_id):
        raise ValueError(_INVALID)
    board = _catalog().get((ats, slug.lower()))
    return ats, board["slug"] if board else slug, job_id.lower()


def parse_job_url(value: str) -> tuple[str, str, str]:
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
        snap = seo.get_seo_snapshot()
        slug = snap.greenhouse_links.get((parts.hostname, ids[0])) if snap else None
        if slug and ("greenhouse", slug.lower()) in _catalog():
            return _identifier("greenhouse", slug, ids[0])
        for (kind, _), board in _catalog().items():
            if kind == "greenhouse" and parts.hostname == urlsplit(board.get("career_url") or "").hostname:
                return _identifier(kind, board["slug"], ids[0])
    raise ValueError(_INVALID)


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
    if not isinstance(title, str) or not title.strip() or str(item.get("id", job_id)).lower() != job_id:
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


# Ashby exposes a whole board. Retain only compact public evidence, not job descriptions.
_cache: OrderedDict[str, tuple[float, dict[str, Verdict]]] = OrderedDict()
_lock = threading.Lock()


def lookup(ats: str, slug: str, job_id: str, request: Request, *, submitted: bool = False) -> Verdict:
    try:
        ats, slug, job_id = _identifier(ats, slug, job_id)
    except ValueError as exc:
        raise HTTPException(404, _INVALID) from exc
    url = _APIS[ats].format(slug=slug, job_id=job_id)
    with _lock:
        hit = _cache.get(url)
        if hit and hit[0] > time.monotonic():
            _cache.move_to_end(url)
            if job_id not in hit[1]:
                raise HTTPException(404, _NOT_FOUND)
            return hit[1][job_id]
    if not submitted:
        saas.RUNTIME.throttle("url_check", request.client.host if request.client else "unknown", 20)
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
    with _lock:
        _cache[url] = (time.monotonic() + 900, result)
        _cache.move_to_end(url)
        while len(_cache) > 64:
            _cache.popitem(last=False)
    if job_id not in result:
        raise HTTPException(404, _NOT_FOUND)
    return result[job_id]


class Submission(BaseModel):
    url: str = Field(max_length=2048)


@router.post("/api/check-url")
def check_url(request: Request, body: Submission):
    saas.RUNTIME.throttle("url_check", request.client.host if request.client else "unknown", 20)
    try:
        ats, slug, job_id = parse_job_url(body.url.strip())
    except ValueError as exc:
        raise HTTPException(422, _INVALID) from exc
    result = lookup(ats, slug, job_id, request, submitted=True)
    db = saas.RUNTIME.db
    if db and db.postgres and (ats, slug.lower()) not in _catalog():
        from psycopg import Error
        try:
            with db.tx() as tx:
                tx.run("INSERT INTO discovered_boards(ats,slug,last_seen_at) VALUES (?,?,?)"
                       " ON CONFLICT(ats,slug) DO UPDATE SET check_count=discovered_boards.check_count+1,"
                       " last_seen_at=excluded.last_seen_at", (ats, slug, utc_now()))
        except Error as exc:
            logger.warning("Could not record board discovery (%s)", type(exc).__name__)
    saas.RUNTIME.record_event("url_checks")
    return asdict(result)


@router.get("/check")
def landing():
    examples = {}
    snap = seo.get_seo_snapshot()
    for c in snap.companies.values() if snap else ():
        for job in c.jobs:
            try:
                ats, _, _ = parse_job_url(job.url)
            except ValueError:
                continue
            examples.setdefault(ats, job.url)
            break
        if len(examples) == 3:
            break
    for ats, url in (("greenhouse", "https://boards.greenhouse.io/your-board/jobs/123456"),
                     ("lever", "https://jobs.lever.co/your-board/00000000-0000-0000-0000-000000000000"),
                     ("ashby", "https://jobs.ashbyhq.com/your-board/00000000-0000-0000-0000-000000000000")):
        if len(examples) < 3:
            examples.setdefault(ats, url)
    buttons = "".join(f'<button type="button" data-example="{escape(url)}">{seo.PLATFORMS[ats]}'
                      f' {"format" if "/your-board/" in url else "example"}</button>' for ats, url in examples.items())
    content = f"""<p>Paste a Greenhouse, Lever, Ashby or SmartRecruiters posting. We look up the listing
        on the official ATS API, not the pasted page. Tracking parameters are not shared.</p>
        <form class="check-form" method="post"><div class="entry"><input type="url" required name="url" maxlength="2048"
        aria-label="Job URL" placeholder="https://boards.greenhouse.io/…"><button class="primary">Check real age</button></div>
        <span role="status"></span></form><div class="cta">{buttons}</div>
        <p>Examples fill the box. Replace sample formats with a real listing before checking.</p>
        <p>{seo.DISCLAIMER}</p>"""
    return HTMLResponse(seo.public_page("/check", "Ghost-check any job URL", "Check public ATS posting dates and updates.", content))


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
        return HTMLResponse(seo.public_page("/check", "Listing unavailable", "Job date check unavailable",
                            f'<p>{escape(exc.detail)}</p><a href="/check">Check another link</a>', noindex=True),
                            status_code=exc.status_code, headers={"Cache-Control": "no-store", **(exc.headers or {})})
    if image:
        png = _png(job, urlsplit(seo._public_base_url()).netloc)
        return seo._cached(request, Response(png, media_type="image/png"), 1800)
    label = f"{job.company} · {job.title}"
    summary = f"{label}: {job.verdict}. ATS date signals, not proof of fake jobs."
    known = (job.ats, job.slug.lower()) in _catalog()
    markdown = f"**{job.verdict}** · {job.company} ({seo.PLATFORMS[ats]}). ATS date signals only."
    query = " ".join(job.title.split()[:4])[:100]
    alert = seo.alert_form("company", job.company, f"Get fresh ≤72h roles at {job.company}") if known else (
        seo.alert_form("query", query, f"This board isn’t indexed. Watch indexed boards for: {query}"))
    dates = [("First published", job.published[:10]), ("Last updated", job.updated[:10]),
             ("Days open", str(job.days_open) if job.days_open is not None else ""), ("Checked", job.checked_at[:10])]
    stats = "".join(f'<div class="stat"><dt>{name}</dt><dd>{value or "Unknown"}</dd></div>' for name, value in dates)
    body = f"""<span class="badge">{seo.PLATFORMS[job.ats]}</span>
        <h2 class="badge signal fx-{job.tier.lower()}">{escape(job.verdict)}</h2>
        <dl class="stats">{stats}</dl><p>ATS date signals, not proof of fake jobs. A refresh can be an edit.
        Confirm availability with the employer.</p>
        <div class="cta">{seo.share_x(job.path, summary)}
        {seo._share_links(job.path, "Download PNG", markdown, "Copy Markdown")}
        <a href="/check">Check another link</a></div>{alert}"""
    return seo._cached(request, HTMLResponse(seo.public_page(job.path, label, summary, body)), 1800)
