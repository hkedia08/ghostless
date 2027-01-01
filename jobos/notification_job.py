"""Opt-in, synchronous, single notification pass for a dedicated live worker.

The caller owns the initialized Workspace/history runtime, separate local mirror
and half-hour cadence. Importing this module starts nothing. A transport must be
explicitly supplied for a mail-enabled store; counts are attempts, not receipts
of delivery. Never replay a whole pass on an ambiguous result.
"""

from __future__ import annotations

import logging
import os
from collections.abc import Callable
from datetime import timedelta
from functools import partial
from inspect import iscoroutinefunction
from pathlib import Path

from . import history, inventory, live_index, saas, scout, seo
from .db import active_db_path
from .saas import alerts, email, inbox, storage
from .saas.config import oidc_pinned

logger = logging.getLogger(__name__)
INTERVAL = timedelta(minutes=30)
MAX_BATCH = 10
_OIDC_PINS = (("SAAS_EXPECTED_OIDC_ISSUER", "issuer"), ("SAAS_EXPECTED_OIDC_CLIENT_ID", "client_id"))


def _pins_contradicted(config) -> bool:
    # Startup enforces pins; recheck so a runtime built or re-pinned later cannot drift silently.
    return oidc_pinned() and any(not os.getenv(pin) or os.getenv(pin) != getattr(config, name, None)
                                 for pin, name in _OIDC_PINS)


def _possible_work(tx: storage.Tx, mail: bool) -> bool:
    # A superset of run_due_checks: no epoch or rank shortcut can hide a
    # first baseline, an error retry or overflow from an unchanged revision.
    if tx.one("""SELECT 1 FROM scouts s JOIN profiles p ON p.account_id=s.account_id
                 WHERE s.enabled=1 AND p.inbox_enabled=1
                 AND (s.last_checked_at IS NULL OR s.last_checked_at<=?) LIMIT 1""",
              (storage.iso_now(-INTERVAL / 2),)):
        return True
    if not mail:
        return False
    # dispatch also performs retention work, even with no verified recipients.
    day = storage.iso_now(-alerts._TTL)
    return bool(tx.one("""SELECT 1 WHERE
        EXISTS (SELECT 1 FROM email_alerts WHERE verified_at IS NOT NULL OR created_at<=?)
        OR EXISTS (SELECT 1 FROM alert_deliveries
                   WHERE (kind IN ('verify','reserved','digest_pending') AND sent_at<=?) OR sent_at<=?)
        OR EXISTS (SELECT 1 FROM email_alert_sent WHERE sent_at<=?)
        OR EXISTS (SELECT 1 FROM digest_roles_v1 WHERE sent_at<=?)""",
                       (day, day, storage.iso_now(-timedelta(days=30)), storage.iso_now(-timedelta(days=7)),
                        storage.iso_now(-email.DIGEST_RETENTION))))


def _guest_page(tx: storage.Tx, size: int) -> tuple[tuple[str, ...], int]:
    # Rotate a stable ordering without persisting address cursors. _deliver
    # still locks and rechecks current subscriptions, quotas and sent matches.
    total = tx.one("SELECT COUNT(DISTINCT email_hash) AS n FROM email_alerts WHERE verified_at IS NOT NULL")["n"]
    if not total:
        return (), 0
    slot = int(storage.now().timestamp() // INTERVAL.total_seconds())
    offset = (slot % ((total + size - 1) // size)) * size
    rows = tx.all("SELECT DISTINCT email_hash FROM email_alerts WHERE verified_at IS NOT NULL"
                  " ORDER BY email_hash LIMIT ? OFFSET ?", (size, offset))
    return tuple(r["email_hash"] for r in rows), max(0, total - len(rows))


def _evaluate(owner: inventory.Owner, revision: int, epoch: str, batch_size: int,
              sender: Callable[..., None] | None) -> dict:
    store = owner.db
    counts = dict(scout_attempts=0, guest_attempts=0, guest_rejected=0, guest_uncertain=0, scout_errors=0)

    def check_owner():
        if owner.revision() != revision:
            raise inventory.OwnershipLost

    def attempt(kind, *args, **kwargs):
        if sender is None:
            raise RuntimeError("No notification transport supplied")
        counts[kind + "_attempts"] += 1
        try:
            sender(*args, **kwargs)
        except alerts._MAIL_ERRORS as exc:
            if kind == "guest":
                counts["guest_rejected" if alerts._rejected(exc) else "guest_uncertain"] += 1
            else:
                counts["scout_errors"] += 1
            raise  # Let the release delivery path decide whether to retain its receipt.

    summary = inbox.run_due_checks(
        store, interval=INTERVAL, batch=batch_size, index_last_finished_at=epoch,
        dispatch=partial(email.digest, sender=partial(attempt, "scout")), check_owner=check_owner,
    )
    deferred = 0
    if store.email:
        check_owner()
        with owner.transaction(read_only=True) as tx:
            keys, deferred = _guest_page(tx, batch_size)
        alerts.dispatch(store, check_owner=check_owner, recipient_keys=keys, sender=partial(attempt, "guest"))
    return {"outcome": "evaluated", "revision": revision, **summary, **counts, "guest_keys_deferred": deferred}


def run_once(*, enabled: bool = False, sender: Callable[..., None] | None = None, batch_size: int = MAX_BATCH) -> dict:
    """Check at most batch_size Scouts and batch_size distinct verified guest addresses once."""
    if enabled is not True:
        return {"outcome": "disabled"}
    if type(batch_size) is not int or not 1 <= batch_size <= MAX_BATCH:
        raise ValueError(f"batch_size must be an integer from 1 to {MAX_BATCH}")
    runtime = saas.RUNTIME
    store = runtime.db
    mirror = os.getenv("JOBOS_DB_PATH", "").strip()
    if (not runtime.ready or not store or history.get_history_db() is not store
            or _pins_contradicted(runtime.config)
            or os.getenv("SAAS_ENABLED", "").strip() != "1" or os.getenv("JOBOS_LIVE_INDEX") != "1"
            or os.getenv("JOBOS_DISABLE_SCHEDULER") != "1" or os.getenv("JOBOS_DEMO") == "1" or not mirror
            or active_db_path().resolve() != Path(mirror).resolve()
            or (store._path and store._path.resolve() == active_db_path().resolve())):
        return {"outcome": "runtime_unavailable"}
    if store.email and (not callable(sender) or iscoroutinefunction(sender) or iscoroutinefunction(sender.__call__)):
        return {"outcome": "sender_required"}

    state = live_index.LIVE_INDEX_STATE
    if state["running"]:
        return {"outcome": "busy"}
    evaluating = False
    try:
        with inventory._claim(store) as owner:
            if owner is None:
                return {"outcome": "busy"}
            with owner.transaction(read_only=True) as tx:
                if tx.one("SELECT MAX(version) AS v FROM schema_migrations")["v"] != storage.SCHEMA_VERSION:
                    return {"outcome": "incompatible_schema"}
                if not _possible_work(tx, bool(store.email)):
                    return {"outcome": "idle"}
            cold = seo.get_seo_snapshot() is None
            if cold:
                live_index.initialize_public_index()
            inventory.follow(store, startup=cold)
            if state.get("last_error") or not inventory.notifications_ready(owner, state):
                return {"outcome": "withheld"}
            # A coordinated catch-up keeps the original sweep marker. Use the
            # later complete observation only for Scout due selection.
            version = state["inventory"]
            now = storage.now()
            sweep = scout.parse_timestamp(version["last_sweep_at"], now)
            checked = scout.parse_timestamp(version["last_successful_check_at"], now)
            if not sweep or not checked or owner.revision() != version["revision"]:
                return {"outcome": "withheld"}
            evaluating = True
            return _evaluate(owner, version["revision"], storage.iso(max(sweep, checked)), batch_size, sender)
    except (inventory.OwnershipLost, *history.database_errors(), ValueError, OverflowError) as exc:
        logger.warning("Notification pass interrupted (%s)", type(exc).__name__)
        return {"outcome": "reconciliation_required" if evaluating else "withheld"}
