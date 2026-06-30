"""일정 체이닝·빈틈 엔진 테스트 (순수 로직, 외부 의존 0).

build_itinerary: 구간별 역산 출발시각 + 실현가능성(과거/직전일정 충돌).
find_slots: 인접 일정 사이 이동·버퍼 역산한 약속 가능 창.
"""

from datetime import datetime

from app.engine.itinerary import (
    GapInput,
    LegInput,
    build_itinerary,
    find_slots,
)

NOW = datetime(2026, 6, 30, 8, 0)  # 고정 시계(KST naive)


def test_chains_two_legs_with_start_from():
    # 집→13:00 신림(이동45,환승0), 신림(~14:00)→17:00 판교(이동70,환승1)
    legs = [
        LegInput(arrive_by=datetime(2026, 6, 30, 13, 0), end=datetime(2026, 6, 30, 14, 0),
                 travel_min=45, transfer_count=0),
        LegInput(arrive_by=datetime(2026, 6, 30, 17, 0), end=None,
                 travel_min=70, transfer_count=1),
    ]
    out = build_itinerary(legs, NOW)
    # leg0: 13:00 − 45 − base5 = 12:10
    assert out[0].depart_at == datetime(2026, 6, 30, 12, 10)
    assert out[0].buffer_min == 5 and out[0].feasible is True
    # leg1: 17:00 − 70 − (base5+환승3=8) = 15:42, 직전 end 14:00 이후라 OK
    assert out[1].depart_at == datetime(2026, 6, 30, 15, 42)
    assert out[1].buffer_min == 8 and out[1].feasible is True
    assert out[1].note is None


def test_conflict_when_depart_before_prev_end():
    # A는 16:00 종료, B는 16:30 시작(이동70) → 출발 15:12 < 16:00 = 충돌
    legs = [
        LegInput(arrive_by=datetime(2026, 6, 30, 15, 0), end=datetime(2026, 6, 30, 16, 0),
                 travel_min=10, transfer_count=0),
        LegInput(arrive_by=datetime(2026, 6, 30, 16, 30), end=None,
                 travel_min=70, transfer_count=0),
    ]
    out = build_itinerary(legs, NOW)
    assert out[1].feasible is False
    assert out[1].note is not None and "겹" in out[1].note


def test_past_departure_infeasible():
    legs = [
        LegInput(arrive_by=datetime(2026, 6, 30, 8, 30), end=None, travel_min=60, transfer_count=0),
    ]
    out = build_itinerary(legs, NOW)  # 8:30 − 65 = 7:25 < now 8:00
    assert out[0].feasible is False
    assert out[0].note is not None and "지났" in out[0].note


def test_no_leg_when_travel_none():
    # location 없는 이벤트(travel_min None) = 시간 블록, leg 없음
    legs = [LegInput(arrive_by=datetime(2026, 6, 30, 12, 0), end=datetime(2026, 6, 30, 13, 0),
                     travel_min=None, transfer_count=0)]
    out = build_itinerary(legs, NOW)
    assert out[0].depart_at is None and out[0].feasible is True and out[0].note is None


def test_no_conflict_check_when_prev_end_unknown():
    # 직전 이벤트 end 미상 → 충돌검사 생략(과거 아니면 feasible)
    legs = [
        LegInput(arrive_by=datetime(2026, 6, 30, 12, 0), end=None, travel_min=20, transfer_count=0),
        LegInput(arrive_by=datetime(2026, 6, 30, 12, 30), end=None, travel_min=20, transfer_count=0),
    ]
    out = build_itinerary(legs, NOW)
    # leg1: 12:30 − 25 = 12:05, prev end 미상이라 충돌검사 안 함 → feasible
    assert out[1].feasible is True and out[1].note is None


def test_find_slot_between_events():
    # 강남 11:30 종료 → 신림(이동30,환승0) ~ 판교(이동65,환승1) 17:00 시작, 60분 약속
    gaps = [GapInput(prev_end=datetime(2026, 6, 30, 11, 30), next_start=datetime(2026, 6, 30, 17, 0),
                     travel_in_min=30, transfers_in=0, travel_out_min=65, transfers_out=1)]
    slots = find_slots(gaps, duration_min=60)
    assert len(slots) == 1
    # start = 11:30 + 30 + base5 = 12:05 ; end = 17:00 − 65 − (base5+환승3=8) = 15:47
    assert slots[0].start == datetime(2026, 6, 30, 12, 5)
    assert slots[0].end == datetime(2026, 6, 30, 15, 47)


def test_no_slot_when_window_shorter_than_duration():
    gaps = [GapInput(prev_end=datetime(2026, 6, 30, 13, 0), next_start=datetime(2026, 6, 30, 14, 0),
                     travel_in_min=20, transfers_in=0, travel_out_min=20, transfers_out=0)]
    # 창 = 13:25 ~ 13:35 = 10분 < 60분 → 슬롯 없음
    assert find_slots(gaps, duration_min=60) == []


def test_slot_excluded_when_travel_unresolved():
    gaps = [GapInput(prev_end=datetime(2026, 6, 30, 11, 0), next_start=datetime(2026, 6, 30, 17, 0),
                     travel_in_min=None, transfers_in=0, travel_out_min=65, transfers_out=0)]
    assert find_slots(gaps, duration_min=30) == []
