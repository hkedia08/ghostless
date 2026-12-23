"""Per-scan provider isolation. All state transitions run on the scan's event loop."""

from __future__ import annotations

import asyncio
import logging
import random
import time
from collections import defaultdict
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime

import httpx

logger = logging.getLogger(__name__)
MAX_RETRY_DELAY = 5.0
MAX_ATTEMPTS = 3
FAILURE_THRESHOLD = 3
COOLDOWN = 60.0


class Oversized(ValueError):
    """A response larger than the board limit must not be downloaded again."""


class EmptySample(ValueError):
    """A bounded sample with no usable evidence is not an authoritative empty board."""


def retry_after(value: str | None, now: datetime) -> float | None:
    if not value:
        return None
    value = value.strip()
    try:
        if value.isascii() and value.isdecimal():
            seconds = float(value)
        else:
            date = parsedate_to_datetime(value)
            if date.tzinfo is None:
                date = date.replace(tzinfo=UTC)
            seconds = (date - now).total_seconds()
        return max(0.0, min(MAX_RETRY_DELAY, seconds))
    except (ValueError, TypeError, OverflowError):
        return None


@dataclass
class Provider:
    boards_ok: int = 0
    boards_err: int = 0
    retries: int = 0
    parse_errors: int = 0
    elapsed: float = 0
    last_good_at: str | None = None
    failures: int = 0
    until: float = 0
    skipped: int = 0

    def report(self) -> dict:
        observed = self.boards_ok + self.boards_err - self.skipped
        return {
            "boards_ok": self.boards_ok, "boards_err": self.boards_err,
            "retries": self.retries, "parse_errors": self.parse_errors,
            "avg_duration_ms": round(self.elapsed * 1000 / observed, 2) if observed else 0,
            "cooldown_tripped": bool(self.until), "skipped": self.skipped, "last_good_at": self.last_good_at,
        }


class CrawlPolicy:
    def __init__(self, *, clock=time.monotonic, sleep=asyncio.sleep, utc=None, jitter=random.uniform):
        self.clock = clock
        self.sleep = sleep
        self.utc = utc or (lambda: datetime.now(UTC))
        self.jitter = jitter
        self.providers: dict[str, Provider] = {}
        self.lanes = defaultdict(asyncio.Lock)
        self.circuits = defaultdict(Provider)

    def metrics(self) -> dict:
        return {key: state.report() for key, state in self.providers.items()}

    async def fetch(self, provider: str, board: str, attempt: Callable[[int], Awaitable[list]],
                    *, cluster: str = "", on_failure: Callable[[str, str], None] | None = None) -> list | None:
        state = self.providers.setdefault(provider, Provider())
        circuit = self.circuits[cluster] if cluster else state
        start = self.clock()
        if circuit.until > start:
            state.skipped += 1
            state.boards_err += 1
            return None
        transient = False
        reason = code = "unavailable"
        try:
            for index in range(MAX_ATTEMPTS):
                if index:
                    if circuit.until > self.clock():
                        break
                    if on_failure:
                        on_failure("retry", code)
                    state.retries += 1
                delay = None
                try:
                    jobs = await attempt(index)
                except httpx.HTTPStatusError as exc:
                    status = exc.response.status_code
                    reason = f"HTTP {status}"
                    if cluster and exc.response.headers.get("cf-mitigated", "").lower() == "challenge":
                        code = "challenge"
                        circuit.until = self.clock() + 900
                        break
                    transient = status == 429 or 500 <= status < 600
                    code = "rate_limited" if status == 429 else "server_error" if transient else "rejected"
                    if not transient:
                        break
                    delay = retry_after(exc.response.headers.get("Retry-After"), self.utc())
                except (httpx.TransportError, TimeoutError) as exc:
                    transient = True
                    reason = type(exc).__name__
                    code = "request_timeout" if isinstance(exc, httpx.TimeoutException) else "transport_error"
                    if isinstance(exc, TimeoutError):
                        code = "timeout"
                except (ValueError, TypeError, OverflowError, RecursionError) as exc:
                    transient = False
                    state.parse_errors += 1
                    reason = type(exc).__name__
                    code = "oversized" if isinstance(exc, Oversized) else "invalid"
                    if isinstance(exc, (Oversized, EmptySample)) or index:
                        break
                else:
                    state.boards_ok += 1
                    circuit.failures = 0
                    state.last_good_at = self.utc().isoformat()
                    return jobs
                if index + 1 < MAX_ATTEMPTS:
                    backoff = self.jitter(0.25, 0.5) * 2**index
                    await self.sleep(min(MAX_RETRY_DELAY, max(delay or 0, backoff)))
        finally:
            state.elapsed += self.clock() - start
        state.boards_err += 1
        # Failures already in flight when the circuit opened belong to the old streak.
        now = self.clock()
        if circuit.until <= now:
            circuit.failures = circuit.failures + 1 if transient else 0
            if circuit.failures >= FAILURE_THRESHOLD:
                circuit.until = now + COOLDOWN
                circuit.failures = 0
        state.until = max(state.until, circuit.until)
        if on_failure:
            on_failure("terminal", code)
        else:
            logger.warning("ATS board %s failed (%s)", board, reason)
        return None
