"""FastMCP 서버 글루 테스트 — PlayMCP 준수 검증.

도구 3개 등록·고유명 · 이름/설명에 "kakao" 부재 · annotations 5종 · 설명 1024자 이내 +
서비스명 병기 · 무상태(stateless). 도구 실행은 service 테스트가 담당(여기선 등록·메타만).
"""

from app.server import EXPECTED_TOOL_NAMES, SERVER_NAME, build_server
from app.service import TripService


class _Stub:
    async def search_keyword(self, *a, **k):
        return []

    async def search_routes(self, *a, **k):
        return []

    async def get_forecast_items(self, *a, **k):
        return []


def _server():
    stub = _Stub()
    return build_server(TripService(geocoder=stub, router=stub, weather=stub))


async def test_registers_three_expected_tools():
    tools = await _server().list_tools()
    assert {t.name for t in tools} == EXPECTED_TOOL_NAMES
    assert len(tools) == 3


async def test_no_kakao_in_identifiers_or_descriptions():
    server = _server()
    assert "kakao" not in SERVER_NAME.lower()
    for t in await server.list_tools():
        assert "kakao" not in t.name.lower()
        assert "kakao" not in (t.description or "").lower()


async def test_annotations_all_five_set():
    for t in await _server().list_tools():
        a = t.annotations
        assert a is not None
        assert a.title  # 1) title
        assert a.readOnlyHint is True  # 2)
        assert a.destructiveHint is False  # 3)
        assert a.idempotentHint is True  # 4)
        assert a.openWorldHint is True  # 5)


async def test_descriptions_bounded_and_branded():
    for t in await _server().list_tools():
        assert t.description and len(t.description) <= 1024
        assert "Tteona" in t.description  # 서비스명 병기


def test_server_is_stateless():
    # PlayMCP는 무상태 요구.
    assert _server().settings.stateless_http is True
