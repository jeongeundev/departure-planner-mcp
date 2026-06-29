"""장소명 → 좌표 후보 단일특정 (순수 로직, 외부 의존 없음).

클라이언트(카카오/ODsay) 좌표 후보를 query와의 유사도로 순위 매기고 단일특정 여부를 판정.

안전 원칙(CLAUDE.md): 장소를 단일 특정 못 하면 임의 선택 금지.
- 단일특정(confident)은 정규화 후 '정확 일치가 유일하게 1건'일 때만.
- prefix/substring만으로는 확정하지 않는다 → 후보를 돌려 LLM이 사용자에게 되묻게 한다.
- 후보가 비면 서버는 unresolved로 처리한다.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

from app.models import PlaceRef

# 정규화: 소문자화 후 한글·영숫자만 남긴다(공백·구두점·괄호 제거).
_NORMALIZE_PAT = re.compile(r"[^0-9a-z가-힣]")

# 점수 단계 — exact > prefix > substring > 무관.
_SCORE_EXACT = 1.0
_SCORE_PREFIX = 0.8
_SCORE_SUBSTRING = 0.6
_SCORE_NONE = 0.0


@dataclass
class MatchResult:
    """매칭 결과. confident가 있으면 단일특정, 없으면 candidates로 LLM이 되묻는다."""

    query: str
    confident: PlaceRef | None = None
    candidates: list[PlaceRef] = field(default_factory=list)  # 점수순(높은 순)


def _normalize(text: str) -> str:
    """소문자화 + 한글·영숫자만 남겨 '지저분한' 표기 차이를 흡수한다."""
    return _NORMALIZE_PAT.sub("", text.lower())


def _score(query: str, name: str) -> float:
    """정규화된 query·name 유사도 점수. 둘 중 하나라도 비면 0."""
    if not query or not name:
        return _SCORE_NONE
    if query == name:
        return _SCORE_EXACT
    if name.startswith(query):
        return _SCORE_PREFIX
    if query in name:
        return _SCORE_SUBSTRING
    return _SCORE_NONE


def match_place(query: str, candidates: list[PlaceRef]) -> MatchResult:
    """query를 좌표 후보와 매칭해 순위·단일특정 판정을 돌려준다.

    confident는 정규화 정확 일치가 '유일하게 1건'일 때만 채운다(임의 선택 금지).
    candidates는 점수>0인 후보를 점수순으로(동점이면 이름 짧은 순) 담는다.
    """
    q = _normalize(query)

    scored = [(c, _score(q, _normalize(c.name))) for c in candidates]
    # 점수 내림차순, 동점이면 짧은 이름·이름 사전순으로 결정적 정렬.
    scored.sort(key=lambda t: (-t[1], len(t[0].name), t[0].name))
    ranked = [c for c, s in scored if s > _SCORE_NONE]

    exact = [c for c in candidates if _normalize(c.name) == q]
    confident = exact[0] if len(exact) == 1 else None

    return MatchResult(query=query, confident=confident, candidates=ranked)
