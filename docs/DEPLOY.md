# DEPLOY — 언제나가(Eonjenaga) 배포 체크리스트

ghcr(private) → KC(카카오클라우드) → PlayMCP 등록·심사. **모든 외부 단계는 사용자 계정.**
명령의 `<...>`는 본인 값으로 치환. ⚠️ 이미지에 **키 3종이 구워짐 → public 레지스트리 금지.**

---
## 0. 사전 점검 (로컬, 완료 상태)
- [x] `pytest` 100 green · `ruff` clean
- [x] HTTP 스모크 + 컨테이너 E2E 통과 (review_schedule 실 타임라인)
- [x] MCP Inspector: 도구 5개·annotations 5종·설명 ≤1024+Eonjenaga·kakao 부재
- [x] `.env`에 키 3종 채워짐 (ODsay 43 / Kakao 32 / KMA 64 chars)
- [ ] ⚠️ **ODsay 허용 IP에 "빌드/배포 서버가 호출할 IP"가 등록됨** (KC 서버 공인 IP — 5단계 참조)

## 1. amd64 이미지 빌드 (키 build-arg로 구움)
`.env`의 `/` 문자 때문에 `source .env`가 깨지므로 키를 안전하게 읽어 전달한다:
```bash
# .env에서 값만 추출(따옴표 안전) → build-arg로 전달
eval "$(.venv/bin/python -c '
import shlex
for l in open(".env"):
    l=l.strip()
    if l and not l.startswith("#") and "=" in l:
        k,v=l.split("=",1); print(f"{k.strip()}={shlex.quote(v.strip())}")
')"
echo "키 확인: KAKAO=${#KAKAO_REST_KEY} ODSAY=${#ODSAY_API_KEY} KMA=${#KMA_SERVICE_KEY}"  # 32/43/64 아니면 중단
docker buildx build --platform linux/amd64 \
  --build-arg ODSAY_API_KEY="$ODSAY_API_KEY" \
  --build-arg KAKAO_REST_KEY="$KAKAO_REST_KEY" \
  --build-arg KMA_SERVICE_KEY="$KMA_SERVICE_KEY" \
  -t eonjenaga --load .
```
⚠️ **`source .env` 쓰지 말 것** — ODSAY 키의 `/`로 파싱이 깨져 KAKAO가 빈 값으로 구워지면 카카오 401이 난다(실제 겪음, DEVLOG 2026-07-02). 위 `echo`에서 `KAKAO=32`가 아니면 추출 실패이니 빌드하지 말 것.
> KC가 런타임 env 주입을 지원하면 키를 굽지 말고(build-arg 생략) KC 런타임 env로 주입하는 게 더 안전. 미지원이면(현재 가정) 굽고 **private 레지스트리** 사용.

## 1.5 push 전 로컬 스모크 (게이트 — 실패하면 push 금지)
키가 제대로 구워졌는지 로컬 컨테이너로 확인한다(빈 카카오 키→401을 push 전에 잡는다):
```bash
docker run --rm -d -p 8080:8080 --name eonja-smoke eonjenaga
# MCP Inspector/클라이언트로 search_place("강남역") → resolved 강남역(401 아님) 확인
docker stop eonja-smoke
```
`search_place`가 401이면 키 주입 실패 → 1단계 재확인(shlex 추출·`KAKAO=32`). 401 이미지를 push→재배포 반복하면 시간만 낭비된다.

## 2. ghcr(private) push
> ✅ **완료(최신 = PR #8 반영)**: `ghcr.io/jeongeundev/eonjenaga:latest`(digest `sha256:8f47a076…`, `find_available_slot` 동일좌표 `_STAY` 포함, KC 재배포·라이브 검증 완료 2026-07-02), 가시성 **private**. (이전: `sha256:171a3477…`·`e96eb716…`, 최초 `9a1cad1bb805…`)
> ⚠️ 이 환경은 샌드박스가 ghcr.io egress를 차단 → docker login/push는 **sandbox 해제**로 실행해야 함(github.com·api.github.com은 허용).
```bash
echo "<GHCR_PAT>" | docker login ghcr.io -u <github-id> --password-stdin
docker tag eonjenaga ghcr.io/<github-id>/eonjenaga:latest
docker push ghcr.io/<github-id>/eonjenaga:latest
```
- GHCR PAT 권한: `write:packages`. **패키지 가시성 = Private** 확인(키 포함 이미지).

## 3. KC(카카오클라우드) 이미지 등록 → Endpoint 발급
- KC 콘솔에서 컨테이너 서비스 생성 → ghcr private 이미지 pull(레지스트리 자격증명 등록).
- **포트 8080 / 0.0.0.0 바인딩**(이미지 기본값). 공개 HTTPS Endpoint URL 확보 → `https://<kc-host>/mcp`.
- ⚠️ **`:latest` 캐시 주의** — 재배포해도 KC가 캐시된 옛 이미지를 서빙할 수 있다(실제 겪음, DEVLOG 2026-07-02). 재배포 시 **digest로 지정**(`ghcr.io/<id>/eonjenaga@sha256:…`, push 출력의 digest)하거나 강제 재pull. 반영 확인은 `tools/list`에 최신 필드(예: `weather_status`)가 뜨는지로.
- (폴백) Docker가 막히면 **KC에 Git 소스 직접 등록**으로 Endpoint 발급도 가능.

## 4. ⚠️ ODsay 허용목록에 KC 서버 공인 IP 등록
- KC 서버의 **아웃바운드 공인 IP**를 `lab.odsay.com` 키 허용목록에 추가.
- 누락 시 라이브에서 `ApiKeyAuthFailed`(quota 아님). 로컬 테스트 IP와 별개.

## 5. 라이브 검증 (등록 전 게이트)
```bash
# Inspector로 공개 Endpoint 표준 점검:
npx -y @modelcontextprotocol/inspector --cli https://<kc-host>/mcp --transport http --method tools/list
# 예시 발화 1건:
npx -y @modelcontextprotocol/inspector --cli https://<kc-host>/mcp --transport http \
  --method tools/call --tool-name plan_departure \
  --tool-arg origin=신정역 --tool-arg destination=신도림역 --tool-arg arrive_by=2026-07-02T14:00:00
```
- tools/list 5개·tools/call 정상이어야 함.

## 6. PlayMCP 등록 → 심사
1. PlayMCP 콘솔 "새 MCP 서버 등록" → Endpoint URL 입력 → **"정보 불러오기" 성공** 확인(실패=프로토콜/스펙 문제).
2. **"임시 등록"** (⚠️ 여기서 "등록 및 심사요청" 누르지 말 것) → "도구함에 추가".
3. **PlayMCP AI 채팅으로 충분히 테스트**(5개 도구·예시 발화) → 통과 후에만 **"심사 요청"**(통상 1~2일·최대 7일, 반려 1회 여유).
4. 승인 후 공개 상태 **"전체 공개"로 전환**(기본 "나에게만 공개"면 접수 제외) → 상세페이지 URL 복사 → 공모전 비즈폼 접수(최대 2서버·제출 1회).

## 7. 보안·운영 메모
- 키가 구워진 이미지는 **private 전용**. 키 회전 시 **재빌드·재push** 필요.
- 로컬 검증 이미지 정리: `docker rmi eonjenaga`.
- 무상태라 스케일아웃 안전(세션/DB 없음). 핫패스 SLA: 실측 ~0.5–0.7s(p99 3s 여유).
