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
from typing import Any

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
        return sql.replace("?", "%s") if self._postgres else sql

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


class Database:
    def __init__(self, url: str):
        from . import billing, email

        self.billing = billing.load()
        self.email = email.load()
        lowered = url.lower()
        self.postgres = lowered.startswith(("postgresql://", "postgres://"))
        self._url = url
        self._path: Path | None = None
        if not self.postgres:
            self._path = Path(url[len("sqlite:///"):])

    @property
    def kind(self) -> str:
        return "postgres" if self.postgres else "sqlite"

    def _connect(self):
        if self.postgres:
            import psycopg
            from psycopg.rows import dict_row

            return psycopg.connect(self._url, row_factory=dict_row, connect_timeout=10)
        assert self._path is not None
        self._path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(self._path), timeout=15.0, isolation_level=None, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys=ON")
        conn.execute("PRAGMA busy_timeout=15000")
        return conn

    @contextmanager
    def tx(self) -> Iterator[Tx]:
        """One short read/write transaction; commits on success, rolls back on any error."""
        conn = self._connect()
        try:
            if self.postgres:
                with conn.transaction():
                    yield Tx(conn, True)
            else:
                conn.execute("BEGIN IMMEDIATE")
                try:
                    yield Tx(conn, False)
                except BaseException:
                    conn.execute("ROLLBACK")
                    raise
                conn.execute("COMMIT")
        finally:
            conn.close()

    def migrate(self) -> int:
        if not self.postgres:
            conn = self._connect()
            try:
                conn.execute("PRAGMA journal_mode=WAL")
            finally:
                conn.close()
        with self.tx() as tx:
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
                    tx.run(statement)
                tx.run("INSERT INTO schema_migrations (version, applied_at) VALUES (?, ?)", (version, iso_now()))
        return SCHEMA_VERSION
