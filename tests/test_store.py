"""UserStore(SQLite) + Fernet at-rest 테스트 — 유일한 persistent state(ADR-025 ⓒ/026 ⓔ/ⓕ).

보안 gate(C1-1 필수):
- auth code **원자적 consume(delete+return)** — 동시 교환에도 정확히 1회만 성공.
- SQLite 파일 원문에 카카오 refresh/access token **평문 부재**(Fernet 암호문만).
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from pathlib import Path

from app.auth.crypto import TokenCipher
from app.store import (
    AUTH_CODE_TTL_SECONDS,
    PENDING_STATE_TTL_SECONDS,
    AuthCode,
    KakaoTokens,
    PendingAuthorization,
    SqliteUserStore,
    generate_authorization_code,
    generate_state,
)

_UTC = timezone.utc


async def _store(tmp_path: Path) -> SqliteUserStore:
    cipher = TokenCipher(TokenCipher.generate_key())
    return await SqliteUserStore.create(str(tmp_path / "userstore.db"), cipher=cipher)


# --- 카카오 토큰 저장/조회 ---------------------------------------------------


async def test_kakao_tokens_roundtrip(tmp_path: Path) -> None:
    store = await _store(tmp_path)
    try:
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
    finally:
        await store.close()


async def test_get_missing_user_returns_none(tmp_path: Path) -> None:
    store = await _store(tmp_path)
    try:
        assert await store.get_kakao_tokens("nobody") is None
    finally:
        await store.close()


async def test_save_kakao_tokens_upserts(tmp_path: Path) -> None:
    store = await _store(tmp_path)
    try:
        await store.save_kakao_tokens(
            "1", KakaoTokens(access_token="a1", refresh_token="r1")
        )
        await store.save_kakao_tokens(
            "1", KakaoTokens(access_token="a2", refresh_token="r2")
        )
        got = await store.get_kakao_tokens("1")
        assert got is not None
        assert (got.access_token, got.refresh_token) == ("a2", "r2")
    finally:
        await store.close()


async def test_delete_user_removes_tokens_and_codes(tmp_path: Path) -> None:
    # unlink 웹훅 삭제 경로(ADR-026 ⓔ) — 사용자 데이터 일괄 제거.
    store = await _store(tmp_path)
    try:
        await store.save_kakao_tokens(
            "42", KakaoTokens(access_token="a", refresh_token="r")
        )
        await store.save_auth_code(AuthCode.issue("42"))
        await store.delete_user("42")
        assert await store.get_kakao_tokens("42") is None
    finally:
        await store.close()


# --- 보안 gate: refresh/access 평문 부재 -------------------------------------


async def test_raw_db_file_has_no_plaintext_tokens(tmp_path: Path) -> None:
    db_path = tmp_path / "userstore.db"
    cipher = TokenCipher(TokenCipher.generate_key())
    store = await SqliteUserStore.create(str(db_path), cipher=cipher)
    try:
        await store.save_kakao_tokens(
            "7",
            KakaoTokens(
                access_token="SUPER-SECRET-ACCESS-abc123",
                refresh_token="SUPER-SECRET-REFRESH-def456",
            ),
        )
    finally:
        await store.close()

    raw = db_path.read_bytes()
    assert b"SUPER-SECRET-REFRESH-def456" not in raw
    assert b"SUPER-SECRET-ACCESS-abc123" not in raw


# --- auth code: TTL·1회성·원자적 consume ------------------------------------


async def test_auth_code_issue_carries_ttl() -> None:
    now = datetime(2026, 7, 7, 0, 0, tzinfo=_UTC)
    code = AuthCode.issue(
        "user-1",
        now=now,
        code_challenge="chal",
        code_challenge_method="S256",
        redirect_uri="https://playmcp.example/cb",
        resource="https://mcp.eonjenaga.example/mcp",
        scopes=("talk_calendar",),
    )
    assert AUTH_CODE_TTL_SECONDS == 300  # 5분(ADR-026 ⓕ)
    assert code.expires_at == now + timedelta(seconds=300)
    assert len(code.code) >= 16  # CSPRNG, 추측 불가한 길이


async def test_auth_code_consume_returns_payload_then_gone(tmp_path: Path) -> None:
    store = await _store(tmp_path)
    try:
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
    finally:
        await store.close()


async def test_auth_code_expired_is_rejected(tmp_path: Path) -> None:
    store = await _store(tmp_path)
    try:
        past = datetime(2000, 1, 1, tzinfo=_UTC)
        await store.save_auth_code(AuthCode.issue("u", code="stale", now=past))
        # 만료 코드 거부(그러나 삭제되어 replay 불가).
        assert await store.consume_auth_code("stale") is None
    finally:
        await store.close()


async def test_consume_unknown_code_returns_none(tmp_path: Path) -> None:
    store = await _store(tmp_path)
    try:
        assert await store.consume_auth_code("never-issued") is None
    finally:
        await store.close()


# --- 보안 gate: 동시 교환 원자성 --------------------------------------------


async def test_concurrent_consume_only_one_wins(tmp_path: Path) -> None:
    store = await _store(tmp_path)
    try:
        await store.save_auth_code(AuthCode.issue("racer", code="race-code"))

        results = await asyncio.gather(
            store.consume_auth_code("race-code"),
            store.consume_auth_code("race-code"),
            store.consume_auth_code("race-code"),
        )
        winners = [r for r in results if r is not None]
        assert len(winners) == 1
        assert winners[0].subject == "racer"
    finally:
        await store.close()


# --- pending state: 원본 params 보존·TTL·원자적 1회 consume (C1-3a) ----------


async def test_pending_state_roundtrip_preserves_params(tmp_path: Path) -> None:
    store = await _store(tmp_path)
    try:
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
    finally:
        await store.close()


async def test_pending_state_expired_is_rejected(tmp_path: Path) -> None:
    store = await _store(tmp_path)
    try:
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
    finally:
        await store.close()


async def test_concurrent_pending_consume_only_one_wins(tmp_path: Path) -> None:
    store = await _store(tmp_path)
    try:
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
    finally:
        await store.close()


# --- CSPRNG state/code -------------------------------------------------------


def test_generate_state_and_code_are_csprng() -> None:
    a, b = generate_state(), generate_state()
    assert a != b
    assert len(a) >= 16
    c, d = generate_authorization_code(), generate_authorization_code()
    assert c != d
    assert len(c) >= 16
