# pyright: reportPrivateUsage=false
# 집행 층의 안전 불변식은 러너의 private 메서드를 직접 두드려야 시험된다
"""T1225 결정 1 · 2 — 덮이지 않은 계약 손절 · 적게 보이는 몫 청산 미룸.

사용자 2026-12-07 "권장대로".

결정 1 — 계좌 대조가 축 D(손절이 포지션 크기를 못 덮음)를 유예(`UNCOVERED_STOP_GRACE_S`) 넘게 보면
그 종목 판이 **원장의 계획 손절**로 덮이지 않은 계약에 감량 전용 몫 손절(새 키)을 건다. 지키는 것:

- 값은 원장의 것뿐이다 — 최근 닫힌 같은 방향 시스템 매매 **하나**의 `planned_stop`(눈금은 느슨한
  쪽). 근거가 없으면(사람 주문 · 이어받은 몫 · 이름 있는 체결이 다 닫은 기록 · 목록이 진입까지 안
  닿음 · 후보 여럿) 걸지 않고 까닭을 남긴다(지금처럼 진입 막음 · 사람).
- 두 번 걸지 않는다 · 닫힌 포지션에 걸지 않는다(걸기 바로 앞에 다시 읽는다) · 방향(롱 아래 · 숏 위).
- 손절선이 이미 지났으면 최후 수단(`_panic_close_share`)과 같이 **덮이지 않은 계약만** 시장가
  (`live_uncovered_stop_blown` ⚠️ · 사용자 12-07 확정).
- 그림자 · 관찰 전용 판은 거래소를 건드리지 않는다.
- 덮던 계약이 다른 길로 사라지면 같은 유예 뒤에 그 손절을 거둔다(열린 몫 계약을 닫지 않게).

결정 2 — 세션발 몫 청산 앞에서 거래소가 원장보다 적게 보이고(방금 진입 아님) **내 몫이 줄었다는
이름 있는 증거**가 없으면 닫지 않고 미룬다(내 몫 손절 유지 · `SHARE_STALE_RETRY_S` 뒤 다시). 미룸은
`SHARE_SHORT_DEFER_S` 까지 — 넘으면 예전 길(남은 만큼 닫기)로 가고 `live_share_exit_short_expired`
를 남긴다(그때 남는 계약은 결정 1 이 덮는다).
"""

from __future__ import annotations

import asyncio
import random
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest

from test_share_runner import RUN, ShareExchange, _Runner, closed, key, two_shares
from updown.apps.api import walkforward as api_wf
from updown.common.domain.instrument import Instrument
from updown.common.domain.order import OrderKind, OrderStatus
from updown.execution.order_marks import forget_marks
from updown.marketdata.gate.trade_client import gate_text
from updown.orchestration.reconcile import NAKED, Finding, covered
from updown.orchestration.walkforward import live_runner as lr
from updown.orchestration.walkforward.ledger import (
    Actor,
    Direction,
    Ledger,
    Outcome,
    TradeRecord,
)
from updown.orchestration.walkforward.order_mapping import order_key

CURSOR = datetime(2026, 1, 2, tzinfo=UTC)
"""`_Runner` 세션 커서 — 근거 창(`ADOPT_STOP_LOOKBACK`)은 여기서 잰다."""


class _Log:
    """러너 로거 대역 — (등급, 사건, 내용)을 적는다."""

    def __init__(self) -> None:
        self.rows: list[tuple[str, str, dict[str, Any]]] = []

    def _add(self, level: str, event: str, kw: dict[str, Any]) -> None:
        self.rows.append((level, event, cast("dict[str, Any]", kw.get("payload", {}))))

    def error(self, event: str, **kw: Any) -> None:
        self._add("error", event, kw)

    def warning(self, event: str, **kw: Any) -> None:
        self._add("warning", event, kw)

    def info(self, event: str, **kw: Any) -> None:
        self._add("info", event, kw)

    def events(self) -> list[str]:
        return [event for _lvl, event, _p in self.rows]

    def payload(self, event: str) -> dict[str, Any]:
        return next(p for _lvl, name, p in self.rows if name == event)


class CoverExchange(ShareExchange):
    """덮기 손절을 보는 가짜 거래소 — 조건부 행에 발동가 · 방향이 실리고 조회마다 갈고리를 건다."""

    def __init__(self, size: int) -> None:
        super().__init__(size)
        self.longs: dict[str, bool] = {}
        self.calls: list[tuple[str, Decimal, int, bool]] = []
        self.reads = 0
        self.on_read: Callable[[int], None] | None = None
        self.foreign: list[dict[str, str]] = []
        self.orders: list[Any] = []

    async def stops_for(
        self,
        instrument: Instrument,
        trigger: Decimal,
        *,
        long: bool,
        size: int | None = None,
        key: str | None = None,
    ) -> str | None:
        assert key is not None and size is not None
        self.calls.append((key, trigger, size, long))
        self.longs[key] = long
        return await super().stops_for(instrument, trigger, long=long, size=size, key=key)

    async def open_stops(self, instrument: Instrument) -> list[dict[str, str]]:
        del instrument
        return [
            {
                "id": sid,
                "text": "t-" + name.replace(":", "-"),
                "size": str(-size if self.longs.get(name, True) else size),
                "trigger_price": str(px),
            }
            for name, (px, size, sid) in self.stops.items()
        ] + list(self.foreign)

    async def position_snapshot(self, instrument: Instrument) -> dict[str, str]:
        self.reads += 1
        if self.on_read is not None:
            self.on_read(self.reads)
        return await super().position_snapshot(instrument)

    async def submit_order(self, order: Any) -> Any:
        self.orders.append(order)
        qty = int(order.quantity)
        self.closes.append(order.quantity)
        self.size = self.size - qty if self.size > 0 else self.size + qty
        return SimpleNamespace(
            status=OrderStatus.FILLED,
            broker_order_id="c9",
            filled_quantity=Decimal(qty),
            average_price=Decimal(94),
        )


def record(
    trade_id: str,
    *,
    contracts: int,
    stop: str,
    outcome: Outcome = Outcome.SIGNAL_EXIT,
    actor: Actor = Actor.SYSTEM,
    direction: Direction = Direction.LONG,
    closed_at: datetime | None = CURSOR - timedelta(hours=1),
) -> TradeRecord:
    return TradeRecord(
        trade_id=trade_id,
        playbook="leg@0.1.0",
        actor=actor,
        direction=direction,
        placed_at=CURSOR - timedelta(hours=10),
        opened_at=CURSOR - timedelta(hours=10),
        closed_at=None if outcome is Outcome.OPEN else closed_at,
        entry=Decimal(100),
        exit_price=None if outcome is Outcome.OPEN else Decimal(101),
        planned_stop=Decimal(stop),
        planned_first=Decimal(130),
        planned_target=Decimal(130),
        outcome=outcome,
        contracts=contracts,
    )


def named(trade: TradeRecord, kind: str, size: int, *, filled: int | None = None) -> dict[str, str]:
    """우리 이름의 끝난 주문 한 줄 — `size` 는 Gate 처럼 매수 양수 · 매도 음수."""
    got = abs(size) if filled is None else filled
    sign = 1 if size > 0 else -1
    return {
        "id": f"o-{trade.trade_id[:4]}-{kind}",
        "text": gate_text(order_key(trade.trade_id, kind, 0, RUN)),
        "size": str(size),
        "left": str(sign * (abs(size) - got)),
        "fill_price": "100" if got > 0 else "",
        "finish_as": "filled" if got == abs(size) else "cancelled",
        "finish_time": str((CURSOR - timedelta(hours=9)).timestamp()),
    }


def cover_key(trade: TradeRecord) -> str:
    return order_key(trade.trade_id, "stop_loss", lr.UNCOVERED_STOP_LEG, RUN)


def ready(run: _Runner) -> _Log:
    """덮기 길이 쓰는 자리를 대역에 붙인다 — 걸음 자물쇠 · 기록기."""
    run._stepping = asyncio.Lock()
    log = _Log()
    run._log = cast("Any", log)
    return log


def sui_case(
    *, leftover: int = 2, closed_by_us: int = 2, a_contracts: int = 4
) -> tuple[_Runner, CoverExchange, TradeRecord, TradeRecord]:
    """SUI 꼴 — 열린 몫 B(3 계약 · 손절 90)와, 원장은 닫았는데 거래소에 남은 몫 A 의 계약.

    A: 롱 4 계약 · 계획 손절 95 · 신호 청산 시장가가 `closed_by_us` 만 닫았다 · A 손절은 거뒀다.
    """
    led = Ledger()
    a = record("aaaaaaaa1111", contracts=a_contracts, stop="95")
    b = record("bbbbbbbb2222", contracts=3, stop="90", outcome=Outcome.OPEN)
    led.add(a)
    led.add(b)
    exch = CoverExchange(size=3 + leftover)
    run = _Runner(exch, led)
    asyncio.run(run._guard_stop())  # B 몫 손절만 걸린다(A 는 닫혔다)
    exch.history = [
        named(a, "close", -closed_by_us),
        named(a, "entry", a_contracts),
    ]
    return run, exch, a, b


def cover(run: _Runner) -> str:
    return asyncio.run(run.cover_uncovered())


# ── 결정 1 — 덮이지 않은 계약에 원장 계획 손절 ─────────────────────────────────────


class TestLeftoverIsCoveredAtThePlan:
    def test_sui_leftover_gets_the_closed_shares_planned_stop(self) -> None:
        run, exch, a, b = sui_case()
        log = ready(run)
        assert cover(run) == "placed"
        assert exch.stops[cover_key(a)][:2] == (Decimal("95.0"), 2), "원장 계획 · 남은 2 계약"
        assert exch.longs[cover_key(a)] is True
        assert exch.stops[key(b)][:2] == (Decimal("90.0"), 3), "열린 몫 손절은 그대로"
        got = log.payload("live_uncovered_stop_placed")
        assert got["trade_id"] == a.trade_id and got["contracts"] == 2
        assert exch.closes == [], "손절을 걸 뿐 — 손익을 확정하지 않는다"

    def test_a_second_call_does_not_place_again(self) -> None:
        run, exch, _a, _b = sui_case()
        ready(run)
        assert cover(run) == "placed"
        placed = exch.placed
        assert cover(run) == "covered"
        assert exch.placed == placed

    def test_the_open_share_guard_does_not_withdraw_the_cover(self) -> None:
        run, exch, a, _b = sui_case()
        ready(run)
        cover(run)
        asyncio.run(run._guard_stop())
        assert cover_key(a) in exch.stops, "몫 손절 지킴이는 다른 키(덮기)를 안 건드린다"

    def test_only_what_the_plan_left_unclosed_is_covered(self) -> None:
        """거래소에 남은 것이 이름 있는 체결이 못 닫은 것보다 많으면 못 닫은 만큼만."""
        run, exch, a, _b = sui_case(leftover=3, closed_by_us=3)  # A 4 중 3 닫음 → 1 만 A 의 것
        ready(run)
        assert cover(run) == "placed"
        assert exch.stops[cover_key(a)][1] == 1

    def test_a_short_leftover_is_covered_above(self) -> None:
        led = Ledger()
        a = record("aaaaaaaa1111", contracts=4, stop="105.03", direction=Direction.SHORT)
        led.add(a)
        exch = CoverExchange(size=-2)
        exch.history = [named(a, "close", 2), named(a, "entry", -4)]
        run = _Runner(exch, led)
        ready(run)
        assert cover(run) == "placed"
        trigger, size, _sid = exch.stops[cover_key(a)]
        assert exch.longs[cover_key(a)] is False, "숏을 덮는 손절"
        assert size == 2
        assert trigger == Decimal("105.1"), "눈금은 느슨한 쪽(숏은 위)으로만 — 값은 원장 105.03"


class TestNoBasisNoStop:
    @pytest.mark.parametrize("actor", [Actor.HUMAN, Actor.ADOPTED, Actor.AI])
    def test_records_not_made_by_the_session_are_no_basis(self, actor: Actor) -> None:
        run, exch, a, _b = sui_case()
        run._session.ledger.replace(record(a.trade_id, contracts=4, stop="95", actor=actor))
        log = ready(run)
        assert cover(run) == "no_basis"
        assert cover_key(a) not in exch.stops
        assert "live_uncovered_stop_no_basis" in log.events()

    def test_a_human_position_without_any_record_is_left_alone(self) -> None:
        led = Ledger()
        exch = CoverExchange(size=7)
        run = _Runner(exch, led)
        log = ready(run)
        assert cover(run) == "no_basis"
        assert exch.placed == 0 and exch.closes == []
        assert log.payload("live_uncovered_stop_no_basis")["reason"]

    def test_a_record_fully_closed_by_name_is_not_the_owner(self) -> None:
        run, exch, a, _b = sui_case(closed_by_us=4)
        log = ready(run)
        assert cover(run) == "no_basis"
        assert cover_key(a) not in exch.stops
        assert "live_uncovered_stop_no_basis" in log.events()

    def test_history_that_does_not_reach_the_entry_is_not_counted(self) -> None:
        run, exch, a, _b = sui_case()
        exch.history = [named(a, "close", -2)]  # 진입 줄이 목록 밖으로 밀려났다
        ready(run)
        assert cover(run) == "no_basis", "이름 있는 체결을 다 볼 수 없으면 근거가 아니다"
        assert cover_key(a) not in exch.stops

    def test_two_candidates_are_not_split(self) -> None:
        run, exch, _a, _b = sui_case()
        c = record("cccccccc3333", contracts=4, stop="93")
        run._session.ledger.add(c)
        exch.history += [named(c, "close", -2), named(c, "entry", 4)]
        ready(run)
        assert cover(run) == "no_basis"
        assert exch.placed == 1, "B 몫 손절 하나뿐 — 덮기는 안 걸었다"

    def test_a_record_closed_too_long_ago_is_no_basis(self) -> None:
        run, exch, a, _b = sui_case()
        old = record(
            a.trade_id, contracts=4, stop="95", closed_at=CURSOR - lr.ADOPT_STOP_LOOKBACK * 2
        )
        run._session.ledger.replace(old)
        ready(run)
        assert cover(run) == "no_basis"
        assert cover_key(a) not in exch.stops

    def test_an_open_shares_missing_stop_is_left_to_the_guard(self) -> None:
        """열린 몫의 계약은 그 몫 손절 지킴이가 건다 — 덮기는 원장 밖 계약만."""
        run, exch, _a, b = sui_case(leftover=0)
        exch.stops.pop(key(b))
        ready(run)
        assert cover(run) == "no_basis"
        assert exch.placed == 1

    def test_whole_position_mode_is_left_to_the_guard_and_adoption(self) -> None:
        run, exch, a, _b = sui_case()
        book = SimpleNamespace(share_same_side=False)
        run._session.playbooks = (book,)
        ready(run)
        assert cover(run) == "no_basis"
        assert cover_key(a) not in exch.stops


class TestRacesAndModes:
    def test_a_position_closed_before_placing_is_not_covered(self) -> None:
        run, exch, a, _b = sui_case()

        def flatten(reads: int) -> None:
            if reads == 2:
                exch.size = 0

        exch.on_read = flatten
        ready(run)
        assert cover(run) == "flat"
        assert cover_key(a) not in exch.stops

    def test_a_leftover_closed_before_placing_is_not_covered(self) -> None:
        run, exch, a, _b = sui_case()

        def close_leftover(reads: int) -> None:
            if reads == 2:
                exch.size = 3

        exch.on_read = close_leftover
        ready(run)
        assert cover(run) == "covered"
        assert cover_key(a) not in exch.stops

    def test_a_running_step_is_not_raced(self) -> None:
        run, exch, _a, _b = sui_case()
        ready(run)

        async def held() -> str:
            async with run._stepping:
                return await run.cover_uncovered()

        assert asyncio.run(held()) == "busy"
        assert exch.reads == 0

    @pytest.mark.parametrize("flag", ["shadow", "observe_only"])
    def test_shadow_and_observe_only_never_touch_the_exchange(self, flag: str) -> None:
        run, exch, _a, _b = sui_case()
        ready(run)
        setattr(run, flag, True)
        reads, placed = exch.reads, exch.placed
        assert cover(run) == "skipped"
        assert exch.reads == reads and exch.placed == placed

    def test_a_just_placed_cover_is_not_topped_up_within_the_grace(self) -> None:
        """거래소 목록이 방금 건 덮기를 아직 못 보여 줘도 같은 근거에 또 걸지 않는다."""
        run, exch, a, _b = sui_case()
        ready(run)
        assert cover(run) == "placed"
        hidden = exch.stops.pop(cover_key(a))  # 목록 반영이 늦다
        assert cover(run) == "busy"
        assert exch.placed == 2  # B 몫 · 덮기 하나
        exch.stops[cover_key(a)] = hidden


class TestBlownPlanClosesOnlyTheUncovered:
    def test_a_passed_stop_is_closed_at_market_like_the_last_resort(self) -> None:
        run, exch, a, b = sui_case()
        exch.reject.add(cover_key(a))
        log = ready(run)
        assert cover(run) == "closed"
        assert exch.closes == [Decimal(2)], "덮이지 않은 2 계약만 — B 몫은 그대로"
        sent = exch.orders[0]
        assert sent.order_kind is OrderKind.CLOSE
        assert sent.idempotency_key == order_key(a.trade_id, "close", lr.UNCOVERED_STOP_LEG, RUN)
        assert key(b) in exch.stops
        events = log.events()
        assert "live_uncovered_stop_failed" not in events, "다 닫았다 — ⛔ 로 세지 않는다"
        assert "live_runner_panic_close" not in events, "몫 손절 지킴이의 ⛔ 사건과 섞지 않는다"
        assert events.index("live_uncovered_stop_blown") < events.index(
            "live_uncovered_stop_closed"
        )
        assert a.trade_id in run._cover_sent_map(), "다 닫았을 때만 보낸 시각을 적는다"

    def test_other_rejections_are_failures_not_market_closes(self) -> None:
        run, exch, _a, _b = sui_case()

        async def boom(*_a: Any, **_k: Any) -> str | None:
            raise RuntimeError("rate limited")

        exch.stops_for = boom  # type: ignore[method-assign]
        log = ready(run)
        assert cover(run) == "failed"
        assert exch.closes == []
        assert "live_uncovered_stop_failed" in log.events()

    def test_with_the_switch_off_a_passed_stop_is_left_to_a_person(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """사용자 12-07 확정(켜 둠 — 기존 최후 수단과 같은 정책) · 끄면 시장가 대신 근거 없음."""
        monkeypatch.setattr(lr, "UNCOVERED_BLOWN_CLOSE", False)
        run, exch, a, b = sui_case()
        exch.reject.add(cover_key(a))
        log = ready(run)
        assert cover(run) == "no_basis"
        assert exch.closes == [] and exch.orders == []
        assert "이미 지났다" in log.payload("live_uncovered_stop_no_basis")["reason"]
        assert "live_runner_panic_close" not in log.events()
        assert key(b) in exch.stops


class TestTidy:
    def test_a_cover_whose_leftover_vanished_is_withdrawn_after_the_grace(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        clock = [1000.0]
        monkeypatch.setattr(lr.time, "monotonic", lambda: clock[0])
        run, exch, a, b = sui_case()
        log = ready(run)
        assert cover(run) == "placed"
        exch.size = 3  # 사람이 남은 2 계약을 닫았다 — 덮기가 남으면 B 몫 계약을 닫는다
        asyncio.run(run._tidy_covers())
        assert cover_key(a) in exch.stops, "한 번 본 것으로 거두지 않는다(원장 반영 지연)"
        clock[0] += lr.UNCOVERED_STOP_GRACE_S
        asyncio.run(run._tidy_covers())
        assert cover_key(a) not in exch.stops
        assert key(b) in exch.stops
        assert "live_uncovered_stop_withdrawn" in log.events()
        assert "live_uncovered_stop_resized" not in log.events(), "원장 밖 계약 0 — 거둔다"

    def test_a_partly_vanished_leftover_is_resized_with_no_naked_window(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """남은 2 계약 가운데 1 만 사라졌다 — 통째로 거두면 남은 1 이 다음 유예 동안 무방비다."""
        clock = [1000.0]
        monkeypatch.setattr(lr.time, "monotonic", lambda: clock[0])
        run, exch, a, b = sui_case()
        log = ready(run)
        assert cover(run) == "placed"
        exch.size = 4  # B 3 + 남은 A 1

        def guarded() -> int:
            return covered(asyncio.run(exch.open_stops(run.instrument)), exch.size)

        for _ in range(3):
            asyncio.run(run._tidy_covers())
            assert cover_key(a) in exch.stops, "어느 순간에도 덮기가 사라지지 않는다"
            assert guarded() >= exch.size
            clock[0] += lr.UNCOVERED_STOP_GRACE_S / 2
        assert exch.stops[cover_key(a)][:2] == (Decimal("95.0"), 1), "같은 값 · 남은 크기만"
        assert exch.calls[-1] == (cover_key(a), Decimal("95.0"), 1, True)
        assert guarded() == exch.size == 4, "넘치게도 모자라게도 덮지 않는다"
        assert key(b) in exch.stops
        assert run._cover_map()[a.trade_id][1] == 1
        events = log.events()
        assert "live_uncovered_stop_resized" in events
        assert "live_uncovered_stop_withdrawn" not in events

    def test_a_failed_resize_keeps_the_old_cover(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """갈아 끼우기가 던지면 옛 덮기를 그대로 둔다 — 무방비보다 이중이 낫다."""
        clock = [1000.0]
        monkeypatch.setattr(lr.time, "monotonic", lambda: clock[0])
        run, exch, a, _b = sui_case()
        log = ready(run)
        assert cover(run) == "placed"
        before = dict(run._cover_map())
        exch.size = 4

        async def boom(*_a: Any, **_k: Any) -> str | None:
            raise RuntimeError("rate limited")

        exch.stops_for = boom  # type: ignore[method-assign]
        asyncio.run(run._tidy_covers())
        clock[0] += lr.UNCOVERED_STOP_GRACE_S
        asyncio.run(run._tidy_covers())
        assert exch.stops[cover_key(a)][:2] == (Decimal("95.0"), 2), "옛 덮기 그대로"
        assert run._cover_map() == before
        events = log.events()
        assert "live_uncovered_stop_resize_failed" in events
        assert "live_uncovered_stop_withdrawn" not in events
        assert exch.cancelled_stops == []

    def test_a_cover_still_needed_stays(self, monkeypatch: pytest.MonkeyPatch) -> None:
        clock = [1000.0]
        monkeypatch.setattr(lr.time, "monotonic", lambda: clock[0])
        run, exch, a, _b = sui_case()
        ready(run)
        cover(run)
        clock[0] += lr.UNCOVERED_STOP_GRACE_S * 3
        asyncio.run(run._tidy_covers())
        assert cover_key(a) in exch.stops


def test_property_cover_never_invents_never_doubles_never_hits_a_closed_position(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """속성(씨앗 고정 · 600 경우): 열린 몫 · 닫힌 기록 · 이름 있는 체결 · 조회 순서를 섞는다.

    - 덮기 손절 값은 원장의 닫힌 기록 `planned_stop`(눈금 맞춤)뿐이다.
    - 두 번 불러도 두 번째는 새로 걸지 않는다.
    - 걸기 바로 앞에 다시 읽은 포지션이 0 이면 아무것도 안 건다.
    - 손절 합은 거래소 크기를 넘지 않는다(남의 몫을 닫는 과잉 덮기 없음).
    - 근거가 하나로 분명하고 조회가 안 바뀌면 부른 뒤 손절이 크기를 덮는다.
    - 🔴 독립 검토 발견 2 — 유예 뒤 틈이 커지면(남의 조건부가 빠짐 · 열린 몫 손절이 빠짐) 덮기를
      **키우는** 길을 지나도, 덮기 합은 원장 밖 계약 · 근거 기록이 못 닫은 계약을 안 넘는다.
    """
    clock = [1000.0]
    monkeypatch.setattr(lr.time, "monotonic", lambda: clock[0])
    rng = random.Random(1207)
    hits = {"placed": 0, "moved_flat": 0, "clear": 0, "grew": 0}
    for case in range(600):
        led = Ledger()
        opens = [
            record(f"o{i:07d}open", contracts=rng.randint(1, 9), stop="90", outcome=Outcome.OPEN)
            for i in range(rng.randint(0, 2))
        ]
        for item in opens:
            led.add(item)
        closed_n = rng.choice([0, 1, 1, 1, 2])
        shut: list[TradeRecord] = []
        rows: list[dict[str, str]] = []
        for i in range(closed_n):
            whole = rng.randint(1, 9)
            item = record(
                f"c{i:07d}shut",
                contracts=whole,
                stop=rng.choice(["95", "94.37", "96.01"]),
                actor=rng.choice([Actor.SYSTEM, Actor.SYSTEM, Actor.HUMAN]),
            )
            shut.append(item)
            led.add(item)
            gone = rng.randint(0, whole)
            if gone:
                rows.append(named(item, "close", -gone))
            if rng.random() < 0.8:
                rows.append(named(item, "entry", whole))
        owed = sum(item.contracts for item in opens)
        leftover = rng.randint(0, 6)
        exch = CoverExchange(size=owed + leftover)
        exch.history = rows
        run = _Runner(exch, led)
        asyncio.run(run._guard_stop())
        if opens and rng.random() < 0.3:
            exch.stops.pop(key(opens[0]), None)  # 열린 몫 손절이 빠진 꼴도 섞는다
        if leftover and rng.random() < 0.3:
            # 남은 계약 일부를 남의 조건부(사람)가 덮고 있다 — 첫 덮기가 상한보다 작게 걸린다.
            part = rng.randint(1, leftover)
            exch.foreign = [
                {"id": "f1", "text": "manual", "size": str(-part), "trigger_price": "93"}
            ]
        moved = rng.choice([None, None, 0, owed, owed + leftover + 1])

        def shift(reads: int, to: int | None = moved, box: CoverExchange = exch) -> None:
            if reads == 2 and to is not None:
                box.size = to

        exch.on_read = shift
        ready(run)
        tag = f"#{case} 열림={owed} 남음={leftover} 닫힘={closed_n} 바뀜={moved}"
        before = exch.placed
        result = cover(run)
        legal = {
            lr._on_tick(item.planned_stop, Decimal("0.1"), long=True)
            for item in shut
            if item.actor is Actor.SYSTEM
        }
        covers = [
            (name, px, size) for name, (px, size, _sid) in exch.stops.items() if name.endswith(":9")
        ]
        for name, px, _size in covers:
            assert px in legal, f"{tag} 원장에 없는 값 {px} ({name})"
        assert len(covers) <= 1, f"{tag} 덮기가 둘"
        if moved == 0:
            assert exch.placed == before, f"{tag} 닫힌 포지션에 걸었다"
            hits["moved_flat"] += int(leftover > 0 and closed_n > 0)
        hits["placed"] += int(result == "placed")
        rows_now = asyncio.run(exch.open_stops(cast("Any", None)))
        held_now = exch.size
        assert covered(rows_now, held_now) <= max(abs(held_now), 0) or not covers, (
            f"{tag} 손절 합이 크기를 넘는다"
        )
        again = exch.placed
        exch.on_read = None
        cover(run)
        assert exch.placed == again, f"{tag} 두 번째 부름에 또 걸었다"
        system_left = [
            item
            for item in shut
            if item.actor is Actor.SYSTEM
            and any(r["text"] == named(item, "entry", 1)["text"] for r in rows)
        ]
        clear = (
            moved is None
            and leftover > 0
            and not exch.foreign
            and len(system_left) == 1
            and len([s for s in shut if s.actor is Actor.SYSTEM]) == 1
            and all(key(item) in exch.stops for item in opens)
        )
        if clear:
            only = system_left[0]
            gone = sum(
                -int(r["size"]) for r in rows if r["text"] == named(only, "close", -1)["text"]
            )
            if only.contracts - gone >= leftover:
                hits["clear"] += 1
                assert result == "placed", f"{tag} 근거가 분명한데 안 걸었다({result})"
                assert covered(rows_now, held_now) >= abs(held_now), f"{tag} 크기를 못 덮는다"
        # ── 유예 뒤 틈이 커진다 — 덮기를 키우는 길(발견 2) ──
        first = sum(size for _name, _px, size in covers)
        clock[0] += lr.UNCOVERED_STOP_GRACE_S + 1
        if exch.foreign and rng.random() < 0.7:
            exch.foreign = []
        if opens and rng.random() < 0.3:
            exch.stops.pop(key(rng.choice(opens)), None)
        cover(run)
        outside = exch.size - owed  # 원장 밖 계약(열린 몫 합 밖)
        for name, (_px, size, _sid) in exch.stops.items():
            if not name.endswith(":9"):
                continue
            basis = next(item for item in shut if cover_key(item) == name)
            gone = sum(
                -int(r["size"]) for r in rows if r["text"] == named(basis, "close", -1)["text"]
            )
            assert size <= basis.contracts - gone, f"{tag} 근거가 못 닫은 계약보다 크게 덮었다"
            assert size <= outside, f"{tag} 원장 밖 계약({outside})보다 크게 덮었다({size})"
            hits["grew"] += int(size > first > 0)
    # 속성이 빈 말이 되지 않게 — 갈래마다 충분히 지나갔다.
    assert hits["placed"] >= 30 and hits["clear"] >= 20 and hits["moved_flat"] >= 10, hits
    assert hits["grew"] >= 10, hits


# ── 결정 1 — 계좌 대조가 유예를 재고 판에게 맡긴다 ────────────────────────────────


def _naked(symbol: str = "SUI_USDT") -> Finding:
    return Finding(code=NAKED, market="GATE", symbol=symbol, level="error", detail="", orders=())


class TestReconcileAsksAfterTheGrace:
    def test_the_grace_is_time_not_count(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(api_wf, "_UNCOVERED_SINCE", {})
        found = [_naked()]
        assert api_wf._uncovered_due(found, now=1000.0) == []
        assert api_wf._uncovered_due(found, now=1000.0 + api_wf.RECONCILE_S) == []
        due = api_wf._uncovered_due(found, now=1000.0 + api_wf.UNCOVERED_STOP_GRACE_S)
        assert [item.symbol for item in due] == ["SUI_USDT"]

    def test_a_covered_cell_starts_over(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(api_wf, "_UNCOVERED_SINCE", {})
        api_wf._uncovered_due([_naked()], now=1000.0)
        api_wf._uncovered_due([], now=1100.0)
        assert api_wf._uncovered_due([_naked()], now=1000.0 + api_wf.UNCOVERED_STOP_GRACE_S) == []

    def test_reconcile_once_asks_the_symbols_runner(self, monkeypatch: pytest.MonkeyPatch) -> None:
        asked: list[str] = []

        async def cover_uncovered() -> str:
            asked.append("SUI_USDT")
            return "placed"

        board = SimpleNamespace(
            instrument=SimpleNamespace(market=SimpleNamespace(value="GATE"), symbol="SUI_USDT"),
            stepping=False,
            session=SimpleNamespace(positions=[object()], waiting_trade=None, reconciled=True),
            cover_uncovered=cover_uncovered,
        )

        async def facts(market: str) -> Any:
            del market
            return (
                {"history": []},
                {"SUI_USDT"},
                {"SUI_USDT": {"size": "5"}},
                {"SUI_USDT": [{"id": "s1", "trigger_price": "90", "size": "-3"}]},
            )

        clock = [5000.0]
        _wire_reconcile(monkeypatch, facts, {"h": board})
        monkeypatch.setattr(api_wf.time, "monotonic", lambda: clock[0])
        monkeypatch.setattr(api_wf, "shadow_flag", lambda: False)
        asyncio.run(api_wf.reconcile_once())
        clock[0] += api_wf.RECONCILE_S
        asyncio.run(api_wf.reconcile_once())
        assert asked == [], "유예 안에서는 판에게 안 맡긴다"
        clock[0] += api_wf.RECONCILE_S
        asyncio.run(api_wf.reconcile_once())
        assert asked == ["SUI_USDT"]

    def test_shadow_mode_never_asks(self, monkeypatch: pytest.MonkeyPatch) -> None:
        asked: list[str] = []

        async def cover_uncovered() -> str:
            asked.append("x")
            return "placed"

        board = SimpleNamespace(
            instrument=SimpleNamespace(market=SimpleNamespace(value="GATE"), symbol="SUI_USDT"),
            cover_uncovered=cover_uncovered,
        )
        log = _Log()
        monkeypatch.setattr(api_wf, "LIVE_RUNNERS", {"h": board})
        monkeypatch.setattr(api_wf, "shadow_flag", lambda: True)
        monkeypatch.setattr(api_wf, "_logger", log)
        asyncio.run(api_wf._cover_uncovered([_naked()]))
        assert asked == []
        assert "live_uncovered_stop_skipped" in log.events()

    def test_a_symbol_no_runner_owns_is_no_basis(self, monkeypatch: pytest.MonkeyPatch) -> None:
        log = _Log()

        def no_engines(market: str) -> dict[str, object]:
            del market
            return {}

        monkeypatch.setattr(api_wf, "LIVE_RUNNERS", {})
        monkeypatch.setattr(api_wf, "shadow_flag", lambda: False)
        monkeypatch.setattr(api_wf.leg_engines, "running_on", no_engines)
        monkeypatch.setattr(api_wf, "_logger", log)
        asyncio.run(api_wf._cover_uncovered([_naked()]))
        assert log.payload("live_uncovered_stop_no_basis")["symbol"] == "SUI_USDT"


def _nothing(at: datetime) -> None:
    del at


def _wire_reconcile(monkeypatch: pytest.MonkeyPatch, facts: Any, boards: dict[str, Any]) -> None:
    def no_engines(market: str) -> dict[str, object]:
        del market
        return {}

    clear: frozenset[str] = frozenset()
    monkeypatch.setattr(api_wf, "_venue_snapshot", facts)
    monkeypatch.setattr(api_wf, "_live_markets", lambda: ("GATE",))
    monkeypatch.setattr(api_wf, "_save_reconcile", _nothing)
    monkeypatch.setattr(api_wf, "LIVE_RUNNERS", boards)
    monkeypatch.setattr(api_wf, "SESSIONS", boards)
    monkeypatch.setattr(api_wf.leg_engines, "running_on", no_engines)
    monkeypatch.setattr(api_wf.RECON, "blocked", clear)
    monkeypatch.setattr(api_wf, "_FLIGHT_SINCE", {})
    monkeypatch.setattr(api_wf, "_NAKED_STREAK", {})
    monkeypatch.setattr(api_wf, "_UNCOVERED_SINCE", {})
    monkeypatch.setattr(api_wf, "_logger", _Log())
    forget_marks()


class TestLiveCheckLine:
    """`make live-check` 1절 한 줄 — 덮음은 ⚠️ · 못 덮음은 ⛔ · 없으면 ✅."""

    NOW = datetime(2026, 12, 7, 9, 0, tzinfo=UTC)

    def _row(self, *kinds: str) -> Any:
        from updown.orchestration.live_review.check import uncovered_stop_row

        events = [
            {
                "event_type": kind,
                "ts": (self.NOW - timedelta(hours=1)).isoformat(),
                "payload": {"symbol": "SUI_USDT"},
            }
            for kind in kinds
        ]
        events.append(
            {
                "event_type": "live_uncovered_stop_failed",
                "ts": (self.NOW - timedelta(days=2)).isoformat(),
                "payload": {},
            }
        )
        return uncovered_stop_row(events, self.NOW - timedelta(days=1))

    def test_quiet_is_ok(self) -> None:
        assert self._row().status == "ok"

    def test_a_placed_cover_is_a_warning(self) -> None:
        row = self._row("live_uncovered_stop_placed")
        assert row.status == "warn" and "SUI_USDT" in row.value

    def test_an_expired_defer_is_a_warning(self) -> None:
        assert self._row("live_share_exit_short_expired").status == "warn"

    def test_a_blown_cover_closed_at_market_is_a_warning(self) -> None:
        """지난 손절선이라 시장가로 다 닫았다 — ⚠️ · 못 닫았으면 `_failed` 가 함께 남아 ⛔."""
        row = self._row("live_uncovered_stop_blown")
        assert row.status == "warn" and "지난 손절선 시장가 1" in row.value
        assert self._row("live_uncovered_stop_blown", "live_uncovered_stop_failed").status == "bad"

    @pytest.mark.parametrize("kind", ["live_uncovered_stop_failed", "live_uncovered_stop_no_basis"])
    def test_an_uncovered_position_left_bare_is_bad(self, kind: str) -> None:
        assert self._row("live_uncovered_stop_placed", kind).status == "bad"

    def test_the_row_is_in_section_one(self) -> None:
        from updown.orchestration.live_review.check import Health, now_rows
        from updown.orchestration.live_review.snapshot import Snapshot as ReviewSnapshot

        snap = ReviewSnapshot(Path(), self.NOW, [], [], [], {}, [], {})
        items = [row.item for row in now_rows(snap, Health(), [], [], self.NOW)]
        assert "덮이지 않은 계약 손절(24시간)" in items


# ── 결정 2 — 적게 보이는 몫 청산은 이름 있는 증거 없이 닫지 않는다 ─────────────────


def b_fired_then_a_exits() -> tuple[_Runner, ShareExchange, TradeRecord, TradeRecord, _Log]:
    """T1199 꼴 — B 몫 손절이 거래소에서 방금 발동했는데 원장은 아직 B 를 든다. 그때 A 가 나간다."""
    run, exch, a, b = two_shares()
    asyncio.run(run._guard_stop())
    exch.fire(key(b), 3, "89.9")  # 거래소 2(A) · 원장 A 2 + B 3
    log = _Log()
    run._log = cast("Any", log)
    run._session.ledger.replace(closed(a))
    return run, exch, a, b, log


def exit_once(run: _Runner, a: TradeRecord) -> bool:
    return asyncio.run(run._apply_exit_share(a))


class TestShortReadDefersTheShareExit:
    def test_no_evidence_keeps_my_stop_and_defers(self) -> None:
        run, exch, a, _b, log = b_fired_then_a_exits()
        assert exit_once(run, a) is False
        assert exch.closes == []
        assert key(a) in exch.stops, "🔴 내 몫 손절을 거두면 내 2 계약이 무방비가 된다(SUI 꼴)"
        assert a.trade_id in run._exit_due_map(), "곧 다시 닫는다"
        assert "live_share_exit_short_deferred" in log.events()

    def test_it_closes_once_the_ledger_catches_up(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """점검이 B 를 원장에서 닫으면(미룬 A 의 계약을 셈에 넣어) 다음 다시 닫기가 A 를 닫는다."""
        clock = [1000.0]
        monkeypatch.setattr(lr.time, "monotonic", lambda: clock[0])
        run, exch, a, b, _log = b_fired_then_a_exits()
        run._stepping = asyncio.Lock()
        exit_once(run, a)
        assert asyncio.run(run.reconcile()) is True, "미룬 A 몫(손절 살아 있음)도 거래소에 있다"
        assert next(r for r in run._session.ledger.records if r.trade_id == b.trade_id).outcome is (
            Outcome.STOP_LOSS
        )
        clock[0] += lr.SHARE_STALE_RETRY_S
        asyncio.run(run._retry_stale_share_exits())
        assert exch.closes == [Decimal(2)] and exch.size == 0
        assert key(a) not in exch.stops
        assert a.trade_id not in run._exit_due_map()

    def test_after_the_cap_it_takes_the_old_path_loudly(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        clock = [1000.0]
        monkeypatch.setattr(lr.time, "monotonic", lambda: clock[0])
        run, _exch, a, _b, log = b_fired_then_a_exits()
        assert exit_once(run, a) is False
        clock[0] += lr.SHARE_SHORT_DEFER_S
        exit_once(run, a)
        assert "live_share_exit_short_expired" in log.events()
        assert a.trade_id not in run._exit_short_map(), "미룸 흔적을 지운다"

    def test_named_partial_target_fill_needs_no_wait(self) -> None:
        """내 목표 지정가가 1 계약 체결(원장 반익 0) — 내 몫이 준 이름 있는 증거다."""
        run, exch, a, _b = two_shares()
        asyncio.run(run._guard_stop())
        exch.size = 4
        exch.history = [named(a, "take_profit", -1)]
        log = _Log()
        run._log = cast("Any", log)
        run._session.ledger.replace(closed(a))
        assert exit_once(run, a) is True
        assert exch.closes == [Decimal(1)]
        assert "live_share_exit_short_deferred" not in log.events()

    def test_my_stop_fired_is_still_the_gone_path(self) -> None:
        run, exch, a, b = two_shares()
        asyncio.run(run._guard_stop())
        exch.fire(key(a), 2, "95")
        run._session.ledger.replace(closed(a))
        assert exit_once(run, a) is True
        assert exch.closes == []
        assert key(b) in exch.stops


def test_property_short_read_never_strips_my_stop_without_evidence(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """속성(씨앗 고정 · 400 경우): 거래소 크기 · 내 몫 증거 · 지난 시간을 섞는다.

    - 증거 없이 적게 보이면(0 < 거래소 < 원장 합) 미룸 상한 안에서는 닫지도 손절을 거두지도 않는다.
    - 어느 때든 닫는 계약은 `거래소 - 다른 몫` 을 넘지 않는다(남의 몫을 안 판다).
    - 미룸은 상한을 넘겨 이어지지 않는다.
    """
    rng = random.Random(1225)
    deferred = 0
    clock = [1000.0]
    monkeypatch.setattr(lr.time, "monotonic", lambda: clock[0])
    for case in range(400):
        clock[0] = 1000.0
        run, exch, a, _b = two_shares(a_contracts=rng.randint(1, 6))
        asyncio.run(run._guard_stop())
        mine = a.contracts
        exch.size = rng.randint(1, mine + 3 - 1)
        evidence = rng.random() < 0.3
        if evidence:
            exch.history = [named(a, "take_profit", -1)]
        run._session.ledger.replace(closed(a))
        run._log = cast("Any", _Log())
        tag = f"#{case} 내몫={mine} 거래소={exch.size} 증거={evidence}"
        start = clock[0]
        done = False
        for _step in range(rng.randint(1, 20)):
            held_before = exch.size
            done = exit_once(run, a)
            closed_now = sum(int(q) for q in exch.closes)
            assert closed_now <= max(0, held_before - 3), f"{tag} 남의 몫을 팔았다"
            waited = clock[0] - start
            if not evidence and waited < lr.SHARE_SHORT_DEFER_S:
                assert not done and closed_now == 0, f"{tag} 증거 없이 {waited}s 만에 닫았다"
                assert key(a) in exch.stops, f"{tag} 미루는 동안 내 손절을 거뒀다"
                deferred += 1
            if done:
                break
            assert waited < lr.SHARE_SHORT_DEFER_S, f"{tag} 상한을 넘겨 또 미뤘다"
            clock[0] += rng.choice([1.0, lr.SHARE_STALE_RETRY_S, 30.0])
        if evidence:
            assert done, f"{tag} 이름 있는 증거가 있는데 미뤘다"
    assert deferred >= 200, deferred
