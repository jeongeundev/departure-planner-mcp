"""UserStore — γ 구조의 유일한 persistent state(ADR-025 ⓒ / ADR-026 ⓔ/ⓕ).

우리 서버가 OAuth AS를 겸임하면서 보관해야 하는 상태는 둘뿐이다:
  ① 카카오 access/refresh 토큰(kapi 호출용 — **저장 필수·at-rest 암호화 필수**, 키=회원번호)
  ② 인가 단기 상태 — auth code(TTL 5분·1회성·원자적 consume). state·PKCE 매핑 등 나머지
     단기 상태의 저장 배선은 provider 계층(C1-3)에서 확장한다.
경로·날씨·일정 내용은 계속 비저장(ADR-003 불변).

백엔드 = `UserStore` Protocol + SQLite(aiosqlite) adapter. **개발용 adapter — 로컬/터널
OAuth E2E 검증까지가 목적이며, 이 상태로 프로덕션 배포 금지**(프로덕션 백엔드·키 관리는
DEPLOY gate의 KC 실측 후 확정, ADR-026 ⓕ). auth code의 원자성은 인메모리 dict가 아니라
SQLite의 단일 문 `DELETE ... RETURNING`으로 보장한다(인메모리 불용, ADR-026 ⓕ).

시각은 인가 인프라 값이라 tz-aware UTC로 저장한다(도메인 일정의 naive KST 규약과 별개 —
ADR-006은 경로·일정 계산 시각에 대한 규약).
"""

from __future__ import annotations

import secrets
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Protocol

import aiosqlite

from app.auth.crypto import TokenCipher

AUTH_CODE_TTL_SECONDS = 300  # 5분 — 발급 후 짧은 교환 창(ADR-026 ⓕ)
PENDING_STATE_TTL_SECONDS = 600  # 10분 — 카카오 왕복(로그인·동의) 창(ADR-026 ⓖ)

_UTC = timezone.utc

_SCHEMA = """
CREATE TABLE IF NOT EXISTS kakao_tokens (
    subject            TEXT PRIMARY KEY,
    access_token       TEXT NOT NULL,          -- Fernet 암호문
    refresh_token      TEXT NOT NULL,          -- Fernet 암호문
    access_expires_at  TEXT,                   -- ISO(UTC) 또는 NULL
    scopes             TEXT NOT NULL DEFAULT '',
    updated_at         TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS auth_codes (
    code                  TEXT PRIMARY KEY,
    subject               TEXT NOT NULL,
    code_challenge        TEXT,
    code_challenge_method TEXT,
    redirect_uri          TEXT,
    resource              TEXT,
    scopes                TEXT NOT NULL DEFAULT '',
    expires_at            TEXT NOT NULL         -- ISO(UTC)
);
CREATE TABLE IF NOT EXISTS pending_states (
    state          TEXT PRIMARY KEY,           -- 우리 CSPRNG state(카카오로 전달)
    code_challenge TEXT NOT NULL,              -- PKCE(S256 가정 — /token에서 SDK가 검증)
    redirect_uri   TEXT NOT NULL,              -- PlayMCP redirect_uri
    resource       TEXT,                       -- RFC 8707 resource indicator
    scopes         TEXT NOT NULL DEFAULT '',
    client_state   TEXT,                       -- 원본 PlayMCP state(왕복 후 그대로 반환)
    expires_at     TEXT NOT NULL               -- ISO(UTC)
);
"""


def generate_authorization_code() -> str:
    """1회용 auth code(CSPRNG). 카카오 왕복 후 우리가 발급, `/token`에서 원자적 consume."""
    return secrets.token_urlsafe(32)


def generate_state() -> str:
    """CSRF 방지용 state(CSPRNG, ADR-026 ⓕ)."""
    return secrets.token_urlsafe(32)


@dataclass(frozen=True)
class KakaoTokens:
    """kapi 호출용 카카오 토큰 한 벌. access/refresh는 저장 경계에서 Fernet 암호화된다."""

    access_token: str
    refresh_token: str
    access_expires_at: datetime | None = None
    scopes: tuple[str, ...] = ()
    updated_at: datetime | None = None


@dataclass(frozen=True)
class AuthCode:
    """우리가 발급한 인가 코드 + PKCE·redirect·resource 등 교환에 필요한 원본 파라미터.

    카카오 왕복을 넘어 `/token`까지 보존해야 하는 값들(PKCE code_challenge·redirect_uri·
    resource)을 코드에 묶는다(ADR-026 ⓖ). `issue`가 TTL 5분을 부여한다.
    """

    code: str
    subject: str  # 카카오 회원번호
    expires_at: datetime
    code_challenge: str | None = None
    code_challenge_method: str | None = None
    redirect_uri: str | None = None
    resource: str | None = None
    scopes: tuple[str, ...] = field(default_factory=tuple)

    @classmethod
    def issue(
        cls,
        subject: str,
        *,
        now: datetime | None = None,
        ttl_seconds: int = AUTH_CODE_TTL_SECONDS,
        code: str | None = None,
        code_challenge: str | None = None,
        code_challenge_method: str | None = None,
        redirect_uri: str | None = None,
        resource: str | None = None,
        scopes: tuple[str, ...] = (),
    ) -> AuthCode:
        """새 auth code를 발급한다(code=CSPRNG, expires_at=now+TTL)."""
        issued = now or datetime.now(_UTC)
        if issued.tzinfo is None:
            issued = issued.replace(tzinfo=_UTC)
        return cls(
            code=code or generate_authorization_code(),
            subject=subject,
            expires_at=issued + timedelta(seconds=ttl_seconds),
            code_challenge=code_challenge,
            code_challenge_method=code_challenge_method,
            redirect_uri=redirect_uri,
            resource=resource,
            scopes=scopes,
        )


@dataclass(frozen=True)
class PendingAuthorization:
    """카카오 왕복 중 보존해야 하는 원본 AuthorizationParams 매핑(ADR-026 ⓖ).

    우리 CSPRNG `state`를 키로, PlayMCP가 `/authorize`에 실어 보낸 PKCE `code_challenge`·
    `redirect_uri`·RFC 8707 `resource`·scopes와 원본 client `state`(왕복 후 그대로 되돌려줄
    값)를 묶는다. `/kakao/callback`에서 우리 auth code로 승계된다. TTL 10분(`issue`).
    """

    state: str
    code_challenge: str
    redirect_uri: str
    expires_at: datetime
    resource: str | None = None
    scopes: tuple[str, ...] = field(default_factory=tuple)
    client_state: str | None = None

    @classmethod
    def issue(
        cls,
        state: str,
        *,
        code_challenge: str,
        redirect_uri: str,
        now: datetime | None = None,
        ttl_seconds: int = PENDING_STATE_TTL_SECONDS,
        resource: str | None = None,
        scopes: tuple[str, ...] = (),
        client_state: str | None = None,
    ) -> PendingAuthorization:
        """새 pending state를 만든다(expires_at=now+TTL)."""
        issued = now or datetime.now(_UTC)
        if issued.tzinfo is None:
            issued = issued.replace(tzinfo=_UTC)
        return cls(
            state=state,
            code_challenge=code_challenge,
            redirect_uri=redirect_uri,
            expires_at=issued + timedelta(seconds=ttl_seconds),
            resource=resource,
            scopes=scopes,
            client_state=client_state,
        )


class UserStore(Protocol):
    """persistent state 접근 포트. 구현체는 카카오 토큰을 at-rest 암호화해 보관한다."""

    async def save_kakao_tokens(self, subject: str, tokens: KakaoTokens) -> None: ...

    async def get_kakao_tokens(self, subject: str) -> KakaoTokens | None: ...

    async def delete_user(self, subject: str) -> None: ...

    async def save_auth_code(self, auth_code: AuthCode) -> None: ...

    async def get_auth_code(self, code: str) -> AuthCode | None: ...

    async def consume_auth_code(
        self, code: str, *, now: datetime | None = None
    ) -> AuthCode | None: ...

    async def save_pending_state(self, pending: PendingAuthorization) -> None: ...

    async def consume_pending_state(
        self, state: str, *, now: datetime | None = None
    ) -> PendingAuthorization | None: ...


class SqliteUserStore:
    """UserStore의 SQLite(aiosqlite) 구현 — **개발용, 프로덕션 배포 금지**(ADR-026 ⓕ)."""

    def __init__(self, connection: aiosqlite.Connection, cipher: TokenCipher) -> None:
        self._db = connection
        self._cipher = cipher

    @classmethod
    async def create(cls, path: str, *, cipher: TokenCipher) -> SqliteUserStore:
        """DB를 열고 스키마를 보장한 store를 만든다. autocommit(원자적 consume 의미 명확화)."""
        connection = await aiosqlite.connect(path, isolation_level=None)
        store = cls(connection, cipher)
        await connection.executescript(_SCHEMA)
        return store

    async def close(self) -> None:
        await self._db.close()

    async def save_kakao_tokens(self, subject: str, tokens: KakaoTokens) -> None:
        updated_at = tokens.updated_at or datetime.now(_UTC)
        await self._db.execute(
            """
            INSERT INTO kakao_tokens
                (subject, access_token, refresh_token, access_expires_at, scopes, updated_at)
            VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT(subject) DO UPDATE SET
                access_token=excluded.access_token,
                refresh_token=excluded.refresh_token,
                access_expires_at=excluded.access_expires_at,
                scopes=excluded.scopes,
                updated_at=excluded.updated_at
            """,
            (
                subject,
                self._cipher.encrypt(tokens.access_token),
                self._cipher.encrypt(tokens.refresh_token),
                _iso(tokens.access_expires_at),
                " ".join(tokens.scopes),
                _iso(updated_at),
            ),
        )

    async def get_kakao_tokens(self, subject: str) -> KakaoTokens | None:
        async with self._db.execute(
            """
            SELECT access_token, refresh_token, access_expires_at, scopes, updated_at
            FROM kakao_tokens WHERE subject=?
            """,
            (subject,),
        ) as cursor:
            row = await cursor.fetchone()
        if row is None:
            return None
        return KakaoTokens(
            access_token=self._cipher.decrypt(row[0]),
            refresh_token=self._cipher.decrypt(row[1]),
            access_expires_at=_parse(row[2]),
            scopes=tuple(row[3].split()) if row[3] else (),
            updated_at=_parse(row[4]),
        )

    async def delete_user(self, subject: str) -> None:
        # unlink 삭제 경로(ADR-026 ⓔ) — 토큰과 미교환 auth code를 함께 제거.
        await self._db.execute("DELETE FROM kakao_tokens WHERE subject=?", (subject,))
        await self._db.execute("DELETE FROM auth_codes WHERE subject=?", (subject,))

    async def save_auth_code(self, auth_code: AuthCode) -> None:
        await self._db.execute(
            """
            INSERT INTO auth_codes
                (code, subject, code_challenge, code_challenge_method,
                 redirect_uri, resource, scopes, expires_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                auth_code.code,
                auth_code.subject,
                auth_code.code_challenge,
                auth_code.code_challenge_method,
                auth_code.redirect_uri,
                auth_code.resource,
                " ".join(auth_code.scopes),
                _iso(auth_code.expires_at),
            ),
        )

    async def get_auth_code(self, code: str) -> AuthCode | None:
        """auth code를 **소비하지 않고 읽기만** 한다(SDK가 PKCE·redirect 검증에 먼저 사용).

        SDK 토큰 핸들러는 load(읽기)→PKCE/redirect 검증→exchange(consume) 순으로 호출한다.
        원자적 1회 consume은 `consume_auth_code`(exchange)에 두고, 여기선 순수 조회만 한다
        (결정 A, ADR-026). 만료 판정은 SDK가 `expires_at`로 수행하므로 여기선 거르지 않는다.
        """
        async with self._db.execute(
            """
            SELECT code, subject, code_challenge, code_challenge_method,
                   redirect_uri, resource, scopes, expires_at
            FROM auth_codes WHERE code=?
            """,
            (code,),
        ) as cursor:
            row = await cursor.fetchone()
        if row is None:
            return None
        return AuthCode(
            code=row[0],
            subject=row[1],
            code_challenge=row[2],
            code_challenge_method=row[3],
            redirect_uri=row[4],
            resource=row[5],
            scopes=tuple(row[6].split()) if row[6] else (),
            expires_at=_parse(row[7]),  # type: ignore[arg-type]  # NOT NULL 스키마
        )

    async def consume_auth_code(
        self, code: str, *, now: datetime | None = None
    ) -> AuthCode | None:
        """auth code를 **원자적으로** 소비한다(delete+return 단일 문).

        동시 교환에도 `DELETE ... RETURNING`이 한 번만 행을 돌려주므로 1회만 성공한다.
        만료 코드는 삭제는 되지만(재사용·replay 방지) `None`으로 거부한다.
        """
        moment = now or datetime.now(_UTC)
        async with self._db.execute(
            """
            DELETE FROM auth_codes WHERE code=?
            RETURNING code, subject, code_challenge, code_challenge_method,
                      redirect_uri, resource, scopes, expires_at
            """,
            (code,),
        ) as cursor:
            row = await cursor.fetchone()
        if row is None:
            return None
        expires_at = _parse(row[7])
        if expires_at is not None and expires_at <= moment:
            return None
        return AuthCode(
            code=row[0],
            subject=row[1],
            code_challenge=row[2],
            code_challenge_method=row[3],
            redirect_uri=row[4],
            resource=row[5],
            scopes=tuple(row[6].split()) if row[6] else (),
            expires_at=expires_at,  # type: ignore[arg-type]  # NOT NULL 스키마
        )

    async def save_pending_state(self, pending: PendingAuthorization) -> None:
        await self._db.execute(
            """
            INSERT INTO pending_states
                (state, code_challenge, redirect_uri, resource, scopes, client_state, expires_at)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                pending.state,
                pending.code_challenge,
                pending.redirect_uri,
                pending.resource,
                " ".join(pending.scopes),
                pending.client_state,
                _iso(pending.expires_at),
            ),
        )

    async def consume_pending_state(
        self, state: str, *, now: datetime | None = None
    ) -> PendingAuthorization | None:
        """pending state를 **원자적으로** 소비한다(auth code와 동일한 delete+return 규약).

        CSRF·재사용·TTL 만료를 한 지점에서 막는다: 동시 요청에도 `DELETE ... RETURNING`이
        한 번만 행을 돌려주고(1회성), 만료 행은 삭제하되 `None`으로 거부한다(replay 불가).
        """
        moment = now or datetime.now(_UTC)
        async with self._db.execute(
            """
            DELETE FROM pending_states WHERE state=?
            RETURNING state, code_challenge, redirect_uri, resource, scopes,
                      client_state, expires_at
            """,
            (state,),
        ) as cursor:
            row = await cursor.fetchone()
        if row is None:
            return None
        expires_at = _parse(row[6])
        if expires_at is not None and expires_at <= moment:
            return None
        return PendingAuthorization(
            state=row[0],
            code_challenge=row[1],
            redirect_uri=row[2],
            resource=row[3],
            scopes=tuple(row[4].split()) if row[4] else (),
            client_state=row[5],
            expires_at=expires_at,  # type: ignore[arg-type]  # NOT NULL 스키마
        )


def _iso(dt: datetime | None) -> str | None:
    if dt is None:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=_UTC)
    return dt.isoformat()


def _parse(value: str | None) -> datetime | None:
    if value is None:
        return None
    return datetime.fromisoformat(value)
