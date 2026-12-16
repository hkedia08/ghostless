"""Phase 2 Career Scout engineering: shared rules, server AI adapter, Scout RSS digest and MCP tools.

The AI adapter is exercised against a stub OpenAI-compatible server on 127.0.0.1; no cloud calls are made.
"""

from __future__ import annotations

import json
import logging
import socket
import ssl
import threading
import time
import xml.etree.ElementTree as ET
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qsl, urlsplit

import pytest
from fastapi.testclient import TestClient

from jobos import scout, scout_ai
from jobos.db import get_conn
from jobos.demo_seed import seed_demo_db
from jobos.mcp_server import handle_jsonrpc_message
from jobos.server import app

GOAL = "Private-goal: engineer in Hyderabad, prefer remote, avoid Databricks"
PLAN = {"required": ["engineer", "Hyderabad"], "preferred": ["remote"], "excluded": ["Databricks"]}


@pytest.fixture()
def live_client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("JOBOS_DB_PATH", str(tmp_path / "scout.db"))
    monkeypatch.setenv("JOBOS_DISABLE_SCHEDULER", "1")
    monkeypatch.setenv("JOBOS_LIVE_INDEX", "1")
    monkeypatch.setenv("JOBOS_DEMO", "0")
    monkeypatch.setenv("JOBOS_DEMO_SESSIONS_DIR", str(tmp_path / "sessions"))
    for name in ("GHOSTLESS_AI_BASE_URL", "GHOSTLESS_AI_API_KEY", "GHOSTLESS_AI_MODEL"):
        monkeypatch.delenv(name, raising=False)
    seed_demo_db()
    conn = get_conn()
    for row in conn.execute("SELECT job_hash, company_name FROM jobs").fetchall():
        conn.execute(
            "UPDATE jobs SET url = ? WHERE job_hash = ?",
            (f"https://boards.greenhouse.io/{row['company_name'].lower()}/jobs/{row['job_hash']}", row["job_hash"]),
        )
    conn.execute("UPDATE jobs SET title='Software Engineer', location='Remote (US)' WHERE title LIKE '%Ledger%'")
    conn.execute("UPDATE jobs SET title='Remote Sensing Engineer', location='Hyderabad, India' WHERE company_name='Supabase'")
    conn.execute("UPDATE jobs SET description_snippet='Python, C++ and Django.' WHERE title='Software Engineer'")
    conn.commit()
    conn.close()
    scout_ai.reset_rate_limits()
    with TestClient(app) as client:
        yield client
    scout_ai.reset_rate_limits()


class _Stub(BaseHTTPRequestHandler):
    def do_POST(self):  # noqa: N802 - http.server API
        server = self.server
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        server.calls.append({"path": self.path, "auth": self.headers.get("Authorization"), "body": body})
        mode = server.mode
        if self.path != "/v1/chat/completions":
            payload, status = b"{}", 200
        elif mode == "redirect":
            self.send_response(302)
            self.send_header("Location", "/followed")
            self.end_headers()
            return
        elif mode == "slow":
            time.sleep(1.5)
            payload, status = b"{}", 200
        elif mode == "error":
            payload, status = b'{"error": "boom"}', 500
        elif mode == "garbage":
            payload, status = b"<html>not json</html>", 200
        elif mode == "huge":
            payload, status = b"{" + b" " * (scout_ai.MAX_RESPONSE_BYTES + 10) + b"}", 200
        else:
            content = {
                "ok": json.dumps(PLAN),
                "ungrounded": json.dumps({"required": ["invented"], "preferred": [], "excluded": []}),
                "extra_key": json.dumps({**PLAN, "advice": []}),
                "not_json": "Sure! Here are criteria: engineer",
            }[mode]
            payload, status = json.dumps({"choices": [{"message": {"content": content}}]}).encode(), 200
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def log_message(self, *_args):
        pass


@pytest.fixture()
def ai_stub(monkeypatch: pytest.MonkeyPatch):
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Stub)
    server.calls, server.mode = [], "ok"
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    monkeypatch.setenv("GHOSTLESS_AI_BASE_URL", f"http://127.0.0.1:{server.server_port}/v1")
    monkeypatch.setenv("GHOSTLESS_AI_MODEL", "stub-model")
    monkeypatch.setenv("GHOSTLESS_AI_API_KEY", "stub-secret-key")
    yield server
    server.shutdown()
    server.server_close()


@pytest.mark.parametrize(("label", "expected"), [
    ("Remote", "explicit"), ("Remote (US)", "explicit"), ("Remote US", "explicit"), ("Remote India", "explicit"),
    ("US-Remote", "explicit"), ("IN-Remote-Hyderabad", "explicit"), ("Hyderabad, India (Remote)", "explicit"),
    ("Non-Remote", "unclear"), ("Remote Sensing Engineer", "unclear"), ("Remote Bay Area", "unclear"),
    ("Hyderabad", "absent"), ("Remoteness Lab", "absent"),
])
def test_work_mode_labels_match_browser_rules(label, expected):
    assert scout.work_mode_evidence(label, "remote") == expected


def test_plan_validation_requires_grounded_exact_phrases():
    assert scout.validate_plan(json.dumps(PLAN), GOAL) == PLAN
    for bad in (
        "not json", json.dumps({**PLAN, "extra": []}), json.dumps({**PLAN, "required": []}),
        json.dumps({**PLAN, "required": ["invented"]}), json.dumps({**PLAN, "preferred": ["Engineer"]}),
        json.dumps({**PLAN, "required": ["engineer, Hyderabad"]}), json.dumps({**PLAN, "required": [" engineer"]}),
        json.dumps({**PLAN, "required": [1]}), json.dumps({**PLAN, "preferred": ["remote"] * 7}),
    ):
        with pytest.raises(ValueError):
            scout.validate_plan(bad, GOAL)
    with pytest.raises(ValueError):
        scout.criteria("engineer", excluded="engineer")
    assert scout.criteria(["Engineer", "engineer "], "remote, Engineer") == (["engineer"], ["remote"], [])


@pytest.mark.parametrize(("goal", "phrase", "expected"), [
    ("Django developer", "go", False), ("Golang or Django", "go", False), ("Go and Django", "go", True),
    ("Senior C++ engineer", "C++", True), ("Senior C++ engineer", "c", False), ("C# on .NET", "C#", True),
    ("C# on .NET", ".NET", True), ("ASP.NET Core", ".net", True), ("Node.js backend", "Node.js", True),
    ("Node.js backend", "node", True), ("machine learning engineer", "machine learning", True),
    ("machine learning engineer", "learn", False), ("engineers wanted", "engineer", False),
    ("engineer, Hyderabad", "Hyderabad", True), ("rust_lang team", "rust", False), ("über-cool Zürich", "zürich", True),
])
def test_plan_phrases_need_token_boundaries(goal, phrase, expected):
    assert scout.phrase_grounded(goal, phrase) is expected
    plan = json.dumps({"required": [phrase], "preferred": [], "excluded": []})
    if expected:
        assert scout.validate_plan(plan, goal)["required"] == [phrase]
    else:
        with pytest.raises(ValueError):
            scout.validate_plan(plan, goal)


def test_server_ai_disabled_without_configuration(live_client):
    status = live_client.get("/api/scout/plan/status")
    assert status.json()["enabled"] is False and status.json()["reason"] == "not_configured"
    assert status.headers["cache-control"] == "no-store"
    response = live_client.post("/api/scout/plan", json={"goal": GOAL})
    assert response.status_code == 404 and GOAL not in response.text


@pytest.mark.parametrize(("base", "reason"), [
    ("http://api.example.com/v1", "https_or_loopback_required"),
    ("ftp://api.example.com", "https_or_loopback_required"),
    ("https://user:pass@api.example.com/v1", "invalid_url"),
    ("https://api.example.com/v1?debug=1", "invalid_url"),
    ("https://169.254.169.254/latest", "private_address_not_allowed"),
    ("https://10.0.0.5/v1", "private_address_not_allowed"),
    ("https://[fd00::1]/v1", "private_address_not_allowed"),
    ("http://127.0.0.1:99999/v1", "invalid_url"),
    ("http://localhost:11434/v1", None),
    ("http://[::1]:8000/v1", None),
    ("https://api.example.com/v1", None),
])
def test_server_ai_base_url_is_https_or_loopback(live_client, monkeypatch, base, reason):
    monkeypatch.setenv("GHOSTLESS_AI_BASE_URL", base)
    monkeypatch.setenv("GHOSTLESS_AI_MODEL", "m")
    monkeypatch.setenv("GHOSTLESS_AI_API_KEY", "never-exposed")
    status = live_client.get("/api/scout/plan/status").json()
    assert status["enabled"] is (reason is None)
    assert status["reason"] == reason
    assert "never-exposed" not in json.dumps(status)
    monkeypatch.delenv("GHOSTLESS_AI_MODEL")
    assert live_client.get("/api/scout/plan/status").json()["reason"] == "incomplete_configuration"


def test_server_ai_success_is_grounded_and_not_logged(live_client, ai_stub, caplog):
    caplog.set_level(logging.DEBUG)
    status = live_client.get("/api/scout/plan/status").json()
    assert status == {**status, "enabled": True, "host": "127.0.0.1", "model": "stub-model"}
    response = live_client.post("/api/scout/plan", json={"goal": GOAL})
    assert response.status_code == 200, response.text
    assert response.json() == {"plan": PLAN, "source": "server_ai", "model": "stub-model"}
    assert response.headers["cache-control"] == "no-store"
    [call] = ai_stub.calls
    assert call["path"] == "/v1/chat/completions" and call["auth"] == "Bearer stub-secret-key"
    assert call["body"]["model"] == "stub-model" and call["body"]["response_format"] == {"type": "json_object"}
    assert json.loads(call["body"]["messages"][1]["content"]) == {"goal": GOAL}
    assert GOAL not in caplog.text and "stub-secret-key" not in caplog.text


@pytest.mark.parametrize(("mode", "status"), [
    ("ungrounded", 502), ("extra_key", 502), ("not_json", 502), ("garbage", 502), ("huge", 502), ("error", 502),
])
def test_server_ai_rejects_invalid_provider_output(live_client, ai_stub, caplog, mode, status):
    caplog.set_level(logging.DEBUG)
    ai_stub.mode = mode
    response = live_client.post("/api/scout/plan", json={"goal": GOAL})
    assert response.status_code == status
    assert "plan" not in response.json() and GOAL not in response.text and GOAL not in caplog.text


def test_server_ai_never_follows_redirects(live_client, ai_stub):
    ai_stub.mode = "redirect"
    assert live_client.post("/api/scout/plan", json={"goal": GOAL}).status_code == 502
    assert [c["path"] for c in ai_stub.calls] == ["/v1/chat/completions"]


def test_server_ai_timeout(live_client, ai_stub, monkeypatch):
    monkeypatch.setattr(scout_ai, "TIMEOUT_SECONDS", 0.3)
    ai_stub.mode = "slow"
    started = time.monotonic()
    response = live_client.post("/api/scout/plan", json={"goal": GOAL})
    assert response.status_code == 504 and time.monotonic() - started < 1.4


def _fake_dns(monkeypatch, answers):
    """Serve each getaddrinfo call the next answer list; record every lookup."""
    lookups = []

    def getaddrinfo(host, port, *args, **kwargs):
        lookups.append(host)
        ips = answers[min(len(lookups), len(answers)) - 1]
        return [
            (socket.AF_INET6 if ":" in ip else socket.AF_INET, socket.SOCK_STREAM, 6, "",
             (ip, port, 0, 0) if ":" in ip else (ip, port))
            for ip in ips
        ]

    monkeypatch.setattr(scout_ai.socket, "getaddrinfo", getaddrinfo)
    return lookups


@pytest.mark.parametrize("ips", [
    ["10.0.0.5"], ["169.254.169.254"], ["93.184.216.34", "192.168.1.10"], ["::ffff:10.0.0.5"], ["fd00::1"],
    ["127.0.0.1"], ["0.0.0.0"], ["100.64.0.1"],
])
def test_server_ai_hostname_resolving_to_internal_address_is_refused(live_client, monkeypatch, ips):
    monkeypatch.setenv("GHOSTLESS_AI_BASE_URL", "https://ai.internal-looking.example/v1")
    monkeypatch.setenv("GHOSTLESS_AI_MODEL", "m")
    lookups = _fake_dns(monkeypatch, [ips])
    monkeypatch.setattr(scout_ai, "_connect_pinned", lambda *a: pytest.fail("connected to a refused address"))
    response = live_client.post("/api/scout/plan", json={"goal": GOAL})
    assert response.status_code == 502 and "not allowed" in response.json()["detail"]
    assert GOAL not in response.text and lookups == ["ai.internal-looking.example"]


def test_server_ai_loopback_name_must_resolve_to_loopback(live_client, monkeypatch, ai_stub):
    monkeypatch.setenv("GHOSTLESS_AI_BASE_URL", f"http://localhost:{ai_stub.server_port}/v1")
    _fake_dns(monkeypatch, [["10.0.0.5"]])
    response = live_client.post("/api/scout/plan", json={"goal": GOAL})
    assert response.status_code == 502 and ai_stub.calls == []


def test_server_ai_connects_to_vetted_address_without_re_resolving(live_client, monkeypatch, ai_stub):
    # The first answer is vetted; a rebinding second answer must never be requested or used.
    monkeypatch.setenv("GHOSTLESS_AI_BASE_URL", f"http://localhost:{ai_stub.server_port}/v1")
    lookups = _fake_dns(monkeypatch, [["127.0.0.1"], ["10.0.0.5"]])
    response = live_client.post("/api/scout/plan", json={"goal": GOAL})
    assert response.status_code == 200, response.text
    assert lookups == ["localhost"]
    assert [c["path"] for c in ai_stub.calls] == ["/v1/chat/completions"]
    response = live_client.post("/api/scout/plan", json={"goal": GOAL})
    assert response.status_code == 502 and len(ai_stub.calls) == 1 and lookups == ["localhost", "localhost"]


def test_server_ai_https_verifies_certificate_for_configured_hostname(monkeypatch):
    wrapped = []

    class Context:
        def wrap_socket(self, sock, server_hostname):
            wrapped.append(server_hostname)
            return sock

    monkeypatch.setattr(scout_ai, "_connect_pinned", lambda pinned, timeout: ("sock", pinned))
    conn = scout_ai._PinnedHTTPSConnection("api.example.com", 443, [(socket.AF_INET, ("93.184.216.34", 443))], 1)
    assert conn._context.check_hostname and conn._context.verify_mode == ssl.CERT_REQUIRED
    conn._context = Context()
    conn.connect()
    assert wrapped == ["api.example.com"] and conn.sock == ("sock", [(socket.AF_INET, ("93.184.216.34", 443))])


def test_server_ai_input_bounds_and_rate_limit(live_client, ai_stub):
    assert live_client.post("/api/scout/plan", json={"goal": "x" * 501}).status_code == 422
    assert live_client.post("/api/scout/plan", json={"goal": "   "}).status_code == 422
    assert live_client.post("/api/scout/plan", json={}).status_code == 422
    scout_ai.reset_rate_limits()
    for _ in range(scout_ai.RATE_LIMIT):
        assert live_client.post("/api/scout/plan", json={"goal": GOAL}).status_code == 200
    limited = live_client.post("/api/scout/plan", json={"goal": GOAL})
    assert limited.status_code == 429 and len(ai_stub.calls) == scout_ai.RATE_LIMIT


def _items(response):
    assert response.status_code == 200, response.text
    assert response.headers["content-type"].startswith("application/rss+xml")
    root = ET.fromstring(response.text)
    assert root.tag == "rss" and root.get("version") == "2.0"
    return root, root.findall("./channel/item")


def test_scout_feed_rules_evidence_and_escaping(live_client):
    conn = get_conn()
    conn.execute("UPDATE jobs SET title='Engineer <Platform> & \"Infra\"' WHERE company_name='Confluent'")
    conn.commit()
    conn.close()
    root, items = _items(live_client.get("/api/scout/feed.xml", params={
        "required": "engineer, remote", "excluded": "databricks", "freshness": "all",
    }))
    titles = [i.findtext("title") for i in items]
    assert "Stripe: Software Engineer" in titles
    assert not any("Remote Sensing" in t or "Databricks" in t for t in titles)
    stripe = items[titles.index("Stripe: Software Engineer")]
    assert "Location: Remote (US)" in stripe.findtext("description")
    assert "not a publication date" in stripe.findtext("description")
    assert stripe.findtext("guid").startswith("ghostless-scout:")
    self_link = root.find("./channel/{http://www.w3.org/2005/Atom}link").get("href")
    assert "/api/scout/feed.xml?required=engineer%2Cremote" in self_link
    assert live_client.get("/api/scout/feed.xml", params={"required": "engineer"}).headers["cache-control"].startswith("private")
    _, escaped = _items(live_client.get("/api/scout/feed.xml", params={"required": "platform", "freshness": "all"}))
    assert 'Confluent: Engineer <Platform> & "Infra"' in [i.findtext("title") for i in escaped]
    _, sensing = _items(live_client.get("/api/scout/feed.xml", params={"required": "sensing", "excluded": "remote", "freshness": "all"}))
    assert "Unclear work-mode mention, not counted: remote" in sensing[0].findtext("description")


def test_scout_feed_validation_and_unverified_sources(live_client, monkeypatch):
    for params in ({}, {"required": " , "}, {"required": "a", "excluded": "a"},
                   {"required": "a", "freshness": "bogus"}, {"required": "x" * 161}, {"required": "a", "limit": 0}):
        assert live_client.get("/api/scout/feed.xml", params=params).status_code == 422
    conn = get_conn()
    conn.execute("UPDATE companies SET health_ok=0 WHERE name='Stripe'")
    conn.commit()
    conn.close()
    root, items = _items(live_client.get("/api/scout/feed.xml", params={"required": "engineer", "freshness": "all"}))
    assert not any(i.findtext("title").startswith("Stripe:") for i in items)
    assert "failed or unknown source checks were skipped" in root.findtext("./channel/description")
    _, limited = _items(live_client.get("/api/scout/feed.xml", params={"required": "engineer", "freshness": "all", "limit": 1}))
    assert len(limited) == 1
    monkeypatch.setenv("JOBOS_LIVE_INDEX", "0")
    assert live_client.get("/api/scout/feed.xml", params={"required": "engineer"}).status_code == 404


@pytest.mark.parametrize("query", [
    "required=engineer%01", "required=engineer&preferred=remote%0B", "required=engineer&excluded=%EF%BF%BE",
])
def test_scout_feed_rejects_xml_illegal_criteria(live_client, query):
    response = live_client.get(f"/api/scout/feed.xml?{query}&freshness=all")
    assert response.status_code == 422 and "control characters" in response.text
    assert _call("scout_match_jobs", {"required": "engineer\x01"})[0]


def _set_stripe(**values):
    conn = get_conn()
    job_hash = conn.execute("SELECT job_hash FROM jobs WHERE title='Software Engineer' ORDER BY job_hash").fetchone()[0]
    assignments = ", ".join(f"{k} = ?" for k in values)
    conn.execute(f"UPDATE jobs SET {assignments} WHERE job_hash = ?", [*values.values(), job_hash])
    conn.commit()
    conn.close()
    return job_hash


def _stripe_item(live_client, job_hash):
    _, items = _items(live_client.get("/api/scout/feed.xml", params={"required": "software engineer", "freshness": "all"}))
    [item] = [i for i in items if i.findtext("guid") == f"ghostless-scout:{job_hash}"]
    return item


@pytest.mark.parametrize("first_seen", ["not-a-date", "2026-01-01", "2999-01-01T00:00:00Z", ""])
def test_scout_feed_omits_pub_date_without_valid_past_first_seen(live_client, first_seen):
    item = _stripe_item(live_client, _set_stripe(first_seen_at=first_seen))
    assert item.find("pubDate") is None
    assert "first indexed time unknown" in item.findtext("description")
    assert "2999" not in ET.tostring(item, encoding="unicode")


def test_scout_feed_pub_date_is_validated_first_seen(live_client):
    item = _stripe_item(live_client, _set_stripe(first_seen_at="2025-03-04T05:06:07Z"))
    assert item.findtext("pubDate") == "Tue, 04 Mar 2025 05:06:07 +0000"
    assert "first indexed 2025-03-04T05:06:07+00:00 (not a publication date)" in item.findtext("description")


def test_scout_feed_strips_xml_illegal_listing_characters(live_client):
    job_hash = _set_stripe(title="Software Engineer\x01\x0b", location="Remote (US)\x1f\ufffe",
                           url="https://boards.greenhouse.io/stripe/jobs/1\x00")
    response = live_client.get("/api/scout/feed.xml", params={"required": "software engineer", "freshness": "all"})
    assert not any(ch in response.text for ch in "\x00\x01\x0b\x1f\ufffe")
    _, items = _items(response)  # Parses as well-formed XML.
    [item] = [i for i in items if i.findtext("guid") == f"ghostless-scout:{job_hash}"]
    assert item.findtext("title") == "Stripe: Software Engineer"
    assert item.findtext("link") == "https://boards.greenhouse.io/stripe/jobs/1"
    assert "Location: Remote (US)" in item.findtext("description")


def test_scout_feed_accepts_any_compact_criteria_scout_accepts(live_client):
    letters = "abcdefghijklmnopqrstuvwxyz"
    phrases = [a + b for a in letters for b in letters][:53]
    compact = ",".join(phrases)
    avoid = ",".join([a + b for a in "xyz" for b in letters][:53])
    assert len(compact) == len(avoid) == 158
    assert live_client.get("/api/scout/feed.xml", params={"required": ", ".join(phrases)}).status_code == 422
    root, _ = _items(live_client.get("/api/scout/feed.xml", params={
        "required": "engineer", "preferred": compact, "excluded": avoid, "freshness": "all",
    }))
    self_link = root.find("./channel/{http://www.w3.org/2005/Atom}link").get("href")
    params = dict(parse_qsl(urlsplit(self_link).query))
    assert params["preferred"] == compact and params["excluded"] == avoid
    assert all(len(v) <= 160 for v in params.values())
    _items(live_client.get(f"/api/scout/feed.xml?{urlsplit(self_link).query}"))
    with pytest.raises(ValueError):
        scout.terms("İ" * 100)  # Lowercasing lengthens this past the compact limit.


def _call(name, arguments):
    response = handle_jsonrpc_message(
        {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": name, "arguments": arguments}}
    )["result"]
    return response["isError"], response["content"][0]["text"]


def test_mcp_lists_original_and_scout_tools(live_client):
    tools = handle_jsonrpc_message({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})["result"]["tools"]
    assert [t["name"] for t in tools] == [
        "search_fresh_jobs", "get_ghost_index", "check_company_jobs", "list_supported_ats",
        "scout_match_jobs", "prepare_application_evidence",
    ]
    assert not _call("search_fresh_jobs", {"query": "engineer"})[0]


def test_mcp_scout_match_jobs_evidence(live_client):
    error, text = _call("scout_match_jobs", {
        "required": ["engineer", "remote"], "preferred": "python", "excluded": "databricks", "freshness": "all",
    })
    assert not error
    result = json.loads(text)
    titles = [m["title"] for m in result["matches"]]
    assert "Software Engineer" in titles and "Remote Sensing Engineer" not in titles
    match = result["matches"][titles.index("Software Engineer")]
    assert match["evidence"][0] == "Title: Software Engineer" and "Location: Remote (US)" in match["evidence"]
    assert match["excluded_not_found"] == ["databricks"] and "work_mode" not in match
    assert result["criteria"] == {"required": ["engineer", "remote"], "preferred": ["python"],
                                  "excluded": ["databricks"], "freshness": "all"}
    _, text = _call("scout_match_jobs", {"required": "sensing", "excluded": "remote", "freshness": "all"})
    [sensing] = json.loads(text)["matches"]
    assert sensing["excluded_not_found"] == []
    assert sensing["unclear_work_mode"] == ["remote (Title: Remote Sensing Engineer)"]
    for bad in ({}, {"required": "a", "freshness": "x"}, {"required": "a", "excluded": "a"}):
        assert _call("scout_match_jobs", bad)[0]


def test_mcp_prepare_application_evidence(live_client):
    conn = get_conn()
    job_hash = conn.execute("SELECT job_hash FROM jobs WHERE title='Software Engineer'").fetchone()[0]
    conn.close()
    error, text = _call("prepare_application_evidence", {"job_hash": job_hash, "user_skills": "Python, Go, c"})
    assert not error
    result = json.loads(text)
    assert {"python", "c++", "django"} <= set(result["skills_mentioned_including_aliases"])
    assert result["user_skills"] == {"mentioned_literally": ["python"], "not_evidenced": ["c", "go"]}
    template = result["referral_template"]
    assert "Software Engineer" in template and result["listing"]["url"] in template
    assert "[" not in template and "]" not in template
    assert result["source_evidence"]["source_check_ok"] is True
    assert _call("prepare_application_evidence", {"job_hash": "missing"})[0]
    assert _call("prepare_application_evidence", {})[0]


@pytest.mark.parametrize(("table", "column", "value"), [
    ("companies", "last_checked_at", "not-a-date"),
    ("companies", "last_checked_at", "2999-01-01T00:00:00Z"),
    ("companies", "last_checked_at", None),
    ("companies", "health_ok", 0),
    ("jobs", "last_seen_at", "2026-13-40T00:00:00Z"),
])
def test_mcp_prepare_refuses_unverified_listing(live_client, table, column, value):
    conn = get_conn()
    job_hash = conn.execute("SELECT job_hash FROM jobs WHERE title='Software Engineer'").fetchone()[0]
    key = "name = 'Stripe'" if table == "companies" else f"job_hash = '{job_hash}'"
    conn.execute(f"UPDATE {table} SET {column} = ? WHERE {key}", (value,))
    conn.commit()
    conn.close()
    error, text = _call("prepare_application_evidence", {"job_hash": job_hash})
    assert error and "not verified" in text
    assert "referral" not in text.lower() and "source_check_ok" not in text
