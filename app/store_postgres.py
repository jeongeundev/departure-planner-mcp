"""UserStore의 Postgres(asyncpg) 구현 — 프로덕션 백엔드(Supabase 서울, ADR-029).

개발용 `SqliteUserStore`와 `UserStore` Protocol로 병존한다(env `USERSTORE_DB_URL`로 선택).
저장 매체만 Postgres로 교체하고 **Fernet at-rest 암호화·삭제 정책은 SqliteUserStore와 동일
경계에서 수행**한다(암호화 로직 불변, `self._cipher.encrypt/decrypt`).

- 전용 스키마 `userstore`에 3테이블(PostgREST exposed schemas 제외 = Data API 구조 차단).
- 시각 = **timestamptz** → asyncpg가 tz-aware UTC datetime으로 왕복(ADR-029 ⓒ, TEXT ISO의
  사전순 오배열 엣지 회피).
- 원자적 1회 consume은 단일 문 `DELETE ... RETURNING`으로 보장(인메모리 불용, ADR-026 ⓕ) —
  풀(진짜 병렬) + Postgres 행락으로 동시 교환에도 1회만 성공.
- 순수 asyncpg + 표준 Postgres SQL(Supabase SDK 비의존 — 벤더 중립).
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from typing import Any

import asyncpg

from app.auth.crypto import TokenCipher
from app.store import AuthCode, KakaoTokens, PendingAuthorization

_UTC = timezone.utc

_SCHEMA = """
CREATE SCHEMA IF NOT EXISTS userstore;
CREATE TABLE IF NOT EXISTS userstore.kakao_tokens (
    subject            text PRIMARY KEY,
    access_token       text NOT NULL,          -- Fernet 암호문
    refresh_token      text NOT NULL,          -- Fernet 암호문
    access_expires_at  timestamptz,
    scopes             text NOT NULL DEFAULT '',
    updated_at         timestamptz NOT NULL
);
CREATE TABLE IF NOT EXISTS userstore.auth_codes (
    code                  text PRIMARY KEY,
    subject               text NOT NULL,
    code_challenge        text,
    code_challenge_method text,
    redirect_uri          text,
    resource              text,
    scopes                text NOT NULL DEFAULT '',
    expires_at            timestamptz NOT NULL
);
CREATE TABLE IF NOT EXISTS userstore.pending_states (
    state          text PRIMARY KEY,
    code_challenge text NOT NULL,
    redirect_uri   text NOT NULL,
    resource       text,
    scopes         text NOT NULL DEFAULT '',
    client_state   text,
    expires_at     timestamptz NOT NULL
);
"""


class PostgresUserStore:
    """UserStore의 Postgres(asyncpg) 구현 — 프로덕션 백엔드(ADR-029)."""

    def __init__(self, pool: asyncpg.Pool, cipher: TokenCipher) -> None:
        self._pool = pool
        self._cipher = cipher

    @classmethod
    async def create(
        cls,
        dsn: str,
        *,
        cipher: TokenCipher,
        min_size: int = 1,
        max_size: int = 5,
        statement_cache_size: int | None = None,
        connect_retries: int = 5,
        connect_base_delay: float = 0.5,
        connect_max_delay: float = 8.0,
        connect_timeout: float = 10.0,
    ) -> PostgresUserStore:
        """풀을 열고 스키마를 보장한 store를 만든다.

        Supavisor 세션 모드 풀러 기본. 트랜잭션 모드(6543)로 붙일 땐 `statement_cache_size=0`
        (prepared statement 미지원 대비, ADR-029 ⓑ). DSN에 `?sslmode=require`를 싣는다(asyncpg가
        DSN sslmode를 처리 — 코드 SSL 컨텍스트 불요).

        **cold-start egress 갭 대비**(ADR-029 V2): 기동 직후 KC egress 미준비로 첫 연결이
        `ConnectionRefusedError`/타임아웃일 수 있어, 풀 생성+스키마 보장을 **bounded 재시도 +
        시도별 타임아웃**으로 감싼다(부팅 크래시 루프 방지). 인증·권한 오류(PostgresError)는
        재시도해도 회복 불가라 즉시 전파(fail-fast). 첫 시도 성공 시 지연 0.
        """
        kwargs: dict[str, Any] = {"min_size": min_size, "max_size": max_size}
        if statement_cache_size is not None:
            kwargs["statement_cache_size"] = statement_cache_size

        last_exc: BaseException | None = None
        for attempt in range(connect_retries + 1):
            pool: asyncpg.Pool | None = None
            try:
                pool = await asyncio.wait_for(asyncpg.create_pool(dsn, **kwargs), connect_timeout)
                # 인자 없는 다중 문 실행(스키마 idempotent 보장).
                await asyncio.wait_for(pool.execute(_SCHEMA), connect_timeout)
                return cls(pool, cipher)
            except (OSError, asyncio.TimeoutError, asyncpg.CannotConnectNowError) as exc:
                last_exc = exc
                if pool is not None:
                    await pool.close()  # 부분 성공(풀 생성 후 스키마 실패) 누수 방지
                if attempt == connect_retries:
                    break
                await asyncio.sleep(min(connect_base_delay * (2**attempt), connect_max_delay))
        assert last_exc is not None
        raise last_exc

    async def close(self) -> None:
        await self._pool.close()

    async def save_kakao_tokens(self, subject: str, tokens: KakaoTokens) -> None:
        updated_at = tokens.updated_at or datetime.now(_UTC)
        await self._pool.execute(
            """
            INSERT INTO userstore.kakao_tokens
                (subject, access_token, refresh_token, access_expires_at, scopes, updated_at)
            VALUES ($1, $2, $3, $4, $5, $6)
            ON CONFLICT (subject) DO UPDATE SET
                access_token=excluded.access_token,
                refresh_token=excluded.refresh_token,
                access_expires_at=excluded.access_expires_at,
                scopes=excluded.scopes,
                updated_at=excluded.updated_at
            """,
            subject,
            self._cipher.encrypt(tokens.access_token),
            self._cipher.encrypt(tokens.refresh_token),
            _aware(tokens.access_expires_at),
            " ".join(tokens.scopes),
            _aware(updated_at),
        )

    async def get_kakao_tokens(self, subject: str) -> KakaoTokens | None:
        row = await self._pool.fetchrow(
            """
            SELECT access_token, refresh_token, access_expires_at, scopes, updated_at
            FROM userstore.kakao_tokens WHERE subject=$1
            """,
            subject,
        )
        if row is None:
            return None
        return KakaoTokens(
            access_token=self._cipher.decrypt(row["access_token"]),
            refresh_token=self._cipher.decrypt(row["refresh_token"]),
            access_expires_at=row["access_expires_at"],
            scopes=tuple(row["scopes"].split()) if row["scopes"] else (),
            updated_at=row["updated_at"],
        )

    async def delete_user(self, subject: str) -> None:
        # unlink 삭제 경로(ADR-026 ⓔ) — 토큰과 미교환 auth code를 함께 제거.
        async with self._pool.acquire() as conn:
            await conn.execute("DELETE FROM userstore.kakao_tokens WHERE subject=$1", subject)
            await conn.execute("DELETE FROM userstore.auth_codes WHERE subject=$1", subject)

    async def save_auth_code(self, auth_code: AuthCode) -> None:
        await self._pool.execute(
            """
            INSERT INTO userstore.auth_codes
                (code, subject, code_challenge, code_challenge_method,
                 redirect_uri, resource, scopes, expires_at)
            VALUES ($1, $2, $3, $4, $5, $6, $7, $8)
            """,
            auth_code.code,
            auth_code.subject,
            auth_code.code_challenge,
            auth_code.code_challenge_method,
            auth_code.redirect_uri,
            auth_code.resource,
            " ".join(auth_code.scopes),
            _aware(auth_code.expires_at),
        )

    async def get_auth_code(self, code: str) -> AuthCode | None:
        """auth code를 **소비하지 않고 읽기만** 한다(SDK가 PKCE·redirect 검증에 먼저 사용).

        원자적 1회 consume은 `consume_auth_code`(exchange)에 두고, 여기선 순수 조회만 한다
        (결정 A, ADR-026). 만료 판정은 SDK가 `expires_at`로 수행한다.
        """
        row = await self._pool.fetchrow(
            """
            SELECT code, subject, code_challenge, code_challenge_method,
                   redirect_uri, resource, scopes, expires_at
            FROM userstore.auth_codes WHERE code=$1
            """,
            code,
        )
        if row is None:
            return None
        return _auth_code_from_row(row)

    async def consume_auth_code(
        self, code: str, *, now: datetime | None = None
    ) -> AuthCode | None:
        """auth code를 **원자적으로** 소비한다(delete+return 단일 문).

        동시 교환에도 `DELETE ... RETURNING`이 한 번만 행을 돌려주므로 1회만 성공한다.
        만료 코드는 삭제는 되지만(재사용·replay 방지) `None`으로 거부한다.
        """
        moment = now or datetime.now(_UTC)
        row = await self._pool.fetchrow(
            """
            DELETE FROM userstore.auth_codes WHERE code=$1
            RETURNING code, subject, code_challenge, code_challenge_method,
                      redirect_uri, resource, scopes, expires_at
            """,
            code,
        )
        if row is None:
            return None
        if row["expires_at"] is not None and row["expires_at"] <= moment:
            return None
        return _auth_code_from_row(row)

    async def save_pending_state(self, pending: PendingAuthorization) -> None:
        await self._pool.execute(
            """
            INSERT INTO userstore.pending_states
                (state, code_challenge, redirect_uri, resource, scopes, client_state, expires_at)
            VALUES ($1, $2, $3, $4, $5, $6, $7)
            """,
            pending.state,
            pending.code_challenge,
            pending.redirect_uri,
            pending.resource,
            " ".join(pending.scopes),
            pending.client_state,
            _aware(pending.expires_at),
        )

    async def consume_pending_state(
        self, state: str, *, now: datetime | None = None
    ) -> PendingAuthorization | None:
        """pending state를 **원자적으로** 소비한다(auth code와 동일한 delete+return 규약).

        CSRF·재사용·TTL 만료를 한 지점에서 막는다: 동시 요청에도 `DELETE ... RETURNING`이
        한 번만 행을 돌려주고(1회성), 만료 행은 삭제하되 `None`으로 거부한다(replay 불가).
        """
        moment = now or datetime.now(_UTC)
        row = await self._pool.fetchrow(
            """
            DELETE FROM userstore.pending_states WHERE state=$1
            RETURNING state, code_challenge, redirect_uri, resource, scopes,
                      client_state, expires_at
            """,
            state,
        )
        if row is None:
            return None
        if row["expires_at"] is not None and row["expires_at"] <= moment:
            return None
        return PendingAuthorization(
            state=row["state"],
            code_challenge=row["code_challenge"],
            redirect_uri=row["redirect_uri"],
            resource=row["resource"],
            scopes=tuple(row["scopes"].split()) if row["scopes"] else (),
            client_state=row["client_state"],
            expires_at=row["expires_at"],
        )


def _aware(dt: datetime | None) -> datetime | None:
    """naive datetime은 UTC로 간주(내부 규약) — asyncpg timestamptz 바인딩은 aware를 요구한다."""
    if dt is None:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=_UTC)
    return dt


def _auth_code_from_row(row: asyncpg.Record) -> AuthCode:
    return AuthCode(
        code=row["code"],
        subject=row["subject"],
        code_challenge=row["code_challenge"],
        code_challenge_method=row["code_challenge_method"],
        redirect_uri=row["redirect_uri"],
        resource=row["resource"],
        scopes=tuple(row["scopes"].split()) if row["scopes"] else (),
        expires_at=row["expires_at"],
    )
