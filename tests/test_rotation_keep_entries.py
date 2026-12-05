# ruff: noqa: ARG005, E501
# pyright: reportUnknownLambdaType=false, reportPrivateUsage=false, reportUnknownArgumentType=false
"""T1178 — 다시 띄우기를 기다리는 평평한 종목은 **남는 다리**의 진입을 계속 받는다.

2026-12-04 실계좌: 한 종목의 다리 묶음에서 다리 하나만 빠지는 교체였는데, 그 종목이 평평해진 뒤 옛 판을
거두는 걸음(쉬는 분이 끝난 뒤)까지 남는 다리의 진입도 전부 0 이었다. 연구 · 재현에는 이 공백이 없다.

🔴 교체 걸음(`_universe_step`) → **진짜 세션**의 진입 범위(`Session.entry_legs`) → 진짜 진입 문
(`Session._enter`)을 지난다. 세션 대역에 값이 적혔는지만 보는 시험으로는 "그 값으로 정말 들고 · 막히나"
를 못 본다. 거두기 직전에 문이 닫히는지(거두는 동안 새 진입이 끼지 않게 하던 옛 문)도 여기서 못 박는다.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field, replace
from datetime import UTC, date, datetime
from decimal import Decimal
from types import SimpleNamespace
from typing import Any

import pytest

import updown.apps.api.rebalancer as rb
from test_session_entry_legs import book, flat_session, offer
from updown.decision.allocation import Basket, as_members
from updown.orchestration.rebalancer.legs import FundLeg
from updown.orchestration.rebalancer.rotation import RotationConfig
from updown.orchestration.walkforward import Session
from updown.orchestration.walkforward.ledger import Outcome

OPEN_MINUTE = datetime(2026, 10, 1, 0, 20, tzinfo=UTC)
QUIET_MINUTE = datetime(2026, 10, 1, 0, 50, tzinfo=UTC)
CFG = RotationConfig(stagger_s=0.0, batch=10)

STAY = book("stay")  # 옛 세트에도 새 목록에도 있는 다리
GONE = book("gone")  # 새 목록에서 빠지는 다리
FRESH = book("fresh")  # 새 목록에만 있는 다리


@dataclass
class _Engine:
    basket: Basket
    balance: Decimal = Decimal(1000)


@dataclass
class _Coord:
    engine: _Engine
    ports: dict[str, Any] = field(default_factory=dict[str, Any])

    def release(self, symbol: str) -> None:
        self.ports.pop(symbol, None)


@dataclass
class _Report:
    budgets: dict[str, Decimal]


def _leg(name: str, *symbols: str) -> FundLeg:
    return FundLeg(
        playbook=name,
        attribution=f"{name}@0",
        symbols=symbols,
        leverage=Decimal(4),
        exposure=Decimal(4),
        timeframe="4h",
        slots=6,
    )


def _flatten(session: Session) -> None:
    """보유 · 대기 계획을 끝난 것으로 — 청산된 뒤의 판(교체가 보는 것은 원장 줄과 대기 계획뿐)."""
    session.ledger.records[:] = [
        replace(r, outcome=Outcome.TAKE_PROFIT)
        if r.outcome in (Outcome.OPEN, Outcome.PENDING)
        else r
        for r in session.ledger.records
    ]
    session._waiting = None


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """M(세트 stay + gone → 새 목록 stay + fresh) · N(같은 꼴) · D(목록에서 빠짐) · K(그대로)."""
    sessions: dict[str, Any] = {
        "hM": SimpleNamespace(session=flat_session((STAY, GONE))),
        "hN": SimpleNamespace(session=flat_session((STAY, GONE))),
        "hD": SimpleNamespace(session=flat_session((GONE,))),
        "hK": SimpleNamespace(session=flat_session((STAY,))),
    }
    snap: dict[str, tuple[str, ...]] = {
        "stay": ("K_USDT", "M_USDT", "N_USDT"),
        "fresh": ("M_USDT", "N_USDT"),
        "gone": (),
    }
    spawned: list[str] = []
    dropped: list[tuple[str, frozenset[str] | None]] = []
    delisted: set[str] = set()
    hooks: dict[str, Any] = {"mid": None}

    async def fake_legs(profile: str, quarter: date) -> dict[str, tuple[str, ...]] | None:
        del profile
        return snap if quarter == date(2026, 10, 1) else None

    async def fake_spawn(symbol: str, *args: Any, **kw: Any) -> tuple[str, Any]:
        del args, kw
        spawned.append(symbol)
        handle = f"h{symbol[0]}new"
        live = SimpleNamespace(session=flat_session((STAY, FRESH)))
        sessions[handle] = live
        return handle, live

    async def fake_drop(handle: str) -> None:
        # 거두는 순간 그 판의 진입 범위 — 닫혀 있어야 거두는 동안 새 진입이 끼지 못한다
        dropped.append((handle, sessions[handle].session.entry_legs))
        sessions.pop(handle, None)

    async def fake_tick(fund: Any) -> _Report:
        return _Report({s: Decimal(100) for s in fund.coordinator.engine.basket.symbols})

    async def fake_delist(now: datetime, cfg: RotationConfig) -> frozenset[str]:
        """진입 범위를 정한 뒤 · 거두기 전에 불린다 — 그 사이에 끼는 일을 여기서 흉내 낸다."""
        del now, cfg
        if hooks["mid"] is not None:
            hooks["mid"]()
        return frozenset(delisted)

    async def fake_close(handle: str) -> dict[str, Any]:
        del handle
        return {}

    monkeypatch.setattr(rb, "SESSIONS", sessions)
    monkeypatch.setattr(rb, "_universe_legs", fake_legs)
    monkeypatch.setattr(rb, "_spawn_session", fake_spawn)
    monkeypatch.setattr(rb, "_drop_one", fake_drop)
    monkeypatch.setattr(rb, "_tick", fake_tick)
    monkeypatch.setattr(rb, "_reattach_gate", lambda fund: None)
    monkeypatch.setattr(rb, "_save_fund", lambda fund: None)
    monkeypatch.setattr(rb, "_rss_mb", lambda: 100.0)
    monkeypatch.setattr(rb, "_delisting_now", fake_delist)
    monkeypatch.setattr(rb, "_close_live_position", fake_close)
    monkeypatch.setattr(
        rb, "member_playbook", lambda legs, sym: "+".join(rb._legs_of_symbol(legs, sym))
    )
    monkeypatch.setattr(rb, "member_leverage", lambda legs, sym: Decimal(4))
    rb._DELIST_CLOSED.clear()
    rb._ROTATION_FAILS.clear()
    members = ("D_USDT", "K_USDT", "M_USDT", "N_USDT")
    fund = rb.Fund(
        fund_id="f1",
        label="t",
        coordinator=_Coord(_Engine(Basket(as_members([(s, Decimal(1)) for s in members])))),  # type: ignore[arg-type]
        handles={"D_USDT": "hD", "K_USDT": "hK", "M_USDT": "hM", "N_USDT": "hN"},
        leverage=Decimal(4),
        playbook="bundle",
        slots=6,
        legs=(
            _leg("stay", "K_USDT", "M_USDT", "N_USDT"),
            _leg("gone", "D_USDT", "M_USDT", "N_USDT"),
            _leg("fresh"),
        ),
        universe="c0",
        universe_quarter="2026-07-01",
    )
    return {
        "fund": fund,
        "sessions": sessions,
        "snap": snap,
        "spawned": spawned,
        "dropped": dropped,
        "delisted": delisted,
        "hooks": hooks,
    }


def _step(world: dict[str, Any], now: datetime, cfg: RotationConfig = CFG) -> dict[str, Any]:
    return asyncio.run(rb._universe_step(world["fund"], now, cfg))


def _session(world: dict[str, Any], handle: str) -> Session:
    return world["sessions"][handle].session


def test_waiting_member_keeps_entering_on_the_staying_leg(world: dict[str, Any]) -> None:
    """쉬는 분(봉 마감 앞뒤)에는 거두지 않는다 — 그동안 남는 다리는 들고, 빠지는 다리는 막힌다."""
    out = _step(world, QUIET_MINUTE)
    assert out["skipped"] == "quiet" and world["dropped"] == [] and world["spawned"] == []
    m = _session(world, "hM")
    assert m.entry_legs == frozenset({"stay"})
    assert world["fund"].entry_legs["M_USDT"] == ("stay",)  # 저장 · 점검이 읽는 값
    # 진짜 진입 문 — 빠지는 다리의 후보는 버리고 센다
    assert offer(m, GONE) is None
    assert m.entry_legs_blocked == 1 and not m.ledger.records
    # 남는 다리의 후보는 든다
    got = offer(m, STAY)
    assert got is not None and got.playbook == STAY.attribution


def test_member_leaving_the_list_still_gets_no_entries(world: dict[str, Any]) -> None:
    """목록에서 아예 빠지는 종목은 예전 그대로 — 거두기 전에도 진입 0."""
    _step(world, QUIET_MINUTE)
    d = _session(world, "hD")
    assert d.entry_legs == frozenset()
    assert offer(d, GONE) is None and d.entry_legs_blocked == 1


def test_no_shared_leg_means_no_entries_while_waiting(world: dict[str, Any]) -> None:
    """옛 세트와 새 목록에 같은 다리가 없으면 남는 다리가 없다 — 기다리는 동안 진입 0(예전과 같다)."""
    world["snap"].update({"stay": ("K_USDT",), "fresh": ("M_USDT", "N_USDT")})
    _step(world, QUIET_MINUTE)
    assert _session(world, "hM").entry_legs == frozenset()


def test_door_is_shut_before_the_old_run_is_dropped(world: dict[str, Any]) -> None:
    """거두는 걸음 — 옛 판의 문을 먼저 닫고 거둔다. 새 판은 새 목록 전부로 뜬다."""
    out = _step(world, OPEN_MINUTE)
    by = dict(world["dropped"])
    assert by["hM"] == frozenset() and by["hN"] == frozenset()  # 거두는 순간 닫혀 있다
    assert set(out["done"]) >= {"respawn:M_USDT", "respawn:N_USDT", "drop:D_USDT"}
    fund = world["fund"]
    assert fund.entry_legs["M_USDT"] == ("fresh", "stay")
    assert _session(world, fund.handles["M_USDT"]).entry_legs == frozenset({"fresh", "stay"})


def test_entry_while_waiting_defers_the_change_until_flat(world: dict[str, Any]) -> None:
    """기다리는 동안 남는 다리로 들면 보유 종목의 길로 간다 — 세트 변경은 청산 뒤."""
    _step(world, QUIET_MINUTE)
    m = _session(world, "hM")
    assert offer(m, STAY) is not None  # 대기 중 진입
    out = _step(world, OPEN_MINUTE)
    fund = world["fund"]
    assert fund.handles["M_USDT"] == "hM"  # 옛 판 그대로(이어받기 없음)
    assert "respawn:M_USDT" not in out["done"] and "M_USDT" not in world["spawned"]
    assert m.entry_legs == frozenset({"stay"})  # 남는 다리는 계속 · 빠지는 다리는 청산만
    assert offer(m, GONE) is None
    # 다른 종목(N)은 평평하니 같은 걸음에서 그대로 교체된다
    assert "respawn:N_USDT" in out["done"]
    # 청산 뒤 다음 점검에서 세트가 바뀐다
    _flatten(m)
    out = _step(world, OPEN_MINUTE)
    assert "respawn:M_USDT" in out["done"]
    assert fund.entry_legs["M_USDT"] == ("fresh", "stay")
    assert ("hM", frozenset()) in world["dropped"]


def test_entry_slipping_in_just_before_the_drop_keeps_the_run(world: dict[str, Any]) -> None:
    """진입 범위를 정한 뒤 · 거두기 전에 진입이 끼면 거두지 않고, 닫았던 문을 되돌린다."""
    m = _session(world, "hM")
    world["hooks"]["mid"] = lambda: offer(m, STAY)
    out = _step(world, OPEN_MINUTE)
    world["hooks"]["mid"] = None
    assert world["fund"].handles["M_USDT"] == "hM"
    assert "respawn:M_USDT" not in out["done"] and "hM" not in dict(world["dropped"])
    assert m.entry_legs == frozenset({"stay"})  # 0 으로 남지 않는다
    assert world["fund"].entry_legs["M_USDT"] == ("stay",)
    # 다음 점검은 그 종목을 보유 종목의 길로 본다 — 옛 판 그대로 · 범위도 그대로
    out = _step(world, OPEN_MINUTE)
    assert world["fund"].handles["M_USDT"] == "hM" and "respawn:M_USDT" not in out["done"]
    assert m.entry_legs == frozenset({"stay"})


def test_batch_wait_keeps_the_staying_leg_open(world: dict[str, Any]) -> None:
    """한 점검의 묶음에 못 든 종목도 기다리는 동안 남는 다리를 받는다."""
    out = _step(world, OPEN_MINUTE, RotationConfig(stagger_s=0.0, batch=1))
    assert "respawn:M_USDT" in out["done"] and "respawn:N_USDT" not in out["done"]
    n = _session(world, "hN")
    assert n.entry_legs == frozenset({"stay"})
    assert offer(n, STAY) is not None


def test_memory_hold_keeps_the_staying_leg_open(
    world: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """메모리 문턱 때문에 띄우기를 미루면 옛 판도 안 거둔다 — 그동안 남는 다리는 받는다."""
    monkeypatch.setattr(rb, "_rss_mb", lambda: 749.0)
    out = _step(world, OPEN_MINUTE)
    assert out["skipped"] == "memory" and world["spawned"] == []
    assert world["fund"].handles["M_USDT"] == "hM"
    assert _session(world, "hM").entry_legs == frozenset({"stay"})


def test_delisting_notice_still_zeroes_a_waiting_member(world: dict[str, Any]) -> None:
    """폐지 공지는 남는 다리보다 앞선다 — 기다리는 종목도 진입 0."""
    world["delisted"].add("M_USDT")
    _step(world, QUIET_MINUTE)
    assert _session(world, "hM").entry_legs == frozenset()
    assert _session(world, "hN").entry_legs == frozenset({"stay"})


def test_unchanged_member_is_untouched(world: dict[str, Any]) -> None:
    """세트가 그대로인 종목은 교체가 있어도 아무것도 안 바뀐다."""
    _step(world, OPEN_MINUTE)
    assert world["fund"].handles["K_USDT"] == "hK"
    assert _session(world, "hK").entry_legs == frozenset({"stay"})
    assert "hK" not in dict(world["dropped"])
