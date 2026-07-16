# 진행 상황 (PROGRESS) — 언제나가(Eonjenaga) Stateless Schedule Assistant (익명 읽기전용 8도구)

> **새 세션은 이 파일부터 읽으세요.** 현재 상태·다음 작업이 여기 있습니다.
> 설계 근거는 `docs/PRD.md`(제품) · `docs/ARCHITECTURE.md`(구조·확정 API/필드) · `docs/ADR.md`(결정).
> 프로젝트 지침은 루트 `CLAUDE.md`. 문제 해결 서사·과거 실측 기록은 `docs/DEVLOG.md`.
> 기능 업그레이드 후보(경쟁 공백 리서치)는 `docs/RESEARCH-features.md`.

## ✅ 현재 상태 (2026-07-14 — ADR-035 서울 버스 A+B 구현·라이브 스모크 PASS·익명 읽기전용 8도구·새 세션은 여기부터)

**최신(ADR-035, 2026-07-14 — 서울 버스 통합 A+B 구현 완료)**: 지하철 첫-leg 실시간(2026-07-13)에 이어 **서울 시내버스 막차 resolved(A) + 버스 첫-leg 실시간(B)** 을 브랜치 `feat/seoul-bus-realtime`에 구현(새 도구 없음, 8도구·계약 불변 — `_LAST_DESC`만 서울 버스 반영 갱신). **막차 A**: `plan_last_departure`가 서울 버스(busCityCode=1000·busLocalBlID·arsID 매핑) leg를 `getStaionByRoute`의 정류소별 `lastTm`으로 지하철과 동일 min-역산에 편입 → 혼합·버스-only 모두 `resolved`. 비서울(city≠1000)·미매핑·버스키 미설정은 `unsupported` 유지(ADR-034 단정 금지). **실시간 B**: 첫 승차 leg이 서울 버스·임박이면 `getStationByUid`로 다음/그다음 버스를 출발 타이밍 문구로 병합, 그 외/운행종료/실패면 배차평균 degrade. `SEOUL_BIS_KEY`(선택 env). **414 tests green·ruff clean·playmcp JSON은 `_LAST_DESC`만 갱신.** **라이브 스모크 PASS(2026-07-14)**: 경복궁역→부암동주민센터(서울 버스 1020) 막차 resolved(deadline 23:47·bus 막차 23:56 via getStaionByRoute)·첫-leg 실시간("곧 도착·3분후") 성사, 사당→예술의전당(city 1130)·광화문→홍대(city 1170) 비서울 버스 unsupported 정확, 지하철 무회귀.

**직전(ADR-035, 2026-07-13)**: `estimate_arrival`·`plan_departure`에 **서울 지하철 첫-leg 실시간 대기 enrichment** 추가. 임박(≤15분)·서울 지하철 첫 leg일 때만 `realtimeStationArrival`로 다음 열차 조회해 출발 타이밍 문구(`RouteOption.first_leg_realtime`)로 병합, 그 외/실패면 배차평균 degrade. `SEOUL_SUBWAY_KEY`(선택). 방향 매칭=ODsay `passStopList` 방면역 규칙(라이브 검증). 버스 게이트는 아래 기록.

### 🚌 ADR-035 실측 게이트 결과 (2026-07-13, 라이브)
- 🟢 **G3 ODsay↔서울 매핑 PASS**: ODsay가 버스 `startArsID`·`busLocalBlID`·cityCode=1000, 지하철 `passStopList`(경유역 순서) 직접 제공 → 매핑 계층 불요.
- 🟢 **G4 지하철 실시간 PASS**: `realtimeStationArrival` 200·**10~89ms**·키 즉시 유효·서울 1~9호선+경전철+**코레일(경의중앙·수인분당)**+신분당 커버·필드완비(`barvlDt`·`recptnDt`). 방면역 방향매칭 라이브 검증. ⚠️ 일부 역명(예 신정) INFO-200 → degrade.
- 🟢 **G5 상업이용 PASS**: 공공누리 제1유형(출처표시). 🟡 **G0 rate limit**: 개발 1,000/일·운영 증가.
- ⚫ **G1 버스 막차 per-stop / G2 버스 실시간 BLOCKED**(2026-07-13): `ws.bus.go.kr/api/rest` 전역 503(새벽·대낮 동일, **무키·공식샘플·브라우저 모두 503**, 응답헤더 백엔드 무가용 신호 → 서버 장애 확정, 우리 키/코드 무관). ✅ **2026-07-14 재프로브 완료 — G1·G2 UNBLOCKED**(아래 블록). per-stop 전제 라이브 확정.

### 🚌 버스 재프로브 결과 (2026-07-14, 라이브) — G1·G2 UNBLOCKED
**서버 복구 확인**: `ws.bus.go.kr` 무키 요청이 **401 "serviceKey 파라미터가 필요합니다"**(2026-07-13엔 무키도 503) → 서버 정상화. `SEOUL_BIS_KEY`(64자·특수문자 없음, raw 그대로 사용) 즉시 유효, 프로브 전건 **HTTP 200·0.03~0.39s**.
- 🟢 **G1 버스 막차 per-stop PASS**: **`busRouteInfo/getStaionByRoute`**(busRouteId → 정류소 전체, 6020=57개)가 **정류소별 `lastTm`·`beginTm`을 직접** 준다. `lastTm` 53/57 고유·노선순 **단조 증가**(강남역12번출구 20:09 → 인천공항T2 22:35 → 종점 역삼역 00:00) = "막차가 각 정류소를 지나는 시각". **per-stop 전제 라이브 확정.** → 막차 역산 소스 = 이 엔드포인트(단일 콜로 노선 전 정류소 확보).
- ⚠️ **엔드포인트 의미 차이(설계 직결·측정으로 규명)**: `stationinfo/getStationByUid.lastTm/firstTm`은 **노선 기점 막차/첫차 출발시각(전 정류소 동일값, 6020=2010/0400 고정)**이라 per-stop 막차가 **아니다** — 막차 역산에 쓰면 전 정류소에 터미널 시각을 꽂아 **오답**. ADR-035 초안이 지목한 `getBustimeByStation`은 불요, **`getStaionByRoute`로 대체.**
- 🟢 **G2 버스 실시간 PASS**: `arrive/getArrInfoByRoute`(stId+busRouteId+ord → `arrmsg1/2`·`isLast1/2`·`vehId`·다음정류소)·`stationinfo/getStationByUid`(arsId → arrmsg·isLast) 모두 200. 예: 강남역 6020 "13분5초후[5번째 전]".
- **구현에 반영할 데이터 특성**: ⓐ터미널(seq 1) `lastTm` 공백(":") → skip ⓑ"가상" 회전구간 정류소는 `arsId` 없음 → skip ⓒ왕복 노선은 같은 arsId가 다른 seq에 재등장(역삼역 23812=seq1·57) → **seq/ord로 방향 구분**(= `getArrInfoByRoute`가 `ord`를 요구하는 이유).
- 🟢 **ID 매핑 게이트 PASS**(271번 실측): ODsay 버스 leg가 `busLocalBlID`(=BIS `busRouteId`)·`startArsID`(=`arsId`)·`startLocalStationID`(=`station`/stId)·`busCityCode`(1000=서울)를 직접 제공 → **BIS에 그대로 투입, 퍼지 매칭·외부 노선 테이블 불요.** (광화문역 seq34·lastTm 23:12·실시간 200 교차 확인)
- 🟢 **지하철 sub-구간 게이트 PASS**: 혼합 경로(부평→노량진 1호선 + 640 버스)에서 지하철 sub-구간 `subwayPathSchedule(152→136)`=board_time 23:40·segments 3 → **혼합 경로도 지하철 부분 막차 조회 가능.**
- **설계 확정(A+B·혼합 resolved)**: 순수 엔진 `compute_last_departure`가 이미 leg-agnostic → **혼합 지원은 서비스 계층(leg별 `LegConstraint` 조립)만.** 막차 소스=버스 leg `getStaionByRoute.lastTm`+지하철 run `subwayPathSchedule`. 실시간=`getStationByUid(arsId)` busRouteId 필터. 8도구 계약 불변. 브랜치 `feat/seoul-bus-realtime`.
- 🔲 **남은 미완**: 막차 시각 **정확성 수동 대조**(공식 시간표 대비)는 미실시 — 자동 프로브는 필드 존재·per-stop 변동 확인이지 시각 정확성 보증 아님.


**배경**: 카카오 톡캘린더 API가 **사업자 등록(사업자등록번호)을 요구**해 write 불가로 판명 → 쓰기 2도구·OAuth AS·Supabase UserStore·Fernet·익명 discovery 게이트를 **전부 제거**하고 **익명 읽기 6도구**로 회귀(ADR-032). 이후 write 폐기로 약해진 사용자 스토리를 보완하려 **읽기 2도구를 추가**(ADR-033) → **익명 읽기 8도구**. 제출 전 안정성 감사로 계약·정확성·429 안정성을 정비(ADR-034).

**익명 읽기전용 8도구**: `search_place`·`plan_departure`·**`estimate_arrival`**·**`plan_last_departure`**·`get_weather`·`review_schedule`·`find_available_slot`·`plan_route_schedule`.

**현 상태(ADR-034)**: 익명 읽기전용 8도구. **전체 374 tests green · ruff clean(tests 포함)**. 제출 전 감사 반영 — ⓐ`calendar_suggestion`/`CalendarSuggestion` 응답 필드 완전 제거 ⓑ막차 상태 두 축 분리(`resolution_status`+`departure_status`/`can_depart_now`, `feasible` 제거) ⓒ버스 포함 경로 `unsupported`·subwayPathSchedule 단일 콜 실패 시 `unresolved`(폴백 제거) ⓓ`estimate_arrival` 자동 날씨 제거 ⓔ막차 노출 시각 분 내림 ⓕ정방향 가산식 표현 ⓖ`plan_route_schedule` 동률 처리(`equivalent` 플래그) ⓗODsay 429 Retry-After 존중·소진 시 `rate_limited` graceful. `playmcp_listTools.json` 재생성 diff 0(8도구·캘린더 잔재 0·전부 ≤1024자). 브랜치 `feat/anon-discovery-gate` **미push**(백업 `backup/calendar-write`=`93bc301`에 write 구현 보존). 라이브 Endpoint = `https://eonjenaga.playmcp-endpoint.kakaocloud.io/mcp`(구 auth 8도구 배포본 — 재배포 필요).

### 🚉 막차(plan_last_departure) 검증 기록 — 완료/미완료 구분
- ✅ **완료(자동)**: 순수 엔진(`test_last_train.py` — `day_code`·`service_date`·`parse_timetable_time`·`compute_last_departure` min-역산)·통합(`test_service.py` — 지하철 전용 단일 콜 resolved·환승 2회 단일 콜·토/일 day_type·버스 unsupported·subwayPathSchedule 실패 unresolved·이미 지난 시한 already_missed·분 내림·rate_limited). 계약 계층은 fixture 기반으로 전건 green.
- ✅ **완료(0단계 라이브 스모크, 2026-07-13)**: `subwayPathSchedule`(MODE=4) 무료 키 동작·ID 네임스페이스 일치(searchPubTransPathT `startID`==`SID`) 확인, fixtures 3종 채집.
- 🔲 **미완료(수동 대조 필요)**: **막차 실시간표 정확성 수동 대조 미실시** — subwayPathSchedule `departureTime`이 실제 해당 역·요일 막차와 일치하는지 현장/공식 시간표 대조는 안 했다(자동 통과는 계약·산식 검증일 뿐 실 데이터 정확성 보증 아님). 🔲 **로컬 실키 E2E**(.env 소싱, 지하철 resolved·버스 unsupported·429 graceful) 미실시 — 재배포 검증 단계에서 수행. 🔲 중간 종착(조기종착) 열차 탐지 미구현(한계, ADR-034).

**직전 완결(ADR-032)**: 익명 읽기 6도구·312 tests green(8커밋 C1~C8). 6도구 무인증 `tools/list`·OAuth discovery 404 확인.

### ⏭️ 다음 작업 — 재배포·재등록 (사용자 수동 단계)

1. [ ] **KC 콘솔 env 정리** — 유지: `KAKAO_REST_KEY`·`ODSAY_API_KEY`·`KMA_SERVICE_KEY` (+ 선택 `SEOUL_SUBWAY_KEY` — 설정 시 지하철 첫-leg 실시간, 미설정 시 배차평균 degrade, ADR-035). 제거: `MCP_ISSUER_URL` 외 auth 전부(OAuth client id/secret·JWT·Fernet(`MCP_TOKEN_CIPHER_KEY`)·redirect·`KAKAO_ADMIN_KEY`·`USERSTORE_DB_URL`). 구 코드도 `MCP_ISSUER_URL` 미설정 시 익명으로 뜨므로 push 전에 해도 안전(폴백 검증 겸함).
2. [ ] **push → KC rebuild** — `git push origin feat/anon-discovery-gate`.
3. [ ] **라이브 검증** — `GET /health` 200 / MCP Inspector `tools/list` 무인증·정확히 8도구 / `/.well-known/oauth-authorization-server` 404 / `tools/call`(`search_place`·`plan_departure`(ODsay IP 허용목록 유효 확인)·`get_weather`·`estimate_arrival`·`plan_last_departure`(막차 시한·병목 구간)).
4. [ ] **PlayMCP 재등록**(mcpId `65773741535198597`) — 기존 항목 수정 우선(인증 OAuth→없음, authorize/token URL 제거). 콘솔이 인증 방식 전환을 막으면 삭제 후 신규 등록. '정보 불러오기'가 `tools/list` 자동 조회 → 8도구 반영 확인 → 임시 등록 → AI 채팅 시나리오(단일 출발 / 정방향 도착 / 막차 역산 / events 직행 / 일정 없이 요청→`need_events` 재질의 왕복 / 동선 추천) → 심사 제출.
5. [ ] **후속(제출 후, 범위 밖)** — main 머지 · main의 `.github/workflows/supabase-keepalive.yml` 삭제 · Supabase 프로젝트 정리(저장된 카카오 refresh 토큰 파기=개인정보) · 카카오 콘솔 Redirect URI·동의항목 정리.

---

## 한 줄 요약
**도착 시각을 기준으로 언제 출발해야 하는지** 자연어 한 문장으로 알려주는 **무상태** MCP 서버(Python/FastMCP), 카카오 PlayMCP에 배포. 정체성 = **Stateless Schedule Assistant**(무상태·익명·읽기전용 6도구). **[2026-07-12] ADR-032** — 톡캘린더 write가 사업자 등록(사업자등록번호) 요구로 막혀 방향 B '등록 창구'(write 핵심·OAuth·Supabase)를 폐기하고 **익명 읽기 6도구로 회귀**(단일 출발 역산 + 하루 일정 리뷰 + 빈시간 + 동선 추천). 캘린더 일정은 호스트 캘린더MCP / manual `events` 인자로 흡수. (직전 방향 B 로드맵은 아래 "확장 로드맵"에 히스토리 보존.)
차별점: **도착 시각 역산**(한국 앱/API엔 없고 구글맵만) + 자연어 + 여유시간·날씨 종합 + 하루 일정 체이닝. 예) "내일 오후 2시 신도림역 도착하려면 신정역에서 몇 시에 나가?"

## 재개 방법 (cold start)
1. 이 파일 + `docs/ARCHITECTURE.md` + `docs/ADR.md` + 루트 `CLAUDE.md` 읽기.
2. 환경: `.venv` 없으면 `python3 -m venv .venv && .venv/bin/pip install -e ".[dev]"`.
3. API 키 3종(`.env`, gitignore) — 아래 "핵심 컨텍스트" 참고. 자동로드 없음 → API 명령 앞 `set -a; source .env; set +a`.
4. 상태 확인: `.venv/bin/pytest -q && .venv/bin/ruff check .`
5. **다음 = 재배포·재등록**(위 "⏭️ 다음 작업" 체크리스트, 사용자 수동 단계). 확장 로드맵(Phase A~E, 방향 B/write/OAuth/Supabase)은 **ADR-032로 폐기·히스토리 보존** — 현 코드/배포와 불일치이며 write 구현은 백업 브랜치 `backup/calendar-write`(`93bc301`)에 보존.

## 현재 상태 (스냅샷)
- **익명 읽기전용 8도구 구현·완결**: `search_place`·`plan_departure`·`estimate_arrival`·`plan_last_departure`·`get_weather`·`review_schedule`·`find_available_slot`·`plan_route_schedule`. **374 tests green · ruff clean(tests 포함)**. 무상태·개인정보 미보유·인증 불필요·캘린더 미접근(ADR-034).
- **[2026-07-12] ADR-032 — 방향 B 폐기·익명 읽기 회귀**: 톡캘린더 API가 사업자 등록(사업자등록번호)을 요구해 write 불가 → 쓰기 2도구·OAuth AS·Supabase UserStore·Fernet·익명 discovery 게이트를 전부 제거. 6도구 익명 `tools/list` 무인증 조회·OAuth discovery 404 확인. 브랜치 `feat/anon-discovery-gate`(미push), write 구현은 백업 브랜치 `backup/calendar-write`(`93bc301`) 보존.
- **배포 파이프라인** — KC Git 소스 빌드 → 공개 Endpoint `https://eonjenaga.playmcp-endpoint.kakaocloud.io`(`/mcp`·`/health`). 재배포·PlayMCP 재등록은 위 "⏭️ 다음 작업" 체크리스트.
- **핫패스 SLA**: 실측 ~0.5–0.7s(p99 3s 여유), 라이브 검증 반복 완료.
- 상세 문제 해결 서사(발견 1~20, R1~R4 실측 라운드, display v1→v3 반복)는 `docs/DEVLOG.md` 참조 — 이 파일은 그 결과만 요약한다.

## 사용 예시 5종
> 자연어로 입력(호스트 LLM이 구조화 인자 추출 = 핵심 설계). 프롬프트 → 기대 도구 → 통과 기준.
1. **단일 출발 역산** → `plan_departure`: "내일 오후 2시 신도림역에 도착하려면 신정역에서 몇 시에 나가야 해?" → 추천 출발시각 + 경로 대안(최소시간/환승/도보) + 배차 안내 + 디스클레이머.
2. **하루 일정 리뷰** → `review_schedule`: "내일 일정 정리해줘 — 오전 10시 신림역 약속, 오후 1시 강남역 미팅, 오후 5시 판교역." → 구간 이동 끼운 타임라인 + 구간별 추천 출발시각.
3. **빈 시간 찾기** → `find_available_slot`: "내일 오전 10시 신림역, 오후 5시 판교역 일정 사이에 홍대에서 90분짜리 약속 잡을 빈 시간 있어?" → 약속 가능 창(start~end).
4. **모호한 장소 되묻기** → `search_place`: "시청역이 어디야?" → 단일특정 안 되고 후보 여러 개(전국 시청역) 되물음(ADR-009).
5. **날씨 단독 조회** → `get_weather`: "오늘 저녁 7시 강남역 날씨 어때?" → 단기예보 슬롯(강수확률·기온), 지평 밖이면 확인 불가(날조 금지).

## 🗄️ 확장 로드맵 — Calendar-backed Schedule Assistant (ADR-024/025) — ⚠️ ADR-032로 폐기(히스토리 보존)

> **⚠️ [2026-07-12] ADR-032 폐기**: 카카오 톡캘린더 write API가 **사업자 등록(사업자등록번호)을 요구**해 write 불가로 판명 → 방향 B '등록 창구'(write 2도구·OAuth AS·Supabase UserStore·Fernet·익명 discovery 게이트)를 **전부 철회**하고 익명 읽기 6도구로 회귀했다. 아래 Phase A~E·방향 B 피벗·확정 결정 로그는 **히스토리 보존용**이며 현재 코드/배포와 불일치(write 구현은 백업 브랜치 `backup/calendar-write`=`93bc301`). 현 상태·다음 작업은 이 파일 **최상단** 참조.
>
> Phase별 진행. **각 Phase = `main`에서 딴 피처 브랜치 1개 → gate 통과 → conventional commit → STOP·승인 대기**(다음 Phase 자동 진행 금지). 세부 계획은 세션 계획서(`~/.claude/plans/calendar-backed-schedule-assistant-*.md`), 근거는 ADR-024/025.

**[병행 트랙]** 톡캘린더 REST **scope 권한 신청** — Phase A 착수와 **동시 제출**(외부 승인 지연이 최장 리드타임, Phase C 진입 블로커).

### ⭐ 방향 B '등록 창구' 피벗 (2026-07-07, ADR-027) — 로드맵 재조정 근거

**반증**: Phase C2 라이브 스모크(DEVLOG 2026-07-07)에서 kapi read 정책 확정 — **목록/상세는 "우리 앱이 만든 일정 + 구독 공개 캘린더"에만 풀 필드를 주고, 사용자 본인이 앱/타 서비스로 만든 일정은 `time`만 반환**(id 없어 상세 조회 불가). 문서 verbatim + 스코프 무관 + 카카오 스태프 확답(의도된 프라이버시·영구) 3중 확정. **티어 1 "사용자 캘린더 자동 read"가 구조적으로 막힘.**

**전환**: 자동 read 폐기 → **등록 창구화.** 언제나가가 등록 창구가 된다 — 일반 일정까지 `create_calendar_event`로 우리 API를 통해 등록 → 우리 거라 read 가능 → **등록·정리·동선·알림이 한 흐름.** manual(`events`)은 미등록 일정 보완. (카카오 권장 패턴 "API로 만들고 API로 읽어라"와 동일 = Option B.)

**정정 목록**:
- `RESEARCH-talkcalendar.md §6`("톡캘린더 REST = 장소·좌표 포함") = **앱 생성 일정 기준의 오판** → 정정 완료(우리 생성분·구독분만 read).
- ADR-024 ⓐ 티어 1·provider 근거, ADR-025 ⓑ/ⓔ dual-source read 전제 = **부분 Superseded(ADR-027)** — 본문 보존, 마킹 완료. write·Protocol·UserStore·TimelineItem·DeparturePlanner는 존속.
- `review_schedule` calendar mode = **병합(배타→MERGE 동작 변경)**: 읽을 수 있는 이벤트(등록분+구독분)+manual `events` 시간순 병합, **제목+시작시각 완전중복만 제거**(유사도 판정 없음·결정론). 기존 events-only 테스트 기대값 갱신(Phase D 착수 시 TDD).

**Phase 순서 재조정**: **Phase D(write)가 핵심 경로로 앞당겨짐.** C2 read 코드(366 green)는 폐기 않고 존치(등록분·구독분 되읽기엔 유효) — 목표만 "자동 read"→"등록분 되읽기"로 전환. Phase E(동선 최적화)는 등록 창구로 등록되어 흐름에 진입(아래 각 Phase 참조).

### Phase A — `DeparturePlanner` 추출 (behavior-preserving, ADR-025 ⓗ) ✅ 완료 `refactor/departure-planner`
- [x] 변경범위: 신규 `app/planner.py`(이동 계산 공통 레이어) + `TripService` 위임 전환. 엔진 순수함수(rank_routes/build_itinerary/find_slots)·기존 tool 계약은 불변. `_to_option`/`_leg_option` 중복은 통합 않고 이사만(과잉 추상화 금지).
- [x] gate: **동작 변화 0** — 기존 232 tests **무수정** 통과(+신규 test_planner 9 = 241) · ruff clean · 5도구 스키마 diff 0.
- [x] 커밋: `refactor(planner):`(a8873b0) 추출 → `refactor(service):`(53f41c8) 위임 배선 → `docs:`(29d03d0) 코드 맵 반영.

### Phase B — `TimelineItem[]` + `CalendarSource` seam (additive) ✅ 완료 `feat/timeline-calendar-seam`
- [x] 변경범위: `TimelineItem` 모델 + `Itinerary.timeline` 필드 **추가**(`itinerary_display` 렌더러·포맷 불변, ADR-025 ⓕ). `CalendarSource`(읽기 Protocol `fetch_events`) + `ManualCalendarSource`(events 인자 어댑터). `TripService(calendar_source=None)` keyword 주입, `need_events` 자리 폴백(기존 계약·익명 모드 보존). `CalendarWriter`는 여기서 정의 안 함(Phase D).
- [x] gate: 기존 전체 무수정 통과(특히 display 스냅샷) · 응답 diff=`timeline` 필드 추가뿐(inputSchema·server.py 불변) · ruff clean(총 250 tests).
- [x] 커밋: `feat(review):`(a8b4e3d) TimelineItem → `feat(calendar):`(f2f4d5e) CalendarSource seam.

### Phase C — 캘린더 실연동 (티어 1) — 진입 게이트 ✅ 통과·γ 확정, C0~C2 분할
- [x] **진입 게이트(OAuth 스모크, docs 산출물 = `docs/RESEARCH-oauth-smoke.md`)**: 항목 1~4·6·8 PASS · 7 docs-PASS(웹훅 발화 실증은 배포 시 잔여) · **5 = γ 확정** — 우리 서버가 OAuth AS 겸임, 카카오는 upstream IdP 위임(**ADR-026**). β "토큰 미저장 가능" 폐기 → **UserStore 토큰 저장 + at-rest 암호화 필수.**
- 잔여 미검증(구현 중 확인): 실사용자가 카카오톡 앱에서 장소 찍어 만든 일정의 좌표 유무(스모크 4 파생) — 없으면 name/address → 기존 지오코딩 폴백(ADR-009/015/018/022).

#### Phase C0 — γ 문서 정렬 (코드 0) ✅ 완료
- [x] ADR-026 신설(β→γ 전환 근거·보안 결정 4건) + ADR-025 갱신 노트(본문 보존) + PROGRESS C1 분할 반영 + ARCHITECTURE OAuth AS 계층 + CLAUDE.md 문구 + `RESEARCH-oauth-smoke.md` 커밋.

#### Phase C1 — OAuth Authorization Server `feat/oauth-authorization-server`
> **subphase마다: tests 먼저 → 구현 → pytest/ruff → commit → STOP**(다음 subphase 자동 진행 금지). **실행 제약: C1-4 전까지 PlayMCP/KC/카카오 콘솔 변경이 걸린 live smoke 금지** — C1-1~3은 로컬 unit/integration만. 모든 gate 공통: **기존 5도구 계약(inputSchema·응답·display) diff 0 · 익명 경로 회귀 없음 · 기존 250 tests 무수정 유지.**
- [x] **C1-1. Store + crypto + token primitives**: `app/store.py`(`UserStore` Protocol + SQLite(aiosqlite) adapter — **개발용, 이 상태로 프로덕션 배포 금지**) · Fernet 암호화 · `app/auth/tokens.py` JWT mint/verify(HS256·`kid`) · auth code/state 저장 정책(state=CSPRNG·code TTL 5분·1회성). **MCP access token TTL은 짧게**(카카오 access ~6h보다 충분히 짧은 값, 예: 1h — 스펙 Third-Party Authorization Flow의 Session Binding MUST §2 "validate third-party token status before honoring MCP tokens"를 폐기 반영 지연 상한으로 근사, ADR-026 참조). **외부 OAuth 엔드포인트 배선 없음.**
  - gate: unit tests + 기존 250 무수정 + ruff. **보안 gate(필수 테스트)**: JWT **aud 불일치·만료·서명 위조 거부** / auth code **원자적 consume(delete+return) — 동시 교환에도 1회만 성공** / SQLite 파일 원문에 refresh token **평문 부재 단언**.
  - ✅ 완료: 커밋 `feat(auth):`(5b96bcf) JWT mint/verify(`app/auth/tokens.py`) → `feat(store):`(9ffe719) UserStore+SQLite+Fernet(`app/store.py`·`app/auth/crypto.py`). **272 passed** baseline(기존 250 무수정 + 신규 22)·ruff clean. 보안 gate 3종 테스트 통과, `server.py` 미변경(5도구 계약·익명 경로 diff 0). deps에 PyJWT·cryptography·aiosqlite 명시. 인가 인프라 시각=tz-aware UTC(도메인 naive KST와 분리). 외부 배선 없음.
- [x] **C1-2. Kakao OAuth client**: `app/services/kakao_oauth_client.py` — code→token(`KAKAO_CLIENT_SECRET` 필수, KOE010)·refresh·access_token_info(회원번호). MockTransport 테스트. **실제 서버 배선 없음.**
  - gate: unit tests + 기존 250 무수정 + ruff.
  - ✅ 완료: 커밋 `feat(services):`(bc81966) `app/services/kakao_oauth_client.py`(code→token·refresh·access_token_info, 카카오=upstream IdP 위임 순수 transport) + MockTransport 9 tests. **281 passed** baseline(기존 272 무수정 + 신규 9)·ruff clean. client_secret 생성자 강제+항상 전송으로 KOE010 회피, refresh 응답 refresh_token 누락 허용(None), 카카오 에러 봉투→`KakaoOAuthError`(error_code 보존 — C1-3의 `invalid_grant` 매핑·Session Binding 실검증용, ADR-026 ⓖ). 시계·저장·JWT 매핑은 provider(C1-3)에 잔류. `server.py`/`store.py`/기존 5도구 미변경, 외부 호출 없음.
- [x] **C1-3. OAuth provider core**: `app/auth/provider.py`(authorize state 저장→카카오 URL / kakao callback 처리 로직 / auth code 발급 / token exchange) + `app/auth/middleware.py`(**HTTP Basic+body client 인증** — SDK가 client_id를 form body에서만 읽는 함정 해결, ADR-026 ⓓ). **`exchange_refresh_token`은 카카오 refresh(또는 `access_token_info`)를 실제 수행해 카카오 토큰 상태를 실검증** — 실패(unlink·revoke 등) 시 `invalid_grant`로 거부(스펙 Session Binding MUST §2, ADR-026 ⓖ). `/kakao/callback`은 **사용자 거부·카카오 에러 시 표준 OAuth 에러(`error=access_denied` 등)+`state`로 PlayMCP redirect_uri에 리다이렉트**(스펙 Third-Party 보안 고려사항 §5). pending state(카카오 왕복 중 원본 AuthorizationParams 매핑) **TTL 10분** 확정. 가능하면 ASGI 인메모리 E2E(스모크 8 패턴).
  - gate: unit/integration + 기존 250 무수정 + ruff. **보안 gate(필수 테스트)**: PKCE S256 실패 시 invalid_grant · state 불일치·재사용·TTL 만료 거부 / 카카오 왕복 중 **원본 AuthorizationParams(code_challenge·redirect_uri·resource) 보존** / **HTTP Basic 단독 요청(PlayMCP 재현)이 미들웨어로 통과되는 ASGI 테스트** / **refresh 시 카카오 토큰 실패 → invalid_grant 거부 테스트** / callback 에러 경로가 `error`+`state`로 정상 리다이렉트되는 테스트.
  - ✅ 완료(a/b/c 분할, 커밋 6건): **C1-3a**(`33b8d4e` pending state store·원자적 consume·TTL 10분 → `02532c9` provider authorize·kakao callback·open-redirector 방지 400) · **C1-3b**(`2df4681` typ=refresh JWT self-encoding+읽기전용 get_auth_code → `8a57909` exchange: 원자적 consume 성공 후에만 JWT·refresh 시 카카오 상태 매요청 실검증 스킵/캐시 없음) · **C1-3c**(`db40520` BasicAuthFormMiddleware Basic→form shim + create_auth_routes 인메모리 E2E). **319 passed** baseline(기존 281 무수정 + 신규 38)·ruff clean. 결정: consume-at-exchange(+get_auth_code) · refresh=typ 구분 JWT(회수 테이블 없음 → 카카오 실검증이 유일 무효화 경로, 불변식 B docstring 기록) · client=client_secret_post 등록(Basic·body 단일 form 수렴). **PKCE S256·redirect_uri 검증은 SDK /token 담당** — provider는 auth code에 보존만. server.py·models.py·기존 5도구 미변경. `load_access_token`·`revoke_token`은 C1-4 스텁.
- [x] **C1-4. server.py 배선 + live smoke**: `/.well-known`·`/authorize`·`/token`·`/kakao/callback`·unlink 웹훅 라우트(`build_server` optional 인자 — 기존 테스트 무수정) → **PlayMCP 인증 완주 테스트**(터널). ⚠️ **외부 등록(터널·카카오 콘솔 Redirect URI·PlayMCP) 필요 — 실행 전 무엇을 어디에 등록하는지 보고·승인 대기.** 검증 후 **teardown(임시 Redirect URI·등록 해제)까지 완료 조건.** 토큰·시크릿·키 원문 로그·기록 금지.
  - gate: 전체 pytest(기존 무수정) + ruff + **라이브 인증 완주** + 5도구 계약 diff 0·익명 회귀 없음.
  - ✅ 완료(2026-07-07): 커밋 `feat(server):`(4b86506) `build_server(service, *, auth=None)` optional 배선(FastMCP `auth_server_provider`+`AuthSettings` → SDK가 `/.well-known`·`/authorize`·`/token`·`/mcp` Bearer 게이트 자동 마운트) + `/kakao/callback`·`/kakao/unlink` custom route(인증 면제) + `load_access_token`(JWT→AccessToken, subject=회원번호)·`handle_unlink`(→`store.delete_user`) 실구현 + `create_auth_wiring`(env→provider) + `main` 단일루프(anyio) http+auth 분기(`BasicAuthFormMiddleware`+uvicorn) → `fix(auth):`(1ccff42) **client scope 등록**(PlayMCP `scope=calendar` → SDK invalid_scope 방지, 라이브 발견). **325 passed**(기존 319 무수정 + 신규 6)·ruff clean. **라이브 완주(터널 cloudflared + 카카오 콘솔 Redirect URI + PlayMCP OAuth 폼)**: `/token` **200**(PlayMCP=Basic 자격 → `BasicAuthFormMiddleware` 투영 → `client_secret_post` 검증 — **β 실패 지점 극복**) · 무토큰 `/mcp` 401 / 유효 Bearer 200 · UserStore 회원번호 행+카카오 토큰 **Fernet 암호문**(평문 부재). teardown 완료(PlayMCP 등록·카카오 Redirect URI 제거·테스트계정 앱 연결 해제·터널/서버/DB 정리). 서사·발견 2건은 DEVLOG(2026-07-07). **`revoke_token`은 `/revoke` 미사용이라 스텁 유지(삭제는 unlink 웹훅).** server.py·5도구 계약 익명 경로 diff 0.

#### Phase C2 — 톡캘린더 read 실연동 `feat/talk-calendar-read` ✅ 코드 완료 · ⚠️ 목표 전환(자동 read → 등록분 되읽기, ADR-027)
- [x] 변경범위: `app/services/talk_calendar_client.py`(`KakaoTalkCalendarClient` — 목록+**상세 N+1 `asyncio.gather` 병렬**(location은 상세에만, 스모크 4), **UTC ISO→naive KST 변환은 이 경계에서**, ADR-025 ⓖ) + `KakaoTalkCalendarSource`(CalendarSource — **호출 시점 `get_access_token().subject`로 사용자 해석** → UserStore 카카오 토큰 조회·만료 시 refresh, travel block 캘린더 기본 제외) + `create_service()` 주입 배선(익명 모드 100% 보존 — events 인자 우선 계약 불변).
- [x] gate: 전체 pytest(기존 무수정)·ruff **366 green** · **라이브 실토큰 E2E 완료** · 무토큰 익명 모드 회귀 없음·5도구 계약 diff 0. **실사용자 일정 좌표 유무 실측 = 반증**: kapi는 사용자 본인 일정을 아예 못 읽음(내용 은닉·좌표 이전 문제). id 없는 bare-time brief 제외 fix 포함(`354e666`).
- [x] 커밋: `feat(services):`(`d50f00d`) client → `feat(calendar):`(`ec26e7f`) source → `feat(server):`(`d832181`) 주입 배선 → `find_available_slot` date(`eae86ad`) → bare-time 제외 fix(`354e666`) → 라이브 발견 docs 3건.
- **⚠️ 목표 전환(ADR-027)**: 겨냥한 use case("사용자 캘린더 자동 read")는 kapi 정책으로 폐기. 코드는 **존치** — `KakaoTalkCalendarSource`가 읽는 것은 이제 ① 우리 앱 생성분(travel block·`create_calendar_event` 등록분) ② 구독 공개 캘린더. `review_schedule` 병합(위 방향 B) 배선은 Phase D에서 확정.

### Phase D — 쓰기 2도구 (티어 2) — **방향 B 핵심 경로(ADR-027)** `feat/calendar-write-tools`(C2 위 스택)
> **위상 승격**: 방향 B에서 write는 부가 기능이 아니라 read/정리/동선/알림을 성립시키는 **핵심 진입점**이다. `create_calendar_event`로 등록해야 kapi로 되읽을 수 있다.
> **브랜치 스택**(마감 임박, 머지는 대회 후): B→C0→C1→C2 미머지, `feat/talk-calendar-read`(C2) 위에 `feat/calendar-write-tools` 스택(main 분기 안 함).

**4대 설계 결정 확정(2026-07-07, ADR-028)** — ① 식별=전용 서브캘린더 1차+태그 보조(travel block만 서브캘린더, 일반 등록분은 기본 캘린더) / ② `create_calendar_event` 필드=`title`·`start` 필수·`end` 미제공 시 +1h·place 선택(서버 지오코딩, 실패 시 name-only) / ③ time-only(미등록 일정)=busy 표시+재등록 유도(slot 충돌 계산 포함, 시작시각 일치 시 time-only drop·manual 우선) / ④ 멱등=대상 키+내용 비교·**갱신은 delete+create 보장 경로(B-결정), update-in-place는 D6 확정 최적화(플래그 off)**.
**D0 문서조회(라이브 0)**: ①서브캘린더 스모크 #6 검증됨·③ EventBrief `time`에 start/end 존재·reminders=`Integer[]`·get-or-create는 name echo로 가능·④ update 엔드포인트 존재하나 런타임 미실측 → **라이브는 D6 한 번으로 합침(D0 토큰 재확보 생략), D1(로컬)부터 자율**.

- [x] **D0 — 문서 전용(코드 0·라이브 0)**: ADR-028(4결정+B-결정+D0 문서조회) + ARCHITECTURE 쓰기 시그니처 확정 + DEPLOY 메모(Supabase vs KC 관리형 DB) + DEVLOG. 커밋 `docs(adr):`.
- [x] **D1 — client write 메서드**(MockTransport TDD): `create_event`·`delete_event`·서브캘린더 `create/list/delete_calendar`·(플래그용)`update_event`. `_utc_iso` 재사용·비멱등 create/update는 재시도 없음(중복 방지)·`EventLocation`/`CalendarSummary` 추가·`_get_json`→`_request_json` 일반화. **377 green(+11)**·server.py/5도구 미변경. 커밋 `feat(services):`.
- [x] **D2 — `CalendarWriter` Protocol + Source 쓰기 + 식별 최종 전환**: `create_event`(기본 캘린더·태그 없음)/`upsert_travel_blocks`(전용 서브캘린더 get-or-create 이름매칭·태그 스키마 심기·동일 skip/다름 **delete+create**/잔존 delete). `_keep` 필터를 `type:travel_block` 기준으로 좁힘(created_by만으론 제외 안 함 — 일반 등록분 보존). `TravelBlockDraft`/`TravelSyncResult`(models)·`CalendarNotLinkedError`·순수 helper `_target_key`(start_iso 정규화 결정론)/`_content_sig`. **389 green(+12)**·D1 client 미변경·기존 travel-block 필터 테스트 무수정. 커밋 `feat(calendar):`.
- [x] **D3 — `create_calendar_event` tool**: ② 계약(title·start 필수·end +1h·place 선택 지오코딩·단일특정 실패 시 name-only+후보·무장소 수용)·annotations `_write_kwargs`(readOnly/destructive/idempotent=false). **auth build에서만 노출**(익명은 읽기 5도구 유지, `EXPECTED_WRITE_TOOL_NAMES`, 6=5+1). 지오코딩은 TripService, writer는 EventLocation만 받음(경계). `CreateEventResult`·`_create_event_briefing`. **398 green(+9)**·익명 회귀 0. 커밋 `feat(server):`.
- [x] **D4 — `sync_travel_blocks` tool**: review와 동일 leg 계산(planner)→travel block ④ upsert(동일 skip/다름 delete+create/잔존 정리). **잔존 삭제는 이번 sync 블록 시간범위 내로 한정**(부분 리뷰 시 범위 밖 보존, `_index_travel_blocks`에 start 추가). reminders `[0]` 명시·annotations `_write_kwargs(destructive=true·idempotent=true)`. **auth build에만 노출**(`EXPECTED_WRITE_TOOL_NAMES` 2, 7=5+2), 익명 5 유지. `TravelSyncResult` status/message/briefing. **405 green(+7)**. 커밋 `feat(server):`.
- [x] **D5 — time-only busy + `review_schedule`/`find_available_slot` 병합(ADR-027 ⓓ+결정 ③)**: client가 id 없는 bare-time을 **busy 블록**(synthetic `busy:<hash>` id, 상세 조회 없음)으로 유지. `_events_or_fetch(merge=True)` 병합(제목+시작 완전중복 제거·time-only 같은시작 drop·manual 우선·place 보강, `_merge_events`) — review/find_slot만, **sync(D4)는 merge=False로 계약 불변**. placeless busy는 `find_available_slot`에서 `_subtract_busy`로 슬롯 차단(leg엔 미사용). display "(제목 미상) 일정"+등록 넛지. 익명(무 소스)=events-only 회귀 0. 배타→병합으로 기존 3테스트+display 1테스트 의도적 갱신. **413 green**·write 도구 D3/D4 미변경. 커밋 `feat(calendar):`→`feat(review):`.
- **D6 — 라이브 E2E + 문서 + PlayMCP 재등록**(본인 계정 4977944420 + 전용 [TEST] 서브캘린더):
  - [x] **Track1 — kapi write E2E**(2026-07-08, direct-kakao 경량 토큰, PlayMCP 불요): ①get-or-create 멱등 ②create 좌표/name-only round-trip ③sync skip=2/update=1(delete+create)/fetch 되먹임 제외 0 ④**update round-trip PASS(event_id 보존·reminders 생존, B-결정 게이트)** ⑤병합 dedup — **전부 PASS**, teardown 잔존 0(delete/event×3+delete/calendar×1). **update-in-place 플래그 on 코드 반영**(sig-diff=update 주경로·delete+create 폴백, `KakaoTalkCalendarError`만 폴백; 417 green). 상세=DEVLOG(2026-07-08).
  - [~] **Track2 — PlayMCP 재등록**(진행 중, 2026-07-09): auth 8도구 라이브 배포·검증 완료, 제출 직전 잔여만 남음. **배포 방식 = KC Git 소스 빌드(private repo `departure-planner-mcp` + Fine-grained PAT Contents:Read, 브랜치 `feat/route-planning`)**, 이미지=코드만·시크릿 KC 주입(ADR-029 2026-07-08b). **엔드포인트 = `https://eonjenaga.playmcp-endpoint.kakaocloud.io`**(base; `/mcp`·`/health`·`/kakao/callback`). **컨테이너 포트 8080**(KC가 PORT env 주입). **KC env 제약 = 시크릿 ≤5·환경변수 ≤10** → 시크릿5(cipher/JWT/OAuth secret/kakao secret/DSN)+환경변수8(나머지)로 분배. **sslmode=`require`**(ADR-029 2026-07-08c). **라이브 E2E PASS**: OAuth 로그인 완주·무토큰 401·Supabase 토큰 저장(Fernet)·`create_calendar_event` 실제 톡캘린더 이벤트 생성. PlayMCP mcpId=`65773741535198597`(OAuth 폼: authorize/token=`{base}/authorize|/token`·client_id=`eonjenaga-playmcp-client`·scope=`calendar`, redirect=PlayMCP 발급). ⚠️ **V1·V2는 throwaway egress probe로 선행 완료(2026-07-08)**.
    - [x] **title-optional 반영·배포**(2026-07-09, `9fe50d1`): 라이브 UX에서 "약속 등록해줘"에 제목 되묻던 마찰 → `create_calendar_event.title` optional(required=[start])·서버 기본 제목("{place} 약속"). 재배포 후 라이브 검증(request에 title 부재=반영 증거). 확인 프롬프트(등록할까요?)는 호스트 LLM 재량·비결정적(별도, 후속). 503 green.
    - [x] **재등록 전 외부 관점 최종 리뷰**(2026-07-08): 심사 리스크 A/제품 UX B 양축, SDK 스키마 덤프 근거 — **Critical 0 → GO**. 즉시 수정 2건(`bf5a70b`, 494 green): **A-1** 입력 모델 docstring이 inputSchema `$defs`로 공개 유출("구글 캘린더 매핑"·ADR 참조 → 영문 안전 설명 교체·내부 노트 `#` 주석 이동) · **A-2** desc 3건 UTF-8 1,030~1,066B → **1,013/993/1,014B** 압축(1,024 한도 바이트 해석 리스크 제거·계약 의미/트리거/테스트 문구 불변). 상세·잔여 리스크 목록 = DEVLOG(2026-07-08).
    - [x] **Supabase V3/V5**(2026-07-09): 실 Supabase 계약 통과(testcontainers V5 32 green)·`_create_user_store` 6543 자동감지·cold-start 재시도 하드닝(`f4aa427`).
    - [ ] **제출 전 잔여(새 세션 재개 지점)**:
      1. ⚠️ **PlayMCP listTools 8도구 JSON 붙여넣기 — 취약함 확인, 코드 수정으로 대체 완료**(2026-07-09). 최초엔 수동 listTools 필드(`scripts/gen_playmcp_listtools.py` 산출 JSON)로 임시 해결했으나, **심사자가 콘솔에서 "정보 불러오기"를 재실행하면 무토큰 `tools/list`가 401을 받아 8개가 0개로 덮어써지는 위험을 실측 확인**(직접 재실행→0개). 근본 해결 = 항목 5(ADR-031 익명 discovery 게이트) — 수동 붙여넣기는 게이트 배포 전까지의 임시 조치였을 뿐, 재배포 후엔 "정보 불러오기" 자체가 재현 가능하게 8개를 돌려줌.
      2. **warm p99 실측(A-4)** — KC+auth+Supabase 라이브 구성. plan_route_schedule N=6(현 PASS는 로컬 익명 경로).
      3. **MCP Inspector 8도구 auth 빌드 재점검(A-8)** — 공개 엔드포인트로(기록이 5도구 시절).
      4. **unlink(연결해제) 삭제 검증** ✅ 완료(2026-07-09): 콘솔 연결해제 웹훅 **POST** 등록(`{base}/kakao/unlink`) → 스모크(없는 user_id→200·warm ~0.1s·GET 405) → **본인 계정 실 언링크 → Supabase `userstore.kakao_tokens` 해당 subject row 삭제(tokens=0) 확인**. 삭제 happy-path는 현 배포본으로 라이브 검증. ⭐ **어드민 키 진위 검증 구현·라이브 검증 완료**(2026-07-09, `1281859`): 카카오 웹훅 `Authorization: KakaoAK <대표 어드민 키>`를 상수시간 비교(hmac.compare_digest) — **위조/누락 헤더→401**(curl 확인)·**진짜 카카오 언링크→게이트 통과 후 삭제(1→0 확인)**; 진짜 삭제 성공이 KC `KAKAO_ADMIN_KEY`=콘솔 어드민 키 일치도 함께 증명. `KAKAO_ADMIN_KEY`는 auth 빌드 필수 env(fail-fast, 미설정 시 부팅 실패)·env 주입(secret 슬롯 5 소진). 하드닝(`24eb995` 실패 시 200 유지·warning/info/exception 로깅)도 재배포로 라이브 반영. → **보안 점검 완료. 남은 것 = 심사 요청**(비가역, 통상 1~2일·최대 7일). 심사 리드타임 마감 대비 역산(사용자 지시).
      5. ✅ **익명 discovery 게이트 구현 완료(ADR-031), 재배포 대기**(2026-07-09): 항목 1의 위험을 코드로 근본 해결 — `/mcp` JSON-RPC `method`가 `initialize`·`notifications/initialized`·`ping`·`tools/list`일 때만 무인증 통과(`AnonymousDiscoveryGate`, `app/auth/middleware.py`), `tools/call`은 기존 `RequireAuthMiddleware`(Bearer 게이트) 그대로 — OAuth provider/token 검증 재구현 없음, SDK가 만든 게이트된 raw app을 그대로 재사용. batch(배열 body)·malformed JSON·method 누락/비문자열·non-POST는 전부 게이트 폴백(스머글링 차단). `app/server.py`의 `build_http_app()`이 `/mcp` Route를 감싸 적용, 익명 빌드(auth=None)는 no-op(회귀 0). TDD로 신규 테스트 10건 + 기존 계약 테스트 1건 flip(`tests/test_server_auth.py`, 401→200), 523 green·ruff clean. 로컬 실측(SQLite+더미 OAuth env, 라이브 API 무접촉): 무토큰 `initialize`·`tools/list`(8개 확인) → 200, 무토큰 `tools/call` → 401. **KC 재배포 후 PlayMCP "정보 불러오기" 재실행으로 8개 유지 확인 필요**(다음 세션 재개 지점).
    - **후속(제출 후/선택)**: create 확인 프롬프트 UX(title vs confirm, 사용자 "나중에 확인" 보류) · keep-alive `SUPABASE_KEEPALIVE_DSN` secret 등록(cron main에 있음) · ODsay 429 degrade(발견 8 v1.2).
- **각 subphase: TDD → gate(pytest·ruff·읽기5도구 계약 diff 0·익명 회귀 0) → conventional commit.** 세부 계획서 = `~/.claude/plans/progress-adr-027-architecture-claude-md-radiant-rabin.md`.

### Phase E1 — `plan_route_schedule` (착수·read-only 추천, ADR-030) `feat/route-planning`(D 위 스택) — 상세 `docs/ideas/route-planning.md`
- **정체성**: 방문 후보 장소만 받아 **동선 최적 하루 순서 + 타임라인을 추천**(일정 *생성 제안*). 최종 사용자용 tool 1개, E1(장소 read-only)·E2(calendar-aware)·E3+(write-after-approval)는 내부 확장 단계. calendar write 금지 — 승인 시 기존 `create_calendar_event`/`sync_travel_blocks`로 이어지는 **접점(calendar_suggestions)만** 설계.
- **핵심 결정(ADR-030)**: 2단계 하이브리드 매트릭스(하버사인 top-K→간선 합집합만 ODsay 실측)·콜 예산 `MAX_MATRIX_CALLS=16`(N=6+s+e 최악 21콜 SLA 위협 차단)·raw 경로 캐시(planner)·전방 체이닝(`도착=출발+여유+이동`)·unresolved 전량 되묻기(D3 name-only와 구분)·상한 6·**익명+auth 양쪽 노출**(읽기 6/auth 8).
- **방향 B 연계(ADR-027 ⓖ)**: 추천 계획을 사용자 승인 시 **등록 창구(`create_calendar_event`)로 등록**해 read/정리/알림 흐름에 진입 — E3+가 방향 B에서 더 중심적 경로.
- **Subphase(각: TDD → gate[pytest 무수정+ruff+계약 diff 0+익명 회귀 0] → conventional commit)**:
  - [x] **E1-0 docs**: ADR-030 + PROGRESS + route-planning.md. `docs(adr):`(cdeed4a)
  - [x] **E1-1 `engine/routing.py`**: haversine·candidate_orders(top-K)·edge_union(예산)·rank_orders(실측 재평가)·chain_schedule(전방 체이닝). `feat(engine):`(25cba08) — +20 tests.
  - [x] **E1-2 planner 매트릭스**: 좌표쌍 raw 캐시 + matrix_leg/matrix_legs 병렬. `feat(planner):`(a125b5d) — +5 tests.
  - [x] **E1-3 models+service+briefing/display**: RouteVisit·RoutePlan·RouteAlternative + plan_route_schedule 오케스트레이션. `feat(service):`(6c6b828) — +17 tests.
  - [x] **E1-4 server 배선**: 도구 노출(EXPECTED_TOOL_NAMES 6)·계약 테스트 3건 갱신(len 5→6·7→8). `feat(server):`(35179d0) + N=6 콜 예산 증명(7bd64bd) — +3 tests. **480 green·ruff clean·기존 5+2 도구 계약 diff 0·익명 회귀 0.**
  - [x] **E1-5 라이브 스모크**(2026-07-08): **N=3·N=6 둘 다 PASS**. N=6(15콜)이 ODsay 무료 Basic rate limit 429를 유발 → **burst 축소(wave pacing, 호출 수 축소보다 우선·사용자 지시)로 해소** — 세마포어 위 `matrix_legs`에 웨이브 분할+간격, `matrix_wave_size=4`(8은 첫웨이브 초과라 실패)로 N=6 PASS. timeline 추가 호출 0·콜 예산 트리밍(≤16) 라이브 재확인. **부수 버그 2건 수정**: ① 첫 leg 거짓 '과거'(실 클럭 이중 read→now 단일 read) ② wave_size 튜닝. **483 green·ruff clean.** 상세 DEVLOG·ADR-030 ⓒⓓ. **관찰 이월 → 해소(E1-6)**: N=6 latency ~9.4s(pace+cold-start). `feat/fix/docs:`
  - [x] **E1-6 warm latency 재튜닝**(2026-07-08, D6 Track2 게이트 대비): 배포 전 tool contract/UX audit + 게이트 확인 중 plan_route_schedule **warm N=6이 p99 3s 초과**(mean 5.47s·max 7.83s) 발견 — 원인 wave pacing(예산 16→15콜→4웨이브→4.5s 바닥). **재튜닝 = `MAX_MATRIX_CALLS` 16→8**(pace 1.5s·wave 4 불변 — 좁히면 429 재발), 웨이브 4→2로 pacing 1.5s. **주입 파라미터화**(`TripService(route_max_matrix_calls=8)`·하드코딩 금지). warm 재측정 **mean 2.36s·max 2.55s·콜 5/run·4/4 ≤3s → PASS**. **tradeoff**: N=6는 top-1(5간선)만 실측(top-2/3 재랭킹 생략)·top-1 보존, 8이 6을 지배. **492 green·ruff clean·계약 drift 0**(inputSchema/description/annotations 불변). 상세 DEVLOG·ADR-030 ⓒ. `feat(service):`
- **E2(미착수)**: E1 엔진 유지 + CalendarSource 연결(우리 등록분·구독분 read 범위, ADR-027) — seam만 E1에 남김.

### 확정 결정 (2026-07-06 사용자 확정 · 2026-07-07 γ 반영)
- **방향 B '등록 창구' 확정(ADR-027, 2026-07-07)** — kapi read 정책 반증(사용자 본인 일정 read 불가) 후 사용자 확정. 자동 read 폐기·등록 창구화, `create_calendar_event`가 핵심 진입점, write(Phase D)가 핵심 경로. Option A(manual 티어0 유지·자동 read 폐기)·C(재조사)는 기각(C2 반증이 확정 사실이라 재조사로 안 되살아남).
- **`review_schedule` 병합 정책 확정(ADR-027 ⓓ, 2026-07-07)** — calendar mode = 읽을 수 있는 이벤트(등록분+구독분)+manual `events` **병합**(배타→MERGE 동작 변경). 중복 제거 = **제목+시작시각 완전 일치만**(유사도 판정 없음·결정론). 기존 events-only 테스트 기대값 갱신은 Phase D 착수 시 TDD로.
- **인증 구조 = γ(ADR-026, 2026-07-07)** — 우리 서버가 OAuth AS 겸임·카카오는 upstream IdP. **UserStore 토큰 저장 필수 + at-rest 암호화(Fernet) 필수**(β "PlayMCP가 매 요청 전달 시 저장 불필요" 가정 폐기).
- **UserStore 백엔드 = Protocol + SQLite(aiosqlite) 우선(2026-07-07)** — 목적은 로컬/터널 OAuth E2E 검증까지. **개발용 adapter — 이 상태로 프로덕션 배포 금지.** 프로덕션 백엔드는 DEPLOY gate의 KC 실측(persistent volume·managed DB·runtime env/secret 주입·KMS) 후 확정. **→ 프로덕션 백엔드 = Supabase Postgres 서울 확정(ADR-029, 2026-07-08, A1)** — `PostgresUserStore`(asyncpg)·`USERSTORE_DB_URL` 토글로 SqliteUserStore와 병존, ciphertext-only(Fernet 암호문만 저장·DB 평문 미도달), 프로덕션 사용은 egress 실측(V2/V3/V5) 뒤.
- **JWT = HS256 대칭 + env 주입, `kid` 포함(회전 여지만 확보)** — 발급자=검증자=우리 서버라 대칭 충분, RS256/JWKS는 외부 verifier 부재로 과잉. **인가 단기 상태(state·auth code·PKCE 관련)도 동일 SQLite(인메모리 불용)** — state=CSPRNG·code TTL 5분·1회 사용·**원자적 consume(delete+return)**·재사용 시 invalid_grant.
- **refresh token 암호화 키 = C1은 env 주입** — build-arg로 이미지에 굽기는 **임시 검증용만 허용(프로덕션 확정 아님)**. 프로덕션 배포 전 필수 실측: KC Secret Manager(유사 기능)/runtime env injection/KMS.
- **삭제 경로 = 카카오 unlink 콜백**(연결 해제 시 해당 사용자 데이터 자동 삭제, 도구 수 7개 불변 — 콜백 수신 지원 여부는 스모크 확인 항목).
- **Travel block 식별 = 전용 서브캘린더 + description 태그 병행**(서브캘린더 소속=1차 식별, 태그=보조 — 일괄 조회·삭제 용이, `fetch_events` 되먹임 방지도 캘린더 id로 자연 해결). 서브캘린더 생성 API·scope는 Phase C 스모크에서 실측 후 최종 확정.
- **출발지(집) 처리** = UserStore 프로필 home location 있으면 `start_from` 기본값, 없으면 기존 넛지(ADR-021) 유지.

### 미결 이월
- ~~`sync_travel_blocks`의 update vs skip 멱등 세부 기준~~ **→ 확정(ADR-028 ④, 2026-07-07)**: 키=대상 일정 identity+내용 비교, 동일=skip·다름=**delete+create 보장 경로**(update-in-place는 D6 실측 후 플래그). 미결 해소.
- ~~**[D6 미실측] `update/event/host` 런타임 동작**~~ **→ 해소(2026-07-08)**: D6 Track1 라이브 실측 **PASS**(event_id 보존·reminders 생존) → update-in-place 플래그 **on**(sig-diff 주경로), delete+create 폴백(`KakaoTalkCalendarError`만). DEVLOG 2026-07-08.
- ~~**[DEPLOY gate] 프로덕션 UserStore 백엔드·암호화 키 관리** — 후보 = Supabase vs KC 관리형 DB 비교 후 확정~~ **→ 확정(ADR-029, 2026-07-08, A1)**: **Supabase Postgres 서울·Supavisor 세션 풀러(IPv4)**, `PostgresUserStore`(asyncpg) 어댑터·`USERSTORE_DB_URL` 토글+fail-fast·전용 `userstore` 스키마/롤·timestamptz. **KC 실측 결과** — "KC 볼륨 없음·런타임 env 주입 불가"는 **PlayMCP in KC 무상 채널** 한정 관찰(KakaoCloud 본체 K8s Engine은 PVC·env·Secrets Manager/KMS 지원). **PII 기준 = '누가 평문에 도달하는가'**(현재 저장 = subject 회원번호 + Fernet 암호문 토큰; 집주소는 future opt-in 미저장 — Supabase는 암호문만 보관·평문 미도달). **Fernet·unlink 삭제는 백엔드 무관 유지.** 잔여 = ~~V1 콘솔 재실측·V2 egress 실측~~ **→ V1·V2 완료(2026-07-08, throwaway probe): V2 PASS(6543/5432/443 도달·주경로 5432 세션·Plan B 불필요·cold-start egress 갭)·V1(무상 채널에 런타임 env/시크릿/볼륨/로그 뷰 없음 → ⓕ 굽기 유지)** · V3(프로젝트 설정)·V5(계약 테스트)·`SELECT 1` 인증 RTT·Free→Pro 전환 시점.
- **[D6] PlayMCP 재등록 심사 리드타임** — D6 진입 전 심사 소요 시간 확인해 마감 대비 역산(사용자 지시).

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
- [ ] **Supabase keep-alive** — `.github/workflows/supabase-keepalive.yml`(2일 주기 `SELECT 1`). 필요: ① repo secret `SUPABASE_KEEPALIVE_DSN`(최소권한 롤·`?sslmode=require`) 등록 ② **schedule은 기본 브랜치(main)에서만 발화** → 배포 전 이 워크플로를 main에 올리거나 `workflow_dispatch` 수동 실행. cron이 **단일 실패점**이므로 ⇒
- [ ] **[운영 메모] 심사·데모 직전 Supabase 생존 수동 확인**(Free pause 방지 이중화) — 대시보드 active 확인 또는 keep-alive 워크플로 `workflow_dispatch` 1회 실행. 공개 "전체 공개" 전환 시 **Pro 승격**(no-pause)로 이 리스크 소멸.

## 명령어
- 테스트: `.venv/bin/pytest -q`
- 린트: `.venv/bin/ruff check .`
- (개발) 서버: `python -m app.server`
- 실 API 픽스처 수집: `set -a; source .env; set +a; <스크립트>`

---
*규칙: 큰 단계가 끝날 때마다 이 파일의 체크박스·"확장 로드맵"을 갱신한다. 문제 해결 서사는 `docs/DEVLOG.md`에 기록.*
