"""언제나가(Eonjenaga) MCP 서버 — FastMCP로 도구 5개를 노출하는 얇은 글루.

오케스트레이션은 TripService에 있고, 여기서는 도구 등록(설명·annotations)과 트랜스포트만
담당한다. PlayMCP 준수: Streamable HTTP·무상태·이름에 "kakao" 금지·annotations 5종·
영문 설명+서비스명 병기+"언제 호출/비호출". MCP SDK 1.28(프로토콜 2025-03-26~2025-11-25).

실행:
    python -m app.server                       # 개발(stdio)
    MCP_TRANSPORT=http python -m app.server     # 배포(streamable-http)
"""

from __future__ import annotations

import os
from datetime import datetime
from typing import Annotated

from mcp.server.fastmcp import FastMCP
from mcp.types import ToolAnnotations
from pydantic import Field

from app.models import (
    DeparturePlan,
    Itinerary,
    PlaceResult,
    ScheduleEvent,
    SlotResult,
    WeatherResult,
)
from app.service import TripService
from app.services.kakao_client import KakaoClient
from app.services.kma_client import KmaClient
from app.services.odsay_client import OdsayClient

# 서버·도구 식별자 (PlayMCP: "kakao" 금지, 도구명 [A-Za-z0-9_-] 고유).
SERVER_NAME = "Eonjenaga"
# 서버 수준 사용 안내(ADR-017) — 호스트 LLM에게 "일정 비서" 프레이밍 + briefing 우선 인용 +
# 캘린더 도구가 있으면 등록 제안을 유도. "kakao"·특정 캘린더 제품명 금지(일반화된 표현만).
SERVER_INSTRUCTIONS = (
    "언제나가(Eonjenaga) is a scheduling assistant, not a route finder. Frame answers around the "
    "user's appointments and day plan. Begin with each tool's `briefing` text nearly verbatim, "
    "then add the structured details; when a response includes a `display` block, print it verbatim "
    "as the whole answer body instead (it already includes the briefing) — do not re-order or "
    "re-derive its numbers. When the user asks to organize or brief their day and a calendar tool "
    "can list events, fetch those events first and pass them to review_schedule — listing events "
    "alone is not a plan. When organizing a whole day and the conversation does not say where the "
    "user starts from, ask for the departure point first and pass it as start_from. If a calendar "
    "tool is available in this session, offer to register the "
    "`calendar_suggestion` (from plan_departure) or a found free slot as an event or reminder. "
    "Never invent times or places the tools did not return."
)
EXPECTED_TOOL_NAMES = {
    "search_place",
    "plan_departure",
    "get_weather",
    "review_schedule",
    "find_available_slot",
}

# 설명은 영문 + 서비스명 병기(PlayMCP 권장), 1,024자 이내, "언제 호출/비호출" 명시.
_SEARCH_DESC = (
    "Resolve a Korean place or station name to coordinate candidates using "
    "언제나가(Eonjenaga). Returns a single confident match only when the name maps to "
    "exactly one place, otherwise a ranked candidate list to disambiguate with the "
    "user. Call this when a place name is ambiguous before plan_departure, or when "
    "the user just wants a place's location. Do NOT call for departure timing (use "
    "plan_departure) or weather (use get_weather). Never guesses a location."
)
_PLAN_DESC = (
    "Answer 'when do I leave so I am NOT late for ONE appointment?' using 언제나가(Eonjenaga). "
    "From origin, destination, and arrival time it reverse-calculates the recommended departure "
    "plus alternatives. Lead with the `briefing` sentence, then details: each route has labels "
    "(fastest/fewest_transfers/least_walking), a path_summary of stations/lines, travel time, "
    "transfers, fare, a buffer (base + headway wait), a timing_summary, feasibility, and "
    "night/low-frequency warnings. Show the recommended path_summary and EACH alternative in one "
    "line with labels; expand if asked. weather (arrival, info only) is filled ONLY for notable "
    "conditions — mention if present, else skip. If a calendar tool exists, offer calendar_suggestion "
    "as an event. Use when the user asks what time to leave to reach one place. Do NOT use to plan a "
    "whole day (review_schedule), find free time (find_available_slot), or for weather alone "
    "(get_weather). arrive_by is KST; buffer_minutes overrides base. Timetable-based estimates. "
    "Routing powered by ODsay."
)
_WEATHER_DESC = (
    "Get the short-term forecast for a place at a specific time using 언제나가(Eonjenaga): "
    "precipitation probability/type, sky, and temperature. Lead with the briefing sentence, "
    "then details. Resolves the place name first; if ambiguous, returns candidates instead of "
    "guessing. Returns no weather when the time is outside the ~3-day forecast horizon (no "
    "fabrication). at_time is KST. Call this when the user asks about weather at a place/time on "
    "its own. Do NOT call for departure planning (plan_departure already includes arrival weather) "
    "or place lookup (search_place). Source: Korea Meteorological Administration."
)
_REVIEW_DESC = (
    "Turn a whole DAY of multiple events into an executable plan using 언제나가(Eonjenaga). Use "
    "this when the user asks to organize or brief their day (일정 정리·일정 브리핑·하루 계획). "
    "Before calling, ask the user where they start from and pass it as start_from (e.g. home) — "
    "without it the travel leg to the first event is skipped. Given the events (each "
    "{title, place, start, end?}) and start_from, it builds a timeline: when to leave each "
    "location, the transit route, and conflict or past-departure flags. Print the returned "
    "`display` block verbatim. If a calendar tool in this session can list the user's "
    "events, fetch them first, then pass them here to add travel legs and departures — listing "
    "events alone does not answer 'organize my day'. For each event's place, use a specific "
    "station/place name or address from the title or the user's words; omit place when unknown — "
    "never invent one. Do NOT use for a single trip (plan_departure) or to find a free slot "
    "(find_available_slot). Timetable-based estimates. Routing powered by ODsay."
)
_SLOT_DESC = (
    "Find open time windows to fit a new appointment at a place, accounting for travel between "
    "existing events, using 언제나가(Eonjenaga). Given existing events ({title, place, start, end?}) plus "
    "a new place and duration_minutes, it returns the time ranges where you could be at that place "
    "— arriving after the previous event (plus travel and buffer) and leaving in time for the next. "
    "Lead with the briefing sentence, then the windows. "
    "If no events are given it returns status=need_events. Call this when the user asks when they "
    "can squeeze in a meeting, or where there is free time at a place between commitments. Do NOT "
    "call to plan a fixed trip (plan_departure) or to organize a whole day (review_schedule). "
    "Timetable-based estimates. Routing powered by ODsay."
)


def build_server(service: TripService) -> FastMCP:
    """주입된 서비스로 FastMCP 서버를 조립한다(도구 5개 등록). 무상태 HTTP.

    HOST/PORT는 env로 받는다 — 컨테이너(KC)는 0.0.0.0:8080 바인딩, 로컬 기본
    127.0.0.1:8000. stdio 실행 시엔 무시된다.
    """
    server = FastMCP(
        name=SERVER_NAME,
        instructions=SERVER_INSTRUCTIONS,
        stateless_http=True,
        host=os.environ.get("HOST", "127.0.0.1"),
        port=int(os.environ.get("PORT", "8000")),
    )

    @server.tool(
        name="search_place",
        description=_SEARCH_DESC,
        annotations=ToolAnnotations(title="Search place", **_read_only_kwargs()),
    )
    async def search_place(query: str) -> PlaceResult:
        return await service.search_place(query)

    @server.tool(
        name="plan_departure",
        description=_PLAN_DESC,
        annotations=ToolAnnotations(title="Plan departure by arrival time", **_read_only_kwargs()),
    )
    async def plan_departure(
        origin: str,
        destination: str,
        arrive_by: datetime,
        buffer_minutes: int | None = None,
    ) -> DeparturePlan:
        return await service.plan_departure(origin, destination, arrive_by, buffer_minutes)

    @server.tool(
        name="get_weather",
        description=_WEATHER_DESC,
        annotations=ToolAnnotations(title="Get weather", **_read_only_kwargs()),
    )
    async def get_weather(place: str, at_time: datetime) -> WeatherResult:
        return await service.get_weather(place, at_time)

    @server.tool(
        name="review_schedule",
        description=_REVIEW_DESC,
        annotations=ToolAnnotations(title="Review schedule timeline", **_read_only_kwargs()),
    )
    async def review_schedule(
        events: list[ScheduleEvent] | None = None,
        start_from: Annotated[
            str | None,
            Field(description=(
                "Where the user departs from before the first event "
                "(station/place name or address, e.g. home). Ask the user if unknown "
                "— adding it unlocks the travel leg to the first event."
            )),
        ] = None,
        buffer_minutes: int | None = None,
    ) -> Itinerary:
        return await service.review_schedule(events, start_from, buffer_minutes)

    @server.tool(
        name="find_available_slot",
        description=_SLOT_DESC,
        annotations=ToolAnnotations(title="Find available time slot", **_read_only_kwargs()),
    )
    async def find_available_slot(
        place: str,
        duration_minutes: int,
        events: list[ScheduleEvent] | None = None,
        buffer_minutes: int | None = None,
    ) -> SlotResult:
        return await service.find_available_slot(place, duration_minutes, events, buffer_minutes)

    return server


def _read_only_kwargs() -> dict[str, bool]:
    """읽기전용 도구 공통 hint 4종(title은 도구별로 따로)."""
    return {
        "readOnlyHint": True,
        "destructiveHint": False,
        "idempotentHint": True,
        "openWorldHint": True,
    }


def create_service() -> TripService:
    """환경설정(.env)에서 실제 client 3종으로 서비스를 만든다(키 하드코딩 금지).

    - KAKAO_REST_KEY: 카카오 로컬(지오코딩)
    - ODSAY_API_KEY: ODsay(경로)
    - KMA_SERVICE_KEY: 기상청 단기예보(날씨)
    로컬 DB 없음 — 경로·날씨는 라이브, 지오코딩만 인메모리 메모이즈(추후).
    """
    missing = [k for k in ("KAKAO_REST_KEY", "ODSAY_API_KEY", "KMA_SERVICE_KEY") if not os.environ.get(k)]
    if missing:
        raise RuntimeError(f"API 키가 설정되지 않았습니다(.env 확인): {', '.join(missing)}")
    return TripService(
        geocoder=KakaoClient(os.environ["KAKAO_REST_KEY"]),
        router=OdsayClient(os.environ["ODSAY_API_KEY"]),
        weather=KmaClient(os.environ["KMA_SERVICE_KEY"]),
    )


def main() -> None:
    """서버 실행. MCP_TRANSPORT=http면 Streamable HTTP, 아니면 stdio(개발)."""
    server = build_server(create_service())
    transport = "streamable-http" if os.environ.get("MCP_TRANSPORT") == "http" else "stdio"
    server.run(transport=transport)


if __name__ == "__main__":
    main()
