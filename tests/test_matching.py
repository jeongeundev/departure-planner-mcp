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
SINDORIM_CINEMA = _p("롯데시네마 신도림", 126.88891, 37.50903)  # 신도림역 ~250m, 비SW8
SINDORIM_JUMIN = _p("신도림동 주민센터", 126.8905, 37.5085, "PO3")  # 비SW8
GANGNAM_2 = _p("강남역 2호선", 127.02800, 37.49809, "SW8")
GANGNAM_SB = _p("강남역 신분당선", 127.02819, 37.49678, "SW8")  # 146m
GANGNAM_SHOP = _p("강남대로 상점", 127.02700, 37.49700, "CE7")  # 비SW8
# 홍대입구역 실측 근사 — 질의 "홍대"는 "홍대역"이 아니라 "홍대입구역"으로 확장.
HONGDAE_2 = _p("홍대입구역 2호선", 126.92381, 37.55688, "SW8")
HONGDAE_AREX = _p("홍대입구역 공항철도", 126.92450, 37.55730, "SW8")
HONGDAE_GYEONGUI = _p("홍대입구역 경의중앙선", 126.92395, 37.55772, "SW8")
# 신대방 인접 이종역(~80m, 한 군집이지만 역명이 다름) — 확장 승격이 삼켜선 안 됨.
SINDAEBANG = _p("신대방역 2호선", 126.91300, 37.48760, "SW8")
SINDAEBANG_SAMGEORI = _p("신대방삼거리역 7호선", 126.91380, 37.48820, "SW8")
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
# "양천도서관" 카카오 실측(2026-07-03): 정식 명칭은 수식어가 앞에 붙어 exact 불일치.
YC_LIB = _p("서울특별시교육청양천도서관", 126.876314985863, 37.5336136308998)
YC_LIB_PARKING = _p("양천도서관 주차장", 126.87590799503032, 37.53342399384539, "PK6")  # 40m
YC_MIGAM = _p("미감도서관", 126.865466540815, 37.5389609183545)  # 질의 미포함 → 점수 0
YC_CENTRAL = _p("양천중앙도서관", 126.83372802734786, 37.51365822603642)  # 질의 미포함 → 점수 0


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
    # 역(SW8)이 아닌 일반 후보만이면 승격 없이 후보로 되묻는다(단일특정 안 함).
    cafes = [_p("신도림카페", 126.89, 37.50, "CE7"), _p("신도림분식", 126.891, 37.501, "FD6")]
    res = match_place("신도림", cafes)
    assert res.confident is None
    assert len(res.candidates) == 2  # prefix 후보, 승격 없음


def test_no_match_empty_candidates():
    res = match_place("강남역", [SINDORIM_1])
    assert res.confident is None and res.candidates == []


def test_general_fallback_caps_candidate_count():
    # 후보가 많아도 상위 N개로 제한(응답 크기 최소화, 발견 3).
    many = [_p(f"신도림카페{i}", 126.89 + i * 0.001, 37.50, "CE7") for i in range(8)]
    res = match_place("신도림", many)
    assert res.confident is None
    assert 0 < len(res.candidates) <= 5  # 8개 substring 매칭 → 상위 5개로 제한


# --- 폴백 suffix 승격 (ADR-015): 수식어가 앞에 붙는 공식 명칭 ---


def test_official_name_with_leading_modifier_confident():
    # "양천도서관" → 정식 명칭 "서울특별시교육청양천도서관"(suffix 매치)이 최상위이고
    # 점수>0 후보(주차장 40m)가 전부 한 군집(사실상 같은 곳)이면 단일특정한다.
    res = match_place("양천도서관", [YC_LIB_PARKING, YC_LIB, YC_MIGAM, YC_CENTRAL])
    assert res.confident is not None
    assert res.confident.name == "서울특별시교육청양천도서관"
    assert abs(res.confident.x - YC_LIB.x) < 1e-9  # 대표는 최상위 후보 그 자체(중심점 아님)


def test_fallback_suffix_ranks_above_prefix_derived_place():
    # 다군집이라 되묻더라도 공식 명칭(suffix)이 파생 시설(prefix "…주차장")보다 위.
    far_parking = _p("양천도서관 주차장", 129.07656, 35.17968, "PK6")  # 부산 — 별개 군집
    res = match_place("양천도서관", [far_parking, YC_LIB])
    assert res.confident is None
    assert res.candidates[0].name == "서울특별시교육청양천도서관"


def test_fallback_suffix_matches_far_apart_ask_back():
    # suffix 매치라도 멀리 떨어진 동명(다군집)이면 임의 선택 금지 → 되묻기.
    busan_lib = _p("부산광역시교육청양천도서관", 129.07656, 35.17968)
    res = match_place("양천도서관", [YC_LIB, busan_lib])
    assert res.confident is None
    assert len(res.candidates) == 2


def test_fallback_prefix_top_stays_unresolved():
    # 최상위가 prefix(질의+덧말, "…주차장"류 파생 시설)뿐이면 군집 1개여도 단정하지 않는다.
    res = match_place("양천도서관", [YC_LIB_PARKING])
    assert res.confident is None
    assert res.candidates == [YC_LIB_PARKING]


def test_fallback_detached_suffix_is_not_official_name():
    # "롯데시네마 신도림"처럼 질의가 띄어진 꼬리 토큰(다른 업소의 지점·위치)이면
    # 공식 명칭 수식어(붙은 suffix)가 아니다 → 단독(비SW8)이면 단정하지 않는다.
    res = match_place("신도림", [SINDORIM_CINEMA])
    assert res.confident is None  # 시네마 단독·군집 1개여도 단정하지 않는다
    # 역(SW8)이 함께 있으면 시네마가 아니라 역 승격 폴백이 신도림역으로 단일특정한다.
    res = match_place("신도림", [SINDORIM_CINEMA, SINDORIM_1, SINDORIM_2])
    assert res.confident is not None
    assert res.confident.name == "신도림역"  # 시네마 아님 — 대중교통 앵커(역)


# --- 역 승격 폴백 (동네명→역 앵커): 파이프라인이 confident에 실패했을 때만 ---


def test_promote_neighborhood_to_station_confident():
    # "신도림"(동네명, 역 접미 없음) → 후보 중 SW8이 신도림역 하나로 모이면 승격.
    res = match_place("신도림", [SINDORIM_1, SINDORIM_2, SINDORIM_CINEMA, SINDORIM_JUMIN])
    assert res.confident is not None
    assert res.confident.name == "신도림역"  # 클린 base名, 가정이 응답에 드러남
    # 1·2호선 통합 중심 좌표(시네마·주민센터는 비SW8라 무시)
    assert abs(res.confident.x - (SINDORIM_1.x + SINDORIM_2.x) / 2) < 1e-6


def test_promote_bare_gangnam_to_station():
    # "강남" → 강남역(호선 출구 2개, 상점은 비SW8) 하나로 모임 → 승격.
    res = match_place("강남", [GANGNAM_2, GANGNAM_SB, GANGNAM_SHOP])
    assert res.confident is not None
    assert res.confident.name == "강남역"


def test_promote_declines_when_stations_spread():
    # "시청" → 서울·대전·부산 시청역이 멀리 흩어짐(다군집) → 승격 안 함, 되묻기 유지.
    res = match_place("시청", SICHEONG)
    assert res.confident is None
    assert res.candidates  # 기존 폴백 되묻기 후보 유지


def test_promote_prefix_expansion_hongdae():
    # "홍대" → "홍대역"은 없고 역명이 질의로 시작하는 확장 "홍대입구역" 하나 → 승격.
    res = match_place("홍대", [HONGDAE_2, HONGDAE_AREX, HONGDAE_GYEONGUI])
    assert res.confident is not None
    assert res.confident.name == "홍대입구역"


def test_promote_prefix_expansion_declines_mixed_station_names():
    # "신대" → 신대방역·신대방삼거리역(인접·한 군집이나 역명이 둘) → 확장 승격 금지.
    res = match_place("신대", [SINDAEBANG, SINDAEBANG_SAMGEORI])
    assert res.confident is None


def test_promote_skipped_without_sw8():
    # SW8 후보가 아예 없으면 승격 단계를 건너뛰고 기존 폴백 그대로.
    res = match_place("신도림", [SINDORIM_CINEMA, SINDORIM_JUMIN])
    assert res.confident is None
