"""같은 봉 차례 줄 — 준비(봉 받기 · 값 주입)는 줄 밖에서, 차례는 판정 · 주문만 쥔다 (T1199).

🔴 실서버 2026-12-05 00:00 UTC(4H 마감 걸음): 첫 차례 판이 줄을 쥔 채 준비에 24 초를 썼다(봉 받기
11.5 초 · 기준 국면 6.2 초 …). 뒤 다섯 판은 앞 판 기다림 시한(`wait_s` 8 초)이 지나 한꺼번에 풀려
**도착 차례**로 걸었다 — 12-04 ~ 05 의 4H 마감 줄 49 가운데 8 이 그렇게 무너졌다. 판정 + 주문은
가운데 0.06 초 · 최대 2 초였다.

지키는 것:

- 실제 `_one_step` → 실제 걸음 본체(`_walk_once`)에서 앞 차례 판의 준비가 `wait_s` 보다 길어도
  판정은 점수 차례다(준비 시간이 다른 판들이 같은 봉에 같이 걸어도).
- 차례를 쥔 시간 기록(`live_rank_turn_held`)은 판정 · 주문만 센다 — 준비는 구간 이름으로 남는다.
- 알리고 줄에 못 선 걸음(판정 미룸)은 알림을 거둬 다른 판이 그 판을 기다리지 않는다.
- 알린 판은 준비가 길어도 줄이 기다린다 · 알리지 않은 판은 예전처럼 `wait_s` 만.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from typing import Any

import pytest

from test_live_step_isolation import walker
from updown.analysis.playbook.types import SameBarRank
from updown.common.domain.candle import Candle
from updown.common.domain.instrument import AssetType, Currency, Instrument, Market, Timeframe
from updown.orchestration.walkforward import live_runner as lr
from updown.orchestration.walkforward import rank_turn

H = timedelta(hours=1)
TOP = datetime(2026, 12, 5, 0, tzinfo=UTC)
"""걸음 시각 = 4H · 1H 가 같이 닫힌 정시(실서버 사건과 같은 꼴)."""


@pytest.fixture(autouse=True)
def clean_queue() -> Any:
    rank_turn.reset()
    yield
    rank_turn.reset()


def _freeze(monkeypatch: pytest.MonkeyPatch, at: datetime) -> None:
    class Frozen(datetime):
        @classmethod
        def now(cls, tz: Any = None) -> Any:  # type: ignore[override]  # pyright: ignore[reportIncompatibleMethodOverride]
            return at if tz is None else at.astimezone(tz)

    monkeypatch.setattr(lr, "datetime", Frozen)


def _board(
    sym: str, ret: str, prep_s: float, wait_s: str, stepped: list[str], rows: list[Any]
) -> Any:
    """판 하나 — 실제 `_one_step` · `_walk_once` · 줄 · 점수 길(가짜는 거래소 조회와 단계 대역뿐).

    Args:
        sym: 종목.
        ret: 앞 N 봉 수익(점수) — 신호 봉 종가 = 100 x (1 + ret), 앞 봉 종가 = 100.
        prep_s: 판정 앞 준비(판정 축 봉 받기)에 걸리는 초.
        wait_s: 선언 `wait_s`.
        stepped: 판정(`Session.step`)이 불린 차례를 적는 곳.
        rows: 기록(`live_rank_turn_held` 등)을 적는 곳.
    """
    run, _calls = walker()
    inst = Instrument(Market.GATE, sym, sym, AssetType.COIN, Currency.USD)
    book = SimpleNamespace(
        playbook_id="leg_ranked",
        share_same_side=True,
        same_bar_rank=SameBarRank(Timeframe.H1, 2880, Decimal(wait_s)),
    )
    session = run._session  # pyright: ignore[reportPrivateUsage]
    session.instrument = inst
    session.playbooks = (book,)
    session.entry_legs = None
    session.auto = True

    def step() -> object:
        stepped.append(sym)
        return object()

    session.step = step
    px = Decimal(100) * (1 + Decimal(ret))
    signal = Candle(inst, Timeframe.H1, TOP - H, px, px, px, px, Decimal(1))

    def bars(frame: Timeframe) -> list[Candle]:
        del frame
        return [signal]

    def forming(frame: Timeframe) -> None:
        del frame

    run._feed = SimpleNamespace(  # type: ignore[assignment]  # pyright: ignore[reportPrivateUsage]
        entry=Timeframe.H1, judged=bars, pending=forming, observed=bars
    )

    async def candles(i: Any, f: Timeframe, a: datetime, b: datetime) -> list[Candle]:
        del i, b
        ref = Decimal(100)
        return [Candle(inst, f, a, ref, ref, ref, ref, Decimal(1))]

    async def funding(i: Any) -> None:
        del i

    run._quotes = SimpleNamespace(get_candles=candles, funding_rate=funding)  # type: ignore[assignment]  # pyright: ignore[reportPrivateUsage]

    async def slow_frames(*args: Any, **kwargs: Any) -> None:
        del args, kwargs
        await asyncio.sleep(prep_s)

    async def quiet(*args: Any, **kwargs: Any) -> None:
        del args, kwargs

    run._catch_up_decision_frames = slow_frames  # type: ignore[method-assign]  # pyright: ignore[reportPrivateUsage]
    for name in ("_inject_venue", "_inject_announcements", "_inject_market_lock"):
        setattr(run, name, quiet)

    def keep(ev: str, payload: dict[str, Any]) -> None:
        rows.append((sym, ev, payload))

    run._log = SimpleNamespace(info=keep, warning=keep, error=keep)  # type: ignore[assignment]  # pyright: ignore[reportPrivateUsage]
    run._stepping = asyncio.Lock()  # pyright: ignore[reportPrivateUsage]
    run.overlaps = 0
    return run


# 실서버 12-05 00:00 UTC 의 꼴: 점수가 가장 작은 판(첫 차례)의 준비가 가장 길다.
BOARDS = {
    "DOGE_USDT": ("-0.319", 0.6),
    "BTC_USDT": ("-0.293", 0.15),
    "XRP_USDT": ("-0.290", 0.2),
    "SOL_USDT": ("-0.208", 0.1),
    "ZEC_USDT": ("0.820", 0.05),
}
RANKED = ["DOGE_USDT", "BTC_USDT", "XRP_USDT", "SOL_USDT", "ZEC_USDT"]


def _walk_all(
    monkeypatch: pytest.MonkeyPatch, boards: dict[str, tuple[str, float]], wait_s: str
) -> tuple[list[str], list[Any], dict[str, Any]]:
    _freeze(monkeypatch, TOP + timedelta(seconds=1))
    stepped: list[str] = []
    rows: list[Any] = []
    runs = {s: _board(s, ret, prep, wait_s, stepped, rows) for s, (ret, prep) in boards.items()}
    for sym in runs:  # 앞 시간 걸음에서 적힌 자격(러너는 걸음마다 적는다)
        rank_turn.set_member(Market.GATE.value, sym, True)

    async def main() -> None:
        await asyncio.gather(*(run._one_step() for run in runs.values()))  # pyright: ignore[reportPrivateUsage]

    asyncio.run(main())
    return stepped, rows, runs


def test_a_slow_first_board_does_not_break_the_score_order(monkeypatch: pytest.MonkeyPatch) -> None:
    """앞 차례 판의 준비(0.6 초)가 `wait_s`(0.2 초)보다 길어도 판정은 점수 차례다.

    고치기 전: 첫 판이 준비를 쥔 채 줄 앞에 서 뒤 판들이 0.2 초 뒤 도착 차례로 걸었다
    (판정 차례 = 준비가 짧은 순 · 첫 판이 맨 뒤).
    """
    # raising=False — 고치기 전 코드(이 상수가 없음)에서도 돌려 깨지는 것을 본다
    monkeypatch.setattr(rank_turn, "ANNOUNCED_WAIT_S", 3.0, raising=False)
    stepped, rows, _runs = _walk_all(monkeypatch, BOARDS, "0.2")
    assert stepped == RANKED
    assert rank_turn.stats["ahead_timeout"] == 0 and rank_turn.stats["waited_out"] == 0
    assert rank_turn.stats["turns"] == 1 and rank_turn.stats["late"] == 0
    # 쥔 시간은 판정 · 주문뿐 — 준비(봉 받기)는 구간으로만 남는다
    held = {sym: p for sym, ev, p in rows if ev == "live_rank_turn_held"}
    assert set(held) == set(BOARDS)
    first = held["DOGE_USDT"]
    assert first["stages"]["catch_up_decision"] >= 550
    assert first["held_ms"] < 150, first
    assert all(p["held_ms"] < 150 for p in held.values()), held
    assert not [ev for _s, ev, _p in rows if ev == "live_rank_turn_failed"]


def test_announced_board_is_waited_for_only_up_to_the_cap(monkeypatch: pytest.MonkeyPatch) -> None:
    """알린 판의 준비가 상한(`ANNOUNCED_WAIT_S`)보다 길면 온 판끼리 점수 차례 · 그 판은 맨 뒤."""
    monkeypatch.setattr(rank_turn, "ANNOUNCED_WAIT_S", 0.4)
    boards = dict(BOARDS)
    boards["DOGE_USDT"] = ("-0.319", 1.0)
    stepped, _rows, _runs = _walk_all(monkeypatch, boards, "0.2")
    assert stepped == [*RANKED[1:], "DOGE_USDT"]
    assert rank_turn.stats["waited_out"] == 1 and rank_turn.stats["late"] == 1


def test_a_deferred_step_withdraws_its_announcement(monkeypatch: pytest.MonkeyPatch) -> None:
    """판정을 미룬 판(가격 축 뒤처짐)은 알림을 거둔다 — 다른 판은 상한까지 안 기다린다."""
    monkeypatch.setattr(rank_turn, "ANNOUNCED_WAIT_S", 5.0)
    _freeze(monkeypatch, TOP + timedelta(seconds=1))
    stepped: list[str] = []
    rows: list[Any] = []
    runs = {s: _board(s, ret, 0.05, "0.2", stepped, rows) for s, (ret, _p) in BOARDS.items()}
    lagging = runs["DOGE_USDT"]
    lagging.price_drift = lambda: "가격 축이 뒤처졌다"  # type: ignore[method-assign]
    for sym in runs:
        rank_turn.set_member(Market.GATE.value, sym, True)

    async def main() -> float:
        loop = asyncio.get_running_loop()
        t0 = loop.time()
        await asyncio.gather(*(run._one_step() for run in runs.values()))  # pyright: ignore[reportPrivateUsage]
        return loop.time() - t0

    took = asyncio.run(main())
    assert stepped == RANKED[1:]
    assert took < 1.0, took  # 미룬 판을 상한(5 초)까지 기다리지 않는다
    assert lagging._rank_plan is None  # pyright: ignore[reportPrivateUsage]


def test_queue_waits_for_announced_but_not_for_silent_members() -> None:
    """줄 자체 — 알린 판은 `wait_s` 넘어도 기다리고, 안 알린 판(죽은 판)은 `wait_s` 만."""

    async def main() -> tuple[list[str], float]:
        loop = asyncio.get_running_loop()
        t0 = loop.time()
        order: list[str] = []
        for sym in ("A", "B", "GHOST"):
            rank_turn.set_member("X", sym, True)
        for sym in ("A", "B"):
            rank_turn.announce("X", "k", sym)

        async def board(sym: str, prep: float, score: str) -> None:
            await asyncio.sleep(prep)
            release = await rank_turn.take_turn("X", "k", sym, Decimal(score), wait_s=0.1)
            order.append(sym)
            release()

        await asyncio.gather(board("A", 0.3, "-0.5"), board("B", 0.0, "0.5"))
        return order, loop.time() - t0

    old = rank_turn.ANNOUNCED_WAIT_S
    rank_turn.ANNOUNCED_WAIT_S = 2.0
    try:
        order, took = asyncio.run(main())
    finally:
        rank_turn.ANNOUNCED_WAIT_S = old
    assert order == ["A", "B"]  # A 가 0.3 초 늦게 와도(wait_s 0.1) 점수 차례
    assert took < 1.0  # GHOST(안 알림)는 상한까지 안 기다린다
    assert rank_turn.stats["waited_out"] == 1  # GHOST 를 빼고 섰다
