"""카카오 로컬 키워드 검색 클라이언트 테스트 (httpx.MockTransport + 실응답 픽스처).

좌표 무swap(x=경도/y=위도) · KakaoAK 헤더 · 결과 없음→[] · PlaceRef 매핑.
"""

import json
from pathlib import Path

import httpx
import pytest

from app.models import PlaceRef
from app.services.kakao_client import KakaoClient

FIXTURE = json.loads(
    (Path(__file__).parent / "fixtures" / "kakao_keyword_sindorim.json").read_text(
        encoding="utf-8"
    )
)


def _client(handler):
    return KakaoClient("REST", client=httpx.AsyncClient(transport=httpx.MockTransport(handler)))


async def test_maps_documents_to_placeref():
    async def handler(_):
        return httpx.Response(200, json=FIXTURE)

    places = await _client(handler).search_keyword("신도림역")
    assert all(isinstance(p, PlaceRef) for p in places)
    first = places[0]
    assert first.name == "신도림역 1호선"
    # x=경도(126.x)·y=위도(37.x) — swap 없어야 한다.
    assert 126.0 < first.x < 127.5 and 37.0 < first.y < 38.0
    assert first.address  # 주소 채워짐


async def test_sends_kakaoak_header_and_query():
    seen = {}

    async def handler(request):
        seen["auth"] = request.headers.get("Authorization")
        seen["query"] = dict(request.url.params).get("query")
        return httpx.Response(200, json=FIXTURE)

    await _client(handler).search_keyword("신도림역")
    assert seen["auth"] == "KakaoAK REST"
    assert seen["query"] == "신도림역"


async def test_empty_documents_returns_empty():
    async def handler(_):
        return httpx.Response(200, json={"documents": [], "meta": {"total_count": 0}})

    assert await _client(handler).search_keyword("없는장소") == []


async def test_4xx_raises_not_retried():
    calls = {"n": 0}

    async def handler(_):
        calls["n"] += 1
        return httpx.Response(401, json={"error": "unauthorized"})

    with pytest.raises(httpx.HTTPStatusError):
        await _client(handler).search_keyword("신도림역")
    assert calls["n"] == 1  # 4xx는 영구 오류 → 재시도 안 함


async def test_429_is_retried_then_succeeds():
    calls = {"n": 0}

    async def handler(_):
        calls["n"] += 1
        if calls["n"] == 1:
            return httpx.Response(429, text="Too Many Requests")  # 일시적 과호출
        return httpx.Response(200, json=FIXTURE)

    client = KakaoClient(
        "REST",
        client=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
        retry_backoff=0,
    )
    places = await client.search_keyword("신도림역")
    assert calls["n"] == 2 and places  # 429 후 재시도해 성공
