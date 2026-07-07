# ADR — 언제나가(Eonjenaga) 설계 결정 기록

> 각 결정: 맥락 / 결정 / 근거 / 트레이드오프(또는 고려한 대안). 새 세션은 "왜 이렇게 했나"가 궁금하면 여기를 본다.

## ADR-001: 약손 → 이동 비서 피벗
- **맥락**: 선행 프로젝트 약손(복약 점검 MCP)이 완성·KC 배포까지 됐으나, ⓐ"정확한 약 이름"이 있어야만 동작하는 진입 마찰(약 이름 모르면 무용), ⓑPlayMCP에 거의 동일한 경쟁자("집안 약사", 도구 7개)가 더 포괄적으로 존재.
- **결정**: 약손은 **등록만 유지**(공모전 최대 2서버 허용)하고, 메인을 이동 비서로 피벗.
- **근거**: 이동 비서는 자연어 한 문장으로 마찰이 거의 0(LLM 강점과 궁합), 매일 쓰는 보편 수요, "도착 시각 역산"이라는 명확한 빈 시장. 약손의 MCP 패턴은 그대로 재활용 가능.
- **대안**: 약손에 기능 추가(역방향 조회 등) → 경쟁자 추격·이름 마찰 미해결로 기각. 영양제 피벗 → 데이터 장벽(건기식 API·상호작용 데이터 부재)으로 보류.

## ADR-002: ODsay 채택 + 무료 노선 (vs Google)
- **맥락**: 한국 대중교통 경로 API는 ODsay가 거의 유일(카카오모빌리티·네이버 Directions는 자동차만). 도착 역산 네이티브는 Google `arrival_time`뿐.
- **결정**: **ODsay(무료 Basic) 기본**. 카카오 로컬(지오코딩)·기상청(날씨)도 무료. Google은 미채택.
- **근거**: 무료·한국 대중교통 특화(정확한 경로/환승/요금)·약손식 "키 이미지 굽기" 배포와 호환. Google은 유료(결제계정)·한국 커버리지 불확실.
- **트레이드오프**: ODsay는 역산 네이티브가 없어 직접 계산해야 하고(ADR-004), 미래 시간대 배차를 반영 못 함(현재 기준 소요시간). 정밀도가 필요하면 Google Directions(`arrival_time`)로 **클라이언트만 교체**할 수 있게 추상화(`services/` 경계).

## ADR-003: 로컬 store(SQLite) 불필요 — 약손과 결정적 차이
- **맥락**: 약손은 식약처 정적 대용량 데이터(~93만 행)를 SQLite로 복제하고 핫패스는 DB만 조회했다(외부 호출 시 SLA 초과).
- **결정**: 언제나가는 **store/sync 없음.** 경로·날씨는 매 호출 라이브. 캐시 가능한 건 지오코딩(좌표 불변)뿐 → **인메모리 메모이즈(LRU)**.
- **근거**: 경로·날씨는 본질적으로 시변이라 사전 복제 불가. store를 두면 빌드시 DB 굽기·sync 파이프라인·prebuilt DB COPY가 따라붙어 마감(11일)에 불리. 산출물이 적을수록 좋다.
- **트레이드오프**: 핫패스가 라이브 4콜(지오코딩×2+경로+날씨)이라 p99 3s 위험 → `asyncio.gather` 병렬·콜별 timeout·지오코딩 메모이즈·graceful degradation(날씨 실패→None)으로 방어. ⚠️ 공식 기준은 **평균 100ms·p99 3s(필수)** — 평균 100ms는 외부 API 왕복상 비현실적이라 리스크로 명시(자주 쓰는 역/장소 좌표 정적 테이블 선반영 검토, 초기 실측 스파이크로 p99 확인·심사 해명 준비).
- **갱신(2026-07-06)**: Calendar-backed 확장(ADR-025)으로 **사용자 스토어**(OAuth 토큰 + opt-in 프로필)가 도입된다. 이 결정의 "store 없음"은 **계산 경로(경로·날씨·일정 내용)에 한정** — 라이브 계산은 여전히 비저장이며, 사용자 스토어는 별도 계층(UserStore)으로 이 결정과 충돌하지 않는다.

## ADR-004: 도착 시각 역산을 직접 계산
- **맥락**: 제품 핵심은 "도착 시각 → 출발 시각" 역산인데 ODsay에 역산 파라미터가 없다(소요시간 totalTime만 제공).
- **결정**: `추천 출발 = 도착시각 − 소요시간 − 여유시간`을 **engine 순수 함수로 직접 계산**.
- **근거**: API가 안 줘도 우리가 계산하면 됨. 역산 로직을 순수 함수로 두면 fixture 없이 집중 테스트 가능(격자변환·버퍼·순위와 함께 engine의 핵심).
- **트레이드오프**: (실측 정정) totalTime은 access·환승·egress 도보를 **포함**하지만 **시간 파라미터가 없어 미래 배차/막차/급행을 반영 못 함(평균값)** → 심야/저빈도 후처리(ADR-008) + 강한 디스클레이머("추천이지 보장 아님"). 시간 인지 정확도는 `subwayPathSchedule`로 v1.1.

## ADR-005: 도구 3개
- **결정**: `search_place`(모호성 해소) · `plan_departure`(메인 역산) · `get_weather`(단건 조회). PlayMCP 권장 3~10개 중 작고 깊게.
- **근거**: 약손의 "검색 1 + 메인 점검 1 + 단건 조회 1" 형태가 검증됨. `get_weather`는 `plan_departure` 내부 날씨 로직을 재사용(합성 증명)하면서 단독 호출도 가능.
- **대안**: `get_route`(역산 없는 순수 경로) 4번째 → v1 필수 아님, 시간 남으면 추가.
- **갱신(ADR-012)**: v1.1에서 `review_schedule`·`find_available_slot`을 더해 **도구 5개**로 확장(무상태·읽기전용 유지).

## ADR-006: 좌표·시간대 규약 고정
- **결정**: `PlaceRef.x`=경도·`y`=위도로 통일, 모든 좌표 swap은 클라이언트 경계 한 곳에서. 시간은 KST(Asia/Seoul), naive는 KST 간주.
- **근거**: ODsay(X=경도/Y=위도)·기상청(lat/lon)·카카오(x=경도/y=위도)가 제각각이라 swap 버그가 "조용한 오답 여행"을 만든다. 규약을 문서·테스트로 못박는다.

## ADR-007: 날씨는 "가산"이 아니라 "안내"
- **맥락**: 초기 설계는 비/눈 예보 시 여유시간을 +10~15분 가산했는데, ⓐ걷기는 날씨에 둔감(지도앱도 도보를 고정 속도로 둠) ⓑ대중교통은 시간표 기반이라 날씨가 분 단위로 직결되지 않음 ⓒ"비 올 때 평균 지연" 실측 데이터가 우리에게 없음.
- **결정**: 날씨를 **추천 출발시각 숫자에 더하지 않는다.** 기상청 예보(POP·PTY)는 `weather` 필드로 **정보 제공**만 하고, 비/눈이면 LLM이 "여유를 더 두세요"라고 **말로 안내**한다.
- **근거**: 근거 없는 분(分)을 지어내지 않는다(제품 안전 원칙). 버퍼의 모든 분이 설명 가능해진다(= base 현실오차 + 배차대기; ADR-014). 실제 지도앱도 대중교통에 날씨 가산을 하지 않는다.
- **트레이드오프**: 악천후 영향을 자동 정량화하지 못함 → 대신 정직한 안내 + 디스클레이머. (정량화하려면 실측 지연 데이터 필요 = v1 범위 밖.)

## ADR-008: 경로 큐레이션 + 시간대 후처리 (ODsay 시간 비인지 대응)
- **맥락**: ODsay `searchPubTransPathT`는 한 번 호출에 20여 개 후보(지하철만/버스만/혼합)를 주지만 **시간 파라미터가 없어** 심야·시간대 한정 노선도 그대로 섞여 나온다(실측: 낮 경로에 심야버스 N51 포함).
- **결정**: ⓐ 후보를 **최소시간(=추천)·최소환승·최소도보** 대표로 큐레이션(요건 B5 result 최소화). ⓑ 우리가 아는 `arrive_by` 시간대 기준으로 **심야버스(번호 N·`lane.type`)·저빈도(`intervalTime`/`checkIntervalTimeOverYn`) 노선을 후처리 제거·경고.** ⓒ mode 라벨로 LLM이 사용자 선호("버스만"·"환승 없이")에 매칭.
- **근거**: route search가 시간을 몰라도 **우리는 도착 목표 시각을 알므로** 그 위에 시간 정합성 필터를 얹을 수 있다. 선호 해석은 LLM 몫(무상태) → 언제나가는 라벨 단 후보만 제공.
- **트레이드오프**: 막차·급행 정확 판정은 여전히 불가(평균값 한계) → 디스클레이머. **v1.1**에서 지하철은 `subwayPathSchedule`(시간표 기반)로 진짜 시간 인지 정확도 확보. 선호 입력 파라미터(`mode`)는 기본 응답이 이미 모드 다양해 v1 보류.

## ADR-009: 장소 해소 = 타입필터 → base名 exact → 좌표 클러스터링 → 판정
- **맥락**: 카카오 키워드 검색은 역을 **호선별로 쪼개** 반환하고("신도림역 1호선"/"2호선") 상가("신도림역약국")도 섞는다. 약손에서 가져온 "정규화 exact 유일" 규칙은 정확히 "신도림역"인 문서가 없어 **모든 역 질의가 unresolved** 되는 게 로컬 HTTP 스모크에서 드러났다.
- **결정**: 4단계 — ⓐ **타입 필터**(query가 "역"으로 끝나고 SW8 후보 있으면 SW8만 — 상가는 역과 같은 좌표라 클러스터링으로 못 떼므로 필터가 **먼저**). ⓑ **base名 exact**(SW8명 "{역명} {노선}"에서 노선 떼어 query 정확 일치 — 도림천역·인천시청역 제외). ⓒ **좌표 클러스터링**(같은 base名을 반경 **1km** 단일연결로 묶음). ⓓ **판정**(군집 1개→대표=클린 base名+중심좌표로 단일특정 / 2개↑→임의선택 금지하고 군집별 대표로 되묻기).
- **근거(실측 캘리브레이션)**: 동일역 호선 분산 최대 **450m**(서울역 공항철도~경의중앙선), 강남 146m. 전국 동명역은 ≥30km(시청역 서울/대전/부산). 그 사이 어디든 안전 → 1km. 같은 base名만 클러스터링하므로 오병합 위험 없음. "신도림역 1·2호선을 한 역으로 통합"은 **물리적 동일 지점이라 임의 선택이 아님** → 안전 원칙 위배 아님. 멀리 떨어진 동명(시청역)만 되묻기.
- **트레이드오프**: 대표 좌표는 호선 중심점(개찰구별 차이 무시 — 경로엔 무해). `PlaceRef.category` 추가(카카오 `category_group_code`). 비역 일반 질의는 일반 스코어링 폴백(단일특정 없음). "역" 접미 없는 역명("강남")은 모호로 되묻기(안전 우선).

## ADR-010: 4xx 중 429·408은 일시적 오류로 재시도
- **맥락**: 클라이언트 `_get`은 4xx(<500)를 일괄 영구 오류로 보고 즉시 전파했다. 스모크에서 짧은 간격 과호출로 KMA가 **429 Too Many Requests**를 반환했고, 이게 영구 오류로 처리돼 `_safe_weather`에 삼켜져 **weather=null**(지평 밖과 구분 안 됨)이 됐다.
- **결정**: 세 클라이언트 모두 429(과호출)·408(타임아웃)은 **지수백오프 재시도** 대상에서 제외하지 않는다(`status not in (408, 429)`). 나머지 4xx는 그대로 영구 전파.
- **근거**: 429는 본질적으로 일시적(throttle) — 잠시 후 회복(직접 진단: 첫 재시도 200). 백오프 재시도가 정석. 일일 quota 소진은 max_retries 후 전파되어 날씨만 None 강등(경로는 정상).
- **트레이드오프**: 재시도가 핫패스 지연을 늘릴 수 있으나(실측 get_weather 447ms) SLA 3s 이내. 지속 throttle 시 디스클레이머 없이 weather=None — 지평 밖과 응답상 구분 안 됨(v1.1에서 사유 구분 검토). → 핫패스 재시도 폭증은 ADR-011로 격리.

## ADR-011: 날씨 호출 timeout 격리 — 핫패스 예산 vs 단독 끝까지
- **맥락**: `plan_departure`는 경로(핵심)와 날씨(best-effort, ADR-007)를 `gather` 병렬한다. 스모크에서 KMA가 느리거나 429 재시도하면 **best-effort 날씨가 핫패스 전체를 SLA(p99 3s) 코앞까지 끌었다**(실측 2750ms). 날씨는 실패해도 None 강등이 허용되는데도 경로 반환을 지연시킨 게 결함.
- **결정**: ⓐ KMA 클라이언트의 `max_retries`·`timeout`을 **호출 맥락별 주입**(하드코딩 금지). ⓑ **핫패스 날씨**: 재시도 0회 + httpx `connect 1.0s/read 1.8s` + `asyncio.wait_for(2.0s)` 전체 예산 — 초과 시 `weather=None` 강등. ⓒ **단독 get_weather**: 날씨가 주문 자체라 강등 금지 → 예산 컷 없음 + 재시도 유지 + httpx `read 4s`. ⓓ `gather(return_exceptions=True)` + 경로/날씨 독립 처리 — 날씨가 timeout/예외로 죽어도 경로는 살아 반환, 경로 실패만 전파.
- **근거(예산 역산, 실측 n=20 콜드)**: 지오코딩 콜드 2콜 병렬 p95 **85ms** + ODsay 단발 p95 **527ms** + 직렬·파싱 오버헤드 **83ms** = 695ms. 3000 − 695 − 마진 ≈ **2000ms**. 날씨는 ODsay와 병렬이라 ODsay 차감은 보수적 중복 → 실제 총지연 ≈ 지오코딩85 + max(ODsay527, 날씨≤2000) + 오버헤드83 ≈ **2168ms**로 SLA에 ~830ms 여유(n=20 꼬리·KC 컨테이너 느림 흡수). 건강한 KMA 단발 ~900ms < 2000ms라 평소엔 날씨 성공.
- **트레이드오프**: httpx timeout(단발)과 wait_for(전체 예산)은 역할이 달라 둘 다 둔다 — 1콜이라 거의 겹치나 재시도/다단계 호출 대비. 지속 throttle 시 핫패스 날씨는 None(디스클레이머만), 단독은 느려도(실측 1746ms) 반환. 예산·timeout은 모두 주입 파라미터라 KC 실측 후 조정 가능.
- **갱신(2026-07-03)**: MCP stdio 라이브 검증에서 KMA가 연속 호출 시 첫 호출 429(과호출)를 거의 매번 반환 → 핫패스 날씨가 즉시 `unavailable` 강등됐다. **핫패스 재시도 0→1**(ADR-013 ⓑ "재시도 0 유지"를 실측으로 갱신). 실질 SLA 가드는 예산(`wait_for 2.5s`)이라 재시도가 예산을 넘으면 기존과 동일하게 강등 → **SLA(p99 3s) 불변**, 재시도 1회는 순수 upside(첫 ~0.5s + 백오프 0.5s + 재호출 ~0.5s < 2.5s).

## ADR-012: 일정 시간 최적화 매니저 — 이벤트 소스/엔진 분리 + 단계적 OAuth
- **맥락**: 제품 목표가 단순 "언제 출발"에서 **AI 일정 매니저**(하루 일정→이동 포함 타임라인·빈 시간)로 확장. 핵심 가치는 길찾기가 아니라 **일정 위 시간 최적화**(지도앱·LLM 단독 불가). 구글 캘린더가 자연스러운 입력원이나, 캘린더=OAuth+개인정보+상태라 CRITICAL "무상태·무인증"과 충돌.
- **결정**: **이벤트 "소스"와 최적화 "엔진"을 분리한다.** `일정 읽기(소스) → planning engine(순수) → 추천`. 엔진·도구는 이벤트 출처를 모른다 → 같은 엔진이 세 소스에 재사용: ⓐ익명(LLM이 사용자에 입력 요청) ⓑ호스트 캘린더MCP가 `events` 인자로 전달(지금) ⓒ본선=우리 서버 Google OAuth(PlayMCP가 OAuth 지원: 콜백 `/applied-mcps/{mcpId}/authorize/oauth:callback`, 제3자 제공 동의). **지금은 무상태·무OAuth로 출하**, 본선에 `GoogleCalendarClient`+OAuth만 얹음(엔진/모델/응답 불변).
- **근거**: 듀얼모드 UX(익명/연결)는 OAuth를 우리가 안 해도 동일하게 성립(소스만 다름). 무상태·구글 민감범위 심사(수주)·7/7 마감 회피. 도구는 `events?` 옵션 — 없으면 `status=need_events`로 호스트가 채워 재호출. `ScheduleEvent` 필드는 구글 캘린더(summary/location/start/end) 매핑 명명 → 본선 fetch 직결.
- **범위**: v1.1=`review_schedule`(이동 포함 타임라인)·`find_available_slot`(빈 시간). 둘 다 순수 엔진 `engine/itinerary.py`(reverse_departure·compute_buffer 재사용) + service 오케스트레이션(다구간 병렬·지오코딩 메모이즈 ADR-003). `suggest_meeting_place`(카테고리 검색)는 v1.2.
- **트레이드오프**: 다구간=다중 콜 → 전부 `asyncio.gather` 병렬 + 메모이즈로 SLA 방어. 경로 하드오류(quota/auth)는 plan_departure처럼 전파(무경로=음수code는 graceful None) — 일부 leg 실패 시 부분 타임라인 degrade는 v1.2 검토. 서버 OAuth는 무상태 해제·토큰저장이라 본선 전까지 보류.
- **갱신(2026-07-06)**: 1차 provider를 실측 검증된 **톡캘린더 REST**로 변경(장소·좌표 포함 확인 — `RESEARCH-talkcalendar.md` §6). 이벤트 공급은 provider 독립 추상화(`CalendarSource`/`CalendarClient`, 1차 구현체 `KakaoTalkCalendarClient`)로 일반화 — ADR-024. Google Calendar는 미검증 후보 provider로 강등.

## ADR-013: 날씨 조회 사유 구분(weather_status) + 핫패스 예산 재조정
- **맥락**: 라이브 테스트(2026-07-01, Claude Code 연결)에서 `plan_departure`를 동시에 여러 개 호출하면 예보 지평 내인데도 일부 응답 `weather`가 `null`이 됐다(6개중 2개·8개중 1개, 단독/4개는 정상). ADR-011의 핫패스 강등(재시도 0 + 짧은 예산) 발현이나, `_safe_weather`가 **일시 실패(timeout·API 오류·예산 초과)와 지평 밖(슬롯 없음)을 둘 다 `None`으로 반환**해 호스트 LLM·사용자가 "왜 없는지"를 알 수 없었다 — ADR-010/011이 "v1.1에서 사유 구분 검토"로 남긴 과제를 이번 테스트로 재현·정량화.
- **결정**: ⓐ `WeatherStatus`(`available`/`out_of_horizon`/`unavailable`) 도입, `DeparturePlan`·`WeatherResult`에 `weather_status` 노출. `_safe_weather`는 튜플 `(WeatherInfo|None, WeatherStatus)` 반환 — 정상+슬롯 없음=`out_of_horizon`(확실히 없음, 날조 금지), 예외/예산 초과=`unavailable`(재시도 가능), 조회 자체를 안 함(장소 미특정)=`None`. ⓑ 핫패스 예산 재조정: httpx `connect 1.0→1.5s`(동시 cold connection 대비), `wait_for 2.0→2.5s`(SLA 잔여 ~830ms 내). 재시도는 **0 유지**.
- **근거**: "근거 없으면 단정 안 한다" 원칙의 완성 — 확실히 없음(지평 밖)과 모름(일시 실패)을 응답상 구분해야 호스트가 재시도/안내를 판단한다. 필드 **추가**라 하위호환(기존 `weather` 계약 불변), enum 문자열 1개라 응답 크기 영향 미미. 예산 상향은 실측이 아직 없어 보수적으로만(값은 모두 주입 파라미터라 KC 실측 후 재튜닝).
- **트레이드오프**: `budget 2.5s`는 SLA(p99 3s) 여유를 다소 잠식(지오코딩85+오버헤드83+날씨2500 ≈ 2668ms, 여유 ~330ms) → **KC 실측으로 검증 필요**. 예산 내 재시도는 지연 스파이크 시 첫 시도가 예산을 소진할 위험이라 실측 전까지 보류. 사유 구분은 됐으나 실패율 자체를 낮추는 건 여전히 튜닝·실측 과제.

## ADR-014: 배차대기 버퍼 — ODsay intervalTime으로 버퍼를 배차간격 인지로 (B2)
- **맥락**: 경쟁 리서치의 "실시간 인지"를 무상태 안에서 실현할 지점을 grilling으로 좁힌 결과(2026-07-03). ODsay `totalTime`은 도보·차내 이동만 담고 **승차 대기(배차)가 0**인데(실측), 기존 버퍼의 `per_transfer(환승×3)`는 "환승 도보·대기"를 뭉갠 값이라 **환승 도보를 이중계산**(도보는 이미 totalTime의 walk subPath에 포함)했고, "배차 miss"는 base에 뭉개져 노선별 배차 차이를 무시했다. ODsay는 `intervalTime`(배차간격)을 subPath 레벨에 **버스·지하철 모두** 준다(실측: 버스 G9311=60·관악02-2=10, 지하철 경의중앙=15·2호선=5) — 우리가 버리던 정보.
- **결정**: 버퍼를 **base(발권·승강장·현실오차, 배차 무관) + 배차대기(headway)**로 재정의. 배차대기 = 승차마다 `intervalTime` 기반 — **첫 승차=배차 전체**(놓치면 통째 다음 차)·**환승 연결=절반**(부분 대기)·**임계값(10분) 미만은 base가 흡수해 0**·**leg당 상한(15분)**(초과분은 버퍼 아닌 `note` "시간표 확인 권장"). `per_transfer`는 제거(이중계산 해소)하되 배차 정보 없는 호출(itinerary 빈틈)엔 폴백으로만 유지. 노출은 기존 `note`·`buffer_breakdown["headway"]` 재활용 → **출력 스키마 불변**. 적용 범위 = `plan_departure`만(itinerary의 LegInput/GapInput은 배차 데이터가 없어 폴백, 배차 note도 그쪽은 끔).
- **근거**: "버퍼의 모든 분(分)이 설명 가능해야 한다"(ADR-007) 원칙 강화 — "배차 miss"를 노선별 실제 배차로 근거화. 첫차만 조절 가능(나가는 시각으로 열차에 맞춤)·환승은 조절 불가라 first=full/transfer=half 비대칭이 현실과 부합. 임계값·상한은 고빈도 과보정(2호선 5분)과 극단 저빈도 폭주(60분 버스)를 동시에 방지. 스키마 불변이라 PlayMCP 재등록 없이 KC 재배포만으로 반영 → 마감(7/7) 흐름 무영향.
- **트레이드오프**: 자주 오는 환승은 이제 base만(기존 8→5분)이라 추천이 다소 늦어짐(2호선 환승 대기 기댓값 2.5분은 base가 흡수한다는 판단). 배차대기는 **확률적**(놓칠 위험의 기대/보수 마진)이지 특정 열차 정합이 아님 → 정확한 "몇 시 열차"는 지하철 시간표 `subwayPathSchedule`(B3, 심사 후). itinerary는 당분간 배차 비인지(폴백).

## ADR-015: 폴백 suffix 승격 — 수식어가 앞에 붙는 공식 명칭 해소 (발견 11)
- **맥락**: PlayMCP AI 채팅 테스트(2026-07-03)에서 "지금 양천도서관 날씨"가 unresolved("정확한 위치를 찾을 수 없다"). 카카오 정식 명칭이 **"서울특별시교육청양천도서관"(수식어가 앞)** 이라 exact가 실패하고, 일반 폴백은 설계상 confident를 절대 주지 않았다(ADR-009 트레이드오프). 게다가 되묻기 1순위가 prefix 매치인 **"양천도서관 주차장"(파생 시설)** — prefix(0.8) > substring(0.6) 순위 탓. 관공서·도서관·병원 등 "수식어+시설명" 공공시설이 광범위하게 걸리는 패턴이라 심사 리스크.
- **결정**: ⓐ 스코어에 **suffix 단계(0.9, exact와 prefix 사이)** — 정규화 name이 query로 끝나고 **원본에서 붙어 있을 때만**("…교육청양천도서관"). 띄어진 꼬리 토큰("롯데시네마 신도림" = 다른 업소의 지점·위치 표기)은 suffix로 치지 않고 substring으로 강등. ⓑ **폴백 승격** — 최상위가 suffix 매치이고 점수>0 후보 **전부가 한 군집(1km)** 이면 최상위 후보 **그 자체(이름·좌표, 중심점 아님)** 로 단일특정. 그 외(최상위가 prefix/substring이거나 다군집)는 기존대로 되묻기.
- **근거**: 한국 명명 규칙 — 공식 명칭의 수식어는 앞에 **붙여** 쓰고(서울특별시교육청○○), 파생 시설·지점 표기는 뒤에 **띄어** 온다(○○ 주차장, 롯데시네마 ○○). "질의로 끝나는 붙은 이름 + 점수 후보 전원이 사실상 같은 곳"이면 근거 있는 단정 — 임의 선택 금지 원칙 위배 아님. 라이브 검증: 양천도서관→confident(get_weather available), 신도림역·강남역·시청역(되묻기)·신도림(되묻기) 기존 동작 불변.

## ADR-016: 도구 응답 표현 강화 — path_summary·labels·timing_summary·날씨 조건부
- **맥락**: `plan_departure` 응답이 mode·소요·환승·요금·버퍼 수치만 담아, 호스트 LLM이 "어느 역에서 어느 노선을 타는지", "왜 이 시각에 나가야 하는지", "이 대안이 최소시간인지 최소환승인지"를 재구성하기 어려웠다. 또 응답 크기 최소화 기조(CLAUDE.md)에서 **맑고 평범한 날씨까지 항상 붙는 건 잡음** — 날씨는 가산 아닌 안내(ADR-007)라 특이할 때만 가치가 있다. ODsay `subPath`의 leg 상세(노선명·승하차역)를 집계 후 버리고 있던 것도 근거 낭비.
- **결정**: RouteOption에 4종 표현 필드 추가(스키마 확장, 하위호환). ⓐ **path_summary** — 대중교통 leg를 "승차 -[라벨]- 하차"로 이어붙인 한 줄(환승 연결은 승차역 생략, 도보로 정류장이 바뀌면 " → "로 끊음). 라벨: 지하철=ODsay `lane.name` 그대로(예 "수도권 2호선"), 버스="버스 {busNo}"(대안 여럿이면 `·`로 최대 3개). odsay_client에서 생성, RouteInput→RouteOption로 전달. **path_summary는 RouteInput frozen 동등성에 참여** — 집계값(소요·환승·도보)만 같고 실제 경로가 다른 후보의 과잉 dedup(curate_routes)을 해소하려는 의도된 개선. ⓑ **labels** — curate_routes가 대표별 `fastest`/`fewest_transfers`/`least_walking`을 함께 반환(한 경로가 여러 카테고리를 겸하면 라벨 복수, dedup 유지). rank/recommend는 불변. ⓒ **timing_summary** — "{도착} 도착 - 이동 {소요}분 - 여유 {버퍼}분({분해}) = {출발} 출발"(자정 넘김이면 출발 앞 "전날"). 순수 헬퍼 `schedule.timing_summary`로 분리, **기존 recommended_departure/buffer_min을 그대로 표시**(재계산 금지 — 어긋나면 안 됨). ⓓ **날씨 조건부**: `forecast.is_notable_weather`(강수 PTY 1~4 · POP≥60 · 기온≥33 or ≤-12)가 아니면 plan_departure는 `weather=None`+`weather_status=unremarkable`(신설). 공유 지점 `_safe_weather(notable_only=)`에서 처리하되 **get_weather는 항상 False**라 필터하지 않는다(날씨가 주문 자체).
- **근거**: "버퍼의 모든 분이 설명 가능해야 한다"(ADR-007)의 표현판 — timing_summary가 역산(도착−이동−여유)을 문장으로 노출해 근거를 자명하게. path_summary/labels는 이미 계산·조회한 정보의 재활용(추가 외부 콜 0)이라 SLA 영향 없음. 날씨 생략은 응답 크기·잡음을 줄이면서 "특이할 때만 안내"라는 정보 가치와 정렬. 임계값·산식·라벨 문자열은 순수 함수로 분리해 정확한 단위 테스트로 못박음.
- **트레이드오프**: 지하철 라벨을 `lane.name` "그대로" 두어 "수도권 2호선"처럼 지역 접두가 남는다(가독성 대신 무변형·안전 우선 — 접두 제거는 신분당선 등 예외 규칙을 낳음). path_summary가 dedup 동등성에 참여해 이전보다 대안이 덜 합쳐질 수 있으나(대표 최대 3개 상한은 유지) 이는 의도. 날씨 임계값(60/33/-12)은 국내 기준의 러프한 근사라 KC 실측·피드백으로 재튜닝 대상. itinerary(review_schedule/find_available_slot)의 leg에는 표현 필드를 붙이지 않았다(스코프는 plan_departure) — 필요 시 별도 확장.
- **트레이드오프**: 공백 포함 공식 명칭("서울특별시교육청 양천도서관"처럼 띄어 쓴 경우)은 승격 못 받고 되묻기 — 현행 유지라 손해 없음. 1km 군집 내 다른 suffix 장소가 최상위를 뺏으면 오해소 가능하나 좌표 오차 ≤1km라 경로·날씨(KMA 격자 5km) 영향 미미. 최초 구현이 "신도림"→"롯데시네마 신도림" 오단정 회귀를 냈고 라이브 스윕이 적발 — 띄어짐 구분으로 해소(테스트 가드 추가).

## ADR-017: 비서 브리핑 필드 + calendar_suggestion(호스트 오케스트레이션 모델)
- **맥락**: PlayMCP AI 채팅 실측에서 호스트 LLM은 도구 응답의 **구조화 필드는 항목 나열(데이터 시트)** 로 렌더링하지만, **서버가 준 한국어 문장(note·timing_summary)은 거의 그대로 인용**했다. 응답이 "지도앱 데이터 시트"처럼 발화돼 "AI 일정 비서"라는 정체성(길찾기가 아니라 일정 위 시간 최적화, ADR-012)이 살지 않는 게 문제. 또 추천 출발시각·빈 시간을 사용자가 **캘린더에 넣고 싶어도** 우리는 무상태·읽기전용이라 직접 등록할 수 없다.
- **결정**: ⓐ 도구 응답에 **`briefing`(비서 문장) 필드**를 추가하고, 순수 함수 4종(`engine/briefing.py`: `departure_briefing`·`itinerary_briefing`·`slot_briefing`·`weather_briefing`)으로 조립한다. 호스트가 "briefing을 거의 그대로 인용, 이어서 상세"하도록 서버 `instructions`·도구 description으로 유도. **모든 수치·시각은 기존 필드 값 그대로**(재계산 금지 — timing_summary와 동일 원칙), 톤은 존댓말·2~3문장·조사-중립(동적 장소명 뒤 조사 금지: "{이름} 도착 기준"·"{A} → {B} 구간"). "빠듯함" 등 새 지표는 발명하지 않고 기존 `feasible`(실현 불가=겹침/과거)만 근거로 삼는다. ⓑ **`calendar_suggestion` 모델**(title·start·end·location·memo)을 `plan_departure`에 실어, 세션에 캘린더 도구가 있으면 호스트가 이벤트/알림 등록을 제안할 **재료**를 준다. **서버는 등록하지 않는다** — 캘린더 등록은 호스트+캘린더 도구의 몫. `briefing`은 근거가 있는 케이스에만(recommended·이동 구간·슬롯·weather 있을 때) 채우고, 없으면 None(기존 message/구조화 필드가 사유를 설명).
- **근거**: 호스트의 실제 인용 행동을 활용해 "정보 정확성(구조화)"과 "비서다운 발화(문장)"를 **한 응답에 병존**시킨다. 순수 함수·스키마 확장(하위호환)이라 엔진/외부 콜 불변 → SLA·PlayMCP 재등록 영향 없음(KC 재배포만). calendar_suggestion은 ADR-012의 "이벤트 소스와 최적화 엔진 분리"를 **출력 방향으로 연장** — 우리는 계획을 만들고, 등록(부수효과)은 소스/호스트에 위임해 무상태·읽기전용을 지킨다.
- **트레이드오프**: 서버가 문장을 고정하면 표현이 획일화되고 호스트의 자유도가 준다 — 대신 짧게(2~3문장) 유지하고 구조화 필드를 그대로 병행해 호스트가 재구성·의역할 여지를 남긴다. 문장이 늘어난 만큼 응답 크기가 소폭 증가(브리핑은 상한 있는 몇 문장이라 미미). "kakao"·특정 캘린더 제품명은 instructions·description에 노출 금지(PlayMCP) — 일반화된 "calendar tool"로만 안내. **본선**에서는 서버 내 캘린더 API 통합(우리 서버 OAuth)으로 제안을 넘어 실제 등록까지 확장 예약(무상태 해제 시점).
- **갱신(2026-07-06)**: "서버는 등록하지 않는다"는 **읽기 도구(review_schedule 등)에 한정**된 원칙으로 재확인. Calendar-backed 확장(ADR-025)에서 **쓰기 전용 도구**(`create_calendar_event`·`sync_travel_blocks`)가 별도 신설되어 사용자 명시 요청 시에만 실제 등록을 수행한다 — `calendar_suggestion`이 제안 재료를 주는 역할 자체는 불변, 실행 주체만 호스트에서 전용 도구로 이동.

## ADR-018: 역 승격 폴백 (동네명 → 지하철역 앵커)
- **맥락**: PlayMCP R1 실측(2026-07-04, `docs/RESEARCH-talkcalendar.md`)에서 호스트 LLM은 캘린더 일정의 **제목에서 place를 추출**해 넘긴다("신도림 약속"→`place="신도림"`) — 캘린더 MCP의 GetEvent가 location을 반환하지 않음이 확정됐기 때문(제목이 유일한 장소 공급원). 동네 이름은 기존 파이프라인(ADR-009/015)에서 단일특정 실패 → review_schedule에선 해당 구간 이동 계산이 조용히 빠진다. 대중교통 도메인에서 동네명의 자연스러운 앵커는 그 역이다.
- **결정**: `match_place`에 **최후 폴백 "역 승격"** 추가 — 핵심 파이프라인이 confident에 실패한 경우에 한해, 후보 중 지하철역(SW8)에서 ⓐ base名이 정확히 "{질의}역"(신도림→신도림역·강남→강남역), 없으면 ⓑ 역명이 질의로 시작하는 확장(홍대→홍대입구역, **확장 후보의 역명이 유일할 때만** — 신대방/신대방삼거리 오병합 차단)을 보고, 그 역 후보들이 **좌표 군집 1개**로 모일 때만 승격한다. 성공 경로(confident)·되묻기 판정 로직은 불변(핵심 파이프라인은 rename만). 승격 결과 PlaceRef 이름이 "신도림역"으로 응답에 드러나 **가정이 공개**된다.
- **근거**: "임의 선택 금지"(CRITICAL)와 양립 — 승격은 후보가 물리적으로 한 역일 때만, 다지역 역명(시청→서울·대전 시청역)은 군집 분산으로 자동 차단돼 되묻기 유지. 단정이 아니라 **이름으로 노출되는 가정**이라 사용자가 즉시 교정 가능. 폴백 위치라 기존 판정 회귀 없음(테스트 가드 19종).
- **트레이드오프**: 광역 지명인데 후보에 특정 역 하나만 있는 예외적 셋에서는 과승격 가능(후보가 카카오 검색 상위라 실제 위험 낮음 — 실측 재튜닝 대상). 기존 테스트 2개의 리터럴 단언이 의도적으로 뒤집힘(신도림+역 후보 → 이제 되묻기 아닌 승격) — ADR-015의 정신(파생시설·꼬리 토큰 오단정 금지)은 유지: 승격 대상은 역뿐이라 "롯데시네마 신도림" 오단정 가드는 오히려 강화.

## ADR-019: 자기완결 display 블록 (review_schedule) + 예선 "단독 사용" 기준
- **맥락**: R1 실측 — 호스트가 구조화 타임라인을 재조립하며 발화 구조가 무너지고(이동 정보가 일정 아래 평면 나열), 두 MCP 체이닝은 발화 단어에 민감해 불안정("일정 정리/브리핑"은 캘린더 도구가 선점, "출발" 계열에서만 우리 도구 도달). 이에 **예선 기준을 "우리 MCP 단독으로 완결된 하루 동선 브리핑"으로 재설정**(사용자 결정) — 캘린더 연동은 부가 가치, 직접 API 연동은 본선. 개입 사다리 ③(display)의 채택이다.
- **결정**: `Itinerary.display: str|None` — 서버가 **완제품 마크다운 블록**을 생성한다: 헤더(📅) + 리드 문장(`itinerary_briefing` 재사용) + 이벤트별 번호 블록(제목 헤더 + 출발/예상 도착/이동/여유 + ⚠️note 승계) + "✅ 오늘 핵심"(최장 구간·그 출발시각·빠듯 경고·위치 미특정, 전부 기존 필드 파생) + "⚠️ 참고"(기존 disclaimer 그대로). 신규 순수 엔진 `engine/display.py`(이모지는 display 한정 — briefing의 무이모지 계약 유지, 조사-중립 계승). instructions는 "display가 있으면 **그것만 verbatim 출력**(briefing 포함됨)"으로 briefing 인용 규칙보다 우선시킨다. 부록으로 설계했던 라인 배열(timeline) 대신 **단일 블록**을 채택 — 호스트가 재조립할 조각 자체를 없앤다.
- **근거**: ADR-016(문장 재료)·017(briefing)에서 검증된 "서버 생성 발화" 방향의 완성형. 모든 수치는 기존 필드의 산술 파생만(예상 도착=arrive_by−buffer_min=출발+이동시간, timing_summary와 동일 원칙 — 새 지표 발명 금지). 추가 외부 콜 0, 옵셔널 필드(하위호환)라 PlayMCP 재등록 불필요·KC 재배포만. 블록 전체를 exact-string 테스트로 고정.
- **트레이드오프**: 구조화 items와 display의 내용 중복으로 응답 크기 증가(후속 질문 대응을 위한 병존의 대가). 표현 고정으로 호스트 자유도 감소(구조화 필드 병행으로 완화). 스코프는 review_schedule 한정 — plan_departure는 path_summary/timing_summary+briefing이 이미 커버, find_available_slot은 briefing이 담당(필요 시 확장). 사이 빈 시간 불릿은 ItineraryItem에 `end`가 없어 보류(모델 확장은 별도 결정).

## ADR-020: R2 display 타임라인 재설계 — 시간순 행·조건부 참고 조언·ODsay 표기 푸터 강등
- **맥락**: R2 실측(2026-07-06, 재배포 digest f1fbb24e)에서 ADR-019 display 블록은 verbatim 출력됐으나, 이벤트별 **번호 블록** 구조라 **출발 시각이 각 블록 하위 불릿에 숨어** "지금 당장 언제 나가야 하는지 감이 안 잡힌다"는 피드백을 받았다. 또 "⚠️ 참고"가 정적 disclaimer 한 줄뿐이라 러시아워·긴 배차 같은 **그날 실제 조건**을 반영하지 못했고, 본문 곳곳의 "경로 정보 powered by ODsay"가 브리핑 발화를 어수선하게 했다. 방향은 사용자 AskUserQuestion으로 확정 — 타임라인 vs 표 vs 현행 개선 중 **타임라인**, ODsay 표기 제거 vs 강등 중 **강등**.
- **결정**: `engine/display.py`를 재작성해 번호 블록을 **시간순 타임라인**으로 바꾼다. 각 구간을 `- HH:MM 🚶 출발 …` 행 + (⚠️note) + `- HH:MM 📍 이벤트 …` 행의 단일 섹션으로 이어 붙여 **출발 시각을 최상위 행으로 끌어올리고**, 별도 "예상 도착" 행은 제거한다(이벤트 행 시각이 도착 목표를 담당). "⚠️ 참고"는 **조건부 정보성 조언을 불릿화**한 뒤 정적 disclaimer를 마지막에 둔다 — ⓐ **러시아워**(주중 07:00–09:00·17:30–19:30 창과 leg 구간 [출발, 도착]이 겹치면 "출퇴근 혼잡 시간대 이동이 있어요. 여유를 더 두세요.") ⓑ **긴 배차**(leg의 `max(transit_intervals)` ≥ `BufferPolicy().headway_cap_min`(15분)이면 "배차 간격이 긴 노선이 있어 대기가 길 수 있어요."). "powered by ODsay"는 본문에서 빼고 display **맨 끝 단독 푸터 한 줄**로 강등한다(모델 `ODSAY_ATTRIBUTION` 상수 신설, ODsay ToS 표기 의무 유지). 조언 근거 운반용으로 `RouteOption.transit_intervals`(tuple[int, ...]) 필드를 추가해 ODsay `intervalTime` → `RouteInput.transit_intervals`를 응답까지 스레딩한다(**버퍼 계산엔 미사용**). ADR-014의 "itinerary 배차 note 억제"를 **day-level 정보성 조언에 한해** 의도적으로 완화한다.
- **근거**: 판정은 **bool 정보성만** — 러시아워·긴 배차는 "여유를 더 두라"는 안내일 뿐 **버퍼·출발시각 산식은 절대 불변**이다(ADR-007 정신: 분 가산은 근거 없는 추측). ADR-014가 배차 note를 itinerary에서 껐던 건 "버퍼에 안 넣은 위험만 경고하는 불일치" 방지였는데, 여기서는 산식을 건드리지 않고 **정보로만** 안내하므로 그 원칙과 충돌하지 않는다. transit_intervals는 이미 조회한 ODsay 데이터의 재활용(추가 외부 콜 0)이고 필드 **추가**라 하위호환 — 출력 스키마가 넓어지긴 하나 PlayMCP 재등록 불필요, KC 재배포만으로 반영. 구조화 `disclaimer` 필드·상수는 불변이라 기존 계약도 지킨다.
- **트레이드오프**: 공휴일을 인지하지 못해 주중 판정만 한다(오탐 허용 — 창 경계값은 재튜닝 대상). 러시아워 창은 고정값. "예상 도착" 행이 사라져 이벤트 행 시각이 도착 목표를 겸한다. 이벤트별 상세(출발·이동·여유)가 한 줄로 압축돼 밀도가 올라간다(가독성 대신 "언제 나가나"의 즉시 인지 우선).

## ADR-021: start_from 비차단 넛지 — 물어보되 막지 않는다
- **맥락**: R2 실측에서 하루 일정에 출발지(집→첫 일정)가 없으면 첫 구간 이동 계산이 **조용히 생략**돼, 사용자가 "왜 첫 일정 이동은 안 나오지"를 알 수 없었다(R1 발견 17의 unresolved 침묵과 같은 계열 — 이번엔 start_from 부재). 방향은 사용자 AskUserQuestion으로 확정 — 차단 vs 비차단 중 **비차단**.
- **결정**: 출발지를 **물어보게 유도하되 없어도 막지 않는다.** ⓐ `_REVIEW_DESC` 재작성(1,019자, 1,024 한도 내): "Before calling, ask the user where they start from and pass it as start_from … without it the travel leg to the first event is skipped". ⓑ `SERVER_INSTRUCTIONS`에 한 문장 추가("… ask for the departure point first and pass it as start_from"). ⓒ `start_from` 파라미터에 `Annotated`/`Field` inputSchema description 부여(호스트가 스키마만 봐도 물어보게). ⓓ 그래도 start_from 없이 호출되면 **정상 응답**을 주되, message·display에 "출발지를 알려주시면 첫 일정까지의 이동도 계산해 드려요."(display는 💡 줄) 넛지를 실어 침묵을 해소한다.
- **근거**: start_from은 없어도 **이벤트 간(첫 일정 이후) 계산은 정상 성립**한다(need_events와 다른 점 — events가 없으면 아예 계산할 게 없다). 차단하면 부분 가치를 버리는 셈이라 넛지가 옳다. 예선 기준인 "한 방 완결 브리핑"과도 정렬 — 물어보되 즉답을 막지 않는다. desc/instructions/스키마는 텍스트 변경뿐이라(엔진·외부 콜 불변) SLA 영향 0.
- **기각 대안**: 차단형 `need_start_from` status(need_events 대칭) — 왕복이 1회 늘고, start_from 없이도 얻을 수 있는 부분 타임라인을 통째로 잃으며, '한 방 완결 브리핑' 심사 기준과 충돌해 기각.

## ADR-022: 지역명 SW8 재질의 승격 폴백 — 판정은 재사용, 재료만 공급
- **맥락**: R3 실측(2026-07-06)에서 place가 "강남"·"판교"(역 접미 없는 지역명)로 오면 unresolved(발견 19). 역 승격 폴백(ADR-018 `_promote_station`)은 "강남→강남역 exact"·"홍대→홍대입구역 확장"·"시청 되묻기"를 이미 구현하고 있으나, **원 질의 키워드 검색 결과에 SW8 후보가 아예 없어**(카카오 "강남" 상위 15건 = 동상·카지노 등, SW8 0건 — 실측) 발동할 재료가 없었다. 카카오 키워드 검색에 `category_group_code=SW8`을 주면 강남→강남역+주변역, 판교→판교역 2건(동일 좌표), 시청→전국 시청역들(복수 원거리 군집), 홍대→홍대입구역 3건이 온다(실측).
- **결정**: `service._match_place`의 폴백 사슬 끝(키워드 매칭→주소 폴백 뒤), **판정이 confident 없이 끝났을 때만** SW8 카테고리 재질의 1회로 재료를 공급하고, 판정은 기존 `match_place`를 그대로 재사용한다(매칭 로직 무변경 — base exact→군집→단일일 때만 승격). 승격 성공 시에만 결과를 교체하고, 실패하면 원 질의 candidates 되묻기를 유지한다(재질의 후보로 덮지 않음). `KakaoClient.search_keyword`에 `category_group_code` 옵션 추가, 재질의는 query 단위 메모이즈에 포함. 함께, display의 위치 미특정 불릿에 회복 유도(" — 정확한 역명·주소를 알려주시면 다시 계산해요.")를 부가한다(발견 20: message의 재계산 안내가 display verbatim 규칙에 가려 사용자에게 안 보임 — display 자기완결, ADR-019 연장).
- **근거**: 실 API 검증 — 강남→강남역·판교→판교역·홍대→홍대입구역 승격, **시청은 되묻기 유지**(전국 복수 군집 → 임의 선택 금지 원칙이 데이터로 보존됨), "신정동 973-5" 주소 폴백 무회귀. 추가 카카오 콜은 unresolved로 끝나는 경로 한정 +1회(메모이즈 적중 시 0)라 SLA 영향 미미. 판정 코드를 복제하지 않고 재료 공급만 더해 회귀 면적이 최소다.
- **트레이드오프**: "서울" 같은 광역명이 SW8 재질의에서 "서울역" base exact에 걸려 승격될 수 있다(사용자 의도가 서울역이 아닐 수 있음 — display가 "서울 — 서울역"으로 해석을 노출해 교정 가능, 관찰 대상). 재질의 1회만큼 unresolved 경로 지연 소폭 증가. 공휴일·러시아워 등 다른 R2 한계는 불변.

## ADR-023: display v3 — 출발지·경로 상세 타임라인, 출발 시각 요약, ODsay 괄호 표기
- **맥락**: R4 실측(2026-07-06)에서 강남·판교 승격(ADR-022)은 라이브 PASS했으나 표현 피드백 3건. ⓐ "✅ 오늘 핵심"의 "12:27 전에는 이동을 시작해야 해요"(최장 구간의 출발시각)가 리드의 "가장 먼저 09:42에 나서세요"와 나란히 놓여 **하루 첫 출발로 오독**됨 — 구(舊) 블록 포맷에서 숨은 출발시각을 강조하려던 섹션이 타임라인 포맷(ADR-020)에선 역할을 잃음. ⓑ 중간 구간 출발 행이 출발지를 생략("출발 → 강남역")해 어디서 어디로인지 불명. ⓒ **"어떻게 가는지"(노선·승하차) 부재** — plan_departure의 path_summary(ADR-016)가 review_schedule의 `_leg_option`엔 스레딩되지 않아 응답에 null. ⓓ "powered by ODsay" 단독 푸터가 여전히 눈에 걸림(호스트 렌더링이 빈 줄을 뭉개 참고에 붙어 보임).
- **결정**: ⓐ 타임라인 출발 행을 `- HH:MM 🚶 {출발지} → {도착지} ({수단} {n}분 · 여유 {m}분)`으로 — 출발지 항상 표기("출발" 단어 제거), 첫 구간=start_from·중간=직전 일정 장소(briefing names 규칙 공유). ⓑ 출발 행 아래 `  - 경로: {path_summary}` 하위 줄(있을 때만) — `_leg_option`에 path_summary 스레딩(이미 조회한 ODsay 데이터 재활용, 추가 콜 0). ⓒ "✅ 오늘 핵심"을 **"⏰ 출발 시각"**으로 교체: 구간별 `- HH:MM {출발지} → {도착지}` 요약 리스트 + 기존 빠듯·위치 미특정 경고 불릿 유지, 최장 구간·출발시각 불릿은 폐지(타임라인·리드가 대체). ⓓ attribution 단독 푸터를 없애고 참고 마지막(정적 disclaimer) 불릿 끝에 " (powered by ODsay)" 괄호 축약 — ToS 문구 원문은 괄호 안에 유지.
- **근거**: "언제 나가"의 핵심 질문 둘("언제"+"어떻게")을 한 블록에서 답한다 — 경로 상세는 신규 데이터가 아니라 ADR-016 재활용이라 SLA·콜 수 불변. 출발 요약은 사용자가 지정한 형식(구간별 시각만 짧게). 오독 원인 불릿을 제거하되 경고(빠듯·미특정)는 안전 정보라 보존.
- **트레이드오프**: 응답 크기 소폭 증가(구간당 경로 1줄). 최장 구간 하이라이트 소실(요약 리스트로 대체 — 어떤 구간이 긴지는 타임라인의 분(分)으로 읽힘). 타임라인과 ⏰ 요약의 시각 중복(한눈 요약 대 상세의 병존 — 사용자 요청).

## ADR-024: Calendar-backed Schedule Assistant 확장 — 티어 2(읽기+쓰기) + provider 독립 CalendarSource + 단계적 무상태 해제
- **맥락**: 제품 아키텍처를 **Stateless Departure Assistant**(무상태·무인증, `events` 인자 = 티어 0, 구현 완료)에서 **Calendar-backed Schedule Assistant**(캘린더를 직접 읽고 쓰는 일정 비서)로 확장하기로 사용자 확정(2026-07-06). 기존 Stateless 버전은 별도 클론에 baseline으로 보존됐고 본 워크스페이스는 Calendar-backed 진화 라인 — 로드맵·단계 구분은 대회 일정이 아니라 **제품 아키텍처 기준**으로 잡는다. ADR-012가 이벤트 "소스"와 최적화 "엔진"을 분리해 이음매를 이미 깔아뒀다. 남은 결정 = **목표 범위·provider·무상태 해제 방식**. 실측(R1, `RESEARCH-talkcalendar.md`)이 provider 우선순위를 뒤집었다: 톡캘린더 MCP(GetEvent)는 **location 누락**(`RESEARCH-talkcalendar.md:43`)이지만 **톡캘린더 REST는 장소·좌표 포함 확인**(§6, 조회 `GET /v2/api/calendar/events`·생성 `POST /v2/api/calendar/create/event`), 반면 ADR-012가 1차로 못박았던 Google Calendar는 기(旣)예약만 되고 **미검증**이다.
- **결정**: ⓐ **목표 = 티어 2** — 티어는 대회 단계가 아니라 **아키텍처 단계**로 정의한다: 0=무상태 `events` 인자(구현 완료, Stateless 모드로 존속) / 1=캘린더 읽어서 조언(쓰기 없음) / 2=출발 알림 write(사용자 트리거·동의). (기원: `RESEARCH-features.md:74`.) ⓑ **provider 독립 추상화**: 이벤트 공급 포트 `CalendarSource`(`service.py:283` 기존 확장점) / 외부 캘린더 API 계층 `CalendarClient` 인터페이스 / **1차 구현체 `KakaoTalkCalendarClient`**. Google Calendar용 구체 클라이언트 클래스·파일 구체명은 문서·코드에서 쓰지 않는다(미검증 후보 provider로만 언급). ⓒ **무상태 해제는 OAuth 토큰 스토어에 국한** — 경로·날씨·일정 내용은 계속 비저장. ⓓ **쓰기 도입 조건**: 쓰기 tool은 **별도 신설**(기존 5개는 읽기전용 유지), 되먹임 방지(우리가 등록한 "출발" 이벤트에 태그를 달아 읽을 때 필터 — `RESEARCH-features.md:73` ⓑ), **사용자 트리거·동의 필수**, 신선도 한계("쓴 순간 추정" — ⓒ). ⓔ **단계**: Phase 1=문서 정렬(코드 0) / Phase 2=`CalendarSource`+`CalendarClient` 읽기(티어 1) / Phase 3=쓰기(티어 2). ⓕ **명명 주의**: PlayMCP "kakao 포함 금지"는 **MCP 노출 식별자(서버명·tool명·description) 한정** — 내부 클래스·파일명은 기존 `app/services/kakao_client.py` 관례와 일관되게 무방. ⓖ **`plan_departure`의 위상**: legacy가 아니라 두 아키텍처 공통의 **핵심 이동 계산 엔진** — `review_schedule`이 (CalendarSource가 공급한) 일정 사이 각 구간을 동일 이동 계산 코어로 계산한다(현행 `_leg_route`가 `curate_routes`를, `build_itinerary`가 `reverse_departure`·`compute_buffer`를 재사용 — 이미 코드로 성립).
- **근거**: 티어 프레임과 make-or-break 3개(`RESEARCH-features.md:69-76`)로 범위를 확정한다. 실증이 provider를 결정했다 — **location 누락(MCP) vs 장소·좌표 확인(REST)**이라 REST 직접 연동이 실사용 근거를 가진다. 기존 5개 tool 계약(스키마·응답)은 불변이고 `events?` 옵션 유지로 **익명 모드 100% 보존** → 회귀 면적 0. PlayMCP 요건상 Stateless는 "권장"이고 OAuth는 지원(`PLAYMCP_REQUIREMENTS.md:21-22`)이라 토큰 스토어 도입이 요건 위반이 아니다.
- **트레이드오프/미결**: 토큰 스토어 도입 시 배포 전제("세션/DB 없음" 스케일아웃 — `DEPLOY.md:84`)를 재검토해야 한다. **톡캘린더 scope 권한 신청 승인 지연 리스크**(`RESEARCH-talkcalendar.md:125`). **출발지(집) 처리 미결** — 캘린더엔 목적지만 있고(`RESEARCH-features.md:73` ⓐ) 집 저장=PII·상태 동반이라 Calendar-backed 설계 시 별도 결정. 쓰기 tool 신설 시 **tool 3~10개 권장 범위·"새 툴 남발 금지" 원칙**(`RESEARCH-features.md:81-82`)과의 조율 필요.

## ADR-025: Calendar-backed 통합 설계 — write 2분리·CalendarSource/CalendarWriter·UserStore·이벤트 분류·TimelineItem
- **맥락**: ADR-024가 Calendar-backed 확장의 목표(티어 2)·provider(톡캘린더 REST)·이음매(CalendarSource 포트)를 확정했으나, "쓰기 tool 신설"·"출발지(집) 처리"·"응답 표현" 등 세부 설계는 미결로 남겼다. 사용자가 이어지는 세션(2026-07-06)에서 write 책임 분리, 읽기/쓰기 Protocol 구조, 영속 상태 범위, 캘린더 이벤트 분류, 응답 스키마의 구조화 방향, 시간대 변환 경계, 이동 계산 공통화까지 구체 결정을 확정했다. 이 ADR은 그 결정들을 기록한다 — **ADR-019/020/023(display)·ADR-006(시간 규약)을 supersede하지 않는다**(각각 렌더러·내부 규약으로 존속, 아래 ⓕⓖ).
- **결정**:
  - ⓐ **Write를 두 책임으로 분리**: `create_calendar_event`(사용자가 명시 요청한 **일반 user event** 생성, travel block metadata 없음) / `sync_travel_blocks`(review_schedule이 계산한 **이동 일정만** 처리 — 그날 기존 travel block 조회 후 **upsert**, 중복 방지·멱등, reminders 명시 설정, metadata `created_by:eonjenaga-mcp`·`type:travel_block`). 둘 다 **사용자 명시 요청 후에만** 실행 — "내일 일정 정리해줘" 같은 분석 요청만으로는 캘린더가 변경되지 않는다. `review_schedule`은 분석·이동 후보 생성만 하고 쓰기를 실행하지 않는다(읽기/쓰기 엄격 분리).
  - ⓑ **읽기/쓰기 Protocol 분리**: `CalendarSource`(읽기: `fetch_events`) / `CalendarWriter`(쓰기: `create_event`·`upsert_travel_blocks`) — 별도 Protocol 2개(기존 service.py의 Geocoder/Router/WeatherSource 주입 패턴과 동일 형태). `ManualCalendarSource`는 `CalendarSource`만, `KakaoTalkCalendarSource`는 둘 다 구현. talk_calendar는 **단일 스코프**(조회·생성·수정·삭제 포함) — "읽기/쓰기 스코프"로 나누지 않는다. 도구별 차이는 스코프가 아니라 **수행 동작**이다.
  - ⓒ **UserStore 도입** — persistent state를 ① OAuth 토큰 ② **opt-in 프로필**(home location·기본 buffer·선호 교통수단)로 확장한다. 프로필은 PII(집 주소) 포함 → **명시 동의로만 저장**, 조회·삭제 수단 제공을 설계 요건으로 못박는다. 경로·날씨·캘린더 일정 내용은 계속 비저장(ADR-003 갱신 참조). "출발지(집) 처리 미결"(ADR-024)은 이 결정으로 해소 — 프로필의 home location이 있으면 `start_from` 기본값, 없으면 기존대로 매 요청 입력(ADR-021 넛지 불변).
  - ⓓ **Calendar event 분류**: **User event**(사용자가 만든 실제 일정 — 수정·삭제 대상 아님) vs **Travel block**(MCP가 만든 이동 일정 — `created_by`/`type` metadata로 식별, 재계산 가능, sync 대상). `CalendarSource.fetch_events`는 **travel block을 기본 제외**하고 반환한다 — 되먹임(자기 생성 이벤트를 다음 계산에 재소비) 방지의 구체 구현.
  - ⓔ **Calendar fallback 정책**: OAuth 연결 없음 → manual mode 유지 또는 연결 요청 / talk_calendar 권한 없음 → 권한 요청(scope 승인은 ADR-024가 이미 인지한 외부 블로커) / location 없음 → search_place 폴백 → 그래도 실패하면 사용자 clarification. best-effort degradation 원칙(ADR-003/011)의 캘린더 판.
  - ⓕ **TimelineItem 데이터 계층 추가(display 대체 아님)**: `review_schedule`의 구조화 응답에 schedule item과 travel item을 시간순 병합한 `TimelineItem[]`을 **추가**한다 — LLM이 렌더링 가능한 structured response(문자열 생성 의존 금지). 파이프라인은 `TimelineItem[] → itinerary_display(renderer) → LLM/user response` — **`itinerary_display`는 그대로 renderer로 존속**하고 `TimelineItem[]`이 그 입력 데이터 모델로 추가된다. ADR-019/020/023(display 포맷 결정)은 **supersede하지 않는다**.
  - ⓖ **시간대 변환은 CalendarClient 경계 책임**: 톡캘린더 UTC ISO timestamp → `KakaoTalkCalendarClient`에서 변환 → 기존 내부 시간 규약(naive KST, ADR-006)에 진입. **내부 규약 자체는 이번 결정으로 바꾸지 않는다** — "모든 변환은 클라이언트 경계 한 곳에 집중"(CLAUDE.md·ADR-006) 원칙을 톡캘린더 UTC에도 그대로 적용할 뿐이다. tz-aware 내부 마이그레이션은 이번 범위 밖(`docs/PROGRESS.md` future consideration로 기록).
  - ⓗ **이동 계산 공통 레이어 `DeparturePlanner`**: `plan_departure`·`review_schedule`·`find_available_slot`이 이동 계산을 공유하되 **MCP tool끼리 서로 호출하지 않는다** — 공유 지점은 서비스 레이어(`DeparturePlanner`)다. 현재 `TripService` 내부에 `_leg_route`가 `curate_routes`를, `build_itinerary`가 `reverse_departure`·`compute_buffer`를 재사용하는 형태로 이미 사실상 성립(ADR-024 ⓖ) — 목표는 이를 명명된 레이어로 추출하는 것.
- **근거**: write 분리(ⓐ)는 "사용자가 만든 일정"과 "우리가 계산해 넣은 이동 시간"을 뒤섞지 않기 위함 — 하나로 합치면 사용자 일정 수정·삭제 시 travel block과 구분이 안 되고, 재계산 시 무엇을 upsert할지도 모호해진다. Protocol 분리(ⓑ)는 타입 수준에서 "쓰기 불가 소스엔 쓰기 메서드 자체가 없음"을 보장한다. UserStore(ⓒ)는 무상태 원칙을 전면 포기하지 않으면서 딱 필요한 만큼만(토큰+opt-in 프로필) 상태를 허용 — "근거 없으면 단정하지 않는다"의 상태 버전이다. TimelineItem(ⓕ)은 호스트가 이미 검증된 display 렌더링을 잃지 않으면서 구조화 소비자(다른 UI·자동화)에도 대응한다.
- **트레이드오프/미결**: write 2도구는 도구 수를 5→7로 늘려 PlayMCP 권장 3~10 범위 안이지만 상한에 가까워진다(ADR-024 ⓕ 조율 필요와 동일 계열). `sync_travel_blocks`의 "그날 기존 travel block 조회" 멱등 판정 기준(동일 leg 재계산 시 언제 update vs skip)은 구현 단계에서 확정 필요. UserStore의 동의 철회·삭제 흐름 UX는 미결. TimelineItem 스키마의 정확한 필드 구성은 API_REFERENCE.md 재작성 시 초안, 최종은 구현 단계.
- **갱신(2026-07-07)**: Phase C 진입 게이트(OAuth 스모크, `RESEARCH-oauth-smoke.md`) 결과 ⓒ의 UserStore 중 **OAuth 토큰 저장은 선택이 아니라 필수**로 확정 — 우리 서버가 OAuth Authorization Server를 겸임하며 kapi 호출용 카카오 access/refresh 토큰을 보관·갱신한다(**at-rest 암호화 필수**). "PlayMCP가 토큰을 매 요청 전달하면 저장 불필요" 가능성(β)은 폐기. 인증 구조 전체와 보안 세부는 ADR-026(γ) 참조.

## ADR-026: Phase C 인증 구조 γ 확정 — 우리 서버가 OAuth Authorization Server 겸임, 카카오는 upstream IdP로만 위임
- **맥락**: ADR-024/025는 Calendar-backed 확장의 무상태 해제를 "OAuth 토큰 스토어에 국한"으로만 규정했고, 인증 구조 자체(누가 AS인가·토큰 저장 여부)는 Phase C 진입 게이트(OAuth 스모크, `RESEARCH-oauth-smoke.md`)로 미뤄져 있었다. 게이트에서 초기 β 가정(우리 서버=Resource Server만 — 카카오 또는 PlayMCP가 AS, 토큰을 매 요청 전달받으면 미저장 가능)을 검증한 결과 **폐기**됐다. β→γ 전환 판별 근거 3중(상호 독립): ⓐ **계측 재현** — throwaway 서버+cloudflared로 PlayMCP 등록 폼에 카카오 authorize/token endpoint를 직접 넣으면 카카오 로그인·동의는 통과하나 직후 "인증 과정에서 문제가 발생" 실패(우리 서버에 Bearer 미도달, 동의 리셋 후에도 재현). ⓑ **커뮤니티 해결 사례** — PlayMCP는 MCP 인가 스펙(2025-06-18)대로 authorize에 RFC 8707 `resource`를 싣고 RFC 8414 메타데이터 + MCP 서버 audience 토큰 발급을 요구하며, 공모전 참가자 다수가 "MCP 서버가 AS 겸임" 구조로 인증 완료를 보고. ⓒ **자체 검증** — `kauth.kakao.com/.well-known/oauth-authorization-server` **404**(RFC 8414 미지원, `resource` 미지원) → 카카오 소비자 로그인은 MCP-스펙 AS가 구조적으로 될 수 없다.
- **결정**: **γ 구조 확정.**
  - ⓐ **우리 MCP 서버가 OAuth AS를 겸임**(MCP 스펙 "AS may be hosted with the resource server" 허용)하고, **카카오 OAuth는 upstream identity provider(뒷단 로그인)로만 위임**한다.
  - ⓑ 우리 서버 엔드포인트: `/.well-known/oauth-authorization-server`(RFC 8414 메타데이터 — 자기 자신) · `/authorize`(PlayMCP의 RFC 8707 `resource`·PKCE 수신 → 카카오 로그인 redirect) · `/kakao/callback`(카카오 code 교환 → 회원번호·카카오 토큰 획득 → 우리 auth code 발급 → PlayMCP 콜백 302) · `/token`(PKCE 검증 → 우리 토큰 발급). **PlayMCP 등록 폼의 authorize/token URL = 우리 서버 엔드포인트**(카카오 endpoint 아님 — 그게 β 실패 원인), **카카오 콘솔 Redirect URI = 우리 `/kakao/callback`**.
  - ⓒ MCP access token = **JWT**(`aud`=우리 MCP 서버, `sub`=카카오 회원번호). 서명·`aud`로 검증하므로 access token 자체는 저장 불요 — 매 tool 호출: 우리 토큰 검증 → `sub`로 카카오 토큰 조회 → kapi 호출.
  - ⓓ `/token`의 client 인증은 **HTTP Basic 헤더 + form body 둘 다 허용** — PlayMCP는 client 자격을 Basic 우선(RFC 6749)으로 보내는데, mcp SDK(1.28.1) 기본 핸들러는 `client_id`를 form body에서만 읽어 구조적으로 거부한다(SDK `client_auth.py` 소스 확인). ASGI 미들웨어로 Basic 헤더를 form에 투영해 해결한다.
  - ⓔ **UserStore 토큰 저장 필수 + at-rest 암호화 필수** — kapi(톡캘린더) 호출용 카카오 access/refresh를 우리가 보관·갱신(키=카카오 회원번호, 삭제 경로=unlink 웹훅·스모크 7). 경로·날씨·일정 내용은 계속 비저장(ADR-003 불변).
  - ⓕ **보안 세부(2026-07-07 사용자 확정)**: UserStore 백엔드=**Protocol + SQLite(aiosqlite)** — **개발용 adapter(로컬/터널 E2E 검증까지), 이 상태로 프로덕션 배포 금지** / JWT=**HS256 대칭·env 주입·`kid` 포함**(회전 여지 — 발급자=검증자=우리 서버라 대칭 충분, 외부 verifier 없어 RS256/JWKS 과잉) / **인가 단기 상태**(카카오 왕복 state↔AuthorizationParams 매핑·우리 auth code·PKCE 관련)도 **동일 SQLite — 인메모리 불용**, state=CSPRNG, auth code **TTL 5분·1회 사용·원자적 consume(delete+return)·재사용 시 invalid_grant** / 카카오 refresh token at-rest 암호화(Fernet) 키는 **C1은 env 주입** — build-arg로 이미지에 굽는 방식은 **임시 검증용만 허용, 프로덕션 확정 아님**.
  - ⓖ **스펙 대조 검증(2026-07-07, MCP 인가 스펙 2025-03-26)**: γ 구조는 스펙의 **"Third-Party Authorization Flow"** 섹션이 정의하는 패턴("MCP server acts as both an OAuth client to the third-party AS and an OAuth authorization server to the MCP client")과 구조적으로 동일 — 재설계 불필요. 단 스펙의 **Session Binding Requirements(MUST 4항)** 중 "validate third-party token status before honoring MCP tokens"를 보강 반영: ① **MCP access token TTL을 짧게**(카카오 토큰 폐기가 반영되기까지의 지연 상한, C1-1) ② **`exchange_refresh_token`에서 카카오 refresh/`access_token_info`를 실제 수행해 카카오 토큰 상태를 실검증** — 실패(unlink·revoke) 시 `invalid_grant`로 거부(C1-3). 나머지 3항(매핑=UserStore+암호화, lifecycle=TTL·rotation·원자적 consume, 카카오 만료·갱신=우리 refresh 관리)은 기존 설계로 충족. 스펙의 서드파티 에러 처리 MUST도 반영: `/kakao/callback`에서 사용자 거부·카카오 에러 시 표준 OAuth 에러+`state`로 PlayMCP redirect_uri 리다이렉트, pending state TTL 10분 확정(C1-3).
- **근거**: 판별 3중(계측 재현·커뮤니티 검증·kauth well-known 404 자체 확인)이 독립적으로 같은 결론을 가리킨다. JWT 자체발급은 매 요청 스토어 조회 없이 검증 가능해 핫패스 SLA를 지키고, `sub`=회원번호로 kapi 토큰 조회·unlink 삭제 키가 일원화된다. ⓖ의 스펙 대조로 구조 자체가 표준이 명문화한 경로임이 확인됐다.
- **트레이드오프/미결**: AS 구현 부담 — 단 mcp 1.28.1 `auth_server_provider`가 라우트 자동 생성(RFC 8414 메타데이터·`/authorize`·`/token`)·PKCE S256 검증·`/mcp` Bearer 게이트·`AuthContextMiddleware`(호출 시점 사용자 조회)를 제공하므로 직접 구현은 provider 9메서드+JWT 발급+카카오 왕복+Basic 미들웨어로 한정. 영속 상태(UserStore) 도입으로 `DEPLOY.md`의 "세션/DB 없음 스케일아웃" 전제 재검토. **현재의 "KC 볼륨 없음·런타임 env 주입 불가"는 확정 사실이 아니라 미검증 제약** — 프로덕션 UserStore 백엔드·암호화 키 관리는 **DEPLOY 단계 gate**(KC 실측: persistent volume / managed DB / runtime env·secret 주입 / KMS)에서 최종 확정한다. JWT 구조·Basic 처리 세부는 커뮤니티 검증 해법이라 Phase C1-4 라이브(PlayMCP 인증 완주)로 재검증. **MCP access token TTL을 짧게 잡을수록 refresh 빈도·SDK `exchange_refresh_token` 호출(=카카오 상태 실검증) 빈도가 늘어 kapi 콜 수·SLA에 미치는 영향은 C1-3 구현 시 실측 필요**(ⓖ 보강과의 트레이드오프).
