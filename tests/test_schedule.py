"""역산·경로 큐레이션·순위 엔진 테스트 (TDD: 구현보다 먼저).

reverse_departure: 도착 − 소요 − 버퍼.
curate_routes: 최소시간/최소환승/최소도보 대표 + 심야/시간대 후처리(ADR-008).
rank_routes + recommend: feasible(출발>=now), 추천=최늦 실현가능(동점 환승 적은 순).
순수 로직 — 외부 의존 없음.
"""

from datetime import datetime, timedelta

from app.engine.schedule import (
    RouteInput,
    RouteLeg,
    curate_routes,
    forward_arrival,
    forward_timing_summary,
    rank_routes,
    rank_routes_forward,
    recommend,
    recommend_forward,
    reverse_departure,
    timing_summary,
)

SUBWAY = RouteInput(mode="subway", total_time_min=18, walk_min=9, transfer_count=0)
MIXED = RouteInput(mode="mixed", total_time_min=20, walk_min=6, transfer_count=1)
BUS = RouteInput(mode="bus", total_time_min=32, walk_min=12, transfer_count=0)
NIGHT = RouteInput(mode="bus", total_time_min=25, walk_min=8, transfer_count=0, night_only=True)


# --- reverse_departure ---
def test_reverse_departure_basic():
    assert reverse_departure(datetime(2026, 6, 29, 14, 0), 18, 5) == datetime(2026, 6, 29, 13, 37)


def test_reverse_departure_crosses_midnight():
    assert reverse_departure(datetime(2026, 6, 29, 0, 10), 30, 10) == datetime(2026, 6, 28, 23, 30)


# --- rank_routes / recommend ---
def test_feasible_false_when_departure_past():
    now = datetime(2026, 6, 29, 13, 50)
    arrive = datetime(2026, 6, 29, 14, 0)  # subway 출발 13:37 < now → 불가
    ranked = {r.route.mode: r for r in rank_routes(now, arrive, [SUBWAY])}
    assert ranked["subway"].feasible is False


def test_recommend_is_latest_feasible():
    now = datetime(2026, 6, 29, 13, 0)
    arrive = datetime(2026, 6, 29, 14, 0)
    rec = recommend(rank_routes(now, arrive, [SUBWAY, BUS]))
    assert rec.route.mode == "subway"  # 18분이 가장 늦게 출발 가능


def test_recommend_none_when_all_past():
    now = datetime(2026, 6, 29, 13, 59)
    arrive = datetime(2026, 6, 29, 14, 0)
    assert recommend(rank_routes(now, arrive, [SUBWAY, BUS])) is None


def test_rank_routes_applies_interval_headway():
    # RouteInput의 배차간격이 버퍼(배차대기)로 반영된다(첫차 15분 배차 → base+15).
    now = datetime(2026, 6, 29, 13, 0)
    arrive = datetime(2026, 6, 29, 14, 0)
    low = RouteInput(
        mode="subway", total_time_min=18, walk_min=9, transfer_count=0, transit_intervals=(15,)
    )
    ranked = rank_routes(now, arrive, [low])[0]
    assert ranked.buffer_min == 5 + 15


# --- curate_routes ---
def test_curate_drops_night_only_for_daytime():
    out = curate_routes(datetime(2026, 6, 29, 14, 0), [SUBWAY, MIXED, BUS, NIGHT])
    assert NIGHT not in [r for r, _ in out]


def test_curate_keeps_night_only_for_night_arrival():
    out = curate_routes(datetime(2026, 6, 29, 1, 0), [NIGHT])
    assert NIGHT in [r for r, _ in out]


def test_curate_picks_distinct_min_time_and_min_walk():
    out = curate_routes(datetime(2026, 6, 29, 14, 0), [SUBWAY, MIXED, BUS])
    routes = [r for r, _ in out]
    assert SUBWAY in routes and MIXED in routes  # 최소시간=subway, 최소도보=mixed
    assert len(routes) == len(set(routes))  # 중복 없음


def test_curate_labels_each_representative():
    # 대표별 카테고리 라벨: subway=최소시간, mixed=최소도보, bus/subway 환승 경쟁.
    out = curate_routes(datetime(2026, 6, 29, 14, 0), [SUBWAY, MIXED, BUS])
    labels = {r: set(ls) for r, ls in out}
    assert "fastest" in labels[SUBWAY]  # 18분 최소시간
    assert "least_walking" in labels[MIXED]  # walk 6 최소도보


def test_curate_route_can_carry_multiple_labels():
    # 한 경로가 최소시간·최소환승·최소도보를 모두 겸하면 라벨 3개, 그 경로는 한 번만 실림.
    solo = RouteInput(mode="subway", total_time_min=15, walk_min=3, transfer_count=0)
    out = curate_routes(datetime(2026, 6, 29, 14, 0), [solo])
    assert len(out) == 1
    route, labels = out[0]
    assert route is solo
    assert set(labels) == {"fastest", "fewest_transfers", "least_walking"}


# --- timing_summary ---
def test_timing_summary_base_only_omits_parens():
    s = timing_summary(
        datetime(2026, 6, 29, 21, 0), datetime(2026, 6, 29, 20, 36), 19, 5, {"base": 5}
    )
    assert s == "21:00 도착 - 이동 19분 - 여유 5분 = 20:36 출발"


def test_timing_summary_breaks_down_headway():
    s = timing_summary(
        datetime(2026, 6, 29, 21, 0),
        datetime(2026, 6, 29, 20, 21),
        19,
        20,
        {"base": 5, "headway": 15},
    )
    assert s == "21:00 도착 - 이동 19분 - 여유 20분(기본 5 + 배차 대기 15) = 20:21 출발"


def test_timing_summary_transfer_breakdown_label():
    s = timing_summary(
        datetime(2026, 6, 29, 21, 0),
        datetime(2026, 6, 29, 20, 24),
        28,
        8,
        {"base": 5, "transfer": 3},
    )
    assert s == "21:00 도착 - 이동 28분 - 여유 8분(기본 5 + 환승 3) = 20:24 출발"


def test_timing_summary_prefixes_prev_day_on_midnight_cross():
    s = timing_summary(
        datetime(2026, 6, 30, 0, 10), datetime(2026, 6, 29, 23, 40), 20, 10, {"base": 10}
    )
    assert s == "00:10 도착 - 이동 20분 - 여유 10분 = 전날 23:40 출발"


# --- forward (정방향 도착 예측) ---
def test_forward_arrival_basic():
    # 출발 10:00 + 버퍼 5 + 이동 19 = 10:24 도착.
    assert forward_arrival(datetime(2026, 6, 29, 10, 0), 19, 5) == datetime(2026, 6, 29, 10, 24)


def test_rank_routes_forward_applies_interval_headway():
    depart = datetime(2026, 6, 29, 10, 0)
    low = RouteInput(
        mode="subway", total_time_min=18, walk_min=9, transfer_count=0, transit_intervals=(15,)
    )
    ranked = rank_routes_forward(depart, [low])[0]
    assert ranked.buffer_min == 5 + 15
    assert ranked.arrival == depart + timedelta(minutes=18 + 20)


def test_recommend_forward_is_earliest_arrival():
    depart = datetime(2026, 6, 29, 10, 0)
    rec = recommend_forward(rank_routes_forward(depart, [SUBWAY, BUS]))
    assert rec.route.mode == "subway"  # 18분이 가장 이르게 도착


def test_recommend_forward_none_when_empty():
    assert recommend_forward([]) is None


def test_forward_timing_summary_base_only():
    # 정방향은 가산식(출발 + 이동 + 예상 대기·접근 = 도착), '여유'가 아니라 예상 소요다(ADR-034).
    s = forward_timing_summary(
        datetime(2026, 6, 29, 10, 0), datetime(2026, 6, 29, 10, 24), 19, 5, {"base": 5}
    )
    assert s == "10:00 출발 + 이동 19분 + 예상 대기·접근 5분 = 10:24 도착"


def test_forward_timing_summary_breaks_down_headway():
    s = forward_timing_summary(
        datetime(2026, 6, 29, 10, 0),
        datetime(2026, 6, 29, 10, 43),
        18,
        20,
        {"base": 5, "headway": 15},
    )
    assert s == "10:00 출발 + 이동 18분 + 예상 대기·접근 20분(접근 5 + 대기 15) = 10:43 도착"


def test_forward_timing_summary_marks_next_day_on_midnight_cross():
    s = forward_timing_summary(
        datetime(2026, 6, 29, 23, 50), datetime(2026, 6, 30, 0, 20), 20, 10, {"base": 10}
    )
    assert s == "23:50 출발 + 이동 20분 + 예상 대기·접근 10분 = 다음날 00:20 도착"


# --- RouteLeg (막차 역산용 구간 정보) ---
def test_route_input_legs_default_empty():
    assert SUBWAY.legs == ()


def test_route_leg_carries_ids():
    leg = RouteLeg(kind="subway", section_time_min=11, start_id=264, end_id=234, way_code=1)
    assert leg.start_id == 264 and leg.end_id == 234 and leg.way_code == 1
