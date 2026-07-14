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
class RouteLeg:
    """경로 한 구간(subPath) — 막차 역산용 승하차 ID·소요. kind=walk|subway|bus.

    도보 leg도 담는다(누적 소요 계산용). 지하철은 start_id/end_id/way_code, 버스는 bus_ids로
    막차 시각을 조회한다. section_time_min = 이 구간 소요(도보 포함, ODsay 실측).
    """

    kind: str  # walk|subway|bus
    section_time_min: int
    start_id: int | None = None
    end_id: int | None = None
    way_code: int | None = None
    bus_ids: tuple[int, ...] = ()
    # 서울 버스 막차/실시간(ADR-035)용 BIS 매핑 ID — ODsay가 직접 제공, 변환 없이 그대로 BIS에 투입.
    # busLocalBlID=BIS busRouteId, startArsID=arsId, startLocalStationID=stId, busCityCode(1000=서울).
    # 대표(첫) lane 기준. 기본 None이라 지하철·기존 도구 무영향.
    bus_local_bl_id: str | None = None
    start_ars_id: str | None = None
    start_local_station_id: str | None = None
    bus_city_code: int | None = None
    start_name: str | None = None
    end_name: str | None = None
    label: str | None = None
    # 승차역 이후 경유역명(ODsay passStopList 순서, 지하철 실시간 방향 매칭용 — ADR-035).
    # 기본 빈 튜플이라 기존 도구·막차는 무영향. frozen 동등성 참여(dedup 정밀도).
    next_stations: tuple[str, ...] = ()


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
    # 구간별 승하차 ID·소요(막차 역산용, plan_last_departure 한정). 기본 빈 튜플이라
    # 기존 도구는 무영향. frozen 동등성 참여 — path_summary와 같이 dedup을 더 정밀하게 한다.
    legs: tuple[RouteLeg, ...] = ()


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


# --- 정방향(estimate_arrival): "지금(또는 T시) 출발하면 몇 시 도착?" ---


@dataclass(frozen=True)
class ArrivalRoute:
    """정방향 결과 1건 — 고정 출발시각에서 도착 = 출발 + 버퍼 + 이동."""

    route: RouteInput
    buffer_min: int
    arrival: datetime


def forward_arrival(depart_at: datetime, total_time_min: int, buffer_total: int) -> datetime:
    """예상 도착 = 출발 + 여유 + 이동. 역산(reverse_departure)의 반대 방향."""
    return depart_at + timedelta(minutes=total_time_min + buffer_total)


def rank_routes_forward(
    depart_at: datetime, routes: list[RouteInput], policy: BufferPolicy | None = None
) -> list[ArrivalRoute]:
    """후보별 버퍼·예상 도착 계산(고정 출발시각). 버퍼는 역산과 동일 산식(설명 가능)."""
    ranked = []
    for r in routes:
        buf = compute_buffer(r.transfer_count, policy, transit_intervals=r.transit_intervals)
        arrival = forward_arrival(depart_at, r.total_time_min, buf.total_min)
        ranked.append(ArrivalRoute(route=r, buffer_min=buf.total_min, arrival=arrival))
    return ranked


def recommend_forward(ranked: list[ArrivalRoute]) -> ArrivalRoute | None:
    """가장 이르게 도착하는 후보(동점이면 환승 적은 순). 없으면 None."""
    if not ranked:
        return None
    return min(ranked, key=lambda r: (r.arrival, r.route.transfer_count))


# 정방향(estimate_arrival) 전용 라벨 — 버퍼를 '안전 여유'가 아니라 예상 소요 구성요소(접근·대기)로
# 표기한다. depart_at=출발지에서 이동을 시작한 시각 전제라, 도착까지 실제로 드는 시간의 분해다.
_FORWARD_BUFFER_LABELS = {"base": "접근", "headway": "대기", "transfer": "환승"}


def forward_timing_summary(
    depart_at: datetime,
    arrival: datetime,
    total_time_min: int,
    buffer_min: int,
    buffer_breakdown: dict[str, int],
) -> str:
    """정방향 한 줄(가산식): 출발 + 이동 + 예상 대기·접근 = 도착(ADR-034).

    depart_at은 '출발지에서 이동을 시작한 시각'이고, buffer는 안전 여유가 아니라 도착까지 실제로
    드는 예상 대기·접근 시간이다. 도착 날짜가 다르면(자정 넘김) '다음날' 표기.
    """
    parts = [
        f"{_FORWARD_BUFFER_LABELS[k]} {v}"
        for k, v in buffer_breakdown.items()
        if k in _FORWARD_BUFFER_LABELS
    ]
    detail = f"({' + '.join(parts)})" if len(parts) > 1 else ""
    arr = arrival.strftime("%H:%M")
    if arrival.date() != depart_at.date():
        arr = f"다음날 {arr}"
    return (
        f"{depart_at.strftime('%H:%M')} 출발 + 이동 {total_time_min}분 "
        f"+ 예상 대기·접근 {buffer_min}분{detail} = {arr} 도착"
    )
