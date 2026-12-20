"""OpenID Connect relying party: discovery, authorization code + PKCE, and ID-token verification.

Protocol work is delegated to maintained libraries: Authlib builds the authorization request
(S256 PKCE) and performs the token exchange; PyJWT verifies the ID token signature and the
issuer, audience, expiry and issued-at claims. This module only wires them together and adds
the OIDC checks those libraries leave to the caller (discovery issuer equality, nonce, azp).
Errors are deliberately generic so no token, code or claim reaches logs or the browser.
"""

from __future__ import annotations

import asyncio
import hmac
import time
from typing import Any
from urllib.parse import urlsplit

import jwt
from authlib.integrations.httpx_client import AsyncOAuth2Client

from .config import SaasConfig, is_loopback_host

ASYMMETRIC_ALGS = {"RS256", "RS384", "RS512", "PS256", "PS384", "PS512", "ES256", "ES384", "ES512", "EdDSA"}
METADATA_TTL = 3600.0
JWKS_TTL = 3600.0
JWKS_MIN_REFRESH = 30.0
HTTP_TIMEOUT = 10.0
CLOCK_LEEWAY = 60


class OidcError(Exception):
    """A sign-in step failed. The message is safe to log; it never contains secrets or tokens."""


class Provider:
    def __init__(self, config: SaasConfig):
        self.config = config
        self._metadata: dict[str, Any] | None = None
        self._metadata_at = 0.0
        self._jwks: dict[str, Any] | None = None
        self._jwks_at = 0.0
        self._lock = asyncio.Lock()

    def _client(self, **kwargs) -> AsyncOAuth2Client:
        return AsyncOAuth2Client(
            client_id=self.config.client_id,
            client_secret=self.config.client_secret,
            scope="openid email",
            redirect_uri=self.config.redirect_uri,
            code_challenge_method="S256",
            timeout=HTTP_TIMEOUT,
            follow_redirects=False,
            trust_env=False,
            **kwargs,
        )

    def _endpoint_ok(self, url: Any) -> bool:
        if not isinstance(url, str):
            return False
        try:
            parts = urlsplit(url)
        except ValueError:
            return False
        if parts.scheme == "https" and parts.hostname:
            return True
        issuer_host = urlsplit(self.config.issuer).hostname
        # Plain HTTP is only for a loopback development provider whose issuer is also loopback.
        return parts.scheme == "http" and is_loopback_host(parts.hostname) and is_loopback_host(issuer_host)

    async def _get_json(self, url: str) -> dict[str, Any]:
        try:
            async with self._client() as client:
                response = await client.request(
                    "GET", url, headers={"Accept": "application/json"}, withhold_token=True,
                )
        except Exception as exc:
            raise OidcError("identity provider unreachable") from exc
        if response.status_code != 200:
            raise OidcError(f"identity provider returned HTTP {response.status_code}")
        try:
            data = response.json()
        except ValueError as exc:
            raise OidcError("identity provider returned invalid JSON") from exc
        if not isinstance(data, dict):
            raise OidcError("identity provider returned invalid JSON")
        return data

    async def metadata(self) -> dict[str, Any]:
        async with self._lock:
            if self._metadata and time.monotonic() - self._metadata_at < METADATA_TTL:
                return self._metadata
            data = await self._get_json(self.config.issuer.rstrip("/") + "/.well-known/openid-configuration")
            if data.get("issuer") != self.config.issuer:
                raise OidcError("discovery issuer does not match SAAS_OIDC_ISSUER")
            for key in ("authorization_endpoint", "token_endpoint", "jwks_uri"):
                if not self._endpoint_ok(data.get(key)):
                    raise OidcError(f"discovery {key} is missing or not HTTPS")
            if "code" not in (data.get("response_types_supported") or ["code"]):
                raise OidcError("provider does not support the authorization code flow")
            methods = data.get("code_challenge_methods_supported")
            if methods is not None and "S256" not in methods:
                raise OidcError("provider does not support PKCE S256")
            self._metadata, self._metadata_at = data, time.monotonic()
            return data

    def _token_auth_method(self, metadata: dict[str, Any]) -> str:
        supported = metadata.get("token_endpoint_auth_methods_supported") or ["client_secret_basic"]
        if "client_secret_basic" in supported:
            return "client_secret_basic"
        if "client_secret_post" in supported:
            return "client_secret_post"
        raise OidcError("provider supports no client secret authentication method")

    async def authorization_url(self, *, state: str, nonce: str, code_verifier: str) -> str:
        metadata = await self.metadata()
        async with self._client() as client:
            url, _ = client.create_authorization_url(
                metadata["authorization_endpoint"], state=state, code_verifier=code_verifier, nonce=nonce,
            )
        return url

    async def _signing_keys(self, *, force: bool) -> dict[str, Any]:
        metadata = await self.metadata()
        async with self._lock:
            age = time.monotonic() - self._jwks_at
            if self._jwks and (age < JWKS_TTL and not force or age < JWKS_MIN_REFRESH):
                return self._jwks
        data = await self._get_json(metadata["jwks_uri"])
        if not isinstance(data.get("keys"), list):
            raise OidcError("provider JWKS is invalid")
        async with self._lock:
            self._jwks, self._jwks_at = data, time.monotonic()
        return data

    async def _key_for(self, kid: str | None, alg: str):
        for force in (False, True):
            jwks = await self._signing_keys(force=force)
            candidates = [
                k for k in jwks["keys"]
                if isinstance(k, dict) and (kid is None or k.get("kid") == kid)
                and k.get("use", "sig") == "sig" and k.get("alg", alg) == alg
            ]
            if kid is None and len(candidates) == 1 or kid is not None and candidates:
                try:
                    return jwt.PyJWK(candidates[0], algorithm=alg)
                except jwt.PyJWTError as exc:
                    raise OidcError("ID token signing key is unusable") from exc
        raise OidcError("ID token signing key not found")

    async def exchange_code(self, *, code: str, code_verifier: str, nonce: str) -> dict[str, Any]:
        """Redeem the one-time code with PKCE, then return verified ID-token claims."""
        metadata = await self.metadata()
        try:
            async with self._client(token_endpoint_auth_method=self._token_auth_method(metadata)) as client:
                token = await client.fetch_token(
                    metadata["token_endpoint"], grant_type="authorization_code", code=code,
                    code_verifier=code_verifier,
                )
        except OidcError:
            raise
        except Exception as exc:
            raise OidcError("token exchange failed") from exc
        id_token = token.get("id_token") if isinstance(token, dict) else None
        if not isinstance(id_token, str) or not id_token:
            raise OidcError("token response has no ID token")
        return await self.verify_id_token(id_token, nonce=nonce, metadata=metadata)

    async def verify_id_token(self, id_token: str, *, nonce: str, metadata: dict[str, Any]) -> dict[str, Any]:
        try:
            header = jwt.get_unverified_header(id_token)
        except jwt.PyJWTError as exc:
            raise OidcError("ID token is malformed") from exc
        advertised = set(metadata.get("id_token_signing_alg_values_supported") or ["RS256"])
        allowed = advertised & ASYMMETRIC_ALGS
        alg = header.get("alg")
        if alg not in allowed:
            raise OidcError("ID token algorithm is not allowed")
        key = await self._key_for(header.get("kid"), alg)
        try:
            claims = jwt.decode(
                id_token, key=key.key, algorithms=[alg], audience=self.config.client_id,
                issuer=self.config.issuer, leeway=CLOCK_LEEWAY,
                options={"require": ["exp", "iat", "iss", "aud", "sub"]},
            )
        except jwt.PyJWTError as exc:
            raise OidcError("ID token verification failed") from exc
        token_nonce = claims.get("nonce")
        if not isinstance(token_nonce, str) or not hmac.compare_digest(token_nonce.encode(), nonce.encode()):
            raise OidcError("ID token nonce mismatch")
        audience = claims.get("aud")
        multiple_audiences = isinstance(audience, list) and len(audience) > 1
        if ("azp" in claims or multiple_audiences) and claims.get("azp") != self.config.client_id:
            raise OidcError("ID token authorized party mismatch")
        subject = claims.get("sub")
        if not isinstance(subject, str) or not subject or len(subject) > 255:
            raise OidcError("ID token subject is invalid")
        return claims
