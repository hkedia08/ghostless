"""Starter profile generator (`jobos init`) and 5-point diagnostics (`jobos doctor`)."""

from __future__ import annotations

import importlib.util
import json
import shutil
import sys
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from .db import DB_PATH, ROOT_DIR, get_conn, init_db


@dataclass(frozen=True)
class DiagnosticCheck:
    name: str
    status: str  # "OK" | "WARN" | "FAIL"
    detail: str


def init_profile(*, force: bool = False) -> Path:
    """Create local gitignored `jobos/profile.json` from `jobos/profile.example.json`."""
    src = ROOT_DIR / "jobos" / "profile.example.json"
    dst = ROOT_DIR / "jobos" / "profile.json"
    if dst.exists() and not force:
        raise FileExistsError(f"{dst} already exists (pass --force to overwrite)")
    shutil.copyfile(src, dst)
    return dst


def run_doctor() -> dict[str, Any]:
    """Run 5 environment, database, profile, and optional-dependency checks."""
    checks: list[DiagnosticCheck] = []

    py_ver = f"{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}"
    checks.append(DiagnosticCheck("python", "OK", f"Python {py_ver}"))

    # SQLite DB check
    try:
        init_db()
        conn = get_conn()
        try:
            companies = conn.execute("SELECT COUNT(*) FROM companies").fetchone()[0]
            jobs = conn.execute("SELECT COUNT(*) FROM jobs WHERE status = 'NEW'").fetchone()[0]
            integrity = conn.execute("PRAGMA quick_check").fetchone()[0]
        finally:
            conn.close()
        if integrity == "ok":
            checks.append(
                DiagnosticCheck("database", "OK", f"{DB_PATH} healthy ({companies} companies, {jobs} active jobs)")
            )
        else:
            checks.append(DiagnosticCheck("database", "FAIL", f"SQLite quick_check failed: {integrity}"))
    except Exception as exc:
        checks.append(DiagnosticCheck("database", "FAIL", f"Database error: {exc}"))

    # Profile check
    prof_path = ROOT_DIR / "jobos" / "profile.json"
    if not prof_path.exists():
        checks.append(
            DiagnosticCheck("profile", "WARN", "No jobos/profile.json found (run `jobos init` to create one)")
        )
    else:
        try:
            data = json.loads(prof_path.read_text(encoding="utf-8"))
            prefs = data.get("preferences") or {}
            checks.append(
                DiagnosticCheck(
                    "profile",
                    "OK",
                    f"jobos/profile.json valid (custom_keywords={len(prefs.get('include_keywords') or [])}, "
                    f"allow_us_only={bool(prefs.get('allow_us_only', False))})",
                )
            )
        except Exception as exc:
            checks.append(DiagnosticCheck("profile", "FAIL", f"jobos/profile.json invalid JSON: {exc}"))

    # Regional feeds check
    feeds = list((ROOT_DIR / "feeds").glob("careers*.json"))
    if feeds:
        checks.append(DiagnosticCheck("feeds", "OK", f"{len(feeds)} regional ATS feed config(s) in feeds/"))
    else:
        checks.append(
            DiagnosticCheck("feeds", "WARN", "No feeds/careers*.json found (ATS discovery still works via DB/Excel)")
        )

    # Optional Playwright check
    has_pw = importlib.util.find_spec("playwright") is not None
    if has_pw:
        checks.append(DiagnosticCheck("playwright", "OK", "Playwright installed (safe auto-apply ready)"))
    else:
        checks.append(
            DiagnosticCheck(
                "playwright", "WARN", "Playwright not installed (optional; install with `pip install '.[apply]'`)"
            )
        )

    return {
        "ok": all(c.status != "FAIL" for c in checks),
        "checks": [asdict(c) for c in checks],
    }
