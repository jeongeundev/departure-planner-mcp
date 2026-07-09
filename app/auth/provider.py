"""OAuth Authorization Server provider — 우리 서버가 AS 겸임(γ, ADR-026 ⓐ/ⓑ/ⓕ/ⓖ).

SDK(`mcp` 1.28.1) `OAuthAuthorizationServerProvider` 프로토콜을 구조적으로 구현한다.
카카오는 upstream identity provider(뒷단 로그인)로만 위임하고, PlayMCP↔우리 서버 사이의
OAuth AS 역할(state·auth code·JWT)은 우리가 맡는다. 이 클래스는 C1-1(UserStore·JWT)·
C1-2(KakaoOAuthClient)를 **생성자 주입으로 조립**하는 오케스트레이터다(env·라우트 등록 없음).

SDK가 이미 수행하는 검증(직접 구현 안 함):
  - `/token`에서 **PKCE S256 검증**(sha256(code_verifier)==code_challenge, 불일치 →
    invalid_grant) 및 redirect_uri 왕복 일치(→ invalid_request). 우리는 auth code에 그 값을
    **보존**해 되돌려줄 뿐이다.

client 모델 = **정적 단일 client**(스모크 §90: PlayMCP 등록 폼의 client_id/secret은 우리가
정한 값, DCR 아님·실인증은 PKCE). 따라서 client store 테이블이 없고, SDK가 요구하는 곳마다
`self._client_id`·`redirect_uri_provided_explicitly=True`를 상수로 공급한다.

플로우(카카오 왕복):
  authorize(C1-3a)   PlayMCP → /authorize → 우리 CSPRNG state 저장(원본 AuthorizationParams
                     매핑, TTL 10분) → 카카오 authorize URL 반환.
  /kakao/callback(C1-3a)  카카오 code 교환 → 회원번호·토큰 획득 → UserStore 저장 → 우리 auth
                     code 발급(원본 params 승계) → PlayMCP redirect_uri로 302.
  /token(C1-3b)      load→(SDK PKCE)→exchange: 원자적 consume + 우리 JWT 발급.
  refresh(C1-3b)     카카오 토큰 상태 실검증 → 실패 시 invalid_grant.

⚠️ **불변식(B, ADR-026 ⓖ②)**: 우리 refresh token은 `typ=refresh` JWT self-encoding이라
**회수(revocation) 테이블이 없다.** 그러므로 `exchange_refresh_token`이 매번 수행하는 **카카오
토큰 상태 실검증(refresh/access_token_info)이 유일한 무효화 경로**다 — unlink·revoke 후 우리
refresh JWT가 살아 있어도 이 실검증이 `invalid_grant`로 끊어 토큰 잔존 갭을 막는다. 이 검증은
**절대 스킵·캐시하지 않는다**(스킵/캐시하는 순간 폐기된 카카오 계정이 우리 토큰으로 되살아난다).
"""

from __future__ import annotations

import hmac
from datetime import datetime, timedelta, timezone
from typing import Mapping

from pydantic import AnyUrl

from app.auth.tokens import AccessTokenIssuer, InvalidAccessToken
from app.services.kakao_oauth_client import KakaoOAuthClient, KakaoOAuthError
from app.store import (
    PENDING_STATE_TTL_SECONDS,
    AuthCode,
    KakaoTokens,
    PendingAuthorization,
    UserStore,
    generate_state,
)
from mcp.server.auth.provider import (
    AccessToken,
    AuthorizationCode,
    AuthorizationParams,
    RefreshToken,
    TokenError,
    construct_redirect_uri,
)
from mcp.shared.auth import OAuthClientInformationFull, OAuthToken

DEFAULT_KAKAO_AUTHORIZE_ENDPOINT = "https://kauth.kakao.com/oauth/authorize"

_UTC = timezone.utc


def _utcnow() -> datetime:
    return datetime.now(_UTC)


class CallbackError(Exception):
    """`/kakao/callback`을 redirect로 완료할 수 없을 때(리다이렉트 대상 미상).

    원본 redirect_uri는 pending state에만 있으므로, state가 없거나 불일치·재사용·TTL 만료로
    consume에 실패하면 돌려보낼 곳을 모른다 → 라우트는 이를 400 에러 페이지로 응답한다(위조
    콜백에 열린 리다이렉터가 되지 않도록). 정상 state에서의 사용자 거부·카카오 에러는 예외가
    아니라 표준 OAuth 에러 redirect로 처리한다(아래 resolve_kakao_callback).
    """


class KakaoOAuthProvider:
    """OAuthAuthorizationServerProvider 구현(정적 단일 client·카카오 upstream 위임)."""

    def __init__(
        self,
        *,
        kakao: KakaoOAuthClient,
        issuer: AccessTokenIssuer,
        store: UserStore,
        client_id: str,
        client_secret: str | None,
        redirect_uris: tuple[str, ...],
        kakao_client_id: str,
        callback_url: str,
        kakao_authorize_endpoint: str = DEFAULT_KAKAO_AUTHORIZE_ENDPOINT,
        kakao_scopes: tuple[str, ...] = (),
        client_scopes: tuple[str, ...] = (),
        unlink_admin_key: str | None = None,
        pending_ttl_seconds: int = PENDING_STATE_TTL_SECONDS,
        clock=_utcnow,
    ) -> None:
        if not redirect_uris:
            raise ValueError("redirect_uris is required (정적 단일 client)")
        self._kakao = kakao
        self._unlink_admin_key = unlink_admin_key
        self._issuer = issuer
        self._store = store
        self._client_id = client_id
        self._kakao_client_id = kakao_client_id
        self._callback_url = callback_url
        self._kakao_authorize_endpoint = kakao_authorize_endpoint.rstrip("/")
        self._kakao_scopes = kakao_scopes
        self._pending_ttl = pending_ttl_seconds
        self._clock = clock
        self._client_info = OAuthClientInformationFull(
            client_id=client_id,
            client_secret=client_secret,
            redirect_uris=[AnyUrl(u) for u in redirect_uris],
            # SDK가 client 자격을 form body에서 읽도록 고정한다. PlayMCP의 Basic 헤더는
            # BasicAuthFormMiddleware가 form으로 투영하므로 단일 경로로 수렴한다(ADR-026 ⓓ).
            token_endpoint_auth_method="client_secret_post",
            # PlayMCP가 요청하는 scope(예: calendar)를 client에 등록해야 SDK가 /authorize에서
            # 통과시킨다(validate_scope: 요청 scope ⊆ client.scope). 미등록 시 invalid_scope.
            # /mcp 강제는 별개(AuthSettings.required_scopes=[]) — 등록≠강제(ADR-026, 결정3).
            scope=" ".join(client_scopes) if client_scopes else None,
        )

    # --- client (정적 단일) --------------------------------------------------

    async def get_client(self, client_id: str) -> OAuthClientInformationFull | None:
        return self._client_info if client_id == self._client_id else None

    async def register_client(self, client_info: OAuthClientInformationFull) -> None:
        # DCR 비활성 — client는 정적 등록(스모크 §90). SDK ClientRegistrationOptions로도 차단한다.
        raise NotImplementedError("dynamic client registration is disabled")

    # --- /authorize → 카카오 redirect (C1-3a) --------------------------------

    async def authorize(
        self, client: OAuthClientInformationFull, params: AuthorizationParams
    ) -> str:
        """우리 state를 발급·저장하고 카카오 로그인 URL을 돌려준다.

        원본 AuthorizationParams(PKCE code_challenge·redirect_uri·resource·scopes·client
        state)는 카카오 왕복을 넘어 살아남아야 하므로 pending state로 저장한다(ADR-026 ⓖ).
        """
        state = generate_state()
        pending = PendingAuthorization.issue(
            state,
            code_challenge=params.code_challenge,
            redirect_uri=str(params.redirect_uri),
            now=self._clock(),
            ttl_seconds=self._pending_ttl,
            resource=params.resource,
            scopes=tuple(params.scopes or ()),
            client_state=params.state,
        )
        await self._store.save_pending_state(pending)
        return self._kakao_authorize_url(state)

    def _kakao_authorize_url(self, state: str) -> str:
        query: dict[str, str] = {
            "response_type": "code",
            "client_id": self._kakao_client_id,  # 카카오 REST 키(우리 client_id 아님)
            "redirect_uri": self._callback_url,  # 카카오 콘솔 등록 = 우리 /kakao/callback
            "state": state,
        }
        if self._kakao_scopes:
            query["scope"] = " ".join(self._kakao_scopes)
        return construct_redirect_uri(self._kakao_authorize_endpoint, **query)

    # --- /kakao/callback → auth code 발급 (C1-3a) ----------------------------

    async def resolve_kakao_callback(
        self, params: Mapping[str, str], *, now: datetime | None = None
    ) -> str:
        """카카오 콜백을 처리하고 PlayMCP redirect_uri로 보낼 절대 URL을 돌려준다.

        성공: <redirect_uri>?code=<우리 auth code>&state=<원본 client state>
        거부·에러: <redirect_uri>?error=<access_denied|server_error>&state=<원본 client state>
        state를 attribute할 수 없으면(누락·불일치·재사용·만료) CallbackError(라우트가 400).
        """
        moment = now or self._clock()
        state = params.get("state")
        if not state:
            raise CallbackError("missing state")
        pending = await self._store.consume_pending_state(state, now=moment)
        if pending is None:
            # 불일치·재사용·TTL 만료 — 돌려보낼 redirect_uri 미상.
            raise CallbackError("unknown or expired state")

        error = params.get("error")
        if error:
            # 사용자 거부·카카오 에러 → 카카오 토큰 교환을 수행하지 않고 표준 OAuth 에러로 반송.
            mapped = "access_denied" if error == "access_denied" else "server_error"
            return self._callback_redirect(pending, error=mapped)

        code = params.get("code")
        if not code:
            return self._callback_redirect(pending, error="invalid_request")

        try:
            token = await self._kakao.exchange_code(code, redirect_uri=self._callback_url)
            info = await self._kakao.access_token_info(token.access_token)
        except KakaoOAuthError:
            # 코드 교환·회원번호 조회 실패 → 완료 불가(카카오 토큰 원문은 로그하지 않는다).
            return self._callback_redirect(pending, error="server_error")

        subject = info.member_id
        await self._store.save_kakao_tokens(
            subject,
            KakaoTokens(
                access_token=token.access_token,
                refresh_token=token.refresh_token or "",  # code 교환 응답엔 항상 존재
                access_expires_at=moment + timedelta(seconds=token.expires_in),
                scopes=tuple(token.scope.split()) if token.scope else (),
                updated_at=moment,
            ),
        )
        auth_code = AuthCode.issue(
            subject,
            now=moment,
            code_challenge=pending.code_challenge,
            code_challenge_method="S256",  # SDK가 /token에서 S256 검증
            redirect_uri=pending.redirect_uri,
            resource=pending.resource,
            scopes=pending.scopes,
        )
        await self._store.save_auth_code(auth_code)
        return self._callback_redirect(pending, code=auth_code.code)

    def _callback_redirect(
        self, pending: PendingAuthorization, *, code: str | None = None, error: str | None = None
    ) -> str:
        # construct_redirect_uri는 None 파라미터를 생략한다(code/error 중 하나만 실린다).
        return construct_redirect_uri(
            pending.redirect_uri, code=code, error=error, state=pending.client_state
        )

    # --- /token exchange (C1-3b) ---------------------------------------------

    async def load_authorization_code(
        self, client: OAuthClientInformationFull, authorization_code: str
    ) -> AuthorizationCode | None:
        """auth code를 **읽기만** 한다(consume 안 함 — SDK가 이 뒤 PKCE·redirect 검증).

        원본 params(code_challenge·redirect_uri·resource)를 SDK `AuthorizationCode`로 승계한다.
        client_id·redirect_uri_provided_explicitly는 정적 단일 client 상수로 공급한다.
        """
        ac = await self._store.get_auth_code(authorization_code)
        if ac is None or ac.redirect_uri is None:
            return None
        return AuthorizationCode(
            code=ac.code,
            scopes=list(ac.scopes),
            expires_at=ac.expires_at.timestamp(),
            client_id=self._client_id,
            code_challenge=ac.code_challenge or "",
            redirect_uri=AnyUrl(ac.redirect_uri),
            redirect_uri_provided_explicitly=True,  # PlayMCP는 항상 명시 전달(정적 client)
            resource=ac.resource,
            subject=ac.subject,
        )

    async def exchange_authorization_code(
        self, client: OAuthClientInformationFull, authorization_code: AuthorizationCode
    ) -> OAuthToken:
        """auth code를 **원자적으로 consume** 하고, 성공 확인 후에만 우리 JWT를 발급한다.

        consume(delete+return)이 실제로 행을 돌려준 경우에만 토큰을 mint한다 — 동시 교환에도
        정확히 1회만 성공하고(원자성), consume 결과를 subject/scope의 유일 출처로 삼는다.
        """
        consumed = await self._store.consume_auth_code(
            authorization_code.code, now=self._clock()
        )
        if consumed is None:
            # 이미 사용됨·만료·부재 — consume 성공 전에는 절대 JWT를 발급하지 않는다.
            raise TokenError("invalid_grant", "authorization code already used or expired")

        return self._grant(consumed.subject, consumed.scopes)

    async def load_refresh_token(
        self, client: OAuthClientInformationFull, refresh_token: str
    ) -> RefreshToken | None:
        """우리 refresh JWT(`typ=refresh`)를 검증해 RefreshToken으로 매핑한다(저장 조회 없음)."""
        try:
            claims = self._issuer.verify_refresh(refresh_token)
        except InvalidAccessToken:
            return None
        return RefreshToken(
            token=refresh_token,
            client_id=self._client_id,
            scopes=list(claims.scopes),
            expires_at=int(claims.expires_at.timestamp()),
            subject=claims.subject,
        )

    async def exchange_refresh_token(
        self,
        client: OAuthClientInformationFull,
        refresh_token: RefreshToken,
        scopes: list[str],
    ) -> OAuthToken:
        """MCP 토큰을 회전하되, **매 요청 카카오 토큰 상태를 실검증**한다(불변식 B).

        회수 테이블이 없으므로 이 실검증이 유일한 무효화 경로다 — 스킵·캐시 없이 카카오 refresh를
        실제 수행하고, 실패(unlink·revoke)면 `invalid_grant`로 거부한다(ADR-026 ⓖ②). 성공 시
        카카오 토큰을 갱신하는데, **응답에 refresh_token이 없으면 기존 값을 유지**한다.
        """
        subject = refresh_token.subject
        stored = await self._store.get_kakao_tokens(subject) if subject else None
        if stored is None:
            raise TokenError("invalid_grant", "no linked kakao account")

        try:
            refreshed = await self._kakao.refresh(stored.refresh_token)
        except KakaoOAuthError as exc:
            # unlink·revoke 등으로 카카오 토큰이 무효 → 우리 토큰도 여기서 끊는다.
            raise TokenError("invalid_grant", "kakao token is no longer valid") from exc

        now = self._clock()
        await self._store.save_kakao_tokens(
            subject,
            KakaoTokens(
                access_token=refreshed.access_token,
                refresh_token=refreshed.refresh_token or stored.refresh_token,  # 누락 시 유지
                access_expires_at=now + timedelta(seconds=refreshed.expires_in),
                scopes=tuple(refreshed.scope.split()) if refreshed.scope else stored.scopes,
                updated_at=now,
            ),
        )
        return self._grant(subject, tuple(scopes), now=now)

    def _grant(
        self, subject: str, scopes: tuple[str, ...], *, now: datetime | None = None
    ) -> OAuthToken:
        """subject에 대한 MCP access+refresh JWT 한 벌을 발급한다(토큰 회전 공통)."""
        moment = now or self._clock()
        access = self._issuer.mint(subject, scopes=scopes, now=moment)
        refresh = self._issuer.mint_refresh(subject, scopes=scopes, now=moment)
        return OAuthToken(
            access_token=access,
            token_type="Bearer",
            expires_in=self._issuer.ttl_seconds,
            scope=" ".join(scopes) if scopes else None,
            refresh_token=refresh,
        )

    # --- Bearer 검증(/mcp 게이트) + 삭제 경로 (C1-4) --------------------------

    async def load_access_token(self, token: str) -> AccessToken | None:
        """SDK가 매 `/mcp` 요청에서 호출하는 Bearer 검증(ProviderTokenVerifier 경유).

        우리 access JWT를 검증(서명·aud·iss·만료·typ=access)해 SDK `AccessToken`으로 매핑한다.
        `subject`에 카카오 회원번호를 실어야 AuthContext(`get_access_token().subject`)로 호출
        시점 사용자 해석이 성립한다(C2 `KakaoTalkCalendarSource` seam, ADR-026 ⓒ). 검증 실패는
        예외가 아니라 `None`으로 돌려준다 — SDK가 401(refresh JWT를 Bearer로 제시해도 거부).
        """
        try:
            claims = self._issuer.verify(token)
        except InvalidAccessToken:
            return None
        return AccessToken(
            token=token,
            client_id=self._client_id,
            scopes=list(claims.scopes),
            expires_at=int(claims.expires_at.timestamp()),
            subject=claims.subject,
        )

    def check_unlink_authorization(self, authorization_header: str | None) -> bool:
        """카카오 unlink 웹훅의 진위 검증(ADR-026 ⓔ 보강).

        카카오는 웹훅에 `Authorization: KakaoAK <대표 어드민 키>`를 실어 보낸다. 이 값이 우리
        앱의 대표 어드민 키와 **상수시간 비교**로 일치할 때만 True. 대표 어드민 키가 미설정(None)
        이면 검증 불가 → **fail-closed(False)**. 위조·누락 요청이 삭제(handle_unlink)에 도달하지
        못하도록 라우트가 이 게이트를 먼저 통과시킨다(무인증 파괴적 엔드포인트 방지).
        """
        if not self._unlink_admin_key or not authorization_header:
            return False
        prefix = "KakaoAK "
        if not authorization_header.startswith(prefix):
            return False
        presented = authorization_header[len(prefix):].strip()
        return hmac.compare_digest(presented, self._unlink_admin_key)

    async def handle_unlink(self, subject: str) -> None:
        """카카오 unlink 웹훅 삭제 경로(ADR-026 ⓔ) — 저장한 카카오 토큰·미교환 auth code 제거.

        웹훅 payload의 `user_id`(=회원번호=`subject`)로 호출한다. 우리 refresh JWT는 회수
        테이블이 없어(불변식 B) 살아 있어도, 카카오 토큰이 사라지면 `exchange_refresh_token`의
        실검증이 `invalid_grant`로 끊는다 — 여기서는 저장분만 지운다. 없는 사용자여도 안전(멱등).
        """
        await self._store.delete_user(subject)

    async def revoke_token(self, token) -> None:
        # RFC 7009 `/revoke` 엔드포인트용 — 우리는 revocation_options를 켜지 않아 마운트되지
        # 않으므로 호출 경로가 없다(삭제는 handle_unlink가 담당). 활성화 시 C 이후 구현.
        raise NotImplementedError("/revoke is not enabled (deletion via handle_unlink)")
