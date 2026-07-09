# PlayMCP — 배포 채널 플랫폼 요건 (Requirements Baseline)

> **이 파일의 역할.** 카카오 PlayMCP **배포 채널의 공식 요건**을 원문에서 추출한 기준선이다.
> 다른 docs(PRD·ARCHITECTURE·ADR·PROGRESS·CLAUDE.md)는 이 파일을 **상위 기준**으로 따른다.
> 충돌 시 이 파일이 우선한다. 등록 직전 [H. 등록 전 체크리스트]로 대조한다.
>
> **출처.** PlayMCP 개발 가이드 원문(사용자가 직접 확인). MCP 스펙: https://modelcontextprotocol.io/specification/2025-03-26

---

## A. 서버 필수 요건 (하드 — 미충족 시 등록 실패)

| # | 요건 | 비고 |
|---|------|------|
| A1 | **MCP 프로토콜 버전**: 최소 `2025-03-26`, 최대 `2025-11-25` 지원 | 사용 SDK(FastMCP/`mcp`)가 이 범위를 만족하는지 **버전 확인 필수**. 안 맞으면 PlayMCP "정보 불러오기"가 실패하고 곧 등록 실패. |
| A2 | **Streamable HTTP 방식만** 지원 | stdio·SSE 단독 불가. 배포는 HTTP 트랜스포트로. |
| A3 | **Remote MCP 서버만** — 공개된 URL 도메인으로 접근 가능 | 로컬/사설 불가. KC 배포로 공개 Endpoint 확보. |
| A4 | **Stateless 권장** (no session) | 현재(읽기 5도구)는 무상태 설계 ✔. Calendar-backed 확장(쓰기 2도구+UserStore, ADR-024/025)에서 상태는 OAuth 토큰 스토어에 국한 — "권장"이지 하드 요건이 아니므로 위반 아님. |
| A5 | **인증**: 필요 시 OAuth 또는 커스텀 헤더 | 현재는 개인정보 미취급 → 인증 불필요. Calendar-backed 확장 시 플랫폼이 OAuth를 지원(A5 자체가 그 근거). |
| A6 | **MCP Inspector 사전 점검 의무** | 표준 스펙 준수를 등록 전 Inspector로 검증. 설치: modelcontextprotocol.io/docs/tools/inspector |
| A7 | **활발히 운영되는 SDK 사용/참조** | 공식 `mcp` SDK(FastMCP) 사용 → 충족. |
| A8 | **서버명·툴명에 "kakao" 금지** | prefix·suffix·**중간 포함 모두**, 대소문자 무관. 내부에서 카카오 로컬/톡캘린더 API 쓰는 건 무방(식별자/설명에만 노출 금지). |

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
- 언제나가: 현재 5개(읽기), Calendar-backed 확장 목표 7개(읽기 5 + 쓰기 2) — 권장 범위 내지만 상한에 가까워짐(ADR-025 미결 사항).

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
| C1 | **응답속도: 평균 100ms 이내, p99 3,000ms — "필수"** | ⚠️ **최상위 리스크.** 핫패스가 라이브 4콜(지오코딩×2 + 경로 + 날씨)이라 평균 100ms는 외부 API 왕복만으로도 비현실적. **대응을 ADR에 리스크로 명시**: ① `asyncio.gather` 병렬 ② 콜별 timeout ③ 지오코딩 인메모리 메모이즈(적중 시 0콜) ④ graceful degradation(날씨 실패→None) ⑤ 자주 쓰는 역/장소 좌표는 정적 테이블로 선반영 검토. **초기에 실측 스파이크로 p99 확인**하고 등록 검토 대비 해명 준비. |
| C2 | **광고 노출 유도 금지** | 응답에 광고/프로모션 삽입 금지. (단 ODsay ToS의 "powered by ODsay" 출처 표기는 광고 아님 — 출처로 표기) |

---

## D. 배포 — PlayMCP in KC

- 카카오가 **MCP 서버 클라우드를 무상 제공**(PlayMCP in KC), 운영 기간 추후 안내.
- **인당 최대 2대**까지 생성 가능.
- 생성 방식 2가지:
  - **컨테이너 이미지** — Docker 이미지 제작 → 레지스트리(ghcr 등) 등록 → KC에서 가져와 Endpoint 발급. (언제나가 현재 방식)
  - **Git 소스 직접** — Docker 빌드가 막히면 **폴백 옵션**으로 활용 가능.
- 처음 개발은 **로컬에서** 진행·전체 테스트 완료 후 KC 배포 권장.

---

## E. 등록 절차 (순서 엄수 — 상세 명령어는 `docs/DEPLOY.md`)

1. **KC에서 MCP 서버 Endpoint 생성** (컨테이너 이미지 또는 Git 소스).
2. PlayMCP 개발자 콘솔 **"새로운 MCP 서버 등록"** → Endpoint URL 입력 → **"정보 불러오기" 성공해야 함**(실패 = MCP에 문제 있음).
3. **"임시 등록"** 클릭 → "MCP 상세 미리보기" 팝업에서 **"도구함에 추가"**.
4. **PlayMCP AI 채팅으로 충분히 테스트**한 뒤에만 **"심사 요청"** 클릭.
5. **심사 소요: 통상 영업일 1~2일, 최대 7일.** 반려 시 반려 사유 메일 → 다시 임시 저장 상태 → 사유 처리 후 재요청.
6. **승인 후 공개 상태 = "나에게만 공개"** → **"전체 공개"로 전환**해야 실사용자에게 노출됨.

---

## F. 등록 전 체크리스트

- [ ] SDK가 프로토콜 `2025-03-26`~`2025-11-25` 지원 확인
- [ ] Streamable HTTP로 기동 / 공개 URL 접근 가능
- [ ] 서버명·전 툴명에 "kakao" 부재 (대소문자·중간 포함 검사)
- [ ] 전 툴 annotations 5종 값 지정
- [ ] 전 툴 description ≤1024자 · 영문 · `언제나가(Eonjenaga)` 병기
- [ ] 툴 응답이 raw JSON 아님(정제 텍스트/구조화) · result 크기 최소화
- [ ] 광고성 문구 부재
- [ ] **MCP Inspector 통과**
- [ ] p99 ≤ 3s 실측(가능하면 평균도 측정)
- [ ] KC Endpoint 발급 · PlayMCP "정보 불러오기" 성공
- [ ] **임시 등록** → 도구함 추가 → PlayMCP AI 채팅 테스트 완료
- [ ] 심사 요청 → 승인 후 **"전체 공개" 전환**
