"""ASGI entrypoint for hosted Ghostless deployments (Live Public Index or Synthetic Demo)."""

from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path

REPO_ROOT = str(Path(__file__).resolve().parents[1])
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)

if os.environ.get("JOBOS_LIVE_INDEX") == "1":
    os.environ.setdefault("JOBOS_DB_PATH", os.path.join(tempfile.gettempdir(), "ghostless_live_index.db"))
    from jobos.live_index import seed_cold_boot_fallback  # noqa: E402
    from jobos.server import app  # noqa: E402

    seed_cold_boot_fallback()
else:
    os.environ.setdefault("JOBOS_DEMO", "1")
    os.environ.setdefault("JOBOS_DISABLE_SCHEDULER", "1")
    os.environ.setdefault("JOBOS_DB_PATH", os.path.join(tempfile.gettempdir(), "ghostless_demo.db"))
    from jobos.demo_seed import seed_demo_db  # noqa: E402
    from jobos.server import app  # noqa: E402

    seed_demo_db()

__all__ = ["app"]
