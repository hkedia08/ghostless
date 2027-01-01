"""Credential-free browser extension endpoints backed by the published SEO snapshot."""

from __future__ import annotations

import os
import re
import threading
import time
from collections import OrderedDict, defaultdict, deque
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Literal

from fastapi import APIRouter, HTTPException, Request, Response
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator

from . import analytics, checker, seo
from .ghost_xray import HIDDEN_REPOST_GAP_DAYS, parse_iso_datetime
from .http_policy import client_ip

if TYPE_CHECKING:
    from .seo import JobCard, SeoSnapshot

router = APIRouter(prefix="/api/ext")
SCHEMA_VERSION = 1
MAX_EXT_BODY_BYTES = 16 * 1024  # 16 KiB hard cap
MAX_BATCH_ITEMS = 25
BATCH_RATE_LIMIT_PER_MIN = 60
LIVE_CHECK_RATE_LIMIT_PER_MIN = 15

CHECK_CACHE = "public, max-age=300, s-maxage=900, stale-while-revalidate=1800"

_CLIENT_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,32}$")
_CTRL_RE = re.compile(r"[\x00-\x1f\x7f]")
_EXT_ORIGIN_RE = re.compile(r"chrome-extension://[a-p]{32}|moz-extension://[a-f0-9]{8}-(?:[a-f0-9]{4}-){3}[a-f0-9]{12}")

_LEGAL_SUFFIX_RE = re.compile(
    r"\b(?:inc\.?|incorporated|llc|l\.l\.c\.?|ltd\.?|limited|pvt\.?|private|"
    r"corp\.?|corporation|co\.?|company|technologies|technology|tech|software|"
    r"labs|systems|solutions|holdings|group|india|usa|us|uk|global)\b",
    re.IGNORECASE,
)
_LOCATION_SUFFIX_RE = re.compile(
    r"\s+[-–—|]\s+(?:remote|hybrid|onsite|on-site|us|usa|india|europe|emea|apac|"
    r"bengaluru|bangalore|new york|san francisco|london|seattle|austin)\b.*$",
    re.IGNORECASE,
)
_PAREN_RE = re.compile(r"\([^)]*\)")

_ROLE_LEVEL_TOKENS = frozenset(
    {
        "intern",
        "internship",
        "junior",
        "jr",
        "entry",
        "associate",
        "senior",
        "sr",
        "staff",
        "principal",
        "distinguished",
        "manager",
        "director",
        "vp",
        "head",
        "lead",
    }
)
_NO_LEVELS: frozenset[str] = frozenset()


def norm_company(name: str) -> str:
    """Normalize employer names by stripping legal/geographic suffixes."""
    cleaned = _LEGAL_SUFFIX_RE.sub(" ", name.lower().replace("&", " and "))
    return re.sub(r"[^a-z0-9]+", " ", cleaned).strip()


def norm_title_exact(title: str) -> str:
    """Lowercase alphanumeric title normalization for Tier-2 exact matching."""
    return re.sub(r"[^a-z0-9]+", " ", title.lower()).strip()


def norm_title_fuzzy(title: str) -> str:
    """Strip parenthetical and trailing location hints for Tier-3 fuzzy matching."""
    stripped = _PAREN_RE.sub(" ", title)
    stripped = _LOCATION_SUFFIX_RE.sub("", stripped)
    return re.sub(r"[^a-z0-9]+", " ", stripped.lower()).strip()


def tokenize(text: str) -> frozenset[str]:
    return frozenset(tok for tok in text.split() if len(tok) > 1)


def has_role_level_conflict(tokens_a: frozenset[str], tokens_b: frozenset[str]) -> bool:
    levels_a = tokens_a & _ROLE_LEVEL_TOKENS
    levels_b = tokens_b & _ROLE_LEVEL_TOKENS
    return bool(levels_a and levels_b and levels_a.isdisjoint(levels_b))


class LookupItem(BaseModel):
    model_config = ConfigDict(extra="forbid")

    client_id: str = Field(min_length=1, max_length=32)
    url: str | None = Field(default=None, max_length=512)
    company: str | None = Field(default=None, max_length=120)
    title: str | None = Field(default=None, max_length=200)
    location: str | None = Field(default=None, max_length=120)

    @field_validator("client_id")
    @classmethod
    def _validate_client_id(cls, value: str) -> str:
        if not _CLIENT_ID_RE.fullmatch(value):
            raise ValueError("Invalid client_id format")
        return value

    @field_validator("url", "company", "title", "location")
    @classmethod
    def _reject_control_chars(cls, value: str | None) -> str | None:
        if value is not None and _CTRL_RE.search(value):
            raise ValueError("Control characters are not allowed")
        return value.strip() if value is not None else None


class BatchLookupRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    surface: Literal["ats", "linkedin", "indeed", "workday", "popup"]
    items: list[LookupItem] = Field(min_length=1, max_length=MAX_BATCH_ITEMS)


@dataclass(frozen=True, slots=True)
class IndexedJob:
    card: JobCard
    company_slug: str
    board: str
    job_id: str
    published: str
    updated: str
    repost_count: int

    def wire(self, base: str) -> dict:
        card = self.card
        result = _job(
            base,
            card.ats_type,
            self.board,
            self.job_id,
            card.company_name,
            card.title,
            self.published,
            self.updated,
            card.days_open,
            card.freshness_tier,
            card.updated_after or 0,
            self.repost_count,
            card.age_clamped,
        )
        if card._retained:
            result.update(tier="UNKNOWN", badge_label="UNCONFIRMED", verdict=card._retained,
                          days_open=None, repost_gap_days=0, source_retained=True, receipt_url="", card_png_url="")
        return result


def _job(base, ats, board, job_id, company, title, published, updated, days, tier, gap, reposts, clamped=False):
    receipt = ""
    if ats in checker._APIS and board and job_id:
        receipt = f"{base}/check/{ats}/{board}/{job_id}"
    if days is None:
        label = "AGE UNKNOWN"
    elif gap >= HIDDEN_REPOST_GAP_DAYS:
        label = f"REFRESHED · +{gap}d"
    elif not published and updated:
        label = f"UPDATED · {days}d"
    else:
        label = f"{'OPEN >45d' if tier == 'GHOST' else tier} · {days}{'+' if clamped else ''}d"
    return dict(
        ats=ats,
        slug=board,
        job_id=job_id,
        company=company,
        title=title,
        first_published=published,
        updated_at=updated,
        days_open=days,
        age_clamped=bool(clamped),
        repost_gap_days=gap,
        repost_count=reposts,
        tier=tier,
        badge_label=label,
        verdict=label,
        receipt_url=receipt,
        card_png_url=receipt + "/card.png" if receipt else "",
    )


@dataclass(slots=True)
class _TitleGroup:
    """One bit per title of the same token count at one employer."""

    postings: dict[str, int] = field(default_factory=dict)
    entries: list[tuple[frozenset[str], IndexedJob]] = field(default_factory=list)

    def add(self, tokens, job):
        bit = 1 << len(self.entries)
        # Postings already encode every token. Only role levels are needed to veto a match.
        self.entries.append((tokens & _ROLE_LEVEL_TOKENS or _NO_LEVELS, job))
        for token in tokens:
            self.postings[token] = self.postings.get(token, 0) | bit

    def best(self, tokens, size):
        # Jaccard >= 3/4 requires at least ceil(3 * (|A| + |B|) / 7) shared tokens.
        required = (3 * (len(tokens) + size) + 6) // 7
        masks = [self.postings[t] for t in tokens if t in self.postings]
        if len(masks) < required:
            return 0, None
        # hits[k] marks all titles containing at least k of the tokens processed so far.
        hits = [-1] + [0] * len(masks)
        for i, mask in enumerate(masks, 1):
            for k in range(i, 0, -1):
                hits[k] |= hits[k - 1] & mask
        for overlap in range(len(masks), required - 1, -1):
            matches = hits[overlap]
            while matches:
                bit = matches & -matches
                levels, job = self.entries[bit.bit_length() - 1]
                if not has_role_level_conflict(tokens, levels):
                    return overlap / (len(tokens) + size - overlap), job
                matches ^= bit
        return 0, None


class ExtLookupIndex:
    """Build once with the snapshot, including jobs beyond the first 50 displayed cards."""

    def __init__(self, boards, aliases):
        self.base = seo._public_base_url()
        self.names = {}
        self.boards = {}
        self.ids = {}
        self.exact = defaultdict(list)
        self.fuzzy = defaultdict(_TitleGroup)
        for row in boards:
            slug = row["slug"]
            if not slug:
                continue
            if row["ats_slug"]:
                self.boards[row["ats_type"], row["ats_slug"].lower()] = slug
            for name in (row["name"], slug):
                self._alias(name, slug)
        for name, slug in aliases.items():
            self._alias(name, slug)

    def _alias(self, name, slug):
        key = norm_company(name)
        if key and self.names.setdefault(key, slug) != slug:
            self.names[key] = None  # Never guess between two employers.

    def add(self, card: JobCard, row, slug: str, board: str):
        job_id = row["external_job_id"]
        if card.ats_type in checker._APIS:
            try:
                _, board, job_id = checker._identifier(card.ats_type, board or "", job_id)
            except ValueError:
                job_id = ""
                try:
                    parsed_ats, parsed_slug, parsed_id = checker.parse_job_url(card.url, greenhouse_links={})
                except ValueError:
                    pass
                else:
                    if (parsed_ats, parsed_slug.lower()) == (card.ats_type, (board or "").lower()):
                        job_id = parsed_id
        else:
            job_id = ""
        job = IndexedJob(card, slug, board, job_id, row["first_published_at"], row["updated_at"], row["repost_count"])
        if job_id:
            self.ids[card.ats_type, board.lower(), job_id] = job
        exact = norm_title_exact(card.title)
        if exact:
            self.exact[slug, exact].append(job)
            if len(self.exact[slug, exact]) == 1:
                tokens = tokenize(norm_title_fuzzy(card.title))
                if tokens:
                    self.fuzzy[slug, len(tokens)].add(tokens, job)

    def match_item(self, item: LookupItem, snap: SeoSnapshot) -> dict:
        parsed = None
        if item.url:
            try:
                parsed = checker.parse_job_url(item.url, greenhouse_links=snap.greenhouse_links)
            except ValueError:
                pass  # An unrecognized link can still have matching public card text.
        job = target = None
        confidence, method = "none", "unmatched"
        if parsed:
            ats, board, job_id = parsed
            slug = self.boards.get((ats, board.lower()))
            job = self.ids.get((ats, board.lower(), job_id))
            if job:
                confidence, method = "exact", "ats_url"
            else:
                target = dict(ats=ats, slug=board, job_id=job_id)
        else:
            slug = self.names.get(norm_company(item.company or ""))
            if slug and item.title:
                matches = self.exact.get((slug, norm_title_exact(item.title)))
                if matches:
                    job = matches[0]
                    if len(matches) > 1 and item.location:
                        loc = tokenize(norm_title_exact(item.location))
                        job = max(matches, key=lambda j: len(loc & tokenize(norm_title_exact(j.card.location))))
                    confidence, method = "high", "company_title_exact"
                else:
                    tokens = tokenize(norm_title_fuzzy(item.title))
                    best = 0.0
                    for size in range((3 * len(tokens) + 3) // 4, 4 * len(tokens) // 3 + 1):
                        group = self.fuzzy.get((slug, size))
                        if not group:
                            continue
                        score, match = group.best(tokens, size)
                        if score > best:
                            best, job = score, match
                            confidence, method = "medium", "company_title_fuzzy"
                            if score == 1:
                                break
        company = _company(snap, slug)
        if company and not job:
            confidence, method = "company_only", "company_alias"
            if company["check_status"] in ("link_only", "skipped"):
                target = None
        return dict(
            client_id=item.client_id,
            match_confidence=confidence,
            match_method=method,
            needs_live_check=bool(target),
            ats_target=target,
            job=job.wire(self.base) if job else None,
            company_index=company,
        )


def _company(snap: SeoSnapshot, slug: str | None):
    c = snap.companies.get(slug) if slug else None
    if not c:
        return None
    return dict(
        name=c.name,
        slug=c.slug,
        ats=c.ats_type,
        health_grade=None if c.grade_limit else c.health_grade,
        grade_limit=c.grade_limit,
        check_status=c.check_status,
        total_open=c.total_open,
        fresh_pct=c.fresh_pct,
        stale_over45_pct=c.stale_over45_pct,
        median_days_open=c.median_days_open,
        truncated=c.truncated,
        profile_url=f"{snap.ext_index.base}/companies/{c.slug}",
    )


class SlidingWindowLimiter:
    """Isolate public extension traffic from account and admin rate limits."""

    def __init__(self, max_keys: int = 10_000):
        self._events: OrderedDict[tuple[str, str], deque[float]] = OrderedDict()
        self._lock = threading.Lock()
        self.max_keys = max_keys

    def check(self, bucket: str, ip: str, limit: int) -> None:
        key = (bucket, ip)
        with self._lock:
            now = time.monotonic()
            cutoff = now - 60
            # Keys are ordered by their last admitted request, so expired keys form a prefix.
            while self._events:
                oldest = next(iter(self._events.values()))
                if oldest and oldest[-1] > cutoff:
                    break
                self._events.popitem(last=False)
            if key not in self._events and len(self._events) >= self.max_keys:
                self._events.popitem(last=False)
            events = self._events.setdefault(key, deque())
            while events and events[0] <= cutoff:
                events.popleft()
            if len(events) >= limit:
                raise HTTPException(429, "Try again in a minute.", headers={"Retry-After": "60"})
            events.append(now)
            self._events.move_to_end(key)


def _origin(request: Request):
    origins = request.headers.getlist("origin")
    if not origins and request.method == "GET":
        return
    allowed = {o.strip() for o in os.getenv("GHOSTLESS_EXT_ORIGINS", "").split(",") if o.strip()}
    if len(origins) != 1 or not _EXT_ORIGIN_RE.fullmatch(origins[0]) or (allowed and origins[0] not in allowed):
        raise HTTPException(403, "Invalid extension origin.")
    request.state.extension_origin = origins[0]


def response_headers(request: Request, response: Response) -> None:
    response.headers.add_vary_header("Origin")
    if origin := getattr(request.state, "extension_origin", None):
        response.headers.update(
            {
                "Access-Control-Allow-Origin": origin,
                "Access-Control-Allow-Credentials": "false",
                "Access-Control-Allow-Methods": "GET, POST, OPTIONS",
                "Access-Control-Allow-Headers": "Content-Type, X-Ghostless-Ext-Version, If-None-Match",
            }
        )
    if response.status_code not in (200, 304):
        response.headers["Cache-Control"] = "no-store"


def _snapshot() -> SeoSnapshot:
    snap = seo.get_seo_snapshot()
    if os.getenv("JOBOS_LIVE_INDEX") != "1" or not snap or not snap.total_jobs:
        raise HTTPException(503, "Public index unavailable.", headers={"Retry-After": "60"})
    return snap


@router.options("/lookup")
@router.options("/check/{ats}/{slug}/{job_id}")
async def preflight(request: Request):
    _origin(request)
    return Response(status_code=204)


@router.post("/lookup")
async def lookup(request: Request):
    _origin(request)
    request.app.state.ext_limiter.check("lookup", client_ip(request), BATCH_RATE_LIMIT_PER_MIN)
    body = bytearray()
    async for chunk in request.stream():
        if len(body) + len(chunk) > MAX_EXT_BODY_BYTES:
            raise HTTPException(413, "Batch exceeds 16 KiB.")
        body.extend(chunk)
    try:
        batch = BatchLookupRequest.model_validate_json(body)
    except ValidationError as exc:
        raise HTTPException(422, "Invalid extension lookup batch.") from exc
    snap = _snapshot()
    results = [snap.ext_index.match_item(item, snap) for item in batch.items]
    if not analytics.is_bot(request):
        analytics.buffer.record("extension_lookup", "jobs")
    return JSONResponse(
        dict(
            schema_version=SCHEMA_VERSION,
            index_generated_at=snap.generated_at,
            disclaimer=seo.DISCLAIMER,
            results=results,
        ),
        headers={"Cache-Control": "private, no-store"},
    )


@router.get("/check/{ats}/{slug}/{job_id}")
def check(request: Request, ats: str, slug: str, job_id: str):
    _origin(request)
    request.app.state.ext_limiter.check("check", client_ip(request), LIVE_CHECK_RATE_LIMIT_PER_MIN)
    try:
        ats, slug, job_id = checker._identifier(ats, slug, job_id)
    except ValueError as exc:
        raise HTTPException(404, "Unsupported listing.") from exc
    snap = _snapshot()
    index = snap.ext_index
    job = index.ids.get((ats, slug.lower(), job_id))
    if job:
        wire = job.wire(index.base)
    else:
        verdict = checker.lookup(ats, slug, job_id, request)
        pub, updated = parse_iso_datetime(verdict.published), parse_iso_datetime(verdict.updated)
        gap = max(0, (updated - pub).days) if updated and pub else 0
        wire = _job(
            index.base,
            ats,
            slug,
            job_id,
            verdict.company,
            verdict.title,
            verdict.published,
            verdict.updated,
            verdict.days_open,
            verdict.tier,
            gap,
            0,
        )
    if not analytics.is_bot(request):
        analytics.buffer.record("extension_lookup", "check_url")
    response = JSONResponse(
        dict(
            schema_version=SCHEMA_VERSION,
            disclaimer=seo.DISCLAIMER,
            job=wire,
            company_index=_company(snap, index.boards.get((ats, slug.lower()))),
        )
    )
    if "cookie" in request.headers or "authorization" in request.headers:
        response.headers["Cache-Control"] = "private, no-store"
        return response
    response = seo._cached(request, response)
    response.headers["Cache-Control"] = CHECK_CACHE
    return response
