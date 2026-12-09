"""무리 단위 청산(T1275 D) — 판정 함수 · 선언 · 펀드 다리 저장본 (합성 값만).

같은 결정 봉에 든 매매들을 한 무리로 보고, 결정 봉 마감 뒤 축 봉 끝마다 무리 값(열린 매매
평가 몫 + 닫힌 매매 확정 몫)이 무리 위험(무게 x 셋업 손절 거리)의 문턱 배 아래로 처음
내려가면 열린 매매를 모두 닫는다. 여기 값은 모두 합성 값이다(선언 값 · 연구 숫자가 아니다).
"""

from __future__ import annotations

import dataclasses
import random
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

import pytest

from updown.analysis.playbook import select
from updown.analysis.playbook.select import PlaybookConfigError
from updown.analysis.playbook.types import ClusterExit
from updown.common.domain.instrument import Timeframe
from updown.decision.cluster_exit import (
    ClusterMember,
    MemberMark,
    check_times,
    cluster_check,
    cluster_exit_due,
    cluster_risk,
    cluster_value,
    due_check,
    open_value,
)
from updown.orchestration.rebalancer.legs import FundLeg

B0 = datetime(2026, 3, 2, 10, 0, tzinfo=UTC)
H = timedelta(hours=1)
RULE = ClusterExit(min_members=4, loss_frac=Decimal("0.5"), timeframe=Timeframe("1h"), check_bars=6)


def _m(tid: str, **kw: Any) -> ClusterMember:
    base: dict[str, Any] = {
        "trade_id": tid,
        "side": 1,
        "weight": Decimal("0.5"),
        "stop_pct": Decimal(4),
    }
    base.update(kw)
    return ClusterMember(**base)


# ── 점검 시각 ──────────────────────────────────────────────────────────


class TestCheckTimes:
    def test_checks_start_one_bar_after_the_decision_bar_closes(self) -> None:
        got = check_times(B0, H, 6)
        assert got[0] == B0 + 2 * H and got[-1] == B0 + 7 * H and len(got) == 6

    @pytest.mark.parametrize(
        ("now", "want"),
        [
            (B0 + 2 * H - timedelta(seconds=1), None),
            (B0 + 2 * H, (1, B0 + 2 * H)),
            (B0 + 2 * H + timedelta(minutes=35), (1, B0 + 2 * H)),
            (B0 + 7 * H, (6, B0 + 7 * H)),
            (B0 + 8 * H - timedelta(seconds=1), (6, B0 + 7 * H)),
            (B0 + 8 * H, None),
        ],
    )
    def test_due_check_is_the_latest_finished_check(
        self, now: datetime, want: tuple[int, datetime] | None
    ) -> None:
        assert due_check(B0, H, 6, now) == want

    def test_due_check_matches_check_times(self) -> None:
        for h, t in enumerate(check_times(B0, H, 6), start=1):
            assert due_check(B0, H, 6, t) == (h, t)

    def test_zero_span_stops(self) -> None:
        with pytest.raises(ValueError):
            due_check(B0, timedelta(0), 6, B0 + 3 * H)


# ── 위험 · 값 · 문턱 ────────────────────────────────────────────────────


class TestValue:
    def test_risk_sums_weight_times_setup_stop(self) -> None:
        got = cluster_risk([_m("a"), _m("b", weight=Decimal(1), stop_pct=Decimal(2))])
        assert got == Decimal("0.5") * 4 / 100 + Decimal(1) * 2 / 100

    def test_risk_is_unknown_when_a_stop_is_unknown(self) -> None:
        assert cluster_risk([_m("a"), _m("b", stop_pct=None)]) is None

    def test_open_value_long_and_short_mirror(self) -> None:
        mark = MemberMark(base=Decimal(100), now=Decimal(97))
        assert open_value(_m("a"), mark) == Decimal("0.5") * Decimal("-0.03")
        assert open_value(_m("a", side=-1), mark) == Decimal("0.5") * Decimal("0.03")

    def test_open_value_adds_the_add_on_from_its_own_base(self) -> None:
        member = _m("a", add_weight=Decimal("0.25"))
        mark = MemberMark(base=Decimal(100), now=Decimal(110), add_base=Decimal(120))
        want = Decimal("0.5") * Decimal("0.1") + Decimal("0.25") * (Decimal(110) / 120 - 1)
        assert open_value(member, mark) == want
        # 불타기 몫이 있는데 기준 종가를 모르면 모른다
        assert open_value(member, MemberMark(base=Decimal(100), now=Decimal(110))) is None

    def test_open_value_unknown_without_a_base(self) -> None:
        assert open_value(_m("a"), MemberMark(base=Decimal(0), now=Decimal(1))) is None

    def test_value_mixes_open_marks_and_closed_shares(self) -> None:
        members = [
            _m("a"),
            _m("b", closed=True, closed_value=Decimal("-0.012")),
        ]
        marks = {"a": MemberMark(base=Decimal(50), now=Decimal(49))}
        got = cluster_value(members, marks)
        assert got == Decimal("0.5") * (Decimal(49) / 50 - 1) + Decimal("-0.012")

    def test_value_unknown_when_a_mark_or_a_closed_share_is_unknown(self) -> None:
        marks = {"a": MemberMark(base=Decimal(50), now=Decimal(49))}
        assert cluster_value([_m("a"), _m("b")], marks) is None
        assert cluster_value([_m("a"), _m("b", closed=True)], marks) is None
        # 닫힌 구성원은 종가가 없어도 된다
        closed = _m("b", closed=True, closed_value=Decimal(0))
        assert cluster_value([_m("a"), closed], marks) is not None

    def test_threshold_is_inclusive_and_needs_risk(self) -> None:
        risk = Decimal("0.04")
        assert cluster_exit_due(Decimal("-0.02"), risk, Decimal("0.5"))
        assert not cluster_exit_due(Decimal("-0.0199"), risk, Decimal("0.5"))
        assert not cluster_exit_due(Decimal("-1"), Decimal(0), Decimal("0.5"))

    def test_check_reports_the_values_it_made(self) -> None:
        members = [_m("a"), _m("b"), _m("c", closed=True, closed_value=Decimal("-0.01"))]
        marks = {
            "a": MemberMark(base=Decimal(10), now=Decimal("9.5")),
            "b": MemberMark(base=Decimal(20), now=Decimal(19)),
        }
        got = cluster_check(members, marks, Decimal("0.5"))
        assert got is not None
        assert got.members == 3 and got.open == 2
        assert got.risk == Decimal("0.06")
        assert got.value == Decimal("-0.060")  # -0.025 - 0.025 - 0.01
        assert got.ratio == got.value / got.risk and got.hit
        assert cluster_check(members, {}, Decimal("0.5")) is None

    @pytest.mark.parametrize("seed", range(12))
    def test_matches_a_plain_float_formula(self, seed: int) -> None:
        """부동소수 기준 식(설계 §3-6 ① 의 식 그대로)과 같은 답 · 같은 값."""
        rnd = random.Random(seed)
        members: list[ClusterMember] = []
        marks: dict[str, MemberMark] = {}
        rc = v = 0.0
        for i in range(rnd.randint(3, 6)):
            w, s = rnd.uniform(0.1, 1.2), rnd.uniform(1, 9)
            rc += w * s / 100
            tid = f"t{i}"
            if rnd.random() < 0.3:
                share = rnd.uniform(-0.03, 0.02)
                v += share
                members.append(
                    _m(tid, weight=Decimal(str(w)), stop_pct=Decimal(str(s)), closed=True,
                       closed_value=Decimal(str(share)))
                )  # fmt: skip
                continue
            p0 = rnd.uniform(1, 100)
            pt = p0 * rnd.uniform(0.9, 1.05)
            aw = rnd.choice([0.0, rnd.uniform(0.1, 0.5)])
            pa = p0 * rnd.uniform(0.98, 1.08)
            v += w * (pt / p0 - 1) + (aw * (pt / pa - 1) if aw else 0.0)
            members.append(
                _m(
                    tid,
                    weight=Decimal(str(w)),
                    stop_pct=Decimal(str(s)),
                    add_weight=Decimal(str(aw)),
                )
            )
            marks[tid] = MemberMark(
                base=Decimal(str(p0)), now=Decimal(str(pt)), add_base=Decimal(str(pa))
            )
        got = cluster_check(members, marks, Decimal("0.5"))
        assert got is not None
        assert abs(float(got.value) - v) < 1e-9 and abs(float(got.risk) - rc) < 1e-12
        assert got.hit is (v <= -0.5 * rc)


# ── 선언 · 다리 ────────────────────────────────────────────────────────


class TestDeclaration:
    def test_parses(self) -> None:
        raw = {"min_members": 4, "loss_frac": "0.5", "timeframe": "1h", "check_bars": 6}
        assert select.cluster_exit(raw, "x") == RULE

    @pytest.mark.parametrize(
        "raw",
        [
            {},
            {"min_members": 4, "loss_frac": "0.5", "timeframe": "1h"},
            {"min_members": 1, "loss_frac": "0.5", "timeframe": "1h", "check_bars": 6},
            {"min_members": "4", "loss_frac": "0.5", "timeframe": "1h", "check_bars": 6},
            {"min_members": True, "loss_frac": "0.5", "timeframe": "1h", "check_bars": 6},
            {"min_members": 4, "loss_frac": True, "timeframe": "1h", "check_bars": 6},
            {"min_members": 4, "loss_frac": "0", "timeframe": "1h", "check_bars": 6},
            {"min_members": 4, "loss_frac": "0.5", "timeframe": "7x", "check_bars": 6},
            {"min_members": 4, "loss_frac": "0.5", "timeframe": "1h", "check_bars": 0},
            {"min_members": 4, "loss_frac": "0.5", "timeframe": "1h", "check_bars": 6, "x": 1},
            "4",
        ],
    )
    def test_rejects_nonsense(self, raw: Any) -> None:
        with pytest.raises(PlaybookConfigError):
            select.cluster_exit(raw, "x")

    def test_text_axis_becomes_a_timeframe(self) -> None:
        """펀드 재현 `--set` 은 사전으로 선언 형을 바로 짓는다 — 파서가 지은 것과 같아야 한다."""
        made = ClusterExit(
            min_members=4, loss_frac=Decimal("0.5"), timeframe=_any("1h"), check_bars=6
        )
        assert made == RULE and isinstance(made.timeframe, Timeframe)


def _any(value: object) -> Any:
    return value


def _leg(rule: ClusterExit | None) -> FundLeg:
    return FundLeg(
        playbook="leg_a",
        attribution="leg_a@0.1.0",
        symbols=("A", "B"),
        leverage=Decimal(6),
        exposure=Decimal(4),
        timeframe="1h",
        slots=4,
        cluster_exit=rule,
    )


class TestFundLeg:
    def test_saved_form_is_unchanged_without_the_rule(self) -> None:
        assert "cluster_exit" not in _leg(None).to_dict()
        assert FundLeg.from_dict(_leg(None).to_dict()).cluster_exit is None

    def test_round_trip(self) -> None:
        leg = _leg(RULE)
        saved = leg.to_dict()
        assert saved["cluster_exit"] == {
            "min_members": 4,
            "loss_frac": "0.5",
            "timeframe": "1h",
            "check_bars": 6,
        }
        assert FundLeg.from_dict(saved) == leg


# ── 펀드 책(판을 건너 묻기) ────────────────────────────────────────────


LEG = "leg_a@0.1.0"


def _rec(trade: str, **kw: Any) -> Any:
    from updown.orchestration.walkforward.ledger import Actor, Outcome, TradeRecord

    base: dict[str, Any] = {
        "trade_id": trade,
        "playbook": LEG,
        "actor": Actor.SYSTEM,
        "placed_at": B0 + timedelta(minutes=55),
        "opened_at": B0 + timedelta(minutes=55),
        "entry": Decimal(100),
        "planned_stop": Decimal(97),
        "setup_stop": Decimal(96),
        "outcome": Outcome.OPEN,
        "leverage": Decimal(3),
        "margin_used": Decimal(100),
    }
    base.update(kw)
    return TradeRecord(**base)


class _Port:
    """구성원 · 종가를 주는 가짜 판 포트(`ClusterSource`)."""

    def __init__(self, records: list[Any], closes: dict[datetime, Decimal]) -> None:
        self.records = records
        self.closes = closes

    def cluster_records_of(self, leg: str, start: datetime, end: datetime) -> list[Any]:
        return [r for r in self.records if r.playbook == leg and start <= r.placed_at < end]

    def record_of(self, trade_id: str) -> Any:
        return next((r for r in self.records if r.trade_id == trade_id), None)

    def close_at(self, frame: Timeframe, end: datetime) -> Decimal | None:  # noqa: ARG002
        return self.closes.get(end)


def _closes(*after: str) -> dict[datetime, Decimal]:
    """결정 봉 종가 100 · 점검 봉 끝마다 받은 종가."""
    out = {B0 + H: Decimal(100)}
    for i, px in enumerate(after, start=2):
        out[B0 + i * H] = Decimal(px)
    return out


def _book(ports: dict[str, Any], rule: ClusterExit | None = None) -> Any:
    from updown.orchestration.rebalancer.cluster_exit import ClusterExitBook
    from updown.orchestration.rebalancer.memory import ClusterState

    small = ClusterExit(3, Decimal("0.5"), Timeframe("1h"), 6) if rule is None else rule
    return ClusterExitBook(ports=ports, rules={LEG: small}, slots={LEG: 6}, state=ClusterState())


def _three(closes: dict[datetime, Decimal]) -> dict[str, Any]:
    return {s: _Port([_rec(f"t{s}")], dict(closes)) for s in ("A", "B", "C")}


class TestBook:
    """무게 3 ÷ 6 · 셋업 손절 4% 셋 → 위험 0.06 · 문턱 0.5 → 값 -0.03 이하면 닫는다."""

    def test_hits_once_and_every_member_gets_the_same_answer(self) -> None:
        ports = _three(_closes("99", "97"))
        book = _book(ports)
        a = ports["A"].records[0]
        first = book.cluster_verdict(a, B0 + 2 * H)
        assert first is not None and first.hit is False and first.at == B0 + 2 * H
        hit = book.cluster_verdict(a, B0 + 3 * H)
        assert hit is not None and hit.hit and hit.check is not None
        assert hit.check.risk == Decimal("0.06") and hit.check.value == Decimal("-0.045")
        # 늦게 묻는 판도 · 종가를 몰라도 같은 답(무리마다 한 번)
        ports["B"].closes.clear()
        late = book.cluster_verdict(ports["B"].records[0], B0 + 3 * H + timedelta(minutes=40))
        assert late is not None and late.hit and late.at == B0 + 3 * H
        assert book.closing_ids(B0 + 4 * H) == frozenset({"tA", "tB", "tC"})
        stats = book.stats()
        assert stats["counts"] == {"formed": 1, "checks": 2, "hit": 1}
        row = stats["hits"][0]
        assert row["h"] == 2 and row["members"] == 3 and row["open"] == 3
        assert row["closes"] == {"tA": "97", "tB": "97", "tC": "97"}

    def test_unknown_close_waits_and_is_not_remembered(self) -> None:
        ports = _three(_closes("97"))
        del ports["C"].closes[B0 + 2 * H]
        book = _book(ports)
        got = book.cluster_verdict(ports["A"].records[0], B0 + 2 * H)
        assert got is not None and got.hit is None and got.at == B0 + 2 * H
        ports["C"].closes[B0 + 2 * H] = Decimal(97)
        again = book.cluster_verdict(ports["A"].records[0], B0 + 2 * H + timedelta(minutes=5))
        assert again is not None and again.hit

    def test_too_few_members_or_outside_the_window(self) -> None:
        ports = _three(_closes("90"))
        del ports["C"]
        book = _book(ports)
        assert book.cluster_verdict(ports["A"].records[0], B0 + 2 * H) is None
        full = _book(_three(_closes("90")))
        rec = _rec("tA")
        assert full.cluster_verdict(rec, B0 + 2 * H - timedelta(seconds=1)) is None
        assert full.cluster_verdict(rec, B0 + 8 * H) is None
        assert full.cluster_verdict(_rec("x", playbook="other@1"), B0 + 2 * H) is None

    def test_unknown_setup_stop_is_unknown(self) -> None:
        ports = _three(_closes("90"))
        ports["B"].records[0] = _rec("tB", setup_stop=None)
        got = _book(ports).cluster_verdict(ports["A"].records[0], B0 + 2 * H)
        assert got is not None and got.hit is None

    def test_a_member_closed_before_the_check_counts_its_realized_share(self) -> None:
        from updown.orchestration.walkforward.ledger import Outcome, member_pnl

        ports = _three(_closes("99", "99"))
        closed = _rec(
            "tC",
            outcome=Outcome.STOP_LOSS,
            closed_at=B0 + 2 * H,
            exit_price=Decimal(96),
            cost_pct=Decimal("0.001"),
        )
        ports["C"].records[0] = closed
        book = _book(ports)
        # 2 번째 점검(B0 + 3H)엔 닫힌 몫 · 1 번째(B0 + 2H)엔 아직 열려 있었다(청산 시각 = 점검 시각)
        got = book.cluster_verdict(ports["A"].records[0], B0 + 3 * H)
        share = member_pnl(closed) / (Decimal(100) * 6)
        assert got is not None and got.check is not None and got.check.open == 2
        assert got.check.value == Decimal("0.5") * Decimal("-0.01") * 2 + share

    def test_add_on_counts_only_when_decided_before_the_check(self) -> None:
        ports = _three(_closes("110", "110", "110"))
        added = _rec(
            "tA",
            add_exposure=Decimal(3),
            add_price=Decimal(105),
            add_at=B0 + 3 * H,
        )
        ports["A"].records[0] = added
        book = _book(ports, ClusterExit(3, Decimal("50"), Timeframe("1h"), 6))
        at_add = book.cluster_verdict(added, B0 + 3 * H)
        after = book.cluster_verdict(added, B0 + 4 * H)
        assert at_add is not None and at_add.check is not None
        assert after is not None and after.check is not None
        base = Decimal("0.5") * Decimal("0.1") * 3
        assert at_add.check.value == base  # 같은 시각 불타기는 그 점검에 안 든다
        assert after.check.value == base + Decimal("0.5") * (Decimal(110) / 105 - 1)

    def test_the_ledger_note_brings_a_hit_back_after_a_restart(self) -> None:
        from updown.orchestration.walkforward.ledger import Outcome

        ports = _three(_closes("99"))
        ports["C"].records[0] = _rec(
            "tC",
            outcome=Outcome.SIGNAL_EXIT,
            closed_at=B0 + 2 * H,
            exit_price=Decimal(99),
            note=f"cluster_exit:{B0.isoformat()}",
        )
        book = _book(ports)
        got = book.cluster_verdict(ports["A"].records[0], B0 + 3 * H)
        assert got is not None and got.hit and got.check is None
        assert book.stats()["counts"].get("rebuilt") == 1

    def test_same_inputs_same_answer(self) -> None:
        """시각 · 난수 없이 결정론 — 같은 포트 · 같은 시각이면 같은 답."""
        a = _book(_three(_closes("99", "97"))).cluster_verdict(_rec("tA"), B0 + 3 * H)
        b = _book(_three(_closes("99", "97"))).cluster_verdict(_rec("tA"), B0 + 3 * H)
        assert a == b


class TestBoardOrder:
    """판 차례 — 같은 점검 봉 안에 손절로 닫힌 구성원을 묻는 판이 어떻게 보나 (T1275 호출 5).

    판은 따로 걷는다. 구성원 C 가 점검 봉 안에서 손절로 닫혔을 때(손절 95 · 점검 종가 99 로
    되돌림), 묻는 판 A 가 C 의 판보다 먼저 묻느냐에 따라 C 가 "닫힌 몫(손절 값)" 인지 "열린
    몫(점검 종가)" 인지가 갈릴 수 있다. 측정은 늘 닫힌 몫이다. 무게 3 ÷ 6 · 셋업 손절 4% 셋 →
    위험 0.06 · 문턱 0.5 → 값 -0.03 이하면 닫는다. A · B 는 점검 종가 99 (몫 -0.005 씩).
    닫힌 몫 C = 3 x (95 ÷ 100 - 1) x 100 ÷ (100 x 6) = -0.025 → 합 -0.035 → 걸림.
    열린 몫 C = 0.5 x (99 ÷ 100 - 1) = -0.005 → 합 -0.015 → 안 걸림.
    """

    AT = B0 + 2 * H  # 첫 점검(결정 봉 마감 + 한 봉)

    def _stopped(self) -> Any:
        from updown.orchestration.walkforward.ledger import Outcome

        return _rec(
            "tC",
            outcome=Outcome.STOP_LOSS,
            closed_at=self.AT - timedelta(minutes=5),  # 점검 봉 안(5 분봉 시작 이름표)
            exit_price=Decimal(95),
        )

    def test_member_board_walked_first_counts_the_stop(self) -> None:
        """C 의 판이 먼저 걸었다(손절을 원장에 적음) → 닫힌 몫 → 걸림(측정과 같음)."""
        ports = _three(_closes("99"))
        ports["C"].records[0] = self._stopped()
        got = _book(ports).cluster_verdict(ports["A"].records[0], self.AT)
        assert got is not None and got.hit is True and got.check is not None
        assert got.check.open == 2

    def test_sealed_feeds_defer_until_the_member_board_walks(self) -> None:
        """재현(봉인 급전 · 받은 봉 = 커서까지) — A 가 먼저 물으면 C 의 점검 종가를 아직 몰라
        모름 → C 가 걸어 손절을 적은 뒤 다시 물으면 닫힌 몫 → 걸림. **차례를 바꿔도 같은 답**
        (측정과 같음)."""
        ports = _three(_closes("99"))
        del ports["C"].closes[self.AT]  # C 의 판이 아직 그 봉을 안 걸었다(관측 = 커서까지)
        book = _book(ports)
        first = book.cluster_verdict(ports["A"].records[0], self.AT)
        assert first is not None and first.hit is None  # 모름 — 기억 안 함 · 다시 묻는다
        ports["C"].records[0] = self._stopped()
        ports["C"].closes[self.AT] = Decimal(99)  # C 가 걸었다 — 봉을 받았고 손절도 적었다
        again = book.cluster_verdict(ports["A"].records[0], self.AT + timedelta(minutes=5))
        assert again is not None and again.hit is True and again.at == self.AT

    def test_live_received_bar_before_the_stop_is_booked_counts_the_close(self) -> None:
        """🔵 실계좌 꼴(받은 봉 = 커서로 안 자름) — C 의 판이 봉은 받았는데 손절을 아직 원장에 안
        적었으면 C 를 열린 몫(점검 종가)으로 본다 → 안 걸림 · 그 답을 기억해 C 가 닫힌 뒤 묻는 판도
        같은 답. **차례가 답을 가른다**(측정 = 닫힌 몫) — 설계 §8 D-8 로 올림(고치지 않음)."""
        ports = _three(_closes("99"))
        book = _book(ports)
        first = book.cluster_verdict(ports["A"].records[0], self.AT)
        assert first is not None and first.hit is False
        ports["C"].records[0] = self._stopped()
        later = book.cluster_verdict(ports["B"].records[0], self.AT)
        assert later is not None and later.hit is False  # 기억한 답 — 닫힌 몫으로 다시 안 셈
        fresh = _book(ports).cluster_verdict(ports["B"].records[0], self.AT)
        assert fresh is not None and fresh.hit is True  # 같은 사실을 처음 물었으면 걸렸다


class TestBridgeAndRecord:
    def test_members_are_filled_system_records_in_the_bar(self) -> None:
        from updown.orchestration.rebalancer.live_adapter import SessionBridge
        from updown.orchestration.walkforward.ledger import Actor, Ledger, Outcome

        class _S:
            def __init__(self, records: list[Any]) -> None:
                self.ledger = Ledger(seed_cash=Decimal(1000))
                self.ledger.records = records

        records = [
            _rec("a"),
            _rec("b", outcome=Outcome.PENDING, opened_at=None),
            _rec("c", outcome=Outcome.CANCELLED),
            _rec("d", actor=Actor.ADOPTED),
            _rec("e", playbook="other@1"),
            _rec("f", placed_at=B0 + H),
            _rec("g", outcome=Outcome.STOP_LOSS, closed_at=B0 + 2 * H, exit_price=Decimal(96)),
        ]
        bridge = SessionBridge(session=_S(records))  # type: ignore[arg-type]
        got = [r.trade_id for r in bridge.cluster_records_of(LEG, B0, B0 + H)]
        assert got == ["a", "g"]
        assert bridge.record_of("g") is records[-1] and bridge.record_of("zz") is None

    def test_setup_stop_is_kept_by_closing_replacing_and_the_store(self) -> None:
        import dataclasses

        from updown.orchestration.walkforward.ledger import Ledger, Outcome
        from updown.orchestration.walkforward.store import add_from_json, add_to_json

        rec = _rec("a")
        done = rec.closed(at=B0 + 2 * H, price=Decimal(96), outcome=Outcome.STOP_LOSS)
        assert done.setup_stop == Decimal(96)
        ledger = Ledger(seed_cash=Decimal(1000))
        ledger.add(rec)
        ledger.replace(dataclasses.replace(rec, setup_stop=None, note="x"))
        assert ledger.records[0].setup_stop == Decimal(96)
        assert add_to_json(_rec("b", setup_stop=None)) is None  # 비면 덩어리 꼴 그대로(NULL)
        blob = add_to_json(rec)
        assert blob is not None and blob["setup_stop"] == "96"
        assert add_from_json(blob)["setup_stop"] == Decimal(96)


class TestWiring:
    def test_needs_memory_and_wires_the_skip_into_the_open_risk_gate(self) -> None:
        from updown.analysis.playbook.types import OpenRiskCap
        from updown.orchestration.rebalancer.memory import FundMemory
        from updown.orchestration.rebalancer.wiring import wire_legs

        leg = _leg(RULE)
        with pytest.raises(ValueError, match="무리"):
            wire_legs({}, [leg], lambda: Decimal(0))
        both = dataclasses.replace(_leg(RULE), open_risk=OpenRiskCap(Decimal(9)))
        made = wire_legs({}, [both], lambda: Decimal(0), FundMemory(), lambda: Decimal(1))
        assert made.legs[both.attribution].open_risk_skip is not None
        plain = wire_legs({}, [_leg(None)], lambda: Decimal(0), FundMemory())
        assert plain.legs["leg_a@0.1.0"].open_risk_skip is None


# ── 세션(답을 받아 나가기) ──────────────────────────────────────────────


class _Answer:
    """펀드 책인 척 — 정한 답을 주고 물음을 적는다."""

    def __init__(self, answer: str, wants: bool = True) -> None:
        self.answer = answer
        self.wants = wants
        self.asked: list[tuple[str, datetime]] = []

    def wants_setup_stop(self, leg: str) -> bool:  # noqa: ARG002
        return self.wants

    def cluster_verdict(self, record: Any, now: datetime) -> Any:
        from updown.decision.cluster_exit import ClusterCall

        self.asked.append((record.trade_id, now))
        if self.answer == "none":
            return None
        hit = None if self.answer == "unknown" else self.answer == "hit"
        return ClusterCall(hit, B0, now)


def _sample() -> Any:
    from test_sample_end_to_end import _session  # pyright: ignore[reportPrivateUsage]

    return _session()


def _walked(book: Any = None, limit: int = 20_000) -> Any:
    session = _sample()
    session.fund_exits = book
    for _ in range(limit):
        if session.finished:
            break
        session.step()
    return session


def _records(session: Any) -> list[Any]:
    """기록 전부 — 매매 id 는 판마다 새로 뽑으므로 비운다(나머지 칸은 한 글자도 같아야 한다)."""
    return [dataclasses.replace(r, trade_id="") for r in session.ledger.records]


class TestSession:
    def test_without_a_book_or_an_answer_nothing_changes(self) -> None:
        import dataclasses

        base = _records(_walked())
        assert base
        assert _records(_walked(_Answer("none", wants=False))) == base
        silent = _walked(_Answer("none", wants=True))
        # 책이 셋업 손절을 원하면 그 칸만 찬다(β 앞 = 기록 계획 손절의 처음 값)
        got = [dataclasses.replace(r, setup_stop=None) for r in _records(silent)]
        assert got == base and all(r.setup_stop is not None for r in _records(silent))
        assert not any(key.startswith("cluster_exit") for key in silent.funnel)

    def test_a_hit_closes_by_signal_with_the_note(self) -> None:
        from updown.orchestration.walkforward.ledger import Outcome

        session = _walked(_Answer("hit"))
        noted = [r for r in _records(session) if r.note.startswith("cluster_exit:")]
        assert noted and all(r.outcome is Outcome.SIGNAL_EXIT for r in noted)
        assert noted[0].note == f"cluster_exit:{B0.isoformat()}"
        assert session.funnel.get("cluster_exit", 0) == len(noted)

    def test_unknown_waits_then_the_recheck_closes(self) -> None:
        from updown.orchestration.walkforward.ledger import Outcome

        book = _Answer("unknown")
        session = _sample()
        session.fund_exits = book
        for _ in range(20_000):
            if session.finished or book.asked:
                break
            session.step()
        assert book.asked and session.cluster_waiting is not None
        assert session.funnel.get("cluster_exit:unknown") == 1
        assert session.cluster_recheck() == ()  # 아직 모름 — 안 닫는다 · 같은 점검은 한 번만 센다
        assert session.funnel.get("cluster_exit:unknown") == 1
        book.answer = "hit"
        closed = session.cluster_recheck()
        assert len(closed) == 1 and closed[0].outcome is Outcome.SIGNAL_EXIT
        assert closed[0].note.startswith("cluster_exit:") and session.cluster_waiting is None
        assert session.cluster_recheck() == ()


class TestReplaySweep:
    def test_waiting_boards_are_asked_again_after_every_board_stepped(self) -> None:
        """재현 하네스 — 같은 시각 판들이 다 걸은 뒤 미룬 판을 다시 묻고 걸음 뒤 일을 한다."""
        from test_fund_replay_harness import START, ScriptSession
        from updown.orchestration.fund_replay.harness import FundReplay, ReplayBoard, assemble
        from updown.orchestration.fund_replay.runner_rules import ContractSpec
        from updown.orchestration.walkforward.ledger import Outcome

        class _Waiting(ScriptSession):
            def __init__(self, symbol: str, script: dict[int, tuple[str, Decimal]]) -> None:
                super().__init__(symbol, script)
                self.fund_exits: Any = object()
                self.cluster_waiting: datetime | None = None
                self.asked = 0

            def step(self) -> None:
                super().step()
                if self._n == 2:  # pyright: ignore[reportPrivateUsage]
                    self.cluster_waiting = self.cursor

            def cluster_recheck(self) -> tuple[Any, ...]:
                self.asked += 1
                self.cluster_waiting = None
                rec = self.ledger.find("AAA_USDT-1")
                assert rec is not None
                done = dataclasses.replace(
                    rec.closed(at=self.cursor, price=Decimal(140), outcome=Outcome.SIGNAL_EXIT),
                    note=f"cluster_exit:{START.isoformat()}",
                )
                self.ledger.replace(done)
                return (done,)

        a = _Waiting("AAA_USDT", {1: ("open", Decimal(130)), 2: ("mark", Decimal(140))})
        b = ScriptSession("BBB_USDT", {1: ("open", Decimal(5000))})
        boards = [
            ReplayBoard(symbol="AAA_USDT", session=cast_any(a), spec=ContractSpec(Decimal(1))),
            ReplayBoard(symbol="BBB_USDT", session=cast_any(b), spec=ContractSpec(Decimal(1))),
        ]
        coordinator = assemble(boards, legs=(), capital=Decimal(1000), slots=2)
        a.fund_exits = object()  # 배선이 선언 없는 펀드라 None 을 끼웠다 — 책이 있는 척
        result = FundReplay(boards, coordinator, ref_4h=(), seed=1).run(
            START, START + timedelta(hours=4)
        )
        rec = a.ledger.find("AAA_USDT-1")
        assert a.asked == 1 and rec is not None and rec.outcome is Outcome.SIGNAL_EXIT
        assert ("AAA_USDT", "close") in [(e.symbol, e.kind) for e in result.events]
        assert result.cluster == {"counts": {}, "hits": [], "fills": []}


# ── 러너 다시 묻기(감시 루프 `_retry_cluster_exits`) ──────────────────────


class _WaitingShares:
    """무리 답을 미룬 몫 모드 세션인 척 — 다시 물으면 정한 몫을 신호 청산 + 무리 표로 닫는다.

    실제 세션 `cluster_recheck` 와 같은 꼴: 미룬 것이 없으면 아무것도 안 하고, 아직 모르면 다시
    미루고, 이미 닫힌 몫은 다시 안 닫는다. `fault` 가 있으면 원장을 닫은 **뒤** 던진다(저널 ·
    기록 적재 실패 흉내).
    """

    def __init__(
        self,
        ledger: Any,
        close: tuple[str, ...],
        *,
        answer: str = "hit",
        fault: Exception | None = None,
    ) -> None:
        from types import SimpleNamespace

        from test_share_runner import BTC

        self.instrument = BTC
        self.ledger = ledger
        self.guarded = True
        self.auto = True
        book = SimpleNamespace(share_same_side=True)
        self.playbooks = (book, book)
        self.cursor = B0 + 3 * H
        self.funnel: dict[str, int] = {}
        self.cluster_waiting: datetime | None = B0 + 3 * H
        self.close = close
        self.answer = answer
        self.fault = fault
        self.asked = 0

    def release(self, leg: str | None = None) -> None:
        del leg

    def cluster_recheck(self) -> tuple[Any, ...]:
        from updown.orchestration.walkforward.ledger import Outcome

        if self.cluster_waiting is None:
            return ()
        self.asked += 1
        at = self.cluster_waiting
        self.cluster_waiting = None
        if self.answer == "unknown":
            self.cluster_waiting = at
            return ()
        done: list[Any] = []
        for tid in self.close:
            rec = self.ledger.find(tid)
            if rec is None or rec.outcome is not Outcome.OPEN:
                continue
            out = dataclasses.replace(
                rec.closed(at=at, price=Decimal(110), outcome=Outcome.SIGNAL_EXIT),
                note=f"cluster_exit:{B0.isoformat()}",
            )
            self.ledger.replace(out)
            done.append(out)
        if self.fault is not None:
            raise self.fault
        return tuple(done)


def _boom(*args: Any, **kwargs: Any) -> None:
    del args, kwargs
    raise RuntimeError("로그 적재 실패")


def _watching(**kw: Any) -> tuple[Any, Any, Any, Any, _WaitingShares]:
    """몫 둘(A 무리 다리 · B 다른 다리)을 든 러너 — 손절을 건 뒤 무리 답을 미룬 세션을 끼운다."""
    import asyncio

    from test_share_runner import two_shares

    made, exch, a, b = two_shares()
    run: Any = made
    asyncio.run(run._guard_stop())
    session = _WaitingShares(run._session.ledger, (a.trade_id,), **kw)
    run._session = session
    run._stepping = asyncio.Lock()
    run._exit_failed = None
    run.targets = 0

    async def _targets() -> None:
        run.targets += 1

    run._ensure_share_targets = _targets
    return run, exch, a, b, session


def _retry(run: Any) -> None:
    import asyncio

    asyncio.run(run._retry_cluster_exits())


class TestRunnerRecheck:
    """감시 루프가 미룬 무리 답을 다시 묻고, 닫혔으면 거래소에서도 닫는다(#8-1 · 줄이는 행동)."""

    def test_a_late_hit_closes_that_share_on_the_exchange_once(self) -> None:
        from test_share_runner import key
        from updown.orchestration.walkforward.ledger import Outcome

        run, exch, a, b, session = _watching()
        _retry(run)
        assert exch.closes == [Decimal(2)] and exch.size == 3, "그 몫(2 계약)만 시장가로 닫는다"
        assert key(a) not in exch.stops and key(b) in exch.stops, "다른 몫 손절은 그대로 지킨다"
        rec = session.ledger.find(a.trade_id)
        assert rec is not None and rec.outcome is Outcome.SIGNAL_EXIT
        assert rec.note == f"cluster_exit:{B0.isoformat()}"
        assert session.asked == 1 and session.cluster_waiting is None and run.targets == 1
        # 멱등 — 다시 불러도(미룬 것 없음) · 세션이 또 미뤄도(이미 닫힌 몫) 주문은 한 번뿐
        _retry(run)
        session.cluster_waiting = B0 + 4 * H
        _retry(run)
        assert exch.closes == [Decimal(2)] and session.asked == 2

    def test_unknown_or_nothing_waiting_does_nothing(self) -> None:
        run, exch, _a, _b, session = _watching(answer="unknown")
        stops = dict(exch.stops)
        _retry(run)
        assert exch.closes == [] and exch.stops == stops and run.targets == 0
        assert session.asked == 1, "한 번 물었다"
        assert session.cluster_waiting == B0 + 3 * H, "아직 모름 — 다시 미룬다"
        session.cluster_waiting = None
        _retry(run)
        assert session.asked == 1, "미룬 것이 없으면 묻지도 않는다"

    def test_a_running_step_defers_to_the_next_tick(self) -> None:
        import asyncio

        run, exch, _a, _b, session = _watching()

        async def during_step() -> None:
            async with run._stepping:
                await run._retry_cluster_exits()

        asyncio.run(during_step())
        assert exch.closes == [] and session.asked == 0, "걸음이 도는 중이면 걸음이 다시 묻는다"

    def test_log_and_store_failures_do_not_stop_the_close(self) -> None:
        """로그가 던져도(체결 평단 고침의 경고 — 주문 뒤) · 저장이 던져도 청산은 먼저 나갔다."""
        from types import SimpleNamespace

        run, exch, _a, _b, _session = _watching()
        run._log = SimpleNamespace(error=_boom, info=_boom, warning=_boom)
        with pytest.raises(RuntimeError, match="로그 적재 실패"):
            _retry(run)
        assert exch.closes == [Decimal(2)], "청산 주문이 로그보다 먼저 나간다"

        run, exch, _a, _b, _session = _watching()

        async def broken_store() -> None:
            raise RuntimeError("DB 저장 실패")

        run._persist = broken_store
        with pytest.raises(RuntimeError, match="DB 저장 실패"):
            _retry(run)
        assert exch.closes == [Decimal(2)], "청산 주문이 저장보다 먼저 나간다"

    def test_a_journal_failure_after_the_ledger_closed_still_closes_on_the_exchange(self) -> None:
        """🔴 세션이 원장을 닫은 뒤 저널 적재에서 던져도 닫은 몫은 거래소에서 닫고, 오류는 감시
        루프로 다시 던진다(`live_exit_watch_failed` 로 남는다)."""
        run, exch, _a, _b, session = _watching(fault=OSError("저널 쓰기 실패"))
        with pytest.raises(OSError, match="저널 쓰기 실패"):
            _retry(run)
        assert exch.closes == [Decimal(2)] and session.cluster_waiting is None


class TestRunnerRecheckOnARealSession:
    """실제 세션(예시 매매법 · 몫 모드 아님) — 모름 → 다시 묻기 → 원장 신호 청산 → 거래소 한 번."""

    def test_recheck_closes_through_the_runner_once(self, monkeypatch: pytest.MonkeyPatch) -> None:
        import asyncio
        from types import SimpleNamespace

        from test_share_runner import ShareExchange
        from test_share_runner import _Runner as Runner  # pyright: ignore[reportPrivateUsage]
        from updown.orchestration.walkforward import session as session_module
        from updown.orchestration.walkforward.ledger import Outcome

        book = _Answer("unknown")
        session = _sample()
        session.fund_exits = book
        for _ in range(20_000):
            if session.finished or book.asked:
                break
            session.step()
        assert session.cluster_waiting is not None
        exch = ShareExchange(size=5)
        run: Any = Runner(exch, session.ledger)
        run._session = session
        run._stepping = asyncio.Lock()
        run._exit_failed = None

        async def _targets() -> None:
            return None

        run._ensure_share_targets = _targets
        _retry(run)
        assert exch.closes == [], "아직 모름 — 아무것도 안 한다"
        book.answer = "hit"
        # 세션 로그가 던져도 청산은 선다(관측은 청산을 못 막는다)
        monkeypatch.setattr(
            session_module, "_logger", SimpleNamespace(info=_boom, warning=_boom, error=_boom)
        )
        _retry(run)
        assert exch.closes == [Decimal(5)] and exch.size == 0, "몫 모드가 아니면 전량 시장가"
        done = [r for r in session.ledger.records if r.note.startswith("cluster_exit:")]
        assert len(done) == 1 and done[0].outcome is Outcome.SIGNAL_EXIT
        _retry(run)
        assert exch.closes == [Decimal(5)], "두 번 불러도 주문은 한 번"


def cast_any(value: object) -> Any:
    return value
