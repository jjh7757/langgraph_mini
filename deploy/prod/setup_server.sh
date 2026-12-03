#!/usr/bin/env bash
# 운영 데모 서버 준비 — 공용 EC2(deploy-server)에서 root 로 한 번(다시 돌려도 됨). SSM send-command 로 돌린다.
#
#   bash setup_server.sh <compose 파일> <에이전트 schema.sql>
#
# 하는 일(비밀 값은 출력하지 않는다)
#   1) /srv/virtual-financial-services/{terms,terms_index} 폴더, docker-compose.yml 두기
#   2) 비밀 만들기(.secrets — 처음 한 번만): DB 역할 비밀번호 · 은행 JWT 비밀 · 은행 관리자 토큰 · 운영자 추적 토큰
#   3) 공용 Postgres 에 역할 vfs, DB vfs_agent(에이전트 — 끝난 요청 등) · vfs_bank(은행 A, 테이블은 alembic) + 에이전트 스키마
#   4) Gemini 키를 Parameter Store(SecureString /virtual-financial-services/GOOGLE_API_KEY)에서 읽어
#      .env(에이전트) · bank.env(은행 A) 쓰기
# Caddy 경로는 add_caddy_route.sh(도메인 레코드를 더한 뒤 — 레코드 없이 걸면 인증서 발급이 계속 실패한다).
set -euo pipefail

APP=virtual-financial-services
DIR=/srv/$APP
COMPOSE=${1:?compose 파일 경로}
SCHEMA=${2:?에이전트 schema.sql 경로}
REGION=ap-northeast-2
PARAM=/$APP/GOOGLE_API_KEY
REDIS_DB=${REDIS_DB:-5}

mkdir -p "$DIR/terms" "$DIR/terms_index"
install -m 644 "$COMPOSE" "$DIR/docker-compose.yml"

# 공용 DB 의 Redis 비밀번호(REDIS_PASSWORD)
set -a; . /srv/db/.env; set +a

umask 077
if [ ! -f "$DIR/.secrets" ]; then
  {
    echo "DB_PW=$(openssl rand -hex 24)"
    echo "JWT=$(openssl rand -hex 32)"
    echo "BANK_ADMIN=$(openssl rand -hex 24)"
    echo "OPS=$(openssl rand -hex 24)"
  } > "$DIR/.secrets"
  echo "비밀: 새로 만듦"
else
  echo "비밀: 있던 것 사용"
fi
. "$DIR/.secrets"

pg() { docker exec -i postgres psql -v ON_ERROR_STOP=1 -q -U postgres "$@"; }
if [ "$(pg -tAc "SELECT 1 FROM pg_roles WHERE rolname='vfs'")" != "1" ]; then
  pg -c "CREATE ROLE vfs LOGIN"
fi
pg -c "ALTER ROLE vfs PASSWORD '$DB_PW'" >/dev/null
for db in vfs_agent vfs_bank; do
  if [ "$(pg -tAc "SELECT 1 FROM pg_database WHERE datname='$db'")" != "1" ]; then
    pg -c "CREATE DATABASE $db OWNER vfs"
    echo "DB $db 만듦"
  fi
done
docker exec -i postgres psql -v ON_ERROR_STOP=1 -q -U vfs -d vfs_agent < "$SCHEMA"
echo "에이전트 스키마 적용(vfs_agent)"

KEY=$(aws ssm get-parameter --region "$REGION" --name "$PARAM" --with-decryption --query Parameter.Value --output text)
[ -n "$KEY" ] || { echo "Gemini 키가 비었다($PARAM)"; exit 1; }
REDIS_PW_Q=$(python3 -c 'import sys, urllib.parse; print(urllib.parse.quote(sys.argv[1], safe=""))' "$REDIS_PASSWORD")

cat > "$DIR/.env" <<EOF
# setup_server.sh 가 쓴 에이전트 웹 설정(비밀) — 커밋하지 않는다
GOOGLE_API_KEY=$KEY
LANGGRAPH_MINI_BACKEND=bank
BANK_BASE_URL=http://$APP-bank:8001
DATABASE_URL=postgresql://vfs:$DB_PW@postgres:5432/vfs_agent
REDIS_URL=redis://:$REDIS_PW_Q@redis:6379/$REDIS_DB
TERMS_DIR=/terms
TERMS_INDEX_DIR=/terms_index
LANGGRAPH_MINI_OPS_TOKEN=$OPS
OPS_BANK_ADMIN_TOKEN=$BANK_ADMIN
EOF

cat > "$DIR/bank.env" <<EOF
# setup_server.sh 가 쓴 은행 A 설정(비밀) — 커밋하지 않는다. 허브(BANK_HUB_*)는 붙이지 않는다.
BANK_DATABASE_URL=postgresql+asyncpg://vfs:$DB_PW@postgres:5432/vfs_bank
BANK_JWT_SECRET_KEY=$JWT
BANK_ADMIN_TOKEN=$BANK_ADMIN
BANK_INTERBANK_WORKER_ENABLED=false
BANK_DB_POOL_SIZE=3
BANK_DB_MAX_OVERFLOW=2
EOF

chown -R ubuntu:ubuntu "$DIR"
chmod 600 "$DIR/.env" "$DIR/bank.env" "$DIR/.secrets"
echo "설정 파일: $DIR/.env · $DIR/bank.env (값은 출력하지 않음, Gemini 키 길이 ${#KEY})"
echo "Redis DB $REDIS_DB 의 키 수: $(docker exec redis redis-cli -a "$REDIS_PASSWORD" --no-auth-warning -n "$REDIS_DB" DBSIZE)"
echo "Postgres 연결 수: $(pg -tAc 'SELECT count(*) FROM pg_stat_activity')"
