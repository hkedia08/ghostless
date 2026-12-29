import csv
import gc
import io
import json
import struct
import weakref
import zlib
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import UTC, datetime, timedelta
from html.parser import HTMLParser
from urllib.parse import urldefrag, urljoin, urlsplit
from xml.etree import ElementTree as ET

import pytest
from fastapi.testclient import TestClient

from jobos import checker, scout, seo, server
from jobos.db import get_conn
from jobos.http_policy import asset_version
from jobos.live_index import LIVE_INDEX_STATE, _persist_batch_results, load_public_catalog
from jobos.server import app
from storage_fixtures import live_env as live_env

DEFAULT_BASE = "https://ghostless.whitebeach-f6053e4d.centralindia.azurecontainerapps.io"
NS = {"s": "http://www.sitemaps.org/schemas/sitemap/0.9"}


class PageMetadata(HTMLParser):
    def __init__(self, content):
        super().__init__()
        self.tags = []
        self.schemas = []
        self.title = ""
        self.current = None
        self.feed(content)

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        self.tags.append((tag, attrs))
        if tag == "title" or (tag == "script" and attrs.get("type") == "application/ld+json"):
            self.current = tag
            if tag == "script":
                self.schemas.append("")

    def handle_endtag(self, tag):
        if tag == self.current:
            self.current = None

    def handle_data(self, data):
        if self.current == "script":
            self.schemas[-1] += data
        elif self.current == "title":
            self.title += data

    def values(self, tag, key, value, attribute="content"):
        return [attrs.get(attribute) for name, attrs in self.tags if name == tag and attrs.get(key) == value]

    @property
    def schema(self):
        return self.schemas[0]


@pytest.fixture()
def client(monkeypatch):
    monkeypatch.setattr(seo, "_SNAPSHOT", None)
    monkeypatch.delenv("PUBLIC_BASE_URL", raising=False)
    monkeypatch.delenv("GOOGLE_SITE_VERIFICATION", raising=False)
    monkeypatch.setenv("JOBOS_DEMO", "0")
    # These endpoints need neither a database nor background crawls.
    test_client = TestClient(app)
    yield test_client
    test_client.close()


@pytest.mark.parametrize("base", [None, "https://jobs.example.test///", "http://localhost:8765/"])
def test_robots_and_sitemap(client, monkeypatch, base):
    if base is not None:
        monkeypatch.setenv("PUBLIC_BASE_URL", base)
    canonical = base.rstrip("/") if base else DEFAULT_BASE
    robots = client.get("/robots.txt")
    assert robots.status_code == 200
    assert robots.headers["content-type"] == "text/plain; charset=utf-8"
    assert robots.text == (
        "User-agent: *\nAllow: /\nAllow: /api/feed.xml\nAllow: /api/scout/feed.xml\n"
        "Disallow: /api/\nDisallow: /auth/\nDisallow: /healthz\nDisallow: /livez\nDisallow: /readyz\n"
        f"Sitemap: {canonical}/sitemap.xml\n"
    )
    before = datetime.now(UTC).date().isoformat()
    response = client.get("/sitemap.xml")
    after = datetime.now(UTC).date().isoformat()
    assert response.status_code == 200
    assert response.headers["content-type"] == "application/xml; charset=utf-8"
    root = ET.fromstring(response.content)
    assert root.tag == f"{{{NS['s']}}}urlset"
    urls = root.findall("s:url", NS)
    assert [url.findtext("s:loc", namespaces=NS) for url in urls] == [
        canonical + path for path in ("/", "/ghost-index", "/check", "/companies", "/jobs",
                                      "/pricing", "/privacy", "/terms")
    ]
    assert all(0 < float(url.findtext("s:priority", namespaces=NS)) <= 1 for url in urls)
    for url in urls:
        assert url.findtext("s:changefreq", namespaces=NS) == "daily"
        assert url.findtext("s:lastmod", namespaces=NS) in {before, after}


@pytest.mark.parametrize("indexed", [True, False], ids=["live", "local"])
def test_generated_guest_links_and_resources_resolve(live_env, monkeypatch, indexed):
    monkeypatch.setenv("JOBOS_LIVE_INDEX", "1" if indexed else "0")
    monkeypatch.setitem(LIVE_INDEX_STATE, "running", False)
    monkeypatch.setattr(checker, "_cache", OrderedDict())
    monkeypatch.setattr(checker, "_fetch", lambda _: {"title": "Software Engineer", "id": 71002})
    origin = "https://testserver"
    with TestClient(app, base_url=origin, follow_redirects=False) as client:
        if indexed:
            boards = {b["name"]: b for b in load_public_catalog()}
            roles = [_role(i, loc) for i, loc in enumerate(["Pune", "London", "New York", "Remote"] * 5)]
            roles[0]["title"] = "Software Engineer Intern"
            roles[1]["url"] = "https://job-boards.greenhouse.io/stripe/jobs/71002"
            _persist_batch_results([(boards["Stripe"], roles, True),
                                    ({**boards["NVIDIA"], "truncated": True}, [_role(22, "Pune")], True)])
            seo.rebuild_seo_snapshot()

        sitemap = client.get("/robots.txt").text.split("Sitemap: ")[1].strip()
        pending = {loc.text for loc in ET.fromstring(client.get(sitemap).content).findall("s:url/s:loc", NS)}
        assert all(url.startswith(origin + "/") for url in pending)
        seen = set()
        while pending:
            url = pending.pop()
            seen.add(url)
            response = client.get(url)
            assert response.status_code == 200 and response.content, url
            media = response.headers["content-type"].split(";")[0]
            if media == "text/html":
                page = PageMetadata(response.text)
                links = [attrs[k] for _, attrs in page.tags for k in ("href", "src") if k in attrs]
                links += page.values("meta", "property", "og:image") + page.values("meta", "name", "twitter:image")
            elif media == "application/rss+xml":
                channel = ET.fromstring(response.content).find("channel")
                links = [channel.findtext("link"), channel.find("{http://www.w3.org/2005/Atom}link").get("href")]
            else:
                continue
            for link in links:
                target = urldefrag(urljoin(url, link)).url
                if target.startswith(origin + "/") and target not in seen:
                    pending.add(target)
        paths = {urlsplit(url).path for url in seen}
        assert {"/static/js/bootstrap.js", "/static/css/layout.css", "/api/feed.xml", "/favicon.svg"} <= paths
        if indexed:
            assert {"/companies/stripe", "/companies/nvidia", "/companies/nvidia/badge.svg", "/jobs/india",
                    "/report/card.png", "/internships/card.png", "/check/greenhouse/stripe/71002/card.png"} <= paths
        else:
            assert all(f"{origin}/?loc={region}&one_per_company=false" in seen for region in seo.REGIONS)
            assert client.get("/jobs/india").status_code == 404
            assert client.get("/report/card.png").status_code == 503
        assert client.get("/auth/login").status_code == 404


@pytest.mark.parametrize("source", ["plain", "direct", "forwarded", "SAAS_PUBLIC_ORIGIN", "PUBLIC_BASE_URL"])
def test_transport_and_content_policy(client, monkeypatch, source):
    monkeypatch.delenv("SAAS_PUBLIC_ORIGIN", raising=False)
    if source.isupper():
        monkeypatch.setenv(source, "https://jobs.example.test")
    headers = {"X-Forwarded-Proto": "https"} if source == "forwarded" else {}
    response = client.get("https://testserver/" if source == "direct" else "/", headers=headers)
    assert response.headers["x-frame-options"] == "DENY"
    nonce = next(attrs["nonce"] for tag, attrs in PageMetadata(response.text).tags if tag == "script")
    assert response.headers["content-security-policy"] == (
        f"default-src 'self'; script-src 'self' 'nonce-{nonce}'; style-src 'self' 'unsafe-inline'; "
        "img-src 'self' data: https:; connect-src 'self'; frame-ancestors 'none'; base-uri 'self'; form-action 'self'"
    )
    assert response.headers.get("strict-transport-security") == (
        None if source == "plain" else "max-age=31536000; includeSubDomains"
    )


def test_trust_pages_are_public_and_use_safe_contact_and_canonical_urls(client, monkeypatch):
    monkeypatch.setattr("jobos.saas.RUNTIME.db", None)
    monkeypatch.setenv("SAAS_SUPPORT_EMAIL", "help@example.com")
    home = client.get("/").text
    for path, phrases in {
        "/pricing": ["3 saved Scouts", "50 tracked roles", "25 saved Scouts", "500 tracked roles", "₹", "US$",
                     "Priority JSON export", "14 days", "Pro billing coming soon"],
        "/privacy": ["résumé", "OpenID Connect", "PostgreSQL", "metrics", "deletion", "Grievance Officer",
                     "localStorage", "UAE North", "sslmode=require", "7-day automated backups", "Asia Pacific",
                     "Central India", "Identity Deletion Request", "30 days", "DPDP §14", "Data Protection Board of India",
                     "GDPR", "Minor Erasure Request", "/api/me/export", "/api/me/delete"],
        "/terms": ["guarantee employment", "automatic job applications", "Cancel renewal", "14 days",
                   'id="refunds"', 'id="employer-policy"', "48-hour good-faith review", "5–7 business days",
                   "full refund", "official company domain", "e-mandate", "No physical shipping", "12 months", "₹500"],
    }.items():
        assert f'href="{path}"' in home.split("<footer")[1]
        res = client.get(path)
        assert res.status_code == 200 and res.headers["content-type"].startswith("text/html")
        assert f'href="{DEFAULT_BASE}{path}"' in res.text
        assert "mailto:help@example.com" in res.text
        assert all(phrase in res.text for phrase in phrases)
        assert "{{" not in res.text
        assert "Upgrade to Pro" not in res.text
        if path != "/pricing":
            assert all(token in res.text for token in ("18+", "December 2026", "Harsh Kedia", "Hyderabad, Telangana"))
            assert 'href="mailto:help@example.com"' in res.text.split("</article>")[0]
        footer = res.text.split("<footer>")[1]
        for href in ("/terms#refunds", "/terms#employer-policy", "mailto:help@example.com"):
            assert f'href="{href}"' in footer
    assert 'href="/terms#employer-policy">Support &amp; Corrections' in home
    monkeypatch.setenv("SAAS_SUPPORT_EMAIL", 'a"><script>bad()</script>@test.example')
    for path in ("/privacy", "/terms"):
        text = client.get(path).text
        assert "mailto:harshkedia600@gmail.com" in text and "bad()" not in text


@pytest.mark.parametrize("path", ["/api/jobs", "/api/feed.xml", "/api/export/csv"])
def test_query_limits_reject_instead_of_truncating(live_index, path):
    for query in ("x" * 161, " ".join(["a"] * 11), " ".join(["engineer"] * 200)):
        result = live_index.get(path, params={"q": query})
        assert result.status_code == 422 and "10 terms" in result.json()["detail"]
    assert live_index.get(path, params={"q": "x " * 9 + "y" * 142}).status_code == 200


def test_live_csv_caps_rows_and_limits_each_client(live_index):
    import csv
    import io

    with closing(get_conn()) as conn, conn:
        conn.executemany(
            "INSERT INTO jobs (job_hash, company_name, tier, title, url, first_seen_at, last_seen_at)"
            " VALUES (?, 'Stripe', 'A', '=Test', 'https://example.test/job', '2026-01-01', '2026-01-02')",
            [(str(i),) for i in range(1001)],
        )
    result = live_index.get("/api/export/csv?min_score=0&limit=5000")
    assert result.headers["x-export-limit"] == "1000" and result.headers["x-export-truncated"] == "true"
    rows = list(csv.DictReader(io.StringIO(result.text)))
    assert len(rows) == 1000 and all(row["title"] == "'=Test" for row in rows)
    for _ in range(9):
        assert live_index.get("/api/export/csv?limit=1").status_code == 200
    limited = live_index.get("/api/export/csv", headers={"X-Forwarded-For": "203.0.113.1"})
    assert limited.status_code == 429 and limited.headers["retry-after"] == "60"
    other = TestClient(app, client=("203.0.113.2", 9000))
    try:
        assert other.get("/api/export/csv").status_code == 200
    finally:
        other.close()


def test_live_contacts_and_raw_status_errors_are_private(live_index, monkeypatch):
    from jobos import server

    with closing(get_conn()) as conn, conn:
        conn.execute("INSERT INTO contacts (company_name,norm_company,full_name) VALUES ('Stripe','stripe','Local Only')")
    assert live_index.get("/api/companies/Stripe/contacts").status_code == 404
    assert live_index.get("/api/stats").json()["contacts_total"] == 0
    monkeypatch.setitem(server.SCAN_STATE, "error", "sensitive failure detail")
    monkeypatch.setitem(LIVE_INDEX_STATE, "last_error", "sensitive failure detail")
    for path in ("/healthz", "/api/stats/live", "/api/stats", "/api/scan/status"):
        result = live_index.get(path)
        assert result.status_code == 200 and "sensitive failure detail" not in result.text
        assert result.json()["indexing"]["last_error"] == "refresh_failed"
    assert live_index.get("/api/scan/status").json()["error"] == "scan_failed"
    monkeypatch.setenv("JOBOS_LIVE_INDEX", "0")
    assert live_index.get("/api/companies/Stripe/contacts").json()["contacts"][0]["full_name"] == "Local Only"


@pytest.mark.parametrize("base", [None, "https://jobs.example.test///"])
def test_page_metadata_is_route_specific_and_canonical(client, monkeypatch, base):
    if base:
        monkeypatch.setenv("PUBLIC_BASE_URL", base)
    canonical = base.rstrip("/") if base else DEFAULT_BASE
    pages = []
    for path in ("/", "/ghost-index"):
        response = client.get(path, headers={"Host": "mirror.example.test", "X-Forwarded-Host": "untrusted.test"})
        assert response.status_code == 200
        page = PageMetadata(response.text)
        pages.append(page)
        assert page.values("link", "rel", "canonical", "href") == [canonical + path]
        assert page.values("meta", "property", "og:url") == [canonical + path]
        assert page.values("meta", "property", "og:image") == [canonical + "/og-image.png"]
        assert page.values("meta", "name", "twitter:image") == [canonical + "/og-image.png"]
        assert page.values("meta", "name", "google-site-verification") == []
        assert "zero ghost jobs" not in page.title.lower()
        description = page.values("meta", "name", "description")
        assert len(description) == 1 and description[0]
        assert "zero ghost jobs" not in description[0].lower()
        schema = json.loads(page.schema)
        assert schema == {
            "@context": "https://schema.org", "@type": "WebApplication", "name": "Ghostless",
            "url": canonical + "/", "applicationCategory": "BusinessApplication", "operatingSystem": "Web",
            "offers": {"@type": "Offer", "price": "0", "priceCurrency": "USD"},
            "author": {"@type": "Person", "name": "Harsh Kedia"},
            "codeRepository": "https://github.com/hkedia08/ghostless",
            "license": "https://opensource.org/licenses/MIT",
        }
        [entry] = [attrs for tag, attrs in page.tags if tag == "script" and "src" in attrs]
        assert entry["type"] == "module" and entry["src"] == f"/static/js/bootstrap.js?v={asset_version()}"
        assert f"'nonce-{entry['nonce']}'" in response.headers["content-security-policy"]
    assert pages[0].title != pages[1].title
    assert pages[0].values("meta", "name", "description") != pages[1].values("meta", "name", "description")


def test_versioned_assets_and_inert_lexicon(client, monkeypatch):
    marker = "</script><script>window.unexpected = true</script>"
    rules = {"skills": ["python", marker], "aliases": {}}
    monkeypatch.setattr(scout, "skill_rules", lambda: rules)
    response = client.get("/")
    page = PageMetadata(response.text)
    [data] = [attrs for tag, attrs in page.tags if tag == "script" and attrs.get("id") == "skillLexiconData"]
    assert data["type"] == "application/json" and f"'nonce-{data['nonce']}'" in response.headers["content-security-policy"]
    payload = response.text.split('id="skillLexiconData">')[1].split("</script>")[0]
    assert marker not in response.text and json.loads(payload) == rules
    css = page.values("link", "rel", "stylesheet", "href")
    names = ("tokens", "components", "layout", "responsive", "tracker", "discovery")
    assert css == [f"/static/css/{name}.css?v={asset_version()}" for name in names]
    for path in [*css, *page.values("script", "type", "module", "src"), "/static/js/inspector.js"]:
        asset = client.get(path)
        assert asset.status_code == 200 and asset.headers["x-content-type-options"] == "nosniff"
        assert ("text/css" if ".css" in path else "javascript") in asset.headers["content-type"]
        assert ("immutable" if "?v=" in path else "no-cache") in asset.headers["cache-control"]
        assert client.get(path, headers={"If-None-Match": asset.headers["etag"]}).status_code == 304
    assert client.get("/static/index.html").status_code == 404


def test_missing_company_keeps_404_without_a_second_missing_icon(client):
    missing = client.get("/companies/no-such-company")
    assert missing.status_code == 404 and missing.headers["cache-control"] == "no-store"
    [icon] = PageMetadata(missing.text).values("link", "rel", "icon", "href")
    fallback = client.get("/favicon.ico", follow_redirects=False)
    assert fallback.status_code == 200 and fallback.content == client.get(icon).content
    assert fallback.headers["content-type"].startswith("image/svg+xml")
    assert fallback.headers["content-security-policy"] == "default-src 'none'; style-src 'unsafe-inline'; sandbox"
    assert fallback.headers["cache-control"] == "public, max-age=86400"


@pytest.mark.parametrize("path", ["/", "/ghost-index", "/report"])
def test_google_verification_is_html_escaped(client, monkeypatch, path):
    token = 'token"><script>alert("x")</script>&'
    monkeypatch.setenv("GOOGLE_SITE_VERIFICATION", token)
    response = client.get(path)
    page = PageMetadata(response.text)
    assert page.values("meta", "name", "google-site-verification") == [token]
    assert token not in response.text
    assert "&quot;&gt;&lt;script&gt;" in response.text


def test_base_url_is_safe_in_html_json_and_xml(client, monkeypatch):
    base = 'https://jobs.example.test/</script><script>&"'
    monkeypatch.setenv("PUBLIC_BASE_URL", base)
    response = client.get("/")
    page = PageMetadata(response.text)
    assert page.values("link", "rel", "canonical", "href") == [base + "/"]
    assert json.loads(page.schema)["url"] == base + "/"
    assert "\\u003c/script\\u003e" in response.text
    root = ET.fromstring(client.get("/sitemap.xml").content)
    assert root.findtext("s:url/s:loc", namespaces=NS) == base + "/"


@pytest.mark.parametrize("base", [
    "", "javascript:alert(1)", "ftp://example.test", "//example.test", "https://",
    "https://user:password@example.test", "https://example.test?x=1", "https://example.test/#fragment",
    "https://example.test\nInjected:header", "https://example.test\\evil", "https://[bad", "https://example.test:bad",
])
def test_invalid_public_base_url_is_rejected(client, monkeypatch, base):
    monkeypatch.setenv("PUBLIC_BASE_URL", base)
    with pytest.raises(ValueError, match="PUBLIC_BASE_URL must be an absolute HTTP"), TestClient(app):
        pass
    for path in ("/", "/ghost-index", "/robots.txt", "/sitemap.xml"):
        with pytest.raises(ValueError, match="PUBLIC_BASE_URL must be an absolute HTTP"):
            client.get(path)


@pytest.fixture
def live_index(tmp_path, monkeypatch):
    monkeypatch.setenv("JOBOS_DB_PATH", str(tmp_path / "seo.db"))
    monkeypatch.setenv("JOBOS_LIVE_INDEX", "1")
    monkeypatch.setenv("JOBOS_DISABLE_SCHEDULER", "1")
    monkeypatch.setenv("SAAS_ENABLED", "0")
    monkeypatch.setenv("PUBLIC_BASE_URL", "https://jobs.example.test///")
    monkeypatch.setitem(LIVE_INDEX_STATE, "running", False)
    with TestClient(app) as tc:
        yield tc


def test_canonical_catalog_and_cold_start(live_index, monkeypatch):
    boards = load_public_catalog()
    names = {seo.canonical_slug(b["name"]) for b in boards}
    assert len(names) == len(boards) == 314
    snapshot = seo.get_seo_snapshot()
    assert set(snapshot.companies) == names
    with pytest.raises(TypeError):
        snapshot.companies["bad"] = None
    aliases = {b["slug"]: seo.canonical_slug(b["name"]) for b in boards if b["slug"] != seo.canonical_slug(b["name"])}
    assert len(aliases) == 72
    for alias, slug in aliases.items():
        response = live_index.get("/companies/" + alias, follow_redirects=False)
        assert response.status_code == 301 and response.headers["location"] == "/companies/" + slug
        card = live_index.get(f"/companies/{alias}/card.png", follow_redirects=False)
        assert card.status_code == 301 and card.headers["location"] == f"/companies/{slug}/card.png"
    assert live_index.get("/jobs/India", follow_redirects=False).headers["location"] == "/jobs/india"
    for path in ("/jobs/london", "/companies/no-such-employer", "/companies/%22", "/companies/-bad",
                 "/companies/%3Cscript%3E", "/companies/" + "x" * 81,
                 "/companies/no-such-employer/card.png", "/companies/-bad/card.png", "/companies/%22/card.png"):
        res = live_index.get(path)
        assert res.status_code == 404 and res.headers["cache-control"] == "no-store"
        assert "frame-ancestors 'none'" in res.headers["content-security-policy"]
    for path in ("/companies/stripe", "/jobs/us"):
        assert 'content="noindex, follow"' in live_index.get(path).text
    monkeypatch.setitem(LIVE_INDEX_STATE, "running", True)
    for path in ("/companies/stripe", "/jobs/us", "/api/jobs/hubs/europe", "/report", "/report/card.png",
                 "/api/report", "/api/ghost-index.csv", "/companies/stripe/card.png"):
        res = live_index.get(path)
        assert res.status_code == 503 and res.headers["retry-after"] == "60"
        assert res.headers["cache-control"] == "no-store"
    sitemap = live_index.get("/sitemap.xml")
    assert "max-age=60" in sitemap.headers["cache-control"] and len(ET.fromstring(sitemap.content)) == 14
    assert all(f"/jobs/{region}</loc>" in sitemap.text for region in seo.REGIONS)


@pytest.mark.parametrize("career_url, show_search", [
    ("https://careers.example.test/jobs?team=engineering&location=india", True),
    ("https://127.0.0.1/jobs", False),
    ("", False),
])
def test_empty_company_career_search(live_index, career_url, show_search):
    board = next(b for b in load_public_catalog() if b["name"] == "Stripe")
    _persist_batch_results([(board, [], False)])
    with closing(get_conn()) as conn, conn:
        conn.execute("UPDATE companies SET career_url=? WHERE name=?", (career_url, board["name"]))
    seo.rebuild_seo_snapshot()

    response = live_index.get("/companies/stripe")
    assert response.status_code == 200
    assert "No current listings to show." in response.text
    assert 'content="noindex, follow"' in response.text
    assert '<article class="job-listing">' not in response.text and "Direct Apply" not in response.text
    assert ("Search Stripe careers" in response.text) == show_search
    if career_url:
        links = PageMetadata(response.text).values("a", "href", career_url, "rel")
        assert links == (["noopener noreferrer nofollow"] if show_search else [])
    if show_search:
        region = live_index.get("/jobs/india")
        assert region.status_code == 200 and "No current listings to show." in region.text
        assert "Search Stripe careers" not in region.text


def _role(i, location):
    return {"title": f"Software Engineer {i}", "location": location, "url": f"https://jobs.example.test/open/{i}",
            "first_published_at": datetime.now(UTC).isoformat()}


def test_public_reads_cache_only_cookie_free_live_inventory(live_index):
    board = next(b for b in load_public_catalog() if b["name"] == "Stripe")
    _persist_batch_results([(board, [_role(1, "Pune")], True)])
    seo.rebuild_seo_snapshot()
    for path in ("/api/jobs?q=swe&loc=india", "/api/companies", "/api/ghost-index", "/api/feed.xml"):
        public = live_index.get(path)
        assert public.status_code == 200
        assert public.headers["cache-control"] == "public, max-age=30, s-maxage=120, stale-while-revalidate=300"
        assert {"Accept-Encoding", "Cookie", "Authorization"} <= set(public.headers["vary"].split(", "))
        assert "set-cookie" not in public.headers
        tags = {"If-None-Match": public.headers["etag"]}
        assert live_index.get(path, headers=tags).status_code == 304
        for header in ({"Cookie": "visitor=fixture"}, {"Authorization": "Bearer fixture"}):
            private = live_index.get(path, headers={**tags, **header})
            assert private.status_code == 200 and private.headers["cache-control"] == "private, no-store"
            assert "etag" not in private.headers
    assert live_index.get("/api/jobs?page_size=1000").headers["cache-control"] == "private, no-store"
    assert live_index.get("/api/companies?page_size=500").json()["page_size"] == 500
    assert live_index.get("/api/companies?page_size=501").status_code == 422


def test_concurrent_jobs_reads_share_one_query_until_expiry_or_index_change(live_index, monkeypatch):
    from types import SimpleNamespace

    board = next(b for b in load_public_catalog() if b["name"] == "Stripe")
    role = _role(1, "Pune")
    _persist_batch_results([(board, [role], True)])
    seo.rebuild_seo_snapshot()
    sql = server._query_job_rows
    calls = []

    def count(*args, **kwargs):
        calls.append(1)
        return sql(*args, **kwargs)

    clock = SimpleNamespace(monotonic=lambda: 10)
    monkeypatch.setattr(server, "_query_job_rows", count)
    monkeypatch.setattr(server, "time", clock)
    path = "/api/jobs?q=swe&loc=india"
    with ThreadPoolExecutor(max_workers=20) as pool:
        responses = list(pool.map(live_index.get, [path] * 20))
    assert len(calls) == 1 and len({r.content for r in responses}) == 1
    assert responses[0].json()["total"] == 1
    assert live_index.get(path + "&company=Other").json()["total"] == 0
    live_index.get(path, headers={"Cookie": "session=fixture"})
    live_index.get(path, headers={"Authorization": "Bearer fixture"})
    assert len(calls) == 4
    clock.monotonic = lambda: 71
    live_index.get(path)
    assert len(calls) == 5
    _persist_batch_results([(board, [role, _role(2, "Mumbai")], True)])
    assert live_index.get(path).json()["total"] == 2
    seo.rebuild_seo_snapshot()
    updated = live_index.get(path, headers={"If-None-Match": responses[0].headers["etag"]})
    assert updated.status_code == 200 and updated.json()["total"] == 2
    assert len(calls) == 7
    assert live_index.get(path).json()["total"] == 2
    assert len(calls) == 7


def test_full_company_picker_window_includes_active_boards_past_200(live_index):
    boards = [b for b in load_public_catalog() if not b.get("link_only")][:202]
    _persist_batch_results([(board, [_role(i, "India")], True) for i, board in enumerate(boards)])
    response = live_index.get("/api/companies?has_jobs=true&page_size=500").json()
    assert response["total"] == len(response["items"]) == 202
    assert {row["name"] for row in response["items"]} == {board["name"] for board in boards}
    [link] = live_index.get("/api/companies?q=Coursera").json()["items"]
    assert link["check_status"] == "link_only" and not link["jobs_found"]
    assert "Search Coursera careers" in live_index.get("/companies").text


def test_duplicate_cards_and_rss_keep_best_evidence_before_limits(live_index):
    board = next(b for b in load_public_catalog() if b["name"] == "Stripe")
    now = datetime.now(UTC)
    roles = [{**_role(i, "Pune (Remote) (Remote)"), "title": "Calibration Engineer - ADAS Application",
              "first_published_at": (now - timedelta(days=2)).isoformat()} for i in range(55)]
    best = {**_role(56, "PUNE (remote)"), "title": "Calibration ENGINEER - ADAS Application"}
    distinct = {**_role(57, "India (Hybrid) (Hybrid)"), "first_published_at": (now - timedelta(days=5)).isoformat()}
    _persist_batch_results([(board, [*roles, best, distinct, _role(58, "N/A")], True)])
    snap = seo.rebuild_seo_snapshot()
    assert snap.companies["stripe"].total_open == 58
    assert {j.location for j in snap.companies["stripe"].jobs} == {"PUNE (remote)", "India (Hybrid)", "Unspecified"}
    for path in ("/companies/stripe", "/jobs/india"):
        html = live_index.get(path).text
        assert html.lower().count("calibration engineer - adas application</h3>") == 1
        assert best["url"] in html and distinct["url"] in html
    rss = ET.fromstring(live_index.get("/api/feed.xml?loc=india&limit=2").content)
    items = rss.findall("./channel/item")
    assert [item.findtext("link") for item in items] == [best["url"], distinct["url"]]
    for item, label in zip(items, ("remote", "hybrid"), strict=True):
        assert item.findtext("description").lower().count(f"({label})") == 1


def test_company_workday_evidence_follows_each_observation_not_a_failed_check(live_index, monkeypatch):
    from jobos.scanner import parse_jobs_from_response

    board = next(b for b in load_public_catalog() if b["name"] == "NVIDIA")
    labels = ["Posted Today", "Posted 3 Days Ago", "Posted 30+ Days Ago", "Rolling"]
    postings = [{"title": f"Engineer {i}", "externalPath": f"/job/Pune/Engineer_R{i}", "postedOn": label}
                for i, label in enumerate(labels)]
    roles = parse_jobs_from_response("workday", board, {"jobPostings": postings}, 200, strict=True)
    seen = datetime.now(UTC) - timedelta(days=1)
    with monkeypatch.context() as clock:
        clock.setattr("jobos.live_index.utc_now", lambda: seen.strftime("%Y-%m-%dT%H:%M:%SZ"))
        _persist_batch_results([({**board, "truncated": True}, roles, True)])
    seo.rebuild_seo_snapshot()
    page = live_index.get("/companies/nvidia").text
    assert "Partial feed" in page and "Check failed" not in page
    assert "Date grade A+" not in page and "Free email alerts" not in page
    _persist_batch_results([(board, [], False)])
    seo.rebuild_seo_snapshot()
    page = live_index.get("/companies/nvidia").text
    assert "Check failed" in page and "Last attempt" in page and "Partial feed" in page
    assert f"Workday reported “Today” on {seen:%Y-%m-%d %H:%M} UTC" in page
    assert "Workday reported about 3d" in page and "Workday reported at least 30d" in page
    assert page.count("Publication date unconfirmed") == 3 and "AGE UNKNOWN" in page
    assert "FRESH · 0d" not in page and "Alert me free" not in page
    record = live_index.get("/api/companies/nvidia").json()
    assert record["total_open"] == 4 and record["health_grade"] == "A+" and record["truncated"]
    assert not any(k.startswith("_") for row in [record, *record["jobs"]] for k in row)
    for suffix in ("", "?metric=fresh", "?metric=age"):
        badge = ET.fromstring(live_index.get("/companies/nvidia/badge.svg" + suffix).content)
        assert "Check failed" in badge.attrib["aria-label"] and "A+" not in badge.attrib["aria-label"]
    _persist_batch_results([(board, roles, True)])
    seo.rebuild_seo_snapshot()
    assert "No publication dates" in live_index.get("/companies/nvidia").text


def test_public_card_reuse_keeps_request_nonces_and_tracks_each_changed_field(live_index, monkeypatch):
    board = next(b for b in load_public_catalog() if b["name"] == "NVIDIA")
    path = "/companies/nvidia"
    url = board["career_url"] + "/job/Pune/Systems_R-123-1"
    role = dict(title="Systems & Tools", location="Pune", url=url, external_job_id="R-123-1",
                posted_at="Posted Today", first_published_at="", age_days_fallback=0)
    with monkeypatch.context() as clock:
        clock.setattr("jobos.live_index.utc_now", lambda: "2025-01-02T09:00:00Z")
        _persist_batch_results([(board, [role], True)])
    seo.rebuild_seo_snapshot()
    original = live_index.get(path)
    with monkeypatch.context() as warm:
        warm.setattr(seo, "_listing_signal", lambda *_: pytest.fail("Repeated public card was rebuilt"))
        warm.setenv("PUBLIC_BASE_URL", "https://second.example.test")
        repeated = live_index.get(path)
    assert "https://second.example.test/companies/nvidia" in repeated.text
    nonces = []
    for response in (original, repeated):
        assert response.headers["cache-control"] == "private, no-cache"
        [nonce] = {attrs["nonce"] for tag, attrs in PageMetadata(response.text).tags if tag == "script"}
        assert f"'nonce-{nonce}'" in response.headers["content-security-policy"]
        nonces.append(nonce)
    assert nonces[0] != nonces[1]
    assert "Systems &amp; Tools" in original.text and "2025-01-02 09:00 UTC" in original.text

    def change(sql, value):
        with closing(get_conn()) as conn, conn:
            conn.execute(sql, (value, board["name"]))
        seo.rebuild_seo_snapshot()
        return live_index.get(path).text.split('<article class="job-listing">')[1].split("</article>")[0]

    failed = change("UPDATE companies SET health_ok=? WHERE name=?", 0)
    assert "Try original link" in failed and "Direct Apply" not in failed
    seen = change("UPDATE jobs SET last_seen_at=? WHERE company_name=?", "2025-01-03T09:00:00Z")
    assert "2025-01-03 09:00 UTC" in seen and "2025-01-02" not in seen
    renamed = change("UPDATE jobs SET title=? WHERE company_name=?", "New <Engineer>")
    assert "New &lt;Engineer&gt;" in renamed and "Systems &amp; Tools" not in renamed
    moved = url.replace("Systems", "New")
    updated = change("UPDATE jobs SET url=? WHERE company_name=?", moved)
    assert moved in updated and url not in updated
    other = "https://careers.example.test/new"
    root = change("UPDATE companies SET career_url=? WHERE name=?", other)
    assert f'href="{other}"' in root and board["career_url"] not in root and "Job-specific link unavailable" in root


def test_partial_feed_retains_publication_evidence_and_grade_returns_on_recovery(live_index):
    from jobos.saas import alerts

    board = next(b for b in load_public_catalog() if b["ats_type"] == "smartrecruiters")
    path = "/companies/" + seo.canonical_slug(board["name"])
    role = _role(1, "Remote")
    for partial in (True, False):
        _persist_batch_results([({**board, "truncated": partial}, [role], True)])
        seo.rebuild_seo_snapshot()
        page = live_index.get(path).text
        assert f'First published {role["first_published_at"][:10]} UTC' in page
        assert ("Partial feed" in page) == partial and "Check failed" not in page
        assert ("Date grade A+" in page) == (not partial)
        assert ("Grade A+" in live_index.get(path + "/badge.svg").text) == (not partial)
        assert bool(alerts._fresh_jobs()) == (not partial)


def test_company_distinguishes_publication_update_and_unknown_without_using_first_seen(live_index):
    board = next(b for b in load_public_catalog() if b["name"] == "Stripe")
    roles = [{**_role(1, "Remote"), "first_published_at": "2025-01-03T01:00:00+05:30", "updated_at": "2025-02-01"},
             {**_role(2, "Remote"), "first_published_at": "", "updated_at": "2025-03-04", "posted_at": "2025-03-04"},
             {**_role(3, "Remote"), "first_published_at": "2025-02-30"},
             {**_role(4, "Remote"), "first_published_at": "2999-01-01"}]
    _persist_batch_results([(board, roles, True)])
    seo.rebuild_seo_snapshot()
    page = live_index.get("/companies/stripe").text
    assert page.count("First published ") == 1 and "First published 2025-01-02 UTC" in page
    assert "Updated 2025-02-01" in page and "Updated 2025-03-04 UTC · Publication date unknown" in page
    assert "UPDATE ONLY" in page and page.count("AGE UNKNOWN") == 2
    assert "2999-01-01" not in page and "2025-02-30" not in page
    assert 'href="#company-alerts"' not in page  # No delivery provider in this guest-only install.


def test_directory_hubs_metadata_and_sitemap_are_snapshot_only(live_index, monkeypatch):
    boards = {b["name"]: b for b in load_public_catalog()}
    roles = [_role(i, loc) for i, loc in enumerate(["Remote - India", "Remote - London", "New York"] * 5
                                                    + ["Singapore", "Toronto", "Dubai"])]
    roles[0]["title"] = 'Software Engineer </script> & "test"'
    roles.append({**_role(100, "London"), "url": "https://example.test/?ghostless_seed=1"})
    _persist_batch_results([(boards["Stripe"], roles, True), (boards["Wise"], [_role(99, "Paris")], True)])
    with closing(get_conn()) as conn, conn:
        conn.execute("UPDATE companies SET health_ok=0 WHERE name='Wise'")
        conn.execute("UPDATE companies SET last_checked_at='2999-01-01' WHERE name='Stripe'")
    seo.rebuild_seo_snapshot()
    monkeypatch.setattr(seo, "get_conn", lambda: pytest.fail("SEO page read SQLite"))
    europe = live_index.get("/api/jobs/hubs/europe").json()
    assert europe["total_open"] == 6 and {j["location"] for j in europe["jobs"]} == {"Remote - London", "Paris"}
    assert live_index.get("/api/jobs/hubs/india").json()["total_open"] == 5
    assert live_index.get("/api/jobs/hubs/remote").json()["total_open"] == 10
    assert live_index.get("/api/companies/stripe").json()["total_open"] == 18
    headers = {"Host": "spoof.invalid", "X-Forwarded-Host": "spoof.invalid"}
    res = live_index.get("/sitemap.xml", headers=headers)
    urls = ET.fromstring(res.content).findall("s:url", NS)
    assert len(urls) == 14
    assert "https://jobs.example.test/report</loc>" in res.text
    assert "/companies/stripe" in res.text and "/companies/wise" not in res.text and "spoof" not in res.text
    titles, descriptions = set(), set()
    for entry in urls:
        assert entry.findtext("s:lastmod", namespaces=NS) <= datetime.now(UTC).date().isoformat()
        url = entry.findtext("s:loc", namespaces=NS)
        response = live_index.get(url + "?utm_source=x", headers=headers)
        assert response.status_code == 200
        assert "noindex" not in response.text
        page = PageMetadata(response.text)
        assert page.values("link", "rel", "canonical", "href") == [url]
        assert page.values("meta", "property", "og:url") == [url]
        image = url + "/card.png" if url.endswith(("/report", "/companies/stripe", "/internships")) else "https://jobs.example.test/og-image.png"
        assert page.values("meta", "name", "twitter:image") == [image]
        assert page.values("meta", "property", "og:image") == [image]
        assert response.headers["x-frame-options"] == "DENY"
        assert "connect-src 'self'" in response.headers["content-security-policy"]
        titles.add(page.title)
        descriptions.update(page.values("meta", "name", "description"))
        if url.startswith(("https://jobs.example.test/jobs", "https://jobs.example.test/companies")):
            assert "automated heuristics" in response.text
            assert not any(phrase in response.text.lower() for phrase in (
                "fake jobs", "zero ghost jobs", "confirmed fake", "scam", "fraudulent", "ghostless_seed="))
            schemas = {json.loads(s)["@type"] for s in page.schemas}
            assert {"CollectionPage", "BreadcrumbList", "ItemList"} <= schemas
            assert "JobPosting" not in schemas
            if url.endswith("/stripe"):
                assert "Organization" in schemas and r"\u003c/script\u003e \u0026" in response.text
                assert "Search &amp; filter Stripe" in response.text and "&amp;scout=1" in response.text
    assert len(titles) == len(descriptions) == len(urls)
    for path in ("/companies/wise", "/companies/stripe?page=2", "/jobs/india?loc=us"):
        assert 'content="noindex, follow"' in live_index.get(path).text
    for path in ("/companies", "/companies/stripe", "/jobs", "/jobs/india", "/api/companies/stripe",
                 "/api/jobs/hubs/remote", "/sitemap.xml", "/og-image.png", "/report", "/api/report",
                 "/report/card.png", "/companies/stripe/card.png", "/api/ghost-index.csv"):
        res = live_index.get(path)
        assert res.headers["etag"].startswith('W/"')
        assert "set-cookie" not in res.headers and "Cookie" not in res.headers.get("vary", "")
        if res.headers["content-type"].startswith("text/html"):
            assert res.headers["cache-control"] == "private, no-cache"
        elif path != "/og-image.png":
            assert res.headers["cache-control"] == "public, max-age=900, stale-while-revalidate=3600"
        cached = live_index.get(path, headers={"If-None-Match": res.headers["etag"]})
        assert cached.status_code == 304 and not cached.content
    monkeypatch.setenv("PUBLIC_BASE_URL", "https://new.example")
    assert "https://new.example/companies/stripe" in live_index.get("/sitemap.xml").text


@pytest.mark.parametrize("missing", [True, False], ids=["absent", "empty"])
def test_sitemap_omits_noindex_reports_but_keeps_directory_hubs(live_index, monkeypatch, missing):
    if missing:
        monkeypatch.setattr(seo, "_SNAPSHOT", None)
    root = ET.fromstring(live_index.get("/sitemap.xml").content)
    urls = {loc.text for loc in root.findall("s:url/s:loc", NS)}
    for path in ("/report", "/internships", "/jobs", "/companies"):
        response = live_index.get(path)
        assert response.status_code == 200
        page = PageMetadata(response.text)
        url = "https://jobs.example.test" + path
        assert page.values("link", "rel", "canonical", "href") == [url]
        if path in {"/report", "/internships"}:
            assert page.values("meta", "name", "robots") == ["noindex, follow"]
            assert url not in urls
        else:
            assert "noindex" not in response.text and url in urls


def test_internships_sitemap_entry_follows_page_indexability(live_index):
    stripe = next(b for b in load_public_catalog() if b["name"] == "Stripe")
    roles = [_role(i, "London") for i in range(6)]
    _persist_batch_results([(stripe, roles, True)])
    seo.rebuild_seo_snapshot()
    assert "/companies/stripe</loc>" in live_index.get("/sitemap.xml").text
    assert "/internships</loc>" not in live_index.get("/sitemap.xml").text
    assert 'content="noindex, follow"' in live_index.get("/internships").text

    roles[0]["title"] = "Software Engineer Intern"
    _persist_batch_results([(stripe, roles, True)])
    seo.rebuild_seo_snapshot()
    assert "/internships</loc>" in live_index.get("/sitemap.xml").text
    assert "noindex" not in live_index.get("/internships").text


def test_company_and_hub_json_flag_jobs_the_latest_check_did_not_confirm(live_index, monkeypatch):
    stripe = next(b for b in load_public_catalog() if b["name"] == "Stripe")
    roles = [_role(i, "Pune") for i in range(2)]
    earlier = datetime.now(UTC) - timedelta(hours=1)
    with monkeypatch.context() as clock:
        clock.setattr("jobos.live_index.utc_now", lambda: earlier.strftime("%Y-%m-%dT%H:%M:%SZ"))
        _persist_batch_results([(stripe, roles, True)])

    def flags():
        seo.rebuild_seo_snapshot()
        search = {j["url"]: j for j in live_index.get("/api/jobs?company=Stripe&one_per_company=false").json()["items"]}
        result = []
        for path in ("/api/companies/stripe", "/api/jobs/hubs/india"):
            for job in live_index.get(path).json()["jobs"]:
                assert job["freshness_tier"] == "FRESH" and job["days_open"] == 0
                assert job["source_retained"] == search[job["url"]]["source_retained"]
                assert job["source_window_unknown"] == search[job["url"]]["source_window_unknown"] == 0
                result.append((path, job["url"][-1], job["source_retained"]))
        return sorted(result)

    assert flags() == [(p, str(i), 0) for p in ("/api/companies/stripe", "/api/jobs/hubs/india") for i in range(2)]
    _persist_batch_results([({**stripe, "truncated": True}, roles[:1], True)])
    assert flags() == [(p, str(i), i) for p in ("/api/companies/stripe", "/api/jobs/hubs/india") for i in range(2)]
    _persist_batch_results([(stripe, [], False)])
    assert flags() == [(p, str(i), 1) for p in ("/api/companies/stripe", "/api/jobs/hubs/india") for i in range(2)]

    workday = next(b for b in load_public_catalog() if b["ats_type"] == "workday")
    slug = seo.canonical_slug(workday["name"])
    _persist_batch_results([({**workday, "truncated": True}, [_role(i, "Remote") for i in range(2)], True)])
    with closing(get_conn()) as conn, conn:
        # A restored partial window cannot say which rows the latest check covered.
        conn.execute("UPDATE jobs SET window_seen=NULL WHERE company_name=?", (workday["name"],))
    seo.rebuild_seo_snapshot()
    search = live_index.get("/api/jobs", params={"company": workday["name"], "one_per_company": "false"}).json()["items"]
    company = {j["url"]: j for j in live_index.get(f"/api/companies/{slug}").json()["jobs"]}
    assert len(search) == len(company) == 2
    assert [(j["source_window_unknown"], j["source_retained"]) for j in search] == [(1, 1), (1, 1)]
    assert all((company[j["url"]]["source_retained"], company[j["url"]]["source_window_unknown"])
               == (j["source_retained"], j["source_window_unknown"]) for j in search)


def test_report_age_boundaries_platform_medians_and_full_csv(live_index):
    boards = {b["name"]: b for b in load_public_catalog()}
    now = datetime.now(UTC)
    jobs = []
    for i, (days, gap) in enumerate([(0, 0), (3, 0), (4, 0), (7, 0), (21, 0), (22, 0),
                                     (45, 20), (45, 21), (46, 21), (1051, 0)]):
        published = now - timedelta(days=days)
        jobs.append({**_role(i, "Remote"), "first_published_at": published.isoformat(),
                     "updated_at": (published + timedelta(days=gap)).isoformat()})
    jobs.append({**_role(30, "Remote"), "first_published_at": ""})
    jobs.append({**_role(31, "Remote"), "url": "https://example.test/?ghostless_seed=1"})
    other = next(b for b in boards.values() if b["ats_type"] == boards["Stripe"]["ats_type"] and b["name"] != "Stripe")
    _persist_batch_results([(boards["Stripe"], jobs, True), (other, [_role(99, "Paris")], True)])
    snap = seo.rebuild_seo_snapshot()
    report = live_index.get("/api/report").json()
    assert (report["total_roles"], report["active_companies"]) == (12, 2)
    assert [report[k] for k in ("fresh_72h_count", "active_count", "aging_count", "refreshed_under45_count",
                               "stale_over45_count", "unknown_count")] == [3, 3, 2, 1, 2, 1]
    assert report["fresh_count"] == 5 and report["fresh_pct"] == 41.7
    assert report["stale_over45_pct"] == 16.7 and report["refreshed_under45_pct"] == 8.3
    assert report["ghost_count"] == snap.report.ghost_count == 3
    assert [row["slug"] for row in report["freshest"]] == ["stripe"]
    assert [row["slug"] for row in report["longest_sitting"]] == ["stripe"]
    platform = next(p for p in report["platforms"] if p["ats_type"] == boards["Stripe"]["ats_type"])
    assert len(report["platforms"]) == 5
    assert (platform["board_count"], platform["total_roles"], platform["median_days_open"]) == (2, 12, 21)
    assert (platform["fresh_pct"], platform["stale_over45_pct"]) == (41.7, 16.7)
    company = live_index.get("/api/companies/stripe").json()
    assert company["stale_over45_count"] + company["refreshed_under45_count"] == company["ghost_count"] == 3
    assert company["stale_over45_pct"] == 18.2 and company["refreshed_under45_pct"] == 9.1
    page = live_index.get("/report").text
    assert "12 active roles audited directly across 2 public company ATS feeds" in page
    assert "evergreen" in page and "HRIS" in page and "automated ATS timestamp heuristics" in page
    assert "onclick=" not in page and "onclick=" not in live_index.get("/companies/stripe").text
    csv_response = live_index.get("/api/ghost-index.csv")
    assert csv_response.headers["content-type"].startswith("text/csv")
    records = list(csv.DictReader(io.StringIO(csv_response.text)))
    assert len(records) == 2 and sum(int(r["total_open"]) for r in records) == report["total_roles"]
    assert next(r for r in records if r["slug"] == "stripe")["refreshed_under45_count"] == "1"


def test_report_and_company_cards_follow_only_published_snapshots(live_index, monkeypatch):
    board = next(b for b in load_public_catalog() if b["name"] == "Stripe")
    _persist_batch_results([(board, [_role(1, "Paris")], True)])
    seo.rebuild_seo_snapshot()
    paths = ["/companies/stripe/card.png", "/report/card.png"]
    originals = [live_index.get(path) for path in paths]
    for png in originals:
        assert png.status_code == 200 and png.headers["content-type"] == "image/png"
        assert png.content[:8] == b"\x89PNG\r\n\x1a\n" and png.content[12:16] == b"IHDR"
        assert struct.unpack(">II", png.content[16:24]) == (1200, 630)
    assert originals[0].content != originals[1].content
    _persist_batch_results([(board, [_role(1, "Paris"), _role(2, "Hyderabad")], True)])
    with monkeypatch.context() as cached:
        cached.setattr(seo.cards, "encode_png", lambda rows: pytest.fail("card re-rendered within one snapshot"))
        for path, original in zip(paths, originals, strict=True):
            assert live_index.get(path).content == original.content
        assert live_index.get("/api/report").json()["total_roles"] == 1
    seo.rebuild_seo_snapshot()
    assert live_index.get("/api/report").json()["total_roles"] == 2
    for path, original in zip(paths, originals, strict=True):
        updated = live_index.get(path, headers={"If-None-Match": original.headers["etag"]})
        assert updated.status_code == 200 and updated.content != original.content


def test_publication_releases_rendered_older_snapshots_even_after_late_reads(live_index, monkeypatch):
    board = next(b for b in load_public_catalog() if b["name"] == "Stripe")
    paths = ("/sitemap.xml", "/companies/stripe/card.png", "/report/card.png")

    def fetch():
        # Keep sitemap lastmod stable across UTC midnight; snapshots still use real publication times.
        with monkeypatch.context() as clock:
            clock.setattr(seo, "utc_now", lambda: "2026-01-01T12:00:00Z")
            responses = [live_index.get(path) for path in paths]
        assert [response.status_code for response in responses] == [200] * len(paths)
        return [response.content for response in responses]

    _persist_batch_results([(board, [_role(1, "Paris")], True)])
    seo.rebuild_seo_snapshot()
    old = seo.get_seo_snapshot()
    released = weakref.ref(old.ext_index)
    first = fetch()
    with monkeypatch.context() as cached:
        cached.setattr(seo.cards, "encode_png", lambda rows: pytest.fail("card re-rendered within one snapshot"))
        assert fetch() == first

    _persist_batch_results([(board, [_role(1, "Paris"), _role(2, "Hyderabad")], True)])
    seo.rebuild_seo_snapshot()
    with monkeypatch.context() as late:
        late.setattr(seo, "get_seo_snapshot", lambda snapshot=old: snapshot)
        assert fetch() == first
    del old
    gc.collect()
    assert released() is None

    current = fetch()
    with monkeypatch.context() as cached:
        cached.setattr(seo.cards, "encode_png", lambda rows: pytest.fail("card re-rendered within one snapshot"))
        assert fetch() == current


def test_report_limits_rankings_but_not_download_and_keeps_undated_roles(live_index):
    boards = load_public_catalog()[:12]
    now = datetime.now(UTC)
    batch = []
    for i, board in enumerate(boards):
        roles = []
        for j in range(10):
            stamp = (now - timedelta(days=i * 100 + j)).isoformat() if i != 11 else ""
            roles.append({**_role(10 * i + j, "London"), "first_published_at": stamp})
        batch.append((board, roles, True))
    _persist_batch_results(batch)
    seo.rebuild_seo_snapshot()
    report = live_index.get("/api/report").json()
    assert report["unknown_count"] == 10 and report["active_companies"] == 12
    assert len(report["freshest"]) == len(report["longest_sitting"]) == 10
    assert report["freshest"][0]["name"] == boards[0]["name"]
    assert [r["name"] for r in report["longest_sitting"]] == [b["name"] for b in boards[10:0:-1]]
    assert "1,004.5d" in live_index.get("/report").text
    assert len(list(csv.DictReader(io.StringIO(live_index.get("/api/ghost-index.csv").text)))) == 12


def test_student_radar_and_embeddable_badges(live_index):
    board = next(b for b in load_public_catalog() if b["name"] == "Stripe")
    names = ["Software Engineer Intern", "Engineering Internship", "Engineer Co-op", "New Grad Engineer",
             "UNIVERSITY GRAD Engineer", "Campus Engineer", "Internal Engineer", "International Engineer"]
    roles = [{**_role(i, "London"), "title": title} for i, title in enumerate(names)]
    roles[3]["first_published_at"] = (datetime.now(UTC) - timedelta(days=50)).isoformat()
    _persist_batch_results([(board, roles, True)])
    snap = seo.rebuild_seo_snapshot()
    assert snap.internships.total_open == 6 and snap.internships.fresh_count == 5
    assert snap.internships.graduate_rate == "50.0%"
    page = live_index.get("/internships").text
    assert "5 of 6 internship and new-grad roles" in page
    badge = ET.fromstring(live_index.get("/internships/badge.svg").content)
    assert badge.attrib["aria-label"] == "Tech internships & new grads: 5 of 6 fresh ≤7d"
    assert page.count('data-event="apply"') == 5 and "Internal Engineer" not in page
    assert "https://jobs.example.test/internships/card.png" in page and "Alert me free" in page
    assert '/internships</loc>' in live_index.get("/sitemap.xml").text
    for path in ("/companies/stripe", "/jobs/europe"):
        assert 'data-event="apply"' in live_index.get(path).text
    for path in ("/companies/stripe", "/report", "/internships"):
        html = live_index.get(path).text
        assert "Embed live badge" in html and 'data-event="share_card"' in html and 'data-event="copy_summary"' in html
        assert f"https://jobs.example.test{path}/badge.svg" in html
        badge = live_index.get(path + "/badge.svg")
        assert badge.headers["content-type"] == "image/svg+xml; charset=utf-8"
        assert badge.headers["cache-control"] == "public, max-age=1800, stale-while-revalidate=3600"
        assert ET.fromstring(badge.content).tag == "{http://www.w3.org/2000/svg}svg"
        assert live_index.get(path + "/badge.svg", headers={"If-None-Match": badge.headers["etag"]}).status_code == 304
        assert not badge.cookies and "script" not in badge.text.lower()
    assert "Grade" in live_index.get("/companies/stripe/badge.svg").text
    assert "Median" in live_index.get("/companies/stripe/badge.svg?metric=age").text
    assert "Grade" not in live_index.get("/companies/stripe/badge.svg?metric=fresh").text
    assert live_index.get("/companies/not-in-index/badge.svg").status_code == 404
    png = live_index.get("/internships/card.png")
    assert png.content[:8] == b"\x89PNG\r\n\x1a\n" and struct.unpack(">II", png.content[16:24]) == (1200, 630)
    rss = ET.fromstring(live_index.get("/api/feed.xml?segment=internships&freshness=7d").content)
    assert len(rss.findall("./channel/item")) == 5
    assert "segment=internships" in rss.find("./channel/{http://www.w3.org/2005/Atom}link").attrib["href"]


def test_student_radar_ranks_observed_roles_but_keeps_earlier_date_signals(live_index, monkeypatch):
    from jobos.scanner import parse_jobs_from_response

    boards = load_public_catalog()
    board = next(b for b in boards if b["ats_type"] == "workday")
    peer = next(b for b in boards if b["ats_type"] == "greenhouse")
    postings = [{"title": f"Software Engineer Intern {i}", "externalPath": f"/job/India/Intern_R{i}", "postedOn": label}
                for i, label in enumerate(("Posted Today", "Posted Yesterday", "Posted 3 Days Ago", "Posted 7 Days Ago"))]
    roles = parse_jobs_from_response("workday", board, {"jobPostings": postings}, 200, strict=True)
    other = [{**_role(i, "London"), "title": f"New Grad Engineer {i}"} for i in range(5)]
    other[-1]["first_published_at"] = (datetime.now(UTC) - timedelta(days=14)).isoformat()
    previous = datetime.now(UTC) - timedelta(hours=1)
    with monkeypatch.context() as clock:
        clock.setattr("jobos.live_index.utc_now", lambda: previous.strftime("%Y-%m-%dT%H:%M:%SZ"))
        _persist_batch_results([(board, roles, True)])
    _persist_batch_results([({**board, "truncated": True}, roles[:3], True), (peer, other, True)])
    radar = seo.rebuild_seo_snapshot().internships
    assert (radar.total_open, radar.fresh_count) == (9, 8)
    page = live_index.get("/internships").text
    rankings = page.split('<div class="rankings">')[1]
    assert "75.0%" in rankings and "1 unconfirmed" in rankings
    assert rankings.index("4 recent / 5 indexed") < rankings.index("3 recent / 4 indexed")
    assert "<strong>1d</strong>" in rankings  # Median of 0, 1, 3, not the retained 7-day signal.
    assert "7 seen in the latest check, 1 unconfirmed" in page
    assert page.count("Availability unconfirmed") == 1 and roles[-1]["url"] in page
    badge = live_index.get("/internships/badge.svg")
    assert "7 seen in the latest check, 1 unconfirmed" in ET.fromstring(badge.content).attrib["aria-label"]

    _persist_batch_results([(board, [], False)])
    assert seo.rebuild_seo_snapshot().internships.fresh_count == 8
    failed = live_index.get("/internships").text
    assert "4 seen in the latest check, 4 unconfirmed" in failed
    assert failed.count("Latest source check failed") == 4 and all(r["url"] in failed for r in roles)
    assert f'/companies/{seo.canonical_slug(board["name"])}"' not in failed.split('<div class="rankings">')[1]
    assert live_index.get("/internships/badge.svg", headers={"If-None-Match": badge.headers["etag"]}).status_code == 200

    _persist_batch_results([(board, roles, True)])
    seo.rebuild_seo_snapshot()
    recovered = live_index.get("/internships").text
    assert "4 recent / 4 indexed" in recovered and "Try original link" not in recovered
    assert recovered.count("Publication date unconfirmed") == 4


def test_student_radar_does_not_rank_earlier_or_minimum_ages_as_current(live_index, monkeypatch):
    board = next(b for b in load_public_catalog() if b["ats_type"] == "workday")
    role = dict(title="Software Engineer Intern", url=board["career_url"] + "/job/India/Intern_R1",
                first_published_at="", posted_at="Posted Today", age_days_fallback=0)
    with monkeypatch.context() as clock:
        clock.setattr("jobos.live_index.utc_now", lambda: "2025-01-02T09:00:00Z")
        _persist_batch_results([(board, [role], True)])
    minimum = {**role, "title": "Embedded Intern", "url": board["career_url"] + "/job/India/Intern_R2",
               "posted_at": "Posted 30+ Days Ago", "age_days_fallback": 30, "age_clamped": True}
    _persist_batch_results([({**board, "truncated": True}, [minimum], True)])
    seo.rebuild_seo_snapshot()
    page = live_index.get("/internships").text
    assert "0 seen in the latest check, 1 unconfirmed" in page
    assert "Try original link" in page and role["url"] in page
    assert page.count("No qualifying listings in this snapshot.") == 2


def test_student_recent_counts_exclude_first_sighting_minimums():
    def card(title, days, clamped):
        return seo.JobCard(title, "NVIDIA", "Hyderabad", f"https://example.test/{days}", "ACTIVE", days, None, "", "",
                           "workday", age_clamped=clamped, _workday_label="Posted Yesterday" if clamped else "Posted 2 Days Ago")
    ordinary, minimum = card("Software Engineer Intern", 2, False), card("Embedded Intern", 4, True)
    stats = seo._student_stats([("nvidia", ordinary), ("nvidia", minimum)])
    assert stats.total_open == 2 and stats.fresh_count == 1 and stats.jobs == (ordinary,)

def test_india_student_ingestion_search_and_ranking(live_index):
    from jobos.scanner import parse_jobs_from_response

    catalog = {b["name"]: b for b in load_public_catalog()}
    for name, ats in (("HighRadius", "greenhouse"), ("Agoda", "greenhouse"), ("Tekion", "ashby"), ("Zenoti", "greenhouse")):
        assert catalog[name]["ats_type"] == ats and catalog[name]["slug"] == name.lower()
    cities = ["Noida", "Bengaluru", "Bangalore", "Gurugram", "Gurgaon", "Hyderabad", "Mumbai", "Pune",
              "Chennai", "Delhi", "Kolkata", "IN", "India"]
    sources = []
    for name in ("Paytm", "Meesho", "Zeta"):
        board = catalog[name]
        assert board["url"] == f"https://api.lever.co/v0/postings/{name.lower()}?mode=json"
        jobs = [
            {"text": f"{['Intern', 'Internship', 'Interns'][i % 3]} - Operations {i}",
             "categories": {"location": city}, "hostedUrl": f"https://jobs.lever.co/{board['slug']}/{i}",
             "createdAt": int(datetime.now(UTC).timestamp() * 1000)} for i, city in enumerate(cities)
        ]
        jobs[0]["categories"] = {"location": "Remote", "allLocations": ["Remote", "Noida"]}
        jobs[-1].update(country="in", categories={"location": "Remote"})
        parsed = parse_jobs_from_response("lever", board, json.dumps(jobs), 200)
        sources.append((board, parsed, True))
    tech = [{**_role(i, "India"), "title": title} for i, title in enumerate((
        "Senior Manufacturing Engineer, Electrical Systems", "Engineering Manager - Internal Systems",
        "Senior Product Manager - International", "Heat Pump Mechanical Engineering Intern",
    ))]
    swe = [{**_role(9, "Noida"), "title": "Software Engineer Intern"}]
    _persist_batch_results([*sources, (catalog["Agoda"], tech, True), (catalog["Zenoti"], swe, True)])
    snap = seo.rebuild_seo_snapshot()
    result = live_index.get("/api/jobs?q=intern&loc=india&page_size=100&sort=freshest").json()
    assert result["total"] == len(cities) * 3 + 2  # General search keeps genuine non-tech internships.
    assert snap.internships.total_open == 1
    assert not any("Internal" in row["title"] or "International" in row["title"] for row in result["items"])
    assert snap.internships.jobs[0].title == result["items"][0]["title"] == "Software Engineer Intern"
    for grouped in ("true", "false"):
        jobs = live_index.get(f"/api/jobs?one_per_company={grouped}&sort=freshest").json()["items"]
        assert jobs[0]["title"] == "Software Engineer Intern"
    assert live_index.get("/api/jobs?q=manufacturing").json()["total"] == 1
    assert live_index.get("/api/jobs?q=international").json()["total"] == 1


def test_india_student_feed_and_radar_include_technical_interns_only(live_index):
    from jobos.saas import alerts
    from jobos.scanner import parse_jobs_from_response

    catalog = {b["name"]: b for b in load_public_catalog()}
    sources = []
    for name, titles in (
        ("Analog Devices", ["Embedded Intern", "Embedded Intern", "Embedded Marketing Intern", "Embedded Apprentice",
                            "Junior Embedded", "Embedded Finance Intern", "Embedded Intern Program Manager"]),
        ("Micron Technology", ["Intern - DRAM PE", "Intern - PE", "Intern - DRAM PE Sales", "DRAM PE Apprentice",
                               "Intern - DRAM People", "Intern - Private Equity"]),
    ):
        board = catalog[name]
        postings = [{"title": title, "externalPath": f"/job/India/Role_R{i}", "locationsText": "Bengaluru, India",
                     "postedOn": "Posted 7 Days Ago"} for i, title in enumerate(titles)]
        for i, label in enumerate(("", "Posted 8 Days Ago", "Posted 30+ Days Ago"), 10):
            postings.append({"title": f"{titles[0]} {i}", "externalPath": f"/job/India/Role_R{i}",
                             "locationsText": "Bengaluru, India", "postedOn": label})
        if name == "Micron Technology":
            postings[0]["postedOn"] = "Posted Today"
        jobs = parse_jobs_from_response("workday", board, {"jobPostings": postings}, 200, strict=True)
        sources.append((board, jobs, True))
    _persist_batch_results(sources)
    seo.rebuild_seo_snapshot()
    expected = ["Embedded Intern", "Intern - DRAM PE"]
    rss = ET.fromstring(live_index.get("/api/feed.xml?loc=india&segment=internships&freshness=7d").content)
    items = rss.findall("./channel/item")
    assert sorted(item.findtext("title").split(": ", 1)[1] for item in items) == expected
    assert all(item.find("pubDate") is None for item in items)
    assert alerts._fresh_jobs() == []  # Workday relative ages are not email publication evidence.
    html = live_index.get("/internships").text
    assert html.count('class="job-listing"') == 2
    assert all(html.count(f"<h3>{title}</h3>") == 1 for title in expected)


def test_real_social_card_and_gated_posting_schema(client):
    png = client.get("/og-image.png")
    assert png.headers["content-type"] == "image/png" and png.content[:8] == b"\x89PNG\r\n\x1a\n"
    assert struct.unpack(">II", png.content[16:24]) == (1200, 630)
    raw = zlib.decompress(png.content[41:-16])

    def pixel(x, y):
        start = (20 + y) * (1 + 3 * 1200) + 1 + 3 * (44 + x)
        return raw[start:start + 3].hex()

    assert pixel(52, 13) == "10b981"
    assert pixel(30, 15) == pixel(30, 40) == "f8fafc"
    assert pixel(30, 28) == "111827"
    job = dict(_role(1, "London"), company_name="Test", date_known=1, description_snippet="Build </script> & run")
    assert seo.emit_job_posting_jsonld({**job, "date_known": 0}) == ""
    assert seo.emit_job_posting_jsonld({**job, "description_snippet": ""}) == ""
    assert seo.emit_job_posting_jsonld({**job, "first_published_at": ""}) == ""
    assert json.loads(PageMetadata(seo.emit_job_posting_jsonld(job)).schema)["description"] == job["description_snippet"]


def test_age_median_includes_old_dates_not_unknowns_and_csv_is_safe(live_index):
    from jobos.ghost_xray import compute_company_grade
    from jobos.scanner import parse_age_days, parse_jobs_from_response

    board = next(b for b in load_public_catalog() if b["name"] == "Canonical")
    roles = [{**_role(days, "Remote"), "first_published_at": (datetime.now(UTC) - timedelta(days=days)).isoformat()}
             for days in (950, 1200)]
    _persist_batch_results([(board, roles, True)])
    seo.rebuild_seo_snapshot()
    [row] = live_index.get("/api/ghost-index?q=Canonical").json()["items"]
    assert (row["median_days_open"], row["ghost_pct"], row["fresh_pct"]) == (1075.0, 100.0, 0.0)
    assert parse_age_days("") is None and compute_company_grade(20, 70, 40) != "F"
    roles.extend([{**_role(i, "Remote"), "first_published_at": "", "title": prefix + "Software Engineer"}
                  for i, prefix in enumerate("=+-@")])
    _persist_batch_results([(board, roles, True)])
    seo.rebuild_seo_snapshot()
    row = live_index.get("/api/companies/canonical").json()
    assert row["median_days_open"] == 1075 and row["fresh_72h_count"] == 0
    for path in ("/companies/canonical", "/jobs/remote"):
        html = live_index.get(path).text
        assert 'aria-label="Fresh: 0, Active: 0, Aging: 0, Older / flagged: 2, Undated: 4"' in html
        assert "<dd>33.3%</dd>" in html and "<dd>1,075d</dd>" in html
        assert html.count("AGE UNKNOWN") == 4
        assert html.count('class="job-listing"') == (6 if path.startswith("/companies") else 4)
    jobs = live_index.get("/api/jobs?freshness=no_ghost").json()["items"]
    assert len(jobs) == 4 and all(j["days_open"] is None and not j["date_known"] for j in jobs)
    records = csv.DictReader(io.StringIO(live_index.get("/api/export/csv?min_score=0&freshness=no_ghost").text))
    assert {r["title"][:2] for r in records} == {"'=", "'+", "'-", "'@"}
    raw = json.dumps({"jobs": [{"title": "Software Engineer", "absolute_url": "javascript:bad()"}]})
    assert not parse_jobs_from_response("greenhouse", {}, raw, 200)


def test_probes_do_not_scan_index_and_funnel_is_cookieless(live_index, monkeypatch):
    from types import SimpleNamespace

    from jobos import server

    board = load_public_catalog()[0]
    _persist_batch_results([(board, [{"title": "Software Engineer", "url": "https://example.test/jobs/1"}], True)])
    seo.rebuild_seo_snapshot()
    monkeypatch.setattr(server, "time", SimpleNamespace(monotonic=lambda: 100.0))
    assert live_index.get("/readyz").status_code == 200
    with monkeypatch.context() as scoped:
        scoped.setattr(server, "get_conn", lambda: pytest.fail("probe opened database"))
        scoped.setattr(server.sqlite3, "connect", lambda *a, **kw: pytest.fail("probe opened database"))
        assert live_index.get("/livez").status_code == live_index.get("/readyz").status_code == 200
    events = ["filter_search", "scout_check", "saved_search", "signin_click", "pricing_view", "checkout_click", "seo_landing_cta"]
    for event in events:
        for ua, counted in (("Mozilla/5.0", True), ("Googlebot", False)):
            res = live_index.post("/api/events", headers={"User-Agent": ua, "Origin": "https://jobs.example.test"}, json={"event": event})
            assert res.json()["counted"] is counted and "set-cookie" not in res.headers
    counters = live_index.get("/api/stats/live").json()["events"]
    assert all(counters[name] == 1 for name in events)
