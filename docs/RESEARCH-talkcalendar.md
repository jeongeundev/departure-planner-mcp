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
| `title` | `str \| None` | `title`(summary) | 그대로 | ⚠️ 응답 필드명 미확인 |
| `place` | `str \| None` | `location`(?) | location 문자열(역명/주소) 그대로. **없으면 `None`**(장소 없는 시간 블록) | ⚠️ **응답 포함 여부·포맷 1순위 실측** |
| `start` | `datetime` (필수) | `startAt` / `start.dateTime` | ISO → KST `datetime` | ⚠️ 포맷·타임존 미확인 |
| `end` | `datetime \| None` | `endAt` / `end.dateTime` | ISO → KST, **없으면 `None`** | ⚠️ 포맷·타임존 미확인 |

**실측으로 채울 칸**(⚠️): (1) `location`이 응답에 실리는가·**장소명/주소/좌표 중 무엇**인가, (2) 시간 필드의 **정확한 이름·ISO 포맷·타임존 표기**(KST 오프셋 명시 여부), (3) 종일(all-day) 일정의 시간 표현.
- `place`가 **주소 문자열**이면 우리 지오코딩은 **주소 검색 폴백**으로 좌표 특정(DEVLOG 발견 2). **영문 location**은 `unresolved` 가능(DEVLOG 발견 9).
- `end`가 응답에 없거나 호스트가 누락하면 `review_schedule`은 **시작 시각만으로 역산해 정상 동작**하나, `find_available_slot`은 `end`가 본질적으로 필요(DEVLOG 발견 12).

---

## §3 실측 체크리스트
- [ ] `GetEvent` 응답에 **location 포함 여부·포맷**(장소명 / 주소 / 좌표 중 무엇)
- [ ] `GetEvent` 응답의 **시간 포맷·타임존**(ISO 8601? KST 오프셋 명시?)
- [ ] `review_schedule`이 `events` 없이 호출됐을 때 `status=need_events` → **호스트가 이어서 `GetEvent`를 호출**하는가(체이닝 실동작)
- [ ] **"내일 일정 브리핑해줘" 한 마디**로 `GetCurrentTime`→`GetEvent`→`review_schedule` 체인이 **자발적으로** 일어나는가
- [ ] **두 MCP 동시 도구함 등록 시 도구 선택 혼선**(예: 우리 도구 대신 톡캘린더만 쓰거나, 반대로 톡캘린더를 안 읽고 우리만 부름)
- [ ] `CreateEvent`의 **`location` object 실제 구조**(쓰기 데모 대비 — 시나리오 C)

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
| R1 (main baseline) | | `b2e0412d…` | | |
| R2 (desc 유도 후) | | | | |
| R3 (briefing 후, 조건부) | | | | |

### 시나리오 B — 장소 없는 일정 혼재
- **사전 세팅**: **location 없는 일정**을 하나 이상 포함.
- **발화**: 시나리오 A와 동일.
- **기대**: `place=None` 시간 블록으로 전달되거나, 호스트가 **장소를 되물음**(`ScheduleEvent.place`는 옵셔널).
- **적용 평가**: ⓑ·ⓓ·ⓔ 중심(누락·침묵 여부).

| 라운드 | 측정일 | 서버버전(digest) | 결과(pass/fail) | 관찰 메모 |
|---|---|---|---|---|
| R1 (main baseline) | | `b2e0412d…` | | |
| R2 (desc 유도 후) | | | | |
| R3 (briefing 후, 조건부) | | | | |

### 시나리오 C — 쓰기 연동 (사용자 트리거)
- **발화**: `plan_departure` 후 → "이 출발 일정 캘린더에 넣어줘"
- **기대**: 호스트가 **`CreateEvent`로 이동**(요약 확인 플로우 준수 — §1 CreateEvent 제약).
- ※ **main에는 `calendar_suggestion` 필드가 없음** → 호스트가 우리 **응답 텍스트에서 재료(제목·출발시각·설명)를 스스로 구성**해야 함. **그 성공 여부 자체가 측정 대상.**
- **적용 평가**: 재료 구성 성공/실패 + 확인 플로우 준수.

| 라운드 | 측정일 | 서버버전(digest) | 결과(pass/fail) | 관찰 메모(재료 구성·확인 플로우) |
|---|---|---|---|---|
| R1 (main baseline) | | `b2e0412d…` | | |
| R2 (desc 유도 후) | | | | |
| R3 (briefing 후, 조건부) | | | | |

---

## §6 본선 방향 메모 (기록만, 결정 아님)
- **직접 연동 후보**
  - ⓐ **톡캘린더 REST**(`GET /v2/api/calendar/events` — 장소·좌표 포함 확인, **scope 권한 신청 필요**). 출처 <https://developers.kakao.com/docs/ko/talkcalendar/rest-api>
  - ⓑ **Google Calendar OAuth**(ADR-012에 `google_calendar_client.py`로 기예약, 무상태 해제 지점).
- **보류 자산**
  - **briefing / `calendar_suggestion` 필드** — `feat/briefing-calendar` 5cf7e91, **구현 완료·배포 보류**(개입 사다리 ② 재료).
  - **display 타임라인** — **설계만**(개입 사다리 ③).

---

## 관련 문서
- 상위 프레임·티어 0/1/2 · REST API 확인: `docs/RESEARCH-features.md` (69–76행)
- 이벤트 소스/엔진 분리(무상태): ADR-012 (`docs/ADR.md`)
- 실측 사례: DEVLOG 발견 2(주소 폴백)·발견 7(장소 미상 침묵)·발견 9(영문 unresolved)·발견 12(빈 배열 오해) (`docs/DEVLOG.md`)
- 로드맵·다음 작업: `docs/PROGRESS.md`
