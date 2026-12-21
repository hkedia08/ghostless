"""Private, opt-in operator reports."""

import hmac
import os

from fastapi import APIRouter, HTTPException, Request

from . import analytics, history, saas
from .company_requests import ranked_requests
from .http_policy import client_ip

router = APIRouter(prefix="/api/admin", include_in_schema=False)


def _authorize(request: Request):
    token = os.getenv("GHOSTLESS_ADMIN_TOKEN", "").strip()
    if len(token) < 32:
        raise HTTPException(404, "Not Found")
    saas.RUNTIME.throttle("admin_metrics", client_ip(request), 10)
    headers = request.headers.getlist("authorization")
    if (len(headers) != 1 or "token" in request.query_params
            or not hmac.compare_digest(headers[0].encode(), f"Bearer {token}".encode())):
        raise HTTPException(401, "Unauthorized", headers={"WWW-Authenticate": "Bearer"})
    db = history.get_history_db()
    if not db:
        raise HTTPException(503, "History database unavailable.")
    return db


@router.get("/metrics")
def metrics(request: Request):
    db = _authorize(request)
    try:
        days = int(request.query_params.get("days", "14"))
    except ValueError as exc:
        raise HTTPException(422, "Expected a number of days.") from exc
    return analytics.query_admin_metrics(db, days)


@router.get("/company-requests")
def requests_report(request: Request):
    return {"items": ranked_requests(_authorize(request), 25)}
