#!/usr/bin/env bash
# 라이브 매매 분석기(T444) — **서버에서 도는 쪽**: 읽기만 · 가볍게 · 한 덩어리(tar)로 묶는다.
#   사용: pull_live_review.sh 가 올려서 `bash /tmp/live_review_dump.sh <DAYS>` 로 부른다. 사람이 직접 부를 일은 없다.
#
# 🔴 전제(사용자 2026-10-09): 라이브에는 부하가 거의 없어야 한다.
#   - psql 읽기 9번(실계좌 판 · 매매 · 주문 · 막힌 후보 event_logs(T562) + 표준 줄 넷(T1259 · 9 절) · 수십 ~ 수백 줄)
#   - 앱 로그 회전 파일(runlogs/app/*.jsonl · 최근 DAYS 일) 을 잡음 줄(HTTP · 봉 적재 · 아웃바운드) 빼고 복사
#   - 거래소 조회 3 ~ 4번(자금 원장 · 끝난 주문 · 닫힌 포지션(25 일 조각마다 한 번 · T1292) · 포지션) — api 컨테이너 안 파이썬 한 번
#   - 펀드 파일 읽기
#   라이브 API 프로세스(HTTP)는 두드리지 않는다. 쓰기 없음. 시크릿은 어디에도 안 찍는다.
set -uo pipefail
DAYS="${1:-30}"
OUT=/tmp/live_review
rm -rf "$OUT" && mkdir -p "$OUT"
PSQL=(docker exec updown_live-postgres-1 psql -U updown -d updown -tA -F $'	')
SINCE="now() - interval '${DAYS} days'"
API=$(docker ps --filter "status=running" --format "{{.Names}}" | grep -E "^updown_live-api(_b)?-1$" | head -1)
echo "api=$API days=$DAYS at=$(date -u +%Y-%m-%dT%H:%M:%SZ)" > "$OUT/meta.txt"

# 1) 판(실계좌 전부 · 열린 것 + 닫힌 것) — meta_json 은 깔때기(문 통과 · 막힘 수)를 싣는다
"${PSQL[@]}" -c "select r.id, r.key, r.symbol, r.playbook_id, r.playbook, r.leverage, coalesce(r.margin_budget::text,''),
   to_char(r.opened_at at time zone 'UTC','YYYY-MM-DD\"T\"HH24:MI:SS\"Z\"'),
   coalesce(to_char(r.closed_at at time zone 'UTC','YYYY-MM-DD\"T\"HH24:MI:SS\"Z\"'),''), coalesce(r.closed_reason,''),
   replace(replace(coalesce(r.meta_json::text,'{}'), E'\t',' '), E'\n',' ')
   from wf_runs r where r.live order by r.opened_at" > "$OUT/runs.tsv"

# 2) 매매(실계좌 · 최근 DAYS 일 안에 진입 또는 아직 열림)
"${PSQL[@]}" -c "select t.run_id, r.symbol, r.playbook_id, t.trade_id, t.playbook, t.direction, coalesce(t.outcome,''), t.actor,
   to_char(t.placed_at at time zone 'UTC','YYYY-MM-DD\"T\"HH24:MI:SS\"Z\"'),
   coalesce(to_char(t.opened_at at time zone 'UTC','YYYY-MM-DD\"T\"HH24:MI:SS\"Z\"'),''),
   coalesce(to_char(t.closed_at at time zone 'UTC','YYYY-MM-DD\"T\"HH24:MI:SS\"Z\"'),''),
   t.entry, coalesce(t.exit_price::text,''), coalesce(t.planned_stop::text,''), coalesce(t.planned_target::text,''),
   t.leverage, coalesce(t.filled_leverage::text,''), coalesce(t.margin_used::text,''), coalesce(t.contracts::text,''),
   coalesce(t.funding_paid::text,''), coalesce(t.fee_actual::text,''), coalesce(t.realized_adjust::text,''),
   coalesce(t.half_price::text,''), coalesce(to_char(t.half_at at time zone 'UTC','YYYY-MM-DD\"T\"HH24:MI:SS\"Z\"'),''),
   replace(replace(coalesce(t.evidence_json::text,'{}'), E'\t',' '), E'\n',' '),
   -- contract_adjust 는 0135(미배포) 열 — to_jsonb 로 읽어 서버에 열이 없어도(빈 칸) 덤프가 깨지지 않는다
   coalesce(to_jsonb(t)->>'contract_adjust','')
   from wf_trades t join wf_runs r on r.id = t.run_id
   where r.live and (t.opened_at >= $SINCE or t.closed_at is null or t.placed_at >= $SINCE)
   order by t.placed_at" > "$OUT/trades.tsv"

# 3) 주문(실계좌 · 최근 DAYS 일) — 역할 · 상태 · 가격 · 계약 · 체결가(raw)
"${PSQL[@]}" -c "select o.run_id, o.trade_id, o.role, o.status, coalesce(o.price::text,''), coalesce(o.contracts,''),
   to_char(o.created_at at time zone 'UTC','YYYY-MM-DD\"T\"HH24:MI:SS\"Z\"'),
   coalesce(o.raw_json->>'fill_price',''), coalesce(o.raw_json->>'finish_as',''), coalesce(o.raw_json->>'text','')
   from wf_orders o join wf_runs r on r.id = o.run_id
   where r.live and o.created_at >= $SINCE order by o.created_at" > "$OUT/orders.tsv"

# 4) 펀드 파일(원장 · 브레이크 원장 · 다리 · 앵커)
docker exec "$API" sh -c 'cat /app/logs/funds/*.json 2>/dev/null' > "$OUT/fund.json" || echo '{}' > "$OUT/fund.json"

# 5) 앱 로그 회전 파일 — 최근 DAYS 일 · 잡음 줄 제외 · 시크릿 무관(구조화 사건 줄만)
LOGDIR=/var/lib/docker/volumes/updown_live_runlogs/_data/app
: > "$OUT/events.jsonl"
for ((i=DAYS-1; i>=0; i--)); do
  d=$(date -u -d "-$i day" +%Y-%m-%d)
  for f in $(sudo -n find "$LOGDIR" -maxdepth 1 -type f -name "*-$d.jsonl" 2>/dev/null | sort); do
    sudo -n grep -h '"event_type"' "$f" 2>/dev/null \
      | grep -vE 'HTTP Request|outbound_request|stored_candles_filled|toss_candles_fetched|live_feed_backfilled|api_memory_beat|gate_ws_' \
      >> "$OUT/events.jsonl"
  done
done
# 오늘 치가 회전 파일에 아직 없으면 컨테이너 로그에서(기동 뒤만)
if [ ! -s "$OUT/events.jsonl" ]; then
  docker logs --since "${DAYS}d" "$API" 2>&1 | grep '"event_type"' \
    | grep -vE 'HTTP Request|outbound_request|stored_candles_filled|toss_candles_fetched|live_feed_backfilled|api_memory_beat|gate_ws_' \
    >> "$OUT/events.jsonl"
fi

# 6) 거래소 — api 컨테이너 안에서 한 번(키는 컨테이너 env · 출력엔 안 찍힘)
cat > /tmp/live_review_exchange.py <<'PY'
import asyncio, json, os, time
from updown.marketdata.gate.trade_client import LIVE_BASE_URL, SETTLE, GateTradeClient
async def main() -> None:
    key, sec = os.environ.get("GATE_API_KEY", ""), os.environ.get("GATE_API_SECRET", "")
    if not (key and sec):
        print(json.dumps({"error": "no live keys"})); return
    c = GateTradeClient(key, sec, base_url=LIVE_BASE_URL)
    req = c._request
    days = int(os.environ.get("LR_DAYS", "30"))
    since = int(time.time()) - days * 86400
    out = {}
    out["account"] = await c.get_account()
    out["positions"] = await c.get_positions()
    out["account_book"] = await req("GET", f"/futures/{SETTLE}/account_book", params={"limit": "1000"})
    out["finished_orders"] = await req("GET", f"/futures/{SETTLE}/orders", params={"status": "finished", "limit": "1000"})
    # T1292 — 청산 이력은 한 번에 30 일까지만 온다(`from` 만 주면 from 부터 30 일 · 60 일 덤프가 앞 30 일만
    #   받았다). 25 일 조각으로 나눠 from · to 를 둘 다 주고, 한 쪽(1000 줄)이 차면 offset 으로 넘긴다.
    pcs, seen, capped = [], set(), False
    begin, now_s = since, int(time.time()) + 1
    while begin < now_s:
        end = min(now_s, begin + 25 * 86400)
        for page in range(10):
            part = await req("GET", f"/futures/{SETTLE}/position_close", params={"limit": "1000", "offset": str(page * 1000), "from": str(begin), "to": str(end)})
            for r in part:
                k = (str(r.get("contract")), str(r.get("time_us") or r.get("time")), str(r.get("text")), str(r.get("pnl")))
                if k not in seen:
                    seen.add(k)
                    pcs.append(r)
            if len(part) < 1000:
                break
        else:
            capped = True
        begin = end
    out["position_close"] = pcs
    if capped:
        out["position_close_capped"] = True
    # 라이브 점검(live-check · 2026-10-11) — 걸린 손절(조건부) · 대기 주문. 실패해도 나머지는 낸다.
    try:
        out["price_orders"] = await req("GET", f"/futures/{SETTLE}/price_orders", params={"status": "open"})
    except Exception as exc:
        out["price_orders_error"] = type(exc).__name__
    try:
        out["open_orders"] = await req("GET", f"/futures/{SETTLE}/orders", params={"status": "open"})
    except Exception as exc:
        out["open_orders_error"] = type(exc).__name__
    print(json.dumps(out, default=str))
asyncio.run(main())
PY
docker cp /tmp/live_review_exchange.py "$API":/tmp/live_review_exchange.py
docker exec -e LR_DAYS="$DAYS" "$API" python /tmp/live_review_exchange.py 2>/dev/null | grep -v '^{"module' | grep -v '^20' > "$OUT/exchange.json" || echo '{}' > "$OUT/exchange.json"

# 7) 지금 상태(라이브 점검 live-check · 2026-10-11) — 컨테이너 · 스위치 · 리더 · 정지 스위치 · 서버 자원.
#    값은 상태 · 숫자 · 스위치(0/1) · 태그만. 키 · 비밀값 · 주소는 안 찍는다. API 는 /health 한 번만 부른다(가볍다).
H="$OUT/health.txt"
{
  echo "at|$(date -u +%Y-%m-%dT%H:%M:%SZ)"
  echo "api|$API"
  docker ps -a --format "{{.Names}}|{{.Status}}|{{.Image}}" | grep -E "^updown_live-" | sed 's/^/container|/'
  grep -E "^(IMAGE_TAG|LIVE_ORDERS|UPDOWN_MARKETS)=" ~/updown/.env.live 2>/dev/null | sed 's/=/|/; s/^/env|/'
  echo "leader_pttl|$(docker exec updown_live-redis-1 redis-cli pttl updown:api:trader 2>/dev/null)"
  echo "leader_health|$(docker exec "$API" python -c "import urllib.request,json;print(json.load(urllib.request.urlopen('http://127.0.0.1:8000/health',timeout=20)).get('trading_leader'))" 2>/dev/null | tail -1)"
  echo "api_started|$(docker inspect -f '{{.State.StartedAt}}' "$API" 2>/dev/null)"
  echo "halt|$("${PSQL[@]}" -c "select coalesce(max(value),'') || '|' || coalesce(to_char(max(updated_at) at time zone 'UTC','YYYY-MM-DD\"T\"HH24:MI:SS\"Z\"'),'') from app_settings where key='live_entries_halted'")"
  free -m | awk '/^Mem:/ {print "mem|"$2"|"$3"|"$7} /^Swap:/ {print "swap|"$2"|"$3}'
  vmstat 1 2 | tail -1 | awk '{print "cpu|"$13"|"$15"|"$17}'
  df -P / | awk 'NR==2 {print "disk|"$5}'
} > "$H" 2>/dev/null

# 8) 막힌 후보(T562 · event_logs 의 session_candidate_blocked · 최근 DAYS 일) — 적힌 시각 · payload 한 줄.
#    읽기만 한다(event_logs 는 append-only · 규칙 8-2). ts · event_type 에 인덱스가 있어 가볍다.
"${PSQL[@]}" -c "select to_char(e.ts at time zone 'UTC','YYYY-MM-DD\"T\"HH24:MI:SS\"Z\"'),
   replace(replace(e.payload_json::text, E'\t',' '), E'\n',' ')
   from event_logs e where e.event_type = 'session_candidate_blocked' and e.ts >= $SINCE
   order by e.ts" > "$OUT/blocked.tsv"

# 9) 표준 매매 줄(T1259 · 2026-12-08) — 읽기 넷(SELECT 만 · 수십 ~ 수백 줄). 실패해도 나머지는 낸다(빈 파일 = "못 채움").
#    9-1 원장 덧 칸(처음 손절 · 모형 비용 · 반익 까닭 · 쪽지) — to_jsonb 로 읽어 서버에 열이 없어도 깨지지 않는다
"${PSQL[@]}" -c "select t.run_id, t.trade_id, coalesce(to_jsonb(t)->>'initial_stop',''), coalesce(to_jsonb(t)->>'cost_pct',''),
   coalesce(to_jsonb(t)->>'half_by',''), replace(replace(coalesce(to_jsonb(t)->>'note',''), E'\t',' '), E'\n',' '),
   -- 불타기 체결(계약 · 체결가) — 원장 entry 는 첫 몫 값이라 평단은 이 둘을 더해야 나온다(2026-12-04 ZEC)
   coalesce(to_jsonb(t)->'add_json'->>'contracts',''), coalesce(to_jsonb(t)->'add_json'->>'fill','')
   from wf_trades t join wf_runs r on r.id = t.run_id
   where r.live and (t.opened_at >= $SINCE or t.closed_at is null or t.placed_at >= $SINCE)
   order by t.placed_at" > "$OUT/trades_plus.tsv"
#    9-2 계획 진입가 · 원한 계약 → 보낸 계약 · 쓸 돈(wf_calibration 진입 줄 · 덧붙이기만 표)
"${PSQL[@]}" -c "select c.run_id, c.trade_id, coalesce(c.intended_price::text,''), coalesce(c.wanted_contracts::text,''),
   coalesce(c.sent_contracts::text,''), to_char(c.created_at at time zone 'UTC','YYYY-MM-DD\"T\"HH24:MI:SS\"Z\"'),
   replace(replace(coalesce(c.extra_json::text,'{}'), E'\t',' '), E'\n',' ')
   from wf_calibration c join wf_runs r on r.id = c.run_id
   where r.live and c.kind = 'entry' and c.created_at >= $SINCE order by c.created_at" > "$OUT/calibration.tsv"
#    9-3 청산 근거(event_logs 의 live_close_basis · 읽기만 · 규칙 8-2)
"${PSQL[@]}" -c "select to_char(e.ts at time zone 'UTC','YYYY-MM-DD\"T\"HH24:MI:SS\"Z\"'),
   replace(replace(e.payload_json::text, E'\t',' '), E'\n',' ')
   from event_logs e where e.event_type = 'live_close_basis' and e.ts >= $SINCE
   order by e.ts" > "$OUT/close_basis.tsv"
#    9-4 전 기간 닫힌 매매 요약 줄(다리별 기대 대 실계좌 표의 증거 · 근거 글 없이 값만)
"${PSQL[@]}" -c "select t.run_id, r.symbol, t.trade_id, t.playbook, t.direction, coalesce(t.outcome,''),
   coalesce(to_char(t.opened_at at time zone 'UTC','YYYY-MM-DD\"T\"HH24:MI:SS\"Z\"'),''),
   coalesce(to_char(t.closed_at at time zone 'UTC','YYYY-MM-DD\"T\"HH24:MI:SS\"Z\"'),''),
   t.entry, coalesce(t.exit_price::text,''), coalesce(to_jsonb(t)->>'initial_stop',''), coalesce(t.planned_stop::text,''),
   t.leverage, coalesce(t.filled_leverage::text,''), coalesce(t.margin_used::text,''),
   coalesce(t.funding_paid::text,''), coalesce(t.fee_actual::text,''), coalesce(t.half_price::text,''),
   coalesce(to_jsonb(t)->>'cost_pct',''), coalesce(t.contracts::text,''),
   coalesce(to_jsonb(t)->'add_json'->>'contracts',''), coalesce(to_jsonb(t)->'add_json'->>'fill','')
   from wf_trades t join wf_runs r on r.id = t.run_id
   where r.live and t.closed_at is not null and t.exit_price is not null
   order by t.opened_at" > "$OUT/trades_all.tsv"

wc -l "$OUT"/*.tsv "$OUT"/events.jsonl | sed 's|/tmp/live_review/||' >> "$OUT/meta.txt"
tar -C /tmp -czf /tmp/live_review.tgz live_review
cat "$OUT/meta.txt"
