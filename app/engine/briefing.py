"""비서 브리핑 문장 조립기 (순수 로직, 외부 의존 0).

도구 응답의 구조화 필드를 호스트 LLM이 '데이터 시트'처럼 나열하는 대신, 서버가 직접
한국어 비서 문장을 제공해 그대로 인용되게 한다(ADR-017). 모든 수치·시각은 호출부가
넘긴 기존 필드 값을 그대로 쓰고, 여기서 재계산하지 않는다.

톤: 존댓말(-어요/-예요), 최대 2~3문장, 이모지 없음. 장소명 등 동적 이름 뒤에는 조사
선택이 필요한 문형을 피하고("{A} → {B} 구간", "{이름} 도착 기준") 조사-중립으로만 쓴다.
"""

from __future__ import annotations

from datetime import datetime
from typing import TYPE_CHECKING

from app.engine.forecast import NOTABLE_PRECIP_PROB, NOTABLE_TEMP_HIGH, NOTABLE_TEMP_LOW

if TYPE_CHECKING:  # 타입 힌트만 — 엔진은 Pydantic 모델을 런타임 의존하지 않는다(덕타이핑).
    from app.models import AvailableSlot, ItineraryItem, RouteOption, WeatherInfo

_SKY_LABELS = {1: "맑음", 3: "구름 많음", 4: "흐림"}


def _is_night(dt: datetime) -> bool:
    """심야(23~06시) — service._is_night_time·schedule._is_daytime과 동일 기준."""
    return not (6 <= dt.hour < 23)


def _fmt_temp(temp: float) -> str:
    """기온 표시 — 정수는 정수로, 소수는 그대로(26.0→"26", 26.5→"26.5")."""
    return f"{temp:g}"


def _weather_advice(w: WeatherInfo) -> str | None:
    """특이 날씨 조언 한 문장(조사-중립 core). 특이하지 않으면 None.

    분류·임계값은 forecast.is_notable_weather와 동일 근거(NOTABLE_* 재사용) — 강수형태
    우선, 다음 고확률 강수, 다음 폭염/한파. 반환값이 non-None인 경우 = 안내할 가치가 있는 날씨.
    """
    prob = f"(확률 {w.precip_prob}%)" if w.precip_prob is not None else ""
    pty = w.precip_type
    if pty == 1:
        return f"비 소식{prob}이 있어요 — 우산 챙기세요."
    if pty == 2:
        return f"비나 눈 소식{prob}이 있어요 — 우산 챙기세요."
    if pty == 3:
        return f"눈 소식{prob}이 있어요 — 길이 미끄러울 수 있어요."
    if pty == 4:
        return f"소나기 소식{prob}이 있어요 — 우산 챙기세요."
    if w.precip_prob is not None and w.precip_prob >= NOTABLE_PRECIP_PROB:
        return f"강수 가능성이 높아요{prob} — 우산을 챙기면 안심이에요."
    if w.temp is not None and w.temp >= NOTABLE_TEMP_HIGH:
        return "무더위예요 — 수분을 충분히 챙기세요."
    if w.temp is not None and w.temp <= NOTABLE_TEMP_LOW:
        return "강추위예요 — 따뜻하게 챙겨 입으세요."
    return None


def departure_briefing(
    *,
    destination_name: str,
    arrive_by: datetime,
    recommended: RouteOption,
    weather: WeatherInfo | None = None,
) -> str:
    """단일 약속 출발 안내 — '도착 기준 → 나서는 시각 → 이동·여유 분해'에 배차/심야/날씨 보강."""
    dep = recommended.recommended_departure
    dep_str = dep.strftime("%H:%M")
    if dep.date() != arrive_by.date():  # 자정 넘김(전날 출발)
        dep_str = f"전날 {dep_str}"
    text = (
        f"{arrive_by.strftime('%H:%M')} {destination_name} 도착 기준, "
        f"{dep_str}에 나서는 걸 권해요. 이동 {recommended.total_time_min}분에 "
        f"여유 {recommended.buffer_min}분을 미리 잡은 시각이에요."
    )
    headway = recommended.buffer_breakdown.get("headway")
    if headway:
        text += f" 이 시각을 놓치면 배차(약 {headway}분)만큼 밀릴 수 있어요."
    if _is_night(dep):
        text += " 심야 시간대라 막차 운행 여부를 꼭 확인하세요."
    if weather is not None:
        advice = _weather_advice(weather)
        if advice:
            text += f" 도착 시간대에 {advice}"
    return text


def arrival_briefing(
    *,
    destination_name: str,
    depart_at: datetime,
    recommended: RouteOption,
    weather: WeatherInfo | None = None,
) -> str:
    """정방향 도착 예측 안내 — '출발 기준 → 예상 도착 → 이동·여유'에 배차/심야/날씨 보강."""
    arr = recommended.estimated_arrival
    arr_str = arr.strftime("%H:%M")
    if arr.date() != depart_at.date():  # 자정 넘김(다음날 도착)
        arr_str = f"다음날 {arr_str}"
    text = (
        f"{depart_at.strftime('%H:%M')} 출발 기준, {destination_name} {arr_str} 도착 예상이에요. "
        f"이동 {recommended.total_time_min}분에 여유 {recommended.buffer_min}분을 더한 시각이에요."
    )
    headway = recommended.buffer_breakdown.get("headway")
    if headway:
        text += f" 배차(약 {headway}분) 대기를 포함한 값이에요."
    if _is_night(arr):
        text += " 심야 시간대라 막차 운행 여부를 꼭 확인하세요."
    if weather is not None:
        advice = _weather_advice(weather)
        if advice:
            text += f" 도착 시간대에 {advice}"
    return text


def last_departure_briefing(
    *,
    deadline: datetime | None,
    bottleneck_label: str | None,
    feasible: bool,
    any_approximate: bool,
) -> str | None:
    """막차 역산 안내. 시한 미해소면 None(message가 사유 담당).

    시한이 지났으면(feasible=False) 막차가 끊겼을 수 있음을 알리고, 아니면 최종 출발 시한과
    가장 빡빡한 구간을 안내한다. 버스 구간 근사가 섞였으면 기점 막차 기준임을 덧붙인다.
    """
    if deadline is None:
        return None
    hhmm = deadline.strftime("%H:%M")
    if not feasible:
        return (
            f"막차 기준 출발 시한({hhmm})이 이미 지났어요 — 막차가 끊겼을 수 있으니 "
            "심야버스나 다른 교통편을 확인하세요."
        )
    text = f"막차를 놓치지 않으려면 늦어도 {hhmm}에는 나서야 해요."
    if bottleneck_label:
        text += f" 가장 빡빡한 구간은 {bottleneck_label}이에요."
    if any_approximate:
        text += " 버스 구간은 기점 막차 기준이라 실제 정류장 막차는 조금 더 이를 수 있어요."
    return text


def _item_name(item: ItineraryItem) -> str:
    """구간 표시용 이름 — 해소된 장소명 우선, 없으면 일정 제목."""
    if item.place is not None and item.place.name:
        return item.place.name
    return item.title or "다음 일정"


def itinerary_briefing(
    items: list[ItineraryItem], *, start_from_name: str | None = None
) -> str | None:
    """하루 타임라인 요약 + 한 구간 강조. 이동 구간이 없으면 None(구조화 필드가 설명)."""
    leg_idxs = [i for i, it in enumerate(items) if it.depart_from_prev_at is not None]
    if not leg_idxs:
        return None
    base = f"{len(items)}건 일정 사이 이동 {len(leg_idxs)}구간을 검토했어요."

    def names(i: int) -> tuple[str, str]:
        prev = (start_from_name or "출발지") if i == 0 else _item_name(items[i - 1])
        return prev, _item_name(items[i])

    # 빠듯함은 실현 불가(과거·직전 일정 겹침) 구간으로만 판정 — 새 지표 발명 금지(feasible이 근거).
    tight = next((i for i in leg_idxs if not items[i].feasible), None)
    if tight is not None:
        a, b = names(tight)
        hhmm = items[tight].depart_from_prev_at.strftime("%H:%M")
        return f"{base} 가장 빠듯한 구간: {a} → {b} — {hhmm}에는 나서야 해요."
    a, b = names(leg_idxs[0])  # 실현 불가 구간이 없으면 가장 먼저 나서는 구간만 안내
    hhmm = items[leg_idxs[0]].depart_from_prev_at.strftime("%H:%M")
    return f"{base} 가장 먼저 {a} → {b} 구간은 {hhmm}에 나서세요."


def route_briefing(
    ordered_names: list[str],
    *,
    has_start: bool = True,
    anchored: bool = True,
    first_depart: datetime | None,
    total_travel_min: int | None,
    feasible: bool,
) -> str | None:
    """동선 추천 요약 — 방문 순서 + (시각 앵커 있으면)첫 출발 시각 + 총 이동(ADR-030). 순서 없으면 None.

    수치는 호출부가 넘긴 값 그대로(재계산 금지). 조사-중립 — 이름 뒤엔 받침-불변 조사(부터)만 붙인다.
    출발지가 없으면 첫 leg가 없어 first_depart는 첫 방문 도착 시각일 뿐이라, '나서면'(거짓 출발) 대신
    '가장 먼저 {A}부터 방문' 안내로 바꾼다(display 넛지와 짝, ADR-021 정신 계승).
    anchored=False(depart_at·finish_by 미지정)면 '나서면 HH:MM'은 근거 없는 시각 단정이라 생략한다 —
    시각은 시각 앵커가 있을 때만 노출(순서 질문에 now 날조 회피).
    """
    if not ordered_names:
        return None
    text = f"{' → '.join(ordered_names)} 순서를 추천해요."
    if has_start and anchored and first_depart is not None:
        text += f" {first_depart.strftime('%H:%M')}에 나서면 좋아요."
    elif not has_start:
        text += f" 가장 먼저 {ordered_names[0]}부터 방문하는 순서가 좋아요."
    if total_travel_min is not None:
        text += f" 이동은 총 약 {total_travel_min}분이에요."
    if not feasible:
        text += " 다만 일정이 빠듯하니 방문 수나 체류 시간을 조정해 보세요."
    return text


def slot_briefing(slots: list[AvailableSlot], duration_minutes: int) -> str | None:
    """찾은 빈 시간 안내. 슬롯 없으면 None(기존 message가 사유를 담당)."""
    if not slots:
        return None
    first = slots[0]
    text = (
        f"{first.start.strftime('%H:%M')}~{first.end.strftime('%H:%M')} 사이가 비어 있어요. "
        f"이동 시간을 감안해도 {duration_minutes}분 일정은 충분해요."
    )
    if len(slots) > 1:
        text += f" (외 {len(slots) - 1}개 후보)"
    return text


def weather_briefing(place_name: str, weather: WeatherInfo) -> str:
    """장소·시각 예보 한 문장 + 특이 날씨 조언. 하늘/기온 미상이면 생략형."""
    date_part, _, time_part = weather.fcst_time.partition(" ")
    md = f"{int(date_part[4:6])}/{int(date_part[6:8])}"
    hh = int(time_part[:2])
    sky = _SKY_LABELS.get(weather.sky) if weather.sky is not None else None
    temp = _fmt_temp(weather.temp) if weather.temp is not None else None
    head = f"{place_name} {md} {hh}시 기준"
    if sky and temp is not None:
        text = f"{head} {sky}, {temp}도예요."
    elif temp is not None:
        text = f"{head} 기온 {temp}도예요."
    elif sky:
        text = f"{head} 하늘은 {sky} 상태예요."
    else:
        text = f"{head} 예보를 확인했어요."
    advice = _weather_advice(weather)
    if advice:
        text += f" {advice}"
    return text
