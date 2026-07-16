"""서울 버스(BIS, ws.bus.go.kr) 비동기 클라이언트 — 막차 역산·첫-leg 실시간 enrichment용(ADR-035).

두 조회:
- route_stops(busRouteId): getStaionByRoute → 노선의 정류소별 막차/첫차 시각(per-stop `lastTm`).
    막차 역산 소스(2026-07-14 실측 확정 — getStationByUid.lastTm는 노선 터미널값이라 오답).
- stop_arrivals(arsId): getStationByUid → 정류소에 접근 중인 노선별 다음 버스(arrmsg·isLast).

ODsay가 주는 busLocalBlID·startArsID를 그대로 busRouteId·arsId로 넣는다(변환 없음, ADR-035 ⓔ).
best-effort — HTTP 오류·timeout은 SeoulBusApiError로 묶어 서비스가 배차평균/unsupported로 degrade.
파싱 결과 타입(BusRouteStop·BusArrival)은 순수 엔진에 두고 여기서 재수출(엔진 무의존, 지하철과 동형).
"""

from __future__ import annotations

import httpx

from app.engine.last_train import BusRouteStop
from app.engine.realtime import BusArrival

__all__ = ["SeoulBusApiError", "SeoulBusClient", "BusRouteStop", "BusArrival"]


class SeoulBusApiError(RuntimeError):
    """버스 API가 HTTP 오류를 냈을 때 — 서비스가 잡아 degrade한다."""


class SeoulBusClient:
    """서울 버스 정보 비동기 클라이언트(best-effort — 실패는 서비스가 흡수)."""

    DEFAULT_BASE_URL = "http://ws.bus.go.kr/api/rest"

    def __init__(
        self,
        api_key: str,
        *,
        base_url: str = DEFAULT_BASE_URL,
        client: httpx.AsyncClient | None = None,
        timeout: float = 3.0,
    ) -> None:
        self._api_key = api_key
        self._base_url = base_url.rstrip("/")
        self._client = client or httpx.AsyncClient()
        self._timeout = timeout

    async def route_stops(self, bus_route_id: str) -> list[BusRouteStop]:
        """노선(busRouteId)의 정류소 목록 — 정류소별 막차/첫차 시각 포함. 데이터 없으면 []."""
        items = await self._get("busRouteInfo/getStaionByRoute", busRouteId=bus_route_id)
        return [_to_stop(it) for it in items]

    async def stop_arrivals(self, ars_id: str) -> list[BusArrival]:
        """정류소(arsId)에 접근 중인 노선별 다음 버스. 데이터 없으면 []."""
        items = await self._get("stationinfo/getStationByUid", arsId=ars_id)
        return [_to_arrival(it) for it in items]

    async def _get(self, path: str, **params: str) -> list[dict]:
        """GET → msgBody.itemList(항상 리스트로 정규화). HTTP 오류는 raise(best-effort)."""
        url = f"{self._base_url}/{path}"
        query = {"serviceKey": self._api_key, "resultType": "json", **params}
        try:
            resp = await self._client.get(url, params=query, timeout=self._timeout)
            resp.raise_for_status()
            data = resp.json()
        except (httpx.HTTPStatusError, httpx.TransportError) as exc:
            raise SeoulBusApiError(str(exc)) from exc
        items = (data.get("msgBody") or {}).get("itemList")
        if not items:  # 데이터 없음(headerCd≠0·빈 결과) → 빈 리스트(degrade)
            return []
        return items if isinstance(items, list) else [items]  # 단일 항목 dict 방어

    async def aclose(self) -> None:
        await self._client.aclose()


def _time_or_none(v: object) -> str | None:
    """BIS 시각 문자열 → 원문. 공백·":"(기점 등 막차 미상)은 None."""
    s = str(v).strip() if v is not None else ""
    return s if s and s != ":" else None


def _to_stop(it: dict) -> BusRouteStop:
    return BusRouteStop(
        seq=_int_or_zero(it.get("seq")),
        ars_id=str(it.get("arsId") or ""),
        st_id=str(it.get("station") or ""),
        station_name=it.get("stationNm"),
        last_time=_time_or_none(it.get("lastTm")),
        first_time=_time_or_none(it.get("beginTm")),
    )


def _to_arrival(it: dict) -> BusArrival:
    return BusArrival(
        bus_route_id=str(it.get("busRouteId") or ""),
        route_name=it.get("rtNm"),
        arrival_message=it.get("arrmsg1"),
        is_last=str(it.get("isLast1") or "0") == "1",
        following_message=it.get("arrmsg2"),
    )


def _int_or_zero(v: object) -> int:
    try:
        return int(v)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return 0
