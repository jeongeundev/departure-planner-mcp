"""서울 지하철 실시간 도착(realtimeStationArrival) 클라이언트 테스트.

역명→다음열차 파싱(방면·barvlDt·recptnDt), 데이터 없음(INFO-200)→[], best-effort(에러/timeout).
실응답 구조는 라이브 프로브(2026-07-13 08:25 강남/왕십리) 기준.
"""
from urllib.parse import unquote

import httpx
import pytest

from app.services.seoul_subway_client import (
    SeoulSubwayApiError,
    SeoulSubwayClient,
    SubwayArrival,
    _toward,
)

# 강남역 실응답 축약(2호선 내/외선 + 신분당 상/하행).
GANGNAM = {
    "errorMessage": {"status": 200, "code": "INFO-000", "message": "정상 처리되었습니다.", "total": 4},
    "realtimeArrivalList": [
        {"subwayId": "1002", "updnLine": "외선", "trainLineNm": "성수행 - 역삼방면",
         "bstatnNm": "성수", "barvlDt": "10", "arvlMsg2": "전역 도착", "recptnDt": "2026-07-13 08:25:06"},
        {"subwayId": "1002", "updnLine": "내선", "trainLineNm": "성수행 - 교대방면",
         "bstatnNm": "성수", "barvlDt": "60", "arvlMsg2": "2분 후 (역삼)", "recptnDt": "2026-07-13 08:25:06"},
        {"subwayId": "1077", "updnLine": "하행", "trainLineNm": "광교행 - 양재방면",
         "bstatnNm": "광교", "barvlDt": "0", "arvlMsg2": "[3]번째 전역", "recptnDt": "2026-07-13 08:26:35"},
    ],
}
NODATA = {"status": 500, "code": "INFO-200", "message": "해당하는 데이터가 없습니다.", "total": 0}


def _client(handler):
    return SeoulSubwayClient("KEY", client=httpx.AsyncClient(transport=httpx.MockTransport(handler)))


def test_toward_parses_bound_station():
    assert _toward("성수행 - 역삼방면") == "역삼"
    assert _toward("수색행 - 응봉방면 (급행)") == "응봉"  # 급행 접미 제거
    assert _toward("성수행") is None  # 방면 없음
    assert _toward(None) is None


async def test_realtime_arrivals_parses_list():
    async def handler(request):
        assert "realtimeStationArrival" in str(request.url)
        assert unquote(str(request.url)).endswith("/강남")  # 역명 경로(URL 인코딩 해제)
        return httpx.Response(200, json=GANGNAM)

    arrivals = await _client(handler).realtime_arrivals("강남")
    assert all(isinstance(a, SubwayArrival) for a in arrivals)
    assert len(arrivals) == 3
    a = arrivals[0]
    assert a.line_id == "1002" and a.toward == "역삼" and a.wait_seconds == 10
    assert a.terminal == "성수" and a.data_time == "2026-07-13 08:25:06"
    assert a.msg == "전역 도착"


async def test_no_data_returns_empty():
    async def handler(_):
        return httpx.Response(200, json=NODATA)  # INFO-200 (새벽·비서울 등)

    assert await _client(handler).realtime_arrivals("강남") == []


async def test_http_error_raises():
    async def handler(_):
        return httpx.Response(500, text="boom")

    with pytest.raises(SeoulSubwayApiError):
        await _client(handler).realtime_arrivals("강남")


async def test_station_name_url_encoded():
    seen = {}

    async def handler(request):
        seen["url"] = str(request.url)
        return httpx.Response(200, json=NODATA)

    await _client(handler).realtime_arrivals("서울")  # 한글 역명 인코딩
    assert "realtimeStationArrival/0/" in seen["url"]
