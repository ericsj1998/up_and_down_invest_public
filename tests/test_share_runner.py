"""러너 몫 모드 · 손절 보호 (T320 P3 첫 묶음) — 한 포지션을 같은 방향 다리 둘이 나눠 쓴다.

지키는 것:

- 몫마다 **자기 크기 · 자기 키**의 조건부 손절이 걸린다 · 다시 점검해도 그대로 둔다.
- 한 몫을 던질 때(패닉) **그 몫의 익절 · 손절만** 거두고 그 몫 크기만 reduce-only 로 닫는다
  — 다른 몫은 지켜진다.
- 연속 실패는 몫마다 센다 — 멀쩡한 몫의 성공이 다른 몫의 실패를 지우지 않는다.
- 계약 수를 모르는 몫은 추정해 걸거나 던지지 않는다(새 진입만 막힌다).
- 몫 모드가 아니면 러너는 예전 길 그대로다(`tests/test_scenario_exchange_walk.py` 등).
"""

from __future__ import annotations

import asyncio
from dataclasses import replace as dc_replace
from datetime import UTC, datetime
from decimal import Decimal
from types import SimpleNamespace
from typing import Any, cast

from updown.analysis.playbook.select import load_playbooks
from updown.common.domain.instrument import AssetType, Currency, Instrument, Market
from updown.common.domain.order import OrderKind, OrderStatus
from updown.marketdata.gate.trade_client import gate_text
from updown.orchestration.walkforward.ledger import (
    Actor,
    Direction,
    Ledger,
    Outcome,
    TradeRecord,
)
from updown.orchestration.walkforward.live_runner import (
    STOP_GUARD_LIMIT,
    LiveRunner,
    share_mode_faults,
)
from updown.orchestration.walkforward.order_mapping import order_key, order_root

BTC = Instrument(Market.GATE, "BTC_USDT", "비트코인 무기한", AssetType.COIN, Currency.USD)
RUN = "abcdef"


def _hush(*args: Any, **kwargs: Any) -> None:
    del args, kwargs


class ShareExchange:
    """몫 손절을 아는 가짜 거래소 — 조건부는 text(키)로 여럿 · 청산은 크기만큼 줄인다."""

    def __init__(self, size: int) -> None:
        self.size = size
        self.stops: dict[str, tuple[Decimal, int, str]] = {}
        self.placed = 0
        self.cancelled_stops: list[str] = []
        self.open: list[dict[str, str]] = []
        self.cancelled: list[str] = []
        self.closes: list[Decimal] = []
        self.adds: list[int] = []
        self.reject: set[str] = set()
        self.stuck: dict[str, str] = {}
        self.unreadable = False
        self.refuse = False
        self.history: list[dict[str, str]] = []
        self.fill = Decimal(120)  # submit_order 응답 평단(T606 시험이 바꾼다)

    async def stops_for(
        self,
        instrument: Instrument,
        trigger: Decimal,
        *,
        long: bool,
        size: int | None = None,
        key: str | None = None,
    ) -> str | None:
        del instrument, long
        assert size is not None and key is not None, "몫 모드는 크기 · 키를 준다"
        if key in self.reject:
            raise RuntimeError("TRIGGER_PRICE_LESS_LAST: price deviated")
        now = self.stops.get(key)
        if now is not None and now[0] == trigger and now[1] == size:
            return None
        self.placed += 1
        sid = f"stop-{self.placed}"
        self.stops[key] = (trigger, size, sid)
        return sid

    async def cancel_stop(self, stop_id: str) -> None:
        self.cancelled_stops.append(stop_id)
        self.stops = {k: v for k, v in self.stops.items() if v[2] != stop_id}

    async def open_orders(self, instrument: Instrument) -> list[dict[str, str]]:
        del instrument
        return list(self.open)

    async def cancel_order(self, order_id: str) -> None:
        self.cancelled.append(order_id)
        self.open = [row for row in self.open if row["id"] != order_id]

    async def open_stops(self, instrument: Instrument) -> list[dict[str, str]]:
        del instrument
        return [
            {"id": sid, "text": "t-" + key.replace(":", "-"), "size": str(-size)}
            for key, (_px, size, sid) in self.stops.items()
            if sid not in self.stuck
        ] + [{"id": sid, "text": text, "size": "0"} for sid, text in self.stuck.items()]

    async def recent_orders(self, instrument: Instrument) -> list[dict[str, str]]:
        del instrument
        return list(self.history)

    def fire(self, key_of: str, contracts: int, price: str) -> None:
        """몫 손절 발동 — 조건부가 사라지고 그 크기만 줄고, `ao-{id}` 체결이 이력에 남는다."""
        _px, _size, sid = self.stops.pop(key_of)
        self.size -= contracts
        self.history.insert(0, {"text": f"ao-{sid}", "fill_price": price, "finish_as": "filled"})

    async def position_snapshot(self, instrument: Instrument) -> dict[str, str]:
        del instrument
        if self.unreadable:
            raise RuntimeError("position read timeout")
        return {"size": str(self.size), "leverage": "6"}

    async def submit_order(self, order: Any) -> Any:
        if self.refuse:
            raise RuntimeError("REDUCE_ONLY_FAIL")
        qty = int(order.quantity)
        if order.order_kind is OrderKind.ENTRY:
            self.adds.append(qty)
            self.size += qty
        else:
            self.closes.append(order.quantity)
            self.size -= qty
        return SimpleNamespace(
            status=OrderStatus.FILLED,
            broker_order_id="c1",
            filled_quantity=Decimal(qty),
            average_price=self.fill,
        )


class _Runner(LiveRunner):
    """손절 보호만 도는 러너 — 거래소 · 원장 · 몫 모드 세션만 붙인다."""

    def __init__(self, exch: ShareExchange, ledger: Ledger) -> None:
        self._orders = cast("Any", exch)
        book = SimpleNamespace(share_same_side=True)
        self.released: list[str | None] = []
        self._session = cast(
            "Any",
            SimpleNamespace(
                instrument=BTC,
                ledger=ledger,
                guarded=True,
                auto=True,
                playbooks=(book, book),
                release=self._release,
                # T1225 — 이어받기가 먼저 "원장이 최근 닫은 같은 포지션" 을 본다(늦은 조회 가르기).
                cursor=datetime(2026, 1, 2, tzinfo=UTC),
            ),
        )
        self._store = None
        self._share_mismatch = ""
        self._arming = asyncio.Lock()
        self.observe_only = False
        self._armed_for = ""
        self._stop_id = ""
        self._share_stop_ids: dict[str, str] = {}
        self._share_misses: dict[str, int] = {}
        self._share_tp_seen: set[str] = set()
        self._share_tp_placed: dict[str, str] = {}
        self.stop_misses = 0
        self.orders = 0
        self.failures = 0
        self.dry = None
        self.last_error = ""
        self.events: list[tuple[str, str]] = []
        self._run_key = RUN
        self._log = cast("Any", SimpleNamespace(error=_hush, info=_hush, warning=_hush))

    def _release(self, leg: str | None = None) -> None:
        self.released.append(leg)

    async def _contract_spec(self) -> dict[str, str]:  # pyright: ignore[reportIncompatibleMethodOverride]
        return {"order_price_round": "0.1", "quanto_multiplier": "1", "order_size_min": "1"}

    def _fired(self, name: str, detail: str) -> None:  # pyright: ignore[reportIncompatibleMethodOverride]
        self.events.append((name, detail))

    async def _note_order(self, *a: Any, **k: Any) -> None:  # pyright: ignore[reportIncompatibleMethodOverride]
        del a, k

    async def _spare_margin(self) -> Decimal | None:  # pyright: ignore[reportIncompatibleMethodOverride]
        return None

    async def _persist(self) -> None:  # pyright: ignore[reportIncompatibleMethodOverride]
        return None


def share(trade_id: str, *, stop: str, contracts: int, playbook: str) -> TradeRecord:
    return TradeRecord(
        trade_id=trade_id,
        playbook=playbook,
        actor=Actor.SYSTEM,
        placed_at=datetime(2026, 1, 1, tzinfo=UTC),
        entry=Decimal(100),
        planned_stop=Decimal(stop),
        planned_first=Decimal(100),
        planned_target=Decimal(100),
        direction=Direction.LONG,
        outcome=Outcome.OPEN,
        contracts=contracts,
    )


def two_shares(*, a_contracts: int = 2) -> tuple[_Runner, ShareExchange, TradeRecord, TradeRecord]:
    led = Ledger()
    a = share("aaaaaaaa1111", stop="95", contracts=a_contracts, playbook="breakout@0.1.0")
    b = share("bbbbbbbb2222", stop="90", contracts=3, playbook="channel@0.1.0")
    led.add(a)
    led.add(b)
    exch = ShareExchange(size=a_contracts + 3)
    return _Runner(exch, led), exch, a, b


def key(record: TradeRecord) -> str:
    return order_key(record.trade_id, "stop_loss", 0, RUN)


class TestEachShareIsGuarded:
    def test_each_share_gets_its_own_sized_stop(self) -> None:
        run, exch, a, b = two_shares()
        asyncio.run(run._guard_stop())  # pyright: ignore[reportPrivateUsage]
        assert exch.stops[key(a)][:2] == (Decimal("95.0"), 2)
        assert exch.stops[key(b)][:2] == (Decimal("90.0"), 3)
        assert run._session.guarded is True  # pyright: ignore[reportPrivateUsage]

    def test_guarding_again_leaves_both_alone(self) -> None:
        run, exch, _a, _b = two_shares()
        asyncio.run(run._guard_stop())  # pyright: ignore[reportPrivateUsage]
        placed = exch.placed
        asyncio.run(run._guard_stop())  # pyright: ignore[reportPrivateUsage]
        assert exch.placed == placed and exch.cancelled_stops == []


class TestPanicClosesOnlyTheShare:
    def test_panic_withdraws_only_that_shares_orders(self) -> None:
        run, exch, a, b = two_shares()
        asyncio.run(run._guard_stop())  # pyright: ignore[reportPrivateUsage]
        a_root = order_root(a.trade_id, RUN)
        b_root = order_root(b.trade_id, RUN)
        exch.open = [
            {"id": "tp-a", "text": gate_text(f"{a_root}:tp:1")},
            {"id": "tp-b", "text": gate_text(f"{b_root}:tp:1")},
        ]
        asyncio.run(run._panic_close(a, "시험"))  # pyright: ignore[reportPrivateUsage]
        assert exch.cancelled == ["tp-a"], "🔴 다른 몫의 익절을 거두면 그 몫이 계획을 잃는다"
        assert key(a) not in exch.stops and key(b) in exch.stops
        assert exch.closes == [Decimal(2)] and exch.size == 3

    def test_a_blown_share_stop_closes_only_that_share(self) -> None:
        """손절선을 이미 지난 몫(발동가 거절 두 번)만 던진다 — 멀쩡한 몫은 지켜진다."""
        run, exch, a, b = two_shares()
        exch.reject.add(key(a))
        asyncio.run(run._guard_stop())  # pyright: ignore[reportPrivateUsage]
        assert exch.closes == [Decimal(2)]
        assert key(b) in exch.stops


class TestMissesArePerShare:
    def test_a_healthy_share_does_not_reset_the_others_misses(self) -> None:
        """🔴 B 가 매번 걸려도 A 의 연속 실패는 쌓여 문턱에서 A 만 던진다."""
        run, exch, a, b = two_shares()
        failing = exch.stops_for

        async def flaky(instrument: Instrument, trigger: Decimal, **kw: Any) -> str | None:
            if kw.get("key") == key(a):
                raise RuntimeError("rate limited")
            return await failing(instrument, trigger, **kw)

        exch.stops_for = flaky  # type: ignore[method-assign]
        for _ in range(STOP_GUARD_LIMIT - 1):
            asyncio.run(run._guard_stop())  # pyright: ignore[reportPrivateUsage]
            assert run._session.guarded is False  # pyright: ignore[reportPrivateUsage]
        assert run.stop_misses == STOP_GUARD_LIMIT - 1 and exch.closes == []
        asyncio.run(run._guard_stop())  # pyright: ignore[reportPrivateUsage]
        assert exch.closes == [Decimal(2)], "A 만 던진다"
        assert key(b) in exch.stops


class TestUnknownSizeIsNotGuessed:
    def test_share_without_contracts_is_not_armed_or_thrown(self) -> None:
        run, exch, a, b = two_shares(a_contracts=0)
        asyncio.run(run._guard_stop())  # pyright: ignore[reportPrivateUsage]
        assert key(a) not in exch.stops, "크기를 모르는 몫에 전량 손절을 대신 걸지 않는다"
        assert key(b) in exch.stops, "다른 몫은 그대로 지킨다"
        assert exch.closes == []
        assert run._session.guarded is False, "무방비 몫이 있는 동안 새 진입을 막는다"  # pyright: ignore[reportPrivateUsage]


def closed(record: TradeRecord, outcome: Outcome = Outcome.SIGNAL_EXIT) -> TradeRecord:
    return record.closed(at=datetime(2026, 1, 2, tzinfo=UTC), price=Decimal(110), outcome=outcome)


def exit_a(run: _Runner, a: TradeRecord, b: TradeRecord) -> None:
    """A 가 세션발로 닫혔다(SMA20 이탈 등) — 걸음이 그것을 거래소로 옮긴다."""
    run._session.ledger.replace(closed(a))  # pyright: ignore[reportPrivateUsage]
    asyncio.run(run._apply_exit(a, shares=[a, b]))  # pyright: ignore[reportPrivateUsage]


class TestSessionExitClosesOnlyTheShare:
    def test_signal_exit_closes_that_share_and_its_stop(self) -> None:
        run, exch, a, b = two_shares()
        asyncio.run(run._guard_stop())  # pyright: ignore[reportPrivateUsage]
        run._share_stop_ids.clear()  # pyright: ignore[reportPrivateUsage]  # 재시작 — id 기억이 비었다
        exit_a(run, a, b)
        assert exch.closes == [Decimal(2)] and exch.size == 3
        assert key(a) not in exch.stops, (
            "🔴 남은 몫 손절은 나중에 B 의 계약을 닫는다 — text 로 찾아 거둔다"
        )
        assert key(b) in exch.stops

    def test_a_share_already_gone_is_not_closed_again(self) -> None:
        """거래소가 B 몫만 들고 있다 = A 몫 손절이 먼저 나갔다 — 또 닫으면 B 를 닫는다."""
        run, exch, a, b = two_shares()
        asyncio.run(run._guard_stop())  # pyright: ignore[reportPrivateUsage]
        # T1225 결정 2 — "적게 보인다" 만으로는 내 몫이 나갔다고 안 본다(이름 있는 증거가 있어야).
        # 여기서는 A 몫 손절의 발동(`ao-` 체결 · 주인 A)이 그 증거다.
        exch.fire(key(a), 2, "95")
        exit_a(run, a, b)
        assert exch.closes == []
        assert key(a) not in exch.stops and key(b) in exch.stops

    def test_a_stuck_stop_defers_the_close(self) -> None:
        run, exch, a, b = two_shares()
        asyncio.run(run._guard_stop())  # pyright: ignore[reportPrivateUsage]
        exch.stuck = {exch.stops[key(a)][2]: "t-" + key(a).replace(":", "-")}
        exit_a(run, a, b)
        assert exch.closes == [], "못 거둔 몫 손절이 남아 있으면 닫지 않는다"
        assert run.failures == 1

    def test_an_unreadable_position_defers_the_close(self) -> None:
        run, exch, a, b = two_shares()
        asyncio.run(run._guard_stop())  # pyright: ignore[reportPrivateUsage]
        exch.unreadable = True
        exit_a(run, a, b)
        assert exch.closes == [] and key(a) in exch.stops, "몫 손절이 계속 지킨다"

    def test_a_refused_close_rearms_the_share_stop(self) -> None:
        run, exch, a, b = two_shares()
        asyncio.run(run._guard_stop())  # pyright: ignore[reportPrivateUsage]
        exch.refuse = True
        exit_a(run, a, b)
        assert exch.closes == []
        assert exch.stops[key(a)][:2] == (Decimal("95.0"), 2), "닫지도 못했으면 손절을 되돌려 건다"

    def test_a_touch_stop_is_left_to_the_exchange(self) -> None:
        run, exch, a, b = two_shares()
        asyncio.run(run._guard_stop())  # pyright: ignore[reportPrivateUsage]
        run._session.ledger.replace(closed(a, Outcome.STOP_LOSS))  # pyright: ignore[reportPrivateUsage]
        asyncio.run(run._apply_exit(a, shares=[a, b]))  # pyright: ignore[reportPrivateUsage]
        assert exch.closes == []


def with_add(b: TradeRecord) -> TradeRecord:
    return dc_replace(
        b, add_at=datetime.now(UTC), add_exposure=Decimal("0.2"), add_price=Decimal(100)
    )


def adding() -> tuple[_Runner, ShareExchange, TradeRecord, TradeRecord]:
    led = Ledger(seed_cash=Decimal(1000))
    a = share("aaaaaaaa1111", stop="95", contracts=2, playbook="breakout@0.1.0")
    b = with_add(share("bbbbbbbb2222", stop="90", contracts=3, playbook="channel@0.1.0"))
    led.add(a)
    led.add(b)
    exch = ShareExchange(size=5)
    return _Runner(exch, led), exch, a, b


def now_of(run: _Runner, record: TradeRecord) -> TradeRecord:
    return next(
        r
        for r in run._session.ledger.records  # pyright: ignore[reportPrivateUsage]
        if r.trade_id == record.trade_id
    )


class TestAddsArePerShare:
    def test_add_grows_only_that_shares_stop(self) -> None:
        run, exch, a, b = adding()
        asyncio.run(run._apply_add())  # pyright: ignore[reportPrivateUsage]
        assert exch.adds == [2] and now_of(run, b).add_contracts == 2
        asyncio.run(run._guard_stop())  # pyright: ignore[reportPrivateUsage]
        assert exch.stops[key(b)][1] == 5, "B 몫 손절 = 진입 3 + 불타기 2"
        assert exch.stops[key(a)][1] == 2

    def test_no_add_when_the_exchange_holds_less_than_the_shares(self) -> None:
        run, exch, _a, b = adding()
        exch.size = 3
        asyncio.run(run._apply_add())  # pyright: ignore[reportPrivateUsage]
        assert exch.adds == [] and now_of(run, b).add_held == "share_short"


class TestShareModeFaults:
    def test_the_live_share_legs_pass(self) -> None:
        books = {book.playbook_id: book for book in load_playbooks()}
        live = SimpleNamespace(
            limit_entry=False,
            playbooks=(books["private_strategy"], books["private_strategy"]),
        )
        assert share_mode_faults(cast("Any", live)) == []

    def test_whole_position_paths_are_refused(self) -> None:
        book = next(b for b in load_playbooks() if b.playbook_id == "private_strategy")
        bad = dc_replace(book, relever=True, maker_exit_bars=2, full_ride=False)
        faults = share_mode_faults(cast("Any", SimpleNamespace(limit_entry=True, playbooks=(bad,))))
        assert len(faults) == 4


def armed() -> tuple[_Runner, ShareExchange, TradeRecord, TradeRecord]:
    run, exch, a, b = two_shares()
    asyncio.run(run._guard_stop())  # pyright: ignore[reportPrivateUsage]
    return run, exch, a, b


def reconcile(run: _Runner) -> bool:
    return asyncio.run(run.reconcile())


class TestReconcileFindsTheShare:
    """P4 — 몫 손절이 거래소에서 먼저 나가면 **그 몫만** 원장에서 닫는다."""

    def test_a_fired_share_stop_closes_only_that_share(self) -> None:
        run, exch, a, b = armed()
        exch.fire(key(a), 2, "94.9")
        assert reconcile(run) is True
        assert now_of(run, a).outcome is Outcome.STOP_LOSS
        assert now_of(run, a).exit_price == Decimal("94.9")
        assert now_of(run, b).outcome is Outcome.OPEN
        assert run.released == [a.playbook], "그 다리 몫만 놓는다"

    def test_a_lagging_position_read_closes_nothing(self) -> None:
        """P0 — 체결 직후 포지션 조회는 늦게 따라온다. 손절은 사라졌는데 아직 5 면 기다린다."""
        run, exch, a, _b = armed()
        exch.fire(key(a), 2, "94.9")
        exch.size = 5
        assert reconcile(run) is False
        assert now_of(run, a).outcome is Outcome.OPEN

    def test_a_drop_with_every_stop_alive_closes_nothing(self) -> None:
        run, exch, a, b = armed()
        exch.size = 3
        assert reconcile(run) is False
        assert {now_of(run, r).outcome for r in (a, b)} == {Outcome.OPEN}

    def test_an_unexplained_drop_is_not_guessed(self) -> None:
        """D2 — 1 계약 줄었는데 손절이 사라진 몫은 2 계약이다. 가르지 않고 새 진입을 막는다."""
        run, exch, a, _b = armed()
        exch.fire(key(a), 1, "94.9")
        assert reconcile(run) is False
        assert now_of(run, a).outcome is Outcome.OPEN
        assert run._share_mismatch  # pyright: ignore[reportPrivateUsage]
        asyncio.run(run._guard_stop())  # pyright: ignore[reportPrivateUsage]
        assert run._session.guarded is False  # pyright: ignore[reportPrivateUsage]
        codes = [f["code"] for f in run._share_size_findings(4)]  # pyright: ignore[reportPrivateUsage]
        assert "share_mismatch" in codes

    def test_an_empty_position_closes_every_share(self) -> None:
        run, exch, a, b = armed()
        exch.fire(key(a), 2, "94.9")
        exch.fire(key(b), 3, "89.9")
        assert reconcile(run) is True
        assert now_of(run, a).exit_price == Decimal("94.9")
        assert now_of(run, b).exit_price == Decimal("89.9")

    def test_an_unnamed_fill_is_not_pinned_on_a_share(self) -> None:
        """⛔ 몫이 여럿이면 '가장 최근 체결' 은 남의 것일 수 있다 — 이름으로 확인한 것만 쓴다."""
        run, exch, a, _b = armed()
        exch.fire(key(a), 2, "94.9")
        exch.history = [{"text": "ao-999", "fill_price": "94.9", "finish_as": "filled"}]
        assert reconcile(run) is False
        assert now_of(run, a).outcome is Outcome.OPEN

    def test_after_a_restart_the_store_names_the_stop(self) -> None:
        run, exch, a, b = armed()
        sid = exch.stops[key(a)][2]
        run._share_stop_ids.clear()  # pyright: ignore[reportPrivateUsage]

        async def owners(ids: list[str]) -> dict[str, str]:
            return {sid: a.trade_id} if sid in ids else {}

        run._store = cast("Any", SimpleNamespace(stop_owners=owners))  # pyright: ignore[reportPrivateUsage]
        exch.fire(key(a), 2, "94.9")
        assert reconcile(run) is True
        assert now_of(run, a).outcome is Outcome.STOP_LOSS
        assert now_of(run, b).outcome is Outcome.OPEN


def a_known_b_unknown() -> tuple[_Runner, ShareExchange, TradeRecord, TradeRecord]:
    """A 는 2 계약 · B 는 계약 수 모름(0). 거래소는 B 의 진짜 2 계약까지 4 를 들고 있다.

    A 가 나가면 거래소 2 = "아는 몫 합" 2 — 산수로는 아무 일도 없던 것처럼 보이는 꼴이다(T826 A1).
    """
    led = Ledger()
    a = share("aaaaaaaa1111", stop="95", contracts=2, playbook="breakout@0.1.0")
    b = share("bbbbbbbb2222", stop="90", contracts=0, playbook="channel@0.1.0")
    led.add(a)
    led.add(b)
    exch = ShareExchange(size=4)
    run = _Runner(exch, led)
    run._stepping = asyncio.Lock()  # pyright: ignore[reportPrivateUsage]
    run._exit_backoff = {}  # pyright: ignore[reportPrivateUsage]
    asyncio.run(run._guard_stop())  # pyright: ignore[reportPrivateUsage]
    return run, exch, a, b


def tp_fill(record: TradeRecord, *, size: int, left: int = 0, price: str = "104") -> dict[str, str]:
    """그 몫 이름의 목표 지정가 체결 줄(롱을 닫는 매도 = 음수 크기)."""
    return {
        "text": gate_text(f"{order_root(record.trade_id, RUN)}:tp:1"),
        "fill_price": price,
        "size": str(-size),
        "left": str(-left),
        "finish_as": "filled",
    }


def _never_closed(*args: Any, **kwargs: Any) -> None:
    del args, kwargs
    raise AssertionError("쉬는 길에서는 목표 닿음 청산을 원장에 적지 않는다")


def _touched_by(run: _Runner) -> Any:
    """세션의 `close_touched` 흉내 — 원장에서 그 몫을 목표 익절로 닫는다."""

    def touched(record: TradeRecord, *, at: datetime, price: Decimal) -> None:
        del at, price
        run._session.ledger.replace(closed(record, Outcome.TAKE_PROFIT))  # pyright: ignore[reportPrivateUsage]

    return touched


class TestUnknownShareDoesNotBlindTheReconcile:
    """T826 A1 — 계약 수 모르는 몫이 있으면 수량 산수 대신 **이름 있는 체결**로만 닫는다.

    합성 재현에서 나온 결함: 다른 몫의 익절 지정가가 체결돼 거래소 크기가 "아는 몫 합" 과
    같아지자 대조가 일치로 읽었고, 목표 닿음 감시가 같은 몫을 시장가로 한 번 더 닫아 모르는 몫의
    물량을 팔았다.
    """

    def test_a_named_target_fill_closes_that_share(self) -> None:
        run, exch, a, b = a_known_b_unknown()
        exch.size = 2  # A 의 익절 지정가 2 계약이 체결됐다 — 남은 2 는 B 것
        exch.history.insert(0, tp_fill(a, size=2))
        assert reconcile(run) is True
        assert now_of(run, a).outcome is Outcome.TAKE_PROFIT
        assert now_of(run, a).exit_price == Decimal(104)
        assert now_of(run, b).outcome is Outcome.OPEN
        assert exch.closes == [], "🔴 시장가로 한 번 더 닫으면 B 의 물량이 나간다"
        assert key(a) not in exch.stops, "나간 몫의 손절은 거둔다 — 남으면 B 의 계약을 닫는다"

    def test_a_fired_stop_closes_that_share(self) -> None:
        run, exch, a, b = a_known_b_unknown()
        exch.fire(key(a), 2, "94.9")
        assert exch.size == 2
        assert reconcile(run) is True
        assert now_of(run, a).outcome is Outcome.STOP_LOSS
        assert now_of(run, a).exit_price == Decimal("94.9")
        assert now_of(run, b).outcome is Outcome.OPEN
        asyncio.run(run._guard_stop())  # pyright: ignore[reportPrivateUsage]
        assert key(a) not in exch.stops, "🔴 A 손절을 다시 걸면 B 의 계약을 A 손절가에서 닫는다"

    def test_a_matching_size_without_a_named_fill_closes_nothing(self) -> None:
        run, exch, a, b = a_known_b_unknown()
        run._share_mismatch = "앞서 남긴 어긋남"  # pyright: ignore[reportPrivateUsage]
        exch.size = 2
        assert reconcile(run) is False
        assert {now_of(run, r).outcome for r in (a, b)} == {Outcome.OPEN}
        assert run._share_mismatch == "앞서 남긴 어긋남"  # pyright: ignore[reportPrivateUsage]

    def test_a_partial_target_fill_is_not_enough(self) -> None:
        run, exch, a, _b = a_known_b_unknown()
        exch.size = 3
        exch.history.insert(0, tp_fill(a, size=2, left=1))
        assert reconcile(run) is False
        assert now_of(run, a).outcome is Outcome.OPEN

    def test_a_vanished_stop_without_its_fill_is_not_enough(self) -> None:
        """손절이 사라졌어도(사람이 거둠 · 만료) 그 손절의 체결이 없으면 닫지 않는다."""
        run, exch, a, _b = a_known_b_unknown()
        exch.fire(key(a), 2, "94.9")
        exch.history = [{"text": "ao-999", "fill_price": "94.9", "finish_as": "filled"}]
        assert reconcile(run) is False
        assert now_of(run, a).outcome is Outcome.OPEN

    def test_a_vanished_target_order_is_not_chased_with_a_market_close(self) -> None:
        """걸려 있던 익절 지정가가 사라졌다 — 체결됐는데 기록이 늦은 것일 수 있어 쉰다.

        이때 시장가를 내면 B 의 물량이 나간다(A1 결함). 체결이면 다음 대조가 이름으로 닫고, 누가
        거둔 것이면 1 분 안에 다시 걸린다.
        """
        run, exch, a, b = a_known_b_unknown()
        run._share_tp_seen.add(a.trade_id)  # pyright: ignore[reportPrivateUsage]
        exch.size = 2  # 익절 지정가는 체결됐는데 체결 이력에는 아직 안 보인다
        run._session.close_touched = _never_closed  # pyright: ignore[reportPrivateUsage]
        asyncio.run(run._exit_touched(a, Decimal(101)))  # pyright: ignore[reportPrivateUsage]
        assert exch.closes == []
        assert {now_of(run, r).outcome for r in (a, b)} == {Outcome.OPEN}
        assert a.trade_id in run._exit_backoff, "틱마다 거래소를 다시 묻지 않는다"  # pyright: ignore[reportPrivateUsage]

    def test_a_resting_target_order_is_left_to_the_exchange(self) -> None:
        """익절 지정가가 걸려 있으면 쉰다 — 거래소가 체결한다(사용자 결정 2026-11-10)."""
        run, exch, a, b = a_known_b_unknown()
        exch.open = [{"id": "tp-a", "text": tp_fill(a, size=2)["text"], "size": "-2", "left": "-2"}]
        run._session.close_touched = _never_closed  # pyright: ignore[reportPrivateUsage]
        asyncio.run(run._exit_touched(a, Decimal(101)))  # pyright: ignore[reportPrivateUsage]
        assert exch.closes == [] and exch.cancelled == []
        assert {now_of(run, r).outcome for r in (a, b)} == {Outcome.OPEN}
        assert a.trade_id in run._exit_backoff  # pyright: ignore[reportPrivateUsage]
        assert a.trade_id in run._share_tp_seen, "본 것을 기억한다"  # pyright: ignore[reportPrivateUsage]

    def test_a_share_that_never_had_a_target_order_takes_its_own_size(self) -> None:
        """익절 지정가가 한 번도 안 걸렸으면 아는 몫 크기만큼만 시장가로 뺀다."""
        run, exch, a, b = a_known_b_unknown()
        run._session.close_touched = _touched_by(run)  # pyright: ignore[reportPrivateUsage]
        asyncio.run(run._exit_touched(a, Decimal(101)))  # pyright: ignore[reportPrivateUsage]
        assert exch.closes == [Decimal(2)], "🔴 A 의 2 계약만 — B 의 물량은 그대로"
        assert exch.size == 2
        assert now_of(run, a).outcome is Outcome.TAKE_PROFIT
        assert now_of(run, b).outcome is Outcome.OPEN
        assert key(a) not in exch.stops, "나간 몫의 손절은 거둔다"

    def test_another_shares_target_order_does_not_count_as_mine(self) -> None:
        """걸려 있는 것이 B 의 익절 지정가뿐이면 A 는 "안 걸려 있음" 이다."""
        run, exch, a, b = a_known_b_unknown()
        exch.open = [{"id": "tp-b", "text": tp_fill(b, size=2)["text"], "size": "-2", "left": "-2"}]
        run._session.close_touched = _touched_by(run)  # pyright: ignore[reportPrivateUsage]
        asyncio.run(run._exit_touched(a, Decimal(101)))  # pyright: ignore[reportPrivateUsage]
        assert exch.closes == [Decimal(2)] and exch.cancelled == []

    def test_the_unknown_share_itself_is_never_market_closed(self) -> None:
        """닿은 것이 계약 수 모르는 몫이면 크기를 정할 수 없다 — 쉰다(경보가 사람을 부른다)."""
        run, exch, a, b = a_known_b_unknown()
        run._session.close_touched = _never_closed  # pyright: ignore[reportPrivateUsage]
        asyncio.run(run._exit_touched(b, Decimal(101)))  # pyright: ignore[reportPrivateUsage]
        assert exch.closes == []
        assert {now_of(run, r).outcome for r in (a, b)} == {Outcome.OPEN}

    def test_unreadable_open_orders_wait_instead_of_guessing(self) -> None:
        """걸린 주문을 못 읽으면 "안 걸려 있음" 으로 읽지 않는다."""
        run, exch, a, b = a_known_b_unknown()

        async def broken(instrument: Instrument) -> list[dict[str, str]]:
            del instrument
            raise RuntimeError("timeout")

        exch.open_orders = broken  # type: ignore[method-assign]
        run._session.close_touched = _never_closed  # pyright: ignore[reportPrivateUsage]
        asyncio.run(run._exit_touched(a, Decimal(101)))  # pyright: ignore[reportPrivateUsage]
        assert exch.closes == []
        assert {now_of(run, r).outcome for r in (a, b)} == {Outcome.OPEN}

    def test_placing_the_target_order_marks_it_seen(self) -> None:
        run, exch, a, _b = a_known_b_unknown()

        async def rest(order: Any) -> Any:
            del order
            exch.open.append({"id": "tp-a", "text": tp_fill(a, size=2)["text"]})
            return SimpleNamespace(status=OrderStatus.SUBMITTED, broker_order_id="tp-a")

        exch.submit_order = rest  # type: ignore[method-assign]
        asyncio.run(run._ensure_share_target(a))  # pyright: ignore[reportPrivateUsage]
        assert a.trade_id in run._share_tp_seen  # pyright: ignore[reportPrivateUsage]

    def test_a_target_the_list_does_not_show_yet_is_not_placed_twice(self) -> None:
        """T833 — 방금 건 익절이 목록에 아직 안 보여도 번호로 물어 열려 있으면 또 내지 않는다.

        실측(2026-11-10 DASH · WLD): 진입 직후 걸고 0.15 초 뒤 걸음 끝 점검이 같은 이름을 또 내서
        거래소가 `REDUCE_ONLY_FAIL` 로 거절했다.
        """
        run, exch, a, _b = a_known_b_unknown()
        sent: list[Any] = []
        placed: dict[str, dict[str, str]] = {}

        async def rest(order: Any) -> Any:
            sent.append(order)
            placed["tp-a"] = {
                "id": "tp-a",
                "text": tp_fill(a, size=2)["text"],
                "size": "-2",
                "left": "-2",
                "status": "open",
            }
            return SimpleNamespace(status=OrderStatus.SUBMITTED, broker_order_id="tp-a")

        async def detail(order_id: str) -> dict[str, str] | None:
            return placed.get(order_id)

        exch.submit_order = rest  # type: ignore[method-assign]
        exch.order_detail = detail  # type: ignore[attr-defined]
        asyncio.run(run._ensure_share_target(a))  # pyright: ignore[reportPrivateUsage]
        assert len(sent) == 1
        assert exch.open == [], "목록은 아직 따라잡지 못했다"
        asyncio.run(run._ensure_share_target(a))  # pyright: ignore[reportPrivateUsage]
        assert len(sent) == 1, "🔴 걸려 있는 익절을 또 내지 않는다"
        assert exch.cancelled == []
        assert a.trade_id in run._share_tp_seen  # pyright: ignore[reportPrivateUsage]

    def test_a_placed_target_that_is_gone_is_placed_again(self) -> None:
        """번호로 물었는데 끝났거나(취소 · 만료) 없으면 예전 길 그대로 다시 건다."""
        run, exch, a, _b = a_known_b_unknown()
        sent: list[Any] = []
        answer: dict[str, dict[str, str] | None] = {"tp-a": None}

        async def rest(order: Any) -> Any:
            sent.append(order)
            return SimpleNamespace(status=OrderStatus.SUBMITTED, broker_order_id="tp-a")

        async def detail(order_id: str) -> dict[str, str] | None:
            return answer.get(order_id)

        exch.submit_order = rest  # type: ignore[method-assign]
        exch.order_detail = detail  # type: ignore[attr-defined]
        asyncio.run(run._ensure_share_target(a))  # pyright: ignore[reportPrivateUsage]
        asyncio.run(run._ensure_share_target(a))  # pyright: ignore[reportPrivateUsage]
        assert len(sent) == 2, "못 찾으면 다시 건다"
        answer["tp-a"] = {
            "id": "tp-a",
            "text": tp_fill(a, size=2)["text"],
            "size": "-2",
            "left": "-2",
            "status": "finished",
        }
        asyncio.run(run._ensure_share_target(a))  # pyright: ignore[reportPrivateUsage]
        assert len(sent) == 3, "끝난 주문(취소 · 만료)이면 다시 건다"

    def test_a_failed_placement_clears_the_mark(self) -> None:
        """다시 걸기가 실패하면 표식을 지운다 — 다음 닿음에서 그 몫만큼 시장가가 나간다."""
        run, exch, a, _b = a_known_b_unknown()
        run._share_tp_seen.add(a.trade_id)  # pyright: ignore[reportPrivateUsage]
        exch.refuse = True
        asyncio.run(run._ensure_share_target(a))  # pyright: ignore[reportPrivateUsage]
        assert a.trade_id not in run._share_tp_seen  # pyright: ignore[reportPrivateUsage]

    def test_known_shares_still_take_the_market_close(self) -> None:
        """모르는 몫이 없으면 예전 길 그대로 — 닿았는데 안 닫혔으면 그 몫만 시장가로 뺀다."""
        run, exch, a, b = armed()
        run._stepping = asyncio.Lock()  # pyright: ignore[reportPrivateUsage]
        run._exit_backoff = {}  # pyright: ignore[reportPrivateUsage]

        def touched(record: TradeRecord, *, at: datetime, price: Decimal) -> None:
            del at, price
            run._session.ledger.replace(closed(record, Outcome.TAKE_PROFIT))  # pyright: ignore[reportPrivateUsage]

        run._session.close_touched = touched  # pyright: ignore[reportPrivateUsage]
        asyncio.run(run._exit_touched(a, Decimal(101)))  # pyright: ignore[reportPrivateUsage]
        assert exch.closes == [Decimal(2)] and exch.size == 3
        assert now_of(run, b).outcome is Outcome.OPEN


class TestRestartKeepsTheShares:
    def test_guarding_again_recovers_the_stop_ids(self) -> None:
        """재시작으로 id 기억이 비어도 다시 점검하면 거래소 목록에서 text 로 되찾는다."""
        run, exch, a, b = armed()
        want = {r.trade_id: exch.stops[key(r)][2] for r in (a, b)}
        run._share_stop_ids.clear()  # pyright: ignore[reportPrivateUsage]
        asyncio.run(run._guard_stop())  # pyright: ignore[reportPrivateUsage]
        assert run._share_stop_ids == want  # pyright: ignore[reportPrivateUsage]

    def test_many_share_stops_are_not_adopted_as_one(self) -> None:
        run, exch, _a, _b = armed()
        empty = Ledger()
        run._session.ledger = empty  # pyright: ignore[reportPrivateUsage]
        exch.open = []
        rows = asyncio.run(exch.open_stops(BTC))
        exch.open_stops = _stops_with_price(rows)  # type: ignore[method-assign]
        assert asyncio.run(run.adopt()) is False
        assert "몫 여럿" in (run._adopt_refused or "")  # pyright: ignore[reportPrivateUsage]
        assert empty.records == []


def _stops_with_price(rows: list[dict[str, str]]) -> Any:
    async def listed(instrument: Instrument) -> list[dict[str, str]]:
        del instrument
        return [{**row, "trigger_price": "95"} for row in rows]

    return listed


class TestShareSizeAudit:
    def test_a_persistent_gap_blocks_new_entries(self) -> None:
        """한 번은 조회 지연일 수 있다 — 어긋남이 **이어지면** 알리고 막는다(D2).

        T852 — "이어짐" 은 횟수가 아니라 시간이다. 감사는 걸음 끝과 점검 루프에서 따로 돌아,
        진입 직후 1 초 안에 두 번 연달아 늦은 조회를 보면 거짓 오류가 떴다.
        """
        run, _exch, _a, _b = armed()
        assert run._share_size_findings(6) == []  # pyright: ignore[reportPrivateUsage]
        assert run._share_size_findings(6) == [], "방금 또 봤다 — 아직 조회 지연일 수 있다"  # pyright: ignore[reportPrivateUsage]
        first = run._share_size_first  # pyright: ignore[reportPrivateUsage]
        assert first is not None
        run._share_size_first = first - 60  # pyright: ignore[reportPrivateUsage]  # 1 분 넘게 이어졌다
        codes = [f["code"] for f in run._share_size_findings(6)]  # pyright: ignore[reportPrivateUsage]
        assert codes == ["share_size_mismatch"]
        asyncio.run(run._guard_stop())  # pyright: ignore[reportPrivateUsage]
        assert run._session.guarded is False  # pyright: ignore[reportPrivateUsage]

    def test_matching_sizes_are_quiet(self) -> None:
        run, _exch, _a, _b = armed()
        for _ in range(3):
            assert run._share_size_findings(5) == []  # pyright: ignore[reportPrivateUsage]


class TestAdoptedShareExposure:
    """T604(2026-10-27 실계좌) — 이어받은 몫의 배율은 **거래소에 실제로 있는 계약**으로 센다.

    SUSHI 74 계약(실제 배율 1.08)을 다리 선언 배율 2.25 로 적어 펀드 장부가 청산 몫을 +1.77 로
    더했는데 거래소 손익은 +0.80 이었다. 손익률(`gain_pct`)이 `leverage` 를 곱하므로 입양 기록의
    `leverage` 는
    실제 명목 ÷ 사이징 기준이어야 한다.
    """

    @staticmethod
    def _adopting(exch: ShareExchange, *, budget: str, leg_lev: str) -> tuple[_Runner, Ledger]:
        led = Ledger(seed_cash=Decimal(budget), margin_budget=Decimal(budget), refill=False)
        run = _Runner(exch, led)
        book = SimpleNamespace(share_same_side=True, attribution="macd@0.1.0")
        run._session.playbooks = (book,)  # pyright: ignore[reportPrivateUsage]
        run._session.book_for = lambda _d: book  # pyright: ignore[reportPrivateUsage]
        run._session.leg_leverage = {"macd@0.1.0": Decimal(leg_lev)}  # pyright: ignore[reportPrivateUsage]
        run._session.cursor = datetime(2026, 10, 22, 20, 0, tzinfo=UTC)  # pyright: ignore[reportPrivateUsage]
        run._session.adopt = lambda _r: None  # pyright: ignore[reportPrivateUsage]
        run.placed = {}
        run._sent = set()  # pyright: ignore[reportPrivateUsage]
        run.guards = {}
        run._run_key = ""  # pyright: ignore[reportPrivateUsage]
        exch.open_stops = _stops_with_price(  # type: ignore[method-assign]
            [{"id": "s1", "text": "t-76d8c94d76fc-stop_loss-0", "size": "74"}]
        )

        async def snap(_i: Instrument) -> dict[str, str]:
            return {"size": "-74", "entry_price": "0.2149", "leverage": "6"}

        exch.position_snapshot = snap  # type: ignore[method-assign]
        return run, led

    def test_leverage_is_the_real_exposure_not_the_leg_declaration(self) -> None:
        """74 계약 x 0.2149 x 승수 1 ÷ 예산 14.67 = 1.084 — 선언 2.25 가 아니다."""
        run, led = self._adopting(ShareExchange(size=-74), budget="14.666648", leg_lev="2.25")
        assert asyncio.run(run.adopt()) is True
        held = led.records[0]
        assert held.contracts == 74
        want = Decimal(74) * Decimal("0.2149") / Decimal("14.666648")
        assert abs(held.leverage - want) < Decimal("0.000001")
        assert held.filled_leverage == held.leverage
        assert held.margin_used == Decimal("14.666648")  # 분모와 같은 예산이 증거금으로 적힌다

    def test_unknown_spec_keeps_the_declared_leverage(self) -> None:
        """명세를 못 읽으면 지어내지 않고 선언 배율을 둔다(규칙 #8)."""
        run, led = self._adopting(ShareExchange(size=-74), budget="14.666648", leg_lev="2.25")

        async def broken() -> dict[str, str]:
            raise RuntimeError("spec unreadable")

        run._contract_spec = broken  # type: ignore[method-assign]
        assert asyncio.run(run.adopt()) is True
        assert led.records[0].leverage == Decimal("2.25")
        assert led.records[0].filled_leverage is None

    def test_outside_share_mode_only_the_exposure_is_recorded(self) -> None:
        """몫 모드 밖 — 선언 배율은 두고 실측은 `filled_leverage` 에만.

        재레버 목표가 `leverage` 를 읽으므로 그것은 건드리지 않는다.
        """
        run, led = self._adopting(ShareExchange(size=-74), budget="14.666648", leg_lev="2.25")
        run._session.playbooks = (SimpleNamespace(share_same_side=False, attribution="macd@0.1.0"),)  # pyright: ignore[reportPrivateUsage]
        assert asyncio.run(run.adopt()) is True
        held = led.records[0]
        assert held.leverage == Decimal("2.25")
        assert held.filled_leverage is not None
        assert abs(
            held.filled_leverage - Decimal(74) * Decimal("0.2149") / Decimal("14.666648")
        ) < Decimal("0.000001")


class TestExitFillCorrection:
    """T606 ③ — 몫 청산은 시장가 응답의 평단으로 원장 청산가를 고친다(요청 없이)."""

    def test_share_exit_takes_the_response_fill(self) -> None:
        run, exch, a, b = two_shares()
        asyncio.run(run._guard_stop())  # pyright: ignore[reportPrivateUsage]
        exch.fill = Decimal("110.3")  # 거래소는 110.3 에 채웠다 · 원장은 110 으로 닫혔다(0.27% 차)
        exit_a(run, a, b)
        assert now_of(run, a).exit_price == Decimal("110.3")
        assert now_of(run, b).outcome is Outcome.OPEN

    def test_a_far_fill_is_not_written(self) -> None:
        """평단이 원장 청산가와 3% 넘게 멀면 지어내지 않는다(규칙 #8) — 기본 120 대 110."""
        run, _exch, a, b = two_shares()
        asyncio.run(run._guard_stop())  # pyright: ignore[reportPrivateUsage]
        exit_a(run, a, b)
        assert now_of(run, a).exit_price == Decimal(110)

    def test_a_partial_fill_response_is_not_written(self) -> None:
        """부분 체결 평단을 전량 청산가로 적지 않는다 - 남은 수량의 청산가 근거가 사라진다."""
        run, _exch, a, _b = two_shares()
        run._session.ledger.replace(closed(a))  # pyright: ignore[reportPrivateUsage]
        partial = SimpleNamespace(
            status=OrderStatus.PARTIALLY_FILLED, average_price=Decimal("110.3")
        )
        run._correct_exit_from_response(a.trade_id, cast("Any", partial))  # pyright: ignore[reportPrivateUsage]
        assert now_of(run, a).exit_price == Decimal(110)

    def test_no_fill_in_the_response_changes_nothing(self) -> None:
        run, _exch, a, _b = two_shares()
        run._session.ledger.replace(closed(a))  # pyright: ignore[reportPrivateUsage]
        run._correct_exit_from_response(  # pyright: ignore[reportPrivateUsage]
            a.trade_id, cast("Any", SimpleNamespace(status="filled"))
        )
        assert now_of(run, a).exit_price == Decimal(110)
