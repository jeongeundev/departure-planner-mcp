#!/usr/bin/env bash
# 언제나가 배포 이미지 빌드 — DEPLOY.md 1단계.
# ⚠️ `source .env` 금지: ODSAY 키의 `/`로 파싱이 깨져 KAKAO가 빈 값으로 구워진다(DEVLOG 2026-07-02).
#    키는 shlex로 안전 추출하고, 길이 검증(32/43/64) 실패 시 빌드하지 않는다.
set -euo pipefail
cd "$(dirname "$0")/.."

eval "$(.venv/bin/python -c '
import shlex
for l in open(".env"):
    l = l.strip()
    if l and not l.startswith("#") and "=" in l:
        k, v = l.split("=", 1)
        print(f"{k.strip()}={shlex.quote(v.strip())}")
')"

echo "키 확인: KAKAO=${#KAKAO_REST_KEY} ODSAY=${#ODSAY_API_KEY} KMA=${#KMA_SERVICE_KEY}"
if [ "${#KAKAO_REST_KEY}" -ne 32 ] || [ "${#ODSAY_API_KEY}" -ne 43 ] || [ "${#KMA_SERVICE_KEY}" -ne 64 ]; then
  echo "ABORT: 키 추출 실패(기대 32/43/64) — 빌드 중단. .env와 DEPLOY.md 1단계를 확인하세요." >&2
  exit 1
fi

exec docker buildx build --platform linux/amd64 \
  --build-arg ODSAY_API_KEY="$ODSAY_API_KEY" \
  --build-arg KAKAO_REST_KEY="$KAKAO_REST_KEY" \
  --build-arg KMA_SERVICE_KEY="$KMA_SERVICE_KEY" \
  -t eonjenaga --load .
