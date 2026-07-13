"""언제나가(Eonjenaga) 도메인/응답 모델 (Pydantic v2).

도구 응답 타입. **모든 최종 응답에 `disclaimer`**(시간표 기반 참고치임을 항상 명시).
경로 응답엔 ODsay 출처 표기(ToS 의무). 좌표 규약: `x`=경도, `y`=위도(ADR-006).
날씨는 안내용 정보지 추천 출발시각 가산이 아니다(ADR-007).
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from enum import Enum
from typing import Annotated

from pydantic import BaseModel, Field, PlainSerializer, WithJsonSchema

DISCLAIMER = "시간표 기반 참고치이며 실시간 교통·연착·막차에 따라 다를 수 있으니 여유를 두세요."
ROUTE_DISCLAIMER = DISCLAIMER + " 경로 정보 powered by ODsay."
ODSAY_ATTRIBUTION = "powered by ODsay"  # ODsay ToS 출처 표기 의무 — display 블록 푸터용.
# 막차 역산 전용 — 공휴일 미반영(요일 기준)·지하철 전용 지원을 상시 고지(ADR-034, 단정 금지).
# 버스는 정류장별 통과 시각 데이터가 없어 막차를 계산하지 않는다(unsupported) — 근거 없는 근사 금지.
LAST_TRAIN_DISCLAIMER = (
    "막차 시각은 시간표 기반이며 공휴일은 반영되지 않습니다(평일·토·일 기준). "
    "지하철 전용 경로만 지원하며, 버스가 포함된 경로는 막차 시한을 제공하지 않습니다. "
    "경로 정보 powered by ODsay."
)

_KST_TZ = timezone(timedelta(hours=9))


def _serialize_kst(dt: datetime) -> str:
    """응답 datetime → KST(+09:00) 오프셋을 붙인 RFC 3339 문자열. 내부는 naive KST(엔진 규약)."""
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=_KST_TZ)
    return dt.isoformat()


# 내부 계산은 naive KST지만 JSON 응답의 datetime엔 오프셋이 필수다(RFC 3339 date-time — MCP
# outputSchema의 format 검증). 오프셋이 없으면 엄격한 클라이언트가 -32602로 응답을 거부한다.
# 직렬화 경계에서만 KST 오프셋을 부여하고, 입력 파싱(naive 허용)은 건드리지 않는다.
KstDateTime = Annotated[
    datetime,
    PlainSerializer(_serialize_kst, return_type=str, when_used="json"),
    WithJsonSchema({"type": "string", "format": "date-time"}),
]


class RouteMode(str, Enum):
    """경로 수단 라벨 — LLM이 사용자 선호("버스만")와 매칭."""

    SUBWAY = "subway"
    BUS = "bus"
    MIXED = "mixed"


class PlaceRef(BaseModel):
    """좌표로 특정된 장소. x=경도, y=위도."""

    name: str
    x: float  # 경도(longitude)
    y: float  # 위도(latitude)
    address: str | None = None
    category: str | None = None  # 카카오 category_group_code (역=SW8). 장소 해소 타입필터용(ADR-009)


class PlaceResult(BaseModel):
    """search_place 응답. 정규화 exact 유일일 때만 resolved, 아니면 candidates로 되묻기."""

    query: str
    resolved: PlaceRef | None = None
    candidates: list[PlaceRef] = Field(default_factory=list)
    disclaimer: str = DISCLAIMER


# weather=None의 사유를 응답상 구분해 호스트 LLM이 재시도/안내를 판단하게 한다(ADR-010/011).
class WeatherStatus(str, Enum):
    """Why weather is None: distinguishes 'no forecast exists' (out of horizon) from a
    transient lookup failure (retryable), so the host can decide whether to retry or explain."""

    AVAILABLE = "available"  # 예보 슬롯 있음(weather 값 존재)
    OUT_OF_HORIZON = "out_of_horizon"  # 예보 지평 밖·슬롯 없음(확실히 없음, 날조 금지)
    UNAVAILABLE = "unavailable"  # 일시 조회 실패(timeout·API 오류·예산 초과 — 재시도 가능)
    UNREMARKABLE = "unremarkable"  # 조회 성공했으나 특이사항 없어 생략(ADR-016, plan_departure 한정)


# 안내용 — 추천 출발시각에 가산하지 않는다(ADR-007).
class WeatherInfo(BaseModel):
    """One short-term forecast slot (informational)."""

    fcst_time: str  # YYYYMMDD HHMM (예보 슬롯)
    precip_prob: int | None = None  # POP %
    precip_type: int | None = None  # PTY: 0없음·1비·2비눈·3눈·4소나기
    sky: int | None = None  # SKY: 1맑음·3구름많음·4흐림
    temp: float | None = None  # TMP °C
    source: str = "기상청 단기예보"


class WeatherResult(BaseModel):
    """get_weather 응답. 예보 지평 밖이면 weather=None(확인 불가)."""

    place: PlaceRef | None = None
    candidates: list[PlaceRef] = Field(default_factory=list)
    weather: WeatherInfo | None = None
    # weather=None의 사유. 조회 자체를 안 한 경우(장소 미특정)만 None.
    weather_status: WeatherStatus | None = None
    # 호스트 LLM이 거의 그대로 인용할 비서 문장(ADR-017). weather 있을 때만 채움, 없으면 None.
    briefing: str | None = None
    disclaimer: str = DISCLAIMER


class FirstLegRealtime(BaseModel):
    """첫 승차 지하철 leg의 실시간 다음 열차(서울, ADR-035). estimated_arrival(시간표)과 별개 오버레이.

    ⚠️ 이 값은 실시간이라 호출마다 달라진다(멱등 아님) — data_time에 조회 기준 시각을 보존한다.
    원시 도착 나열이 아니라 '지금 나갈지' 출발 타이밍 판단(guidance)에 쓰라고 싣는다. 서울 지하철
    첫 leg가 임박(depart≈now)일 때만 채워지며, 비서울·미매핑·API 실패면 None(배차평균으로 degrade).
    """

    boarding: str  # 승차역
    line: str  # 노선 라벨(예: "수도권 2호선")
    toward: str | None = None  # 우리 방향 방면역
    next_wait_minutes: int | None = None  # 다음 열차까지(분, 보수적 올림)
    next_message: str | None = None  # 실시간 표시 메시지(arvlMsg2)
    following_wait_minutes: int | None = None  # 그다음 열차까지(놓쳤을 때 추가 대기)
    data_time: str | None = None  # recptnDt 데이터 생성 시각(실시간 시각 보존)
    guidance: str | None = None  # 출발 타이밍 조언 문구
    source: str = "서울 실시간 지하철 도착"


class RouteOption(BaseModel):
    """경로 후보 1개 + 역산 결과. buffer_breakdown으로 모든 여유 분(分)을 설명."""

    mode: RouteMode
    total_time_min: int
    walk_min: int
    transfer_count: int
    recommended_departure: KstDateTime | None = None
    estimated_arrival: KstDateTime | None = None  # 정방향(estimate_arrival) 예상 도착시각
    buffer_min: int = 0
    buffer_breakdown: dict[str, int] = Field(default_factory=dict)
    payment: int | None = None
    first_station: str | None = None
    last_station: str | None = None
    path_summary: str | None = None  # 승하차역·노선 요약 "신정 -[수도권 2호선]- 신도림"(ADR-016)
    labels: list[str] = Field(default_factory=list)  # 큐레이션 라벨 fastest/fewest_transfers/least_walking
    timing_summary: str | None = None  # 역산 한 줄 "21:00 도착 - 이동 19분 - 여유 5분 = 20:36 출발"
    feasible: bool = True
    note: str | None = None  # 심야·저빈도 경고 등
    # 대중교통 leg별 배차간격(분, ODsay intervalTime 유래) — 조언 근거용(버퍼 계산엔 미사용).
    transit_intervals: tuple[int, ...] = ()
    # 첫 승차 지하철 leg의 실시간 다음 열차(서울·임박 시만, ADR-035). 없으면 배차평균 기준(degrade).
    first_leg_realtime: FirstLegRealtime | None = None


class ArrivalPlan(BaseModel):
    """estimate_arrival 응답. '지금(또는 T시) 출발하면 몇 시 도착?' — 역산의 반대 방향.

    recommended = 가장 이르게 도착하는 경로. depart_at 미지정이면 now 기준. 좌표 특정 못 한
    장소는 unresolved(임의 선택 금지). 날씨는 조회하지 않는다(핵심 아님·p99 보호 — get_weather에
    위임, ADR-034). weather/weather_status는 항상 None으로 유지(하위호환 필드).
    """

    depart_at: KstDateTime
    origin: PlaceRef | None = None
    destination: PlaceRef | None = None
    recommended: RouteOption | None = None
    alternatives: list[RouteOption] = Field(default_factory=list)
    weather: WeatherInfo | None = None  # 항상 None(자동 날씨 미조회, ADR-034)
    weather_status: WeatherStatus | None = None  # 항상 None
    briefing: str | None = None
    # ok | rate_limited(외부 API 호출 제한, ADR-034).
    status: str = "ok"
    unresolved: list[str] = Field(default_factory=list)
    disclaimer: str = ROUTE_DISCLAIMER


class LegConstraintInfo(BaseModel):
    """막차 역산 구간별 내역 — 어느 구간이 병목인지 설명한다(모든 분은 추적 가능)."""

    leg_label: str
    boarding_point: str | None = None
    last_time: KstDateTime | None = None  # 이 구간 승차 지점의 막차 시각(분 내림)
    cumulative_min: int = 0  # 출발지→승차지점 누적 소요
    latest_departure: KstDateTime | None = None  # 막차 − 누적(이 구간 기준 최종 출발, 분 내림)
    slack_min: int | None = None  # 직전 구간 도착→이 열차까지 환승 여유(분). 최소가 병목(ADR-035)
    source: str | None = None  # 막차 시각 출처 API
    is_bottleneck: bool = False


class LastDeparturePlan(BaseModel):
    """plan_last_departure 응답. 막차 안 끊기고 가려면 언제까지 출발? — min-제약 역산.

    두 축 분리(ADR-034): 계산 해소 여부(resolution_status)와 현재 출발 가능 여부
    (departure_status·can_depart_now)를 나눈다.
    resolution_status: resolved(지하철 전용·subwayPathSchedule 단일콜로 해소) |
    unresolved(지하철인데 시간표 미해소 → depart_deadline=None, 단정 금지) |
    unsupported(버스 포함 — 정류장별 막차 데이터 없음) | no_route(경로 없음) |
    unresolved_places(좌표 특정 실패) | rate_limited(외부 API 호출 제한).
    departure_status: available(시한 안 지남) | already_missed(시한 지남). 시한 없으면 None.
    can_depart_now: 지금 나가도 막차를 탈 수 있는가. 시한 없으면 None.
    """

    resolution_status: str = "resolved"
    departure_status: str | None = None  # available | already_missed(시한 있을 때만)
    can_depart_now: bool | None = None  # 시한 미확정(unresolved/unsupported 등)이면 None
    origin: PlaceRef | None = None
    destination: PlaceRef | None = None
    depart_deadline: KstDateTime | None = None  # 최종 출발 시한(분 내림, 미해소면 None)
    route: RouteOption | None = None
    constraints: list[LegConstraintInfo] = Field(default_factory=list)
    bottleneck: str | None = None  # 가장 빡빡한 구간 라벨
    buffer_min: int = 0
    buffer_breakdown: dict[str, int] = Field(default_factory=dict)
    day_type: str | None = None  # weekday | saturday | sunday(공휴일 미반영)
    briefing: str | None = None
    message: str | None = None
    unresolved: list[str] = Field(default_factory=list)  # 좌표 특정 못 한 장소 query
    candidates: dict[str, list[PlaceRef]] = Field(default_factory=dict)
    disclaimer: str = LAST_TRAIN_DISCLAIMER


class DeparturePlan(BaseModel):
    """plan_departure 응답. recommended(최소시간) + 큐레이션 대안 + 날씨 안내."""

    arrive_by: KstDateTime
    origin: PlaceRef | None = None
    destination: PlaceRef | None = None
    recommended: RouteOption | None = None
    alternatives: list[RouteOption] = Field(default_factory=list)
    weather: WeatherInfo | None = None
    # 도착지 날씨=None의 사유. 조회 자체를 안 한 경우(장소 미특정)만 None.
    weather_status: WeatherStatus | None = None
    # 호스트 LLM이 거의 그대로 인용할 비서 문장(ADR-017). recommended 있을 때만 채움.
    briefing: str | None = None
    # ok | rate_limited(외부 API 호출 제한으로 경로를 못 구함 — 근거 없이 완성하지 않음, ADR-034).
    status: str = "ok"
    unresolved: list[str] = Field(default_factory=list)  # 좌표 특정 못 한 장소 query
    disclaimer: str = ROUTE_DISCLAIMER


# 호스트가 캘린더/대화에서 추출한 일정 1건(입력). 이벤트 소스(익명·호스트 캘린더·서버 OAuth)는
# 이 형태로 통일 — 엔진은 소스를 모른다(ADR-012). ⚠️ docstring은 inputSchema description으로
# 공개 노출된다 — 내부 참조·구현 노트 금지(그런 내용은 이 주석에).
class ScheduleEvent(BaseModel):
    """One schedule event: title, place (station/place name or address; omit for a
    placeless time block), start and optional end (KST)."""

    title: str | None = None
    place: str | None = None
    start: datetime
    end: datetime | None = None


class ItineraryItem(BaseModel):
    """타임라인 1칸 — 일정 + 직전 위치에서의 이동·추천 출발."""

    title: str | None = None
    place: PlaceRef | None = None  # 해소된 좌표(None=장소 없음/특정 실패)
    arrive_by: KstDateTime
    depart_from_prev_at: KstDateTime | None = None  # 직전 위치 추천 출발시각(구간 없으면 None)
    leg: RouteOption | None = None  # 직전 위치→이 일정 이동 경로
    feasible: bool = True
    note: str | None = None  # 과거·일정 겹침 경고


class TimelineKind(str, Enum):
    """TimelineItem 종류 — 일정(약속) vs 이동(구간)."""

    SCHEDULE = "schedule"
    TRAVEL = "travel"


# ItineraryItem이 '일정+직전 이동'을 한 칸에 묶는 반면, 이 평면 표현은 이동·일정을 시간순으로
# 펼친다(ADR-025 ⓕ). display 렌더러 존속 — 대체가 아닌 추가 데이터 계층.
class TimelineItem(BaseModel):
    """One row of a schedule timeline — either a schedule (appointment) or a travel leg,
    merged in time order, so it can be consumed without parsing display strings."""

    kind: TimelineKind
    start: KstDateTime  # travel=출발시각 / schedule=일정 시작(도착 목표)
    end: KstDateTime | None = None  # travel=도착시각 / schedule=일정 종료(있으면)
    title: str | None = None  # schedule 제목(없으면 None). travel은 origin·place로 표현
    origin: PlaceRef | None = None  # travel 출발지 (schedule=None)
    place: PlaceRef | None = None  # travel 도착지 / schedule 장소
    leg: RouteOption | None = None  # travel 경로 상세(mode·시간·여유·note). schedule=None
    feasible: bool = True  # travel: 제때 출발 가능 여부
    note: str | None = None  # 과거·겹침·경로 경고


# plan_route_schedule 입력 1건 — place는 서버가 지오코딩·단일특정하고, stay_minutes 가정은
# 응답 briefing/display에 공개한다(ADR-030 ⓕ). ⚠️ docstring은 inputSchema description으로
# 공개 노출된다 — 내부 참조·구현 노트 금지(그런 내용은 이 주석에).
class RouteVisit(BaseModel):
    """A place to visit: place is a name or address; stay_minutes defaults to 60."""

    place: str
    stay_minutes: int = Field(default=60, ge=1)


class RouteAlternative(BaseModel):
    """검토했으나 채택되지 않은 방문 순서 후보(추천 근거 비교용)."""

    visit_order: list[str] = Field(default_factory=list)
    total_travel_min: int | None = None  # 모든 구간 실측 시 합, 미상 leg 있으면 None
    # 추천 순서와 총 이동시간이 같은 동률 후보 표시 — 근거 없는 우열을 만들지 않기 위함(ADR-034).
    equivalent: bool = False


class RoutePlan(BaseModel):
    """plan_route_schedule response — a low-travel visit order plus a timeline (read-only).

    status: ok | need_places (fewer than 2 places) | too_many_places (more than 6) |
    unresolved (a place could not be pinned down — asks again instead of a partial plan) |
    rate_limited (routing API call limit — no partial plan is fabricated).
    The server does not touch any calendar; it only recommends a visit order.
    """

    status: str = "ok"
    visit_order: list[str] = Field(default_factory=list)  # 확정 방문 순서(사용자 입력 이름)
    timeline: list[TimelineItem] = Field(default_factory=list)  # 방문(schedule)·이동(travel) 시간순
    total_travel_min: int | None = None  # 확정 순서의 이동 합(버퍼 제외) — 비교 지표
    feasible: bool = True
    rationale: str | None = None  # 왜 이 순서인지(검토 후보 대비 총 이동 차이)
    alternatives: list[RouteAlternative] = Field(default_factory=list)
    depart_at: KstDateTime | None = None
    unresolved: list[str] = Field(default_factory=list)  # 좌표 특정 못 한 장소 query
    candidates: dict[str, list[PlaceRef]] = Field(default_factory=dict)  # 실패 장소별 후보(되묻기)
    message: str | None = None
    briefing: str | None = None
    display: str | None = None
    disclaimer: str = ROUTE_DISCLAIMER


class Itinerary(BaseModel):
    """review_schedule 응답. status=need_events면 호스트가 일정을 채워 재호출."""

    items: list[ItineraryItem] = Field(default_factory=list)
    # 이동·일정을 시간순으로 펼친 평면 표현(ADR-025 ⓕ). items 파생 뷰 — display 렌더러는 존속.
    timeline: list[TimelineItem] = Field(default_factory=list)
    unresolved: list[str] = Field(default_factory=list)
    status: str = "ok"  # ok | need_events
    message: str | None = None
    # 호스트 LLM이 거의 그대로 인용할 비서 문장(ADR-017). 이동 구간 있을 때만, need_events면 None.
    briefing: str | None = None
    # 호스트가 그대로 출력할 완제품 브리핑 블록(마크다운, ADR-019). need_events면 None.
    display: str | None = None
    disclaimer: str = ROUTE_DISCLAIMER


class AvailableSlot(BaseModel):
    """약속을 끼울 수 있는 시간대(새 장소에 머물 수 있는 창)."""

    start: KstDateTime
    end: KstDateTime


class SlotResult(BaseModel):
    """find_available_slot 응답. status=need_events면 호스트가 일정을 채워 재호출."""

    place: PlaceRef | None = None
    slots: list[AvailableSlot] = Field(default_factory=list)
    unresolved: list[str] = Field(default_factory=list)
    status: str = "ok"  # ok | need_events
    message: str | None = None
    # 호스트 LLM이 거의 그대로 인용할 비서 문장(ADR-017). 슬롯 있을 때만, 없으면 message가 담당.
    briefing: str | None = None
    disclaimer: str = ROUTE_DISCLAIMER
