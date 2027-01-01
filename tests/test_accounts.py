"""Optional accounts: OIDC sign-in, per-account workspace, Scout inbox, export and deletion.

Uses an isolated local OpenID Connect provider (``oidc_test_provider.py``) on 127.0.0.1 and a
disposable SQLite account database per test. No external service or real identity is involved.
Set ``SAAS_TEST_POSTGRES_URL`` to a disposable Postgres database to also run the storage and
concurrency contract there (CI does this with a throwaway Postgres service container).
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import sys
import threading
import time
from contextlib import ExitStack
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest

pytest.importorskip("authlib")
pytest.importorskip("jwt")

from fastapi.testclient import TestClient  # noqa: E402

from jobos.db import get_conn  # noqa: E402
from jobos.demo_seed import seed_demo_db  # noqa: E402
from jobos.saas import data, inbox  # noqa: E402
from jobos.saas.routes import RUNTIME  # noqa: E402
from jobos.saas.storage import Database  # noqa: E402
from jobos.server import app  # noqa: E402
from oidc_test_provider import RunningProvider  # noqa: E402
from storage_fixtures import empty_db as empty_db  # noqa: E402
from storage_fixtures import live_env as live_env  # noqa: E402

ORIGIN = "https://testserver"
CLIENT_ID = "ghostless-test"
CLIENT_SECRET = "test-only-secret-value"
SESSION_COOKIE = "__Host-ghostless_session"


@pytest.fixture(scope="module")
def provider():
    with RunningProvider() as running:
        running.state.register(CLIENT_ID, CLIENT_SECRET, ORIGIN + "/auth/callback")
        yield running


def _seed_index(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("BILLING_ENABLED", raising=False)
    monkeypatch.delenv("EMAIL_PROVIDER", raising=False)
    monkeypatch.setenv("JOBOS_DB_PATH", str(tmp_path / "index.db"))
    monkeypatch.setenv("JOBOS_DISABLE_SCHEDULER", "1")
    monkeypatch.setenv("JOBOS_LIVE_INDEX", "1")
    monkeypatch.setenv("JOBOS_DEMO", "0")
    monkeypatch.setenv("JOBOS_DEMO_SESSIONS_DIR", str(tmp_path / "sessions"))
    seed_demo_db()
    conn = get_conn()
    for row in conn.execute("SELECT job_hash, company_name FROM jobs").fetchall():
        conn.execute(
            "UPDATE jobs SET url = ? WHERE job_hash = ?",
            (f"https://boards.greenhouse.io/{row['company_name'].lower()}/jobs/{row['job_hash']}", row["job_hash"]),
        )
    conn.commit()
    conn.close()


@pytest.fixture()
def env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, provider):
    _seed_index(tmp_path, monkeypatch)
    for key in list(os.environ):
        if key.startswith("SAAS_") and key != "SAAS_TEST_POSTGRES_URL":
            monkeypatch.delenv(key)
    monkeypatch.setenv("SAAS_ENABLED", "1")
    monkeypatch.setenv("SAAS_OIDC_ISSUER", provider.state.issuer)
    monkeypatch.setenv("SAAS_OIDC_CLIENT_ID", CLIENT_ID)
    monkeypatch.setenv("SAAS_OIDC_CLIENT_SECRET", CLIENT_SECRET)
    monkeypatch.setenv("SAAS_PUBLIC_ORIGIN", ORIGIN)
    monkeypatch.setenv("SAAS_DATABASE_URL", "sqlite:///" + str(tmp_path / "accounts.db"))
    provider.state.tamper.clear()
    yield tmp_path
    provider.state.tamper.clear()


@pytest.fixture()
def server(env):
    with TestClient(app, base_url=ORIGIN) as client:
        assert RUNTIME.ready, RUNTIME.problems
        yield client


def browser() -> TestClient:
    """Another browser/device: a separate cookie jar against the same running app."""
    return TestClient(app, base_url=ORIGIN)


def sign_in(client: TestClient, provider, sub: str, *, decision: str = "allow") -> httpx.Response:
    start = client.get("/auth/login", follow_redirects=False)
    assert start.status_code == 302, start.text
    authorize = start.headers["location"]
    query = parse_qs(urlsplit(authorize).query)
    assert query["code_challenge_method"] == ["S256"] and query["scope"] == ["openid email"]
    assert query["redirect_uri"] == [ORIGIN + "/auth/callback"] and query["nonce"][0] and query["state"][0]
    with httpx.Client(trust_env=False) as idp:
        page = idp.get(authorize)
        assert page.status_code == 200, page.text
        ticket = re.search(r'name="ticket" value="([^"]+)"', page.text).group(1)
        approved = idp.post(provider.state.issuer + "/approve", data={"ticket": ticket, "sub": sub, "decision": decision})
    assert approved.status_code == 303
    callback = urlsplit(approved.headers["location"])
    assert f"{callback.scheme}://{callback.netloc}" == ORIGIN
    return client.get(f"{callback.path}?{callback.query}", follow_redirects=False)


def account(client: TestClient) -> dict:
    response = client.get("/api/account")
    assert response.status_code == 200 and response.headers["cache-control"] == "no-store"
    return response.json()


def write(client: TestClient, method: str, path: str, **kwargs) -> httpx.Response:
    csrf = account(client)["csrf_token"]
    headers = {"Origin": ORIGIN, "X-CSRF-Token": csrf, **kwargs.pop("headers", {})}
    return client.request(method, path, headers=headers, **kwargs)


def enable_inbox(client: TestClient) -> None:
    """Enable background checks, including after a user pause."""
    profile = account(client)["profile"]
    response = write(client, "PUT", "/api/me/profile", json={"base_version": profile["version"], "inbox_enabled": True})
    assert response.status_code == 200 and response.json()["profile"]["inbox_enabled"] is True


def job_hashes(limit: int = 3) -> list[str]:
    conn = get_conn()
    try:
        return [r[0] for r in conn.execute("SELECT job_hash FROM jobs ORDER BY job_hash LIMIT ?", (limit,))]
    finally:
        conn.close()


def add_listing(job_hash: str, title: str, *, company: str = "Stripe", healthy: bool = True) -> None:
    conn = get_conn()
    try:
        template = dict(conn.execute("SELECT * FROM jobs WHERE company_name = ? LIMIT 1", (company,)).fetchone())
        checked = conn.execute("SELECT last_checked_at FROM companies WHERE name = ?", (company,)).fetchone()[0]
        template.update(
            job_hash=job_hash, title=title, url=f"https://boards.greenhouse.io/{company.lower()}/jobs/{job_hash}",
            first_seen_at=checked, last_seen_at=checked, status="NEW",
            freshness_tier="FRESH", age_days=1, days_open=1,
        )
        cols = ", ".join(template)
        conn.execute(f"INSERT INTO jobs ({cols}) VALUES ({', '.join('?' * len(template))})", list(template.values()))
        if not healthy:
            conn.execute("UPDATE companies SET health_ok = 0 WHERE name = ?", (company,))
        conn.commit()
    finally:
        conn.close()


def set_company_health(company: str, ok: bool) -> None:
    conn = get_conn()
    conn.execute("UPDATE companies SET health_ok = ? WHERE name = ?", (int(ok), company))
    conn.commit()
    conn.close()


def run_checks() -> dict:
    return inbox.run_due_checks(RUNTIME.db, interval=inbox.timedelta(seconds=0))


# ---------------------------------------------------------------- disabled and misconfigured


def test_disabled_by_default_keeps_guest_app_working(tmp_path, monkeypatch):
    _seed_index(tmp_path, monkeypatch)
    for key in list(os.environ):
        if key.startswith("SAAS_"):
            monkeypatch.delenv(key)
    with TestClient(app, base_url=ORIGIN) as client:
        me = account(client)
        assert not me["enabled"] and not me["authenticated"] and me["product"] == "ghostless"
        assert not me["billing"]["enabled"] and me["billing"]["limits"] == {"scouts": 10, "tracked": 500}
        assert client.get("/auth/login", follow_redirects=False).status_code == 404
        assert client.get("/auth/callback?code=x&state=y", follow_redirects=False).status_code == 404
        assert client.post("/auth/logout").status_code == 404
        assert client.get("/api/me/scouts").status_code == 404
        assert client.get("/api/jobs").status_code == 200
        assert client.get("/api/scout/feed.xml", params={"required": "engineer"}).status_code == 200
        assert client.get("/").status_code == 200


@pytest.mark.parametrize("override, problem", [
    ({"SAAS_OIDC_CLIENT_SECRET": ""}, "SAAS_OIDC_CLIENT_SECRET is missing"),
    ({"SAAS_DATABASE_URL": ""}, "SAAS_DATABASE_URL is missing"),
    ({"SAAS_OIDC_ISSUER": "http://idp.example.com"}, "SAAS_OIDC_ISSUER must be"),
    ({"SAAS_PUBLIC_ORIGIN": "https://ghostless.example/app"}, "SAAS_PUBLIC_ORIGIN must be"),
    ({"SAAS_PUBLIC_ORIGIN": "http://ghostless.example"}, "SAAS_PUBLIC_ORIGIN must be"),
    ({"SAAS_PUBLIC_ORIGIN": "http://other.localhost"}, "SAAS_PUBLIC_ORIGIN must be"),
    ({"SAAS_OIDC_ISSUER": "http://ghostless.localhost"}, "SAAS_OIDC_ISSUER must be"),
    ({"SAAS_DATABASE_URL": "sqlite:///:memory:"}, "no in-memory database"),
    ({"SAAS_DATABASE_URL": "mysql://db/x"}, "SAAS_DATABASE_URL must be"),
    ({"SAAS_DATABASE_URL": "postgresql://db.example.test/accounts"}, "sslmode=require"),
    ({"SAAS_DATABASE_URL": "postgresql://db.example.test/accounts?sslmode=prefer"}, "sslmode=require"),
    ({"SAAS_DATABASE_URL": "postgresql://db.example.test/accounts?sslmode=require&sslmode=disable"}, "sslmode=require"),
    ({"SAAS_DATABASE_URL": "postgresql://localhost/accounts?host=db.example.test"}, "sslmode=require"),
    ({"SAAS_DATABASE_URL": "postgresql://localhost/accounts?hostaddr=192.0.2.1"}, "sslmode=require"),
    ({"SAAS_DATABASE_URL": "postgresql://[bad/accounts"}, "SAAS_DATABASE_URL must be"),
])
def test_partial_or_invalid_config_never_enables_sign_in(env, monkeypatch, caplog, override, problem):
    for key, value in override.items():
        monkeypatch.setenv(key, value)
    with caplog.at_level(logging.WARNING), TestClient(app, base_url=ORIGIN) as client:
        assert account(client)["enabled"] is False
        assert client.get("/auth/login", follow_redirects=False).status_code == 404
    assert problem in caplog.text
    assert CLIENT_SECRET not in caplog.text


def _pin_registration(monkeypatch, provider):
    monkeypatch.setenv("SAAS_EXPECTED_OIDC_ISSUER", provider.state.issuer)
    monkeypatch.setenv("SAAS_EXPECTED_OIDC_CLIENT_ID", CLIENT_ID)


@pytest.mark.parametrize("override", [
    {"SAAS_EXPECTED_OIDC_ISSUER": None},
    {"SAAS_EXPECTED_OIDC_CLIENT_ID": None},
    {"SAAS_EXPECTED_OIDC_ISSUER": "", "SAAS_EXPECTED_OIDC_CLIENT_ID": None},
    {"SAAS_EXPECTED_OIDC_ISSUER": None, "SAAS_EXPECTED_OIDC_CLIENT_ID": ""},
    {"SAAS_EXPECTED_OIDC_CLIENT_ID": "   "},
    {"SAAS_EXPECTED_OIDC_ISSUER": "https://issuer.test", "SAAS_OIDC_ISSUER": "https://issuer.test/"},
    {"SAAS_OIDC_CLIENT_ID": CLIENT_ID.upper()},
    {"SAAS_OIDC_CLIENT_ID": CLIENT_ID + " "},
    {"SAAS_EXPECTED_OIDC_CLIENT_ID": " " + CLIENT_ID},
    {"SAAS_ENABLED": "0"},
    {"SAAS_OIDC_CLIENT_SECRET": ""},
    {"SAAS_DATABASE_URL": "sqlite:///:memory:"},
    {"JOBOS_DEMO": "1", "JOBOS_LIVE_INDEX": "0"},
])
def test_pinned_oidc_rejects_bad_settings_before_opening_accounts(env, provider, monkeypatch, caplog, override):
    _pin_registration(monkeypatch, provider)
    for key, value in override.items():
        if value is None:
            monkeypatch.delenv(key)
        else:
            monkeypatch.setenv(key, value)
    monkeypatch.setattr(Database, "__init__", lambda *a, **kw: pytest.fail("account database opened"))
    with pytest.raises(RuntimeError, match="Pinned OIDC") as failure, browser():
        pytest.fail("startup should not complete")
    reported = str(failure.value) + caplog.text
    for value in (provider.state.issuer, "issuer.test", CLIENT_ID, CLIENT_ID.upper(), CLIENT_SECRET, str(env)):
        assert value not in reported


def test_pinned_oidc_requires_account_dependencies(env, provider, monkeypatch):
    _pin_registration(monkeypatch, provider)
    monkeypatch.setitem(sys.modules, "jobos.saas.oidc", None)
    with pytest.raises(RuntimeError, match="account dependencies"), browser():
        pytest.fail("pinned accounts must not fall back to guest mode")


def test_pinned_oidc_keeps_workspace_with_separate_public_origin(env, provider, monkeypatch):
    with browser() as original:
        assert sign_in(original, provider, "returning").headers["location"] == "/?signin=welcome"
        profile = {"base_version": 1, "display_name": "Returning"}
        assert write(original, "PUT", "/api/me/profile", json=profile).status_code == 200

    public = "https://public.example.test"
    monkeypatch.setenv("PUBLIC_BASE_URL", public)
    _pin_registration(monkeypatch, provider)
    with browser() as client:
        redirect = client.get(public + "/auth/login", follow_redirects=False)
        assert redirect.status_code == 302 and redirect.headers["location"] == ORIGIN + "/auth/login?next=%2F"
        assert "set-cookie" not in redirect.headers
        assert sign_in(client, provider, "returning").headers["location"] == "/?signin=ok"
        assert account(client)["profile"]["display_name"] == "Returning"
        assert client.get(public + "/api/me/scouts").status_code == 401


def test_missing_account_libraries_keep_accounts_disabled(env, monkeypatch, caplog):
    monkeypatch.setitem(sys.modules, "jwt", None)
    monkeypatch.delitem(sys.modules, "jobos.saas.oidc", raising=False)
    with caplog.at_level(logging.WARNING), TestClient(app, base_url=ORIGIN) as client:
        assert account(client)["enabled"] is False
        assert client.get("/auth/login", follow_redirects=False).status_code == 404
        assert client.get("/auth/callback?state=x&code=y", follow_redirects=False).status_code == 404
        assert client.get("/livez").status_code == 200
        assert client.get("/readyz").status_code == client.get("/healthz").status_code == 503
    assert "account dependencies are not installed" in caplog.text


def test_unreachable_provider_fails_closed(env, monkeypatch):
    monkeypatch.setenv("SAAS_OIDC_ISSUER", "http://127.0.0.1:9")
    with TestClient(app, base_url=ORIGIN) as client:
        response = client.get("/auth/login", follow_redirects=False)
        assert response.status_code == 303 and response.headers["location"] == "/?signin=unavailable"
        assert account(client)["authenticated"] is False


# ---------------------------------------------------------------- sign-in protocol


def test_sign_in_sets_host_only_secure_session_and_account(server, provider, caplog):
    with caplog.at_level(logging.DEBUG):
        done = sign_in(server, provider, "alice-subject")
    assert done.status_code == 303 and done.headers["location"] == "/?signin=welcome"
    cookie = [h for h in done.headers.get_list("set-cookie") if h.startswith(SESSION_COOKIE + "=")][0].lower()
    assert "httponly" in cookie and "secure" in cookie and "samesite=lax" in cookie and "path=/" in cookie
    assert "domain=" not in cookie
    me = account(server)
    assert me["enabled"] and me["authenticated"] and me["profile"]["onboarded"] is False
    assert me["profile"]["metrics_opt_in"] is False and me["counts"] == {"scouts": 0, "tracked": 0, "unread": 0}
    assert "alice-subject" not in json.dumps(me) and provider.state.issuer not in json.dumps(me)
    token = server.cookies.get(SESSION_COOKIE)
    assert token not in caplog.text and "alice-subject" not in caplog.text
    with RUNTIME.db.tx() as tx:
        stored = tx.one("SELECT token_hash FROM sessions")
    assert stored["token_hash"] != token and len(stored["token_hash"]) == 64
    again = sign_in(browser(), provider, "alice-subject")
    assert again.headers["location"] == "/?signin=ok"


def test_loopback_dev_origin_keeps_secure_host_only_cookies(env, provider, monkeypatch):
    local = "http://ghostless.localhost"
    provider.state.register("ghostless-local", CLIENT_SECRET, local + "/auth/callback")
    monkeypatch.setenv("SAAS_OIDC_CLIENT_ID", "ghostless-local")
    monkeypatch.setenv("SAAS_PUBLIC_ORIGIN", local)
    with TestClient(app, base_url=local) as client:
        assert RUNTIME.ready, RUNTIME.problems
        start = client.get("/auth/login", follow_redirects=False)
        assert parse_qs(urlsplit(start.headers["location"]).query)["redirect_uri"] == [local + "/auth/callback"]
        login_cookie = start.headers["set-cookie"]
        assert login_cookie.startswith("ghostless_login=")
        assert "secure" in login_cookie.lower() and "httponly" in login_cookie.lower()
        assert "domain=" not in login_cookie.lower()
        state = login_cookie.split(";")[0].split("=", 1)[1]
        with httpx.Client(trust_env=False) as idp:
            page = idp.get(start.headers["location"])
            ticket = re.search(r'name="ticket" value="([^"]+)"', page.text).group(1)
            approved = idp.post(provider.state.issuer + "/approve", data={"ticket": ticket, "sub": "loopback-dev"})
        callback = urlsplit(approved.headers["location"])
        assert f"{callback.scheme}://{callback.netloc}" == local
        # Browsers treat *.localhost as a secure context; Python's cookie jar does not, so send cookies explicitly.
        done = client.get(f"{callback.path}?{callback.query}", headers={"Cookie": f"ghostless_login={state}"},
                          follow_redirects=False)
        assert done.status_code == 303 and done.headers["location"] == "/?signin=welcome"
        session_cookie = [h for h in done.headers.get_list("set-cookie") if h.startswith("ghostless_session=")][0]
        low = session_cookie.lower()
        assert "secure" in low and "httponly" in low and "samesite=lax" in low and "domain=" not in low
        token = session_cookie.split(";")[0].split("=", 1)[1]
        me = client.get("/api/account", headers={"Cookie": f"ghostless_session={token}"}).json()
        assert me["authenticated"] is True


def test_state_must_be_bound_to_browser_and_single_use(server, provider):
    start = server.get("/auth/login", follow_redirects=False)
    state = parse_qs(urlsplit(start.headers["location"]).query)["state"][0]
    attacker = browser()
    assert attacker.get(f"/auth/callback?code=x&state={state}", follow_redirects=False).headers["location"] == "/?signin=failed"
    assert server.get("/auth/callback?code=x&state=forged", follow_redirects=False).headers["location"] == "/?signin=failed"
    done = sign_in(server, provider, "bob")
    assert done.headers["location"] == "/?signin=welcome"
    replay = server.get(f"/auth/callback?code=x&state={state}", follow_redirects=False)
    assert replay.headers["location"] in ("/?signin=failed", "/?signin=expired")
    assert account(attacker)["authenticated"] is False


@pytest.mark.parametrize("fault", ["nonce", "aud", "azp", "iss", "expired", "signature", "hs256", "discovery_issuer"])
def test_bad_id_tokens_are_rejected(server, provider, fault, caplog):
    provider.state.tamper.add(fault)
    RUNTIME.provider._metadata = None
    client = browser()
    if fault == "discovery_issuer":
        assert client.get("/auth/login", follow_redirects=False).headers["location"] == "/?signin=unavailable"
    else:
        with caplog.at_level(logging.WARNING):
            assert sign_in(client, provider, "mallory").headers["location"] == "/?signin=failed"
        assert "ID token" in caplog.text and "mallory" not in caplog.text
    assert account(client)["authenticated"] is False
    with RUNTIME.db.tx() as tx:
        assert tx.one("SELECT COUNT(*) AS n FROM accounts")["n"] == 0


def test_cancelled_sign_in(server, provider):
    assert sign_in(server, provider, "x", decision="deny").headers["location"] == "/?signin=cancelled"
    assert account(server)["authenticated"] is False


@pytest.mark.parametrize("destination", [
    "localhost/db", "127.0.0.1:5432/db", "[::1]/db", "db.example.test/db?sslmode=require",
    "db.example.test/db?sslmode=verify-ca", "db.example.test/db?sslmode=verify-full",
])
def test_account_config_secure_connections_and_redacted_repr(env, monkeypatch, destination):
    from jobos.saas import billing, config, email

    monkeypatch.setenv("SAAS_DATABASE_URL", f"postgresql://test:db-placeholder@{destination}")
    settings, problems = config.load()
    assert settings and not problems
    assert CLIENT_SECRET not in repr(settings) and "db-placeholder" not in repr(settings)
    assert settings.database_url not in repr(settings)
    payment = billing.Config(key="key-placeholder", webhook_secret="webhook-placeholder")
    delivery = email.Config("smtp", "service@example.test", key="smtp-placeholder")
    assert "placeholder" not in repr((payment, delivery))


def test_oidc_ignores_environment_proxies(server, provider, monkeypatch):
    for key in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy"):
        monkeypatch.setenv(key, "http://127.0.0.1:1")
    for key in ("NO_PROXY", "no_proxy"):
        monkeypatch.delenv(key, raising=False)
    assert sign_in(server, provider, "no-proxy").headers["location"] == "/?signin=welcome"
    assert account(server)["authenticated"] is True


# ---------------------------------------------------------------- authorization and isolation


def test_writes_require_same_origin_and_csrf(server, provider):
    sign_in(server, provider, "alice")
    body = {"required": "engineer"}
    assert server.post("/api/me/scouts", json=body).status_code == 403
    assert server.post("/api/me/scouts", json=body, headers={"Origin": ORIGIN}).status_code == 403
    csrf = account(server)["csrf_token"]
    assert server.post("/api/me/scouts", json=body, headers={"Origin": "https://evil.example", "X-CSRF-Token": csrf}).status_code == 403
    assert server.post("/api/me/scouts", json=body, headers={"Origin": ORIGIN, "X-CSRF-Token": csrf + "x"}).status_code == 403
    assert write(server, "POST", "/api/me/scouts", json=body).status_code == 201
    anonymous = browser()
    assert anonymous.get("/api/me/scouts").status_code == 401
    assert anonymous.post("/api/me/scouts", json=body, headers={"Origin": ORIGIN}).status_code == 401


def test_two_customers_have_separate_private_data(server, provider):
    alice, bob = server, browser()
    sign_in(alice, provider, "alice")
    sign_in(bob, provider, "bob")
    created = write(alice, "POST", "/api/me/scouts", json={"name": "Platform", "required": "engineer"}).json()["scout"]
    first = job_hashes(1)[0]
    assert write(alice, "PUT", f"/api/me/tracked/{first}", json={"status": "SAVED", "note": "Alice private note"}).status_code == 200
    assert bob.get("/api/me/scouts").json()["items"] == []
    assert bob.get("/api/me/tracked").json()["items"] == []
    assert "Alice private note" not in bob.get("/api/me/export").text
    sid = created["id"]
    assert write(bob, "PUT", f"/api/me/scouts/{sid}", json={"base_version": 1, "enabled": False}).status_code == 409
    assert write(bob, "DELETE", f"/api/me/scouts/{sid}").status_code == 404
    assert write(bob, "POST", f"/api/me/scouts/{sid}/check").status_code == 404
    assert bob.get(f"/api/me/scouts/{sid}/matches").status_code == 404
    assert write(bob, "DELETE", f"/api/me/tracked/{first}", params={"base_version": 1}).status_code == 409
    assert [s["id"] for s in alice.get("/api/me/scouts").json()["items"]] == [sid]
    assert alice.get("/api/me/tracked").json()["items"][0]["note"] == "Alice private note"


# ---------------------------------------------------------------- persistence and sync


def test_workspace_resumes_on_another_browser_and_after_restart(server, provider, env):
    sign_in(server, provider, "alice")
    write(server, "PUT", "/api/me/profile", json={"base_version": 1, "display_name": "Alice", "onboarded": True})
    write(server, "POST", "/api/me/scouts", json={"required": "engineer", "preferred": "remote", "excluded": "intern"})
    first = job_hashes(1)[0]
    write(server, "PUT", f"/api/me/tracked/{first}", json={"status": "APPLIED", "note": "Phone screen Tue"})
    token = server.cookies.get(SESSION_COOKIE)
    server.__exit__(None, None, None)  # Stop the app (lifespan shutdown) and start it again.
    with TestClient(app, base_url=ORIGIN) as restarted:
        assert restarted.get("/api/account", headers={"Cookie": f"{SESSION_COOKIE}={token}"}).json()["authenticated"]  # The original session survives a restart.
        laptop = browser()
        sign_in(laptop, provider, "alice")
        me = account(laptop)
        assert me["profile"]["display_name"] == "Alice" and me["profile"]["onboarded"] is True
        assert me["counts"]["scouts"] == 1 and me["counts"]["tracked"] == 1
        [saved] = laptop.get("/api/me/scouts").json()["items"]
        assert (saved["required"], saved["preferred"], saved["excluded"]) == ("engineer", "remote", "intern")
        assert laptop.get("/api/me/tracked").json()["items"][0]["note"] == "Phone screen Tue"


def test_sync_conflicts_return_current_server_copy(server, provider):
    phone, laptop = server, browser()
    sign_in(phone, provider, "alice")
    sign_in(laptop, provider, "alice")
    first = job_hashes(1)[0]
    role = write(phone, "PUT", f"/api/me/tracked/{first}", json={"status": "SAVED"}).json()["role"]
    assert write(laptop, "PUT", f"/api/me/tracked/{first}", json={"status": "SAVED"}).status_code == 409
    updated = write(laptop, "PUT", f"/api/me/tracked/{first}", json={"base_version": role["version"], "status": "APPLIED"})
    assert updated.json()["role"]["version"] == 2
    stale = write(phone, "PUT", f"/api/me/tracked/{first}", json={"base_version": 1, "status": "OFFER", "note": "x"})
    assert stale.status_code == 409 and stale.json()["current"]["status"] == "APPLIED"
    profile_conflict = write(phone, "PUT", "/api/me/profile", json={"base_version": 1, "display_name": "A"})
    assert profile_conflict.status_code == 200
    stale_profile = write(laptop, "PUT", "/api/me/profile", json={"base_version": 1, "display_name": "B"})
    assert stale_profile.status_code == 409 and stale_profile.json()["current"]["display_name"] == "A"
    gone = write(phone, "DELETE", f"/api/me/tracked/{first}", params={"base_version": 2})
    assert gone.status_code == 200
    assert write(laptop, "PUT", f"/api/me/tracked/{first}", json={"base_version": 2, "status": "OFFER"}).json()["current"] is None


def test_tracking_requires_a_real_indexed_role_and_validates_input(server, provider):
    sign_in(server, provider, "alice")
    assert write(server, "PUT", "/api/me/tracked/not-a-real-job", json={"status": "SAVED"}).status_code == 404
    first = job_hashes(1)[0]
    assert write(server, "PUT", f"/api/me/tracked/{first}", json={"status": "HIRED"}).status_code == 422
    assert write(server, "PUT", f"/api/me/tracked/{first}", json={"status": "SAVED", "note": "bad\x00"}).status_code == 422
    role = write(server, "PUT", f"/api/me/tracked/{first}", json={"status": "SAVED"}).json()["role"]
    conn = get_conn()
    listing = dict(conn.execute("SELECT company_name, title, url FROM jobs WHERE job_hash = ?", (first,)).fetchone())
    conn.close()
    assert {k: role[k] for k in listing} == listing
    assert write(server, "POST", "/api/me/scouts", json={"required": " , "}).status_code == 422
    assert write(server, "POST", "/api/me/scouts", json={"required": "a", "excluded": "a"}).status_code == 422
    assert write(server, "POST", "/api/me/scouts", json={"required": "a", "freshness": "bogus"}).status_code == 422
    for i in range(data.MAX_SCOUTS):
        assert write(server, "POST", "/api/me/scouts", json={"required": f"term{i}"}).status_code == 201
    assert write(server, "POST", "/api/me/scouts", json={"required": "one-more"}).status_code == 429


# ---------------------------------------------------------------- scout inbox


def test_inbox_baseline_new_matches_dedup_and_read_state(server, provider):
    sign_in(server, provider, "alice")
    enable_inbox(server)
    scout = write(server, "POST", "/api/me/scouts", json={"name": "Infra", "required": "engineer", "freshness": "all"}).json()["scout"]
    assert scout["baseline_done"] and scout["last_status"] in ("ok", "partial") and scout["last_match_count"] > 0
    assert server.get("/api/me/inbox").json() == {"items": [], "unread": 0, "total": 0}
    matches = server.get(f"/api/me/scouts/{scout['id']}/matches").json()
    assert matches["total"] == scout["last_match_count"] and matches["items"][0]["url"].startswith("https://")
    add_listing("new-role-1", "Staff Platform Engineer")
    run_checks()
    box = server.get("/api/me/inbox").json()
    assert box["unread"] == 1 and box["items"][0]["title"] == "Staff Platform Engineer"
    assert box["items"][0]["scout_name"] == "Infra" and box["items"][0]["evidence"]
    run_checks()
    assert server.get("/api/me/inbox").json()["total"] == 1
    write(server, "POST", "/api/me/scouts", json={"name": "Also", "required": "platform", "freshness": "all"})
    add_listing("new-role-2", "Senior Platform Engineer")
    run_checks()
    box = server.get("/api/me/inbox").json()
    assert box["total"] == 2 and sorted(i["job_hash"] for i in box["items"]) == ["new-role-1", "new-role-2"]
    item = box["items"][0]["id"]
    assert write(server, "POST", "/api/me/inbox/read", json={"ids": [item]}).json()["changed"] == 1
    assert server.get("/api/me/inbox").json()["unread"] == 1
    write(server, "POST", "/api/me/inbox/read", json={"all": True})
    assert account(server)["counts"]["unread"] == 0
    assert write(server, "DELETE", f"/api/me/inbox/{item}").status_code == 200
    assert server.get("/api/me/inbox").json()["total"] == 1


def test_inbox_skips_unverified_sources_until_they_recover(server, provider):
    sign_in(server, provider, "alice")
    enable_inbox(server)
    scout = write(server, "POST", "/api/me/scouts", json={"required": "engineer", "freshness": "all"}).json()["scout"]
    add_listing("flaky-role", "Flaky Source Engineer", company="Confluent")
    set_company_health("Confluent", False)
    run_checks()
    assert server.get("/api/me/inbox").json()["total"] == 0
    [checked] = server.get("/api/me/scouts").json()["items"]
    assert checked["last_status"] == "partial" and "skipped" in checked["last_detail"]
    set_company_health("Confluent", True)
    run_checks()
    titles = [i["title"] for i in server.get("/api/me/inbox").json()["items"]]
    assert titles == ["Flaky Source Engineer"]
    assert scout["id"] == checked["id"]


def test_inbox_waits_without_advancing_when_index_is_empty(server, provider):
    sign_in(server, provider, "alice")
    enable_inbox(server)
    conn = get_conn()
    conn.execute("UPDATE companies SET health_ok = 0")
    conn.commit()
    conn.close()
    scout = write(server, "POST", "/api/me/scouts", json={"required": "engineer", "freshness": "all"}).json()["scout"]
    assert scout["last_status"] == "waiting" and not scout["baseline_done"]
    assert run_checks()["skipped_index"] == 1
    conn = get_conn()
    conn.execute("UPDATE companies SET health_ok = 1")
    conn.commit()
    conn.close()
    assert write(server, "POST", f"/api/me/scouts/{scout['id']}/check").json()["scout"]["baseline_done"] is True
    assert server.get("/api/me/inbox").json()["total"] == 0
    assert write(server, "POST", f"/api/me/scouts/{scout['id']}/check").status_code == 429


def test_paused_scouts_and_paused_inbox_are_not_checked(server, provider):
    sign_in(server, provider, "alice")
    enable_inbox(server)
    scout = write(server, "POST", "/api/me/scouts", json={"required": "engineer", "freshness": "all"}).json()["scout"]
    paused = write(server, "PUT", f"/api/me/scouts/{scout['id']}", json={"base_version": scout["version"], "enabled": False})
    assert paused.json()["scout"]["enabled"] is False
    add_listing("while-paused", "Paused Engineer")
    run_checks()
    assert server.get("/api/me/inbox").json()["total"] == 0
    resumed = write(server, "PUT", f"/api/me/scouts/{scout['id']}", json={"base_version": scout["version"] + 1, "enabled": True})
    profile = account(server)["profile"]
    write(server, "PUT", "/api/me/profile", json={"base_version": profile["version"], "inbox_enabled": False})
    run_checks()
    assert server.get("/api/me/inbox").json()["total"] == 0
    write(server, "PUT", "/api/me/profile", json={"base_version": profile["version"] + 1, "inbox_enabled": True})
    run_checks()
    assert [i["title"] for i in server.get("/api/me/inbox").json()["items"]] == ["Paused Engineer"]
    changed = write(server, "PUT", f"/api/me/scouts/{scout['id']}",
                    json={"base_version": resumed.json()["scout"]["version"], "required": "senior"})
    assert changed.json()["scout"]["baseline_done"] is True and changed.json()["scout"]["required"] == "senior"


def test_background_checks_default_on_and_can_be_disabled_before_saving(server, provider):
    sign_in(server, provider, "alice")
    profile = account(server)["profile"]
    assert profile["inbox_enabled"] and not profile["email_alerts_enabled"] and not profile["metrics_opt_in"]
    write(server, "PUT", "/api/me/profile", json={"base_version": profile["version"], "inbox_enabled": False})
    assert account(server)["profile"]["inbox_enabled"] is False
    scout = write(server, "POST", "/api/me/scouts", json={"required": "engineer", "freshness": "all"}).json()["scout"]
    assert not scout["baseline_done"] and scout["last_status"] == "pending" and scout["last_checked_at"] is None
    add_listing("before-opt-in", "Opt-in Engineer")
    assert run_checks()["checked"] == 0
    refused = write(server, "POST", f"/api/me/scouts/{scout['id']}/check")
    assert refused.status_code == 409 and "Turn on background checks" in refused.json()["detail"]
    paused = write(server, "PUT", f"/api/me/scouts/{scout['id']}", json={"base_version": scout["version"], "enabled": False})
    refused = write(server, "POST", f"/api/me/scouts/{scout['id']}/check")
    assert refused.status_code == 409 and "This scout is paused" in refused.json()["detail"]
    write(server, "PUT", f"/api/me/scouts/{scout['id']}", json={"base_version": paused.json()["scout"]["version"], "enabled": True})
    enable_inbox(server)
    checked = write(server, "POST", f"/api/me/scouts/{scout['id']}/check").json()["scout"]
    assert checked["baseline_done"] is True
    assert server.get("/api/me/inbox").json()["total"] == 0, "the opt-in check sets a baseline, it does not notify"


def test_existing_accounts_keep_their_inbox_choice(server, provider):
    sign_in(server, provider, "alice")
    with RUNTIME.db.tx() as tx:  # An account created by the earlier build, where checks defaulted to on.
        tx.run("UPDATE profiles SET inbox_enabled = 1")
    laptop = browser()
    sign_in(laptop, provider, "alice")
    assert account(laptop)["profile"]["inbox_enabled"] is True
    profile = account(laptop)["profile"]
    write(laptop, "PUT", "/api/me/profile", json={"base_version": profile["version"], "inbox_enabled": False})
    sign_in(browser(), provider, "alice")
    assert account(server)["profile"]["inbox_enabled"] is False


@pytest.mark.parametrize("change", ["pause_scout", "edit_criteria", "pause_inbox"])
def test_failed_check_does_not_stamp_error_on_changed_scout(server, provider, monkeypatch, change):
    sign_in(server, provider, "alice")
    enable_inbox(server)
    scout = write(server, "POST", "/api/me/scouts", json={"required": "engineer", "freshness": "all"}).json()["scout"]
    with RUNTIME.db.tx() as tx:
        tx.run("UPDATE scouts SET last_checked_at = NULL")
    account_id = data.load_session(RUNTIME.db, server.cookies.get(SESSION_COOKIE))["account_id"]

    def change_then_fail(*args, **kwargs):
        if change == "pause_scout":
            data.update_scout(RUNTIME.db, account_id, scout["id"], scout["version"], {"enabled": False})
        elif change == "edit_criteria":
            data.update_scout(RUNTIME.db, account_id, scout["id"], scout["version"], {"required": "senior"})
        else:
            version = data.account_summary(RUNTIME.db, account_id)["profile"]["version"]
            data.update_profile(RUNTIME.db, account_id, version, {"inbox_enabled": False})
        raise RuntimeError("boom")

    monkeypatch.setattr(inbox, "check_scout", change_then_fail)
    assert run_checks()["failed"] == 1
    [current] = server.get("/api/me/scouts").json()["items"]
    assert current["last_status"] != "error" and "failed" not in current["last_detail"]


def test_failure_to_record_a_failed_check_is_logged_not_raised(server, provider, monkeypatch, caplog):
    sign_in(server, provider, "alice")
    enable_inbox(server)
    write(server, "POST", "/api/me/scouts", json={"required": "engineer", "freshness": "all"})
    with RUNTIME.db.tx() as tx:
        tx.run("UPDATE scouts SET last_checked_at = NULL")
    monkeypatch.setattr(inbox, "check_scout", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("boom")))
    monkeypatch.setattr(inbox, "_still_checkable", lambda *a, **k: (_ for _ in ()).throw(OSError("db down")))
    with caplog.at_level(logging.WARNING, logger="jobos.saas.inbox"):
        assert run_checks()["failed"] == 1
    assert "Could not record a failed scout check (OSError)" in caplog.text
    assert "db down" not in caplog.text


def test_failed_check_keeps_seen_state_and_reports_error(server, provider, monkeypatch):
    sign_in(server, provider, "alice")
    enable_inbox(server)
    write(server, "POST", "/api/me/scouts", json={"required": "engineer", "freshness": "all"})
    add_listing("after-failure", "Recovered Engineer")
    original = inbox.check_scout
    monkeypatch.setattr(inbox, "check_scout", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("boom")))
    assert run_checks()["failed"] == 1
    [failed] = server.get("/api/me/scouts").json()["items"]
    assert failed["last_status"] == "error"
    monkeypatch.setattr(inbox, "check_scout", original)
    run_checks()
    assert [i["title"] for i in server.get("/api/me/inbox").json()["items"]] == ["Recovered Engineer"]


def _seen(scout_id: str) -> dict[str, str]:
    with RUNTIME.db.tx() as tx:
        rows = tx.all("SELECT job_hash, seen_at FROM scout_seen WHERE scout_id = ?", (scout_id,))
    return {r["job_hash"]: r["seen_at"] for r in rows}


@pytest.mark.parametrize("change", ["pause_scout", "pause_inbox", "edit_criteria", "delete_scout"])
def test_in_flight_check_does_not_write_after_pause_edit_or_delete(server, provider, monkeypatch, change):
    sign_in(server, provider, "alice")
    enable_inbox(server)
    created = write(server, "POST", "/api/me/scouts", json={"required": "engineer", "freshness": "all"}).json()
    run_checks()
    [baseline] = server.get("/api/me/scouts").json()["items"]
    seen_before = _seen(baseline["id"])
    add_listing("in-flight", "In-flight Engineer")
    account_id = data.load_session(RUNTIME.db, server.cookies.get(SESSION_COOKIE))["account_id"]
    original = inbox.scout.match_snapshot

    def change_while_matching(*args, **kwargs):
        result = original(*args, **kwargs)
        if change == "pause_scout":
            data.update_scout(RUNTIME.db, account_id, baseline["id"], baseline["version"], {"enabled": False})
        elif change == "pause_inbox":
            version = data.account_summary(RUNTIME.db, account_id)["profile"]["version"]
            data.update_profile(RUNTIME.db, account_id, version, {"inbox_enabled": False})
        elif change == "edit_criteria":
            data.update_scout(RUNTIME.db, account_id, baseline["id"], baseline["version"], {"required": "senior"})
        else:
            data.delete_scout(RUNTIME.db, account_id, baseline["id"])
        return result

    monkeypatch.setattr(inbox.scout, "match_snapshot", change_while_matching)
    outcome = inbox.check_scout(RUNTIME.db, account_id, created["scout"]["id"], inbox.read_index_snapshot())
    monkeypatch.setattr(inbox.scout, "match_snapshot", original)
    assert server.get("/api/me/inbox").json()["total"] == 0
    if change == "delete_scout":
        assert outcome is None
        return
    assert "in-flight" not in _seen(baseline["id"])
    assert outcome["last_checked_at"] == baseline["last_checked_at"]
    if change == "edit_criteria":
        assert outcome["baseline_done"] is False and outcome["last_status"] == "pending"
        assert _seen(baseline["id"]) == {}
    else:
        assert _seen(baseline["id"]) == seen_before
        refused = write(server, "POST", f"/api/me/scouts/{baseline['id']}/check")
        assert refused.status_code == 409 and "paused" in refused.json()["detail"]


def test_seen_markers_stay_for_current_listings_and_expire_only_when_gone(server, provider):
    sign_in(server, provider, "alice")
    enable_inbox(server)
    scout_id = write(server, "POST", "/api/me/scouts", json={"required": "engineer", "freshness": "all"}).json()["scout"]["id"]
    run_checks()
    seen = _seen(scout_id)
    current = sorted(seen)[0]
    ancient, recent = "2000-01-01T00:00:00.000000Z", inbox.iso_now()
    with RUNTIME.db.tx() as tx:
        tx.run("UPDATE scout_seen SET seen_at = ? WHERE scout_id = ? AND job_hash = ?", (ancient, scout_id, current))
        tx.run("INSERT INTO scout_seen (scout_id, job_hash, seen_at) VALUES (?, ?, ?)", (scout_id, "gone-old", ancient))
        tx.run("INSERT INTO scout_seen (scout_id, job_hash, seen_at) VALUES (?, ?, ?)", (scout_id, "gone-new", recent))
    run_checks()
    after = _seen(scout_id)
    assert after[current] > ancient, "a still-indexed listing keeps its seen marker"
    assert "gone-old" not in after and "gone-new" in after
    assert server.get("/api/me/inbox").json()["total"] == 0, "current listings are not re-announced as new"


def test_long_compact_criteria_round_trip_and_check(server, provider):
    sign_in(server, provider, "alice")
    enable_inbox(server)
    phrases = [a + b for a in "abcdefghijklmnopqrstuvwxyz" for b in "xy"][:53]
    compact = ",".join(phrases)
    assert len(compact) <= 160 < len(", ".join(phrases))
    created = write(server, "POST", "/api/me/scouts", json={"required": compact, "freshness": "all"})
    assert created.status_code == 201, created.text
    scout = created.json()["scout"]
    assert scout["required"] == compact
    run_checks()
    [checked] = server.get("/api/me/scouts").json()["items"]
    assert checked["last_status"] in ("ok", "partial"), checked["last_detail"]
    renamed = write(server, "PUT", f"/api/me/scouts/{scout['id']}", json={"base_version": checked["version"], "name": "Long"})
    assert renamed.status_code == 200 and renamed.json()["scout"]["required"] == compact
    shorter = write(server, "POST", "/api/me/scouts", json={"required": ", ".join(reversed(phrases[:5]))})
    assert shorter.status_code == 201
    again = write(server, "POST", "/api/me/scouts", json={"required": ",".join(phrases[:5])})
    assert again.status_code == 422 and "already saved" in again.json()["detail"]
    # Rows saved by the earlier build used ", " and must keep working and normalize on the next edit.
    with RUNTIME.db.tx() as tx:
        tx.run("UPDATE scouts SET required_terms = ? WHERE id = ?", (", ".join(phrases), scout["id"]))
    current = renamed.json()["scout"]
    resaved = write(server, "PUT", f"/api/me/scouts/{scout['id']}", json={"base_version": current["version"], "name": "Again"})
    assert resaved.status_code == 200 and resaved.json()["scout"]["required"] == compact
    assert resaved.json()["scout"]["baseline_done"] is True


# ---------------------------------------------------------------- logout, export, deletion, metrics, feedback


def test_logout_revokes_server_session(server, provider):
    sign_in(server, provider, "alice")
    token = server.cookies.get(SESSION_COOKIE)
    stolen = {"Cookie": f"{SESSION_COOKIE}={token}"}
    assert browser().get("/api/account", headers=stolen).json()["authenticated"] is True
    assert server.post("/auth/logout", headers={"Origin": ORIGIN}).status_code == 403
    assert write(server, "POST", "/auth/logout").json() == {"ok": True, "authenticated": False}
    assert account(server)["authenticated"] is False
    assert browser().get("/api/account", headers=stolen).json()["authenticated"] is False
    assert browser().get("/api/me/scouts", headers=stolen).status_code == 401


def test_export_and_confirmed_deletion(server, provider):
    alice, bob = server, browser()
    sign_in(alice, provider, "alice")
    sign_in(bob, provider, "bob")
    write(alice, "POST", "/api/me/scouts", json={"required": "engineer"})
    write(alice, "PUT", f"/api/me/tracked/{job_hashes(1)[0]}", json={"status": "SAVED", "note": "mine"})
    write(alice, "POST", "/api/me/feedback", json={"kind": "idea", "message": "Love the inbox"})
    write(bob, "POST", "/api/me/scouts", json={"required": "designer"})
    exported = alice.get("/api/me/export")
    assert exported.headers["content-disposition"].startswith("attachment")
    payload = exported.json()
    assert payload["scouts"][0]["required"] == "engineer" and payload["tracked_roles"][0]["note"] == "mine"
    assert payload["feedback"][0]["message"] == "Love the inbox"
    assert "token" not in exported.text and "csrf" not in exported.text and "alice" not in exported.text
    assert write(alice, "POST", "/api/me/delete", json={"confirm": "yes"}).status_code == 422
    deleted = write(alice, "POST", "/api/me/delete", json={"confirm": "Delete my Ghostless data"})
    assert deleted.json()["deleted"] is True and account(alice)["authenticated"] is False
    with RUNTIME.db.tx() as tx:
        for table in ("accounts", "sessions", "profiles", "scouts", "tracked_roles", "feedback"):
            assert tx.one(f"SELECT COUNT(*) AS n FROM {table}")["n"] == (1 if table != "tracked_roles" and table != "feedback" else 0), table
    assert [s["required"] for s in bob.get("/api/me/scouts").json()["items"]] == ["designer"]
    sign_in(alice, provider, "alice")
    fresh = account(alice)
    assert fresh["counts"] == {"scouts": 0, "tracked": 0, "unread": 0} and fresh["profile"]["onboarded"] is False


def test_metrics_are_opt_in_aggregate_and_forgotten_on_opt_out(server, provider):
    sign_in(server, provider, "alice")
    write(server, "POST", "/api/me/scouts", json={"required": "engineer"})
    assert data.metrics_report(RUNTIME.db)["active_accounts_last_7_days"] == 0
    write(server, "PUT", "/api/me/profile", json={"base_version": 1, "metrics_opt_in": True})
    write(server, "POST", "/api/me/scouts", json={"required": "designer"})
    write(server, "PUT", f"/api/me/tracked/{job_hashes(1)[0]}", json={"status": "SAVED"})
    report = data.metrics_report(RUNTIME.db)
    assert report["active_accounts_last_7_days"] == 1 and report["metrics_opted_in_accounts"] == 1
    assert report["actions"] == {"role_tracked": 1, "scout_saved": 1}
    assert "designer" not in json.dumps(report) and "engineer" not in json.dumps(report)
    write(server, "PUT", "/api/me/profile", json={"base_version": 2, "metrics_opt_in": False})
    assert data.metrics_report(RUNTIME.db)["active_accounts_last_7_days"] == 0


def test_feedback_validation_and_daily_limit(server, provider):
    sign_in(server, provider, "alice")
    assert write(server, "POST", "/api/me/feedback", json={"kind": "rant", "message": "x"}).status_code == 422
    assert write(server, "POST", "/api/me/feedback", json={"kind": "idea", "message": "   "}).status_code == 422
    for _ in range(data.FEEDBACK_PER_DAY):
        assert write(server, "POST", "/api/me/feedback", json={"kind": "problem", "message": "Bug"}).status_code == 201
    assert write(server, "POST", "/api/me/feedback", json={"kind": "idea", "message": "More"}).status_code == 429
    assert data.list_feedback(RUNTIME.db, 1)[0]["message"] == "Bug"


def test_accounts_report_cli_prints_aggregates_and_feedback(server, provider, monkeypatch, capsys):
    from jobos import cli

    sign_in(server, provider, "alice")
    write(server, "POST", "/api/me/feedback", json={"kind": "idea", "message": "Weekly digest please"})
    monkeypatch.setattr(Database, "migrate", lambda self: pytest.fail("report must not migrate the database"))
    monkeypatch.setattr("sys.argv", ["ghostless", "accounts-report", "--days", "7", "--feedback", "5"])
    cli.main()
    report = json.loads(capsys.readouterr().out)
    assert report["accounts"] == 1 and report["window_days"] == 7
    assert [f["message"] for f in report["recent_feedback"]] == ["Weekly digest please"]
    assert "alice" not in json.dumps(report)
    monkeypatch.setenv("SAAS_DATABASE_URL", "")
    with pytest.raises(SystemExit):
        cli.main()


def test_accounts_report_never_creates_missing_database(tmp_path, monkeypatch, capsys):
    from jobos import cli

    path = tmp_path / "uninitialized" / "accounts.db"
    monkeypatch.setenv("SAAS_DATABASE_URL", "sqlite:///" + str(path))
    with pytest.raises(SystemExit, match="1"):
        cli._accounts_report(7, 0)
    assert "cannot read the account database" in capsys.readouterr().err
    assert not path.parent.exists()


def test_expired_and_idle_sessions_are_rejected(server, provider):
    sign_in(server, provider, "alice")
    with RUNTIME.db.tx() as tx:
        tx.run("UPDATE sessions SET last_seen_at = '2000-01-01T00:00:00.000000Z'")
    assert account(server)["authenticated"] is False
    sign_in(server, provider, "alice")
    with RUNTIME.db.tx() as tx:
        tx.run("UPDATE sessions SET expires_at = '2000-01-01T00:00:00.000000Z'")
    assert server.get("/api/me/scouts").status_code == 401


# ---------------------------------------------------------------- storage contract (SQLite always; Postgres opt-in)


@pytest.fixture()
def db(empty_db):
    empty_db.migrate()
    return empty_db


def test_upgrade_real_v1_database_preserves_existing_preferences(empty_db, monkeypatch):
    from jobos.saas import storage

    with monkeypatch.context() as legacy:
        legacy.setattr(storage, "SCHEMA_VERSION", 1)
        assert empty_db.migrate() == 1
        aid = data.sign_in(empty_db, "https://idp", "legacy")["account_id"]
        with empty_db.tx() as tx:
            tx.run("UPDATE profiles SET display_name = 'Legacy', inbox_enabled = 1 WHERE account_id = ?", (aid,))
    assert empty_db.migrate() == empty_db.migrate() == 7
    summary = data.account_summary(empty_db, aid)
    assert summary["profile"]["display_name"] == "Legacy" and summary["profile"]["inbox_enabled"]
    assert not summary["profile"]["email_alerts_enabled"] and summary["profile"]["notification_email"] == ""
    assert summary["limits"] == {"scouts": 10, "tracked": 500}
    with empty_db.tx() as tx:
        assert tx.all("SELECT * FROM subscriptions") == tx.all("SELECT * FROM billing_events") == []


def test_storage_migrations_are_idempotent_and_scope_by_product(db):
    assert db.migrate() == db.migrate() == 7
    a = data.sign_in(db, "https://idp", "same-subject")
    b = data.sign_in(db, "https://other-idp", "same-subject")
    assert a["account_id"] != b["account_id"] and a["created"] and b["created"]
    assert data.sign_in(db, "https://idp", "same-subject")["account_id"] == a["account_id"]
    data.save_login_state(db, "s1", "n1", "v1")
    assert data.consume_login_state(db, "s1") == {"nonce": "n1", "code_verifier": "v1"}
    assert data.consume_login_state(db, "s1") is None
    scout = data.create_scout(db, a["account_id"], {"required": "engineer", "freshness": "all"})
    snapshot = inbox.read_index_snapshot() if os.environ.get("JOBOS_DB_PATH") else {"total": 0, "items": []}
    assert inbox.check_scout(db, a["account_id"], scout["id"], snapshot)["id"] == scout["id"]
    data.delete_account(db, a["account_id"])
    with db.tx() as tx:
        assert tx.one("SELECT COUNT(*) AS n FROM scouts")["n"] == 0
        assert tx.one("SELECT COUNT(*) AS n FROM accounts")["n"] == 1


def test_upgrade_real_v2_database_to_v7(empty_db, monkeypatch):
    from jobos.saas import storage

    with monkeypatch.context() as old:
        old.setattr(storage, "SCHEMA_VERSION", 2)
        assert empty_db.migrate() == 2
        aid = data.sign_in(empty_db, "https://idp", "existing")["account_id"]
        with empty_db.tx() as tx:
            tx.run("UPDATE profiles SET notification_email='customer@example.test', email_alerts_enabled=1")
    assert empty_db.migrate() == empty_db.migrate() == 7
    profile = data.account_summary(empty_db, aid)["profile"]
    assert profile["notification_email"] == "customer@example.test" and not profile["notification_email_verified_at"]
    with empty_db.read_tx() as tx:
        assert tx.one("SELECT ? AS value, '100%' AS label", (5,)) == {"value": 5, "label": "100%"}
        names = {row["name"] for row in tx.all(
            "SELECT indexname AS name FROM pg_indexes WHERE schemaname=current_schema()" if empty_db.postgres
            else "SELECT name FROM sqlite_master WHERE type='index'"
        )}
    assert {"inbox_scout_idx", "inbox_account_created_id_idx", "inbox_account_unread_idx",
            "sessions_expires_idx", "sessions_last_seen_idx", "login_states_expires_idx",
            "scouts_account_rank_idx", "scouts_due_nulls_first_idx", "profiles_inbox_enabled_idx",
            "tracked_roles_account_updated_idx", "feedback_account_created_idx", "feedback_created_idx",
            "activity_days_day_account_idx", "billing_events_received_idx"} <= names


@pytest.mark.parametrize("next_path", ["/pricing", "/?workspace=scouts", "/companies/stripe", "/jobs/europe",
                                       "/?company=Stripe&q=data+engineer&loc=india", "/?q=hello&next=//outside.test",
                                       "//outside.test", "/%2foutside.test", "/jobs/abc", "/\\outside.test"])
def test_login_continuation_and_long_code(server, monkeypatch, next_path):
    async def exchange(*, code, **kwargs):
        assert len(code) == 3000
        return {"iss": "https://idp.test", "sub": "long-code"}

    monkeypatch.setattr(RUNTIME.provider, "exchange_code", exchange)
    res = server.get("/auth/login", params={"next": next_path}, follow_redirects=False)
    state = parse_qs(urlsplit(res.headers["location"]).query)["state"][0]
    callback = server.get("/auth/callback", params={"state": state, "code": "a"*3000, "next": "//wrong.test"},
                          follow_redirects=False)
    expected = {"/pricing": "/pricing", "/?workspace=scouts": "/?workspace=scouts&signin=welcome",
                "/?company=Stripe&q=data+engineer&loc=india": "/?company=Stripe&q=data+engineer&loc=india&signin=welcome",
                "/companies/stripe": "/companies/stripe", "/jobs/europe": "/jobs/europe"}
    assert callback.headers["location"] == expected.get(next_path, "/?signin=welcome")


@pytest.mark.parametrize("header", ["host", "x-forwarded-host"])
def test_login_canonicalizes_host_before_creating_state(server, header, monkeypatch):
    monkeypatch.setenv("PUBLIC_BASE_URL", "https://other.example")
    res = server.get("/auth/login", headers={header: "other.example"}, params={"next": "/?company=Stripe&loc=us"},
                     follow_redirects=False)
    url = urlsplit(res.headers["location"])
    assert res.status_code == 302 and f"{url.scheme}://{url.netloc}{url.path}" == ORIGIN + "/auth/login"
    assert parse_qs(url.query) == {"next": ["/?company=Stripe&loc=us"]}
    assert "set-cookie" not in res.headers
    with RUNTIME.db.read_tx() as tx:
        assert not tx.all("SELECT * FROM login_states")


def test_retired_host_does_not_offer_an_unusable_workspace(env, provider, monkeypatch):
    with browser() as old:
        sign_in(old, provider, "moved")
        prior = account(old)
        cookies = old.cookies
    new_origin = "https://jobs.example.test"
    monkeypatch.setenv("PUBLIC_BASE_URL", new_origin)
    monkeypatch.setenv("SAAS_PUBLIC_ORIGIN", new_origin)
    with browser() as client:
        client.cookies.update(cookies)
        assert client.get("/api/me/export").status_code == 401
        stale = client.post("/auth/logout", headers={"Origin": ORIGIN, "X-CSRF-Token": prior["csrf_token"]})
        assert stale.status_code == 403 and stale.json()["account_origin_changed"]
        info = account(client)
        assert info["enabled"] and not info["authenticated"] and info["account_origin_changed"]
        assert not {"profile", "counts", "csrf_token"} & info.keys()
        assert not client.cookies.get(SESSION_COOKIE)
        redirect = client.get("/auth/login", follow_redirects=False)
        assert redirect.headers["location"] == new_origin + "/auth/login?next=%2F"
        assert "set-cookie" not in redirect.headers
        assert not client.get(new_origin + "/api/account").json()["authenticated"]


@pytest.mark.parametrize("verified", [True, False])
def test_only_verified_oidc_email_prefills_once(server, provider, verified):
    provider.state.tamper.add("email")
    if verified:
        provider.state.tamper.add("verified")
    sign_in(server, provider, "email-user")
    profile = account(server)["profile"]
    assert profile["notification_email"] == ("first@example.test" if verified else "")
    assert bool(profile["notification_email_verified_at"]) is verified
    assert not profile["email_alerts_enabled"]
    write(server, "PUT", "/api/me/profile", json={"base_version": profile["version"], "notification_email": ""})
    sign_in(server, provider, "email-user")
    assert account(server)["profile"]["notification_email"] == ""


def test_auth_throttle_and_no_login_states_on_failed_discovery(server, monkeypatch):
    from jobos.saas.oidc import OidcError

    async def unavailable(**kwargs):
        raise OidcError("issuer unavailable")

    monkeypatch.setattr(RUNTIME.provider, "authorization_url", unavailable)
    for _ in range(15):
        res = server.get("/auth/login", follow_redirects=False)
        assert res.headers["location"] == "/?signin=unavailable"
    assert server.get("/auth/login", headers={"X-Forwarded-For": "different"}).status_code == 429
    with RUNTIME.db.read_tx() as tx:
        assert tx.one("SELECT COUNT(*) AS n FROM login_states")["n"] == 0


def test_body_size_limit_export_throttle_and_disappearing_account(server, provider, monkeypatch):
    sign_in(server, provider, "limits")
    assert write(server, "POST", "/api/me/feedback", content=b"x"*65537).status_code == 413
    assert server.get("/api/me/export").status_code == 200
    monkeypatch.setattr(data, "export_account", lambda *args: (_ for _ in ()).throw(data.NotFound("profile")))
    assert server.get("/api/me/export").status_code == 404
    assert server.get("/api/me/export").status_code == 429
    monkeypatch.setattr(data, "account_summary", lambda *args: (_ for _ in ()).throw(data.NotFound("profile")))
    assert server.get("/api/account").status_code == 401


def test_account_routes_pool_and_atomic_manual_checks(env, db, provider, monkeypatch):
    from jobos import inventory
    from jobos.saas import routes

    monkeypatch.setenv("SAAS_DATABASE_URL", db._url)
    with browser() as signed:
        sign_in(signed, provider, "pool")
        write(signed, "PUT", "/api/me/profile", json={"base_version": 1, "inbox_enabled": False})
        original = routes._check_now
        with monkeypatch.context() as disabled:
            disabled.setattr(routes, "_check_now", lambda *a, **kw: pytest.fail("inbox is disabled"))
            created = write(signed, "POST", "/api/me/scouts", json={"required": "engineer"}).json()["scout"]
        enable_inbox(signed)
        me = account(signed)
        url = f"/api/me/scouts/{created['id']}/check"
        headers = {"Origin": ORIGIN, "X-CSRF-Token": me["csrf_token"]}
        with ExitStack() as held:
            if db.postgres:
                lease = held.enter_context(inventory._claim(RUNTIME.db))
                assert lease is not None
                lease.check()
            assert _race(30, lambda i: signed.get("/api/account" if i % 2 else "/api/me/scouts").status_code) == [200]*30
            if db.postgres:
                lease.check()
                assert RUNTIME.db.pool.get_stats()["pool_size"] <= 4
        barrier = threading.Barrier(3)

        def overlap(*args, **kwargs):
            barrier.wait(timeout=10)
            return original(*args, **kwargs)

        monkeypatch.setattr(routes, "_check_now", overlap)
        results = _race(3, lambda i: signed.post(url, headers=headers).status_code)
        assert sorted(results) == [200, 429, 429], results
        with RUNTIME.db.tx() as tx:
            tx.run("UPDATE scouts SET last_checked_at=NULL")
        monkeypatch.setattr(routes, "_check_now", lambda *a, **kw: None)
        assert signed.post(url, headers=headers).status_code == 404
        monkeypatch.setattr(inbox, "read_index_snapshot", lambda: (_ for _ in ()).throw(OSError()))
        assert signed.get(url.replace("/check", "/matches")).status_code == 503
        pool = RUNTIME.db.pool
    assert not pool or pool.closed


def test_shared_pool_saturation_and_session_lock_cleanup(env, empty_db, monkeypatch):
    from jobos import analytics, history

    monkeypatch.setenv("SAAS_DATABASE_URL", empty_db._url)
    with browser() as client:
        db = RUNTIME.db
        assert RUNTIME.ready and history.get_history_db() is db and analytics.buffer.db is db
        if db.postgres:
            pool = db.pool
            assert pool.max_size == 4
            with ExitStack() as held:
                # Pin three readers, then force the next checkout onto the former leader session.
                for _ in range(3):
                    held.enter_context(db.read_tx())
                with pytest.raises(asyncio.CancelledError), pool.connection() as lease:
                    lease.autocommit = True
                    pid = lease.info.backend_pid
                    assert lease.execute("SELECT pg_try_advisory_lock(1234567) AS ok").fetchone()["ok"]
                    client.cookies.set(SESSION_COOKIE, "synthetic")
                    response = client.get("/api/account")
                    assert response.status_code == 503 and response.headers["retry-after"] == "1"
                    assert response.headers["cache-control"] == "no-store" and "pool" not in response.text
                    assert client.get("/api/jobs").status_code == 200
                    raise asyncio.CancelledError
                with pool.connection() as reused:
                    assert reused.info.backend_pid == pid and not reused.autocommit
                    assert not reused.execute("SELECT 1 FROM pg_locks WHERE locktype='advisory' AND pid=pg_backend_pid()").fetchone()
                    assert reused.execute("SELECT pg_try_advisory_lock(1234567) AS ok").fetchone()["ok"]

                    def fail_reset(*args, **kwargs):
                        raise OSError("synthetic reset failure")

                    monkeypatch.setattr(reused, "execute", fail_reset)
                with pool.connection(timeout=5) as replacement:
                    assert reused.closed and replacement.info.backend_pid != pid
                    assert replacement.execute("SELECT pg_try_advisory_lock(1234567) AS ok").fetchone()["ok"]
            assert client.get("/api/account").json()["authenticated"] is False
        else:
            assert db.pool is None and client.get("/api/account").json()["enabled"]
    assert history.get_history_db() is None and analytics.buffer.db is None and not RUNTIME.ready
    assert db.pool is None or db.pool.closed


def test_history_pool_closes_on_startup_failure(live_env, empty_db, monkeypatch):
    from jobos import history, seo

    monkeypatch.setenv("GHOSTLESS_HISTORY_DATABASE_URL", empty_db._url)
    opened = []

    def fail_snapshot():
        opened.append(history.get_history_db())
        raise RuntimeError("synthetic snapshot failure")

    monkeypatch.setattr(seo, "rebuild_seo_snapshot", fail_snapshot)
    with pytest.raises(RuntimeError, match="synthetic snapshot failure"), browser():
        pytest.fail("startup should not complete")
    [db] = opened
    assert db is not None and history.get_history_db() is None
    if db.postgres:
        assert db.pool.max_size == 4 and db.pool.closed


def test_saved_scout_checks_older_than_browser_window(server, provider):
    sign_in(server, provider, "complete")
    enable_inbox(server)
    with get_conn() as conn:
        conn.executemany("INSERT INTO jobs(job_hash,company_name,tier,title,url,first_seen_at,last_seen_at)"
                         " VALUES (?, 'Stripe','Test','Engineer',?, '2025-01-01T00:00:00Z','2025-01-01T00:00:00Z')",
                         [(str(i), f"https://example.test/{i}") for i in range(1005)])
    conn.close()
    scout = write(server, "POST", "/api/me/scouts", json={"required": "rareword", "freshness": "all"}).json()["scout"]
    add_listing("old-rare", "Rareword Engineer")
    with get_conn() as conn:
        conn.execute("UPDATE jobs SET first_seen_at='2020-01-01T00:00:00Z' WHERE job_hash='old-rare'")
    conn.close()
    public = server.get("/api/scout/snapshot").json()
    assert len(public["items"]) == 1000 and not any(j["job_hash"] == "old-rare" for j in public["items"])
    run_checks()
    assert server.get("/api/me/inbox").json()["items"][0]["job_hash"] == "old-rare"
    assert server.get(f"/api/me/scouts/{scout['id']}/matches").json()["total"] == 1
    assert inbox.run_due_checks(RUNTIME.db, interval=inbox.timedelta(), index_last_finished_at="2020-01-01T00:00:00Z")["checked"] == 0


# ---------------------------------------------------------------- concurrent devices (SQLite always; Postgres opt-in)


def _race(count: int, fn) -> list:
    """Run ``fn(i)`` on ``count`` threads released together; return results or raised exceptions."""
    barrier = threading.Barrier(count)
    results: list = [None] * count

    def worker(i: int) -> None:
        barrier.wait()
        try:
            results[i] = fn(i)
        except Exception as exc:  # noqa: BLE001 - the outcome is what the test inspects
            results[i] = exc

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(count)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(60)
    return results


def _slow(monkeypatch, name: str) -> None:
    """Widen the window between a read and the write that depends on it."""
    original = getattr(data, name)

    def delayed(*args, **kwargs):
        result = original(*args, **kwargs)
        time.sleep(0.05)
        return result

    monkeypatch.setattr(data, name, delayed)


def test_concurrent_first_sign_ins_share_one_account(db):
    results = _race(6, lambda i: data.sign_in(db, "https://idp", "same-person"))
    assert not [r for r in results if isinstance(r, Exception)], (db.kind, results)
    assert len({r["account_id"] for r in results}) == 1 and sum(r["created"] for r in results) == 1, db.kind
    with db.tx() as tx:
        assert tx.one("SELECT COUNT(*) AS n FROM accounts")["n"] == 1
        assert tx.one("SELECT COUNT(*) AS n FROM profiles")["n"] == 1
        assert tx.one("SELECT COUNT(*) AS n FROM sessions")["n"] == 6


def test_concurrent_device_edits_never_lose_an_update(db, monkeypatch):
    _slow(monkeypatch, "_profile")
    _slow(monkeypatch, "get_scout")
    account_id = data.sign_in(db, "https://idp", "two-devices")["account_id"]
    profile = data.account_summary(db, account_id)["profile"]
    results = _race(4, lambda i: data.update_profile(db, account_id, profile["version"], {"display_name": f"d{i}"}))
    winners = [r for r in results if isinstance(r, dict)]
    assert len(winners) == 1 and all(isinstance(r, data.Conflict) for r in results if r not in winners), db.kind
    assert data.account_summary(db, account_id)["profile"]["display_name"] == winners[0]["display_name"]

    scout = data.create_scout(db, account_id, {"required": "engineer", "freshness": "all"})
    results = _race(4, lambda i: data.update_scout(db, account_id, scout["id"], scout["version"], {"name": f"n{i}"}))
    winners = [r for r in results if isinstance(r, dict)]
    assert len(winners) == 1 and sum(isinstance(r, data.Conflict) for r in results) == 3, db.kind
    assert winners[0]["version"] == scout["version"] + 1

    listing = {"company_name": "Acme", "title": "Engineer", "location": "", "url": "https://boards.greenhouse.io/acme/jobs/1"}
    results = _race(4, lambda i: data.put_tracked(db, account_id, "job-1", None, "SAVED", f"first {i}", listing))
    assert sum(isinstance(r, dict) for r in results) == 1 and sum(isinstance(r, data.Conflict) for r in results) == 3
    role = next(r for r in results if isinstance(r, dict))
    results = _race(4, lambda i: data.put_tracked(db, account_id, "job-1", role["version"], "APPLIED", f"note {i}", None))
    winners = [r for r in results if isinstance(r, dict)]
    assert len(winners) == 1 and sum(isinstance(r, data.Conflict) for r in results) == 3, db.kind
    [stored] = data.list_tracked(db, account_id)
    assert stored["note"] == winners[0]["note"] and stored["version"] == role["version"] + 1


def test_concurrent_creates_respect_duplicates_and_limits(db, monkeypatch):
    _slow(monkeypatch, "_duplicate_scout")
    account_id = data.sign_in(db, "https://idp", "racer")["account_id"]
    results = _race(4, lambda i: data.create_scout(db, account_id, {"required": "same, criteria"}))
    assert sum(isinstance(r, dict) for r in results) == 1, (db.kind, results)
    assert sum(isinstance(r, data.Invalid) for r in results) == 3
    for i in range(data.MAX_SCOUTS - 2):
        data.create_scout(db, account_id, {"required": f"filler {i}"})
    results = _race(4, lambda i: data.create_scout(db, account_id, {"required": f"last {i}"}))
    assert sum(isinstance(r, dict) for r in results) == 1, (db.kind, results)
    assert sum(isinstance(r, data.Limited) for r in results) == 3
    assert len(data.list_scouts(db, account_id)) == data.MAX_SCOUTS


@pytest.mark.parametrize("path", ["mark_read", "manual_check"])
def test_metrics_writes_cannot_outlive_a_concurrent_opt_out(db, monkeypatch, path):
    """An action counted while the user opts out must not leave an activity day behind."""
    account_id = data.sign_in(db, "https://idp", "opting-out")["account_id"]
    data.update_profile(db, account_id, 1, {"metrics_opt_in": True})
    with db.tx() as tx:
        tx.run(
            "INSERT INTO inbox_items (id, account_id, scout_id, scout_name, job_hash, company_name, title, location,"
            " url, evidence, created_at) VALUES ('i1', ?, NULL, 's', 'h1', 'Acme', 'Engineer', '', 'https://x', '[]', ?)",
            (account_id, data.iso_now()),
        )
    original = data.iso_now

    def slow_on_reader(*args, **kwargs):
        if threading.current_thread().name == "reader":
            time.sleep(0.3)  # Widen the window between the opt-in read and the activity-day insert.
        return original(*args, **kwargs)

    monkeypatch.setattr(data, "iso_now", slow_on_reader)

    def act() -> None:
        if path == "mark_read":
            data.mark_inbox_read(db, account_id, None)
        else:  # The manual-check route counts its action in its own transaction.
            with db.tx() as tx:
                data.record_action(tx, account_id, "scout_checked")

    reader = threading.Thread(target=act, name="reader")
    reader.start()
    time.sleep(0.45 if path == "mark_read" else 0.15)  # Inside the reader's read-then-insert window.
    data.update_profile(db, account_id, 2, {"metrics_opt_in": False})
    reader.join(30)
    with db.tx() as tx:
        assert tx.one("SELECT COUNT(*) AS n FROM activity_days")["n"] == 0, db.kind
