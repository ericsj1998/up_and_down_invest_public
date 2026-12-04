"""T1060 — 시장 상태 일부 확정(`market_lock`): 순수 식 · 선언 · 세션 · 러너 · 작업 (플랫폼 장치).

값은 장치를 재는 중립 값이다(실계좌 선언 값 · 연구 표 맞대기는 비공개 시험이 본다).
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from typing import Any, cast

import pytest

from updown.analysis.indicators.market_lock import (
    coin_funding_state,
    coin_rsi_state,
    funding_mean,
    funding_ranks,
    last_rsi,
    lock_state,
    lock_verdict,
    normalized_rate,
    normalized_rows,
    rank_at,
    ref_return,
    settle_median,
)
from updown.analysis.playbook import select
from updown.analysis.playbook.select import PlaybookConfigError
from updown.analysis.playbook.types import (
    CoinFundingLock,
    CoinLock,
    CoinRsiLock,
    Family,
    FundingRankRule,
    MarketLock,
    Playbook,
)
from updown.common.domain.candle import Candle
from updown.common.domain.instrument import (
    AssetType,
    Currency,
    Instrument,
    Market,
    MarketGroup,
    Timeframe,
)
from updown.common.domain.order import OrderKind, OrderStatus
from updown.marketdata.binance.funding_archive import parse_month_zip, parse_prefixes
from updown.marketdata.gate.trade_client import gate_text
from updown.orchestration.rebalancer.funding_job import (
    FundingJobConfig,
    interval_of,
    run_funding_settles,
    settle_grid,
)
from updown.orchestration.walkforward import Ledger, Seal, SealedFeed, Session
from updown.orchestration.walkforward import live_runner as lr
from updown.orchestration.walkforward.ledger import (
    Actor,
    Direction,
    HalfBy,
    LockPart,
    Outcome,
    TradeRecord,
    stop_outcome,
)
from updown.orchestration.walkforward.live_runner import (
    EXIT_KINDS,
    LOCK_GIVE_UP_TRIES,
    LiveRunner,
    funding_weight,
)
from updown.orchestration.walkforward.order_mapping import LOCK_KIND, lock_key, lock_order
from updown.orchestration.walkforward.store import add_from_json, add_to_json

UTC0 = datetime(2026, 1, 1, tzinfo=UTC)
H = timedelta(hours=1)
M5 = timedelta(minutes=5)
COIN = Instrument(Market.GATE, "AAA_USDT", "시험 코인", AssetType.COIN, Currency.USD)
FUND = FundingRankRule("SRC", 8, 2, 2, 10, 3)
RULE = MarketLock(Decimal("0.5"), 1, Decimal("0.20"), 3, Decimal("0.03"), FUND)


# ── 순수 식 ─────────────────────────────────────────────────────────────────────────────


class TestPureFormulas:
    def test_rate_is_scaled_to_the_grid_and_median_takes_the_middle(self) -> None:
        # 4 시간 계약의 한 번 요율은 8 시간 기준으로 두 배 · 퍼센트
        assert normalized_rate(Decimal("0.0001"), Decimal(4), 8) == Decimal("0.0200")
        assert settle_median([Decimal(3), Decimal(1), Decimal(2)]) == Decimal(2)
        assert settle_median([Decimal(1), Decimal(4)]) == Decimal("2.5")
        assert settle_median([]) is None
        with pytest.raises(ValueError):
            normalized_rate(Decimal(1), Decimal(0), 8)

    def test_ranks_average_then_count_strictly_smaller_past_values(self) -> None:
        # 가운데값 1 · 2 · 3 · 4 · 5 · 0(종목 수 1 = 문 밖) · 9 — 평균 2 개 · 앞 값 3 개 이상
        times = [UTC0 + 8 * H * k for k in range(7)]
        values = [1, 2, 3, 4, 5, 0, 9]
        counts = [5, 5, 5, 5, 5, 1, 5]
        rows = [(t, Decimal(v), n) for t, v, n in zip(times, values, counts, strict=True)]
        got = dict(funding_ranks(rows, FUND))
        assert times[5] not in got  # 종목 수 문 밖 정산은 빠진다
        # 평균: t1 1.5 · t2 2.5 · t3 3.5 · t4 4.5 · t6 (5 + 9) / 2 = 7 (줄 순서로 앞 둘)
        assert got[times[0]] is None and got[times[2]] is None  # 앞 값이 모자람
        assert got[times[4]] == Decimal(1)  # 앞 1.5 · 2.5 · 3.5 모두 4.5 보다 작다
        assert got[times[6]] == Decimal(1)

    def test_ranks_drop_values_older_than_the_window_and_ties_are_not_smaller(self) -> None:
        rule = FundingRankRule("SRC", 8, 1, 1, 1, 2)  # 앞 하루 · 평균 1 개 · 앞 값 2 개 이상
        times = [UTC0 + 8 * H * k for k in range(6)]
        rows = [(t, Decimal(v), 9) for t, v in zip(times, [9, 1, 1, 1, 1, 1], strict=True)]
        got = dict(funding_ranks(rows, rule))
        # t3 앞 하루 = t0 · t1 · t2 (9 · 1 · 1) → 1 보다 작은 것 0 개
        assert got[times[3]] == Decimal(0)
        # t4 앞 하루(정확히 24 시간 = t1 부터) = 1 · 1 · 1 → 같은 값은 작지 않다
        assert got[times[4]] == Decimal(0)

    def test_rank_at_needs_the_settlement_of_that_grid_cell(self) -> None:
        ranks = [(UTC0, Decimal("0.3")), (UTC0 + 8 * H, Decimal("0.05"))]
        assert rank_at(ranks, UTC0 + 9 * H, 8) == Decimal("0.05")
        assert rank_at(ranks, UTC0 + 8 * H, 8) == Decimal("0.05")
        assert rank_at(ranks, UTC0 + 7 * H, 8) == Decimal("0.3")
        # 16 시 정산 줄이 아직 없다 — 앞 정산 값을 끌어 쓰지 않는다
        assert rank_at(ranks, UTC0 + 16 * H, 8) is None

    def test_ref_return_uses_closed_hours_only(self) -> None:
        closes = {UTC0 + 4 * H: Decimal(103), UTC0: Decimal(100)}
        assert ref_return(closes, UTC0 + 4 * H, 4) == Decimal("0.03")
        assert ref_return(closes, UTC0 + 4 * H + 30 * timedelta(minutes=1), 4) == Decimal("0.03")
        assert ref_return(closes, UTC0 + 5 * H, 4) is None

    def test_state_is_unknown_when_either_side_is_unknown(self) -> None:
        ranks = [(UTC0, Decimal("0.5"))]
        closes = {UTC0 + 3 * H: Decimal(100), UTC0: Decimal(100)}
        assert lock_state(RULE, ranks, closes, UTC0 + 3 * H) == (False, "")
        assert lock_state(RULE, ranks, {}, UTC0 + 3 * H) == (None, "ref")
        assert lock_state(RULE, [], closes, UTC0 + 3 * H) == (None, "funding")

    def test_verdict_fires_only_on_first_turn_on_while_in_profit(self) -> None:
        ranks = [(UTC0, Decimal("0.05"))]
        on = {UTC0 + 3 * H: Decimal(104), UTC0: Decimal(100), UTC0 + 2 * H: Decimal(100)}
        on[UTC0 - H] = Decimal(100)
        at, prev = UTC0 + 3 * H, UTC0 + 2 * H
        fire = lock_verdict(
            RULE, entry=Decimal(100), close=Decimal(99), ranks=ranks, closes=on, at=at, prev=prev
        )
        assert fire.fire is True and fire.gain == Decimal("0.01")
        loss = lock_verdict(
            RULE, entry=Decimal(100), close=Decimal(101), ranks=ranks, closes=on, at=at, prev=prev
        )
        assert loss.fire is False and loss.why == "loss"
        # 앞 점검에도 켜져 있었다 — 처음 켜짐이 아니다
        held = dict(on)
        held[prev] = Decimal(104)
        again = lock_verdict(
            RULE, entry=Decimal(100), close=Decimal(99), ranks=ranks, closes=held, at=at, prev=prev
        )
        assert again.fire is False and again.why == "held_on"
        # 앞 점검 기준 봉이 없다 — 모름
        blind = {at: Decimal(104), UTC0: Decimal(100)}
        miss = lock_verdict(
            RULE, entry=Decimal(100), close=Decimal(99), ranks=ranks, closes=blind, at=at, prev=prev
        )
        assert miss.fire is None and miss.why == "unknown:ref"


# ── 선언 ────────────────────────────────────────────────────────────────────────────────

BODY: dict[str, Any] = {
    "frac": "0.5",
    "check_hours": 1,
    "rank_max": "0.2",
    "ref_hours": 3,
    "ref_rise": "0.03",
    "funding": {
        "source": "SRC",
        "settle_hours": 8,
        "min_symbols": 2,
        "avg": 2,
        "window_days": 10,
        "min_history": 3,
    },
}


class TestDeclaration:
    def test_parser_reads_the_block(self) -> None:
        got = select.market_lock(BODY, "x")
        assert got == MarketLock(Decimal("0.5"), 1, Decimal("0.2"), 3, Decimal("0.03"), FUND)
        assert got.funding.table_market == "SRC:funding:8h"

    def test_parser_rejects_nonsense(self) -> None:
        with pytest.raises(PlaybookConfigError, match="full_ride"):
            select.market_lock(BODY, "x", full_ride=False)
        with pytest.raises(PlaybookConfigError, match="모르는 칸"):
            select.market_lock({**BODY, "frac2": "1"}, "x")
        with pytest.raises(PlaybookConfigError, match="모르는 칸"):
            select.market_lock({**BODY, "funding": {**BODY["funding"], "median": "x"}}, "x")
        with pytest.raises(PlaybookConfigError, match="1 미만"):
            select.market_lock({**BODY, "frac": "1"}, "x")
        with pytest.raises(ValueError):
            FundingRankRule("SRC", 7, 1, 1, 1, 1)
        with pytest.raises(ValueError):
            MarketLock(Decimal("0.5"), 5, Decimal("0.2"), 3, Decimal("0.03"), FUND)
        assert (
            MarketLock(Decimal("0.25"), 1, Decimal("0.2"), 3, Decimal("0.03"), FUND).name
            == "market"
        )

    def test_coin_lock_parser_reads_both_kinds_in_order(self) -> None:
        got = select.coin_locks([UP_BODY, RSI_BODY], "x")
        assert got == (UP, RSI)
        with pytest.raises(PlaybookConfigError, match="full_ride"):
            select.coin_locks([UP_BODY], "x", full_ride=False)
        with pytest.raises(PlaybookConfigError, match="모르는 꼴"):
            select.coin_locks([{**UP_BODY, "kind": "moon"}], "x")
        with pytest.raises(PlaybookConfigError, match="모르는 칸"):
            select.coin_locks([{**UP_BODY, "rsi_max": "9"}], "x")
        with pytest.raises(PlaybookConfigError, match="겹친다"):
            select.coin_locks([UP_BODY, UP_BODY], "x")
        with pytest.raises(PlaybookConfigError, match="true"):
            select.coin_locks([{**UP_BODY, "first_on": "false"}], "x")
        with pytest.raises(ValueError):
            CoinRsiLock("r", Decimal("0.5"), 1, Timeframe.H4, 9, Decimal(22))  # 4H 봉을 1H 로 못 봄
        with pytest.raises(ValueError):
            CoinFundingLock("market", Decimal("0.5"), 1, 3, Decimal("0.07"), 12, "SRC")  # 예약어


UP_BODY: dict[str, Any] = {
    "name": "up",
    "kind": "funding_up",
    "frac": "0.5",
    "check_hours": 1,
    "first_on": True,
    "ret_hours": 3,
    "ret_min": "0.07",
    "fund_hours": 12,
    "fund_source": "SRC",
}
RSI_BODY: dict[str, Any] = {
    "name": "rsi",
    "kind": "rsi_low",
    "frac": "0.5",
    "check_hours": 4,
    "first_on": False,
    "rsi_timeframe": "4h",
    "rsi_period": 9,
    "rsi_max": "22",
}
UP = CoinFundingLock("up", Decimal("0.5"), 1, 3, Decimal("0.07"), 12, "SRC", True)
RSI = CoinRsiLock("rsi", Decimal("0.5"), 4, Timeframe.H4, 9, Decimal(22), False)


# ── 원장 · 저장 · 주문 이름 ─────────────────────────────────────────────────────────────


def _part(rule: str = "market", **over: Any) -> LockPart:
    base: dict[str, Any] = {
        "rule": rule,
        "at": UTC0 + H,
        "price": Decimal(95),
        "share": Decimal("0.5"),
        "frac": Decimal("0.5"),
    }
    base.update(over)
    return LockPart(**base)


def _short(**over: Any) -> TradeRecord:
    base: dict[str, Any] = {
        "trade_id": "aaaaaaaa1111",
        "playbook": "lockleg@0",
        "actor": Actor.SYSTEM,
        "direction": Direction.SHORT,
        "placed_at": UTC0,
        "opened_at": UTC0,
        "entry": Decimal(100),
        "planned_stop": Decimal(120),
        "planned_first": Decimal(1),
        "planned_target": Decimal(1),
        "outcome": Outcome.OPEN,
        "leverage": Decimal(2),
        "contracts": 10,
    }
    base.update(over)
    return TradeRecord(**base)


class TestLedgerAndNames:
    def test_locks_shrink_the_held_exposure_and_a_stop_after_them_is_a_stop(self) -> None:
        one = _short(locks=(_part(),))
        two = _short(locks=(_part(), _part("up", frac=Decimal("0.25"), price=Decimal(90))))
        assert one.held_exposure == Decimal(1) and two.held_exposure == Decimal("0.5")
        assert _short().held_exposure == Decimal(2)
        assert stop_outcome(one) is Outcome.STOP_LOSS
        assert stop_outcome(_short(half_at=UTC0, half_by=HalfBy.SIGNAL)) is Outcome.HALF_BREAKEVEN
        # 손익: 줄마다 그 몫은 그 값 · 나머지는 청산가 — 0.5 x 95 + 0.25 x 90 + 0.25 x 105
        done = two.closed(at=UTC0 + 2 * H, price=Decimal(105), outcome=Outcome.STOP_LOSS)
        assert done.exit_average == Decimal("96.25") and done.locks == two.locks
        assert one.average_with(Decimal(105)) == Decimal(100)

    def test_lock_rows_round_trip_through_the_add_blob(self) -> None:
        rec = _short(
            locks=(
                _part(sent=True, contracts=5, fill=Decimal(9), frac=Decimal("0.5")),
                _part("rsi", frac=Decimal(0), skipped="small"),
            )
        )
        blob = add_to_json(rec)
        assert blob is not None and len(blob["locks"]) == 2
        back = add_from_json(blob)
        assert back["locks"] == rec.locks and back["add_at"] is None
        assert add_to_json(_short()) is None  # 판정 · 집행이 없으면 예전처럼 NULL

    def test_lock_order_reduces_and_is_named_per_row_not_as_an_exit(self) -> None:
        order = lock_order(_short(), COIN, 5, run="abcdef", attempt=0, part=2)
        assert order.order_kind is OrderKind.CLOSE and order.quantity == Decimal(5)
        assert order.idempotency_key == lock_key("aaaaaaaa1111", "abcdef", 0, part=2)
        assert lock_key("aaaaaaaa1111", "abcdef", 0, part=0) != order.idempotency_key
        assert gate_text(order.idempotency_key).endswith("-lock2-0")  # 접히지 않는다(30 자 안)
        assert LOCK_KIND not in EXIT_KINDS  # 대조가 "이 몫은 나갔다" 로 읽지 않게
        with pytest.raises(ValueError):
            lock_order(_short(), COIN, 0)

    def test_funding_weight_subtracts_only_the_sold_lock_contracts(self) -> None:
        rec = _short(locks=(_part(contracts=4, at=UTC0), _part("up", contracts=2, at=UTC0 + 2 * H)))
        assert funding_weight(rec, UTC0 + H) == 6  # 둘째 줄은 그 뒤에 팔았다
        assert funding_weight(rec, UTC0 + 3 * H) == 4
        assert funding_weight(_short(locks=(_part(at=UTC0),)), UTC0 + H) == 10  # 아직 안 팜


# ── 세션 기록(봉인 급전 · 5m 걸음) ──────────────────────────────────────────────────────

START = datetime(2026, 1, 7, tzinfo=UTC)
ENTRY_AT = datetime(2026, 1, 8, 5, tzinfo=UTC)  # 기록 시각 · 체결 = 05:05
ONSET = datetime(2026, 1, 8, 10, tzinfo=UTC)


def _bar(
    ts: datetime, o: Decimal, h: Decimal, low: Decimal, c: Decimal, frame: Timeframe
) -> Candle:
    return Candle(
        instrument=COIN,
        timeframe=frame,
        ts=ts,
        open=o,
        high=h,
        low=low,
        close=c,
        volume=Decimal(1),
    )


def _book(rule: MarketLock | None, coins: tuple[CoinLock, ...] = ()) -> Playbook:
    return Playbook(
        playbook_id="lockleg",
        version="0",
        market_groups=(MarketGroup.COIN,),
        timeframe=Timeframe.H1,
        regimes=(),
        primary_family=Family.MOMENTUM,
        setups=(),
        hold_through_turn=True,
        full_ride=True,
        stop_mode="touch",
        market_lock=rule,
        coin_locks=coins,
    )


def _ranks(value: str = "0.05") -> tuple[tuple[datetime, Decimal | None], ...]:
    return tuple((START + 8 * H * k, Decimal(value)) for k in range(20))


def _ref(rise_at: datetime | None = ONSET) -> dict[datetime, Decimal]:
    """기준 1H 종가 100 · `rise_at` 부터 104(그 시각에 앞 3 시간 +4% 가 처음 켜진다)."""
    out: dict[datetime, Decimal] = {}
    for k in range(120):
        at = START + H * k
        out[at] = Decimal(104) if rise_at is not None and at >= rise_at else Decimal(100)
    return out


def _session(
    closes: dict[datetime, str],
    *,
    rule: MarketLock | None = RULE,
    coins: tuple[CoinLock, ...] = (),
    funding: tuple[tuple[datetime, Decimal], ...] | None = None,
    stop: str = "700",
    ranks: tuple[tuple[datetime, Decimal | None], ...] | None = None,
    ref: dict[datetime, Decimal] | None = None,
) -> Session:
    """시간마다 시가 = 앞 종가 · 고저 = 시 · 종 ± 1 · 종가 = `closes`(키 = 그 시간 봉 시작).

    4H 봉은 1H 를 접은 것(RSI 잠그기용) · `funding` 은 그 코인 정산 펀딩(코인 펀딩 잠그기용).
    """
    fives: list[Candle] = []
    ones: list[Candle] = []
    prev = Decimal(500)
    for k in range(80):
        t = START + H * k
        close = Decimal(closes.get(t, str(prev)))
        high, low = max(prev, close) + 1, min(prev, close) - 1
        ones.append(_bar(t, prev, high, low, close, Timeframe.H1))
        fives += [_bar(t + M5 * j, prev, high, low, close, Timeframe.M5) for j in range(12)]
        prev = close
    fours = [
        _bar(
            group[0].ts,
            group[0].open,
            max(b.high for b in group),
            min(b.low for b in group),
            group[-1].close,
            Timeframe.H4,
        )
        for group in (ones[g : g + 4] for g in range(0, len(ones), 4))
    ]
    session = Session(
        instrument=COIN,
        playbooks=(_book(rule, coins),),
        feed=SealedFeed(
            {Timeframe.M5: fives, Timeframe.H1: ones, Timeframe.H4: fours},
            Seal(start=ENTRY_AT, end=START + H * 76),
        ),
        ledger=Ledger(seed_cash=Decimal(10_000)),
    )
    session.coin_funding = funding
    session.market_lock_ranks = {FUND.table_market: _ranks() if ranks is None else ranks}
    session.market_lock_ref = _ref() if ref is None else ref
    record = TradeRecord(
        trade_id="t-lock",
        playbook=_book(rule, coins).attribution,
        actor=Actor.SYSTEM,
        direction=Direction.SHORT,
        placed_at=ENTRY_AT,
        opened_at=ENTRY_AT,
        entry=Decimal(500),
        planned_stop=Decimal(stop),
        planned_target=Decimal(1),
        planned_first=Decimal(1),
        outcome=Outcome.OPEN,
        cost_pct=Decimal("0.0015"),
    )
    session.ledger.add(record)
    session._open = record  # pyright: ignore[reportPrivateUsage]
    return session


def _walk(session: Session) -> TradeRecord:
    for _ in range(10_000):
        if session.finished:
            break
        session.step()
    (record,) = session.ledger.records
    return record


class TestSessionRecord:
    def test_first_turn_on_in_profit_records_half_at_the_check_close(self) -> None:
        # 점검 시각 ONSET 에 닫힌 1H 봉(ONSET-1h 시작) 종가 490 < 진입 500 → 이익 중
        got = _walk(_session({ONSET - H: "490"}))
        (part,) = got.locks
        assert part.rule == "market" and part.at == ONSET and part.price == Decimal(490)
        assert part.share == Decimal("0.5") and part.frac == Decimal("0.5")
        assert got.half_at is None  # 반익 칸은 안 쓴다
        assert got.planned_stop == Decimal(700)  # 손절은 그대로(반익반본이 아니다)
        assert got.outcome is Outcome.OPEN

    def test_a_loss_at_the_onset_is_not_eligible_and_later_hours_are_not_first(self) -> None:
        session = _session({ONSET - H: "510", ONSET: "480"})
        got = _walk(session)
        assert got.locks == ()
        assert session.funnel.get("lock:market:checked", 0) >= 1  # 뒤 점검은 이익 · "앞에도 켜짐"

    def test_on_at_the_fill_is_not_a_first_turn_on(self) -> None:
        # 체결(05:05) 전부터 켜져 있었다 — 첫 점검(06:00)의 앞 점검 = 체결 시각도 켜짐
        got = _walk(_session({ONSET - H: "490"}, ref=_ref(rise_at=ENTRY_AT - H)))
        assert got.locks == ()

    def test_unknown_ranks_lock_nothing_and_are_counted_once(self) -> None:
        session = _session({ONSET - H: "490"}, ranks=())
        got = _walk(session)
        assert got.locks == ()
        # 이익 중인 점검마다 한 번씩(같은 점검을 다시 봐도 한 번)
        assert session.funnel.get("lock:market:unknown:funding", 0) >= 1
        assert session.lock_waiting is None  # 봉인 판 — 다시 보기 없음

    def test_retrying_session_keeps_the_unknown_check_waiting(self) -> None:
        session = _session({ONSET - H: "490"}, ranks=())
        session.lock_retry = True
        _walk(session)
        assert session.lock_waiting is not None
        session.lock_give_up(session.lock_waiting)
        assert session.lock_waiting is None

    def test_a_stop_after_the_lock_is_a_plain_stop(self) -> None:
        got = _walk(_session({ONSET - H: "490", ONSET + H: "530"}, stop="520"))
        assert len(got.locks) == 1 and got.outcome is Outcome.STOP_LOSS

    def test_frozen_book_writes_nothing(self) -> None:
        got = _walk(_session({ONSET - H: "490"}, rule=None))
        assert got.locks == ()


NEG = tuple((START + 4 * H * k, Decimal("-0.01")) for k in range(30))
"""코인 정산 펀딩 — 4 시간마다 음수(숏 쏠림)."""
SURGE = {**{ONSET - H * k: "440" for k in range(2, 8)}, ONSET - H: "480"}
"""ONSET 에 닫힌 1H 종가 480 = 3 시간 앞 440 의 +9%(코인 앞 수익 ≥ 7% 처음 켜짐 · 진입 아래)."""


class TestCoinLocks:
    def test_coin_funding_lock_fires_on_its_first_turn_on(self) -> None:
        got = _walk(_session(SURGE, rule=None, coins=(UP,), funding=NEG))
        (part,) = got.locks
        assert part.rule == "up" and part.at == ONSET and part.price == Decimal(480)
        assert part.frac == Decimal("0.5")

    def test_positive_coin_funding_is_off_and_unknown_funding_is_counted(self) -> None:
        pos = tuple((at, Decimal("0.01")) for at, _v in NEG)
        assert _walk(_session(SURGE, rule=None, coins=(UP,), funding=pos)).locks == ()
        blind = _session(SURGE, rule=None, coins=(UP,), funding=None)
        assert _walk(blind).locks == ()
        assert blind.funnel.get("lock:up:unknown:funding", 0) >= 1

    def test_same_check_runs_market_then_coin_on_the_remaining_share(self) -> None:
        got = _walk(_session(SURGE, coins=(UP,), funding=NEG))
        assert [(p.rule, p.at, p.frac) for p in got.locks] == [
            ("market", ONSET, Decimal("0.5")),
            ("up", ONSET, Decimal("0.25")),
        ]

    def test_rsi_lock_fires_on_the_first_known_four_hour_check_without_a_turn_on(self) -> None:
        # 진입 뒤 1 시간마다 1 씩 내린다 — 오른 봉이 없어 RSI 0(문턱 22 아래). 4H 봉이 기간(9)을
        # 넘는 첫 점검은 16 시(08 · 12 시는 봉 모자람 = 모름) · 앞 점검은 안 본다(켜진 첫 점검)
        falling = {ENTRY_AT + H * k: str(499 - k) for k in range(40)}
        session = _session(falling, rule=None, coins=(RSI,))
        got = _walk(session)
        (part,) = got.locks
        assert part.rule == "rsi" and part.at == datetime(2026, 1, 8, 16, tzinfo=UTC)
        assert session.funnel.get("lock:rsi:unknown:rsi") == 2

    def test_rsi_lock_is_off_when_the_coin_is_not_oversold(self) -> None:
        # 4H 마다 505 · 495 를 오간다(진입 전부터) — RSI 가 가운데라 꺼짐 · 495 점검은 이익 중
        wavy = {START + H * k: ("505" if (k // 4) % 2 == 0 else "495") for k in range(80)}
        assert _walk(_session(wavy, rule=None, coins=(RSI,))).locks == ()

    def test_each_rule_fires_once_on_the_remaining_share_and_then_nothing_is_due(self) -> None:
        # 내리는 길 — 10 시 시장 잠그기(처음 켜짐) → 16 시 RSI(남은 절반의 절반 = 처음의 1/4)
        falling = {ENTRY_AT + H * k: str(499 - k) for k in range(40)}
        session = _session(falling, coins=(RSI,))
        assert session.lock_due()
        rec = _walk(session)
        assert [(p.rule, p.at.hour, p.frac) for p in rec.locks] == [
            ("market", 10, Decimal("0.5")),
            ("rsi", 16, Decimal("0.25")),
        ]
        assert not session.lock_due()


class TestCoinFormulas:
    def test_funding_mean_window_and_rows_are_normalized_by_spacing(self) -> None:
        rows = ((UTC0, Decimal("0.0001")), (UTC0 + 4 * H, Decimal("0.0001")))
        norm = normalized_rows(rows)
        assert [v for _at, v in norm] == [Decimal("0.0200"), Decimal("0.0200")]  # 4h → 8h 기준 x2
        assert funding_mean(norm, UTC0 + 4 * H, 4) == Decimal("0.0200")
        assert funding_mean(norm, UTC0 + 3 * H, 2) is None  # 창 안 정산 없음 = 모름

    def test_coin_funding_state_needs_both_and_skips_funding_when_price_is_low(self) -> None:
        closes = {UTC0 + 3 * H: Decimal(107), UTC0: Decimal(100)}
        assert coin_funding_state(UP, closes, NEG, UTC0 + 3 * H) == (None, "funding")  # 창 안 없음
        neg = ((UTC0 + 2 * H, Decimal("-0.01")),)
        assert coin_funding_state(UP, closes, neg, UTC0 + 3 * H) == (True, "")
        low = {UTC0 + 3 * H: Decimal(105), UTC0: Decimal(100)}
        assert coin_funding_state(UP, low, None, UTC0 + 3 * H) == (False, "")
        assert coin_funding_state(UP, closes, None, UTC0 + 3 * H) == (None, "funding")
        assert coin_funding_state(UP, {}, neg, UTC0 + 3 * H) == (None, "bars")

    def test_rsi_state_needs_the_bar_that_ends_at_the_check(self) -> None:
        rows = [
            _bar(
                UTC0 + 4 * H * k, Decimal(0), Decimal(0), Decimal(0), Decimal(100 - k), Timeframe.H4
            )
            for k in range(12)
        ]
        end = rows[-1].ts + 4 * H
        assert coin_rsi_state(RSI, rows, end) == (True, "")
        assert coin_rsi_state(RSI, rows, end + 4 * H) == (None, "bars")  # 그 시각 봉 없음
        assert coin_rsi_state(RSI, rows[:5], rows[4].ts + 4 * H) == (None, "rsi")  # 봉 모자람
        assert last_rsi([Decimal(1)] * 3, 9) is None


class _FakeFunding:
    def __init__(self, rows: list[tuple[datetime, Decimal]]) -> None:
        self.rows = rows
        self.calls = 0

    async def funding_history(
        self, symbol: str, start: datetime, end: datetime
    ) -> list[tuple[datetime, Decimal]]:
        assert symbol == "AAAUSDT"
        self.calls += 1
        return [row for row in self.rows if start <= row[0] <= end]

    async def aclose(self) -> None:
        return None


class TestCoinFundingReader:
    def test_reads_once_per_check_and_waits_for_a_due_settlement(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        fake = _FakeFunding([(UTC0 + 8 * H * k, Decimal("-0.0001")) for k in range(4)])

        def source(*, pace_s: float = 0.0) -> _FakeFunding:
            del pace_s
            return fake

        monkeypatch.setattr(lr, "universe_source", source)
        lr._COIN_FUNDING.clear()  # pyright: ignore[reportPrivateUsage]
        lr._COIN_FUNDING_MISS.clear()  # pyright: ignore[reportPrivateUsage]
        at = UTC0 + 24 * H
        got = asyncio.run(lr.coin_funding_now("BINANCE", "AAA_USDT", at, 48))
        assert got is not None and got[-1] == (UTC0 + 24 * H, Decimal("-0.0100"))
        asyncio.run(lr.coin_funding_now("BINANCE", "AAA_USDT", at, 48))
        assert fake.calls == 1  # 같은 점검은 한 번만 묻는다
        # 다음 정산(32 시)이 지났는데 원천에 아직 없다 — 모름(잠깐 뒤 다시)
        late = UTC0 + 33 * H
        assert asyncio.run(lr.coin_funding_now("BINANCE", "AAA_USDT", late, 48)) is None
        with pytest.raises(ValueError):
            asyncio.run(lr.coin_funding_now("MOON", "AAA_USDT", at, 48))


# ── 러너 집행 ───────────────────────────────────────────────────────────────────────────


class ShortExchange:
    """숏 포지션 하나를 든 가짜 거래소 — 줄이기 주문은 크기를 0 쪽으로 줄인다."""

    def __init__(self, size: int) -> None:
        self.size = size  # 숏 = 음수
        self.closes: list[tuple[int, str]] = []
        self.history: list[dict[str, str]] = []
        self.refuse = False

    async def position_snapshot(self, instrument: Instrument) -> dict[str, str]:
        del instrument
        return {"size": str(self.size), "leverage": "4"}

    async def recent_orders(self, instrument: Instrument) -> list[dict[str, str]]:
        del instrument
        return list(self.history)

    async def submit_order(self, order: Any) -> Any:
        if self.refuse:
            raise RuntimeError("REDUCE_ONLY_FAIL")
        qty = int(order.quantity)
        assert order.order_kind is OrderKind.CLOSE
        self.closes.append((qty, order.idempotency_key))
        self.size += qty
        return SimpleNamespace(
            status=OrderStatus.FILLED,
            broker_order_id="c1",
            filled_quantity=Decimal(qty),
            average_price=Decimal(95),
        )


def _hush(*args: Any, **kwargs: Any) -> None:
    del args, kwargs


class _Runner(LiveRunner):
    """확정 집행만 도는 러너 — 거래소 · 원장 · 세션 자리만 붙인다."""

    def __init__(self, exch: ShortExchange, ledger: Ledger, *, shared: bool = False) -> None:
        self._orders = cast("Any", exch)
        book = SimpleNamespace(share_same_side=shared)
        self._session = cast(
            "Any", SimpleNamespace(instrument=COIN, ledger=ledger, playbooks=(book,))
        )
        self.observe_only = False
        self.orders = 0
        self.failures = 0
        self.last_error = ""
        self.events: list[tuple[str, str]] = []
        self._run_key = "abcdef"
        self._lock_retry_at = None
        self._lock_tries = {}
        self._lock_sent_mono = {}
        self._log = cast("Any", SimpleNamespace(error=_hush, info=_hush, warning=_hush))

    def _fired(self, name: str, detail: str) -> None:  # pyright: ignore[reportIncompatibleMethodOverride]
        self.events.append((name, detail))

    async def _note_order(self, *a: Any, **k: Any) -> None:  # pyright: ignore[reportIncompatibleMethodOverride]
        del a, k

    async def _persist(self) -> None:  # pyright: ignore[reportIncompatibleMethodOverride]
        return None


def _locked(*parts: LockPart, **over: Any) -> TradeRecord:
    return _short(locks=parts or (_part(price=Decimal(96)),), **over)


def _runner(rec: TradeRecord, size: int, *, shared: bool = False) -> tuple[_Runner, ShortExchange]:
    led = Ledger()
    led.add(rec)
    exch = ShortExchange(size)
    return _Runner(exch, led, shared=shared), exch


def _rec(run: _Runner) -> TradeRecord:
    (rec,) = run._session.ledger.records  # pyright: ignore[reportPrivateUsage]
    return rec


class TestRunnerSellsHalf:
    def test_single_board_sells_half_of_the_first_contracts(self) -> None:
        run, exch = _runner(_locked(contracts=11, add_contracts=4), -15)
        asyncio.run(run._apply_lock())  # pyright: ignore[reportPrivateUsage]
        assert [qty for qty, _key in exch.closes] == [
            5
        ]  # 처음 11 의 절반(내림) · 불타기 몫은 안 판다
        (part,) = _rec(run).locks
        assert part.sent and part.contracts == 5 and part.fill == Decimal(95)
        assert part.price == Decimal(96)  # 원장 손익 값은 점검 시각 종가 그대로
        assert part.frac == Decimal(5) / Decimal(11)  # 몫은 판 계약 ÷ 처음 계약(거래소와 같게)
        assert exch.size == -10
        asyncio.run(run._apply_lock())  # pyright: ignore[reportPrivateUsage]
        assert len(exch.closes) == 1  # 한 번뿐

    def test_share_board_counts_the_sold_contracts_off_the_share(self) -> None:
        run, exch = _runner(_locked(contracts=7), -7, shared=True)
        assert run._share_contracts(_rec(run)) == 7  # pyright: ignore[reportPrivateUsage]
        asyncio.run(run._apply_lock())  # pyright: ignore[reportPrivateUsage]
        assert [qty for qty, _key in exch.closes] == [3]
        assert run._share_contracts(_rec(run)) == 4  # pyright: ignore[reportPrivateUsage]

    def test_gone_position_skips_the_row_with_no_share(self) -> None:
        run, exch = _runner(_locked(), 0)
        asyncio.run(run._apply_lock())  # pyright: ignore[reportPrivateUsage]
        (part,) = _rec(run).locks
        assert part.skipped is not None and part.frac == 0 and part.contracts == 0
        assert exch.closes == [] and run.events[-1][0] == "market_lock_undone"
        asyncio.run(run._apply_lock())  # pyright: ignore[reportPrivateUsage]
        assert exch.closes == []  # 건너뛴 줄은 다시 안 낸다(매매마다 한 번)

    def test_sent_lock_is_recovered_from_history_without_resending(self) -> None:
        run, exch = _runner(_locked(_part(sent=True)), -10)
        text = gate_text(lock_key("aaaaaaaa1111", "abcdef", 0, part=0))
        exch.history = [{"text": text, "size": "5", "left": "0", "fill_price": "94"}]
        asyncio.run(run._apply_lock())  # pyright: ignore[reportPrivateUsage]
        (part,) = _rec(run).locks
        assert exch.closes == [] and part.contracts == 5 and part.fill == Decimal(94)

    def test_refused_orders_retry_then_undo(self) -> None:
        run, exch = _runner(_locked(), -10)
        exch.refuse = True
        asyncio.run(run._apply_lock())  # pyright: ignore[reportPrivateUsage]
        assert _rec(run).locks[0].sent and run._lock_retry_at is not None  # pyright: ignore[reportPrivateUsage]
        for _ in range(LOCK_GIVE_UP_TRIES):
            run._lock_sent_mono.clear()  # pyright: ignore[reportPrivateUsage]
            asyncio.run(run._apply_lock())  # pyright: ignore[reportPrivateUsage]
        part = _rec(run).locks[0]
        assert part.skipped is not None and part.frac == 0  # 거듭 체결 0 — 그 줄의 몫을 거둔다

    def test_rows_sell_in_order_from_the_remaining_first_contracts(self) -> None:
        # 처음 11: 시장 0.5 → 5 · 코인 0.5 → 남은 6 의 3 · 셋째 0.5 → 남은 3 의 1
        rows = (_part(), _part("up", frac=Decimal("0.25")), _part("rsi", frac=Decimal("0.125")))
        run, exch = _runner(_locked(*rows, contracts=11, add_contracts=4), -15)
        asyncio.run(run._apply_lock())  # pyright: ignore[reportPrivateUsage]
        assert [qty for qty, _key in exch.closes] == [5, 3, 1]
        assert [key.split(":")[-2] for _q, key in exch.closes] == ["lock0", "lock1", "lock2"]
        got = _rec(run).locks
        assert [p.contracts for p in got] == [5, 3, 1]
        assert [p.frac for p in got] == [Decimal(5) / 11, Decimal(3) / 11, Decimal(1) / 11]
        assert exch.size == -6  # 불타기 4 는 그대로

    def test_a_row_too_small_to_split_is_skipped_and_the_rest_still_sell(self) -> None:
        # 처음 3: 시장 0.5 → 1 · 코인 0.5 → 남은 2 의 1 · 셋째 0.5 → 남은 1 의 0 → 건너뜀
        rows = (_part(), _part("up", frac=Decimal("0.25")), _part("rsi", frac=Decimal("0.125")))
        run, exch = _runner(_locked(*rows, contracts=3), -3)
        asyncio.run(run._apply_lock())  # pyright: ignore[reportPrivateUsage]
        assert [qty for qty, _key in exch.closes] == [1, 1]
        got = _rec(run).locks
        assert got[2].skipped is not None and got[2].frac == 0 and got[2].contracts == 0
        assert exch.size == -1


# ── 정산 펀딩 작업 ──────────────────────────────────────────────────────────────────────


class FakeSource:
    def __init__(self, rows: dict[str, list[tuple[datetime, Decimal]]], *, fail: str = "") -> None:
        self.rows = rows
        self.fail = fail
        self.calls = 0

    async def funding_symbols(self) -> tuple[str, ...]:
        return tuple(sorted(self.rows))

    async def funding_excluded(self) -> tuple[str, ...]:
        return ("IDXUSDT",)

    async def funding_history(
        self, symbol: str, start: datetime, end: datetime
    ) -> list[tuple[datetime, Decimal]]:
        self.calls += 1
        if symbol == self.fail:
            raise RuntimeError("down")
        return [(at, r) for at, r in self.rows[symbol] if start <= at <= end]


class FakeArchive:
    def __init__(self, files: dict[tuple[str, int, int], list[Any]]) -> None:
        self.files = files

    async def symbols(self) -> tuple[str, ...]:
        return ("AUSDT", "DEADUSDT", "IDXUSDT")

    async def month(self, symbol: str, year: int, month: int) -> list[Any] | None:
        return self.files.get((symbol, year, month))


class MemStore:
    def __init__(self) -> None:
        self.data: dict[datetime, tuple[Decimal | None, int]] = {}

    async def settled(self, market: str, start: datetime, end: datetime) -> set[datetime]:
        del market
        return {t for t in self.data if start <= t <= end}

    async def rows(self, market: str, start: datetime, end: datetime) -> list[Any]:
        del market
        return sorted((t, *v) for t, v in self.data.items() if start <= t <= end)

    async def add(self, market: str, rows: Any) -> None:
        del market
        for t, m, n in rows:
            self.data.setdefault(t, (m, n))


JOB_RULE = FundingRankRule("SRC", 8, 1, 1, 3, 1)
NOW = datetime(2026, 3, 2, 1, 30, tzinfo=UTC)  # 2 월은 끝난 지 하루 — 아카이브 늦음 0 일로 본다


class TestFundingJob:
    def test_grid_and_interval(self) -> None:
        got = settle_grid(datetime(2026, 1, 1, 5, tzinfo=UTC), datetime(2026, 1, 2, tzinfo=UTC), 8)
        assert got[0] == datetime(2026, 1, 1, 8, tzinfo=UTC) and len(got) == 3
        assert interval_of(UTC0 - 4 * H, UTC0, UTC0 + 4 * H, 8) == 4
        assert interval_of(UTC0 - 16 * H, UTC0, UTC0 + 8 * H, 8) == 8  # 앞 차가 구멍이면 다음 차
        assert interval_of(None, UTC0, None, 8) == 8

    def _fapi(self) -> dict[str, list[tuple[datetime, Decimal]]]:
        """3 월 첫 정산들 — A 는 8 시간 계약 · B 는 4 시간 계약(앞 정산과의 차 4 시간)."""
        march = datetime(2026, 3, 1, tzinfo=UTC)
        a = [(march - 8 * H + 8 * H * k, Decimal("0.0001")) for k in range(5)]
        b = [(march - 4 * H + 4 * H * k, Decimal("0.0002")) for k in range(8)]
        return {"AUSDT": a, "BUSDT": b}

    def test_finished_months_come_from_the_archive_and_the_rest_from_the_api(self) -> None:
        feb = [
            (datetime(2026, 2, 26, tzinfo=UTC) + 8 * H * k, Decimal("0.0003"), Decimal(8))
            for k in range(9)
        ]
        dead = [(at, Decimal("0.0009"), Decimal(4)) for at, _r, _h in feb]  # 폐지 심볼 · 4 시간 칸
        archive = FakeArchive({("AUSDT", 2026, 2): feb, ("DEADUSDT", 2026, 2): dead})
        store = MemStore()
        source = FakeSource(self._fapi())
        cfg = FundingJobConfig(pace_s=0, settle_s=0, extra_days=0, archive_lag_days=0)
        out = asyncio.run(
            run_funding_settles(store, source, JOB_RULE, now=NOW, cfg=cfg, archive=archive)
        )
        assert out.action == "computed"
        feb_row = store.data[datetime(2026, 2, 28, tzinfo=UTC)]
        # 2 월: A 0.03% · DEAD 0.09 x 2 = 0.18% → 가운데값 0.105(지수 심볼은 빼고 폐지 심볼은 든다)
        assert feb_row[1] == 2 and float(feb_row[0] or 0) == pytest.approx(0.105)
        march = store.data[datetime(2026, 3, 1, 0, tzinfo=UTC)]
        # 3 월(아카이브 없음 → 공개 API): A 0.01% · B 0.02 x 2 = 0.04% → 가운데값 0.025
        assert march[1] == 2 and float(march[0] or 0) == pytest.approx(0.025)

    def test_a_failed_symbol_writes_nothing(self) -> None:
        store = MemStore()
        source = FakeSource(self._fapi(), fail="BUSDT")
        # 다시 받기 사이 쉼은 0 초로(T1171 — 쉼 · 바퀴는 tests/test_funding_job_retry.py 가 본다)
        cfg = FundingJobConfig(pace_s=0, settle_s=0, extra_days=0, fail_wait_s=0)
        out = asyncio.run(run_funding_settles(store, source, JOB_RULE, now=NOW, cfg=cfg))
        assert out.action == "skipped" and out.failed == 1 and store.data == {}

    def test_a_thin_newest_settlement_is_deferred(self) -> None:
        rows = self._fapi()
        latest = datetime(2026, 3, 2, 0, tzinfo=UTC)
        rows["BUSDT"] = [(at, r) for at, r in rows["BUSDT"] if at < latest]  # B 가 아직 안 적었다
        store = MemStore()
        cfg = FundingJobConfig(pace_s=0, settle_s=0, extra_days=0)
        out = asyncio.run(run_funding_settles(store, FakeSource(rows), JOB_RULE, now=NOW, cfg=cfg))
        assert out.deferred == latest and latest not in store.data
        assert datetime(2026, 3, 1, 16, tzinfo=UTC) in store.data


class TestRunnerRanks:
    def test_ranks_are_read_once_per_settlement_and_a_missing_newest_row_is_retried_later(
        self,
    ) -> None:
        from updown.orchestration.walkforward import live_runner

        calls: list[datetime] = []
        rows = [(UTC0 + 8 * H * k, Decimal(k), 5) for k in range(6)]

        async def read(market: str, start: datetime, end: datetime) -> Any:
            del market, start
            calls.append(end)
            return [row for row in rows if row[0] <= end]

        live_runner.set_funding_rows_reader(read)
        try:
            rule = FundingRankRule("SRC", 8, 1, 1, 10, 1)
            at = UTC0 + 40 * H + 30 * timedelta(minutes=1)  # 16 시 정산 칸 · 줄 있음
            got = asyncio.run(live_runner.lock_ranks_now(rule, at))
            assert got is not None and got[-1][0] == UTC0 + 40 * H
            asyncio.run(live_runner.lock_ranks_now(rule, at))
            assert len(calls) == 1  # 같은 정산 칸 — 다시 안 묻는다
            later = UTC0 + 48 * H + timedelta(minutes=1)  # 다음 정산 줄은 아직 없다
            asyncio.run(live_runner.lock_ranks_now(rule, later))
            asyncio.run(live_runner.lock_ranks_now(rule, later))
            assert len(calls) == 2  # 없음을 잠깐 기억 — 판마다 DB 에 안 묻는다
        finally:
            live_runner.set_funding_rows_reader(None)
        assert asyncio.run(live_runner.lock_ranks_now(rule, at)) is None  # 읽개 없음 = 모름


class TestArchiveParsing:
    def test_zip_rows_are_rounded_to_the_minute_and_keep_the_interval(self) -> None:
        import io
        import zipfile

        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as packed:
            packed.writestr(
                "A-fundingRate-2026-02.csv",
                "calc_time,funding_interval_hours,last_funding_rate\n"
                "1769904000005,4,0.00010000\n1769918400000,,-0.00020000\n",
            )
        rows = parse_month_zip(buf.getvalue())
        assert rows[0] == (datetime(2026, 2, 1, tzinfo=UTC), Decimal("0.00010000"), Decimal(4))
        assert rows[1][2] is None

    def test_listing_reads_prefixes_and_the_next_marker(self) -> None:
        xml = (
            "<ListBucketResult><IsTruncated>true</IsTruncated><NextMarker>m1</NextMarker>"
            "<CommonPrefixes><Prefix>data/futures/um/monthly/fundingRate/AUSDT/</Prefix>"
            "</CommonPrefixes></ListBucketResult>"
        )
        assert parse_prefixes(xml) == (["AUSDT"], "m1")
