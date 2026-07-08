"""동선 최적화 엔진 테스트 (app/engine/routing.py — 순수 로직, 외부 의존 0).

plan_route_schedule의 알고리즘 코어를 직접 검증한다:
- haversine_km: 두 좌표 직선거리(순서 후보 프리필터용, 외부 콜 0)
- candidate_orders: 전 순열 하버사인 총거리 top-K(결정론적 타이브레이크)
- edge_union: top-K 순서의 유향 간선 합집합 + 콜 예산 트리밍(top-1 보존)
- rank_orders: 실측 이동시간으로 재평가(하버사인 순위를 뒤집을 수 있음)
- chain_schedule: 전방 체이닝(도착 = 출발 + 여유 + 이동), 버퍼 분해 설명 가능
"""

from datetime import datetime

from app.engine.buffer import compute_buffer
from app.engine.itinerary import PAST_DEPARTURE_NOTE
from app.engine.routing import (
    END,
    FINISH_BY_NOTE,
    NO_ROUTE_NOTE,
    START,
    ChainLeg,
    Point,
    candidate_orders,
    chain_schedule,
    edge_union,
    haversine_km,
    order_edges,
    rank_orders,
)

# 서울 근방 좌표(x=경도, y=위도). 경도만 벌려 거리 순서를 예측 가능하게.
S = Point(x=127.00, y=37.50)  # 시작 앵커
A = Point(x=127.01, y=37.50)  # S에서 가장 가까움
B = Point(x=127.05, y=37.50)
C = Point(x=127.10, y=37.50)  # 가장 멂
VISITS = [A, B, C]  # 인덱스 0=A, 1=B, 2=C


# --- haversine_km ---
def test_haversine_known_distance():
    # 강남역(127.0276,37.4979) ~ 잠실역(127.1000,37.5133): 대략 6~7km.
    d = haversine_km(Point(x=127.0276, y=37.4979), Point(x=127.1000, y=37.5133))
    assert 6.0 < d < 7.5


def test_haversine_symmetric_and_zero():
    assert haversine_km(A, B) == haversine_km(B, A)
    assert haversine_km(A, A) == 0.0


# --- candidate_orders ---
def test_candidate_orders_no_anchor_top1_is_ascending_line():
    # 앵커 없음: A-B-C 일직선이라 (0,1,2)와 역순 (2,1,0) 총거리 동일(대칭).
    # 타이브레이크(사전순)로 (0,1,2)가 top-1.
    cands = candidate_orders(VISITS, k=3)
    assert cands[0].order == (0, 1, 2)
    # 대칭이라 상위 둘의 거리 동일
    assert abs(cands[0].heuristic_km - cands[1].heuristic_km) < 1e-9
    assert cands[1].order == (2, 1, 0)


def test_candidate_orders_with_start_prefers_nearest_first():
    # S에서 출발: S→A→B→C가 최단(A가 S에 가장 가까움, 단조 증가).
    cands = candidate_orders(VISITS, start=S, k=6)
    assert cands[0].order == (0, 1, 2)
    # 역순 S→C→B→A는 왕복이 길어 top-1 아님
    assert cands[0].heuristic_km < cands[-1].heuristic_km


def test_candidate_orders_with_start_and_end():
    # S 출발, S로 복귀(end=S): 순서마다 S→..→S 총거리. 결정론적 top-K.
    cands = candidate_orders(VISITS, start=S, end=S, k=2)
    assert len(cands) == 2
    # 총거리 오름차순 정렬
    assert cands[0].heuristic_km <= cands[1].heuristic_km


def test_candidate_orders_k_larger_than_permutations_safe():
    cands = candidate_orders([A, B], k=99)
    assert len(cands) == 2  # 2! = 2, k로 잘리지 않음
    assert {c.order for c in cands} == {(0, 1), (1, 0)}


def test_candidate_orders_deterministic_tiebreak():
    # 동일 입력 → 동일 출력(정렬 안정성).
    a = candidate_orders(VISITS, start=S, k=3)
    b = candidate_orders(VISITS, start=S, k=3)
    assert [c.order for c in a] == [c.order for c in b]


# --- order_edges ---
def test_order_edges_with_and_without_anchors():
    assert order_edges((0, 1, 2), has_start=False, has_end=False) == [(0, 1), (1, 2)]
    assert order_edges((0, 1, 2), has_start=True, has_end=False) == [
        (START, 0),
        (0, 1),
        (1, 2),
    ]
    assert order_edges((0, 1, 2), has_start=True, has_end=True) == [
        (START, 0),
        (0, 1),
        (1, 2),
        (2, END),
    ]


# --- edge_union ---
def test_edge_union_dedups_shared_edges():
    # (0,1,2)와 (0,1) 다른 순서가 공유 간선 (0,1)을 한 번만.
    c012 = candidate_orders(VISITS, k=1)  # (0,1,2)
    # 인위적으로 두 후보를 만들어 합집합 검증
    from app.engine.routing import OrderCandidate

    cands = [OrderCandidate(order=(0, 1, 2), heuristic_km=1.0),
             OrderCandidate(order=(0, 1), heuristic_km=2.0)]
    accepted, edges = edge_union(cands, has_start=False, has_end=False, max_edges=16)
    assert edges == [(0, 1), (1, 2)]  # (0,1) 중복 제거
    assert len(accepted) == 2
    assert c012[0].order == (0, 1, 2)


def test_edge_union_budget_trims_lower_candidates_but_keeps_top1():
    from app.engine.routing import OrderCandidate

    # 서로 간선을 공유하지 않는 두 후보. 예산 3이면 top-1(간선 2개)만.
    cands = [
        OrderCandidate(order=(0, 1, 2), heuristic_km=1.0),  # 간선 (0,1),(1,2)
        OrderCandidate(order=(2, 0, 1), heuristic_km=2.0),  # 간선 (2,0),(0,1)? 일부 신규
    ]
    accepted, edges = edge_union(cands, has_start=False, has_end=False, max_edges=3)
    # top-1은 항상. 두 번째 후보의 신규 간선을 더하면 예산 초과 → 제외.
    assert accepted[0].order == (0, 1, 2)
    assert len(edges) <= 3


def test_edge_union_top1_always_included_even_over_budget():
    from app.engine.routing import OrderCandidate

    # top-1 간선 수가 예산을 넘어도 top-1은 포함(설계 불변식).
    cands = [OrderCandidate(order=(0, 1, 2, 3), heuristic_km=1.0)]  # 간선 3개
    accepted, edges = edge_union(cands, has_start=False, has_end=False, max_edges=2)
    assert accepted[0].order == (0, 1, 2, 3)
    assert len(edges) == 3  # top-1 예외


# --- rank_orders ---
def test_rank_orders_measured_overrides_heuristic():
    from app.engine.routing import OrderCandidate

    # 하버사인 top-1은 (0,1,2)지만 실측상 (0,2,1)이 총 이동 더 짧으면 재정렬.
    cands = [
        OrderCandidate(order=(0, 1, 2), heuristic_km=1.0),
        OrderCandidate(order=(0, 2, 1), heuristic_km=2.0),
    ]
    travel = {
        (0, 1): 40, (1, 2): 40,  # (0,1,2) 합 80
        (0, 2): 10, (2, 1): 10,  # (0,2,1) 합 20
    }
    ranked = rank_orders(cands, travel, has_start=False, has_end=False)
    assert ranked[0].order == (0, 2, 1)  # 실측이 하버사인 순위를 뒤집음
    assert ranked[0].total_travel_min == 20
    assert ranked[1].total_travel_min == 80


def test_rank_orders_missing_legs_ranked_after_fully_measured():
    from app.engine.routing import OrderCandidate

    cands = [
        OrderCandidate(order=(0, 1, 2), heuristic_km=1.0),  # (1,2) 미상
        OrderCandidate(order=(0, 2, 1), heuristic_km=2.0),  # 전부 실측
    ]
    travel = {(0, 1): 30, (1, 2): None, (0, 2): 25, (2, 1): 25}
    ranked = rank_orders(cands, travel, has_start=False, has_end=False)
    assert ranked[0].order == (0, 2, 1)  # 완전 실측 우선
    assert ranked[0].total_travel_min == 50
    assert ranked[1].total_travel_min is None  # 미상 leg 보유
    assert ranked[1].missing_legs == ((1, 2),)


def test_rank_orders_all_missing_falls_back_to_known_sum():
    from app.engine.routing import OrderCandidate

    cands = [
        OrderCandidate(order=(0, 1, 2), heuristic_km=1.0),  # known 30
        OrderCandidate(order=(0, 2, 1), heuristic_km=2.0),  # known 10
    ]
    travel = {(0, 1): 30, (1, 2): None, (0, 2): 10, (2, 1): None}
    ranked = rank_orders(cands, travel, has_start=False, has_end=False)
    # 전원 미상 → known 합 오름차순
    assert ranked[0].order == (0, 2, 1)
    assert ranked[0].known_travel_min == 10


# --- chain_schedule ---
NOW = datetime(2026, 7, 8, 9, 0)
DEPART = datetime(2026, 7, 8, 10, 0)


def test_chain_forward_arithmetic():
    # 방문2: leg0 travel30 transfer0(버퍼5), leg1 travel20 transfer1(버퍼8).
    # 10:00 출발 +여유5 +이동30 = 10:35 도착, 체류60 → 11:35
    # 11:35 출발 +여유8 +이동20 = 12:03 도착, 체류45 → 12:48
    res = chain_schedule(
        DEPART,
        stays_min=[60, 45],
        legs_in=[ChainLeg(travel_min=30, transfer_count=0), ChainLeg(travel_min=20, transfer_count=1)],
        now=NOW,
    )
    s0, s1 = res.stops
    assert s0.depart_prev_at == datetime(2026, 7, 8, 10, 0)
    assert s0.buffer_min == 5
    assert s0.arrive_at == datetime(2026, 7, 8, 10, 35)
    assert s0.stay_end == datetime(2026, 7, 8, 11, 35)
    assert s1.depart_prev_at == datetime(2026, 7, 8, 11, 35)
    assert s1.buffer_min == 8
    assert s1.arrive_at == datetime(2026, 7, 8, 12, 3)
    assert s1.stay_end == datetime(2026, 7, 8, 12, 48)
    assert res.total_travel_min == 50  # 버퍼 제외 이동 합
    assert res.feasible is True
    assert res.end_at == datetime(2026, 7, 8, 12, 48)
    # 버퍼 분해가 compute_buffer와 일치(설명 가능)
    assert s1.buffer_min == compute_buffer(1).total_min


def test_chain_first_visit_no_start_anchor():
    # legs_in[0]=None → 이동 없음, depart_at에 이미 도착.
    res = chain_schedule(
        DEPART,
        stays_min=[30],
        legs_in=[None],
        now=NOW,
    )
    s0 = res.stops[0]
    assert s0.depart_prev_at is None
    assert s0.arrive_at == DEPART
    assert s0.buffer_min == 0
    assert s0.stay_end == datetime(2026, 7, 8, 10, 30)
    assert res.total_travel_min == 0


def test_chain_no_route_leg_zero_advance_with_note():
    # ChainLeg(travel_min=None) = 경로 못 찾음 → 0분 전진 + 안내(날조 금지).
    res = chain_schedule(
        DEPART,
        stays_min=[0, 30],
        legs_in=[None, ChainLeg(travel_min=None)],
        now=NOW,
    )
    s1 = res.stops[1]
    assert s1.arrive_at == s1.depart_prev_at  # 0분 전진
    assert s1.note == NO_ROUTE_NOTE
    assert res.total_travel_min == 0  # 미상은 합산 안 함


def test_chain_past_departure_note_and_infeasible():
    past_depart = datetime(2026, 7, 8, 8, 0)  # now(09:00) 이전
    res = chain_schedule(
        past_depart,
        stays_min=[30],
        legs_in=[ChainLeg(travel_min=20, transfer_count=0)],
        now=NOW,
    )
    s0 = res.stops[0]
    assert s0.note == PAST_DEPARTURE_NOTE
    assert s0.feasible is False
    assert res.feasible is False


def test_chain_finish_by_exceeded():
    # 종료 12:48 > finish_by 12:00 → 전체 실현 불가 + plan note.
    res = chain_schedule(
        DEPART,
        stays_min=[60, 45],
        legs_in=[ChainLeg(travel_min=30, transfer_count=0), ChainLeg(travel_min=20, transfer_count=1)],
        finish_by=datetime(2026, 7, 8, 12, 0),
        now=NOW,
    )
    assert res.feasible is False
    assert res.note == FINISH_BY_NOTE


def test_chain_final_leg_to_end_place():
    # 마지막 방문 → end_place 이동(체류 없음).
    res = chain_schedule(
        DEPART,
        stays_min=[60, 45],
        legs_in=[ChainLeg(travel_min=30, transfer_count=0), ChainLeg(travel_min=20, transfer_count=1)],
        final_leg=ChainLeg(travel_min=15, transfer_count=0),
        now=NOW,
    )
    # 12:48 출발 +여유5 +이동15 = 13:08 도착
    assert res.final_depart_at == datetime(2026, 7, 8, 12, 48)
    assert res.final_arrive_at == datetime(2026, 7, 8, 13, 8)
    assert res.total_travel_min == 65  # 30+20+15
    assert res.end_at == datetime(2026, 7, 8, 13, 8)
