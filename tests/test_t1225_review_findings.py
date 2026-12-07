# pyright: reportPrivateUsage=false
# 집행 층의 안전 불변식은 러너의 private 메서드를 직접 두드려야 시험된다
"""T1225 결정 1 · 2 독립 검토 발견 (12-07) — 덮기 · 미룸의 가장자리.

발견마다 고치기 전 코드에서 깨지는 꼴을 먼저 세웠다:

1. 원장을 못 믿는 동안(몫 갈림 · 열린 몫 손절이 목록에 없음) 덮기를 거두지도 줄이지도 않는다 ·
   몫 갈림 중에는 손절이 사라진 열린 몫의 계약을 "열린 몫의 것" 으로 세지 않는다.
2. 덮기를 키워도 근거가 못 닫은 계약 · 원장 밖 계약을 넘지 않는다(이미 덮은 몫을 뺀다).
3. 지난 손절선 시장가 — 던지면 다음 대조가 바로 다시 · 일부 체결은 실패 · 다 닫으면 경고(`_blown`).
4. 유령 근거 — 강제청산 기록은 근거가 아니다 · 발동 손절 주인을 못 읽으면 근거 없음 · 다시 건
   몫 손절 id 를 저장소에 남긴다.
6. 감사의 몫 합에 청산을 미룬 몫을 넣는다 · 혼자 남은 몫은 미루지 않는다(덧 — 미룰 까닭이 없다).
7. 덮기 방향은 건 때의 것 — 포지션이 뒤집히면 줄이지 않고 거둔다.
8. 덮기 값도 `_guard_price` 를 거친다(선언 94 가운데 close 4 — 값 차가 0 이라고 못 한다).
"""

from __future__ import annotations

import asyncio
from decimal import Decimal
from types import SimpleNamespace
from typing import Any, cast

import pytest

from test_share_runner import closed, key, two_shares
from test_t1225_uncovered_auto_stop import (
    CURSOR,
    b_fired_then_a_exits,
    cover,
    cover_key,
    exit_once,
    ready,
    record,
    sui_case,
)
from updown.common.domain.order import OrderStatus
from updown.orchestration.walkforward import live_runner as lr
from updown.orchestration.walkforward.ledger import Outcome


def _clock(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    clock = [1000.0]
    monkeypatch.setattr(lr.time, "monotonic", lambda: clock[0])
    return clock


def _tidy_through_the_grace(run: Any, clock: list[float]) -> None:
    for _ in range(3):
        asyncio.run(run._tidy_covers())
        clock[0] += lr.UNCOVERED_STOP_GRACE_S / 2


# ── 발견 1 — 원장을 못 믿는 동안 ─────────────────────────────────────────────


class TestLedgerInDoubt:
    def test_a_ghost_open_share_does_not_make_tidy_strip_the_leftover(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """B 가 거래소에서 나갔는데 원장은 B 를 든다 — 원장 밖 계약이 음수로 보여도 덮기를 둔다."""
        clock = _clock(monkeypatch)
        run, exch, a, b = sui_case()
        log = ready(run)
        assert cover(run) == "placed"
        exch.fire(key(b), 3, "89.9")  # 거래소 2(남은 A) · 원장 B 3
        assert asyncio.run(run._reconcile_shares_once()) is False
        assert run._share_mismatch, "몫 점검이 어느 몫이 나갔는지 못 가른다"
        _tidy_through_the_grace(run, clock)
        assert exch.stops[cover_key(a)][:2] == (Decimal("95.0"), 2), "🔴 남은 A 2 가 무방비"
        events = log.events()
        assert "live_uncovered_stop_withdrawn" not in events
        assert "live_uncovered_stop_resized" not in events

    def test_while_shares_disagree_a_stopless_open_share_is_not_owed(self) -> None:
        """몫 갈림 중 — 손절이 사라진 열린 몫 계약을 "열린 몫의 것" 으로 세면 남은 A 를 못 덮음."""
        run, exch, a, b = sui_case()
        ready(run)
        exch.fire(key(b), 3, "89.9")
        asyncio.run(run._reconcile_shares_once())
        assert run._share_mismatch
        assert cover(run) == "placed"
        assert exch.stops[cover_key(a)][:2] == (Decimal("95.0"), 2)

    def test_a_missing_open_share_stop_keeps_the_cover_until_it_is_back(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        clock = _clock(monkeypatch)
        run, exch, a, b = sui_case()
        log = ready(run)
        assert cover(run) == "placed"
        exch.size = 3  # 사람이 남은 A 2 를 닫았다
        exch.stops.pop(key(b))  # 그런데 B 손절이 목록에 없다 — 원장 셈을 아직 못 믿는다
        _tidy_through_the_grace(run, clock)
        assert cover_key(a) in exch.stops, "B 가 무방비인 동안 이중이 낫다"
        asyncio.run(run._guard_stop())  # B 손절이 돌아왔다
        assert key(b) in exch.stops
        _tidy_through_the_grace(run, clock)
        assert cover_key(a) not in exch.stops, "원장을 다시 믿으면 원장 밖 0 — 거둔다"
        assert "live_uncovered_stop_withdrawn" in log.events()


# ── 발견 2 — 키워도 근거를 넘지 않는다 ───────────────────────────────────────


class TestCoverNeverOutgrowsItsBasis:
    def test_a_later_gap_does_not_stack_on_the_existing_cover(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A 의 남은 2 를 덮은 뒤 B 손절이 빠졌다 — 틈 3 이어도 덮기는 2 를 안 넘는다."""
        clock = _clock(monkeypatch)
        run, exch, a, b = sui_case()
        ready(run)
        assert cover(run) == "placed"
        exch.stops.pop(key(b))
        clock[0] += lr.UNCOVERED_STOP_GRACE_S + 1
        assert cover(run) == "covered"
        assert exch.stops[cover_key(a)][1] == 2, "🔴 B 계약을 A 의 계획값 밑에 두지 않는다"


# ── 발견 3 — 지난 손절선 시장가 ─────────────────────────────────────────────


class TestBlownCloseIsCountedHonestly:
    def test_a_thrown_market_close_is_tried_again_on_the_next_reconcile(self) -> None:
        run, exch, a, _b = sui_case()
        exch.reject.add(cover_key(a))
        log = ready(run)
        tries: list[Any] = []

        async def boom(order: Any) -> Any:
            tries.append(order)
            raise RuntimeError("rate limited")

        exch.submit_order = boom  # type: ignore[method-assign]
        assert cover(run) == "failed"
        assert a.trade_id not in run._cover_sent_map(), "보낸 것이 없다 — 막지 않는다"
        assert cover(run) == "failed", "다음 대조가 4 분을 기다리지 않고 다시 한다"
        assert len(tries) == 2
        assert "live_uncovered_stop_failed" in log.events()

    def test_a_partly_filled_market_close_is_a_failure(self) -> None:
        run, exch, a, _b = sui_case()
        exch.reject.add(cover_key(a))
        log = ready(run)

        async def half(order: Any) -> Any:
            exch.orders.append(order)
            exch.size -= 1
            return SimpleNamespace(
                status=OrderStatus.PARTIALLY_FILLED,
                broker_order_id="c9",
                filled_quantity=Decimal(1),
                average_price=Decimal(94),
            )

        exch.submit_order = half  # type: ignore[method-assign]
        assert cover(run) == "failed", "2 계약 가운데 1 만 나갔다 — 닫혔다고 말하지 않는다"
        assert log.payload("live_uncovered_stop_failed")["left"] == 1
        assert a.trade_id not in run._cover_sent_map()

    def test_a_done_market_close_is_a_warning_not_a_failure(self) -> None:
        run, exch, a, _b = sui_case()
        exch.reject.add(cover_key(a))
        log = ready(run)
        assert cover(run) == "closed"
        events = log.events()
        assert "live_uncovered_stop_blown" in events
        assert "live_uncovered_stop_failed" not in events, "점검이 ⛔ 로 세지 않게"


# ── 발견 4 — 유령 근거 ─────────────────────────────────────────────────────


class TestGhostBasis:
    def test_a_liquidated_record_is_not_a_basis(self) -> None:
        """강제청산 · ADL 체결엔 우리 이름이 없다 — 이름 있는 체결로는 다 닫혔는지 못 센다."""
        run, exch, a, _b = sui_case()
        gone = record(a.trade_id, contracts=4, stop="95", outcome=Outcome.LIQUIDATED)
        run._session.ledger.replace(gone)
        ready(run)
        assert cover(run) == "no_basis"
        assert cover_key(a) not in exch.stops

    @pytest.mark.parametrize("readable", [False, True])
    def test_unreadable_stop_owners_blind_the_basis(self, readable: bool) -> None:
        run, exch, _a, _b = sui_case()
        exch.history.insert(
            0,
            {
                "text": "ao-999",
                "fill_price": "94",
                "size": "-2",
                "left": "0",
                "finish_as": "filled",
                "finish_time": str(CURSOR.timestamp()),
            },
        )

        async def owners(ids: list[str]) -> dict[str, str]:
            if not readable:
                raise RuntimeError("db down")
            del ids
            return {}

        run._store = cast("Any", SimpleNamespace(stop_owners=owners))
        log = ready(run)
        if readable:
            assert cover(run) == "placed", "주인을 읽었고 남의 것이다 — 근거 그대로"
        else:
            assert cover(run) == "no_basis", "주인을 모르는 발동 체결이 A 것일 수 있다"
            assert "주인" in log.payload("live_uncovered_stop_no_basis")["reason"]

    def test_a_rearmed_share_stop_is_written_down(self) -> None:
        """청산이 일부만 체결돼 다시 건 몫 손절 id — 재기동 뒤 발동 체결의 주인을 잇는 열쇠다."""
        run, exch, a, _b = two_shares()
        asyncio.run(run._guard_stop())
        notes: list[tuple[str, dict[str, Any]]] = []

        async def note(trade_id: str, **kw: Any) -> None:
            notes.append((trade_id, kw))

        async def half(order: Any) -> Any:
            # 첫 시장가는 1 만 · 그 자리 재시도는 0(IOC 가 호가를 못 만남) — 1 계약이 남는다.
            got = 0 if exch.closes else 1
            exch.closes.append(order.quantity)
            exch.size -= got
            return SimpleNamespace(
                status=OrderStatus.PARTIALLY_FILLED if got else OrderStatus.EXPIRED,
                broker_order_id=f"c{len(exch.closes)}",
                filled_quantity=Decimal(got),
                average_price=Decimal(110),
            )

        run._note_order = note  # type: ignore[method-assign]
        exch.submit_order = half  # type: ignore[method-assign]
        run._session.ledger.replace(closed(a))
        exit_once(run, a)
        rearmed = run._share_stop_ids[a.trade_id]
        assert exch.stops[key(a)][1] == 1, "남은 1 계약만 지키는 손절"
        assert any(
            trade == a.trade_id and kw.get("role") == "손절" and kw.get("order_id") == rearmed
            for trade, kw in notes
        ), notes


# ── 발견 6 — 감사 몫 합 · 혼자 남은 몫 ───────────────────────────────────────


class TestAuditCountsParkedShares:
    def test_a_parked_share_does_not_trip_the_share_size_audit(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """원장은 A 를 닫았고 청산은 대기 중(A 손절 살아 있음) — 거래소 5 = A 2 + B 3 은 맞다."""
        clock = _clock(monkeypatch)
        run, _exch, a, _b = two_shares()
        asyncio.run(run._guard_stop())
        run._session.ledger.replace(closed(a))
        run._exit_state()[0][a.trade_id] = a
        codes: list[str] = []
        for _ in range(3):
            codes = [f["code"] for f in asyncio.run(run._share_audit(5))]
            clock[0] += lr.ZERO_CONFIRM_SECONDS + 1
        assert "share_size_mismatch" not in codes
        assert not run._share_mismatch, (
            "몫 갈림으로 진입을 막지 않는다(원장을 못 믿는 판정과 안 꼬이게)"
        )
        # 짝 — 고치기 전 셈(미룬 몫을 빼고)은 같은 장면을 갈림으로 올렸다.
        old, _e, a2, _b2 = two_shares()
        asyncio.run(old._guard_stop())
        old._session.ledger.replace(closed(a2))
        codes = []
        for _ in range(3):
            codes = [f["code"] for f in old._share_size_findings(5)]
            clock[0] += lr.ZERO_CONFIRM_SECONDS + 1
        assert "share_size_mismatch" in codes

    def test_a_lone_share_short_read_is_not_deferred(self) -> None:
        """다른 몫이 없으면 미루지 않는다 — 다른 몫이 나간 탓일 수 없어 줄이기만 늦다."""
        run, exch, a, _b = two_shares(a_contracts=5)
        run._session.ledger.replace(closed(_b))
        asyncio.run(run._guard_stop())
        exch.size = 3  # A 5 가운데 3 만 보인다 · 다른 몫은 없다
        run._session.ledger.replace(closed(a))
        assert exit_once(run, a) is True
        assert exch.closes == [Decimal(3)] and exch.size == 0


# ── 발견 7 — 덮기 방향 ─────────────────────────────────────────────────────


def test_a_flipped_position_withdraws_the_cover_rather_than_resizing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clock = _clock(monkeypatch)
    run, exch, a, b = sui_case()
    log = ready(run)
    assert cover(run) == "placed"
    run._session.ledger.replace(closed(b))
    exch.stops.pop(key(b))
    exch.size = -1  # 숏 1 — 롱 덮기가 덮던 계약이 아니다
    _tidy_through_the_grace(run, clock)
    assert cover_key(a) not in exch.stops
    assert all(long for _k, _px, _n, long in exch.calls), "반대 방향 조건부를 걸지 않는다"
    assert "live_uncovered_stop_resized" not in log.events()


# ── 발견 8 — 덮기 값도 거래소 손절 자리(`_guard_price`)를 거친다 ──────────────


def test_the_cover_goes_where_the_guard_would_put_it() -> None:
    """close 매매법 기록의 덮기는 계획 손절(봉 마감 판정선)이 아니라 거래소 보호 손절 자리로 간다.

    "지금 선언은 전부 touch 라 값 차 0" 은 틀렸다 — 선언 94 가운데 close 가 4 다(12-07 실측).
    고치기 전에는 그 기록의 남은 계약을 계획 손절에 **닿기만 해도** 닫는 조건부로 덮었다(매매법보다
    이른 손절 · 절대 규칙 #4).
    """
    run, exch, a, _b = sui_case()

    def guard(held: Any) -> Decimal:
        del held
        return Decimal("93.37")

    run._session.guard_price = guard
    ready(run)
    assert cover(run) == "placed"
    assert exch.stops[cover_key(a)][0] == Decimal("93.3"), "보호 손절 · 눈금은 느슨한 쪽"


def test_deferring_waits_for_named_evidence_not_for_time_alone() -> None:
    """미룸 그대로 — 다른 몫이 있고 이름 있는 증거가 없으면 미룬다(혼자 남은 몫 좁힘만)."""
    run, exch, a, _b, log = b_fired_then_a_exits()
    assert exit_once(run, a) is False
    assert exch.closes == []
    assert "live_share_exit_short_deferred" in log.events()
