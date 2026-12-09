"""T1283 — 가상 보유 걷기(T811)의 손절 상한이 세션 손절과 같은 값인가 · 러너가 넘기는가.

지키는 것:

- `warm_stop_cap` 은 세션 `_cap_to_liquidation` 과 **같은 함수**(`capped_stop`)로 셈한
  거리 비율이다 — 어느 진입가에서도 `capped_stop(진입, 진입 x 0.9, …)` 과 같은 손절 선을
  낸다. β 가 없으면 None.
- 6 배 판 0.0646… · 4 배 판 0.098 · 3 배 판 0.1313…(룰 10% 보다 넓다 — 걷기는 룰 값을 쓴다).
- 러너 `_inject_warm_holds` 가 세션의 β · 원장 배율로 그 값을 걷기에 넘긴다(β 없음 → None).
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from typing import Any, cast

import pytest

from updown.analysis.playbook.types import RefVolPct
from updown.common.domain.instrument import Timeframe
from updown.decision.sizing import MAINTENANCE_MARGIN, capped_stop
from updown.orchestration.walkforward import live_runner as runner_mod
from updown.orchestration.walkforward.live_runner import LiveRunner, warm_stop_cap

BETA = Decimal("0.40")
TINY = Decimal("1e-20")


class TestWarmStopCap:
    @pytest.mark.parametrize(
        ("leverage", "want"),
        [(6, "0.0646666666"), (4, "0.098"), (3, "0.1313333333")],
    )
    def test_distance_is_beta_times_liquidation_room(self, leverage: int, want: str) -> None:
        got = warm_stop_cap(BETA, Decimal(leverage))
        assert got is not None
        room = Decimal(1) / Decimal(leverage) - MAINTENANCE_MARGIN
        assert abs(got - BETA * room) < TINY
        assert abs(got - Decimal(want)) < Decimal("1e-9")

    def test_no_beta_means_no_cap(self) -> None:
        assert warm_stop_cap(None, Decimal(6)) is None

    @pytest.mark.parametrize("entry", ["92", "0.7351", "690.09", "0.000003915"])
    @pytest.mark.parametrize("leverage", [6, 4])
    def test_same_stop_line_as_the_session_at_any_entry(self, entry: str, leverage: int) -> None:
        """세션은 셋업 손절(진입 x 0.9)을 `capped_stop` 으로 당긴다 — 걷기 선과 같아야 한다."""
        e = Decimal(entry)
        lev = Decimal(leverage)
        cap = warm_stop_cap(BETA, lev)
        assert cap is not None
        session = capped_stop(
            entry=e, stop=e * Decimal("0.90"), leverage=lev, ratio=BETA, short=False
        )
        assert abs(session - e * (Decimal(1) - cap)) <= e * TINY

    def test_wider_than_rule_on_low_leverage(self) -> None:
        """3 배 · 2 배 · 1 배 판은 상한이 룰 10% 보다 넓다 — 걷기가 룰 값을 쓰는 판(동결)."""
        for lev in (3, 2, 1):
            cap = warm_stop_cap(BETA, Decimal(lev))
            assert cap is not None
            assert cap > Decimal("0.10")


T0 = datetime(2026, 11, 1, tzinfo=UTC)


class _Walker:
    """걷기 대역 — 받은 인자를 적고 몫 하나를 낸다."""

    def __init__(self, span: tuple[datetime, datetime]) -> None:
        self.calls: list[dict[str, object]] = []
        self.span = span

    def warm_holds(self, window: list[Any], **kw: object) -> tuple[tuple[datetime, datetime], ...]:
        self.calls.append({"n": len(window), **kw})
        return (self.span,)


class _Registry:
    def __init__(self, walker: _Walker) -> None:
        self.walker = walker

    def get(self, _rule_id: str) -> SimpleNamespace:
        return SimpleNamespace(detector=self.walker)


class _Log:
    def __init__(self) -> None:
        self.warnings: list[str] = []

    def info(self, *_a: object, **_k: object) -> None:
        return None

    def warning(self, event: str, **_k: object) -> None:
        self.warnings.append(event)


def no_pct(*_a: object, **_k: object) -> dict[datetime, Decimal]:
    return {}


def run_inject(
    monkeypatch: pytest.MonkeyPatch, *, ratio: Decimal | None, leverage: Decimal
) -> tuple[Any, _Walker, _Log]:
    """판 하나 · 다리 하나(변동성 문 · 보유 12 봉)로 `_inject_warm_holds` 를 한 번 부른다."""
    window = [SimpleNamespace(ts=T0 + timedelta(hours=4 * i)) for i in range(60)]
    walker = _Walker((window[40].ts, window[52].ts))
    log = _Log()
    book = SimpleNamespace(
        playbook_id="pb",
        entry_ref_vol_pct=RefVolPct(bars=120, rank=500, low=Decimal("0.816")),
        max_hold_bars=12,
        setups=("rule_x",),
        timeframe=Timeframe.H4,
    )

    def judged(_frame: object) -> list[Any]:
        return window

    session = SimpleNamespace(
        playbooks=[book],
        feed=SimpleNamespace(judged=judged),
        warm_holds={},
        stop_cap_ratio=ratio,
        ledger=SimpleNamespace(leverage=leverage),
    )
    runner = SimpleNamespace(_session=session, _log=log)
    registry = _Registry(walker)

    def get_registry() -> _Registry:
        return registry

    monkeypatch.setattr(runner_mod, "_warm_registry", get_registry)
    monkeypatch.setattr(runner_mod, "btc_vol_pct_series", no_pct)
    cast("Any", LiveRunner)._inject_warm_holds(runner, [], SimpleNamespace(vol_pct_bars=120), 40)
    return runner, walker, log


class TestRunnerPassesCap:
    @pytest.mark.parametrize("leverage", [6, 4, 3])
    def test_runner_hands_the_session_cap_to_the_walker(
        self, monkeypatch: pytest.MonkeyPatch, leverage: int
    ) -> None:
        runner, walker, log = run_inject(monkeypatch, ratio=BETA, leverage=Decimal(leverage))
        assert log.warnings == []
        assert len(walker.calls) == 1
        assert walker.calls[0]["hold_bars"] == 12
        assert walker.calls[0]["stop_cap"] == warm_stop_cap(BETA, Decimal(leverage))
        assert runner._session.warm_holds["pb"][0][0] == T0 + timedelta(hours=4 * 40)

    def test_no_beta_hands_none(self, monkeypatch: pytest.MonkeyPatch) -> None:
        _, walker, log = run_inject(monkeypatch, ratio=None, leverage=Decimal(6))
        assert log.warnings == []
        assert walker.calls[0]["stop_cap"] is None
