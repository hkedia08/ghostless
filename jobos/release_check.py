"""Read-only check that a host serves this installed package's UI build and can serve guests.

A healthy host can still serve an older build, and a host with the right build
can still be unavailable. Identity and health are therefore reported separately.
Identity uses release evidence from `/healthz`, the script signature in `/` and
every packaged script and stylesheet compared byte for byte. Health uses the
`/healthz` status code and `ready`/`ok` fields plus one read-only guest search.
The check never signs in, keeps no cookies, writes nothing and follows no redirects.
"""

from __future__ import annotations

import hashlib
import re
from urllib.parse import urlsplit

import httpx

from . import __version__
from .http_policy import STATIC_DIR, asset_version

MATCH, UNAVAILABLE, STALE, INVALID = "match", "unavailable", "stale", "invalid"
# Identity problems outrank health: a wrong build must not be reported as a mere outage.
_RANK = {MATCH: 0, UNAVAILABLE: 1, STALE: 2, INVALID: 3}
EXIT_CODES = {MATCH: 0, STALE: 1, INVALID: 2, UNAVAILABLE: 3}
_HEX16 = re.compile(r"[0-9a-f]{16}")
_RESULTS = {
    MATCH: "RESULT: MATCH - the host serves this package's UI build and is ready for guests.",
    UNAVAILABLE: "RESULT: UNAVAILABLE - the host serves this build but is not ready for guests.",
    STALE: "RESULT: STALE - the host responds but serves a different build.",
    INVALID: "RESULT: INVALID - release evidence is missing, malformed or unreachable.",
}


def packaged_assets() -> list[tuple[str, bytes]]:
    """Files in the same order and scope as `asset_version()`."""
    return [(f"/static/{path.parent.name}/{path.name}", path.read_bytes())
            for path in sorted(STATIC_DIR.glob("*/*")) if path.suffix in {".css", ".js"}]


def _signature(files: list[tuple[str, bytes]]) -> str:
    digest = hashlib.sha256()
    for url, body in files:
        digest.update(url.rsplit("/", 1)[1].encode())
        digest.update(body)
    return digest.hexdigest()[:16]


def base_url(url: str) -> str:
    parts = urlsplit(url.strip())
    if (parts.scheme not in {"http", "https"} or not parts.hostname or "@" in parts.netloc
            or parts.query or parts.fragment):
        raise ValueError("Use an http(s) base URL without credentials, query or fragment.")
    return f"{parts.scheme}://{parts.netloc}{parts.path.rstrip('/')}"


def check_release(url: str, client: httpx.Client | None = None) -> dict:
    root = base_url(url)
    expected = {"version": __version__, "assets": asset_version()}
    checks: list[dict] = []
    verdict = MATCH

    def record(name: str, status: str, detail: str, failure: str = INVALID) -> bool:
        nonlocal verdict
        checks.append({"name": name, "status": status, "detail": detail})
        if status == "fail" and _RANK[failure] > _RANK[verdict]:
            verdict = failure
        return status != "fail"

    def get(path: str) -> httpx.Response | None:
        http.cookies.clear()
        try:
            response = http.get(root + path, headers={"Cache-Control": "no-cache"})
        except httpx.HTTPError as exc:
            record(f"GET {path.split('?')[0]}", "fail", f"request failed: {type(exc).__name__}")
            return None
        if response.is_redirect:
            record(f"GET {path.split('?')[0]}", "fail", f"unexpected redirect {response.status_code}")
            return None
        return response

    def json_body(response: httpx.Response):
        try:
            return response.json()
        except ValueError:
            return None

    owned = client is None
    http = client or httpx.Client(timeout=20, follow_redirects=False,
                                  headers={"User-Agent": f"ghostless-release-check/{__version__}"})
    try:
        identity = False
        health = get("/healthz")
        if health is not None:
            body = json_body(health)
            release = body.get("release") if isinstance(body, dict) else None
            if not isinstance(release, dict):
                record("release evidence", "fail",
                       f"/healthz {health.status_code} has no release object; the host predates release reporting or is not Ghostless")
            elif not isinstance(release.get("version"), str) or not _HEX16.fullmatch(str(release.get("assets", ""))):
                record("release evidence", "fail", "/healthz release object is malformed")
            else:
                record("release evidence", "pass", f"/healthz reports {release['version']} assets {release['assets']}")
                identity = record(
                    "release identity",
                    "pass" if (release["version"], release["assets"]) == (expected["version"], expected["assets"]) else "fail",
                    f"host {release['version']}/{release['assets']}, expected {expected['version']}/{expected['assets']}", STALE)
            if isinstance(body, dict):
                detail = (f"/healthz {health.status_code} ready={body.get('ready')} ok={body.get('ok')} "
                          f"status={body.get('status')}")
                if health.status_code != 200 or body.get("ready") is False:
                    record("guest service health", "fail", detail, UNAVAILABLE)
                elif "ready" not in body:
                    record("guest service health", "warn", detail + " (readiness not reported by this build)")
                elif body.get("ready") is not True:
                    record("guest service health", "fail", detail, UNAVAILABLE)
                elif body.get("ok") is not True:
                    record("guest service health", "warn", detail + " (serving, but degraded; see /healthz issues)")
                else:
                    record("guest service health", "pass", detail)

        page = get("/")
        if page is not None:
            found = re.search(r"/static/js/bootstrap\.js\?v=([0-9a-f]+)", page.text) if page.status_code == 200 else None
            if not found:
                record("page script signature", "fail", f"/ {page.status_code} has no versioned bootstrap script",
                       UNAVAILABLE if page.status_code >= 500 else INVALID)
            else:
                identity = record("page script signature", "pass" if found.group(1) == expected["assets"] else "fail",
                                  f"page loads assets {found.group(1)}, expected {expected['assets']}", STALE) and identity

        # Byte checks only make sense once the host claims the intended build.
        if identity:
            mismatched, fetched = [], []
            for path, local in packaged_assets():
                response = get(f"{path}?v={expected['assets']}")
                if response is None:
                    break
                body = response.content if response.status_code == 200 else b""
                fetched.append((path, body))
                if body != local:
                    mismatched.append(f"{path} ({response.status_code})")
            else:
                record("served asset bytes", "fail" if mismatched else "pass",
                       f"{len(fetched) - len(mismatched)}/{len(fetched)} files identical"
                       + (f"; differ: {', '.join(mismatched[:5])}" if mismatched else ""), STALE)
                record("served asset signature", "pass" if _signature(fetched) == expected["assets"] else "fail",
                       f"recomputed {_signature(fetched)} from served bytes", STALE)
        else:
            checks.append({"name": "served asset bytes", "status": "skip", "detail": "release identity did not match"})

        jobs = get("/api/jobs?q=&page=1&page_size=10&status=NEW")
        if jobs is not None:
            data = json_body(jobs)
            if jobs.status_code != 200:
                record("guest search", "fail", f"/api/jobs {jobs.status_code}", UNAVAILABLE)
            elif not (isinstance(data, dict) and isinstance(data.get("items"), list) and isinstance(data.get("total"), int)):
                record("guest search", "fail", "/api/jobs 200 with an unexpected response")
            else:
                record("guest search", "pass", f"/api/jobs 200, total={data['total']}")
    finally:
        if owned:
            http.close()
    return {"url": root, "verdict": verdict, "expected": expected, "checks": checks}


def format_report(report: dict) -> str:
    lines = [f"Release check for {report['url']}",
             f"Expected package {report['expected']['version']} assets {report['expected']['assets']}"]
    lines += [f"[{c['status'].upper()}] {c['name']}: {c['detail']}" for c in report["checks"]]
    lines.append(_RESULTS[report["verdict"]])
    return "\n".join(lines)
