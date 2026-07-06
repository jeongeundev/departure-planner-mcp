# 진행 상황 (PROGRESS) — 언제나가(Eonjenaga) AI 일정 비서 MCP

> **새 세션은 이 파일부터 읽으세요.** 현재 상태·다음 작업이 여기 있습니다.
> 설계 근거는 `docs/PRD.md`(제품) · `docs/ARCHITECTURE.md`(구조·확정 API/필드) · `docs/ADR.md`(결정).
> 프로젝트 지침은 루트 `CLAUDE.md`.
> **기능 업그레이드 후보(경쟁 공백 리서치, 2026-07-02)는 `docs/RESEARCH-features.md`** — 실시간 도착·지연 인지(TAGO/TOPIS)·막차 시간표·중간지점 추천·다목적지 최적화 등, 무상태 제약 내 우선순위 + 마감 관점 실행 노트.

## 한 줄 요약
**도착 시각을 기준으로 언제 출발해야 하는지** 자연어 한 문장으로 알려주는 **무상태 MCP 서버**(Python/FastMCP). 카카오 PlayMCP 등록 목표.
차별점: **도착 시각 역산**(한국 앱/API엔 없고 구글맵만) + 자연어 + 여유시간·날씨 종합. 예) "내일 오후 2시 신도림역 도착하려면 신정역에서 몇 시에 나가?"

## 제출 일정 (역산)
⚠️ **최종 제출(심사 요청) 마감 = 7/7 [확정]** — 공개 등록엔 심사가 선행되고 심사는 **최대 약 7일**. 7/7까지 제출하면 기간 내 심사 완료 예정, 이후 제출은 기간 내 심사 미완료 위험 → **7/7을 최종 마감으로 간주**. 심사 최대 7일·반려 흔함 → **1차 심사 요청을 7/7보다 최대한 앞당겨**(반려 1회 재요청 여유). 7/7 직전 첫 요청은 재요청 시간이 없어 위험.

## 재개 방법 (cold start)
1. 이 파일 + `docs/ARCHITECTURE.md` + `docs/ADR.md` + 루트 `CLAUDE.md` 읽기.
2. 환경: `.venv` 없으면 `python3 -m venv .venv && .venv/bin/pip install -e ".[dev]"`.
3. **API 키 3종 발급·`.env` 작성**(아래 "잔여 사용자 액션"). `.env` 자동로드 없음 → API 명령 앞 `set -a; source .env; set +a`.
4. 상태 확인: `.venv/bin/pytest -q && .venv/bin/ruff check .`
5. 아래 "다음 작업"부터 **TDD(테스트 먼저)** 로.

## 빌드 순서 & 현황
약손(`../kakao_mcp`)의 검증된 4계층(엔진·클라이언트·서버·배포)을 미러링. **약손 재활용 경로는 `docs/ARCHITECTURE.md` 참조.**

**A. 엔진 (순수 로직, 키 불필요) ← 여기부터 시작**
- [x] `engine/geo.py` — 위경도→격자(nx,ny) LCC DFS 변환. ✅ 4 tests green (서울 60,127 / 부산 98,76 / 제주 53,38 KMA 대조 일치).
- [x] `engine/forecast.py` — base_time 선택·예보 슬롯 추출(POP/PTY/SKY/TMP, 없으면 None). ✅ 8 tests green (발표 지연·자정 경계·정시 내림·슬롯 부재).
- [x] `engine/buffer.py` — `compute_buffer(transfer_count, *, transit_intervals?)`: 배차간격 주면 base(발권·승강장)+배차대기(headway), 없으면 base+환승가산 폴백. 도보·날씨 제외(ADR-007). ✅ 15 tests green (배차대기 첫차/환승/임계값/상한 + 폴백·음수·정책).
- [x] `engine/schedule.py` — `reverse_departure`·`curate_routes`(최소시간/환승/도보 + 심야 후처리, ADR-008)·`rank_routes`·`recommend`. ✅ 8 tests green (자정 경계·과거출발 flag·최늦추천·무경로·심야 제거).

**B. 데이터 클라이언트 (httpx.MockTransport + 실응답 픽스처)**
- [x] `models.py` — 응답 Pydantic(PlaceRef·PlaceResult·WeatherInfo·WeatherResult·RouteOption·DeparturePlan, 전부 disclaimer). ✅ 6 tests green.
- [x] `services/kakao_client.py` — 로컬 키워드 검색(KakaoAK 헤더, x/y 무swap 파싱). ✅ 4 tests green (실응답 픽스처·헤더·4xx 무재시도).
- [x] `services/odsay_client.py` — 경로(searchPubTransPathT)+정류장 검색(apiKey 쿼리, totalTime/도보합산/환승/요금/역명, 심야·저빈도 플래그, 무경로=음수code→[]·오류=양수code→raise). ✅ 8 tests green (실응답 픽스처 + 합성 심야/저빈도/에러봉투).
- [x] `services/kma_client.py` — 단기예보(serviceKey, resultCode 검증, NODATA→[], 지수백오프 재시도). ✅ 5 tests green (MockTransport + 실응답 픽스처).
- [x] `matching.py` — 장소명 단일특정(약손 거의 그대로, PlaceRef). ✅ 5 tests green (exact 유일만 confident).

**C. 서버**
- [x] `service.py` `TripService` — 지오코딩→경로→날씨→역산(가짜 client+실엔진 TDD, gather 병렬, 날씨실패→None 강등, 좌표 특정불가→unresolved, buffer override, KST 정규화). ✅ 10 tests green.
- [x] `server.py` — FastMCP 글루(도구 3개·annotations 5종·"kakao" 부재·≤1024자+Eonjenaga 병기·stateless). ✅ 5 tests green. MCP SDK 1.28.1 = 프로토콜 2025-03-26~2025-11-25(PlayMCP 범위 충족).

**D. 마감·배포**
- [x] pyproject.toml(eonjenaga-mcp)·.env.example(IP주의)·.dockerignore·README 작성.
- [x] Dockerfile(키 3종 build-arg→ENV, **DB COPY 없음**, 8080/0.0.0.0) → **amd64 이미지 빌드 완료**(`eonjenaga`) + **컨테이너 E2E 스모크 통과**(baked 키로 review_schedule 신정역→신림(12:24)→판교(16:15) 실 타임라인 반환, ODsay 실데이터). ⚠️ amd64는 arm64 Mac에서 qemu로 *실행은* 되나 기동이 느림(레이스 주의) — 실배포는 KC 네이티브. ⚠️ **로컬 `eonjenaga` 이미지엔 키가 구워져 있음 → public 레지스트리 push 금지.**
- [x] **MCP Inspector 점검** — `--cli`로 도구 5개·annotations 5종·설명(≤1024·Eonjenaga·kakao부재)·input/output 스키마·tools/call(search_place) 정상 확인. **전체 PASS.**
- 📋 **배포 명령어·체크리스트는 `docs/DEPLOY.md`** (ghcr→KC→ODsay IP→PlayMCP).
- [x] **HTTP 스모크 + 예시 발화 E2E** — streamable-http 서버 기동 + MCP 클라이언트로 도구 3개 실 API 왕복. 신정역→신도림역 도착 역산 정상(추천 지하철 19분 + 대안), 날씨 채워짐(429 재시도 후). **핫패스 ~580ms·get_weather ~450ms(SLA p99 3s 이내).** 스모크가 matching·429 버그 2건 적발(아래).
- [x] **ghcr private push 완료** — `ghcr.io/jeongeundev/eonjenaga:latest`(재빌드 digest `sha256:e96eb716…`, datetime fix 포함 / 최초 `sha256:9a1cad1bb805…`), 가시성 **private**(키 baked). ⚠️ 샌드박스가 ghcr.io egress를 막아 push는 sandbox 해제로 실행. gh 토큰에 `write:packages` scope 추가함.
- [x] **KC 이미지 등록 → Endpoint 발급** — `https://eonjenaga.playmcp-endpoint.kakaocloud.io/mcp`(Active). MCP 프로토콜·tools/list 정상. search_place·get_weather 라이브 OK.
- [x] **ODsay egress IP 해결** — PlayMCP 관리형 egress 고정 IP는 `210.109.82.101/32`·`210.109.54.0/24`(카카오 답변, 재빌드/재등록에도 불변). ODsay는 CIDR·전체허용 미지원 → 단일 IP `210.109.82.101`만 등록 → 라이브 ODsay 인증 통과 확인(ApiKeyAuthFailed 해소). `210.109.54.x` 추가 등록은 ODsay에 재문의 중.
- [x] **datetime RFC 3339 버그 fix** — 라이브 plan_departure가 `-32602`(structured content != outputSchema, `format:date-time`). 원인=응답 datetime이 naive KST라 오프셋 없음. → `models.KstDateTime`(직렬화 시 +09:00, 입력·엔진 불변). 106 tests green. 재빌드·push 완료.
- [x] **KC 재배포 + 라이브 재검증 완료** — 새 이미지 pull 후 5개 도구 전부 정상: plan_departure(신정→신도림 13:36 출발·ODsay 실데이터), review_schedule(강남 17:27 출발), find_available_slot(홍대 15:21~17:13). datetime 전부 `+09:00`, `-32602` 해소. ⚠️ 핫패스 plan_departure의 weather는 예산 컷(2s)으로 종종 null 강등될 수 있음(ADR-011, 설계상 허용 — get_weather 단독은 정상).
  - (폴백) Docker 빌드가 막히면 **KC에 Git 소스 직접 등록**으로 Endpoint 발급 가능.
- [x] **Claude Code 연결 라이브 테스트 → 발견 10건 → 발견 1~8 수정 (2026-07-02, `docs/DEVLOG.md`)** — 도구 5종 실호출로 오류 케이스 점검. **발견 1**(날씨 실패/지평밖 사유 구분 `weather_status` + 예산 튜닝, ADR-013)·**2**(카카오 주소 검색 폴백)·**3**(되묻기 후보 5개 제한)·**4**(과거 출발 note)·**5**(심야 막차 경고)·**6**(빈 query·duration≤0 검증)·**8**(ODsay 동시성 세마포어) 수정·머지·실서버 재검증 완료(PR #3·#4·#5). **발견 9**(영문 장소명)·**10**(동일 출발=도착 안내)은 낮음, 기록만.
  - ⚠️ **배포 함정(해결)**: 재빌드 이미지가 카카오 401 — `source .env`가 ODSAY 키 `/`로 깨져 `KAKAO_REST_KEY`가 빈 값으로 구워짐. **shlex 안전 추출** 재빌드로 해결(DEPLOY.md 1단계·Dockerfile 주석 정정). `:latest`는 KC가 캐시할 수 있어 재배포 시 **digest 지정** 권장.
  - ✅ **해결(2026-07-03)**: **main 813621a(발견 8~14 + headway 버퍼 + ADR-016 표현 강화 + 날씨 지평/429 수정 전부 포함) 이미지 ghcr push** → `ghcr.io/jeongeundev/eonjenaga@sha256:b2e0412df51f5e0f2c1428262d2cec93dc79a9a7f91770aca943b103124cb819`. 로컬 amd64 스모크 PASS 후 **KC 재배포 + 공개 Endpoint 라이브 재검증 PASS**(2026-07-03): plan_departure 표현 필드 4종(`labels`·`path_summary`·`timing_summary`·`buffer_breakdown={base:5, headway:10}`) · get_weather **모레 09시 available**(지평 복원) · 자정 경계 "**전날** 23:46 출발" + 심야 N73 경고 · 맑은 날 `unremarkable` 생략. 핫패스 날씨는 간헐 `unavailable` 가능(429/예산 — 설계상 허용, ADR-011). 스키마 확장(하위호환) → PlayMCP 재등록 불필요. (구 digest `bd25303d…`는 폐기)
- [x] **PlayMCP AI 채팅 테스트 발견 11 수정(2026-07-03, ADR-015)** — "양천도서관 날씨"가 unresolved: 카카오 정식 명칭 "서울특별시교육청양천도서관"(수식어가 앞)이 exact 실패 + 되묻기 1순위가 "양천도서관 주차장". → 스코어 suffix 단계(붙은 이름만) + 폴백 군집 승격. 라이브 스윕이 "신도림"→"롯데시네마 신도림" 오단정 회귀를 적발해 띄어진 꼬리 토큰 구분 추가. 140 tests green·라이브 검증(양천도서관 confident, 시청역/신도림 되묻기 불변). 브랜치 `fix/matching-suffix-official-name`. ✅ 2026-07-03 재배포(digest `b2e0412d…`)에 포함.
- [x] **발견 12 수정(2026-07-03, `docs/DEVLOG.md`)** — `find_available_slot`이 종료 시각(`end`) 없는 일정("10시 신림·1시 강남·5시 판교"처럼 시작만 말한 최빈 케이스)에서 빈 시간을 못 찾고 **침묵** → 호스트 LLM이 "시간 없음"으로 오답. 장소 미상 안내(발견 7)와 대칭으로, 직전 일정에 종료 시각이 없으면 "언제 끝나는지 알려달라"를 message로 안내(근거 없는 폴백 대신 되묻기 — CLAUDE.md CRITICAL 준수). 141 tests green·ruff green. 브랜치 `fix/slot-missing-end-notice`. ✅ 2026-07-03 재배포(digest `b2e0412d…`)에 포함.
- [x] **plan_departure 응답 표현 강화(2026-07-03, ADR-016, `docs/DEVLOG.md`)** — 각 경로에 **path_summary**(승하차·노선 한 줄 "신정 -[수도권 2호선]- 신도림", odsay leg 상세 재활용)·**labels**(fastest/fewest_transfers/least_walking, 복수 가능)·**timing_summary**(역산 한 줄 "21:00 도착 - 이동 19분 - 여유 5분 = 20:36 출발", 순수 헬퍼) 추가. **날씨 조건부**: 특이 날씨(강수·POP≥60·폭염/한파)일 때만 포함, 아니면 `weather_status=unremarkable`(신설)로 생략 — get_weather는 필터 안 함. path_summary는 RouteInput frozen 동등성에 참여해 과잉 dedup 해소(의도). 스키마 확장(하위호환) → PlayMCP 재등록 불필요. 155 tests green·ruff green. 브랜치 `feat/response-enrichment`. ✅ 2026-07-03 재배포(digest `b2e0412d…`)에 포함.
- [x] **발견 13·14 수정(2026-07-03, `docs/DEVLOG.md`)** — MCP stdio 라이브 검증: ⓐ `get_weather` 내일 14시가 `out_of_horizon` 오판(kma_client `numOfRows` 300→1000, 지평 ~+72h 전체 커버) ⓑ 핫패스 날씨 첫 호출 429로 즉시 강등(`_HOTPATH_WEATHER_RETRIES` 0→1, 예산이 상한이라 SLA 불변 · ADR-011 갱신). 142 tests green·ruff green. 브랜치 `fix/weather-horizon-429`. ✅ 2026-07-03 재배포(digest `b2e0412d…`)에 포함.
- [x] **비서 브리핑 필드 + calendar_suggestion(2026-07-03, ADR-017, `docs/DEVLOG.md`)** — 호스트 LLM이 서버 한국어 문장은 인용·구조화 필드는 나열하는 실측 성향을 역이용: 순수 함수 4종(`engine/briefing.py`)으로 도구 응답에 `briefing`(존댓말·2~3문장·조사-중립, 기존 필드값 그대로) 제공 + `plan_departure`에 `calendar_suggestion`(호스트가 캘린더 도구로 등록 제안할 재료 — 서버는 등록 안 함). 서버 `instructions`·description을 "briefing 우선 인용→상세, 캘린더 도구 있으면 등록 제안"으로 갱신("kakao"·특정 캘린더 제품명 금지). 스키마 확장(하위호환) → PlayMCP 재등록 불필요. 179 tests green·ruff green. 브랜치 `feat/briefing-calendar`, main 머지(PR #19, 2026-07-04). ⚠️ **KC 배포는 보류** — 실측 우선 전략(아래)에 따라 baseline(R1) 판정 후 결정(라이브는 briefing 미포함 digest `b2e0412d…`).
- [x] **실측 우선 전략 채택(2026-07-03)** — 측정 없이 개입하지 않는다: KC 배포 main으로 톡캘린더 MCP 연동 baseline(R1)을 먼저 실측하고, 실패 확인 시에만 개입 사다리(① desc/instructions 유도 → ② briefing 필드 → ③ display 타임라인) 적용. briefing/`calendar_suggestion`(ADR-017)은 **구현 완료·main 머지·KC 배포 보류**. 실측 준비물 `docs/RESEARCH-talkcalendar.md` 작성(도구 카탈로그·GetEvent→ScheduleEvent 매핑표·평가 기준 ⓐ~ⓔ·시나리오 A~C 기록 템플릿).
- [x] **톡캘린더 연동 baseline(R1) 실측 → fail 판정(2026-07-04, `docs/RESEARCH-talkcalendar.md`)** — 임시 등록 + 톡캘린더 동시 도구함으로 시나리오 A~C 실측. **발견 15~18**(`docs/DEVLOG.md`): GetEvent에 location 없음(호스트가 제목에서 place 추출 — 본선 직접 API 근거) · "정리/브리핑" 발화는 캘린더 도구 선점(체이닝 불안정) · 장소 없는 일정에 place 날조 + 우리 unresolved 침묵 · 쓰기 연동은 길이 0 이벤트로 CreateEvent 오류(calendar_suggestion 가치 실증). 숫자 왜곡(시각·재계산)은 없었음.
- [x] **R1 개입 4종 구현(2026-07-04, ADR-018·019, 브랜치 `feat/r1-interventions`)** — ⓐ unresolved 안내 message(review_schedule + find_available_slot 침묵 해소) ⓑ 역 승격 폴백(ADR-018: "신도림"→신도림역, SW8 단일 군집일 때만·시청류 되묻기 유지) ⓒ desc/instructions(한국어 트리거·캘린더 체이닝·place 날조 금지) ⓓ **자기완결 display 블록**(ADR-019: 예선 기준을 "단독 사용 완결 브리핑"으로 재설정 — 📅 헤더+이벤트 블록+오늘 핵심+참고를 서버가 완제품으로, verbatim 출력 유도). ✅ 2026-07-06 재배포 반영(아래).
- [x] **KC 재배포 + 라이브 검증 PASS(2026-07-06)** — main(PR #21, briefing/ADR-017 동반) 이미지 push → `ghcr.io/jeongeundev/eonjenaga@sha256:f1fbb24ea86edc7118e95de06ea8027c0d17d5f4aff27336e52fcc3836a9180b` → KC digest 지정 재배포. 공개 Endpoint 검증: tools/list 새 desc(1021자·한국어 트리거·display 마커) · `review_schedule` **display 블록 목표 포맷 그대로** + **역 승격 라이브**("신도림"→신도림역, unresolved 0) + 장소 없는 일정 시간 블록 처리 · `plan_departure` briefing(배차 경고 포함)+**calendar_suggestion**(start=출발 13:03·end=도착 14:00 — R1 발견 18의 길이 0 오류 해소 재료) · unresolved 안내 message 발화 확인. 빌드는 신설 `scripts/deploy_build.sh`(shlex 추출 + 키 길이 32/43/64 게이트, `source .env` 금지)로 표준화. (구 digest `b2e0412d…` 대체)
- [x] **R2 실측 → R1 기준 3종 통과 + 피드백 3건(2026-07-06, `docs/DEVLOG.md`)** — 재배포(digest f1fbb24e) 후 PlayMCP 호스트에서 데모 프롬프트 2번("내일 일정 정리 — 오전 10시 신도림·오후 1시 강남역·오후 5시 판교역") 라이브. **R1 개입 기준 3종 PASS**: ① review_schedule 한 방 호출 ② display 거의 verbatim 출력 ③ "신도림"→신도림역 SW8 승격(ADR-018 폴백 작동). 피드백 3건: ⓐ 이벤트 번호 블록이라 **출발 시각이 하위 불릿에 숨어** "언제 나가야 하는지 감이 안 잡힌다" ⓑ 출발지 없으면 **첫 구간 조용한 생략** ⓒ "⚠️ 참고"가 정적 disclaimer뿐(그날 조건 미반영). 방향은 사용자 AskUserQuestion으로 확정(타임라인/푸터 강등/비차단).
- [x] **R2 개입 2종 구현(2026-07-06, ADR-020·021, 브랜치 `feat/r2-interventions`)** —
  - [x] **display 타임라인 재설계**(ADR-020, `engine/display.py` 재작성): 번호 블록 → 시간순 타임라인(`- HH:MM 🚶 출발` / `- HH:MM 📍 이벤트`, 예상 도착 행 제거) — 출발 시각을 최상위 행으로.
  - [x] **참고 조건부 조언**: 러시아워(주중 07:00–09:00·17:30–19:30 구간 겹침)·긴 배차(leg `max(transit_intervals)` ≥ 15분) 불릿화 + 정적 disclaimer. **판정은 bool 정보성만 — 버퍼·출발시각 산식 불변**(ADR-007). `RouteOption.transit_intervals` 필드 추가(조언 근거 운반, 버퍼 미사용).
  - [x] **ODsay 표기 푸터 강등**: "경로 정보 powered by ODsay"를 본문에서 빼고 display 맨 끝 단독 푸터 "powered by ODsay"(모델 `ODSAY_ATTRIBUTION`, ToS 유지). 구조화 `disclaimer` 필드·상수 불변.
  - [x] **start_from 비차단 넛지**(ADR-021): `_REVIEW_DESC` 재작성(1,019자)·`SERVER_INSTRUCTIONS` 한 문장·`start_from` Annotated/Field inputSchema description으로 출발지 선질문 유도 + 없이 오면 정상 응답 + message·display에 "출발지를 알려주시면…" 넛지(💡 줄). 차단형 `need_start_from`은 기각(부분 가치 상실).
  - 스키마 확장(하위호환) → PlayMCP 재등록 불필요, **KC 재배포만** 필요.
- [x] **KC 재배포 + 라이브 검증 PASS(2026-07-06, PR #23 머지 반영)** — `scripts/deploy_build.sh` 빌드 → push 전 로컬 컨테이너 게이트(§1.5: search_place 401 아님·새 display 서빙) → ghcr push `ghcr.io/jeongeundev/eonjenaga@sha256:62a9e5b55469f8cf2e22e78928a3625a0656b5b0d7bcd5161e462238368991c6` → KC digest 지정 재배포. 공개 Endpoint 검증: tools/list 새 desc(1,019자·"ask the user where they start from"·start_from inputSchema description) · `review_schedule` **시간순 타임라인 display**(신도림/강남/판교 — 출발시각 12:27·16:40으로 R2 실측과 동일=산식 불변) + 💡 넛지(message 병행) + "powered by ODsay" 푸터 + `transit_intervals` 노출([5]·[8]분 — 15분 임계 미만이라 배차 불릿 없음, 정상). (구 digest `f1fbb24e…` 대체)
- [x] **R3 실측 → 개입 기준 2종 통과 + 발견 2건(2026-07-06, `docs/DEVLOG.md`)** — ⓐ 타임라인 verbatim 렌더링 ✅(불릿 dash는 호스트가 벗기나 구조 유지) ⓒ **호스트가 출발지를 먼저 물음** ✅(사용자 답 "신정동 973-5"가 start_from으로 전달 → 첫 구간 계산·주소 폴백 작동). ⓑ 조건부 불릿은 시나리오가 조건 밖이라 미확인. **발견 19**: place가 "강남"·"판교"(역 없는 지역명)로 오면 unresolved — 역 승격 폴백(ADR-018)은 로직은 있으나 카카오 키워드 상위에 역이 안 잡혀(강남 상위 15건에 SW8 0건, 실측) 재료 부족으로 발동 불가. **발견 20**: display verbatim 규칙 탓에 message의 재계산 안내가 사용자에게 안 보여 "왜 빠졌지"에서 멈춤.
- [x] **R3 개입 2종 구현(2026-07-06, ADR-022, 브랜치 `feat/r3-interventions`)** —
  - [x] **SW8 재질의 승격 폴백**(발견 19): 판정이 unresolved로 끝났을 때만 카카오 `category_group_code=SW8` 재질의 1회로 재료 공급, 판정은 기존 `match_place` 재사용(로직 무변경). 실 API 검증: 강남→강남역·판교→판교역·홍대→홍대입구역 승격, **시청은 되묻기 유지**(임의 선택 금지 보존), 주소 폴백 무회귀. 재질의는 메모이즈에 포함.
  - [x] **unresolved 회복 유도 문구**(발견 20): display의 위치 미특정 불릿에 " — 정확한 역명·주소를 알려주시면 다시 계산해요." 부가(display 자기완결, ADR-019 연장).
- [x] **KC 재배포 + 라이브 검증 PASS(2026-07-06, PR #25 머지 반영)** — 빌드(§1 게이트)→로컬 컨테이너 스모크(강남→강남역·판교→판교역 승격, 시청 되묻기)→ghcr push `ghcr.io/jeongeundev/eonjenaga@sha256:712759874923d234c47b9cc89ccf7f62dc225cc52bb58df1f3b337809661389e`→KC digest 지정 재배포. 공개 Endpoint 검증: ⓐ **R3 실패 시나리오 재현 PASS** — 신정동 973-5 출발 + 신도림·강남·판교(지역명)가 3구간 완결 타임라인(강남역·판교역 승격, 출발 09:42/12:27/16:40) ⓑ **러시아워 불릿 PASS** — 화 09:00 강남역 도착 시나리오(08:07 출발, 07–09 창 겹침)에서 "출퇴근 혼잡 시간대 이동이 있어요" 노출 ⓒ 시청 되묻기 유지. (구 digest `62a9e5b5…` 대체)
- [x] **R4 실측 → 강남·판교 승격 라이브 PASS + 표현 피드백 3건(2026-07-06)** — R3 실패 프롬프트 재실행: 신정동 973-5 출발 + 신도림·강남·판교 **3구간 완결 타임라인 verbatim** ✅. 피드백: ⓐ "✅ 오늘 핵심"의 "12:27 전에는 이동을 시작해야 해요"(최장 구간 출발시각)가 **하루 첫 출발(09:42)로 오독**됨 ⓑ 중간 구간 출발 행이 출발지를 안 보여줌("출발 → 강남역") ⓒ **"어떻게 가는지"(노선) 부재** — plan_departure의 path_summary(ADR-016)가 review_schedule 구간엔 미스레딩 ⓓ ODsay 표기는 괄호 축약 요청.
- [x] **display v3 구현(2026-07-06, ADR-023, 브랜치 `feat/display-v3`)** — ⓐ 모든 출발 행 "출발지 → 도착지" 표기 ⓑ 구간별 `  - 경로: A -[노선]- B` 하위 줄(`_leg_option`에 path_summary 스레딩, 추가 콜 0) ⓒ "✅ 오늘 핵심" → **"⏰ 출발 시각"** 구간별 요약(- HH:MM A → B)으로 교체, 빠듯·위치 미특정 경고 유지, 최장 구간 불릿 폐지 ⓓ "powered by ODsay" 단독 푸터 → 참고 마지막 불릿 끝 괄호 " (powered by ODsay)"(ToS 원문 유지). 232 tests green·실 API 스모크 목표 포맷 일치.
- [x] **KC 재배포 + 라이브 검증 PASS(2026-07-06, PR #27 머지 반영)** — 빌드→컨테이너 게이트(v3 포맷 확인)→ghcr push `ghcr.io/jeongeundev/eonjenaga@sha256:e2874ad23edc4396d6a947289369de28d6456b2cf1bde43f57427ca2647a7c8d`→KC digest 지정 재배포. 공개 Endpoint 검증: 경로 상세 줄("신정네거리 -[수도권 2호선]- 신도림")·⏰ 출발 시각 요약·중간 구간 출발지 표기·ODsay 괄호 축약(단독 푸터 없음)·"오늘 핵심" 부재 전부 확인 + 러시아워 불릿 회귀 없음. (구 digest `71275987…` 대체)
- [ ] **R5 확인(PlayMCP AI 채팅) → 심사 요청(마감 7/7, 오늘 중)** — R4 프롬프트 재실행으로 v3 display가 verbatim 렌더링되는지(경로 하위 줄 들여쓰기 생존 주의) 확인 → 통과 시 즉시 심사 요청.
- [ ] PlayMCP 콘솔 "새 MCP 서버 등록" → Endpoint URL 입력 → **"정보 불러오기" 성공** 확인.
- [ ] **"임시 등록"** (⚠️ 이 단계에서 "등록 및 심사요청" 누르지 말 것) → "도구함에 추가".
- [ ] **PlayMCP AI 채팅으로 충분히 테스트** → 통과 후에만 **"심사 요청"**(통상 1~2일·최대 7일, 반려 1회 여유).
- [ ] 승인 후 공개 상태 **"전체 공개"로 전환**(기본 "나에게만 공개"면 접수 제외) → 상세페이지 URL 복사 → 공모전 비즈폼 접수(최대 2서버·제출 1회).

### 데모 프롬프트 5종 (고정 — PlayMCP AI 채팅 테스트 & 제출 데모)
> 자연어로 입력(호스트 LLM이 구조화 인자 추출 = 핵심 설계). 프롬프트 → 기대 도구 → 통과 기준.
1. **단일 출발 역산** → `plan_departure`: "내일 오후 2시 신도림역에 도착하려면 신정역에서 몇 시에 나가야 해?" → 추천 출발시각 + 경로 대안(최소시간/환승/도보) + 배차 안내 + 디스클레이머.
2. **하루 일정 리뷰** → `review_schedule`: "내일 일정 정리해줘 — 오전 10시 신림역 약속, 오후 1시 강남역 미팅, 오후 5시 판교역." → 구간 이동 끼운 타임라인 + 구간별 추천 출발시각.
3. **빈 시간 찾기** → `find_available_slot`: "내일 오전 10시 신림역, 오후 5시 판교역 일정 사이에 홍대에서 90분짜리 약속 잡을 빈 시간 있어?" → 약속 가능 창(start~end).
4. **모호한 장소 되묻기** → `search_place`: "시청역이 어디야?" → 단일특정 안 되고 후보 여러 개(전국 시청역) 되물음(ADR-009).
5. **날씨 단독 조회** → `get_weather`: "오늘 저녁 7시 강남역 날씨 어때?" → 단기예보 슬롯(강수확률·기온), 지평 밖이면 확인 불가(날조 금지).

### 확장 로드맵 — Calendar-backed Schedule Assistant (티어 2, ADR-024)
- [ ] 톡캘린더 REST **scope 권한 신청**(승인 지연 리스크 — 선행 필수)
- [ ] `CalendarClient` 인터페이스 + 1차 구현체 `KakaoTalkCalendarClient`(조회 — 티어 1 읽기 조언)
- [ ] `CalendarSource`로 `need_events` 자리 채움(기존 5개 tool 계약 불변·익명 모드 보존)
- [ ] OAuth 토큰 스토어 설계(상태는 여기 국한 — 무상태 해제 지점, `DEPLOY.md` "세션/DB 없음" 전제 재검토)
- [ ] 쓰기 tool 신설(티어 2 — "출발" 이벤트 등록·알림, 되먹임 방지 태깅, 사용자 트리거·동의)
- [ ] 미결 결정: 출발지(집) 처리(캘린더엔 목적지만 — `RESEARCH-features.md:73` ⓐ)

## 다음 작업 (즉시)
**✅ B2 배차대기 버퍼(경쟁 리서치 "실시간 인지"의 무상태 실현) — 135 tests green, ruff clean.**
- ODsay `intervalTime`(subPath 레벨, 버스·지하철 다 있음 — 실측 확인)을 파싱해 버퍼를 **배차간격 인지**로. 첫 승차=배차 전체(놓치면 통째 대기)·환승 연결=절반, 임계값 10분 미만은 base 흡수, leg당 상한 15분(초과는 note "시간표 확인 권장"). `note`+`buffer_breakdown["headway"]`로만 노출 → **출력 스키마 불변**(PlayMCP 재등록 리스크 없음).
- **이중계산 버그 수정**: 기존 `per_transfer(환승×3)`는 환승 도보(이미 totalTime 포함)를 중복 계상 → 제거하고 배차대기로 대체. base는 "배차miss"를 빼고 발권·승강장·현실오차만.
- **스코프**: `plan_departure`만. `itinerary`(review_schedule/find_slot)는 LegInput/GapInput에 배차 데이터가 없어 기존 환승 폴백 유지(배차 안내도 그 도구엔 미노출 — 도구별 일관성). 지하철 확정 시간표(B3 `subwayPathSchedule`)는 심사 후.
- **다음**: 스키마 불변이라 발견 8(세마포어)과 함께 **KC 재배포만** 하면 반영(재등록 불필요) → 아래 PlayMCP 등록 단계로. 근거 `docs/RESEARCH-features.md`·설계 grilling.

---
**✅ v1.1 일정 매니저(branch `feat/schedule-manager`) — 100 tests green, 커버리지 98%, ruff clean.**
- 정체성 전환: "언제 출발" → **일정 위 시간 최적화**(AI 일정 매니저). 도구 3→5. ADR-012.
- 신규: `engine/itinerary.py`(순수, build_itinerary·find_slots) + `review_schedule`(이동 끼운 타임라인)·`find_available_slot`(빈 시간) + 모델(ScheduleEvent·Itinerary·SlotResult). 지오코딩 메모이즈(ADR-003), 다구간 병렬 gather.
- **이벤트 소스/엔진 분리**: 캘린더는 우리가 안 읽음 — 익명(LLM 입력)·호스트 캘린더MCP(`events` 인자)·본선 서버 OAuth 셋 다 동일 엔진. `events` 없으면 `need_events`. 본선=GoogleCalendarClient+OAuth만 얹음(무상태 해제).
- 스모크가 적발해 고친 버그: **ODsay `error`가 list(`[{code,message}]`)로도 옴**(앞엔 dict·`msg`) → dict/list·msg/message 모두 처리 + 테스트.
- ✅ **실 API HTTP 스모크 통과**(`scratchpad/schedule_smoke.py`): review_schedule 신정역→신림(출발12:24,28분)→판교(출발16:15,37분) 653ms, find_available_slot 신림역 90분 빈틈 11:54~16:15 527ms. SLA p99 3s 여유.
- ⚠️ **ODsay는 IP 허용목록(키별 등록 IP) 제한이 있음** — 등록 IP와 호출 IP 불일치 시 `ApiKeyAuthFailed`(quota 아님). 로컬은 현재 공인 IP 등록으로 해결. **배포 시 KC 서버 공인 IP를 ODsay 허용목록에 반드시 등록**(아래 잔여 액션).
- 3-tool 배포본은 `feat/data-clients` 브랜치에 폴백 보존.

---
**(이전) ✅ A·B·C + 로컬 HTTP 스모크 + 날씨 격리 + 갭 테스트 — 84 tests, 97%. 실 API E2E 확인.**
- 스모크가 적발해 고친 3건:
  - **장소 해소 재설계(ADR-009)**: 카카오가 역을 호선별로 쪼개 줘 기존 "exact 유일"론 전부 unresolved. → 타입필터(SW8)→base名 exact→좌표 클러스터링(1km)→판정. `PlaceRef.category` 추가. 신도림역/강남역/서울역 해소·시청역(전국) 되묻기 검증.
  - **429/408 재시도(ADR-010)**: 4xx를 일괄 영구 처리해 KMA 429가 weather=null로 삼켜짐. → 429·408은 재시도. 세 클라이언트 일괄.
  - **날씨 timeout 격리(ADR-011)**: best-effort 날씨가 핫패스를 SLA 코앞(실측 2750ms)까지 끌었음. → KMA 클라 `max_retries`·`timeout` 맥락별 주입. 핫패스=재시도0+httpx(c1.0/r1.8)+`wait_for(2.0s)`; 단독=재시도 유지+read4s; `gather(return_exceptions)`로 날씨 죽어도 경로 격리. **예산 2000ms는 실측 역산**(지오코딩 콜드 p95 85 + ODsay p95 527 + 오버헤드 83, 마진~830).
- 실측: 핫패스 정상 **~480–580ms**(SLA p99 3s 여유, 메모이즈 없이도). 단독 get_weather는 느린 KMA에도 끝까지 시도(실측 1746ms·성공). KMA 느려도 핫패스는 ~2.2s로 묶임.

**다음 = D. 마감·배포(외부 등록 전까지).** `.dockerignore`·`README` → **Dockerfile(키 3종 ARG, DB COPY 없음)** amd64 빌드 → MCP Inspector 점검.
- ⚠️ 그 다음(ghcr push·KC 등록·PlayMCP 등록·심사요청)은 **키/되돌리기 어려운 외부 단계 → 사용자 확인 후 진행.**
- ⚠️ **실제 겪음(2026-07-02)**: `.env` shell `source`는 ODSAY 키의 `/`로 깨져 KAKAO가 빈 값→카카오 401. 빌드·스크립트는 **shlex 안전 추출**(DEPLOY.md 1단계), 서버는 `load_env` Python 파서 사용. `source .env` 쓰지 말 것.

## 핵심 컨텍스트 (잊으면 안 됨)
- **API 키 3종**: `.env`의 `ODSAY_API_KEY`·`KMA_SERVICE_KEY`·`KAKAO_REST_KEY`(gitignore). 하드코딩 금지. KC 배포 시 이미지에 build-arg로 굽기(private 레지스트리).
- **무상태**: 출발지·목적지·도착시각은 매 호출 인자. 자연어 추출은 호스트 LLM.
- **store 없음**: 경로·날씨 라이브. 지오코딩만 인메모리 메모이즈(ADR-003).
- **좌표/시간 규약**: x=경도·y=위도, KST. swap·시간대 버그 주의.
- **ODsay 한계(실측 정정)**: totalTime은 도보(access·환승·egress) **포함**하나 시간 파라미터 없어 미래 배차/막차/급행 미반영(평균) → 심야/저빈도 후처리(ADR-008) + 디스클레이머. `subwayPathSchedule`로 v1.1 시간 인지.
- **버퍼·날씨 정책**: 버퍼=base(발권·승강장·현실오차)+배차대기(headway, ODsay intervalTime 기반 — 첫차 전체·환승 절반·임계값10·상한15; **plan_departure 한정**, B2). 도보는 totalTime 포함이라 제외, 날씨는 가산 아닌 **안내**만(ADR-007).
- **경로 큐레이션**: 최소시간(=추천)·최소환승·최소도보 + mode 라벨, 선호 선택은 LLM(ADR-008).
- **안전 원칙**: 좌표 특정 못 하면 unresolved, 예보 지평 밖이면 None, 항상 디스클레이머.

## 잔여 사용자 액션 (대부분 완료 — 참고 기록)
- [x] **ODsay** API 키 발급(lab.odsay.com, 무료 Basic — 개인/5인이하). ✅ 발급·반영
- [x] **카카오 로컬** REST 키 발급(developers.kakao.com). ✅
- [x] **기상청 단기예보** 활용신청(공공데이터포털 15084084). ✅
- [x] 3종을 `.env`에 작성(`.env.example` 참고). ✅ (배포 이미지엔 build-arg로 baked)
- [x] **ODsay 허용 IP** — KC egress 고정 IP `210.109.82.101` 등록 → 라이브 인증 통과. ⏳ `210.109.54.0/24` 추가 등록 ODsay 재문의 중. ⚠️ 로컬 개발은 현재 공인 IP 등록 필요(장소 이동 시 갱신).
- [x] (배포 단계) ghcr PAT(`write:packages`)·KC 콘솔 등록 — ghcr push·KC Endpoint 발급 완료.

## 명령어
- 테스트: `.venv/bin/pytest -q`
- 린트: `.venv/bin/ruff check .`
- (개발) 서버: `python -m app.server`
- 실 API 픽스처 수집: `set -a; source .env; set +a; <스크립트>`

---
*규칙: 큰 단계가 끝날 때마다 이 파일의 체크박스·"다음 작업"을 갱신한다.*
