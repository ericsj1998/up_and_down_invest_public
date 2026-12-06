#!/usr/bin/env bash
# 그림자 판(T1180)을 끈다 — 이 워크트리의 그림자 uvicorn 만(다른 세션 · 로컬 api 는 안 건드린다).
#   끄기 전에 프로세스 상주 메모리 최고값(커널 VmHWM · kB)을 그 실행 폴더에 적는다(보고가 읽는다).
#   끈 뒤 산출물을 보관 규칙대로 정리한다(shadow_prune.py — 끝난 실행의 api.jsonl 을 xz 로 ·
#   SHADOW_KEEP_DAYS(기본 14)일 넘은 실행은 report.md · commit.txt 만 · SHADOW_XZ=0 이면 안 누름).
set -uo pipefail
cd "$(dirname "$0")/../.."
[ -f logs_shadow/pid ] || { echo "그림자 판 pid 파일이 없다"; exit 0; }
PID=$(cat logs_shadow/pid)
if kill -0 "$PID" 2> /dev/null && tr '\0' ' ' < "/proc/$PID/cmdline" | grep -q "updown.apps.api.main:app"; then
  awk '/^VmHWM:/{print $2}' "/proc/$PID/status" > logs_shadow/current/rss_peak_kb.txt 2> /dev/null || true
  kill -TERM "$PID"; sleep 5; kill -0 "$PID" 2> /dev/null && kill -KILL "$PID"
  date -u +%Y-%m-%dT%H:%M:%SZ > logs_shadow/current/stopped_at.txt 2> /dev/null || true
  echo "✅ 그림자 판을 껐다(pid $PID)"
else
  echo "pid $PID 는 그림자 판이 아니거나 이미 꺼졌다"
fi
rm -f logs_shadow/pid
# 보관 — 실패해도 끄기는 끝난 것이다(정리는 다음 끄기 때 다시 돈다).
.venv/bin/python3 scripts/ops/shadow_prune.py logs_shadow || echo "⚠️ 산출물 보관 정리가 실패했다 — 손으로: python scripts/ops/shadow_prune.py"
