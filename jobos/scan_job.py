"""One public inventory tick in a dedicated process; no web server, timer loop or delivery.

Set GHOSTLESS_SCAN_JOB=1 and GHOSTLESS_HISTORY_DATABASE_URL, then invoke
``python -m jobos.scan_job --expected-revision N``. Persist N from the shared
inventory before dispatch. A retry must reuse N, never the latest revision.
Use next_sweep_at and, if present, next_recovery_at for subsequent invocations.
An empty result refers to the eligible public inventory, not all employer roles.
"""

import asyncio
import json
import os
import re
import signal
import sys
from contextlib import closing, contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory

from . import db, history, inventory, saas, seo
from . import live_index as live
from .crawl import CHALLENGE_COOLDOWN
from .saas.config import _valid_database_url, oidc_pinned
from .saas.storage import Database
from .scout import parse_timestamp

MAX_SECONDS = 30 * 60
EXIT = {
    "published": 0, "confirmed_empty": 0, "disabled": 2, "invalid_arguments": 2,
    "invalid_storage": 2, "unsafe_runtime": 2, "invalid_catalog": 2,
    "busy": 3, "committed_degraded": 4, "not_due": 5, "failed": 6,
    "reconciliation_required": 10, "timeout": 124, "cancelled": 130,
}


def _version(owner: inventory.Owner) -> dict:
    with owner.transaction(read_only=True) as tx:
        return inventory.current(tx)


@contextmanager
def _mirror(store: Database):
    with TemporaryDirectory(prefix="ghostless-scan-") as directory:
        token = db.set_session_db_path(Path(directory) / "mirror.db")
        reports, db.REPORTS_DIR = db.REPORTS_DIR, Path(directory) / "reports"
        try:
            history.open_history_db(store)
            yield
        finally:
            history.close_history_db()
            db.REPORTS_DIR = reports
            db.reset_session_db_path(token)


def _due(version: dict, receipt: dict) -> str:
    if not version["revision"]:
        return "sweep"
    now = datetime.now(UTC)
    last = parse_timestamp(version["last_sweep_at"], now)
    if last is None:
        return "reconciliation_required"
    sweep = last + timedelta(hours=live.DEFAULT_REFRESH_INTERVAL_HOURS)
    receipt["next_sweep_at"] = history._stamp(sweep)
    if now >= sweep:
        return "sweep"
    cutoff = sweep - timedelta(seconds=CHALLENGE_COOLDOWN)
    recovery = parse_timestamp(version["next_recovery_at"], cutoff)
    if recovery and max(now, recovery) < cutoff:
        receipt["next_recovery_at"] = history._stamp(recovery)
        if now >= recovery:
            return "catch_up"
    return "not_due"


async def _tick(owner: inventory.Owner, receipt: dict) -> str:
    before = await inventory.blocking(_version, owner)
    start = receipt["start_revision"] = receipt["end_revision"] = before["revision"]
    if start != receipt["expected_revision"]:
        return "reconciliation_required"  # Even +1 could belong to another invocation.
    scope = _due(before, receipt)
    if scope not in ("sweep", "catch_up"):
        return scope

    # The release loader omits rejected entries. A subset must not look like a full sweep.
    try:
        configured = json.loads(live.PUBLIC_INDEX_PATH.read_bytes())["boards"]
        boards = live.load_public_catalog()
        automated = sum(not board.get("link_only") for board in boards)
        if (not automated or len(boards) != len(configured)
                or len({seo.canonical_slug(b["name"]) for b in boards}) != len(boards)
                or any(not b.get("slug") or b["ats_type"] not in live.PUBLIC_PROVIDERS for b in boards)):
            return "invalid_catalog"
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return "invalid_catalog"

    await inventory.blocking(live.initialize_public_index, boards)
    await inventory.blocking(inventory.follow, owner.db, startup=True)
    state = live.LIVE_INDEX_STATE
    if state.get("last_error") or state["inventory"]["revision"] != start:
        return "reconciliation_required"

    receipt.update(scope=scope, published=None, end_revision=None, next_sweep_at=None, next_recovery_at=None)
    try:
        result = await live.refresh_live_index(owner=owner, catch_up=scope == "catch_up")
    finally:
        # Cancellation can wait for a shielded commit; read again before releasing the lease.
        after = await inventory.blocking(_version, owner)
        receipt["end_revision"] = after["revision"]
    if after["revision"] != start + int(result["published"]):
        return "reconciliation_required"
    next_action = _due(after, receipt)
    if not result["published"]:
        receipt["published"] = False
        if result.get("reason") == "no_eligible_boards":
            return "not_due" if next_action == "not_due" else "reconciliation_required"
        return "failed"

    snap = seo.get_seo_snapshot()
    if (not snap or state.get("last_error") or state["inventory"]["revision"] != after["revision"]
            or state["inventory"]["coverage"] != after["coverage"]
            or result["scope"] != scope or (scope == "sweep" and result["boards_total"] != len(boards))
            or (scope == "catch_up" and after["last_sweep_at"] != before["last_sweep_at"])
            or next_action in ("sweep", "reconciliation_required")):
        return "reconciliation_required"
    receipt.update(
        published=True, visible_jobs=snap.total_jobs, jobs_indexed=result["jobs_indexed"], new_jobs=result["new_jobs"],
        scan={k: result["boards_" + k] for k in
              ("total", "complete", "partial", "partial_errors", "failed", "skipped", "link_only")},
        coverage=after["coverage"],
    )
    if (result["boards_err"] or result["boards_partial"] or result["boards_skipped"]
            or not after["synchronized"] or after["complete_boards"] != automated or after["partial_boards"]
            or after["failed_boards"] or after["skipped_boards"] or after["link_only_boards"] != len(boards) - automated):
        return "committed_degraded"
    if not snap.total_jobs:
        return "reconciliation_required" if result["jobs_indexed"] else "confirmed_empty"
    return "published"


async def _run(url: str, receipt: dict) -> str:
    loop, task = asyncio.get_running_loop(), asyncio.current_task()

    def terminate(signum, frame):
        if not task.cancelling():
            loop.call_soon_threadsafe(task.cancel)

    previous = signal.signal(signal.SIGTERM, terminate)
    try:
        async with asyncio.timeout(MAX_SECONDS):
            with closing(Database(url, history_only=True)) as store:
                if store.email is not None:
                    return "unsafe_runtime"
                async with inventory.claim(store) as owner:
                    if owner is None:
                        return "busy"
                    await inventory.blocking(store.migrate)
                    with _mirror(store):
                        return await _tick(owner, receipt)
    finally:
        signal.signal(signal.SIGTERM, previous)


def _dispatch(args: list[str], receipt: dict) -> str:
    if os.getenv("GHOSTLESS_SCAN_JOB") != "1":
        return "disabled"
    if (len(args) != 2 or args[0] != "--expected-revision" or not re.fullmatch(r"0|[1-9][0-9]{0,15}", args[1])
            or int(args[1]) >= 2**53 - 1):
        return "invalid_arguments"
    receipt["expected_revision"] = int(args[1])
    url = os.getenv("GHOSTLESS_HISTORY_DATABASE_URL", "").strip()
    if not _valid_database_url(url) or (
        url.lower().startswith("sqlite:///") and not Path(url[len("sqlite:///"):]).is_absolute()
    ):
        return "invalid_storage"
    # Refuse a delivery-capable process rather than borrowing its account pool or sender.
    if (any(os.getenv(key) for key in ("EMAIL_PROVIDER", "EMAIL_FROM", "GHOSTLESS_WEBHOOK_URL", "JOBOS_WEBHOOK_URL"))
            or any(os.getenv(key, "").strip() == "1" for key in ("JOBOS_DEMO", "SAAS_ENABLED", "BILLING_ENABLED"))
            or oidc_pinned()
            or saas.RUNTIME.ready or history.get_history_db() is not None or live.LIVE_INDEX_STATE["running"]):
        return "unsafe_runtime"
    return asyncio.run(_run(url, receipt))


def main(argv: list[str] | None = None) -> int:
    receipt = dict(schema=1, expected_revision=None, start_revision=None, end_revision=None, published=False,
                   scope=None, next_sweep_at=None, next_recovery_at=None)
    try:
        outcome = _dispatch(sys.argv[1:] if argv is None else argv, receipt)
    except (asyncio.CancelledError, KeyboardInterrupt):
        outcome = "cancelled"
    except TimeoutError:
        outcome = "timeout"
    except inventory.OwnershipLost:
        outcome = "reconciliation_required"
    except (*history.database_errors(), RuntimeError, ImportError, ValueError, OverflowError) as exc:
        receipt["error_type"] = type(exc).__name__
        outcome = "failed" if receipt["published"] is False else "reconciliation_required"
    print(json.dumps(dict(receipt, outcome=outcome, exit=EXIT[outcome]), separators=(",", ":")), flush=True)
    return EXIT[outcome]


if __name__ == "__main__":
    raise SystemExit(main())
