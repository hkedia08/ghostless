"""Private Workspace pilot: one expressly shared first interview invitation per account/month."""

from __future__ import annotations

import json
import os
import re
from collections import Counter
from dataclasses import dataclass
from datetime import datetime, timedelta
from urllib.parse import urlsplit

from fastapi import APIRouter, HTTPException, Request
from starlette.concurrency import run_in_threadpool

from .. import live_index, seo
from .config import LOCAL_DEV_ORIGIN_HOSTS, PRODUCT, is_loopback_host
from .routes import RUNTIME, _json, _require_account, _require_write
from .storage import Tx, iso, now

router = APIRouter(prefix="/api/me/outcome-insights", include_in_schema=False)
NOTICE = "first-interview-invitation-v1"
WAITS = {"week": "0 to 7 days", "month": "8 to 30 days", "later": "31 days or more"}
MIN_ACCOUNTS = 10
MIN_AGE = timedelta(days=7)


def _months(at: datetime) -> tuple[str, str]:
    start = at.date().replace(day=1)
    return start.isoformat()[:7], (start - timedelta(days=1)).isoformat()[:7]


def _expire(tx: Tx, previous: str) -> None:
    # Deleting a slot also removes its report. Only the last closed month can be displayed.
    tx.run("DELETE FROM outcome_slots_v1 WHERE month < ?", (previous,))


@dataclass(frozen=True)
class OutcomeInsights:
    companies: dict[str, str] | None  # None means withdrawal/export only.

    @classmethod
    def prepare(cls, tx: Tx, origin: str, *, postgres: bool) -> OutcomeInsights | None:
        """Versioned pilot tables under the startup migration lock, not a shared history upgrade."""
        host = urlsplit(origin).hostname
        if os.getenv("SAAS_OUTCOME_INSIGHTS") != "1" or not (is_loopback_host(host) or host in LOCAL_DEV_ORIGIN_HOSTS):
            installed = tx.one(
                "SELECT 1 WHERE to_regclass('outcome_reports_v1') IS NOT NULL" if postgres else
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='outcome_reports_v1'"
            )
            return cls(None) if installed else None

        tx.run("""CREATE TABLE IF NOT EXISTS outcome_slots_v1 (
            account_id TEXT NOT NULL REFERENCES accounts(id) ON DELETE CASCADE,
            month TEXT NOT NULL, PRIMARY KEY (account_id, month))""")
        tx.run("CREATE INDEX IF NOT EXISTS outcome_slots_month_v1 ON outcome_slots_v1(month)")
        tx.run("""CREATE TABLE IF NOT EXISTS outcome_reports_v1 (
            account_id TEXT NOT NULL, month TEXT NOT NULL, company_slug TEXT NOT NULL,
            wait_band TEXT NOT NULL CHECK (wait_band IN ('week','month','later')),
            consent TEXT NOT NULL CHECK (consent='first-interview-invitation-v1'),
            PRIMARY KEY (account_id, month),
            FOREIGN KEY (account_id, month) REFERENCES outcome_slots_v1(account_id, month) ON DELETE CASCADE)""")
        tx.run("CREATE INDEX IF NOT EXISTS outcome_cells_v1 ON outcome_reports_v1(month, company_slug, wait_band)")
        _expire(tx, _months(now())[1])

        # Only labels from the packaged catalog. Never infer an outcome from an ATS or a tracker.
        names = (b["name"].strip() for b in live_index.load_public_catalog())
        labels = [(seo.canonical_slug(name), name) for name in sorted(names, key=str.casefold)]
        slugs = Counter(slug for slug, _ in labels)
        return cls({slug: name for slug, name in labels if slug and slugs[slug] == 1})

    def available(self, tx: Tx, account_id: str) -> bool:
        return self.companies is not None or bool(tx.one(
            "SELECT 1 FROM outcome_reports_v1 WHERE account_id=? LIMIT 1", (account_id,)
        ))

    def export(self, tx: Tx, account_id: str) -> dict:
        return {
            "outcome_reports": tx.all(
                "SELECT month, company_slug, wait_band, consent FROM outcome_reports_v1 WHERE account_id=? ORDER BY month",
                (account_id,),
            ),
            "outcome_quota_months": [r["month"] for r in tx.all(
                "SELECT month FROM outcome_slots_v1 WHERE account_id=? ORDER BY month", (account_id,)
            )],
        }

    def read(self, tx: Tx, session: dict) -> dict:
        account = session["account_id"]
        months = [r["month"] for r in tx.all(
            "SELECT month FROM outcome_reports_v1 WHERE account_id=? ORDER BY month DESC", (account,)
        )]
        if self.companies is None:
            if not months:
                raise HTTPException(404, "Not Found")
            return {"shared_months": months, "collecting": False}

        at = now()
        current, previous = _months(at)
        # Disjoint, closed cells only. Never return totals, complements, rates or caller-selected cuts.
        rows = tx.all(
            "SELECT r.company_slug, r.wait_band, COUNT(DISTINCT r.account_id) AS n"
            " FROM outcome_reports_v1 r JOIN accounts a ON a.id=r.account_id"
            " JOIN accounts viewer ON viewer.id=? AND viewer.issuer=a.issuer AND viewer.product=a.product"
            " WHERE a.product=? AND r.month=? AND r.consent=?"
            " GROUP BY r.company_slug, r.wait_band HAVING COUNT(DISTINCT r.account_id)>=?"
            " ORDER BY r.company_slug, r.wait_band",
            (account, PRODUCT, previous, NOTICE, MIN_ACCOUNTS),
        )
        items = [
            {"company": self.companies[r["company_slug"]], "wait": WAITS[r["wait_band"]],
             "accounts": "10 to 19" if r["n"] < 20 else "20 to 49" if r["n"] < 50 else "50+"}
            for r in rows if r["company_slug"] in self.companies
        ]
        result = {
            "collecting": True, "shared_months": months, "window_utc": previous, "items": items,
            "signal": "Interview invitations as the first substantive reply to an application",
            "limitations": "Voluntary, unverified reports. Each wait band needs at least 10 distinct accounts, "
                           "not necessarily 10 different people. These are not response rates or evidence of current "
                           "hiring. Missing results say nothing about an employer.",
        }
        if session["account_created_at"] > iso(at - MIN_AGE):
            result["unavailable"] = "Sharing requires a Workspace at least seven days old."
        elif tx.one("SELECT 1 FROM outcome_slots_v1 WHERE account_id=? AND month=?", (account, current)):
            result["unavailable"] = "One report per UTC month. Withdrawing does not reset the limit."
        elif not self.companies:
            result["unavailable"] = "No eligible employers are available."
        else:
            result["form"] = {"month": current, "companies": self.companies, "waits": WAITS, "notice": NOTICE}
        return result

    def share(self, tx: Tx, session: dict, fields: dict) -> None:
        if self.companies is None:
            raise HTTPException(404, "Not Found")
        account = session["account_id"]
        at = now()
        current, previous = _months(at)
        if (fields.keys() != {"action", "month", "company", "wait", "notice", "consent"}
                or fields["action"] != "share" or fields["consent"] is not True or fields["notice"] != NOTICE
                or fields["month"] != current or not isinstance(fields["company"], str)
                or fields["company"] not in self.companies
                or not isinstance(fields["wait"], str) or fields["wait"] not in WAITS):
            raise HTTPException(422, "Choose a listed employer and wait, and consent for this UTC month only.")
        if session["account_created_at"] > iso(at - MIN_AGE):
            raise HTTPException(403, "Sharing requires a Workspace at least seven days old.")
        if not tx.run("INSERT INTO outcome_slots_v1(account_id, month) VALUES (?, ?) ON CONFLICT DO NOTHING",
                      (account, current)):
            raise HTTPException(429, "One report per UTC month, even after withdrawal.")
        tx.run("INSERT INTO outcome_reports_v1(account_id, month, company_slug, wait_band, consent)"
               " VALUES (?,?,?,?,?)", (account, current, fields["company"], fields["wait"], NOTICE))
        _expire(tx, previous)


def _unique(pairs: list) -> dict:
    fields = dict(pairs)
    if len(fields) != len(pairs):
        raise ValueError("Duplicate field")
    return fields


@router.get("")
def insights(request: Request):
    db, session = _require_account(request)
    if not db.outcomes:
        raise HTTPException(404, "Not Found")
    RUNTIME.throttle("outcome-read", session["account_id"], 30)
    if request.query_params:
        raise HTTPException(422, "Filters are not supported.")
    with db.read_tx() as tx:
        return _json(db.outcomes.read(tx, session))


def _change(request: Request, raw: bytes):
    db, session = _require_write(request)
    if not db.outcomes:
        raise HTTPException(404, "Not Found")
    if request.query_params or request.headers.get("content-type", "").split(";")[0].strip().lower() != "application/json":
        raise HTTPException(422, "Use a JSON body without query parameters.")
    if len(raw) > 512:
        raise HTTPException(413, "Report exceeds 512 bytes.")
    # Do not echo rejected fields (including free text) in framework validation errors.
    try:
        fields = json.loads(raw, object_pairs_hook=_unique)
    except ValueError:
        raise HTTPException(422, "Invalid report.") from None
    if not isinstance(fields, dict):
        raise HTTPException(422, "Invalid report.")
    account = session["account_id"]
    withdraw = fields.get("action") == "withdraw"
    RUNTIME.throttle("outcome-withdraw" if withdraw else "outcome-share", account, 30 if withdraw else 5)
    with db.tx() as tx:
        if not tx.lock_account(account):
            raise HTTPException(401, "Sign in to continue.")
        if withdraw:
            if (fields.keys() != {"action", "month"} or not isinstance(fields["month"], str)
                    or not re.fullmatch(r"[0-9]{4}-(0[1-9]|1[0-2])", fields["month"])):
                raise HTTPException(422, "Choose a report month.")
            if not tx.run("DELETE FROM outcome_reports_v1 WHERE account_id=? AND month=?", (account, fields["month"])):
                raise HTTPException(404, "Report not found.")
        else:
            db.outcomes.share(tx, session, fields)
    return _json({"ok": True}, 200 if withdraw else 201)


@router.post("")
async def change(request: Request):
    return await run_in_threadpool(_change, request, await request.body())
