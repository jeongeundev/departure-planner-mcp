"""ODsay 대중교통 길찾기·정류장 검색 클라이언트 (외부 호출 격리).

- search_routes: searchPubTransPathT의 다중 후보 path[]를 RouteInput으로 정규화.
    mode(pathType)·소요(totalTime)·도보(subPath trafficType=3 sectionTime 합산)·환승(탑승수-1)·
    요금·역명, 그리고 심야(번호 N접두)·저빈도(checkIntervalTimeOverYn) 플래그를 채운다.
    큐레이션·역산은 engine.schedule의 순수 함수 몫.
- search_stations: 정류장명 → 좌표(PlaceRef), 지오코딩 보강용.

ODsay는 HTTP 200이라도 봉투 `{"error": {"code","msg"}}`로 실패를 알린다.
음수 code(-8/-9/-98/-99…=검색결과·거리류)는 무경로로 보고 [], 양수 code(3/4/500…=요청·서버
오류)는 OdsayApiError로 전파한다. 좌표 규약(ADR-006): ODsay X=경도·Y=위도라 swap 없음.
ToS: 응답 출처에 "powered by ODsay" 표기 의무(models.ROUTE_DISCLAIMER).
"""

from __future__ import annotations

import asyncio

import httpx

from app.engine.schedule import RouteInput
from app.models import PlaceRef, RouteMode

_PATH_MODE = {1: RouteMode.SUBWAY, 2: RouteMode.BUS, 3: RouteMode.MIXED}


class OdsayApiError(RuntimeError):
    """ODsay가 무경로가 아닌(요청·서버) 오류 code를 반환했을 때."""

    def __init__(self, code: str, msg: str) -> None:
        super().__init__(f"ODsay API error {code}: {msg}")
        self.code = code
        self.msg = msg


class OdsayClient:
    """ODsay 대중교통 OpenAPI 비동기 클라이언트."""

    DEFAULT_BASE_URL = "https://api.odsay.com/v1/api"

    def __init__(
        self,
        api_key: str,
        *,
        base_url: str = DEFAULT_BASE_URL,
        client: httpx.AsyncClient | None = None,
        max_retries: int = 3,
        retry_backoff: float = 0.5,
        max_concurrency: int = 4,
    ) -> None:
        self._api_key = api_key
        self._base_url = base_url.rstrip("/")
        self._client = client or httpx.AsyncClient()
        self._max_retries = max_retries
        self._retry_backoff = retry_backoff
        # 동시 ODsay 호출 상한(발견 8). 무료 Basic의 rate 제한에 다구간·동시 요청이 429를
        # 맞는 걸 예방 — 재시도(ADR-010)는 백업. 프로세스에 클라이언트 1개라 전역 제한 효과.
        self._sem = asyncio.Semaphore(max_concurrency)

    async def search_routes(
        self, sx: float, sy: float, ex: float, ey: float, *, search_path_type: int = 0
    ) -> list[RouteInput]:
        """출발(sx=경도,sy=위도)→도착 대중교통 후보를 RouteInput으로. 무경로면 []."""
        data = await self._get(
            "searchPubTransPathT", SX=sx, SY=sy, EX=ex, EY=ey, SearchPathType=search_path_type
        )
        if data is None:  # 무경로(음수 code)
            return []
        paths = (data.get("result") or {}).get("path") or []
        return [_to_route(p) for p in paths]

    async def search_stations(self, name: str) -> list[PlaceRef]:
        """정류장명 → 좌표 후보(PlaceRef). 결과 없으면 []."""
        data = await self._get("searchStation", stationName=name)
        if data is None:
            return []
        stations = (data.get("result") or {}).get("station") or []
        return [_to_station(s) for s in stations]

    async def _get(self, operation: str, **params: object) -> dict | None:
        """apiKey 쿼리로 GET. error 봉투 분기(무경로 None / 오류 raise), 일시 오류 재시도."""
        url = f"{self._base_url}/{operation}"
        query = {"apiKey": self._api_key, "lang": 0, **params}
        for attempt in range(self._max_retries + 1):
            try:
                # 세마포어는 HTTP 왕복만 점유 — 백오프 sleep 중엔 슬롯을 놓아 처리량 유지.
                async with self._sem:
                    resp = await self._client.get(url, params=query)
                    resp.raise_for_status()
                    data = resp.json()
                error = data.get("error")
                if error:
                    # ODsay는 error를 dict 또는 [dict]로, 키는 msg/message로 비일관 반환.
                    err = error[0] if isinstance(error, list) else error
                    code = str(err.get("code", ""))
                    if code.strip().startswith("-"):  # 검색결과 없음·거리류 → 무경로
                        return None
                    raise OdsayApiError(code, err.get("message") or err.get("msg") or "")
                return data
            except (httpx.TransportError, httpx.HTTPStatusError) as exc:
                # 4xx는 영구 오류라 즉시 전파하되, 429(과호출)·408(타임아웃)은 일시적 → 재시도.
                status = exc.response.status_code if isinstance(exc, httpx.HTTPStatusError) else None
                permanent = status is not None and status < 500 and status not in (408, 429)
                if permanent or attempt == self._max_retries:
                    raise
                await asyncio.sleep(self._retry_backoff * (2**attempt))
        raise AssertionError("unreachable")


def _to_route(path: dict) -> RouteInput:
    """ODsay path 후보 → RouteInput(정규화). 도보는 subPath 합산, 환승은 탑승수-1."""
    info = path["info"]
    subpaths = path.get("subPath") or []
    walk = sum(sp.get("sectionTime", 0) for sp in subpaths if sp.get("trafficType") == 3)
    boardings = info.get("busTransitCount", 0) + info.get("subwayTransitCount", 0)
    mode = _PATH_MODE.get(path.get("pathType"), RouteMode.MIXED)
    return RouteInput(
        mode=mode.value,
        total_time_min=info["totalTime"],
        walk_min=walk,
        transfer_count=max(boardings - 1, 0),
        payment=info.get("payment"),
        first_station=info.get("firstStartStation"),
        last_station=info.get("lastEndStation"),
        night_only=_is_night_only(subpaths),
        low_frequency=info.get("checkIntervalTimeOverYn") == "Y",
        transit_intervals=_transit_intervals(subpaths),
        path_summary=_path_summary(subpaths),
    )


def _leg_label(sp: dict) -> str:
    """대중교통 leg 라벨. 지하철=노선명 그대로(lane.name), 버스='버스 {busNo}'(대안 최대 3개 ·join)."""
    lanes = sp.get("lane") or []
    if sp.get("trafficType") == 2:  # 버스
        buses = [str(o.get("busNo", "")).strip() for o in lanes if o.get("busNo")]
        return "버스 " + "·".join(buses[:3]) if buses else "버스"
    name = next((o.get("name") for o in lanes if o.get("name")), None)  # 지하철 노선명
    return name or "지하철"


def _path_summary(subpaths: list[dict]) -> str | None:
    """대중교통 leg(지하철=1·버스=2)를 '승차 -[라벨]- 하차'로 이어붙인 요약. 도보는 제외.

    다음 leg 승차역이 직전 하차역과 같으면 승차역을 생략해 이어붙이고(환승 연결), 다르면
    ' → 승차역'으로 끊는다(도보 이동 등). 대중교통 leg가 없으면 None.
    """
    parts: list[str] = []
    prev_end: str | None = None
    for sp in subpaths:
        if sp.get("trafficType") not in (1, 2):  # 도보(3) 제외
            continue
        start, end = sp.get("startName"), sp.get("endName")
        label = _leg_label(sp)
        if not parts:
            parts.append(f"{start} -[{label}]- {end}")
        elif start == prev_end:
            parts.append(f" -[{label}]- {end}")
        else:
            parts.append(f" → {start} -[{label}]- {end}")
        prev_end = end
    return "".join(parts) or None


def _transit_intervals(subpaths: list[dict]) -> tuple[int, ...]:
    """대중교통 leg(지하철=1·버스=2)의 배차간격(분)을 탑승 순서대로. 도보(3)는 제외.

    ODsay intervalTime은 subPath 레벨 필드(lane 레벨은 항상 None). 없으면 0(미상)으로
    두면 배차대기 계산에서 0으로 취급된다(engine.buffer._headway_wait).
    """
    return tuple(
        int(sp.get("intervalTime") or 0)
        for sp in subpaths
        if sp.get("trafficType") in (1, 2)
    )


def _is_night_only(subpaths: list[dict]) -> bool:
    """어느 버스 leg든 대체노선(lane)이 전부 심야(번호 N접두)면 경로는 심야 전용.

    한 leg의 lane은 같은 구간을 잇는 버스 대안 목록 — 일반버스가 하나라도 있으면
    주간 운행 가능(심야 아님). 모든 대안이 N접두여야 그 leg가 심야 의존이다.
    """
    for sp in subpaths:
        if sp.get("trafficType") != 2:  # 버스만
            continue
        lanes = sp.get("lane") or []
        if lanes and all(str(o.get("busNo", "")).startswith("N") for o in lanes):
            return True
    return False


def _to_station(station: dict) -> PlaceRef:
    """ODsay station → PlaceRef. x=경도·y=위도 그대로. stationClass 1=지하철→SW8."""
    parts = [station.get(k) for k in ("cityName", "gu", "dong")]
    address = " ".join(p for p in parts if p) or None
    return PlaceRef(
        name=station["stationName"],
        x=float(station["x"]),
        y=float(station["y"]),
        address=address,
        category="SW8" if station.get("stationClass") == 1 else None,
    )
