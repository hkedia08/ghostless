import asyncio
import hashlib
import html
import json
import logging
import math
import re
import time
import xml.etree.ElementTree as ET
from collections.abc import Awaitable, Callable, Mapping
from datetime import datetime, UTC
from typing import Any
from urllib.parse import parse_qs, urlsplit
import httpx
from .bootstrap import career_host, pinned_request
from .crawl import CrawlPolicy, EmptySample
from .db import get_conn, utc_now
from .ghost_xray import _safe_http_url, compute_ghost_xray
from .scout_ai import PlannerError
from . import workday_cxs

logger = logging.getLogger(__name__)

# Deterministic SDE-2 / Senior SWE Backend / Distributed Systems / AI Infra filters
EXCLUDE_TITLE_RE = re.compile(
    r"\b(intern|internship|co-op|student|new grad|graduate|university|campus|apprentice|"
    r"director|vp|vice president|head of|chief|cxo|evp|svp|fellow|distinguished|"
    r"manager|em\b|engineering manager|product manager|program manager|project manager|scrum|"
    r"sales|account executive|marketing|recruiter|talent|hr\b|human resources|finance|legal|counsel|"
    r"customer support|customer success|solutions architect|solutions engineer|pre-sales|presales|"
    r"designer|ux\b|ui/ux|graphic|content|copywriter|analyst\b|business analyst|"
    r"qa\b|quality assurance|test engineer|sdet|manual test|support engineer|"
    r"it systems|helpdesk|help desk|desktop support|salesforce admin|workday admin|\berp\b|sap consultant|network admin|database administrator|\bdba\b|"
    r"android|ios\b|mobile engineer|flutter|react native|frontend|front-end|front end|"
    r"principal|staff\b|lead\b|architect\b|l6\b|l7\b|ic5|ic6|10\+ years)\b",
    re.I,
)

INCLUDE_TITLE_RE = re.compile(
    r"\b(software engineer|software developer|sde|swe|backend|back-end|back end|"
    r"distributed systems|systems engineer|infrastructure|platform engineer|cloud engineer|"
    r"ai engineer|ml engineer|machine learning|llm|agent|inference|full[\s-]?stack|"
    r"member of technical staff|mts\b|site reliability|sre\b|data engineer|data platform|"
    r"golang|java|c\+\+|python|rust|kubernetes|devops|runtime|storage|database|compiler)\b",
    re.I,
)

STRONG_SKILL_RE = re.compile(
    r"\b(backend|back-end|distributed|infrastructure|infra|platform|cloud|systems|storage|"
    r"database|ai\b|llm|agent|inference|ml\b|kubernetes|k8s|kafka|golang|go\b|c\+\+|rust|"
    r"sde[\s-]?2|sde[\s-]?ii|software engineer ii|swe[\s-]?ii|senior software|member of technical staff|mts\b|founding)\b",
    re.I,
)

INDIA_LOC_RE = re.compile(
    r"\b(india|bengaluru|bangalore|hyderabad|pune|gurugram|gurgaon|noida|mumbai|chennai|delhi|kolkata|ahmedabad|karnataka|telangana|maharashtra)\b"
    r"|^\s*(?-i:IN)\s*$",
    re.I,
)

_NOT_STUDENT = (r"^(?!.*\b(?:intern(?:ship)?[- ]program(?:me)?s?\s+"
                r"(?:manager|coordinator|lead|specialist|director|partner|admin\w*)|"
                r"(?:university|campus|early careers?)\s+(?:recruit\w*|talent|program manager))\b).*")
INTERN_TITLE_RE = re.compile(_NOT_STUDENT + r"\bintern(ship|s)?\b", re.I)
STUDENT_ROLE = re.compile(_NOT_STUDENT + r"\b(intern(?:ship|s)?|co-op|new[ -]grad|university[ -]grad|campus)\b", re.I)
SOFTWARE_ROLE = re.compile(
    r"\b(software|swe|sde|computer science|cs|developer|programmer|ai|ml|machine learning|llm|data|"
    r"platform|infra(?:structure)?|cloud|back[ -]?end|front[ -]?end|full[ -]?stack|distributed systems|security|"
    r"devops|sre|database|cybersecurity|site reliability|android|ios)\b", re.I,
)
_NON_TECH = re.compile(
    r"\b(hr|human resources|talent acquisition|recruit\w*|social media|sales|sdr|account executive|"
    r"marketing|manufacturing|mechanical|electrical|industrial|heat pump|e-?bike|civil|finance|payroll)\b", re.I,
)
_SOFTWARE_TITLE = re.compile(
    r"\b(?:swe|sde|(?:software|(?:back|front)[ -]?(?:end|stack)|full[ -]?stack)[ -]+(?:engineer(?:ing)?|developer)"
    r"|(?:ml|ai|data)[ -]+engineer(?:ing)?)\b", re.I,
)
_TECH_STUDENT = re.compile(
    r"\b(engineer(?:ing)?|systems?|security|cybersecurity|technical|product|design(?:er)?|ux|ui|"
    r"embedded[ -]+intern(?:ship|s)?|intern(?:ship|s)?\s*[-–—:]\s*dram\s+pe|"
    r"quant(?:itative)?|analytics|devops|research|it|qa|hardware|robotics|firmware|fullstack|programming)\b", re.I,
)


def is_tech_student(title: str) -> bool:
    return bool(STUDENT_ROLE.search(title) and tech_priority(title))


def tech_priority(title: str) -> int:
    title = title or ""
    if _NON_TECH.search(title):
        # Business team names can qualify an explicit engineering title, not just a keyword.
        return 2 if _SOFTWARE_TITLE.search(title) else 0
    return 2 if SOFTWARE_ROLE.search(title) else int(bool(_TECH_STUDENT.search(title)))


_ALIASES = {
    "bangalore": r"bangalore|bengaluru",
    "gurgaon": r"gurgaon|gurugram",
    "swe": r"swe|software[ -]engineer(?:ing|s)?",
    "ml": r"ml|machine[ -]learning",
    "sre": r"sre|site[ -]reliability",
    "go": r"go|golang",
    "java": r"java",
}
_ALIAS_PATTERNS = {key: re.compile(rf"\b(?:{pattern})\b", re.I) for key, pattern in _ALIASES.items()}


def search_terms(query: str) -> list[str]:
    text = " ".join(token.strip(",;:()[]") for token in query.lower().split())
    for key, pattern in _ALIAS_PATTERNS.items():
        text = pattern.sub(key, text)
    return text.split()


def search_match(term: str, title: str, *fields: str) -> bool:
    if term in {"intern", "interns", "internship"}:
        return bool(INTERN_TITLE_RE.search(title or ""))
    alias = _ALIAS_PATTERNS.get(term)
    if alias:
        return any(alias.search(field or "") for field in (title, *fields))
    if term in (title or "").lower():
        return True
    for field in fields:
        if term in (field or "").lower():
            return True
    return False


REMOTE_LOC_RE = re.compile(
    r"\b(remote|anywhere|worldwide|global|distributed|work from home|wfh)\b",
    re.I,
)

GLOBAL_HUB_RE = re.compile(
    r"\b(london|dublin|amsterdam|berlin|munich|zurich|paris|stockholm|singapore|dubai|abu dhabi|toronto|vancouver|tokyo|seoul|sydney)\b",
    re.I,
)

EUROPE_LOC_RE = re.compile(
    r"\b(europe|emea|uk|united kingdom|england|london|dublin|ireland|amsterdam|netherlands|"
    r"berlin|munich|germany|zurich|switzerland|paris|france|stockholm|sweden|madrid|barcelona|spain|"
    r"warsaw|krakow|poland|prague|vienna|lisbon|portugal|helsinki|finland|copenhagen|denmark|oslo|norway|tallinn|estonia|milan|italy)\b",
    re.I,
)

US_ONLY_RE = re.compile(
    r"\b(united states|usa?|u\.s(?:\.a)?|indiana|indianapolis|san francisco|new york|nyc|seattle|austin|boston|"
    r"mountain view|palo alto|menlo park|los angeles|chicago|denver|atlanta|miami|washington|"
    r"california|texas|massachusetts|illinois|colorado|virginia|bay area|silicon valley|sunnyvale|cupertino|redmond|bellevue)\b",
    re.I,
)

PUBLIC_TECH_TITLE_RE = re.compile(
    r"\b(engineer|developer|sde|swe|architect|scientist|researcher|research|ml\b|ai\b|llm|"
    r"infrastructure|infra|platform|devops|sre\b|reliability|security|appsec|infosec|cryptography|"
    r"data|analytics|backend|back-end|frontend|front-end|full[\s-]?stack|fullstack|mobile|ios|android|"
    r"systems|distributed|database|storage|kernel|firmware|embedded|robotics|compiler|quant|"
    r"product manager|product design|designer|ux\b|technical program|engineering (?:manager|intern|internship|co-op)|member of technical staff|mts\b|"
    r"solutions engineer|forward deployed|developer advocate|devrel)\b",
    re.I,
)


def classify_region(location: str) -> str:
    """Classify a raw ATS location string into a clean filter region."""
    loc = str(location or "")
    if INDIA_LOC_RE.search(loc):
        return "India"
    if US_ONLY_RE.search(loc):
        return "US"
    if EUROPE_LOC_RE.search(loc):
        return "Europe"
    if REMOTE_LOC_RE.search(loc):
        return "Remote"
    return "Global"


def score_public_job(
    company: dict,
    title: str,
    location: str,
    ats_type: str,
    *,
    days_open: int | None = None,
    freshness_tier: str = "ACTIVE",
    repost_count: int = 0,
) -> tuple[int, str, str, str, str]:
    """Broad, high-signal scoring for public Live Index mode (includes India, US, Europe, Remote)."""
    if not title or len(title.strip()) < 3:
        return (-1, "", "", "", "")
    if not PUBLIC_TECH_TITLE_RE.search(title) and not STUDENT_ROLE.search(title):
        return (-1, "", "", "", "")

    score = 34
    reasons: list[str] = []
    tier = str(company.get("tier") or "")
    if tier.startswith("Tier 1"):
        score += 22
        reasons.append("Tier 1")
    elif tier.startswith("Tier 2"):
        score += 15
        reasons.append("Tier 2")
    else:
        score += 9
        reasons.append("Curated")

    if STRONG_SKILL_RE.search(title):
        score += 16
        reasons.append("Core Tech")
    elif INCLUDE_TITLE_RE.search(title):
        score += 10
        reasons.append("Engineering")

    region = classify_region(location)
    if region in ("India", "US", "Europe", "Remote"):
        score += 8
        reasons.append(region)

    if freshness_tier == "FRESH":
        score += 18
        reasons.append(f"Fresh {days_open}d")
    elif freshness_tier == "ACTIVE":
        score += 9
        reasons.append(f"Active {days_open}d")
    elif freshness_tier == "AGING":
        score -= 8
        reasons.append(f"Aging {days_open}d")
    elif freshness_tier == "GHOST":
        score -= 28
        reasons.append("Older / flagged")

    if repost_count > 0:
        score -= min(15, repost_count * 6)
        reasons.append(f"Reposted {repost_count}x")

    score = max(0, min(100, score))
    label = "HOT" if score >= 75 else ("GOOD" if score >= 58 else "CHECK")
    lane = "AUTO_FORM" if ats_type in ("greenhouse", "ashby", "lever", "workable") else "PORTAL"
    wmode = detect_work_mode(title, location)
    return (score, label, lane, wmode, " · ".join(reasons))


def rescore_public_job(row: Mapping[str, Any], signal: Mapping[str, Any]) -> dict[str, Any]:
    """Public fit fields for a re-derived date signal, or {} for any other stored score.

    Only a score the public scorer produced from the row's stored signal is replaced,
    so personal or custom scoring is never overwritten.
    """
    def public(src: Mapping[str, Any]) -> tuple:
        return score_public_job({"tier": row.get("tier")}, row.get("title") or "", row.get("location") or "",
                                row.get("ats_type") or "", days_open=src.get("days_open"),
                                freshness_tier=src.get("freshness_tier") or "", repost_count=src.get("repost_count") or 0)

    old = public(row)
    if old[0] < 0 or (old[0], old[1], old[4]) != (row.get("fit_score"), row.get("fit_label"), row.get("fit_reasons")):
        return {}
    score, label, _, _, reasons = public(signal)
    return {"fit_score": score, "fit_label": label, "fit_reasons": reasons} if score >= 0 else {}


def make_job_hash(company: str, title: str, url: str) -> str:
    identity = url.partition("?")[0]
    # Embedded Greenhouse boards can share one path across every requisition.
    if "gh_jid=" in url:
        ids = parse_qs(urlsplit(url).query).get("gh_jid", [])
        if len(ids) == 1 and re.fullmatch(r"[0-9]{1,30}", ids[0]):
            identity += f"?gh_jid={ids[0]}"
    raw = f"{company.lower().strip()}|{title.lower().strip()}|{identity.lower().strip()}"
    return hashlib.sha1(raw.encode("utf-8")).hexdigest()[:16]


def parse_age_days(posted_str: str) -> int | None:
    """Convert ISO dates or Workday relative strings ('Posted Today', 'Posted 3 Days Ago', 'Posted 30+ Days Ago') into integer age_days."""
    s = str(posted_str or "").strip().lower()
    if not s:
        return None
    if "today" in s or "just posted" in s:
        return 0
    if "yesterday" in s:
        return 1
    m = re.search(r"(\d+)\s*\+?\s*day", s)
    if m:
        return int(m.group(1))
    m_iso = re.match(r"^(\d{4})-(\d{2})-(\d{2})", s)
    if m_iso:
        try:
            dt = datetime(int(m_iso.group(1)), int(m_iso.group(2)), int(m_iso.group(3)), tzinfo=UTC)
            delta = (datetime.now(UTC) - dt).days
            return max(0, delta)
        except Exception:
            pass
    return None


def detect_work_mode(title: str, location: str) -> str:
    txt = f"{title} {location}".lower()
    # "Distributed" in a title often describes systems, not the workplace.
    if re.search(r"\b(remote|anywhere|work from home|wfh)\b", txt) or re.search(r"\bdistributed\b", location or "", re.I):
        return "Remote"
    if re.search(r"\bhybrid\b", txt):
        return "Hybrid"
    return "On-site"


def _load_scoring_prefs() -> dict:
    """Load optional role/skill/location preferences from jobos/profile.json."""
    from .db import ROOT_DIR

    p = ROOT_DIR / "jobos" / "profile.json"
    if not p.exists():
        return {}
    try:
        return json.loads(p.read_text(encoding="utf-8")).get("preferences", {}) or {}
    except Exception:
        return {}


def _compile_keywords(words: list[str] | None, fallback: re.Pattern) -> re.Pattern:
    if not words:
        return fallback
    cleaned = [re.escape(str(w).strip()) for w in words if str(w).strip()]
    if not cleaned:
        return fallback
    return re.compile(r"\b(" + "|".join(cleaned) + r")\b", re.I)


def score_job(
    company: dict,
    title: str,
    location: str,
    ats_type: str,
    age_days: int | None = None,
    prefs: dict | None = None,
) -> tuple[int, str, str, str, str]:
    """Returns (fit_score 0-100, fit_label, apply_lane, work_mode, fit_reasons). Returns (-1,...) if filtered out."""
    cfg_prefs = _load_scoring_prefs() if prefs is None else prefs
    exc_re = _compile_keywords(cfg_prefs.get("exclude_keywords"), EXCLUDE_TITLE_RE)
    inc_re = _compile_keywords(cfg_prefs.get("include_keywords"), INCLUDE_TITLE_RE)
    skill_re = _compile_keywords(cfg_prefs.get("strong_skills"), STRONG_SKILL_RE)
    allow_us_only = bool(cfg_prefs.get("allow_us_only", False))

    if not title or exc_re.search(title):
        return (-1, "", "", "", "")
    if not inc_re.search(title):
        return (-1, "", "", "", "")

    loc = str(location or "")
    is_india = bool(INDIA_LOC_RE.search(loc))
    is_remote = bool(REMOTE_LOC_RE.search(loc))
    is_hub = bool(GLOBAL_HUB_RE.search(loc))
    is_us = bool(US_ONLY_RE.search(loc))

    if is_us and not allow_us_only and not (is_india or is_remote or is_hub):
        return (-1, "", "", "", "")

    score = 26
    reasons = []
    tier = company.get("tier", "")
    if tier.startswith("Tier 1"):
        score += 24
        reasons.append("Tier 1")
    elif tier.startswith("Tier 2"):
        score += 17
        reasons.append("Tier 2")
    elif tier.startswith("Tier 3"):
        score += 10
        reasons.append("Tier 3")
    else:
        score += 5
        reasons.append("Startup")

    if skill_re.search(title):
        score += 20
        reasons.append("Core Role Match")

    if is_india:
        score += 14
        reasons.append("India")
    elif is_remote and not is_us:
        score += 13
        reasons.append("Global Remote")
    elif is_hub:
        score += 10
        reasons.append("Global Hub")
    elif is_remote:
        score += 6
        reasons.append("Remote")
    elif is_us and allow_us_only:
        score += 12
        reasons.append("US")

    # HiringCafe / Ghost-Job Freshness Logic
    if age_days is not None and age_days <= 1:
        score += 15
        reasons.append("Fresh ≤24h")
    elif age_days is not None and age_days <= 3:
        score += 12
        reasons.append("Fresh ≤3d")
    elif age_days is not None and age_days <= 7:
        score += 7
        reasons.append("Fresh ≤7d")
    elif age_days is not None and age_days >= 30:
        score -= 22
        reasons.append("Stale 30d+")

    conns = int(company.get("conns") or 0)
    recs = int(company.get("recs") or 0)
    if recs > 0:
        score += 6
        reasons.append(f"{recs} Rec/EM")
    elif conns > 0:
        score += 3
        reasons.append(f"{conns} 1st-Deg")

    score = max(0, min(100, score))
    label = "HOT" if score >= 75 else ("GOOD" if score >= 58 else "CHECK")
    lane = "AUTO_FORM" if ats_type in ("greenhouse", "ashby", "lever", "workable") else "PORTAL"
    wmode = detect_work_mode(title, loc)
    return (score, label, lane, wmode, " · ".join(reasons))


_LOCATION_MODE = re.compile(r"\b(?:remote|hybrid|on[ -]?site)\b", re.I)
_DUPLICATE_MODE = re.compile(r"(\((?:remote|hybrid)\))(?:\s*\1)+", re.I)


def normalize_location(location: str | None, mode: str = "") -> str:
    place = _DUPLICATE_MODE.sub(r"\1", str(location or "").strip())
    if place.lower() == "n/a":
        place = "Unspecified"
    if mode and not _LOCATION_MODE.search(place):
        return f"{place} ({mode})".strip()
    return place


def listing_identity(company: str, title: str, location: str) -> tuple[str, str, str]:
    return tuple(" ".join(value.lower().split()) for value in (company, title, normalize_location(location)))


SMART_PAGE_SIZE = 100
SMART_MAX_PAGES = 10


async def smartrecruiters_window(url: str, cfg: dict, read: Callable[[str], Awaitable[str]]) -> tuple[list, bool]:
    """Page only the configured endpoint. A sample is never evidence that unseen jobs closed."""
    endpoint = httpx.URL(url).copy_set_param("limit", str(SMART_PAGE_SIZE))
    jobs = []
    seen = set()
    total = None
    async with asyncio.timeout(30):
        for page in range(SMART_MAX_PAGES):
            offset = page * SMART_PAGE_SIZE
            payload = json.loads(await read(str(endpoint.copy_set_param("offset", str(offset)))))
            if not isinstance(payload, dict):
                raise ValueError("Invalid SmartRecruiters collection")
            count = payload.get("totalFound")
            if count is not None and (type(count) is not int or count < 0):
                raise ValueError("Invalid SmartRecruiters total")
            if (page and count != total) or payload.get("offset", offset) != offset:
                raise ValueError("SmartRecruiters collection changed during pagination")
            total = count
            batch = parse_jobs_from_response("smartrecruiters", cfg, payload, 200, strict=True)
            if len(batch) > SMART_PAGE_SIZE or (total is not None and offset + len(batch) > total):
                raise ValueError("Inconsistent SmartRecruiters page")
            for job in batch:
                if job["url"] in seen:
                    raise ValueError("Repeated SmartRecruiters listing during pagination")
                seen.add(job["url"])
            jobs.extend(batch)
            if len(jobs) == total:
                return jobs, False
            if total is None or len(batch) < SMART_PAGE_SIZE:
                break
    return jobs, True


SNIPPET_CHARS = 480
EVIDENCE_CHARS = 300
EVIDENCE_ITEM_CHARS = 140
SALARY_LIMIT = 10**15
_PREFERRED_CUE = re.compile(
    r"\b(?:preferred|nice[- ]to[- ]haves?|bonus points?|good[- ]to[- ]have|desirable|is a plus|ideally)\b", re.I
)
_REQUIREMENT_HEAD = re.compile(
    r"\b(?:requirements?|required|qualifications?|must[- ]haves?|minimum|basic|what you(?:'|’)?ll need|"
    r"what we(?:'|’)?re looking for|you (?:have|bring)|about you|who you are)\b",
    re.I,
)
_OTHER_HEAD = re.compile(
    r"\b(?:responsibilit\w*|what you(?:'|’)?ll do|about (?:the|us)|benefits|perks|compensation|the role|"
    r"who we are|why join|our team|the team|you will)\b",
    re.I,
)
_REQUIRED_CUE = re.compile(r"\b(?:required|requires?|must|minimum|at least)\b", re.I)
_YEARS_EXPERIENCE = re.compile(
    r"\b\d{1,2}(?:\s*(?:-|–|to)\s*\d{1,2})?\s*\+?\s*(?:years?|yrs?)\b(?=[^.;]{0,60}\bexperience\b)"
    r"|\bexperience\b[^.;]{0,40}?\b\d{1,2}(?:\s*(?:-|–|to)\s*\d{1,2})?\s*\+?\s*(?:years?|yrs?)\b"
    r"|\b\d{1,2}(?:\s*(?:-|–|to)\s*\d{1,2})?\s*\+?\s*YOE\b",
    re.I,
)
_BULLET = re.compile(r"^(?:[•·▪◦*–—-]|\d{1,2}[.)])\s*")
_TAG = re.compile(r"<[^>]+>")


def _clip(text: str, limit: int) -> str:
    text = re.sub(r"\s+", " ", text).strip()
    if len(text) <= limit:
        return text
    return text[: limit - 1].rsplit(" ", 1)[0].rstrip(" ,;:") + "…"


def _salary_amount(value) -> int | None:
    """Whole positive amount below 16 digits; bools, nonfinite or oversized numbers are unsupported."""
    if type(value) is int:
        return value if 0 < value < SALARY_LIMIT else None
    if type(value) is float and math.isfinite(value) and value.is_integer() and 0 < value < SALARY_LIMIT:
        return int(value)
    return None


def _annual_salary(currency, low, high) -> str:
    """Format one disclosed annual range in major units; anything partial or inconsistent is withheld."""
    code = str(currency or "").strip().upper()
    low, high = _salary_amount(low), _salary_amount(high)
    if not re.fullmatch(r"[A-Z]{3}", code) or low is None or high is None or low > high:
        return ""
    return f"{code} {low} per year" if low == high else f"{code} {low}-{high} per year"


def _ashby_salary(comp) -> str:
    if not isinstance(comp, dict):
        return ""
    salaries, extras = set(), []
    parts = comp.get("summaryComponents")
    for part in parts if isinstance(parts, list) else []:
        if not isinstance(part, dict):
            continue
        kind = str(part.get("compensationType") or "").strip()
        if kind == "Salary":
            annual = str(part.get("interval") or "").strip().upper() == "1 YEAR"
            salaries.add(_annual_salary(part.get("currencyCode"), part.get("minValue"), part.get("maxValue")) if annual else "")
        elif kind.startswith("Equity"):
            extras.append("equity")
        elif kind in ("Bonus", "Commission"):
            extras.append(kind.lower())
    if len(salaries) == 1 and "" not in salaries:
        return " + ".join([salaries.pop(), *dict.fromkeys(extras)])
    return str(comp.get("compensationTierSummary") or "")[:60]


def _lever_salary(salary_range) -> str:
    if not isinstance(salary_range, dict) or str(salary_range.get("interval") or "").strip().lower() != "per-year-salary":
        return ""
    return _annual_salary(salary_range.get("currency"), salary_range.get("min"), salary_range.get("max"))


def _section_label(heading: str) -> str | None:
    if _PREFERRED_CUE.search(heading):
        return "Preferred"
    return "Required" if _REQUIREMENT_HEAD.search(heading) else None


def _lever_list_blocks(lists) -> list[tuple[str | None, str, bool]]:
    blocks = []
    for entry in lists if isinstance(lists, list) else []:
        if not isinstance(entry, dict):
            continue
        items = re.split(r"</li\s*>|<br\s*/?>", str(entry.get("content") or ""), flags=re.I)
        text = "\n".join(html.unescape(_TAG.sub(" ", item)) for item in items)
        blocks.append((_section_label(str(entry.get("text") or "")), text, False))
    return blocks


def _requirement_items(blocks) -> list[tuple[str, str]]:
    """Return disclosed requirement lines, years-of-experience first, with their stated context."""
    years, other = {}, {}
    for section, text, detect_headings in blocks:
        for raw_line in str(text or "").splitlines():
            line = _BULLET.sub("", raw_line.strip()).strip()
            if not line:
                continue
            if (
                detect_headings
                and len(line.split()) <= 8
                and not line.endswith(".")
                and not _YEARS_EXPERIENCE.search(line)
                and (line.endswith(":") or _PREFERRED_CUE.search(line) or _REQUIREMENT_HEAD.search(line) or _OTHER_HEAD.search(line))
            ):
                section = _section_label(line)
                continue
            for sentence in re.split(r"(?<=[.!?])\s+", line):
                sentence = sentence.strip().rstrip(".").strip()
                has_years = bool(_YEARS_EXPERIENCE.search(sentence))
                if len(sentence) < 3 or not (has_years or section):
                    continue
                if _PREFERRED_CUE.search(sentence):
                    label = "Preferred"
                else:
                    label = section or ("Required" if _REQUIRED_CUE.search(sentence) else "Experience")
                item = _clip(sentence, EVIDENCE_ITEM_CHARS)
                (years if has_years else other).setdefault(item.lower(), (label, item))
    return [*years.values(), *other.values()]


def _evidence_snippet(description: str, blocks) -> str:
    """Keep the employer intro, then append disclosed requirements that would otherwise fall past the 480 cap."""
    full = re.sub(r"\s+", " ", str(description or "")).strip()
    kept = full[: SNIPPET_CHARS - EVIDENCE_CHARS - 3].lower()
    groups: dict[str, list[str]] = {}
    used = 0
    for label, item in _requirement_items(blocks):
        if item.rstrip("…").lower() in kept:
            continue
        cost = len(item) + 2 + (0 if label in groups else len(label) + 3)
        if used + cost > EVIDENCE_CHARS:
            continue
        groups.setdefault(label, []).append(item)
        used += cost
    if not groups:
        return full[:SNIPPET_CHARS]
    evidence = _clip(
        " ".join(f"{label}: {'; '.join(groups[label])}." for label in ("Required", "Preferred", "Experience") if label in groups),
        EVIDENCE_CHARS,
    )
    if not full:
        return evidence
    return f"{_clip(full, SNIPPET_CHARS - len(evidence) - 3)} | {evidence}"[:SNIPPET_CHARS]


def parse_jobs_from_response(ats_type: str, cfg: dict, text: str | dict, status_code: int, *, strict: bool = False) -> list[dict]:
    if status_code != 200 or not text:
        if strict:
            raise ValueError("No listing response")
        return []
    jobs = []
    skipped_stubs = 0
    try:
        if ats_type != "google_xml":
            data = text if isinstance(text, dict) else json.loads(text)
        if ats_type == "greenhouse":
            if strict:
                meta = data.get("meta", {})
                if data.get("error") or data.get("errors") or not isinstance(meta, dict):
                    raise ValueError("Invalid Greenhouse collection")
                if "total" in meta and (type(meta["total"]) is not int or meta["total"] != len(data["jobs"])):
                    raise ValueError("Inconsistent Greenhouse total")
            for j in data.get("jobs", []):
                loc = (j.get("location") or {}).get("name", "")
                # Prefer first_published (true original date) over updated_at (repost date) to catch ghost reposts
                first_pub = str(j.get("first_published") or "").strip()
                upd_at = str(j.get("updated_at") or "").strip()
                posted = str(first_pub or upd_at)[:10]
                depts = j.get("departments") or []
                dept = str(depts[0].get("name", "")) if depts and isinstance(depts[0], dict) else ""
                jobs.append(
                    {
                        "title": j.get("title", ""),
                        "location": loc,
                        "url": j.get("absolute_url", ""),
                        "external_job_id": str(j.get("id") or "").strip(),
                        "posted_at": posted,
                        "first_published_at": first_pub,
                        "updated_at": upd_at or first_pub,
                        "salary_text": "",
                        "department": dept,
                        "description_snippet": "",
                    }
                )
        elif ats_type == "ashby":
            for j in data.get("jobs", []):
                loc = j.get("location", "")
                if isinstance(loc, dict):
                    loc = loc.get("name", "")
                if j.get("isRemote"):
                    loc = normalize_location(loc, "Remote")
                comp_summary = _ashby_salary(j.get("compensation"))
                first_pub = str(j.get("publishedAt") or "").strip()
                upd_at = str(j.get("updatedAt") or first_pub).strip()
                dept = str(j.get("department") or j.get("team") or "").strip()
                desc_plain = _evidence_snippet(j.get("descriptionPlain"), [(None, j.get("descriptionPlain"), True)])
                jobs.append(
                    {
                        "title": j.get("title", ""),
                        "location": str(loc),
                        "url": j.get("jobUrl") or j.get("applyUrl") or "",
                        "external_job_id": str(j.get("id") or "").strip().lower(),
                        "posted_at": first_pub[:10],
                        "first_published_at": first_pub,
                        "updated_at": upd_at,
                        "salary_text": comp_summary,
                        "department": dept,
                        "description_snippet": desc_plain,
                    }
                )
        elif ats_type == "lever":
            if isinstance(data, list):
                for j in data:
                    cats = j.get("categories") or {}
                    loc = cats.get("location", "")
                    locations = cats.get("allLocations")
                    if isinstance(locations, list):
                        loc = " / ".join(dict.fromkeys(v for v in [loc, *locations] if isinstance(v, str) and v))
                    if str(j.get("country") or "").upper() == "IN" and not INDIA_LOC_RE.search(loc or ""):
                        loc = f"{loc}, India" if loc else "India"
                    if j.get("workplaceType") == "remote":
                        loc = normalize_location(loc, "Remote")
                    ts = j.get("createdAt")
                    first_pub = (
                        datetime.fromtimestamp(ts / 1000, tz=UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
                        if isinstance(ts, (int, float))
                        else ""
                    )
                    upd_ts = j.get("updatedAt")
                    upd_at = (
                        datetime.fromtimestamp(upd_ts / 1000, tz=UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
                        if isinstance(upd_ts, (int, float))
                        else first_pub
                    )
                    dept = str(cats.get("team") or cats.get("department") or "").strip()
                    desc_plain = _evidence_snippet(
                        j.get("descriptionPlain"),
                        [(None, j.get("descriptionPlain"), True), *_lever_list_blocks(j.get("lists"))],
                    )
                    jobs.append(
                        {
                            "title": j.get("text", ""),
                            "location": loc,
                            "url": j.get("hostedUrl") or j.get("applyUrl") or "",
                            "external_job_id": str(j.get("id") or "").strip().lower(),
                            "posted_at": first_pub[:10],
                            "first_published_at": first_pub,
                            "updated_at": upd_at,
                            "salary_text": _lever_salary(j.get("salaryRange")),
                            "department": dept,
                            "description_snippet": desc_plain,
                        }
                    )
        elif ats_type == "smartrecruiters":
            for j in data.get("content", []):
                loc_d = j.get("location") or {}
                country = loc_d.get("country") or ""
                loc = ", ".join(filter(None, [loc_d.get("city"), "India" if country.lower() == "in" else country]))
                if loc_d.get("remote"):
                    loc = normalize_location(loc, "Remote")
                ref_id = j.get("id", "")
                comp_id = (j.get("company") or {}).get("identifier", cfg.get("slug", ""))
                first_pub = str(j.get("releasedDate") or "").strip()
                upd_at = str(j.get("updatedDate") or first_pub).strip()
                dept = str((j.get("department") or {}).get("label", "")).strip()
                jobs.append(
                    {
                        "title": j.get("name", ""),
                        "location": loc,
                        "url": f"https://jobs.smartrecruiters.com/{comp_id}/{ref_id}" if ref_id else "",
                        "external_job_id": str(ref_id).strip(),
                        "posted_at": first_pub[:10],
                        "first_published_at": first_pub,
                        "updated_at": upd_at,
                        "department": dept,
                        "description_snippet": "",
                    }
                )
        elif ats_type == "workable":
            for j in data.get("results", []):
                loc = j.get("location", {})
                if isinstance(loc, dict):
                    loc = ", ".join(filter(None, [loc.get("city"), loc.get("country")]))
                if j.get("remote"):
                    loc = normalize_location(loc, "Remote")
                sc = j.get("shortcode", "")
                slug = cfg.get("slug", "")
                jobs.append(
                    {
                        "title": j.get("title", ""),
                        "location": str(loc),
                        "url": f"https://apply.workable.com/{slug}/j/{sc}/" if sc else "",
                        "posted_at": str(j.get("published") or "")[:10],
                    }
                )
        elif ats_type == "workday":
            ep = workday_cxs.parse_workday_cxs_url(cfg["url"])
            for j in data.get("jobPostings", []):
                if not str(j.get("title") or "").strip() and not str(j.get("externalPath") or "").strip():
                    skipped_stubs += 1
                    continue
                ext_path = workday_cxs.listing_path(j.get("externalPath"))
                parsed = workday_cxs.parse_workday_posted_on(j.get("postedOn"))
                jobs.append(
                    {
                        "title": workday_cxs.listing_title(j.get("title")) if strict else j.get("title", ""),
                        "location": j.get("locationsText", ""),
                        "url": ep.career_url + ext_path,
                        "external_job_id": ext_path.removesuffix("/apply").rsplit("/", 1)[-1].rsplit("_", 1)[-1],
                        "posted_at": parsed.raw,
                        "first_published_at": parsed.exact_iso_date,
                        "updated_at": "",
                        "age_days_fallback": parsed.age_days_fallback,
                        "age_clamped": parsed.age_clamped,
                    }
                )
        elif ats_type == "oracle_hcm":
            items = data.get("items", [])
            if items and isinstance(items[0], dict) and "requisitionList" in items[0]:
                reqs = items[0].get("requisitionList", [])
            else:
                reqs = items
            base = cfg.get("url", "").split("/hcmRestApi/")[0]
            for j in reqs:
                jid = j.get("Id", "")
                jobs.append(
                    {
                        "title": j.get("Title", ""),
                        "location": j.get("PrimaryLocation", ""),
                        "url": f"{base}/hcmUI/CandidateExperience/en/sites/CX_1/job/{jid}" if jid else base,
                        "posted_at": str(j.get("PostedDate") or "")[:10],
                    }
                )
        elif ats_type == "atlassian":
            if isinstance(data, list):
                for j in data:
                    locs = j.get("locations", [])
                    loc = ", ".join(locs) if isinstance(locs, list) else str(locs)
                    jobs.append(
                        {
                            "title": j.get("title", ""),
                            "location": loc,
                            "url": j.get("portalJobPost", {}).get(
                                "portalUrl", "https://www.atlassian.com/company/careers"
                            ),
                            "posted_at": "",
                        }
                    )
        elif ats_type == "goldman":
            roles = ((data.get("data") or {}).get("roleSearch") or {}).get("items") or []
            for j in roles:
                locs = [
                    loc_item.get("city", "") for loc_item in (j.get("locations") or []) if isinstance(loc_item, dict)
                ]
                rid = j.get("roleId", "")
                jobs.append(
                    {
                        "title": j.get("jobTitle", ""),
                        "location": ", ".join(filter(None, locs)),
                        "url": f"https://higher.gs.com/roles/{rid}" if rid else "https://higher.gs.com",
                        "posted_at": "",
                    }
                )
        elif ats_type == "google_xml":
            root = ET.fromstring(text)
            for j in root.findall(".//job"):
                title = (j.findtext("title") or "").strip()
                url = (j.findtext("url") or "").strip()
                locs = [el.text for el in j.findall(".//location/city") if el.text]
                countries = [el.text for el in j.findall(".//location/country") if el.text]
                loc = ", ".join(set(locs + countries))
                jobs.append(
                    {
                        "title": title,
                        "location": loc,
                        "url": url,
                        "posted_at": (j.findtext("published") or "")[:10],
                    }
                )
        if strict:
            if ats_type == "google_xml":
                rows = root.findall(".//job")
                if not rows and root.tag not in {"jobs", "source"}:
                    raise ValueError("Unrecognized XML feed")
            elif ats_type in ("lever", "atlassian"):
                rows = data
            elif ats_type == "goldman":
                rows = data["data"]["roleSearch"]["items"]
            elif ats_type == "oracle_hcm":
                rows = reqs if "items" in data else None
            else:
                key = {"greenhouse": "jobs", "ashby": "jobs", "smartrecruiters": "content",
                       "workable": "results", "workday": "jobPostings"}[ats_type]
                rows = data[key]
            if (not isinstance(rows, list) or len(rows) != len(jobs) + skipped_stubs
                    or any(not isinstance(j["title"], str) or not j["title"].strip() or not _safe_http_url(j["url"]) for j in jobs)):
                raise ValueError("Incomplete ATS listing collection")
            # Reject text that would abort a whole SQLite or PostgreSQL batch.
            for job in jobs:
                for value in job.values():
                    if isinstance(value, str):
                        if "\x00" in value:
                            raise ValueError("Invalid ATS text")
                        value.encode("utf-8")
    except (ValueError, KeyError, AttributeError, TypeError, OverflowError, OSError, ET.ParseError) as exc:
        if strict:
            raise ValueError("Invalid ATS payload") from exc
        return []
    for job in jobs:
        job["location"] = normalize_location(job.get("location"))
        if ats_type == "greenhouse" and not job.get("external_job_id"):
            match = re.search(r"(?:/jobs/|[?&]gh_jid=)(\d+)(?:[/?&#]|$)", str(job.get("url")))
            if match:
                job["external_job_id"] = match[1]
        if not job.get("external_job_id") and _safe_http_url(job.get("url")):
            job["external_job_id"] = make_job_hash(cfg.get("slug") or ats_type, str(job["title"]), job["url"])
    return [job for job in jobs if _safe_http_url(job.get("url"))]


async def fetch_feed(
    client: httpx.AsyncClient,
    host_sems: dict[str, asyncio.Semaphore],
    global_sem: asyncio.Semaphore,
    company: dict,
    cfg: dict,
    policy: CrawlPolicy | None = None,
) -> tuple[str, dict, list[dict], bool]:
    url = cfg.get("url", "")
    ats_type = cfg.get("type", company.get("ats_type", "workday"))
    method = str(cfg.get("method", "POST" if ats_type in ("workday", "goldman", "workable") else "GET")).upper()
    host = career_host(url)
    if not host:
        return (company["name"], cfg, [], False)
    cluster = ""
    if ats_type == "workday" or host.endswith(".myworkdayjobs.com"):
        if ats_type != "workday" or method != "POST":
            return company["name"], cfg, [], False
        try:
            endpoint = workday_cxs.parse_workday_cxs_url(url)
        except ValueError:
            return company["name"], cfg, [], False
        cluster = endpoint.wd_cluster
        hsem = host_sems.setdefault(cluster, asyncio.Semaphore(1))
    else:
        hsem = host_sems.setdefault(host, asyncio.Semaphore(12))

    if ats_type == "ashby" and "includeCompensation=" not in url:
        url = url + ("&" if "?" in url else "?") + "includeCompensation=true"

    complete = True

    async def read_page(page_url: str) -> str:
        try:
            response = await pinned_request(client, "GET", page_url, timeout=14.0)
        except PlannerError as exc:
            raise httpx.ConnectError("Feed address unavailable") from exc
        if response.status_code != 200:
            response.raise_for_status()
            raise ValueError("Incomplete SmartRecruiters response")
        return response.text

    async def attempt(_index: int) -> list:
        nonlocal complete
        if ats_type == "smartrecruiters":
            jobs, truncated = await smartrecruiters_window(url, cfg, read_page)
            complete = not truncated
            return jobs
        paged = ats_type == "workday" and method == "POST"
        complete = True
        body = cfg.get("body")
        if body is None and ats_type == "workable":
            body = {"query": "", "location": [], "department": [], "worktype": [], "remote": []}
        by_id = {}
        total = None
        for page in range(5 if paged else 1):
            if paged:
                size = workday_cxs.WORKDAY_MAX_PAGE_SIZE
                body = {**(body or {"appliedFacets": {}, "searchText": ""}), "limit": size, "offset": page * size}
            try:
                if method == "POST":
                    r = await pinned_request(client, "POST", url, json=body, timeout=14.0)
                else:
                    r = await pinned_request(client, "GET", url, timeout=14.0)
            except PlannerError as exc:
                raise httpx.ConnectError("Feed address unavailable") from exc
            if r.status_code != 200:
                raise httpx.HTTPStatusError("Feed unavailable", request=r.request, response=r)
            if not paged:
                return parse_jobs_from_response(ats_type, cfg, r.text, r.status_code, strict=True)
            payload = r.json()
            reported = workday_cxs.reported_total(payload)
            if not page:
                total = reported
            raw_count = workday_cxs.checked_page_size(payload, body["offset"], total)
            page_jobs = parse_jobs_from_response(ats_type, cfg, payload, r.status_code, strict=True)
            by_id.update((job["external_job_id"], job) for job in page_jobs)
            if total is None or total == body["offset"] + raw_count:
                # Stubs and repeated IDs consume page slots but cannot establish full coverage.
                complete = total == len(by_id)
                break
            if raw_count < size:
                raise ValueError("Incomplete Workday feed")
        else:
            complete = False
            logger.warning("Workday scan window reached for %s; retaining unseen roles", company["name"])
        if not by_id and total != 0:
            raise EmptySample("No usable Workday observations")
        return list(by_id.values())

    async with hsem, global_sem:
        jobs = await (policy or CrawlPolicy()).fetch(host, company["name"], attempt, cluster=cluster)
        return company["name"], cfg, jobs or [], complete and jobs is not None


async def run_full_scan(days_filter: int = 30, max_concurrency: int = 50) -> dict:
    t0 = time.time()
    started = utc_now()
    conn = get_conn()
    cur = conn.cursor()

    companies = [
        dict(r) for r in cur.execute("SELECT * FROM companies WHERE ats_type != 'portal_only'"
                                     " AND check_status!='link_only' ORDER BY id").fetchall()
    ]

    # Reset is_new_this_run flag
    cur.execute("UPDATE jobs SET is_new_this_run = 0")
    conn.commit()

    comp_map = {c["name"]: c for c in companies}
    tasks_spec = []
    for c in companies:
        try:
            cfgs = json.loads(c["ats_configs_json"] or "[]")
        except Exception:
            cfgs = []
        for cfg in cfgs:
            if cfg.get("url"):
                tasks_spec.append((c, cfg))

    print(f"[Scanner] Launching async scan across {len(companies)} API companies ({len(tasks_spec)} feeds)...")
    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/131.0.0.0 Safari/537.36",
        "Accept": "application/json, text/xml, */*",
    }
    host_sems: dict[str, asyncio.Semaphore] = {}
    global_sem = asyncio.Semaphore(max_concurrency)

    async with httpx.AsyncClient(
        headers=headers,
        http2=False,
        follow_redirects=False, trust_env=False,
        limits=httpx.Limits(max_connections=100, max_keepalive_connections=0),
    ) as client:
        policy = CrawlPolicy()
        coros = [fetch_feed(client, host_sems, global_sem, c, cfg, policy) for c, cfg in tasks_spec]
        results = await asyncio.gather(*coros, return_exceptions=True)

    now = utc_now()
    feeds_ok = 0
    feeds_err = 0
    total_raw = 0
    matched_total = 0
    new_jobs = 0
    hot_jobs = 0
    comp_counts: dict[str, int] = {}
    comp_ok: dict[str, bool] = {}

    for (company, config), result in zip(tasks_spec, results, strict=True):
        if isinstance(result, asyncio.CancelledError):
            raise result
        if isinstance(result, Exception):
            logger.warning("Scan failed for %s (%s)", company["name"], type(result).__name__)
            result = (company["name"], config, [], False)
        cname, cfg, raw_jobs, ok = result
        # A company can have multiple feeds. No partial scan may expire its jobs.
        comp_ok[cname] = comp_ok.get(cname, True) and ok
        if ok:
            feeds_ok += 1
        else:
            feeds_err += 1

        total_raw += len(raw_jobs)
        c = comp_map[cname]
        ats_type = cfg.get("type", c["ats_type"])
        region = cfg.get("region", "Global")

        for j in raw_jobs:
            title = str(j.get("title") or "").strip()
            url = _safe_http_url(j.get("url"))
            loc = str(j.get("location") or "").strip()
            posted = str(j.get("posted_at") or "").strip()
            first_pub = str(j.get("first_published_at", posted) or "").strip()
            upd_at = str(j.get("updated_at", posted) or "").strip()
            sal = str(j.get("salary_text") or "").strip()
            dept = str(j.get("department") or "").strip()
            snippet = str(j.get("description_snippet") or "").strip()
            if not title or not url:
                continue

            age_days = j.get("age_days_fallback", parse_age_days(posted))
            score, label, lane, wmode, reasons = score_job(c, title, loc, ats_type, age_days=age_days)
            if score < 0:
                continue

            matched_total += 1
            comp_counts[cname] = comp_counts.get(cname, 0) + 1
            jhash = make_job_hash(cname, title, url)

            lookup = ("SELECT url, posted_at, first_seen_at, first_published_at, updated_at, repost_count, age_floor_since "
                      "FROM jobs WHERE job_hash = ?")
            existing = cur.execute(lookup, (jhash,)).fetchone()
            if existing is None and "gh_jid=" in url:
                # Keep saved/application references to the old path-only hash for its own ID only.
                legacy_hash = make_job_hash(cname, title, url.partition("?")[0])
                legacy = cur.execute(lookup, (legacy_hash,)).fetchone()
                if legacy and make_job_hash(cname, title, legacy["url"]) == jhash:
                    jhash, existing = legacy_hash, legacy
            clamped_before = existing and workday_cxs.parse_workday_posted_on(existing["posted_at"]).age_clamped
            floor_since = ((existing["age_floor_since"] if clamped_before else "") or now) if j.get("age_clamped") else ""
            if existing is None:
                xray = compute_ghost_xray(first_pub, upd_at, now, age_days_fallback=age_days,
                                          age_clamped=j.get("age_clamped", False))
                new_jobs += 1
                if score >= 75:
                    hot_jobs += 1
                cur.execute(
                    """
                    INSERT INTO jobs (
                        job_hash, company_name, tier, ats_type, title, location, region, url,
                        posted_at, first_published_at, updated_at, first_seen_at, last_seen_at,
                        fit_score, fit_label, apply_lane, status, is_new_this_run,
                        age_days, days_open, date_known, repost_count, freshness_tier, ghost_reason,
                        work_mode, fit_reasons, salary_text, department, description_snippet, age_floor_since
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'NEW', 1, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                    (
                        jhash,
                        cname,
                        c["tier"],
                        ats_type,
                        title,
                        loc,
                        region,
                        url,
                        posted,
                        xray["first_published_at"],
                        xray["updated_at"],
                        now,
                        now,
                        score,
                        label,
                        lane,
                        xray["days_open"],
                        xray["days_open"],
                        xray["date_known"],
                        xray["repost_count"],
                        xray["freshness_tier"],
                        xray["ghost_reason"],
                        wmode,
                        reasons,
                        sal,
                        dept,
                        snippet,
                        floor_since,
                    ),
                )
            else:
                orig_pub = existing["first_published_at"] or first_pub
                if orig_pub:
                    floor_since = ""
                xray = compute_ghost_xray(
                    orig_pub,
                    upd_at,
                    floor_since or existing["first_seen_at"],
                    prev_updated_at=existing["updated_at"],
                    prev_repost_count=existing["repost_count"] or 0,
                    age_days_fallback=age_days,
                    age_clamped=j.get("age_clamped", False),
                    seen_since=existing["first_seen_at"],
                    seen_until=now,
                )
                if xray["seen_floor"] and not floor_since:
                    floor_since = existing["first_seen_at"]
                cur.execute(
                    """
                    UPDATE jobs
                    SET last_seen_at=?, fit_score=?, fit_label=?, apply_lane=?, location=?, url=?,
                        status=CASE WHEN status='CLOSED' THEN 'NEW' ELSE status END,
                        posted_at=?, first_published_at=?, updated_at=?, age_days=?, days_open=?, date_known=?,
                        repost_count=?, freshness_tier=?, ghost_reason=?,
                        work_mode=?, fit_reasons=?, salary_text=?, department=?, description_snippet=?, age_floor_since=?
                    WHERE job_hash=?
                """,
                    (
                        now,
                        score,
                        label,
                        lane,
                        loc,
                        url,
                        posted,
                        xray["first_published_at"],
                        xray["updated_at"],
                        xray["days_open"],
                        xray["days_open"],
                        xray["date_known"],
                        xray["repost_count"],
                        xray["freshness_tier"],
                        xray["ghost_reason"],
                        wmode,
                        reasons,
                        sal,
                        dept,
                        snippet,
                        floor_since,
                        jhash,
                    ),
                )

    # Update company health, jobs_found, and auto-expire closed jobs (zero dead links!)
    closed_jobs = 0
    for cname, ok in comp_ok.items():
        if ok:
            cur.execute(
                "UPDATE companies SET health_ok=1, fail_streak=0, last_checked_at=?, jobs_found=? WHERE name=?",
                (now, comp_counts.get(cname, 0), cname),
            )
            res_close = cur.execute(
                "UPDATE jobs SET status='CLOSED' WHERE company_name=? AND status='NEW' AND last_seen_at < ?",
                (cname, now),
            )
            closed_jobs += res_close.rowcount
        else:
            cur.execute(
                "UPDATE companies SET health_ok=0, fail_streak=fail_streak+1, last_checked_at=? WHERE name=?",
                (now, cname),
            )

    dt = round(time.time() - t0, 1)
    cur.execute(
        """
        INSERT INTO runs (run_type, started_at, finished_at, duration_sec, companies_scanned, feeds_ok, feeds_err, total_jobs, new_jobs, hot_jobs)
        VALUES ('scan', ?, ?, ?, ?, ?, ?, ?, ?, ?)
    """,
        (started, utc_now(), dt, len(companies), feeds_ok, feeds_err, matched_total, new_jobs, hot_jobs),
    )
    conn.commit()
    conn.close()

    return {
        "companies_scanned": len(companies),
        "feeds_total": len(tasks_spec),
        "feeds_ok": feeds_ok,
        "feeds_err": feeds_err,
        "raw_jobs_inspected": total_raw,
        "matched_sde2_jobs": matched_total,
        "new_jobs": new_jobs,
        "new_hot_jobs": hot_jobs,
        "closed_expired": closed_jobs,
        "seconds": dt,
    }
