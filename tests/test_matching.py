"""장소명 단일특정 테스트 (순수 로직) — 타입필터→base名 exact→좌표 클러스터링→판정.

CRITICAL '임의 선택 금지': 의미상 한 지점(같은 역의 호선별 분신)만 통합해 단일특정,
멀리 떨어진 동명(전국 '시청역')은 후보로 되묻기. 좌표는 kakao 실측 근사(ADR-009).
"""

from app.matching import match_place
from app.models import PlaceRef


def _p(name: str, x: float, y: float, category: str | None = None) -> PlaceRef:
    return PlaceRef(name=name, x=x, y=y, category=category)


# --- 실측 근사 좌표 (kakao SW8) ---
SINDORIM_1 = _p("신도림역 1호선", 126.89131, 37.50891, "SW8")
SINDORIM_2 = _p("신도림역 2호선", 126.89161, 37.50822, "SW8")
DORIMCHEON = _p("도림천역 2호선", 126.88265, 37.51451, "SW8")  # 1055m, base名 다름
SINDORIM_PHARM = _p("신도림역약국", 126.8911, 37.5088, "PM9")  # 역과 같은 좌표, 다른 타입
GANGNAM_2 = _p("강남역 2호선", 127.02800, 37.49809, "SW8")
GANGNAM_SB = _p("강남역 신분당선", 127.02819, 37.49678, "SW8")  # 146m
SEOUL = [
    _p("서울역 공항철도", 126.96975, 37.55333, "SW8"),
    _p("서울역 1호선", 126.97209, 37.55598, "SW8"),
    _p("서울역 4호선", 126.97264, 37.55303, "SW8"),
    _p("서울역 GTX-A", 126.97264, 37.55549, "SW8"),
    _p("서울역 경의중앙선", 126.97132, 37.55693, "SW8"),  # 상호 최대 450m
]
SICHEONG = [
    _p("시청역 1호선", 126.97720, 37.56535, "SW8"),
    _p("시청역 2호선", 126.97560, 37.56368, "SW8"),  # 서울 (~230m)
    _p("시청역 대전1호선", 127.38675, 36.35152, "SW8"),  # 대전
    _p("시청역 부산1호선", 129.07656, 35.17968, "SW8"),  # 부산
    _p("인천시청역 인천1호선", 126.70224, 37.45774, "SW8"),  # base名 다름
]


def test_station_filters_sw8_and_merges_lines():
    res = match_place("신도림역", [SINDORIM_PHARM, SINDORIM_1, SINDORIM_2, DORIMCHEON])
    assert res.confident is not None
    assert res.confident.name == "신도림역"  # 클린 base名
    # 약국(타입)·도림천역(base名) 제외, 1·2호선 통합 → 중심 좌표
    assert abs(res.confident.x - (SINDORIM_1.x + SINDORIM_2.x) / 2) < 1e-6


def test_big_transfer_station_one_cluster():
    res = match_place("강남역", [GANGNAM_2, GANGNAM_SB])  # 146m
    assert res.confident is not None and res.confident.name == "강남역"


def test_seoul_station_spread_within_radius():
    res = match_place("서울역", SEOUL)  # 최대 450m < 1km
    assert res.confident is not None and res.confident.name == "서울역"


def test_same_name_different_cities_ambiguous():
    res = match_place("시청역", SICHEONG)
    assert res.confident is None  # 서울/대전/부산 = 다군집 → 되묻기
    names = [c.name for c in res.candidates]
    assert names.count("시청역") >= 2  # 군집별 대표(서울·대전·부산)


def test_pharmacy_only_no_confident():
    # SW8 후보가 없으면 필터 스킵 → base名 exact 불일치 → 단일특정 없음(폴백)
    res = match_place("신도림역", [SINDORIM_PHARM])
    assert res.confident is None


def test_non_station_query_general_fallback():
    res = match_place("신도림", [SINDORIM_1, SINDORIM_2])
    assert res.confident is None
    assert len(res.candidates) == 2  # substring 후보, 단일특정 안 함


def test_no_match_empty_candidates():
    res = match_place("강남역", [SINDORIM_1])
    assert res.confident is None and res.candidates == []


def test_general_fallback_caps_candidate_count():
    # 후보가 많아도 상위 N개로 제한(응답 크기 최소화, 발견 3).
    many = [_p(f"신도림카페{i}", 126.89 + i * 0.001, 37.50, "CE7") for i in range(8)]
    res = match_place("신도림", many)
    assert res.confident is None
    assert 0 < len(res.candidates) <= 5  # 8개 substring 매칭 → 상위 5개로 제한
