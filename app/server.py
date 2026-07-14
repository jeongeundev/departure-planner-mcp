"""언제나가(Eonjenaga) MCP 서버 — FastMCP로 도구 6개를 노출하는 얇은 글루.

오케스트레이션은 TripService에 있고, 여기서는 도구 등록(설명·annotations)과 트랜스포트만
담당한다. PlayMCP 준수: Streamable HTTP·무상태·이름에 "kakao" 금지·annotations 5종·
영문 설명+서비스명 병기+"언제 호출/비호출". MCP SDK 1.28(프로토콜 2025-03-26~2025-11-25).

익명 읽기전용 — 개인정보 미보유·인증 불필요(ADR-032). 일정의 출처는 사용자의 말(대화 입력)과
호스트 자신의 캘린더 도구이며, 이 서버는 계산 엔진일 뿐 캘린더를 읽지도 쓰지도 않는다.

실행:
    python -m app.server                       # 개발(stdio)
    MCP_TRANSPORT=http python -m app.server     # 배포(streamable-http)
"""

from __future__ import annotations

import logging
import os
from datetime import datetime
from typing import Annotated

from mcp.server.fastmcp import FastMCP
from mcp.types import ToolAnnotations
from pydantic import Field

from app.models import (
    ArrivalPlan,
    DeparturePlan,
    Itinerary,
    LastDeparturePlan,
    PlaceResult,
    RoutePlan,
    RouteVisit,
    ScheduleEvent,
    SlotResult,
    WeatherResult,
)
from app.service import TripService
from app.services.kakao_client import KakaoClient
from app.services.kma_client import KmaClient
from app.services.odsay_client import OdsayClient
from app.services.seoul_bus_client import SeoulBusClient
from app.services.seoul_subway_client import SeoulSubwayClient

logger = logging.getLogger(__name__)

# 서버·도구 식별자 (PlayMCP: "kakao" 금지, 도구명 [A-Za-z0-9_-] 고유).
SERVER_NAME = "Eonjenaga"
# 서버 수준 사용 안내(ADR-017) — 호스트 LLM에게 "일정 비서" 프레이밍 + briefing 우선 인용.
# 익명 읽기전용이라 서버는 캘린더를 읽지도 쓰지도 않는다(등록 유도 문구 없음). "kakao" 금지.
SERVER_INSTRUCTIONS = (
    "언제나가(Eonjenaga) is a scheduling assistant, not a route finder. Frame answers around the "
    "user's appointments and day plan. Begin with each tool's `briefing` text nearly verbatim, "
    "then add the structured details; when a response includes a `display` block, print it verbatim "
    "as the whole answer body instead (it already includes the briefing) — do not re-order or "
    "re-derive its numbers. When the user asks to organize or brief their day and a calendar tool "
    "can list events, fetch those events first and pass them to review_schedule — listing events "
    "alone is not a plan. When organizing a whole day, organize it even without a start point "
    "(only the leg to the first event is skipped) — do not ask just for that. Before plan_departure, "
    "however, if the conversation does not say where the user leaves from, ask for the origin first "
    "— never invent 'home' or a current location. When the user "
    "lists several places to visit but has not fixed the times, use plan_route_schedule to recommend "
    "a visit order. This server only reads and computes — it never registers calendar events. "
    "When review_schedule or find_available_slot returns status=need_events, ask the user for the "
    "day's appointments (title, place, start, optional end) and call the tool again with them — "
    "never invent events. "
    "For 'if I leave now, when will I arrive' use estimate_arrival; for 'when is the last train "
    "home' or getting home late at night use plan_last_departure. "
    "Never invent times or places the tools did not return."
)
EXPECTED_TOOL_NAMES = {
    "search_place",
    "plan_departure",
    "estimate_arrival",
    "plan_last_departure",
    "get_weather",
    "review_schedule",
    "find_available_slot",
    "plan_route_schedule",
}

# 설명은 영문 + 서비스명 병기(PlayMCP 권장), 1,024자 이내, "언제 호출/비호출" 명시.
_SEARCH_DESC = (
    "Resolve a Korean place or station name to coordinate candidates using "
    "언제나가. Returns a single confident match only when the name maps to "
    "exactly one place, otherwise a ranked candidate list to disambiguate with the "
    "user. Call this when a place name is ambiguous before plan_departure, or when "
    "the user just wants a place's location. Do NOT call for departure timing (use "
    "plan_departure) or weather (use get_weather). Never guesses a location."
)
_PLAN_DESC = (
    "Answer 'when do I leave so I am NOT late for ONE appointment?' using 언제나가. "
    "From origin, destination, and arrival time it reverse-calculates the recommended departure "
    "plus alternatives. If the user did not say where they leave from, ASK for the origin first — "
    "never invent 'home' or a current location. Lead with the `briefing` sentence, then details: "
    "each route has labels (fastest/fewest_transfers/least_walking), a path_summary, travel time, "
    "transfers, fare, a buffer (base + headway wait), and night/low-frequency warnings. Show the "
    "recommended route and each alternative with labels. weather (arrival, info only) appears ONLY "
    "when notable. Use when the "
    "user asks what time to leave to reach one place. Do NOT use to plan a whole day "
    "(review_schedule), find free time (find_available_slot), or for weather alone (get_weather). "
    "arrive_by is KST; buffer_minutes overrides base. Timetable-based estimates. "
    "Routing powered by ODsay."
)
_ARRIVAL_DESC = (
    "Answer 'if I leave now (or at a given time), when will I ARRIVE?' using 언제나가 "
    "— the forward direction of plan_departure. From origin, destination, and optional depart_at it "
    "returns the recommended route (earliest arrival) plus alternatives, each with estimated_arrival, "
    "labels, path_summary, travel time, transfers, and fare. depart_at is when the user leaves the "
    "origin; estimated_arrival = travel + expected wait/access. Lead with the `briefing` sentence, then "
    "details. No weather — use get_weather. If the user did not say where they leave from, ASK for "
    "the origin first — never invent 'home' or a current location. Call this when the user asks when "
    "they will arrive if they leave at a given time (지금 나가면 몇 시 도착). Do NOT use to work "
    "backwards from a fixed arrival time (plan_departure), for the last train home (plan_last_departure), "
    "a whole day (review_schedule), or weather (get_weather). depart_at is KST, defaults to now; "
    "buffer_minutes overrides base. Timetable-based estimates. Routing powered by ODsay."
)
_LAST_DESC = (
    "Answer 'by when must I LEAVE to catch the LAST train or bus home?' using 언제나가. "
    "From origin and destination it finds a route home and reverse-calculates the final departure "
    "deadline — the TIGHTEST leg sets the limit — for subway legs and SEOUL city-bus legs (per-stop "
    "last-bus times). Lead with the `briefing` sentence, then: depart_deadline (floored to the minute), "
    "the bottleneck leg, and per-leg constraints. Two axes: resolution_status is resolved (subway "
    "and/or Seoul bus), unsupported (route includes a non-Seoul or unmapped bus — no per-stop last "
    "time, no deadline), unresolved (a leg's last time unconfirmed), no_route, or unresolved_places; "
    "departure_status is available or already_missed, plus can_depart_now. day_type is weekday/Sat/Sun "
    "— public holidays are NOT reflected. Call this for the last train/bus home late at night (막차·집에 "
    "언제 가). Do NOT use for a normal trip (plan_departure), a forward estimate (estimate_arrival), or "
    "a whole day (review_schedule). Timetable-based estimates. Routing powered by ODsay."
)
_WEATHER_DESC = (
    "Get the short-term forecast for a place at a specific time using 언제나가: "
    "precipitation probability/type, sky, and temperature. Lead with the briefing sentence, "
    "then details. Resolves the place name first; if ambiguous, returns candidates instead of "
    "guessing. Returns no weather when the time is outside the ~3-day forecast horizon (no "
    "fabrication). at_time is KST. Call this when the user asks about weather at a place/time on "
    "its own. Do NOT call for departure planning (plan_departure already includes arrival weather) "
    "or place lookup (search_place). Source: Korea Meteorological Administration."
)
_REVIEW_DESC = (
    "Turn a whole DAY of multiple events into an executable plan using 언제나가. Use "
    "this when the user asks to organize or brief their day (일정 정리·일정 브리핑·하루 계획). "
    "Do NOT ask for a start point first — organize the day even without start_from (only the "
    "leg to the first event is skipped); pass start_from (e.g. home) only if the user states it. "
    "Given the events (each "
    "{title, place, start, end?}) and start_from, it builds a timeline: when to leave each "
    "location, the transit route, and conflict or past-departure flags. Print the returned "
    "`display` block verbatim. If a calendar tool can list the user's events, fetch them "
    "first and pass them here — listing "
    "events alone does not answer 'organize my day'. For each event's place, use a specific "
    "station/place name or address from the title or the user's words; omit place when unknown — "
    "never invent one. Do NOT use for a single trip (plan_departure) or to find a free slot "
    "(find_available_slot). Timetable-based estimates. Routing powered by ODsay."
)
_SLOT_DESC = (
    "Find open time windows to fit a new appointment at a place, accounting for travel between "
    "existing events, using 언제나가. Given existing events ({title, place, start, end?}) plus "
    "a new place and duration_minutes, it returns the time ranges where you could be at that place "
    "— arriving after the previous event (plus travel and buffer) and leaving in time for the next. "
    "Lead with the briefing sentence, then the windows. "
    "If no events are given it returns status=need_events — ask the user for their existing "
    "appointments, then call again with them. Call this when the user asks when they "
    "can squeeze in a meeting, or where there is free time at a place between commitments. Do NOT "
    "call to plan a fixed trip (plan_departure) or to organize a whole day (review_schedule). "
    "Timetable-based estimates. Routing powered by ODsay."
)
_ROUTE_DESC = (
    "Plan the best visit ORDER for several places, using 언제나가. "
    "Call this when the user lists multiple places and asks how to route between them (동선 추천·"
    "순서 짜줘·어떻게 돌면 좋아) but has NOT fixed the times yet. Give 2–6 places (each {place, "
    "stay_minutes?}); optional start_from, end_place, depart_at (KST, defaults to now), finish_by, "
    "buffer_minutes. It geocodes the places, finds a low-travel order, and returns a timeline "
    "(visits + transit legs) and visit_order with a rationale. When two orders tie on total travel "
    "time the rationale says so and the alternatives are marked equivalent — no false ranking. "
    "Print the returned `display` block verbatim. This only RECOMMENDS a visit order — it does NOT "
    "touch any calendar. If any place is "
    "ambiguous it returns status=unresolved with candidates instead of guessing. Do NOT use for a "
    "single trip with a known arrival time (plan_departure), events already scheduled "
    "(review_schedule), or a free slot (find_available_slot). Timetable-based estimates. "
    "Routing powered by ODsay."
)


def build_server(service: TripService) -> FastMCP:
    """주입된 서비스로 FastMCP 서버를 조립한다(읽기 6도구 등록). 무상태 HTTP·익명 읽기전용.

    HOST/PORT는 env로 받는다 — 컨테이너(KC)는 0.0.0.0:8080 바인딩, 로컬 기본
    127.0.0.1:8000. stdio 실행 시엔 무시된다. 인증 없이 `/mcp`를 그대로 노출한다.
    """
    server = FastMCP(
        name=SERVER_NAME,
        instructions=SERVER_INSTRUCTIONS,
        stateless_http=True,
        host=os.environ.get("HOST", "127.0.0.1"),
        port=int(os.environ.get("PORT", "8000")),
    )

    from starlette.requests import Request
    from starlette.responses import PlainTextResponse

    @server.custom_route("/health", methods=["GET"])
    async def _health(request: Request) -> PlainTextResponse:
        # liveness 전용(DB 미접촉·인증 면제) — 컨테이너/KC 헬스체크.
        return PlainTextResponse("ok")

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
        name="estimate_arrival",
        description=_ARRIVAL_DESC,
        annotations=ToolAnnotations(
            title="Estimate arrival from departure", **_read_only_kwargs()
        ),
    )
    async def estimate_arrival(
        origin: str,
        destination: str,
        depart_at: Annotated[
            datetime | None,
            Field(description="When the user leaves (KST). Defaults to now when omitted."),
        ] = None,
        buffer_minutes: int | None = None,
    ) -> ArrivalPlan:
        return await service.estimate_arrival(origin, destination, depart_at, buffer_minutes)

    @server.tool(
        name="plan_last_departure",
        description=_LAST_DESC,
        annotations=ToolAnnotations(
            title="Plan last-train departure deadline", **_read_only_kwargs()
        ),
    )
    async def plan_last_departure(
        origin: str,
        destination: str,
        buffer_minutes: int | None = None,
    ) -> LastDeparturePlan:
        return await service.plan_last_departure(origin, destination, buffer_minutes)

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
                "(station/place name or address, e.g. home). Optional — do NOT ask just for "
                "this; pass it only if the user states it, to add the leg to the first event."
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
        return await service.find_available_slot(
            place, duration_minutes, events, buffer_minutes
        )

    @server.tool(
        name="plan_route_schedule",
        description=_ROUTE_DESC,
        # read-only(추천만) — 캘린더 write는 하지 않는다(ADR-030 ⓖ).
        annotations=ToolAnnotations(title="Plan route schedule", **_read_only_kwargs()),
    )
    async def plan_route_schedule(
        visits: Annotated[
            list[RouteVisit],
            Field(description=(
                "Places to visit (2–6), each {place: name/address, stay_minutes?: default 60}. "
                "The tool finds a low-travel order between them."
            )),
        ],
        start_from: Annotated[
            str | None,
            Field(description=(
                "Where the user starts from (station/place name or address, e.g. home). "
                "Ask if unknown — anchors the first leg of the route."
            )),
        ] = None,
        end_place: Annotated[
            str | None,
            Field(description="Where the user should end up (optional final destination)."),
        ] = None,
        depart_at: Annotated[
            datetime | None,
            Field(description="When the user leaves (KST). Defaults to now when omitted."),
        ] = None,
        finish_by: Annotated[
            datetime | None,
            Field(description="Target time to finish the whole route by (KST, optional)."),
        ] = None,
        buffer_minutes: int | None = None,
    ) -> RoutePlan:
        return await service.plan_route_schedule(
            visits, start_from, end_place, depart_at, finish_by, buffer_minutes
        )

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
    - SEOUL_SUBWAY_KEY(선택): 서울 지하철 실시간 도착 — 임박 출발 첫-leg 대기 보강(ADR-035).
      미설정이면 실시간 없이 배차평균으로 동작(graceful degrade).
    - SEOUL_BIS_KEY(선택): 서울 버스 막차(정류소별)·첫-leg 실시간(ADR-035). 미설정이면 버스
      막차=unsupported·버스 첫-leg 실시간 미사용(graceful degrade).
    로컬 DB 없음 — 경로·날씨·실시간은 라이브, 지오코딩만 인메모리 메모이즈(추후).
    """
    missing = [k for k in ("KAKAO_REST_KEY", "ODSAY_API_KEY", "KMA_SERVICE_KEY") if not os.environ.get(k)]
    if missing:
        raise RuntimeError(f"API 키가 설정되지 않았습니다(.env 확인): {', '.join(missing)}")
    subway_key = os.environ.get("SEOUL_SUBWAY_KEY")
    bus_key = os.environ.get("SEOUL_BIS_KEY")
    return TripService(
        geocoder=KakaoClient(os.environ["KAKAO_REST_KEY"]),
        router=OdsayClient(os.environ["ODSAY_API_KEY"]),
        weather=KmaClient(os.environ["KMA_SERVICE_KEY"]),
        realtime=SeoulSubwayClient(subway_key) if subway_key else None,
        bus=SeoulBusClient(bus_key) if bus_key else None,
    )


def main() -> None:
    """서버 실행. MCP_TRANSPORT=http면 Streamable HTTP, 아니면 stdio(개발). 익명 읽기전용."""
    http = os.environ.get("MCP_TRANSPORT") == "http"
    server = build_server(create_service())
    server.run(transport="streamable-http" if http else "stdio")


if __name__ == "__main__":
    main()
