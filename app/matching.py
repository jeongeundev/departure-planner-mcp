"""장소명 → 좌표 후보 단일특정 (순수 로직, 외부 의존 없음).

카카오 키워드 검색은 역을 호선별로 쪼개("신도림역 1호선"/"2호선") 반환하고 상가도
섞어 주므로 "정규화 exact 유일"만으로는 역이 해소되지 않는다. 4단계로 해소(ADR-009):

1. 타입 필터 — query가 "역"으로 끝나고 지하철역(category SW8) 후보가 있으면 SW8만 남긴다.
   (상가 "신도림역약국"은 역과 같은 좌표라 클러스터링으론 못 떼냄 → 필터가 먼저)
2. base名 exact — SW8명 "{역명} {노선}"에서 노선을 떼어 query와 정확 일치만 추린다.
   (도림천역·인천시청역 등 다른 역 제외)
3. 좌표 클러스터링 — 같은 base名 후보를 반경 1km로 묶는다(동일역 호선 분산 최대 ~450m,
   도시 간 동명역은 ≥30km라 안전; ADR-009 캘리브레이션).
4. 판정 — 군집 1개면 대표(클린 base名 + 중심 좌표)로 단일특정, 2개↑(전국 '시청역'처럼
   멀리 떨어진 진짜 다른 곳)이면 임의 선택 금지하고 군집별 대표를 후보로 되묻는다.

역이 아닌 일반 질의·base名 불일치는 일반 스코어링(suffix/prefix/substring)으로 후보를
돌려주되, 공식 명칭이 수식어를 앞에 붙여 exact가 실패하는 경우("양천도서관" →
"서울특별시교육청양천도서관")는 최상위가 suffix 매치이고 점수>0 후보가 전부 한 군집
(사실상 같은 곳)이면 그 후보로 단일특정한다(ADR-015). 파생 시설(질의+덧말,
"양천도서관 주차장")이나 띄어진 꼬리 토큰(다른 업소의 지점·위치, "롯데시네마 신도림")이
최상위면 승격하지 않는다.

동네 이름은 대중교통 도메인에서 흔히 그 역이 앵커다("신도림"→신도림역). 위 파이프라인이
confident에 실패했을 때만, 최후 폴백으로 후보 중 지하철역(SW8)을 본다 — base名이 정확히
"{질의}역"(신도림→신도림역·강남→강남역)이거나, 그런 역이 없을 때 역명이 질의로 시작하는
확장(홍대→홍대입구역, 확장 후보의 역명이 단 하나일 때만)이면서, 그 역들이 좌표상 한 역
(군집 1개)으로 모이면 그 역으로 승격한다. 여러 지역에 흩어지면(시청→서울·대전·부산 시청역)
승격하지 않고 되묻기를 유지한다(임의 선택 금지).
"""

from __future__ import annotations

import math
import re
from dataclasses import dataclass, field

from app.models import PlaceRef

# 정규화: 소문자화 후 한글·영숫자만 남긴다(공백·구두점·괄호 제거).
_NORMALIZE_PAT = re.compile(r"[^0-9a-z가-힣]")
# 공백 보존 정규화 — suffix가 본체에 붙었는지("…교육청양천도서관") 띄어진 꼬리 토큰인지
# ("롯데시네마 신도림") 구분용.
_NORMALIZE_KEEP_SPACE_PAT = re.compile(r"[^0-9a-z가-힣 ]")

_SUBWAY_CATEGORY = "SW8"  # 카카오 지하철역 category_group_code
# 동일역(호선별 분신) 판정 반경. 실측: 서울역 호선 분산 450m < 1km << 도시 간 동명역 30km+.
_CLUSTER_RADIUS_M = 1000.0

# 일반 스코어 단계 — exact > suffix > prefix > substring > 무관.
# suffix > prefix: 한국 공식 명칭은 수식어가 앞에 붙고("서울특별시교육청양천도서관"),
# 파생 시설은 질의 뒤에 덧붙는다("양천도서관 주차장") — 질의로 끝나면 그 장소일 공산이 큼.
_SCORE_EXACT = 1.0
_SCORE_SUFFIX = 0.9
_SCORE_PREFIX = 0.8
_SCORE_SUBSTRING = 0.6
_SCORE_NONE = 0.0

# 되묻기 후보 상한 — 응답 크기 최소화(PlayMCP), 상위 순위만 노출(발견 3).
_MAX_CANDIDATES = 5


@dataclass
class MatchResult:
    """매칭 결과. confident가 있으면 단일특정, 없으면 candidates로 LLM이 되묻는다."""

    query: str
    confident: PlaceRef | None = None
    candidates: list[PlaceRef] = field(default_factory=list)


def _normalize(text: str) -> str:
    """소문자화 + 한글·영숫자만 남겨 '지저분한' 표기 차이를 흡수한다."""
    return _NORMALIZE_PAT.sub("", text.lower())


def _base_name(place: PlaceRef) -> str:
    """지하철역(SW8)명 "{역명} {노선}"에서 노선 토큰을 떼어 역명만. 그 외는 원래 이름."""
    if place.category == _SUBWAY_CATEGORY and " " in place.name:
        return place.name.rsplit(" ", 1)[0]
    return place.name


def _base_norm(place: PlaceRef) -> str:
    """base名(역명, 노선 제거)을 정규화 — 역 승격 폴백의 이름 비교용."""
    return _normalize(_base_name(place))


def _haversine_m(a: PlaceRef, b: PlaceRef) -> float:
    """두 좌표(x=경도,y=위도) 간 대원거리(m)."""
    r = 6371000.0
    lat1, lat2 = math.radians(a.y), math.radians(b.y)
    dlat = math.radians(b.y - a.y)
    dlon = math.radians(b.x - a.x)
    h = math.sin(dlat / 2) ** 2 + math.cos(lat1) * math.cos(lat2) * math.sin(dlon / 2) ** 2
    return 2 * r * math.asin(math.sqrt(h))


def _cluster(places: list[PlaceRef], radius_m: float) -> list[list[PlaceRef]]:
    """좌표 근접(반경 내) 후보를 단일연결로 묶는다(union-find). n이 작아 O(n²)."""
    parent = list(range(len(places)))

    def find(i: int) -> int:
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i

    for i in range(len(places)):
        for j in range(i + 1, len(places)):
            if _haversine_m(places[i], places[j]) <= radius_m:
                parent[find(i)] = find(j)

    groups: dict[int, list[PlaceRef]] = {}
    for i, place in enumerate(places):
        groups.setdefault(find(i), []).append(place)
    return list(groups.values())


def _representative(cluster: list[PlaceRef]) -> PlaceRef:
    """군집 대표 — 클린 base名 + 중심(평균) 좌표. 경로엔 중심점이면 충분."""
    cx = sum(p.x for p in cluster) / len(cluster)
    cy = sum(p.y for p in cluster) / len(cluster)
    return PlaceRef(
        name=_base_name(cluster[0]),
        x=cx,
        y=cy,
        address=cluster[0].address,
        category=cluster[0].category,
    )


def _suffix_attached(raw_name: str, query: str) -> bool:
    """suffix 매치가 본체에 붙어 있는지 — 붙음("서울특별시교육청양천도서관")=공식 명칭
    수식어라 그 장소, 띄어짐("롯데시네마 신도림")=다른 업소의 지점·위치 토큰이라 아님."""
    spaced = _NORMALIZE_KEEP_SPACE_PAT.sub("", raw_name.lower()).rstrip()
    return not spaced.endswith(" " + query)


def _score(query: str, raw_name: str) -> float:
    """정규화된 query와 원본 name의 유사도 점수. 둘 중 하나라도 비면 0."""
    name = _normalize(raw_name)
    if not query or not name:
        return _SCORE_NONE
    if query == name:
        return _SCORE_EXACT
    if name.endswith(query) and _suffix_attached(raw_name, query):
        return _SCORE_SUFFIX
    if name.startswith(query):
        return _SCORE_PREFIX
    if query in name:
        return _SCORE_SUBSTRING
    return _SCORE_NONE


def _ranked_candidates(query: str, places: list[PlaceRef]) -> list[PlaceRef]:
    """일반 스코어링 폴백 — 점수>0 후보를 점수순(동점이면 짧은 이름·사전순)으로."""
    q = _normalize(query)
    scored = [(p, _score(q, p.name)) for p in places]
    scored.sort(key=lambda t: (-t[1], len(t[0].name), t[0].name))
    return [p for p, s in scored if s > _SCORE_NONE]


def _match_place_core(query: str, candidates: list[PlaceRef]) -> MatchResult:
    """핵심 파이프라인 — 타입필터→base名 exact→클러스터링→판정(4단계, 모듈 docstring)."""
    q = _normalize(query)

    # 1) 타입 필터 — 역 질의면 지하철역(SW8) 우선.
    pool = candidates
    if query.strip().endswith("역"):
        stations = [c for c in candidates if c.category == _SUBWAY_CATEGORY]
        if stations:
            pool = stations

    # 2) base名 exact 일치.
    exact = [c for c in pool if _normalize(_base_name(c)) == q]
    if exact:
        # 3) 좌표 클러스터링 → 4) 판정.
        clusters = _cluster(exact, _CLUSTER_RADIUS_M)
        if len(clusters) == 1:
            return MatchResult(query=query, confident=_representative(clusters[0]))
        # 여러 군집 = 멀리 떨어진 진짜 다른 곳 → 임의 선택 금지, 군집별 대표로 되묻기.
        reps = sorted(
            (_representative(c) for c in clusters), key=lambda p: (p.name, p.x)
        )
        return MatchResult(query=query, candidates=reps[:_MAX_CANDIDATES])

    # 일반 폴백 — 수식어가 앞에 붙는 공식 명칭(suffix 매치)이 최상위이고 점수>0 후보가
    # 전부 한 군집(사실상 같은 곳)이면 단일특정(ADR-015). 그 외엔 후보만 돌려 되묻는다.
    ranked = _ranked_candidates(query, pool)
    if (
        ranked
        and _score(q, ranked[0].name) >= _SCORE_SUFFIX
        and len(_cluster(ranked, _CLUSTER_RADIUS_M)) == 1
    ):
        return MatchResult(query=query, confident=ranked[0])
    return MatchResult(query=query, candidates=ranked[:_MAX_CANDIDATES])


def match_place(query: str, candidates: list[PlaceRef]) -> MatchResult:
    """query를 좌표 후보와 매칭해 단일특정/되묻기를 판정한다(모듈 docstring 참조).

    핵심 파이프라인이 confident에 실패한 경우에 한해, 최후 폴백으로 지하철역 승격을
    시도한다 — 성공 경로(confident)는 절대 바꾸지 않는다.
    """
    result = _match_place_core(query, candidates)
    if result.confident is not None:
        return result
    station = _promote_station(query, candidates)
    if station is not None:
        return MatchResult(query=query, confident=station)
    return result


def _promote_if_one_cluster(stations: list[PlaceRef]) -> PlaceRef | None:
    """역 후보가 좌표상 한 역(군집 1개)으로 모이면 대표로 승격, 흩어지면 승격 안 함."""
    clusters = _cluster(stations, _CLUSTER_RADIUS_M)
    if len(clusters) == 1:
        return _representative(clusters[0])
    return None


def _promote_station(query: str, candidates: list[PlaceRef]) -> PlaceRef | None:
    """동네명→역 앵커 폴백 — 후보 중 지하철역(SW8)이 질의를 확장하는 하나의 역으로
    모이면 그 역으로 승격한다(대중교통 도메인의 자연스러운 앵커).

    1차: base名이 정확히 "{질의}역"(신도림→신도림역·강남→강남역).
    2차(1차 무매치일 때만): 역명이 질의로 시작하는 확장(홍대→홍대입구역) — 단, 확장
    후보의 역명이 단 하나일 때만(신대방/신대방삼거리 같은 인접 이종역 오병합 차단).
    두 경우 모두 좌표상 한 역(군집 1개)일 때만 승격(임의 선택 금지).
    """
    q = _normalize(query)
    if not q:
        return None
    stations = [c for c in candidates if c.category == _SUBWAY_CATEGORY]
    if not stations:
        return None

    # 1차: base名 == "{질의}역".
    exact = [s for s in stations if _base_norm(s) == q + "역"]
    if exact:
        return _promote_if_one_cluster(exact)

    # 2차: 역명이 질의로 시작하는 확장 — 확장 후보의 역명이 유일할 때만.
    expansions = [
        s for s in stations if _base_norm(s).startswith(q) and _base_norm(s).endswith("역")
    ]
    if expansions and len({_base_norm(s) for s in expansions}) == 1:
        return _promote_if_one_cluster(expansions)
    return None
