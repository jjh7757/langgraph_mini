#!/usr/bin/env bash
# 공용 Caddy 에 데모 경로를 더한다 — 도메인 A 레코드(virtual-financial-services → 서버 IP)를 더한 뒤 한 번.
# Caddyfile 은 단일 파일 bind mount 라 inode 를 바꾸지 않게 덧붙이기(>>) · 덮어쓰기(cat >)만 쓴다(sed -i 금지).
# 검사(validate)에 실패하면 백업으로 되돌린다.
set -euo pipefail

F=/srv/caddy/Caddyfile
HOST=virtual-financial-services.ai-agent-develop.cloud

if grep -q "^$HOST" "$F"; then
  echo "이미 있음: $HOST"
  exit 0
fi
BAK="$F.bak-$(date +%Y%m%d%H%M%S)"
cp "$F" "$BAK"
printf '\n%s {\n    reverse_proxy virtual-financial-services:8000\n}\n' "$HOST" >> "$F"
if ! docker exec caddy caddy validate --config /etc/caddy/Caddyfile --adapter caddyfile; then
  cat "$BAK" > "$F"
  echo "검사 실패 — 되돌림"
  exit 1
fi
docker exec caddy caddy reload --config /etc/caddy/Caddyfile --adapter caddyfile
echo "Caddy 경로 더함: $HOST → virtual-financial-services:8000 (백업 $BAK)"
