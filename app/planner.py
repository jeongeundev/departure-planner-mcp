"""이동 계산 공통 레이어 — plan_departure·review_schedule·find_available_slot이 공유한다.

ADR-025 ⓗ: MCP tool끼리 서로 호출하지 않고, 이동 계산/route option 조립을 이 레이어에서
공유한다. TripService가 client 3종을 주입받아 이 planner에 router·시계를 넘긴다.

Phase A(behavior-preserving 추출): service.py에 흩어져 있던 이동 계산·옵션 조립 로직을
그대로 옮긴 것이다. 날씨 병렬·격리(return_exceptions)는 이동 계산이 아니라 TripService에
남는다 — planner는 이미 조회된 routes(plan_routes) 또는 router 조회(leg_route/gap_travels)만
다룬다. `_to_option`/`_leg_option`은 중복 통합 없이 그대로 이사(과잉 추상화 금지).
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Mapping
from datetime import datetime
from typing import Callable, Protocol

from app.engine.buffer import BufferPolicy, compute_buffer
from app.engine.itinerary import PAST_DEPARTURE_NOTE, LegResult
from app.engine.schedule import (
    ArrivalRoute,
    RankedRoute,
    RouteInput,
    curate_routes,
    forward_timing_summary,
    rank_routes,
    rank_routes_forward,
    recommend,
    recommend_forward,
    timing_summary,
)
from app.models import PlaceRef, RouteMode, RouteOption


class Router(Protocol):
    """좌표쌍 → 대중교통 경로 후보(ODsay)."""

    async def search_routes(
        self, sx: float, sy: float, ex: float, ey: float, *, search_path_type: int = 0
    ) -> list[RouteInput]: ...


# 이미 그 장소에 있음 = 이동 0분(빈틈 계산 전용). find_slots는 total_time_min·transfer_count만
# 보므로 mode 라벨은 RouteMode 검증(_leg_option)에 닿지 않는다(발견 9).
_STAY = RouteInput(mode="stay", total_time_min=0, walk_min=0, transfer_count=0, payment=0)


class DeparturePlanner:
    """이동 계산 오케스트레이션 — router·시계를 주입받는다(client 격리는 TripService 몫)."""

    def __init__(
        self,
        *,
        router: Router,
        clock: Callable[[], datetime],
        matrix_wave_size: int = 4,
        matrix_pace_seconds: float = 1.5,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        self._router = router
        self._clock = clock
        # 좌표쌍 → raw ODsay 후보 캐시(ADR-030 ⓒ). ODsay는 시간 파라미터가 없어(ADR-004) 같은
        # 좌표쌍의 raw 응답은 시각 무관 → 캐싱 정당(지오코딩 메모이즈와 같은 근거). 시각 의존
        # (심야 필터)은 curate_routes에만 있으므로 raw를 캐싱하고 큐레이션은 매번 재적용한다.
        # matrix_leg(동선 최적화) 전용 — leg_route 등 기존 경로는 캐시를 쓰지 않는다(외과적).
        self._route_cache: dict[tuple[float, float, float, float], list[RouteInput]] = {}
        # 매트릭스 wave pacing(ADR-030 ⓒ, E1-5 429 대응) — OdsayClient 세마포어(동시성 4) 위
        # 레이어에서 유향 간선 실측을 웨이브로 나눠 웨이브 간 간격을 둔다. wave_size=4는 세마포어
        # 폭과 정렬(웨이브=1 세마포어 버스트)이자 E1-5 라이브 관측(5콜=N=3은 통과·8콜=N=6 첫웨이브는
        # 429)의 안전 버스트 아래 값 → N=3(5콜)은 2웨이브·소량 pacing, N=6(15콜)은 4웨이브로 분산해
        # 무료 Basic rate limit 단발 초과를 피한다. 값은 라이브 실측 튜닝(ADR-030 ⓒ).
        self._matrix_wave_size = matrix_wave_size
        self._matrix_pace_seconds = matrix_pace_seconds
        self._matrix_sleep = sleep  # 주입 가능(테스트: 지연 없이 웨이브 수 검증)

    def plan_routes(
        self, routes: list[RouteInput], arrive_by: datetime, policy: BufferPolicy | None
    ) -> tuple[RouteOption | None, list[RouteOption]]:
        """조회된 경로 후보 → 큐레이션·순위·추천. (추천, 대안 목록)을 돌려준다.

        추천 = 실현가능 중 최소시간(가장 늦은 출발). 모두 불가면 추천 None·전부 대안(사유는
        각 옵션 feasible=False가 설명). routes 조회는 호출부(TripService)가 — 여기선 조립만.
        """
        curated = curate_routes(arrive_by, routes)
        routes_only = [r for r, _ in curated]
        labels_by_route = [labels for _, labels in curated]
        ranked = rank_routes(self._clock(), arrive_by, routes_only, policy)
        best = recommend(ranked)
        recommended: RouteOption | None = None
        alternatives: list[RouteOption] = []
        for rr, labels in zip(ranked, labels_by_route):
            option = _to_option(rr, policy, arrive_by, labels)
            if rr is best:
                recommended = option
            else:
                alternatives.append(option)
        return recommended, alternatives

    def plan_routes_forward(
        self, routes: list[RouteInput], depart_at: datetime, policy: BufferPolicy | None
    ) -> tuple[RouteOption | None, list[RouteOption]]:
        """정방향(estimate_arrival) — 고정 출발시각에서 큐레이션·도착 추정·추천.

        추천 = 가장 이르게 도착. plan_routes(역산)의 거울: feasibility 게이트 없이 도착만 추정한다.
        심야 노선 필터는 출발 시각 기준(낮 출발이면 심야버스 제거) — curate_routes 재사용.
        """
        curated = curate_routes(depart_at, routes)
        routes_only = [r for r, _ in curated]
        labels_by_route = [labels for _, labels in curated]
        ranked = rank_routes_forward(depart_at, routes_only, policy)
        best = recommend_forward(ranked)
        recommended: RouteOption | None = None
        alternatives: list[RouteOption] = []
        for rr, labels in zip(ranked, labels_by_route):
            option = _to_forward_option(rr, policy, depart_at, labels)
            if rr is best:
                recommended = option
            else:
                alternatives.append(option)
        return recommended, alternatives

    def recommended_route(
        self, routes: list[RouteInput], arrive_by: datetime, policy: BufferPolicy | None
    ) -> RouteInput | None:
        """plan_routes가 추천으로 고른 RouteInput을 돌려준다(첫-leg 실시간 enrichment용). 없으면 None.

        plan_routes와 같은 순수 엔진(큐레이션·순위·recommend)을 재적용해 승자 route를 식별한다 —
        RouteOption엔 leg 정보가 없어 실시간 조회에 필요한 첫 지하철 leg를 여기서 되찾는다.
        """
        curated = curate_routes(arrive_by, routes)
        ranked = rank_routes(self._clock(), arrive_by, [r for r, _ in curated], policy)
        best = recommend(ranked)
        return best.route if best else None

    def recommended_forward_route(
        self, routes: list[RouteInput], depart_at: datetime, policy: BufferPolicy | None
    ) -> RouteInput | None:
        """plan_routes_forward가 추천으로 고른 RouteInput(정방향). 없으면 None."""
        curated = curate_routes(depart_at, routes)
        ranked = rank_routes_forward(depart_at, [r for r, _ in curated], policy)
        best = recommend_forward(ranked)
        return best.route if best else None

    async def leg_route(
        self, frm: PlaceRef | None, to: PlaceRef | None, arrive_by: datetime
    ) -> RouteInput | None:
        """frm→to 대중교통 후보를 받아 시간대 큐레이션 후 최소시간 대표 1개. 없으면 None."""
        if frm is None or to is None:
            return None
        routes = await self._router.search_routes(frm.x, frm.y, to.x, to.y)
        curated = curate_routes(arrive_by, routes)
        return curated[0][0] if curated else None  # (경로, 라벨) 중 경로만 — 구간은 라벨 미노출

    async def gap_travels(
        self, a_ref: PlaceRef, new_ref: PlaceRef, b_ref: PlaceRef, next_start: datetime
    ) -> tuple[RouteInput | None, RouteInput | None]:
        """빈틈의 (직전→새장소, 새장소→다음) 이동 대표를 병렬로 구한다.

        새 장소가 앞/뒤 일정과 같은 좌표면 ODsay 경로탐색이 빈 결과를 줘 슬롯이 통째로
        사라진다 → 이미 그 장소에 있으니 이동 0분(_STAY)으로 단락한다(라이브 발견 9).
        """

        async def leg(frm: PlaceRef, to: PlaceRef) -> RouteInput | None:
            return _STAY if _same_coord(frm, to) else await self.leg_route(frm, to, next_start)

        return tuple(  # type: ignore[return-value]
            await asyncio.gather(leg(a_ref, new_ref), leg(new_ref, b_ref))
        )

    def leg_option(
        self, route: RouteInput, timing: LegResult, policy: BufferPolicy | None
    ) -> RouteOption:
        """itinerary 구간 RouteInput + 엔진 타이밍 → RouteOption(출발·실현가능은 체이닝 결과)."""
        return _leg_option(route, timing, policy)

    async def matrix_leg(
        self, frm: PlaceRef, to: PlaceRef, when: datetime
    ) -> RouteInput | None:
        """동선 최적화 매트릭스의 한 셀(frm→to 최소시간 대표 1개). raw 캐시 경유(ADR-030 ⓒ).

        leg_route와 달리 좌표쌍 raw 응답을 캐싱하고 큐레이션(시각 의존)만 매번 재적용한다.
        같은 좌표(frm==to)면 ODsay가 빈 결과를 주므로 이동 0분(_STAY)으로 단락(발견 9와 동일).
        """
        if _same_coord(frm, to):
            return _STAY
        key = _route_key(frm, to)
        raw = self._route_cache.get(key)
        if raw is None:
            raw = await self._router.search_routes(frm.x, frm.y, to.x, to.y)
            self._route_cache[key] = raw  # 무경로(빈 리스트)도 캐시 — 재조회 0콜
        curated = curate_routes(when, raw)
        return curated[0][0] if curated else None

    async def matrix_legs(
        self, pairs: Mapping[object, tuple[PlaceRef, PlaceRef]], when: datetime
    ) -> dict[object, RouteInput | None]:
        """여러 간선을 조회한다. 좌표가 같은 간선은 한 번만 조회(dedup) 후 키로 되매핑.

        pairs = {임의의 키: (from_ref, to_ref)}. 고유 좌표쌍을 wave_size 단위 웨이브로 나눠
        웨이브 안은 병렬(ODsay 세마포어 4가 동시성 제한), 웨이브 사이엔 pacing 간격을 둔다
        (ADR-030 ⓒ, E1-5 429 대응 — 세마포어 위 레이어에서 rate limit 단발 초과 방지).
        """
        coord_of = {k: _route_key(f, t) for k, (f, t) in pairs.items()}
        uniq: dict[tuple[float, float, float, float], tuple[PlaceRef, PlaceRef]] = {}
        for k, (f, t) in pairs.items():
            uniq.setdefault(coord_of[k], (f, t))
        items = list(uniq.items())
        by_coord: dict[tuple[float, float, float, float], RouteInput | None] = {}
        for start in range(0, len(items), self._matrix_wave_size):
            wave = items[start : start + self._matrix_wave_size]
            wave_res = await asyncio.gather(*(self.matrix_leg(f, t, when) for _, (f, t) in wave))
            for (ck, _), res in zip(wave, wave_res):
                by_coord[ck] = res
            if start + self._matrix_wave_size < len(items):  # 마지막 웨이브 뒤엔 pacing 없음
                await self._matrix_sleep(self._matrix_pace_seconds)
        return {k: by_coord[coord_of[k]] for k in pairs}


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


def _to_forward_option(
    ranked: ArrivalRoute, policy: BufferPolicy | None, depart_at: datetime, labels: list[str]
) -> RouteOption:
    """ArrivalRoute → RouteOption(정방향). estimated_arrival·forward timing_summary를 채운다.

    정방향은 실현가능성 게이트가 없어 feasible=True(도착 추정). 심야 출발이면 막차 경고.
    """
    route = ranked.route
    breakdown = compute_buffer(
        route.transfer_count, policy, transit_intervals=route.transit_intervals
    ).breakdown
    return RouteOption(
        mode=RouteMode(route.mode),
        total_time_min=route.total_time_min,
        walk_min=route.walk_min,
        transfer_count=route.transfer_count,
        estimated_arrival=ranked.arrival,
        buffer_min=ranked.buffer_min,
        buffer_breakdown=breakdown,
        payment=route.payment,
        first_station=route.first_station,
        last_station=route.last_station,
        path_summary=route.path_summary,
        labels=labels,
        timing_summary=forward_timing_summary(
            depart_at, ranked.arrival, route.total_time_min, ranked.buffer_min, breakdown
        ),
        feasible=True,
        note=_route_note(
            route,
            night_departure=_is_night_time(depart_at),
            include_headway=True,
        ),
        transit_intervals=route.transit_intervals,
    )


def _same_coord(a: PlaceRef, b: PlaceRef) -> bool:
    """같은 좌표(=같은 장소) 여부. 동일 좌표는 경로탐색 대신 이동 0분으로 다룬다."""
    return a.x == b.x and a.y == b.y


def _route_key(frm: PlaceRef, to: PlaceRef) -> tuple[float, float, float, float]:
    """좌표쌍 캐시 키. 5자리 반올림(~1.1m)으로 근접 좌표를 병합(matrix_leg raw 캐시용)."""
    return (round(frm.x, 5), round(frm.y, 5), round(to.x, 5), round(to.y, 5))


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
