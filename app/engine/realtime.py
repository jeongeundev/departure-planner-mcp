"""첫-leg 실시간 대기 — 방향 매칭 + 출발 타이밍 문구(순수 로직, ADR-035).

서울 지하철 실시간 도착을 우리 진행 방향으로 선별하고, '지금 나갈지'를 돕는 문구로 만든다.
외부 의존 0 — 클라이언트(seoul_subway_client)가 이 SubwayArrival을 채워 넘긴다.

방향 매칭 규칙(라이브 실측 2026-07-13): 실시간 열차의 방면역(trainLineNm의 'Y방면')이 우리
경유역 목록(ODsay passStopList의 승차역 이후 역들)에 있으면 우리 방향이다. 순환선(내/외선)·
상하행 노선 모두 이 규칙 하나로 판정된다 — 노선별 상하행 테이블이 필요 없다.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass


@dataclass(frozen=True)
class SubwayArrival:
    """realtimeStationArrival 1건 — 특정 역에 접근 중인 열차 1대(클라이언트가 파싱해 채운다)."""

    line_id: str  # subwayId "1002"(2호선) 등
    toward: str | None  # 방면역(trainLineNm 파싱) — 방향 매칭 키
    headsign: str | None  # trainLineNm 원문 "성수행 - 역삼방면"
    terminal: str | None  # bstatnNm 종착역
    wait_seconds: int | None  # barvlDt 도착 예정(초)
    msg: str | None  # arvlMsg2 표시 메시지 "전역 도착"·"4분 30초 후"
    data_time: str | None  # recptnDt 데이터 생성 시각(실시간 시각 보존)


@dataclass(frozen=True)
class BusArrival:
    """getArrInfoByRoute·getStationByUid 1건 — 정류소에 접근 중인 다음 버스(클라이언트가 파싱).

    arrival_message = arrmsg1 원문("8분44초후[4번째 전]"·"곧 도착"·"운행종료"). following_message =
    arrmsg2(그다음 버스). is_last = 이 버스가 막차인지(isLast1). bus_route_id로 ODsay busLocalBlID와
    매칭한다. 소요(초) 환산은 parse_bus_arrival_seconds(순수).
    """

    bus_route_id: str
    route_name: str | None  # rtNm "271"
    arrival_message: str | None
    is_last: bool
    following_message: str | None = None  # arrmsg2(그다음 버스)


_BUS_WAIT_RE = re.compile(r"(\d+)\s*분(?:\s*(\d+)\s*초)?\s*후")


def parse_bus_arrival_seconds(msg: str | None) -> int | None:
    """버스 도착 메시지 → 대기 초. '곧/전역 도착'=0, 'N분M초후'/'N분후'=환산, '운행종료'·미상=None.

    원시 나열이 아니라 출발 타이밍 판단에 쓸 초를 뽑는다(ADR-035). 막차 끊김·대기 등 숫자 없는
    메시지는 None → 서비스가 배차평균으로 degrade.
    """
    if not msg:
        return None
    if "곧 도착" in msg or "전역 도착" in msg:
        return 0
    m = _BUS_WAIT_RE.search(msg)
    if not m:
        return None
    return int(m.group(1)) * 60 + (int(m.group(2)) if m.group(2) else 0)


def bus_departure_guidance(arrival: BusArrival, *, boarding: str) -> str | None:
    """버스 실시간 → '지금 나갈지' 출발 타이밍 문구. 다음 버스 + (있으면) 그다음 버스(ADR-035).

    원시 도착 나열이 아니라 조언으로 노출한다(지도앱과 차별점 방어). 도착 메시지가 없으면 None.
    """
    if not arrival.arrival_message:
        return None
    route = arrival.route_name or "버스"
    text = f"{boarding} {route}번 버스 실시간: 다음 {arrival.arrival_message}"
    if arrival.following_message and "종료" not in arrival.following_message:
        text += f", 그다음 {arrival.following_message} — 놓치면 그만큼 늦어져요"
    if arrival.is_last:
        text += " (이 버스가 막차)"
    text += "."
    return text


def _toward(headsign: str | None) -> str | None:
    """trainLineNm "{종착}행 - {방면}방면 (급행?)" → 방면역명. 방면 없으면 None.

    "성수행 - 역삼방면" → "역삼", "수색행 - 응봉방면 (급행)" → "응봉".
    """
    if not headsign or "방면" not in headsign:
        return None
    seg = headsign.split("방면", 1)[0]  # "성수행 - 역삼"
    if "-" in seg:
        seg = seg.rsplit("-", 1)[1]
    return seg.strip() or None


def match_next_trains(
    next_stations: Sequence[str], arrivals: Sequence[SubwayArrival]
) -> list[SubwayArrival]:
    """우리 진행 방향(방면역 ∈ 경유역) 열차만, 도착 이른 순으로. 없으면 []((degrade 신호).

    next_stations = 승차역 이후 경유역(ODsay passStopList 순서). 방면역이 이 안에 있으면 우리
    방향이다. wait_seconds 없는 항목은 순서를 못 매기므로 제외(문구는 소요 기반).
    """
    ns = set(next_stations)
    ours = [
        a for a in arrivals if a.toward and a.toward in ns and a.wait_seconds is not None
    ]
    return sorted(ours, key=lambda a: a.wait_seconds)  # type: ignore[arg-type,return-value]


def _minutes(seconds: int) -> int:
    """초 → 올림 분(0초여도 최소 표기 위해 0은 0). 대기 안내는 보수적으로 올림."""
    return -(-seconds // 60) if seconds > 0 else 0


def departure_guidance(
    trains: Sequence[SubwayArrival], *, line_label: str, boarding: str
) -> str | None:
    """우리 방향 열차 목록 → '지금 나갈지' 판단 문구. 열차 없으면 None.

    원시 도착 나열이 아니라 출발 타이밍 조언(ADR-035): 다음 열차 시각 + (그다음 열차가 있으면)
    놓쳤을 때 추가 대기. 실시간 메시지(arvlMsg2)를 우선 인용하고 소요는 보수적 올림 분으로 보조.
    """
    if not trains:
        return None
    first = trains[0]
    line = line_label.replace("수도권 ", "")  # "수도권 2호선" → "2호선"
    head = first.msg or (f"약 {_minutes(first.wait_seconds)}분 후" if first.wait_seconds else "곧")
    text = f"{boarding} {line} 실시간: 다음 열차 {head}"
    if len(trains) > 1 and first.wait_seconds is not None and trains[1].wait_seconds is not None:
        gap = _minutes(trains[1].wait_seconds - first.wait_seconds)
        if gap > 0:
            text += f", 그다음 열차까지 약 {gap}분 더 — 놓치면 그만큼 늦어져요"
    text += "."
    return text
