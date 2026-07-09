# 언제나가(Eonjenaga) MCP 서버 — Streamable HTTP, 무상태. (로컬 DB 없음 — 경로·날씨·일정은 라이브)
#
# ⚠️ 이미지 = 코드만. 시크릿(키 3종·Fernet·DSN·OAuth)은 이미지에 굽지 않고 PlayMCP KC
#    런타임 env/시크릿으로 **주입**한다(공지로 개통, ADR-029 2026-07-08b 갱신). → 키가 없어
#    private 레지스트리 강제 아님(public 허용, private 유지도 무해).
#
# 빌드 (KC/PlayMCP는 amd64 — Apple Silicon이면 --platform 필수):
#   docker buildx build --platform linux/amd64 -t eonjenaga --load .   (scripts/deploy_build.sh)
#   push 전 로컬 컨테이너 스모크: env 주입으로 search_place 200(굽기 아님)·GET /health 200.
#
# 주입 env(auth8): ODSAY_API_KEY·KAKAO_REST_KEY·KMA_SERVICE_KEY·MCP_TOKEN_CIPHER_KEY·
#   USERSTORE_DB_URL(?sslmode=require 포함)·KAKAO_CLIENT_SECRET·MCP_OAUTH_CLIENT_SECRET·
#   MCP_JWT_SECRET·MCP_ISSUER_URL·MCP_OAUTH_CLIENT_ID·MCP_JWT_KID·KAKAO_REDIRECT_URI·
#   PLAYMCP_REDIRECT_URI (+옵션 MCP_CLIENT_SCOPES·MCP_ALLOWED_HOSTS). 상세 = docs/DEPLOY.md.
#
# ⚠️ ODsay 키는 IP 허용목록 제한 — KC 서버 공인 IP를 lab.odsay.com 허용목록에 등록해야
#    라이브에서 ApiKeyAuthFailed가 안 난다(docs/PROGRESS.md 잔여 액션).

FROM python:3.11-slim

WORKDIR /app

# 의존성·앱 설치 (pyproject 기준). app/만 필요 — tests·docs는 .dockerignore로 제외, DB COPY 없음.
COPY pyproject.toml ./
COPY app ./app
RUN pip install --no-cache-dir .

# 컨테이너 실행 기본값 — KC는 8080 기대, 0.0.0.0 바인딩 필수. (KC "컨테이너 포트 지정"에도 8080.)
ENV MCP_TRANSPORT=http \
    HOST=0.0.0.0 \
    PORT=8080

EXPOSE 8080

# liveness 헬스체크 — auth 면제 /health(200, DB 미접촉). start-period가 cold-start DB 재시도(~15s)+부팅 흡수.
HEALTHCHECK --interval=30s --timeout=3s --start-period=30s --retries=3 \
  CMD python -c "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8080/health',timeout=2).status==200 else 1)"

CMD ["python", "-m", "app.server"]
