"""첫-leg 실시간 방향 매칭·출발 타이밍 문구 순수 로직 테스트(ADR-035).

방향 매칭 규칙(라이브 실측 2026-07-13): 실시간 열차의 방면역(trainLineNm)이 우리 경유역
목록에 있으면 우리 방향. 순환선(내/외선)·상하행 모두 동일 규칙(외부 노선 테이블 불요).
"""
from app.engine.realtime import (
    BusArrival,
    SubwayArrival,
    bus_departure_guidance,
    departure_guidance,
    match_next_trains,
    parse_bus_arrival_seconds,
)


def _arr(toward, wait, msg="", line="1002"):
    return SubwayArrival(line_id=line, toward=toward, headsign=f"성수행 - {toward}방면",
                         terminal="성수", wait_seconds=wait, msg=msg, data_time="2026-07-13 08:25:06")


# 강남→잠실 경유역: 승차(강남) 이후 = 역삼·선릉·삼성·종합운동장·잠실새내·잠실
NEXT = ("역삼", "선릉", "삼성", "종합운동장", "잠실새내", "잠실")


def test_match_picks_our_direction_by_bound_station():
    arrivals = [
        _arr("교대", 60),      # 반대 방향(내선) — 교대는 경유역 아님
        _arr("역삼", 180),     # 우리 방향(외선) — 역삼 ∈ NEXT
        _arr("역삼", 600),     # 우리 방향 다음 열차
    ]
    ours = match_next_trains(NEXT, arrivals)
    assert [a.wait_seconds for a in ours] == [180, 600]  # 우리 방향만, 이른 순


def test_match_excludes_other_lines_and_missing_toward():
    arrivals = [
        _arr("신논현", 30, line="1077"),  # 신분당 — 방면역이 경유역 아님
        _arr(None, 60),                    # 방면 파싱 실패
        _arr("선릉", 240),                 # 우리 방향
    ]
    ours = match_next_trains(NEXT, arrivals)
    assert len(ours) == 1 and ours[0].toward == "선릉"


def test_match_empty_when_no_direction_match():
    # 방면역이 전부 우리 경유역 밖 → 매칭 없음(degrade 신호)
    assert match_next_trains(NEXT, [_arr("교대", 60), _arr("서초", 120)]) == []


def test_guidance_single_train_uses_message():
    ours = [_arr("역삼", 270, msg="4분 30초 후")]
    g = departure_guidance(ours, line_label="수도권 2호선", boarding="강남")
    assert "강남" in g and "2호선" in g
    assert "4분 30초 후" in g or "4분" in g  # 실시간 메시지/분 반영


def test_guidance_two_trains_notes_next_wait():
    ours = [_arr("역삼", 120, msg="2분 후"), _arr("역삼", 480, msg="8분 후")]
    g = departure_guidance(ours, line_label="수도권 2호선", boarding="강남")
    # 다음 열차 + 놓쳤을 때 대기(약 6분) 안내로 '지금 나갈지' 판단 지원
    assert "6분" in g or "그다음" in g


def test_guidance_none_when_no_trains():
    assert departure_guidance([], line_label="수도권 2호선", boarding="강남") is None


# --- 버스 실시간(ADR-035) ---
def test_parse_bus_arrival_seconds():
    assert parse_bus_arrival_seconds("8분44초후[4번째 전]") == 524
    assert parse_bus_arrival_seconds("13분후[5번째 전]") == 780
    assert parse_bus_arrival_seconds("곧 도착") == 0
    assert parse_bus_arrival_seconds("운행종료") is None  # 막차 끊김 → 실시간 신호 없음
    assert parse_bus_arrival_seconds("출발대기") is None
    assert parse_bus_arrival_seconds(None) is None
    assert parse_bus_arrival_seconds("") is None


def _bus_arr(msg, following=None, is_last=False):
    return BusArrival(bus_route_id="100100047", route_name="271",
                      arrival_message=msg, is_last=is_last, following_message=following)


def test_bus_guidance_next_and_following():
    g = bus_departure_guidance(_bus_arr("8분44초후[4번째 전]", following="15분후[7번째 전]"), boarding="신도림역")
    assert "신도림역" in g and "271번 버스" in g
    assert "8분44초후" in g and "그다음" in g


def test_bus_guidance_marks_last_bus():
    g = bus_departure_guidance(_bus_arr("곧 도착", is_last=True), boarding="신도림역")
    assert "막차" in g


def test_bus_guidance_none_when_no_message():
    assert bus_departure_guidance(_bus_arr(None), boarding="신도림역") is None
