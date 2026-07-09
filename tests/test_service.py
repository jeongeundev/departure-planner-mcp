"""TripService 오케스트레이션 테스트 (가짜 client 주입 + 실엔진).

지오코딩→경로→날씨→역산 흐름, 단일특정 실패→unresolved, 날씨실패→None 강등,
무경로→recommended None, buffer override. FastMCP 무의존.
"""

import asyncio
import json
import re
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import httpx
import pytest

from app.engine.schedule import RouteInput
from app.models import ROUTE_DISCLAIMER, PlaceRef, RouteVisit, ScheduleEvent, WeatherStatus
from app.service import ManualCalendarSource, TripService, _merge_events
from app.services.kma_client import KmaApiError, KmaClient
from app.services.odsay_client import OdsayApiError

KMA_FIXTURE = json.loads(
    (Path(__file__).parent / "fixtures" / "kma_vilage_fcst.json").read_text(encoding="utf-8")
)
KMA_ITEMS = KMA_FIXTURE["response"]["body"]["items"]["item"]

# 특이 날씨(강수 PTY=1) — plan_departure가 날씨를 포함하는 조건(is_notable_weather)을 만족.
# 21:00(ARRIVE) 슬롯. KMA_ITEMS는 PTY=0·POP30이라 '평범'(생략 대상)과 대비된다.
NOTABLE_ITEMS = [
    {"category": "TMP", "fcstDate": "20260629", "fcstTime": "2100", "fcstValue": "26"},
    {"category": "SKY", "fcstDate": "20260629", "fcstTime": "2100", "fcstValue": "4"},
    {"category": "PTY", "fcstDate": "20260629", "fcstTime": "2100", "fcstValue": "1"},
    {"category": "POP", "fcstDate": "20260629", "fcstTime": "2100", "fcstValue": "30"},
]

SINJEONG = PlaceRef(name="신정역", x=126.8556, y=37.5246)
SINDORIM = PlaceRef(name="신도림역", x=126.8912, y=37.5088)
HOME = PlaceRef(name="집", x=126.900, y=37.500)
SILLIM = PlaceRef(name="신림역", x=126.929, y=37.484)
PANGYO = PlaceRef(name="판교역", x=127.111, y=37.394)
GANGNAM = PlaceRef(name="강남역", x=127.028, y=37.498)

SUBWAY = RouteInput(
    mode="subway", total_time_min=19, walk_min=5, transfer_count=1,
    payment=1550, first_station="신정", last_station="신도림",
    path_summary="신정 -[수도권 2호선]- 신도림",
)
BUS = RouteInput(
    mode="bus", total_time_min=32, walk_min=12, transfer_count=0,
    payment=1200, first_station="목동10단지", last_station="신도림역",
)

CLOCK = datetime(2026, 6, 29, 20, 0)  # 고정 시계(KST naive)
ARRIVE = datetime(2026, 6, 29, 21, 0)


class FakeGeocoder:
    def __init__(self, mapping, address_mapping=None, sw8_mapping=None):
        self.mapping = mapping
        self.address_mapping = address_mapping or {}
        self.sw8_mapping = sw8_mapping or {}  # SW8 카테고리 재질의 응답
        self.calls = {}  # query → 호출 횟수(메모이즈 검증)
        self.address_calls = {}  # 주소 폴백 호출 횟수
        self.sw8_calls = {}  # SW8 재질의 호출 횟수

    async def search_keyword(self, query, *, size=15, category_group_code=None):
        if category_group_code is not None:  # SW8 재질의는 별도 풀·카운터
            self.sw8_calls[query] = self.sw8_calls.get(query, 0) + 1
            return self.sw8_mapping.get(query, [])
        self.calls[query] = self.calls.get(query, 0) + 1
        return self.mapping.get(query, [])

    async def search_address(self, query, *, size=10):
        self.address_calls[query] = self.address_calls.get(query, 0) + 1
        return self.address_mapping.get(query, [])


class FakeRouter:
    def __init__(self, routes):
        self.routes = routes

    async def search_routes(self, sx, sy, ex, ey, *, search_path_type=0):
        return self.routes


class FakeWeather:
    def __init__(self, items=None, exc=None, delay=0.0):
        self.items = items or []
        self.exc = exc
        self.delay = delay

    async def get_forecast_items(
        self, *, nx, ny, base_date, base_time, rows=300, max_retries=None, timeout=None
    ):
        if self.delay:
            await asyncio.sleep(self.delay)
        if self.exc:
            raise self.exc
        return self.items


class FakeWriter:
    """CalendarWriter 가짜 — create/upsert 인자 기록(또는 미연결 예외)."""

    def __init__(self, *, not_linked=False):
        self.not_linked = not_linked
        self.created = []
        self.upserted = []
        self.upsert_day = None

    async def create_event(
        self, *, title, start, end, location=None, reminders=None, description=None,
        is_travel=False,
    ):
        if self.not_linked:
            from app.services.talk_calendar_source import CalendarNotLinkedError

            raise CalendarNotLinkedError("not linked")
        self.created.append(
            {"title": title, "start": start, "end": end, "location": location,
             "reminders": reminders, "description": description, "is_travel": is_travel}
        )
        return "EVID-1"

    async def upsert_travel_blocks(self, day, blocks):
        from app.models import TravelSyncResult

        if self.not_linked:
            from app.services.talk_calendar_source import CalendarNotLinkedError

            raise CalendarNotLinkedError("not linked")
        self.upserted = list(blocks)
        self.upsert_day = day
        return TravelSyncResult(created=len(blocks))


def _service(
    *,
    geocoder=None,
    router=None,
    weather=None,
    weather_budget_s=None,
    calendar_source=None,
    calendar_writer=None,
    route_max_matrix_calls=None,
):
    kwargs = {} if weather_budget_s is None else {"weather_budget_s": weather_budget_s}
    if route_max_matrix_calls is not None:
        kwargs["route_max_matrix_calls"] = route_max_matrix_calls
    svc = TripService(
        geocoder=geocoder or FakeGeocoder({}),
        router=router or FakeRouter([]),
        weather=weather or FakeWeather(),
        clock=lambda: CLOCK,
        calendar_source=calendar_source,
        calendar_writer=calendar_writer,
        **kwargs,
    )
    svc._planner._matrix_pace_seconds = 0  # 매트릭스 wave pacing 지연 제거(테스트 속도 — 로직은 유지)
    return svc


# --- search_place ---
async def test_search_place_resolves_unique_exact():
    svc = _service(geocoder=FakeGeocoder({"신정역": [SINJEONG, SINDORIM]}))
    res = await svc.search_place("신정역")
    assert res.resolved is not None and res.resolved.name == "신정역"


async def test_search_place_ambiguous_returns_candidates():
    svc = _service(geocoder=FakeGeocoder({"신": [SINJEONG, SINDORIM]}))
    res = await svc.search_place("신")
    assert res.resolved is None and len(res.candidates) == 2


CITYHALL = PlaceRef(name="서울특별시청", x=126.9779, y=37.5664, address="서울 중구 세종대로 110")


async def test_address_fallback_when_keyword_fails():
    # 주소 문자열은 키워드가 44개를 줘도 이름 유사도가 0이라 matching이 전부 탈락 →
    # 주소 검색 폴백으로 좌표를 특정한다(라이브 발견 2).
    addr = "서울특별시 중구 세종대로 110"
    geo = FakeGeocoder(
        {addr: [GANGNAM, SINDORIM]},  # 키워드는 무관한 장소만(이름 불일치 → 탈락)
        address_mapping={addr: [CITYHALL]},
    )
    res = await _service(geocoder=geo).search_place(addr)
    assert res.resolved is not None and res.resolved.name == "서울특별시청"
    assert geo.address_calls.get(addr) == 1


async def test_address_fallback_multiple_returns_candidates():
    # 주소가 여러 곳으로 특정되면 임의 선택 금지 → 후보로 되묻기.
    q = "중앙로 1"
    geo = FakeGeocoder({q: []}, address_mapping={q: [CITYHALL, GANGNAM]})
    res = await _service(geocoder=geo).search_place(q)
    assert res.resolved is None and len(res.candidates) == 2


async def test_address_fallback_skipped_when_keyword_resolves():
    # 키워드로 이미 단일특정되면 주소 검색을 호출하지 않는다(불필요 콜 방지).
    geo = FakeGeocoder({"신정역": [SINJEONG]}, address_mapping={"신정역": [CITYHALL]})
    res = await _service(geocoder=geo).search_place("신정역")
    assert res.resolved is not None and res.resolved.name == "신정역"
    assert geo.address_calls == {}


async def test_address_fallback_empty_stays_unresolved():
    # 키워드도 주소도 못 찾으면 근거 없음 → unresolved(단정 금지).
    geo = FakeGeocoder({"없는곳": []}, address_mapping={})
    res = await _service(geocoder=geo).search_place("없는곳")
    assert res.resolved is None and res.candidates == []


async def test_search_place_blank_query_skips_geocoding():
    # 빈/공백 query는 외부 호출 없이 빈 결과(발견 6 입력 검증).
    geo = FakeGeocoder({})
    res = await _service(geocoder=geo).search_place("   ")
    assert res.resolved is None and res.candidates == []
    assert geo.calls == {} and geo.address_calls == {}  # 지오코딩 호출 안 함


# --- 동네·지역명 → SW8 카테고리 재질의 역 승격 (ADR-022) ---
# "강남"·"판교" 등 동네명은 키워드 상위에 역이 안 잡혀(비역 후보) 역 승격 폴백(ADR-018)이
# 재료 부족으로 굶는다 → SW8 재질의 1회로 재료 공급, 판정은 기존 match_place 재사용.
GANGNAM_2 = PlaceRef(name="강남역 2호선", x=127.0276, y=37.4979, category="SW8")
GANGNAM_SB = PlaceRef(name="강남역 신분당선", x=127.0281, y=37.4981, category="SW8")
GANGNAM_STORE1 = PlaceRef(name="강남 카지노", x=127.020, y=37.500)  # 비역 후보(category None)
GANGNAM_STORE2 = PlaceRef(name="강남 스퀘어", x=127.030, y=37.510)
CITYHALL_SEOUL = PlaceRef(name="시청역", x=126.9779, y=37.5664, category="SW8")
CITYHALL_BUSAN = PlaceRef(name="시청역", x=129.0750, y=35.1800, category="SW8")  # 원거리 군집
CITYHALL_DAEJEON = PlaceRef(name="시청역", x=127.3850, y=36.3500, category="SW8")
CITYHALL_PLAZA = PlaceRef(name="시청플라자", x=126.978, y=37.566)  # 비역 원 질의 후보
CITYHALL_STORE = PlaceRef(name="시청부동산", x=126.979, y=37.567)
# "잠실" 버그(라이브 발견): 카카오 SW8 필터가 맨몸 "잠실"에 정작 잠실역을 누락하고 잠실새내역만
# 반환 → 남은 유일 잠실*역이 2차 확장으로 오승격. "{query}역" 재질의를 합쳐 잠실역을 편입해 방어.
JAMSIL_2 = PlaceRef(name="잠실역 2호선", x=127.1000, y=37.5133, category="SW8")
JAMSIL_8 = PlaceRef(name="잠실역 8호선", x=127.1003, y=37.5136, category="SW8")
JAMSILSAENAE = PlaceRef(name="잠실새내역 2호선", x=127.0863, y=37.5115, category="SW8")
JAMSIL_STORE1 = PlaceRef(name="잠실나루", x=127.103, y=37.520)  # 비역 원 질의 후보
JAMSIL_STORE2 = PlaceRef(name="잠실교회", x=127.095, y=37.510)
# 홍대역은 실존 X → 1차 base-exact 무매치, 2차 확장(홍대입구역)이 여전히 성립해야 한다.
HONGDAE_IPGU_2 = PlaceRef(name="홍대입구역 2호선", x=126.9238, y=37.5569, category="SW8")
HONGDAE_IPGU_AREX = PlaceRef(name="홍대입구역 공항철도", x=126.9245, y=37.5573, category="SW8")
HONGDAE_STORE = PlaceRef(name="홍대 클럽", x=126.922, y=37.556)


async def test_match_promotes_area_to_station_via_sw8_requery():
    # 키워드 "강남" 상위엔 역이 없어(비역 후보) 승격 폴백이 굶는다 → SW8 재질의로 강남역
    # 후보(2호선·신분당선, ~같은 좌표)를 공급받아 base exact·단일 군집이면 강남역 승격.
    geo = FakeGeocoder(
        {"강남": [GANGNAM_STORE1, GANGNAM_STORE2]},
        sw8_mapping={"강남": [GANGNAM_2, GANGNAM_SB]},
    )
    res = await _service(geocoder=geo).search_place("강남")
    assert res.resolved is not None and res.resolved.name == "강남역"
    assert geo.sw8_calls.get("강남") == 1


async def test_match_keeps_asking_when_stations_scatter():
    # SW8 재질의가 전국 '시청역'(서울/부산/대전, 원거리 3군집)이면 임의 선택 금지 →
    # 승격 안 하고 원 질의 candidates(비역 후보)를 그대로 유지(재질의 후보로 안 덮음).
    geo = FakeGeocoder(
        {"시청": [CITYHALL_PLAZA, CITYHALL_STORE]},
        sw8_mapping={"시청": [CITYHALL_SEOUL, CITYHALL_BUSAN, CITYHALL_DAEJEON]},
    )
    res = await _service(geocoder=geo).search_place("시청")
    assert res.resolved is None
    assert {c.name for c in res.candidates} == {"시청플라자", "시청부동산"}


async def test_match_jamsil_prefers_station_via_suffixed_requery():
    # 라이브 버그: 카카오 SW8 필터가 맨몸 "잠실"에 잠실역을 누락(상류 quirk)하고 잠실새내역만
    # 반환 → 남은 유일 잠실*역이 2차 확장으로 오승격. "{query}역" 재질의를 합쳐 잠실역을 후보에
    # 편입하면 1차 base-exact("잠실역")가 이겨 잠실새내역 오승격을 막는다.
    geo = FakeGeocoder(
        {"잠실": [JAMSIL_STORE1, JAMSIL_STORE2]},
        sw8_mapping={"잠실": [JAMSILSAENAE], "잠실역": [JAMSIL_2, JAMSIL_8]},
    )
    res = await _service(geocoder=geo).search_place("잠실")
    assert res.resolved is not None and res.resolved.name == "잠실역"
    assert geo.sw8_calls.get("잠실역") == 1  # 접미 재질의 발생


async def test_match_hongdae_still_expands_when_no_bare_station():
    # 홍대역 실존 X → 1차 base-exact 무매치, 2차 확장(홍대입구역)이 여전히 승격해야 한다.
    # "{query}역"("홍대역") 재질의가 빈 결과여도 맨몸 재질의 후보로 확장이 성립(union 회귀).
    geo = FakeGeocoder(
        {"홍대": [HONGDAE_STORE]},
        sw8_mapping={"홍대": [HONGDAE_IPGU_2, HONGDAE_IPGU_AREX]},  # "홍대역" 키 없음 → []
    )
    res = await _service(geocoder=geo).search_place("홍대")
    assert res.resolved is not None and res.resolved.name == "홍대입구역"


async def test_no_requery_when_confident():
    # 키워드에서 바로 단일특정되면 SW8 재질의를 아예 하지 않는다(콜 로그로 검증).
    geo = FakeGeocoder({"신도림역": [SINDORIM]}, sw8_mapping={"신도림역": [GANGNAM_2]})
    res = await _service(geocoder=geo).search_place("신도림역")
    assert res.resolved is not None and res.resolved.name == "신도림역"
    assert geo.sw8_calls == {}


async def test_no_requery_after_address_single():
    # 키워드 실패(후보 0) → 주소 폴백 단일 특정 → SW8 재질의 안 함.
    addr = "서울특별시 중구 세종대로 110"
    geo = FakeGeocoder(
        {addr: []}, address_mapping={addr: [CITYHALL]}, sw8_mapping={addr: [GANGNAM_2]}
    )
    res = await _service(geocoder=geo).search_place(addr)
    assert res.resolved is not None and res.resolved.name == "서울특별시청"
    assert geo.sw8_calls == {}


async def test_requery_memoized():
    # 같은 query 2회 resolve → keyword·SW8 각 1회(프로세스 캐시 히트).
    geo = FakeGeocoder(
        {"강남": [GANGNAM_STORE1, GANGNAM_STORE2]},
        sw8_mapping={"강남": [GANGNAM_2, GANGNAM_SB]},
    )
    svc = _service(geocoder=geo)
    await svc.search_place("강남")
    await svc.search_place("강남")  # 두 번째는 프로세스 캐시 히트
    assert geo.calls["강남"] == 1 and geo.sw8_calls["강남"] == 1


# --- plan_departure ---
async def test_plan_recommends_min_time_with_weather():
    svc = _service(
        geocoder=FakeGeocoder({"신정역": [SINJEONG], "신도림역": [SINDORIM]}),
        router=FakeRouter([SUBWAY, BUS]),
        weather=FakeWeather(NOTABLE_ITEMS),  # 강수 → 특이 날씨라 포함(ADR-016)
    )
    plan = await svc.plan_departure("신정역", "신도림역", ARRIVE)
    assert plan.recommended is not None
    assert plan.recommended.mode.value == "subway"  # 최소시간(19분) = 가장 늦게 출발
    # 역산: 21:00 - 19분 - 버퍼(배차간격 미상이라 base 5만) = 20:36
    assert plan.recommended.recommended_departure == datetime(2026, 6, 29, 20, 36)
    assert plan.recommended.buffer_min == 5
    assert plan.recommended.feasible is True
    assert {a.mode.value for a in plan.alternatives} == {"bus"}
    assert plan.weather is not None and plan.weather.precip_prob == 30
    assert plan.weather.precip_type == 1
    assert plan.weather_status == WeatherStatus.AVAILABLE
    # 표현 강화(ADR-016): 큐레이션 라벨·승하차 요약·역산 한 줄이 실린다.
    assert "fastest" in plan.recommended.labels
    assert plan.recommended.path_summary == "신정 -[수도권 2호선]- 신도림"
    assert plan.recommended.timing_summary == "21:00 도착 - 이동 19분 - 여유 5분 = 20:36 출발"


async def test_plan_omits_unremarkable_weather():
    # 조회 성공했지만 평범한 날씨(맑음·저확률·평범 기온)면 생략 → weather None + UNREMARKABLE(ADR-016).
    svc = _service(
        geocoder=FakeGeocoder({"신정역": [SINJEONG], "신도림역": [SINDORIM]}),
        router=FakeRouter([SUBWAY, BUS]),
        weather=FakeWeather(KMA_ITEMS),  # 21:00 슬롯: POP30·PTY0·TMP26 → 특이 아님
    )
    plan = await svc.plan_departure("신정역", "신도림역", ARRIVE)
    assert plan.weather is None
    assert plan.weather_status == WeatherStatus.UNREMARKABLE
    assert plan.recommended is not None  # 경로는 정상


async def test_plan_unresolved_origin():
    svc = _service(
        geocoder=FakeGeocoder({"신도림역": [SINDORIM]}),  # 신정역 미해결
        router=FakeRouter([SUBWAY]),
    )
    plan = await svc.plan_departure("없는역", "신도림역", ARRIVE)
    assert "없는역" in plan.unresolved
    assert plan.recommended is None


async def test_plan_no_route():
    svc = _service(
        geocoder=FakeGeocoder({"신정역": [SINJEONG], "신도림역": [SINDORIM]}),
        router=FakeRouter([]),  # 무경로
    )
    plan = await svc.plan_departure("신정역", "신도림역", ARRIVE)
    assert plan.recommended is None and plan.alternatives == []


async def test_plan_past_arrival_notes_departure_passed():
    # 도착이 now(20:00) 이전이면 모든 출발이 과거 → recommended None, 대안에 사유 note(발견 4).
    svc = _service(
        geocoder=FakeGeocoder({"신정역": [SINJEONG], "신도림역": [SINDORIM]}),
        router=FakeRouter([SUBWAY]),
    )
    plan = await svc.plan_departure("신정역", "신도림역", datetime(2026, 6, 29, 19, 0))
    assert plan.recommended is None
    assert plan.alternatives and plan.alternatives[0].feasible is False
    assert "지났" in (plan.alternatives[0].note or "")  # itinerary와 동일 안내


async def test_plan_night_departure_warns_last_train():
    # 추천 출발이 심야(23~06시)면 시간표 미반영이라 막차·운행 경고(발견 5). now=20:00, 도착 익일 01:00.
    svc = _service(
        geocoder=FakeGeocoder({"신정역": [SINJEONG], "신도림역": [SINDORIM]}),
        router=FakeRouter([SUBWAY]),
    )
    plan = await svc.plan_departure("신정역", "신도림역", datetime(2026, 6, 30, 1, 0))
    assert plan.recommended is not None and plan.recommended.feasible is True
    note = plan.recommended.note or ""
    assert "심야" in note or "막차" in note


async def test_plan_weather_failure_degrades_to_none():
    svc = _service(
        geocoder=FakeGeocoder({"신정역": [SINJEONG], "신도림역": [SINDORIM]}),
        router=FakeRouter([SUBWAY]),
        weather=FakeWeather(exc=KmaApiError("99", "boom")),
    )
    plan = await svc.plan_departure("신정역", "신도림역", ARRIVE)
    assert plan.weather is None  # 날씨 실패는 강등, 경로는 정상
    assert plan.weather_status == WeatherStatus.UNAVAILABLE  # 실패 사유 구분(지평 밖 아님)
    assert plan.recommended is not None


async def test_plan_weather_budget_exceeded_degrades_but_route_survives():
    # 핫패스 날씨 예산 초과 → weather=None 강등, 경로·추천출발·디스클레이머는 정상.
    svc = _service(
        geocoder=FakeGeocoder({"신정역": [SINJEONG], "신도림역": [SINDORIM]}),
        router=FakeRouter([SUBWAY]),
        weather=FakeWeather(KMA_ITEMS, delay=0.2),
        weather_budget_s=0.02,  # 0.2s 날씨가 0.02s 예산을 초과
    )
    plan = await svc.plan_departure("신정역", "신도림역", ARRIVE)
    assert plan.weather is None
    assert plan.weather_status == WeatherStatus.UNAVAILABLE  # 예산 초과도 일시 실패
    assert plan.recommended is not None
    assert plan.recommended.recommended_departure == datetime(2026, 6, 29, 20, 36)
    assert plan.disclaimer


async def test_plan_weather_unexpected_exception_does_not_sweep_route():
    # _safe_weather가 안 잡는 예외라도 gather(return_exceptions)로 경로는 살아남는다.
    svc = _service(
        geocoder=FakeGeocoder({"신정역": [SINJEONG], "신도림역": [SINDORIM]}),
        router=FakeRouter([SUBWAY]),
        weather=FakeWeather(exc=ValueError("boom")),
    )
    plan = await svc.plan_departure("신정역", "신도림역", ARRIVE)
    assert plan.weather is None and plan.recommended is not None
    assert plan.weather_status == WeatherStatus.UNAVAILABLE


async def test_plan_hotpath_retries_weather_once_on_429():
    # 핫패스 날씨가 첫 호출 429(과호출)여도 1회 재시도해 성공하면 weather가 살아 반환된다.
    # 라이브에서 KMA가 연속 호출 시 첫 호출 429를 자주 반환 → 재시도 0이면 즉시 강등됐다.
    # 예산(wait_for)이 실질 상한이라 재시도 1회는 순수 upside(백오프는 테스트에서 0으로 제거).
    # 200 응답은 특이 날씨(NOTABLE_ITEMS)로 — 평범한 날씨면 notable 필터(ADR-016)에 생략돼
    # weather=None이 되므로, "재시도로 weather 도달"을 증명하려면 필터를 통과해야 한다.
    fixture = json.loads(json.dumps(KMA_FIXTURE))  # 깊은 복사(원본 보존)
    fixture["response"]["body"]["items"]["item"] = NOTABLE_ITEMS
    calls = {"n": 0}

    async def handler(_):
        calls["n"] += 1
        if calls["n"] == 1:
            return httpx.Response(429, text="Too Many Requests")
        return httpx.Response(200, json=fixture)

    weather = KmaClient(
        "KEY",
        client=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
        retry_backoff=0,  # 실제 sleep 제거(test_kma_client 패턴)
    )
    svc = _service(
        geocoder=FakeGeocoder({"신정역": [SINJEONG], "신도림역": [SINDORIM]}),
        router=FakeRouter([SUBWAY]),
        weather=weather,
    )
    plan = await svc.plan_departure("신정역", "신도림역", ARRIVE)
    assert calls["n"] == 2  # 429 후 1회 재시도해 성공
    assert plan.weather is not None and plan.weather.precip_prob == 30
    assert plan.weather_status == WeatherStatus.AVAILABLE


async def test_plan_weather_out_of_horizon_status():
    # 정상 응답(예외 아님)이나 목표 시각 슬롯이 없으면 out_of_horizon(확실히 없음).
    svc = _service(
        geocoder=FakeGeocoder({"신정역": [SINJEONG], "신도림역": [SINDORIM]}),
        router=FakeRouter([SUBWAY]),
        weather=FakeWeather(KMA_ITEMS),  # 픽스처엔 먼 미래 슬롯이 없음
    )
    plan = await svc.plan_departure("신정역", "신도림역", datetime(2027, 1, 1, 9, 0))
    assert plan.weather is None
    assert plan.weather_status == WeatherStatus.OUT_OF_HORIZON  # 실패(UNAVAILABLE)와 구분
    assert plan.recommended is not None


async def test_get_weather_standalone_not_cut_by_hotpath_budget():
    # 단독 get_weather는 핫패스 예산을 적용하지 않아 느려도 강등 없이 반환.
    svc = _service(
        geocoder=FakeGeocoder({"신도림역": [SINDORIM]}),
        weather=FakeWeather(KMA_ITEMS, delay=0.2),
        weather_budget_s=0.02,
    )
    res = await svc.get_weather("신도림역", ARRIVE)
    assert res.weather is not None and res.weather.precip_prob == 30
    assert res.weather_status == WeatherStatus.AVAILABLE


async def test_plan_arrive_by_tzaware_normalized_to_kst():
    # tz-aware 입력은 KST naive로 정규화(UTC 12:00 == KST 21:00).
    svc = _service(
        geocoder=FakeGeocoder({"신정역": [SINJEONG], "신도림역": [SINDORIM]}),
        router=FakeRouter([SUBWAY]),
    )
    arrive_utc = datetime(2026, 6, 29, 12, 0, tzinfo=timezone.utc)
    plan = await svc.plan_departure("신정역", "신도림역", arrive_utc)
    assert plan.arrive_by == datetime(2026, 6, 29, 21, 0)


async def test_plan_route_note_for_night_and_lowfreq():
    # 심야·저빈도 플래그 → note 문구 생성(밤 도착이라 curate가 심야를 제거하지 않음).
    flagged = RouteInput(
        mode="bus", total_time_min=30, walk_min=5, transfer_count=1,
        first_station="A", last_station="B", night_only=True, low_frequency=True,
    )
    svc = _service(
        geocoder=FakeGeocoder({"신정역": [SINJEONG], "신도림역": [SINDORIM]}),
        router=FakeRouter([flagged]),
    )
    plan = await svc.plan_departure("신정역", "신도림역", datetime(2026, 6, 30, 2, 0))
    assert plan.recommended is not None and plan.recommended.note is not None
    assert "심야" in plan.recommended.note and "배차" in plan.recommended.note


async def test_plan_surfaces_interval_headway():
    # 첫차 배차 15분 → 버퍼에 배차대기(headway) 반영 + note에 배차 안내.
    lowfreq = RouteInput(
        mode="subway", total_time_min=19, walk_min=5, transfer_count=0,
        first_station="A", last_station="B", transit_intervals=(15,),
    )
    svc = _service(
        geocoder=FakeGeocoder({"신정역": [SINJEONG], "신도림역": [SINDORIM]}),
        router=FakeRouter([lowfreq]),
    )
    plan = await svc.plan_departure("신정역", "신도림역", ARRIVE)
    rec = plan.recommended
    assert rec is not None
    assert rec.buffer_breakdown.get("headway") == 15
    assert rec.buffer_min == 5 + 15
    assert "배차" in (rec.note or "")
    assert rec.transit_intervals == (15,)  # _to_option이 라우터 배차간격을 응답에 노출


async def test_plan_warns_when_interval_over_cap():
    # 배차가 leg 상한(15분)을 넘으면 시간표 확인 권장 경고.
    rare = RouteInput(
        mode="bus", total_time_min=25, walk_min=6, transfer_count=0,
        first_station="A", last_station="B", transit_intervals=(30,),
    )
    svc = _service(
        geocoder=FakeGeocoder({"신정역": [SINJEONG], "신도림역": [SINDORIM]}),
        router=FakeRouter([rare]),
    )
    plan = await svc.plan_departure("신정역", "신도림역", ARRIVE)
    assert "시간표" in (plan.recommended.note or "")


async def test_plan_router_error_propagates():
    # 경로는 핵심 — ODsay 오류는 날씨와 독립적으로 전파(삼키지 않음).
    class BoomRouter:
        async def search_routes(self, *a, **k):
            raise OdsayApiError("500", "boom")

    svc = _service(
        geocoder=FakeGeocoder({"신정역": [SINJEONG], "신도림역": [SINDORIM]}),
        router=BoomRouter(),
        weather=FakeWeather(KMA_ITEMS),
    )
    with pytest.raises(OdsayApiError):
        await svc.plan_departure("신정역", "신도림역", ARRIVE)


async def test_plan_fills_briefing_and_calendar_suggestion():
    # 추천 경로가 있으면 비서 문장 + 캘린더 재료를 채운다(ADR-017). 값은 기존 필드에서 파생.
    svc = _service(
        geocoder=FakeGeocoder({"신정역": [SINJEONG], "신도림역": [SINDORIM]}),
        router=FakeRouter([SUBWAY]),
    )
    plan = await svc.plan_departure("신정역", "신도림역", ARRIVE)
    assert plan.briefing is not None
    assert "신도림역 도착 기준" in plan.briefing and "권해요" in plan.briefing
    cs = plan.calendar_suggestion
    assert cs is not None
    assert cs.title == "이동: 신정역 → 신도림역"
    assert cs.start == plan.recommended.recommended_departure  # 추천 출발과 동일(재계산 없음)
    assert cs.end == plan.arrive_by
    assert cs.location == "신도림역"
    assert plan.recommended.timing_summary in cs.memo


async def test_plan_unresolved_has_no_briefing():
    # 추천 경로가 없으면(미해결) 비서 문장·캘린더 재료를 채우지 않는다.
    svc = _service(geocoder=FakeGeocoder({"신도림역": [SINDORIM]}), router=FakeRouter([SUBWAY]))
    plan = await svc.plan_departure("없는역", "신도림역", ARRIVE)
    assert plan.briefing is None and plan.calendar_suggestion is None


async def test_plan_buffer_override():
    svc = _service(
        geocoder=FakeGeocoder({"신정역": [SINJEONG], "신도림역": [SINDORIM]}),
        router=FakeRouter([SUBWAY]),
    )
    plan = await svc.plan_departure("신정역", "신도림역", ARRIVE, buffer_minutes=15)
    # buffer_minutes는 base를 덮어씀. 배차간격 미상이라 base 15만.
    assert plan.recommended.buffer_min == 15
    assert plan.recommended.buffer_breakdown["base"] == 15


# --- get_weather ---
async def test_get_weather_resolved():
    svc = _service(
        geocoder=FakeGeocoder({"신도림역": [SINDORIM]}),
        weather=FakeWeather(KMA_ITEMS),
    )
    res = await svc.get_weather("신도림역", ARRIVE)
    assert res.place is not None and res.weather is not None
    assert res.weather.precip_prob == 30
    assert res.weather_status == WeatherStatus.AVAILABLE
    assert res.briefing is not None and "신도림역" in res.briefing


async def test_get_weather_keeps_unremarkable():
    # get_weather는 특이 여부와 무관하게 항상 조회 결과를 그대로 준다(주문 자체 — 필터 금지, ADR-016).
    svc = _service(
        geocoder=FakeGeocoder({"신도림역": [SINDORIM]}),
        weather=FakeWeather(KMA_ITEMS),  # 평범한 날씨(POP30·PTY0)
    )
    res = await svc.get_weather("신도림역", ARRIVE)
    assert res.weather is not None and res.weather.precip_prob == 30
    assert res.weather_status == WeatherStatus.AVAILABLE  # UNREMARKABLE로 강등 안 함


async def test_get_weather_unresolved():
    svc = _service(geocoder=FakeGeocoder({}))
    res = await svc.get_weather("없는곳", ARRIVE)
    assert res.place is None and res.weather is None
    assert res.weather_status is None  # 조회 자체를 안 함(장소 미특정)


async def test_get_weather_out_of_horizon_is_none():
    svc = _service(
        geocoder=FakeGeocoder({"신도림역": [SINDORIM]}),
        weather=FakeWeather(KMA_ITEMS),
    )
    # 예보에 없는 시각(슬롯 부재) → None(날조 금지)
    res = await svc.get_weather("신도림역", datetime(2027, 1, 1, 9, 0))
    assert res.place is not None and res.weather is None
    assert res.weather_status == WeatherStatus.OUT_OF_HORIZON


async def test_get_weather_failure_is_unavailable():
    # 단독 get_weather도 조회 실패(API 오류)면 지평 밖과 구분되는 unavailable.
    svc = _service(
        geocoder=FakeGeocoder({"신도림역": [SINDORIM]}),
        weather=FakeWeather(exc=KmaApiError("99", "boom")),
    )
    res = await svc.get_weather("신도림역", ARRIVE)
    assert res.place is not None and res.weather is None
    assert res.weather_status == WeatherStatus.UNAVAILABLE


# --- review_schedule (일정 타임라인) ---
def _schedule_geocoder():
    return FakeGeocoder(
        {"집": [HOME], "신림역": [SILLIM], "판교역": [PANGYO], "강남역": [GANGNAM]}
    )


async def test_review_schedule_builds_timeline():
    events = [
        ScheduleEvent(title="신림 미팅", place="신림역",
                      start=datetime(2026, 6, 30, 13, 0), end=datetime(2026, 6, 30, 14, 0)),
        ScheduleEvent(title="판교 미팅", place="판교역", start=datetime(2026, 6, 30, 17, 0)),
    ]
    svc = _service(geocoder=_schedule_geocoder(), router=FakeRouter([SUBWAY]))  # 각 구간 19분, 환승1
    plan = await svc.review_schedule(events, start_from="집")
    assert plan.status == "ok" and len(plan.items) == 2
    # 집→신림 13:00 − 19 − (5+3)=8 = 12:33 ; 신림→판교 17:00 − 27 = 16:33
    assert plan.items[0].depart_from_prev_at == datetime(2026, 6, 30, 12, 33)
    assert plan.items[1].depart_from_prev_at == datetime(2026, 6, 30, 16, 33)
    assert plan.items[0].leg is not None and plan.items[0].feasible is True
    assert plan.items[1].leg.recommended_departure == plan.items[1].depart_from_prev_at
    # 경로 상세(path_summary)를 각 구간 leg에 스레딩한다(display '  - 경로: …' 하위 줄 근거).
    assert plan.items[0].leg.path_summary == "신정 -[수도권 2호선]- 신도림"


async def test_review_schedule_timeline_flattens_travel_and_schedule():
    # TimelineItem[]은 이동·일정을 시간순으로 펼친 평면 표현(ADR-025 ⓕ). items는 '일정+직전이동'을
    # 한 칸에 묶지만 timeline은 [travel, schedule, travel, schedule]로 편다.
    events = [
        ScheduleEvent(title="신림 미팅", place="신림역",
                      start=datetime(2026, 6, 30, 13, 0), end=datetime(2026, 6, 30, 14, 0)),
        ScheduleEvent(title="판교 미팅", place="판교역", start=datetime(2026, 6, 30, 17, 0)),
    ]
    svc = _service(geocoder=_schedule_geocoder(), router=FakeRouter([SUBWAY]))
    plan = await svc.review_schedule(events, start_from="집")
    assert [t.kind.value for t in plan.timeline] == ["travel", "schedule", "travel", "schedule"]
    # 첫 이동: 집(12:33 출발) → 신림역(13:00 도착), 경로 상세·실현가능성 포함
    tv0 = plan.timeline[0]
    assert tv0.start == datetime(2026, 6, 30, 12, 33) and tv0.end == datetime(2026, 6, 30, 13, 0)
    assert tv0.origin is not None and tv0.origin.name == "집"
    assert tv0.place is not None and tv0.place.name == "신림역"
    assert tv0.leg is not None and tv0.leg.path_summary == "신정 -[수도권 2호선]- 신도림"
    assert tv0.feasible is True
    # 첫 일정: 13:00~14:00 신림 미팅, 이동 필드 없음
    sc0 = plan.timeline[1]
    assert sc0.title == "신림 미팅" and sc0.place.name == "신림역"
    assert sc0.start == datetime(2026, 6, 30, 13, 0) and sc0.end == datetime(2026, 6, 30, 14, 0)
    assert sc0.leg is None and sc0.origin is None
    # 둘째 이동: 신림역 → 판교역, 16:33 출발
    tv1 = plan.timeline[2]
    assert tv1.origin.name == "신림역" and tv1.place.name == "판교역"
    assert tv1.start == datetime(2026, 6, 30, 16, 33)
    # 마지막 일정: 종료 미상 → end None
    assert plan.timeline[3].title == "판교 미팅" and plan.timeline[3].end is None


async def test_review_schedule_timeline_omits_travel_without_leg():
    # start_from 미제공 → 첫 구간 이동이 없다 → 타임라인은 [schedule, travel, schedule].
    events = [
        ScheduleEvent(title="신림 미팅", place="신림역",
                      start=datetime(2026, 6, 30, 13, 0), end=datetime(2026, 6, 30, 14, 0)),
        ScheduleEvent(title="판교 미팅", place="판교역", start=datetime(2026, 6, 30, 17, 0)),
    ]
    svc = _service(geocoder=_schedule_geocoder(), router=FakeRouter([SUBWAY]))
    plan = await svc.review_schedule(events)
    assert [t.kind.value for t in plan.timeline] == ["schedule", "travel", "schedule"]


async def test_review_schedule_need_events_empty_timeline():
    # need_events면 타임라인도 비어 있다(기존 계약 보존).
    plan = await _service().review_schedule(None)
    assert plan.status == "need_events" and plan.timeline == []


async def test_review_schedule_fills_briefing():
    events = [
        ScheduleEvent(title="신림 미팅", place="신림역",
                      start=datetime(2026, 6, 30, 13, 0), end=datetime(2026, 6, 30, 14, 0)),
        ScheduleEvent(title="판교 미팅", place="판교역", start=datetime(2026, 6, 30, 17, 0)),
    ]
    svc = _service(geocoder=_schedule_geocoder(), router=FakeRouter([SUBWAY]))
    plan = await svc.review_schedule(events, start_from="집")
    assert plan.briefing is not None and "2건 일정" in plan.briefing


async def test_review_schedule_fills_display():
    # 정상 응답엔 호스트가 그대로 출력할 완제품 display 블록이 채워진다(ADR-017).
    events = [
        ScheduleEvent(title="신림 미팅", place="신림역",
                      start=datetime(2026, 6, 30, 13, 0), end=datetime(2026, 6, 30, 14, 0)),
        ScheduleEvent(title="판교 미팅", place="판교역", start=datetime(2026, 6, 30, 17, 0)),
    ]
    svc = _service(geocoder=_schedule_geocoder(), router=FakeRouter([SUBWAY]))
    plan = await svc.review_schedule(events, start_from="집")
    assert plan.display is not None
    assert plan.display.startswith("📅 일정 브리핑")
    # 타임라인 이벤트 행: 제목 우선("신림 미팅") + place.name이 다르면 접미(" — 신림역").
    assert "- 13:00 📍 신림 미팅 — 신림역" in plan.display and "⏰ 출발 시각" in plan.display
    assert "집 → 신림역" in plan.display
    # 경로 상세가 SUBWAY.path_summary로 타임라인 하위 줄에 노출.
    assert "  - 경로: 신정 -[수도권 2호선]- 신도림" in plan.display


async def test_review_schedule_nudges_without_start_from():
    # start_from 미제공이면 첫 구간이 조용히 빠진다 → 비차단 넛지(message + display, ADR-021).
    events = [
        ScheduleEvent(title="신림 미팅", place="신림역",
                      start=datetime(2026, 6, 30, 13, 0), end=datetime(2026, 6, 30, 14, 0)),
        ScheduleEvent(title="판교 미팅", place="판교역", start=datetime(2026, 6, 30, 17, 0)),
    ]
    svc = _service(geocoder=_schedule_geocoder(), router=FakeRouter([SUBWAY]))
    plan = await svc.review_schedule(events)
    assert plan.message is not None and "출발지" in plan.message
    assert plan.display is not None
    assert "💡" in plan.display and "출발지" in plan.display


async def test_review_schedule_no_nudge_with_start_from():
    # start_from을 주면 첫 구간이 계산되므로 넛지를 넣지 않는다(message None, display에 💡 부재).
    events = [
        ScheduleEvent(title="신림 미팅", place="신림역",
                      start=datetime(2026, 6, 30, 13, 0), end=datetime(2026, 6, 30, 14, 0)),
        ScheduleEvent(title="판교 미팅", place="판교역", start=datetime(2026, 6, 30, 17, 0)),
    ]
    svc = _service(geocoder=_schedule_geocoder(), router=FakeRouter([SUBWAY]))
    plan = await svc.review_schedule(events, start_from="집")
    assert plan.message is None  # 넛지도 unresolved 안내도 없음
    assert plan.display is not None and "💡" not in plan.display


async def test_review_schedule_display_attribution_footer():
    # ODsay ToS 출처 표기는 display 참고 마지막 불릿 끝 괄호로, 단독 푸터 줄은 없다.
    # 필드 disclaimer(ROUTE_DISCLAIMER)는 기존 계약 유지 — display 주입 교체가 필드를 건드리지 않음.
    events = [
        ScheduleEvent(title="신림 미팅", place="신림역",
                      start=datetime(2026, 6, 30, 13, 0), end=datetime(2026, 6, 30, 14, 0)),
        ScheduleEvent(title="판교 미팅", place="판교역", start=datetime(2026, 6, 30, 17, 0)),
    ]
    svc = _service(geocoder=_schedule_geocoder(), router=FakeRouter([SUBWAY]))
    plan = await svc.review_schedule(events, start_from="집")
    assert plan.display is not None
    assert plan.display.endswith("(powered by ODsay)")
    assert "\n\npowered by ODsay" not in plan.display  # 단독 푸터 줄 부재
    assert "경로 정보 powered by ODsay" not in plan.display  # 본문(⚠️ 참고)엔 부재
    assert plan.disclaimer == ROUTE_DISCLAIMER  # 응답 필드 불변 가드


def _headway_route():
    """배차간격이 긴(20분) 지하철 구간 — SUBWAY와 동일 시간·환승이라 출발시각은 불변."""
    return RouteInput(
        mode="subway", total_time_min=19, walk_min=5, transfer_count=1,
        first_station="신정", last_station="신도림", transit_intervals=(20,),
    )


async def test_review_schedule_headway_advisory():
    # 라우터가 준 배차간격이 leg 상한(15분)을 넘으면 display 참고에 배차 안내 불릿을 넣는다.
    events = [
        ScheduleEvent(title="신림 미팅", place="신림역",
                      start=datetime(2026, 6, 30, 13, 0), end=datetime(2026, 6, 30, 14, 0)),
        ScheduleEvent(title="판교 미팅", place="판교역", start=datetime(2026, 6, 30, 17, 0)),
    ]
    svc = _service(geocoder=_schedule_geocoder(), router=FakeRouter([_headway_route()]))
    plan = await svc.review_schedule(events, start_from="집")
    assert plan.display is not None and "배차 간격" in plan.display
    # 대조: 배차간격 없는 경로면 안내 부재.
    svc2 = _service(geocoder=_schedule_geocoder(), router=FakeRouter([SUBWAY]))
    plan2 = await svc2.review_schedule(events, start_from="집")
    assert plan2.display is not None and "배차 간격" not in plan2.display


async def test_review_schedule_leg_exposes_intervals():
    # _leg_option이 라우터 배차간격을 각 구간 leg에 스레딩한다(display 조언·호스트 노출 근거).
    events = [
        ScheduleEvent(title="신림 미팅", place="신림역",
                      start=datetime(2026, 6, 30, 13, 0), end=datetime(2026, 6, 30, 14, 0)),
        ScheduleEvent(title="판교 미팅", place="판교역", start=datetime(2026, 6, 30, 17, 0)),
    ]
    svc = _service(geocoder=_schedule_geocoder(), router=FakeRouter([_headway_route()]))
    plan = await svc.review_schedule(events, start_from="집")
    legs = [it.leg for it in plan.items if it.leg is not None]
    assert legs and all(leg.transit_intervals == (20,) for leg in legs)


async def test_review_schedule_no_events_need_events():
    plan = await _service().review_schedule(None)
    assert plan.status == "need_events" and plan.items == []
    assert plan.briefing is None  # need_events면 message가 담당, 비서 문장 없음
    assert plan.display is None  # need_events면 완제품 블록도 없음


async def test_review_schedule_unresolved_place():
    events = [ScheduleEvent(title="x", place="없는역", start=datetime(2026, 6, 30, 13, 0))]
    svc = _service(geocoder=_schedule_geocoder(), router=FakeRouter([SUBWAY]))
    plan = await svc.review_schedule(events, start_from="없는집")
    assert "없는역" in plan.unresolved and "없는집" in plan.unresolved
    assert plan.items[0].leg is None  # 해소 못 한 장소는 구간 없음


async def test_review_schedule_unresolved_fills_message():
    # 정상(status=ok) 응답이라도 특정 못 한 장소가 있으면 왜 빠졌는지 message로 안내(R1 발견 1).
    # 호스트가 일정 제목에서 "신도림"·"친구" 같은 place를 넘겨 지오코딩 실패하는 최빈 케이스.
    events = [
        ScheduleEvent(title="신도림 약속", place="신도림", start=datetime(2026, 6, 30, 13, 0)),
        ScheduleEvent(title="친구 약속", place="친구", start=datetime(2026, 6, 30, 17, 0)),
    ]
    svc = _service(geocoder=_schedule_geocoder(), router=FakeRouter([SUBWAY]))
    plan = await svc.review_schedule(events)
    assert plan.status == "ok"
    assert "신도림" in plan.unresolved and "친구" in plan.unresolved
    assert plan.message is not None
    assert "신도림" in plan.message and "친구" in plan.message


async def test_review_schedule_all_resolved_no_message():
    # 특정 실패가 없으면 기존대로 message=None(불필요한 안내 없음).
    events = [
        ScheduleEvent(title="신림 미팅", place="신림역",
                      start=datetime(2026, 6, 30, 13, 0), end=datetime(2026, 6, 30, 14, 0)),
        ScheduleEvent(title="판교 미팅", place="판교역", start=datetime(2026, 6, 30, 17, 0)),
    ]
    svc = _service(geocoder=_schedule_geocoder(), router=FakeRouter([SUBWAY]))
    plan = await svc.review_schedule(events, start_from="집")
    assert plan.unresolved == [] and plan.message is None


async def test_review_schedule_geocode_memoized():
    # 같은 장소(start_from=신림역 + 이벤트 신림역) dedupe → 1콜, 재호출은 캐시 히트 → 여전히 1콜
    geo = _schedule_geocoder()
    events = [ScheduleEvent(title="x", place="신림역", start=datetime(2026, 6, 30, 13, 0))]
    svc = _service(geocoder=geo, router=FakeRouter([SUBWAY]))
    await svc.review_schedule(events, start_from="신림역")
    await svc.review_schedule(events, start_from="신림역")  # 두 번째는 프로세스 캐시 히트
    assert geo.calls["신림역"] == 1


# --- find_available_slot (빈 시간) ---
async def test_find_slot_between_events():
    events = [
        ScheduleEvent(title="강남", place="강남역",
                      start=datetime(2026, 6, 30, 11, 0), end=datetime(2026, 6, 30, 11, 30)),
        ScheduleEvent(title="판교", place="판교역", start=datetime(2026, 6, 30, 17, 0)),
    ]
    svc = _service(geocoder=_schedule_geocoder(), router=FakeRouter([SUBWAY]))  # in/out 각 19분, 환승1
    res = await svc.find_available_slot("신림역", 60, events=events)
    assert res.place is not None and len(res.slots) == 1
    # start = 11:30 + 19 + 8 = 11:57 ; end = 17:00 − 19 − 8 = 16:33
    assert res.slots[0].start == datetime(2026, 6, 30, 11, 57)
    assert res.slots[0].end == datetime(2026, 6, 30, 16, 33)
    assert res.briefing is not None and "비어 있어요" in res.briefing


async def test_find_slot_no_slots_has_no_briefing():
    # 슬롯이 없으면 비서 문장을 채우지 않는다(기존 message가 사유를 담당).
    res = await _service().find_available_slot("신림역", 60, events=None)
    assert res.briefing is None


async def test_find_slot_no_events_need_events():
    res = await _service().find_available_slot("신림역", 60, events=None)
    assert res.status == "need_events" and res.slots == []


async def test_find_slot_unresolved_place():
    events = [
        ScheduleEvent(title="강남", place="강남역",
                      start=datetime(2026, 6, 30, 11, 0), end=datetime(2026, 6, 30, 11, 30)),
        ScheduleEvent(title="판교", place="판교역", start=datetime(2026, 6, 30, 17, 0)),
    ]
    svc = _service(geocoder=_schedule_geocoder(), router=FakeRouter([SUBWAY]))
    res = await svc.find_available_slot("없는장소", 60, events=events)
    assert "없는장소" in res.unresolved and res.slots == []


async def test_find_slot_nonpositive_duration_rejected():
    # duration<=0은 무의미 → 빈 슬롯 + 안내 message, 지오코딩도 안 함(발견 6 입력 검증).
    events = [
        ScheduleEvent(title="강남", place="강남역",
                      start=datetime(2026, 6, 30, 11, 0), end=datetime(2026, 6, 30, 11, 30)),
        ScheduleEvent(title="판교", place="판교역", start=datetime(2026, 6, 30, 17, 0)),
    ]
    geo = _schedule_geocoder()
    res = await _service(geocoder=geo, router=FakeRouter([SUBWAY])).find_available_slot(
        "신림역", 0, events=events
    )
    assert res.slots == [] and res.message
    assert geo.calls == {}  # duration 검증이 먼저 → 외부 호출 안 함


async def test_find_slot_placeless_event_notes_limitation():
    # 장소 없는 선행 일정이 있으면 그 구간은 계산 못 함 → 이유를 message로 안내(발견 7).
    events = [
        ScheduleEvent(title="집중근무",  # 장소 없음(시간 블록)
                      start=datetime(2026, 6, 30, 10, 0), end=datetime(2026, 6, 30, 12, 0)),
        ScheduleEvent(title="판교", place="판교역", start=datetime(2026, 6, 30, 17, 0)),
    ]
    svc = _service(geocoder=_schedule_geocoder(), router=FakeRouter([SUBWAY]))
    res = await svc.find_available_slot("신림역", 60, events=events)
    assert res.message  # 조용한 빈 배열이 아니라 이유를 알린다


async def test_find_slot_missing_end_notes_limitation():
    # 종료 시각(end) 없는 선행 일정은 빈틈의 시작 경계를 못 잡아 계산에서 빠진다 →
    # 조용한 빈 배열 대신 '종료 시각을 알려달라'고 안내(호스트 LLM이 되묻거나 채워 재호출).
    # 사용자가 "10시 신림·1시 강남·5시 판교"처럼 시작만 말하는 최빈 케이스(발견 12).
    events = [
        ScheduleEvent(title="신림 약속", place="신림역", start=datetime(2026, 6, 30, 10, 0)),
        ScheduleEvent(title="강남 미팅", place="강남역", start=datetime(2026, 6, 30, 13, 0)),
        ScheduleEvent(title="판교 일정", place="판교역", start=datetime(2026, 6, 30, 17, 0)),
    ]
    svc = _service(geocoder=_schedule_geocoder(), router=FakeRouter([SUBWAY]))
    res = await svc.find_available_slot("강남역", 60, events=events)
    assert res.slots == []
    assert res.message and "종료" in res.message  # 침묵하지 않고 이유를 안내


async def test_find_slot_unresolved_event_place_notes_limitation():
    # 일정에 장소 문자열은 있으나 좌표를 특정 못 하면 그 앞뒤 구간이 조용히 빠진다 →
    # 침묵 대신 이유를 message로 안내(R1 발견 1의 find_available_slot 대응).
    events = [
        ScheduleEvent(title="강남", place="강남역",
                      start=datetime(2026, 6, 30, 11, 0), end=datetime(2026, 6, 30, 11, 30)),
        ScheduleEvent(title="친구 약속", place="친구",
                      start=datetime(2026, 6, 30, 13, 0), end=datetime(2026, 6, 30, 13, 30)),
        ScheduleEvent(title="판교", place="판교역", start=datetime(2026, 6, 30, 17, 0)),
    ]
    svc = _service(geocoder=_schedule_geocoder(), router=FakeRouter([SUBWAY]))
    res = await svc.find_available_slot("신림역", 60, events=events)
    assert res.message and "친구" in res.message


class CoordAwareRouter:
    """ODsay처럼 출발=도착 좌표면 빈 결과, 그 외엔 주어진 경로를 준다(동일장소 재현용)."""

    def __init__(self, routes):
        self.routes = routes

    async def search_routes(self, sx, sy, ex, ey, *, search_path_type=0):
        return [] if (sx, sy) == (ex, ey) else self.routes


async def test_find_slot_when_place_equals_event_location():
    # 찾는 장소가 앞/뒤 일정과 같은 좌표면 ODsay가 빈 결과 → 이동 0분으로 단락해야 슬롯이 산다(발견 9).
    events = [
        ScheduleEvent(title="강남", place="강남역",
                      start=datetime(2026, 6, 30, 11, 0), end=datetime(2026, 6, 30, 11, 30)),
        ScheduleEvent(title="판교", place="판교역", start=datetime(2026, 6, 30, 17, 0)),
    ]
    svc = _service(geocoder=_schedule_geocoder(), router=CoordAwareRouter([SUBWAY]))
    res = await svc.find_available_slot("강남역", 60, events=events)
    assert len(res.slots) == 1
    # in=강남→강남 0분(버퍼 base 5) → start 11:30+0+5 ; out=강남→판교 19분·환승1(버퍼 8) → end 17:00−19−8
    assert res.slots[0].start == datetime(2026, 6, 30, 11, 35)
    assert res.slots[0].end == datetime(2026, 6, 30, 16, 33)


# --- CalendarSource seam (ADR-025 ⓑ) — events 인자 미제공 시 주입된 소스가 채운다 ---
async def test_manual_calendar_source_returns_events():
    events = [ScheduleEvent(title="A", place="신림역", start=datetime(2026, 6, 30, 13, 0))]
    src = ManualCalendarSource(events)
    assert await src.fetch_events() == events
    assert await src.fetch_events(day=None) == events  # day는 무시하는 어댑터


async def test_review_schedule_uses_calendar_source_when_no_events():
    # events 미제공이어도 주입된 CalendarSource가 채우면 need_events 대신 타임라인을 낸다.
    events = [
        ScheduleEvent(title="신림 미팅", place="신림역",
                      start=datetime(2026, 6, 30, 13, 0), end=datetime(2026, 6, 30, 14, 0)),
        ScheduleEvent(title="판교 미팅", place="판교역", start=datetime(2026, 6, 30, 17, 0)),
    ]
    svc = _service(
        geocoder=_schedule_geocoder(), router=FakeRouter([SUBWAY]),
        calendar_source=ManualCalendarSource(events),
    )
    plan = await svc.review_schedule(None, start_from="집")
    assert plan.status == "ok" and len(plan.items) == 2
    assert [t.kind.value for t in plan.timeline] == ["travel", "schedule", "travel", "schedule"]


async def test_review_schedule_merges_events_with_source():
    # ADR-027 ⓓ: events + 캘린더를 병합(배타 아님). 다른 일정이면 둘 다 시간순으로 나온다.
    passed = [ScheduleEvent(title="신림 미팅", place="신림역", start=datetime(2026, 6, 30, 13, 0))]
    src_events = [ScheduleEvent(title="딴 일정", place="강남역", start=datetime(2026, 6, 30, 15, 0))]
    svc = _service(
        geocoder=_schedule_geocoder(), router=FakeRouter([SUBWAY]),
        calendar_source=ManualCalendarSource(src_events),
    )
    plan = await svc.review_schedule(passed, start_from="집")
    assert [it.title for it in plan.items] == ["신림 미팅", "딴 일정"]  # 13:00, 15:00 병합


async def test_review_schedule_merge_dedups_title_and_start():
    # 제목+시작 완전 일치는 중복 제거(manual 우선). 캘린더의 같은 일정은 한 번만.
    passed = [ScheduleEvent(title="신림 미팅", place="신림역", start=datetime(2026, 6, 30, 13, 0))]
    src = [ScheduleEvent(title="신림 미팅", place="신림역", start=datetime(2026, 6, 30, 13, 0))]
    svc = _service(
        geocoder=_schedule_geocoder(), router=FakeRouter([SUBWAY]),
        calendar_source=ManualCalendarSource(src),
    )
    plan = await svc.review_schedule(passed, start_from="집")
    assert [it.title for it in plan.items] == ["신림 미팅"]  # 중복 1건만


# --- _merge_events dedup 규칙 (순수) ---------------------------------------------


def test_merge_drops_time_only_with_same_start_as_manual():
    manual = [ScheduleEvent(title="회의", place="강남역", start=datetime(2026, 6, 30, 13, 0))]
    calendar = [ScheduleEvent(title=None, place=None,
                              start=datetime(2026, 6, 30, 13, 0), end=datetime(2026, 6, 30, 14, 0))]
    merged = _merge_events(manual, calendar)
    assert len(merged) == 1 and merged[0].title == "회의"  # time-only drop(manual 우선)


def test_merge_augments_manual_place_from_calendar():
    manual = [ScheduleEvent(title="회의", place=None, start=datetime(2026, 6, 30, 13, 0))]  # 장소 없음
    calendar = [ScheduleEvent(title="회의", place="강남역", start=datetime(2026, 6, 30, 13, 0))]
    merged = _merge_events(manual, calendar)
    assert len(merged) == 1 and merged[0].place == "강남역"  # 같은 일정 → 캘린더 장소 보강


def test_merge_keeps_time_only_at_distinct_start():
    manual = [ScheduleEvent(title="회의", place="강남역", start=datetime(2026, 6, 30, 13, 0))]
    calendar = [ScheduleEvent(title=None, place=None,
                              start=datetime(2026, 6, 30, 15, 0), end=datetime(2026, 6, 30, 16, 0))]
    merged = _merge_events(manual, calendar)
    assert [e.title for e in merged] == ["회의", None]  # 다른 시각 time-only는 busy로 유지


async def test_review_nudges_registration_for_titleless_events():
    # time-only busy(제목·장소 없음)가 있으면 등록 넛지 메시지(결정 ③).
    events = [ScheduleEvent(title=None, place=None,
                            start=datetime(2026, 6, 30, 13, 0), end=datetime(2026, 6, 30, 14, 0))]
    plan = await _service().review_schedule(events)
    assert plan.status == "ok" and "등록" in (plan.message or "")


async def test_find_slot_uses_calendar_source_when_no_events():
    # find_available_slot도 동일 dual source — events 미제공 시 소스에서 채워 계산한다.
    events = [
        ScheduleEvent(title="신림", place="신림역",
                      start=datetime(2026, 6, 30, 10, 0), end=datetime(2026, 6, 30, 11, 0)),
        ScheduleEvent(title="판교", place="판교역", start=datetime(2026, 6, 30, 17, 0)),
    ]
    svc = _service(
        geocoder=_schedule_geocoder(), router=FakeRouter([SUBWAY]),
        calendar_source=ManualCalendarSource(events),
    )
    res = await svc.find_available_slot("강남역", 60, events=None)
    assert res.status == "ok"  # need_events가 아니라 실제 계산
    assert res.place is not None and res.place.name == "강남역"


# --- review_schedule date 파라미터 → CalendarSource 조회 날짜(C2 ③) -------------
class _SpyCalendarSource:
    """fetch_events에 넘어온 day를 기록하는 스파이(date 스레딩·events 우선 계약 검증용)."""

    def __init__(self, events):
        self._events = events
        self.days = []

    async def fetch_events(self, day=None):
        self.days.append(day)
        return self._events


def _spy_svc(spy):
    return _service(geocoder=_schedule_geocoder(), router=FakeRouter([SUBWAY]), calendar_source=spy)


async def test_review_schedule_threads_date_to_calendar_source():
    events = [ScheduleEvent(title="신림", place="신림역",
                            start=datetime(2026, 6, 30, 13, 0), end=datetime(2026, 6, 30, 14, 0))]
    spy = _SpyCalendarSource(events)
    await _spy_svc(spy).review_schedule(None, start_from="집", date=date(2026, 7, 10))
    assert spy.days == [date(2026, 7, 10)]  # 지정 날짜가 소스로 그대로 전달


async def test_review_schedule_date_defaults_none_to_source():
    events = [ScheduleEvent(title="신림", place="신림역",
                            start=datetime(2026, 6, 30, 13, 0), end=datetime(2026, 6, 30, 14, 0))]
    spy = _SpyCalendarSource(events)
    await _spy_svc(spy).review_schedule(None, start_from="집")
    assert spy.days == [None]  # 미지정 → 소스가 오늘로 기본 처리(day=None)


async def test_review_schedule_merges_source_even_with_explicit_events():
    # ADR-027 ⓓ: events가 있어도 소스를 조회해 병합한다(date 전달). 배타→병합 동작 변경.
    passed = [ScheduleEvent(title="신림 미팅", place="신림역", start=datetime(2026, 6, 30, 13, 0))]
    spy = _SpyCalendarSource(
        [ScheduleEvent(title="딴 일정", place="강남역", start=datetime(2026, 6, 30, 15, 0))]
    )
    plan = await _spy_svc(spy).review_schedule(passed, date=date(2026, 7, 10))
    assert spy.days == [date(2026, 7, 10)]  # 병합 위해 소스 조회(지정 날짜)
    assert [it.title for it in plan.items] == ["신림 미팅", "딴 일정"]


async def test_find_slot_threads_date_to_calendar_source():
    # find_available_slot도 review_schedule과 동일 규칙 — date를 소스 조회 날짜로 전달.
    events = [
        ScheduleEvent(title="신림", place="신림역",
                      start=datetime(2026, 6, 30, 10, 0), end=datetime(2026, 6, 30, 11, 0)),
        ScheduleEvent(title="판교", place="판교역", start=datetime(2026, 6, 30, 17, 0)),
    ]
    spy = _SpyCalendarSource(events)
    await _spy_svc(spy).find_available_slot("강남역", 60, events=None, date=date(2026, 7, 10))
    assert spy.days == [date(2026, 7, 10)]


async def test_find_slot_date_defaults_none_to_source():
    events = [
        ScheduleEvent(title="신림", place="신림역",
                      start=datetime(2026, 6, 30, 10, 0), end=datetime(2026, 6, 30, 11, 0)),
        ScheduleEvent(title="판교", place="판교역", start=datetime(2026, 6, 30, 17, 0)),
    ]
    spy = _SpyCalendarSource(events)
    await _spy_svc(spy).find_available_slot("강남역", 60, events=None)
    assert spy.days == [None]  # 미지정 → 오늘(소스 기본)


async def test_find_slot_merges_source_even_with_explicit_events():
    # ADR-027 ⓓ: find_available_slot도 events+소스 병합(소스 조회). 소스 일정은 창 밖(20:00)이라 무영향.
    events = [
        ScheduleEvent(title="신림", place="신림역",
                      start=datetime(2026, 6, 30, 10, 0), end=datetime(2026, 6, 30, 11, 0)),
        ScheduleEvent(title="판교", place="판교역", start=datetime(2026, 6, 30, 17, 0)),
    ]
    spy = _SpyCalendarSource([ScheduleEvent(title="딴거", place="강남역", start=datetime(2026, 6, 30, 20, 0))])
    res = await _spy_svc(spy).find_available_slot("강남역", 60, events=events, date=date(2026, 7, 10))
    assert spy.days == [date(2026, 7, 10)]  # 병합 위해 소스 조회
    assert res.status == "ok"


async def test_find_slot_placeless_busy_blocks_slot():
    # placeless(제목·장소 없는) busy 일정이라도 start/end 있으면 슬롯을 막는다(결정 ③).
    events = [
        ScheduleEvent(title="신림", place="신림역",
                      start=datetime(2026, 6, 30, 10, 0), end=datetime(2026, 6, 30, 11, 0)),
        ScheduleEvent(title="판교", place="판교역", start=datetime(2026, 6, 30, 17, 0)),
        # 12:00~16:00 통째로 막는 placeless busy(장소 없음) → 그 사이 60분 창이 사라져야 한다.
        ScheduleEvent(title=None, place=None,
                      start=datetime(2026, 6, 30, 12, 0), end=datetime(2026, 6, 30, 16, 0)),
    ]
    svc = _service(geocoder=_schedule_geocoder(), router=FakeRouter([SUBWAY]))
    res = await svc.find_available_slot("강남역", 60, events=events)
    # busy가 없었다면 11:00~17:00 큰 창이 있으나, 12~16 busy로 조각나 60분이 안 남는다.
    for s in res.slots:
        assert not (s.start < datetime(2026, 6, 30, 16, 0) and s.end > datetime(2026, 6, 30, 12, 0))


# --- create_calendar_event (D3, ②) -------------------------------------------

# 모호(단일특정 실패) 케이스용: 같은 이름 두 곳, 좌표가 멀어 클러스터 2개 → candidates.
CITYHALL_A = PlaceRef(name="시청역", x=126.9784, y=37.5665)
CITYHALL_B = PlaceRef(name="시청역", x=129.0756, y=35.1796)


async def test_create_event_geocodes_place_and_attaches_coords():
    writer = FakeWriter()
    svc = _service(geocoder=FakeGeocoder({"강남역": [GANGNAM]}), calendar_writer=writer)
    res = await svc.create_calendar_event(
        "강남 미팅", datetime(2026, 7, 8, 14, 0), place="강남역"
    )
    assert res.status == "created" and res.event_id == "EVID-1"
    assert res.name_only is False and res.place is not None and res.place.name == "강남역"
    loc = writer.created[0]["location"]  # 좌표까지 붙여 등록(PlaceRef y=위도→lat)
    assert loc.latitude == GANGNAM.y and loc.longitude == GANGNAM.x


async def test_create_event_default_end_plus_one_hour():
    writer = FakeWriter()
    svc = _service(calendar_writer=writer)
    await svc.create_calendar_event("약속", datetime(2026, 7, 8, 14, 0))  # end 미제공
    c = writer.created[0]
    assert c["end"] == datetime(2026, 7, 8, 15, 0)  # +1h


async def test_create_event_placeless_accepted():
    writer = FakeWriter()
    svc = _service(calendar_writer=writer)
    res = await svc.create_calendar_event("무장소 약속", datetime(2026, 7, 8, 14, 0))
    assert res.status == "created"
    assert writer.created[0]["location"] is None  # 무장소 수용


async def test_create_event_defaults_title_from_place_when_omitted():
    # 제목 미제공 시 되묻지 않고 장소 기반 기본 제목 사용(ADR-028 ② UX).
    writer = FakeWriter()
    svc = _service(geocoder=FakeGeocoder({"강남역": [GANGNAM]}), calendar_writer=writer)
    res = await svc.create_calendar_event(None, datetime(2026, 7, 8, 14, 0), place="강남역")
    assert res.status == "created"
    assert res.title == "강남역 약속"
    assert writer.created[0]["title"] == "강남역 약속"


async def test_create_event_defaults_title_placeless_when_omitted():
    # 장소도 없고 제목도 없으면(빈 문자열 포함) "약속".
    writer = FakeWriter()
    svc = _service(calendar_writer=writer)
    res = await svc.create_calendar_event("", datetime(2026, 7, 8, 14, 0))
    assert res.status == "created"
    assert res.title == "약속"


async def test_create_event_ambiguous_place_registers_name_only_with_candidates():
    writer = FakeWriter()
    svc = _service(
        geocoder=FakeGeocoder({"시청역": [CITYHALL_A, CITYHALL_B]}), calendar_writer=writer
    )
    res = await svc.create_calendar_event("회의", datetime(2026, 7, 8, 14, 0), place="시청역")
    assert res.status == "created"  # 등록은 성공(②)
    assert res.name_only is True and len(res.candidates) >= 2  # 후보 안내
    loc = writer.created[0]["location"]
    assert loc.name == "시청역" and loc.latitude is None  # 이름만(좌표 없음)


async def test_create_event_not_linked_returns_status():
    svc = _service(calendar_writer=FakeWriter(not_linked=True))
    res = await svc.create_calendar_event("약속", datetime(2026, 7, 8, 14, 0))
    assert res.status == "not_linked" and res.event_id is None


async def test_create_event_no_writer_returns_not_linked():
    # 익명/미배선(writer 없음) — 방어적으로 not_linked(도구는 auth build에만 노출).
    res = await _service().create_calendar_event("약속", datetime(2026, 7, 8, 14, 0))
    assert res.status == "not_linked"


async def test_create_event_passes_reminders_to_writer():
    # 이동/출발 일정 등록 시 reminders=[0](출발 알림)이 writer까지 전달된다(알림 갭 보완).
    writer = FakeWriter()
    svc = _service(calendar_writer=writer)
    await svc.create_calendar_event(
        "이동: 양천도서관 → 잠실역", datetime(2026, 7, 10, 13, 55), reminders=[0]
    )
    assert writer.created[0]["reminders"] == [0]


async def test_create_event_no_reminders_by_default():
    # 일반 약속(reminders 미제공)은 알림 없음(None) — 기본 동작 유지.
    writer = FakeWriter()
    svc = _service(calendar_writer=writer)
    await svc.create_calendar_event("약속", datetime(2026, 7, 8, 14, 0))
    assert writer.created[0]["reminders"] is None


async def test_create_event_passes_memo_to_writer():
    # 이동 일정 경로를 memo로 넘기면 writer의 description으로 전달된다(상세 화면 노출용).
    writer = FakeWriter()
    svc = _service(calendar_writer=writer)
    await svc.create_calendar_event(
        "이동: 집 → 강남역", datetime(2026, 7, 8, 13, 0), memo="🚇 집 -[2호선]- 강남"
    )
    assert writer.created[0]["description"] == "🚇 집 -[2호선]- 강남"


async def test_create_event_no_memo_leaves_description_none():
    writer = FakeWriter()
    svc = _service(calendar_writer=writer)
    await svc.create_calendar_event("약속", datetime(2026, 7, 8, 14, 0))
    assert writer.created[0]["description"] is None


async def test_create_event_kind_travel_flags_writer():
    # kind="travel" → writer에 is_travel=True 전달(태그 주입은 writer 몫). review가 이 태그로
    # 이동 일정을 제외해 "이동의 이동" 계산을 막는다(ADR-028 ①, 사용자 합의).
    writer = FakeWriter()
    svc = _service(calendar_writer=writer)
    await svc.create_calendar_event(
        "이동: 집 → 강남역", datetime(2026, 7, 8, 13, 0), kind="travel"
    )
    assert writer.created[0]["is_travel"] is True


async def test_create_event_default_kind_is_appointment():
    # kind 미지정(기본 appointment) → is_travel=False(일반 약속은 review에 노출·기존 계약 불변).
    writer = FakeWriter()
    svc = _service(calendar_writer=writer)
    await svc.create_calendar_event("약속", datetime(2026, 7, 8, 14, 0))
    assert writer.created[0]["is_travel"] is False


# --- sync_travel_blocks (D4) — review와 동일 leg 계산 → travel block upsert -------------


async def test_sync_builds_travel_blocks_from_legs():
    writer = FakeWriter()
    events = [
        ScheduleEvent(title="신림 미팅", place="신림역",
                      start=datetime(2026, 6, 30, 13, 0), end=datetime(2026, 6, 30, 14, 0)),
        ScheduleEvent(title="판교 미팅", place="판교역", start=datetime(2026, 6, 30, 17, 0)),
    ]
    svc = _service(
        geocoder=_schedule_geocoder(), router=FakeRouter([SUBWAY]), calendar_writer=writer
    )
    res = await svc.sync_travel_blocks(events, start_from="집")
    assert res.status == "synced" and res.created == 2
    assert len(writer.upserted) == 2  # 집→신림, 신림→판교
    b0 = writer.upserted[0]
    assert b0.title == "이동: 집 → 신림역"
    assert b0.depart == datetime(2026, 6, 30, 12, 33)  # review와 동일 역산(19+8 버퍼)
    assert b0.arrive == datetime(2026, 6, 30, 13, 0)
    assert b0.target_title == "신림 미팅" and b0.target_start == datetime(2026, 6, 30, 13, 0)
    assert b0.place.name == "신림역" and b0.reminders == [0]
    assert b0.route_summary == "신정 -[수도권 2호선]- 신도림"
    assert "동기화" in res.briefing


async def test_sync_first_leg_skipped_without_start_from():
    # start_from 없으면 첫 일정까지의 구간이 없다 → 그 travel block 미생성(신림→판교만).
    writer = FakeWriter()
    events = [
        ScheduleEvent(title="신림 미팅", place="신림역", start=datetime(2026, 6, 30, 13, 0)),
        ScheduleEvent(title="판교 미팅", place="판교역", start=datetime(2026, 6, 30, 17, 0)),
    ]
    svc = _service(
        geocoder=_schedule_geocoder(), router=FakeRouter([SUBWAY]), calendar_writer=writer
    )
    await svc.sync_travel_blocks(events)  # start_from 없음
    assert [b.title for b in writer.upserted] == ["이동: 신림역 → 판교역"]


async def test_sync_no_writer_not_linked():
    events = [ScheduleEvent(title="x", place="신림역", start=datetime(2026, 6, 30, 13, 0))]
    res = await _service().sync_travel_blocks(events)  # writer 없음
    assert res.status == "not_linked"


async def test_sync_no_events_need_events():
    res = await _service(calendar_writer=FakeWriter()).sync_travel_blocks(None)
    assert res.status == "need_events"


async def test_sync_does_not_merge_events_exclusive():
    # write 도구(D4) 계약 불변: sync는 병합 안 함 — events 명시 시 소스 미조회(merge=False).
    spy = _SpyCalendarSource(
        [ScheduleEvent(title="소스일정", place="강남역", start=datetime(2026, 6, 30, 15, 0))]
    )
    events = [
        ScheduleEvent(title="신림 미팅", place="신림역",
                      start=datetime(2026, 6, 30, 13, 0), end=datetime(2026, 6, 30, 14, 0)),
        ScheduleEvent(title="판교 미팅", place="판교역", start=datetime(2026, 6, 30, 17, 0)),
    ]
    writer = FakeWriter()
    svc = _service(
        geocoder=_schedule_geocoder(), router=FakeRouter([SUBWAY]),
        calendar_source=spy, calendar_writer=writer,
    )
    await svc.sync_travel_blocks(events, start_from="집")
    assert spy.days == []  # 소스 미조회(병합 안 함 — D4 pre-D5 계약)
    assert all("강남" not in b.title for b in writer.upserted)  # 소스 일정은 블록에 없음


async def test_sync_writer_not_linked_returns_status():
    writer = FakeWriter(not_linked=True)
    events = [
        ScheduleEvent(title="신림 미팅", place="신림역",
                      start=datetime(2026, 6, 30, 13, 0), end=datetime(2026, 6, 30, 14, 0)),
        ScheduleEvent(title="판교 미팅", place="판교역", start=datetime(2026, 6, 30, 17, 0)),
    ]
    svc = _service(
        geocoder=_schedule_geocoder(), router=FakeRouter([SUBWAY]), calendar_writer=writer
    )
    res = await svc.sync_travel_blocks(events, start_from="집")
    assert res.status == "not_linked"


# --- plan_route_schedule (E1, ADR-030) ---
# 콜리니어 A(127.00)-B(127.05)-C(127.10): 하버사인 top-1 = A→B→C(단조).
RP_A = PlaceRef(name="A역", x=127.00, y=37.50)
RP_B = PlaceRef(name="B역", x=127.05, y=37.50)
RP_C = PlaceRef(name="C역", x=127.10, y=37.50)
RP_HOME = PlaceRef(name="집출발", x=126.99, y=37.50)


def _route_geocoder(mapping=None):
    return FakeGeocoder(mapping or {"A역": [RP_A], "B역": [RP_B], "C역": [RP_C]})


class CoordRouter:
    """좌표쌍마다 다른 경로를 돌려주는 라우터 — 실측이 하버사인 순위를 뒤집는지 검증용."""

    def __init__(self, by_pair=None, default=None):
        self.by_pair = by_pair or {}  # (sx,sy,ex,ey) → routes
        self.default = default if default is not None else [SUBWAY]
        self.calls = []

    async def search_routes(self, sx, sy, ex, ey, *, search_path_type=0):
        self.calls.append((sx, sy, ex, ey))
        return self.by_pair.get((sx, sy, ex, ey), self.default)


def _leg(mins, mode="subway"):
    return RouteInput(mode=mode, total_time_min=mins, walk_min=5, transfer_count=0,
                      path_summary=f"경로 {mins}분")


async def test_route_happy_path_orders_and_timeline():
    visits = [RouteVisit(place="A역"), RouteVisit(place="B역"), RouteVisit(place="C역")]
    svc = _service(geocoder=_route_geocoder(), router=CoordRouter(default=[_leg(19)]))
    plan = await svc.plan_route_schedule(visits)
    assert plan.status == "ok"
    assert plan.visit_order == ["A역", "B역", "C역"]  # 하버사인 최단(콜리니어)
    # 출발지 없음 → 첫 방문은 이동 없이 시작: [schedule, travel, schedule, travel, schedule]
    assert [t.kind.value for t in plan.timeline] == [
        "schedule", "travel", "schedule", "travel", "schedule"
    ]
    assert plan.total_travel_min == 38  # 19 + 19
    assert len(plan.calendar_suggestions) == 3
    assert plan.disclaimer == ROUTE_DISCLAIMER
    # 이동 칸은 RouteOption 조립(path_summary 스레딩)
    tv = plan.timeline[1]
    assert tv.kind.value == "travel" and tv.leg is not None
    assert tv.leg.path_summary == "경로 19분"


async def test_route_measured_travel_overrides_heuristic_order():
    # 하버사인 top-1은 A→B→C지만 실측상 A→C→B가 훨씬 짧으면 순서가 뒤집힌다(ADR-030 ⓐ).
    by_pair = {
        (RP_A.x, RP_A.y, RP_C.x, RP_C.y): [_leg(5)],   # A→C 5분
        (RP_C.x, RP_C.y, RP_B.x, RP_B.y): [_leg(5)],   # C→B 5분
        (RP_A.x, RP_A.y, RP_B.x, RP_B.y): [_leg(40)],  # A→B 40분
        (RP_B.x, RP_B.y, RP_C.x, RP_C.y): [_leg(40)],  # B→C 40분
        (RP_B.x, RP_B.y, RP_A.x, RP_A.y): [_leg(40)],  # B→A 40분
    }
    svc = _service(geocoder=_route_geocoder(), router=CoordRouter(by_pair, default=[_leg(99)]))
    plan = await svc.plan_route_schedule(
        [RouteVisit(place="A역"), RouteVisit(place="B역"), RouteVisit(place="C역")]
    )
    assert plan.visit_order == ["A역", "C역", "B역"]
    assert plan.total_travel_min == 10  # 5 + 5


async def test_route_need_places_no_external_calls():
    geo = _route_geocoder()
    router = CoordRouter()
    svc = _service(geocoder=geo, router=router)
    plan = await svc.plan_route_schedule([RouteVisit(place="A역")])
    assert plan.status == "need_places"
    assert geo.calls == {} and router.calls == []  # 개수 검증은 외부 콜 0


async def test_route_too_many_places_no_external_calls():
    geo = _route_geocoder()
    router = CoordRouter()
    svc = _service(geocoder=geo, router=router)
    visits = [RouteVisit(place=f"장소{i}") for i in range(7)]
    plan = await svc.plan_route_schedule(visits)
    assert plan.status == "too_many_places"
    assert geo.calls == {} and router.calls == []


async def test_route_unresolved_returns_candidates_no_plan():
    # 한 곳이라도 단일특정 실패 → 부분 계획 없이 되묻기(ADR-030 ⓔ).
    geo = _route_geocoder({"A역": [RP_A], "시청역": [CITYHALL_SEOUL, CITYHALL_BUSAN]})
    router = CoordRouter()
    svc = _service(geocoder=geo, router=router)
    plan = await svc.plan_route_schedule([RouteVisit(place="A역"), RouteVisit(place="시청역")])
    assert plan.status == "unresolved"
    assert "시청역" in plan.unresolved
    assert plan.candidates["시청역"] and len(plan.candidates["시청역"]) <= 3
    assert plan.timeline == []  # 부분 계획 없음
    assert router.calls == []  # 순서 탐색·실측 진입 안 함


async def test_route_unanchored_hides_depart_at():
    # 시간 제약(depart_at·finish_by) 없으면 절대 출발시각을 노출하지 않는다 — 근거 없는 시각 단정 회피.
    # (동선·소요시간만 물은 질문에 now를 날조해 자정 넘김 타임라인을 만들던 문제를 차단.)
    svc = _service(geocoder=_route_geocoder(), router=CoordRouter(default=[_leg(19)]))
    plan = await svc.plan_route_schedule([RouteVisit(place="A역"), RouteVisit(place="B역")])
    assert plan.depart_at is None
    assert "나서면" not in (plan.briefing or "")


async def test_route_unanchored_display_omits_clock_and_stay():
    # 시간 제약 없으면 display에 HH:MM 시각·체류·여유 없이 순서+구간 소요만 + 안내 문구.
    svc = _service(geocoder=_route_geocoder(), router=CoordRouter(default=[_leg(19)]))
    plan = await svc.plan_route_schedule([RouteVisit(place="A역"), RouteVisit(place="B역")])
    assert re.search(r"\d\d:\d\d", plan.display or "") is None  # 절대 시각 없음
    assert "· 여유" not in plan.display  # 이동 행 여유 표기 없음(안내 문구의 '도착·여유'와 구분)
    assert "체류 ~" not in plan.display  # 방문 체류창 없음
    assert "출발 시각을 알려주시면" in plan.display
    assert "약 19분" in plan.display  # 구간 소요는 유지


async def test_route_anchored_shows_clock_times():
    # depart_at을 주면 절대 시각 타임라인 복원(기존 동작 — 시각 근거가 생김).
    svc = _service(geocoder=_route_geocoder(), router=CoordRouter(default=[_leg(19)]))
    plan = await svc.plan_route_schedule(
        [RouteVisit(place="A역"), RouteVisit(place="B역")], depart_at=CLOCK
    )
    assert plan.depart_at == CLOCK
    assert re.search(r"\d\d:\d\d", plan.display or "") is not None


async def test_route_finish_by_exceeded_infeasible():
    # 체류 큰 방문 + 짧은 finish_by → 종료가 목표를 넘겨 feasible False + 안내.
    visits = [RouteVisit(place="A역", stay_minutes=120), RouteVisit(place="B역", stay_minutes=120)]
    svc = _service(geocoder=_route_geocoder(), router=CoordRouter(default=[_leg(19)]))
    plan = await svc.plan_route_schedule(
        visits, depart_at=CLOCK, finish_by=datetime(2026, 6, 29, 21, 0)
    )
    assert plan.feasible is False
    assert plan.message is not None


async def test_route_calendar_suggestions_match_stay_windows():
    visits = [RouteVisit(place="A역", stay_minutes=30), RouteVisit(place="B역", stay_minutes=45)]
    svc = _service(geocoder=_route_geocoder(), router=CoordRouter(default=[_leg(19)]))
    plan = await svc.plan_route_schedule(visits, depart_at=CLOCK)
    # 각 방문 = schedule 타임라인의 체류창과 calendar_suggestion이 일치
    schedules = [t for t in plan.timeline if t.kind.value == "schedule"]
    assert len(plan.calendar_suggestions) == len(schedules) == 2
    for cs, sc in zip(plan.calendar_suggestions, schedules):
        assert cs.start == sc.start and cs.end == sc.end


async def test_route_geocoding_deduped_across_start_from():
    # start_from == 방문 장소면 지오코딩 1회(dedup + 메모이즈).
    geo = _route_geocoder({"A역": [RP_A], "B역": [RP_B]})
    svc = _service(geocoder=geo, router=CoordRouter(default=[_leg(19)]))
    await svc.plan_route_schedule(
        [RouteVisit(place="A역"), RouteVisit(place="B역")], start_from="A역"
    )
    assert geo.calls["A역"] == 1


async def test_route_with_start_and_end_anchors():
    # 출발지 있으면 첫 타임라인이 travel(출발지→첫 방문)로 시작.
    geo = _route_geocoder({"A역": [RP_A], "B역": [RP_B], "집출발": [RP_HOME]})
    svc = _service(geocoder=geo, router=CoordRouter(default=[_leg(19)]))
    plan = await svc.plan_route_schedule(
        [RouteVisit(place="A역"), RouteVisit(place="B역")], start_from="집출발"
    )
    assert plan.timeline[0].kind.value == "travel"
    assert plan.timeline[0].origin.name == "집출발"


async def test_route_no_start_nudges_and_briefing_no_departure_phrase():
    # 출발지 없음: 비차단(status ok) 유지하되 briefing '나서면' 제거·'가장 먼저 …부터' + display 💡 넛지.
    svc = _service(geocoder=_route_geocoder(), router=CoordRouter(default=[_leg(19)]))
    plan = await svc.plan_route_schedule([RouteVisit(place="A역"), RouteVisit(place="B역")])
    assert plan.status == "ok"  # 계획 중단 없음(비차단)
    assert "나서면" not in plan.briefing
    assert "가장 먼저 A역부터 방문하는 순서가 좋아요." in plan.briefing
    assert "💡 출발지를 알려주시면 첫 장소까지 이동도 계산해요." in plan.display


async def test_route_with_start_keeps_departure_phrase_no_nudge():
    geo = _route_geocoder({"A역": [RP_A], "B역": [RP_B], "집출발": [RP_HOME]})
    svc = _service(geocoder=geo, router=CoordRouter(default=[_leg(19)]))
    plan = await svc.plan_route_schedule(
        [RouteVisit(place="A역"), RouteVisit(place="B역")], start_from="집출발", depart_at=CLOCK
    )
    assert "나서면" in plan.briefing and "가장 먼저" not in plan.briefing
    assert "💡" not in plan.display  # 출발지 있으면 넛지 없음


async def test_route_end_place_arrival_row_not_in_suggestions():
    # end_place 도착 행은 display에만 — calendar_suggestions는 방문 수만큼(도착지 제외), 산식 불변.
    RP_END = PlaceRef(name="식당", x=127.10, y=37.50)  # query와 이름 일치(단일특정)
    geo = _route_geocoder({"A역": [RP_A], "B역": [RP_B], "식당": [RP_END]})
    svc = _service(geocoder=geo, router=CoordRouter(default=[_leg(19)]))
    plan = await svc.plan_route_schedule(
        [RouteVisit(place="A역"), RouteVisit(place="B역")], end_place="식당", depart_at=CLOCK
    )
    assert "📍 식당 도착" in plan.display  # 종료지 도착 행 표시
    assert len(plan.calendar_suggestions) == 2  # 방문 2곳만(식당 도착은 등록 대상 아님)
    assert all(cs.title in ("A역", "B역") for cs in plan.calendar_suggestions)
    # 출발지 없음 → A는 이동-in 없음. 실제 leg = A→B(19) + B→식당(19) = 38(산식 불변, 도착행은 표시만).
    assert plan.total_travel_min == 38


async def test_route_default_depart_not_spuriously_past_with_advancing_clock():
    # 실 클럭은 호출마다 진행 → depart_eff와 now를 각각 읽으면 depart_eff < now(µs)로 첫 leg가
    # 거짓 '과거'가 된다(E1-5 라이브 발견). now를 한 번만 읽어 재사용하면 첫 leg가 정상 feasible.
    class AdvancingClock:
        def __init__(self, base):
            self.t = base

        def __call__(self):
            v = self.t
            self.t += timedelta(seconds=1)  # 매 호출 1초 진행
            return v

    geo = _route_geocoder({"A역": [RP_A], "B역": [RP_B], "집출발": [RP_HOME]})
    svc = TripService(
        geocoder=geo, router=CoordRouter(default=[_leg(19)]), weather=FakeWeather(),
        clock=AdvancingClock(datetime(2026, 6, 29, 20, 0)),
    )
    svc._planner._matrix_pace_seconds = 0
    plan = await svc.plan_route_schedule(
        [RouteVisit(place="A역"), RouteVisit(place="B역")], start_from="집출발"
    )
    first_travel = plan.timeline[0]
    assert first_travel.kind.value == "travel"
    assert first_travel.feasible is True  # 거짓 '과거' 아님
    assert first_travel.note is None
    assert plan.feasible is True


async def test_route_no_route_leg_shows_note_zero_advance():
    # 어떤 순서든 특정 간선 경로가 없으면 그 이동은 0분 전진 + 안내(날조 금지).
    from app.engine.routing import NO_ROUTE_NOTE
    router = CoordRouter(default=[])  # 모든 경로 무경로
    svc = _service(geocoder=_route_geocoder(), router=router)
    plan = await svc.plan_route_schedule(
        [RouteVisit(place="A역"), RouteVisit(place="B역")], depart_at=CLOCK
    )
    travel = [t for t in plan.timeline if t.kind.value == "travel"][0]
    assert travel.leg is None and travel.note == NO_ROUTE_NOTE
    assert travel.start == travel.end  # 0분 전진


def _route_worst_case_points() -> dict[str, PlaceRef]:
    """N=6 + start + end 최악 케이스 좌표(예산·주입 테스트 공용)."""
    return {
        "V0": PlaceRef(name="V0", x=127.00, y=37.50),
        "V1": PlaceRef(name="V1", x=127.03, y=37.55),
        "V2": PlaceRef(name="V2", x=127.08, y=37.52),
        "V3": PlaceRef(name="V3", x=127.05, y=37.48),
        "V4": PlaceRef(name="V4", x=127.10, y=37.58),
        "V5": PlaceRef(name="V5", x=127.02, y=37.60),
        "HOME": PlaceRef(name="HOME", x=126.98, y=37.51),
        "END": PlaceRef(name="END", x=127.12, y=37.45),
    }


async def test_route_n6_worst_case_respects_call_budget():
    # 콜 수 증명(ADR-030 ⓑ/ⓒ): N=6 + start + end 최악 케이스에서도 ODsay 콜 ≤ 기본 예산(8),
    # 좌표쌍당 최대 1회(캐시·dedup) — 타임라인 조립은 캐시된 leg만 써 추가 콜 0.
    pts = _route_worst_case_points()
    geo = FakeGeocoder({name: [ref] for name, ref in pts.items()})
    router = CoordRouter(default=[_leg(20)])
    svc = _service(geocoder=geo, router=router)
    plan = await svc.plan_route_schedule(
        [RouteVisit(place=f"V{i}") for i in range(6)],
        start_from="HOME",
        end_place="END",
    )
    assert plan.status == "ok" and len(plan.visit_order) == 6
    assert len(router.calls) <= 8  # 콜 예산 준수(warm 실측 후 16→8, 2웨이브 pacing으로 p99 3s)
    assert len(router.calls) == len(set(router.calls))  # 좌표쌍당 1회 — 타임라인 조립은 추가 콜 0


async def test_route_max_matrix_calls_injectable():
    # ADR-030 ⓒ: 콜 예산은 주입 가능(하드코딩 금지). 기본=8(warm 실측 확정)이고, 주입값이
    # edge_union max_edges로 전달돼 실측 간선 수를 좌우함을 증명(큰 예산 = 더 많은 간선 실측).
    pts = _route_worst_case_points()
    geo = FakeGeocoder({name: [ref] for name, ref in pts.items()})
    visits = [RouteVisit(place=f"V{i}") for i in range(6)]

    # 기본값 = 8(주입 없이).
    assert _service(geocoder=geo, router=CoordRouter(default=[_leg(20)]))._route_max_matrix_calls == 8

    r8 = CoordRouter(default=[_leg(20)])
    await _service(geocoder=geo, router=r8, route_max_matrix_calls=8).plan_route_schedule(
        visits, start_from="HOME", end_place="END"
    )
    r16 = CoordRouter(default=[_leg(20)])
    await _service(geocoder=geo, router=r16, route_max_matrix_calls=16).plan_route_schedule(
        visits, start_from="HOME", end_place="END"
    )
    assert len(r8.calls) <= 8  # 주입 8 = 기본 예산 준수
    # 주입값이 실제로 흐른다 — 예산 16이 8보다 더 많은 유향 간선을 실측(top-1은 양쪽 보존).
    assert len(r16.calls) > len(r8.calls)
