"""버퍼 엔진 테스트 (TDD: 구현보다 먼저).

버퍼 = base(배차 miss + 발권·승강장 등 현실 오차) + 환승가산.
도보·날씨는 넣지 않는다(ADR-007). 모든 분(分)이 breakdown으로 설명 가능해야 함.
"""

from app.engine.buffer import BufferPolicy, compute_buffer


def test_no_transfer_is_base_only():
    b = compute_buffer(0)
    assert b.total_min == b.breakdown["base"]
    assert b.breakdown["transfer"] == 0


def test_transfer_adds_constant_per_transfer():
    base = compute_buffer(0).total_min
    one = compute_buffer(1).total_min
    two = compute_buffer(2).total_min
    assert one > base
    assert two - one == one - base  # 환승당 일정 가산


def test_breakdown_sums_to_total():
    b = compute_buffer(2)
    assert sum(b.breakdown.values()) == b.total_min


def test_negative_transfer_clamped_to_zero():
    assert compute_buffer(-3).total_min == compute_buffer(0).total_min


def test_custom_policy_respected():
    b = compute_buffer(2, BufferPolicy(base_min=10, per_transfer_min=5))
    assert b.breakdown["base"] == 10
    assert b.breakdown["transfer"] == 10
    assert b.total_min == 20


def test_breakdown_has_no_weather_or_walk_keys():
    # 버퍼엔 날씨·도보 항이 없어야 한다(ADR-007).
    assert set(compute_buffer(1).breakdown) == {"base", "transfer"}
