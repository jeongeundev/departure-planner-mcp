"""장소명 단일특정 테스트 (순수 로직).

정규화 exact 유일 → confident, 그 외(다건·prefix·substring)는 candidates만(임의선택 금지).
"""

from app.matching import match_place
from app.models import PlaceRef


def _p(name: str) -> PlaceRef:
    return PlaceRef(name=name, x=126.9, y=37.5)


def test_unique_exact_is_confident():
    res = match_place("신도림역", [_p("신도림역"), _p("신도림역 1호선")])
    assert res.confident is not None and res.confident.name == "신도림역"


def test_multiple_exact_not_confident():
    # 정규화 후 정확 일치가 2건(공백·대소문자 차이) → 단일특정 불가, 되묻기.
    res = match_place("신도림역", [_p("신도림역"), _p("신도림 역")])
    assert res.confident is None
    assert len(res.candidates) == 2


def test_substring_ranked_not_confident():
    res = match_place("신도림", [_p("신도림역 1호선"), _p("신도림역 2호선")])
    assert res.confident is None
    assert len(res.candidates) == 2  # 둘 다 substring 매칭


def test_no_match_empty_candidates():
    res = match_place("강남역", [_p("신도림역"), _p("문래역")])
    assert res.confident is None
    assert res.candidates == []


def test_exact_outranks_prefix():
    res = match_place("문래", [_p("문래역 2호선"), _p("문래")])
    # exact("문래")가 prefix("문래역…")보다 앞.
    assert res.candidates[0].name == "문래"
    assert res.confident is not None and res.confident.name == "문래"
