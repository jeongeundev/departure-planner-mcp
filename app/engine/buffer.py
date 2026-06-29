"""버퍼(여유시간) 엔진 (순수 로직, 외부 의존 없음).

추천 출발시각에 더하는 안전 마진. 구성:
- base: 배차 miss 리스크 + 발권·승강장 찾기 등 현실 오차.
- transfer: 환승당 추가 노출(도보·대기).

도보는 ODsay totalTime에 이미 포함, 날씨는 안내만(ADR-007) — 둘 다 버퍼에 넣지 않는다.
모든 버퍼 분(分)은 breakdown으로 설명 가능해야 한다.
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class BufferPolicy:
    base_min: int = 5  # 배차 miss + 발권·승강장 등 현실 오차
    per_transfer_min: int = 3  # 환승당


@dataclass(frozen=True)
class Buffer:
    total_min: int
    breakdown: dict[str, int]


def compute_buffer(transfer_count: int, policy: BufferPolicy | None = None) -> Buffer:
    """환승 수로 버퍼 계산. base + 환승가산, breakdown 동봉."""
    policy = policy or BufferPolicy()
    transfers = max(transfer_count, 0)
    base = policy.base_min
    transfer = policy.per_transfer_min * transfers
    return Buffer(total_min=base + transfer, breakdown={"base": base, "transfer": transfer})
