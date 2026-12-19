import json
from datetime import UTC, datetime
from html.parser import HTMLParser
from xml.etree import ElementTree as ET

import pytest
from fastapi.testclient import TestClient

from jobos.server import app

DEFAULT_BASE = "https://ghostless.whitebeach-f6053e4d.centralindia.azurecontainerapps.io"
NS = {"s": "http://www.sitemaps.org/schemas/sitemap/0.9"}


class PageMetadata(HTMLParser):
    def __init__(self, content):
        super().__init__()
        self.tags = []
        self.schema = ""
        self.title = ""
        self.current = None
        self.feed(content)

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        self.tags.append((tag, attrs))
        if tag == "title" or (tag == "script" and attrs.get("type") == "application/ld+json"):
            self.current = tag

    def handle_endtag(self, tag):
        if tag == self.current:
            self.current = None

    def handle_data(self, data):
        if self.current == "script":
            self.schema += data
        elif self.current == "title":
            self.title += data

    def values(self, tag, key, value, attribute="content"):
        return [attrs.get(attribute) for name, attrs in self.tags if name == tag and attrs.get(key) == value]


@pytest.fixture()
def client(monkeypatch):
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
        "User-agent: *\nAllow: /\nDisallow: /api/\nDisallow: /auth/\nDisallow: /healthz\n"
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
        canonical + "/", canonical + "/ghost-index",
    ]
    assert [url.findtext("s:priority", namespaces=NS) for url in urls] == ["1.0", "0.8"]
    for url in urls:
        assert url.findtext("s:changefreq", namespaces=NS) == "daily"
        assert url.findtext("s:lastmod", namespaces=NS) in {before, after}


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
        assert page.values("meta", "property", "og:image") == [canonical + "/og-image.svg"]
        assert page.values("meta", "name", "twitter:image") == [canonical + "/og-image.svg"]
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
        assert not [attrs for tag, attrs in page.tags if tag == "script" and "src" in attrs]
    assert pages[0].title != pages[1].title
    assert pages[0].values("meta", "name", "description") != pages[1].values("meta", "name", "description")


@pytest.mark.parametrize("path", ["/", "/ghost-index"])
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
