"""언제나가(Eonjenaga) MCP 서버 — FastMCP로 도구 5개를 노출하는 얇은 글루.

오케스트레이션은 TripService에 있고, 여기서는 도구 등록(설명·annotations)과 트랜스포트만
담당한다. PlayMCP 준수: Streamable HTTP·무상태·이름에 "kakao" 금지·annotations 5종·
영문 설명+서비스명 병기+"언제 호출/비호출". MCP SDK 1.28(프로토콜 2025-03-26~2025-11-25).

실행:
    python -m app.server                       # 개발(stdio)
    MCP_TRANSPORT=http python -m app.server     # 배포(streamable-http)
"""

from __future__ import annotations

import logging
import os
from dataclasses import dataclass
from datetime import date, datetime
from typing import TYPE_CHECKING, Annotated, Literal
from urllib.parse import urlsplit

from mcp.server.auth.settings import AuthSettings
from mcp.server.fastmcp import FastMCP
from mcp.server.transport_security import TransportSecuritySettings
from mcp.types import ToolAnnotations
from pydantic import Field

from app.models import (
    CreateEventResult,
    DeparturePlan,
    Itinerary,
    PlaceResult,
    RoutePlan,
    RouteVisit,
    ScheduleEvent,
    SlotResult,
    TravelSyncResult,
    WeatherResult,
)
from app.service import CalendarSource, CalendarWriter, TripService
from app.services.kakao_client import KakaoClient
from app.services.kma_client import KmaClient
from app.services.odsay_client import OdsayClient

if TYPE_CHECKING:
    from app.auth.provider import KakaoOAuthProvider

logger = logging.getLogger(__name__)

# DNS rebinding 보호를 켤 때(터널) 로컬 접근을 함께 허용하기 위한 host 패턴(FastMCP 기본과 동형).
_LOCAL_HOSTS = ("127.0.0.1:*", "localhost:*", "[::1]:*")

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
    "alone is not a plan. When organizing a whole day, organize it even without a start point "
    "(only the leg to the first event is skipped) — do not ask just for that. Before plan_departure, "
    "however, if the conversation does not say where the user leaves from, ask for the origin first "
    "— never invent 'home' or a current location. When the user "
    "lists several places to visit but has not fixed the times, use plan_route_schedule to recommend "
    "a visit order; if they approve, register each visit with create_calendar_event. If a calendar "
    "tool is available in this session, offer to register the "
    "`calendar_suggestion` (from plan_departure), a route plan's `calendar_suggestions`, or a found "
    "free slot as an event or reminder. "
    "Never invent times or places the tools did not return."
)
EXPECTED_TOOL_NAMES = {
    "search_place",
    "plan_departure",
    "get_weather",
    "review_schedule",
    "find_available_slot",
    "plan_route_schedule",
}
# 쓰기 도구는 **auth build에서만** 노출된다(익명 모드는 읽기 5도구만, ADR-028). D3=+1, D4=+2.
EXPECTED_WRITE_TOOL_NAMES = {
    "create_calendar_event",
    "sync_travel_blocks",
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
    "plus alternatives. If the user did not say where they leave from, ASK for the origin first — "
    "never invent 'home' or a current location. Lead with the `briefing` sentence, then details: "
    "each route has labels (fastest/fewest_transfers/least_walking), a path_summary, travel time, "
    "transfers, fare, a buffer (base + headway wait), and night/low-frequency warnings. Show the "
    "recommended route and each alternative with labels. weather (arrival, info only) appears ONLY "
    "when notable. If a calendar tool exists, offer calendar_suggestion as an event. Use when the "
    "user asks what time to leave to reach one place. Do NOT use to plan a whole day "
    "(review_schedule), find free time (find_available_slot), or for weather alone (get_weather). "
    "arrive_by is KST; buffer_minutes overrides base. Timetable-based estimates. "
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
    "existing events, using 언제나가(Eonjenaga). Given existing events ({title, place, start, end?}) plus "
    "a new place and duration_minutes, it returns the time ranges where you could be at that place "
    "— arriving after the previous event (plus travel and buffer) and leaving in time for the next. "
    "Lead with the briefing sentence, then the windows. "
    "If no events are given it returns status=need_events. Call this when the user asks when they "
    "can squeeze in a meeting, or where there is free time at a place between commitments. Do NOT "
    "call to plan a fixed trip (plan_departure) or to organize a whole day (review_schedule). "
    "Timetable-based estimates. Routing powered by ODsay."
)
_ROUTE_DESC = (
    "Plan the best visit ORDER for several places, using 언제나가(Eonjenaga). "
    "Call this when the user lists multiple places and asks how to route between them (동선 추천·"
    "순서 짜줘·어떻게 돌면 좋아) but has NOT fixed the times yet. Give 2–6 places (each {place, "
    "stay_minutes?}); optional start_from, end_place, depart_at (KST, defaults to now), finish_by, "
    "buffer_minutes. It geocodes the places, finds a low-travel order, and returns a timeline "
    "(visits + transit legs), visit_order with a rationale, and calendar_suggestions. "
    "Print the returned `display` block verbatim. This only RECOMMENDS — it does NOT touch the "
    "calendar; if the user approves, register each visit with create_calendar_event. If any place is "
    "ambiguous it returns status=unresolved with candidates instead of guessing. Do NOT use for a "
    "single trip with a known arrival time (plan_departure), events already scheduled "
    "(review_schedule), or a free slot (find_available_slot). Timetable-based estimates. "
    "Routing powered by ODsay."
)
_CREATE_EVENT_DESC = (
    "Register a real appointment on the user's calendar with 언제나가(Eonjenaga). Call ONLY when "
    "the user explicitly asks to add/register/save an event (e.g. '내일 10시 신도림 미팅 등록해줘') "
    "— never as a side effect of organizing or reviewing a day. Requires start (KST); end defaults "
    "to +1 hour when omitted. title is OPTIONAL — if the user does not name the event, do NOT ask "
    "for one; a default is used (the place name plus '약속', or '약속'). place is optional — when given it is geocoded to attach "
    "coordinates, and if the name is ambiguous the event is still registered by name with "
    "candidates returned for the user to confirm (name_only=true). A placeless event is accepted. "
    "Registers to the user's base calendar (this is a real event, not a travel block). For a "
    "departure/travel event, pass reminders=[0] to alert at departure time. This CREATES "
    "data — show the title/start/end summary and confirm with the user before calling. Do NOT use "
    "to compute a departure time (plan_departure) or to sync travel blocks (sync_travel_blocks)."
)
_SYNC_DESC = (
    "Sync computed travel blocks (the legs between the user's events) into a dedicated calendar with "
    "언제나가(Eonjenaga). Call ONLY when the user explicitly asks to put their travel/departure times "
    "on the calendar — never as a side effect of reviewing a day. Given the day's events "
    "({title, place, start, end?}) and start_from, it computes each leg and idempotently upserts one "
    "travel block per leg into a dedicated sub-calendar: unchanged legs are kept (no rewrite), "
    "changed legs are replaced, and stale blocks WITHIN the synced time span are cleared — blocks "
    "outside this sync's span are left untouched, so partial-day syncs are safe. This MODIFIES the "
    "calendar (creates/updates/deletes travel blocks) — confirm with the user first. Do NOT use to "
    "register a real appointment (create_calendar_event) or to just review a day (review_schedule)."
)


@dataclass(frozen=True)
class AuthWiring:
    """build_server에 OAuth AS를 붙이는 조립 결과(조립은 create_auth_wiring, env→provider).

    provider는 SDK `OAuthAuthorizationServerProvider`(우리 `KakaoOAuthProvider`). issuer_url·
    resource_url은 RFC 8414/8707 메타데이터와 토큰 aud로 쓰인다. allowed_hosts가 비어 있지
    않을 때만 DNS rebinding 보호를 켠다(터널 host 허용, 로컬은 _LOCAL_HOSTS로 함께 허용).
    """

    provider: "KakaoOAuthProvider"
    issuer_url: str
    resource_url: str
    required_scopes: tuple[str, ...] = ()
    allowed_hosts: tuple[str, ...] = ()
    # 인증 세션에서 events 미제공 시 톡캘린더를 읽는 소스(C2). provider와 **같은 store**로
    # 조립돼야 콜백이 저장한 토큰을 읽는다(create_auth_wiring). 익명 모드(auth=None)엔 없음.
    calendar_source: CalendarSource | None = None
    # 쓰기 포트(D3/D4). KakaoTalkCalendarSource가 source·writer 둘 다라 보통 같은 객체다.
    calendar_writer: CalendarWriter | None = None


def build_server(service: TripService, *, auth: AuthWiring | None = None) -> FastMCP:
    """주입된 서비스로 FastMCP 서버를 조립한다(도구 5개 등록). 무상태 HTTP.

    HOST/PORT는 env로 받는다 — 컨테이너(KC)는 0.0.0.0:8080 바인딩, 로컬 기본
    127.0.0.1:8000. stdio 실행 시엔 무시된다.

    auth를 주면 OAuth AS로 무장한다(ADR-026 γ): SDK가 `/.well-known/oauth-authorization-server`·
    `/authorize`·`/token`을 마운트하고 `/mcp`를 Bearer 게이트로 감싸며(provider.load_access_token
    검증), `/kakao/callback`·`/kakao/unlink`를 custom route(인증 면제)로 더한다. **auth=None(기본)
    이면 익명 읽기전용 — 기존 5도구 계약·동작·라우트가 오늘과 100% 동일**(기존 호출처·prod 경로).
    """
    fastmcp_kwargs: dict[str, object] = dict(
        name=SERVER_NAME,
        instructions=SERVER_INSTRUCTIONS,
        stateless_http=True,
        host=os.environ.get("HOST", "127.0.0.1"),
        port=int(os.environ.get("PORT", "8000")),
    )
    if auth is not None:
        fastmcp_kwargs["auth_server_provider"] = auth.provider
        fastmcp_kwargs["auth"] = AuthSettings(
            issuer_url=auth.issuer_url,
            resource_server_url=auth.resource_url,
            required_scopes=list(auth.required_scopes),
        )
        if auth.allowed_hosts:
            fastmcp_kwargs["transport_security"] = TransportSecuritySettings(
                enable_dns_rebinding_protection=True,
                allowed_hosts=[*_LOCAL_HOSTS, *auth.allowed_hosts],
            )
    server = FastMCP(**fastmcp_kwargs)

    from starlette.requests import Request
    from starlette.responses import PlainTextResponse

    @server.custom_route("/health", methods=["GET"])
    async def _health(request: Request) -> PlainTextResponse:
        # liveness 전용(DB 미접촉·인증 면제) — 컨테이너/KC 헬스체크.익명·auth 빌드 공통.
        # Supabase pause 방어(keep-alive)는 별도 GitHub Actions cron(DB SELECT 1)로 분리.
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
        date: Annotated[
            date | None,
            Field(description=(
                "The KST calendar date to review, e.g. 2026-07-08. Defaults to today "
                "when omitted. Only used when events are read from a connected calendar; "
                "ignored if you pass events explicitly."
            )),
        ] = None,
    ) -> Itinerary:
        return await service.review_schedule(events, start_from, buffer_minutes, date)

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
        date: Annotated[
            date | None,
            Field(description=(
                "The KST calendar date to search, e.g. 2026-07-08. Defaults to today "
                "when omitted. Only used when events are read from a connected calendar; "
                "ignored if you pass events explicitly."
            )),
        ] = None,
    ) -> SlotResult:
        return await service.find_available_slot(
            place, duration_minutes, events, buffer_minutes, date
        )

    @server.tool(
        name="plan_route_schedule",
        description=_ROUTE_DESC,
        # read-only(추천만) — 익명·auth 양쪽 노출(ADR-030 ⓖ). 캘린더 write는 하지 않는다.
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

    if auth is not None:
        _register_write_tools(server, service)  # 쓰기 도구는 auth build에만(익명은 읽기 5도구)
        _register_auth_routes(server, auth.provider)
    return server


def build_http_app(server: FastMCP):
    """`server.streamable_http_app()`에 익명 discovery 게이트를 적용해 반환(ADR-031).

    auth 빌드의 `/mcp` Route는 SDK가 `RequireAuthMiddleware`로 감싸는데, PlayMCP "정보
    불러오기"는 그 뒤에서 무토큰 `tools/list`를 쳐 401 → 도구 0개로 표시된다. 여기서 그 Route의
    endpoint를 `AnonymousDiscoveryGate`로 한 번 더 감싸 `initialize`·`tools/list` 등 discovery만
    pre-auth 허용하고 `tools/call`은 원래 게이트로 그대로 폴백시킨다(OAuth 검증 재구현 없음).
    익명 빌드(auth=None)는 감쌀 `RequireAuthMiddleware` route가 없어 그대로 통과(no-op, 회귀 0).
    """
    from mcp.server.auth.middleware.bearer_auth import RequireAuthMiddleware
    from starlette.routing import Route

    from app.auth.middleware import AnonymousDiscoveryGate

    app = server.streamable_http_app()
    for route in app.routes:
        if isinstance(route, Route) and isinstance(route.app, RequireAuthMiddleware):
            route.app = AnonymousDiscoveryGate(route.app)
    return app


def _register_write_tools(server: FastMCP, service: TripService) -> None:
    """쓰기 도구를 **auth build에서만** 등록한다(ADR-028). 익명 모드엔 노출되지 않는다.

    annotations는 읽기(readOnly)와 달리 쓰기 프로파일(_write_kwargs) — create는 비멱등·비파괴.
    사용자 명시 요청 후에만 실행(description·서버 instructions로 못박음, ADR-025 ⓐ).
    """

    @server.tool(
        name="create_calendar_event",
        description=_CREATE_EVENT_DESC,
        annotations=ToolAnnotations(title="Create calendar event", **_write_kwargs()),
    )
    async def create_calendar_event(
        start: datetime,
        title: str | None = None,
        end: datetime | None = None,
        place: str | None = None,
        reminders: Annotated[
            list[int] | None,
            Field(description=(
                "Minute offsets before start for alarms (KST); [0] alerts exactly at the start "
                "time. For a departure/travel event pass [0] so the user is pinged when to "
                "leave. Kakao allows at most 2 alarms in 5-minute steps; omit for no alarm."
            )),
        ] = None,
        memo: Annotated[
            str | None,
            Field(description=(
                "Optional free-text note saved to the event's description (shown in the event "
                "detail, not the notification popup). For a travel event put the route here, "
                "e.g. '🚇 강남 -[2호선]- 잠실'."
            )),
        ] = None,
        kind: Annotated[
            Literal["appointment", "travel"],
            Field(description=(
                "Event kind. Use 'travel' for a travel/departure block you computed (so it is "
                "excluded from review_schedule and does not get its own travel leg); use the "
                "default 'appointment' for a normal user appointment."
            )),
        ] = "appointment",
    ) -> CreateEventResult:
        return await service.create_calendar_event(
            title, start, end, place, reminders, memo, kind
        )

    @server.tool(
        name="sync_travel_blocks",
        description=_SYNC_DESC,
        annotations=ToolAnnotations(
            title="Sync travel blocks",
            **_write_kwargs(destructive=True, idempotent=True),  # 기존 블록 갱신·정리(파괴)·멱등
        ),
    )
    async def sync_travel_blocks(
        events: list[ScheduleEvent] | None = None,
        start_from: Annotated[
            str | None,
            Field(description=(
                "Where the user departs from before the first event (station/place name or "
                "address, e.g. home). Without it the leg to the first event is skipped."
            )),
        ] = None,
        buffer_minutes: int | None = None,
        date: Annotated[
            date | None,
            Field(description=(
                "The KST calendar date to sync, e.g. 2026-07-08. Defaults to today when omitted. "
                "Only used when events are read from a connected calendar; ignored if you pass events."
            )),
        ] = None,
    ) -> TravelSyncResult:
        return await service.sync_travel_blocks(events, start_from, buffer_minutes, date)


def _register_auth_routes(server: FastMCP, provider: "KakaoOAuthProvider") -> None:
    """SDK가 만들지 않는 카카오 왕복 라우트를 custom route(인증 면제)로 더한다.

    `/kakao/callback` — 카카오 code 교환 → 우리 auth code 발급 → PlayMCP로 302(위조 콜백은
    돌려보낼 곳을 몰라 400, open-redirector 방지). `/kakao/unlink` — 연결 해제 웹훅(회원번호로
    저장분 삭제, 항상 200·3초 내). SDK의 Bearer 게이트는 `/mcp`만 감싼다(custom route는 면제).
    """
    from starlette.requests import Request
    from starlette.responses import RedirectResponse, Response

    from app.auth.provider import CallbackError

    @server.custom_route("/kakao/callback", methods=["GET"])
    async def kakao_callback(request: Request) -> Response:
        try:
            url = await provider.resolve_kakao_callback(dict(request.query_params))
        except CallbackError:
            return Response("invalid callback", status_code=400)
        return RedirectResponse(url, status_code=302)

    @server.custom_route("/kakao/unlink", methods=["POST"])
    async def kakao_unlink(request: Request) -> Response:
        # 카카오 연결 해제 알림(form: app_id·user_id·referrer_type). user_id=회원번호로 삭제.
        # 진위 검증 먼저(Authorization: KakaoAK <대표 어드민 키>) — 위조·누락은 401로 거부해
        # 무인증 파괴적 삭제를 차단. 통과 뒤엔 카카오 3초 200 기대에 맞춰 사용자 없음·삭제 오류에도
        # 항상 200(smoke §60). 회원번호·토큰·키는 로그 미기록.
        if not provider.check_unlink_authorization(request.headers.get("Authorization")):
            logger.warning("kakao unlink webhook rejected: invalid or missing admin key")
            return Response(status_code=401)
        form = await request.form()
        user_id = form.get("user_id")
        if not user_id:
            logger.warning("kakao unlink webhook missing user_id; skipping deletion")
            return Response(status_code=200)
        try:
            await provider.handle_unlink(str(user_id))
        except Exception:  # 삭제 실패(DB 오류 등)해도 200 유지, 예외는 로그로 관측
            logger.exception("kakao unlink deletion failed")
            return Response(status_code=200)
        logger.info("kakao unlink deletion succeeded")
        return Response(status_code=200)


def _read_only_kwargs() -> dict[str, bool]:
    """읽기전용 도구 공통 hint 4종(title은 도구별로 따로)."""
    return {
        "readOnlyHint": True,
        "destructiveHint": False,
        "idempotentHint": True,
        "openWorldHint": True,
    }


def _write_kwargs(*, destructive: bool = False, idempotent: bool = False) -> dict[str, bool]:
    """쓰기 도구 hint 4종. create_calendar_event=비멱등·비파괴 / sync_travel_blocks(D4)=멱등·파괴."""
    return {
        "readOnlyHint": False,
        "destructiveHint": destructive,
        "idempotentHint": idempotent,
        "openWorldHint": True,
    }


def create_service(
    *,
    calendar_source: CalendarSource | None = None,
    calendar_writer: CalendarWriter | None = None,
) -> TripService:
    """환경설정(.env)에서 실제 client 3종으로 서비스를 만든다(키 하드코딩 금지).

    - KAKAO_REST_KEY: 카카오 로컬(지오코딩)
    - ODSAY_API_KEY: ODsay(경로)
    - KMA_SERVICE_KEY: 기상청 단기예보(날씨)
    로컬 DB 없음 — 경로·날씨는 라이브, 지오코딩만 인메모리 메모이즈(추후).

    calendar_source(옵션): 인증 세션의 톡캘린더 소스(C2). 없으면 events 인자만 쓰는 익명 모드
    (기본·기존 계약 100% 보존) — main()의 익명 경로는 인자 없이 호출한다.
    """
    missing = [k for k in ("KAKAO_REST_KEY", "ODSAY_API_KEY", "KMA_SERVICE_KEY") if not os.environ.get(k)]
    if missing:
        raise RuntimeError(f"API 키가 설정되지 않았습니다(.env 확인): {', '.join(missing)}")
    return TripService(
        geocoder=KakaoClient(os.environ["KAKAO_REST_KEY"]),
        router=OdsayClient(os.environ["ODSAY_API_KEY"]),
        weather=KmaClient(os.environ["KMA_SERVICE_KEY"]),
        calendar_source=calendar_source,
        calendar_writer=calendar_writer,
    )


def _dsn_port(dsn: str) -> int | None:
    """DSN 포트를 안전 추출(값 미출력·malformed면 None). 6543=Supavisor 트랜잭션 모드 감지용."""
    try:
        return urlsplit(dsn).port
    except ValueError:
        return None


async def _create_user_store():
    """`USERSTORE_DB_URL` 토글로 프로덕션(Postgres)·개발(SQLite) 어댑터를 고른다(ADR-029 ⓓ).

    OAuth AS(create_auth_wiring) 문맥에서만 호출되며, `MCP_TOKEN_CIPHER_KEY`는 호출 전
    required 검증을 통과한 상태다. **현재 이벤트 루프에서** 연다(연결이 생성 루프에 귀속되므로
    반드시 serve와 동일 루프, ADR-026 ⓕ).

    - `USERSTORE_DB_URL` 있음 → `PostgresUserStore`(프로덕션). asyncpg는 이 경로에서만 지연 import.
    - 없음 + `USERSTORE_ALLOW_SQLITE` 미설정 → RuntimeError(개발 store의 무언 프로덕션 투입 차단).
    - 없음 + `USERSTORE_ALLOW_SQLITE=1` → `SqliteUserStore`(개발/터널 E2E 한정).
    """
    from app.auth.crypto import TokenCipher

    cipher = TokenCipher(os.environ["MCP_TOKEN_CIPHER_KEY"])
    db_url = os.environ.get("USERSTORE_DB_URL")
    if db_url:
        from app.store_postgres import PostgresUserStore  # asyncpg는 이 경로에서만 import

        # 세션 모드(5432·기본)는 prepared statement 유지 → 캐시 무설정. 트랜잭션 모드(6543,
        # Supavisor)는 prepared statement 미지원 → statement_cache_size=0. DSN 포트로 자동 감지해
        # env 없이도 6543 폴백이 동작하고, USERSTORE_STATEMENT_CACHE_SIZE로 명시 override 한다
        # (ADR-029 ⓑ 폴백을 재배포 없이 토글).
        pg_kwargs: dict[str, int] = {}
        stmt_cache = os.environ.get("USERSTORE_STATEMENT_CACHE_SIZE", "").strip()
        if stmt_cache:
            pg_kwargs["statement_cache_size"] = int(stmt_cache)
        elif _dsn_port(db_url) == 6543:
            pg_kwargs["statement_cache_size"] = 0
        return await PostgresUserStore.create(db_url, cipher=cipher, **pg_kwargs)
    if os.environ.get("USERSTORE_ALLOW_SQLITE", "").strip().lower() not in {"1", "true", "yes", "on"}:
        raise RuntimeError(
            "USERSTORE_DB_URL이 설정되지 않았습니다 — 프로덕션은 Postgres URL 필수(ADR-029). "
            "개발/터널 E2E는 USERSTORE_ALLOW_SQLITE=1로 명시 허용하세요."
        )
    from app.store import SqliteUserStore

    return await SqliteUserStore.create(
        os.environ.get("USERSTORE_DB_PATH", "userstore.db"), cipher=cipher
    )


async def create_auth_wiring() -> AuthWiring | None:
    """OAuth env가 있으면 AS를 조립(env→provider)하고, 없으면 None(익명 모드 유지).

    토글 = `MCP_ISSUER_URL` 존재. 설정 시 나머지 필수 키를 강제한다(누락은 RuntimeError로
    조기 실패). UserStore는 `_create_user_store`가 `USERSTORE_DB_URL`로 프로덕션(Postgres)·
    개발(SQLite)을 고른다(ADR-029 ⓓ) — 연결은 **현재 이벤트 루프**에서 열리므로 반드시 serve와
    동일 루프에서 호출한다(main의 단일 루프, ⓕ).
    카카오 client_id=REST 키(로그인), 우리 AS client_id/secret=정적 단일 client(스모크 §90).
    """
    issuer = os.environ.get("MCP_ISSUER_URL")
    if not issuer:
        return None

    from app.auth.provider import KakaoOAuthProvider
    from app.auth.tokens import AccessTokenIssuer
    from app.services.kakao_oauth_client import KakaoOAuthClient
    from app.services.talk_calendar_client import KakaoTalkCalendarClient
    from app.services.talk_calendar_source import KakaoTalkCalendarSource

    required = (
        "MCP_OAUTH_CLIENT_ID", "MCP_OAUTH_CLIENT_SECRET", "MCP_JWT_SECRET", "MCP_JWT_KID",
        "MCP_TOKEN_CIPHER_KEY", "KAKAO_REST_KEY", "KAKAO_CLIENT_SECRET", "KAKAO_REDIRECT_URI",
        "PLAYMCP_REDIRECT_URI",
        # unlink 웹훅 진위 검증용 대표 어드민 키 — 미설정 auth 빌드는 부팅 실패(fail-fast)로 막아
        # 무인증 파괴적 /kakao/unlink가 조용히 살아있는 것을 방지(ADR-026 ⓔ 보강).
        "KAKAO_ADMIN_KEY",
    )
    missing = [k for k in required if not os.environ.get(k)]
    if missing:
        raise RuntimeError(f"OAuth 설정이 불완전합니다(.env 확인): {', '.join(missing)}")

    resource_url = f"{issuer.rstrip('/')}/mcp"  # RFC 8707 resource(=우리 /mcp) = 토큰 aud
    token_issuer = AccessTokenIssuer(
        secret=os.environ["MCP_JWT_SECRET"],
        audience=resource_url,
        issuer=issuer,
        kid=os.environ["MCP_JWT_KID"],
    )
    store = await _create_user_store()  # USERSTORE_DB_URL 토글(Postgres/SQLite, ADR-029 ⓓ)
    # 카카오 OAuth client는 provider(토큰 교환·refresh)와 calendar_source(만료 refresh)가 공유한다.
    kakao_oauth = KakaoOAuthClient(os.environ["KAKAO_REST_KEY"], os.environ["KAKAO_CLIENT_SECRET"])
    provider = KakaoOAuthProvider(
        kakao=kakao_oauth,
        issuer=token_issuer,
        store=store,
        client_id=os.environ["MCP_OAUTH_CLIENT_ID"],
        client_secret=os.environ["MCP_OAUTH_CLIENT_SECRET"],
        redirect_uris=(os.environ["PLAYMCP_REDIRECT_URI"],),
        kakao_client_id=os.environ["KAKAO_REST_KEY"],
        callback_url=os.environ["KAKAO_REDIRECT_URI"],
        kakao_scopes=("talk_calendar",),
        # PlayMCP 폼 Scope(명목 calendar)를 client에 등록 — /authorize invalid_scope 방지.
        # /mcp 강제는 안 함(required_scopes=[], 결정3).
        client_scopes=tuple(
            s.strip() for s in os.environ.get("MCP_CLIENT_SCOPES", "calendar").split(",") if s.strip()
        ),
        unlink_admin_key=os.environ["KAKAO_ADMIN_KEY"],  # unlink 웹훅 진위 검증(required 강제됨)
    )
    allowed_hosts = tuple(
        h.strip() for h in os.environ.get("MCP_ALLOWED_HOSTS", "").split(",") if h.strip()
    )
    # 톡캘린더 소스(C2 read + D3/D4 write) — provider와 **같은 store**·같은 카카오 OAuth client로
    # 조립. KakaoTalkCalendarSource가 CalendarSource·CalendarWriter 둘 다라 source=writer(동일 객체).
    calendar_source = KakaoTalkCalendarSource(
        client=KakaoTalkCalendarClient(),
        store=store,
        oauth=kakao_oauth,
        update_in_place=True,  # D6 실측 PASS(update round-trip·event_id·reminders 보존) → on(ADR-028 ④)
    )
    return AuthWiring(
        provider=provider,
        issuer_url=issuer,
        resource_url=resource_url,
        required_scopes=(),  # 결정3: scope 강제 안 함(유효 토큰만)
        allowed_hosts=allowed_hosts,
        calendar_source=calendar_source,
        calendar_writer=calendar_source,
    )


async def _run_http_with_auth() -> None:
    """OAuth AS를 무장한 HTTP 서버를 단일 이벤트 루프에서 조립·serve한다.

    build_http_app이 `/mcp` Bearer 게이트에 익명 discovery 화이트리스트를 적용한다(ADR-031).
    BasicAuthFormMiddleware는 FastMCP `run()`에 주입 훅이 없어(streamable_http_app을 만들자마자
    uvicorn에 넘김) 반환 앱을 밖에서 감싼다 — `/token`·`/revoke` POST의 Basic 헤더를 SDK가 읽는
    form으로 투영(ADR-026 ⓓ). lifespan(세션매니저)은 미들웨어를 그대로 통과한다.
    """
    import uvicorn

    from app.auth.middleware import BasicAuthFormMiddleware

    auth = await create_auth_wiring()
    service = create_service(
        calendar_source=auth.calendar_source if auth else None,
        calendar_writer=auth.calendar_writer if auth else None,
    )
    server = build_server(service, auth=auth)
    app = BasicAuthFormMiddleware(build_http_app(server))
    config = uvicorn.Config(
        app,
        host=os.environ.get("HOST", "127.0.0.1"),
        port=int(os.environ.get("PORT", "8000")),
        lifespan="on",
    )
    await uvicorn.Server(config).serve()


def main() -> None:
    """서버 실행. MCP_TRANSPORT=http면 Streamable HTTP, 아니면 stdio(개발).

    http + `MCP_ISSUER_URL` 설정 시 OAuth AS로 무장해 실행한다(store를 serve와 같은 루프에서
    열기 위해 anyio 단일 루프 경로). 그 외에는 기존 익명 경로 그대로(회귀 0).
    """
    http = os.environ.get("MCP_TRANSPORT") == "http"
    if http and os.environ.get("MCP_ISSUER_URL"):
        import anyio

        anyio.run(_run_http_with_auth)
        return
    server = build_server(create_service())
    server.run(transport="streamable-http" if http else "stdio")


if __name__ == "__main__":
    main()
