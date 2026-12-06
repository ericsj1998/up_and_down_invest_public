"""그림자 판(T1180)의 시작 상태를 실계좌 스냅샷에서 심는다 — 서버는 안 건드린다.

스냅샷 = `make live-check` 가 받은 `logs/live_review/snapshots/<시각>/`(파일만 읽음).
심는 것:

| 무엇 | 어디로 |
|---|---|
| 계좌 총액 · 쓸 수 있는 돈 · 포지션 | `SHADOW_STATE_PATH`(그림자 클라이언트가 이것으로 답함) |
| 열린 판(키 · 매매법 · 배율 · **저장 예산 그대로** · 머리) | 그림자 DB `wf_runs` |
| 펀드 파일(다리 세트 · 진입 다리 · 원장 · 브레이크) | `FUNDS_ROOT/<펀드 id>.json` |

`--shake 0.05` 는 계좌 총액을 5% 낮춰 심는다(불변식 ③ 흔들기).

⚠️ 한계(v1): 열린 매매(`wf_trades`)는 안 심는다 — 그림자 포지션은 스냅샷 포지션을 그대로
돌려주거나(기본) 비운다(`--flat`). 맞대기 보고가 실계좌 보유 종목의 진입 차이를 따로 가른다.

사용(워크트리 루트 · `.env.shadow` 를 읽어 경로 · DB 를 안다):
    python scripts/ops/shadow_seed.py [--snapshot DIR] [--only A,B] [--no-fund] [--shake 0.05]
"""

import argparse
import json
import sys
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "scripts" / "ops"))

from shadow_guard import read_env_file  # noqa: E402

RUN_CELLS = 11
"""`runs.tsv` 한 줄의 열 수(`live_review_dump.sh` 1))."""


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
    state_path.write_text(json.dumps(state, ensure_ascii=False, indent=1), encoding="utf-8")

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
    total = Decimal(str(state["account"].get("total", "0")))
    put = seed_db(env["DATABASE_URL"], runs, total)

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
    print(
        f"✅ 심음 — 스냅샷 {snap.name} · 판 {len(runs)}(새로 넣음 {put}) · "
        f"저장 예산 합 {budgets:.2f} · 계좌 총액 {total:.2f}(흔들기 {args.shake:.0%}) · "
        f"포지션 {len(state['positions'])} · 펀드 파일 {len(funds)} · 펀드 밖이라 뺀 판 {dropped}"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
