"""T1292 — 손익 감사가 거래소에 묻는 창 = 원장이 세는 창 (2026-12-10).

사건: 2026-12-09 22:58 KST WLD 판 `pnl_drift` "원장 +4.49 vs 거래소 +7.58 · 끝난 매매 5건".
원장은 판의 첫 매매부터 전부를 세는데 거래소에는 창 없이 물어 최근 30 일만 받았다 — 30 일
밖으로 나간 첫 매매(-3.09)가 거래소 쪽에서만 빠졌다. 부호까지 갈리면 `pnl_sign_split` →
`accounting_ok` 거짓 → 펀드 브레이크 원장이 움직인다.

지키는 것:

- 30 일 넘은 청산이 있는 판에서 거짓 `pnl_drift` · 거짓 `pnl_sign_split` 이 안 난다
  (창을 원장 첫 매매부터 준다).
- 같은 창 안의 진짜 갈림(부호 · 크기)은 여전히 잡는다.
- 거래소가 그 창을 다 못 준다고 밝히면 묻지 않고 "못 봄"(`pnl_unaudited`)으로 말한다 ·
  반쪽 실측을 안 남긴다.
- 재정렬 워터마크(`audit_since`)가 더 늦으면 그때부터 묻는다.
- Gate 클라이언트는 30 일 안 조각으로 `from` · `to` 를 둘 다 주고, 쪽이 차면 `offset` 으로
  넘기고, 경계에서 겹친 줄은 한 번만 낸다 · 쪽 상한을 넘으면 자르지 않고 예외다.
- Gate 어댑터는 창이 없으면 예전 길(최근 `limit` 줄) · 바이낸스는 받은 것을 창으로 거르기만 한다.
"""

from __future__ import annotations

from dataclasses import replace as dc_replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from typing import Any, cast

import httpx
import pytest

from updown.common.domain.instrument import AssetType, Currency, Instrument, Market
from updown.execution.binance_paper import BinancePaperAdapter
from updown.execution.gate_paper import GatePaperAdapter
from updown.marketdata.binance.trade_client import BinanceTradeClient
from updown.marketdata.gate.trade_client import (
    CLOSE_PAGE,
    CLOSE_PAGES_MAX,
    CLOSE_SLICE_S,
    GateApiError,
    GateTradeClient,
)
from updown.orchestration.walkforward.ledger import (
    Actor,
    Direction,
    Funding,
    Ledger,
    Outcome,
    TradeRecord,
    member_pnl,
)
from updown.orchestration.walkforward.live_runner import LiveRunner

WLD = Instrument(Market.GATE, "WLD_USDT", "WLD 무기한", AssetType.COIN, Currency.USD)
RUN_KEY = "live1a8c0cc4"
TAG = RUN_KEY[-6:]
NOW = datetime.now(UTC)


def _hush(*args: Any, **kwargs: Any) -> None:
    del args, kwargs


def trade(trade_id: str, *, days_ago: float, exit_: str, held_h: float = 6) -> TradeRecord:
    """닫힌 매매 하나 — 증거금 100 · 진입 100 · 청산 `exit_` (멤버 원장이라 손익 = `member_pnl`)."""
    closed_at = NOW - timedelta(days=days_ago)
    opened_at = closed_at - timedelta(hours=held_h)
    base = TradeRecord(
        trade_id=trade_id,
        playbook="leg@0.1.0",
        actor=Actor.SYSTEM,
        placed_at=opened_at,
        entry=Decimal(100),
        planned_stop=Decimal(90),
        planned_first=Decimal(110),
        planned_target=Decimal(110),
        direction=Direction.LONG,
        outcome=Outcome.OPEN,
        contracts=1,
    )
    base = dc_replace(base, opened_at=opened_at, margin_used=Decimal(100))
    return base.closed(at=closed_at, price=Decimal(exit_), outcome=Outcome.SIGNAL_EXIT)


def row_of(record: TradeRecord, pnl: Decimal | None = None) -> dict[str, str]:
    """그 매매의 거래소 청산 행 — 내 판 표식 · 청산 시각 · 손익(주지 않으면 원장과 같은 값)."""
    assert record.closed_at is not None
    return {
        "time": str(record.closed_at.timestamp()),
        "pnl": str(member_pnl(record) if pnl is None else pnl),
        "text": f"t-{TAG}-{record.trade_id[:8]}-cl-0",
    }


class FakeGate:
    """Gate 청산 이력 흉내 — 창이 없으면 최근 30 일만(실측) · 창을 주면 그 안 전부."""

    close_history_reach = timedelta(days=175)

    def __init__(self, rows: list[dict[str, str]], *, honor_window: bool = True) -> None:
        self.rows = rows
        self.honor_window = honor_window
        self.asked: list[tuple[datetime | None, datetime | None]] = []

    async def position_closes(
        self,
        instrument: Instrument,
        limit: int = 30,
        *,
        since: datetime | None = None,
        until: datetime | None = None,
    ) -> list[dict[str, str]]:
        del instrument, limit
        self.asked.append((since, until))
        if since is None or not self.honor_window:
            lo = (datetime.now(UTC) - timedelta(days=30)).timestamp()
            return [r for r in self.rows if float(r["time"]) >= lo]
        hi = until.timestamp() if until is not None else float("inf")
        return [r for r in self.rows if since.timestamp() <= float(r["time"]) <= hi]


class _Runner(LiveRunner):
    """손익 감사만 도는 러너 — 원장 · 가짜 거래소 · 세션 값 몇 개만 붙인다."""

    def __init__(self, exch: Any, records: list[TradeRecord]) -> None:
        ledger = Ledger(funding=Funding.WALLET, refill=False, seed_cash=Decimal(1000))
        for item in records:
            ledger.add(item)
        self._orders = exch
        self._session = cast(
            "Any",
            SimpleNamespace(
                instrument=WLD,
                ledger=ledger,
                playbooks=(),
                audit_since=None,
                realized_anchor=Decimal(0),
                verified_realized=None,
            ),
        )
        self._run_key = RUN_KEY
        self._last_pnl_at = float("-inf")
        self._pnl_findings = None
        self._log = cast("Any", SimpleNamespace(error=_hush, info=_hush, warning=_hush))


async def audit(run: _Runner) -> list[dict[str, str]]:
    run._last_pnl_at = float("-inf")  # pyright: ignore[reportPrivateUsage]
    return await run._pnl_audit()  # pyright: ignore[reportPrivateUsage]


def codes(found: list[dict[str, str]]) -> list[str]:
    return [item["code"] for item in found]


def wld_like() -> list[TradeRecord]:
    """WLD 꼴 — 30 일 넘은 첫 매매가 손실, 그 뒤 매매들이 이익."""
    return [
        trade("a1111111aaaa", days_ago=30.1, exit_="97"),  # 30 일 밖으로 막 나간 손실
        trade("b2222222bbbb", days_ago=25, exit_="104"),
        trade("c3333333cccc", days_ago=5, exit_="103"),
    ]


class TestTheOldWindowWasTheCause:
    """창 없이 물으면(예전 · 거래소 기본 30 일) 30 일 넘은 매매가 거래소 쪽에서만 빠진다."""

    async def test_without_a_window_the_audit_drifts(self) -> None:
        records = wld_like()
        exch = FakeGate([row_of(r) for r in records], honor_window=False)
        found = await audit(_Runner(exch, records))
        assert codes(found) == ["pnl_drift"], "예전 꼴을 흉내 내면 WLD 와 같은 거짓 경보가 난다"

    async def test_without_a_window_the_sign_can_split(self) -> None:
        records = [
            trade("a1111111aaaa", days_ago=40, exit_="112"),  # 오래된 큰 이익
            trade("b2222222bbbb", days_ago=3, exit_="98"),  # 최근 작은 손실
        ]
        exch = FakeGate([row_of(r) for r in records], honor_window=False)
        found = await audit(_Runner(exch, records))
        assert codes(found) == ["pnl_sign_split"]


class TestSameWindowBothSides:
    async def test_an_old_close_does_not_raise_a_false_drift(self) -> None:
        records = wld_like()
        exch = FakeGate([row_of(r) for r in records])
        run = _Runner(exch, records)
        assert await audit(run) == []
        since, until = exch.asked[0]
        first_open = min(r.opened_at for r in records if r.opened_at is not None)
        assert since == first_open - timedelta(hours=1), "원장 첫 매매(진입)부터 묻는다"
        assert until is not None and abs((until - datetime.now(UTC)).total_seconds()) < 60
        mine = run._session.ledger.realized_cash  # pyright: ignore[reportPrivateUsage]
        assert run._session.verified_realized == mine, "거래소 실측도 같은 매매 전부"  # pyright: ignore[reportPrivateUsage]

    async def test_an_old_close_does_not_raise_a_false_sign_split(self) -> None:
        records = [
            trade("a1111111aaaa", days_ago=40, exit_="112"),
            trade("b2222222bbbb", days_ago=3, exit_="98"),
        ]
        exch = FakeGate([row_of(r) for r in records])
        assert await audit(_Runner(exch, records)) == []

    async def test_a_real_sign_split_inside_the_window_is_still_caught(self) -> None:
        records = [
            trade("a1111111aaaa", days_ago=40, exit_="104"),
            trade("b2222222bbbb", days_ago=3, exit_="103"),
        ]
        # 거래소는 최근 매매가 크게 졌다고 말한다 — 원장은 이겼다고 센다(진짜 회계 갈림)
        rows = [row_of(records[0]), row_of(records[1], pnl=Decimal(-20))]
        found = await audit(_Runner(FakeGate(rows), records))
        assert codes(found) == ["pnl_sign_split"]

    async def test_a_real_drift_inside_the_window_is_still_caught(self) -> None:
        records = [
            trade("a1111111aaaa", days_ago=40, exit_="104"),
            trade("b2222222bbbb", days_ago=3, exit_="106"),
        ]
        rows = [row_of(records[0]), row_of(records[1], pnl=Decimal(20))]
        found = await audit(_Runner(FakeGate(rows), records))
        assert codes(found) == ["pnl_drift"]

    async def test_the_resync_watermark_moves_the_start(self) -> None:
        records = wld_like()
        exch = FakeGate([row_of(r) for r in records])
        run = _Runner(exch, records)
        mark = NOW - timedelta(days=10)
        run._session.audit_since = mark  # pyright: ignore[reportPrivateUsage]
        # 재정렬 때 실현 = 그때까지 닫힌 두 건(앞 두 매매)의 합
        run._session.realized_anchor = member_pnl(records[0]) + member_pnl(records[1])  # pyright: ignore[reportPrivateUsage]
        assert await audit(run) == []
        assert exch.asked[0][0] == mark


class TestBeyondReachIsUnseen:
    async def test_it_says_unseen_and_does_not_ask(self) -> None:
        records = [
            trade("a1111111aaaa", days_ago=200, exit_="112"),
            trade("b2222222bbbb", days_ago=3, exit_="98"),
        ]
        exch = FakeGate([row_of(r) for r in records])
        run = _Runner(exch, records)
        run._session.verified_realized = Decimal(7)  # pyright: ignore[reportPrivateUsage]
        found = await audit(run)
        assert codes(found) == ["pnl_unaudited"]
        assert found[0]["level"] == "warn" and "못 봄" in found[0]["detail"]
        assert exch.asked == [], "다 못 줄 창은 묻지도 않는다"
        assert run._session.verified_realized is None, "반쪽 실측을 펀드가 쓰지 않게"  # pyright: ignore[reportPrivateUsage]

    async def test_an_adapter_without_a_reach_is_asked_as_before(self) -> None:
        """창을 다 채운다고 안 밝힌 어댑터(바이낸스 · 주식 모의)는 예전처럼 받은 것만 댄다."""
        records = [
            trade("a1111111aaaa", days_ago=200, exit_="104"),
            trade("b2222222bbbb", days_ago=3, exit_="106"),
        ]

        class NoReach(FakeGate):
            close_history_reach = None  # type: ignore[assignment]

        exch = NoReach([row_of(r) for r in records])
        assert await audit(_Runner(exch, records)) == []
        assert len(exch.asked) == 1


# ── Gate 클라이언트 · 어댑터 ──────────────────────────────────────────


Pages = dict[tuple[str, str, str], list[dict[str, Any]]]


def _client(pages: Pages) -> tuple[GateTradeClient, list[httpx.Request]]:
    """(from, to, offset) → 응답 행. 없는 키는 빈 배열."""
    seen: list[httpx.Request] = []

    def handle(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        p = request.url.params
        return httpx.Response(200, json=pages.get((p["from"], p["to"], p["offset"]), []))

    return GateTradeClient("k", "s", transport=httpx.MockTransport(handle)), seen


class TestGateClientSlicesTheWindow:
    async def test_sixty_days_are_asked_in_slices_with_both_ends(self) -> None:
        since, until = 1_700_000_000, 1_700_000_000 + 60 * 86400
        client, seen = _client({})
        try:
            await client.position_closes_between("WLD_USDT", since=since, until=until)
        finally:
            await client.aclose()
        spans = [(int(r.url.params["from"]), int(r.url.params["to"])) for r in seen]
        assert len(seen) == 3
        assert spans[0][0] == since and spans[-1][1] == until
        assert all(b - a <= CLOSE_SLICE_S for a, b in spans), "한 번에 30 일 안"
        joined = all(spans[i][1] == spans[i + 1][0] for i in range(len(spans) - 1))
        assert joined, "빈틈 없이 잇는다"
        assert {r.url.params["contract"] for r in seen} == {"WLD_USDT"}

    async def test_a_full_page_turns_and_boundary_rows_count_once(self) -> None:
        since = 1_700_000_000
        mid, until = since + CLOSE_SLICE_S, since + CLOSE_SLICE_S + 86400
        full = [{"time": str(since + i), "text": f"t-{i}", "pnl": "1"} for i in range(CLOSE_PAGE)]
        edge = {"time": str(mid), "text": "t-edge", "pnl": "2"}
        pages = {
            (str(since), str(mid), "0"): full,
            (str(since), str(mid), str(CLOSE_PAGE)): [edge],
            (str(mid), str(until), "0"): [edge],  # 경계 줄이 두 조각에 다 온다
        }
        client, seen = _client(pages)
        try:
            rows = await client.position_closes_between("WLD_USDT", since=since, until=until)
        finally:
            await client.aclose()
        assert len(rows) == CLOSE_PAGE + 1
        assert [r.url.params["offset"] for r in seen] == ["0", str(CLOSE_PAGE), "0"]

    async def test_too_many_pages_is_an_error_not_a_cut(self) -> None:
        since, until = 1_700_000_000, 1_700_000_000 + 86400
        full = [{"time": str(since), "text": "t", "pnl": str(i)} for i in range(CLOSE_PAGE)]

        def handle(request: httpx.Request) -> httpx.Response:
            off = int(request.url.params["offset"])
            return httpx.Response(200, json=[{**r, "pnl": f"{off}-{r['pnl']}"} for r in full])

        client = GateTradeClient("k", "s", transport=httpx.MockTransport(handle))
        try:
            with pytest.raises(GateApiError, match="덜 받은 채로"):
                await client.position_closes_between("WLD_USDT", since=since, until=until)
        finally:
            await client.aclose()
        assert CLOSE_PAGES_MAX > 1


class _Trade:
    is_testnet = True
    is_live = False

    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []

    async def position_closes(self, contract: str, *, limit: int = 30) -> list[dict[str, Any]]:
        self.calls.append(("recent", {"contract": contract, "limit": limit}))
        return [{"time": "1", "pnl": "1"}]

    async def position_closes_between(
        self, contract: str, *, since: int, until: int
    ) -> list[dict[str, Any]]:
        self.calls.append(("between", {"contract": contract, "since": since, "until": until}))
        return [{"time": "2", "pnl": "2"}]


class TestGateAdapter:
    async def test_without_a_window_it_is_the_old_call(self) -> None:
        trade_client = _Trade()
        adapter = GatePaperAdapter(cast("Any", trade_client), cast("Any", None))
        rows = await adapter.position_closes(WLD)
        assert trade_client.calls == [("recent", {"contract": "WLD_USDT", "limit": 30})]
        assert rows[0]["pnl"] == "1"

    async def test_a_window_asks_for_everything_in_it(self) -> None:
        trade_client = _Trade()
        adapter = GatePaperAdapter(cast("Any", trade_client), cast("Any", None))
        since = datetime(2026, 11, 6, 12, tzinfo=UTC)
        until = datetime(2026, 12, 10, tzinfo=UTC)
        await adapter.position_closes(WLD, since=since, until=until)
        assert trade_client.calls == [
            (
                "between",
                {
                    "contract": "WLD_USDT",
                    "since": int(since.timestamp()),
                    "until": int(until.timestamp()) + 1,
                },
            )
        ]
        assert adapter.close_history_reach == timedelta(days=175)


class TestBinanceOnlyFilters:
    async def test_the_window_filters_what_came_back(self) -> None:
        client = BinanceTradeClient("k", "s")
        asked: list[dict[str, str]] = []

        async def fake_request(method: str, path: str, params: dict[str, str]) -> Any:
            del method, path
            asked.append(params)
            return [
                {"time": "1700000000000", "income": "-1", "info": "a"},
                {"time": "1700000500000", "income": "2", "info": "b"},
            ]

        client._request = fake_request  # type: ignore[method-assign]  # pyright: ignore[reportPrivateUsage,reportAttributeAccessIssue]
        rows = await client.position_closes("BTCUSDT", since=1_700_000_100)
        assert [r["pnl"] for r in rows] == ["2"]
        assert "startTime" not in asked[0], "거래소에 묻는 것은 예전 그대로"
        assert len(await client.position_closes("BTCUSDT")) == 2

    async def test_the_adapter_does_not_claim_a_reach(self) -> None:
        assert not hasattr(BinancePaperAdapter, "close_history_reach")
