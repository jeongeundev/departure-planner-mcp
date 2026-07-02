# DEVLOG — 문제 해결 서사

> 문제를 만나고 원인을 규명하고 해결한 과정을 시간순으로 남긴다.
> 결정의 "왜"는 `ADR.md`, 진행 체크박스는 `PROGRESS.md`, 개념 정리는 `LEARNING.md`.

---

## 2026-07-01 — PlayMCP 임시 등록본 라이브 테스트 (Claude Code 연결, 도구 5종)

임시 등록한 MCP 서버를 Claude Code에 연결해, 도구별로 5개 이상 케이스를 실호출하며
오류를 케이스별로 점검했다(총 40+ 호출, 실 API·실 좌표). 발견 사항을 심각도순으로 기록한다.

### 발견 1 — [높음] 동시성 부하 시 핫패스 날씨가 산발적으로 `null` (ADR-011 강등의 발현)

**증상.** `plan_departure`를 여러 개 동시에 호출하면, 예보 지평 내(내일 아침 등)인데도
일부 응답의 `weather`가 `null`이 된다.
- 6개 동시 배치: 2개 `null`(강남→서울역 7/2 09:00, 홍대→강남 7/2 01:00)
- 8개 동시 배치(서로 다른 경로): 1개 `null`(신촌→건대입구 7/2 13:00)
- 단독·4개 동시: 항상 값 반환
- 동일 좌표·시각을 `get_weather`로 단독 4회 호출 → 4회 모두 완전히 동일(결정적).

**원인.** ADR-011대로 핫패스 날씨는 재시도 0회 + `connect 1.0s/read 1.8s` +
`asyncio.wait_for(2.0s)` 예산으로 묶여 있고, 초과 시 즉시 `weather=None` 강등한다
(`service.py:65-67`, `_safe_weather`의 `except (KmaApiError, httpx.HTTPError, TimeoutError)`).
부하/지연 스파이크가 이 예산을 넘으면 재시도 없이 바로 `None`. 즉 **버그가 아니라
설계된 트레이드오프(SLA p99 3s 보호)의 발현**이다. 다만 부하 하 실패율(6개중 2개, 8개중 1개)이
기대보다 높아, `connect 1.0s`가 동시 cold connection에는 짧을 가능성 → 실측 필요.

**부수 문제(더 중요).** `_safe_weather`는 "일시적 조회 실패(timeout/에러)"와
"예보 지평 밖·슬롯 없음(정상 None)"을 **둘 다 `None`으로 반환해 구분할 수 없다.**
호스트 LLM·사용자는 "왜 날씨가 없지?"의 답을 알 수 없다. → **ADR-010/011이 이미
"v1.1에서 사유 구분 검토"로 남겨둔 known limitation.** 이번 테스트로 재현·정량화됨.

**해결(ADR-013).** 둘 다 착수: ⓐ `weather_status`(`available`/`out_of_horizon`/`unavailable`)를
`DeparturePlan`·`WeatherResult`에 노출해 "일시 실패"와 "지평 밖"을 응답상 구분(`_safe_weather`가
튜플 반환). ⓑ 핫패스 예산 재조정: `connect 1.0→1.5s`, `budget 2.0→2.5s`(재시도는 0 유지).
필드 추가라 하위호환. 예산 상향은 실측 없어 보수적 — KC 실측 후 재튜닝(파라미터화됨).
TDD 신규/보강 테스트 통과(108 passed). **주의: PlayMCP outputSchema가 바뀌므로 재등록/재검증 필요.**

### 발견 2 — [중간] 주소 문자열 지오코딩 실패 → 주소 검색 폴백으로 해결

`search_place("서울특별시 중구 세종대로 110")` → `resolved=null, candidates=[]`(빈 결과).
캘린더 `location`은 주소인 경우가 흔해, `plan_departure`/`review_schedule`의 place에
주소가 들어오면 `unresolved`가 된다.

**원인(정정).** 처음엔 "키워드 검색이 주소를 못 찾음"으로 봤으나, 실호출로 확인하니
카카오 키워드 검색은 **44개를 반환**하고 첫 결과가 정확히 "서울특별시청"이었다. 진짜 원인은
**`matching`이 주소 문자열 query와 결과 이름의 유사도를 0으로 계산해 44개를 전부 탈락**시킨 것
(`_ranked_candidates`는 score>0만 반환 — 주소엔 장소명 유사도가 안 잡힘).

**해결.** 카카오 **주소 검색 API**(`/v2/local/search/address.json`)로 폴백. 키워드로 특정도
후보도 못 얻었을 때만(`service._match_place`) 주소 검색을 호출해 좌표를 특정한다 —
matching 스코어링을 우회(주소는 좌표 특정이 목적). 1건이면 confident, 여러 건이면 candidates,
없으면 unresolved 유지("근거 없으면 단정 안 함"). 실 API end-to-end 확인:
주소→서울특별시청·"테헤란로 231"→센터필드로 해소, 역명은 키워드로 특정(폴백 미호출). 115 passed.

### 발견 3 — [낮음] 후보 목록 과다 (응답 크기)

`search_place`·`get_weather`의 모호 케이스("시청","스타벅스")가 전국 후보 15개를 전부 반환
(제주·부산 등 지역 무관 포함). CLAUDE.md "응답 크기 최소화" 원칙과 상충.

**해결.** `matching`에 `_MAX_CANDIDATES=5` 상수 도입, `match_place`의 두 되묻기 경로(군집 대표·일반
스코어 폴백) 모두 상위 5개로 slice. 순위는 이미 매겨져 있어 상위만 노출. (주소 폴백은 주소가
특정적이라 대부분 1건 → 제한 생략.)

### 발견 4 — [낮음] 과거 도착시각 안내 불일치 (`plan_departure` vs `review_schedule`)

`review_schedule`은 과거 출발에 note "추천 출발 시각이 이미 지났어요"를 명시하는 반면,
`plan_departure`(6/30 케이스)는 `recommended=null` + 대안 `feasible=false`만 주고 사유 note가 없다.

**해결.** 안내 문구를 `itinerary.PAST_DEPARTURE_NOTE` 상수로 추출해 두 경로가 공유. `service._route_note`에
`past` 인자를 추가하고 `_to_option`에서 `past=not ranked.feasible`로 전달(단일 약속이라 실현불가 사유는
'출발이 과거'뿐). 이제 `plan_departure` 대안도 `review_schedule`과 동일 문구로 사유를 알린다.

### 발견 5 — [낮음] 심야/막차 경고 미노출

`plan_departure`(홍대→강남 7/2 01:00): `recommended_departure` 00:13 지하철을 추천하나
막차/심야 경고 note가 없다.

**원인(정정).** `RouteInput.night_only/low_frequency`는 `odsay_client._to_route`에서 **정상적으로
세팅**된다(`_is_night_only`=버스 lane 전부 N접두, `checkIntervalTimeOverYn`). 라이브 케이스가
지하철이라 `night_only=False`였던 게 맞다 — 버그 아님. 진짜 갭은 **추천 출발/도착 시각 자체가
심야(막차 이후)일 때, ODsay 시간표 미반영이라 실제 운행 안 할 수 있음을 경고하는 게 없다**는 것.
노선 플래그(심야버스 여부)로는 못 잡는다.

**해결.** 시각 기반 경고 추가 — `_is_night_time`(23~06시, `schedule._is_daytime`과 동일 기준)로
추천 출발이 심야면 `_route_note`가 "심야 시간대 출발 — 막차가 끊겼을 수 있어요" note. 심야버스
노선 경고(`night_only`)와는 별개로 병합. (지금은 `plan_departure`만 — `review_schedule` leg 심야 경고는 후속.)

### 발견 6 — [낮음] 입력 검증 부족 (엣지)

- `find_available_slot(duration_minutes=0)` → 슬롯 반환. `duration<=0` 방어 없음.
- `search_place(" ")`(공백) → 조용히 빈 결과(에러는 아님).

**해결.** ⓐ `_match_place` 상단에서 빈/공백 query면 외부 호출 없이 빈 `MatchResult`(모든 도구가
지나는 경로라 전역 보호 + 불필요 지오코딩 콜 방지). ⓑ `find_available_slot`은 `duration_minutes<=0`이면
지오코딩 전에 빈 슬롯 + 안내 message 반환.

### 발견 7 — [관찰/설계판단] 장소 없는 선행 일정 뒤 슬롯 미탐색

`find_available_slot`에서 직전 일정에 `place`가 없으면(예: "집중 근무") 그 뒤 빈 슬롯을
아예 못 찾는다(`slots=[]`). 이전 위치를 몰라 이동을 계산 못 하기 때문("근거 없으면 단정 안 함"에
부합)이나, 이유 안내 `message` 없이 조용히 빈 배열이라 사용자는 이유를 모른다.

**해결.** 계산 정책(장소 미상 구간은 이동을 못 구하니 제외)은 유지하되, 장소 없는 일정이 하나라도
있으면 `message`로 "그 앞뒤 구간은 빈 시간 계산에서 제외했어요"를 안내 — 침묵하지 않는다.

**정상 확인(오류 없음):** search_place 단일특정/모호/없음, plan_departure 역산·대안·buffer override·
unresolved·지평밖 null, get_weather 정상/지평밖/과거/모호/결정성, review_schedule 충돌·과거 감지,
find_available_slot 정상 슬롯·촘촘/과대 duration 빈배열.
