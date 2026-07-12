#!/usr/bin/env python3
"""PlayMCP 심사용 listTools JSON 생성 — 익명 빌드(읽기 6도구)를 PlayMCP 정규화 포맷으로 덤프.

PlayMCP 등록 화면에 붙여넣을 listTools JSON을 코드에서 생성한다(배포 서버가 반환하는 것과 동일
스키마). 시크릿·외부호출 없음(더미 서비스). 익명 서버는 PlayMCP '정보 불러오기'가 tools/list를
자동 조회하므로 이 JSON은 기록·수동 폴백용이다.

사용:
    .venv/bin/python scripts/gen_playmcp_listtools.py | pbcopy   # → PlayMCP listTools 필드에 붙여넣기

포맷(PlayMCP 실측 규칙, D6 Track2 2026-07-09): 각 속성 노드를 {type, description, anyOf, enum}로
정규화(중첩 items/properties/format/$defs는 버림·description은 null·tool 설명만 보존, annotations 제외).
"""

from __future__ import annotations

import asyncio
import json

from app.server import build_server
from app.service import TripService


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


async def main() -> None:
    server = build_server(TripService(geocoder=_Stub(), router=_Stub(), weather=_Stub()))
    tools = await server.list_tools()
    out = {
        "tools": [
            {"name": t.name, "description": t.description, "inputSchema": _norm_schema(t.inputSchema)}
            for t in tools
        ]
    }
    print(json.dumps(out, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    asyncio.run(main())
