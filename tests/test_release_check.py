"""Read-only release check against an isolated demo app and stale or unhealthy host fixtures."""

import json

import httpx
import pytest
from fastapi.testclient import TestClient

from jobos import __version__, cli, release_check
from jobos.demo_seed import seed_demo_db
from jobos.http_policy import asset_version
from jobos.server import app

STALE_ASSETS = "0e46e6db713945e5"
CURRENT = {"version": __version__, "assets": asset_version()}
HEALTHY = {"ok": True, "ready": True, "status": "healthy"}


@pytest.fixture()
def demo_client(tmp_path, monkeypatch):
    monkeypatch.setenv("JOBOS_DB_PATH", str(tmp_path / "release.db"))
    monkeypatch.setenv("JOBOS_DISABLE_SCHEDULER", "1")
    monkeypatch.setenv("JOBOS_DEMO", "1")
    monkeypatch.delenv("JOBOS_LIVE_INDEX", raising=False)
    monkeypatch.setenv("JOBOS_DEMO_SESSIONS_DIR", str(tmp_path / "sessions"))
    seed_demo_db()
    with TestClient(app) as client:
        yield client


def fake_host(release=None, page_assets=None, assets=None, redirect=False, health=HEALTHY, health_code=200, jobs_code=200):
    """A proxy answering like a Ghostless host that serves the given build and health."""
    served = dict(release_check.packaged_assets()) if assets is None else assets
    seen = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append((request.url.path, request.headers.get("cookie")))
        if redirect:
            return httpx.Response(308, headers={"Location": "https://elsewhere.test/"})
        if request.url.path == "/healthz":
            body = health if release is None else {**health, "release": release}
            return httpx.Response(health_code, json=body, headers={"Set-Cookie": "session=abc; Path=/"})
        if request.url.path == "/":
            return httpx.Response(200, text=f'<script type="module" src="/static/js/bootstrap.js?v={page_assets}"></script>')
        if request.url.path == "/api/jobs":
            return httpx.Response(jobs_code, json={"total": 3, "items": [{"title": "Engineer"}]})
        if request.url.path in served:
            return httpx.Response(200, content=served[request.url.path])
        return httpx.Response(404)

    return httpx.Client(transport=httpx.MockTransport(handler)), seen


def run(**kwargs):
    client, seen = fake_host(**kwargs)
    report = release_check.check_release("https://host.test/", client=client)
    return report, {c["name"]: c for c in report["checks"]}, seen


def test_isolated_demo_matches_every_packaged_asset(demo_client):
    report = release_check.check_release("http://testserver", client=demo_client)
    assert report["verdict"] == "match", release_check.format_report(report)
    checks = {c["name"]: c for c in report["checks"]}
    count = len(release_check.packaged_assets())
    assert checks["served asset bytes"]["detail"] == f"{count}/{count} files identical"
    assert checks["guest search"]["status"] == "pass"
    assert "/static/js/resume-pdf.js" in dict(release_check.packaged_assets())


def test_healthy_host_without_release_evidence_is_invalid_and_skips_bytes():
    report, checks, seen = run(page_assets=STALE_ASSETS, health={"ok": True, "mode": "live_index"})
    assert report["verdict"] == "invalid"
    assert checks["release evidence"]["status"] == "fail"
    assert checks["guest service health"]["status"] == "warn"
    assert checks["page script signature"]["status"] == "fail" and STALE_ASSETS in checks["page script signature"]["detail"]
    assert checks["served asset bytes"]["status"] == "skip"
    assert not any(path.startswith("/static/") for path, _ in seen)


@pytest.mark.parametrize("release", [{"version": __version__, "assets": "not-a-hash"}, {"version": 3, "assets": STALE_ASSETS}])
def test_malformed_release_evidence_is_invalid(release):
    assert run(release=release, page_assets=asset_version())[0]["verdict"] == "invalid"


def test_healthy_older_build_is_stale():
    report, checks, _ = run(release={"version": __version__, "assets": STALE_ASSETS}, page_assets=STALE_ASSETS)
    assert report["verdict"] == "stale" and checks["release identity"]["status"] == "fail"


def test_matching_claim_with_different_served_bytes_is_stale():
    assets = dict(release_check.packaged_assets())
    assets["/static/js/resume-pdf.js"] = b"// older reader"
    report, checks, _ = run(release=CURRENT, page_assets=asset_version(), assets=assets)
    assert report["verdict"] == "stale"
    assert "/static/js/resume-pdf.js (200)" in checks["served asset bytes"]["detail"]
    assert checks["served asset signature"]["status"] == "fail"


@pytest.mark.parametrize(("health", "code", "jobs_code"), [
    (HEALTHY, 503, 200),
    ({"ok": False, "ready": False, "status": "warming"}, 200, 200),
    (HEALTHY, 200, 503),
])
def test_matching_bytes_with_failed_health_is_unavailable(health, code, jobs_code):
    report, checks, _ = run(release=CURRENT, page_assets=asset_version(), health=health, health_code=code, jobs_code=jobs_code)
    assert report["verdict"] == "unavailable"
    assert checks["served asset bytes"]["status"] == "pass"


def test_degraded_but_ready_host_matches_with_warning():
    report, checks, _ = run(release=CURRENT, page_assets=asset_version(), health={"ok": False, "ready": True, "status": "degraded"})
    assert report["verdict"] == "match" and checks["guest service health"]["status"] == "warn"


def test_stale_build_outranks_unavailable_health():
    report = run(release={"version": __version__, "assets": STALE_ASSETS}, page_assets=STALE_ASSETS, health_code=503)[0]
    assert report["verdict"] == "stale"


def test_redirect_is_not_followed_and_cookies_are_not_resent():
    assert run(redirect=True)[0]["verdict"] == "invalid"
    _, _, seen = run(release=CURRENT, page_assets=asset_version())
    assert all(cookie is None for _, cookie in seen) and "elsewhere.test" not in str(seen)


@pytest.mark.parametrize("url", ["ftp://host.test", "https://user:pw@host.test", "https://:pw@host.test", "https://host.test/?x=1"])
def test_rejects_unsafe_base_urls(url):
    with pytest.raises(ValueError):
        release_check.base_url(url)


@pytest.mark.parametrize(("kwargs", "code", "verdict"), [
    ({"page_assets": STALE_ASSETS}, 2, "invalid"),
    ({"release": {"version": __version__, "assets": STALE_ASSETS}, "page_assets": STALE_ASSETS}, 1, "stale"),
    ({"release": CURRENT, "page_assets": asset_version(), "health_code": 503}, 3, "unavailable"),
    ({"release": CURRENT, "page_assets": asset_version()}, 0, "match"),
])
def test_cli_exit_codes(monkeypatch, capsys, kwargs, code, verdict):
    client, _ = fake_host(**kwargs)
    monkeypatch.setattr(release_check, "httpx", type("H", (), {"Client": lambda **_: client, "HTTPError": httpx.HTTPError}))
    monkeypatch.setattr("sys.argv", ["ghostless", "release-check", "https://host.test", "--json"])
    if code:
        with pytest.raises(SystemExit) as exc:
            cli.main()
        assert exc.value.code == code
    else:
        cli.main()
    assert json.loads(capsys.readouterr().out)["verdict"] == verdict
