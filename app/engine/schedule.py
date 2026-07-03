"""역산·경로 큐레이션·순위 엔진 (순수 로직, 외부 의존 없음).

- reverse_departure: 추천 출발 = 도착 − 소요 − 버퍼.
- curate_routes: ODsay 다중 후보를 최소시간/최소환승/최소도보 대표로 추리고,
    arrive_by 시간대와 안 맞는 심야 노선은 제거(ADR-008).
- rank_routes + recommend: 후보별 추천출발·실현가능성, 추천 = 최늦 실현가능.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta

from app.engine.buffer import BufferPolicy, compute_buffer


@dataclass(frozen=True)
class RouteInput:
    """ODsay 후보를 정규화한 입력(클라이언트/서비스가 채움)."""

    mode: str  # subway|bus|mixed
    total_time_min: int
    walk_min: int
    transfer_count: int
    payment: int | None = None
    first_station: str | None = None
    last_station: str | None = None
    night_only: bool = False  # 심야 전용 노선 의존(번호 N·lane.type)
    low_frequency: bool = False  # 저빈도(checkIntervalTimeOverYn)
    transit_intervals: tuple[int, ...] = ()  # 탑승 순서 배차간격(분), 배차대기 버퍼용


@dataclass(frozen=True)
class RankedRoute:
    route: RouteInput
    buffer_min: int
    departure: datetime
    feasible: bool


def reverse_departure(arrive_by: datetime, total_time_min: int, buffer_total: int) -> datetime:
    """추천 출발 = 도착 − 소요 − 버퍼."""
    return arrive_by - timedelta(minutes=total_time_min + buffer_total)


def _is_daytime(dt: datetime) -> bool:
    """심야버스 운행 시간대(대략 23~06시) 밖이면 주간."""
    return 6 <= dt.hour < 23


def curate_routes(arrive_by: datetime, routes: list[RouteInput]) -> list[RouteInput]:
    """시간대 불일치(심야) 제거 후 최소시간·최소환승·최소도보 대표를 추린다."""
    pool = [r for r in routes if not (r.night_only and _is_daytime(arrive_by))]
    if not pool:
        return []
    best_time = min(pool, key=lambda r: (r.total_time_min, r.transfer_count))
    best_transfer = min(pool, key=lambda r: (r.transfer_count, r.total_time_min))
    best_walk = min(pool, key=lambda r: (r.walk_min, r.total_time_min))
    out: list[RouteInput] = []
    for r in (best_time, best_transfer, best_walk):
        if r not in out:
            out.append(r)
    return out


def rank_routes(
    now: datetime,
    arrive_by: datetime,
    routes: list[RouteInput],
    policy: BufferPolicy | None = None,
) -> list[RankedRoute]:
    """후보별 버퍼·추천출발·실현가능성(출발>=now) 계산."""
    ranked = []
    for r in routes:
        buf = compute_buffer(r.transfer_count, policy, transit_intervals=r.transit_intervals)
        dep = reverse_departure(arrive_by, r.total_time_min, buf.total_min)
        ranked.append(
            RankedRoute(route=r, buffer_min=buf.total_min, departure=dep, feasible=dep >= now)
        )
    return ranked


def recommend(ranked: list[RankedRoute]) -> RankedRoute | None:
    """실현 가능한 후보 중 가장 늦게 출발(=최소시간), 동점이면 환승 적은 순."""
    feasible = [r for r in ranked if r.feasible]
    if not feasible:
        return None
    return max(feasible, key=lambda r: (r.departure, -r.route.transfer_count))
