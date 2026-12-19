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
import uuid
from contextlib import closing
from datetime import timedelta
from typing import Any

from .. import scout
from ..db import get_conn, visible_jobs_sql
from . import billing, data, email
from .storage import Database, Tx, iso_now

logger = logging.getLogger(__name__)

MAX_NEW_PER_RUN = 25
DEFAULT_BATCH = 200
MANUAL_COOLDOWN = timedelta(seconds=30)
SEEN_RETENTION = timedelta(days=120)
SEEN_TOUCH = timedelta(days=30)


def read_index_snapshot() -> dict[str, Any]:
    with closing(get_conn()) as conn:
        snapshot = scout.read_snapshot(conn)
        # The match snapshot is capped; seen markers stay alive for every listing still in the index.
        snapshot["index_hashes"] = {
            r[0] for r in conn.execute(f"SELECT job_hash FROM jobs WHERE {visible_jobs_sql()}").fetchall()
        }
        return snapshot


def snapshot_usable(snapshot: dict[str, Any]) -> bool:
    return snapshot.get("total", 0) > 0 and any(j.get("scout_source_verified") for j in snapshot.get("items", []))


def _evidence(match: dict[str, Any]) -> str:
    return json.dumps(match["evidence"][:6])


def _eligible(db: Database) -> tuple[str, tuple]:
    # Apply the limit before batching: surplus Scouts after a downgrade must not starve other accounts.
    base = billing.summary(db.billing)["limits"]["scouts"]
    return (
        "SELECT s.id, s.account_id, s.version FROM scouts s JOIN profiles p ON p.account_id = s.account_id"
        " LEFT JOIN subscriptions b ON b.account_id = s.account_id"
        " WHERE s.enabled = 1 AND p.inbox_enabled = 1"
        " AND (SELECT COUNT(*) FROM scouts earlier WHERE earlier.account_id = s.account_id AND earlier.enabled = 1"
        " AND (earlier.created_at, earlier.id) < (s.created_at, s.id)) <"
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


def _refresh_seen(tx, scout_id: str, present: set[str], stamp: str) -> None:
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


def check_scout(db: Database, account_id: str, scout_id: str, snapshot: dict[str, Any]) -> dict[str, Any] | None:
    """Evaluate one scout against ``snapshot``. Returns the updated scout, or None if it vanished.

    Matching runs outside any transaction; results are written only if, under the account lock,
    the scout still has the version that was matched and neither it nor the whole inbox was paused
    meanwhile. Otherwise nothing is written and the current state is returned unchanged.
    """
    with db.tx() as tx:
        row = data.get_scout(tx, account_id, scout_id)
    if not row:
        return None
    stamp = iso_now()
    if not snapshot_usable(snapshot):
        with db.tx() as tx:
            current, ok = _still_checkable(db, tx, account_id, scout_id, row["version"])
            if current and ok:
                tx.run(
                    "UPDATE scouts SET last_status = 'waiting', last_detail = ? WHERE id = ? AND account_id = ?"
                    " AND version = ?",
                    ("The live index is empty or refreshing. Your baseline was not changed; we will retry.",
                     scout_id, account_id, row["version"]),
                )
                current = data.get_scout(tx, account_id, scout_id)
            return data._scout_out(current) if current else None
    required, preferred, excluded = (
        data.stored_terms(row[k]) for k in ("required_terms", "preferred_terms", "excluded_terms")
    )
    result = scout.match_snapshot(snapshot, required, preferred, excluded, row["freshness"])
    matches = result["matches"]
    skipped = result["excluded_unverified_sources"]
    present = {j["job_hash"] for j in snapshot.get("items", []) if j.get("job_hash")} | set(
        snapshot.get("index_hashes") or ()
    )
    with db.tx() as tx:
        current, ok = _still_checkable(db, tx, account_id, scout_id, row["version"])
        if not current or not ok:
            # Edited, paused or deleted while we were matching; the next run uses the new state.
            return data._scout_out(current) if current else None
        _refresh_seen(tx, scout_id, present, stamp)
        seen = {r["job_hash"] for r in tx.all("SELECT job_hash FROM scout_seen WHERE scout_id = ?", (scout_id,))}
        fresh = [m for m in matches if m["job"]["job_hash"] not in seen]
        if not current["baseline_done"]:
            to_mark, notify = fresh, []
        else:
            notify = fresh[:MAX_NEW_PER_RUN]
            to_mark = notify
        for match in to_mark:
            tx.run(
                "INSERT INTO scout_seen (scout_id, job_hash, seen_at) VALUES (?, ?, ?) ON CONFLICT DO NOTHING",
                (scout_id, match["job"]["job_hash"], stamp),
            )
        inserted = []
        for match in notify:
            job = match["job"]
            if tx.run(
                "INSERT INTO inbox_items (id, account_id, scout_id, scout_name, job_hash, company_name, title,"
                " location, url, evidence, index_first_seen_at, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)"
                " ON CONFLICT DO NOTHING",
                (uuid.uuid4().hex, account_id, scout_id, current["name"], job["job_hash"], job["company_name"],
                 job["title"], job.get("location") or "", job["url"], _evidence(match),
                 job.get("scout_first_seen_at"), stamp),
            ):
                inserted.append(job)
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
            " last_match_count = ?, last_new_count = ? WHERE id = ? AND account_id = ?",
            (stamp, "partial" if skipped else "ok", detail, len(matches), added, scout_id, account_id),
        )
        tx.run(
            "DELETE FROM inbox_items WHERE account_id = ? AND read_at IS NOT NULL AND id NOT IN"
            " (SELECT id FROM inbox_items WHERE account_id = ? ORDER BY created_at DESC LIMIT ?)",
            (account_id, account_id, data.MAX_INBOX),
        )
        updated = data._scout_out(data.get_scout(tx, account_id, scout_id))
    if inserted:
        email.digest(db, account_id, inserted)
    return updated


def manual_check_allowed(scout_row: dict[str, Any]) -> bool:
    last = scout_row.get("last_checked_at")
    return not last or last < iso_now(-MANUAL_COOLDOWN)


def run_due_checks(db: Database, *, interval: timedelta, batch: int = DEFAULT_BATCH) -> dict[str, int]:
    """Check up to ``batch`` enabled scouts (oldest check first) whose owners keep the inbox on."""
    snapshot = read_index_snapshot()
    summary = {"checked": 0, "failed": 0, "skipped_index": 0}
    if not snapshot_usable(snapshot):
        summary["skipped_index"] = 1
        return summary
    cutoff = iso_now(-interval / 2)
    sql, params = _eligible(db)
    with db.tx() as tx:
        due = tx.all(
            sql + " AND (s.last_checked_at IS NULL OR s.last_checked_at < ?)"
            " ORDER BY CASE WHEN s.last_checked_at IS NULL THEN 0 ELSE 1 END, s.last_checked_at LIMIT ?",
            (*params, cutoff, batch),
        )
    for row in due:
        try:
            check_scout(db, row["account_id"], row["id"], snapshot)
            summary["checked"] += 1
        except Exception as exc:  # One bad scout must not stop the batch; its seen set is unchanged.
            summary["failed"] += 1
            logger.warning("Scout inbox check failed (%s); it will be retried.", type(exc).__name__)
            _record_failure(db, row["account_id"], row["id"], row["version"])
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
    minutes = float(os.environ.get("SAAS_INBOX_CHECK_MINUTES", "30") or "30")
    interval = timedelta(minutes=max(minutes, 5.0))
    await asyncio.sleep(float(os.environ.get("SAAS_INBOX_FIRST_DELAY_SECONDS", "60") or "60"))
    while True:
        try:
            if not index_state.get("running"):
                summary = await asyncio.to_thread(run_due_checks, db, interval=interval)
                if summary["checked"] or summary["failed"]:
                    logger.info("Scout inbox run: %s checked, %s failed", summary["checked"], summary["failed"])
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning("Scout inbox run failed (%s); retrying next interval.", type(exc).__name__)
        await asyncio.sleep(interval.total_seconds())
