"""UserStore 어댑터 공유 계약 — SqliteUserStore·PostgresUserStore가 동일 동작을 만족하는지
검증한다(ADR-029 ⓓ 어댑터 파라미터화). 저장소 **동작**(토큰 roundtrip·원자적 1회 consume·
만료·삭제·동시성)만 담는다. 백엔드 고유 보안 게이트(raw 저장값 평문 부재)는 각 어댑터 테스트
파일에 둔다(SQLite=파일 바이트 / Postgres=컬럼 raw 값).

각 함수는 이미 생성된 `store`(UserStore + cipher)를 받는다. 어댑터별 test 파일이 store를
만들어 얇은 test 래퍼로 위임한다 — 단언 의미·값은 양 어댑터 공통.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone

from app.store import (
    PENDING_STATE_TTL_SECONDS,
    AuthCode,
    KakaoTokens,
    PendingAuthorization,
)

_UTC = timezone.utc


# --- 카카오 토큰 저장/조회 ---------------------------------------------------


async def kakao_tokens_roundtrip(store) -> None:
    await store.save_kakao_tokens(
        "9988",
        KakaoTokens(
            access_token="kakao-access-xyz",
            refresh_token="kakao-refresh-xyz",
            access_expires_at=datetime(2026, 7, 7, 12, 0, tzinfo=_UTC),
            scopes=("talk_calendar", "profile"),
        ),
    )
    got = await store.get_kakao_tokens("9988")
    assert got is not None
    assert got.access_token == "kakao-access-xyz"
    assert got.refresh_token == "kakao-refresh-xyz"
    assert got.scopes == ("talk_calendar", "profile")
    assert got.access_expires_at == datetime(2026, 7, 7, 12, 0, tzinfo=_UTC)


async def get_missing_user_returns_none(store) -> None:
    assert await store.get_kakao_tokens("nobody") is None


async def save_kakao_tokens_upserts(store) -> None:
    await store.save_kakao_tokens("1", KakaoTokens(access_token="a1", refresh_token="r1"))
    await store.save_kakao_tokens("1", KakaoTokens(access_token="a2", refresh_token="r2"))
    got = await store.get_kakao_tokens("1")
    assert got is not None
    assert (got.access_token, got.refresh_token) == ("a2", "r2")


async def delete_user_removes_tokens_and_codes(store) -> None:
    # unlink 웹훅 삭제 경로(ADR-026 ⓔ) — 사용자 데이터 일괄 제거.
    await store.save_kakao_tokens("42", KakaoTokens(access_token="a", refresh_token="r"))
    await store.save_auth_code(AuthCode.issue("42"))
    await store.delete_user("42")
    assert await store.get_kakao_tokens("42") is None


# --- auth code: TTL·1회성·원자적 consume ------------------------------------


async def auth_code_consume_returns_payload_then_gone(store) -> None:
    issued = AuthCode.issue(
        "user-9",
        code="fixed-code-123",
        code_challenge="chal",
        code_challenge_method="S256",
        redirect_uri="https://playmcp.example/cb",
        resource="https://mcp.eonjenaga.example/mcp",
        scopes=("talk_calendar",),
    )
    await store.save_auth_code(issued)

    first = await store.consume_auth_code("fixed-code-123")
    assert first is not None
    assert first.subject == "user-9"
    assert first.code_challenge == "chal"
    assert first.code_challenge_method == "S256"
    assert first.redirect_uri == "https://playmcp.example/cb"
    assert first.resource == "https://mcp.eonjenaga.example/mcp"
    assert first.scopes == ("talk_calendar",)

    # 1회성 — 재사용 거부.
    assert await store.consume_auth_code("fixed-code-123") is None


async def auth_code_expired_is_rejected(store) -> None:
    past = datetime(2000, 1, 1, tzinfo=_UTC)
    await store.save_auth_code(AuthCode.issue("u", code="stale", now=past))
    # 만료 코드 거부(그러나 삭제되어 replay 불가).
    assert await store.consume_auth_code("stale") is None


async def consume_unknown_code_returns_none(store) -> None:
    assert await store.consume_auth_code("never-issued") is None


async def concurrent_consume_only_one_wins(store) -> None:
    # 보안 게이트: 동시 교환에도 DELETE ... RETURNING이 정확히 1회만 성공.
    await store.save_auth_code(AuthCode.issue("racer", code="race-code"))

    results = await asyncio.gather(
        store.consume_auth_code("race-code"),
        store.consume_auth_code("race-code"),
        store.consume_auth_code("race-code"),
    )
    winners = [r for r in results if r is not None]
    assert len(winners) == 1
    assert winners[0].subject == "racer"


# --- pending state: 원본 params 보존·TTL·원자적 1회 consume ------------------


async def pending_state_roundtrip_preserves_params(store) -> None:
    now = datetime(2026, 7, 7, 0, 0, tzinfo=_UTC)
    await store.save_pending_state(
        PendingAuthorization.issue(
            "our-state-1",
            code_challenge="chal",
            redirect_uri="https://playmcp.example/cb",
            now=now,
            resource="https://mcp.eonjenaga.example/mcp",
            scopes=("talk_calendar",),
            client_state="playmcp-orig",
        )
    )
    got = await store.consume_pending_state("our-state-1", now=now)
    assert got is not None
    assert got.code_challenge == "chal"
    assert got.redirect_uri == "https://playmcp.example/cb"
    assert got.resource == "https://mcp.eonjenaga.example/mcp"
    assert got.scopes == ("talk_calendar",)
    assert got.client_state == "playmcp-orig"
    assert got.expires_at == now + timedelta(seconds=PENDING_STATE_TTL_SECONDS)
    # 1회성 — 재사용 거부.
    assert await store.consume_pending_state("our-state-1", now=now) is None


async def pending_state_expired_is_rejected(store) -> None:
    past = datetime(2000, 1, 1, tzinfo=_UTC)
    await store.save_pending_state(
        PendingAuthorization.issue(
            "stale-state",
            code_challenge="c",
            redirect_uri="https://playmcp.example/cb",
            now=past,
        )
    )
    assert await store.consume_pending_state("stale-state") is None


async def concurrent_pending_consume_only_one_wins(store) -> None:
    await store.save_pending_state(
        PendingAuthorization.issue(
            "race-state", code_challenge="c", redirect_uri="https://playmcp.example/cb"
        )
    )
    results = await asyncio.gather(
        store.consume_pending_state("race-state"),
        store.consume_pending_state("race-state"),
        store.consume_pending_state("race-state"),
    )
    assert len([r for r in results if r is not None]) == 1
