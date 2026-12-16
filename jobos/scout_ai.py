"""Optional server-side Career Scout planner for OpenAI-compatible chat/completions endpoints.

Disabled unless the operator sets ``GHOSTLESS_AI_BASE_URL`` and ``GHOSTLESS_AI_MODEL``
(``GHOSTLESS_AI_API_KEY`` is optional for local servers). Uses only the standard library.
Goals are never stored or logged; errors never echo the goal or the provider response.
"""

from __future__ import annotations

import http.client
import ipaddress
import json
import os
import re
import socket
import ssl
import threading
import time
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from concurrent.futures import TimeoutError as FutureTimeout
from typing import Any
from urllib.parse import urlsplit

from .scout import validate_plan

GOAL_MAX_CHARS = 500
TIMEOUT_SECONDS = 15.0
MAX_RESPONSE_BYTES = 64 * 1024
MAX_CONTENT_CHARS = 2048
RATE_LIMIT = 5
RATE_WINDOW_SECONDS = 60.0
MAX_IN_FLIGHT = 4

SYSTEM_PROMPT = (
    "Extract job search criteria from the user's goal. Copy every phrase exactly from the goal text; "
    "never add, infer or translate phrases. required: the role and must-haves. preferred: nice-to-haves. "
    "excluded: things to avoid. Return only a JSON object with exactly the keys required, preferred and "
    "excluded, each an array of at most 6 short phrases. required must not be empty. No other text."
)


class PlannerError(Exception):
    """Generic, goal-free failure safe to show to users."""

    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status
        self.message = message


def _is_loopback_host(host: str) -> bool:
    if host.lower() == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def _address_allowed(address: ipaddress.IPv4Address | ipaddress.IPv6Address, loopback: bool) -> bool:
    if isinstance(address, ipaddress.IPv6Address) and address.ipv4_mapped:
        address = address.ipv4_mapped
    if loopback:
        return address.is_loopback
    return address.is_global and not address.is_multicast


def resolve_pinned(host: str, port: int) -> list[tuple[int, tuple]]:
    """Resolve once and vet every address; callers connect only to these, so later DNS answers can't redirect us.

    A loopback host must resolve only to loopback. Any other host must resolve only to public addresses:
    one private, link-local, metadata or reserved answer rejects the whole request.
    """
    loopback = _is_loopback_host(host)
    try:
        infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM, proto=socket.IPPROTO_TCP)
    except (socket.gaierror, UnicodeError) as exc:
        raise PlannerError(502, "The AI service is unavailable.") from exc
    pinned: list[tuple[int, tuple]] = []
    for family, _type, _proto, _name, sockaddr in infos:
        if family not in (socket.AF_INET, socket.AF_INET6):
            continue
        try:
            address = ipaddress.ip_address(str(sockaddr[0]).split("%", 1)[0])
        except ValueError as exc:
            raise PlannerError(502, "The AI service address is not allowed.") from exc
        if not _address_allowed(address, loopback):
            raise PlannerError(502, "The AI service address is not allowed.")
        pinned.append((family, sockaddr))
    if not pinned:
        raise PlannerError(502, "The AI service is unavailable.")
    return pinned


def _connect_pinned(pinned: list[tuple[int, tuple]], timeout: float) -> socket.socket:
    last: OSError | None = None
    for family, sockaddr in pinned:
        sock = socket.socket(family, socket.SOCK_STREAM)
        try:
            sock.settimeout(timeout)
            sock.connect(sockaddr)
            return sock
        except OSError as exc:
            sock.close()
            last = exc
    raise last or OSError("connect failed")


class _PinnedHTTPConnection(http.client.HTTPConnection):
    def __init__(self, host: str, port: int, pinned: list[tuple[int, tuple]], timeout: float):
        super().__init__(host, port, timeout=timeout)
        self._pinned = pinned

    def connect(self) -> None:
        self.sock = _connect_pinned(self._pinned, self.timeout)


class _PinnedHTTPSConnection(http.client.HTTPSConnection):
    # TLS still verifies the certificate and SNI against the configured hostname, not the pinned IP.
    def __init__(self, host: str, port: int, pinned: list[tuple[int, tuple]], timeout: float):
        super().__init__(host, port, timeout=timeout, context=ssl.create_default_context())
        self._pinned = pinned

    def connect(self) -> None:
        self.sock = self._context.wrap_socket(_connect_pinned(self._pinned, self.timeout), server_hostname=self.host)


_POOL = ThreadPoolExecutor(max_workers=MAX_IN_FLIGHT, thread_name_prefix="scout-ai")
_SLOTS = threading.BoundedSemaphore(MAX_IN_FLIGHT)
_RATE_LOCK = threading.Lock()
_RATE: dict[str, deque[float]] = {}


def _base_url_error(value: str) -> str | None:
    try:
        parsed = urlsplit(value)
        host = parsed.hostname
        _ = parsed.port
    except ValueError:
        return "invalid_url"
    if (
        not host or parsed.username is not None or parsed.password is not None or parsed.query or parsed.fragment
        or "?" in value or "#" in value or "\\" in value or any(c.isspace() or ord(c) < 32 for c in value)
    ):
        return "invalid_url"
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        address = None
    loopback = host == "localhost" or bool(address and address.is_loopback)
    if parsed.scheme == "http" and loopback:
        return None
    if parsed.scheme != "https":
        return "https_or_loopback_required"
    # Block metadata, private and link-local literals; HTTPS hostnames are the operator's choice.
    if address and not loopback and not address.is_global:
        return "private_address_not_allowed"
    return None


def config() -> dict[str, Any]:
    base = os.environ.get("GHOSTLESS_AI_BASE_URL", "").strip().rstrip("/")
    model = os.environ.get("GHOSTLESS_AI_MODEL", "").strip()
    key = os.environ.get("GHOSTLESS_AI_API_KEY", "").strip()
    if not base and not model:
        return {"enabled": False, "reason": "not_configured"}
    if not base or not model:
        return {"enabled": False, "reason": "incomplete_configuration"}
    error = _base_url_error(base)
    if error:
        return {"enabled": False, "reason": error}
    if not re.fullmatch(r"[\w.:/@-]{1,100}", model) or (key and not re.fullmatch(r"[\x21-\x7e]{1,500}", key)):
        return {"enabled": False, "reason": "invalid_configuration"}
    return {"enabled": True, "endpoint": base + "/chat/completions", "host": urlsplit(base).hostname,
            "model": model, "key": key}


def public_status() -> dict[str, Any]:
    cfg = config()
    status = {
        "enabled": cfg["enabled"],
        "reason": cfg.get("reason"),
        "limits": {"goal_chars": GOAL_MAX_CHARS, "timeout_seconds": TIMEOUT_SECONDS,
                   "requests_per_minute": RATE_LIMIT},
    }
    if cfg["enabled"]:
        status.update(host=cfg["host"], model=cfg["model"])
    return status


def check_rate(client: str) -> None:
    now = time.monotonic()
    with _RATE_LOCK:
        if len(_RATE) > 10_000:
            for ip in [ip for ip, hits in _RATE.items() if not hits or now - hits[-1] > RATE_WINDOW_SECONDS]:
                del _RATE[ip]
        hits = _RATE.setdefault(client, deque())
        while hits and now - hits[0] > RATE_WINDOW_SECONDS:
            hits.popleft()
        if len(hits) >= RATE_LIMIT:
            raise PlannerError(429, "Too many planning requests. Wait a minute or enter phrases manually.")
        hits.append(now)


def reset_rate_limits() -> None:
    with _RATE_LOCK:
        _RATE.clear()


def _call(cfg: dict[str, Any], goal: str, deadline: float) -> dict[str, list[str]]:
    body = json.dumps({
        "model": cfg["model"],
        "temperature": 0,
        "max_tokens": 400,
        "response_format": {"type": "json_object"},
        "messages": [
            {"role": "system", "content": SYSTEM_PROMPT},
            {"role": "user", "content": json.dumps({"goal": goal}, ensure_ascii=False)},
        ],
    }).encode("utf-8")
    headers = {"Content-Type": "application/json", "Accept": "application/json"}
    if cfg["key"]:
        headers["Authorization"] = f"Bearer {cfg['key']}"
    target = urlsplit(cfg["endpoint"])
    secure = target.scheme == "https"
    port = target.port or (443 if secure else 80)
    host = target.hostname
    pinned = resolve_pinned(host, port)
    connection_class = _PinnedHTTPSConnection if secure else _PinnedHTTPConnection
    connection = connection_class(host, port, pinned, TIMEOUT_SECONDS)
    # http.client neither follows redirects nor reads proxy environment variables.
    host_header = host if ":" not in host else f"[{host}]"
    if target.port:
        host_header += f":{target.port}"
    try:
        connection.request("POST", target.path, body=body, headers={**headers, "Host": host_header})
        response = connection.getresponse()
        if response.status != 200:
            raise PlannerError(502, "The AI service returned an error.")
        raw = b""
        while len(raw) <= MAX_RESPONSE_BYTES:
            if time.monotonic() > deadline:
                raise PlannerError(504, "The AI service timed out.")
            chunk = response.read(8192)
            if not chunk:
                break
            raw += chunk
    finally:
        connection.close()
    if len(raw) > MAX_RESPONSE_BYTES:
        raise PlannerError(502, "The AI service response was too large.")
    try:
        content = json.loads(raw)["choices"][0]["message"]["content"]
        if not isinstance(content, str) or len(content) > MAX_CONTENT_CHARS:
            raise ValueError
        return validate_plan(content.strip(), goal)
    except (ValueError, KeyError, IndexError, TypeError) as exc:
        raise PlannerError(502, "The AI proposal was not valid or not grounded in your goal.") from exc


def plan(goal: str) -> dict[str, list[str]]:
    cfg = config()
    if not cfg["enabled"]:
        raise PlannerError(404, "Server AI planning is not configured.")
    if not isinstance(goal, str) or not goal.strip() or len(goal) > GOAL_MAX_CHARS:
        raise PlannerError(422, f"Describe your goal in 1–{GOAL_MAX_CHARS} characters.")
    if not _SLOTS.acquire(blocking=False):
        raise PlannerError(503, "Server AI is busy. Try again or enter phrases manually.")
    deadline = time.monotonic() + TIMEOUT_SECONDS
    future = _POOL.submit(_call, cfg, goal.strip(), deadline)
    future.add_done_callback(lambda _f: _SLOTS.release())
    try:
        return future.result(timeout=TIMEOUT_SECONDS)
    except FutureTimeout as exc:
        raise PlannerError(504, "The AI service timed out.") from exc
    except PlannerError:
        raise
    except TimeoutError as exc:
        raise PlannerError(504, "The AI service timed out.") from exc
    except (OSError, http.client.HTTPException) as exc:
        raise PlannerError(502, "The AI service is unavailable.") from exc
