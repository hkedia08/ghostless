"""Deterministic Career Scout rules shared by the API, RSS digest and MCP tools.

These mirror the browser rules in ``jobos/ui/index.html`` (``rankScout``, ``workModeEvidence``,
``validatePlan``, ``extractSkills``). They match literal listing text only. Nothing here infers
work modes, eligibility or qualifications, and nothing stores user criteria.
"""

from __future__ import annotations

import json
import re
import sqlite3
import unicodedata
from datetime import UTC, datetime
from functools import lru_cache
from importlib.resources import files
from typing import Any

from .db import visible_jobs_sql
from .ghost_xray import _safe_http_url

SNAPSHOT_LIMIT = 1000
PLAN_FIELDS = ("required", "preferred", "excluded")
FIELD_LABELS = {"title": "Title", "company_name": "Company", "location": "Location", "department": "Department"}
FRESHNESS_OPTIONS = ("no_ghost", "fresh_72h", "active", "all")

SNAPSHOT_COLUMNS = """
    j.job_hash, j.company_name, j.tier, j.ats_type, j.title, j.location, j.region, j.url,
    j.posted_at, j.first_published_at, j.updated_at, j.first_seen_at, j.last_seen_at,
    j.fit_score, j.fit_label, j.apply_lane, j.status, j.is_new_this_run,
    j.age_days, j.days_open, j.date_known, j.repost_count, j.freshness_tier, j.ghost_reason,
    j.age_floor_since <> '' AS age_clamped,
    j.work_mode, j.fit_reasons, j.salary_text, j.department, j.description_snippet,
    j.reappearance_count, j.lineage_repost_count, j.lineage_first_seen_at, j.updated_at_changes,
    j.reappearance_count + j.lineage_repost_count AS relisted_count,
    CASE WHEN j.external_job_id<>'' AND j.is_synthetic=0
         AND julianday(COALESCE(j.lineage_first_seen_at,j.first_seen_at)) <= julianday('now')
         THEN CAST(julianday('now')-julianday(COALESCE(j.lineage_first_seen_at,j.first_seen_at)) AS INTEGER)
    END AS observed_days,
    (SELECT median_time_to_close_days FROM company_history_cache WHERE company_slug=c.slug) AS company_median_close_days,
    c.domain, c.comp_band, c.conns, c.recs, c.tracker_status,
    c.health_ok AS source_health_ok, c.last_checked_at AS source_last_checked_at,
    c.truncated AS source_truncated, c.fail_streak AS source_fail_streak, c.check_status AS source_check_status
"""

_TIMESTAMP = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-](?:[01]\d|2[0-3]):[0-5]\d)")
_WORK_MODES = re.compile(r"^(remote|hybrid|onsite|work from home|wfh)$")
_MODE_REGIONS = {
    "us", "usa", "united states", "india", "uk", "canada", "europe", "emea", "apac",
    "latam", "americas", "global", "worldwide", "anywhere",
}
_MODE_SPLIT = re.compile(r"[,/|;()\[\]·]|\s[-–—:]\s")


def parse_timestamp(value: Any, ceiling: datetime) -> datetime | None:
    """Accept only complete ISO-8601 timestamps with an explicit zone that are not in the future."""
    if not isinstance(value, str) or not _TIMESTAMP.fullmatch(value):
        return None
    try:
        timestamp = datetime.fromisoformat(value)
    except ValueError:
        return None
    return timestamp if timestamp <= ceiling else None


def source_verified(job: dict[str, Any], ceiling: datetime) -> bool:
    """A listing counts only if its source check passed and it was seen no later than that valid check."""
    checked = parse_timestamp(job.get("source_last_checked_at"), ceiling)
    seen = parse_timestamp(job.get("last_seen_at"), ceiling)
    return (job.get("source_health_ok") == 1 and not job.get("source_truncated") and not job.get("source_fail_streak")
            and job.get("source_check_status") in (None, "", "complete") and bool(checked and seen and seen <= checked))


# Characters XML 1.0 forbids, plus lone surrogates that cannot be encoded.
_XML_ILLEGAL = re.compile("[\x00-\x08\x0b\x0c\x0e-\x1f\ud800-\udfff\ufffe\uffff]")


def xml_text(value: Any) -> str:
    """Drop characters XML 1.0 cannot represent so listing text always serializes well-formed."""
    return _XML_ILLEGAL.sub("", "" if value is None else str(value))


def read_snapshot(conn: sqlite3.Connection, *, full: bool = False) -> dict[str, Any]:
    """Read the full index for account checks; cap browser and RSS snapshots."""
    scope = f"FROM jobs j JOIN companies c ON c.name = j.company_name WHERE {visible_jobs_sql('j')} AND j.status = ?"
    with conn:
        # Pin the count, rows and source health to the same WAL read snapshot.
        conn.execute("BEGIN")
        total = conn.execute(f"SELECT COUNT(*) {scope}", ["NEW"]).fetchone()[0]
        observed_at = datetime.now(UTC)
        rows = conn.execute(
            f"SELECT {SNAPSHOT_COLUMNS} {scope} ORDER BY j.first_seen_at DESC, j.job_hash ASC LIMIT ?",
            ["NEW", -1 if full else SNAPSHOT_LIMIT],
        ).fetchall()
    items = []
    for row in rows:
        item = dict(row)
        item["url"] = _safe_http_url(xml_text(item["url"]))
        first_seen = parse_timestamp(item["first_seen_at"], observed_at)
        item["scout_source_verified"] = bool(item["url"]) and source_verified(item, observed_at)
        item["scout_first_seen_at"] = first_seen.isoformat() if first_seen else None
        item["work_mode"] = None  # The legacy scanner value is inferred, not employer evidence.
        items.append(item)
    return {"observed_at": observed_at.isoformat(), "total": total, "items": items}


def terms(value: Any, *, max_chars: int = 160) -> list[str]:
    """Split comma-separated phrases (or a list of phrases) like the browser ``scoutTerms``."""
    if value is None:
        return []
    if isinstance(value, (list, tuple)):
        if not all(isinstance(v, str) for v in value):
            raise ValueError("Phrases must be text")
        value = ", ".join(value)
    if not isinstance(value, str):
        raise ValueError("Phrases must be text")
    if len(value) > max_chars:
        raise ValueError(f"Each phrase list is limited to {max_chars} characters")
    if _XML_ILLEGAL.search(value):
        raise ValueError("Phrases cannot contain control characters")
    result = sorted({t.strip() for t in value.lower().split(",") if t.strip()})
    # The compact form is what RSS links carry, so it must fit the same limit (lowercasing can lengthen text).
    if len(",".join(result)) > max_chars:
        raise ValueError(f"Each phrase list is limited to {max_chars} characters")
    return result


def _is_word(ch: str) -> bool:
    return ch.isalnum() or ch == "_"


def phrase_grounded(goal: str, phrase: str) -> bool:
    """True when ``phrase`` occurs in ``goal`` as whole tokens, so ``go`` is not found inside ``Django``.

    Edges that are letters or digits need a non-word neighbour; a trailing word edge also may not be
    followed by ``+`` or ``#`` (``c`` is not ``C++``). Punctuated terms such as ``.NET`` or ``C#`` still work.
    """
    text, needle = goal.lower(), phrase.lower()
    if not needle:
        return False
    start = text.find(needle)
    while start != -1:
        end = start + len(needle)
        before_ok = not _is_word(needle[0]) or start == 0 or not _is_word(text[start - 1])
        after_ok = not _is_word(needle[-1]) or end == len(text) or not (_is_word(text[end]) or text[end] in "+#")
        if before_ok and after_ok:
            return True
        start = text.find(needle, start + 1)
    return False


def criteria(required: Any, preferred: Any = None, excluded: Any = None) -> tuple[list[str], list[str], list[str]]:
    must = terms(required)
    if not must:
        raise ValueError("At least one required phrase is needed")
    want = [t for t in terms(preferred) if t not in must]
    avoid = terms(excluded)
    if any(t in must or t in want for t in avoid):
        raise ValueError("Excluded phrases conflict with required or preferred phrases")
    return must, want, avoid


def _normalize_mode(text: str) -> str:
    return re.sub(r"\bon[ -]?site\b", "onsite", text.lower())


def work_mode_evidence(text: str | None, term: str) -> str:
    """Return ``explicit``, ``unclear`` or ``absent`` for a standalone work-mode term in a label."""
    value = _normalize_mode(text or "")
    mode = re.escape(term)
    if not re.search(rf"(?<![^\W_]){mode}(?![^\W_])", value):
        return "absent"
    for part in _MODE_SPLIT.split(value):
        segment = " ".join(part.split())
        if segment == term:
            return "explicit"
        region = re.match(rf"^{mode}[ -]+(.+)$", segment) or re.match(rf"^(.+?)[ -]+{mode}$", segment)
        if region and region.group(1) in _MODE_REGIONS:
            return "explicit"
        if " " not in segment:
            pieces = [p.strip() for p in segment.split("-")]
            if any(i > 0 and p == term and pieces[i - 1] not in ("non", "not", "no") for i, p in enumerate(pieces)):
                return "explicit"
    return "unclear"


def _match_job(job: dict[str, Any], required: list[str], preferred: list[str], excluded: list[str]):
    unclear: list[tuple[str, str]] = []

    def evidence(term: str) -> str | None:
        mode = _normalize_mode(term)
        for key, label in FIELD_LABELS.items():
            text = job.get(key) or ""
            if not _WORK_MODES.match(mode):
                if term in text.lower():
                    return f"{label}: {text}"
                continue
            if key not in ("location", "title"):
                continue
            result = work_mode_evidence(text, mode)
            if result == "unclear":
                unclear.append((term, f"{label}: {text}"))
            elif result == "explicit":
                return f"{label}: {text}"
        return None

    must = [evidence(t) for t in required]
    if not all(must) or any(evidence(t) for t in excluded):
        return None
    hits = [t for t in preferred if evidence(t)]
    sources = list(dict.fromkeys([*must, *(evidence(t) for t in hits)]))
    unclear_terms = {t for t, _ in unclear}
    return {
        "preferred_hits": hits,
        "evidence": sources,
        "excluded_not_found": [t for t in excluded if t not in unclear_terms],
        "unclear_work_mode": list(dict.fromkeys(f"{t} ({where})" for t, where in unclear)),
    }


def freshness_allows(job: dict[str, Any], freshness: str) -> bool:
    tier = job.get("freshness_tier")
    if freshness in ("no_ghost", "hide_ghosts"):
        return tier != "GHOST"
    if freshness in ("fresh_72h", "fresh", "3d"):
        days = job.get("days_open")
        return (tier == "FRESH" and job.get("date_known") == 1 and type(days) is int and 0 <= days <= 3
                and bool(job.get("last_seen_at")) and job["last_seen_at"] == job.get("source_last_checked_at"))
    if freshness == "active":
        return tier in ("FRESH", "ACTIVE")
    if freshness in ("all", ""):
        return True
    raise ValueError(f"freshness must be one of: {', '.join(FRESHNESS_OPTIONS)}")


def match_snapshot(
    snapshot: dict[str, Any], required: list[str], preferred: list[str], excluded: list[str], freshness: str = "all",
) -> dict[str, Any]:
    """Rank verified listings: all required, no excluded, more preferred hits first, then index order."""
    items = snapshot["items"]
    verified = [j for j in items if j["scout_source_verified"]]
    matches = []
    for job in verified:
        if not freshness_allows(job, freshness):
            continue
        result = _match_job(job, required, preferred, excluded)
        if result:
            matches.append({"job": job, **result})
    matches.sort(key=lambda m: -len(m["preferred_hits"]))  # Stable: ties keep index order.
    return {
        "observed_at": snapshot["observed_at"],
        "total_indexed": snapshot["total"],
        "reviewed": len(items),
        "excluded_unverified_sources": len(items) - len(verified),
        "matches": matches,
    }


def validate_plan(text: str, goal: str) -> dict[str, list[str]]:
    """Accept only a strict JSON plan whose phrases are copied from the goal (``validatePlan`` in the UI)."""
    plan = json.loads(text)
    if not isinstance(plan, dict) or set(plan) != set(PLAN_FIELDS):
        raise ValueError("Plan must contain exactly required, preferred and excluded")
    seen: set[str] = set()
    for key in PLAN_FIELDS:
        phrases = plan[key]
        if not isinstance(phrases, list) or len(phrases) > 6 or (key == "required" and not phrases):
            raise ValueError("Invalid phrase list")
        for phrase in phrases:
            if (
                not isinstance(phrase, str) or not phrase.strip() or phrase != phrase.strip() or len(phrase) > 48
                or any(ch in ",<>" or unicodedata.category(ch).startswith("C") for ch in phrase)
                or not any(ch.isalnum() for ch in phrase)
                or not phrase_grounded(goal, phrase) or phrase.lower() in seen
            ):
                raise ValueError("Phrase is not grounded in the goal")
            seen.add(phrase.lower())
        if len(", ".join(phrases)) > 160:
            raise ValueError("Phrase list is too long")
    return {key: list(plan[key]) for key in PLAN_FIELDS}


@lru_cache(maxsize=1)
def skill_rules() -> dict:
    return json.loads(files("jobos").joinpath("skill_lexicon.json").read_text(encoding="utf-8"))


def mentioned_skills(text: str) -> list[str]:
    rules = skill_rules()
    words, aliases = rules["skills"], rules["aliases"]
    low = f" {text.lower()} "
    found = {
        aliases.get(skill, skill)
        for skill in words
        if re.search(rf"(^|[^a-z0-9+#.]){re.escape(skill)}($|[^a-z0-9+#])", low)
    }
    return sorted(found)


def literal_skill_check(fields: list[str], user_skills: Any) -> dict[str, list[str]]:
    skills = terms(user_skills, max_chars=400)
    if len(skills) > 30:
        raise ValueError("Provide at most 30 skills")
    found, absent = [], []
    for skill in skills:
        pattern = re.compile(rf"(?<![^\W_])(?<![+#.]){re.escape(skill)}(?![^\W_])(?![+#])", re.I)
        (found if any(pattern.search(text) for text in fields) else absent).append(skill)
    return {"mentioned_literally": found, "not_evidenced": absent}


def referral_template(job: dict[str, Any]) -> str:
    return (
        f"Hi, I’m interested in the {job['title']} role at {job['company_name']}. "
        "Is the position still open, and which skills matter most to the team?\n\n"
        "Would you be willing to share advice on applying or consider a referral?\n"
        f"{job['url']}"
    )
