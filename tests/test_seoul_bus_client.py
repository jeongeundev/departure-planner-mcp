"""서울 버스(BIS, ws.bus.go.kr) 클라이언트 테스트 — 막차용 route_stops·실시간용 stop_arrivals.

응답 구조는 라이브 프로브(2026-07-14, 271번 광화문역) 기준. best-effort: HTTP 오류는 raise,
데이터 없음(itemList 부재)은 []. 단일 항목이 dict로 오는 BIS 특성도 방어한다.
"""
import httpx
import pytest

from app.engine.last_train import BusRouteStop
from app.engine.realtime import BusArrival
from app.services.seoul_bus_client import SeoulBusApiError, SeoulBusClient

# getStaionByRoute 축약(터미널 공백 + 광화문역 + 홍대입구역).
ROUTE_STOPS = {
    "msgHeader": {"headerMsg": "정상적으로 처리되었습니다.", "headerCd": "0", "itemCount": 0},
    "msgBody": {
        "itemList": [
            {"seq": "1", "station": "100000001", "arsId": "01001", "stationNm": "기점", "beginTm": ":", "lastTm": ":"},
            {"seq": "34", "station": "100000385", "arsId": "01010", "stationNm": "광화문역", "beginTm": "04:30", "lastTm": "23:12"},
            {"seq": "50", "station": "100000999", "arsId": "01020", "stationNm": "홍대입구역", "beginTm": "05:00", "lastTm": "23:45"},
        ]
    },
}
# getStationByUid 축약(정류소의 여러 노선 실시간).
STATION_UID = {
    "msgHeader": {"headerMsg": "정상적으로 처리되었습니다.", "headerCd": "0", "itemCount": 0},
    "msgBody": {
        "itemList": [
            {"rtNm": "271", "busRouteId": "100100047", "arrmsg1": "8분44초후[4번째 전]",
             "arrmsg2": "15분후[7번째 전]", "isLast1": "0", "isLast2": "0"},
            {"rtNm": "601", "busRouteId": "100100050", "arrmsg1": "곧 도착",
             "arrmsg2": "운행종료", "isLast1": "1", "isLast2": "0"},
        ]
    },
}
NO_DATA = {"msgHeader": {"headerMsg": "결과가 없습니다.", "headerCd": "4"}, "msgBody": {}}


def _client(handler):
    return SeoulBusClient("KEY", client=httpx.AsyncClient(transport=httpx.MockTransport(handler)))


async def test_route_stops_parses_per_stop_last_time():
    async def handler(request):
        assert "getStaionByRoute" in str(request.url)
        assert "busRouteId=100100047" in str(request.url)
        return httpx.Response(200, json=ROUTE_STOPS)

    stops = await _client(handler).route_stops("100100047")
    assert all(isinstance(s, BusRouteStop) for s in stops)
    assert len(stops) == 3
    gwang = next(s for s in stops if s.ars_id == "01010")
    assert gwang.seq == 34 and gwang.st_id == "100000385"
    assert gwang.station_name == "광화문역" and gwang.last_time == "23:12"
    # 기점(공백 ":")은 막차 미상 → None(단정 금지).
    terminal = next(s for s in stops if s.ars_id == "01001")
    assert terminal.last_time is None and terminal.first_time is None


async def test_stop_arrivals_parses_routes():
    async def handler(request):
        assert "getStationByUid" in str(request.url)
        assert "arsId=01010" in str(request.url)
        return httpx.Response(200, json=STATION_UID)

    arrivals = await _client(handler).stop_arrivals("01010")
    assert all(isinstance(a, BusArrival) for a in arrivals)
    assert len(arrivals) == 2
    a271 = next(a for a in arrivals if a.bus_route_id == "100100047")
    assert a271.route_name == "271" and a271.arrival_message == "8분44초후[4번째 전]"
    assert a271.is_last is False
    a601 = next(a for a in arrivals if a.bus_route_id == "100100050")
    assert a601.is_last is True  # isLast1="1"


async def test_no_data_returns_empty():
    async def handler(_):
        return httpx.Response(200, json=NO_DATA)

    assert await _client(handler).route_stops("100100047") == []
    assert await _client(handler).stop_arrivals("01010") == []


async def test_single_item_dict_handled():
    # BIS는 항목이 하나면 itemList를 dict로 주기도 한다 → 리스트로 정규화.
    single = {"msgHeader": {"headerCd": "0"}, "msgBody": {"itemList": ROUTE_STOPS["msgBody"]["itemList"][1]}}

    async def handler(_):
        return httpx.Response(200, json=single)

    stops = await _client(handler).route_stops("100100047")
    assert len(stops) == 1 and stops[0].ars_id == "01010"


async def test_http_error_raises():
    async def handler(_):
        return httpx.Response(500, text="boom")

    with pytest.raises(SeoulBusApiError):
        await _client(handler).route_stops("100100047")
    with pytest.raises(SeoulBusApiError):
        await _client(handler).stop_arrivals("01010")
