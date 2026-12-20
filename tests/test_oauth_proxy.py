"""OAuth proxy: /register hands out no secret; /token adds it on the way to CF."""
import asyncio
import base64
import io
import json
import urllib.error
import urllib.parse

import pytest

from cpanel_mail_mcp import oauth_proxy, server

SECRET = "cf-secret-do-not-leak"
UPSTREAM = {
    "issuer": "https://team.cloudflareaccess.com/cdn-cgi/access/sso/oidc/app",
    "authorization_endpoint": "https://team.cloudflareaccess.com/authorization",
    "token_endpoint": "https://team.cloudflareaccess.com/token",
    "jwks_uri": "https://team.cloudflareaccess.com/jwks",
    "token_endpoint_auth_methods_supported": ["client_secret_basic", "client_secret_post"],
}


class _Resp:
    def __init__(self, status: int, body: dict) -> None:
        self.status = status
        self.headers = {"Content-Type": "application/json"}
        self._body = json.dumps(body).encode()

    def read(self) -> bytes:
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


@pytest.fixture
def proxy(monkeypatch):
    p = oauth_proxy.OAuthProxy(resource_url="https://mcp.example.com/",
                               upstream_issuer=UPSTREAM["issuer"],
                               client_id="cid-123", client_secret=SECRET)
    monkeypatch.setattr(p, "_fetch_upstream", lambda: UPSTREAM)
    return p


@pytest.fixture
def upstream(monkeypatch):
    """Records what reaches CF's token endpoint and answers with `reply`."""
    calls: list = []
    state = {"reply": _Resp(200, {"access_token": "jwt", "token_type": "Bearer"})}

    def fake_urlopen(req, timeout=None):
        calls.append(req)
        r = state["reply"]
        if isinstance(r, Exception):
            raise r
        return r

    monkeypatch.setattr(oauth_proxy.urllib.request, "urlopen", fake_urlopen)
    return calls, state


def asgi(handler, body: bytes, headers=(), path="/token"):
    sent: list = []

    async def receive():
        return {"type": "http.request", "body": body, "more_body": False}

    async def send(msg):
        sent.append(msg)

    scope = {"type": "http", "method": "POST", "path": path, "headers": list(headers)}
    asyncio.run(handler(scope, receive, send))
    start = sent[0]
    return start["status"], dict(start["headers"]), b"".join(m.get("body", b"") for m in sent[1:])


FORM = [(b"content-type", b"application/x-www-form-urlencoded")]


def token(proxy, **params):
    return asgi(proxy.handle_token, urllib.parse.urlencode(params).encode(), FORM)


def test_register_never_hands_out_the_secret(proxy):
    req = {"redirect_uris": ["https://claude.ai/api/mcp/auth_callback"],
           "client_name": "Claude", "client_secret": "mine",
           "token_endpoint_auth_method": "client_secret_basic"}
    status, _, body = asgi(proxy.handle_register, json.dumps(req).encode(), path="/register")
    out = json.loads(body)
    assert status == 201
    assert SECRET.encode() not in body and "client_secret" not in out
    assert out["client_id"] == "cid-123"
    assert out["token_endpoint_auth_method"] == "none"
    assert out["redirect_uris"] == req["redirect_uris"]


def test_metadata_points_the_token_exchange_at_us(proxy):
    meta = json.loads(proxy.composed_metadata())
    assert meta["token_endpoint"] == "https://mcp.example.com/token"
    assert meta["token_endpoint_auth_methods_supported"] == ["none"]
    assert meta["authorization_endpoint"] == UPSTREAM["authorization_endpoint"]
    assert SECRET not in json.dumps(meta)


def test_metadata_issuer_is_the_server_clients_discovered(proxy):
    # The protected-resource metadata names this server as the authorization
    # server, so RFC 8414 §3.3 needs that same URL as `issuer`. Check it the
    # way the MCP SDK does.
    from mcp.client.auth.utils import validate_metadata_issuer
    from mcp.shared.auth import OAuthMetadata

    app = server.WellKnownASGI(None, resource_url="https://mcp.example.com",
                               authorization_servers=[], proxy=proxy)
    [advertised] = json.loads(app._prm_body)["authorization_servers"]
    meta = OAuthMetadata.model_validate_json(proxy.composed_metadata())
    validate_metadata_issuer(meta, advertised)


def test_code_exchange_reaches_cf_with_the_secret(proxy, upstream):
    calls, _ = upstream
    status, headers, body = token(proxy, grant_type="authorization_code", code="c1",
                                  code_verifier="v" * 43, client_id="cid-123",
                                  redirect_uri="https://claude.ai/api/mcp/auth_callback")
    assert status == 200 and json.loads(body)["access_token"] == "jwt"
    assert headers[b"cache-control"] == b"no-store"
    [req] = calls
    assert req.full_url == UPSTREAM["token_endpoint"]
    assert req.get_header("Authorization") == \
        "Basic " + base64.b64encode(f"cid-123:{SECRET}".encode()).decode()
    sent = urllib.parse.parse_qs(req.data.decode())
    assert sent["code"] == ["c1"] and sent["code_verifier"] == ["v" * 43]
    assert sent["redirect_uri"] == ["https://claude.ai/api/mcp/auth_callback"]


def test_secret_goes_in_the_body_when_cf_only_takes_post(proxy, upstream, monkeypatch):
    calls, _ = upstream
    monkeypatch.setattr(proxy, "_fetch_upstream", lambda: {
        **UPSTREAM, "token_endpoint_auth_methods_supported": ["client_secret_post"]})
    token(proxy, grant_type="refresh_token", refresh_token="r1", client_id="cid-123")
    [req] = calls
    assert req.get_header("Authorization") is None
    assert urllib.parse.parse_qs(req.data.decode())["client_secret"] == [SECRET]


def test_client_sent_secret_is_replaced(proxy, upstream):
    calls, _ = upstream
    token(proxy, grant_type="refresh_token", refresh_token="r1", client_secret="guess")
    assert "client_secret" not in urllib.parse.parse_qs(calls[0].data.decode())


@pytest.mark.parametrize("params, status, error", [
    ({"grant_type": "authorization_code", "code": "c1"}, 400, "invalid_request"),
    ({"grant_type": "client_credentials"}, 400, "unsupported_grant_type"),
    ({"grant_type": "password", "username": "a", "password": "b"}, 400, "unsupported_grant_type"),
    ({"grant_type": "refresh_token", "refresh_token": "r", "client_id": "other"}, 401, "invalid_client"),
])
def test_requests_cf_never_sees(proxy, upstream, params, status, error):
    calls, _ = upstream
    got, _, body = token(proxy, **params)
    assert (got, json.loads(body)["error"]) == (status, error)
    assert calls == []


def test_basic_auth_with_another_client_id_is_refused(proxy, upstream):
    calls, _ = upstream
    other = base64.b64encode(b"other:x")
    status, _, _ = asgi(proxy.handle_token, b"grant_type=refresh_token&refresh_token=r",
                        FORM + [(b"authorization", b"Basic " + other)])
    assert status == 401 and calls == []


def test_repeated_parameter_and_wrong_content_type_are_refused(proxy, upstream):
    calls, _ = upstream
    status, _, _ = asgi(proxy.handle_token,
                        b"grant_type=refresh_token&refresh_token=a&refresh_token=b", FORM)
    assert status == 400
    status, _, _ = asgi(proxy.handle_token, b'{"grant_type": "refresh_token"}',
                        [(b"content-type", b"application/json")])
    assert status == 400
    assert calls == []


def test_cf_error_is_relayed(proxy, upstream):
    _, state = upstream
    state["reply"] = urllib.error.HTTPError(
        UPSTREAM["token_endpoint"], 400, "Bad Request", {"Content-Type": "application/json"},
        io.BytesIO(b'{"error": "invalid_grant"}'))
    status, _, body = token(proxy, grant_type="authorization_code", code="old",
                            code_verifier="v" * 43)
    assert (status, json.loads(body)) == (400, {"error": "invalid_grant"})


def test_cf_unreachable_is_502(proxy, upstream):
    _, state = upstream
    state["reply"] = urllib.error.URLError("connection refused")
    status, _, body = token(proxy, grant_type="refresh_token", refresh_token="r")
    assert status == 502 and json.loads(body)["error"] == "temporarily_unavailable"


def test_token_route_is_served_by_the_proxy(proxy, upstream):
    calls, _ = upstream

    async def inner(scope, receive, send):  # the MCP app must not see /token
        raise AssertionError("reached the MCP app")

    app = server.WellKnownASGI(inner, resource_url="https://mcp.example.com",
                               authorization_servers=[], proxy=proxy)
    status, _, _ = asgi(app, b"grant_type=refresh_token&refresh_token=r", FORM)
    assert status == 200 and len(calls) == 1
