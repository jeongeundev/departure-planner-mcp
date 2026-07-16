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
from dataclasses import dataclass

import httpx

from app.engine.last_train import SATURDAY, SUNDAY_HOLIDAY, WEEKDAY
from app.engine.schedule import RouteInput, RouteLeg
from app.models import PlaceRef, RouteMode

_PATH_MODE = {1: RouteMode.SUBWAY, 2: RouteMode.BUS, 3: RouteMode.MIXED}


@dataclass(frozen=True)
class SubwaySegment:
    """막차 경로의 지하철 구간 1개(subPath) — 그 구간 승차 막차·도착·환승 여유(ADR-035).

    board_time = 이 구간을 타는 막차 출발(예 여의도 5호선 00:28:40). slack_min = 직전 구간
    도착 후 이 열차까지의 여유(첫 구간은 None) — 최소인 구간이 병목(약한 고리).
    """

    line: str | None  # laneName "5호선"
    start_name: str | None
    board_time: str  # departureTime "00:28:40"
    arrive_time: str | None  # arrivalTime
    slack_min: int | None  # 환승 여유(분, 첫 구간 None)


@dataclass(frozen=True)
class SubwayLastRun:
    """subwayPathSchedule(MODE=4) 결과 — 첫 승차역 막차 출발시각(원문 문자열, 자정 넘김 미정규화).

    segments = 구간별 승차 막차 내역(환승역별 막차 표면화·병목 판정용, ADR-035). ODsay가 전
    구간을 한 응답으로 주므로 추가 콜 없이 파싱한다. 비어 있으면(구파싱 실패) 단일 시각만 사용.
    """

    board_time: str  # info.departureTime — SID에서 막차 타는 시각 "00:40:50"
    first_station: str | None
    last_station: str | None
    segments: tuple[SubwaySegment, ...] = ()


@dataclass(frozen=True)
class SubwayTimetable:
    """searchSubwaySchedule 정규화(폴백) — DAY 코드별 막차 시각(원문). 막차 없으면 그 day 키 없음."""

    last_by_day: dict[int, str]  # {DAY코드: departureTime} — firstLastFlag 2/3
    end_by_day: dict[int, str | None]  # 막차 행선지(중간 종착 판별용, 미검증)


@dataclass(frozen=True)
class BusLaneTimes:
    """busLaneDetail — 노선 기점 기준 첫·막차(원문). 정류소별 통과 시각은 ODsay 미제공."""

    last_time: str | None  # busLastTime "24:05"
    first_time: str | None  # busFirstTime
    bus_no: str | None


class OdsayApiError(RuntimeError):
    """ODsay가 무경로가 아닌(요청·서버) 오류 code를 반환했을 때."""

    def __init__(self, code: str, msg: str) -> None:
        super().__init__(f"ODsay API error {code}: {msg}")
        self.code = code
        self.msg = msg


class OdsayRateLimitError(RuntimeError):
    """ODsay 429(과호출)가 재시도 후에도 지속될 때 — 도구가 잡아 rate_limited status로 응답한다.

    무제한 재시도 대신, 재시도 소진 시 이 예외를 던져 도구 레벨에서 부분 결과를 날조하지 않고
    명확한 일시 불가 응답을 돌려주게 한다(ADR-034).
    """

    def __init__(self, retry_after: float | None = None) -> None:
        super().__init__("ODsay rate limit exceeded")
        self.retry_after = retry_after


# Retry-After 대기 상한(초) — 서버가 큰 값을 줘도 p99를 지키기 위한 안전 캡.
_RETRY_AFTER_CAP_S = 10.0


def _retry_after_seconds(resp: httpx.Response) -> float | None:
    """Retry-After 헤더(초 단위 정수) → 초. 없거나 HTTP-date/파싱 실패면 None(지수 backoff 폴백)."""
    raw = resp.headers.get("Retry-After")
    if not raw:
        return None
    try:
        return max(0.0, float(raw.strip()))
    except ValueError:
        return None  # HTTP-date 포맷 등은 지원 안 함 → 지수 backoff로 폴백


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

    async def subway_path_schedule(
        self, sid: int, eid: int, *, day: int, mode: int = 4
    ) -> SubwayLastRun | None:
        """지하철 SID→EID 시간표 경로(MODE=4=막차). 첫 승차역 막차 출발시각. 무경로면 None.

        환승 실시간표까지 ODsay가 반영하므로, 지하철 전 구간의 실현 가능한 막차 출발을 단일
        호출로 얻는다(우리 per-leg min 근사보다 정확 — ADR-033). TIME은 mode=4엔 무의미해 생략.
        """
        data = await self._get("subwayPathSchedule", SID=sid, EID=eid, MODE=mode, DAY=day)
        if data is None:
            return None
        paths = (data.get("result") or {}).get("path") or []
        if not paths:
            return None
        info = paths[0].get("info") or {}
        board = info.get("departureTime")
        if not board:
            return None
        return SubwayLastRun(
            board_time=board,
            first_station=info.get("firstStartStationName"),
            last_station=info.get("lastEndStationName"),
            segments=_parse_segments(paths[0].get("subPath") or []),
        )

    async def search_subway_schedule(
        self, station_id: int, way_code: int
    ) -> SubwayTimetable | None:
        """역·방면 시간표(폴백). 요일별 막차(firstLastFlag 2/3) 시각을 DAY 코드로 정규화.

        subwayPathSchedule 미가용 시 leg별 막차 근사용 — 행선지(중간 종착) 미검증이라
        서비스가 approximate=True로 표시한다. 결과 없으면 None.
        """
        data = await self._get("searchSubwaySchedule", stationID=station_id, wayCode=way_code)
        if data is None:
            return None
        result = data.get("result") or {}
        section_of_day = {
            WEEKDAY: "weekdaySchedule",
            SATURDAY: "saturdaySchedule",
            SUNDAY_HOLIDAY: "holidaySchedule",
        }
        last_by_day: dict[int, str] = {}
        end_by_day: dict[int, str | None] = {}
        for day, key in section_of_day.items():
            section = result.get(key) or {}
            entries = (section.get("up") or []) + (section.get("down") or [])
            last = next(
                (e for e in reversed(entries) if e.get("firstLastFlag") in (2, 3)), None
            )
            if last and last.get("departureTime"):
                last_by_day[day] = last["departureTime"]
                end_by_day[day] = last.get("endStationName")
        if not last_by_day:
            return None
        return SubwayTimetable(last_by_day=last_by_day, end_by_day=end_by_day)

    async def bus_lane_detail(self, bus_id: int) -> BusLaneTimes | None:
        """버스 노선 상세 — 기점 기준 첫·막차(원문). 정류소별 통과 시각은 없음. 결과 없으면 None."""
        data = await self._get("busLaneDetail", busID=bus_id)
        if data is None:
            return None
        result = data.get("result") or {}
        if not result.get("busLastTime") and not result.get("busFirstTime"):
            return None
        return BusLaneTimes(
            last_time=result.get("busLastTime"),
            first_time=result.get("busFirstTime"),
            bus_no=result.get("busNo"),
        )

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
                status = exc.response.status_code if isinstance(exc, httpx.HTTPStatusError) else None
                if status == 429:  # 과호출 — Retry-After 존중, 재시도 소진 시 graceful 신호
                    retry_after = _retry_after_seconds(exc.response)
                    if attempt == self._max_retries:
                        raise OdsayRateLimitError(retry_after) from exc
                    delay = (
                        min(retry_after, _RETRY_AFTER_CAP_S)
                        if retry_after is not None
                        else self._retry_backoff * (2**attempt)
                    )
                    await asyncio.sleep(delay)
                    continue
                # 4xx는 영구 오류라 즉시 전파하되, 408(타임아웃)·5xx는 일시적 → 재시도.
                permanent = status is not None and status < 500 and status != 408
                if permanent or attempt == self._max_retries:
                    raise
                await asyncio.sleep(self._retry_backoff * (2**attempt))
        raise AssertionError("unreachable")


def _hhmmss_to_sec(t: str | None) -> int | None:
    """"HH:MM:SS"/"HH:MM" → 자정 기준 초. 파싱 실패 None."""
    if not t:
        return None
    parts = t.split(":")
    try:
        h, m = int(parts[0]), int(parts[1])
        s = int(parts[2]) if len(parts) > 2 else 0
    except ValueError:
        return None
    return h * 3600 + m * 60 + s


def _slack_min(ready: str | None, board: str | None) -> int | None:
    """환승 준비(직전 도착) → 승차 막차까지 여유(분, 내림). 자정 넘김(음수) 보정. 실패 None."""
    a, b = _hhmmss_to_sec(ready), _hhmmss_to_sec(board)
    if a is None or b is None:
        return None
    diff = b - a
    if diff < 0:
        diff += 24 * 3600  # 23:59 → 00:11 같은 자정 넘김
    return diff // 60


def _parse_segments(subpaths: list[dict]) -> tuple[SubwaySegment, ...]:
    """막차 subPath → 지하철 구간별 (노선·승차역·막차·도착·환승 여유). 지하철 leg(laneName)만,
    환승/도보(laneName 없음)의 arrivalTime을 다음 구간 여유 계산의 준비 시각으로 쓴다(ADR-035)."""
    segs: list[SubwaySegment] = []
    prev_ready: str | None = None  # 직전 환승 도착(승차 준비) 시각
    for sp in subpaths:
        if sp.get("laneName"):  # 지하철 구간
            board = sp.get("departureTime")
            segs.append(
                SubwaySegment(
                    line=sp.get("laneName"),
                    start_name=sp.get("startName"),
                    board_time=board,
                    arrive_time=sp.get("arrivalTime"),
                    slack_min=_slack_min(prev_ready, board) if prev_ready else None,
                )
            )
        else:  # 환승/도보 — 도착 시각이 다음 승차 준비 시각
            prev_ready = sp.get("arrivalTime")
    return tuple(segs)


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
        legs=tuple(_to_leg(sp) for sp in subpaths),
    )


_TRAFFIC_KIND = {1: "subway", 2: "bus", 3: "walk"}


def _to_leg(sp: dict) -> RouteLeg:
    """subPath 1개 → RouteLeg(막차 역산용). 지하철=start/end ID·wayCode, 버스=lane busID.

    도보(trafficType 3)도 담는다 — 누적 소요 계산에 필요. 미상 trafficType은 도보로 취급.
    """
    kind = _TRAFFIC_KIND.get(sp.get("trafficType"), "walk")
    section = int(sp.get("sectionTime", 0) or 0)
    if kind == "walk":
        return RouteLeg(kind="walk", section_time_min=section)
    lanes = sp.get("lane") or []
    bus_ids = tuple(int(o["busID"]) for o in lanes if o.get("busID") is not None)
    # 승차역 이후 경유역(passStopList 순서에서 첫 역=승차역 제외) — 지하철 실시간 방향 매칭용(ADR-035).
    stations = (sp.get("passStopList") or {}).get("stations") or []
    next_stations = tuple(s.get("stationName") for s in stations[1:] if s.get("stationName"))
    # 서울 버스 막차/실시간용 BIS ID(ADR-035) — 버스 leg만. 대표(첫) lane의 busLocalBlID·busCityCode +
    # subPath의 승차정류소 arsID/localStationID. ODsay가 그대로 BIS 식별자라 변환 없음.
    lane0 = lanes[0] if lanes else {}
    return RouteLeg(
        kind=kind,
        section_time_min=section,
        start_id=sp.get("startID"),
        end_id=sp.get("endID"),
        way_code=sp.get("wayCode"),
        bus_ids=bus_ids,
        bus_local_bl_id=lane0.get("busLocalBlID") if kind == "bus" else None,
        start_ars_id=sp.get("startArsID") if kind == "bus" else None,
        start_local_station_id=sp.get("startLocalStationID") if kind == "bus" else None,
        bus_city_code=lane0.get("busCityCode") if kind == "bus" else None,
        start_name=sp.get("startName"),
        end_name=sp.get("endName"),
        label=_leg_label(sp),
        next_stations=next_stations,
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
