"""ASGI entrypoint for hosted Ghostless deployments (Live Public Index or Synthetic Demo)."""

from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path

REPO_ROOT = str(Path(__file__).resolve().parents[1])
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)

_LIVE = os.environ.get("JOBOS_LIVE_INDEX") == "1"
if _LIVE:
    os.environ.setdefault("JOBOS_DB_PATH", os.path.join(tempfile.gettempdir(), "ghostless_live_index.db"))
else:
    os.environ.setdefault("JOBOS_DEMO", "1")
    os.environ.setdefault("JOBOS_DISABLE_SCHEDULER", "1")
    os.environ.setdefault("JOBOS_DB_PATH", os.path.join(tempfile.gettempdir(), "ghostless_demo.db"))

from jobos.server import app  # noqa: E402

if _LIVE:
    from jobos.live_index import initialize_public_index  # noqa: E402

    initialize_public_index()
else:
    from jobos.demo_seed import seed_demo_db  # noqa: E402

    seed_demo_db()

__all__ = ["app"]
