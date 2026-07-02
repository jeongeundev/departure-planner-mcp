"""일정 체이닝·빈틈 엔진 (순수 로직, 외부 의존 0).

일정 시간 최적화의 핵심 계산. 라이브 호출(지오코딩·경로)은 service가 하고, 여기선
'미리 받은 구간 이동시간'으로 ⓐ구간별 추천 출발시각·실현가능성(build_itinerary),
ⓑ인접 일정 사이 약속 가능 창(find_slots)만 계산한다.

재사용: schedule.reverse_departure(역산), buffer.compute_buffer(여유=base+환승, ADR-007).
시각은 KST naive 전제. 실현가능성: 출발이 과거(now)거나 직전 일정 종료보다 일찍 나가야 하면
(겹침) feasible=false. end 미상이면 충돌검사 생략(ADR-009 안전 원칙: 근거 없으면 단정 안 함).
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta

from app.engine.buffer import BufferPolicy, compute_buffer
from app.engine.schedule import reverse_departure


@dataclass(frozen=True)
class LegInput:
    """일정 1건(도착 목표) + 직전 위치에서의 이동시간. travel_min None=구간 없음(시간 블록)."""

    arrive_by: datetime  # 일정 시작(도착해야 하는 시각)
    end: datetime | None  # 일정 종료(다음 구간 충돌검사용). 미상이면 None
    travel_min: int | None  # 직전 위치→이 장소 이동(분). None이면 구간 추천 없음
    transfer_count: int = 0  # 버퍼 계산용


@dataclass(frozen=True)
class LegResult:
    """구간별 역산 결과."""

    depart_at: datetime | None  # 추천 출발시각. 구간 없으면 None
    buffer_min: int
    feasible: bool
    note: str | None  # 과거·충돌 경고


@dataclass(frozen=True)
class GapInput:
    """인접 일정 사이의 빈틈 + 새 장소까지 왕복 이동시간."""

    prev_end: datetime  # 직전 일정 종료
    next_start: datetime  # 다음 일정 시작
    travel_in_min: int | None  # 직전 장소→새 장소
    transfers_in: int
    travel_out_min: int | None  # 새 장소→다음 장소
    transfers_out: int


@dataclass(frozen=True)
class Slot:
    """약속 가능 시간대(새 장소에 머물 수 있는 창)."""

    start: datetime
    end: datetime


def build_itinerary(
    legs: list[LegInput], now: datetime, policy: BufferPolicy | None = None
) -> list[LegResult]:
    """구간별 추천 출발시각·실현가능성. 직전 일정 종료보다 일찍 나가야 하면 충돌(feasible false)."""
    results: list[LegResult] = []
    prev_end: datetime | None = None
    for leg in legs:
        if leg.travel_min is None:  # 시간 블록(이동 없음)
            results.append(LegResult(depart_at=None, buffer_min=0, feasible=True, note=None))
        else:
            buf = compute_buffer(leg.transfer_count, policy)
            depart = reverse_departure(leg.arrive_by, leg.travel_min, buf.total_min)
            past = depart < now
            conflict = prev_end is not None and depart < prev_end
            results.append(
                LegResult(
                    depart_at=depart,
                    buffer_min=buf.total_min,
                    feasible=not past and not conflict,
                    note=_leg_note(past, conflict),
                )
            )
        prev_end = leg.end  # 다음 구간 충돌검사용(미상이면 None → 검사 생략)
    return results


# 과거 출발 안내 — plan_departure(service._route_note)와 문구를 공유해 일관성 유지.
PAST_DEPARTURE_NOTE = "추천 출발 시각이 이미 지났어요 — 서둘러도 늦을 수 있어요."


def _leg_note(past: bool, conflict: bool) -> str | None:
    """과거 출발·일정 겹침 경고. 과거를 우선 안내."""
    if past:
        return PAST_DEPARTURE_NOTE
    if conflict:
        return "직전 일정과 겹쳐요 — 이동 시간이 부족할 수 있어요."
    return None


def find_slots(
    gaps: list[GapInput], duration_min: int, policy: BufferPolicy | None = None
) -> list[Slot]:
    """빈틈별 약속 가능 창. 새 장소 도착 최이른 ~ 다음 일정 위해 떠나야 하는 최늦 시각.

    창 = [직전종료 + 이동in + 버퍼in, 다음시작 − 이동out − 버퍼out]. duration 이상이면 슬롯.
    이동시간을 못 구한(미해소) 빈틈은 단정 않고 건너뛴다.
    """
    slots: list[Slot] = []
    for g in gaps:
        if g.travel_in_min is None or g.travel_out_min is None:
            continue
        buf_in = compute_buffer(g.transfers_in, policy).total_min
        buf_out = compute_buffer(g.transfers_out, policy).total_min
        start = g.prev_end + timedelta(minutes=g.travel_in_min + buf_in)
        end = g.next_start - timedelta(minutes=g.travel_out_min + buf_out)
        if end - start >= timedelta(minutes=duration_min):
            slots.append(Slot(start=start, end=end))
    return slots
