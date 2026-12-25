"""One scheduled writer per history database, with short transactions on its owning session."""

from __future__ import annotations

import asyncio
import errno
import logging
import os
import threading
from contextlib import ExitStack, asynccontextmanager, closing, contextmanager
from datetime import UTC, datetime, timedelta

from . import history
from .saas.storage import Database, Tx

logger = logging.getLogger(__name__)
POLL_SECONDS = 15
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
            return current(tx)["revision"]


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


def current(tx: Tx, *, now: datetime | None = None) -> dict:
    row = tx.one(
        "SELECT (SELECT COALESCE(SUM(count),0) FROM public_daily_events WHERE event_name=?) AS revision,"
        " COUNT(CASE WHEN fail_streak>0 THEN 1 END) AS failed_boards,"
        " MAX(CASE WHEN health_ok=1 AND truncated=0 AND fail_streak=0 AND last_ok_at=last_checked_at"
        " THEN last_ok_at END) AS checked FROM board_crawl_state", (_EVENT,))
    now = now or datetime.now(UTC)
    checked = row["checked"]
    recent = checked and history._stamp(now - timedelta(hours=72)) <= checked <= history._stamp(now)
    return dict(revision=row["revision"], last_successful_check_at=checked, failed_boards=row["failed_boards"],
                synchronized=bool(row["revision"] and recent))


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
