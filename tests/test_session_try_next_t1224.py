"""같은 걸음에서 첫 후보가 막히면 다음 후보를 시도한다 — 스위치 · 문 분류 · 기록 (T1224 ④).

진짜 `Session._enter` 를 지난다(후보 목록 · 보류 · 펀드 문 · 원장). 가짜는 펀드 문 하나뿐이고,
실계좌 `LegGate`(다리마다 문) · 공유 `SlotGate`(한 문) 와 같은 프로토콜이다. 뿌리 고침은
T1186(가지 `feature/t1186-try-next-candidate` · 안 합침)에서 가져와 스위치 · 문 분류 · 가림 기록을
더했다.
"""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import ClassVar

import pytest

from updown.analysis.detectors.rules import load_rules
from updown.analysis.playbook.types import Family, Playbook
from updown.apps.api import walkforward as api_walkforward
from updown.common.domain.candle import Candle
from updown.common.domain.instrument import (
    AssetType,
    Currency,
    Instrument,
    Market,
    MarketGroup,
    Timeframe,
)
from updown.common.domain.setup import (
    EntryLeg,
    EntryTrigger,
    StopCandidate,
    StopPolicyHint,
    TakeProfitStep,
    TradeSetup,
)
from updown.decision.portfolio_rules import Grant
from updown.decision.risk.policy import RiskConfigError, load_settings, parse_settings
from updown.orchestration.live_review.check import Health, blocked_row
from updown.orchestration.live_review.check import Snapshot as ReviewSnapshot
from updown.orchestration.playbook_run import Proposal
from updown.orchestration.walkforward import Ledger, Seal, SealedFeed, Session
from updown.orchestration.walkforward.ledger import TradeRecord
from updown.orchestration.walkforward.session import (
    STEP_WIDE_GATE_CODES,
    Snapshot,
    gate_block_is_step_wide,
)

BTC = Instrument(Market.GATE, "BTC_USDT", "비트코인 무기한", AssetType.COIN, Currency.USD)
START = datetime(2026, 1, 1, tzinfo=UTC)


def book(name: str, *, share: bool = True) -> Playbook:
    return Playbook(
        playbook_id=name,
        version="0",
        market_groups=(MarketGroup.COIN,),
        timeframe=Timeframe.M15,
        regimes=(),
        primary_family=Family.TREND,
        setups=(),
        hold_through_turn=True,
        full_ride=True,
        stop_mode="touch",
        share_same_side=share,
    )


FIRST = book("leg_first")
SECOND = book("leg_second")
THIRD = book("leg_third")


def flat_session(books: tuple[Playbook, ...], *, try_next: bool | None) -> Session:
    """평평한 값(100)으로 20 걸음 걸은 세션 — `try_next` 가 None 이면 스위치를 안 넘긴다(기본값)."""
    span = 60 * 6

    def bar(frame: Timeframe, ts: datetime) -> Candle:
        v = Decimal(100)
        return Candle(
            instrument=BTC, timeframe=frame, ts=ts, open=v, high=v + 1, low=v - 1, close=v,
            volume=Decimal(10),
        )  # fmt: skip

    source = {
        Timeframe.M5: [
            bar(Timeframe.M5, START + timedelta(minutes=5 * i)) for i in range(span // 5)
        ],
        Timeframe.M15: [
            bar(Timeframe.M15, START + timedelta(minutes=15 * i)) for i in range(span // 15)
        ],
    }
    s = Session(
        instrument=BTC,
        playbooks=books,
        feed=SealedFeed(source, Seal(start=START, end=START + timedelta(hours=6))),
        ledger=Ledger(seed_cash=Decimal(10_000), leverage=Decimal(6)),
    )
    if try_next is not None:
        s.try_next_candidate = try_next
    for _ in range(20):
        s.step()
    return s


def setup(*, short: bool = False, stop_gap: Decimal = Decimal(6)) -> TradeSetup:
    stop = Decimal(100) + stop_gap if short else Decimal(100) - stop_gap
    target = Decimal(70) if short else Decimal(130)
    return TradeSetup(
        setup_type="test",
        rule_version="1.0",
        entry_trigger=EntryTrigger.TOUCH,
        entry_plan=(EntryLeg(price=Decimal(100), ratio=Decimal(1)),),
        avg_entry=Decimal(100),
        stop_loss=stop,
        stop_candidates=(StopCandidate(price=stop, timeframe=Timeframe.M15, source="test"),),
        tp_ladder=(TakeProfitStep(price=target, ratio=Decimal(1), then=None),),
        stop_policy_hint=StopPolicyHint(never_lower=True, trailing=None),
        rr_ratio=Decimal(3),
        confidence=0.5,
        evidence=(),
    )


def shot_of(s: Session, *items: Proposal) -> Snapshot:
    return Snapshot(at=s.cursor, proposals=items, trend={}, has_box=False)


def offer(s: Session, *owners: Playbook) -> TradeRecord | None:
    shot = shot_of(s, *(Proposal(playbook=o, setup=setup()) for o in owners))
    return s._enter(shot)  # pyright: ignore[reportPrivateUsage]


def warm(s: Session, b: Playbook) -> None:
    """`b` 다리를 "판 시작 전부터 연구라면 들고 있던" 상태로 — 경고 보유(`hold:warm_hold`)."""
    s.warm_holds = {b.playbook_id: ((START - timedelta(days=1), START + timedelta(days=2)),)}


class LegGateFake:
    """정해 둔 다리만 막는 **다리마다** 펀드 문(실계좌 `LegGate` 와 같은 프로토콜)."""

    def __init__(self, blocked: dict[str, str]) -> None:
        self.blocked = blocked
        self.asked: list[str] = []
        self.when: list[datetime] = []

    def grant(self, at: datetime, exposure: Decimal) -> Grant:
        self.when.append(at)
        return Grant(exposure)

    def grant_for(self, leg: str, at: datetime, exposure: Decimal) -> Grant:
        self.when.append(at)
        self.asked.append(leg)
        code = self.blocked.get(leg)
        return Grant(exposure) if code is None else Grant(Decimal(0), code)


class SharedGateFake:
    """다리를 모르는 **한** 펀드 문(공유 `SlotGate` 와 같은 프로토콜) — 정해 둔 횟수만큼 막는다."""

    def __init__(self, code: str, times: int = 99) -> None:
        self.code = code
        self.times = times
        self.asked = 0
        self.when: list[datetime] = []

    def grant(self, at: datetime, exposure: Decimal) -> Grant:
        self.when.append(at)
        self.asked += 1
        if self.asked <= self.times:
            return Grant(Decimal(0), self.code)
        return Grant(exposure)


def codes(s: Session) -> list[tuple[str, str]]:
    return [(item.leg, item.code) for item in s.blocked_recent]


class TestSwitchOff:
    """기본(끔) — 지금 실계좌와 한 글자도 같은 동작."""

    def test_default_is_off(self) -> None:
        assert flat_session((FIRST,), try_next=None).try_next_candidate is False

    def test_blocked_first_leaves_second_untried(self) -> None:
        s = flat_session((FIRST, SECOND), try_next=False)
        warm(s, FIRST)
        assert offer(s, FIRST, SECOND) is None
        assert not s.ledger.records
        assert (FIRST.attribution, "hold:warm_hold") in codes(s)
        assert (SECOND.attribution, "shadowed_by_first") in codes(s)

    def test_gate_asked_once(self) -> None:
        s = flat_session((FIRST, SECOND), try_next=False)
        gate = LegGateFake({FIRST.attribution: "slots"})
        s.entry_gate = gate
        assert offer(s, FIRST, SECOND) is None
        assert gate.asked == [FIRST.attribution]


class TestSwitchOn:
    def test_warm_held_first_leg_lets_second_leg_enter(self) -> None:
        s = flat_session((FIRST, SECOND), try_next=True)
        warm(s, FIRST)
        got = offer(s, FIRST, SECOND)
        assert got is not None and got.playbook == SECOND.attribution
        assert (FIRST.attribution, "hold:warm_hold") in codes(s)
        assert len(s.ledger.records) == 1
        assert all(code != "shadowed_by_first" for _leg, code in codes(s))

    def test_leg_gate_block_on_first_lets_second_enter(self) -> None:
        s = flat_session((FIRST, SECOND), try_next=True)
        gate = LegGateFake({FIRST.attribution: "slots"})
        s.entry_gate = gate
        got = offer(s, FIRST, SECOND)
        assert got is not None and got.playbook == SECOND.attribution
        assert gate.asked == [FIRST.attribution, SECOND.attribution]
        assert (FIRST.attribution, "gate:slots") in codes(s)

    @pytest.mark.parametrize("code", sorted(STEP_WIDE_GATE_CODES))
    def test_leg_gate_codes_are_candidate_scoped(self, code: str) -> None:
        """다리마다 문이면 브레이크 · 그날 정지도 그 다리 것 — 다음 다리는 자기 문으로 묻는다."""
        s = flat_session((FIRST, SECOND), try_next=True)
        s.entry_gate = LegGateFake({FIRST.attribution: code})
        got = offer(s, FIRST, SECOND)
        assert got is not None and got.playbook == SECOND.attribution

    def test_both_blocked_both_recorded_and_nothing_entered(self) -> None:
        s = flat_session((FIRST, SECOND), try_next=True)
        s.entry_gate = LegGateFake({FIRST.attribution: "slots", SECOND.attribution: "slots"})
        assert offer(s, FIRST, SECOND) is None
        assert not s.ledger.records
        assert (FIRST.attribution, "gate:slots") in codes(s)
        assert (SECOND.attribution, "gate:slots") in codes(s)

    def test_first_enters_rest_not_tried_and_one_position(self) -> None:
        """한 걸음 한 진입 — 첫 후보가 들면 나머지는 문조차 묻지 않고 가림으로 남는다."""
        s = flat_session((FIRST, SECOND, THIRD), try_next=True)
        gate = LegGateFake({})
        s.entry_gate = gate
        got = offer(s, FIRST, SECOND, THIRD)
        assert got is not None and got.playbook == FIRST.attribution
        assert gate.asked == [FIRST.attribution]
        assert len(s.ledger.records) == 1
        assert codes(s) == [
            (SECOND.attribution, "shadowed_by_entry"),
            (THIRD.attribution, "shadowed_by_entry"),
        ]

    def test_opposite_direction_next_enters_when_flat(self) -> None:
        s = flat_session((FIRST, SECOND), try_next=True)
        warm(s, FIRST)
        shot = shot_of(
            s,
            Proposal(playbook=FIRST, setup=setup(short=True)),
            Proposal(playbook=SECOND, setup=setup(short=False)),
        )
        got = s._enter(shot)  # pyright: ignore[reportPrivateUsage]
        assert got is not None and got.playbook == SECOND.attribution
        assert len(s.ledger.records) == 1

    @pytest.mark.parametrize("code", sorted(STEP_WIDE_GATE_CODES))
    def test_shared_gate_step_wide_code_stops_the_step(self, code: str) -> None:
        """한 문을 같이 쓰는 펀드에서 후보와 무관한 막힘(자리 · 정지 · 브레이크 …)은 걸음 전체."""
        s = flat_session((FIRST, SECOND, THIRD), try_next=True)
        gate = SharedGateFake(code)
        s.entry_gate = gate
        assert offer(s, FIRST, SECOND, THIRD) is None
        assert gate.asked == 1
        assert codes(s) == [
            (FIRST.attribution, f"gate:{code}"),
            (SECOND.attribution, "shadowed_by_step_gate"),
            (THIRD.attribution, "shadowed_by_step_gate"),
        ]

    def test_shared_gate_size_code_is_candidate_scoped(self) -> None:
        """총 명목 여유(`notional`)는 크기에 달렸다 — 다음 후보는 다시 묻는다."""
        s = flat_session((FIRST, SECOND), try_next=True)
        gate = SharedGateFake("notional", times=1)
        s.entry_gate = gate
        got = offer(s, FIRST, SECOND)
        assert got is not None and got.playbook == SECOND.attribution
        assert gate.asked == 2

    def test_plan_check_block_is_recorded_and_next_is_tried(self) -> None:
        """손절 하한(`stop_too_tight`)에 걸린 후보도 남기고 다음 후보를 본다."""
        s = flat_session((FIRST, SECOND), try_next=True)
        s.stop_min_pct = Decimal("0.005")
        shot = shot_of(
            s,
            Proposal(playbook=FIRST, setup=setup(stop_gap=Decimal("0.2"))),
            Proposal(playbook=SECOND, setup=setup()),
        )
        got = s._enter(shot)  # pyright: ignore[reportPrivateUsage]
        assert got is not None and got.playbook == SECOND.attribution
        assert (FIRST.attribution, "stop_too_tight") in codes(s)

    def test_choice_unchanged_when_first_candidate_is_free(self) -> None:
        """첫 후보가 막히지 않으면 끈 것과 같은 매매(다리 · 값 · 손절 · 크기)."""
        on = flat_session((FIRST, SECOND), try_next=True)
        off = flat_session((FIRST, SECOND), try_next=False)
        x = offer(on, FIRST, SECOND)
        y = offer(off, FIRST, SECOND)
        assert x is not None and y is not None
        assert (x.playbook, x.entry, x.planned_stop, x.leverage) == (
            y.playbook,
            y.entry,
            y.planned_stop,
            y.leverage,
        )


class TestClassification:
    def test_leg_gate_never_step_wide(self) -> None:
        for code in (*STEP_WIDE_GATE_CODES, "notional", "risk_guard", "leg"):
            assert not gate_block_is_step_wide(code, per_leg=True)

    def test_shared_gate_split(self) -> None:
        for code in STEP_WIDE_GATE_CODES:
            assert gate_block_is_step_wide(code, per_leg=False)
        for code in ("notional", "cluster_risk", "risk_guard", "risk_log", "leg", "size"):
            assert not gate_block_is_step_wide(code, per_leg=False)


class TestSetting:
    BASE: ClassVar[dict[str, object]] = {
        "anchors": {
            name: {
                "risk_pct": 0.01,
                "min_rr": 1.5,
                "max_positions": 3,
                "daily_loss_limit_pct": -0.03,
            }
            for name in ("conservative", "standard", "aggressive")
        }
    }

    def test_missing_key_is_off(self) -> None:
        assert parse_settings(self.BASE).entry_try_next_candidate is False

    @pytest.mark.parametrize("value", [True, False])
    def test_bool_is_read(self, value: bool) -> None:
        got = parse_settings({**self.BASE, "entry_try_next_candidate": value})
        assert got.entry_try_next_candidate is value

    @pytest.mark.parametrize("value", ["false", 0, 1, "on", None])
    def test_non_bool_is_refused(self, value: object) -> None:
        raw = {**self.BASE, "entry_try_next_candidate": value}
        if value is None:
            assert parse_settings(raw).entry_try_next_candidate is False
            return
        with pytest.raises(RiskConfigError):
            parse_settings(raw)

    def test_declared_value_is_off(self) -> None:
        """설정 파일의 줄은 "끔" — 실계좌에서 켜는 것은 배포 때 사용자 확인(T1224 ④)."""
        assert load_settings().entry_try_next_candidate is False

    @pytest.mark.parametrize("value", [True, False])
    def test_knobs_carry_the_setting_to_the_session(
        self, monkeypatch: pytest.MonkeyPatch, value: bool
    ) -> None:
        chosen = replace(load_settings(), entry_try_next_candidate=value)
        monkeypatch.setattr(api_walkforward, "load_risk_settings", lambda: chosen)
        s = flat_session((FIRST,), try_next=not value)
        api_walkforward.apply_playbook_knobs(s, FIRST, load_rules())
        assert s.try_next_candidate is value


class TestLiveCheckRow:
    def test_new_codes_are_counted_without_warning(self) -> None:
        """`make live-check` 막힌 후보 줄은 코드를 가리지 않고 센다 — 새 코드가 줄을 안 깬다."""
        now = START + timedelta(days=3)
        codes = (
            "shadowed_by_first",
            "shadowed_by_entry",
            "shadowed_by_step_gate",
            "plan_fault",
            "stop_too_tight",
            "merged_liq",
        )
        rows = [{"code": c, "symbol": "BTC_USDT", "ts": now.isoformat()} for c in codes]
        snap = ReviewSnapshot(Path(), now, [], [], [], {}, [], {}, blocked=rows)
        got = blocked_row(snap, Health(), now, 7)
        assert got.status == "ok"
        assert got.value.startswith("6건")
