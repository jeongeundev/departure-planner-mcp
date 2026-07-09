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
    departure_briefing,
    itinerary_briefing,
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
    AvailableSlot,
    CalendarSuggestion,
    CreateEventResult,
    DISCLAIMER,
    DeparturePlan,
    Itinerary,
    ItineraryItem,
    ODSAY_ATTRIBUTION,
    PlaceRef,
    PlaceResult,
    RouteAlternative,
    RoutePlan,
    RouteVisit,
    ScheduleEvent,
    SlotResult,
    TimelineItem,
    TimelineKind,
    TravelBlockDraft,
    TravelSyncResult,
    WeatherInfo,
    WeatherResult,
    WeatherStatus,
)
from app.planner import DeparturePlanner, Router
from app.services.kma_client import KmaApiError
from app.services.talk_calendar_client import EventLocation
from app.services.talk_calendar_source import CalendarNotLinkedError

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


class CalendarSource(Protocol):
    """일정 이벤트 공급 포트(읽기, ADR-025 ⓑ). events 인자 미제공 시 이 소스가 채운다.

    구현체: `ManualCalendarSource`(고정 events 어댑터) / (Phase C)`KakaoTalkCalendarSource`
    (톡캘린더 REST). travel block은 `fetch_events`에서 기본 제외(되먹임 방지, ADR-025 ⓓ) —
    구현체 책임이다. 쓰기(`CalendarWriter`)는 별도 Protocol로 Phase D에서 정의한다.
    """

    async def fetch_events(self, day: date | None = None) -> list[ScheduleEvent]: ...


class CalendarWriter(Protocol):
    """일정 쓰기 포트(ADR-025 ⓑ/028). `KakaoTalkCalendarSource`만 구현(ManualCalendarSource는 미구현).

    `create_event`=일반 user event 기본 캘린더 등록(등록 창구 핵심 진입점) / `upsert_travel_blocks`
    =계산된 이동 블록을 전용 서브캘린더에 멱등 upsert(delete+create 보장, ADR-028 ④). 태그·get-or-
    create·멱등 로직은 구현체 몫이고, place 지오코딩은 상위(TripService)에서 끝내 EventLocation으로
    넘긴다(경계: writer는 순수 쓰기, 지오코딩 안 함). 사용자 명시 요청 후에만 호출(ADR-025 ⓐ).
    """

    async def create_event(
        self,
        *,
        title: str,
        start: datetime,
        end: datetime,
        location: EventLocation | None = None,
        reminders: list[int] | None = None,
        description: str | None = None,
        is_travel: bool = False,
    ) -> str: ...

    async def upsert_travel_blocks(
        self, day: date | None, blocks: list[TravelBlockDraft]
    ) -> TravelSyncResult: ...


class ManualCalendarSource:
    """명시적으로 넘긴 일정 리스트를 CalendarSource로 감싸는 어댑터(수동·익명 모드).

    day는 무시하고 보관한 events를 그대로 돌려준다 — '호스트가 events 인자로 준 일정'과
    '소스가 공급한 일정'을 동일 엔진에 태우는 이음매(ADR-012/025)의 최소 구현이다.
    """

    def __init__(self, events: list[ScheduleEvent]) -> None:
        self._events = events

    async def fetch_events(self, day: date | None = None) -> list[ScheduleEvent]:
        return self._events


def _now_kst() -> datetime:
    """현재 시각을 KST naive로(엔진 규약: naive=KST)."""
    return datetime.now(KST).replace(tzinfo=None)


def _as_naive_kst(dt: datetime) -> datetime:
    """들어온 datetime을 KST naive로 정규화. aware면 KST 변환 후 tz 제거."""
    if dt.tzinfo is not None:
        dt = dt.astimezone(KST)
    return dt.replace(tzinfo=None)


def _create_event_briefing(title: str, start: datetime, name_only: bool) -> str:
    """create_calendar_event 사용자 문장(호스트 LLM 인용용). 등록 확인 + name-only 안내."""
    when = f"{start.month}월 {start.day}일 {start.hour:02d}:{start.minute:02d}"
    briefing = f"'{title}' 일정을 {when}에 등록했어요."
    if name_only:
        briefing += " 장소를 정확히 특정하지 못해 이름으로만 등록했으니 후보에서 확인해 주세요."
    return briefing


def _sync_briefing(result: TravelSyncResult) -> str:
    """sync_travel_blocks 사용자 문장(멱등 카운트 요약)."""
    parts = []
    if result.created:
        parts.append(f"{result.created}건 등록")
    if result.updated:
        parts.append(f"{result.updated}건 갱신")
    if result.skipped:
        parts.append(f"{result.skipped}건 유지")
    if result.deleted:
        parts.append(f"{result.deleted}건 정리")
    body = ", ".join(parts) if parts else "변경 없음"
    return f"이동 일정을 캘린더에 동기화했어요 — {body}."


def _norm_title(title: str | None) -> str:
    """dedup 키용 제목 정규화(None→''·공백 제거)."""
    return (title or "").strip()


def _merge_events(
    manual: list[ScheduleEvent], calendar: list[ScheduleEvent]
) -> list[ScheduleEvent]:
    """manual events + 캘린더 이벤트를 병합한다(ADR-027 ⓓ, 결정론적).

    - 제목+시작시각 완전 일치 → 중복 제거(캘린더 쪽 제거, manual 우선).
    - 시작시각이 같은 time-only(제목 없음)와 manual → time-only drop(manual 우선).
    - 같은 일정인데 manual에 장소가 없고 캘린더엔 있으면 place만 보강.
    시작시각 오름차순 정렬. 유사도 판정 없음(오탐 회피).
    """
    cal_by_key = {}
    for c in calendar:
        cal_by_key.setdefault((_norm_title(c.title), _as_naive_kst(c.start)), c)
    manual_keys = {(_norm_title(e.title), _as_naive_kst(e.start)) for e in manual}
    manual_starts = {_as_naive_kst(e.start) for e in manual}
    result: list[ScheduleEvent] = []
    for m in manual:
        c = cal_by_key.get((_norm_title(m.title), _as_naive_kst(m.start)))
        if c is not None and not m.place and c.place:  # 같은 일정, manual 장소 없음 → 보강
            m = m.model_copy(update={"place": c.place})
        result.append(m)
    for c in calendar:
        key = (_norm_title(c.title), _as_naive_kst(c.start))
        if key in manual_keys:
            continue  # 제목+시작 완전 일치 → 중복
        if c.title is None and _as_naive_kst(c.start) in manual_starts:
            continue  # time-only + 같은 시작 manual 존재 → time-only drop(manual 우선)
        result.append(c)
    return sorted(result, key=lambda e: _as_naive_kst(e.start))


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
    """왜 이 순서인지 — 검토 후보 수 대비 총 이동(차선과의 차이). 미상 leg 있으면 None(단정 금지)."""
    if best.total_travel_min is None:
        return None
    runner = next((r for r in ranked[1:] if r.total_travel_min is not None), None)
    if runner is not None:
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
        calendar_source: CalendarSource | None = None,
        calendar_writer: CalendarWriter | None = None,
    ) -> None:
        self._geocoder = geocoder
        self._router = router
        self._weather = weather
        self._clock = clock
        self._weather_budget_s = weather_budget_s
        # 일정 이벤트 소스(ADR-025 ⓑ). None이면 events 인자만 쓰는 익명 모드(기존 계약). 주입되면
        # events 미제공 시 이 소스가 채운다 — Phase C에서 KakaoTalkCalendarSource로 실연동.
        self._calendar_source = calendar_source
        # 일정 쓰기 포트(ADR-028). auth build에서만 주입 — 익명 모드엔 없음(쓰기 도구 미노출).
        self._calendar_writer = calendar_writer
        # 이동 계산/route option 조립은 공통 레이어에 위임(ADR-025 ⓗ) — router·시계를 공유한다.
        # 날씨 병렬·격리(return_exceptions)는 이동 계산이 아니라 여기(TripService) 몫으로 남긴다.
        self._planner = DeparturePlanner(router=router, clock=clock)
        # 동선 최적화 콜 예산(주입 가능, ADR-030 ⓒ) — edge_union max_edges로 유향 간선 실측 수 상한.
        self._route_max_matrix_calls = route_max_matrix_calls
        # 지오코딩 메모이즈(ADR-003): query→MatchResult 프로세스 캐시. 다이벤트 중복 좌표 0콜.
        # 세션·사용자 상태 아님(좌표는 안정) → 무상태 위배 아님.
        self._geocode_cache: dict[str, MatchResult] = {}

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
        # 비서 문장·캘린더 재료는 추천 경로가 있을 때만(없으면 구조화 필드가 사유를 설명, ADR-017).
        briefing: str | None = None
        calendar: CalendarSuggestion | None = None
        if recommended is not None:
            briefing = departure_briefing(
                destination_name=dest_ref.name,
                arrive_by=arrive,
                recommended=recommended,
                weather=weather,
            )
            calendar = CalendarSuggestion(
                title=f"이동: {origin_ref.name} → {dest_ref.name}",
                start=recommended.recommended_departure,
                end=arrive,
                location=dest_ref.name,
                memo=" / ".join(
                    p for p in (recommended.path_summary, recommended.timing_summary) if p
                ),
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
            calendar_suggestion=calendar,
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
        date: date | None = None,
    ) -> Itinerary:
        """하루 일정 → 이동 구간 끼운 타임라인(구간별 추천 출발시각·실현가능성).

        events는 옵션(듀얼모드): 없으면 need_events로 호스트가 채워 재호출하도록 안내.
        ⓐ익명: 사용자가 말한 일정 ⓑ호스트 캘린더MCP ⓒ(본선)서버 OAuth — 소스 무관, 동일 처리.
        (확장점: 인증 세션이면 CalendarSource가 events를 채워 동일 엔진에 주입 — ADR-012.)
        date는 CalendarSource 조회 날짜(없으면 오늘, KST). events를 명시하면 무시된다(호스트가
        고른 일정이 우선). 함수 스코프 내 `date`는 이 파라미터(모듈 date 타입은 미사용).
        """
        events = await self._events_or_fetch(events, day=date, merge=True)  # 병합(ADR-027 ⓓ)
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
        # 제목·장소 없는 time-only 일정(캘린더가 내용을 숨긴 사용자 일정) → 등록 넛지(결정 ③).
        if any(e.title is None and e.place is None for e in ordered):
            parts.append(
                "제목·장소 없는 일정이 있어요 — 언제나가로 등록하면 이동·알림까지 함께 챙겨드려요."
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
        date: date | None = None,
    ) -> SlotResult:
        """기존 일정 사이에서 새 약속(place·duration)을 끼울 수 있는 빈 시간대를 찾는다.

        각 인접 일정 빈틈마다 직전 장소→place·place→다음 장소 이동을 역산해 가능한 창을 구한다.
        events 없으면 need_events. place 특정 실패면 unresolved.
        date는 review_schedule과 **동일 규칙** — CalendarSource 조회 날짜(없으면 오늘, KST),
        events 명시 시 무시. 함수 스코프 내 `date`는 이 파라미터(모듈 date 타입은 미사용).
        """
        events = await self._events_or_fetch(events, day=date, merge=True)  # 병합(ADR-027 ⓓ)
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
        전체 집합의 함수라 한 곳 빠진 '최적'은 오답 — D3 name-only와 다른 결정). 캘린더에 등록하지
        않는다 — 승인 시 호스트가 create_calendar_event로 등록할 calendar_suggestions만 싣는다.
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
        legs_by_edge = await self._planner.matrix_legs(pairs, depart_eff)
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
        alternatives = [
            RouteAlternative(
                visit_order=[visits[i].place for i in r.order], total_travel_min=r.total_travel_min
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
            calendar_suggestions=[
                CalendarSuggestion(
                    title=visits[idx].place,
                    start=chain.stops[pos].arrive_at,
                    end=chain.stops[pos].stay_end,
                    location=visit_refs[idx].name,
                    memo=f"체류 {visits[idx].stay_minutes}분 · 동선 추천 방문",
                )
                for pos, idx in enumerate(order)
            ],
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

    async def create_calendar_event(
        self,
        title: str | None,
        start: datetime,
        end: datetime | None = None,
        place: str | None = None,
        reminders: list[int] | None = None,
        memo: str | None = None,
        kind: str = "appointment",
    ) -> CreateEventResult:
        """일반 user event를 기본 캘린더에 등록한다(등록 창구 진입점, ADR-028 ②).

        title 미제공 시 **되묻지 않고 기본 제목**을 쓴다(장소 기반 "{place} 약속", 없으면 "약속") —
        UX 마찰 감소(ADR-028 ② 갱신). end 미제공 시 +1h. place는 지오코딩해 좌표를 붙이되(단일특정),
        모호하면 이름만으로 등록하고 후보를 돌려준다(등록 자체는 성공). 무장소도 수용. 지오코딩은
        여기(서비스)서 끝내 writer엔 해소된 EventLocation만 넘긴다(경계: writer는 순수 쓰기).
        kind="travel"이면 이동 일정 표식을 writer에 넘겨 review가 제외하게 한다("이동의 이동"
        방지, ADR-028 ①). 미연결이면 not_linked.
        """
        if not (title and title.strip()):
            title = f"{place.strip()} 약속" if place and place.strip() else "약속"
        start = _as_naive_kst(start)
        end = _as_naive_kst(end) if end is not None else start + timedelta(hours=1)
        location: EventLocation | None = None
        place_ref: PlaceRef | None = None
        name_only = False
        candidates: list[PlaceRef] = []
        if place and place.strip():
            match = await self._match_place(place)
            if match.confident is not None:  # 단일특정 → 좌표까지 등록
                place_ref = match.confident
                location = EventLocation(
                    name=place_ref.name,
                    address=place_ref.address,
                    latitude=place_ref.y,  # PlaceRef y=위도, x=경도(ADR-006)
                    longitude=place_ref.x,
                )
            else:  # 모호 → 이름만으로 등록 + 후보 안내(등록은 성공, ②)
                name_only = True
                candidates = match.candidates
                location = EventLocation(name=place)
        if self._calendar_writer is None:  # 익명/미배선 — 도구는 auth build에만 노출되나 방어
            return CreateEventResult(
                status="not_linked", title=title, start=start, end=end,
                briefing="캘린더 연결이 필요해요. 먼저 캘린더를 연결해 주세요.",
            )
        try:
            event_id = await self._calendar_writer.create_event(
                title=title, start=start, end=end, location=location, reminders=reminders,
                description=memo, is_travel=(kind == "travel"),
            )
        except CalendarNotLinkedError:
            return CreateEventResult(
                status="not_linked", title=title, start=start, end=end,
                briefing="캘린더 연결이 필요해요. 먼저 캘린더를 연결해 주세요.",
            )
        return CreateEventResult(
            status="created",
            event_id=event_id,
            title=title,
            start=start,
            end=end,
            place=place_ref,
            name_only=name_only,
            candidates=candidates,
            briefing=_create_event_briefing(title, start, name_only),
        )

    async def sync_travel_blocks(
        self,
        events: list[ScheduleEvent] | None = None,
        start_from: str | None = None,
        buffer_minutes: int | None = None,
        date: date | None = None,
    ) -> TravelSyncResult:
        """계산된 이동(travel block)만 전용 서브캘린더에 멱등 upsert한다(ADR-028, 명시 요청 후에만).

        review_schedule과 **동일한 이동 계산**(planner)으로 leg를 구하고, 이동 구간만 travel block
        으로 동기화한다 — 읽기 전용 review와 달리 실제 쓰기가 일어난다. 멱등·잔존 정리(범위 한정)는
        writer(source)가 수행. 지오코딩은 여기서 끝내 draft의 place(PlaceRef)로 넘긴다(경계).
        """
        if self._calendar_writer is None:  # 익명/미배선 방어(도구는 auth build에만 노출)
            return TravelSyncResult(
                status="not_linked", message="캘린더 연결이 필요해요. 먼저 캘린더를 연결해 주세요."
            )
        events = await self._events_or_fetch(events, day=date)
        if not events:
            return TravelSyncResult(
                status="need_events",
                message="동기화할 일정(장소·시각)을 알려주시면 이동 일정을 만들어 캘린더에 넣어드릴게요.",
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
        blocks: list[TravelBlockDraft] = []
        for e, ref, frm, ch, t in zip(ordered, refs, froms, chosen, timings):
            if ch is None or ref is None or frm is None or t.depart_at is None:
                continue  # 이동 구간 없음(첫 일정·좌표 미해소·무경로) → travel block 없음
            blocks.append(
                TravelBlockDraft(
                    title=f"이동: {frm.name} → {ref.name}",
                    depart=t.depart_at,
                    arrive=_as_naive_kst(e.start),
                    route_summary=ch.path_summary or f"{frm.name} → {ref.name}",
                    target_title=e.title,
                    target_start=_as_naive_kst(e.start),
                    place=ref,
                    mode=ch.mode,
                    reminders=[0],  # 출발 시각 알림
                )
            )
        try:
            result = await self._calendar_writer.upsert_travel_blocks(date, blocks)
        except CalendarNotLinkedError:
            return TravelSyncResult(
                status="not_linked", message="캘린더 연결이 필요해요. 먼저 캘린더를 연결해 주세요."
            )
        result.status = "synced"
        result.briefing = _sync_briefing(result)
        return result

    async def _events_or_fetch(
        self,
        events: list[ScheduleEvent] | None,
        day: date | None = None,
        *,
        merge: bool = False,
    ) -> list[ScheduleEvent] | None:
        """events와 CalendarSource를 결합한다. day는 소스 조회 날짜(없으면 오늘, KST).

        merge=True(review/find_slot, ADR-027 ⓓ): 소스를 조회해 manual events와 **병합**(제목+시작
        완전중복 제거·time-only 같은 시작 drop·manual 우선·place 보강, `_merge_events`).
        merge=False(sync 등, **D4 계약 불변**): events 있으면 그대로(소스 미조회), 없으면 소스가 채운다.
        **익명(소스 없음)은 두 경우 모두 events-only 그대로** — 회귀 0.
        """
        if events and not merge:  # sync 등 — events 우선, 소스 미조회(D4 pre-D5 계약 그대로)
            return events
        fetched = (
            await self._calendar_source.fetch_events(day)
            if self._calendar_source is not None
            else []
        )
        if events and fetched:
            return _merge_events(events, fetched)
        if events:
            return events  # 소스 없음/빈 결과 — events-only 보존
        return fetched  # 소스만(비었으면 [] → 호출부가 need_events)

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
