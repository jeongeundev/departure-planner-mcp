# DEVLOG — 문제 해결 서사

> 문제를 만나고 원인을 규명하고 해결한 과정을 시간순으로 남긴다.
> 결정의 "왜"는 `ADR.md`, 진행 체크박스는 `PROGRESS.md`, 개념 정리는 `LEARNING.md`.

---

## 2026-07-13 — 신규 2도구(정방향 도착·막차 역산) 추가 (ADR-033)

write 폐기(ADR-032)로 "미리 등록하면 알림"이라는 프로액티브 루프가 사라져 약해진 스토리를,
"물어봤을 때 답할 수 있는 질문"을 늘려 보완. `estimate_arrival`(지금 나가면 몇 시 도착)·
`plan_last_departure`(막차 안 끊기려면 언제까지 출발) 2도구를 익명 읽기전용으로 추가.

### 0단계 스모크로 최대 리스크부터 없앰

막차 역산의 핵심 미지수는 "막차 시각을 어디서 얻나"였다. 웹 문서 조사 결론은 **막차 '시각'은
시간표(정적) API, 실시간 API는 막차 '여부' 플래그만** — 사용자 가설("실시간에서 온다")의 교정.
구현 착수 전 기존 ODsay 키로 3개 API를 실호출(읽기 GET):

- **`subwayPathSchedule`(2025-07 신규)가 무료 키로 정상** — 최대 리스크 해소. `MODE=4`(막차) →
  `info.departureTime="00:40:50"`(신정역 막차, 자정 넘김)과 구간별 실열차 시각. 환승 실시간표까지
  ODsay가 계산해줘 **지하철 전 구간 막차를 단일 콜**로 정확히 준다(우리 per-leg min 근사보다 우수).
- **ID 네임스페이스 일치** — 경로검색 subPath `startID`(519=신정)·`endID`(234=신도림) ==
  subwayPathSchedule `SID`/`EID`. 재해소 단계 불필요(예상했던 리스크 2 소거).
- **버스는 기점 막차만**(`busLaneDetail.busLastTime="24:05"`, station 배열 110개에 정류소별 통과
  시각 없음) → 기점 기준 보수적 근사(시한이 이르게만 틀림 = 안전 방향) + `approximate` 표시.

fixtures 3종 채집(응답에 API 키 노출 0 확인). 리스크가 컸던 신규 API가 첫 실호출에 동작해 폴백
분기(searchSubwaySchedule 단독)는 방어용으로만 남김.

### 막차 = min-제약(마지막 구간이 아니라 가장 빡빡한 구간)

사용자는 "마지막 교통수단 f의 막차"만 보면 된다고 했지만, 엄밀히는 **모든 구간의
`막차_i − 출발지→승차지점_i 누적` 중 최소**가 진짜 시한이다(e의 막차가 먼저 끊기면 f가 남아도 못
감). 순수 엔진 `compute_last_departure`가 이 min을 계산하고, 한 구간이라도 막차 미확인이면
`deadline=None`으로 강등(미해소 구간이 min을 지배할 수 있어 단정 금지). 자정 넘김("00:40"·"24:05"·
"25:10")·요일코드(공휴일 미반영)·새벽 운행일 경계는 `last_train.py` 순수 함수로 집중 테스트.

TDD 순서(엔진→클라이언트→서비스→서버)로 진행, 각 단계 pytest·ruff green. 312→362 tests.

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

---

## 2026-07-02 — 재배포 재검증 + 추가 발견

PR #3(발견 1~7 수정) 머지 후 KC 재배포 과정에서 겪은 배포 함정과, 실서버 재검증·추가 예시에서
나온 발견을 기록한다. **발견 1~7은 실서버(KC)에서 전부 정상 동작 확인**(주소→서울특별시청,
후보 5개 제한, 과거·심야 note, weather_status 3상태 실관측, 입력 검증·장소미상 message).

### 배포 함정 — `source .env`가 키를 깨 카카오 401 (해결)

재배포한 이미지가 카카오 API에 401을 냈다. 원인은 코드·키가 아니라 **빌드 시 키 주입**:
`docker build --build-arg KAKAO_REST_KEY="$KAKAO_REST_KEY"` 앞에 `set -a; source .env`를 쓰면
ODSAY 키의 `/` 때문에 zsh 파싱이 깨져 `KAKAO_REST_KEY`가 **빈 값**으로 이미지에 구워진다
(→ 빈 `KakaoAK` 헤더로 401). 근거: 이전 세션 첫 라이브 테스트 땐 카카오가 정상이었고(그 이미지는
키가 제대로 들어감), 최신 코드 재빌드분에서만 401 — 재빌드의 키 주입만 달랐다.
**해결:** DEPLOY.md 1단계의 `shlex.quote` 안전 추출 사용(빌드 로그에 `KAKAO=32` 확인), push 전
로컬 컨테이너 스모크. 또 `:latest`는 KC가 캐시할 수 있어(digest 안 바뀜 인식) 재배포 시 **digest 지정** 권장.

### 발견 8 — [중간] 부하 시 ODsay 429로 plan_departure 하드 실패

`plan_departure` 8개를 동시 호출하니 3건이 `ODsay API error 429: Too Many Requests`로 **통째 실패**
(경로가 핵심이라 raise 전파). ODsay 무료 Basic의 rate/동시 제한. 8동시는 인위적 극단이나,
`review_schedule`·`find_available_slot`은 **한 호출 안에서도 다구간 경로를 `asyncio.gather` 병렬**
호출하므로 일정이 많으면 429 가능(3구간 review는 이번에 정상 — 여유 있음). 날씨는 이번 수정으로
실패해도 `weather_status=unavailable`로 우아하게 강등되나, **경로는 하드 전파**가 차이.
→ 완화 검토: ODsay 동시 호출 세마포어 제한, 부분 실패 degrade(일부 leg 실패 시 경고 후 진행, ADR-012 트레이드오프에 예고됨).

**해결(1차).** `OdsayClient`에 `max_concurrency`(기본 4) 세마포어 도입 — 동시 ODsay 호출을 상한으로
제한해 429 발생 자체를 줄인다(재시도 ADR-010은 백업). 세마포어는 HTTP 왕복만 점유하고 백오프
sleep 중엔 슬롯을 놓아 처리량을 유지. 프로세스에 클라이언트 1개라 전역 제한 효과. 부분 실패
degrade(일부 leg 429 시 경고 후 진행)는 더 큰 변경이라 v1.2로 남긴다. 값(4)은 KC 실측 후 재조정.

**KC 실측(재배포 후, 8동시×3라운드=24콜).** 라운드1 `ok=8·429=0` — 세마포어 없을 때 같은
8동시가 429 3건이던 것 대비 **순간 버스트 해소**. 그러나 라운드2·3은 각 `429=3` — 세마포어는
동시성만 제한하고 무료 Basic의 rate limit(시간당 총량)은 24콜을 짧게 몰면 여전히 걸린다.
실사용 트래픽엔 충분하나 지속 극단 부하의 완전 해소는 유료 플랜·rate limiter 몫(v1.2).
부하 중에도 `weather_status`는 available/unavailable로 정상 구분(발견 1 작동 확인).

### 발견 9 — [낮음] 영문 장소명 미해소

`search_place("gangnam")` → `candidates=0`. 한글 "강남"은 해소되나 로마자 입력은 카카오 키워드에서
안 걸린다. 캘린더 `location`이 영문일 때 `unresolved`. (한↔영 매핑/영문 검색은 v1.2 검토)

### 발견 10 — [낮음] 동일 출발=도착 안내 부재

`plan_departure`(강남역→강남역) → `recommended=null`, `alternatives=[]`, 에러도 `message`도 없이
빈 응답. ODsay 무경로(같은 지점)라 그런데, "이미 도착지 근처에 있어요" 같은 안내가 없어 사용자는
왜 빈지 모른다. → 출발≈도착(동일/근접 좌표) 감지 시 안내 message 검토.

**추가 정상 확인:** 랜드마크(롯데월드타워·코엑스·인천국제공항·N서울타워·경복궁) 단일특정,
review_schedule 3구간 실 타임라인, find_available_slot 실 슬롯, buffer override(base120+환승6),
원거리(서울→부산) 경로, get_weather 오늘밤 available·3일+ out_of_horizon.

## B2 — 배차대기 버퍼 (2026-07-03)

경쟁 리서치(`docs/RESEARCH-features.md`)의 "실시간 도착·지연 인지"를 무상태 제약 안에서 어디까지
실현할지 grilling으로 좁힌 결과. 원래 사용자 의도는 "지도 앱에서 실시간 소요를 검색하며 출발시각을
바꿔 도착 여부를 확인하는" 수동 과정의 자동화였는데, ODsay는 **시간 파라미터가 없는 통계 평균**이라
실시간·시간대별 소요는 불가. 대신 ODsay가 이미 주지만 우리가 버리던 `intervalTime`(배차간격)을
버퍼에 반영하는 것으로 착지 — 실시간은 아니어도 "이 노선 배차 N분, 놓치면 그만큼"을 정직하게 안내.

**실측으로 확인한 3가지(scratchpad 프로브).** ⓐ ODsay `totalTime = Σ sectionTime`으로 도보·차내
이동만 담고 **승차 대기(배차)는 0**. 환승은 totalTime에 ~2분 환승 여유만. ⓑ `intervalTime`은
subPath 레벨에 **버스·지하철 모두** 존재(버스 G9311=60·관악02-2=10, 지하철 경의중앙=15·2호선=5) —
lane 레벨은 항상 None. ⓒ 경의중앙 15분 배차가 `checkIntervalTimeOverYn='N'`으로 와, 기존
`low_frequency` 플래그는 **저빈도를 과소 발화**. → 배차간격을 직접 파싱해야 근거가 선다.

**이중계산 버그.** 기존 버퍼 `per_transfer(환승×3)`는 "환승 도보·대기"를 뭉갠 값인데, 환승 도보는
이미 totalTime에 별도 walk subPath(dist=0)로 포함 → **중복**. 환승의 진짜 추가 리스크는 연결편을
놓칠 위험(=연결 노선의 배차)뿐. 그래서 `per_transfer`를 제거하고 배차대기로 대체, base에서도
"배차miss" 성분을 빼 발권·승강장·현실오차만 남김. 모든 분(分)이 breakdown으로 설명된다(ADR-007).

**정책(절충안).** 첫 승차=배차 전체(못 타면 통째 다음 차), 환승 연결=배차 절반(부분 대기),
임계값 10분 미만은 base가 흡수(2호선 5분 배차 과보정 방지), leg당 상한 15분(60분 배차 버스가
버퍼를 폭주시키지 않게 — 초과분은 버퍼 대신 note "시간표 확인 권장"). 기대값(÷2)만 쓰면 "늦지마"
도구엔 절반이 지각, 전부 보수(full)면 저빈도에서 비현실적으로 이르게 나감 → 첫차 보수·환승 기대값의
절충. 자주 오는 환승은 이제 base만(기존 8→5분)이라 추천이 3분 늦어지지만, 2호선 환승 대기 기댓값
2.5분은 base가 흡수하므로 근거 있음.

**스키마 불변 → 재등록 없이 반영.** 새 필드 없이 기존 `note`(str)와 `buffer_breakdown`(dict[str,int]에
`"headway"` 키 추가)만 재활용 → PlayMCP 출력 스키마 그대로 → 재등록 리스크 없음(발견 8 세마포어와
함께 KC 재배포만).

**스코프.** `plan_departure`만 배차대기 적용. `itinerary`(review_schedule/find_slot)는
LegInput/GapInput이 배차 데이터를 안 실어 기존 환승 폴백 유지 — 그 도구엔 배차 note도 끄고(버퍼에
안 넣은 위험만 경고하는 불일치 방지) low_frequency 백업만. 지하철 확정 시간표(B3
`subwayPathSchedule`)는 실시간 아닌 결정론적 시각이라 별개 — 후속 과제로 저빈도 지하철에 얹기.

## 2026-07-03 — PlayMCP AI 채팅 테스트: 발견 11

### 발견 11 — [중간] 수식어 붙은 공식 명칭 미해소 ("양천도서관")

AI 채팅에서 "지금 양천도서관 날씨" → "정확한 위치 정보를 찾을 수 없다". 재현 결과 카카오 정식
명칭이 **"서울특별시교육청양천도서관"** — 질의와 exact 불일치라 4단계 매칭이 일반 폴백으로 떨어지고,
폴백은 설계상 confident를 절대 안 줌(ADR-009). 덤으로 되묻기 1순위가 **"양천도서관 주차장"**
(prefix 0.8이 substring 0.6보다 위) — 진짜 도서관이 주차장 뒤로 밀렸다. 관공서·도서관·병원 등
"수식어+시설명" 패턴 전반이 걸리는 문제.

수정(ADR-015): 스코어에 suffix 단계(0.9) + 폴백에서 "최상위 suffix & 점수>0 후보 전원 한 군집"이면
최상위 후보로 단일특정. **최초 구현은 라이브 스윕이 회귀를 적발** — "신도림"이 "롯데시네마 신도림"
(띄어진 꼬리 토큰 = 다른 업소의 지점 표기)으로 오단정 → 원본 이름에서 붙은 suffix만 인정하도록
구분. 140 tests green, 라이브 검증: 양천도서관 confident·날씨 available, 신도림/시청역 되묻기 불변.

## 2026-07-03 — 발견 12: find_available_slot 종료 시각 미상 침묵

### 발견 12 — [중간] 종료 시각 없는 일정에서 빈 시간 못 찾고 침묵

Claude Code 대화 테스트에서 재현. "10시 신림·1시 강남·5시 판교"를 `review_schedule`로 정리한 뒤
"사이에 운동할 시간 있어?"(`find_available_slot`) → "여유 시간이 없다"는 오답. 원인은 **빈 시간의
시작 경계 = 직전 일정의 종료 시각(`end`)인데, 대화로 말한 일정엔 시작만 있고 `end`가 없음.**
`service.py`의 인접쌍 필터 `if a.end and a.place and b.place`가 종료 시각 없는 구간을 전부 걸러
`slots=[]`. 게다가 그 사유를 응답에 안 담아(장소 미상만 message로 안내, 종료 시각 미상은 침묵)
호스트 LLM이 "빈 배열 = 시간 없음"으로 오해. `review_schedule`은 시작 시각만으로 역산하니 정상 —
`find_available_slot`만 `end`가 본질적으로 필요해 생긴 비대칭.

**수정(옵션 1 — 안내).** 근거 없이 약속 길이를 추측하는 폴백(시작=종료 간주)은 CLAUDE.md
CRITICAL("근거 없으면 단정 안 함")과 충돌 — 1시 미팅이 3시까지면 미팅 중을 "비었다"고 오판.
대신 장소 미상 안내(발견 7)와 대칭으로, 직전 일정에 종료 시각이 없으면 "각 일정이 언제 끝나는지
알려주시면 그 사이 빈 시간을 찾아드릴게요"를 message로 안내 → 호스트 LLM이 되묻거나 종료 시각을
채워 재호출. 마지막 일정의 `end`는 빈틈 시작 경계가 될 일이 없어 안내 대상 제외. 재현 테스트
(시작만 있는 3일정·운동 60분 → `slots==[]` + message) RED→GREEN, 141 tests green·ruff green.

## 2026-07-03 — 도구 응답 표현 강화 (ADR-016)

`plan_departure` 응답이 mode·소요·환승·요금·버퍼 수치만 담아, 호스트 LLM이 "어느 역에서 어느
노선을 타는지", "왜 이 시각인지", "이 대안이 최소시간인지 최소환승인지"를 재구성하기 어려웠다.
이미 계산·조회한 정보를 버리고 있던 게 핵심 — 표현 필드 4종을 **추가 외부 콜 0**으로 얹었다.

**path_summary.** ODsay `subPath`의 leg 상세(노선명·승하차역)를 집계 후 버리고 있어, 이를
"승차 -[라벨]- 하차" 한 줄로 복원(`odsay_client._path_summary`). 환승 연결(직전 하차=다음 승차)은
승차역을 생략해 이어붙이고, 도보로 정류장이 바뀌면 " → "로 끊는다. 라벨은 지하철=`lane.name`
그대로("수도권 2호선" — 지역 접두가 남지만 무변형·안전 우선), 버스="버스 {busNo}"(대안 여럿이면
`·`로 최대 3개). **path_summary를 RouteInput frozen 동등성에 참여시켜**, 집계값(소요·환승·도보)만
같고 실제 경로가 다른 후보의 과잉 dedup(curate_routes)을 해소 — 의도된 개선.

**labels.** `curate_routes`를 `(route, labels)` 튜플 반환으로 바꿔 대표별 fastest/fewest_transfers/
least_walking을 함께 싣는다. 한 경로가 여러 카테고리를 겸하면 라벨 복수(그 경로는 한 번만) —
rank/recommend 로직은 불변. service는 인덱스 정합으로 스레딩(rank_routes가 순서 보존).

**timing_summary.** 역산을 문장으로: "21:00 도착 - 이동 19분 - 여유 5분 = 20:36 출발"(자정 넘김이면
출발 앞 "전날"). 순수 헬퍼 `schedule.timing_summary`로 분리해 정확한 문자열 단위 테스트. **기존
recommended_departure/buffer_min을 그대로 표시**(재계산 금지 — 어긋나면 안 됨).

**날씨 조건부.** 날씨는 가산 아닌 안내(ADR-007)라, 맑고 평범한 날까지 붙는 건 잡음.
`forecast.is_notable_weather`(강수 PTY 1~4 · POP≥60 · 기온≥33 or ≤-12)가 아니면 plan_departure는
`weather=None`+`weather_status=unremarkable`(신설)로 생략. 공유 지점 `_safe_weather(notable_only=)`에서
처리하되 **get_weather는 항상 False**라 필터하지 않는다(날씨가 주문 자체) — 회귀 테스트로 못박음.
`server.py` plan_departure description도 갱신(labels·path_summary·timing_summary·notable 안내, 1023자).
스키마 확장(하위호환) → PlayMCP 재등록 불필요. 155 tests green·ruff green.

## 2026-07-03 — MCP stdio 라이브 검증: 발견 13·14 (예보 지평 잘림·429 강등)

### 발견 13·14 — [중간] 내일 14시 out_of_horizon + 핫패스 날씨 429 강등

MCP stdio 라이브 검증 중 날씨 관련 버그 2건을 관찰. ⓐ `get_weather("신도림역", 내일 14:00)`이
`out_of_horizon`을 반환 — 기상청 단기예보는 발표 기준 ~+72h(시간별 슬롯)를 주는데 `kma_client`의
`numOfRows=300`이 첫 ~24h치(슬롯당 카테고리 ~12종 × ~25슬롯)만 받아, 그 밖 시각을 `pick_forecast`가
슬롯 부재로 못 찾고 전부 "지평 밖"으로 오판했다. 모델 `OUT_OF_HORIZON`의 의미("예보 지평 ~3일 밖 ·
확실히 없음")와 실동작이 어긋난 버그 — 데모 "모레 아침 9시"의 날씨가 항상 확인 불가로 나온 원인.
→ `numOfRows` 300→**1000**으로 지평 전체 커버(~78슬롯 × ~12카테고리 ≈ 950, API 허용). ⓑ
`plan_departure`의 핫패스 날씨가 연속 호출 시 거의 매번 첫 호출 429(과호출)를 받고 즉시
`unavailable` 강등 — `_HOTPATH_WEATHER_RETRIES=0`이 kma_client의 429 재시도(ADR-010)를 껐던 탓.
→ 0→**1**. 실질 SLA 가드는 예산(`wait_for 2.5s`)이라 재시도가 예산을 넘으면 기존과 동일하게 강등 →
재시도 1회는 순수 upside(ADR-011 갱신). 회귀 테스트 2건(kma_client `numOfRows=1000` 요청 검증 +
service 핫패스가 429 1회 후 200에서 weather 생존) RED→GREEN, 142 tests green·ruff green.
브랜치 `fix/weather-horizon-429`.

## 2026-07-03 — 비서 브리핑 필드 + calendar_suggestion (ADR-017)

PlayMCP AI 채팅 실측에서 호스트 LLM이 구조화 필드는 "데이터 시트"로 나열하고 서버가 준 한국어
문장(note·timing_summary)은 거의 그대로 인용하는 걸 관찰 — 응답이 지도앱 시트처럼 발화돼 "일정
비서" 정체성이 안 살았다. 이 인용 성향을 역이용해, 서버가 **비서 문장을 직접** 제공하기로 했다.
순수 함수 4종(`engine/briefing.py`: departure/itinerary/slot/weather_briefing)으로 조립하고
응답에 `briefing` 필드로 실었다. 원칙은 timing_summary와 동일 — **기존 필드 값 그대로, 재계산
금지**. 톤은 존댓말·2~3문장·**조사-중립**(동적 장소명 뒤에 은/는/이/가/으로가 붙는 문형을 피해
"{이름} 도착 기준"·"{A} → {B} 구간"으로만; 이름별 조사 분기 버그를 원천 차단). "빠듯함" 같은
새 지표는 만들지 않고 기존 `feasible`(겹침/과거=실현 불가)만 근거로 강조, 아니면 가장 먼저 나서는
구간만 안내. 날씨 조언은 `forecast`의 NOTABLE_* 상수를 재사용해 강수형태·폭염·한파를 분류(가치
있을 때만). 함께 **`calendar_suggestion`**(title·start=추천출발·end=도착·location·memo=path_summary/
timing_summary)을 plan_departure에 실어, 세션에 캘린더 도구가 있으면 호스트가 등록을 제안할
**재료**를 준다 — **서버는 등록하지 않는다**(무상태·읽기전용, ADR-012의 소스/엔진 분리를 출력
방향으로 연장). 서버 `instructions`와 도구 description에 "briefing 우선 인용 → 상세, 캘린더 도구
있으면 등록 제안"을 명시(plan_departure는 1016→1020자로 압축해 편입, "kakao"·특정 캘린더 제품명
금지). 스키마 확장(하위호환)이라 PlayMCP 재등록 불필요, KC 재배포만 필요. briefing 4함수 exact
-string 테스트(전날 접두·headway·심야·강수/폭염·조사-중립) + 모델/서비스/서버 회귀 추가, RED→GREEN,
179 tests green·ruff green. 브랜치 `feat/briefing-calendar`.

## 2026-07-04 — PlayMCP R1 실측(캘린더 MCP 연동) → 발견 15~18 + 개입 4종

톡캘린더 MCP와 우리 서버를 PlayMCP AI 채팅 한 도구함에 넣고 baseline(R1)을 실측했다(상세
기록·판정 기준은 `docs/RESEARCH-talkcalendar.md`). **발견 15**: GetEvent 응답은 렌더된 마크다운
텍스트(제목·기간·반복·AllDay)뿐 — location을 넣어 등록한 일정조차 **장소가 응답에 없다**(REST
API엔 있음, MCP 래퍼가 축약). 호스트는 대신 **일정 제목에서 place를 추출**해 review_schedule에
넘긴다("강남역 미팅"→"강남역"). 직접 API 연동(Calendar-backed 확장)의 실증 근거. **발견 16**: 새 채팅에서 "일정
정리/브리핑" 발화는 캘린더 도구가 선점하고 우리 도구에 도달하지 않는다 — "언제 출발" 계열
후속 발화에서만 체이닝 성립(도달 시 시각·end 매핑은 정확, 숫자 왜곡 없음). **발견 17**: 장소
없는 일정("친구 약속")에 호스트가 **place를 날조**("친구 약속 장소"·"친구")하고, 우리는
unresolved 처리했으나 `message=null`이라 **왜 빠졌는지 침묵** — 호스트도 "출발 시간 정보가
없습니다"로만 발화. **발견 18**: 쓰기 연동에서 호스트가 출발 일정을 스스로 구성하다
**startAt=endAt(길이 0)** 으로 만들어 CreateEvent가 오류 — calendar_suggestion(start=출발,
end=도착)의 가치를 실증.

개입(R2, 브랜치 `feat/r1-interventions`): ⓐ review_schedule/find_available_slot에 **unresolved
안내 message**(왜 빠졌는지 + 정확한 역명·주소를 주면 재계산) — 발견 17의 침묵 해소. ⓑ **역 승격
폴백**(ADR-018) — 제목 추출 place("신도림")가 SW8 후보 단일 군집이면 "신도림역"으로 승격.
ⓒ description/instructions — 한국어 트리거(일정 정리·브리핑) 병기, 캘린더→events 체이닝 유도,
place 날조 금지("omit place when unknown — never invent one"). ⓓ **자기완결 display 블록**
(ADR-019) — 기준을 "단독 사용 완결 브리핑"으로 재설정하며 서버가 📅 브리핑 블록 전체를
만들어 verbatim 출력 유도. briefing/calendar_suggestion(ADR-017, main 기머지)은 재배포에 동반
탑재된다. R2 재실측은 단독 시나리오(자연어 일정 나열) 중심으로 진행 예정.

## 2026-07-06 — PlayMCP R2 실측(재배포 후) → 피드백 3건 → 개입(ADR-020·021)

R1 개입을 실은 이미지를 재배포(digest f1fbb24e)하고, PlayMCP 호스트에서 데모 프롬프트 2번
("내일 일정 정리해줘 — 오전 10시 신도림 약속, 오후 1시 강남역 미팅, 오후 5시 판교역 회의")을
라이브로 돌렸다. **R1 개입 기준 3종은 모두 통과** — ① review_schedule 한 방 호출로 완결,
② display 블록 거의 verbatim 출력, ③ 제목 추출 place "신도림"이 신도림역(SW8)으로 승격(ADR-018
폴백 작동, unresolved 0). 여기까지는 성공. 다만 **표현·완결성에서 피드백 3건**이 나왔고,
방향은 사용자 AskUserQuestion(타임라인 vs 표 vs 현행 개선 / 푸터 강등 vs 제거 / 비차단 vs 차단)으로
좁혔다.

**관찰 1 — 출발 시각이 하위 불릿에 숨는다.** ADR-019 display는 이벤트별 **번호 블록**이라,
정작 사용자가 제일 궁금한 "지금 언제 나가야 하나"인 출발 시각이 각 블록 안쪽 불릿에 파묻혔다
("감이 안 잡힌다"). → 번호 블록을 **시간순 타임라인**으로 재설계(`engine/display.py` 재작성,
ADR-020). 각 구간을 `- HH:MM 🚶 출발 …` 행 + (⚠️note) + `- HH:MM 📍 이벤트 …` 행으로 이어
붙여 **출발 시각을 최상위 행**으로 끌어올리고, 별도 "예상 도착" 행은 제거했다(이벤트 행 시각이
도착 목표를 겸함).

**관찰 2 — "⚠️ 참고"가 정적이다.** disclaimer 한 줄뿐이라 러시아워·긴 배차 같은 **그날 실제
조건**을 반영하지 못했다. → 참고를 **조건부 정보성 조언 불릿 + 정적 disclaimer**로 확장:
러시아워(주중 07:00–09:00·17:30–19:30 창과 leg 구간 [출발, 도착] 겹침)·긴 배차(leg의
`max(transit_intervals)` ≥ `BufferPolicy().headway_cap_min`(15분))일 때만 "여유를 더 두세요"·
"대기가 길 수 있어요"를 붙인다. 근거 운반을 위해 `RouteOption.transit_intervals`(ODsay
`intervalTime` 유래)를 응답까지 스레딩했다. **핵심 제약: 판정은 bool 정보성뿐 — 버퍼·출발시각
산식은 전혀 건드리지 않는다**(ADR-007 정신). ADR-014가 배차 note를 itinerary에서 껐던 건
"버퍼에 안 넣은 위험만 경고하는 불일치" 방지였는데, 여기선 산식을 안 바꾸고 **정보로만** 안내해
그 원칙과 충돌하지 않는다 — day-level 조언에 한해 의도적으로 완화한 것.

**관찰 3 — ODsay 표기가 본문을 어지럽힌다.** "경로 정보 powered by ODsay"가 곳곳에 끼어 브리핑
발화를 산만하게 했다. ODsay ToS상 출처 표기는 **의무**라 제거는 못 하지만, 사용자 결정대로
**강등**을 골랐다 — 본문에서 빼고 display 맨 끝 단독 푸터 한 줄("powered by ODsay",
`ODSAY_ATTRIBUTION` 상수)로 내렸다. 구조화 `disclaimer` 필드·상수는 계약 유지를 위해 불변.

**관찰 4 — 출발지 없으면 첫 구간이 조용히 사라진다.** 하루 일정에 집→첫 일정 출발지가 없으면
그 구간 이동 계산이 침묵으로 빠졌다(R1 발견 17의 unresolved 침묵과 같은 계열). **왜 차단이
아니라 넛지인가**: start_from은 없어도 **이벤트 간(첫 일정 이후) 계산은 정상 성립**한다
(events가 아예 없어야 계산 불가인 need_events와 다른 점). 차단형 `need_start_from` status는
왕복을 1회 늘리고 부분 타임라인을 통째로 버려 '한 방 완결 브리핑' 기준과 충돌 → 기각. 대신
**물어보되 막지 않는 넛지**(ADR-021): `_REVIEW_DESC` 재작성 + `SERVER_INSTRUCTIONS` 한 문장 +
`start_from` inputSchema description으로 호스트가 출발지를 먼저 묻게 유도하고, 그래도 없이 오면
정상 응답 + message·display에 "출발지를 알려주시면 첫 일정까지의 이동도 계산해 드려요."(💡 줄)를
실어 침묵을 해소했다.

**함정 3가지.** ⓐ `RouteMode`가 `(str, Enum)`이라 멤버를 그대로 str 키 dict(`_MODE_LABELS`)에
넣으면 해시가 어긋나 **miss** — `getattr(mode, "value", mode)`로 `.value` 조회하도록 고정.
ⓑ `_REVIEW_DESC`가 1,024자 한도에 걸려, 출발지 선질문 문장을 넣으면서 다른 표현을 압축해
**1,019자**로 재작성(넘으면 PlayMCP "정보 불러오기" 실패). ⓒ 러시아워 비교에서 `datetime.combine`
naive datetime과 비교하는데, `KstDateTime`이 **내부적으로 naive KST 규약**(직렬화 시에만 +09:00,
ADR/PROGRESS 참조)이라 tz-aware↔naive 비교 예외 없이 안전했다.

스키마 확장(하위호환)이라 PlayMCP 재등록 불필요, KC 재배포만으로 반영. R3 실측은 새 타임라인의
verbatim 렌더링(⚠️ note 불릿 들여쓰기 생존)·참고 불릿 조건 노출·호스트의 출발지 선질문 여부를
확인할 예정. 브랜치 `feat/r2-interventions`.

## 2026-07-06 — PlayMCP R3 실측 → 발견 19·20 → 개입(ADR-022)

R2 개입 이미지(digest `62a9e5b5…`) 재배포 후 사용자가 라이브 재실측. **R2 개입 2종이 작동
확인** — 호스트가 출발지를 먼저 물었고(사용자 답 "신정동 973-5"가 start_from으로 전달, 주소
폴백으로 좌표 특정 → 첫 구간 09:42 출발 계산), 새 시간순 타임라인 display가 verbatim으로
렌더링됐다(호스트가 불릿 dash는 벗기지만 행 구조는 유지). 그런데 **"강남"·"판교"가 위치
미특정으로 이동 계산에서 빠졌다**(사용자: "강남이랑 판교는 왜 안나오지?").

**발견 19 — 승격 로직은 있는데 재료가 굶는다.** `_promote_station`(ADR-018)은 "강남→강남역
base exact 승격"을 docstring 예시로까지 들고 있지만, 폴백이 보는 풀은 **원 질의 키워드 검색
결과**뿐이다. 실측하니 카카오 "강남" 상위 15건은 강남스타일동상·카지노 등이고 SW8(지하철역)이
0건 — "신도림"은 검색 결과에 역이 딸려 나와 승격됐지만 "강남"·"판교"는 검토할 역 자체가
공급되지 않았다. `category_group_code=SW8`로 재질의하면 강남→강남역(+주변역), 판교→판교역
2건, 시청→전국 시청역들, 홍대→홍대입구역이 온다는 것도 실측으로 확인. → **개입: 판정이
unresolved로 끝났을 때만 SW8 재질의 1회로 재료를 공급**하고 판정은 기존 `match_place` 재사용
(매칭 로직 무변경, ADR-022). 실 API 검증: 강남·판교·홍대 승격 / **시청 되묻기 유지**(임의
선택 금지 보존) / 주소 폴백 무회귀. 228 tests green.

**발견 20 — 회복 경로가 사용자에게 안 보인다.** `message`엔 "정확한 역명이나 주소를 알려주시면
다시 계산해드릴게요"가 있었지만, 호스트는 instructions대로 display만 verbatim 출력해 그 문구가
발화에 실리지 않았다. display의 미특정 불릿은 "제외: 강남, 판교"라고 사실만 말해 사용자가
"왜 안 나오지?"에서 멈췄다. → **개입: 불릿에 회복 유도를 직접 부가**(" — 정확한 역명·주소를
알려주시면 다시 계산해요.") — display 자기완결 원칙(ADR-019)의 연장.

교훈: 폴백을 설계할 땐 **판정 로직과 재료 공급을 분리해서 점검**할 것 — 로직이 완벽해도
입력 풀이 비면 죽은 코드다. 그리고 verbatim 출력 전략을 쓰는 순간 **display 밖의 모든 안내
필드는 사용자에게 존재하지 않는 것**과 같다 — 사용자 행동을 바꿔야 하는 문구는 display 안으로.

## 2026-07-06 — R4 실측(강남·판교 승격 PASS) → 표현 피드백 3건 → display v3(ADR-023)

R3 개입 이미지(digest `71275987…`) 재배포 후 사용자 라이브 재실측. **ADR-022 SW8 재질의가
라이브에서 작동** — R3에서 빠졌던 강남·판교가 강남역·판교역으로 계산돼 3구간 완결 타임라인이
verbatim 출력됐다. 남은 건 표현 문제 3건.

**"오늘 핵심"이 오히려 혼란을 만들었다.** "12:27 전에는 이동을 시작해야 해요"는 최장 구간
(신도림→강남)의 출발시각인데, 리드의 "가장 먼저 09:42에 나서세요"와 한 화면에 있으니 하루
첫 출발이 12:27인 것처럼 읽혔다. 이 섹션은 출발시각이 이벤트 블록 안에 숨어 있던 구 포맷
(ADR-019) 시절의 강조 장치 — 시간순 타임라인(ADR-020)이 되면서 존재 이유를 잃었는데 관성으로
남아 있었다. → 사용자 지정 형식대로 **"⏰ 출발 시각" 구간별 요약**(- HH:MM A → B)으로 교체,
빠듯·미특정 경고만 유지.

**"어떻게 가는지"가 없었다.** 사용자: "언제나가?가 진짜 언제 나가는지만 궁금한 게 아니라
어떻게 가는지도 알아야 할 거 아냐." 정확한 지적 — path_summary("신정 -[수도권 2호선]-
신도림", ADR-016)는 plan_departure엔 있는데 review_schedule의 `_leg_option`엔 스레딩이
빠져 응답에 null이었다. R3의 교훈("로직은 있는데 재료가 굶는다")과 같은 패턴이 표현 계층에서
반복된 셈. → 한 줄 스레딩 + 타임라인 하위 줄 `  - 경로: …` 노출. 추가 외부 콜 0.

그 외: 중간 구간 출발 행에 출발지 표기 추가("신도림역 → 강남역" — 기존엔 "출발 → 강남역"),
"powered by ODsay"는 단독 푸터 대신 참고 마지막 불릿 끝 괄호 축약(ToS 원문 유지). 232 tests
green, 실 API 스모크에서 목표 포맷 exact 일치 확인.

## 2026-07-07 — C1-4 라이브 스모크: PlayMCP OAuth 인증 완주 (β→γ 실증)

C1-1~C1-3에서 로컬 구현·테스트(319)를 마친 OAuth AS를 `server.py`에 optional 배선하고
(`feat(server):` 4b86506), cloudflared 터널 + 카카오 콘솔 Redirect URI + PlayMCP OAuth 폼으로
**라이브 인증 완주**를 실증했다. 로컬 프리체크(익명 회귀 0·무토큰 401·`/.well-known` 200)는
바로 통과했으나, 라이브에선 두 번 막혔고 서버 로그·진단 미들웨어로 정확한 지점을 잡아 뚫었다.

### 실패 1 — `/authorize` invalid_scope (client에 scope 미등록)

카카오 로그인 화면 전에 우리 `/authorize`가 PlayMCP를 error=invalid_scope로 되돌려보냈다
("Client was not registered with scope calendar"). 원인: PlayMCP 폼의 Scope=`calendar`가
`/authorize`에 실려 오는데, SDK `OAuthClientInformationFull.validate_scope`가 **요청 scope ⊆
client.scope**를 강제한다. 우리 정적 client에 scope를 등록하지 않아(=`None`) 어떤 scope 요청도
거부됐다. → `KakaoOAuthProvider(client_scopes=…)` 추가로 client에 `calendar`를 등록(`fix(auth):`
1ccff42). **등록≠강제** — `/mcp`는 여전히 `required_scopes=[]`로 scope를 강제하지 않는다(결정3).

### 실패 2 — `/token` 401 "Invalid client_secret" → 발견 A·B로 규명

카카오 로그인·동의·`/kakao/callback`(카카오 code 교환 200·우리 auth code 발급)까지 통과한 뒤
`/token`에서 401. TokenHandler의 정상 에러는 400인데 401이라 **client 인증 실패**로 좁혔고,
값을 로그하지 않는 진단 미들웨어(scratch)로 `/token` 요청/응답을 캡처해 확정했다.

### 발견 A — [교훈] PlayMCP는 client 자격을 Basic 헤더에만 싣는다 → BasicAuthFormMiddleware 필수 실증

진단 캡처: `auth-scheme=Basic`, body-fields=`[grant_type, code, redirect_uri, code_verifier,
resource]` — **client_id·client_secret이 body엔 없고 Basic 헤더에만** 있었다. SDK 1.28.1
`ClientAuthenticator`는 (a) `client_id`를 **form body에서** 무조건 읽고(없으면 "Missing
client_id"), (b) `client_secret_post` client는 secret도 body에서 읽는다. 즉 PlayMCP의 Basic-only
전송은 SDK가 그대로는 절대 통과시키지 못한다 — `BasicAuthFormMiddleware`가 Basic을 form으로
투영해야만 client_id가 body에 생겨 인증이 성립한다. **ADR-026 ⓓ의 설계가 라이브에서 필수임이
실증**됐다(미들웨어 없으면 "Missing client_id"로 즉사). 참고로 SDK엔 `client_secret_basic`
경로도 있으나, 그 경로조차 `client_id`는 body에서 요구하므로 미들웨어는 어느 방식이든 필요하다.

### 발견 B — [주의] 세 주체·두 client_secret 혼동 (γ 구조의 실사용 함정)

401의 실제 값 불일치를 값 미로그 비교(길이·매치 booleans)로 확정: PlayMCP 폼에 입력된 secret이
**32자**인데 서버 등록값(`MCP_OAUTH_CLIENT_SECRET`)은 **43자**였다 — 사용자가 `.env`에서
**`KAKAO_CLIENT_SECRET`(32자)을 잘못 복사**해 넣은 것. γ 구조엔 client_secret이 **둘**이고 역할이
다르다: ⓐ **우리 서버↔카카오**(우리가 카카오의 client) = `KAKAO_CLIENT_SECRET` — 서버가 내부에서
카카오 code 교환에 씀(로그의 `POST kauth.kakao.com/oauth/token 200`). ⓑ **PlayMCP↔우리 서버**
(우리가 PlayMCP에게 AS) = `MCP_OAUTH_CLIENT_SECRET` — **PlayMCP 폼에 넣을 값**. 카카오를 폼에
직접 넣던 β와 달리 γ는 "PlayMCP가 우리를 상대로 인증"하므로 폼엔 **우리 secret**이 들어가야 한다.
이름이 둘 다 "client secret"이라 실사용에서 헷갈리기 쉬운 지점 — 문서·안내에서 명시할 것.

### 완주 검증 + teardown

올바른 `MCP_OAUTH_CLIENT_SECRET` 입력 후: `/token` **200**(진단: `sec_match=True`, body redacted) →
PlayMCP "인증 완료". 서버측 재확인 — 무토큰 `/mcp` 401 / 자체 발급 유효 Bearer `/mcp` 200(initialize
통과 = `load_access_token` 검증) · UserStore `kakao_tokens` 1행(10자리 회원번호=subject) · access/
refresh 둘 다 **Fernet 암호문**(`gAAAAA…`, 복호 왕복 OK, 평문 부재)·scopes=`talk_calendar`. teardown
완료: PlayMCP 임시 등록 제거 · 카카오 콘솔 임시 Redirect URI 제거 · 테스트계정 앱 연결 해제(카카오
토큰 원본 무효화) · 터널/서버 종료 · 개발용 SQLite DB 삭제 · `.env` 터널 종속 OAuth 키 정리(실키 4종
보존, 다음 실행 익명). 진단 스크립트·터널 로그는 비커밋(scratch). **B→γ 전환의 라이브 종결.**

## 2026-07-07 — C2 라이브 스모크: 톡캘린더 read — **kapi는 "서비스가 만든 일정"만 상세 공개** (읽기 전제 붕괴)

**목표**: OAuth 인증(C1-4 완주 재현) 후 `review_schedule`(events 없이)로 톡캘린더 이벤트 자동 공급 → 타임라인. 검증 A(date 없이 오늘)/B(date=지정일)/C(좌표 유무). 인증·토큰 저장은 재확인 PASS(회원번호 `4977944420`·access/refresh Fernet 암호문·평문 부재·scopes=`talk_calendar`).

**발견 C2 — [치명] kapi 목록(list)은 "우리 앱이 만든 일정 + 구독 공개 캘린더"에만 풀 필드(id·title·location)를 주고, 그 외(사용자·타 서비스 생성)는 `time` 필드만 준다(id조차 없음).** 카카오 공식 문서 verbatim(목록 조회 EventBrief 응답): *"서비스에서 만든 일정이 아닌 경우 `time` 필드만 응답에 포함."* 생성주체 기준이라 **scope로 못 바꾼다.**

**정밀 교정(재검증 2026-07-07)**: 이 제약은 **목록(list)에 문서 명시**돼 있고, **상세(get_event)엔 소유권 제약이 문서에 없다**(초기 서술의 "상세도 제한"은 추정 오류 — 정정). 단 **무의미**하다: 목록이 non-service 이벤트의 **id를 안 주므로 get_event(event_id 필수)를 호출할 방법 자체가 없다**. 라이브 재확인 — 7/8 사용자 이벤트 4건 모두 list raw = `{"time":{…}}`(id 없음) → get_event 불가; 구독 `G2:T1`(id 있음)은 get_event 200이나 location=null. **문제는 "좌표 미등록"이 아니라 "내용 자체 은닉"이다** — 텍스트 장소('신도림')를 등록해도 우리 앱엔 안 온다(데이터 미등록 아님). **반례로 메커니즘 자체는 정상 확인**: 우리 앱이 좌표 없이 `location:{name:"신도림"}`만으로 생성한 이벤트는 get_event가 `{"name":"신도림"}`을 문자열로 돌려준다(→ 지오코딩 가능). 즉 **텍스트→지오코딩 경로는 읽을 수 있는(우리 생성/구독) 이벤트엔 성립, 사용자 본인 이벤트는 읽기 자체가 불가**.

**출처 3중 확정(문구·위치·권한 여부, 2026-07-07)**: ⓐ **문서 verbatim** — 목록 조회 EventBrief 응답 표 앞 note: *"서비스에서 만든 일정이 아닌 경우 `time` 필드만 응답에 포함"*(`developers.kakao.com/docs/ko/talkcalendar/rest-api`). ⓑ **스코프/권한으로 안 풀림** — 문서에 이 제약을 푸는 권한·동의항목·비즈앱·상위 스코프 언급 **없음**. ⓒ **카카오 스태프 공식 확답**(devtalk `id-title/131156`, 동일 증상 질문에 tim.l): **의도된 설계(프라이버시)** — *"개인정보 보호관점에서 API로 자체 등록한 정보가 아닌 UI에서 등록한 정보를 조회하는 것은 문제가 있다고 판단되어"*, **우회 없음·영구** — *"아쉽지만, API를 통해서만 처리하고 API를 통해서 조회하도록 사용 부탁드립니다."* ⇒ 초기 추정이 아니라 **문서+웹검색+카카오 스태프 3중 일치의 확정 사실**이며, **카카오 권장 패턴("API로 만들고 API로 읽어라")이 곧 Option B**다.

실측(라이브 원 JSON):
- **검증 A(7/7, date 없이)** → `need_events`. 원 kapi 3건 = travel block 2(우리 API 생성 `created_by:…-mcp`·`type:travel_block`, 풀 필드 → 소스가 되먹임 방지로 제외) + **bare-time 1**(`{"time":{…}}`, id·title 없음 → 상세 조회·식별 불가라 client가 skip). → 오늘 실 일정 0.
- **검증 B(date=2026-07-08)** → `ok` **1건**, 근데 그건 구독 캘린더 **"G2 : T1"(type `SUBSCRIBE`, T1 esports)** — location 없어 일정만 표시. **date=2026-07-09** → `need_events`. ⇒ **date 파라미터는 정상 라우팅**(그 날짜 창 조회), 다만 사용자 본인 일정은 time-only라 안 읽힘.
- **검증 C(좌표)** → 읽을 수 있었던 어떤 이벤트에도 좌표 없음: 사용자 일정=내용 자체 부재(time만), 우리 생성 travel block=`location.name`만(lat/lon 없음), 구독분=location 없음.
- **폴백 증명(엔진 정상)** → 명시 `events`(신림역·판교역, **좌표 없이 장소명만**)+`start_from` → 라이브 지오코딩→ODsay 경로→이동 타임라인 성공: *"16:15 🚶 신림역 → 판교역 (지하철 37분 · 여유 8분) / 경로: 신림-[2호선]-강남-[신분당선]-판교"*. **엔진·지오코딩·이동계산은 정상, 캘린더-읽기 공급만 막힘.**

**MCP 등록분 명시(측정 조건)**: 이번 테스트 일정은 **손으로 앱에서 장소를 찍은 게 아니라 별개 톡캘린더 MCP(다른 카카오 앱)로 등록**한 것이다. 우리 앱 기준 "타 서비스 생성"이라 time-only가 되는 것이며, **실사용자가 앱에서 장소를 검색·선택한 경우도 문서상 동일**(우리 서비스 생성이 아니므로 time만) — 즉 두 경우 모두 우리 앱은 사용자 일정 상세를 못 읽는다. 검증 C의 "좌표 X"는 그래서 좌표 유무 이전에 **일정 내용 접근 자체가 불가**한 문제다.

**함의(설계 분기)**: ADR-024/025의 티어1("톡캘린더 REST 읽어 하루 정리") 전제가 kapi 정책으로 막힌다. `RESEARCH-talkcalendar.md §6`의 "톡캘린더 REST = 장소·좌표 포함"은 **앱 생성 일정 기준의 오판**(→ 정정 필요). C2 코드(client/source/wiring, **366 green**·계약대로 동작)는 겨냥한 use case(사용자 캘린더 자동 읽기)엔 무력하나, **우리가 만든 travel block 되읽기(Phase D sync)·구독 캘린더 읽기**엔 그대로 유효. 방향(A: manual 티어0 유지·자동 read 폐기 / B: write 중심 피벗 — 우리가 만든 일정은 우리가 읽을 수 있음 / C: 재조사) 결정은 사용자 몫으로 보류. **읽기 자동화의 라이브 반증.**

**후속 원샷(비대화형, 저장 토큰으로 `KakaoTalkCalendarClient` 직접 — 터널·PlayMCP 불요, OAuth는 C1-4 증명)**: ⓐ **read 파싱 확인** — client가 실 kapi를 정확히 파싱(7/7: 우리 생성 travel block 2건 `place=신도림역·coords=None`, 7/8: 구독 `G2:T1·place=None`, 7/9: 0건 — 사용자 MCP 등록분은 time-only라 전부 skip). ⓑ **write 검증 PASS(Option B 실현성 실증)** — 우리 앱으로 `POST /v2/api/calendar/create/event`(location{name·address·lat/lon} 명시) → **200·event_id** → 되읽기 시 **좌표 round-trip 성공**(`lat=37.4979·lon=127.0276`, client도 동일 파싱) → `DELETE` 200 정리(테스트 이벤트 잔존 없음). **우리가 만든 일정은 좌표까지 완전 read/write 가능**(talk_calendar 단일 스코프가 조회·생성·삭제 모두 커버). ⓒ **MCP 등록분 caveat(사용자 명시 요청)**: 이번 사용자 테스트 일정은 손으로 앱에서 장소를 찍은 게 아니라 **톡캘린더 MCP(타 앱)로 등록**한 것 → 우리 앱엔 time-only. 위 좌표 round-trip은 **우리 앱이 명시 좌표로 만든 일정** 기준이며, **실사용자가 앱에서 장소를 검색·선택한 일정은 우리가 아예 못 읽는다**(문서: 서비스 생성 아니면 time만) — 실사용자 앱 등록분과 결과가 다를 수 있음을 명시한다. **결론: 읽기=우리 생성분·구독분만 / 쓰기=우리 생성분 좌표까지 OK ⇒ Option B(write 중심) 기술 실현성 확인.**

## 2026-07-07 — Phase D 착수 전 4결정 확정 + 문서조회로 라이브 범위 축소 (D0, 코드 0)

방향 B(ADR-027)로 write가 핵심 경로가 된 뒤 Phase D 착수 승인 시점에, 열린 4결정(① 우리
생성분 식별·배치 / ② `create_calendar_event` 필드 계약 / ③ time-only 미등록 일정 처리 /
④ `sync_travel_blocks` 멱등)을 사용자와 확정했다(ADR-028). 관건은 ①·④가 **미실측 API에
걸리는가**였다 — C2 교훈("미실측 API에 구현을 걸지 않는다")을 지키려면 실측이 선행돼야 했다.

**라이브보다 문서를 먼저** 뒀다(부작용 0). kakao REST 공식 문서 조회로 미측정 4항목 중 3항목이
바로 해소됐다: ⓐ **① 서브캘린더는 이미 OAuth 스모크 #6(7/6)에서 라이브 PASS**(create/calendar→
event 귀속→calendar_id echo→delete round-trip) — 재측정 불요. get-or-create도 문서로 해결
(Calendar `name`은 "생성 시 입력한 값만 응답 포함" → 이름 붙여 만들면 `GET /calendars`가 name
echo → 이름 매칭 가능). ⓑ **③ time-only**: EventBrief `time`={start_at,end_at,time_zone?,
all_day,lunar} → time-only도 start/end가 있어 busy block 구성 가능. ⓒ **reminders**=
`Integer[]`(분단위·5분 간격·최대 2). ⓓ **④ update**: `POST /v2/api/calendar/update/event/host`
(`event_id` 필수 = update-in-place 문서상 지원)는 **존재하나 런타임 동작(event_id 보존·reminders
생존)은 문서가 보장 안 함** → 유일하게 남은 미실측.

**결정 ④ = B(delete+create 보장, update는 D6 확정 최적화).** 남은 미실측(update 런타임)에
D2~D5 구현을 걸지 않는다 — **스모크 #6에서 검증된 delete+create를 유일 보장 갱신 경로**로 두고
D2~D5를 완결(update 가정 금지), update-in-place는 플래그(기본 off) 최적화로만 넣고 **D6 라이브
E2E에서 round-trip 실측 후** 켠다. 이로써 **라이브를 D6 한 번으로 합쳐** D0 토큰 재확보 사이클
(콘솔 임시 Redirect URI + 재로그인)을 생략하고 D1(로컬 TDD)부터 자율 진행한다. 브랜치는 마감
임박으로 스택 전략 — C2(`feat/talk-calendar-read`) 위에 `feat/calendar-write-tools`(main 분기
안 함, 머지는 대회 후). D0는 문서 커밋만(이 서사 + ADR-028 + PROGRESS/ARCHITECTURE + DEPLOY
메모: 프로덕션 UserStore = Supabase vs KC 관리형 DB 비교 후 확정, Fernet·삭제 정책 유지).

## 2026-07-08 — D6 Track1 라이브 스모크: kapi write E2E — **update round-trip PASS → 플래그 on**

**목표**: Phase D(쓰기 2도구) 로컬 구현(D1~D5, 413 green) 후 남은 라이브 실측. **write 측정은
저장 토큰만 있으면 되고 PlayMCP 루프 불요**(C2 후속 원샷 선례) → **Track1(kapi write, 코드 게이트)
과 Track2(PlayMCP 재등록, 외부·심사 게이트)를 분리**해 심사 리드타임과 무관하게 지금 측정. 계정=
본인(4977944420) + 전용 **[TEST] 서브캘린더** 격리. 토큰=**경량 direct-kakao 1회**(콘솔 Redirect URI
1개 + 로그인, 터널·PlayMCP 없음). 실 `KakaoTalkCalendarClient/Source`를 라이브 토큰으로 구동
(`_resolve_access`만 override — 멱등/get-or-create/delete+create 로직은 실코드 그대로). 스크립트는
scratch(비커밋), 토큰·시크릿 원문 미기록.

**측정 결과(5항목 전부 PASS)**:
- ① **서브캘린더 get-or-create 멱등** — `_travel_calendar_id` 2회 동일 id(2번째는 이름 매칭 재사용, 생성 0).
- ② **create round-trip** — 좌표(`lat=37.3948·lon=127.1112`) 왕복 정상 / name-only는 이름만·좌표 None(설계대로).
- ③ **sync 멱등/갱신/제외** — run1 created=2 → run2 **skipped=2(write 0)** → run3(block1 sig 변경) **updated=1(delete+create)**·skipped=1 / `fetch_events` 되먹임 travel block **0건** 제외.
- ④ **update 게이트(B-결정)** — `update/event/host` round-trip: 반환 event_id == 입력 id(**보존**), 갱신 후 `reminders=[10]` **생존**, title 갱신 확인 → **PASS**. ADR-028 ④의 유일한 미실측 항목 해소.
- ⑤ **병합 dedup** — 등록분 되읽기 + manual 병합에서 제목+시작 완전중복 **1건으로 dedup**.
- **teardown** — delete/event×3 + delete/calendar×1 → 서브캘린더·[TEST] 이벤트 잔존 **0**, 스크래치 토큰 파일 제거.

**코드 반영(로컬 TDD, Track2와 별개)**: ④ PASS로 **update-in-place 플래그 on**. `KakaoTalkCalendarSource(update_in_place=…)`
추가, `create_auth_wiring`에서 `True`(프로덕션 on). sig 변경 갱신은 **update-in-place 주경로**(event_id·
reminders 보존·알림 리셋 회피), **delete+create는 폴백** — update가 **`KakaoTalkCalendarError`(kapi 4xx —
event 없음·host 불일치 등)일 때만** 강등(일시·프로그래밍 예외는 전파 = 무차별 catch 회피, 폴백 delete는
not-found 관용). 플래그 off는 기존 delete+create 보장 경로 존치. 신규 테스트 4종(update-in-place·kakao
에러 폴백·not-found 관용·비도메인 예외 전파) → **417 green**·ruff clean. **Track2(PlayMCP 재등록)는 미진행.**

---

## 2026-07-08 — 프로덕션 UserStore 백엔드 확정 (A1, ADR-029): Supabase Postgres 서울

**문제**: DEPLOY 게이트에 "프로덕션 UserStore 백엔드 = Supabase vs KC 관리형 DB 비교 후 확정"이 미결로
이월돼 있었다(ADR-026 ⓕ·028). `SqliteUserStore`는 개발용(컨테이너 FS라 재배포마다 소실·replica 비공유)
이라 실배포엔 못 쓴다. 3갈래 리서치(저장소 요구·KakaoCloud 문서·Supabase)로 결정을 좁혔다.

**규명 1 — 배포 채널 혼동 해소.** "KC 볼륨 없음·런타임 env 주입 불가"는 확정 사실이 아니었다. KakaoCloud
**퍼블릭 클라우드 본체**(K8s Engine)는 PVC·env 주입·Secrets Manager/KMS를 모두 지원한다(문서 확인). 다만
실제 배포 채널은 **PlayMCP in KC(카카오 무상 MCP 호스팅)**로 본체와 별개이고, 그 콘솔에서 런타임 env·볼륨
필드가 관측되지 않은 것이 제약의 실체다(V1로 재실측 예정). Cloud Run류 서버리스 컨테이너는 KakaoCloud에
없다.

**규명 2 — 후보 탈락.** Neon = 서울 리전 없음(즉시 탈락, R4). KC 관리형 PG = 최소 월 ~17.9만 원(5×+)·
VPC 격리라 무상 채널에서 도달 가능한지 미검증·at-rest 암호화 문서 미확인. SQLite+Litestream = 볼륨·
restore-on-boot 전제인데 채널에 볼륨이 없어 성립 불가. Supabase만 서울 리전·재배포 생존·공유 저장소·
실측 가능 경로를 모두 만족.

**규명 3 — Free 티어 함정 + 전제 정정.** Supabase Free는 ~1주 무활동 시 프로젝트를 일시정지한다. 그런데
DB는 로그인 때만이 아니라 **인증된 매 tool 호출 경로**에 있다(subject→카카오 토큰 조회→kapi, ADR-026 ⓒ).
즉 pause는 로그인 장애가 아니라 **authed 전면 장애** → 가용성이 백업보다 앞선다. 베타엔 Free+외부 keep-alive
cron, 공개 시 Pro($25/mo·no-pause)로 확정.

**핵심 재정의 — PII 위치 기준.** "카카오 안 vs 제3자"가 아니라 **"누가 평문에 도달 가능한가"**로 바꿨다.
현재 저장 = 카카오 회원번호 subject + **Fernet 암호문** access/refresh 토큰(집주소 등은 future opt-in으로
아직 미저장). 키가 이미지에 있는 한 평문 도달 집합 = {카카오, GitHub(ghcr)}로, **KC 관리형 DB를 골라도
동일**하다. Supabase는 암호문만 보는 보관자 1곳 추가일 뿐 — **DB엔 평문이 도달하지 않는다**(ciphertext-only
persistence). 저장 토큰은 카카오가 발급한 값이라 카카오엔 신규 노출도 아니다. Fernet 유지 + 처리위탁 공개로
수용, 국외이전 분류는 법률 쟁점으로 기록만.

**결정(ADR-029)**: Supabase Postgres 서울 + **Supavisor 세션 풀러(IPv4·asyncpg 무설정)** + 전용 `userstore`
스키마/롤 + timestamptz. 어댑터 = `PostgresUserStore`(asyncpg), `USERSTORE_DB_URL` 토글로 SqliteUserStore
병존 + fail-fast(OAuth on·URL 미설정 시 기동 거부). egress(5432/6543) 미검증이라 **어댑터 구현은 로컬
Postgres로 선행하되 프로덕션 사용은 V2·V3·V5 게이트 뒤**로 한정하고, egress 차단 대비 **Plan B(PostgREST
443 경유 `HttpUserStore`)**를 사전 확정했다. C2 교훈("미실측에 구현을 걸지 않는다")·ADR-028 ④ 패턴(결정+
게이트+사전 폴백)의 계승이다. **이번 P0 = 문서 정렬만(코드·pyproject·CI 변경 0)** — 어댑터 구현(P1)은 별도
계획 승인 후.

---

## 2026-07-08 — V2 egress 실측: KC 컨테이너 → Supabase 풀러/REST 도달성 (ADR-029 V2 PASS)

ADR-029는 Supabase를 프로덕션 UserStore로 **지금 결정**하되 프로덕션 투입은 egress 실측 게이트(V2/V3/V5)
뒤로 묶었다. 그 V2를 실측했다. **핵심 함정을 먼저 못박자면 — 로컬에서 풀러 5432/6543·443이 다 열린다는 건
DSN이 유효하다는 증명일 뿐, KC 배포 컨테이너의 아웃바운드를 증명하지 못한다**(Track A ≠ Track B). 그래서
"KC 안에서 재는" 프로브가 필요했다.

**방식 — throwaway 프로브.** 최종 배포가 아니라 일회성 확인이라, 앱 이미지 파이프라인(amd64 buildx →
sandbox-off로 ghcr push → private 자격증명 → `:latest` 캐시)을 통째로 우회했다. 표준 라이브러리만 쓰는
`probe.py`(TCP connect + Postgres SSLRequest `S` 확인 / HTTPS GET)를 **시크릿 0**(공개값만 하드코딩: 풀러
host·project ref·port)으로 짜고, public GitHub repo(`jeongeundev/kc-egress-probe`)에 텍스트 2파일만 올려
**PlayMCP in KC Git 소스 빌드**로 배포했다. 결과는 콘솔에 로그 뷰가 없어 HTTP `GET`으로 회수하도록 설계
(기동 즉시 바인딩 + 측정은 백그라운드 스레드 → Knative readiness 통과).

**함정 실현 — cold-start egress 갭.** 첫 `GET`은 **3종 모두 실패**했다: 6543/5432 = `ConnectionRefusedError`,
443 = `URLError`. 여기서 "egress 차단"으로 단정할 뻔했으나 앞뒤가 안 맞았다 — 프로덕션 앱은 KC에서 ODsay·
Kakao·KMA를 **443으로 정상 호출**하므로 443 아웃바운드 자체는 열려 있다. 게다가 `ConnectionRefusedError`는
타임아웃(방화벽 드롭)이 아니라 **DNS는 풀렸고 TCP가 능동 거부(RST)** 된 것. 컨테이너가 지금은 warm이니
`/rerun`(동기 재측정)을 때렸더니 **3종 모두 reachable**로 뒤집혔다. 즉 첫 all-fail은 **기동 직후 KC egress
네트워킹(NAT/메시)이 준비되기 전에 백그라운드 스레드가 측정한 아티팩트**였다. warm 5회 연속 재측정도 전부
reachable(connect RTT p50 ≈ 6543:5ms / 5432:5ms / 443:23ms, 첫 connect만 130~450ms 웜업 스파이크) —
서울↔서울 intra-region다운 수 ms.

**판정 = V2 PASS.** 6543/5432 도달 → **1순위(Supavisor 세션 모드 5432 직결·asyncpg 무설정) 채택**, 6543
transaction은 슬롯 소진 시 폴백(ADR-029 ⓑ·`store_postgres.py` 현행 그대로). 443도 도달하나 **Plan B(PostgREST
443)는 불필요**. `SELECT 1` 인증 쿼리 RTT는 DSN·비번이 필요해 이 no-secret 프로브 범위 밖 → **V3/V5(자격증명
단계)로 이월**. 겸사겸사 **V1 콘솔 재실측**도 확정: 무상 채널 등록 화면에 런타임 env 필드·시크릿 주입·볼륨·
stdout 로그 뷰가 **모두 없음** → ⓕ는 키 **굽기·private 이미지** 현행 유지(런타임 주입 전환 불가).

**앱에 남긴 실질 함의(신규).** cold-start egress 갭 → `PostgresUserStore` 풀을 **기동/import 시점에 eager
connect하면 첫 요청이 깨질 수 있다.** asyncpg 지연 연결 + 재시도로 두거나 readiness 이후 첫 연결이 되게 해야
안전하다. 무상태 읽기 앱(V1)엔 없던, DB 도입으로 새로 생긴 리스크다. 프로브 repo·KC 서비스는 측정 후 teardown.


## 2026-07-08 — E1-5 라이브 스모크: plan_route_schedule 실 ODsay — N=3/N=6 PASS(wave pacing으로 429 해소)

Phase E1(`plan_route_schedule`) 코드 완결(E1-0~E1-4, 480 green) 후 실 ODsay/Kakao로 라이브 검증.
쿼터 보호: 시나리오당 정확히 1회(N=3 일반 1회 + N=6+start/end 최악 1회), 반복 튜닝 없음. throwaway
계측 스크립트(비커밋)로 ODsay 호출 수·전체/matrix 단계 latency·순서·rationale을 측정했다.

### N=3 일반 (성수역·여의도역·잠실역, 앵커 없음) — **PASS**

- `status=ok`, `visit_order=['잠실역','성수역','여의도역']`, `total_travel_min=50`(feasible).
- `rationale`: "검토한 순서 3개 중 총 이동 50분으로 가장 짧아요 (차선 51분)." — 차선과 1분 차이라
  큐레이션이 촘촘함을 확인(alternatives 51·52분). display 블록 verbatim 정상.
- **ODsay 호출 5콜**(고유 좌표쌍 5) · **matrix 종료 후 timeline 추가 호출 0**(설계 불변식 라이브 재확인).
- 전체 latency **3724ms** / **matrix 단계 530ms** / geocode+체이닝 3194ms. ODsay 콜 latency p50 297·p95 528ms.
- **관찰(cold-start).** 전체 3.7s 중 매트릭스는 530ms뿐이고 **geocoding이 ~3.2s를 먹었다** — fresh 프로세스의
  cold TLS 핸드셰이크 + 역명별 SW8 재질의(ADR-022) 왕복이 겹친 값. warm(메모이즈·커넥션 재사용)이면 지오코딩
  ~85ms(ADR-011 실측)이라 sub-1s로 떨어진다. 즉 3.7s는 **cold-start 아티팩트**지 정상 상태 지연이 아니다
  (ADR-003/029 cold-start 리스크 계열). p99 3s 판정은 warm 실측이 필요.

### N=6 + start + end 최악 (6방문+신도림역+서울역) — **ODsay 429로 하드 실패(재현적)**

- 단일 `plan_route_schedule` 호출이 매트릭스에서 **최대 15콜(예산 16 이내)을 세마포어 4로 버스트** 발사 →
  ODsay 무료 Basic이 **`ODsay API error 429: Too Many Requests`(응답 봉투 레벨)** 반환. 시나리오를 30s 격리해
  단일 호출 worst case로 측정해도 **재현**됐다(연속 실행 아티팩트 아님).
- **이건 발견 8(2026-07-02, "부하 시 ODsay 429로 하드 실패")의 증폭이다.** 발견 8 결론 = 세마포어(4)는 순간
  버스트를 줄이나 무료 Basic의 **rate limit(시간당/짧은창 총량)** 은 안 푼다(KC 24콜 실측 라운드2·3 각 429=3).
  `review_schedule`은 단일 호출 fan-out이 보통 ~3구간이라 여유 있었지만, **`plan_route_schedule` N=6은 단일
  호출 15콜로 전 도구 중 fan-out 최대** → rate limit을 단발로 넘긴다. 게다가 이 429는 **HTTP 429가 아니라
  응답 봉투 code=429**라 `_get`의 재시도(ADR-010, HTTP status 기준)를 타지 않고 즉시 전파된다.
- **완화 옵션(미결정·설계 분기 → 사용자 판단):** ⓐ 매트릭스 예산 축소(K=2 또는 `MAX_MATRIX_CALLS`↓)로 N=6
  콜 수를 rate limit 아래로 ⓑ 봉투-429 백오프 재시도 추가(ADR-010을 봉투 code로 확장) ⓒ 매트릭스 fan-out을
  세마포어보다 강하게 스로틀(웨이브 간 간격) ⓓ 부분 실패 degrade(일부 leg 429 시 경고 후 진행, 발견 8 v1.2
  예고). ⓐ가 가장 단순하나 순서 품질과 트레이드오프. **E1은 코드 완결·N=3 검증까지, N=6 rate-limit 대응은
  별도 결정으로 이월**(ADR-030 트레이드오프 ⓒ 갱신).

### 해결 — wave pacing(burst 축소)으로 N=6 429 제거 (사용자 지시: 호출 수 축소보다 burst 축소 우선)

세마포어(OdsayClient 동시성 4) **위 레이어**인 `DeparturePlanner.matrix_legs`에 **wave pacing** 도입
(`matrix_wave_size`·`matrix_pace_seconds`·주입 sleep) — 고유 좌표쌍을 wave_size 단위 웨이브로 나눠
웨이브 안은 병렬, 웨이브 사이엔 간격(1.5s). matrix_legs는 `plan_route_schedule` 전용이라 review 등 기존
도구 무영향. 라이브 2차 재실행으로 파라미터를 실측 보정:

- **wave_size=8**(발견 8 KC "8콜 OK" 경험치) → **여전히 429.** 로컬에서는 **첫 웨이브 8콜 자체가 초과**
  (N=3 5콜은 통과 → 임계 5~8 사이). pacing이 발동할 기회 전에 첫 버스트가 걸림.
- **wave_size=4**(세마포어 폭 정렬 · 관측 안전버스트 5 아래) → **N=6 PASS.** 15콜을 4웨이브(4+4+4+3)·pace 3회로
  분산 → 429 소멸. `visit_order` 6곳 정상, timeline 13·calendar_suggestions 6, **timeline 추가 호출 0**(15콜=15).
  matrix 단계 6178ms(pace 3×1.5s 포함)·전체 9432ms — **burst 축소는 latency와 트레이드오프**(warm에서도 N=6은
  p99 3s 초과). 호출 수 축소(`MAX_MATRIX_CALLS`↓)는 **아직 불필요**(burst 축소로 해소) — 필요 시 후속.

### 부수 발견 — 첫 leg 거짓 '과거' (실 클럭 이중 read)

N=6 라이브가 `feasible=False` + 첫 leg "추천 출발 시각이 이미 지났어요" 오탐을 냈다. 원인 = `depart_eff`(기본
`_clock()`)와 `now`(`_clock()`)를 **각각 읽어** 실 클럭이 그 사이 수 µs 진행 → `depart_eff < now` → chain의
과거 판정 발동. **고정 클럭 테스트엔 두 값이 같아 안 잡힘**(라이브서만 발현). `now`를 한 번 읽어 depart 기본값
재사용으로 수정(`fix(service)`), advancing-clock 회귀 테스트 추가.

### 종합

- ODsay 총 소모 = **20콜**(N=3 5 + N=6 15, wave_size=4 재실행). 콜 latency p50 150·p95 508·max 566ms.
- **N=3·N=6 둘 다 PASS**(wave_size=4). timeline 추가 호출 0·콜 예산 트리밍(≤16) 라이브 재확인. 483 green·ruff clean.
- 스크립트는 스크래치패드 격리·비커밋(라이브 검증 안전 규칙). 토큰·키 미기록.
- **미결(관찰 이월):** N=6 latency(~9.4s, pace+cold-start) — warm 실측 + pace/wave 재튜닝 or `MAX_MATRIX_CALLS`↓ 검토.

## 2026-07-08 — D6 Track2 게이트: `plan_route_schedule` warm latency 재튜닝 (`MAX_MATRIX_CALLS` 16→8)

배포(D6 Track2 PlayMCP 재등록) 전 tool contract/UX audit + 최종 게이트 확인. 정적 게이트(pytest 491·ruff
clean·익명 6/auth 8 도구·계약 drift 0)는 통과했으나, **관찰 이월했던 N=6 latency가 게이트 블로커로 표면화**.

### 실측 — cold-start 제외, warm process, 서로소 fresh 좌표쌍

프로세스 예열(warm-up 1회 discard로 TLS/httpx 풀) 후, run마다 다른 좌표쌍(raw 캐시 마스킹 방지)으로 측정:
- **N=3**: 5/5 ok, mean 2.38s·max 2.55s → **p99 3s 통과**.
- **N=6**: 4/4 ok, **4.59·4.67·4.80·7.83s (mean 5.47·max 7.83)** → **p99 3s 실패**. 부수로 `용산역`·`교대역`은 전국
  중복명이라 unresolved 되묻기(0.1s, 올바른 계약 동작).
- avg 100ms는 전 도구 미달(라이브 4~15콜) = 기존 수용 리스크 → 결정 축은 하드 요건 p99 3s.

### 근본 원인 = wave pacing 바닥값

pacing = `(ceil(실측간선/wave_size=4) − 1) × 1.5s`. `edge_union`은 top-1을 예산 무관 항상 전량 포함
(`routing.py` `if idx > 0`). 예산 16 → N=6 유향 간선 합집합 15 → 4웨이브 → **4.5s pacing 바닥** → 3s 초과 구조적.

### 재튜닝 결정 = `MAX_MATRIX_CALLS` 16→8 (pace/wave 불변)

**pace(1.5s)·wave_size(4)는 안 건드림** — 좁히면 429 재발(봉투 429는 ADR-010 재시도 안 타 즉시 하드 실패).
대신 **예산 16→8**: 실측 간선을 top-1(5)~8로 줄여 **웨이브 4→2**(pacing 4.5s→1.5s). 콜 수도 15→5로 429 여유
동반. **주입 파라미터화**(`TripService(route_max_matrix_calls=8)`·하드코딩 금지) — 값은 실측 확정.

**설계 판단 — 8이 6을 지배**: N=6 top-1(앵커 시 최대 7간선)이 항상 포함돼 예산 5~8 모두 2웨이브(동일 pacing).
6은 pacing 동일한데 top-2 예산만 없애 순서 최적성만 나빠짐 → 사용자 폴백 "8 안 되면 6"을 반증하고 8 확정.

### 재측정 (repo 무변경 몽키패치) — 8 확정

`app.service._ROUTE_MAX_MATRIX_CALLS = 8` 몽키패치(service가 호출 시점 모듈 전역 read) + `OdsayClient.search_routes`
콜 카운트 래핑, warm N=6 × 4 fresh 세트:
- **mean 2.36s·p95/max 2.55s·min 2.17s·콜 5/run·4/4 ≤3s → PASS**(기존 16=4.6~7.8s FAIL 대비 ~2.4s 개선, 예측한
  2웨이브 제거와 일치).
- **tradeoff(문서 명시)**: N=6 앵커 무 top-1이 5간선이라 예산 8은 사실상 **top-1만 실측**(top-2/3 재랭킹 생략).
  top-1(하버사인 최적)은 항상 보존되나 N=6 실측 재랭킹은 haversine에 의존 = 수용된 "대안 평가만 축소"의 최대치.
  실증: 동일 세트가 예산 16(travel 95분)·8(95분) 동일 순서 — 이 케이스는 top-1이 이미 최적이라 품질 손실 0.

### 코드 반영 (TDD)

`app/service.py:279` 상수 16→8 + `TripService.__init__(route_max_matrix_calls=…)` 배선 + edge_union 호출부
`self._route_max_matrix_calls` 사용. 테스트: N=6 예산 증명 ≤16→≤8 갱신 + 주입 테스트(예산 16>8 실측 간선 증명)
추가. **492 green·ruff clean·계약 drift 0**(inputSchema/description/annotations 불변 — 내부 상수). pace/wave 불변.
측정 스크립트 3종은 스크래치패드 격리·비커밋(라이브 검증 안전 규칙).

## 2026-07-08 — D6 Track2 재등록 직전 외부 관점 최종 리뷰 → A-1/A-2 즉시 수정

재등록 제출 전, 프로젝트를 처음 보는 외부 리뷰어 관점(설계 의도 방어 금지·현재 결과물만)으로
**A. 심사 통과 리스크 / B. 제품·UX 리스크** 최종 리뷰를 수행. 코드 정독 + **SDK `list_tools()`가
실제 생성하는 스키마 덤프**를 근거로 판정. 결과 **Critical 0 · Major 10 · Minor 7 → GO**
(단 A-1/A-2는 제출 전 수정 강력 권고 → 즉시 수정, 커밋 `bf5a70b`).

### 발견 A-1 — pydantic 클래스 docstring이 inputSchema로 공개 유출 (신규)

입력 모델 `ScheduleEvent`·`RouteVisit`의 docstring이 스키마 `$defs.description`으로 그대로 나가
4개 도구(review/find_slot/sync/plan_route)의 공개 계약에 **"구글 캘린더 이벤트에 매핑"·API 필드
매핑 설명·"(ADR-012)"·"(ADR-030 ⓕ)"** 가 노출되고 있었다. 카카오 제출물에 구글 캘린더 매핑
문구는 오해·수정요청 소지. **맹점**: E1-6 audit의 "계약 drift 0"은 스키마 *불변성*만 검사했지
노출되는 *내용* 자체는 본 적이 없었다. 조치 = docstring을 공개 안전한 영문 한 줄로 교체, 내부
노트는 `#` 주석으로 이동 + "docstring은 inputSchema로 공개 노출 — 내부 참조 금지" 재발 방지
경고를 주석에 명기. (출력 모델 docstring의 outputSchema 노출은 Minor로 미조치 — 필요 시 동일 방식.)

### 발견 A-2 — description 1,024 한도: 문자 기준 통과·바이트 기준 3건 초과 (신규)

`plan_departure`/`review_schedule`/`plan_route_schedule` = 1,020/1,019/1,022자로 문서상 단위
("자")로는 통과지만 **UTF-8 바이트로는 1,030/1,061/1,066B로 초과**. 집행 단위는 미확인이고,
결정적으로 **R2에서 1,019자로 압축한 이후 버전은 재등록 없이 KC 재배포만 해서 현재 길이가
"정보 불러오기"를 통과한 실적이 없다**(2026-07-01 임시 등록본은 그 이전 짧은 설명). 조치 =
군더더기만 걷어내 **1,013/993/1,014B**로 압축 — 계약 의미·언제 호출/비호출·한국어 트리거·
테스트 검사 문구("briefing"·"calendar_suggestion"·"never invent"·"ask"·"first event"·
"`display`"+"verbatim" 등) 전부 보존.

### 검증 게이트

SDK 덤프 전수 검증: 익명 6/auth 8 유지 · 전 도구 desc ≤1,024B · 이름·설명·스키마에 kakao 부재 ·
스키마에 ADR·구글 문구 부재 · annotations 5종 불변 · inputSchema 구조 불변. **494 green·ruff clean.**
`fix(server):` 커밋 후 푸시.

### 리뷰 잔여 (미조치 — 우선순위 판단은 사용자)

- **A-4** 등록 구성(auth+KC+Supabase+kapi) e2e warm p99 미실측 — 지금까지 PASS 수치는 로컬 익명 경로.
- **A-8** MCP Inspector 점검 기록이 5도구 시절 — 8도구 auth 빌드로 재실행 필요.
- **A-3** avg 100ms 구조적 미달(기존 수용 리스크) — 반려 대비 해명만 정리.
- **A-5/A-6** cold-start 첫 호출 >3s·연속 테스트 시 ODsay 총량 429(발견 8) — 심사 채팅 테스트 시 유의.
- **B-1** auth 빌드 단일 등록이면 읽기 도구까지 OAuth 벽 — 익명 빌드 병행 등록(KC 인당 2대)은 제품 결정.
- **B-2** ODsay 장애·봉투 429가 raw 에러로 노출 — degrade는 발견 8 v1.2 예고 그대로 미구현.

## 2026-07-09 — D6 Track2 auth 8도구 라이브 배포·검증 (KC Git 소스 + PlayMCP)

**배포 방식 확정 = KC Git 소스 빌드(private repo).** 시크릿 주입 개통(ADR-029 2026-07-08b)으로
"이미지에 키 굽기" 강제가 풀리며 이미지(ghcr) 대신 **Git 소스**를 선택(사용자 확정) — KC가 private
repo `departure-planner-mcp`(Fine-grained PAT Contents:Read, 브랜치 `feat/route-planning`)의
`Dockerfile`을 자체 빌드. 이미지=코드만.

**KC env 실측 제약 → 분배.** 콘솔이 **시크릿 ≤5·환경변수 ≤10**만 허용 → 13키를 시크릿5(cipher·
JWT secret·OAuth client secret·kakao secret·DSN)+환경변수8로 나눔. 둘 다 컨테이너 env로 주입돼 앱은
동일하게 `os.environ` 읽음(차이는 콘솔 마스킹뿐). **포트 = KC가 "컨테이너 포트" 값을 `PORT` env로
주입**(Knative) → 8000/8080 무엇이든 일치만 하면 동작(권장 8080, Dockerfile ENV와 정렬).

**부트스트랩 순서(닭-달걀).** auth는 `PLAYMCP_REDIRECT_URI`(mcpId 종속) 없으면 부팅 거부 →
① 익명(키3)으로 먼저 띄워 엔드포인트 URL 확보 → ② PlayMCP OAuth 폼 입력 시 **PlayMCP가 Redirect
URI 발급**(`.../applied-mcps/65773741535198597/authorize/oauth:callback`) → ③ 13키 전부 넣고
재생성(KC는 수정 불가라 삭제+동일이름 재생성, URL 유지). base=`https://eonjenaga.playmcp-endpoint.kakaocloud.io`.

**라이브 E2E PASS.** OAuth 로그인 완주 · 무토큰 `/mcp` 401 · `/health` 200 · Supabase 토큰
저장(Fernet 암호문) · **`create_calendar_event`가 실제 톡캘린더 이벤트 생성**(전체 스택 관통).
sslmode=`require`로 부팅 시 Supabase 접속·스키마 생성 성공(DSN 검증 겸함).

**title-optional UX 수정(`9fe50d1`).** "약속 등록해줘"에 제목 되묻는 마찰 → `create_calendar_event.title`
inputSchema optional(required=[title,start]→[start])·서버 기본 제목("{place} 약속"). 재배포 후
request에 title 부재로 반영 확인. (확인 프롬프트 "등록할까요?"는 호스트 LLM 재량·description 넛지
발현이라 비결정적 — title 되묻기와 별개, 후속 판단.)

**PlayMCP listTools = 수동 입력.** OAuth 게이트라 PlayMCP "정보 불러오기"가 8도구 자동 조회 불가
(익명 캐시 6개에 머묾). 등록 화면이 **listTools JSON 직접 입력**을 요구(심사 리뷰어용). PlayMCP
정규화 포맷(각 노드 {type,description,anyOf,enum}·중첩 items/$defs 버림·annotations 제외)을 스크린샷으로
확인 → **`scripts/gen_playmcp_listtools.py`**로 코드에서 8도구 JSON 생성(배포 서버와 동일). 새 세션
재개 지점·잔여(A-4 warm/A-8 Inspector/unlink/보안/제출)는 PROGRESS D6 Track2 참조.
