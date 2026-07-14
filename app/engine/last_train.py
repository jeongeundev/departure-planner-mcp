"""막차 역산 엔진 (순수 로직, 외부 의존 없음).

집에 가는 경로의 각 대중교통 구간에는 그 승차 지점의 막차 시각이 있다. 어느 한 구간의
막차만 놓쳐도 집에 못 가므로, 최종 출발 시한은 마지막 구간이 아니라 **가장 빡빡한 구간**이
정한다: `min_i(구간 i 막차시각 − 출발지→승차지점 누적 소요) − 버퍼`.

시각 해소(막차 시각 조회)는 서비스가 ODsay로 하고, 여기서는 이미 datetime으로 정규화된
제약(LegConstraint)만 받아 순수하게 min-역산한다(경계 집중 — CLAUDE.md).

- day_code: 요일 → ODsay DAY(월–금=1/토=2/일=3). **공휴일은 데이터가 없어 요일만 매핑**한다
    (근거 없는 단정 금지 — 응답에 공휴일 미반영 디스클레이머).
- service_date: 새벽(cutoff 이전) 질의는 전날 운행일 시간표를 봐야 한다(막차는 자정을 넘긴다).
- parse_timetable_time: ODsay 시각 문자열("00:40:50" 새벽·"24:05" 24시간+)을 운행일 기준
    자정 넘김을 반영한 KST naive datetime으로.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timedelta

# ODsay DAY 코드.
WEEKDAY = 1
SATURDAY = 2
SUNDAY_HOLIDAY = 3

# 운행일 경계 시각(시). 이 시각 미만은 전날 운행의 자정 넘김분으로 본다(막차·첫차 경계).
_SERVICE_CUTOFF_HOUR = 4


def day_code(d: date, *, cutoff_hour: int = _SERVICE_CUTOFF_HOUR) -> int:
    """요일 → ODsay DAY 코드. 월–금=1(평일), 토=2, 일=3(공휴일 미반영)."""
    weekday = d.weekday()  # 0=월 … 6=일
    if weekday == 5:
        return SATURDAY
    if weekday == 6:
        return SUNDAY_HOLIDAY
    return WEEKDAY


def service_date(now: datetime, *, cutoff_hour: int = _SERVICE_CUTOFF_HOUR) -> date:
    """막차 질의 기준 운행일. 새벽(cutoff 이전)은 전날 운행이 아직 안 끝난 것으로 본다."""
    if now.hour < cutoff_hour:
        return (now - timedelta(days=1)).date()
    return now.date()


def parse_timetable_time(
    base: date, hhmm: str, *, cutoff_hour: int = _SERVICE_CUTOFF_HOUR
) -> datetime:
    """ODsay 시각 문자열 → 운행일(base) 기준 KST naive datetime(자정 넘김 반영).

    "HH:MM" 또는 "HH:MM:SS". 시>=24는 −24h·익일, 시<cutoff(새벽 막차)도 익일로 넘긴다.
    """
    parts = hhmm.strip().split(":")
    hour = int(parts[0])
    minute = int(parts[1])
    second = int(parts[2]) if len(parts) > 2 else 0
    day_offset = 0
    if hour >= 24:
        hour -= 24
        day_offset = 1
    elif hour < cutoff_hour:
        day_offset = 1
    return datetime(base.year, base.month, base.day) + timedelta(
        days=day_offset, hours=hour, minutes=minute, seconds=second
    )


@dataclass(frozen=True)
class BusRouteStop:
    """서울 버스 노선의 한 정류소(getStaionByRoute 항목, ADR-035). 막차 역산용.

    last_time/first_time = 이 정류소를 막차/첫차가 지나는 시각 "HH:MM" 원문(자정 넘김 미정규화 —
    parse_timetable_time로 정규화). 기점 등 공백(":")은 None(막차 미상 → 단정 금지).
    seq = 노선 순서(= getArrInfoByRoute ord). ars_id=BIS arsId, st_id=BIS station(stId).
    """

    seq: int
    ars_id: str
    st_id: str
    station_name: str | None
    last_time: str | None
    first_time: str | None


@dataclass(frozen=True)
class LegConstraint:
    """한 대중교통 구간의 막차 제약. last_time=None이면 미해소(막차 시각 확인 불가).

    cumulative_min = 출발지에서 이 구간 승차 지점까지의 누적 소요(도보·앞선 구간 포함).
    approximate = 근사값(버스 기점 막차 등)이면 True. source = 막차 시각 출처 API명.
    """

    label: str
    boarding_point: str
    last_time: datetime | None
    cumulative_min: int
    approximate: bool = False
    source: str | None = None


@dataclass(frozen=True)
class LegOutcome:
    """구간별 역산 결과 — latest_departure = 막차시각 − 누적(미해소면 None)."""

    constraint: LegConstraint
    latest_departure: datetime | None


@dataclass(frozen=True)
class LastDeparture:
    """막차 역산 결과. deadline = min(latest_departure) − 버퍼(미해소 구간 있으면 None)."""

    deadline: datetime | None
    buffer_min: int
    bottleneck_index: int | None
    outcomes: tuple[LegOutcome, ...]
    any_approximate: bool
    any_unresolved: bool


def compute_last_departure(
    constraints: list[LegConstraint], buffer_total: int
) -> LastDeparture:
    """구간 제약들 → 최종 출발 시한. min_i(막차_i − 누적_i) − 버퍼.

    한 구간이라도 막차 미해소(last_time=None)면 그 구간이 min을 지배할 수 있으므로
    deadline=None으로 강등한다(근거 없이 시한을 단정하지 않음). 병목 = latest_departure 최소.
    """
    outcomes = tuple(
        LegOutcome(
            constraint=c,
            latest_departure=(
                c.last_time - timedelta(minutes=c.cumulative_min)
                if c.last_time is not None
                else None
            ),
        )
        for c in constraints
    )
    any_unresolved = any(o.latest_departure is None for o in outcomes)
    any_approximate = any(c.approximate for c in constraints)
    if any_unresolved or not outcomes:
        return LastDeparture(
            deadline=None,
            buffer_min=buffer_total,
            bottleneck_index=None,
            outcomes=outcomes,
            any_approximate=any_approximate,
            any_unresolved=any_unresolved,
        )
    bottleneck_index = min(
        range(len(outcomes)), key=lambda i: outcomes[i].latest_departure
    )
    min_latest = outcomes[bottleneck_index].latest_departure
    return LastDeparture(
        deadline=min_latest - timedelta(minutes=buffer_total),
        buffer_min=buffer_total,
        bottleneck_index=bottleneck_index,
        outcomes=outcomes,
        any_approximate=any_approximate,
        any_unresolved=False,
    )
