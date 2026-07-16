# 언제나가 (Eonjenaga) — AI 일정 비서 MCP

일정을 **실행 가능한 계획**으로 바꿔주는 무상태(stateless) MCP 서버.
길찾기 서비스가 아니라, 사용자의 일정을 받아 **언제 출발해야 하는지 · 일정 사이를 언제 이동해야 하는지 · 빈 시간이 언제인지**를 계산하는 **시간 최적화 엔진**이다. 카카오 PlayMCP 등록을 목표로 한다.

> 핵심 차별점: **도착 시각 역산**(한국 앱/API엔 없고 구글맵만) + **막차 역산** + 자연어 + **일정 위 시간 최적화**(다구간·빈 시간). 지도앱·LLM 단독으로는 못 한다.

## 핵심 설계 — "Input은 다양, Engine은 하나"
모든 입력은 `Event[]` 형태로 표준화되어 순수 Planning Engine으로 전달된다. 엔진은 일정이 어디서 왔는지 모른다.

```
자연어 / (V2) Google Calendar / Outlook / ICS …
        ↓  (Input Provider — 호스트 LLM 또는 V2 서버 OAuth)
     Event[]   {title, place, start, end?}
        ↓
   Planning Engine (순수, 외부 의존 0)
        ↓
출발시각 · 이동계획 · 빈 시간
```

- **MVP**: Input Provider = 호스트 LLM. 사용자가 "내일 13시 신림, 17시 판교"라고 말하면 LLM이 `Event[]`로 변환해 도구에 넘긴다. 캘린더는 우리가 직접 읽지 않는다 → 무상태·무인증 유지.
- **V2(향후 검토)**: 캘린더 연동(예: `GoogleCalendarClient` + OAuth)으로 서버가 직접 일정을 읽는 방향. **엔진·도구·응답은 불변** — Input Provider만 확장. (현재는 익명 읽기전용으로 완결, ADR-032)

## 도구 (8개, 전부 읽기전용·무상태)
| 도구 | 의도 |
|---|---|
| `search_place(query)` | 장소/역명 → 좌표 후보. 모호성 해소(단일특정은 ADR-009 4단계). |
| `plan_departure(origin, destination, arrive_by, buffer_minutes?)` | **단일 약속**: 하나에 늦지 않으려면 언제 나가 → 출발시각 + 경로 대안·여유·날씨. **핵심·최빈 의도이자 이동 계산 코어.** |
| `estimate_arrival(origin, destination, depart_at?, buffer_minutes?)` | **정방향**: 지금(또는 T시) 나가면 몇 시 도착 → 최조 도착 경로+대안·도착 날씨. 역산의 반대(ADR-033). |
| `plan_last_departure(origin, destination, buffer_minutes?)` | **막차 역산**: 막차 안 끊기고 가려면 언제까지 출발 → `min_i(구간 막차 − 누적) − 버퍼`. 지하철 + **서울 시내버스**(정류소별 막차, ADR-035). |
| `get_weather(place, at_time)` | 특정 장소·시각 단기예보(지평 밖이면 확인 불가). |
| `review_schedule(events?, start_from?, buffer_minutes?)` | **하루(여러 일정)를 실행 가능한 계획으로**: 구간 이동 끼운 타임라인 + 구간별 출발추천. 비서 확장. |
| `find_available_slot(place, duration_minutes, events?, buffer_minutes?)` | 기존 일정 사이 약속 가능 빈 시간대. |
| `plan_route_schedule(visits, start_from?, end_place?, depart_at?, finish_by?, buffer_minutes?)` | 여러 장소의 **저이동 방문 순서**(동선) 추천 + 타임라인. |

- `events`가 없으면 `status=need_events`를 반환 → 호스트가 사용자에게 묻거나 캘린더에서 채워 재호출(듀얼모드).
- **실시간 enrichment(ADR-035, 선택 키)**: 임박(≤15분)·서울 첫 승차 leg이면 `estimate_arrival`·`plan_departure`에 실시간 도착(**지하철·버스**)을 "지금/N분 뒤 나가세요"류 **출발 타이밍 조언**으로 병합. 원시 도착 나열이 아니라 우리 계산에 융합해 노출(지도앱과 차별점). 비서울·비임박·키 미설정이면 배차평균으로 graceful degrade.
- v-next: `suggest_meeting_place`(중간/만남 장소 추천)·버스 대안노선 최늦 막차.

## 외부 API
- **카카오 로컬** — 지오코딩(장소·역명 → 좌표). `Authorization: KakaoAK` 헤더.
- **ODsay** — 대중교통 경로·소요시간·환승·요금 + 지하철 시간표/막차(subwayPathSchedule)·버스 노선 상세. (경로는 실시간 아닌 평균값 → 디스클레이머)
- **기상청 단기예보** — 날씨 **안내만**. 시간 계산엔 절대 미참여(ADR-007). "비 예보니 우산 챙기세요"는 안내이지 출발시각 가산이 아니다.
- **(선택) 서울 실시간·버스** — 서울 열린데이터 지하철 실시간(`realtimeStationArrival`) + 서울 버스 BIS(`ws.bus.go.kr`: 정류소별 막차 `getStaionByRoute`·실시간 `getStationByUid`). 첫-leg 실시간·서울 버스 막차 resolved(ADR-035). 미설정이면 배차평균/`unsupported`로 안전 강등.

역산 공식: `추천 출발 = 도착시각 − ODsay 이동시간 − 버퍼(base + 배차대기 headway, ADR-014)`. 버퍼의 모든 분(分)은 설명 가능. 막차 역산은 배차대기 없이 `min_i(구간 막차 − 누적) − base`.

## 코드 구조
```
app/
  engine/      순수 로직(외부 의존 0): geo·forecast·buffer·schedule·itinerary·last_train·realtime
  services/    외부 호출 격리(httpx): kakao_client·odsay_client·kma_client·seoul_subway_client·seoul_bus_client
  matching.py  장소명 → 좌표 단일특정(ADR-009)
  planner.py   DeparturePlanner — 이동 계산 공통 레이어(plan_departure·estimate_arrival·review_schedule·find_available_slot 공유)
  service.py   TripService — 지오코딩→경로→날씨→역산/타임라인/빈틈/막차 오케스트레이션(FastMCP 무의존)
  server.py    FastMCP 글루(도구 8개 등록, 익명 읽기전용)
  models.py    Pydantic 응답(전부 disclaimer)
docs/          PRD·ARCHITECTURE·ADR·PROGRESS·LEARNING·DEVLOG
```

## 로컬 개발
```bash
python -m venv .venv && source .venv/bin/activate
pip install -e ".[dev]"

pytest                 # 테스트 (현재 414 tests green)
pytest --cov=app       # 커버리지
ruff check .           # 린트

python -m app.server                       # 개발 실행 (stdio)
MCP_TRANSPORT=http python -m app.server     # HTTP 실행 (기본 127.0.0.1:8000/mcp)
```

### API 키
`.env.example`를 `.env`로 복사해 키를 채운다(`.env`는 커밋 금지).
- **필수 3종**: `KAKAO_REST_KEY`(지오코딩) · `ODSAY_API_KEY`(경로) · `KMA_SERVICE_KEY`(날씨).
- **선택 2종(서울 실시간·버스 막차, ADR-035)**: `SEOUL_SUBWAY_KEY`(지하철 실시간 도착) · `SEOUL_BIS_KEY`(서울 버스 막차·실시간). 미설정이면 배차평균/`unsupported`로 graceful degrade — 기능이 조용히 사라지지 않고 근거를 명시한다.

⚠️ API를 치는 명령 앞에 `set -a; source .env; set +a`로 수동 소싱한다(자동 로드 없음).
⚠️ **ODsay 키는 IP 허용목록 제한** — 호출하는 곳(로컬/배포 서버)의 공인 IP를 `lab.odsay.com`에 등록해야 한다. 불일치 시 `ApiKeyAuthFailed`.

## 빌드 & 배포 (PlayMCP in KC)
KC는 repo의 Dockerfile을 amd64로 빌드하고, **API 키(필수 3종 + 선택 2종)는 이미지에 굽지 않고 KC 런타임 env/시크릿으로 주입**한다(익명 읽기전용이라 OAuth·DB 시크릿 없음).

배포 흐름: feat 브랜치 push → KC rebuild(공개 Endpoint 발급) → **ODsay 허용목록에 KC 서버 IP 등록** → PlayMCP 콘솔 등록("정보 불러오기"가 tools/list 자동 조회) → 임시 등록 → AI 채팅 테스트 → 심사 요청. (상세: `docs/DEPLOY.md`)

로컬 이미지 스모크(선택):
```bash
docker buildx build --platform linux/amd64 -t eonjenaga --load .   # scripts/deploy_build.sh
```

## 제약 (PlayMCP 준수)
- **무상태**(no session) · **개인정보 미취급** · Streamable HTTP · MCP 프로토콜 `2025-03-26`~`2025-11-25`.
- **서버명·도구명에 "kakao" 금지**(내부에서 카카오 API 사용은 무방).
- 경로 정보 **powered by ODsay**(ToS 표기 의무).

## 라이선스 / 출처
경로 정보 powered by ODsay · 날씨 기상청 단기예보 · 지오코딩 카카오 로컬.
