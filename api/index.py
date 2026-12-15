"""Serverless entrypoint; Vercel routes public traffic to the persistent live index."""

from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path

REPO_ROOT = str(Path(__file__).resolve().parents[1])
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)

_DEMO = os.environ.get("JOBOS_DEMO") == "1" and os.environ.get("JOBOS_LIVE_INDEX") != "1"
if not _DEMO:
    os.environ["JOBOS_LIVE_INDEX"] = "1"
os.environ["JOBOS_DISABLE_SCHEDULER"] = "1"
os.environ.setdefault(
    "JOBOS_DB_PATH",
    os.path.join(tempfile.gettempdir(), "ghostless_demo.db" if _DEMO else "ghostless_live_index.db"),
)

from jobos.server import app  # noqa: E402

__all__ = ["app"]
