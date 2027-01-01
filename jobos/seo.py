"""Read-only public directories. Each crawl publishes one immutable view of the index."""

from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import statistics
import threading
from collections import Counter, defaultdict
from collections.abc import Mapping
from contextlib import closing
from dataclasses import asdict, dataclass
from datetime import UTC, datetime, timedelta
from functools import lru_cache, partial
from html import escape
from pathlib import Path
from types import MappingProxyType
from typing import TYPE_CHECKING, Literal
from urllib.parse import parse_qs, quote, urlencode, urlsplit
from xml.sax.saxutils import escape as xml_escape

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response

from . import cards
from .db import active_db_path, get_conn, utc_now
from .ghost_xray import _safe_http_url, compute_company_grade, parse_iso_datetime
from .http_policy import career_host, script_nonce, trusted_scripts
from .live_index import LIVE_INDEX_STATE, OBSERVED_SQL, RECENT_AGE_SQL, WINDOW_UNKNOWN_SQL, company_summaries, flagged_split
from .scanner import (
    EUROPE_LOC_RE, INDIA_LOC_RE, REMOTE_LOC_RE, SOFTWARE_ROLE, US_ONLY_RE, is_tech_student,
    listing_identity, normalize_location,
)
from .scout import parse_timestamp
from .workday_cxs import parse_workday_posted_on

if TYPE_CHECKING:
    from .ext_api import ExtLookupIndex

router = APIRouter()
SLUG = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,79}")
GRAD_ROLE = re.compile(r"\b(new[ -]grad|university[ -]grad)\b", re.I)
REGIONS = {"india": "India", "us": "US", "europe": "Europe", "remote": "Remote"}
_RULES = {"india": INDIA_LOC_RE, "us": US_ONLY_RE, "europe": EUROPE_LOC_RE, "remote": REMOTE_LOC_RE}
_PUBLIC = Path(__file__).with_name("ui") / "public.html"
_DEFAULT_BASE = "https://ghostless.whitebeach-f6053e4d.centralindia.azurecontainerapps.io"
DISCLAIMER = (
    "Ghost X-Ray tiers (FRESH ≤3d, ACTIVE 4–21d, AGING 22–45d, GHOST &gt;45d or refreshed ≥21d after publish) "
    "are automated heuristics derived from public ATS dates and relative ages. They reflect listing age and update "
    "patterns—not proof that a job is fake or unavailable. Always confirm active hiring on the employer’s career site."
)
ALERT_DATES = ("Email requires a successful source check and first publication within the past 72 hours, "
               "not just a Fresh label. Updates and relative ages alone don’t qualify.")


def _public_base_url() -> str:
    from .saas.config import LOCAL_DEV_ORIGIN_HOSTS, clean_url

    origin = clean_url(os.getenv("SAAS_PUBLIC_ORIGIN", ""), allow_path=False, dev_hosts=LOCAL_DEV_ORIGIN_HOSTS)
    value = os.environ.get("PUBLIC_BASE_URL", origin or _DEFAULT_BASE).strip().rstrip("/")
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


def theme_head() -> str:
    return trusted_scripts(_template("theme.html"))


def command_nav(path: str, *, app: bool = False) -> str:
    links = (
        ("jobs", "Discover", "/", "Search openings, check a job URL or browse companies"),
        ("matches", "Matches", "/#matches", "Career Scout and local resume matching"),
        ("tracker", "Tracker", "/#tracker", "Roles tracked in this browser"),
        ("ghost-index", "Insights", "/ghost-index", "Ghost Index and listing-age report"),
        ("profile", "Profile", "/#profile", "Preferences, alerts and settings"),
    )
    section = path.strip("/").split("/")[0]
    selected = "ghost-index" if section in {"ghost-index", "report"} else (
        "profile" if section in {"pricing", "privacy", "terms"} else "jobs"
    )
    parts = []
    for view, label, url, title in links:
        active = selected == view
        current = ' aria-current="page"' if active else ""
        target = f' data-view="{view}"' if app else ""
        if view == "tracker":
            target += ' id="navTracker"'
            if app:
                target += ' aria-describedby="trackedCount"'
        if app and view == "profile":
            target += ' aria-haspopup="dialog" aria-controls="sheet"'
        parts.append(f'<a class="seg-tab{" active" if active else ""}" href="{url}" title="{title}"'
                     f'{target}{current}>{label}</a>')
    return (f'<a class="brand" href="/" aria-label="Ghostless home">{cards.GHOST_MARK}Ghostless</a>'
            f'<nav class="command-nav" aria-label="Main">{"".join(parts)}</nav>')


def _rss_button(url: str) -> str:
    return (f'<a class="action rss-action" href="{escape(url)}">'
            '<svg aria-hidden="true" width="14" height="14" viewBox="0 0 16 16" fill="none" '
            'stroke="currentColor" stroke-width="1.7" stroke-linecap="round">'
            '<path d="M2 3a11 11 0 0 1 11 11M2 8a6 6 0 0 1 6 6"/><circle cx="2.5" cy="13.5" r=".8"/></svg>'
            'RSS feed</a>')


def receipt_timeline(published: str, updated: str, checked: str, first_seen: str) -> str:
    script = trusted_scripts('<script type="module" src="/static/js/timeline.js?v={{assets}}"></script>')
    return (f'<div id="receiptTimeline" data-published="{escape(published)}" '
            f'data-updated="{escape(updated)}" data-checked="{escape(checked)}" '
            f'data-first-seen="{escape(first_seen)}"></div>{script}')


THEME_BUTTON = """<button id="themeBtn" type="button" aria-label="Toggle Light or Dark theme">
  <svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" aria-hidden="true">
    <g class="theme-sun"><circle cx="12" cy="12" r="4"/><path d="M12 2v2m0 16v2M4.93 4.93l1.41 1.41m11.32 11.32l1.41 1.41M2 12h2m16 0h2M4.93 19.07l1.41-1.41m11.32-11.32l1.41-1.41"/></g>
    <path class="theme-moon" d="M21 13a9 9 0 0 1-10-10 9 9 0 1 0 10 10Z"/>
  </svg></button>"""


def _monogram(name: str) -> str:
    hue = 0
    for char in name:
        hue = (31 * hue + ord(char)) % 360
    return f'<span aria-hidden="true" class="monogram" style="--employer-hue:{hue}"></span>'


PLATFORMS = {"greenhouse": "Greenhouse", "ashby": "Ashby", "lever": "Lever", "smartrecruiters": "SmartRecruiters",
             "workday": "Workday"}


def _source(ats: str) -> str:
    return PLATFORMS.get(ats.lower(), "Company ATS")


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
    age_clamped: bool = False
    _published: str = ""
    _updated: str = ""
    _workday_label: str = ""
    _observed: str = ""
    _retained: str = ""
    _career_url: str = ""
    _window_unknown: bool = False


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
    fresh_count: int
    fresh_pct: float
    stale_over45_count: int
    stale_over45_pct: float
    refreshed_under45_count: int
    refreshed_under45_pct: float
    truncated: bool = False
    median_time_to_close_days: float | None = None
    closed_90d_count: int = 0
    ghost_rate_30d_delta: float | None = None
    new_7d_count: int | None = None
    closed_7d_count: int | None = None
    weekly_velocity_net: int | None = None
    silent_repost_count: int | None = None
    sparkline_30d: tuple = ()
    check_status: str = ""
    unconfirmed_recent_count: int = 0
    _unconfirmed: bool = False
    _published_count: int = 0
    _seen_count: int = 0
    _pay_count: int = 0
    _posted_7d: int = 0
    _history_day: str = ""

    @property
    def fully_observed(self) -> bool:
        return self.health_ok and not self.truncated and self._seen_count == self.total_open

    @property
    def grade_limit(self) -> str:
        if self.check_status == "link_only":
            return "Careers link only"
        if self.check_status == "skipped":
            return "Check skipped"
        if self._unconfirmed:
            return "Check failed"
        if self.truncated:
            return "Partial feed"
        if self._seen_count != self.total_open:
            return "Check unconfirmed"
        if self.total_open and not self._published_count:
            return "No publication dates"
        return ""

    @property
    def publication_coverage(self) -> str:
        return f"First publication dates: {self._published_count:,} of {self.total_open:,}."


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
    unconfirmed_recent_count: int = 0


@dataclass(frozen=True, slots=True)
class PlatformStats:
    ats_type: str
    board_count: int
    total_roles: int
    fresh_pct: float
    stale_over45_pct: float
    median_days_open: float | None
    median_time_to_close_days: float | None = None


@dataclass(frozen=True, slots=True)
class Report:
    total_roles: int
    active_companies: int
    fresh_72h_count: int
    fresh_72h_pct: float
    fresh_count: int
    fresh_pct: float
    active_count: int
    aging_count: int
    unknown_count: int
    ghost_count: int
    stale_over45_count: int
    stale_over45_pct: float
    refreshed_under45_count: int
    refreshed_under45_pct: float
    platforms: tuple[PlatformStats, ...]
    median_time_to_close_days: float | None = None
    total_silent_reposts: int | None = None
    fastest_closing: tuple = ()
    highest_repost_churn: tuple = ()
    trend_30d: tuple = ()
    unconfirmed_recent_count: int = 0


@dataclass(frozen=True, slots=True)
class CampusFeed:
    slug: str
    total: int
    observed_recent: int
    unconfirmed: int
    median_days: float | None


@dataclass(frozen=True, slots=True)
class InternshipSeoRecord:
    total_open: int
    fresh_count: int
    observed_recent: int
    ghost_count: int
    stale_over45_count: int
    graduates: int
    flagged_graduates: int
    jobs: tuple[JobCard, ...]
    hirers: tuple[CampusFeed, ...]

    @property
    def window_unknown(self) -> bool:
        return any(j._window_unknown for j in self.jobs)

    @property
    def recent_breakdown(self) -> str:
        verb = "confirmed" if self.window_unknown else "seen"
        return f"{self.observed_recent:,} {verb} in the latest check, {self.fresh_count - self.observed_recent:,} unconfirmed"

    def percent(self, count: int) -> str:
        return f"{100 * count / self.total_open:.1f}%" if self.total_open else "N/A"

    @property
    def graduate_rate(self) -> str:
        return f"{100 * self.flagged_graduates / self.graduates:.1f}%" if self.graduates else "N/A"


def _student_stats(jobs: list[tuple[str, JobCard]]) -> InternshipSeoRecord:
    sources = Counter()
    recent = Counter()
    unconfirmed = Counter()
    ages = defaultdict(list)
    fresh = []
    flagged = older = grads = flagged_grads = 0
    for slug, job in jobs:
        sources[slug] += 1
        if job._retained:
            unconfirmed[slug] += 1
        ghost = job.freshness_tier == "GHOST"
        flagged += ghost
        if GRAD_ROLE.search(job.title):
            grads += 1
            flagged_grads += ghost
        if job.days_open is not None:
            if not job._retained and not job.age_clamped:
                ages[slug].append(job.days_open)
            older += ghost and job.days_open > 45
            if job.days_open <= 7 and not ghost and not job.age_clamped:
                fresh.append(job)
                if not job._retained:
                    recent[slug] += 1
    hirers = tuple(CampusFeed(slug, total, recent[slug], unconfirmed[slug],
                              statistics.median(ages[slug]) if ages[slug] else None)
                   for slug, total in sources.items())
    return InternshipSeoRecord(len(jobs), len(fresh), recent.total(), flagged, older, grads, flagged_grads, tuple(fresh), hirers)


@dataclass(frozen=True, slots=True, eq=False)
class SeoSnapshot:
    database: Path
    generated_at: str
    total_jobs: int
    companies: Mapping[str, CompanySeoRecord]
    aliases: Mapping[str, str]
    regions: Mapping[str, RegionSeoRecord]
    report: Report
    freshest: tuple[CompanySeoRecord, ...]
    longest_sitting: tuple[CompanySeoRecord, ...]
    internships: InternshipSeoRecord
    greenhouse_links: Mapping[tuple[str, str], str]
    check_examples: Mapping[str, str]
    ext_index: ExtLookupIndex


_SNAPSHOT: SeoSnapshot | None = None
_PUBLISH = threading.Lock()


def get_seo_snapshot() -> SeoSnapshot | None:
    with _PUBLISH:
        snap = _SNAPSHOT
        return snap if snap and snap.database == active_db_path() else None


def _report(companies: list[CompanySeoRecord], company_ages: dict[str, list[int]], close_stats: dict) -> Report:
    platforms = []
    for ats in PLATFORMS:
        group = [c for c in companies if c.ats_type == ats and c.fully_observed]
        total = sum(c.total_open for c in group)
        dated = [age for company in group for age in company_ages.get(company.slug, ())]
        platforms.append(PlatformStats(
            ats, len(group), total,
            round(100 * sum(c.fresh_count for c in group) / total, 1) if total else 0.0,
            round(100 * sum(c.stale_over45_count for c in group) / total, 1) if total else 0.0,
            statistics.median(dated) if dated else None,
            close_stats.get(ats),
        ))
    total = sum(c.total_open for c in companies)
    fresh_3 = sum(c.fresh_72h_count for c in companies)
    fresh_7 = sum(c.fresh_count for c in companies)
    unconfirmed = sum(c.unconfirmed_recent_count for c in companies)
    # This chart uses age intervals. ACTIVE can also contain recently edited <=3d listings.
    active = sum(c.active_count + c.fresh_tier_count for c in companies) - fresh_3
    aging = sum(c.aging_count for c in companies)
    flagged = sum(c.ghost_count for c in companies)
    observed = [c for c in companies if c.fully_observed and c.silent_repost_count is not None]
    fastest = sorted((c for c in observed if c.closed_90d_count >= 10 and c.median_time_to_close_days is not None),
                     key=lambda c: (c.median_time_to_close_days, c.name))
    relisted = sorted((c for c in observed if c.silent_repost_count), key=lambda c: (-c.silent_repost_count, c.name))
    daily = defaultdict(list)
    for c in observed:
        for day, pct, num in c.sparkline_30d:
            daily[day].append((pct, num))
    trend = []
    for day, values in sorted(daily.items())[-30:]:
        n = sum(num for _, num in values)
        if n:
            trend.append((day, round(sum(p * num for p, num in values) / n, 1), n))
    return Report(
        total_roles=total, active_companies=len(companies),
        fresh_72h_count=fresh_3, fresh_72h_pct=round(100 * fresh_3 / total, 1) if total else 0.0,
        fresh_count=fresh_7, fresh_pct=round(100 * fresh_7 / total, 1) if total else 0.0,
        active_count=active, aging_count=aging, unconfirmed_recent_count=unconfirmed,
        unknown_count=total - fresh_3 - active - aging - flagged - unconfirmed,
        ghost_count=flagged, **flagged_split(total, flagged, sum(c.stale_over45_count for c in companies)),
        platforms=tuple(platforms),
        median_time_to_close_days=close_stats.get("all"),
        total_silent_reposts=sum(c.silent_repost_count for c in observed) if observed else None,
        fastest_closing=tuple((c.slug, c.name, c.median_time_to_close_days, c.closed_90d_count) for c in fastest[:10]),
        highest_repost_churn=tuple((c.slug, c.name, c.silent_repost_count, c.total_open) for c in relisted[:10]),
        trend_30d=tuple(trend),
    )


def in_region(job, region: str) -> bool:
    return bool(job["region"] == REGIONS[region] or _RULES[region].search(job["location"] or "")
                or (region == "remote" and (job["work_mode"] or "").lower() == "remote"))


def rebuild_seo_snapshot() -> SeoSnapshot:
    with closing(get_conn()) as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        snap = build_seo_snapshot(conn)
        publish_snapshot(conn, snap)
        return snap


def publish_snapshot(conn: sqlite3.Connection, snap: SeoSnapshot, inventory: dict | None = None) -> None:
    global _SNAPSHOT, _RENDERERS
    with _PUBLISH:
        conn.commit()
        _SNAPSHOT = snap
        _RENDERERS = None
        if inventory is not None:
            LIVE_INDEX_STATE["inventory"] = inventory


def build_seo_snapshot(connection: sqlite3.Connection) -> SeoSnapshot:
    """Build against the caller's uncommitted index. Never expose a failed or partial build."""
    from .checker import parse_job_url
    from .ext_api import ExtLookupIndex

    by_company = defaultdict(dict)
    by_region = defaultdict(dict)
    counts = defaultdict(Counter)
    recent = defaultdict(Counter)
    tiers = defaultdict(Counter)
    ages = defaultdict(list)
    company_ages = defaultdict(list)
    published = Counter()
    seen_count = Counter()
    pay_count = Counter()
    posted_7d = Counter()
    student_jobs = {}
    greenhouse_links = {}
    examples = {}
    with closing(connection.cursor()) as conn:
        rows = conn.execute("SELECT name, slug, tier, domain, ats_type, ats_slug, career_url, health_ok, last_checked_at, truncated, fail_streak, check_status"
                            " FROM companies ORDER BY tier, name").fetchall()
        aliases = {r[0].lower(): r[1] for r in conn.execute("SELECT alias, company_slug FROM company_slug_aliases")}
        ext_index = ExtLookupIndex(rows, aliases)
        boards = {r["name"]: r["ats_slug"] for r in rows}
        careers = {r["name"]: r["career_url"] for r in rows if career_host(r["career_url"] or "")}
        slugs = {r["name"]: r["slug"] or canonical_slug(r["name"]) for r in rows}
        platforms = {r["name"]: (r["ats_type"] or "").lower() for r in rows}
        greenhouse = {r["name"]: r["ats_slug"] for r in rows if r["ats_type"] == "greenhouse" and r["ats_slug"]}
        healthy = {r["name"] for r in rows if r["health_ok"] == 1 and not r["truncated"]}
        history = {r["company_slug"]: dict(r) for r in conn.execute("SELECT * FROM company_history_cache")}
        close_stats = dict(conn.execute("SELECT ats_type,median_days FROM history_close_stats"))
        summaries = {r["company_name"]: r for r in company_summaries(connection, public=True)}
        now = datetime.now(UTC)
        checks = {r["name"]: parse_timestamp(r["last_checked_at"], now) for r in rows}
        for job in conn.execute(f"""
            SELECT j.company_name, j.title, j.location, j.region, j.work_mode, j.salary_text, j.ats_type, j.url,
                   j.freshness_tier, j.days_open, j.date_known, j.first_published_at, j.updated_at, j.posted_at,
                   j.last_seen_at, j.external_job_id, j.repost_count, j.age_floor_since, c.truncated, c.fail_streak,
                   c.check_status, c.health_ok, {OBSERVED_SQL} AS seen_in_check, {RECENT_AGE_SQL} AS recent_age,
                   {WINDOW_UNKNOWN_SQL} AS window_unknown
            FROM jobs j JOIN companies c ON c.name=j.company_name
            WHERE j.status='NEW' AND j.is_synthetic=0 AND j.inventory_visible=1
            ORDER BY seen_in_check DESC, date_known DESC, CASE freshness_tier WHEN 'FRESH' THEN 0 WHEN 'ACTIVE' THEN 1 WHEN 'AGING' THEN 2
                     WHEN 'GHOST' THEN 3 ELSE 4 END, days_open ASC NULLS LAST, tech_priority(title) DESC,
                     (NULLIF(first_published_at, '') IS NOT NULL) DESC, fit_score DESC, job_hash"""):
            slug = slugs.get(job["company_name"])
            pub, upd = (parse_iso_datetime(job[key]) for key in ("first_published_at", "updated_at"))
            gap = (upd - pub).days if pub and upd and upd > pub else None
            if pub and pub <= now and job["date_known"]:
                published[slug] += 1
            else:
                pub = None
            if upd and upd > now:
                upd = None
            # Count requisitions before preview grouping. A timestamp tie alone cannot confirm a partial window.
            checked = checks[job["company_name"]]
            if checked and job["seen_in_check"]:
                seen_count[slug] += 1
                pay = (job["salary_text"] or "").strip().lower()
                if pay not in {"", "-", "n/a", "unknown", "not listed", "not disclosed", "not provided"}:
                    pay_count[slug] += 1
                if pub and pub <= checked and checked - pub <= timedelta(days=7):
                    posted_7d[slug] += 1
            if slug and job["company_name"] in healthy and job["date_known"] and job["days_open"] is not None and not job["age_floor_since"]:
                company_ages[slug].append(job["days_open"])
            url = _safe_http_url(job["url"])
            if not slug or not url:
                continue
            if job["company_name"] in greenhouse and "gh_jid=" in url:
                link = urlsplit(url)
                ids = parse_qs(link.query).get("gh_jid", [])
                if len(ids) == 1 and link.hostname and re.fullmatch(r"[0-9]{1,30}", ids[0]):
                    greenhouse_links[link.hostname, ids[0]] = greenhouse[job["company_name"]]
            tier = job["freshness_tier"] if job["date_known"] else "UNKNOWN"
            loc = normalize_location(job["location"])
            workday = job["ats_type"] == "workday" and not (pub or upd)
            seen = parse_timestamp(job["last_seen_at"], now) if workday or not job["seen_in_check"] else None
            retained = ""
            if not job["seen_in_check"]:
                if job["check_status"] == "skipped":
                    retained = "Source check skipped during cooldown"
                elif job["check_status"] == "link_only":
                    retained = "Careers link only. Automatic checks unavailable"
                elif job["window_unknown"]:
                    retained = "Unable to confirm this listing in the latest partial check"
                elif job["truncated"] and not job["fail_streak"]:
                    retained = "Not seen in the latest partial check"
                elif job["fail_streak"] or not job["health_ok"] or job["check_status"] == "failed":
                    retained = "Latest source check failed"
                else:
                    retained = "Source verification unavailable"
            card = JobCard(job["title"], job["company_name"], loc, url, tier,
                           job["days_open"] if job["date_known"] else None, gap, job["work_mode"] or "",
                           job["salary_text"] or "", job["ats_type"] or "", bool(job["age_floor_since"]),
                           _published=pub.date().isoformat() if pub else "",
                           _updated=upd.date().isoformat() if upd and upd != pub else "",
                           _workday_label=job["posted_at"] if workday else "",
                           _observed=seen.astimezone(UTC).strftime("%Y-%m-%d %H:%M UTC") if seen else "",
                           _retained=retained, _career_url=careers.get(job["company_name"], ""),
                           _window_unknown=bool(job["window_unknown"]))
            ext_index.add(card, job, slug, boards[job["company_name"]])
            if len(examples) < 3 and card.days_open is not None and card.company_name in healthy:
                label = ""
                if tier == "FRESH" and job["seen_in_check"] and card.days_open <= 3 and SOFTWARE_ROLE.search(card.title):
                    label = "Fresh ≤3d"
                elif tier == "GHOST" and card.days_open <= 45 and gap and gap >= 21:
                    label = "Refreshed ≤45d"
                elif card.days_open > 90:
                    label = "Long-open >90d"
                if label and label not in examples:
                    try:
                        parts = parse_job_url(url, greenhouse_links=greenhouse_links)
                    except ValueError:
                        pass  # Not all indexed employer landing pages have an ATS identifier.
                    else:
                        examples[label] = "/check/" + "/".join(parts)
            # Keep the best dated card before applying the display limit. Inventory still counts requisitions.
            identity = listing_identity(card.company_name, card.title, card.location)
            if len(by_company[slug]) < 50:
                by_company[slug].setdefault(identity, card)
            if is_tech_student(card.title):
                student_jobs.setdefault(identity, (slug, card))
            for region in REGIONS:
                if not in_region(job, region):
                    continue
                tiers[region]["unconfirmed" if job["recent_age"] and not job["seen_in_check"] else tier] += 1
                if card.days_open is not None and not card.age_clamped:
                    ages[region].append(card.days_open)
                    if job["recent_age"] and job["seen_in_check"]:
                        tiers[region]["seven_days"] += 1
                if tier == "GHOST":
                    continue
                counts[region][slug] += 1
                if tier == "FRESH" and job["seen_in_check"] and job["recent_age"] and card.days_open <= 3:
                    recent[region][slug] += 1
                if len(by_region[region]) < 50:
                    by_region[region].setdefault(identity, card)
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
        metrics = history.get(slug, {}) if name in healthy else {}
        companies[slug] = CompanySeoRecord(
            name, slug, row["tier"], row["domain"] or "", platforms[name], _safe_http_url(row["career_url"]),
            row["health_ok"] == 1, row["last_checked_at"] or "", stats.get("total_open", 0),
            stats.get("fresh_72h_count", 0), stats.get("active_count", 0), stats.get("aging_count", 0),
            stats.get("ghost_count", 0), stats.get("median_days_open"), stats.get("reposted_jobs", 0),
            stats.get("health_grade", "N/A"), tuple(by_company[slug].values()), stats.get("fresh_tier_count", 0),
            stats.get("fresh_count", 0), stats.get("fresh_pct", 0.0),
            stats.get("stale_over45_count", 0), stats.get("stale_over45_pct", 0.0),
            stats.get("refreshed_under45_count", 0), stats.get("refreshed_under45_pct", 0.0),
            bool(row["truncated"]),
            metrics.get("median_time_to_close_days"), metrics.get("closed_90d_count", 0),
            metrics.get("ghost_rate_30d_delta"), metrics.get("new_7d_count"), metrics.get("closed_7d_count"),
            metrics.get("weekly_velocity_net"), metrics.get("silent_repost_count"),
            tuple(tuple(point) for point in json.loads(metrics.get("sparkline_json", "[]"))),
            check_status=row["check_status"], unconfirmed_recent_count=stats.get("unconfirmed_recent_count", 0),
            _unconfirmed=bool(row["check_status"] in ("skipped", "link_only") or row["fail_streak"]
                              or (not row["health_ok"] and not row["truncated"])),
            _published_count=published[slug],
            _seen_count=seen_count[slug], _pay_count=pay_count[slug], _posted_7d=posted_7d[slug],
            _history_day=metrics.get("updated_at", ""),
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
            label, total, recent[region].total(), flagged_pct, len(top), tuple(top[:20]), tuple(by_region[region].values()),
            bucket["ACTIVE"], bucket["AGING"], bucket["GHOST"], median, grade,
            unconfirmed_recent_count=bucket["unconfirmed"],
        )
    populated = [c for c in companies.values() if c.total_open]
    report = _report(populated, company_ages, close_stats)
    eligible = [c for c in populated if c.fully_observed and c.total_open >= 10 and c.median_days_open is not None]
    freshest = sorted(eligible, key=lambda c: (-c.fresh_pct, -c.fresh_72h_count / c.total_open, -c.total_open, c.name))
    longest = sorted(eligible, key=lambda c: (-c.median_days_open, -c.stale_over45_pct, c.name))
    snap = SeoSnapshot(active_db_path(), utc_now(), report.total_roles,
                       MappingProxyType(companies), MappingProxyType(aliases), MappingProxyType(regions),
                       report, tuple(freshest[:10]), tuple(longest[:10]), _student_stats(list(student_jobs.values())),
                       MappingProxyType(greenhouse_links), MappingProxyType(examples), ext_index)
    return snap


def jsonld(schema: dict) -> str:
    safe = json.dumps({"@context": "https://schema.org", **schema}).replace(
        "&", "\\u0026").replace("<", "\\u003c").replace(">", "\\u003e")
    return f'<script type="application/ld+json" nonce="{script_nonce.get()}">{safe}</script>'


def emit_job_posting_jsonld(job: dict) -> str:
    """Reserved for individual job pages, never list pages."""
    posted = parse_iso_datetime(job.get("first_published_at"))
    url = _safe_http_url(job.get("url"))
    description = (job.get("description_snippet") or "").strip()
    if not (posted and description and job.get("date_known") == 1 and url and job.get("title") and job.get("company_name")):
        return ""
    return jsonld({"@type": "JobPosting", "title": job["title"], "url": url, "datePosted": posted.date().isoformat(),
                   "description": description, "hiringOrganization": {"@type": "Organization", "name": job["company_name"]}})


@lru_cache(maxsize=3)
def _template(name: str) -> str:
    return _PUBLIC.with_name(name).read_text(encoding="utf-8")


def site_verification() -> str:
    token = os.getenv("GOOGLE_SITE_VERIFICATION", "")
    return f'<meta name="google-site-verification" content="{escape(token)}" />' if token else ""


WORKDAY_CHECK_GUIDE = """<span class="check-guide"><strong>This checker doesn’t support Workday links.</strong>
    <span>If the role is indexed, find it in Openings and select Date evidence.
    Workday ages are approximate when available.</span><a href="/">Search Openings →</a></span>"""


def actions() -> str:
    return trusted_scripts(_template("actions.html").replace("{{workday_check_guide}}", WORKDAY_CHECK_GUIDE))


def public_page(path: str, title: str, description: str, content: str, *, extra: str = "", noindex: bool = False) -> str:
    from .saas import RUNTIME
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
    login = ""
    if RUNTIME.ready:
        target = "/auth/login"
        if path.startswith(("/companies/", "/jobs/")) or path in {"/check", "/internships", "/report", "/pricing"}:
            target += "?" + urlencode({"next": path})
        login = f'<a class="action primary" href="{escape(target)}">Sign in</a>'
    has_card = path.startswith(("/companies/", "/check/")) or (
        path in {"/report", "/internships"} and get_seo_snapshot() is not None)
    image = path + "/card.png" if has_card else "/og-image.png"
    fields = {
        "theme_head": theme_head(), "theme_button": THEME_BUTTON, "actions": actions(), "login": login,
        "canonical": escape(url), "image": escape(base + image), "description": escape(description),
        "title": escape(title), "content": content, "command_nav": command_nav(path), "mailto": mailto,
        "metadata": site_verification() + jsonld(schema) + extra + ('<meta name="robots" content="noindex, follow">' if noindex else ""),
    }
    return re.sub(r"{{(\w+)}}", lambda m: fields[m[1]], trusted_scripts(_template("public.html")))


def _cached(request: Request, response: Response, ttl: int = 900) -> Response:
    # Never share a nonce-bearing response. A 304 keeps the browser's original body and matching CSP.
    html = response.media_type == "text/html"
    body = response.body.replace(script_nonce.get().encode(), b"") if html else response.body
    etag = 'W/"' + hashlib.sha256(body).hexdigest()[:24] + '"'
    policy = "private, no-cache" if html else f"public, max-age={ttl}, stale-while-revalidate=3600"
    headers = {"ETag": etag, "Cache-Control": policy}
    tags = [t.strip().removeprefix("W/") for t in request.headers.get("if-none-match", "").split(",")]
    if "*" in tags or etag[2:] in tags:
        return Response(status_code=304, headers=headers)
    response.headers.update(headers)
    return response


def _cold(snap: SeoSnapshot | None) -> bool:
    return bool(os.getenv("JOBOS_LIVE_INDEX") == "1" and LIVE_INDEX_STATE["running"] and not (snap and snap.total_jobs))


def _internships_indexable(snap: SeoSnapshot) -> bool:
    return bool(snap.internships.total_open)


def _sitemap_xml(snap: SeoSnapshot | None, base: str, today: str, cold: bool) -> str:
    paths = {"/": "1.0", "/ghost-index": "0.8", "/report": "0.9", "/internships": "0.9", "/check": "0.8",
             "/companies": "0.8", "/jobs": "0.8",
             "/pricing": "0.7", "/privacy": "0.4", "/terms": "0.4"}
    entries = {path: (priority, today) for path, priority in paths.items()}
    # During warmup these pages return a retryable 503, not a noindex placeholder.
    if not cold:
        if not snap or not snap.total_jobs:
            del entries["/report"]
        if not snap or not _internships_indexable(snap):
            del entries["/internships"]
    if snap:
        for region in REGIONS:
            if cold or snap.regions[region].total_open >= 5:
                entries[f"/jobs/{region}"] = ("0.8", today)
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
    args = (_public_base_url(), utc_now()[:10], cold)
    xml = _snapshot_renderers(snap).sitemap(*args) if snap else _sitemap_xml(None, *args)
    return _cached(request, Response(xml, media_type="application/xml; charset=utf-8"), 60 if cold else 900)


def _region_path(slug: str, snap: SeoSnapshot | None) -> str:
    return f"/jobs/{slug}" if snap else f"/?loc={slug}&one_per_company=false"


def _region_links() -> str:
    snap = get_seo_snapshot()
    return " · ".join(f'<a href="{escape(_region_path(slug, snap))}">{label}</a>' for slug, label in REGIONS.items())


def _company_link(c: CompanySeoRecord) -> str:
    return f'<a href="/companies/{c.slug}">{escape(c.name)}</a>'


REPORT_COLUMNS = (
    "name", "slug", "ats_type", "total_open", "fresh_72h_count", "fresh_count", "fresh_pct", "median_days_open",
    "ghost_count", "stale_over45_count", "stale_over45_pct", "refreshed_under45_count", "refreshed_under45_pct",
    "health_grade", "health_ok", "last_checked_at",
    "unconfirmed_recent_count",
)


def report_row(company: CompanySeoRecord) -> dict:
    return {key: getattr(company, key) for key in REPORT_COLUMNS}


@router.get("/api/report")
def report_api(request: Request):
    snap = get_seo_snapshot()
    if not snap or _cold(snap):
        return _error(True, cold=True)
    return _cached(request, JSONResponse({
        "generated_at": snap.generated_at, **asdict(snap.report),
        "freshest": [report_row(c) for c in snap.freshest],
        "longest_sitting": [report_row(c) for c in snap.longest_sitting],
    }))


def _signal_counts(record: CompanySeoRecord | RegionSeoRecord) -> tuple[int, int]:
    """Regional lists omit flagged roles; charts cover the whole index with disjoint tiers."""
    if isinstance(record, RegionSeoRecord):
        return record.total_open + record.ghost_count, record.fresh_72h_count
    return record.total_open, record.fresh_tier_count


def _age_bar(buckets: list[tuple[str, str, int]], legend: bool) -> str:
    label = ", ".join(f"{name}: {count:,}" for _, name, count in buckets)
    segments = "".join(f'<span class="fx-{key}" style="flex:{count}"></span>' for key, _, count in buckets)
    html = f'<div class="stack" role="img" aria-label="{label}">{segments}</div>'
    if legend:
        keys = "".join(f'<li class="signal fx-{key}">{name} {count:,}</li>' for key, name, count in buckets)
        html += f'<ul class="legend">{keys}</ul>'
    return html


def _distribution(record: CompanySeoRecord | RegionSeoRecord, *, legend: bool = False) -> str:
    total, fresh = _signal_counts(record)
    unknown = total - fresh - record.active_count - record.aging_count - record.ghost_count - record.unconfirmed_recent_count
    buckets = [("fresh", "Fresh", fresh), ("active", "Active", record.active_count),
               ("aging", "Aging", record.aging_count), ("ghost", "Older / flagged", record.ghost_count)]
    if record.unconfirmed_recent_count:
        buckets.append(("unknown", "Unconfirmed ≤7d", record.unconfirmed_recent_count))
    if unknown > 0:
        buckets.append(("unknown", "Undated", unknown))
    return _age_bar(buckets, legend)


def _copy_button(label: str, text: str) -> str:
    return (f'<button type="button" hidden data-event="copy_summary" aria-live="polite" '
            f'data-copy-summary="{escape(text)}">{label}</button>')


def _share_links(path: str, label: str, summary: str, copy_label: str) -> str:
    text = f"{summary} {_public_base_url()}{path}"
    return (f'<a class="action" data-event="share_card" href="{path}/card.png" download="ghostless-{path.split("/")[-1]}.png">{label}</a>'
            f'{_copy_button(copy_label, text)}<noscript><p>{escape(text)}</p></noscript>')


def share_x(path: str, summary: str) -> str:
    query = urlencode({"text": summary, "url": _public_base_url() + path})
    return (f'<a class="action" href="https://twitter.com/intent/tweet?{escape(query)}" '
            'target="_blank" rel="noopener noreferrer">Share on X</a>')


def company_request_form() -> str:
    return """<form id="request-board" class="request-form" method="post" action="/api/company-requests">
        <label for="companyQuery">Missing a company? Request a board</label>
        <span class="entry"><input id="companyQuery" required minlength="2" maxlength="300" name="query"
          placeholder="Company name or HTTPS careers link" autocomplete="off" aria-label="Company to request">
          <button type="submit" disabled>Request board</button></span>
        <small>Company requests are stored for review. Don’t include personal details.</small>
        <div role="status"></div></form>"""


def alert_form(kind: str, value: str, prompt: str) -> str:
    # Guest subscriptions require a public snapshot. Demo sessions never have one.
    if get_seo_snapshot() is None:
        return ""
    return f"""<form method="post" class="alert-form" data-scope="{escape(kind)}" data-value="{escape(value)}">
        <strong>{escape(prompt)}</strong>
        <div class="entry"><input type="email" required maxlength="254" autocomplete="email"
          name="email" aria-label="Alert email" placeholder="you@email.com">
          <button type="submit" class="action primary" disabled>Alert me free</button></div>
        <noscript>Enable JavaScript to request an email alert.</noscript>
        <small>{ALERT_DATES}<br>Confirm by email · No sign-in · Up to two digests per day · Unsubscribe anytime</small>
        <span role="status"></span></form>"""


def _embed(path: str, name: str) -> str:
    url = _public_base_url() + path
    src = url + "/badge.svg"
    alt = f"{name} ATS freshness"
    markdown = f"[![{alt}]({src})]({url})"
    html = f'<a href="{escape(url)}"><img src="{escape(src)}" alt="{escape(alt)}"></a>'
    return (f'<details class="embed"><summary>Embed live badge</summary>'
            f'<img src="{path}/badge.svg" alt="{escape(alt)}" loading="lazy">'
            f'<div class="cta">{_copy_button("Copy Markdown", markdown)}{_copy_button("Copy HTML", html)}</div>'
            f'<noscript><code>{escape(markdown)}</code></noscript></details>')


def _badge(request: Request, left: str, right: str, color: str) -> Response:
    a, b = (len(text) * 7 + 20 for text in (left, right))
    label = escape(f"{left}: {right}")
    svg = (f'<svg xmlns="http://www.w3.org/2000/svg" width="{a+b}" height="24" role="img" aria-label="{label}">'
           f'<title>{label}</title><rect width="{a+b}" height="24" fill="#181d2a"/>'
           f'<rect x="{a}" width="{b}" height="24" fill="#{color}"/>'
           '<g font-family="monospace" font-size="11" text-anchor="middle">'
           f'<text x="{a/2}" y="16" fill="#f1f5f9">{xml_escape(left)}</text>'
           f'<text x="{a+b/2}" y="16" fill="#0b0e14">{xml_escape(right)}</text></g></svg>')
    return _cached(request, Response(svg, media_type="image/svg+xml; charset=utf-8"), 1800)


@router.get("/report/badge.svg")
@router.get("/internships/badge.svg")
def aggregate_badge(request: Request):
    snap = get_seo_snapshot()
    if not snap or _cold(snap):
        return _error(False, cold=True)
    if request.url.path.startswith("/internships"):
        s = snap.internships
        if s.observed_recent < s.fresh_count:
            return _badge(request, "Tech internships & new grads", f"≤7d signals: {s.recent_breakdown}", cards.MUTED)
        return _badge(request, "Tech internships & new grads",
                      f"{s.fresh_count:,} of {s.total_open:,} fresh ≤7d", cards.GREEN)
    r = snap.report
    return _badge(request, "Tech ATS Freshness", f"{r.stale_over45_pct:.1f}% open >45d · {r.total_roles:,} roles", cards.SKY)


@router.get("/companies/{slug}/badge.svg")
def company_badge(request: Request, slug: str, metric: Literal["grade", "fresh", "age"] = "grade"):
    snap = get_seo_snapshot()
    if not snap or not SLUG.fullmatch(slug):
        return _error(False)
    key = slug.lower()
    c = snap.companies.get(key) or snap.companies.get(snap.aliases.get(key, ""))
    if not c:
        return _error(False)
    if _cold(snap):
        return _error(False, cold=True)
    if c.grade_limit:
        value = {"grade": f"{c.total_open:,} indexed", "age": f"Median signal {_days(c.median_days_open)}",
                 "fresh": f"{c.fresh_pct:.1f}% ≤7d signals"}[metric]
        return _badge(request, f"Ghostless · {c.name}", f"{c.grade_limit} · {value}", cards.MUTED)
    color = {"A+": cards.GREEN, "A": cards.GREEN, "B": cards.AMBER, "C": cards.AMBER,
             "D": cards.ROSE, "F": cards.ROSE}.get(c.health_grade, cards.MUTED)
    if metric == "age":
        return _badge(request, f"{c.name} ATS Median", _days(c.median_days_open) + " open", color)
    value = f"{c.fresh_pct:.1f}% fresh ≤7d" if c.total_open else "No indexed roles"
    if metric == "grade":
        value += f" · Grade {c.health_grade}"
    return _badge(request, f"Ghostless · {c.name}", value, color)


def _split_text(record: CompanySeoRecord | Report) -> str:
    return (f"{record.stale_over45_count:,} ({record.stale_over45_pct:.1f}%) open >45d; "
            f"{record.refreshed_under45_count:,} ({record.refreshed_under45_pct:.1f}%) refreshed at ≤45d "
            "with an update gap of ≥21 days.")


def _days(age: float | None) -> str:
    return f"{age:,.1f}".removesuffix(".0") + "d" if age is not None else "Unknown"


def _ranking(rows: tuple[CompanySeoRecord, ...], *, fresh: bool) -> str:
    title = "Highest share of recent listings" if fresh else "Highest median listing age"
    caption = "Share of listings with unflagged age signals ≤7 days" if fresh else "Median age of dated listings"
    html = (f'<section class="ranking {"recent" if fresh else "oldest"}"><h2>{title}</h2>'
            f'<p>{caption} · Up to 10 complete, successful feeds with 10+ roles and a known median.</p>')
    if not rows:
        return html + "<p>No feeds with enough roles and known dates yet.</p></section>"
    maximum = max(1, rows[0].median_days_open or 0)
    html += "<ol>"
    for i, c in enumerate(rows, 1):
        age = _days(c.median_days_open)
        value = f"{c.fresh_pct:.1f}%" if fresh else age
        width = c.fresh_pct if fresh else 100 * (c.median_days_open or 0) / maximum
        detail = f"{age} median" if fresh else f"{c.stale_over45_pct:.1f}% open &gt;45d"
        html += (f'<li><a href="/companies/{c.slug}"><span class="rank">{i:02}</span>'
                 f'<span class="rank-name">{escape(c.name)}<small>{c.total_open:,} roles · {detail}</small></span>'
                 f'<span class="meter" aria-hidden="true"><span style="width:{width:.2f}%"></span></span>'
                 f'<strong>{value}</strong></a></li>')
    return html + "</ol></section>"


def stat(label: str, value: str, tone: str = "neutral", note: str = "") -> str:
    unknown = not value or value in {"N/A", "Unknown", "—"}
    classes = "stat-neutral is-unknown" if unknown else f"stat-{tone}"
    detail = f"<small>{escape(note)}</small>" if note else ""
    return f'<div class="stat {classes}"><dt>{escape(label)}</dt><dd>{escape(value or "Unknown")}{detail}</dd></div>'


def _platform_table(report: Report) -> str:
    rows = []
    for p in report.platforms:
        fresh = f"{p.fresh_pct:.1f}%" if p.total_roles else "—"
        old = f"{p.stale_over45_pct:.1f}%" if p.total_roles else "—"
        rows.append(f'<tr><th scope="row">{_source(p.ats_type)}</th><td>{p.board_count:,}</td>'
                    f'<td>{p.total_roles:,}</td><td class="stat-fresh">{fresh}</td><td class="stat-bad">{old}</td>'
                    f'<td>{_days(p.median_days_open)}</td><td>{_days(p.median_time_to_close_days)}</td></tr>')
    return ('<h2>ATS platform comparison</h2><table class="platforms"><caption>Complete, successful feeds only. '
            'Medians use individual dated roles, not company averages.</caption><thead><tr>'
            '<th>Platform</th><th>Boards</th><th>Roles</th><th>Fresh ≤7d</th><th>Open &gt;45d</th>'
            '<th>Median age</th><th>Median close</th></tr></thead><tbody>' + "".join(rows) + "</tbody></table>")


def _trend(points: tuple) -> str:
    if len(points) < 7:
        return ""
    coords = " ".join(f"{2 + 276*i/(len(points)-1):.1f},{54 - pct*.52:.1f}"
                      for i, (_, pct, _) in enumerate(points))
    return (f'<figure class="history-trend"><figcaption>Flagged share · {escape(points[0][0])} to {escape(points[-1][0])}'
            f' · {points[-1][1]:.1f}% of {points[-1][2]:,} roles at last observation</figcaption>'
            '<svg width="280" height="56" viewBox="0 0 280 56" aria-hidden="true" style="max-width:100%">'
            f'<polyline points="{coords}" fill="none" stroke="currentColor" stroke-width="2"/></svg></figure>')


def _history_report(r: Report) -> str:
    content = _trend(r.trend_30d)
    if r.median_time_to_close_days is not None:
        content += f"<p>Median time-to-close: {_days(r.median_time_to_close_days)} over the last 90 days.</p>"
    for label, ranking, unit in (("Shortest median time to disappearance · 90 days", r.fastest_closing, "d"),
                                 ("Returns and possible reposts", r.highest_repost_churn, " listings with signals")):
        if ranking:
            content += f"<h2>{label}</h2><ol>"
            for slug, name, value, count in ranking:
                content += f'<li><a href="/companies/{slug}">{escape(name)}</a> · {value:g}{unit} (n={count})</li>'
            content += "</ol>"
    return content + "<p>Closure means a listing left a complete feed, not a confirmed hire.</p>" if content else ""


def _study(snap: SeoSnapshot) -> str:
    r = snap.report
    complete = sum(p.board_count for p in r.platforms)
    employers = f"{r.active_companies:,} employer{'s' if r.active_companies != 1 else ''}"
    inventory = f"{r.total_roles:,} indexed listing{'s' if r.total_roles != 1 else ''} across {employers}"
    if complete == r.active_companies:
        audited = f"{r.total_roles:,} active roles audited directly across {r.active_companies:,} public company ATS feeds"
    else:
        audited = f"{inventory}. Fully checked ATS feeds: {complete:,}."
    summary = (f"Ghostless: {inventory}. "
               f"{r.fresh_pct:.1f}% fresh within 7 days. {_split_text(r)} ATS dates, not hiring verdicts.")
    buckets = [
        ("fresh", "Fresh ≤3d", r.fresh_72h_count), ("active", "Active 4–21d", r.active_count),
        ("aging", "Aging 22–45d", r.aging_count), ("refreshed", "Refreshed ≤45d (+21d gap)", r.refreshed_under45_count),
        ("ghost", "Open &gt;45d", r.stale_over45_count),
    ]
    if r.unconfirmed_recent_count:
        buckets.append(("unknown", "Unconfirmed ≤7d", r.unconfirmed_recent_count))
    if r.unknown_count:
        buckets.append(("unknown", "Undated", r.unknown_count))
    kpis = "".join([
        stat("Total indexed roles", f"{r.total_roles:,}", note=employers),
        stat("Fresh ≤3d / ≤7d", f"{r.fresh_72h_count:,} / {r.fresh_count:,}", "fresh",
             f"{r.fresh_72h_pct:.1f}% / {r.fresh_pct:.1f}% · unflagged"),
        stat("Open >45d", f"{r.stale_over45_count:,}", "bad", f"{r.stale_over45_pct:.1f}% of all listings"),
        stat("Refreshed ≤45d", f"{r.refreshed_under45_count:,}", "warn", f"{r.refreshed_under45_pct:.1f}% · ≥21d update gap"),
    ])
    stamp = parse_iso_datetime(snap.generated_at)
    return f"""
        <p class="study-lead">{audited}</p>
        <p class="study-stamp">Snapshot · {stamp:%d %b %Y, %H:%M} UTC · <a href="#methodology">How we count</a></p>
        <dl class="stats study-kpis">{kpis}</dl>
        <div class="study-distribution">{_age_bar(buckets, True)}</div>
        <div class="cta share-bar">
          {_share_links("/report", "Download Report Card (PNG)", summary, "Copy Report Summary")}
          <a class="action" href="/api/ghost-index.csv" download>Download Full CSV</a>
          <a href="/ghost-index">Explore Ghost Index →</a>
        </div>
        {_embed("/report", "Tech")}
        <div class="rankings">{_ranking(snap.freshest, fresh=True)}{_ranking(snap.longest_sitting, fresh=False)}</div>
        {_platform_table(r)}
        {_history_report(r)}
        <section id="methodology"><h2>How we count</h2>
          <p>These automated ATS timestamp heuristics describe listing age, not hiring intent. An older
          listing can be an evergreen pipeline. Edits and HRIS syncs can change timestamps. Neither
          signal proves a role is fake, closed or still hiring. Check the employer’s site before applying.</p>
          <p>Each listing in the public snapshot counts once. Age is measured in whole days since the first
          published timestamp, falling back to an update date or a relative Workday age when publication is unavailable.
          A listing over 45 days old counts only as open &gt;45d, even if updated. A newer listing counts
          as refreshed only when its update is at least 21 days after publication.</p>
          <p>Fresh counts include only unflagged listings seen in the latest check, even on partial feeds.
          The 7-day figure includes the first 3 days. Earlier or unverified signals of up to 7 days
          count separately as unconfirmed, not fresh or undated.
          Percentages use all listings in each group, including undated roles. Medians exclude unknown dates.
          Rankings and platform comparisons exclude partial or failed feeds, including capped SmartRecruiters and Workday boards.
          Workday ages marked + are lower bounds, excluded from median ages.
          Inventory totals include retained observations. Rankings require at least 10 roles and one known date. Feeds can retain their last successful
          listings when a refresh fails. The CSV includes every active company, not just the top ten.
          Its raw date grades include partial and failed feeds; check health_ok before comparing them.</p>
        </section>"""


@router.get("/report")
def report_page(request: Request):
    snap = get_seo_snapshot()
    if _cold(snap):
        return _error(False, cold=True)
    if snap and snap.total_jobs:
        content = _study(snap)
    else:
        content = '<p>No public listings to audit yet. Check back after the next index refresh.</p>'
    html = public_page("/report", "2026 Tech ATS Listing-Age Report",
                       "Compare recent listings, roles open over 45 days and timestamp refreshes across public tech ATS feeds.",
                       content, noindex=not snap or not snap.total_jobs)
    return _cached(request, HTMLResponse(html))


def _campus_rank(snap: SeoSnapshot, *, fresh: bool) -> str:
    rows = []
    for feed in snap.internships.hirers:
        score = 100 * feed.observed_recent / feed.total if fresh else feed.median_days
        if feed.slug in snap.companies and score is not None and (not fresh or score > 0):
            rows.append((score, feed))
    rows.sort(key=lambda row: row[0], reverse=True)
    title = "Recent campus listings" if fresh else "Median campus listing age"
    html = f'<section class="ranking {"recent" if fresh else "oldest"}"><h2>{title}</h2>'
    if not rows:
        return html + "<p>No qualifying listings in this snapshot.</p></section>"
    caption = ("Recent means seen in the latest check with an unflagged age signal ≤7d. Shares use all indexed student roles."
               if fresh else "Only roles seen in the latest check. Excludes unknown ages and lower bounds.")
    html += f"<p>{caption}</p><ol>"
    for i, (score, feed) in enumerate(rows[:10], 1):
        width = score if fresh else 100 * score / max(1, rows[0][0])
        value = f"{score:.1f}%" if fresh else _days(score)
        detail = f"{feed.observed_recent:,} recent / {feed.total:,} indexed" if fresh else f"{feed.total:,} indexed"
        if feed.unconfirmed:
            detail += f" · {feed.unconfirmed:,} unconfirmed"
        html += (f'<li><a href="/companies/{feed.slug}"><span class="rank">{i:02}</span>'
                 f'<span class="rank-name">{escape(snap.companies[feed.slug].name)}<small>{detail}</small></span>'
                 f'<span class="meter" aria-hidden="true"><span style="width:{width:.2f}%"></span></span>'
                 f'<strong>{value}</strong></a></li>')
    return html + "</ol></section>"


@router.get("/internships")
def internships(request: Request):
    snap = get_seo_snapshot()
    if _cold(snap):
        return _error(False, cold=True)
    path = "/internships"
    title = "2026 Tech Internship & New Grad Radar"
    description = "Find internships, co-ops and graduate roles directly from employer ATS feeds. Compare dates before applying."
    if not snap:
        return _cached(request, HTMLResponse(public_page(path, title, description, "<p>Public index unavailable.</p>", noindex=True)))
    s = snap.internships
    verb = "Confirmed" if s.window_unknown else "Seen"
    stats = "".join([stat("Student roles", f"{s.total_open:,}"), stat(f"{verb} in latest check · ≤7d", f"{s.observed_recent:,}", "fresh"),
                     stat("Older or refreshed", s.percent(s.ghost_count), "bad"), stat("New grads flagged", s.graduate_rate, "warn")])
    summary = (f"{s.fresh_count:,} of {s.total_open:,} internship and new-grad roles had an unflagged age signal "
               f"of ≤7 days when last seen: {s.recent_breakdown}.")
    table = ("| Student roles | ≤7d signals | Flagged |\n|---|---|---|\n"
             f"| {s.total_open} | {s.fresh_count} | {s.ghost_count} |\n\n≤7d signals: {s.recent_breakdown}. ATS date signals only.")
    rss = _public_base_url() + "/api/feed.xml?segment=internships&freshness=7d"
    observed = "".join(_job_listing(j) for j in s.jobs if not j._retained)
    earlier = "".join(_job_listing(j) for j in s.jobs if j._retained)
    roles = f"<h2>Seen in the latest check · age signal ≤7d</h2>{observed}" if observed else ""
    if earlier:
        heading = "Listings" if s.window_unknown else "Earlier listings"
        roles += f"<h2>{heading} · availability unconfirmed</h2>{earlier}"
    if not roles:
        roles = "<p>No recent campus listings yet. Check back after the next refresh.</p>"
    body = f"""<p>{escape(summary)}</p><dl class="stats">{stats}</dl>
      <div class="cta"><a class="action primary" href="/?resume=1">Match Resume (100% Local PDF)</a>
        {_rss_button(rss)}{share_x(path, summary)}
        {_share_links(path, "Download PNG", table, "Copy Reddit Table")}</div>
      {alert_form("segment", "internships", "Get fresh internship and new-grad listings (≤72h) by email")}
      {_embed(path, "Tech internships")}
      <p class="signal-summary">Tech roles with intern, internship, co-op, new grad, university grad or campus in the title.
      Identical company, title and location combinations appear once. Search Openings for other disciplines.
      New-grad percentages use only new grad and university grad titles. {DISCLAIMER}</p>
      {roles}
      <div class="rankings">{_campus_rank(snap, fresh=True)}{_campus_rank(snap, fresh=False)}</div>"""
    return _cached(request, HTMLResponse(public_page(path, title, description, body,
                   extra=f'<link rel="alternate" type="application/rss+xml" href="{escape(rss)}">',
                   noindex=not _internships_indexable(snap))))


def _stats(record: CompanySeoRecord | RegionSeoRecord, source: str, updated: str, links: str = "") -> str:
    total, fresh = _signal_counts(record)
    median = _days(record.median_days_open)
    flagged = f"{100 * record.ghost_count / total:.1f}%" if total else "—"
    checked = parse_timestamp(updated, datetime.now(UTC))
    company = record if isinstance(record, CompanySeoRecord) else None
    limit = company.grade_limit if company else ""
    grade = record.health_grade
    color = {"A+": "g-a", "A": "g-a", "B": "g-b", "C": "g-c", "N/A": "fx-unknown"}.get(grade, "g-f")
    stamp = "Updated"
    if company:
        stamp = "Last attempt" if company._unconfirmed else "Sample checked" if company.truncated else "Last successful check"
    stamp = f"{stamp} {checked.astimezone(UTC):%Y-%m-%d %H:%M} UTC" if checked else "Check time unknown"
    if company and limit:
        color = "fx-unknown"
        metrics = (stat("Indexed listings", f"{total:,}"), stat("Publication dates", f"{company._published_count:,}"),
                   stat("Fresh signals ≤3d", f"{fresh:,}"), stat("Older / flagged", flagged))
        reason = "Partial feed. " if company.truncated else ""
        if company.check_status == "link_only":
            reason = "Automatic checks are unavailable. Check the employer’s careers page for current roles."
        elif company.check_status == "skipped":
            reason = "The source was cooling down. No request was made for this board."
        elif company._unconfirmed:
            reason += "The latest check failed. These are earlier observations."
        elif company.check_status == "partial_error":
            reason += "The check stopped early. Only listings from validated pages were confirmed."
        elif company.truncated:
            reason += "The sample can miss roles and retain older observations."
        elif company._seen_count != company.total_open:
            reason = "Not all indexed listings could be verified in the latest check."
        else:
            reason = "The feed supplied no first publication dates."
        context = (f'<p class="split-note"><strong>Date grade withheld.</strong> {reason} '
                   'A recent age signal does not confirm a new posting.</p>')
    else:
        metrics = (stat("Indexed listings", f"{total:,}"), stat("Fresh ≤3d", f"{fresh:,}", "fresh"),
                   stat("Older / flagged", flagged, "bad"), stat("Median age signal", median))
        context = _distribution(record, legend=True)
        if company and total:
            coverage = f"{company.publication_coverage} " if company._published_count < total else ""
            context += (
                f'<div class="split-note"><strong>Older or flagged: {company.ghost_count:,} of {total:,} indexed listings.</strong> {coverage}'
                'The grade describes the whole feed’s dates, not the employer or an individual role.'
                '<details><summary>How the date grade works</summary>'
                f'<p>It uses the share with unflagged ages ≤7 days ({company.fresh_count:,} of {total:,}), '
                'the flagged share and median age. Both shares include undated listings in the total. '
                'The median excludes unknown ages and lower bounds.</p>'
                '<p>Fresh ≤3d counts whole days and can include updates or relative ages. '
                f'It is not a count of matches for 72-hour email alerts. {escape(_split_text(company))}</p></details></div>')
    shortcuts = f'<div class="date-links">{links}</div>' if links else ""
    return (f'<div class="source-meta">{_monogram(record.name)}<span class="badge">{escape(source)}</span>'
            f'<span class="grade-pill {color}">{escape(limit or f"Date grade {grade}")}</span><span>{stamp}</span></div>'
            f'{shortcuts}<dl class="stats">{"".join(metrics)}</dl>{context}')


def _company_activity(record: CompanySeoRecord) -> str:
    checked = parse_timestamp(record.last_checked_at, datetime.now(UTC))
    if record._unconfirmed or not checked:
        return '<p class="signal-summary">Recent listing activity unavailable without a successful check.</p>'
    seen = record._seen_count
    coverage = f"{seen:,} of {record.total_open:,} indexed"
    if record.truncated or not record.health_ok or seen != record.total_open:
        return (f'<p class="signal-summary">{coverage} listings seen in this check. '
                'Trends withheld for incomplete coverage.</p>')

    posted = (f"{record._posted_7d:,} of {record._published_count:,} dated listings" if record._published_count
              else "Unknown")
    pay = f"{record._pay_count:,} of {seen:,} seen" if seen else "Unknown"
    body = ('<section class="listing-activity"><h2>Listing activity</h2>'
            '<p>Feed observations, not hires or replies.</p><dl>'
            f'<div><dt>Seen at this check</dt><dd>{coverage}</dd></div>'
            f'<div><dt>Employer posted within 7 days</dt><dd>{posted}</dd></div>'
            f'<div><dt>Pay text supplied</dt><dd>{pay}</dd></div></dl>')
    detail = (f'<p>{record.reposted_jobs:,} listings had update signals. Edits and syncs can move an ATS date. '
              'First observations are not necessarily new postings. Only complete checks establish disappearances.</p>')
    day = record._history_day
    current = day == checked.astimezone(UTC).date().isoformat()
    weekly = record.new_7d_count, record.closed_7d_count, record.weekly_velocity_net
    if current and len(record.sparkline_30d) >= 7 and None not in weekly:
        new, gone, net = weekly
        body += (f'<p>7 days through {day} UTC: <strong>{new:,} first seen</strong> · '
                 f'<strong>{gone:,} disappeared</strong> · net {net:+,d} listing IDs.</p>')
        if record.silent_repost_count is not None:
            detail += (f'<p>{record.silent_repost_count:,} listed IDs had returned or matched an earlier title '
                       'and location. A match can be a separate opening.</p>')
        if record.ghost_rate_30d_delta is not None:
            detail += f'<p>Flagged share over 30 days: {record.ghost_rate_30d_delta:+.1f} percentage points.</p>'
        detail += _trend(record.sparkline_30d)
    else:
        detail += '<p>Weekly movement needs a current sample and at least seven observed days.</p>'
    if current and record.median_time_to_close_days is not None and record.closed_90d_count >= 5:
        detail += (f'<p>Median time-to-close: {_days(record.median_time_to_close_days)} from first observation '
                   f'to disappearance ({record.closed_90d_count:,} absent IDs in 90 days), not time to hire.</p>')
    return body + f'<details><summary>Coverage and history</summary>{detail}</details></section>'


def _listing_signal(job: JobCard) -> tuple[str, str, str]:
    unknown = ("unknown", "AGE UNKNOWN", "Publication date unknown.")
    tier = job.freshness_tier
    if job.days_open is None or tier not in {"FRESH", "ACTIVE", "AGING", "GHOST"}:
        return unknown
    if job._published:
        evidence = f"First published {job._published} UTC"
        if job._updated and job.updated_after:
            evidence += f" · Updated {job._updated} UTC (+{job.updated_after}d)"
        label = "OLDER" if tier == "GHOST" else tier
        return tier.lower(), f"{label} · {job.days_open}d", evidence
    if job._updated:
        return "unknown", "UPDATE ONLY", f"Updated {job._updated} UTC · Publication date unknown."
    if not job._workday_label:
        return unknown
    reported = parse_workday_posted_on(job._workday_label)
    if reported.age_days_fallback is None or reported.exact_iso_date:
        return unknown
    # A later failed or partial board check need not have seen this requisition.
    when = f"on {job._observed}" if job._observed else "at an unknown time"
    if reported.age_clamped:
        label = f"MINIMUM · {job.days_open}+d"
        signal = f"at least {reported.age_days_fallback}d"
    elif job.age_clamped:
        label = f"MINIMUM · {job.days_open}+d"
        signal = (f"about {reported.age_days_fallback}d {when}, but Ghostless first saw this listing ID "
                  f"at least {job.days_open}d before then")
        return "unknown", label, f"Workday reported {signal}. Publication date unconfirmed."
    else:
        label = "RELATIVE AGE"
        signal = ("“Today”" if job._observed and reported.raw.lower() in {"posted today", "today"}
                  else f"about {reported.age_days_fallback}d")
    return "unknown", label, f"Workday reported {signal} {when}. Publication date unconfirmed."


def _career_search(name: str, url: str) -> str:
    return (f'<a href="{escape(url)}" target="_blank" rel="noopener noreferrer nofollow">'
            f'Search {escape(name)} careers ↗</a>')


# The frozen card includes its evidence, status and both URLs. Never cache the nonce-bearing page.
@lru_cache(maxsize=512)
def _job_listing(job: JobCard, shared_career: str = "") -> str:
    tone, age, evidence = _listing_signal(job)
    if job._retained:
        if tone != "unknown":
            tone, age = "unknown", "UNCONFIRMED" if job._window_unknown else "EARLIER LISTING"
        evidence = f"{job._retained}. Availability unconfirmed. {evidence}"
        if job._observed and job._observed not in evidence:
            evidence += f" Last seen {job._observed}."
    career = job._career_url
    workday = job.ats_type == "workday"
    listing = not career or (job.url.startswith(career + "/job/") if workday else job.url.rstrip("/") != career.rstrip("/"))
    if workday and listing and (ref := re.search(r"_([A-Za-z0-9][A-Za-z0-9.-]{0,79})(?:/apply)?$", job.url)):
        evidence += f" Posting reference: {ref[1]}."
    label = "Try original link" if job._retained else "Direct Apply"
    action = (f'<a class="action{"" if job._retained else " primary"} apply-link" data-event="apply" '
              f'href="{escape(job.url)}" rel="noopener noreferrer nofollow" target="_blank" '
              f'aria-label="{label} for {escape(job.title)} at {escape(job.company_name)} (opens in a new tab)">'
              f'{label} ↗</a>') if listing else '<span>Job-specific link unavailable</span>'
    if career and (job._retained or not listing or (workday and career != shared_career)):
        action = f'<div class="listing-links">{action}{_career_search(job.company_name, career)}</div>'
    suffix = f" ({job.work_mode})"
    place = job.location[:-len(suffix)] if job.work_mode and job.location.lower().endswith(suffix.lower()) else job.location
    place = ",".join(part for part in place.split(",") if part.strip().lower() not in {"", "blank"}).strip()
    mode = (f'<span class="badge work-mode" title="Inferred from listing text; confirm with the employer">'
            f'{escape(job.work_mode)}</span>') if job.work_mode and not re.search(r"\b(remote|hybrid)\b", place, re.I) else ""
    salary = f'<span class="badge">Posted salary: {escape(job.salary_text)}</span>' if job.salary_text else ""
    return (
        f'<article class="job-listing"><div><h3>{escape(job.title)}</h3>'
        f'<p>{escape(job.company_name)} · {escape(place or "Location not listed")}</p>'
        f'<div class="listing-tags"><span class="badge signal fx-{tone}">{escape(age)}</span>{mode}'
        f'<span class="badge">{escape(_source(job.ats_type))}</span>{salary}</div>'
        f'<p class="date-evidence">{escape(evidence)}</p></div>'
        f'{action}</article>'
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
        if c.total_open or c.check_status == "link_only":
            groups[c.tier].append(c)
    body = '<p>Browse employer feeds by category, or compare dates in the <a href="/ghost-index">Ghost Index</a>.</p>'
    body += company_request_form()
    for tier, group in groups.items():
        body += f'<h2>{escape(tier)}</h2><div class="directory">'
        for c in sorted(group, key=lambda c: (-c.fresh_72h_count, c.name)):
            signal = c.grade_limit or f"{c.fresh_tier_count:,} fresh ≤3d"
            link_only = c.check_status == "link_only"
            source = "Employer website" if link_only else _source(c.ats_type)
            detail = _career_search(c.name, c.career_url) if link_only else "" if c.grade_limit else _distribution(c)
            body += (f'<article><a class="directory-link" href="/companies/{c.slug}">{_monogram(c.name)}'
                     f'{escape(c.name)}</a><p>{escape(c.domain)} · {escape(source)}</p>'
                     f'<p><strong>{c.total_open:,}</strong> indexed · {escape(signal)}</p>'
                     f'{detail}</article>')
            items.append((c.name, base + "/companies/" + c.slug))
        body += "</div>"
    if not snap or not snap.total_jobs:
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
        path = _region_path(slug, snap)
        items.append((label, base + path))
        body += f'<article><a class="directory-link" href="{escape(path)}">{_monogram(label)}{label} jobs</a>'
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
    if api:
        return JSONResponse({"detail": message}, 503 if cold else 404, headers=headers)
    html = f'<link rel="icon" type="image/svg+xml" href="/favicon.svg"><h1>{message}</h1><a href="/">Openings</a>'
    return HTMLResponse(html, 503 if cold else 404, headers=headers)


def _render_card(snap: SeoSnapshot, slug: str | None) -> bytes:
    if slug is None:
        return cards.report_card(snap)
    if slug == "":
        return cards.internship_card(snap)
    c = snap.companies[slug]
    source = "Employer website" if c.check_status == "link_only" else _source(c.ats_type)
    return cards.company_card(c, snap.generated_at, source, _days(c.median_days_open))


class _Renderers:
    def __init__(self, snap: SeoSnapshot):
        self.snap = snap
        self.sitemap = lru_cache(maxsize=2)(partial(_sitemap_xml, snap))
        self.card = lru_cache(maxsize=128)(partial(_render_card, snap))


_RENDERERS: _Renderers | None = None


def _snapshot_renderers(snap: SeoSnapshot) -> _Renderers:
    # Only the published generation owns shared caches. Publication drops them, and an
    # in-flight reader of an older snapshot renders uncached, so it cannot pin that snapshot.
    global _RENDERERS
    with _PUBLISH:
        if snap is not _SNAPSHOT:
            return _Renderers(snap)
        if _RENDERERS is None or _RENDERERS.snap is not snap:
            _RENDERERS = _Renderers(snap)
        return _RENDERERS


def _card_response(request: Request, snap: SeoSnapshot, slug: str | None = None) -> Response:
    png = _snapshot_renderers(snap).card(slug)
    return _cached(request, Response(png, media_type="image/png"))


@router.get("/internships/card.png")
@router.get("/report/card.png")
def report_card(request: Request):
    snap = get_seo_snapshot()
    if not snap or _cold(snap):
        return _error(False, cold=True)
    return _card_response(request, snap, "" if request.url.path.startswith("/internships") else None)


@router.get("/companies/{slug}/card.png")
@router.get("/companies/{slug}")
@router.get("/api/companies/{slug}")
@router.get("/jobs/{slug}")
@router.get("/api/jobs/hubs/{slug}")
def listing_page(request: Request, slug: str):
    path = request.url.path
    api = path.startswith("/api/")
    company = "/companies/" in path
    card = path.endswith("/card.png")
    snap = get_seo_snapshot()
    if not SLUG.fullmatch(slug):
        return _error(api)
    key = slug.lower()
    if company and snap and key not in snap.companies:
        key = snap.aliases.get(key, key)
    if not snap or key not in (snap.companies if company else snap.regions):
        return _error(api)
    if key != slug:
        if card:
            return RedirectResponse(f"/companies/{key}/card.png", 301)
        return RedirectResponse(path.rsplit("/", 1)[0] + "/" + key, 301)
    if _cold(snap):
        return _error(api, True)
    if card:
        return _card_response(request, snap, key)
    record = snap.companies[key] if company else snap.regions[key]
    if api:
        # Display-only evidence stays out of the existing company and hub JSON contracts.
        fields = asdict(record, dict_factory=lambda pairs: {k: v for k, v in pairs if not k.startswith("_")})
        # Match /api/jobs: the stored tier stays as-is, and these flags say whether the latest check confirmed it.
        fields["jobs"] = [{**item, "source_retained": int(bool(job._retained)),
                           "source_window_unknown": int(job._window_unknown)}
                          for item, job in zip(fields["jobs"], record.jobs, strict=True)]
        return _cached(request, JSONResponse({**fields, "generated_at": snap.generated_at}))
    name = escape(record.name)
    extra = ""
    share = ""
    sample = ""
    shared_career = ""
    if isinstance(record, CompanySeoRecord):
        from .saas import RUNTIME

        title = f"{record.name} tech jobs & listing dates"
        description = f"Explore {record.name} jobs, compare listing ages and recent updates, and follow openings directly from the employer’s career feed."
        params = {"company": record.name}
        thin = not record.health_ok or not record.total_open
        org = {"@type": "Organization", "name": record.name}
        if record.career_url:
            org["sameAs"] = record.career_url
        extra = jsonld(org)
        links = ""
        if not record._unconfirmed and record._published_count and record.fresh_count:
            recent = record.fresh_tier_count
            filters = urlencode({**params, "freshness": "fresh_72h" if recent else "7d"}, quote_via=quote)
            count = recent or record.fresh_count
            noun = "role" if count == 1 else "roles"
            label = f"fresh {noun} ≤3d" if recent else f"{noun} ≤7d"
            links = f'<a href="/?{escape(filters)}">View {count:,} {label} →</a>'
        if not record.total_open:
            alert = ""
        elif not record._published_count or not record.fully_observed:
            reason = ("No first publication dates in this sample." if not record._published_count
                      else "This feed isn’t verified for email right now.")
            alert = f'<p class="signal-summary"><strong>{reason}</strong> {ALERT_DATES}</p>'
        elif RUNTIME.ready and RUNTIME.db and RUNTIME.db.email:
            links += '<a href="#company-alerts">Free email alerts ↓</a>'
            form = alert_form("company", record.name, f"Free email alerts for {record.name}")
            alert = f'<div id="company-alerts">{form}</div>'
        else:
            alert = '<p class="signal-summary">Email alerts are unavailable. Follow the RSS feed instead.</p>'
        link_only = record.check_status == "link_only"
        if link_only:
            description = f"Visit {record.name} careers for current roles. Automatic listing checks are unavailable."
        stats = _stats(record, "Employer website" if link_only else _source(record.ats_type), record.last_checked_at, links)
        signal = (f"{record.grade_limit}. {record.publication_coverage} Date grade withheld." if record.grade_limit else
                  f"{record.fresh_pct:.1f}% unflagged with age signals ≤7d. {_split_text(record)}")
        summary = f"{record.name} · {record.total_open:,} indexed roles. {signal} ATS date signals, not hiring verdicts."
        share = _share_links(path, "Share Card (PNG)", summary, "Copy summary")
        alert += _embed(path, record.name)
        details = _company_activity(record)
        if len(record.jobs) < record.total_open:
            sample = (f'<p class="signal-summary">Showing {len(record.jobs):,} of {record.total_open:,} indexed listings. '
                      'This preview groups matching titles and locations and shows up to 50.</p>')
        if record.ats_type == "workday" and career_host(record.career_url) and any(not j._retained for j in record.jobs):
            shared_career = record.career_url
            sample += f'<p class="signal-summary">Listing moved? {_career_search(record.name, shared_career)}</p>'
        peers = [c for c in snap.companies.values() if c.slug != key and c.total_open
                 and (c.tier == record.tier or (c.domain and c.domain == record.domain))][:6]
    else:
        title = f"{record.name} tech jobs"
        description = f"Browse {record.name} tech jobs from company career sites. Compare recent listings and date signals, then apply directly with the employer."
        params = {"loc": key}
        thin = record.total_open < 5
        stats = _stats(record, "Multiple ATS feeds", snap.generated_at)
        alert = alert_form("region", key, f"Get fresh {record.name} roles (≤72h) by email")
        details = (f'<p class="signal-summary">Age signals cover all indexed listings. Excluding older / flagged listings leaves '
                   f"{record.total_open:,} roles at {record.company_count:,} companies.</p>")
        peers = [snap.companies[s] for s in record.companies]
    query = urlencode(params, quote_via=quote)
    rss = f"{_public_base_url()}/api/feed.xml?{query}&freshness=no_ghost"
    extra += f'<link rel="alternate" type="application/rss+xml" href="{escape(rss)}">'
    openings = f"/?{query}&freshness=no_ghost"
    if isinstance(record, RegionSeoRecord):
        openings += "&one_per_company=false"
    body = f"""{stats}
        <div class="cta"><a class="action primary" data-event="seo_landing_cta" href="{escape(openings)}">Search &amp; filter {name} in Openings →</a>
        <a class="action" data-event="seo_landing_cta" href="/?{escape(query)}&amp;scout=1">Watch {name} in Career Scout</a>
        {_rss_button(rss)}{share}</div>{details}{alert}<h2>Indexed roles</h2>{sample}"""
    if isinstance(record, CompanySeoRecord) and record.check_status == "link_only":
        body = stats + f'<div class="cta">{_career_search(record.name, record.career_url)}</div>'
        if record.jobs:
            body += "<h2>Earlier observations</h2>"
    items = []
    for job in record.jobs:
        items.append((job.title, job.url))
        body += _job_listing(job, shared_career)
    if not items:
        body += "<p>No current listings to show. Check the employer’s site for availability.</p>"
        if (isinstance(record, CompanySeoRecord) and not record.total_open
                and record.check_status != "link_only" and career_host(record.career_url)):
            body += f"<p>{_career_search(record.name, record.career_url)}</p>"
    if peers:
        body += '<h2>Explore employers</h2><div class="peers">' + "".join(_company_link(c) for c in peers) + "</div>"
    return _page(request, title, description, body, items, extra=extra, thin=thin)


@router.get("/og-image.png")
def og_image(request: Request):
    return _cached(request, Response(cards.home_card(), media_type="image/png"), 86400)
