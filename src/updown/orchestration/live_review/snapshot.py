"""스냅샷 읽기 — `pull_live_review.sh` 가 받아 둔 폴더를 자료형으로 (T444)."""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any, cast

TRADE_COLUMNS = (
    "run_id",
    "symbol",
    "run_playbook_id",
    "trade_id",
    "playbook",
    "direction",
    "outcome",
    "actor",
    "placed_at",
    "opened_at",
    "closed_at",
    "entry",
    "exit_price",
    "planned_stop",
    "planned_target",
    "leverage",
    "filled_leverage",
    "margin_used",
    "contracts",
    "funding_paid",
    "fee_actual",
    "realized_adjust",
    "half_price",
    "half_at",
    "evidence_json",
    "contract_adjust",  # T606 · 0135 — 맨 끝에 붙인다(옛 스냅샷은 이 칸이 없어 빈 값으로 읽힌다)
)
RUN_COLUMNS = (
    "id",
    "key",
    "symbol",
    "playbook_id",
    "playbook",
    "leverage",
    "margin_budget",
    "opened_at",
    "closed_at",
    "closed_reason",
    "meta_json",
)
ORDER_COLUMNS = (
    "run_id",
    "trade_id",
    "role",
    "status",
    "price",
    "contracts",
    "created_at",
    "fill_price",
    "finish_as",
    "text",
)


def dec(v: object) -> Decimal | None:
    """문자열 → Decimal. 빈 값 · 못 읽는 값은 None (0 으로 꾸미지 않는다)."""
    if v is None:
        return None
    s = str(v).strip()
    if not s:
        return None
    try:
        return Decimal(s)
    except InvalidOperation:
        return None


def when(v: object) -> datetime | None:
    """ISO 문자열(UTC) → aware datetime. 빈 값은 None."""
    s = str(v or "").strip()
    if not s:
        return None
    try:
        out = datetime.fromisoformat(s.replace("Z", "+00:00"))
    except ValueError:
        return None
    return out if out.tzinfo else out.replace(tzinfo=UTC)


def blended_entry(
    entry: Decimal | None,
    contracts: Decimal | None,
    add_contracts: Decimal | None,
    add_fill: Decimal | None,
) -> tuple[Decimal | None, Decimal]:
    """불타기까지 넣은 평단과 명목 배수.

    원장 `entry` 는 첫 몫 체결가다 — 불타기(둘째 몫)가 있으면 실제 평단은 계약 수 무게 평균이고,
    값 움직임 · 순 % · R 을 첫 몫 값으로 세면 돈(거래소 손익)과 부호까지 갈릴 수 있다
    (2026-12-04 ZEC: 첫 몫 856.74 x 10 + 불타기 959.06 x 9 → 평단 905.21 · 청산 888.33).

    Args:
        entry: 첫 몫 체결가(원장 `entry`).
        contracts: 첫 몫 계약 수.
        add_contracts: 불타기 계약 수(없으면 None).
        add_fill: 불타기 체결가(없으면 None).

    Returns:
        (평단, 명목 배수 = 전체 명목 ÷ 첫 몫 명목). 불타기가 없거나 값이 모자라면 (entry, 1).
    """
    if (
        entry is None
        or not contracts
        or not add_contracts
        or add_fill is None
        or contracts <= 0
        or add_contracts <= 0
    ):
        return entry, Decimal(1)
    first, extra = entry * contracts, add_fill * add_contracts
    return (first + extra) / (contracts + add_contracts), (first + extra) / first


@dataclass(frozen=True, slots=True)
class Trade:
    """실계좌 매매 한 줄 — 원장(`wf_trades`)의 사실만."""

    run_id: str
    symbol: str
    run_playbook_id: str
    trade_id: str
    playbook: str
    direction: str
    outcome: str
    actor: str
    placed_at: datetime | None
    opened_at: datetime | None
    closed_at: datetime | None
    entry: Decimal | None
    exit_price: Decimal | None
    planned_stop: Decimal | None
    planned_target: Decimal | None
    leverage: Decimal | None
    filled_leverage: Decimal | None
    margin_used: Decimal | None
    contracts: int | None
    funding_paid: Decimal | None
    fee_actual: Decimal | None
    realized_adjust: Decimal | None
    half_price: Decimal | None
    half_at: datetime | None
    evidence: dict[str, Any] = field(default_factory=dict[str, Any])
    contract_adjust: Decimal | None = None
    """계약 손익 - 의도 손익(T606) — 옛 스냅샷 · 모형은 None."""
    add_contracts: Decimal | None = None
    add_fill: Decimal | None = None
    """불타기 체결(계약 · 체결가 · 덤프 `trades_plus.tsv` · T1259) — 옛 스냅샷은 None."""

    @property
    def leg(self) -> str:
        """다리 이름 = 귀속 키의 `@` 앞 (`private_strategy`)."""
        return self.playbook.split("@", 1)[0]

    @property
    def entry_blend(self) -> tuple[Decimal | None, Decimal]:
        """(평단, 명목 배수) — 불타기가 없으면 (원장 `entry`, 1). 셈은 `blended_entry`."""
        first = None if self.contracts is None else Decimal(self.contracts)
        return blended_entry(self.entry, first, self.add_contracts, self.add_fill)

    @property
    def avg_entry(self) -> Decimal | None:
        """불타기까지 넣은 평단 — 원장 `entry` 는 첫 몫 체결가라 R · 돈 셈은 이 값으로 한다."""
        return self.entry_blend[0]

    @property
    def is_long(self) -> bool:
        """롱인가 — 원장 방향 문자열(LONG · L · BUY)."""
        return self.direction.strip().upper() in ("LONG", "L", "BUY", "롱", "매수")

    @property
    def closed(self) -> bool:
        """닫혔나 — 청산 시각과 청산가가 둘 다 있다."""
        return self.closed_at is not None and self.exit_price is not None

    @property
    def stop_distance(self) -> Decimal | None:
        """1R = |진입 - 계획 손절| ÷ 진입 (비율). 없으면 None."""
        if self.entry is None or self.planned_stop is None or self.entry == 0:
            return None
        d = abs(self.entry - self.planned_stop) / self.entry
        return d if d > 0 else None

    def r_of(self, price: Decimal) -> Decimal | None:
        """가격 하나를 R 로 — 방향을 맞춘다(롱은 위가 +, 숏은 아래가 +).

        값 움직임은 **평단**에서 잰다(표준 매매 줄과 같은 셈 · T1259) — 불타기 매매를 첫 몫
        체결가로 세면 R 은 + 인데 돈은 손실로 갈린다(2026-12-04 ZEC: R +0.55 대 -3.37 USDT).
        1R(손절 거리)은 그대로 첫 몫 진입가 ↔ 계획 손절이다. 불타기가 없으면 옛 값과 같다.

        Args:
            price: R 로 바꿀 가격(청산가 · 봉의 고가 · 저가 등).

        Returns:
            R. 진입가나 계획 손절이 없으면 None.
        """
        d = self.stop_distance
        avg = self.avg_entry
        if d is None or avg is None or avg == 0:
            return None
        move = (price - avg) / avg
        return (move if self.is_long else -move) / d


@dataclass(frozen=True, slots=True)
class Run:
    """실계좌 판 한 줄 — 깔때기(`meta_json["funnel"]`)가 문 통과 · 막힘 수를 싣는다."""

    id: str
    key: str
    symbol: str
    playbook_id: str
    playbook: str
    leverage: Decimal | None
    margin_budget: Decimal | None
    opened_at: datetime | None
    closed_at: datetime | None
    closed_reason: str
    meta: dict[str, Any] = field(default_factory=dict[str, Any])


@dataclass(frozen=True, slots=True)
class Order:
    """실계좌 주문 한 줄(`wf_orders`) — 역할 · 상태 · 가격 · 체결가."""

    run_id: str
    trade_id: str
    role: str
    status: str
    price: Decimal | None
    contracts: str
    created_at: datetime | None
    fill_price: Decimal | None
    finish_as: str
    text: str


FOMC_PAGE = "fomc_page.html"
"""끌어오기 단계가 받아 둔 연준 회의 일정 페이지(`sync_fomc.py --save-page` · T1281).

못 받았으면 본문 대신 옆 `fomc_page.err` 에 까닭 한 줄이 있다."""


@dataclass(frozen=True, slots=True)
class PageFetch:
    """끌어오기 단계가 받아 둔 공개 페이지 한 장 (T1281).

    셋을 가른다 — 받음(`text`) · 못 받음(`error` = 까닭 한 줄) · 이 스냅샷에 없음(둘 다 빔 ·
    옛 덤프). 못 받은 것을 "다른 것 없음" 으로 접지 않도록 보고서가 셋을 따로 적는다(규칙 #8).
    """

    text: str | None = None
    error: str = ""


def _page(path: Path) -> PageFetch:
    """`fomc_page.html` · 옆 `.err` 를 읽는다. 본문이 있으면 본문이 이긴다."""
    if path.exists():
        return PageFetch(text=path.read_text(encoding="utf-8", errors="replace"))
    err = path.with_suffix(".err")
    if err.exists():
        return PageFetch(error=err.read_text(encoding="utf-8").strip() or "까닭 모름")
    return PageFetch()


@dataclass(slots=True)
class Snapshot:
    """끌어온 한 벌."""

    path: Path
    taken_at: datetime | None
    runs: list[Run]
    trades: list[Trade]
    orders: list[Order]
    fund: dict[str, Any]
    events: list[dict[str, Any]]
    exchange: dict[str, Any]
    blocked: list[dict[str, Any]] | None = None
    """막힌 후보(`event_logs` · `session_candidate_blocked` · T562) — `ts`(적힌 시각) + payload 칸.

    None 이면 덤프에 그 파일이 없다(옛 덤프) — 빈 목록(막힌 후보 0)과 가른다.
    """
    fomc_page: PageFetch = field(default_factory=PageFetch)
    """연준 회의 일정 페이지 — 로컬이 끌어오기 때 받는다(서버 덤프가 아니다).

    "발표 일정" 줄이 달력 · 일정 파일과 맞댄다(T1281)."""


BLOCKED_COLUMNS = ("ts", "payload_json")


def _blocked(path: Path) -> list[dict[str, Any]] | None:
    """`blocked.tsv` 를 읽는다 — 줄마다 `{"ts": 적힌 시각, **payload}`. 파일이 없으면 None."""
    if not path.exists():
        return None
    return [{**_json(r["payload_json"]), "ts": r["ts"]} for r in _rows(path, BLOCKED_COLUMNS)]


def _rows(path: Path, columns: tuple[str, ...]) -> list[dict[str, str]]:
    if not path.exists():
        return []
    out: list[dict[str, str]] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        parts = line.split("\t")
        if len(parts) < len(columns):
            parts += [""] * (len(columns) - len(parts))
        out.append(dict(zip(columns, parts, strict=False)))
    return out


def _json(text: str) -> dict[str, Any]:
    try:
        got: object = json.loads(text) if text.strip() else {}
    except json.JSONDecodeError:
        return {}
    return cast("dict[str, Any]", got) if isinstance(got, dict) else {}


def load_snapshot(path: Path) -> Snapshot:
    """폴더를 읽는다. 없는 파일은 빈 값 — 어느 재료가 없었는지는 보고서가 적는다.

    Args:
        path: 스냅샷 폴더(`logs/live_review/snapshots/<시각>` 또는 `latest`).

    Returns:
        스냅샷.
    """
    path = path.resolve()
    taken: datetime | None = None
    meta = path / "meta.txt"
    if meta.exists():
        for tok in meta.read_text(encoding="utf-8").split():
            if tok.startswith("at="):
                taken = when(tok[3:])
    # 불타기 체결은 원장 덧 칸 파일에만 있다 — 없으면(옛 덤프) 빈 값이고 평단 = 첫 몫 체결가.
    adds = {r["trade_id"]: r for r in _rows(path / "trades_plus.tsv", PLUS_COLUMNS)}
    trades = [
        Trade(
            run_id=r["run_id"],
            symbol=r["symbol"],
            run_playbook_id=r["run_playbook_id"],
            trade_id=r["trade_id"],
            playbook=r["playbook"],
            direction=r["direction"],
            outcome=r["outcome"],
            actor=r["actor"],
            placed_at=when(r["placed_at"]),
            opened_at=when(r["opened_at"]),
            closed_at=when(r["closed_at"]),
            entry=dec(r["entry"]),
            exit_price=dec(r["exit_price"]),
            planned_stop=dec(r["planned_stop"]),
            planned_target=dec(r["planned_target"]),
            leverage=dec(r["leverage"]),
            filled_leverage=dec(r["filled_leverage"]),
            margin_used=dec(r["margin_used"]),
            contracts=int(r["contracts"]) if r["contracts"].strip().lstrip("-").isdigit() else None,
            funding_paid=dec(r["funding_paid"]),
            fee_actual=dec(r["fee_actual"]),
            realized_adjust=dec(r["realized_adjust"]),
            half_price=dec(r["half_price"]),
            half_at=when(r["half_at"]),
            evidence=_json(r["evidence_json"]),
            contract_adjust=dec(r.get("contract_adjust", "")),
            add_contracts=dec(adds.get(r["trade_id"], {}).get("add_contracts")),
            add_fill=dec(adds.get(r["trade_id"], {}).get("add_fill")),
        )
        for r in _rows(path / "trades.tsv", TRADE_COLUMNS)
    ]
    runs = [
        Run(
            id=r["id"],
            key=r["key"],
            symbol=r["symbol"],
            playbook_id=r["playbook_id"],
            playbook=r["playbook"],
            leverage=dec(r["leverage"]),
            margin_budget=dec(r["margin_budget"]),
            opened_at=when(r["opened_at"]),
            closed_at=when(r["closed_at"]),
            closed_reason=r["closed_reason"],
            meta=_json(r["meta_json"]),
        )
        for r in _rows(path / "runs.tsv", RUN_COLUMNS)
    ]
    orders = [
        Order(
            run_id=r["run_id"],
            trade_id=r["trade_id"],
            role=r["role"],
            status=r["status"],
            price=dec(r["price"]),
            contracts=r["contracts"],
            created_at=when(r["created_at"]),
            fill_price=dec(r["fill_price"]),
            finish_as=r["finish_as"],
            text=r["text"],
        )
        for r in _rows(path / "orders.tsv", ORDER_COLUMNS)
    ]
    trades = dedupe_trades(trades)
    fund_path = path / "fund.json"
    fund = _json(fund_path.read_text(encoding="utf-8")) if fund_path.exists() else {}
    events: list[dict[str, Any]] = []
    ev_path = path / "events.jsonl"
    if ev_path.exists():
        for line in ev_path.read_text(encoding="utf-8", errors="replace").splitlines():
            got = _json(line)
            if got:
                events.append(got)
    ex_path = path / "exchange.json"
    exchange = _json(ex_path.read_text(encoding="utf-8")) if ex_path.exists() else {}
    return Snapshot(
        path=path,
        taken_at=taken,
        runs=runs,
        trades=trades,
        orders=orders,
        fund=fund,
        events=events,
        exchange=exchange,
        blocked=_blocked(path / "blocked.tsv"),
        fomc_page=_page(path / FOMC_PAGE),
    )


PLUS_COLUMNS = (
    "run_id",
    "trade_id",
    "initial_stop",
    "cost_pct",
    "half_by",
    "note",
    "add_contracts",
    "add_fill",
)
CALIBRATION_COLUMNS = (
    "run_id",
    "trade_id",
    "intended_price",
    "wanted_contracts",
    "sent_contracts",
    "created_at",
    "extra_json",
)
CLOSED_COLUMNS = (
    "run_id",
    "symbol",
    "trade_id",
    "playbook",
    "direction",
    "outcome",
    "opened_at",
    "closed_at",
    "entry",
    "exit_price",
    "initial_stop",
    "planned_stop",
    "leverage",
    "filled_leverage",
    "margin_used",
    "funding_paid",
    "fee_actual",
    "half_price",
    "cost_pct",
    "contracts",
    "add_contracts",
    "add_fill",
)


@dataclass(frozen=True, slots=True)
class ClosedTrade:
    """전 기간 닫힌 매매 요약 한 줄(`trades_all.tsv` · T1259) — 다리별 기대 대 실계좌 표의 증거."""

    run_id: str
    symbol: str
    trade_id: str
    playbook: str
    direction: str
    outcome: str
    opened_at: datetime | None
    closed_at: datetime | None
    entry: Decimal | None
    exit_price: Decimal | None
    initial_stop: Decimal | None
    planned_stop: Decimal | None
    leverage: Decimal | None
    filled_leverage: Decimal | None
    margin_used: Decimal | None
    funding_paid: Decimal | None
    fee_actual: Decimal | None
    half_price: Decimal | None
    contracts: Decimal | None = None
    """첫 몫 계약 수."""
    add_contracts: Decimal | None = None
    add_fill: Decimal | None = None
    """불타기 체결(계약 · 체결가) — 원장 `entry` 는 첫 몫 값이다."""

    @property
    def leg(self) -> str:
        """다리 이름 = 귀속 키의 `@` 앞."""
        return self.playbook.split("@", 1)[0]

    @property
    def is_long(self) -> bool:
        """롱인가 — `Trade.is_long` 과 같은 식."""
        return self.direction.strip().upper() in ("LONG", "L", "BUY", "롱", "매수")


@dataclass(frozen=True, slots=True)
class Extras:
    """표준 매매 줄(T1259)이 더 읽는 재료 — 덤프 9 절. 파일이 없으면(옛 덤프) 그 칸은 None.

    None(파일 없음 = "못 채움")과 빈 값(받았는데 줄이 없음)을 가른다.
    """

    plus: dict[str, dict[str, str]] | None
    """매매 id → 원장 덧 칸(`initial_stop` · `cost_pct` · `half_by` · `note`)."""
    calibration: dict[str, dict[str, Any]] | None
    """매매 id → 진입 보정 줄(`intended_price` · `wanted_contracts` · `sent_contracts` · `extra`)."""  # noqa: E501
    close_basis: dict[str, dict[str, Any]] | None
    """매매 id → 청산 근거(`event_logs` `live_close_basis` payload · 마지막 줄)."""
    closed_all: list[ClosedTrade] | None
    """전 기간 닫힌 매매 요약."""
    evidence: dict[str, str]
    """매매 id → 근거 글(`evidence_json` 의 `detail` 을 이은 것 · 탐지기 문장 그대로)."""


def _evidence_text(text: str) -> str:
    try:
        got: object = json.loads(text) if text.strip() else []
    except json.JSONDecodeError:
        return ""
    rows = cast("list[object]", got) if isinstance(got, list) else []
    parts = [
        str(cast("dict[str, Any]", r).get("detail") or "") for r in rows if isinstance(r, dict)
    ]
    return " / ".join(p for p in parts if p)


def load_extras(path: Path) -> Extras:
    """표준 줄 재료를 읽는다 — 없는 파일은 None(그 칸은 보고서가 "못 채움" 으로 적는다).

    Args:
        path: 스냅샷 폴더.

    Returns:
        `Extras`. 같은 매매 id 가 여러 줄이면 마지막 줄(가장 새 것)을 쓴다.
    """
    path = path.resolve()

    def _keyed(name: str, columns: tuple[str, ...]) -> dict[str, dict[str, str]] | None:
        p = path / name
        if not p.exists():
            return None
        return {r["trade_id"]: r for r in _rows(p, columns) if r["trade_id"]}

    plus = _keyed("trades_plus.tsv", PLUS_COLUMNS)
    cal_rows = _keyed("calibration.tsv", CALIBRATION_COLUMNS)
    calibration: dict[str, dict[str, Any]] | None = None
    if cal_rows is not None:
        calibration = {k: {**r, "extra": _json(r["extra_json"])} for k, r in cal_rows.items()}
    basis: dict[str, dict[str, Any]] | None = None
    bp = path / "close_basis.tsv"
    if bp.exists():
        basis = {}
        for r in _rows(bp, BLOCKED_COLUMNS):
            payload = _json(r["payload_json"])
            tid = str(payload.get("trade_id") or "")
            if tid:
                basis[tid] = payload
    closed: list[ClosedTrade] | None = None
    cp = path / "trades_all.tsv"
    if cp.exists():
        closed = [
            ClosedTrade(
                run_id=r["run_id"],
                symbol=r["symbol"],
                trade_id=r["trade_id"],
                playbook=r["playbook"],
                direction=r["direction"],
                outcome=r["outcome"],
                opened_at=when(r["opened_at"]),
                closed_at=when(r["closed_at"]),
                entry=dec(r["entry"]),
                exit_price=dec(r["exit_price"]),
                initial_stop=dec(r["initial_stop"]),
                planned_stop=dec(r["planned_stop"]),
                leverage=dec(r["leverage"]),
                filled_leverage=dec(r["filled_leverage"]),
                margin_used=dec(r["margin_used"]),
                funding_paid=dec(r["funding_paid"]),
                fee_actual=dec(r["fee_actual"]),
                half_price=dec(r["half_price"]),
                contracts=dec(r["contracts"]),
                add_contracts=dec(r["add_contracts"]),
                add_fill=dec(r["add_fill"]),
            )
            for r in _rows(cp, CLOSED_COLUMNS)
        ]
    evidence = {
        r["trade_id"]: _evidence_text(r["evidence_json"])
        for r in _rows(path / "trades.tsv", TRADE_COLUMNS)
    }
    return Extras(
        plus=plus, calibration=calibration, close_basis=basis, closed_all=closed, evidence=evidence
    )


def dedupe_trades(trades: list[Trade]) -> list[Trade]:
    """같은 매매 id 가 여러 판에 있으면 하나만 — 전환 때 옛 판 줄은 `취소`(이관) · 새 판이 잇는다.

    Args:
        trades: 읽은 매매들.

    Returns:
        매매 id 마다 한 줄 — `취소` 아닌 줄 우선 · 그다음 청산 시각이 늦은 줄. 순서는 입력 순.
    """
    best: dict[str, Trade] = {}
    order: list[str] = []
    for t in trades:
        cur = best.get(t.trade_id)
        if cur is None:
            best[t.trade_id] = t
            order.append(t.trade_id)
            continue
        floor = datetime.min.replace(tzinfo=UTC)
        cur_cancel = cur.outcome == "취소"
        new_cancel = t.outcome == "취소"
        later = (t.closed_at or t.placed_at or floor) > (cur.closed_at or cur.placed_at or floor)
        if (cur_cancel and not new_cancel) or (cur_cancel == new_cancel and later):
            best[t.trade_id] = t
    return [best[k] for k in order]
