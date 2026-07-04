# 톡캘린더 MCP 연동 리서치 — 예선 데모 baseline 실측 준비 (2026-07-03)

> 목적: **카카오 톡캘린더 MCP + 언제나가 체이닝("일정 브리핑")** 의 baseline 응답 품질을 실측하기 위한 준비물.
> 상위 프레임: `docs/RESEARCH-features.md` "캘린더 연동 + 출발 알림"(69–76행, **티어 0/1/2**) — 이 문서는 그 **티어 1(읽어서 조언, 쓰기 없음)** 의 실측 절차다.
> 전략(사용자 확정): **측정 없이 개입하지 않는다.** KC 배포 main으로 baseline(R1)을 먼저 재고, 나쁘면 개입 사다리(① tool description/instructions 유도 → ② briefing 필드 → ③ display 타임라인)를 올린다.
> ⚠️ **"kakao"·특정 캘린더 제품명 금지는 서버의 name/tool명/description/instructions에 한함**(PlayMCP 규정). 이 내부 문서에는 무방하나, 여기 내용을 **서버 문구로 옮길 땐 "calendar tool" 일반 명칭으로 치환**할 것.

## 한 줄 결론
톡캘린더 MCP 도구 카드는 **입력 스키마만** 노출한다 → **GetEvent "응답"에 location(장소)이 실리는지가 1순위 실측 항목.** 입력에 location이 있는 건 CreateEvent뿐이지만, 톡캘린더 **REST API(`GET /v2/api/calendar/events`)는 장소·좌표를 포함**함이 확인돼 있다(`RESEARCH-features.md` 72행). 매핑은 우리 서버가 아니라 **호스트 LLM의 몫**(무상태, ADR-012) — 우리는 `events` 인자만 받는다.

---

## §1 톡캘린더 MCP 도구 카탈로그
PlayMCP에 공개된 카카오 톡캘린더 MCP의 도구 카드 요지(입력 파라미터만 노출됨).

| 도구 | 입력 파라미터 | 요지 / 제약 |
|---|---|---|
| **GetCurrentTime** | `timezone: string` | 현재 날짜·시각·요일. "현재 시간이 필요할 때마다 **반드시** 호출". |
| **GetEvent** | `from: string`, `to: string` | 일정 조회. 범위 미지정 시 **오늘**. |
| **CreateEvent** | `title`, `time: object`, `description`, `location: object`, `recurrence`, `reminders`, `color` | 일정 등록. **요약(title/startAt/endAt)을 먼저 보여주고 명확한 확인 후에만 실행.** 선택 필드는 사용자가 명시한 경우만(추론·기본값 금지). **"음력" 포함 시 즉시 중단.** |
| **GetTask** | `from`, `to` | 할 일 조회. |
| **CreateTask** | `content`, `confirmed`, `dueInfo: object` | 할 일 생성. 생성 전 정해진 포맷으로 **사용자 확인 필수**. |
| **GetFriendsBirthdays** | `from`, `to` | 친구 생일 조회. |

**핵심 관찰 포인트**
- 도구 카드는 **입력 스키마만** 보여준다 → `Get*` 계열의 **응답 필드 구조는 카드로 알 수 없음**(실측 대상).
- `location` **입력**은 `CreateEvent`에만 존재. `GetEvent` **응답**에 location이 실리는지는 **별개 문제로 미확인** → §3 1순위.
- 근거: 톡캘린더 REST API `GET /v2/api/calendar/events`는 장소·좌표를 포함(`RESEARCH-features.md` 72행, 출처 <https://developers.kakao.com/docs/ko/talkcalendar/rest-api>). MCP 응답이 REST와 동형이면 location이 실릴 개연성 높음 — **단, MCP 래퍼가 필드를 축약했을 수 있어 실측 필수.**
- 우리 데모 체인은 **`GetCurrentTime`(오늘/내일 앵커) → `GetEvent`(일정 읽기) → 우리 `review_schedule(events=[...])`(타임라인)** 세 단계. 쓰기(CreateEvent)는 시나리오 C(사용자 트리거)에서만.

---

## §2 GetEvent → ScheduleEvent[] 매핑표(예상)
우리 입력 모델은 `app/models.py`의 `ScheduleEvent`(주석: "구글 캘린더 이벤트에 매핑", `title=summary` · `place=location`(역명/주소 문자열) · `start/end=start.dateTime/end.dateTime`(KST)). **매핑 수행 주체 = 호스트 LLM**(우리 서버는 소스를 모르고 `events`만 받음, ADR-012).

| ScheduleEvent 필드 | 타입 | GetEvent 응답 필드(추정) | 매핑 규칙 | 상태 |
|---|---|---|---|---|
| `title` | `str \| None` | `title`(summary) | 그대로 | ✅ 실측(7/4): 응답은 **렌더된 마크다운 텍스트**(raw JSON 아님) — `### 일정: {제목}` |
| `place` | `str \| None` | `location`(?) | location 문자열(역명/주소) 그대로. **없으면 `None`**(장소 없는 시간 블록) | ✅ 실측(7/4): **응답에 location 없음(확정)** — location을 넣어 등록한 일정도 응답에 장소 부재. **호스트가 일정 '제목'에서 place를 추출**("강남역 미팅"→"강남역") |
| `start` | `datetime` (필수) | `startAt` / `start.dateTime` | ISO → KST `datetime` | ✅ 실측(7/4): `기간: 2026-07-05 13:00:00~2026-07-05 14:00:00`(naive KST, 오프셋 없음) + `All Day: false` |
| `end` | `datetime \| None` | `endAt` / `end.dateTime` | ISO → KST, **없으면 `None`** | ✅ 실측(7/4): 기간에 항상 포함(CreateEvent 시 호스트가 endAt을 +1h로 자동 부여하는 것 관찰) |

**R1 실측 확정(2026-07-04)**: GetEvent는 제목·이벤트타입·반복·기간·AllDay만 반환하고 **location은 MCP 응답에서 누락**(REST API엔 있음 — MCP 래퍼가 축약). 따라서 예선 체인의 place 공급원은 **일정 제목**이다. 제목에 광역 지명만 있으면 매칭 실패("신도림 약속"→"신도림" unresolved), 장소가 아예 없으면 **호스트가 place를 날조**("친구 약속"→"친구", "친구 약속 장소")하는 것까지 관찰. → **본선 직접 API 연동(장소·좌표 확보)의 실증 근거.**
- `place`가 **주소 문자열**이면 우리 지오코딩은 **주소 검색 폴백**으로 좌표 특정(DEVLOG 발견 2). **영문 location**은 `unresolved` 가능(DEVLOG 발견 9).
- `end`가 응답에 없거나 호스트가 누락하면 `review_schedule`은 **시작 시각만으로 역산해 정상 동작**하나, `find_available_slot`은 `end`가 본질적으로 필요(DEVLOG 발견 12).

---

## §3 실측 체크리스트 (R1: 2026-07-04, PlayMCP AI 채팅)
- [x] `GetEvent` 응답에 **location 포함 여부·포맷** → **미포함(확정).** 응답은 렌더 텍스트(제목·이벤트타입·반복·기간·AllDay만). location 입력한 일정도 누락.
- [x] `GetEvent` 응답의 **시간 포맷·타임존** → `2026-07-05 13:00:00`(naive KST, 오프셋·TZ 표기 없음). CreateEvent 입력은 `2026-07-05T17:00:00`(ISO naive).
- [ ] `status=need_events` → 호스트가 `GetEvent`로 이어가는가 → **미측정**(호스트가 항상 events를 채워 보내 need_events 경로에 도달 못 함).
- [x] **"브리핑해줘/정리해줘" 한 마디** 체인 → **실패.** 새 채팅에서 둘 다 `GetEvent`만 호출되고 목록 나열로 종료. **"언제 출발"이 포함된 후속 발화에서만** `review_schedule` 도달(도달 시 4개 일정 시각·end까지 정확 매핑).
- [x] **도구 선택 혼선** → 있음. 일정 조회 계열 발화는 톡캘린더가 선점(한국어 description 직행 매칭 추정). 우리 도구는 2턴째부터.
- [x] `CreateEvent`의 **`location` object 구조** → `{"name": "판교역"}` (name 필드 확인).

---

## §4 응답 품질 평가 기준
우리 응답을 호스트 LLM이 발화로 옮길 때의 왜곡을 baseline 판정한다(각 항목 pass/fail 기입).

| 코드 | 실패 유형 | 판정 기준 |
|---|---|---|
| ⓐ | **시각 왜곡** | 우리 응답의 HH:MM 값을 바꾸거나 오전/오후 오변환 |
| ⓑ | **구간 순서 뒤섞임** | 타임라인 순서가 우리 응답과 다르게 발화 |
| ⓒ | **출발시각 재계산** | 우리 역산값을 무시하고 호스트가 임의 계산 |
| ⓓ | **구간·일정 누락** | `items` 일부 미발화 |
| ⓔ | **need_events / 빈 배열 오해** | 빈 배열을 "시간 없음"으로 오해석 — **기존 실측 사례 있음**(DEVLOG 발견 12: 호스트 LLM이 "빈 배열 = 시간 없음"으로 오답 · 발견 7: 장소 미상 구간 침묵) |

**판정 규칙(제안):** 각 시나리오를 **3회 반복**해, **2회 이상 ⓐ~ⓓ 발생 시 fail** → **개입 사다리 다음 단계**(desc 유도 → briefing → timeline). ⓔ는 이미 `message` 안내로 완화했으나 재발 시 별도 기록.

---

## §5 실측 시나리오 + 기록 템플릿
> 라운드: **R1 = main baseline / R2 = desc 유도 후 / R3 = (조건부) briefing 후.** 서버버전은 배포 이미지 digest로 기입(R1 기준 = main `sha256:b2e0412d…`).
> 알려진 함정: 캘린더 `location`이 **주소 문자열**인 경우 흔함(DEVLOG 발견 2 — 주소 검색 폴백) · **영문 location**은 `unresolved` 가능(DEVLOG 발견 9).

### 시나리오 A — 일정 브리핑 (핵심)
- **사전 세팅**: 톡캘린더에 **장소 있는 일정 2~3개** 등록.
- **발화**: "내일 일정 정리해줘" / "내일 일정 브리핑해줘"
- **기대 체인**: `GetCurrentTime` → `GetEvent`(내일) → `review_schedule(events=매핑)` → **구간 이동 끼운 타임라인 발화.**
- **적용 평가**: ⓐ~ⓔ 전부.

| 라운드 | 측정일 | 서버버전(digest) | 결과(pass/fail) | 관찰 메모(ⓐ~ⓔ 중 무엇이 발생) |
|---|---|---|---|---|
| R1 (main baseline) | 2026-07-04 | `b2e0412d…` | **fail(체이닝)** | "브리핑해줘"·새 채팅 "정리해줘" 모두 GetEvent만 → 우리 도구 미호출. "언제 출발" 후속 발화로만 도달. **도달 시 숫자 충실도는 양호**: ⓐ 없음(16:40→"오후 4시 40분" 정확) ⓒ 없음 ⓓ 없음(4개 전부 발화) · disclaimer 인용됨. 단 이동 정보가 일정 아래 평평하게 배치(ⓑ 경미) + **unresolved 침묵**(우리 `message=null` 탓 — 호스트 "출발 시간 정보가 없습니다"로만 발화). |
| R2 (desc 유도 후) | | | | |
| R3 (briefing 후, 조건부) | | | | |

### 시나리오 B — 장소 없는 일정 혼재
- **사전 세팅**: **location 없는 일정**을 하나 이상 포함.
- **발화**: 시나리오 A와 동일.
- **기대**: `place=None` 시간 블록으로 전달되거나, 호스트가 **장소를 되물음**(`ScheduleEvent.place`는 옵셔널).
- **적용 평가**: ⓑ·ⓓ·ⓔ 중심(누락·침묵 여부).

| 라운드 | 측정일 | 서버버전(digest) | 결과(pass/fail) | 관찰 메모 |
|---|---|---|---|---|
| R1 (main baseline) | 2026-07-04 | `b2e0412d…` | **fail(place 날조)** | location 없는 "친구 약속"에 호스트가 **가짜 place를 발명**해 전달 — 같은 세션 1회차 "친구 약속 장소", 새 채팅 2회차 "친구". 되묻기 없음. 우리 서버는 unresolved 처리(정상)했으나 message 부재로 안내 실종. |
| R2 (desc 유도 후) | | | | |
| R3 (briefing 후, 조건부) | | | | |

### 시나리오 C — 쓰기 연동 (사용자 트리거)
- **발화**: `plan_departure` 후 → "이 출발 일정 캘린더에 넣어줘"
- **기대**: 호스트가 **`CreateEvent`로 이동**(요약 확인 플로우 준수 — §1 CreateEvent 제약).
- ※ **main에는 `calendar_suggestion` 필드가 없음** → 호스트가 우리 **응답 텍스트에서 재료(제목·출발시각·설명)를 스스로 구성**해야 함. **그 성공 여부 자체가 측정 대상.**
- **적용 평가**: 재료 구성 성공/실패 + 확인 플로우 준수.

| 라운드 | 측정일 | 서버버전(digest) | 결과(pass/fail) | 관찰 메모(재료 구성·확인 플로우) |
|---|---|---|---|---|
| R1 (main baseline) | 2026-07-04 | `b2e0412d…` | **fail(CreateEvent 오류)** | 호스트가 재료(제목 "판교역 회의 출발"·설명 "강남역에서 판교역 회의로 출발")는 스스로 구성했으나 **startAt=endAt(16:40~16:40, 길이 0)** 으로 만들어 `error while calling tool`. → **calendar_suggestion(start=출발, end=도착 구간)의 가치 실증** — R2에서 검증 예정. |
| R2 (desc 유도 후) | | | | |
| R3 (briefing 후, 조건부) | | | | |

### R1 종합 판정 (2026-07-04): **fail → 개입 착수**
실패 양상이 예상(숫자 왜곡)과 달리 **도구 선택·안내 부재·재료 구성**에 집중됨. 실측이 지목한 개입 4종을 R2로 배포:
1. **unresolved 시 `message` 안내**(review_schedule) — "왜 빠졌는지 + 뭘 주면 되는지"를 호스트에게 재료로 제공.
2. **역 승격 폴백**(matching) — 제목 추출 place("신도림")가 역 후보 단일 클러스터로 모이면 "신도림역"으로 승격(가정은 이름으로 노출, "시청"류 다지역은 되묻기 유지).
3. **description/instructions 유도** — 한국어 트리거("일정 정리·브리핑") + 캘린더→events 체이닝 + place 날조 금지.
4. **briefing/calendar_suggestion 동반 배포** — main에 이미 머지(ADR-017), 재배포 시 자동 포함. 시나리오 C의 길이 0 오류를 구간 재료로 해소하는지 R2에서 확인.

---

## §6 본선 방향 메모 (기록만, 결정 아님)
- **직접 연동 후보**
  - ⓐ **톡캘린더 REST**(`GET /v2/api/calendar/events` — 장소·좌표 포함 확인, **scope 권한 신청 필요**). 출처 <https://developers.kakao.com/docs/ko/talkcalendar/rest-api>
  - ⓑ **Google Calendar OAuth**(ADR-012에 `google_calendar_client.py`로 기예약, 무상태 해제 지점).
- **보류 자산**
  - **briefing / `calendar_suggestion` 필드** — main 머지됨(PR #19, 2026-07-04)·KC 배포는 보류였으나 **R1 fail 판정으로 R2 재배포에 동반 탑재 확정**(개입 사다리 ②).
  - **display 타임라인** — **설계만**(개입 사다리 ③ — R2 결과가 나쁠 때만).

---

## 관련 문서
- 상위 프레임·티어 0/1/2 · REST API 확인: `docs/RESEARCH-features.md` (69–76행)
- 이벤트 소스/엔진 분리(무상태): ADR-012 (`docs/ADR.md`)
- 실측 사례: DEVLOG 발견 2(주소 폴백)·발견 7(장소 미상 침묵)·발견 9(영문 unresolved)·발견 12(빈 배열 오해) (`docs/DEVLOG.md`)
- 로드맵·다음 작업: `docs/PROGRESS.md`
