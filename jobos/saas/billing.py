"""Ghostless subscription checkout, signed provider events and server-side entitlements."""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import os
import re
import secrets
import time
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import urlsplit

import httpx

from .storage import Database, Tx, iso, iso_now

logger = logging.getLogger(__name__)
DEFAULT_LIMITS = {"scouts": 10, "tracked": 500}
FREE_LIMITS = {"scouts": 3, "tracked": 50}
PRO_LIMITS = {"scouts": 25, "tracked": 500}
PROVIDERS = {
    "stripe": ("STRIPE_SECRET_KEY", "STRIPE_WEBHOOK_SECRET", "STRIPE_PRICE_ID"),
    "razorpay": ("RAZORPAY_KEY_SECRET", "RAZORPAY_WEBHOOK_SECRET", "RAZORPAY_PLAN_ID", "RAZORPAY_KEY_ID"),
    "paddle": ("PADDLE_API_KEY", "PADDLE_WEBHOOK_SECRET", "PADDLE_PRICE_ID"),
}
TERMINAL = {"canceled", "completed", "expired", "incomplete_expired"}
ACTIVE = {"active", "trialing"}
CHECKOUT_TTL = timedelta(minutes=31)


@dataclass(frozen=True, repr=False)
class Config:
    requested: bool = False
    provider: str = ""
    key: str = ""
    webhook_secret: str = ""
    price: str = ""
    key_id: str = ""
    sandbox: bool = False


def load() -> Config:
    if os.getenv("BILLING_ENABLED", "").strip() != "1":
        return Config()
    provider = os.getenv("BILLING_PROVIDER", "").strip()
    names = PROVIDERS.get(provider, ())
    values = [os.getenv(name, "").strip() for name in names]
    bad = [name for name, value in zip(names, values, strict=True)
           if not value.isascii() or not value.isprintable() or not value or " " in value]
    if not names:
        bad.append("BILLING_PROVIDER")
    else:
        prefix = {"stripe": "price_", "razorpay": "plan_", "paddle": "pri_"}[provider]
        if not re.fullmatch(prefix + r"[a-zA-Z0-9_-]+", values[2]):
            bad.append(names[2])
        if provider == "stripe":
            if not re.fullmatch(r"[sr]k_(live|test)_[\w-]+", values[0]):
                bad.append(names[0])
            if not re.fullmatch(r"whsec_[\w-]+", values[1]):
                bad.append(names[1])
        if provider == "razorpay" and not re.fullmatch(r"rzp_(test|live)_[\w-]+", values[3]):
            bad.append(names[3])
    env = os.getenv("PADDLE_ENV", "live").strip()
    if provider == "paddle":
        if env not in ("sandbox", "live"):
            bad.append("PADDLE_ENV")
        mode = "sdbx" if env == "sandbox" else "live"
        if not re.fullmatch(rf"pdl_{mode}_apikey_[a-zA-Z0-9_-]+|[a-z0-9]{{50}}", values[0]):
            bad.append("PADDLE_API_KEY")
    if bad:
        logger.warning("Billing disabled: %s", ", ".join(sorted(set(bad))))
        return Config(requested=True)
    return Config(True, provider, *values, sandbox=provider == "paddle" and env == "sandbox")


def _effective_status(row: dict) -> str:
    if (row["status"] in ACTIVE and not row["current_period_end"]) or (
        row["current_period_end"] and row["current_period_end"] <= iso_now() and row["status"] not in TERMINAL
    ):
        return "expired"
    return row["status"]


def _can_replace(row: dict) -> bool:
    return _effective_status(row) in TERMINAL or (
        row["status"] in {"pending", "incomplete"} and (row["checkout_expires_at"] or "") <= iso_now()
    )


def monthly_prices() -> dict[str, str]:
    amounts = {}
    for currency, default in (("INR", "499"), ("USD", "6")):
        value = os.getenv(f"BILLING_MONTHLY_{currency}", default)
        amounts[currency] = value if re.fullmatch(r"[1-9][0-9]{0,5}(?:\.[0-9]{1,2})?", value) else default
    return amounts


def summary(config: Config, row: dict | None = None) -> dict:
    mismatched = row is not None and (row["provider"] != config.provider or row["price_id"] != config.price)
    replaceable = not row or _can_replace(row)
    if mismatched:
        row = None
    status = _effective_status(row) if row else "free"
    end = row["current_period_end"] if row else None
    pro = status in ACTIVE
    return {
        "enabled": bool(config.provider), "provider": config.provider or None,
        "plan": "pro" if pro else "free", "status": status, "current_period_end": end,
        "cancel_at_period_end": bool(row and row["cancel_at_period_end"]),
        "limits": PRO_LIMITS if pro else FREE_LIMITS if config.requested else DEFAULT_LIMITS,
        "monthly_prices": monthly_prices(),
        "can_manage": bool(row and row["subscription_id"] and row["customer_id"] and config.provider != "razorpay"),
        "can_checkout": bool(config.provider) and (replaceable or (not mismatched and status in {"pending", "incomplete"})),
        "can_cancel": bool(row and row["subscription_id"] and status not in TERMINAL | {"pending", "incomplete"}
                           and not row["cancel_at_period_end"]),
    }


def _row(tx: Tx, account_id: str) -> dict | None:
    return tx.one("SELECT * FROM subscriptions WHERE account_id = ?", (account_id,))


def entitlements(db: Database, tx: Tx, account_id: str) -> dict:
    return summary(db.billing, _row(tx, account_id) if db.billing.provider else None)


class BillingError(Exception):
    def __init__(self, status: int, detail: str):
        super().__init__(detail)
        self.status = status


def _post(cfg: Config, path: str, body: dict, ref: str = "") -> dict:
    options: dict[str, Any] = {}
    if cfg.provider == "stripe":
        base = "https://api.stripe.com/v1"
        headers = {"Authorization": f"Bearer {cfg.key}"}
        if ref:
            headers["Idempotency-Key"] = ref
        options.update(data=body, headers=headers)
    elif cfg.provider == "razorpay":
        base = "https://api.razorpay.com/v1"
        options.update(json=body, auth=(cfg.key_id, cfg.key))
    else:
        base = "https://sandbox-api.paddle.com" if cfg.sandbox else "https://api.paddle.com"
        options.update(json=body, headers={"Authorization": f"Bearer {cfg.key}"})
    try:
        with httpx.Client(timeout=10, trust_env=False, follow_redirects=False) as client:
            response = client.post(base + path, **options)
            response.raise_for_status()
            result = response.json()
        if cfg.provider == "paddle":
            result = result["data"]
        if not isinstance(result, dict):
            raise ValueError
        return result
    except (httpx.HTTPError, ValueError, TypeError, KeyError) as exc:
        logger.warning("Billing request failed (%s, %s)", cfg.provider, type(exc).__name__)
        raise BillingError(502, "Billing provider unavailable. Please try again later.") from None


def _link(value: Any) -> str:
    try:
        parts = urlsplit(value) if isinstance(value, str) else None
        if (parts and parts.scheme == "https" and parts.hostname and parts.username is None
                and "\\" not in value and not any(c.isspace() or ord(c) < 32 or ord(c) == 127 for c in value)):
            return value
    except ValueError:
        pass
    raise BillingError(502, "The provider did not return a secure billing link.")


def _start(cfg: Config, ref: str, origin: str) -> tuple[str, str | None]:
    if cfg.provider == "stripe":
        result = _post(cfg, "/checkout/sessions", {
            "mode": "subscription", "line_items[0][price]": cfg.price, "line_items[0][quantity]": 1,
            "subscription_data[metadata][ghostless_ref]": ref, "client_reference_id": ref,
            "success_url": origin + "/pricing?checkout=returned", "cancel_url": origin + "/pricing",
            "expires_at": int(time.time() + CHECKOUT_TTL.total_seconds()),
        }, ref)
        return _link(result.get("url")), None
    if cfg.provider == "razorpay":
        result = _post(cfg, "/subscriptions", {
            "plan_id": cfg.price, "total_count": 120, "quantity": 1, "customer_notify": False,
            "notes": {"ghostless_ref": ref}, "expire_by": int(time.time() + CHECKOUT_TTL.total_seconds()),
        })
        if not _identifier(result.get("id")):
            raise BillingError(502, "The provider did not return a subscription.")
        return _link(result.get("short_url")), result["id"]
    result = _post(cfg, "/transactions", {
        "items": [{"price_id": cfg.price, "quantity": 1}], "custom_data": {"ghostless_ref": ref},
        "collection_mode": "automatic",
    })
    checkout = result.get("checkout")
    return _link(checkout.get("url") if isinstance(checkout, dict) else None), None


def checkout(db: Database, account_id: str, origin: str) -> dict:
    cfg = db.billing
    ref = secrets.token_hex(24)
    with db.tx() as tx:
        if not tx.lock_account(account_id):
            raise BillingError(401, "Sign in again.")
        row = _row(tx, account_id)
        if row and not _can_replace(row):
            if row["provider"] != cfg.provider or row["price_id"] != cfg.price or row["status"] not in {"pending", "incomplete"}:
                raise BillingError(409, "You already have a subscription. Manage it or contact support.")
            if row["checkout_url"]:
                return {"url": _link(row["checkout_url"])}
            raise BillingError(409, "Checkout is starting. Please retry shortly.")
        # Reserve a single checkout under lock; never hold the transaction open over the network.
        tx.run("DELETE FROM subscriptions WHERE account_id = ?", (account_id,))
        tx.run(
            "INSERT INTO subscriptions (account_id, provider, price_id, checkout_ref, checkout_expires_at)"
            " VALUES (?, ?, ?, ?, ?)", (account_id, cfg.provider, cfg.price, ref, iso_now(timedelta(minutes=1))),
        )
    try:
        url, sub_id = _start(cfg, ref, origin)
    except BillingError:
        with db.tx() as tx:
            tx.lock_account(account_id)
            tx.run("DELETE FROM subscriptions WHERE account_id=? AND checkout_ref=? AND status='pending'"
                   " AND checkout_url IS NULL AND last_event_at IS NULL", (account_id, ref))
        raise
    ttl = timedelta(hours=24) if cfg.provider == "paddle" else CHECKOUT_TTL
    with db.tx() as tx:
        if not tx.lock_account(account_id) or not tx.run(
            "UPDATE subscriptions SET checkout_url = ?, checkout_expires_at = ?, subscription_id = COALESCE(subscription_id, ?)"
            " WHERE account_id = ? AND checkout_ref = ? AND status IN ('pending','incomplete')",
            (url, iso_now(ttl), sub_id, account_id, ref),
        ):
            raise BillingError(409, "Billing status changed. Refresh to see your plan.")
    return {"url": url}


def manage(db: Database, account_id: str, origin: str, *, cancel: bool) -> dict:
    cfg = db.billing
    with db.read_tx() as tx:
        row = _row(tx, account_id)
    if not row or row["provider"] != cfg.provider or not row["subscription_id"]:
        raise BillingError(409, "No subscription to manage.")
    sub, customer = row["subscription_id"], row["customer_id"]
    if not cancel:
        if not customer or cfg.provider == "razorpay":
            raise BillingError(409, "No billing portal. Use the cancellation control in your profile.")
        if cfg.provider == "stripe":
            result = _post(cfg, "/billing_portal/sessions", {"customer": customer, "return_url": origin + "/pricing"})
            return {"url": _link(result.get("url"))}
        result = _post(cfg, f"/customers/{customer}/portal-sessions", {"subscription_ids": [sub]})
        urls = result.get("urls")
        general = urls.get("general") if isinstance(urls, dict) else None
        return {"url": _link(general.get("overview") if isinstance(general, dict) else None)}
    if not summary(cfg, row)["can_cancel"]:
        raise BillingError(409, "There is no renewal to cancel.")
    if cfg.provider == "stripe":
        result = _post(cfg, f"/subscriptions/{sub}", {"cancel_at_period_end": "true"})
    elif cfg.provider == "paddle":
        result = _post(cfg, f"/subscriptions/{sub}/cancel", {"effective_from": "next_billing_period"})
    else:
        result = _post(cfg, f"/subscriptions/{sub}/cancel", {"cancel_at_cycle_end": True})
    if result.get("id") != sub:
        raise BillingError(502, "The provider did not confirm the cancellation request.")
    with db.tx() as tx:
        tx.lock_account(account_id)
        tx.run("UPDATE subscriptions SET cancel_at_period_end = 1 WHERE account_id = ? AND provider = ?"
               " AND subscription_id = ? AND status NOT IN (?,?,?,?)", (account_id, cfg.provider, sub, *sorted(TERMINAL)))
    return {"ok": True}


def _identifier(value: Any) -> bool:
    return isinstance(value, str) and bool(re.fullmatch(r"[a-zA-Z0-9_-]{1,200}", value))


def verify(cfg: Config, headers: Mapping[str, str], raw: bytes) -> bool:
    if not cfg.provider or not cfg.webhook_secret:
        return False
    if cfg.provider == "razorpay":
        signatures = [headers.get("x-razorpay-signature", "")]
        message = raw
    else:
        if cfg.provider == "stripe":
            name, sep, ts, sig, delimiter = "stripe-signature", ",", "t", "v1", "."
        else:
            name, sep, ts, sig, delimiter = "paddle-signature", ";", "ts", "h1", ":"
        fields = [part.strip().partition("=") for part in headers.get(name, "").split(sep)]
        times = [value for key, _, value in fields if key == ts]
        if len(times) != 1 or not re.fullmatch(r"[0-9]{1,12}", times[0]) or abs(int(time.time()) - int(times[0])) > 300:
            return False
        signatures = [value for key, _, value in fields if key == sig]
        message = (times[0] + delimiter).encode() + raw
    expected = hmac.new(cfg.webhook_secret.encode(), message, hashlib.sha256).hexdigest()
    return any(s.isascii() and hmac.compare_digest(expected, s) for s in signatures)


def _stamp(value: Any) -> str:
    if isinstance(value, str):
        dt = datetime.fromisoformat(value)
        if not dt.tzinfo:
            raise ValueError
    elif type(value) is int:
        dt = datetime.fromtimestamp(value, UTC)
    else:
        raise ValueError
    return iso(dt)


@dataclass(frozen=True)
class Event:
    event_id: str
    at: str
    sub: str
    customer: str | None
    ref: str | None
    status: str
    end: str | None
    canceling: bool | None


def _parse(cfg: Config, obj: dict, razor_id: str) -> Event | None:
    if cfg.provider == "stripe":
        if not obj["type"].startswith("customer.subscription."):
            return None
        entity = obj["data"]["object"]
        event_id, at = obj["id"], obj["created"]
        customer = entity["customer"]
        ref = (entity.get("metadata") or {}).get("ghostless_ref")
        item = next((i for i in entity["items"]["data"] if i["price"]["id"] == cfg.price), None)
        if item is None:
            return None
        end = item.get("current_period_end") or entity.get("current_period_end")
        canceling = bool(entity.get("cancel_at_period_end") or entity.get("cancel_at"))
    elif cfg.provider == "paddle":
        if not obj["event_type"].startswith("subscription."):
            return None
        entity = obj["data"]
        event_id, at = obj["event_id"], obj["occurred_at"]
        customer = entity["customer_id"]
        ref = (entity.get("custom_data") or {}).get("ghostless_ref")
        if not any(i["price"]["id"] == cfg.price for i in entity["items"]):
            return None
        end = (entity.get("current_billing_period") or {}).get("ends_at")
        canceling = (entity.get("scheduled_change") or {}).get("action") == "cancel"
    else:
        if not obj["event"].startswith("subscription."):
            return None
        entity = obj["payload"]["subscription"]["entity"]
        event_id, at = razor_id, obj["created_at"]
        customer = entity.get("customer_id")
        ref = (entity.get("notes") or {}).get("ghostless_ref")
        if entity["plan_id"] != cfg.price or entity["status"] == "created":
            return None
        end = entity.get("current_end")
        # Razorpay signs the body, not the delivery time or event-id header. Allow its retry window.
        if type(at) is not int or not -300 <= time.time() - at <= 86400:
            raise ValueError
        canceling = None
    customer = None if customer == "" else customer
    ref = None if ref == "" else ref
    status = entity["status"]
    if status == "cancelled":
        status = "canceled"
    if not all(_identifier(v) for v in (event_id, entity["id"], status)):
        raise ValueError
    if (customer is not None and not _identifier(customer)) or (ref is not None and not _identifier(ref)):
        raise ValueError
    if status in ACTIVE and not end:
        raise ValueError
    return Event(event_id, _stamp(at), entity["id"], customer, ref, status, _stamp(end) if end else None, canceling)


def webhook(db: Database, headers: Mapping[str, str], raw: bytes) -> dict:
    cfg = db.billing
    if not verify(cfg, headers, raw):
        raise BillingError(400, "Invalid webhook signature.")
    try:
        event = _parse(cfg, json.loads(raw), headers.get("x-razorpay-event-id", ""))
    except (ValueError, KeyError, TypeError, AttributeError, OSError, OverflowError, RecursionError):
        raise BillingError(400, "Malformed subscription event.") from None
    if not event:
        return {"ignored": True}
    with db.tx() as tx:
        match = tx.one("SELECT account_id FROM subscriptions WHERE provider = ? AND subscription_id = ?",
                       (cfg.provider, event.sub))
        if not match and event.ref:
            match = tx.one("SELECT account_id FROM subscriptions WHERE checkout_ref = ?", (event.ref,))
        if not match or not tx.lock_account(match["account_id"]):
            return {"ignored": True}
        account_id = match["account_id"]
        row = _row(tx, account_id)
        if (not row or row["provider"] != cfg.provider or row["price_id"] != cfg.price
                or (event.ref and row["checkout_ref"] != event.ref)
                or (not row["subscription_id"] and event.ref != row["checkout_ref"])
                or (row["subscription_id"] and event.sub != row["subscription_id"])
                or (row["customer_id"] and event.customer and event.customer != row["customer_id"])):
            return {"ignored": True}
        if not tx.run(
            "INSERT INTO billing_events (provider, event_id, payload_hash, received_at)"
            " VALUES (?, ?, ?, ?) ON CONFLICT DO NOTHING",
            (cfg.provider, event.event_id, hashlib.sha256(raw).hexdigest(), iso_now()),
        ):
            return {"duplicate": True}
        priority = {"pending": 0, "incomplete": 0, "authenticated": 1, "trialing": 2, "active": 3}
        if (row["status"] in TERMINAL or (row["last_event_at"] and event.at < row["last_event_at"])
                or (event.at == row["last_event_at"] and priority.get(event.status, 4) < priority.get(row["status"], 4))):
            return {"ignored": True}
        canceling = row["cancel_at_period_end"] if event.canceling is None else int(event.canceling)
        tx.run(
            "UPDATE subscriptions SET subscription_id = ?, customer_id = COALESCE(?, customer_id), status = ?,"
            " current_period_end = ?, last_event_at = ?, cancel_at_period_end = ?,"
            " checkout_url = CASE WHEN ? IN ('pending','incomplete') THEN checkout_url END,"
            " checkout_expires_at = CASE WHEN ? IN ('pending','incomplete') THEN checkout_expires_at END WHERE account_id = ?",
            (event.sub, event.customer, event.status, event.end, event.at, canceling, event.status, event.status, account_id),
        )
    return {"ok": True}
