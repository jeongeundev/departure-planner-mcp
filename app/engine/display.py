"""일정 브리핑 display 블록 조립기 (순수 로직, 외부 의존 0).

review_schedule 응답의 구조화 필드를 호스트 LLM이 재조립하다 발화 구조가 무너지는 문제
(R1 실측)에 대응해, 서버가 완제품 마크다운 블록을 만들어 호스트가 그대로 출력하게 한다
(ADR-017 연장). briefing.py는 '이모지 없는 문장' 계약이라 이모지를 쓰는 display는 별도 모듈로
분리한다(리드 문장만 briefing.itinerary_briefing을 재사용 — 엔진→엔진 import).

타임라인 계약: 각 구간은 '출발 행(🚶) → 이벤트 행(📍)' 순의 단일 섹션으로 이어지고, 이벤트
행의 시각이 도착 목표를 담당한다(별도 '예상 도착' 행 없음). 모든 수치·시각은 호출부가 넘긴
기존 필드 값을 그대로 쓰고 여기서 재계산하지 않는다. 러시아워·배차 간격 판정은 정보성 안내일
뿐 버퍼·출발시각 산식에는 전혀 영향을 주지 않는다(ADR-007 — 분 가산·시각 계산 금지). 조사-
중립(동적 이름 뒤 은/는/이/가 금지)은 briefing 규칙을 계승한다.
"""

from __future__ import annotations

from datetime import datetime, time
from typing import TYPE_CHECKING

from app.engine.briefing import _item_name, itinerary_briefing
from app.engine.buffer import BufferPolicy

if TYPE_CHECKING:  # 타입 힌트만 — 엔진은 Pydantic 모델을 런타임 의존하지 않는다(덕타이핑).
    from app.models import ItineraryItem

_MODE_LABELS = {"subway": "지하철", "bus": "버스", "mixed": "대중교통"}
# 수도권 출근/퇴근 첨두 시간대 — 정보성 판정(분 가산 없음).
_RUSH_WINDOWS = ((time(7, 0), time(9, 0)), (time(17, 30), time(19, 30)))
# leg당 배차대기 상한(ADR-014)과 동일 임계값을 배차 경고 기준으로도 재사용(단일 출처).
_LONG_HEADWAY_MIN = BufferPolicy().headway_cap_min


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


def _mode_label(mode) -> str:
    """RouteMode → 한글 라벨. RouteMode는 (str, Enum)이라 멤버 해시가 str 키와 어긋나므로
    반드시 .value로 조회한다(Enum 멤버를 str 키 dict에 그대로 넣으면 miss)."""
    return _MODE_LABELS.get(getattr(mode, "value", mode), "이동")


def _overlaps_rush_hour(depart: datetime, arrive: datetime) -> bool:
    """주중(월–금)이고 [depart, arrive]가 러시아워 창과 겹치면 True(정보성 판정, 분 가산 없음).

    자정 넘김 대비 depart/arrive 양 날짜를 각각 검사하고 주말 날짜는 건너뛴다. 겹침 판정은
    (depart < 창끝 and arrive > 창시작) — 경계 정시 접촉(도착=창시작·출발=창끝)은 미겹침.
    """
    for d in {depart.date(), arrive.date()}:
        if d.weekday() >= 5:  # 주말 날짜는 skip
            continue
        for win_start, win_end in _RUSH_WINDOWS:
            start = datetime.combine(d, win_start)
            end = datetime.combine(d, win_end)
            if depart < end and arrive > start:
                return True
    return False


def _event_row(item: ItineraryItem) -> str:
    """이벤트 행 — '- HH:MM 📍 라벨' + (place.name이 라벨과 다를 때만) ' — 장소명'.

    라벨=장소명일 땐 접미를 생략해 '신림역 — 신림역' 중복을 막는다.
    """
    label = _header_label(item)
    row = f"- {item.arrive_by:%H:%M} 📍 {label}"
    place = item.place
    if place is not None and place.name and place.name != label:
        row += f" — {place.name}"
    return row


def _departure_row(item: ItineraryItem, origin: str | None) -> str:
    """출발 행 — '- HH:MM 🚶 출발(origin?) → 목적지 (수단 N분 · 여유 M분)'.

    구분자는 정확히 ' · '(공백+가운뎃점+공백), 괄호 앞 공백 1개. origin은 첫 구간에만.
    """
    leg = item.leg
    dep = _hhmm(item.depart_from_prev_at, item.arrive_by)
    origin_part = f"({origin})" if origin else ""
    return (
        f"- {dep} 🚶 출발{origin_part} → {_item_name(item)} "
        f"({_mode_label(leg.mode)} {leg.total_time_min}분 · 여유 {leg.buffer_min}분)"
    )


def _advisory_bullets(items: list[ItineraryItem], leg_idxs: list[int]) -> list[str]:
    """정보성 참고 불릿 — 러시아워/배차 간격은 bool 판정만(분 가산·시각 계산 금지, ADR-007)."""
    bullets: list[str] = []
    if any(
        _overlaps_rush_hour(items[i].depart_from_prev_at, items[i].arrive_by)
        for i in leg_idxs
    ):
        bullets.append("출퇴근 혼잡 시간대 이동이 있어요. 여유를 더 두세요.")
    if any(
        max(getattr(items[i].leg, "transit_intervals", ()) or (), default=0) >= _LONG_HEADWAY_MIN
        for i in leg_idxs
    ):
        bullets.append("배차 간격이 긴 노선이 있어 대기가 길 수 있어요.")
    return bullets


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
        # 사실만 말하면 사용자가 "왜 빠졌지"에서 멈춘다(R3 실측) — 회복 경로를 함께 안내.
        bullets.append(
            f"위치 미특정으로 이동 계산에서 제외: {', '.join(unresolved)}"
            " — 정확한 역명·주소를 알려주시면 다시 계산해요."
        )
    return bullets


def itinerary_display(
    items: list[ItineraryItem],
    *,
    start_from_name: str | None = None,
    unresolved: tuple[str, ...] | list[str] = (),
    disclaimer: str,
    attribution: str | None = None,
) -> str | None:
    """하루 타임라인을 호스트가 그대로 출력할 완제품 블록으로. items가 비면 None.

    이동 구간이 하나도 없어도 이벤트 행만으로 생성한다(일정 나열 가치는 있음). disclaimer·
    attribution은 순수성 유지를 위해 인자로 받는다(모델 상수를 엔진이 import하지 않음).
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

    # 타임라인 단일 섹션: 각 구간은 출발 행 → (경고) → 이벤트 행 순. 비단조여도 재정렬 금지.
    rows: list[str] = []
    for i, it in enumerate(items):
        if i in leg_idxs:
            rows.append(_departure_row(it, origin=start_from_name if i == 0 else None))
            seen: set[str] = set()  # leg.note==item.note 중복 승계 방지
            for note in (it.leg.note, it.note):
                if note and note not in seen:
                    seen.add(note)
                    rows.append(f"  - ⚠️ {note}")
        rows.append(_event_row(it))
    sections.append("\n".join(rows))

    highlights = _highlights(items, leg_idxs, start_from_name, unresolved)
    if highlights:
        sections.append("✅ 오늘 핵심\n" + "\n".join(f"- {b}" for b in highlights))
    if start_from_name is None:  # 출발지 미제공이면 첫 구간 계산 유도
        sections.append("💡 출발지를 알려주시면 첫 일정까지의 이동도 계산해 드려요.")

    notes = _advisory_bullets(items, leg_idxs) + [disclaimer]  # 조건부 먼저, 정적 disclaimer 마지막
    sections.append("⚠️ 참고\n" + "\n".join(f"- {b}" for b in notes))
    if attribution:  # ODsay ToS 출처 표기 — 맨 끝 단독 푸터 한 줄
        sections.append(attribution)
    return "\n\n".join(sections)
