"""톡캘린더 REST client — 일정 읽기 순수 transport 계층(ADR-024/025, Phase C2).

우리 서버가 보관한 카카오 access token으로 kapi 톡캘린더를 조회하는 **순수 transport**다
(호출 시점 사용자 해석·토큰 조회/갱신·travel block 정책은 상위 `KakaoTalkCalendarSource`의 몫):
  - 목록 `GET /v2/api/calendar/events?from=&to=`  → 이벤트 brief(시각·제목·타입, **location 없음**)
  - 상세 `GET /v2/api/calendar/event?event_id=`  → location·description(상세에만, 스모크 4 확증)

`fetch_events`는 목록 1콜 + 상세 **N+1 `asyncio.gather` 병렬**로 합친다. 시각은 반복 일정의
per-인스턴스 정합을 위해 **목록 brief에서** 취하고, 상세는 location·description **보강**만 한다.

⚠️ 시간대 경계(ADR-025 ⓖ): 카카오는 UTC ISO8601("2022-10-27T03:00:00Z")로 주고받는다. 이
경계에서만 UTC↔naive KST로 변환해 내부 규약(naive KST, ADR-006)으로 진입시킨다 — 내부 규약은
바꾸지 않는다. all_day는 부동(floating) 날짜라 tz 이동 없이 날짜만 취한다(+9h 시 날짜 밀림 방지).

식별자·로그에 "kakao" 노출은 무방(내부 클래스·파일명, ADR-024 ⓕ) — MCP 서버명/tool명엔 금지.
토큰·좌표 원문은 로그하지 않는다. 좌표는 담아 두되(라이브 좌표 유무 실측·향후 직결용) 엔진엔
연동하지 않는다 — place는 name/address 문자열로 기존 지오코딩을 경유한다(ADR-025 #3 결정).
"""

from __future__ import annotations

import asyncio
import hashlib
import json
from dataclasses import dataclass
from datetime import date, datetime, timezone
from zoneinfo import ZoneInfo

import httpx

KST = ZoneInfo("Asia/Seoul")
_UTC = timezone.utc
_KST_TZ_NAME = "Asia/Seoul"


class KakaoTalkCalendarError(RuntimeError):
    """톡캘린더 kapi 호출이 오류 봉투로 실패했을 때(무효 토큰·권한 없음 등).

    상위 `KakaoTalkCalendarSource`가 잡아 익명/빈 결과로 graceful 처리한다(읽기 경로는
    best-effort degradation — ADR-011/025 ⓔ). code는 kapi 에러 봉투의 `code`(음수)다.
    """

    def __init__(self, message: str, *, code: str | None = None, status: int | None = None) -> None:
        super().__init__(message)
        self.code = code
        self.status = status


@dataclass(frozen=True)
class CalendarEvent:
    """톡캘린더 이벤트 1건(목록 brief + 상세 보강). 시각은 naive KST(내부 규약).

    location_*·좌표는 상세에서만 온다(스모크 4). 좌표(latitude/longitude)는 기록용으로 담되
    엔진엔 미연동(place=name/address 문자열 지오코딩 경유). description은 travel block 태그
    판별(상위 source)에 쓰인다.
    """

    id: str
    title: str | None
    start: datetime  # naive KST
    end: datetime | None  # naive KST
    all_day: bool
    type: str | None  # USER/TEAM/PUBLIC/SUBSCRIBE
    calendar_id: str | None
    location_name: str | None
    location_address: str | None
    latitude: float | None
    longitude: float | None
    description: str | None


@dataclass(frozen=True)
class EventLocation:
    """쓰기 방향 location 입력. name-only(②)부터 좌표까지 부분 지정 가능(None 필드는 생략)."""

    name: str | None = None
    address: str | None = None
    latitude: float | None = None
    longitude: float | None = None


@dataclass(frozen=True)
class CalendarSummary:
    """소유 캘린더 요약(목록 조회). travel block 전용 서브캘린더 get-or-create에 name으로 매칭."""

    id: str
    name: str | None  # 기본 캘린더는 name 없음(스모크 3), 서브캘린더는 생성 시 준 이름


class KakaoTalkCalendarClient:
    """톡캘린더 REST 비동기 client(순수 transport). access token은 호출마다 주입받는다.

    읽기(fetch_events)에 더해 쓰기(create/update/delete event·서브캘린더 CRUD, Phase D)를
    제공한다 — 전부 순수 transport다(사용자 해석·멱등·get-or-create 정책은 상위 source의 몫).
    쓰기 방향 시각은 naive KST → UTC(`_utc_iso`)로 이 경계에서 변환한다(ADR-025 ⓖ, 읽기와 대칭).
    """

    DEFAULT_API_BASE_URL = "https://kapi.kakao.com"

    def __init__(
        self,
        *,
        api_base_url: str = DEFAULT_API_BASE_URL,
        client: httpx.AsyncClient | None = None,
        max_retries: int = 3,
        retry_backoff: float = 0.5,
    ) -> None:
        self._api_base_url = api_base_url.rstrip("/")
        self._client = client or httpx.AsyncClient()
        self._max_retries = max_retries
        self._retry_backoff = retry_backoff

    async def fetch_events(
        self,
        access_token: str,
        *,
        start: datetime,
        end: datetime,
        calendar_id: str | None = None,
    ) -> list[CalendarEvent]:
        """[start, end)(naive KST) 창의 이벤트를 목록+상세 N+1 병렬로 합쳐 돌려준다.

        시각은 목록 brief에서(반복 인스턴스 정합), location·description은 상세에서 보강한다.
        상세 하나가 실패해도(삭제 레이스 등) 그 이벤트는 location 없이 살린다(하루 통째 상실 방지).
        C2는 단일 페이지(하루 <100건 가정) — has_next 페이지네이션은 미구현(필요 시 후속).
        """
        briefs = await self._list_briefs(access_token, start, end, calendar_id)
        with_id = [b for b in briefs if b.get("id")]
        details = await asyncio.gather(
            *(self._get_detail(access_token, str(b["id"])) for b in with_id),
            return_exceptions=True,
        )
        events = [
            _merge(b, d if isinstance(d, dict) else None) for b, d in zip(with_id, details)
        ]
        # id 없는 bare-time brief = 사용자 본인/타 서비스가 만든 일정(kapi가 time만 준다, ADR-027).
        # 상세 조회·식별은 불가라 내용은 못 읽지만, 시각은 있으니 **busy 블록으로 유지**한다 —
        # find_available_slot 충돌 계산에 반드시 포함돼야 하기 때문(③). start_at 없는 항목만 버린다.
        busy = [
            _busy_event(b)
            for b in briefs
            if not b.get("id") and (b.get("time") or {}).get("start_at")
        ]
        return events + busy

    async def create_event(
        self,
        access_token: str,
        *,
        title: str,
        start: datetime,
        end: datetime,
        calendar_id: str | None = None,
        location: EventLocation | None = None,
        description: str | None = None,
        reminders: list[int] | None = None,
    ) -> str:
        """일정 생성(`POST create/event`). 생성된 event_id를 돌려준다.

        calendar_id None이면 kapi 기본 캘린더(primary). 비멱등이라 5xx에 재시도하지 않는다
        (중복 생성 방지 — retry=False). 시각은 naive KST → UTC(_utc_iso)로 변환해 담는다.
        """
        data = {"event": _event_json(title, start, end, location, description, reminders)}
        if calendar_id:
            data["calendar_id"] = calendar_id
        resp = await self._request_json(
            access_token, "POST", "/v2/api/calendar/create/event", data=data, retry=False
        )
        return str(resp["event_id"])

    async def update_event(
        self,
        access_token: str,
        *,
        event_id: str,
        title: str,
        start: datetime,
        end: datetime,
        calendar_id: str | None = None,
        location: EventLocation | None = None,
        description: str | None = None,
        reminders: list[int] | None = None,
    ) -> str:
        """일정 수정(`POST update/event/host`). event_id를 유지한 채 필드를 갱신한다.

        ⚠️ 런타임 동작(event_id 보존·reminders 생존)은 D6 라이브 실측 전이라, 이 메서드는
        플래그 최적화용으로만 두고 D2~D5 sync 경로는 delete+create를 쓴다(ADR-028 ④ B-결정).
        """
        data = {
            "event_id": event_id,
            "event": _event_json(title, start, end, location, description, reminders),
        }
        if calendar_id:
            data["calendar_id"] = calendar_id
        resp = await self._request_json(
            access_token, "POST", "/v2/api/calendar/update/event/host", data=data, retry=False
        )
        return str(resp.get("event_id", event_id))

    async def delete_event(self, access_token: str, event_id: str) -> None:
        """일정 삭제(`DELETE delete/event`). 멱등이라 일시 오류 재시도 허용."""
        await self._request_json(
            access_token, "DELETE", "/v2/api/calendar/delete/event", params={"event_id": event_id}
        )

    async def create_calendar(
        self,
        access_token: str,
        *,
        name: str,
        color: str | None = None,
        reminder: int | None = None,
    ) -> str:
        """서브캘린더 생성(`POST create/calendar`). calendar_id를 돌려준다(비멱등 — 재시도 없음)."""
        data = {"name": name}
        if color is not None:
            data["color"] = color
        if reminder is not None:
            data["reminder"] = str(reminder)
        resp = await self._request_json(
            access_token, "POST", "/v2/api/calendar/create/calendar", data=data, retry=False
        )
        return str(resp["calendar_id"])

    async def list_calendars(self, access_token: str) -> list[CalendarSummary]:
        """소유 캘린더 목록(`GET calendars`). 서브캘린더 get-or-create용 id+name만 추린다."""
        resp = await self._request_json(access_token, "GET", "/v2/api/calendar/calendars")
        cals = resp.get("calendars")
        if not isinstance(cals, list):
            return []
        return [CalendarSummary(id=str(c["id"]), name=c.get("name")) for c in cals if c.get("id")]

    async def delete_calendar(self, access_token: str, calendar_id: str) -> None:
        """서브캘린더 삭제(`DELETE delete/calendar`). 멱등이라 일시 오류 재시도 허용."""
        await self._request_json(
            access_token,
            "DELETE",
            "/v2/api/calendar/delete/calendar",
            params={"calendar_id": calendar_id},
        )

    async def _list_briefs(
        self, access_token: str, start: datetime, end: datetime, calendar_id: str | None
    ) -> list[dict]:
        params: dict[str, str] = {"from": _utc_iso(start), "to": _utc_iso(end)}
        if calendar_id:
            params["calendar_id"] = calendar_id
        data = await self._request_json(
            access_token, "GET", "/v2/api/calendar/events", params=params
        )
        events = data.get("events")
        return events if isinstance(events, list) else []

    async def _get_detail(self, access_token: str, event_id: str) -> dict:
        data = await self._request_json(
            access_token, "GET", "/v2/api/calendar/event", params={"event_id": event_id}
        )
        event = data.get("event")
        return event if isinstance(event, dict) else {}

    async def _request_json(
        self,
        access_token: str,
        method: str,
        path: str,
        *,
        params: dict[str, str] | None = None,
        data: dict[str, str] | None = None,
        retry: bool = True,
    ) -> dict:
        """Bearer 요청. 일시 오류(연결·5xx·408/429)는 지수백오프 재시도, 4xx 봉투는 에러 전파.

        kakao_oauth_client와 동일한 재시도 규약(4xx=영구, 408/429·5xx=일시)을 따른다. 단
        비멱등 쓰기(create/update)는 retry=False로 즉시 전파해 중복 생성을 막는다. 본문 없는
        응답(DELETE 등)은 {}로 반환한다.
        """
        url = f"{self._api_base_url}{path}"
        headers = {"Authorization": f"Bearer {access_token}"}
        attempts = self._max_retries if retry else 0
        for attempt in range(attempts + 1):
            try:
                resp = await self._client.request(
                    method, url, params=params, data=data, headers=headers
                )
                resp.raise_for_status()
                return resp.json() if resp.content else {}
            except (httpx.TransportError, httpx.HTTPStatusError) as exc:
                status = exc.response.status_code if isinstance(exc, httpx.HTTPStatusError) else None
                permanent = status is not None and status < 500 and status not in (408, 429)
                if permanent:
                    raise _api_error(exc.response) from exc  # type: ignore[union-attr]
                if attempt == attempts:
                    raise
                await asyncio.sleep(self._retry_backoff * (2**attempt))
        raise AssertionError("unreachable")


def _merge(brief: dict, detail: dict | None) -> CalendarEvent:
    """목록 brief(시각·제목·타입) + 상세 detail(location·description)을 CalendarEvent로 합친다."""
    time = brief.get("time") or {}
    all_day = bool(time.get("all_day"))
    detail = detail or {}
    loc = detail.get("location") or {}
    return CalendarEvent(
        id=str(brief["id"]),
        title=brief.get("title"),
        start=_event_dt(time.get("start_at"), all_day),  # type: ignore[arg-type]
        end=_event_dt(time.get("end_at"), all_day),
        all_day=all_day,
        type=brief.get("type"),
        calendar_id=brief.get("calendar_id"),
        location_name=loc.get("name"),
        location_address=loc.get("address"),
        latitude=loc.get("latitude"),
        longitude=loc.get("longitude"),
        description=detail.get("description"),
    )


def _busy_event(brief: dict) -> CalendarEvent:
    """id 없는 bare-time brief → busy CalendarEvent(제목·장소 없음, 상세 조회 없음).

    id는 **결정론적 synthetic**(`busy:<hash(start|end)>`) — 내부 dedup·테스트 안정용이며 외부
    kapi event_id가 아니다(kapi id는 숫자열). busy 여부는 `id.startswith("busy:")`로 구분한다.
    """
    time = brief.get("time") or {}
    all_day = bool(time.get("all_day"))
    start = _event_dt(time.get("start_at"), all_day)
    end = _event_dt(time.get("end_at"), all_day)
    return CalendarEvent(
        id=_busy_id(start, end),
        title=None,
        start=start,  # type: ignore[arg-type]  # start_at 있는 brief만 들어옴(호출부 필터)
        end=end,
        all_day=all_day,
        type=brief.get("type"),
        calendar_id=brief.get("calendar_id"),
        location_name=None,
        location_address=None,
        latitude=None,
        longitude=None,
        description=None,
    )


def _busy_id(start: datetime | None, end: datetime | None) -> str:
    """busy 블록 synthetic id(내부용, 외부 event_id 아님). 같은 시각 창은 같은 id(결정론)."""
    raw = f"{start.isoformat() if start else ''}|{end.isoformat() if end else ''}"
    return "busy:" + hashlib.sha256(raw.encode()).hexdigest()[:10]


def _event_dt(iso: str | None, all_day: bool) -> datetime | None:
    """이벤트 시각 문자열 → naive KST. all_day는 부동 날짜라 tz 이동 없이 날짜만 취한다."""
    if not iso:
        return None
    if all_day:
        d = date.fromisoformat(iso[:10])
        return datetime(d.year, d.month, d.day)
    return datetime.fromisoformat(iso.replace("Z", "+00:00")).astimezone(KST).replace(tzinfo=None)


def _utc_iso(kst_naive: datetime) -> str:
    """naive KST → UTC RFC5545("...Z"). from/to 요청 파라미터·쓰기 시각용."""
    aware = kst_naive.replace(tzinfo=KST) if kst_naive.tzinfo is None else kst_naive
    return aware.astimezone(_UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _event_json(
    title: str,
    start: datetime,
    end: datetime,
    location: EventLocation | None,
    description: str | None,
    reminders: list[int] | None,
) -> str:
    """EventCreate/Update 객체를 JSON 문자열로(form 파라미터 `event`). 시각은 UTC 변환·timed only."""
    event: dict = {
        "title": title,
        "time": {
            "start_at": _utc_iso(start),
            "end_at": _utc_iso(end),
            "time_zone": _KST_TZ_NAME,
            "all_day": False,
        },
    }
    if location is not None:
        loc = _location_payload(location)
        if loc:
            event["location"] = loc
    if description is not None:
        event["description"] = description
    if reminders:
        event["reminders"] = list(reminders)
    return json.dumps(event, ensure_ascii=False)


def _location_payload(location: EventLocation) -> dict:
    """EventLocation → kapi location dict. None 필드는 생략(name-only ②부터 좌표까지)."""
    out: dict = {}
    if location.name is not None:
        out["name"] = location.name
    if location.address is not None:
        out["address"] = location.address
    if location.latitude is not None:
        out["latitude"] = location.latitude
    if location.longitude is not None:
        out["longitude"] = location.longitude
    return out


def _api_error(response: httpx.Response) -> KakaoTalkCalendarError:
    """kapi 에러 응답 → KakaoTalkCalendarError(msg·code 보존)."""
    try:
        body = response.json()
    except ValueError:
        body = {}
    if not isinstance(body, dict):
        body = {}
    code = body.get("code")
    return KakaoTalkCalendarError(
        str(body.get("msg") or body.get("error") or "talk calendar request failed"),
        code=str(code) if code is not None else None,
        status=response.status_code,
    )
