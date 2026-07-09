"""HTTP Basic → form client 자격 투영 미들웨어 + OAuth E2E (C1-3c, ADR-026 ⓓ).

미들웨어는 **OAuth 호환 shim**일 뿐이다 — 인증 판단은 SDK/provider가 하고, 미들웨어는 PlayMCP의
Basic 헤더를 SDK가 읽는 form(client_id/client_secret)으로 옮기기만 한다. 검증 범주:
  1. 적용 범위 — /token·/revoke POST에만 작동, /mcp 등은 body/header 불변.
  2. body 재작성 안정성 — content-length 재계산·content-type 유지·downstream 정상 read.
  3. 호환성 — PlayMCP(Basic only)·표준(body)·둘 다(body 우선)·malformed(원본 전달, SDK가 reject).
  4. OAuth E2E — create_auth_routes 인메모리 ASGI로 authorize→callback→token→JWT verify 완주,
     PKCE S256 불일치→invalid_grant, redirect_uri 불일치→invalid_request.

카카오는 MockTransport로 목킹 — live 호출 없음. server.py 미변경(인메모리 라우트). 토큰·secret
원문은 로그하지 않는다.
"""

from __future__ import annotations

import base64
import hashlib
from pathlib import Path
from urllib.parse import parse_qs, parse_qsl, urlparse

import httpx
from pydantic import AnyHttpUrl
from starlette.applications import Starlette
from starlette.responses import RedirectResponse, Response
from starlette.routing import Route

from app.auth.crypto import TokenCipher
from app.auth.middleware import BasicAuthFormMiddleware
from app.auth.provider import CallbackError, KakaoOAuthProvider
from app.auth.tokens import AccessTokenIssuer
from app.services.kakao_oauth_client import KakaoOAuthClient
from app.store import SqliteUserStore
from mcp.server.auth.routes import create_auth_routes

OUR_CLIENT_ID = "mcp-playmcp-client"
CLIENT_SECRET = "mcp-client-secret"
PLAYMCP_REDIRECT = "https://playmcp.example/oauth/callback"
CALLBACK_URL = "https://mcp.eonjenaga.example/kakao/callback"

TOKEN_OK = {
    "token_type": "bearer",
    "access_token": "KAKAO-ACCESS",
    "expires_in": 21600,
    "refresh_token": "KAKAO-REFRESH",
    "scope": "talk_calendar",
}
TOKEN_INFO_OK = {"id": 778899, "expires_in": 21600}


# --- 미들웨어 단위 하네스 ----------------------------------------------------


class _CaptureApp:
    """downstream ASGI 앱 — 미들웨어가 넘긴 path·headers·body를 기록한다."""

    def __init__(self) -> None:
        self.path: str | None = None
        self.headers: dict[str, str] = {}
        self.body: bytes | None = None

    async def __call__(self, scope, receive, send) -> None:
        self.path = scope.get("path")
        self.headers = {k.decode(): v.decode() for k, v in scope.get("headers") or []}
        chunks: list[bytes] = []
        more = True
        while more:
            msg = await receive()
            if msg["type"] != "http.request":
                break
            chunks.append(msg.get("body", b""))
            more = msg.get("more_body", False)
        self.body = b"".join(chunks)
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"ok"})


async def _drive(
    app, *, path: str = "/token", method: str = "POST", headers: dict | None = None, body: bytes = b""
) -> None:
    scope = {
        "type": "http",
        "method": method,
        "path": path,
        "headers": [(k.lower().encode(), v.encode()) for k, v in (headers or {}).items()],
    }
    sent_first = False

    async def receive():
        nonlocal sent_first
        if sent_first:
            return {"type": "http.disconnect"}
        sent_first = True
        return {"type": "http.request", "body": body, "more_body": False}

    async def send(_message) -> None:
        return None

    await app(scope, receive, send)


def _basic(client_id: str, secret: str) -> dict:
    token = base64.b64encode(f"{client_id}:{secret}".encode()).decode()
    return {"authorization": f"Basic {token}"}


def _form(body: bytes | None) -> dict:
    return dict(parse_qsl((body or b"").decode(), keep_blank_values=True))


# --- 1. 적용 범위 제한 -------------------------------------------------------


async def test_non_target_path_is_untouched() -> None:
    cap = _CaptureApp()
    app = BasicAuthFormMiddleware(cap)
    original = b"payload=raw-mcp-body"
    await _drive(
        app,
        path="/mcp",
        headers={**_basic("pid", "psecret"), "content-type": "application/json"},
        body=original,
    )
    # /mcp 경로 — body/header 재작성 없음(Basic 헤더 그대로, client_id 주입 안 됨).
    assert cap.path == "/mcp"
    assert cap.body == original
    assert cap.headers["authorization"].startswith("Basic ")
    assert "client_id" not in _form(cap.body)


async def test_target_path_but_get_is_untouched() -> None:
    cap = _CaptureApp()
    app = BasicAuthFormMiddleware(cap)
    await _drive(app, path="/token", method="GET", headers=_basic("pid", "psecret"), body=b"")
    # GET은 대상 아님(POST만) — body 변경 없음.
    assert cap.body == b""


# --- 2. body 재작성 안정성 + 3. PlayMCP(Basic only) 호환 ---------------------


async def test_basic_only_projects_creds_and_recomputes_length() -> None:
    cap = _CaptureApp()
    app = BasicAuthFormMiddleware(cap)
    original = b"grant_type=authorization_code&code=AUTHCODE&code_verifier=VER"
    await _drive(
        app,
        path="/token",
        headers={**_basic("pid", "psecret"), "content-type": "application/x-www-form-urlencoded"},
        body=original,
    )
    form = _form(cap.body)
    # Basic → form 투영(client_id·client_secret 둘 다), 원본 필드 보존.
    assert form["client_id"] == "pid"
    assert form["client_secret"] == "psecret"
    assert form["grant_type"] == "authorization_code"
    assert form["code"] == "AUTHCODE"
    assert form["code_verifier"] == "VER"
    # content-length 정확 재계산 + content-type 유지 + downstream 정상 read.
    assert cap.headers["content-length"] == str(len(cap.body))
    assert cap.headers["content-type"] == "application/x-www-form-urlencoded"


async def test_basic_only_sets_form_content_type_when_absent() -> None:
    cap = _CaptureApp()
    app = BasicAuthFormMiddleware(cap)
    await _drive(app, path="/token", headers=_basic("pid", "psecret"), body=b"grant_type=x")
    assert cap.headers["content-type"] == "application/x-www-form-urlencoded"
    assert cap.headers["content-length"] == str(len(cap.body))


# --- 3. 표준 client(body) · 둘 다(body 우선) · malformed(원본 전달) ----------


async def test_standard_client_body_creds_pass_through_unchanged() -> None:
    cap = _CaptureApp()
    app = BasicAuthFormMiddleware(cap)
    original = b"grant_type=authorization_code&client_id=body-id&client_secret=body-sec&code=C&code_verifier=V"
    await _drive(app, path="/token", body=original)  # Basic 헤더 없음
    assert cap.body == original  # 재작성 없음
    assert _form(cap.body)["client_id"] == "body-id"


async def test_both_basic_and_body_client_id_body_wins() -> None:
    cap = _CaptureApp()
    app = BasicAuthFormMiddleware(cap)
    original = b"grant_type=authorization_code&client_id=body-id&client_secret=body-sec&code=C&code_verifier=V"
    await _drive(app, path="/token", headers=_basic("basic-id", "basic-sec"), body=original)
    form = _form(cap.body)
    # 정책: body에 client_id가 이미 있으면 Basic으로 overwrite 하지 않는다.
    assert form["client_id"] == "body-id"
    assert form["client_secret"] == "body-sec"
    assert "basic-id" not in cap.body.decode()


async def test_malformed_basic_header_passes_through() -> None:
    cap = _CaptureApp()
    app = BasicAuthFormMiddleware(cap)
    original = b"grant_type=authorization_code&code=C&code_verifier=V"
    # 잘못된 base64 → 미들웨어는 인증 판단하지 않고 원본 전달(SDK/provider가 reject).
    await _drive(
        app, path="/token", headers={"authorization": "Basic !!!not-base64!!!"}, body=original
    )
    assert cap.body == original
    assert "client_id" not in _form(cap.body)


async def test_basic_without_colon_passes_through() -> None:
    cap = _CaptureApp()
    app = BasicAuthFormMiddleware(cap)
    original = b"grant_type=authorization_code&code=C&code_verifier=V"
    no_colon = base64.b64encode(b"no-colon-here").decode()
    await _drive(
        app, path="/token", headers={"authorization": f"Basic {no_colon}"}, body=original
    )
    assert cap.body == original


# --- 4. OAuth E2E (create_auth_routes 인메모리 ASGI) -------------------------


def _kakao_client() -> KakaoOAuthClient:
    async def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/oauth/token":
            return httpx.Response(200, json=TOKEN_OK)
        if request.url.path == "/v1/user/access_token_info":
            return httpx.Response(200, json=TOKEN_INFO_OK)
        return httpx.Response(404, json={})

    return KakaoOAuthClient(
        "KAKAO_REST_ID",
        "KAKAO_SECRET",
        client=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
    )


async def _build_provider(tmp_path: Path) -> KakaoOAuthProvider:
    store = await SqliteUserStore.create(
        str(tmp_path / "userstore.db"), cipher=TokenCipher(TokenCipher.generate_key())
    )
    issuer = AccessTokenIssuer(
        secret="test-hs256-secret-at-least-32-bytes-long!!",
        audience="http://localhost/mcp",
        issuer="http://localhost",
        kid="k1",
    )
    return KakaoOAuthProvider(
        kakao=_kakao_client(),
        issuer=issuer,
        store=store,
        client_id=OUR_CLIENT_ID,
        client_secret=CLIENT_SECRET,
        redirect_uris=(PLAYMCP_REDIRECT,),
        kakao_client_id="KAKAO_REST_ID",
        callback_url=CALLBACK_URL,
        kakao_scopes=("talk_calendar",),
    )


def _build_app(provider: KakaoOAuthProvider):
    async def callback(request):
        try:
            url = await provider.resolve_kakao_callback(dict(request.query_params))
        except CallbackError:
            return Response("invalid callback", status_code=400)
        return RedirectResponse(url, status_code=302)

    routes = create_auth_routes(provider, AnyHttpUrl("http://localhost"))
    routes.append(Route("/kakao/callback", callback, methods=["GET"]))
    return BasicAuthFormMiddleware(Starlette(routes=routes))


def _pkce(verifier: str) -> str:
    digest = hashlib.sha256(verifier.encode()).digest()
    return base64.urlsafe_b64encode(digest).rstrip(b"=").decode()


async def _obtain_auth_code(client: httpx.AsyncClient, verifier: str) -> str:
    """authorize → 카카오 callback을 돌려 우리 auth code를 얻는다."""
    r = await client.get(
        "/authorize",
        params={
            "response_type": "code",
            "client_id": OUR_CLIENT_ID,
            "redirect_uri": PLAYMCP_REDIRECT,
            "code_challenge": _pkce(verifier),
            "code_challenge_method": "S256",
            "state": "client-state-xyz",
            "resource": "http://localhost/mcp",
        },
    )
    assert r.status_code == 302, r.text
    our_state = parse_qs(urlparse(r.headers["location"]).query)["state"][0]

    r2 = await client.get(
        "/kakao/callback", params={"code": "KAKAO-CODE", "state": our_state}
    )
    assert r2.status_code == 302
    q = parse_qs(urlparse(r2.headers["location"]).query)
    assert q["state"] == ["client-state-xyz"]  # 원본 client state 반환
    return q["code"][0]


async def test_e2e_playmcp_basic_flow_completes(tmp_path: Path) -> None:
    provider = await _build_provider(tmp_path)
    try:
        transport = httpx.ASGITransport(app=_build_app(provider))
        async with httpx.AsyncClient(
            transport=transport, base_url="http://localhost", follow_redirects=False
        ) as client:
            verifier = "verifier-0123456789-abcdefghijklmnop-QRSTUV"
            code = await _obtain_auth_code(client, verifier)

            # PlayMCP 재현: client 자격은 Basic 헤더로만(body엔 client_id 없음) → 미들웨어가 투영.
            r = await client.post(
                "/token",
                data={
                    "grant_type": "authorization_code",
                    "code": code,
                    "redirect_uri": PLAYMCP_REDIRECT,
                    "code_verifier": verifier,
                },
                headers=_basic(OUR_CLIENT_ID, CLIENT_SECRET),
            )
            assert r.status_code == 200, r.text
            tok = r.json()
            assert tok["token_type"] == "Bearer"
            claims = provider._issuer.verify(tok["access_token"])
            assert claims.subject == "778899"
            provider._issuer.verify_refresh(tok["refresh_token"])  # refresh는 typ=refresh
    finally:
        await provider._store.close()


async def test_e2e_pkce_mismatch_is_invalid_grant(tmp_path: Path) -> None:
    provider = await _build_provider(tmp_path)
    try:
        transport = httpx.ASGITransport(app=_build_app(provider))
        async with httpx.AsyncClient(
            transport=transport, base_url="http://localhost", follow_redirects=False
        ) as client:
            code = await _obtain_auth_code(client, "correct-verifier-0123456789-abcdef")
            # redirect_uri는 일치시키고 code_verifier만 틀리게 → SDK PKCE S256 검증 실패.
            r = await client.post(
                "/token",
                data={
                    "grant_type": "authorization_code",
                    "code": code,
                    "redirect_uri": PLAYMCP_REDIRECT,
                    "code_verifier": "WRONG-verifier-does-not-hash-to-challenge",
                },
                headers=_basic(OUR_CLIENT_ID, CLIENT_SECRET),
            )
            assert r.status_code == 400
            assert r.json()["error"] == "invalid_grant"
    finally:
        await provider._store.close()


async def test_e2e_redirect_uri_mismatch_is_invalid_request(tmp_path: Path) -> None:
    provider = await _build_provider(tmp_path)
    try:
        transport = httpx.ASGITransport(app=_build_app(provider))
        async with httpx.AsyncClient(
            transport=transport, base_url="http://localhost", follow_redirects=False
        ) as client:
            verifier = "verifier-0123456789-abcdefghijklmnop-QRSTUV"
            code = await _obtain_auth_code(client, verifier)
            # redirect_uri를 authorize 때와 다르게 → SDK가 PKCE 이전에 invalid_request.
            r = await client.post(
                "/token",
                data={
                    "grant_type": "authorization_code",
                    "code": code,
                    "redirect_uri": "https://attacker.example/callback",
                    "code_verifier": verifier,
                },
                headers=_basic(OUR_CLIENT_ID, CLIENT_SECRET),
            )
            assert r.status_code == 400
            assert r.json()["error"] == "invalid_request"
    finally:
        await provider._store.close()
