"""Ghost X-Ray freshness & repost detection engine plus strict ATS SSRF allowlist."""

from __future__ import annotations

import ipaddress
import re
from datetime import datetime, UTC
from typing import Any
from urllib.parse import urlparse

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
    now: datetime | None = None,
) -> dict[str, Any]:
    """Compute Ghost X-Ray fields: days_open, repost_count, freshness_tier, and ghost_reason.

    Tiers:
    - GHOST: days_open > 45 OR hidden repost (updated_at - first_published_at >= 21d)
    - FRESH: days_open <= 3 AND repost_count == 0
    - ACTIVE: 4..21d (or <=3d with prior reposts)
    - AGING: 22..45d
    """
    ref_now = (now or datetime.now(UTC)).astimezone(UTC)
    pub_dt = parse_iso_datetime(first_published_at)
    upd_dt = parse_iso_datetime(updated_at)
    seen_dt = parse_iso_datetime(first_seen_at)
    prev_upd_dt = parse_iso_datetime(prev_updated_at)

    # Effective original publish timestamp
    effective_pub_dt = pub_dt or upd_dt or seen_dt
    if effective_pub_dt is not None:
        days_open = max(0, (ref_now - effective_pub_dt).days)
    elif age_days_fallback is not None and 0 <= age_days_fallback < 900:
        days_open = int(age_days_fallback)
    else:
        days_open = 0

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
    if days_open > GHOST_AGE_THRESHOLD_DAYS:
        reasons.append(f"Open {days_open}d (>{GHOST_AGE_THRESHOLD_DAYS}d)")
    if is_hidden_repost:
        reasons.append(f"Hidden repost (refreshed +{repost_gap_days}d after first published)")
    if repost_count > 0:
        reasons.append(f"Reposted {repost_count}x")

    if days_open > GHOST_AGE_THRESHOLD_DAYS or is_hidden_repost:
        tier = "GHOST"
    elif days_open <= FRESH_THRESHOLD_DAYS and repost_count == 0:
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
        "repost_count": repost_count,
        "freshness_tier": tier,
        "ghost_reason": " · ".join(reasons),
        "is_hidden_repost": is_hidden_repost,
        "repost_gap_days": repost_gap_days,
    }


def compute_company_grade(fresh_pct: float, ghost_pct: float, median_days: float) -> str:
    """Assign an intuitive A+..F hiring hygiene grade for the Ghost Index leaderboard."""
    score = 100.0 - (ghost_pct * 1.15) + (fresh_pct * 0.25) - max(0.0, median_days - 14.0) * 0.6
    if score >= 92 and ghost_pct <= 5:
        return "A+"
    if score >= 82 and ghost_pct <= 15:
        return "A"
    if score >= 68 and ghost_pct <= 28:
        return "B"
    if score >= 52 and ghost_pct <= 45:
        return "C"
    if score >= 35:
        return "D"
    return "F"
