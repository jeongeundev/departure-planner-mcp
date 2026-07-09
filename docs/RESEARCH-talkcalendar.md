# 톡캘린더 연동 실증 근거 — MCP 도구 카탈로그·이벤트 매핑·직접 API 선택 (2026-07-03~04 실측)

> 목적: **카카오 톡캘린더 MCP + 언제나가 체이닝("일정 브리핑")** 을 실측해, Calendar-backed 확장(ADR-024/025)의 provider 선택과 이벤트 매핑 설계의 근거를 남긴다.
> 상위 프레임: `docs/RESEARCH-features.md` "캘린더 연동 + 출발 알림"(69–76행, 아키텍처 단계 티어 0/1/2) — 이 문서는 그 **티어 1(읽어서 조언, 쓰기 없음)** 범위의 실측 절차다.
> ⚠️ **"kakao"·특정 캘린더 제품명 금지는 서버의 name/tool명/description/instructions에 한함**(PlayMCP 규정). 이 내부 문서에는 무방하나, 여기 내용을 **서버 문구로 옮길 땐 "calendar tool" 일반 명칭으로 치환**할 것.

> ⚠️ **정정(2026-07-07, C2 라이브 반증 · ADR-027)**: 이 문서 §6·한 줄 결론의 "톡캘린더 REST는 장소·좌표 포함"은 **우리 앱이 만든 일정 기준의 오판**이었다. C2 라이브 스모크에서 kapi read 정책이 확정됐다 — **kapi 목록/상세는 "우리 서비스가 만든 일정 + 구독 공개 캘린더"에만 풀 필드를 주고, 사용자 본인이 앱/타 서비스로 만든 일정은 `time` 필드만 반환**한다(id 없어 상세 조회 불가). 문서 verbatim + 스코프 무관 + 카카오 스태프 확답(의도된 프라이버시·영구) 3중 확정(`DEVLOG.md` 2026-07-07). **⇒ 사용자 캘린더 자동 read는 구조적으로 불가**, 프로젝트는 **방향 B '등록 창구'**로 피벗했다(자동 read 폐기 → 우리 API로 등록해 우리가 읽는다, ADR-027). 아래 본문은 당시 실측 서사로 보존한다.

## 한 줄 결론
톡캘린더 MCP 도구 카드는 **입력 스키마만** 노출한다 → **GetEvent "응답"에 location(장소)이 실리는지가 1순위 실측 항목.** 입력에 location이 있는 건 CreateEvent뿐이지만, 톡캘린더 **REST API(`GET /v2/api/calendar/events`)는 장소·좌표를 포함**함이 확인돼 있다(`RESEARCH-features.md` 72행). ~~매핑은 우리 서버가 아니라 **호스트 LLM의 몫**~~ **[정정: 위 배너 — REST의 장소·좌표는 우리 앱 생성분에 한함, 사용자 본인 일정은 read 불가]**(무상태, ADR-012) — 우리는 `events` 인자만 받는다.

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

**실측 확정(2026-07-04)**: GetEvent는 제목·이벤트타입·반복·기간·AllDay만 반환하고 **location은 MCP 응답에서 누락**(REST API엔 있음 — MCP 래퍼가 축약). 따라서 MCP 체인의 place 공급원은 **일정 제목**뿐이다. 제목에 광역 지명만 있으면 매칭 실패("신도림 약속"→"신도림" unresolved), 장소가 아예 없으면 **호스트가 place를 날조**("친구 약속"→"친구", "친구 약속 장소")하는 것까지 관찰. → **직접 API 연동(장소·좌표 확보)의 실증 근거**(ADR-024/025의 `KakaoTalkCalendarSource` provider 선택 근거).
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

**판정 규칙(제안):** 각 시나리오를 **3회 반복**해, **2회 이상 ⓐ~ⓓ 발생 시 fail** → 회귀 QA 기준으로 재사용(desc/instructions 조정 또는 응답 구조화 개선 검토). ⓔ는 이미 `message` 안내로 완화했으나 재발 시 별도 기록.

---

## 실측 종합 (2026-07-04)
톡캘린더 MCP 체이닝 실측 결과, 실패 양상은 예상(숫자 왜곡)과 달리 **도구 선택·안내 부재·재료 구성**에 집중됐다: "브리핑해줘" 단독 발화로는 톡캘린더 MCP가 선점해 우리 도구가 호출되지 않고, location 없는 일정은 호스트가 place를 날조하며, `calendar_suggestion` 없이는 호스트가 재료(제목·시각)를 스스로 구성하다 길이 0(`startAt=endAt`) 이벤트 오류를 냈다. 이 관찰이 이어진 개입(unresolved `message` 안내, 역 승격 폴백, description/instructions 유도, briefing/`calendar_suggestion` 배포)의 근거가 됐다 — 각 개입의 코드·라이브 검증 상세는 `docs/DEVLOG.md`(발견 15~20, R1~R4)에 기록돼 있다.

---

## §6 직접 연동 provider 후보
- **톡캘린더 REST**(`GET /v2/api/calendar/events`). 출처 <https://developers.kakao.com/docs/ko/talkcalendar/rest-api>. **`KakaoTalkCalendarSource`로 채택**(ADR-024/025). ⚠️ **정정(C2, 2026-07-07)**: "장소·좌표 포함 확인"은 **우리 앱 생성분 기준**이었다 — kapi는 **우리 서비스 생성분 + 구독 공개 캘린더만 read**를 허용하고 사용자 본인 등록 일정은 `time`만 반환한다(read 불가, 상단 배너·ADR-027). 이 provider는 **write(우리 생성분 좌표 round-trip 라이브 PASS) + 우리 생성분·구독분 read**엔 유효하나, **사용자 캘린더 자동 read엔 무력**하다. 프로젝트는 이 반증으로 방향 B(등록 창구)로 피벗했다.
- **Google Calendar OAuth** — 미검증 후보 provider로 강등(ADR-024 갱신). 구체 구현 클래스명은 문서·코드에서 사용하지 않는다.
- **보류 자산**: `briefing`/`calendar_suggestion` 필드(ADR-017, 구현·배포 완료) — provider 직접 연동 시 이 재료가 `sync_travel_blocks`/`create_calendar_event` 입력으로 이어진다(ADR-025).

---

## 관련 문서
- 상위 프레임·티어 0/1/2(아키텍처 단계) · REST API 확인: `docs/RESEARCH-features.md` (69–76행)
- 이벤트 소스/엔진 분리(무상태), Calendar-backed 확장 결정: ADR-012·ADR-024·ADR-025 (`docs/ADR.md`)
- 실측 사례: DEVLOG 발견 2(주소 폴백)·발견 7(장소 미상 침묵)·발견 9(영문 unresolved)·발견 12(빈 배열 오해)·발견 15~20(R1~R4 톡캘린더 체이닝) (`docs/DEVLOG.md`)
- 로드맵·다음 작업: `docs/PROGRESS.md`
