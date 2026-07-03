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
    # 승하차역·노선 요약(ADR-016). frozen 동등성에 참여 — 집계값만 같고 실제 경로가 다른
    # 후보의 과잉 dedup을 해소하려는 의도된 개선(curate_routes dedup).
    path_summary: str | None = None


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


def curate_routes(
    arrive_by: datetime, routes: list[RouteInput]
) -> list[tuple[RouteInput, list[str]]]:
    """시간대 불일치(심야) 제거 후 최소시간·최소환승·최소도보 대표를 (경로, 라벨)로 추린다.

    라벨은 fastest/fewest_transfers/least_walking. 한 경로가 여러 카테고리 대표를 겸하면
    라벨이 복수로 붙고, 그 경로는 한 번만 실린다(dedup 유지, ADR-016).
    """
    pool = [r for r in routes if not (r.night_only and _is_daytime(arrive_by))]
    if not pool:
        return []
    best_time = min(pool, key=lambda r: (r.total_time_min, r.transfer_count))
    best_transfer = min(pool, key=lambda r: (r.transfer_count, r.total_time_min))
    best_walk = min(pool, key=lambda r: (r.walk_min, r.total_time_min))
    out: list[tuple[RouteInput, list[str]]] = []
    for r, label in (
        (best_time, "fastest"),
        (best_transfer, "fewest_transfers"),
        (best_walk, "least_walking"),
    ):
        existing = next((pair for pair in out if pair[0] == r), None)
        if existing is not None:
            existing[1].append(label)
        else:
            out.append((r, [label]))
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


# 버퍼 breakdown 키 → 한글 표시(timing_summary 분해용). buffer.py의 base/headway/transfer와 대응.
_BUFFER_LABELS = {"base": "기본", "headway": "배차 대기", "transfer": "환승"}


def timing_summary(
    arrive_by: datetime,
    departure: datetime,
    total_time_min: int,
    buffer_min: int,
    buffer_breakdown: dict[str, int],
) -> str:
    """도착 역산을 한 줄로: 도착 − 이동 − 여유 = 출발(ADR-016).

    여유는 breakdown으로 분해(기본 단독이면 괄호 생략). 출발 날짜가 도착과 다르면(자정 넘김)
    출발시각 앞에 '전날'을 붙인다. 값은 호출부의 기존 필드와 동일 — 여기서 재계산하지 않는다.
    """
    parts = [
        f"{_BUFFER_LABELS[k]} {v}" for k, v in buffer_breakdown.items() if k in _BUFFER_LABELS
    ]
    detail = f"({' + '.join(parts)})" if len(parts) > 1 else ""
    dep = departure.strftime("%H:%M")
    if departure.date() != arrive_by.date():
        dep = f"전날 {dep}"
    return (
        f"{arrive_by.strftime('%H:%M')} 도착 - 이동 {total_time_min}분 "
        f"- 여유 {buffer_min}분{detail} = {dep} 출발"
    )
