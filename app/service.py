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

from app.engine.buffer import BufferPolicy, compute_buffer
from app.engine.forecast import Forecast, base_date_time, pick_forecast
from app.engine.geo import dfs_xy_conv
from app.engine.schedule import (
    RankedRoute,
    RouteInput,
    curate_routes,
    rank_routes,
    recommend,
)
from app.matching import match_place
from app.models import (
    DeparturePlan,
    PlaceRef,
    PlaceResult,
    RouteMode,
    RouteOption,
    WeatherInfo,
    WeatherResult,
)
from app.services.kma_client import KmaApiError

KST = ZoneInfo("Asia/Seoul")

# 날씨 호출 정책(ADR-011) — best-effort 핫패스 vs 주문 자체인 단독, 맥락별 주입.
# 핫패스 예산은 p99 3s SLA에서 역산: 3000 − (지오코딩 콜드 p95 85 + ODsay p95 527 +
# 오버헤드 83) − 마진 ≈ 2000ms. 날씨는 ODsay와 병렬이라 실제 총지연은 더 여유(ADR-011).
_HOTPATH_WEATHER_BUDGET_S = 2.0  # asyncio.wait_for 전체 예산(초과 시 weather=None 강등)
_HOTPATH_WEATHER_RETRIES = 0  # 핫패스는 재시도 안 함(예산 보호)
_HOTPATH_WEATHER_TIMEOUT = httpx.Timeout(1.8, connect=1.0)  # 콜별 read 1.8 / connect 1.0
# 단독 get_weather는 날씨가 주문 자체라 강등 금지 → 넉넉한 timeout + 재시도 유지(클라 기본).
_STANDALONE_WEATHER_TIMEOUT = httpx.Timeout(4.0, connect=1.0)


class Geocoder(Protocol):
    """장소명 → 좌표 후보(카카오 로컬)."""

    async def search_keyword(self, query: str, *, size: int = 15) -> list[PlaceRef]: ...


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
    """떠나 도구 3개의 오케스트레이션. client 3종과 시계를 주입받는다."""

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
            ),
            return_exceptions=True,
        )
        if isinstance(route_result, Exception):
            raise route_result
        routes = route_result
        weather = None if isinstance(weather_result, Exception) else weather_result

        policy = BufferPolicy(base_min=buffer_minutes) if buffer_minutes is not None else None
        curated = curate_routes(arrive, routes)
        ranked = rank_routes(self._clock(), arrive, curated, policy)
        best = recommend(ranked)
        return DeparturePlan(
            arrive_by=arrive,
            origin=origin_ref,
            destination=dest_ref,
            recommended=_to_option(best, policy) if best else None,
            alternatives=[_to_option(r, policy) for r in ranked if r is not best],
            weather=weather,
        )

    async def get_weather(self, place: str, at_time: datetime) -> WeatherResult:
        """특정 장소·시각의 단기예보. 좌표 특정 못 하면 candidates, 지평 밖이면 weather=None."""
        match = await self._match_place(place)
        if match.confident is None:
            return WeatherResult(candidates=match.candidates)
        # 단독 호출은 날씨가 주문 자체 → 예산 컷 없이(budget=None) 재시도 유지·넉넉한 timeout.
        weather = await self._safe_weather(
            match.confident, _as_naive_kst(at_time), timeout=_STANDALONE_WEATHER_TIMEOUT
        )
        return WeatherResult(place=match.confident, weather=weather)

    async def _match_place(self, query: str):
        """geocoder 검색 + 매칭 — 단일특정/후보 판정을 한 곳에서."""
        candidates = await self._geocoder.search_keyword(query)
        return match_place(query, candidates)

    async def _safe_weather(
        self,
        ref: PlaceRef,
        target: datetime,
        *,
        budget: float | None = None,
        max_retries: int | None = None,
        timeout: object = httpx.USE_CLIENT_DEFAULT,
    ) -> WeatherInfo | None:
        """ref 좌표·target 시각의 예보 슬롯. 실패·지평 밖·슬롯 부재·예산 초과는 None(확인 불가).

        budget이 주어지면 asyncio.wait_for로 전체 호출을 그 안에 가둔다(핫패스 보호). httpx
        콜별 timeout(단발 호출)과 budget(전체 예산)은 역할이 달라 둘 다 둔다(ADR-011).
        """

        async def _fetch() -> WeatherInfo | None:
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
            return _to_weather_info(fc) if fc else None

        try:
            if budget is not None:
                return await asyncio.wait_for(_fetch(), timeout=budget)
            return await _fetch()
        except (KmaApiError, httpx.HTTPError, TimeoutError):
            return None


def _to_option(ranked: RankedRoute, policy: BufferPolicy | None) -> RouteOption:
    """RankedRoute → RouteOption. buffer breakdown은 동일 정책으로 재산출(설명 가능)."""
    route = ranked.route
    breakdown = compute_buffer(route.transfer_count, policy).breakdown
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
        feasible=ranked.feasible,
        note=_route_note(route),
    )


def _route_note(route: RouteInput) -> str | None:
    """심야·저빈도 경고 문구(ADR-008). 없으면 None."""
    notes = []
    if route.night_only:
        notes.append("심야 전용 노선 포함 — 운행 시간 확인 필요")
    if route.low_frequency:
        notes.append("배차 간격이 길 수 있어 여유 권장")
    return " / ".join(notes) or None


def _to_weather_info(fc: Forecast) -> WeatherInfo:
    """엔진 Forecast → 응답 WeatherInfo(fcst_time 합성)."""
    return WeatherInfo(
        fcst_time=f"{fc.fcst_date} {fc.fcst_time}",
        precip_prob=fc.precip_prob,
        precip_type=fc.precip_type,
        sky=fc.sky,
        temp=fc.temp,
    )
