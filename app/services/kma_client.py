"""기상청 단기예보 OpenAPI 클라이언트 (외부 호출 격리).

약손 MfdsClient의 `_get` 패턴 미러: 공통 파라미터·resultCode 검증·지수백오프 재시도,
주입 가능한 httpx.AsyncClient(테스트는 MockTransport). 예보 슬롯 해석은 engine.forecast.

응답 봉투: {"response": {"header": {resultCode, resultMsg}, "body": {"items": {"item": [...]}}}}
resultCode "00"=정상, "03"=NODATA(빈 결과로 처리 — 지평 밖 등), 그 외=KmaApiError.
"""

from __future__ import annotations

import asyncio

import httpx


class KmaApiError(RuntimeError):
    """기상청 API가 정상('00')/NODATA('03') 외 결과코드를 반환했을 때."""

    def __init__(self, result_code: str, result_msg: str) -> None:
        super().__init__(f"KMA API error {result_code}: {result_msg}")
        self.result_code = result_code
        self.result_msg = result_msg


class KmaClient:
    """기상청 단기예보(getVilageFcst) 비동기 클라이언트."""

    DEFAULT_BASE_URL = "https://apis.data.go.kr/1360000/VilageFcstInfoService_2.0"

    def __init__(
        self,
        service_key: str,
        *,
        base_url: str = DEFAULT_BASE_URL,
        client: httpx.AsyncClient | None = None,
        max_retries: int = 3,
        retry_backoff: float = 0.5,
    ) -> None:
        self._service_key = service_key
        self._base_url = base_url.rstrip("/")
        self._client = client or httpx.AsyncClient()
        self._max_retries = max_retries
        self._retry_backoff = retry_backoff

    async def get_forecast_items(
        self,
        *,
        nx: int,
        ny: int,
        base_date: str,
        base_time: str,
        # 단기예보 지평(~+72h)을 한 페이지에 담기 위한 여유 크기(~78슬롯 × ~12카테고리 ≈ 950).
        # 낮으면 첫 ~24h만 받아 그 밖 시각이 슬롯 부재로 out_of_horizon 오판된다(라이브 발견).
        rows: int = 1000,
        max_retries: int | None = None,
        timeout: object = httpx.USE_CLIENT_DEFAULT,
    ) -> list[dict]:
        """격자(nx,ny)·발표(base_date/base_time)의 예보 item 리스트. NODATA면 [].

        max_retries·timeout은 호출 맥락별 주입(하드코딩 금지): 핫패스(plan_departure 내
        날씨)는 best-effort라 재시도 0회+짧은 timeout, 단독 get_weather는 재시도 유지+넉넉히.
        """
        body = await self._get(
            "getVilageFcst",
            max_retries=max_retries,
            timeout=timeout,
            base_date=base_date,
            base_time=base_time,
            nx=nx,
            ny=ny,
            numOfRows=rows,
            pageNo=1,
        )
        return (body.get("items") or {}).get("item") or []

    async def _get(
        self,
        operation: str,
        *,
        max_retries: int | None = None,
        timeout: object = httpx.USE_CLIENT_DEFAULT,
        **params: object,
    ) -> dict:
        """엔드포인트 호출 → body. resultCode 검증, 일시 오류(연결·5xx·429)는 지수백오프 재시도."""
        retries = self._max_retries if max_retries is None else max_retries
        url = f"{self._base_url}/{operation}"
        query = {"serviceKey": self._service_key, "dataType": "JSON", **params}
        for attempt in range(retries + 1):
            try:
                resp = await self._client.get(url, params=query, timeout=timeout)
                resp.raise_for_status()
                envelope = resp.json().get("response", {})
                header = envelope.get("header", {})
                result_code = header.get("resultCode")
                if result_code == "03":  # NODATA — 지평 밖 등, 빈 결과로 정상 처리
                    return {}
                if result_code not in (None, "00"):
                    raise KmaApiError(result_code, header.get("resultMsg", ""))
                return envelope.get("body") or {}
            except (httpx.TransportError, httpx.HTTPStatusError) as exc:
                # 4xx는 영구 오류라 즉시 전파하되, 429(과호출)·408(타임아웃)은 일시적 → 재시도.
                status = exc.response.status_code if isinstance(exc, httpx.HTTPStatusError) else None
                permanent = status is not None and status < 500 and status not in (408, 429)
                if permanent or attempt == retries:
                    raise
                await asyncio.sleep(self._retry_backoff * (2**attempt))
        raise AssertionError("unreachable")
