"""OAuth 2.1 Dynamic-Client-Registration proxy.

Cloudflare Access SaaS OIDC apps don't expose an RFC 7591 registration
endpoint, so MCP clients that require Dynamic Client Registration
(claude.ai Custom Connectors, Claude Desktop) can't self-register and
fail with "authorization failed" without even opening the OAuth browser.

This module lets the MCP server *look like* an OAuth 2.1 AS to the client:

* We advertise ourselves as the AS in the protected-resource metadata.
* We serve `.well-known/oauth-authorization-server` (RFC 8414) that
  composes CF's authorize/token/JWKS endpoints with our own `/register`
  endpoint (so DCR is "supported").
* We serve `.well-known/openid-configuration` too — some clients hit
  that URL by default.
* `POST /register` returns the pre-configured Client ID
  (`MCP_OAUTH_CLIENT_ID`) as a public client (`token_endpoint_auth_method:
  none`), whatever the client asked for. Both Claude and Cloudflare end up
  talking about the same static SaaS OIDC app.
* `POST /token` is the token endpoint we advertise. It takes the code
  exchange (PKCE required) or a refresh, adds the Client Secret
  (`MCP_OAUTH_CLIENT_SECRET`) and forwards it to CF's token endpoint. The
  secret never leaves the server: `/register` is public, so handing it out
  there would give it to anyone who asked.

The user still logs in through CF Access (Google, GitHub, OTP …) at CF's
authorization endpoint; the JWT that comes back is signed by CF and
validated against CF's JWKS.
"""
from __future__ import annotations

import base64
import json
import logging
import os
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

import anyio

log = logging.getLogger("cpanel_mail_mcp.oauth_proxy")

_MAX_BODY = 64 * 1024
_GRANTS = ("authorization_code", "refresh_token")


async def _read_body(receive, limit: int = _MAX_BODY) -> bytes | None:
    """The request body, or None once it passes `limit` bytes."""
    body = b""
    while True:
        msg = await receive()
        body += msg.get("body", b"")
        if len(body) > limit:
            return None
        if not msg.get("more_body", False):
            return body


async def _respond(send, status: int, body: bytes, content_type: bytes = b"application/json") -> None:
    await send({
        "type": "http.response.start",
        "status": status,
        "headers": [
            (b"content-type", content_type),
            (b"cache-control", b"no-store"),
            (b"pragma", b"no-cache"),
        ],
    })
    await send({"type": "http.response.body", "body": body})


async def _oauth_error(send, status: int, error: str, description: str) -> None:
    await _respond(send, status, json.dumps({"error": error, "error_description": description}).encode())


def _basic_client_id(headers: dict[bytes, bytes]) -> str | None:
    """Client ID from an `Authorization: Basic` header (RFC 6749 §2.3.1)."""
    auth = headers.get(b"authorization", b"").decode("latin-1")
    if not auth[:6].lower() == "basic ":
        return None
    try:
        user = base64.b64decode(auth[6:].strip(), validate=True).decode().split(":", 1)[0]
    except (ValueError, UnicodeDecodeError):
        return None
    return urllib.parse.unquote_plus(user)


class OAuthProxy:
    def __init__(
        self,
        *,
        resource_url: str,
        upstream_issuer: str,
        client_id: str,
        client_secret: str,
    ) -> None:
        self.resource_url = resource_url.rstrip("/")
        self.upstream_issuer = upstream_issuer.rstrip("/")
        self.client_id = client_id
        self.client_secret = client_secret
        self._upstream_cfg: dict[str, Any] | None = None
        self._upstream_fetched_at: float = 0.0
        self._composed_cache: bytes | None = None

    def _fetch_upstream(self) -> dict[str, Any]:
        now = time.monotonic()
        if self._upstream_cfg and now - self._upstream_fetched_at < 3600:
            return self._upstream_cfg
        url = f"{self.upstream_issuer}/.well-known/openid-configuration"
        try:
            with urllib.request.urlopen(url, timeout=10) as r:
                data = json.load(r)
        except (urllib.error.URLError, ValueError) as e:
            log.error("OAuth proxy: cannot fetch upstream config at %s: %s", url, e)
            raise
        self._upstream_cfg = data
        self._upstream_fetched_at = now
        self._composed_cache = None  # invalidate composed metadata cache
        return data

    def composed_metadata(self) -> bytes:
        """Return the AS metadata JSON we advertise to MCP clients.

        `issuer` is this server: the protected-resource metadata names it
        as the authorization server, and RFC 8414 §3.3 requires the metadata
        found there to carry that same identifier (the MCP SDK refuses
        anything else with "issuer mismatch"). The access tokens are still
        CF's JWTs with CF's `iss`; clients treat them as opaque, and this
        server checks that `iss` itself (`cf_access`).
        `registration_endpoint` and `token_endpoint` point to us: DCR
        clients register as public clients, and the code exchange goes
        through us so that we, not the client, add the client secret.
        """
        if self._composed_cache is not None:
            return self._composed_cache
        u = self._fetch_upstream()
        meta = {
            "issuer": self.resource_url,
            "authorization_endpoint": u.get("authorization_endpoint"),
            "token_endpoint": f"{self.resource_url}/token",
            "jwks_uri": u.get("jwks_uri"),
            "userinfo_endpoint": u.get("userinfo_endpoint"),
            "registration_endpoint": f"{self.resource_url}/register",
            "scopes_supported": u.get("scopes_supported", ["openid", "email", "profile"]),
            "grant_types_supported": list(_GRANTS),
            "response_types_supported": u.get("response_types_supported", ["code"]),
            "response_modes_supported": u.get("response_modes_supported", ["query", "fragment"]),
            "token_endpoint_auth_methods_supported": ["none"],
            "id_token_signing_alg_values_supported": u.get(
                "id_token_signing_alg_values_supported", ["RS256"]
            ),
            "subject_types_supported": u.get("subject_types_supported", ["public"]),
            "code_challenge_methods_supported": ["S256"],
        }
        self._composed_cache = json.dumps(meta).encode()
        return self._composed_cache

    async def handle_register(self, scope, receive, send) -> None:
        """RFC 7591 Dynamic Client Registration — the static client ID, as
        a public client. The secret stays here; `/token` adds it."""
        body = await _read_body(receive)
        if body is None:
            await _oauth_error(send, 413, "invalid_client_metadata", "request body too large")
            return
        try:
            req = json.loads(body) if body else {}
            if not isinstance(req, dict):
                req = {}
        except json.JSONDecodeError:
            req = {}

        # Echo back what the client asked for, minus any secret; overlay ours.
        response = {
            **{k: v for k, v in req.items() if not k.startswith("client_secret")},
            "client_id": self.client_id,
            "client_id_issued_at": int(time.time()),
            "token_endpoint_auth_method": "none",
            "grant_types": list(_GRANTS),
            "response_types": ["code"],
        }
        log.info(
            "DCR: returning static client_id=%s… for redirect_uris=%s",
            self.client_id[:10],
            req.get("redirect_uris"),
        )
        await _respond(send, 201, json.dumps(response).encode())

    async def handle_token(self, scope, receive, send) -> None:
        """RFC 6749 token endpoint: check the request, add the client secret,
        forward it to CF and relay CF's answer."""
        headers = {k.lower(): v for k, v in scope.get("headers", [])}
        ctype = headers.get(b"content-type", b"").split(b";")[0].strip().lower()
        if ctype != b"application/x-www-form-urlencoded":
            await _oauth_error(send, 400, "invalid_request",
                               "use Content-Type: application/x-www-form-urlencoded")
            return
        body = await _read_body(receive)
        if body is None:
            await _oauth_error(send, 413, "invalid_request", "request body too large")
            return
        form = urllib.parse.parse_qs(body.decode("utf-8", "replace"), keep_blank_values=True)
        if any(len(v) > 1 for v in form.values()):
            await _oauth_error(send, 400, "invalid_request", "a parameter is repeated")
            return
        params = {k: v[0] for k, v in form.items()}

        grant = params.get("grant_type")
        if grant not in _GRANTS:
            await _oauth_error(send, 400, "unsupported_grant_type",
                               "only authorization_code and refresh_token are supported")
            return
        if grant == "authorization_code" and not params.get("code_verifier"):
            await _oauth_error(send, 400, "invalid_request", "PKCE is required: send code_verifier")
            return
        for cid in (params.get("client_id"), _basic_client_id(headers)):
            if cid and cid != self.client_id:
                await _oauth_error(send, 401, "invalid_client", "unknown client_id")
                return

        params.pop("client_secret", None)  # whatever the client sent, CF gets ours
        params["client_id"] = self.client_id
        try:
            status, content_type, out = await anyio.to_thread.run_sync(self._forward_token, params)
        except (urllib.error.URLError, OSError, ValueError) as e:
            log.error("OAuth proxy: token request to upstream failed: %s", e)
            await _oauth_error(send, 502, "temporarily_unavailable",
                               "the authorization server could not be reached")
            return
        await _respond(send, status, out, content_type)

    def _forward_token(self, params: dict[str, str]) -> tuple[int, bytes, bytes]:
        u = self._fetch_upstream()
        endpoint = u.get("token_endpoint")
        if not endpoint:
            raise ValueError("upstream metadata has no token_endpoint")
        methods = u.get("token_endpoint_auth_methods_supported") or ["client_secret_basic"]
        req_headers = {"Content-Type": "application/x-www-form-urlencoded",
                       "Accept": "application/json"}
        if "client_secret_basic" in methods:
            cred = ":".join(urllib.parse.quote_plus(x) for x in (self.client_id, self.client_secret))
            req_headers["Authorization"] = "Basic " + base64.b64encode(cred.encode()).decode()
        else:
            params = {**params, "client_secret": self.client_secret}
        req = urllib.request.Request(endpoint, data=urllib.parse.urlencode(params).encode(),
                                     headers=req_headers, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=15) as r:
                return r.status, r.headers.get("Content-Type", "application/json").encode(), r.read()
        except urllib.error.HTTPError as e:  # CF's own OAuth error: relay it
            return e.code, (e.headers.get("Content-Type") or "application/json").encode(), e.read()


def from_env(resource_url: str) -> OAuthProxy | None:
    """Enable the proxy iff the three MCP_OAUTH_* vars are set."""
    upstream = os.environ.get("MCP_OAUTH_UPSTREAM_ISSUER", "").strip()
    cid = os.environ.get("MCP_OAUTH_CLIENT_ID", "").strip()
    sec = os.environ.get("MCP_OAUTH_CLIENT_SECRET", "").strip()
    if not (upstream and cid and sec):
        return None
    if not resource_url:
        log.warning("OAuth proxy enabled but MCP_RESOURCE_URL is empty — proxy skipped")
        return None
    return OAuthProxy(
        resource_url=resource_url,
        upstream_issuer=upstream,
        client_id=cid,
        client_secret=sec,
    )
