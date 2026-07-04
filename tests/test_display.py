"""일정 브리핑 display 블록 테스트 (순수 함수 — exact-string 단위 검증).

호스트가 그대로 출력할 완제품 마크다운 블록. 이모지 헤더는 display 한정(briefing은 무이모지).
모든 수치·시각은 호출부가 준 필드 그대로(예상 도착만 arrive_by−buffer_min 파생). 조사-중립.
"""

from datetime import datetime

from app.engine.display import itinerary_display
from app.models import ROUTE_DISCLAIMER, ItineraryItem, PlaceRef, RouteMode, RouteOption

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
    leg_note=None, item_note=None,
):
    leg = None
    if dep is not None:
        leg = _route(total_time_min=total, buffer_min=buffer, recommended_departure=dep, note=leg_note)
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
    # 목표 포맷 전체 블록 exact-string. 헤더=일정 제목 우선, 여행 라인 A→B=장소명(_item_name),
    # 출발 불릿=최장 구간의 출발 시각(14:45), 리드=itinerary_briefing 재사용.
    items = [
        _item(SILLIM, datetime(2026, 6, 30, 11, 0), datetime(2026, 6, 30, 10, 5), total=47, title="신림역 미팅"),
        _item(PANGYO, datetime(2026, 6, 30, 16, 0), datetime(2026, 6, 30, 14, 45), total=67, title="판교 회의"),
    ]
    out = itinerary_display(items, start_from_name="집", disclaimer=ROUTE_DISCLAIMER)
    assert out == (
        "📅 일정 브리핑\n"
        "\n"
        "2건 일정 사이 이동 2구간을 검토했어요. 가장 먼저 집 → 신림역 구간은 10:05에 나서세요.\n"
        "\n"
        "1. 11:00 신림역 미팅\n"
        "- 출발: 10:05\n"
        "- 예상 도착: 10:52\n"
        "- 이동 시간: 47분\n"
        "- 여유 시간: 8분\n"
        "\n"
        "2. 16:00 판교 회의\n"
        "- 출발: 14:45\n"
        "- 예상 도착: 15:52\n"
        "- 이동 시간: 67분\n"
        "- 여유 시간: 8분\n"
        "\n"
        "✅ 오늘 핵심\n"
        "- 신림역 → 판교역 이동(67분)이 가장 길어요.\n"
        "- 14:45 전에는 이동을 시작해야 해요.\n"
        "\n"
        "⚠️ 참고\n"
        + ROUTE_DISCLAIMER
    )


def test_no_legs_events_only():
    # 이동 구간이 없으면 리드·오늘핵심 생략, 이벤트 블록만 + 참고.
    items = [_item(SILLIM, datetime(2026, 6, 30, 13, 0))]
    out = itinerary_display(items, disclaimer=ROUTE_DISCLAIMER)
    assert out == (
        "📅 일정 브리핑\n"
        "\n"
        "1. 13:00 신림역\n"
        "\n"
        "⚠️ 참고\n"
        + ROUTE_DISCLAIMER
    )


def test_cross_midnight_shows_prev_day():
    # 자정 넘김: 출발이 전날이면 '전날' 접두, 도착(당일)은 접두 없음.
    items = [
        _item(SILLIM, datetime(2026, 6, 30, 1, 0), datetime(2026, 6, 29, 23, 46), total=19, buffer=5),
    ]
    out = itinerary_display(items, start_from_name="집", disclaimer=ROUTE_DISCLAIMER)
    assert "1. 01:00 신림역" in out
    assert "- 출발: 전날 23:46" in out
    assert "- 예상 도착: 00:55" in out


def test_infeasible_leg_becomes_priority_warning():
    # feasible=False 구간이 있으면 그 구간을 최우선 경고 → 첫 출발 안내를 대체.
    items = [
        _item(SILLIM, datetime(2026, 6, 30, 13, 0), datetime(2026, 6, 30, 12, 33), total=19),
        _item(PANGYO, datetime(2026, 6, 30, 17, 0), datetime(2026, 6, 30, 16, 33), total=67, feasible=False),
    ]
    out = itinerary_display(items, start_from_name="집", disclaimer=ROUTE_DISCLAIMER)
    assert "- 신림역 → 판교역 구간이 빠듯해요 — 16:33에는 나서야 해요." in out
    assert "이동을 시작해야 해요" not in out  # 빠듯 경고가 첫 출발 안내를 대체
    assert "- 신림역 → 판교역 이동(67분)이 가장 길어요." in out  # 최장 구간은 여전히 표시


def test_unresolved_line_present():
    items = [_item(SILLIM, datetime(2026, 6, 30, 13, 0), datetime(2026, 6, 30, 12, 33))]
    out = itinerary_display(
        items, start_from_name="집", unresolved=["신도림", "친구"], disclaimer=ROUTE_DISCLAIMER
    )
    assert "- 위치 미특정으로 이동 계산에서 제외: 신도림, 친구" in out


def test_leg_and_item_notes_carried():
    items = [
        _item(
            SILLIM, datetime(2026, 6, 30, 1, 0), datetime(2026, 6, 29, 23, 46), total=19, buffer=5,
            leg_note="심야 시간대라 막차 운행 여부를 확인하세요.",
            item_note="직전 일정과 겹칠 수 있어요.",
        ),
    ]
    out = itinerary_display(items, disclaimer=ROUTE_DISCLAIMER)
    assert "- ⚠️ 심야 시간대라 막차 운행 여부를 확인하세요." in out
    assert "- ⚠️ 직전 일정과 겹칠 수 있어요." in out


def test_josa_neutral_dynamic_names():
    # 동적 장소명 뒤에 조사가 붙지 않는다(조사-중립 문형).
    items = [
        _item(SILLIM, datetime(2026, 6, 30, 11, 0), datetime(2026, 6, 30, 10, 5), total=47),
        _item(PANGYO, datetime(2026, 6, 30, 16, 0), datetime(2026, 6, 30, 14, 45), total=67),
    ]
    out = itinerary_display(items, start_from_name="집", disclaimer=ROUTE_DISCLAIMER)
    for josa in ("신림역은", "신림역이", "신림역을", "신림역으로", "판교역은", "판교역이", "판교역을", "판교역으로"):
        assert josa not in out


def test_single_leg_omits_travel_highlight():
    # 이동 구간 1개면 '오늘 핵심'에 이동 관련 불릿을 생략(리드 문장이 이미 첫 출발을 말함 — 중복 방지).
    items = [_item(SILLIM, datetime(2026, 6, 30, 13, 0), datetime(2026, 6, 30, 12, 33))]
    out = itinerary_display(items, start_from_name="집", disclaimer=ROUTE_DISCLAIMER)
    assert "✅ 오늘 핵심" not in out
    assert "이동을 시작해야 해요" not in out and "가장 길어요" not in out


def test_header_label_fallback_order():
    # 헤더 라벨 폴백: title → place.name → "일정"(여행 라인 A→B의 place 우선과 반대 순서).
    titled = _item(SILLIM, datetime(2026, 6, 30, 13, 0), title="신림 미팅")
    placed = _item(SILLIM, datetime(2026, 6, 30, 13, 0))
    bare = _item(None, datetime(2026, 6, 30, 13, 0))
    assert "1. 13:00 신림 미팅" in itinerary_display([titled], disclaimer=ROUTE_DISCLAIMER)
    assert "1. 13:00 신림역" in itinerary_display([placed], disclaimer=ROUTE_DISCLAIMER)
    assert "1. 13:00 일정" in itinerary_display([bare], disclaimer=ROUTE_DISCLAIMER)


def test_empty_items_returns_none():
    assert itinerary_display([], disclaimer=ROUTE_DISCLAIMER) is None
