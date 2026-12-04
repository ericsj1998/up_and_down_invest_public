"""펀드 재현의 다른 거래소 15 분봉 창(`venue_window`) — 실계좌 꼴(`until` · `tail`)과 같은 열."""

from __future__ import annotations

from array import array
from datetime import UTC, datetime, timedelta

from updown.common.domain.venue_series import VenueSeries
from updown.orchestration.fund_replay.harness import venue_window

FRAME = 15 * 60_000
T0 = datetime(2025, 3, 1, tzinfo=UTC)


def _series(n: int) -> VenueSeries:
    base = int(T0.timestamp() * 1000)
    ts = array("q", [base + FRAME * k for k in range(n)])
    col = array("d", [float(k + 1) for k in range(n)])
    return VenueSeries("BTCUSDT", FRAME, ts, col, col, col, col, col, col)


def _same(a: VenueSeries, b: VenueSeries) -> bool:
    return (a.ts, a.open, a.high, a.low, a.close, a.volume, a.taker_buy) == (
        b.ts,
        b.open,
        b.high,
        b.low,
        b.close,
        b.volume,
        b.taker_buy,
    )


def test_window_equals_until_tail() -> None:
    full = _series(200)
    for minutes in (0, 7, 15, 16, 30, 45, 300, 3000, 4000):
        t = T0 + timedelta(minutes=minutes)
        edge = int(t.timestamp() * 1000) - FRAME
        for count in (0, 1, 5, 50, 500):
            want = full.until(edge).tail(count)
            assert _same(venue_window(full, t, count), want), (minutes, count)


def test_only_closed_bars() -> None:
    full = _series(10)
    got = venue_window(full, T0 + timedelta(minutes=30), 100)
    # 30 분에 닫힌 봉 = 00:00 · 00:15 시작 봉 둘(00:30 시작 봉은 아직 진행 중)
    assert len(got) == 2 and got.ts[-1] == int(T0.timestamp() * 1000) + FRAME
    assert len(venue_window(full, T0, 100)) == 0
