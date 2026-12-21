"""Request trust boundaries shared by the guest and Workspace routes."""

import asyncio
import hashlib
import ipaddress
import os
import re
import secrets
from contextvars import ContextVar
from functools import lru_cache
from pathlib import Path
from urllib.parse import urlsplit

from fastapi import HTTPException, Request
import httpx

from . import scout_ai
from .ghost_xray import ALLOWED_ATS_HOSTS, validate_ats_url

script_nonce: ContextVar[str] = ContextVar("script_nonce", default="")
STATIC_DIR = Path(__file__).with_name("ui") / "static"
MAX_PROBE_BYTES = 512 * 1024


def career_host(url: str) -> str:
    """Only unambiguous DNS names on the standard HTTPS port are career destinations."""
    try:
        parts = urlsplit(url)
        host = parts.hostname or ""
        if (parts.scheme != "https" or parts.netloc.lower() not in {host, host + ":443"}
                or not re.fullmatch(r"(?:[a-zA-Z0-9][a-zA-Z0-9-]{0,62}\.)+[a-zA-Z]{2,63}", host)
                or host.endswith(".localhost") or re.search(r"[\s\\\x00-\x1f\x7f]", url)):
            return ""
        return host
    except ValueError:
        return ""


async def public_address(host: str) -> str:
    pinned = await asyncio.to_thread(scout_ai.resolve_pinned, host, 443)
    for _, sockaddr in pinned:
        address = ipaddress.ip_address(sockaddr[0])
        if isinstance(address, ipaddress.IPv6Address) and address.ipv4_mapped:
            address = address.ipv4_mapped
        if not address.is_global or address.is_multicast:
            raise ValueError("Non-public career destination")
    return str(pinned[0][1][0])


async def safe_pinned_request(url: str) -> bytes:
    """Fetch only a constructed public ATS endpoint, never a submitted career page."""
    host = career_host(validate_ats_url(url))
    if host not in ALLOWED_ATS_HOSTS:
        raise ValueError("Unsupported provider")
    async with asyncio.timeout(4):
        target = httpx.URL(url).copy_with(host=await public_address(host))
        async with httpx.AsyncClient(trust_env=False, follow_redirects=False, timeout=4) as client:
            async with client.stream("GET", target, headers={"Host": host, "Connection": "close",
                                     "Accept-Encoding": "identity", "Accept": "application/json"},
                                     extensions={"sni_hostname": host}) as response:
                response.raise_for_status()
                if (response.status_code != 200 or response.headers.get("content-encoding", "identity") != "identity"
                        or int(response.headers.get("content-length", "0")) > MAX_PROBE_BYTES):
                    raise ValueError("Incomplete or oversized board")
                body = bytearray()
                async for chunk in response.aiter_bytes(chunk_size=16384):
                    if len(body) + len(chunk) > MAX_PROBE_BYTES:
                        raise ValueError("Oversized board")
                    body.extend(chunk)
                return bytes(body)


@lru_cache(maxsize=1)
def asset_version() -> str:
    digest = hashlib.sha256()
    for path in sorted(STATIC_DIR.glob("*/*")):
        if path.suffix in {".css", ".js"}:
            digest.update(path.name.encode())
            digest.update(path.read_bytes())
    return digest.hexdigest()[:16]


def trusted_scripts(template: str) -> str:
    """Apply only to trusted template source, before interpolating listing or request data."""
    source = template.replace("{{assets}}", asset_version())
    return re.sub(r"<script(?=[\s>])", f'<script nonce="{script_nonce.get()}"', source)


def client_ip(request: Request) -> str:
    secret = os.getenv("GHOSTLESS_PROXY_SECRET")
    if secret:
        supplied = request.headers.getlist("x-ghostless-proxy-secret")
        if len(supplied) != 1 or not secrets.compare_digest(supplied[0].encode(), secret.encode()):
            raise HTTPException(403, "Untrusted proxy.")
    peer = request.client.host if request.client else "unknown"
    # Uvicorn proxy processing is off. The immediate peer counts as the first trusted hop.
    default = "1" if os.getenv("CONTAINER_APP_NAME") or os.getenv("CONTAINER_APP_ENV_DNS_SUFFIX") or secret else "0"
    hops = os.getenv("TRUSTED_PROXY_HOPS", default)
    if not hops.isdecimal() or len(hops) > 2 or int(hops) > 16:
        raise HTTPException(503, "Invalid proxy configuration.")
    count = int(hops)
    if not count:
        return peer
    chain = ",".join(request.headers.getlist("x-forwarded-for")).split(",")
    if len(chain) < count:
        return peer
    try:
        address = ipaddress.ip_address(chain[-count].strip())
    except ValueError:
        return peer
    if isinstance(address, ipaddress.IPv6Address):
        if address.scope_id:
            return peer
        address = address.ipv4_mapped or address
    return str(address)


def require_origin(request: Request, configured: str = "") -> None:
    from .seo import _public_base_url

    public = urlsplit(_public_base_url())
    allowed = {f"{public.scheme}://{public.netloc}"}
    if configured:
        allowed.add(configured)
    if not configured and not os.getenv("PUBLIC_BASE_URL") and not os.getenv("SAAS_PUBLIC_ORIGIN"):
        if request.url.hostname in {"localhost", "127.0.0.1", "::1"}:
            allowed.add(f"{request.url.scheme}://{request.url.netloc}")
    origins = request.headers.getlist("origin")
    if len(origins) != 1 or origins[0] not in allowed:
        raise HTTPException(403, "Submit this request from Ghostless.")
