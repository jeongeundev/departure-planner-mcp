"""TripService 오케스트레이션 테스트 (가짜 client 주입 + 실엔진).

지오코딩→경로→날씨→역산 흐름, 단일특정 실패→unresolved, 날씨실패→None 강등,
무경로→recommended None, buffer override. FastMCP 무의존.
"""

import asyncio
import json
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path

import httpx
import pytest

from app.engine.schedule import RouteInput, RouteLeg
from app.models import ROUTE_DISCLAIMER, PlaceRef, RouteVisit, ScheduleEvent, WeatherStatus
from app.service import TripService
from app.services.kma_client import KmaApiError, KmaClient
from app.services.odsay_client import (
    OdsayApiError,
    OdsayRateLimitError,
    SubwayLastRun,
    SubwaySegment,
)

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


def _service(
    *,
    geocoder=None,
    router=None,
    weather=None,
    weather_budget_s=None,
    route_max_matrix_calls=None,
    clock=None,
    realtime=None,
    bus=None,
):
    kwargs = {} if weather_budget_s is None else {"weather_budget_s": weather_budget_s}
    if route_max_matrix_calls is not None:
        kwargs["route_max_matrix_calls"] = route_max_matrix_calls
    if realtime is not None:
        kwargs["realtime"] = realtime
    if bus is not None:
        kwargs["bus"] = bus
    svc = TripService(
        geocoder=geocoder or FakeGeocoder({}),
        router=router or FakeRouter([]),
        weather=weather or FakeWeather(),
        clock=clock or (lambda: CLOCK),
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


async def test_plan_fills_briefing_no_calendar_field():
    # 추천 경로가 있으면 비서 문장을 채운다(ADR-017). 캘린더 등록 재료 필드는 제거됨(ADR-034).
    svc = _service(
        geocoder=FakeGeocoder({"신정역": [SINJEONG], "신도림역": [SINDORIM]}),
        router=FakeRouter([SUBWAY]),
    )
    plan = await svc.plan_departure("신정역", "신도림역", ARRIVE)
    assert plan.briefing is not None
    assert "신도림역 도착 기준" in plan.briefing and "권해요" in plan.briefing
    assert plan.status == "ok"
    assert not hasattr(plan, "calendar_suggestion")


async def test_plan_unresolved_has_no_briefing():
    # 추천 경로가 없으면(미해결) 비서 문장을 채우지 않는다.
    svc = _service(geocoder=FakeGeocoder({"신도림역": [SINDORIM]}), router=FakeRouter([SUBWAY]))
    plan = await svc.plan_departure("없는역", "신도림역", ARRIVE)
    assert plan.briefing is None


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


async def test_review_nudges_place_for_titleless_events():
    # time-only(제목·장소 없음) 일정이 있으면 장소를 유도하는 넛지 메시지(결정 ③).
    events = [ScheduleEvent(title=None, place=None,
                            start=datetime(2026, 6, 30, 13, 0), end=datetime(2026, 6, 30, 14, 0))]
    plan = await _service().review_schedule(events)
    assert plan.status == "ok" and "장소" in (plan.message or "")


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
    assert not hasattr(plan, "calendar_suggestions")  # 캘린더 재료 필드 제거(ADR-034)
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
    assert "가장 짧아요" in (plan.rationale or "")  # 비동률 — 우열 문구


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


async def test_route_schedule_timeline_stay_windows():
    # 방문별 체류창(schedule 타임라인 start~end)이 stay_minutes와 일치한다(캘린더 재료는 제거됨).
    visits = [RouteVisit(place="A역", stay_minutes=30), RouteVisit(place="B역", stay_minutes=45)]
    svc = _service(geocoder=_route_geocoder(), router=CoordRouter(default=[_leg(19)]))
    plan = await svc.plan_route_schedule(visits, depart_at=CLOCK)
    schedules = [t for t in plan.timeline if t.kind.value == "schedule"]
    assert len(schedules) == 2
    assert schedules[0].end - schedules[0].start == timedelta(minutes=30)
    assert schedules[1].end - schedules[1].start == timedelta(minutes=45)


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


async def test_route_end_place_arrival_row_in_display():
    # end_place 도착 행은 display에만 나오고 방문 schedule 타임라인엔 들어가지 않는다(산식 불변).
    RP_END = PlaceRef(name="식당", x=127.10, y=37.50)  # query와 이름 일치(단일특정)
    geo = _route_geocoder({"A역": [RP_A], "B역": [RP_B], "식당": [RP_END]})
    svc = _service(geocoder=geo, router=CoordRouter(default=[_leg(19)]))
    plan = await svc.plan_route_schedule(
        [RouteVisit(place="A역"), RouteVisit(place="B역")], end_place="식당", depart_at=CLOCK
    )
    assert "📍 식당 도착" in plan.display  # 종료지 도착 행 표시
    schedules = [t for t in plan.timeline if t.kind.value == "schedule"]
    assert [s.title for s in schedules] == ["A역", "B역"]  # 방문 2곳만(식당 도착은 방문 아님)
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


# --- estimate_arrival (정방향 도착 예측) ---
def _arrival_service(routes, *, weather=None):
    return _service(
        geocoder=FakeGeocoder({"신정역": [SINJEONG], "신도림역": [SINDORIM]}),
        router=FakeRouter(routes),
        weather=weather or FakeWeather(),
    )


async def test_estimate_arrival_recommends_earliest():
    svc = _arrival_service([SUBWAY, BUS])
    plan = await svc.estimate_arrival("신정역", "신도림역")  # depart_at 없음 → now(CLOCK)
    assert plan.depart_at == CLOCK
    assert plan.recommended is not None and plan.recommended.mode.value == "subway"
    # 도착 = 20:00 + 버퍼 5(base) + 이동 19 = 20:24.
    assert plan.recommended.estimated_arrival == datetime(2026, 6, 29, 20, 24)
    assert plan.briefing and plan.briefing.startswith("20:00 출발 기준")


async def test_estimate_arrival_honors_depart_at():
    svc = _arrival_service([SUBWAY])
    plan = await svc.estimate_arrival("신정역", "신도림역", depart_at=datetime(2026, 6, 29, 9, 0))
    assert plan.depart_at == datetime(2026, 6, 29, 9, 0)
    assert plan.recommended.estimated_arrival == datetime(2026, 6, 29, 9, 24)


async def test_estimate_arrival_unresolved_origin():
    svc = _service(
        geocoder=FakeGeocoder({"신도림역": [SINDORIM]}),  # 신정역 미해결
        router=FakeRouter([SUBWAY]),
    )
    plan = await svc.estimate_arrival("신정역", "신도림역")
    assert "신정역" in plan.unresolved
    assert plan.recommended is None


async def test_estimate_arrival_no_route():
    svc = _arrival_service([])
    plan = await svc.estimate_arrival("신정역", "신도림역")
    assert plan.recommended is None and plan.alternatives == []


async def test_estimate_arrival_does_not_fetch_weather():
    # 자동 날씨 조회 제거(ADR-034) — 날씨 소스가 죽어 있어도 무관하게 경로만 반환, weather=None.
    svc = _arrival_service([SUBWAY], weather=FakeWeather(exc=KmaApiError("99", "boom")))
    plan = await svc.estimate_arrival("신정역", "신도림역")
    assert plan.recommended is not None
    assert plan.weather is None and plan.weather_status is None
    assert plan.status == "ok"


# --- 첫-leg 지하철 실시간 enrichment (ADR-035) ---
from app.engine.realtime import SubwayArrival  # noqa: E402

# 강남→잠실 지하철(2호선) — 경유역으로 방향 매칭. estimate_arrival/plan_departure 실시간 대상.
SUBWAY_RT = RouteInput(
    mode="subway", total_time_min=19, walk_min=5, transfer_count=0,
    first_station="강남", last_station="잠실",
    path_summary="강남 -[수도권 2호선]- 잠실",
    legs=(
        RouteLeg(kind="walk", section_time_min=3),
        RouteLeg(kind="subway", section_time_min=14, start_id=222, end_id=216, way_code=1,
                 start_name="강남", label="수도권 2호선",
                 next_stations=("역삼", "선릉", "삼성", "종합운동장", "잠실새내", "잠실")),
        RouteLeg(kind="walk", section_time_min=2),
    ),
)
BUS_FIRST = RouteInput(
    mode="mixed", total_time_min=25, walk_min=6, transfer_count=1,
    first_station="강남", last_station="잠실",
    legs=(
        RouteLeg(kind="walk", section_time_min=2),
        RouteLeg(kind="bus", section_time_min=20, start_id=111, bus_ids=(1,), start_name="강남",
                 label="버스 402"),
    ),
)


class FakeSubway:
    """역명→실시간 도착 목록. exc를 주면 raise(best-effort degrade 검증)."""

    def __init__(self, by_station=None, exc=None):
        self.by_station = by_station or {}
        self.exc = exc
        self.calls = []

    async def realtime_arrivals(self, station_name):
        self.calls.append(station_name)
        if self.exc is not None:
            raise self.exc
        return self.by_station.get(station_name, [])


def _sarr(toward, wait, msg="", line="1002"):
    return SubwayArrival(line_id=line, toward=toward, headsign=f"성수행 - {toward}방면",
                         terminal="성수", wait_seconds=wait, msg=msg,
                         data_time="2026-06-29 20:00:00")


JAMSIL = PlaceRef(name="잠실역", x=127.100, y=37.513)


def _rt_service(routes, subway, *, clock=None, bus=None):
    return _service(
        geocoder=FakeGeocoder({"강남역": [GANGNAM], "잠실역": [JAMSIL]}),
        router=FakeRouter(routes),
        realtime=subway,
        clock=clock,
        bus=bus,
    )


async def test_estimate_arrival_attaches_first_leg_realtime():
    # 임박(depart=now) + 첫 지하철 leg → 우리 방향(역삼방면) 다음 열차를 first_leg_realtime에 반영.
    subway = FakeSubway({"강남": [_sarr("교대", 60), _sarr("역삼", 180, "3분 후"),
                                  _sarr("역삼", 600, "10분 후")]})
    plan = await _rt_service([SUBWAY_RT], subway).estimate_arrival("강남역", "잠실역")
    assert subway.calls == ["강남"]  # 승차역으로 조회
    rt = plan.recommended.first_leg_realtime
    assert rt is not None
    assert rt.boarding == "강남" and rt.toward == "역삼"  # 우리 방향(교대 아님)
    assert rt.next_wait_minutes == 3 and rt.following_wait_minutes == 10
    assert rt.data_time == "2026-06-29 20:00:00"  # 실시간 시각 보존
    assert plan.briefing and "실시간" in plan.briefing  # 출발 타이밍 문구 병합


async def test_estimate_arrival_realtime_skipped_when_future():
    # depart_at이 먼 미래면 지금의 다음 열차가 무의미 → 실시간 미사용(배차평균 유지).
    subway = FakeSubway({"강남": [_sarr("역삼", 180, "3분 후")]})
    plan = await _rt_service([SUBWAY_RT], subway).estimate_arrival(
        "강남역", "잠실역", depart_at=datetime(2026, 6, 29, 23, 0)  # 3시간 뒤
    )
    assert subway.calls == []  # 조회조차 안 함
    assert plan.recommended.first_leg_realtime is None


async def test_estimate_arrival_realtime_degrades_on_api_error():
    # 실시간 API 실패는 경로 계산을 무너뜨리지 않는다(성공기준 #4) — 경로는 살고 실시간만 None.
    subway = FakeSubway(exc=RuntimeError("boom"))
    plan = await _rt_service([SUBWAY_RT], subway).estimate_arrival("강남역", "잠실역")
    assert plan.recommended is not None  # 경로 살아있음
    assert plan.recommended.first_leg_realtime is None
    assert plan.status == "ok"


async def test_estimate_arrival_realtime_degrades_when_no_direction_match():
    # 우리 방향(경유역) 열차가 없으면(전부 반대) 실시간 미부착 — 근거 없는 단정 금지.
    subway = FakeSubway({"강남": [_sarr("교대", 60), _sarr("서초", 120)]})
    plan = await _rt_service([SUBWAY_RT], subway).estimate_arrival("강남역", "잠실역")
    assert plan.recommended.first_leg_realtime is None


async def test_estimate_arrival_realtime_skipped_for_bus_first_leg():
    # 첫 탑승 leg이 버스면 v1은 실시간 미대상(지하철만) → 조회 안 함.
    subway = FakeSubway({"강남": [_sarr("역삼", 180)]})
    plan = await _rt_service([BUS_FIRST], subway).estimate_arrival("강남역", "잠실역")
    assert subway.calls == []
    assert plan.recommended.first_leg_realtime is None


async def test_estimate_arrival_realtime_degrades_non_seoul_empty():
    # 비서울 역명 등은 API가 빈 리스트(INFO-200) → 매칭 없음 → degrade(별도 지역 판정 불필요).
    subway = FakeSubway({})  # 강남 조회 시 빈 리스트
    plan = await _rt_service([SUBWAY_RT], subway).estimate_arrival("강남역", "잠실역")
    assert subway.calls == ["강남"]
    assert plan.recommended.first_leg_realtime is None


async def test_estimate_arrival_no_realtime_source_unchanged():
    # realtime 미주입이면 기존 동작 그대로(첫-leg 실시간 없음).
    plan = await _arrival_service([SUBWAY_RT]).estimate_arrival("신정역", "신도림역")
    assert plan.recommended.first_leg_realtime is None


async def test_plan_departure_attaches_realtime_when_imminent():
    # 추천 출발이 임박(지금 나가야)이면 plan_departure도 첫 지하철 실시간을 붙인다.
    subway = FakeSubway({"강남": [_sarr("역삼", 120, "2분 후")]})
    # arrive_by = now + 이동19 + 버퍼5 = 20:24 → 추천 출발 ≈ now(임박).
    svc = _rt_service([SUBWAY_RT], subway)
    plan = await svc.plan_departure("강남역", "잠실역", datetime(2026, 6, 29, 20, 24))
    assert plan.recommended.first_leg_realtime is not None
    assert plan.recommended.first_leg_realtime.next_wait_minutes == 2


async def test_plan_departure_realtime_skipped_when_departure_far():
    # 추천 출발이 한참 뒤(도착 목표가 밤)면 지금 실시간 무의미 → 미부착.
    subway = FakeSubway({"강남": [_sarr("역삼", 120)]})
    svc = _rt_service([SUBWAY_RT], subway)
    plan = await svc.plan_departure("강남역", "잠실역", datetime(2026, 6, 29, 23, 30))
    assert subway.calls == []
    assert plan.recommended.first_leg_realtime is None


# --- plan_last_departure (막차 역산) ---
class FakeTimetableRouter(FakeRouter):
    """FakeRouter + 시간표 조회 3종(호출 기록). subway_run은 dict{(sid,eid):run} 또는 단일."""

    def __init__(self, routes, *, subway_run=None, subway_tt=None, bus_times=None):
        super().__init__(routes)
        self.subway_run = subway_run
        self.subway_tt = subway_tt
        self.bus_times = bus_times or {}
        self.subway_calls = []
        self.tt_calls = []
        self.bus_calls = []

    async def subway_path_schedule(self, sid, eid, *, day, mode=4):
        self.subway_calls.append((sid, eid, day, mode))
        if isinstance(self.subway_run, dict):
            return self.subway_run.get((sid, eid))
        return self.subway_run

    async def search_subway_schedule(self, station_id, way_code):
        self.tt_calls.append((station_id, way_code))
        return self.subway_tt

    async def bus_lane_detail(self, bus_id):
        self.bus_calls.append(bus_id)
        return self.bus_times.get(bus_id)


SUBWAY_ONLY = RouteInput(
    mode="subway", total_time_min=23, walk_min=9, transfer_count=1,
    first_station="신정", last_station="신도림",
    path_summary="신정 -[5호선]- 까치산 -[2호선]- 신도림",
    legs=(
        RouteLeg(kind="walk", section_time_min=5),
        RouteLeg(kind="subway", section_time_min=1, start_id=519, end_id=518, way_code=1,
                 start_name="신정", label="5호선"),
        RouteLeg(kind="walk", section_time_min=2),
        RouteLeg(kind="subway", section_time_min=11, start_id=264, end_id=234, way_code=1,
                 start_name="까치산", label="2호선"),
        RouteLeg(kind="walk", section_time_min=4),
    ),
)

MIXED_ROUTE = RouteInput(
    mode="mixed", total_time_min=30, walk_min=6, transfer_count=1,
    first_station="신정", last_station="집",
    legs=(
        RouteLeg(kind="walk", section_time_min=3),
        RouteLeg(kind="subway", section_time_min=10, start_id=519, end_id=234, way_code=1,
                 start_name="신정", label="5호선"),
        RouteLeg(kind="walk", section_time_min=2),
        RouteLeg(kind="bus", section_time_min=15, start_id=111, end_id=222, bus_ids=(1050,),
                 start_name="신도림역", label="버스 402"),
    ),
)


def _last_service(router, *, bus=None):
    return _service(
        geocoder=FakeGeocoder({"강남역": [GANGNAM], "집": [HOME]}),
        router=router,
        bus=bus,
    )


async def test_last_departure_subway_only_single_call():
    # 지하철 전용 → subwayPathSchedule 단일 콜(환승 실시간표 반영), per-leg 콜 없음.
    router = FakeTimetableRouter(
        [SUBWAY_ONLY],
        subway_run=SubwayLastRun(board_time="00:40:50", first_station="신정", last_station="신도림"),
    )
    plan = await _last_service(router).plan_last_departure("강남역", "집")
    assert len(router.subway_calls) == 1  # 단일 콜 최적화
    assert router.subway_calls[0][:2] == (519, 234)  # 첫 승차역 → 마지막 하차역
    assert plan.resolution_status == "resolved"
    # 막차 00:40:50(익일) − 누적 5(도보) − 버퍼 5 = 00:30:50 → 사용자 노출 시각은 분 내림 00:30:00.
    assert plan.depart_deadline == datetime(2026, 6, 30, 0, 30)
    assert plan.depart_deadline.second == 0  # 분 내림(초 노출 금지, ADR-034)
    assert plan.departure_status == "available" and plan.can_depart_now is True
    assert plan.bottleneck == "5호선"
    assert plan.day_type == "weekday"


async def test_last_departure_bus_route_unsupported():
    # 버스 구간 포함 → 정류장별 막차 데이터가 없어 unsupported(시한 단정 안 함, ADR-034).
    # 버스 감지 시 조기 반환하므로 시간표 콜(지하철·버스)은 아예 발생하지 않는다.
    router = FakeTimetableRouter([MIXED_ROUTE])
    plan = await _last_service(router).plan_last_departure("강남역", "집")
    assert plan.resolution_status == "unsupported"
    assert plan.depart_deadline is None
    assert router.subway_calls == [] and router.bus_calls == []  # 조기 반환 — 시간표 조회 없음
    assert "버스" in plan.message
    assert plan.route is not None  # 참조 경로는 실어 준다(사용자에게 경로는 보임)


# --- plan_last_departure 서울 버스 (혼합/버스-only resolved, ADR-035) ---
from app.engine.last_train import BusRouteStop  # noqa: E402
from app.services.seoul_bus_client import SeoulBusApiError  # noqa: E402


class FakeBusSource:
    """서울 버스 막차/실시간 페이크. stops={busRouteId:[BusRouteStop]}, fail이면 API 오류."""

    def __init__(self, *, stops=None, arrivals=None, fail=False):
        self._stops = stops or {}
        self._arrivals = arrivals or {}
        self.fail = fail
        self.route_calls = []
        self.arr_calls = []

    async def route_stops(self, bus_route_id):
        self.route_calls.append(bus_route_id)
        if self.fail:
            raise SeoulBusApiError("boom")
        return self._stops.get(bus_route_id, [])

    async def stop_arrivals(self, ars_id):
        self.arr_calls.append(ars_id)
        if self.fail:
            raise SeoulBusApiError("boom")
        return self._arrivals.get(ars_id, [])


def _seoul_bus_leg(**over):
    base = dict(
        kind="bus", section_time_min=15, start_id=111, end_id=222, bus_ids=(1050,),
        start_name="신도림역", label="버스 402",
        bus_local_bl_id="100100402", start_ars_id="17001", bus_city_code=1000,
    )
    base.update(over)
    return RouteLeg(**base)


def _bus_stops(route_id, ars, last):
    return {route_id: [BusRouteStop(seq=5, ars_id=ars, st_id="100000001",
                                    station_name="정류소", last_time=last, first_time="05:00")]}


SEOUL_MIXED = RouteInput(
    mode="mixed", total_time_min=30, walk_min=5, transfer_count=1,
    first_station="신정", last_station="집",
    legs=(
        RouteLeg(kind="walk", section_time_min=3),
        RouteLeg(kind="subway", section_time_min=10, start_id=519, end_id=234, way_code=1,
                 start_name="신정", label="5호선"),
        RouteLeg(kind="walk", section_time_min=2),
        _seoul_bus_leg(),
    ),
)

SEOUL_BUS_ONLY = RouteInput(
    mode="bus", total_time_min=23, walk_min=3, transfer_count=0,
    first_station="강남", last_station="집",
    legs=(
        RouteLeg(kind="walk", section_time_min=2),
        _seoul_bus_leg(section_time_min=20, start_name="강남역", label="버스 640",
                       bus_local_bl_id="100100640", start_ars_id="23001"),
        RouteLeg(kind="walk", section_time_min=1),
    ),
)


async def test_last_departure_mixed_seoul_bus_resolved():
    # 혼합(지하철+서울버스): 각 leg 막차 조립 → min-역산. 버스가 병목이면 버스 leg가 병목.
    router = FakeTimetableRouter(
        [SEOUL_MIXED],
        subway_run=SubwayLastRun(board_time="24:20", first_station="신정", last_station="집"),
    )
    bus = FakeBusSource(stops=_bus_stops("100100402", "17001", "23:50"))
    plan = await _last_service(router, bus=bus).plan_last_departure("강남역", "집")
    assert plan.resolution_status == "resolved"
    # 지하철 막차 00:20(익일)−누적3=00:17 / 버스 막차 23:50−누적15=23:35 → min=버스 23:35 −버퍼5 = 23:30
    assert plan.depart_deadline == datetime(2026, 6, 29, 23, 30)
    assert plan.bottleneck == "버스 402"
    assert router.subway_calls[0][:2] == (519, 234)  # 지하철 leg per-leg 조회
    assert bus.route_calls == ["100100402"]  # 버스 노선 정류소 조회


async def test_last_departure_bus_only_seoul_resolved():
    router = FakeTimetableRouter([SEOUL_BUS_ONLY])
    bus = FakeBusSource(stops=_bus_stops("100100640", "23001", "23:40"))
    plan = await _last_service(router, bus=bus).plan_last_departure("강남역", "집")
    assert plan.resolution_status == "resolved"
    # 버스 막차 23:40 − 누적2(도보) − 버퍼5 = 23:33
    assert plan.depart_deadline == datetime(2026, 6, 29, 23, 33)
    assert plan.bottleneck == "버스 640"
    assert router.subway_calls == []  # 지하철 leg 없음


async def test_last_departure_non_seoul_bus_unsupported():
    # 비서울 버스(busCityCode≠1000)는 정류소별 막차 데이터가 없어 unsupported(ADR-034 보존).
    gyeonggi = RouteInput(
        mode="bus", total_time_min=23, walk_min=3, transfer_count=0,
        legs=(RouteLeg(kind="walk", section_time_min=2),
              _seoul_bus_leg(bus_city_code=2000, start_name="수원역", label="버스 3000"),
              RouteLeg(kind="walk", section_time_min=1)),
    )
    bus = FakeBusSource(stops=_bus_stops("100100402", "17001", "23:50"))
    plan = await _last_service(FakeTimetableRouter([gyeonggi]), bus=bus).plan_last_departure("강남역", "집")
    assert plan.resolution_status == "unsupported"
    assert bus.route_calls == []  # 조기 반환 — 조회 없음


async def test_last_departure_seoul_bus_api_failure_unresolved():
    # 버스 소스는 있으나 API 실패 → 그 leg 막차 미상 → deadline=None(unresolved, 단정 금지).
    bus = FakeBusSource(fail=True)
    plan = await _last_service(FakeTimetableRouter([SEOUL_BUS_ONLY]), bus=bus).plan_last_departure("강남역", "집")
    assert plan.resolution_status == "unresolved"
    assert plan.depart_deadline is None


# --- estimate_arrival/plan_departure 버스 첫-leg 실시간 (ADR-035) ---
from app.engine.realtime import BusArrival  # noqa: E402

SEOUL_BUS_FIRST = RouteInput(
    mode="mixed", total_time_min=25, walk_min=4, transfer_count=1,
    first_station="신도림", last_station="잠실",
    legs=(
        RouteLeg(kind="walk", section_time_min=2),
        _seoul_bus_leg(start_name="신도림역", end_name="잠실역", label="버스 271",
                       bus_local_bl_id="100100047", start_ars_id="17001"),
    ),
)


def _bus_arrivals(ars, route_id, msg, following=None, is_last=False):
    return {ars: [BusArrival(bus_route_id=route_id, route_name="271",
                             arrival_message=msg, is_last=is_last, following_message=following)]}


async def test_estimate_arrival_attaches_bus_first_leg_realtime():
    # 첫 승차 leg이 서울 버스 + 임박 → getStationByUid로 다음 버스를 first_leg_realtime에 반영.
    bus = FakeBusSource(arrivals=_bus_arrivals("17001", "100100047", "8분44초후[4번째 전]",
                                               following="15분후[7번째 전]"))
    plan = await _rt_service([SEOUL_BUS_FIRST], FakeSubway({}), bus=bus).estimate_arrival("강남역", "잠실역")
    rt = plan.recommended.first_leg_realtime
    assert rt is not None
    assert rt.boarding == "신도림역" and rt.next_wait_minutes == 9  # 524초 → 올림 9분
    assert rt.following_wait_minutes == 15
    assert bus.arr_calls == ["17001"]  # arsId로 조회
    assert rt.guidance and "271번 버스" in rt.guidance


async def test_estimate_arrival_bus_realtime_degrades_when_route_gone():
    # 운행종료 → 실시간 신호 없음 → degrade(first_leg_realtime None, 배차평균 유지).
    bus = FakeBusSource(arrivals=_bus_arrivals("17001", "100100047", "운행종료"))
    plan = await _rt_service([SEOUL_BUS_FIRST], FakeSubway({}), bus=bus).estimate_arrival("강남역", "잠실역")
    assert plan.recommended.first_leg_realtime is None


async def test_estimate_arrival_bus_realtime_degrades_on_api_error():
    bus = FakeBusSource(fail=True)
    plan = await _rt_service([SEOUL_BUS_FIRST], FakeSubway({}), bus=bus).estimate_arrival("강남역", "잠실역")
    assert plan.recommended.first_leg_realtime is None


async def test_estimate_arrival_bus_realtime_skipped_without_bus_source():
    # 버스 소스 미주입이면 버스 첫-leg도 실시간 없이 배차평균(기존 동작 보존).
    plan = await _rt_service([SEOUL_BUS_FIRST], FakeSubway({})).estimate_arrival("강남역", "잠실역")
    assert plan.recommended.first_leg_realtime is None


async def test_last_departure_unresolved_leg_forces_none():
    # subwayPathSchedule 단일 콜 실패 → 폴백 없이 미해소(deadline=None, 단정 금지, ADR-034).
    # searchSubwaySchedule 폴백은 행선지 미검증이라 제거됨 — tt_calls 발생하면 안 된다.
    router = FakeTimetableRouter([SUBWAY_ONLY], subway_run=None)
    plan = await _last_service(router).plan_last_departure("강남역", "집")
    assert plan.resolution_status == "unresolved"
    assert plan.depart_deadline is None
    assert router.tt_calls == []  # searchSubwaySchedule 폴백 미호출
    assert plan.briefing is None and plan.message is not None


async def test_last_departure_unresolved_places():
    router = FakeTimetableRouter([SUBWAY_ONLY])
    svc = _service(
        geocoder=FakeGeocoder({"집": [HOME]}),  # 강남역 미해결
        router=router,
    )
    plan = await svc.plan_last_departure("강남역", "집")
    assert plan.resolution_status == "unresolved_places"
    assert "강남역" in plan.unresolved
    assert len(router.subway_calls) == 0  # 지오코딩 실패 시 경로·시간표 조회 안 함


async def test_last_departure_no_route():
    router = FakeTimetableRouter([])
    plan = await _last_service(router).plan_last_departure("강남역", "집")
    assert plan.resolution_status == "no_route"
    assert plan.depart_deadline is None


async def test_last_departure_infeasible_when_deadline_past():
    # 막차 시한이 이미 지났으면 계산은 해소(resolved)됐지만 already_missed·can_depart_now=False.
    router = FakeTimetableRouter(
        [SUBWAY_ONLY],
        subway_run=SubwayLastRun(board_time="19:50", first_station="신정", last_station="신도림"),
    )
    plan = await _last_service(router).plan_last_departure("강남역", "집")
    # 막차 19:50(당일) − 5 − 5 = 19:40 < CLOCK(20:00) → 이미 지남.
    assert plan.resolution_status == "resolved"  # 시한은 확정 — 계산 자체는 해소
    assert plan.departure_status == "already_missed" and plan.can_depart_now is False
    assert plan.depart_deadline == datetime(2026, 6, 29, 19, 40)


# 환승 2회(지하철 3구간) — subwayPathSchedule 단일 콜이 중간 환승을 무시하고 전 구간을 해소하는지.
SUBWAY_3LEG = RouteInput(
    mode="subway", total_time_min=35, walk_min=9, transfer_count=2,
    first_station="신정", last_station="왕십리",
    path_summary="신정 -[5호선]- 까치산 -[2호선]- 신도림 -[1호선]- 왕십리",
    legs=(
        RouteLeg(kind="walk", section_time_min=4),
        RouteLeg(kind="subway", section_time_min=8, start_id=519, end_id=518, way_code=1,
                 start_name="신정", label="5호선"),
        RouteLeg(kind="walk", section_time_min=2),
        RouteLeg(kind="subway", section_time_min=10, start_id=264, end_id=234, way_code=1,
                 start_name="까치산", label="2호선"),
        RouteLeg(kind="walk", section_time_min=2),
        RouteLeg(kind="subway", section_time_min=7, start_id=200, end_id=210, way_code=1,
                 start_name="신도림", label="1호선"),
        RouteLeg(kind="walk", section_time_min=2),
    ),
)


async def test_last_departure_surfaces_per_transfer_bottleneck_by_slack():
    # 구간별 막차 표면화 + 병목 = 환승 여유 최소(약한 고리, ADR-035). 강남→신정 실측 구조 재현.
    router = FakeTimetableRouter(
        [SUBWAY_ONLY],
        subway_run=SubwayLastRun(
            board_time="23:58:47", first_station="강남", last_station="신정",
            segments=(
                SubwaySegment(line="신분당선", start_name="강남", board_time="23:58:47",
                              arrive_time="23:59:54", slack_min=None),
                SubwaySegment(line="9호선", start_name="신논현", board_time="00:11:00",
                              arrive_time="00:25:00", slack_min=8),
                SubwaySegment(line="5호선", start_name="여의도", board_time="00:28:40",
                              arrive_time="00:40:30", slack_min=2),
            ),
        ),
    )
    plan = await _last_service(router).plan_last_departure("강남역", "집")
    assert plan.resolution_status == "resolved"
    assert len(plan.constraints) == 3  # 각 환승역 막차가 낱개로 실림
    # 병목 = 여유 최소 구간(여의도 5호선, slack 2) — 신논현(8)·강남(None) 아님
    assert plan.bottleneck == "여의도 5호선"
    bn = next(c for c in plan.constraints if c.is_bottleneck)
    assert bn.leg_label == "5호선" and bn.boarding_point == "여의도" and bn.slack_min == 2
    assert bn.last_time == datetime(2026, 6, 30, 0, 28)  # 여의도 5호선 막차(분 내림)
    assert [c.is_bottleneck for c in plan.constraints] == [False, False, True]
    # 각 구간 막차 시각·환승 여유 노출
    assert [c.slack_min for c in plan.constraints] == [None, 8, 2]


async def test_last_departure_two_transfers_single_call():
    # 환승 2회(지하철 3구간)여도 subwayPathSchedule 단일 콜로 전 구간을 한 번에 해소한다.
    router = FakeTimetableRouter(
        [SUBWAY_3LEG],
        subway_run=SubwayLastRun(board_time="00:50", first_station="신정", last_station="왕십리"),
    )
    plan = await _last_service(router).plan_last_departure("강남역", "집")
    assert len(router.subway_calls) == 1  # 환승 수와 무관하게 단일 콜
    assert router.subway_calls[0][:2] == (519, 210)  # 첫 승차 → 마지막 하차(중간 환승 무시)
    assert plan.resolution_status == "resolved"
    assert plan.route.transfer_count == 2
    # 막차 00:50(익일) − 누적 4(도보) − 버퍼 5 = 00:41.
    assert plan.depart_deadline == datetime(2026, 6, 30, 0, 41)
    assert plan.can_depart_now is True


@pytest.mark.parametrize(
    "clock_dt,expected_type,expected_day",
    [
        (datetime(2026, 7, 4, 20, 0), "saturday", 2),  # 토요일
        (datetime(2026, 7, 5, 20, 0), "sunday", 3),  # 일요일
    ],
)
async def test_last_departure_weekend_day_type(clock_dt, expected_type, expected_day):
    # 토/일 통합 검증 — 주입 시계의 요일이 day_type과 subwayPathSchedule DAY 코드로 흐르는지.
    router = FakeTimetableRouter(
        [SUBWAY_ONLY],
        subway_run=SubwayLastRun(board_time="00:40:50", first_station="신정", last_station="신도림"),
    )
    svc = _service(
        geocoder=FakeGeocoder({"강남역": [GANGNAM], "집": [HOME]}),
        router=router,
        clock=lambda: clock_dt,
    )
    plan = await svc.plan_last_departure("강남역", "집")
    assert plan.resolution_status == "resolved"
    assert plan.day_type == expected_type
    assert router.subway_calls[0][2] == expected_day  # ODsay DAY 코드(토=2·일=3) 전달


# --- 429 과호출 graceful degrade (ADR-034) ---
class RateLimitRouter:
    """search_routes가 항상 OdsayRateLimitError를 던진다(재시도 소진 상황 시뮬)."""

    def __init__(self):
        self.calls = []

    async def search_routes(self, sx, sy, ex, ey, *, search_path_type=0):
        self.calls.append((sx, sy, ex, ey))
        raise OdsayRateLimitError(retry_after=None)


async def test_plan_departure_rate_limited_graceful():
    svc = _service(
        geocoder=FakeGeocoder({"강남역": [GANGNAM], "집": [HOME]}), router=RateLimitRouter()
    )
    plan = await svc.plan_departure("강남역", "집", ARRIVE)
    assert plan.status == "rate_limited"  # 예외 전파 아닌 명확한 status
    assert plan.recommended is None


async def test_estimate_arrival_rate_limited_graceful():
    svc = _service(
        geocoder=FakeGeocoder({"강남역": [GANGNAM], "집": [HOME]}), router=RateLimitRouter()
    )
    plan = await svc.estimate_arrival("강남역", "집")
    assert plan.status == "rate_limited"
    assert plan.recommended is None


async def test_last_departure_rate_limited_graceful():
    svc = _service(
        geocoder=FakeGeocoder({"강남역": [GANGNAM], "집": [HOME]}), router=RateLimitRouter()
    )
    plan = await svc.plan_last_departure("강남역", "집")
    assert plan.resolution_status == "rate_limited"
    assert plan.depart_deadline is None


async def test_route_schedule_rate_limited_graceful():
    svc = _service(geocoder=_route_geocoder(), router=RateLimitRouter())
    plan = await svc.plan_route_schedule(
        [RouteVisit(place="A역"), RouteVisit(place="B역")]
    )
    assert plan.status == "rate_limited"
    assert plan.timeline == []  # 부분 결과로 순서를 날조하지 않음


# --- plan_route_schedule N별 콜 예산 · 동률 rationale (ADR-030/034) ---
@pytest.mark.parametrize("n", [2, 4, 5])
async def test_route_various_n_respect_call_budget(n):
    # N=2/4/5 최악 케이스(+start+end)에서도 ODsay 콜 ≤ 예산(8), 좌표쌍당 1회.
    pts = _route_worst_case_points()
    geo = FakeGeocoder({name: [ref] for name, ref in pts.items()})
    router = CoordRouter(default=[_leg(20)])
    svc = _service(geocoder=geo, router=router)
    plan = await svc.plan_route_schedule(
        [RouteVisit(place=f"V{i}") for i in range(n)],
        start_from="HOME",
        end_place="END",
    )
    assert plan.status == "ok" and len(plan.visit_order) == n
    assert len(router.calls) <= 8  # N 무관 콜 예산 상한
    assert len(router.calls) == len(set(router.calls))  # 좌표쌍당 1회(캐시·dedup)


async def test_route_equivalent_orders_tie_rationale():
    # 모든 간선이 같은 소요면 어떤 방문 순서든 총 이동이 동일 → 근거 없는 우열 금지(ADR-034).
    visits = [RouteVisit(place="A역"), RouteVisit(place="B역"), RouteVisit(place="C역")]
    svc = _service(geocoder=_route_geocoder(), router=CoordRouter(default=[_leg(20)]))
    plan = await svc.plan_route_schedule(visits)
    assert "동일" in (plan.rationale or "")  # '가장 짧아요' 아닌 동률 문구
    assert plan.alternatives and all(a.equivalent for a in plan.alternatives)
