# 아이디어: `plan_route_schedule` — 장소 후보 → 동선 최적 하루 일정

> **상태: E1 착수 — 설계 확정(ADR-030), 구현 진행 중.** Phase C·D 완료 후 진입. E1 세부 계획·subphase는 `docs/PROGRESS.md` Phase E1 + ADR-030.
> **선결 조건 충족**: Phase C(OAuth)·D(write, 등록 창구) 완료. 이 문서는 배경·방향 기록, 확정 결정은 ADR-030이 정본.
> **방향 B 연계(ADR-027)**: 동선 최적 계획은 **등록 창구(`create_calendar_event`)로 등록**되어 read/정리/알림 흐름에 진입한다 — E3+(write-after-approval)가 방향 B에서 더 중심적 경로가 된다(아래 E3+, Phase D 선결).
> 관련: `docs/PROGRESS.md`(확장 로드맵) · ADR-024/025/027(이벤트 소스/최적화 엔진 분리·등록 창구) · `app/planner.py`(`DeparturePlanner`) · `app/models.py`(`TimelineItem`).

## 목표

사용자가 **가고 싶은 장소 후보만** 입력하면, 이동 동선 손실이 적은 하루 일정을 추천하는 기능.

최종 사용자용 tool은 **하나** — `plan_route_schedule`.
아래 E1/E2는 별도 tool이 아니라 **내부 구현 단계**다.

## 배경 (왜)

기존 언제나가 MCP는 **"이미 존재하는 일정"** 기반이다 — 출발시각 역산(`plan_departure`)·타임라인 정리(`review_schedule`)·빈 시간 탐색(`find_available_slot`).

추가하고 싶은 방향은, 사용자가 **아직 일정을 만들지 않은 상태**에서:

> "오늘 A, B, C 가고 싶은데 어떻게 돌면 좋아?"

같은 **여행/외출 계획 생성**이다. 기존 기능이 일정을 *소비*했다면, 이 기능은 일정을 *생성 제안*한다.

---

## E1 (MVP) — 장소 기반 route planning

캘린더 무관, 순수 장소 리스트 → 방문 순서 추천.

### 입력
- 방문 후보 장소 리스트
- 시작 위치 (optional)
- 종료 위치 (optional)
- 각 장소 예상 체류시간 (optional)

예: `"성수 카페, 더현대서울, 잠실 가고 싶은데 순서 짜줘"`

### 처리
1. 기존 place/geocode 기능 재사용 (`search_place`·`matching.py`)
2. 좌표 획득
3. 이동시간 matrix 계산
4. 최적 방문 순서 계산
5. `TimelineItem` 형태 응답 생성

### 이 단계에서 하지 않는 것
- 톡캘린더 조회 ✗
- 일정 등록 ✗
- **추천만** (읽기전용·무상태 원칙 유지)

---

## E2 — Calendar-aware route planning

E1 엔진을 그대로 유지하고 `CalendarSource`를 연결한다.

### 입력
예: `"오늘 저 세 곳 다녀오고 싶어"`

### 처리
1. `KakaoTalkCalendarSource`에서 기존 일정 조회 — ⚠️ **read 범위(C2, ADR-027)**: 우리 앱 등록분·구독분만 읽힌다(사용자 본인 일정은 read 불가). 미등록 일정은 manual `events`로 보완.
2. 빈 시간 window 계산 (`find_available_slot` 로직 재사용 검토)
3. 기존 약속 위치 고려
4. 이동시간 포함 최적 배치

### 예시
```
10:00  병원
14:00  회의
19:00  약속
```
→ 사이 빈 시간에 가능한 방문 순서 추천.

---

## 설계 원칙

- 새 엔진은 `RouteOptimizer` 같은 **독립 모듈로 분리** (`app/engine/` 계열 — 외부 의존 0, 순수 로직·집중 테스트).
- **tool layer에 알고리즘을 넣지 않는다** (server.py는 글루만).
- 기존 `DeparturePlanner` / `TimelineItem` 구조 **재사용 검토**.
- `CalendarSource` seam 활용 (ADR-012/024/025의 이벤트 소스 분리 계승).
- `ManualCalendarSource` 테스트 유지 (익명/수동 모드 회귀 방지).
- **카카오 의존 직접 연결 금지** — 톡캘린더는 `KakaoTalkCalendarSource` client 경계로만.

## 향후 확장 (E3+, 더 먼 미래)

Calendar write API가 가능해지면 (Phase D `CalendarWriter` 이후):

추천 결과 → 사용자 승인 → 톡캘린더 등록.

```
plan_route_schedule
      ↓
    추천
      ↓
   confirm (사용자 명시 승인)
      ↓
CalendarWriter.create_event()
```

**단, 쓰기는 사용자 명시 요청 후에만** (ADR-025 ⓐ) — 기존 원칙 그대로 승계.

---

## 열린 질문 (착수 시 결정)

- 이동시간 matrix: 후보 N개면 최대 N² ODsay 호출 — SLA(p99 3s)·쿼터 부담. 상한·캐싱·근사(직선거리 프리필터) 전략 필요.
- 최적 방문 순서: TSP류 — N 소규모(≤5?) 가정 시 완전탐색 vs 휴리스틱 경계.
- 체류시간·영업시간·혼잡시간대(예: 카페 오픈)까지 반영할지 (E1 범위 밖일 가능성 높음).
- 응답 계약: 기존 `review_schedule`의 `TimelineItem[]`와 어디까지 공유할지.
