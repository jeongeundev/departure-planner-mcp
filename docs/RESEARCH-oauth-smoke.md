# Phase C 진입 게이트 — OAuth 스모크 실측 결과 (2026-07-06)

> Phase C(카카오 OAuth + 톡캘린더 read) **구현 착수 전 게이트**의 실측 기록. 근거·계획은 `docs/PROGRESS.md`(Phase C), `docs/ADR.md`(ADR-024/025), `docs/RESEARCH-talkcalendar.md`.
> **원칙**: 토큰 원문(access/refresh)은 저장·기록하지 않는다 — presence/length·필드 구조·pass/fail만 기록. 검증용 생성 리소스는 cleanup 삭제.
> 계측기: 일회성·비커밋 스크립트(scratch, `smoke_talk_calendar.py`) — 본인 카카오 계정으로 실행, 조회는 테스트 서브캘린더로 격리(기존 개인 일정 미접근).

## 확정 엔드포인트 (실호출 검증)
- OAuth: authorize `GET https://kauth.kakao.com/oauth/authorize` · token `POST https://kauth.kakao.com/oauth/token`(**client_secret 필수** — 아래 §1).
- scope 확인: `GET https://kapi.kakao.com/v2/user/scopes` · 토큰정보 `GET https://kapi.kakao.com/v1/user/access_token_info`.
- 캘린더 목록: `GET https://kapi.kakao.com/v2/api/calendar/calendars`.
- 일정 목록: `GET https://kapi.kakao.com/v2/api/calendar/events` · **일정 상세**: `GET https://kapi.kakao.com/v2/api/calendar/event`.
- 서브캘린더 생성/삭제: `POST …/create/calendar` · `DELETE …/delete/calendar?calendar_id=`.
- 일정 생성/삭제: `POST …/create/event`(form: `calendar_id`, `event`=JSON) · `DELETE …/delete/event?event_id=`.
- kapi 인증 = `Authorization: Bearer {access_token}` (로컬 검색의 `KakaoAK` 헤더와 다름 → 신규 클라이언트 필요).

## 스모크 항목별 결과 (1~6 완료 / 5·7·8 진행 예정)

### 1. OAuth 토큰 획득 — PASS
- authorize→콜백 code→token 200. `access_token`·`refresh_token` 정상 발급(원문 미기록).
- `token_type=bearer` · `expires_in≈21600s`(~6h) · `refresh_token_expires_in≈5184000s`(~60일).
- `access_token_info.app_id`가 **REST 키 발급 앱과 동일** → 로컬 검색용 앱 = 톡캘린더용 앱(단일 앱) 확인.
- **교훈(KOE 시퀀스)**: ⓐ redirect_uri는 **`.env`가 아니라 콘솔 [앱]>[플랫폼 키]>[REST API 키]>[리다이렉트 URI]** 에 정확히 등록해야 함(미등록 시 **KOE006**). ⓑ **클라이언트 시크릿 "사용함"** 상태면 token 요청에 `client_secret` **필수**(누락 시 **KOE010** invalid_client). → 구현·배포 시 `KAKAO_CLIENT_SECRET` 환경변수 필요.

### 2. talk_calendar scope 실제 포함 — PASS
- `/v2/user/scopes` → `talk_calendar` **agreed=true**.
- **발견**: 동의 결과 scope가 `talk_calendar` + **`talk_calendar_task`** 2종 부여(할 일 포함). 우리 read는 events만 사용 → **task 스코프는 미사용**(권한만 동반).

### 3. 캘린더 목록 조회 — PASS
- 200. `calendars`=1(기본) · `subscribe_calendars`=2(구독).
- **발견**: **기본 캘린더 객체는 `id` 필드만** 반환(name/color/type 없음). 서브캘린더(사용자 생성)는 `user_…` prefix id. → 열거·선택은 **id 기준**으로 충분(기본 캘린더 표시명은 REST가 안 줌).

### 4. events location / UTC timestamp — PASS (중대 단서: 목록 vs 상세)
- **목록 `/events`**: 시간 = **UTC RFC5545**(`start_at="…T01:00:00Z"`, `end_at` 동형) + `time_zone="Asia/Seoul"`. 이벤트 객체 키 = `[calendar_id, color, id, is_host, is_recur_event, time, title, type]`. **`location` 필드 없음**(넣어 만든 이벤트인데도 목록엔 미포함).
- **상세 `/event`**: 이벤트 객체에 **`location` 포함** — 키 `[name, address, latitude, longitude]` 전부. 좌표 왕복 정확(예: 강남역 lat 37.497942 / lng 127.027621). 시간 동일 UTC + time_zone.
- **결론/영향**:
  - **좌표·장소는 상세 엔드포인트에서만** 얻는다 → 하루 N건이면 **`목록 1콜 + 상세 N콜`(N+1)**. SLA(p99 3s) 방어에 `asyncio.gather` 병렬 필수(ADR-003/012 기존 병렬 패턴 재사용).
  - `title`만 쓰는 폴백은 **MCP 래퍼와 동일한 장소 날조 한계**(`RESEARCH-talkcalendar.md:42`)로 회귀 → **상세 조회 채택이 옳음**. ADR-024/025의 "REST엔 location 있음" 전제는 **유효(단 상세 경로)**.
  - **UTC→naive KST 변환 경계 필요성 실증**(ADR-025 ⓖ) — `KakaoTalkCalendarClient` 경계에서 변환 확정.
  - **잔여 질문**: 위 좌표는 우리가 **넣은 값**의 왕복이다. 사용자가 카카오톡에서 **장소를 찍어** 만든 일정에 좌표가 실리는지는 별도 확인 대상(안 실리면 name/address → 기존 지오코딩 폴백 ADR-009/015/018/022).

### 5. PlayMCP → 서버 토큰 전달 방식 — 사용자 가이드 판별: 순수 α 배제, 표준 MCP OAuth 구현 확정
- **PlayMCP 개발 가이드(제공자용, 사용자 열람) 확정 사항**:
  - ⓐ 등록 서버의 **Redirect URI = PlayMCP 콜백**(`playmcp.kakao.com/…/oauth:callback`).
  - ⓑ MCP 서버가 인증을 지원하면 **표준 MCP OAuth 인증 스펙(2025-03-26) 전체 플로우 구현 필수.**
  - → **순수 α(카카오 토큰 원본을 그대로 받아 직접 호출, 인증 구현 불요)는 배제.** 서버는 최소 MCP OAuth resource server(토큰 검증) 이상을 구현해야 한다.
- **공개 문서 판별(배경)**: PlayMCP `llms/…`는 소비자(외부 에이전트) 측 OTT 온보딩만 다루고 제공자 측 토큰 전달 사양은 공개 문서에 없음(이용가이드는 Notion, 사용자 열람).
- **가이드에 없는 것(미확정)**: 주입 Bearer가 **카카오 access_token 원본인지 PlayMCP 발급 토큰인지** · **refresh 주체** · **토큰 저장 요구 여부**.
- **계측 시도(2026-07-06, throwaway 서버 + cloudflared)**: PlayMCP 등록 폼 '**OAuth 인증**'은 **Client ID·Secret·Authorization/Token Endpoint URL·Scope·Grant Type(AUTHORIZATION_CODE)** 를 받고 Redirect URI를 PlayMCP가 발급. 폼에 **카카오 endpoint를 직접** 넣어 시도 → **카카오 로그인·동의는 통과하나 그 직후 "인증 과정에서 문제가 발생하여 완료하지 못했습니다"로 실패**(우리 서버에 Bearer 미도달, 동의 리셋 후에도 재현).
- **원인 확정 (커뮤니티 참가자 해결 + 자체 검증)**: PlayMCP는 MCP 인가 스펙(2025-06-18)대로 authorize에 **`resource`(RFC 8707 Resource Indicators)** 를 싣고, AS가 **RFC 8414 메타데이터** 제공 + **MCP 서버 audience** 로 토큰 발급하기를 요구한다. **카카오 소비자 로그인은 이 셋 다 미지원** — 자체 검증: `kauth.kakao.com/.well-known/oauth-authorization-server` **→ 404**(`oauth-protected-resource`도 404, OIDC `openid-configuration`만 200). → **카카오를 OAuth AS로 직접 쓰는 방식(우리가 폼에 카카오 endpoint 넣은 방식)은 구조적으로 불가.**
- **결론 = γ 확정**: **우리 MCP 서버가 OAuth Authorization Server를 겸하고, 카카오는 뒷단 로그인으로만 위임**한다(MCP 스펙 "AS may be hosted with the resource server" 허용). 우리 서버가 우리 토큰을 발급하고, kapi 호출용 **카카오 토큰을 보관** → **토큰 스토어 + at-rest 암호화 필수**(β1 '토큰 미저장'은 폐기). 설계·구현 청사진은 아래 "Phase C 인증 설계 방향".

### 6. 서브캘린더 생성/조회 + event calendar_id 지정 — PASS
- `create/calendar` 200 → `calendar_id=user_…`. `create/event`에 `calendar_id` 지정 → 이벤트가 그 캘린더에 귀속.
- 목록·상세 응답 모두 이벤트 **`calendar_id` 필드 echo** → **calendar_id로 직접 소속 식별 가능**.
- **cleanup**: `delete/event` 200 · `delete/calendar` 200 · 재조회로 **gone=True 확인**(생성 리소스 잔존 0).
- **영향**: **전용 서브캘린더 전략 검증됨** — travel block을 전용 캘린더에 넣으면 `fetch_events`가 **calendar_id로 되먹임 자연 제외**(ADR-025 ⓓ). 태그(`type:travel_block`)는 보조.

### 7. unlink 콜백 — docs 판별 PASS(지원 확인), 실화입 테스트는 배포 필요(unlink 미실행)
- **연결 해제 웹훅 지원 확인**(Kakao `developers.kakao.com/docs/ko/kakaologin/callback`): 사용자가 서비스 외부(카카오 계정 관리 페이지·고객센터)에서 앱 연결을 끊으면 카카오가 서비스로 웹훅 전송.
- **payload**: `app_id` · **`user_id`**(앱 스코프 사용자 식별자 = UserStore 삭제 키) · `referrer_type=UNLINK_FROM_APPS`. 서비스는 **3초 내 200 OK** 응답(사용자 없음/오류에도 200).
- **콘솔 설정**: 카카오 로그인 연결 끊기 알림(콜백) URL 등록 필요. **실제 발화 테스트는 공개 배포 엔드포인트 + 실 unlink 필요 → 미실행**(unlink는 사용자 지침으로 실행 금지, 실증은 구현 단계·승인 시). unlink REST(`POST /v1/user/unlink`, 능동 revoke)는 문서 확인만.
- **smoke 5와의 결합 (γ 확정 반영)**: 우리 서버가 카카오 토큰을 **보관**하므로 unlink 웹훅은 **저장 토큰·프로필 삭제 경로**로 중요(`user_id`=카카오 회원번호 = UserStore 키와 동일). 콜백 URL은 우리 서버 엔드포인트로 등록.

### 8. stateless_http + auth 미들웨어 공존 — PASS
- 로컬 ASGI 인메모리 스파이크(포트 미바인딩, 부작용 0) 결과:
  - `FastMCP(stateless_http=True, token_verifier=…, auth=AuthSettings(...))` **생성 OK** · `streamable_http_app()` **빌드 OK**. SDK(`mcp 1.28.1`)는 `stateless=settings.stateless_http`로 세션매니저를 만들고, auth는 **요청별 ASGI 미들웨어**(`AuthenticationMiddleware(BearerAuthBackend)` + `RequireAuthMiddleware`)로 감싼다(세션 비의존, `server.py:950-1014`).
  - **무토큰 → 401**(`WWW-Authenticate` 헤더 포함) · **잘못된 토큰 → 401** · **scope 부족 토큰 → 403** · **유효+scope 충족 토큰 → 인증 게이트 통과**(이후 MCP 처리 단계 진입).
- **결론**: stateless_http와 auth는 **구조적으로 공존**(요청별 검증). Phase C는 **SDK 네이티브 `TokenVerifier`** 로 배선 가능 — ASGI 미들웨어 폴백 불필요.
- 구현 메모: ⓐ 보호 리소스 메타데이터 경로는 `resource_server_url`에서 파생(예 `/.well-known/oauth-protected-resource/mcp`) → 실제 MCP 엔드포인트 경로와 일치시켜야 함. ⓑ StreamableHTTPSessionManager에 **Host 헤더 검사(DNS rebinding 보호)** 존재 → 배포 도메인을 허용 목록에 반영 필요(스파이크의 `test` host는 421).

## 미검증 항목 (구현 전 확인 필요)
- **실사용자 생성 일정의 좌표 유무** (스모크 4 파생): 상세 `/event`가 location 좌표를 돌려주는 것은 확인했으나, 이는 **API로 우리가 넣은 좌표의 왕복**이다. 사용자가 카카오톡 앱에서 **장소를 검색·선택해** 만든 실제 일정에 `latitude`/`longitude`가 실려 내려오는지는 **미검증**. → 좌표가 없으면 `name`/`address` 문자열로 **기존 지오코딩 파이프라인 폴백**(ADR-009/015/018/022). 구현 착수 시 실사용자 일정 1건으로 확인.

## 잠정 결론 (게이트 진행 중)
- 실토큰 read 경로(1~4·6) **PASS** — 톡캘린더 REST 직접 연동의 실사용 근거 확보. **핵심 재검토: location N+1(상세 조회)** 의 SLA 설계.
- 게이트 상태: **1~4·6·8 PASS** · **7 docs-PASS**(웹훅 발화 실증만 배포 시 잔여) · **5 = γ 확정**(우리 서버=OAuth AS + 카카오 뒷단 위임 — 계측 재현 + 커뮤니티 해결 + 자체 검증으로 확정).
- **5 결론(γ)**: 카카오는 MCP-스펙 AS 불가(RFC 8414 `/.well-known/oauth-authorization-server` **404** · RFC 8707 `resource` 미지원). → 우리 서버가 AS 겸함. **토큰 스토어 + at-rest 암호화 필수**(β1 '미저장' 폐기), refresh는 우리가 관리. **C 범위 = 전량**(축소 없음).
- 스모크 스크립트·계측 코드는 **비커밋**(scratch). 본 문서가 게이트의 docs 산출물.

## Phase C 인증 설계 방향 (γ 확정 — 서버가 OAuth AS 겸임)
> 스모크 5 = **γ 확정**: 우리 MCP 서버가 OAuth Authorization Server를 겸하고 카카오는 뒷단 로그인 위임. 아래는 착수 전 설계 초안 — **JWT 구조·Basic 헤더 처리는 커뮤니티 검증 해법**이라 Phase C 구현·라이브로 재검증.

### (a) 인증 배선 구조 (우리 서버 = AS + 카카오 뒷단 위임)
- **SDK 경로**: `FastMCP(auth_server_provider=<OAuthAuthorizationServerProvider>, auth=AuthSettings(issuer_url=<우리 서버>, resource_server_url=<우리 /mcp>, required_scopes=[...]))` — resource-server 전용 `token_verifier` 경로가 **아님**(우리가 AS를 구현).
- **우리 서버가 구현할 엔드포인트**:
  - `/.well-known/oauth-authorization-server` — **우리 자신을 가리키는 RFC 8414 메타데이터**(카카오가 이걸 404로 안 줘서 직접 불가했던 지점).
  - `/authorize` — PlayMCP의 **`resource`(RFC 8707)·PKCE 수신** → 카카오 로그인으로 redirect.
  - `/kakao/callback` — 카카오 code 교환 → **카카오 회원번호(+ access/refresh) 획득** → 우리 auth code 발급 → PlayMCP 콜백 반환.
  - `/token` — PKCE 검증 → **우리 발급 토큰**(JWT: `aud`=우리 서버, `sub`=카카오 회원번호). ⚠️ **PlayMCP는 client 자격을 HTTP Basic 헤더 우선(RFC 6749)으로 보냄** → 공식 SDK 기본 token 핸들러가 이를 **거부**. **Basic 헤더 + body 둘 다 관대하게 파싱** 필수(PlayMCP 특이 함정, 커뮤니티 확인 — "다른 클라이언트는 되는데 PlayMCP만 안 되는" 원인).
- **PlayMCP 폼 설정(정정)**: authorize/token URL = **우리 서버 엔드포인트**(카카오 endpoint 아님 — 그게 실패 원인이었음). client_id/secret = **우리가 정한 임의값**(실인증은 PKCE).
- **카카오 콘솔 Redirect URI** = **우리 서버 `/kakao/callback`**.
- stateless: 인증은 요청별 미들웨어(스모크 8) → 무상태 유지 가능하나 **토큰 스토어=영속 상태** 도입.

### (b) UserStore 저장/암호화 (γ 필수형 — β1 '미저장'은 폐기)
- UserStore = ① **카카오 access+refresh(+만료)** — kapi(톡캘린더) 호출용, **카카오 회원번호 키** ② opt-in 프로필. **at-rest 암호화 필수**(토큰=민감). refresh는 **우리가 관리**(만료 전 갱신).
- 우리 발급 토큰(JWT)은 서명·`aud`로 검증(저장 불요). 매 tool 호출: **우리 토큰 검증 → `sub`(회원번호)로 카카오 토큰 조회 → kapi 호출.**
- 삭제 경로 = unlink 웹훅(스모크 7, `user_id`=회원번호) + 사용자 액션.
- 경로·날씨·일정 내용은 계속 비저장(ADR-003). 배포: **공유 토큰 스토어(DB/Redis)** → `DEPLOY.md:84` "세션/DB 없음 스케일아웃" 전제 재검토. ADR-025 ⓒ의 "OAuth 토큰 스토어" 도입이 이로써 **필수로 확정**(옵션 아님).

### 계측 종료 (teardown)
- throwaway 계측 서버는 **직접-카카오 config로는 구조적으로 성공 불가**(위 원인)라 β1/β2 관찰 자체가 무의미 → **teardown**. γ의 실검증은 Phase C에서 **실제 AS 구현**으로 수행(공모전 참가자 다수가 이 방식으로 인증 완료 보고).
- **후속(문서)**: ADR-025를 **γ 확정**으로 갱신 필요(현재 ADR-024/025는 "무상태 해제=토큰 스토어 국한"까지만 — "서버가 AS 겸임 + 카카오 뒷단 위임 + Basic 헤더 처리"를 반영). Phase C 계획서에 위 엔드포인트·JWT·스토어 스키마 반영.
