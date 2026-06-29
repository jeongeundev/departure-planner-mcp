"""도메인/응답 모델 테스트 (TDD: 모델보다 먼저 작성).

모든 응답에 disclaimer. plan_departure엔 ODsay 출처 표기(ToS). 좌표 x=경도/y=위도(ADR-006).
"""

from datetime import datetime

from app.models import (
    DeparturePlan,
    PlaceRef,
    PlaceResult,
    RouteMode,
    RouteOption,
    WeatherResult,
)


def test_route_mode_values():
    assert {m.value for m in RouteMode} == {"subway", "bus", "mixed"}


def test_place_ref_x_is_longitude_y_is_latitude():
    p = PlaceRef(name="신도림역", x=126.8912, y=37.5088)
    assert p.x > p.y  # 경도(126) > 위도(37) — swap 안전장치


def test_all_responses_have_disclaimer():
    assert PlaceResult(query="강남").disclaimer
    assert WeatherResult().disclaimer
    assert DeparturePlan(arrive_by=datetime(2026, 6, 29, 14, 0)).disclaimer


def test_departure_plan_credits_odsay():
    assert "ODsay" in DeparturePlan(arrive_by=datetime(2026, 6, 29, 14, 0)).disclaimer


def test_defaults_are_safe_empty():
    plan = DeparturePlan(arrive_by=datetime(2026, 6, 29, 14, 0))
    assert plan.recommended is None
    assert plan.alternatives == []
    assert plan.weather is None
    assert plan.unresolved == []


def test_route_option_serializes():
    r = RouteOption(
        mode=RouteMode.SUBWAY,
        total_time_min=18,
        walk_min=9,
        transfer_count=0,
        recommended_departure=datetime(2026, 6, 29, 13, 37),
    )
    dumped = r.model_dump()
    assert dumped["mode"] == "subway"
    assert dumped["total_time_min"] == 18
