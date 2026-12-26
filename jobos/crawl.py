"""Per-scan provider isolation. All state transitions run on the scan's event loop."""

from __future__ import annotations

import asyncio
import logging
import random
import time
from collections import Counter, defaultdict
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from email.utils import parsedate_to_datetime

import httpx

logger = logging.getLogger(__name__)
MAX_RETRY_DELAY = 5.0
MAX_ATTEMPTS = 3
FAILURE_THRESHOLD = 3
COOLDOWN = 60.0
CHALLENGE_COOLDOWN = 15 * 60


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
    deadline: str | None = None
    skipped: int = 0
    partial: int = 0
    partial_errors: int = 0
    link_only: int = 0
    http_statuses: Counter[int] = field(default_factory=Counter)

    def report(self) -> dict:
        observed = self.boards_ok + self.boards_err
        return {
            "total": observed + self.skipped + self.link_only,
            "boards_ok": self.boards_ok, "boards_err": self.boards_err,
            "attempted": observed, "complete": self.boards_ok - self.partial + self.partial_errors,
            "partial": self.partial, "partial_errors": self.partial_errors,
            "failed": self.boards_err - self.partial_errors, "link_only": self.link_only,
            "http_statuses": {str(k): v for k, v in self.http_statuses.items()},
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
        self.on_pause: Callable[[str, str, str], Awaitable[None]] | None = None

    def metrics(self) -> dict:
        return {key: state.report() for key, state in self.providers.items()}

    def circuit(self, provider: str, cluster: str = "") -> Provider:
        return self.circuits[cluster] if cluster else self.providers.setdefault(provider, Provider())

    def restore_pause(self, provider: str, cluster: str, deadline: str) -> None:
        remaining = (datetime.fromisoformat(deadline) - self.utc()).total_seconds()
        if remaining > 0:
            circuit = self.circuit(provider, cluster)
            circuit.until = max(circuit.until, self.clock() + remaining)
            circuit.deadline = max(circuit.deadline or "", deadline)

    def cooldown_until(self, provider: str, cluster: str = "") -> str | None:
        circuit = self.circuit(provider, cluster)
        return circuit.deadline if circuit.until > self.clock() else None

    async def fetch(self, provider: str, board: str, attempt: Callable[[int], Awaitable[list]],
                    *, cluster: str = "", on_failure: Callable[[str, str, int | None], None] | None = None,
                    partial: Callable[[], bool] | None = None) -> list | None:
        state = self.providers.setdefault(provider, Provider())
        circuit = self.circuit(provider, cluster)
        start = self.clock()
        if circuit.until > start:
            state.skipped += 1
            state.until = max(state.until, circuit.until)
            return None
        transient = False
        reason = code = "unavailable"
        status = None
        pause = 0
        try:
            for index in range(MAX_ATTEMPTS):
                if index:
                    if circuit.until > self.clock():
                        break
                    if on_failure:
                        on_failure("retry", code, status)
                    state.retries += 1
                delay = None
                status = None
                try:
                    jobs = await attempt(index)
                except httpx.HTTPStatusError as exc:
                    status = exc.response.status_code
                    state.http_statuses[status] += 1
                    reason = f"HTTP {status}"
                    if cluster and exc.response.headers.get("cf-mitigated", "").lower() == "challenge":
                        code = "challenge"
                        pause = CHALLENGE_COOLDOWN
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
                    if partial and partial():
                        state.partial += 1
                    else:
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
                pause = max(pause, COOLDOWN)
        if pause:
            circuit.failures = 0
            circuit.until = now + pause
            # Round once, outwards. Restoring or skipping must not extend the pause.
            deadline = self.utc().astimezone(UTC) + timedelta(seconds=pause)
            if deadline.microsecond:
                deadline += timedelta(seconds=1)
            circuit.deadline = deadline.strftime("%Y-%m-%dT%H:%M:%SZ")
            if self.on_pause:
                await self.on_pause(provider, cluster, circuit.deadline)
        state.until = max(state.until, circuit.until)
        if on_failure:
            on_failure("terminal", code, status)
        else:
            logger.warning("ATS board %s failed (%s)", board, reason)
        return None
