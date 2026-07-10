# 프로젝트: 언제나가(Eonjenaga) — AI 일정 비서 MCP

> ⚠️ **서비스명은 가칭 `Eonjenaga`(언제나가).** 확정 시 docs·서버명·도구 설명을 일괄 치환한다. **서버명·tool명에 "kakao" 포함 금지.**

도착 시각을 기준으로 **언제 출발해야 하는지** 자연어 한 문장으로 알려주는 무상태 MCP 서버. 카카오 PlayMCP에 등록한다.
차별점(지도앱·LLM 단독 불가): **도착 시각 역산**(한국 앱/API엔 없고 구글맵만 있음) + 자연어 + 경로 큐레이션(최소시간/환승/도보) + 날씨 안내.

> **진행 상황·다음 작업은 `docs/PROGRESS.md` 참조** (새 세션은 거기부터 읽고 재개).
> 설계 근거: `docs/ARCHITECTURE.md`(구조·확정 API/필드) · `docs/ADR.md`(결정) · `docs/PRD.md`(제품).

## 배경 (왜 이 프로젝트인가)
선행 프로젝트 "약손(복약 점검 MCP, `../kakao_mcp`)"은 완성·배포까지 했으나 ⓐ"정확한 약 이름" 진입 마찰로 실사용성이 낮고 ⓑ거의 동일한 경쟁자가 더 포괄적으로 존재해 차별화가 어려웠다. 메인을 이동 비서로 피벗했고(ADR-001), 약손의 검증된 MCP 패턴(server/service/client/matching/Dockerfile)을 초기 골격으로 재활용했다. 이후 정체성이 단순 출발 계산기에서 **Calendar-backed Schedule Assistant**(하루 일정·캘린더 연동까지 관리하는 일정 비서)로 확장 중이다(ADR-024/025, **방향 B '등록 창구' 피벗 ADR-027**) — 이 워크스페이스는 그 확장 라인이다.

## 기술 스택
- Python 3.11+
- MCP 서버: FastMCP (공식 `mcp` SDK) — **Streamable HTTP** 트랜스포트
- HTTP 클라이언트: `httpx` (비동기)
- 테스트: `pytest` (+ `pytest-asyncio`)
- 외부 데이터: ODsay(대중교통 길찾기) · 카카오 로컬(지오코딩) · 기상청(단기예보)
- **로컬 DB 없음** — 경로·날씨는 본질적으로 라이브라 복제 불가(약손과 결정적 차이, ADR 참조). 지오코딩만 인메모리 메모이즈.

## 아키텍처 규칙
- CRITICAL: **MCP는 무상태(stateless, no session) — Stateless 모드 기준.** 출발지·목적지·도착시각은 매 호출 시 인자로 받는다. 자연어("내일 2시") → 구조화 인자 추출은 **호스트 LLM의 몫**(PlayMCP 권장이자 핵심 설계). (Calendar-backed 모드: **우리 서버가 OAuth AS 겸임·카카오는 upstream IdP**(γ, ADR-026), 상태는 **UserStore(현재 저장 = 카카오 회원번호 subject + Fernet 암호문 토큰; 집주소 등 opt-in 프로필은 future·미저장)에 국한** — 프로덕션 백엔드 = **Supabase Postgres 서울**(암호문만 보관·DB 평문 미도달, ADR-029), 경로·날씨·일정 내용은 계속 비저장, ADR-024/026/029.)
- CRITICAL: **근거 없으면 단정하지 않는다.** 장소를 좌표로 특정 못 하면 임의 선택 금지 → `unresolved`(확인 불가). 날씨가 예보 지평 밖이면 `None`(날조 금지). 도착 역산은 "추천"이지 보장이 아니다.
- CRITICAL: **추천 출발시각은 "시간표 기반 참고치"** — ODsay는 시간 파라미터가 없어 실시간 교통·연착·미래 배차/막차/급행 미반영(평균값). 모든 응답에 디스클레이머. (v1.1: `subwayPathSchedule`로 지하철 시간 인지)
- CRITICAL: **버퍼 = base(발권·승강장 등 현실 오차) + 배차대기(headway, ODsay `intervalTime` 기반 — 첫 승차=배차 전체·환승=절반·임계값10 미만 0·leg당 상한15; `plan_departure` 한정, 배차 정보 없으면 환승가산 폴백 — ADR-014).** 도보는 ODsay totalTime에 이미 포함(실측), **날씨는 가산하지 않고 정보로 안내만** — 걷기는 날씨에 둔감·대중교통은 시간표 기반이라 분 환산은 근거 없는 추측(ADR-007). 버퍼의 모든 분(分)은 설명 가능해야 한다.
- CRITICAL: **경로 큐레이션 + 시간대 후처리.** ODsay 다중 후보를 최소시간(=추천)·최소환승·최소도보 대표로 추리고 mode 라벨. route search가 시간을 모르므로, 우리가 아는 `arrive_by` 시간대로 심야버스(번호 N·`lane.type`)·저빈도(`intervalTime`/`checkIntervalTimeOverYn`) 노선을 후처리 제거·경고(ADR-008). 선호 선택은 LLM 몫.
- 핫패스가 **라이브 외부 API**다(약손은 로컬 DB였음). 독립 호출은 `asyncio.gather`로 병렬화, 콜별 timeout, 지오코딩 메모이즈로 SLA(p99 3s) 방어. ⚠️ 공식 기준은 **평균 100ms·p99 3s(필수)** 인데 평균 100ms는 라이브 4콜 왕복상 비현실적 → 리스크로 인지(메모이즈 적중 시 0콜, 자주 쓰는 좌표 정적 테이블 선반영 검토, 초기 실측 스파이크로 확인).
- 외부 API 호출은 `app/services/`로 격리. 비즈니스 로직(역산·여유·격자변환·예보슬롯)은 **순수 함수**(`app/engine/`)로 분리해 외부 의존 없이 테스트.
- 비밀값(API 키 3종)은 `.env`에서 로드하고 절대 커밋하지 않는다. ⚠️ **`.env` 자동로드 없음** — API 치는 명령 앞에 `set -a; source .env; set +a` 필요.
- ⚠️ **좌표 순서 통일**: `PlaceRef`는 `x`(경도)·`y`(위도)로 보관. ODsay(X=경도/Y=위도)·**카카오(x=경도/y=위도)는 그대로 매핑**, **기상청만 (lat=위도, lon=경도) 입력**이라 swap 필요. 모든 변환은 클라이언트 경계 한 곳에 집중(swap 버그 방지).
- ⚠️ **시간은 KST(Asia/Seoul)**. naive datetime은 KST로 간주. 자정 넘김(내일 도착) 경계 처리. (한국은 DST 없음) **내부 규약은 유지** — 톡캘린더 UTC ISO timestamp는 `KakaoTalkCalendarSource`(client 경계)에서 변환해 이 규약으로 진입시킨다(tz-aware 내부 마이그레이션은 범위 밖, `docs/PROGRESS.md` future consideration).

## PlayMCP 준수 (CRITICAL)
- Streamable HTTP / Remote 공개 URL. **Stateless는 배포 채널 권장 사항** — 현재(읽기 5도구)는 개인정보 미보유·인증 불필요. Calendar-backed 확장(쓰기 2도구+UserStore) 시 OAuth 도입은 플랫폼이 지원하는 범위(요건 위반 아님, ADR-024/025). 단 **인증 지원 시 표준 MCP OAuth 스펙 전체 플로우 구현 필수 + PlayMCP 폼에는 우리 서버의 authorize/token URL 등록**(카카오 endpoint 직접 등록은 구조적 불가 — γ, ADR-026).
- **MCP 프로토콜 버전**: 최소 `2025-03-26` ~ 최대 `2025-11-25` 지원. 사용 SDK(FastMCP/`mcp`)가 이 범위를 만족하는지 **버전 확인 필수**(안 맞으면 "정보 불러오기" 실패 → 등록 실패).
- **서버명·tool명에 "kakao" 포함 금지** (위치·대소문자 무관). 내부에서 카카오 로컬/톡캘린더 API를 쓰는 것은 무방 — 식별자·설명에만 노출 금지(내부 클래스·파일명은 예외, ADR-024 ⓕ).
- tool 이름: `[A-Za-z0-9_-]`, 고유, case-sensitive. tool **3~10개 권장**(현재 5개, 목표 7개 — 읽기 5 + 쓰기 2). **툴 이름엔 서비스명(언제나가/Eonjenaga) 포함 불필요** — 카카오가 PlayMCP 지정 prefix를 자동 부여(단 description엔 병기, 아래).
- 각 tool에 `name`/`description`/`inputSchema`/`annotations` 필수. **annotations 5종 모두 지정** — 읽기전용이므로 `readOnlyHint=true`, `destructiveHint=false`, `idempotentHint=true`, `openWorldHint=true`, `title`.
- `description`은 영문 권장 + **모든 도구에 서비스명 정확히 `언제나가 - AI 일정 비서` 병기**(PlayMCP 심사 필수 — 2026-07 이 문구 누락으로 8도구 전건 반려. `(Eonjenaga)` 로마자 병기는 불필요, 안 붙임), **1,024자(문자 기준) 이내**. **description에 "언제 호출 / 언제 비호출"을 명시**해 호스트 LLM의 툴 선택을 유도.
- **OAuth 서버는 PlayMCP "정보 불러오기"가 tools/list를 자동 조회하지 않음** — 개발자가 listTools JSON을 수동 입력하며, 그 JSON은 **서버 실제 `tools/list` 응답과 일치해야 함(불일치=어뷰징)**. description을 코드에서 바꾸면 서버에서 JSON을 재추출해 재등록한다(익명 discovery 게이트로 tools/list가 공개 조회되므로 불일치가 즉시 드러남, ADR-031).
- **tool 응답은 정제(구조화/마크다운)로 최소화** — ODsay/KMA/카카오 raw JSON을 그대로 반환 금지(불필요 데이터가 답변 품질 저하), result 크기 최소화.
- **광고 노출 유도 금지.** (단, ODsay ToS상 "powered by ODsay" 표기 의무는 별도 — 응답/문서에 출처로 표기)

## 정체성 — 길찾기가 아니라 "일정 위 시간 최적화"
도착 역산은 한 조각이고, 핵심은 **하루 일정을 받아 이동·여유까지 끼워 시간을 짜주는 것**(AI 일정 매니저). 캘린더 읽기는 이벤트 소스 계층의 몫 — **이벤트 소스(익명 입력·호스트 캘린더MCP·서버 OAuth)와 최적화 엔진을 분리**(ADR-012). 현 구조 = **Stateless Departure Assistant**(무상태·읽기전용). 확장 목표 = **Calendar-backed Schedule Assistant** — **방향 B '등록 창구'**(ADR-027): kapi는 우리 앱이 만든 일정·구독분만 read 가능하고 사용자 본인 일정은 못 읽으므로(C2 라이브 반증), 자동 read 대신 **일반 일정까지 우리 API로 등록(`create_calendar_event`) → 우리 거라 read 가능 → 등록·정리·동선·알림이 한 흐름**으로 전환한다. manual(`events`)은 미등록 일정 보완. 읽기/쓰기 Protocol 분리 `CalendarSource`/`CalendarWriter`, 구현체 `KakaoTalkCalendarSource`(톡캘린더 REST — 우리 생성분 좌표 round-trip·write 라이브 검증). `plan_departure`는 legacy가 아니라 두 구조 공통의 **핵심 이동 계산 엔진** — `review_schedule`이 일정 사이 이동을 동일 코어로 계산한다(공통 레이어 `DeparturePlanner`, 목표). ADR-024/025/027.

## 도구 (현재 5개, 목표 7개 — 읽기 5 + 쓰기 2)
- `search_place(query)` — 장소/역명 → 좌표 후보 (모호성 해소, 단일특정은 ADR-009 4단계)
- `plan_departure(origin, destination, arrive_by, buffer_minutes?)` — **단일 약속**: 하나에 늦지 않으려면 언제 나가 → 출발시각 + 경로 대안·여유·날씨. **핵심·최빈 의도이자, `review_schedule` 구간 계산이 재사용하는 이동 계산 코어.**
- `get_weather(place, at_time)` — 특정 장소·시각 단기예보 (지평 밖이면 확인 불가)
- `review_schedule(events?, start_from?, buffer_minutes?)` — **하루(여러 일정)를 실행 가능한 계획으로**: 구간 이동 끼운 타임라인 + 출발추천. **읽기 전용 — 쓰기 실행 안 함**(ADR-025 ⓐ). 목표: calendar mode = 읽을 수 있는 이벤트(우리 등록분+구독분)와 manual `events`를 **병합**(제목+시작시각 완전중복만 제거·배타 아님, ADR-027 ⓓ — events 계약 동작 변경), 응답에 `TimelineItem[]` 추가(ADR-025 ⓕ, 기존 `display` 렌더러는 존속).
- `find_available_slot(place, duration_minutes, events?, buffer_minutes?)` — 기존 일정 사이 약속 가능 빈 시간대
- `events` 옵션: 없으면 `status=need_events`로 호스트가 채워 재호출(듀얼모드). v1.2: `suggest_meeting_place`.
- **(목표, 미구현) 쓰기 2도구 — 방향 B에서 핵심 경로(ADR-027)**: `create_calendar_event`(일반 user event 등록 — **등록 창구의 핵심 진입점**: 이 도구로 등록해야 이후 read/정리/동선/알림이 성립) / `sync_travel_blocks`(계산된 이동 일정만 멱등 upsert, `created_by:eonjenaga-mcp`·`type:travel_block` metadata). 둘 다 **사용자 명시 요청 후에만** 실행(ADR-025 ⓐ) — 기존 5개 읽기 tool은 그대로 읽기전용.

## 코드 맵 (app/)
- `engine/geo.py`(위경도→격자 LCC DFS)·`forecast.py`(base_time 선택·예보슬롯)·`buffer.py`(버퍼=base+배차대기, ADR-014)·`schedule.py`(역산·경로 큐레이션·후보순위)·`itinerary.py`(일정 체이닝·빈틈 — build_itinerary·find_slots) — 순수 로직, 외부 의존 0, 집중 테스트 대상.
- `services/kakao_client.py`(지오코딩)·`odsay_client.py`(경로+정류장검색)·`kma_client.py`(단기예보) — 외부 호출 격리(httpx). (목표: `CalendarSource`/`CalendarWriter` 구현체 `KakaoTalkCalendarSource` 추가 — 톡캘린더 UTC ISO timestamp를 이 경계에서 내부 규약으로 변환, ADR-024/025)
- `matching.py` — 장소명→좌표 단일특정(ADR-009: 타입필터→base名 exact→좌표 클러스터링→판정 + ADR-015: 수식어 붙은 공식 명칭 폴백 suffix 승격).
- `planner.py` `DeparturePlanner` — 이동 계산 공통 레이어(`plan_routes`·`leg_route`·`gap_travels`·`leg_option`), router·시계 주입. `plan_departure`·`review_schedule`·`find_available_slot`이 공유(ADR-025 ⓗ). MCP tool끼리 직접 호출 금지 — 공유 지점은 이 레이어.
- `service.py` `TripService` — 지오코딩→경로→날씨→역산/타임라인/빈틈 오케스트레이션(FastMCP 무의존, 지오코딩 메모이즈, 다구간 병렬). 이동 계산은 `DeparturePlanner`에 위임, **날씨 병렬·격리(`asyncio.gather` return_exceptions)는 여기 잔존**. `server.py` — FastMCP 글루(도구 5개, 목표 7개).
- `models.py` — Pydantic(PlaceRef·RouteOption·DeparturePlan·ScheduleEvent·Itinerary·SlotResult…), 전부 `disclaimer` 포함. 목표: `TimelineItem`(ADR-025 ⓕ)·UserStore 프로필 모델 추가.

## 개발 프로세스
- CRITICAL: **TDD** — 테스트 먼저 작성, 통과하는 구현. 외부 API는 httpx.MockTransport로 목킹, 역산·격자변환 순수 로직을 집중 테스트.
- 커밋 메시지는 conventional commits (feat:, fix:, docs:, refactor:)
- **git**: 피처 브랜치 워크플로우. `feat/...` 브랜치에 커밋·푸시 → 사용자가 GitHub에서 PR 머지. **main 직접 push 금지**.
- **스코프 통제**: 멈춰서 'go'를 받아야 할 때 = **설계 분기·되돌리기 어려운 작업·외부 키/배포가 걸린 단계.** 반대로 **성공 기준이 명확한 작업(TDD 엔진 등 — 테스트·린트 통과로 객관 검증)은 매 단계 멈추지 말고 의미 있는 체크포인트(예: 엔진 4종 완성)까지 자율로 이어간다.**
- **기록**: `docs/DEVLOG.md`(문제 해결 서사) · `docs/LEARNING.md`(단계 완료마다 개념 정리) · `docs/PROGRESS.md`(체크박스·다음 작업 갱신).




## 명령어
python -m venv .venv && source .venv/bin/activate   # 가상환경
pip install -e ".[dev]"                              # 의존성 설치
ruff check .                                         # 린트
pytest                                               # 테스트
python -m app.server                                 # MCP 서버 실행 (개발: stdio)
MCP_TRANSPORT=http python -m app.server              # MCP 서버 실행 (배포: HTTP)
set -a; source .env; set +a; <API 치는 명령>          # .env 수동 소싱(자동로드 없음)
HOST=0.0.0.0 PORT=8080 MCP_TRANSPORT=http python -m app.server  # 컨테이너 바인딩(PlayMCP in KC)
