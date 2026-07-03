"""역산·경로 큐레이션·순위 엔진 테스트 (TDD: 구현보다 먼저).

reverse_departure: 도착 − 소요 − 버퍼.
curate_routes: 최소시간/최소환승/최소도보 대표 + 심야/시간대 후처리(ADR-008).
rank_routes + recommend: feasible(출발>=now), 추천=최늦 실현가능(동점 환승 적은 순).
순수 로직 — 외부 의존 없음.
"""

from datetime import datetime

from app.engine.schedule import (
    RouteInput,
    curate_routes,
    rank_routes,
    recommend,
    reverse_departure,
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
    assert NIGHT not in out


def test_curate_keeps_night_only_for_night_arrival():
    out = curate_routes(datetime(2026, 6, 29, 1, 0), [NIGHT])
    assert NIGHT in out


def test_curate_picks_distinct_min_time_and_min_walk():
    out = curate_routes(datetime(2026, 6, 29, 14, 0), [SUBWAY, MIXED, BUS])
    assert SUBWAY in out and MIXED in out  # 최소시간=subway, 최소도보=mixed
    assert len(out) == len(set(out))  # 중복 없음
