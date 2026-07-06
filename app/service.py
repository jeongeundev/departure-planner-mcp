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
from datetime import datetime
from typing import Callable, Protocol
from zoneinfo import ZoneInfo

import httpx

from app.engine.briefing import (
    departure_briefing,
    itinerary_briefing,
    slot_briefing,
    weather_briefing,
)
from app.engine.buffer import BufferPolicy, compute_buffer
from app.engine.display import itinerary_display
from app.engine.forecast import Forecast, base_date_time, is_notable_weather, pick_forecast
from app.engine.geo import dfs_xy_conv
from app.engine.itinerary import (
    PAST_DEPARTURE_NOTE,
    GapInput,
    LegInput,
    LegResult,
    build_itinerary,
    find_slots,
)
from app.engine.schedule import (
    RankedRoute,
    RouteInput,
    curate_routes,
    rank_routes,
    recommend,
    timing_summary,
)
from app.matching import SUBWAY_CATEGORY, MatchResult, match_place
from app.models import (
    AvailableSlot,
    CalendarSuggestion,
    DISCLAIMER,
    DeparturePlan,
    Itinerary,
    ItineraryItem,
    ODSAY_ATTRIBUTION,
    PlaceRef,
    PlaceResult,
    RouteMode,
    RouteOption,
    ScheduleEvent,
    SlotResult,
    WeatherInfo,
    WeatherResult,
    WeatherStatus,
)
from app.services.kma_client import KmaApiError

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


class Router(Protocol):
    """좌표쌍 → 대중교통 경로 후보(ODsay)."""

    async def search_routes(
        self, sx: float, sy: float, ex: float, ey: float, *, search_path_type: int = 0
    ) -> list[RouteInput]: ...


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


def _now_kst() -> datetime:
    """현재 시각을 KST naive로(엔진 규약: naive=KST)."""
    return datetime.now(KST).replace(tzinfo=None)


def _as_naive_kst(dt: datetime) -> datetime:
    """들어온 datetime을 KST naive로 정규화. aware면 KST 변환 후 tz 제거."""
    if dt.tzinfo is not None:
        dt = dt.astimezone(KST)
    return dt.replace(tzinfo=None)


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
    ) -> None:
        self._geocoder = geocoder
        self._router = router
        self._weather = weather
        self._clock = clock
        self._weather_budget_s = weather_budget_s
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
        curated = curate_routes(arrive, routes)
        routes_only = [r for r, _ in curated]
        labels_by_route = [labels for _, labels in curated]
        ranked = rank_routes(self._clock(), arrive, routes_only, policy)
        best = recommend(ranked)
        recommended: RouteOption | None = None
        alternatives: list[RouteOption] = []
        for rr, labels in zip(ranked, labels_by_route):
            option = _to_option(rr, policy, arrive, labels)
            if rr is best:
                recommended = option
            else:
                alternatives.append(option)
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
    ) -> Itinerary:
        """하루 일정 → 이동 구간 끼운 타임라인(구간별 추천 출발시각·실현가능성).

        events는 옵션(듀얼모드): 없으면 need_events로 호스트가 채워 재호출하도록 안내.
        ⓐ익명: 사용자가 말한 일정 ⓑ호스트 캘린더MCP ⓒ(본선)서버 OAuth — 소스 무관, 동일 처리.
        (확장점: 인증 세션이면 CalendarSource가 events를 채워 동일 엔진에 주입 — ADR-012.)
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
                self._leg_route(froms[i], refs[i], _as_naive_kst(ordered[i].start))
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
                leg=_leg_option(ch, t, policy) if ch else None,
                feasible=t.feasible,
                note=t.note,
            )
            for e, ref, ch, t in zip(ordered, refs, chosen, timings)
        ]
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
        message = " ".join(parts) or None
        return Itinerary(
            items=items,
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
        events 없으면 need_events. place 특정 실패면 unresolved.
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
            *(self._gap_travels(ar, new_ref, br, _as_naive_kst(b.start)) for _, b, ar, br in pairs)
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

    async def _leg_route(
        self, frm: PlaceRef | None, to: PlaceRef | None, arrive_by: datetime
    ) -> RouteInput | None:
        """frm→to 대중교통 후보를 받아 시간대 큐레이션 후 최소시간 대표 1개. 없으면 None."""
        if frm is None or to is None:
            return None
        routes = await self._router.search_routes(frm.x, frm.y, to.x, to.y)
        curated = curate_routes(arrive_by, routes)
        return curated[0][0] if curated else None  # (경로, 라벨) 중 경로만 — 구간은 라벨 미노출

    async def _gap_travels(
        self, a_ref: PlaceRef, new_ref: PlaceRef, b_ref: PlaceRef, next_start: datetime
    ) -> tuple[RouteInput | None, RouteInput | None]:
        """빈틈의 (직전→새장소, 새장소→다음) 이동 대표를 병렬로 구한다.

        새 장소가 앞/뒤 일정과 같은 좌표면 ODsay 경로탐색이 빈 결과를 줘 슬롯이 통째로
        사라진다 → 이미 그 장소에 있으니 이동 0분(_STAY)으로 단락한다(라이브 발견 9).
        """

        async def leg(frm: PlaceRef, to: PlaceRef) -> RouteInput | None:
            return _STAY if _same_coord(frm, to) else await self._leg_route(frm, to, next_start)

        return tuple(  # type: ignore[return-value]
            await asyncio.gather(leg(a_ref, new_ref), leg(new_ref, b_ref))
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
            # 재료 부족으로 굶는다(R3 실측) → SW8 카테고리 재질의 1회로 재료를 공급하고,
            # 판정(base exact→군집→단일일 때만)은 기존 match_place를 그대로 재사용(ADR-022).
            stations = await self._geocoder.search_keyword(
                query, category_group_code=SUBWAY_CATEGORY
            )
            promoted = match_place(query, stations).confident
            if promoted is not None:  # 승격 성공 시에만 교체 — 실패면 원 질의 되묻기 유지
                result = MatchResult(query=query, confident=promoted)
        self._geocode_cache[query] = result
        return result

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


def _to_option(
    ranked: RankedRoute, policy: BufferPolicy | None, arrive_by: datetime, labels: list[str]
) -> RouteOption:
    """RankedRoute → RouteOption. buffer breakdown은 동일 정책으로 재산출(설명 가능).

    labels(큐레이션 카테고리)·path_summary(승하차 요약)·timing_summary(역산 한 줄)를 함께 싣는다.
    timing_summary는 ranked.departure/buffer를 그대로 써 표시 — 재계산으로 어긋나지 않게(ADR-016).
    """
    route = ranked.route
    breakdown = compute_buffer(
        route.transfer_count, policy, transit_intervals=route.transit_intervals
    ).breakdown
    # 단일 약속이라 실현불가 사유는 '출발이 과거'뿐 → 과거 note(itinerary와 일관). 추천 출발이
    # 심야면 시간표 미반영이라 막차 경고(ADR-008 심야 후처리를 시각 기준으로 보강, 발견 5).
    return RouteOption(
        mode=RouteMode(route.mode),
        total_time_min=route.total_time_min,
        walk_min=route.walk_min,
        transfer_count=route.transfer_count,
        recommended_departure=ranked.departure,
        buffer_min=ranked.buffer_min,
        buffer_breakdown=breakdown,
        payment=route.payment,
        first_station=route.first_station,
        last_station=route.last_station,
        path_summary=route.path_summary,
        labels=labels,
        timing_summary=timing_summary(
            arrive_by, ranked.departure, route.total_time_min, ranked.buffer_min, breakdown
        ),
        feasible=ranked.feasible,
        note=_route_note(
            route,
            past=not ranked.feasible,
            night_departure=_is_night_time(ranked.departure),
            include_headway=True,  # 배차대기 버퍼를 적용한 경로라 배차 안내도 함께
        ),
        transit_intervals=route.transit_intervals,
    )


# 이미 그 장소에 있음 = 이동 0분(빈틈 계산 전용). find_slots는 total_time_min·transfer_count만
# 보므로 mode 라벨은 RouteMode 검증(_leg_option)에 닿지 않는다(발견 9).
_STAY = RouteInput(mode="stay", total_time_min=0, walk_min=0, transfer_count=0, payment=0)


def _same_coord(a: PlaceRef, b: PlaceRef) -> bool:
    """같은 좌표(=같은 장소) 여부. 동일 좌표는 경로탐색 대신 이동 0분으로 다룬다."""
    return a.x == b.x and a.y == b.y


def _leg_option(route: RouteInput, timing: LegResult, policy: BufferPolicy | None) -> RouteOption:
    """itinerary 구간 RouteInput + 엔진 타이밍 → RouteOption(출발·실현가능은 체이닝 결과)."""
    return RouteOption(
        mode=RouteMode(route.mode),
        total_time_min=route.total_time_min,
        walk_min=route.walk_min,
        transfer_count=route.transfer_count,
        recommended_departure=timing.depart_at,
        buffer_min=timing.buffer_min,
        buffer_breakdown=compute_buffer(route.transfer_count, policy).breakdown,
        payment=route.payment,
        first_station=route.first_station,
        last_station=route.last_station,
        path_summary=route.path_summary,
        feasible=timing.feasible,
        note=_route_note(route),
        transit_intervals=route.transit_intervals,
    )


def _is_night_time(dt: datetime) -> bool:
    """심야(23~06시) 여부 — ODsay 시간표 미반영이라 막차 경고 대상(schedule._is_daytime과 동일 기준)."""
    return not (6 <= dt.hour < 23)


def _route_note(
    route: RouteInput,
    *,
    past: bool = False,
    night_departure: bool = False,
    include_headway: bool = False,
) -> str | None:
    """경로 경고 문구(ADR-008). 과거 출발·심야·심야전용노선·저빈도. 없으면 None.

    include_headway는 배차대기 버퍼를 적용한 경로(plan_departure)에서만 배차 안내를 켠다 —
    버퍼에 안 넣은 도구(itinerary)에서 배차만 경고하면 '위험은 알리되 여유는 안 준' 불일치.
    """
    notes = []
    if past:
        notes.append(PAST_DEPARTURE_NOTE)
    if night_departure:
        notes.append("심야 시간대 출발 — 지하철·버스 막차가 끊겼을 수 있어요(운행 여부 확인 필요)")
    if route.night_only:
        notes.append("심야 전용 노선 포함 — 운행 시간 확인 필요")
    headway = _headway_note(route) if include_headway else None
    if headway:
        notes.append(headway)
    elif route.low_frequency:  # 배차간격 미상(또는 안내 미포함)일 때 ODsay 저빈도 플래그로 백업
        notes.append("배차 간격이 길 수 있어 여유 권장")
    return " / ".join(notes) or None


def _headway_note(route: RouteInput, policy: BufferPolicy | None = None) -> str | None:
    """배차간격 안내(배차대기 버퍼의 근거). 상한 초과는 시간표 확인 권장, 임계값 이상은 안내."""
    policy = policy or BufferPolicy()
    intervals = route.transit_intervals
    longest = max(intervals) if intervals else 0
    if longest > policy.headway_cap_min:
        return f"일부 구간 배차가 길어요(최대 {longest}분) — 시간표 확인 권장"
    if longest >= policy.headway_threshold_min:
        return f"배차 약 {longest}분 — 놓치면 그만큼 기다릴 수 있어요"
    return None


def _to_weather_info(fc: Forecast) -> WeatherInfo:
    """엔진 Forecast → 응답 WeatherInfo(fcst_time 합성)."""
    return WeatherInfo(
        fcst_time=f"{fc.fcst_date} {fc.fcst_time}",
        precip_prob=fc.precip_prob,
        precip_type=fc.precip_type,
        sky=fc.sky,
        temp=fc.temp,
    )
