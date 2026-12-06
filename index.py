"""Vercel ASGI entrypoint for the zero-PII Ghostless synthetic demo."""

from __future__ import annotations

import os
import tempfile

os.environ.setdefault("JOBOS_DEMO", "1")
os.environ.setdefault("JOBOS_DISABLE_SCHEDULER", "1")
os.environ.setdefault("JOBOS_DB_PATH", os.path.join(tempfile.gettempdir(), "ghostless_demo.db"))

from jobos.demo_seed import seed_demo_db  # noqa: E402
from jobos.server import app  # noqa: E402

seed_demo_db()

__all__ = ["app"]
