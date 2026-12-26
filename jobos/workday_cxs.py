"""Bounded public Workday CXS listing reads. Only catalog endpoints are crawled."""

from __future__ import annotations

import asyncio
import logging
import re
from collections.abc import AsyncIterable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any, Literal
from urllib.parse import urlsplit

import httpx

from .crawl import CrawlPolicy, EmptySample, Oversized
from .http_policy import public_address
from .scout_ai import PlannerError

try:
    from curl_cffi import CurlError, CurlOpt
    from curl_cffi.requests import AsyncSession
except ImportError:
    AsyncSession = None

logger = logging.getLogger(__name__)

WORKDAY_INDIA_COUNTRY_ID = "c4f78be1a8f14da0ab49ce1162348a5e"
WORKDAY_API_TOTAL_CAP = 2000
WORKDAY_MAX_PAGE_SIZE = 20
MAX_GLOBAL_JOBS = 120
MAX_INDIA_JOBS = 40
MAX_PAGE_BYTES = 5 * 1024 * 1024
_HEADERS = {
    "Accept": "application/json",
    "Accept-Language": "en-US",
    "User-Agent": "Ghostless-PublicIndex/3.0 (+https://github.com/hkedia08/ghostless)",
}

_UNSAFE_URL_CHARS_RE = re.compile(r'[\s\\<>"\x00-\x1f\x7f]')
_WORKDAY_HOST_RE = re.compile(
    r"^(?P<tenant>[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)\.(?P<wd>wd[0-9]{1,3})\.myworkdayjobs\.com$"
)
_WORKDAY_CXS_PATH_RE = re.compile(
    r"^/wday/cxs/(?P<tenant>[a-z0-9][a-z0-9-]{0,62})/(?P<site>[A-Za-z0-9][A-Za-z0-9_-]{0,127})/jobs$"
)
_WORKDAY_DETAIL_PATH_RE = re.compile(r"^/job/[A-Za-z0-9._~/%()+,;:'&!-]{1,500}$")
_TRAVERSAL_RE = re.compile(r"(?:\.\.|%2e|%2f|%5c|//)", re.I)

_DAYS_AGO_RE = re.compile(r"(?:posted\s+)?(\d{1,4})\s*(\+)?\s*days?\s+ago", re.I)


# Unambiguous India-only cities, states, and country tokens (never bare "IN"!)
_INDIA_UNAMBIGUOUS_RE = re.compile(
    r"\b("
    r"india|bengaluru|bangalore|mumbai|navi mumbai|thane|pune|gurugram|gurgaon|"
    r"noida|greater noida|faridabad|ghaziabad|chennai|new delhi|delhi[\s-]+ncr|ncr|"
    r"kolkata|calcutta|ahmedabad|gandhinagar|jaipur|coimbatore|indore|chandigarh|"
    r"mohali|vadodara|mysuru|mysore|mangalore|mangaluru|visakhapatnam|vizag|"
    r"nagpur|bhubaneswar|thiruvananthapuram|trivandrum|ernakulam|nashik|rajkot|"
    r"ludhiana|dehradun|madurai|tiruchirappalli|vijayawada|warangal|lucknow|patna|"
    r"guwahati|secunderabad|whitefield|electronic city|bellandur|marathahalli|"
    r"bagmane|manyata|hitech city|hitec city|gachibowli|hinjewadi|magarpatta|"
    r"karnataka|telangana|maharashtra|tamil nadu|haryana|uttar pradesh|gujarat|"
    r"kerala|west bengal|rajasthan|madhya pradesh|andhra pradesh|odisha|bihar|assam|goa"
    r")\b"
    r"|(?:^|[\s,(/-])IND\s*[-–/]\s*[A-Za-z]",
    re.I,
)

# Cities that exist in India AND another country (accepted only if no foreign country marker)
_INDIA_CONDITIONAL_CITY_RE = re.compile(r"\b(hyderabad|kochi|cochin|surat|punjab)\b", re.I)
_FOREIGN_DISAMBIGUATOR_RE = re.compile(
    r"\b(pakistan|sindh|lahore|karachi|japan|thailand|united states|usa|u\.s\.a\.|u\.s\.|"
    r"canada|australia|united kingdom|uk|ireland|germany|france|netherlands|singapore|mexico)\b",
    re.I,
)

# Explicit US Indiana / Indio markers
_US_INDIANA_EXPLICIT_RE = re.compile(
    r"\b("
    r"indiana|indianapolis|indio|west lafayette|fort wayne|south bend|evansville|"
    r"terre haute|elkhart|kokomo|muncie|noblesville|mishawaka|valparaiso|fishers|"
    r"carmel,\s*in|bloomington,\s*in|lafayette,\s*in|greenfield,\s*in|greenwood,\s*in|"
    r"gary,\s*in|hammond,\s*in|anderson,\s*in|columbus,\s*in"
    r")\b"
    r"|\bIN\d{2,}\b"
    r"|\b(?:US|USA|United States)\s*[-–/,]\s*IN\b"
    r"|\bIN\s*[-–/,]\s*(?:US|USA|United States)\b",
    re.I,
)

# US two-letter state suffix ", IN" (e.g., "Indianapolis, IN", "Greenfield, IN", "Remote, IN")
_US_STATE_IN_SUFFIX_RE = re.compile(r"(?:,\s*|\s-\s*|\()(?-i:IN)(?=$|[\s,)/|-]|,\s*(?:US|USA|United States)\b)")


@dataclass(frozen=True)
class WorkdayEndpoint:
    url: str
    origin: str
    host: str
    tenant: str
    wd_cluster: str
    site: str
    career_url: str


def parse_workday_cxs_url(url: str) -> WorkdayEndpoint:
    if not isinstance(url, str) or len(url) > 1024 or _UNSAFE_URL_CHARS_RE.search(url) or "?" in url or "#" in url:
        raise ValueError("Invalid Workday URL")
    parts = urlsplit(url)
    host = parts.hostname or ""
    domain = _WORKDAY_HOST_RE.fullmatch(host)
    path = _WORKDAY_CXS_PATH_RE.fullmatch(parts.path)
    if (
        parts.scheme != "https"
        or parts.netloc.lower() not in {host, host + ":443"}
        or not domain
        or not path
        or domain["tenant"] != path["tenant"]
    ):
        raise ValueError("Invalid Workday endpoint")
    origin = "https://" + host
    return WorkdayEndpoint(
        origin + parts.path, origin, host, domain["tenant"], domain["wd"], path["site"], f"{origin}/{path['site']}"
    )


def validate_workday_cxs_url(url: str) -> str:
    return parse_workday_cxs_url(url).url


class _Rejected(ValueError):
    """Carry a fixed rule through the strict parser's generic ValueError, never the rejected value."""

    def __init__(self, rule: Literal["invalid_path", "invalid_title", "unexpected_encoding", "invalid_envelope",
                                     "invalid_total", "invalid_offset", "changed_total", "invalid_count"], message: str):
        super().__init__(message)
        self.rule = rule


def listing_path(path: str) -> str:
    if (not isinstance(path, str) or not _WORKDAY_DETAIL_PATH_RE.fullmatch(path)
            or _TRAVERSAL_RE.search(path) or path.endswith(("/", "_"))):
        raise _Rejected("invalid_path", "Invalid Workday listing path")
    return path


def listing_title(title: object) -> str:
    if not isinstance(title, str) or not title.strip() or re.search(r"[\x00\ud800-\udfff]", title):
        raise _Rejected("invalid_title", "Invalid Workday listing title")
    return title


@dataclass(frozen=True)
class PostedOnParse:
    age_days_fallback: int | None
    age_clamped: bool
    raw: str
    exact_iso_date: str = ""


def parse_workday_posted_on(text: str | None, *, now: datetime | None = None) -> PostedOnParse:
    raw = str(text or "").strip()
    label = raw.lower().removeprefix("posted ")
    if label in {"today", "just posted", "just now", "yesterday"}:
        return PostedOnParse(int(label == "yesterday"), False, raw)
    if match := _DAYS_AGO_RE.fullmatch(raw):
        return PostedOnParse(int(match[1]), bool(match[2]), raw)
    if re.fullmatch(r"\d{4}-\d\d-\d\d", raw):
        try:
            posted = datetime.fromisoformat(raw).replace(tzinfo=UTC)
        except ValueError:
            pass
        else:
            days = ((now or datetime.now(UTC)) - posted).days
            if days >= 0:
                return PostedOnParse(days, False, raw, raw)
    return PostedOnParse(None, False, raw)


@dataclass(frozen=True)
class IndiaFacetDiscovery:
    applied_facets: dict[str, list[str]]
    facet_mode: str
    expected_count: int | None = None
    matched_descriptors: tuple[str, ...] = ()


def is_indiana_us(location: str | None) -> bool:
    """Return True when a location string refers to US Indiana or Indio, CA (never India)."""
    loc = str(location or "").strip()
    if not loc:
        return False
    if _US_INDIANA_EXPLICIT_RE.search(loc):
        return True
    # Match US two-letter state code ", IN" ONLY when no unambiguous India token is present
    # (so "Bengaluru, IN" is India, whereas "Indianapolis, IN" / "Greenfield, IN" / "Remote, IN" is US Indiana).
    if _US_STATE_IN_SUFFIX_RE.search(loc) and not _INDIA_UNAMBIGUOUS_RE.search(loc):
        return True
    return False


def is_india_location(location: str | None) -> bool:
    """Strict India location matcher with explicit US-Indiana & foreign-city exclusion guard."""
    loc = str(location or "").strip()
    if not loc:
        return False
    if is_indiana_us(loc):
        return False
    if _INDIA_UNAMBIGUOUS_RE.search(loc):
        return True
    if _INDIA_CONDITIONAL_CITY_RE.search(loc) and not _FOREIGN_DISAMBIGUATOR_RE.search(loc):
        return True
    return False


async def _read_page(
    url: str, status: int, headers: Mapping[str, str], chunks: AsyncIterable[bytes]
) -> httpx.Response:
    request = httpx.Request("POST", url)
    metadata = {k: v for k, v in headers.items() if k.lower() in ("retry-after", "cf-mitigated")}
    if status != 200 or headers.get("cf-mitigated", "").lower() == "challenge":
        return httpx.Response(status, headers=metadata, request=request)
    if int(headers.get("content-length", "0")) > MAX_PAGE_BYTES:
        raise Oversized
    if headers.get("content-encoding", "identity").lower() != "identity":
        raise _Rejected("unexpected_encoding", "Unexpected Workday encoding")
    buf = bytearray()
    async for chunk in chunks:
        if len(buf) + len(chunk) > MAX_PAGE_BYTES:
            raise Oversized
        buf.extend(chunk)
    return httpx.Response(status, headers=metadata, content=bytes(buf), request=request)


async def _post(ep: WorkdayEndpoint, address: str, body: dict) -> httpx.Response:
    """Use a fresh connection for the vetted host/IP pair; never follow redirects or proxies."""
    if AsyncSession is not None:
        ip = f"[{address}]" if ":" in address else address
        options = {
            CurlOpt.RESOLVE: [f"{ep.host}:443:{ip}".encode()],
            CurlOpt.PROXY: b"",
            CurlOpt.MAXFILESIZE: MAX_PAGE_BYTES,
        }
        try:
            async with AsyncSession(curl_options=options, allow_redirects=False, trust_env=False, verify=True) as client:
                async with client.stream(
                    "POST",
                    ep.url,
                    json=body,
                    headers=_HEADERS,
                    timeout=6,
                    allow_redirects=False,
                    accept_encoding="identity",
                ) as response:
                    return await _read_page(ep.url, response.status_code, response.headers, response.aiter_content())
        except CurlError as exc:
            if exc.code == 63:  # CURLE_FILESIZE_EXCEEDED
                raise Oversized from exc
            if exc.code == 28:  # CURLE_OPERATION_TIMEDOUT
                raise httpx.TimeoutException("Workday request timed out") from exc
            raise httpx.TransportError("Workday transport unavailable") from exc

    target = httpx.URL(ep.url).copy_with(host=address)
    async with httpx.AsyncClient(trust_env=False, follow_redirects=False, timeout=6) as client:
        async with client.stream(
            "POST",
            target,
            json=body,
            follow_redirects=False,
            extensions={"sni_hostname": ep.host},
            headers={**_HEADERS, "Host": ep.host, "Accept-Encoding": "identity"},
        ) as response:
            return await _read_page(ep.url, response.status_code, response.headers, response.aiter_bytes())


def reported_total(page: object) -> int | None:
    if not isinstance(page, dict) or not isinstance(page.get("jobPostings"), list):
        raise _Rejected("invalid_envelope", "Invalid Workday page")
    reported = page.get("total")
    if reported is not None and (type(reported) is not int or reported < 0):
        raise _Rejected("invalid_total", "Invalid Workday total")
    return reported


def checked_page_size(page: dict, expected_offset: int, total: int | None) -> int:
    offset = page.get("offset", expected_offset)
    if type(offset) is not int or offset != expected_offset:
        raise _Rejected("invalid_offset", "Workday offset changed during pagination")
    # CXS can return zero instead of repeating the first page's total.
    if offset and page.get("total") not in (None, 0, total):
        raise _Rejected("changed_total", "Workday total changed during pagination")
    count = len(page["jobPostings"])
    if count > WORKDAY_MAX_PAGE_SIZE or (total is not None and offset + count > total):
        raise _Rejected("invalid_count", "Inconsistent Workday page")
    return count


@dataclass
class _Window:
    """One board, one scan. A retry starts at the first page not yet validated."""

    facets: dict[str, list[str]]
    seen: dict[str, dict] = field(default_factory=dict)
    window_ids: set[str] = field(default_factory=set)
    india: bool = False
    offset: int = 0
    total: int | None = None
    truncated: bool = False
    stage: str = "resolve"

    def accept(self, board: dict, response: httpx.Response) -> bool:
        """Advance only after validating the whole page. Return True at the end of both windows."""
        from .scanner import parse_jobs_from_response

        self.stage = "http"
        if response.status_code != 200 or response.headers.get("cf-mitigated", "").lower() == "challenge":
            raise httpx.HTTPStatusError("Workday page unavailable", request=response.request, response=response)
        self.stage = "json"
        page = response.json()
        self.stage = "envelope"
        reported = reported_total(page)
        self.stage = "pagination"
        offset = self.offset
        total = self.total if offset else reported
        count = checked_page_size(page, offset, total)
        self.stage = "rows"
        jobs = parse_jobs_from_response("workday", board, page, 200, strict=True)
        if not offset and not self.india:
            self.stage = "facets"
            self.facets = discover_india_facets(page.get("facets")).applied_facets or self.facets

        # Stubs consume page slots, not identities. Never commit rows from a rejected page.
        self.truncated |= count != len(jobs)
        for job in jobs:
            key = job["external_job_id"]
            if self.india:
                if is_indiana_us(job["location"]):
                    continue
                self.truncated |= key not in self.seen
                if not re.search(r"\bindia\b", job["location"], re.I):
                    job["location"] = (job["location"] + " · India").lstrip(" ·")
            self.window_ids.add(key)
            self.seen[key] = job
        cap = MAX_INDIA_JOBS if self.india else MAX_GLOBAL_JOBS
        if total is not None and count == WORKDAY_MAX_PAGE_SIZE and offset + count < min(total, cap):
            self.total = total
            self.offset += WORKDAY_MAX_PAGE_SIZE
            return False
        self.truncated |= total is None or total >= WORKDAY_API_TOTAL_CAP or total != len(self.window_ids)
        if not self.india and self.facets and total != 0:
            self.india, self.offset, self.total = True, 0, None
            self.window_ids.clear()
            return False
        if self.truncated and not self.seen:
            self.stage = "coverage"
            raise EmptySample("No usable Workday observations")
        return True


async def fetch_board(board: dict, policy: CrawlPolicy, sem: asyncio.Semaphore) -> tuple[dict, list, bool]:
    ep = parse_workday_cxs_url(board["url"])
    window = _Window(board.get("india_applied_facets") or {})
    attempts = 0
    terminal_reason = ""
    rejected_rule = ""

    def failure(outcome: str, reason: str, status: int | None) -> None:
        nonlocal terminal_reason
        if outcome == "terminal":
            terminal_reason = reason
        # Detail is for operators only. Retry and prefix decisions use the original policy category.
        if reason == "invalid":
            reason = rejected_rule or {"json": "invalid_json", "rows": "invalid_row",
                                       "coverage": "empty_sample"}.get(window.stage, reason)
        logger.warning("Workday board=%s outcome=%s attempt=%d window=%s offset=%d stage=%s reason=%s validated=%d status=%s",
                       ep.tenant, outcome, attempts, "india" if window.india else "global", window.offset,
                       window.stage, reason, len(window.seen), status if status is not None else "none")

    async def attempt(index: int) -> list:
        nonlocal attempts, rejected_rule
        attempts = index + 1
        rejected_rule = ""
        # Pages from different attempts cannot establish complete coverage.
        if window.india or window.offset:
            window.truncated = True
        async with asyncio.timeout(20):
            window.stage = "resolve"
            try:
                address = await public_address(ep.host)
            except PlannerError as exc:
                raise ValueError("Unusable Workday destination") from exc
            while True:
                body = {
                    "appliedFacets": window.facets if window.india else {},
                    "limit": WORKDAY_MAX_PAGE_SIZE,
                    "offset": window.offset,
                    "searchText": "",
                }
                if window.offset or window.india:
                    window.stage = "pacing"
                    await policy.sleep(policy.jitter(0.15, 0.35))
                window.stage = "transport"
                try:
                    if window.accept(board, await _post(ep, address, body)):
                        return list(window.seen.values())
                except ValueError as exc:
                    rejected = exc if isinstance(exc, _Rejected) else exc.__cause__
                    if isinstance(rejected, _Rejected):
                        rejected_rule = rejected.rule
                    raise

    async with policy.lanes[ep.wd_cluster], sem:
        jobs = await policy.fetch("workday", board["name"], attempt, cluster=ep.wd_cluster,
                                  on_failure=failure, partial=lambda: window.truncated)
        until = policy.cooldown_until("workday", ep.wd_cluster)
    result = {**board, "_skipped": not attempts, "_cooldown_until": until}
    # Keep the error outcome and circuit state even when earlier pages can contribute observations.
    if (jobs is None and window.seen and window.stage != "resolve"
            and terminal_reason in {"timeout", "request_timeout", "transport_error", "server_error", "invalid", "oversized"}):
        policy.providers["workday"].partial += 1
        policy.providers["workday"].partial_errors += 1
        return {**result, "truncated": True, "_verified_prefix": True}, list(window.seen.values()), False
    return {**result, "truncated": jobs is not None and window.truncated}, jobs or [], jobs is not None


def verified_prefix(board: dict, jobs: list) -> bool:
    """Only a marked, positive Workday sample can be published after a terminal failure."""
    return bool(board.get("ats_type") == "workday" and board.get("truncated") and board.get("_verified_prefix") and jobs)


def discover_india_facets(facets: list[dict[str, Any]] | None) -> IndiaFacetDiscovery:
    """Prefer an exact country facet; never infer India from a free-text search."""
    if not isinstance(facets, list):
        return IndiaFacetDiscovery(applied_facets={}, facet_mode="none")

    def _walk_country(nodes: list[dict[str, Any]], parent_param: str = "") -> IndiaFacetDiscovery | None:
        for node in nodes:
            if not isinstance(node, dict):
                continue
            fp = str(node.get("facetParameter") or parent_param or "").strip()
            vals = node.get("values")
            if isinstance(vals, list):
                # Do not mistake individual city entries under `locations` for a country facet
                if fp != "locations":
                    found = _walk_country(vals, fp)
                    if found is not None:
                        return found
                continue
            val_id = str(node.get("id") or "").strip()
            desc = str(node.get("descriptor") or "").strip()
            count = node.get("count") if isinstance(node.get("count"), int) else None
            if fp and val_id and (val_id == WORKDAY_INDIA_COUNTRY_ID or desc.lower() == "india"):
                return IndiaFacetDiscovery(
                    applied_facets={fp: [val_id]},
                    facet_mode="country_facet",
                    expected_count=count,
                    matched_descriptors=(desc or "India",),
                )
        return None

    tier1 = _walk_country(facets)
    if tier1 is not None:
        return tier1

    # Tier 2: Collect India location UUIDs under `locations` facet (e.g., Cisco, Palo Alto, BrowserStack)
    loc_ids: list[str] = []
    loc_descs: list[str] = []
    loc_count_sum = 0

    def _walk_locations(nodes: list[dict[str, Any]], in_locations: bool = False) -> None:
        nonlocal loc_count_sum
        for node in nodes:
            if not isinstance(node, dict):
                continue
            fp = str(node.get("facetParameter") or "").strip()
            vals = node.get("values")
            if isinstance(vals, list):
                _walk_locations(vals, in_locations or (fp == "locations"))
                continue
            if in_locations:
                val_id = str(node.get("id") or "").strip()
                desc = str(node.get("descriptor") or "").strip()
                if val_id and is_india_location(desc):
                    loc_ids.append(val_id)
                    loc_descs.append(desc)
                    if isinstance(node.get("count"), int):
                        loc_count_sum += node["count"]

    _walk_locations(facets)
    if loc_ids:
        return IndiaFacetDiscovery(
            applied_facets={"locations": loc_ids},
            facet_mode="locations_facet",
            expected_count=loc_count_sum or None,
            matched_descriptors=tuple(loc_descs),
        )

    return IndiaFacetDiscovery(applied_facets={}, facet_mode="none")
