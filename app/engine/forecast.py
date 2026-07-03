"""단기예보 슬롯 엔진 (순수 로직, 외부 의존 없음).

기상청 단기예보(getVilageFcst)는 발표 시각(02/05/08/11/14/17/20/23시) 기준으로
예보를 준다. 발표분은 ~45분 뒤부터 조회 가능. 이 모듈은
ⓐ 조회에 쓸 base_date/base_time 선택, ⓑ 응답 items에서 목표 시각 슬롯 추출만 한다.

날씨는 '안내'용 정보다(추천 출발시각 가산 아님 — ADR-007). 지평 밖/슬롯 없음이면
None을 돌려 날조하지 않는다.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta

BASE_TIMES = (2, 5, 8, 11, 14, 17, 20, 23)  # 발표 정시(시)
AVAIL_DELAY_MIN = 45  # 발표 후 제공까지 지연(분)

# 안내 가치가 있는 '특이' 날씨 임계값(ADR-016). 이 미만이면 plan_departure는 날씨를 생략한다.
NOTABLE_PRECIP_PROB = 60  # 강수확률 % 이상이면 안내
NOTABLE_TEMP_HIGH = 33  # 폭염 기준 °C 이상
NOTABLE_TEMP_LOW = -12  # 한파 기준 °C 이하


@dataclass(frozen=True)
class Forecast:
    """목표 시각의 단기예보 한 슬롯. 값이 없으면 해당 필드 None."""

    fcst_date: str
    fcst_time: str
    precip_prob: int | None  # POP, 강수확률 %
    precip_type: int | None  # PTY, 0없음·1비·2비눈·3눈·4소나기
    sky: int | None  # SKY, 1맑음·3구름많음·4흐림
    temp: float | None  # TMP, 기온 °C


def base_date_time(now: datetime) -> tuple[str, str]:
    """now(KST) 기준 '제공되는' 가장 최근 발표 슬롯 → (base_date YYYYMMDD, base_time HHMM)."""
    t = now - timedelta(minutes=AVAIL_DELAY_MIN)
    avail = [b for b in BASE_TIMES if b <= t.hour]
    if avail:
        return t.strftime("%Y%m%d"), f"{max(avail):02d}00"
    # 가장 이른 발표(02시)보다 전 → 전날 마지막 발표(23시)
    prev = t.date() - timedelta(days=1)
    return prev.strftime("%Y%m%d"), "2300"


def pick_forecast(items: list[dict], target_dt: datetime) -> Forecast | None:
    """예보 items에서 target_dt(정시로 내림) 슬롯의 POP/PTY/SKY/TMP 추출. 없으면 None."""
    date = target_dt.strftime("%Y%m%d")
    time = f"{target_dt.hour:02d}00"
    slot = {
        it["category"]: it["fcstValue"]
        for it in items
        if it.get("fcstDate") == date and it.get("fcstTime") == time
    }
    if not slot:
        return None

    def _num(cat, cast):
        v = slot.get(cat)
        return cast(v) if v not in (None, "") else None

    return Forecast(
        fcst_date=date,
        fcst_time=time,
        precip_prob=_num("POP", int),
        precip_type=_num("PTY", int),
        sky=_num("SKY", int),
        temp=_num("TMP", float),
    )


def is_notable_weather(fc: Forecast) -> bool:
    """안내할 가치가 있는 특이 날씨인지 — 강수(PTY 1~4)·고확률 강수·폭염·한파(ADR-016).

    plan_departure는 날씨를 '가산 아닌 안내'로만 붙이므로(ADR-007), 맑고 평범한 날은
    응답을 어지럽히지 않게 생략한다. get_weather(날씨가 주문 자체)에는 적용하지 않는다.
    """
    if fc.precip_type not in (None, 0):  # PTY 0=없음 → 1~4는 비/눈/소나기
        return True
    if fc.precip_prob is not None and fc.precip_prob >= NOTABLE_PRECIP_PROB:
        return True
    if fc.temp is not None and (fc.temp >= NOTABLE_TEMP_HIGH or fc.temp <= NOTABLE_TEMP_LOW):
        return True
    return False
