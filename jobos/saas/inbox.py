"""Bounded background checks that turn saved Scout criteria into in-app inbox items.

Each run reads one consistent snapshot of the existing live index and evaluates a bounded batch
of due, enabled scouts with the same literal rules as Career Scout. Only listings whose source
check passed are considered, so jobs from failed or partial refreshes are neither reported nor
marked seen; they are picked up by a later run once their source verifies again. A scout's first
check records a baseline without notifications. Optional digests follow a successful inbox commit.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import threading
import uuid
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import timedelta
from typing import Any

from .. import scout
from ..db import get_conn
from ..ghost_xray import _safe_http_url, parse_iso_datetime
from . import billing, data, email
from .storage import Database, Tx, iso, iso_now

logger = logging.getLogger(__name__)

MAX_NEW_PER_RUN = 25
DEFAULT_BATCH = 200
MANUAL_COOLDOWN = timedelta(seconds=30)
SEEN_RETENTION = timedelta(days=120)
SEEN_TOUCH = timedelta(days=30)


def read_index_snapshot() -> dict[str, Any]:
    with closing(get_conn()) as conn:
        snapshot = scout.read_snapshot(conn, full=True)
        snapshot["index_hashes"] = {r["job_hash"] for r in snapshot["items"]}
        return snapshot


def snapshot_usable(snapshot: dict[str, Any]) -> bool:
    return snapshot.get("total", 0) > 0 and any(j.get("scout_source_verified") for j in snapshot.get("items", []))


def _evidence(match: dict[str, Any]) -> str:
    return json.dumps(match["evidence"][:6])


def _eligible(db: Database) -> tuple[str, tuple]:
    # Apply the limit before batching: surplus Scouts after a downgrade must not starve other accounts.
    base = billing.summary(db.billing)["limits"]["scouts"]
    return (
        "WITH ranked AS (SELECT id, account_id, version, last_checked_at, pending_matches, last_status,"
        " ROW_NUMBER() OVER (PARTITION BY account_id ORDER BY created_at,id) AS position"
        " FROM scouts WHERE enabled=1)"
        " SELECT s.id, s.account_id, s.version FROM ranked s JOIN profiles p ON p.account_id = s.account_id"
        " LEFT JOIN subscriptions b ON b.account_id = s.account_id"
        " WHERE p.inbox_enabled = 1 AND s.position <="
        " CASE WHEN b.provider = ? AND b.price_id = ? AND b.status IN (?, ?) AND b.current_period_end > ?"
        " THEN ? ELSE ? END",
        (db.billing.provider, db.billing.price, *sorted(billing.ACTIVE), iso_now(), billing.PRO_LIMITS["scouts"], base),
    )


def can_check(db: Database, tx: Tx, account_id: str, scout_id: str) -> bool:
    sql, params = _eligible(db)
    return tx.one(sql + " AND s.account_id = ? AND s.id = ?", (*params, account_id, scout_id)) is not None


def _still_checkable(db: Database, tx: Tx, account_id: str, scout_id: str, version: int) -> tuple[dict[str, Any] | None, bool]:
    """Re-read under the account lock: (current scout row, whether results may still be written)."""
    if not tx.lock_account(account_id):
        return None, False
    current = data.get_scout(tx, account_id, scout_id)
    if not current:
        return None, False
    ok = current["version"] == version and can_check(db, tx, account_id, scout_id)
    return current, ok


def _refresh_seen(tx, scout_id: str, present: set[str], stamp: str) -> set[str]:
    """Keep seen markers for listings still in the index; expire only long-absent ones.

    Without the refresh, a still-current listing first seen long ago would lose its marker and be
    announced again as new. Expiry happens only while checking against a usable index snapshot.
    """
    rows = tx.all("SELECT job_hash, seen_at FROM scout_seen WHERE scout_id = ?", (scout_id,))
    touch_before = iso_now(-SEEN_TOUCH)
    expire_before = iso_now(-SEEN_RETENTION)
    stale = [r["job_hash"] for r in rows if r["job_hash"] in present and r["seen_at"] < touch_before]
    gone = [r["job_hash"] for r in rows if r["job_hash"] not in present and r["seen_at"] < expire_before]
    for chunk_start in range(0, len(stale), 400):
        chunk = stale[chunk_start:chunk_start + 400]
        tx.run(
            f"UPDATE scout_seen SET seen_at = ? WHERE scout_id = ? AND job_hash IN ({', '.join('?' * len(chunk))})",
            (stamp, scout_id, *chunk),
        )
    for chunk_start in range(0, len(gone), 400):
        chunk = gone[chunk_start:chunk_start + 400]
        tx.run(
            f"DELETE FROM scout_seen WHERE scout_id = ? AND job_hash IN ({', '.join('?' * len(chunk))})",
            (scout_id, *chunk),
        )
    return {r["job_hash"] for r in rows}.difference(gone)


def check_scout(db: Database, account_id: str, scout_id: str, snapshot: dict[str, Any], *,
                manual: bool = False, digests: dict | None = None) -> dict[str, Any] | None:
    """Evaluate one scout against ``snapshot``. Returns the updated scout, or None if it vanished.

    Matching runs outside any transaction; results are written only if, under the account lock,
    the scout still has the version that was matched and neither it nor the whole inbox was paused
    meanwhile. Otherwise nothing is written and the current state is returned unchanged.
    """
    with db.read_tx() as tx:
        row = data.get_scout(tx, account_id, scout_id)
    if not row:
        return None
    stamp = iso_now()
    if not snapshot_usable(snapshot):
        with db.tx() as tx:
            current, ok = _still_checkable(db, tx, account_id, scout_id, row["version"])
            if current and ok:
                if manual and not manual_check_allowed(current):
                    raise data.Limited("Checked moments ago. Try again in a few seconds.")
                tx.run(
                    "UPDATE scouts SET last_status = 'waiting', last_checked_at=COALESCE(?, last_checked_at),"
                    " last_detail = ? WHERE id = ? AND account_id = ?"
                    " AND version = ?",
                    (stamp if manual else None, "The live index is empty or refreshing. Your baseline was not changed; we will retry.",
                     scout_id, account_id, row["version"]),
                )
                current = data.get_scout(tx, account_id, scout_id)
            return data._scout_out(current) if current else None
    required, preferred, excluded = (
        data.stored_terms(row[k]) for k in ("required_terms", "preferred_terms", "excluded_terms")
    )
    result = scout.match_snapshot(snapshot, required, preferred, excluded, row["freshness"])
    matches = [m for m in result["matches"] if _safe_http_url(m["job"]["url"])]
    skipped = result["excluded_unverified_sources"]
    present = snapshot.get("index_hashes") or {j["job_hash"] for j in snapshot["items"]}
    with db.tx() as tx:
        current, ok = _still_checkable(db, tx, account_id, scout_id, row["version"])
        if not current or not ok:
            # Edited, paused or deleted while we were matching; the next run uses the new state.
            return data._scout_out(current) if current else None
        if manual and not manual_check_allowed(current):
            raise data.Limited("Checked moments ago. Try again in a few seconds.")
        stamp = iso_now()
        seen = _refresh_seen(tx, scout_id, present, stamp)
        fresh = [m for m in matches if m["job"]["job_hash"] not in seen]
        if not current["baseline_done"]:
            to_mark, notify = fresh, []
        else:
            notify = fresh[:MAX_NEW_PER_RUN]
            to_mark = notify
        for start in range(0, len(to_mark), 300):
            chunk = to_mark[start:start+300]
            tx.run(
                "INSERT INTO scout_seen (scout_id, job_hash, seen_at) VALUES "
                + ",".join(["(?,?,?)"] * len(chunk)) + " ON CONFLICT DO NOTHING",
                [value for m in chunk for value in (scout_id, m["job"]["job_hash"], stamp)],
            )
        params = []
        for match in notify:
            job = match["job"]
            params.extend((uuid.uuid4().hex, account_id, scout_id, current["name"], job["job_hash"], job["company_name"],
                           job["title"], job.get("location") or "", job["url"], _evidence(match),
                           job.get("scout_first_seen_at"), stamp))
        inserted = []
        if notify:
            inserted = tx.all(
                "INSERT INTO inbox_items (id, account_id, scout_id, scout_name, job_hash, company_name, title,"
                " location, url, evidence, index_first_seen_at, created_at) VALUES "
                + ",".join(["(?,?,?,?,?,?,?,?,?,?,?,?)"] * len(notify))
                + " ON CONFLICT DO NOTHING RETURNING job_hash, title, company_name", params,
            )
        added = len(inserted)
        pending = len(fresh) - len(notify) if current["baseline_done"] else 0
        if not current["baseline_done"]:
            detail = f"Baseline set with {len(matches)} current matches. New matches will appear in your inbox."
        elif added:
            detail = f"{added} new match{'es' if added != 1 else ''} added to your inbox."
        else:
            detail = "No new matches since the last check."
        if pending:
            detail += f" {pending} more will be added on the next check."
        if skipped:
            detail += f" {skipped} listings with failed or unknown source checks were skipped and will be rechecked."
        tx.run(
            "UPDATE scouts SET baseline_done = 1, last_checked_at = ?, last_status = ?, last_detail = ?,"
            " last_match_count = ?, last_new_count = ?, pending_matches = ? WHERE id = ? AND account_id = ?",
            (stamp, "partial" if skipped else "ok", detail, len(matches), added, pending, scout_id, account_id),
        )
        tx.run(
            "DELETE FROM inbox_items WHERE account_id = ? AND read_at IS NOT NULL AND id NOT IN"
            " (SELECT id FROM inbox_items WHERE account_id = ? ORDER BY created_at DESC LIMIT ?)",
            (account_id, account_id, data.MAX_INBOX),
        )
        updated = data._scout_out(data.get_scout(tx, account_id, scout_id))
    if inserted and digests is not None:
        digests[account_id].extend(inserted)
    elif inserted:
        email.digest(db, account_id, inserted)
    return updated


def manual_check_allowed(scout_row: dict[str, Any]) -> bool:
    last = scout_row.get("last_checked_at")
    return not last or last < iso_now(-MANUAL_COOLDOWN)


def run_due_checks(db: Database, *, interval: timedelta, batch: int = DEFAULT_BATCH,
                   index_last_finished_at: str | None = None, dispatch=None, check_owner=None) -> dict[str, int]:
    """Check up to ``batch`` enabled scouts (oldest check first) whose owners keep the inbox on."""
    summary = {"checked": 0, "failed": 0, "skipped_index": 0}
    cutoff = iso_now(-interval / 2)
    epoch = parse_iso_datetime(index_last_finished_at)
    sql, params = _eligible(db)
    if epoch:
        sql += " AND (s.last_checked_at IS NULL OR s.last_checked_at < ? OR s.pending_matches > 0 OR s.last_status='error')"
        params += (iso(epoch),)
    with db.read_tx() as tx:
        due = tx.all(
            sql + " AND (s.last_checked_at IS NULL OR s.last_checked_at < ?)"
            " ORDER BY s.last_checked_at ASC NULLS FIRST, s.id LIMIT ?",
            (*params, cutoff, batch),
        )
    if not due:
        return summary
    snapshot = read_index_snapshot()
    if not snapshot_usable(snapshot):
        summary["skipped_index"] = 1
        return summary
    digests = defaultdict(list)
    for row in due:
        if check_owner:
            check_owner()
        try:
            check_scout(db, row["account_id"], row["id"], snapshot, digests=digests)
            summary["checked"] += 1
        except Exception as exc:  # One bad scout must not stop the batch; its seen set is unchanged.
            summary["failed"] += 1
            logger.warning("Scout inbox check failed (%s); it will be retried.", type(exc).__name__)
            _record_failure(db, row["account_id"], row["id"], row["version"])
    if db.email:
        for account_id, jobs in digests.items():
            if check_owner:
                check_owner()
            (dispatch or email.digest)(db, account_id, jobs)
    return summary


def _record_failure(db: Database, account_id: str, scout_id: str, version: int) -> None:
    """Mark the failed check, unless the scout was edited, paused or deleted (or the inbox paused) since."""
    try:
        with db.tx() as tx:
            _, ok = _still_checkable(db, tx, account_id, scout_id, version)
            if ok:
                tx.run(
                    "UPDATE scouts SET last_status = 'error', last_detail = ? WHERE id = ? AND account_id = ?"
                    " AND version = ?",
                    ("The last check failed. It will be retried automatically.", scout_id, account_id, version),
                )
    except Exception as exc:
        logger.warning("Could not record a failed scout check (%s); it will still be retried.", type(exc).__name__)


async def inbox_loop(db: Database, index_state: dict[str, Any]) -> None:
    pool = ThreadPoolExecutor(max_workers=2, thread_name_prefix="scout-digest")
    slots = threading.BoundedSemaphore(DEFAULT_BATCH)

    def dispatch(database, account_id, jobs):
        if slots.acquire(blocking=False):
            pool.submit(email.digest, database, account_id, jobs).add_done_callback(lambda _: slots.release())
        else:
            logger.warning("Digest queue full; matches remain in the inbox")

    try:
        await _run_loop(db, index_state, dispatch)
    finally:
        await asyncio.to_thread(pool.shutdown, cancel_futures=True)


async def _run_loop(db: Database, index_state: dict[str, Any], dispatch) -> None:
    from . import alerts

    minutes = float(os.environ.get("SAAS_INBOX_CHECK_MINUTES", "30") or "30")
    interval = timedelta(minutes=max(minutes, 5.0))
    await asyncio.sleep(float(os.environ.get("SAAS_INBOX_FIRST_DELAY_SECONDS", "60") or "60"))
    while True:
        try:
            if not index_state.get("running"):
                summary = await asyncio.to_thread(run_due_checks, db, interval=interval, dispatch=dispatch,
                                                  index_last_finished_at=index_state.get("last_finished_at"))
                if summary["checked"] or summary["failed"]:
                    logger.info("Scout inbox run: %s checked, %s failed", summary["checked"], summary["failed"])
                if db.email:
                    await asyncio.to_thread(alerts.dispatch, db)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning("Scout inbox run failed (%s); retrying next interval.", type(exc).__name__)
        await asyncio.sleep(interval.total_seconds())
