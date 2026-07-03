"""버퍼 엔진 테스트 (TDD: 구현보다 먼저).

버퍼 = base(발권·승강장 등 배차 무관 현실 오차) + 배차대기(headway).
배차 정보(transit_intervals)를 주면 배차대기 모델(첫차 전체·환승 절반·임계값·상한),
없으면 환승 수 기반 폴백(base+환승가산, itinerary 하위호환).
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


# --- 배차대기(headway) 모델: transit_intervals 제공 시 ---
def test_intervals_none_keeps_transfer_fallback():
    # 배차 정보 없으면 기존 환승가산 방식(itinerary 하위호환).
    assert set(compute_buffer(1).breakdown) == {"base", "transfer"}


def test_high_freq_intervals_add_no_headway():
    # 임계값(10분) 미만 배차는 base가 흡수 → 0 가산.
    b = compute_buffer(1, transit_intervals=(5, 5))
    assert b.breakdown.get("headway", 0) == 0
    assert b.total_min == b.breakdown["base"]


def test_first_leg_uses_full_interval():
    # 첫 승차는 배차 전체(놓치면 통째 대기). 15분 배차 → 15 가산.
    b = compute_buffer(0, transit_intervals=(15,))
    assert b.breakdown["headway"] == 15
    assert b.total_min == b.breakdown["base"] + 15


def test_transfer_leg_uses_half_interval():
    # 환승 연결은 배차의 절반(부분 대기). 첫차 5(임계값 미만·무시) + 환승 20 → 10.
    b = compute_buffer(1, transit_intervals=(5, 20))
    assert b.breakdown["headway"] == 10


def test_transfer_half_rounds():
    # 15분 배차 환승 → 7.5 반올림 8.
    b = compute_buffer(1, transit_intervals=(5, 15))
    assert b.breakdown["headway"] == 8


def test_headway_capped_per_leg():
    # leg당 상한(15분) — 60분 배차도 15로 상한(초과분은 note로 안내).
    b = compute_buffer(0, transit_intervals=(60,))
    assert b.breakdown["headway"] == 15


def test_headway_breakdown_sums_to_total():
    b = compute_buffer(1, transit_intervals=(15, 15))
    assert sum(b.breakdown.values()) == b.total_min


def test_empty_intervals_is_base_only():
    # 도보 전용(대중교통 leg 0개) → base만, headway 항 없음.
    b = compute_buffer(0, transit_intervals=())
    assert b.total_min == b.breakdown["base"]
    assert "headway" not in b.breakdown


def test_headway_threshold_and_cap_policy_respected():
    b = compute_buffer(
        0,
        BufferPolicy(headway_threshold_min=5, headway_cap_min=30),
        transit_intervals=(20,),
    )
    assert b.breakdown["headway"] == 20  # 20<30 상한, 20>=5 임계값
