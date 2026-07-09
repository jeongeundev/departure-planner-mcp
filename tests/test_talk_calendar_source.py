"""KakaoTalkCalendarSource 테스트 — 호출 시점 사용자 해석·토큰 수명·정책 필터(C2 ②).

CalendarSource 구현체. 실제 SDK AuthContext(`auth_context_var`→`get_access_token().subject`)로
사용자(카카오 회원번호)를 해석하고, UserStore 토큰 조회(만료 시 refresh·재저장)→client 조회→
travel block(description 태그, C2 임시)·all_day 제외→ScheduleEvent 매핑을 검증한다.

client는 fake(①에서 MockTransport로 검증됨), store/oauth도 fake로 오케스트레이션만 격리 검증.
graceful degradation(무 auth·무토큰·refresh 실패·client 오류 → 빈 리스트)이 핵심 안전 계약이다.
"""

from contextlib import contextmanager
from datetime import UTC, date, datetime, timedelta

from mcp.server.auth.middleware.auth_context import auth_context_var
from mcp.server.auth.middleware.bearer_auth import AuthenticatedUser
from mcp.server.auth.provider import AccessToken

import pytest

from app.models import PlaceRef, RouteMode, ScheduleEvent, TravelBlockDraft
from app.services.kakao_oauth_client import KakaoOAuthError, KakaoTokenResponse
from app.services.talk_calendar_client import (
    CalendarEvent,
    CalendarSummary,
    EventLocation,
    KakaoTalkCalendarError,
)
from app.services.talk_calendar_source import (
    CalendarNotLinkedError,
    KakaoTalkCalendarSource,
    _content_sig,
    _target_key,
    _travel_description,
)
from app.store import KakaoTokens

FIXED_NOW = datetime(2026, 7, 7, 3, 0, tzinfo=UTC)  # = KST 2026-07-07 12:00


@contextmanager
def _as_user(subject: str | None):
    """실제 SDK contextvar로 인증 사용자(또는 무 auth)를 세팅한다(C1 seam 재현)."""
    user = (
        AuthenticatedUser(AccessToken(token="t", client_id="c", scopes=[], subject=subject))
        if subject is not None
        else None
    )
    token = auth_context_var.set(user)
    try:
        yield
    finally:
        auth_context_var.reset(token)


class _FakeStore:
    def __init__(self, tokens: dict[str, KakaoTokens] | None = None) -> None:
        self._tokens = dict(tokens or {})
        self.saved: list[tuple[str, KakaoTokens]] = []

    async def get_kakao_tokens(self, subject: str) -> KakaoTokens | None:
        return self._tokens.get(subject)

    async def save_kakao_tokens(self, subject: str, tokens: KakaoTokens) -> None:
        self._tokens[subject] = tokens
        self.saved.append((subject, tokens))


class _FakeOAuth:
    def __init__(self, response: KakaoTokenResponse | None = None, error: bool = False) -> None:
        self._response = response
        self._error = error
        self.calls: list[str] = []

    async def refresh(self, refresh_token: str) -> KakaoTokenResponse:
        self.calls.append(refresh_token)
        if self._error:
            raise KakaoOAuthError("invalid_grant", error_code="KOE320")
        assert self._response is not None
        return self._response


class _FakeClient:
    def __init__(
        self,
        events: list[CalendarEvent] | None = None,
        error: bool = False,
        calendars: list[CalendarSummary] | None = None,
        update_error: Exception | None = None,
        delete_error: Exception | None = None,
        window_filter: bool = False,
    ) -> None:
        self._events = events or []
        self._error = error
        self._calendars = list(calendars) if calendars is not None else []
        self._update_error = update_error  # update_event가 던질 예외(폴백 경로 테스트용)
        self._delete_error = delete_error  # delete_event가 던질 예외(폴백 not-found 관용 테스트용)
        self._window_filter = window_filter  # True면 실 kapi from/to 조회 필터 재현(멱등 window 검증)
        self.calls: list[dict] = []
        self.created: list[dict] = []
        self.deleted: list[str] = []
        self.updated: list[dict] = []
        self.created_calendars: list[str] = []

    async def fetch_events(self, access_token, *, start, end, calendar_id=None):
        self.calls.append(
            {"access_token": access_token, "start": start, "end": end, "calendar_id": calendar_id}
        )
        if self._error:
            raise KakaoTalkCalendarError("no permission", status=403)
        if self._window_filter:  # 실 kapi from/to 필터 재현(가장 엄격: start_at ∈ [from, to))
            return [e for e in self._events if e.start is not None and start <= e.start < end]
        return self._events

    async def create_event(
        self,
        access_token,
        *,
        title,
        start,
        end,
        calendar_id=None,
        location=None,
        description=None,
        reminders=None,
    ):
        eid = f"NEW{len(self.created) + 1}"
        self.created.append(
            {
                "id": eid,
                "calendar_id": calendar_id,
                "title": title,
                "start": start,
                "end": end,
                "location": location,
                "description": description,
                "reminders": reminders,
            }
        )
        return eid

    async def update_event(
        self,
        access_token,
        *,
        event_id,
        title,
        start,
        end,
        calendar_id=None,
        location=None,
        description=None,
        reminders=None,
    ):
        if self._update_error is not None:
            raise self._update_error
        self.updated.append(
            {
                "id": event_id,
                "calendar_id": calendar_id,
                "title": title,
                "start": start,
                "end": end,
                "location": location,
                "description": description,
                "reminders": reminders,
            }
        )
        return event_id

    async def delete_event(self, access_token, event_id):
        if self._delete_error is not None:
            raise self._delete_error
        self.deleted.append(event_id)

    async def create_calendar(self, access_token, *, name, color=None, reminder=None):
        cid = f"user_{len(self.created_calendars) + 1}"
        self.created_calendars.append(name)
        self._calendars.append(CalendarSummary(id=cid, name=name))
        return cid

    async def list_calendars(self, access_token):
        return list(self._calendars)

    async def delete_calendar(self, access_token, calendar_id):
        self._calendars = [c for c in self._calendars if c.id != calendar_id]


_UNSET = object()  # 리터럴 None(만료시각 미상) 전달과 '기본 유효 토큰'을 구분하는 센티넬


def _tokens(*, access="AC", refresh="RF", expires_at=_UNSET, scopes=("talk_calendar",)):
    # 기본은 먼 미래(clock 무관 유효) — 만료/미상 케이스는 expires_at을 명시(None 포함)해 지정.
    resolved = datetime(2027, 1, 1, tzinfo=UTC) if expires_at is _UNSET else expires_at
    return KakaoTokens(
        access_token=access,
        refresh_token=refresh,
        access_expires_at=resolved,
        scopes=scopes,
    )


def _cal_event(
    eid="E1",
    *,
    title="강남 미팅",
    start=datetime(2026, 7, 7, 14, 0),
    end=datetime(2026, 7, 7, 15, 0),
    all_day=False,
    location_name="강남역",
    location_address=None,
    description=None,
    type="USER",
):
    return CalendarEvent(
        id=eid,
        title=title,
        start=start,
        end=end,
        all_day=all_day,
        type=type,
        calendar_id="primary",
        location_name=location_name,
        location_address=location_address,
        latitude=37.4979,
        longitude=127.0276,
        description=description,
    )


def _source(*, client, store=None, oauth=None, clock=lambda: FIXED_NOW, update_in_place=False):
    return KakaoTalkCalendarSource(
        client=client,
        store=store or _FakeStore({"778899": _tokens()}),
        oauth=oauth or _FakeOAuth(),
        clock=clock,
        update_in_place=update_in_place,
    )


# --- 사용자 해석 + 매핑 ---------------------------------------------------------


async def test_resolves_subject_and_maps_events():
    client = _FakeClient([_cal_event()])
    src = _source(client=client)
    with _as_user("778899"):
        events = await src.fetch_events()
    assert len(events) == 1
    ev = events[0]
    assert isinstance(ev, ScheduleEvent)
    assert ev.title == "강남 미팅"
    assert ev.place == "강남역"  # location_name → place(문자열, 지오코딩 경유)
    assert ev.start == datetime(2026, 7, 7, 14, 0)
    assert ev.end == datetime(2026, 7, 7, 15, 0)
    # 저장 토큰(유효)이 client에 그대로 전달됨
    assert client.calls[0]["access_token"] == "AC"


async def test_place_falls_back_to_address():
    # location_name 없으면 address로 폴백(둘 다 없는 케이스는 아래 test_place_none_when_no_location).
    client = _FakeClient([_cal_event(location_name=None, location_address="서울 강남구 테헤란로")])
    with _as_user("778899"):
        events = await _source(client=client).fetch_events()
    assert events[0].place == "서울 강남구 테헤란로"


async def test_place_none_when_no_location():
    client = _FakeClient([_cal_event(location_name=None, location_address=None)])
    with _as_user("778899"):
        events = await _source(client=client).fetch_events()
    assert events[0].place is None


# --- graceful degradation ------------------------------------------------------


async def test_no_auth_context_returns_empty():
    client = _FakeClient([_cal_event()])
    with _as_user(None):  # 무 auth(익명 세션) — 사용자 해석 불가
        events = await _source(client=client).fetch_events()
    assert events == []
    assert client.calls == []  # 조회 시도조차 안 함


async def test_no_stored_tokens_returns_empty():
    client = _FakeClient([_cal_event()])
    src = _source(client=client, store=_FakeStore({}))  # 저장 토큰 없음
    with _as_user("778899"):
        events = await src.fetch_events()
    assert events == []
    assert client.calls == []


async def test_client_error_returns_empty():
    client = _FakeClient(error=True)  # 권한 없음·무효 토큰 등
    with _as_user("778899"):
        events = await _source(client=client).fetch_events()
    assert events == []


# --- 토큰 수명(만료 refresh·재저장) --------------------------------------------


async def test_expired_token_refreshes_and_resaves():
    store = _FakeStore({"778899": _tokens(access="OLD", refresh="RF", expires_at=FIXED_NOW - timedelta(minutes=1))})
    oauth = _FakeOAuth(KakaoTokenResponse(access_token="NEW", token_type="bearer", expires_in=21600, refresh_token="RF2"))
    client = _FakeClient([_cal_event()])
    src = _source(client=client, store=store, oauth=oauth)
    with _as_user("778899"):
        await src.fetch_events()
    assert oauth.calls == ["RF"]  # 만료 → 저장된 refresh로 갱신
    assert client.calls[0]["access_token"] == "NEW"  # 갱신된 access로 조회
    # 재저장 확인: 새 access/refresh + 갱신된 만료시각
    subject, saved = store.saved[-1]
    assert subject == "778899"
    assert saved.access_token == "NEW" and saved.refresh_token == "RF2"
    assert saved.access_expires_at == FIXED_NOW + timedelta(seconds=21600)


async def test_refresh_keeps_old_refresh_token_when_absent():
    # 카카오가 새 refresh_token을 안 주면(만료 임박 아님) 기존 값을 유지한다.
    store = _FakeStore({"778899": _tokens(access="OLD", refresh="KEEP", expires_at=FIXED_NOW - timedelta(minutes=1))})
    oauth = _FakeOAuth(KakaoTokenResponse(access_token="NEW", token_type="bearer", expires_in=21600, refresh_token=None))
    src = _source(client=_FakeClient([_cal_event()]), store=store, oauth=oauth)
    with _as_user("778899"):
        await src.fetch_events()
    assert store.saved[-1][1].refresh_token == "KEEP"


async def test_valid_token_skips_refresh():
    oauth = _FakeOAuth()  # response 없음 — 호출되면 assert 터짐
    store = _FakeStore({"778899": _tokens(access="AC", expires_at=FIXED_NOW + timedelta(hours=1))})
    client = _FakeClient([_cal_event()])
    src = _source(client=client, store=store, oauth=oauth)
    with _as_user("778899"):
        await src.fetch_events()
    assert oauth.calls == []  # 유효 → refresh 없음
    assert client.calls[0]["access_token"] == "AC"


async def test_refresh_failure_returns_empty():
    store = _FakeStore({"778899": _tokens(expires_at=FIXED_NOW - timedelta(minutes=1))})
    oauth = _FakeOAuth(error=True)  # unlink·revoke 등 → 카카오 갱신 실패
    client = _FakeClient([_cal_event()])
    src = _source(client=client, store=store, oauth=oauth)
    with _as_user("778899"):
        events = await src.fetch_events()
    assert events == []
    assert client.calls == []  # 유효 토큰 확보 실패 → 조회 안 함


# --- 정책 필터(travel block·all_day) -------------------------------------------


async def test_excludes_travel_block_by_description_tag():
    client = _FakeClient(
        [
            _cal_event("USER", title="진짜 약속"),
            _cal_event("TB1", title="이동: 집 → 강남역", description="언제나가 이동\ncreated_by:eonjenaga-mcp\ntype:travel_block"),
        ]
    )
    with _as_user("778899"):
        events = await _source(client=client).fetch_events()
    titles = [e.title for e in events]
    assert "진짜 약속" in titles
    assert "이동: 집 → 강남역" not in titles  # travel block 제외(되먹임 방지)


async def test_excludes_all_day():
    client = _FakeClient(
        [
            _cal_event("TIMED", title="시간 약속"),
            _cal_event("ALLDAY", title="종일 일정", all_day=True, start=datetime(2026, 7, 7, 0, 0)),
        ]
    )
    with _as_user("778899"):
        events = await _source(client=client).fetch_events()
    assert [e.title for e in events] == ["시간 약속"]  # all_day는 이동 대상 아님 → 제외


# --- 조회 창(오늘 KST / 지정 날짜) ---------------------------------------------


async def test_window_defaults_to_kst_today():
    # clock=UTC 저녁이면 KST는 다음날 → '오늘'은 KST 기준으로 굴러가야 한다(naive UTC date 아님).
    client = _FakeClient([])
    evening_utc = datetime(2026, 7, 7, 16, 0, tzinfo=UTC)  # = KST 2026-07-08 01:00
    src = _source(client=client, clock=lambda: evening_utc)
    with _as_user("778899"):
        await src.fetch_events()
    call = client.calls[0]
    assert call["start"] == datetime(2026, 7, 8, 0, 0)  # KST 오늘(07-08)
    assert call["end"] == datetime(2026, 7, 9, 0, 0)


async def test_window_uses_given_day():
    client = _FakeClient([])
    with _as_user("778899"):
        await _source(client=client).fetch_events(day=date(2026, 7, 10))
    call = client.calls[0]
    assert call["start"] == datetime(2026, 7, 10, 0, 0)
    assert call["end"] == datetime(2026, 7, 11, 0, 0)


async def test_date_window_maps_to_utc_day_bounds_end_to_end():
    # 자가 검증(자율): date → [KST 00:00, 다음날 00:00) → UTC from/to. 앞뒤 날이 섞이면 안 된다.
    # source._window(KST) → 실 client가 UTC로 변환하는 경계까지 end-to-end로 확인한다.
    import httpx

    from app.services.talk_calendar_client import KakaoTalkCalendarClient

    seen = {}

    async def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v2/api/calendar/events":
            seen["from"] = request.url.params["from"]
            seen["to"] = request.url.params["to"]
            return httpx.Response(200, json={"events": [], "has_next": False})
        return httpx.Response(404)

    client = KakaoTalkCalendarClient(client=httpx.AsyncClient(transport=httpx.MockTransport(handler)))
    src = KakaoTalkCalendarSource(
        client=client, store=_FakeStore({"778899": _tokens()}), oauth=_FakeOAuth(),
        clock=lambda: FIXED_NOW,
    )
    with _as_user("778899"):
        await src.fetch_events(day=date(2026, 7, 8))
    # KST 2026-07-08 00:00 = UTC 2026-07-07T15:00:00Z ; 다음날 00:00 = 2026-07-08T15:00:00Z
    assert seen["from"] == "2026-07-07T15:00:00Z"
    assert seen["to"] == "2026-07-08T15:00:00Z"


async def test_missing_expiry_triggers_refresh():
    # access_expires_at=None(만료시각 미상)이면 안전하게 갱신한다.
    store = _FakeStore({"778899": _tokens(expires_at=None)})
    oauth = _FakeOAuth(KakaoTokenResponse(access_token="NEW", token_type="bearer", expires_in=21600))
    src = _source(client=_FakeClient([]), store=store, oauth=oauth)
    with _as_user("778899"):
        await src.fetch_events()
    assert oauth.calls == ["RF"]


# --- _keep 필터 전환 (D2): type:travel_block 기준, created_by만으론 제외 안 함 --------------


async def test_created_by_only_not_excluded():
    # provenance만 있고 type:travel_block 없는 일반 등록분은 review에 노출(방향 B 핵심 교정).
    client = _FakeClient(
        [_cal_event("REG", title="우리 등록분", description="created_by:eonjenaga-mcp")]
    )
    with _as_user("778899"):
        events = await _source(client=client).fetch_events()
    assert [e.title for e in events] == ["우리 등록분"]  # created_by만으론 제외 안 됨


# --- target_key / sig 결정론 (D2) — 순수 함수 -------------------------------------------


def _draft(**kw):
    defaults = dict(
        title="이동: 집 → 강남역",
        depart=datetime(2026, 7, 7, 13, 0),
        arrive=datetime(2026, 7, 7, 14, 0),
        route_summary="집-[2호선]-강남",
        target_title="강남 미팅",
        target_start=datetime(2026, 7, 7, 14, 0),
        place=PlaceRef(name="강남역", x=127.0276, y=37.4979),
        reminders=[0],
    )
    defaults.update(kw)
    return TravelBlockDraft(**defaults)


def test_target_key_prefers_event_id():
    assert _target_key(_draft(target_event_id="E9")) == "evt:E9"


def test_target_key_manual_hash_normalizes_start_tz():
    # tz-aware(UTC)와 naive KST가 같은 시각이면 같은 target_key(start_iso 정규화 → 결정론).
    naive = _draft(target_start=datetime(2026, 7, 7, 14, 0))
    aware = _draft(target_start=datetime(2026, 7, 7, 5, 0, tzinfo=UTC))  # = 14:00 KST
    key = _target_key(naive)
    assert key.startswith("man:")
    assert key == _target_key(aware)


def test_content_sig_changes_with_departure():
    base = _draft(depart=datetime(2026, 7, 7, 13, 0))
    later = _draft(depart=datetime(2026, 7, 7, 13, 20))
    assert _content_sig(base) != _content_sig(later)


def test_travel_description_prepends_route_line_with_emoji():
    desc = _travel_description("man:abc", "deadbeef", "집-[2호선]-강남", RouteMode.SUBWAY)
    lines = desc.splitlines()
    assert lines[0] == "🚇 집-[2호선]-강남"       # 경로 줄이 맨 위
    assert "type:travel_block" in desc            # 머신 태그 공존
    assert "target:man:abc" in desc and "sig:deadbeef" in desc


def test_travel_description_no_route_is_tags_only():
    desc = _travel_description("evt:E1", "cafe")
    assert desc.startswith("type:travel_block")   # 경로 없으면 태그만


# --- CalendarWriter: create_event (일반 user event, 기본 캘린더·태그 없음) ----------------


async def test_create_event_to_base_calendar_no_tag():
    client = _FakeClient()
    with _as_user("778899"):
        eid = await _source(client=client).create_event(
            title="강남 미팅",
            start=datetime(2026, 7, 7, 14, 0),
            end=datetime(2026, 7, 7, 15, 0),
            location=EventLocation(name="강남역", latitude=37.4979, longitude=127.0276),
        )
    assert eid == "NEW1"
    c = client.created[0]
    assert c["calendar_id"] is None  # 기본 캘린더
    assert c["description"] is None  # 머신 태그 없음(일반 등록분)
    assert c["location"].name == "강남역"


async def test_create_event_no_auth_raises():
    with _as_user(None):
        with pytest.raises(CalendarNotLinkedError):
            await _source(client=_FakeClient()).create_event(
                title="t", start=datetime(2026, 7, 7, 9, 0), end=datetime(2026, 7, 7, 10, 0)
            )


async def test_create_event_travel_kind_tags_description():
    # kind=travel(is_travel=True) 등록분은 description에 type:travel_block 태그를 심어 review가
    # 제외한다(이동의 이동 방지, ADR-028 ①). 사람용 메모(경로)는 태그 위에 보존한다.
    client = _FakeClient()
    with _as_user("778899"):
        await _source(client=client).create_event(
            title="이동: 집 → 강남역",
            start=datetime(2026, 7, 7, 13, 0),
            end=datetime(2026, 7, 7, 14, 0),
            description="🚇 집 -[2호선]- 강남",
            is_travel=True,
        )
    desc = client.created[0]["description"]
    assert "type:travel_block" in desc  # review 제외 키(_keep이 걸러냄)
    assert desc.splitlines()[0] == "🚇 집 -[2호선]- 강남"  # 경로 줄 보존(상세 화면 가독)


async def test_create_event_travel_kind_tags_only_when_no_memo():
    client = _FakeClient()
    with _as_user("778899"):
        await _source(client=client).create_event(
            title="이동", start=datetime(2026, 7, 7, 13, 0),
            end=datetime(2026, 7, 7, 14, 0), is_travel=True,
        )
    assert client.created[0]["description"] == "type:travel_block"  # 메모 없으면 태그만


async def test_create_event_appointment_kind_keeps_memo_untagged():
    # 기본(is_travel=False)은 메모가 있어도 태그를 심지 않는다 — 일반 등록분은 review에 노출.
    client = _FakeClient()
    with _as_user("778899"):
        await _source(client=client).create_event(
            title="강남 미팅", start=datetime(2026, 7, 7, 14, 0),
            end=datetime(2026, 7, 7, 15, 0), description="메모",
        )
    assert client.created[0]["description"] == "메모"  # 태그 미주입


# --- CalendarWriter: upsert_travel_blocks (전용 서브캘린더·멱등) --------------------------

_SUB = CalendarSummary(id="user_sub", name="언제나가 이동")


async def test_upsert_creates_block_with_tags_in_subcalendar():
    client = _FakeClient(calendars=[_SUB])
    with _as_user("778899"):
        result = await _source(client=client).upsert_travel_blocks(date(2026, 7, 7), [_draft()])
    assert (result.created, result.updated, result.skipped, result.deleted) == (1, 0, 0, 0)
    assert client.created_calendars == []  # 이미 있는 서브캘린더 재사용(get-or-create)
    c = client.created[0]
    assert c["calendar_id"] == "user_sub"  # 전용 서브캘린더
    desc = c["description"]
    assert "type:travel_block" in desc
    assert "created_by:eonjenaga-mcp" in desc
    assert "target:man:" in desc and "sig:" in desc
    assert "🧭 집-[2호선]-강남" in desc  # mode 없으면 범용 🧭 + route_summary(경로 줄)
    assert c["reminders"] == [0]
    # place(PlaceRef x=경도·y=위도) → EventLocation(lat=y, lon=x) 변환(_to_location)
    assert c["location"].latitude == 37.4979 and c["location"].longitude == 127.0276


async def test_upsert_block_memo_uses_mode_emoji():
    client = _FakeClient(calendars=[_SUB])
    with _as_user("778899"):
        await _source(client=client).upsert_travel_blocks(
            date(2026, 7, 7), [_draft(mode=RouteMode.SUBWAY)]
        )
    assert "🚇 집-[2호선]-강남" in client.created[0]["description"]  # 지하철 mode → 🚇


async def test_upsert_creates_subcalendar_when_absent():
    client = _FakeClient(calendars=[])  # 전용 서브캘린더 없음 → 생성
    with _as_user("778899"):
        await _source(client=client).upsert_travel_blocks(date(2026, 7, 7), [_draft()])
    assert client.created_calendars == ["언제나가 이동"]
    assert client.created[0]["calendar_id"] == "user_1"


def _existing_block(eid, *, description):
    return _cal_event(
        eid,
        title="이동: 집 → 강남역",
        description=description,
        start=datetime(2026, 7, 7, 13, 0),
        end=datetime(2026, 7, 7, 14, 0),
    )


async def _created_description(block):
    """블록 1개를 한 번 upsert해 심어진 description을 얻는다(round-trip 검증용)."""
    c = _FakeClient(calendars=[_SUB])
    with _as_user("778899"):
        await _source(client=c).upsert_travel_blocks(date(2026, 7, 7), [block])
    return c.created[0]["description"]


async def test_upsert_skips_when_sig_unchanged():
    block = _draft()
    desc = await _created_description(block)
    existing = _existing_block("TB1", description=desc)
    client = _FakeClient(events=[existing], calendars=[_SUB])
    with _as_user("778899"):
        result = await _source(client=client).upsert_travel_blocks(date(2026, 7, 7), [block])
    assert (result.created, result.updated, result.skipped, result.deleted) == (0, 0, 1, 0)
    assert client.created == [] and client.deleted == []  # write 0 (알림 보존)


async def test_upsert_replaces_when_sig_changed():
    old = _draft(depart=datetime(2026, 7, 7, 13, 0))
    desc = await _created_description(old)
    existing = _existing_block("TB1", description=desc)
    # 같은 target(대상 일정 동일)인데 출발시각만 바뀜 → sig 달라짐 → delete+create.
    new = _draft(depart=datetime(2026, 7, 7, 12, 40))
    client = _FakeClient(events=[existing], calendars=[_SUB])
    with _as_user("778899"):
        result = await _source(client=client).upsert_travel_blocks(date(2026, 7, 7), [new])
    assert (result.created, result.updated, result.skipped, result.deleted) == (0, 1, 0, 0)
    assert client.deleted == ["TB1"]  # 기존 삭제
    assert len(client.created) == 1  # 새로 생성


# --- D6: update-in-place 플래그(on) — event_id·reminders 보존(라이브 실측 PASS) ------------


async def test_upsert_updates_in_place_when_flag_on():
    # 플래그 on → sig 변경은 delete+create가 아니라 update-in-place(event_id 유지).
    desc = await _created_description(_draft(depart=datetime(2026, 7, 7, 13, 0)))
    existing = _existing_block("TB1", description=desc)
    new = _draft(depart=datetime(2026, 7, 7, 12, 40))  # 출발시각만 변경 → sig 달라짐
    client = _FakeClient(events=[existing], calendars=[_SUB])
    with _as_user("778899"):
        result = await _source(client=client, update_in_place=True).upsert_travel_blocks(
            date(2026, 7, 7), [new]
        )
    assert (result.created, result.updated, result.skipped, result.deleted) == (0, 1, 0, 0)
    assert client.deleted == [] and client.created == []  # delete+create 안 함
    assert len(client.updated) == 1
    u = client.updated[0]
    assert u["id"] == "TB1"  # 기존 event_id 보존
    assert u["calendar_id"] == "user_sub"  # 전용 서브캘린더 유지
    assert u["reminders"] == [0]  # reminders 재설정(생존)
    assert "type:travel_block" in u["description"] and "sig:" in u["description"]  # 태그 갱신


async def test_upsert_falls_back_to_delete_create_on_kakao_error():
    # 플래그 on이지만 update가 kapi 도메인 에러(4xx) → 검증된 delete+create로 폴백.
    desc = await _created_description(_draft(depart=datetime(2026, 7, 7, 13, 0)))
    existing = _existing_block("TB1", description=desc)
    new = _draft(depart=datetime(2026, 7, 7, 12, 40))
    client = _FakeClient(
        events=[existing],
        calendars=[_SUB],
        update_error=KakaoTalkCalendarError("host mismatch", status=400),
    )
    with _as_user("778899"):
        result = await _source(client=client, update_in_place=True).upsert_travel_blocks(
            date(2026, 7, 7), [new]
        )
    assert (result.created, result.updated, result.skipped, result.deleted) == (0, 1, 0, 0)
    assert client.deleted == ["TB1"]  # 폴백: 기존 삭제
    assert len(client.created) == 1  # 폴백: 새로 생성


async def test_upsert_fallback_tolerates_missing_event_on_delete():
    # update 404(이미 삭제) → 폴백 delete도 404 → 관용하고 create로 재생성(예외 없음).
    desc = await _created_description(_draft(depart=datetime(2026, 7, 7, 13, 0)))
    existing = _existing_block("TB1", description=desc)
    new = _draft(depart=datetime(2026, 7, 7, 12, 40))
    client = _FakeClient(
        events=[existing],
        calendars=[_SUB],
        update_error=KakaoTalkCalendarError("event not found", status=404),
        delete_error=KakaoTalkCalendarError("event not found", status=404),
    )
    with _as_user("778899"):
        result = await _source(client=client, update_in_place=True).upsert_travel_blocks(
            date(2026, 7, 7), [new]
        )
    assert (result.created, result.updated, result.deleted) == (0, 1, 0)
    assert len(client.created) == 1  # 관용 후 재생성


async def test_upsert_update_non_domain_error_propagates():
    # 도메인 에러(KakaoTalkCalendarError)만 폴백 — 일시/프로그래밍 예외는 전파(무차별 catch 금지).
    desc = await _created_description(_draft(depart=datetime(2026, 7, 7, 13, 0)))
    existing = _existing_block("TB1", description=desc)
    new = _draft(depart=datetime(2026, 7, 7, 12, 40))
    client = _FakeClient(
        events=[existing], calendars=[_SUB], update_error=RuntimeError("transient")
    )
    with _as_user("778899"):
        with pytest.raises(RuntimeError):
            await _source(client=client, update_in_place=True).upsert_travel_blocks(
                date(2026, 7, 7), [new]
            )
    assert client.deleted == [] and client.created == []  # 폴백 안 함(전파)


_STALE_DESC = "type:travel_block\ncreated_by:eonjenaga-mcp\ntarget:man:deadbeef00\nsig:aaaa"


async def test_upsert_deletes_stale_target_within_scope():
    # 이번 sync가 만든 블록 시간 범위 안의 잔존 블록(대상 사라짐)은 정리 삭제.
    existing = _existing_block("TBSTALE", description=_STALE_DESC)  # start 13:00
    client = _FakeClient(events=[existing], calendars=[_SUB])
    covering = _draft(  # 범위 [12:00, 15:00]가 잔존(13:00)을 감싼다
        depart=datetime(2026, 7, 7, 12, 0), arrive=datetime(2026, 7, 7, 15, 0),
        target_title="오후 미팅", target_start=datetime(2026, 7, 7, 15, 0),
    )
    with _as_user("778899"):
        result = await _source(client=client).upsert_travel_blocks(date(2026, 7, 7), [covering])
    assert (result.created, result.deleted) == (1, 1)  # 새 블록 생성 + 범위 내 잔존 삭제
    assert client.deleted == ["TBSTALE"]


async def test_upsert_keeps_stale_target_out_of_scope():
    # 부분 리뷰: 오전만 sync → 범위 밖(오후 13:00) 잔존 블록은 보존(범위 밖 삭제 금지, ADR-028 ④).
    existing = _existing_block("TBSTALE", description=_STALE_DESC)  # start 13:00(오후)
    client = _FakeClient(events=[existing], calendars=[_SUB])
    morning = _draft(  # 범위 [08:00, 09:00] — 13:00 미포함
        depart=datetime(2026, 7, 7, 8, 0), arrive=datetime(2026, 7, 7, 9, 0),
        target_title="오전 미팅", target_start=datetime(2026, 7, 7, 9, 0),
    )
    with _as_user("778899"):
        result = await _source(client=client).upsert_travel_blocks(date(2026, 7, 7), [morning])
    assert result.deleted == 0
    assert client.deleted == []  # 범위 밖 → 보존


async def test_upsert_empty_plan_deletes_nothing():
    # 빈 계획(blocks=[])은 범위가 없어 아무것도 지우지 않는다(안전).
    existing = _existing_block("TBSTALE", description=_STALE_DESC)
    client = _FakeClient(events=[existing], calendars=[_SUB])
    with _as_user("778899"):
        result = await _source(client=client).upsert_travel_blocks(date(2026, 7, 7), [])
    assert result.deleted == 0 and client.deleted == []


async def test_upsert_no_auth_raises():
    with _as_user(None):
        with pytest.raises(CalendarNotLinkedError):
            await _source(client=_FakeClient()).upsert_travel_blocks(date(2026, 7, 7), [_draft()])


# --- 멱등 window: 조회 창이 blocks 실제 범위(다른 날짜·자정 넘김 depart)를 덮어야 함 --------------


async def _synced_existing(block, *, eid="TB1"):
    """block을 실제 upsert했을 때 심어지는 기존 travel block(start=depart, 심어진 태그 description).

    2차 sync가 이 블록을 index로 잡아 skip하는지(멱등)를 재현하기 위한 fixture다.
    """
    desc = await _created_description(block)
    return _cal_event(
        eid, title=block.title, start=block.depart, end=block.arrive, description=desc
    )


async def test_upsert_idempotent_when_events_next_day_and_date_omitted():
    # 이슈 1: 내일(7/8) 일정 + date 생략. clock은 오늘(7/7)이라 _window(None)=오늘 → 조회 창을
    # blocks 범위로 넓히지 않으면 내일 블록이 창 밖 → 못 찾고 매 호출 재create(멱등 위반).
    block = _draft(
        depart=datetime(2026, 7, 8, 13, 0),
        arrive=datetime(2026, 7, 8, 14, 0),
        target_title="내일 미팅",
        target_start=datetime(2026, 7, 8, 14, 0),
    )
    existing = await _synced_existing(block)
    client = _FakeClient(events=[existing], calendars=[_SUB], window_filter=True)
    with _as_user("778899"):
        result = await _source(client=client).upsert_travel_blocks(None, [block])  # date 생략
    assert (result.created, result.skipped) == (0, 1)  # 재호출 = skip(중복 생성 없음)
    assert client.created == []


async def test_upsert_idempotent_when_depart_crosses_midnight_to_prev_day():
    # 이슈 2: 자정 직후(7/8 00:10) 일정의 depart가 전날(7/7 23:40)로 넘어감. date=7/8 재sync 시
    # _window(7/8)만으론 전날 depart가 창 밖 → 못 찾음. blocks 범위로 확장해 기존 블록을 찾는다.
    block = _draft(
        depart=datetime(2026, 7, 7, 23, 40),
        arrive=datetime(2026, 7, 8, 0, 10),
        target_title="자정 직후 미팅",
        target_start=datetime(2026, 7, 8, 0, 10),
    )
    existing = await _synced_existing(block)
    client = _FakeClient(events=[existing], calendars=[_SUB], window_filter=True)
    with _as_user("778899"):
        result = await _source(client=client).upsert_travel_blocks(date(2026, 7, 8), [block])
    assert (result.created, result.skipped) == (0, 1)  # 전날 depart 블록도 찾아 skip
    assert client.created == []
