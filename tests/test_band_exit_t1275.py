"""R 배 뒤 띠 위치 청산(T1275) — 이름 없는 합성 값으로만 잰다.

🔴 못 박는 것:
  - 판정(`band_exit_check`): 체결 뒤 **닫힌** 봉만 점검 · 이익 R 배 · %B 문턱의 경계 · 편차 0 과
    봉 모자람은 모름 · 숏 거울(1 - %B) · 처음 손절이 틀린 쪽이면 모름 · 연구 식(부동소수 ·
    모집단 편차)과 같은 첫 점검.
  - 선언(`band_exit_after_r`): 칸은 모두 꼭 · 모르는 칸 거절 · 범위 밖 · 참 거짓을 수로 안
    받음.
  - 세션: 1H 로 걷는 판이 같은 4H 봉을 여러 걸음 봐도 점검은 봉마다 한 번 · 손절 · 목표 · 시간
    청산이 먼저 · 나가면 신호 청산 + `note = "band_exit"` · 선언이 없으면 이 장치의 깔때기
    이름이 안 생긴다.
"""

from __future__ import annotations

import random
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

import pytest

from updown.analysis.playbook.select import PlaybookConfigError, parse_block
from updown.analysis.playbook.types import BandExitAfterR, Family, Playbook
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
from updown.decision.risk.band_exit import band_exit_check
from updown.orchestration.playbook_run import Proposal
from updown.orchestration.walkforward import Ledger, Seal, SealedFeed, Session
from updown.orchestration.walkforward.ledger import Outcome, TradeRecord
from updown.orchestration.walkforward.session import Snapshot

H1, H4 = Timeframe.H1, Timeframe.H4
INST = Instrument(Market.GATE, "AAA_USDT", "합성 종목", AssetType.COIN, Currency.USD)
START = datetime(2026, 1, 1, tzinfo=UTC)
FOUR = timedelta(hours=4)


# ── 판정 ──────────────────────────────────────────────────────────────────────


def _rows(closes: list[str], *, start: datetime = START) -> list[Candle]:
    """4H 봉 — 종가만 뜻이 있다(고가 · 저가는 종가 ±1)."""
    out: list[Candle] = []
    for i, raw in enumerate(closes):
        c = Decimal(raw)
        out.append(Candle(INST, H4, start + FOUR * i, c, c + 1, c - 1, c, Decimal(1)))
    return out


def _check(
    closes: list[str],
    *,
    fill_bars: int = 2,
    entry: str = "100",
    stop: str = "94",
    long: bool = True,
    r: str = "1",
    period: int = 2,
    mult: str = "2",
    pct_b: str = "0.75",
) -> Any:
    """봉 0 ~ fill_bars-1 은 진입 전 · 체결 = 봉 fill_bars-1 의 끝."""
    return band_exit_check(
        _rows(closes),
        filled_at=START + FOUR * fill_bars,
        span=FOUR,
        entry=Decimal(entry),
        initial_stop=Decimal(stop),
        long=long,
        r_mult=Decimal(r),
        period=period,
        mult=Decimal(mult),
        pct_b=Decimal(pct_b),
    )


class TestCheckBoundaries:
    def test_the_fill_bar_is_not_a_check(self) -> None:
        # 마지막 봉이 체결 봉(끝 = 체결 시각)이면 점검이 아니다
        assert _check(["100", "100"]) is None
        got = _check(["100", "100", "104"])
        assert got is not None and got.index == 0 and got.bar_ts == START + FOUR * 2

    def test_r_just_below_and_at_the_threshold(self) -> None:
        # 진입 100 · 손절 94(1R = 6). 2 봉 %B 는 오른 봉이면 늘 0.75(편차 배수 2).
        below = _check(["100", "100", "105.99"])
        assert below.hit is False and below.r_now < 1
        at = _check(["100", "100", "106"])
        assert at.hit is True and at.r_now == Decimal(1) and at.pct_b == Decimal("0.75")

    def test_pct_b_at_and_just_above_the_threshold(self) -> None:
        assert _check(["100", "100", "106"], pct_b="0.75").hit is True
        assert _check(["100", "100", "106"], pct_b="0.7500001").hit is False

    def test_flat_band_is_unknown_only_when_r_is_reached(self) -> None:
        # 편차 0 — 위치를 못 낸다
        flat = _check(["100", "106", "106"], fill_bars=1, period=2)
        assert flat.pct_b is None and flat.hit is None
        # 이익이 문턱 아래면 %B 를 몰라도 "안 나감" 이 확정
        low = _check(["100", "103", "103"], fill_bars=1, period=2)
        assert low.pct_b is None and low.hit is False

    def test_too_few_bars_for_the_band(self) -> None:
        got = _check(["100", "100", "106"], period=4)
        assert got.pct_b is None and got.hit is None

    def test_bad_stop_is_unknown(self) -> None:
        assert _check(["100", "100", "120"], stop="100").hit is None  # 처음 손절 거리 0
        assert _check(["100", "100", "120"], stop="101").hit is None  # 롱인데 손절이 위

    def test_short_mirror(self) -> None:
        # 숏 진입 100 · 손절 106 · 종가 94 = 1R · 내린 봉의 %B 0.25 → 거울 0.75
        got = _check(["100", "100", "94"], long=False, stop="106")
        assert got.hit is True and got.r_now == Decimal(1) and got.pct_b == Decimal("0.75")
        assert _check(["100", "100", "106"], long=False, stop="106").hit is False

    def test_armed_index_is_the_first_check_past_r(self) -> None:
        got = _check(["100", "100", "107", "108", "120"], pct_b="0.99")
        assert got.index == 2 and got.armed_index == 0 and got.hit is False

    def test_only_the_last_bar_is_judged(self) -> None:
        # 앞 점검 봉이 켜질 자리여도 마지막 봉만 본다(걸음마다 그때의 마지막 봉)
        got = _check(["100", "100", "106", "100"])
        assert got.index == 1 and got.hit is False


R_MULT, PERIOD, MULT, PCT_B, STOP_PCT = 1.5, 14, 2.5, 0.7, 5.0
"""부동소수 대조의 합성 값(어느 선언 값도 아니다)."""


def _reference_first_cut(closes: list[float], entry: float, start: int) -> int:
    """부동소수 식(모집단 편차 · now ≥ R ∧ pb ≥ 문턱)으로 켜진 첫 점검 번호 — 없으면 -1."""
    for m, k in enumerate(range(start, len(closes))):
        window = closes[k - PERIOD + 1 : k + 1]
        mean = sum(window) / PERIOD
        sd = (sum((x - mean) ** 2 for x in window) / PERIOD) ** 0.5
        pb = (closes[k] - (mean - MULT * sd)) / (2 * MULT * sd) if sd else float("nan")
        now = (closes[k] / entry - 1) * 100 / STOP_PCT
        if now >= R_MULT and pb >= PCT_B:
            return m
    return -1


@pytest.mark.parametrize("seed", range(12))
def test_first_hit_matches_the_float_formula(seed: int) -> None:
    rng = random.Random(seed)
    closes = [100.0]
    for _ in range(60):
        closes.append(round(closes[-1] * (1 + rng.uniform(-0.04, 0.05)), 4))
    first = 30  # 봉 29 끝에 체결
    entry = closes[first - 1]
    want = _reference_first_cut(closes, entry, first)
    rows = _rows([str(c) for c in closes])
    got = -1
    for k in range(first, len(rows)):
        check = band_exit_check(
            rows[: k + 1],
            filled_at=START + FOUR * first,
            span=FOUR,
            entry=Decimal(str(entry)),
            initial_stop=Decimal(str(entry)) * (1 - Decimal(str(STOP_PCT)) / 100),
            long=True,
            r_mult=Decimal(str(R_MULT)),
            period=PERIOD,
            mult=Decimal(str(MULT)),
            pct_b=Decimal(str(PCT_B)),
        )
        assert check is not None and check.index == k - first
        if check.hit:
            got = check.index
            break
    assert got == want


def test_the_float_comparison_is_not_empty() -> None:
    """위 대조가 "둘 다 안 켜짐" 으로만 지나가지 않게 — 씨앗 가운데 켜지는 것이 있다."""
    hits = 0
    for seed in range(12):
        rng = random.Random(seed)
        closes = [100.0]
        for _ in range(60):
            closes.append(round(closes[-1] * (1 + rng.uniform(-0.04, 0.05)), 4))
        hits += _reference_first_cut(closes, closes[29], 30) >= 0
    assert hits >= 3


# ── 선언 ──────────────────────────────────────────────────────────────────────

GOOD = {"r": "1.5", "timeframe": "4h", "period": 14, "mult": "2.5", "pct_b": "0.7"}
"""합성 선언 값(어느 선언 값도 아니다)."""
WANT = BandExitAfterR(
    r=Decimal("1.5"), timeframe=H4, period=14, mult=Decimal("2.5"), pct_b=Decimal("0.7")
)


def _block(**more: Any) -> dict[str, Any]:
    return {
        "version": "0.1.0",
        "market_groups": ["코인"],
        "timeframe": "4h",
        "regimes": ["ANY"],
        "primary_family": "TREND",
        "setups": ["x"],
        **more,
    }


class TestDeclaration:
    def test_reads_every_field(self) -> None:
        got = parse_block("leg", _block(band_exit_after_r=GOOD)).band_exit_after_r
        assert got == WANT
        assert got is not None and got.timeframe is H4

    def test_absent_means_off(self) -> None:
        assert parse_block("leg", _block()).band_exit_after_r is None

    @pytest.mark.parametrize("missing", sorted(GOOD))
    def test_every_field_is_required(self, missing: str) -> None:
        body = {k: v for k, v in GOOD.items() if k != missing}
        with pytest.raises(PlaybookConfigError, match="빠진 칸"):
            parse_block("leg", _block(band_exit_after_r=body))

    def test_unknown_field_is_rejected(self) -> None:
        with pytest.raises(PlaybookConfigError, match="모르는 칸"):
            parse_block("leg", _block(band_exit_after_r={**GOOD, "pctb": "0.7"}))

    @pytest.mark.parametrize(
        "bad",
        [
            {"r": "0"},
            {"r": "-1"},
            {"r": True},
            {"r": "nan"},
            {"period": 1},
            {"period": "14"},
            {"period": True},
            {"mult": "0"},
            {"pct_b": "0"},
            {"timeframe": "4x"},
        ],
    )
    def test_bad_values_stop_the_load(self, bad: dict[str, Any]) -> None:
        with pytest.raises(PlaybookConfigError, match="band_exit_after_r"):
            parse_block("leg", _block(band_exit_after_r={**GOOD, **bad}))

    def test_not_a_mapping(self) -> None:
        with pytest.raises(PlaybookConfigError):
            parse_block("leg", _block(band_exit_after_r="1"))

    def test_text_timeframe_becomes_the_enum(self) -> None:
        # 펀드 재현의 `--set` 은 YAML 사전으로 선언 형을 바로 짓는다 — 파서가 지은 것과 같아야
        made = BandExitAfterR(
            r=Decimal("1.5"),
            timeframe="4h",  # pyright: ignore[reportArgumentType]
            period=14,
            mult=Decimal("2.5"),
            pct_b=Decimal("0.7"),
        )
        assert made.timeframe is H4
        assert made == WANT == parse_block("leg", _block(band_exit_after_r=GOOD)).band_exit_after_r


# ── 세션 ──────────────────────────────────────────────────────────────────────

SIGNAL_CLOSE = START + timedelta(hours=20)
"""4H 신호 봉(16:00 ~ 20:00)이 닫힌 시각 — 이 걸음에 들고 체결 = 20:00(1H 봉 19 ~ 20 종가)."""
HOURS = 48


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


FAST = _book("fast", H1)


def _rule(pct_b: str = "0.75", period: int = 2) -> BandExitAfterR:
    return BandExitAfterR(
        r=Decimal(1), timeframe=H4, period=period, mult=Decimal(2), pct_b=Decimal(pct_b)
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


def _close(hour: int) -> Decimal:
    """1H 종가 — 체결 뒤 시간마다 1 씩 오른다.

    4H 봉 종가: [20, 24) 104(0.67R) · [24, 28) 108(1.33R) · … · [44, 48) 128(목표 130 아래).
    오르는 두 봉의 %B(편차 배수 2)는 늘 0.75 다.
    """
    if hour < 20:
        return Decimal(100)
    return Decimal(100 + hour - 19)


def _feed(*, low_at: dict[int, str] | None = None, high_at: dict[int, str] | None = None) -> Any:
    lows, highs = low_at or {}, high_at or {}
    h1: list[Candle] = []
    for i in range(HOURS):
        c = _close(i)
        o = _close(i - 1) if i else c
        hi = Decimal(highs[i]) if i in highs else max(o, c) + Decimal("0.5")
        lo = Decimal(lows[i]) if i in lows else min(o, c) - Decimal("0.5")
        h1.append(Candle(INST, H1, START + timedelta(hours=i), o, hi, lo, c, Decimal(10)))
    h4: list[Candle] = []
    for g in range(HOURS // 4):
        part = h1[4 * g : 4 * g + 4]
        h4.append(
            Candle(
                INST,
                H4,
                part[0].ts,
                part[0].open,
                max(x.high for x in part),
                min(x.low for x in part),
                part[-1].close,
                Decimal(40),
            )
        )
    return SealedFeed({H1: h1, H4: h4}, Seal(start=START, end=START + timedelta(hours=HOURS)))


def _walk(slow: Playbook, monkeypatch: pytest.MonkeyPatch, **feed: Any) -> Session:
    session = Session(
        instrument=INST,
        playbooks=(FAST, slow),
        feed=_feed(**feed),
        ledger=Ledger(seed_cash=Decimal(10_000), leverage=Decimal(6)),
        step_frame=H1,
    )

    def look(self: Session, at: datetime | None = None) -> Snapshot:
        del at
        live = SIGNAL_CLOSE <= self.cursor < SIGNAL_CLOSE + FOUR
        found = (Proposal(playbook=slow, setup=_setup()),) if live else ()
        return Snapshot(at=self.cursor, proposals=found, trend={}, has_box=False)

    monkeypatch.setattr(Session, "look", look)
    while session.step() is not None:
        pass
    return session


def _only(session: Session, slow: Playbook) -> TradeRecord:
    trades = [r for r in session.ledger.records if r.playbook == slow.attribution]
    assert len(trades) == 1
    return trades[0]


def _band_keys(session: Session) -> dict[str, int]:
    return {k: v for k, v in session.funnel.items() if k.startswith("band_exit")}


class TestSession:
    def test_exits_at_the_first_check_past_r_and_band(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        slow = _book("slow", H4, fresh_close_hours=1, band_exit_after_r=_rule())
        session = _walk(slow, monkeypatch)
        got = _only(session, slow)
        assert got.opened_at == SIGNAL_CLOSE - timedelta(hours=1)
        assert got.outcome is Outcome.SIGNAL_EXIT
        assert got.note == "band_exit"
        # 4H [24, 28) 가 닫힌 걸음(1H 봉 27 ~ 28)의 종가
        assert got.closed_at == START + timedelta(hours=27)
        assert got.exit_price == Decimal(108)
        # 1H 걸음 여덟 번 동안 4H 봉은 둘 — 점검도 둘
        assert _band_keys(session) == {"band_exit:checked": 2, "band_exit": 1}

    def test_same_bar_is_checked_once_across_hourly_steps(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        slow = _book("slow", H4, fresh_close_hours=1, band_exit_after_r=_rule(pct_b="0.76"))
        session = _walk(slow, monkeypatch)
        got = _only(session, slow)
        assert got.outcome is Outcome.OPEN
        closed_after_fill = (HOURS - 20) // 4  # [20, 24) ~ [44, 48)
        assert _band_keys(session) == {"band_exit:checked": closed_after_fill}

    def test_unknown_band_is_counted_once_per_bar_and_never_exits(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # 4H 봉이 12 개뿐 — 40 봉 %B 는 못 낸다. 0.67R 인 첫 점검은 "안 나감" 확정 · 뒤 봉은 모름
        slow = _book("slow", H4, fresh_close_hours=1, band_exit_after_r=_rule(period=40))
        session = _walk(slow, monkeypatch)
        assert _only(session, slow).outcome is Outcome.OPEN
        bars_after_fill = (HOURS - 20) // 4
        assert _band_keys(session) == {
            "band_exit:checked": 1,
            "band_exit:unknown": bars_after_fill - 1,
        }

    def test_stop_comes_first(self, monkeypatch: pytest.MonkeyPatch) -> None:
        slow = _book("slow", H4, fresh_close_hours=1, band_exit_after_r=_rule())
        got = _only(_walk(slow, monkeypatch, low_at={27: "93"}), slow)
        assert got.outcome is Outcome.STOP_LOSS and got.note == ""

    def test_target_comes_first(self, monkeypatch: pytest.MonkeyPatch) -> None:
        slow = _book("slow", H4, fresh_close_hours=1, band_exit_after_r=_rule())
        got = _only(_walk(slow, monkeypatch, high_at={27: "131"}), slow)
        assert got.outcome is Outcome.TAKE_PROFIT and got.note == ""

    def test_time_exit_comes_first(self, monkeypatch: pytest.MonkeyPatch) -> None:
        slow = _book("slow", H4, fresh_close_hours=1, max_hold_bars=2, band_exit_after_r=_rule())
        session = _walk(slow, monkeypatch)
        got = _only(session, slow)
        assert got.outcome is Outcome.TIME_EXIT and got.note == ""
        assert session.funnel.get("band_exit", 0) == 0

    def test_without_the_declaration_nothing_changes(self, monkeypatch: pytest.MonkeyPatch) -> None:
        slow = _book("slow", H4, fresh_close_hours=1)
        session = _walk(slow, monkeypatch)
        assert _only(session, slow).outcome is Outcome.OPEN
        assert _band_keys(session) == {}
