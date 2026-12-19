"""Read-only public directories. Each crawl publishes one immutable view of the index."""

from __future__ import annotations

import hashlib
import json
import os
import re
import statistics
import struct
import zlib
from collections import Counter, defaultdict
from collections.abc import Mapping
from contextlib import closing
from dataclasses import asdict, dataclass
from functools import lru_cache
from html import escape
from pathlib import Path
from types import MappingProxyType
from urllib.parse import quote, urlencode, urlsplit
from xml.sax.saxutils import escape as xml_escape

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response

from .db import active_db_path, get_conn, utc_now
from .ghost_xray import _safe_http_url, compute_company_grade, parse_iso_datetime
from .live_index import LIVE_INDEX_STATE, company_summaries
from .scanner import EUROPE_LOC_RE, INDIA_LOC_RE, REMOTE_LOC_RE, US_ONLY_RE

router = APIRouter()
SLUG = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,79}")
REGIONS = {"india": "India", "us": "US", "europe": "Europe", "remote": "Remote"}
_RULES = (INDIA_LOC_RE, US_ONLY_RE, EUROPE_LOC_RE, REMOTE_LOC_RE)
_PUBLIC = Path(__file__).with_name("ui") / "public.html"
_DEFAULT_BASE = "https://ghostless.whitebeach-f6053e4d.centralindia.azurecontainerapps.io"
DISCLAIMER = (
    "Ghost X-Ray tiers (FRESH ≤3d, ACTIVE 4–21d, AGING 22–45d, GHOST &gt;45d or refreshed ≥21d after publish) "
    "are automated heuristics derived from public ATS timestamps. They reflect listing age and update "
    "patterns—not proof that a job is fake or unavailable. Always confirm active hiring on the employer’s career site."
)


def _public_base_url() -> str:
    value = os.environ.get("PUBLIC_BASE_URL", _DEFAULT_BASE).strip().rstrip("/")
    error = "PUBLIC_BASE_URL must be an absolute HTTP(S) URL without credentials, query, or fragment"
    try:
        parsed = urlsplit(value)
        if (parsed.scheme not in {"http", "https"} or not parsed.hostname or parsed.username is not None
                or "?" in value or "#" in value or "\\" in value
                or any(char.isspace() or ord(char) < 32 or ord(char) == 127 for char in value)):
            raise ValueError(error)
        _ = parsed.port
    except ValueError as exc:
        raise ValueError(error) from exc
    return value


def canonical_slug(name: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", name.lower().replace("&", "and")).strip("-")


@lru_cache(maxsize=1)
def theme_head() -> str:
    return _PUBLIC.with_name("theme.html").read_text(encoding="utf-8")


THEME_BUTTON = """<button id="themeBtn" type="button" aria-label="Toggle Light or Dark theme" onclick="toggleTheme()">
  <svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" aria-hidden="true">
    <g class="theme-sun"><circle cx="12" cy="12" r="4"/><path d="M12 2v2m0 16v2M4.93 4.93l1.41 1.41m11.32 11.32l1.41 1.41M2 12h2m16 0h2M4.93 19.07l1.41-1.41m11.32-11.32l1.41-1.41"/></g>
    <path class="theme-moon" d="M21 13a9 9 0 0 1-10-10 9 9 0 1 0 10 10Z"/>
  </svg></button>"""


def _monogram(name: str) -> str:
    value = 0
    for char in name.lower():
        value = (value * 31 + ord(char)) & 0xFFFFFFFF
    initials = "".join(word[0] for word in re.findall(r"[A-Za-z0-9]+", name))[:2].upper()
    return f'<span aria-hidden="true" class="monogram hue-{value % 6}">{initials or "•"}</span>'


def _source(ats: str) -> str:
    names = {"greenhouse": "Greenhouse", "ashby": "Ashby", "lever": "Lever", "smartrecruiters": "SmartRecruiters"}
    return names.get(ats.lower(), "Company ATS")


@dataclass(frozen=True, slots=True)
class JobCard:
    title: str
    company_name: str
    location: str
    url: str
    freshness_tier: str
    days_open: int | None
    updated_after: int | None
    work_mode: str
    salary_text: str
    ats_type: str


@dataclass(frozen=True, slots=True)
class CompanySeoRecord:
    name: str
    slug: str
    tier: str
    domain: str
    ats_type: str
    career_url: str
    health_ok: bool
    last_checked_at: str
    total_open: int
    fresh_72h_count: int
    active_count: int
    aging_count: int
    ghost_count: int
    median_days_open: float | None
    reposted_jobs: int
    health_grade: str
    jobs: tuple[JobCard, ...]
    fresh_tier_count: int


@dataclass(frozen=True, slots=True)
class RegionSeoRecord:
    name: str
    total_open: int
    fresh_72h_count: int
    ghost_pct: float
    company_count: int
    companies: tuple[str, ...]
    jobs: tuple[JobCard, ...]
    active_count: int
    aging_count: int
    ghost_count: int
    median_days_open: float | None
    health_grade: str


@dataclass(frozen=True, slots=True, eq=False)
class SeoSnapshot:
    database: Path
    generated_at: str
    total_jobs: int
    companies: Mapping[str, CompanySeoRecord]
    aliases: Mapping[str, str]
    regions: Mapping[str, RegionSeoRecord]


_SNAPSHOT: SeoSnapshot | None = None


def get_seo_snapshot() -> SeoSnapshot | None:
    snap = _SNAPSHOT
    return snap if snap and snap.database == active_db_path() else None


def rebuild_seo_snapshot() -> SeoSnapshot:
    global _SNAPSHOT
    by_company = defaultdict(list)
    by_region = defaultdict(list)
    counts = defaultdict(Counter)
    recent = defaultdict(Counter)
    tiers = defaultdict(Counter)
    ages = defaultdict(list)
    with closing(get_conn()) as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        rows = conn.execute("SELECT name, slug, tier, domain, ats_type, career_url, health_ok, last_checked_at"
                            " FROM companies ORDER BY tier, name").fetchall()
        aliases = {r[0].lower(): r[1] for r in conn.execute("SELECT alias, company_slug FROM company_slug_aliases")}
        slugs = {r["name"]: r["slug"] or canonical_slug(r["name"]) for r in rows}
        summaries = {r["company_name"]: r for r in company_summaries(conn, public=True)}
        for job in conn.execute("""
            SELECT company_name, title, location, region, work_mode, salary_text, ats_type, url, freshness_tier, days_open, date_known,
                   first_published_at, updated_at FROM jobs WHERE status='NEW' AND is_synthetic=0
            ORDER BY CASE freshness_tier WHEN 'FRESH' THEN 0 WHEN 'ACTIVE' THEN 1 WHEN 'AGING' THEN 2
                     WHEN 'GHOST' THEN 3 ELSE 4 END, days_open ASC NULLS LAST, fit_score DESC, job_hash"""):
            slug = slugs.get(job["company_name"])
            url = _safe_http_url(job["url"])
            if not slug or not url:
                continue
            tier = job["freshness_tier"] if job["date_known"] else "UNKNOWN"
            loc = job["location"] or ""
            pub, upd = (parse_iso_datetime(job[key]) for key in ("first_published_at", "updated_at"))
            gap = (upd - pub).days if pub and upd and upd > pub else None
            card = JobCard(job["title"], job["company_name"], loc, url, tier,
                           job["days_open"] if job["date_known"] else None, gap, job["work_mode"] or "",
                           job["salary_text"] or "", job["ats_type"] or "")
            if len(by_company[slug]) < 50:
                by_company[slug].append(card)
            for (region, label), rule in zip(REGIONS.items(), _RULES, strict=True):
                if not (job["region"] == label or rule.search(loc)
                        or (region == "remote" and (job["work_mode"] or "").lower() == "remote")):
                    continue
                tiers[region][tier] += 1
                if card.days_open is not None:
                    ages[region].append(card.days_open)
                    if tier in ("FRESH", "ACTIVE") and card.days_open <= 7:
                        tiers[region]["seven_days"] += 1
                if tier == "GHOST":
                    continue
                counts[region][slug] += 1
                if tier == "FRESH":
                    recent[region][slug] += 1
                if len(by_region[region]) < 50:
                    by_region[region].append(card)
        conn.execute("DELETE FROM company_ghost_stats")
        conn.executemany("INSERT INTO company_ghost_stats VALUES (?, ?)",
                         ((name, json.dumps(stats)) for name, stats in summaries.items()))
        conn.execute("UPDATE index_cache SET generation=generation+1, dirty=0 WHERE id=1")
    companies = {}
    for row in rows:
        name = row["name"]
        slug = slugs[name]
        if not SLUG.fullmatch(slug):
            continue
        stats = summaries.get(name, {})
        companies[slug] = CompanySeoRecord(
            name, slug, row["tier"], row["domain"] or "", row["ats_type"] or "", _safe_http_url(row["career_url"]),
            row["health_ok"] == 1, row["last_checked_at"] or "", stats.get("total_open", 0),
            stats.get("fresh_72h_count", 0), stats.get("active_count", 0), stats.get("aging_count", 0),
            stats.get("ghost_count", 0), stats.get("median_days_open"), stats.get("reposted_jobs", 0),
            stats.get("health_grade", "N/A"), tuple(by_company[slug]), stats.get("fresh_tier_count", 0),
        )
    regions = {}
    for region, label in REGIONS.items():
        total = counts[region].total()
        bucket = tiers[region]
        denominator = max(1, total + bucket["GHOST"])
        flagged_pct = round(100 * bucket["GHOST"] / denominator, 1)
        median = statistics.median(ages[region]) if ages[region] else None
        grade = compute_company_grade(round(100 * bucket["seven_days"] / denominator, 1), flagged_pct, median)
        top = sorted((s for s in counts[region] if s in companies),
                     key=lambda s: (-recent[region][s], -counts[region][s], s))
        regions[region] = RegionSeoRecord(
            label, total, recent[region].total(), flagged_pct, len(top), tuple(top[:20]), tuple(by_region[region]),
            bucket["ACTIVE"], bucket["AGING"], bucket["GHOST"], median, grade,
        )
    snap = SeoSnapshot(active_db_path(), utc_now(), sum(c.total_open for c in companies.values()),
                       MappingProxyType(companies), MappingProxyType(aliases), MappingProxyType(regions))
    _SNAPSHOT = snap
    return snap


def jsonld(schema: dict) -> str:
    safe = json.dumps({"@context": "https://schema.org", **schema}).replace(
        "&", "\\u0026").replace("<", "\\u003c").replace(">", "\\u003e")
    return f'<script type="application/ld+json">{safe}</script>'


def emit_job_posting_jsonld(job: dict) -> str:
    """Reserved for individual job pages, never list pages."""
    posted = parse_iso_datetime(job.get("first_published_at"))
    url = _safe_http_url(job.get("url"))
    description = (job.get("description_snippet") or "").strip()
    if not (posted and description and job.get("date_known") == 1 and url and job.get("title") and job.get("company_name")):
        return ""
    return jsonld({"@type": "JobPosting", "title": job["title"], "url": url, "datePosted": posted.date().isoformat(),
                   "description": description, "hiringOrganization": {"@type": "Organization", "name": job["company_name"]}})


@lru_cache(maxsize=1)
def _layout() -> str:
    return _PUBLIC.read_text(encoding="utf-8")


def public_page(path: str, title: str, description: str, content: str, *, extra: str = "", noindex: bool = False) -> str:
    from .saas.email import valid_address

    support = os.getenv("SAAS_SUPPORT_EMAIL", "").strip()
    if not valid_address(support):
        support = "harshkedia600@gmail.com"
    mailto = quote(support, safe="@.-_+")
    if path in {"/privacy", "/terms"}:
        content = content.replace("{{contact}}", f'<a href="mailto:{mailto}">{escape(support)}</a>')
    base = _public_base_url()
    url = base + path
    schema = {"@type": "CollectionPage" if path.startswith(("/companies", "/jobs")) else "WebPage",
              "url": url, "name": title, "description": description}
    fields = {
        "theme_head": theme_head(), "theme_button": THEME_BUTTON,
        "canonical": escape(url), "image": escape(base + "/og-image.png"), "description": escape(description),
        "title": escape(title), "content": content, "support": escape(support), "mailto": mailto,
        "metadata": jsonld(schema) + extra + ('<meta name="robots" content="noindex, follow">' if noindex else ""),
    }
    return re.sub(r"{{(\w+)}}", lambda m: fields[m[1]], _layout())


def _cached(request: Request, response: Response, ttl: int = 900) -> Response:
    etag = 'W/"' + hashlib.sha256(response.body).hexdigest()[:24] + '"'
    headers = {"ETag": etag, "Cache-Control": f"public, max-age={ttl}, stale-while-revalidate=3600"}
    tags = [t.strip().removeprefix("W/") for t in request.headers.get("if-none-match", "").split(",")]
    if "*" in tags or etag[2:] in tags:
        return Response(status_code=304, headers=headers)
    response.headers.update(headers)
    return response


def _cold(snap: SeoSnapshot | None) -> bool:
    return bool(os.getenv("JOBOS_LIVE_INDEX") == "1" and LIVE_INDEX_STATE["running"] and not (snap and snap.total_jobs))


@lru_cache(maxsize=2)
def _sitemap_xml(snap: SeoSnapshot | None, base: str, today: str, cold: bool) -> str:
    paths = {"/": "1.0", "/ghost-index": "0.8", "/companies": "0.8", "/jobs": "0.8",
             "/pricing": "0.7", "/privacy": "0.4", "/terms": "0.4"}
    entries = {path: (priority, today) for path, priority in paths.items()}
    for region in REGIONS:
        if not snap or cold or snap.regions[region].total_open >= 5:
            entries[f"/jobs/{region}"] = ("0.8", today)
    if snap:
        for c in snap.companies.values():
            if c.health_ok and c.total_open:
                checked = parse_iso_datetime(c.last_checked_at)
                date = checked.date().isoformat() if checked else snap.generated_at[:10]
                entries[f"/companies/{c.slug}"] = ("0.7", min(today, date))
    body = "".join(f"<url><loc>{xml_escape(base + path)}</loc><lastmod>{date}</lastmod>"
                   f"<changefreq>daily</changefreq><priority>{priority}</priority></url>"
                   for path, (priority, date) in entries.items())
    return ('<?xml version="1.0" encoding="UTF-8"?>\n'
            f'<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">{body}</urlset>')


def render_sitemap(request: Request) -> Response:
    snap = get_seo_snapshot()
    cold = _cold(snap)
    xml = _sitemap_xml(snap, _public_base_url(), utc_now()[:10], cold)
    return _cached(request, Response(xml, media_type="application/xml; charset=utf-8"), 60 if cold else 900)


def _region_links() -> str:
    return " · ".join(f'<a href="/jobs/{slug}">{label}</a>' for slug, label in REGIONS.items())


def _company_link(c: CompanySeoRecord) -> str:
    return f'<a href="/companies/{c.slug}">{escape(c.name)}</a>'


def _signal_counts(record: CompanySeoRecord | RegionSeoRecord) -> tuple[int, int]:
    """Regional lists omit flagged roles; charts cover the whole index with disjoint tiers."""
    if isinstance(record, RegionSeoRecord):
        return record.total_open + record.ghost_count, record.fresh_72h_count
    return record.total_open, record.fresh_tier_count


def _distribution(record: CompanySeoRecord | RegionSeoRecord, *, legend: bool = False) -> str:
    total, fresh = _signal_counts(record)
    unknown = total - fresh - record.active_count - record.aging_count - record.ghost_count
    buckets = [("fresh", "Fresh", fresh), ("active", "Active", record.active_count),
               ("aging", "Aging", record.aging_count), ("ghost", "Older / flagged", record.ghost_count)]
    if unknown > 0:
        buckets.append(("unknown", "Undated", unknown))
    label = ", ".join(f"{name}: {count:,}" for _, name, count in buckets)
    segments = "".join(f'<span class="fx-{key}" style="flex:{count}"></span>' for key, _, count in buckets)
    html = f'<div class="stack" role="img" aria-label="{label}">{segments}</div>'
    if legend:
        keys = "".join(f'<li class="signal fx-{key}">{name} {count:,}</li>' for key, name, count in buckets)
        html += f'<ul class="legend">{keys}</ul>'
    return html


def _stats(record: CompanySeoRecord | RegionSeoRecord, source: str, updated: str) -> str:
    total, fresh = _signal_counts(record)
    median = f"{record.median_days_open:g}d" if record.median_days_open is not None else "Unknown"
    flagged = f"{100 * record.ghost_count / total:.1f}%" if total else "—"
    grade = record.health_grade
    color = {"A+": "g-a", "A": "g-a", "B": "g-b", "C": "g-c", "N/A": "fx-unknown"}.get(grade, "g-f")
    checked = parse_iso_datetime(updated)
    stamp = f"Updated {checked:%b} {checked.day}, {checked.year}" if checked else "Update pending"
    metrics = [
        ("Active Open Roles", f"{total:,}"),
        ("Fresh ≤3d / Active", f"{fresh:,} / {record.active_count:,}"),
        ("Older / Flagged (%)", flagged),
        ("Median Listing Age", median),
    ]
    cards = "".join(f'<div class="stat"><dt>{label}</dt><dd>{value}</dd></div>' for label, value in metrics)
    return (f'<div class="source-meta">{_monogram(record.name)}<span class="badge">{escape(source)}</span>'
            f'<span class="grade-pill {color}">Date grade {escape(grade)}</span><span>{stamp}</span></div>'
            f'<dl class="stats">{cards}</dl>{_distribution(record, legend=True)}')


def _job_listing(job: JobCard) -> str:
    tier = job.freshness_tier
    if job.days_open is None or tier not in {"FRESH", "ACTIVE", "AGING", "GHOST"}:
        tier, age = "UNKNOWN", "AGE UNKNOWN"
    else:
        age = f"{'OLDER' if tier == 'GHOST' else tier} · {job.days_open}d"
    mode = (f'<span class="badge work-mode" title="Inferred from listing text; confirm with the employer">'
            f'{escape(job.work_mode)}</span>') if job.work_mode else ""
    place = job.location.removesuffix(f" ({job.work_mode})") if mode else job.location
    salary = f'<span class="badge">Posted salary: {escape(job.salary_text)}</span>' if job.salary_text else ""
    update = f'<span>Updated +{job.updated_after}d after publish</span>' if job.updated_after else ""
    return (
        f'<article class="job-listing"><div><h3>{escape(job.title)}</h3>'
        f'<p>{escape(job.company_name)} · {escape(place or "Location not listed")}</p>'
        f'<div class="listing-tags"><span class="badge signal fx-{tier.lower()}">{age}</span>{mode}'
        f'<span class="badge">{escape(_source(job.ats_type))}</span>{salary}{update}</div></div>'
        f'<a class="action primary apply-link" href="{escape(job.url)}" rel="noopener noreferrer nofollow" target="_blank" '
        f'aria-label="Direct Apply for {escape(job.title)} at {escape(job.company_name)} (opens in a new tab)">'
        'Direct Apply ↗</a></article>'
    )


def _list_schema(items: list[tuple[str, str]], kind: str = "ItemList") -> str:
    return jsonld({"@type": kind, "itemListElement": [
        {"@type": "ListItem", "position": i, "name": name, "item" if kind == "BreadcrumbList" else "url": url}
        for i, (name, url) in enumerate(items, 1)
    ]})


def _page(request: Request, title: str, description: str, body: str, items: list[tuple[str, str]],
          *, extra: str = "", thin: bool = False) -> Response:
    path = request.url.path
    base = _public_base_url()
    crumbs = [("Ghostless", base + "/")]
    if path.count("/") > 1:
        hub = path.rsplit("/", 1)[0]
        crumbs.append(("Companies" if hub == "/companies" else "Jobs", base + hub))
    crumbs.append((title, base + path))
    links = f'<nav aria-label="Explore"><a href="/companies">Companies</a> · <a href="/jobs">Jobs</a> · {_region_links()}</nav>'
    body += f'<p class="disclaimer">{DISCLAIMER}</p>{links}'
    meta = _list_schema(crumbs, "BreadcrumbList") + _list_schema(items) + extra
    noindex = thin or bool(set(request.query_params) & {"page", "loc", "freshness", "q", "sort", "company"})
    html = public_page(path, title, description, body, extra=meta, noindex=noindex)
    return _cached(request, HTMLResponse(html))


@router.get("/companies")
def companies(request: Request):
    snap = get_seo_snapshot()
    groups = defaultdict(list)
    items = []
    base = _public_base_url()
    for c in snap.companies.values() if snap else ():
        if c.total_open:
            groups[c.tier].append(c)
    body = '<p>Browse employer feeds by category, or compare dates in the <a href="/ghost-index">Ghost Index</a>.</p>'
    for tier, group in groups.items():
        body += f'<h2>{escape(tier)}</h2><div class="directory">'
        for c in sorted(group, key=lambda c: (-c.fresh_72h_count, c.name)):
            body += (f'<article><a class="directory-link" href="/companies/{c.slug}">{_monogram(c.name)}'
                     f'{escape(c.name)}</a><p>{escape(c.domain)} · {escape(_source(c.ats_type))}</p>'
                     f'<p><strong>{c.total_open:,}</strong> indexed · {c.fresh_tier_count:,} fresh ≤3d</p>'
                     f'{_distribution(c)}</article>')
            items.append((c.name, base + "/companies/" + c.slug))
        body += "</div>"
    if not items:
        body += "<p>No indexed openings yet. Please check back after the next refresh.</p>"
    return _page(request, "Companies hiring in tech", "Explore technology companies by category, see recent listings "
                 "from employer career feeds and compare public job date signals.", body, items)


@router.get("/jobs")
def jobs(request: Request):
    snap = get_seo_snapshot()
    base = _public_base_url()
    body = ('<p>Compare listing ages across employer feeds. Remote roles also appear in their geographic region.</p>'
            '<div class="directory hubs">')
    items = []
    for slug, label in REGIONS.items():
        region = snap.regions[slug] if snap else None
        items.append((label, base + "/jobs/" + slug))
        body += f'<article><a class="directory-link" href="/jobs/{slug}">{_monogram(label)}{label} jobs</a>'
        if region:
            body += (f'<p><strong>{region.total_open:,}</strong> unflagged roles · {region.company_count:,} companies'
                     f' · {region.fresh_72h_count:,} fresh ≤3d</p>{_distribution(region)}')
            body += '<div class="peers">' + "".join(_company_link(snap.companies[s]) for s in region.companies[:3]) + "</div>"
        body += "</article>"
    return _page(request, "Tech jobs by region", "Explore India, US, Europe and remote tech jobs, compare company "
                 "feeds and follow employer listings with Career Scout.", body + "</div>", items)


def _error(api: bool, cold: bool = False):
    headers = {"Cache-Control": "no-store"}
    if cold:
        headers["Retry-After"] = "60"
    message = "Index refreshing. Try again shortly." if cold else "Page not found"
    return (JSONResponse({"detail": message}, 503 if cold else 404, headers=headers) if api
            else HTMLResponse(f'<h1>{message}</h1><a href="/">Openings</a>', 503 if cold else 404, headers=headers))


@router.get("/companies/{slug}")
@router.get("/api/companies/{slug}")
@router.get("/jobs/{slug}")
@router.get("/api/jobs/hubs/{slug}")
def listing_page(request: Request, slug: str):
    path = request.url.path
    api = path.startswith("/api/")
    company = "/companies/" in path
    snap = get_seo_snapshot()
    if not SLUG.fullmatch(slug):
        return _error(api)
    key = slug.lower()
    if company and snap and key not in snap.companies:
        key = snap.aliases.get(key, key)
    if not snap or key not in (snap.companies if company else snap.regions):
        return _error(api)
    if key != slug:
        return RedirectResponse(path.rsplit("/", 1)[0] + "/" + key, 301)
    if _cold(snap):
        return _error(api, True)
    record = snap.companies[key] if company else snap.regions[key]
    if api:
        return _cached(request, JSONResponse({**asdict(record), "generated_at": snap.generated_at}))
    name = escape(record.name)
    extra = ""
    if isinstance(record, CompanySeoRecord):
        title = f"{record.name} tech jobs & listing dates"
        description = f"Explore {record.name} jobs, compare listing ages and recent updates, and follow openings directly from the employer’s career feed."
        params = {"company": record.name}
        thin = not record.health_ok or not record.total_open
        org = {"@type": "Organization", "name": record.name}
        if record.career_url:
            org["sameAs"] = record.career_url
        extra = jsonld(org)
        stats = _stats(record, _source(record.ats_type), record.last_checked_at)
        details = f"{record.reposted_jobs:,} listings with observed updates. An edit does not prove a repost."
        if not record.health_ok:
            details = "Last source check failed. Listings may be out of date. " + details
        peers = [c for c in snap.companies.values() if c.slug != key and c.total_open
                 and (c.tier == record.tier or (c.domain and c.domain == record.domain))][:6]
    else:
        title = f"{record.name} tech jobs"
        description = f"Browse {record.name} tech jobs from company career sites. Compare recent listings and date signals, then apply directly with the employer."
        params = {"loc": key}
        thin = record.total_open < 5
        stats = _stats(record, "Multiple ATS feeds", snap.generated_at)
        details = (f"Age signals cover all indexed listings. Excluding older / flagged listings leaves "
                   f"{record.total_open:,} roles at {record.company_count:,} companies.")
        peers = [snap.companies[s] for s in record.companies]
    query = urlencode(params, quote_via=quote)
    rss = escape(f"{_public_base_url()}/api/feed.xml?{query}&freshness=no_ghost")
    extra += f'<link rel="alternate" type="application/rss+xml" href="{rss}">'
    body = f"""{stats}
        <div class="cta"><a class="action primary" data-event="seo_landing_cta" href="/?{escape(query)}&amp;freshness=no_ghost">Search &amp; filter {name} in Openings →</a>
        <a class="action" data-event="seo_landing_cta" href="/?{escape(query)}&amp;scout=1">Watch {name} in Career Scout</a>
        <a href="{rss}">RSS feed</a></div><p class="signal-summary">{details}</p><h2>Indexed roles</h2>"""
    items = []
    for job in record.jobs:
        items.append((job.title, job.url))
        body += _job_listing(job)
    if not items:
        body += "<p>No current listings to show. Check the employer’s site for availability.</p>"
    if peers:
        body += '<h2>Explore employers</h2><div class="peers">' + "".join(_company_link(c) for c in peers) + "</div>"
    return _page(request, title, description, body, items, extra=extra, thin=thin)


@lru_cache(maxsize=1)
def _png() -> bytes:
    """Draw the Ghostless wordmark and a listing card without a font or imaging dependency."""
    width, height = 1200, 630
    rows = [bytearray(b"\x00" + bytes((12, 20, 34)) * width) for _ in range(height)]

    def rect(x, y, w, h, color):
        for row in rows[y:y+h]:
            row[1+x*3:1+(x+w)*3] = bytes(color) * w

    blue, white = (61, 128, 255), (238, 243, 252)
    letters = {"G": (15, 16, 16, 23, 17, 17, 15), "H": (17, 17, 17, 31, 17, 17, 17),
               "O": (14, 17, 17, 17, 17, 17, 14), "S": (15, 16, 16, 14, 1, 1, 30),
               "T": (31, 4, 4, 4, 4, 4, 4), "L": (16, 16, 16, 16, 16, 16, 31),
               "E": (31, 16, 16, 30, 16, 16, 31)}
    for i, letter in enumerate("GHOSTLESS"):
        for y, bits in enumerate(letters[letter]):
            for x in range(5):
                if bits & (16 >> x):
                    rect(123 + i * 108 + x * 18, 130 + y * 18, 18, 18, white if i < 5 else blue)
    rect(123, 330, 954, 168, (27, 42, 64))
    rect(165, 368, 86, 86, blue)
    rect(284, 375, 465, 22, white)
    rect(284, 427, 320, 16, (145, 181, 255))
    rect(850, 383, 180, 56, (64, 196, 142))

    def chunk(kind, body):
        return struct.pack(">I", len(body)) + kind + body + struct.pack(">I", zlib.crc32(kind + body))

    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(b"".join(rows))) + chunk(b"IEND", b""))


@router.get("/og-image.png")
def og_image(request: Request):
    return _cached(request, Response(_png(), media_type="image/png"), 86400)
