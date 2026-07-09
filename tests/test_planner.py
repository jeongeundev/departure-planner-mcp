"""DeparturePlanner 이동 계산 레이어 테스트 (Phase A 추출 — behavior-preserving).

service.py에 흩어져 있던 이동 계산/route option 조립 로직을 그대로 이사한 것이므로,
plan_departure·review_schedule·find_available_slot이 공유하는 4개 진입점을 직접 검증한다:
- plan_routes: 조회된 경로 후보 → 큐레이션·순위·추천/대안 조립
- leg_route: frm→to 최소시간 대표 1개(없으면 None)
- gap_travels: 빈틈 왕복(같은 좌표는 이동 0분으로 단락)
- leg_option: 구간 RouteInput + 엔진 타이밍 → RouteOption
"""

from datetime import datetime

from app.engine.itinerary import LegResult
from app.engine.schedule import RouteInput, reverse_departure
from app.models import PlaceRef, RouteMode
from app.planner import DeparturePlanner

CLOCK = datetime(2026, 6, 29, 20, 0)  # 고정 시계(KST naive)
ARRIVE = datetime(2026, 6, 29, 21, 0)

A = PlaceRef(name="A", x=126.80, y=37.50)
B = PlaceRef(name="B", x=126.90, y=37.51)

SUBWAY = RouteInput(
    mode="subway", total_time_min=19, walk_min=5, transfer_count=1,
    payment=1550, first_station="신정", last_station="신도림",
    path_summary="신정 -[2호선]- 신도림",
)
BUS = RouteInput(
    mode="bus", total_time_min=32, walk_min=12, transfer_count=0,
    payment=1200, first_station="목동", last_station="신도림",
)


class FakeRouter:
    def __init__(self, routes):
        self.routes = routes
        self.calls = 0

    async def search_routes(self, sx, sy, ex, ey, *, search_path_type=0):
        self.calls += 1
        return self.routes


def _planner(router=None, clock=CLOCK):
    return DeparturePlanner(router=router or FakeRouter([]), clock=lambda: clock)


# --- plan_routes: 큐레이션 → 순위 → 추천/대안 조립 ---
def test_plan_routes_recommends_fastest_feasible():
    recommended, alternatives = _planner().plan_routes([SUBWAY, BUS], ARRIVE, None)
    assert recommended is not None
    assert recommended.mode == RouteMode.SUBWAY  # 19분 = 최소시간 대표
    assert recommended.feasible is True
    assert "fastest" in recommended.labels
    # 역산 일관성: 출발 = 도착 − 이동 − 버퍼
    assert recommended.recommended_departure == reverse_departure(
        ARRIVE, SUBWAY.total_time_min, recommended.buffer_min
    )
    assert recommended.timing_summary  # 한 줄 요약 존재
    # 버스는 최소환승 대표로 대안에 남는다
    assert len(alternatives) == 1
    assert alternatives[0].mode == RouteMode.BUS
    assert "fewest_transfers" in alternatives[0].labels


def test_plan_routes_empty_returns_none():
    recommended, alternatives = _planner().plan_routes([], ARRIVE, None)
    assert recommended is None
    assert alternatives == []


def test_plan_routes_all_infeasible_recommends_none_keeps_alternatives():
    # 도착 5분 전 시계 → 어떤 후보도 제때 출발 불가
    late = datetime(2026, 6, 29, 20, 55)
    recommended, alternatives = _planner(clock=late).plan_routes([SUBWAY, BUS], ARRIVE, None)
    assert recommended is None
    assert alternatives  # 사유(feasible=False)를 담아 그대로 노출
    assert all(opt.feasible is False for opt in alternatives)


# --- leg_route: 구간 대표 1개 ---
async def test_leg_route_returns_fastest_representative():
    router = FakeRouter([SUBWAY, BUS])
    result = await _planner(router).leg_route(A, B, ARRIVE)
    assert result == SUBWAY  # 최소시간 대표(라벨 미노출)
    assert router.calls == 1


async def test_leg_route_none_endpoint_skips_router():
    router = FakeRouter([SUBWAY])
    assert await _planner(router).leg_route(None, B, ARRIVE) is None
    assert await _planner(router).leg_route(A, None, ARRIVE) is None
    assert router.calls == 0  # 좌표 미상이면 외부 호출 없이 컷


async def test_leg_route_no_routes_returns_none():
    assert await _planner(FakeRouter([])).leg_route(A, B, ARRIVE) is None


# --- gap_travels: 빈틈 왕복 (같은 좌표는 이동 0분으로 단락) ---
async def test_gap_travels_both_legs_call_router():
    router = FakeRouter([SUBWAY])
    rin, rout = await _planner(router).gap_travels(A, B, A, ARRIVE)
    assert rin == SUBWAY and rout == SUBWAY  # A→B, B→A 모두 경로 탐색
    assert router.calls == 2


async def test_gap_travels_same_coord_short_circuits_to_stay():
    # 새 장소가 직전 장소와 같은 좌표 → 이동 0분(stay)으로 단락, 그 leg는 라우터 미호출
    router = FakeRouter([SUBWAY])
    same_as_a = PlaceRef(name="A2", x=A.x, y=A.y)
    rin, rout = await _planner(router).gap_travels(A, same_as_a, B, ARRIVE)
    assert rin is not None and rin.total_time_min == 0 and rin.mode == "stay"
    assert rout == SUBWAY  # 새장소(=A좌표)→B 는 정상 경로
    assert router.calls == 1


# --- leg_option: 구간 RouteInput + 엔진 타이밍 → RouteOption ---
def test_leg_option_uses_timing_for_departure_and_feasible():
    depart = datetime(2026, 6, 29, 20, 30)
    timing = LegResult(depart_at=depart, buffer_min=8, feasible=True, note=None)
    opt = _planner().leg_option(SUBWAY, timing, None)
    assert opt.mode == RouteMode.SUBWAY
    assert opt.recommended_departure == depart
    assert opt.buffer_min == 8  # 타이밍에서 그대로(재계산 아님)
    assert opt.feasible is True
    assert "base" in opt.buffer_breakdown
    assert opt.transit_intervals == SUBWAY.transit_intervals


# --- matrix_leg / matrix_legs: 동선 매트릭스 획득 + raw 캐시(ADR-030 ⓒ) ---
C = PlaceRef(name="C", x=127.00, y=37.52)
NIGHT = RouteInput(
    mode="bus", total_time_min=40, walk_min=5, transfer_count=0, night_only=True
)


class MatrixFakeRouter:
    """좌표 인지 페이크 — 좌표쌍마다 호출을 기록해 캐시·dedup을 검증한다."""

    def __init__(self, routes_by_pair=None, default=None):
        self.routes_by_pair = routes_by_pair or {}  # (sx,sy,ex,ey) → routes
        self.default = default if default is not None else [SUBWAY, BUS]
        self.calls = []

    async def search_routes(self, sx, sy, ex, ey, *, search_path_type=0):
        self.calls.append((sx, sy, ex, ey))
        return self.routes_by_pair.get((sx, sy, ex, ey), self.default)


async def test_matrix_leg_returns_fastest_and_caches():
    router = MatrixFakeRouter()
    planner = _planner(router)
    first = await planner.matrix_leg(A, B, ARRIVE)
    second = await planner.matrix_leg(A, B, ARRIVE)  # 같은 좌표쌍 — 캐시 적중
    assert first.mode == "subway"  # 19분 최소시간 대표
    assert second == first
    assert len(router.calls) == 1  # 두 번째는 raw 캐시에서


async def test_matrix_leg_same_coord_short_circuits_no_call():
    router = MatrixFakeRouter()
    result = await _planner(router).matrix_leg(A, A, ARRIVE)
    assert result.mode == "stay"  # _STAY(이동 0분)
    assert router.calls == []  # 라우터 미호출


async def test_matrix_leg_no_route_caches_empty():
    router = MatrixFakeRouter(default=[])
    planner = _planner(router)
    assert await planner.matrix_leg(A, B, ARRIVE) is None
    assert await planner.matrix_leg(A, B, ARRIVE) is None
    assert len(router.calls) == 1  # 무경로(빈 리스트)도 캐시 → 재조회 없음


async def test_matrix_leg_raw_cache_recurates_by_time():
    # raw 캐시 정당성 가드: 같은 캐시라도 when(주간/심야)에 따라 큐레이션 결과가 달라진다.
    router = MatrixFakeRouter(default=[NIGHT])
    planner = _planner(router)
    daytime = datetime(2026, 6, 29, 12, 0)  # 심야 노선 제거됨
    nighttime = datetime(2026, 6, 29, 2, 0)  # 심야 노선 유지
    assert await planner.matrix_leg(A, B, daytime) is None
    night_leg = await planner.matrix_leg(A, B, nighttime)
    assert night_leg is not None and night_leg.night_only is True
    assert len(router.calls) == 1  # raw는 한 번만 조회, 큐레이션만 재적용


async def test_matrix_legs_dedups_same_coordinate_pairs():
    router = MatrixFakeRouter()
    planner = _planner(router)
    pairs = {(0, 1): (A, B), (2, 3): (A, B), (4, 5): (A, C)}  # (0,1)·(2,3) 같은 좌표
    result = await planner.matrix_legs(pairs, ARRIVE)
    assert result[(0, 1)] == result[(2, 3)]  # 같은 좌표 → 같은 결과
    assert len(router.calls) == 2  # A→B 1회 + A→C 1회 (dedup)
    assert set(result.keys()) == {(0, 1), (2, 3), (4, 5)}


class _SleepSpy:
    """주입 sleep — 실제 지연 없이 pacing 호출(웨이브 사이 간격)만 기록."""

    def __init__(self):
        self.calls = []

    async def __call__(self, sec):
        self.calls.append(sec)


def _distinct_pairs(n):
    return {
        i: (PlaceRef(name=f"P{i}", x=127.0 + i * 0.02, y=37.5),
            PlaceRef(name=f"Q{i}", x=127.5 + i * 0.02, y=37.5))
        for i in range(n)
    }


async def test_matrix_legs_wave_pacing_between_waves():
    # 세마포어 위 레이어 wave pacing: 고유 좌표쌍을 wave_size 단위로 나눠 웨이브 사이에만 간격.
    spy = _SleepSpy()
    planner = DeparturePlanner(
        router=MatrixFakeRouter(), clock=lambda: CLOCK,
        matrix_wave_size=2, matrix_pace_seconds=0.5, sleep=spy,
    )
    result = await planner.matrix_legs(_distinct_pairs(5), ARRIVE)  # 5쌍 → 3웨이브(2+2+1)
    assert len(result) == 5 and all(v is not None for v in result.values())
    assert spy.calls == [0.5, 0.5]  # 웨이브 3개 사이 2회만(마지막 뒤 pacing 없음)


async def test_matrix_legs_single_wave_no_pacing():
    # wave_size 이하면 1웨이브 → pacing 없음(N=3 등 소규모는 지연 무변경).
    spy = _SleepSpy()
    planner = DeparturePlanner(
        router=MatrixFakeRouter(), clock=lambda: CLOCK,
        matrix_wave_size=8, matrix_pace_seconds=1.5, sleep=spy,
    )
    await planner.matrix_legs(_distinct_pairs(5), ARRIVE)  # 5 ≤ 8 → 1웨이브
    assert spy.calls == []
