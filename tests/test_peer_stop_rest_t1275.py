"""짝 다리 손절 몰림 뒤 쉼(T1275) — 창 셈 · 선언 · 펀드 문 · 세션 다리 · 다리 배선 (합성 값).

🔴 못 박는 것:
  - 창은 `[at - hours, at)` — 시작 포함 · 진입 시각에 닫힌 매매는 안 센다.
  - 손절은 원장 결과가 아니라 손익 어림(순 % ≤ -배수 x 처음 손절 %) — 갈린 수를 따로 센다.
  - 창 안에 손익 · 손절 거리를 모르는 매매가 있거나 닫힌 기록을 못 주는 포트면 보류(`stop_log`).
  - 떼어진 판의 기록(펀드 기억)도 센다 · 같은 매매는 한 번만.
  - 세션 다리의 순 % 는 배율을 안 곱하고 비용 · 펀딩을 뺀다 · 강제청산은 -100 · 손절 거리는
    처음 손절.
  - 지켜볼 다리는 같은 묶음의 다른 구성원이어야 하고 귀속 키로 바뀐다 · 배선이 펀드 기억의
    `watch` 를 채운다.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from typing import Any, cast

import pytest

from updown.analysis.playbook.select import PlaybookConfigError, parse_block
from updown.analysis.playbook.types import PeerStopRest, Playbook
from updown.decision.portfolio_rules import PeerExit, peer_stops_in_window
from updown.orchestration.rebalancer.gate import SlotGate
from updown.orchestration.rebalancer.legs import (
    FundLeg,
    LegError,
    declared_legs,
    watched_hours,
)
from updown.orchestration.rebalancer.live_adapter import SessionBridge
from updown.orchestration.rebalancer.memory import FundMemory
from updown.orchestration.rebalancer.wiring import wire_legs
from updown.orchestration.walkforward.ledger import Actor, Direction, Outcome, TradeRecord

T0 = datetime(2025, 6, 1, tzinfo=UTC)
WATCH = "watched_short@1.0.0"


def h(hours: float) -> datetime:
    return T0 + timedelta(hours=hours)


def ex(
    tid: str,
    hours: float,
    *,
    net: str | None = "-2.9",
    stop: str | None = "3",
    outcome: bool = True,
    symbol: str = "AAA_USDT",
) -> PeerExit:
    return PeerExit(
        trade_id=tid,
        leg=WATCH,
        symbol=symbol,
        closed_at=h(hours),
        net_pct=None if net is None else Decimal(net),
        stop_pct=None if stop is None else Decimal(stop),
        stop_outcome=outcome,
    )


class TestWindow:
    def test_window_start_is_in_and_the_entry_time_is_out(self) -> None:
        got = peer_stops_in_window(
            [ex("a", 0), ex("b", 10)], h(10), hours=10, stop_frac=Decimal("0.9")
        )
        assert got is not None and [item.trade_id for item in got.stops] == ["a"]

    def test_the_proxy_threshold_is_inclusive(self) -> None:
        edge = ex("a", 1, net="-2.7", stop="3")  # -0.9 x 3 = -2.7
        above = ex("b", 1, net="-2.69", stop="3")
        got = peer_stops_in_window([edge, above], h(2), hours=5, stop_frac=Decimal("0.9"))
        assert got is not None and got.count == 1 and got.seen == 2

    def test_proxy_and_outcome_disagreements_are_counted(self) -> None:
        moved = ex("a", 1, net="-0.2", stop="3", outcome=True)  # 본전 옮긴 손절 — 결과만 손절
        deep = ex("b", 1, net="-3.5", stop="3", outcome=False)  # 시간 청산 깊은 손실 — 어림만 손절
        got = peer_stops_in_window([moved, deep], h(2), hours=5, stop_frac=Decimal("0.9"))
        assert got is not None
        assert (got.count, got.proxy_only, got.outcome_only) == (1, 1, 1)

    def test_unknown_inside_the_window_is_unknown(self) -> None:
        rows = [ex("a", 1), ex("b", 1, stop=None)]
        assert peer_stops_in_window(rows, h(2), hours=5, stop_frac=Decimal("0.9")) is None
        rows = [ex("a", 1), ex("b", 1, net=None)]
        assert peer_stops_in_window(rows, h(2), hours=5, stop_frac=Decimal("0.9")) is None

    def test_unknown_outside_the_window_is_ignored(self) -> None:
        rows = [ex("a", 1), ex("old", -20, stop=None)]
        got = peer_stops_in_window(rows, h(2), hours=5, stop_frac=Decimal("0.9"))
        assert got is not None and got.count == 1


def _block(**more: Any) -> dict[str, Any]:
    return {
        "version": "0.1.0",
        "market_groups": ["코인"],
        "timeframe": "1h",
        "regimes": ["ANY"],
        "primary_family": "VOLATILITY",
        "setups": [],
        **more,
    }


GOOD = {"legs": ["x", "y"], "hours": 48, "min_stops": 3, "stop_frac": "0.8"}


class TestDeclaration:
    def test_all_fields_are_read(self) -> None:
        got = parse_block("p", _block(rest_after_peer_stops=GOOD)).rest_after_peer_stops
        assert got == PeerStopRest(legs=("x", "y"), hours=48, min_stops=3, stop_frac=Decimal("0.8"))

    @pytest.mark.parametrize(
        "change",
        [
            {"legs": []},
            {"legs": ["x", "x"]},
            {"legs": "x"},
            {"hours": 0},
            {"hours": "48"},
            {"min_stops": True},
            {"stop_frac": "0"},
            {"stop_frac": "1.5"},
            {"stop_frac": True},
            {"extra": 1},
        ],
    )
    def test_a_bad_body_stops_the_load(self, change: dict[str, Any]) -> None:
        with pytest.raises(PlaybookConfigError):
            parse_block("p", _block(rest_after_peer_stops={**GOOD, **change}))

    @pytest.mark.parametrize("gone", ["legs", "hours", "min_stops", "stop_frac"])
    def test_every_field_is_required(self, gone: str) -> None:
        body = {key: value for key, value in GOOD.items() if key != gone}
        with pytest.raises(PlaybookConfigError, match="빠진 칸"):
            parse_block("p", _block(rest_after_peer_stops=body))

    def test_a_list_becomes_a_tuple(self) -> None:
        rule = PeerStopRest(legs=cast("Any", ["x"]), hours=1, min_stops=1, stop_frac=Decimal(1))
        assert rule.legs == ("x",)


class _Port:
    def __init__(self, rows: list[PeerExit] | None) -> None:
        self.rows = rows

    def open_count(self) -> int:
        return 0

    def exits(self) -> list[tuple[datetime, bool]]:
        return []

    def open_exposure(self) -> Decimal:
        return Decimal(0)


class _ExitPort(_Port):
    def stop_exits(self, since: datetime | None = None) -> list[PeerExit] | None:
        if self.rows is None:
            return None
        return [item for item in self.rows if since is None or item.closed_at >= since]


RULE = PeerStopRest(legs=(WATCH,), hours=10, min_stops=2, stop_frac=Decimal("0.9"))


def _gate(port: _Port, memory: FundMemory | None = None) -> SlotGate:
    return SlotGate(
        ports={},
        memory=memory,
        leg_key="me@1",
        peer_stop_rest=RULE,
        peer_stop_ports=({"AAA_USDT": cast("Any", port)},),
    )


class TestGate:
    def test_two_stops_rest_the_entry(self) -> None:
        gate = _gate(_ExitPort([ex("a", 1), ex("b", 2)]))
        assert gate.grant(h(5), Decimal(1)).blocked == "peer_stops"
        assert gate.peer_stop_blocks == 1 and gate.peer_stop_hist == {"2": 1}

    def test_one_stop_lets_it_through(self) -> None:
        gate = _gate(_ExitPort([ex("a", 1), ex("b", 2, net="1")]))
        assert gate.grant(h(5), Decimal(1)).blocked is None
        assert gate.peer_stop_hist == {"1": 1}

    def test_a_port_without_closed_records_holds(self) -> None:
        assert _gate(_Port(None)).grant(h(5), Decimal(1)).blocked == "stop_log"
        gate = _gate(_ExitPort(None))
        assert gate.grant(h(5), Decimal(1)).blocked == "stop_log"
        assert gate.peer_stop_unknown == 1

    def test_released_boards_still_count_once(self) -> None:
        memory = FundMemory(released_exits={WATCH: (ex("a", 1), ex("gone", 2, symbol="BBB_USDT"))})
        gate = _gate(_ExitPort([ex("a", 1)]), memory)
        assert gate.grant(h(5), Decimal(1)).blocked == "peer_stops"
        assert gate.peer_stop_split["from_memory"] == 1

    def test_old_memory_is_dropped(self) -> None:
        memory = FundMemory(released_exits={WATCH: (ex("old", -30), ex("b", 2))})
        _gate(_ExitPort([]), memory).grant(h(5), Decimal(1))
        assert [item.trade_id for item in memory.released(WATCH)] == ["b"]

    def test_ports_must_match_the_legs(self) -> None:
        with pytest.raises(ValueError, match="포트 눈"):
            SlotGate(ports={}, peer_stop_rest=RULE)


def _record(**more: Any) -> TradeRecord:
    base: dict[str, Any] = {
        "trade_id": "t1",
        "playbook": WATCH,
        "actor": Actor.SYSTEM,
        "placed_at": h(0),
        "entry": Decimal(100),
        "opened_at": h(0),
        "planned_stop": Decimal(104),
        "initial_stop": Decimal(103),
        "direction": Direction.SHORT,
        "outcome": Outcome.STOP_LOSS,
        "closed_at": h(3),
        "exit_price": Decimal(103),
        "cost_pct": Decimal("0.001"),
        "leverage": Decimal(4),
    }
    base.update(more)
    return TradeRecord(**base)


def _bridge(*records: TradeRecord) -> SessionBridge:
    session = SimpleNamespace(
        ledger=SimpleNamespace(closed=list(records)),
        instrument=SimpleNamespace(symbol="AAA_USDT"),
    )
    return SessionBridge(cast("Any", session))


class TestBridge:
    def test_net_is_unlevered_after_costs_and_stop_is_the_first_stop(self) -> None:
        (got,) = _bridge(_record()).stop_exits_of(WATCH)
        assert got.net_pct == Decimal("-3.1")  # 숏 -3% - 비용 0.1%
        assert got.stop_pct == Decimal(3)  # 처음 손절 103(계획 104 가 아니다)
        assert got.stop_outcome and got.symbol == "AAA_USDT" and got.closed_at == h(3)

    def test_liquidation_is_minus_one_hundred(self) -> None:
        (got,) = _bridge(_record(outcome=Outcome.LIQUIDATED)).stop_exits_of(WATCH)
        assert got.net_pct == Decimal(-100)

    def test_only_this_legs_system_trades_after_since(self) -> None:
        bridge = _bridge(
            _record(trade_id="mine"),
            _record(trade_id="other", playbook="other@1"),
            _record(trade_id="human", actor=Actor.HUMAN),
            _record(trade_id="early", closed_at=h(-5)),
        )
        assert [item.trade_id for item in bridge.stop_exits_of(WATCH, h(0))] == ["mine"]

    def test_no_stop_is_unknown(self) -> None:
        (got,) = _bridge(_record(initial_stop=None, planned_stop=Decimal(0))).stop_exits_of(WATCH)
        assert got.stop_pct is None


def _book(name: str, **more: Any) -> Playbook:
    return parse_block(name, _block(weight_mode="slots", slots=2, leverage=3, **more))


def _bundle(rest_legs: list[str]) -> tuple[Playbook, list[Playbook]]:
    wrapper = parse_block(
        "wrap",
        _block(weight_mode="slots", slots=2, split_legs=True, bundle=["long_one", "short_one"]),
    )
    books = [
        wrapper,
        _book("long_one", rest_after_peer_stops={**GOOD, "legs": rest_legs}),
        _book("short_one"),
    ]
    return wrapper, books


class TestLegs:
    def test_watched_legs_become_attribution_keys(self) -> None:
        wrapper, books = _bundle(["short_one"])
        legs = declared_legs(
            wrapper, books, {"long_one": ["AAA_USDT"], "short_one": ["AAA_USDT"]}, ["AAA_USDT"]
        )
        rest = legs[0].peer_stop_rest
        short_attr = next(b.attribution for b in books if b.playbook_id == "short_one")
        assert rest is not None and rest.legs == (short_attr,)
        assert watched_hours(legs) == {short_attr: 48}
        assert FundLeg.from_dict(legs[0].to_dict()) == legs[0]
        assert "rest_after_peer_stops" not in legs[1].to_dict()

    @pytest.mark.parametrize("bad", [["nobody"], ["long_one"]])
    def test_a_leg_outside_the_bundle_stops_the_fund(self, bad: list[str]) -> None:
        wrapper, books = _bundle(bad)
        with pytest.raises(LegError, match="rest_after_peer_stops"):
            declared_legs(
                wrapper, books, {"long_one": ["AAA_USDT"], "short_one": ["AAA_USDT"]}, ["AAA_USDT"]
            )

    def test_wiring_fills_the_memory_watch(self) -> None:
        wrapper, books = _bundle(["short_one"])
        legs = declared_legs(
            wrapper, books, {"long_one": ["AAA_USDT"], "short_one": ["AAA_USDT"]}, ["AAA_USDT"]
        )
        memory = FundMemory()
        wire_legs({}, legs, lambda: Decimal(0), memory)
        assert memory.watch == watched_hours(legs) != {}
        wire_legs({}, legs[1:], lambda: Decimal(0), memory)
        assert memory.watch == {}
