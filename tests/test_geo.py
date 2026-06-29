"""격자 변환 엔진 테스트 (TDD: 구현보다 먼저 작성).

위경도 → 기상청 LCC DFS 격자 (nx, ny). 외부 의존 없는 순수 로직.
검증은 KMA 동네예보 격자좌표 공개 레퍼런스로 한다.

⚠️ 격자 변환 오류는 "다른 지역 날씨를 멀쩡히 반환"하는 조용한 버그라
   엔진에서 가장 먼저·집중적으로 고정한다.
"""

from app.engine.geo import dfs_xy_conv


def test_seoul_city_hall_reference():
    """문서·KMA 기준점: 서울시청(37.5665, 126.9780) → (60, 127)."""
    assert dfs_xy_conv(37.5665, 126.9780) == (60, 127)


def test_returns_int_tuple():
    """격자 좌표는 정수 쌍이어야 한다 (단기예보 API nx/ny 쿼리에 그대로 들어감)."""
    nx, ny = dfs_xy_conv(37.5665, 126.9780)
    assert isinstance(nx, int) and isinstance(ny, int)


def test_deterministic():
    """순수 함수 — 같은 입력은 항상 같은 출력."""
    assert dfs_xy_conv(35.1796, 129.0756) == dfs_xy_conv(35.1796, 129.0756)


def test_distinct_regions_differ():
    """좌표가 실제 반영되는지 — 서울과 부산은 다른 격자로 매핑돼야 한다."""
    seoul = dfs_xy_conv(37.5665, 126.9780)
    busan = dfs_xy_conv(35.1796, 129.0756)
    assert seoul != busan
