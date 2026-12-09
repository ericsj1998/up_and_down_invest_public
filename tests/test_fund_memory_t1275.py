"""펀드 기억(T1275) — 판을 건너 원장으로 다시 못 짓는 상태 · 저장 왕복 · 떼어진 판 (합성 값).

🔴 못 박는 것:
  - 빈 기억은 펀드 파일에 키를 하나도 안 적는다(선언이 없는 펀드의 파일 꼴 그대로).
  - 사슬 · 떼어진 판의 닫힌 매매가 파일 왕복에서 같은 값으로 돌아온다 · 옛 파일은 빈 기억.
  - 판을 뗄 때 지켜보는 다리의 닫힌 매매를 **앞으로 물을 창에 들 수 있는 것만** 옮긴다(겹침 없이).
  - 저장 실패가 판정을 막지 않는다(경고만).
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any, cast

from updown.decision.allocation import Basket, as_members
from updown.decision.portfolio_rules import PeerExit
from updown.orchestration.rebalancer.coordinator import Coordinator
from updown.orchestration.rebalancer.engine import RebalanceEngine
from updown.orchestration.rebalancer.memory import FundMemory
from updown.portfolio.performance import TwrLedger

T0 = datetime(2025, 1, 1, tzinfo=UTC)
LEG = "short_leg@1.0.0"
OTHER = "other_short@1.0.0"


def _exit(tid: str, hours: float, *, symbol: str = "AAA_USDT", leg: str = LEG) -> PeerExit:
    return PeerExit(
        trade_id=tid,
        leg=leg,
        symbol=symbol,
        closed_at=T0 + timedelta(hours=hours),
        net_pct=Decimal("-3.1"),
        stop_pct=Decimal("3"),
        stop_outcome=True,
    )


class TestStore:
    def test_an_empty_memory_writes_no_keys(self) -> None:
        assert FundMemory().to_dict() == {}

    def test_episodes_and_released_exits_come_back_the_same(self) -> None:
        memory = FundMemory()
        memory.set_episode(LEG, T0, T0 + timedelta(hours=5))
        memory.keep_released(LEG, [_exit("t1", 1), _exit("t2", 2, symbol="BBB_USDT")], 48)
        back = FundMemory.from_dict(memory.to_dict())
        assert back.episodes == memory.episodes
        assert back.released_exits == memory.released_exits
        assert set(memory.to_dict()) == {"episodes", "released_exits"}

    def test_an_old_file_gives_an_empty_memory(self) -> None:
        back = FundMemory.from_dict({"fund_id": "f", "legs": []})
        assert back.episodes == {} and back.released_exits == {}

    def test_unknown_values_survive_the_round_trip(self) -> None:
        blank = PeerExit("t9", LEG, "AAA_USDT", T0, None, None, False)
        memory = FundMemory(released_exits={LEG: (blank,)})
        assert FundMemory.from_dict(memory.to_dict()).released(LEG) == (blank,)


class TestKeepReleased:
    def test_keeps_only_what_a_later_window_can_still_see(self) -> None:
        memory = FundMemory()
        # 가장 늦은 청산 100h · 창 48h → 52h 앞 청산은 앞으로 어떤 물음의 창에도 안 든다.
        moved = memory.keep_released(LEG, [_exit("a", 10), _exit("b", 52), _exit("c", 100)], 48)
        assert moved == 2
        assert [item.trade_id for item in memory.released(LEG)] == ["b", "c"]

    def test_the_same_trade_is_kept_once(self) -> None:
        memory = FundMemory()
        memory.keep_released(LEG, [_exit("a", 1)], 48)
        assert memory.keep_released(LEG, [_exit("a", 1), _exit("a", 1, symbol="BBB_USDT")], 48) == 1
        assert len(memory.released(LEG)) == 2

    def test_each_change_calls_the_save_hook(self) -> None:
        calls: list[int] = []
        memory = FundMemory(on_change=lambda: calls.append(1))
        memory.keep_released(LEG, [_exit("a", 1)], 48)
        memory.keep_released(LEG, [_exit("a", 1)], 48)  # 같은 것 — 안 바뀜
        memory.set_episode(LEG, T0, T0)
        memory.set_episode(LEG, T0, T0)  # 같은 값 — 안 바뀜
        assert len(calls) == 2

    def test_a_failed_save_does_not_stop_the_caller(self) -> None:
        def boom() -> None:
            raise OSError("disk full")

        memory = FundMemory(on_change=boom)
        assert memory.set_episode(LEG, T0, T0) is True
        assert memory.episode(LEG) == (T0, T0)

    def test_forget_drops_only_older_exits(self) -> None:
        memory = FundMemory()
        memory.keep_released(LEG, [_exit("a", 10), _exit("b", 30)], 48)
        memory.forget_released_before(LEG, T0 + timedelta(hours=20))
        assert [item.trade_id for item in memory.released(LEG)] == ["b"]
        memory.forget_released_before(LEG, T0 + timedelta(hours=40))
        assert memory.released_exits == {}


class _Port:
    def __init__(self, symbol: str, exits: dict[str, list[PeerExit]] | None) -> None:
        self._symbol = symbol
        self._exits = exits

    @property
    def symbol(self) -> str:
        return self._symbol

    def realized(self) -> Decimal:
        return Decimal(0)

    def set_budget(self, budget: Decimal) -> None:
        _ = budget


class _ExitPort(_Port):
    def stop_exits_of(self, leg: str, since: datetime | None = None) -> list[PeerExit]:
        rows = (self._exits or {}).get(leg, [])
        return [item for item in rows if since is None or item.closed_at >= since]


def _coordinator(ports: dict[str, Any]) -> Coordinator:
    basket = Basket(as_members([(sym, Decimal(1)) for sym in ports]), version="v1")
    engine = RebalanceEngine(basket=basket, ledger=TwrLedger(equity=Decimal(1000)), slots=6)
    return Coordinator(engine=engine, ports=cast("Any", ports))


class TestRelease:
    def test_a_released_board_leaves_its_watched_exits_behind(self) -> None:
        port = _ExitPort("AAA_USDT", {LEG: [_exit("a", 1), _exit("b", 90)], OTHER: [_exit("c", 5)]})
        coord = _coordinator({"AAA_USDT": port})
        coord.memory.watch = {LEG: 72}
        assert coord.release("AAA_USDT") is port
        assert [item.trade_id for item in coord.memory.released(LEG)] == ["b"]
        assert coord.memory.released(OTHER) == ()

    def test_without_a_watch_nothing_is_kept(self) -> None:
        port = _ExitPort("AAA_USDT", {LEG: [_exit("a", 1)]})
        coord = _coordinator({"AAA_USDT": port})
        coord.release("AAA_USDT")
        assert coord.memory.to_dict() == {}

    def test_a_port_without_exits_is_still_released(self) -> None:
        port = _Port("AAA_USDT", None)
        coord = _coordinator({"AAA_USDT": port})
        coord.memory.watch = {LEG: 72}
        assert coord.release("AAA_USDT") is port
        assert "AAA_USDT" not in coord.ports
        assert coord.memory.to_dict() == {}
