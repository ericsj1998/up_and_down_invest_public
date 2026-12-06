#!/usr/bin/env bash
# 그림자 판(T1180)을 띄운다 — 이 워크트리 코드 · 실제 공개 시세 · 관찰 전용 · 주문 없음 · 자기 DB/Redis/산출물.
#   1) 시작 검사(shadow_guard.py) — 키 · 실주문 · DB/Redis/경로 섞임이 하나라도 있으면 멈춘다
#   2) WSL 여유 메모리 확인(SHADOW_MIN_FREE_MB · 기본 3000)
#   3) uvicorn 을 포트 8010 에 · 사건 줄(stderr JSON)은 logs_shadow/runs/<UTC 시각>/api.jsonl
# 사용: bash scripts/ops/shadow_up.sh            (먼저 shadow_db.sh · shadow_seed.py)
#       bash scripts/ops/shadow_down.sh          (끄기)
set -euo pipefail
cd "$(dirname "$0")/../.."
PORT=${SHADOW_PORT:-8010}
pgrep -f "uvicorn updown.apps.api.main:app.*--port $PORT" > /dev/null && { echo "⛔ 그림자 판이 이미 돈다(포트 $PORT)"; exit 3; }
# 셸 환경을 물려받지 않는다 — env -i 로 시작하고 그림자 env 파일만 싣는다(시작 검사도 같은 env 로).
CLEAN=(env -i PATH="$PATH" HOME="$HOME" LANG=C.UTF-8)
"${CLEAN[@]}" .venv/bin/python3 scripts/ops/shadow_guard.py .env.shadow || exit 1
FREE=$(free -m | awk 'NR==2{print $7}')
[ "$FREE" -ge "${SHADOW_MIN_FREE_MB:-3000}" ] || { echo "⛔ WSL 여유 메모리 ${FREE} MB — 판 · 센서스가 끝난 뒤에"; exit 4; }
STAMP=$(date -u +%Y%m%dT%H%M%SZ)
RUN=logs_shadow/runs/$STAMP
mkdir -p "$RUN"
git rev-parse --short HEAD > "$RUN/commit.txt"
date -u +%Y-%m-%dT%H:%M:%SZ > "$RUN/started_at.txt"
# 깨끗한 환경에 그림자 env 파일만 싣고 띄운다(값은 찍지 않는다).
nohup "${CLEAN[@]}" PORT="$PORT" bash -c 'set -a; . ./.env.shadow; set +a;
  exec .venv/bin/uvicorn updown.apps.api.main:app --host 127.0.0.1 --port "$PORT"' \
  > "$RUN/stdout.txt" 2> "$RUN/api.jsonl" < /dev/null &
echo $! > logs_shadow/pid
ln -sfn "runs/$STAMP" logs_shadow/current
sleep 8
if kill -0 "$(cat logs_shadow/pid)" 2> /dev/null; then
  echo "✅ 그림자 판 기동 — pid $(cat logs_shadow/pid) · 포트 $PORT · 사건 $RUN/api.jsonl"
else
  echo "⛔ 그림자 판이 바로 죽었다 — $RUN/api.jsonl 꼬리:"; tail -n 5 "$RUN/api.jsonl" | cut -c1-300; exit 5
fi
