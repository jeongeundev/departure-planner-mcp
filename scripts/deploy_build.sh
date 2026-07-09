#!/usr/bin/env bash
# 언제나가 배포 이미지 빌드 — DEPLOY.md 1단계.
# 이미지 = 코드만(시크릿은 PlayMCP KC 런타임 env로 주입, 굽지 않음 — ADR-029 2026-07-08b).
# KC/PlayMCP는 amd64 → Apple Silicon이면 --platform 필수.
set -euo pipefail
cd "$(dirname "$0")/.."

exec docker buildx build --platform linux/amd64 -t eonjenaga --load .
