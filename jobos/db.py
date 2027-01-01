import os
import sqlite3
import json
import logging
import threading
from collections import Counter
from contextvars import ContextVar, Token
from functools import lru_cache
from pathlib import Path
from datetime import datetime, UTC

ROOT_DIR = Path(__file__).resolve().parent.parent
STATE_DIR = ROOT_DIR / "state"
REPORTS_DIR = ROOT_DIR / "reports"
DB_PATH = STATE_DIR / "jobos.db"

_SESSION_DB_PATH: ContextVar[Path | None] = ContextVar("_SESSION_DB_PATH", default=None)


def set_session_db_path(path: Path | None) -> Token:
    """Bind a per-request SQLite path (used for isolated multi-visitor demo sandboxes)."""
    return _SESSION_DB_PATH.set(path)


def reset_session_db_path(token: Token) -> None:
    _SESSION_DB_PATH.reset(token)


def active_db_path() -> Path:
    """Resolve active SQLite path (honors per-session sandbox, JOBOS_DB_PATH, or default)."""
    session_path = _SESSION_DB_PATH.get()
    if session_path is not None:
        return session_path
    env_path = os.environ.get("JOBOS_DB_PATH", "").strip()
    return Path(env_path) if env_path else DB_PATH


def _load_profile_paths() -> dict:
    p = ROOT_DIR / "jobos" / "profile.json"
    if not p.exists():
        return {}
    try:
        return json.loads(p.read_text(encoding="utf-8")).get("paths", {}) or {}
    except Exception:
        return {}


_PROFILE_PATHS = _load_profile_paths()
MASTER_XLSX = Path(
    os.environ.get("JOBOS_MASTER_XLSX") or _PROFILE_PATHS.get("master_xlsx") or (STATE_DIR / "master_companies.xlsx")
)
TRACKER_XLSX = Path(
    os.environ.get("JOBOS_TRACKER_XLSX") or _PROFILE_PATHS.get("tracker_xlsx") or (STATE_DIR / "job_tracker.xlsx")
)
LINKEDIN_XLSX = Path(
    os.environ.get("JOBOS_LINKEDIN_XLSX")
    or _PROFILE_PATHS.get("linkedin_xlsx")
    or (STATE_DIR / "linkedin_contacts.xlsx")
)


def utc_now() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def synthetic_jobs_sql(alias: str = "") -> str:
    """Recognize only reserved URL markers emitted by the legacy seeders."""
    url = f"LOWER(COALESCE({alias + '.' if alias else ''}url, ''))"
    return (
        f"(INSTR({url}, '?ghostless_seed=') > 0 OR INSTR({url}, '&ghostless_seed=') > 0 "
        f"OR {url} LIKE 'https://example.com/demo-jobs/%')"
    )


def visible_jobs_sql(alias: str = "") -> str:
    """Keep demo jobs and expired, unverified public evidence out of normal reads."""
    if os.environ.get("JOBOS_DEMO") == "1" and os.environ.get("JOBOS_LIVE_INDEX") != "1":
        return "1=1"
    prefix = alias + "." if alias else ""
    return f"{prefix}is_synthetic = 0 AND {prefix}inventory_visible = 1"


def get_conn(*, read_only: bool = False) -> sqlite3.Connection:
    from .scanner import EUROPE_LOC_RE, INDIA_LOC_RE, US_ONLY_RE, is_tech_student, search_match, tech_priority
    from .scout import parse_timestamp

    # A batch shares one check time. SQLite's julianday alone also accepts dates
    # without a time zone and impossible calendar dates such as February 30.
    @lru_cache(maxsize=256)
    def valid_check(stamp: str | None) -> bool:
        return parse_timestamp(stamp, datetime.now(UTC)) is not None

    path = active_db_path()
    target = path.resolve().as_uri() + "?mode=ro" if read_only else str(path)
    conn = sqlite3.connect(target, uri=read_only, timeout=10.0)
    conn.create_function("european_location", 1, lambda value: bool(EUROPE_LOC_RE.search(value or "")), deterministic=True)
    conn.create_function("indian_location", 1, lambda value: bool(INDIA_LOC_RE.search(value or "")), deterministic=True)
    conn.create_function("us_location", 1, lambda value: bool(US_ONLY_RE.search(value or "")), deterministic=True)
    conn.create_function("search_match", 6, search_match, deterministic=True)
    conn.create_function("student_role", 1, is_tech_student, deterministic=True)
    conn.create_function("tech_priority", 1, tech_priority, deterministic=True)
    conn.create_function("valid_check", 1, valid_check)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA synchronous=NORMAL;")
    conn.execute("PRAGMA busy_timeout=10000;")
    conn.execute("PRAGMA temp_store=MEMORY")
    conn.execute("PRAGMA cache_size=-16000")
    if read_only:
        conn.execute("PRAGMA query_only=ON")
    return conn


def init_db() -> None:
    active_db_path().parent.mkdir(parents=True, exist_ok=True)
    if os.environ.get("JOBOS_DEMO") != "1":
        try:
            REPORTS_DIR.mkdir(parents=True, exist_ok=True)
        except OSError:
            logging.getLogger(__name__).warning("Reports directory unavailable")
    conn = get_conn()
    conn.execute("PRAGMA journal_mode=WAL")
    conn.executescript("""
    CREATE TABLE IF NOT EXISTS companies (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        name TEXT UNIQUE NOT NULL,
        norm_name TEXT NOT NULL,
        tier TEXT NOT NULL,
        domain TEXT,
        comp_band TEXT,
        market TEXT,
        career_url TEXT,
        ats_type TEXT DEFAULT 'portal_only',
        ats_configs_json TEXT DEFAULT '[]',
        regions TEXT DEFAULT '',
        conns INTEGER DEFAULT 0,
        recs INTEGER DEFAULT 0,
        top_contacts TEXT DEFAULT '',
        first_li_url TEXT DEFAULT '',
        tracker_status TEXT DEFAULT 'Not Applied',
        health_ok INTEGER DEFAULT 1,
        fail_streak INTEGER DEFAULT 0,
        last_checked_at TEXT,
        jobs_found INTEGER DEFAULT 0,
        updated_at TEXT
    );

    CREATE INDEX IF NOT EXISTS idx_companies_ats ON companies(ats_type);
    CREATE INDEX IF NOT EXISTS idx_companies_tier ON companies(tier);
    CREATE INDEX IF NOT EXISTS idx_companies_norm_name ON companies(norm_name);
    CREATE TABLE IF NOT EXISTS company_slug_aliases (
        alias TEXT PRIMARY KEY, company_slug TEXT NOT NULL, source TEXT NOT NULL
    );
    CREATE TABLE IF NOT EXISTS company_ghost_stats (
        company_name TEXT PRIMARY KEY, summary TEXT NOT NULL
    );
    CREATE TABLE IF NOT EXISTS index_cache (
        id INTEGER PRIMARY KEY CHECK (id=1), generation INTEGER NOT NULL, dirty INTEGER NOT NULL
    );
    INSERT OR IGNORE INTO index_cache VALUES (1, 0, 1);
    CREATE TABLE IF NOT EXISTS company_history_cache (
        company_slug TEXT PRIMARY KEY, median_time_to_close_days REAL, closed_90d_count INTEGER NOT NULL,
        ghost_rate_30d_delta REAL, new_7d_count INTEGER NOT NULL, closed_7d_count INTEGER NOT NULL,
        weekly_velocity_net INTEGER NOT NULL, silent_repost_count INTEGER NOT NULL,
        sparkline_json TEXT NOT NULL, updated_at TEXT NOT NULL
    );
    CREATE TABLE IF NOT EXISTS history_close_stats (
        ats_type TEXT PRIMARY KEY, median_days REAL NOT NULL, sample_count INTEGER NOT NULL
    );

    CREATE TABLE IF NOT EXISTS jobs (
        job_hash TEXT PRIMARY KEY,
        company_name TEXT NOT NULL,
        tier TEXT NOT NULL,
        ats_type TEXT,
        title TEXT NOT NULL,
        location TEXT DEFAULT '',
        region TEXT DEFAULT '',
        url TEXT NOT NULL,
        posted_at TEXT DEFAULT '',
        first_published_at TEXT DEFAULT '',
        updated_at TEXT DEFAULT '',
        first_seen_at TEXT NOT NULL,
        last_seen_at TEXT NOT NULL,
        fit_score INTEGER DEFAULT 0,
        fit_label TEXT DEFAULT 'CHECK',
        apply_lane TEXT DEFAULT 'PORTAL',
        status TEXT DEFAULT 'NEW',
        is_new_this_run INTEGER DEFAULT 1,
        age_days INTEGER,
        days_open INTEGER,
        date_known INTEGER NOT NULL DEFAULT 1,
        is_synthetic INTEGER NOT NULL DEFAULT 0,
        repost_count INTEGER DEFAULT 0,
        freshness_tier TEXT DEFAULT 'ACTIVE',
        ghost_reason TEXT DEFAULT '',
        work_mode TEXT DEFAULT '',
        fit_reasons TEXT DEFAULT '',
        salary_text TEXT DEFAULT '',
        department TEXT DEFAULT '',
        description_snippet TEXT DEFAULT ''
    );

    DROP INDEX IF EXISTS idx_jobs_score;
    DROP INDEX IF EXISTS idx_jobs_status;
    DROP INDEX IF EXISTS idx_jobs_company;
    DROP INDEX IF EXISTS idx_jobs_age;
    CREATE INDEX IF NOT EXISTS idx_jobs_region_status ON jobs(region, status);

    CREATE TABLE IF NOT EXISTS event_counters (
        event_name TEXT PRIMARY KEY,
        count INTEGER NOT NULL DEFAULT 0,
        updated_at TEXT NOT NULL
    );

    CREATE TABLE IF NOT EXISTS applications (
        job_hash TEXT PRIMARY KEY,
        company_name TEXT NOT NULL,
        title TEXT NOT NULL,
        url TEXT NOT NULL,
        applied_at TEXT NOT NULL,
        lane TEXT NOT NULL,
        resume_path TEXT,
        status TEXT NOT NULL,
        notes TEXT DEFAULT ''
    );

    CREATE TABLE IF NOT EXISTS contacts (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        company_name TEXT NOT NULL,
        norm_company TEXT NOT NULL,
        full_name TEXT NOT NULL,
        category TEXT DEFAULT '',
        headline TEXT DEFAULT '',
        linkedin_url TEXT DEFAULT '',
        is_hiring_leader INTEGER DEFAULT 0
    );

    CREATE INDEX IF NOT EXISTS idx_contacts_company ON contacts(company_name);
    CREATE INDEX IF NOT EXISTS idx_contacts_norm ON contacts(norm_company);

    CREATE TABLE IF NOT EXISTS runs (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        run_type TEXT NOT NULL,
        started_at TEXT NOT NULL,
        finished_at TEXT,
        duration_sec REAL,
        companies_scanned INTEGER DEFAULT 0,
        feeds_ok INTEGER DEFAULT 0,
        feeds_err INTEGER DEFAULT 0,
        total_jobs INTEGER DEFAULT 0,
        new_jobs INTEGER DEFAULT 0,
        hot_jobs INTEGER DEFAULT 0,
        applied_count INTEGER DEFAULT 0
    );
    """)
    conn.commit()
    # Safe schema migrations for existing jobos.db
    existing_cols = {r[1] for r in conn.execute("PRAGMA table_info(jobs)").fetchall()}
    for col, coldef in [
        ("age_days", "INTEGER"),
        ("days_open", "INTEGER"),
        ("date_known", "INTEGER NOT NULL DEFAULT 1"),
        ("is_synthetic", "INTEGER NOT NULL DEFAULT 0"),
        ("first_published_at", "TEXT DEFAULT ''"),
        ("updated_at", "TEXT DEFAULT ''"),
        ("repost_count", "INTEGER DEFAULT 0"),
        ("freshness_tier", "TEXT DEFAULT 'ACTIVE'"),
        ("ghost_reason", "TEXT DEFAULT ''"),
        ("work_mode", "TEXT DEFAULT ''"),
        ("fit_reasons", "TEXT DEFAULT ''"),
        ("salary_text", "TEXT DEFAULT ''"),
        ("department", "TEXT DEFAULT ''"),
        ("description_snippet", "TEXT DEFAULT ''"),
        ("external_job_id", "TEXT NOT NULL DEFAULT ''"),
        ("window_seen", "INTEGER"),
        ("inventory_visible", "INTEGER NOT NULL DEFAULT 1"),
        ("age_floor_since", "TEXT NOT NULL DEFAULT ''"),
        ("title_location_hash", "TEXT NOT NULL DEFAULT ''"),
        ("reappearance_count", "INTEGER NOT NULL DEFAULT 0"),
        ("lineage_repost_count", "INTEGER NOT NULL DEFAULT 0"),
        ("lineage_first_seen_at", "TEXT"),
        ("updated_at_changes", "INTEGER NOT NULL DEFAULT 0"),
    ]:
        if col not in existing_cols:
            conn.execute(f"ALTER TABLE jobs ADD COLUMN {col} {coldef}")
    company_cols = {r[1] for r in conn.execute("PRAGMA table_info(companies)")}
    for name, definition in (("slug", "TEXT"), ("ats_slug", "TEXT DEFAULT ''"),
                             ("check_status", "TEXT NOT NULL DEFAULT ''"),
                             ("truncated", "INTEGER NOT NULL DEFAULT 0")):
        if name not in company_cols:
            conn.execute(f"ALTER TABLE companies ADD COLUMN {name} {definition}")
    if "truncated" not in company_cols:
        # Legacy SmartRecruiters observations fetched only the first 100 postings.
        conn.execute("UPDATE companies SET truncated=1 WHERE lower(ats_type)='smartrecruiters'")
    run_cols = {r[1] for r in conn.execute("PRAGMA table_info(runs)")}
    for name in ("feeds_skipped", "feeds_partial", "feeds_partial_errors", "feeds_link_only"):
        if name not in run_cols:
            conn.execute(f"ALTER TABLE runs ADD COLUMN {name} INTEGER NOT NULL DEFAULT 0")
    if "window_seen" not in existing_cols:
        conn.execute("""UPDATE jobs SET window_seen=1 WHERE status='NEW' AND (company_name,last_seen_at) IN (
            SELECT c.name,c.last_checked_at FROM companies c JOIN jobs j
              ON j.company_name=c.name AND j.last_seen_at=c.last_checked_at
            WHERE c.ats_type IN ('workday','smartrecruiters') AND c.truncated=1 AND c.fail_streak=0 AND j.status='NEW'
            GROUP BY c.name,c.last_checked_at,c.jobs_found HAVING COUNT(*)=c.jobs_found)""")
    # Even an older writer reusing this local file must invalidate a previous window on a tie.
    conn.execute("""CREATE TRIGGER IF NOT EXISTS invalidate_window AFTER UPDATE OF last_checked_at ON companies
        WHEN NEW.ats_type='workday' AND NEW.truncated=1 AND NEW.fail_streak=0
        BEGIN UPDATE jobs SET window_seen=NULL WHERE company_name=NEW.name AND status='NEW'
            AND last_seen_at=NEW.last_checked_at AND window_seen IS NOT NULL; END""")
    conn.execute("""CREATE TRIGGER IF NOT EXISTS invalidate_smart_window AFTER UPDATE OF last_checked_at ON companies
        WHEN NEW.ats_type='smartrecruiters' AND NEW.truncated=1 AND NEW.fail_streak=0
        BEGIN UPDATE jobs SET window_seen=NULL WHERE company_name=NEW.name AND status='NEW'
            AND last_seen_at=NEW.last_checked_at AND window_seen IS NOT NULL; END""")
    if "date_known" not in existing_cols:
        conn.execute("""UPDATE jobs SET date_known=0, age_days=NULL, days_open=NULL, freshness_tier='UNKNOWN'
                        WHERE julianday(first_published_at) IS NULL AND julianday(updated_at) IS NULL
                        AND julianday(posted_at) IS NULL""")
    if "is_synthetic" not in existing_cols:
        conn.execute(f"UPDATE jobs SET is_synthetic = {synthetic_jobs_sql()}")
    # Also cover demo seeders and older tools that only write the URL.
    for operation in ("INSERT", "UPDATE OF url"):
        changed = "NEW.is_synthetic = 0" if operation == "INSERT" else "OLD.url != NEW.url"
        conn.execute(f"""CREATE TRIGGER IF NOT EXISTS mark_synthetic_{operation.split()[0]}
            AFTER {operation} ON jobs WHEN {changed} AND NEW.is_synthetic != {synthetic_jobs_sql("NEW")}
            BEGIN UPDATE jobs SET is_synthetic = {synthetic_jobs_sql("NEW")} WHERE job_hash=NEW.job_hash; END""")
    # Local/CLI writers can change listings between crawls. Never serve their old materialized counts.
    for table in ("jobs", "companies"):
        for op in ("INSERT", "UPDATE", "DELETE"):
            conn.execute(f"""CREATE TRIGGER IF NOT EXISTS invalidate_{table}_{op}
                AFTER {op} ON {table} WHEN (SELECT dirty FROM index_cache WHERE id=1)=0
                BEGIN UPDATE index_cache SET dirty=1 WHERE id=1; END""")
    conn.executescript("""
        CREATE INDEX IF NOT EXISTS idx_jobs_ats_identity ON jobs(ats_type,company_name,external_job_id);
        CREATE UNIQUE INDEX IF NOT EXISTS idx_companies_slug ON companies(slug);
        CREATE INDEX IF NOT EXISTS idx_jobs_status_score ON jobs(status, fit_score DESC, age_days ASC);
        CREATE INDEX IF NOT EXISTS idx_jobs_open_score ON jobs(is_new_this_run DESC, fit_score DESC, days_open, company_name)
            WHERE status='NEW' AND is_synthetic=0;
        CREATE INDEX IF NOT EXISTS idx_jobs_open_fresh ON jobs(days_open ASC, repost_count, fit_score DESC, company_name)
            WHERE status='NEW' AND is_synthetic=0;
        CREATE INDEX IF NOT EXISTS idx_jobs_open_seen ON jobs(first_seen_at DESC, job_hash)
            WHERE status='NEW' AND is_synthetic=0;
        CREATE INDEX IF NOT EXISTS idx_jobs_open_company ON jobs(company_name, freshness_tier, days_open)
            WHERE status='NEW' AND is_synthetic=0;
        CREATE INDEX IF NOT EXISTS idx_jobs_freshness ON jobs(freshness_tier, status, days_open ASC);
        CREATE INDEX IF NOT EXISTS idx_jobs_days_open ON jobs(days_open ASC, fit_score DESC);
        CREATE INDEX IF NOT EXISTS idx_jobs_company_freshness ON jobs(company_name, status, freshness_tier);
    """)
    _repair_relative_age_floors(conn)
    conn.commit()
    conn.close()


def _repair_relative_age_floors(conn: sqlite3.Connection) -> None:
    """Re-derive rows stored before first sightings bounded a contradictory Workday relative age."""
    from .ghost_xray import compute_ghost_xray, parse_iso_datetime
    from .scanner import rescore_public_job

    rows = conn.execute("""SELECT job_hash, tier, title, location, ats_type, fit_score, fit_label, fit_reasons,
          freshness_tier, first_seen_at, last_seen_at, days_open, repost_count FROM jobs
        WHERE ats_type='workday' AND is_synthetic=0 AND date_known=1 AND days_open >= 0 AND age_floor_since=''
          AND julianday(first_published_at) IS NULL AND julianday(updated_at) IS NULL
          AND julianday(last_seen_at) - julianday(first_seen_at) >= days_open + 1""").fetchall()
    for r in rows:
        if not (seen := parse_iso_datetime(r["last_seen_at"])):
            continue
        x = compute_ghost_xray("", "", None, prev_repost_count=r["repost_count"] or 0,
                               age_days_fallback=r["days_open"], seen_since=r["first_seen_at"], now=seen)
        if x["seen_floor"]:
            fit = {"fit_score": r["fit_score"], "fit_label": r["fit_label"], "fit_reasons": r["fit_reasons"],
                   **rescore_public_job(dict(r), x)}
            conn.execute("""UPDATE jobs SET days_open=?, age_days=?, freshness_tier=?, ghost_reason=?, age_floor_since=?,
                                            fit_score=?, fit_label=?, fit_reasons=?
                            WHERE job_hash=?""", (x["days_open"], x["days_open"], x["freshness_tier"],
                                                  x["ghost_reason"], r["first_seen_at"], fit["fit_score"],
                                                  fit["fit_label"], fit["fit_reasons"], r["job_hash"]))


_events_lock = threading.Lock()
_events: dict[Path, Counter] = {}


def increment_event(event_name: str, delta: int = 1) -> None:
    path = active_db_path()
    with _events_lock:
        _events.setdefault(path, Counter())[event_name] += delta
    if _SESSION_DB_PATH.get():
        flush_events()


def flush_events() -> None:
    path = active_db_path()
    with _events_lock:
        pending = _events.pop(path, None)
    if not pending:
        return
    try:
        conn = get_conn()
        try:
            with conn:
                conn.executemany(
                    "INSERT INTO event_counters VALUES (?, ?, ?) ON CONFLICT(event_name) DO UPDATE SET"
                    " count=count+excluded.count, updated_at=excluded.updated_at",
                    [(key, count, utc_now()) for key, count in pending.items()],
                )
        finally:
            conn.close()
    except sqlite3.OperationalError:
        logging.getLogger(__name__).warning("Counter flush delayed; will retry")
        with _events_lock:
            _events.setdefault(path, Counter()).update(pending)


def get_event_counters() -> dict[str, int]:
    """Return aggregate cookieless event counts."""
    defaults = {
        "searches": 0,
        "applies": 0,
        "resume_matches": 0,
        "rss_fetches": 0,
        "url_checks": 0,
        "alert_subscribes": 0,
        "share_card": 0,
        "copy_summary": 0,
        "ghost_reports": 0,
        "referral_clicks": 0,
    }
    conn = get_conn()
    try:
        rows = conn.execute("SELECT event_name, count FROM event_counters").fetchall()
        for r in rows:
            defaults[str(r[0])] = int(r[1])
    except sqlite3.OperationalError:
        pass
    finally:
        conn.close()
    with _events_lock:
        for key, count in _events.get(active_db_path(), {}).items():
            defaults[key] = defaults.get(key, 0) + count
    return defaults


def get_stats() -> dict:
    conn = get_conn()
    cur = conn.cursor()
    res = {}
    res["total_companies"] = cur.execute("SELECT COUNT(*) FROM companies").fetchone()[0]
    res["api_companies"] = cur.execute("SELECT COUNT(*) FROM companies WHERE ats_type != 'portal_only'"
                                      " AND check_status != 'link_only'").fetchone()[0]
    res["ats_breakdown"] = dict(
        cur.execute("SELECT CASE WHEN check_status='link_only' THEN 'link_only' ELSE ats_type END AS source, "
                    "COUNT(*) FROM companies GROUP BY source ORDER BY COUNT(*) DESC").fetchall()
    )
    visible = visible_jobs_sql()
    res["total_jobs"] = cur.execute(f"SELECT COUNT(*) FROM jobs WHERE {visible}").fetchone()[0]
    res["new_jobs"] = cur.execute(f"SELECT COUNT(*) FROM jobs WHERE is_new_this_run = 1 AND {visible}").fetchone()[0]
    res["hot_jobs"] = cur.execute(f"SELECT COUNT(*) FROM jobs WHERE fit_score >= 70 AND status = 'NEW' AND {visible}").fetchone()[0]
    visible_applications = "1=1" if visible == "1=1" else f"NOT {synthetic_jobs_sql()}"
    res["applied_jobs"] = cur.execute(f"SELECT COUNT(*) FROM applications WHERE status = 'APPLIED' AND {visible_applications}").fetchone()[0]
    conn.close()
    return res
