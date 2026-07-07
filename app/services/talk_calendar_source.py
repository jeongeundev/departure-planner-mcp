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

from datetime import date, datetime, timedelta, timezone
from typing import Callable, Protocol
from zoneinfo import ZoneInfo

from mcp.server.auth.middleware.auth_context import get_access_token

from app.models import ScheduleEvent
from app.services.kakao_oauth_client import KakaoOAuthError
from app.services.talk_calendar_client import CalendarEvent, KakaoTalkCalendarError
from app.store import KakaoTokens, UserStore

KST = ZoneInfo("Asia/Seoul")
_UTC = timezone.utc

# C2 임시 travel block 태그(description). 최종 식별은 서브캘린더 calendar_id(Phase D, ADR-025 ⓓ).
_TRAVEL_BLOCK_MARKERS = ("type:travel_block", "created_by:eonjenaga-mcp")


class _OAuthRefresher(Protocol):
    """카카오 토큰 갱신 포트(KakaoOAuthClient.refresh 부분집합) — 만료 시 access 재발급용."""

    async def refresh(self, refresh_token: str): ...


class _CalendarClient(Protocol):
    """이벤트 조회 포트(KakaoTalkCalendarClient.fetch_events)."""

    async def fetch_events(
        self, access_token: str, *, start: datetime, end: datetime, calendar_id: str | None = None
    ) -> list[CalendarEvent]: ...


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
    ) -> None:
        self._client = client
        self._store = store
        self._oauth = oauth
        self._clock = clock
        self._skew = expiry_skew_seconds

    async def fetch_events(self, day: date | None = None) -> list[ScheduleEvent]:
        """[오늘 or day] 창의 톡캘린더 이벤트를 ScheduleEvent[]로. 실패는 전부 []로 강등한다."""
        subject = self._subject()
        if subject is None:  # 무 auth(익명 세션) — 사용자 해석 불가
            return []
        tokens = await self._store.get_kakao_tokens(subject)
        if tokens is None:  # 링크됐으나 저장 토큰 없음
            return []
        access = await self._valid_access_token(subject, tokens)
        if access is None:  # refresh 실패(unlink·revoke) — 유효 토큰 확보 불가
            return []
        start, end = self._window(day)
        try:
            events = await self._client.fetch_events(access, start=start, end=end)
        except KakaoTalkCalendarError:  # 권한 없음·무효 토큰 등 → best-effort 강등(ADR-025 ⓔ)
            return []
        return [self._to_schedule_event(e) for e in events if self._keep(e)]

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
        desc = event.description or ""
        if any(marker in desc for marker in _TRAVEL_BLOCK_MARKERS):  # 되먹임 방지(C2 임시 태그)
            return False
        return True

    def _to_schedule_event(self, event: CalendarEvent) -> ScheduleEvent:
        """CalendarEvent → ScheduleEvent. place=location name/address(좌표 아님 — 지오코딩 경유)."""
        return ScheduleEvent(
            title=event.title,
            place=event.location_name or event.location_address,
            start=event.start,
            end=event.end,
        )
