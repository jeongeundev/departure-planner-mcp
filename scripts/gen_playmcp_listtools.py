#!/usr/bin/env python3
"""PlayMCP 심사용 listTools JSON 생성 — auth 빌드(8도구)를 PlayMCP 정규화 포맷으로 덤프.

PlayMCP는 OAuth 게이트 엔드포인트의 도구를 자동 조회하지 못해(로그인 필요), 등록 화면에서
개발자가 listTools JSON을 **직접 입력**하도록 안내한다. 이 스크립트가 그 JSON을 코드에서
생성한다(배포 서버가 반환하는 것과 동일 스키마). 시크릿·외부호출 없음(더미 provider).

사용:
    .venv/bin/python scripts/gen_playmcp_listtools.py | pbcopy   # → PlayMCP listTools 필드에 붙여넣기

포맷(PlayMCP 실측 규칙, D6 Track2 2026-07-09): 각 속성 노드를 {type, description, anyOf, enum}로
정규화(중첩 items/properties/format/$defs는 버림·description은 null·tool 설명만 보존, annotations 제외).
"""

from __future__ import annotations

import asyncio
import json
import tempfile
from pathlib import Path

import httpx

from app.auth.crypto import TokenCipher
from app.auth.provider import KakaoOAuthProvider
from app.auth.tokens import AccessTokenIssuer
from app.server import AuthWiring, build_server
from app.service import TripService
from app.services.kakao_oauth_client import KakaoOAuthClient
from app.store import SqliteUserStore

ISSUER = "https://eonjenaga.playmcp-endpoint.kakaocloud.io"
RESOURCE = ISSUER + "/mcp"


class _Stub:
    async def search_keyword(self, *a, **k):
        return []

    async def search_routes(self, *a, **k):
        return []

    async def get_forecast_items(self, *a, **k):
        return []


def _norm(node):
    if not isinstance(node, dict):
        return {"type": None, "description": None, "anyOf": None, "enum": None}
    t = node.get("type")
    anyof = node.get("anyOf")
    enum = node.get("enum")
    return {
        "type": t if isinstance(t, str) else None,
        "description": None,
        "anyOf": [_norm(x) for x in anyof] if isinstance(anyof, list) else None,
        "enum": enum if isinstance(enum, list) else None,
    }


def _norm_schema(schema):
    props = schema.get("properties", {}) or {}
    return {
        "type": "object",
        "properties": {k: _norm(v) for k, v in props.items()},
        "required": schema.get("required", []) or [],
    }


async def _handler(request: httpx.Request) -> httpx.Response:  # 호출되지 않음(list_tools엔 OAuth 없음)
    return httpx.Response(404)


async def main() -> None:
    tmp = tempfile.mkdtemp()
    cipher = TokenCipher(TokenCipher.generate_key())
    store = await SqliteUserStore.create(str(Path(tmp) / "gen.db"), cipher=cipher)
    kakao = KakaoOAuthClient(
        "KREST", "KSEC", client=httpx.AsyncClient(transport=httpx.MockTransport(_handler))
    )
    provider = KakaoOAuthProvider(
        kakao=kakao,
        issuer=AccessTokenIssuer(secret="x" * 40, audience=RESOURCE, issuer=ISSUER, kid="k1"),
        store=store,
        client_id="eonjenaga-playmcp-client",
        client_secret="s",
        redirect_uris=("https://playmcp.kakao.com/cb",),
        kakao_client_id="KREST",
        callback_url=ISSUER + "/kakao/callback",
        kakao_scopes=("talk_calendar",),
        client_scopes=("calendar",),
    )
    server = build_server(
        TripService(geocoder=_Stub(), router=_Stub(), weather=_Stub()),
        auth=AuthWiring(provider=provider, issuer_url=ISSUER, resource_url=RESOURCE),
    )
    tools = await server.list_tools()
    out = {
        "tools": [
            {"name": t.name, "description": t.description, "inputSchema": _norm_schema(t.inputSchema)}
            for t in tools
        ]
    }
    print(json.dumps(out, ensure_ascii=False, indent=2))
    await store.close()


if __name__ == "__main__":
    asyncio.run(main())
