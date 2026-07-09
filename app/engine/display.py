"""일정 브리핑 display 블록 조립기 (순수 로직, 외부 의존 0).

review_schedule 응답의 구조화 필드를 호스트 LLM이 재조립하다 발화 구조가 무너지는 문제
(R1 실측)에 대응해, 서버가 완제품 마크다운 블록을 만들어 호스트가 그대로 출력하게 한다
(ADR-017 연장). briefing.py는 '이모지 없는 문장' 계약이라 이모지를 쓰는 display는 별도 모듈로
분리한다(리드 문장만 briefing.itinerary_briefing을 재사용 — 엔진→엔진 import).

타임라인 계약: 각 구간은 '출발 행(⏰) → (경로 상세) → 이벤트 행(📍)' 순의 단일 섹션으로
이어지고, 이벤트 행의 시각이 도착 목표를 담당한다(별도 '예상 도착' 행 없음). 출발 행은
'출발지 → 도착지'를 항상 표기하고(첫 구간은 start_from, 중간 구간은 직전 도착지), 경로 상세가
있으면 '  - 경로: …' 하위 줄로 붙인다. 요약은 '⏰ 출발 시각' 섹션으로 구간별 출발 시각을 낸다
(display v3 — R4 피드백). 모든 수치·시각은 호출부가 넘긴 기존 필드 값을 그대로 쓰고 여기서
재계산하지 않는다. 러시아워·배차 간격 판정은 정보성 안내일 뿐 버퍼·출발시각 산식에는 전혀
영향을 주지 않는다(ADR-007 — 분 가산·시각 계산 금지). ODsay 출처 표기는 참고 마지막 불릿
끝 괄호로 축약한다(단독 푸터 줄 없음). 조사-중립(동적 이름 뒤 은/는/이/가 금지)은 briefing
규칙을 계승한다.
"""

from __future__ import annotations

from datetime import datetime, time
from typing import TYPE_CHECKING

from app.engine.briefing import _item_name, itinerary_briefing
from app.engine.buffer import BufferPolicy

if TYPE_CHECKING:  # 타입 힌트만 — 엔진은 Pydantic 모델을 런타임 의존하지 않는다(덕타이핑).
    from app.models import ItineraryItem, TimelineItem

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
    return "(제목 미상) 일정"  # time-only busy(제목·장소 없음) — 등록 유도(결정 ③)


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


def _leg_origin(items: list[ItineraryItem], i: int, start_from_name: str | None) -> str:
    """구간 i의 출발지 이름 — 첫 구간은 start_from(없으면 '출발지'), 중간은 직전 도착지."""
    return (start_from_name or "출발지") if i == 0 else _item_name(items[i - 1])


def _departure_row(items: list[ItineraryItem], i: int, start_from_name: str | None) -> str:
    """출발 행 — '- ⏰ HH:MM 출발 · 출발지 → 도착지 (수단 N분 · 여유 M분)'. 출발지는 항상 표기.

    ⏰·'출발'로 '나가야 하는 시각'을 일정 행(📍)과 시각적으로 구분한다(핵심 가치=언제 출발).
    구분자는 정확히 ' · '(공백+가운뎃점+공백), 괄호 앞 공백 1개.
    """
    item = items[i]
    leg = item.leg
    dep = _hhmm(item.depart_from_prev_at, item.arrive_by)
    origin = _leg_origin(items, i, start_from_name)
    return (
        f"- ⏰ {dep} 출발 · {origin} → {_item_name(item)} "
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


def _departure_summary(
    items: list[ItineraryItem],
    leg_idxs: list[int],
    start_from_name: str | None,
    unresolved: tuple[str, ...] | list[str],
) -> list[str]:
    """'⏰ 출발 시각' 불릿 — 구간별 출발 시각·구간(이동 정보 없이) + 빠듯/미특정 경고.

    전부 기존 필드 파생(날조 금지). 출발 리스트·빠듯·미특정 중 하나라도 있어야 섹션이 렌더된다.
    """

    def names(i: int) -> tuple[str, str]:
        return _leg_origin(items, i, start_from_name), _item_name(items[i])

    bullets: list[str] = []
    # 구간별 출발 시각·구간만(수단·여유 등 이동 정보는 타임라인이 담당 — 요약은 짧게).
    for i in leg_idxs:
        a, b = names(i)
        dep = _hhmm(items[i].depart_from_prev_at, items[i].arrive_by)
        bullets.append(f"{dep} {a} → {b}")
    # 실현 불가(빠듯) 구간은 별도 경고로 재차 강조(첫 구간이 빠듯할 수도 있어 요약과 별개).
    tight = next((i for i in leg_idxs if not items[i].feasible), None)
    if tight is not None:
        a, b = names(tight)
        hhmm = items[tight].depart_from_prev_at.strftime("%H:%M")
        bullets.append(f"{a} → {b} 구간이 빠듯해요 — {hhmm}에는 나서야 해요.")
    if unresolved:
        # 사실만 말하면 사용자가 "왜 빠졌지"에서 멈춘다(R3 실측) — 회복 경로를 함께 안내.
        bullets.append(
            f"위치 미특정으로 이동 계산에서 제외: {', '.join(unresolved)}"
            " — 정확한 역명·주소를 알려주시면 다시 계산해요."
        )
    return bullets


def _route_travel_rows(it: TimelineItem, *, anchored: bool = True) -> list[str]:
    """이동(travel) 행 — anchored면 '- ⏰ HH:MM 출발 · 출발지 → 도착지 (수단 N분 · 여유 M분)',
    unanchored면 '- 🚶 출발지 → 도착지 (수단 약 N분)' + 경로·경고 하위 줄.

    leg가 없으면(경로 미상) '(경로 미상)'으로 표기하고 시간을 날조하지 않는다(ADR-030 ⓓ).
    anchored=False면 절대 출발시각(HH:MM)·여유(도착 제약 없으면 무의미)를 빼고 구간 소요만 낸다.
    marker는 review(_departure_row)와 통일 — 시각이 있으면 '⏰ HH:MM 출발 ·'로 나가야 하는 순간을
    강조하고, 시각이 없으면(unanchored) '🚶'만(출발 시각을 날조하지 않음).
    """
    origin = it.origin.name if it.origin is not None and it.origin.name else "출발지"
    dest = it.place.name if it.place is not None and it.place.name else "다음 장소"
    marker = f"⏰ {it.start:%H:%M} 출발 · " if anchored else "🚶 "
    leg = it.leg
    if leg is not None:
        detail = (
            f"({_mode_label(leg.mode)} {leg.total_time_min}분 · 여유 {leg.buffer_min}분)"
            if anchored
            else f"({_mode_label(leg.mode)} 약 {leg.total_time_min}분)"
        )
        head = f"- {marker}{origin} → {dest} {detail}"
    else:
        head = f"- {marker}{origin} → {dest} (경로 미상)"
    rows = [head]
    path_summary = getattr(leg, "path_summary", None) if leg is not None else None
    if path_summary:
        rows.append(f"  - 경로: {path_summary}")
    if it.note:
        rows.append(f"  - ⚠️ {it.note}")
    return rows


def _route_visit_row(it: TimelineItem, *, anchored: bool = True) -> str:
    """방문(schedule) 행 — '- HH:MM 📍 이름 (체류 ~HH:MM)'. end 없으면 체류 표기 생략.

    anchored=False면 절대 시각·체류창을 빼고 방문 이름만 낸다(시각 근거 없음).
    """
    name = it.title or (it.place.name if it.place is not None and it.place.name else "방문")
    if not anchored:
        return f"- 📍 {name}"
    row = f"- {it.start:%H:%M} 📍 {name}"
    if it.end is not None:
        row += f" (체류 ~{it.end:%H:%M})"
    return row


def route_display(
    timeline: list[TimelineItem],
    *,
    lead: str | None,
    rationale: str | None,
    alternatives: list[tuple[list[str], int | None]],
    default_stay_used: bool,
    show_start_nudge: bool = False,
    anchored: bool = True,
    disclaimer: str,
    attribution: str | None = None,
) -> str | None:
    """동선 추천을 호스트가 그대로 출력할 완제품 블록으로(ADR-030). timeline이 비면 None.

    방문(📍)·이동(⏰ 출발·시각 없으면 🚶)을 시간순으로 낸 뒤 '🧭 방문 순서 근거'와 '⚠️ 참고'를 붙인다.
    마지막 항목이 이동이면(=종료지로 향하는 leg) 그 뒤에 '📍 {종료지} 도착' 행을 덧붙인다. 출발지가
    없으면(show_start_nudge) 첫 장소까지 이동 계산을 유도하는 💡 넛지를 넣는다(비차단, ADR-021 정신).
    anchored=False(depart_at·finish_by 미지정)면 절대 시각·체류창을 빼고 순서+구간 소요만 내며, 시각을
    알려달라는 안내를 붙인다 — 시각은 시각 앵커가 있을 때만(근거 없는 now 날조 회피).
    모든 수치는 호출부가 넘긴 값 그대로다(재계산 금지). disclaimer·attribution은 인자로 받는다.
    """
    if not timeline:
        return None
    sections = ["📅 동선 추천"]
    if lead:
        sections.append(lead)

    rows: list[str] = []
    for i, it in enumerate(timeline):
        if getattr(it.kind, "value", it.kind) == "travel":
            rows.extend(_route_travel_rows(it, anchored=anchored))
            if i == len(timeline) - 1:  # 마지막이 이동 = 종료지행 → 도착 표시(end_place)
                dest = it.place.name if it.place is not None and it.place.name else "도착지"
                arrive = f"{it.end:%H:%M} " if anchored and it.end is not None else ""
                rows.append(f"- {arrive}📍 {dest} 도착")
        else:
            rows.append(_route_visit_row(it, anchored=anchored))
    sections.append("\n".join(rows))

    if not anchored:  # 시각 앵커 없음 — 도착·여유 계산은 출발시각이 있어야 성립
        sections.append("※ 출발 시각을 알려주시면 도착·여유까지 계산해 드려요.")

    if rationale:
        block = ["🧭 방문 순서 근거", rationale]
        for names, total in alternatives:
            suffix = f" · 총 이동 {total}분" if total is not None else ""
            block.append(f"- 대안: {' → '.join(names)}{suffix}")
        sections.append("\n".join(block))

    if show_start_nudge:  # 출발지 미제공 — 첫 장소까지 이동 계산 유도(비차단)
        sections.append("💡 출발지를 알려주시면 첫 장소까지 이동도 계산해요.")

    notes: list[str] = []
    if default_stay_used and anchored:  # unanchored면 체류창 미표시 → 가정 문구도 생략
        notes.append("체류 시간을 지정하지 않은 방문은 기본 60분으로 가정했어요.")
    notes.append(disclaimer)
    if attribution:  # ODsay ToS 출처 표기 — 마지막 불릿 끝 괄호로 축약
        notes[-1] = f"{notes[-1]} ({attribution})"
    sections.append("⚠️ 참고\n" + "\n".join(f"- {b}" for b in notes))
    return "\n\n".join(sections)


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

    # 타임라인 단일 섹션: 각 구간은 출발 행 → (경로 상세) → (경고) → 이벤트 행 순. 재정렬 금지.
    rows: list[str] = []
    for i, it in enumerate(items):
        if i in leg_idxs:
            rows.append(_departure_row(items, i, start_from_name))
            path_summary = getattr(it.leg, "path_summary", None)
            if path_summary:  # 어떻게 가는지 — 승하차역·노선 요약을 하위 줄로(R4 피드백)
                rows.append(f"  - 경로: {path_summary}")
            seen: set[str] = set()  # leg.note==item.note 중복 승계 방지
            for note in (it.leg.note, it.note):
                if note and note not in seen:
                    seen.add(note)
                    rows.append(f"  - ⚠️ {note}")
        rows.append(_event_row(it))
    sections.append("\n".join(rows))

    summary = _departure_summary(items, leg_idxs, start_from_name, unresolved)
    if summary:
        sections.append("⏰ 출발 시각\n" + "\n".join(f"- {b}" for b in summary))
    if start_from_name is None:  # 출발지 미제공이면 첫 구간 계산 유도
        sections.append("💡 출발지를 알려주시면 첫 일정까지의 이동도 계산해 드려요.")

    notes = _advisory_bullets(items, leg_idxs) + [disclaimer]  # 조건부 먼저, 정적 disclaimer 마지막
    if attribution:  # ODsay ToS 출처 표기 — 마지막 불릿 끝 괄호로 축약(단독 푸터 줄 없음)
        notes[-1] = f"{notes[-1]} ({attribution})"
    sections.append("⚠️ 참고\n" + "\n".join(f"- {b}" for b in notes))
    return "\n\n".join(sections)
