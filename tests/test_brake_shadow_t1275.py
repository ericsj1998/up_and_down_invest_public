"""T1275 C — 그림자 브레이크(조정자 브레이크 장부의 곱셈 그림자) · 저장 · 되살리기 · 동결 (합성 값).

🔴 못 박는 것:
  - 식: 줄여 든 매매가 닫힌 틱에 m ← m x (C + Σ d(1/k - 1)) ÷ C · 그림자 지수 = m x 원장
    지수 · 그림자 고점 = 그 최댓값 · 그림자 낙폭 = 1 - m x 지수 ÷ 고점. 닫힘 하나면 측정한
    엔진의 (C - d + d/k) ÷ C 와 같다.
  - `both` 면 모든 다리가 보는 `brake_drawdown` 이 그림자 낙폭 · `log` 면 실제 낙폭 그대로.
  - 🔴 동결: 선언이 없으면(그림자 꼴 None) 줄인 매매가 있어도 `brake_drawdown` 이 틱마다
    한 글자도 같고 펀드 기억에 칸이 안 생긴다.
  - 저장 왕복 · 펀드 파일에 없으면 m = 1 · 지금 고점으로 다시 엶(지난 매매를 다시 세지 않음) ·
    손익이 고쳐지면 차이만 · 못 믿는 원장은 미룸 · 떼어진 판은 다음 틱이 흡수 · 브레이크를
    다시 열면 그림자도 다시 엶.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any, cast

import pytest

from updown.analysis.playbook.types import OpenRiskCap
from updown.decision.allocation import Basket, as_members
from updown.decision.portfolio_rules import shadow_drawdown, shadow_mult
from updown.orchestration.rebalancer.coordinator import Coordinator
from updown.orchestration.rebalancer.engine import RebalanceEngine
from updown.orchestration.rebalancer.legs import FundLeg
from updown.orchestration.rebalancer.live_adapter import SessionBridge
from updown.orchestration.rebalancer.memory import BrakeShadow, FundMemory
from updown.orchestration.rebalancer.wiring import wire_legs
from updown.orchestration.walkforward.ledger import (
    Actor,
    Ledger,
    Outcome,
    TradeRecord,
    member_pnl,
)
from updown.portfolio.performance import TwrLedger

AT = datetime(2026, 3, 2, 10, 0, tzinfo=UTC)
LEG = "leg_a@0.1.0"


# ── 식 ──────────────────────────────────────────────────────────────────


class TestRules:
    def test_one_close_is_the_engine_formula(self) -> None:
        # 실제 잔고 C = 950(d = -50 이 닫힌 뒤) · k = 0.5 → (C - d + d / k) ÷ C = 900 ÷ 950
        d, k, c = Decimal(-50), Decimal("0.5"), Decimal(950)
        got = shadow_mult(Decimal(1), c, d * (1 / k - 1))
        assert got == (c - d + d / k) / c

    def test_k_one_changes_nothing_and_zero_core_keeps_m(self) -> None:
        assert shadow_mult(Decimal("1.2"), Decimal(900), Decimal(0)) == Decimal("1.2")
        assert shadow_mult(Decimal("1.2"), Decimal(0), Decimal(-5)) == Decimal("1.2")

    def test_floor_is_zero(self) -> None:
        assert shadow_mult(Decimal(1), Decimal(100), Decimal(-150)) == 0

    def test_drawdown(self) -> None:
        assert shadow_drawdown(Decimal("0.9"), Decimal(1), Decimal(1)) == Decimal("0.1")
        assert shadow_drawdown(Decimal(2), Decimal(1), Decimal(1)) == 0
        assert shadow_drawdown(Decimal(1), Decimal(1), Decimal(0)) == 0

    def test_batch_against_one_by_one(self) -> None:
        """한 틱에 둘이 닫히면 한 번에 곱한다(결정 C-2) — 차례 곱과의 차는 둘째 차수."""
        c0 = Decimal(1000)
        d1, k1, d2, k2 = Decimal(-40), Decimal("0.5"), Decimal(-30), Decimal("0.25")
        c1, c2 = c0 + d1, c0 + d1 + d2
        seq = shadow_mult(shadow_mult(Decimal(1), c1, d1 * (1 / k1 - 1)), c2, d2 * (1 / k2 - 1))
        batch = shadow_mult(Decimal(1), c2, d1 * (1 / k1 - 1) + d2 * (1 / k2 - 1))
        # 차 = e1 x (d2 + e2) ÷ (C1 x C2) — 앞 덧 몫이 뒤 닫힘의 잔고 변화와 곱해지는 둘째 차수
        e1, e2 = d1 * (1 / k1 - 1), d2 * (1 / k2 - 1)
        assert abs((seq - batch) - e1 * (d2 + e2) / (c1 * c2)) < Decimal("1e-20")


# ── 조정자 ──────────────────────────────────────────────────────────────


@dataclass
class Port:
    """세션 하나인 척 — 누적 실현과 닫힌 줄인 매매의 덧 몫을 준다."""

    symbol: str
    real: Decimal = Decimal(0)
    extras: dict[str, Decimal | None] = field(default_factory=dict[str, "Decimal | None"])
    trusted: bool = True

    def realized(self) -> Decimal:
        return self.real

    def set_budget(self, budget: Decimal) -> None:
        _ = budget

    def shadow_extras_of(self, excluded: frozenset[str]) -> list[tuple[str, Decimal | None]] | None:
        _ = excluded
        return list(self.extras.items()) if self.trusted else None

    def close(self, trade: str, pnl: str, k: str | None = None) -> None:
        self.real += Decimal(pnl)
        if k is not None:
            self.extras[trade] = Decimal(pnl) * (1 / Decimal(k) - 1)


def fund(mode: str | None, *symbols: str) -> tuple[Coordinator, dict[str, Port]]:
    ports = {sym: Port(sym) for sym in symbols or ("A",)}
    basket = Basket(as_members([(sym, Decimal(1)) for sym in ports]), version="v1")
    engine = RebalanceEngine(basket=basket, ledger=TwrLedger(equity=Decimal(1000)), slots=6)
    coordinator = Coordinator(engine=engine, ports=cast("Any", dict(ports)))
    coordinator.isolate(frozenset())
    coordinator.memory.shadow_mode = mode
    coordinator.tick()  # 첫 틱 — 정산 mark 를 잡는다(그림자를 연다)
    return coordinator, ports


class TestCoordinator:
    def test_a_reduced_loss_deepens_the_brake(self) -> None:
        co, ports = fund("both")
        ports["A"].close("t1", "-50", "0.5")
        co.tick()
        shadow = co.memory.brake_shadow
        assert shadow is not None and shadow.mult == Decimal(900) / Decimal(950)
        assert co.brake_drawdown() == Decimal(1) - shadow.mult * Decimal("0.95")
        assert co.core is not None and co.core.drawdown_pct == Decimal(5)

    def test_log_keeps_the_actual_brake(self) -> None:
        co, ports = fund("log")
        ports["A"].close("t1", "-50", "0.5")
        co.tick()
        assert co.brake_drawdown() == Decimal("0.05")
        view = co.brake_shadow_view()
        assert view is not None and Decimal(view["dd_shadow"]) > Decimal(view["dd_act"])

    def test_a_winner_raises_the_shadow_peak(self) -> None:
        co, ports = fund("both")
        ports["A"].close("t1", "100", "0.5")
        co.tick()
        shadow = co.memory.brake_shadow
        assert shadow is not None
        assert shadow.peak == shadow.mult * Decimal("1.1") == Decimal("1.2")
        ports["A"].close("t2", "-60")  # 줄이지 않은 매매 — 그림자도 같은 비율로 따라간다
        co.tick()
        assert co.brake_drawdown() == shadow_drawdown(shadow.mult, Decimal("1.04"), Decimal("1.2"))

    def test_revised_pnl_adds_only_the_difference(self) -> None:
        co, ports = fund("both")
        ports["A"].close("t1", "-50", "0.5")
        co.tick()
        first = cast("BrakeShadow", co.memory.brake_shadow).mult
        ports["A"].extras["t1"] = Decimal(-52)  # 수수료가 고쳐졌다(덧 몫 -50 → -52)
        ports["A"].real -= Decimal(2)
        co.tick()
        assert cast("BrakeShadow", co.memory.brake_shadow).mult == first * (
            Decimal(948) - Decimal(2)
        ) / Decimal(948)

    def test_untrusted_ledger_is_deferred(self) -> None:
        co, ports = fund("both")
        ports["A"].close("t1", "-50", "0.5")
        ports["A"].trusted = False
        co.tick()
        assert cast("BrakeShadow", co.memory.brake_shadow).mult == 1
        ports["A"].trusted = True
        co.tick()
        assert cast("BrakeShadow", co.memory.brake_shadow).mult == Decimal(900) / Decimal(950)

    def test_released_board_is_absorbed_next_tick(self) -> None:
        co, ports = fund("both", "A", "B")
        ports["B"].close("t1", "-50", "0.5")
        co.release("B")
        assert cast("BrakeShadow", co.memory.brake_shadow).pending == Decimal(-50)
        co.tick()
        shadow = cast("BrakeShadow", co.memory.brake_shadow)
        assert shadow.pending == 0 and shadow.mult == Decimal(900) / Decimal(950)

    def test_round_trip_and_missing_file(self) -> None:
        co, ports = fund("both")
        ports["A"].close("t1", "-50", "0.5")
        co.tick()
        saved = co.memory.to_dict()
        assert set(saved) == {"brake_shadow"}
        back = FundMemory.from_dict(saved)
        assert back.brake_shadow == co.memory.brake_shadow
        # 펀드 파일에 그림자가 없다(옛 파일 · 처음 켬) — m = 1 · 지금 고점 · 지난 매매는 다시 안 셈
        co.memory.brake_shadow = None
        co.tick()
        opened = cast("BrakeShadow", co.memory.brake_shadow)
        assert opened.mult == 1 and opened.applied == {"t1": Decimal(-50)}
        assert co.core is not None and opened.peak == co.core.twr_peak
        assert co.brake_drawdown() == co.core.drawdown_pct / Decimal(100)

    def test_reset_brake_reopens_the_shadow(self) -> None:
        co, ports = fund("both")
        ports["A"].close("t1", "-50", "0.5")
        co.tick()
        co.reset_brake("p#2")
        shadow = cast("BrakeShadow", co.memory.brake_shadow)
        assert shadow.mult == 1 and shadow.peak == 1 and co.brake_drawdown() == 0


class TestFreeze:
    @pytest.mark.parametrize("mode", [None, "log"])
    def test_the_brake_is_byte_identical_without_both(self, mode: str | None) -> None:
        plain, plain_ports = fund(None)
        plain_ports["A"].extras = {}  # 줄인 매매를 모르는 펀드
        shadowed, ports = fund(mode)
        steps = [
            ("t1", "-50", "0.5"),
            ("t2", "120", None),
            ("t3", "-80", "0.25"),
            ("t4", "35", "0.6"),
        ]
        for trade, pnl, k in steps:
            plain_ports["A"].close(trade, pnl)
            ports["A"].close(trade, pnl, k)
            plain.tick()
            shadowed.tick()
            assert str(shadowed.brake_drawdown()) == str(plain.brake_drawdown())
        assert plain.memory.to_dict() == {}
        assert ("brake_shadow" in shadowed.memory.to_dict()) is (mode == "log")


# ── 세션 다리 ───────────────────────────────────────────────────────────


def _closed(trade: str, k: str | None, **kw: Any) -> TradeRecord:
    record = TradeRecord(
        trade_id=trade,
        playbook=kw.pop("playbook", LEG),
        actor=kw.pop("actor", Actor.SYSTEM),
        placed_at=AT,
        opened_at=AT,
        entry=Decimal(100),
        planned_stop=Decimal(95),
        outcome=Outcome.OPEN,
        leverage=Decimal(2),
        cost_pct=Decimal("0.001"),
        margin_used=kw.pop("margin_used", Decimal(200)),
        risk_cap_k=None if k is None else Decimal(k),
    )
    if kw.pop("open", False):
        return record
    return record.closed(at=AT, price=Decimal(kw.pop("price", "97")), outcome=Outcome.STOP_LOSS)


class _Session:
    def __init__(self, records: list[TradeRecord], *, trusted: bool = True) -> None:
        self.ledger = Ledger(seed_cash=Decimal(1000))
        self.ledger.records = records
        self.reconciled = trusted
        self.accounting_ok = True


class TestBridge:
    def test_extras_of_closed_reduced_trades(self) -> None:
        records = [
            _closed("a", "0.25"),
            _closed("b", None),  # 안 줄인 매매
            _closed("c", "0.5", open=True),  # 아직 열림
            _closed("d", "0.5", playbook="iso@1"),  # 브레이크에서 뺀 다리
            _closed("e", "0.5", margin_used=None),  # 값을 모름
            _closed("f", "0.5", actor=Actor.ADOPTED),
        ]
        bridge = SessionBridge(session=cast("Any", _Session(records)))
        got = bridge.shadow_extras_of(frozenset({"iso@1"}))
        assert got == [("a", member_pnl(records[0]) * 3), ("e", None)]

    def test_untrusted_ledger_is_none(self) -> None:
        bridge = SessionBridge(session=cast("Any", _Session([_closed("a", "0.5")], trusted=False)))
        assert bridge.shadow_extras_of(frozenset()) is None


# ── 배선 ────────────────────────────────────────────────────────────────


def _leg(attr: str, mode: str | None) -> FundLeg:
    return FundLeg(
        playbook=attr.split("@")[0],
        attribution=attr,
        symbols=(),
        leverage=Decimal(6),
        exposure=Decimal(4),
        timeframe="1h",
        slots=4,
        open_risk=OpenRiskCap(Decimal(9), mode),
    )


class TestWiring:
    def test_wiring_sets_the_mode(self) -> None:
        memory = FundMemory()
        wire_legs({}, [_leg(LEG, "both")], lambda: Decimal(0), memory, lambda: Decimal(1))
        assert memory.shadow_mode == "both"
        wire_legs({}, [_leg(LEG, None)], lambda: Decimal(0), memory, lambda: Decimal(1))
        assert memory.shadow_mode is None

    def test_needs_memory_and_one_mode(self) -> None:
        with pytest.raises(ValueError, match="그림자"):
            wire_legs({}, [_leg(LEG, "both")], lambda: Decimal(0), None, lambda: Decimal(1))
        with pytest.raises(ValueError, match="그림자"):
            wire_legs(
                {},
                [_leg(LEG, "both"), _leg("leg_b@1", "log")],
                lambda: Decimal(0),
                FundMemory(),
                lambda: Decimal(1),
            )
