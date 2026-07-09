"""카카오 OAuth client — upstream IdP 위임(γ, ADR-026 ⓐ). 외부 호출 격리.

우리 서버가 OAuth AS를 겸임하고, 카카오 OAuth는 뒷단 로그인(upstream identity provider)
으로만 위임한다. 이 파일은 그 위임에 필요한 카카오 왕복만 담당하는 **순수 transport 계층**:
  - exchange_code:  auth code → access/refresh 토큰(authorization_code grant)
  - refresh:        refresh_token → 새 access(+갱신 시 새 refresh) 토큰
  - access_token_info: access_token → 카카오 회원번호(=우리 JWT의 sub/subject)

시계·저장·JWT 매핑은 provider(C1-3)의 몫 — 여기선 응답을 받은 그대로 dataclass로 정규화만
한다(저장 시 만료시각 계산은 호출부가 expires_in으로 수행). 카카오 토큰 원문은 로그하지 않는다.

⚠️ client_secret: 콘솔 "클라이언트 시크릿 사용함" 상태면 token 요청에 필수(누락 시 KOE010
invalid_client, 스모크 §1) → 생성자에서 강제하고 모든 token 요청에 항상 전송한다.
좌표 규약과 무관(토큰 API). 식별자·로그에 "kakao" 노출은 무방하나 MCP 서버명/tool명엔 금지.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass

import httpx


class KakaoOAuthError(RuntimeError):
    """카카오 token/kapi 호출이 오류 봉투로 실패했을 때.

    provider(C1-3)가 표준 OAuth 에러로 매핑하는 데 쓴다: KOE010(client_secret 누락)·
    KOE320(invalid_grant) 등은 `error_code`로, kapi 무효 토큰(unlink·revoke 반영)은
    access_token_info 실패로 드러난다 → Session Binding 실검증에서 `invalid_grant` 거부(ADR-026 ⓖ).
    """

    def __init__(
        self,
        error: str,
        *,
        error_code: str | None = None,
        description: str | None = None,
        status: int | None = None,
    ) -> None:
        super().__init__(f"kakao oauth error {error}" + (f" ({error_code})" if error_code else ""))
        self.error = error
        self.error_code = error_code
        self.description = description
        self.status = status


@dataclass(frozen=True)
class KakaoTokenResponse:
    """token 엔드포인트 응답 정규화. refresh_token은 refresh 응답에서 없을 수 있어 Optional."""

    access_token: str
    token_type: str
    expires_in: int
    refresh_token: str | None = None
    refresh_token_expires_in: int | None = None
    scope: str = ""


@dataclass(frozen=True)
class KakaoTokenInfo:
    """access_token_info 응답. member_id(회원번호)가 우리 JWT의 sub/subject·UserStore 키다."""

    member_id: str
    expires_in: int
    app_id: int | None = None


class KakaoOAuthClient:
    """카카오 OAuth token·토큰정보 비동기 클라이언트(순수 transport)."""

    DEFAULT_AUTH_BASE_URL = "https://kauth.kakao.com"
    DEFAULT_API_BASE_URL = "https://kapi.kakao.com"

    def __init__(
        self,
        client_id: str,  # REST API 키
        client_secret: str,  # KAKAO_CLIENT_SECRET (필수 — KOE010 방지)
        *,
        auth_base_url: str = DEFAULT_AUTH_BASE_URL,
        api_base_url: str = DEFAULT_API_BASE_URL,
        client: httpx.AsyncClient | None = None,
        max_retries: int = 3,
        retry_backoff: float = 0.5,
    ) -> None:
        if not client_id:
            raise ValueError("client_id is required")
        if not client_secret:
            raise ValueError("client_secret is required (KOE010 방지)")
        self._client_id = client_id
        self._client_secret = client_secret
        self._auth_base_url = auth_base_url.rstrip("/")
        self._api_base_url = api_base_url.rstrip("/")
        self._client = client or httpx.AsyncClient()
        self._max_retries = max_retries
        self._retry_backoff = retry_backoff

    async def exchange_code(self, code: str, *, redirect_uri: str) -> KakaoTokenResponse:
        """auth code를 access/refresh 토큰으로 교환한다(authorization_code grant).

        redirect_uri는 authorize 때 쓴 값과 동일해야 한다(카카오 콘솔 등록 = 우리 /kakao/callback).
        """
        data = await self._post_token(
            {
                "grant_type": "authorization_code",
                "client_id": self._client_id,
                "client_secret": self._client_secret,
                "redirect_uri": redirect_uri,
                "code": code,
            }
        )
        return _to_token_response(data)

    async def refresh(self, refresh_token: str) -> KakaoTokenResponse:
        """refresh_token으로 access 토큰을 갱신한다. 응답의 refresh_token은 없을 수 있다(None)."""
        data = await self._post_token(
            {
                "grant_type": "refresh_token",
                "client_id": self._client_id,
                "client_secret": self._client_secret,
                "refresh_token": refresh_token,
            }
        )
        return _to_token_response(data)

    async def access_token_info(self, access_token: str) -> KakaoTokenInfo:
        """access_token의 회원번호·만료를 조회한다. 무효 토큰이면 KakaoOAuthError(401)."""
        data = await self._request(
            "GET",
            f"{self._api_base_url}/v1/user/access_token_info",
            headers={"Authorization": f"Bearer {access_token}"},
        )
        app_id = data.get("app_id")
        return KakaoTokenInfo(
            member_id=str(data["id"]),
            expires_in=int(data["expires_in"]),
            app_id=int(app_id) if app_id is not None else None,
        )

    async def _post_token(self, form: dict[str, str]) -> dict:
        return await self._request("POST", f"{self._auth_base_url}/oauth/token", data=form)

    async def _request(
        self,
        method: str,
        url: str,
        *,
        data: dict[str, str] | None = None,
        headers: dict[str, str] | None = None,
    ) -> dict:
        """폼 POST/GET. 일시 오류(연결·5xx·408/429)는 지수백오프 재시도, 4xx 봉투는 KakaoOAuthError.

        kakao_client와 동일한 재시도 규약: 4xx(408/429 제외)는 영구 오류라 즉시 전파하되,
        여기선 카카오 에러 봉투(error/error_code·kapi msg/code)를 KakaoOAuthError로 매핑한다.
        """
        for attempt in range(self._max_retries + 1):
            try:
                resp = await self._client.request(method, url, data=data, headers=headers)
                resp.raise_for_status()
                return resp.json()
            except (httpx.TransportError, httpx.HTTPStatusError) as exc:
                status = exc.response.status_code if isinstance(exc, httpx.HTTPStatusError) else None
                permanent = status is not None and status < 500 and status not in (408, 429)
                if permanent:
                    raise _oauth_error(exc.response) from exc  # type: ignore[union-attr]
                if attempt == self._max_retries:
                    raise
                await asyncio.sleep(self._retry_backoff * (2**attempt))
        raise AssertionError("unreachable")


def _to_token_response(data: dict) -> KakaoTokenResponse:
    """token 응답 dict → KakaoTokenResponse. refresh_token류는 없으면 None(갱신 시 미재발급)."""
    rt_exp = data.get("refresh_token_expires_in")
    return KakaoTokenResponse(
        access_token=data["access_token"],
        token_type=data.get("token_type", "bearer"),
        expires_in=int(data["expires_in"]),
        refresh_token=data.get("refresh_token"),
        refresh_token_expires_in=int(rt_exp) if rt_exp is not None else None,
        scope=data.get("scope", ""),
    )


def _oauth_error(response: httpx.Response) -> KakaoOAuthError:
    """카카오 에러 응답 → KakaoOAuthError. kauth(error/error_code)·kapi(msg/code) 봉투 모두 수용."""
    try:
        body = response.json()
    except ValueError:
        body = {}
    if not isinstance(body, dict):
        body = {}
    error_code = body.get("error_code")
    if error_code is None and body.get("code") is not None:
        error_code = str(body["code"])
    return KakaoOAuthError(
        str(body.get("error") or body.get("msg") or "invalid_request"),
        error_code=error_code,
        description=body.get("error_description"),
        status=response.status_code,
    )
