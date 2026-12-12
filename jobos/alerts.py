"""Zero-dependency HTTPS webhook alerts for fresh HOT job discoveries.

Supports Slack, Discord, Telegram Bot API, and generic JSON webhooks via
``GHOSTLESS_WEBHOOK_URL`` (or ``JOBOS_WEBHOOK_URL``). Refuses non-HTTPS and
loopback/cloud-metadata URLs to prevent SSRF.
"""

from __future__ import annotations

import json
import os
import urllib.error
import urllib.request
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlparse

_BLOCKED_HOSTS = frozenset({"localhost", "127.0.0.1", "0.0.0.0", "::1", "169.254.169.254"})


def validate_webhook_url(url: str) -> str:
    cleaned = url.strip()
    parsed = urlparse(cleaned)
    host = (parsed.hostname or "").lower()
    if parsed.scheme != "https" or not host:
        raise ValueError(f"Webhook URL must use https:// (got {url!r})")
    if host in _BLOCKED_HOSTS or host.endswith(".local"):
        raise ValueError(f"Webhook URL refuses loopback/metadata host {host!r}")
    return cleaned


@dataclass(frozen=True)
class AlertResult:
    sent: bool
    status_code: int | None = None
    error: str | None = None


def _build_payload(url: str, jobs: list[dict[str, Any]]) -> dict[str, Any]:
    host = (urlparse(url).hostname or "").lower()
    lines = [f"[Ghostless] {len(jobs)} fresh HOT opening(s) found directly on company ATS:"]
    for j in jobs[:8]:
        lines.append(
            f"- {j.get('company_name')} — {j.get('title')} ({j.get('location')}) [{j.get('fit_score')}] {j.get('url')}"
        )
    text = "\n".join(lines)

    if "discord.com" in host or "discordapp.com" in host:
        return {"content": text}
    if "hooks.slack.com" in host:
        return {"text": text}
    if "api.telegram.org" in host:
        chat_id = os.environ.get("GHOSTLESS_TELEGRAM_CHAT_ID", "").strip()
        payload: dict[str, Any] = {"text": text}
        if chat_id:
            payload["chat_id"] = chat_id
        return payload
    return {"source": "ghostless", "count": len(jobs), "jobs": jobs[:15], "text": text}


def send_hot_jobs_alert(
    jobs: list[dict[str, Any]],
    *,
    webhook_url: str | None = None,
    timeout: float = 4.0,
    opener: Any | None = None,
) -> AlertResult | None:
    """Dispatch a webhook notification for newly discovered fresh HOT jobs."""
    if not jobs:
        return None
    raw_url = (
        webhook_url or os.environ.get("GHOSTLESS_WEBHOOK_URL") or os.environ.get("JOBOS_WEBHOOK_URL") or ""
    ).strip()
    if not raw_url:
        return None
    url = validate_webhook_url(raw_url)
    body = json.dumps(_build_payload(url, jobs)).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=body,
        headers={"Content-Type": "application/json", "User-Agent": "Ghostless-Radar/0.1"},
        method="POST",
    )
    try:
        open_fn = opener if opener is not None else urllib.request.urlopen
        with open_fn(req, timeout=timeout) as resp:
            code = int(getattr(resp, "status", 200))
            return AlertResult(sent=200 <= code < 300, status_code=code)
    except urllib.error.HTTPError as exc:
        return AlertResult(sent=False, status_code=int(exc.code), error=f"HTTP {exc.code}")
    except Exception as exc:
        return AlertResult(sent=False, error=f"{type(exc).__name__}: {exc}")
