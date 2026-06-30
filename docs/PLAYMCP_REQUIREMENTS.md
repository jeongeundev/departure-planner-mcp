# PlayMCP / AGENTIC PLAYER 10 — 요건 기준선 (Requirements Baseline)

> **이 파일의 역할.** 카카오 PlayMCP 공모전 **공식 지침 원문에서 직접 추출한 1차 기준선**이다.
> 다른 docs(PRD·ARCHITECTURE·ADR·PROGRESS·CLAUDE.md)는 이 파일을 **상위 기준**으로 따른다.
> 충돌 시 이 파일이 우선한다. 제출 직전 [H. 최종 체크리스트]로 대조한다.
>
> **사용법.** Claude Code에 이 파일을 주고 "각 항목이 올바른 doc에 반영됐는지 *검증*하고, 빠진 곳만 *패치*하라(임의 재작성 금지)"고 지시한다. [G. docs 반영 매핑]이 어느 항목이 어느 파일로 가는지 알려준다.
>
> **출처.** 공모전 페이지 / PlayMCP 개발 가이드 원문(사용자가 직접 확인). MCP 스펙: https://modelcontextprotocol.io/specification/2025-03-26
> **마지막 대조일:** (작성일 기입)

---

## A. 서버 필수 요건 (하드 — 미충족 시 등록/심사 실패)

| # | 요건 | 비고 |
|---|------|------|
| A1 | **MCP 프로토콜 버전**: 최소 `2025-03-26`, 최대 `2025-11-25` 지원 | 사용 SDK(FastMCP/`mcp`)가 이 범위를 만족하는지 **버전 확인 필수**. 안 맞으면 PlayMCP "정보 불러오기"가 실패하고 곧 등록 실패. |
| A2 | **Streamable HTTP 방식만** 지원 | stdio·SSE 단독 불가. 배포는 HTTP 트랜스포트로. |
| A3 | **Remote MCP 서버만** — 공개된 URL 도메인으로 접근 가능 | 로컬/사설 불가. KC 배포로 공개 Endpoint 확보. |
| A4 | **Stateless 권장** (no session) | 언제나가는 이미 무상태 설계. ✔ |
| A5 | **인증**: 필요 시 OAuth 또는 커스텀 헤더 | 언제나가는 **개인정보 미취급 → 인증 불필요**. OAuth 섹션 해당 없음. |
| A6 | **MCP Inspector 사전 점검 의무** | 표준 스펙 준수를 등록 전 Inspector로 검증. 설치: modelcontextprotocol.io/docs/tools/inspector |
| A7 | **활발히 운영되는 SDK 사용/참조** | 공식 `mcp` SDK(FastMCP) 사용 → 충족. |
| A8 | **서버명·툴명에 "kakao" 금지** | prefix·suffix·**중간 포함 모두**, 대소문자 무관. 내부에서 카카오 로컬 API 쓰는 건 무방(식별자/설명에만 노출 금지). |

---

## B. 도구(Tool) 구성 규칙

### B1. 툴 이름
- 최소 1자, 최대 128자
- 허용 문자: 영어 대소문자(A–Z, a–z), 숫자(0–9), `_`, `-` 만
- 서버 내 **중복 불가**, **대소문자 구분**(`getInfo` ≠ `GetInfo`)
- **툴 이름에 MCP명(서비스명) 포함 불필요** — 카카오가 PlayMCP 지정 prefix를 자동으로 붙임. (언제나가/Eonjenaga를 *툴 이름*에 넣지 말 것. ※ description엔 병기, 아래 B4)

### B2. 툴 개수
- **20개 초과 금지**(하드), **3~10개 권장**
- 과다하면 LLM 툴콜 확률을 떨어뜨림 → 적고 깊게
- 언제나가: 현재 3개(`search_place` / `plan_departure` / `get_weather`) ✔

### B3. 필수 property (모든 툴)
- `name`, `description`, `inputSchema`, `annotations`
- **`annotations` 5종 전부 값 지정**: `title`, `readOnlyHint`, `destructiveHint`, `openWorldHint`, `idempotentHint`
- 언제나가는 전 툴 읽기전용 → 권장값: `readOnlyHint=true`, `destructiveHint=false`, `idempotentHint=true`, `openWorldHint=true`(외부 라이브 API 호출하므로), `title` 지정.

### B4. description 작성
- **영문 작성 권장**
- **MCP 서비스명 포함 필수**, 고유명사로 **영문·국문 병기** (예: `... from 언제나가(Eonjenaga)`)
- **1,024자 이내** (너무 길면 해당 툴 및 *다른 툴* 호출에도 악영향)
- 예시 톤: `Retrieves ... from Melon(멜론)`
- (설계 권장) description에 **"언제 호출 / 언제 비호출"**을 명시해 호스트 LLM의 툴 선택을 유도.

### B5. result(응답) 형식
- **result 크기는 최소한으로** 구성
- error이거나 widget json이 아닌 경우 → **정제된 텍스트(마크다운 등) 권장**. **외부 API 응답(ODsay/KMA/카카오 raw JSON)을 그대로 반환 금지** — 불필요 데이터가 많아 답변 품질 저하.
- 언제나가: `models.py` Pydantic으로 구조화하되, **최종 tool 응답을 raw가 아닌 정돈된 형태로** 내보낼 것을 명시.

---

## C. 성능 · 운영

| # | 요건 | 언제나가 영향 / 대응 |
|---|------|------------------|
| C1 | **응답속도: 평균 100ms 이내, p99 3,000ms — "필수"** | ⚠️ **최상위 리스크.** 핫패스가 라이브 4콜(지오코딩×2 + 경로 + 날씨)이라 평균 100ms는 외부 API 왕복만으로도 비현실적. **대응을 ADR에 리스크로 명시**: ① `asyncio.gather` 병렬 ② 콜별 timeout ③ 지오코딩 인메모리 메모이즈(적중 시 0콜) ④ graceful degradation(날씨 실패→None) ⑤ 자주 쓰는 역/장소 좌표는 정적 테이블로 선반영 검토. **초기에 실측 스파이크로 p99 확인**하고, 심사 대비 해명 준비. |
| C2 | **광고 노출 유도 금지** | 응답에 광고/프로모션 삽입 금지. (단 ODsay ToS의 "powered by ODsay" 출처 표기는 광고 아님 — 출처로 표기) |

---

## D. 배포 — PlayMCP in KC

- 카카오가 **MCP 서버 클라우드를 무상 제공**(PlayMCP in KC). 공모전 목적 외 사용 시 회수 가능, 운영 기간 추후 안내.
- **인당 최대 2대**까지 생성 가능. (언제나가 + 약손 등록 계획의 근거)
- 생성 방식 2가지:
  - **컨테이너 이미지** — Docker 이미지 제작 → 레지스트리(ghcr 등) 등록 → KC에서 가져와 Endpoint 발급. (언제나가 현재 계획)
  - **Git 소스 직접** — Docker 빌드가 막히면 **폴백 옵션**으로 활용 가능.
- 처음 개발은 **로컬에서** 진행·전체 테스트 완료 후 KC 배포 권장.

---

## E. 등록 · 제출 절차 (순서 엄수)

1. **KC에서 MCP 서버 Endpoint 생성** (컨테이너 이미지 또는 Git 소스).
2. PlayMCP 회원가입/로그인 → 개발자 콘솔 **"새로운 MCP 서버 등록"** → Endpoint URL 입력 → **"정보 불러오기" 성공해야 함**(실패 = MCP에 문제 있음).
3. **반드시 "임시 등록"** 클릭. ⚠️ **이 단계에서 "등록 및 심사요청" 누르지 말 것.**
4. "MCP 상세 미리보기" → 팝업에서 **"도구함에 추가"**.
5. **PlayMCP AI 채팅으로 충분히 테스트**.
6. 테스트 완료 후에만 **"심사 요청"** 클릭.
7. **심사 소요: 통상 영업일 1~2일, 최대 7일.** 반려 시 반려 사유 메일(카카오계정 대표이메일) → 다시 임시 저장 상태 → 사유 처리 후 재요청.
8. **승인 후 공개 상태 = "나에게만 공개"** → ⚠️ **반드시 "전체 공개"로 전환** (안 하면 접수 대상 제외).
9. 전체 공개된 MCP **상세페이지 URL 복사** (예: `https://playmcp.kakao.com/mcp/{id}`).
10. 공모전 페이지 → **"Player 예선 참여" 비즈폼**으로 접수. **2개까지** 서버 등록 가능. **제출은 1회만.**
11. 본선 진출 결과는 **카카오톡 채널 메시지**로 개별 안내. (총 20개 본선 진출작 선정)

---

## F. 제출 일정 (역산)

- **최종 제출(심사 요청) 마감: 7/7 [확정]** — 공개 등록엔 심사가 선행돼야 하고 심사는 **최대 약 7일** 걸린다. 7/7까지 제출(심사 요청)한 건은 기간 내 심사 완료 예정이나, 그 이후 제출은 기간 내 심사가 끝나지 않을 수 있다. → **7/7을 최종 제출 마감으로 간주.**
- **심사 1~2일(최대 7일) + 반려 흔함** → **1차 심사 요청은 7/7보다 최대한 앞당겨** 반려 1회 재요청 여유를 확보한다.
  - 그 전에: 로컬 개발 완료 → Inspector 통과 → KC 배포 → 임시 등록 → PlayMCP AI 채팅 테스트.
- **반려는 흔하다**는 전제로 일정을 짠다. 7/7 직전 첫 요청은 재요청 시간이 없어 위험.

---

## G. docs 반영 매핑 (Claude Code 작업 지시용)

| 요건 | 들어갈 파일 | 현재 상태 |
|------|-----------|-----------|
| A1 프로토콜 버전 범위 | CLAUDE.md (PlayMCP 준수) | **추가 필요** (현재 없음) |
| A2 Streamable HTTP | CLAUDE.md | 이미 반영 ✔ |
| A3 Remote 공개 URL | CLAUDE.md / PROGRESS(D) | 이미 반영 ✔ |
| A4 Stateless | CLAUDE.md / ARCHITECTURE | 이미 반영 ✔ |
| A6 MCP Inspector 사전 점검 | PROGRESS(D, 스모크 직전 게이트) | **추가 필요** |
| A7 SDK | CLAUDE.md(기술 스택) | 이미 반영 ✔ |
| A8 "kakao" 금지 | CLAUDE.md | 이미 반영 ✔ |
| B1 툴 이름 규칙 | CLAUDE.md / ARCHITECTURE | 이미 반영 ✔ |
| B1 툴명에 MCP명 불필요 | CLAUDE.md | **추가 필요**(명시) |
| B2 3~10개 | CLAUDE.md | 이미 반영 ✔ |
| B3 annotations 5종 | CLAUDE.md / server.py | 이미 반영 ✔ |
| B4 description 규칙 | CLAUDE.md / ARCHITECTURE(툴 계약) | 부분 반영(호출/비호출 명시 보강) |
| B5 result 정제·raw 금지 | ARCHITECTURE / CLAUDE.md | **추가 필요** |
| C1 100ms·p99 3s | ADR(리스크) / CLAUDE.md | 부분(현재 p99만, 100ms·대응 보강) |
| C2 광고 금지 | CLAUDE.md | 이미 반영 ✔ |
| D 배포 KC/컨테이너·Git폴백 | PROGRESS(D) / ARCHITECTURE | 부분(Git 폴백 추가) |
| E 등록·심사 절차 | PROGRESS(D) | **추가 필요**(임시등록→테스트→심사 순서) |
| E8 전체공개 전환 | PROGRESS(D, 마지막 체크박스) | **추가 필요** |
| F 심사 역산 일정 | PROGRESS(상단) | **추가 필요** |

---

## H. 제출 전 최종 체크리스트

- [ ] SDK가 프로토콜 `2025-03-26`~`2025-11-25` 지원 확인
- [ ] Streamable HTTP로 기동 / 공개 URL 접근 가능
- [ ] 서버명·전 툴명에 "kakao" 부재 (대소문자·중간 포함 검사)
- [ ] 전 툴 annotations 5종 값 지정
- [ ] 전 툴 description ≤1024자 · 영문 · `언제나가(Eonjenaga)` 병기
- [ ] 툴 응답이 raw JSON 아님(정제 텍스트/구조화) · result 크기 최소화
- [ ] 광고성 문구 부재
- [ ] **MCP Inspector 통과**
- [ ] p99 ≤ 3s 실측 (가능하면 평균도 측정·해명 준비)
- [ ] KC Endpoint 발급 · PlayMCP "정보 불러오기" 성공
- [ ] **임시 등록** → 도구함 추가 → PlayMCP AI 채팅 테스트 완료
- [ ] **심사 요청** (7/7까지 — 이후 제출은 기간 내 심사 미완료 위험, 반려 대비 더 일찍 권장)
- [ ] 승인 후 **"전체 공개" 전환**
- [ ] 상세페이지 URL 복사 → 비즈폼 접수 (1회, 최대 2서버)
