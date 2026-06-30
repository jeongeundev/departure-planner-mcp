# 언제나가(Eonjenaga) MCP 서버 — Streamable HTTP, 무상태. (로컬 DB 없음 — 경로·날씨·일정은 라이브)
#
# 키 3종(ODsay·Kakao·기상청)은 라이브 호출에 런타임 필요. PlayMCP in KC는 이미지 등록에
# 런타임 env 입력란이 없어, 부득이 빌드 시 build-arg로 이미지에 굽는다. 키 *값*은
# Dockerfile/git에 남지 않는다(ARG 선언만). 키가 든 이미지는 반드시 private 레지스트리로.
#
# 빌드 (KC/PlayMCP는 amd64 — Apple Silicon이면 --platform 필수):
#   set -a; source .env; set +a        # 또는 아래 값을 직접 전달
#   docker buildx build --platform linux/amd64 \
#     --build-arg ODSAY_API_KEY="$ODSAY_API_KEY" \
#     --build-arg KAKAO_REST_KEY="$KAKAO_REST_KEY" \
#     --build-arg KMA_SERVICE_KEY="$KMA_SERVICE_KEY" \
#     -t eonjenaga --load .
#
# ⚠️ ODsay 키는 IP 허용목록 제한 — KC 서버 공인 IP를 lab.odsay.com 허용목록에 등록해야
#    라이브에서 ApiKeyAuthFailed가 안 난다(docs/PROGRESS.md 잔여 액션).

FROM python:3.11-slim

WORKDIR /app

# 의존성·앱 설치 (pyproject 기준). app/만 필요 — tests·docs는 .dockerignore로 제외, DB COPY 없음.
COPY pyproject.toml ./
COPY app ./app
RUN pip install --no-cache-dir .

# 컨테이너 실행 기본값 — KC는 8080 기대, 0.0.0.0 바인딩 필수.
ENV MCP_TRANSPORT=http \
    HOST=0.0.0.0 \
    PORT=8080

EXPOSE 8080

# 키 3종 주입(build-arg → ENV). 값은 빌드 시점에만 전달되어 이미지 레이어에 구워짐(→ private 레지스트리 필수).
ARG ODSAY_API_KEY
ARG KAKAO_REST_KEY
ARG KMA_SERVICE_KEY
ENV ODSAY_API_KEY=${ODSAY_API_KEY} \
    KAKAO_REST_KEY=${KAKAO_REST_KEY} \
    KMA_SERVICE_KEY=${KMA_SERVICE_KEY}

CMD ["python", "-m", "app.server"]
