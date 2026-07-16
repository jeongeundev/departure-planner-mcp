# ARCHITECTURE — 언제나가(Eonjenaga)

> ⚠️ **ADR-032/033/034(2026-07): 톡캘린더 사업자 요건으로 익명 읽기전용 8도구로 회귀·완결.** 아래의 Calendar-backed 확장·쓰기 2도구·OAuth AS·UserStore(Supabase)·`calendar_suggestion` 응답 필드 관련 서술은 **전부 폐기**됐다(역사 기록 — 최신은 `CLAUDE.md`·ADR-034 참조). 현 코드 = **익명 읽기전용 8도구**: `search_place`·`plan_departure`·`estimate_arrival`·`plan_last_departure`·`get_weather`·`review_schedule`·`find_available_slot`·`plan_route_schedule`. 서버는 캘린더를 읽지도 쓰지도 않는다.
>
> (이하 Calendar-backed 서술은 폐기된 역사 원문이다.)

## 구조 (5계층)
```
server.py (FastMCP 글루)             도구 8개 등록·annotations·transport 분기 (전부 읽기전용·익명)
  └─ DeparturePlanner (구현됨)       이동 계산 공통 레이어 app/planner.py — plan_departure·estimate_arrival·
       │                             plan_last_departure·review_schedule·find_available_slot·plan_route_schedule이
       │                             공유(MCP tool끼리 직접 호출 금지, ADR-025 ⓗ).
       │                             TripService가 router·시계를 주입해 위임(plan_routes·leg_route·
       │                             gap_travels·leg_option). 날씨 병렬·격리는 TripService에 잔존.
       ├─ services/*_client.py       외부 API 격리 (httpx, 재시도, 매핑)
       │    └─ CalendarSource / CalendarWriter (목표, ADR-025 ⓑ)
       │         읽기 Protocol: fetch_events(day) -> list[ScheduleEvent]
       │         쓰기 Protocol: create_event(...) / upsert_travel_blocks(day, blocks)
       │         구현체: ManualCalendarSource(CalendarSource만) /
       │                 KakaoTalkCalendarSource(CalendarSource + CalendarWriter, 톡캘린더 REST)
       │         UTC ISO timestamp → 내부 시간 규약(naive KST) 변환은 이 경계에서 수행(ADR-025 ⓖ)
       ├─ matching.py                장소명 단일특정 (순수)
       └─ engine/*.py                역산·격자·예보·버퍼 (순수, 외부 의존 0)
  └─ models.py                       Pydantic 응답(전부 disclaimer) + TimelineItem[] (목표, ADR-025 ⓕ)
  └─ OAuth AS (목표, ADR-026 γ)      우리 서버가 Authorization Server 겸임 — /.well-known/oauth-authorization-server
                                     · /authorize(RFC 8707 resource·PKCE 수신 → 카카오 로그인 redirect)
                                     · /kakao/callback(카카오=upstream IdP — code 교환·회원번호 획득·우리 auth code 발급)
                                     · /token(PKCE 검증 → JWT 발급, client 인증은 HTTP Basic+body 둘 다).
                                     MCP access token = JWT(aud=우리 MCP 서버, sub=카카오 회원번호)
  └─ UserStore (목표, ADR-025 ⓒ/026) 유일한 persistent state: ① 카카오 access/refresh 토큰(kapi 호출용,
                                     at-rest 암호화 필수 — 저장은 필수, ADR-026 ⓔ) ② 인가 단기 상태(state·auth code)
                                     ③ opt-in 프로필(home location·기본 buffer·선호 교통수단 — 명시 동의로만 저장)
```
- **핫패스 = 라이브 외부 API.** 독립 호출은 `asyncio.gather` 병렬, 콜별 timeout, 지오코딩 메모이즈로 SLA 방어.
- **계산 경로엔 store/sync 없음.** 경로·날씨·캘린더 일정 내용은 캐시 불가, 좌표만 인메모리 메모이즈. Persistent state는 **UserStore**(OAuth 토큰 + opt-in 프로필)에 한정된다 — 계산 자체는 계속 무상태(ADR-003 갱신·ADR-025 ⓒ).

## 확정 API/필드

### ODsay 대중교통 길찾기 (소요시간·경로) — 실응답 검증됨
- `GET https://api.odsay.com/v1/api/searchPubTransPathT`
- 필수: `SX`(출발 경도)·`SY`(출발 위도)·`EX`(도착 경도)·`EY`(도착 위도)·`apiKey`(`/` 포함 → 쿼리 인코딩 필수).
- 선택: `SearchPathType`(0=모두/1=지하철/2=버스), `OPT`(0=추천/1=타입별 정렬).
- 응답: `result.path[]`가 **다수 후보**(지하철만/버스만/혼합, `pathType` 1/2/3). 후보당 `info`: `totalTime`(분)·`busTransitCount`/`subwayTransitCount`·`payment`·`firstStartStation`/`lastEndStation`·`totalWalk`(도보 거리 m)·`totalIntervalTime`·`checkIntervalTimeOverYn`(배차 과다 플래그).
- `info.subPath[]`: leg별 `trafficType`(1=지하철/2=버스/3=도보)·`sectionTime`(분)·`intervalTime`(배차)·`lane`(지하철 노선 / 버스 `busNo`·`type`).
- ✅ **totalTime은 좌표 기준 access·환승·egress 도보를 모두 포함**(door-to-door). ⚠️ 단 `totalWalkTime`은 `-1`로 와 신뢰 불가 → **도보시간은 subPath의 trafficType=3 `sectionTime` 합산**으로 구한다.
- ⚠️ **시간 파라미터 없음** → 도착 역산 직접 계산, **미래 시간대 배차/막차/급행 미반영(평균값)**. 보완: 심야버스(번호 N·`lane.type`)·저빈도(`intervalTime`/`checkIntervalTimeOverYn`) 노선은 `arrive_by` 시간대와 대조해 후처리 제거·경고(ADR-008).
- 무경로 시 ODsay 고유 에러 봉투(`error`) → 빈 경로로 매핑. 정류장 검색 API(이름→좌표)도 제공(지오코딩 보강용).
- ToS: 상업적 OK, **"powered by ODsay" 표기 의무**. 무료 Basic(개인/5인이하).
- **막차 역산용(ADR-033, 2026-07-13 실호출 검증)**: `subwayPathSchedule`(2025-07 신규 — `SID`/`EID`/`MODE=4`(막차)/`DAY`(1평일·2토·3공휴일) → `info.departureTime` 첫 승차역 막차, 자정 넘김 "00:40:50", 구간별 실열차 시각. 환승 실시간표 반영 = 지하철 전 구간 막차 단일 콜) · `searchSubwaySchedule`(폴백 — `firstLastFlag`=2 막차, 행선지 미검증) · `busLaneDetail`(`busLastTime` 기점 기준 "24:05" 24시간+ 포맷 — 정류소별 통과 시각 없음 → 근사). searchPubTransPathT의 subPath `startID`/`endID`/`wayCode`/`lane.busID`가 막차 조회 체이닝의 입력(ID 네임스페이스 동일). 실시간 도착·버스 정류소별 막차·공휴일 판정은 v-next.

### 카카오 로컬 키워드 검색 (지오코딩 주력)
- 키워드/주소 → 좌표. `Authorization: KakaoAK {KAKAO_REST_KEY}` **헤더**(쿼리 아님).
- 응답 `documents[]`: `x`(경도)·`y`(위도)·`place_name`·`address_name`·`category_group_code`(역=SW8 등).

### 기상청 단기예보 (날씨)
- `getVilageFcst`(공공데이터포털 15084084). `serviceKey` 쿼리. `response.header.resultCode=='00'` 검증.
- 파라미터: `base_date`·`base_time`(발표 02/05/08/11/14/17/20/23시)·`nx`·`ny`(격자).
- 응답 `response.body.items.item[]`: `category`(POP=강수확률·PTY=강수형태·SKY=하늘·TMP=기온)·`fcstDate`·`fcstTime`·`fcstValue`.
- 예보 지평 ~3일. 밖이면 `weather=None`(확인 불가).

## 역산 알고리즘 (engine, 순수)
- **geo.py** `dfs_xy_conv(lat, lon) -> (nx, ny)`: KMA LCC DFS. 상수 `Re=6371.00877, grid=5.0, slat1=30.0, slat2=60.0, olon=126.0, olat=38.0, xo=43, yo=136`. 검증: 서울시청(37.5665,126.9780)→(60,127).
- **forecast.py** `base_date_time(now)`: 발표 슬롯 중 제공되는 가장 최근(발표 ~45분 지연 고려, 자정 경계). `pick_forecast(items, target_dt)`: target의 fcstDate/fcstTime에서 POP/PTY/SKY/TMP 추출, 없으면 None.
- **buffer.py** `compute_buffer(transfer_count, policy, *, transit_intervals?)`: `base(발권·승강장 등 현실오차, ~5분) + 배차대기(headway)` — 배차간격(ODsay `intervalTime`) 주면 **첫 승차=배차 전체·환승=절반·임계값10 미만 0·leg당 상한15**, 없으면 `base+환승가산` 폴백(ADR-014). odsay_client가 subPath `intervalTime`을 탑승 순서 `RouteInput.transit_intervals`로 파싱. **도보·날씨는 버퍼에 안 넣는다** — 도보는 ODsay totalTime에 이미 포함, 날씨는 안내만(ADR-007). 모든 버퍼 분(分)은 설명 가능해야 함.
- **schedule.py**:
  - `reverse_departure(arrive_by, total_time_min, buffer_total) = arrive_by − total_time_min − buffer_total`
  - `curate_routes(arrive_by, routes)`: ODsay 다중 후보를 **최소시간·최소환승·최소도보** 대표로 추리고(dedupe), `arrive_by` 시간대와 안 맞는 심야/저빈도 노선은 제거·플래그, 각 후보에 mode 라벨(ADR-008).
  - `rank_routes(now, arrive_by, routes)`: 후보별 추천출발 계산 → `feasible = 출발>=now`. 추천 = 실현가능 중 **출발이 가장 늦은**(=최소시간) 후보(동점 시 환승 적은 순). 과거 출발 feasible=false, 모두 불가면 recommended=None.

## 좌표·시간 규약 (버그 예방)
- **좌표**: `PlaceRef.x`=경도, `PlaceRef.y`=위도. ODsay(X=경도,Y=위도)는 그대로, 카카오(x=경도,y=위도)도 그대로, 기상청은 (lat,lon) 받으므로 변환 시 주의. **모든 swap은 클라이언트 경계 한 곳에서.**
- **시간**: KST(Asia/Seoul). `arrive_by`·`now` naive면 KST 간주. 자정 넘김 처리. 한국 DST 없음.

## 도구 I/O 요약 — 읽기전용 8도구
> 각 tool `description`엔 **"언제 호출 / 언제 비호출"**을 명시(LLM 툴 선택 유도). 최종 응답은 **정제된 구조/텍스트**로 — 외부 API(ODsay/KMA/카카오) raw JSON 그대로 반환 금지, result 크기 최소화. PlayMCP 권장 3~10개 범위 내(현재 8개). 아래 "쓰기(폐기)" 절과 스키마 상세는 `docs/API_REFERENCE.md` §4 참조.

### 읽기 (구현됨, 응답 확장은 목표)
- `search_place(query) -> PlaceResult{query, resolved?, candidates[], disclaimer}`
- `plan_departure(origin, destination, arrive_by, buffer_minutes?) -> DeparturePlan{origin?, destination?, arrive_by, recommended?, alternatives[], weather?, unresolved[], disclaimer}` — **단일 이동 계산 core**. legacy 아님: `review_schedule`·`find_available_slot`이 동일 계산 코어를 재사용(DeparturePlanner, 구현됨: app/planner.py).
  - `RouteOption{mode(subway|bus|mixed), total_time_min, walk_min, recommended_departure?, buffer_min, buffer_breakdown, transfer_count, payment?, first_station?, last_station?, feasible, note?(심야·저빈도 경고)}`
  - `WeatherInfo{fcst_time, precip_prob?, precip_type?, sky?, temp?, source}`
- `get_weather(place, at_time) -> WeatherResult{place?, candidates[], weather?, disclaimer}`
- `review_schedule(events?, start_from?, buffer_minutes?) -> Itinerary{items[], unresolved[], status(ok|need_events), message?, disclaimer}` — 메인 일정 비서 tool. **읽기 전용 — 분석·이동 후보 생성만, 쓰기 실행 안 함**(ADR-025 ⓐ). **calendar mode = 병합**(목표, 아래 Calendar integration + ADR-027 ⓓ): 읽을 수 있는 이벤트(우리 등록분+구독분)와 manual `events`를 **시간순 병합**(제목+시작시각 완전중복만 제거·배타 아님 — events 계약 동작 변경). 익명(무인증)은 events-only 그대로. location 없는 일정은 search_place 폴백 또는 되묻기.
- `find_available_slot(place, duration_minutes, events?, buffer_minutes?) -> SlotResult{place?, slots[AvailableSlot{start,end}], unresolved[], status, message?, disclaimer}` — review_schedule과 동일 이벤트 소스(익명 events).
- `estimate_arrival(origin, destination, depart_at?, buffer_minutes?) -> ArrivalPlan{recommended?, alternatives[], weather=null, status(ok|rate_limited), unresolved[], disclaimer}` — 정방향 도착(ADR-033). 날씨 자동 조회 안 함(ADR-034).
- `plan_last_departure(origin, destination, buffer_minutes?) -> LastDeparturePlan{resolution_status(resolved|unresolved|unsupported|no_route|unresolved_places|rate_limited), departure_status?, can_depart_now?, depart_deadline?(분 내림), route?, constraints[], bottleneck?, day_type?, disclaimer}` — 막차 역산(지하철 전용, 버스 포함=unsupported, ADR-033/034).
- `plan_route_schedule(visits, start_from?, end_place?, depart_at?, finish_by?, buffer_minutes?) -> RoutePlan{status, visit_order[], timeline[], total_travel_min?, feasible, rationale?, alternatives[RouteAlternative{visit_order,total_travel_min,equivalent}], depart_at?, display, disclaimer}` — 동선 추천(ADR-030), 콜 예산 ≤8·429 graceful.

### ~~쓰기 (폐기 — ADR-032/034)~~
> 🛑 아래 `create_calendar_event`·`sync_travel_blocks`는 톡캘린더 사업자 등록 요건으로 **구현되지 않고 폐기**됐다(역사 기록). 서버는 캘린더를 쓰지 않는다.
- `create_calendar_event(title, start, end?, place?, reminders?)` — 사용자가 명시 요청한 **일반 user event** 생성("내일 10시 신도림 미팅 등록해줘"). **필수 `title`·`start`**, `end` 미제공 시 **+1h 기본**. `place`는 **선택** 문자열 → 서버 지오코딩(스모크 4 경로) → `location{name·address·latitude·longitude}` 등록, 단일특정 실패 시 **name-only 등록 + 응답에 후보·안내**(② name-only round-trip 라이브 정상). 좌표는 tool 입력 아님. **기본 캘린더**에 쓴다(travel block metadata 없음). place 필수 아님(무장소 일정도 등록 창구가 수용 = 방향 B).
- `sync_travel_blocks(events?, start_from?, buffer_minutes?, date?)` — review_schedule이 계산한 **이동 일정(travel block)만** 처리. **전용 서브캘린더**(get-or-create — 이름 매칭 또는 UserStore 저장)에 넣어 `fetch_events` 되먹임을 calendar_id로 자연 제외(①). 멱등(④): 대상 일정 키(우리 등록분 `event_id` / manual `title+start`)+내용 비교 → 동일=skip, 다름=**delete+create(보장 경로, B-결정)**. update-in-place는 D6 실측 후 플래그(기본 off). reminders(`Integer[]`, 분단위 최대 2) 명시 설정. metadata `created_by:eonjenaga-mcp`·`type:travel_block`(태그는 calendar_id 보조). writable source(KakaoTalkCalendarSource) 전용.
- **User confirmation(ADR-025 ⓐ)**: 두 도구 모두 **사용자 명시 요청 후에만** 실행 — 서버 instructions·description으로 못박는다("일정 정리해줘" 단독 호출로는 캘린더 변경 없음).

### 이벤트 소스/엔진 분리 (구현됨: `events` 인자 / 목표: CalendarSource)
- **(구현됨, ADR-012)** `ScheduleEvent{title?, place?, start, end?}`는 호스트가 채움(익명 입력 또는 호스트 캘린더MCP가 `events` 인자로 전달). 순수 계산은 `engine/itinerary.py`(build_itinerary 체이닝·find_slots 빈틈, reverse_departure·compute_buffer 재사용). 다구간 지오코딩·경로는 service가 병렬 + 지오코딩 메모이즈. `events` 없으면 `status=need_events`.
- **(목표, ADR-024/025/027)** `CalendarSource`(읽기 포트)가 `events` 미제공 시 `need_events` 대신 톡캘린더에서 채운다 — 엔진·모델·기존 계약 불변, `events` 옵션은 익명 모드로 그대로 존속. ⚠️ **read 범위(C2 정정, ADR-027)**: kapi는 **우리 앱 생성분 + 구독 공개 캘린더만** read 허용(사용자 본인 일정은 `time`만 → read 불가) → 자동 read 폐기·**등록 창구화**(방향 B). `events` 있으면 배타가 아니라 **병합**(ADR-027 ⓓ). `CalendarWriter`(쓰기 포트)는 `KakaoTalkCalendarSource`만 구현(위 Protocol 분리 참고).

## Calendar integration (목표 아키텍처, ADR-024/025, 방향 B 피벗 ADR-027)

> ⚠️ **[2026-07-07] 방향 B '등록 창구'(ADR-027)**: C2 라이브 반증 — kapi는 **우리 앱 생성분 + 구독 공개 캘린더만** read 허용(사용자 본인 일정 `time`만 → read 불가, 문서+스태프 3중 확정). ⇒ 사용자 캘린더 자동 read 폐기, **일반 일정까지 `create_calendar_event`로 등록 → 우리 거라 read → 등록·정리·동선·알림 한 흐름.** write(아래 쓰기 절)가 **핵심 경로.** `review_schedule`은 읽을 수 있는 이벤트+manual `events`를 **병합**(ADR-027 ⓓ).

- **읽기/쓰기 Protocol 분리**: `CalendarSource`(읽기: `fetch_events(day) -> list[ScheduleEvent]`) / `CalendarWriter`(쓰기: `create_event(...)`·`upsert_travel_blocks(day, blocks)`) — 별도 Protocol 2개(기존 Geocoder/Router/WeatherSource 주입 패턴과 동일). `ManualCalendarSource`는 `CalendarSource`만, `KakaoTalkCalendarSource`는 둘 다 구현. talk_calendar는 **단일 스코프**(조회·생성·수정·삭제 포함) — 도구별 차이는 스코프가 아니라 수행 동작이다.
- **Event 분류**: **User event**(사용자가 만든 실제 일정 — 수정·삭제 대상 아님) vs **Travel block**(MCP가 만든 이동 일정 — `created_by:eonjenaga-mcp`·`type:travel_block` metadata, 재계산 가능, sync 대상). `fetch_events`는 **travel block을 기본 제외**하고 반환(되먹임 방지). ⚠️ **read 실측(C2)**: `fetch_events`가 실제로 읽는 것 = ① 우리 앱 생성분(travel block·`create_calendar_event` 등록분) ② 구독 공개 캘린더뿐 — 사용자 본인 등록 일정은 kapi가 `time`만 줘서 애초에 안 들어온다(ADR-027).
- **Fallback**: OAuth 없음 → manual mode 유지 또는 연결 요청 / talk_calendar 권한 없음 → 권한 요청(scope 승인은 진행 중인 외부 블로커) / location 없음 → search_place 폴백 → 실패 시 사용자 clarification.
- **인증(γ, ADR-026)**: 우리 서버가 OAuth AS 겸임, 카카오는 upstream IdP. 플로우 = PlayMCP → 우리 `/authorize`(RFC 8707 `resource`·PKCE) → 카카오 로그인 → `/kakao/callback`(code 교환·회원번호·카카오 토큰 획득 → 우리 auth code) → `/token`(PKCE 검증 → JWT: `aud`=우리 서버·`sub`=회원번호). 매 tool 호출: JWT 검증 → `sub`로 UserStore에서 카카오 토큰 조회(만료 시 refresh) → kapi 호출. PlayMCP 등록 폼 = 우리 endpoint(카카오 endpoint 아님), 카카오 콘솔 Redirect URI = 우리 `/kakao/callback`. 삭제 경로 = unlink 웹훅(`user_id`=회원번호).
- **UserStore**: 유일한 persistent state = ① 카카오 access/refresh 토큰(**저장 필수·at-rest 암호화 필수**, ADR-026 ⓔ — β "미저장 가능" 폐기) ② 인가 단기 상태(state·auth code — 인메모리 불용) ③ opt-in 프로필(home location·기본 buffer·선호 교통수단, PII 포함 → 명시 동의로만 저장, 조회·삭제 수단 제공). 백엔드 = Protocol + SQLite(aiosqlite, **개발용 adapter — 프로덕션 배포 금지**; 프로덕션은 DEPLOY gate의 KC 실측 후 확정, ADR-026 ⓕ). 프로필의 home location이 있으면 `start_from` 기본값, 없으면 매 요청 입력(ADR-021 넛지 불변).
- **응답 구조화 — TimelineItem**: `review_schedule`의 구조화 응답에 schedule item과 travel item을 시간순 병합한 `TimelineItem[]`을 추가한다. 파이프라인: `TimelineItem[] → itinerary_display(renderer) → LLM/user response` — **`itinerary_display`는 렌더러로 존속**(ADR-019/020/023 display 포맷은 supersede 안 됨), `TimelineItem[]`은 그 입력 데이터 모델로 추가된다.
- **시간대 변환**: 톡캘린더 UTC ISO timestamp → `KakaoTalkCalendarSource`(client 경계)에서 변환 → 기존 내부 시간 규약(naive KST, 아래 "좌표·시간 규약" 및 ADR-006)에 진입. **내부 규약 자체는 바뀌지 않는다** — 클라이언트 경계 변환 원칙을 톡캘린더 UTC에도 그대로 적용. tz-aware 내부 마이그레이션은 이번 범위 밖(`docs/PROGRESS.md` future consideration).
- **이동 계산 공통 레이어**: `plan_departure`·`review_schedule`·`find_available_slot`이 `DeparturePlanner`(구현됨, `app/planner.py` — 명명된 서비스 레이어)를 공유 — MCP tool끼리 서로 호출하지 않는다.
