"""HTTP Basic → form-body client 자격 투영 미들웨어 (OAuth 호환 shim, ADR-026 ⓓ).

PlayMCP는 client 자격(client_id/secret)을 RFC 6749 §2.3.1 HTTP Basic 헤더로 보내는데, mcp
SDK(1.28.1) `ClientAuthenticator`는 `client_id`를 **form body에서만** 읽는다(우리 정적 client는
`client_secret_post`로 등록해 secret도 body에서 읽는다). 이 미들웨어는 그 간극만 메운다:
`/token`·`/revoke` POST에 한해 Basic 헤더를 디코드해 form body의 client_id/client_secret로 옮긴다.

**이 미들웨어는 인증을 판단하지 않는다(compatibility shim).** 최종 판단은 SDK/provider의 몫:
  - 대상 경로가 아니거나 POST가 아니면 → body/header를 전혀 건드리지 않고 통과(/mcp·tool 불변).
  - Basic 헤더가 없거나 malformed면 → 재작성 없이 원본 전달(SDK가 client 자격 부재로 reject).
  - body에 이미 client_id가 있으면 → **overwrite 하지 않는다**(명시된 body 자격 우선) → 원본 전달.
그 외(Basic만 있고 body에 client_id 없음)에서만 client_id(+없으면 client_secret)를 form에 주입하고
content-length를 재계산한다(content-type은 유지·부재 시 폼 타입 설정). 토큰·secret 원문은 로그하지 않는다.
"""

from __future__ import annotations

import base64
import binascii
import json
from urllib.parse import parse_qsl, urlencode

import anyio
from starlette.types import ASGIApp, Receive, Scope, Send

_FORM_CONTENT_TYPE = b"application/x-www-form-urlencoded"
_DEFAULT_PATHS = ("/token", "/revoke")
# tools/call은 미포함 — discovery(정보 조회)만 무인증, 실행은 여전히 Bearer 필수(ADR-031).
_ANON_DISCOVERY_METHODS = frozenset(
    {"initialize", "notifications/initialized", "ping", "tools/list"}
)


class BasicAuthFormMiddleware:
    """/token·/revoke POST의 Basic 헤더를 SDK 호환 form 자격으로 투영하는 ASGI 미들웨어."""

    def __init__(self, app: ASGIApp, *, paths: tuple[str, ...] = _DEFAULT_PATHS) -> None:
        self._app = app
        self._paths = frozenset(paths)

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if (
            scope["type"] != "http"
            or scope.get("method") != "POST"
            or scope.get("path") not in self._paths
        ):
            await self._app(scope, receive, send)
            return

        creds = _decode_basic(_header(scope, b"authorization"))
        if creds is None:
            # Basic 없음·malformed → 인증 판단 없이 원본 전달(SDK가 reject).
            await self._app(scope, receive, send)
            return

        body = await _drain_body(receive)
        projected = _project_creds(body, *creds)
        if projected is None:
            # body에 이미 client_id 존재 → overwrite 금지, 원본 유지(이미 소비했으므로 재생).
            await self._app(scope, _replay(body), send)
            return

        await self._app(_with_body(scope, projected), _replay(projected), send)


def _header(scope: Scope, name: bytes) -> bytes | None:
    for key, value in scope.get("headers") or []:
        if key.lower() == name:
            return value
    return None


def _decode_basic(raw: bytes | None) -> tuple[str, str] | None:
    """`Authorization: Basic ...` → (client_id, client_secret). 형식 오류면 None(원본 전달)."""
    if not raw:
        return None
    try:
        scheme, _, param = raw.decode("latin-1").partition(" ")
    except (UnicodeDecodeError, AttributeError):
        return None
    if scheme.lower() != "basic" or not param.strip():
        return None
    try:
        decoded = base64.b64decode(param.strip(), validate=True).decode("utf-8")
    except (binascii.Error, ValueError, UnicodeDecodeError):
        return None
    if ":" not in decoded:
        return None
    client_id, _, client_secret = decoded.partition(":")
    if not client_id:
        return None
    return client_id, client_secret


def _project_creds(body: bytes, client_id: str, client_secret: str) -> bytes | None:
    """form에 client_id(+없으면 client_secret) 주입. 이미 client_id 있으면 None(재작성 안 함)."""
    pairs = parse_qsl(body.decode("latin-1"), keep_blank_values=True)
    keys = {k for k, _ in pairs}
    if "client_id" in keys:
        return None
    pairs.append(("client_id", client_id))
    if "client_secret" not in keys:
        pairs.append(("client_secret", client_secret))
    return urlencode(pairs).encode("latin-1")


def _with_body(scope: Scope, body: bytes) -> Scope:
    """재작성된 body에 맞춰 content-length를 갱신하고 content-type을 보존한다."""
    headers = [(k, v) for k, v in (scope.get("headers") or []) if k.lower() != b"content-length"]
    if not any(k.lower() == b"content-type" for k, _ in headers):
        headers.append((b"content-type", _FORM_CONTENT_TYPE))
    headers.append((b"content-length", str(len(body)).encode("latin-1")))
    new_scope = dict(scope)
    new_scope["headers"] = headers
    return new_scope


def _replay(body: bytes) -> Receive:
    """소비한 body를 downstream이 다시 read할 수 있도록 단일 http.request로 재생한다.

    body 전달 뒤 재호출은 **대기**한다(즉시 disconnect 반환 금지) — SSE 등 응답 스트리밍 중
    receive()를 병행 폴링해 클라이언트 종료를 감지하는 downstream(sse-starlette
    `_listen_for_disconnect`)이 이를 실제 연결 종료로 오인해 스트리밍을 조기 취소하는 것을
    방지한다. 실제 연결 종료 시점엔 그 downstream의 task group이 이 대기를 취소한다.
    """
    done = False

    async def receive() -> dict:
        nonlocal done
        if done:
            await anyio.sleep_forever()
        done = True
        return {"type": "http.request", "body": body, "more_body": False}

    return receive


async def _drain_body(receive: Receive) -> bytes:
    chunks: list[bytes] = []
    more = True
    while more:
        message = await receive()
        if message["type"] != "http.request":
            break
        chunks.append(message.get("body", b""))
        more = message.get("more_body", False)
    return b"".join(chunks)


class AnonymousDiscoveryGate:
    """`/mcp` POST의 JSON-RPC method가 discovery 화이트리스트면 무인증 통과, 그 외는 기존
    `RequireAuthMiddleware`(Bearer 게이트)로 폴백하는 라우팅 shim(ADR-031).

    PlayMCP "정보 불러오기"는 OAuth 게이트 뒤 `/mcp`에서 무토큰 `tools/list`를 쳐 401을 받고
    도구 목록을 0개로 표시한다(수동 listTools 붙여넣기 워크어라운드는 재조회 시 덮어써짐).
    이 게이트는 **인증을 재구현하지 않는다** — discovery 메서드만 게이트된 원본 앱(raw
    StreamableHTTPASGIApp, `gated.app`)으로 직접 보내고, `tools/call`을 포함한 나머지는 그대로
    `gated`(RequireAuthMiddleware)에 위임해 기존 Bearer 검증·provider를 그대로 재사용한다.
    method를 판별할 수 없는 모든 경우(JSON 파싱 실패·batch·method 누락·비문자열·non-POST)는
    안전하게 게이트로 폴백한다(스머글링 방지).
    """

    def __init__(self, gated: ASGIApp) -> None:
        self._gated = gated
        self._raw: ASGIApp = getattr(gated, "app", gated)

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or scope.get("method") != "POST":
            await self._gated(scope, receive, send)
            return

        body = await _drain_body(receive)
        target = self._raw if _jsonrpc_method(body) in _ANON_DISCOVERY_METHODS else self._gated
        await target(scope, _replay(body), send)


def _jsonrpc_method(body: bytes) -> str | None:
    """단일 JSON-RPC 요청 객체의 `method`만 신뢰한다. batch(배열)·malformed·method 누락/비문자열은
    전부 None(→ 게이트 폴백) — 화이트리스트 판정을 실행 대상과 다르게 속일 수 있는 형태를 차단."""
    try:
        parsed = json.loads(body)
    except (json.JSONDecodeError, UnicodeDecodeError):
        return None
    if not isinstance(parsed, dict):
        return None
    method = parsed.get("method")
    return method if isinstance(method, str) else None
