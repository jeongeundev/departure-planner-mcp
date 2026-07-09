"""MCP access token(JWT) 발급·검증 테스트 — 우리 서버=OAuth AS 겸임(γ, ADR-026 ⓒ/ⓕ).

보안 gate(C1-1 필수): `aud` 불일치·만료·서명 위조를 **거부**하고, TTL이 짧음(≤1h)을 단언한다.
서명=HS256 대칭, 헤더에 `kid` 포함(회전 여지).
"""

from __future__ import annotations

import base64
import json
from datetime import datetime, timezone

import jwt
import pytest

from app.auth.tokens import (
    DEFAULT_REFRESH_TTL_SECONDS,
    DEFAULT_TTL_SECONDS,
    AccessTokenIssuer,
    InvalidAccessToken,
)

_SECRET = "test-hs256-secret-not-a-real-key"
_AUD = "https://mcp.eonjenaga.example/mcp"
_ISS = "https://mcp.eonjenaga.example"
_KID = "k1"


def _issuer(**overrides: object) -> AccessTokenIssuer:
    kwargs: dict[str, object] = {
        "secret": _SECRET,
        "audience": _AUD,
        "issuer": _ISS,
        "kid": _KID,
    }
    kwargs.update(overrides)
    return AccessTokenIssuer(**kwargs)  # type: ignore[arg-type]


def test_mint_verify_roundtrip_carries_subject_and_claims() -> None:
    issuer = _issuer()
    token = issuer.mint("kakao-1234567890")

    claims = issuer.verify(token)

    assert claims.subject == "kakao-1234567890"
    assert claims.audience == _AUD
    assert claims.issuer == _ISS
    # exp - iat 는 정확히 TTL.
    assert (claims.expires_at - claims.issued_at).total_seconds() == DEFAULT_TTL_SECONDS


def test_default_ttl_is_short() -> None:
    # 카카오 access(~6h)보다 충분히 짧게 — 토큰 폐기 반영 지연 상한(ADR-026 ⓖ①).
    assert DEFAULT_TTL_SECONDS <= 3600
    assert _issuer().ttl_seconds <= 3600


def test_header_carries_kid() -> None:
    token = _issuer().mint("kakao-1")
    header = jwt.get_unverified_header(token)
    assert header["kid"] == _KID
    assert header["alg"] == "HS256"


def test_scopes_roundtrip() -> None:
    issuer = _issuer()
    token = issuer.mint("kakao-1", scopes=("calendar.read", "calendar.write"))
    claims = issuer.verify(token)
    assert claims.scopes == ("calendar.read", "calendar.write")


# --- 보안 gate: 거부 ---------------------------------------------------------


def test_reject_audience_mismatch() -> None:
    minted = _issuer().mint("kakao-1")
    # 같은 서명키, 다른 audience 로 검증 → aud 불일치 거부.
    other = _issuer(audience="https://someone-else.example/mcp")
    with pytest.raises(InvalidAccessToken) as exc:
        other.verify(minted)
    assert exc.value.reason == "audience_mismatch"


def test_reject_expired() -> None:
    issuer = _issuer()
    # 과거 시각으로 발급 → exp 도 과거 → 현재 검증 시 만료.
    past = datetime(2000, 1, 1, tzinfo=timezone.utc)
    token = issuer.mint("kakao-1", now=past)
    with pytest.raises(InvalidAccessToken) as exc:
        issuer.verify(token)
    assert exc.value.reason == "expired"


def test_reject_forged_signature() -> None:
    minted = _issuer().mint("kakao-1")
    # 다른 비밀키로 검증 → 서명 위조로 거부.
    forged_verifier = _issuer(secret="a-different-secret-also-32-bytes-long!!")
    with pytest.raises(InvalidAccessToken) as exc:
        forged_verifier.verify(minted)
    assert exc.value.reason == "bad_signature"


def test_reject_tampered_payload() -> None:
    token = _issuer().mint("kakao-1")
    header, payload, sig = token.split(".")
    # payload 를 다른 sub 로 바꿔치기 → 서명 불일치.
    forged_payload = (
        base64.urlsafe_b64encode(json.dumps({"sub": "attacker"}).encode())
        .rstrip(b"=")
        .decode()
    )
    tampered = ".".join([header, forged_payload, sig])
    with pytest.raises(InvalidAccessToken):
        _issuer().verify(tampered)


def test_reject_alg_none_attack() -> None:
    # alg=none 서명 없는 토큰 위조 → HS256 만 허용하므로 거부.
    forged = jwt.encode(
        {"sub": "attacker", "aud": _AUD, "iss": _ISS, "iat": 0, "exp": 9999999999},
        key="",
        algorithm="none",
    )
    with pytest.raises(InvalidAccessToken):
        _issuer().verify(forged)


def test_reject_missing_required_claim() -> None:
    # sub 없는 토큰(우리 발급 규약 위반) → 거부.
    bad = jwt.encode(
        {"aud": _AUD, "iss": _ISS, "iat": 0, "exp": 9999999999},
        _SECRET,
        algorithm="HS256",
    )
    with pytest.raises(InvalidAccessToken):
        _issuer().verify(bad)


def test_empty_secret_rejected_at_construction() -> None:
    with pytest.raises(ValueError):
        _issuer(secret="")


# --- refresh token(typ=refresh) + access↔refresh 혼동 방지 (C1-3b) ----------


def test_refresh_mint_verify_roundtrip() -> None:
    issuer = _issuer()
    token = issuer.mint_refresh("kakao-1", scopes=("calendar.read",))
    claims = issuer.verify_refresh(token)
    assert claims.subject == "kakao-1"
    assert claims.scopes == ("calendar.read",)


def test_refresh_ttl_is_longer_than_access() -> None:
    # refresh는 재인증 없이 유지되는 상한이라 access보다 길다.
    assert DEFAULT_REFRESH_TTL_SECONDS > DEFAULT_TTL_SECONDS
    issuer = _issuer()
    refresh = issuer.verify_refresh(issuer.mint_refresh("u"))
    assert (refresh.expires_at - refresh.issued_at).total_seconds() == DEFAULT_REFRESH_TTL_SECONDS


def test_access_verify_rejects_refresh_token() -> None:
    # refresh JWT를 Bearer access로 제시 → typ 불일치로 거부(장수명 토큰 오용 차단).
    issuer = _issuer()
    refresh = issuer.mint_refresh("kakao-1")
    with pytest.raises(InvalidAccessToken):
        issuer.verify(refresh)


def test_refresh_verify_rejects_access_token() -> None:
    issuer = _issuer()
    access = issuer.mint("kakao-1")
    with pytest.raises(InvalidAccessToken):
        issuer.verify_refresh(access)
