"""다리별 기대 대 실계좌(T1259) — 사전과 증거를 무게로 섞는 셈을 손셈 값과 맞댄다."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

import pytest

from updown.orchestration.live_review.posterior import (
    Obs,
    Prior,
    Settings,
    binom_tail,
    evidence_of,
    leg_posterior,
    min_record,
    mix,
    p_positive,
    posterior_table,
    read_priors,
    render_posterior,
)
from updown.orchestration.live_review.snapshot import ClosedTrade

T0 = datetime(2026, 11, 1, tzinfo=UTC)


def _prior(**kw: Any) -> Prior:
    base: dict[str, Any] = {
        "leg": "leg_a",
        "label": "다리 가",
        "n": 964.0,
        "per_year": 203.0,
        "mean": 1.01,
        "sd": 5.16,
        "lo": -6.1,
        "hi": 10.8,
        "wmean": 1.00,
        "wsd": 4.90,
        "win": 0.475,
        "share_mean": 0.09,
        "unit_ok": True,
    }
    base.update(kw)
    return Prior(**base)


def _obs(net: float, day: int = 0) -> Obs:
    return Obs(net, (T0 + timedelta(days=day)).strftime("%Y-%m-%d"), "0.1.0", False, None)


def test_mix_matches_hand_calculation() -> None:
    """(30 x 1.00 + 56 x 2.44) ÷ 86 = +1.94 · 띠 = 4.90 ÷ √86."""
    mean, sd = mix(1.00, 4.90, 30, [2.44] * 56)
    assert mean == pytest.approx(1.9377, abs=1e-4)
    assert sd == pytest.approx(4.90 / 86**0.5)
    mean2, _ = mix(0.43, 7.66, 30, [-1.59] * 55)
    assert mean2 == pytest.approx(-0.877, abs=1e-3)


def test_binom_tail_and_min_record() -> None:
    """연구 승률 40% 에서 0 승 9 패는 약 1.0% · 최소 기록 길이 = (2.12 x 흩어짐 ÷ 기대)²."""
    assert binom_tail(0, 9, 0.40) == pytest.approx(0.0101, abs=1e-4)
    assert min_record(1.00, 4.90) == pytest.approx(108.2, abs=0.2)
    assert min_record(-0.5, 4.90) is None
    assert p_positive(0.0, 1.0) == pytest.approx(0.5)


def test_small_sample_is_marked_and_winsor_uses_prior_bounds() -> None:
    """30 건 미만이면 '표본 부족' · 실계좌 값은 연구 문턱으로 잘라 낸다(같은 자)."""
    row = leg_posterior(_prior(), [_obs(50.0), _obs(-30.0, 1), _obs(1.0, 1)], Settings(), 1000.0)
    assert row.n == 3
    assert row.days == 2
    assert row.clipped == 2
    assert row.live_mean == pytest.approx((10.8 - 6.1 + 1.0) / 3)
    assert row.live_raw_mean == pytest.approx(7.0)
    assert any(m.startswith("표본 부족") for m in row.marks)


def test_below_expectation_mark_states_its_weight_dependence() -> None:
    """'기대 아래' 표시는 무게에 달린 값임을 같은 칸에 적는다(판정처럼 읽히지 않게)."""
    prior = _prior(wmean=0.43, wsd=7.66, lo=-10.1, hi=19.2, win=0.507)
    obs = [_obs(-1.59, i) for i in range(55)]
    row = leg_posterior(prior, obs, Settings(), None)
    assert row.post_mean == pytest.approx(-0.877, abs=1e-3)
    (mark,) = [m for m in row.marks if m.startswith("기대 아래")]
    assert "무게 30 기준" in mark
    assert "무게 100 이면" in mark
    assert row.need == pytest.approx(1430.6, rel=0.01)
    assert row.live_share is None


def test_unit_mismatch_leg_shows_only_win_rate() -> None:
    """순 % 평균과 계좌 몫의 부호가 갈리는 다리는 기대 칸을 내지 않는다."""
    row = leg_posterior(_prior(unit_ok=False), [_obs(1.0)], Settings(), None)
    assert row.need is None
    assert any(m.startswith("단위 안 맞음") for m in row.marks)
    text = "\n".join(render_posterior([row], {}, Settings(), "출처"))
    assert "단위 안 맞음" in text
    assert "보는 값이다 — 다리를 끄거나 줄이는 규칙이 아니다" in text


def _closed(trade_id: str, outcome: str, exit_price: str, **kw: Any) -> ClosedTrade:
    base: dict[str, Any] = {
        "run_id": "r1",
        "symbol": "AAA_USDT",
        "trade_id": trade_id,
        "playbook": "leg_a@0.2.0",
        "direction": "롱",
        "outcome": outcome,
        "opened_at": T0,
        "closed_at": T0 + timedelta(hours=1),
        "entry": Decimal("100"),
        "exit_price": Decimal(exit_price),
        "initial_stop": Decimal("98"),
        "planned_stop": Decimal("98"),
        "leverage": Decimal("5"),
        "filled_leverage": Decimal("5"),
        "margin_used": Decimal("20"),
        "funding_paid": Decimal("0"),
        "fee_actual": Decimal("0.1"),
        "half_price": None,
    }
    base.update(kw)
    return ClosedTrade(**base)


def test_evidence_excludes_cancelled_and_dedupes_trade_id() -> None:
    """취소 · 이관은 증거가 아니다 · 같은 매매 id 는 한 번만 · 순 % 는 실제 수수료로."""
    ev = evidence_of(
        [
            _closed("t1", "손절", "98"),
            _closed("t1", "손절", "98"),
            _closed("t2", "취소", "100"),
            _closed("t3", "목표 익절", "106", fee_actual=None),
        ]
    )
    xs = ev["leg_a"]
    assert len(xs) == 2
    assert xs[0].net_pct == pytest.approx(-2.0 - 0.1)
    assert xs[0].version == "0.2.0"
    assert xs[0].pnl == pytest.approx(-2.1)
    assert xs[1].cost_is_model is True


def test_read_priors_and_table_keep_legs_without_prior_aside() -> None:
    """사전 파일을 읽고, 사전이 없는 다리는 실계좌 건수만 따로 적는다."""
    text = """
source: "판 x"
weight: 30
side_weights: [10, 100]
flags: {min_n: 30, p_pos: 0.2, binom: 0.05, binom_min_n: 5}
legs:
  leg_a:
    {label: "다리 가", n: 100, per_year: 20, mean: 1.0, sd: 5.0, lo: -5, hi: 10,
     wmean: 0.9, wsd: 4.0, win: 0.5, share_mean: 0.1, unit_ok: true}
"""
    priors, settings, source = read_priors(text)
    assert source == "판 x"
    assert settings.side_weights == (10.0, 100.0)
    rows, orphan = posterior_table(
        priors, {"leg_a": [_obs(1.0)], "leg_z": [_obs(1.0), _obs(2.0)]}, settings, 1000.0
    )
    assert [r.prior.leg for r in rows] == ["leg_a"]
    assert orphan == {"leg_z": 2}
    out = "\n".join(render_posterior(rows, orphan, settings, source))
    assert "사전 없는 다리(실계좌 건수만): leg_z 2" in out
    assert render_posterior([], {}, settings, "")[-1].startswith("- 사전 파일")
