"""ODsay 길찾기·정류장 클라이언트 테스트 (httpx.MockTransport + 실응답 픽스처).

경로 후보→RouteInput 매핑(mode·소요·도보합산·환승·요금·역명) · 심야/저빈도 후처리 ·
무경로(음수 code)→[] · 요청/서버 오류(양수 code)→에러 · 정류장→PlaceRef · 좌표 무swap.
"""

import asyncio
import json
from pathlib import Path

import httpx
import pytest

from app.engine.schedule import RouteInput
from app.models import PlaceRef
from app.services.odsay_client import OdsayApiError, OdsayClient, OdsayRateLimitError

FIX = Path(__file__).parent / "fixtures"
PATH_FIXTURE = json.loads((FIX / "odsay_path_sinjeong_sindorim.json").read_text(encoding="utf-8"))
STATION_FIXTURE = json.loads((FIX / "odsay_station_sindorim.json").read_text(encoding="utf-8"))
SUBWAY_SCHED_FIXTURE = json.loads(
    (FIX / "odsay_subway_path_schedule.json").read_text(encoding="utf-8")
)
SEARCH_SCHED_FIXTURE = json.loads(
    (FIX / "odsay_search_subway_schedule.json").read_text(encoding="utf-8")
)
BUS_LANE_FIXTURE = json.loads((FIX / "odsay_bus_lane_detail.json").read_text(encoding="utf-8"))


def _client(handler):
    return OdsayClient("KEY", client=httpx.AsyncClient(transport=httpx.MockTransport(handler)))


async def test_maps_paths_to_routeinput():
    async def handler(_):
        return httpx.Response(200, json=PATH_FIXTURE)

    routes = await _client(handler).search_routes(126.8556, 37.5246, 126.8912, 37.5088)
    assert all(isinstance(r, RouteInput) for r in routes)
    assert {"subway", "bus", "mixed"} <= {r.mode for r in routes}
    # 첫 후보(지하철 전용): totalTime 19, 환승 1(탑승2-1), 도보 subPath 합산, 요금 1550.
    sub = routes[0]
    assert sub.mode == "subway"
    assert sub.total_time_min == 19
    assert sub.transfer_count == 1
    assert sub.walk_min == 5
    assert sub.payment == 1550
    assert sub.first_station == "신정" and sub.last_station == "신도림"
    # 대중교통 leg(지하철 2개)의 배차간격을 탑승 순서대로, 도보는 제외.
    assert sub.transit_intervals == (10, 5)
    # 승하차역·노선 요약: 환승 연결(직전 하차=다음 승차)은 승차역 생략해 이어붙임. 도보 제외.
    assert sub.path_summary == "신정 -[수도권 5호선]- 영등포구청 -[수도권 2호선]- 신도림"


async def test_path_summary_labels_bus_join_and_arrow_break():
    # 지하철 후 도보로 다른 정류장 이동 → ' → 승차역'으로 끊고, 버스 대안 여러 개면 busNo를 ·join.
    async def handler(_):
        return httpx.Response(200, json=PATH_FIXTURE)

    routes = await _client(handler).search_routes(126.8556, 37.5246, 126.8912, 37.5088)
    # path[3]: 5호선(신정→영등포시장) → 도보 → 버스[5714·N51](영등포시장역4번출구→신도림역)
    assert routes[3].path_summary == (
        "신정 -[수도권 5호선]- 영등포시장 → 영등포시장역4번출구 -[버스 5714·N51]- 신도림역"
    )
    # path[2]: 버스 단일 leg.
    assert routes[2].path_summary == "목동10단지 -[버스 양천04]- 신도림역"


async def test_sends_coords_unswapped_and_apikey():
    seen = {}

    async def handler(request):
        seen.update(dict(request.url.params))
        return httpx.Response(200, json=PATH_FIXTURE)

    await _client(handler).search_routes(126.8556, 37.5246, 126.8912, 37.5088)
    assert seen["apiKey"] == "KEY"
    # SX/EX=경도, SY/EY=위도 — swap 없어야.
    assert seen["SX"] == "126.8556" and seen["SY"] == "37.5246"
    assert seen["EX"] == "126.8912" and seen["EY"] == "37.5088"


async def test_no_route_negative_code_returns_empty():
    async def handler(_):
        return httpx.Response(200, json={"error": {"msg": "출,도착지가 700m이내입니다.", "code": "-98"}})

    assert await _client(handler).search_routes(1, 1, 1, 1) == []


async def test_request_error_positive_code_raises():
    async def handler(_):
        return httpx.Response(200, json={"error": {"msg": "서버 오류", "code": "500"}})

    with pytest.raises(OdsayApiError):
        await _client(handler).search_routes(1, 1, 1, 1)


async def test_list_shaped_error_raises():
    # ODsay는 error를 [{"code","message"}] 리스트로도 반환(실측 ApiKeyAuthFailed). 크래시 금지.
    async def handler(_):
        return httpx.Response(
            200, json={"error": [{"code": "500", "message": "[ApiKeyAuthFailed]"}]}
        )

    with pytest.raises(OdsayApiError) as exc:
        await _client(handler).search_routes(1, 1, 2, 2)
    assert "ApiKeyAuthFailed" in exc.value.msg


async def test_night_only_route_flagged():
    # 버스 leg의 대체노선(lane)이 전부 N접두(심야)면 그 경로는 night_only.
    night = {
        "result": {
            "path": [
                {
                    "pathType": 2,
                    "info": {
                        "totalTime": 40,
                        "payment": 1500,
                        "busTransitCount": 1,
                        "subwayTransitCount": 0,
                        "firstStartStation": "A",
                        "lastEndStation": "B",
                        "checkIntervalTimeOverYn": "N",
                    },
                    "subPath": [
                        {"trafficType": 3, "sectionTime": 4},
                        {
                            "trafficType": 2,
                            "sectionTime": 36,
                            "lane": [{"busNo": "N51", "type": 11}, {"busNo": "N16", "type": 11}],
                        },
                    ],
                }
            ]
        }
    }

    async def handler(_):
        return httpx.Response(200, json=night)

    routes = await _client(handler).search_routes(1, 1, 2, 2)
    assert routes[0].night_only is True


async def test_mixed_day_bus_not_night_only():
    # 일반 버스가 한 개라도 섞이면 night_only 아님(주간 운행 가능).
    mixed = {
        "result": {
            "path": [
                {
                    "pathType": 2,
                    "info": {
                        "totalTime": 40,
                        "payment": 1500,
                        "busTransitCount": 1,
                        "subwayTransitCount": 0,
                        "checkIntervalTimeOverYn": "Y",
                    },
                    "subPath": [
                        {
                            "trafficType": 2,
                            "sectionTime": 40,
                            "lane": [{"busNo": "5714"}, {"busNo": "N51"}],
                        }
                    ],
                }
            ]
        }
    }

    async def handler(_):
        return httpx.Response(200, json=mixed)

    routes = await _client(handler).search_routes(1, 1, 2, 2)
    assert routes[0].night_only is False
    assert routes[0].low_frequency is True  # checkIntervalTimeOverYn == "Y"


async def test_429_is_retried_then_succeeds():
    calls = {"n": 0}

    async def handler(_):
        calls["n"] += 1
        if calls["n"] == 1:
            return httpx.Response(429, text="Too Many Requests")  # 일시적 과호출
        return httpx.Response(200, json=PATH_FIXTURE)

    client = OdsayClient(
        "KEY",
        client=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
        retry_backoff=0,
    )
    routes = await client.search_routes(126.8556, 37.5246, 126.8912, 37.5088)
    assert calls["n"] == 2 and routes  # 429 후 재시도해 성공


async def test_429_respects_retry_after_header(monkeypatch):
    # Retry-After(초) 헤더가 있으면 지수 backoff 대신 그 값(캡 10s)만큼 대기한다(ADR-034).
    slept = []

    async def fake_sleep(delay):
        slept.append(delay)

    monkeypatch.setattr("app.services.odsay_client.asyncio.sleep", fake_sleep)
    calls = {"n": 0}

    async def handler(_):
        calls["n"] += 1
        if calls["n"] == 1:
            return httpx.Response(429, headers={"Retry-After": "3"}, text="Too Many Requests")
        return httpx.Response(200, json=PATH_FIXTURE)

    client = OdsayClient(
        "KEY",
        client=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
        retry_backoff=99,  # 지수 backoff는 크게 — Retry-After가 우선함을 대비
    )
    routes = await client.search_routes(1, 1, 2, 2)
    assert calls["n"] == 2 and routes  # 재시도 후 성공
    assert slept == [3.0]  # 지수(99)가 아니라 Retry-After(3s) 준수


async def test_429_retry_after_capped(monkeypatch):
    # 서버가 큰 Retry-After를 줘도 p99 방어를 위해 상한(10s)으로 캡한다.
    slept = []

    async def fake_sleep(delay):
        slept.append(delay)

    monkeypatch.setattr("app.services.odsay_client.asyncio.sleep", fake_sleep)
    calls = {"n": 0}

    async def handler(_):
        calls["n"] += 1
        if calls["n"] == 1:
            return httpx.Response(429, headers={"Retry-After": "99"}, text="Too Many Requests")
        return httpx.Response(200, json=PATH_FIXTURE)

    client = OdsayClient(
        "KEY",
        client=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
    )
    await client.search_routes(1, 1, 2, 2)
    assert slept == [10.0]  # 99초 → 상한 10초로 캡


async def test_429_exhausted_raises_rate_limit_error(monkeypatch):
    # 재시도를 모두 소진해도 429가 지속되면 OdsayRateLimitError로 신호(도구가 잡아 graceful, ADR-034).
    async def fake_sleep(_):
        return None

    monkeypatch.setattr("app.services.odsay_client.asyncio.sleep", fake_sleep)
    calls = {"n": 0}

    async def handler(_):
        calls["n"] += 1
        return httpx.Response(429, headers={"Retry-After": "2"}, text="Too Many Requests")

    client = OdsayClient(
        "KEY",
        client=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
        max_retries=2,
    )
    with pytest.raises(OdsayRateLimitError) as exc:
        await client.search_routes(1, 1, 2, 2)
    assert exc.value.retry_after == 2.0  # 마지막 Retry-After 보존
    assert calls["n"] == 3  # 최초 1 + 재시도 2 = 3회 시도 후 포기


async def test_limits_concurrent_requests():
    # 동시 ODsay 호출을 max_concurrency로 제한해 429(과호출)를 예방한다(발견 8).
    active = {"cur": 0, "max": 0}

    async def handler(_):
        active["cur"] += 1
        active["max"] = max(active["max"], active["cur"])
        await asyncio.sleep(0.02)
        active["cur"] -= 1
        return httpx.Response(200, json=PATH_FIXTURE)

    client = OdsayClient(
        "KEY",
        client=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
        max_concurrency=2,
    )
    await asyncio.gather(*(client.search_routes(1, 1, 2, 2) for _ in range(6)))
    assert active["max"] <= 2  # 6건 동시 요청이 상한(2)을 넘지 않음


# --- 막차 역산용 leg 파싱 + 시간표/노선 상세 ---
async def test_route_parses_legs_with_ids():
    async def handler(_):
        return httpx.Response(200, json=PATH_FIXTURE)

    routes = await _client(handler).search_routes(126.8556, 37.5246, 126.8912, 37.5088)
    # 지하철 전용 후보(path[0]): 도보·지하철·도보·지하철·도보 순 leg. 지하철 leg에 ID·wayCode.
    legs = routes[0].legs
    assert [lg.kind for lg in legs] == ["walk", "subway", "walk", "subway", "walk"]
    sub1 = legs[1]
    assert sub1.kind == "subway" and sub1.start_id == 519 and sub1.way_code == 2
    assert sub1.start_name == "신정"


async def test_route_parses_bus_leg_bus_ids():
    async def handler(_):
        return httpx.Response(200, json=PATH_FIXTURE)

    routes = await _client(handler).search_routes(126.8556, 37.5246, 126.8912, 37.5088)
    # path[2] = 버스 단일 leg(양천04, busID=1482).
    bus_legs = [lg for lg in routes[2].legs if lg.kind == "bus"]
    assert bus_legs and bus_legs[0].bus_ids == (1482,)


async def test_route_parses_bus_leg_bis_ids():
    # 서울 버스 막차/실시간(ADR-035)용 BIS 매핑 ID를 ODsay 버스 leg에서 그대로 노출한다:
    # busLocalBlID=BIS busRouteId, startArsID=arsId, startLocalStationID=stId, busCityCode(1000=서울).
    async def handler(_):
        return httpx.Response(200, json=PATH_FIXTURE)

    routes = await _client(handler).search_routes(126.8556, 37.5246, 126.8912, 37.5088)
    bus = next(lg for lg in routes[2].legs if lg.kind == "bus")
    assert bus.bus_local_bl_id == "116900018"
    assert bus.start_ars_id == "15249"
    assert bus.start_local_station_id == "114000146"
    assert bus.bus_city_code == 1000


async def test_subway_path_schedule_returns_board_time():
    seen = {}

    async def handler(request):
        seen.update(dict(request.url.params))
        return httpx.Response(200, json=SUBWAY_SCHED_FIXTURE)

    run = await _client(handler).subway_path_schedule(519, 234, day=1, mode=4)
    assert run is not None
    assert run.board_time == "00:40:50"  # 신정 막차 출발(자정 넘김)
    assert run.first_station == "신정" and run.last_station == "신도림"
    assert seen["SID"] == "519" and seen["EID"] == "234" and seen["MODE"] == "4" and seen["DAY"] == "1"


async def test_subway_path_schedule_parses_segments():
    # 구간별 막차·환승 여유 파싱(ADR-035) — fixture: 신정 5호선(00:40:50) → 까치산 환승 → 2호선(00:53:00).
    async def handler(_):
        return httpx.Response(200, json=SUBWAY_SCHED_FIXTURE)

    run = await _client(handler).subway_path_schedule(519, 234, day=1, mode=4)
    assert len(run.segments) == 2
    s0, s1 = run.segments
    assert s0.line == "5호선" and s0.start_name == "신정" and s0.board_time == "00:40:50"
    assert s0.slack_min is None  # 첫 구간은 환승 여유 없음
    assert s1.line == "2호선" and s1.start_name == "까치산" and s1.board_time == "00:53:00"
    # 까치산 환승 준비 00:44:20 → 2호선 막차 00:53:00 = 여유 8분
    assert s1.slack_min == 8


async def test_subway_path_schedule_no_path_returns_none():
    async def handler(_):
        return httpx.Response(200, json={"error": {"code": "-98", "msg": "결과 없음"}})

    assert await _client(handler).subway_path_schedule(1, 2, day=1) is None


async def test_search_subway_schedule_extracts_last_by_day():
    async def handler(_):
        return httpx.Response(200, json=SEARCH_SCHED_FIXTURE)

    tt = await _client(handler).search_subway_schedule(519, 1)
    assert tt is not None
    # 평일 막차(firstLastFlag==2)의 departureTime = "24:40"(24시간+ 포맷).
    assert tt.last_by_day[1] == "24:40"


async def test_bus_lane_detail_returns_last_time():
    async def handler(_):
        return httpx.Response(200, json=BUS_LANE_FIXTURE)

    times = await _client(handler).bus_lane_detail(1050)
    assert times is not None
    assert times.last_time == "24:05"  # 기점 기준 막차


async def test_no_route_in_station_search_returns_empty():
    async def handler(_):
        return httpx.Response(200, json={"error": {"msg": "결과 없음", "code": "-9"}})

    assert await _client(handler).search_stations("없는정류장") == []


async def test_search_stations_maps_to_placeref():
    async def handler(_):
        return httpx.Response(200, json=STATION_FIXTURE)

    stations = await _client(handler).search_stations("신도림역")
    assert all(isinstance(s, PlaceRef) for s in stations)
    s = stations[0]
    assert s.name == "신도림역"
    assert 126.0 < s.x < 127.5 and 37.0 < s.y < 38.0  # 경도/위도 무swap
