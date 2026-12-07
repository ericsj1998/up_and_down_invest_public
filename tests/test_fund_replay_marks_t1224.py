"""펀드 재현이 실계좌 걸음 꼴(봉 사이 시계)로 걷는다 — 보기 · 거래소 상주 주문 · 시계 (T1224 ③).

실계좌 러너는 걷는 축 마감에만 `step()` 하고, 봉 사이(`between_marks` · :15 · :30 · :45)에는 커서를
마감에 둔 채 받은 봉만 늘려 `step_early(sub_at)` 를 부른다. 손절 · 목표 · 강제청산은 거래소가
봉 안에서 집행한다. 재현 하니스는 `marks=True` 일 때 같은 꼴로 걷는다 — 옛 걸음(거짓)은 그대로다.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any, cast

import pytest

from updown.analysis.playbook.types import Family, Playbook
from updown.common.domain.candle import Candle
from updown.common.domain.instrument import (
    AssetType,
    Currency,
    Instrument,
    Market,
    MarketGroup,
    Timeframe,
)
from updown.orchestration.fund_replay.harness import FundReplay, MarkFeed, ReplayBoard, assemble
from updown.orchestration.fund_replay.runner_rules import ContractSpec
from updown.orchestration.walkforward import Ledger, Seal, SealedFeed, Session
from updown.orchestration.walkforward.ledger import (
    Actor,
    Direction,
    Funding,
    Outcome,
    TradeRecord,
)
from updown.orchestration.walkforward.session import between_marks

BTC = Instrument(Market.GATE, "BTC_USDT", "비트코인 무기한", AssetType.COIN, Currency.USD)
START = datetime(2026, 1, 1, tzinfo=UTC)
Q = timedelta(minutes=15)


def book(name: str, frame: Timeframe, *, stop_mode: str = "touch") -> Playbook:
    return Playbook(
        playbook_id=name,
        version="0",
        market_groups=(MarketGroup.COIN,),
        timeframe=frame,
        regimes=(),
        primary_family=Family.TREND,
        setups=(),
        hold_through_turn=True,
        full_ride=True,
        stop_mode=stop_mode,
    )


HOURLY = book("leg_hour", Timeframe.H1)
QUARTER = book("leg_quarter", Timeframe.M15)


def bar(frame: Timeframe, ts: datetime, *, low: Decimal = Decimal(99)) -> Candle:
    v = Decimal(100)
    return Candle(
        instrument=BTC, timeframe=frame, ts=ts, open=v, high=Decimal(101), low=low, close=v,
        volume=Decimal(10),
    )  # fmt: skip


def feed(hours: int = 8, lows: dict[datetime, Decimal] | None = None) -> SealedFeed:
    lows = lows or {}
    source = {
        Timeframe.M15: [
            bar(Timeframe.M15, START + Q * i, low=lows.get(START + Q * i, Decimal(99)))
            for i in range(hours * 4)
        ],
        Timeframe.H1: [bar(Timeframe.H1, START + timedelta(hours=i)) for i in range(hours)],
    }
    return SealedFeed(source, Seal(start=START, end=START + timedelta(hours=hours)))


def session(books: tuple[Playbook, ...], src: SealedFeed) -> Session:
    s = Session(
        instrument=BTC,
        playbooks=books,
        feed=src,
        ledger=Ledger(
            funding=Funding.WALLET,
            wallet_start=Decimal(0),
            seed_cash=Decimal(500),
            leverage=Decimal(6),
            refill=False,
        ),
    )
    s.step_frame = Timeframe.H1
    s.price_frame = Timeframe.M15
    return s


def held(s: Session, *, opened: datetime, stop: Decimal = Decimal(95)) -> TradeRecord:
    record = TradeRecord(
        trade_id="t1",
        playbook=s.playbooks[0].attribution,
        actor=Actor.SYSTEM,
        direction=Direction.LONG,
        placed_at=opened,
        opened_at=opened,
        entry=Decimal(100),
        planned_stop=stop,
        planned_target=Decimal(130),
        planned_first=Decimal(130),
        outcome=Outcome.OPEN,
        cost_pct=Decimal("0.0016"),
        leverage=Decimal(2),
    )
    s.ledger.add(record)
    s.rehold(record)
    return record


class TestMarkFeed:
    def test_judged_stays_at_the_cursor_and_observed_runs_to_the_clock(self) -> None:
        src = feed()
        src.advance(Timeframe.H1)
        saved = src.cursor
        src._cursor = saved + Q * 2  # pyright: ignore[reportPrivateUsage]  # 하니스가 하는 일
        view = MarkFeed(src, saved, Timeframe.H1)
        assert view.cursor == saved
        assert view.entry is Timeframe.H1
        assert view.judged(Timeframe.M15)[-1].ts + Q == saved
        assert view.observed(Timeframe.M15)[-1].ts + Q == saved + Q * 2
        assert set(cast("Any", view).timeframes) == {Timeframe.M15, Timeframe.H1}


class TestSettleResident:
    def test_touch_stop_inside_the_hour_closes_at_the_stop(self) -> None:
        src = feed(lows={START + timedelta(hours=1, minutes=15): Decimal(90)})
        s = session((HOURLY,), src)
        s.step()  # 커서 01:00
        held(s, opened=START + timedelta(minutes=45))
        src.advance(Timeframe.M15)  # 01:15 — 00:15 시작 봉은 아직(낮은 봉은 01:15 시작)
        assert s.settle_resident() == ()
        src.advance(Timeframe.M15)  # 01:30 — 01:15 봉 저가 90 이 손절 95 를 깼다
        (done,) = s.settle_resident()
        assert done.outcome is Outcome.STOP_LOSS
        assert done.exit_price == Decimal(95)
        assert done.closed_at == START + timedelta(hours=1, minutes=15)
        assert not s.positions

    def test_the_entry_bar_itself_is_not_used(self) -> None:
        src = feed(lows={START + timedelta(hours=1): Decimal(90)})
        s = session((HOURLY,), src)
        s.step()
        held(s, opened=START + timedelta(hours=1))  # 01:00 시작 봉으로 들었다
        src.advance(Timeframe.M15)  # 01:15 — 그 봉(진입 봉) 저가는 진입 전 값일 수 있다
        assert s.settle_resident() == ()
        assert s.positions

    def test_close_mode_stop_is_a_judgement_not_a_resident_order(self) -> None:
        src = feed(lows={START + timedelta(hours=1, minutes=15): Decimal(90)})
        s = session((book("leg_close", Timeframe.H1, stop_mode="close"),), src)
        s.step()
        held(s, opened=START + timedelta(minutes=45))
        src.advance(Timeframe.M15)
        src.advance(Timeframe.M15)
        assert s.settle_resident() == ()
        assert s.positions

    def test_without_price_frame_nothing_happens(self) -> None:
        src = feed(lows={START + timedelta(hours=1, minutes=15): Decimal(90)})
        s = session((HOURLY,), src)
        s.price_frame = None
        s.step()
        held(s, opened=START + timedelta(minutes=45))
        src.advance(Timeframe.M15)
        src.advance(Timeframe.M15)
        assert s.settle_resident() == ()


def replay(s: Session, *, marks: bool) -> FundReplay:
    boards = [ReplayBoard(symbol="BTC_USDT", session=s, spec=ContractSpec(Decimal(1)))]
    coordinator = assemble(boards, legs=(), capital=Decimal(1000), slots=2)
    return FundReplay(boards, coordinator, ref_4h=(), seed=1, marks=marks)


class TestMarksWalk:
    def test_between_marks_are_the_live_clock(self) -> None:
        """1h 판에 15 분 다리 — 실계좌 시계는 :15 · :30 · :45 에 깨운다(정시는 마감 걸음)."""
        at = START.timestamp()
        got: list[tuple[float, tuple[Timeframe, ...]]] = []
        for _ in range(3):
            at, _early, frames = between_marks(
                (HOURLY, QUARTER), Timeframe.H1, (Timeframe.M15,), at
            )
            got.append((at - START.timestamp(), frames))
        assert got == [(900, (Timeframe.M15,)), (1800, (Timeframe.M15,)), (2700, (Timeframe.M15,))]

    def test_marks_walk_calls_step_early_with_the_live_view(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        seen: list[tuple[datetime, datetime | None, datetime, object]] = []
        orig = Session.step_early

        def spy(self: Session, sub_at: datetime | None = None) -> Any:
            rows = self.feed.observed(Timeframe.M15)
            seen.append((self.cursor, sub_at, rows[-1].ts + Q, getattr(self.feed, "entry", None)))
            return orig(self, sub_at)

        monkeypatch.setattr(Session, "step_early", spy)
        s = session((HOURLY, QUARTER), feed())
        replay(s, marks=True).run(START, START + timedelta(hours=2))
        hour = START + timedelta(hours=1)
        assert [(c, a, o) for c, a, o, _e in seen] == [
            (START, START + Q, START + Q),
            (START, START + Q * 2, START + Q * 2),
            (START, START + Q * 3, START + Q * 3),
            (hour, hour + Q, hour + Q),
            (hour, hour + Q * 2, hour + Q * 2),
            (hour, hour + Q * 3, hour + Q * 3),
        ]
        assert {e for *_x, e in seen} == {Timeframe.H1}
        # 보기를 거둔 뒤 — 세션 급전 · 커서가 원래대로
        assert isinstance(s.feed, SealedFeed)
        assert s.cursor == START + timedelta(hours=2)

    def test_old_walk_never_calls_step_early(self, monkeypatch: pytest.MonkeyPatch) -> None:
        calls: list[datetime | None] = []

        def spy(_s: Session, sub_at: datetime | None = None) -> None:
            calls.append(sub_at)

        monkeypatch.setattr(Session, "step_early", spy)
        s = session((HOURLY, QUARTER), feed())
        replay(s, marks=False).run(START, START + timedelta(hours=2))
        assert calls == []

    def test_resident_orders_are_seen_every_quarter_except_at_the_step(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        seen: list[tuple[datetime, datetime]] = []

        def spy(self: Session) -> tuple[TradeRecord, ...]:
            seen.append((self.cursor, self.feed.observed(Timeframe.M15)[-1].ts + Q))
            return ()

        def held(_s: Session) -> tuple[object, ...]:
            return (object(),)

        monkeypatch.setattr(Session, "settle_resident", spy)
        monkeypatch.setattr(Session, "positions", property(held))
        s = session((HOURLY,), feed())
        replay(s, marks=True).run(START, START + timedelta(hours=1))
        assert seen == [(START, START + Q), (START, START + Q * 2), (START, START + Q * 3)]
