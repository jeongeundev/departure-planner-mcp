"""애플리케이션 서비스 — 클라이언트·매칭·엔진을 도구 3개로 묶는 오케스트레이션.

서버(FastMCP)는 이 서비스를 얇게 감싸기만 한다. 외부 의존(client 3종)을 Protocol로
주입받아 FastMCP 없이도 테스트한다(핵심 로직은 engine 순수 함수로 이미 검증됨).

흐름:
- search_place: geocoder 검색 → match_place로 순위·단일특정.
- plan_departure: 출발·도착 지오코딩(병렬) → 경로·날씨(병렬) → 큐레이션·역산·순위.
- get_weather: 지오코딩 → 격자변환 → 단기예보 슬롯.

안전 원칙(CLAUDE.md): 좌표 특정 못 하면 임의 선택 금지 → unresolved/candidates로 되묻기.
날씨 실패·예보 지평 밖이면 None(확인 불가, 날조 금지). 추천 출발은 시간표 기반 참고치.
좌표 규약(ADR-006): PlaceRef x=경도·y=위도. 기상청 격자만 (lat=y, lon=x)로 swap.
시간은 KST — 들어오는 datetime은 KST naive로 정규화.
"""

from __future__ import annotations

import asyncio
from datetime import date, datetime, timedelta
from typing import Callable, Protocol
from zoneinfo import ZoneInfo

import httpx

from app.engine.briefing import (
    arrival_briefing,
    departure_briefing,
    itinerary_briefing,
    last_departure_briefing,
    route_briefing,
    slot_briefing,
    weather_briefing,
)
from app.engine.buffer import BufferPolicy
from app.engine.display import itinerary_display, route_display
from app.engine.forecast import Forecast, base_date_time, is_notable_weather, pick_forecast
from app.engine.geo import dfs_xy_conv
from app.engine.itinerary import (
    GapInput,
    LegInput,
    LegResult,
    build_itinerary,
    find_slots,
)
from app.engine.last_train import (
    SATURDAY,
    SUNDAY_HOLIDAY,
    WEEKDAY,
    BusRouteStop,
    LastDeparture,
    LegConstraint,
    compute_last_departure,
    day_code,
    parse_timetable_time,
    service_date,
)
from app.engine.realtime import (
    BusArrival,
    SubwayArrival,
    bus_departure_guidance,
    departure_guidance,
    match_next_trains,
    parse_bus_arrival_seconds,
)
from app.engine.schedule import RouteInput, RouteLeg, curate_routes
from app.engine.routing import (
    END,
    START,
    ChainLeg,
    Point,
    candidate_orders,
    chain_schedule,
    edge_union,
    rank_orders,
)
from app.matching import SUBWAY_CATEGORY, MatchResult, match_place
from app.models import (
    ArrivalPlan,
    AvailableSlot,
    DISCLAIMER,
    DeparturePlan,
    FirstLegRealtime,
    Itinerary,
    ItineraryItem,
    LastDeparturePlan,
    LegConstraintInfo,
    ODSAY_ATTRIBUTION,
    PlaceRef,
    PlaceResult,
    RouteAlternative,
    RouteMode,
    RouteOption,
    RoutePlan,
    RouteVisit,
    ScheduleEvent,
    SlotResult,
    TimelineItem,
    TimelineKind,
    WeatherInfo,
    WeatherResult,
    WeatherStatus,
)
from app.planner import DeparturePlanner, Router
from app.services.kma_client import KmaApiError
from app.services.odsay_client import OdsayRateLimitError, SubwayLastRun, SubwaySegment
from app.services.seoul_bus_client import SeoulBusApiError
from app.services.seoul_subway_client import SeoulSubwayApiError

KST = ZoneInfo("Asia/Seoul")

# 날씨 호출 정책(ADR-011) — best-effort 핫패스 vs 주문 자체인 단독, 맥락별 주입.
# 핫패스 예산은 p99 3s SLA에서 역산: 3000 − (지오코딩 콜드 p95 85 + ODsay p95 527 +
# 오버헤드 83) − 마진 ≈ 2000ms. 날씨는 ODsay와 병렬이라 실제 총지연은 더 여유(ADR-011).
# 라이브 테스트(2026-07-01)에서 동시 부하 시 산발적 강등 관찰 → connect 여유를 늘리고
# budget을 SLA 잔여(~830ms) 내에서 상향(ADR-011 재조정). 값은 KC 실측 후 재튜닝 대상.
_HOTPATH_WEATHER_BUDGET_S = 2.5  # asyncio.wait_for 전체 예산(초과 시 weather=None 강등)
_HOTPATH_WEATHER_RETRIES = 1  # 429 실측(연속 호출 시 첫 호출 잦은 과호출) → 1회 재시도.
# 예산(_HOTPATH_WEATHER_BUDGET_S=2.5, wait_for)이 실질 상한이라 재시도가 예산을 넘으면
# 기존과 동일하게 강등 → 재시도 1회는 순수 upside(첫~0.5s+백오프0.5s+재호출~0.5s<2.5s, ADR-011).
_HOTPATH_WEATHER_TIMEOUT = httpx.Timeout(1.8, connect=1.5)  # 콜별 read 1.8 / connect 1.5
# 단독 get_weather는 날씨가 주문 자체라 강등 금지 → 넉넉한 timeout + 재시도 유지(클라 기본).
_STANDALONE_WEATHER_TIMEOUT = httpx.Timeout(4.0, connect=1.0)
# ODsay DAY 코드 → 응답 day_type 라벨(공휴일 미반영, 요일 기준).
_DAY_TYPE = {WEEKDAY: "weekday", SATURDAY: "saturday", SUNDAY_HOLIDAY: "sunday"}


class TimetableRouter(Router, Protocol):
    """Router에 막차 역산용 지하철 시간표 조회를 더한 확장(plan_last_departure 한정).

    구조적 타이핑 — 실제 라우터(OdsayClient)는 이 메서드를 이미 갖고, estimate_arrival·다른
    도구는 search_routes만 쓰므로 그 경로엔 영향이 없다. 지하철 전용 경로만 subwayPathSchedule
    단일 콜로 해소하며, 버스·역별 시간표 폴백은 쓰지 않는다(ADR-034).
    """

    async def subway_path_schedule(
        self, sid: int, eid: int, *, day: int, mode: int = 4
    ) -> SubwayLastRun | None: ...


class Geocoder(Protocol):
    """장소명 → 좌표 후보(카카오 로컬). 키워드 검색 주력 + 주소 검색 폴백."""

    async def search_keyword(
        self, query: str, *, size: int = 15, category_group_code: str | None = None
    ) -> list[PlaceRef]: ...

    async def search_address(self, query: str, *, size: int = 10) -> list[PlaceRef]: ...


class WeatherSource(Protocol):
    """격자·발표시각 → 단기예보 item(기상청)."""

    async def get_forecast_items(
        self,
        *,
        nx: int,
        ny: int,
        base_date: str,
        base_time: str,
        rows: int = 300,
        max_retries: int | None = None,
        timeout: object = ...,
    ) -> list[dict]: ...


class SeoulSubwaySource(Protocol):
    """역명 → 서울 지하철 실시간 도착(첫-leg enrichment, ADR-035). 주입 없으면 실시간 미사용."""

    async def realtime_arrivals(self, station_name: str) -> list[SubwayArrival]: ...


class SeoulBusSource(Protocol):
    """서울 버스 막차(route_stops)·실시간(stop_arrivals) 소스(ADR-035). 주입 없으면 버스 미지원.

    ODsay 버스 leg의 busLocalBlID→busRouteId, startArsID→arsId를 그대로 넣는다(변환 없음).
    """

    async def route_stops(self, bus_route_id: str) -> list[BusRouteStop]: ...
    async def stop_arrivals(self, ars_id: str) -> list[BusArrival]: ...


# 첫-leg 실시간을 붙일 '임박' 창(분) — 출발이 지금부터 이 시간 안일 때만 실시간이 의미 있다.
# 미래(예: 내일 2시) 질의엔 지금의 다음 열차가 무의미하므로 붙이지 않는다(배차평균 유지, ADR-035).
_REALTIME_IMMINENT_MIN = 15


def _now_kst() -> datetime:
    """현재 시각을 KST naive로(엔진 규약: naive=KST)."""
    return datetime.now(KST).replace(tzinfo=None)


def _floor_minute(dt: datetime | None) -> datetime | None:
    """사용자 노출 시각을 분 단위 내림(초·마이크로초=0). 막차 시한은 사용자를 늦게 보내지 않도록
    반올림·올림이 아니라 반드시 내림한다(ADR-034). None은 그대로 통과."""
    return dt.replace(second=0, microsecond=0) if dt is not None else None


def _seoul_bus_mappable(leg: RouteLeg) -> bool:
    """서울 버스 leg를 정류소별 막차(getStaionByRoute)로 조회 가능한가 — 서울(city=1000)이고
    busLocalBlID(=busRouteId)·startArsID(=arsId)가 다 있어야 한다. 아니면 unsupported(ADR-035)."""
    return leg.bus_city_code == 1000 and bool(leg.bus_local_bl_id) and bool(leg.start_ars_id)


def _as_naive_kst(dt: datetime) -> datetime:
    """들어온 datetime을 KST naive로 정규화. aware면 KST 변환 후 tz 제거."""
    if dt.tzinfo is not None:
        dt = dt.astimezone(KST)
    return dt.replace(tzinfo=None)


def _ceil_minutes(seconds: int | None) -> int | None:
    """도착 예정 초 → 올림 분(대기 안내는 보수적으로 올림). 0·음수는 0, None은 None(ADR-035)."""
    if seconds is None:
        return None
    return (seconds + 59) // 60 if seconds > 0 else 0


def _first_transit_leg(route: RouteInput | None) -> RouteLeg | None:
    """첫 대중교통 leg(지하철·버스, 도보 제외). 없으면 None.

    실시간은 이 첫 탑승 leg만 대상이다(환승 이후 leg은 도착 전 값이 바뀌어 무의미). 지하철·버스
    판정과 대상 적격(역명·경유역/서울 매핑)은 호출부(_first_leg_realtime_any)가 한다(ADR-035).
    """
    if route is None:
        return None
    return next((lg for lg in route.legs if lg.kind in ("subway", "bus")), None)


def _is_realtime_imminent(when: datetime, now: datetime) -> bool:
    """출발(when)이 지금부터 임박 창(_REALTIME_IMMINENT_MIN) 안이면 True — 실시간이 의미 있는 구간.

    미래(내일 2시 등) 질의엔 지금의 다음 열차가 무의미하므로 False → 배차평균 유지(ADR-035).
    """
    delta_min = (when - now).total_seconds() / 60
    return -2 <= delta_min <= _REALTIME_IMMINENT_MIN


def _subtract_busy(
    slots: list[AvailableSlot],
    busy: list[tuple[datetime, datetime]],
    duration_min: int,
) -> list[AvailableSlot]:
    """빈 슬롯에서 busy 구간(placeless 포함, 결정 ③)을 빼고 duration 이상만 남긴다."""
    out: list[AvailableSlot] = []
    for s in slots:
        segments = [(s.start, s.end)]
        for bs, be in busy:
            nxt: list[tuple[datetime, datetime]] = []
            for ss, se in segments:
                if be <= ss or bs >= se:  # 겹침 없음 → 그대로
                    nxt.append((ss, se))
                    continue
                if bs > ss:  # busy 앞 조각
                    nxt.append((ss, bs))
                if be < se:  # busy 뒤 조각
                    nxt.append((be, se))
            segments = nxt
        out.extend(
            AvailableSlot(start=ss, end=se)
            for ss, se in segments
            if se - ss >= timedelta(minutes=duration_min)
        )
    return out


# 동선 최적화(plan_route_schedule) 파라미터 — 값은 E1-5 라이브 실측 후 재튜닝(ADR-030 ⓑ).
_ROUTE_MIN_VISITS = 2  # 미만이면 need_places(순서 최적화 대상 없음)
_ROUTE_MAX_VISITS = 6  # 초과면 too_many_places(순열·콜 예산 상한)
_ROUTE_ORDER_CANDIDATES = 3  # 하버사인 top-K 순서 후보(K)
_ROUTE_MAX_MATRIX_CALLS = 8  # 유향 간선 합집합 실측 콜 예산 기본값 — warm 실측 후 16→8(ADR-030 ⓒ)


def _route_to_chain_leg(route) -> ChainLeg | None:
    """매트릭스 leg(RouteInput|None) → ChainLeg. _STAY(같은 좌표)=이동 없음(None) / None(무경로)
    =미상 leg(0분 전진+안내) / 그 외=실측 이동. mode=='stay'는 RouteMode 밖이라 leg_option 금지."""
    if route is not None and route.mode == "stay":
        return None
    if route is None:
        return ChainLeg(travel_min=None)
    return ChainLeg(travel_min=route.total_time_min, transfer_count=route.transfer_count)


def _route_rationale(best, ranked) -> str | None:
    """왜 이 순서인지 — 검토 후보 수 대비 총 이동. 미상 leg 있으면 None(단정 금지).

    차선과 총 이동이 같으면(동률) 근거 없는 우열을 만들지 않고, 입력 순서를 기준으로 제시했음을
    밝힌다(ADR-034). best < 차선일 때만 '가장 짧아요'로 우열을 말한다.
    """
    if best.total_travel_min is None:
        return None
    runner = next((r for r in ranked[1:] if r.total_travel_min is not None), None)
    if runner is not None:
        if best.total_travel_min == runner.total_travel_min:
            return (
                f"검토한 순서 {len(ranked)}개의 예상 이동시간이 모두 {best.total_travel_min}분으로 "
                "동일해요. 현재 순서는 입력 순서를 기준으로 제시했어요."
            )
        return (
            f"검토한 순서 {len(ranked)}개 중 총 이동 {best.total_travel_min}분으로 "
            f"가장 짧아요 (차선 {runner.total_travel_min}분)."
        )
    return f"검토한 순서 {len(ranked)}개 중 총 이동 {best.total_travel_min}분이 가장 짧아요."


class TripService:
    """언제나가 도구의 오케스트레이션. client 3종과 시계를 주입받는다."""

    def __init__(
        self,
        *,
        geocoder: Geocoder,
        router: Router,
        weather: WeatherSource,
        clock: Callable[[], datetime] = _now_kst,
        weather_budget_s: float = _HOTPATH_WEATHER_BUDGET_S,
        route_max_matrix_calls: int = _ROUTE_MAX_MATRIX_CALLS,
        realtime: SeoulSubwaySource | None = None,
        bus: SeoulBusSource | None = None,
    ) -> None:
        self._geocoder = geocoder
        self._router = router
        self._weather = weather
        self._clock = clock
        self._weather_budget_s = weather_budget_s
        # 서울 지하철 실시간 도착(첫-leg enrichment, ADR-035). 미주입이면 실시간 미사용(배차평균 유지).
        self._realtime = realtime
        # 서울 버스 막차/실시간(ADR-035). 미주입이면 버스 막차=unsupported·버스 첫-leg 실시간 미사용.
        self._bus = bus
        # 이동 계산/route option 조립은 공통 레이어에 위임(ADR-025 ⓗ) — router·시계를 공유한다.
        # 날씨 병렬·격리(return_exceptions)는 이동 계산이 아니라 여기(TripService) 몫으로 남긴다.
        self._planner = DeparturePlanner(router=router, clock=clock)
        # 동선 최적화 콜 예산(주입 가능, ADR-030 ⓒ) — edge_union max_edges로 유향 간선 실측 수 상한.
        self._route_max_matrix_calls = route_max_matrix_calls
        # 지오코딩 메모이즈(ADR-003): query→MatchResult 프로세스 캐시. 다이벤트 중복 좌표 0콜.
        # 세션·사용자 상태 아님(좌표는 안정) → 무상태 위배 아님.
        self._geocode_cache: dict[str, MatchResult] = {}

    async def _first_leg_realtime(self, leg: RouteLeg) -> FirstLegRealtime | None:
        """첫 지하철 leg의 실시간 다음 열차 → FirstLegRealtime. 실패·무매칭이면 None(best-effort).

        API 오류·timeout·예상 못한 예외는 모두 삼켜 None을 돌려준다 — 실시간은 부가 오버레이라
        실패가 경로 계산을 무너뜨리면 안 된다(ADR-035 성공기준 #4). 우리 방향(방면역 ∈ 경유역)
        열차가 없으면 None → 서비스가 배차평균으로 degrade.
        """
        assert self._realtime is not None and leg.start_name is not None
        try:
            arrivals = await self._realtime.realtime_arrivals(leg.start_name)
        except SeoulSubwayApiError:
            return None
        except Exception:  # noqa: BLE001 — 실시간 부가 조회 실패가 도구 전체를 깨지 않게 격리
            return None
        trains = match_next_trains(leg.next_stations, arrivals)
        if not trains:
            return None
        line = leg.label or "지하철"
        following = _ceil_minutes(trains[1].wait_seconds) if len(trains) > 1 else None
        return FirstLegRealtime(
            boarding=leg.start_name,
            line=line,
            toward=trains[0].toward,
            next_wait_minutes=_ceil_minutes(trains[0].wait_seconds),
            next_message=trains[0].msg,
            following_wait_minutes=following,
            data_time=trains[0].data_time,
            guidance=departure_guidance(trains, line_label=line, boarding=leg.start_name),
        )

    async def _first_bus_leg_realtime(self, leg: RouteLeg) -> FirstLegRealtime | None:
        """첫 서울 버스 leg의 실시간 다음 버스 → FirstLegRealtime. 실패·미상이면 None(best-effort).

        getStationByUid(승차 정류소 arsID)에서 우리 노선(busLocalBlID)만 골라 다음/그다음 버스를
        출발 타이밍 문구로 만든다(원시 나열 금지, ADR-035). 운행종료 등 숫자 없는 메시지는 None →
        배차평균 degrade. API 오류·예외는 삼켜 도구 전체를 깨지 않는다(성공기준 #4).
        """
        assert self._bus is not None and leg.start_ars_id is not None and leg.start_name is not None
        try:
            arrivals = await self._bus.stop_arrivals(leg.start_ars_id)
        except SeoulBusApiError:
            return None
        except Exception:  # noqa: BLE001 — 실시간 부가 조회 실패가 도구 전체를 깨지 않게 격리
            return None
        arrival = next((a for a in arrivals if a.bus_route_id == leg.bus_local_bl_id), None)
        if arrival is None:
            return None
        next_sec = parse_bus_arrival_seconds(arrival.arrival_message)
        if next_sec is None:  # 운행종료·대기 등 숫자 없는 메시지 → 실시간 신호 없음 → degrade
            return None
        line = leg.label or (f"버스 {arrival.route_name}" if arrival.route_name else "버스")
        return FirstLegRealtime(
            boarding=leg.start_name,
            line=line,
            toward=leg.end_name,
            next_wait_minutes=_ceil_minutes(next_sec),
            next_message=arrival.arrival_message,
            following_wait_minutes=_ceil_minutes(parse_bus_arrival_seconds(arrival.following_message)),
            guidance=bus_departure_guidance(arrival, boarding=leg.start_name),
        )

    async def _first_leg_realtime_any(self, route: RouteInput | None) -> FirstLegRealtime | None:
        """첫 승차 leg(서울 지하철·서울 버스)의 실시간 → FirstLegRealtime. 대상 아니면 None.

        첫 탑승 leg만 본다(환승 이후는 도착 전 값이 바뀜). 지하철=realtime 소스, 버스=bus 소스.
        소스 미주입·비서울·미매핑이면 None(배차평균 degrade).
        """
        leg = _first_transit_leg(route)
        if leg is None:
            return None
        if leg.kind == "subway":
            if self._realtime is None or not leg.start_name or not leg.next_stations:
                return None
            return await self._first_leg_realtime(leg)
        # 버스: 서울·매핑된 첫 leg만(unsupported 원칙과 동일한 게이트).
        if self._bus is None or not leg.start_name or not _seoul_bus_mappable(leg):
            return None
        return await self._first_bus_leg_realtime(leg)

    async def _with_first_leg_realtime(
        self,
        option: RouteOption | None,
        chosen_route: RouteInput | None,
        briefing: str | None,
        when: datetime,
        now: datetime,
    ) -> tuple[RouteOption | None, str | None]:
        """조건 충족 시 첫 승차 leg(지하철·서울버스) 실시간을 option·briefing에 반영(원시 도착 나열이
        아니라 출발 타이밍 문구, ADR-035). 비임박·미주입·비대상·미매핑·실패면 원본 그대로.
        """
        if option is None or not _is_realtime_imminent(when, now):
            return option, briefing
        rt = await self._first_leg_realtime_any(chosen_route)
        if rt is None:
            return option, briefing
        option = option.model_copy(update={"first_leg_realtime": rt})
        if rt.guidance:
            briefing = f"{briefing} {rt.guidance}" if briefing else rt.guidance
        return option, briefing

    async def search_place(self, query: str) -> PlaceResult:
        """장소명으로 좌표 후보를 조회·순위화하고 단일특정 여부를 돌려준다."""
        match = await self._match_place(query)
        return PlaceResult(query=query, resolved=match.confident, candidates=match.candidates)

    async def plan_departure(
        self,
        origin: str,
        destination: str,
        arrive_by: datetime,
        buffer_minutes: int | None = None,
    ) -> DeparturePlan:
        """도착 시각 역산. 출발·도착 지오코딩→경로·날씨→큐레이션·순위·추천.

        좌표 특정 못 한 장소는 unresolved로 남기고 경로 계산을 건너뛴다(임의 선택 금지).
        날씨는 도착지·도착시각 기준 안내(실패 시 None). 추천 = 실현가능 중 최소시간.
        """
        arrive = _as_naive_kst(arrive_by)
        o_match, d_match = await asyncio.gather(
            self._match_place(origin), self._match_place(destination)
        )
        unresolved = [
            q for q, m in ((origin, o_match), (destination, d_match)) if m.confident is None
        ]
        if unresolved:
            return DeparturePlan(
                arrive_by=arrive,
                origin=o_match.confident,
                destination=d_match.confident,
                unresolved=unresolved,
            )

        origin_ref, dest_ref = o_match.confident, d_match.confident
        # 경로(핵심)와 날씨(best-effort)를 병렬. return_exceptions로 날씨가 죽어도(timeout/예외)
        # 경로 결과가 휩쓸리지 않게 격리한다. 경로 실패는 핵심이라 독립적으로 전파.
        route_result, weather_result = await asyncio.gather(
            self._router.search_routes(origin_ref.x, origin_ref.y, dest_ref.x, dest_ref.y),
            self._safe_weather(
                dest_ref,
                arrive,
                budget=self._weather_budget_s,
                max_retries=_HOTPATH_WEATHER_RETRIES,
                timeout=_HOTPATH_WEATHER_TIMEOUT,
                notable_only=True,  # 평범한 날씨는 생략(UNREMARKABLE) — 안내 가치 있을 때만(ADR-016)
            ),
            return_exceptions=True,
        )
        # 경로 서버 과호출(429)은 부분 결과를 날조하지 않고 명확한 rate_limited로 돌려준다(ADR-034).
        if isinstance(route_result, OdsayRateLimitError):
            return DeparturePlan(
                arrive_by=arrive,
                origin=origin_ref,
                destination=dest_ref,
                status="rate_limited",
                briefing="경로 서버 호출이 잠시 제한됐어요 — 잠시 후 다시 시도해 주세요.",
            )
        if isinstance(route_result, Exception):
            raise route_result
        routes = route_result
        # _safe_weather가 안 잡는 예외(gather가 Exception으로 캡처)도 일시 실패로 취급.
        if isinstance(weather_result, Exception):
            weather, weather_status = None, WeatherStatus.UNAVAILABLE
        else:
            weather, weather_status = weather_result

        policy = BufferPolicy(base_min=buffer_minutes) if buffer_minutes is not None else None
        recommended, alternatives = self._planner.plan_routes(routes, arrive, policy)
        # 비서 문장은 추천 경로가 있을 때만(없으면 구조화 필드가 사유를 설명, ADR-017).
        briefing: str | None = None
        if recommended is not None:
            briefing = departure_briefing(
                destination_name=dest_ref.name,
                arrive_by=arrive,
                recommended=recommended,
                weather=weather,
            )
        # 추천 출발이 임박(지금 나가야 함)이면 첫 지하철 leg 실시간으로 출발 타이밍 보강(ADR-035).
        dep_at = recommended.recommended_departure if recommended is not None else None
        chosen = (
            self._planner.recommended_route(routes, arrive, policy)
            if self._realtime is not None
            and dep_at is not None
            and _is_realtime_imminent(dep_at, self._clock())
            else None
        )
        if chosen is not None:
            recommended, briefing = await self._with_first_leg_realtime(
                recommended, chosen, briefing, dep_at, self._clock()
            )
        return DeparturePlan(
            arrive_by=arrive,
            origin=origin_ref,
            destination=dest_ref,
            recommended=recommended,
            alternatives=alternatives,
            weather=weather,
            weather_status=weather_status,
            briefing=briefing,
        )

    async def estimate_arrival(
        self,
        origin: str,
        destination: str,
        depart_at: datetime | None = None,
        buffer_minutes: int | None = None,
    ) -> ArrivalPlan:
        """정방향 도착 예측 — '지금(또는 depart_at) 출발하면 몇 시 도착?' 역산의 반대 방향.

        depart_at 미지정이면 now 기준. 좌표 특정 못 한 장소는 unresolved(임의 선택 금지).
        추천 = 가장 이르게 도착하는 경로. 날씨는 추천 경로 도착시각 기준 순차 조회(실패 시 None).
        """
        now = self._clock()
        depart = _as_naive_kst(depart_at) if depart_at is not None else now
        o_match, d_match = await asyncio.gather(
            self._match_place(origin), self._match_place(destination)
        )
        unresolved = [
            q for q, m in ((origin, o_match), (destination, d_match)) if m.confident is None
        ]
        if unresolved:
            return ArrivalPlan(
                depart_at=depart,
                origin=o_match.confident,
                destination=d_match.confident,
                unresolved=unresolved,
            )
        origin_ref, dest_ref = o_match.confident, d_match.confident
        try:
            routes = await self._router.search_routes(
                origin_ref.x, origin_ref.y, dest_ref.x, dest_ref.y
            )
        except OdsayRateLimitError:
            return ArrivalPlan(
                depart_at=depart,
                origin=origin_ref,
                destination=dest_ref,
                status="rate_limited",
                briefing="경로 서버 호출이 잠시 제한됐어요 — 잠시 후 다시 시도해 주세요.",
            )
        policy = BufferPolicy(base_min=buffer_minutes) if buffer_minutes is not None else None
        recommended, alternatives = self._planner.plan_routes_forward(routes, depart, policy)
        # 날씨는 자동 조회하지 않는다 — 정방향 핵심이 아니고 도착시각 확정 후 순차 조회라 p99에
        # 가산되므로 get_weather에 위임한다(ADR-034). ArrivalPlan.weather는 항상 None.
        briefing = (
            arrival_briefing(
                destination_name=dest_ref.name, depart_at=depart, recommended=recommended
            )
            if recommended is not None
            else None
        )
        # 임박 출발이면 첫 지하철 leg 실시간 다음 열차로 출발 타이밍을 보강(서울, best-effort, ADR-035).
        chosen = (
            self._planner.recommended_forward_route(routes, depart, policy)
            if self._realtime is not None
            and recommended is not None
            and _is_realtime_imminent(depart, now)
            else None
        )
        recommended, briefing = await self._with_first_leg_realtime(
            recommended, chosen, briefing, depart, now
        )
        return ArrivalPlan(
            depart_at=depart,
            origin=origin_ref,
            destination=dest_ref,
            recommended=recommended,
            alternatives=alternatives,
            briefing=briefing,
        )

    async def plan_last_departure(
        self,
        origin: str,
        destination: str,
        buffer_minutes: int | None = None,
    ) -> LastDeparturePlan:
        """막차 역산 — 막차 안 끊기고 가려면 언제까지 출발? min_i(막차_i − 누적_i) − 버퍼.

        지하철 전용은 subwayPathSchedule 단일 콜로 해소. 서울 버스 포함(혼합/버스-only)은 leg별
        막차(버스=getStaionByRoute 정류소 lastTm·지하철=subwayPathSchedule)를 조립해 resolved
        (ADR-035). 서울 밖·미매핑 버스, 버스 키 미설정이면 정류장별 막차 데이터가 없어 unsupported
        (단정 금지, ADR-034). 시간표 미해소면 unresolved. 출발 가능 여부는 departure_status/
        can_depart_now로 분리한다. 노출 시각은 분 내림. 공휴일은 요일로만 매핑(미반영).
        """
        o_match, d_match = await asyncio.gather(
            self._match_place(origin), self._match_place(destination)
        )
        pairs = ((origin, o_match), (destination, d_match))
        unresolved = [q for q, m in pairs if m.confident is None]
        if unresolved:
            resolvable = [q for q in unresolved if q]
            return LastDeparturePlan(
                resolution_status="unresolved_places",
                origin=o_match.confident,
                destination=d_match.confident,
                unresolved=unresolved,
                candidates={q: m.candidates[:3] for q, m in pairs if m.confident is None and q},
                message=(
                    "다음 장소의 위치를 특정하지 못했어요: "
                    f"{', '.join(resolvable)}. 정확한 역명이나 주소를 알려주시면 막차를 계산해드릴게요."
                ),
            )
        origin_ref, dest_ref = o_match.confident, d_match.confident
        now = self._clock()
        svc_date = service_date(now)
        day = day_code(svc_date)
        day_type = _DAY_TYPE.get(day)
        try:
            routes = await self._router.search_routes(
                origin_ref.x, origin_ref.y, dest_ref.x, dest_ref.y
            )
            curated = curate_routes(now, routes)
            if not curated:
                return LastDeparturePlan(
                    resolution_status="no_route",
                    origin=origin_ref,
                    destination=dest_ref,
                    day_type=day_type,
                    message="집으로 가는 대중교통 경로를 찾지 못했어요. 출발지·도착지를 확인해 주세요.",
                )
            ref_route = curated[0][0]  # fastest 대표 1개(v1 — 콜 절제)
            bus_legs = [lg for lg in ref_route.legs if lg.kind == "bus"]
            # 서울 버스만 정류소별 막차(getStaionByRoute)로 resolved 확장(ADR-035). 버스 소스 미주입·
            # 비서울(city≠1000)·미매핑이면 정류장별 막차 데이터가 없어 unsupported(단정 안 함, ADR-034).
            if bus_legs and (self._bus is None or not all(_seoul_bus_mappable(lg) for lg in bus_legs)):
                return LastDeparturePlan(
                    resolution_status="unsupported",
                    origin=origin_ref,
                    destination=dest_ref,
                    route=self._last_route_option(ref_route, None),
                    day_type=day_type,
                    message=(
                        "이 경로의 버스 구간은 정류장별 막차 시각을 제공하지 못했어요(서울 버스·지하철만 "
                        "지원). 막차 시한을 계산하지 않았어요. 서울 버스·지하철 경로라면 계산해 드릴게요."
                    ),
                )
            if bus_legs:  # 서울 버스 포함(혼합/버스-only) — leg별 막차 조립(ADR-035)
                constraints, segments = await self._resolve_leg_constraints_mixed(ref_route, svc_date, day)
            else:  # 지하철 전용 — 단일 subwayPathSchedule(환승 실시간표 반영, 콜 절제)
                constraints, segments = await self._resolve_leg_constraints(ref_route, svc_date, day)
        except OdsayRateLimitError:
            return LastDeparturePlan(
                resolution_status="rate_limited",
                origin=origin_ref,
                destination=dest_ref,
                day_type=day_type,
                message="경로 서버 호출이 잠시 제한됐어요 — 잠시 후 다시 시도해 주세요.",
            )

        policy = BufferPolicy(base_min=buffer_minutes) if buffer_minutes is not None else BufferPolicy()
        buffer_total = policy.base_min  # 막차는 '그 차를 타야' 하므로 배차대기 버퍼 미적용(base만)
        result = compute_last_departure(constraints, buffer_total)

        deadline = _floor_minute(result.deadline)  # 사용자 노출 시한은 분 내림(늦게 보내지 않음)
        # 구간별 막차·병목은 segments(같은 응답, 추가 콜 0)로 표면화한다. 병목 = 환승 여유 최소 구간
        # (약한 고리) — segments 없으면(구파싱 실패) 단일 제약으로 폴백(ADR-035).
        infos, bottleneck = self._last_leg_infos(segments, result, constraints, svc_date)
        if deadline is None:
            resolution_status = "unresolved"
            departure_status: str | None = None
            can_depart_now: bool | None = None
            message = (
                "일부 구간의 막차 시각을 확인하지 못해 최종 출발 시한을 확정하지 못했어요. "
                "구간별 내역(constraints)을 참고해 주세요."
            )
        else:
            resolution_status = "resolved"
            can_depart_now = deadline >= now
            departure_status = "available" if can_depart_now else "already_missed"
            message = None
        return LastDeparturePlan(
            resolution_status=resolution_status,
            departure_status=departure_status,
            can_depart_now=can_depart_now,
            origin=origin_ref,
            destination=dest_ref,
            depart_deadline=deadline,
            route=self._last_route_option(ref_route, deadline),
            constraints=infos,
            bottleneck=bottleneck,
            buffer_min=buffer_total,
            buffer_breakdown={"base": buffer_total},
            day_type=day_type,
            briefing=last_departure_briefing(
                deadline=deadline,
                bottleneck_label=bottleneck,
                can_depart_now=bool(can_depart_now),
            ),
            message=message,
        )

    async def _resolve_leg_constraints(
        self, ref_route: RouteInput, svc_date: date, day: int
    ) -> tuple[list[LegConstraint], tuple[SubwaySegment, ...]]:
        """지하철 전용 경로의 막차 제약 — subwayPathSchedule 단일 콜로만 해소한다(ADR-034).

        단일 콜은 환승 실시간표까지 ODsay가 반영해 전 구간의 실현 가능한 막차를 한 번에 준다.
        실패하면 미해소(last_time=None)로 두어 시한을 단정하지 않는다 — 역·방면 시간표 폴백은
        행선지(중간 종착) 미검증 근사라 쓰지 않는다(단정 금지). 호출부가 버스 포함 경로를 먼저
        걸러내므로 여기 도달하는 건 지하철 leg뿐이다.

        (시한 계산용 단일 제약, 구간별 segments)를 함께 돌려준다 — segments는 환승역별 막차·병목
        표면화용(같은 응답 재사용, 추가 콜 0, ADR-035). 딜라인은 여전히 첫 승차 막차 하나로 계산.
        """
        legs = ref_route.legs
        transit_idx = [i for i, lg in enumerate(legs) if lg.kind == "subway"]
        if not transit_idx:
            return [], ()
        first, last = legs[transit_idx[0]], legs[transit_idx[-1]]
        cum0 = sum(legs[j].section_time_min for j in range(transit_idx[0]))  # 승차 지점까지 누적
        label = first.label or "지하철"
        if first.start_id is not None and last.end_id is not None:
            run = await self._router.subway_path_schedule(
                first.start_id, last.end_id, day=day, mode=4
            )
            if run is not None:
                return [
                    LegConstraint(
                        label=label,
                        boarding_point=first.start_name,
                        last_time=parse_timetable_time(svc_date, run.board_time),
                        cumulative_min=cum0,
                        source="subwayPathSchedule",
                    )
                ], run.segments
        # 단일 콜 실패 → 미해소(폴백 근사 없음). deadline=None으로 강등해 단정하지 않는다.
        return [
            LegConstraint(
                label=label,
                boarding_point=first.start_name,
                last_time=None,
                cumulative_min=cum0,
                source=None,
            )
        ], ()

    async def _resolve_leg_constraints_mixed(
        self, ref_route: RouteInput, svc_date: date, day: int
    ) -> tuple[list[LegConstraint], tuple[SubwaySegment, ...]]:
        """혼합(서울버스+지하철) 경로 — transit leg별 막차 제약을 조립한다(ADR-035).

        각 지하철 leg=subwayPathSchedule(leg 승하차 ID), 각 버스 leg=getStaionByRoute의 승차 정류소
        lastTm. min-역산은 leg-agnostic 엔진(compute_last_departure)이 한다. 조회는 병렬(gather).
        segments=()라 표면화는 per-leg fallback(_last_leg_infos)이 맡는다. 한 leg라도 조회 실패·미상이면
        그 last_time=None → deadline None(단정 금지, ADR-034). 호출부가 비서울·미매핑 버스를 미리
        unsupported로 걸러내므로 여기 버스는 서울·매핑된 것뿐이다.
        """
        legs = ref_route.legs
        transit: list[RouteLeg] = []
        cums: list[int] = []
        running = 0
        for lg in legs:
            if lg.kind in ("subway", "bus"):
                transit.append(lg)
                cums.append(running)  # 이 leg 승차까지 누적(도보·앞 leg 포함)
            running += lg.section_time_min
        last_times = await asyncio.gather(
            *(self._leg_last_time(lg, day, svc_date) for lg in transit)
        )
        constraints = [
            LegConstraint(
                label=lg.label or ("버스" if lg.kind == "bus" else "지하철"),
                boarding_point=lg.start_name,
                last_time=lt,
                cumulative_min=cum,
                source=("getStaionByRoute" if lg.kind == "bus" else "subwayPathSchedule"),
            )
            for lg, cum, lt in zip(transit, cums, last_times)
        ]
        return constraints, ()

    async def _leg_last_time(
        self, leg: RouteLeg, day: int, svc_date: date
    ) -> datetime | None:
        """한 transit leg 승차 지점의 막차 시각(KST naive). 미상이면 None(단정 금지)."""
        if leg.kind == "bus":
            return await self._bus_leg_last_time(leg, svc_date)
        if leg.start_id is None or leg.end_id is None:
            return None
        run = await self._router.subway_path_schedule(leg.start_id, leg.end_id, day=day, mode=4)
        return parse_timetable_time(svc_date, run.board_time) if run is not None else None

    async def _bus_leg_last_time(self, leg: RouteLeg, svc_date: date) -> datetime | None:
        """서울 버스 leg 승차 정류소(startArsID)의 막차 시각. API 실패·미상이면 None(best-effort)."""
        assert self._bus is not None and leg.bus_local_bl_id is not None
        try:
            stops = await self._bus.route_stops(leg.bus_local_bl_id)
        except SeoulBusApiError:
            return None
        stop = next((s for s in stops if s.ars_id == leg.start_ars_id), None)
        if stop is None or stop.last_time is None:
            return None
        return parse_timetable_time(svc_date, stop.last_time)

    def _last_leg_infos(
        self,
        segments: tuple[SubwaySegment, ...],
        result: LastDeparture,
        constraints: list[LegConstraint],
        svc_date: date,
    ) -> tuple[list[LegConstraintInfo], str | None]:
        """구간별 LegConstraintInfo + 병목 라벨. segments가 있으면 환승 여유 최소 구간이 병목
        (약한 고리, ADR-035) — 각 환승역 막차를 표면화한다. 없으면(구파싱 실패·미해소) result 폴백.
        """
        if segments and result.deadline is not None:
            slacks = [(i, s.slack_min) for i, s in enumerate(segments) if s.slack_min is not None]
            bn_idx = min(slacks, key=lambda x: x[1])[0] if slacks else len(segments) - 1
            infos = [
                LegConstraintInfo(
                    leg_label=s.line or "지하철",
                    boarding_point=s.start_name,
                    last_time=_floor_minute(parse_timetable_time(svc_date, s.board_time)),
                    slack_min=s.slack_min,
                    source="subwayPathSchedule",
                    is_bottleneck=(i == bn_idx),
                )
                for i, s in enumerate(segments)
            ]
            bn = segments[bn_idx]
            bottleneck = f"{bn.start_name} {bn.line}".strip() if bn.start_name else bn.line
            return infos, bottleneck
        # 폴백(segments 없음·미해소): 단일 제약 기반(기존 동작).
        infos = [
            LegConstraintInfo(
                leg_label=o.constraint.label,
                boarding_point=o.constraint.boarding_point,
                last_time=_floor_minute(o.constraint.last_time),
                cumulative_min=o.constraint.cumulative_min,
                latest_departure=_floor_minute(o.latest_departure),
                source=o.constraint.source,
                is_bottleneck=(idx == result.bottleneck_index),
            )
            for idx, o in enumerate(result.outcomes)
        ]
        bottleneck = (
            constraints[result.bottleneck_index].label
            if result.bottleneck_index is not None
            else None
        )
        return infos, bottleneck

    def _last_route_option(
        self, ref_route: RouteInput, deadline: datetime | None
    ) -> RouteOption:
        """참조 경로 → 응답 RouteOption(막차용). recommended_departure=최종 출발 시한(분 내림)."""
        return RouteOption(
            mode=RouteMode(ref_route.mode),
            total_time_min=ref_route.total_time_min,
            walk_min=ref_route.walk_min,
            transfer_count=ref_route.transfer_count,
            recommended_departure=deadline,
            payment=ref_route.payment,
            first_station=ref_route.first_station,
            last_station=ref_route.last_station,
            path_summary=ref_route.path_summary,
            transit_intervals=ref_route.transit_intervals,
        )

    async def get_weather(self, place: str, at_time: datetime) -> WeatherResult:
        """특정 장소·시각의 단기예보. 좌표 특정 못 하면 candidates, 지평 밖이면 weather=None."""
        match = await self._match_place(place)
        if match.confident is None:
            return WeatherResult(candidates=match.candidates)
        # 단독 호출은 날씨가 주문 자체 → 예산 컷 없이(budget=None) 재시도 유지·넉넉한 timeout.
        weather, weather_status = await self._safe_weather(
            match.confident, _as_naive_kst(at_time), timeout=_STANDALONE_WEATHER_TIMEOUT
        )
        return WeatherResult(
            place=match.confident,
            weather=weather,
            weather_status=weather_status,
            briefing=weather_briefing(match.confident.name, weather) if weather else None,
        )

    async def review_schedule(
        self,
        events: list[ScheduleEvent] | None = None,
        start_from: str | None = None,
        buffer_minutes: int | None = None,
    ) -> Itinerary:
        """하루 일정 → 이동 구간 끼운 타임라인(구간별 추천 출발시각·실현가능성).

        events는 옵션(듀얼모드): 없으면 need_events로 호스트가 채워 재호출하도록 안내.
        일정의 출처는 사용자의 말(대화 입력) 또는 호스트 자신의 캘린더 도구 — 서버는 계산 엔진일
        뿐 캘린더를 읽지 않는다(ADR-012 소스/엔진 분리).
        """
        if not events:
            return Itinerary(
                status="need_events",
                message="정리할 일정(장소·시각)을 알려주시면 이동까지 포함한 타임라인을 짜드릴게요.",
            )
        ordered = sorted(events, key=lambda e: _as_naive_kst(e.start))
        queries = [e.place for e in ordered if e.place] + ([start_from] if start_from else [])
        resolved = await self._resolve_places(queries)
        refs = [resolved.get(e.place) if e.place else None for e in ordered]
        froms = [resolved.get(start_from) if start_from else None, *refs[:-1]]
        policy = BufferPolicy(base_min=buffer_minutes) if buffer_minutes is not None else None

        chosen = await asyncio.gather(
            *(
                self._planner.leg_route(froms[i], refs[i], _as_naive_kst(ordered[i].start))
                for i in range(len(ordered))
            )
        )
        legs = [
            LegInput(
                arrive_by=_as_naive_kst(e.start),
                end=_as_naive_kst(e.end) if e.end else None,
                travel_min=ch.total_time_min if ch else None,
                transfer_count=ch.transfer_count if ch else 0,
            )
            for e, ch in zip(ordered, chosen)
        ]
        timings = build_itinerary(legs, self._clock(), policy)

        items = [
            ItineraryItem(
                title=e.title,
                place=ref,
                arrive_by=_as_naive_kst(e.start),
                depart_from_prev_at=t.depart_at,
                leg=self._planner.leg_option(ch, t, policy) if ch else None,
                feasible=t.feasible,
                note=t.note,
            )
            for e, ref, ch, t in zip(ordered, refs, chosen, timings)
        ]
        # 이동·일정을 시간순으로 펼친 평면 뷰(ADR-025 ⓕ). items가 '일정+직전이동'을 한 칸에
        # 묶는 반면 timeline은 [이동, 일정]로 편다 — 이동은 leg 있을 때만(첫 구간·시간블록은 생략).
        # 타이밍/충돌 note는 이동에 귀속(경로 경고는 leg.note로 이미 노출). display 렌더러는 불변.
        timeline: list[TimelineItem] = []
        for e, ref, frm, item in zip(ordered, refs, froms, items):
            if item.leg is not None:
                timeline.append(
                    TimelineItem(
                        kind=TimelineKind.TRAVEL,
                        start=item.depart_from_prev_at,
                        end=item.arrive_by,
                        origin=frm,
                        place=ref,
                        leg=item.leg,
                        feasible=item.feasible,
                        note=item.note,
                    )
                )
            timeline.append(
                TimelineItem(
                    kind=TimelineKind.SCHEDULE,
                    start=item.arrive_by,
                    end=_as_naive_kst(e.end) if e.end else None,
                    title=e.title,
                    place=ref,
                )
            )
        unresolved = [e.place for e, ref in zip(ordered, refs) if e.place and ref is None]
        if start_from and resolved.get(start_from) is None:
            unresolved.append(start_from)
        # 좌표를 특정 못 한 장소는 이동 계산에서 조용히 빠진다 → 왜 빠졌는지·무엇을 하면 되는지
        # message로 안내(R1: 호스트가 일정 제목에서 추출한 place가 지오코딩 실패하는 최빈 케이스).
        # start_from 미제공이면 첫 일정까지의 첫 구간이 조용히 빠진다 → 비차단 넛지로 유도
        # (R2: 하루 일정에 첫 구간이 조용히 빠지는 문제 — ADR-021). display의 넛지 조건
        # (start_from_name is None)과 일치하도록 service가 넘기는 값 기준으로 맞춘다.
        parts = []
        if unresolved:
            parts.append(
                "다음 장소는 위치를 특정하지 못해 이동 계산에서 제외했어요: "
                f"{', '.join(unresolved)}. 정확한 역명이나 주소를 알려주시면 이동까지 다시 계산해드릴게요."
            )
        if start_from is None:
            parts.append("출발지(start_from)를 알려주시면 첫 일정까지의 이동도 계산해 드려요.")
        # 제목·장소 없는 time-only 일정 → 장소를 채워 그 구간 이동까지 계산하도록 유도(결정 ③).
        if any(e.title is None and e.place is None for e in ordered):
            parts.append(
                "제목·장소 없는 일정이 있어요 — 장소를 알려주시면 그 구간 이동까지 계산해드려요."
            )
        message = " ".join(parts) or None
        return Itinerary(
            items=items,
            timeline=timeline,
            unresolved=unresolved,
            message=message,
            briefing=itinerary_briefing(items, start_from_name=start_from),
            display=itinerary_display(
                items,
                start_from_name=start_from,
                unresolved=unresolved,
                disclaimer=DISCLAIMER,
                attribution=ODSAY_ATTRIBUTION,
            ),
        )

    async def find_available_slot(
        self,
        place: str,
        duration_minutes: int,
        events: list[ScheduleEvent] | None = None,
        buffer_minutes: int | None = None,
    ) -> SlotResult:
        """기존 일정 사이에서 새 약속(place·duration)을 끼울 수 있는 빈 시간대를 찾는다.

        각 인접 일정 빈틈마다 직전 장소→place·place→다음 장소 이동을 역산해 가능한 창을 구한다.
        events 없으면 need_events(호스트가 사용자에게 일정을 물어 채워 재호출). place 특정 실패면 unresolved.
        """
        if not events:
            return SlotResult(
                status="need_events",
                message="기존 일정을 알려주시면 이동시간을 고려해 빈 시간을 찾아드릴게요.",
            )
        if duration_minutes <= 0:  # 0·음수 약속시간은 무의미(발견 6) — 외부 호출 전에 컷
            return SlotResult(message="약속에 필요한 시간(duration_minutes)은 1분 이상이어야 해요.")
        ordered = sorted(events, key=lambda e: _as_naive_kst(e.start))
        resolved = await self._resolve_places([e.place for e in ordered if e.place] + [place])
        new_ref = resolved.get(place)
        if new_ref is None:
            return SlotResult(unresolved=[place])
        policy = BufferPolicy(base_min=buffer_minutes) if buffer_minutes is not None else None

        # 직전 종료·양끝 장소가 확정된 인접 쌍만 빈틈 후보로.
        pairs = [
            (a, b, resolved.get(a.place), resolved.get(b.place))
            for a, b in zip(ordered, ordered[1:])
            if a.end and a.place and b.place
        ]
        pairs = [(a, b, ar, br) for a, b, ar, br in pairs if ar is not None and br is not None]
        travels = await asyncio.gather(
            *(
                self._planner.gap_travels(ar, new_ref, br, _as_naive_kst(b.start))
                for _, b, ar, br in pairs
            )
        )
        gaps = [
            GapInput(
                prev_end=_as_naive_kst(a.end),
                next_start=_as_naive_kst(b.start),
                travel_in_min=rin.total_time_min if rin else None,
                transfers_in=rin.transfer_count if rin else 0,
                travel_out_min=rout.total_time_min if rout else None,
                transfers_out=rout.transfer_count if rout else 0,
            )
            for (a, b, _, _), (rin, rout) in zip(pairs, travels)
        ]
        slots = [
            AvailableSlot(start=s.start, end=s.end)
            for s in find_slots(gaps, duration_minutes, policy)
        ]
        # placeless busy 포함 — start/end 있는 모든 일정은 busy 구간으로 슬롯을 막는다(결정 ③).
        # 이동 계산(leg)엔 placeless를 쓰지 않으나, 충돌 계산엔 반드시 포함한다(placed는 gap 경계라 무영향).
        busy = [
            (_as_naive_kst(e.start), _as_naive_kst(e.end)) for e in ordered if e.end is not None
        ]
        slots = _subtract_busy(slots, busy, duration_minutes)
        # 빈틈 후보에서 제외된 구간의 사유를 안내한다 — 조용한 빈 배열 대신 이유를 알림
        # ("근거 없으면 단정 안 함"은 유지하되 침묵하지 않음, 발견 7·12).
        notes = []
        # 직전 일정(빈틈의 시작 경계)에 종료 시각이 없으면 빈 시간이 언제 시작되는지 알 수 없다 →
        # 근거 없이 추측하지 않고, 종료 시각을 채워 되묻도록 안내(시작만 말하는 최빈 케이스, 발견 12).
        if any(a.end is None and a.place for a, _b in zip(ordered, ordered[1:])):
            notes.append("각 일정이 언제 끝나는지(종료 시각) 알려주시면 그 사이 빈 시간을 찾아드릴게요.")
        if any(e.place is None for e in ordered):
            notes.append("장소가 지정되지 않은 일정이 있어, 그 앞뒤 구간은 빈 시간 계산에서 제외했어요.")
        # 장소 문자열은 있으나 좌표를 특정 못 한 일정은 앞뒤 구간이 조용히 빠진다 → 이유·조치 안내
        # (R1 발견 1: 제목에서 추출된 place가 지오코딩 실패. place=None과 별개 케이스).
        unresolved_places = list(
            dict.fromkeys(e.place for e in ordered if e.place and resolved.get(e.place) is None)
        )
        if unresolved_places:
            notes.append(
                "다음 장소는 위치를 특정하지 못해 그 앞뒤 구간을 빈 시간 계산에서 제외했어요: "
                f"{', '.join(unresolved_places)}. 정확한 역명이나 주소를 알려주시면 다시 계산해드릴게요."
            )
        message = " ".join(notes) or None
        return SlotResult(
            place=new_ref,
            slots=slots,
            message=message,
            briefing=slot_briefing(slots, duration_minutes),
        )

    async def plan_route_schedule(
        self,
        visits: list[RouteVisit],
        start_from: str | None = None,
        end_place: str | None = None,
        depart_at: datetime | None = None,
        finish_by: datetime | None = None,
        buffer_minutes: int | None = None,
    ) -> RoutePlan:
        """방문 후보 → 동선 손실이 적은 방문 순서 + 타임라인 추천(read-only, ADR-030).

        2단계 하이브리드: 하버사인 top-K 순서 후보 → 유향 간선 합집합만 ODsay 실측 → 재평가.
        방문 2~6곳. 하나라도 좌표 특정 실패면 부분 계획 없이 unresolved로 되묻는다(순서 최적화는
        전체 집합의 함수라 한 곳 빠진 '최적'은 오답). 익명 읽기전용 — 캘린더를 읽지도 쓰지도
        않는다(ADR-034).
        """
        # ① 개수 검증(외부 콜 0) — 오류가 아니라 정중한 status로 호스트가 나눠 묻게(ADR-030 ⓕ).
        if len(visits) < _ROUTE_MIN_VISITS:
            return RoutePlan(
                status="need_places",
                message="가고 싶은 장소를 2곳 이상 알려주시면 도는 순서를 짜드릴게요.",
            )
        if len(visits) > _ROUTE_MAX_VISITS:
            return RoutePlan(
                status="too_many_places",
                message=(
                    f"한 번에 최대 {_ROUTE_MAX_VISITS}곳까지 순서를 짜드려요. "
                    "장소를 나눠 알려주시면 각각 계획해 드릴게요."
                ),
            )

        # ② 장소 병렬 지오코딩 — candidates 보존이 필요해 _resolve_places 대신 _match_place 직접 gather.
        anchors = ([start_from] if start_from else []) + ([end_place] if end_place else [])
        uniq = list(dict.fromkeys(q for q in ([v.place for v in visits] + anchors) if q))
        matches = await asyncio.gather(*(self._match_place(q) for q in uniq))
        match_by_q = dict(zip(uniq, matches))

        # ③ 하나라도 단일특정 실패 → 부분 계획 없이 되묻기(ADR-030 ⓔ).
        named = list(dict.fromkeys([v.place for v in visits] + anchors))
        unresolved = [q for q in named if not q or match_by_q[q].confident is None]
        if unresolved:
            resolvable = [q for q in unresolved if q]
            return RoutePlan(
                status="unresolved",
                unresolved=unresolved,
                candidates={q: match_by_q[q].candidates[:3] for q in resolvable},
                message=(
                    "다음 장소의 위치를 특정하지 못했어요: "
                    f"{', '.join(resolvable)}. "
                    "정확한 역명이나 주소를 알려주시면 순서를 짜드릴게요."
                ),
            )

        # ④ 하버사인 top-K 순서 후보 → 유향 간선 합집합만 실측(콜 예산 트리밍).
        visit_refs = [match_by_q[v.place].confident for v in visits]
        start_ref = match_by_q[start_from].confident if start_from else None
        end_ref = match_by_q[end_place].confident if end_place else None
        has_start, has_end = start_ref is not None, end_ref is not None

        cands = candidate_orders(
            [Point(x=r.x, y=r.y) for r in visit_refs],
            start=Point(x=start_ref.x, y=start_ref.y) if start_ref else None,
            end=Point(x=end_ref.x, y=end_ref.y) if end_ref else None,
            k=_ROUTE_ORDER_CANDIDATES,
        )
        accepted, edges = edge_union(
            cands, has_start=has_start, has_end=has_end, max_edges=self._route_max_matrix_calls
        )

        # now를 한 번만 읽어 depart 기본값으로 재사용한다 — depart_eff와 now를 각각 읽으면 실 클럭이
        # 그 사이 수 µs 진행해 depart_eff < now가 되고 첫 leg가 거짓 '과거'로 찍힌다(E1-5 라이브 발견).
        now = self._clock()
        depart_eff = _as_naive_kst(depart_at) if depart_at is not None else now
        finish_eff = _as_naive_kst(finish_by) if finish_by is not None else None
        # 시각 앵커 = depart_at·finish_by 중 하나라도 주어졌는가. 없으면 now 기준으로 내부 체이닝은
        # 하되(순서·소요 계산엔 기준시각 필요) 절대 시각을 노출하지 않는다 — 근거 없는 시각 단정 회피.
        anchored = depart_at is not None or finish_by is not None

        node_ref: dict[int, PlaceRef | None] = {START: start_ref, END: end_ref}
        node_ref.update({i: visit_refs[i] for i in range(len(visit_refs))})
        pairs = {edge: (node_ref[edge[0]], node_ref[edge[1]]) for edge in edges}
        try:
            legs_by_edge = await self._planner.matrix_legs(pairs, depart_eff)
        except OdsayRateLimitError:
            # 과호출(429) — 일부 간선만으로 순서를 날조하지 않고 명확한 rate_limited로 돌려준다(ADR-034).
            return RoutePlan(
                status="rate_limited",
                message="경로 서버 호출이 잠시 제한됐어요 — 잠시 후 다시 시도해 주세요.",
            )
        travel_min = {e: (leg.total_time_min if leg else None) for e, leg in legs_by_edge.items()}

        ranked = rank_orders(accepted, travel_min, has_start=has_start, has_end=has_end)
        best = ranked[0]
        order = best.order

        # ⑤ 확정 순서를 전방 체이닝(도착 = 출발 + 여유 + 이동, ADR-030 ⓓ).
        policy = BufferPolicy(base_min=buffer_minutes) if buffer_minutes is not None else None
        legs_in: list[ChainLeg | None] = []
        for pos, idx in enumerate(order):
            if pos == 0 and not has_start:
                legs_in.append(None)  # 첫 방문·출발지 없음 — 이미 그 자리
            else:
                frm = START if pos == 0 else order[pos - 1]
                legs_in.append(_route_to_chain_leg(legs_by_edge.get((frm, idx))))
        final_leg = _route_to_chain_leg(legs_by_edge.get((order[-1], END))) if has_end else None
        chain = chain_schedule(
            depart_eff,
            [visits[idx].stay_minutes for idx in order],
            legs_in,
            final_leg=final_leg,
            finish_by=finish_eff,
            now=now,
            policy=policy,
        )

        # 타임라인(방문=schedule·이동=travel 시간순). travel의 leg RouteOption은 planner가 조립.
        timeline: list[TimelineItem] = []
        for pos, idx in enumerate(order):
            stop = chain.stops[pos]
            if stop.depart_prev_at is not None:  # 이동 있음(첫 방문 start_from 또는 방문 간)
                frm_node = START if pos == 0 else order[pos - 1]
                timeline.append(
                    self._route_travel_item(
                        node_ref[frm_node], visit_refs[idx], legs_by_edge.get((frm_node, idx)),
                        stop.depart_prev_at, stop.arrive_at, stop.buffer_min,
                        stop.feasible, stop.note, policy,
                    )
                )
            timeline.append(
                TimelineItem(
                    kind=TimelineKind.SCHEDULE,
                    start=stop.arrive_at,
                    end=stop.stay_end,
                    title=visits[idx].place,
                    place=visit_refs[idx],
                )
            )
        if has_end and chain.final_depart_at is not None:
            timeline.append(
                self._route_travel_item(
                    visit_refs[order[-1]], end_ref, legs_by_edge.get((order[-1], END)),
                    chain.final_depart_at, chain.final_arrive_at, chain.final_buffer_min,
                    chain.final_feasible, chain.final_note, policy,
                )
            )

        visit_order = [visits[idx].place for idx in order]
        # 추천과 총 이동이 같은 동률 후보는 equivalent=True로 표시(근거 없는 우열 금지, ADR-034).
        alternatives = [
            RouteAlternative(
                visit_order=[visits[i].place for i in r.order],
                total_travel_min=r.total_travel_min,
                equivalent=(
                    best.total_travel_min is not None
                    and r.total_travel_min == best.total_travel_min
                ),
            )
            for r in ranked[1:]
        ]
        rationale = _route_rationale(best, ranked)
        # 출발지 유무로 안내를 분기: 없으면 briefing '나서면'(거짓 출발) 대신 '가장 먼저 …부터' +
        # display 💡 넛지(비차단, 계획은 그대로 반환 — ADR-021 정신). 산술·콜 수는 불변.
        briefing = route_briefing(
            visit_order,
            has_start=has_start,
            anchored=anchored,
            first_depart=timeline[0].start if timeline else None,
            total_travel_min=chain.total_travel_min,
            feasible=chain.feasible,
        )
        return RoutePlan(
            visit_order=visit_order,
            timeline=timeline,
            total_travel_min=chain.total_travel_min,
            feasible=chain.feasible,
            rationale=rationale,
            alternatives=alternatives,
            depart_at=depart_eff if anchored else None,
            message=chain.note,
            briefing=briefing,
            display=route_display(
                timeline,
                lead=briefing,
                rationale=rationale,
                alternatives=[(a.visit_order, a.total_travel_min) for a in alternatives],
                default_stay_used=any(v.stay_minutes == 60 for v in visits),
                show_start_nudge=not has_start,
                anchored=anchored,
                disclaimer=DISCLAIMER,
                attribution=ODSAY_ATTRIBUTION,
            ),
        )

    def _route_travel_item(
        self,
        origin: PlaceRef | None,
        dest: PlaceRef,
        route,
        depart: datetime,
        arrive: datetime,
        buffer_min: int,
        feasible: bool,
        note: str | None,
        policy: BufferPolicy | None,
    ) -> TimelineItem:
        """이동 TimelineItem 1건 — 실측 route가 있으면 planner가 RouteOption을 조립(_STAY·무경로는 leg=None)."""
        leg_opt = None
        if route is not None and route.mode != "stay":
            leg_opt = self._planner.leg_option(
                route,
                LegResult(depart_at=depart, buffer_min=buffer_min, feasible=feasible, note=note),
                policy,
            )
        return TimelineItem(
            kind=TimelineKind.TRAVEL,
            start=depart,
            end=arrive,
            origin=origin,
            place=dest,
            leg=leg_opt,
            feasible=feasible,
            note=note,
        )

    async def _match_place(self, query: str) -> MatchResult:
        """geocoder 검색 + 매칭 — 단일특정/후보 판정을 한 곳에서. query 단위 메모이즈.

        키워드로 특정도 후보도 못 얻으면(정식 주소 문자열은 장소명이 아니라 이름 유사도가
        0 → matching이 전부 탈락) 주소 검색으로 폴백해 좌표를 특정한다(라이브 발견 2).
        """
        if not query or not query.strip():  # 빈/공백 query는 외부 호출 없이 빈 결과(발견 6)
            return MatchResult(query=query)
        cached = self._geocode_cache.get(query)
        if cached is not None:
            return cached
        candidates = await self._geocoder.search_keyword(query)
        result = match_place(query, candidates)
        if result.confident is None and not result.candidates:
            addr = await self._geocoder.search_address(query)
            if len(addr) == 1:
                result = MatchResult(query=query, confident=addr[0])  # 주소 단일 특정
            elif addr:
                result = MatchResult(query=query, candidates=addr)  # 여러 곳 → 되묻기
        if result.confident is None:
            # 동네·지역명("강남","판교")은 키워드 상위에 역이 안 잡혀 역 승격 폴백(ADR-018)이
            # 재료 부족으로 굶는다(R3 실측) → SW8 카테고리 재질의로 재료를 공급하고, 판정(base
            # exact→군집→단일일 때만)은 기존 match_place를 그대로 재사용(ADR-022).
            stations = await self._requery_stations(query)
            promoted = match_place(query, stations).confident
            if promoted is not None:  # 승격 성공 시에만 교체 — 실패면 원 질의 되묻기 유지
                result = MatchResult(query=query, confident=promoted)
        self._geocode_cache[query] = result
        return result

    async def _requery_stations(self, query: str) -> list[PlaceRef]:
        """SW8 카테고리 재질의 — 맨몸 query와 "{query}역"을 병렬 조회해 union(좌표 중복 제거).

        카카오 SW8 필터가 맨몸 동네명에 정작 "{동네}역"을 누락하는 quirk(잠실→잠실새내역만
        반환·잠실역 누락)를 "{query}역" 재질의로 메운다. 잠실역이 후보에 들면 match_place의 1차
        base-exact("잠실역")가 2차 확장(잠실새내역) 오승격을 이긴다. query가 이미 "역"으로
        끝나면 맨몸 조회만(중복 무의미).
        """
        searches = [
            self._geocoder.search_keyword(query, category_group_code=SUBWAY_CATEGORY)
        ]
        if not query.strip().endswith("역"):
            searches.append(
                self._geocoder.search_keyword(
                    f"{query}역", category_group_code=SUBWAY_CATEGORY
                )
            )
        results = await asyncio.gather(*searches)
        seen: set[tuple[str, float, float]] = set()
        merged: list[PlaceRef] = []
        for place in (p for batch in results for p in batch):
            key = (place.name, place.x, place.y)
            if key not in seen:
                seen.add(key)
                merged.append(place)
        return merged

    async def _resolve_places(self, queries: list[str]) -> dict[str, PlaceRef | None]:
        """장소 문자열들을 중복 제거 후 병렬 지오코딩 → {query: 단일특정 PlaceRef|None}."""
        uniq = list(dict.fromkeys(q for q in queries if q))  # 순서보존 dedupe
        results = await asyncio.gather(*(self._match_place(q) for q in uniq))
        return {q: r.confident for q, r in zip(uniq, results)}

    async def _safe_weather(
        self,
        ref: PlaceRef,
        target: datetime,
        *,
        budget: float | None = None,
        max_retries: int | None = None,
        timeout: object = httpx.USE_CLIENT_DEFAULT,
        notable_only: bool = False,
    ) -> tuple[WeatherInfo | None, WeatherStatus]:
        """ref 좌표·target 시각의 예보 슬롯 + 사유. weather=None이면 status로 왜인지 구분한다.

        정상 반환+슬롯 없음(지평 밖·미래)은 OUT_OF_HORIZON(확실히 없음), 실패·예산 초과는
        UNAVAILABLE(재시도 가능) — 호스트가 둘을 구분해 재안내할 수 있게 한다(ADR-010/011).
        budget이 주어지면 asyncio.wait_for로 전체 호출을 그 안에 가둔다(핫패스 보호). httpx
        콜별 timeout(단발 호출)과 budget(전체 예산)은 역할이 달라 둘 다 둔다(ADR-011).
        notable_only면 슬롯이 있어도 특이 날씨가 아닐 때 생략한다(UNREMARKABLE) — plan_departure
        전용, get_weather(날씨가 주문 자체)는 기본 False로 항상 그대로 돌려준다(ADR-016).
        """

        async def _fetch() -> tuple[WeatherInfo | None, WeatherStatus]:
            nx, ny = dfs_xy_conv(ref.y, ref.x)  # 기상청 격자는 (lat=y, lon=x)
            base_date, base_time = base_date_time(self._clock())
            items = await self._weather.get_forecast_items(
                nx=nx,
                ny=ny,
                base_date=base_date,
                base_time=base_time,
                max_retries=max_retries,
                timeout=timeout,
            )
            fc = pick_forecast(items, target)
            if fc:
                if notable_only and not is_notable_weather(fc):
                    return None, WeatherStatus.UNREMARKABLE  # 조회됐으나 평범 → 생략
                return _to_weather_info(fc), WeatherStatus.AVAILABLE
            return None, WeatherStatus.OUT_OF_HORIZON  # 정상 응답이나 슬롯 없음 = 지평 밖

        try:
            if budget is not None:
                return await asyncio.wait_for(_fetch(), timeout=budget)
            return await _fetch()
        except (KmaApiError, httpx.HTTPError, TimeoutError):
            return None, WeatherStatus.UNAVAILABLE  # 일시 실패 — 지평 밖과 구분


def _to_weather_info(fc: Forecast) -> WeatherInfo:
    """엔진 Forecast → 응답 WeatherInfo(fcst_time 합성)."""
    return WeatherInfo(
        fcst_time=f"{fc.fcst_date} {fc.fcst_time}",
        precip_prob=fc.precip_prob,
        precip_type=fc.precip_type,
        sky=fc.sky,
        temp=fc.temp,
    )
