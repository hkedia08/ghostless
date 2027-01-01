"""Deployment-local configuration for optional Ghostless accounts.

Accounts are off unless ``SAAS_ENABLED=1`` *and* every required setting is present and valid.
Invalid settings disable accounts by default and block startup if the OIDC registration is pinned.
Only the names of problematic settings (never their values) are reported to the operator log.
"""

from __future__ import annotations

import ipaddress
import os
from dataclasses import dataclass, field
from urllib.parse import parse_qs, urlsplit

PRODUCT = "ghostless"

REQUIRED_VARS = (
    "SAAS_OIDC_ISSUER",
    "SAAS_OIDC_CLIENT_ID",
    "SAAS_OIDC_CLIENT_SECRET",
    "SAAS_PUBLIC_ORIGIN",
    "SAAS_DATABASE_URL",
)

_OIDC_PINS = (
    ("SAAS_EXPECTED_OIDC_ISSUER", "SAAS_OIDC_ISSUER"),
    ("SAAS_EXPECTED_OIDC_CLIENT_ID", "SAAS_OIDC_CLIENT_ID"),
)

# Browsers resolve *.localhost to loopback and treat it as a secure context, so Secure host-only
# cookies still work during local loopback development. Only this exact name is accepted over plain HTTP.
LOCAL_DEV_ORIGIN_HOSTS = ("ghostless.localhost",)


@dataclass(frozen=True)
class SaasConfig:
    issuer: str
    client_id: str
    client_secret: str = field(repr=False)
    public_origin: str
    database_url: str = field(repr=False)

    @property
    def redirect_uri(self) -> str:
        return self.public_origin + "/auth/callback"

    @property
    def secure_origin(self) -> bool:
        return self.public_origin.startswith("https://")

    @property
    def session_cookie(self) -> str:
        # __Host- pins the cookie to this exact host (no Domain, Path=/, Secure).
        return "__Host-ghostless_session" if self.secure_origin else "ghostless_session"

    @property
    def login_cookie(self) -> str:
        return "__Host-ghostless_login" if self.secure_origin else "ghostless_login"


def is_loopback_host(host: str | None) -> bool:
    if not host:
        return False
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def clean_url(value: str, *, allow_path: bool, dev_hosts: tuple[str, ...] = ()) -> str | None:
    """Return a normalized absolute URL, requiring HTTPS except for loopback development hosts."""
    if not value or any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in value) or "\\" in value:
        return None
    try:
        parts = urlsplit(value)
        _ = parts.port
    except ValueError:
        return None
    if parts.scheme not in ("https", "http") or not parts.hostname:
        return None
    if parts.scheme == "http" and not (is_loopback_host(parts.hostname) or parts.hostname in dev_hosts):
        return None
    if parts.username is not None or parts.password is not None or parts.query or parts.fragment:
        return None
    if "?" in value or "#" in value:
        return None
    path = parts.path.rstrip("/")
    if path and not allow_path:
        return None
    return f"{parts.scheme}://{parts.netloc}{path}"


def _valid_database_url(value: str) -> bool:
    lowered = value.lower()
    if lowered.startswith(("postgresql://", "postgres://")):
        try:
            parts = urlsplit(value)
            _ = parts.port
            options = parse_qs(parts.query, keep_blank_values=True)
        except ValueError:
            return False
        if not parts.hostname or parts.fragment:
            return False
        # libpq also accepts host overrides in the query. They must not turn a
        # loopback development URL into a plaintext connection to a remote host.
        hosts = [parts.hostname, *options.get("host", []), *options.get("hostaddr", [])]
        if "service" not in options and all(
            is_loopback_host(host) or (host.startswith("/") and "," not in host) for host in hosts
        ):
            return True
        modes = options.get("sslmode", [])
        return len(modes) == 1 and modes[0] in {"require", "verify-ca", "verify-full"}
    if lowered.startswith("sqlite:///"):
        path = value[len("sqlite:///"):]
        # A real file only: never an in-memory database that would silently lose accounts.
        return bool(path.strip()) and ":memory:" not in lowered and "mode=memory" not in lowered
    return False


def oidc_pinned() -> bool:
    return any(pin in os.environ for pin, _ in _OIDC_PINS)


def load() -> tuple[SaasConfig | None, list[str]]:
    """Return (config, problems). ``config`` is None unless accounts are fully and validly configured."""
    if os.environ.get("SAAS_ENABLED", "").strip() != "1":
        return None, ["SAAS_ENABLED must be 1"] if oidc_pinned() else []
    if os.environ.get("JOBOS_DEMO") == "1" and os.environ.get("JOBOS_LIVE_INDEX") != "1":
        return None, ["accounts are unavailable in demo sandbox mode"]
    values = {name: os.environ.get(name, "").strip() for name in REQUIRED_VARS}
    problems = [f"{name} is missing" for name, value in values.items() if not value]
    if oidc_pinned():
        for pin, name in _OIDC_PINS:
            # Legacy parsing trims whitespace. Pins must match both the raw and effective registration.
            expected = os.getenv(pin)
            if not expected or expected != os.getenv(name) or expected != values[name]:
                problems.append(f"{pin} must be set and match {name} exactly")
    if values["SAAS_OIDC_ISSUER"] and not clean_url(values["SAAS_OIDC_ISSUER"], allow_path=True):
        problems.append("SAAS_OIDC_ISSUER must be an HTTPS URL (HTTP only for loopback) without query or fragment")
    origin = (
        clean_url(values["SAAS_PUBLIC_ORIGIN"], allow_path=False, dev_hosts=LOCAL_DEV_ORIGIN_HOSTS)
        if values["SAAS_PUBLIC_ORIGIN"] else None
    )
    if values["SAAS_PUBLIC_ORIGIN"] and not origin:
        problems.append("SAAS_PUBLIC_ORIGIN must be an HTTPS origin (HTTP only for loopback) without a path")
    if values["SAAS_DATABASE_URL"] and not _valid_database_url(values["SAAS_DATABASE_URL"]):
        problems.append("SAAS_DATABASE_URL must be postgresql://… or a sqlite:///file path (no in-memory database); "
                        "remote PostgreSQL requires sslmode=require, verify-ca or verify-full")
    if len(values["SAAS_OIDC_CLIENT_ID"]) > 256:
        problems.append("SAAS_OIDC_CLIENT_ID is too long")
    if problems:
        return None, problems
    return SaasConfig(
        # The issuer is kept verbatim: discovery and ID tokens must name exactly this string.
        issuer=values["SAAS_OIDC_ISSUER"],
        client_id=values["SAAS_OIDC_CLIENT_ID"],
        client_secret=values["SAAS_OIDC_CLIENT_SECRET"],
        public_origin=origin or "",
        database_url=values["SAAS_DATABASE_URL"],
    ), []
