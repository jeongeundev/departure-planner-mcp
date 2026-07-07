"""KakaoTalkCalendarClient 테스트 (httpx.MockTransport + 목응답).

톡캘린더 REST 순수 transport 계층 — 목록(`/v2/api/calendar/events`) + 상세
(`/v2/api/calendar/event`) N+1 병렬 조회, UTC ISO↔naive KST 경계 변환(ADR-025 ⓖ).
location·description은 **상세에만** 있고(스모크 4 확증), 시각(반복 인스턴스 대응)은
목록 brief에서 취한다. 토큰·좌표 값은 전부 목이며 로그하지 않는다.

실 API 계약(카카오 공식 문서 실측):
- 목록: `{"events":[{id,title,type,calendar_id,time{start_at,end_at,all_day}}...], "has_next"}`
- 상세: `{"event":{...,location{name,address,latitude,longitude}, description}}`
- 시각: UTC ISO8601 "2022-10-27T03:00:00Z", 인증 `Authorization: Bearer <token>`
"""

import json
from datetime import datetime

import httpx
import pytest

from app.services.talk_calendar_client import (
    CalendarEvent,
    CalendarSummary,
    EventLocation,
    KakaoTalkCalendarClient,
    KakaoTalkCalendarError,
)

LIST_PATH = "/v2/api/calendar/events"
DETAIL_PATH = "/v2/api/calendar/event"
CREATE_EVENT_PATH = "/v2/api/calendar/create/event"
UPDATE_EVENT_PATH = "/v2/api/calendar/update/event/host"
DELETE_EVENT_PATH = "/v2/api/calendar/delete/event"
CREATE_CAL_PATH = "/v2/api/calendar/create/calendar"
LIST_CAL_PATH = "/v2/api/calendar/calendars"
DELETE_CAL_PATH = "/v2/api/calendar/delete/calendar"


def _form(request: httpx.Request) -> dict:
    """POST form body(x-www-form-urlencoded) → dict."""
    return dict(httpx.QueryParams(request.content.decode()))


def _client(handler, **kwargs):
    return KakaoTalkCalendarClient(
        client=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
        **kwargs,
    )


def _brief(event_id, *, start_at, end_at, all_day=False, title="약속", type="USER"):
    return {
        "id": event_id,
        "title": title,
        "type": type,
        "calendar_id": "primary",
        "time": {"start_at": start_at, "end_at": end_at, "all_day": all_day},
        "is_recur_event": False,
    }


def _detail(event_id, *, start_at, end_at, all_day=False, location=None, description=None):
    event = {
        "id": event_id,
        "title": "약속",
        "type": "USER",
        "calendar_id": "primary",
        "time": {"start_at": start_at, "end_at": end_at, "all_day": all_day},
        "is_host": True,
        "is_recur_event": False,
    }
    if location is not None:
        event["location"] = location
    if description is not None:
        event["description"] = description
    return {"event": event}


def _router(*, events, details):
    """목록/상세 경로를 분기하는 핸들러 팩토리. details = {event_id: detail dict}."""

    async def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == LIST_PATH:
            return httpx.Response(200, json={"events": events, "has_next": False})
        if request.url.path == DETAIL_PATH:
            eid = request.url.params["event_id"]
            return httpx.Response(200, json=details[eid])
        return httpx.Response(404, json={"msg": "not found", "code": -404})

    return handler


KST_DAY_START = datetime(2026, 7, 7, 0, 0)  # KST 2026-07-07 00:00
KST_DAY_END = datetime(2026, 7, 8, 0, 0)


async def _fetch(handler, **kwargs):
    return await _client(handler).fetch_events(
        "ACCESS", start=KST_DAY_START, end=KST_DAY_END, **kwargs
    )


async def test_lists_then_enriches_location_from_detail():
    # 목록엔 location이 없고, 상세에서만 채워진다(스모크 4) → merge 결과에 location 반영.
    handler = _router(
        events=[_brief("E1", start_at="2026-07-07T03:00:00Z", end_at="2026-07-07T04:00:00Z")],
        details={
            "E1": _detail(
                "E1",
                start_at="2026-07-07T03:00:00Z",
                end_at="2026-07-07T04:00:00Z",
                location={
                    "name": "강남역",
                    "address": "서울 강남구",
                    "latitude": 37.4979,
                    "longitude": 127.0276,
                },
            )
        },
    )
    events = await _fetch(handler)
    assert len(events) == 1
    ev = events[0]
    assert isinstance(ev, CalendarEvent)
    assert ev.id == "E1" and ev.title == "약속"
    assert ev.location_name == "강남역"
    assert ev.location_address == "서울 강남구"
    assert ev.latitude == 37.4979 and ev.longitude == 127.0276


async def test_utc_to_kst_conversion_timed():
    # 03:00Z → +9h = 12:00 KST(naive). 내부 규약은 naive KST(ADR-006/025 ⓖ).
    handler = _router(
        events=[_brief("E1", start_at="2026-07-07T03:00:00Z", end_at="2026-07-07T04:30:00Z")],
        details={"E1": _detail("E1", start_at="2026-07-07T03:00:00Z", end_at="2026-07-07T04:30:00Z")},
    )
    ev = (await _fetch(handler))[0]
    assert ev.start == datetime(2026, 7, 7, 12, 0)
    assert ev.end == datetime(2026, 7, 7, 13, 30)
    assert ev.start.tzinfo is None  # naive KST


async def test_utc_to_kst_day_boundary():
    # 20:00Z → +9h = 다음날 05:00 KST(자정 넘김 경계).
    handler = _router(
        events=[_brief("E1", start_at="2026-07-07T20:00:00Z", end_at="2026-07-07T21:00:00Z")],
        details={"E1": _detail("E1", start_at="2026-07-07T20:00:00Z", end_at="2026-07-07T21:00:00Z")},
    )
    ev = (await _fetch(handler))[0]
    assert ev.start == datetime(2026, 7, 8, 5, 0)
    assert ev.end == datetime(2026, 7, 8, 6, 0)


async def test_all_day_preserves_date_no_shift():
    # all_day는 부동 날짜 — UTC-자정을 +9h 하면 날짜가 밀리므로 날짜만 취해 00:00 KST로.
    handler = _router(
        events=[
            _brief(
                "E1",
                start_at="2026-07-07T00:00:00Z",
                end_at="2026-07-08T00:00:00Z",
                all_day=True,
            )
        ],
        details={
            "E1": _detail(
                "E1", start_at="2026-07-07T00:00:00Z", end_at="2026-07-08T00:00:00Z", all_day=True
            )
        },
    )
    ev = (await _fetch(handler))[0]
    assert ev.all_day is True
    assert ev.start == datetime(2026, 7, 7, 0, 0)  # +9h 미적용
    assert ev.end == datetime(2026, 7, 8, 0, 0)


async def test_request_from_to_are_utc_iso_from_kst_window():
    # KST 창을 UTC RFC5545(Z)로 변환해 from/to 전송. 07-07 00:00 KST = 07-06T15:00:00Z.
    seen = {}

    async def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == LIST_PATH:
            seen["params"] = dict(request.url.params)
            seen["auth"] = request.headers.get("Authorization")
            return httpx.Response(200, json={"events": [], "has_next": False})
        return httpx.Response(404)

    await _fetch(handler)
    assert seen["params"]["from"] == "2026-07-06T15:00:00Z"
    assert seen["params"]["to"] == "2026-07-07T15:00:00Z"
    assert seen["auth"] == "Bearer ACCESS"


async def test_calendar_id_forwarded_when_given():
    seen = {}

    async def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == LIST_PATH:
            seen["params"] = dict(request.url.params)
            return httpx.Response(200, json={"events": [], "has_next": False})
        return httpx.Response(404)

    await _fetch(handler, calendar_id="travel-sub")
    assert seen["params"]["calendar_id"] == "travel-sub"


async def test_detail_bearer_and_event_id():
    seen = {}

    async def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == LIST_PATH:
            return httpx.Response(
                200,
                json={
                    "events": [
                        _brief("E1", start_at="2026-07-07T03:00:00Z", end_at="2026-07-07T04:00:00Z")
                    ],
                    "has_next": False,
                },
            )
        seen["event_id"] = request.url.params["event_id"]
        seen["auth"] = request.headers.get("Authorization")
        return httpx.Response(
            200,
            json=_detail("E1", start_at="2026-07-07T03:00:00Z", end_at="2026-07-07T04:00:00Z"),
        )

    await _fetch(handler)
    assert seen["event_id"] == "E1"
    assert seen["auth"] == "Bearer ACCESS"


async def test_n_plus_1_all_details_fetched():
    # 목록의 모든 이벤트에 대해 상세를 조회한다(N+1). 병렬성은 asyncio.gather로 구조 보장.
    requested = []

    async def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == LIST_PATH:
            return httpx.Response(
                200,
                json={
                    "events": [
                        _brief(e, start_at="2026-07-07T03:00:00Z", end_at="2026-07-07T04:00:00Z")
                        for e in ("E1", "E2", "E3")
                    ],
                    "has_next": False,
                },
            )
        eid = request.url.params["event_id"]
        requested.append(eid)
        return httpx.Response(
            200, json=_detail(eid, start_at="2026-07-07T03:00:00Z", end_at="2026-07-07T04:00:00Z")
        )

    events = await _fetch(handler)
    assert {e.id for e in events} == {"E1", "E2", "E3"}
    assert set(requested) == {"E1", "E2", "E3"}  # 셋 다 상세 조회됨


async def test_time_from_brief_location_from_detail():
    # 반복 인스턴스 정합: 시각은 brief(인스턴스별)에서, location은 detail에서. detail 시각이
    # 달라도(마스터/시리즈 시각) brief 시각을 쓴다.
    handler = _router(
        events=[_brief("E1", start_at="2026-07-07T05:00:00Z", end_at="2026-07-07T06:00:00Z")],
        details={
            "E1": _detail(
                "E1",
                start_at="2026-01-01T00:00:00Z",  # 시리즈 원점(무시돼야 함)
                end_at="2026-01-01T01:00:00Z",
                location={"name": "판교역", "address": None, "latitude": None, "longitude": None},
            )
        },
    )
    ev = (await _fetch(handler))[0]
    assert ev.start == datetime(2026, 7, 7, 14, 0)  # brief 05:00Z+9 = 14:00, detail 원점 아님
    assert ev.location_name == "판교역"


async def test_bare_time_becomes_busy_event():
    # id 없는 bare-time = 사용자 본인/타 서비스 일정(kapi가 time만 줌) → busy 블록으로 유지(③).
    detail_calls = []

    async def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == LIST_PATH:
            return httpx.Response(
                200,
                json={
                    "events": [
                        _brief("E1", start_at="2026-07-07T03:00:00Z", end_at="2026-07-07T04:00:00Z"),
                        {"time": {"start_at": "2026-07-07T13:00:00Z", "end_at": "2026-07-07T14:00:00Z"}},
                    ],
                    "has_next": False,
                },
            )
        detail_calls.append(request.url.params.get("event_id"))
        return httpx.Response(
            200,
            json=_detail("E1", start_at="2026-07-07T03:00:00Z", end_at="2026-07-07T04:00:00Z"),
        )

    events = await _fetch(handler)
    assert len(events) == 2
    busy = [e for e in events if e.id.startswith("busy:")]  # synthetic id(외부 event_id 아님)
    assert len(busy) == 1
    assert busy[0].title is None and busy[0].location_name is None
    assert busy[0].start == datetime(2026, 7, 7, 22, 0)  # 13:00Z + 9 = 22:00 KST
    assert busy[0].end == datetime(2026, 7, 7, 23, 0)
    assert detail_calls == ["E1"]  # busy는 상세 조회 안 함(id 없음)


def test_busy_id_is_deterministic():
    from app.services.talk_calendar_client import _busy_id

    a = _busy_id(datetime(2026, 7, 7, 22, 0), datetime(2026, 7, 7, 23, 0))
    b = _busy_id(datetime(2026, 7, 7, 22, 0), datetime(2026, 7, 7, 23, 0))
    assert a == b and a.startswith("busy:")  # 같은 시각 창 → 같은 id(dedup 안정)


async def test_empty_list_returns_empty():
    async def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"events": [], "has_next": False})

    assert await _fetch(handler) == []


async def test_missing_events_key_returns_empty():
    # 봉투에 events 키가 없어도(빈 응답) graceful하게 [].
    async def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"has_next": False})

    assert await _fetch(handler) == []


async def test_detail_failure_degrades_to_no_location():
    # 상세 하나가 실패(삭제 레이스 등)해도 그 이벤트는 location 없이 살린다(하루 통째로 잃지 않음).
    async def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == LIST_PATH:
            return httpx.Response(
                200,
                json={
                    "events": [
                        _brief("OK", start_at="2026-07-07T03:00:00Z", end_at="2026-07-07T04:00:00Z"),
                        _brief("BAD", start_at="2026-07-07T05:00:00Z", end_at="2026-07-07T06:00:00Z"),
                    ],
                    "has_next": False,
                },
            )
        eid = request.url.params["event_id"]
        if eid == "BAD":
            return httpx.Response(404, json={"msg": "event not found", "code": -404})
        return httpx.Response(
            200,
            json=_detail(
                "OK",
                start_at="2026-07-07T03:00:00Z",
                end_at="2026-07-07T04:00:00Z",
                location={"name": "강남역", "address": None, "latitude": None, "longitude": None},
            ),
        )

    events = {e.id: e for e in await _fetch(handler)}
    assert events["OK"].location_name == "강남역"
    assert events["BAD"].location_name is None  # 상세 실패 → location 미상, 그래도 이벤트는 존속
    assert events["BAD"].start == datetime(2026, 7, 7, 14, 0)  # brief 시각은 유지


async def test_list_error_envelope_raises():
    # 목록 호출 자체 실패(무효 토큰 등)는 전파 — 소스가 잡아 graceful 처리한다.
    async def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(401, json={"msg": "invalid token", "code": -401})

    with pytest.raises(KakaoTalkCalendarError):
        await _fetch(handler)


async def test_list_5xx_retried_then_succeeds():
    calls = {"n": 0}

    async def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == LIST_PATH:
            calls["n"] += 1
            if calls["n"] == 1:
                return httpx.Response(500, text="oops")
            return httpx.Response(200, json={"events": [], "has_next": False})
        return httpx.Response(404)

    result = await _client(handler, retry_backoff=0).fetch_events(
        "ACCESS", start=KST_DAY_START, end=KST_DAY_END
    )
    assert calls["n"] == 2 and result == []


# --- write 메서드 (D1) — 순수 transport, 시각은 naive KST → UTC(_utc_iso) 경계 변환 ---


async def test_create_event_posts_event_json_and_returns_id():
    seen = {}

    async def handler(request: httpx.Request) -> httpx.Response:
        seen["path"] = request.url.path
        seen["method"] = request.method
        seen["auth"] = request.headers.get("Authorization")
        seen["body"] = _form(request)
        return httpx.Response(200, json={"event_id": "EV123"})

    eid = await _client(handler).create_event(
        "ACCESS",
        title="강남역 미팅",
        start=datetime(2026, 7, 7, 12, 0),  # naive KST
        end=datetime(2026, 7, 7, 13, 0),
        calendar_id="cal-1",
        location=EventLocation(
            name="강남역", address="서울 강남구", latitude=37.4979, longitude=127.0276
        ),
        description="type:travel_block",
        reminders=[10],
    )
    assert eid == "EV123"
    assert seen["path"] == CREATE_EVENT_PATH and seen["method"] == "POST"
    assert seen["auth"] == "Bearer ACCESS"
    assert seen["body"]["calendar_id"] == "cal-1"
    event = json.loads(seen["body"]["event"])
    assert event["title"] == "강남역 미팅"
    assert event["time"]["start_at"] == "2026-07-07T03:00:00Z"  # 12:00 KST → 03:00Z
    assert event["time"]["end_at"] == "2026-07-07T04:00:00Z"
    assert event["time"]["time_zone"] == "Asia/Seoul"
    assert event["time"]["all_day"] is False
    assert event["location"] == {
        "name": "강남역",
        "address": "서울 강남구",
        "latitude": 37.4979,
        "longitude": 127.0276,
    }
    assert event["description"] == "type:travel_block"
    assert event["reminders"] == [10]


async def test_create_event_omits_optional_and_calendar_id():
    seen = {}

    async def handler(request: httpx.Request) -> httpx.Response:
        seen["body"] = _form(request)
        return httpx.Response(200, json={"event_id": "EV1"})

    await _client(handler).create_event(
        "ACCESS",
        title="약속",
        start=datetime(2026, 7, 7, 9, 0),
        end=datetime(2026, 7, 7, 10, 0),
    )
    assert "calendar_id" not in seen["body"]  # None이면 생략(kapi 기본 primary)
    event = json.loads(seen["body"]["event"])
    assert "location" not in event
    assert "description" not in event
    assert "reminders" not in event


async def test_create_event_name_only_location():
    # ② name-only 폴백: 좌표 없이 name만 → location에 name만 실린다.
    seen = {}

    async def handler(request: httpx.Request) -> httpx.Response:
        seen["body"] = _form(request)
        return httpx.Response(200, json={"event_id": "EV1"})

    await _client(handler).create_event(
        "ACCESS",
        title="약속",
        start=datetime(2026, 7, 7, 9, 0),
        end=datetime(2026, 7, 7, 10, 0),
        location=EventLocation(name="신도림"),
    )
    assert json.loads(seen["body"]["event"])["location"] == {"name": "신도림"}


async def test_create_event_error_envelope_raises():
    async def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(400, json={"msg": "bad request", "code": -400})

    with pytest.raises(KakaoTalkCalendarError):
        await _client(handler).create_event(
            "ACCESS", title="t", start=datetime(2026, 7, 7, 9, 0), end=datetime(2026, 7, 7, 10, 0)
        )


async def test_create_event_does_not_retry_on_5xx():
    # 비멱등 create는 5xx에 재시도 금지(중복 생성 방지) — 즉시 전파.
    calls = {"n": 0}

    async def handler(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        return httpx.Response(500, text="oops")

    with pytest.raises(httpx.HTTPStatusError):
        await _client(handler, retry_backoff=0).create_event(
            "ACCESS", title="t", start=datetime(2026, 7, 7, 9, 0), end=datetime(2026, 7, 7, 10, 0)
        )
    assert calls["n"] == 1  # 재시도 없음


async def test_delete_event():
    seen = {}

    async def handler(request: httpx.Request) -> httpx.Response:
        seen["path"] = request.url.path
        seen["method"] = request.method
        seen["params"] = dict(request.url.params)
        seen["auth"] = request.headers.get("Authorization")
        return httpx.Response(200, json={})

    await _client(handler).delete_event("ACCESS", "EV123")
    assert seen["path"] == DELETE_EVENT_PATH and seen["method"] == "DELETE"
    assert seen["params"]["event_id"] == "EV123"
    assert seen["auth"] == "Bearer ACCESS"


async def test_update_event_posts_to_host_endpoint():
    # update는 플래그 최적화용 — D2~D5 경로엔 미사용이나 transport는 갖춘다(B-결정).
    seen = {}

    async def handler(request: httpx.Request) -> httpx.Response:
        seen["path"] = request.url.path
        seen["method"] = request.method
        seen["body"] = _form(request)
        return httpx.Response(200, json={"event_id": "EV123"})

    eid = await _client(handler).update_event(
        "ACCESS",
        event_id="EV123",
        title="변경",
        start=datetime(2026, 7, 7, 15, 0),
        end=datetime(2026, 7, 7, 16, 0),
        calendar_id="cal-1",
        reminders=[10],
    )
    assert eid == "EV123"
    assert seen["path"] == UPDATE_EVENT_PATH and seen["method"] == "POST"
    assert seen["body"]["event_id"] == "EV123"
    assert seen["body"]["calendar_id"] == "cal-1"
    event = json.loads(seen["body"]["event"])
    assert event["time"]["start_at"] == "2026-07-07T06:00:00Z"  # 15:00 KST → 06:00Z
    assert event["reminders"] == [10]


async def test_create_calendar_returns_id():
    seen = {}

    async def handler(request: httpx.Request) -> httpx.Response:
        seen["path"] = request.url.path
        seen["method"] = request.method
        seen["body"] = _form(request)
        return httpx.Response(200, json={"calendar_id": "user_abc"})

    cid = await _client(handler).create_calendar("ACCESS", name="언제나가 이동", color="BLUE")
    assert cid == "user_abc"
    assert seen["path"] == CREATE_CAL_PATH and seen["method"] == "POST"
    assert seen["body"]["name"] == "언제나가 이동"
    assert seen["body"]["color"] == "BLUE"


async def test_create_calendar_omits_optional_color():
    seen = {}

    async def handler(request: httpx.Request) -> httpx.Response:
        seen["body"] = _form(request)
        return httpx.Response(200, json={"calendar_id": "user_x"})

    await _client(handler).create_calendar("ACCESS", name="이동")
    assert "color" not in seen["body"]  # 미지정 시 kapi 기본(BLUE)


async def test_list_calendars_parses_id_and_name():
    # get-or-create용: 소유 캘린더 id+name(기본 캘린더는 name 없음, 스모크 3).
    async def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == LIST_CAL_PATH
        return httpx.Response(
            200,
            json={
                "calendars": [{"id": "primary"}, {"id": "user_abc", "name": "언제나가 이동"}],
                "subscribe_calendars": [{"id": "sub1", "name": "T1"}],
            },
        )

    cals = await _client(handler).list_calendars("ACCESS")
    assert all(isinstance(c, CalendarSummary) for c in cals)
    byid = {c.id: c for c in cals}
    assert set(byid) == {"primary", "user_abc"}  # 소유 캘린더만
    assert byid["primary"].name is None
    assert byid["user_abc"].name == "언제나가 이동"


async def test_delete_calendar():
    seen = {}

    async def handler(request: httpx.Request) -> httpx.Response:
        seen["path"] = request.url.path
        seen["method"] = request.method
        seen["params"] = dict(request.url.params)
        return httpx.Response(200, json={})

    await _client(handler).delete_calendar("ACCESS", "user_abc")
    assert seen["path"] == DELETE_CAL_PATH and seen["method"] == "DELETE"
    assert seen["params"]["calendar_id"] == "user_abc"
