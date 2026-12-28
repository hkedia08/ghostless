"""One scheduled writer per history database, with short transactions on its owning session."""

from __future__ import annotations

import asyncio
import errno
import logging
import os
import threading
from collections import Counter
from contextlib import ExitStack, asynccontextmanager, closing, contextmanager
from datetime import UTC, datetime, timedelta

from . import history
from .saas.storage import Database, Tx

logger = logging.getLogger(__name__)
POLL_SECONDS = 15
RECOVERY_LIMIT = 12
SYNC_FAILED = "sync_failed"
_OWNER = 7262_0007
_EVENT = "inventory_publications"
_local_writer = threading.Lock()


class OwnershipLost(RuntimeError):
    pass


async def blocking(fn, *args, **kwargs):
    """Don't release a lease or close a pool while cancelled thread work still uses it."""
    task = asyncio.create_task(asyncio.to_thread(fn, *args, **kwargs))
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError as cancelled:
        try:
            await task
        except Exception as exc:
            raise cancelled from exc
        raise


class Owner:
    def __init__(self, db: Database, *, connection=None, lock_file=None):
        self.db = db
        self.connection = connection
        self.lock_file = lock_file
        self.active = True

    def _verify(self, tx: Tx) -> None:
        if not self.active:
            raise OwnershipLost
        if self.db.postgres:
            # pg_try_advisory_lock is reentrant: never use it to check continued ownership.
            if not tx.one("SELECT 1 FROM pg_locks WHERE locktype='advisory' AND granted AND mode='ExclusiveLock'"
                          " AND pid=pg_backend_pid() AND classid=0 AND objid=? AND objsubid=1", (_OWNER,)):
                raise OwnershipLost
        elif self.lock_file.closed or not os.path.samestat(os.fstat(self.lock_file.fileno()), os.stat(self.lock_file.name)):
            raise OwnershipLost

    @contextmanager
    def transaction(self, *, read_only: bool = False):
        if not self.active or (self.db.postgres and self.connection.closed):
            raise OwnershipLost
        if self.db.postgres:
            # The same backend must own the lock and commit. A disconnected writer cannot
            # switch to a fresh pool connection and publish its now-obsolete scan.
            with self.connection.transaction():
                tx = Tx(self.connection, True)
                self._verify(tx)
                yield tx
        else:
            with self.db.tx(read_only=read_only) as tx:
                self._verify(tx)
                yield tx

    def check(self) -> None:
        with self.transaction(read_only=True):
            pass

    def revision(self) -> int:
        with self.transaction(read_only=True) as tx:
            return _revision(tx)

    def pauses(self) -> list[dict]:
        with self.transaction(read_only=True) as tx:
            return tx.all("SELECT provider,cluster,deadline FROM crawl_pauses_v1")

    def pause(self, provider: str, cluster: str, deadline: str) -> None:
        # Fence the next owner immediately, even if this scan is cancelled or publication fails.
        with self.transaction() as tx:
            tx.run("INSERT INTO crawl_pauses_v1(provider,cluster,deadline) VALUES (?,?,?)"
                   " ON CONFLICT(provider,cluster) DO UPDATE SET deadline=excluded.deadline"
                   " WHERE crawl_pauses_v1.deadline<excluded.deadline", (provider, cluster, deadline))

    def take_recovery(self, revision: int, now: str) -> list[dict]:
        """Reserve a single, oldest-first batch per sweep before doing any network I/O."""
        with self.transaction() as tx:
            if not revision or _revision(tx) != revision:
                raise OwnershipLost
            rows = tx.all(f"""SELECT ats_type, company_name, ats_slug, cooldown_until, sweep_at
                              FROM ({history.BOARD_STATES}) AS states
                              WHERE recovery_pending=1 AND check_status='skipped'
                              AND sweep_at=(SELECT MAX(sweep_at) FROM board_refresh_v1)
                              ORDER BY last_checked_at, company_slug""")
            if not rows or any(not r["cooldown_until"] or r["cooldown_until"] > now for r in rows):
                return []
            # A crash or a second challenge cannot start another catch-up. Any remaining
            # boards keep their original attempt times and priority in the next full scan.
            tx.run("UPDATE board_refresh_v1 SET recovery_pending=0 WHERE recovery_pending=1")
            return rows[:RECOVERY_LIMIT]


@contextmanager
def _claim(db: Database):
    if db.postgres:
        with db.pool.connection() as connection:
            try:
                with connection.transaction():
                    acquired = connection.execute("SELECT pg_try_advisory_lock(%s) AS held", (_OWNER,)).fetchone()["held"]
            except BaseException:
                connection.close()
                raise
            if not acquired:
                yield None
                return
            owner = Owner(db, connection=connection)
            try:
                yield owner
            finally:
                owner.active = False
                if not connection.closed:
                    try:
                        with connection.transaction():
                            released = connection.execute(
                                "SELECT pg_advisory_unlock(%s) AS released", (_OWNER,)).fetchone()
                            if not released["released"]:
                                raise OwnershipLost
                    except BaseException:
                        connection.close()
                        raise
        return

    # Lock a stable sibling, not the SQLite file or its WAL. Never unlink it: a new
    # inode could give another process an independent lock while this one is held.
    with open(str(db._path.resolve()) + ".ingest.lock", "a+b") as file:
        try:
            if os.name == "nt":
                import msvcrt

                file.seek(0)
                msvcrt.locking(file.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(file.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            if exc.errno not in (errno.EACCES, errno.EAGAIN):
                raise
            yield None
            return
        owner = Owner(db, lock_file=file)
        try:
            yield owner
        finally:
            owner.active = False


@asynccontextmanager
async def claim(db: Database):
    stack = ExitStack()
    try:
        yield await blocking(stack.enter_context, _claim(db))
    finally:
        await blocking(stack.close)


def _revision(tx: Tx) -> int:
    return tx.one("SELECT COALESCE(SUM(count),0) AS revision FROM public_daily_events WHERE event_name=?",
                  (_EVENT,))["revision"]


def current(tx: Tx, *, now: datetime | None = None) -> dict:
    revision = _revision(tx)
    rows = tx.all(f"""SELECT ats_type,check_status,COUNT(*) AS n,MAX(sweep_at) AS sweep,
                      MAX(CASE WHEN check_status='complete' AND last_ok_at=last_checked_at THEN last_ok_at END) AS checked,
                      MAX(CASE WHEN recovery_pending=1 AND check_status='skipped' THEN cooldown_until END) AS recovery
                      FROM ({history.BOARD_STATES}) AS states GROUP BY ats_type,check_status""")
    coverage = {}
    totals = Counter()
    for row in rows:
        status, n = row["check_status"], row["n"]
        counts = coverage.setdefault(row["ats_type"], dict(complete=0, partial=0, failed=0, skipped=0,
                                                           link_only=0, partial_errors=0, total=0))
        if status == "partial_error":
            counts["partial_errors"] += n
            totals["partial_errors"] += n
            status = "partial"
        counts[status] += n
        counts["total"] += n
        totals[status] += n
    now = now or datetime.now(UTC)
    checked = max((r["checked"] for r in rows if r["checked"]), default=None)
    recent = checked and history._stamp(now - timedelta(hours=72)) <= checked <= history._stamp(now)
    return dict(revision=revision, last_successful_check_at=checked, coverage=coverage,
                last_sweep_at=max((r["sweep"] for r in rows if r["sweep"]), default=None),
                next_recovery_at=max((r["recovery"] for r in rows if r["recovery"]), default=None),
                complete_boards=totals["complete"], partial_boards=totals["partial"],
                partial_errors=totals["partial_errors"], failed_boards=totals["failed"],
                skipped_boards=totals["skipped"], link_only_boards=totals["link_only"],
                synchronized=bool(revision and recent))


def publish(tx: Tx) -> dict:
    # Count committed inventory publications, not attempts, visits or users. A second
    # check in the same UTC second still has a distinct revision.
    tx.run("INSERT INTO public_daily_events(day,event_name,count) VALUES (?,?,1)"
           " ON CONFLICT(day,event_name) DO UPDATE SET count=public_daily_events.count+1",
           (datetime.now(UTC).date().isoformat(), _EVENT))
    return current(tx)


def unavailable() -> None:
    from .live_index import LIVE_INDEX_STATE

    LIVE_INDEX_STATE["inventory"] = {**LIVE_INDEX_STATE["inventory"], "synchronized": False}


def record_failure(revision: int, error: str = SYNC_FAILED) -> None:
    from .live_index import LIVE_INDEX_STATE

    # Serialize with adoption: an old lease can fail after its successor's snapshot is installed.
    with _local_writer:
        if revision != LIVE_INDEX_STATE["inventory"]["revision"]:
            return
        unavailable()
        # A read retry cannot stand in for a failed crawl or publication.
        if error != SYNC_FAILED or not LIVE_INDEX_STATE.get("last_error"):
            LIVE_INDEX_STATE["last_error"] = error


def expired(version: dict, now: datetime | None = None) -> bool:
    cutoff = history._stamp((now or datetime.now(UTC)) - timedelta(hours=72))
    return any(stamp and stamp < cutoff for stamp in
               (version.get("oldest_incomplete_at"), version.get("last_successful_check_at")))


def expire_local(*, now: datetime | None = None) -> None:
    """Re-evaluate rolling evidence even between publications, without changing durable history."""
    from . import seo
    from .db import get_conn
    from .live_index import LIVE_INDEX_STATE

    now = now or datetime.now(UTC)
    with _local_writer:
        previous = LIVE_INDEX_STATE["inventory"]
        if not previous.get("oldest_incomplete_at") or previous["oldest_incomplete_at"] >= history._stamp(now - timedelta(hours=72)):
            return
        with closing(get_conn()) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            oldest = history.limit_retained(conn, now)
            version = {**previous, "oldest_incomplete_at": oldest}
            seo.publish_snapshot(conn, seo.build_seo_snapshot(conn), version)


def follow(db: Database, *, startup: bool = False) -> float | None:
    from .live_index import LIVE_INDEX_STATE

    revision = LIVE_INDEX_STATE["inventory"]["revision"]
    try:
        if not startup:
            expire_local()
        with _local_writer:
            return history.hydrate_sqlite_from_history(db, follow=True, startup=startup)
    except (*history.database_errors(), ValueError, OverflowError) as exc:
        record_failure(revision)
        logger.warning("Public snapshot unavailable; keeping previous index (%s)", type(exc).__name__)
        if not startup:
            raise
        return None


async def reader_loop(db: Database):
    while True:
        await asyncio.sleep(POLL_SECONDS)
        try:
            await blocking(follow, db)
        except (*history.database_errors(), ValueError, OverflowError):
            # follow recorded the failure and left both local views intact.
            continue


def notifications_ready(owner: Owner, index_state: dict) -> bool:
    """A warm restore or a new lease is not proof of a coordinated sweep."""
    from . import health, seo

    version = index_state["inventory"]
    sweep = version.get("last_sweep_at")
    if (not sweep or not version["revision"] or not version["synchronized"]
            or index_state["running"] or expired(version)):
        return False
    snap = seo.get_seo_snapshot()
    if not snap or not snap.total_jobs:
        return False
    now, limit = datetime.now(UTC), health._stale_after()
    age = health._age_seconds(version.get("last_successful_check_at"), now)
    if age is None or age >= limit:
        return False

    # A v7 rollback can change one board without advancing the revision. Match
    # the local sources to their exact durable attempts, not just MAX(sweep_at).
    with owner.transaction(read_only=True) as tx:
        rows = tx.all(f"""SELECT ats_type,company_slug,last_checked_at,jobs_found
                          FROM ({history.BOARD_STATES}) AS states
                          WHERE sweep_at=? AND check_status='complete' AND last_ok_at=last_checked_at""", (sweep,))
    checked = {(r["ats_type"], r["company_slug"], r["last_checked_at"], r["jobs_found"]) for r in rows
               if (source_age := health._age_seconds(r["last_checked_at"], now)) is not None and source_age < limit}
    active = {(b.ats_type, b.slug, b.last_checked_at, b.total_open) for b in snap.companies.values()
              if b.total_open and b.health_ok and not b.truncated}
    return bool(active) and active <= checked


def notify(owner: Owner, interval: timedelta, index_state: dict) -> None:
    from .saas import alerts, inbox

    version = index_state["inventory"]
    if index_state["running"] or not version["synchronized"] or not version["revision"] or expired(version):
        return
    if owner.revision() != version["revision"]:
        raise OwnershipLost
    inbox.run_due_checks(owner.db, interval=interval, index_last_finished_at=index_state.get("last_finished_at"),
                         check_owner=owner.check)
    if owner.db.email:
        owner.check()
        alerts.dispatch(owner.db, check_owner=owner.check)
