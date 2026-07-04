"""일정 브리핑 display 블록 조립기 (순수 로직, 외부 의존 0).

review_schedule 응답의 구조화 필드를 호스트 LLM이 재조립하다 발화 구조가 무너지는 문제
(R1 실측)에 대응해, 서버가 완제품 마크다운 블록을 만들어 호스트가 그대로 출력하게 한다
(ADR-017 연장). briefing.py는 '이모지 없는 문장' 계약이라 이모지를 쓰는 display는 별도 모듈로
분리한다(리드 문장만 briefing.itinerary_briefing을 재사용 — 엔진→엔진 import).

모든 수치·시각은 호출부가 넘긴 기존 필드 값을 그대로 쓰고 여기서 재계산하지 않는다(예상
도착만 arrive_by − buffer_min 산술 파생 = 출발+이동시간과 동치). 조사-중립(동적 이름 뒤
은/는/이/가 금지)은 briefing 규칙을 계승한다.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import TYPE_CHECKING

from app.engine.briefing import _item_name, itinerary_briefing

if TYPE_CHECKING:  # 타입 힌트만 — 엔진은 Pydantic 모델을 런타임 의존하지 않는다(덕타이핑).
    from app.models import ItineraryItem


def _hhmm(dt: datetime, ref: datetime) -> str:
    """HH:MM 표기 — ref와 날짜가 다르면(자정 넘김) '전날' 접두(briefing 컨벤션)."""
    s = dt.strftime("%H:%M")
    return f"전날 {s}" if dt.date() != ref.date() else s


def _header_label(item: ItineraryItem) -> str:
    """이벤트 헤더 전용 라벨 — 일정 제목 우선(title→place.name→"일정").

    여행 라인(A→B)의 _item_name(place 우선)과 반대 순서다: 헤더는 사용자가 말한 일정
    이름("신림 미팅")이 더 자연스럽고, 이동 구간은 장소명("신림역")이 맞기 때문.
    """
    if item.title:
        return item.title
    if item.place is not None and item.place.name:
        return item.place.name
    return "일정"


def _event_block(n: int, item: ItineraryItem) -> str:
    """이벤트 1건 블록 — 번호·도착시각·라벨 + (이동 있으면) 출발·도착·이동·여유·경고 하위 줄."""
    arrive = item.arrive_by
    lines = [f"{n}. {arrive.strftime('%H:%M')} {_header_label(item)}"]
    leg = item.leg
    if leg is not None and item.depart_from_prev_at is not None:
        eta = arrive - timedelta(minutes=leg.buffer_min)  # 출발+이동시간과 동치
        lines += [
            f"- 출발: {_hhmm(item.depart_from_prev_at, arrive)}",
            f"- 예상 도착: {_hhmm(eta, arrive)}",
            f"- 이동 시간: {leg.total_time_min}분",
            f"- 여유 시간: {leg.buffer_min}분",
        ]
        for note in (leg.note, item.note):  # 심야/배차·과거·겹침 경고 승계(동일 문구 dedupe)
            if note and f"- ⚠️ {note}" not in lines:
                lines.append(f"- ⚠️ {note}")
    return "\n".join(lines)


def _highlights(
    items: list[ItineraryItem],
    leg_idxs: list[int],
    start_from_name: str | None,
    unresolved: tuple[str, ...] | list[str],
) -> list[str]:
    """'오늘 핵심' 불릿 — 전부 기존 필드 파생(날조 금지). 근거 없으면 항목 생략."""

    def names(i: int) -> tuple[str, str]:
        prev = (start_from_name or "출발지") if i == 0 else _item_name(items[i - 1])
        return prev, _item_name(items[i])

    bullets: list[str] = []
    # 최장 이동 구간 — 구간이 2개 이상일 때만(비교 대상이 있어야 '가장 길다'가 성립).
    longest = None
    if len(leg_idxs) >= 2:
        longest = max(leg_idxs, key=lambda i: items[i].leg.total_time_min)
        a, b = names(longest)
        bullets.append(f"{a} → {b} 이동({items[longest].leg.total_time_min}분)이 가장 길어요.")
    # 실현 불가(빠듯) 구간이 있으면 최우선 경고. 없으면 최장 구간(≥2)의 출발 시각을 안내 —
    # 최장 구간 불릿과 짝이라 문맥이 자연스럽다. 구간 1개면 리드 문장이 이미 첫 출발을 말해 생략.
    tight = next((i for i in leg_idxs if not items[i].feasible), None)
    if tight is not None:
        a, b = names(tight)
        hhmm = items[tight].depart_from_prev_at.strftime("%H:%M")
        bullets.append(f"{a} → {b} 구간이 빠듯해요 — {hhmm}에는 나서야 해요.")
    elif longest is not None:
        hhmm = items[longest].depart_from_prev_at.strftime("%H:%M")
        bullets.append(f"{hhmm} 전에는 이동을 시작해야 해요.")
    if unresolved:
        bullets.append(f"위치 미특정으로 이동 계산에서 제외: {', '.join(unresolved)}")
    return bullets


def itinerary_display(
    items: list[ItineraryItem],
    *,
    start_from_name: str | None = None,
    unresolved: tuple[str, ...] | list[str] = (),
    disclaimer: str,
) -> str | None:
    """하루 타임라인을 호스트가 그대로 출력할 완제품 블록으로. items가 비면 None.

    이동 구간이 하나도 없어도 이벤트 블록만으로 생성한다(일정 나열 가치는 있음). disclaimer는
    순수성 유지를 위해 인자로 받는다(모델 상수를 엔진이 import하지 않음).
    """
    if not items:
        return None
    leg_idxs = [
        i for i, it in enumerate(items)
        if it.leg is not None and it.depart_from_prev_at is not None
    ]
    sections = ["📅 일정 브리핑"]
    lead = itinerary_briefing(items, start_from_name=start_from_name)
    if lead:  # 이동 구간이 없으면 None → 생략
        sections.append(lead)
    sections += [_event_block(n, it) for n, it in enumerate(items, start=1)]
    highlights = _highlights(items, leg_idxs, start_from_name, unresolved)
    if highlights:
        sections.append("✅ 오늘 핵심\n" + "\n".join(f"- {b}" for b in highlights))
    sections.append(f"⚠️ 참고\n{disclaimer}")
    return "\n\n".join(sections)
