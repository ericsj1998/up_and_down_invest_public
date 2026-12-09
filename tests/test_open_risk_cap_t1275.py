"""T1275 — 열린 위험 합 상한(펀드 문 · 청산선 문 뒤) · 선언 · 기록 칸 (합성 값만).

🔴 못 박는 것:
  - 판정 식: 새 진입 위험 = 크기 ÷ 자리 x 실제 손절 % · 열린 합 = Σ 노출 ÷ 자리 x 손절 % x (진입 때
    예산 x 자리 ÷ 지금 총자본) · k = (상한 - 열린 합) ÷ 위험 을 0 ~ 1 로 · 0 이하 = 안 듦 ·
    하한 없음. 부동소수 기준 식과 씨앗 여럿으로 맞댄다.
  - 문 차례: 위험 합 상한(T1004) → 청산선 문(줄이기 전 크기) → 열린 위험 합. 실제 손절을 모르면 ·
    열린 매매 재료를 못 주는 포트면 보류. 선언이 없으면 예전 답과 같다.
  - 세션: 선언한 다리에만 β 상한으로 당긴 손절을 넘기고 · 줄인 비를 기록 `risk_cap_k` 에 적는다 ·
    선언이 없으면 진입 · 깔때기 그대로.
  - 기록 칸: 닫아도 · 갈아 끼워도 · 저장 덩어리를 오가도 남는다 · 비면 저장 덩어리 꼴 그대로.
"""

from __future__ import annotations

import dataclasses
import random
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

import pytest

from updown.analysis.playbook import select
from updown.analysis.playbook.select import PlaybookConfigError
from updown.analysis.playbook.types import ClusterRiskCap, EntryRiskGuard, OpenRiskCap
from updown.decision.portfolio_rules import (
    Grant,
    OpenRisk,
    open_risk_room,
    open_risk_sum,
)
from updown.decision.sizing import capped_stop
from updown.orchestration.rebalancer.gate import LegGate, SlotGate
from updown.orchestration.rebalancer.legs import FundLeg, leg_gate
from updown.orchestration.rebalancer.live_adapter import SessionBridge
from updown.orchestration.walkforward.ledger import Actor, Ledger, Outcome, TradeRecord
from updown.orchestration.walkforward.store import add_from_json, add_to_json

AT = datetime(2026, 3, 2, 10, 0, tzinfo=UTC)
LEG = "leg_a@0.1.0"
CAP = OpenRiskCap(cap_pct=Decimal(9))


def row(trade: str, exposure: str, stop: str | None, budget: str | None = None) -> OpenRisk:
    return OpenRisk(
        trade_id=trade,
        exposure=Decimal(exposure),
        stop_pct=None if stop is None else Decimal(stop),
        budget=None if budget is None else Decimal(budget),
    )


class Port:
    """세션 하나인 척 — 열린 매매 위험 재료를 준다(None = 못 줌)."""

    def __init__(self, rows: list[OpenRisk] | None, risks: list[Any] | None = None) -> None:
        self._rows = rows
        self._risks = risks

    def open_count(self) -> int:
        return 0

    def exits(self) -> list[tuple[datetime, bool]]:
        return []

    def open_exposure(self) -> Decimal:
        return Decimal(0)

    def entry_risks(self) -> list[Any] | None:
        return self._risks

    def open_risks(self) -> list[OpenRisk] | None:
        return self._rows


class NoRiskPort:
    """열린 매매 재료를 못 주는 옛 포트."""

    def open_count(self) -> int:
        return 0

    def exits(self) -> list[tuple[datetime, bool]]:
        return []

    def open_exposure(self) -> Decimal:
        return Decimal(0)


def gate(rows: list[OpenRisk] | None, capital: str = "600", **kw: Any) -> SlotGate:
    return SlotGate(
        ports={"A": Port(rows, kw.pop("risks", None))},
        slots=kw.pop("slots", 4),
        open_risk=kw.pop("open_risk", CAP),
        capital=lambda: Decimal(capital),
        **kw,
    )


# ── 판정 식 ─────────────────────────────────────────────────────────────


class TestRules:
    def test_zero_risk_keeps_the_size(self) -> None:
        got = open_risk_room(Decimal(3), Decimal(0), 4, open_sum=Decimal(50), cap_pct=Decimal(9))
        assert got is not None and got.k == 1 and got.size == 3

    def test_full_sum_leaves_nothing(self) -> None:
        got = open_risk_room(Decimal(3), Decimal(2), 4, open_sum=Decimal(9), cap_pct=Decimal(9))
        assert got is not None and got.k == 0 and got.size == 0
        over = open_risk_room(Decimal(3), Decimal(2), 4, open_sum=Decimal(11), cap_pct=Decimal(9))
        assert over is not None and over.k == 0

    def test_exactly_at_the_cap_is_untouched(self) -> None:
        # 위험 = 4 ÷ 4 x 2 = 2 · 열린 합 7 → 합 9 = 상한 → 그대로
        got = open_risk_room(Decimal(4), Decimal(2), 4, open_sum=Decimal(7), cap_pct=Decimal(9))
        assert got is not None and got.risk == 2 and got.k == 1 and got.size == 4

    def test_shrinks_to_the_room_left(self) -> None:
        got = open_risk_room(Decimal(4), Decimal(2), 4, open_sum=Decimal(8), cap_pct=Decimal(9))
        assert got is not None and got.k == Decimal("0.5") and got.size == 2

    def test_no_slots_is_unknown(self) -> None:
        assert (
            open_risk_room(Decimal(4), Decimal(2), 0, open_sum=Decimal(0), cap_pct=CAP.cap_pct)
            is None
        )

    def test_sum_scales_by_budget_then_and_capital_now(self) -> None:
        # 노출 2 ÷ 자리 4 x 손절 3 = 1.5 · 진입 때 예산 200 x 4 ÷ 지금 1000 = 0.8 → 1.2
        got = open_risk_sum([row("t1", "2", "3", "200")], 4, Decimal(1000))
        assert got is not None and got.total == Decimal("1.2") and got.unscaled == 0

    def test_unknown_budget_or_capital_counts_as_ratio_one(self) -> None:
        got = open_risk_sum([row("t1", "2", "3"), row("t2", "2", "3", "200")], 4, None)
        assert got is not None and got.total == Decimal(3) and got.unscaled == 2

    def test_unknown_stop_is_unknown(self) -> None:
        assert open_risk_sum([row("t1", "2", None, "200")], 4, Decimal(1000)) is None

    @pytest.mark.parametrize("seed", range(12))
    def test_matches_the_float_reference(self, seed: int) -> None:
        """기준 식(부동소수): 위험 = g ÷ N x s · 열린 합 = Σ e ÷ N x s x E_in ÷ E ·
        k = clamp((S - O) ÷ 위험)."""
        rng = random.Random(seed)
        slots = rng.choice((3, 4, 5, 6))
        capital = rng.uniform(300, 3000)
        cap = rng.uniform(4, 16)
        opens: list[tuple[float, float, float]] = []
        for _ in range(rng.randint(0, 6)):
            e_in = capital * rng.uniform(0.6, 1.4)
            opens.append((rng.uniform(0.5, 6), rng.uniform(0.5, 8), e_in))
        size, stop = rng.uniform(0.5, 8), rng.uniform(0.3, 9)
        o_ref = sum(e / slots * s * e_in / capital for e, s, e_in in opens)
        r_ref = size / slots * stop
        k_ref = 1.0 if r_ref <= 0 else max(0.0, min(1.0, (cap - o_ref) / r_ref))
        rows = [
            OpenRisk(
                trade_id=str(n),
                exposure=Decimal(str(e)),
                stop_pct=Decimal(str(s)),
                budget=Decimal(str(e_in / slots)),
            )
            for n, (e, s, e_in) in enumerate(opens)
        ]
        summed = open_risk_sum(rows, slots, Decimal(str(capital)))
        assert summed is not None
        got = open_risk_room(
            Decimal(str(size)),
            Decimal(str(stop)),
            slots,
            open_sum=summed.total,
            cap_pct=Decimal(str(cap)),
        )
        assert got is not None
        assert float(summed.total) == pytest.approx(o_ref, rel=1e-9, abs=1e-12)
        assert float(got.k) == pytest.approx(k_ref, rel=1e-9, abs=1e-12)


# ── 문 ──────────────────────────────────────────────────────────────────


def _skip_t1_at_at(at: datetime) -> frozenset[str]:
    """같은 시각 다른 규칙이 t1 을 닫는다고 치는 함수(그 시각만)."""
    return frozenset({"t1"}) if at == AT else frozenset[str]()


class TestGate:
    def test_room_left_shrinks_and_reports_k(self) -> None:
        # 열린 합: 노출 4 ÷ 4 x 손절 7 x (150 x 4 ÷ 600 = 1) = 7 → 남은 몫 2 ·
        # 새 위험 4 ÷ 4 x 4 = 4 → k 0.5
        given = gate([row("t1", "4", "7", "150")]).grant(
            AT, Decimal(4), stop_pct=Decimal(9), risk_stop_pct=Decimal(4)
        )
        assert given == Grant(Decimal(2), None, "open_risk", risk_k=Decimal("0.5"))

    def test_no_room_blocks(self) -> None:
        g = gate([row("t1", "4", "9", "150")])
        given = g.grant(AT, Decimal(4), stop_pct=Decimal(9), risk_stop_pct=Decimal(4))
        assert given.blocked == "open_risk" and given.size == 0
        assert g.open_risk_blocks == 1

    def test_under_the_cap_returns_the_same_grant(self) -> None:
        given = gate([]).grant(AT, Decimal(4), stop_pct=Decimal(9), risk_stop_pct=Decimal(4))
        assert given == Grant(Decimal(4))

    def test_uses_the_actual_stop_not_the_setup_stop(self) -> None:
        # 셋업 손절 12 로 재면 위험 12 > 9 → 줄인다 · 실제 손절 3 이면 위험 3 → 그대로
        given = gate([]).grant(AT, Decimal(4), stop_pct=Decimal(12), risk_stop_pct=Decimal(3))
        assert given == Grant(Decimal(4))

    def test_unknown_actual_stop_holds(self) -> None:
        g = gate([])
        assert g.grant(AT, Decimal(4), stop_pct=Decimal(9)).blocked == "risk_stop"
        assert g.open_risk_unknown == 1

    def test_unknown_port_or_stop_holds(self) -> None:
        g = SlotGate(
            ports={"A": NoRiskPort()}, slots=4, open_risk=CAP, capital=lambda: Decimal(600)
        )
        assert g.grant(AT, Decimal(4), risk_stop_pct=Decimal(1)).blocked == "open_risk_log"
        held = gate([row("t1", "1", None)]).grant(AT, Decimal(4), risk_stop_pct=Decimal(1))
        assert held.blocked == "open_risk_log"

    def test_same_time_exit_members_are_left_out(self) -> None:
        g = gate(
            [row("t1", "4", "9", "150"), row("t2", "1", "1", "150")],
            open_risk_skip=_skip_t1_at_at,
        )
        given = g.grant(AT, Decimal(4), stop_pct=Decimal(9), risk_stop_pct=Decimal(4))
        # t1 을 빼면 열린 합 0.25 → 남은 몫 8.75 ≥ 새 위험 4 → 그대로
        assert given == Grant(Decimal(4))

    def test_capital_is_read_each_time(self) -> None:
        now = {"v": Decimal(600)}
        g = SlotGate(
            ports={"A": Port([row("t1", "4", "7", "150")])},
            slots=4,
            open_risk=CAP,
            capital=lambda: now["v"],
        )
        first = g.grant(AT, Decimal(4), risk_stop_pct=Decimal(4))
        now["v"] = Decimal(1200)  # 잔고가 두 배 → 열린 합 3.5 → 남은 몫 5.5 ≥ 4
        second = g.grant(AT, Decimal(4), risk_stop_pct=Decimal(4))
        assert first.risk_k == Decimal("0.5") and second == Grant(Decimal(4))

    def test_order_cluster_then_guard_on_the_unshrunk_size_then_open_risk(self) -> None:
        # 위험 합 상한(T1004)이 먼저 4 → 3 으로 줄이고, 청산선 문은 3 으로 본다(통과) ·
        # 열린 위험 합은 그 3 에서 시작한다(위험 3 ÷ 4 x 4 = 3 · 남은 몫 2 → k 2/3).
        cluster = ClusterRiskCap(cap_pct=Decimal(3), min_n=1, window_minutes=30)
        g = gate(
            [row("t1", "4", "7", "150")],
            cluster_risk=cluster,
            risk_guard=EntryRiskGuard(maint_pct=Decimal("0.5")),
            risks=[],
        )
        given = g.grant(AT, Decimal(4), stop_pct=Decimal(4), risk_stop_pct=Decimal(4))
        assert given.shrunk == "cluster_risk+open_risk"
        assert given.risk_k == Decimal(2) / Decimal(3)
        assert given.size == Decimal(3) * (Decimal(2) / Decimal(3))

    def test_guard_blocks_before_the_shrink_can_save_it(self) -> None:
        # 크기 6 → 청산 거리 100 ÷ 6 - 0.5 = 16.1… 이하 손절 17 은 막힌다(줄였다면 지났을 크기라도)
        g = gate([row("t1", "4", "8", "150")], risk_guard=EntryRiskGuard(maint_pct=Decimal("0.5")))
        given = g.grant(AT, Decimal(6), stop_pct=Decimal(17), risk_stop_pct=Decimal(4))
        assert given.blocked == "risk_guard"

    def test_add_on_is_untouched(self) -> None:
        assert gate([row("t1", "4", "9", "150")]).grant_add(AT, Decimal(4)) == Grant(Decimal(4))

    def test_without_the_rule_nothing_changes(self) -> None:
        plain = SlotGate(ports={"A": Port([row("t1", "9", "9")])}, slots=4)
        assert plain.grant(AT, Decimal(4), stop_pct=Decimal(9)) == Grant(Decimal(4))
        assert plain.grant(AT, Decimal(4), risk_stop_pct=Decimal(9)) == Grant(Decimal(4))

    def test_needs_slots_and_capital(self) -> None:
        with pytest.raises(ValueError, match="open_risk"):
            SlotGate(ports={}, slots=4, open_risk=CAP)
        with pytest.raises(ValueError, match="open_risk"):
            SlotGate(ports={}, slots=0, open_risk=CAP, capital=lambda: Decimal(1))

    def test_stats_report_the_made_values(self) -> None:
        g = gate([row("t1", "4", "7", "150")])
        g.grant(AT, Decimal(4), risk_stop_pct=Decimal(4))
        g.grant(AT, Decimal(1), risk_stop_pct=Decimal(1))
        stats = g.open_risk_stats()
        assert stats["asked"] == 2 and stats["fits"] == 1 and stats["blocks"] == 0
        assert stats["k_q"] == ["0.5", "0.5", "0.5"]
        assert stats["open_q"] == ["7", "7", "7"]

    def test_leg_gate_passes_the_actual_stop_only_to_declared_legs(self) -> None:
        split = LegGate({LEG: gate([row("t1", "4", "7", "150")]), "b@1": SlotGate(ports={})})
        assert split.wants_risk_stop(LEG) and not split.wants_risk_stop("b@1")
        assert not split.wants_risk_stop("none@1")
        got = split.grant_stop_for(LEG, AT, Decimal(4), Decimal(9), risk_stop_pct=Decimal(4))
        assert got.risk_k == Decimal("0.5")
        assert split.grant_stop_for(LEG, AT, Decimal(4), None).blocked == "risk_stop"


# ── 선언 · 다리 ────────────────────────────────────────────────────────


class TestDeclaration:
    def test_parses(self) -> None:
        assert select.open_risk_cap({"cap_pct": "9"}, "x") == OpenRiskCap(Decimal(9))
        got = select.open_risk_cap({"cap_pct": 9, "shadow_brake": "log"}, "x")
        assert got == OpenRiskCap(Decimal(9), "log")

    @pytest.mark.parametrize(
        "raw",
        [
            {},
            {"shadow_brake": "both"},
            {"cap_pct": "0"},
            {"cap_pct": True},
            {"cap_pct": "9", "shadow_brake": "loss"},
            {"cap_pct": "9", "shadow_brake": True},
            {"cap_pct": "9", "extra": 1},
            "9",
        ],
    )
    def test_rejects_nonsense(self, raw: Any) -> None:
        with pytest.raises(PlaybookConfigError):
            select.open_risk_cap(raw, "x")

    def test_type_checks_values_built_without_the_parser(self) -> None:
        with pytest.raises(ValueError):
            OpenRiskCap(cast_any("9"))
        with pytest.raises(ValueError):
            OpenRiskCap(Decimal(9), "maybe")


def cast_any(value: object) -> Any:
    return value


def _leg(open_risk: OpenRiskCap | None) -> FundLeg:
    return FundLeg(
        playbook="leg_a",
        attribution=LEG,
        symbols=("A",),
        leverage=Decimal(6),
        exposure=Decimal(4),
        timeframe="1h",
        slots=4,
        open_risk=open_risk,
    )


class TestFundLeg:
    def test_saved_form_is_unchanged_without_the_rule(self) -> None:
        assert "open_risk_cap" not in _leg(None).to_dict()

    @pytest.mark.parametrize("mode", [None, "both", "log"])
    def test_round_trip(self, mode: str | None) -> None:
        leg = _leg(OpenRiskCap(Decimal("9.5"), mode))
        saved = leg.to_dict()
        assert ("shadow_brake" in saved["open_risk_cap"]) is (mode is not None)
        assert FundLeg.from_dict(saved) == leg

    def test_leg_gate_needs_capital(self) -> None:
        with pytest.raises(ValueError, match="open_risk"):
            leg_gate({}, [_leg(CAP)], lambda: Decimal(0))
        made = leg_gate({}, [_leg(CAP)], lambda: Decimal(0), capital=lambda: Decimal(1))
        assert made.legs[LEG].open_risk == CAP

    def test_wiring_needs_memory_for_the_shadow(self) -> None:
        from updown.orchestration.rebalancer.wiring import wire_legs

        with pytest.raises(ValueError, match="그림자"):
            wire_legs({}, [_leg(OpenRiskCap(Decimal(9), "both"))], lambda: Decimal(0))


# ── 세션 다리 · 기록 칸 ─────────────────────────────────────────────────


def _rec(trade: str, **kw: Any) -> TradeRecord:
    base: dict[str, Any] = {
        "trade_id": trade,
        "playbook": LEG,
        "actor": Actor.SYSTEM,
        "placed_at": AT,
        "opened_at": AT,
        "entry": Decimal(100),
        "planned_stop": Decimal(96),
        "outcome": Outcome.OPEN,
        "leverage": Decimal(3),
    }
    base.update(kw)
    return TradeRecord(**base)


class _Session:
    def __init__(self, records: list[TradeRecord]) -> None:
        self.ledger = Ledger(seed_cash=Decimal(1000))
        self.ledger.records = records


class TestBridge:
    def test_open_system_records_of_the_leg(self) -> None:
        records = [
            _rec("a", initial_stop=Decimal(95), add_exposure=Decimal(1), margin_used=Decimal(150)),
            _rec("b"),  # 처음 손절이 없는 옛 기록 → 계획 손절
            _rec("c", outcome=Outcome.PENDING),
            _rec("d", actor=Actor.ADOPTED),
            _rec("e", playbook="other@1"),
            _rec("f", outcome=Outcome.STOP_LOSS, closed_at=AT, exit_price=Decimal(96)),
        ]
        bridge = SessionBridge(session=_Session(records))  # type: ignore[arg-type]
        got = bridge.open_risks_of(LEG)
        assert got == [
            OpenRisk("a", Decimal(4), Decimal(5), Decimal(150)),
            OpenRisk("b", Decimal(3), Decimal(4), None),
        ]


class TestRecordField:
    def test_closing_and_replacing_keep_it(self) -> None:
        rec = _rec("a", risk_cap_k=Decimal("0.25"))
        done = rec.closed(at=AT, price=Decimal(96), outcome=Outcome.STOP_LOSS)
        assert done.risk_cap_k == Decimal("0.25")
        ledger = Ledger(seed_cash=Decimal(1000))
        ledger.add(rec)
        ledger.replace(dataclasses.replace(rec, risk_cap_k=None, note="x"))
        assert ledger.records[0].risk_cap_k == Decimal("0.25")

    def test_store_round_trip_and_freeze(self) -> None:
        assert add_to_json(_rec("a")) is None  # 비면 덩어리 꼴 그대로(NULL)
        blob = add_to_json(_rec("a", risk_cap_k=Decimal("0.4")))
        assert blob is not None and blob["risk_cap_k"] == "0.4"
        assert add_from_json(blob)["risk_cap_k"] == Decimal("0.4")
        added = _rec("b", add_at=AT, add_price=Decimal(110), add_frac=Decimal("0.5"))
        plain = add_to_json(added)
        assert plain is not None and "risk_cap_k" not in plain
        assert "risk_cap_k" not in add_from_json(plain)


# ── 세션 → 문 → 기록 ────────────────────────────────────────────────────


class _Aware:
    """실제로 걸 손절을 받는 다리 문인 척 — 들은 값을 적고 크기를 반으로 준다."""

    def __init__(self, wants: bool) -> None:
        self.wants = wants
        self.heard: list[tuple[Decimal | None, Decimal | None]] = []

    def grant(self, at: datetime, exposure: Decimal) -> Grant:  # noqa: ARG002
        return Grant(Decimal(0), "leg")

    def grant_for(self, leg: str, at: datetime, exposure: Decimal) -> Grant:  # noqa: ARG002
        return Grant(Decimal(0), "leg")

    def wants_risk_stop(self, leg: str) -> bool:  # noqa: ARG002
        return self.wants

    def grant_stop_for(
        self,
        leg: str,  # noqa: ARG002
        at: datetime,  # noqa: ARG002
        exposure: Decimal,
        stop_pct: Decimal | None,
        *,
        risk_stop_pct: Decimal | None = None,
    ) -> Grant:
        self.heard.append((stop_pct, risk_stop_pct))
        if risk_stop_pct is None:
            return Grant(exposure)
        return Grant(exposure / 2, None, "open_risk", risk_k=Decimal("0.5"))


@dataclasses.dataclass
class _Setup:
    stop_loss: Decimal
    avg_entry: Decimal
    size_mult: Decimal = Decimal(1)


def _sample() -> Any:
    from test_sample_end_to_end import _session  # pyright: ignore[reportPrivateUsage]

    return _session()


class TestSessionGate:
    def test_declared_leg_gets_the_capped_stop_and_the_k(self) -> None:
        session = _sample()
        session.stop_cap_ratio = Decimal("0.4")
        session.ledger.leverage = Decimal(6)
        aware = _Aware(wants=True)
        session.entry_gate = aware
        setup = _Setup(stop_loss=Decimal(80), avg_entry=Decimal(100))
        got = session._gate(AT, Decimal(4), LEG, entry=Decimal(100), setup=setup)  # pyright: ignore[reportPrivateUsage]
        capped = capped_stop(
            entry=Decimal(100),
            stop=Decimal(80),
            leverage=Decimal(6),
            ratio=Decimal("0.4"),
            short=False,
        )
        assert got == 2
        assert aware.heard == [(Decimal(20), Decimal(100) - capped)]
        assert session._gate_risk_k == Decimal("0.5")  # pyright: ignore[reportPrivateUsage]
        assert session.funnel.get("open_risk:fit") == 1

    def test_without_the_cap_ratio_the_setup_stop_is_used(self) -> None:
        session = _sample()
        session.stop_cap_ratio = None
        aware = _Aware(wants=True)
        session.entry_gate = aware
        setup = _Setup(stop_loss=Decimal(80), avg_entry=Decimal(100))
        session._gate(AT, Decimal(4), LEG, entry=Decimal(100), setup=setup)  # pyright: ignore[reportPrivateUsage]
        assert aware.heard == [(Decimal(20), Decimal(20))]

    def test_undeclared_leg_is_asked_as_before(self) -> None:
        session = _sample()
        aware = _Aware(wants=False)
        session.entry_gate = aware
        setup = _Setup(stop_loss=Decimal(80), avg_entry=Decimal(100))
        got = session._gate(AT, Decimal(4), LEG, entry=Decimal(100), setup=setup)  # pyright: ignore[reportPrivateUsage]
        assert got == 4 and aware.heard == [(Decimal(20), None)]
        assert session._gate_risk_k is None  # pyright: ignore[reportPrivateUsage]
        assert "open_risk:fit" not in session.funnel


def _walked(change: Any = None) -> Any:
    session = _sample()
    if change is not None:
        change(session)
    for _ in range(20_000):
        if session.finished:
            break
        session.step()
    return session


def _with_gate(cap: str | None) -> Any:
    def change(session: Any) -> None:
        leg = session.playbooks[0].attribution
        rule = None if cap is None else OpenRiskCap(Decimal(cap))
        session.entry_gate = LegGate(
            {
                leg: SlotGate(
                    ports={"A": Port([])},
                    slots=6,
                    open_risk=rule,
                    capital=None if rule is None else (lambda: Decimal(10_000)),
                )
            }
        )

    return change


def _entries(session: Any) -> list[tuple[datetime, Decimal, Decimal, Decimal, Any]]:
    return [
        (item.placed_at, item.entry, item.planned_stop, item.leverage, item.risk_cap_k)
        for item in session.ledger.records
    ]


class TestEntryPathEndToEnd:
    def test_a_cap_that_never_binds_changes_nothing(self) -> None:
        base = _walked(_with_gate(None))
        loose = _walked(_with_gate("100000"))
        assert _entries(loose) == _entries(base) and _entries(base)
        assert not any(key.startswith("open_risk") for key in loose.funnel)

    def test_a_tight_cap_shrinks_and_writes_the_k(self) -> None:
        base = _entries(_walked(_with_gate(None)))
        tight = _walked(_with_gate("0.0001"))
        got = _entries(tight)
        assert got and got[0][:3] == base[0][:3] and got[0][3] < base[0][3]
        assert got[0][4] is not None and 0 < got[0][4] < 1
        assert tight.funnel.get("open_risk:fit", 0) >= 1
        assert tight.funnel.get("gate:risk_stop") is None


def test_same_question_same_answer() -> None:
    """시각 · 난수 없이 결정론 — 같은 원장이면 같은 답(문의 상태는 관측 칸뿐)."""
    a = gate([row("t1", "4", "7", "150")]).grant(AT, Decimal(4), risk_stop_pct=Decimal(4))
    b = gate([row("t1", "4", "7", "150")]).grant(
        AT + timedelta(days=1), Decimal(4), risk_stop_pct=Decimal(4)
    )
    assert a == b
