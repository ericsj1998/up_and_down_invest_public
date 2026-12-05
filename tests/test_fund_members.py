"""T261 — 펀드 상세의 순수 조각: 마지막 종가 기준 1일·5일 등락."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest
from fastapi import HTTPException

from updown.analysis.playbook.select import load_playbooks
from updown.apps.api.rebalancer import (
    BoardPnl,
    _leg_scopes,  # pyright: ignore[reportPrivateUsage]
    _legs_for,  # pyright: ignore[reportPrivateUsage]
    bar_changes,
    leg_pnl,
    leg_summary,
    member_frame,
    time_changes,
)
from updown.common.domain.instrument import Timeframe
from updown.orchestration.rebalancer.legs import FundLeg


class TestBarChanges:
    def test_changes_and_short_history(self) -> None:
        closes = [Decimal(v) for v in (100, 101, 102, 103, 104, 105, 110)]
        got = bar_changes(closes)
        assert got["last"] == "110"
        assert Decimal(str(got["change_1d_pct"])).quantize(Decimal("0.01")) == Decimal("4.76")
        assert Decimal(str(got["change_5d_pct"])).quantize(Decimal("0.01")) == Decimal("8.91")
        short = bar_changes([Decimal(100), Decimal(102)])
        assert short["change_1d_pct"] is not None and short["change_5d_pct"] is None
        assert bar_changes([]) == {"last": None, "change_1d_pct": None, "change_5d_pct": None}


class TestTimeChanges:
    """2026-09-27 — 상세보기 시간축(1h · 4h · 1d)을 고르게 되면서 1일 · 5일을 **시각으로** 잰다."""

    def test_daily_bars_match_bar_changes(self) -> None:
        closes = [Decimal(v) for v in (100, 101, 102, 103, 104, 105, 110)]
        stamps = [datetime(2026, 9, 1, tzinfo=UTC) + timedelta(days=k) for k in range(len(closes))]
        assert time_changes(stamps, closes) == bar_changes(closes)

    def test_hourly_bars_compare_24_hours_back_not_one_bar(self) -> None:
        stamps = [datetime(2026, 9, 1, tzinfo=UTC) + timedelta(hours=k) for k in range(30)]
        closes = [Decimal(100 + k) for k in range(30)]
        got = time_changes(stamps, closes)
        # 마지막 봉(29시) 에서 24시간 전 = 5시 봉(105) · 1봉 전(128)이 아니다
        assert Decimal(str(got["change_1d_pct"])) == (Decimal(129) / Decimal(105) - 1) * 100
        assert got["change_5d_pct"] is None

    def test_empty(self) -> None:
        assert time_changes([], []) == {"last": None, "change_1d_pct": None, "change_5d_pct": None}


class TestMemberFrame:
    def test_allowed(self) -> None:
        assert [member_frame(x) for x in ("1h", "4h", "1d")] == [
            Timeframe.H1,
            Timeframe.H4,
            Timeframe.D1,
        ]

    def test_others_are_400(self) -> None:
        for raw in ("5m", "15m", "1w", "x"):
            with pytest.raises(HTTPException) as exc:
                member_frame(raw)
            assert exc.value.status_code == 400


class TestLegSummary:
    """2026-09-27 — 펀드 화면이 종목을 매매법별로 묶는 재료(다리 · 짧은 이름)."""

    def test_names_come_from_short_label_in_leg_order(self) -> None:
        books = load_playbooks()
        members = sorted(_leg_scopes()["private_strategy"])
        got = leg_summary(_legs_for("private_strategy", members), books)
        assert [g["name"] for g in got] == ["돌파 롱", "삼각 숏", "MACD 숏", "MACD 롱"]
        assert [len(g["symbols"]) for g in got] == [6, 18, 22, 40]
        assert got[3]["isolated"] is True and got[0]["isolated"] is False

    def test_unknown_playbook_falls_back_to_its_id(self) -> None:
        leg = FundLeg(
            playbook="x_v",
            attribution="x_v@0.1.0",
            symbols=("BTC_USDT",),
            leverage=Decimal(4),
            exposure=Decimal(1),
            timeframe="4h",
            slots=6,
        )
        got = leg_summary((leg,), [])[0]
        assert got["name"] == "x_v"
        assert got["entry_off"] is False

    def test_entry_off_leg_is_flagged(self) -> None:
        """2026-12-05 — 선언이 신규 진입을 끈 다리를 화면이 알 수 있게 싣는다."""
        books = load_playbooks()
        off = next((b for b in books if b.entry_off), None)
        on = next((b for b in books if not b.entry_off), None)
        if off is None or on is None:
            pytest.skip("선언에 신규 진입을 끈 다리가 없다")
        legs = tuple(
            FundLeg(
                playbook=b.playbook_id,
                attribution=f"{b.playbook_id}@0.1.0",
                symbols=("BTC_USDT",),
                leverage=Decimal(4),
                exposure=Decimal(1),
                timeframe="4h",
                slots=6,
            )
            for b in (off, on)
        )
        got = leg_summary(legs, books)
        assert [g["entry_off"] for g in got] == [True, False]


class TestLegPnl:
    """2026-09-27 — 매매법별 손익(실현 + 미실현) · 펀드 대비 %."""

    @staticmethod
    def _leg(pid: str) -> FundLeg:
        return FundLeg(
            playbook=pid,
            attribution=f"{pid}@0.1.0",
            symbols=("BTC_USDT",),
            leverage=Decimal(4),
            exposure=Decimal(1),
            timeframe="4h",
            slots=6,
        )

    def test_sums_realized_by_leg_and_unrealized_by_held_leg(self) -> None:
        legs = (self._leg("a"), self._leg("b"))
        boards = [
            BoardPnl(
                realized={"a": Decimal("3"), "b": Decimal("-1")}, held="a", unrealized=Decimal("2")
            ),
            BoardPnl(
                realized={"b": Decimal("-4"), "old": Decimal("9")}, held=None, unrealized=None
            ),
        ]
        got = leg_pnl(legs, boards, Decimal(400))
        assert got["a"] == {"realized": "3.00", "unrealized": "2.00", "pnl": "5.00", "pct": "1.25"}
        assert got["b"]["pnl"] == "-5.00" and got["b"]["pct"] == "-1.25"
        assert "old" not in got  # 펀드 다리가 아닌 매매법은 안 싣는다

    def test_zero_balance_does_not_divide(self) -> None:
        got = leg_pnl((self._leg("a"),), [], Decimal(0))
        assert got["a"]["pct"] == "0.00"
