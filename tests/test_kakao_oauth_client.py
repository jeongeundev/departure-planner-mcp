"""카카오 OAuth client 테스트 (httpx.MockTransport + 목응답).

code→token · refresh · access_token_info(회원번호). 카카오를 upstream IdP로 위임하는
순수 transport 계층이므로 시계·저장 없이 HTTP 왕복만 검증한다.
- client_secret 필수(KOE010 방지) · 모든 token 요청에 항상 전송
- refresh 응답의 refresh_token 누락 허용(카카오는 만료 임박 시에만 재발급)
- 카카오 에러 봉투 → KakaoOAuthError(error_code 보존) · 4xx 재시도 안 함 · 5xx/429 재시도
토큰 값은 전부 목(mock)이며 로그하지 않는다.
"""

import httpx
import pytest

from app.services.kakao_oauth_client import (
    KakaoOAuthClient,
    KakaoOAuthError,
    KakaoTokenInfo,
    KakaoTokenResponse,
)


def _client(handler, **kwargs):
    return KakaoOAuthClient(
        "REST_ID",
        "SECRET",
        client=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
        **kwargs,
    )


def _form(request: httpx.Request) -> dict:
    return dict(httpx.QueryParams(request.content.decode()))


TOKEN_OK = {
    "token_type": "bearer",
    "access_token": "AC",
    "expires_in": 21600,
    "refresh_token": "RF",
    "refresh_token_expires_in": 5184000,
    "scope": "talk_calendar profile",
}


async def test_exchange_code_sends_params_and_maps_response():
    seen = {}

    async def handler(request):
        seen["url"] = str(request.url)
        seen["body"] = _form(request)
        return httpx.Response(200, json=TOKEN_OK)

    resp = await _client(handler).exchange_code("CODE", redirect_uri="https://us/kakao/callback")
    assert seen["url"] == "https://kauth.kakao.com/oauth/token"
    body = seen["body"]
    assert body["grant_type"] == "authorization_code"
    assert body["client_id"] == "REST_ID"
    assert body["client_secret"] == "SECRET"  # KOE010 방지 — 항상 전송
    assert body["redirect_uri"] == "https://us/kakao/callback"
    assert body["code"] == "CODE"
    assert isinstance(resp, KakaoTokenResponse)
    assert resp.access_token == "AC" and resp.refresh_token == "RF"
    assert resp.token_type == "bearer" and resp.expires_in == 21600
    assert resp.refresh_token_expires_in == 5184000
    assert resp.scope == "talk_calendar profile"


async def test_client_secret_required():
    # 콘솔 "클라이언트 시크릿 사용함" 상태에서 누락 시 KOE010(invalid_client) → 생성 자체를 막는다.
    with pytest.raises(ValueError):
        KakaoOAuthClient("REST_ID", "")


async def test_client_id_required():
    with pytest.raises(ValueError):
        KakaoOAuthClient("", "SECRET")


async def test_refresh_sends_params():
    seen = {}

    async def handler(request):
        seen["body"] = _form(request)
        return httpx.Response(200, json=TOKEN_OK)

    resp = await _client(handler).refresh("RF_OLD")
    body = seen["body"]
    assert body["grant_type"] == "refresh_token"
    assert body["refresh_token"] == "RF_OLD"
    assert body["client_id"] == "REST_ID"
    assert body["client_secret"] == "SECRET"
    assert resp.access_token == "AC"


async def test_refresh_without_new_refresh_token_maps_none():
    # 카카오는 refresh_token 만료 임박 시에만 새 refresh_token을 준다 → 없으면 None.
    partial = {"token_type": "bearer", "access_token": "AC2", "expires_in": 21600}

    async def handler(_):
        return httpx.Response(200, json=partial)

    resp = await _client(handler).refresh("RF_OLD")
    assert resp.access_token == "AC2"
    assert resp.refresh_token is None
    assert resp.refresh_token_expires_in is None


async def test_access_token_info_maps_member_id():
    seen = {}

    async def handler(request):
        seen["host"] = request.url.host
        seen["path"] = request.url.path
        seen["auth"] = request.headers.get("Authorization")
        return httpx.Response(200, json={"id": 123456789, "expires_in": 21599, "app_id": 654321})

    info = await _client(handler).access_token_info("AC")
    assert seen["host"] == "kapi.kakao.com"
    assert seen["path"] == "/v1/user/access_token_info"
    assert seen["auth"] == "Bearer AC"
    assert isinstance(info, KakaoTokenInfo)
    assert info.member_id == "123456789"  # 회원번호 = str(id) = subject
    assert info.expires_in == 21599 and info.app_id == 654321


async def test_token_error_envelope_raises_oauth_error():
    calls = {"n": 0}

    async def handler(_):
        calls["n"] += 1
        return httpx.Response(
            401,
            json={
                "error": "invalid_client",
                "error_code": "KOE010",
                "error_description": "client_secret is required",
            },
        )

    with pytest.raises(KakaoOAuthError) as ei:
        await _client(handler).exchange_code("CODE", redirect_uri="https://us/cb")
    assert ei.value.error_code == "KOE010"
    assert ei.value.error == "invalid_client"
    assert ei.value.status == 401
    assert calls["n"] == 1  # 4xx는 영구 오류 → 재시도 안 함


async def test_access_token_info_invalid_raises_oauth_error():
    # kapi 무효 토큰: 401 {"msg":..., "code":-401} → KakaoOAuthError(provider가 invalid_grant 매핑).
    async def handler(_):
        return httpx.Response(401, json={"msg": "this access token does not exist", "code": -401})

    with pytest.raises(KakaoOAuthError):
        await _client(handler).access_token_info("BAD")


async def test_5xx_is_retried_then_succeeds():
    calls = {"n": 0}

    async def handler(_):
        calls["n"] += 1
        if calls["n"] == 1:
            return httpx.Response(500, text="oops")  # 일시적 서버 오류
        return httpx.Response(200, json=TOKEN_OK)

    resp = await _client(handler, retry_backoff=0).refresh("RF_OLD")
    assert calls["n"] == 2 and resp.access_token == "AC"
