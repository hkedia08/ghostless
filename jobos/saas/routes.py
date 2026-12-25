"""HTTP routes for optional Ghostless accounts.

``/api/account`` always answers (``enabled``/``authenticated`` booleans) so the UI can decide
whether to offer sign-in. Every other route returns 404 unless accounts are fully configured.
Sessions are opaque random tokens in a host-only HttpOnly Secure SameSite=Lax cookie; only a
SHA-256 of the token is stored. State-changing requests must come from the configured origin
and carry the session's CSRF token.
"""

from __future__ import annotations

import logging
import re
import secrets
import threading
import time
from collections import Counter, deque
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlsplit

import anyio
from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import JSONResponse, RedirectResponse, Response
from pydantic import BaseModel, Field
from starlette.concurrency import run_in_threadpool

from .. import scout, seo
from ..db import get_conn, get_event_counters, increment_event, visible_jobs_sql
from ..ghost_xray import _safe_http_url
from ..http_policy import client_ip
from . import billing, data, email, inbox
from .config import PRODUCT, SaasConfig
from .storage import Database, iso_now

logger = logging.getLogger(__name__)

NO_STORE = {"Cache-Control": "no-store", "Pragma": "no-cache"}


@dataclass
class Runtime:
    config: SaasConfig | None = None
    db: Database | None = None
    provider: Any = None  # oidc.Provider; imported lazily so the base install needs no auth libraries
    problems: list[str] = field(default_factory=list)
    attempts: dict[tuple[str, str], deque] = field(default_factory=dict)
    lock: threading.Lock = field(default_factory=threading.Lock)
    pending: Counter = field(default_factory=Counter)
    flush_lock: threading.Lock = field(default_factory=threading.Lock)

    def reset_limits(self):
        with self.lock:
            self.attempts.clear()

    def record_event(self, event: str) -> None:
        if self.ready and self.db.postgres:
            with self.lock:
                self.pending[iso_now()[:10], event] += 1
        else:
            increment_event(event)

    def flush_events(self) -> None:
        if not self.ready or not self.db.postgres:
            return
        from psycopg import Error

        with self.flush_lock:
            with self.lock:
                pending, self.pending = self.pending, Counter()
            if not pending:
                return
            try:
                with self.db.tx() as tx:
                    for (day, name), count in sorted(pending.items()):
                        tx.run("INSERT INTO public_daily_events(day,event_name,count) VALUES (?,?,?)"
                               " ON CONFLICT(day,event_name) DO UPDATE SET count=public_daily_events.count+excluded.count",
                               (day, name, count))
            except Error as exc:
                with self.lock:
                    self.pending.update(pending)
                logger.warning("Public counter flush delayed (%s)", type(exc).__name__)

    def event_totals(self) -> dict[str, int]:
        totals = get_event_counters()
        if self.ready and self.db.postgres:
            from psycopg import Error

            with self.flush_lock:
                try:
                    with self.db.read_tx() as tx:
                        for row in tx.all("SELECT event_name,SUM(count) AS n FROM public_daily_events GROUP BY event_name"):
                            name = row["event_name"]
                            totals[name] = totals.get(name, 0) + int(row["n"])
                except Error as exc:
                    logger.warning("Only local counters available (%s)", type(exc).__name__)
                with self.lock:
                    for (_, name), count in self.pending.items():
                        totals[name] = totals.get(name, 0) + count
        # Publication bookkeeping shares the daily table, but is not a guest event.
        totals.pop("inventory_publications", None)
        return totals

    def throttle(self, action: str, key: str, limit: int):
        stamp = time.monotonic()
        with self.lock:
            if len(self.attempts) >= 10000:
                self.attempts = {k: v for k, v in self.attempts.items() if v and v[-1] > stamp - 60}
                if len(self.attempts) >= 10000 and (action, key) not in self.attempts:
                    raise HTTPException(429, "Try again in a minute.", headers={"Retry-After": "60"})
            history = self.attempts.setdefault((action, key), deque())
            while history and history[0] <= stamp - 60:
                history.popleft()
            if len(history) >= limit:
                raise HTTPException(429, "Try again in a minute.", headers={"Retry-After": "60"})
            history.append(stamp)

    @property
    def ready(self) -> bool:
        return self.config is not None and self.db is not None and self.provider is not None


RUNTIME = Runtime()
router = APIRouter()


def _json(payload: Any, status: int = 200) -> JSONResponse:
    return JSONResponse(payload, status_code=status, headers=NO_STORE)


def _require_ready() -> tuple[SaasConfig, Database, Any]:
    if not RUNTIME.ready:
        raise HTTPException(404, "Not Found")
    return RUNTIME.config, RUNTIME.db, RUNTIME.provider  # type: ignore[return-value]


def _session_token(request: Request, config: SaasConfig) -> str | None:
    token = request.cookies.get(config.session_cookie)
    return token if token and len(token) <= 128 else None


def _on_current_host(request: Request, account_origin: str, *, allow_public: bool = False) -> bool:
    """Only show actions on a host that can complete them. The edge must replace forwarded hosts."""
    hosts = request.headers.getlist("x-forwarded-host") or request.headers.getlist("host")
    if len(hosts) != 1:
        return False
    host = hosts[0].lower()
    return host == urlsplit(account_origin).netloc.lower() or (
        allow_public and host == urlsplit(seo._public_base_url()).netloc.lower()
    )


def _current(request: Request) -> dict[str, Any] | None:
    if not RUNTIME.ready:
        return None
    token = _session_token(request, RUNTIME.config)
    if not token or not _on_current_host(request, RUNTIME.config.public_origin):
        return None
    return data.load_session(RUNTIME.db, token)


def _clear_session_cookie(response: Response, config: SaasConfig) -> None:
    response.delete_cookie(config.session_cookie, path="/", secure=True, httponly=True, samesite="lax")


def _require_account(request: Request) -> tuple[Database, dict[str, Any]]:
    _, db, _ = _require_ready()
    session = _current(request)
    if not session:
        raise HTTPException(401, "Sign in to continue.")
    return db, session


def _same_origin(request: Request, config: SaasConfig) -> bool:
    return request.headers.get("origin") == config.public_origin


def _require_write(request: Request) -> tuple[Database, dict[str, Any]]:
    db, session = _require_account(request)
    if not _same_origin(request, RUNTIME.config) or not data.csrf_matches(session, request.headers.get("x-csrf-token")):
        raise HTTPException(403, "This request could not be verified. Reload the page and try again.")
    return db, session


def _translate(exc: Exception) -> JSONResponse:
    if isinstance(exc, data.Conflict):
        if exc.current and "url" in exc.current:
            exc.current["url"] = _safe_http_url(exc.current["url"])
        return _json({"detail": "This changed on another device.", "conflict": True, "current": exc.current}, 409)
    if isinstance(exc, data.Invalid):
        return _json({"detail": str(exc)}, 422)
    if isinstance(exc, data.NotFound):
        return _json({"detail": str(exc) if " " in str(exc) else "Not found."}, 404)
    if isinstance(exc, data.Limited):
        return _json({"detail": str(exc)}, 429)
    raise exc


def _call(fn, *args, **kwargs) -> Any:
    try:
        return fn(*args, **kwargs)
    except (data.Conflict, data.Invalid, data.NotFound, data.Limited) as exc:
        return _translate(exc)


# ---------------------------------------------------------------- sign-in


def _next_path(value: str | None) -> str:
    if value and value.startswith("/?") and len(value) <= 2048:
        pairs = parse_qsl(value[2:], keep_blank_values=True)
        params = dict(pairs)
        if (len(params) == len(pairs) and params and params.keys() <= {"company", "q", "loc", "workspace"}
                and params.get("loc", "") in {"", "india", "us", "europe", "remote"}
                and params.get("workspace", "") in {"", "scouts", "inbox", "profile"}
                and all(len(v) <= 160 and v.isprintable() for v in params.values())):
            return "/?" + urlencode(params)
        return "/"
    if value and (value in {"/", "/pricing", "/ghost-index", "/companies", "/jobs", "/report", "/check", "/internships"}
                  or re.fullmatch(r"/companies/[A-Za-z0-9][A-Za-z0-9_-]{0,79}|/jobs/(india|us|europe|remote)", value)):
        return value
    return "/"


@router.get("/auth/login")
async def auth_login(request: Request):
    config, db, provider = _require_ready()
    from .oidc import OidcError

    next_path = _next_path(request.query_params.get("next"))
    ip = client_ip(request)
    if not _on_current_host(request, config.public_origin):
        return RedirectResponse(config.public_origin + "/auth/login?" + urlencode({"next": next_path}),
                                status_code=302, headers=NO_STORE)
    RUNTIME.throttle("login", ip, 15)
    state, nonce = secrets.token_urlsafe(32), secrets.token_urlsafe(32)
    code_verifier = secrets.token_urlsafe(64)
    try:
        url = await provider.authorization_url(state=state, nonce=nonce, code_verifier=code_verifier)
        await run_in_threadpool(data.save_login_state, db, state, nonce, code_verifier, next_path)
    except data.Limited:
        return RedirectResponse("/?signin=busy", status_code=303, headers=NO_STORE)
    except OidcError as exc:
        logger.warning("Sign-in could not start: %s", exc)
        return RedirectResponse("/?signin=unavailable", status_code=303, headers=NO_STORE)
    response = RedirectResponse(url, status_code=302, headers=NO_STORE)
    # Binds the one-use state to this browser so a callback cannot be replayed into another one.
    response.set_cookie(
        config.login_cookie, state, max_age=int(data.LOGIN_STATE_TTL.total_seconds()), path="/",
        secure=True, httponly=True, samesite="lax",
    )
    return response


@router.get("/auth/callback")
async def auth_callback(request: Request):
    config, db, provider = _require_ready()
    from .oidc import OidcError

    params = request.query_params
    cookie_state = request.cookies.get(config.login_cookie) or ""
    state = params.get("state") or ""

    def finish(outcome: str, path: str = "/") -> RedirectResponse:
        if path == "/" or path.startswith("/?"):
            path += ("&" if "?" in path else "?") + f"signin={outcome}"
        response = RedirectResponse(path, status_code=303, headers=NO_STORE)
        response.delete_cookie(config.login_cookie, path="/", secure=True, httponly=True, samesite="lax")
        return response

    if not state or len(state) > 128 or not cookie_state or not secrets.compare_digest(state.encode(), cookie_state.encode()):
        logger.warning("Sign-in callback rejected: state missing or not bound to this browser")
        return finish("failed")
    stored = await run_in_threadpool(data.consume_login_state, db, state)
    if not stored:
        logger.warning("Sign-in callback rejected: state unknown, reused or expired")
        return finish("expired")
    if params.get("error"):
        return finish("cancelled" if params.get("error") == "access_denied" else "failed")
    code = params.get("code") or ""
    if not code or len(code) > 4096:
        logger.warning("Sign-in callback rejected: missing or oversized code")
        return finish("failed")
    try:
        claims = await provider.exchange_code(code=code, code_verifier=stored["code_verifier"], nonce=stored["nonce"])
    except OidcError as exc:
        logger.warning("Sign-in callback rejected: %s", exc)
        return finish("failed")
    result = await run_in_threadpool(
        data.sign_in, db, claims["iss"], claims["sub"], _session_token(request, config),
    )
    if claims.get("email_verified") is True and isinstance(claims.get("email"), str):
        await run_in_threadpool(email.confirm_primary, db, result["account_id"], claims["email"], new_account=result["created"])
    response = finish("welcome" if result["created"] else "ok", _next_path(stored.get("next_path")))
    response.set_cookie(
        config.session_cookie, result["token"], max_age=int(data.SESSION_TTL.total_seconds()), path="/",
        secure=True, httponly=True, samesite="lax",
    )
    return response


@router.post("/auth/logout")
def auth_logout(request: Request):
    config, db, _ = _require_ready()
    token = _session_token(request, config)
    if token and not _on_current_host(request, config.public_origin):
        return _json({"account_origin_changed": True,
                      "detail": "Workspace moved. Select Sign in to continue on the current site."}, 403)
    session = data.load_session(db, token) if token else None
    if session:
        if not _same_origin(request, config) or not data.csrf_matches(session, request.headers.get("x-csrf-token")):
            raise HTTPException(403, "This request could not be verified. Reload the page and try again.")
        data.revoke_session(db, token)
    response = _json({"ok": True, "authenticated": False})
    _clear_session_cookie(response, config)
    return response


@router.get("/api/account")
def api_account(request: Request):
    config = RUNTIME.db.billing if RUNTIME.ready else billing.Config()
    payload: dict[str, Any] = {"enabled": RUNTIME.ready, "authenticated": False, "product": PRODUCT,
                               "billing": billing.summary(config)}
    session = _current(request)
    if session:
        try:
            summary = data.account_summary(RUNTIME.db, session["account_id"])
        except data.NotFound:
            return _json({"detail": "Account no longer available."}, 401)
        payload.update(
            authenticated=True, csrf_token=session["csrf_token"], account_created_at=session["account_created_at"],
            **summary,
        )
    clear_cookie = RUNTIME.ready and not session and _session_token(request, RUNTIME.config) is not None
    if clear_cookie and not _on_current_host(request, RUNTIME.config.public_origin):
        payload["account_origin_changed"] = True
    response = _json(payload)
    if clear_cookie:
        _clear_session_cookie(response, RUNTIME.config)
    return response


# ---------------------------------------------------------------- subscriptions and delivery


@router.post("/api/me/billing/checkout")
@router.post("/api/me/billing/portal")
@router.post("/api/me/billing/cancel")
def api_billing(request: Request):
    db, session = _require_write(request)
    if not db.billing.provider:
        raise HTTPException(404, "Billing is not available.")
    action = request.url.path.rsplit("/", 1)[-1]
    args = db, session["account_id"], RUNTIME.config.public_origin
    try:
        if action == "checkout":
            return _json(billing.checkout(*args))
        return _json(billing.manage(*args, cancel=action == "cancel"))
    except billing.BillingError as exc:
        return _json({"detail": str(exc)}, exc.status)


@router.post("/api/billing/webhook/{provider}")
async def api_webhook(provider: str, request: Request):
    _, db, _ = _require_ready()
    if provider != db.billing.provider:
        raise HTTPException(404, "Not Found")
    raw = bytearray()
    async for chunk in request.stream():
        if len(raw) + len(chunk) > 1024 * 1024:
            raise HTTPException(413, "Event too large.")
        raw.extend(chunk)
    try:
        return _json(await run_in_threadpool(billing.webhook, db, request.headers, bytes(raw)))
    except billing.BillingError as exc:
        return _json({"detail": str(exc)}, exc.status)


@router.post("/api/me/email/request-verification")
def request_verification(request: Request):
    db, session = _require_write(request)
    status, detail = email.request_verification(db, session["account_id"])
    return _json({"detail": detail}, status)


class Verification(BaseModel):
    token: str = Field(max_length=128)


@router.post("/api/me/email/verify")
def verify_email(request: Request, body: Verification):
    db, session = _require_write(request)
    if not email.verify(db, session["account_id"], body.token):
        return _json({"detail": "This verification link is invalid or expired. Request a new one."}, 400)
    return _json({"ok": True})


@router.post("/api/me/email/test")
def api_email_test(request: Request):
    db, session = _require_write(request)
    if not db.email:
        raise HTTPException(404, "Email is not available.")
    status, message = email.send_test(db, session["account_id"])
    return _json({"detail": message}, status)


# ---------------------------------------------------------------- profile


class ProfileUpdate(BaseModel):
    base_version: int
    display_name: str | None = Field(None, max_length=200)
    onboarded: bool | None = None
    metrics_opt_in: bool | None = None
    inbox_enabled: bool | None = None
    notification_email: str | None = Field(None, max_length=254)
    email_alerts_enabled: bool | None = None


@router.put("/api/me/profile")
def api_profile(body: ProfileUpdate, request: Request):
    db, session = _require_write(request)
    changes = body.model_dump(exclude_unset=True, exclude={"base_version"})
    result = _call(data.update_profile, db, session["account_id"], body.base_version, changes)
    return result if isinstance(result, JSONResponse) else _json({"profile": result})


# ---------------------------------------------------------------- scouts and inbox


class ScoutBody(BaseModel):
    name: str | None = Field(None, max_length=200)
    required: str = Field(..., max_length=400)
    preferred: str = Field("", max_length=400)
    excluded: str = Field("", max_length=400)
    freshness: str = "no_ghost"


class ScoutUpdate(BaseModel):
    base_version: int
    name: str | None = Field(None, max_length=200)
    required: str | None = Field(None, max_length=400)
    preferred: str | None = Field(None, max_length=400)
    excluded: str | None = Field(None, max_length=400)
    freshness: str | None = None
    enabled: bool | None = None


def _inbox_enabled(db: Database, account_id: str) -> bool:
    with db.read_tx() as tx:
        return bool(tx.one("SELECT 1 FROM profiles WHERE account_id=? AND inbox_enabled=1", (account_id,)))


def _check_now(db: Database, account_id: str, scout_id: str, *, manual: bool = False) -> dict[str, Any] | None:
    return inbox.check_scout(db, account_id, scout_id, inbox.read_index_snapshot(), manual=manual)


@router.get("/api/me/scouts")
def api_scouts(request: Request):
    db, session = _require_account(request)
    with db.read_tx() as tx:
        limit = billing.entitlements(db, tx, session["account_id"])["limits"]["scouts"]
    return _json({"items": data.list_scouts(db, session["account_id"]), "limit": limit})


@router.post("/api/me/scouts")
def api_create_scout(body: ScoutBody, request: Request):
    db, session = _require_write(request)
    created = _call(data.create_scout, db, session["account_id"], body.model_dump())
    if isinstance(created, JSONResponse):
        return created
    try:
        if _inbox_enabled(db, session["account_id"]):
            created = _check_now(db, session["account_id"], created["id"]) or created
    except Exception as exc:  # The scout is saved; the background check will set its baseline.
        logger.warning("Initial scout check failed (%s)", type(exc).__name__)
    return _json({"scout": created}, 201)


@router.put("/api/me/scouts/{scout_id}")
def api_update_scout(scout_id: str, body: ScoutUpdate, request: Request):
    db, session = _require_write(request)
    changes = body.model_dump(exclude_unset=True, exclude={"base_version"})
    updated = _call(data.update_scout, db, session["account_id"], scout_id, body.base_version, changes)
    if isinstance(updated, JSONResponse):
        return updated
    if not updated["baseline_done"] and updated["enabled"] and _inbox_enabled(db, session["account_id"]):
        try:
            updated = _check_now(db, session["account_id"], scout_id) or updated
        except Exception as exc:
            logger.warning("Scout re-baseline failed (%s)", type(exc).__name__)
    return _json({"scout": updated})


@router.delete("/api/me/scouts/{scout_id}")
def api_delete_scout(scout_id: str, request: Request):
    db, session = _require_write(request)
    result = _call(data.delete_scout, db, session["account_id"], scout_id)
    return result if isinstance(result, JSONResponse) else _json({"ok": True})


@router.post("/api/me/scouts/{scout_id}/check")
def api_check_scout(scout_id: str, request: Request):
    db, session = _require_write(request)
    with db.read_tx() as tx:
        row = data.get_scout(tx, session["account_id"], scout_id)
        profile = tx.one("SELECT inbox_enabled FROM profiles WHERE account_id = ?", (session["account_id"],))
        eligible = inbox.can_check(db, tx, session["account_id"], scout_id)
    if not row:
        return _json({"detail": "Not found."}, 404)
    if not row["enabled"]:
        return _json({"detail": "This scout is paused. Resume it to check for new matches.",
                      "scout": data._scout_out(row)}, 409)
    if not (profile and profile["inbox_enabled"]):
        return _json({"detail": "Inbox checks are paused for your account. Turn on background checks in your"
                                " inbox or Profile & data to check scouts.",
                      "scout": data._scout_out(row)}, 409)
    if not eligible:
        return _json({"detail": "This Scout exceeds your plan limit. Pause an earlier Scout to check it."}, 409)
    if not inbox.manual_check_allowed(row):
        return _json({"detail": "Checked moments ago. Try again in a few seconds.", "scout": data._scout_out(row)}, 429)
    try:
        updated = _check_now(db, session["account_id"], scout_id, manual=True)
        if updated is None:
            return _json({"detail": "Not found."}, 404)
    except data.Limited as exc:
        return _translate(exc)
    except Exception as exc:
        logger.warning("Manual scout check failed (%s)", type(exc).__name__)
        return _json({"detail": "The live index could not be read. Nothing was changed; try again shortly."}, 503)
    with db.tx() as tx:
        data.record_action(tx, session["account_id"], "scout_checked")
    return _json({"scout": updated})


@router.get("/api/me/scouts/{scout_id}/matches")
def api_scout_matches(scout_id: str, request: Request, limit: int = 20):
    """Current verified matches for a saved scout, so users can see what the baseline contains."""
    db, session = _require_account(request)
    with db.read_tx() as tx:
        row = data.get_scout(tx, session["account_id"], scout_id)
    if not row:
        return _json({"detail": "Not found."}, 404)
    try:
        result = scout.match_snapshot(
            inbox.read_index_snapshot(), *(data.stored_terms(row[k]) for k in ("required_terms", "preferred_terms", "excluded_terms")),
            row["freshness"],
        )
    except Exception as exc:
        logger.warning("Scout matches unavailable (%s)", type(exc).__name__)
        return _json({"detail": "The live index is unavailable. Please retry shortly."}, 503)
    limit = max(1, min(limit, 50))
    items = [
        {"job_hash": m["job"]["job_hash"], "company_name": m["job"]["company_name"], "title": m["job"]["title"],
         "location": m["job"]["location"] or "", "url": _safe_http_url(m["job"]["url"]), "evidence": m["evidence"][:6],
         "freshness_tier": m["job"]["freshness_tier"], "days_open": m["job"]["days_open"]}
        for m in result["matches"][:limit]
    ]
    return _json({
        "items": items, "total": len(result["matches"]), "reviewed": result["reviewed"],
        "total_indexed": result["total_indexed"], "excluded_unverified_sources": result["excluded_unverified_sources"],
    })


class InboxRead(BaseModel):
    ids: list[str] | None = Field(None, max_length=200)
    all: bool = False


@router.get("/api/me/inbox")
def api_inbox(request: Request):
    db, session = _require_account(request)
    return _json(data.list_inbox(db, session["account_id"]))


@router.post("/api/me/inbox/read")
def api_inbox_read(body: InboxRead, request: Request):
    db, session = _require_write(request)
    if not body.all and not body.ids:
        return _json({"detail": "Choose items to mark as read."}, 422)
    changed = data.mark_inbox_read(db, session["account_id"], None if body.all else body.ids)
    return _json({"ok": True, "changed": changed})


@router.delete("/api/me/inbox/{item_id}")
def api_inbox_dismiss(item_id: str, request: Request):
    db, session = _require_write(request)
    result = _call(data.dismiss_inbox, db, session["account_id"], item_id)
    return result if isinstance(result, JSONResponse) else _json({"ok": True})


# ---------------------------------------------------------------- tracked roles


class TrackBody(BaseModel):
    base_version: int | None = None
    status: str = "SAVED"
    note: str = Field("", max_length=4000)


def _listing(job_hash: str) -> dict[str, Any] | None:
    conn = get_conn()
    try:
        row = conn.execute(
            f"SELECT job_hash, company_name, title, location, url FROM jobs WHERE job_hash = ? AND {visible_jobs_sql()}",
            (job_hash,),
        ).fetchone()
    finally:
        conn.close()
    return {**dict(row), "url": _safe_http_url(row["url"])} if row else None


@router.get("/api/me/tracked")
def api_tracked(request: Request):
    db, session = _require_account(request)
    return _json({"items": data.list_tracked(db, session["account_id"]), "statuses": data.TRACK_STATUSES})


@router.put("/api/me/tracked/{job_hash}")
def api_track(job_hash: str, body: TrackBody, request: Request):
    db, session = _require_write(request)
    if len(job_hash) > 128:
        return _json({"detail": "Not found."}, 404)
    listing = _listing(job_hash) if body.base_version is None else None
    result = _call(data.put_tracked, db, session["account_id"], job_hash, body.base_version, body.status, body.note, listing)
    return result if isinstance(result, JSONResponse) else _json({"role": result})


@router.delete("/api/me/tracked/{job_hash}")
def api_untrack(job_hash: str, request: Request, base_version: int):
    db, session = _require_write(request)
    result = _call(data.delete_tracked, db, session["account_id"], job_hash, base_version)
    return result if isinstance(result, JSONResponse) else _json({"ok": True})


# ---------------------------------------------------------------- feedback, export and deletion


class FeedbackBody(BaseModel):
    kind: str
    message: str = Field(..., max_length=4000)


class DeleteBody(BaseModel):
    confirm: str


DELETE_PHRASE = "delete my ghostless data"


@router.post("/api/me/feedback")
def api_feedback(body: FeedbackBody, request: Request):
    db, session = _require_write(request)
    result = _call(data.add_feedback, db, session["account_id"], body.kind, body.message)
    return result if isinstance(result, JSONResponse) else _json({"ok": True}, 201)


def _export_lane(request: Request) -> tuple[Database, str, str]:
    db, session = _require_account(request)
    RUNTIME.throttle("export", session["account_id"], 2)
    with db.read_tx() as tx:
        plan = billing.entitlements(db, tx, session["account_id"])["plan"]
    return db, session["account_id"], plan


def _export_response(db: Database, account_id: str) -> JSONResponse:
    try:
        response = _json(data.export_account(db, account_id))
    except data.NotFound:
        return _json({"detail": "Account no longer available."}, 404)
    response.headers["Content-Disposition"] = 'attachment; filename="ghostless-account-export.json"'
    return response


@router.get("/api/me/export")
async def api_export(request: Request):
    db, account_id, plan = await run_in_threadpool(_export_lane, request)
    # Separate capacity so a backlog of free exports cannot queue ahead of Pro requests.
    lanes = request.app.state.export_lanes
    return await anyio.to_thread.run_sync(_export_response, db, account_id, limiter=lanes[plan])


@router.post("/api/me/delete")
def api_delete(body: DeleteBody, request: Request):
    db, session = _require_write(request)
    if body.confirm.strip().lower() != DELETE_PHRASE:
        return _json({"detail": f'Type "{DELETE_PHRASE}" to confirm.'}, 422)
    try:
        data.delete_account(db, session["account_id"])
    except billing.BillingError as exc:
        return _json({"detail": str(exc)}, exc.status)
    response = _json({"ok": True, "deleted": True, "authenticated": False})
    _clear_session_cookie(response, RUNTIME.config)
    return response
