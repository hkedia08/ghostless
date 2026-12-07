import asyncio
import csv
import io
import json
import os
import re
import shutil
import tempfile
import threading
import uuid
from contextlib import asynccontextmanager
from pathlib import Path
from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, PlainTextResponse
from pydantic import BaseModel, Field
from .db import (
    init_db,
    get_conn,
    get_stats,
    utc_now,
    ROOT_DIR,
    active_db_path,
    set_session_db_path,
    reset_session_db_path,
)
from .bootstrap import sync_master_and_existing_feeds, norm_name, detect_ats_from_url, probe_company, run_ats_discovery
from .scanner import run_full_scan, fetch_feed, score_job, make_job_hash
from .applier import append_to_job_tracker, fill_ats_form, load_profile

UI_PATH = ROOT_DIR / "jobos" / "ui" / "index.html"
SCAN_STATE = {"running": False, "last_result": None, "error": None}

_DEMO_COOKIE = "ghostless_demo_sid"
_DEMO_SID_RE = re.compile(r"^[0-9a-f]{32}$")
_DEMO_MAX_SESSIONS = 128
_DEMO_LOCK = threading.Lock()


def _is_demo() -> bool:
    return os.environ.get("JOBOS_DEMO") == "1"


def _demo_sessions_dir() -> Path:
    base = os.environ.get("JOBOS_DEMO_SESSIONS_DIR", "").strip()
    return Path(base) if base else (Path(tempfile.gettempdir()) / "ghostless_demo_sessions")


def _ensure_demo_template() -> Path:
    sdir = _demo_sessions_dir()
    sdir.mkdir(parents=True, exist_ok=True)
    tmpl = sdir / "_template.db"
    if tmpl.exists() and tmpl.stat().st_size > 0:
        return tmpl
    with _DEMO_LOCK:
        if tmpl.exists() and tmpl.stat().st_size > 0:
            return tmpl
        staging = sdir / f"_template_build_{uuid.uuid4().hex[:8]}.db"
        tok = set_session_db_path(staging)
        try:
            from .demo_seed import seed_demo_db
            seed_demo_db()
            conn = get_conn()
            conn.execute("PRAGMA wal_checkpoint(TRUNCATE);")
            conn.execute("PRAGMA journal_mode=DELETE;")
            conn.close()
        finally:
            reset_session_db_path(tok)
        staging.replace(tmpl)
        for ext in ("-wal", "-shm"):
            p = Path(str(staging) + ext)
            if p.exists():
                p.unlink(missing_ok=True)
    return tmpl


def _resolve_demo_session(cookie_sid: str | None) -> tuple[str, Path, bool]:
    sdir = _demo_sessions_dir()
    tmpl = _ensure_demo_template()
    is_new = not (cookie_sid and _DEMO_SID_RE.match(cookie_sid))
    sid = cookie_sid if not is_new else uuid.uuid4().hex
    db_file = sdir / f"{sid}.db"
    if not db_file.exists():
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
        try:
            db_file.touch()
        except OSError:
            pass
    return sid, db_file, is_new


@asynccontextmanager
async def _lifespan(_app: FastAPI):
    init_db()
    if _is_demo():
        _ensure_demo_template()
        from .demo_seed import seed_demo_db
        conn = get_conn()
        has_jobs = conn.execute("SELECT COUNT(*) FROM jobs").fetchone()[0]
        conn.close()
        if has_jobs == 0:
            seed_demo_db()
    scheduler_task = None
    if os.environ.get("JOBOS_DISABLE_SCHEDULER") != "1":
        scheduler_task = asyncio.create_task(_daily_scheduler_loop())
    try:
        yield
    finally:
        if scheduler_task is not None:
            scheduler_task.cancel()
            try:
                await scheduler_task
            except asyncio.CancelledError:
                pass


app = FastAPI(title="JobOS API", version="2.0.0", lifespan=_lifespan)


@app.middleware("http")
async def _security_headers(request: Request, call_next):
    tok = None
    new_sid = None
    if _is_demo() and request.url.path != "/healthz":
        sid, db_file, is_new = _resolve_demo_session(request.cookies.get(_DEMO_COOKIE))
        tok = set_session_db_path(db_file)
        if is_new:
            new_sid = sid
    try:
        response = await call_next(request)
    finally:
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
    response.headers.setdefault("Referrer-Policy", "no-referrer")
    response.headers.setdefault("X-Frame-Options", "SAMEORIGIN")
    return response


class StatusPatch(BaseModel):
    status: str  # NEW, SAVED, APPLIED, SKIPPED


class ApplyRequest(BaseModel):
    live: bool = False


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


@app.get("/", response_class=HTMLResponse)
def serve_ui():
    if not UI_PATH.exists():
        raise HTTPException(status_code=404, detail="UI not found")
    return UI_PATH.read_text(encoding="utf-8")


@app.get("/healthz")
def api_healthz():
    conn = get_conn()
    try:
        jobs = conn.execute("SELECT COUNT(*) FROM jobs WHERE status = 'NEW'").fetchone()[0]
        companies = conn.execute("SELECT COUNT(*) FROM companies").fetchone()[0]
    finally:
        conn.close()
    return {"ok": True, "companies": companies, "active_jobs": jobs, "scan_running": SCAN_STATE["running"]}


@app.get("/api/export/csv", response_class=PlainTextResponse)
def api_export_csv(status: str = "NEW", min_score: int = 60, limit: int = Query(500, ge=1, le=5000)):
    conn = get_conn()
    try:
        rows = conn.execute(
            """
            SELECT company_name, tier, title, location, region, work_mode, fit_score, fit_label,
                   apply_lane, age_days, posted_at, url
            FROM jobs
            WHERE (? = 'ALL' OR status = ?) AND fit_score >= ?
            ORDER BY fit_score DESC, age_days ASC
            LIMIT ?
            """,
            (status, status, min_score, limit),
        ).fetchall()
    finally:
        conn.close()
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(["company", "tier", "title", "location", "region", "work_mode", "fit_score", "fit_label", "apply_lane", "age_days", "posted_at", "url"])
    for r in rows:
        writer.writerow(list(r))
    return PlainTextResponse(
        buf.getvalue(),
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": 'attachment; filename="jobos-jobs.csv"'},
    )


def _prefs_file() -> Path:
    if _is_demo():
        return active_db_path().with_suffix(".prefs.json")
    return ROOT_DIR / "jobos" / "profile.json"


@app.get("/api/preferences")
def api_get_preferences():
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
    p = _prefs_file()
    p.parent.mkdir(parents=True, exist_ok=True)
    data = json.loads(p.read_text(encoding="utf-8")) if p.exists() else {}
    data["preferences"] = {
        "include_keywords": [w.strip() for w in body.include_keywords if w.strip()],
        "exclude_keywords": [w.strip() for w in body.exclude_keywords if w.strip()],
        "strong_skills": [w.strip() for w in body.strong_skills if w.strip()],
        "allow_us_only": bool(body.allow_us_only),
    }
    p.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    return {"ok": True, "preferences": data["preferences"]}


@app.get("/api/stats")
def api_stats():
    conn = get_conn()
    cur = conn.cursor()
    stats = get_stats()
    stats["saved_jobs"] = cur.execute("SELECT COUNT(*) FROM jobs WHERE status = 'SAVED'").fetchone()[0]
    stats["skipped_jobs"] = cur.execute("SELECT COUNT(*) FROM jobs WHERE status = 'SKIPPED'").fetchone()[0]
    stats["to_apply_jobs"] = cur.execute("SELECT COUNT(*) FROM jobs WHERE status = 'NEW'").fetchone()[0]
    stats["auto_form_jobs"] = cur.execute("SELECT COUNT(*) FROM jobs WHERE status = 'NEW' AND apply_lane = 'AUTO_FORM'").fetchone()[0]
    stats["contacts_total"] = cur.execute("SELECT COUNT(*) FROM contacts").fetchone()[0]
    stats["tier_breakdown"] = [
        {"tier": r[0], "total": r[1], "api": r[2], "open_jobs": r[3]}
        for r in cur.execute("""
            SELECT c.tier,
                   COUNT(DISTINCT c.id) AS total,
                   SUM(CASE WHEN c.ats_type != 'portal_only' THEN 1 ELSE 0 END) AS api,
                   COALESCE(SUM(c.jobs_found), 0) AS open_jobs
            FROM companies c
            GROUP BY c.tier
            ORDER BY c.tier
        """).fetchall()
    ]
    last_run = cur.execute("SELECT * FROM runs ORDER BY id DESC LIMIT 1").fetchone()
    stats["last_run"] = dict(last_run) if last_run else None
    stats["scan_running"] = SCAN_STATE["running"]
    conn.close()
    return stats


@app.get("/api/jobs")
def api_jobs(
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
):
    conn = get_conn()
    cur = conn.cursor()

    where = ["1=1"]
    params = []

    if status and status != "ALL":
        where.append("j.status = ?")
        params.append(status)
    if tier:
        where.append("j.tier LIKE ?")
        params.append(f"{tier}%")
    if lane:
        where.append("j.apply_lane = ?")
        params.append(lane)
    if freshness == "1d":
        where.append("j.age_days <= 1")
    elif freshness == "3d":
        where.append("j.age_days <= 3")
    elif freshness == "7d":
        where.append("j.age_days <= 7")
    elif freshness == "no_ghost":
        where.append("(j.age_days < 30 OR j.age_days >= 900)")
    if hide_applied:
        where.append("c.tracker_status NOT IN ('Applied', 'Applied (+Referral)', 'Interviewing', 'Rejected', 'Offer')")
    if min_score > 0:
        where.append("j.fit_score >= ?")
        params.append(min_score)
    if only_new:
        where.append("j.is_new_this_run = 1")
    if company:
        where.append("j.company_name = ?")
        params.append(company)
    if q.strip():
        like = f"%{q.strip().lower()}%"
        where.append("(LOWER(j.company_name) LIKE ? OR LOWER(j.title) LIKE ? OR LOWER(j.location) LIKE ? OR LOWER(c.domain) LIKE ?)")
        params.extend([like, like, like, like])
    if loc == "india":
        where.append("(LOWER(j.location) LIKE '%india%' OR LOWER(j.location) LIKE '%bengaluru%' OR LOWER(j.location) LIKE '%bangalore%' OR LOWER(j.location) LIKE '%hyderabad%' OR LOWER(j.location) LIKE '%pune%' OR LOWER(j.location) LIKE '%gurgaon%' OR LOWER(j.location) LIKE '%gurugram%' OR LOWER(j.location) LIKE '%mumbai%' OR LOWER(j.location) LIKE '%noida%' OR LOWER(j.location) LIKE '%chennai%')")
    elif loc == "remote":
        where.append("(LOWER(j.location) LIKE '%remote%' OR LOWER(j.location) LIKE '%anywhere%' OR LOWER(j.location) LIKE '%global%')")
    elif loc == "hubs":
        where.append("(LOWER(j.location) LIKE '%london%' OR LOWER(j.location) LIKE '%dublin%' OR LOWER(j.location) LIKE '%amsterdam%' OR LOWER(j.location) LIKE '%berlin%' OR LOWER(j.location) LIKE '%zurich%' OR LOWER(j.location) LIKE '%singapore%' OR LOWER(j.location) LIKE '%dubai%' OR LOWER(j.location) LIKE '%toronto%')")

    where_sql = " AND ".join(where)
    order_sql = {
        "score": "j.is_new_this_run DESC, j.fit_score DESC, j.age_days ASC, j.company_name ASC",
        "newest": "j.age_days ASC, j.first_seen_at DESC, j.fit_score DESC",
        "company": "j.company_name ASC, j.fit_score DESC",
    }.get(sort, "j.fit_score DESC")

    offset = (page - 1) * page_size
    if one_per_company:
        cte = f"""
            WITH ranked AS (
                SELECT j.job_hash, j.company_name, j.tier, j.ats_type, j.title, j.location, j.region, j.url,
                       j.posted_at, j.first_seen_at, j.fit_score, j.fit_label, j.apply_lane, j.status, j.is_new_this_run,
                       j.age_days, j.work_mode, j.fit_reasons, j.salary_text,
                       c.domain, c.comp_band, c.conns, c.recs, c.tracker_status,
                       ROW_NUMBER() OVER (PARTITION BY j.company_name ORDER BY j.fit_score DESC, j.age_days ASC) AS rn
                FROM jobs j
                JOIN companies c ON c.name = j.company_name
                WHERE {where_sql}
            )
        """
        total = cur.execute(cte + "SELECT COUNT(*) FROM ranked WHERE rn = 1", params).fetchone()[0]
        rows = cur.execute(cte + "SELECT * FROM ranked WHERE rn = 1 ORDER BY fit_score DESC, age_days ASC, company_name ASC LIMIT ? OFFSET ?", params + [page_size, offset]).fetchall()
    else:
        total = cur.execute(f"SELECT COUNT(*) FROM jobs j JOIN companies c ON c.name = j.company_name WHERE {where_sql}", params).fetchone()[0]
        rows = cur.execute(f"""
            SELECT j.job_hash, j.company_name, j.tier, j.ats_type, j.title, j.location, j.region, j.url,
                   j.posted_at, j.first_seen_at, j.fit_score, j.fit_label, j.apply_lane, j.status, j.is_new_this_run,
                   j.age_days, j.work_mode, j.fit_reasons, j.salary_text,
                   c.domain, c.comp_band, c.conns, c.recs, c.tracker_status
            FROM jobs j
            JOIN companies c ON c.name = j.company_name
            WHERE {where_sql}
            ORDER BY {order_sql}
            LIMIT ? OFFSET ?
        """, params + [page_size, offset]).fetchall()
    conn.close()
    return {"total": total, "page": page, "page_size": page_size, "items": [dict(r) for r in rows]}


@app.patch("/api/jobs/{job_hash}/status")
def api_update_job_status(job_hash: str, body: StatusPatch):
    st = body.status.upper()
    if st not in ("NEW", "SAVED", "APPLIED", "SKIPPED"):
        raise HTTPException(status_code=400, detail="Invalid status")
    conn = get_conn()
    cur = conn.cursor()
    job = cur.execute("SELECT * FROM jobs WHERE job_hash = ?", (job_hash,)).fetchone()
    if not job:
        conn.close()
        raise HTTPException(status_code=404, detail="Job not found")

    cur.execute("UPDATE jobs SET status = ? WHERE job_hash = ?", (st, job_hash))
    if st == "APPLIED":
        now = utc_now()
        cur.execute("""
            INSERT OR REPLACE INTO applications (job_hash, company_name, title, url, applied_at, lane, resume_path, status, notes)
            VALUES (?, ?, ?, ?, ?, ?, '', 'APPLIED', 'Marked Applied in JobOS UI')
        """, (job_hash, job["company_name"], job["title"], job["url"], now, job["apply_lane"]))
        cur.execute("UPDATE companies SET tracker_status = 'Applied' WHERE name = ? AND tracker_status = 'Not Applied'", (job["company_name"],))
        try:
            append_to_job_tracker(job["company_name"], job["title"], job["location"], job["url"], "Applied")
        except Exception:
            pass
    conn.commit()
    conn.close()
    return {"ok": True, "job_hash": job_hash, "status": st}


@app.get("/api/companies")
def api_companies(
    q: str = "",
    tier: str = "",
    ats: str = "",
    has_jobs: bool = False,
    page: int = Query(1, ge=1),
    page_size: int = Query(60, ge=10, le=200),
):
    conn = get_conn()
    cur = conn.cursor()
    where = ["1=1"]
    params = []

    if tier:
        where.append("tier LIKE ?")
        params.append(f"{tier}%")
    if ats == "api":
        where.append("ats_type != 'portal_only'")
    elif ats == "portal_only":
        where.append("ats_type = 'portal_only'")
    elif ats:
        where.append("ats_type = ?")
        params.append(ats)
    if has_jobs:
        where.append("jobs_found > 0")
    if q.strip():
        like = f"%{q.strip().lower()}%"
        where.append("(LOWER(name) LIKE ? OR LOWER(domain) LIKE ? OR LOWER(market) LIKE ?)")
        params.extend([like, like, like])

    where_sql = " AND ".join(where)
    total = cur.execute(f"SELECT COUNT(*) FROM companies WHERE {where_sql}", params).fetchone()[0]
    offset = (page - 1) * page_size
    rows = cur.execute(f"""
        SELECT name, tier, domain, comp_band, market, career_url, ats_type, regions,
               conns, recs, tracker_status, health_ok, fail_streak, last_checked_at, jobs_found
        FROM companies
        WHERE {where_sql}
        ORDER BY jobs_found DESC, conns DESC, name ASC
        LIMIT ? OFFSET ?
    """, params + [page_size, offset]).fetchall()
    conn.close()
    return {"total": total, "page": page, "page_size": page_size, "items": [dict(r) for r in rows]}


@app.get("/api/companies/{company_name}/contacts")
def api_company_contacts(company_name: str):
    conn = get_conn()
    cur = conn.cursor()
    nc = norm_name(company_name)
    rows = cur.execute("""
        SELECT full_name, category, headline, linkedin_url, is_hiring_leader
        FROM contacts
        WHERE company_name = ? OR norm_company = ?
        ORDER BY is_hiring_leader DESC, full_name ASC
        LIMIT 100
    """, (company_name, nc)).fetchall()
    comp = cur.execute("SELECT name, tier, comp_band, career_url, conns, recs FROM companies WHERE name = ?", (company_name,)).fetchone()
    conn.close()
    return {
        "company": dict(comp) if comp else {"name": company_name},
        "total": len(rows),
        "contacts": [dict(r) for r in rows],
    }


@app.post("/api/companies")
async def api_add_company(req: AddCompanyRequest):
    """Dynamically add any new company, auto-fingerprint its ATS, and scan its live openings immediately."""
    import json
    import httpx
    name = req.name.strip()
    if not name:
        raise HTTPException(status_code=400, detail="Company name required")
    url = req.career_url.strip()
    ats_type, cfg = detect_ats_from_url(url)
    cfgs = [cfg] if cfg else []

    # Auto-probe ATS if not already detected from URL (disabled in public demo to avoid outbound SSRF)
    if ats_type == "portal_only" and not _is_demo():
        sem = asyncio.Semaphore(5)
        async with httpx.AsyncClient(headers={"User-Agent": "Mozilla/5.0 Chrome/131.0"}, follow_redirects=True) as client:
            res = await probe_company(client, sem, {"name": name, "career_url": url})
            if res:
                _, ats_type, cfgs = res

    now = utc_now()
    conn = get_conn()
    cur = conn.cursor()
    cur.execute("""
        INSERT OR REPLACE INTO companies (
            name, norm_name, tier, domain, comp_band, market, career_url,
            ats_type, ats_configs_json, regions, tracker_status, updated_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'Global', 'Not Applied', ?)
    """, (name, norm_name(name), req.tier, req.domain, req.comp_band, req.market,
          url or f"https://www.google.com/search?q={name}+careers", ats_type, json.dumps(cfgs), now))
    conn.commit()

    # Instant live scan of the new company if ATS API detected (disabled in public demo)
    jobs_added = 0
    if ats_type != "portal_only" and cfgs and not _is_demo():
        comp_row = dict(cur.execute("SELECT * FROM companies WHERE name = ?", (name,)).fetchone())
        async with httpx.AsyncClient(headers={"User-Agent": "Mozilla/5.0 Chrome/131.0"}, follow_redirects=True) as client:
            _, _, raw_jobs, ok = await fetch_feed(client, {}, asyncio.Semaphore(4), comp_row, cfgs[0])
        if ok:
            for j in raw_jobs:
                sc, lbl, lane, wmode, reasons = score_job(comp_row, j.get("title", ""), j.get("location", ""), ats_type)
                if sc < 0:
                    continue
                jh = make_job_hash(name, j["title"], j["url"])
                cur.execute("""
                    INSERT OR IGNORE INTO jobs (
                        job_hash, company_name, tier, ats_type, title, location, region, url,
                        posted_at, first_seen_at, last_seen_at, fit_score, fit_label, apply_lane, status, is_new_this_run,
                        work_mode, fit_reasons
                    ) VALUES (?, ?, ?, ?, ?, ?, 'Global', ?, ?, ?, ?, ?, ?, ?, 'NEW', 1, ?, ?)
                """, (jh, name, req.tier, ats_type, j["title"], j.get("location", ""), j["url"], j.get("posted_at", ""), now, now, sc, lbl, lane, wmode, reasons))
                jobs_added += 1
            cur.execute("UPDATE companies SET jobs_found = ?, last_checked_at = ? WHERE name = ?", (jobs_added, now, name))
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
    except Exception as e:
        SCAN_STATE["error"] = str(e)
    finally:
        SCAN_STATE["running"] = False


@app.post("/api/scan")
async def api_trigger_scan():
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
    return SCAN_STATE


@app.post("/api/apply/{job_hash}")
async def api_auto_apply_one(job_hash: str, req: ApplyRequest):
    conn = get_conn()
    cur = conn.cursor()
    job = cur.execute("SELECT * FROM jobs WHERE job_hash = ?", (job_hash,)).fetchone()
    if not job:
        conn.close()
        raise HTTPException(status_code=404, detail="Job not found")
    if job["ats_type"] not in ("greenhouse", "ashby", "lever"):
        conn.close()
        return {"status": "PORTAL_ONLY", "note": f"ATS '{job['ats_type']}' requires direct portal apply"}

    if _is_demo():
        conn.close()
        return {
            "status": "DEMO_DRY_RUN",
            "note": (
                f"Simulated {job['ats_type'].title()} dry-run for {job['company_name']} — {job['title']} "
                "(name, email, resume & links pre-filled; submit disabled in public demo). "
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
        cur.execute("""
            INSERT OR REPLACE INTO applications (job_hash, company_name, title, url, applied_at, lane, resume_path, status, notes)
            VALUES (?, ?, ?, ?, ?, 'AUTO_FORM', ?, 'APPLIED', ?)
        """, (job_hash, job["company_name"], job["title"], job["url"], now, profile["resume_default"], note))
        cur.execute("UPDATE jobs SET status = 'APPLIED' WHERE job_hash = ?", (job_hash,))
        cur.execute("UPDATE companies SET tracker_status = 'Applied' WHERE name = ? AND tracker_status = 'Not Applied'", (job["company_name"],))
        try:
            append_to_job_tracker(job["company_name"], job["title"], job["location"], job["url"], "Applied")
        except Exception:
            pass
        conn.commit()
    conn.close()
    return {"status": st, "note": note}
