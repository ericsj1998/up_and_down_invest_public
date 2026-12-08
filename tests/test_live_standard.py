"""표준 매매 줄 · 안 든 판단 줄(T1259) — 읽는 층이 흩어진 기록을 한 꼴로 펴는지."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

from updown.orchestration.live_review.attribution import money_of
from updown.orchestration.live_review.check import recent_trades
from updown.orchestration.live_review.snapshot import (
    TRADE_COLUMNS,
    Extras,
    Order,
    Run,
    Snapshot,
    Trade,
    blended_entry,
    load_extras,
    load_snapshot,
)
from updown.orchestration.live_review.standard import (
    VERDICT_DEFECT,
    VERDICT_OK,
    VERDICT_UNKNOWN,
    app_held_counts,
    defect_lines,
    held_rows,
    loss_summary,
    net_pct_of,
    render_standard,
    trade_rows,
)

T0 = datetime(2026, 12, 3, 8, 0, tzinfo=UTC)
SINCE = T0 - timedelta(days=7)
RUN_ID, RUN_KEY = "run-uuid-1", "liveabc123"


def _trade(**kw: Any) -> Trade:
    base: dict[str, Any] = {
        "run_id": RUN_ID,
        "symbol": "AAA_USDT",
        "run_playbook_id": "bundle",
        "trade_id": "0123456789ab",
        "playbook": "leg_a@0.1.0",
        "direction": "롱",
        "outcome": "손절",
        "actor": "시스템",
        "placed_at": T0,
        "opened_at": T0,
        "closed_at": T0 + timedelta(hours=3),
        "entry": Decimal("100"),
        "exit_price": Decimal("98"),
        "planned_stop": Decimal("98"),
        "planned_target": Decimal("106"),
        "leverage": Decimal("5"),
        "filled_leverage": Decimal("5"),
        "margin_used": Decimal("20"),
        "contracts": 10,
        "funding_paid": Decimal("0"),
        "fee_actual": Decimal("0.096"),
        "realized_adjust": None,
        "half_price": None,
        "half_at": None,
    }
    base.update(kw)
    return Trade(**base)


def _close(trade: Trade, pnl: str) -> dict[str, Any]:
    assert trade.closed_at is not None
    return {
        "contract": trade.symbol,
        "text": f"t-abc123-{trade.trade_id[:8]}-cl",
        "time": trade.closed_at.timestamp(),
        "pnl": pnl,
    }


def _snap(trades: list[Trade], *, closes: list[dict[str, Any]], **kw: Any) -> Snapshot:
    run = Run(RUN_ID, RUN_KEY, "AAA_USDT", "bundle", "bundle", None, None, T0, None, "")
    return Snapshot(
        path=Path(),
        taken_at=T0,
        runs=[run],
        trades=trades,
        orders=kw.get("orders", []),
        fund={},
        events=kw.get("events", []),
        exchange={"position_close": closes, "finished_orders": []},
        blocked=kw.get("blocked"),
    )


def _extras(**kw: Any) -> Extras:
    return Extras(
        plus=kw.get("plus"),
        calibration=kw.get("calibration"),
        close_basis=kw.get("close_basis"),
        closed_all=None,
        evidence=kw.get("evidence", {}),
    )


def test_net_pct_uses_actual_fee_and_marks_model_cost() -> None:
    """순 % = 값 움직임 - 실제 수수료 ÷ 명목. 수수료 기록이 없으면 모형 비용(0.16%)을 쓴다."""
    net, model = net_pct_of(
        is_long=True,
        entry=Decimal("100"),
        exit_price=Decimal("98"),
        half_price=None,
        notional=Decimal("100"),
        fee=Decimal("0.096"),
        funding=Decimal("0"),
    )
    assert net == pytest.approx(-2.096)
    assert model is False
    net2, model2 = net_pct_of(
        is_long=False,
        entry=Decimal("100"),
        exit_price=Decimal("98"),
        half_price=None,
        notional=None,
        fee=None,
        funding=None,
    )
    assert net2 == pytest.approx(2.0 - 0.16)
    assert model2 is True


def test_net_pct_half_exit_averages_two_prices() -> None:
    """반익이 있으면 절반씩 — 110 과 104 의 가운데 107."""
    net, _ = net_pct_of(
        is_long=True,
        entry=Decimal("100"),
        exit_price=Decimal("110"),
        half_price=Decimal("104"),
        notional=Decimal("100"),
        fee=Decimal("0"),
        funding=Decimal("0"),
    )
    assert net == pytest.approx(7.0)


def test_rule_stop_is_by_rule_and_row_is_filled_from_scattered_records() -> None:
    """손절이 손절가에서 났고 거래소 기록과 맞으면 '규칙대로' — 흩어진 값이 한 줄에 모인다."""
    t = _trade()
    fit_event = {
        "event_type": "session_entry_gate_fit",
        "payload": {
            "run": RUN_KEY,
            "at": T0.isoformat(),
            "want": "5.0",
            "granted": "7.5",
            "by": "boost",
        },
    }
    snap = _snap(
        [t],
        closes=[_close(t, "-2.1")],
        events=[fit_event],
        orders=[
            Order(RUN_ID, t.trade_id, "진입", "filled", Decimal("99.9"), "10", T0, None, "", ""),
            Order(RUN_ID, t.trade_id, "손절", "placed", Decimal("98"), "", T0, None, "", ""),
        ],
    )
    extras = _extras(
        plus={t.trade_id: {"initial_stop": "98"}},
        calibration={
            t.trade_id: {
                "intended_price": "99.9",
                "wanted_contracts": "10.4",
                "sent_contracts": "10",
                "extra": {"equity": "20"},
            }
        },
        close_basis={t.trade_id: {"path": "reconcile"}},
        evidence={t.trade_id: "근거 문장"},
    )
    (row,) = trade_rows(snap, extras, SINCE)
    assert row.verdict == VERDICT_OK
    assert row.defects == ()
    assert row.r == pytest.approx(-1.0)
    assert row.planned_entry == Decimal("99.9")
    assert row.fill_gap_pct == pytest.approx(0.1001, abs=1e-3)
    assert row.stop_moved is False
    assert row.plan_risk_pct == pytest.approx(10.0)
    assert row.fit is not None
    assert (row.fit.want, row.fit.granted, row.fit.by) == ("5.0", "7.5", "boost")
    assert row.close_path == "reconcile"
    assert row.budget == Decimal("20")
    assert row.run_key == RUN_KEY


def test_sign_mismatch_and_deep_r_are_defect_suspects() -> None:
    """값은 올랐는데 돈은 잃었거나, 계획 위험보다 크게 잃었으면 '결함 의심' 이다."""
    up = _trade(trade_id="aaaaaaaa0001", outcome="전환 익절", exit_price=Decimal("104"))
    deep = _trade(trade_id="bbbbbbbb0002", exit_price=Decimal("97"), planned_stop=Decimal("98"))
    snap = _snap([up, deep], closes=[_close(up, "-3.37"), _close(deep, "-3.1")])
    extras = _extras(
        plus={up.trade_id: {"initial_stop": "98"}, deep.trade_id: {"initial_stop": "98"}}
    )
    rows = {r.trade_id: r for r in trade_rows(snap, extras, SINCE)}
    assert rows[up.trade_id].verdict == VERDICT_DEFECT
    assert any("부호" in d for d in rows[up.trade_id].defects)
    assert rows[deep.trade_id].verdict == VERDICT_DEFECT
    assert any("계획 위험" in d for d in rows[deep.trade_id].defects)
    assert len(defect_lines(list(rows.values()))) == 2


def test_missing_material_is_not_invented() -> None:
    """덤프에 덧 재료가 없으면(옛 덤프) 처음 손절 · 계획 진입가는 None 이고 그렇게 적는다."""
    t = _trade()
    snap = _snap([t], closes=[_close(t, "-2.1")])
    (row,) = trade_rows(snap, _extras(), SINCE)
    assert row.initial_stop is None
    assert row.planned_entry is None
    assert row.stop_moved is None
    assert row.r_on_last_stop is True
    assert "처음 손절 없음(마지막 손절로 셈)" in row.notes
    text = "\n".join(render_standard([row], [], {}, _extras(), 7))
    assert "못 채움" in text
    assert "이 스냅샷에 없는 재료" in text


def test_unmatched_exchange_record_is_defect_and_open_trade_has_no_verdict() -> None:
    """거래소 기록과 못 맞춘 닫힌 매매는 결함 의심 · 열린 매매는 판정 칸이 빈다."""
    closed = _trade()
    opened = _trade(trade_id="cccccccc0003", closed_at=None, exit_price=None, outcome="보유중")
    rows = {r.trade_id: r for r in trade_rows(_snap([closed, opened], closes=[]), _extras(), SINCE)}
    assert rows[closed.trade_id].verdict == VERDICT_DEFECT
    assert rows[opened.trade_id].verdict == ""
    s = loss_summary(list(rows.values()))
    assert (s.closed, s.losses, s.by_rule, s.defect, s.unknown) == (1, 1, 0, 1, 0)


def test_non_rule_outcome_is_unknown() -> None:
    """규칙 청산 이름이 아닌 닫힘(이관 등)은 '못 가름' 이다."""
    t = _trade(outcome="이관")
    (row,) = trade_rows(_snap([t], closes=[_close(t, "-2.1")]), _extras(), SINCE)
    assert row.verdict == VERDICT_UNKNOWN


def test_held_row_takes_values_from_app_log_event() -> None:
    """막힌 후보 사건에는 값이 없다 — 같은 판 · 같은 때의 앱 로그 막힘 사건에서 값을 붙인다."""
    blocked = [
        {
            "ts": (T0 + timedelta(seconds=20)).isoformat(),
            "at": T0.isoformat(),
            "run": RUN_KEY,
            "symbol": "AAA_USDT",
            "playbook_id": "leg_b",
            "direction": "숏",
            "code": "hold:washed",
            "entry": "5.1",
            "stop": "6.5",
            "exposure": None,
            "size_mult": "3.00",
        },
        {
            "ts": (T0 + timedelta(seconds=20)).isoformat(),
            "at": T0.isoformat(),
            "run": RUN_KEY,
            "symbol": "AAA_USDT",
            "playbook_id": "leg_a",
            "direction": "롱",
            "code": "gate:bar_tilt",
            "entry": "5.1",
            "stop": "4.9",
            "exposure": "4.0",
            "size_mult": "1",
        },
    ]
    events = [
        {
            "ts": (T0 + timedelta(seconds=10)).isoformat(),
            "event_type": "session_entry_rule_held",
            "payload": {"run": RUN_KEY, "rule": "washed", "ref_washed_ret": "-0.12", "note": "x"},
        }
    ]
    snap = _snap([], closes=[], blocked=blocked, events=events)
    rows = {r.code: r for r in held_rows(snap, SINCE)}
    assert "ref_washed_ret=-0.12" in rows["hold:washed"].values
    assert rows["gate:bar_tilt"].values == ""
    assert app_held_counts(snap, SINCE) == {"rule_held:washed": 1}
    text = "\n".join(
        render_standard([], list(rows.values()), {"rule_held:washed": 1}, _extras(), 7)
    )
    assert "사건 기록 2 줄 · 그 가운데 막은 문의 값이 붙은 줄 1(50%)" in text


def test_load_extras_reads_new_dump_files(tmp_path: Path) -> None:
    """덤프 9 절 파일을 읽는다 — 없는 파일은 None(빈 값과 가른다)."""
    (tmp_path / "trades_plus.tsv").write_text("r1\tt1\t98.5\t0.0016\t\t쪽지\n", encoding="utf-8")
    (tmp_path / "close_basis.tsv").write_text(
        '2026-12-03T08:00:00Z\t{"trade_id": "t1", "path": "target_touch"}\n', encoding="utf-8"
    )
    (tmp_path / "trades_all.tsv").write_text(
        "r1\tAAA_USDT\tt1\tleg_a@0.1.0\t롱\t손절\t2026-12-03T08:00:00Z\t2026-12-03T09:00:00Z"
        "\t100\t98\t98\t98\t5\t5\t20\t0\t0.096\t\t0.0016\t10\t9\t101\n",
        encoding="utf-8",
    )
    got = load_extras(tmp_path)
    assert got.plus is not None
    assert got.plus["t1"]["initial_stop"] == "98.5"
    assert got.calibration is None
    assert got.close_basis == {"t1": {"trade_id": "t1", "path": "target_touch"}}
    assert got.closed_all is not None
    assert got.closed_all[0].leg == "leg_a"
    assert got.closed_all[0].fee_actual == Decimal("0.096")
    assert got.closed_all[0].add_fill == Decimal("101")


def test_add_on_uses_blended_entry_so_money_and_move_agree() -> None:
    """불타기가 있으면 평단으로 센다 — 첫 몫 값으로 세면 값은 + 인데 돈은 손실로 갈린다(ZEC)."""
    avg, scale = blended_entry(Decimal("856.74"), Decimal(10), Decimal(9), Decimal("959.06"))
    assert avg is not None
    assert float(avg) == pytest.approx(905.2074, abs=1e-3)
    assert float(scale) == pytest.approx(2.0075, abs=1e-3)
    assert blended_entry(Decimal("100"), Decimal(10), None, None) == (Decimal("100"), Decimal(1))
    t = _trade(
        outcome="전환 익절",
        entry=Decimal("856.74"),
        exit_price=Decimal("888.33"),
        planned_stop=Decimal("799.54"),
        contracts=10,
    )
    snap = _snap([t], closes=[_close(t, "-3.37")])
    plus = {t.trade_id: {"initial_stop": "799.54", "add_contracts": "9", "add_fill": "959.06"}}
    (row,) = trade_rows(snap, _extras(plus=plus), SINCE)
    assert row.net_pct is not None
    assert row.net_pct < 0
    assert row.verdict == VERDICT_OK
    assert any(n.startswith("불타기 9 계약") for n in row.notes)
    (bare,) = trade_rows(snap, _extras(plus={t.trade_id: {"initial_stop": "799.54"}}), SINCE)
    assert bare.verdict == VERDICT_DEFECT


_ZEC: dict[str, Any] = {
    "outcome": "전환 익절",
    "entry": Decimal("856.74"),
    "exit_price": Decimal("888.33"),
    "planned_stop": Decimal("799.54"),
    "contracts": 10,
}


def test_old_table_r_uses_blended_entry_like_the_standard_row() -> None:
    """2 절 옛 표의 R 도 평단에서 센다 — 표준 줄의 R 과 같고, 불타기가 없으면 옛 값 그대로다."""
    bare = _trade(**_ZEC)
    added = _trade(**_ZEC, add_contracts=Decimal(9), add_fill=Decimal("959.06"))
    assert bare.avg_entry == bare.entry
    assert added.avg_entry is not None
    assert float(added.avg_entry) == pytest.approx(905.2074, abs=1e-3)
    # 첫 몫 값으로 세면 +0.55R(돈은 손실) · 평단으로 세면 -0.28R.
    assert float(bare.r_of(Decimal("888.33")) or 0) == pytest.approx(0.552, abs=1e-3)
    assert float(added.r_of(Decimal("888.33")) or 0) == pytest.approx(-0.279, abs=1e-3)
    closes = [_close(added, "-3.37")]
    (check,) = recent_trades(_snap([added], closes=closes), SINCE)
    plus = {added.trade_id: {"initial_stop": "799.54", "add_contracts": "9", "add_fill": "959.06"}}
    (row,) = trade_rows(_snap([added], closes=closes), _extras(plus=plus), SINCE)
    assert check.money.r is not None
    assert row.r is not None
    assert float(check.money.r) == pytest.approx(row.r, abs=1e-9)
    assert check.money.pnl is not None
    assert float(check.money.pnl) * float(check.money.r) > 0  # 돈과 R 의 부호가 같다


def test_ledger_estimate_also_uses_blended_entry() -> None:
    """거래소 기록과 못 맞춰 원장으로 어림할 때도 평단 · 전체 명목으로 센다(부호가 돈과 같게)."""
    bare = money_of(_trade(**_ZEC), [])
    added = money_of(_trade(**_ZEC, add_contracts=Decimal(9), add_fill=Decimal("959.06")), [])
    assert bare.source == added.source == "ledger"
    # 첫 몫만: +3.687% x 20 x 5 - 수수료 0.096 / 불타기: -1.864% x 20 x 5 x 2.0075 - 0.096
    assert float(bare.pnl or 0) == pytest.approx(3.591, abs=1e-2)
    assert float(added.pnl or 0) == pytest.approx(-3.839, abs=1e-2)


def test_load_snapshot_reads_add_on_fill_from_the_plus_file(tmp_path: Path) -> None:
    """불타기 체결은 덧 칸 파일에서 읽는다 — 그 파일이 없는 옛 스냅샷은 None(평단 = 첫 몫 값)."""
    row = [""] * len(TRADE_COLUMNS)
    for name, value in (
        ("run_id", "r1"),
        ("symbol", "ZEC_USDT"),
        ("trade_id", "75745011aaaa"),
        ("direction", "롱"),
        ("entry", "856.74"),
        ("planned_stop", "799.54"),
        ("contracts", "10"),
    ):
        row[TRADE_COLUMNS.index(name)] = value
    (tmp_path / "trades.tsv").write_text("\t".join(row) + "\n", encoding="utf-8")
    (old,) = load_snapshot(tmp_path).trades
    assert (old.add_contracts, old.add_fill, old.avg_entry) == (None, None, Decimal("856.74"))
    (tmp_path / "trades_plus.tsv").write_text(
        "r1\t75745011aaaa\t799.54\t0.0016\t\t\t9\t959.06\n", encoding="utf-8"
    )
    (new,) = load_snapshot(tmp_path).trades
    assert (new.add_contracts, new.add_fill) == (Decimal(9), Decimal("959.06"))
    assert float(new.avg_entry or 0) == pytest.approx(905.2074, abs=1e-3)
