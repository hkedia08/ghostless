"""Request trust boundaries shared by the guest and Workspace routes."""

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

script_nonce: ContextVar[str] = ContextVar("script_nonce", default="")
STATIC_DIR = Path(__file__).with_name("ui") / "static"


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
