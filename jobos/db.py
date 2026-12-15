import os
import sqlite3
import json
from contextvars import ContextVar, Token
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
    """Synthetic jobs are visible only in explicitly selected demo mode."""
    if os.environ.get("JOBOS_DEMO") == "1" and os.environ.get("JOBOS_LIVE_INDEX") != "1":
        return "1=1"
    return f"NOT {synthetic_jobs_sql(alias)}"


def get_conn() -> sqlite3.Connection:
    db_file = active_db_path()
    db_file.parent.mkdir(parents=True, exist_ok=True)
    if os.environ.get("JOBOS_DEMO") != "1":
        try:
            REPORTS_DIR.mkdir(parents=True, exist_ok=True)
        except OSError:
            pass
    conn = sqlite3.connect(str(db_file), timeout=10.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL;")
    conn.execute("PRAGMA synchronous=NORMAL;")
    conn.execute("PRAGMA busy_timeout=5000;")
    return conn


def init_db() -> None:
    conn = get_conn()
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
        age_days INTEGER DEFAULT 999,
        days_open INTEGER DEFAULT 0,
        repost_count INTEGER DEFAULT 0,
        freshness_tier TEXT DEFAULT 'ACTIVE',
        ghost_reason TEXT DEFAULT '',
        work_mode TEXT DEFAULT '',
        fit_reasons TEXT DEFAULT '',
        salary_text TEXT DEFAULT '',
        department TEXT DEFAULT '',
        description_snippet TEXT DEFAULT ''
    );

    CREATE INDEX IF NOT EXISTS idx_jobs_score ON jobs(fit_score DESC);
    CREATE INDEX IF NOT EXISTS idx_jobs_status ON jobs(status);
    CREATE INDEX IF NOT EXISTS idx_jobs_company ON jobs(company_name);
    CREATE INDEX IF NOT EXISTS idx_jobs_status_score ON jobs(status, fit_score DESC, age_days ASC);
    CREATE INDEX IF NOT EXISTS idx_jobs_region_status ON jobs(region, status);
    CREATE INDEX IF NOT EXISTS idx_jobs_age ON jobs(age_days);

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
        ("age_days", "INTEGER DEFAULT 999"),
        ("days_open", "INTEGER DEFAULT 0"),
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
    ]:
        if col not in existing_cols:
            conn.execute(f"ALTER TABLE jobs ADD COLUMN {col} {coldef}")
    conn.executescript("""
        CREATE INDEX IF NOT EXISTS idx_jobs_freshness ON jobs(freshness_tier, status, days_open ASC);
        CREATE INDEX IF NOT EXISTS idx_jobs_days_open ON jobs(days_open ASC, fit_score DESC);
        CREATE INDEX IF NOT EXISTS idx_jobs_company_freshness ON jobs(company_name, status, freshness_tier);
    """)
    conn.commit()
    conn.close()


def increment_event(event_name: str, delta: int = 1) -> None:
    """Increment a cookieless aggregate counter in SQLite (zero PII)."""
    conn = get_conn()
    try:
        conn.execute(
            """
            INSERT INTO event_counters (event_name, count, updated_at)
            VALUES (?, ?, ?)
            ON CONFLICT(event_name) DO UPDATE SET
                count = count + excluded.count,
                updated_at = excluded.updated_at
            """,
            (event_name, delta, utc_now()),
        )
        conn.commit()
    finally:
        conn.close()


def get_event_counters() -> dict[str, int]:
    """Return aggregate cookieless event counts."""
    defaults = {
        "searches": 0,
        "applies": 0,
        "resume_matches": 0,
        "rss_fetches": 0,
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
    return defaults


def get_stats() -> dict:
    conn = get_conn()
    cur = conn.cursor()
    res = {}
    res["total_companies"] = cur.execute("SELECT COUNT(*) FROM companies").fetchone()[0]
    res["api_companies"] = cur.execute("SELECT COUNT(*) FROM companies WHERE ats_type != 'portal_only'").fetchone()[0]
    res["ats_breakdown"] = dict(
        cur.execute("SELECT ats_type, COUNT(*) FROM companies GROUP BY ats_type ORDER BY COUNT(*) DESC").fetchall()
    )
    visible = visible_jobs_sql()
    res["total_jobs"] = cur.execute(f"SELECT COUNT(*) FROM jobs WHERE {visible}").fetchone()[0]
    res["new_jobs"] = cur.execute(f"SELECT COUNT(*) FROM jobs WHERE is_new_this_run = 1 AND {visible}").fetchone()[0]
    res["hot_jobs"] = cur.execute(f"SELECT COUNT(*) FROM jobs WHERE fit_score >= 70 AND status = 'NEW' AND {visible}").fetchone()[0]
    res["applied_jobs"] = cur.execute(f"SELECT COUNT(*) FROM applications WHERE status = 'APPLIED' AND {visible}").fetchone()[0]
    conn.close()
    return res
