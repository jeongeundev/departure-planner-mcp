"""동선 최적화 엔진 — 장소 후보 → 최적 방문 순서·타임라인 (순수 로직, 외부 의존 0).

plan_route_schedule(Phase E1, ADR-030)의 알고리즘 코어. 라이브 호출(지오코딩·경로)은
service·planner가 하고, 여기선 좌표와 '미리 받은 구간 이동시간'만으로 계산한다.

2단계 하이브리드(ADR-030 ⓐⓑ): 전유향 N² ODsay 호출은 SLA(p99 3s)·쿼터를 위협하므로,
① 하버사인(직선거리) 총거리로 상위 K개 순서 후보를 좁히고(candidate_orders, 외부 콜 0),
② 그 후보들의 유향 간선 합집합만 실측(edge_union → service가 ODsay 조회)한 뒤,
③ 실측 이동시간으로 재평가(rank_orders)해 최종 순서를 확정한다.
확정 순서를 전방 체이닝(chain_schedule)으로 타임라인화한다: 도착 = 출발 + 여유 + 이동.

buffer는 compute_buffer 폴백(per_transfer) — 배차대기(headway)는 plan_departure 한정이고
itinerary 계열은 폴백(ADR-014). 모든 버퍼 분(分)은 breakdown으로 설명 가능(ADR-007).
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from itertools import permutations
from math import asin, cos, radians, sin, sqrt

from app.engine.buffer import BufferPolicy, compute_buffer
from app.engine.itinerary import PAST_DEPARTURE_NOTE

_EARTH_RADIUS_KM = 6371.0

# 순서 후보의 고정 앵커 노드 키(방문 인덱스 0..N-1과 구분되게 음수).
START = -1
END = -2

# Edge = (from_node, to_node). 노드 = 방문 인덱스 또는 START/END.
Edge = tuple[int, int]

# 경로를 못 찾은 구간(ODsay 무경로) 안내 — 시간을 날조하지 않고 미상임을 밝힌다(ADR-030 ⓓ).
NO_ROUTE_NOTE = "이 구간 경로를 찾지 못했어요 — 이후 시각은 그만큼 늦어질 수 있어요."
# 예상 종료가 목표 시각(finish_by)을 넘을 때.
FINISH_BY_NOTE = "예상 종료가 목표 시각을 넘어요 — 방문 수나 체류 시간을 줄여야 할 수 있어요."


@dataclass(frozen=True)
class Point:
    """좌표(x=경도, y=위도 — ADR-006). PlaceRef 의존을 피해 엔진 순수성 유지."""

    x: float
    y: float


def haversine_km(a: Point, b: Point) -> float:
    """두 좌표 대권거리(km). 순서 후보 프리필터용 — 실제 이동시간은 실측이 확정한다.

    matching.py `_haversine_m`은 앱 계층·PlaceRef 의존이라 재사용하지 않고 자체 구현한다
    (엔진→앱 역참조 금지, 중복 수용 — 순수성 우선).
    """
    lat1, lon1 = radians(a.y), radians(a.x)
    lat2, lon2 = radians(b.y), radians(b.x)
    dlat, dlon = lat2 - lat1, lon2 - lon1
    h = sin(dlat / 2) ** 2 + cos(lat1) * cos(lat2) * sin(dlon / 2) ** 2
    return 2 * _EARTH_RADIUS_KM * asin(sqrt(h))


@dataclass(frozen=True)
class OrderCandidate:
    """방문 순서 1개(방문 인덱스 순열) + 하버사인 총거리."""

    order: tuple[int, ...]
    heuristic_km: float


def _order_distance(
    order: Sequence[int], visits: Sequence[Point], start: Point | None, end: Point | None
) -> float:
    """순서의 하버사인 총거리 = (start→첫) + Σ(연속) + (마지막→end). 앵커 없으면 그 항 0."""
    total = 0.0
    prev = start
    for idx in order:
        if prev is not None:
            total += haversine_km(prev, visits[idx])
        prev = visits[idx]
    if end is not None and prev is not None:
        total += haversine_km(prev, end)
    return total


def candidate_orders(
    visits: Sequence[Point],
    *,
    start: Point | None = None,
    end: Point | None = None,
    k: int = 3,
) -> list[OrderCandidate]:
    """전 순열의 하버사인 총거리 오름차순 상위 K개. 동점은 순열 사전순(결정론).

    N은 service가 상한 6으로 막으므로 6!=720 순열 × O(N) = μs(순열 폭발 없음, ADR-030 ⓕ).
    """
    cands = [
        OrderCandidate(order=perm, heuristic_km=_order_distance(perm, visits, start, end))
        for perm in permutations(range(len(visits)))
    ]
    cands.sort(key=lambda c: (c.heuristic_km, c.order))
    return cands[:k]


def order_edges(order: Sequence[int], *, has_start: bool, has_end: bool) -> list[Edge]:
    """순서를 유향 간선 목록으로. START/END 앵커는 있을 때만 앞뒤에 붙인다."""
    edges: list[Edge] = []
    if has_start and order:
        edges.append((START, order[0]))
    for i in range(len(order) - 1):
        edges.append((order[i], order[i + 1]))
    if has_end and order:
        edges.append((order[-1], END))
    return edges


def edge_union(
    cands: Sequence[OrderCandidate], *, has_start: bool, has_end: bool, max_edges: int
) -> tuple[list[OrderCandidate], list[Edge]]:
    """상위 후보부터 유향 간선 합집합을 누적한다(중복 제거). 콜 예산 트리밍(ADR-030 ⓑ).

    예산(max_edges)을 넘기면 그 후보를 제외하고 멈춘다 — 단 top-1(첫 후보)은 leg ≤7이라
    항상 포함(예산을 넘겨도). 반환 = (채택된 후보, 실측할 간선 목록).
    """
    accepted: list[OrderCandidate] = []
    edges: list[Edge] = []
    seen: set[Edge] = set()
    for idx, cand in enumerate(cands):
        new_edges = [e for e in order_edges(cand.order, has_start=has_start, has_end=has_end)
                     if e not in seen]
        if idx > 0 and len(edges) + len(new_edges) > max_edges:
            break  # 예산 초과 — 이 후보(및 이하)는 실측하지 않는다
        for e in new_edges:
            seen.add(e)
            edges.append(e)
        accepted.append(cand)
    return accepted, edges


@dataclass(frozen=True)
class RankedOrder:
    """실측 이동시간으로 재평가한 순서. total은 완전 실측일 때만, 아니면 known 합으로 순위."""

    order: tuple[int, ...]
    total_travel_min: int | None  # 모든 leg 실측 시 합, 미상 leg 있으면 None
    known_travel_min: int  # 실측된 leg만의 합(전원 미상 폴백 순위용)
    missing_legs: tuple[Edge, ...]


def rank_orders(
    cands: Sequence[OrderCandidate],
    travel_min: Mapping[Edge, int | None],
    *,
    has_start: bool,
    has_end: bool,
) -> list[RankedOrder]:
    """실측 이동시간으로 후보를 재정렬(하버사인 순위를 뒤집을 수 있음, ADR-030 ⓐ).

    정렬 = 완전 실측 우선 → 총 이동 오름차순 → 사전순. 전원 미상 leg 보유 시 known 합으로.
    """
    ranked: list[RankedOrder] = []
    for c in cands:
        known = 0
        missing: list[Edge] = []
        for e in order_edges(c.order, has_start=has_start, has_end=has_end):
            tm = travel_min.get(e)
            if tm is None:
                missing.append(e)
            else:
                known += tm
        total = known if not missing else None
        ranked.append(
            RankedOrder(
                order=c.order,
                total_travel_min=total,
                known_travel_min=known,
                missing_legs=tuple(missing),
            )
        )
    ranked.sort(
        key=lambda r: (
            bool(r.missing_legs),  # 완전 실측(False=0) 먼저
            r.total_travel_min if r.total_travel_min is not None else r.known_travel_min,
            r.order,
        )
    )
    return ranked


@dataclass(frozen=True)
class ChainLeg:
    """전방 체이닝의 한 이동 구간. travel_min None=경로 미상(0분 전진 + 안내)."""

    travel_min: int | None
    transfer_count: int = 0


@dataclass(frozen=True)
class ChainStop:
    """방문 1곳의 도착·체류 + 직전 위치에서의 이동(있으면)."""

    depart_prev_at: datetime | None  # 직전 위치 출발(travel item start). None=이동 없음
    arrive_at: datetime  # 방문 도착(travel end / schedule start)
    stay_end: datetime  # 체류 종료(schedule end)
    buffer_min: int
    feasible: bool  # 이 방문으로의 이동이 제때 가능한지
    note: str | None  # 과거 출발·무경로 안내


@dataclass(frozen=True)
class ChainResult:
    """전방 체이닝 결과 — 방문별 stop + (있으면) 종료지 이동 + 요약."""

    stops: list[ChainStop]
    final_depart_at: datetime | None  # 마지막 방문 → end_place 출발
    final_arrive_at: datetime | None  # end_place 도착
    final_buffer_min: int
    final_feasible: bool
    final_note: str | None
    total_travel_min: int  # 실측 이동 합(버퍼 제외) — 비교 지표(ADR-030 ⓓ)
    end_at: datetime  # 전체 종료 시각(마지막 stay_end 또는 final_arrive)
    feasible: bool  # 전체(과거 출발 없음 + finish_by 이내)
    note: str | None  # plan-level(finish_by 초과 등)


def _leg_step(
    leg: ChainLeg, cursor: datetime, now: datetime, policy: BufferPolicy | None
) -> tuple[datetime | None, datetime, int, bool, str | None, int]:
    """이동 leg 1개를 전방 체이닝. 반환 = (출발, 도착, 버퍼, feasible, note, 실측이동분)."""
    if leg.travel_min is None:  # 경로 미상 — 0분 전진, 시간 날조 금지(ADR-030 ⓓ)
        return cursor, cursor, 0, True, NO_ROUTE_NOTE, 0
    buf = compute_buffer(leg.transfer_count, policy).total_min
    depart = cursor
    arrive = cursor + timedelta(minutes=buf + leg.travel_min)  # 도착 = 출발 + 여유 + 이동
    past = depart < now
    note = PAST_DEPARTURE_NOTE if past else None
    return depart, arrive, buf, not past, note, leg.travel_min


def chain_schedule(
    depart_at: datetime,
    stays_min: Sequence[int],
    legs_in: Sequence[ChainLeg | None],
    *,
    final_leg: ChainLeg | None = None,
    finish_by: datetime | None = None,
    now: datetime,
    policy: BufferPolicy | None = None,
) -> ChainResult:
    """확정 순서를 전방 체이닝해 타임라인을 만든다: 도착 = 출발 + 여유 + 이동(ADR-030 ⓓ).

    legs_in[i] = 직전 위치 → 방문 i 이동(None=이동 없음, 첫 방문에 start_from 없을 때).
    final_leg = 마지막 방문 → end_place(체류 없음). finish_by 초과면 전체 실현 불가.
    """
    cursor = depart_at
    stops: list[ChainStop] = []
    total_travel = 0
    plan_feasible = True
    for i, leg in enumerate(legs_in):
        if leg is None:  # 이동 없음 — 이미 그 자리(첫 방문·start_from 없음)
            depart_prev, arrive, buf, feasible, note = None, cursor, 0, True, None
        else:
            depart_prev, arrive, buf, feasible, note, travelled = _leg_step(
                leg, cursor, now, policy
            )
            total_travel += travelled
        if not feasible:
            plan_feasible = False
        stay_end = arrive + timedelta(minutes=stays_min[i])
        stops.append(
            ChainStop(
                depart_prev_at=depart_prev,
                arrive_at=arrive,
                stay_end=stay_end,
                buffer_min=buf,
                feasible=feasible,
                note=note,
            )
        )
        cursor = stay_end

    final_depart = final_arrive = None
    final_buf = 0
    final_feasible = True
    final_note = None
    if final_leg is not None:
        final_depart, final_arrive, final_buf, final_feasible, final_note, travelled = _leg_step(
            final_leg, cursor, now, policy
        )
        total_travel += travelled
        if not final_feasible:
            plan_feasible = False
        cursor = final_arrive

    plan_note = None
    if finish_by is not None and cursor > finish_by:
        plan_feasible = False
        plan_note = FINISH_BY_NOTE

    return ChainResult(
        stops=stops,
        final_depart_at=final_depart,
        final_arrive_at=final_arrive,
        final_buffer_min=final_buf,
        final_feasible=final_feasible,
        final_note=final_note,
        total_travel_min=total_travel,
        end_at=cursor,
        feasible=plan_feasible,
        note=plan_note,
    )
