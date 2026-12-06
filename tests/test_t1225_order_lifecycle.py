# pyright: reportPrivateUsage=false
# 집행 층의 안전 불변식은 러너의 private 메서드를 직접 두드려야 시험된다
"""T1225 — 주문 수명 · 포지션 보호 층의 불변식 (2026-12-07).

실측 사건(2026-12-01 18:00 UTC 실계좌 SOL): 신호 청산 시장가 9 계약이 응답으로
"체결 · 남은 0" 을 받은 0.7 초 뒤에도 포지션 조회가 옛 값 9 를 돌려줬다. 걸음 안 감사와 점검
루프 감사가 0.6 초 간격으로 그 같은 늦은 값을 두 번 읽어 "원장 없음 / 거래소 보유중" 이
확진됐고, 이어받기가 ① 진짜 청산 줄을 "거래소는 닫은 적이 없다" 며 취소로 바꾸고 ② 손절 없는
보유 기록을 2 분 열었다가 "손절" 로 닫았다.

지키는 것:

1. **거래소 포지션 ⇒ 크기를 덮는 손절** — 계좌 대조에서 반영 대기 · 반영 중 분류가 덮이지 않은
   계약(축 D)을 가리지 않는다. 어떤 깃발 조합 · 순서로 와도 덮이지 않은 계약이 연속 유예를 넘으면
   그 종목은 오류 등급으로 진입이 막힌다(속성 시험).
2. 계좌 대조 발견은 **그 발견의 등급대로** 로그에 찍힌다(반영 중 = 경고).
3. 러너 감사의 "두 번 연속" 은 **독립된 두 관측**이다 — 1 초 안에 겹친 감사 둘은 하나로 센다.
4. 이어받기는 **우리 이름의 청산 체결이 방금 닫은 포지션**을 되읽지 않는다(늦은 조회 · 그 체결
   뒤 `STALE_READ_WINDOW_S` 안에서만) — 창 밖에서도 보이면 진짜 고아로 이어받고 손절을 세운다.
   어느 쪽이든 우리 이름의 체결이 닫은 진짜 청산 줄은 취소하지 않는다. 주문 없이 원장이 닫은
   거짓 청산(T599)은 예전처럼 이어받고 취소한다(독립 검토 보완 12-07).
5. 이어받기가 끝나면 **그 자리에서 손절이 덮는다** — 다음 걸음을 기다리지 않는다.
6. 이어받기 · 늦은 조회 · 이름 있는 체결이 어떤 조합으로 와도: 이름 있는 청산이 다 닫은 기록은
   취소되지 않고, 원장에 열린 기록이 생기면 거래소 손절이 그 크기를 덮는다(속성 시험).
"""

from __future__ import annotations

import asyncio
import random
import time
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from typing import Any, cast

import pytest

from test_live_adopt import FakeOrders, FakeSession, runner_with
from test_share_runner import RUN, ShareExchange, _Runner
from updown.apps.api import walkforward as api_wf
from updown.execution.order_marks import forget_marks
from updown.orchestration.reconcile import (
    FILL_PENDING,
    GHOST,
    IN_FLIGHT,
    NAKED,
    ORPHAN,
    UNKNOWN,
    Snapshot,
    blocked_keys,
    compare,
)
from updown.orchestration.walkforward import live_runner as lr
from updown.orchestration.walkforward.ledger import (
    Actor,
    Direction,
    Ledger,
    Outcome,
    TradeRecord,
)
from updown.orchestration.walkforward.order_mapping import order_key

KEY = "GATE:BTC_USDT"


def shot(
    *,
    held: int,
    protected: int,
    on_book: bool = False,
    pending: bool = False,
    moving: bool = False,
    owned: str = "BTC_USDT",
) -> Snapshot:
    return Snapshot(
        market="GATE",
        symbol="BTC_USDT",
        held=held,
        orders=(),
        owned=owned,
        on_book=on_book,
        protected=protected,
        pending=pending,
        moving=moving,
    )


# ── 1. 반영 중 분류가 축 D 를 가리지 않는다 ──────────────────────────────────────


class TestReflectionDoesNotHideUncoveredSize:
    def test_a_pending_fill_without_a_stop_is_also_naked(self) -> None:
        """🔴 11-07 지수 다리 — 낮 체결 계약이 손절 전 · 뒤가 같은 경고였다."""
        found = compare([shot(held=29, protected=0, pending=True)])
        assert [f.code for f in found] == [FILL_PENDING, NAKED]
        assert blocked_keys(found) == frozenset({KEY})

    def test_a_pending_fill_with_its_stop_stays_a_warning(self) -> None:
        found = compare([shot(held=29, protected=29, pending=True)])
        assert [f.code for f in found] == [FILL_PENDING]
        assert blocked_keys(found) == frozenset()

    def test_a_run_in_motion_without_a_stop_is_also_naked(self) -> None:
        """12-01 SOL 꼴 — 반영 중이어도 거래소에 덮이지 않은 계약이 보이면 축 D 다."""
        found = compare([shot(held=-9, protected=0, moving=True)])
        assert [f.code for f in found] == [IN_FLIGHT, NAKED]

    def test_unknown_cover_is_still_not_read_as_zero(self) -> None:
        found = compare([shot(held=29, protected=UNKNOWN, pending=True)])
        assert [f.code for f in found] == [FILL_PENDING]


def _random_shot(rng: random.Random) -> Snapshot:
    held = rng.choice([0, 0, rng.randint(1, 200), -rng.randint(1, 200)])
    cover = rng.choice([UNKNOWN, 0, rng.randint(0, 250), abs(held)])
    return shot(
        held=held,
        protected=cover,
        on_book=rng.random() < 0.5,
        pending=rng.random() < 0.5,
        moving=rng.random() < 0.5,
        owned=rng.choice(["", "BTC_USDT"]),
    )


def test_property_uncovered_size_always_yields_an_error_finding() -> None:
    """속성: 어떤 깃발 조합이든 덮이지 않은 계약이 보이면 그 칸에 **오류 등급** 발견이 있다.

    (반영 대기 · 반영 중 · 원장 보유 여부 · 주인 유무를 무작위로 섞는다 — 씨앗 고정.)
    """
    rng = random.Random(1225)
    for _ in range(5000):
        item = _random_shot(rng)
        found = compare([item])
        bare = item.held != 0 and item.protected != UNKNOWN and item.protected < abs(item.held)
        errors = [f for f in found if f.level == "error"]
        if bare:
            assert errors, f"덮이지 않은 계약인데 오류가 없다: {item}"
            assert {f.code for f in errors} & {NAKED, ORPHAN}, item
        if item.held == 0 or item.protected == UNKNOWN or item.protected >= abs(item.held):
            assert NAKED not in {f.code for f in found}, f"덮였는데 무방비라 한다: {item}"


def test_property_uncovered_size_is_blocked_within_the_grace(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """속성: 덮이지 않은 계약이 대조 `NAKED_STRIKES` 번 이어지면 반영 깃발이 어떻게 바뀌든 막힌다.

    체결 · 취소 · 재기동이 대조 사이에 어떤 순서로 와도 대조가 보는 것은 (포지션 · 조건부 · 원장 ·
    대기 · 움직임) 다섯 칸이다 — 그 다섯 칸의 순서를 무작위로 흔든다.
    """
    rng = random.Random(7)
    for _ in range(500):
        monkeypatch.setattr(api_wf, "_NAKED_STREAK", {})
        held = rng.choice([1, 9, 29, 118]) * rng.choice([1, -1])
        cover = rng.randint(0, abs(held) - 1)
        for strike in range(1, api_wf.NAKED_STRIKES + 1):
            item = shot(
                held=held,
                protected=cover,
                on_book=rng.random() < 0.5,
                pending=rng.random() < 0.5,
                moving=rng.random() < 0.5,
            )
            found = api_wf._settle_naked(compare([item]))
            if strike >= api_wf.NAKED_STRIKES:
                assert KEY in blocked_keys(found), f"{strike} 번째에도 안 막혔다: {item}"


# ── 2. 대조 발견은 그 등급대로 찍힌다 (T1222 R2) ─────────────────────────────────


class _Recorder:
    """대조 로거 대역 — (등급, 발견 코드)만 적는다."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, str]] = []

    def _note(self, level: str, event: str, kw: dict[str, Any]) -> None:
        if event == "reconcile_finding":
            payload = cast("dict[str, Any]", kw.get("payload", {}))
            self.calls.append((level, str(payload.get("code"))))

    def error(self, event: str, **kw: Any) -> None:
        self._note("error", event, kw)

    def warning(self, event: str, **kw: Any) -> None:
        self._note("warning", event, kw)

    info = warning


def _nothing(at: datetime) -> None:
    del at


@pytest.mark.asyncio
async def test_reconcile_findings_are_logged_at_their_own_level(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    board = SimpleNamespace(
        instrument=SimpleNamespace(market=SimpleNamespace(value="GATE"), symbol="HYPE_USDT"),
        stepping=True,
        session=SimpleNamespace(positions=[], waiting_trade=None, reconciled=True),
    )

    async def facts(market: str) -> Any:
        del market
        full = [{"id": "s1", "trigger_price": "30", "size": "0"}]
        return (
            {"history": []},
            {"HYPE_USDT"},
            {"HYPE_USDT": {"size": "-12"}, "XRP_USDT": {"size": "5"}},
            {"HYPE_USDT": full},
        )

    def no_engines(market: str) -> dict[str, object]:
        del market
        return {}

    log = _Recorder()
    clear: frozenset[str] = frozenset()
    monkeypatch.setattr(api_wf, "_venue_snapshot", facts)
    monkeypatch.setattr(api_wf, "_live_markets", lambda: ("GATE",))
    monkeypatch.setattr(api_wf, "_save_reconcile", _nothing)
    monkeypatch.setattr(api_wf, "LIVE_RUNNERS", {"h": board})
    monkeypatch.setattr(api_wf, "SESSIONS", {"h": board})
    monkeypatch.setattr(api_wf.leg_engines, "running_on", no_engines)
    monkeypatch.setattr(api_wf.RECON, "blocked", clear)
    monkeypatch.setattr(api_wf, "_FLIGHT_SINCE", {})
    monkeypatch.setattr(api_wf, "_logger", log)
    forget_marks()
    await api_wf.reconcile_once()
    assert ("warning", IN_FLIGHT) in log.calls, "반영 중은 경고다 — 오류로 찍으면 알림이 헛걸린다"
    assert ("error", ORPHAN) in log.calls, "주인 없는 포지션은 오류 그대로다"
    assert ("error", IN_FLIGHT) not in log.calls


# ── 3. 러너 감사의 "두 번 연속" = 독립된 두 관측 ───────────────────────────────


def test_two_audits_within_a_second_count_once(monkeypatch: pytest.MonkeyPatch) -> None:
    """12-01 SOL — 걸음 감사와 점검 감사가 0.6 초 간격으로 같은 늦은 조회를 읽었다."""
    clock = [1000.0]
    monkeypatch.setattr(lr.time, "monotonic", lambda: clock[0])
    runner = lr.LiveRunner.__new__(lr.LiveRunner)
    assert runner._count_mismatch(True) == 1
    clock[0] += 0.6
    assert runner._count_mismatch(True) == 1, "같은 지연을 두 번 읽은 것은 한 관측이다"
    clock[0] += lr.MISMATCH_CONFIRM_S
    assert runner._count_mismatch(True) == 2, "유예 뒤에도 갈려 있으면 진짜다"
    assert runner._count_mismatch(False) == 0, "맞으면 처음부터"
    clock[0] += 0.1
    assert runner._count_mismatch(True) == 1


def test_the_audit_uses_the_observation_count() -> None:
    """감사 본문이 횟수를 직접 올리지 않고 `_count_mismatch` 를 쓴다(이어받기와 같은 정의)."""
    import inspect

    source = inspect.getsource(lr.LiveRunner.audit)
    assert "_count_mismatch(" in source
    assert "streak + 1 if on_book != on_exchange" not in source


# ── 4. 이어받기는 우리 이름의 청산이 이미 닫은 포지션을 되읽지 않는다 ──────────────


SOL_ENTRY = Decimal("73.67")


def _closed_share(
    *, contracts: int, trade_id: str = "03f06a9013ca", at: datetime | None = None
) -> TradeRecord:
    """원장이 신호 청산으로 닫은 롱 — 12-01 SOL 의 그 줄 꼴."""
    when = at or datetime(2026, 8, 18, 13, 59, tzinfo=UTC)
    return TradeRecord(
        trade_id=trade_id,
        playbook="private_strategy@0.1",
        actor=Actor.SYSTEM,
        direction=Direction.LONG,
        placed_at=when - timedelta(hours=15),
        opened_at=when - timedelta(hours=15),
        closed_at=when,
        entry=SOL_ENTRY,
        exit_price=Decimal("73.08"),
        planned_stop=Decimal("72.07"),
        planned_first=Decimal("233.67"),
        planned_target=Decimal("233.67"),
        outcome=Outcome.SIGNAL_EXIT,
        contracts=contracts,
    )


def _close_fill(
    filled: int,
    *,
    size: int | None = None,
    trade8: str = "03f06a90",
    ago: float | None = 0.7,
) -> dict[str, str]:
    """우리 이름의 시장가 청산 체결 한 줄(롱을 닫는 매도) — `ago` 초 전에 끝남(None = 시각 없음)."""
    asked = size if size is not None else filled
    return {
        "text": f"t-c705e1-{trade8}-cl-0",
        "size": str(-asked),
        "left": str(-(asked - filled)),
        "fill_price": "73.08",
        "finish_as": "filled" if filled == asked else "cancelled",
        "finish_time": "" if ago is None else str(time.time() - ago),
    }


OLD = lr.STALE_READ_WINDOW_S + 60.0
"""늦은 조회로 봐주는 창을 넘긴 체결의 나이(초)."""


async def _lags(made: Any, size: int) -> bool:
    """이어받기와 같은 순서로 판정한다 — 쌍둥이 · 이름 있는 체결을 읽고 → 늦은 조회인가."""
    twin, closed, last = await made._own_close_of(Decimal(size))
    return bool(made._read_lags_own_close(Decimal(size), twin, closed, last))


def _sol_runner(recent: list[dict[str, str]], *, held: int = 9) -> tuple[Any, FakeSession]:
    made = runner_with(
        FakeOrders({"size": str(held), "entry_price": str(SOL_ENTRY)}, [], [], recent)
    )
    session = FakeSession()
    session.ledger.records.append(_closed_share(contracts=9))
    made._session = session  # type: ignore[attr-defined]
    return made, session


@pytest.mark.asyncio
async def test_a_stale_read_after_our_own_close_is_not_adopted() -> None:
    """🔴 12-01 SOL 재연 — 우리 청산이 9 를 다 닫았는데 조회가 9 를 보인다 = 늦은 조회."""
    made, session = _sol_runner([_close_fill(9)])
    assert await made.adopt() is False
    row = session.ledger.records[0]
    assert row.outcome is Outcome.SIGNAL_EXIT, "진짜 청산 줄을 취소로 바꾸지 않는다"
    assert not any(r.outcome is Outcome.OPEN for r in session.ledger.records)
    assert getattr(made, "_adopt_refused", None) is None, "늦은 조회는 거부(오류)가 아니다"


@pytest.mark.asyncio
async def test_a_false_close_without_our_close_order_is_still_adopted() -> None:
    """T599 SUSHI 꼴 — 원장이 늦은 0 을 믿고 주문 없이 닫았다 · 거래소는 닫은 적이 없다."""
    made, session = _sol_runner([])
    assert await made.adopt() is True
    assert session.ledger.records[0].outcome is Outcome.CANCELLED
    assert any(r.outcome is Outcome.OPEN for r in session.ledger.records)


@pytest.mark.asyncio
async def test_a_partly_closed_read_that_shows_more_than_can_remain_is_stale() -> None:
    """우리 청산이 4 를 닫았는데 조회가 9 — 남을 수 있는 것은 5 뿐이다."""
    made, session = _sol_runner([_close_fill(4, size=9)])
    assert await _lags(made, 9) is True
    assert await made.adopt() is False
    assert session.ledger.records[0].outcome is Outcome.SIGNAL_EXIT


# ── 4-1. 독립 검토 보완 — 늦은 조회로 봐주는 것은 그 체결 뒤 짧은 창 안뿐 ────────────


@pytest.mark.asyncio
async def test_after_the_window_a_same_size_position_is_a_real_orphan() -> None:
    """🔴 예전엔 쌍둥이 창 48 시간 내내 봐줘 진짜 고아를 끝내 안 받았다(손절이 안 섬)."""
    made, session = _sol_runner([_close_fill(9, ago=OLD)])
    assert await _lags(made, 9) is False
    assert await made.adopt() is True, "창을 넘겨서도 보이면 진짜 고아다 — 이어받는다"
    assert session.ledger.records[0].outcome is Outcome.SIGNAL_EXIT, (
        "우리 이름의 체결이 닫은 진짜 청산 줄은 취소하지 않는다"
    )
    assert any(r.outcome is Outcome.OPEN for r in session.ledger.records)


@pytest.mark.asyncio
async def test_an_unknown_close_time_is_not_excused() -> None:
    """시각을 못 읽으면 봐주지 않는다(이어받기가 손절을 세우는 쪽) — 그래도 청산 줄은 그대로."""
    made, session = _sol_runner([_close_fill(9, ago=None)])
    assert await _lags(made, 9) is False
    assert await made.adopt() is True
    assert session.ledger.records[0].outcome is Outcome.SIGNAL_EXIT


@pytest.mark.asyncio
async def test_a_slightly_ahead_exchange_clock_is_still_just_now() -> None:
    """거래소 시각이 몇 초 앞서도(시계 어긋남) 창 안이면 같은 "방금" 이다."""
    made, _session = _sol_runner([_close_fill(9, ago=-3.0)])
    assert await _lags(made, 9) is True


@pytest.mark.asyncio
async def test_the_window_is_counted_from_the_latest_named_fill() -> None:
    """나눠 체결됐으면 가장 늦은 체결부터 잰다 — 옛 조각 때문에 방금 닫은 것을 놓치지 않는다."""
    made, _session = _sol_runner([_close_fill(5, ago=OLD), _close_fill(4, ago=1.0)])
    assert await _lags(made, 9) is True


@pytest.mark.asyncio
async def test_someone_elses_close_is_not_our_evidence() -> None:
    """다른 매매 이름 · 같은 방향 체결(진입)은 이 기록의 청산 증거가 아니다."""
    entry_fill = {
        "text": "t-c705e1-03f06a90-en-0",
        "size": "9",
        "left": "0",
        "fill_price": "73.67",
        "finish_as": "filled",
    }
    other = _close_fill(9, trade8="aaaabbbb")
    made, _session = _sol_runner([entry_fill, other])
    assert await _lags(made, 9) is False


@pytest.mark.asyncio
async def test_an_unreadable_history_does_not_block_adoption() -> None:
    """⛔ 못 읽으면 막지 않는다 — 이어받기는 손절을 세우는 쪽이다(규칙 #8-1)."""
    made, _session = _sol_runner([_close_fill(9)])

    async def broken(_instrument: object) -> list[dict[str, str]]:
        raise RuntimeError("timeout")

    made._orders.recent_orders = broken  # type: ignore[attr-defined]
    assert await _lags(made, 9) is False


# ── 5. 이어받은 그 자리에서 손절이 덮는다 ────────────────────────────────────────


class _PricedExchange(ShareExchange):
    """몫 손절을 아는 가짜 거래소 + 포지션 평단 · **늦은 조회**(옛 값을 `lag` 번 더 돌려준다)."""

    def __init__(self, size: int) -> None:
        super().__init__(size)
        self.lag: list[int] = []

    async def position_snapshot(self, instrument: Any) -> dict[str, str]:
        del instrument
        shown = self.lag.pop(0) if self.lag else self.size
        return {"size": str(shown), "entry_price": "100", "leverage": "6"}


class _AdoptRunner(_Runner):
    """이어받기까지 도는 몫 모드 러너 — 세션에 커서 · 다리 귀속 · 이어받기 자리를 더한다."""

    def __init__(self, exch: ShareExchange, ledger: Ledger) -> None:
        super().__init__(exch, ledger)
        book = SimpleNamespace(share_same_side=True, attribution="leg@0.1.0")
        base = self._session

        def book_for(direction: Direction) -> SimpleNamespace:
            del direction
            return book

        def adopt(record: TradeRecord) -> None:
            del record

        self._session = cast(
            "Any",
            SimpleNamespace(
                instrument=base.instrument,
                ledger=ledger,
                guarded=True,
                auto=True,
                playbooks=(book, book),
                release=base.release,
                cursor=datetime(2026, 1, 2, 1, 0, tzinfo=UTC),
                leg_leverage={},
                waiting_trade=None,
                book_for=book_for,
                adopt=adopt,
            ),
        )
        self._sent: set[str] = set()
        self.placed: dict[str, dict[str, str]] = {}
        self._adopt_refused: str | None = None


def _orphan_case(*, contracts: int = 2) -> tuple[_AdoptRunner, _PricedExchange, TradeRecord]:
    """SAND 꼴 — 세션은 닫았는데(청산 주문이 안 나감) 거래소에는 남았고 손절은 거둬졌다."""
    led = Ledger()
    gone = TradeRecord(
        trade_id="cccccccc3333",
        playbook="leg@0.1.0",
        actor=Actor.SYSTEM,
        direction=Direction.LONG,
        placed_at=datetime(2026, 1, 1, tzinfo=UTC),
        opened_at=datetime(2026, 1, 1, tzinfo=UTC),
        closed_at=datetime(2026, 1, 2, 0, 55, tzinfo=UTC),
        entry=Decimal(100),
        exit_price=Decimal(101),
        planned_stop=Decimal(95),
        planned_first=Decimal(130),
        planned_target=Decimal(130),
        outcome=Outcome.SIGNAL_EXIT,
        contracts=contracts,
    )
    led.add(gone)
    exch = _PricedExchange(size=contracts)
    run = _AdoptRunner(exch, led)
    run.__dict__["_mismatch_streak"] = 2
    return run, exch, gone


def test_an_adopted_position_is_covered_at_once(monkeypatch: pytest.MonkeyPatch) -> None:
    """🔴 점검 루프의 이어받기 — 예전에는 다음 걸음(최대 4 시간)까지 손절이 없었다."""
    monkeypatch.setattr(lr, "ADOPT_RETRY_S", 0.0)
    run, exch, _gone = _orphan_case()
    asyncio.run(run._retry_adopt())
    held = [r for r in run._session.ledger.records if r.outcome is Outcome.OPEN]
    assert len(held) == 1, "고아를 이어받았다"
    stop = exch.stops.get(order_key(held[0].trade_id, "stop_loss", 0, RUN))
    assert stop is not None, "이어받은 그 자리에서 손절이 걸린다"
    assert stop[:2] == (Decimal("95.0"), 2), "원장의 마지막 계획 · 거래소 크기로"


def test_manual_adopt_also_covers_at_once() -> None:
    run, exch, _gone = _orphan_case(contracts=3)
    run._stepping = asyncio.Lock()
    got = asyncio.run(run.manual_adopt())
    assert got["adopted"] == "yes"
    held = next(r for r in run._session.ledger.records if r.outcome is Outcome.OPEN)
    assert order_key(held.trade_id, "stop_loss", 0, RUN) in exch.stops


def test_a_failed_guard_after_adoption_is_loud_not_fatal(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(lr, "ADOPT_RETRY_S", 0.0)
    run, _exch, _gone = _orphan_case()
    seen: list[str] = []

    def error(event: str, **kw: Any) -> None:
        del kw
        seen.append(event)

    run._log = cast("Any", SimpleNamespace(error=error, info=error, warning=error))

    async def boom(**_kw: Any) -> None:
        raise RuntimeError("rate limited")

    run._guard_stop = boom  # type: ignore[method-assign]
    asyncio.run(run._retry_adopt())
    assert "live_adopt_guard_failed" in seen
    assert any(r.outcome is Outcome.OPEN for r in run._session.ledger.records)


def test_a_real_orphan_after_our_old_close_is_adopted_and_covered(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """독립 검토 보완 — 우리 청산이 창 밖이면 같은 크기 포지션은 진짜 고아: 이어받고 손절을 세운다.

    그 기록의 청산은 우리 이름의 체결이 실제로 낸 것이라 취소하지 않는다.
    """
    monkeypatch.setattr(lr, "ADOPT_RETRY_S", 0.0)
    run, exch, gone = _orphan_case(contracts=4)
    exch.history = [_close_fill(4, trade8=gone.trade_id[:8], ago=OLD)]
    asyncio.run(run._retry_adopt())
    held = [r for r in run._session.ledger.records if r.outcome is Outcome.OPEN]
    assert len(held) == 1
    assert order_key(held[0].trade_id, "stop_loss", 0, RUN) in exch.stops
    now = next(r for r in run._session.ledger.records if r.trade_id == gone.trade_id)
    assert now.outcome is Outcome.SIGNAL_EXIT


# ── 6. 속성: 늦은 조회 · 이름 있는 체결 · 손절 유무가 어떤 조합으로 와도 ─────────────


def test_property_adoption_never_cancels_a_named_close_and_always_covers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """속성(씨앗 고정 · 800 경우 · 독립 검토 보완으로 "창 안 · 밖" 과 "진짜 고아" 갈래를 더함):

    - 우리 이름의 청산 체결이 그 기록을 (일부라도) 닫았으면 그 줄은 **취소되지 않는다**.
    - 원장에 열린 기록이 생기면 거래소 손절이 **그 크기를 덮는다**.
    - 그 체결이 창(`STALE_READ_WINDOW_S`) 안이면 같은 크기로 보이는 포지션은 **미룬다**(늦은 조회).
    - 창 밖이거나 시각을 모르는데 같은 크기 포지션이 정말 있으면 **이어받고 손절을 세운다**.
    - 이름 있는 청산이 없으면(주문 없이 닫은 거짓 청산) 예전처럼 이어받고 그 줄을 취소한다.
    """
    monkeypatch.setattr(lr, "ADOPT_RETRY_S", 0.0)
    rng = random.Random(20261201)
    for case in range(800):
        n = rng.randint(1, 40)
        run, exch, gone = _orphan_case(contracts=n)
        closed_by_us = rng.choice([0, 0, n, n, rng.randint(1, n)])
        age = rng.choice([0.7, 5.0, OLD, None])
        recent = age is not None and age <= lr.STALE_READ_WINDOW_S
        # 우리 청산 뒤 같은 방향 · 같은 크기 포지션이 거래소에 정말 생겼나(진짜 고아)
        real_orphan = rng.random() < 0.5
        rows: list[dict[str, str]] = []
        left = closed_by_us
        while left > 0:
            part = rng.randint(1, left)
            rows.append(_close_fill(part, trade8=gone.trade_id[:8], ago=age))
            left -= part
        rng.shuffle(rows)
        exch.history = rows
        # 거래소 실제 크기 · 조회는 옛 값(n)을 0 ~ 3 번 더 보일 수 있다
        exch.size = n if real_orphan else n - closed_by_us
        exch.lag = [n] * rng.randint(0, 3)
        for _ in range(rng.randint(1, 4)):
            asyncio.run(run._retry_adopt())
        now = next(r for r in run._session.ledger.records if r.trade_id == gone.trade_id)
        opened = [r for r in run._session.ledger.records if r.outcome is Outcome.OPEN]
        tag = f"#{case} n={n} 닫음={closed_by_us} 나이={age} 진짜={real_orphan}"
        if closed_by_us > 0:
            assert now.outcome is Outcome.SIGNAL_EXIT, f"{tag} 이름 있는 청산 줄이 취소됐다"
        for rec in opened:
            stop = exch.stops.get(order_key(rec.trade_id, "stop_loss", 0, RUN))
            assert stop is not None and stop[1] == rec.contracts, (
                f"{tag} 열린 기록 {rec.contracts} 을 손절이 못 덮는다"
            )
        if closed_by_us == n and recent:
            assert not opened, f"{tag} 창 안의 같은 크기는 늦은 조회로 미룬다"
        if closed_by_us > 0 and not recent and real_orphan:
            assert opened, f"{tag} 창 밖 진짜 고아를 끝내 안 받았다(손절이 안 섬)"
        if closed_by_us == 0:
            # 늦은 조회도 옛 값 = 지금 값(n)이다 — 주문 없이 닫힌 거짓 청산이므로 예전처럼 받는다
            assert opened and now.outcome is Outcome.CANCELLED, f"{tag} 거짓 청산을 못 받았다"


def test_ghost_and_orphan_codes_keep_their_meaning() -> None:
    """회귀 — 가만히 있는 판의 갈림은 그대로 고아 · 유령(오류)이다."""
    assert compare([shot(held=-12, protected=12)])[0].code == ORPHAN
    assert compare([shot(held=0, protected=0, on_book=True)])[0].code == GHOST
