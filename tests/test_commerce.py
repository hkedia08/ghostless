"""Provider contracts use synthetic events and local transports only."""

import base64
import hashlib
import hmac
import json
import logging
import os
import smtplib
import time
from contextlib import closing, contextmanager
from datetime import UTC, datetime, timedelta
from unittest.mock import MagicMock
from urllib.parse import parse_qs

import httpx
import pytest
from starlette.requests import Request

import test_accounts as fixtures
from jobos import analytics
from jobos.saas import alerts, billing, data, email, inbox, storage
from jobos.saas.inbox import can_check
from jobos.saas.routes import RUNTIME
from jobos.saas.storage import Database, iso_now
from test_accounts import (
    ORIGIN,
    _race,
    account,
    add_listing,
    browser,
    job_hashes,
    run_checks,
    sign_in,
    write,
)

provider, env, server = fixtures.provider, fixtures.env, fixtures.server
empty_db, db = fixtures.empty_db, fixtures.db


@pytest.fixture
def commerce(env, db, monkeypatch):
    monkeypatch.setenv("SAAS_DATABASE_URL", db._url)
    with browser() as client:
        assert RUNTIME.ready
        yield client


PRICES = {"stripe": "price_demo", "razorpay": "plan_demo", "paddle": "pri_demo"}
KEYS = {"stripe": "sk_test_demo", "razorpay": "synthetic", "paddle": "pdl_sdbx_apikey_demo"}
WEBHOOK = "whsec_synthetic"
CHECKOUT = "https://checkout.example.test/pay"
PORTAL = "https://portal.example.test/manage"


def configure(monkeypatch, name):
    monkeypatch.setenv("BILLING_ENABLED", "1")
    monkeypatch.setenv("BILLING_PROVIDER", name)
    monkeypatch.setenv("PADDLE_ENV", "sandbox")
    for key, value in zip(billing.PROVIDERS[name], [KEYS[name], WEBHOOK, PRICES[name], "rzp_test_demo"], strict=False):
        monkeypatch.setenv(key, value)
    return billing.load()


def transport(monkeypatch, handler):
    mock = httpx.MockTransport(handler)
    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", lambda _, request: mock.handle_request(request))


def test_operator_configuration_enables_only_configured_services(env, monkeypatch):
    configure(monkeypatch, "paddle")
    monkeypatch.setenv("EMAIL_PROVIDER", "resend")
    monkeypatch.setenv("EMAIL_FROM", "alerts@example.test")
    monkeypatch.setenv("RESEND_API_KEY", "re_demo")
    monkeypatch.setenv("BILLING_MONTHLY_INR", "399")
    monkeypatch.setenv("BILLING_MONTHLY_USD", "4.99")
    with fixtures.browser() as guest:
        public = account(guest)
        assert public["billing"]["provider"] == "paddle" and not public["authenticated"]
        assert public["billing"]["enabled"] and RUNTIME.db.email.provider == "resend"
        html = guest.get("/pricing").text
        assert "₹399 / US$4.99" in html and "Pro billing coming soon" not in html
        assert KEYS["paddle"] not in html and WEBHOOK not in json.dumps(public)
    monkeypatch.setenv("PADDLE_ENV", "invalid")
    monkeypatch.setenv("EMAIL_FROM", "invalid")
    with fixtures.browser() as guest:
        assert not account(guest)["billing"]["enabled"] and RUNTIME.db.email is None
        assert "Upgrade to Pro" not in guest.get("/pricing").text


def signed(name, body, timestamp=None, event_id="evt_demo"):
    timestamp = int(time.time()) if timestamp is None else timestamp
    prefix = {"stripe": f"{timestamp}.", "paddle": f"{timestamp}:", "razorpay": ""}[name]
    mac = hmac.new(WEBHOOK.encode(), prefix.encode() + body, hashlib.sha256).hexdigest()
    if name == "stripe":
        return {"Stripe-Signature": f"t={timestamp},v1=old,v1={mac}"}
    if name == "paddle":
        return {"Paddle-Signature": f"ts={timestamp};h1={mac}"}
    return {"X-Razorpay-Signature": mac, "X-Razorpay-Event-Id": event_id}


def event(name, ref, *, status="active", at=None, event_id="evt_demo", price=None, end=None, sub="sub_demo"):
    at = at or int(time.time())
    end = end or at + 3600
    price = price or PRICES[name]
    meta = {"ghostless_ref": ref}
    entity = {"id": sub, "status": status}
    if name == "stripe":
        entity.update(metadata=meta, customer="cus_1", items={"data": [
            {"price": {"id": price}, "current_period_end": end},
        ]})
        payload = {"id": event_id, "created": at, "type": "customer.subscription.updated", "data": {"object": entity}}
    elif name == "paddle":
        entity.update(custom_data=meta, customer_id="ctm_1", items=[{"price": {"id": price}}],
                      current_billing_period={"ends_at": datetime.fromtimestamp(end, UTC).isoformat()})
        payload = {"event_id": event_id, "occurred_at": datetime.fromtimestamp(at, UTC).isoformat(),
                   "event_type": "subscription.updated", "data": entity}
    else:
        entity.update(notes=meta, plan_id=price, customer_id="cust_1", current_end=end)
        payload = {"created_at": at, "event": "subscription.charged", "payload": {"subscription": {"entity": entity}}}
    return json.dumps(payload, indent=2).encode()


@pytest.mark.parametrize("name", PRICES)
def test_fail_closed_configuration_and_disabled_routes(server, provider, monkeypatch, caplog, name):
    sign_in(server, provider, "disabled")
    assert not account(server)["billing"]["enabled"]
    assert write(server, "POST", "/api/me/billing/checkout").status_code == 404
    assert write(server, "POST", "/api/me/email/test").status_code == 404
    assert configure(monkeypatch, name).provider == name
    variable = billing.PROVIDERS[name][2]
    monkeypatch.setenv(variable, "bad id")
    with caplog.at_level(logging.WARNING):
        RUNTIME.db.billing = billing.load()
    assert variable in caplog.text and "bad id" not in caplog.text and WEBHOOK not in caplog.text
    me = account(server)
    assert not me["billing"]["enabled"] and me["limits"] == {"scouts": 3, "tracked": 50}
    assert write(server, "POST", "/api/me/billing/checkout").status_code == 404
    assert server.post(f"/api/billing/webhook/{name}", content=b"{}").status_code == 404
    monkeypatch.setenv(variable, PRICES[name])
    monkeypatch.delenv(billing.PROVIDERS[name][1])
    assert not billing.load().provider


@pytest.mark.parametrize("name", PRICES)
def test_signed_subscription_checkout_management_and_replay(commerce, provider, name, monkeypatch):
    server = commerce
    database = RUNTIME.db
    database.billing = configure(monkeypatch, name)
    other = browser()
    for path in ("billing/checkout", "billing/portal", "billing/cancel", "email/test"):
        assert server.post("/api/me/" + path).status_code == 401
    sign_in(server, provider, "owner")
    sign_in(other, provider, "other")
    for path in ("billing/checkout", "billing/portal", "billing/cancel", "email/test"):
        assert server.post("/api/me/" + path, headers={"Origin": ORIGIN}).status_code == 403
        assert write(server, "POST", "/api/me/" + path, headers={"Origin": "https://other.test"}).status_code == 403
    calls = []

    def handle(request):
        calls.append(request)
        assert request.method == "POST"
        assert request.url.host == {"stripe": "api.stripe.com", "paddle": "sandbox-api.paddle.com",
                                    "razorpay": "api.razorpay.com"}[name]
        if name == "stripe":
            assert request.headers["authorization"] == "Bearer sk_test_demo"
            fields = parse_qs(request.content.decode())
            if request.url.path == "/v1/checkout/sessions":
                assert fields["line_items[0][price]"] == [PRICES[name]]
                assert fields["subscription_data[metadata][ghostless_ref]"] == [request.headers["idempotency-key"]]
                assert fields["success_url"][0].startswith(ORIGIN + "/pricing")
                return httpx.Response(200, json={"url": CHECKOUT})
            if request.url.path == "/v1/billing_portal/sessions":
                assert fields["customer"] == ["cus_1"]
                return httpx.Response(200, json={"url": PORTAL})
            assert request.url.path == "/v1/subscriptions/sub_demo" and fields["cancel_at_period_end"] == ["true"]
            return httpx.Response(200, json={"id": "sub_demo", "cancel_at_period_end": True})
        body = json.loads(request.content)
        if name == "paddle":
            assert request.headers["authorization"] == "Bearer " + KEYS[name]
            if request.url.path == "/transactions":
                assert body["items"] == [{"price_id": PRICES[name], "quantity": 1}]
                assert body["custom_data"]["ghostless_ref"]
                return httpx.Response(201, json={"data": {"checkout": {"url": CHECKOUT}}})
            if request.url.path == "/customers/ctm_1/portal-sessions":
                assert body["subscription_ids"] == ["sub_demo"]
                return httpx.Response(201, json={"data": {"urls": {"general": {"overview": PORTAL}}}})
            assert request.url.path == "/subscriptions/sub_demo/cancel"
            assert body["effective_from"] == "next_billing_period"
            return httpx.Response(200, json={"data": {"id": "sub_demo"}})
        assert request.headers["authorization"].startswith("Basic ")
        if request.url.path == "/v1/subscriptions":
            assert body["plan_id"] == PRICES[name] and body["notes"]["ghostless_ref"]
            return httpx.Response(200, json={"short_url": CHECKOUT, "id": "sub_demo"})
        assert request.url.path == "/v1/subscriptions/sub_demo/cancel" and body["cancel_at_cycle_end"] == 1
        return httpx.Response(200, json={"id": "sub_demo"})

    transport(monkeypatch, handle)
    for _ in range(2):
        result = write(server, "POST", "/api/me/billing/checkout", json={"account_id": "not-the-owner"})
        assert result.json() == {"url": CHECKOUT}
    assert len(calls) == 1
    assert account(server)["billing"]["plan"] == "free"
    with database.tx() as tx:
        ref = tx.one("SELECT checkout_ref FROM subscriptions")["checkout_ref"]
    url = "/api/billing/webhook/" + name
    raw = event(name, ref)
    headers = signed(name, raw)
    assert server.post(url, content=b"not json", headers=headers).json()["detail"] == "Invalid webhook signature."
    assert server.post(url, content=raw + b" ", headers=headers).status_code == 400
    assert server.post(url, content=b"{}", headers=signed(name, b"{}")).status_code == 400
    if name == "razorpay":
        old = event(name, ref, at=int(time.time()) - 86401)
        assert server.post(url, content=old, headers=signed(name, old)).status_code == 400
    else:
        for offset in (-301, 305):
            assert server.post(url, content=raw, headers=signed(name, raw, int(time.time()) + offset)).status_code == 400
    for invalid in (event(name, "not-owner"), event(name, ref, price="wrong")):
        assert server.post(url, content=invalid, headers=signed(name, invalid)).json() == {"ignored": True}
    assert account(server)["billing"]["plan"] == "free"
    assert server.post(url, content=raw, headers=headers).json() == {"ok": True}
    assert server.post(url, content=raw, headers=headers).json() == {"duplicate": True}
    changed = event(name, ref, status="canceled")
    assert server.post(url, content=changed, headers=signed(name, changed)).json() == {"duplicate": True}
    if name == "razorpay":
        assert server.post(url, content=raw, headers=signed(name, raw, event_id="retry")).json() == {"duplicate": True}
    me = account(server)
    assert me["billing"]["plan"] == "pro" and me["limits"] == {"scouts": 25, "tracked": 500}
    assert account(other)["billing"]["plan"] == "free"
    assert write(other, "POST", "/api/me/billing/portal").status_code == 409
    assert write(other, "POST", "/api/me/billing/cancel").status_code == 409
    assert write(server, "POST", "/api/me/billing/checkout").status_code == 409
    portal = write(server, "POST", "/api/me/billing/portal")
    if name == "razorpay":
        assert portal.status_code == 409
    else:
        assert portal.json() == {"url": PORTAL}
    assert write(server, "POST", "/api/me/billing/cancel").status_code == 200
    assert write(server, "POST", "/api/me/billing/cancel").status_code == 409
    export = server.get("/api/me/export")
    assert export.json()["subscription"]["cancel_at_period_end"] and export.json()["billing"]["plan"] == "pro"
    assert ref not in export.text and WEBHOOK not in export.text and "cus_1" not in export.text
    for eid, status, offset in (("old", "paused", -100), ("ended", "canceled", 1), ("late", "active", 2)):
        payload = event(name, ref, status=status, at=int(time.time()) + offset, event_id=eid)
        assert server.post(url, content=payload, headers=signed(name, payload, event_id=eid)).status_code == 200
        assert account(server)["billing"]["plan"] == ("pro" if eid == "old" else "free")
    assert write(server, "POST", "/api/me/delete", json={"confirm": "delete my ghostless data"}).status_code == 200
    with database.tx() as tx:
        assert not tx.one("SELECT * FROM subscriptions")
    assert server.post(url, content=raw, headers=headers).json() == {"ignored": True}


def test_webhook_and_checkout_are_serialized_per_account(db, monkeypatch):
    db.billing = configure(monkeypatch, "stripe")
    account_id = data.sign_in(db, "https://issuer.test", "buyer")["account_id"]
    starts = []

    def start(cfg, ref, origin):
        starts.append(ref)
        return CHECKOUT, None

    monkeypatch.setattr(billing, "_start", start)
    result = _race(3, lambda _: billing.checkout(db, account_id, ORIGIN))
    assert len(starts) == 1 and {"url": CHECKOUT} in result
    raw = event("stripe", starts[0])
    results = _race(4, lambda _: billing.webhook(db, httpx.Headers(signed("stripe", raw)), raw))
    assert results.count({"ok": True}) == 1 and results.count({"duplicate": True}) == 3
    with db.tx() as tx:
        assert tx.one("SELECT COUNT(*) AS n FROM billing_events")["n"] == 1
        assert billing.entitlements(db, tx, account_id)["plan"] == "pro"
    data.update_profile(db, account_id, 1, {"inbox_enabled": True})
    for i in range(4):
        data.create_scout(db, account_id, {"required": f"role {i}"})
    last = data.list_scouts(db, account_id)[-1]
    with db.tx() as tx:
        assert can_check(db, tx, account_id, last["id"])
        tx.run("UPDATE subscriptions SET status = 'past_due' WHERE account_id = ?", (account_id,))
        assert not can_check(db, tx, account_id, last["id"])
    with pytest.raises(billing.BillingError, match="Cancel"):
        data.delete_account(db, account_id)
    with db.tx() as tx:
        tx.run("UPDATE subscriptions SET status='canceled' WHERE account_id=?", (account_id,))
    data.delete_account(db, account_id)
    with db.tx() as tx:
        assert not tx.one("SELECT * FROM subscriptions")


@pytest.mark.parametrize("code,body", [(502, {"error": "private provider message"}), (200, {"url": "javascript:x"})])
def test_checkout_rejects_provider_errors_and_unsafe_links(commerce, provider, monkeypatch, code, body):
    server = commerce
    RUNTIME.db.billing = configure(monkeypatch, "stripe")
    sign_in(server, provider, "customer")
    transport(monkeypatch, lambda _: httpx.Response(code, json=body))
    res = write(server, "POST", "/api/me/billing/checkout")
    assert res.status_code == 502 and "private" not in res.text and "javascript" not in res.text
    assert account(server)["billing"]["plan"] == "free"
    with RUNTIME.db.read_tx() as tx:
        assert tx.one("SELECT * FROM subscriptions") is None
    monkeypatch.setattr(billing, "_start", lambda *args: (CHECKOUT, None))
    assert write(server, "POST", "/api/me/billing/checkout").json() == {"url": CHECKOUT}


def test_free_pro_limits_and_expiry_preserve_edits(commerce, provider, monkeypatch):
    server = commerce
    database = RUNTIME.db
    database.billing = configure(monkeypatch, "stripe")
    sign_in(server, provider, "limits")
    with database.tx() as tx:
        aid = tx.one("SELECT id FROM accounts")["id"]
    listing = {"company_name": "Test", "title": "Role", "url": "https://example.test"}
    for pro, scouts, roles in [(False, 3, 50), (True, 25, 500)]:
        if pro:
            monkeypatch.setattr(billing, "_start", lambda *args: (CHECKOUT, None))
            billing.checkout(database, aid, ORIGIN)
            with database.tx() as tx:
                ref = tx.one("SELECT checkout_ref FROM subscriptions")["checkout_ref"]
            raw = event("stripe", ref)
            billing.webhook(database, httpx.Headers(signed("stripe", raw)), raw)
        assert server.get("/api/me/scouts").json()["limit"] == scouts
        for i in range(len(data.list_scouts(database, aid)), scouts):
            data.create_scout(database, aid, {"required": f"engineer {i}"})
        assert write(server, "POST", "/api/me/scouts", json={"required": "one more"}).status_code == 429
        with database.tx() as tx:
            for i in range(len(tx.all("SELECT job_hash FROM tracked_roles")), roles - 1):
                tx.run("INSERT INTO tracked_roles (account_id, job_hash, company_name, title, location, url,"
                       " status, created_at, updated_at) VALUES (?, ?, 'Test', 'Role', '', 'https://example.test',"
                       " 'SAVED', 'now', 'now')", (aid, str(i)))
        data.put_tracked(database, aid, f"last-{roles}", None, "SAVED", "", listing)
        assert write(server, "PUT", f"/api/me/tracked/{job_hashes()[0]}", json={}).status_code == 429
    with database.tx() as tx:
        tx.run("UPDATE subscriptions SET current_period_end = '2000-01-01T00:00:00Z'")
    assert account(server)["billing"]["plan"] == "free"
    fixtures.enable_inbox(server)
    assert run_checks()["checked"] == 3
    saved = data.list_scouts(database, aid)
    assert [s["baseline_done"] for s in saved] == [True] * 3 + [False] * 22
    assert write(server, "POST", f"/api/me/scouts/{saved[3]['id']}/check").status_code == 409
    data.update_scout(database, aid, saved[0]["id"], saved[0]["version"], {"enabled": False})
    assert write(server, "POST", f"/api/me/scouts/{saved[3]['id']}/check").status_code == 200
    assert write(server, "PUT", "/api/me/tracked/last-500", json={"base_version": 1, "note": "retained"}).status_code == 200
    assert account(server)["counts"]["tracked"] == 500
    assert account(server)["billing"]["can_checkout"] and not account(server)["billing"]["can_cancel"]
    assert write(server, "POST", "/api/me/billing/checkout").status_code == 200


@pytest.mark.parametrize("name", ["stripe", "razorpay"])
def test_billing_incomplete_same_second_cancel_race_and_delete_guard(commerce, provider, monkeypatch, name):
    sign_in(commerce, provider, "pending")
    database = RUNTIME.db
    database.billing = configure(monkeypatch, name)
    monkeypatch.setattr(billing, "_start", lambda *args: (CHECKOUT, None))
    url = "/api/me/billing/checkout"
    assert write(commerce, "POST", url).status_code == 200
    with database.read_tx() as tx:
        ref = tx.one("SELECT checkout_ref FROM subscriptions")["checkout_ref"]
    stamp = int(time.time())

    def notify(status, eid, at=stamp, sparse=False):
        obj = json.loads(event(name, ref, at=at, event_id=eid, status=status))
        if sparse:
            if name == "stripe":
                obj["data"]["object"]["metadata"] = None
            else:
                entity = obj["payload"]["subscription"]["entity"]
                entity["customer_id"] = ""
                entity["notes"] = {"ghostless_ref": ""}
        raw = json.dumps(obj).encode()
        return commerce.post(f"/api/billing/webhook/{name}", content=raw, headers=signed(name, raw, event_id=eid)).json()

    assert notify("incomplete", "evt_first") == {"ok": True}
    with database.read_tx() as tx:
        assert tx.one("SELECT checkout_expires_at FROM subscriptions")["checkout_expires_at"]
    assert write(commerce, "POST", url).json()["url"] == CHECKOUT
    assert notify("active", "evt_paid") == {"ok": True}
    assert notify("incomplete", "evt_late", sparse=True) == {"ignored": True}
    assert account(commerce)["billing"]["plan"] == "pro"
    assert write(commerce, "POST", "/api/me/delete", json={"confirm": "delete my ghostless data"}).status_code == 409

    def cancel(*args):
        assert notify("active", "evt_race", stamp + 1, sparse=True) == {"ok": True}
        return {"id": "sub_demo"}

    monkeypatch.setattr(billing, "_post", cancel)
    assert write(commerce, "POST", "/api/me/billing/cancel").status_code == 200
    assert account(commerce)["billing"]["cancel_at_period_end"] is True


def test_paddle_checkout_ttl_and_rotation(commerce, provider, monkeypatch):
    sign_in(commerce, provider, "rotation")
    database = RUNTIME.db
    configure(monkeypatch, "paddle")
    monkeypatch.setenv("PADDLE_ENV", " sandbox ")
    database.billing = billing.load()
    assert database.billing.sandbox
    starts = []
    monkeypatch.setattr(billing, "_start", lambda *args: (CHECKOUT, starts.append(args[1])))
    url = "/api/me/billing/checkout"
    for _ in range(2):
        assert write(commerce, "POST", url).status_code == 200
    assert len(starts) == 1
    with database.tx() as tx:
        tx.run("UPDATE subscriptions SET checkout_expires_at='2000-01-01'")
    assert write(commerce, "POST", url).status_code == 200 and len(starts) == 2
    database.billing = configure(monkeypatch, "stripe")
    assert write(commerce, "POST", url).status_code == 409
    with database.tx() as tx:
        tx.run("UPDATE subscriptions SET checkout_expires_at='2000-01-01'")
    assert write(commerce, "POST", url).status_code == 200 and len(starts) == 3
    with database.tx() as tx:
        tx.run("UPDATE subscriptions SET status='canceled', price_id='price_old'")
    assert write(commerce, "POST", url).status_code == 200 and len(starts) == 4
    for control in ("\x00", "\x1f", "\x7f"):
        with pytest.raises(billing.BillingError):
            billing._link(CHECKOUT + control)


def test_verified_address_reset_digest_window_and_coalescing(commerce, provider, monkeypatch):
    sign_in(commerce, provider, "recipient")
    database = RUNTIME.db
    database.email = email.Config("resend", "from@example.test", key="re_fake")
    with database.read_tx() as tx:
        aid = tx.one("SELECT id FROM accounts")["id"]
    sent = []
    monkeypatch.setattr(email, "send", lambda *args, **kwargs: sent.append((args, kwargs)))
    address = "one@example.test"
    profile = data.update_profile(database, aid, 1, {"notification_email": address, "email_alerts_enabled": True,
                                                     "inbox_enabled": True})
    assert not profile["email_alerts_enabled"]
    email.confirm_primary(database, aid, address)
    data.update_profile(database, aid, profile["version"], {"email_alerts_enabled": True})
    for term in ("alpha", "beta"):
        assert write(commerce, "POST", "/api/me/scouts", json={"required": term}).status_code == 201
    add_listing("a1", "Alpha Engineer")
    add_listing("b1", "Beta Engineer")
    run_checks()
    assert len(sent) == 1 and all(name in sent[0][0][3] for name in ("Alpha Engineer", "Beta Engineer"))
    job = [{"company_name": "A", "title": "One"}]
    for _ in range(12):
        email.digest(database, aid, job)
    assert len(sent) == 10 and sent[0][1] == {"origin": ORIGIN}
    with database.tx() as tx:
        tx.run("UPDATE digest_deliveries SET sent_at='2000-01-01'")
    email.digest(database, aid, job)
    assert len(sent) == 11
    updated = data.update_profile(database, aid, account(commerce)["profile"]["version"],
                                  {"notification_email": "two@example.test", "email_alerts_enabled": True})
    assert not updated["notification_email_verified_at"] and not updated["email_alerts_enabled"]
    assert email.send_test(database, aid)[0] == 403
    email.digest(database, aid, job)
    assert len(sent) == 11


def test_acs_accepts_regional_endpoint(monkeypatch):
    endpoint = "https://ghostless-acs-hk08.india.communication.azure.com"
    monkeypatch.setenv("EMAIL_PROVIDER", "acs")
    monkeypatch.setenv("EMAIL_FROM", "ghostless@example.test")
    monkeypatch.setenv("ACS_EMAIL_CONNECTION_STRING", f"Endpoint={endpoint}/;AccessKey=YWNz")
    cfg = email.load()
    assert cfg and cfg.provider == "acs" and cfg.host == endpoint


def test_guest_alert_confirmation_cap_dedup_and_one_click_unsubscribe(commerce, monkeypatch):
    commerce.headers["Origin"] = ORIGIN
    database = RUNTIME.db
    database.email = email.Config("resend", "from@example.test", key="re_fake")
    monkeypatch.setenv("PUBLIC_BASE_URL", "https://public.example.test/")
    messages = []
    monkeypatch.setattr(email, "send", lambda cfg, to, subject, text, **kw: messages.append((text, kw["unsubscribe"])))
    url = "/api/alerts/subscribe"
    payload = {"email": "Guest@Example.test", "scope_type": "company", "scope_value": "Stripe"}
    result = commerce.post(url, json=payload)
    assert result.status_code == 202 and "set-cookie" not in result.headers
    assert len(messages) == 1 and not account(commerce)["authenticated"]
    confirm = messages[0][0].splitlines()[1]
    assert confirm.startswith("https://public.example.test/alerts/confirm/")
    with database.read_tx() as tx:
        row = tx.one("SELECT * FROM email_alerts")
        assert not row["verified_at"] and row["verify_token_hash"] != confirm.split("/")[-1]
    alerts.dispatch(database)
    assert len(messages) == 1
    assert "Confirm alert" in commerce.get(confirm).text
    assert len(messages) == 1
    analytics.buffer.flush()
    summary = analytics.query_admin_metrics(database)["summary"]
    assert (summary["alert_requested"], summary["alert_confirmed"]) == (1, 0)
    response = commerce.post(confirm)
    assert response.status_code == 200 and "no-store" in response.headers["cache-control"]
    assert "Alert confirmed" in response.text and confirm not in response.text
    assert commerce.get(confirm).status_code == 410
    assert len(messages) == 2 and messages[-1][0].count("https://boards.greenhouse.io/") == 2
    assert "https://public.example.test/companies/stripe" in messages[-1][0]
    alerts.dispatch(database)
    assert len(messages) == 2
    for i in range(12):
        add_listing(f"alert-{i}", f"Alert engineer {i}")
    alerts.dispatch(database)
    assert len(messages) == 3 and messages[-1][0].count("https://boards.greenhouse.io/") == 10
    alerts.dispatch(database)
    assert len(messages) == 3  # two digests, even with two matches pending
    stop = messages[-1][1]
    for company in ("Databricks", "Cloudflare"):
        assert commerce.post(url, json={**payload, "email": "guest@example.test", "scope_value": company}).status_code == 202
    capped = commerce.post(url, json={**payload, "scope_value": "Anthropic"})
    assert capped.status_code == 202 and capped.json() == result.json()
    assert commerce.post(url, json=payload).json() == result.json()
    assert commerce.post(stop, data={"List-Unsubscribe": "One-Click"}).status_code == 200
    assert commerce.post(messages[-1][1]).status_code == 200
    with database.read_tx() as tx:
        assert not tx.all("SELECT * FROM email_alert_sent")
        assert len(tx.all("SELECT id FROM email_alerts")) == 1
    assert commerce.get("/api/stats/live").json()["events"]["alert_subscribes"] == 3
    analytics.buffer.flush()
    summary = analytics.query_admin_metrics(database)["summary"]
    assert (summary["alert_requested"], summary["alert_confirmed"]) == (3, 1)


def test_alert_digest_coalesces_and_retries_failed_delivery(commerce, monkeypatch):
    commerce.headers["Origin"] = ORIGIN
    database = RUNTIME.db
    database.email = email.Config("resend", "from@example.test", key="re_fake")
    messages = []
    monkeypatch.setattr(email, "send", lambda cfg, to, subject, text, **kw: messages.append(text))
    for scope in ("rareword", "campus"):
        payload = {"email": "join@example.test", "scope_type": "query", "scope_value": scope}
        assert commerce.post("/api/alerts/subscribe", json=payload).status_code == 202
        assert commerce.post(messages[-1].splitlines()[1]).status_code == 200
    assert len(messages) == 2
    for i, title in enumerate(("Rareword Intern", "Campus Hire", "Rareword Campus Engineer")):
        add_listing(f"combo-{i}", title)
    with monkeypatch.context() as failed:
        failed.setattr(email, "send", lambda *args, **kw: (_ for _ in ()).throw(httpx.ConnectError("unavailable")))
        alerts.dispatch(database)
    alerts.dispatch(database)
    alerts.dispatch(database)
    assert len(messages) == 3 and messages[-1].count("https://boards.greenhouse.io/") == 3
    assert "Rareword Intern" in messages[-1] and "Campus Hire" in messages[-1]


@pytest.fixture
def guest_digest(db, monkeypatch):
    address = "guest@example.test"
    stamp = iso_now()
    with db.tx() as tx:
        tx.run("INSERT INTO email_alerts(id,email,email_hash,scope_type,scope_value,verified_at,unsub_token_hash,"
               "created_at,recipient_hash) VALUES ('alert',?,?,'company','Fixture',?,'stop',?,?)",
               (address, data.token_hash(address), stamp, stamp, email.canonical_email_hash(address)))
    jobs = [dict(job_hash="role", title="Engineer", company_name="Fixture", slug="fixture", hours=1,
                 url="https://jobs.example.test/role")]
    sent = []
    db.email = email.Config("fake", "from@example.test")
    monkeypatch.setattr(alerts, "_fresh_jobs", lambda: jobs)
    monkeypatch.setattr(alerts.seo, "_public_base_url", lambda: ORIGIN)
    monkeypatch.setattr(email, "send", lambda cfg, to, subject, text, **kw: sent.append((to, text, kw["unsubscribe"])))
    return jobs, sent


def _set_guest_address(db, address):
    with db.tx() as tx:
        tx.run("UPDATE email_alerts SET email=?,email_hash=?,recipient_hash=? WHERE id='alert'",
               (address, data.token_hash(address), email.canonical_email_hash(address)))


@pytest.fixture
def dual_digest(db, guest_digest, monkeypatch):
    jobs, sent = guest_digest
    db.public_origin = ORIGIN
    _set_guest_address(db, "guest+scout@example.test")
    aid = data.sign_in(db, "https://issuer.test", "scout")["account_id"]
    email.confirm_primary(db, aid, "Guest+scout@example.test", new_account=True)
    data.update_profile(db, aid, 1, {"email_alerts_enabled": True})

    def capture(cfg, to, subject, text, **kwargs):
        sent.append(("guest" if "unsubscribe" in kwargs else "scout", subject, text))

    monkeypatch.setattr(email, "send", capture)
    return aid, jobs, sent


@pytest.mark.parametrize("guest_first", [True, False])
def test_cross_channel_distinct_plus_addresses_share_quota_not_roles(db, dual_digest, guest_first):
    aid, jobs, _ = dual_digest
    guest, scout = "guest+alerts@example.test", "Guest+scout@example.test"
    _set_guest_address(db, guest)
    recipients = []

    def capture(cfg, to, subject, text, **kwargs):
        recipients.append(to)

    if guest_first:
        alerts.dispatch(db, sender=capture)
    email.digest(db, aid, jobs, sender=capture)
    alerts.dispatch(db, sender=capture)
    email.digest(db, aid, jobs, sender=capture)
    assert recipients == ([guest, scout] if guest_first else [scout, guest])
    with db.read_tx() as tx:
        assert tx.one("SELECT COUNT(*) n FROM digest_roles_v1")["n"] == 2
        assert tx.one("SELECT recipient_hash FROM alert_deliveries")["recipient_hash"] == email.canonical_email_hash(scout)


@pytest.mark.parametrize("guest_first", [True, False])
def test_cross_channel_confirmation_and_scout_keep_other_roles_after_restart(db, dual_digest, monkeypatch, guest_first):
    aid, jobs, sent = dual_digest
    jobs[0]["title"] = "Shared Engineer"
    jobs.append({**jobs[0], "job_hash": "guest", "title": "Guest Engineer", "url": "https://jobs.example.test/guest"})
    scout = data.create_scout(db, aid, {"required": "engineer", "freshness": "all"})
    with db.tx() as tx:
        tx.run("UPDATE scouts SET baseline_done=1 WHERE id=?", (scout["id"],))
        tx.run("UPDATE email_alerts SET verified_at=NULL, verify_token_hash=?", (data.token_hash("confirm"),))

    def confirm(store):
        with monkeypatch.context() as local:
            local.setattr(RUNTIME, "db", store)
            request = Request({"type": "http", "method": "POST",
                               "headers": [(b"host", b"testserver"), (b"origin", ORIGIN.encode())]})
            assert alerts.confirm("confirm", request).status_code == 200

    def check(store):
        items = [{**jobs[0], "scout_source_verified": True},
                 {**jobs[0], "scout_source_verified": True, "job_hash": "scout", "title": "Scout Engineer"}]
        snapshot = dict(total=len(items), items=items, observed_at=iso_now())
        assert inbox.check_scout(store, aid, scout["id"], snapshot, manual=True)["last_new_count"] == 2

    first, second = (confirm, check) if guest_first else (check, confirm)
    first(db)
    with closing(Database(db._url, public_origin=ORIGIN)) as restarted:
        restarted.migrate()
        restarted.email = db.email
        second(restarted)
        alerts.dispatch(restarted)
    assert len(sent) == 2 and "Shared Engineer" in sent[0][2] and "Shared Engineer" not in sent[1][2]
    messages = {kind: (subject, body) for kind, subject, body in sent}
    assert "Guest Engineer" in messages["guest"][1] and "Scout Engineer" not in messages["guest"][1]
    assert "Scout Engineer" in messages["scout"][1] and "Guest Engineer" not in messages["scout"][1]
    assert ("1 new Scout match" if guest_first else "2 new Scout matches") in messages["scout"][0]
    assert data.list_inbox(db, aid)["unread"] == 2
    with db.read_tx() as tx:
        assert tx.one("SELECT COUNT(*) n FROM digest_roles_v1")["n"] == 3
        assert tx.one("SELECT COUNT(*) n FROM email_alert_sent")["n"] == (2 if guest_first else 1)


def test_cross_channel_concurrent_claim_charges_only_the_winner(db, dual_digest, caplog):
    aid, jobs, sent = dual_digest
    assert _race(2, lambda i: alerts.dispatch(db) if i else email.digest(db, aid, jobs)) == [None, None]
    assert len(sent) == 1 and "failed" not in caplog.text
    with db.read_tx() as tx:
        assert tx.one("SELECT COUNT(*) n FROM digest_roles_v1")["n"] == 1
        assert tx.one("SELECT COUNT(*) n FROM digest_deliveries")["n"] == int(sent[0][0] == "scout")
        assert tx.one("SELECT COUNT(*) n FROM alert_deliveries")["n"] == int(sent[0][0] == "guest")


def test_cross_channel_scout_during_guest_draft_filters_only_claimed_roles(db, dual_digest, monkeypatch):
    aid, jobs, sent = dual_digest
    jobs.append({**jobs[0], "job_hash": "second", "url": "https://jobs.example.test/second"})

    def during_draft():
        email.digest(db, aid, jobs[:1])
        return ORIGIN

    monkeypatch.setattr(alerts.seo, "_public_base_url", during_draft)
    alerts.dispatch(db)
    assert [kind for kind, _, _ in sent] == ["scout", "guest"]
    assert jobs[0]["url"] not in sent[1][2] and jobs[1]["url"] in sent[1][2]
    with db.read_tx() as tx:
        assert tx.all("SELECT job_hash FROM email_alert_sent") == [{"job_hash": "second"}]


@pytest.mark.parametrize("guest_first", [True, False])
@pytest.mark.parametrize("failure", [ConnectionRefusedError, TimeoutError])
def test_cross_channel_rejection_releases_but_unknown_reply_blocks(db, dual_digest, guest_first, failure, caplog):
    aid, jobs, sent = dual_digest
    attempts = []

    def interrupted(*args, **kwargs):
        attempts.append(1)
        raise failure("private-reply")

    def issue(store, guest, sender=None):
        if guest:
            alerts.dispatch(store, sender=sender)
        else:
            email.digest(store, aid, jobs, sender=sender)

    issue(db, guest_first, interrupted)
    with closing(Database(db._url, public_origin=ORIGIN)) as restarted:
        restarted.email = db.email
        issue(restarted, not guest_first)
        issue(restarted, guest_first)
    expected = ["scout" if guest_first else "guest"] if failure is ConnectionRefusedError else []
    assert attempts == [1] and [kind for kind, _, _ in sent] == expected
    assert "private-reply" not in caplog.text and "@example.test" not in caplog.text
    with db.read_tx() as tx:
        assert tx.one("SELECT COUNT(*) n FROM digest_roles_v1")["n"] == 1


@pytest.mark.parametrize("stop_guest", [True, False])
def test_cross_channel_opt_out_preserves_other_subscription(db, dual_digest, monkeypatch, stop_guest):
    aid, jobs, sent = dual_digest
    if stop_guest:
        alerts.dispatch(db)
        with db.tx() as tx:
            tx.run("UPDATE email_alerts SET unsub_token_hash=?", (data.token_hash("stop"),))
        monkeypatch.setattr(RUNTIME, "db", db)
        assert alerts.unsubscribe("stop", Request({"type": "http", "method": "POST"})).status_code == 200
    else:
        email.digest(db, aid, jobs)
        data.update_profile(db, aid, 2, {"email_alerts_enabled": False})
    jobs[0]["title"] = "Previously sent"
    jobs.append({**jobs[0], "job_hash": "new", "title": "New role", "url": "https://jobs.example.test/new"})
    email.digest(db, aid, jobs)
    alerts.dispatch(db)
    assert [kind for kind, _, _ in sent] == (["guest", "scout"] if stop_guest else ["scout", "guest"])
    assert "New role" in sent[1][2] and "Previously sent" not in sent[1][2]


def test_cross_channel_scout_title_limit_does_not_claim_unlisted_roles(db, dual_digest):
    aid, jobs, sent = dual_digest
    jobs[:] = [{**jobs[0], "job_hash": str(i), "url": f"https://jobs.example.test/{i}"} for i in range(26)]
    email.digest(db, aid, jobs)
    alerts.dispatch(db)
    assert [kind for kind, _, _ in sent] == ["scout", "guest"]
    assert sent[0][2].count("Engineer at Fixture") == 25
    assert sent[1][2].count("https://jobs.example.test/") == 1 and jobs[-1]["url"] in sent[1][2]


def test_cross_channel_v7_upgrade_independent_mailboxes_and_expiry(db, dual_digest, monkeypatch):
    aid, jobs, sent = dual_digest
    moment = datetime.now(UTC)
    monkeypatch.setattr(storage, "now", lambda: moment)
    with db.tx() as tx:
        tx.run("DROP TABLE digest_roles_v1")  # An existing v7 store from before the additive table.
        tx.run("INSERT INTO email_alert_sent VALUES ('alert','role',?)", (iso_now(),))
    assert db.migrate() == db.migrate() == 7
    email.digest(db, aid, jobs)
    assert not sent
    other = data.sign_in(db, "https://issuer.test", "another")["account_id"]
    email.confirm_primary(db, other, "other@example.test", new_account=True)
    data.update_profile(db, other, 1, {"email_alerts_enabled": True})
    email.digest(db, other, jobs)
    assert len(sent) == 1
    data.delete_account(db, other)
    moment += timedelta(days=7) - timedelta(seconds=1)
    db.migrate()
    with db.read_tx() as tx:
        [mark] = tx.all("SELECT * FROM digest_roles_v1")
        assert set(mark) == {"role_key", "sent_at"} and mark["role_key"] != email.canonical_email_hash("other@example.test")
        assert tx.one("SELECT COUNT(*) n FROM email_alerts")["n"] == 1
    moment += timedelta(seconds=1)
    alerts.dispatch(db, recipient_keys=())
    with db.read_tx() as tx:
        assert not tx.one("SELECT 1 FROM digest_roles_v1") and not tx.one("SELECT 1 FROM email_alert_sent")


def test_guest_digest_recovers_after_pre_dispatch_crash(db, guest_digest, monkeypatch):
    jobs, sent = guest_digest
    transaction = db.tx

    @contextmanager
    def stop_after_commit(**kwargs):
        with transaction(**kwargs) as tx:
            yield tx
            reserved = tx.one("SELECT token_hash FROM alert_deliveries")
        if reserved:
            raise SystemExit("interrupted after first reservation commit")

    with monkeypatch.context() as crash:
        crash.setattr(db, "tx", stop_after_commit)
        with pytest.raises(SystemExit, match="reservation commit"):
            alerts.dispatch(db)
    assert not sent
    jobs[0]["title"] = "Current title"
    with closing(Database(db._url)) as restarted:
        restarted.migrate()
        restarted.email = db.email
        alerts.dispatch(restarted)
        alerts.dispatch(restarted)
    assert len(sent) == 1 and "Current title" in sent[0][1]
    with db.read_tx() as tx:
        [delivery] = tx.all("SELECT kind,token_hash,sent_at FROM alert_deliveries")
        assert delivery["kind"] == "digest" and delivery["token_hash"] == data.token_hash(sent[0][2].rsplit("/", 1)[1])
        assert tx.all("SELECT job_hash,sent_at FROM email_alert_sent") == [{"job_hash": "role", "sent_at": delivery["sent_at"]}]
        assert tx.one("SELECT last_sent_at FROM email_alerts")["last_sent_at"] == delivery["sent_at"]


def test_guest_digest_fences_superseded_writer(db, guest_digest, monkeypatch):
    jobs, sent = guest_digest
    with closing(Database(db._url)) as peer:
        peer.email = db.email

        def take_over():
            with monkeypatch.context() as other:
                other.setattr(alerts.seo, "_public_base_url", lambda: ORIGIN)
                alerts.dispatch(peer)
            assert len(sent) == 1
            return ORIGIN

        monkeypatch.setattr(alerts.seo, "_public_base_url", take_over)
        assert not alerts._deliver(db, data.token_hash("guest@example.test"), jobs)
    assert len(sent) == 1
    with db.read_tx() as tx:
        assert tx.all("SELECT kind FROM alert_deliveries") == [{"kind": "digest"}]


@pytest.mark.parametrize("change", ["unsubscribe", "alias_quota", "v7_writer"])
def test_guest_digest_rechecks_state_before_dispatch(db, guest_digest, monkeypatch, change):
    _, sent = guest_digest
    address = "guest@example.test"
    recipient = email.canonical_email_hash(address)

    def intervene():
        with db.tx() as tx:
            tx.lock_recipient(recipient)
            stamp = iso_now()
            if change == "unsubscribe":
                tx.run("DELETE FROM email_alerts WHERE id='alert'")
            elif change == "alias_quota":
                for tag in ("first", "second"):
                    tx.run("INSERT INTO alert_deliveries VALUES (?,?,'digest',?,?)",
                           (tag, data.token_hash(f"guest+{tag}@example.test"), stamp, recipient))
            else:
                tx.run("INSERT INTO email_alert_sent VALUES ('alert','role',?)", (stamp,))
                tx.run("UPDATE email_alerts SET last_sent_at=?", (stamp,))
                tx.run("INSERT INTO alert_deliveries VALUES ('prior',?,'digest',?,?)", (data.token_hash(address), stamp, recipient))
        return ORIGIN

    monkeypatch.setattr(alerts.seo, "_public_base_url", intervene)
    alerts.dispatch(db)
    assert not sent
    with db.read_tx() as tx:
        assert len(tx.all("SELECT kind FROM alert_deliveries")) == {"unsubscribe": 0, "alias_quota": 2, "v7_writer": 1}[change]
        assert len(tx.all("SELECT job_hash FROM email_alert_sent")) == int(change == "v7_writer")


@pytest.mark.parametrize("failure", [
    SystemExit, OSError, httpx.ReadTimeout, smtplib.SMTPServerDisconnected,
    pytest.param(lambda msg: smtplib.SMTPDataError(25, msg.encode()), id="smtp-truncated-250"),
    pytest.param(lambda msg: smtplib.SMTPDataError(-1, msg.encode()), id="smtp-malformed-reply"),
])
def test_guest_digest_never_replays_uncertain_delivery(db, guest_digest, monkeypatch, caplog, failure):
    _, sent = guest_digest
    capture = email.send

    def accepted_then_interrupted(*args, **kwargs):
        capture(*args, **kwargs)
        raise failure("private provider response")

    with monkeypatch.context() as uncertain:
        uncertain.setattr(email, "send", accepted_then_interrupted)
        if failure is SystemExit:
            with pytest.raises(SystemExit):
                alerts.dispatch(db)
        else:
            alerts.dispatch(db)
    with closing(Database(db._url)) as restarted:
        restarted.email = db.email
        alerts.dispatch(restarted)
        alerts.dispatch(restarted)
    assert len(sent) == 1
    assert all(value not in caplog.text for value in ("private provider response", sent[0][0], sent[0][2].rsplit("/", 1)[1]))
    with db.read_tx() as tx:
        assert tx.all("SELECT kind FROM alert_deliveries") == [{"kind": "digest"}]
        assert tx.all("SELECT job_hash FROM email_alert_sent") == [{"job_hash": "role"}]


@pytest.mark.parametrize("smtp_code", [None, 451, 550])
def test_guest_digest_rejection_releases_only_its_matches(db, guest_digest, monkeypatch, smtp_code):
    jobs, sent = guest_digest
    stamp = iso_now()
    monkeypatch.setattr(alerts, "iso_now", lambda offset=None: iso_now(offset) if offset else stamp)
    alerts.dispatch(db)
    jobs.append({**jobs[0], "job_hash": "second", "url": "https://jobs.example.test/second"})
    with monkeypatch.context() as failed:
        error = httpx.ConnectError("unavailable") if smtp_code is None else smtplib.SMTPDataError(smtp_code, b"rejected")
        failed.setattr(email, "send", MagicMock(side_effect=error))
        alerts.dispatch(db)
    with db.read_tx() as tx:
        assert tx.all("SELECT kind FROM alert_deliveries") == [{"kind": "digest"}]
        assert tx.all("SELECT job_hash FROM email_alert_sent") == [{"job_hash": "role"}]
    alerts.dispatch(db)
    assert len(sent) == 2 and jobs[1]["url"] in sent[1][1] and jobs[0]["url"] not in sent[1][1]


def test_alerts_fail_cleanly_and_reject_bad_input(server, monkeypatch):
    server.headers["Origin"] = ORIGIN
    path = "/api/alerts/subscribe"
    payload = {"email": "guest@example.test", "scope_type": "region", "scope_value": "india"}
    assert server.post(path, json=payload).status_code == 503
    monkeypatch.setattr(RUNTIME.db, "email", email.Config("resend", "from@example.test", key="re_fake"))
    monkeypatch.setattr(email, "send", lambda *a, **kw: pytest.fail("unexpected delivery"))
    assert server.post(path, json=payload, headers={"Origin": "https://other.example"}).status_code == 403
    for change in ({"email": "invalid"}, {"scope_value": "invalid"}, {"email": "a@example.test\nBcc: b@example.test"},
                   {"scope_type": "company", "scope_value": "Not in catalog"}, {"scope_value": ""}):
        assert server.post(path, json={**payload, **change}).status_code == 422
    assert server.post(path, json=payload).status_code == 429


def test_guest_unsubscribe_headers(monkeypatch):
    requests = []
    transport(monkeypatch, lambda req: requests.append(req) or httpx.Response(202))
    stop = "https://ghostless.test/alerts/unsubscribe/opaque"
    email.send(email.Config("resend", "from@example.test", key="re_fake"),
               "to@example.test", "New roles", "One match", unsubscribe=stop)
    assert json.loads(requests[0].content)["headers"] == {
        "List-Unsubscribe": f"<{stop}>", "List-Unsubscribe-Post": "List-Unsubscribe=One-Click",
    }


def test_public_events_and_discovery_are_aggregate_only(commerce, monkeypatch):
    from jobos import checker

    checker._cache.clear()
    monkeypatch.setattr(checker, "_fetch", lambda url: {"id": 55, "title": "Engineer", "first_published": "2026-01-01"})
    headers = {"User-Agent": "Mozilla/5.0", "Origin": ORIGIN}
    for event in ("apply", "share_card", "copy_summary"):
        assert commerce.post("/api/events", json={"event": event}, headers=headers).json()["counted"]
    for _ in range(2):
        assert commerce.post("/api/check-url", json={"url": "https://boards.greenhouse.io/extra-board/jobs/55?private=1"},
                             headers=headers).status_code == 200
    counts = commerce.get("/api/stats/live").json()["events"]
    assert counts["applies"] == counts["share_card"] == counts["copy_summary"] == 1 and counts["url_checks"] == 2
    if RUNTIME.db.postgres:
        RUNTIME.flush_events()
        with RUNTIME.db.read_tx() as tx:
            [board] = tx.all("SELECT ats,slug,check_count FROM discovered_boards")
            assert board == {"ats": "greenhouse", "slug": "extra-board", "check_count": 1}
            events = tx.all("SELECT event_name,count FROM public_daily_events")
            assert {r["event_name"]: r["count"] for r in events} == {
                "url_checks": 2, "applies": 1, "share_card": 1, "copy_summary": 1}


def test_mail_destinations_reject_nonpublic_addresses(monkeypatch):
    import socket
    monkeypatch.setenv("EMAIL_PROVIDER", "acs")
    monkeypatch.setenv("EMAIL_FROM", "ghostless@example.test")
    for endpoint in (
        "https://localhost", "https://communication.azure.com.invalid", "https://169.254.169.254",
        "https://evil.communication.azure.com.attacker.test", "https://extra.demo.india.communication.azure.com",
    ):
        monkeypatch.setenv("ACS_EMAIL_CONNECTION_STRING", f"Endpoint={endpoint};AccessKey=YWNz")
        assert email.load() is None
    for ip in ("127.0.0.1", "169.254.169.254", "192.168.1.1"):
        monkeypatch.setattr(socket, "getaddrinfo", lambda *a, ip=ip, **kw: [(socket.AF_INET, 1, 6, "", (ip, 443))])
        with pytest.raises(ValueError):
            email._public_ip("demo.communication.azure.com", 443)
        with pytest.raises(ValueError):
            email._public_ip("smtp.example.test", 587)


@pytest.mark.parametrize("name,settings", [
    ("resend", {"RESEND_API_KEY": "re_synthetic"}),
    ("acs", {"ACS_EMAIL_CONNECTION_STRING": " Endpoint = https://demo.communication.azure.com/ ; AccessKey = YWNz "}),
    ("smtp", {"SMTP_HOST": "mail.example.test", "SMTP_USERNAME": "user", "SMTP_PASSWORD": "synthetic"}),
])
def test_transactional_mail_contract(monkeypatch, name, settings, caplog):
    for key in os.environ.copy():
        if key.startswith(("SMTP_", "EMAIL_", "RESEND_", "ACS_EMAIL_")):
            monkeypatch.delenv(key)
    monkeypatch.setenv("EMAIL_PROVIDER", name)
    monkeypatch.setenv("EMAIL_FROM", "alerts@example.test")
    assert email.load() is None
    for key, value in settings.items():
        monkeypatch.setenv(key, value)
    cfg = email.load()
    assert cfg and cfg.provider == name
    captured = []
    transport(monkeypatch, lambda req: captured.append(req) or httpx.Response(202))
    smtp = MagicMock()
    monkeypatch.setattr(email.smtplib, "SMTP", smtp)
    monkeypatch.setattr(email, "resolve_pinned", lambda host, port: [(2, ("8.8.8.8", port))])
    email.send(cfg, "recipient@example.test", "Scout test", "One new match", origin=ORIGIN)
    unsubscribe = f"<{ORIGIN}/?workspace=profile>"
    if name == "smtp":
        smtp.assert_called_once_with(timeout=4)
        smtp.return_value.connect.assert_called_once_with("8.8.8.8", 587)
        assert smtp.return_value._host == "mail.example.test"
        assert [call[0] for call in smtp.return_value.method_calls] == ["connect", "starttls", "login", "send_message"]
        msg = smtp.return_value.send_message.call_args.args[0]
        assert msg["List-Unsubscribe"] == unsubscribe
        assert msg["To"] == "recipient@example.test" and "One new match" in msg.get_content()
        monkeypatch.setenv("SMTP_TLS", "0")
        assert email.load() is None
    else:
        [req] = captured
        obj = json.loads(req.content)
        assert obj["headers"] == {"List-Unsubscribe": unsubscribe}
        if name == "acs":
            path = "/emails:send?api-version=2023-03-31"
            assert str(req.url) == "https://8.8.8.8" + path
            assert req.headers["host"] == req.extensions["sni_hostname"] == "demo.communication.azure.com"
            assert req.extensions["timeout"]["read"] == 4
            digest = base64.b64encode(hashlib.sha256(req.content).digest()).decode()
            assert req.headers["x-ms-content-sha256"] == digest
            string = f"POST\n{path}\n{req.headers['x-ms-date']};demo.communication.azure.com;{digest}"
            expected = base64.b64encode(hmac.digest(b"acs", string.encode(), "sha256")).decode()
            assert req.headers["authorization"] == (
                f"HMAC-SHA256 SignedHeaders=x-ms-date;host;x-ms-content-sha256&Signature={expected}"
            )
            assert obj["recipients"]["to"] == [{"address": "recipient@example.test"}]
            assert obj["content"]["plainText"] == "One new match"
            monkeypatch.setenv("ACS_EMAIL_CONNECTION_STRING", "endpoint=http://bad.test;accesskey=private")
            assert email.load() is None
        else:
            assert str(req.url) == "https://api.resend.com/emails"
            assert req.headers["authorization"] == "Bearer re_synthetic"
            assert obj == {"from": cfg.sender, "to": ["recipient@example.test"], "subject": "Scout test",
                           "text": "One new match", "headers": {"List-Unsubscribe": unsubscribe}}
    assert "synthetic" not in caplog.text and "private" not in caplog.text


def test_digest_consent_delivery_failures_rate_limit_and_privacy(server, provider, monkeypatch, caplog):
    sign_in(server, provider, "notifications")
    database = RUNTIME.db
    database.email = email.Config("resend", "from@example.test", key="re_fake")
    profile = account(server)["profile"]
    assert not profile["email_alerts_enabled"] and profile["notification_email"] == ""
    sent = []

    def save(**kwargs):
        return write(server, "PUT", "/api/me/profile", json={"base_version": account(server)["profile"]["version"], **kwargs})

    def send(cfg, to, subject, text, **kwargs):
        with database.tx() as tx:  # A separate SQLite writer can run only after the inbox commits.
            if "Scout match" in subject:
                assert tx.one("SELECT COUNT(*) AS n FROM inbox_items")["n"] > 0
                assert kwargs["origin"] == ORIGIN
        sent.append((to, subject, text))

    monkeypatch.setattr(email, "send", send)
    assert save(email_alerts_enabled=True).status_code == 422
    assert save(notification_email="x@test.example\nBcc: y@test.example").status_code == 422
    assert save(notification_email="x@test.example", inbox_enabled=True).status_code == 200
    assert write(server, "POST", "/api/me/email/test").status_code == 403
    assert save(email_alerts_enabled=True).status_code == 422
    assert write(server, "POST", "/api/me/email/request-verification").status_code == 200
    assert write(server, "POST", "/api/me/email/request-verification").status_code == 429
    proof = sent.pop()[2].split("#verify=")[1].splitlines()[0]
    assert write(server, "POST", "/api/me/email/verify", json={"token": "wrong"}).status_code == 400
    assert write(server, "POST", "/api/me/email/verify", json={"token": proof}).status_code == 200
    assert write(server, "POST", "/api/me/email/verify", json={"token": proof}).status_code == 400
    assert write(server, "POST", "/api/me/email/test").status_code == 200
    assert write(server, "POST", "/api/me/email/test").status_code == 429
    assert len(sent) == 1 and sent.pop()[0] == "x@test.example"
    assert not account(server)["profile"]["email_alerts_enabled"]
    assert write(server, "POST", "/api/me/scouts", json={"required": "engineer", "freshness": "all"}).status_code == 201
    add_listing("before", "Test Engineer")
    run_checks()
    assert not sent
    database.billing = configure(monkeypatch, "stripe")
    assert save(email_alerts_enabled=True).status_code == 422
    assert write(server, "POST", "/api/me/email/test").status_code == 403
    monkeypatch.setattr(billing, "_start", lambda *args: (CHECKOUT, None))
    assert write(server, "POST", "/api/me/billing/checkout").status_code == 200
    with database.tx() as tx:
        ref = tx.one("SELECT checkout_ref FROM subscriptions")["checkout_ref"]
    raw = event("stripe", ref)
    billing.webhook(database, httpx.Headers(signed("stripe", raw)), raw)
    assert save(email_alerts_enabled=True).status_code == 200
    add_listing("fresh-one", "Engineer Alpha")
    add_listing("fresh-two", "Engineer Beta")
    add_listing("unverified", "Engineer Unknown", company="Confluent", healthy=False)
    run_checks()
    run_checks()
    [(to, subject, text)] = sent
    assert to == "x@test.example" and "2 new Scout matches" in subject
    assert "Engineer Alpha" in text and "Engineer Beta" in text and "Unknown" not in text and "Test Engineer" not in text
    assert server.get("/api/me/export").json()["profile"]["notification_email"] == to
    with database.tx() as tx:
        tx.run("UPDATE subscriptions SET status = 'past_due'")
    add_listing("after-downgrade", "New Engineer")
    run_checks()
    assert len(sent) == 1
    database.billing = billing.Config()

    def fail(*args, **kwargs):
        raise OSError("sensitive details: x@test.example")

    monkeypatch.setattr(email, "send", fail)
    add_listing("offline", "Engineer Offline")
    with caplog.at_level(logging.WARNING):
        assert run_checks()["failed"] == 0
    assert "inbox items preserved" in caplog.text and to not in caplog.text
    assert "Engineer Offline" in server.get("/api/me/inbox").text
    assert save(notification_email="").json()["profile"]["email_alerts_enabled"] is False
    assert save(notification_email=to).status_code == 200
    assert write(server, "POST", "/api/me/delete", json={"confirm": "delete my ghostless data"}).status_code == 409
    with database.tx() as tx:
        tx.run("UPDATE subscriptions SET cancel_at_period_end=1")
    assert write(server, "POST", "/api/me/delete", json={"confirm": "delete my ghostless data"}).status_code == 200
    with database.tx() as tx:
        assert not tx.one("SELECT * FROM profiles")
