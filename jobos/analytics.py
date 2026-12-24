"""Bounded first-party counters. Request text and network addresses never enter the buffer."""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import re
import secrets
import threading
from collections import Counter, defaultdict
from datetime import UTC, datetime, timedelta

from fastapi import HTTPException, Request
from fastapi.staticfiles import StaticFiles

from .history import database_errors
from .http_policy import client_ip
from .saas.storage import Database, Tx

logger = logging.getLogger(__name__)
_BOT = re.compile(r"bot|crawl|spider|slurp|headless|curl|wget|python-urllib|python-requests|httpx|"
                  r"kube-probe|healthcheck|uptime|monitoring|pingdom|datadog|statuscake|go-http-client|"
                  r"yandex|anthropic-ai|facebookexternalhit|whatsapp", re.I)
_READER = re.compile(r"Feedly|Inoreader|Slackbot-RSS", re.I)
_PAGES = {"/": "home", "/ghost-index": "ghost_index", "/check": "check", "/report": "report",
          "/internships": "internships", "/companies": "companies", "/pricing": "pricing",
          "/companies/{slug}": "company_detail", "/jobs/{slug}": "jobs_hub", "/jobs": "jobs_hub",
          "/check/{ats}/{slug}/{job_id}": "receipt"}
_HTTP_FAMILIES = {
    **_PAGES, "/robots.txt": "robots", "/sitemap.xml": "sitemap", "/healthz": "health",
    "/readyz": "health", "/livez": "health", "/api/jobs": "jobs_api", "/api/jobs/hubs/{slug}": "jobs_api",
    "/api/companies": "companies_api", "/api/companies/{slug}": "companies_api", "/api/check-url": "check_api",
    "/api/ghost-index": "ghost_index_api", "/api/feed.xml": "rss", "/api/scout/feed.xml": "scout_rss",
}
_TOPICS = {
    "software engineer": "Software engineering", "swe": "Software engineering",
    "backend": "Backend engineering", "frontend": "Frontend engineering",
    "data": "Data roles", "ml": "Machine learning", "machine learning": "Machine learning",
    "intern": "Internships", "internship": "Internships", "security": "Security roles",
    "python": "Python roles", "rust": "Rust roles", "sre": "Site reliability",
    "devops": "Platform operations", "ai": "AI roles", "product": "Product roles",
}
_PLACES = {"india": "India", "us": "US", "europe": "Europe", "remote": "Remote", "bengaluru": "Bengaluru",
           "bangalore": "Bengaluru", "pune": "Pune", "mumbai": "Mumbai", "noida": "Noida",
           "hyderabad": "Hyderabad", "gurgaon": "Gurugram", "gurugram": "Gurugram", "chennai": "Chennai"}


def is_bot(request: Request, *, rss: bool = False) -> bool:
    ua = request.headers.get("user-agent", "")
    return not ua or bool(_BOT.search(ua) and not (rss and _READER.search(ua)))


def _http_family(request: Request, status: int) -> str:
    # StaticFiles is a mount, not a FastAPI route. Only fixed labels leave this function.
    if isinstance(request.scope.get("endpoint"), StaticFiles):
        return "static"
    path = getattr(request.scope.get("route"), "path", "")
    if not path:
        return "unmatched_api" if request.scope["path"].startswith("/api/") else "unmatched"
    if status == 404:
        if path in {"/auth/login", "/auth/logout", "/auth/callback"}:
            return "auth_disabled"
        if path in {"/api/admin/metrics", "/api/admin/company-requests"}:
            return "admin_disabled"
        if path in {"/api/companies/{company_name}/contacts", "/api/scout/plan", "/api/scout/snapshot", "/api/scout/feed.xml"}:
            return "feature_disabled"
    if path.endswith((".png", ".svg")):
        return "image"
    if path.startswith(("/api/me/", "/auth/", "/api/account", "/api/billing/")):
        return "account"
    if path.startswith(("/alerts/", "/api/alerts/")):
        return "alerts"
    return _HTTP_FAMILIES.get(path, "api" if path.startswith("/api/") else "other_route")


def search_category(text: str) -> str | None:
    """Only fixed vocabulary can reach reports; never log arbitrary words, identifiers or URLs."""
    if len(text) > 40 or not re.fullmatch(r"[a-zA-Z ]+", text):
        return None
    terms = text.lower().split()
    place = _PLACES.get(terms[-1]) if terms else None
    if place:
        terms.pop()
    topic = _TOPICS.get(" ".join(terms))
    return f"{topic} · {place}" if topic and place else topic


def _day() -> str:
    return datetime.now(UTC).date().isoformat()


def _visitor(salt: bytes, request: Request, purpose: str) -> str:
    ua = request.headers.get("user-agent", "").lower()
    family = next((x for x in ("firefox", "edg/", "chrome", "safari") if x in ua), "other")
    device = next((x for x in ("android", "iphone", "windows", "linux", "macintosh") if x in ua), "other")
    value = f"{purpose}|{client_ip(request)}|{family}|{device}"
    return hmac.new(salt, value.encode(), hashlib.sha256).hexdigest()[:16]


def daily_salt(tx: Tx, day: str) -> bytes:
    tx.advisory_lock(7262_0005)
    row = tx.one("SELECT salt_hex FROM analytics_daily_salts WHERE day=?", (day,))
    if row:
        return bytes.fromhex(row["salt_hex"])
    salt = secrets.token_bytes(32)
    tx.run("INSERT INTO analytics_daily_salts VALUES (?,?)", (day, salt.hex()))
    return salt


def vote_identity(tx: Tx, request: Request, day: str) -> str:
    return _visitor(daily_salt(tx, day), request, "vote")


class AnalyticsBuffer:
    def __init__(self):
        self.lock = threading.Lock()
        self.flush_lock = threading.Lock()
        self.counts = Counter()
        self.http_errors = defaultdict(Counter)
        self.visitors = set()
        self.queries = Counter()
        self.salt = None
        self.day = None
        self.db = None

    def record(self, metric: str, dimension: str = "all") -> None:
        with self.lock:
            if self.db:
                self.counts[_day(), metric, dimension] += 1

    def http_error(self, request: Request, status: int) -> None:
        family = _http_family(request, status)
        with self.lock:
            self.http_errors[status][family] += 1

    def search(self, query: str, location: str, zero: bool) -> None:
        day = _day()
        label = search_category(query)
        region = location if location in ("india", "us", "europe", "remote") else "all"
        with self.lock:
            if not self.db:
                return
            self.counts[day, "search", region] += 1
            if zero:
                self.counts[day, "search_zero", region] += 1
            if label:
                self.queries[day, label, zero] += 1

    def visit(self, request: Request, status: int, content_type: str) -> None:
        if not self.db or status != 200 or is_bot(request):
            return
        path = getattr(request.scope.get("route"), "path", "")
        if path in _PAGES and content_type == "text/html":
            self.record("page_view", _PAGES[path])
        elif path not in {"/api/jobs", "/api/check-url"}:
            return
        if path.startswith("/api/") and (request.headers.get("x-ghostless-client") == "extension"
                                        or request.query_params.get("source") == "extension"):
            self.record("extension_lookup", "jobs" if path == "/api/jobs" else "check_url")
        with self.lock:
            if self.day != _day() or not self.salt or len(self.visitors) >= 250_000:
                return
            try:
                token = _visitor(self.salt, request, "visit")
            except HTTPException:
                return  # Untrusted forwarding metadata cannot identify a visitor.
            self.visitors.add((self.day, token))

    def flush(self) -> None:
        # Operational failures must remain visible even when history storage is unavailable.
        with self.lock:
            errors, self.http_errors = self.http_errors, defaultdict(Counter)
        for status, families in errors.items():
            logger.warning("http_errors status=%d count=%d families=%s", status, families.total(),
                           json.dumps(families, sort_keys=True, separators=(",", ":")))
        if not self.db:
            return
        with self.flush_lock:
            today = _day()
            with self.lock:
                if self.day == today and not (self.counts or self.queries or self.visitors):
                    return
                counts, self.counts = self.counts, Counter()
                visitors, self.visitors = self.visitors, set()
                queries, self.queries = self.queries, Counter()
            try:
                with self.db.tx() as tx:
                    salt = daily_salt(tx, today)
                    cutoff = datetime.fromisoformat(today)
                    yesterday = (cutoff - timedelta(days=1)).date().isoformat()
                    if self.day != today:
                        tx.run("DELETE FROM analytics_daily_salts WHERE day<?", (today,))
                        for table in ("funnel_daily_visitors", "company_request_votes"):
                            tx.run(f"DELETE FROM {table} WHERE day<?", (yesterday,))
                    topic_cutoff = (cutoff - timedelta(days=29)).date().isoformat()
                    tx.run("DELETE FROM funnel_query_daily WHERE day<?", (topic_cutoff,))
                    tx.insert_many("funnel_daily_visitors", [dict(day=day, visitor_hash=token)
                                   for day, token in visitors if day >= yesterday], "(day,visitor_hash) DO NOTHING")
                    tx.run("INSERT INTO funnel_daily_rollups(day,metric,dimension,count)"
                           " SELECT day,'unique_visitors','all',COUNT(*) FROM funnel_daily_visitors WHERE day>=? GROUP BY day"
                           " ON CONFLICT(day,metric,dimension) DO UPDATE SET count=excluded.count", (yesterday,))
                    tx.insert_many("funnel_daily_rollups",
                                   [dict(day=d, metric=m, dimension=k, count=n) for (d, m, k), n in counts.items()],
                                   "(day,metric,dimension) DO UPDATE SET count=funnel_daily_rollups.count+excluded.count")
                    tx.insert_many("funnel_query_daily", [
                        dict(day=d, query_norm=q, searches=queries[d, q, False]+queries[d, q, True], zero_results=queries[d, q, True])
                        for d, q in {(day, label) for day, label, _ in queries if day >= topic_cutoff}],
                        "(day,query_norm) DO UPDATE SET searches=funnel_query_daily.searches+excluded.searches,"
                        "zero_results=funnel_query_daily.zero_results+excluded.zero_results")
                with self.lock:
                    self.salt, self.day = salt, today
            except database_errors() as exc:
                with self.lock:
                    self.counts.update(counts)
                    self.queries.update(queries)
                    self.visitors.update(visitors)
                    while len(self.visitors) > 250_000:
                        self.visitors.pop()
                    if self.day != today:
                        self.salt = None
                logger.warning("Funnel flush delayed (%s)", type(exc).__name__)


buffer = AnalyticsBuffer()


def start(db: Database | None) -> None:
    global buffer
    buffer = AnalyticsBuffer()
    buffer.db = db
    buffer.flush()


def query_admin_metrics(db: Database, days: int = 14) -> dict:
    from .company_requests import ranked_requests
    from .live_index import LIVE_INDEX_STATE

    days = max(1, min(90, days))
    generated = datetime.now(UTC)
    today = generated.date()
    first = (today - timedelta(days=days - 1)).isoformat()
    last = today.isoformat()
    topic_first = max(first, (today - timedelta(days=29)).isoformat())
    with db.read_tx() as tx:
        rows = tx.all("SELECT * FROM funnel_daily_rollups WHERE day BETWEEN ? AND ? ORDER BY day", (first, last))
        topics = tx.all("SELECT query_norm AS query,SUM(searches) AS searches,SUM(zero_results) AS zero_results"
                        " FROM funnel_query_daily WHERE day BETWEEN ? AND ? GROUP BY query_norm"
                        " ORDER BY searches DESC, query_norm", (topic_first, last))
        boards = tx.one("SELECT COUNT(*) AS boards_tracked, MAX(last_checked_at) AS last_crawl_at FROM board_crawl_state")
        health = tx.one("SELECT COUNT(*) AS total_observations, COUNT(disappeared_at) AS closed_observations,"
                        " COUNT(superseded_by_external_id) AS silent_reposts_caught,"
                        " COALESCE(SUM(reappearance_count),0) AS same_id_reappearances FROM job_observations")
    totals, checks, surfaces = Counter(), Counter(), Counter()
    found = 0
    daily = defaultdict(Counter)
    for r in rows:
        metric, n = r["metric"], r["count"]
        totals[metric] += n
        daily[r["day"]][metric] += n
        if metric == "check_url":
            checks[r["dimension"]] += n
        elif metric == "direct_apply":
            surface = r["dimension"]
            surfaces[surface if surface in {"openings", "company_page", "check", "internships"} else "unknown"] += n
        elif metric == "company_request" and r["dimension"] == "found":
            found += n

    # Only outcomes of the same event have a denominator. No events are joined to visitors or to each other.
    def share(n, total):
        return round(100 * n / total, 1) if total else None

    summary = dict(daily_visitor_buckets_sum=totals["unique_visitors"], unique_visitors_sum=totals["unique_visitors"],
                   page_views=totals["page_view"],
                   searches=totals["search"], zero_result_searches=totals["search_zero"],
                   zero_result_rate_pct=share(totals["search_zero"], totals["search"]),
                   filter_search_events=totals["filter_search"], saved_search_events=totals["saved_search"],
                   check_url_submits=totals["check_url"], direct_apply_clicks=totals["direct_apply"],
                   alert_requested=totals["alert_requested"], alert_confirmed=totals["alert_confirmed"],
                   rss_hits=totals["rss_hit"], extension_lookups=totals["extension_lookup"],
                   company_requests=totals["company_request"], company_requests_found=found,
                   company_request_found_pct=share(found, totals["company_request"]))
    health.update(boards, active_observations=health["total_observations"]-health["closed_observations"],
                  hydrated_on_boot=LIVE_INDEX_STATE.get("hydrated_from_history", False))
    zero = sorted((t for t in topics if t["zero_results"]), key=lambda t: -t["zero_results"])

    by_metric = {}
    for metric in sorted(totals):
        observed = [day for day, counts in daily.items() if counts[metric]]
        if observed:
            by_metric[metric] = dict(first_day=observed[0], last_day=observed[-1], days_with_events=len(observed))
    coverage = dict(start_day=first, end_day=last, days_with_rollups=len(daily),
                    search_categories_start_day=topic_first, by_metric=by_metric)
    scope = {
        "window": "Persisted UTC rollups only, including today's partial data. Not cumulative public counters.",
        "coverage": "Event days do not prove complete collection. Caches, automation filters and lost pings affect counts.",
        "unique_visitors_sum": "unique_visitors_sum aliases daily_visitor_buckets_sum: daily network/browser buckets, not unique people.",
        "journeys": "Unlinked events cannot measure conversion, retention or completed applications.",
        "searches": "First-page /api/jobs requests with a nonblank query, not distinct searches.",
        "filter_search_events": "Pings for search submissions and selected filter controls; may overlap searches.",
        "saved_search_events": "Browser saved-search pings, not local role saves or opt-in Workspace actions.",
        "direct_apply_clicks": "Apply link pings by reported surface, not confirmed visits.",
        "alerts": "Guest confirmation sends and first successful confirmation POSTs, counted on their own days.",
        "company_request_probe_hit_rate": "Legacy alias of company_request_found_pct, including cached outcomes.",
        "snapshots": "moat_health and top_company_requests are not windowed. last_crawl_at is an attempt, not publication.",
    }
    rates = {"visitor_to_search": None, "search_to_direct_apply": None, "alert_confirm_rate": None,
             "company_request_probe_hit_rate": summary["company_request_found_pct"]}
    return dict(window_days=days, generated_at=generated.isoformat(), summary=summary,
                coverage=coverage, scope=scope, funnel_conversion_pct=rates, direct_apply_by_surface=surfaces,
                daily_series=[dict(day=d, **values) for d, values in daily.items()],
                top_searches=topics[:20], top_zero_result_searches=zero[:20], check_url_by_ats=checks,
                top_company_requests=ranked_requests(db, 10), moat_health=health)
