"""버퍼(여유시간) 엔진 (순수 로직, 외부 의존 없음).

추천 출발시각에 더하는 안전 마진. 구성:
- base: 발권·개찰·승강장 찾기 등 배차와 무관한 현실 오차.
- headway(배차대기): 놓쳤을 때 다음 차를 기다리는 시간. 배차간격(ODsay intervalTime)
    기반 — 첫 승차는 전체(통째 대기), 환승 연결은 절반(부분 대기), 자주 오는 노선(임계값
    미만)은 base가 흡수하므로 0, leg당 상한으로 극단 저빈도 폭주 방지(초과분은 note 안내).
    배차 정보가 없으면(itinerary 빈틈 등) 환승 수 기반 가산으로 폴백.

도보는 ODsay totalTime에 이미 포함, 날씨는 안내만(ADR-007) — 둘 다 버퍼에 넣지 않는다.
모든 버퍼 분(分)은 breakdown으로 설명 가능해야 한다.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass


@dataclass(frozen=True)
class BufferPolicy:
    base_min: int = 5  # 발권·승강장 등 배차 무관 현실 오차
    per_transfer_min: int = 3  # 배차 정보 없을 때(폴백) 환승당 가산
    headway_threshold_min: int = 10  # 이 미만 배차는 base가 흡수 → 0
    headway_cap_min: int = 15  # leg당 배차대기 상한(초과분은 버퍼 아닌 note로)


@dataclass(frozen=True)
class Buffer:
    total_min: int
    breakdown: dict[str, int]


def compute_buffer(
    transfer_count: int,
    policy: BufferPolicy | None = None,
    *,
    transit_intervals: Sequence[int] | None = None,
) -> Buffer:
    """버퍼 계산. transit_intervals(탑승 순서 배차간격)를 주면 배차대기 모델,
    없으면 환승 수 기반 폴백. base + (headway|transfer), breakdown 동봉."""
    policy = policy or BufferPolicy()
    base = policy.base_min
    if transit_intervals is not None:
        headway = _headway_wait(transit_intervals, policy)
        breakdown = {"base": base}
        if headway:
            breakdown["headway"] = headway
        return Buffer(total_min=base + headway, breakdown=breakdown)
    transfer = policy.per_transfer_min * max(transfer_count, 0)
    return Buffer(total_min=base + transfer, breakdown={"base": base, "transfer": transfer})


def _headway_wait(intervals: Sequence[int], policy: BufferPolicy) -> int:
    """배차대기 합. 첫 승차=배차 전체, 환승 연결=절반. 임계값 미만(또는 미상 0)은 0, leg당 상한."""
    total = 0
    for i, interval in enumerate(intervals):
        if not interval or interval < policy.headway_threshold_min:
            continue  # 자주 오는(또는 미상) 노선 — base가 흡수
        wait = interval if i == 0 else round(interval / 2)
        total += min(wait, policy.headway_cap_min)
    return total
