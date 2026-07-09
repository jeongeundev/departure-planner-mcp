# DEPLOY — 언제나가(Eonjenaga) 배포 체크리스트

KC(카카오클라우드) → PlayMCP 등록·심사. **모든 외부 단계는 사용자 계정.**
명령의 `<...>`는 본인 값으로 치환. ✅ **이미지/빌드 = 코드만**(시크릿은 KC 런타임 env/시크릿으로 **주입**, 안 구움 — ADR-029 2026-07-08b).
**등록 방식 = KC Git 소스 빌드(private repo) 확정**(사용자 2026-07-08 — KC가 private repo 실빌드 지원 확인). 시크릿 주입으로 굽기 강제가 사라져 Git 소스로 전환. 이미지(ghcr)는 폴백으로만 보존(§2 방식 B).

---
## 0. 사전 점검 (로컬, 완료 상태)
- [x] `pytest` 100 green · `ruff` clean
- [x] HTTP 스모크 + 컨테이너 E2E 통과 (review_schedule 실 타임라인)
- [x] MCP Inspector: 도구 5개·annotations 5종·설명 ≤1024+Eonjenaga·kakao 부재
- [x] `.env`에 키 3종 채워짐 (ODsay 43 / Kakao 32 / KMA 64 chars)
- [ ] ⚠️ **ODsay 허용 IP에 "빌드/배포 서버가 호출할 IP"가 등록됨** (KC 서버 공인 IP — 3단계 참조)

## 1. 빌드 = 코드만 (방식 무관) + 주입 env
- **Git 소스 방식(1순위)**: 로컬 빌드 불요 — **KC가 repo의 `Dockerfile`을 자체 빌드**(amd64). 로컬은 아래 스모크로 Dockerfile만 검증.
- **이미지 폴백**: `scripts/deploy_build.sh`(= `docker buildx build --platform linux/amd64 -t eonjenaga --load .`) → ghcr(§2 방식 B).
- 어느 방식이든 시크릿은 이미지/빌드에 없다. 아래 "주입 env"를 **KC 등록 시 런타임 env/시크릿으로** 넣는다.

### 주입 env 목록 (auth8 빌드)
- 🔴 **시크릿(9)**: `ODSAY_API_KEY`·`KAKAO_REST_KEY`·`KMA_SERVICE_KEY`·`MCP_TOKEN_CIPHER_KEY`(Fernet)·`USERSTORE_DB_URL`(**`?sslmode=require` 포함**·Supavisor 세션 풀러 5432, 슬롯 소진 시 6543=자동 `statement_cache_size=0`)·`KAKAO_CLIENT_SECRET`·`MCP_OAUTH_CLIENT_SECRET`·`MCP_JWT_SECRET`·**`KAKAO_ADMIN_KEY`**(대표 어드민 키 = unlink 웹훅 진위 검증 `Authorization: KakaoAK`; 카카오 콘솔 앱 설정→앱 키→어드민 키. **KC secret 슬롯 5개 소진 → env 변수로 주입**, API 키 3종과 동일 방식)
- 🟡 **설정(5)**: `MCP_ISSUER_URL`(=KC 엔드포인트)·`MCP_OAUTH_CLIENT_ID`·`MCP_JWT_KID`·`KAKAO_REDIRECT_URI`(=`{issuer}/kakao/callback`)·`PLAYMCP_REDIRECT_URI`(=PlayMCP mcpId 콜백)
- 🟢 **옵션**: `MCP_CLIENT_SCOPES`(기본 `calendar`)·`MCP_ALLOWED_HOSTS`(KC 호스트)·`USERSTORE_STATEMENT_CACHE_SIZE`(6543 수동 override — 자동감지라 보통 불요)
- 이미지 ENV(주입 아님): `MCP_TRANSPORT=http`·`HOST=0.0.0.0`·`PORT=8080`. **컨테이너 포트 = 8080**(KC 포트 지정 UI로 선언).
- ⚠️ **불변식**: `USERSTORE_DB_URL` 필수 · `USERSTORE_ALLOW_SQLITE` **설정 금지**(fail-fast) · `KAKAO_ADMIN_KEY` 필수(**미설정 auth 빌드는 부팅 실패** — 무인증 파괴적 `/kakao/unlink` 방지). 엔드포인트 종속 3키(issuer·KAKAO/PLAYMCP redirect)는 KC URL/mcpId 확보 후 확정 → env라 재시작만.

## 1.5 로컬 스모크 (게이트 — Dockerfile·부팅·/health 검증, 방식 무관)
KC가 빌드할 것과 동일한 `Dockerfile`을 로컬에서 검증한다(주입 env로 코드가 라이브 키를 잘 받는지):
```bash
scripts/deploy_build.sh   # 또는 docker build (로컬 검증용 이미지)
set -a; source .env; set +a   # 로컬 스모크는 .env로 주입(굽기 아님)
docker run --rm -d -p 8080:8080 --name eonja-smoke \
  -e ODSAY_API_KEY -e KAKAO_REST_KEY -e KMA_SERVICE_KEY eonjenaga
curl -fsS http://127.0.0.1:8080/health          # → "ok" (liveness)
# MCP Inspector/클라이언트로 search_place("강남역") → resolved 강남역(401 아님) 확인
docker stop eonja-smoke
```
`search_place`가 401이면 키 주입 실패(주입 env 확인). `/health`가 200이 아니면 부팅 실패.

## 2. KC 등록 → Endpoint (방식 A Git소스 = **확정** / 방식 B 이미지 = 폴백 보존)

### 방식 A — KC Git 소스 빌드 (private repo) ✅ 확정
- ✅ **KC private repo 실빌드 지원 확인**(사용자 2026-07-08) — Git 소스로 진행. (프로브는 public repo였으나 실등록서 private 빌드 확인됨.)
- KC 콘솔 → MCP/컨테이너 생성 → **Git 소스** 선택 → repo `jeongeundev/departure-planner-mcp` + **브랜치**(현 배포코드 = `feat/route-planning`; 머지 후엔 `main`) 연결 → private 접근 부여(PAT/GitHub App/deploy key).
- KC가 repo `Dockerfile`을 **자체 빌드**(amd64) → 실행. **시크릿/env 주입(§1 목록) + 컨테이너 포트 8080 + 0.0.0.0**. 공개 HTTPS Endpoint → `https://<kc-host>/mcp`.
- 재배포 = 해당 브랜치에 push → KC rebuild. **ghcr·레지스트리 자격증명·`:latest` 캐시 없음**(이 방식의 이점).
- ⚠️ Dockerfile 변경 반영 확인: `tools/list`에 최신 도구(8도구·`plan_route_schedule` 등) 노출로 검증.

### 방식 B — 이미지(ghcr) 폴백 (미사용 — 방식 A 확정, 비상용 보존)
```bash
scripts/deploy_build.sh                                   # amd64 코드만 이미지
echo "<GHCR_PAT>" | docker login ghcr.io -u <github-id> --password-stdin   # write:packages
docker tag eonjenaga ghcr.io/<github-id>/eonjenaga:latest && docker push ghcr.io/<github-id>/eonjenaga:latest
```
- KC 콘솔 → 컨테이너 생성 → **이미지** 선택 → ghcr private 이미지 pull(레지스트리 자격증명 등록) + 주입 env + 포트 8080.
- ⚠️ 이 환경은 샌드박스가 ghcr.io egress 차단 → docker login/push는 **sandbox 해제**로 실행.
- ⚠️ **`:latest` 캐시** — 재배포 시 **digest 지정**(`ghcr.io/<id>/eonjenaga@sha256:…`)하거나 강제 재pull(실제 겪음, DEVLOG 2026-07-02).
- 이미지에 시크릿 없음 → 가시성 자유(private 유지 무해).

## 3. ⚠️ ODsay 허용목록에 KC 서버 공인 IP 등록
- KC 서버의 **아웃바운드 공인 IP**를 `lab.odsay.com` 키 허용목록에 추가.
- 누락 시 라이브에서 `ApiKeyAuthFailed`(quota 아님). 로컬 테스트 IP와 별개.

## 4. 라이브 검증 (등록 전 게이트)
```bash
# Inspector로 공개 Endpoint 표준 점검:
npx -y @modelcontextprotocol/inspector --cli https://<kc-host>/mcp --transport http --method tools/list
# 예시 발화 1건:
npx -y @modelcontextprotocol/inspector --cli https://<kc-host>/mcp --transport http \
  --method tools/call --tool-name plan_departure \
  --tool-arg origin=신정역 --tool-arg destination=신도림역 --tool-arg arrive_by=2026-07-02T14:00:00
```
- tools/list **8개(auth 빌드) / 6개(익명)**·tools/call 정상이어야 함. (A-8: Inspector를 공개 Endpoint로 8도구 재점검 — 기록이 5도구 시절이라 라이브 재실행.)

## 5. PlayMCP 등록 → 심사
1. PlayMCP 콘솔 "새 MCP 서버 등록" → Endpoint URL 입력 → **"정보 불러오기" 성공** 확인(실패=프로토콜/스펙 문제).
2. **"임시 등록"** (⚠️ 여기서 "등록 및 심사요청" 누르지 말 것) → "도구함에 추가".
3. **PlayMCP AI 채팅으로 충분히 테스트**(도구·예시 발화) → 통과 후에만 **"심사 요청"**(통상 1~2일·최대 7일, 반려 1회 여유).
4. 승인 후 공개 상태 **"전체 공개"로 전환**(기본 "나에게만 공개"면 실사용자 노출 제외).

## 6. 보안·운영 메모
- 이미지 = **코드만**(시크릿 미포함). 시크릿 회전 = **KC env 갱신·재시작만**(재빌드 불요). 키 이미지 아니므로 레지스트리 가시성 자유.
- 로컬 검증 이미지 정리: `docker rmi eonjenaga`.
- **Supabase Free keep-alive**: `.github/workflows/supabase-keepalive.yml`(2일 주기 `SELECT 1`). ⓐ repo secret `SUPABASE_KEEPALIVE_DSN`(**최소권한 롤**·`?sslmode=require`) 등록 ⓑ **schedule은 기본 브랜치(main)에서만 발화** → 배포 전 이 워크플로를 main에 올리거나 데모 전 `workflow_dispatch` 수동 실행.
- ⚠️ **cron은 단일 실패점** → **심사·데모 직전 Supabase 생존 수동 확인**(대시보드 active 또는 keep-alive 수동 실행 1회). **"전체 공개" 전환 시 Pro 승격**(no-pause)로 이 리스크 소멸.
- **sslmode=`require`**(ADR-029 2026-07-08c) — 암호화만·서버 인증서 미검증. 공개 서비스 승격 시 `verify-full` 상향(CA를 `USERSTORE_DB_CA_PEM_B64`로 주입, ADR-029 flip ⑤).
- Calendar-backed(auth8): UserStore(Supabase) 도입으로 핫패스에 authed 시 DB 1콜 추가(서울↔서울 수 ms). 무상태 스케일아웃은 **공유 저장소(Postgres)**가 상태를 담당하므로 유지(replica 안전, ADR-029 R2).
