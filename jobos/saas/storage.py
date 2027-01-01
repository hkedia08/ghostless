"""Account storage: Postgres for hosted use, or a SQLite file for local/disposable deployments.

All SQL here is written once in a portable subset and uses ``?`` placeholders; the Postgres
adapter rewrites them to ``%s``. Schema changes are versioned migrations applied at startup.
There is deliberately no in-memory fallback: if the configured database cannot be opened or
migrated, accounts stay disabled.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from .outcome_insights import OutcomeInsights

MIGRATIONS: list[list[str]] = [
    [
        """CREATE TABLE accounts (
            id TEXT PRIMARY KEY,
            product TEXT NOT NULL,
            issuer TEXT NOT NULL,
            subject TEXT NOT NULL,
            created_at TEXT NOT NULL,
            last_login_at TEXT NOT NULL,
            UNIQUE (product, issuer, subject)
        )""",
        """CREATE TABLE sessions (
            token_hash TEXT PRIMARY KEY,
            account_id TEXT NOT NULL REFERENCES accounts(id) ON DELETE CASCADE,
            csrf_token TEXT NOT NULL,
            created_at TEXT NOT NULL,
            last_seen_at TEXT NOT NULL,
            expires_at TEXT NOT NULL
        )""",
        "CREATE INDEX sessions_account_idx ON sessions (account_id)",
        """CREATE TABLE login_states (
            state_hash TEXT PRIMARY KEY,
            nonce TEXT NOT NULL,
            code_verifier TEXT NOT NULL,
            created_at TEXT NOT NULL,
            expires_at TEXT NOT NULL
        )""",
        """CREATE TABLE profiles (
            account_id TEXT PRIMARY KEY REFERENCES accounts(id) ON DELETE CASCADE,
            display_name TEXT NOT NULL DEFAULT '',
            onboarded INTEGER NOT NULL DEFAULT 0,
            metrics_opt_in INTEGER NOT NULL DEFAULT 0,
            inbox_enabled INTEGER NOT NULL DEFAULT 1,
            version INTEGER NOT NULL DEFAULT 1,
            updated_at TEXT NOT NULL
        )""",
        """CREATE TABLE scouts (
            id TEXT PRIMARY KEY,
            account_id TEXT NOT NULL REFERENCES accounts(id) ON DELETE CASCADE,
            name TEXT NOT NULL,
            required_terms TEXT NOT NULL,
            preferred_terms TEXT NOT NULL,
            excluded_terms TEXT NOT NULL,
            freshness TEXT NOT NULL,
            enabled INTEGER NOT NULL DEFAULT 1,
            version INTEGER NOT NULL DEFAULT 1,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            baseline_done INTEGER NOT NULL DEFAULT 0,
            last_checked_at TEXT,
            last_status TEXT NOT NULL DEFAULT 'pending',
            last_detail TEXT NOT NULL DEFAULT '',
            last_match_count INTEGER NOT NULL DEFAULT 0,
            last_new_count INTEGER NOT NULL DEFAULT 0
        )""",
        "CREATE INDEX scouts_account_idx ON scouts (account_id)",
        "CREATE INDEX scouts_due_idx ON scouts (enabled, last_checked_at)",
        """CREATE TABLE scout_seen (
            scout_id TEXT NOT NULL REFERENCES scouts(id) ON DELETE CASCADE,
            job_hash TEXT NOT NULL,
            seen_at TEXT NOT NULL,
            PRIMARY KEY (scout_id, job_hash)
        )""",
        """CREATE TABLE inbox_items (
            id TEXT PRIMARY KEY,
            account_id TEXT NOT NULL REFERENCES accounts(id) ON DELETE CASCADE,
            scout_id TEXT REFERENCES scouts(id) ON DELETE SET NULL,
            scout_name TEXT NOT NULL,
            job_hash TEXT NOT NULL,
            company_name TEXT NOT NULL,
            title TEXT NOT NULL,
            location TEXT NOT NULL,
            url TEXT NOT NULL,
            evidence TEXT NOT NULL,
            index_first_seen_at TEXT,
            created_at TEXT NOT NULL,
            read_at TEXT,
            UNIQUE (account_id, job_hash)
        )""",
        "CREATE INDEX inbox_account_idx ON inbox_items (account_id, created_at)",
        """CREATE TABLE tracked_roles (
            account_id TEXT NOT NULL REFERENCES accounts(id) ON DELETE CASCADE,
            job_hash TEXT NOT NULL,
            company_name TEXT NOT NULL,
            title TEXT NOT NULL,
            location TEXT NOT NULL,
            url TEXT NOT NULL,
            status TEXT NOT NULL,
            note TEXT NOT NULL DEFAULT '',
            version INTEGER NOT NULL DEFAULT 1,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            PRIMARY KEY (account_id, job_hash)
        )""",
        """CREATE TABLE activity_days (
            account_id TEXT NOT NULL REFERENCES accounts(id) ON DELETE CASCADE,
            day TEXT NOT NULL,
            PRIMARY KEY (account_id, day)
        )""",
        """CREATE TABLE action_counts (
            day TEXT NOT NULL,
            action TEXT NOT NULL,
            count INTEGER NOT NULL,
            PRIMARY KEY (day, action)
        )""",
        """CREATE TABLE feedback (
            id TEXT PRIMARY KEY,
            account_id TEXT NOT NULL REFERENCES accounts(id) ON DELETE CASCADE,
            kind TEXT NOT NULL,
            message TEXT NOT NULL,
            created_at TEXT NOT NULL
        )""",
    ],
    [
        "ALTER TABLE profiles ADD COLUMN notification_email TEXT NOT NULL DEFAULT ''",
        "ALTER TABLE profiles ADD COLUMN email_alerts_enabled INTEGER NOT NULL DEFAULT 0",
        "ALTER TABLE profiles ADD COLUMN email_test_at TEXT",
        """CREATE TABLE subscriptions (
            account_id TEXT PRIMARY KEY REFERENCES accounts(id) ON DELETE CASCADE,
            provider TEXT NOT NULL,
            price_id TEXT NOT NULL,
            checkout_ref TEXT NOT NULL UNIQUE,
            checkout_url TEXT,
            checkout_expires_at TEXT,
            subscription_id TEXT,
            customer_id TEXT,
            status TEXT NOT NULL DEFAULT 'pending',
            current_period_end TEXT,
            cancel_at_period_end INTEGER NOT NULL DEFAULT 0,
            last_event_at TEXT,
            UNIQUE (provider, subscription_id)
        )""",
        """CREATE TABLE billing_events (
            provider TEXT NOT NULL,
            event_id TEXT NOT NULL,
            payload_hash TEXT NOT NULL,
            received_at TEXT NOT NULL,
            PRIMARY KEY (provider, event_id),
            UNIQUE (provider, payload_hash)
        )""",
    ],
    [
        "ALTER TABLE profiles ADD COLUMN notification_email_verified_at TEXT",
        "ALTER TABLE profiles ADD COLUMN verification_key TEXT",
        "ALTER TABLE profiles ADD COLUMN verification_sent_at TEXT",
        "UPDATE profiles SET email_alerts_enabled=0 WHERE email_alerts_enabled=1",
        "ALTER TABLE login_states ADD COLUMN next_path TEXT",
        "ALTER TABLE scouts ADD COLUMN pending_matches INTEGER NOT NULL DEFAULT 0",
        """CREATE TABLE digest_deliveries (
            account_id TEXT NOT NULL REFERENCES accounts(id) ON DELETE CASCADE, sent_at TEXT NOT NULL
        )""",
        "CREATE INDEX digest_window_idx ON digest_deliveries(account_id, sent_at)",
        "CREATE INDEX inbox_scout_idx ON inbox_items(scout_id)",
        "CREATE INDEX inbox_account_created_id_idx ON inbox_items(account_id, created_at DESC, id)",
        "CREATE INDEX inbox_account_unread_idx ON inbox_items(account_id) WHERE read_at IS NULL",
        "CREATE INDEX sessions_expires_idx ON sessions(expires_at)",
        "CREATE INDEX sessions_last_seen_idx ON sessions(last_seen_at)",
        "CREATE INDEX login_states_expires_idx ON login_states(expires_at)",
        "CREATE INDEX scouts_account_rank_idx ON scouts(account_id, created_at, id) WHERE enabled=1",
        "CREATE INDEX scouts_due_nulls_first_idx ON scouts(last_checked_at ASC NULLS FIRST) WHERE enabled=1",
        "CREATE INDEX profiles_inbox_enabled_idx ON profiles(account_id) WHERE inbox_enabled=1",
        "CREATE INDEX tracked_roles_account_updated_idx ON tracked_roles(account_id, updated_at DESC)",
        "CREATE INDEX feedback_account_created_idx ON feedback(account_id, created_at DESC)",
        "CREATE INDEX feedback_created_idx ON feedback(created_at DESC)",
        "CREATE INDEX activity_days_day_account_idx ON activity_days(day, account_id)",
        "CREATE INDEX billing_events_received_idx ON billing_events(received_at)",
    ],
    [
        """CREATE TABLE public_daily_events (
            day TEXT NOT NULL, event_name TEXT NOT NULL, count INTEGER NOT NULL DEFAULT 0,
            PRIMARY KEY (day, event_name)
        )""",
        """CREATE TABLE discovered_boards (
            ats TEXT NOT NULL, slug TEXT NOT NULL, check_count INTEGER NOT NULL DEFAULT 1,
            last_seen_at TEXT NOT NULL, PRIMARY KEY (ats, slug)
        )""",
        """CREATE TABLE email_alerts (
            id TEXT PRIMARY KEY, email TEXT NOT NULL, email_hash TEXT NOT NULL,
            scope_type TEXT NOT NULL, scope_value TEXT NOT NULL,
            freshness TEXT NOT NULL DEFAULT 'fresh_72h', verified_at TEXT,
            verify_token_hash TEXT UNIQUE, unsub_token_hash TEXT NOT NULL UNIQUE,
            last_sent_at TEXT, created_at TEXT NOT NULL,
            UNIQUE (email_hash, scope_type, scope_value, freshness)
        )""",
        """CREATE TABLE email_alert_sent (
            alert_id TEXT NOT NULL REFERENCES email_alerts(id) ON DELETE CASCADE,
            job_hash TEXT NOT NULL, sent_at TEXT NOT NULL, PRIMARY KEY (alert_id, job_hash)
        )""",
        """CREATE TABLE alert_deliveries (
            token_hash TEXT PRIMARY KEY, email_hash TEXT NOT NULL, kind TEXT NOT NULL, sent_at TEXT NOT NULL
        )""",
        "CREATE INDEX alert_window_idx ON alert_deliveries(email_hash, kind, sent_at)",
        "CREATE INDEX alerts_pending_idx ON email_alerts(created_at) WHERE verified_at IS NULL",
    ],
    [
        "ALTER TABLE email_alerts ADD COLUMN recipient_hash TEXT NOT NULL DEFAULT ''",
        "ALTER TABLE alert_deliveries ADD COLUMN recipient_hash TEXT NOT NULL DEFAULT ''",
        "CREATE INDEX alerts_recipient_idx ON email_alerts(recipient_hash)",
        "CREATE INDEX deliveries_recipient_idx ON alert_deliveries(recipient_hash,kind,sent_at)",
        "CREATE INDEX deliveries_global_idx ON alert_deliveries(kind,sent_at)",
    ],
    [
        """CREATE TABLE board_crawl_state (
            ats_type TEXT NOT NULL, company_slug TEXT NOT NULL, company_name TEXT NOT NULL,
            ats_slug TEXT NOT NULL, last_checked_at TEXT NOT NULL, last_ok_at TEXT,
            health_ok INTEGER NOT NULL, truncated INTEGER NOT NULL, fail_streak INTEGER NOT NULL,
            jobs_found INTEGER NOT NULL, PRIMARY KEY(ats_type,company_slug))""",
        """CREATE TABLE job_observations (
            ats_type TEXT NOT NULL, company_slug TEXT NOT NULL, external_job_id TEXT NOT NULL,
            company_name TEXT NOT NULL, job_hash TEXT NOT NULL, title_location_hash TEXT NOT NULL,
            first_seen_at TEXT NOT NULL, last_seen_at TEXT NOT NULL, disappeared_at TEXT,
            reappearance_count INTEGER NOT NULL DEFAULT 0, first_published_seen TEXT NOT NULL DEFAULT '',
            last_updated_seen TEXT NOT NULL DEFAULT '', updated_at_changes INTEGER NOT NULL DEFAULT 0,
            superseded_by_external_id TEXT, lineage_first_seen_at TEXT, lineage_repost_count INTEGER NOT NULL DEFAULT 0,
            title TEXT NOT NULL, location TEXT NOT NULL, region TEXT NOT NULL, work_mode TEXT NOT NULL,
            url TEXT NOT NULL, department TEXT NOT NULL, salary_text TEXT NOT NULL, posted_at TEXT NOT NULL,
            days_open INTEGER, date_known INTEGER NOT NULL, freshness_tier TEXT NOT NULL, ghost_reason TEXT NOT NULL,
            fit_score INTEGER NOT NULL, fit_label TEXT NOT NULL, apply_lane TEXT NOT NULL, fit_reasons TEXT NOT NULL,
            repost_count INTEGER NOT NULL DEFAULT 0, description_snippet TEXT NOT NULL DEFAULT '',
            PRIMARY KEY(ats_type,company_slug,external_job_id))""",
        "CREATE INDEX idx_job_obs_active ON job_observations(company_slug,ats_type) WHERE disappeared_at IS NULL",
        "CREATE INDEX idx_job_obs_repost_match ON job_observations(company_slug,title_location_hash,disappeared_at DESC)"
        " WHERE disappeared_at IS NOT NULL AND superseded_by_external_id IS NULL",
        "CREATE INDEX idx_job_obs_disappeared ON job_observations(disappeared_at,company_slug) WHERE disappeared_at IS NOT NULL",
        "CREATE INDEX idx_job_obs_hash ON job_observations(job_hash)",
        """CREATE TABLE company_daily_metrics (
            day TEXT NOT NULL, company_slug TEXT NOT NULL, company_name TEXT NOT NULL, ats_type TEXT NOT NULL,
            active_roles INTEGER NOT NULL, fresh_72h_count INTEGER NOT NULL, fresh_7d_count INTEGER NOT NULL,
            active_tier_count INTEGER NOT NULL, aging_count INTEGER NOT NULL, ghost_count INTEGER NOT NULL,
            stale_over45_count INTEGER NOT NULL, refreshed_under45_count INTEGER NOT NULL,
            ghost_rate_pct DOUBLE PRECISION NOT NULL, median_days_open DOUBLE PRECISION,
            median_time_to_close_days DOUBLE PRECISION, closed_90d_count INTEGER NOT NULL,
            new_7d_count INTEGER NOT NULL, closed_7d_count INTEGER NOT NULL, weekly_velocity_net INTEGER NOT NULL,
            silent_repost_count INTEGER NOT NULL, health_ok INTEGER NOT NULL, truncated INTEGER NOT NULL,
            PRIMARY KEY(day,company_slug))""",
        "CREATE INDEX idx_company_daily_slug_day ON company_daily_metrics(company_slug,day DESC)",
        """CREATE TABLE funnel_daily_rollups (
            day TEXT NOT NULL, metric TEXT NOT NULL, dimension TEXT NOT NULL, count INTEGER NOT NULL,
            PRIMARY KEY(day,metric,dimension))""",
        "CREATE TABLE analytics_daily_salts(day TEXT PRIMARY KEY,salt_hex TEXT NOT NULL)",
        "CREATE TABLE funnel_daily_visitors(day TEXT NOT NULL,visitor_hash TEXT NOT NULL,PRIMARY KEY(day,visitor_hash))",
        """CREATE TABLE funnel_query_daily (
            day TEXT NOT NULL, query_norm TEXT NOT NULL, searches INTEGER NOT NULL, zero_results INTEGER NOT NULL,
            PRIMARY KEY(day,query_norm))""",
        """CREATE TABLE company_requests (
            company_key TEXT PRIMARY KEY, display_name TEXT NOT NULL, vote_count INTEGER NOT NULL DEFAULT 0,
            probe_status TEXT NOT NULL DEFAULT 'pending', detected_ats TEXT NOT NULL DEFAULT '',
            detected_slug TEXT NOT NULL DEFAULT '', detected_api_url TEXT NOT NULL DEFAULT '',
            detected_job_count INTEGER NOT NULL DEFAULT 0, sample_job_id TEXT NOT NULL DEFAULT '',
            preview_json TEXT NOT NULL DEFAULT '[]', first_requested_at TEXT NOT NULL, last_requested_at TEXT NOT NULL,
            last_probed_at TEXT, promoted_at TEXT)""",
        "CREATE INDEX idx_company_requests_rank ON company_requests(probe_status,vote_count DESC,last_requested_at DESC)",
        """CREATE TABLE company_request_votes (
            company_key TEXT NOT NULL, day TEXT NOT NULL, visitor_hash TEXT NOT NULL,
            PRIMARY KEY(company_key,day,visitor_hash))""",
        "CREATE INDEX idx_request_vote_day ON company_request_votes(day)",
    ],
    [
        "ALTER TABLE job_observations ADD COLUMN age_floor_since TEXT NOT NULL DEFAULT ''",
    ],
]

SCHEMA_VERSION = len(MIGRATIONS)


def now() -> datetime:
    return datetime.now(UTC)


def iso(moment: datetime) -> str:
    return moment.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def iso_now(offset: timedelta | None = None) -> str:
    return iso(now() + (offset or timedelta()))


class Tx:
    def __init__(self, conn: Any, postgres: bool):
        self._conn = conn
        self._postgres = postgres

    def _sql(self, sql: str) -> str:
        return sql.replace("%", "%%").replace("?", "%s") if self._postgres else sql

    def lock_account(self, account_id: str) -> bool:
        """Serialize this transaction with every other write for the same account.

        SQLite transactions already start with ``BEGIN IMMEDIATE`` (one writer at a time). On
        Postgres (READ COMMITTED) a row lock on the account makes check-then-write decisions such
        as version checks, duplicate detection and per-account limits safe across processes.
        Returns False if the account no longer exists.
        """
        if self._postgres:
            row = self.one("SELECT id FROM accounts WHERE id = ? FOR NO KEY UPDATE", (account_id,))
        else:
            row = self.one("SELECT id FROM accounts WHERE id = ?", (account_id,))
        return row is not None

    def lock_recipient(self, email_hash: str) -> None:
        # No account row exists for guest alerts, including during simultaneous first subscriptions.
        if self._postgres:
            self.run("SELECT pg_advisory_xact_lock(?)", (int(email_hash[:15], 16),))

    def advisory_lock(self, key: int) -> None:
        if self._postgres:
            self.run("SELECT pg_advisory_xact_lock(?)", (key,))

    def insert_many(self, table: str, rows: list[dict], conflict: str) -> None:
        """Multi-row writes for trusted internal column lists; values are always bound."""
        if not rows:
            return
        columns = tuple(rows[0])
        values = "(" + ",".join("?" for _ in columns) + ")"
        size = 250 if self._postgres else min(250, self._conn.getlimit(sqlite3.SQLITE_LIMIT_VARIABLE_NUMBER) // len(columns))
        for i in range(0, len(rows), size):
            batch = rows[i:i+size]
            self.run(f"INSERT INTO {table} ({','.join(columns)}) VALUES {','.join([values] * len(batch))}"
                     f" ON CONFLICT {conflict}", [row[k] for row in batch for k in columns])

    def run(self, sql: str, params: tuple | list = ()) -> int:
        cur = self._conn.execute(self._sql(sql), tuple(params))
        return cur.rowcount

    def all(self, sql: str, params: tuple | list = ()) -> list[dict[str, Any]]:
        cur = self._conn.execute(self._sql(sql), tuple(params))
        return [dict(row) for row in cur.fetchall()]

    def one(self, sql: str, params: tuple | list = ()) -> dict[str, Any] | None:
        cur = self._conn.execute(self._sql(sql), tuple(params))
        row = cur.fetchone()
        return dict(row) if row is not None else None


# Six overlapping web processes, plus one four-slot worker, leave 7 of 35 slots free.
PG_POOL_MAX = 4
PG_POOL_WAIT_SECONDS = 1.0


def pool_errors() -> tuple[type[Exception], ...]:
    """Do not import the optional Postgres driver on a guest-only install."""
    try:
        from psycopg_pool import PoolClosed, PoolTimeout, TooManyRequests
    except ImportError:
        return ()
    return PoolClosed, PoolTimeout, TooManyRequests


def _reset_postgres(conn: Any) -> None:
    # A session advisory lock survives rollback. Never lend a leader's lock
    # to another borrower. psycopg_pool discards the connection if reset fails.
    conn.autocommit = True
    try:
        conn.execute("SELECT pg_catalog.pg_advisory_unlock_all()")
    finally:
        conn.autocommit = False


class Database:
    def __init__(self, url: str, *, public_origin: str = "", history_only: bool = False):
        from . import billing, email

        self.billing = billing.load()
        self.email = email.load()
        self.public_origin = public_origin
        self.outcomes: OutcomeInsights | None = None
        lowered = url.lower()
        self.postgres = lowered.startswith(("postgresql://", "postgres://"))
        self._url = url
        self._path: Path | None = None
        self.pool = None
        if self.postgres:
            from psycopg.rows import dict_row
            from psycopg_pool import ConnectionPool

            self.pool = ConnectionPool(
                url, min_size=1, max_size=PG_POOL_MAX, max_waiting=32,
                timeout=PG_POOL_WAIT_SECONDS, max_lifetime=1800, max_idle=300,
                check=ConnectionPool.check_connection, reset=_reset_postgres, open=True,
                kwargs={"row_factory": dict_row, "connect_timeout": 4,
                        "options": "-c statement_timeout=10000 -c lock_timeout=3000 -c idle_in_transaction_session_timeout=15000"},
            )
        else:
            self._path = Path(url[len("sqlite:///"):])

    @property
    def kind(self) -> str:
        return "postgres" if self.postgres else "sqlite"

    def close(self) -> None:
        if self.pool:
            self.pool.close()

    def _connect(self, *, read_only: bool = False):
        assert self._path is not None
        path = self._path.resolve().as_uri() + "?mode=ro" if read_only else str(self._path)
        conn = sqlite3.connect(path, uri=read_only, timeout=15.0, isolation_level=None, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys=ON")
        conn.execute("PRAGMA busy_timeout=15000")
        return conn

    def read_tx(self):
        return self.tx(read_only=True)

    @contextmanager
    def tx(self, *, read_only: bool = False, pool_timeout: float | None = None) -> Iterator[Tx]:
        """One short read/write transaction; commits on success, rolls back on any error."""
        if self.pool:
            with self.pool.connection(timeout=pool_timeout) as conn, conn.transaction():
                if read_only:
                    conn.execute("SET TRANSACTION READ ONLY")
                yield Tx(conn, True)
            return
        conn = self._connect(read_only=read_only)
        try:
            if read_only:
                conn.execute("PRAGMA query_only=ON")
            conn.execute("BEGIN" if read_only else "BEGIN IMMEDIATE")
            with conn:
                yield Tx(conn, False)
        finally:
            conn.close()

    def migrate(self) -> int:
        if not self.postgres:
            assert self._path is not None
            self._path.parent.mkdir(parents=True, exist_ok=True)
            conn = self._connect()
            try:
                conn.execute("PRAGMA journal_mode=WAL")
            finally:
                conn.close()
        # Permit a cold connection on startup without lengthening request queues.
        outcomes = None
        with self.tx(pool_timeout=10) as tx:
            if self.postgres:
                # Serialize concurrent replicas applying the same migrations.
                tx.run("SELECT pg_advisory_xact_lock(?)", (7262_0001,))
            tx.run("CREATE TABLE IF NOT EXISTS schema_migrations (version INTEGER PRIMARY KEY, applied_at TEXT NOT NULL)")
            row = tx.one("SELECT MAX(version) AS v FROM schema_migrations")
            current = int(row["v"] or 0) if row else 0
            if current > SCHEMA_VERSION:
                raise RuntimeError("Account database schema is newer than this Ghostless build")
            for version in range(current + 1, SCHEMA_VERSION + 1):
                for statement in MIGRATIONS[version - 1]:
                    if not self.postgres:
                        # SQLite ascending indexes already store NULL first.
                        statement = statement.replace(" ASC NULLS FIRST", " ASC")
                    tx.run(statement)
                if version == 5:
                    from .email import canonical_email_hash

                    for row in tx.all("SELECT DISTINCT email,email_hash FROM email_alerts"):
                        params = (canonical_email_hash(row["email"]), row["email_hash"])
                        tx.run("UPDATE email_alerts SET recipient_hash=? WHERE email_hash=?", params)
                        tx.run("UPDATE alert_deliveries SET recipient_hash=? WHERE email_hash=?", params)
                    tx.run("INSERT INTO discovered_boards(ats,slug,check_count,last_seen_at)"
                           " SELECT ats,LOWER(slug),SUM(check_count),MAX(last_seen_at) FROM discovered_boards"
                           " WHERE slug<>LOWER(slug) GROUP BY ats,LOWER(slug)"
                           " ON CONFLICT(ats,slug) DO UPDATE SET check_count=discovered_boards.check_count+excluded.check_count,"
                           " last_seen_at=CASE WHEN discovered_boards.last_seen_at>excluded.last_seen_at"
                           " THEN discovered_boards.last_seen_at ELSE excluded.last_seen_at END")
                    tx.run("DELETE FROM discovered_boards WHERE slug<>LOWER(slug)")
                tx.run("INSERT INTO schema_migrations (version, applied_at) VALUES (?, ?)", (version, iso_now()))
            if SCHEMA_VERSION >= 7:
                # Additive scheduler metadata under the migration lock. The v7 reader and
                # rollback writer can still use their original tables and schema guard.
                tx.run("""CREATE TABLE IF NOT EXISTS board_refresh_v1 (
                    ats_type TEXT NOT NULL, company_slug TEXT NOT NULL, ats_slug TEXT NOT NULL,
                    last_checked_at TEXT NOT NULL, check_status TEXT NOT NULL,
                    cooldown_until TEXT, recovery_pending INTEGER NOT NULL, sweep_at TEXT,
                    PRIMARY KEY(ats_type, company_slug),
                    FOREIGN KEY(ats_type, company_slug) REFERENCES board_crawl_state(ats_type, company_slug)
                        ON DELETE CASCADE)""")
                tx.run("""CREATE TABLE IF NOT EXISTS crawl_pauses_v1 (
                    provider TEXT NOT NULL, cluster TEXT NOT NULL, deadline TEXT NOT NULL,
                    PRIMARY KEY(provider, cluster))""")
                # Existing v7 deployments also need the shared digest limit on startup.
                tx.run("""CREATE TABLE IF NOT EXISTS digest_roles_v1 (
                    role_key TEXT NOT NULL PRIMARY KEY, sent_at TEXT NOT NULL)""")
                tx.run("CREATE INDEX IF NOT EXISTS digest_roles_expiry_v1 ON digest_roles_v1(sent_at)")
                from .email import expire_digest_roles

                expire_digest_roles(tx)
            if self.public_origin:
                from .outcome_insights import OutcomeInsights

                outcomes = OutcomeInsights.prepare(tx, self.public_origin, postgres=self.postgres)
        self.outcomes = outcomes
        return SCHEMA_VERSION
