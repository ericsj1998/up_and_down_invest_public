# ruff: noqa: ARG005, E501
# pyright: reportUnknownLambdaType=false, reportPrivateUsage=false, reportUnknownArgumentType=false
"""T1175 — 분기 종목 교체가 새 멤버 판을 띄울 때의 판 예산 문.

2026-12-04 실계좌: 멤버 57 판의 저장 예산 합 933.58(띄운 날의 몫들 — 날마다 다른 값) · 계좌 941.99 ·
새 멤버 몫 15.96 → 판 단위 문이 "넘는다" 로 다시 띄우기를 막았다. 교체는 옛 판을 먼저 내리므로 그
종목은 한 시간 판 없이 있었다.

🔴 교체 걸음(`_universe_step`) → 진짜 `_spawn_session` → 진짜 예산 문(`_start_room`)을 지난다.
`_spawn_session` 을 통째로 바꿔 끼운 기존 시험(`test_universe_step.py`)은 이 문을 지나지 않아 결함을
못 봤다. `_live_start` 만 얇게 대신하고(거래소 · 러너 기동), 그 대역이 부르는 문은 진짜다 — 진짜
`_live_start` 가 같은 문을 같은 인자로 부르는지는 따로 못 박는다(`test_live_start_calls_the_same_gate`).
"""

from __future__ import annotations

import asyncio
import inspect
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from decimal import Decimal
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi import HTTPException

import updown.apps.api.rebalancer as rb
from updown.apps.api import walkforward as wf
from updown.common.domain.instrument import Market
from updown.decision.allocation import Basket, as_members
from updown.orchestration.rebalancer.legs import FundLeg
from updown.orchestration.rebalancer.rotation import RotationConfig
from updown.orchestration.walkforward.ledger import Outcome

NOW = datetime(2026, 10, 1, 0, 20, tzinfo=UTC)
CFG = RotationConfig(stagger_s=0.0, batch=10)


@dataclass
class _Rec:
    outcome: Outcome


@dataclass
class _Ledger:
    records: list[_Rec] = field(default_factory=list[_Rec])


@dataclass
class _Session:
    ledger: _Ledger = field(default_factory=_Ledger)
    entry_legs: frozenset[str] | None = None

    def pending_entry(self) -> None:
        return None


@dataclass
class _Live:
    session: _Session


@dataclass
class _Engine:
    basket: Basket
    balance: Decimal = Decimal(760)


@dataclass
class _Coord:
    engine: _Engine
    ports: dict[str, Any] = field(default_factory=dict[str, Any])

    def release(self, symbol: str) -> None:
        self.ports.pop(symbol, None)


@dataclass
class _Report:
    budgets: dict[str, Decimal]


class _Account:
    """증거금 계좌 흉내(`MarginAware`) — 총액 = 현금 + 포지션 증거금."""

    def __init__(self, cash: str, margin: str = "0") -> None:
        self.cash, self.margin = Decimal(cash), Decimal(margin)

    async def get_balance(self) -> Any:
        return SimpleNamespace(cash=self.cash)

    async def account_margin(self) -> Decimal:
        return self.margin


class _Store:
    """판 저장소 흉내 — 열린 판 줄(`key · market · symbol · margin`)."""

    def __init__(self, rows: list[dict[str, Any]]) -> None:
        self.rows = rows

    async def open_runs(self, *, live: bool) -> list[dict[str, Any]]:
        assert live
        return list(self.rows)


def _leg(name: str, *symbols: str) -> FundLeg:
    return FundLeg(
        playbook=name,
        attribution=f"{name}@0",
        symbols=symbols,
        leverage=Decimal(4),
        exposure=Decimal(4),
        timeframe="4h",
        slots=6,
    )


def _row(key: str, symbol: str, margin: str, market: str = "GATE") -> dict[str, Any]:
    return {"key": key, "market": market, "symbol": symbol, "margin": margin}


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """멤버 A · X · Y(보유 중) 가 도는 펀드 — 저장 예산은 옛 자본(1,050) 때의 몫 350 씩이다.

    지금 계좌 · 펀드 총자본은 760(손실 뒤). 새 목록은 X 를 빼고 B 를 넣는다.
    """
    sessions: dict[str, _Live] = {
        "hA": _Live(_Session()),
        "hX": _Live(_Session()),
        "hY": _Live(_Session(_Ledger([_Rec(Outcome.OPEN)]))),
    }
    store = _Store(
        [_row("hA", "A_USDT", "350"), _row("hX", "X_USDT", "350"), _row("hY", "Y_USDT", "350")]
    )
    account = _Account("700", "60")
    snap: dict[str, tuple[str, ...]] = {"tri": ("A_USDT", "B_USDT"), "macd": ("B_USDT",)}
    seen: list[dict[str, Any]] = []
    events: list[tuple[str, str, dict[str, Any]]] = []

    async def fake_legs(profile: str, quarter: date) -> dict[str, tuple[str, ...]] | None:
        del profile
        return snap if quarter == date(2026, 10, 1) else None

    async def thin_live_start(
        payload: dict[str, Any],
        *,
        reviving: bool = False,
        inherit: Any = (),
        keep_managing: bool = False,
        fund_room: wf.FundRoom | None = None,
    ) -> dict[str, Any]:
        """`_live_start` 의 얇은 대역 — 거래소 · 러너만 뺀다. 예산 문은 진짜(`wf._start_room`)."""
        del inherit, keep_managing
        symbol, market = str(payload["symbol"]), Market(str(payload["market"]))
        margin = Decimal(str(payload["margin"]))
        seen.append({"symbol": symbol, "margin": margin, "fund_room": fund_room})
        if not reviving:
            await wf._start_room(account, margin, symbol, market, fund_room)
        handle = f"h{symbol[0]}new"
        sessions[handle] = _Live(_Session())
        store.rows.append(_row(handle, symbol, str(margin), market.value))
        return {"session_id": handle}

    async def fake_drop(handle: str) -> None:
        sessions.pop(handle, None)
        store.rows[:] = [r for r in store.rows if r["key"] != handle]

    async def fake_tick(fund: Any) -> _Report:
        return _Report({s: Decimal(100) for s in fund.coordinator.engine.basket.symbols})

    async def no_delist(now: datetime, cfg: RotationConfig) -> frozenset[str]:
        del now, cfg
        return frozenset()

    monkeypatch.setattr(wf, "_store", store)
    monkeypatch.setattr(rb, "SESSIONS", sessions)
    monkeypatch.setattr(rb, "_universe_legs", fake_legs)
    monkeypatch.setattr(rb, "_live_start", thin_live_start)
    monkeypatch.setattr(rb, "_drop_one", fake_drop)
    monkeypatch.setattr(rb, "_tick", fake_tick)
    monkeypatch.setattr(rb, "_reattach_gate", lambda fund: None)
    monkeypatch.setattr(rb, "_save_fund", lambda fund: None)
    monkeypatch.setattr(rb, "_rss_mb", lambda: 100.0)
    monkeypatch.setattr(rb, "_delisting_now", no_delist)
    monkeypatch.setattr(
        rb, "member_playbook", lambda legs, sym: "+".join(rb._legs_of_symbol(legs, sym))
    )
    monkeypatch.setattr(rb, "member_leverage", lambda legs, sym: Decimal(4))
    monkeypatch.setattr(
        rb._events, "warning", lambda name, **kw: events.append(("warning", name, kw["payload"]))
    )
    monkeypatch.setattr(
        rb._events, "error", lambda name, **kw: events.append(("error", name, kw["payload"]))
    )
    rb._ROTATION_FAILS.clear()
    rb._DELIST_CLOSED.clear()
    basket = Basket(as_members([(s, Decimal(1)) for s in ("A_USDT", "X_USDT", "Y_USDT")]))
    fund = rb.Fund(
        fund_id="f1",
        label="t",
        coordinator=_Coord(_Engine(basket)),  # type: ignore[arg-type]
        handles={"A_USDT": "hA", "X_USDT": "hX", "Y_USDT": "hY"},
        leverage=Decimal(4),
        playbook="bundle",
        slots=6,
        legs=(_leg("tri", "A_USDT", "X_USDT"), _leg("macd", "Y_USDT")),
        universe="c0",
        universe_quarter="2026-07-01",
    )
    return {
        "fund": fund,
        "sessions": sessions,
        "store": store,
        "account": account,
        "snap": snap,
        "seen": seen,
        "events": events,
    }


def _step(world: dict[str, Any], now: datetime = NOW) -> dict[str, Any]:
    return asyncio.run(rb._universe_step(world["fund"], now, CFG))


def _names(world: dict[str, Any], level: str) -> list[str]:
    return [name for lv, name, _ in world["events"] if lv == level]


def test_the_per_run_gate_refuses_these_numbers(world: dict[str, Any]) -> None:
    """결함의 꼴 — 옛 문은 멤버 판의 낡은 저장 예산을 더해 "넘는다" 고 한다(고치기 전 동작)."""
    # X 를 내린 뒤: A 350 + Y 350 = 700 · 새 몫 253.33 → 953.33 > 계좌 760
    world["store"].rows[:] = [r for r in world["store"].rows if r["symbol"] != "X_USDT"]
    with pytest.raises(HTTPException) as got:
        asyncio.run(wf._budget_room(world["account"], Decimal("253.33"), "B_USDT", Market.GATE))
    assert got.value.status_code == 400 and "넘는다" in str(got.value.detail)


def test_rotation_spawns_a_new_member_after_losses(world: dict[str, Any]) -> None:
    """손실 뒤(저장 예산 합 > 지금 계좌)에도 교체가 새 멤버를 띄운다 — 펀드 단위로 잰다."""
    out = _step(world)
    fund = world["fund"]
    assert out["done"] == ["drop:X_USDT", "spawn:B_USDT"] and out["left"] == 0
    assert fund.handles["B_USDT"] == "hBnew"
    assert fund.entry_legs["B_USDT"] == ("macd", "tri")
    assert _names(world, "warning") == [] and _names(world, "error") == []
    # 문에 넘어간 펀드 쪽 사실: 총자본 = 틱 뒤 잔고 · 멤버 = 바구니(지금 띄우는 종목 포함)
    room = world["seen"][0]["fund_room"]
    assert room == wf.FundRoom(Decimal(760), frozenset({"A_USDT", "B_USDT", "Y_USDT"}))
    # 판 저장소에 적는 값(몫)은 그대로다 — 문만 바뀌었다
    assert world["seen"][0]["margin"] == Decimal("100")  # min(예산 100, 몫 253.33)


def test_rotation_respawns_a_flat_member_it_just_dropped(world: dict[str, Any]) -> None:
    """실계좌 꼴 — 평평해진 종목을 내리고 새 세트로 다시 띄운다. 내린 채로 남지 않는다."""
    world["snap"].update({"tri": ("A_USDT",), "macd": ("A_USDT",)})  # A 의 세트가 바뀜 · X 는 빠짐
    # 남는 멤버(Y · 보유 중)의 저장 예산이 옛 자본 때 값이다 — 판 단위로 재면 700 + 100 > 760
    next(r for r in world["store"].rows if r["symbol"] == "Y_USDT")["margin"] = "700"
    out = _step(world)
    fund = world["fund"]
    assert "drop:A_USDT" in out["done"] and "respawn:A_USDT" in out["done"]
    assert fund.handles["A_USDT"] == "hAnew"  # 판이 있다
    assert fund.entry_legs["A_USDT"] == ("macd", "tri")
    assert world["sessions"]["hAnew"].session.entry_legs == frozenset({"macd", "tri"})
    assert _names(world, "warning") == []


def test_a_run_outside_the_fund_still_blocks_and_escalates_once(world: dict[str, Any]) -> None:
    """진짜로 모자라면(펀드 밖 판이 같은 계좌를 잡음) 막고, 세 번 연달아 못 띄우면 오류로 한 번."""
    world["store"].rows.append(_row("solo", "Z_USDT", "100"))  # 펀드 밖 판 — 760 + 100 > 760 x 1.02
    for _ in range(4):
        _step(world)
    assert "B_USDT" not in world["fund"].handles
    assert _names(world, "warning").count("fund_rotation_member_failed") == 4
    assert _names(world, "error") == ["fund_rotation_member_stuck"]  # 세 번째에 한 번만
    stuck = next(p for _, name, p in world["events"] if name == "fund_rotation_member_stuck")
    assert stuck["symbol"] == "B_USDT" and stuck["fails"] == rb.ROTATION_STUCK_AFTER
    assert "펀드 밖" in stuck["error"]
    # 풀리면(펀드 밖 판이 닫힘) 뜨고 횟수를 잊는다
    world["store"].rows[:] = [r for r in world["store"].rows if r["key"] != "solo"]
    out = _step(world)
    assert out["done"] == ["spawn:B_USDT"] and ("f1", "B_USDT") not in rb._ROTATION_FAILS


def test_fund_gate_tolerates_fee_drift_but_not_a_real_gap(monkeypatch: pytest.MonkeyPatch) -> None:
    """총자본은 틱이 맞춘 값이라 계좌와 몇 푼 어긋난다 — 러너 검사와 같은 허용치(2%) 안은 지난다."""
    monkeypatch.setattr(wf, "_store", _Store([_row("m1", "A_USDT", "999")]))  # 멤버 판 — 안 센다
    room = wf.FundRoom(Decimal(760), frozenset({"A_USDT", "B_USDT"}))
    asyncio.run(wf._fund_room(_Account("759.30"), room, "B_USDT", Market.GATE))  # 수수료 0.70
    asyncio.run(wf._fund_room(_Account("745.00"), room, "B_USDT", Market.GATE))  # 1.97%
    with pytest.raises(HTTPException) as got:
        asyncio.run(wf._fund_room(_Account("740.00"), room, "B_USDT", Market.GATE))  # 2.6%
    assert got.value.status_code == 400 and "20.00" in str(got.value.detail)


def test_fund_gate_counts_only_other_runs_on_the_same_exchange(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rows = [
        _row("m1", "A_USDT", "500"),  # 멤버
        _row("o1", "Z_USDT", "40"),  # 펀드 밖 · 같은 거래소
        _row("o2", "Q_USDT", "999", "BINANCE"),  # 다른 거래소
    ]
    monkeypatch.setattr(wf, "_store", _Store(rows))
    account = _Account("800")
    facts = asyncio.run(wf.budget_facts(account, Market.GATE, without={"A_USDT"}))
    assert facts == (Decimal(800), Decimal(40))
    assert asyncio.run(wf.budget_facts(account, Market.GATE)) == (Decimal(800), Decimal(540))


def test_fund_gate_does_not_block_when_the_account_is_unreadable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class _Broken(_Account):
        async def get_balance(self) -> Any:
            raise RuntimeError("조회 실패")

    monkeypatch.setattr(wf, "_store", _Store([_row("o1", "Z_USDT", "9999")]))
    room = wf.FundRoom(Decimal(760), frozenset({"B_USDT"}))
    asyncio.run(wf._fund_room(_Broken("0"), room, "B_USDT", Market.GATE))  # 안 막는다


def test_a_standalone_run_keeps_the_per_run_gate(monkeypatch: pytest.MonkeyPatch) -> None:
    """펀드 사실을 안 넘기면 지금까지의 판 단위 문 그대로다(한 푼도 허용치 없음)."""
    monkeypatch.setattr(wf, "_store", _Store([_row("o1", "Z_USDT", "700")]))
    account = _Account("760")
    asyncio.run(wf._start_room(account, Decimal("60"), "B_USDT", Market.GATE, None))
    with pytest.raises(HTTPException):
        asyncio.run(wf._start_room(account, Decimal("60.02"), "B_USDT", Market.GATE, None))


def test_live_start_calls_the_same_gate() -> None:
    """진짜 `_live_start` 가 위 대역과 같은 문을 같은 인자로 부른다(대역이 갈라지지 않게 못 박음)."""
    source = inspect.getsource(wf._live_start)
    assert "await _start_room(orders, margin, symbol, market, fund_room)" in source
    assert "_budget_room(" not in source
    assert "fund_room" in inspect.signature(wf._live_start).parameters
    spawn = inspect.getsource(rb._spawn_session)
    assert '{"fund_room": fund_room}' in spawn and "**room" in spawn
