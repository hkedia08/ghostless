"""Vercel ASGI entrypoint for the zero-PII Ghostless synthetic demo."""

from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path

REPO_ROOT = str(Path(__file__).resolve().parents[1])
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)

os.environ.setdefault("JOBOS_DEMO", "1")
os.environ.setdefault("JOBOS_DISABLE_SCHEDULER", "1")
os.environ.setdefault("JOBOS_DB_PATH", os.path.join(tempfile.gettempdir(), "ghostless_demo.db"))

from jobos.demo_seed import seed_demo_db  # noqa: E402
from jobos.server import app  # noqa: E402

seed_demo_db()

__all__ = ["app"]
