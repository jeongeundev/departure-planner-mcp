# ARCHITECTURE — 언제나가(Eonjenaga)

## 구조 (4계층, 약손 미러링)
```
server.py (FastMCP 글루)        도구 5개 등록·annotations·transport 분기
  └─ service.py (TripService)   오케스트레이션: 지오코딩→경로→날씨→역산 (FastMCP 무의존)
       ├─ services/*_client.py  외부 API 격리 (httpx, 재시도, 매핑)
       ├─ matching.py           장소명 단일특정 (순수)
       └─ engine/*.py           역산·격자·예보·버퍼 (순수, 외부 의존 0)
  └─ models.py                  Pydantic 응답(전부 disclaimer)
```
- **핫패스 = 라이브 외부 API** (약손은 로컬 SQLite였음 — ADR-003). 독립 호출은 `asyncio.gather` 병렬, 콜별 timeout, 지오코딩 메모이즈로 SLA 방어.
- **store/sync 없음.** 경로·날씨는 캐시 불가, 좌표만 인메모리 메모이즈.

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
- (v1.1) `subwayPathSchedule`·`searchSubwaySchedule` = 시간표 기반 지하철 → 막차·배차·특정 시각 열차 반영한 **시간 인지 역산**. 버스 막차 전용 API는 없음(공공데이터 보충).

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

## 도구 I/O 요약
> 각 tool `description`엔 **"언제 호출 / 언제 비호출"**을 명시(LLM 툴 선택 유도). 최종 응답은 **정제된 구조/텍스트**로 — 외부 API(ODsay/KMA/카카오) raw JSON 그대로 반환 금지, result 크기 최소화.
- `search_place(query) -> PlaceResult{query, resolved?, candidates[], disclaimer}`
- `plan_departure(origin, destination, arrive_by, buffer_minutes?) -> DeparturePlan{origin?, destination?, arrive_by, recommended?, alternatives[], weather?, unresolved[], disclaimer}`
  - `RouteOption{mode(subway|bus|mixed), total_time_min, walk_min, recommended_departure?, buffer_min, buffer_breakdown, transfer_count, payment?, first_station?, last_station?, feasible, note?(심야·저빈도 경고)}`
  - `WeatherInfo{fcst_time, precip_prob?, precip_type?, sky?, temp?, source}`
- `get_weather(place, at_time) -> WeatherResult{place?, candidates[], weather?, disclaimer}`
- `review_schedule(events?, start_from?, buffer_minutes?) -> Itinerary{items[], unresolved[], status(ok|need_events), message?, disclaimer}` — 일정 매니저(이동 끼운 타임라인). `ItineraryItem{title?, place?, arrive_by, depart_from_prev_at?, leg(RouteOption)?, feasible, note?}`
- `find_available_slot(place, duration_minutes, events?, buffer_minutes?) -> SlotResult{place?, slots[AvailableSlot{start,end}], unresolved[], status, message?, disclaimer}`
- **이벤트 소스/엔진 분리(ADR-012)**: `ScheduleEvent{title?, place?, start, end?}`는 호스트가 채움(익명/캘린더MCP/서버 OAuth). 순수 계산은 `engine/itinerary.py`(build_itinerary 체이닝·find_slots 빈틈, reverse_departure·compute_buffer 재사용). 다구간 지오코딩·경로는 service가 병렬 + 지오코딩 메모이즈.
- **Calendar-backed 확장(ADR-024, 설계 예고)**: `CalendarSource`(포트)가 `events` 미제공 시 `need_events` 대신 캘린더에서 채움 — 엔진·모델·응답 불변. `services/`에 `CalendarClient` 인터페이스 + 1차 구현체 `KakaoTalkCalendarClient`(톡캘린더 REST, scope 권한 신청 필요; 파일명은 구현 시 `kakao_client.py` 관례 준용).
  - `plan_departure`는 이 구조에서도 **핵심 이동 계산 엔진** — `review_schedule`이 CalendarSource가 공급한 일정 사이 구간을 동일 계산 코어(`_leg_route`의 `curate_routes`, `build_itinerary`의 `reverse_departure`·`compute_buffer`)로 산출.
  - 상태는 OAuth 토큰 스토어에 국한(무상태 해제 지점) — 기존 5개 tool 계약·`events` 옵션(익명 모드) 불변.
  - 쓰기(티어 2)는 별도 tool로 "출발" 이벤트 등록·알림(우리가 쓴 이벤트 태깅으로 되먹임 방지, 사용자 트리거·동의). 구현 상세는 착수 시.

## 약손 재활용 (템플릿 원본, 절대경로)
- `/Users/kje/00_Workspace/01_Coding/kakao_mcp/app/services/mfds_client.py` → 신규 클라이언트 `_get`(쿼리·결과코드·지수백오프 재시도)·응답 매핑 패턴
- `.../app/service.py` → `TripService` 오케스트레이션·Protocol 주입·unresolved 규율
- `.../app/server.py` → FastMCP 글루·annotations 5종·MCP_TRANSPORT 분기·"kakao" 부재 테스트
- `.../app/matching.py` → 장소 단일특정(정규화 exact 유일) 거의 그대로
- `.../Dockerfile` → 키 ARG 굽기(단 **DB COPY·yakson.db 제거**). 배포 폴백: Docker 빌드가 막히면 **KC에 Git 소스 직접 등록**도 가능.
- `.../tests/` → httpx.MockTransport 목킹 + 실응답 픽스처 + 가짜 client(Protocol) 패턴
