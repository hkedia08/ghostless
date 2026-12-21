"""Community requests for public ATS boards. Discovery never adds to the catalog automatically."""

import asyncio
import json
import re
from datetime import UTC, datetime, timedelta

import httpx
from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, Field

from . import analytics, checker, history, saas, scout_ai, seo
from .bootstrap import detect_ats_from_url, generate_slugs, norm_name
from .ghost_xray import compute_ghost_xray
from .http_policy import career_host, client_ip, require_origin, safe_pinned_request
from .saas.storage import Database, iso
from .scanner import parse_jobs_from_response

router = APIRouter()
MAX_COMPANY_REQUESTS = 5000
_PROVIDERS = {
    "greenhouse": "https://job-boards.greenhouse.io/",
    "ashby": "https://jobs.ashbyhq.com/",
    "lever": "https://jobs.lever.co/",
    "smartrecruiters": "https://jobs.smartrecruiters.com/",
}
_SLUG = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{1,63}")


class CompanyRequestSubmission(BaseModel):
    query: str = Field(min_length=2, max_length=300)
    career_url: str = Field(default="", max_length=500)


def _board(provider: str, slug: str) -> dict:
    url = _PROVIDERS[provider] + slug
    _, config = detect_ats_from_url(url)
    if not config or not _SLUG.fullmatch(slug):
        raise ValueError("Invalid board identifier")
    if provider == "smartrecruiters":
        config["url"] += "?limit=100"
    return config


def _submission(body: CompanyRequestSubmission):
    name = body.query.strip()
    url = body.career_url.strip() or (name if "://" in name else "")
    provider = slug = ""
    if url:
        host = career_host(url)
        if (not host or host.endswith((".local", ".internal", ".lan", ".home", ".arpa"))
                or re.search(r"(^|\.)(linkedin|indeed|google)\.com$", host)):
            raise HTTPException(422, "Enter a company name or a public HTTPS careers link.")
        try:
            parts = checker.parse_job_url(url)
        except ValueError:
            pass
        else:
            return {"status": "check_directly", "check_path": "/check/" + "/".join(parts)}
        kind, cfg = detect_ats_from_url(url)
        if kind in _PROVIDERS and cfg:
            provider, slug = kind, cfg["slug"]
            if not _SLUG.fullmatch(slug):
                raise HTTPException(422, "Invalid board name.")
        elif kind == "workday":
            board = next((b for (ats, _), b in checker._catalog().items()
                          if ats == "workday" and cfg and b["url"] == cfg["url"]), None)
            if not board:
                return {"status": "workday_detected", "message": "Only curated Workday boards are supported."}
            name = board["name"]
        if name == url:
            name = slug or re.sub(r"^(?:www|careers|jobs|apply)\.", "", host).split(".")[0]
    if (not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9 .&'_-]{1,79}", name) or not re.search("[a-zA-Z]", name)
            or re.search(r"\d{6}", name) or not norm_name(name)):
        raise HTTPException(422, "Enter a company name, not personal contact information.")
    snap = seo.get_seo_snapshot()
    for c in snap.companies.values() if snap else ():
        if (norm_name(c.name) == norm_name(name)
                or (not provider and snap.aliases.get(name.lower()) == c.slug)
                or (provider == c.ats_type and snap.aliases.get(slug.lower(), slug.lower()) == c.slug)):
            return dict(status="already_indexed", company_name=c.name, company_url="/companies/" + c.slug,
                        open_roles=c.total_open)
    candidates = [(provider, slug)] if provider else [
        (kind, candidate) for candidate in generate_slugs(name, url)[:2] if _SLUG.fullmatch(candidate)
        for kind in _PROVIDERS]
    if not candidates:
        raise HTTPException(422, "Enter a company name with at least two letters or numbers.")
    return name, candidates


def _vote(db: Database, request: Request, name: str, key: str):
    now = datetime.now(UTC)
    day = now.date().isoformat()
    with db.tx() as tx:
        visitor = analytics.vote_identity(tx, request, day)
        tx.advisory_lock(7262_0006)
        existing = tx.one("SELECT * FROM company_requests WHERE company_key=?", (key,))
        if not existing:
            if tx.one("SELECT COUNT(*) AS n FROM company_requests WHERE promoted_at IS NULL")["n"] >= MAX_COMPANY_REQUESTS:
                raise HTTPException(429, "Request queue is full. Try again later.")
            tx.run("INSERT INTO company_requests(company_key,display_name,first_requested_at,last_requested_at)"
                   " VALUES (?,?,?,?)", (key, name, iso(now), iso(now)))
        if tx.run("INSERT INTO company_request_votes VALUES (?,?,?) ON CONFLICT DO NOTHING", (key, day, visitor)):
            tx.run("UPDATE company_requests SET vote_count=vote_count+1,last_requested_at=? WHERE company_key=?",
                   (iso(now), key))
        row = tx.one("SELECT * FROM company_requests WHERE company_key=?", (key,))
        if row["last_probed_at"] and row["last_probed_at"] > iso(now - timedelta(hours=24)):
            return row
    return None


async def _probe(provider: str, slug: str, gate: asyncio.Semaphore):
    cfg = _board(provider, slug)
    try:
        async with gate:
            data = await safe_pinned_request(cfg["url"])
        jobs = parse_jobs_from_response(provider, cfg, data.decode("utf-8-sig"), 200, strict=True)
    except httpx.HTTPStatusError as exc:
        return None if exc.response.status_code in {404, 410} else "unavailable"
    except (httpx.HTTPError, ValueError, TimeoutError, scout_ai.PlannerError, RecursionError):
        return "unavailable"
    if not jobs:
        return None
    previews = []
    for job in jobs:
        try:
            identity = checker._identifier(provider, slug, job["external_job_id"])
        except ValueError:
            continue
        signal = compute_ghost_xray(job.get("first_published_at"), job.get("updated_at"), None)
        previews.append(dict(title=job["title"][:200], location=job["location"][:160],
                             days_open=signal["days_open"], freshness_tier=signal["freshness_tier"],
                             check_path="/check/" + "/".join(identity)))
    previews.sort(key=lambda p: (p["days_open"] is None, p["days_open"], p["check_path"]))
    return provider, slug, cfg["url"], len(jobs), previews[:5]


async def _discover(candidates: list, gate: asyncio.Semaphore):
    tasks = [asyncio.create_task(_probe(p, s, gate)) for p, s in candidates]
    unavailable = False
    try:
        for result in asyncio.as_completed(tasks, timeout=2.2):
            probe = await result
            if isinstance(probe, tuple):
                return probe
            unavailable |= probe == "unavailable"
    except TimeoutError:
        unavailable = True
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
    if unavailable:
        raise HTTPException(503, "Vote recorded. Board checks are temporarily unavailable.")
    return None


def _save_result(db, key, found):
    provider, slug, url, n, preview = found or ("", "", "", 0, [])
    with db.tx() as tx:
        tx.advisory_lock(7262_0006)
        tx.run("UPDATE company_requests SET probe_status=?,detected_ats=?,detected_slug=?,detected_api_url=?,"
               "detected_job_count=?,sample_job_id=?,preview_json=?,last_probed_at=? WHERE company_key=?",
               ("found" if found else "not_found", provider, slug, url, n,
                preview[0]["check_path"].rsplit("/", 1)[1] if preview else "", json.dumps(preview),
                iso(datetime.now(UTC)), key))
        return tx.one("SELECT * FROM company_requests WHERE company_key=?", (key,))


@router.post("/api/company-requests")
async def request_company(request: Request, body: CompanyRequestSubmission):
    require_origin(request, saas.RUNTIME.config.public_origin if saas.RUNTIME.ready else "")
    saas.RUNTIME.throttle("company_req", client_ip(request), 5)
    db = history.get_history_db()
    if not db:
        raise HTTPException(503, "Company requests are unavailable.")
    submission = _submission(body)
    if isinstance(submission, dict):
        result = submission
    else:
        name, candidates = submission
        key = norm_name(name)
        async with request.app.state.request_locks[hash(key) % 32]:
            row = await asyncio.to_thread(_vote, db, request, name, key)
            if row is None:
                found = await _discover(candidates, request.app.state.probe_gate)
                row = await asyncio.to_thread(_save_result, db, key, found)
        result = {k: row[k] for k in ("company_key", "display_name", "vote_count", "detected_ats",
                                       "detected_slug", "detected_job_count")}
        result.update(status=row["probe_status"], voted_today=True, live_preview=json.loads(row["preview_json"]))
    if not analytics.is_bot(request):
        analytics.buffer.record("company_request", result["status"])
    return {"ok": True, **result}


def ranked_requests(db: Database, top: int, *, export: bool = False):
    with db.read_tx() as tx:
        rows = tx.all("SELECT r.company_key,r.display_name,r.vote_count AS votes,r.probe_status,r.detected_ats,"
                      "r.detected_slug,r.detected_job_count,COALESCE(d.check_count,0) AS checks FROM company_requests r "
                      "LEFT JOIN discovered_boards d ON d.ats=r.detected_ats AND d.slug=LOWER(r.detected_slug) "
                      "WHERE r.promoted_at IS NULL AND r.probe_status='found' "
                      "ORDER BY r.vote_count+COALESCE(d.check_count,0) DESC,r.company_key LIMIT ?", (max(1, min(top, 500)),))
    if not export:
        return rows
    boards, seen = [], set()
    for row in rows:
        ats, slug = row["detected_ats"], row["detected_slug"]
        identity = ats, slug.lower()
        if identity in seen or identity in checker._catalog():
            continue
        seen.add(identity)
        boards.append(dict(name=row["display_name"], ats_type=ats, slug=slug, url=_board(ats, slug)["url"],
                           tier="Curated", domain="", career_url=_PROVIDERS[ats] + slug))
    return {"boards": boards}
