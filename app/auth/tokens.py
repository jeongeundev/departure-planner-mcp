"""MCP access token(JWT) 발급·검증 — 우리 서버=OAuth AS 겸임(γ, ADR-026 ⓒ/ⓕ).

MCP access token = JWT(`aud`=우리 MCP 서버, `sub`=카카오 회원번호). 서명·`aud`로 검증하므로
access token 자체는 저장하지 않는다 — 매 tool 호출에서 검증 후 `sub`로 UserStore의 카카오
토큰을 조회한다. 서명=HS256 대칭(발급자=검증자=우리 서버라 대칭 충분, 외부 verifier 없어
RS256/JWKS는 과잉), 헤더에 `kid` 포함(키 회전 여지만 확보). TTL은 짧게(기본 1h) — 카카오
토큰 폐기가 우리 토큰에 반영되기까지의 지연 상한(스펙 Session Binding 보강, ADR-026 ⓖ①).

키는 배포 시 env 주입(ADR-026 ⓕ). 테스트·호출부는 생성자로 명시 주입한다(외부 의존 0).
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

import jwt

_ALG = "HS256"
DEFAULT_TTL_SECONDS = 3600  # 1h — 짧게(카카오 상태 폐기 반영 지연 상한, ADR-026 ⓖ①)
DEFAULT_REFRESH_TTL_SECONDS = 2592000  # 30d — 재인증 없이 유지 가능한 상한(카카오 refresh 수명 이내)

# 우리 발급 규약상 반드시 존재해야 하는 claim (누락 시 위조·비정상 토큰으로 거부).
_REQUIRED_CLAIMS = ("exp", "iat", "sub", "aud", "iss")

# 토큰 종류(`typ`) — access/refresh 혼동 방지. refresh JWT를 Bearer access로 제시하면
# verify()가 거부한다(refresh는 장수명이라 access로 통용되면 안 됨, ADR-026 ⓖ②).
_ACCESS_TYP = "access"
_REFRESH_TYP = "refresh"


class InvalidAccessToken(Exception):
    """MCP access token 검증 실패. `reason`으로 사유를 구분한다.

    이후 provider 계층(C1-3)이 표준 OAuth 에러(`invalid_token` 등)로 매핑할 수 있도록
    안정적인 사유 문자열을 제공한다: expired · audience_mismatch · issuer_mismatch ·
    bad_signature · invalid.
    """

    def __init__(self, reason: str, message: str | None = None) -> None:
        super().__init__(message or reason)
        self.reason = reason


@dataclass(frozen=True)
class AccessTokenClaims:
    """검증을 통과한 MCP access token의 claim."""

    subject: str  # 카카오 회원번호(sub) — UserStore 카카오 토큰 조회 키
    audience: str
    issuer: str
    issued_at: datetime  # tz-aware UTC
    expires_at: datetime  # tz-aware UTC
    scopes: tuple[str, ...] = ()


class AccessTokenIssuer:
    """MCP access token(JWT, HS256) 발급·검증기.

    발급자=검증자=우리 서버이므로 대칭키 하나로 mint/verify를 모두 수행한다.
    """

    def __init__(
        self,
        *,
        secret: str,
        audience: str,
        issuer: str,
        kid: str,
        ttl_seconds: int = DEFAULT_TTL_SECONDS,
        refresh_ttl_seconds: int = DEFAULT_REFRESH_TTL_SECONDS,
    ) -> None:
        if not secret:
            raise ValueError("secret is required")
        if ttl_seconds <= 0 or refresh_ttl_seconds <= 0:
            raise ValueError("ttl_seconds must be positive")
        self._secret = secret
        self._audience = audience
        self._issuer = issuer
        self._kid = kid
        self.ttl_seconds = ttl_seconds
        self.refresh_ttl_seconds = refresh_ttl_seconds

    def mint(
        self,
        subject: str,
        *,
        scopes: tuple[str, ...] = (),
        now: datetime | None = None,
    ) -> str:
        """`subject`(카카오 회원번호)에 대한 서명된 access token을 발급한다.

        `now`를 주면 그 시각 기준으로 iat/exp를 계산한다(테스트에서 만료 재현용).
        """
        return self._encode(
            subject, scopes=scopes, now=now, typ=_ACCESS_TYP, ttl_seconds=self.ttl_seconds
        )

    def mint_refresh(
        self,
        subject: str,
        *,
        scopes: tuple[str, ...] = (),
        now: datetime | None = None,
    ) -> str:
        """MCP refresh token(`typ=refresh` JWT)을 발급한다(장수명·self-encoding).

        회수 테이블이 없으므로 무효화는 `exchange_refresh_token`의 카카오 상태 실검증에 의존한다
        (불변식 B, ADR-026 ⓖ②). subject만 검증 가능하게 담고 저장하지 않는다.
        """
        return self._encode(
            subject,
            scopes=scopes,
            now=now,
            typ=_REFRESH_TYP,
            ttl_seconds=self.refresh_ttl_seconds,
        )

    def _encode(
        self,
        subject: str,
        *,
        scopes: tuple[str, ...],
        now: datetime | None,
        typ: str,
        ttl_seconds: int,
    ) -> str:
        issued = now or datetime.now(timezone.utc)
        if issued.tzinfo is None:
            issued = issued.replace(tzinfo=timezone.utc)
        expires = issued + timedelta(seconds=ttl_seconds)
        payload: dict[str, object] = {
            "sub": subject,
            "aud": self._audience,
            "iss": self._issuer,
            "iat": int(issued.timestamp()),
            "exp": int(expires.timestamp()),
            "typ": typ,
        }
        if scopes:
            payload["scope"] = " ".join(scopes)
        return jwt.encode(payload, self._secret, algorithm=_ALG, headers={"kid": self._kid})

    def verify(self, token: str) -> AccessTokenClaims:
        """access token을 검증하고 claim을 돌려준다. 실패 시 `InvalidAccessToken`.

        서명(HS256만 허용)·`aud`·`iss`·만료·필수 claim·`typ=access`를 모두 강제한다
        (refresh JWT를 Bearer로 제시하면 거부).
        """
        return self._decode(token, expected_typ=_ACCESS_TYP)

    def verify_refresh(self, token: str) -> AccessTokenClaims:
        """MCP refresh token(`typ=refresh`)을 검증한다. access token은 거부."""
        return self._decode(token, expected_typ=_REFRESH_TYP)

    def _decode(self, token: str, *, expected_typ: str) -> AccessTokenClaims:
        try:
            payload = jwt.decode(
                token,
                self._secret,
                algorithms=[_ALG],
                audience=self._audience,
                issuer=self._issuer,
                options={"require": list(_REQUIRED_CLAIMS)},
            )
        except jwt.ExpiredSignatureError as exc:
            raise InvalidAccessToken("expired", str(exc)) from exc
        except jwt.InvalidAudienceError as exc:
            raise InvalidAccessToken("audience_mismatch", str(exc)) from exc
        except jwt.InvalidIssuerError as exc:
            raise InvalidAccessToken("issuer_mismatch", str(exc)) from exc
        except jwt.InvalidSignatureError as exc:
            raise InvalidAccessToken("bad_signature", str(exc)) from exc
        except jwt.InvalidTokenError as exc:
            # 서명 없는 alg=none·필수 claim 누락·형식 오류 등 나머지 전부.
            raise InvalidAccessToken("invalid", str(exc)) from exc

        if payload.get("typ") != expected_typ:
            # access↔refresh 혼동 방지(예: refresh JWT를 Bearer access로 제시).
            raise InvalidAccessToken("invalid", f"expected typ={expected_typ}")

        scope = str(payload.get("scope") or "")
        return AccessTokenClaims(
            subject=str(payload["sub"]),
            audience=self._audience,
            issuer=self._issuer,
            issued_at=datetime.fromtimestamp(int(payload["iat"]), tz=timezone.utc),
            expires_at=datetime.fromtimestamp(int(payload["exp"]), tz=timezone.utc),
            scopes=tuple(scope.split()) if scope else (),
        )
