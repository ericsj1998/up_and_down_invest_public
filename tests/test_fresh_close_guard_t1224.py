"""신호 신선도 선언 검사와 같은 신호 봉 재진입 속성 (T1224) — 이름 없는 합성 매매법으로만 잰다.

판은 그 종목을 가진 첫 다리의 축으로 걷는다. 그 축보다 긴 신호 TF 다리는 같은 닫힌 신호 봉을
걸음마다 다시 본다 — 신선도 문이 없으면 손절 뒤 다음 걸음에 같은 신호로 다시 든다. 선언 검사는 그런
다리가 문 값 또는 "일부러 끔(까닭)" 을 반드시 밝히게 한다.
"""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
import yaml

from updown.analysis.playbook.select import (
    PlaybookConfigError,
    fresh_close_status,
    load_playbooks,
    stale_signal_gaps,
    unguarded_stale_legs,
)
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
from updown.common.domain.setup import (
    EntryLeg,
    EntryTrigger,
    StopCandidate,
    StopPolicyHint,
    TakeProfitStep,
    TradeSetup,
)
from updown.orchestration.playbook_run import Proposal
from updown.orchestration.walkforward import Ledger, Seal, SealedFeed, Session
from updown.orchestration.walkforward.ledger import Outcome
from updown.orchestration.walkforward.session import Snapshot

H1, H4, M15, D1 = Timeframe.H1, Timeframe.H4, Timeframe.M15, Timeframe.D1


# ── 선언 로드 검사 ─────────────────────────────────────────────────────────────


def _block(frame: str, **more: Any) -> dict[str, Any]:
    return {
        "version": "0.1.0",
        "market_groups": ["코인"],
        "timeframe": frame,
        "regimes": ["ANY"],
        "primary_family": "TREND",
        "setups": ["x"],
        **more,
    }


def _wrap(*members: str, **more: Any) -> dict[str, Any]:
    return {
        "version": "1.0.0",
        "market_groups": ["코인"],
        "timeframe": "1h",
        "regimes": ["ANY"],
        "primary_family": "TREND",
        "bundle": list(members),
        **more,
    }


def _load(tmp_path: Path, books: dict[str, Any]) -> tuple[Playbook, ...]:
    target = tmp_path / "playbooks.yml"
    target.write_text(yaml.safe_dump({"playbooks": books}, allow_unicode=True), encoding="utf-8")
    return load_playbooks(target)


class TestLoadCheck:
    def test_slower_member_without_status_fails_to_load(self, tmp_path: Path) -> None:
        books = {"fast": _block("1h"), "slow": _block("4h"), "wrap": _wrap("fast", "slow")}
        with pytest.raises(PlaybookConfigError, match=r"wrap/slow\(신호 4h · 판 축 1h"):
            _load(tmp_path, books)

    @pytest.mark.parametrize(
        ("more", "status"),
        [
            ({"fresh_close_hours": 1}, "hours"),
            ({"fresh_close_minutes": 10}, "minutes"),
            ({"fresh_close_off": "연구도 늦은 걸음에 든다"}, "off"),
        ],
    )
    def test_each_status_satisfies(self, tmp_path: Path, more: dict[str, Any], status: str) -> None:
        books = {"fast": _block("1h"), "slow": _block("4h", **more), "wrap": _wrap("fast", "slow")}
        got = {b.playbook_id: b for b in _load(tmp_path, books)}
        assert fresh_close_status(got["slow"]) == status
        assert fresh_close_status(got["fast"]) is None  # 첫 자리 · 같은 축은 밝힐 것 없음

    def test_off_is_trimmed_and_behaves_like_none(self, tmp_path: Path) -> None:
        books = {"slow": _block("4h", fresh_close_off="  까닭  ")}
        got = _load(tmp_path, books)[0]
        assert got.fresh_close_off == "까닭"
        assert got.fresh_close_hours is None and got.fresh_close_minutes is None

    @pytest.mark.parametrize(
        "more",
        [
            {"fresh_close_off": "까닭", "fresh_close_hours": 1},
            {"fresh_close_off": "까닭", "fresh_close_minutes": 10},
            {"fresh_close_off": "   "},
            {"fresh_close_off": 3},
        ],
    )
    def test_bad_off_is_a_config_error(self, tmp_path: Path, more: dict[str, Any]) -> None:
        with pytest.raises(PlaybookConfigError, match="fresh_close_off"):
            _load(tmp_path, {"slow": _block("4h", **more)})

    def test_slower_first_member_needs_nothing(self, tmp_path: Path) -> None:
        # 4H 다리가 앞이면 판은 4H 로 걷고 1H 다리는 봉 사이 보조 판정(짧은 축)이다.
        books = {"slow": _block("4h"), "fast": _block("1h"), "wrap": _wrap("slow", "fast")}
        assert len(_load(tmp_path, books)) == 3

    def test_fastest_axis_comes_from_any_earlier_member(self, tmp_path: Path) -> None:
        books = {
            "slow": _block("4h"),
            "tiny": _block("15m", fresh_close_minutes=10),
            "mid": _block("1h"),
            "wrap": _wrap("slow", "tiny", "mid"),
        }
        with pytest.raises(PlaybookConfigError, match=r"wrap/mid\(신호 1h · 판 축 15m"):
            _load(tmp_path, books)

    def test_superseded_bundle_is_not_checked(self, tmp_path: Path) -> None:
        books = {
            "fast": _block("1h"),
            "slow": _block("4h"),
            "new": _block("1h"),
            "wrap": _wrap("fast", "slow", superseded_by="new"),
        }
        assert len(_load(tmp_path, books)) == 4

    def test_members_that_never_propose_are_exempt(self, tmp_path: Path) -> None:
        engine = _block("1d", engine="index_engine")
        bare = _block("4h", setups=[])
        books = {
            "fast": _block("1h"),
            "eng": engine,
            "bare": bare,
            "wrap": _wrap("fast", "eng", "bare"),
        }
        assert len(_load(tmp_path, books)) == 4


def _book(name: str, frame: Timeframe, **more: Any) -> Playbook:
    return Playbook(
        playbook_id=name,
        version="0",
        market_groups=(MarketGroup.COIN,),
        timeframe=frame,
        regimes=(),
        primary_family=Family.TREND,
        setups=("x",),
        hold_through_turn=True,
        full_ride=True,
        stop_mode="touch",
        **more,
    )


class TestPureChecks:
    def test_gaps_follow_bundle_order(self) -> None:
        fast, slow = _book("fast", H1), _book("slow", H4)
        wrap = replace(_book("wrap", H1), bundle=("fast", "slow"), setups=())
        gaps = stale_signal_gaps((fast, slow, wrap))
        assert [(g.bundle, g.leg, g.signal_frame, g.fastest_axis) for g in gaps] == [
            ("wrap", "slow", H4, H1)
        ]

    def test_unguarded_legs_on_a_board(self) -> None:
        fast, slow, day = _book("fast", H1), _book("slow", H4), _book("day", D1)
        assert [b.playbook_id for b in unguarded_stale_legs((fast, slow, day), H1)] == [
            "slow",
            "day",
        ]
        assert [b.playbook_id for b in unguarded_stale_legs((slow, day), H4)] == ["day"]
        gated = replace(day, fresh_close_hours=1)
        off = replace(slow, fresh_close_off="까닭")
        assert unguarded_stale_legs((fast, off, gated), H1) == ()


# ── 세션 속성: 손절 뒤 같은 신호 봉으로 다시 안 든다 ─────────────────────────────

INST = Instrument(Market.GATE, "AAA_USDT", "합성 종목", AssetType.COIN, Currency.USD)
START = datetime(2026, 1, 1, tzinfo=UTC)
SIGNAL_CLOSE = START + timedelta(hours=20)
"""4H 신호 봉(16:00 ~ 20:00)이 닫힌 시각 — 그 봉이 마지막 닫힌 4H 봉인 걸음은 20 ~ 23 시."""
HOURS = 32
"""봉인 길이 — 4H 봉이 봉인 끝까지 차도록 4 의 배수."""
FAST = _book("fast", H1)


def _bar(frame: Timeframe, ts: datetime, low: Decimal = Decimal(99)) -> Candle:
    return Candle(
        instrument=INST,
        timeframe=frame,
        ts=ts,
        open=Decimal(100),
        high=Decimal(101),
        low=low,
        close=Decimal(100),
        volume=Decimal(10),
    )


def _setup() -> TradeSetup:
    return TradeSetup(
        setup_type="test",
        rule_version="1.0",
        entry_trigger=EntryTrigger.TOUCH,
        entry_plan=(EntryLeg(price=Decimal(100), ratio=Decimal(1)),),
        avg_entry=Decimal(100),
        stop_loss=Decimal(94),
        stop_candidates=(StopCandidate(price=Decimal(94), timeframe=H4, source="test"),),
        tp_ladder=(TakeProfitStep(price=Decimal(130), ratio=Decimal(1), then=None),),
        stop_policy_hint=StopPolicyHint(never_lower=True, trailing=None),
        rr_ratio=Decimal(5),
        confidence=0.5,
        evidence=(),
    )


def _feed(dip_hour: int | None = None) -> SealedFeed:
    h1 = [
        _bar(H1, START + timedelta(hours=i), Decimal(90) if i == dip_hour else Decimal(99))
        for i in range(HOURS)
    ]
    h4 = [_bar(H4, START + timedelta(hours=4 * i)) for i in range(HOURS // 4)]
    return SealedFeed({H1: h1, H4: h4}, Seal(start=START, end=START + timedelta(hours=HOURS)))


def _walk(slow: Playbook, monkeypatch: pytest.MonkeyPatch, axis: Timeframe = H1) -> Session:
    """판 축 `axis` 로 하루를 걷는다 — 신호 봉이 닫힌 걸음에 들고 다음 1H 봉 꼬리(90)에 손절."""
    session = Session(
        instrument=INST,
        playbooks=(FAST, slow) if axis is H1 else (slow,),
        feed=_feed(dip_hour=20),
        ledger=Ledger(seed_cash=Decimal(10_000), leverage=Decimal(6)),
        step_frame=axis,
    )

    def look(self: Session, at: datetime | None = None) -> Snapshot:
        # 탐지기 대역 — 마지막 닫힌 4H 봉이 신호 봉인 동안 같은 후보를 낸다(실제 탐지기 꼴).
        del at
        live = SIGNAL_CLOSE <= self.cursor < SIGNAL_CLOSE + timedelta(hours=4)
        found = (Proposal(playbook=slow, setup=_setup()),) if live else ()
        return Snapshot(at=self.cursor, proposals=found, trend={}, has_box=False)

    monkeypatch.setattr(Session, "look", look)
    while session.step() is not None:
        pass
    return session


def _slow_trades(session: Session, slow: Playbook) -> list[Any]:
    return [r for r in session.ledger.records if r.playbook == slow.attribution]


class TestSameSignalBarReentry:
    def test_without_a_gate_the_stale_signal_reenters_after_the_stop(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # 일부러 끈 꼴(`fresh_close_off`)은 문 없음과 같다 — 틈이 무엇인지 고정해 둔다.
        slow = _book("slow", H4, fresh_close_off="시험")
        trades = _slow_trades(_walk(slow, monkeypatch), slow)
        assert len(trades) == 2
        first, second = trades
        assert first.opened_at == SIGNAL_CLOSE - timedelta(hours=1)  # 결정 봉(19 ~ 20 시) 시작
        assert first.outcome is Outcome.STOP_LOSS
        assert second.opened_at == SIGNAL_CLOSE  # 손절 다음 걸음 · 같은 신호 봉
        assert second.planned_stop == first.planned_stop

    def test_first_hour_gate_blocks_the_same_signal_after_the_stop(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        slow = _book("slow", H4, fresh_close_hours=1)
        session = _walk(slow, monkeypatch)
        trades = _slow_trades(session, slow)
        assert len(trades) == 1 and trades[0].outcome is Outcome.STOP_LOSS
        assert session.funnel.get("gate:fresh_close", 0) == 3  # 21 · 22 · 23 시 걸음
        codes = {(b.code, b.at) for b in session.blocked_recent}
        assert ("gate:fresh_close", SIGNAL_CLOSE + timedelta(hours=1)) in codes

    @pytest.mark.parametrize("more", [{"fresh_close_hours": 1}, {"fresh_close_off": "시험"}])
    def test_board_on_the_signal_axis_is_unchanged(
        self, monkeypatch: pytest.MonkeyPatch, more: dict[str, Any]
    ) -> None:
        # 신호 TF 로 걷는 판은 신호 봉마다 한 걸음 — 문이 있든 없든 한 번만 든다.
        slow = _book("slow", H4, **more)
        trades = _slow_trades(_walk(slow, monkeypatch, axis=H4), slow)
        assert len(trades) == 1


class TestShadowedCandidates:
    def test_second_candidate_of_the_same_step_is_recorded(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # 첫 후보가 문(신선도)에 막혀도 뒤 후보는 이 걸음에 시도되지 않는다 — 그 사실을 남긴다.
        gated = _book("gated", H4, fresh_close_hours=1)
        other = _book("other", H4, fresh_close_off="시험")
        session = Session(
            instrument=INST,
            playbooks=(FAST, gated, other),
            feed=_feed(),
            ledger=Ledger(seed_cash=Decimal(10_000), leverage=Decimal(6)),
            step_frame=H1,
        )
        pair = (Proposal(playbook=gated, setup=_setup()), Proposal(playbook=other, setup=_setup()))

        def look(self: Session, at: datetime | None = None) -> Snapshot:
            del at
            live = self.cursor == SIGNAL_CLOSE + timedelta(hours=1)  # 신호 봉 마감 1 시간 뒤
            found = pair if live else ()
            return Snapshot(at=self.cursor, proposals=found, trend={}, has_box=False)

        monkeypatch.setattr(Session, "look", look)
        while session.step() is not None:
            pass
        assert not session.ledger.records  # 첫 후보는 막히고 뒤 후보는 시도되지 않았다(진입 그대로)
        rows = {(b.leg, b.code) for b in session.blocked_recent}
        assert (gated.attribution, "gate:fresh_close") in rows
        assert (other.attribution, "shadowed_by_first") in rows
