"""그림자 판(T1180)의 시작 상태를 실계좌 스냅샷에서 심는다 — 서버는 안 건드린다.

스냅샷 = `make live-check` 가 받은 `logs/live_review/snapshots/<시각>/`(파일만 읽음).
심는 것:

| 무엇 | 어디로 |
|---|---|
| 계좌 총액 · 쓸 수 있는 돈 · 포지션 | `SHADOW_STATE_PATH`(그림자 클라이언트가 이것으로 답함) |
| 열린 판(키 · 매매법 · 배율 · **저장 예산 그대로** · 머리) | 그림자 DB `wf_runs` |
| 열린 매매(다리 · 진입 시각 · 계획 · 계약 수 · 증거금 · 근거) | 그림자 DB `wf_trades` |
| 펀드 파일(다리 세트 · 진입 다리 · 원장 · 브레이크) | `FUNDS_ROOT/<펀드 id>.json` |

`--shake 0.05` 는 계좌 총액을 5% 낮춰 심는다(불변식 ③ 흔들기).

열린 매매를 심는 까닭(12-07 둘째 실행 · 차이 14 의 뿌리): 심지 않으면 판이 상태 파일의 포지션을
**입양**한다(`LiveRunner.adopt`). 입양 기록은 그 판의 대표 다리에 붙어 원래 다리의 시간 청산
(`max_hold_bars`)을 못 따르고, 펀드 자리도 그 다리로 안 센다 — 실계좌는 마감 청산 뒤 같은 봉에 다시
들었는데 그림자는 계속 들고 있어 후보조차 안 섰고, 빈 자리가 다른 종목에 갔다. 심은 매매는 실계좌와
같은 매매 id 라 판이 되살릴 때 `_revived_open` 으로 들어간다(진입을 다시 보내지 않는 길).

덤프(`live_review_dump.sh` 2))에 없는 칸은 이렇게 채운다 — 지어내지 않고 스냅샷 사실에서:
- `planned_first`: 그 매매의 1 차 익절 지정가(`t-<판>-<매매 id 8>-tp-1`)가 있으면 그 값 ·
  없으면 목표(`_enter` 가 반익을 버리면 1 차 = 목표 · 목표 지정가 `tp-2` 는 덤프에 있다).
- `cost_pct`: 비용표의 Gate 왕복(진입 때 세션이 적는 값 · 닫힌 뒤 맞춤은 열린 매매에 없다).
- `entry_fills` 빈 것(다리 하나) · `half_by` · `add_json` · `funding_keys_json` ·
  `initial_stop` 없음.

심은 뒤 DB 를 다시 읽어 스냅샷과 같은지 본다(`compare_seed` · 판 · 저장 예산 합 · 종목마다
열린 매매의 다리 · 진입 시각 · 계약 수 대 상태 파일 포지션). 어긋나면 종료 코드 1.

사용(워크트리 루트 · `.env.shadow` 를 읽어 경로 · DB 를 안다 · 묵은 판이 남지 않게 먼저
`bash scripts/ops/shadow_db.sh --reset && bash scripts/ops/shadow_db.sh`):
    python scripts/ops/shadow_seed.py [--snapshot DIR] [--only A,B] [--no-fund] [--shake 0.05]
        [--no-trades]
"""

import argparse
import json
import sys
import uuid
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "scripts" / "ops"))

from shadow_guard import read_env_file  # noqa: E402

RUN_CELLS = 11
"""`runs.tsv` 한 줄의 열 수(`live_review_dump.sh` 1))."""
TRADE_CELLS = 25
"""`trades.tsv` 한 줄에서 읽는 열 수(`live_review_dump.sh` 2)) — 26 번째 `contract_adjust` 는
없어도 된다."""
TP_FIRST = "tp-1"
"""1 차 익절 지정가 이름의 꼬리(`order_mapping` — `t-<판 꼬리>-<매매 id 8>-tp-1`)."""


def json_stream(text: str) -> list[dict[str, Any]]:
    """`cat a.json b.json` 처럼 이어 붙은 JSON 객체들을 하나씩 읽는다(펀드 파일 덤프)."""
    decoder = json.JSONDecoder()
    found: list[dict[str, Any]] = []
    index = 0
    text = text.strip()
    while index < len(text):
        obj, end = decoder.raw_decode(text, index)
        if isinstance(obj, dict):
            found.append(obj)
        index = end
        while index < len(text) and text[index].isspace():
            index += 1
    return found


def open_runs(runs_tsv: Path) -> list[dict[str, Any]]:
    """스냅샷 `runs.tsv` 의 열린 판(닫힘 칸이 빈 줄) — 열 순서는 `live_review_dump.sh` 1)."""
    rows: list[dict[str, Any]] = []
    for line in runs_tsv.read_text(encoding="utf-8").splitlines():
        cells = line.split("\t")
        if len(cells) < RUN_CELLS or cells[8]:
            continue
        rows.append(
            {
                "id": cells[0],
                "key": cells[1],
                "symbol": cells[2],
                "playbook_id": cells[3],
                "playbook": cells[4],
                "leverage": cells[5],
                "margin_budget": cells[6] or None,
                "opened_at": cells[7],
                "meta": json.loads(cells[10] or "{}"),
            }
        )
    return rows


def open_trades(trades_tsv: Path, run_ids: set[str]) -> list[dict[str, Any]]:
    """스냅샷 `trades.tsv` 의 열린 매매(닫힘 칸이 빈 줄) 가운데 심는 판의 것.

    Args:
        trades_tsv: 스냅샷 매매 덤프(열 순서 `live_review_dump.sh` 2)).
        run_ids: 심는 판 id(`wf_runs.id`) — 펀드 밖 판 · 엔진 기록 판의 매매는 뺀다.

    Returns:
        매매마다 덤프 칸을 이름으로. 빈 칸은 None.
    """
    rows: list[dict[str, Any]] = []
    if not trades_tsv.is_file():
        return rows
    for line in trades_tsv.read_text(encoding="utf-8").splitlines():
        cells = line.split("\t")
        if len(cells) < TRADE_CELLS or cells[10] or cells[0] not in run_ids:
            continue
        cells += [""] * (TRADE_CELLS + 1 - len(cells))  # 옛 덤프(`contract_adjust` 없음)
        cell = lambda index, row=cells: row[index] or None  # noqa: E731
        rows.append(
            {
                "run_id": cells[0],
                "symbol": cells[1],
                "trade_id": cells[3],
                "playbook": cells[4],
                "direction": cells[5],
                "outcome": cells[6],
                "actor": cells[7],
                "placed_at": cells[8],
                "opened_at": cell(9),
                "entry": cells[11],
                "planned_stop": cells[13],
                "planned_target": cell(14),
                "leverage": cells[15],
                "filled_leverage": cell(16),
                "margin_used": cell(17),
                "contracts": None if cell(18) is None else int(cells[18]),
                "funding_paid": cell(19),
                "fee_actual": cell(20),
                "realized_adjust": cell(21),
                "half_price": cell(22),
                "half_at": cell(23),
                "evidence": json.loads(cells[24] or "[]"),
                "contract_adjust": cell(25),
            }
        )
    return rows


def planned_first_of(trade: dict[str, Any], open_orders: list[dict[str, Any]]) -> str:
    """심는 매매의 1 차 익절가 — 그 매매 이름의 `tp-1` 지정가 값, 없으면 목표.

    Args:
        trade: `open_trades` 한 줄.
        open_orders: 스냅샷 거래소 대기 주문(`exchange.json` 의 `open_orders`).

    Returns:
        1 차 익절가(문자열). 목표도 없으면 진입가(덤프가 비운 옛 행 — 세션과 같은 기본).
    """
    tail = f"-{trade['trade_id'][:8]}-{TP_FIRST}"
    for row in open_orders:
        if str(row.get("text", "")).endswith(tail) and row.get("price") not in (None, ""):
            return str(row["price"])
    return str(trade["planned_target"] or trade["entry"])


def round_trip_cost() -> Decimal:
    """비용표의 Gate 왕복 비율 — 세션이 진입 때 `cost_pct` 로 적는 값과 같은 길."""
    from updown.common.costs import load_cost_table  # 지연 import — 시험이 모듈만 읽게
    from updown.common.domain.instrument import Market

    return load_cost_table().for_market(Market.GATE).round_trip_pct


def seed_trades(
    db_url: str, trades: list[dict[str, Any]], open_orders: list[dict[str, Any]]
) -> int:
    """그림자 DB 에 열린 매매를 넣는다(같은 판 · 같은 매매 id 가 있으면 건너뜀) — 넣은 수."""
    import psycopg
    from psycopg.types.json import Jsonb

    cost = round_trip_cost()
    url = db_url.replace("postgresql+psycopg://", "postgresql://")
    put = 0
    with psycopg.connect(url) as conn, conn.cursor() as cur:
        for row in trades:
            cur.execute(
                """
                INSERT INTO wf_trades (id, run_id, trade_id, playbook, actor, direction, outcome,
                    placed_at, opened_at, closed_at, half_at, half_by, half_price,
                    entry_fills_json, funding_paid, realized_adjust, fee_actual, contract_adjust,
                    filled_leverage, contracts, margin_used, entry, exit_price, planned_stop,
                    planned_first, planned_target, cost_pct, leverage, note, evidence_json)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, NULL, %s, NULL, %s, %s, %s, %s, %s,
                    %s, %s, %s, %s, %s, NULL, %s, %s, %s, %s, %s, %s, %s)
                ON CONFLICT (run_id, trade_id) DO NOTHING
                """,
                (
                    uuid.uuid4(),
                    row["run_id"],
                    row["trade_id"],
                    row["playbook"],
                    row["actor"],
                    row["direction"],
                    row["outcome"],
                    row["placed_at"],
                    row["opened_at"],
                    row["half_at"],
                    row["half_price"],
                    Jsonb({}),
                    row["funding_paid"],
                    row["realized_adjust"],
                    row["fee_actual"],
                    row["contract_adjust"],
                    row["filled_leverage"],
                    row["contracts"],
                    row["margin_used"],
                    row["entry"],
                    row["planned_stop"],
                    planned_first_of(row, open_orders),
                    row["planned_target"] or row["entry"],
                    cost,
                    row["leverage"],
                    "그림자 심기 — 실계좌 스냅샷의 열린 매매(T1180)",
                    Jsonb(row["evidence"]),
                ),
            )
            put += cur.rowcount
        conn.commit()
    return put


def compare_seed(
    db_runs: list[tuple[str, str | None]],
    db_trades: list[tuple[str, str, str, str, int | None]],
    runs: list[dict[str, Any]],
    trades: list[dict[str, Any]],
    positions: list[dict[str, Any]],
) -> tuple[list[str], list[str]]:
    """심은 DB 를 스냅샷과 맞댄다 — (어긋남, 참고).

    Args:
        db_runs: DB 의 열린 판 (판 id · 저장 예산).
        db_trades: DB 의 열린 매매 (판 id · 종목 · 다리 · 진입 시각 ISO · 계약 수).
        runs: 심으려던 판(`open_runs`).
        trades: 심으려던 매매(`open_trades`).
        positions: 상태 파일 포지션(그림자 거래소).

    Returns:
        어긴 것(있으면 심기 실패)과 참고(심은 매매가 덮지 못한 포지션 — 판이 입양한다).
    """
    problems: list[str] = []
    notes: list[str] = []
    want_runs = {str(r["id"]): r["margin_budget"] for r in runs}
    got_runs = dict(db_runs)
    if set(got_runs) != set(want_runs):
        extra = sorted(set(got_runs) - set(want_runs))[:5]
        missing = sorted(set(want_runs) - set(got_runs))[:5]
        problems.append(
            f"열린 판이 다르다 — DB 에만 {extra} · 스냅샷에만 {missing} "
            "(묵은 판이면 shadow_db.sh --reset)"
        )
    want_sum = sum((Decimal(m) for m in want_runs.values() if m), Decimal(0))
    got_sum = sum((Decimal(str(m)) for m in got_runs.values() if m is not None), Decimal(0))
    if want_sum != got_sum:
        problems.append(f"저장 예산 합이 다르다 — DB {got_sum} · 스냅샷 {want_sum}")
    want_trades = {
        (str(t["run_id"]), t["symbol"], t["playbook"], _minute(t["placed_at"]), t["contracts"])
        for t in trades
    }
    got_trades = {(r, s, p, _minute(at), c) for r, s, p, at, c in db_trades}
    if want_trades != got_trades:
        problems.append(
            f"열린 매매가 다르다 — DB 에만 {sorted(got_trades - want_trades)[:3]} · "
            f"스냅샷에만 {sorted(want_trades - got_trades)[:3]}"
        )
    owed: dict[str, int] = {}
    for row in trades:
        # 반익을 거뒀으면 남은 계약 = 계약 - 계약 // 2(러너 `_half_closed` 와 같은 셈). 불타기
        # (`add_json`)는 덤프에 없어 못 센다 — 그런 매매면 여기서 어긋남으로 드러난다.
        contracts = abs(row["contracts"] or 0)
        left = contracts - (contracts // 2 if row.get("half_at") else 0)
        owed[row["symbol"]] = owed.get(row["symbol"], 0) + left
    held = {str(p.get("contract")): abs(int(str(p.get("size", "0")))) for p in positions}
    for symbol in sorted(set(owed) | set(held)):
        if symbol not in owed:
            notes.append(f"{symbol} 포지션 {held[symbol]} 계약 — 심은 매매 없음(판이 입양한다)")
        elif owed[symbol] != held.get(symbol, 0):
            problems.append(
                f"{symbol} 심은 매매 계약 합 {owed[symbol]} ≠ "
                f"상태 파일 포지션 {held.get(symbol, 0)}"
            )
    return problems, notes


def _minute(value: object) -> str:
    """ISO 시각(문자열 · datetime) → `YYYY-MM-DDTHH:MM`(UTC)."""
    at = (
        value
        if isinstance(value, datetime)
        else datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    )
    return at.astimezone(UTC).strftime("%Y-%m-%dT%H:%M")


def read_back(
    db_url: str,
) -> tuple[list[tuple[str, str | None]], list[tuple[str, str, str, str, int | None]]]:
    """그림자 DB 의 열린 판 · 열린 매매를 읽는다(읽기만)."""
    import psycopg

    url = db_url.replace("postgresql+psycopg://", "postgresql://")
    with psycopg.connect(url) as conn, conn.cursor() as cur:
        cur.execute(
            "SELECT id::text, margin_budget::text FROM wf_runs "
            "WHERE live AND closed_at IS NULL AND kind = 'session'"
        )
        runs = [(str(a), b) for a, b in cur.fetchall()]
        cur.execute(
            "SELECT t.run_id::text, r.symbol, t.playbook, t.placed_at, t.contracts "
            "FROM wf_trades t JOIN wf_runs r ON r.id = t.run_id "
            "WHERE t.closed_at IS NULL AND r.closed_at IS NULL"
        )
        trades = [(str(a), str(b), str(c), d.isoformat(), e) for a, b, c, d, e in cur.fetchall()]
    return runs, trades


def state_of(
    exchange: dict[str, Any], *, shake: float, flat: bool, only: set[str] | None
) -> dict[str, Any]:
    """그림자 상태 — 계좌(총액 · 쓸 수 있는 돈)를 `shake` 만큼 낮추고 포지션을 고른다."""
    account = dict(exchange.get("account") or {})
    if not account:
        raise SystemExit("⛔ 스냅샷 exchange.json 에 계좌가 없다 — make live-check 다시")
    factor = Decimal(1) - Decimal(str(shake))
    for name in ("total", "available", "cross_available"):
        if name in account and account[name] not in (None, ""):
            account[name] = str(
                (Decimal(str(account[name])) * factor).quantize(Decimal("0.00000001"))
            )
    positions = (
        []
        if flat
        else [p for p in exchange.get("positions") or [] if str(p.get("size", "0")) != "0"]
    )
    if only is not None:
        positions = [p for p in positions if p.get("contract") in only]
    held = {str(p.get("contract")) for p in positions}

    def mine(row: dict[str, Any]) -> bool:
        initial = row.get("initial") if isinstance(row.get("initial"), dict) else {}
        return str(initial.get("contract") or row.get("contract")) in held

    # 걸린 손절 · 대기 주문 — 그림자 판이 보유 포지션을 손절에서 계획으로 되읽어 이어받게(입양)
    stops = [r for r in exchange.get("price_orders") or [] if isinstance(r, dict) and mine(r)]
    waiting = [r for r in exchange.get("open_orders") or [] if isinstance(r, dict) and mine(r)]
    return {
        "account": account,
        "positions": positions,
        "price_orders": stops,
        "open_orders": waiting,
        "seeded_at": datetime.now(UTC).isoformat(),
        "shake": shake,
        "flat": flat,
    }


def seed_db(db_url: str, runs: list[dict[str, Any]], seed_cash: Decimal) -> int:
    """그림자 DB 에 열린 판을 넣는다(이미 있으면 건너뜀) — 넣은 수."""
    import psycopg  # 지연 import — 시험이 이 함수 없이도 모듈을 읽게

    url = db_url.replace("postgresql+psycopg://", "postgresql://")
    put = 0
    with psycopg.connect(url) as conn, conn.cursor() as cur:
        for row in runs:
            meta = row["meta"]
            cur.execute(
                """
                INSERT INTO wf_runs (id, key, anchor, live, kind, market, symbol, playbook,
                    playbook_id, seed_cash, margin_budget, leverage, profit_line, budget_cap,
                    skim_pct, opened_at, closed_at, closed_reason, meta_json)
                VALUES (%s, %s, %s, true, 'session', 'GATE', %s, %s, %s, %s, %s, %s, %s, %s,
                    %s, %s, NULL, NULL, %s)
                ON CONFLICT (key) DO NOTHING
                """,
                (
                    row["id"],
                    row["key"],
                    f"GATE:{row['symbol']}:{row['playbook']}:live",
                    row["symbol"],
                    row["playbook"],
                    row["playbook_id"],
                    seed_cash,
                    row["margin_budget"],
                    row["leverage"],
                    meta.get("profit_line") or None,
                    meta.get("budget_cap") or None,
                    meta.get("skim") or 0,
                    row["opened_at"],
                    json.dumps(meta, ensure_ascii=False),
                ),
            )
            put += cur.rowcount
        conn.commit()
    return put


def main() -> int:
    """심는다."""
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "--snapshot",
        default=str(REPO.parent / "up_and_down_invest/logs/live_review/snapshots/latest"),
    )
    parser.add_argument("--env", default=str(REPO / ".env.shadow"))
    parser.add_argument("--only", default="", help="쉼표로 종목 — 연기 시험용(판 두셋)")
    parser.add_argument(
        "--no-fund",
        action="store_true",
        help="펀드 파일을 안 심는다(판이 단독으로 뜬다 · 연기 시험)",
    )
    parser.add_argument(
        "--shake", type=float, default=0.0, help="계좌 총액을 이 비율만큼 낮춘다(불변식 ③)"
    )
    parser.add_argument("--flat", action="store_true", help="그림자 포지션을 비운다")
    parser.add_argument(
        "--no-trades",
        action="store_true",
        help="열린 매매를 안 심는다(v1 꼴 — 판이 포지션을 입양한다 · 견줌용)",
    )
    args = parser.parse_args()

    env = read_env_file(Path(args.env))
    snap = Path(args.snapshot).resolve()
    for name in ("runs.tsv", "fund.json", "exchange.json", "meta.txt"):
        if not (snap / name).is_file():
            raise SystemExit(f"⛔ 스냅샷에 {name} 가 없다: {snap}")
    only = {s.strip() for s in args.only.split(",") if s.strip()} or None

    exchange = json.loads((snap / "exchange.json").read_text(encoding="utf-8") or "{}")
    state = state_of(exchange, shake=args.shake, flat=args.flat, only=only)
    state["snapshot"] = {
        "dir": snap.name,
        "meta": (snap / "meta.txt").read_text(encoding="utf-8").splitlines()[0],
    }
    state_path = REPO / env["SHADOW_STATE_PATH"]
    state_path.parent.mkdir(parents=True, exist_ok=True)

    runs = open_runs(snap / "runs.tsv")
    if only is not None:
        runs = [r for r in runs if r["symbol"] in only]
    funds = [] if args.no_fund else json_stream((snap / "fund.json").read_text(encoding="utf-8"))
    dropped: list[str] = []
    if funds:
        # 펀드를 심으면 펀드 멤버 판만 — 덤프에는 판 종류(`kind`) 칸이 없어 엔진 다리의 기록 판
        # (세션 없이 도는 판)까지 세션 판으로 되살아나, 펀드 밖 단독 판이 생기고 앵커가 멈췄다
        # (그림자 첫 실전 12-05).
        members = {str(key) for fund in funds for key in (fund.get("runs") or {}).values()}
        dropped = [r["symbol"] for r in runs if r["key"] not in members]
        runs = [r for r in runs if r["key"] in members]
    trades = (
        []
        if args.no_trades or args.flat
        else open_trades(snap / "trades.tsv", {str(r["id"]) for r in runs})
    )
    # 보고가 "심은 매매가 덮은 보유" 와 "판이 입양한 보유" 를 가르게 상태 파일에 싣는다.
    state["seeded_trades"] = [
        {
            "trade_id": t["trade_id"],
            "symbol": t["symbol"],
            "leg": t["playbook"],
            "placed_at": t["placed_at"],
            "contracts": t["contracts"],
        }
        for t in trades
    ]
    state_path.write_text(json.dumps(state, ensure_ascii=False, indent=1), encoding="utf-8")
    total = Decimal(str(state["account"].get("total", "0")))
    put = seed_db(env["DATABASE_URL"], runs, total)
    put_trades = seed_trades(env["DATABASE_URL"], trades, state["open_orders"]) if trades else 0

    funds_root = REPO / env["FUNDS_ROOT"]
    funds_root.mkdir(parents=True, exist_ok=True)
    for fund in funds:
        fund_id = str(fund.get("fund_id") or "")
        if not fund_id:
            continue
        (funds_root / f"{fund_id}.json").write_text(
            json.dumps(fund, ensure_ascii=False), encoding="utf-8"
        )

    budgets = sum((Decimal(r["margin_budget"]) for r in runs if r["margin_budget"]), Decimal(0))
    db_runs, db_trades = read_back(env["DATABASE_URL"])
    problems, notes = compare_seed(db_runs, db_trades, runs, trades, state["positions"])
    if args.no_trades or args.flat:
        # v1 꼴 · 포지션 비움 — 매매를 일부러 안 심었으니 "포지션 대 매매" 칸은 참고로만.
        notes += [p for p in problems if "계약 합" in p]
        problems = [p for p in problems if "계약 합" not in p]
    print(
        f"{'⛔' if problems else '✅'} 심음 — 스냅샷 {snap.name} · "
        f"판 {len(runs)}(새로 넣음 {put}) · "
        f"열린 매매 {len(trades)}(새로 넣음 {put_trades}) · "
        f"저장 예산 합 {budgets:.2f} · 계좌 총액 {total:.2f}(흔들기 {args.shake:.0%}) · "
        f"포지션 {len(state['positions'])} · 펀드 파일 {len(funds)} · 펀드 밖이라 뺀 판 {dropped}"
    )
    for line in notes:
        print(f"  - 참고: {line}")
    for line in problems:
        print(f"  - ⛔ {line}")
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
