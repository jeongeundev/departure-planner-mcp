"""OAuth provider core — authorize + /kakao/callback (C1-3a, ADR-026 ⓐ/ⓑ/ⓕ/ⓖ).

우리 서버가 OAuth AS를 겸임하고 카카오는 upstream IdP로만 위임한다. 이 파일은 카카오 왕복의
앞뒤 절반을 검증한다:
  authorize → 우리 CSPRNG state 저장(원본 AuthorizationParams 매핑, TTL 10분) → 카카오 URL
  /kakao/callback → 카카오 code 교환 → 회원번호 획득·토큰 저장 → 우리 auth code 발급 → 302

보안 gate(C1-3a):
- state = CSPRNG · pending TTL 만료·불일치·재사용 거부(리다이렉트 대상 미상이면 CallbackError).
- 원본 AuthorizationParams(code_challenge·redirect_uri·resource·scopes)가 왕복을 넘어 우리
  auth code에 보존된다.
- callback 에러 경로: 사용자 거부·카카오 에러 → 표준 OAuth 에러(access_denied 등) + 원본
  state로 PlayMCP redirect_uri에 302(카카오 왕복은 수행하지 않음).

카카오는 httpx.MockTransport로 목킹 — live 호출 없음. 토큰 값은 전부 목이며 로그하지 않는다.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import httpx
import pytest
from pydantic import AnyUrl

from app.auth.provider import CallbackError, KakaoOAuthProvider
from app.auth.tokens import AccessTokenIssuer
from app.services.kakao_oauth_client import KakaoOAuthClient
from app.store import PENDING_STATE_TTL_SECONDS, SqliteUserStore
from mcp.server.auth.provider import AuthorizationParams

_UTC = timezone.utc
FIXED_NOW = datetime(2026, 7, 7, 12, 0, tzinfo=_UTC)

OUR_CLIENT_ID = "mcp-playmcp-client"
PLAYMCP_REDIRECT = "https://playmcp.example/oauth/callback"
CALLBACK_URL = "https://mcp.eonjenaga.example/kakao/callback"
KAKAO_AUTHORIZE = "https://kauth.kakao.com/oauth/authorize"

TOKEN_OK = {
    "token_type": "bearer",
    "access_token": "KAKAO-ACCESS",
    "expires_in": 21600,
    "refresh_token": "KAKAO-REFRESH",
    "refresh_token_expires_in": 5184000,
    "scope": "talk_calendar",
}
TOKEN_INFO_OK = {"id": 778899, "expires_in": 21600, "app_id": 12345}


def _kakao(handler) -> KakaoOAuthClient:
    return KakaoOAuthClient(
        "KAKAO_REST_ID",
        "KAKAO_SECRET",
        client=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
    )


async def _provider(
    tmp_path: Path, *, kakao: KakaoOAuthClient | None = None
) -> KakaoOAuthProvider:
    from app.auth.crypto import TokenCipher

    store = await SqliteUserStore.create(
        str(tmp_path / "userstore.db"), cipher=TokenCipher(TokenCipher.generate_key())
    )
    issuer = AccessTokenIssuer(
        secret="test-secret",
        audience="https://mcp.eonjenaga.example/mcp",
        issuer="https://mcp.eonjenaga.example",
        kid="k1",
    )
    return KakaoOAuthProvider(
        kakao=kakao or _kakao(_default_kakao_handler()),
        issuer=issuer,
        store=store,
        client_id=OUR_CLIENT_ID,
        client_secret="mcp-client-secret",
        redirect_uris=(PLAYMCP_REDIRECT,),
        kakao_client_id="KAKAO_REST_ID",
        callback_url=CALLBACK_URL,
        kakao_authorize_endpoint=KAKAO_AUTHORIZE,
        kakao_scopes=("talk_calendar",),
        clock=lambda: FIXED_NOW,
    )


def _default_kakao_handler():
    async def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/oauth/token":
            return httpx.Response(200, json=TOKEN_OK)
        if request.url.path == "/v1/user/access_token_info":
            return httpx.Response(200, json=TOKEN_INFO_OK)
        return httpx.Response(404, json={})

    return handler


def _params(**overrides) -> AuthorizationParams:
    base = dict(
        state="playmcp-state-abc",
        scopes=["talk_calendar"],
        code_challenge="CHALLENGE-XYZ",
        redirect_uri=AnyUrl(PLAYMCP_REDIRECT),
        redirect_uri_provided_explicitly=True,
        resource="https://mcp.eonjenaga.example/mcp",
    )
    base.update(overrides)
    return AuthorizationParams(**base)


def _state_from_url(url: str) -> str:
    return parse_qs(urlparse(url).query)["state"][0]


# --- authorize: state 저장 + 카카오 redirect ---------------------------------


async def test_authorize_returns_kakao_url_with_state_and_scope(tmp_path: Path) -> None:
    provider = await _provider(tmp_path)
    try:
        url = await provider.authorize(await provider.get_client(OUR_CLIENT_ID), _params())
        parsed = urlparse(url)
        assert f"{parsed.scheme}://{parsed.netloc}{parsed.path}" == KAKAO_AUTHORIZE
        q = parse_qs(parsed.query)
        assert q["response_type"] == ["code"]
        assert q["client_id"] == ["KAKAO_REST_ID"]  # 카카오 REST 키(우리 client_id 아님)
        assert q["redirect_uri"] == [CALLBACK_URL]
        assert q["scope"] == ["talk_calendar"]
        assert len(q["state"][0]) >= 16  # CSPRNG
    finally:
        await provider._store.close()


async def test_authorize_persists_original_params_under_state(tmp_path: Path) -> None:
    provider = await _provider(tmp_path)
    try:
        url = await provider.authorize(await provider.get_client(OUR_CLIENT_ID), _params())
        state = _state_from_url(url)
        pending = await provider._store.consume_pending_state(state, now=FIXED_NOW)
        assert pending is not None
        assert pending.code_challenge == "CHALLENGE-XYZ"
        assert pending.redirect_uri == PLAYMCP_REDIRECT
        assert pending.resource == "https://mcp.eonjenaga.example/mcp"
        assert pending.scopes == ("talk_calendar",)
        assert pending.client_state == "playmcp-state-abc"  # 원본 PlayMCP state
        assert pending.expires_at == FIXED_NOW + timedelta(seconds=PENDING_STATE_TTL_SECONDS)
    finally:
        await provider._store.close()


async def test_authorize_state_is_unique_per_call(tmp_path: Path) -> None:
    provider = await _provider(tmp_path)
    try:
        client = await provider.get_client(OUR_CLIENT_ID)
        s1 = _state_from_url(await provider.authorize(client, _params()))
        s2 = _state_from_url(await provider.authorize(client, _params()))
        assert s1 != s2
    finally:
        await provider._store.close()


# --- get_client: 정적 단일 client (DCR 아님) ---------------------------------


async def test_get_client_returns_registered_client_only(tmp_path: Path) -> None:
    provider = await _provider(tmp_path)
    try:
        info = await provider.get_client(OUR_CLIENT_ID)
        assert info is not None
        assert info.client_id == OUR_CLIENT_ID
        assert str(info.redirect_uris[0]) == PLAYMCP_REDIRECT
        assert await provider.get_client("unknown-client") is None
    finally:
        await provider._store.close()


# --- /kakao/callback: 성공 왕복 → auth code 발급 -----------------------------


async def test_callback_exchanges_code_saves_tokens_issues_auth_code(tmp_path: Path) -> None:
    provider = await _provider(tmp_path)
    try:
        url = await provider.authorize(await provider.get_client(OUR_CLIENT_ID), _params())
        state = _state_from_url(url)

        redirect = await provider.resolve_kakao_callback(
            {"code": "KAKAO-AUTH-CODE", "state": state}, now=FIXED_NOW
        )
        parsed = urlparse(redirect)
        assert f"{parsed.scheme}://{parsed.netloc}{parsed.path}" == PLAYMCP_REDIRECT
        q = parse_qs(parsed.query)
        assert q["state"] == ["playmcp-state-abc"]  # 원본 PlayMCP state 반환
        assert "error" not in q
        our_code = q["code"][0]

        # 카카오 토큰이 회원번호로 저장됐다.
        tokens = await provider._store.get_kakao_tokens("778899")
        assert tokens is not None
        assert tokens.access_token == "KAKAO-ACCESS"
        assert tokens.refresh_token == "KAKAO-REFRESH"

        # 우리 auth code가 원본 AuthorizationParams를 보존한 채 발급됐다.
        issued = await provider._store.consume_auth_code(our_code, now=FIXED_NOW)
        assert issued is not None
        assert issued.subject == "778899"
        assert issued.code_challenge == "CHALLENGE-XYZ"
        assert issued.redirect_uri == PLAYMCP_REDIRECT
        assert issued.resource == "https://mcp.eonjenaga.example/mcp"
        assert issued.scopes == ("talk_calendar",)
    finally:
        await provider._store.close()


# --- /kakao/callback: 사용자 거부·카카오 에러 → error redirect ---------------


async def test_callback_user_denied_redirects_with_access_denied(tmp_path: Path) -> None:
    calls: list[str] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.path)
        return httpx.Response(200, json=TOKEN_OK)

    provider = await _provider(tmp_path, kakao=_kakao(handler))
    try:
        url = await provider.authorize(await provider.get_client(OUR_CLIENT_ID), _params())
        state = _state_from_url(url)

        redirect = await provider.resolve_kakao_callback(
            {"error": "access_denied", "state": state}, now=FIXED_NOW
        )
        q = parse_qs(urlparse(redirect).query)
        assert q["error"] == ["access_denied"]
        assert q["state"] == ["playmcp-state-abc"]
        assert "code" not in q
        assert calls == []  # 거부 시 카카오 토큰 교환을 수행하지 않는다.
    finally:
        await provider._store.close()


async def test_callback_kakao_exchange_failure_redirects_with_server_error(
    tmp_path: Path,
) -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(401, json={"error": "invalid_grant", "error_code": "KOE320"})

    provider = await _provider(tmp_path, kakao=_kakao(handler))
    try:
        url = await provider.authorize(await provider.get_client(OUR_CLIENT_ID), _params())
        state = _state_from_url(url)

        redirect = await provider.resolve_kakao_callback(
            {"code": "KAKAO-AUTH-CODE", "state": state}, now=FIXED_NOW
        )
        q = parse_qs(urlparse(redirect).query)
        assert q["error"] == ["server_error"]
        assert q["state"] == ["playmcp-state-abc"]
    finally:
        await provider._store.close()


# --- /kakao/callback: state 불일치·재사용·TTL 만료 거부 ----------------------


async def test_callback_unknown_state_raises(tmp_path: Path) -> None:
    provider = await _provider(tmp_path)
    try:
        with pytest.raises(CallbackError):
            await provider.resolve_kakao_callback(
                {"code": "x", "state": "never-issued"}, now=FIXED_NOW
            )
    finally:
        await provider._store.close()


async def test_callback_state_is_single_use(tmp_path: Path) -> None:
    provider = await _provider(tmp_path)
    try:
        url = await provider.authorize(await provider.get_client(OUR_CLIENT_ID), _params())
        state = _state_from_url(url)
        await provider.resolve_kakao_callback(
            {"code": "KAKAO-AUTH-CODE", "state": state}, now=FIXED_NOW
        )
        # 같은 state 재사용 거부(pending은 원자적 1회 consume).
        with pytest.raises(CallbackError):
            await provider.resolve_kakao_callback(
                {"code": "KAKAO-AUTH-CODE", "state": state}, now=FIXED_NOW
            )
    finally:
        await provider._store.close()


async def test_callback_expired_state_raises(tmp_path: Path) -> None:
    provider = await _provider(tmp_path)
    try:
        url = await provider.authorize(await provider.get_client(OUR_CLIENT_ID), _params())
        state = _state_from_url(url)
        later = FIXED_NOW + timedelta(seconds=PENDING_STATE_TTL_SECONDS + 1)
        with pytest.raises(CallbackError):
            await provider.resolve_kakao_callback(
                {"code": "KAKAO-AUTH-CODE", "state": state}, now=later
            )
    finally:
        await provider._store.close()
