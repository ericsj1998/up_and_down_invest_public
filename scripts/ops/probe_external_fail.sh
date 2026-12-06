#!/usr/bin/env bash
# 외부 호출 실패를 사건 이름 · 응답 상태별로 센다(읽기만 · 값 · 주소 · 키 없음) — T1222 감사의 근거.
#
#   bash scripts/ops/remote.sh scripts/ops/probe_external_fail.sh        # 최근 72 시간
#   bash scripts/ops/remote.sh scripts/ops/probe_external_fail.sh 24     # 최근 24 시간
#
# 실계좌 api 컨테이너 둘(도는 슬롯 · 내려간 옛 슬롯)의 Docker 로그에서 경고 · 오류 줄만 걸러,
# ① 응답 상태(403 · 418 · 429 · 5xx)가 든 것 ② 이름이 받기 실패 꼴인 것을 센다.
# 배포 직후 한 장 점검은 post_deploy_check.sh — 이것은 "그 길이 며칠 사이 몇 번 거절당했나" 를 본다.
set -u
HOURS="${1:-72}"
F=/tmp/probe_external_fail.$$.log
trap 'rm -f "$F" "$F".*' EXIT
echo "=== 외부 호출 실패 · 최근 ${HOURS} 시간 · $(TZ=Asia/Seoul date '+%m-%d %H:%M KST')"
for c in $(docker ps -a --format '{{.Names}}' | grep -E '^updown_live-api(_b)?-1$'); do
  img=$(docker inspect -f '{{.Config.Image}}' "$c"); state=$(docker inspect -f '{{.State.Status}}' "$c")
  docker logs --since "${HOURS}h" "$c" 2>&1 | grep -E '"level": "(warning|error|critical)", "ts": "' > "$F"
  echo "--- $c · ${img##*:} · $state · 경고 · 오류 $(wc -l < "$F") 줄"
  awk '
    {
      ev = ""; st = ""
      if (match($0, /"event_type": "[^"]*"/)) ev = substr($0, RSTART + 15, RLENGTH - 16)
      sub(/:.*/, "", ev)
      if (match($0, /"status(_code)?": [0-9][0-9][0-9][^0-9]/)) { s = substr($0, RSTART, RLENGTH - 1); st = substr(s, length(s) - 2) }
      else if (match($0, /"error": "[^"]*"/)) {
        e = substr($0, RSTART, RLENGTH)
        if (match(e, /(^|[^0-9.])(403|418|429|50[0-4])([^0-9.]|$)/)) { t = substr(e, RSTART, RLENGTH); gsub(/[^0-9]/, "", t); st = t }
      }
      if (st ~ /^(403|418|429|5[0-9][0-9])$/) c[st " " ev]++
    }
    END { for (k in c) print c[k], k }' "$F" | sort -k2,2 -k1,1nr | awk '{printf "   상태 %s · %s x%s\n", $2, $3, $1}'
  echo "   받기 실패 꼴 이름(위 15):"
  grep -oE '"event_type": "[^"]*"' "$F" | sed -E 's/"event_type": "//; s/"$//; s/:.*//' \
    | grep -E '(_unreadable|_failed|_unavailable|_rejected|_reconnect|_job_checked|_unknown|_missing|_behind|_stale)$' \
    | sort | uniq -c | sort -rn | head -15 | awk '{printf "   %s x%s\n", $2, $1}'
done
