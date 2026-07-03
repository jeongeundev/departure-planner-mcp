"""단기예보 슬롯 엔진 테스트 (TDD: 구현보다 먼저 작성).

base_date_time: 발표 슬롯(02/05/08/11/14/17/20/23시, 제공 ~45분 지연)에서
   현재 시각 기준 '제공되는' 가장 최근 슬롯을 고른다(자정 경계 포함).
pick_forecast: 예보 items에서 target 시각의 POP/PTY/SKY/TMP를 뽑는다(없으면 None).
순수 로직 — 외부 의존 없음. 날씨는 안내용 정보(가산 아님, ADR-007).
"""

from datetime import datetime

from app.engine.forecast import (
    Forecast,
    base_date_time,
    is_notable_weather,
    pick_forecast,
)


def _fc(precip_prob=0, precip_type=0, temp=20.0):
    return Forecast(
        fcst_date="20260629", fcst_time="1400",
        precip_prob=precip_prob, precip_type=precip_type, sky=1, temp=temp,
    )


# --- base_date_time: 발표 슬롯 선택 ---
def test_base_after_release_delay():
    # 03:00 → 02시 발표(02:45부터 제공)는 사용 가능 → 02시 슬롯
    assert base_date_time(datetime(2026, 6, 29, 3, 0)) == ("20260629", "0200")


def test_base_before_release_delay_uses_previous_slot():
    # 14:40 → 14시 발표(14:45 제공)는 아직 → 직전 11시 슬롯
    assert base_date_time(datetime(2026, 6, 29, 14, 40)) == ("20260629", "1100")


def test_base_early_morning_before_0245_crosses_to_prev_day():
    # 02:30 → 02시 발표 아직 → 전날 23시 슬롯
    assert base_date_time(datetime(2026, 6, 29, 2, 30)) == ("20260628", "2300")


def test_base_just_after_midnight_uses_prev_day_2300():
    # 00:20 → 전날 23시 슬롯
    assert base_date_time(datetime(2026, 6, 29, 0, 20)) == ("20260628", "2300")


# --- pick_forecast: 슬롯 추출 ---
def _items(date, time, **cats):
    return [
        {"category": c, "fcstDate": date, "fcstTime": time, "fcstValue": v}
        for c, v in cats.items()
    ]


def test_pick_extracts_categories_at_target_slot():
    items = _items("20260629", "1400", POP="60", PTY="1", SKY="4", TMP="24")
    fc = pick_forecast(items, datetime(2026, 6, 29, 14, 0))
    assert isinstance(fc, Forecast)
    assert fc.precip_prob == 60
    assert fc.precip_type == 1
    assert fc.sky == 4
    assert fc.temp == 24.0


def test_pick_floors_target_to_hour_slot():
    # 14:35 도착 → 14시 정시 슬롯(1400)에서 추출
    items = _items("20260629", "1400", POP="30")
    fc = pick_forecast(items, datetime(2026, 6, 29, 14, 35))
    assert fc is not None and fc.precip_prob == 30


def test_pick_returns_none_when_slot_absent():
    # 예보 지평 밖 / 슬롯 없음 → None (날조 금지)
    items = _items("20260629", "1400", POP="60")
    assert pick_forecast(items, datetime(2026, 7, 5, 9, 0)) is None


def test_pick_partial_categories_ok():
    items = _items("20260629", "1500", POP="20")
    fc = pick_forecast(items, datetime(2026, 6, 29, 15, 0))
    assert fc.precip_prob == 20
    assert fc.precip_type is None
    assert fc.temp is None


# --- is_notable_weather: 안내 가치가 있는 특이 날씨 판정(ADR-016) ---
def test_notable_when_precipitation_present():
    assert is_notable_weather(_fc(precip_type=1)) is True  # 비
    assert is_notable_weather(_fc(precip_type=3)) is True  # 눈


def test_notable_when_high_precip_prob():
    assert is_notable_weather(_fc(precip_prob=60)) is True  # 임계값 경계 포함
    assert is_notable_weather(_fc(precip_prob=59)) is False


def test_notable_on_heat_and_cold_extremes():
    assert is_notable_weather(_fc(temp=33.0)) is True  # 폭염 경계
    assert is_notable_weather(_fc(temp=-12.0)) is True  # 한파 경계
    assert is_notable_weather(_fc(temp=32.9)) is False
    assert is_notable_weather(_fc(temp=-11.9)) is False


def test_not_notable_for_mild_dry_day():
    # 강수 없음(PTY 0)·저확률·평범 기온 → 생략 대상.
    assert is_notable_weather(_fc(precip_prob=30, precip_type=0, temp=26.0)) is False


def test_none_fields_are_not_notable():
    assert is_notable_weather(_fc(precip_prob=None, precip_type=None, temp=None)) is False
