"""UserStore(SQLite) — 공유 계약(store_contract)을 SQLite로 실행 + SQLite 고유 보안 게이트
+ 순수 함수 테스트(ADR-025 ⓒ/026 ⓔ/ⓕ).

공유 계약(양 어댑터 공통 동작)은 `tests/store_contract.py`, Postgres 실행은
`tests/test_postgres_store.py`. 여기 남는 것:
- SQLite 고유 보안 gate: SQLite **파일 원문**에 카카오 refresh/access token 평문 부재.
- store 무관 순수 함수: auth code TTL·CSPRNG.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path

import store_contract as contract

from app.auth.crypto import TokenCipher
from app.store import (
    AUTH_CODE_TTL_SECONDS,
    AuthCode,
    KakaoTokens,
    SqliteUserStore,
    generate_authorization_code,
    generate_state,
)

_UTC = timezone.utc


async def _store(tmp_path: Path) -> SqliteUserStore:
    cipher = TokenCipher(TokenCipher.generate_key())
    return await SqliteUserStore.create(str(tmp_path / "userstore.db"), cipher=cipher)


# --- 공유 계약(store_contract)을 SQLite 어댑터로 실행 -------------------------


async def test_kakao_tokens_roundtrip(tmp_path: Path) -> None:
    store = await _store(tmp_path)
    try:
        await contract.kakao_tokens_roundtrip(store)
    finally:
        await store.close()


async def test_get_missing_user_returns_none(tmp_path: Path) -> None:
    store = await _store(tmp_path)
    try:
        await contract.get_missing_user_returns_none(store)
    finally:
        await store.close()


async def test_save_kakao_tokens_upserts(tmp_path: Path) -> None:
    store = await _store(tmp_path)
    try:
        await contract.save_kakao_tokens_upserts(store)
    finally:
        await store.close()


async def test_delete_user_removes_tokens_and_codes(tmp_path: Path) -> None:
    store = await _store(tmp_path)
    try:
        await contract.delete_user_removes_tokens_and_codes(store)
    finally:
        await store.close()


async def test_auth_code_consume_returns_payload_then_gone(tmp_path: Path) -> None:
    store = await _store(tmp_path)
    try:
        await contract.auth_code_consume_returns_payload_then_gone(store)
    finally:
        await store.close()


async def test_auth_code_expired_is_rejected(tmp_path: Path) -> None:
    store = await _store(tmp_path)
    try:
        await contract.auth_code_expired_is_rejected(store)
    finally:
        await store.close()


async def test_consume_unknown_code_returns_none(tmp_path: Path) -> None:
    store = await _store(tmp_path)
    try:
        await contract.consume_unknown_code_returns_none(store)
    finally:
        await store.close()


async def test_concurrent_consume_only_one_wins(tmp_path: Path) -> None:
    store = await _store(tmp_path)
    try:
        await contract.concurrent_consume_only_one_wins(store)
    finally:
        await store.close()


async def test_pending_state_roundtrip_preserves_params(tmp_path: Path) -> None:
    store = await _store(tmp_path)
    try:
        await contract.pending_state_roundtrip_preserves_params(store)
    finally:
        await store.close()


async def test_pending_state_expired_is_rejected(tmp_path: Path) -> None:
    store = await _store(tmp_path)
    try:
        await contract.pending_state_expired_is_rejected(store)
    finally:
        await store.close()


async def test_concurrent_pending_consume_only_one_wins(tmp_path: Path) -> None:
    store = await _store(tmp_path)
    try:
        await contract.concurrent_pending_consume_only_one_wins(store)
    finally:
        await store.close()


# --- SQLite 고유 보안 gate: 파일 원문에 refresh/access 평문 부재 --------------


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


# --- 순수 함수(store 무관): auth code TTL·CSPRNG ----------------------------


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


def test_generate_state_and_code_are_csprng() -> None:
    a, b = generate_state(), generate_state()
    assert a != b
    assert len(a) >= 16
    c, d = generate_authorization_code(), generate_authorization_code()
    assert c != d
    assert len(c) >= 16
