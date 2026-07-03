"""KMA 단기예보 클라이언트 테스트 (httpx.MockTransport + 실응답 픽스처).

resultCode 검증·items 파싱·NODATA(03)→[]·비정상 코드→에러. 픽스처는 실응답 trim.
"""

import json
from datetime import datetime
from pathlib import Path

import httpx
import pytest

from app.engine.forecast import pick_forecast
from app.services.kma_client import KmaApiError, KmaClient

FIXTURE = json.loads(
    (Path(__file__).parent / "fixtures" / "kma_vilage_fcst.json").read_text(encoding="utf-8")
)


def _client(handler):
    return KmaClient("KEY", client=httpx.AsyncClient(transport=httpx.MockTransport(handler)))


async def test_parses_items_from_fixture():
    async def handler(_):
        return httpx.Response(200, json=FIXTURE)

    items = await _client(handler).get_forecast_items(
        nx=60, ny=127, base_date="20260629", base_time="2000"
    )
    assert {"POP", "PTY", "SKY", "TMP"} <= {it["category"] for it in items}


async def test_items_feed_pick_forecast():
    async def handler(_):
        return httpx.Response(200, json=FIXTURE)

    items = await _client(handler).get_forecast_items(
        nx=60, ny=127, base_date="20260629", base_time="2000"
    )
    fc = pick_forecast(items, datetime(2026, 6, 29, 21, 0))
    assert fc is not None and fc.precip_prob == 30 and fc.precip_type == 0


async def test_nodata_returns_empty():
    nodata = {"response": {"header": {"resultCode": "03", "resultMsg": "NODATA_ERROR"}, "body": {}}}

    async def handler(_):
        return httpx.Response(200, json=nodata)

    assert (
        await _client(handler).get_forecast_items(
            nx=60, ny=127, base_date="20260629", base_time="2000"
        )
        == []
    )


async def test_error_code_raises():
    err = {"response": {"header": {"resultCode": "99", "resultMsg": "BOOM"}}}

    async def handler(_):
        return httpx.Response(200, json=err)

    with pytest.raises(KmaApiError):
        await _client(handler).get_forecast_items(
            nx=60, ny=127, base_date="20260629", base_time="2000"
        )


async def test_429_is_retried_then_succeeds():
    calls = {"n": 0}

    async def handler(_):
        calls["n"] += 1
        if calls["n"] == 1:
            return httpx.Response(429, text="Too Many Requests")  # 일시적 과호출
        return httpx.Response(200, json=FIXTURE)

    client = KmaClient(
        "KEY",
        client=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
        retry_backoff=0,
    )
    items = await client.get_forecast_items(nx=60, ny=127, base_date="20260629", base_time="2000")
    assert calls["n"] == 2 and items  # 429 후 재시도해 성공


async def test_max_retries_zero_no_retry():
    # 핫패스(plan_departure 내 날씨)는 재시도 0회로 주입 — 429라도 즉시 전파.
    calls = {"n": 0}

    async def handler(_):
        calls["n"] += 1
        return httpx.Response(429, text="Too Many Requests")

    client = KmaClient(
        "KEY",
        client=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
        retry_backoff=0,
    )
    with pytest.raises(httpx.HTTPStatusError):
        await client.get_forecast_items(
            nx=60, ny=127, base_date="20260629", base_time="2000", max_retries=0
        )
    assert calls["n"] == 1  # 재시도 0회


async def test_sends_servicekey_and_grid():
    seen = {}

    async def handler(request):
        seen["params"] = dict(request.url.params)
        return httpx.Response(200, json=FIXTURE)

    await _client(handler).get_forecast_items(
        nx=60, ny=127, base_date="20260629", base_time="2000"
    )
    assert seen["params"]["serviceKey"] == "KEY"
    assert seen["params"]["nx"] == "60" and seen["params"]["ny"] == "127"
    assert seen["params"]["base_time"] == "2000"
    # 예보 지평 전체(~+72h)를 받으려면 넉넉한 numOfRows가 필요 — 낮으면 첫 ~24h만 받아
    # 그 밖 시각이 슬롯 부재로 out_of_horizon 오판된다(라이브 발견: 내일 14시 확인 불가).
    assert seen["params"]["numOfRows"] == "1000"
