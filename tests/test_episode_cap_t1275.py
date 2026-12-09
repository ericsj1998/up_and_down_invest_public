"""사건 안 늦은 진입 끊기(T1275) — 사슬 판정 · 선언 · 펀드 문 · 다리 저장본 · 세션 신호 (합성 값).

🔴 못 박는 것:
  - 사슬은 **신호**로 잇는다 — 문에 막힌 신호도 사슬을 잇고, 같은 시각을 두 번 넣어도 안 바뀐다.
  - 부등호는 둘 다 엄격하다(정확히 경계면 같은 사건 · 안 늦음).
  - 늦은 신호는 자리 · 정지보다 먼저 막힌다(`episode_late`).
  - 사슬은 문이 아니라 펀드 기억에 있다 — 문을 다시 만들어도 이어진다 · 기억이 없으면 원장 진입으로
    하한을 짓는다.
  - 세션은 시도 전에 후보를 신호로 알린다(첫 후보만 시도해도 뒤 후보 신호를 잇는다) · 그 다리 몫이
    이미 든 판에서는 안 센다 · 신호를 안 듣는 문이면 깔때기에 새 이름이 안 생긴다.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

import pytest

from test_session_try_next_t1224 import START, book, flat_session, shot_of
from test_session_try_next_t1224 import setup as trade_setup
from updown.analysis.playbook.select import PlaybookConfigError, parse_block
from updown.analysis.playbook.types import EpisodeCap
from updown.decision.portfolio_rules import Grant, episode_verdict
from updown.orchestration.playbook_run import Proposal
from updown.orchestration.rebalancer.gate import LegGate, SlotGate
from updown.orchestration.rebalancer.legs import FundLeg
from updown.orchestration.rebalancer.memory import FundMemory

T0 = datetime(2025, 3, 1, tzinfo=UTC)
LEG = "bottom_like@1.0.0"


def h(hours: float) -> datetime:
    return T0 + timedelta(hours=hours)


class TestVerdict:
    def test_first_signal_opens_an_event(self) -> None:
        step = episode_verdict(None, None, h(0), gap_hours=6, max_hours=4)
        assert (step.first, step.last, step.late, step.new) == (h(0), h(0), False, True)

    def test_exact_boundaries_are_not_crossed(self) -> None:
        # 앞 신호와 정확히 6 시간 = 같은 사건 · 첫 신호 뒤 정확히 4 시간 = 안 늦음
        step = episode_verdict(h(0), h(0), h(4), gap_hours=6, max_hours=4)
        assert not step.new and not step.late
        step = episode_verdict(h(0), h(1), h(7), gap_hours=6, max_hours=10)
        assert not step.new and step.last == h(7)

    def test_just_past_the_boundaries(self) -> None:
        late = episode_verdict(h(0), h(0), h(4) + timedelta(seconds=1), gap_hours=6, max_hours=4)
        assert late.late and not late.new
        fresh = episode_verdict(h(0), h(1), h(7) + timedelta(seconds=1), gap_hours=6, max_hours=4)
        assert fresh.new and not fresh.late and fresh.first == fresh.last

    def test_the_same_time_twice_changes_nothing(self) -> None:
        one = episode_verdict(h(0), h(5), h(5), gap_hours=6, max_hours=4)
        two = episode_verdict(one.first, one.last, h(5), gap_hours=6, max_hours=4)
        want = (h(0), h(5), True)
        assert (one.first, one.last, one.late) == (two.first, two.last, two.late) == want

    def test_an_earlier_signal_arriving_late_stays_in_the_event(self) -> None:
        step = episode_verdict(h(0), h(5), h(3), gap_hours=6, max_hours=4)
        assert step.last == h(5) and step.first == h(0) and not step.new


def _block(**more: Any) -> dict[str, Any]:
    return {
        "version": "0.1.0",
        "market_groups": ["코인"],
        "timeframe": "15m",
        "regimes": ["ANY"],
        "primary_family": "VOLATILITY",
        "setups": [],
        **more,
    }


class TestDeclaration:
    def test_both_fields_are_read(self) -> None:
        got = parse_block("p", _block(episode_cap={"gap_hours": 6, "max_hours": 4})).episode_cap
        assert got == EpisodeCap(gap_hours=6, max_hours=4)

    @pytest.mark.parametrize(
        "body",
        [
            {"gap_hours": 6},
            {"max_hours": 4},
            {"gap_hours": 6, "max_hours": 4, "extra": 1},
            {"gap_hours": "6", "max_hours": 4},
            {"gap_hours": True, "max_hours": 4},
            {"gap_hours": 6, "max_hours": 0},
            {"gap_hours": 6.5, "max_hours": 4},
        ],
    )
    def test_a_bad_body_stops_the_load(self, body: dict[str, Any]) -> None:
        with pytest.raises(PlaybookConfigError):
            parse_block("p", _block(episode_cap=body))

    def test_absent_means_off(self) -> None:
        assert parse_block("p", _block()).episode_cap is None


class _EntryPort:
    def __init__(self, placed: list[datetime] | None) -> None:
        self._placed = placed

    def open_count(self) -> int:
        return 0

    def exits(self) -> list[tuple[datetime, bool]]:
        return []

    def open_exposure(self) -> Decimal:
        return Decimal(0)

    def entries(self) -> list[datetime] | None:
        return self._placed


def _gate(memory: FundMemory, *, placed: list[datetime] | None = None, slots: int = 0) -> SlotGate:
    return SlotGate(
        ports={"AAA_USDT": _EntryPort([] if placed is None else placed)},
        slots=slots,
        memory=memory,
        leg_key=LEG,
        episode_cap=EpisodeCap(gap_hours=6, max_hours=4),
    )


class TestGate:
    def test_needs_a_memory(self) -> None:
        with pytest.raises(ValueError, match="펀드 기억"):
            SlotGate(ports={}, episode_cap=EpisodeCap(gap_hours=6, max_hours=4))

    def test_a_late_signal_is_blocked_before_slots(self) -> None:
        memory = FundMemory()
        gate = _gate(memory)
        assert gate.grant(h(0), Decimal(1)).blocked is None
        full = SlotGate(
            ports={"AAA_USDT": _FullPort()},
            slots=1,
            memory=memory,
            leg_key=LEG,
            episode_cap=EpisodeCap(gap_hours=6, max_hours=4),
        )
        assert full.grant(h(3), Decimal(1)).blocked == "slots"
        assert full.grant(h(5), Decimal(1)) == Grant(Decimal(0), "episode_late")
        assert full.episode_late == 1

    def test_blocked_signals_keep_the_chain_going(self) -> None:
        memory = FundMemory()
        gate = _gate(memory)
        for hour in (0, 3, 5, 8, 11):  # 5 · 8 · 11 은 늦어 막히지만 사슬은 잇는다
            gate.note_signal(h(hour))
        assert memory.episode(LEG) == (h(0), h(11))
        assert gate.grant(h(14), Decimal(1)).blocked == "episode_late"  # 막힌 물음도 사슬을 잇는다
        # 마지막 신호(14)에서 6 시간 넘게 쉬면 새 사건
        back = h(20) + timedelta(seconds=1)
        assert gate.grant(back, Decimal(1)).blocked is None
        assert memory.episode(LEG) == (back, back)

    def test_the_chain_outlives_the_gate(self) -> None:
        memory = FundMemory()
        _gate(memory).note_signal(h(0))
        again = _gate(memory)  # 다시 배선 — 문은 새로 · 기억은 그대로
        assert again.grant(h(5), Decimal(1)).blocked == "episode_late"

    def test_no_memory_rebuilds_a_floor_from_ledger_entries(self) -> None:
        memory = FundMemory()
        gate = _gate(memory, placed=[h(-30), h(0), h(2)])
        assert gate.grant(h(5), Decimal(1)).blocked == "episode_late"
        assert memory.episode(LEG) == (h(0), h(5))
        assert LEG in memory.rebuilt

    def test_unreadable_entries_rebuild_nothing(self) -> None:
        memory = FundMemory()
        gate = SlotGate(
            ports={"AAA_USDT": _EntryPort(None)},
            memory=memory,
            leg_key=LEG,
            episode_cap=EpisodeCap(gap_hours=6, max_hours=4),
        )
        assert gate.grant(h(5), Decimal(1)).blocked is None
        assert memory.episode(LEG) == (h(5), h(5))

    def test_saves_only_on_change(self) -> None:
        calls: list[int] = []
        memory = FundMemory(on_change=lambda: calls.append(1))
        gate = _gate(memory)
        gate.note_signal(h(0))
        gate.grant(h(0), Decimal(1))  # 같은 시각 — 안 바뀜
        gate.note_signal(h(1))
        assert len(calls) == 2

    def test_without_the_rule_nothing_is_written(self) -> None:
        memory = FundMemory()
        gate = SlotGate(ports={"AAA_USDT": _EntryPort([])}, memory=memory, leg_key=LEG)
        assert gate.note_signal(h(0)) is None
        assert gate.grant(h(0), Decimal(1)).blocked is None
        assert memory.to_dict() == {}

    def test_leg_gate_listens_only_to_declared_legs(self) -> None:
        memory = FundMemory()
        split = LegGate(
            {LEG: _gate(memory), "plain@1": SlotGate(ports={"AAA_USDT": _EntryPort([])})}
        )
        assert split.listens_to(LEG) and not split.listens_to("plain@1")
        assert not split.listens_to("unknown@1")
        assert split.note_signal(LEG, h(0)) is True
        assert split.note_signal(LEG, h(0)) is False
        assert split.note_signal("plain@1", h(0)) is False


class _FullPort(_EntryPort):
    def __init__(self) -> None:
        super().__init__([])

    def open_count(self) -> int:
        return 1


class TestSavedLeg:
    def _leg(self, cap: EpisodeCap | None) -> FundLeg:
        return FundLeg(
            playbook="p",
            attribution="p@1",
            symbols=("AAA_USDT",),
            leverage=Decimal(3),
            exposure=Decimal(3),
            timeframe="15m",
            slots=2,
            episode_cap=cap,
        )

    def test_round_trip(self) -> None:
        leg = self._leg(EpisodeCap(gap_hours=6, max_hours=4))
        data = leg.to_dict()
        assert data["episode_cap"] == {"gap_hours": 6, "max_hours": 4}
        assert FundLeg.from_dict(data) == leg

    def test_absent_writes_no_key(self) -> None:
        data = self._leg(None).to_dict()
        assert "episode_cap" not in data
        assert FundLeg.from_dict(data).episode_cap is None


class _HearingGate:
    """세션이 보는 문 — 다리마다 답하고 · 정한 다리의 신호를 듣는다."""

    def __init__(self, listen: set[str], *, block: bool = False) -> None:
        self.listen = listen
        self.block = block
        self.heard: list[tuple[str, datetime]] = []
        self.asked: list[str] = []

    def listens_to(self, leg: str) -> bool:
        return leg in self.listen

    def note_signal(self, leg: str, at: datetime) -> bool:
        first = all(item[0] != leg for item in self.heard)
        self.heard.append((leg, at))
        return first

    def grant_for(self, leg: str, at: datetime, exposure: Decimal) -> Grant:
        _ = at
        self.asked.append(leg)
        return Grant(Decimal(0), "slots") if self.block else Grant(exposure)

    def grant(self, at: datetime, exposure: Decimal) -> Grant:
        _ = (at, exposure)
        return Grant(Decimal(0), "leg")


FIRST = book("leg_first")
SECOND = book("leg_second")


def _offer(session: Any, *owners: Any) -> Any:
    shot = shot_of(session, *(Proposal(playbook=o, setup=trade_setup()) for o in owners))
    return session._enter(shot)  # pyright: ignore[reportPrivateUsage]


class TestSession:
    def test_every_heard_candidate_is_noted_before_the_first_try(self) -> None:
        s = flat_session((FIRST, SECOND), try_next=None)
        gate = _HearingGate({FIRST.attribution, SECOND.attribution}, block=True)
        s.entry_gate = gate
        _offer(s, FIRST, SECOND)
        assert [leg for leg, _ in gate.heard] == [FIRST.attribution, SECOND.attribution]
        assert gate.asked == [FIRST.attribution]  # 첫 후보만 시도 — 뒤 후보도 신호로는 셌다
        assert s.funnel.get("episode:signal") == 2
        assert s.funnel.get("episode:new") == 2
        assert all(at > START for _, at in gate.heard)

    def test_a_leg_already_held_on_the_board_is_not_a_signal(self) -> None:
        s = flat_session((FIRST, SECOND), try_next=None)
        gate = _HearingGate({FIRST.attribution, SECOND.attribution})
        s.entry_gate = gate
        assert _offer(s, FIRST) is not None
        gate.heard.clear()
        _offer(s, FIRST, SECOND)
        assert [leg for leg, _ in gate.heard] == [SECOND.attribution]

    def test_a_gate_that_does_not_listen_leaves_no_trace(self) -> None:
        s = flat_session((FIRST, SECOND), try_next=None)
        gate = _HearingGate(set())
        s.entry_gate = gate
        _offer(s, FIRST, SECOND)
        assert gate.heard == []
        assert not any(key.startswith("episode:") for key in s.funnel)
