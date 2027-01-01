import asyncio
import csv
import io
import json
import logging
import os
import re
import secrets
import shutil
import sqlite3
import tempfile
import threading
import time
import uuid
import zlib
from functools import lru_cache
from contextlib import asynccontextmanager, closing, contextmanager
from datetime import datetime, UTC
from email.utils import format_datetime
from html import escape as html_escape
from pathlib import Path
from typing import Annotated
from urllib.parse import urlencode
from xml.sax.saxutils import escape as xml_escape

import anyio
from fastapi import Depends, FastAPI, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, JSONResponse, PlainTextResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from .applier import append_to_job_tracker, fill_ats_form, load_profile
from .bootstrap import (
    career_host,
    detect_ats_from_url,
    norm_name,
    probe_company,
    public_address,
    run_ats_discovery,
    sync_master_and_existing_feeds,
)
from .db import (
    ROOT_DIR,
    active_db_path,
    flush_events,
    get_conn,
    get_stats,
    init_db,
    reset_session_db_path,
    set_session_db_path,
    utc_now,
    visible_jobs_sql,
)
from .ghost_xray import _safe_http_url, parse_iso_datetime
from .health import assess as assess_health
from .http_policy import STATIC_DIR, asset_version, client_ip, require_origin, script_nonce, trusted_scripts
from .live_index import (
    FRESH_TIER_SQL,
    FRESH_WEEK_SQL,
    LIVE_INDEX_STATE,
    OBSERVED_SQL,
    RETAINED_SQL,
    UNCONFIRMED_RECENT_SQL,
    WINDOW_UNKNOWN_SQL,
    live_index_background_loop,
    query_ghost_index,
    initialize_public_index,
    unattempted_boards,
)
from .scanner import fetch_feed, listing_identity, make_job_hash, normalize_location, run_full_scan, score_job, search_terms
from . import __version__, admin_routes, analytics, cards, checker, company_requests, discovery, ext_api, history, inventory, saas, scout, scout_ai, seo
from .saas.billing import monthly_prices
from .seo import _public_base_url

UI_PATH = ROOT_DIR / "jobos" / "ui" / "index.html"
logger = logging.getLogger(__name__)
SCAN_STATE = {"running": False, "last_result": None, "error": None}

_DEMO_COOKIE = "ghostless_demo_sid"
_DEMO_SID_RE = re.compile(r"^[0-9a-f]{32}$")
_DEMO_MAX_SESSIONS = 128
_DEMO_LOCK = threading.Lock()

_ALLOWED_EVENT_MAP = {
    "search": "searches",
    "apply": "applies",
    "resume_match": "resume_matches",
    "rss_fetch": "rss_fetches",
    "ghost_report": "ghost_reports",
    "referral_click": "referral_clicks",
    "share_card": "share_card",
    "copy_summary": "copy_summary",
    **{name: name for name in ("filter_search", "scout_check", "saved_search", "signin_click",
                               "pricing_view", "checkout_click", "seo_landing_cta")},
}


def _is_live_index() -> bool:
    return os.environ.get("JOBOS_LIVE_INDEX") == "1"


def _is_demo() -> bool:
    return os.environ.get("JOBOS_DEMO") == "1" and not _is_live_index()


def _runtime_mode() -> str:
    if _is_live_index():
        return "live_index"
    if _is_demo():
        return "demo"
    return "local"


def _is_bot_request(request: Request) -> bool:
    return analytics.is_bot(request)


def _demo_sessions_dir() -> Path:
    base = os.environ.get("JOBOS_DEMO_SESSIONS_DIR", "").strip()
    return Path(base) if base else (Path(tempfile.gettempdir()) / "ghostless_demo_sessions")


def _demo_schema_current(path: Path) -> bool:
    if not path.is_file():
        return False
    try:
        with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as conn:
            # Compile the actual Openings projection without reading any visitor rows.
            conn.execute(f"SELECT {_JOB_COLUMNS} FROM jobs j JOIN companies c ON c.name=j.company_name LIMIT 0")
    except sqlite3.DatabaseError:
        return False
    return True


def _ensure_demo_template() -> Path:
    sdir = _demo_sessions_dir()
    sdir.mkdir(parents=True, exist_ok=True)
    tmpl = sdir / "_template.db"
    with _DEMO_LOCK:
        if _demo_schema_current(tmpl):
            return tmpl
        staging = sdir / f"_template_build_{uuid.uuid4().hex[:8]}.db"
        tok = set_session_db_path(staging)
        try:
            from .demo_seed import seed_demo_db

            seed_demo_db()
            with closing(get_conn()) as conn:
                conn.execute("PRAGMA wal_checkpoint(TRUNCATE);")
                conn.execute("PRAGMA journal_mode=DELETE;")
            staging.replace(tmpl)
        finally:
            reset_session_db_path(tok)
            for suffix in ("", "-wal", "-shm", "-journal"):
                Path(str(staging) + suffix).unlink(missing_ok=True)
    return tmpl


@lru_cache(maxsize=_DEMO_MAX_SESSIONS)
def _upgrade_demo_session(path: Path) -> None:
    # Returning visitors keep their own saved jobs and preferences across upgrades.
    with _DEMO_LOCK:
        if _demo_schema_current(path):
            return
        tok = set_session_db_path(path)
        try:
            init_db()
        finally:
            reset_session_db_path(tok)


def _resolve_demo_session(cookie_sid: str | None) -> tuple[str, Path, bool]:
    sdir = _demo_sessions_dir()
    is_new = not (cookie_sid and _DEMO_SID_RE.match(cookie_sid))
    sid = cookie_sid if not is_new else uuid.uuid4().hex
    db_file = sdir / f"{sid}.db"
    if not db_file.exists():
        tmpl = _ensure_demo_template()
        with _DEMO_LOCK:
            if not db_file.exists():
                shutil.copy2(tmpl, db_file)
                existing = sorted(
                    (p for p in sdir.glob("*.db") if not p.name.startswith("_template")),
                    key=lambda p: p.stat().st_mtime,
                )
                while len(existing) > _DEMO_MAX_SESSIONS:
                    old = existing.pop(0)
                    for suffix in ("", "-wal", "-shm"):
                        Path(str(old) + suffix).unlink(missing_ok=True)
                    old.with_suffix(".prefs.json").unlink(missing_ok=True)
    else:
        _upgrade_demo_session(db_file)
        try:
            db_file.touch()
        except OSError:
            pass
    return sid, db_file, is_new


async def _flush_counters():
    await inventory.blocking(flush_events)
    await inventory.blocking(saas.RUNTIME.flush_events)
    await inventory.blocking(analytics.buffer.flush)


async def _flush_loop():
    while True:
        await asyncio.sleep(20)
        await _flush_counters()


@asynccontextmanager
async def _lifespan(_app: FastAPI):
    # Startup can fail after either pool opens, before the background tasks exist.
    try:
        async with _running_app(_app):
            yield
    finally:
        try:
            analytics.start(None)
        finally:
            try:
                await inventory.blocking(history.close_history_db)
            finally:
                await inventory.blocking(saas.close_runtime)


@asynccontextmanager
async def _running_app(_app: FastAPI):
    _public_base_url()
    await asyncio.to_thread(init_db)
    await inventory.blocking(saas.init_runtime)
    _cached_metrics.cache_clear()
    _cached_jobs.cache_clear()
    _ready.cache_clear()
    _app.state.export_lanes = {"free": anyio.CapacityLimiter(2), "pro": anyio.CapacityLimiter(4)}
    _app.state.probe_gate = asyncio.Semaphore(4)
    _app.state.ext_limiter = ext_api.SlidingWindowLimiter()
    _app.state.request_locks = [asyncio.Lock() for _ in range(32)]
    scheduler_task = None
    inbox_task = None
    db = None if _is_demo() else await inventory.blocking(history.open_history_db, saas.RUNTIME.db)
    await inventory.blocking(analytics.start, db)
    if _is_live_index():
        await asyncio.to_thread(initialize_public_index)
        LIVE_INDEX_STATE["inventory"] = {"revision": 0, "last_successful_check_at": None, "synchronized": False}
        age = await inventory.blocking(inventory.follow, db, startup=True) if db else None
        LIVE_INDEX_STATE.update(hydrated_from_history=age is not None, hydrated_at=utc_now() if age is not None else None)
        # Keep only the warmup decision across the lifespan yield, not the startup index.
        warming = age is None and not (await asyncio.to_thread(seo.rebuild_seo_snapshot)).total_jobs
        if os.environ.get("JOBOS_DISABLE_SCHEDULER") != "1" and (os.getenv("SAAS_ENABLED", "").strip() != "1" or saas.RUNTIME.ready):
            interval_h = float(os.environ.get("JOBOS_REFRESH_HOURS", "6") or "6")
            # The initial delay is part of warmup, not a cacheable empty crawl.
            LIVE_INDEX_STATE["running"] = warming
            missing = unattempted_boards() if age is not None else frozenset()
            scheduler_task = asyncio.create_task(live_index_background_loop(
                interval_hours=interval_h, snapshot_age=age, missing_boards=missing))
        elif db and (db is saas.RUNTIME.db or os.getenv("GHOSTLESS_HISTORY_DATABASE_URL") or os.getenv("DATABASE_URL")):
            scheduler_task = asyncio.create_task(inventory.reader_loop(db))
    elif _is_demo():
        _upgrade_demo_session.cache_clear()
        _ensure_demo_template()
        from .demo_seed import seed_demo_db

        conn = get_conn()
        has_jobs = conn.execute("SELECT COUNT(*) FROM jobs").fetchone()[0]
        conn.close()
        if has_jobs == 0:
            seed_demo_db()
    else:
        if os.environ.get("JOBOS_DISABLE_SCHEDULER") != "1":
            scheduler_task = asyncio.create_task(_daily_scheduler_loop())
    if not _is_live_index() and os.environ.get("JOBOS_DISABLE_SCHEDULER") != "1":
        inbox_task = saas.start_background(LIVE_INDEX_STATE)
    flush_task = asyncio.create_task(_flush_loop())
    try:
        yield
    finally:
        for task in (scheduler_task, inbox_task, flush_task):
            if task is None:
                continue
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
        await _flush_counters()


async def _reject_head_on_get_routes(request: Request) -> None:
    # FastAPI 0.170 runs GET endpoints for HEAD. Keep HEAD opt-in so it never runs GET-only side effects.
    if request.method != "HEAD":
        return
    route = request.scope.get("route")
    methods = getattr(route, "methods", None)
    if methods and "HEAD" not in methods:
        raise HTTPException(status_code=405, headers={"Allow": ", ".join(sorted(methods))})


app = FastAPI(title="Ghostless API", version=__version__, lifespan=_lifespan,
              dependencies=[Depends(_reject_head_on_get_routes)])
app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")
app.include_router(seo.router)
app.include_router(checker.router)
app.include_router(admin_routes.router)
app.include_router(company_requests.router)
app.include_router(ext_api.router)
saas.install(app)


@app.middleware("http")
async def _http_response(request: Request, call_next):
    try:
        response = await _security_headers(request, call_next)
    except Exception:
        # Starlette sends the 500. Keep its original exception and response handling.
        analytics.buffer.http_error(request, 500)
        raise
    if response.status_code in (404, 405) or 500 <= response.status_code < 600:
        analytics.buffer.http_error(request, response.status_code)
    return response


async def _security_headers(request: Request, call_next):
    tok = None
    new_sid = None
    index_read = request.method == "GET" and request.url.path in _INDEX_READS
    if index_read:
        # A crawl can publish while the query runs. Never promote a cold response mid-request.
        request.state.cacheable_index = _cacheable_index_read(request)
    if _is_demo() and request.url.path.startswith("/api/") and not (
        request.url.path.startswith(("/api/jobs/hubs/", "/api/account", "/api/events", "/api/ext/"))
        or request.url.path in {"/api/report", "/api/ghost-index.csv", "/api/check-url", "/api/alerts/subscribe"}
        or re.fullmatch(r"/api/companies/[^/]+", request.url.path)
    ):
        sid, db_file, is_new = _resolve_demo_session(request.cookies.get(_DEMO_COOKIE))
        tok = set_session_db_path(db_file)
        if is_new:
            new_sid = sid
    nonce = secrets.token_urlsafe(24)
    nonce_token = script_nonce.set(nonce)
    try:
        response = await call_next(request)
    finally:
        script_nonce.reset(nonce_token)
        if tok is not None:
            reset_session_db_path(tok)
    if new_sid is not None:
        response.set_cookie(
            _DEMO_COOKIE,
            new_sid,
            httponly=True,
            samesite="lax",
            path="/",
            max_age=86400 * 7,
        )
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    if request.url.path.startswith("/api/ext/"):
        ext_api.response_headers(request, response)
    if index_read:
        response.headers["Vary"] = "Accept-Encoding, Cookie, Authorization"
        if (not request.state.cacheable_index or not _cacheable_index_read(request)
                or "set-cookie" in response.headers or response.status_code not in {200, 304}):
            response.headers["Cache-Control"] = "private, no-store"
            if "etag" in response.headers:
                del response.headers["etag"]
        else:
            response.headers["Cache-Control"] = "public, max-age=30, s-maxage=120, stale-while-revalidate=300"
    if request.url.path.startswith("/static/") and response.status_code in {200, 304}:
        # Relative ES imports don't inherit the entry script's version; revalidate those with ETags.
        versioned = request.query_params.get("v") == asset_version()
        response.headers["Cache-Control"] = "public, max-age=31536000, immutable" if versioned else "public, no-cache"
    response.headers.setdefault("Referrer-Policy", "no-referrer")
    response.headers["X-Frame-Options"] = "DENY"
    content_type = response.headers.get("content-type", "").split(";")[0]
    if request.method != "HEAD":
        analytics.buffer.visit(request, response.status_code, content_type)
    if content_type == "image/svg+xml":
        response.headers["Content-Security-Policy"] = "default-src 'none'; style-src 'unsafe-inline'; sandbox"
    elif response.status_code != 304:
        response.headers["Content-Security-Policy"] = (
            f"default-src 'self'; script-src 'self' 'nonce-{nonce}'; style-src 'self' 'unsafe-inline'; "
            "img-src 'self' data: https:; connect-src 'self'; frame-ancestors 'none'; base-uri 'self'; form-action 'self'"
        )
        if content_type == "text/html" and "no-store" not in response.headers.get("cache-control", ""):
            response.headers["Cache-Control"] = "private, no-cache"
    forwarded = request.headers.get("x-forwarded-proto", "").split(",")[0].strip().lower()
    secure_origin = any(os.getenv(name, "").strip().lower().startswith("https://")
                        for name in ("SAAS_PUBLIC_ORIGIN", "PUBLIC_BASE_URL"))
    if request.url.scheme == "https" or forwarded == "https" or secure_origin:
        response.headers["Strict-Transport-Security"] = "max-age=31536000; includeSubDomains"
    return response


class StatusPatch(BaseModel):
    status: str  # NEW, SAVED, APPLIED, SKIPPED


class ApplyRequest(BaseModel):
    live: bool = False


class EventPing(BaseModel):
    event: str = Field(max_length=40)
    surface: str = Field(default="unknown", pattern="^(openings|company_page|check|internships|unknown)$")


class PreferencesUpdate(BaseModel):
    include_keywords: list[str] = Field(default_factory=list)
    exclude_keywords: list[str] = Field(default_factory=list)
    strong_skills: list[str] = Field(default_factory=list)
    allow_us_only: bool = False


class AddCompanyRequest(BaseModel):
    name: str
    career_url: str = ""
    tier: str = "Tier 2 - Strong Product (₹35L–₹55L)"
    domain: str = "Product / Tech"
    comp_band: str = "₹35L–₹60L"
    market: str = "India / Global"


async def _daily_scheduler_loop():
    """Built-in 4-hour freshness loop (HiringCafe cadence) + Sunday self-healing ATS discovery."""
    from datetime import datetime

    while True:
        try:
            await asyncio.sleep(4 * 3600)
            if not SCAN_STATE["running"]:
                now = datetime.now()
                if now.weekday() == 6 and now.hour < 12:
                    await run_ats_discovery(concurrency=40)
                await _bg_scan()
        except asyncio.CancelledError:
            break
        except Exception:
            await asyncio.sleep(1800)


_SEARCH_PREDICATE = "search_match(?, j.title, j.company_name, j.location, c.domain, j.department)"
_DiscoveryQuery = Annotated[discovery.Filters, Depends()]
_NO_FILTERS = discovery.Filters()


def _build_jobs_where(
    *,
    q: str = "",
    tier: str = "",
    loc: str = "",
    lane: str = "",
    status: str = "NEW",
    freshness: str = "",
    hide_applied: bool = False,
    min_score: int = 0,
    only_new: bool = False,
    company: str = "",
    filters: discovery.Filters = _NO_FILTERS,
) -> tuple[str, list]:
    if len(q) > 160 or len(q.split(maxsplit=10)) > 10:
        raise HTTPException(422, "Search must contain at most 160 characters and 10 terms.")
    where = [visible_jobs_sql("j")]
    params: list = []

    if status and status != "ALL":
        where.append("j.status = ?")
        params.append(status)
    if tier:
        where.append("j.tier LIKE ?")
        params.append(f"{tier}%")
    if lane:
        where.append("j.apply_lane = ?")
        params.append(lane)

    f = (freshness or "").strip().lower()
    if f == "1d":
        where.append(f"{FRESH_WEEK_SQL} AND j.days_open <= 1")
    elif f in ("3d", "fresh_72h", "fresh"):
        where.append(FRESH_TIER_SQL)
    elif f == "7d":
        where.append(FRESH_WEEK_SQL)
    elif f in ("no_ghost", "hide_ghosts"):
        where.append("j.freshness_tier != 'GHOST'")
    elif f == "active":
        where.append("j.freshness_tier IN ('FRESH', 'ACTIVE')")
    elif f == "aging":
        where.append("j.freshness_tier = 'AGING'")
    elif f == "ghost":
        where.append("j.freshness_tier = 'GHOST'")

    if hide_applied and not _is_live_index():
        where.append("c.tracker_status NOT IN ('Applied', 'Applied (+Referral)', 'Interviewing', 'Rejected', 'Offer')")
    if min_score > 0:
        where.append("j.fit_score >= ?")
        params.append(min_score)
    if only_new:
        where.append("j.is_new_this_run = 1")
    if company:
        where.append("j.company_name = ?")
        params.append(company)
    for term in search_terms(q):
        where.append(_SEARCH_PREDICATE)
        params.append(term)

    loc_norm = (loc or "").strip().lower()
    if loc_norm == "india":
        where.append("(j.region = 'India' OR indian_location(j.location))")
    elif loc_norm == "us":
        where.append("(j.region = 'US' OR us_location(j.location))")
    elif loc_norm == "europe":
        where.append("(j.region = 'Europe' OR european_location(j.location))")
    elif loc_norm == "hubs":
        where.append(
            "(j.region = 'Europe' OR LOWER(j.location) LIKE '%london%' OR LOWER(j.location) LIKE '%dublin%' OR LOWER(j.location) LIKE '%amsterdam%' OR LOWER(j.location) LIKE '%berlin%' OR LOWER(j.location) LIKE '%munich%' OR LOWER(j.location) LIKE '%zurich%' OR LOWER(j.location) LIKE '%paris%' OR LOWER(j.location) LIKE '%stockholm%' OR LOWER(j.location) LIKE '%europe%' OR LOWER(j.location) LIKE '%united kingdom%' OR LOWER(j.location) LIKE '%germany%' OR LOWER(j.location) LIKE '%ireland%' OR LOWER(j.location) LIKE '%singapore%' OR LOWER(j.location) LIKE '%dubai%' OR LOWER(j.location) LIKE '%toronto%')"
        )
    elif loc_norm == "remote":
        where.append(
            "(j.region = 'Remote' OR LOWER(j.work_mode) = 'remote' OR LOWER(j.location) LIKE '%remote%' OR LOWER(j.location) LIKE '%anywhere%' OR LOWER(j.location) LIKE '%worldwide%' OR LOWER(j.location) LIKE '%global%')"
        )

    try:
        filters.append_to(where, params)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
    return " AND ".join(where), params


def _query_metrics() -> dict:
    visible = visible_jobs_sql("j")
    with closing(get_conn()) as conn:
        return dict(conn.execute(f"""
            SELECT (SELECT COUNT(*) FROM companies) AS companies,
                   (SELECT finished_at FROM runs ORDER BY id DESC LIMIT 1) AS last_crawl_at,
                   COUNT(DISTINCT company_name) AS companies_indexed, COUNT(*) AS active_jobs,
                   COUNT(*) FILTER (WHERE is_synthetic=1) AS example_jobs,
                   COUNT(*) FILTER (WHERE {FRESH_TIER_SQL}) AS fresh_72h_jobs,
                   COUNT(*) FILTER (WHERE {FRESH_WEEK_SQL}) AS fresh_jobs,
                   COUNT(*) FILTER (WHERE {RETAINED_SQL}) AS retained_jobs,
                   COUNT(*) FILTER (WHERE {UNCONFIRMED_RECENT_SQL}) AS unconfirmed_recent_jobs,
                   COUNT(*) FILTER (WHERE freshness_tier='ACTIVE' AND NOT {UNCONFIRMED_RECENT_SQL}) AS active_tier_jobs,
                   COUNT(*) FILTER (WHERE freshness_tier='AGING') AS aging_jobs,
                   COUNT(*) FILTER (WHERE freshness_tier='GHOST') AS ghost_jobs,
                   COUNT(*) FILTER (WHERE repost_count>0) AS reposted_jobs
            FROM jobs j LEFT JOIN companies c ON c.name=j.company_name
            WHERE j.status='NEW' AND {visible}""").fetchone())


@lru_cache(maxsize=16)
def _cached_metrics(path: Path, mode: str, generation: int) -> dict:
    return _query_metrics()


def _public_index_state() -> dict:
    state = {**LIVE_INDEX_STATE, "last_error": "refresh_failed" if LIVE_INDEX_STATE.get("last_error") else None}
    version = state["inventory"]
    if inventory.expired(version):
        state["inventory"] = {**version, "synchronized": False}
    return state


def _collect_live_metrics(*, summary: bool = False) -> dict:
    mode = _runtime_mode()
    details = {}
    with closing(get_conn()) as conn:
        generation, dirty = conn.execute("SELECT generation, dirty FROM index_cache WHERE id=1").fetchone()
        if summary and mode == "local":
            details["api_companies"] = conn.execute(
                "SELECT COUNT(*) FROM companies WHERE ats_type != 'portal_only' AND check_status!='link_only'"
            ).fetchone()[0]
    counts = _query_metrics() if dirty else _cached_metrics(active_db_path(), mode, generation)
    active_jobs = counts["active_jobs"]
    metrics = {
        "ok": True,
        "mode": mode,
        **counts,
        "index_state": _inventory_state(active_jobs),
        "live_jobs": active_jobs,
        "scan_running": SCAN_STATE["running"] or bool(LIVE_INDEX_STATE.get("running")),
        **details,
    }
    if summary:
        # Openings needs progress, not a synchronous read of the event store.
        metrics["indexing"] = {key: LIVE_INDEX_STATE.get(key) for key in ("running", "boards_done", "boards_total")}
    else:
        metrics["indexing"] = _public_index_state()
        metrics["events"] = saas.RUNTIME.event_totals()
    return metrics


def _inventory_state(active_jobs: int) -> str:
    if active_jobs:
        return "ready"
    return "indexing" if SCAN_STATE["running"] or LIVE_INDEX_STATE.get("running") else "unavailable"


def _seo_metadata(path: str) -> str:
    base = _public_base_url()
    canonical = base + path
    title = "Ghostless - Job dates. Less guesswork."
    description = (
        "Search company ATS listings by role and city. Inspect date and update signals; "
        "confirm availability on the employer's site."
    )
    if path == "/ghost-index":
        title = "Ghost Index - Company listing date signals | Ghostless"
        description = (
            "Compare company listing ages and possible repost signals in the Ghost Index. "
            "Date heuristics cannot prove ghost jobs or confirm active hiring."
        )
    schema = {
        "@type": "WebApplication",
        "name": "Ghostless",
        "url": base + "/",
        "applicationCategory": "BusinessApplication",
        "operatingSystem": "Web",
        "offers": {"@type": "Offer", "price": "0", "priceCurrency": "USD"},
        "author": {"@type": "Person", "name": "Harsh Kedia"},
        "codeRepository": "https://github.com/hkedia08/ghostless",
        "license": "https://opensource.org/licenses/MIT",
    }
    title, description = html_escape(title), html_escape(description)
    canonical, image = html_escape(canonical), html_escape(base + "/og-image.png")
    metadata = [
        f'<meta name="ghostless-origin" content="{html_escape(base)}" />',
        f'<meta name="ghostless-mode" content="{_runtime_mode()}" />',
        f'<link rel="alternate" type="application/rss+xml" title="Ghostless Fresh Jobs RSS" href="{html_escape(base)}/api/feed.xml?freshness=no_ghost" />',
        f"<title>{title}</title>",
        f'<meta name="description" content="{description}" />',
        f'<link rel="canonical" href="{canonical}" />',
        f'<meta property="og:title" content="{title}" />',
        f'<meta property="og:description" content="{description}" />',
        '<meta property="og:type" content="website" />',
        f'<meta property="og:url" content="{canonical}" />',
        f'<meta property="og:image" content="{image}" />',
        '<meta name="twitter:card" content="summary_large_image" />',
        f'<meta name="twitter:title" content="{title}" />',
        f'<meta name="twitter:description" content="{description}" />',
        f'<meta name="twitter:image" content="{image}" />',
        seo.jsonld(schema),
    ]
    if _is_live_index() and (snap := seo.get_seo_snapshot()):
        # Keep presentation limits with the page, not in the raw ranking or CSV.
        limits = {c.slug: c.grade_limit for c in snap.companies.values() if c.total_open and c.grade_limit}
        metadata.append(f'<meta name="ghostless-grade-limits" data-snapshot="{html_escape(snap.generated_at)}" '
                        f'content="{html_escape(json.dumps(limits, separators=(",", ":")))}">')
        # These feeds can need a recovery link even before the company picker loads.
        careers = {c.name: c.career_url for c in snap.companies.values()
                   if (c.ats_type == "workday" or c.truncated or not c.health_ok) and career_host(c.career_url)}
        metadata.append(f'<meta name="ghostless-careers" content="{html_escape(json.dumps(careers, separators=(",", ":")))}">')
    metadata.append(seo.site_verification())
    return "\n".join(metadata)


@app.get("/robots.txt", response_class=PlainTextResponse)
def serve_robots():
    return (
        "User-agent: *\nAllow: /\nAllow: /api/feed.xml\nAllow: /api/scout/feed.xml\n"
        "Disallow: /api/\nDisallow: /auth/\nDisallow: /healthz\nDisallow: /livez\nDisallow: /readyz\n"
        f"Sitemap: {_public_base_url()}/sitemap.xml\n"
    )


@app.get("/sitemap.xml")
def serve_sitemap(request: Request):
    return seo.render_sitemap(request)


@lru_cache(maxsize=1)
def _module_map() -> str:
    # Map resolved module URLs, including dynamic imports, to a single immutable identity.
    imports = {}
    for path in sorted((STATIC_DIR / "js").glob("*.js")):
        url = "/static/js/" + path.name
        imports[url] = f"{url}?v={asset_version()}"
    return json.dumps({"imports": imports}, separators=(",", ":")).replace("<", "\\u003c")


@app.get("/", response_class=HTMLResponse)
@app.get("/ghost-index", response_class=HTMLResponse)
def serve_ui(request: Request):
    if not UI_PATH.exists():
        raise HTTPException(status_code=404, detail="UI not found")
    return (trusted_scripts(UI_PATH.read_text(encoding="utf-8"))
            .replace("<!-- COMMAND_NAV -->", seo.command_nav(request.url.path, app=True), 1)
            .replace("/* MODULE_MAP */", _module_map(), 1)
            .replace("/* SKILL_RULES */", json.dumps(scout.skill_rules()).replace("<", "\\u003c"), 1)
            .replace("<!-- THEME_HEAD -->", seo.theme_head(), 1)
            .replace("<!-- ACTIONS -->", seo.actions(), 1)
            .replace("<!-- SEARCH_ALERT -->", seo.alert_form("query", "", "Email me new ≤72h matches for this search"), 1)
            .replace("<!-- COMPANY_ALERT -->", seo.alert_form("company", "", ""), 1)
            .replace("<!-- THEME_BUTTON -->", seo.THEME_BUTTON, 1)
            .replace("<!-- SEO_METADATA -->", _seo_metadata(request.url.path), 1))


@app.head("/", include_in_schema=False)
def head_home(request: Request):
    # Use the rendered GET byte length, but never send the HTML payload.
    return Response(headers=HTMLResponse(serve_ui(request)).headers)


@app.get("/pricing", response_class=HTMLResponse)
@app.get("/privacy", response_class=HTMLResponse)
@app.get("/terms", response_class=HTMLResponse)
def serve_public_page(request: Request):
    path = request.scope["route"].path
    title = {"/pricing": "Pricing", "/privacy": "Privacy policy", "/terms": "Terms of use"}[path]
    content = trusted_scripts(UI_PATH.with_name(path[1:] + ".html").read_text(encoding="utf-8"))
    description = {
        "/pricing": "Compare Ghostless Free and Pro plans for saved Scouts, tracked roles, your in-app inbox, email digests and data export.",
        "/privacy": "See where Ghostless stores data, how to withdraw consent, export or delete your Workspace and contact the Grievance Officer.",
        "/terms": "Read Ghostless eligibility and usage terms, digital delivery, cancellation, 14-day refunds and the employer correction policy.",
    }[path]
    if path == "/pricing":
        db = saas.RUNTIME.db if saas.RUNTIME.ready else None
        active = bool(db and db.billing.provider)
        notice = "Checking your plan…" if active else "Pro billing coming soon — Free tier is active"
        preview = not db or not db.billing.requested
        content = content.replace("{{preview}}", (
            '<aside class="preview"><strong>Free Preview</strong><span>Enjoy 10 Scouts and 500 tracked roles '
            'with a free account until Pro launches. Standard limits are shown below.</span></aside>'
        ) if preview else "")
        content = content.replace("{{pro_status}}", "Available" if active else "Coming soon")
        content = content.replace("{{limits_label}}", "After launch" if preview else "Plan limits")
        content = content.replace("{{pro_note}}", "Manage or cancel renewal in your Workspace." if active
                                  else "No payment needed. We’ll never upgrade you automatically.")
        content = content.replace("{{signup}}", '<a class="action primary" href="/auth/login?next=/?workspace=scouts">'
                                  'Sign in free (10 preview Scouts)</a>' if preview and db else "")
        if not active:
            content = content.partition("<!-- live billing -->")[0]
        content = content.replace("{{notice}}", notice)
        for currency, value in monthly_prices().items():
            content = content.replace("{{" + currency + "}}", value)
    return seo.public_page(path, title, description, content)


@app.get("/favicon.ico", include_in_schema=False)
@app.get("/favicon.svg")
def favicon():
    return Response((STATIC_DIR / "favicon.svg").read_bytes(), media_type="image/svg+xml",
                    headers={"Cache-Control": "public, max-age=86400"})


@app.get("/og-image.svg")
def serve_og_image():
    mark = cards.GHOST_MARK.replace("<svg ", '<svg width="64" height="64" ')
    svg = f"""<svg xmlns="http://www.w3.org/2000/svg" width="1200" height="630" viewBox="0 0 1200 630"
      font-family="system-ui,sans-serif" fill="#f8fafc">
  <title>Ghostless — How old is that job?</title>
  <rect width="1200" height="630" fill="#08090c"/>
  <g transform="translate(76 50)" color="#f8fafc">
    <rect width="64" height="64" rx="16" fill="#11151d" stroke="#2b303b"/>{mark}
    <text x="80" y="45" font-size="38" font-weight="700" letter-spacing="-1.5">Ghostless</text>
  </g>
  <text x="76" y="224" font-size="80" font-weight="700" letter-spacing="-3">How old is that job?</text>
  <text x="80" y="282" font-size="30" fill="#adb5c2">Check employer listing dates before you apply.</text>
  <rect x="76" y="336" width="1048" height="190" rx="24" fill="#101218" stroke="#2b303b"/>
  <g font-size="22" font-weight="600">
    <rect x="110" y="378" width="236" height="9" rx="4" fill="#10b981"/>
    <rect x="358" y="378" width="236" height="9" rx="4" fill="#38bdf8"/>
    <rect x="606" y="378" width="236" height="9" rx="4" fill="#f59e0b"/>
    <rect x="854" y="378" width="236" height="9" rx="4" fill="#f43f5e"/>
    <text x="110" y="431">Fresh · ≤3d</text><text x="358" y="431">Active · 4–21d</text>
    <text x="606" y="431">Aging · 22–45d</text><text x="854" y="431">Open · &gt;45d</text>
  </g>
  <text x="110" y="488" font-size="21" fill="#fb923c">An update 21+ days after publication is a separate refresh signal.</text>
  <text x="80" y="585" font-size="20" fill="#adb5c2">ATS date signals, not proof of fake jobs.</text>
</svg>"""
    return Response(content=svg, media_type="image/svg+xml", headers={"Cache-Control": "public, max-age=86400"})


@app.get("/livez")
async def livez():
    return JSONResponse({"ok": True}, headers={"Cache-Control": "no-store"})


@lru_cache(maxsize=8)
def _ready(path: Path, window: int, published: bool) -> bool:
    # A cold probe must not cache a miss across the first publication.
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=0.25)) as conn:
        if not conn.execute("SELECT generation, dirty FROM index_cache WHERE id=1").fetchone():
            raise sqlite3.DatabaseError("Missing index metadata")
        if published:
            return conn.execute("SELECT 1 FROM jobs INDEXED BY idx_jobs_open_seen "
                                "WHERE status='NEW' AND is_synthetic=0 AND inventory_visible=1 LIMIT 1").fetchone() is not None
        conn.execute("SELECT 1 FROM jobs LIMIT 1").fetchone()
    return True


@app.get("/readyz")
def readyz():
    live = _is_live_index()
    snap = seo.get_seo_snapshot() if live else None
    try:
        has_rows = _ready(active_db_path(), int(time.monotonic() // 10), bool(snap and snap.total_jobs))
    except (sqlite3.Error, OSError):
        report = assess_health({}, live=live, storage=False)
    else:
        report = assess_health(_public_index_state(), live=live, storage=True, has_rows=has_rows)
    return JSONResponse(report, status_code=200 if report["ready"] else 503, headers={"Cache-Control": "no-store"})


@app.get("/healthz")
def api_healthz():
    # Package version plus the public static-asset hash identify which UI build is serving, without deploy metadata.
    release = {"version": __version__, "assets": asset_version()}
    try:
        metrics = _collect_live_metrics()
    except (sqlite3.Error, OSError):
        report = assess_health({}, live=_is_live_index(), storage=False)
        return JSONResponse({**report, "release": release}, status_code=503, headers={"Cache-Control": "no-store"})
    report = assess_health(metrics["indexing"], live=_is_live_index(), storage=True, has_rows=bool(metrics["active_jobs"]))
    # Keep cold-start diagnostics available even before the first published inventory.
    return JSONResponse({**metrics, **report, "release": release}, status_code=503 if report["accounts"] == "unavailable" else 200,
                        headers={"Cache-Control": "no-store"})


@app.get("/api/stats/live")
def api_stats_live(response: Response, summary: bool = False):
    response.headers["Cache-Control"] = "private, no-store"
    return _collect_live_metrics(summary=summary)


@app.post("/api/events")
def api_track_event(body: EventPing, request: Request):
    """Lightweight cookieless aggregate counter — ignores bots and stores zero PII."""
    require_origin(request, saas.RUNTIME.config.public_origin if saas.RUNTIME.ready else "")
    saas.RUNTIME.throttle("events", client_ip(request), 120)
    col = _ALLOWED_EVENT_MAP.get(body.event.strip().lower())
    if not col:
        raise HTTPException(status_code=400, detail="Unsupported event type")
    if _is_bot_request(request):
        return {"ok": True, "counted": False}
    saas.RUNTIME.record_event(col)
    if col == "applies":
        analytics.buffer.record("direct_apply", body.surface)
    elif col in {"share_card", "copy_summary", "filter_search", "saved_search"}:
        analytics.buffer.record(col)
    return {"ok": True, "counted": True}


_INDEX_READS = frozenset({"/api/jobs", "/api/companies", "/api/ghost-index", "/api/feed.xml"})


def _cacheable_index_read(request: Request) -> bool:
    if not _is_live_index() or "cookie" in request.headers or "authorization" in request.headers:
        return False
    snap = seo.get_seo_snapshot()
    return bool(snap and snap.total_jobs and not seo._cold(snap))


def _index_response(request: Request, response: Response) -> Response:
    if request.state.cacheable_index and _cacheable_index_read(request):
        return seo._cached(request, response)
    return response


@app.get("/api/ghost-index")
def api_ghost_index(
    request: Request,
    q: str = "",
    sort: str = "ghost_pct",
    min_jobs: int = Query(1, ge=1, le=500),
    limit: int = Query(100, ge=1, le=500),
):
    result = query_ghost_index(q=q, sort=sort, min_jobs=min_jobs, limit=limit)
    for company in result["items"]:
        company["slug"] = seo.canonical_slug(company["company_name"])
    snap = seo.get_seo_snapshot() if _is_live_index() else None
    if snap:
        result["generated_at"] = snap.generated_at
    return _index_response(request, JSONResponse(result))


def _csv_cell(value):
    return "'" + value if isinstance(value, str) and value.lstrip().startswith(("=", "+", "-", "@")) else value


@app.get("/api/ghost-index.csv")
def ghost_index_csv(request: Request):
    snap = seo.get_seo_snapshot()
    if not snap or seo._cold(snap):
        return seo._error(True, cold=True)
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(seo.REPORT_COLUMNS)
    for company in snap.companies.values():
        if company.total_open:
            writer.writerow([_csv_cell(value) for value in seo.report_row(company).values()])
    return seo._cached(request, Response(
        buf.getvalue(), media_type="text/csv",
        headers={"Content-Disposition": 'attachment; filename="ghostless-listing-ages.csv"'},
    ))


def _feed_base_url() -> str:
    return _public_base_url()


@app.get("/api/feed.xml")
def api_rss_feed(
    request: Request,
    q: str = "",
    loc: str = "",
    company: str = "",
    freshness: str = "no_ghost",
    min_score: int = Query(0, ge=0, le=100),
    tier: str = "",
    segment: str = Query("", pattern="^(internships)?$"),
    limit: int = Query(50, ge=1, le=200),
    filters: _DiscoveryQuery = _NO_FILTERS,
):
    if not analytics.is_bot(request, rss=True):
        saas.RUNTIME.record_event("rss_fetches")
        analytics.buffer.record("rss_hit", segment or "main")

    where_sql, params = _build_jobs_where(
        q=q,
        tier=tier,
        loc=loc,
        status="NEW",
        freshness=freshness,
        min_score=min_score,
        company=company,
        filters=filters,
    )
    conn = get_conn()
    try:
        discovery.register(conn, where_sql)
        if segment:
            where_sql += " AND student_role(j.title)"
        cursor = conn.execute(
            f"""
            SELECT j.job_hash, j.company_name, j.title, j.location, j.region, j.ats_type, j.url,
                   j.first_published_at, j.age_floor_since, j.last_seen_at, NOT {OBSERVED_SQL} AS retained,
                   {WINDOW_UNKNOWN_SQL} AS window_unknown, c.check_status,
                   j.days_open, j.freshness_tier, j.repost_count, j.ghost_reason,
                   j.fit_score, j.work_mode, j.salary_text, j.department
            FROM jobs j
            JOIN companies c ON c.name = j.company_name
            WHERE {where_sql}
            ORDER BY retained, j.date_known DESC, j.days_open ASC NULLS LAST, tech_priority(j.title) DESC,
                     (NULLIF(j.first_published_at, '') IS NOT NULL) DESC, j.fit_score DESC, j.job_hash
            """,
            params,
        )
        rows, seen = [], set()
        for row in cursor:
            key = listing_identity(row["company_name"], row["title"], row["location"])
            if key in seen or not _safe_http_url(row["url"]):
                continue
            seen.add(key)
            rows.append(row)
            if len(rows) >= limit:
                break
    finally:
        conn.close()

    base = _feed_base_url()
    query_pairs = {
        k: v
        for k, v in [
            ("q", q),
            ("loc", loc),
            ("company", company),
            ("min_score", str(min_score) if min_score else ""),
            ("tier", tier),
            ("segment", segment),
        ]
        if v
    }
    query_pairs["freshness"] = freshness
    query_pairs.update({key: str(value) for key, value in vars(filters).items() if value not in (None, "")})
    if limit != 50:
        query_pairs["limit"] = str(limit)
    self_url = f"{base}/api/feed.xml" + (f"?{urlencode(query_pairs)}" if query_pairs else "")
    title_parts = ["Ghostless Internships & New Grad Roles" if segment else "Ghostless Fresh Jobs"]
    if q:
        title_parts.append(f"'{q}'")
    if loc:
        title_parts.append(loc.upper())
    if company:
        title_parts.append(company)
    feed_title = " · ".join(title_parts)
    snap = seo.get_seo_snapshot() if _is_live_index() else None
    generated = parse_iso_datetime(snap.generated_at) if snap else None
    now_rfc = format_datetime(generated or datetime.now(UTC))

    items_xml: list[str] = []
    for r in rows:
        pub_dt = parse_iso_datetime(r["first_published_at"])
        pub_date = f"      <pubDate>{format_datetime(pub_dt)}</pubDate>\n" if pub_dt else ""
        tier_label = r["freshness_tier"] or "ACTIVE"
        days = f"{r['days_open']}{'+' if r['age_floor_since'] else ''}d" if r["days_open"] is not None else "age unknown"
        if r["retained"]:
            seen = scout.parse_timestamp(r["last_seen_at"], datetime.now(UTC))
            tier_label = "UNCONFIRMED"
            days = f"last seen {seen.astimezone(UTC):%Y-%m-%d} UTC" if seen else "last seen unknown"
        desc_bits = [
            f"{r['company_name']} — {r['title']}",
            f"Location: {normalize_location(r['location'], r['work_mode']) or 'Unspecified'}",
            f"Ghost X-Ray: {tier_label} · {days} · Update signals: {int(r['repost_count'] or 0)}",
            f"ATS: {r['ats_type'] or 'direct'} · Generic listing priority (not personal fit): {r['fit_score']}/100",
        ]
        if r["salary_text"]:
            desc_bits.append(f"Comp: {r['salary_text']}")
        if r["retained"]:
            reason = "Latest observation unconfirmed." if r["window_unknown"] else "Earlier observation only."
            if r["check_status"] == "skipped":
                reason = "Source check skipped during cooldown."
            elif r["check_status"] == "link_only":
                reason = "Careers link only. Automatic checks unavailable."
            desc_bits.append(f"{reason} Check the original listing with the employer; not known closed.")
        if r["ghost_reason"]:
            desc_bits.append(f"Signal: {r['ghost_reason']}")
        item_title = f"[{tier_label} · {days}] {r['company_name']}: {r['title']}"
        items_xml.append(
            "    <item>\n"
            f"      <title>{xml_escape(item_title)}</title>\n"
            f"      <link>{xml_escape(r['url'])}</link>\n"
            f'      <guid isPermaLink="false">ghostless:{xml_escape(r["job_hash"])}</guid>\n'
            f"{pub_date}"
            f"      <category>{xml_escape(tier_label)}</category>\n"
            f"      <description>{xml_escape(' | '.join(desc_bits))}</description>\n"
            "    </item>"
        )

    xml_doc = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<rss version="2.0" xmlns:atom="http://www.w3.org/2005/Atom">\n'
        "  <channel>\n"
        f"    <title>{xml_escape(feed_title)}</title>\n"
        f"    <link>{xml_escape(base + '/')}</link>\n"
        f'    <atom:link href="{xml_escape(self_url)}" rel="self" type="application/rss+xml" />\n'
        "    <description>Indexed ATS listings filtered by date heuristics; availability is not guaranteed.</description>\n"
        "    <language>en-us</language>\n"
        f"    <lastBuildDate>{xml_escape(now_rfc)}</lastBuildDate>\n"
        + ("\n".join(items_xml) + "\n" if items_xml else "")
        + "  </channel>\n"
        "</rss>\n"
    )
    return _index_response(request, Response(content=xml_doc, media_type="application/rss+xml; charset=utf-8"))


@app.get("/api/export/csv", response_class=PlainTextResponse)
def api_export_csv(
    request: Request,
    status: str = "NEW",
    min_score: int = 60,
    limit: int = Query(500, ge=1, le=5000),
    q: str = "",
    tier: str = "",
    loc: str = "",
    lane: str = "",
    freshness: str = "",
    hide_applied: bool = False,
    only_new: bool = False,
    company: str = "",
    one_per_company: bool = False,
    sort: str = "score",
    filters: _DiscoveryQuery = _NO_FILTERS,
):
    saas.RUNTIME.throttle("csv", client_ip(request), 10)
    if _is_live_index():
        limit = min(limit, 1000)
    where_sql, params = _build_jobs_where(
        q=q, tier=tier, loc=loc, lane=lane, status=status, freshness=freshness,
        hide_applied=hide_applied, min_score=min_score, only_new=only_new, company=company,
        filters=filters,
    )
    columns = (
        "company_name", "tier", "title", "location", "region", "work_mode", "fit_score", "fit_label",
        "apply_lane", "days_open", "freshness_tier", "repost_count", "posted_at", "last_seen_at",
    )
    with closing(get_conn()) as conn:
        conn.execute("BEGIN")
        rows, total = _query_job_rows(
            conn, cols=", ".join(f"j.{column}" for column in columns) + f", {OBSERVED_SQL} AS observed_in_latest_check, j.url",
            where_sql=where_sql, params=params,
            sort=sort, one_per_company=one_per_company and not company, limit=limit,
        )
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(["company", *columns[1:], "observed_in_latest_check", "url"])
    for r in rows:
        values = [r[column] for column in columns]
        values.extend((r["observed_in_latest_check"], _safe_http_url(r["url"])))
        writer.writerow([_csv_cell(v) for v in values])
    return PlainTextResponse(
        buf.getvalue(),
        media_type="text/csv; charset=utf-8",
        headers={
            "Content-Disposition": 'attachment; filename="ghostless-jobs.csv"',
            "X-Export-Total": str(total),
            "X-Export-Limit": str(limit),
            "X-Export-Truncated": str(total > limit).lower(),
        },
    )


def _prefs_file() -> Path:
    if _is_demo():
        return active_db_path().with_suffix(".prefs.json")
    return ROOT_DIR / "jobos" / "profile.json"


@app.get("/api/preferences")
def api_get_preferences():
    if _is_live_index():
        return {
            "include_keywords": [],
            "exclude_keywords": [],
            "strong_skills": [],
            "allow_us_only": True,
            "client_only": True,
        }
    p = _prefs_file()
    if not p.exists():
        return {"include_keywords": [], "exclude_keywords": [], "strong_skills": [], "allow_us_only": False}
    data = json.loads(p.read_text(encoding="utf-8"))
    prefs = data.get("preferences") or {}
    return {
        "include_keywords": list(prefs.get("include_keywords") or []),
        "exclude_keywords": list(prefs.get("exclude_keywords") or []),
        "strong_skills": list(prefs.get("strong_skills") or []),
        "allow_us_only": bool(prefs.get("allow_us_only", False)),
    }


@app.put("/api/preferences")
def api_update_preferences(body: PreferencesUpdate):
    cleaned = {
        "include_keywords": [w.strip() for w in body.include_keywords if w.strip()],
        "exclude_keywords": [w.strip() for w in body.exclude_keywords if w.strip()],
        "strong_skills": [w.strip() for w in body.strong_skills if w.strip()],
        "allow_us_only": bool(body.allow_us_only),
    }
    if _is_live_index():
        return {"ok": True, "preferences": cleaned, "client_only": True}
    p = _prefs_file()
    p.parent.mkdir(parents=True, exist_ok=True)
    data = json.loads(p.read_text(encoding="utf-8")) if p.exists() else {}
    data["preferences"] = cleaned
    p.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    return {"ok": True, "preferences": data["preferences"]}


@app.get("/api/stats")
def api_stats(response: Response):
    response.headers["Cache-Control"] = "private, no-store"
    conn = get_conn()
    cur = conn.cursor()
    stats = get_stats()
    stats["mode"] = _runtime_mode()
    visible = visible_jobs_sql()
    stats["saved_jobs"] = cur.execute(f"SELECT COUNT(*) FROM jobs WHERE status = 'SAVED' AND {visible}").fetchone()[0]
    stats["skipped_jobs"] = cur.execute(f"SELECT COUNT(*) FROM jobs WHERE status = 'SKIPPED' AND {visible}").fetchone()[0]
    metrics = _collect_live_metrics()
    stats["to_apply_jobs"] = metrics["active_jobs"]
    stats["auto_form_jobs"] = cur.execute(
        f"SELECT COUNT(*) FROM jobs WHERE status = 'NEW' AND apply_lane = 'AUTO_FORM' AND {visible}"
    ).fetchone()[0]
    stats["contacts_total"] = 0 if _is_live_index() else cur.execute("SELECT COUNT(*) FROM contacts").fetchone()[0]
    for key in ("fresh_jobs", "fresh_72h_jobs", "retained_jobs", "unconfirmed_recent_jobs", "active_tier_jobs", "aging_jobs", "ghost_jobs",
                "reposted_jobs", "companies_indexed", "index_state"):
        stats[key] = metrics[key]
    stats["tier_breakdown"] = [
        {"tier": r[0], "total": r[1], "api": r[2], "open_jobs": r[3]}
        for r in cur.execute(f"""
            SELECT c.tier,
                   COUNT(DISTINCT c.id) AS total,
                   SUM(CASE WHEN c.ats_type != 'portal_only' AND c.check_status!='link_only' THEN 1 ELSE 0 END) AS api,
                   COALESCE(SUM(j.open_jobs), 0) AS open_jobs
            FROM companies c
            LEFT JOIN (
                SELECT company_name, COUNT(*) AS open_jobs FROM jobs
                WHERE status = 'NEW' AND {visible}
                GROUP BY company_name
            ) j ON j.company_name = c.name
            GROUP BY c.tier
            ORDER BY c.tier
        """).fetchall()
    ]
    last_run = cur.execute("SELECT * FROM runs ORDER BY id DESC LIMIT 1").fetchone()
    stats["last_run"] = dict(last_run) if last_run else None
    if stats["last_run"] and not _is_demo():
        # Older run summaries have no provenance; do not advertise their job totals.
        for key in ("total_jobs", "new_jobs", "hot_jobs"):
            stats["last_run"].pop(key, None)
    stats["scan_running"] = SCAN_STATE["running"] or bool(LIVE_INDEX_STATE.get("running"))
    stats["indexing"] = _public_index_state()
    stats["events"] = metrics["events"]
    conn.close()
    return stats


def _query_job_rows(
    conn: sqlite3.Connection, *, cols: str, where_sql: str, params: list, sort: str,
    one_per_company: bool, limit: int, offset: int = 0,
) -> tuple[list[dict], int]:
    """Keep opening pages and filtered exports on identical ordering and grouping."""
    filtered = discovery.register(conn, where_sql)
    source = f"FROM jobs j JOIN companies c ON c.name = j.company_name WHERE {where_sql}"
    key = "j.rowid"
    if one_per_company:
        if sort in ("freshest", "newest"):
            rank_order = "j.days_open ASC NULLS LAST, tech_priority(j.title) DESC, j.repost_count ASC, j.fit_score DESC, j.job_hash"
            order_sql = "days_open ASC NULLS LAST, tech_priority(title) DESC, fit_score DESC, company_name ASC"
        else:
            rank_order = "j.fit_score DESC, j.days_open ASC NULLS LAST, j.job_hash"
            order_sql = "company_name ASC" if sort == "company" else "fit_score DESC, days_open ASC, company_name ASC"
        if sort != "company":
            order_sql = f"retained, {order_sql}"
        source = f"""
            FROM (
                SELECT j.rowid AS job_id, j.title, j.days_open, j.fit_score, j.company_name, {RETAINED_SQL} AS retained,
                       ROW_NUMBER() OVER (PARTITION BY j.company_name ORDER BY {RETAINED_SQL}, {rank_order}) AS rn
                {source}
            ) WHERE rn = 1
        """
        key = "job_id"
        cols += ", 1 AS rn"  # Existing grouped JSON includes the winning rank.
    else:
        order_sql = {
            "freshest": "j.days_open ASC NULLS LAST, tech_priority(j.title) DESC, j.repost_count ASC, j.fit_score DESC, j.company_name ASC, j.job_hash",
            "newest": "j.days_open ASC NULLS LAST, tech_priority(j.title) DESC, j.first_seen_at DESC, j.fit_score DESC, j.job_hash",
            "score": "j.is_new_this_run DESC, j.fit_score DESC, j.days_open ASC, j.company_name ASC",
            "company": f"j.company_name ASC, {RETAINED_SQL}, j.days_open ASC, j.fit_score DESC",
        }.get(sort, "j.fit_score DESC, j.days_open ASC")
        if sort != "company":
            order_sql = f"{RETAINED_SQL}, {order_sql}"
        # Plain browsing has no text callbacks or grouping to amortize a full window sort.
        if not filtered and _SEARCH_PREDICATE not in where_sql:
            total = conn.execute(f"SELECT COUNT(*) {source}", params).fetchone()[0]
            rows = conn.execute(f"SELECT {cols} {source} ORDER BY {order_sql} LIMIT ? OFFSET ?",
                                params + [limit, offset])
            return [dict(row) for row in rows], total

    # Count and page the same narrow set. The left join preserves the total even
    # past the last page, without running all search predicates a second time.
    records = conn.execute(
        f"""
        WITH matches AS (
            SELECT {key} AS job_id, ROW_NUMBER() OVER (ORDER BY {order_sql}) AS position
            {source}
        )
        SELECT {cols}, tally.total AS matched_total
        FROM (SELECT COUNT(*) AS total FROM matches) tally
        LEFT JOIN matches m ON m.position > ? AND m.position <= ? + ?
        LEFT JOIN jobs j ON j.rowid = m.job_id
        LEFT JOIN companies c ON c.name = j.company_name
        ORDER BY m.position
        """,
        params + [offset, offset, limit],
    ).fetchall()
    total = records[0]["matched_total"]
    rows = []
    if limit and offset < total:
        for record in records:
            row = dict(record)
            del row["matched_total"]
            rows.append(row)
    return rows, total


_JOB_COLUMNS = f"{scout.SNAPSHOT_COLUMNS}, {RETAINED_SQL} AS source_retained, {WINDOW_UNKNOWN_SQL} AS source_window_unknown"


@app.get("/api/scout/snapshot")
def api_scout_snapshot():
    if not _is_live_index():
        raise HTTPException(404, "Career scout requires the live index")
    with closing(get_conn()) as conn:
        return scout.read_snapshot(conn)


class ScoutPlanRequest(BaseModel):
    goal: str = Field(..., max_length=scout_ai.GOAL_MAX_CHARS)


@app.get("/api/scout/plan/status")
def api_scout_plan_status():
    return Response(
        content=json.dumps(scout_ai.public_status()), media_type="application/json",
        headers={"Cache-Control": "no-store"},
    )


@app.post("/api/scout/plan")
def api_scout_plan(body: ScoutPlanRequest, request: Request):
    # The goal is forwarded once to the operator-configured provider; it is never stored or logged here.
    try:
        if not scout_ai.config()["enabled"]:
            raise scout_ai.PlannerError(404, "Server AI planning is not configured.")
        scout_ai.check_rate(client_ip(request))
        proposal = scout_ai.plan(body.goal)
    except scout_ai.PlannerError as exc:
        return Response(
            content=json.dumps({"detail": exc.message}), status_code=exc.status, media_type="application/json",
            headers={"Cache-Control": "no-store"},
        )
    return Response(
        content=json.dumps({"plan": proposal, "source": "server_ai", "model": scout_ai.config()["model"]}),
        media_type="application/json", headers={"Cache-Control": "no-store"},
    )


@app.get("/api/scout/feed.xml")
def api_scout_feed(
    request: Request,
    required: str = Query(..., max_length=160),
    preferred: str = Query("", max_length=160),
    excluded: str = Query("", max_length=160),
    freshness: str = "no_ghost",
    limit: int = Query(25, ge=1, le=100),
):
    if not _is_live_index():
        raise HTTPException(404, "Career scout requires the live index")
    try:
        must, want, avoid = scout.criteria(required, preferred, excluded)
        scout.freshness_allows({}, freshness)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
    with closing(get_conn()) as conn:
        result = scout.match_snapshot(scout.read_snapshot(conn), must, want, avoid, freshness)
    if not analytics.is_bot(request, rss=True):
        analytics.buffer.record("rss_hit", "scout")
    base = _feed_base_url()
    query = {"required": ",".join(must), "preferred": ",".join(want), "excluded": ",".join(avoid),
             "freshness": freshness, "limit": str(limit)}
    self_url = f"{base}/api/scout/feed.xml?{urlencode({k: v for k, v in query.items() if v})}"

    def text(value) -> str:
        return xml_escape(scout.xml_text(value), {'"': "&quot;"})

    items = []
    for match in result["matches"][:limit]:
        job = match["job"]
        # Only a validated, non-future index observation becomes pubDate; otherwise the element is omitted.
        first_seen = job["scout_first_seen_at"]
        details = [
            f"{job['company_name']} — {job['title']}",
            f"Location: {job['location'] or 'Not listed'}",
            "Matched: " + " · ".join(match["evidence"]),
        ]
        if want:
            details.append(f"Preferred {len(match['preferred_hits'])}/{len(want)}: {', '.join(match['preferred_hits']) or 'none'}")
        if match["excluded_not_found"]:
            details.append("Excluded phrases not found: " + ", ".join(match["excluded_not_found"]))
        if match["unclear_work_mode"]:
            details.append("Unclear work-mode mention, not counted: " + " · ".join(match["unclear_work_mode"]))
        age = f"{job['days_open']}{'+' if job.get('age_clamped') else ''}d" if job["days_open"] is not None else "age unknown"
        details.append(
            f"Date signal: {job['freshness_tier'] or 'Unknown'} · {age} · "
            + (f"first indexed {first_seen} (not a publication date)" if first_seen else "first indexed time unknown")
        )
        pub_date = (
            f"      <pubDate>{text(format_datetime(datetime.fromisoformat(first_seen)))}</pubDate>\n"
            if first_seen else ""
        )
        items.append(
            "    <item>\n"
            f"      <title>{text(job['company_name'] + ': ' + job['title'])}</title>\n"
            f"      <link>{text(job['url'])}</link>\n"
            f'      <guid isPermaLink="false">ghostless-scout:{text(job["job_hash"])}</guid>\n'
            + pub_date
            + f"      <description>{text(' | '.join(details))}</description>\n"
            "    </item>"
        )
    xml_doc = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<rss version="2.0" xmlns:atom="http://www.w3.org/2005/Atom">\n'
        "  <channel>\n"
        f"    <title>{text('Ghostless Scout · ' + ', '.join(must))}</title>\n"
        f"    <link>{text(base + '/')}</link>\n"
        f'    <atom:link href="{text(self_url)}" rel="self" type="application/rss+xml" />\n'
        "    <description>"
        + text(
            f"Literal-text matches among the {result['reviewed']} most recently indexed of {result['total_indexed']} "
            f"listings; {result['excluded_unverified_sources']} with failed or unknown source checks were skipped. "
            "Rules, not AI. Dates are index observations. Confirm availability with the employer."
        )
        + "</description>\n"
        "    <language>en-us</language>\n"
        f"    <lastBuildDate>{xml_escape(format_datetime(datetime.now(UTC)))}</lastBuildDate>\n"
        "    <ttl>60</ttl>\n"
        + ("\n".join(items) + "\n" if items else "")
        + "  </channel>\n"
        "</rss>\n"
    )
    # Criteria arrive in the URL and are never stored; ask shared caches not to keep them.
    return Response(content=xml_doc, media_type="application/rss+xml; charset=utf-8",
                    headers={"Cache-Control": "private, max-age=300"})


def _jobs_body(where_sql: str, params: tuple, sort: str, grouped: bool, page: int, page_size: int) -> tuple[bytes, int]:
    with closing(get_conn()) as conn:
        conn.execute("BEGIN")
        rows, total = _query_job_rows(
            conn, cols=_JOB_COLUMNS, where_sql=where_sql, params=list(params), sort=sort,
            one_per_company=grouped, limit=page_size, offset=(page - 1) * page_size,
        )
        active = conn.execute(
            f"SELECT EXISTS(SELECT 1 FROM jobs WHERE status='NEW' AND {visible_jobs_sql()})"
        ).fetchone()[0]
    return JSONResponse({
        "mode": _runtime_mode(), "index_state": _inventory_state(active),
        "total": total, "page": page, "page_size": page_size,
        "items": [{**r, "url": _safe_http_url(r["url"]), "location": normalize_location(r["location"])}
                  for r in rows],
    }).body, total


_JOB_LOCK_GUARD = threading.Lock()
_JOB_LOCKS = {}


@contextmanager
def _job_cache_lock(key: tuple):
    with _JOB_LOCK_GUARD:
        entry = _JOB_LOCKS.get(key)
        lock, users = entry if entry else (threading.Lock(), 0)
        _JOB_LOCKS[key] = (lock, users + 1)

    try:
        with lock:
            yield
    finally:
        with _JOB_LOCK_GUARD:
            lock, users = _JOB_LOCKS[key]
            if users == 1:
                del _JOB_LOCKS[key]
            else:
                _JOB_LOCKS[key] = (lock, users - 1)


@lru_cache(maxsize=128)
def _cached_jobs(path: Path, generation: int, minute: int, query: tuple, compress: bool) -> tuple[bytes, int]:
    content, total = _jobs_body(*query)
    return (zlib.compress(content, level=1) if compress else content), total


@app.get("/api/jobs")
def api_jobs(
    request: Request,
    q: str = "",
    tier: str = "",
    loc: str = "",
    lane: str = "",
    status: str = "NEW",
    freshness: str = "",
    hide_applied: bool = False,
    one_per_company: bool = False,
    min_score: int = 0,
    only_new: bool = False,
    company: str = "",
    sort: str = "score",
    page: int = Query(1, ge=1),
    page_size: int = Query(50, ge=10, le=200),
    filters: _DiscoveryQuery = _NO_FILTERS,
):
    where_sql, params = _build_jobs_where(
        q=q,
        tier=tier,
        loc=loc,
        lane=lane,
        status=status,
        freshness=freshness,
        hide_applied=hide_applied,
        min_score=min_score,
        only_new=only_new,
        company=company,
        filters=filters,
    )

    if q.strip() and not _is_bot_request(request):
        saas.RUNTIME.record_event("searches")
    query = (where_sql, tuple(params), sort, one_per_company and not company, page, page_size)
    body = None
    if request.state.cacheable_index and _cacheable_index_read(request):
        # Serialize identical misses, not the whole index. Dirty generations may change between batches.
        with closing(get_conn()) as conn:
            generation, dirty = conn.execute("SELECT generation, dirty FROM index_cache WHERE id=1").fetchone()
        if not dirty and not LIVE_INDEX_STATE["running"]:
            compress = os.getenv("JOBOS_COMPRESS_JOBS_CACHE") == "1"
            cache_key = (active_db_path(), generation, int(time.monotonic() // 60), query, compress)
            with _job_cache_lock(cache_key):
                content, total = _cached_jobs(*cache_key)
            # Compression is private to the LRU. Serve and hash the original JSON outside the lock.
            body = (zlib.decompress(content) if compress else content), total
    if body is None:
        body = _jobs_body(*query)
    content, total = body
    if page == 1 and q.strip() and not _is_bot_request(request):
        analytics.buffer.search(q, loc, total == 0)
    return _index_response(request, Response(content, media_type="application/json"))


@app.patch("/api/jobs/{job_hash}/status")
def api_update_job_status(job_hash: str, body: StatusPatch):
    st = body.status.upper()
    if st not in ("NEW", "SAVED", "APPLIED", "SKIPPED"):
        raise HTTPException(status_code=400, detail="Invalid status")
    if _is_live_index():
        return {"ok": True, "job_hash": job_hash, "status": st, "client_only": True}
    conn = get_conn()
    cur = conn.cursor()
    job = cur.execute("SELECT * FROM jobs WHERE job_hash = ?", (job_hash,)).fetchone()
    if not job:
        conn.close()
        raise HTTPException(status_code=404, detail="Job not found")

    cur.execute("UPDATE jobs SET status = ? WHERE job_hash = ?", (st, job_hash))
    if st == "APPLIED":
        now = utc_now()
        cur.execute(
            """
            INSERT OR REPLACE INTO applications (job_hash, company_name, title, url, applied_at, lane, resume_path, status, notes)
            VALUES (?, ?, ?, ?, ?, ?, '', 'APPLIED', 'Marked Applied in Ghostless UI')
        """,
            (job_hash, job["company_name"], job["title"], job["url"], now, job["apply_lane"]),
        )
        cur.execute(
            "UPDATE companies SET tracker_status = 'Applied' WHERE name = ? AND tracker_status = 'Not Applied'",
            (job["company_name"],),
        )
        try:
            append_to_job_tracker(job["company_name"], job["title"], job["location"], job["url"], "Applied")
        except Exception:
            pass
    conn.commit()
    conn.close()
    return {"ok": True, "job_hash": job_hash, "status": st}


@app.get("/api/companies")
def api_companies(
    request: Request,
    q: str = "",
    tier: str = "",
    ats: str = "",
    has_jobs: bool = False,
    page: int = Query(1, ge=1),
    page_size: int = Query(60, ge=10, le=500),
    picker: bool = False,
):
    conn = get_conn()
    conn.execute("BEGIN")
    cur = conn.cursor()
    if picker and request.state.cacheable_index:
        request.state.cacheable_index = not LIVE_INDEX_STATE["running"] and not cur.execute(
            "SELECT dirty FROM index_cache WHERE id=1"
        ).fetchone()[0]
    inventory = f"""
        WITH company_inventory AS (
            SELECT c.*, COALESCE(j.open_jobs, 0) AS visible_jobs_found
            FROM companies c
            LEFT JOIN (
                SELECT company_name, COUNT(*) AS open_jobs FROM jobs
                WHERE status = 'NEW' AND {visible_jobs_sql()}
                GROUP BY company_name
            ) j ON j.company_name = c.name
        )
    """
    where = ["1=1"]
    params = []

    if tier:
        where.append("tier LIKE ?")
        params.append(f"{tier}%")
    if ats == "api":
        where.append("ats_type != 'portal_only' AND check_status!='link_only'")
    elif ats == "link_only":
        where.append("check_status='link_only'")
    elif ats == "portal_only":
        where.append("(ats_type = 'portal_only' OR check_status='link_only')")
    elif ats:
        where.append("ats_type = ? AND check_status!='link_only'")
        params.append(ats)
    if has_jobs:
        where.append("visible_jobs_found > 0")
    if q.strip():
        like = f"%{q.strip().lower()}%"
        where.append("(LOWER(name) LIKE ? OR LOWER(domain) LIKE ? OR LOWER(market) LIKE ?)")
        params.extend([like, like, like])

    where_sql = " AND ".join(where)
    fields = "name, career_url" if picker else (
        "name, tier, domain, comp_band, market, career_url, ats_type, regions, "
        "conns, recs, tracker_status, health_ok, fail_streak, last_checked_at, truncated, check_status"
    )
    offset = (page - 1) * page_size
    rows = cur.execute(
        f"""
        {inventory}
        SELECT {fields}, visible_jobs_found AS jobs_found
        FROM company_inventory
        WHERE {where_sql}
        ORDER BY visible_jobs_found DESC, conns DESC, name ASC
        LIMIT ? OFFSET ?
    """,
        params + [page_size, offset],
    ).fetchall()
    # A complete first page already gives the total without grouping every job twice.
    total = len(rows)
    if offset or total == page_size:
        total = cur.execute(f"{inventory} SELECT COUNT(*) FROM company_inventory WHERE {where_sql}", params).fetchone()[0]
    conn.close()
    return _index_response(request, JSONResponse({
        "total": total, "page": page, "page_size": page_size,
        "items": [{**dict(r), "career_url": _safe_http_url(r["career_url"])} for r in rows],
    }))


@app.get("/api/companies/{company_name}/contacts")
def api_company_contacts(company_name: str):
    if _is_live_index():
        raise HTTPException(404, "Not Found")
    conn = get_conn()
    cur = conn.cursor()
    nc = norm_name(company_name)
    rows = cur.execute(
        """
        SELECT full_name, category, headline, linkedin_url, is_hiring_leader
        FROM contacts
        WHERE company_name = ? OR norm_company = ?
        ORDER BY is_hiring_leader DESC, full_name ASC
        LIMIT 100
    """,
        (company_name, nc),
    ).fetchall()
    comp = cur.execute(
        "SELECT name, tier, comp_band, career_url, conns, recs FROM companies WHERE name = ?", (company_name,)
    ).fetchone()
    conn.close()
    return {
        "company": {**dict(comp), "career_url": _safe_http_url(comp["career_url"])} if comp else {"name": company_name},
        "total": len(rows),
        "contacts": [{**dict(r), "linkedin_url": _safe_http_url(r["linkedin_url"])} for r in rows],
    }


@app.post("/api/companies")
async def api_add_company(req: AddCompanyRequest):
    """Dynamically add any new company, auto-fingerprint its ATS, and scan its live openings immediately."""
    import json
    import httpx

    name = req.name.strip()
    if not name:
        raise HTTPException(status_code=400, detail="Company name required")
    if _is_live_index():
        return {
            "ok": False,
            "client_only": True,
            "name": name,
            "ats_type": "portal_only",
            "jobs_added": 0,
            "message": "Public Live Index refreshes 200+ verified ATS boards automatically every 6h. Run Ghostless locally to add private boards.",
        }
    url = _safe_http_url(req.career_url)
    if req.career_url and not career_host(url):
        raise HTTPException(422, "A public HTTPS career URL is required.")
    if url and not _is_demo():
        try:
            await public_address(career_host(url))
        except (scout_ai.PlannerError, ValueError) as exc:
            raise HTTPException(422, "The career host must resolve to a public address.") from exc
    ats_type, cfg = detect_ats_from_url(url)
    cfgs = [cfg] if cfg else []

    # Auto-probe ATS if not already detected from URL (disabled in public demo to avoid outbound SSRF)
    if ats_type == "portal_only" and not _is_demo():
        sem = asyncio.Semaphore(5)
        async with httpx.AsyncClient(
            headers={"User-Agent": "Mozilla/5.0 Chrome/131.0"}, follow_redirects=False, trust_env=False
        ) as client:
            res = await probe_company(client, sem, {"name": name, "career_url": url})
            if res:
                _, ats_type, cfgs = res

    now = utc_now()
    conn = get_conn()
    cur = conn.cursor()
    cur.execute(
        """
        INSERT OR REPLACE INTO companies (
            name, norm_name, tier, domain, comp_band, market, career_url,
            ats_type, ats_configs_json, regions, tracker_status, updated_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'Global', 'Not Applied', ?)
    """,
        (
            name,
            norm_name(name),
            req.tier,
            req.domain,
            req.comp_band,
            req.market,
            url or f"https://www.google.com/search?q={name}+careers",
            ats_type,
            json.dumps(cfgs),
            now,
        ),
    )
    conn.commit()

    # Instant live scan of the new company if ATS API detected (disabled in public demo)
    jobs_added = 0
    if ats_type != "portal_only" and cfgs and not _is_demo():
        comp_row = dict(cur.execute("SELECT * FROM companies WHERE name = ?", (name,)).fetchone())
        async with httpx.AsyncClient(
            headers={"User-Agent": "Mozilla/5.0 Chrome/131.0"}, follow_redirects=False, trust_env=False
        ) as client:
            _, _, raw_jobs, ok = await fetch_feed(client, {}, asyncio.Semaphore(4), comp_row, cfgs[0])
        if ok or raw_jobs:
            for j in raw_jobs:
                sc, lbl, lane, wmode, reasons = score_job(comp_row, j.get("title", ""), j.get("location", ""), ats_type)
                if sc < 0:
                    continue
                jh = make_job_hash(name, j["title"], j["url"])
                cur.execute(
                    """
                    INSERT OR IGNORE INTO jobs (
                        job_hash, company_name, tier, ats_type, title, location, region, url,
                        posted_at, first_seen_at, last_seen_at, fit_score, fit_label, apply_lane, status, is_new_this_run,
                        work_mode, fit_reasons
                    ) VALUES (?, ?, ?, ?, ?, ?, 'Global', ?, ?, ?, ?, ?, ?, ?, 'NEW', 1, ?, ?)
                """,
                    (
                        jh,
                        name,
                        req.tier,
                        ats_type,
                        j["title"],
                        j.get("location", ""),
                        j["url"],
                        j.get("posted_at", ""),
                        now,
                        now,
                        sc,
                        lbl,
                        lane,
                        wmode,
                        reasons,
                    ),
                )
                jobs_added += 1
            cur.execute(
                "UPDATE companies SET jobs_found = ?, last_checked_at = ?, health_ok = ? WHERE name = ?",
                (jobs_added, now, int(ok), name),
            )
            conn.commit()
    conn.close()
    return {"ok": True, "name": name, "ats_type": ats_type, "jobs_added": jobs_added}


async def _bg_scan():
    SCAN_STATE["running"] = True
    SCAN_STATE["error"] = None
    try:
        sync_master_and_existing_feeds()
        res = await run_full_scan(max_concurrency=60)
        SCAN_STATE["last_result"] = res
    except Exception as exc:
        logger.error("Background scan failed (%s)", type(exc).__name__)
        SCAN_STATE["error"] = "scan_failed"
    finally:
        SCAN_STATE["running"] = False


@app.post("/api/scan")
async def api_trigger_scan():
    if _is_live_index():
        return {
            "started": False,
            "live_index": True,
            "indexing": _public_index_state(),
            "message": "Live Public Index automatically refreshes 200+ verified ATS boards every 6 hours in the background.",
        }
    if _is_demo():
        return {
            "started": False,
            "demo": True,
            "message": "Public demo uses zero-PII synthetic ATS data (10 companies, 14 roles). Run `ghostless scan` locally for 1,300+ live career APIs.",
        }
    if SCAN_STATE["running"]:
        return {"started": False, "message": "Scan already in progress"}
    asyncio.create_task(_bg_scan())
    return {"started": True}


@app.get("/api/scan/status")
def api_scan_status():
    return {**SCAN_STATE, "error": "scan_failed" if SCAN_STATE.get("error") else None,
            "mode": _runtime_mode(), "indexing": _public_index_state()}


@app.post("/api/apply/{job_hash}")
async def api_auto_apply_one(job_hash: str, req: ApplyRequest):
    conn = get_conn()
    cur = conn.cursor()
    job = cur.execute(f"SELECT * FROM jobs WHERE job_hash = ? AND {visible_jobs_sql()}", (job_hash,)).fetchone()
    if not job:
        conn.close()
        raise HTTPException(status_code=404, detail="Job not found")
    if job["ats_type"] not in ("greenhouse", "ashby", "lever"):
        conn.close()
        return {"status": "PORTAL_ONLY", "note": f"ATS '{job['ats_type']}' requires direct portal apply"}

    if _is_demo() or _is_live_index():
        conn.close()
        return {
            "status": "DEMO_DRY_RUN",
            "note": (
                f"Simulated {job['ats_type'].title()} dry-run for {job['company_name']} — {job['title']} "
                "(name, email, resume & links pre-filled; submit disabled in public web mode). "
                "Run `ghostless serve` locally with Playwright for live autofill."
            ),
        }

    try:
        from playwright.async_api import async_playwright
    except ImportError:
        conn.close()
        return {
            "status": "PLAYWRIGHT_MISSING",
            "note": "Playwright is not installed in this environment. Run `pip install playwright && playwright install chromium` locally.",
        }

    profile = load_profile()
    async with async_playwright() as p:
        browser = await p.chromium.launch(headless=True)
        context = await browser.new_context(viewport={"width": 1280, "height": 900})
        page = await context.new_page()
        try:
            st, note = await fill_ats_form(page, job["ats_type"], job["url"], profile, live=req.live)
        except Exception as e:
            st, note = ("FAILED", str(e)[:120])
        await browser.close()

    if req.live and st == "APPLIED":
        now = utc_now()
        cur.execute(
            """
            INSERT OR REPLACE INTO applications (job_hash, company_name, title, url, applied_at, lane, resume_path, status, notes)
            VALUES (?, ?, ?, ?, ?, 'AUTO_FORM', ?, 'APPLIED', ?)
        """,
            (job_hash, job["company_name"], job["title"], job["url"], now, profile["resume_default"], note),
        )
        cur.execute("UPDATE jobs SET status = 'APPLIED' WHERE job_hash = ?", (job_hash,))
        cur.execute(
            "UPDATE companies SET tracker_status = 'Applied' WHERE name = ? AND tracker_status = 'Not Applied'",
            (job["company_name"],),
        )
        try:
            append_to_job_tracker(job["company_name"], job["title"], job["location"], job["url"], "Applied")
        except Exception:
            pass
        conn.commit()
    conn.close()
    return {"status": st, "note": note}
