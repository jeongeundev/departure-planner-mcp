"""C1-4 — server.py OAuth 배선 테스트 (ADR-026 γ).

검증 범주:
  1. auth off(기본) — provider·auth 설정 부재 → 익명 경로 회귀 0(기존 5도구 테스트는 test_server).
  2. auth on 배선 — `/.well-known/oauth-authorization-server` 마운트 + `/authorize`·`/token`
     엔드포인트 광고 + 무토큰 `/mcp` → 401(Bearer 게이트) + `/kakao/callback` 존재(위조 state 400).
  3. load_access_token — 유효 JWT→AccessToken(subject=회원번호) / 만료·위조·refresh제시 → None.
  4. handle_unlink — 저장한 카카오 토큰을 회원번호로 삭제(멱등).

카카오는 MockTransport(호출 없음). 인메모리 ASGI(포트 미바인딩, 외부 부작용 0). 토큰 원문 비로그.
"""

from __future__ import annotations

import json
import logging
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path

import httpx

from app.auth.crypto import TokenCipher
from app.auth.provider import KakaoOAuthProvider
from app.auth.tokens import AccessTokenIssuer
from app.server import (
    EXPECTED_TOOL_NAMES,
    EXPECTED_WRITE_TOOL_NAMES,
    AuthWiring,
    build_http_app,
    build_server,
)
from app.services.kakao_oauth_client import KakaoOAuthClient
from app.store import KakaoTokens, SqliteUserStore
from app.service import TripService

ISSUER = "http://localhost"
RESOURCE = "http://localhost/mcp"
ADMIN_KEY = "test-primary-admin-key"  # unlink 웹훅 진위 검증용(카카오 대표 어드민 키 대역)
# 무상태 SSE 모드(json_response=False) POST는 두 미디어타입 모두 accept해야 406을 피한다.
_MCP_HEADERS = {"Accept": "application/json, text/event-stream"}
# raw 세션매니저(discovery 화이트리스트 통과분)까지 도달하는 요청 전용 base_url — FastMCP 기본
# DNS rebinding 보호가 "localhost:*"(포트 필수) 패턴만 허용해 무포트 host를 거부한다.
_MCP_BASE_URL = "http://localhost:8000"


def _sse_json(text: str) -> dict:
    """EventSourceResponse 바디에서 첫 `data:` 라인의 JSON을 파싱(단일 이벤트 가정)."""
    for line in text.splitlines():
        if line.startswith("data:"):
            return json.loads(line[len("data:") :].strip())
    raise AssertionError(f"no SSE data line in response: {text!r}")


@asynccontextmanager
async def _running(app):
    """Starlette lifespan(세션매니저 `.run()`)을 구동한 채 앱을 넘긴다 — discovery 화이트리스트를
    통과해 raw 세션매니저까지 도달하는 요청(200 기대)엔 task group이 필요하다. 401로 즉시
    거부되는 게이트 경로는 세션매니저에 닿지 않아 이 컨텍스트가 불필요(기존 401 테스트 무영향)."""
    async with app.router.lifespan_context(app):
        yield app


class _Stub:
    async def search_keyword(self, *a, **k):
        return []

    async def search_routes(self, *a, **k):
        return []

    async def get_forecast_items(self, *a, **k):
        return []


def _service() -> TripService:
    stub = _Stub()
    return TripService(geocoder=stub, router=stub, weather=stub)


def _kakao() -> KakaoOAuthClient:
    async def handler(request: httpx.Request) -> httpx.Response:  # 이 테스트들에선 호출 안 됨
        return httpx.Response(404)

    return KakaoOAuthClient(
        "KREST", "KSEC", client=httpx.AsyncClient(transport=httpx.MockTransport(handler))
    )


def _issuer(secret: str = "test-hs256-secret-at-least-32-bytes-long!!") -> AccessTokenIssuer:
    return AccessTokenIssuer(secret=secret, audience=RESOURCE, issuer=ISSUER, kid="k1")


async def _provider(tmp_path: Path, issuer: AccessTokenIssuer | None = None):
    store = await SqliteUserStore.create(
        str(tmp_path / "us.db"), cipher=TokenCipher(TokenCipher.generate_key())
    )
    provider = KakaoOAuthProvider(
        kakao=_kakao(),
        issuer=issuer or _issuer(),
        store=store,
        client_id="mcp-playmcp-client",
        client_secret="mcp-client-secret",
        redirect_uris=("https://playmcp.example/oauth/callback",),
        kakao_client_id="KREST",
        callback_url="https://mcp.example/kakao/callback",
        kakao_scopes=("talk_calendar",),
        client_scopes=("calendar",),
        unlink_admin_key=ADMIN_KEY,
    )
    return store, provider


# --- 1. auth off (익명 경로 회귀 0) ------------------------------------------


def test_build_server_auth_off_has_no_auth_wiring():
    server = build_server(_service())
    assert server._auth_server_provider is None
    assert server.settings.auth is None


async def test_anonymous_build_has_no_write_tools():
    # 익명(auth off) — 읽기 6도구만(plan_route_schedule 포함), 쓰기 도구 미노출(회귀 방지, ADR-028).
    names = {t.name for t in await build_server(_service()).list_tools()}
    assert names == EXPECTED_TOOL_NAMES
    assert "create_calendar_event" not in names
    assert len(names) == 6  # 읽기 5 + plan_route_schedule(E1)


async def test_health_route_ok_auth_off():
    # 컨테이너/KC liveness — auth 면제 /health가 200 "ok"(DB 미접촉). 익명 빌드.
    server = build_server(_service())
    transport = httpx.ASGITransport(app=server.streamable_http_app())
    async with httpx.AsyncClient(transport=transport, base_url="http://localhost") as c:
        r = await c.get("/health")
    assert r.status_code == 200
    assert r.text == "ok"


async def test_health_route_ok_auth_on(tmp_path: Path):
    # auth 빌드에서도 /health는 인증 면제(무토큰 200) — Bearer 게이트는 /mcp에만.
    store, provider = await _provider(tmp_path)
    try:
        server = build_server(
            _service(),
            auth=AuthWiring(provider=provider, issuer_url=ISSUER, resource_url=RESOURCE),
        )
        transport = httpx.ASGITransport(app=server.streamable_http_app())
        async with httpx.AsyncClient(transport=transport, base_url="http://localhost") as c:
            r = await c.get("/health")
        assert r.status_code == 200
        assert r.text == "ok"
    finally:
        await store.close()


async def test_write_tools_exposed_only_in_auth_build(tmp_path: Path):
    store, provider = await _provider(tmp_path)
    try:
        server = build_server(
            _service(),
            auth=AuthWiring(provider=provider, issuer_url=ISSUER, resource_url=RESOURCE),
        )
        names = {t.name for t in await server.list_tools()}
        assert names == EXPECTED_TOOL_NAMES | EXPECTED_WRITE_TOOL_NAMES
        assert {"create_calendar_event", "sync_travel_blocks"} <= names
        assert len(names) == 8  # 읽기 6(E1 포함) + 쓰기 2(D3·D4)
    finally:
        await store.close()


async def test_write_tools_annotations_and_descriptions(tmp_path: Path):
    # create=비멱등·비파괴 / sync=멱등·파괴. 둘 다 readOnly=false·브랜드 병기·1024 이내·"kakao" 부재.
    store, provider = await _provider(tmp_path)
    try:
        server = build_server(
            _service(),
            auth=AuthWiring(provider=provider, issuer_url=ISSUER, resource_url=RESOURCE),
        )
        tools = {t.name: t for t in await server.list_tools()}
        for name in ("create_calendar_event", "sync_travel_blocks"):
            tool = tools[name]
            a = tool.annotations
            assert a.readOnlyHint is False and a.openWorldHint is True and a.title
            assert tool.description and len(tool.description) <= 1024
            assert "언제나가 - AI 일정 비서" in tool.description  # PlayMCP 심사 요구
            assert "kakao" not in tool.description.lower() and "kakao" not in name.lower()
        # create_calendar_event = 비멱등·비파괴(순수 추가)
        assert tools["create_calendar_event"].annotations.destructiveHint is False
        assert tools["create_calendar_event"].annotations.idempotentHint is False
        # sync_travel_blocks = 멱등·파괴(기존 블록 갱신·정리)
        assert tools["sync_travel_blocks"].annotations.destructiveHint is True
        assert tools["sync_travel_blocks"].annotations.idempotentHint is True
        # create_calendar_event = 이동/출발 일정에 출발 알림을 붙일 수 있게 reminders 노출(옵션·비필수)
        schema = tools["create_calendar_event"].inputSchema
        assert "reminders" in schema["properties"]
        assert "reminders" not in schema.get("required", [])
        # kind = 이동 일정 표식(travel) 노출(옵션·비필수 — 기본 appointment). travel은 review 제외.
        assert "kind" in schema["properties"]
        assert "kind" not in schema.get("required", [])
    finally:
        await store.close()


# --- 2. auth on 배선 ----------------------------------------------------------


async def test_auth_on_mounts_metadata_and_gates_mcp(tmp_path: Path):
    store, provider = await _provider(tmp_path)
    try:
        server = build_server(
            _service(),
            auth=AuthWiring(provider=provider, issuer_url=ISSUER, resource_url=RESOURCE),
        )
        # build_http_app 경유(익명 discovery 게이트 적용, ADR-031) — 프로덕션과 동일 조립.
        # 무토큰 tools/list가 raw 세션매니저까지 도달하므로 lifespan(task group) 구동 필요.
        async with _running(build_http_app(server)) as app:
            transport = httpx.ASGITransport(app=app)
            # 포트 포함 — FastMCP 기본 DNS rebinding 보호(allowed_hosts=["localhost:*", ...])가
            # 세션매니저까지 도달하는 요청의 Host 헤더를 검증한다(무포트 "localhost"는 불일치).
            async with httpx.AsyncClient(transport=transport, base_url=_MCP_BASE_URL) as c:
                meta = await c.get("/.well-known/oauth-authorization-server")
                assert meta.status_code == 200, meta.text
                body = meta.json()
                assert body["issuer"].rstrip("/") == ISSUER
                assert body["authorization_endpoint"].endswith("/authorize")
                assert body["token_endpoint"].endswith("/token")
                assert body["code_challenge_methods_supported"] == ["S256"]

                # 무토큰 tools/list → 200 (discovery 화이트리스트, ADR-031) — PlayMCP "정보 불러오기".
                listed = await c.post(
                    "/mcp",
                    json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
                    headers=_MCP_HEADERS,
                )
                assert listed.status_code == 200, listed.text

                # 무토큰 tools/call → 여전히 401 (Bearer 게이트 존속 — 실행은 인증 필요).
                gated = await c.post(
                    "/mcp",
                    json={
                        "jsonrpc": "2.0", "id": 2, "method": "tools/call",
                        "params": {"name": "search_place", "arguments": {"query": "x"}},
                    },
                    headers=_MCP_HEADERS,
                )
                assert gated.status_code == 401

                # /kakao/callback 존재 — state 없으면 400(위조 콜백 open-redirector 방지).
                cb = await c.get("/kakao/callback", params={"code": "x"})
                assert cb.status_code == 400
    finally:
        await store.close()


# --- 2b. client scope 등록 (라이브 스모크 회귀: PlayMCP scope=calendar invalid_scope) ---


async def test_authorize_accepts_registered_client_scope(tmp_path: Path):
    # PlayMCP가 scope=calendar를 요청하므로 client에 그 scope가 등록돼야 /authorize가 통과한다.
    # 미등록이면 SDK가 invalid_scope로 거부(라이브에서 겪은 실패). /mcp 강제와는 별개(required=[]).
    store, provider = await _provider(tmp_path)
    try:
        client = await provider.get_client("mcp-playmcp-client")
        assert client is not None and client.scope == "calendar"

        server = build_server(
            _service(),
            auth=AuthWiring(provider=provider, issuer_url=ISSUER, resource_url=RESOURCE),
        )
        transport = httpx.ASGITransport(app=server.streamable_http_app())
        async with httpx.AsyncClient(
            transport=transport, base_url="http://localhost", follow_redirects=False
        ) as c:
            r = await c.get(
                "/authorize",
                params={
                    "response_type": "code",
                    "client_id": "mcp-playmcp-client",
                    "redirect_uri": "https://playmcp.example/oauth/callback",
                    "scope": "calendar",
                    "code_challenge": "E9Melhoa2OwvFrEMTJguCHaoeK1t8URWbuGJSstw-cM",
                    "code_challenge_method": "S256",
                    "state": "s",
                    "resource": RESOURCE,
                },
            )
            assert r.status_code == 302, r.text
            assert "kauth.kakao.com" in r.headers["location"]  # scope 수락 → 카카오 로그인으로
    finally:
        await store.close()


# --- 3. load_access_token -----------------------------------------------------


async def test_load_access_token_valid_returns_subject(tmp_path: Path):
    issuer = _issuer()
    store, provider = await _provider(tmp_path, issuer)
    try:
        token = issuer.mint("778899", scopes=("calendar",))
        at = await provider.load_access_token(token)
        assert at is not None
        assert at.subject == "778899"  # AuthContext seam(C2 사용자 해석)
        assert at.scopes == ["calendar"]
    finally:
        await store.close()


async def test_load_access_token_rejects_forged_expired_and_refresh(tmp_path: Path):
    issuer = _issuer()
    store, provider = await _provider(tmp_path, issuer)
    try:
        # 위조(다른 secret 서명)
        forged = _issuer("another-secret-at-least-32-bytes-long-xx!!").mint("1")
        assert await provider.load_access_token(forged) is None
        # 만료(iat/exp를 과거로)
        expired = issuer.mint("1", now=datetime.now(timezone.utc) - timedelta(hours=2))
        assert await provider.load_access_token(expired) is None
        # refresh JWT를 Bearer access로 제시 → 거부(typ 불일치)
        assert await provider.load_access_token(issuer.mint_refresh("1")) is None
    finally:
        await store.close()


# --- 4. handle_unlink ---------------------------------------------------------


async def test_handle_unlink_deletes_stored_tokens(tmp_path: Path):
    store, provider = await _provider(tmp_path)
    try:
        now = datetime.now(timezone.utc)
        await store.save_kakao_tokens(
            "778899",
            KakaoTokens(
                access_token="A", refresh_token="R", access_expires_at=now,
                scopes=("talk_calendar",), updated_at=now,
            ),
        )
        assert await store.get_kakao_tokens("778899") is not None
        await provider.handle_unlink("778899")
        assert await store.get_kakao_tokens("778899") is None
        await provider.handle_unlink("778899")  # 멱등 — 없는 사용자도 안전
    finally:
        await store.close()


# --- 4b. /kakao/unlink 웹훅 라우트(HTTP 레벨) --------------------------------
# 진위 검증(Authorization: KakaoAK <어드민키>) 통과 후: 정상·미기재·삭제실패 모두 200.
# 위조/누락 헤더 → 401(삭제 안 함). 삭제는 provider.handle_unlink 위임. 3초 내 200 기대.

_UNLINK_HDR = {"Authorization": f"KakaoAK {ADMIN_KEY}"}  # 진짜 카카오 웹훅이 실어 보내는 헤더


def _unlink_server(provider):
    return build_server(
        _service(),
        auth=AuthWiring(provider=provider, issuer_url=ISSUER, resource_url=RESOURCE),
    )


async def test_unlink_route_deletes_and_returns_200(tmp_path: Path):
    # 정상 user_id form POST → handle_unlink 위임(실삭제로 증명) + 200.
    store, provider = await _provider(tmp_path)
    try:
        now = datetime.now(timezone.utc)
        await store.save_kakao_tokens(
            "112233",
            KakaoTokens(
                access_token="A", refresh_token="R", access_expires_at=now,
                scopes=("talk_calendar",), updated_at=now,
            ),
        )
        transport = httpx.ASGITransport(app=_unlink_server(provider).streamable_http_app())
        async with httpx.AsyncClient(transport=transport, base_url="http://localhost") as c:
            r = await c.post(
                "/kakao/unlink",
                data={"app_id": "1", "user_id": "112233", "referrer_type": "UNLINK_FROM_APPS"},
                headers=_UNLINK_HDR,
            )
        assert r.status_code == 200
        assert await store.get_kakao_tokens("112233") is None  # 삭제됨 = handle_unlink 호출 증명
    finally:
        await store.close()


async def test_unlink_route_missing_user_id_skips_and_returns_200(tmp_path: Path, caplog):
    # user_id 없음 → handle_unlink 미호출 + 200 + warning 로그.
    store, provider = await _provider(tmp_path)
    calls: list[str] = []
    original = provider.handle_unlink

    async def spy(subject: str) -> None:
        calls.append(subject)
        await original(subject)

    provider.handle_unlink = spy
    try:
        transport = httpx.ASGITransport(app=_unlink_server(provider).streamable_http_app())
        async with httpx.AsyncClient(transport=transport, base_url="http://localhost") as c:
            with caplog.at_level(logging.WARNING, logger="app.server"):
                r = await c.post(
                    "/kakao/unlink", data={"app_id": "1", "referrer_type": "X"},
                    headers=_UNLINK_HDR,
                )
        assert r.status_code == 200
        assert calls == []  # 삭제 위임 안 함
        assert any("missing user_id" in rec.message for rec in caplog.records)
    finally:
        await store.close()


async def test_unlink_route_deletion_failure_still_returns_200(tmp_path: Path, caplog):
    # handle_unlink 예외(DB 오류 등) → 200 유지 + exception 로그.
    store, provider = await _provider(tmp_path)

    async def boom(subject: str) -> None:
        raise RuntimeError("db down")

    provider.handle_unlink = boom
    try:
        transport = httpx.ASGITransport(app=_unlink_server(provider).streamable_http_app())
        async with httpx.AsyncClient(transport=transport, base_url="http://localhost") as c:
            with caplog.at_level(logging.ERROR, logger="app.server"):
                r = await c.post(
                    "/kakao/unlink", data={"user_id": "112233"}, headers=_UNLINK_HDR
                )
        assert r.status_code == 200
        assert any("unlink deletion failed" in rec.message for rec in caplog.records)
    finally:
        await store.close()


async def test_unlink_route_missing_admin_key_returns_401(tmp_path: Path, caplog):
    # Authorization 헤더 없음(위조 가능성) → 401 + 삭제 안 함(토큰 생존).
    store, provider = await _provider(tmp_path)
    try:
        now = datetime.now(timezone.utc)
        await store.save_kakao_tokens(
            "112233",
            KakaoTokens(
                access_token="A", refresh_token="R", access_expires_at=now,
                scopes=("talk_calendar",), updated_at=now,
            ),
        )
        transport = httpx.ASGITransport(app=_unlink_server(provider).streamable_http_app())
        async with httpx.AsyncClient(transport=transport, base_url="http://localhost") as c:
            with caplog.at_level(logging.WARNING, logger="app.server"):
                r = await c.post("/kakao/unlink", data={"user_id": "112233"})  # 헤더 없음
        assert r.status_code == 401
        assert await store.get_kakao_tokens("112233") is not None  # 삭제 안 됨
        assert any("rejected" in rec.message for rec in caplog.records)
    finally:
        await store.close()


async def test_unlink_route_wrong_admin_key_returns_401(tmp_path: Path):
    # 틀린 어드민 키 → 401 + 삭제 안 함(토큰 생존).
    store, provider = await _provider(tmp_path)
    try:
        now = datetime.now(timezone.utc)
        await store.save_kakao_tokens(
            "112233",
            KakaoTokens(
                access_token="A", refresh_token="R", access_expires_at=now,
                scopes=("talk_calendar",), updated_at=now,
            ),
        )
        transport = httpx.ASGITransport(app=_unlink_server(provider).streamable_http_app())
        async with httpx.AsyncClient(transport=transport, base_url="http://localhost") as c:
            r = await c.post(
                "/kakao/unlink", data={"user_id": "112233"},
                headers={"Authorization": "KakaoAK wrong-key"},
            )
        assert r.status_code == 401
        assert await store.get_kakao_tokens("112233") is not None  # 삭제 안 됨
    finally:
        await store.close()


# --- 5. 익명 discovery 게이트 (ADR-031) ---------------------------------------
# initialize·notifications/initialized·ping·tools/list만 무인증 통과, tools/call은 기존
# Bearer 게이트 그대로. PlayMCP "정보 불러오기"가 무토큰 tools/list에서 401을 받아 도구
# 0개로 덮어쓰는 문제의 대체(수동 listTools 붙여넣기 워크어라운드는 재요청 시 취약).


def _gated_app(provider):
    server = build_server(
        _service(), auth=AuthWiring(provider=provider, issuer_url=ISSUER, resource_url=RESOURCE)
    )
    return build_http_app(server)


async def test_anon_gate_allows_unauthenticated_initialize(tmp_path: Path):
    store, provider = await _provider(tmp_path)
    try:
        async with _running(_gated_app(provider)) as app:
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(transport=transport, base_url=_MCP_BASE_URL) as c:
                r = await c.post(
                    "/mcp",
                    json={
                        "jsonrpc": "2.0", "id": 1, "method": "initialize",
                        "params": {
                            "protocolVersion": "2025-06-18",
                            "capabilities": {},
                            "clientInfo": {"name": "test", "version": "1"},
                        },
                    },
                    headers=_MCP_HEADERS,
                )
        assert r.status_code == 200, r.text
        assert "result" in _sse_json(r.text)
    finally:
        await store.close()


async def test_anon_gate_allows_unauthenticated_tools_list(tmp_path: Path):
    store, provider = await _provider(tmp_path)
    try:
        async with _running(_gated_app(provider)) as app:
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(transport=transport, base_url=_MCP_BASE_URL) as c:
                r = await c.post(
                    "/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
                    headers=_MCP_HEADERS,
                )
        assert r.status_code == 200, r.text
        names = {t["name"] for t in _sse_json(r.text)["result"]["tools"]}
        assert names == EXPECTED_TOOL_NAMES | EXPECTED_WRITE_TOOL_NAMES
    finally:
        await store.close()


async def test_anon_gate_blocks_tools_call_without_token(tmp_path: Path):
    store, provider = await _provider(tmp_path)
    try:
        transport = httpx.ASGITransport(app=_gated_app(provider))
        async with httpx.AsyncClient(transport=transport, base_url="http://localhost") as c:
            r = await c.post(
                "/mcp",
                json={
                    "jsonrpc": "2.0", "id": 1, "method": "tools/call",
                    "params": {"name": "search_place", "arguments": {"query": "x"}},
                },
                headers=_MCP_HEADERS,
            )
        assert r.status_code == 401
        assert "bearer" in r.headers.get("www-authenticate", "").lower()
    finally:
        await store.close()


async def test_anon_gate_allows_tools_call_with_valid_token(tmp_path: Path):
    issuer = _issuer()
    store, provider = await _provider(tmp_path, issuer)
    try:
        token = issuer.mint("778899", scopes=("calendar",))
        async with _running(_gated_app(provider)) as app:
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(transport=transport, base_url=_MCP_BASE_URL) as c:
                r = await c.post(
                    "/mcp",
                    json={
                        "jsonrpc": "2.0", "id": 1, "method": "tools/call",
                        "params": {"name": "search_place", "arguments": {"query": "x"}},
                    },
                    headers={**_MCP_HEADERS, "Authorization": f"Bearer {token}"},
                )
        assert r.status_code == 200, r.text
        assert "result" in _sse_json(r.text)
    finally:
        await store.close()


async def test_anon_gate_blocks_batch_hiding_tools_call(tmp_path: Path):
    # JSON-RPC batch(top-level array) — tools/list와 함께 섞인 tools/call도 게이트로(스머글링 차단).
    store, provider = await _provider(tmp_path)
    try:
        transport = httpx.ASGITransport(app=_gated_app(provider))
        async with httpx.AsyncClient(transport=transport, base_url="http://localhost") as c:
            r = await c.post(
                "/mcp",
                json=[
                    {"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
                    {
                        "jsonrpc": "2.0", "id": 2, "method": "tools/call",
                        "params": {"name": "search_place", "arguments": {"query": "x"}},
                    },
                ],
                headers=_MCP_HEADERS,
            )
        assert r.status_code == 401
    finally:
        await store.close()


async def test_anon_gate_blocks_malformed_json_body(tmp_path: Path):
    store, provider = await _provider(tmp_path)
    try:
        transport = httpx.ASGITransport(app=_gated_app(provider))
        async with httpx.AsyncClient(transport=transport, base_url="http://localhost") as c:
            r = await c.post(
                "/mcp", content=b"{not valid json",
                headers={**_MCP_HEADERS, "Content-Type": "application/json"},
            )
        assert r.status_code == 401
    finally:
        await store.close()


async def test_anon_gate_blocks_missing_method(tmp_path: Path):
    store, provider = await _provider(tmp_path)
    try:
        transport = httpx.ASGITransport(app=_gated_app(provider))
        async with httpx.AsyncClient(transport=transport, base_url="http://localhost") as c:
            r = await c.post("/mcp", json={"jsonrpc": "2.0", "id": 1}, headers=_MCP_HEADERS)
        assert r.status_code == 401
    finally:
        await store.close()


async def test_anon_gate_blocks_non_string_method(tmp_path: Path):
    store, provider = await _provider(tmp_path)
    try:
        transport = httpx.ASGITransport(app=_gated_app(provider))
        async with httpx.AsyncClient(transport=transport, base_url="http://localhost") as c:
            r = await c.post(
                "/mcp", json={"jsonrpc": "2.0", "id": 1, "method": 123}, headers=_MCP_HEADERS
            )
        assert r.status_code == 401
    finally:
        await store.close()


async def test_anon_gate_blocks_non_post_without_token(tmp_path: Path):
    # GET /mcp — 화이트리스트는 POST body의 JSON-RPC method만 본다. non-POST는 그대로 게이트.
    store, provider = await _provider(tmp_path)
    try:
        transport = httpx.ASGITransport(app=_gated_app(provider))
        async with httpx.AsyncClient(transport=transport, base_url="http://localhost") as c:
            r = await c.get("/mcp", headers=_MCP_HEADERS)
        assert r.status_code == 401
    finally:
        await store.close()


async def test_anon_gate_noop_on_anonymous_build():
    # auth=None 빌드 — 게이트 적용 대상 route가 없어 build_http_app은 그대로 통과(회귀 0).
    server = build_server(_service())
    async with _running(build_http_app(server)) as app:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url=_MCP_BASE_URL) as c:
            r = await c.post(
                "/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
                headers=_MCP_HEADERS,
            )
    assert r.status_code == 200, r.text
    names = {t["name"] for t in _sse_json(r.text)["result"]["tools"]}
    assert names == EXPECTED_TOOL_NAMES
