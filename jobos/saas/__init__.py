"""Optional Ghostless accounts (OpenID Connect sign-in, synced workspace and Scout inbox).

Disabled unless ``SAAS_ENABLED=1`` with a complete, valid configuration. Deployments can
require a specific OIDC registration at startup. See ``docs/accounts.md``.
"""

from __future__ import annotations

import asyncio
import logging

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from . import config as saas_config
from .routes import NO_STORE, RUNTIME, router
from .storage import pool_errors

logger = logging.getLogger(__name__)

_PRIVATE_PREFIXES = ("/auth/", "/api/account", "/api/me/", "/api/billing/", "/api/alerts/", "/alerts/", "/api/check-url",
                     "/api/admin/", "/api/company-requests")


def close_runtime() -> None:
    db = RUNTIME.db
    RUNTIME.config = RUNTIME.db = RUNTIME.provider = None
    if db is not None:
        db.close()


def init_runtime() -> None:
    """Initialize optional accounts, refusing guest fallback for a pinned OIDC registration."""
    close_runtime()
    RUNTIME.reset_limits()
    cfg, problems = saas_config.load()
    RUNTIME.problems = problems
    if problems:
        logger.warning("Accounts disabled: %s", "; ".join(problems))
    if cfg is not None:
        _open_accounts(cfg)
    if not RUNTIME.ready and saas_config.oidc_pinned():
        raise RuntimeError("Pinned OIDC registration requires accounts: " + "; ".join(RUNTIME.problems))


def _open_accounts(cfg: saas_config.SaasConfig) -> None:
    db = None
    try:
        from .oidc import Provider
        from .storage import Database

        provider = Provider(cfg)
        db = Database(cfg.database_url, public_origin=cfg.public_origin)
        version = db.migrate()
    except ImportError as exc:
        if db:
            db.close()
        RUNTIME.problems = ["account dependencies are not installed (pip install 'ghostless[saas]')"]
        logger.warning("Accounts disabled: %s (%s)", RUNTIME.problems[0], exc.name)
        return
    except Exception as exc:
        if db:
            db.close()
        RUNTIME.problems = ["account database is unavailable"]
        logger.error("Accounts disabled: account database is unavailable (%s)", type(exc).__name__)
        return
    RUNTIME.config, RUNTIME.db, RUNTIME.provider = cfg, db, provider
    logger.info("Accounts enabled (%s database, schema v%s)", db.kind, version)


def start_background(index_state: dict) -> asyncio.Task | None:
    if not RUNTIME.ready:
        return None
    from .inbox import inbox_loop

    return asyncio.create_task(inbox_loop(RUNTIME.db, index_state))


class _AccountBodyLimit:
    """Bound both chunked and fixed-length writes before FastAPI parses JSON."""

    def __init__(self, app: ASGIApp):
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if (scope["type"] != "http" or not scope["path"].startswith(
                ("/api/me/", "/api/alerts/", "/api/check-url", "/api/events", "/api/company-requests"))
                or scope["method"] in ("GET", "HEAD")):
            await self.app(scope, receive, send)
            return
        body = bytearray()
        while True:
            message = await receive()
            if message["type"] == "http.disconnect":
                return
            chunk = message.get("body", b"")
            if len(body) + len(chunk) > 65536:
                response = JSONResponse({"detail": "Request body exceeds 64 KiB."}, status_code=413, headers=NO_STORE)
                await response(scope, receive, send)
                return
            body.extend(chunk)
            if not message.get("more_body"):
                break
        buffered = True

        async def replay() -> Message:
            nonlocal buffered
            if buffered:
                buffered = False
                return {"type": "http.request", "body": bytes(body)}
            return await receive()

        await self.app(scope, replay, send)


def install(app: FastAPI) -> None:
    from . import alerts, outcome_insights

    app.include_router(router)
    app.include_router(alerts.router)
    app.include_router(outcome_insights.router)
    app.add_middleware(_AccountBodyLimit)

    @app.middleware("http")
    async def _private_no_store(request: Request, call_next):
        try:
            response = await call_next(request)
        except pool_errors() as exc:
            logger.warning("Database pool unavailable (%s)", type(exc).__name__)
            return JSONResponse({"detail": "Database temporarily unavailable. Try again shortly."},
                                status_code=503, headers={**NO_STORE, "Retry-After": "1"})
        if request.url.path.startswith(_PRIVATE_PREFIXES):
            for key, value in NO_STORE.items():
                response.headers[key] = value
            response.headers.setdefault("Vary", "Cookie")
        return response
