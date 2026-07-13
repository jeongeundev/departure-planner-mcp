# API·도구 레퍼런스 (언제나가 / Eonjenaga)

> ⚠️ **ADR-032/033/034(2026-07): 익명 읽기전용 8도구.** 쓰기 2도구(create_calendar_event·sync_travel_blocks)·OAuth·캘린더 응답 필드는 전부 폐기됐다(최신은 `CLAUDE.md`·ADR-034). 현 도구 = **8개**: search_place·plan_departure·estimate_arrival·plan_last_departure·get_weather·review_schedule·find_available_slot·plan_route_schedule.

> **이 문서는 "작업할 때마다 헷갈리는 것"을 한 곳에 모은 참조표다.**
> ① 외부 API(카카오·ODsay·기상청)가 **실제로 뭘 돌려주는지** + **우리가 그중 뭘 쓰는지**,
> ② 우리 도구 8개의 **입력·출력 스펙**, ③ 코드/카테고리 **값 표**.
> 근거: `app/services/*_client.py`, `app/models.py`, `app/server.py`, `app/service.py`,
> `app/engine/*`, `app/matching.py`, `tests/fixtures/*.json`(실측 샘플). 코드가 바뀌면 여기도 갱신.

---

## 0. 한눈에 (좌표·시간·인증 공통 규약)

| 항목 | 규칙 | 근거 |
|---|---|---|
| **좌표 보관** | `PlaceRef.x = 경도(lon)`, `PlaceRef.y = 위도(lat)` | ADR-006 |
| **카카오** | `x=경도, y=위도` → **swap 없이** 그대로 매핑 | `kakao_client._to_place` |
| **ODsay** | `X=경도, Y=위도` → **swap 없이** 그대로 매핑 | `odsay_client` |
| **기상청** | 격자 변환만 **swap** 필요: `dfs_xy_conv(lat=y, lon=x)` | `service._safe_weather` |
| **시간** | 전부 **KST(Asia/Seoul)**. 내부 계산은 **naive=KST**. 입력 datetime은 `_as_naive_kst`로 정규화, JSON 출력만 `+09:00` 오프셋 부여 | `models.KstDateTime`, `service._as_naive_kst` |
| **인증 위치** | 카카오=**헤더** `Authorization: KakaoAK {키}` · ODsay=**쿼리** `apiKey` · 기상청=**쿼리** `serviceKey` | 각 client |
| **환경변수** | `KAKAO_REST_KEY` · `ODSAY_API_KEY` · `KMA_SERVICE_KEY` (필수) + `SEOUL_SUBWAY_KEY`(선택, 지하철 첫-leg 실시간 ADR-035) (`.env`, 자동로드 없음) | `server.create_service` |

재시도 공통(3종 동일): 4xx는 즉시 전파, **단 408·429·5xx·연결오류는 지수백오프 재시도**(`max_retries=3`, `backoff=0.5·2^n`).

---

## 1. 카카오 로컬 (지오코딩) — `kakao_client.py`

- Base: `https://dapi.kakao.com`
- 인증: 헤더 `Authorization: KakaoAK {REST_KEY}`
- ⚠️ 서버명·tool명엔 "kakao" 금지(PlayMCP). 내부 사용·로그 노출은 무방.

### 1-a. 키워드 검색 — `GET /v2/local/search/keyword.json`
- 파라미터: `query`(장소·역명), `size`(기본 15)
- 주력 지오코딩 경로. 역명은 **호선별로 쪼개져** 반환됨("신도림역 1호선"/"2호선").

**실제 응답(`documents[]` 한 건, fixture 실측):**
```json
{
  "place_name": "신도림역 1호선",
  "x": "126.891312500851",          // 경도(문자열!)
  "y": "37.508908482648",           // 위도(문자열!)
  "address_name": "서울 구로구 신도림동 460-26",
  "road_address_name": "서울 구로구 경인로 688",
  "category_group_code": "SW8",     // 지하철역
  "category_group_name": "지하철역",
  "category_name": "교통,수송 > 지하철,전철 > 수도권1호선",
  "id": "21160787", "phone": "1544-7788", "place_url": "http://place.map.kakao.com/...",
  "distance": ""
}
```
+ `meta`: `{ total_count, pageable_count, is_end, same_name }`

### 1-b. 주소 검색 — `GET /v2/local/search/address.json`
- 파라미터: `query`(도로명·지번 주소 문자열), `size`(기본 10)
- **폴백 전용**: 키워드로 특정·후보 둘 다 실패 시(정식 주소는 장소명이 아니라 이름 유사도 0). `service._match_place` 참조.

**실제 응답(`documents[]` 한 건, fixture 실측):**
```json
{
  "address_name": "서울 중구 세종대로 110",
  "address_type": "ROAD_ADDR",
  "x": "126.977918351844", "y": "37.566370776634",
  "road_address": { "building_name": "서울특별시청", "address_name": "서울 중구 세종대로 110", ... },
  "address": { "address_name": "서울 중구 태평로1가 31", "region_1depth_name": "서울", ... }
}
```

### 우리가 실제로 쓰는 필드 → `PlaceRef` 매핑

| PlaceRef | 키워드 응답 | 주소 응답 |
|---|---|---|
| `name` | `place_name` | `road_address.building_name` → `address_name` → `"주소"` |
| `x` | `float(x)` | `float(x)` |
| `y` | `float(y)` | `float(y)` |
| `address` | `road_address_name` → `address_name` | `address_name` |
| `category` | `category_group_code`(역=`SW8`) | `None`(주소엔 없음) |

> ⚠️ **x/y는 문자열로 온다** → `float()` 캐스팅 필수. 나머지 `id/phone/place_url/distance/category_name` 등은 **버린다**(응답 크기 최소화).

---

## 2. ODsay 대중교통 길찾기 — `odsay_client.py`

- Base: `https://api.odsay.com/v1/api`
- 인증: 쿼리 `apiKey`, 공통 쿼리 `lang=0`
- ⚠️ ToS: 응답 출처에 **"powered by ODsay"** 표기 의무 → `ROUTE_DISCLAIMER`에 포함.
- 동시호출 상한 `Semaphore(4)` — 무료 Basic rate 제한(429) 예방.

### 2-a. 경로 검색 — `searchPubTransPathT`
- 파라미터: `SX, SY`(출발 경도/위도), `EX, EY`(도착), `SearchPathType`(기본 0=전체)
- 응답: `result.path[]` = **다수 후보**(지하철만/버스만/혼합).

**후보 1개 구조(fixture 실측 — 신정→신도림):**
```json
{
  "pathType": 1,                    // 1=지하철 2=버스 3=혼합
  "info": {
    "totalTime": 19,                // 총 소요(분) ★
    "totalWalk": 84,                // 총 도보거리(m, 시간 아님)
    "payment": 1550,                // 요금(원) ★
    "busTransitCount": 0,           // 버스 탑승수 ★
    "subwayTransitCount": 2,        // 지하철 탑승수 ★
    "firstStartStation": "신정",     // ★
    "lastEndStation": "신도림",       // ★
    "totalStationCount": 6,
    "checkIntervalTimeOverYn": "N", // "Y"=배차 과다(저빈도) 플래그 ★
    "totalIntervalTime": 15, "checkIntervalTime": 100,
    "trafficDistance": 5700.0, "totalDistance": 5784.0, "mapObj": "..."
  },
  "subPath": [
    { "trafficType": 3, "distance": 67, "sectionTime": 1 },   // 도보 leg (시간=sectionTime)
    { "trafficType": 1, "sectionTime": 7, "stationCount": 4,  // 지하철 leg
      "lane": [{ "name": "수도권 5호선", "subwayCode": 5, "subwayCityCode": 1000 }],
      "intervalTime": 10,                                     // 배차간격(분) ★
      "startName": "신정", "endName": "영등포구청",              // ★
      "startX": 126.856177, "startY": 37.524988, "way": "영등포구청", "door": "2-3", ... },
    { "trafficType": 1, ... "lane": [{ "name": "수도권 2호선", ... }] }
  ]
}
```
버스 leg의 `lane[]` 원소는 `{ "busNo": "N51", "type": 11, "busID": ..., "busLocalBlID": ..., "busCityCode": ..., "busProviderCode": ... }` 형태. 한 leg에 **여러 대안 버스**가 들어올 수 있다.

### 2-b. 정류장 검색 — `searchStation`
- 파라미터: `stationName`
- 응답: `result.station[]`, `result.totalCount`. 지오코딩 보강용(현재 서비스 주 경로는 카카오).

**station 1개(fixture 실측):**
```json
{ "stationClass": 1,               // 1=지하철
  "stationName": "신도림역", "stationID": 80103,
  "x": 126.887795, "y": 37.508413, // 숫자(카카오와 달리 이미 float)
  "cityName": "서울", "gu": "구로구", "dong": "신도림동", "do": "서울특별시",
  "arsID": "17775", "businfo": [{ "busNo": "6018", "busClass": "5", ... }], ... }
```

### 에러 봉투 (HTTP 200이어도 실패일 수 있음!) ★★
ODsay는 200으로 `{"error": {...}}`를 준다. `error`는 **dict 또는 [dict]**, 키는 **`msg` 또는 `message`**(비일관).
- **음수 code**(`-8/-9/-98/-99`…=검색결과 없음·거리류) → **무경로**로 보고 `search_routes`는 `[]` 반환.
- **양수 code**(`3/4/500`…=요청·서버 오류) → `OdsayApiError` 예외 전파.

### 우리가 실제로 쓰는 필드 → `RouteInput` 매핑 (`_to_route`)

| RouteInput | 출처 | 비고 |
|---|---|---|
| `mode` | `pathType` 1→subway·2→bus·3→mixed | `RouteMode` |
| `total_time_min` | `info.totalTime` | |
| `walk_min` | `subPath` 중 `trafficType==3`의 `sectionTime` **합산** | totalWalk(거리)가 아님! |
| `transfer_count` | `busTransitCount + subwayTransitCount − 1`(최소 0) | 탑승수−1 |
| `payment` | `info.payment` | |
| `first_station`/`last_station` | `info.firstStartStation`/`lastEndStation` | |
| `night_only` | 어떤 버스 leg의 `lane`이 **전부** `busNo` **`N` 접두**면 True | `_is_night_only` |
| `low_frequency` | `info.checkIntervalTimeOverYn == "Y"` | |
| `transit_intervals` | 대중교통 leg(`trafficType` 1·2)의 `intervalTime` 튜플 | 배차대기 버퍼 근거. 없으면 0 |
| `path_summary` | leg들을 `"신정 -[수도권 2호선]- 신도림"`으로 이어붙임 | `_path_summary` |

> **핵심 함정**: `totalWalk`는 **거리(m)**, 도보 **시간**은 `subPath`의 `trafficType==3` `sectionTime` 합. / `intervalTime`은 **subPath 레벨**(lane 레벨은 항상 None). / 심야 판정은 `lane.type`이 아니라 **`busNo`의 `N` 접두**로 한다.

---

## 3. 기상청 단기예보 — `kma_client.py` (`getVilageFcst`)

- Base: `https://apis.data.go.kr/1360000/VilageFcstInfoService_2.0`
- 인증: 쿼리 `serviceKey`, 공통 `dataType=JSON`
- 파라미터: `base_date`(YYYYMMDD), `base_time`(HHMM), `nx, ny`(격자), `numOfRows`(기본 1000), `pageNo=1`

### 응답 봉투 & resultCode 분기 ★
```
response.header.resultCode:  "00"=정상  ·  "03"=NODATA(빈 결과, 지평 밖 등)  ·  그 외=KmaApiError
response.body.items.item[] = 예보 슬롯들
```
- `"03"` → `{}` 반환(정상 처리, 예외 아님). `"00"`/`None` → body 반환. 그 외 → 예외.

**item 1개(fixture 실측):**
```json
{ "category": "TMP", "fcstDate": "20260629", "fcstTime": "2100", "fcstValue": "26",
  "baseDate": "20260629", "baseTime": "2000", "nx": 60, "ny": 127 }
```
한 시각(fcstDate+fcstTime)에 대해 **카테고리별로 여러 item**이 온다(TMP·SKY·PTY·POP…).

### 카테고리 값 표 (우리가 쓰는 4종) ★

| category | 의미 | 값 | WeatherInfo 필드 |
|---|---|---|---|
| `POP` | 강수확률 | `%` (int) | `precip_prob` |
| `PTY` | 강수형태 | `0`없음 `1`비 `2`비/눈 `3`눈 `4`소나기 | `precip_type` |
| `SKY` | 하늘상태 | `1`맑음 `3`구름많음 `4`흐림 | `sky` |
| `TMP` | 기온 | `°C` (float) | `temp` |

### base_time 선택 규칙 (`engine/forecast.py`) ★
- 발표 정시: **02·05·08·11·14·17·20·23시** (`BASE_TIMES`)
- 발표 후 **+45분**(`AVAIL_DELAY_MIN`)부터 조회 가능 → `now−45분` 기준 가장 최근 발표 슬롯 선택.
- 02시 이전이면 **전날 23시** 발표로.
- 목표 슬롯 추출: `target_dt`를 **정시로 내림**(`HH00`)해 매칭. 없으면 `None`(지평 밖).
- `numOfRows`는 **1000**이어야 ~+72h 전체가 한 페이지에 담김(낮으면 첫 ~24h만 와서 오판).

### "특이 날씨" 판정 (`is_notable_weather`, plan_departure 전용) ★
아래 중 하나면 안내(아니면 `plan_departure`는 날씨 **생략** → `UNREMARKABLE`):
- `PTY` 1~4 (비/눈/소나기 등), 또는
- `POP ≥ 60`%, 또는
- `TMP ≥ 33`°C(폭염) 또는 `≤ −12`°C(한파).

> `get_weather`(날씨가 주문 자체)는 이 필터를 **안 걸고** 항상 값을 돌려준다.

---

## 4. 우리 도구 — 8개 (전부 읽기전용, `server.py` + `service.py`)

공통: **8도구 전부 읽기전용·무상태**(annotations `readOnlyHint=true, destructiveHint=false, idempotentHint=true, openWorldHint=true`). 익명 — 개인정보 미보유·인증 불필요, 캘린더를 읽지도 쓰지도 않는다(ADR-032/034). 모든 응답에 `disclaimer`(경로계열은 "powered by ODsay" 병기). 시각 입력은 KST. 경로계열 4도구(plan_departure·estimate_arrival·plan_last_departure·plan_route_schedule)는 ODsay 429 소진 시 예외 대신 `status`/`resolution_status="rate_limited"`로 응답한다(부분 결과 날조 금지, ADR-034).

### 4-1. `search_place(query: str) → PlaceResult`
장소·역명 → 좌표. **유일 특정일 때만** `resolved`, 아니면 `candidates`로 되묻기(임의 선택 금지).

```
PlaceResult { query, resolved: PlaceRef|null, candidates: PlaceRef[], disclaimer }
```
- `resolved`와 `candidates`는 **배타적**(하나만 채워짐). 둘 다 비면 결과 없음.
- 해소 로직은 §6 참조.

### 4-2. `plan_departure(origin, destination, arrive_by, buffer_minutes?) → DeparturePlan` ★핵심
도착 역산 = **출발 = 도착 − 이동 − 버퍼**. 경로 큐레이션 + 대안 + 날씨 안내.

```
DeparturePlan {
  arrive_by,
  origin: PlaceRef|null, destination: PlaceRef|null,
  recommended: RouteOption|null,     // 실현가능 중 최소시간(=가장 늦게 출발)
  alternatives: RouteOption[],       // 큐레이션 대표들(최소환승/최소도보 등)
  weather: WeatherInfo|null,         // 도착지·도착시각, 특이할 때만
  weather_status: WeatherStatus|null,
  briefing: string|null,             // 추천 있을 때만 채우는 비서 한 문장
  status: "ok"|"rate_limited",       // 429 소진 시 rate_limited(ADR-034)
  unresolved: string[],              // 좌표 특정 못 한 query
  disclaimer
}
```
- **입력**: `arrive_by`(KST datetime), `buffer_minutes?`(주면 base 마진 override).
- **unresolved 있으면** 경로 계산을 건너뛰고 그 목록만 채워 반환(되묻기).
- 경로=핵심(실패 시 예외 전파, 단 429는 `status=rate_limited`로 graceful), 날씨=best-effort(실패해도 경로는 살아있고 `weather_status=UNAVAILABLE`).

### 4-3. `get_weather(place, at_time) → WeatherResult`
```
WeatherResult { place: PlaceRef|null, candidates: PlaceRef[], weather: WeatherInfo|null, weather_status, disclaimer }
```
- 장소 특정 실패 → `candidates`(되묻기), 조회 안 함.
- 지평 밖 → `weather=null, weather_status=out_of_horizon`(날조 금지).
- `at_time` KST. 특이 필터 **없음**(항상 값 반환).

### 4-4. `review_schedule(events?, start_from?, buffer_minutes?) → Itinerary`
하루 여러 일정 → 이동 구간 끼운 타임라인.
```
Itinerary { items: ItineraryItem[], unresolved: string[], status: "ok"|"need_events", message, disclaimer }
```
- **`events` 없으면** `status="need_events"` + `message`로 호스트가 채워 재호출(듀얼모드).
- events는 `start` 기준 정렬. 각 item에 직전 위치→현재 이동(`leg`)·추천 출발(`depart_from_prev_at`)·충돌/과거 경고(`note`).
- `start_from`(예: 집)은 첫 구간의 출발지.

### 4-5. `find_available_slot(place, duration_minutes, events?, buffer_minutes?) → SlotResult`
기존 일정 사이 빈 시간대(새 장소에 머물 수 있는 창).
```
SlotResult { place: PlaceRef|null, slots: AvailableSlot[], unresolved: string[], status, message, disclaimer }
```
- `events` 없으면 `need_events`. `duration_minutes ≤ 0`이면 외부호출 없이 `message`로 컷.
- 인접 일정 쌍마다 (직전→새장소, 새장소→다음) 이동을 역산해 가능한 창 계산.
- 같은 좌표면 이동 0분(`_STAY`)으로 단락(경로탐색 빈결과로 슬롯 증발 방지).
- 종료시각 없는 일정·장소 없는 일정이 있으면 `message`로 사유 안내(조용한 빈 배열 금지).

**재현 예시** (엔진 산식 검증 — 각 구간 이동 19분·버퍼 8분, `test_find_slot_between_events` 재현):
```jsonc
// Request
{ "place": "신림역", "duration_minutes": 60, "events": [
    { "title": "강남", "place": "강남역", "start": "2026-06-30T11:00", "end": "2026-06-30T11:30" },
    { "title": "판교", "place": "판교역", "start": "2026-06-30T17:00" } ] }
// Response (요지)
{ "place": {"name":"신림역", ...},
  "slots": [ { "start": "2026-06-30T11:57", "end": "2026-06-30T16:33" } ],
  "status": "ok", "briefing": "…비어 있어요…", "disclaimer": "…" }
```
- `start = 이전 일정 종료(11:30) + 강남→신림 이동 19 + 버퍼 8 = 11:57`.
- `end = 다음 일정 시작(17:00) − 신림→판교 이동 19 − 버퍼 8 = 16:33`. 창(11:57~16:33=276분) ≥ `duration_minutes`(60)이라 슬롯 성립.

### 4-6. `estimate_arrival(origin, destination, depart_at?, buffer_minutes?) → ArrivalPlan`
**정방향** — "지금(또는 `depart_at`) 나가면 몇 시 도착?"(역산의 반대, ADR-033). 최조 도착 경로 + 대안.
```
ArrivalPlan {
  depart_at,                         // depart_at 미지정이면 now(KST)
  origin: PlaceRef|null, destination: PlaceRef|null,
  recommended: RouteOption|null,     // 가장 이르게 도착하는 경로(estimated_arrival 채움)
  alternatives: RouteOption[],
  weather: null, weather_status: null,  // 항상 null — 자동 날씨 미조회, get_weather에 위임(ADR-034)
  briefing: string|null,
  status: "ok"|"rate_limited",
  unresolved: string[], disclaimer
}
```
- `estimated_arrival = depart_at + 버퍼 + 이동`. 표현은 **가산식**(`"…출발 + 이동 N분 + 예상 대기·접근 M분 = …도착"`, ADR-034 ⓕ).
- 날씨는 조회하지 않는다(정방향은 도착 확정 후 순차 조회라 p99 리스크 → `get_weather` 별도 호출).

### 4-7. `plan_last_departure(origin, destination, buffer_minutes?) → LastDeparturePlan`
**막차 역산(지하철 전용)** — "막차 안 끊기고 가려면 언제까지 출발?" `min_i(구간 막차 − 누적) − 버퍼`(가장 빡빡한 구간이 병목, ADR-033/034).
```
LastDeparturePlan {
  resolution_status: "resolved"|"unresolved"|"unsupported"|"no_route"|"unresolved_places"|"rate_limited",
  departure_status: "available"|"already_missed"|null,   // 시한 있을 때만
  can_depart_now: bool|null,                             // 시한 미확정이면 null
  origin, destination,
  depart_deadline: datetime|null,    // 최종 출발 시한(분 내림, 미해소면 null)
  route: RouteOption|null,
  constraints: LegConstraintInfo[],  // 구간별 막차·누적·병목
  bottleneck: string|null,           // 가장 빡빡한 구간 라벨
  buffer_min, buffer_breakdown, day_type: "weekday"|"saturday"|"sunday"|null,
  briefing, message, unresolved, candidates, disclaimer
}
```
- **두 축 분리(ADR-034 ⓑ)**: `resolution_status`=계산이 해소됐나, `departure_status`/`can_depart_now`=지금 나가도 타나. 예: 시한이 이미 지났으면 `{resolution_status:"resolved", departure_status:"already_missed", can_depart_now:false}`.
- **버스 포함 경로 = `unsupported`**(정류소별 버스 막차 데이터 없음 → 시한 단정 안 함, 조기 반환). **`resolved`는 지하철 전용·subwayPathSchedule 단일 콜 성공 시에만.** 단일 콜 실패 → `unresolved`(deadline null).
- 노출 시각은 **분 내림**(반올림 금지 — 늦게 보내면 막차를 놓친다). 버퍼는 base만(막차는 "그 차를 타야" 해 배차대기 무의미).

### 4-8. `plan_route_schedule(visits, start_from?, end_place?, depart_at?, finish_by?, buffer_minutes?) → RoutePlan`
여러 장소의 **저이동 방문 순서**(동선) + 타임라인(read-only, ADR-030). 방문 2~6곳.
```
RoutePlan {
  status: "ok"|"need_places"|"too_many_places"|"unresolved"|"rate_limited",
  visit_order: string[], timeline: TimelineItem[],
  total_travel_min: int|null, feasible: bool,
  rationale: string|null,            // 동률이면 우열 대신 "…모두 N분으로 동일…"(ADR-034 ⓖ)
  alternatives: RouteAlternative[],  // 각 { visit_order, total_travel_min, equivalent }
  depart_at: datetime|null,          // depart_at/finish_by 없으면 절대 시각 미노출
  message, briefing, display, disclaimer
}
```
- 2단계 하이브리드: 하버사인 top-K 순서 후보 → 유향 간선 합집합만 ODsay 실측(콜 예산 ≤8) → 재평가·전방 체이닝.
- **동률(ADR-034 ⓖ)**: 추천과 총 이동이 같은 대안은 `equivalent=true`, `rationale`은 동률 문구(근거 없는 우열 금지).

---

## 5. 응답 모델 필드 사전 (`models.py`)

### `PlaceRef` — 좌표로 특정된 장소
| 필드 | 타입 | 의미 |
|---|---|---|
| `name` | str | 장소명 |
| `x` / `y` | float | **경도 / 위도** |
| `address` | str? | 도로명·지번 |
| `category` | str? | 카카오 category_group_code(역=`SW8`) |

### `RouteOption` — 경로 후보 1개 + 역산
| 필드 | 타입 | 의미 |
|---|---|---|
| `mode` | enum | `subway`/`bus`/`mixed` |
| `total_time_min` | int | 총 소요(분) |
| `walk_min` | int | 도보(분) |
| `transfer_count` | int | 환승 횟수 |
| `recommended_departure` | datetime? | 추천 출발시각(KST) |
| `buffer_min` | int | 버퍼 총합(분) |
| `buffer_breakdown` | dict | `{base, headway?, transfer?}` 분해 |
| `payment` | int? | 요금(원) |
| `first_station`/`last_station` | str? | 승·하차역 |
| `path_summary` | str? | `"신정 -[수도권 2호선]- 신도림"` |
| `labels` | str[] | `fastest`/`fewest_transfers`/`least_walking` |
| `timing_summary` | str? | `"21:00 도착 - 이동 19분 - 여유 5분 = 20:36 출발"` |
| `feasible` | bool | 출발 ≥ 현재인가 |
| `note` | str? | 과거·심야·저빈도·배차 경고 |
| `first_leg_realtime` | `FirstLegRealtime`? | 첫 지하철 leg 실시간 다음 열차(서울·임박 시만, ADR-035). 없으면 배차평균(degrade) |

### `FirstLegRealtime` — 첫 승차 지하철 실시간(ADR-035, estimate_arrival·plan_departure 임박)
| 필드 | 타입 | 의미 |
|---|---|---|
| `boarding` / `line` | str | 승차역 / 노선 라벨 |
| `toward` | str? | 우리 방향 방면역(방향 매칭 키) |
| `next_wait_minutes` | int? | 다음 열차까지(분, 올림) |
| `next_message` | str? | 실시간 표시 메시지(`arvlMsg2`, 예 "전역 도착") |
| `following_wait_minutes` | int? | 그다음 열차까지(놓쳤을 때 추가 대기) |
| `data_time` | str? | 데이터 생성 시각(`recptnDt`, 실시간 시각 보존) |
| `guidance` | str? | 출발 타이밍 조언 문구(원시 나열 아님) |
> ⚠️ **실시간이라 호출마다 달라진다**(`data_time`에 기준 시각 보존). `estimated_arrival`(시간표)와 별개 오버레이 — 첫 leg만 실시간, 나머지는 배차평균.

### `WeatherInfo` — 예보 한 슬롯 (안내용, 가산 아님)
| 필드 | 타입 | 의미 |
|---|---|---|
| `fcst_time` | str | `"YYYYMMDD HHMM"` |
| `precip_prob` | int? | POP % |
| `precip_type` | int? | PTY 0없음·1비·2비눈·3눈·4소나기 |
| `sky` | int? | SKY 1맑음·3구름많음·4흐림 |
| `temp` | float? | TMP °C |
| `source` | str | `"기상청 단기예보"` |

### `WeatherStatus` — weather=null일 때 **왜** 없는지 ★
| 값 | 의미 | 호스트 행동 |
|---|---|---|
| `available` | 슬롯 있음(weather 값 존재) | 안내 |
| `out_of_horizon` | 예보 지평 밖·슬롯 없음(확실히 없음) | "예보 없음" 안내 |
| `unavailable` | 일시 조회 실패(timeout·API오류·예산초과) | **재시도 가능** |
| `unremarkable` | 조회됐으나 특이사항 없어 생략(plan_departure 한정) | 언급 생략 |
> `weather_status` 자체가 `null`인 경우 = 장소 미특정이라 **조회를 아예 안 함**.

### `ArrivalPlan` / `LastDeparturePlan` / `RoutePlan`
§4-6·4-7·4-8의 응답 스키마 참조. 모두 `disclaimer` 포함(막차는 `LAST_TRAIN_DISCLAIMER` — 지하철 전용·공휴일 미반영 상시 고지).

### `LegConstraintInfo` — 막차 역산 구간별 내역
`{ leg_label, boarding_point?, last_time?(분 내림), cumulative_min, latest_departure?(분 내림), slack_min?, source?, is_bottleneck }` — **환승역별 막차를 낱개로** 표면화(예 "여의도 5호선 막차 00:28"). `slack_min` = 직전 구간 도착→이 열차까지 환승 여유(분); **최소인 구간이 병목**(약한 고리, ADR-035). subwayPathSchedule 응답의 구간별 시각을 추가 콜 없이 파싱.

### `RouteAlternative` — plan_route_schedule 대안 순서
`{ visit_order: string[], total_travel_min: int|null, equivalent: bool }` — `equivalent=true`면 추천과 총 이동이 같은 동률(ADR-034 ⓖ).

### `ScheduleEvent` — 입력(호스트가 대화·자기 캘린더 도구에서 채움)
`{ title?, place?(역명/주소 문자열), start(필수), end? }` — 전부 KST. 서버는 캘린더를 읽지도 쓰지도 않는다 — 일정은 ⓐ사용자의 말 ⓑ호스트 자신의 캘린더 도구가 `events` 인자로 넘긴다(ADR-012/032).

### `ItineraryItem`
`{ title?, place: PlaceRef?, arrive_by, depart_from_prev_at?, leg: RouteOption?, feasible, note? }`

### `AvailableSlot`
`{ start, end }` — 새 장소에 머물 수 있는 시간창.

### `TimelineItem` — review_schedule·plan_route_schedule 구조화 응답
`{ kind: "travel"|"schedule", start, end?, title?, origin: PlaceRef?, place: PlaceRef?, leg: RouteOption? }` — schedule item과 travel item을 시간순 병합한 구조화 배열(ADR-025 ⓕ). LLM이 문자열 파싱 없이 직접 렌더링할 수 있다.

### 상수
- `DISCLAIMER` = "시간표 기반 참고치이며 실시간 교통·연착·막차에 따라 다를 수 있으니 여유를 두세요."
- `ROUTE_DISCLAIMER` = `DISCLAIMER` + " 경로 정보 powered by ODsay."
- `LAST_TRAIN_DISCLAIMER` = "막차 시각은 시간표 기반이며 공휴일은 반영되지 않습니다(평일·토·일 기준). 지하철 전용 경로만 지원하며, 버스가 포함된 경로는 막차 시한을 제공하지 않습니다. 경로 정보 powered by ODsay."

---

## 6. 로직 규칙 요약 (헷갈리기 쉬운 계산들)

### 버퍼 (`engine/buffer.py`) — `BufferPolicy` 기본값
| 파라미터 | 기본 | 의미 |
|---|---|---|
| `base_min` | **5** | 발권·승강장 등 배차 무관 현실 오차 (`buffer_minutes`로 override) |
| `per_transfer_min` | **3** | 배차정보 없을 때(폴백) 환승당 가산 |
| `headway_threshold_min` | **10** | 이 미만 배차는 base가 흡수 → 0 |
| `headway_cap_min` | **15** | leg당 배차대기 상한(초과분은 버퍼 아닌 note) |

**배차대기(headway) 계산**: `transit_intervals`가 있으면 → 첫 승차=배차 **전체**, 환승 연결=**절반**, 임계값(10) 미만 또는 미상(0)은 0, leg당 상한 15. → `buffer = base + headway`.
**폴백**(배차정보 없음, itinerary 빈틈 등): `buffer = base + per_transfer × 환승수`.
> 도보는 ODsay `totalTime`에 이미 포함, **날씨는 버퍼에 가산 안 함**(안내만, ADR-007).

### 역산 & 추천 (`engine/schedule.py`)
- `recommended_departure = arrive_by − total_time_min − buffer`
- **큐레이션**: 심야 노선(주간 도착인데 night_only) 제거 후 `fastest`·`fewest_transfers`·`least_walking` 대표 선정(한 경로가 여러 라벨 겸할 수 있음, dedup).
- **추천**: 실현가능(`departure ≥ now`)한 것 중 **가장 늦게 출발**(=최소시간), 동점이면 환승 적은 순.

### 장소 해소 4단계 (`matching.py`, ADR-009) ★
1. **타입 필터**: query가 "역"으로 끝나고 SW8 후보 있으면 SW8만.
2. **base名 exact**: `"{역명} {노선}"`에서 노선 떼어 query와 정확일치.
3. **좌표 클러스터링**: 같은 base名을 반경 **1km**로 묶음(동일역 호선분산 ~450m < 1km << 동명역 30km+).
4. **판정**: 군집 1개 → `resolved`, 2개↑ → `candidates`로 되묻기.
- 폴백: 공식 명칭이 수식어를 **앞에** 붙여 exact 실패 시(suffix 매치, `"양천도서관"→"서울특별시교육청양천도서관"`) 최상위가 suffix이고 점수>0 후보가 전부 한 군집이면 단일특정(ADR-015).
- 스코어: exact(1.0) > **suffix(0.9)** > prefix(0.8) > substring(0.6) > none. 되묻기 후보 최대 **5개**.

### 날씨 호출 예산 (`service.py`, 핫패스 보호)
- `plan_departure` 내 날씨(best-effort): 전체예산 `2.5s`(`asyncio.wait_for`), 재시도 1회, 콜별 timeout read `1.8`/connect `1.5`, 특이날씨만(`notable_only`).
- `get_weather`(단독): 강등 금지 → timeout read `4.0`/connect `1.0`, 재시도 유지.
- 지오코딩은 `query→MatchResult` **프로세스 메모이즈**(무상태 위배 아님 — 좌표는 안정).
