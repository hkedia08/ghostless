"""Self-contained 1200 x 630 social previews. No network, system fonts or image libraries."""

from __future__ import annotations

import math
import struct
import unicodedata
import zlib
from functools import lru_cache
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .checker import Verdict
    from .seo import CompanySeoRecord, SeoSnapshot

WIDTH, HEIGHT = 1200, 630
CANVAS, PANEL, WELL, LINE = "08090c", "101218", "161a23", "2b303b"
INK, MUTED = "f8fafc", "adb5c2"
GREEN, SKY, AMBER, ORANGE, ROSE = "10b981", "38bdf8", "f59e0b", "fb923c", "f43f5e"
GHOST_MARK = """<svg viewBox="0 0 64 64" xmlns="http://www.w3.org/2000/svg" aria-hidden="true">
  <path d="M11 38.89V26A19 19 0 0 1 44.64 13.89Z" fill="currentColor"/>
  <path d="M48.12 20.28A19 19 0 0 1 49 26V55L39.5 47.5L30 55L20.5 47.5L11 55V47.86Z" fill="currentColor"/>
  <circle cx="52.5" cy="13" r="4.6" fill="#10b981"/>
</svg>"""

# Monoline uppercase paths. Each hex pair is an (x,y) point on an 8 x 10 grid;
# spaces lift the pen. Rasterize only the glyphs used, not a supersampled full card.
_PATHS = {
    "A": "0a408a 1666", "B": "0a006081836505 6587896a0a", "C": "81602002082a6a89",
    "D": "0a005082885a0a", "E": "80000a8a 0565", "F": "80000a 0565",
    "G": "81602002082a6a888545", "H": "000a 808a 0585", "I": "000a",
    "J": "80786a2a08", "K": "000a 8007 348a", "L": "000a8a", "M": "0a0046808a",
    "N": "0a008a80", "O": "206082886a2a080220", "P": "0a006082846606",
    "Q": "206082886a2a080220 568a", "R": "0a006082836505 458a", "S": "8160200203256587886a2a09",
    "T": "0080 404a", "U": "00082a6a8880", "V": "004a80", "W": "002a456a80",
    "X": "008a 800a", "Y": "004580 454a", "Z": "00800a8a",
    "0": "206082886a2a080220", "1": "03303a 0a6a", "2": "022060828436080a8a",
    "3": "01206081836535 6587896a2a09", "4": "6a600787", "5": "8000056587886a2a09",
    "6": "71603003082a6a8886652507", "7": "00802a", "8": "25658382602002032507082a6a888765",
    "9": "192a5a878260200204256583", "%": "0a80 001021220200 6878898a6a68",
    "/": "0a80", "-": "0565", "+": "0585 4149", ">": "018509", "<": "810589",
    "=": "0383 0787", "≤": "800387 0a8a", ".": "090a", ",": "192a0c", ":": "0304 0809",
    "&": "8a1240312205286a88 85692a080634", "'": "0002", "·": "0505", "?": "02206082844547 494a",
}


def encode_png(rows: list[bytearray]) -> bytes:
    def chunk(kind, body):
        return struct.pack(">I", len(body)) + kind + body + struct.pack(">I", zlib.crc32(kind + body))

    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", WIDTH, HEIGHT, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(b"".join(rows))) + chunk(b"IEND", b""))


@lru_cache(maxsize=512)
def _glyph(char: str, size: int) -> tuple[int, tuple[tuple[int, int, int], ...]]:
    if char == " ":
        return size // 2, ()
    scale = 3
    unit = size * scale / 12
    radius = max(2, round(unit * 0.85))
    pen = [(dy, math.isqrt(radius**2 - dy**2)) for dy in range(-radius, radius + 1)]
    mask = [bytearray(size * scale) for _ in range((size + size // 4) * scale)]
    width = 0
    for stroke in _PATHS.get(char, _PATHS["?"]).split():
        points = [(radius + round((p >> 4) * unit), radius + round((p & 15) * unit)) for p in bytes.fromhex(stroke)]
        for (x, y), (end_x, end_y) in zip(points, points[1:], strict=False):
            width = max(width, x + radius + 1, end_x + radius + 1)
            steps = max(abs(end_x - x), abs(end_y - y), 1)
            for i in range(steps + 1):
                cx, cy = x + round((end_x - x) * i / steps), y + round((end_y - y) * i / steps)
                for dy, dx in pen:
                    mask[cy + dy][cx-dx:cx+dx+1] = b"\x01" * (2 * dx + 1)
    pixels = []
    for y in range(0, len(mask), scale):
        for x in range(0, width, scale):
            coverage = sum(sum(row[x:x+scale]) for row in mask[y:y+scale])
            if coverage:
                pixels.append((x // scale, y // scale, coverage * 255 // (scale * scale)))
    return math.ceil(width / scale) + max(2, size // 6), tuple(pixels)


@lru_cache(maxsize=1)
def _ghost_pixels():
    """Rasterize the 64-unit mark at pixel centers, including the two diagonal cut edges."""
    pixels = []
    for y in range(64):
        for x in range(64):
            u, v = x + .5, y + .5
            if (u - 52.5)**2 + (v - 13)**2 <= 4.6**2:
                pixels.append((x, y, GREEN))
            elif 11 <= u <= 49 and (v >= 26 or (u - 30)**2 + (v - 26)**2 <= 19**2):
                hem = 55 - min((u - 11) % 19, (49 - u) % 19) * 7.5 / 9.5
                if v <= 38.89 - (u - 11) * 25 / 33.64 or 47.86 - (u - 11) * 27.58 / 37.12 <= v <= hem:
                    pixels.append((x, y, INK))
    return pixels


class _Card:
    def __init__(self, date: str = ""):
        self.rows = [bytearray(b"\0" + bytes.fromhex(CANVAS) * WIDTH) for _ in range(HEIGHT)]
        self.rect(44, 20, 64, 64, "111827", 16)
        for x, y, color in _ghost_pixels():
            self.rect(44 + x, 20 + y, 1, 1, color)
        self.text(124, 39, "Ghostless", 26, INK)
        if date:
            self.text(1156, 46, f"ATS SNAPSHOT  /  {date[:10]}", 17, MUTED, right=True)
        self.rect(44, 104, 1112, 460, LINE, 24)
        self.rect(46, 106, 1108, 456, PANEL, 22)
        self.text(48, 588, "ATS date signals, not proof of fake jobs · Ghostless", 16, MUTED)

    def rect(self, x: int, y: int, w: int, h: int, color: str, radius: int = 0):
        rgb = bytes.fromhex(color)
        for i in range(h):
            dy = max(0, radius - min(i, h - 1 - i) - 1)
            inset = radius - math.isqrt(radius**2 - dy**2)
            self.rows[y+i][1+3*(x+inset):1+3*(x+w-inset)] = rgb * (w - 2 * inset)

    def text(self, x: int, y: int, text: str, size: int, color: str, *, limit: int = 1080, right: bool = False):
        text = "".join(c for c in unicodedata.normalize("NFD", text.upper()) if not unicodedata.combining(c))
        glyphs = [_glyph(c, size) for c in text]
        width = sum(w for w, _ in glyphs)
        if width > limit and size > 14:
            return self.text(x, y, text, max(14, int(size * limit / width)), color, limit=limit, right=right)
        if right:
            x -= min(width, limit)
        rgb = bytes.fromhex(color)
        for advance, pixels in glyphs:
            if advance > limit:
                break
            for dx, dy, alpha in pixels:
                row, pos = self.rows[y+dy], 1 + 3 * (x+dx)
                if alpha == 255:
                    row[pos:pos+3] = rgb
                else:
                    for i, channel in enumerate(rgb):
                        row[pos+i] = (channel * alpha + row[pos+i] * (255 - alpha)) // 255
            x += advance
            limit -= advance

    def distribution(self, y: int, total: int, fresh: int, active: int, aging: int, refreshed: int, stale: int,
                     unconfirmed: int = 0):
        groups = [(fresh, GREEN), (active, SKY), (aging, AMBER), (refreshed, ORANGE), (stale, ROSE), (unconfirmed, INK)]
        self.rect(80, y, 1040, 20, MUTED)
        used = start = 0
        for count, color in groups:
            used += count
            end = round(1040 * used / total) if total else 0
            if end > start:
                self.rect(80 + start, y, end - start, 20, color)
            start = end

        labels = [(80, "Fresh ≤3d", GREEN), (264, "Active", SKY), (402, "Aging", AMBER),
                  (526, "Refreshed ≤45d", ORANGE), (777, "Open >45d", ROSE)]
        if unconfirmed:
            labels = [(80, "Fresh ≤3d", GREEN), (236, "Active", SKY), (348, "Aging", AMBER),
                      (445, "Refreshed", ORANGE), (603, "Open >45d", ROSE), (764, "Unconfirmed ≤7d", INK)]
        if used < total:
            labels.append((1000 if unconfirmed else 965, "Undated", MUTED))
        for x, label, color in labels:
            self.rect(x, y + 40, 13, 13, color, 4)
            self.text(x + 22, y + 39, label, 14 if unconfirmed else 16, MUTED)


@lru_cache(maxsize=1)
def home_card() -> bytes:
    card = _Card()
    card.text(92, 165, "How old is that job?", 57, INK, limit=1000)
    card.text(92, 257, "Check employer listing dates before you apply.", 25, MUTED, limit=1000)
    for i, (label, color) in enumerate((("Fresh ≤3d", GREEN), ("Active 4-21d", SKY),
                                        ("Aging 22-45d", AMBER), ("Open >45d", ROSE))):
        x = 92 + i * 256
        card.rect(x, 368, 244, 8, color, 4)
        card.text(x, 400, label, 18, INK, limit=240)
    card.text(92, 483, "A 21+ day update gap is a separate refresh signal.", 18, ORANGE, limit=1000)
    return encode_png(card.rows)


def company_card(c: CompanySeoRecord, date: str, source: str, median: str) -> bytes:
    card = _Card(date)
    card.text(80, 145, c.name, 59, INK, limit=720)
    card.rect(830, 142, 290, 39, WELL, 18)
    card.text(1098, 153, source, 17, SKY, right=True)
    if c.grade_limit:
        card.rect(830, 190, 290, 39, WELL, 18)
        card.text(1098, 201, c.grade_limit, 17, MUTED, limit=250, right=True)
        card.text(80, 267, f"{c.total_open:,} indexed listings", 40, INK, limit=1030)
        card.text(80, 349, c.publication_coverage, 24, MUTED)
        note = "Partial feed. " if c.truncated else ""
        card.text(80, 460, note + "Date grade withheld. Check availability with the employer.", 20, AMBER, limit=1030)
        return encode_png(card.rows)
    card.rect(883, 190, 237, 39, WELL, 18)
    card.text(1098, 201, f"Date grade: {c.health_grade}", 17, INK, right=True)
    metrics = [
        ("Indexed listings", f"{c.total_open:,}", INK), ("Fresh ≤7d", f"{c.fresh_pct:.1f}%", GREEN),
        ("Open >45d", f"{c.stale_over45_pct:.1f}%", ROSE), ("Median age", median, SKY),
    ]
    for i, (label, value, color) in enumerate(metrics):
        x = 80 + 264 * i
        card.rect(x, 248, 248, 125, WELL, 14)
        card.text(x + 18, 270, label, 16, MUTED)
        card.text(x + 18, 307, value, 40, color, limit=215)
    card.distribution(406, c.total_open, c.fresh_tier_count, c.active_count, c.aging_count,
                      c.refreshed_under45_count, c.stale_over45_count, c.unconfirmed_recent_count)
    detail = (f"{c.stale_over45_count:,} open >45d  /  {c.refreshed_under45_count:,} refreshed ≤45d  /  21d+ gap"
              if c.total_open else "No indexed roles")
    card.text(80, 507, detail, 18, INK, limit=1030)
    return encode_png(card.rows)


def report_card(snap: SeoSnapshot) -> bytes:
    r = snap.report
    card = _Card(snap.generated_at)
    card.text(80, 137, "2026 Tech ATS Listing-Age Report", 28, SKY)
    card.text(80, 190, f"Roles: {r.total_roles:,}  /  Employers: {r.active_companies:,}", 40, INK, limit=1030)
    card.distribution(257, r.total_roles, r.fresh_72h_count, r.active_count, r.aging_count,
                      r.refreshed_under45_count, r.stale_over45_count, r.unconfirmed_recent_count)
    card.rect(80, 336, 1040, 2, LINE)
    for x, rows, heading, color in [(80, snap.freshest, "Freshest  /  ≤7d", GREEN),
                                    (620, snap.longest_sitting, "Longest  /  median age", ROSE)]:
        card.text(x, 361, heading, 18, color)
        if not rows:
            card.text(x, 412, "No eligible feeds yet", 16, MUTED)
            continue
        for i, c in enumerate(rows[:4]):
            y = 400 + i * 36
            recent = color == GREEN
            ratio = c.fresh_pct / 100 if recent else c.median_days_open / max(1, rows[0].median_days_open)
            value = f"{c.fresh_pct:.1f}%" if recent else f"{c.median_days_open:,.1f}".removesuffix(".0") + "d"
            card.text(x, y, c.name, 17, INK, limit=252)
            card.rect(x + 266, y + 4, 116, 9, LINE)
            card.rect(x + 266, y + 4, round(116 * ratio), 9, color)
            card.text(x + 498, y, value, 17, INK, right=True, limit=110)
    return encode_png(card.rows)


def internship_card(snap: SeoSnapshot) -> bytes:
    card = _Card(snap.generated_at)
    s = snap.internships
    card.text(80, 144, "2026 Internship & New Grad Radar", 34, SKY, limit=1030)
    card.text(80, 221, f"{s.fresh_count:,} of {s.total_open:,} with ≤7d signals", 48, INK, limit=1030)
    card.text(80, 314, s.recent_breakdown, 26, SKY, limit=1030)
    card.text(80, 400, f"{s.percent(s.ghost_count)} older or refreshed", 26, ORANGE)
    card.text(80, 478, f"New grads flagged: {s.graduate_rate}", 22, MUTED)
    return encode_png(card.rows)


def job_card(job: Verdict, site: str) -> bytes:
    card = _Card(job.checked_at)
    card.text(80, 139, f"{job.company}  /  {job.ats}", 22, SKY, limit=1020)
    card.text(80, 187, job.title, 36, INK, limit=1020)
    color = {"FRESH": GREEN, "ACTIVE": SKY, "AGING": AMBER, "GHOST": ROSE}.get(job.tier, MUTED)
    card.rect(80, 259, 1040, 92, WELL, 26)
    card.text(106, 286, job.verdict, 38, color, limit=974)
    for i, (name, value) in enumerate((
        ("First published", job.published[:10]), ("Last updated", job.updated[:10]),
        ("Days open", str(job.days_open) if job.days_open is not None else ""),
    )):
        card.text(80 + 355 * i, 388, name, 17, MUTED)
        card.text(80 + 355 * i, 425, value or "Unknown", 26, INK)
    if job.history:
        card.text(80, 471, job.history.summary().replace("×", "x"), 16, MUTED, limit=1030)
    card.text(80, 511, site + "/check", 18, SKY, limit=1030)
    return encode_png(card.rows)
