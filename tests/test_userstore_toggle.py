"""UserStore 어댑터 토글 + fail-fast (P1b, ADR-029 ⓓ).

`create_auth_wiring`/`_create_user_store`가 env로 프로덕션(Postgres)·개발(SQLite) 어댑터를
고르는지 검증한다. 실제 Postgres 접속 없이(monkeypatch) 조립만 확인한다 — egress·live 금지.

- 익명 모드(MCP_ISSUER_URL 미설정)는 기존대로 None(토글 무관).
- auth on + USERSTORE_DB_URL 없음 + USERSTORE_ALLOW_SQLITE 없음 → RuntimeError.
- auth on + USERSTORE_ALLOW_SQLITE=1 → SqliteUserStore(개발/터널).
- auth on + USERSTORE_DB_URL 있음 → PostgresUserStore.create 호출(지연 import).
"""

from __future__ import annotations

import pytest

from app.auth.crypto import TokenCipher
from app.server import AuthWiring, _create_user_store, create_auth_wiring
from app.store import SqliteUserStore

# create_auth_wiring 전체 조립에 필요한 OAuth env(테스트용 더미).
_OAUTH_ENV = {
    "MCP_ISSUER_URL": "https://mcp.eonjenaga.example",
    "MCP_OAUTH_CLIENT_ID": "client-id",
    "MCP_OAUTH_CLIENT_SECRET": "client-secret",
    "MCP_JWT_SECRET": "jwt-secret",
    "MCP_JWT_KID": "kid-1",
    "KAKAO_REST_KEY": "kakao-rest",
    "KAKAO_CLIENT_SECRET": "kakao-secret",
    "KAKAO_REDIRECT_URI": "https://mcp.eonjenaga.example/kakao/callback",
    "PLAYMCP_REDIRECT_URI": "https://playmcp.example/cb",
}

_TOGGLE_VARS = ("USERSTORE_DB_URL", "USERSTORE_ALLOW_SQLITE", "USERSTORE_DB_PATH")


def _clear_toggles(monkeypatch: pytest.MonkeyPatch) -> None:
    for k in _TOGGLE_VARS:
        monkeypatch.delenv(k, raising=False)


# --- 익명 모드 회귀 ----------------------------------------------------------


async def test_anonymous_mode_returns_none(monkeypatch: pytest.MonkeyPatch) -> None:
    # MCP_ISSUER_URL 미설정 → 토글과 무관하게 익명(None), 기존 동작 유지.
    monkeypatch.delenv("MCP_ISSUER_URL", raising=False)
    monkeypatch.setenv("USERSTORE_DB_URL", "postgresql://should-not-matter")
    assert await create_auth_wiring() is None


# --- _create_user_store: fail-fast / sqlite-allow / postgres -----------------


async def test_fail_fast_without_url_or_flag(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MCP_TOKEN_CIPHER_KEY", TokenCipher.generate_key())
    _clear_toggles(monkeypatch)
    with pytest.raises(RuntimeError, match="USERSTORE_DB_URL"):
        await _create_user_store()


async def test_sqlite_allowed_with_flag(
    monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    monkeypatch.setenv("MCP_TOKEN_CIPHER_KEY", TokenCipher.generate_key())
    _clear_toggles(monkeypatch)
    monkeypatch.setenv("USERSTORE_ALLOW_SQLITE", "1")
    monkeypatch.setenv("USERSTORE_DB_PATH", str(tmp_path / "dev.db"))
    store = await _create_user_store()
    try:
        assert isinstance(store, SqliteUserStore)
    finally:
        await store.close()


async def test_postgres_when_url_set(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.store_postgres import PostgresUserStore

    monkeypatch.setenv("MCP_TOKEN_CIPHER_KEY", TokenCipher.generate_key())
    _clear_toggles(monkeypatch)
    url = "postgresql://u:p@db.example:5432/store?sslmode=verify-full"
    monkeypatch.setenv("USERSTORE_DB_URL", url)

    calls: list[str] = []
    sentinel = object()

    async def fake_create(dsn, *, cipher, **kwargs):
        calls.append(dsn)
        return sentinel

    monkeypatch.setattr(PostgresUserStore, "create", fake_create)

    store = await _create_user_store()
    assert store is sentinel
    assert calls == [url]  # asyncpg 접속 없이 Postgres 경로만 확인(egress 없음)


# --- create_auth_wiring 전체 조립: Postgres 경로 (monkeypatch) ----------------


async def test_create_auth_wiring_assembles_with_postgres(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.store_postgres import PostgresUserStore

    for k, v in _OAUTH_ENV.items():
        monkeypatch.setenv(k, v)
    monkeypatch.setenv("MCP_TOKEN_CIPHER_KEY", TokenCipher.generate_key())
    _clear_toggles(monkeypatch)
    url = "postgresql://u:p@db.example:5432/store"
    monkeypatch.setenv("USERSTORE_DB_URL", url)

    calls: list[str] = []

    async def fake_create(dsn, *, cipher, **kwargs):
        calls.append(dsn)
        return object()  # 조립만 확인 — store 메서드 호출 없음

    monkeypatch.setattr(PostgresUserStore, "create", fake_create)

    wiring = await create_auth_wiring()
    assert isinstance(wiring, AuthWiring)
    assert calls == [url]  # Postgres 경로가 실제 배선에 물림
