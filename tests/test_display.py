"""일정 브리핑 display 블록 테스트 (순수 함수 — exact-string 단위 검증).

호스트가 그대로 출력할 완제품 마크다운 블록. 이모지 헤더는 display 한정(briefing은 무이모지).
타임라인은 '출발 행(🚶) → 이벤트 행(📍)' 순이고 이벤트 행 시각이 도착 목표를 담당한다.
러시아워·배차 판정은 정보성 안내일 뿐 버퍼·시각 산식에 영향 없음(ADR-007). 조사-중립.
"""

from datetime import datetime

from app.engine.display import itinerary_display
from app.models import DISCLAIMER, ItineraryItem, PlaceRef, RouteMode, RouteOption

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
    leg_note=None, item_note=None, mode=RouteMode.SUBWAY, intervals=(),
):
    leg = None
    if dep is not None:
        leg = _route(
            total_time_min=total, buffer_min=buffer, recommended_departure=dep,
            note=leg_note, mode=mode, transit_intervals=intervals,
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
    # 목표 포맷 전체 블록 exact-string. 이벤트 행=일정 제목 우선 라벨 + 다른 장소명 접미,
    # 출발 행은 자기 이벤트 행 직전, disclaimer는 인자·attribution은 별도 푸터.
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
        "- 10:05 🚶 출발(집) → 신림역 (지하철 47분 · 여유 8분)\n"
        "- 11:00 📍 신림역 미팅 — 신림역\n"
        "- 14:45 🚶 출발 → 판교역 (지하철 67분 · 여유 8분)\n"
        "- 16:00 📍 판교 회의 — 판교역\n"
        "\n"
        "✅ 오늘 핵심\n"
        "- 신림역 → 판교역 이동(67분)이 가장 길어요.\n"
        "- 14:45 전에는 이동을 시작해야 해요.\n"
        "\n"
        "⚠️ 참고\n"
        "- " + DISCLAIMER + "\n"
        "\n"
        + ATTRIB
    )


def test_no_legs_events_only():
    # 이동 구간이 없으면 리드·오늘핵심 생략, 이벤트 행만 + (start_from 없어) 💡 + 참고 + 푸터.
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
        "- " + DISCLAIMER + "\n"
        "\n"
        + ATTRIB
    )


def test_cross_midnight_shows_prev_day():
    # 자정 넘김: 출발이 전날이면 '전날' 접두, 도착(당일)은 접두 없음.
    items = [
        _item(SILLIM, datetime(2026, 6, 30, 1, 0), datetime(2026, 6, 29, 23, 46), total=19, buffer=5),
    ]
    out = itinerary_display(items, start_from_name="집", disclaimer=DISCLAIMER)
    assert "- 전날 23:46 🚶 출발(집) → 신림역 (지하철 19분 · 여유 5분)" in out
    assert "- 01:00 📍 신림역" in out


def test_infeasible_leg_becomes_priority_warning():
    # feasible=False 구간이 있으면 그 구간을 최우선 경고 → 첫 출발 안내를 대체.
    items = [
        _item(SILLIM, datetime(2026, 6, 30, 13, 0), datetime(2026, 6, 30, 12, 33), total=19),
        _item(PANGYO, datetime(2026, 6, 30, 17, 0), datetime(2026, 6, 30, 16, 33), total=67, feasible=False),
    ]
    out = itinerary_display(items, start_from_name="집", disclaimer=DISCLAIMER)
    assert "- 신림역 → 판교역 구간이 빠듯해요 — 16:33에는 나서야 해요." in out
    assert "이동을 시작해야 해요" not in out  # 빠듯 경고가 첫 출발 안내를 대체
    assert "- 신림역 → 판교역 이동(67분)이 가장 길어요." in out  # 최장 구간은 여전히 표시


def test_unresolved_line_present():
    items = [_item(SILLIM, datetime(2026, 6, 30, 13, 0), datetime(2026, 6, 30, 12, 33))]
    out = itinerary_display(
        items, start_from_name="집", unresolved=["신도림", "친구"], disclaimer=DISCLAIMER
    )
    # 사실 + 회복 유도(정확한 이름을 주면 재계산)를 한 불릿에 — R3 실측: 사실만 말하면
    # 사용자가 "왜 빠졌지"에서 멈춘다.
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


def test_single_leg_omits_travel_highlight():
    # 이동 구간 1개면 '오늘 핵심'에 이동 관련 불릿을 생략(리드 문장이 이미 첫 출발을 말함 — 중복 방지).
    items = [_item(SILLIM, datetime(2026, 6, 30, 13, 0), datetime(2026, 6, 30, 12, 33))]
    out = itinerary_display(items, start_from_name="집", disclaimer=DISCLAIMER)
    assert "✅ 오늘 핵심" not in out
    assert "이동을 시작해야 해요" not in out and "가장 길어요" not in out


def test_header_label_fallback_order():
    # 이벤트 라벨 폴백: title → place.name → "일정". title이 place.name과 다르면 ' — 장소명' 접미.
    titled = _item(SILLIM, datetime(2026, 6, 30, 13, 0), title="신림 미팅")
    placed = _item(SILLIM, datetime(2026, 6, 30, 13, 0))
    bare = _item(None, datetime(2026, 6, 30, 13, 0))
    assert "- 13:00 📍 신림 미팅 — 신림역" in itinerary_display([titled], disclaimer=DISCLAIMER)
    assert "- 13:00 📍 신림역" in itinerary_display([placed], disclaimer=DISCLAIMER)
    assert "- 13:00 📍 일정" in itinerary_display([bare], disclaimer=DISCLAIMER)


def test_empty_items_returns_none():
    assert itinerary_display([], disclaimer=DISCLAIMER) is None


def test_first_departure_row_shows_start_from_origin():
    # 첫 구간 출발 행만 '(집)' origin, 두 번째 구간 행엔 '출발(' 없음.
    items = [
        _item(SILLIM, datetime(2026, 6, 30, 11, 0), datetime(2026, 6, 30, 10, 5), total=47, title="신림역 미팅"),
        _item(PANGYO, datetime(2026, 6, 30, 16, 0), datetime(2026, 6, 30, 14, 45), total=67, title="판교 회의"),
    ]
    out = itinerary_display(items, start_from_name="집", disclaimer=DISCLAIMER)
    assert "🚶 출발(집) → 신림역" in out
    assert "- 14:45 🚶 출발 → 판교역 (지하철 67분 · 여유 8분)" in out
    assert out.count("출발(") == 1  # origin은 첫 구간에만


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


def test_attribution_footer_is_last_line_once():
    # attribution은 맨 끝 단독 푸터 한 줄. 본문 disclaimer(DISCLAIMER)엔 ODsay 미포함.
    items = [_item(SILLIM, datetime(2026, 6, 30, 13, 0), datetime(2026, 6, 30, 12, 30))]
    out = itinerary_display(items, start_from_name="집", disclaimer=DISCLAIMER, attribution=ATTRIB)
    assert out.endswith("powered by ODsay")
    assert "경로 정보 powered by ODsay" not in out
    out_no_attrib = itinerary_display(items, start_from_name="집", disclaimer=DISCLAIMER)
    assert not out_no_attrib.endswith("powered by ODsay")
    assert "powered by ODsay" not in out_no_attrib


def test_nudge_absent_with_start_from():
    # 출발지 제공 시 💡 넛지 부재, 미제공 시 존재.
    items = [_item(SILLIM, datetime(2026, 6, 30, 13, 0), datetime(2026, 6, 30, 12, 30))]
    with_start = itinerary_display(items, start_from_name="집", disclaimer=DISCLAIMER)
    without = itinerary_display(items, disclaimer=DISCLAIMER)
    assert "💡 출발지를 알려주시면" not in with_start
    assert "💡 출발지를 알려주시면 첫 일정까지의 이동도 계산해 드려요." in without
