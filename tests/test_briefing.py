"""비서 브리핑 문장 조립기 테스트 (순수 함수 — exact-string 단위 검증).

톤 규칙(CLAUDE.md/ADR-017): 존댓말, 이모지 없음, 조사-중립(동적 이름 뒤 은/는/이/가/으로 금지).
모든 수치·시각은 호출부가 준 필드 그대로(재계산 없음).
"""

from datetime import datetime

from app.engine.briefing import (
    arrival_briefing,
    departure_briefing,
    itinerary_briefing,
    last_departure_briefing,
    route_briefing,
    slot_briefing,
    weather_briefing,
)
from app.models import AvailableSlot, ItineraryItem, PlaceRef, RouteMode, RouteOption, WeatherInfo

SINDORIM = PlaceRef(name="신도림역", x=126.8912, y=37.5088)
SILLIM = PlaceRef(name="신림역", x=126.929, y=37.484)
PANGYO = PlaceRef(name="판교역", x=127.111, y=37.394)


def _route(**over):
    base = dict(
        mode=RouteMode.SUBWAY,
        total_time_min=19,
        walk_min=3,
        transfer_count=0,
        recommended_departure=datetime(2026, 6, 29, 20, 36),
        buffer_min=5,
        buffer_breakdown={"base": 5},
    )
    base.update(over)
    return RouteOption(**base)


# --- departure_briefing ---
def test_departure_briefing_basic():
    text = departure_briefing(
        destination_name="신도림역", arrive_by=datetime(2026, 6, 29, 21, 0), recommended=_route()
    )
    assert text == (
        "21:00 신도림역 도착 기준, 20:36에 나서는 걸 권해요. "
        "이동 19분에 여유 5분을 미리 잡은 시각이에요."
    )


def test_departure_briefing_josa_neutral():
    # 동적 장소명 뒤에 조사가 붙지 않는다(조사-중립 문형).
    text = departure_briefing(
        destination_name="신도림역", arrive_by=datetime(2026, 6, 29, 21, 0), recommended=_route()
    )
    assert "신도림역 도착 기준," in text
    for josa in ("신도림역은", "신도림역이", "신도림역으로", "신도림역를", "신도림역에"):
        assert josa not in text


def test_departure_briefing_headway():
    text = departure_briefing(
        destination_name="신도림역",
        arrive_by=datetime(2026, 6, 29, 21, 0),
        recommended=_route(buffer_min=20, buffer_breakdown={"base": 5, "headway": 15}),
    )
    assert text.endswith("이 시각을 놓치면 배차(약 15분)만큼 밀릴 수 있어요.")
    assert "여유 20분" in text


def test_departure_briefing_prev_day_and_night():
    text = departure_briefing(
        destination_name="신도림역",
        arrive_by=datetime(2026, 6, 30, 1, 0),
        recommended=_route(recommended_departure=datetime(2026, 6, 29, 23, 46)),
    )
    assert text == (
        "01:00 신도림역 도착 기준, 전날 23:46에 나서는 걸 권해요. "
        "이동 19분에 여유 5분을 미리 잡은 시각이에요. "
        "심야 시간대라 막차 운행 여부를 꼭 확인하세요."
    )


def test_departure_briefing_notable_rain():
    text = departure_briefing(
        destination_name="신도림역",
        arrive_by=datetime(2026, 6, 29, 21, 0),
        recommended=_route(),
        weather=WeatherInfo(fcst_time="20260629 2100", precip_prob=30, precip_type=1, sky=4, temp=26.0),
    )
    assert text.endswith("도착 시간대에 비 소식(확률 30%)이 있어요 — 우산 챙기세요.")


def test_departure_briefing_notable_heat():
    text = departure_briefing(
        destination_name="신도림역",
        arrive_by=datetime(2026, 6, 29, 21, 0),
        recommended=_route(),
        weather=WeatherInfo(fcst_time="20260629 2100", precip_prob=10, precip_type=0, sky=1, temp=35.0),
    )
    assert text.endswith("도착 시간대에 무더위예요 — 수분을 충분히 챙기세요.")


# --- arrival_briefing (정방향 도착 예측) ---
def _arr_route(**over):
    base = dict(
        mode=RouteMode.SUBWAY,
        total_time_min=19,
        walk_min=3,
        transfer_count=0,
        estimated_arrival=datetime(2026, 6, 29, 10, 24),
        buffer_min=5,
        buffer_breakdown={"base": 5},
    )
    base.update(over)
    return RouteOption(**base)


def test_arrival_briefing_basic():
    text = arrival_briefing(
        destination_name="신도림역",
        depart_at=datetime(2026, 6, 29, 10, 0),
        recommended=_arr_route(),
    )
    assert text == (
        "10:00 출발 기준, 신도림역 10:24 도착 예상이에요. "
        "이동 19분에 여유 5분을 더한 시각이에요."
    )


def test_arrival_briefing_next_day_and_night():
    text = arrival_briefing(
        destination_name="신도림역",
        depart_at=datetime(2026, 6, 29, 23, 50),
        recommended=_arr_route(estimated_arrival=datetime(2026, 6, 30, 0, 20)),
    )
    assert "신도림역 다음날 00:20 도착 예상이에요." in text
    assert text.endswith("심야 시간대라 막차 운행 여부를 꼭 확인하세요.")


def test_arrival_briefing_notable_rain():
    text = arrival_briefing(
        destination_name="신도림역",
        depart_at=datetime(2026, 6, 29, 10, 0),
        recommended=_arr_route(),
        weather=WeatherInfo(fcst_time="20260629 1000", precip_prob=60, precip_type=1, sky=4, temp=20.0),
    )
    assert text.endswith("도착 시간대에 비 소식(확률 60%)이 있어요 — 우산 챙기세요.")


# --- last_departure_briefing (막차 역산) ---
def test_last_departure_briefing_feasible():
    text = last_departure_briefing(
        deadline=datetime(2026, 6, 30, 0, 25),
        bottleneck_label="5호선",
        feasible=True,
        any_approximate=False,
    )
    assert text == (
        "막차를 놓치지 않으려면 늦어도 00:25에는 나서야 해요. "
        "가장 빡빡한 구간은 5호선이에요."
    )


def test_last_departure_briefing_approximate_note():
    text = last_departure_briefing(
        deadline=datetime(2026, 6, 30, 0, 25),
        bottleneck_label="버스 402",
        feasible=True,
        any_approximate=True,
    )
    assert "버스 구간은 기점 막차 기준이라" in text


def test_last_departure_briefing_infeasible():
    text = last_departure_briefing(
        deadline=datetime(2026, 6, 29, 23, 0),
        bottleneck_label="2호선",
        feasible=False,
        any_approximate=False,
    )
    assert "이미" in text and "막차" in text


def test_last_departure_briefing_none_when_unresolved():
    assert (
        last_departure_briefing(
            deadline=None, bottleneck_label=None, feasible=False, any_approximate=False
        )
        is None
    )


# --- itinerary_briefing ---
def _item(place, arr, dep, feasible=True, title=None):
    return ItineraryItem(
        title=title,
        place=place,
        arrive_by=arr,
        depart_from_prev_at=dep,
        leg=_route(recommended_departure=dep) if dep else None,
        feasible=feasible,
    )


def test_itinerary_briefing_first_leg_when_all_feasible():
    items = [
        _item(SILLIM, datetime(2026, 6, 30, 13, 0), datetime(2026, 6, 30, 12, 33)),
        _item(PANGYO, datetime(2026, 6, 30, 17, 0), datetime(2026, 6, 30, 16, 33)),
    ]
    text = itinerary_briefing(items, start_from_name="집")
    assert text == (
        "2건 일정 사이 이동 2구간을 검토했어요. 가장 먼저 집 → 신림역 구간은 12:33에 나서세요."
    )


def test_itinerary_briefing_highlights_tight_infeasible_leg():
    items = [
        _item(SILLIM, datetime(2026, 6, 30, 13, 0), datetime(2026, 6, 30, 12, 33)),
        _item(PANGYO, datetime(2026, 6, 30, 17, 0), datetime(2026, 6, 30, 16, 33), feasible=False),
    ]
    text = itinerary_briefing(items, start_from_name="집")
    assert text == (
        "2건 일정 사이 이동 2구간을 검토했어요. "
        "가장 빠듯한 구간: 신림역 → 판교역 — 16:33에는 나서야 해요."
    )
    # 조사-중립: 장소명 뒤 조사 없음.
    assert "판교역 —" in text and "신림역 →" in text


def test_itinerary_briefing_none_when_no_legs():
    items = [_item(SILLIM, datetime(2026, 6, 30, 13, 0), None)]
    assert itinerary_briefing(items) is None


# --- slot_briefing ---
def test_slot_briefing_single():
    slots = [AvailableSlot(start=datetime(2026, 6, 30, 11, 57), end=datetime(2026, 6, 30, 16, 33))]
    assert slot_briefing(slots, 60) == (
        "11:57~16:33 사이가 비어 있어요. 이동 시간을 감안해도 60분 일정은 충분해요."
    )


def test_slot_briefing_multiple_candidates():
    slots = [
        AvailableSlot(start=datetime(2026, 6, 30, 11, 57), end=datetime(2026, 6, 30, 16, 33)),
        AvailableSlot(start=datetime(2026, 6, 30, 18, 0), end=datetime(2026, 6, 30, 20, 0)),
    ]
    text = slot_briefing(slots, 60)
    assert text.endswith("60분 일정은 충분해요. (외 1개 후보)")


def test_slot_briefing_none_when_empty():
    assert slot_briefing([], 60) is None


# --- weather_briefing ---
def test_weather_briefing_sky_temp_and_rain():
    text = weather_briefing(
        "여의도역",
        WeatherInfo(fcst_time="20260629 2100", precip_prob=30, precip_type=1, sky=4, temp=26.0),
    )
    assert text == "여의도역 6/29 21시 기준 흐림, 26도예요. 비 소식(확률 30%)이 있어요 — 우산 챙기세요."


def test_weather_briefing_unremarkable_no_advice():
    text = weather_briefing(
        "여의도역",
        WeatherInfo(fcst_time="20260629 2100", precip_prob=30, precip_type=0, sky=1, temp=26.0),
    )
    assert text == "여의도역 6/29 21시 기준 맑음, 26도예요."


def test_weather_briefing_sky_missing_uses_reduced_form():
    text = weather_briefing(
        "여의도역",
        WeatherInfo(fcst_time="20260701 1400", precip_prob=None, precip_type=None, sky=None, temp=33.0),
    )
    assert text == "여의도역 7/1 14시 기준 기온 33도예요. 무더위예요 — 수분을 충분히 챙기세요."


# --- route_briefing (동선 추천, ADR-030) ---
def test_route_briefing_full():
    text = route_briefing(
        ["성수 카페", "더현대서울", "잠실"],
        first_depart=datetime(2026, 7, 8, 10, 0),
        total_travel_min=50,
        feasible=True,
    )
    assert text == "성수 카페 → 더현대서울 → 잠실 순서를 추천해요. 10:00에 나서면 좋아요. 이동은 총 약 50분이에요."


def test_route_briefing_infeasible_adds_advice():
    text = route_briefing(
        ["A", "B"], first_depart=None, total_travel_min=None, feasible=False
    )
    assert text == "A → B 순서를 추천해요. 다만 일정이 빠듯하니 방문 수나 체류 시간을 조정해 보세요."


def test_route_briefing_empty_is_none():
    assert route_briefing([], first_depart=None, total_travel_min=None, feasible=True) is None


def test_route_briefing_no_start_uses_first_visit_no_departure():
    # start_from 없으면 '나서면'(거짓 출발) 대신 '가장 먼저 {A}부터 방문' — 시각 주장 안 함.
    text = route_briefing(
        ["성수역", "여의도역"], has_start=False,
        first_depart=datetime(2026, 7, 8, 10, 0), total_travel_min=30, feasible=True,
    )
    assert text == "성수역 → 여의도역 순서를 추천해요. 가장 먼저 성수역부터 방문하는 순서가 좋아요. 이동은 총 약 30분이에요."
    assert "나서면" not in text  # 출발 표현 제거


def test_route_briefing_with_start_keeps_departure_phrase():
    text = route_briefing(
        ["성수역", "여의도역"], has_start=True,
        first_depart=datetime(2026, 7, 8, 10, 0), total_travel_min=30, feasible=True,
    )
    assert "10:00에 나서면 좋아요." in text
    assert "가장 먼저" not in text
