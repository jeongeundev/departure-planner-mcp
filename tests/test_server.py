"""FastMCP 서버 글루 테스트 — PlayMCP 준수 검증.

도구 3개 등록·고유명 · 이름/설명에 "kakao" 부재 · annotations 5종 · 설명 1024자 이내 +
서비스명 병기 · 무상태(stateless). 도구 실행은 service 테스트가 담당(여기선 등록·메타만).
"""

from datetime import datetime, timedelta

import pytest

from app.models import (
    DeparturePlan,
    Itinerary,
    PlaceRef,
    PlaceResult,
    RouteMode,
    RouteOption,
    RoutePlan,
    SlotResult,
    TimelineItem,
    TimelineKind,
    WeatherResult,
)
from app.server import (
    EXPECTED_TOOL_NAMES,
    SERVER_INSTRUCTIONS,
    SERVER_NAME,
    build_server,
    create_service,
)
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


async def test_registers_expected_tools():
    tools = await _server().list_tools()
    assert {t.name for t in tools} == EXPECTED_TOOL_NAMES
    assert len(tools) == 6  # 읽기 5 + plan_route_schedule(E1, read-only)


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
        # PlayMCP 심사 요구(2026-07): 모든 도구 description에 서비스명+서술어 정확 병기.
        assert "언제나가 - AI 일정 비서" in t.description


def test_server_is_stateless():
    # PlayMCP는 무상태 요구.
    assert _server().settings.stateless_http is True


def test_server_instructions_frame_assistant_without_kakao():
    # 서버 수준 안내(ADR-017): 비서 프레이밍 + briefing 우선. "kakao"·특정 캘린더 제품명 금지.
    server = _server()
    assert server.instructions == SERVER_INSTRUCTIONS
    assert "kakao" not in SERVER_INSTRUCTIONS.lower()
    assert "briefing" in SERVER_INSTRUCTIONS and "calendar_suggestion" in SERVER_INSTRUCTIONS


def test_plan_description_leads_with_briefing_and_offers_calendar():
    # plan_departure 설명이 briefing 우선 인용 + calendar_suggestion 제안을 유도해야 한다.
    from app.server import _PLAN_DESC

    assert "briefing" in _PLAN_DESC and "calendar_suggestion" in _PLAN_DESC


def test_plan_description_asks_for_origin_and_forbids_placeholder():
    # 출발지 미제공 시 되묻고 'home' 같은 대체어를 지어내지 말라는 유도(도착 역산 origin UX).
    # 서버엔 집주소 저장이 없어(unresolved로만 되돌아옴) 호출 전 되묻는 게 정답.
    from app.server import _PLAN_DESC

    assert len(_PLAN_DESC) <= 1024  # PlayMCP 1,024자 한도 유지
    assert "ask" in _PLAN_DESC.lower()  # 출발지 없으면 먼저 물어보라
    assert "invent" in _PLAN_DESC.lower() and "'home'" in _PLAN_DESC  # 대체어 날조 금지


def test_server_instructions_ask_for_origin_before_plan_departure():
    # 서버 안내: plan_departure 호출 전 출발지 미확인이면 origin을 먼저 묻고 'home' 등 대체어 금지.
    assert "origin" in SERVER_INSTRUCTIONS
    assert "'home'" in SERVER_INSTRUCTIONS


def test_review_description_guides_trigger_chaining_and_no_invented_place():
    # review_schedule 설명(R1 발견 2): 한국어 트리거 병기 + 캘린더 체이닝 + place 날조 금지.
    from app.server import _REVIEW_DESC

    assert len(_REVIEW_DESC) <= 1024
    assert "일정 정리" in _REVIEW_DESC and "일정 브리핑" in _REVIEW_DESC  # 한국어 트리거 병기
    assert "하루 계획" in _REVIEW_DESC  # 한국어 트리거 병기
    assert "calendar tool" in _REVIEW_DESC  # 캘린더에서 먼저 가져와 넘기라는 체이닝
    assert "never invent" in _REVIEW_DESC  # place 날조 금지


def test_review_description_asks_for_start_from():
    # ADR-021: 호출 전 출발지를 묻고 start_from으로 넘기라는 유도 + 미제공 시 첫 구간 생략 안내.
    from app.server import _REVIEW_DESC

    assert "start_from" in _REVIEW_DESC
    assert "ask" in _REVIEW_DESC.lower()  # 사용자에게 출발지를 물어보라는 유도
    assert "first event" in _REVIEW_DESC  # 미제공 시 첫 일정까지의 이동 구간이 빠진다는 안내
    assert len(_REVIEW_DESC) <= 1024  # PlayMCP 1,024자 한도 유지


def test_server_instructions_guide_calendar_chaining():
    # 서버 안내: 하루 정리/브리핑 요청 시 캘린더 도구에서 일정을 먼저 가져와 review_schedule에 넘기라는 취지.
    assert "review_schedule" in SERVER_INSTRUCTIONS
    assert "calendar tool" in SERVER_INSTRUCTIONS


def test_server_instructions_print_display_verbatim():
    # 서버 안내: display 블록이 있으면 briefing 대신 그대로(verbatim) 출력하라 — 리드 문장 중복 방지.
    assert "display" in SERVER_INSTRUCTIONS and "verbatim" in SERVER_INSTRUCTIONS
    assert "whole answer body instead" in SERVER_INSTRUCTIONS
    assert "already includes the briefing" in SERVER_INSTRUCTIONS


def test_review_description_prints_display_verbatim():
    # review_schedule 설명: 반환된 display 블록을 그대로 출력하라고 안내 + 1024 가드 + "kakao" 부재.
    from app.server import _REVIEW_DESC

    assert len(_REVIEW_DESC) <= 1024
    assert "kakao" not in _REVIEW_DESC.lower()
    assert "`display`" in _REVIEW_DESC and "verbatim" in _REVIEW_DESC
    assert "Lead with the briefing sentence" not in _REVIEW_DESC  # 구 문구 교체 확인


async def test_review_start_from_param_has_description():
    # ADR-021: start_from 파라미터에 inputSchema description이 붙어 호스트 LLM이 출발지를
    # 물어 넘기도록 유도해야 한다(FastMCP가 Field description을 property로 반영).
    tools = await _server().list_tools()
    review = next(t for t in tools if t.name == "review_schedule")
    props = review.inputSchema["properties"]
    assert "start_from" in props
    desc = props["start_from"].get("description", "")
    assert "depart" in desc.lower()  # 출발지(departs from) 관련 안내가 담겼는지
    assert "first event" in desc  # 미제공 시 첫 구간 잠금 해제 안내


def test_server_instructions_review_no_ask_plan_departure_asks():
    # 서버 안내: 하루 정리(review)는 출발지 없어도 진행 — 굳이 먼저 묻지 않는다. 단 plan_departure는
    # origin을 먼저 묻는다(대비 정책 — review 묻지 않기 / 단일 이동은 출발지 필수).
    assert "organize it even without a start point" in SERVER_INSTRUCTIONS
    assert "do not ask just for that" in SERVER_INSTRUCTIONS
    assert "ask for the origin first" in SERVER_INSTRUCTIONS


async def test_review_date_param_optional_with_description():
    # C2: review_schedule에 옵셔널 date 파라미터(CalendarSource 조회 날짜) — additive, 기본 today.
    tools = await _server().list_tools()
    review = next(t for t in tools if t.name == "review_schedule")
    props = review.inputSchema["properties"]
    assert "date" in props
    assert "date" not in review.inputSchema.get("required", [])  # 옵셔널 — 기존 계약 불변
    assert "today" in props["date"].get("description", "").lower()
    assert any(s.get("format") == "date" for s in props["date"].get("anyOf", []))  # date 포맷


async def test_find_slot_date_param_optional_with_description():
    # C2 ④: find_available_slot도 review_schedule과 동일 규칙 — 옵셔널 date(additive).
    tools = await _server().list_tools()
    slot = next(t for t in tools if t.name == "find_available_slot")
    props = slot.inputSchema["properties"]
    assert "date" in props
    assert "date" not in slot.inputSchema.get("required", [])  # 옵셔널
    assert any(s.get("format") == "date" for s in props["date"].get("anyOf", []))


async def test_bad_date_raises_explicit_error_no_silent_today():
    # 잘못된 날짜 형식은 명시적 에러(ToolError) — 조용한 today 폴백 금지(두 도구 동일 규칙).
    from mcp.server.fastmcp.exceptions import ToolError

    server = build_server(_EchoService())
    with pytest.raises(ToolError):
        await server.call_tool("review_schedule", {"date": "garbage"})
    with pytest.raises(ToolError):
        await server.call_tool(
            "find_available_slot", {"place": "강남역", "duration_minutes": 60, "date": "13월"}
        )


class _EchoService:
    """도구 글루가 서비스로 인자를 제대로 넘기는지 검증용(쿼리 echo)."""

    async def search_place(self, query):
        return PlaceResult(query=query, resolved=PlaceRef(name=query, x=1.0, y=2.0))

    async def plan_departure(self, origin, destination, arrive_by, buffer_minutes=None):
        return DeparturePlan(arrive_by=arrive_by, unresolved=[origin, destination])

    async def get_weather(self, place, at_time):
        return WeatherResult(place=PlaceRef(name=place, x=1.0, y=2.0))

    async def review_schedule(self, events=None, start_from=None, buffer_minutes=None, date=None):
        # date는 C2에서 추가된 옵셔널 파라미터(인터페이스 미러링) — 계약·응답 불변.
        return Itinerary(status="need_events", message=start_from or "no-start")

    async def find_available_slot(
        self, place, duration_minutes, events=None, buffer_minutes=None, date=None
    ):
        # date는 C2에서 추가된 옵셔널 파라미터(review_schedule과 동일 규칙, 인터페이스 미러링).
        return SlotResult(message=f"{place}:{duration_minutes}")

    async def plan_route_schedule(
        self, visits, start_from=None, end_place=None, depart_at=None,
        finish_by=None, buffer_minutes=None
    ):
        dep = depart_at or datetime(2026, 7, 8, 10, 0)
        return RoutePlan(
            visit_order=[v.place for v in visits],
            depart_at=dep,
            timeline=[TimelineItem(kind=TimelineKind.SCHEDULE, start=dep, end=dep,
                                   title=visits[0].place)],
            message=start_from or "no-start",
        )


async def test_tools_invoke_service_and_pass_args():
    server = build_server(_EchoService())
    assert "강남역" in str(await server.call_tool("search_place", {"query": "강남역"}))
    plan = await server.call_tool(
        "plan_departure",
        {"origin": "신정역", "destination": "신도림역", "arrive_by": "2026-06-30T01:00:00"},
    )
    assert "신정역" in str(plan) and "신도림역" in str(plan)
    assert "여의도역" in str(await server.call_tool("get_weather", {"place": "여의도역", "at_time": "2026-06-30T01:00:00"}))
    assert "집" in str(await server.call_tool("review_schedule", {"start_from": "집"}))
    slot = await server.call_tool("find_available_slot", {"place": "신림역", "duration_minutes": 90})
    assert "신림역" in str(slot) and "90" in str(slot)
    route = await server.call_tool(
        "plan_route_schedule",
        {"visits": [{"place": "성수 카페"}, {"place": "잠실", "stay_minutes": 30}],
         "start_from": "집"},
    )
    assert "성수 카페" in str(route) and "잠실" in str(route) and "집" in str(route)


async def test_route_visits_inputschema_nested_object():
    # visits는 필수 배열(각 {place, stay_minutes?}). 앵커·시각 파라미터는 옵셔널(additive).
    tools = await _server().list_tools()
    route = next(t for t in tools if t.name == "plan_route_schedule")
    props = route.inputSchema["properties"]
    assert "visits" in props and "visits" in route.inputSchema.get("required", [])
    for opt in ("start_from", "end_place", "depart_at", "finish_by", "buffer_minutes"):
        assert opt in props and opt not in route.inputSchema.get("required", [])


async def test_route_datetimes_have_kst_offset():
    # RoutePlan의 datetime(depart_at·timeline)도 KST 오프셋을 가져야 outputSchema 검증 통과.
    server = build_server(_EchoService())
    _content, structured = await server.call_tool(
        "plan_route_schedule",
        {"visits": [{"place": "A"}, {"place": "B"}], "depart_at": "2026-07-08T10:00:00"},
    )
    assert datetime.fromisoformat(structured["depart_at"]).utcoffset() == timedelta(hours=9)
    assert (
        datetime.fromisoformat(structured["timeline"][0]["start"]).utcoffset()
        == timedelta(hours=9)
    )


class _RouteService(_EchoService):
    """recommended 경로까지 채워 nested datetime 직렬화를 검증."""

    async def plan_departure(self, origin, destination, arrive_by, buffer_minutes=None):
        return DeparturePlan(
            arrive_by=arrive_by,
            recommended=RouteOption(
                mode=RouteMode.SUBWAY, total_time_min=19, walk_min=3, transfer_count=0,
                recommended_departure=datetime(2026, 7, 2, 13, 38),
            ),
        )


async def test_call_tool_datetimes_have_kst_offset():
    # FastMCP structured content의 datetime은 KST 오프셋을 가져야 outputSchema(format=date-time)
    # 검증을 통과한다 — naive면 라이브에서 -32602로 거부됨(회귀 방지).
    server = build_server(_RouteService())
    _content, structured = await server.call_tool(
        "plan_departure",
        {"origin": "신정역", "destination": "신도림역", "arrive_by": "2026-07-02T14:00:00"},
    )
    for val in (structured["arrive_by"], structured["recommended"]["recommended_departure"]):
        assert datetime.fromisoformat(val).utcoffset() == timedelta(hours=9)


def test_create_service_missing_keys_raises(monkeypatch):
    for k in ("KAKAO_REST_KEY", "ODSAY_API_KEY", "KMA_SERVICE_KEY"):
        monkeypatch.delenv(k, raising=False)
    with pytest.raises(RuntimeError):
        create_service()


def test_create_service_with_keys(monkeypatch):
    for k in ("KAKAO_REST_KEY", "ODSAY_API_KEY", "KMA_SERVICE_KEY"):
        monkeypatch.setenv(k, "dummy")
    assert isinstance(create_service(), TripService)


def test_create_service_injects_calendar_source(monkeypatch):
    # C2 배선: calendar_source가 TripService로 전달된다. 인자 없으면 None(익명 모드 100% 보존).
    for k in ("KAKAO_REST_KEY", "ODSAY_API_KEY", "KMA_SERVICE_KEY"):
        monkeypatch.setenv(k, "dummy")
    sentinel = object()
    assert create_service(calendar_source=sentinel)._calendar_source is sentinel
    assert create_service()._calendar_source is None  # 기본 = 익명(소스 없음)
