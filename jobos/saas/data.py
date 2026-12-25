"""Server-side account data for Ghostless. Every query is scoped by the signed-in account id.

Accounts are keyed by the verified (issuer, subject) pair *and* the product (``ghostless``), and all
reads and writes are limited to the signed-in account on the server.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import secrets
import uuid
from datetime import date, timedelta
from typing import Any

from .. import scout
from ..ghost_xray import _safe_http_url
from . import billing, email
from .config import PRODUCT
from .storage import Database, Tx, iso, iso_now, now

SESSION_TTL = timedelta(days=30)
SESSION_IDLE = timedelta(days=7)
SESSION_TOUCH = timedelta(minutes=5)
LOGIN_STATE_TTL = timedelta(minutes=10)
MAX_PENDING_LOGINS = 5000

MAX_SCOUTS = billing.DEFAULT_LIMITS["scouts"]
MAX_TRACKED = billing.DEFAULT_LIMITS["tracked"]
MAX_INBOX = 500
MAX_NOTE = 2000
MAX_NAME = 60
MAX_FEEDBACK = 1000
FEEDBACK_PER_DAY = 10
TRACK_STATUSES = ("SAVED", "APPLYING", "APPLIED", "INTERVIEWING", "OFFER", "CLOSED")
FEEDBACK_KINDS = ("idea", "problem", "praise")
METRIC_ACTIONS = ("scout_saved", "scout_checked", "role_tracked", "role_updated", "inbox_reviewed")


class Conflict(Exception):
    """The client edited an older version. ``current`` is the server copy (or None if deleted)."""

    def __init__(self, current: dict[str, Any] | None):
        super().__init__("conflict")
        self.current = current


class Invalid(ValueError):
    pass


class NotFound(LookupError):
    pass


class Limited(Exception):
    pass


def token_hash(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def _clean_text(value: Any, limit: int, *, field: str, allow_newlines: bool = False) -> str:
    if value is None:
        return ""
    if not isinstance(value, str):
        raise Invalid(f"{field} must be text")
    text = value.strip()
    if len(text) > limit:
        raise Invalid(f"{field} is limited to {limit} characters")
    allowed = "\n\t" if allow_newlines else ""
    if any((ord(ch) < 32 and ch not in allowed) or 0xD800 <= ord(ch) <= 0xDFFF or ch in "\ufffe\uffff" for ch in text):
        raise Invalid(f"{field} cannot contain control characters")
    return text


# ---------------------------------------------------------------- sign-in state and sessions


def save_login_state(db: Database, state: str, nonce: str, code_verifier: str, next_path: str | None = None) -> None:
    with db.tx() as tx:
        tx.run("DELETE FROM login_states WHERE expires_at < ?", (iso_now(),))
        pending = tx.one("SELECT COUNT(*) AS n FROM login_states")
        if pending and int(pending["n"]) >= MAX_PENDING_LOGINS:
            raise Limited("too many pending sign-ins")
        tx.run(
            "INSERT INTO login_states (state_hash, nonce, code_verifier, created_at, expires_at, next_path)"
            " VALUES (?, ?, ?, ?, ?, ?)",
            (token_hash(state), nonce, code_verifier, iso_now(), iso_now(LOGIN_STATE_TTL), next_path),
        )


def consume_login_state(db: Database, state: str) -> dict[str, str] | None:
    """Atomically remove a state so it can be used exactly once; expired states never validate."""
    with db.tx() as tx:
        row = tx.one(
            "DELETE FROM login_states WHERE state_hash = ? RETURNING nonce, code_verifier, expires_at, next_path",
            (token_hash(state),),
        )
    if not row or row["expires_at"] < iso_now():
        return None
    return {key: row[key] for key in ("nonce", "code_verifier", "next_path") if row[key] is not None}


def sign_in(db: Database, issuer: str, subject: str, replaced_token: str | None = None) -> dict[str, Any]:
    """Find or create the product account for a verified identity and open a fresh session."""
    stamp = iso_now()
    token = secrets.token_urlsafe(32)
    csrf = secrets.token_urlsafe(32)
    with db.tx() as tx:
        if replaced_token:
            tx.run("DELETE FROM sessions WHERE token_hash = ?", (token_hash(replaced_token),))
        tx.run("DELETE FROM sessions WHERE expires_at < ? OR last_seen_at < ?", (stamp, iso_now(-SESSION_IDLE)))
        # Upsert so simultaneous first sign-ins of one identity (two tabs or devices) converge on a
        # single account instead of one of them failing on the unique (product, issuer, subject) key.
        created = bool(tx.run(
            "INSERT INTO accounts (id, product, issuer, subject, created_at, last_login_at) VALUES (?, ?, ?, ?, ?, ?)"
            " ON CONFLICT (product, issuer, subject) DO NOTHING",
            (uuid.uuid4().hex, PRODUCT, issuer, subject, stamp, stamp),
        ))
        account = tx.one(
            "SELECT id FROM accounts WHERE product = ? AND issuer = ? AND subject = ?", (PRODUCT, issuer, subject)
        )
        account_id = account["id"]
        if not created:
            tx.run("UPDATE accounts SET last_login_at = ? WHERE id = ?", (stamp, account_id))
        tx.run(
            "INSERT INTO profiles (account_id, inbox_enabled, updated_at) VALUES (?, 1, ?)"
            " ON CONFLICT (account_id) DO NOTHING",
            (account_id, stamp),
        )
        tx.run(
            "INSERT INTO sessions (token_hash, account_id, csrf_token, created_at, last_seen_at, expires_at)"
            " VALUES (?, ?, ?, ?, ?, ?)",
            (token_hash(token), account_id, csrf, stamp, stamp, iso_now(SESSION_TTL)),
        )
    return {"token": token, "account_id": account_id, "created": created}


def load_session(db: Database, token: str) -> dict[str, Any] | None:
    stamp = now()
    with db.read_tx() as tx:
        row = tx.one(
            "SELECT s.account_id, s.csrf_token, s.last_seen_at, s.expires_at, a.created_at AS account_created_at"
            " FROM sessions s JOIN accounts a ON a.id = s.account_id"
            " WHERE s.token_hash = ? AND a.product = ?",
            (token_hash(token), PRODUCT),
        )
    if not row or row["expires_at"] < iso(stamp) or row["last_seen_at"] < iso(stamp - SESSION_IDLE):
        return None
    if row["last_seen_at"] < iso(stamp - SESSION_TOUCH):
        with db.tx() as tx:
            tx.run("UPDATE sessions SET last_seen_at = ? WHERE token_hash = ? AND last_seen_at < ?",
                   (iso(stamp), token_hash(token), iso(stamp)))
    return row


def csrf_matches(session: dict[str, Any], supplied: str | None) -> bool:
    return bool(supplied) and hmac.compare_digest(session["csrf_token"].encode(), supplied.encode())


def revoke_session(db: Database, token: str) -> None:
    with db.tx() as tx:
        tx.run("DELETE FROM sessions WHERE token_hash = ?", (token_hash(token),))


# ---------------------------------------------------------------- metrics (opt-in, no terms or PII)


def record_action(tx: Tx, account_id: str, action: str) -> None:
    """Count an action for an opted-in account.

    Takes the account lock (a no-op if this transaction already holds it) so the opt-in read and the
    activity-day insert cannot interleave with an opt-out that deletes activity days. Callers that
    write other account rows first must lock the account before those writes to keep lock order.
    """
    if action not in METRIC_ACTIONS:
        return
    if not tx.lock_account(account_id):
        return
    profile = tx.one("SELECT metrics_opt_in FROM profiles WHERE account_id = ?", (account_id,))
    if not profile or not profile["metrics_opt_in"]:
        return
    day = iso_now()[:10]
    tx.run("INSERT INTO activity_days (account_id, day) VALUES (?, ?) ON CONFLICT DO NOTHING", (account_id, day))
    tx.run(
        "INSERT INTO action_counts (day, action, count) VALUES (?, ?, 1)"
        " ON CONFLICT (day, action) DO UPDATE SET count = action_counts.count + 1",
        (day, action),
    )


def metrics_report(db: Database, days: int = 28) -> dict[str, Any]:
    """Aggregate counts only: distinct active and returning opted-in accounts, and action totals."""
    today = date.fromisoformat(iso_now()[:10])
    since = (today - timedelta(days=days - 1)).isoformat()
    week = (today - timedelta(days=6)).isoformat()
    with db.read_tx() as tx:
        daily = tx.all(
            "SELECT day, COUNT(*) AS active_accounts FROM activity_days WHERE day >= ? GROUP BY day ORDER BY day",
            (since,),
        )
        weekly = tx.one(
            "WITH active AS ("
            " SELECT account_id, COUNT(*) AS active_days, MIN(day) AS first_day"
            " FROM activity_days WHERE day BETWEEN ? AND ? GROUP BY account_id"
            ") SELECT COUNT(*) AS active_accounts,"
            " COUNT(CASE WHEN active_days >= 2 THEN 1 END) AS repeat_accounts,"
            " COUNT(CASE WHEN active_days >= 2 OR EXISTS ("
            " SELECT 1 FROM activity_days b WHERE b.account_id = active.account_id AND b.day < active.first_day"
            " ) THEN 1 END) AS returning_accounts FROM active",
            (week, today.isoformat()),
        )
        actions = tx.all(
            "SELECT action, SUM(count) AS total FROM action_counts WHERE day >= ? GROUP BY action ORDER BY action",
            (since,),
        )
        opted = tx.one("SELECT COUNT(*) AS n FROM profiles WHERE metrics_opt_in = 1")
        accounts = tx.one("SELECT COUNT(*) AS n FROM accounts WHERE product = ?", (PRODUCT,))
        feedback = tx.one("SELECT COUNT(*) AS n FROM feedback WHERE created_at >= ?", (since,))
    active_accounts = int(weekly["active_accounts"])
    repeat_accounts = int(weekly["repeat_accounts"])
    return {
        "window_days": days,
        "accounts": int(accounts["n"]),
        "metrics_opted_in_accounts": int(opted["n"]),
        "daily_active_accounts": [{"day": r["day"], "active": int(r["active_accounts"])} for r in daily],
        "active_accounts_last_7_days": active_accounts,
        "returning_accounts_last_7_days": int(weekly["returning_accounts"]),
        "repeat_accounts_last_7_days": repeat_accounts,
        "repeat_account_rate_last_7_days_pct": (
            round(100 * repeat_accounts / active_accounts, 1) if active_accounts else None
        ),
        "actions": {r["action"]: int(r["total"]) for r in actions},
        "feedback_messages": int(feedback["n"]),
        "note": (
            "Activity counts use opted-in Workspace actions. Repeat accounts are active on at least two "
            "UTC dates within the last 7 UTC dates, including today. Returning accounts may count an "
            "earlier date outside that window. These counts do not measure guest usage or cohort retention."
        ),
    }


def list_feedback(db: Database, limit: int = 50) -> list[dict[str, Any]]:
    with db.read_tx() as tx:
        return tx.all("SELECT kind, message, created_at FROM feedback ORDER BY created_at DESC LIMIT ?", (limit,))


# ---------------------------------------------------------------- profile


def _profile(tx: Tx, account_id: str) -> dict[str, Any]:
    row = tx.one(
        "SELECT display_name, onboarded, metrics_opt_in, inbox_enabled, notification_email,"
        " email_alerts_enabled, notification_email_verified_at, version, updated_at FROM profiles"
        " WHERE account_id = ?",
        (account_id,),
    )
    if not row:
        raise NotFound("profile")
    for key in ("onboarded", "metrics_opt_in", "inbox_enabled", "email_alerts_enabled"):
        row[key] = bool(row[key])
    return row


def account_summary(db: Database, account_id: str) -> dict[str, Any]:
    with db.read_tx() as tx:
        profile = _profile(tx, account_id)
        plan = billing.entitlements(db, tx, account_id)
        counts = tx.one(
            "SELECT (SELECT COUNT(*) FROM scouts WHERE account_id = ?) AS scouts,"
            " (SELECT COUNT(*) FROM tracked_roles WHERE account_id = ?) AS tracked,"
            " (SELECT COUNT(*) FROM inbox_items WHERE account_id = ? AND read_at IS NULL) AS unread",
            (account_id, account_id, account_id),
        )
        insights = db.outcomes and db.outcomes.available(tx, account_id)
    return {"profile": profile, "counts": {k: int(v) for k, v in counts.items()},
            **({"outcome_insights": True} if insights else {}),
            "billing": plan, "limits": plan["limits"], "email_available": db.email is not None,
            "email_allowed": db.email is not None and (not db.billing.requested or plan["plan"] == "pro")}


def update_profile(db: Database, account_id: str, base_version: int, changes: dict[str, Any]) -> dict[str, Any]:
    clean: dict[str, Any] = {}
    if "display_name" in changes:
        clean["display_name"] = _clean_text(changes["display_name"], MAX_NAME, field="Display name")
    if "notification_email" in changes:
        address = _clean_text(changes["notification_email"], 254, field="Notification email")
        if address and not email.valid_address(address):
            raise Invalid("Enter a valid notification email address.")
        clean["notification_email"] = address
    for key in ("onboarded", "metrics_opt_in", "inbox_enabled", "email_alerts_enabled"):
        if key in changes:
            if not isinstance(changes[key], bool):
                raise Invalid(f"{key} must be true or false")
            clean[key] = int(changes[key])
    with db.tx() as tx:
        if not tx.lock_account(account_id):
            raise NotFound("profile")
        current = _profile(tx, account_id)
        if current["version"] != base_version:
            raise Conflict(current)
        if "notification_email" in clean and clean["notification_email"] != current["notification_email"]:
            clean.update(email_alerts_enabled=0, notification_email_verified_at=None, verification_key=None)
        if clean.get("email_alerts_enabled"):
            if not clean.get("notification_email", current["notification_email"]):
                raise Invalid("Enter a notification email to turn on Scout digests.")
            if not email.allowed(db, tx, account_id):
                raise Invalid("Email digests are not available on this plan or deployment.")
            if not current["notification_email_verified_at"]:
                raise Invalid("Verify your notification email before enabling digests.")
        if clean:
            assignments = ", ".join(f"{key} = ?" for key in clean)
            changed = tx.run(
                f"UPDATE profiles SET {assignments}, version = version + 1, updated_at = ?"
                " WHERE account_id = ? AND version = ?",
                (*clean.values(), iso_now(), account_id, base_version),
            )
            if not changed:
                raise Conflict(_profile(tx, account_id))
            if clean.get("metrics_opt_in") == 0:
                # Opting out also forgets this account's past activity days.
                tx.run("DELETE FROM activity_days WHERE account_id = ?", (account_id,))
        return _profile(tx, account_id)


# ---------------------------------------------------------------- saved scouts


SCOUT_COLUMNS = (
    "id, name, required_terms, preferred_terms, excluded_terms, freshness, enabled, version, created_at, updated_at,"
    " baseline_done, last_checked_at, last_status, last_detail, last_match_count, last_new_count"
)


def _scout_out(row: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": row["id"], "name": row["name"],
        "required": row["required_terms"], "preferred": row["preferred_terms"], "excluded": row["excluded_terms"],
        "freshness": row["freshness"], "enabled": bool(row["enabled"]), "version": row["version"],
        "created_at": row["created_at"], "updated_at": row["updated_at"],
        "baseline_done": bool(row["baseline_done"]), "last_checked_at": row["last_checked_at"],
        "last_status": row["last_status"], "last_detail": row["last_detail"],
        "last_match_count": row["last_match_count"], "last_new_count": row["last_new_count"],
    }


def validate_criteria(required: Any, preferred: Any, excluded: Any, freshness: Any) -> tuple[str, str, str, str]:
    """Validate criteria and return them in the compact ``a,b`` form that ``scout.terms`` length-checks."""
    try:
        must, want, avoid = scout.criteria(required, preferred, excluded)
        if freshness not in scout.FRESHNESS_OPTIONS:
            raise ValueError(f"freshness must be one of: {', '.join(scout.FRESHNESS_OPTIONS)}")
    except ValueError as exc:
        raise Invalid(str(exc)) from exc
    return ",".join(must), ",".join(want), ",".join(avoid), freshness


def stored_terms(value: str | None) -> list[str]:
    """Phrases from a stored criteria column (already validated; also reads older ``a, b`` rows)."""
    return sorted({t.strip() for t in (value or "").split(",") if t.strip()})


def _stored_criteria(row: dict[str, Any]) -> tuple[str, str, str, str]:
    return (
        ",".join(stored_terms(row["required_terms"])), ",".join(stored_terms(row["preferred_terms"])),
        ",".join(stored_terms(row["excluded_terms"])), row["freshness"],
    )


def _duplicate_scout(tx: Tx, account_id: str, criteria: tuple[str, str, str, str], except_id: str = "") -> bool:
    rows = tx.all(
        "SELECT id, required_terms, preferred_terms, excluded_terms, freshness FROM scouts WHERE account_id = ?",
        (account_id,),
    )
    return any(r["id"] != except_id and _stored_criteria(r) == criteria for r in rows)


def list_scouts(db: Database, account_id: str) -> list[dict[str, Any]]:
    with db.read_tx() as tx:
        rows = tx.all(f"SELECT {SCOUT_COLUMNS} FROM scouts WHERE account_id = ? ORDER BY created_at, id", (account_id,))
    return [_scout_out(r) for r in rows]


def get_scout(tx: Tx, account_id: str, scout_id: str) -> dict[str, Any] | None:
    return tx.one(f"SELECT {SCOUT_COLUMNS} FROM scouts WHERE id = ? AND account_id = ?", (scout_id, account_id))


def create_scout(db: Database, account_id: str, body: dict[str, Any]) -> dict[str, Any]:
    required, preferred, excluded, freshness = validate_criteria(
        body.get("required"), body.get("preferred"), body.get("excluded"), body.get("freshness", "no_ghost"),
    )
    name = _clean_text(body.get("name"), MAX_NAME, field="Name") or required[:MAX_NAME]
    stamp = iso_now()
    scout_id = uuid.uuid4().hex
    with db.tx() as tx:
        if not tx.lock_account(account_id):
            raise NotFound("account")
        count = tx.one("SELECT COUNT(*) AS n FROM scouts WHERE account_id = ?", (account_id,))
        limit = billing.entitlements(db, tx, account_id)["limits"]["scouts"]
        if int(count["n"]) >= limit:
            raise Limited(f"You can save up to {limit} scouts. Delete one first.")
        if _duplicate_scout(tx, account_id, (required, preferred, excluded, freshness)):
            raise Invalid("You already saved a scout with these exact criteria.")
        tx.run(
            "INSERT INTO scouts (id, account_id, name, required_terms, preferred_terms, excluded_terms, freshness,"
            " created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (scout_id, account_id, name, required, preferred, excluded, freshness, stamp, stamp),
        )
        record_action(tx, account_id, "scout_saved")
        return _scout_out(get_scout(tx, account_id, scout_id))


def update_scout(db: Database, account_id: str, scout_id: str, base_version: int, body: dict[str, Any]) -> dict[str, Any]:
    with db.tx() as tx:
        if not tx.lock_account(account_id):
            raise Conflict(None)
        current = get_scout(tx, account_id, scout_id)
        if not current:
            raise Conflict(None)
        if current["version"] != base_version:
            raise Conflict(_scout_out(current))
        stored = _stored_criteria(current)
        required, preferred, excluded, freshness = validate_criteria(
            body.get("required", stored[0]), body.get("preferred", stored[1]),
            body.get("excluded", stored[2]), body.get("freshness", stored[3]),
        )
        name = _clean_text(body.get("name", current["name"]), MAX_NAME, field="Name") or required[:MAX_NAME]
        enabled = body.get("enabled", bool(current["enabled"]))
        if not isinstance(enabled, bool):
            raise Invalid("enabled must be true or false")
        criteria_changed = (required, preferred, excluded, freshness) != stored
        if criteria_changed and _duplicate_scout(tx, account_id, (required, preferred, excluded, freshness), scout_id):
            raise Invalid("You already saved a scout with these exact criteria.")
        changed = tx.run(
            "UPDATE scouts SET name = ?, required_terms = ?, preferred_terms = ?, excluded_terms = ?, freshness = ?,"
            " enabled = ?, version = version + 1, updated_at = ?,"
            " baseline_done = CASE WHEN ? = 1 THEN 0 ELSE baseline_done END,"
            " last_status = CASE WHEN ? = 1 THEN 'pending' ELSE last_status END,"
            " last_detail = CASE WHEN ? = 1 THEN '' ELSE last_detail END"
            " WHERE id = ? AND account_id = ? AND version = ?",
            (name, required, preferred, excluded, freshness, int(enabled), iso_now(),
             int(criteria_changed), int(criteria_changed), int(criteria_changed), scout_id, account_id, base_version),
        )
        if not changed:
            latest = get_scout(tx, account_id, scout_id)
            raise Conflict(_scout_out(latest) if latest else None)
        if criteria_changed:
            # New criteria start a new comparison; earlier inbox items stay until the user clears them.
            tx.run("DELETE FROM scout_seen WHERE scout_id = ?", (scout_id,))
            record_action(tx, account_id, "scout_saved")
        return _scout_out(get_scout(tx, account_id, scout_id))


def delete_scout(db: Database, account_id: str, scout_id: str) -> None:
    with db.tx() as tx:
        tx.lock_account(account_id)
        if not tx.run("DELETE FROM scouts WHERE id = ? AND account_id = ?", (scout_id, account_id)):
            raise NotFound("scout")


# ---------------------------------------------------------------- tracked roles


TRACK_COLUMNS = "job_hash, company_name, title, location, url, status, note, version, created_at, updated_at"


def list_tracked(db: Database, account_id: str) -> list[dict[str, Any]]:
    with db.read_tx() as tx:
        rows = tx.all(
            f"SELECT {TRACK_COLUMNS} FROM tracked_roles WHERE account_id = ? ORDER BY updated_at DESC", (account_id,)
        )
    return [_safe_listing(row) for row in rows]


def _safe_listing(row: dict) -> dict:
    return {**row, "url": _safe_http_url(row["url"])}


def put_tracked(
    db: Database, account_id: str, job_hash: str, base_version: int | None, status: Any, note: Any,
    listing: dict[str, Any] | None,
) -> dict[str, Any]:
    """Create (base_version None, listing from the live index) or update a tracked role."""
    if status not in TRACK_STATUSES:
        raise Invalid(f"status must be one of: {', '.join(TRACK_STATUSES)}")
    clean_note = _clean_text(note, MAX_NOTE, field="Note", allow_newlines=True)
    stamp = iso_now()
    with db.tx() as tx:
        if not tx.lock_account(account_id):
            raise NotFound("account")
        current = tx.one(
            f"SELECT {TRACK_COLUMNS} FROM tracked_roles WHERE account_id = ? AND job_hash = ?", (account_id, job_hash)
        )
        if base_version is None:
            if current:
                raise Conflict(current)
            if listing is None or not _safe_http_url(listing["url"]):
                raise NotFound("This role is not in the current index, so it cannot be tracked.")
            count = tx.one("SELECT COUNT(*) AS n FROM tracked_roles WHERE account_id = ?", (account_id,))
            limit = billing.entitlements(db, tx, account_id)["limits"]["tracked"]
            if int(count["n"]) >= limit:
                raise Limited(f"You can track up to {limit} roles. Remove closed roles first.")
            tx.run(
                "INSERT INTO tracked_roles (account_id, job_hash, company_name, title, location, url, status, note,"
                " created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (account_id, job_hash, listing["company_name"], listing["title"], listing.get("location") or "",
                 listing["url"], status, clean_note, stamp, stamp),
            )
            record_action(tx, account_id, "role_tracked")
        else:
            if not current or current["version"] != base_version:
                raise Conflict(current)
            changed = tx.run(
                "UPDATE tracked_roles SET status = ?, note = ?, version = version + 1, updated_at = ?"
                " WHERE account_id = ? AND job_hash = ? AND version = ?",
                (status, clean_note, stamp, account_id, job_hash, base_version),
            )
            if not changed:
                raise Conflict(tx.one(
                    f"SELECT {TRACK_COLUMNS} FROM tracked_roles WHERE account_id = ? AND job_hash = ?",
                    (account_id, job_hash),
                ))
            record_action(tx, account_id, "role_updated")
        return _safe_listing(tx.one(
            f"SELECT {TRACK_COLUMNS} FROM tracked_roles WHERE account_id = ? AND job_hash = ?", (account_id, job_hash)
        ))


def delete_tracked(db: Database, account_id: str, job_hash: str, base_version: int) -> None:
    with db.tx() as tx:
        tx.lock_account(account_id)
        current = tx.one(
            f"SELECT {TRACK_COLUMNS} FROM tracked_roles WHERE account_id = ? AND job_hash = ?", (account_id, job_hash)
        )
        if not current or current["version"] != base_version:
            raise Conflict(current)
        if not tx.run(
            "DELETE FROM tracked_roles WHERE account_id = ? AND job_hash = ? AND version = ?",
            (account_id, job_hash, base_version),
        ):
            raise Conflict(tx.one(
                f"SELECT {TRACK_COLUMNS} FROM tracked_roles WHERE account_id = ? AND job_hash = ?",
                (account_id, job_hash),
            ))


# ---------------------------------------------------------------- inbox


INBOX_COLUMNS = (
    "id, scout_id, scout_name, job_hash, company_name, title, location, url, evidence, index_first_seen_at,"
    " created_at, read_at"
)


def _inbox_out(row: dict[str, Any]) -> dict[str, Any]:
    out = _safe_listing(row)
    out["evidence"] = json.loads(row["evidence"] or "[]")
    return out


def list_inbox(db: Database, account_id: str, limit: int = 100) -> dict[str, Any]:
    with db.read_tx() as tx:
        rows = tx.all(
            f"SELECT {INBOX_COLUMNS} FROM inbox_items WHERE account_id = ? ORDER BY created_at DESC, id LIMIT ?",
            (account_id, limit),
        )
        unread = tx.one("SELECT COUNT(*) AS n FROM inbox_items WHERE account_id = ? AND read_at IS NULL", (account_id,))
        total = tx.one("SELECT COUNT(*) AS n FROM inbox_items WHERE account_id = ?", (account_id,))
    return {"items": [_inbox_out(r) for r in rows], "unread": int(unread["n"]), "total": int(total["n"])}


def mark_inbox_read(db: Database, account_id: str, ids: list[str] | None) -> int:
    stamp = iso_now()
    with db.tx() as tx:
        if not tx.lock_account(account_id):
            return 0
        if ids is None:
            changed = tx.run(
                "UPDATE inbox_items SET read_at = ? WHERE account_id = ? AND read_at IS NULL", (stamp, account_id)
            )
        else:
            ids = ids[:200]
            changed = tx.run(
                "UPDATE inbox_items SET read_at = ? WHERE account_id = ? AND read_at IS NULL"
                f" AND id IN ({','.join('?' * len(ids))})", (stamp, account_id, *ids),
            ) if ids else 0
        if changed:
            record_action(tx, account_id, "inbox_reviewed")
        return changed


def dismiss_inbox(db: Database, account_id: str, item_id: str) -> None:
    with db.tx() as tx:
        if not tx.run("DELETE FROM inbox_items WHERE account_id = ? AND id = ?", (account_id, item_id)):
            raise NotFound("inbox item")


# ---------------------------------------------------------------- feedback, export and deletion


def add_feedback(db: Database, account_id: str, kind: Any, message: Any) -> None:
    if kind not in FEEDBACK_KINDS:
        raise Invalid(f"kind must be one of: {', '.join(FEEDBACK_KINDS)}")
    text = _clean_text(message, MAX_FEEDBACK, field="Feedback", allow_newlines=True)
    if not text:
        raise Invalid("Feedback cannot be empty")
    with db.tx() as tx:
        if not tx.lock_account(account_id):
            raise NotFound("account")
        recent = tx.one(
            "SELECT COUNT(*) AS n FROM feedback WHERE account_id = ? AND created_at >= ?",
            (account_id, iso_now(-timedelta(days=1))),
        )
        if int(recent["n"]) >= FEEDBACK_PER_DAY:
            raise Limited("Thanks! You have reached today's feedback limit.")
        tx.run(
            "INSERT INTO feedback (id, account_id, kind, message, created_at) VALUES (?, ?, ?, ?, ?)",
            (uuid.uuid4().hex, account_id, kind, text, iso_now()),
        )


def export_account(db: Database, account_id: str) -> dict[str, Any]:
    with db.read_tx() as tx:
        account = tx.one("SELECT created_at, last_login_at FROM accounts WHERE id = ?", (account_id,))
        profile = _profile(tx, account_id)
        plan = billing.entitlements(db, tx, account_id)
        subscription = tx.one(
            "SELECT provider, status, current_period_end, cancel_at_period_end FROM subscriptions WHERE account_id = ?",
            (account_id,),
        )
        if subscription:
            subscription["cancel_at_period_end"] = bool(subscription["cancel_at_period_end"])
        scouts = [_scout_out(r) for r in tx.all(
            f"SELECT {SCOUT_COLUMNS} FROM scouts WHERE account_id = ? ORDER BY created_at", (account_id,))]
        tracked = tx.all(
            f"SELECT {TRACK_COLUMNS} FROM tracked_roles WHERE account_id = ? ORDER BY created_at", (account_id,)
        )
        inbox = [_inbox_out(r) for r in tx.all(
            f"SELECT {INBOX_COLUMNS} FROM inbox_items WHERE account_id = ? ORDER BY created_at", (account_id,))]
        feedback = tx.all(
            "SELECT kind, message, created_at FROM feedback WHERE account_id = ? ORDER BY created_at", (account_id,)
        )
        activity = tx.all("SELECT day FROM activity_days WHERE account_id = ? ORDER BY day", (account_id,))
        outcomes = db.outcomes.export(tx, account_id) if db.outcomes else {}
    return {
        "product": PRODUCT,
        "exported_at": iso_now(),
        "account": account,
        "subscription": subscription,
        "billing": plan,
        "profile": profile,
        "scouts": scouts,
        "tracked_roles": [_safe_listing(r) for r in tracked],
        "inbox": inbox,
        "feedback": feedback,
        "metrics_activity_days": [r["day"] for r in activity],
        **outcomes,
    }


def delete_account(db: Database, account_id: str) -> None:
    """Remove the account and all Ghostless data for it (sessions included) in one transaction."""
    with db.tx() as tx:
        tx.lock_account(account_id)
        subscription = tx.one("SELECT * FROM subscriptions WHERE account_id=?", (account_id,))
        if (subscription and not subscription["cancel_at_period_end"]
                and subscription["status"] not in {"pending", "incomplete"} and not billing._can_replace(subscription)):
            raise billing.BillingError(409, "Cancel your paid renewal before deleting your Ghostless data.")
        for table in ("sessions", "inbox_items", "tracked_roles", "activity_days", "feedback", "subscriptions", "profiles"):
            tx.run(f"DELETE FROM {table} WHERE account_id = ?", (account_id,))
        tx.run("DELETE FROM scout_seen WHERE scout_id IN (SELECT id FROM scouts WHERE account_id = ?)", (account_id,))
        tx.run("DELETE FROM scouts WHERE account_id = ?", (account_id,))
        tx.run("DELETE FROM accounts WHERE id = ? AND product = ?", (account_id, PRODUCT))
