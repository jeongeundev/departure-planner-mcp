"""막차 역산 엔진 테스트 (TDD: 구현보다 먼저).

- day_code: 요일 → ODsay DAY 코드(월–금=1/토=2/일=3, 공휴일 미반영).
- service_date: 새벽(cutoff 이전) 질의는 전날 운행일 기준.
- parse_timetable_time: "00:40:50"(새벽)·"24:05"(24시간+) → 자정 넘김 정규화.
- compute_last_departure: min_i(막차_i − 누적_i) − 버퍼. 한 구간이라도 미해소면 deadline=None.
순수 로직 — 외부 의존 없음.
"""

from datetime import date, datetime

from app.engine.last_train import (
    LegConstraint,
    compute_last_departure,
    day_code,
    parse_timetable_time,
    service_date,
)


# --- day_code (월–금=1/토=2/일=3) ---
def test_day_code_weekday():
    assert day_code(date(2026, 7, 13)) == 1  # 월요일


def test_day_code_friday_is_weekday():
    assert day_code(date(2026, 7, 17)) == 1  # 금요일


def test_day_code_saturday():
    assert day_code(date(2026, 7, 18)) == 2


def test_day_code_sunday():
    assert day_code(date(2026, 7, 19)) == 3


# --- service_date (새벽 cutoff 이전은 전날 운행일) ---
def test_service_date_evening_is_same_day():
    assert service_date(datetime(2026, 7, 13, 22, 0)) == date(2026, 7, 13)


def test_service_date_after_midnight_is_previous_day():
    # 화요일 00:20의 막차 질의는 월요일 운행일 시간표를 봐야 한다.
    assert service_date(datetime(2026, 7, 14, 0, 20)) == date(2026, 7, 13)


def test_service_date_at_cutoff_is_same_day():
    assert service_date(datetime(2026, 7, 14, 4, 0)) == date(2026, 7, 14)


# --- parse_timetable_time (자정 넘김) ---
def test_parse_after_midnight_hhmmss():
    # 운행일 월요일, 막차 "00:40:50" → 화요일 새벽(자정 넘김).
    got = parse_timetable_time(date(2026, 7, 13), "00:40:50")
    assert got == datetime(2026, 7, 14, 0, 40, 50)


def test_parse_24_hour_plus_hhmm():
    # 버스 "24:05" = 익일 00:05.
    got = parse_timetable_time(date(2026, 7, 13), "24:05")
    assert got == datetime(2026, 7, 14, 0, 5)


def test_parse_25_hour_hhmmss():
    got = parse_timetable_time(date(2026, 7, 13), "25:10:00")
    assert got == datetime(2026, 7, 14, 1, 10)


def test_parse_daytime_same_day():
    # 첫차 "05:42"는 운행일 당일.
    got = parse_timetable_time(date(2026, 7, 13), "05:42")
    assert got == datetime(2026, 7, 13, 5, 42)


# --- compute_last_departure (min-제약 역산) ---
def _c(label, last, cumulative, approximate=False, source="subwayPathSchedule"):
    return LegConstraint(
        label=label,
        boarding_point=label,
        last_time=last,
        cumulative_min=cumulative,
        approximate=approximate,
        source=source,
    )


def test_single_constraint_deadline():
    # 막차 00:40 − 누적 8분 − 버퍼 5분 = 00:27.
    c = _c("5호선", datetime(2026, 7, 14, 0, 40), 8)
    res = compute_last_departure([c], buffer_total=5)
    assert res.deadline == datetime(2026, 7, 14, 0, 27)
    assert res.bottleneck_index == 0
    assert res.any_unresolved is False


def test_min_constraint_wins_not_last_leg():
    # 마지막 구간이 아니라 가장 빡빡한(latest_departure 최소) 구간이 제약.
    # leg0: 막차 01:00 − 누적 0 = 01:00 / leg1: 막차 00:50 − 누적 20 = 00:30(더 빡빡).
    c0 = _c("2호선", datetime(2026, 7, 14, 1, 0), 0)
    c1 = _c("5호선", datetime(2026, 7, 14, 0, 50), 20)
    res = compute_last_departure([c0, c1], buffer_total=5)
    assert res.bottleneck_index == 1
    assert res.deadline == datetime(2026, 7, 14, 0, 25)  # 00:30 − 5


def test_unresolved_leg_forces_none_deadline():
    # 한 구간이라도 막차 미해소면 deadline=None(미해소 구간이 min을 지배할 수 있음).
    c0 = _c("2호선", datetime(2026, 7, 14, 1, 0), 0)
    c1 = _c("버스 402", None, 20, approximate=True, source=None)
    res = compute_last_departure([c0, c1], buffer_total=5)
    assert res.deadline is None
    assert res.bottleneck_index is None
    assert res.any_unresolved is True


def test_any_approximate_flag():
    c0 = _c("2호선", datetime(2026, 7, 14, 1, 0), 0)
    c1 = _c("버스 402", datetime(2026, 7, 14, 0, 5), 10, approximate=True, source="busLaneDetail")
    res = compute_last_departure([c0, c1], buffer_total=5)
    assert res.any_approximate is True
    assert res.deadline is not None  # 근사여도 해소는 됨


def test_per_leg_latest_departures_exposed():
    c0 = _c("2호선", datetime(2026, 7, 14, 1, 0), 0)
    c1 = _c("5호선", datetime(2026, 7, 14, 0, 50), 20)
    res = compute_last_departure([c0, c1], buffer_total=5)
    assert res.outcomes[0].latest_departure == datetime(2026, 7, 14, 1, 0)
    assert res.outcomes[1].latest_departure == datetime(2026, 7, 14, 0, 30)
