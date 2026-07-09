"""KakaoTalkCalendarSource — CalendarSource 구현체(톡캘린더 REST 실연동, ADR-024/025, C2 ②).

`service.CalendarSource` 포트를 만족한다(구조적 typing — 순환 import를 피해 명시 상속은 안 함).
`TripService`가 events 인자 없이 호출하면 이 소스가 채운다(events 명시 > 캘린더 > need_events
우선순위는 `_events_or_fetch`가 보존 — 계약 불변).

호출 시점(매 tool 호출)마다:
  1. SDK AuthContext(`get_access_token().subject`)로 사용자(카카오 회원번호)를 해석(ADR-026 ⓒ).
  2. UserStore에서 그 사용자의 카카오 토큰을 조회 — access 만료(±skew)면 refresh·재저장.
  3. client로 [오늘 or 지정일] 창을 조회(목록+상세 N+1 병렬).
  4. travel block·all_day를 제외하고 ScheduleEvent로 매핑.

**graceful degradation(ADR-025 ⓔ)**: 무 auth(익명 세션)·무 저장토큰·refresh 실패(unlink·
revoke)·client 오류(권한 없음 등)는 예외를 던지지 않고 **빈 리스트**를 돌려준다 — 호출부는
need_events로 자연 폴백하고, 익명 모드는 100% 보존된다(무토큰 회귀 없음).

⚠️ travel block 식별(ADR-025 ⓓ): C2는 **description 태그로 임시 식별**한다. 최종 식별은 전용
서브캘린더(calendar_id) 기준이며 **Phase D에서 확정**한다(PROGRESS 확정결정). C2엔 우리가 만든
이동 일정이 아직 없어 실제 매칭은 0이지만, 되먹임 방지 배선을 미리 넣어 둔다.
좌표는 CalendarEvent에 담겨 있으나 엔진엔 연동하지 않는다 — place=name/address 문자열로 기존
지오코딩을 경유한다(ADR-025 #3, 좌표 직결은 라이브 좌표 유무 실측 후).
"""

from __future__ import annotations

import hashlib
from datetime import date, datetime, timedelta, timezone
from typing import Callable, Protocol
from zoneinfo import ZoneInfo

from mcp.server.auth.middleware.auth_context import get_access_token

from app.models import PlaceRef, ScheduleEvent, TravelBlockDraft, TravelSyncResult
from app.services.kakao_oauth_client import KakaoOAuthError
from app.services.talk_calendar_client import (
    CalendarEvent,
    CalendarSummary,
    EventLocation,
    KakaoTalkCalendarError,
)
from app.store import KakaoTokens, UserStore

KST = ZoneInfo("Asia/Seoul")
_UTC = timezone.utc

# travel block 판별 태그(description). ADR-028 ①: 필터 키는 kind(`type:travel_block`)이며
# provenance(`created_by:...`)만으로는 제외하지 않는다 — 일반 등록분(우리 생성 user event)이
# review에서 걸러지지 않게. 서브캘린더 calendar_id가 1차, 이 태그가 보조(sync는 calendar_id로 조회).
_TRAVEL_BLOCK_TAG = "type:travel_block"
_PROVENANCE_TAG = "created_by:eonjenaga-mcp"
# 전용 travel block 서브캘린더 이름(사용자 캘린더 앱 노출용). 서비스명 가칭 — 확정 시 일괄 치환.
TRAVEL_CALENDAR_NAME = "언제나가 이동"

_MODE_EMOJI = {"subway": "🚇", "bus": "🚌", "mixed": "🚇🚌"}


def _mode_emoji(mode) -> str:
    """RouteMode → 수단 이모지(memo 경로 줄). 미상/None은 범용 🧭."""
    return _MODE_EMOJI.get(getattr(mode, "value", mode), "🧭")


class CalendarNotLinkedError(RuntimeError):
    """쓰기 요청 시 인증 사용자/저장 토큰이 없거나 갱신에 실패했을 때(읽기와 달리 강등 대신 명시 실패).

    도구 레이어(D3/D4)가 잡아 "캘린더 연결이 필요합니다" 안내로 변환한다 — 읽기는 graceful []
    강등이지만, 쓰기는 사용자 의도된 부작용이라 조용히 삼키지 않는다.
    """


class _OAuthRefresher(Protocol):
    """카카오 토큰 갱신 포트(KakaoOAuthClient.refresh 부분집합) — 만료 시 access 재발급용."""

    async def refresh(self, refresh_token: str): ...


class _CalendarClient(Protocol):
    """톡캘린더 transport 포트(KakaoTalkCalendarClient 부분집합 — 읽기+쓰기)."""

    async def fetch_events(
        self, access_token: str, *, start: datetime, end: datetime, calendar_id: str | None = None
    ) -> list[CalendarEvent]: ...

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
    ) -> str: ...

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
    ) -> str: ...

    async def delete_event(self, access_token: str, event_id: str) -> None: ...

    async def create_calendar(
        self, access_token: str, *, name: str, color: str | None = None, reminder: int | None = None
    ) -> str: ...

    async def list_calendars(self, access_token: str) -> list[CalendarSummary]: ...

    async def delete_calendar(self, access_token: str, calendar_id: str) -> None: ...


def _now_utc() -> datetime:
    return datetime.now(_UTC)


class KakaoTalkCalendarSource:
    """톡캘린더 이벤트를 ScheduleEvent로 공급하는 CalendarSource(호출 시점 사용자 해석)."""

    def __init__(
        self,
        *,
        client: _CalendarClient,
        store: UserStore,
        oauth: _OAuthRefresher,
        clock: Callable[[], datetime] = _now_utc,
        expiry_skew_seconds: int = 60,
        update_in_place: bool = False,
    ) -> None:
        self._client = client
        self._store = store
        self._oauth = oauth
        self._clock = clock
        self._skew = expiry_skew_seconds
        # sig 변경 블록 갱신을 update-in-place(event_id·reminders 보존)로 할지. D6 라이브 실측
        # PASS(update round-trip)로 프로덕션(create_auth_wiring)에서 on. 실패 시 delete+create 폴백.
        self._update_in_place = update_in_place

    async def fetch_events(self, day: date | None = None) -> list[ScheduleEvent]:
        """[오늘 or day] 창의 톡캘린더 이벤트를 ScheduleEvent[]로. 실패는 전부 []로 강등한다."""
        access = await self._resolve_access()
        if access is None:  # 무 auth·무토큰·refresh 실패 — 읽기는 graceful [] 강등(ADR-025 ⓔ)
            return []
        start, end = self._window(day)
        try:
            events = await self._client.fetch_events(access, start=start, end=end)
        except KakaoTalkCalendarError:  # 권한 없음·무효 토큰 등 → best-effort 강등(ADR-025 ⓔ)
            return []
        return [self._to_schedule_event(e) for e in events if self._keep(e)]

    async def create_event(
        self,
        *,
        title: str,
        start: datetime,
        end: datetime,
        location: EventLocation | None = None,
        reminders: list[int] | None = None,
        description: str | None = None,
        is_travel: bool = False,
    ) -> str:
        """일반 user event를 **기본 캘린더**에 생성한다(등록 창구 핵심 진입점, ADR-028 ②).

        기본(is_travel=False)은 머신 태그를 심지 않는다 — kapi가 우리 생성분을 풀 필드로 주므로
        provenance 태그 불요이고, 태그가 있으면 review 필터가 되레 걸러낸다. is_travel=True면
        `type:travel_block` kind 태그를 description에 심어 review가 이 이동 일정을 제외하게 한다
        ("이동의 이동" 방지, ADR-028 ①). place 지오코딩은 상위(TripService)의 몫이라 여기엔 이미
        해소된 EventLocation(name-only ② 포함)이 들어온다. event_id를 돌려준다.
        """
        access = await self._require_access()
        if is_travel:
            description = _with_travel_tag(description)
        return await self._client.create_event(
            access, title=title, start=start, end=end, location=location,
            reminders=reminders, description=description,
        )

    async def upsert_travel_blocks(
        self, day: date | None, blocks: list[TravelBlockDraft]
    ) -> TravelSyncResult:
        """계산된 이동 블록을 **전용 서브캘린더**에 멱등 upsert한다(ADR-028 ④, delete+create 보장).

        기존 travel block을 target 키로 색인 → sig 동일=skip / 다름=delete+create / 신규=create.
        계획에 없는 잔존 블록은 삭제(정리). 사용자 명시 요청 후에만 호출된다(도구 레이어 게이트).
        """
        access = await self._require_access()
        calendar_id = await self._travel_calendar_id(access)
        start, end = self._window(day)
        # 조회 창을 blocks 실제 [depart, arrive]까지 넓힌다: day 창(또는 오늘) 밖의 블록(events가
        # 다른 날짜·자정 넘김 depart)도 index에 잡혀 멱등이 유지된다(안 넓히면 매 호출 재create).
        # 잔존 정리 scope는 아래 [min depart, max arrive] 그대로라 창 확장이 오삭제를 부르지 않는다.
        if blocks:
            start = min(start, min(b.depart for b in blocks))
            end = max(end, max(b.arrive for b in blocks))
        existing = await self._client.fetch_events(
            access, start=start, end=end, calendar_id=calendar_id
        )
        index = _index_travel_blocks(existing)  # {target_key: (event_id, sig, start)}
        result = TravelSyncResult()
        seen: set[str] = set()
        for block in blocks:
            key = _target_key(block)
            sig = _content_sig(block)
            seen.add(key)
            prior = index.get(key)
            if prior is not None and prior[1] == sig:  # 내용 동일 → write 0(알림 보존)
                result.skipped += 1
                continue
            if prior is not None:  # sig 변경 → 갱신(update-in-place 우선, 실패 시 delete+create 폴백)
                result.updated += 1
                await self._replace_block(access, prior[0], block, key, sig, calendar_id)
            else:  # 신규
                result.created += 1
                await self._create_block(access, block, key, sig, calendar_id)
        # 잔존 정리는 **이번 sync가 커버하는 시간 범위 내로 한정**한다(ADR-028 ④): 부분 리뷰(하루 중
        # 일부만 sync)에서 범위 밖 블록을 지우지 않기 위해, 이번에 만든 블록들의 [최소 출발, 최대 도착]
        # 범위 안에 있으면서 이번 계획에 없는(seen 아님) 블록만 삭제한다. 블록이 없으면 범위가 없어
        # 아무것도 지우지 않는다(빈 계획=삭제 안 함, 안전).
        if blocks:
            scope_start = min(b.depart for b in blocks)
            scope_end = max(b.arrive for b in blocks)
            for key, (event_id, _sig, block_start) in index.items():
                if key not in seen and scope_start <= block_start <= scope_end:
                    await self._client.delete_event(access, event_id)
                    result.deleted += 1
        return result

    async def _create_block(
        self, access: str, block: TravelBlockDraft, key: str, sig: str, calendar_id: str
    ) -> None:
        """travel block 1건 생성(전용 서브캘린더). 신규·delete+create 폴백 공용 경로."""
        await self._client.create_event(
            access,
            title=block.title,
            start=block.depart,
            end=block.arrive,
            calendar_id=calendar_id,
            location=_to_location(block.place),
            description=_travel_description(key, sig, block.route_summary, block.mode),
            reminders=list(block.reminders) if block.reminders else None,
        )

    async def _replace_block(
        self,
        access: str,
        prior_id: str,
        block: TravelBlockDraft,
        key: str,
        sig: str,
        calendar_id: str,
    ) -> None:
        """sig 변경 블록 갱신. update-in-place(플래그 on) 우선 — event_id·reminders 보존(D6 실측).

        update가 kapi 도메인 에러(KakaoTalkCalendarError — event 없음·host 불일치 등 4xx)면
        검증된 delete+create로 폴백한다(일시/프로그래밍 예외는 전파 — 무차별 catch 금지, ADR-028 ④).
        플래그 off면 곧장 delete+create(기존 보장 경로).
        """
        if self._update_in_place:
            try:
                await self._client.update_event(
                    access,
                    event_id=prior_id,
                    title=block.title,
                    start=block.depart,
                    end=block.arrive,
                    calendar_id=calendar_id,
                    location=_to_location(block.place),
                    description=_travel_description(key, sig, block.route_summary, block.mode),
                    reminders=list(block.reminders) if block.reminders else None,
                )
                return  # in-place 갱신 성공 → create 안 함(event_id 유지)
            except KakaoTalkCalendarError:
                await self._delete_tolerant(access, prior_id)  # 이미-삭제 관용 후 재생성
        else:
            await self._client.delete_event(access, prior_id)
        await self._create_block(access, block, key, sig, calendar_id)

    async def _delete_tolerant(self, access: str, event_id: str) -> None:
        """폴백용 delete — 이미 없는 이벤트(4xx)는 관용한다(create로 재생성하면 되므로)."""
        try:
            await self._client.delete_event(access, event_id)
        except KakaoTalkCalendarError:
            pass

    async def _travel_calendar_id(self, access: str) -> str:
        """전용 travel block 서브캘린더 get-or-create(이름 매칭, ADR-028 ①). 없으면 생성."""
        for cal in await self._client.list_calendars(access):
            if cal.name == TRAVEL_CALENDAR_NAME:
                return cal.id
        return await self._client.create_calendar(access, name=TRAVEL_CALENDAR_NAME)

    async def _resolve_access(self) -> str | None:
        """인증 사용자 해석 → 저장 토큰 조회 → 유효 access(만료 시 refresh). 실패는 None."""
        subject = self._subject()
        if subject is None:  # 무 auth(익명 세션) — 사용자 해석 불가
            return None
        tokens = await self._store.get_kakao_tokens(subject)
        if tokens is None:  # 링크됐으나 저장 토큰 없음
            return None
        return await self._valid_access_token(subject, tokens)

    async def _require_access(self) -> str:
        """쓰기용 — 유효 access를 강제한다. 없으면 CalendarNotLinkedError(읽기 []강등과 대비)."""
        access = await self._resolve_access()
        if access is None:
            raise CalendarNotLinkedError("calendar not linked or token unavailable")
        return access

    def _subject(self) -> str | None:
        """호출 시점 인증 사용자(카카오 회원번호). 무 auth면 None(ADR-026 ⓒ seam)."""
        token = get_access_token()
        return token.subject if token else None

    async def _valid_access_token(self, subject: str, tokens: KakaoTokens) -> str | None:
        """유효한 카카오 access token을 돌려준다. 만료(±skew)면 refresh·재저장, 실패면 None.

        회수 테이블이 없는 우리 구조에서 카카오 refresh 실패는 계정 무효(unlink·revoke)를 뜻한다
        (provider.exchange_refresh_token 불변식 B와 동일) → 조용히 [] 강등의 신호다.
        """
        if not self._is_expired(tokens.access_expires_at):
            return tokens.access_token
        try:
            refreshed = await self._oauth.refresh(tokens.refresh_token)
        except KakaoOAuthError:
            return None
        now = self._clock()
        renewed = KakaoTokens(
            access_token=refreshed.access_token,
            refresh_token=refreshed.refresh_token or tokens.refresh_token,  # 미재발급 시 유지
            access_expires_at=now + timedelta(seconds=refreshed.expires_in),
            scopes=tuple(refreshed.scope.split()) if refreshed.scope else tokens.scopes,
            updated_at=now,
        )
        await self._store.save_kakao_tokens(subject, renewed)
        return renewed.access_token

    def _is_expired(self, expires_at: datetime | None) -> bool:
        if expires_at is None:  # 만료시각 미상이면 안전하게 갱신
            return True
        if expires_at.tzinfo is None:
            expires_at = expires_at.replace(tzinfo=_UTC)
        return expires_at <= self._clock() + timedelta(seconds=self._skew)

    def _window(self, day: date | None) -> tuple[datetime, datetime]:
        """조회 창(naive KST). day 없으면 KST 오늘, 있으면 그 날짜의 [00:00, 다음날 00:00)."""
        d = day or self._clock().astimezone(KST).date()
        start = datetime(d.year, d.month, d.day)
        return start, start + timedelta(days=1)

    def _keep(self, event: CalendarEvent) -> bool:
        """이동 계산 대상만 남긴다: travel block·all_day·시각 없는 이벤트 제외."""
        if event.start is None:  # 시각 없는 이벤트는 스케줄링 불가
            return False
        if event.all_day:  # 종일 일정은 이동 대상 아님(도착 시각 없음)
            return False
        if _TRAVEL_BLOCK_TAG in (event.description or ""):  # 되먹임 방지(kind 태그 기준, ADR-028 ①)
            return False  # created_by만으론 제외하지 않는다 — 일반 등록분은 review에 노출
        return True

    def _to_schedule_event(self, event: CalendarEvent) -> ScheduleEvent:
        """CalendarEvent → ScheduleEvent. place=location name/address(좌표 아님 — 지오코딩 경유)."""
        return ScheduleEvent(
            title=event.title,
            place=event.location_name or event.location_address,
            start=event.start,
            end=event.end,
        )


def _norm_iso(dt: datetime) -> str:
    """datetime → 정규화된 naive KST isoformat(결정론적 해시 입력용, ADR-028 ④ 조건).

    tz-aware면 KST로 변환 후 tz 제거, naive면 이미 KST 규약이라 그대로. 같은 순간은 같은 문자열.
    """
    if dt.tzinfo is not None:
        dt = dt.astimezone(KST).replace(tzinfo=None)
    return dt.isoformat()


def _target_key(block: TravelBlockDraft) -> str:
    """이동이 향하는 대상 일정 identity(멱등 키). 우리 등록분=evt:<id>, manual=man:<hash>.

    manual 해시는 (제목 | 정규화 start_iso)로 결정론(tz·형식 무관 — _norm_iso 고정).
    """
    if block.target_event_id:
        return f"evt:{block.target_event_id}"
    start = _norm_iso(block.target_start) if block.target_start else ""
    digest = hashlib.sha256(f"{block.target_title or ''}|{start}".encode()).hexdigest()
    return f"man:{digest[:10]}"


def _content_sig(block: TravelBlockDraft) -> str:
    """내용 서명(skip vs 교체 판정). depart·arrive·route_summary가 같으면 같은 sig."""
    raw = f"{_norm_iso(block.depart)}|{_norm_iso(block.arrive)}|{block.route_summary}"
    return hashlib.sha256(raw.encode()).hexdigest()[:10]


def _travel_description(
    target_key: str, sig: str, route_summary: str | None = None, mode=None
) -> str:
    """travel block description — 사람용 경로(이모지) + 머신 태그 블록(ADR-028 태그 스키마).

    경로 줄은 상세 화면 가독성용(알림 팝업엔 미노출 — 실측). target·sig 머신 태그는 review 필터·멱등의
    단일 소스이며, _parse_target_sig가 target:/sig: 줄만 읽으므로 경로 줄은 파싱에 무해하다.
    """
    tag = "\n".join([_TRAVEL_BLOCK_TAG, _PROVENANCE_TAG, f"target:{target_key}", f"sig:{sig}"])
    if route_summary:
        return f"{_mode_emoji(mode)} {route_summary}\n\n{tag}"
    return tag


def _with_travel_tag(description: str | None) -> str:
    """create_calendar_event(kind=travel)용 — 사람용 메모(있으면) + kind 태그(review 제외 키).

    sync의 `_travel_description`과 달리 target/sig 멱등 태그는 없다(create 이동 일정은 upsert
    관리 밖이라 불요). `_keep`이 이 `type:travel_block` 태그로 review 타임라인에서 제외한다
    ("이동의 이동" 방지, ADR-028 ①). 경로 줄은 태그 위에 두어 상세 화면 가독성을 지킨다.
    """
    if description and description.strip():
        return f"{description}\n\n{_TRAVEL_BLOCK_TAG}"
    return _TRAVEL_BLOCK_TAG


def _index_travel_blocks(
    events: list[CalendarEvent],
) -> dict[str, tuple[str, str | None, datetime]]:
    """기존 travel block을 {target_key: (event_id, sig, start)}로 색인(멱등·범위한정 잔존정리용)."""
    index: dict[str, tuple[str, str | None, datetime]] = {}
    for event in events:
        desc = event.description or ""
        if _TRAVEL_BLOCK_TAG not in desc:
            continue
        tags = _parse_target_sig(desc)
        target = tags.get("target")
        if target and event.start is not None:
            index[target] = (event.id, tags.get("sig"), event.start)
    return index


def _parse_target_sig(description: str) -> dict[str, str]:
    """description에서 `target:`·`sig:` 값을 추출(다른 태그 줄은 무시)."""
    tags: dict[str, str] = {}
    for line in description.splitlines():
        line = line.strip()
        for key in ("target", "sig"):
            prefix = f"{key}:"
            if line.startswith(prefix):
                tags[key] = line[len(prefix):].strip()
    return tags


def _to_location(place: PlaceRef | None) -> EventLocation | None:
    """PlaceRef(x=경도·y=위도) → 쓰기용 EventLocation. travel block 목적지 좌표는 이미 해소됨."""
    if place is None:
        return None
    return EventLocation(
        name=place.name, address=place.address, latitude=place.y, longitude=place.x
    )
