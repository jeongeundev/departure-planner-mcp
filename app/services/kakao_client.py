"""카카오 로컬 키워드 검색 클라이언트 (지오코딩 주력, 외부 호출 격리).

키워드/주소 → 좌표 후보(PlaceRef). 인증은 `Authorization: KakaoAK {키}` 헤더(쿼리 아님).
응답 `documents[]`: `x`(경도)·`y`(위도)·`place_name`·`address_name`/`road_address_name`.
좌표 규약(ADR-006): 카카오 x=경도·y=위도라 PlaceRef에 swap 없이 그대로 매핑.

⚠️ 식별자·로그·응답에 "kakao" 노출은 무방하나 MCP 서버명/tool명엔 금지(PlayMCP).
"""

from __future__ import annotations

import asyncio

import httpx

from app.models import PlaceRef


class KakaoClient:
    """카카오 로컬 OpenAPI 비동기 클라이언트."""

    DEFAULT_BASE_URL = "https://dapi.kakao.com"

    def __init__(
        self,
        rest_key: str,
        *,
        base_url: str = DEFAULT_BASE_URL,
        client: httpx.AsyncClient | None = None,
        max_retries: int = 3,
        retry_backoff: float = 0.5,
    ) -> None:
        self._rest_key = rest_key
        self._base_url = base_url.rstrip("/")
        self._client = client or httpx.AsyncClient()
        self._max_retries = max_retries
        self._retry_backoff = retry_backoff

    async def search_keyword(
        self, query: str, *, size: int = 15, category_group_code: str | None = None
    ) -> list[PlaceRef]:
        """키워드(역명·장소)로 좌표 후보를 조회한다. 없으면 [].

        category_group_code(예: SW8=지하철역)를 주면 그 카테고리로 좁혀 재질의한다(동네명→역
        승격 재료 공급, ADR-022). None이면 미포함 — 기본 요청과 동일하다.
        """
        params: dict[str, object] = {"query": query, "size": size}
        if category_group_code is not None:
            params["category_group_code"] = category_group_code
        body = await self._get("/v2/local/search/keyword.json", **params)
        return [_to_place(doc) for doc in body.get("documents") or []]

    async def search_address(self, query: str, *, size: int = 10) -> list[PlaceRef]:
        """정식 주소(도로명·지번) 문자열을 좌표로 특정한다. 없으면 [].

        키워드 검색은 주소 문자열을 이름 유사도로 못 걸러내므로(장소명이 아님),
        지오코딩이 키워드로 실패했을 때의 폴백 경로다(service._match_place).
        """
        body = await self._get("/v2/local/search/address.json", query=query, size=size)
        return [_addr_to_place(doc) for doc in body.get("documents") or []]

    async def _get(self, path: str, **params: object) -> dict:
        """KakaoAK 헤더로 GET. 일시 오류(연결·5xx)는 지수백오프 재시도, 4xx는 즉시 전파."""
        url = f"{self._base_url}{path}"
        headers = {"Authorization": f"KakaoAK {self._rest_key}"}
        for attempt in range(self._max_retries + 1):
            try:
                resp = await self._client.get(url, params=params, headers=headers)
                resp.raise_for_status()
                return resp.json()
            except (httpx.TransportError, httpx.HTTPStatusError) as exc:
                # 4xx는 영구 오류라 즉시 전파하되, 429(과호출)·408(타임아웃)은 일시적 → 재시도.
                status = exc.response.status_code if isinstance(exc, httpx.HTTPStatusError) else None
                permanent = status is not None and status < 500 and status not in (408, 429)
                if permanent or attempt == self._max_retries:
                    raise
                await asyncio.sleep(self._retry_backoff * (2**attempt))
        raise AssertionError("unreachable")


def _to_place(doc: dict) -> PlaceRef:
    """카카오 키워드 document → PlaceRef. x=경도·y=위도 그대로, 주소는 도로명 우선."""
    return PlaceRef(
        name=doc["place_name"],
        x=float(doc["x"]),
        y=float(doc["y"]),
        address=doc.get("road_address_name") or doc.get("address_name") or None,
        category=doc.get("category_group_code") or None,  # 역=SW8 (장소 해소 타입필터)
    )


def _addr_to_place(doc: dict) -> PlaceRef:
    """카카오 주소 document → PlaceRef. place_name이 없으므로 건물명>주소명을 이름으로."""
    road = doc.get("road_address") or {}
    name = road.get("building_name") or doc.get("address_name") or "주소"
    return PlaceRef(
        name=name,
        x=float(doc["x"]),
        y=float(doc["y"]),
        address=doc.get("address_name") or None,
        category=None,  # 주소엔 category_group_code 없음
    )
