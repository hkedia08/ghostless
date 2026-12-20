"""A tiny, isolated OpenID Connect provider for local account tests and manual runs.

It is test infrastructure only: it runs on 127.0.0.1, signs ID tokens with a throwaway RSA key,
enforces exact redirect URIs, one-use codes, client secrets and PKCE S256, and exposes fault
knobs (``tamper``) so tests can prove the relying party rejects bad tokens. Never deploy it.

Manual use:  python tests/oidc_test_provider.py --port 9400 --client ghostless:dev-secret:http://localhost:8765/auth/callback
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import html
import json
import secrets
import socket
import threading
import time
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import parse_qsl, unquote, urlencode

import jwt
import uvicorn
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse


@dataclass
class ProviderState:
    issuer: str = ""
    clients: dict[str, dict[str, Any]] = field(default_factory=dict)
    tickets: dict[str, dict[str, Any]] = field(default_factory=dict)
    codes: dict[str, dict[str, Any]] = field(default_factory=dict)
    tamper: set[str] = field(default_factory=set)
    token_requests: int = 0
    key: Any = None
    kid: str = "test-key-1"

    def __post_init__(self):
        self.key = rsa.generate_private_key(public_exponent=65537, key_size=2048)

    def register(self, client_id: str, secret: str, redirect_uri: str) -> None:
        self.clients[client_id] = {"secret": secret, "redirect_uris": {redirect_uri}}


async def _form(request: Request) -> dict[str, str]:
    return dict(parse_qsl((await request.body()).decode("utf-8"), keep_blank_values=True))


def build_app(state: ProviderState) -> FastAPI:
    app = FastAPI()

    @app.get("/.well-known/openid-configuration")
    def discovery():
        issuer = state.issuer + ("-other" if "discovery_issuer" in state.tamper else "")
        return {
            "issuer": issuer,
            "authorization_endpoint": state.issuer + "/authorize",
            "token_endpoint": state.issuer + "/token",
            "jwks_uri": state.issuer + "/jwks",
            "response_types_supported": ["code"],
            "subject_types_supported": ["public"],
            "id_token_signing_alg_values_supported": ["RS256"],
            "code_challenge_methods_supported": ["S256"],
            "token_endpoint_auth_methods_supported": ["client_secret_basic", "client_secret_post"],
            "scopes_supported": ["openid", "email"],
        }

    @app.get("/jwks")
    def jwks():
        public = json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(state.key.public_key()))
        public.update(kid=state.kid, use="sig", alg="RS256")
        return {"keys": [public]}

    @app.get("/authorize")
    def authorize(request: Request):
        q = request.query_params
        client = state.clients.get(q.get("client_id", ""))
        if not client or q.get("redirect_uri") not in client["redirect_uris"]:
            return HTMLResponse("<h1>Unknown client or redirect URI</h1>", status_code=400)
        if q.get("response_type") != "code" or "openid" not in q.get("scope", "").split():
            return HTMLResponse("<h1>Bad request</h1>", status_code=400)
        if q.get("code_challenge_method") != "S256" or not q.get("code_challenge") or not q.get("nonce"):
            return HTMLResponse("<h1>PKCE S256 and nonce are required</h1>", status_code=400)
        ticket = secrets.token_urlsafe(16)
        state.tickets[ticket] = dict(q)
        return HTMLResponse(f"""<!doctype html><html lang="en"><head><title>Test identity provider</title></head>
<body><main><h1>Test identity provider</h1>
<p>Isolated local provider for Ghostless tests. Choose a test identity.</p>
<form method="post" action="/approve">
<input type="hidden" name="ticket" value="{html.escape(ticket)}">
<label>Test user ID <input name="sub" value="test-user" autocomplete="off"></label>
<button type="submit" name="decision" value="allow">Continue</button>
<button type="submit" name="decision" value="deny">Cancel</button>
</form></main></body></html>""")

    @app.post("/approve")
    async def approve(request: Request):
        form = await _form(request)
        ticket, sub, decision = form.get("ticket", ""), form.get("sub", ""), form.get("decision", "allow")
        params = state.tickets.pop(ticket, None)
        if not params:
            return HTMLResponse("<h1>Unknown ticket</h1>", status_code=400)
        if decision != "allow":
            query = {"error": "access_denied", "state": params.get("state", "")}
            return RedirectResponse(params["redirect_uri"] + "?" + urlencode(query), status_code=303)
        code = secrets.token_urlsafe(24)
        state.codes[code] = {**params, "sub": sub, "expires": time.time() + 60}
        return RedirectResponse(
            params["redirect_uri"] + "?" + urlencode({"code": code, "state": params.get("state", "")}), status_code=303
        )

    @app.post("/token")
    async def token(request: Request):
        state.token_requests += 1
        form = await _form(request)
        client_id, secret = form.get("client_id"), form.get("client_secret")
        auth = request.headers.get("authorization", "")
        if auth.startswith("Basic "):
            decoded = base64.b64decode(auth[6:]).decode()
            client_id, secret = (unquote(part) for part in decoded.split(":", 1))
        client = state.clients.get(client_id or "")
        if not client or not secrets.compare_digest(client["secret"], secret or ""):
            return JSONResponse({"error": "invalid_client"}, status_code=401)
        grant = state.codes.pop(form.get("code", ""), None)
        if (
            form.get("grant_type") != "authorization_code" or not grant or grant["expires"] < time.time()
            or grant["client_id"] != client_id or grant["redirect_uri"] != form.get("redirect_uri")
        ):
            return JSONResponse({"error": "invalid_grant"}, status_code=400)
        verifier = form.get("code_verifier", "")
        challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
        if not verifier or challenge != grant["code_challenge"]:
            return JSONResponse({"error": "invalid_grant", "error_description": "PKCE"}, status_code=400)
        now = int(time.time())
        claims = {
            "iss": state.issuer + ("-evil" if "iss" in state.tamper else ""),
            "aud": "someone-else" if "aud" in state.tamper else client_id,
            "sub": grant["sub"],
            "nonce": "wrong-nonce" if "nonce" in state.tamper else grant["nonce"],
            "iat": now,
            "exp": now - 600 if "expired" in state.tamper else now + 300,
        }
        if "email" in state.tamper:
            claims.update(email="first@example.test", email_verified="verified" in state.tamper)
        if "azp" in state.tamper:
            claims["azp"] = "different-client"
        if "signature" in state.tamper:
            other = rsa.generate_private_key(public_exponent=65537, key_size=2048)
            id_token = jwt.encode(claims, other, algorithm="RS256", headers={"kid": state.kid})
        elif "hs256" in state.tamper:
            id_token = jwt.encode(claims, client["secret"].ljust(32, "x"), algorithm="HS256", headers={"kid": state.kid})
        else:
            id_token = jwt.encode(claims, state.key, algorithm="RS256", headers={"kid": state.kid})
        return {"access_token": secrets.token_urlsafe(16), "token_type": "Bearer", "expires_in": 300, "id_token": id_token}

    return app


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


class RunningProvider:
    """Run the provider on 127.0.0.1 in a background thread (used by tests)."""

    def __init__(self, port: int | None = None, host: str = "127.0.0.1"):
        self.port = port or free_port()
        self.state = ProviderState(issuer=f"http://{host}:{self.port}")
        config = uvicorn.Config(build_app(self.state), host="127.0.0.1", port=self.port, log_level="warning")
        self.server = uvicorn.Server(config)
        self.thread = threading.Thread(target=self.server.run, daemon=True)

    def __enter__(self) -> RunningProvider:
        self.thread.start()
        deadline = time.time() + 10
        while not self.server.started:
            if time.time() > deadline:
                raise RuntimeError("test identity provider did not start")
            time.sleep(0.02)
        return self

    def __exit__(self, *exc) -> None:
        self.server.should_exit = True
        self.thread.join(timeout=10)


def main() -> None:
    parser = argparse.ArgumentParser(description="Isolated local OpenID Connect provider for Ghostless testing")
    parser.add_argument("--port", type=int, default=9400)
    parser.add_argument("--host-name", default="127.0.0.1", help="Host name used in the issuer URL")
    parser.add_argument("--client", action="append", default=[], help="client_id:secret:redirect_uri (repeatable)")
    args = parser.parse_args()
    state = ProviderState(issuer=f"http://{args.host_name}:{args.port}")
    for spec in args.client:
        client_id, secret, redirect = spec.split(":", 2)
        state.register(client_id, secret, redirect)
    print(f"Test OIDC issuer: {state.issuer}  (clients: {', '.join(state.clients) or 'none'})")
    uvicorn.run(build_app(state), host="127.0.0.1", port=args.port, log_level="warning")


if __name__ == "__main__":
    main()
