"""격자 변환 엔진 (순수 로직, 외부 의존 없음).

기상청 단기예보는 위경도가 아니라 LCC(Lambert Conformal Conic) DFS 격자
좌표 (nx, ny) 를 입력으로 받는다. 이 모듈은 위경도 → 격자 변환만 책임진다.

상수는 KMA "동네예보 격자좌표" 정의를 그대로 따른다(변경 금지).
검증 기준점: 서울시청(37.5665, 126.9780) → (60, 127).
"""

from __future__ import annotations

import math

# KMA LCC DFS 파라미터 (동네예보 격자좌표 정의).
RE = 6371.00877  # 지구 반경 (km)
GRID = 5.0       # 격자 간격 (km)
SLAT1 = 30.0     # 표준 위도 1 (deg)
SLAT2 = 60.0     # 표준 위도 2 (deg)
OLON = 126.0     # 기준점 경도 (deg)
OLAT = 38.0      # 기준점 위도 (deg)
XO = 43          # 기준점 X 격자
YO = 136         # 기준점 Y 격자

_DEGRAD = math.pi / 180.0


def dfs_xy_conv(lat: float, lon: float) -> tuple[int, int]:
    """위경도(도 단위) → 기상청 격자 (nx, ny).

    인자는 (위도, 경도) 순서. 좌표 swap은 클라이언트 경계에서 처리하므로
    이 순수 함수는 (lat, lon) 규약만 지킨다.
    """
    re = RE / GRID
    slat1 = SLAT1 * _DEGRAD
    slat2 = SLAT2 * _DEGRAD
    olon = OLON * _DEGRAD
    olat = OLAT * _DEGRAD

    sn = math.tan(math.pi * 0.25 + slat2 * 0.5) / math.tan(math.pi * 0.25 + slat1 * 0.5)
    sn = math.log(math.cos(slat1) / math.cos(slat2)) / math.log(sn)
    sf = math.tan(math.pi * 0.25 + slat1 * 0.5)
    sf = sf**sn * math.cos(slat1) / sn
    ro = math.tan(math.pi * 0.25 + olat * 0.5)
    ro = re * sf / ro**sn

    ra = math.tan(math.pi * 0.25 + lat * _DEGRAD * 0.5)
    ra = re * sf / ra**sn
    theta = lon * _DEGRAD - olon
    if theta > math.pi:
        theta -= 2.0 * math.pi
    if theta < -math.pi:
        theta += 2.0 * math.pi
    theta *= sn

    nx = int(ra * math.sin(theta) + XO + 0.5)
    ny = int(ro - ra * math.cos(theta) + YO + 0.5)
    return nx, ny
