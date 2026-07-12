# DEPLOY — 언제나가(Eonjenaga) 배포 체크리스트

KC(카카오클라우드) → PlayMCP 등록·심사. **모든 외부 단계는 사용자 계정.**
명령의 `<...>`는 본인 값으로 치환. ✅ **이미지/빌드 = 코드만**(시크릿은 KC 런타임 env/시크릿으로 **주입**, 안 구움 — ADR-029 2026-07-08b).
**등록 방식 = KC Git 소스 빌드(private repo) 확정**(사용자 2026-07-08 — KC가 private repo 실빌드 지원 확인). 시크릿 주입으로 굽기 강제가 사라져 Git 소스로 전환. 이미지(ghcr)는 폴백으로만 보존(§2 방식 B).

> **익명 읽기 6도구(ADR-032).** 톡캘린더 write가 사업자 등록 벽에 막혀 write 2도구·OAuth AS·UserStore(Supabase)·Fernet 토큰암호화를 제거했다. 서버는 **인증 없는 읽기전용**(search_place·plan_departure·get_weather·review_schedule·find_available_slot·plan_route_schedule)으로 완결 — 주입 시크릿이 **API 키 3종**으로 축소됐다.

---
## 0. 사전 점검 (로컬, 완료 상태)
- [x] `pytest` green · `ruff` clean
- [x] HTTP 스모크 + 컨테이너 E2E 통과 (review_schedule 실 타임라인)
- [x] MCP Inspector: 도구 6개·annotations 5종·설명 ≤1024+Eonjenaga·kakao 부재
- [x] `.env`에 키 3종 채워짐 (ODsay 43 / Kakao 32 / KMA 64 chars)
- [ ] ⚠️ **ODsay 허용 IP에 "빌드/배포 서버가 호출할 IP"가 등록됨** (KC 서버 공인 IP — 3단계 참조)

## 1. 빌드 = 코드만 (방식 무관) + 주입 env
- **Git 소스 방식(1순위)**: 로컬 빌드 불요 — **KC가 repo의 `Dockerfile`을 자체 빌드**(amd64). 로컬은 아래 스모크로 Dockerfile만 검증.
- **이미지 폴백**: `scripts/deploy_build.sh`(= `docker buildx build --platform linux/amd64 -t eonjenaga --load .`) → ghcr(§2 방식 B).
- 어느 방식이든 시크릿은 이미지/빌드에 없다. 아래 "주입 env"를 **KC 등록 시 런타임 env/시크릿으로** 넣는다.

### 주입 env 목록 (익명 읽기 6도구)
- 🔴 **시크릿(3)**: `ODSAY_API_KEY`·`KAKAO_REST_KEY`·`KMA_SERVICE_KEY`. **이게 전부** — 인증(OAuth AS·JWT·Fernet)·UserStore(Postgres) 제거로 auth env 일체 불요.
- 이미지 ENV(주입 아님): `MCP_TRANSPORT=http`·`HOST=0.0.0.0`·`PORT=8080`. **컨테이너 포트 = 8080**(KC 포트 지정 UI로 선언).
- ⚠️ **불변식**: 키 3종만 있으면 부팅·라이브 정상. **인증 관련 env(issuer·client id/secret·jwt·cipher·db url·redirect·admin key·allowed hosts)는 주입하지 않는다**(ADR-032 익명 전환으로 제거).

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
- KC 콘솔 → MCP/컨테이너 생성 → **Git 소스** 선택 → repo `jeongeundev/departure-planner-mcp` + **브랜치**(익명 전환 브랜치, 머지 후엔 `main`) 연결 → private 접근 부여(PAT/GitHub App/deploy key).
- KC가 repo `Dockerfile`을 **자체 빌드**(amd64) → 실행. **시크릿/env 주입(§1 목록, 키 3종) + 컨테이너 포트 8080 + 0.0.0.0**. 공개 HTTPS Endpoint → `https://<kc-host>/mcp`.
- 재배포 = 해당 브랜치에 push → KC rebuild. **ghcr·레지스트리 자격증명·`:latest` 캐시 없음**(이 방식의 이점).
- ⚠️ Dockerfile 변경 반영 확인: `tools/list`에 최신 도구(6도구·`plan_route_schedule` 등) 노출로 검증.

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

## 4. 라이브 검증 (등록 전 게이트 — 익명 읽기)
라이브 Endpoint: `https://eonjenaga.playmcp-endpoint.kakaocloud.io/mcp`
```bash
# ① liveness:
curl -fsS https://eonjenaga.playmcp-endpoint.kakaocloud.io/health          # → 200 "ok"
# ② 인증 없음 확인 — OAuth discovery는 404여야 함(AS 제거됨):
curl -s -o /dev/null -w '%{http_code}\n' \
  https://eonjenaga.playmcp-endpoint.kakaocloud.io/.well-known/oauth-authorization-server   # → 404
# ③ Inspector로 공개 Endpoint 무인증 tools/list — 정확히 6도구:
npx -y @modelcontextprotocol/inspector --cli https://eonjenaga.playmcp-endpoint.kakaocloud.io/mcp --transport http --method tools/list
# ④ tools/call 라이브 3종:
npx -y @modelcontextprotocol/inspector --cli https://eonjenaga.playmcp-endpoint.kakaocloud.io/mcp --transport http \
  --method tools/call --tool-name search_place --tool-arg query=강남역
npx -y @modelcontextprotocol/inspector --cli https://eonjenaga.playmcp-endpoint.kakaocloud.io/mcp --transport http \
  --method tools/call --tool-name plan_departure \
  --tool-arg origin=신정역 --tool-arg destination=신도림역 --tool-arg arrive_by=2026-07-02T14:00:00
npx -y @modelcontextprotocol/inspector --cli https://eonjenaga.playmcp-endpoint.kakaocloud.io/mcp --transport http \
  --method tools/call --tool-name get_weather --tool-arg place=강남역 --tool-arg at_time=2026-07-02T14:00:00
```
- 게이트: `/health` 200 · discovery 404(무인증) · tools/list **정확히 6개**(search_place·plan_departure·get_weather·review_schedule·find_available_slot·plan_route_schedule) · tools/call 3종 정상.

## 5. PlayMCP 등록 → 심사
1. PlayMCP 콘솔 "새 MCP 서버 등록" → Endpoint URL 입력 → **"정보 불러오기" 성공** 확인(실패=프로토콜/스펙 문제).
   - ✅ **익명이므로 "정보 불러오기"가 `tools/list`를 자동 조회** → listTools JSON 수동 입력 불필요(OAuth 서버 때만 수동 입력이 필요했음).
2. **"임시 등록"** (⚠️ 여기서 "등록 및 심사요청" 누르지 말 것) → "도구함에 추가".
3. **PlayMCP AI 채팅으로 충분히 테스트**(도구·예시 발화) → 통과 후에만 **"심사 요청"**(통상 1~2일·최대 7일, 반려 1회 여유).
4. 승인 후 공개 상태 **"전체 공개"로 전환**(기본 "나에게만 공개"면 실사용자 노출 제외).
- ⚠️ **기존 등록(mcpId `65773741535198597`)**: 인증(OAuth) 서버로 등록돼 있었음 → 익명 전환 후 **인증을 "없음"으로 수정**(가능하면) 또는 **삭제 후 신규 등록**. redirect/콜백 설정은 auth 제거로 무의미.

## 6. 보안·운영 메모
- 이미지 = **코드만**(시크릿 미포함). 시크릿 회전 = **KC env 갱신·재시작만**(재빌드 불요). 키 이미지 아니므로 레지스트리 가시성 자유.
- 로컬 검증 이미지 정리: `docker rmi eonjenaga`.
- ~~**Supabase Free keep-alive** (`.github/workflows/supabase-keepalive.yml`·`sslmode=require`·egress 실측)~~ — **익명 전환(ADR-032)으로 UserStore(Postgres) 제거 → 불필요. 후속 삭제 대상**(워크플로 파일·repo secret `SUPABASE_KEEPALIVE_DSN`).
- 상태·개인정보 없음(읽기전용) → DB 핫패스 콜·verify-full 승격·replica 상태 공유 이슈 모두 소멸. 무상태 스케일아웃은 저장소 없이 그대로 안전.
