#!/usr/bin/env bash
# 그림자 판(T1180)을 끈다 — 이 워크트리의 그림자 uvicorn 만(다른 세션 · 로컬 api 는 안 건드린다).
set -uo pipefail
cd "$(dirname "$0")/../.."
[ -f logs_shadow/pid ] || { echo "그림자 판 pid 파일이 없다"; exit 0; }
PID=$(cat logs_shadow/pid)
if kill -0 "$PID" 2> /dev/null && tr '\0' ' ' < "/proc/$PID/cmdline" | grep -q "updown.apps.api.main:app"; then
  kill -TERM "$PID"; sleep 5; kill -0 "$PID" 2> /dev/null && kill -KILL "$PID"
  date -u +%Y-%m-%dT%H:%M:%SZ > logs_shadow/current/stopped_at.txt 2> /dev/null || true
  echo "✅ 그림자 판을 껐다(pid $PID)"
else
  echo "pid $PID 는 그림자 판이 아니거나 이미 꺼졌다"
fi
rm -f logs_shadow/pid
