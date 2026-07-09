"""일정 브리핑 display 블록 테스트 (순수 함수 — exact-string 단위 검증).

호스트가 그대로 출력할 완제품 마크다운 블록. 이모지 헤더는 display 한정(briefing은 무이모지).
타임라인은 '출발 행(🚶) → (경로 상세) → 이벤트 행(📍)' 순이고 이벤트 행 시각이 도착 목표를 담당한다.
모든 출발 행은 '출발지 → 도착지'를 항상 표기하고, 요약은 '⏰ 출발 시각' 섹션으로 낸다(display v3).
러시아워·배차 판정은 정보성 안내일 뿐 버퍼·시각 산식에 영향 없음(ADR-007). 조사-중립.
"""

from datetime import datetime

from app.engine.display import itinerary_display, route_display
from app.models import (
    DISCLAIMER,
    ItineraryItem,
    PlaceRef,
    RouteMode,
    RouteOption,
    TimelineItem,
    TimelineKind,
)

ATTRIB = "powered by ODsay"
SILLIM = PlaceRef(name="신림역", x=126.929, y=37.484)
PANGYO = PlaceRef(name="판교역", x=127.111, y=37.394)


def _route(**over):
    base = dict(
        mode=RouteMode.SUBWAY,
        total_time_min=19,
        walk_min=3,
        transfer_count=0,
        buffer_min=8,
        buffer_breakdown={"base": 8},
    )
    base.update(over)
    return RouteOption(**base)


def _item(
    place, arr, dep=None, *, total=19, buffer=8, feasible=True, title=None,
    leg_note=None, item_note=None, mode=RouteMode.SUBWAY, intervals=(), path_summary=None,
):
    leg = None
    if dep is not None:
        leg = _route(
            total_time_min=total, buffer_min=buffer, recommended_departure=dep,
            note=leg_note, mode=mode, transit_intervals=intervals, path_summary=path_summary,
        )
    return ItineraryItem(
        title=title,
        place=place,
        arrive_by=arr,
        depart_from_prev_at=dep,
        leg=leg,
        feasible=feasible,
        note=item_note,
    )


def test_full_block_two_events_with_start_from():
    # 목표 포맷 전체 블록 exact-string. 출발 행은 출발지→도착지 항상 표기, ⏰ 출발 시각 요약,
    # disclaimer는 참고 마지막 불릿, attribution은 그 불릿 끝 괄호(단독 푸터 줄 없음).
    items = [
        _item(SILLIM, datetime(2026, 6, 30, 11, 0), datetime(2026, 6, 30, 10, 5), total=47, title="신림역 미팅"),
        _item(PANGYO, datetime(2026, 6, 30, 16, 0), datetime(2026, 6, 30, 14, 45), total=67, title="판교 회의"),
    ]
    out = itinerary_display(items, start_from_name="집", disclaimer=DISCLAIMER, attribution=ATTRIB)
    assert out == (
        "📅 일정 브리핑\n"
        "\n"
        "2건 일정 사이 이동 2구간을 검토했어요. 가장 먼저 집 → 신림역 구간은 10:05에 나서세요.\n"
        "\n"
        "- ⏰ 10:05 출발 · 집 → 신림역 (지하철 47분 · 여유 8분)\n"
        "- 11:00 📍 신림역 미팅 — 신림역\n"
        "- ⏰ 14:45 출발 · 신림역 → 판교역 (지하철 67분 · 여유 8분)\n"
        "- 16:00 📍 판교 회의 — 판교역\n"
        "\n"
        "⏰ 출발 시각\n"
        "- 10:05 집 → 신림역\n"
        "- 14:45 신림역 → 판교역\n"
        "\n"
        "⚠️ 참고\n"
        "- " + DISCLAIMER + " (" + ATTRIB + ")"
    )


def test_full_block_with_path_summary_sublines():
    # 경로 상세(path_summary)는 각 출발 행 바로 아래 '  - 경로: …' 하위 줄로 노출.
    items = [
        _item(SILLIM, datetime(2026, 6, 30, 11, 0), datetime(2026, 6, 30, 10, 5), total=47,
              title="신림역 미팅", path_summary="신정 -[수도권 2호선]- 신도림"),
        _item(PANGYO, datetime(2026, 6, 30, 16, 0), datetime(2026, 6, 30, 14, 45), total=67,
              title="판교 회의", path_summary="신도림 -[수도권 2호선]- 강남"),
    ]
    out = itinerary_display(items, start_from_name="집", disclaimer=DISCLAIMER, attribution=ATTRIB)
    assert out == (
        "📅 일정 브리핑\n"
        "\n"
        "2건 일정 사이 이동 2구간을 검토했어요. 가장 먼저 집 → 신림역 구간은 10:05에 나서세요.\n"
        "\n"
        "- ⏰ 10:05 출발 · 집 → 신림역 (지하철 47분 · 여유 8분)\n"
        "  - 경로: 신정 -[수도권 2호선]- 신도림\n"
        "- 11:00 📍 신림역 미팅 — 신림역\n"
        "- ⏰ 14:45 출발 · 신림역 → 판교역 (지하철 67분 · 여유 8분)\n"
        "  - 경로: 신도림 -[수도권 2호선]- 강남\n"
        "- 16:00 📍 판교 회의 — 판교역\n"
        "\n"
        "⏰ 출발 시각\n"
        "- 10:05 집 → 신림역\n"
        "- 14:45 신림역 → 판교역\n"
        "\n"
        "⚠️ 참고\n"
        "- " + DISCLAIMER + " (" + ATTRIB + ")"
    )


def test_path_summary_absent_omits_subline():
    # path_summary가 없으면 '  - 경로:' 줄을 넣지 않는다(날조 금지).
    item = _item(SILLIM, datetime(2026, 6, 30, 11, 0), datetime(2026, 6, 30, 10, 5), total=47)
    out = itinerary_display([item], start_from_name="집", disclaimer=DISCLAIMER)
    assert "경로:" not in out


def test_path_summary_precedes_note_subline():
    # 경로 상세는 note 경고 하위 불릿보다 먼저 온다(출발 행 → 경로 → ⚠️ 순).
    item = _item(
        SILLIM, datetime(2026, 6, 30, 1, 0), datetime(2026, 6, 29, 23, 46), total=19, buffer=5,
        path_summary="신정 -[수도권 2호선]- 신도림", leg_note="심야 시간대라 막차 운행 여부를 확인하세요.",
    )
    out = itinerary_display([item], start_from_name="집", disclaimer=DISCLAIMER)
    assert "  - 경로: 신정 -[수도권 2호선]- 신도림" in out
    assert out.index("  - 경로:") < out.index("  - ⚠️ 심야 시간대라 막차 운행 여부를 확인하세요.")


def test_no_legs_events_only():
    # 이동 구간이 없으면 리드·⏰ 출발 시각 생략, 이벤트 행만 + (start_from 없어) 💡 + 참고.
    items = [_item(SILLIM, datetime(2026, 6, 30, 13, 0))]
    out = itinerary_display(items, disclaimer=DISCLAIMER, attribution=ATTRIB)
    assert out == (
        "📅 일정 브리핑\n"
        "\n"
        "- 13:00 📍 신림역\n"
        "\n"
        "💡 출발지를 알려주시면 첫 일정까지의 이동도 계산해 드려요.\n"
        "\n"
        "⚠️ 참고\n"
        "- " + DISCLAIMER + " (" + ATTRIB + ")"
    )
    assert "⏰ 출발 시각" not in out


def test_cross_midnight_shows_prev_day():
    # 자정 넘김: 출발이 전날이면 '전날' 접두, 도착(당일)은 접두 없음. ⏰ 요약에도 동일 적용.
    items = [
        _item(SILLIM, datetime(2026, 6, 30, 1, 0), datetime(2026, 6, 29, 23, 46), total=19, buffer=5),
    ]
    out = itinerary_display(items, start_from_name="집", disclaimer=DISCLAIMER)
    assert "- ⏰ 전날 23:46 출발 · 집 → 신림역 (지하철 19분 · 여유 5분)" in out
    assert "- 01:00 📍 신림역" in out
    assert "⏰ 출발 시각\n- 전날 23:46 집 → 신림역" in out


def test_infeasible_leg_kept_as_tight_warning():
    # feasible=False 구간은 ⏰ 섹션에서 빠듯 경고로 유지. '가장 길어요'·'이동을 시작' 불릿은 폐지.
    items = [
        _item(SILLIM, datetime(2026, 6, 30, 13, 0), datetime(2026, 6, 30, 12, 33), total=19),
        _item(PANGYO, datetime(2026, 6, 30, 17, 0), datetime(2026, 6, 30, 16, 33), total=67, feasible=False),
    ]
    out = itinerary_display(items, start_from_name="집", disclaimer=DISCLAIMER)
    assert "- 신림역 → 판교역 구간이 빠듯해요 — 16:33에는 나서야 해요." in out
    assert "이동을 시작해야 해요" not in out
    assert "가장 길어요" not in out
    # 빠듯 구간도 ⏰ 출발 리스트엔 그대로 실린다.
    assert "- 16:33 신림역 → 판교역" in out


def test_unresolved_line_present():
    items = [_item(SILLIM, datetime(2026, 6, 30, 13, 0), datetime(2026, 6, 30, 12, 33))]
    out = itinerary_display(
        items, start_from_name="집", unresolved=["신도림", "친구"], disclaimer=DISCLAIMER
    )
    # 사실 + 회복 유도(정확한 이름을 주면 재계산)를 한 불릿에 — R3 실측: 사실만 말하면
    # 사용자가 "왜 빠졌지"에서 멈춘다. ⏰ 출발 시각 섹션에 유지.
    assert "⏰ 출발 시각" in out
    assert (
        "- 위치 미특정으로 이동 계산에서 제외: 신도림, 친구"
        " — 정확한 역명·주소를 알려주시면 다시 계산해요." in out
    )


def test_leg_and_item_notes_carried():
    # 경고 승계는 출발 행 아래 2칸 들여쓰기 하위 불릿.
    items = [
        _item(
            SILLIM, datetime(2026, 6, 30, 1, 0), datetime(2026, 6, 29, 23, 46), total=19, buffer=5,
            leg_note="심야 시간대라 막차 운행 여부를 확인하세요.",
            item_note="직전 일정과 겹칠 수 있어요.",
        ),
    ]
    out = itinerary_display(items, disclaimer=DISCLAIMER)
    assert "  - ⚠️ 심야 시간대라 막차 운행 여부를 확인하세요." in out
    assert "  - ⚠️ 직전 일정과 겹칠 수 있어요." in out


def test_josa_neutral_dynamic_names():
    # 동적 장소명 뒤에 조사가 붙지 않는다(조사-중립 문형).
    items = [
        _item(SILLIM, datetime(2026, 6, 30, 11, 0), datetime(2026, 6, 30, 10, 5), total=47),
        _item(PANGYO, datetime(2026, 6, 30, 16, 0), datetime(2026, 6, 30, 14, 45), total=67),
    ]
    out = itinerary_display(items, start_from_name="집", disclaimer=DISCLAIMER)
    for josa in ("신림역은", "신림역이", "신림역을", "신림역으로", "판교역은", "판교역이", "판교역을", "판교역으로"):
        assert josa not in out


def test_single_leg_shows_departure_summary_no_highlight():
    # 이동 구간 1개여도 ⏰ 출발 시각 섹션에 그 출발을 싣는다. 폐지된 '핵심'·'가장 길어요' 불릿은 부재.
    items = [_item(SILLIM, datetime(2026, 6, 30, 13, 0), datetime(2026, 6, 30, 12, 33))]
    out = itinerary_display(items, start_from_name="집", disclaimer=DISCLAIMER)
    assert "✅ 오늘 핵심" not in out
    assert "이동을 시작해야 해요" not in out and "가장 길어요" not in out
    assert "⏰ 출발 시각\n- 12:33 집 → 신림역" in out


def test_header_label_fallback_order():
    # 라벨 폴백: title → place.name → "(제목 미상) 일정"(time-only busy 등록 유도, 결정 ③).
    titled = _item(SILLIM, datetime(2026, 6, 30, 13, 0), title="신림 미팅")
    placed = _item(SILLIM, datetime(2026, 6, 30, 13, 0))
    bare = _item(None, datetime(2026, 6, 30, 13, 0))
    assert "- 13:00 📍 신림 미팅 — 신림역" in itinerary_display([titled], disclaimer=DISCLAIMER)
    assert "- 13:00 📍 신림역" in itinerary_display([placed], disclaimer=DISCLAIMER)
    assert "- 13:00 📍 (제목 미상) 일정" in itinerary_display([bare], disclaimer=DISCLAIMER)


def test_empty_items_returns_none():
    assert itinerary_display([], disclaimer=DISCLAIMER) is None


def test_departure_rows_always_show_origin():
    # 모든 출발 행이 '출발지 → 도착지'를 표기 — 첫 구간은 start_from, 중간 구간은 직전 도착지.
    items = [
        _item(SILLIM, datetime(2026, 6, 30, 11, 0), datetime(2026, 6, 30, 10, 5), total=47, title="신림역 미팅"),
        _item(PANGYO, datetime(2026, 6, 30, 16, 0), datetime(2026, 6, 30, 14, 45), total=67, title="판교 회의"),
    ]
    out = itinerary_display(items, start_from_name="집", disclaimer=DISCLAIMER)
    assert "- ⏰ 10:05 출발 · 집 → 신림역 (지하철 47분 · 여유 8분)" in out
    assert "- ⏰ 14:45 출발 · 신림역 → 판교역 (지하철 67분 · 여유 8분)" in out
    assert "출발(" not in out and "🚶 출발 →" not in out  # 'origin?' 괄호·bare '출발' 폐지


def test_departure_row_origin_falls_back_when_no_start_from():
    # start_from 미제공이면 첫 구간 출발지는 '출발지'로 표기(임의 이름 날조 금지).
    items = [_item(SILLIM, datetime(2026, 6, 30, 11, 0), datetime(2026, 6, 30, 10, 5), total=47)]
    out = itinerary_display(items, disclaimer=DISCLAIMER)
    assert "- ⏰ 10:05 출발 · 출발지 → 신림역 (지하철 47분 · 여유 8분)" in out


def test_event_row_omits_place_suffix_when_same_as_label():
    # title 없음 → 라벨=장소명 → ' — 장소명' 접미 생략(중복 방지).
    items = [_item(SILLIM, datetime(2026, 6, 30, 11, 0))]
    out = itinerary_display(items, disclaimer=DISCLAIMER)
    assert "- 11:00 📍 신림역" in out
    assert "신림역 — 신림역" not in out


def test_mode_label_bus_and_mixed():
    # RouteMode Enum 멤버가 .value 조회로 라벨에 매핑돼야 한다(str,Enum 키 miss 방지).
    bus = _item(SILLIM, datetime(2026, 6, 30, 11, 0), datetime(2026, 6, 30, 10, 5), total=30, mode=RouteMode.BUS)
    assert "(버스 30분 · 여유 8분)" in itinerary_display([bus], disclaimer=DISCLAIMER)
    mixed = _item(SILLIM, datetime(2026, 6, 30, 11, 0), datetime(2026, 6, 30, 10, 5), total=30, mode=RouteMode.MIXED)
    assert "(대중교통 30분 · 여유 8분)" in itinerary_display([mixed], disclaimer=DISCLAIMER)


def test_rush_hour_bullet_weekday_overlap():
    # 화요일 08:10 출발 → 09:00 도착이 07:00-09:00 창과 겹침 → 혼잡 불릿.
    items = [_item(SILLIM, datetime(2026, 6, 30, 9, 0), datetime(2026, 6, 30, 8, 10), total=50)]
    out = itinerary_display(items, start_from_name="집", disclaimer=DISCLAIMER)
    assert "출퇴근 혼잡 시간대 이동이 있어요. 여유를 더 두세요." in out


def test_rush_hour_bullet_absent_weekend():
    # 2026-07-04(토) 동일 시각 → 주말이라 혼잡 불릿 없음.
    items = [_item(SILLIM, datetime(2026, 7, 4, 9, 0), datetime(2026, 7, 4, 8, 10), total=50)]
    out = itinerary_display(items, start_from_name="집", disclaimer=DISCLAIMER)
    assert "출퇴근 혼잡 시간대 이동이 있어요" not in out


def test_rush_hour_boundary_touch_no_bullet():
    # 경계 정시 접촉은 미겹침: 도착=07:00(창 시작), 출발=09:00(창 끝) 둘 다 불릿 없음.
    arrive_edge = _item(SILLIM, datetime(2026, 6, 30, 7, 0), datetime(2026, 6, 30, 6, 30), total=30)
    depart_edge = _item(SILLIM, datetime(2026, 6, 30, 9, 40), datetime(2026, 6, 30, 9, 0), total=40)
    assert "출퇴근 혼잡" not in itinerary_display([arrive_edge], start_from_name="집", disclaimer=DISCLAIMER)
    assert "출퇴근 혼잡" not in itinerary_display([depart_edge], start_from_name="집", disclaimer=DISCLAIMER)


def test_long_headway_bullet_threshold():
    # 배차간격 임계값(15분): 14→불릿 없음, 15→있음. 러시아워 아닌 시각으로 격리.
    below = _item(SILLIM, datetime(2026, 6, 30, 13, 0), datetime(2026, 6, 30, 12, 30), intervals=(14,))
    at = _item(SILLIM, datetime(2026, 6, 30, 13, 0), datetime(2026, 6, 30, 12, 30), intervals=(15,))
    assert "배차 간격이 긴 노선이 있어 대기가 길 수 있어요." not in itinerary_display([below], disclaimer=DISCLAIMER)
    assert "배차 간격이 긴 노선이 있어 대기가 길 수 있어요." in itinerary_display([at], disclaimer=DISCLAIMER)


def test_attribution_in_last_bullet_no_standalone_footer():
    # attribution은 참고 마지막(정적 disclaimer) 불릿 끝 괄호. 단독 푸터 줄은 없다.
    items = [_item(SILLIM, datetime(2026, 6, 30, 13, 0), datetime(2026, 6, 30, 12, 30))]
    out = itinerary_display(items, start_from_name="집", disclaimer=DISCLAIMER, attribution=ATTRIB)
    assert out.endswith(f"- {DISCLAIMER} (powered by ODsay)")
    assert out.endswith("(powered by ODsay)")
    assert "\n\npowered by ODsay" not in out  # 단독 푸터 줄 부재
    assert "경로 정보 powered by ODsay" not in out
    out_no_attrib = itinerary_display(items, start_from_name="집", disclaimer=DISCLAIMER)
    assert out_no_attrib.endswith(f"- {DISCLAIMER}")
    assert "powered by ODsay" not in out_no_attrib  # attribution 없으면 괄호도 없음


def test_nudge_absent_with_start_from():
    # 출발지 제공 시 💡 넛지 부재, 미제공 시 존재.
    items = [_item(SILLIM, datetime(2026, 6, 30, 13, 0), datetime(2026, 6, 30, 12, 30))]
    with_start = itinerary_display(items, start_from_name="집", disclaimer=DISCLAIMER)
    without = itinerary_display(items, disclaimer=DISCLAIMER)
    assert "💡 출발지를 알려주시면" not in with_start
    assert "💡 출발지를 알려주시면 첫 일정까지의 이동도 계산해 드려요." in without


# --- route_display (동선 추천, ADR-030) ---
_A = PlaceRef(name="A역", x=127.00, y=37.50)
_B = PlaceRef(name="B역", x=127.05, y=37.50)


def _travel(origin, dest, dep, arr, mins, buf, path):
    return TimelineItem(
        kind=TimelineKind.TRAVEL, start=dep, end=arr, origin=origin, place=dest,
        leg=RouteOption(mode=RouteMode.SUBWAY, total_time_min=mins, walk_min=3,
                        transfer_count=0, buffer_min=buf, path_summary=path),
    )


def _visit(name, arr, end):
    return TimelineItem(kind=TimelineKind.SCHEDULE, start=arr, end=end, title=name, place=None)


def test_route_display_full_block():
    timeline = [
        _visit("A역", datetime(2026, 7, 8, 10, 0), datetime(2026, 7, 8, 11, 0)),
        _travel(_A, _B, datetime(2026, 7, 8, 11, 0), datetime(2026, 7, 8, 11, 24),
                19, 5, "A -[2호선]- B"),
        _visit("B역", datetime(2026, 7, 8, 11, 24), datetime(2026, 7, 8, 12, 24)),
    ]
    block = route_display(
        timeline,
        lead="A역 → B역 순서를 추천해요. 10:00에 나서면 좋아요. 이동은 총 약 19분이에요.",
        rationale="검토한 순서 2개 중 총 이동 19분으로 가장 짧아요 (차선 40분).",
        alternatives=[(["B역", "A역"], 40)],
        default_stay_used=True,
        disclaimer=DISCLAIMER,
        attribution=ATTRIB,
    )
    assert block == (
        "📅 동선 추천\n\n"
        "A역 → B역 순서를 추천해요. 10:00에 나서면 좋아요. 이동은 총 약 19분이에요.\n\n"
        "- 10:00 📍 A역 (체류 ~11:00)\n"
        "- ⏰ 11:00 출발 · A역 → B역 (지하철 19분 · 여유 5분)\n"
        "  - 경로: A -[2호선]- B\n"
        "- 11:24 📍 B역 (체류 ~12:24)\n\n"
        "🧭 방문 순서 근거\n"
        "검토한 순서 2개 중 총 이동 19분으로 가장 짧아요 (차선 40분).\n"
        "- 대안: B역 → A역 · 총 이동 40분\n\n"
        "⚠️ 참고\n"
        "- 체류 시간을 지정하지 않은 방문은 기본 60분으로 가정했어요.\n"
        f"- {DISCLAIMER} ({ATTRIB})"
    )


def test_route_display_no_route_leg_shows_unknown():
    timeline = [
        _visit("A역", datetime(2026, 7, 8, 10, 0), datetime(2026, 7, 8, 10, 30)),
        TimelineItem(kind=TimelineKind.TRAVEL, start=datetime(2026, 7, 8, 10, 30),
                     end=datetime(2026, 7, 8, 10, 30), origin=_A, place=_B, leg=None,
                     note="이 구간 경로를 찾지 못했어요 — 이후 시각은 그만큼 늦어질 수 있어요."),
        _visit("B역", datetime(2026, 7, 8, 10, 30), datetime(2026, 7, 8, 11, 0)),
    ]
    block = route_display(
        timeline, lead=None, rationale=None, alternatives=[],
        default_stay_used=False, disclaimer=DISCLAIMER,
    )
    assert "- ⏰ 10:30 출발 · A역 → B역 (경로 미상)" in block
    assert "  - ⚠️ 이 구간 경로를 찾지 못했어요" in block


def test_route_display_empty_timeline_is_none():
    assert route_display([], lead=None, rationale=None, alternatives=[],
                         default_stay_used=False, disclaimer=DISCLAIMER) is None


def test_route_display_start_nudge_when_no_start():
    # start_from 없으면 💡 넛지로 첫 장소까지 이동 계산을 유도(비차단, ADR-030/021).
    timeline = [
        _visit("A역", datetime(2026, 7, 8, 10, 0), datetime(2026, 7, 8, 11, 0)),
        _travel(_A, _B, datetime(2026, 7, 8, 11, 0), datetime(2026, 7, 8, 11, 24), 19, 5, "A-B"),
        _visit("B역", datetime(2026, 7, 8, 11, 24), datetime(2026, 7, 8, 12, 24)),
    ]
    block = route_display(
        timeline, lead=None, rationale=None, alternatives=[], default_stay_used=False,
        show_start_nudge=True, disclaimer=DISCLAIMER,
    )
    assert "💡 출발지를 알려주시면 첫 장소까지 이동도 계산해요." in block


def test_route_display_no_nudge_by_default():
    timeline = [_visit("A역", datetime(2026, 7, 8, 10, 0), datetime(2026, 7, 8, 11, 0))]
    block = route_display(
        timeline, lead=None, rationale=None, alternatives=[], default_stay_used=False,
        disclaimer=DISCLAIMER,
    )
    assert "💡" not in block  # 기본(show_start_nudge=False)은 넛지 없음


def test_route_display_end_place_arrival_row():
    # 마지막이 이동(종료지행)이면 그 뒤에 '📍 {end} 도착' 행을 붙인다(end_place 표시, ADR-030).
    _END = PlaceRef(name="식당", x=127.10, y=37.50)
    timeline = [
        _visit("A역", datetime(2026, 7, 8, 10, 0), datetime(2026, 7, 8, 11, 0)),
        _travel(_A, _END, datetime(2026, 7, 8, 11, 0), datetime(2026, 7, 8, 11, 24), 19, 5, "A-식당"),
    ]
    block = route_display(
        timeline, lead=None, rationale=None, alternatives=[], default_stay_used=False,
        disclaimer=DISCLAIMER,
    )
    assert "- ⏰ 11:00 출발 · A역 → 식당 (지하철 19분 · 여유 5분)" in block
    assert "- 11:24 📍 식당 도착" in block  # 종료지 도착 행
    lines = block.splitlines()
    assert lines.index("- 11:24 📍 식당 도착") > lines.index(
        "- ⏰ 11:00 출발 · A역 → 식당 (지하철 19분 · 여유 5분)"
    )  # 이동 행 뒤에 옴
