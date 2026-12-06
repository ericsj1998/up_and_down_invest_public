#!/usr/bin/env bash
# 그림자 판(T1180)의 자기 DB · env 파일을 만든다 — 로컬 postgres(도커 `updown-postgres-1`)에 역할 `updown_shadow` ·
# DB `updown_shadow` 를 만들고(있으면 그대로), `.env.shadow` 를 `.env.shadow.example` 에서 만든다(없을 때만).
#   - 비밀번호는 이 PC 안에서만 쓰는 새 난수다(거래소 · 서버 키가 아니다). 화면에 찍지 않고 `.env.shadow`(권한 600 ·
#     gitignore)에만 둔다.
#   - 거래소 키 칸은 예시 파일에 아예 없다 — 시작 검사(`shadow_guard.py`)가 다시 본다.
#   - 마이그레이션(alembic upgrade head)을 그림자 DB 에만 돌린다.
# 사용: bash scripts/ops/shadow_db.sh            (워크트리 루트에서)
#       bash scripts/ops/shadow_db.sh --reset    (그림자 DB 를 지우고 다시 — 그림자 판이 꺼져 있을 때만)
set -euo pipefail
cd "$(dirname "$0")/../.."
PG=${SHADOW_PG_CONTAINER:-updown-postgres-1}
ROLE=updown_shadow
DB=updown_shadow
docker inspect "$PG" > /dev/null 2>&1 || { echo "⛔ 로컬 postgres 컨테이너($PG)가 없다 — Docker Desktop · make up"; exit 2; }
SUPER=$(docker exec "$PG" sh -c 'printf %s "$POSTGRES_USER"')
[ -n "$SUPER" ] || { echo "⛔ 컨테이너의 POSTGRES_USER 를 모른다"; exit 2; }
psql_super() { docker exec -i "$PG" psql -v ON_ERROR_STOP=1 -U "$SUPER" -d postgres -tA "$@"; }

if [ "${1:-}" = "--reset" ]; then
  pgrep -f "uvicorn updown.apps.api.main:app.*--port 8010" > /dev/null && { echo "⛔ 그림자 판이 돌고 있다 — shadow_down.sh 먼저"; exit 3; }
  psql_super -c "DROP DATABASE IF EXISTS $DB" > /dev/null
  echo "그림자 DB 를 지웠다"
fi

if [ ! -f .env.shadow ]; then
  PW=$(python3 -c 'import secrets; print(secrets.token_urlsafe(24))')
  umask 077
  sed "s|__SHADOW_DB_PASSWORD__|$PW|" .env.shadow.example > .env.shadow
  chmod 600 .env.shadow
  EXISTS=$(psql_super -c "SELECT 1 FROM pg_roles WHERE rolname='$ROLE'")
  if [ "$EXISTS" = "1" ]; then
    printf "ALTER ROLE %s WITH LOGIN PASSWORD '%s';\n" "$ROLE" "$PW" | psql_super > /dev/null
  else
    printf "CREATE ROLE %s WITH LOGIN PASSWORD '%s';\n" "$ROLE" "$PW" | psql_super > /dev/null
  fi
  unset PW
  echo "✅ .env.shadow 를 만들었다(권한 600 · 비밀번호는 이 PC 의 그림자 DB 전용)"
fi
if [ "$(psql_super -c "SELECT 1 FROM pg_database WHERE datname='$DB'")" != "1" ]; then
  psql_super -c "CREATE DATABASE $DB OWNER $ROLE" > /dev/null
  echo "✅ DB $DB 를 만들었다"
fi
# 마이그레이션 — 그림자 env 로만(셸의 다른 DATABASE_URL 을 쓰지 않게 env -i 로 시작).
DBURL=$(grep -E '^DATABASE_URL=' .env.shadow | head -n 1 | cut -d= -f2-)
env -i PATH="$PATH" HOME="$HOME" DATABASE_URL="$DBURL" .venv/bin/alembic upgrade head > /tmp/shadow_alembic.log 2>&1 \
  || { echo "⛔ 마이그레이션 실패 — /tmp/shadow_alembic.log"; tail -n 5 /tmp/shadow_alembic.log | sed 's/postgresql[^ ]*/<url>/g'; exit 4; }
echo "✅ 그림자 DB 마이그레이션 끝($(tail -n 1 /tmp/shadow_alembic.log | sed 's/postgresql[^ ]*/<url>/g' | cut -c1-80))"
