"""서울 지하철 실시간 도착(realtimeStationArrival) 클라이언트 — 첫-leg 실시간 대기 enrichment용.

역명으로 조회해 그 역의 다음 열차(방면·도착 예정 초·데이터 생성 시각)를 준다(ADR-035).
서울 열린데이터광장 엔드포인트(swopenAPI.seoul.go.kr) — ODsay와 별개 인증키(SEOUL_SUBWAY_KEY).
서울 1~9호선 + 서울경전철 + 코레일 광역전철(경의중앙·수인분당 등) 커버(라이브 검증 2026-07-13).
데이터 없음(INFO-200: 새벽·비서울 역명·미운행)은 빈 리스트 → 서비스가 배차평균으로 degrade.
방향 매칭은 순수 엔진(engine.realtime) 몫 — 클라이언트는 파싱만.
"""

from __future__ import annotations

from urllib.parse import quote

import httpx

# SubwayArrival·_toward(방향 매칭 파싱)는 순수 엔진에 두고 여기서 재수출 — 엔진 무의존 유지
# (odsay_client가 RouteInput을 engine.schedule에서 가져오는 것과 같은 방향, ADR-035).
from app.engine.realtime import SubwayArrival, _toward

__all__ = ["SeoulSubwayApiError", "SeoulSubwayClient", "SubwayArrival", "_toward"]


class SeoulSubwayApiError(RuntimeError):
    """실시간 도착 API가 HTTP 오류를 냈을 때 — 서비스가 잡아 배차평균으로 degrade한다."""


class SeoulSubwayClient:
    """서울 실시간 지하철 도착 비동기 클라이언트(best-effort — 실패는 서비스가 흡수)."""

    DEFAULT_BASE_URL = "http://swopenAPI.seoul.go.kr/api/subway"

    def __init__(
        self,
        api_key: str,
        *,
        base_url: str = DEFAULT_BASE_URL,
        client: httpx.AsyncClient | None = None,
        rows: int = 20,
        timeout: float = 2.0,
    ) -> None:
        self._api_key = api_key
        self._base_url = base_url.rstrip("/")
        self._client = client or httpx.AsyncClient()
        self._rows = rows
        self._timeout = timeout

    async def realtime_arrivals(self, station_name: str) -> list[SubwayArrival]:
        """역명 → 접근 중 열차 목록. 데이터 없음(INFO-200)이면 []. HTTP 오류는 raise(best-effort).

        역명은 "역" 접미 없이(ODsay startName과 동일 형식). 상/하행·내/외선 모든 방향을 함께 준다 —
        우리 방향 선별은 engine.realtime.match_next_train이 방면역으로 판정한다.
        """
        path = f"{self._base_url}/{self._api_key}/json/realtimeStationArrival/0/{self._rows}/{quote(station_name)}"
        try:
            resp = await self._client.get(path, timeout=self._timeout)
            resp.raise_for_status()
            data = resp.json()
        except (httpx.HTTPStatusError, httpx.TransportError) as exc:
            # best-effort — HTTP 오류·timeout·연결오류를 한 예외로 묶어 서비스가 degrade하게 한다.
            raise SeoulSubwayApiError(str(exc)) from exc
        arrivals = data.get("realtimeArrivalList")
        if not arrivals:  # INFO-200(데이터 없음)·비서울 역명 → 빈 리스트(degrade)
            return []
        return [_to_arrival(it) for it in arrivals]

    async def aclose(self) -> None:
        await self._client.aclose()


def _to_arrival(it: dict) -> SubwayArrival:
    headsign = it.get("trainLineNm")
    return SubwayArrival(
        line_id=str(it.get("subwayId") or ""),
        toward=_toward(headsign),
        headsign=headsign,
        terminal=it.get("bstatnNm"),
        wait_seconds=_int_or_none(it.get("barvlDt")),
        msg=it.get("arvlMsg2"),
        data_time=it.get("recptnDt"),
    )


def _int_or_none(v: object) -> int | None:
    try:
        return int(v)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None
