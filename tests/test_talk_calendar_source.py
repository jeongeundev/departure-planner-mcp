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

from app.models import ScheduleEvent
from app.services.kakao_oauth_client import KakaoOAuthError, KakaoTokenResponse
from app.services.talk_calendar_client import CalendarEvent, KakaoTalkCalendarError
from app.services.talk_calendar_source import KakaoTalkCalendarSource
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
    def __init__(self, events: list[CalendarEvent] | None = None, error: bool = False) -> None:
        self._events = events or []
        self._error = error
        self.calls: list[dict] = []

    async def fetch_events(self, access_token, *, start, end, calendar_id=None):
        self.calls.append(
            {"access_token": access_token, "start": start, "end": end, "calendar_id": calendar_id}
        )
        if self._error:
            raise KakaoTalkCalendarError("no permission", status=403)
        return self._events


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


def _source(*, client, store=None, oauth=None, clock=lambda: FIXED_NOW):
    return KakaoTalkCalendarSource(
        client=client,
        store=store or _FakeStore({"778899": _tokens()}),
        oauth=oauth or _FakeOAuth(),
        clock=clock,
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
