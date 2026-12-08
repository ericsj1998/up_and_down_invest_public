#!/usr/bin/env bash
# T1258 — 매매법 분해 · 코드 점검에서 찾은 자리가 실계좌에서 **몇 번 났는지** 센다 (읽기 전용 · 2026-12-08).
#
#   bash scripts/ops/remote.sh scripts/ops/probe_t1258_counts.sh            # 서버: 앱 로그 회전 파일 + DB
#   bash scripts/ops/probe_t1258_counts.sh --local <받아 둔 로그 폴더>        # 로컬: pull_logs.sh 로 받은 *.jsonl.gz 만
#   bash scripts/ops/remote.sh scripts/ops/probe_t1258_counts.sh --lev BTC_USDT@2026-09-04T16:17:03Z   # 그 시각에 열린 매매가 있었나
#
# 읽는 곳
#   ① 앱 로그 회전 파일(runlogs/app · `sudo -n cat` 읽기만) — 사건 이름별 건수 · 첫 · 마지막 시각 · 종목 · 날짜별 수
#   ② DB `event_logs`(append-only) — 같은 이름 + 건너뛴 봉(`live_runner_step_skipped`)의 갈래
#   ③ DB `wf_runs.meta_json.funnel` — 깔때기의 모름 · 늦음 칸(판이 열린 뒤 누적 · T445 부터)
#   ④ DB `universe_snapshots` — 분기 목록 계산 시각 · 상태 · 이름 사슬로 빠진 수
#   ⑤ DB `wf_trades` — 판마다 동시에 열린 매매 수의 최댓값 · 손절 거리 분포(갈래별)
# 찍는 것: 이름 · 건수 · 시각(KST) · 종목 / 판 이름뿐. 메시지 본문 · 페이로드 전체 · 키 · 주소는 안 찍는다.
# ⛔ 쓰기 없음 — SELECT · 파일 읽기 · grep 뿐(임시 파일도 안 만든다 · 파이프로만 넘긴다).
set -u

# 앱 로그에서 셀 사건 이름(코드 v1.58.0 에서 확인한 이름 그대로).
NAMES="live_runner_step_failed live_runner_heal_failed live_step_not_taken live_balance_unreadable \
live_decision_frame_stale live_decision_catchup_failed live_leverage_sync_failed live_leverage_resynced \
live_stop_already_through index_leg_close_partial universe_snapshot_failed universe_snapshot_drift \
universe_snapshot_computed universe_name_mismatch live_runner_sizing live_add_booked live_runner_order_failed"

AGG=$(cat <<'PY'
import collections, datetime as dt, json, sys
KST = dt.timezone(dt.timedelta(hours=9))
want = set(sys.argv[1].split())
PAIR = {"live_runner_sizing", "live_add_booked", "live_runner_order_failed"}
out = {}
bal, orders, lev = [], collections.defaultdict(list), []
for line in sys.stdin:
    try:
        d = json.loads(line)
    except Exception:
        continue
    ev, ts = d.get("event_type"), d.get("ts")
    if ev not in want or not ts:
        continue
    try:
        t = dt.datetime.fromisoformat(str(ts).replace("Z", "+00:00"))
    except Exception:
        continue
    p = d.get("payload") if isinstance(d.get("payload"), dict) else {}
    run, sym = str(p.get("run") or ""), str(p.get("symbol") or "")
    s = out.setdefault(ev, {"n": 0, "first": None, "last": None, "sym": collections.Counter(),
                            "day": collections.Counter(), "frames": collections.Counter()})
    s["n"] += 1
    s["first"] = t if s["first"] is None or t < s["first"] else s["first"]
    s["last"] = t if s["last"] is None or t > s["last"] else s["last"]
    s["sym"][sym or "-"] += 1
    s["day"][t.astimezone(KST).strftime("%Y-%m-%d")] += 1
    if ev == "live_decision_frame_stale":
        for f in p.get("frames") or []:
            s["frames"][str(f)] += 1
    if ev == "live_balance_unreadable":
        bal.append((run, t))
    elif ev in PAIR:
        orders[run].append((t, ev))
    elif ev == "live_leverage_sync_failed":
        lev.append((sym, run, t.astimezone(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")))
# 잔고를 못 읽은 걸음 뒤 같은 판에서 3 분 안에 주문 길(크기 셈 · 불타기 · 주문 실패)이 있었나
after = collections.Counter()
for run, t in bal:
    hit = {ev for (u, ev) in orders.get(run, []) if 0 <= (u - t).total_seconds() <= 180}
    after["with_order_path" if hit else "no_order_path"] += 1
    for ev in hit:
        after[ev] += 1
res = {}
for ev, s in out.items():
    res[ev] = {"n": s["n"], "first": s["first"].astimezone(KST).strftime("%Y-%m-%d %H:%M"),
               "last": s["last"].astimezone(KST).strftime("%Y-%m-%d %H:%M"),
               "sym": dict(s["sym"].most_common(12)), "day": dict(sorted(s["day"].items())),
               "frames": dict(s["frames"])}
print("AGG " + json.dumps({"events": res, "balance_then": dict(after), "lev": lev[:60]}, ensure_ascii=False))
PY
)

grep_args() { for n in $NAMES; do printf -- '-e\n"event_type": "%s"\n' "$n"; done; }
mapfile -t GA < <(grep_args)

if [ "${1:-}" = "--local" ]; then
  DIR="${2:?--local <폴더>}"
  echo "=== 로컬 받아 둔 로그: $(ls "$DIR"/*.jsonl.gz 2>/dev/null | wc -l) 파일 · $(ls "$DIR" | grep -E 'jsonl' | head -1) ~ $(ls "$DIR" | grep -E 'jsonl' | tail -1)"
  for f in "$DIR"/*.jsonl.gz; do gzip -dc "$f"; done | grep -F "${GA[@]}" | python3 -c "$AGG" "$NAMES"
  exit 0
fi

LOGDIR=/var/lib/docker/volumes/updown_live_runlogs/_data/app
PG=updown_live-postgres-1
q() { docker exec "$PG" psql -U updown -d updown -tA -F ' | ' -c "$1"; }

# --lev SYM@UTC시각 ... — 배율 맞추기 실패 시각에 그 종목 실계좌 매매가 열려 있었나(로컬 로그에서 찾은 시각을 넘긴다)
if [ "${1:-}" = "--lev" ]; then
  shift
  echo "=== 배율 맞추기 실패 때 열린 매매 (종목 | UTC 시각 | 열린 매매 수 | 그 종목 첫 매매 열림 KST)"
  for a in "$@"; do
    [[ "$a" =~ ^([A-Z0-9_]+)@([0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z)$ ]] || { echo "건너뜀(꼴 밖)"; continue; }
    s="${BASH_REMATCH[1]}"; t="${BASH_REMATCH[2]}"
    echo "$s | $t | $(q "select count(*) from wf_trades x join wf_runs r on r.id=x.run_id where r.live and r.symbol='$s'
      and x.opened_at <= '$t'::timestamptz and (x.closed_at is null or x.closed_at > '$t'::timestamptz)") | $(q "select to_char(min(x.opened_at) at time zone 'Asia/Seoul','YYYY-MM-DD HH24:MI') from wf_trades x join wf_runs r on r.id=x.run_id where r.live and r.symbol='$s'")"
  done
  exit 0
fi

echo "=== 지금: $(TZ=Asia/Seoul date '+%Y-%m-%d %H:%M KST') · 실계좌 컨테이너: $(docker ps --format '{{.Names}}' | grep -E '^updown_live-api(_b)?-1$' | tr '\n' ' ')"
FILES=$(sudo -n ls "$LOGDIR" 2>/dev/null | grep -E '^[a-z_]+-[0-9]{4}-[0-9]{2}-[0-9]{2}\.jsonl$' | sort)
echo "=== ① 서버 앱 로그 파일: $(echo "$FILES" | grep -c . ) 개 · $(echo "$FILES" | head -1) ~ $(echo "$FILES" | tail -1)"
if [ -n "$FILES" ]; then
  for f in $FILES; do sudo -n cat "$LOGDIR/$f"; done | grep -F "${GA[@]}" | python3 -c "$AGG" "$NAMES"
else
  echo "(파일 못 읽음 — sudo -n 이 막혔거나 폴더가 없다)"
fi

echo "=== ② event_logs 첫 행 시각"
q "select to_char(min(ts) at time zone 'Asia/Seoul','YYYY-MM-DD HH24:MI') from event_logs"
echo "=== ② event_logs 에 실제로 있는 live_* · universe_* · index_* 이름 상위 (이름 | 건수 | 마지막 KST) — 이름 맞대기용"
q "select event_type, count(*), to_char(max(ts) at time zone 'Asia/Seoul','YYYY-MM-DD HH24:MI') from event_logs
   where event_type like 'live%' or event_type like 'universe%' or event_type like 'index%' group by 1 order by 2 desc limit 25"
echo "=== ② event_logs 이름별 (이름 | 건수 | 첫 | 마지막 KST)"
q "select event_type, count(*), to_char(min(ts) at time zone 'Asia/Seoul','YYYY-MM-DD HH24:MI'), to_char(max(ts) at time zone 'Asia/Seoul','YYYY-MM-DD HH24:MI')
   from event_logs where event_type in ('live_runner_step_skipped','live_runner_step_failed','live_runner_heal_failed','live_step_not_taken',
   'live_balance_unreadable','live_decision_frame_stale','live_decision_catchup_failed','live_leverage_sync_failed','live_stop_already_through',
   'index_leg_close_partial','universe_name_mismatch') or event_type like 'universe_snapshot%' group by 1 order by 1"
echo "=== ② 건너뛴 봉 갈래 (갈래 | 건수 | 첫 | 마지막 KST) — step=판정 예외 · heal=봉 구멍 · not_taken=걸음 겹침 · 사유가 바뀔 때만 적힘"
SKIPK="case when payload_json->>'error' like '판정:%' then 'step' when payload_json->>'error' like '봉 구멍%' then 'heal'
  when payload_json->>'error' like '이 봉을 판정하지 못했다%' then 'not_taken' else 'other' end"
q "select $SKIPK, count(*), to_char(min(ts) at time zone 'Asia/Seoul','YYYY-MM-DD HH24:MI'), to_char(max(ts) at time zone 'Asia/Seoul','YYYY-MM-DD HH24:MI')
   from event_logs where event_type='live_runner_step_skipped' group by 1 order by 2 desc"
echo "=== ② 건너뛴 봉 달별 (달 | 갈래 | 건수)"
q "select to_char(ts at time zone 'Asia/Seoul','YYYY-MM'), $SKIPK, count(*) from event_logs where event_type='live_runner_step_skipped' group by 1,2 order by 1,2"
echo "=== ② 건너뛴 봉 종목 상위 (종목 | 갈래 | 건수 | 마지막 KST)"
q "select payload_json->>'symbol', $SKIPK, count(*), to_char(max(ts) at time zone 'Asia/Seoul','YYYY-MM-DD HH24:MI') from event_logs
   where event_type='live_runner_step_skipped' group by 1,2 order by 3 desc limit 20"
echo "=== ② 판정 예외(step) 최근 7 일 (종목 | 판 | KST)"
q "select payload_json->>'symbol', payload_json->>'book', to_char(ts at time zone 'Asia/Seoul','YYYY-MM-DD HH24:MI') from event_logs
   where event_type='live_runner_step_skipped' and payload_json->>'error' like '판정:%' and ts > now() - interval '7 days' order by ts desc limit 20"

echo "=== ③ 깔때기 범위 (실계좌 session 판 수 | 깔때기 있는 판 | 가장 이른 판 열림 | 가장 늦은 깔때기 저장 KST)"
q "select count(*), count(*) filter (where meta_json ? 'funnel'), to_char(min(opened_at) filter (where meta_json ? 'funnel') at time zone 'Asia/Seoul','YYYY-MM-DD HH24:MI'),
   to_char(max((meta_json->>'funnel_at')::timestamptz) at time zone 'Asia/Seoul','YYYY-MM-DD HH24:MI') from wf_runs where live and kind='session'"
FKEY="'^(sma_tilt|bar_tilt|ref_vol_off|ref_regime_tilt|ref_dist_tilt|room_tilt|size_windows|rank_breadth|gate:)'"
echo "=== ③ 깔때기 칸 합 (칸 | 합 | 판 수) — 모름 · 늦음 · 띠 안 · 밖 · 문"
q "select kv.key, sum(kv.value::bigint), count(*) from wf_runs r, jsonb_each_text(r.meta_json->'funnel') kv
   where r.live and r.kind='session' and kv.key ~ $FKEY group by 1 order by 1"
echo "=== ③ 모름 · 늦음 칸 매매법별 (매매법 | 칸 | 합 | 판 수)"
q "select r.playbook_id, kv.key, sum(kv.value::bigint), count(*) from wf_runs r, jsonb_each_text(r.meta_json->'funnel') kv
   where r.live and r.kind='session' and kv.key ~ ':(unknown|stale)$' group by 1,2 order by 1,2"

echo "=== ④ universe_snapshots (id | 분기 | 상태 | 계산 KST | 이름 사슬로 빠진 수 | 빠진 종목)"
q "select id, quarter, status, to_char(computed_at at time zone 'Asia/Seoul','YYYY-MM-DD HH24:MI'),
   coalesce((select count(*) from jsonb_object_keys(case when jsonb_typeof(source->'name_chain_dropped')='object' then source->'name_chain_dropped' else '{}'::jsonb end)),0),
   coalesce((select string_agg(k, ',') from jsonb_object_keys(case when jsonb_typeof(source->'name_chain_dropped')='object' then source->'name_chain_dropped' else '{}'::jsonb end) k),'')
   from universe_snapshots order by id"

echo "=== ⑤ 판마다 동시에 열린 매매 최댓값 상위 (종류 | 종목 | 매매법 | 최대 동시 | 그 날 수(≥20) | 매매 수 | 첫 · 마지막 열림 KST)"
q "with t as (select t.run_id, t.opened_at, t.closed_at from wf_trades t join wf_runs r on r.id=t.run_id where r.live and t.opened_at is not null),
   c as (select a.run_id, a.opened_at, (select count(*) from t b where b.run_id=a.run_id and b.opened_at<=a.opened_at and (b.closed_at is null or b.closed_at>a.opened_at)) n from t a)
   select r.kind, r.symbol, r.playbook_id, max(c.n), count(distinct (c.opened_at at time zone 'Asia/Seoul')::date) filter (where c.n>=20), count(*),
   to_char(min(c.opened_at) at time zone 'Asia/Seoul','YYYY-MM-DD') || ' ~ ' || to_char(max(c.opened_at) at time zone 'Asia/Seoul','YYYY-MM-DD')
   from c join wf_runs r on r.id=c.run_id group by 1,2,3 order by 4 desc limit 12"
echo "=== ⑤ 손절 ÷ 진입 거리 (매매법 | 방향 | 결과 | 매매 수 | 중앙 % | 최소 % | 최대 %) — planned_stop 은 트레일로 덮어써진다(처음 값 아님)"
q "select r.playbook_id, t.direction, t.outcome, count(*), round((percentile_cont(0.5) within group (order by abs(t.planned_stop/t.entry-1)))::numeric*100,2),
   round(min(abs(t.planned_stop/t.entry-1))*100,2), round(max(abs(t.planned_stop/t.entry-1))*100,2)
   from wf_trades t join wf_runs r on r.id=t.run_id where r.live and t.opened_at is not null and t.entry>0 and t.planned_stop>0
   group by 1,2,3 order by 1,2,3 limit 80"
