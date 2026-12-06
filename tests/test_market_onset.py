"""시장 상태 발동 사건 — 규칙 읽기 · 발동(처음 켜짐) · 고르기 · 작업(가짜 원천) (T1060).

값은 시험용 중립 값이다(실제 갈래 값 · 연구 맞대기는 비공개 시험).
"""

from __future__ import annotations

import asyncio
from collections.abc import Mapping, Sequence
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

from updown.analysis.announcements import AnnouncementConfigError
from updown.analysis.market_onset import (
    MarketOnsetRule,
    load_onset_rules,
    onset_at,
    pick_symbols,
)
from updown.analysis.playbook.types import FundingRankRule
from updown.orchestration.rebalancer.announce_job import EventRow, FeedState
from updown.orchestration.rebalancer.market_event_job import (
    MarketEventJobConfig,
    MarketEventState,
    load_market_event_job_config,
    run_market_events,
)

H = timedelta(hours=1)
T = datetime(2026, 5, 4, 9, tzinfo=UTC)
FUNDING = FundingRankRule(
    source="X", settle_hours=8, min_symbols=1, avg=1, window_days=10, min_history=2
)


def _rule(**kw: Any) -> MarketOnsetRule:
    base: dict[str, Any] = {
        "kind": "k1",
        "funding": FUNDING,
        "rank_max": Decimal("0.2"),
        "ref_hours": 2,
        "ref_rise": Decimal("0.01"),
        "ref_symbol": "REFUSDT",
        "pick_n": 2,
        "pick_hours": 24,
        "pick_below": Decimal(0),
        "pick_source": "X",
        "quote": "USDT",
        "exclude_prefix": (),
        "rank_source": "X",
        "rank_top": 5,
        "rank_days": 3,
        "rank_min_age_days": 1,
    }
    base.update(kw)
    return MarketOnsetRule(**base)


def _ranks(value: str) -> tuple[tuple[datetime, Decimal | None], ...]:
    return ((datetime(2026, 5, 4, 8, tzinfo=UTC), Decimal(value)),)


def _closes(now: str, before: str, then: str = "100") -> dict[datetime, Decimal]:
    """t-2h = then · t-3h = then · t-1h = before · t = now(앞 2 시간 수익)."""
    return {
        T - 3 * H: Decimal(then),
        T - 2 * H: Decimal(then),
        T - H: Decimal(before),
        T: Decimal(now),
    }


class TestRules:
    def test_load_all_fields_required(self, tmp_path: Path) -> None:
        good: dict[str, Any] = {
            "funding": {
                "source": "X",
                "settle_hours": 8,
                "min_symbols": 1,
                "avg": 1,
                "window_days": 10,
                "min_history": 2,
            },
            "rank_max": "0.2",
            "ref_hours": 2,
            "ref_rise": "0.01",
            "ref_symbol": "REFUSDT",
            "pick_n": 2,
            "pick_hours": 24,
            "pick_below": "0",
            "pick_source": "X",
            "quote": "USDT",
            "exclude_prefix": [],
            "rank_source": "X",
            "rank_top": 5,
            "rank_days": 3,
            "rank_min_age_days": 1,
        }
        import yaml

        p = tmp_path / "a.yml"
        p.write_text(yaml.safe_dump({"market_events": {"k1": good}}), encoding="utf-8")
        assert load_onset_rules(p)["k1"] == _rule()
        bad: dict[str, Any] = dict(good)
        del bad["pick_n"]
        p.write_text(yaml.safe_dump({"market_events": {"k1": bad}}), encoding="utf-8")
        with pytest.raises(AnnouncementConfigError):
            load_onset_rules(p)
        p.write_text(yaml.safe_dump({"other": 1}), encoding="utf-8")
        assert load_onset_rules(p) == {}

    def test_rule_checks(self) -> None:
        with pytest.raises(AnnouncementConfigError):
            _rule(rank_max=Decimal("1.5"))
        with pytest.raises(AnnouncementConfigError):
            _rule(pick_n=0)

    def test_job_config_defaults(self, tmp_path: Path) -> None:
        p = tmp_path / "a.yml"
        p.write_text("market_event_job:\n  give_up_minute: 9\n", encoding="utf-8")
        cfg = load_market_event_job_config(p)
        assert cfg.give_up_minute == 9 and cfg.check_minutes == (1, 3, 5, 8)
        p.write_text("market_event_job:\n  typo: 1\n", encoding="utf-8")
        with pytest.raises(AnnouncementConfigError):
            load_market_event_job_config(p)


class TestOnset:
    def test_first_on_only(self) -> None:
        rule = _rule()
        # t-1h: 101 / 100 = +1% 켜짐 쪽 · t: 102 / 100 = +2% → 앞에도 켜짐
        assert onset_at(rule, _ranks("0.1"), _closes("102", "101"), T) == (False, "held_on")
        # t-1h: 100.5 / 100 = +0.5% 꺼짐 → t 처음 켜짐
        assert onset_at(rule, _ranks("0.1"), _closes("102", "100.5"), T) == (True, "")
        assert onset_at(rule, _ranks("0.5"), _closes("102", "100.5"), T) == (False, "off")

    def test_unknown_is_not_an_onset(self) -> None:
        rule = _rule()
        assert onset_at(rule, (), _closes("102", "100.5"), T) == (None, "unknown:funding")
        closes = _closes("102", "100.5")
        del closes[T - 3 * H]  # t-1h 의 앞 2 시간 봉이 없다
        assert onset_at(rule, _ranks("0.1"), closes, T) == (None, "unknown:ref")


class TestPick:
    def test_lowest_below_threshold_by_value_then_name(self) -> None:
        means: dict[str, Decimal | None] = {
            "AUSDT": Decimal("-0.02"),
            "BUSDT": Decimal("-0.05"),
            "CUSDT": Decimal("-0.02"),
            "DUSDT": Decimal("0.01"),
            "EUSDT": None,
        }
        got = pick_symbols(_rule(pick_n=2), set(means) | {"FUSDT"}, means)
        assert got.picks == ("BUSDT", "AUSDT")
        assert got.values == (Decimal("-0.05"), Decimal("-0.02"))
        assert (got.members, got.unknown, got.above) == (6, 2, 1)

    def test_fewer_than_n(self) -> None:
        got = pick_symbols(_rule(pick_n=3), {"AUSDT"}, {"AUSDT": Decimal("-1")})
        assert got.picks == ("AUSDT",)


# ── 작업(가짜 원천) ────────────────────────────────────────────────────────────────────
class FakeStore:
    def __init__(self) -> None:
        self.rows: list[EventRow] = []
        self.marks: list[dict[str, Any]] = []
        self.state: dict[str, FeedState] = {}

    async def feed(self, kind: str) -> FeedState | None:
        return self.state.get(kind)

    async def add(self, rows: Sequence[EventRow]) -> int:
        have = {(r.kind, r.token) for r in self.rows}
        new = [r for r in rows if (r.kind, r.token) not in have]
        self.rows.extend(new)
        return len(new)

    async def mark(
        self,
        kind: str,
        *,
        now: datetime,
        ok: bool,
        backfilled: bool = False,
        error: str | None = None,
        stats: Mapping[str, Any] | None = None,
    ) -> None:
        self.marks.append({"kind": kind, "ok": ok, "error": error, "stats": dict(stats or {})})
        old = self.state.get(kind) or FeedState(kind=kind)
        self.state[kind] = FeedState(
            kind=kind,
            backfilled_at=now if backfilled else old.backfilled_at,
            ok_at=now if ok else old.ok_at,
            error_at=None if ok else now,
            error=error,
            stats=dict(stats or {}),
        )


def _sources(
    *,
    rank: str = "0.1",
    before: str = "100.5",
    funding_fail: set[str] | None = None,
    members_calls: list[date] | None = None,
    funding_calls: list[tuple[frozenset[str], datetime, datetime]] | None = None,
) -> dict[str, Any]:
    fail: set[str] = funding_fail if funding_fail is not None else set()
    rates = {"AUSDT": "-0.0002", "BUSDT": "-0.0005", "CUSDT": "0.0001", "DUSDT": "-0.0001"}

    async def ranks(_rule: Any, _start: datetime, _end: datetime) -> Any:
        # 가운데값 줄 셋(앞 두 정산은 높음 · 지금 정산이 가장 낮음 → 순위 0)
        base = datetime(2026, 5, 3, 16, tzinfo=UTC)
        vals = ("0.02", "0.01", "-0.01") if rank == "0.1" else ("-0.03", "-0.02", "0.05")
        return [(base + 8 * H * k, Decimal(v), 30) for k, v in enumerate(vals)]

    async def ref(symbol: str, _start: datetime, _end: datetime) -> Any:
        assert symbol == "REFUSDT"
        return _closes("102", before)

    async def members(_rule: Any, day: date, _now: datetime) -> frozenset[str]:
        if members_calls is not None:
            members_calls.append(day)
        return frozenset(rates)

    async def funding(names: frozenset[str], start: datetime, end: datetime) -> Any:
        # 전 종목 길 자리 — 점검 한 번에 순위 문 전부를 한 번에 받는다(못 받으면 통째로 예외)
        if funding_calls is not None:
            funding_calls.append((names, start, end))
        if names & fail:
            raise RuntimeError("down")
        out: dict[str, Any] = {}
        for name in names:
            r = Decimal(rates[name])
            out[name] = [(T - 16 * H, r), (T - 8 * H, r), (T, r)]
        return out

    async def mapper(tokens: Any) -> Any:
        table = {"AUSDT": "A_USDT", "BUSDT": None}
        return {t: (t, table.get(t), "ok" if table.get(t) else "no_contract") for t in tokens}

    return {"ranks": ranks, "ref": ref, "members": members, "funding": funding, "mapper": mapper}


def _run(store: FakeStore, state: MarketEventState, now: datetime, **kw: Any) -> Any:
    return asyncio.run(
        run_market_events(
            store,
            [_rule(funding=FundingRankRule("X", 8, 1, 1, 10, 2))],
            now=now,
            cfg=MarketEventJobConfig(),
            state=state,
            **_sources(**kw),
        )
    )


class TestJob:
    def test_fire_picks_and_skips_unpaired_without_refill(self) -> None:
        store, state = FakeStore(), MarketEventState()
        (out,) = _run(store, state, T + timedelta(minutes=1, seconds=30))
        assert out.verdict == "fire"
        # 펀딩 평균 B -0.05 · A -0.02 · D -0.01 → 둘 = B · A · B 는 계약 없음 → 건너뜀(D 로 안 채움)
        assert out.picks == ("BUSDT", "AUSDT")
        by = {r.rank_symbol: r for r in store.rows}
        assert set(by) == {"BUSDT", "AUSDT"}
        assert by["AUSDT"].contract == "A_USDT" and by["AUSDT"].announced_at == T
        assert by["BUSDT"].contract is None and by["BUSDT"].reason == "no_contract"
        assert store.marks[-1]["ok"] and store.marks[-1]["stats"]["skipped"] == {
            "BUSDT": "no_contract"
        }
        # 같은 정시는 다시 안 본다
        (again,) = _run(store, state, T + timedelta(minutes=3))
        assert again.verdict == "done" and len(store.rows) == 2

    def test_not_an_onset_marks_ok_and_warms_members(self) -> None:
        store, state = FakeStore(), MarketEventState()
        calls: list[date] = []
        (out,) = _run(store, state, T + timedelta(minutes=1), before="101", members_calls=calls)
        assert out.verdict == "held_on" and not store.rows
        assert store.marks[-1]["ok"] and store.state["k1"].backfilled_at is not None
        assert calls == [T.date()]  # 순위가 문턱 안 → 그날 순위 문을 미리
        state.decided.clear()  # 같은 날 다른 정시인 셈
        (out2,) = _run(store, state, T + timedelta(minutes=3), before="101", members_calls=calls)
        assert out2.verdict == "held_on"
        assert calls == [T.date()]  # 하루 한 번

    def test_partial_funding_retries_then_gives_up(self) -> None:
        store, state = FakeStore(), MarketEventState()
        (out,) = _run(store, state, T + timedelta(minutes=1), funding_fail={"CUSDT"})
        assert out.verdict == "unknown:picks" and not store.rows and not store.marks
        (out2,) = _run(store, state, T + timedelta(minutes=9), funding_fail={"CUSDT"})
        assert out2.verdict.startswith("given_up") and not store.rows
        assert not store.marks[-1]["ok"] and store.marks[-1]["stats"]["unknown"] == 1
        # 늦게 다시 받아져도 그 정시는 정했다
        (out3,) = _run(store, state, T + timedelta(minutes=9, seconds=30))
        assert out3.verdict == "done" and not store.rows

    def test_funding_is_read_once_per_check_for_all_members(self) -> None:
        # 종목마다 부르던 꼴(순위 문 수만큼)이 실서버에서 403 — 점검 한 번에 한 번, 순위 문 전부를
        store, state = FakeStore(), MarketEventState()
        calls: list[tuple[frozenset[str], datetime, datetime]] = []
        (out,) = _run(store, state, T + timedelta(minutes=1), funding_calls=calls)
        assert out.verdict == "fire"
        cfg = MarketEventJobConfig()
        start = T - timedelta(hours=24 + cfg.fund_pad_hours)  # at - pick_hours - fund_pad_hours
        assert calls == [(frozenset({"AUSDT", "BUSDT", "CUSDT", "DUSDT"}), start, T)]

    def test_one_failed_bulk_read_retries_the_whole_pick(self) -> None:
        store, state = FakeStore(), MarketEventState()
        calls: list[tuple[frozenset[str], datetime, datetime]] = []
        (out,) = _run(
            store, state, T + timedelta(minutes=1), funding_fail={"AUSDT"}, funding_calls=calls
        )
        assert out.verdict == "unknown:picks" and not store.rows and len(calls) == 1
        (out2,) = _run(store, state, T + timedelta(minutes=3), funding_calls=calls)
        assert out2.verdict == "fire" and out2.picks == ("BUSDT", "AUSDT") and len(calls) == 2

    def test_rank_out_of_window_is_off(self) -> None:
        store, state = FakeStore(), MarketEventState()
        (out,) = _run(store, state, T + timedelta(minutes=1), rank="0.9")
        assert out.verdict == "off" and not store.rows
