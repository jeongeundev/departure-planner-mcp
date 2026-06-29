"""TripService 오케스트레이션 테스트 (가짜 client 주입 + 실엔진).

지오코딩→경로→날씨→역산 흐름, 단일특정 실패→unresolved, 날씨실패→None 강등,
무경로→recommended None, buffer override. FastMCP 무의존.
"""

import asyncio
import json
from datetime import datetime, timezone
from pathlib import Path

import pytest

from app.engine.schedule import RouteInput
from app.models import PlaceRef
from app.service import TripService
from app.services.kma_client import KmaApiError
from app.services.odsay_client import OdsayApiError

KMA_ITEMS = json.loads(
    (Path(__file__).parent / "fixtures" / "kma_vilage_fcst.json").read_text(encoding="utf-8")
)["response"]["body"]["items"]["item"]

SINJEONG = PlaceRef(name="신정역", x=126.8556, y=37.5246)
SINDORIM = PlaceRef(name="신도림역", x=126.8912, y=37.5088)

SUBWAY = RouteInput(
    mode="subway", total_time_min=19, walk_min=5, transfer_count=1,
    payment=1550, first_station="신정", last_station="신도림",
)
BUS = RouteInput(
    mode="bus", total_time_min=32, walk_min=12, transfer_count=0,
    payment=1200, first_station="목동10단지", last_station="신도림역",
)

CLOCK = datetime(2026, 6, 29, 20, 0)  # 고정 시계(KST naive)
ARRIVE = datetime(2026, 6, 29, 21, 0)


class FakeGeocoder:
    def __init__(self, mapping):
        self.mapping = mapping

    async def search_keyword(self, query, *, size=15):
        return self.mapping.get(query, [])


class FakeRouter:
    def __init__(self, routes):
        self.routes = routes

    async def search_routes(self, sx, sy, ex, ey, *, search_path_type=0):
        return self.routes


class FakeWeather:
    def __init__(self, items=None, exc=None, delay=0.0):
        self.items = items or []
        self.exc = exc
        self.delay = delay

    async def get_forecast_items(
        self, *, nx, ny, base_date, base_time, rows=300, max_retries=None, timeout=None
    ):
        if self.delay:
            await asyncio.sleep(self.delay)
        if self.exc:
            raise self.exc
        return self.items


def _service(*, geocoder=None, router=None, weather=None, weather_budget_s=None):
    kwargs = {} if weather_budget_s is None else {"weather_budget_s": weather_budget_s}
    return TripService(
        geocoder=geocoder or FakeGeocoder({}),
        router=router or FakeRouter([]),
        weather=weather or FakeWeather(),
        clock=lambda: CLOCK,
        **kwargs,
    )


# --- search_place ---
async def test_search_place_resolves_unique_exact():
    svc = _service(geocoder=FakeGeocoder({"신정역": [SINJEONG, SINDORIM]}))
    res = await svc.search_place("신정역")
    assert res.resolved is not None and res.resolved.name == "신정역"


async def test_search_place_ambiguous_returns_candidates():
    svc = _service(geocoder=FakeGeocoder({"신": [SINJEONG, SINDORIM]}))
    res = await svc.search_place("신")
    assert res.resolved is None and len(res.candidates) == 2


# --- plan_departure ---
async def test_plan_recommends_min_time_with_weather():
    svc = _service(
        geocoder=FakeGeocoder({"신정역": [SINJEONG], "신도림역": [SINDORIM]}),
        router=FakeRouter([SUBWAY, BUS]),
        weather=FakeWeather(KMA_ITEMS),
    )
    plan = await svc.plan_departure("신정역", "신도림역", ARRIVE)
    assert plan.recommended is not None
    assert plan.recommended.mode.value == "subway"  # 최소시간(19분) = 가장 늦게 출발
    # 역산: 21:00 - 19분 - 버퍼(base5+환승3=8) = 20:33
    assert plan.recommended.recommended_departure == datetime(2026, 6, 29, 20, 33)
    assert plan.recommended.buffer_min == 8
    assert plan.recommended.feasible is True
    assert {a.mode.value for a in plan.alternatives} == {"bus"}
    assert plan.weather is not None and plan.weather.precip_prob == 30


async def test_plan_unresolved_origin():
    svc = _service(
        geocoder=FakeGeocoder({"신도림역": [SINDORIM]}),  # 신정역 미해결
        router=FakeRouter([SUBWAY]),
    )
    plan = await svc.plan_departure("없는역", "신도림역", ARRIVE)
    assert "없는역" in plan.unresolved
    assert plan.recommended is None


async def test_plan_no_route():
    svc = _service(
        geocoder=FakeGeocoder({"신정역": [SINJEONG], "신도림역": [SINDORIM]}),
        router=FakeRouter([]),  # 무경로
    )
    plan = await svc.plan_departure("신정역", "신도림역", ARRIVE)
    assert plan.recommended is None and plan.alternatives == []


async def test_plan_weather_failure_degrades_to_none():
    svc = _service(
        geocoder=FakeGeocoder({"신정역": [SINJEONG], "신도림역": [SINDORIM]}),
        router=FakeRouter([SUBWAY]),
        weather=FakeWeather(exc=KmaApiError("99", "boom")),
    )
    plan = await svc.plan_departure("신정역", "신도림역", ARRIVE)
    assert plan.weather is None  # 날씨 실패는 강등, 경로는 정상
    assert plan.recommended is not None


async def test_plan_weather_budget_exceeded_degrades_but_route_survives():
    # 핫패스 날씨 예산 초과 → weather=None 강등, 경로·추천출발·디스클레이머는 정상.
    svc = _service(
        geocoder=FakeGeocoder({"신정역": [SINJEONG], "신도림역": [SINDORIM]}),
        router=FakeRouter([SUBWAY]),
        weather=FakeWeather(KMA_ITEMS, delay=0.2),
        weather_budget_s=0.02,  # 0.2s 날씨가 0.02s 예산을 초과
    )
    plan = await svc.plan_departure("신정역", "신도림역", ARRIVE)
    assert plan.weather is None
    assert plan.recommended is not None
    assert plan.recommended.recommended_departure == datetime(2026, 6, 29, 20, 33)
    assert plan.disclaimer


async def test_plan_weather_unexpected_exception_does_not_sweep_route():
    # _safe_weather가 안 잡는 예외라도 gather(return_exceptions)로 경로는 살아남는다.
    svc = _service(
        geocoder=FakeGeocoder({"신정역": [SINJEONG], "신도림역": [SINDORIM]}),
        router=FakeRouter([SUBWAY]),
        weather=FakeWeather(exc=ValueError("boom")),
    )
    plan = await svc.plan_departure("신정역", "신도림역", ARRIVE)
    assert plan.weather is None and plan.recommended is not None


async def test_get_weather_standalone_not_cut_by_hotpath_budget():
    # 단독 get_weather는 핫패스 예산을 적용하지 않아 느려도 강등 없이 반환.
    svc = _service(
        geocoder=FakeGeocoder({"신도림역": [SINDORIM]}),
        weather=FakeWeather(KMA_ITEMS, delay=0.2),
        weather_budget_s=0.02,
    )
    res = await svc.get_weather("신도림역", ARRIVE)
    assert res.weather is not None and res.weather.precip_prob == 30


async def test_plan_arrive_by_tzaware_normalized_to_kst():
    # tz-aware 입력은 KST naive로 정규화(UTC 12:00 == KST 21:00).
    svc = _service(
        geocoder=FakeGeocoder({"신정역": [SINJEONG], "신도림역": [SINDORIM]}),
        router=FakeRouter([SUBWAY]),
    )
    arrive_utc = datetime(2026, 6, 29, 12, 0, tzinfo=timezone.utc)
    plan = await svc.plan_departure("신정역", "신도림역", arrive_utc)
    assert plan.arrive_by == datetime(2026, 6, 29, 21, 0)


async def test_plan_route_note_for_night_and_lowfreq():
    # 심야·저빈도 플래그 → note 문구 생성(밤 도착이라 curate가 심야를 제거하지 않음).
    flagged = RouteInput(
        mode="bus", total_time_min=30, walk_min=5, transfer_count=1,
        first_station="A", last_station="B", night_only=True, low_frequency=True,
    )
    svc = _service(
        geocoder=FakeGeocoder({"신정역": [SINJEONG], "신도림역": [SINDORIM]}),
        router=FakeRouter([flagged]),
    )
    plan = await svc.plan_departure("신정역", "신도림역", datetime(2026, 6, 30, 2, 0))
    assert plan.recommended is not None and plan.recommended.note is not None
    assert "심야" in plan.recommended.note and "배차" in plan.recommended.note


async def test_plan_router_error_propagates():
    # 경로는 핵심 — ODsay 오류는 날씨와 독립적으로 전파(삼키지 않음).
    class BoomRouter:
        async def search_routes(self, *a, **k):
            raise OdsayApiError("500", "boom")

    svc = _service(
        geocoder=FakeGeocoder({"신정역": [SINJEONG], "신도림역": [SINDORIM]}),
        router=BoomRouter(),
        weather=FakeWeather(KMA_ITEMS),
    )
    with pytest.raises(OdsayApiError):
        await svc.plan_departure("신정역", "신도림역", ARRIVE)


async def test_plan_buffer_override():
    svc = _service(
        geocoder=FakeGeocoder({"신정역": [SINJEONG], "신도림역": [SINDORIM]}),
        router=FakeRouter([SUBWAY]),
    )
    plan = await svc.plan_departure("신정역", "신도림역", ARRIVE, buffer_minutes=15)
    # base 15 + 환승 3 = 18
    assert plan.recommended.buffer_min == 18
    assert plan.recommended.buffer_breakdown["base"] == 15


# --- get_weather ---
async def test_get_weather_resolved():
    svc = _service(
        geocoder=FakeGeocoder({"신도림역": [SINDORIM]}),
        weather=FakeWeather(KMA_ITEMS),
    )
    res = await svc.get_weather("신도림역", ARRIVE)
    assert res.place is not None and res.weather is not None
    assert res.weather.precip_prob == 30


async def test_get_weather_unresolved():
    svc = _service(geocoder=FakeGeocoder({}))
    res = await svc.get_weather("없는곳", ARRIVE)
    assert res.place is None and res.weather is None


async def test_get_weather_out_of_horizon_is_none():
    svc = _service(
        geocoder=FakeGeocoder({"신도림역": [SINDORIM]}),
        weather=FakeWeather(KMA_ITEMS),
    )
    # 예보에 없는 시각(슬롯 부재) → None(날조 금지)
    res = await svc.get_weather("신도림역", datetime(2027, 1, 1, 9, 0))
    assert res.place is not None and res.weather is None
