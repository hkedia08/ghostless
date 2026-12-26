"""Read-only probe policy. Never crawl, acquire a durable connection or rebuild a snapshot here."""

import os
from datetime import UTC, datetime

from . import history, saas, seo
from .live_index import DEFAULT_REFRESH_INTERVAL_HOURS


def _age_seconds(stamp: object, now: datetime) -> int | None:
    if not isinstance(stamp, str):
        return None
    try:
        instant = datetime.fromisoformat(stamp)
        if instant.tzinfo is not None and instant <= now:
            return int((now - instant).total_seconds())
    except (ValueError, OverflowError):
        pass
    return None


def _stale_after() -> int:
    try:
        hours = float(os.getenv("JOBOS_REFRESH_HOURS", ""))
    except ValueError:
        hours = DEFAULT_REFRESH_INTERVAL_HOURS
    # Allow one missed cycle, bounded by the 72h history restore window.
    return int(min(72 * 3600, 2 * max(300, hours * 3600)))


def assess(indexing: dict, *, live: bool, storage: bool, has_rows: bool = False) -> dict:
    accounts = "ready" if saas.RUNTIME.ready else "disabled"
    if os.getenv("SAAS_ENABLED", "").strip() == "1" and not saas.RUNTIME.ready:
        accounts = "unavailable"
    issues = []
    if not storage:
        issues.append("storage_unavailable")
    if accounts == "unavailable":
        issues.append("accounts_unavailable")
    ready = not issues
    refreshing = live and bool(indexing.get("running"))
    details = {}
    if live and storage:
        snap = seo.get_seo_snapshot()
        published_jobs = snap.total_jobs if snap else 0
        if not published_jobs or not has_rows:
            issues.append("inventory_empty")
            ready = False
        if history.get_history_db() is None:
            issues.append("history_unavailable")
        if indexing.get("last_error"):
            issues.append("refresh_failed")
        inventory = indexing.get("inventory")
        inventory = inventory if isinstance(inventory, dict) else {}
        if indexing.get("boards_err") or inventory.get("failed_boards") or inventory.get("partial_errors"):
            issues.append("board_errors")
        if inventory.get("skipped_boards") or (not inventory.get("revision") and indexing.get("boards_skipped")):
            issues.append("boards_skipped")
        revision = inventory.get("revision")
        if type(revision) is not int or revision <= 0 or inventory.get("synchronized") is not True:
            issues.append("inventory_unsynchronized")
        now = datetime.now(UTC)
        age = _age_seconds(inventory.get("last_successful_check_at"), now)
        limit = _stale_after()
        # Rehydration, snapshot rebuilds and failed attempts are not source observations.
        source_age = min((
            checked for board in snap.companies.values()
            if board.total_open and board.health_ok and not board.truncated
            and (checked := _age_seconds(board.last_checked_at, now)) is not None
        ), default=None) if snap and published_jobs else None
        if published_jobs:
            if age is None or source_age is None:
                issues.append("inventory_age_unknown")
            if any(value is not None and value >= limit for value in (age, source_age)):
                issues.append("inventory_stale")
        details = {"published_jobs": published_jobs, "last_successful_check_age_seconds": age,
                   "source_age_seconds": source_age, "stale_after_seconds": limit}

    if not ready:
        status = "warming" if refreshing and storage and accounts != "unavailable" else "unavailable"
    elif issues:
        status = "degraded"
    else:
        status = "refreshing" if refreshing else "healthy"
    warnings = [issue for issue in issues if issue in ("board_errors", "boards_skipped")]
    return {"ok": not issues, "ready": ready, "status": status, "issues": issues, "warnings": warnings,
            "launch_blockers": [issue for issue in issues if issue not in warnings],
            "accounts": accounts, "refreshing": refreshing, **details}
