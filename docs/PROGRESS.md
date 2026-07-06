# 진행 상황 (PROGRESS) — 언제나가(Eonjenaga) Calendar-backed Schedule Assistant

> **새 세션은 이 파일부터 읽으세요.** 현재 상태·다음 작업이 여기 있습니다.
> 설계 근거는 `docs/PRD.md`(제품) · `docs/ARCHITECTURE.md`(구조·확정 API/필드) · `docs/ADR.md`(결정).
> 프로젝트 지침은 루트 `CLAUDE.md`. 문제 해결 서사·과거 실측 기록은 `docs/DEVLOG.md`.
> 기능 업그레이드 후보(경쟁 공백 리서치)는 `docs/RESEARCH-features.md`.

## 한 줄 요약
**도착 시각을 기준으로 언제 출발해야 하는지** 자연어 한 문장으로 알려주는 MCP 서버(Python/FastMCP), 카카오 PlayMCP에 배포. 정체성은 **Stateless Departure Assistant**(현재 구현)에서 **Calendar-backed Schedule Assistant**(하루 일정·톡캘린더 연동까지 관리하는 일정 비서, 확장 중)로 이동하고 있다(ADR-024/025).
차별점: **도착 시각 역산**(한국 앱/API엔 없고 구글맵만) + 자연어 + 여유시간·날씨 종합 + 하루 일정 체이닝. 예) "내일 오후 2시 신도림역 도착하려면 신정역에서 몇 시에 나가?"

## 재개 방법 (cold start)
1. 이 파일 + `docs/ARCHITECTURE.md` + `docs/ADR.md` + 루트 `CLAUDE.md` 읽기.
2. 환경: `.venv` 없으면 `python3 -m venv .venv && .venv/bin/pip install -e ".[dev]"`.
3. API 키 3종(`.env`, gitignore) — 아래 "핵심 컨텍스트" 참고. 자동로드 없음 → API 명령 앞 `set -a; source .env; set +a`.
4. 상태 확인: `.venv/bin/pytest -q && .venv/bin/ruff check .`
5. **다음 = 확장 로드맵 Phase C** — 단, **진입 게이트(OAuth 스모크, docs 커밋만·코드 착수 금지)** 통과가 선행. Phase A(`DeparturePlanner` 추출)·B(`TimelineItem[]`+`CalendarSource` seam) 완료. 아래 "확장 로드맵"을 **TDD(테스트 먼저)** 로, Phase마다 gate 통과 → 커밋 → **STOP·승인 대기**(다음 Phase 자동 진행 금지).

## 현재 상태 (스냅샷)
- **읽기 5도구 구현·배포 완료**: `search_place`·`plan_departure`·`get_weather`·`review_schedule`·`find_available_slot`. 241 tests green, ruff clean.
- **배포 파이프라인 가동 중** — ghcr(private, 키 baked) → KC(Kakao Cloud) digest 지정 재배포 → 공개 Endpoint. 절차는 `docs/DEPLOY.md`.
- **핫패스 SLA**: 실측 ~0.5–0.7s(p99 3s 여유), 라이브 검증 반복 완료.
- 상세 문제 해결 서사(발견 1~20, R1~R4 실측 라운드, display v1→v3 반복)는 `docs/DEVLOG.md` 참조 — 이 파일은 그 결과만 요약한다.

## 사용 예시 5종
> 자연어로 입력(호스트 LLM이 구조화 인자 추출 = 핵심 설계). 프롬프트 → 기대 도구 → 통과 기준.
1. **단일 출발 역산** → `plan_departure`: "내일 오후 2시 신도림역에 도착하려면 신정역에서 몇 시에 나가야 해?" → 추천 출발시각 + 경로 대안(최소시간/환승/도보) + 배차 안내 + 디스클레이머.
2. **하루 일정 리뷰** → `review_schedule`: "내일 일정 정리해줘 — 오전 10시 신림역 약속, 오후 1시 강남역 미팅, 오후 5시 판교역." → 구간 이동 끼운 타임라인 + 구간별 추천 출발시각.
3. **빈 시간 찾기** → `find_available_slot`: "내일 오전 10시 신림역, 오후 5시 판교역 일정 사이에 홍대에서 90분짜리 약속 잡을 빈 시간 있어?" → 약속 가능 창(start~end).
4. **모호한 장소 되묻기** → `search_place`: "시청역이 어디야?" → 단일특정 안 되고 후보 여러 개(전국 시청역) 되물음(ADR-009).
5. **날씨 단독 조회** → `get_weather`: "오늘 저녁 7시 강남역 날씨 어때?" → 단기예보 슬롯(강수확률·기온), 지평 밖이면 확인 불가(날조 금지).

## 확장 로드맵 — Calendar-backed Schedule Assistant (ADR-024/025)

> Phase별 진행. **각 Phase = `main`에서 딴 피처 브랜치 1개 → gate 통과 → conventional commit → STOP·승인 대기**(다음 Phase 자동 진행 금지). 세부 계획은 세션 계획서(`~/.claude/plans/calendar-backed-schedule-assistant-*.md`), 근거는 ADR-024/025.

**[병행 트랙]** 톡캘린더 REST **scope 권한 신청** — Phase A 착수와 **동시 제출**(외부 승인 지연이 최장 리드타임, Phase C 진입 블로커).

### Phase A — `DeparturePlanner` 추출 (behavior-preserving, ADR-025 ⓗ) ✅ 완료 `refactor/departure-planner`
- [x] 변경범위: 신규 `app/planner.py`(이동 계산 공통 레이어) + `TripService` 위임 전환. 엔진 순수함수(rank_routes/build_itinerary/find_slots)·기존 tool 계약은 불변. `_to_option`/`_leg_option` 중복은 통합 않고 이사만(과잉 추상화 금지).
- [x] gate: **동작 변화 0** — 기존 232 tests **무수정** 통과(+신규 test_planner 9 = 241) · ruff clean · 5도구 스키마 diff 0.
- [x] 커밋: `refactor(planner):`(a8873b0) 추출 → `refactor(service):`(53f41c8) 위임 배선 → `docs:`(29d03d0) 코드 맵 반영.

### Phase B — `TimelineItem[]` + `CalendarSource` seam (additive) ✅ 완료 `feat/timeline-calendar-seam`
- [x] 변경범위: `TimelineItem` 모델 + `Itinerary.timeline` 필드 **추가**(`itinerary_display` 렌더러·포맷 불변, ADR-025 ⓕ). `CalendarSource`(읽기 Protocol `fetch_events`) + `ManualCalendarSource`(events 인자 어댑터). `TripService(calendar_source=None)` keyword 주입, `need_events` 자리 폴백(기존 계약·익명 모드 보존). `CalendarWriter`는 여기서 정의 안 함(Phase D).
- [x] gate: 기존 전체 무수정 통과(특히 display 스냅샷) · 응답 diff=`timeline` 필드 추가뿐(inputSchema·server.py 불변) · ruff clean(총 250 tests).
- [x] 커밋: `feat(review):`(a8b4e3d) TimelineItem → `feat(calendar):`(f2f4d5e) CalendarSource seam.

### Phase C — [진입 게이트: OAuth 스모크] → 캘린더 실연동 (티어 1) `feat/talk-calendar-read`
- [ ] **진입 게이트(코드 아님·docs 커밋만)**: OAuth 토큰 획득 → `talk_calendar` scope 확인 → calendar list 조회 → events location·UTC포맷 실측 → **PlayMCP→서버 토큰 전달 방식** 실측 → 서브캘린더 API·description 반환 범위 실측 → unlink 콜백 지원 확인 → `stateless_http`+auth 미들웨어 공존 확인. **통과 전 구현 착수 금지.**
- [ ] 변경범위: `app/services/talk_calendar_client.py`(`KakaoTalkCalendarClient` — REST 조회, **UTC ISO→naive KST 변환은 이 경계에서**, ADR-025 ⓖ) + `KakaoTalkCalendarSource`(CalendarSource, travel block 기본 제외) + `app/store.py`(`UserStore` Protocol + 구현 + `UserProfile`) + server.py auth 배선 + `review_schedule` optional `day` 파라미터(익명 모드 100% 보존).
- [ ] gate: 전체 pytest(기존 무수정)·ruff · **라이브** 실토큰 E2E(이벤트 자동 공급→타임라인)·무토큰 익명 모드 회귀 없음.
- [ ] 커밋: `feat(services):` client → `feat(store):` UserStore → `feat(auth):` 실연동.

### Phase D — 쓰기 2도구 (티어 2) `feat/calendar-write-tools`
- [ ] 변경범위: `CalendarWriter` Protocol + `KakaoTalkCalendarSource` 쓰기 구현 + 쓰기 도구 2개 신설 — `create_calendar_event`(일반 user event, `idempotentHint=false`) / `sync_travel_blocks`(이동 일정 멱등 upsert, `idempotentHint=true`, 사용자 명시 요청 후에만). server.py annotations 분기(`_write_kwargs`), `EXPECTED_TOOL_NAMES` 7개.
- [ ] gate: 전체 pytest(**의도적 갱신** test_server: `len==7`·annotations 읽기5/쓰기2 분리)·ruff · **라이브**(테스트 계정/전용 캘린더): 생성→재실행 중복 0→fetch 제외 확인 · PlayMCP 재등록 심사.
- [ ] 커밋: `feat(calendar):` writer/client → `feat(server):` create_calendar_event → `feat(server):` sync_travel_blocks.

### 확정 결정 (2026-07-06 사용자 확정)
- **UserStore 백엔드 = Phase C 스모크 후 확정** — 지금은 Protocol + InMemory만. 스모크에서 "PlayMCP가 토큰을 매 요청 전달·갱신"이 확인되면 토큰 저장 불필요 → 프로필 전용으로 축소.
- **at-rest 암호화 = 백엔드 결정과 함께**(Phase C 스모크 후 동시 확정).
- **삭제 경로 = 카카오 unlink 콜백**(연결 해제 시 해당 사용자 데이터 자동 삭제, 도구 수 7개 불변 — 콜백 수신 지원 여부는 스모크 확인 항목).
- **Travel block 식별 = 전용 서브캘린더 + description 태그 병행**(서브캘린더 소속=1차 식별, 태그=보조 — 일괄 조회·삭제 용이, `fetch_events` 되먹임 방지도 캘린더 id로 자연 해결). 서브캘린더 생성 API·scope는 Phase C 스모크에서 실측 후 최종 확정.
- **출발지(집) 처리** = UserStore 프로필 home location 있으면 `start_from` 기본값, 없으면 기존 넛지(ADR-021) 유지.

### 미결 이월
- `sync_travel_blocks`의 **update vs skip 멱등 세부 기준**(동일 leg 재계산 시) — Phase D 착수 승인 시 질의.
- **UserStore 백엔드·암호화** — Phase C 진입 게이트(OAuth 스모크) 통과 후 확정.

**future consideration (이번 범위 밖)**: 내부 시간 규약을 naive KST에서 tz-aware(Asia/Seoul)로 전환하는 마이그레이션. 현재는 톡캘린더 UTC ISO timestamp를 `KakaoTalkCalendarSource` 경계에서 기존 naive KST 규약으로 변환하는 방식을 유지한다(ADR-025 ⓖ).

## 핵심 컨텍스트 (잊으면 안 됨)
- **API 키 3종**: `.env`의 `ODSAY_API_KEY`·`KMA_SERVICE_KEY`·`KAKAO_REST_KEY`(gitignore). 하드코딩 금지. KC 배포 시 이미지에 build-arg로 굽기(private 레지스트리).
- **무상태(계산 경로)**: 출발지·목적지·도착시각은 매 호출 인자. 자연어 추출은 호스트 LLM. Persistent state는 목표 아키텍처에서 **UserStore**(OAuth 토큰 + opt-in 프로필)에 한정(ADR-025 ⓒ).
- **store 없음**: 경로·날씨·캘린더 일정 내용은 라이브. 지오코딩만 인메모리 메모이즈(ADR-003).
- **좌표/시간 규약**: x=경도·y=위도, 내부는 naive KST(변경 없음). swap·시간대 버그 주의. 톡캘린더 UTC는 client 경계에서 변환(위 future consideration 참고).
- **ODsay 한계(실측 정정)**: totalTime은 도보(access·환승·egress) **포함**하나 시간 파라미터 없어 미래 배차/막차/급행 미반영(평균) → 심야/저빈도 후처리(ADR-008) + 디스클레이머.
- **버퍼·날씨 정책**: 버퍼=base(발권·승강장·현실오차)+배차대기(headway, ODsay intervalTime 기반 — 첫차 전체·환승 절반·임계값10·상한15; **plan_departure 한정**, ADR-014). 도보는 totalTime 포함이라 제외, 날씨는 가산 아닌 **안내**만(ADR-007).
- **경로 큐레이션**: 최소시간(=추천)·최소환승·최소도보 + mode 라벨, 선호 선택은 LLM(ADR-008).
- **안전 원칙**: 좌표 특정 못 하면 unresolved, 예보 지평 밖이면 None, 항상 디스클레이머.
- **plan_departure의 위상**: legacy 아님 — Calendar-backed 구조에서도 핵심 이동 계산 엔진(ADR-024 ⓖ).

## 잔여 운영 항목
- [x] ODsay 허용 IP — **추가 등록 불필요**(ODsay 회신 확인). 현재 `210.109.82.101` 등록·인증 통과 상태로 충분.
- [x] API 키 3종 발급·`.env` 반영(ODsay·카카오 로컬·기상청 단기예보).
- [x] ghcr PAT(`write:packages`)·KC 콘솔 등록.

## 명령어
- 테스트: `.venv/bin/pytest -q`
- 린트: `.venv/bin/ruff check .`
- (개발) 서버: `python -m app.server`
- 실 API 픽스처 수집: `set -a; source .env; set +a; <스크립트>`

---
*규칙: 큰 단계가 끝날 때마다 이 파일의 체크박스·"확장 로드맵"을 갱신한다. 문제 해결 서사는 `docs/DEVLOG.md`에 기록.*
