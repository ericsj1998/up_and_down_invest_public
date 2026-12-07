"""몫 청산 — 같은 걸음에 다른 몫이 방금 들었을 때 늦은 포지션 조회를 믿지 않는다 (2026-11-17 사고).

사고: 한 포지션을 두 몫이 나눠 쓰는 판에서 같은 봉에 새 몫이 들고(60 계약) 옛 몫(118 계약)이
시간 청산됐다. 새 몫 체결 1 초 뒤 거래소 포지션 조회가 아직 옛 값(118)을 돌려줘
`min(118, 118 - 60) = 58` 계약만 닫혔고, 거래소에는 60 계약이 원장 · 손절 밖에 남았다.

지키는 것:

- 방금 든 몫이 있는데 포지션이 몫 합보다 적으면 **닫지 않고** 미룬다(이 몫 손절은 그대로).
- 다시 읽는 사이 포지션이 따라오면 그 자리에서 제 크기로 닫는다.
- 미룬 뒤 다음 걸음에는 제 크기로 닫는다 — 그때도 적으면 예전처럼 남은 만큼만(몫 손절 발동).
- 방금 든 몫이 없으면 예전 길 그대로다(`tests/test_share_runner.py` 가 지킨다).
"""

from __future__ import annotations

import asyncio
import inspect
import time
from dataclasses import replace as dc_replace
from datetime import UTC, datetime
from decimal import Decimal

import pytest

from test_share_runner import (
    ShareExchange,
    _Runner,  # pyright: ignore[reportPrivateUsage]
    adding,
    closed,
    key,
    now_of,
    share,
    tp_fill,
    two_shares,
)
from updown.common.domain.instrument import Instrument
from updown.orchestration.walkforward import live_runner
from updown.orchestration.walkforward.ledger import Direction, Ledger, Outcome, TradeRecord

BAR = datetime(2026, 1, 2, tzinfo=UTC)  # `closed()` 가 닫는 시각 — 같은 봉


@pytest.fixture(autouse=True)
def no_wait(monkeypatch: pytest.MonkeyPatch) -> None:
    """다시 읽기 사이 쉼을 없앤다 — 시험은 순서만 본다."""
    monkeypatch.setattr(live_runner, "SHARE_HELD_REREAD_S", 0)


def fresh_pair(on_exchange: int) -> tuple[_Runner, ShareExchange, TradeRecord, TradeRecord]:
    """옛 몫 A(5 계약)와 같은 봉에 방금 든 몫 B(3 계약) — 거래소는 `on_exchange` 계약을 말한다."""
    led = Ledger()
    a = share("aaaaaaaa1111", stop="95", contracts=5, playbook="breakout@0.1.0")
    b = dc_replace(
        share("bbbbbbbb2222", stop="90", contracts=3, playbook="channel@0.1.0"), opened_at=BAR
    )
    led.add(a)
    led.add(b)
    exch = ShareExchange(size=on_exchange)
    return _Runner(exch, led), exch, a, b


def time_exit(run: _Runner, a: TradeRecord, b: TradeRecord) -> None:
    """A 가 이 봉에 시간 청산으로 닫혔다 — 걸음이 그것을 거래소로 옮긴다."""
    run._session.ledger.replace(closed(a, Outcome.TIME_EXIT))  # pyright: ignore[reportPrivateUsage]
    asyncio.run(run._apply_exit(a, shares=[a, b]))  # pyright: ignore[reportPrivateUsage]


def test_stale_position_defers_the_close_and_keeps_the_stop() -> None:
    """거래소가 아직 옛 몫만 말한다(5) — 예전엔 min(5, 5 - 3) = 2 계약만 닫았다."""
    run, exch, a, b = fresh_pair(on_exchange=5)
    asyncio.run(run._guard_stop())  # pyright: ignore[reportPrivateUsage]
    time_exit(run, a, b)
    assert exch.closes == [], "모르면 닫지 않는다 — 덜 닫으면 손절 없는 계약이 남는다"
    assert key(a) in exch.stops and key(b) in exch.stops, "두 몫 손절이 계속 지킨다"
    assert run.failures == 1


def test_deferred_close_is_done_in_full_on_the_next_step() -> None:
    run, exch, a, b = fresh_pair(on_exchange=5)
    asyncio.run(run._guard_stop())  # pyright: ignore[reportPrivateUsage]
    time_exit(run, a, b)
    exch.size = 8  # 거래소가 따라왔다 — 두 몫의 합
    asyncio.run(run._retry_share_exits())  # pyright: ignore[reportPrivateUsage]
    assert exch.closes == [Decimal(5)] and exch.size == 3
    assert key(a) not in exch.stops and key(b) in exch.stops


def test_position_that_catches_up_during_rereads_is_closed_at_once() -> None:
    run, exch, a, b = fresh_pair(on_exchange=5)
    asyncio.run(run._guard_stop())  # pyright: ignore[reportPrivateUsage]
    reads = {"n": 0}

    async def lagging(instrument: Instrument) -> dict[str, str]:
        del instrument
        reads["n"] += 1
        if reads["n"] == 2:  # 둘째 조회부터 새 몫이 보인다
            exch.size = 8
        return {"size": str(exch.size), "leverage": "6"}

    exch.position_snapshot = lagging  # type: ignore[method-assign]
    time_exit(run, a, b)
    assert exch.closes == [Decimal(5)] and exch.size == 3
    assert run.failures == 0


def test_still_short_on_the_retry_falls_back_to_what_is_left() -> None:
    """다음 걸음에도 적고 A 가 줄었다는 이름 있는 체결이 있다 — 예전 길: 남은 만큼만.

    T1225 결정 2(2026-12-07) 뒤로는 적게 보이는 것만으로는 "나갔다" 로 안 본다 — A 목표
    지정가 1 계약 체결이 그 증거다(없으면 아래 시험처럼 미룬다).
    """
    run, exch, a, b = fresh_pair(on_exchange=5)
    asyncio.run(run._guard_stop())  # pyright: ignore[reportPrivateUsage]
    time_exit(run, a, b)
    exch.size = 7  # 새 몫 3 은 들어왔고 옛 몫은 4 만 남았다
    exch.history.insert(0, tp_fill(a, size=1))
    asyncio.run(run._retry_share_exits())  # pyright: ignore[reportPrivateUsage]
    assert exch.closes == [Decimal(4)] and exch.size == 3


def test_still_short_on_the_retry_without_a_named_fill_defers_again() -> None:
    """T1225 결정 2 — 이름 있는 증거 없이 적으면 덜 닫지 않고 A 손절을 둔 채 또 미룬다."""
    run, exch, a, b = fresh_pair(on_exchange=5)
    asyncio.run(run._guard_stop())  # pyright: ignore[reportPrivateUsage]
    time_exit(run, a, b)
    exch.size = 7
    asyncio.run(run._retry_share_exits())  # pyright: ignore[reportPrivateUsage]
    assert exch.closes == [], "증거 없이 4 만 닫으면 원장 갈림이 풀릴 때 계약이 손절 없이 남는다"
    assert key(a) in exch.stops and key(b) in exch.stops


def test_full_position_with_a_fresh_share_closes_normally() -> None:
    """조회가 제때 따라온 보통 경우 — 아무것도 미루지 않는다."""
    run, exch, a, b = fresh_pair(on_exchange=8)
    asyncio.run(run._guard_stop())  # pyright: ignore[reportPrivateUsage]
    time_exit(run, a, b)
    assert exch.closes == [Decimal(5)] and exch.size == 3
    assert run.failures == 0


# ── 뿌리: 닫기를 먼저, 열기를 나중에(T852 S1) ─────────────────────────────────────────


def closing_first() -> tuple[_Runner, ShareExchange, TradeRecord, TradeRecord]:
    """세션이 이 봉에 A(5)를 닫고 B 를 새로 열었다 — 러너는 **A 를 먼저** 닫는다(B 는 아직 안 보냄).

    B 는 원장에만 있고 계약 수가 0 이다. 거래소는 A 의 5 계약만 들고 있다 — 이것이 정확한 값이다.
    """
    led = Ledger()
    a = share("aaaaaaaa1111", stop="95", contracts=5, playbook="crash@0.1.0")
    b = dc_replace(
        share("bbbbbbbb2222", stop="90", contracts=0, playbook="crash@0.1.0"), opened_at=BAR
    )
    led.add(a)
    exch = ShareExchange(size=5)
    run = _Runner(exch, led)
    run._sent = {a.trade_id}  # pyright: ignore[reportPrivateUsage]
    run._revived_open = frozenset()  # pyright: ignore[reportPrivateUsage]
    run.placed = {}
    asyncio.run(run._guard_stop())  # pyright: ignore[reportPrivateUsage]
    led.add(b)
    return run, exch, a, b


def test_closing_before_the_new_entry_is_sent_needs_no_position_guesswork() -> None:
    """사고의 뿌리 — 예전엔 B 진입을 먼저 보내고 A 를 닫아, 조회가 늦으면 5 - 3 = 2 만 닫혔다.

    닫기를 먼저 하면 "거래소 - 다른 몫" 산수에 방금 보낸 진입이 끼지 않는다. 다시 읽기도 미루기도
    필요 없다.
    """
    run, exch, a, _b = closing_first()
    run._session.ledger.replace(closed(a, Outcome.TIME_EXIT))  # pyright: ignore[reportPrivateUsage]
    assert asyncio.run(run._apply_exit(a, shares=[a])) is True  # pyright: ignore[reportPrivateUsage]
    assert exch.closes == [Decimal(5)] and exch.size == 0
    assert run.failures == 0 and not run._exit_state()[0]  # pyright: ignore[reportPrivateUsage]


def test_only_the_share_that_failed_to_close_is_reported() -> None:
    run, exch, a, b = two_shares(a_contracts=5)
    asyncio.run(run._guard_stop())  # pyright: ignore[reportPrivateUsage]
    run._session.ledger.replace(closed(a, Outcome.TAKE_PROFIT))  # pyright: ignore[reportPrivateUsage]
    run._session.ledger.replace(closed(b, Outcome.TAKE_PROFIT))  # pyright: ignore[reportPrivateUsage]
    real = exch.submit_order

    async def refuse_b(order: object) -> object:
        if int(order.quantity) == 3:  # type: ignore[attr-defined]  # B 의 3 계약만 거절
            raise RuntimeError("REDUCE_ONLY_FAIL")
        return await real(order)

    exch.submit_order = refuse_b  # type: ignore[method-assign]
    assert asyncio.run(run._apply_exit(a, shares=[a, b])) is False  # pyright: ignore[reportPrivateUsage]
    failed = run._exit_failed  # pyright: ignore[reportPrivateUsage]
    assert failed is not None and [item.trade_id for item in failed] == [b.trade_id], (
        "거래소에서 닫힌 A 까지 보유로 되돌리지 않는다"
    )


def test_an_unsent_entry_that_cannot_coexist_with_a_reverted_share_is_voided() -> None:
    """A 의 목표 청산이 거래소에서 실패해 보유로 되돌린다 — 같은 다리의 새 진입 B 는 거둔다.

    세션은 다리마다 보유 한 칸이라, 되돌린 A 가 그 칸의 B 를 덮어쓴다(B 는 세션이 모르는 몫이 된다).
    닫기를 먼저 옮기므로 B 는 아직 주문 전이다 — 원장만 거둔다.
    """
    run, exch, a, b = closing_first()
    other = dc_replace(
        share("cccccccc3333", stop="90", contracts=0, playbook="channel@0.1.0"), opened_at=BAR
    )
    run._session.ledger.add(other)  # pyright: ignore[reportPrivateUsage]
    run._session.ledger.replace(closed(a, Outcome.TAKE_PROFIT))  # pyright: ignore[reportPrivateUsage]
    run._void_conflicting_entries([a])  # pyright: ignore[reportPrivateUsage]
    records = {r.trade_id: r for r in run._session.ledger.records}  # pyright: ignore[reportPrivateUsage]
    assert records[b.trade_id].outcome is Outcome.CANCELLED, "같은 다리 — 같이 못 든다"
    assert records[other.trade_id].outcome is Outcome.OPEN, "다른 다리 · 같은 방향은 그대로 든다"
    assert exch.adds == [], "주문은 나간 적이 없다"


def test_nothing_is_voided_when_the_close_went_through() -> None:
    run, _exch, a, b = closing_first()
    run._session.ledger.replace(closed(a, Outcome.TIME_EXIT))  # pyright: ignore[reportPrivateUsage]
    run._void_conflicting_entries([a])  # pyright: ignore[reportPrivateUsage]
    records = {r.trade_id: r for r in run._session.ledger.records}  # pyright: ignore[reportPrivateUsage]
    assert records[b.trade_id].outcome is Outcome.OPEN


# ── 배포 전 독립 검토에서 나온 것(2026-11-17 저녁) ────────────────────────────────────


def test_a_failed_close_voids_an_unsent_entry_on_the_other_side() -> None:
    """A(롱)의 **시간 청산**이 거래소에서 실패했다 — 같은 걸음의 숏 진입은 보내지 않는다.

    A 는 원장에서 닫힌 채 "다시 닫기 줄" 에 서지만 그 계약은 아직 거래소에 있다. 숏 진입(줄이기
    전용이 아니다)이 나가면 그 계약을 상쇄하고, 다시 닫기가 또 팔아 원장(숏)과 거래소(롱)가
    반대로 굳는다. 같은 방향의 새 진입은 그대로 든다 — 되돌리지 않으니 그 칸은 새 진입의 것이다.
    """
    run, exch, a, b = closing_first()
    short = dc_replace(
        share("dddddddd4444", stop="110", contracts=0, playbook="tri@0.1.0"),
        opened_at=BAR,
        direction=Direction.SHORT,
    )
    run._session.ledger.add(short)  # pyright: ignore[reportPrivateUsage]
    run._session.ledger.replace(closed(a, Outcome.TIME_EXIT))  # pyright: ignore[reportPrivateUsage]
    run._void_conflicting_entries([a])  # pyright: ignore[reportPrivateUsage]
    records = {r.trade_id: r for r in run._session.ledger.records}  # pyright: ignore[reportPrivateUsage]
    assert records[short.trade_id].outcome is Outcome.CANCELLED, (
        "반대 방향 — 못 닫은 계약을 상쇄한다"
    )
    assert records[b.trade_id].outcome is Outcome.OPEN, (
        "같은 방향 · 같은 다리 — 그 칸은 새 진입의 것"
    )
    assert exch.adds == []


def test_a_share_waiting_to_be_closed_again_blocks_only_the_other_side() -> None:
    """일부만 체결돼 다시 닫기 줄에 선 몫 — 닫기는 "참" 을 돌려줘 보유로 되돌리지 않는다.

    그 계약은 아직 거래소에 있다. 반대 방향 새 진입은 보내지 않고, 같은 다리 · 같은 방향 새
    진입은 그대로 든다(되돌리지 않으니 그 칸은 새 진입의 것이다 — 목표 청산이어도).
    """
    run, _exch, a, b = closing_first()
    short = dc_replace(
        share("dddddddd4444", stop="110", contracts=0, playbook="tri@0.1.0"),
        opened_at=BAR,
        direction=Direction.SHORT,
    )
    run._session.ledger.add(short)  # pyright: ignore[reportPrivateUsage]
    run._session.ledger.replace(closed(a, Outcome.TAKE_PROFIT))  # pyright: ignore[reportPrivateUsage]
    run._void_conflicting_entries([a], reverting=False)  # pyright: ignore[reportPrivateUsage]
    records = {r.trade_id: r for r in run._session.ledger.records}  # pyright: ignore[reportPrivateUsage]
    assert records[short.trade_id].outcome is Outcome.CANCELLED
    assert records[b.trade_id].outcome is Outcome.OPEN, "같은 다리여도 안 거둔다 — 되돌리지 않는다"


def test_the_step_checks_the_reclose_queue_before_sending_entries() -> None:
    step = inspect.getsource(live_runner.LiveRunner._walk_once)  # pyright: ignore[reportPrivateUsage]
    guard = "self._void_conflicting_entries(waiting, reverting=False)"
    assert "waiting = list(self._exit_state()[0].values())" in step
    assert step.index('"apply_exit"') < step.index(guard) < step.index('"place"')


def test_a_share_that_is_still_open_does_not_void_anything() -> None:
    """닫기 단계가 통째로 던지면 이 걸음에 안 닫은 몫도 섞여 온다 — 그것으로는 거두지 않는다."""
    run, _exch, a, b = closing_first()
    run._void_conflicting_entries([a])  # pyright: ignore[reportPrivateUsage]  # A 는 아직 열려 있다
    records = {r.trade_id: r for r in run._session.ledger.records}  # pyright: ignore[reportPrivateUsage]
    assert records[b.trade_id].outcome is Outcome.OPEN


def test_a_target_that_filled_just_before_the_step_is_not_read_as_a_lagging_entry() -> None:
    """A 의 익절 지정가가 걸음 직전에 체결됐고(거래소 0) 같은 걸음에 B 가 새로 든다(아직 안 보냄).

    예전엔 "같은 봉에 다른 몫이 열렸다" 만 보고 조회 지연으로 읽어 닫기 실패로 돌려줬다 — 걸음이
    A 를 보유로 되돌리며 같은 다리의 B 를 거뒀다(정상 진입 하나를 놓침). 계약 수 0 인 몫은
    거래소에 없으니 조회가 적게 보이는 까닭이 될 수 없다.
    """
    run, exch, a, _b = closing_first()
    exch.size = 0
    exch.history.insert(0, tp_fill(a, size=5))
    run._session.ledger.replace(closed(a, Outcome.TAKE_PROFIT))  # pyright: ignore[reportPrivateUsage]
    assert asyncio.run(run._apply_exit(a, shares=[a])) is True  # pyright: ignore[reportPrivateUsage]
    assert exch.closes == [] and run.failures == 0
    assert not run._exit_due_map() and run._exit_failed in (None, [])  # pyright: ignore[reportPrivateUsage]
    assert key(a) not in exch.stops, "나간 몫의 손절은 거둔다"


def test_named_fills_are_asked_before_waiting_for_a_lagging_read() -> None:
    """방금 진입을 보냈고 조회가 적게 보인다 — 그런데 내 몫의 목표가 다 체결된 기록이 있다.

    적게 보이는 까닭은 "방금 든 몫이 안 보임" 과 "내 몫이 이미 나감" 둘이다. 뒤쪽은 이름 있는
    체결이 사실로 말해 준다 — 기다리며 미루지 않는다.
    """
    run, exch, a, b = sent_pair(on_exchange=3)  # B 3 계약만 남았다 — A 는 목표로 나갔다
    exch.history.insert(0, tp_fill(a, size=5))
    time_exit(run, a, b)
    assert exch.closes == [], "이미 나간 몫을 또 팔지 않는다"
    assert a.trade_id not in run._exit_due_map(), "미루지도 않는다"  # pyright: ignore[reportPrivateUsage]
    assert key(a) not in exch.stops and key(b) in exch.stops


# ── 같은 꼴 점검에서 나온 것(2026-11-17) ─────────────────────────────────────────────


def sent_pair(on_exchange: int) -> tuple[_Runner, ShareExchange, TradeRecord, TradeRecord]:
    """A(5) · B(3) — 러너가 **방금 진입 주문을 보냈다**(닫힌 봉 · 열린 봉 시각으로는 못 가른다).

    봉 사이 감시가 닫을 때의 꼴이다: 닫은 시각이 지금이라 "같은 봉에 열렸나" 로는 방금 든 몫을
    못 알아본다. 보낸 시각 기억으로 알아본다.
    """
    run, exch, a, b = two_shares(a_contracts=5)
    exch.size = on_exchange
    run._stepping = asyncio.Lock()  # pyright: ignore[reportPrivateUsage]
    asyncio.run(run._guard_stop())  # pyright: ignore[reportPrivateUsage]
    run._mark_entry_sent()  # pyright: ignore[reportPrivateUsage]
    return run, exch, a, b


def stale_read(exch: ShareExchange, size: int) -> None:
    """포지션 조회가 옛 값(`size`)만 돌려준다 — 거래소 실제 크기(`exch.size`)와 다르다."""

    async def old(instrument: Instrument) -> dict[str, str]:
        del instrument
        return {"size": str(size), "leverage": "6"}

    exch.position_snapshot = old  # type: ignore[method-assign]


def test_a_just_sent_entry_defers_the_close_whatever_the_bar_times_say() -> None:
    run, exch, a, b = sent_pair(on_exchange=5)
    time_exit(run, a, b)
    assert exch.closes == [], "방금 보낸 진입이 조회에 아직 없다 — 덜 닫지 않는다"
    assert key(a) in exch.stops and key(b) in exch.stops
    assert a.trade_id in run._exit_due_map()  # pyright: ignore[reportPrivateUsage]


def test_the_watch_loop_closes_the_deferred_share_without_waiting_for_a_step() -> None:
    run, exch, a, b = sent_pair(on_exchange=5)
    time_exit(run, a, b)
    exch.size = 8  # 거래소가 따라왔다
    run._exit_due_map()[a.trade_id] = 0.0  # pyright: ignore[reportPrivateUsage] — 때가 됐다
    asyncio.run(run._retry_stale_share_exits())  # pyright: ignore[reportPrivateUsage]
    assert exch.closes == [Decimal(5)] and exch.size == 3
    assert key(a) not in exch.stops and key(b) in exch.stops
    assert not run._exit_due_map()  # pyright: ignore[reportPrivateUsage]


def test_a_deferred_close_that_is_not_due_yet_is_left_alone() -> None:
    run, exch, a, b = sent_pair(on_exchange=5)
    time_exit(run, a, b)
    exch.size = 8
    asyncio.run(run._retry_stale_share_exits())  # pyright: ignore[reportPrivateUsage]
    assert exch.closes == [], "방금 미뤘다 — 조회가 따라올 틈을 준다"


def test_still_short_inside_the_fresh_window_defers_again() -> None:
    run, exch, a, b = sent_pair(on_exchange=5)
    time_exit(run, a, b)
    run._exit_due_map()[a.trade_id] = 0.0  # pyright: ignore[reportPrivateUsage]
    asyncio.run(run._retry_stale_share_exits())  # pyright: ignore[reportPrivateUsage]
    assert exch.closes == [], "아직 방금이다 — 여전히 적으면 또 미룬다(손절은 걸려 있다)"
    assert a.trade_id in run._exit_due_map()  # pyright: ignore[reportPrivateUsage]


def test_after_the_fresh_window_the_exchange_is_trusted() -> None:
    """방금이 지났는데도 적고 A 가 줄었다는 이름 있는 체결이 있다 — 남은 만큼만 닫는다.

    T1225 결정 2 뒤로 증거가 없으면 `SHARE_SHORT_DEFER_S` 까지 미루고 그 뒤 예전 길이다(끝없이
    미루지 않는다 · `tests/test_t1225_uncovered_auto_stop.py`).
    """
    run, exch, a, b = sent_pair(on_exchange=5)
    time_exit(run, a, b)
    exch.size = 7
    exch.history.insert(0, tp_fill(a, size=1))
    run._entry_sent_mono = time.monotonic() - 2 * live_runner.SHARE_FRESH_S  # pyright: ignore[reportPrivateUsage]
    run._exit_due_map()[a.trade_id] = 0.0  # pyright: ignore[reportPrivateUsage]
    asyncio.run(run._retry_stale_share_exits())  # pyright: ignore[reportPrivateUsage]
    assert exch.closes == [Decimal(4)] and exch.size == 3


def test_a_share_whose_stop_just_fired_is_not_sold_again_on_a_stale_high_read() -> None:
    """A 손절이 방금 발동했는데(거래소 3) 조회는 옛 8 — 예전엔 5 계약을 또 팔아 B 가 나갔다."""
    run, exch, a, b = two_shares(a_contracts=5)
    asyncio.run(run._guard_stop())  # pyright: ignore[reportPrivateUsage]
    exch.fire(key(a), 5, "94.9")
    stale_read(exch, 8)
    time_exit(run, a, b)
    assert exch.closes == [], "🔴 이미 나간 몫을 또 팔면 남의 몫 계약이 나간다"
    assert key(b) in exch.stops


def test_a_share_whose_target_just_filled_is_not_sold_again_on_a_stale_high_read() -> None:
    run, exch, a, b = two_shares(a_contracts=5)
    asyncio.run(run._guard_stop())  # pyright: ignore[reportPrivateUsage]
    exch.size = 3
    exch.history.insert(0, tp_fill(a, size=5))
    stale_read(exch, 8)
    time_exit(run, a, b)
    assert exch.closes == []
    assert key(a) not in exch.stops and key(b) in exch.stops, "나간 몫 손절만 거둔다"


def test_a_partial_target_fill_is_not_proof_that_the_share_is_out() -> None:
    """반익 다리도 같은 이름이다 — 처음 든 크기 전부가 아니면 증거가 아니다(닫을 것은 닫는다)."""
    run, exch, a, b = two_shares(a_contracts=5)
    asyncio.run(run._guard_stop())  # pyright: ignore[reportPrivateUsage]
    exch.history.insert(0, tp_fill(a, size=2))
    time_exit(run, a, b)
    assert exch.closes == [Decimal(5)] and exch.size == 3


def test_panic_does_not_throw_a_share_whose_stop_just_fired() -> None:
    run, exch, a, b = two_shares(a_contracts=5)
    asyncio.run(run._guard_stop())  # pyright: ignore[reportPrivateUsage]
    exch.fire(key(a), 5, "94.9")
    stale_read(exch, 8)
    sent = asyncio.run(run._panic_close(a, "시험"))  # pyright: ignore[reportPrivateUsage]
    assert sent is False and exch.closes == [], "🔴 던지면 B 의 계약이 나간다"
    assert key(b) in exch.stops


def test_panic_rereads_when_an_entry_was_just_sent() -> None:
    """방금 든 내 몫이 조회에 아직 없다(3 = 남의 몫만) — 다시 읽어 보이면 던진다."""
    run, exch, a, b = sent_pair(on_exchange=3)
    reads = {"n": 0}

    async def lagging(instrument: Instrument) -> dict[str, str]:
        del instrument
        reads["n"] += 1
        if reads["n"] == 2:
            exch.size = 8
        return {"size": str(exch.size), "leverage": "6"}

    exch.position_snapshot = lagging  # type: ignore[method-assign]
    sent = asyncio.run(run._panic_close(a, "시험"))  # pyright: ignore[reportPrivateUsage]
    assert sent is True and exch.closes == [Decimal(5)] and exch.size == 3
    assert key(b) in exch.stops


def adding_after_entry(on_exchange: int) -> tuple[_Runner, ShareExchange, TradeRecord, TradeRecord]:
    """A(2) · B(3 · 불타기 판정됨) — 방금 진입 주문을 보냈고 거래소는 `on_exchange` 를 말한다."""
    run, exch, a, b = adding()
    exch.size = on_exchange
    run._stepping = asyncio.Lock()  # pyright: ignore[reportPrivateUsage]
    run._share_tp_placed = {}  # pyright: ignore[reportPrivateUsage]
    run._mark_entry_sent()  # pyright: ignore[reportPrivateUsage]
    return run, exch, a, b


def test_an_add_is_not_dropped_when_a_just_sent_entry_is_not_visible_yet() -> None:
    """예전엔 `share_short` 로 그 불타기를 영구히 버렸다 — 매매법이 정한 추가 매수가 사라졌다."""
    run, exch, _a, b = adding_after_entry(on_exchange=3)
    asyncio.run(run._apply_add())  # pyright: ignore[reportPrivateUsage]
    assert exch.adds == [], "안 보이는 채로 싣지는 않는다(리스크를 늘리는 행동)"
    assert now_of(run, b).add_held is None, "버리지 않았다"
    assert run._add_retry_at is not None  # pyright: ignore[reportPrivateUsage]


def test_the_watch_loop_places_the_deferred_add_and_grows_the_stop() -> None:
    run, exch, a, b = adding_after_entry(on_exchange=3)
    asyncio.run(run._apply_add())  # pyright: ignore[reportPrivateUsage]
    exch.size = 5  # 거래소가 따라왔다
    run._add_retry_at = 0.0  # pyright: ignore[reportPrivateUsage] — 때가 됐다
    asyncio.run(run._retry_deferred_adds())  # pyright: ignore[reportPrivateUsage]
    assert exch.adds == [2] and now_of(run, b).add_contracts == 2
    assert exch.stops[key(b)][1] == 5 and exch.stops[key(a)][1] == 2, "손절 크기도 따라간다"
    assert run._add_retry_at is None  # pyright: ignore[reportPrivateUsage]


def test_an_add_catches_up_during_rereads() -> None:
    run, exch, _a, b = adding_after_entry(on_exchange=3)
    reads = {"n": 0}

    async def lagging(instrument: Instrument) -> dict[str, str]:
        del instrument
        reads["n"] += 1
        if reads["n"] == 2:
            exch.size = 5
        return {"size": str(exch.size), "leverage": "6"}

    exch.position_snapshot = lagging  # type: ignore[method-assign]
    asyncio.run(run._apply_add())  # pyright: ignore[reportPrivateUsage]
    assert exch.adds == [2] and now_of(run, b).add_contracts == 2


def test_after_the_fresh_window_a_short_position_drops_the_add() -> None:
    """방금이 지났는데도 모자라면 진짜로 어느 몫이 나간 것이다 — 예전처럼 버린다."""
    run, exch, _a, b = adding_after_entry(on_exchange=3)
    run._entry_sent_mono = time.monotonic() - 2 * live_runner.SHARE_FRESH_S  # pyright: ignore[reportPrivateUsage]
    asyncio.run(run._apply_add())  # pyright: ignore[reportPrivateUsage]
    assert exch.adds == [] and now_of(run, b).add_held == "share_short"


def test_an_unreadable_position_defers_the_add_instead_of_losing_it() -> None:
    run, exch, _a, b = adding_after_entry(on_exchange=5)
    exch.unreadable = True
    asyncio.run(run._apply_add())  # pyright: ignore[reportPrivateUsage]
    assert exch.adds == [] and now_of(run, b).add_held is None
    exch.unreadable = False
    run._add_retry_at = 0.0  # pyright: ignore[reportPrivateUsage]
    asyncio.run(run._retry_deferred_adds())  # pyright: ignore[reportPrivateUsage]
    assert exch.adds == [2]


def test_panic_without_a_fresh_entry_still_trusts_an_empty_read() -> None:
    """방금 보낸 진입이 없으면 예전 길 — 남은 것이 없으면 안 던진다."""
    run, exch, a, _b = two_shares(a_contracts=5)
    asyncio.run(run._guard_stop())  # pyright: ignore[reportPrivateUsage]
    exch.size = 3
    sent = asyncio.run(run._panic_close(a, "시험"))  # pyright: ignore[reportPrivateUsage]
    assert sent is False and exch.closes == []
