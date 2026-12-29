"""Ghost X-Ray freshness & repost detection engine plus strict ATS SSRF allowlist."""

from __future__ import annotations

import ipaddress
import re
from datetime import datetime, UTC
from typing import Any
from urllib.parse import urlparse, urlsplit

ALLOWED_ATS_HOSTS: frozenset[str] = frozenset(
    {
        "boards-api.greenhouse.io",
        "api.ashbyhq.com",
        "api.lever.co",
        "api.smartrecruiters.com",
    }
)

GHOST_AGE_THRESHOLD_DAYS = 45
HIDDEN_REPOST_GAP_DAYS = 21
FRESH_THRESHOLD_DAYS = 3
ACTIVE_THRESHOLD_DAYS = 21

_ISO_DATE_RE = re.compile(r"^(\d{4})-(\d{2})-(\d{2})")


def _safe_http_url(value: object) -> str:
    """Reject unsafe employer links before storing or rendering them."""
    if not isinstance(value, str) or not value or re.search(r'[\s\\<>"\x00-\x1f\x7f]', value):
        return ""
    try:
        parsed = urlsplit(value)
        _ = parsed.port
        if parsed.scheme in {"http", "https"} and parsed.hostname and parsed.username is None:
            return value
    except ValueError:
        return ""
    return ""


def validate_ats_url(url: str) -> str:
    """Strictly validate that an outbound ATS feed URL targets an allowlisted official ATS JSON host."""
    cleaned = str(url or "").strip()
    if not cleaned:
        raise ValueError("ATS URL cannot be empty")
    parsed = urlparse(cleaned)
    if parsed.scheme != "https":
        raise ValueError(f"ATS URL must use https:// (got {cleaned!r})")
    if parsed.username or parsed.password:
        raise ValueError("ATS URL must not contain embedded credentials")
    host = (parsed.hostname or "").lower().rstrip(".")
    if not host:
        raise ValueError(f"ATS URL missing host: {cleaned!r}")
    # Reject raw IP literals unconditionally
    try:
        ipaddress.ip_address(host)
        raise ValueError(f"ATS URL refuses IP literal host {host!r}")
    except ValueError as exc:
        if "refuses IP literal" in str(exc):
            raise
    if host not in ALLOWED_ATS_HOSTS:
        if host.endswith(".myworkdayjobs.com"):
            from .workday_cxs import validate_workday_cxs_url
            return validate_workday_cxs_url(url)
        raise ValueError(f"ATS host {host!r} is not in the allowed ATS API allowlist")
    return cleaned


def parse_iso_datetime(value: str | None) -> datetime | None:
    """Parse ISO-8601 date/datetime strings into UTC-aware datetime objects."""
    s = str(value or "").strip()
    if not s:
        return None
    # Try full ISO-8601 first
    try:
        iso = s[:-1] + "+00:00" if s.endswith("Z") else s
        dt = datetime.fromisoformat(iso)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=UTC)
        return dt.astimezone(UTC)
    except ValueError:
        pass
    m = _ISO_DATE_RE.match(s)
    if m:
        try:
            return datetime(int(m.group(1)), int(m.group(2)), int(m.group(3)), tzinfo=UTC)
        except ValueError:
            return None
    return None


def compute_ghost_xray(
    first_published_at: str | None,
    updated_at: str | None,
    first_seen_at: str | None,
    *,
    prev_updated_at: str | None = None,
    prev_repost_count: int = 0,
    age_days_fallback: int | None = None,
    age_clamped: bool = False,
    seen_since: str | None = None,
    seen_until: str | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Compute Ghost X-Ray fields: days_open, repost_count, freshness_tier, and ghost_reason.

    ``seen_since`` is the first sighting of this same listing ID. It never supplies a
    publication date, but a relative-only age younger than it is raised to that lower bound,
    measured to ``seen_until`` (the observation reporting the label), defaulting to ``now``.

    Tiers:
    - GHOST: days_open > 45 OR hidden repost (updated_at - first_published_at >= 21d)
    - FRESH: days_open <= 3 AND repost_count == 0, never a lower bound from a first sighting
    - ACTIVE: 4..21d (or <=3d with prior reposts or a first-sighting lower bound)
    - AGING: 22..45d
    """
    ref_now = (now or datetime.now(UTC)).astimezone(UTC)
    pub_dt = parse_iso_datetime(first_published_at)
    upd_dt = parse_iso_datetime(updated_at)
    prev_upd_dt = parse_iso_datetime(prev_updated_at)

    # First observation by our crawler is not evidence of when a role was posted.
    effective_pub_dt = pub_dt or upd_dt
    days_open = max(0, (ref_now - effective_pub_dt).days) if effective_pub_dt else None
    age_clamped = age_clamped and days_open is None and age_days_fallback is not None
    seen_floor = False
    if days_open is None and type(age_days_fallback) is int and age_days_fallback >= 0:
        days_open = age_days_fallback
        if age_clamped and (anchor := parse_iso_datetime(first_seen_at)):
            days_open += max(0, (ref_now - anchor).days)
        # The same ID already existed at its first sighting, so a younger relative label cannot be its age.
        until = min(parse_iso_datetime(seen_until) or ref_now, ref_now)
        if (seen := parse_iso_datetime(seen_since)) and (until - seen).days > days_open:
            days_open, seen_floor = (until - seen).days, True

    repost_count = max(0, int(prev_repost_count or 0))
    # Detect updated_at jumping forward on an existing job whose first_published_at remains older
    if prev_upd_dt is not None and upd_dt is not None and upd_dt > prev_upd_dt:
        if pub_dt is not None and (upd_dt - pub_dt).days >= 7:
            repost_count += 1
        elif (upd_dt - prev_upd_dt).days >= 7:
            repost_count += 1

    repost_gap_days = 0
    if pub_dt is not None and upd_dt is not None and upd_dt > pub_dt:
        repost_gap_days = (upd_dt - pub_dt).days

    is_hidden_repost = repost_gap_days >= HIDDEN_REPOST_GAP_DAYS

    reasons: list[str] = []
    if seen_floor:
        reasons.append(f"At least {days_open}d (first seen {days_open}d ago; relative label {age_days_fallback}{'+' if age_clamped else ''}d)")
    elif age_clamped and days_open is not None:
        reasons.append(f"At least {days_open}d (Workday lower bound)")
    elif days_open is not None and days_open > GHOST_AGE_THRESHOLD_DAYS:
        reasons.append(f"Open {days_open}d (>{GHOST_AGE_THRESHOLD_DAYS}d)")
    if is_hidden_repost:
        reasons.append(f"Updated +{repost_gap_days}d after publish")
    if repost_count > 0:
        reasons.append(f"{repost_count} update signal(s)")

    if days_open is None:
        tier = "UNKNOWN"
    elif days_open > GHOST_AGE_THRESHOLD_DAYS or is_hidden_repost:
        tier = "GHOST"
    elif days_open <= FRESH_THRESHOLD_DAYS and repost_count == 0 and not seen_floor:
        tier = "FRESH"
    elif days_open <= ACTIVE_THRESHOLD_DAYS:
        tier = "ACTIVE"
    else:
        tier = "AGING"
        if not reasons:
            reasons.append(f"Open {days_open}d")

    norm_pub = pub_dt.strftime("%Y-%m-%dT%H:%M:%SZ") if pub_dt else (str(first_published_at or "").strip())
    norm_upd = upd_dt.strftime("%Y-%m-%dT%H:%M:%SZ") if upd_dt else (str(updated_at or "").strip())

    return {
        "first_published_at": norm_pub,
        "updated_at": norm_upd,
        "days_open": days_open,
        "date_known": int(days_open is not None),
        "age_clamped": age_clamped or seen_floor,
        "seen_floor": seen_floor,
        "repost_count": repost_count,
        "freshness_tier": tier,
        "ghost_reason": " · ".join(reasons),
        "is_hidden_repost": is_hidden_repost,
        "repost_gap_days": repost_gap_days,
    }


def compute_company_grade(fresh_pct: float, ghost_pct: float, median_days: float | None) -> str:
    """Grade listing timestamps only, not the employer's hiring practices."""
    if median_days is None:
        return "N/A"
    score = 90 - 0.7 * ghost_pct + 0.9 * min(fresh_pct, 30) - 0.35 * max(0, median_days - 14)
    if score >= 92 and ghost_pct <= 5:
        return "A+"
    if score >= 82 and ghost_pct <= 15:
        return "A"
    if score >= 68:
        return "B"
    if score >= 52:
        return "C"
    if score >= 35:
        return "D"
    return "F"
