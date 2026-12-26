"""Opt-in listing evidence filters shared by Openings, CSV and public RSS."""

import re
import sqlite3
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from functools import lru_cache
from typing import Annotated, Literal

from pydantic import BeforeValidator

from . import scout

_YEARS = r"[0-9]{1,2}(?:\.[0-9]{1,2})?"
_DURATION = re.compile(
    rf"(?<![\w.,])(?P<low>{_YEARS})(?: ?(?:(?:years?|yrs?) ?)?(?:[-\u2013\u2014]|to) ?(?P<high>{_YEARS}))?"
    r" ?(?P<plus>\+|or more)? ?(?P<unit>years?|yrs?|yoe)\b"
)
_EXPERIENCE_BEFORE = re.compile(
    r"\b(?:experience|exp\.?|yoe)(?: (?:required|level|of))? ?[:=\-\u2013\u2014]? ?"
    r"(?:(?:minimum(?: of)?|min\.?|at least) )?$"
)
_EXPERIENCE_AFTER = re.compile(
    r"^(?:['\u2019]s?)? ?(?:of (?:[a-z][a-z0-9+#-]{0,23} ){0,4}|"
    r"(?:(?:professional|relevant|work|industry|prior|hands-on|related|practical|technical|software|engineering|"
    r"development) ){0,3})(?:experience|exp)\b"
)
_NOT_MINIMUM = re.compile(
    r"(?:\b(?:up to|at most|under|(?:less|fewer|no more) than|max(?:imum)?(?: of| experience)?|"
    r"preferred(?: qualifications| experience)?|optional|aged?|contract(?: duration)?|we have|(?:team|company) has)"
    r"[:.( \[]{0,3}|[<\u2264]=? ?|(?:^| )-)$"
)
_OPTIONAL = re.compile(r"^ (?:is |are )?(?:preferred|optional|maximum|max|contract|of age|or less|a plus)\b")
_PREFERRED_GROUP = re.compile(
    r"\bpreferred(?: qualifications| experience)? ?:.{0,1024}?"
    r"(?=[.;|] ?required(?: qualifications| experience)? ?:|[.|] ?experience ?:|$)"
)


def experience_band(title: str, snippet: str | None) -> str | None:
    """Use stated minimum years, never seniority, requisition numbers or arbitrary durations."""
    for is_title, text in ((True, title), (False, snippet)):
        if not text or len(text) > 1024:
            continue
        text = " ".join(text.casefold().split())
        # The scanner groups semicolon-separated items under a single heading.
        if "preferred" in text:
            text = _PREFERRED_GROUP.sub("", text)
        for match in _DURATION.finditer(text):
            before, after = text[max(0, match.start() - 64):match.start()], text[match.end():]
            if _NOT_MINIMUM.search(before):
                continue
            # Titles also use a compact suffix like "Engineer (2-4 yrs)".
            suffix = is_title and (match["high"] or match["plus"]) and not after.strip(" .)]")
            if match["unit"] in ("yr", "yrs"):
                after = after.removeprefix(".")
            label = _EXPERIENCE_AFTER.match(after)
            if not (suffix or label or match["unit"] == "yoe" or _EXPERIENCE_BEFORE.search(before)):
                continue
            rest = after[label.end():] if label else after
            if _OPTIONAL.match(rest):
                continue
            low = float(match["low"])
            if match["high"] and float(match["high"]) < low:
                continue
            return "0-2" if low < 2 else "2-4" if low < 4 else "4-6" if low < 6 else "6+"
    return None


_FEED_PAY = re.compile(r"([A-Z]{3}) ([1-9][0-9]{0,18})(?:-([1-9][0-9]{0,18}))? per year")
_CURRENCY = r"(?:USD|INR|EUR|GBP|US\$|[$\u20b9\u20ac\u00a3])"
_SYMBOLS = {"US$": "USD", "\u20b9": "INR", "\u20ac": "EUR", "\u00a3": "GBP"}
_AMOUNT = (
    r"(?:[0-9]{1,15}|[0-9]{1,3}(?:,[0-9]{3}){1,4}|[0-9]{1,2}(?:,[0-9]{2}){1,5},[0-9]{3})(?:\.[0-9]{1,2})?"
)
_UNIT = r"(?:K|LPA|LAKHS?|L)"
_NOTE = r"(?:EQUITY|STOCK OPTIONS?|RSUS?|BENEFITS|NON-CASH(?: BENEFITS)?)"
_SALARY = re.compile(
    r"(?:(?P<annual>ANNUAL|YEARLY) )?(?:(?:BASE )?(?:SALARY|PAY|COMPENSATION)(?: RANGE)? ?:? ?)?"
    rf"(?P<currency>{_CURRENCY})? ?(?P<low>{_AMOUNT}) ?(?P<low_unit>{_UNIT})?"
    rf" ?(?:[-\u2013\u2014]|TO) ?(?P<second>{_CURRENCY})? ?(?P<high>{_AMOUNT}) ?(?P<unit>{_UNIT})?"
    rf"(?: ?(?P<trailing>{_CURRENCY}))?"
    r"(?: ?(?P<period>/ ?(?:YR|YEAR|ANNUM)|PER (?:YEAR|YR|ANNUM)|ANNUALLY|YEARLY|P\.?A\.?|A YEAR))?"
    rf"(?: ?(?:[+\u2022\u00b7|,;(] ?|PLUS )(?:(?:OFFERS?|PLUS) )?{_NOTE}(?: (?:AND|[+&]) {_NOTE})?\)?)?"
)


def _annual_range(text: str, currency: str) -> tuple[Decimal, Decimal] | None:
    base, *extras = text.split(" + ")
    if normalized := _FEED_PAY.fullmatch(base):
        # The scanner collapses equal endpoints. Extras have no disclosed cash value here.
        code, low, high = normalized.groups()
        labels = set(extras)
        if code != currency or len(labels) != len(extras) or not labels <= {"equity", "bonus", "commission"}:
            return None
        return Decimal(low), Decimal(high or low)

    match = _SALARY.fullmatch(" ".join(text.upper().split()).replace("USD $", "USD "))
    if not match or not (match["annual"] or match["period"] or "LPA" in (match["low_unit"], match["unit"])):
        return None
    codes = {_SYMBOLS.get(code, code) for code in (match["currency"], match["second"], match["trailing"]) if code}
    if "USD" in codes:
        codes.discard("$")  # A bare dollar sign alone cannot distinguish USD from CAD, AUD, etc.
    if codes != {currency}:
        return None
    # A shared trailing unit applies to both endpoints (e.g. INR 12-18 LPA).
    first, last = match["low_unit"], match["unit"]
    if first and (not last or (first == "K") != (last == "K")):
        return None
    if last and last != "K" and currency != "INR":
        return None
    scale = 1000 if last == "K" else 100_000 if last else 1
    return Decimal(match["low"].replace(",", "")) * scale, Decimal(match["high"].replace(",", "")) * scale


def salary_matches(text: str | None, currency: str, minimum: int | None, maximum: int | None) -> bool:
    """Match a complete annual pay range, not company estimates or numbers from prose."""
    if not text or len(text) > 256:
        return False
    bounds = _annual_range(text, currency)
    if bounds is None:
        return False
    low, high = bounds
    return 0 < low <= high and (minimum is None or minimum <= high) and (maximum is None or maximum >= low)


def _contains(text: str | None, *terms: str) -> bool:
    folded = (text or "").casefold()
    return any(term in folded for term in terms)


def _bound(value: str) -> int:
    # Reject decimal/scientific notation before the query parser can coerce it to an integer.
    if not re.fullmatch(r"[0-9]{1,19}", value) or int(value) >= 2**63:
        raise ValueError("Salary bounds must be non-negative whole annual amounts in major currency units.")
    return int(value)


_AnnualAmount = Annotated[int, BeforeValidator(_bound)]


@dataclass(frozen=True)
class Filters:
    experience: Literal["0-2", "2-4", "4-6", "6+"] | None = None
    salary_min: _AnnualAmount | None = None
    salary_max: _AnnualAmount | None = None
    salary_currency: Literal["INR", "USD", "EUR", "GBP"] | None = None
    exclude_companies: str = ""
    exclude_keywords: str = ""
    exclude_industries: str = ""
    indexed_after: str | None = None

    def append_to(self, where: list[str], params: list) -> None:
        if self.indexed_after is not None:
            cutoff = self.indexed_after
            if cutoff.endswith("Z"):
                cutoff = cutoff[:-1] + "+00:00"
            if (len(cutoff) > 32 or not cutoff.endswith("+00:00")
                    or not scout.parse_timestamp(cutoff, datetime.max.replace(tzinfo=UTC))):
                raise ValueError("indexed_after must be a UTC ISO 8601 timestamp with seconds and Z or +00:00.")
            where.append("discovery_after(j.first_seen_at, ?)")
            params.append(cutoff)

        for value, fields in (
            (self.exclude_companies, ("j.company_name",)),
            (self.exclude_industries, ("c.domain",)),
            (self.exclude_keywords, ("j.title", "j.description_snippet")),
        ):
            if not value:
                continue
            if len(value) > 400 or scout.xml_text(value) != value:
                raise ValueError("Each exclusion list accepts up to 400 characters without control characters.")
            parts = [part.strip() for part in value.split(",")]
            if len(parts) > 10 or any(len(part) > 80 for part in parts):
                raise ValueError("Each exclusion list accepts at most 10 items of up to 80 characters each.")
            terms = sorted({part.casefold() for part in parts if part})
            if terms:
                placeholders = ", ".join("?" for _ in terms)
                for field in fields:
                    where.append(f"NOT discovery_contains({field}, {placeholders})")
                    params.extend(terms)

        low, high = self.salary_min, self.salary_max
        if (low is not None or high is not None) != (self.salary_currency is not None):
            raise ValueError("Supply salary_currency and at least one of salary_min or salary_max together.")
        if low is not None and high is not None and low > high:
            raise ValueError("salary_min cannot exceed salary_max.")
        if self.salary_currency:
            where.append("j.salary_text <> '' AND discovery_salary(j.salary_text, ?, ?, ?)")
            params.extend((self.salary_currency, low, high))
        if self.experience:
            where.append("discovery_experience(j.title, j.description_snippet) = ?")
            params.append(self.experience)


def register(conn: sqlite3.Connection, where_sql: str) -> bool:
    """Install callbacks only on filtered reads. All filter values remain bound cache-key parameters."""
    if "discovery_" not in where_sql:
        return False
    ceiling = datetime.now(UTC)

    @lru_cache(maxsize=256)
    def indexed_after(value: str, cutoff: str) -> bool:
        # Many rows share a crawl timestamp. Compare instants without SQLite's millisecond rounding.
        seen = scout.parse_timestamp(value, ceiling) if value and len(value) <= 40 else None
        return seen is not None and seen > datetime.fromisoformat(cutoff)

    conn.create_function("discovery_after", 2, indexed_after, deterministic=True)
    conn.create_function("discovery_contains", -1, _contains, deterministic=True)
    conn.create_function("discovery_salary", 4, salary_matches, deterministic=True)
    conn.create_function("discovery_experience", 2, experience_band, deterministic=True)
    return True
