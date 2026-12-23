"""Bounded public Workday CXS listing reads. Only catalog endpoints are crawled."""

from __future__ import annotations

import asyncio
import re
from collections.abc import AsyncIterable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any
from urllib.parse import urlsplit

import httpx

from .crawl import CrawlPolicy, Oversized
from .http_policy import public_address
from .scout_ai import PlannerError

try:
    from curl_cffi import CurlError, CurlOpt
    from curl_cffi.requests import AsyncSession
except ImportError:
    AsyncSession = None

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


def listing_path(path: str) -> str:
    if (not isinstance(path, str) or not _WORKDAY_DETAIL_PATH_RE.fullmatch(path)
            or _TRAVERSAL_RE.search(path) or path.endswith(("/", "_"))):
        raise ValueError("Invalid Workday listing path")
    return path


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
        raise ValueError("Unexpected Workday encoding")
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


async def fetch_board(board: dict, policy: CrawlPolicy, sem: asyncio.Semaphore) -> tuple[dict, list, bool]:
    from .scanner import parse_jobs_from_response

    ep = parse_workday_cxs_url(board["url"])
    cluster = ep.wd_cluster
    truncated = True
    attempted = False

    async def attempt(_index: int) -> list:
        nonlocal attempted
        attempted = True
        async with asyncio.timeout(20):
            return await window()

    async def window() -> list:
        nonlocal truncated
        try:
            address = await public_address(ep.host)
        except PlannerError as exc:
            raise ValueError("Unusable Workday destination") from exc
        seen = {}
        truncated = False
        facets = board.get("india_applied_facets")
        global_total = None
        for india, cap in ((False, MAX_GLOBAL_JOBS), (True, MAX_INDIA_JOBS)):
            if india and (not facets or global_total == 0):
                break
            for offset in range(0, cap, WORKDAY_MAX_PAGE_SIZE):
                body = {
                    "appliedFacets": facets if india else {},
                    "limit": WORKDAY_MAX_PAGE_SIZE,
                    "offset": offset,
                    "searchText": "",
                }
                if offset or india:
                    await policy.sleep(policy.jitter(0.15, 0.35))
                response = await _post(ep, address, body)
                if response.headers.get("cf-mitigated", "").lower() == "challenge":
                    raise httpx.HTTPStatusError("Workday challenge", request=response.request, response=response)
                response.raise_for_status()
                if response.status_code != 200:
                    raise ValueError("Incomplete Workday response")
                page = response.json()
                if not isinstance(page, dict):
                    raise ValueError("Invalid Workday page")
                if not offset:
                    total = page.get("total")
                    if total is not None and (type(total) is not int or total < 0):
                        raise ValueError("Invalid Workday total")
                    if not india:
                        global_total = total
                        facets = discover_india_facets(page.get("facets")).applied_facets or facets
                elif page.get("total") not in (None, 0, total):
                    raise ValueError("Workday total changed during pagination")
                jobs = parse_jobs_from_response("workday", board, page, 200, strict=True)
                # A stub occupies a CXS page slot, but cannot establish listing identity.
                raw_count = len(page["jobPostings"])
                if raw_count != len(jobs):
                    truncated = True
                if raw_count > WORKDAY_MAX_PAGE_SIZE or (total is not None and offset + raw_count > total):
                    raise ValueError("Inconsistent Workday page")
                for job in jobs:
                    if india:
                        if is_indiana_us(job["location"]):
                            continue
                        if job["external_job_id"] not in seen:
                            truncated = True
                        if not re.search(r"\bindia\b", job["location"], re.I):
                            job["location"] = (job["location"] + " · India").lstrip(" ·")
                    seen[job["external_job_id"]] = job
                if total is None or raw_count < WORKDAY_MAX_PAGE_SIZE or offset + raw_count == total:
                    break
            if not india:
                truncated |= global_total is None or global_total >= WORKDAY_API_TOTAL_CAP or global_total != len(seen)
        return list(seen.values())

    async with policy.lanes[cluster], sem:
        jobs = await policy.fetch("workday", board["name"], attempt, cluster=cluster)
    return {**board, "truncated": truncated, "_skipped": not attempted}, jobs or [], jobs is not None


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
