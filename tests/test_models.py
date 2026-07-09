"""도메인/응답 모델 테스트 (TDD: 모델보다 먼저 작성).

모든 응답에 disclaimer. plan_departure엔 ODsay 출처 표기(ToS). 좌표 x=경도/y=위도(ADR-006).
"""

from datetime import datetime, timedelta

from app.models import (
    AvailableSlot,
    CalendarSuggestion,
    DeparturePlan,
    Itinerary,
    ItineraryItem,
    PlaceRef,
    PlaceResult,
    RouteMode,
    RouteOption,
    SlotResult,
    TimelineItem,
    TimelineKind,
    WeatherResult,
)


def _assert_kst_aware(value: str) -> None:
    """JSON 직렬화된 datetime 문자열이 KST(+09:00) 오프셋을 가진 RFC 3339인지."""
    parsed = datetime.fromisoformat(value)
    assert parsed.tzinfo is not None, f"오프셋 없음(RFC 3339 date-time 위반): {value!r}"
    assert parsed.utcoffset() == timedelta(hours=9), f"KST(+09:00) 아님: {value!r}"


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


def test_route_option_transit_intervals_default_and_json():
    # 배차간격은 조언 근거용(버퍼 미사용). 기본은 빈 튜플, JSON 직렬화는 list.
    r = RouteOption(mode=RouteMode.SUBWAY, total_time_min=19, walk_min=3, transfer_count=0)
    assert r.transit_intervals == ()
    r2 = RouteOption(
        mode=RouteMode.BUS, total_time_min=25, walk_min=5, transfer_count=1,
        transit_intervals=(8, 12),
    )
    assert r2.model_dump(mode="json")["transit_intervals"] == [8, 12]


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


# 내부는 naive KST(엔진 규약)지만, JSON 응답의 datetime은 오프셋 필수(RFC 3339 date-time).
# 오프셋이 없으면 MCP outputSchema(format=date-time) 검증에서 -32602로 거부된다(라이브에서 적발).
def test_departure_plan_datetimes_serialized_with_kst_offset():
    plan = DeparturePlan(
        arrive_by=datetime(2026, 7, 2, 14, 0),
        recommended=RouteOption(
            mode=RouteMode.SUBWAY, total_time_min=19, walk_min=3, transfer_count=0,
            recommended_departure=datetime(2026, 7, 2, 13, 38),
        ),
        alternatives=[
            RouteOption(
                mode=RouteMode.BUS, total_time_min=25, walk_min=5, transfer_count=1,
                recommended_departure=datetime(2026, 7, 2, 13, 30),
            )
        ],
    )
    d = plan.model_dump(mode="json")
    _assert_kst_aware(d["arrive_by"])
    _assert_kst_aware(d["recommended"]["recommended_departure"])
    _assert_kst_aware(d["alternatives"][0]["recommended_departure"])


def test_itinerary_datetimes_serialized_with_kst_offset():
    it = Itinerary(
        items=[
            ItineraryItem(
                title="회의",
                arrive_by=datetime(2026, 7, 2, 14, 0),
                depart_from_prev_at=datetime(2026, 7, 2, 13, 20),
            )
        ]
    )
    d = it.model_dump(mode="json")
    _assert_kst_aware(d["items"][0]["arrive_by"])
    _assert_kst_aware(d["items"][0]["depart_from_prev_at"])


def test_timeline_item_datetimes_serialized_with_kst_offset():
    # TimelineItem의 start/end도 RFC 3339 KST 오프셋이어야 한다(ItineraryItem과 동일 계약).
    ti = TimelineItem(
        kind=TimelineKind.TRAVEL,
        start=datetime(2026, 7, 2, 13, 20),
        end=datetime(2026, 7, 2, 14, 0),
        place=PlaceRef(name="강남역", x=127.0, y=37.5),
    )
    d = ti.model_dump(mode="json")
    _assert_kst_aware(d["start"])
    _assert_kst_aware(d["end"])


def test_itinerary_timeline_defaults_empty():
    # timeline은 추가 필드 — 기본 빈 리스트라 need_events·기존 계약을 깨지 않는다(ADR-025 ⓕ).
    assert Itinerary().timeline == []


def test_slot_result_datetimes_serialized_with_kst_offset():
    sr = SlotResult(
        slots=[AvailableSlot(start=datetime(2026, 7, 2, 11, 0), end=datetime(2026, 7, 2, 12, 30))]
    )
    d = sr.model_dump(mode="json")
    _assert_kst_aware(d["slots"][0]["start"])
    _assert_kst_aware(d["slots"][0]["end"])


def test_output_schema_keeps_date_time_format():
    # 스키마는 여전히 date-time을 요구해야 한다(값이 오프셋을 가지므로 이제 정합).
    schema = DeparturePlan.model_json_schema()
    assert schema["properties"]["arrive_by"]["format"] == "date-time"


def test_naive_datetime_input_still_accepted():
    # 입력(호스트 LLM이 보내는 naive KST)은 그대로 받아들여야 한다(직렬화만 바뀜).
    plan = DeparturePlan(arrive_by="2026-07-02T14:00:00")
    assert plan.arrive_by == datetime(2026, 7, 2, 14, 0)


def test_briefing_fields_default_none():
    # 비서 문장은 옵션(ADR-017) — 기본은 None이라 기존 구조화 필드 계약 불변.
    assert DeparturePlan(arrive_by=datetime(2026, 7, 2, 14, 0)).briefing is None
    assert DeparturePlan(arrive_by=datetime(2026, 7, 2, 14, 0)).calendar_suggestion is None
    assert WeatherResult().briefing is None
    assert Itinerary().briefing is None
    assert SlotResult().briefing is None


def test_calendar_suggestion_datetimes_serialized_with_kst_offset():
    # 캘린더 재료의 start/end도 RFC 3339 KST 오프셋이어야 호스트가 그대로 이벤트로 쓸 수 있다.
    cs = CalendarSuggestion(
        title="이동: 신정역 → 신도림역",
        start=datetime(2026, 7, 2, 13, 38),
        end=datetime(2026, 7, 2, 14, 0),
        location="신도림역",
        memo="신정 -[수도권 2호선]- 신도림",
    )
    d = cs.model_dump(mode="json")
    _assert_kst_aware(d["start"])
    _assert_kst_aware(d["end"])
