"""UserStore(Postgres/asyncpg) — 공유 계약(store_contract)을 실 Postgres로 실행 + Postgres
고유 보안 게이트 + timestamptz 왕복(ADR-029 V5).

실 Postgres는 testcontainers로 일회성 기동한다(Docker 필요). SQL 방언(파라미터 $1·ON CONFLICT·
DELETE RETURNING)과 원자성(동시 consume 1승)을 SQLite와 동일 계약으로 실검증한다.
※ Supabase SDK/프로젝트 없이 순수 asyncpg + 표준 Postgres로만 검증(ADR-029: 어댑터는 벤더 중립).
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import asyncpg
import pytest
import store_contract as contract
from testcontainers.postgres import PostgresContainer

from app.auth.crypto import TokenCipher
from app.store import KakaoTokens
from app.store_postgres import PostgresUserStore

_UTC = timezone.utc

_TRUNCATE = (
    "TRUNCATE userstore.kakao_tokens, userstore.auth_codes, userstore.pending_states"
)


@pytest.fixture(scope="session")
def pg_dsn():
    """세션당 일회성 Postgres 컨테이너 → asyncpg DSN. Docker 없으면 오류로 드러난다(우회 금지)."""
    with PostgresContainer("postgres:16-alpine") as pg:
        host = pg.get_container_host_ip()
        port = pg.get_exposed_port(5432)
        yield f"postgresql://{pg.username}:{pg.password}@{host}:{port}/{pg.dbname}"


async def _store(pg_dsn: str) -> PostgresUserStore:
    """스키마 보장 후 3테이블을 비운 새 store(테스트 간 격리)."""
    cipher = TokenCipher(TokenCipher.generate_key())
    store = await PostgresUserStore.create(pg_dsn, cipher=cipher)
    conn = await asyncpg.connect(pg_dsn)
    try:
        await conn.execute(_TRUNCATE)
    finally:
        await conn.close()
    return store


# --- 공유 계약(store_contract)을 Postgres 어댑터로 실행 ----------------------


async def test_pg_kakao_tokens_roundtrip(pg_dsn: str) -> None:
    store = await _store(pg_dsn)
    try:
        await contract.kakao_tokens_roundtrip(store)
    finally:
        await store.close()


async def test_pg_get_missing_user_returns_none(pg_dsn: str) -> None:
    store = await _store(pg_dsn)
    try:
        await contract.get_missing_user_returns_none(store)
    finally:
        await store.close()


async def test_pg_save_kakao_tokens_upserts(pg_dsn: str) -> None:
    store = await _store(pg_dsn)
    try:
        await contract.save_kakao_tokens_upserts(store)
    finally:
        await store.close()


async def test_pg_delete_user_removes_tokens_and_codes(pg_dsn: str) -> None:
    store = await _store(pg_dsn)
    try:
        await contract.delete_user_removes_tokens_and_codes(store)
    finally:
        await store.close()


async def test_pg_auth_code_consume_returns_payload_then_gone(pg_dsn: str) -> None:
    store = await _store(pg_dsn)
    try:
        await contract.auth_code_consume_returns_payload_then_gone(store)
    finally:
        await store.close()


async def test_pg_auth_code_expired_is_rejected(pg_dsn: str) -> None:
    store = await _store(pg_dsn)
    try:
        await contract.auth_code_expired_is_rejected(store)
    finally:
        await store.close()


async def test_pg_consume_unknown_code_returns_none(pg_dsn: str) -> None:
    store = await _store(pg_dsn)
    try:
        await contract.consume_unknown_code_returns_none(store)
    finally:
        await store.close()


async def test_pg_concurrent_consume_only_one_wins(pg_dsn: str) -> None:
    # 풀(진짜 병렬) + Postgres 행락으로 DELETE ... RETURNING이 1회만 성공.
    store = await _store(pg_dsn)
    try:
        await contract.concurrent_consume_only_one_wins(store)
    finally:
        await store.close()


async def test_pg_pending_state_roundtrip_preserves_params(pg_dsn: str) -> None:
    store = await _store(pg_dsn)
    try:
        await contract.pending_state_roundtrip_preserves_params(store)
    finally:
        await store.close()


async def test_pg_pending_state_expired_is_rejected(pg_dsn: str) -> None:
    store = await _store(pg_dsn)
    try:
        await contract.pending_state_expired_is_rejected(store)
    finally:
        await store.close()


async def test_pg_concurrent_pending_consume_only_one_wins(pg_dsn: str) -> None:
    store = await _store(pg_dsn)
    try:
        await contract.concurrent_pending_consume_only_one_wins(store)
    finally:
        await store.close()


# --- Postgres 고유 보안 gate: raw 저장값에 평문 부재 -------------------------


async def test_pg_raw_stored_value_has_no_plaintext_tokens(pg_dsn: str) -> None:
    store = await _store(pg_dsn)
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

    # 별도 커넥션으로 raw 컬럼값을 직접 읽어 Fernet 암호문(평문 미포함)인지 확인.
    conn = await asyncpg.connect(pg_dsn)
    try:
        row = await conn.fetchrow(
            "SELECT access_token, refresh_token FROM userstore.kakao_tokens WHERE subject=$1",
            "7",
        )
    finally:
        await conn.close()
    assert row is not None
    assert "SUPER-SECRET-ACCESS-abc123" not in row["access_token"]
    assert "SUPER-SECRET-REFRESH-def456" not in row["refresh_token"]


# --- timestamptz aware UTC 왕복 ---------------------------------------------


async def test_pg_timestamptz_aware_utc_roundtrip(pg_dsn: str) -> None:
    store = await _store(pg_dsn)
    try:
        exp = datetime(2026, 7, 7, 12, 0, tzinfo=_UTC)
        await store.save_kakao_tokens(
            "tz", KakaoTokens(access_token="a", refresh_token="r", access_expires_at=exp)
        )
        got = await store.get_kakao_tokens("tz")
        assert got is not None
        assert got.access_expires_at == exp
        assert got.access_expires_at.tzinfo is not None  # aware
        assert got.access_expires_at.utcoffset() == timedelta(0)  # UTC
    finally:
        await store.close()
