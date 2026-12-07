"""배포 전 그림자 판(T1180) — 거래소에 아무것도 안 나가나 · 관찰 전용으로 뜨나 · 재료를 남기나.

이중 잠금을 층마다 못 박는다:
1. 설정 — 그림자 모드는 실계좌 환경 · 실주문 스위치 · 실계좌 키 · 상태 파일 없음과 못 뜬다
2. 게이트 — 그림자 모드의 `order_adapter` 는 쓰기 거부 클라이언트를 단 어댑터 하나뿐 ·
   실계좌 어댑터는 `APP_ENV=live` 가 아니면 안 만들어진다
3. 클라이언트 — 쓰기(주문 · 배율 · 손절 · 청산 · 취소)는 HTTP 를 안 보내고 예외 · 계좌 GET 은
   상태 파일 · 공개 GET 은 서명 없이
4. 러너 — 그림자 판은 처음부터 관찰 전용 · 냈을 진입을 사건으로 · 막힌 후보를 자기 DB 에
5. 기동 — 키 없이도 그림자 판을 되살린다(그림자가 아니면 예전처럼 안 되살린다)
"""

import ast
import inspect
import json
import types
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import httpx
import pytest

from updown.common.config import AppEnv, ConfigurationError, load_settings
from updown.common.http.outbound import NO_RETRY, Outbound
from updown.execution import gateway
from updown.marketdata.gate.shadow_client import ShadowTradeClient, ShadowWriteRefusedError

SRC = Path(__file__).resolve().parent.parent / "src" / "updown"


@pytest.fixture
def state(tmp_path: Path) -> Path:
    """그림자 상태 파일 — 실계좌 스냅샷 꼴."""
    path = tmp_path / "state.json"
    path.write_text(
        json.dumps(
            {
                "account": {"total": "941.99", "available": "800.00", "unrealised_pnl": "1.0"},
                "positions": [{"contract": "FIL_USDT", "size": -19670, "entry_price": "0.4906"}],
            }
        ),
        encoding="utf-8",
    )
    return path


@pytest.fixture
def shadow_env(monkeypatch: pytest.MonkeyPatch, state: Path) -> Path:
    """그림자 프로세스 환경 — 키 없음 · dev."""
    for name in ("GATE_API_KEY", "GATE_API_SECRET", "LIVE_ORDERS", "STOCK_LIVE_ORDERS"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("APP_ENV", "dev")
    monkeypatch.setenv("DATABASE_URL", "postgresql+psycopg://u:p@localhost:5433/updown_shadow")
    monkeypatch.setenv("REDIS_URL", "redis://localhost:6380/7")
    monkeypatch.setenv("SHADOW_MODE", "1")
    monkeypatch.setenv("SHADOW_STATE_PATH", str(state))
    gateway._ORDER_ADAPTERS.clear()  # pyright: ignore[reportPrivateUsage]
    return state


class _NoNetwork(httpx.AsyncBaseTransport):
    """보내면 시험이 실패하는 전송 — 쓰기가 HTTP 까지 갔는지 잡는다."""

    def __init__(self) -> None:
        self.seen: list[httpx.Request] = []

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        self.seen.append(request)
        return httpx.Response(500, json={"label": "should_not_be_sent"})


class _PublicOnly(httpx.AsyncBaseTransport):
    """공개 GET 만 받는 전송 — 서명 헤더가 있으면 실패."""

    def __init__(self) -> None:
        self.seen: list[httpx.Request] = []

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        self.seen.append(request)
        assert request.method == "GET"
        assert "KEY" not in request.headers and "SIGN" not in request.headers
        return httpx.Response(200, json={"name": "BTC_USDT", "quanto_multiplier": "0.0001"})


def _client(state: Path, transport: httpx.AsyncBaseTransport) -> ShadowTradeClient:
    public = Outbound(
        "GATE",
        base_url="https://api.gateio.ws/api/v4",
        timeout=5,
        policy=NO_RETRY,
        transport=transport,
    )
    return ShadowTradeClient(state, public=public)


# ── 1. 설정 ──────────────────────────────────────────────────────────


class TestSettingsLock:
    def test_shadow_in_dev_without_keys_loads(self, shadow_env: Path) -> None:
        settings = load_settings()
        assert settings.shadow_mode and settings.app_env is AppEnv.DEV
        assert settings.shadow_state_path == shadow_env

    @pytest.mark.parametrize(
        ("name", "value"),
        [
            ("APP_ENV", "live"),
            ("LIVE_ORDERS", "1"),
            ("STOCK_LIVE_ORDERS", "1"),
            ("GATE_API_KEY", "k"),
            ("GATE_API_SECRET", "s"),
        ],
    )
    @pytest.mark.usefixtures("shadow_env")
    def test_shadow_refuses_order_settings(
        self, monkeypatch: pytest.MonkeyPatch, name: str, value: str
    ) -> None:
        monkeypatch.setenv(name, value)
        with pytest.raises(ConfigurationError):
            load_settings()

    @pytest.mark.usefixtures("shadow_env")
    def test_shadow_needs_a_state_file(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("SHADOW_STATE_PATH", "")
        with pytest.raises(ConfigurationError):
            load_settings()


# ── 2. 게이트 ────────────────────────────────────────────────────────


class TestGateway:
    def test_live_adapter_is_never_built_outside_live(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """그림자가 dev 로 뜨는 한 실계좌 어댑터는 구조적으로 못 만든다(키 · 스위치가 있어도)."""
        monkeypatch.setenv("APP_ENV", "dev")
        monkeypatch.setenv("DATABASE_URL", "postgresql+psycopg://u:p@h:1/d")
        monkeypatch.setenv("REDIS_URL", "redis://h:1/7")
        monkeypatch.setenv("LIVE_ORDERS", "1")
        monkeypatch.setenv("GATE_API_KEY", "k")
        monkeypatch.setenv("GATE_API_SECRET", "s")
        monkeypatch.delenv("SHADOW_MODE", raising=False)
        with pytest.raises(gateway.LiveOrderBlockedError):
            gateway.live_adapter(object())

    @pytest.mark.usefixtures("shadow_env")
    def test_shadow_order_adapter_wraps_the_refusing_client(self) -> None:
        from updown.common.domain.instrument import Market
        from updown.execution.gate_paper import GatePaperAdapter
        from updown.marketdata.provider import MarketDataProvider

        quotes = MarketDataProvider().adapter_for(Market.GATE)
        adapter = gateway.order_adapter(quotes, user_id="shadow")
        assert isinstance(adapter, GatePaperAdapter)
        assert isinstance(adapter._trade, ShadowTradeClient)  # pyright: ignore[reportPrivateUsage]
        # 같은 프로세스에서는 같은 어댑터(연결 풀) — 실계좌 캐시 칸과 섞이지 않는다.
        assert gateway.order_adapter(quotes, user_id="other") is adapter

    def test_shadow_adapter_refuses_live_process(
        self, shadow_env: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(
            "updown.common.config.load_settings",
            lambda: types.SimpleNamespace(app_env=AppEnv.LIVE),
        )
        with pytest.raises(gateway.LiveOrderBlockedError):
            gateway.shadow_adapter(object(), shadow_env)

    def test_only_the_gateway_imports_the_shadow_client(self) -> None:
        """절대 규칙 #0 — 그림자 클라이언트를 만드는 곳은 게이트 하나(정적 검사)."""
        holders: list[str] = []
        for path in SRC.rglob("*.py"):
            tree = ast.parse(path.read_text(encoding="utf-8"))
            for node in ast.walk(tree):
                if (
                    isinstance(node, ast.ImportFrom)
                    and node.module == "updown.marketdata.gate.shadow_client"
                ):
                    holders.append(str(path.relative_to(SRC)))
        assert holders == ["execution/gateway.py"]
        # 다른 import 꼴(`import a.b.shadow_client` · `from a.b import shadow_client`)로도 못 쥔다.
        named = sorted(
            str(path.relative_to(SRC))
            for path in SRC.rglob("*.py")
            if "ShadowTradeClient" in path.read_text(encoding="utf-8")
        )
        assert named == ["execution/gateway.py", "marketdata/gate/shadow_client.py"]

    @pytest.mark.usefixtures("shadow_env")
    def test_testnet_keys_do_not_open_a_testnet_path(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """테스트넷 키가 환경에 있어도 그림자의 주문 어댑터는 쓰기 거부 하나다."""
        from updown.common.domain.instrument import Market
        from updown.marketdata.provider import MarketDataProvider

        for name in ("GATE_TESTNET_API_KEY", "GATE_TESTNET_API_SECRET"):
            monkeypatch.setenv(name, "x")
        called: list[str] = []

        def other_builder(_quotes: object) -> None:
            called.append("testnet 또는 실계좌")

        monkeypatch.setattr(gateway, "paper_adapter", other_builder)
        monkeypatch.setattr(gateway, "live_adapter", other_builder)
        adapter: Any = gateway.order_adapter(
            MarketDataProvider().adapter_for(Market.GATE), user_id="u"
        )
        assert isinstance(adapter._trade, ShadowTradeClient)
        assert called == []

    @pytest.mark.usefixtures("shadow_env")
    def test_non_gate_quotes_get_no_adapter_in_shadow(self) -> None:
        """그림자는 Gate 만 맞댄다 — 다른 거래소 조회 어댑터로는 주문 어댑터가 안 만들어진다."""
        with pytest.raises(TypeError):
            gateway.order_adapter(object(), user_id="u")

    @pytest.mark.usefixtures("shadow_env")
    def test_engine_leg_adapter_is_the_local_sim_in_shadow(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        """엔진 다리의 주문 어댑터는 그림자에서 로컬 모의다(실계좌 문이 닫혀 있다)."""
        made: list[str] = []

        def order(*_args: object, **_kwargs: object) -> None:
            made.append("order")

        def sim(*_args: object, **_kwargs: object) -> None:
            made.append("sim")

        monkeypatch.setattr(gateway, "order_adapter", order)
        monkeypatch.setattr(gateway, "sim_adapter", sim)
        gateway.engine_order_adapter(object(), user_id="u", sim_state=tmp_path / "sim.json")
        assert made == ["sim"]

    def test_testnet_and_live_builders_are_called_only_inside_the_gateway(self) -> None:
        """테스트넷 · 실계좌 어댑터를 만드는 함수는 게이트 안에서만 불린다."""
        callers: list[str] = []
        for path in SRC.rglob("*.py"):
            tree = ast.parse(path.read_text(encoding="utf-8"))
            for node in ast.walk(tree):
                if not isinstance(node, ast.Call):
                    continue
                func = node.func
                name = func.id if isinstance(func, ast.Name) else getattr(func, "attr", "")
                if name in ("paper_adapter", "live_adapter", "shadow_adapter"):
                    callers.append(str(path.relative_to(SRC)))
        assert set(callers) == {"execution/gateway.py"}


# ── 3. 클라이언트 ────────────────────────────────────────────────────


class TestShadowClient:
    async def test_every_write_is_refused_without_sending(self, state: Path) -> None:
        net = _NoNetwork()
        client = _client(state, net)
        for call in (
            client.set_leverage("BTC_USDT", Decimal(6)),
            client.cancel_order("123"),
            client.close_position("BTC_USDT", idempotency_key="t-x"),
            client.cancel_stop("9"),
        ):
            with pytest.raises(ShadowWriteRefusedError):
                await call
        with pytest.raises(ShadowWriteRefusedError):
            await client._request("POST", "/futures/usdt/orders", body={"size": 1})  # pyright: ignore[reportPrivateUsage]
        assert client.refused == 5
        assert net.seen == []

    async def test_account_reads_come_from_the_state_file(self, state: Path) -> None:
        client = _client(state, _NoNetwork())
        assert (await client.get_account())["total"] == "941.99"
        positions = await client.get_positions()
        assert positions[0]["contract"] == "FIL_USDT"
        assert (await client.get_position("BTC_USDT"))["size"] == 0
        assert await client.list_orders("BTC_USDT") == []
        assert await client.find_order("t-abc") is None

    async def test_state_file_changes_are_picked_up(self, state: Path) -> None:
        client = _client(state, _NoNetwork())
        assert (await client.get_account())["total"] == "941.99"
        body = json.loads(state.read_text())
        body["account"]["total"] = "900.00"
        state.write_text(json.dumps(body))
        import os

        os.utime(state, (1, 1))  # mtime 을 확실히 바꾼다
        assert (await client.get_account())["total"] == "900.00"

    async def test_public_reads_go_unsigned(self, state: Path) -> None:
        net = _PublicOnly()
        client = _client(state, net)
        found = await client._request("GET", "/futures/usdt/contracts/BTC_USDT")  # pyright: ignore[reportPrivateUsage]
        assert isinstance(found, dict) and found["name"] == "BTC_USDT"
        assert len(net.seen) == 1

    async def test_open_stops_from_the_snapshot_let_the_runner_adopt(self, state: Path) -> None:
        body = json.loads(state.read_text())
        body["price_orders"] = [{"id": 9, "initial": {"contract": "FIL_USDT", "size": 0}}]
        body["open_orders"] = [{"id": 8, "contract": "FIL_USDT", "size": 19670}]
        state.write_text(json.dumps(body))
        client = _client(state, _NoNetwork())
        stops = await client.list_stops("FIL_USDT")
        assert [s["id"] for s in stops] == [9]
        assert await client.list_stops("BTC_USDT") == []
        assert [o["id"] for o in await client.list_orders("FIL_USDT")] == [8]
        assert await client.list_orders("FIL_USDT", "finished") == []

    async def test_unknown_reads_are_not_invented(self, state: Path) -> None:
        from updown.marketdata.gate.client import GateApiError

        client = _client(state, _NoNetwork())
        with pytest.raises(GateApiError):
            await client._request("GET", "/wallet/withdrawals")  # pyright: ignore[reportPrivateUsage]

    def test_missing_state_file_stops(self, tmp_path: Path) -> None:
        with pytest.raises(FileNotFoundError):
            ShadowTradeClient(tmp_path / "none.json")


# ── 4. 러너 ──────────────────────────────────────────────────────────


class _Log:
    def __init__(self) -> None:
        self.lines: list[tuple[str, dict[str, Any]]] = []

    def info(self, event: str, *, payload: dict[str, Any]) -> None:
        self.lines.append((event, payload))

    warning = info
    error = info


def _record(trade_id: str) -> Any:
    from updown.orchestration.walkforward.ledger import Actor, Outcome, TradeRecord

    return TradeRecord(
        outcome=Outcome.OPEN,
        trade_id=trade_id,
        playbook="leg_a@0.1.0",
        actor=Actor.SYSTEM,
        placed_at=datetime(2026, 12, 4, 11, tzinfo=UTC),
        entry=Decimal("100"),
        opened_at=datetime(2026, 12, 4, 11, tzinfo=UTC),
        planned_stop=Decimal("98"),
    )


class TestRunner:
    def _runner(self, *, shadow: bool) -> Any:
        from updown.orchestration.walkforward.live_runner import LiveRunner

        log = _Log()
        fake = types.SimpleNamespace(
            observe_only=True,
            shadow=shadow,
            _log=log,
            _session=types.SimpleNamespace(ledger=types.SimpleNamespace(records=[_record("t1")])),
        )
        fake._note_shadow_entries = types.MethodType(LiveRunner._note_shadow_entries, fake)  # pyright: ignore[reportPrivateUsage]
        fake._shadow_inherited = types.MethodType(LiveRunner._shadow_inherited, fake)  # pyright: ignore[reportPrivateUsage]
        return fake

    async def test_shadow_runner_notes_paper_entries_once_and_sends_nothing(self) -> None:
        from updown.orchestration.walkforward.live_runner import LiveRunner

        fake = self._runner(shadow=True)
        await LiveRunner._place(fake)  # pyright: ignore[reportPrivateUsage]
        await LiveRunner._place(fake)  # pyright: ignore[reportPrivateUsage]
        noted = [p for e, p in fake._log.lines if e == "shadow_paper_entry"]
        assert len(noted) == 1 and noted[0]["trade_id"] == "t1" and noted[0]["stop"] == "98"

    async def test_adopted_holdings_are_not_paper_entries(self) -> None:
        from updown.orchestration.walkforward.live_runner import LiveRunner

        fake = self._runner(shadow=True)
        fake.placed = {"t1": {"order_id": "adopted", "status": "adopted"}}
        await LiveRunner._place(fake)  # pyright: ignore[reportPrivateUsage]
        assert [e for e, _ in fake._log.lines if e == "shadow_paper_entry"] == []

    async def test_emergency_observe_only_stays_silent(self) -> None:
        from updown.orchestration.walkforward.live_runner import LiveRunner

        fake = self._runner(shadow=False)
        await LiveRunner._place(fake)  # pyright: ignore[reportPrivateUsage]
        assert fake._log.lines == []

    async def test_shadow_runner_writes_blocked_candidates_to_its_own_store(self) -> None:
        from updown.orchestration.walkforward.live_runner import LiveRunner

        written: list[str] = []

        class _Store:
            async def note_event(self, kind: str, body: dict[str, Any], *, level: object) -> None:
                del body, level
                written.append(kind)

        item = types.SimpleNamespace(seq=1, as_row=lambda: {"code": "gate:x", "leg": "a"})

        def since(_noted: int) -> list[Any]:
            return [item]

        for shadow, expected in ((True, ["session_candidate_blocked"]), (False, [])):
            written.clear()
            fake: Any = types.SimpleNamespace(
                _store=_Store(),
                observe_only=True,
                shadow=shadow,
                _blocked_noted=0,
                _session=types.SimpleNamespace(blocked_since=since),
                _log=_Log(),
                instrument=types.SimpleNamespace(market=types.SimpleNamespace(value="GATE")),
                _run_key="liveX",
                _born_at=datetime(2026, 12, 4, tzinfo=UTC),
            )
            await LiveRunner._note_blocked_candidates(fake)  # pyright: ignore[reportPrivateUsage]
            assert written == expected

    def test_live_start_puts_every_shadow_run_in_observe_only(self) -> None:
        from updown.apps.api import walkforward as wf

        source = inspect.getsource(wf._live_start)  # pyright: ignore[reportPrivateUsage]
        assert "runner.shadow = load_app_settings().shadow_mode" in source
        assert "runner.observe_only = watching or runner.shadow" in source

    async def test_paper_exit_of_a_seeded_trade_is_noted_once(self) -> None:
        """심은 매매를 원장이 닫으면(마감 청산) 청산을 한 번 남긴다 — 보유 봉 수를 맞대는 증거."""
        from updown.orchestration.walkforward.ledger import Outcome
        from updown.orchestration.walkforward.live_runner import LiveRunner

        fake = self._runner(shadow=True)
        fake._revived_open = frozenset({"t1"})
        await LiveRunner._place(fake)  # pyright: ignore[reportPrivateUsage]
        done = fake._session.ledger.records[0].closed(
            at=datetime(2026, 12, 7, tzinfo=UTC), price=Decimal("101"), outcome=Outcome.TIME_EXIT
        )
        fake._session.ledger.records = [done]
        await LiveRunner._place(fake)  # pyright: ignore[reportPrivateUsage]
        await LiveRunner._place(fake)  # pyright: ignore[reportPrivateUsage]
        exits = [p for e, p in fake._log.lines if e == "shadow_paper_exit"]
        assert [e for e, _ in fake._log.lines if e == "shadow_paper_entry"] == []
        assert len(exits) == 1 and exits[0]["inherited"] is True
        assert exits[0]["outcome"] == Outcome.TIME_EXIT.value and exits[0]["exit"] == "101"


# ── 4-1. 심은 매매 · 종이 매매와 거래소 쓰기 길(T1180 §11) ───────────────


def _seeded(state: Path, *, shadow: bool) -> tuple[Any, ShadowTradeClient, _NoNetwork]:
    """진짜 러너 · 진짜 세션 · 그림자 클라이언트를 단 페이퍼 어댑터 — 심은 열린 매매 하나를 든다.

    상태 파일(실계좌 스냅샷 꼴)에 BTC 3 계약 롱 · 걸린 손절 하나가 있고, 원장에는 같은 매매가
    되살린 기록(`_revived_open`)으로 있다 — `shadow_seed.py` 가 심은 뒤 판이 뜬 모양.
    """
    from collections.abc import Sequence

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
    from updown.marketdata.provider import MarketDataProvider
    from updown.orchestration.walkforward import Ledger, Session
    from updown.orchestration.walkforward.ledger import Actor, Direction, Outcome, TradeRecord
    from updown.orchestration.walkforward.live_feed import LiveFeed
    from updown.orchestration.walkforward.live_runner import LiveRunner

    body = json.loads(state.read_text())
    body["positions"] = [{"contract": "BTC_USDT", "size": 3, "entry_price": "800"}]
    body["price_orders"] = [
        {"id": 9, "initial": {"contract": "BTC_USDT", "size": 0, "price": "0"}, "trigger": {}}
    ]
    state.write_text(json.dumps(body))
    btc = Instrument(Market.GATE, "BTC_USDT", "비트코인 무기한", AssetType.COIN, Currency.USD)
    start = datetime(2026, 1, 1, tzinfo=UTC)

    def candle(frame: Timeframe, ts: datetime) -> Candle:
        price = Decimal(1000)
        return Candle(
            instrument=btc,
            timeframe=frame,
            ts=ts,
            open=price,
            high=price + 1,
            low=price - 1,
            close=price,
            volume=Decimal(1),
        )

    source: dict[Timeframe, Sequence[Candle]] = {
        Timeframe.M5: [candle(Timeframe.M5, start + timedelta(minutes=5 * i)) for i in range(312)],
        Timeframe.M15: [
            candle(Timeframe.M15, start + timedelta(minutes=15 * i)) for i in range(104)
        ],
        Timeframe.H1: [candle(Timeframe.H1, start + timedelta(hours=i)) for i in range(26)],
    }
    book = Playbook(
        playbook_id="seeded_leg",
        version="0",
        market_groups=(MarketGroup.COIN,),
        timeframe=Timeframe.H1,
        regimes=(),
        primary_family=Family.TREND,
        setups=(),
        hold_through_turn=True,
        full_ride=True,
        stop_mode="touch",
        max_hold_bars=12,
    )
    session = Session(
        instrument=btc,
        playbooks=(book,),
        feed=LiveFeed(source, Timeframe.H1),
        ledger=Ledger(seed_cash=Decimal(10_000)),
    )
    seed = TradeRecord(
        trade_id="seed00000001",
        playbook=book.attribution,
        actor=Actor.SYSTEM,
        direction=Direction.LONG,
        placed_at=start + timedelta(hours=20),
        opened_at=start + timedelta(hours=20),
        entry=Decimal(800),
        planned_stop=Decimal(700),
        planned_target=Decimal(5000),
        planned_first=Decimal(5000),
        outcome=Outcome.OPEN,
        cost_pct=Decimal("0.0015"),
        contracts=3,
    )
    session.ledger.add(seed)
    session._hold(seed)  # pyright: ignore[reportPrivateUsage]
    net = _NoNetwork()
    client = _client(state, net)
    quotes = MarketDataProvider().adapter_for(Market.GATE)
    orders = gateway.shadow_adapter(quotes, state)
    orders._trade = client  # pyright: ignore[reportPrivateUsage, reportAttributeAccessIssue]
    runner = LiveRunner(session, cast_any(session.feed), cast_any(None), cast_any(quotes), orders)
    runner.shadow = shadow
    runner.observe_only = True
    runner._revived_open = frozenset({seed.trade_id})  # pyright: ignore[reportPrivateUsage, reportAttributeAccessIssue]
    runner._log = _Log()  # pyright: ignore[reportPrivateUsage, reportAttributeAccessIssue]
    return runner, client, net


def cast_any(value: object) -> Any:
    """시험 조립용 — 타입 검사기에 "아무거나" 로 넘긴다."""
    return value


class TestSeededHoldings:
    """🔴 심은 매매 때문에 그림자가 거래소에 쓰려 들지 않는다 · 실계좌 동작은 그대로다."""

    async def _sweep(self, runner: Any) -> list[str]:
        """대조 · 감사 ⑧ · 고아 이어받기 · 손절 확인 · 청산 복구 — 점검 루프가 부르는 쓰기 길."""
        adopted: list[str] = []

        async def adopt() -> bool:
            adopted.append("adopt")
            return True

        runner.adopt = adopt
        found = await runner.audit()
        assert "ledger_mismatch" not in {f["code"] for f in found}
        runner.__dict__["_mismatch_streak"] = 2  # 감사가 두 번 갈림을 봤다고 둔다
        await runner.reconcile()
        await runner._retry_adopt()  # pyright: ignore[reportPrivateUsage]
        await runner._guard_stop()  # pyright: ignore[reportPrivateUsage]
        await runner._recover_pending_exits()  # pyright: ignore[reportPrivateUsage]
        return adopted

    @pytest.mark.usefixtures("shadow_env")
    async def test_seeded_holding_matches_the_state_file_and_writes_nothing(
        self, state: Path
    ) -> None:
        runner, client, net = _seeded(state, shadow=True)
        assert runner.shadow_trace() == ""  # 심은 매매는 스냅샷과 같다 — 대조가 그대로 본다
        assert await runner.reconcile() is False  # 거래소도 3 계약 — 닫을 것이 없다
        await self._sweep(runner)
        assert client.refused == 0 and net.seen == []

    @pytest.mark.usefixtures("shadow_env")
    async def test_paper_exit_skips_reconcile_and_never_re_adopts(self, state: Path) -> None:
        """종이 마감 청산 뒤: 상태 파일엔 아직 3 계약 — 고아로 다시 줍지 않고 쓰지도 않는다."""
        from updown.orchestration.walkforward.ledger import Outcome

        runner, client, net = _seeded(state, shadow=True)
        held = runner._session.ledger.records[0]  # pyright: ignore[reportPrivateUsage]
        done = held.closed(at=held.placed_at, price=Decimal(810), outcome=Outcome.TIME_EXIT)
        runner._session.ledger.replace(done)  # pyright: ignore[reportPrivateUsage]
        runner._session.release()  # pyright: ignore[reportPrivateUsage]
        assert runner.shadow_trace() == f"paper_exit:{held.trade_id}"
        adopted = await self._sweep(runner)
        assert adopted == []
        assert client.refused == 0 and net.seen == []
        skipped = {p["where"] for e, p in _captured(runner) if e == "shadow_trace_skipped"}
        assert skipped == {"reconcile", "retry_adopt", "audit_position"}

    @pytest.mark.usefixtures("shadow_env")
    async def test_paper_entry_is_a_trace_not_a_ghost(self, state: Path) -> None:
        """종이 진입(상태 파일에 없는 보유): 대조가 "거래소가 닫았다" 를 찾으러 가지 않는다."""
        from dataclasses import replace

        runner, client, net = _seeded(state, shadow=True)
        records = runner._session.ledger.records  # pyright: ignore[reportPrivateUsage]
        records[0] = replace(records[0], trade_id="paper0000001")
        assert runner.shadow_trace() == "paper_entry:paper0000001"
        reads: list[str] = []
        original = client.get_position

        async def counted(contract: str) -> dict[str, Any]:
            reads.append(contract)
            return await original(contract)

        client.get_position = counted  # type: ignore[method-assign]
        assert await runner.reconcile() is False
        assert reads == []  # 건너뛰었다 — 거래소를 읽지도 않는다
        await self._sweep(runner)
        assert client.refused == 0 and net.seen == []
        skipped = [p["where"] for e, p in _captured(runner) if e == "shadow_trace_skipped"]
        # 단계 · 까닭마다 한 번 — 30 초마다 다시 적지 않는다(대조는 두 번 불렸다)
        assert sorted(skipped) == ["audit_position", "reconcile"]

    @pytest.mark.usefixtures("shadow_env")
    async def test_without_the_switch_nothing_is_skipped(self, state: Path) -> None:
        """🔴 스위치가 꺼지면(실계좌 · 비상 관찰 전용) 흔적은 늘 빈 값 — 대조는 예전처럼 읽는다."""
        from dataclasses import replace

        runner, _, _ = _seeded(state, shadow=False)
        records = runner._session.ledger.records  # pyright: ignore[reportPrivateUsage]
        records[0] = replace(records[0], trade_id="paper0000001")
        assert runner.shadow_trace() == ""
        assert runner._shadow_skip("reconcile") is False  # pyright: ignore[reportPrivateUsage]
        reads: list[str] = []

        async def snapshot(instrument: object) -> dict[str, str]:
            reads.append(str(instrument))
            return {"size": "3"}

        runner._orders.position_snapshot = snapshot  # pyright: ignore[reportPrivateUsage]
        assert await runner.reconcile() is False
        assert len(reads) == 1  # 예전처럼 거래소를 읽었다
        assert [e for e, _ in _captured(runner) if e == "shadow_trace_skipped"] == []

    def test_every_skip_sits_behind_the_trace(self) -> None:
        """건너뛰기는 세 곳뿐이고 모두 `_shadow_skip` 뒤다 — 흔적이 빈 값이면 예전 길 그대로."""
        from updown.orchestration.walkforward.live_runner import LiveRunner

        source = inspect.getsource(LiveRunner)
        assert source.count("self._shadow_skip(") == 3
        trace = inspect.getsource(LiveRunner.shadow_trace)
        assert 'if not getattr(self, "shadow", False):\n            return ""' in trace


def _captured(runner: Any) -> list[tuple[str, dict[str, Any]]]:
    """러너 로그를 갈아 끼운 기록(`_seeded` 뒤 `_log` 를 `_Log` 로)."""
    return runner._log.lines  # pyright: ignore[reportPrivateUsage]


class TestApiTraceFilter:
    def test_only_traced_cells_are_dropped_and_noted_once(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from updown.apps.api import walkforward as wf
        from updown.orchestration.reconcile import Finding

        def runner(symbol: str, trace: str) -> Any:
            return types.SimpleNamespace(
                instrument=types.SimpleNamespace(
                    market=types.SimpleNamespace(value="GATE"), symbol=symbol
                ),
                shadow_trace=lambda: trace,
            )

        monkeypatch.setattr(
            wf,
            "LIVE_RUNNERS",
            {"a": runner("TAO_USDT", "paper_entry:x"), "b": runner("BTC_USDT", "")},
        )
        monkeypatch.setattr(wf, "_SHADOW_TRACES_NOTED", set[tuple[str, str]]())
        found = [
            Finding("reconcile_ghost_ledger", "GATE", "TAO_USDT", "error", "유령"),
            Finding("reconcile_ghost_ledger", "GATE", "BTC_USDT", "error", "유령"),
        ]
        kept = wf._drop_shadow_traces(found)  # pyright: ignore[reportPrivateUsage]
        assert [f.symbol for f in kept] == ["BTC_USDT"]
        wf._drop_shadow_traces(found)  # pyright: ignore[reportPrivateUsage]
        noted = wf._SHADOW_TRACES_NOTED  # pyright: ignore[reportPrivateUsage]
        assert noted == {("GATE:TAO_USDT", "reconcile_ghost_ledger")}

    def test_the_filter_runs_only_in_shadow(self) -> None:
        """🔴 실계좌 대조는 이 거름을 안 지난다 — 스위치 뒤에만 있다."""
        from updown.apps.api import walkforward as wf

        source = inspect.getsource(wf.reconcile_once)
        assert "if shadow_flag():\n        found = _drop_shadow_traces(found)" in source
        assert source.count("_drop_shadow_traces") == 1


# ── 5. 기동 ──────────────────────────────────────────────────────────


class TestAutostart:
    async def _run(self, monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
        from updown.apps.api import walkforward as wf

        started: list[dict[str, Any]] = []

        class _Store:
            async def open_runs(self, *, live: bool) -> list[dict[str, Any]]:
                del live
                return [
                    {
                        "key": "liveA",
                        "playbook_id": "pb",
                        "symbol": "BTC_USDT",
                        "market": "GATE",
                        "leverage": "6",
                        "margin": "16",
                        "meta": {},
                    }
                ]

        async def fake_start(payload: dict[str, Any], **_: Any) -> dict[str, Any]:
            started.append(payload)
            return {"session_id": payload["session_id"]}

        for name in ("GATE_TESTNET_API_KEY", "BINANCE_TESTNET_API_KEY"):
            monkeypatch.delenv(name, raising=False)
        monkeypatch.setenv("AUTO_LIVE", "1")
        monkeypatch.setattr(wf, "_store", _Store())
        monkeypatch.setattr(wf, "_live_start", fake_start)
        monkeypatch.setattr(wf, "SESSIONS", {})
        monkeypatch.setattr(wf, "AUTOSTART_STAGGER_S", 0)
        await wf.autostart_live()
        return started

    @pytest.mark.usefixtures("shadow_env")
    async def test_shadow_revives_without_keys(self, monkeypatch: pytest.MonkeyPatch) -> None:
        started = await self._run(monkeypatch)
        assert [p["session_id"] for p in started] == ["liveA"]

    @pytest.mark.usefixtures("shadow_env")
    async def test_without_shadow_nothing_revives_without_keys(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.delenv("SHADOW_MODE", raising=False)
        assert await self._run(monkeypatch) == []


class TestNotify:
    @pytest.mark.usefixtures("shadow_env")
    async def test_shadow_sends_no_push(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from updown.apps.api import notify

        monkeypatch.setattr(notify, "_read_subs", lambda: [{"endpoint": "https://push.example/x"}])
        sent: list[object] = []

        def send_one(*args: object) -> int:
            sent.append(args)
            return 201

        monkeypatch.setattr(notify, "_send_one", send_one)
        note = notify.Note(title="t", body="b", tag="g", kind="k")
        found = await notify.push(note)
        assert found["shadow"] is True and sent == []


# ── 6. 시작 검사 스크립트 ────────────────────────────────────────────


class TestGuardScript:
    def _problems(self, env: dict[str, str], shell: dict[str, str], tmp_path: Path) -> list[str]:
        import importlib.util

        spec = importlib.util.spec_from_file_location(
            "shadow_guard", Path(__file__).resolve().parent.parent / "scripts/ops/shadow_guard.py"
        )
        assert spec is not None and spec.loader is not None
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module.problems(env, shell, tmp_path)

    def _good(self, tmp_path: Path) -> dict[str, str]:
        (tmp_path / "logs_shadow").mkdir()
        (tmp_path / "logs_shadow/state.json").write_text("{}")
        return {
            "APP_ENV": "dev",
            "SHADOW_MODE": "1",
            "UPDOWN_MARKETS": "GATE",
            "DATABASE_URL": "postgresql+psycopg://u:p@localhost:5433/updown_shadow",
            "REDIS_URL": "redis://localhost:6380/7",
            "UPDOWN_LOGS_DIR": "logs_shadow/artifacts",
            "FUNDS_ROOT": "logs_shadow/artifacts/funds",
            "SHADOW_STATE_PATH": "logs_shadow/state.json",
        }

    def test_clean_env_passes(self, tmp_path: Path) -> None:
        assert self._problems(self._good(tmp_path), {}, tmp_path) == []

    @pytest.mark.parametrize(
        "change",
        [
            {"GATE_TESTNET_API_KEY": "x"},
            {"FRED_API_KEY": "x"},
            {"LIVE_ORDERS": "1"},
            {"APP_ENV": "live"},
            {"UPDOWN_MARKETS": "GATE,TOSS"},
            {"DATABASE_URL": "postgresql+psycopg://u:p@localhost:5433/updown"},
            {"REDIS_URL": "redis://localhost:6380/0"},
            {"FUNDS_ROOT": "logs/funds"},
        ],
    )
    def test_each_bad_setting_stops(self, tmp_path: Path, change: dict[str, str]) -> None:
        env = {**self._good(tmp_path), **change}
        assert self._problems(env, {}, tmp_path)

    def test_inherited_shell_key_stops(self, tmp_path: Path) -> None:
        assert self._problems(self._good(tmp_path), {"GATE_API_KEY": "x"}, tmp_path)


# ── 7. 쓰기 거부가 한 곳뿐이라는 전제 ────────────────────────────────

WRITES = frozenset(
    {"set_leverage", "place_order", "close_position", "cancel_order", "place_stop", "cancel_stop"}
)
"""부모 `GateTradeClient` 의 쓰기 메서드 — 새 메서드가 생기면 아래 시험이 갈라 달라고 깨진다."""

_DUMMY_ARGS: dict[str, object] = {
    "contract": "BTC_USDT",
    "order_id": "1",
    "leverage": Decimal(3),
    "size": 1,
    "trigger": Decimal(1),
    "long": True,
    "idempotency_key": "k",
    "since": 1,
    "until": 2,
}
"""기본값 없는 인자에 넣을 값(이름으로) — 모르는 이름이 생기면 시험이 깨져 여기 더하게 한다."""


def _public_calls() -> dict[str, Any]:
    """부모 클래스가 정의한 공개 코루틴 메서드(연결 닫기 빼고)."""
    from updown.marketdata.gate.trade_client import GateTradeClient

    return {
        name: member
        for name, member in vars(GateTradeClient).items()
        if not name.startswith("_") and name != "aclose" and inspect.iscoroutinefunction(member)
    }


class TestOneChokePoint:
    """`ShadowTradeClient` 는 "부모의 모든 요청이 `_request` 한 곳을 지난다" 에 기댄다."""

    def test_parent_sends_only_from_request(self) -> None:
        """서명 전송(`self._client`) · 서명 함수는 `_request` 안에서만 — 다른 길이 생기면 깨진다."""
        path = SRC / "marketdata/gate/trade_client.py"
        tree = ast.parse(path.read_text(encoding="utf-8"))
        klass = next(
            n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == "GateTradeClient"
        )
        assert [ast.unparse(b) for b in klass.bases] == []
        users: set[str] = set()
        signers: set[str] = set()
        for func in klass.body:
            if not isinstance(func, ast.FunctionDef | ast.AsyncFunctionDef):
                continue
            for node in ast.walk(func):
                if (
                    isinstance(node, ast.Attribute)
                    and node.attr == "_client"
                    and isinstance(node.value, ast.Name)
                    and node.value.id == "self"
                ):
                    users.add(func.name)
                if isinstance(node, ast.Name) and node.id == "auth_headers":
                    signers.add(func.name)
        assert users == {"__init__", "aclose", "_request"}
        assert signers == {"_request"}
        # 이 모듈이 네트워크를 여는 다른 수단(웹소켓 · 다른 HTTP 클라이언트 · 소켓)을 들이지 않는다.
        # httpx 는 전송 계층 **타입 표기**로만 쓴다 — 호출하면 깨진다.
        banned = {"websockets", "aiohttp", "requests", "socket", "urllib", "http"}
        for node in ast.walk(tree):
            names: list[str] = []
            if isinstance(node, ast.Import):
                names = [alias.name for alias in node.names]
            elif isinstance(node, ast.ImportFrom):
                names = [node.module or ""]
            assert not {n.split(".")[0] for n in names} & banned, names
            if isinstance(node, ast.Call):
                called = ast.unparse(node.func)
                assert not called.startswith("httpx."), called
        # 부르는 쪽(`GatePaperAdapter`)도 웹소켓 · HTTP 를 직접 열지 않는다.
        paper = (SRC / "execution/gate_paper.py").read_text(encoding="utf-8")
        for word in ("httpx", "websockets", "aiohttp", "Outbound("):
            assert word not in paper, word

    def test_shadow_client_only_overrides_the_choke_point(self) -> None:
        from updown.marketdata.gate.trade_client import GateTradeClient

        assert ShadowTradeClient.__mro__ == (ShadowTradeClient, GateTradeClient, object)
        assert "_request" in vars(ShadowTradeClient)
        # 쓰기 메서드를 그림자가 따로 덮지 않는다 — 덮으면 `_request` 를 비켜 갈 수 있다.
        assert not WRITES & set(vars(ShadowTradeClient))

    async def test_every_public_call_stays_off_the_signed_transport(self, state: Path) -> None:
        """부모의 공개 메서드를 **전부** 불러 본다 — 서명 전송 0 · 쓰기는 모두 거부."""
        signed, public = _NoNetwork(), _PublicOnly()
        client = _client(state, public)
        client._client = Outbound(  # pyright: ignore[reportPrivateUsage]
            "GATE", base_url="https://signed.invalid", timeout=5, policy=NO_RETRY, transport=signed
        )
        refused: set[str] = set()
        for name, member in sorted(_public_calls().items()):
            kwargs: dict[str, object] = {}
            for param in list(inspect.signature(member).parameters.values())[1:]:
                if param.default is inspect.Parameter.empty:
                    assert param.name in _DUMMY_ARGS, f"{name}({param.name}) — 시험 표에 더한다"
                    kwargs[param.name] = _DUMMY_ARGS[param.name]
            try:
                await getattr(client, name)(**kwargs)
            except ShadowWriteRefusedError:
                refused.add(name)
            except Exception:  # 읽기의 답 꼴은 이 시험의 일이 아니다
                continue
        assert refused == WRITES
        assert signed.seen == []
        assert all(request.method == "GET" for request in public.seen)
        assert client.refused == len(WRITES)


# ── 8. 스위치를 읽는 곳은 둘이어도 답은 하나 ─────────────────────────


class TestOneSwitch:
    @pytest.mark.usefixtures("shadow_env")
    def test_lowercase_name_does_not_split_the_switch(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """설정은 `shadow_mode=1` 도 읽고 `shadow_flag()` 는 대문자 이름만 본다 — 갈리면 못 뜬다."""
        from updown.common.config import shadow_flag

        monkeypatch.delenv("SHADOW_MODE", raising=False)
        monkeypatch.setenv("shadow_mode", "1")
        assert shadow_flag() is False
        with pytest.raises(ConfigurationError, match="읽는 곳마다 다르다"):
            load_settings()

    @pytest.mark.usefixtures("shadow_env")
    def test_explicit_off_against_the_flag_stops(self) -> None:
        from updown.common.config import Settings

        with pytest.raises(ConfigurationError, match="읽는 곳마다 다르다"):
            Settings(shadow_mode=False)  # pyright: ignore[reportCallIssue]

    @pytest.mark.usefixtures("shadow_env")
    def test_both_readers_agree_in_shadow_and_outside(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from updown.common.config import shadow_flag

        assert load_settings().shadow_mode is True and shadow_flag() is True
        monkeypatch.setenv("SHADOW_MODE", "0")
        assert load_settings().shadow_mode is False and shadow_flag() is False
        monkeypatch.delenv("SHADOW_MODE")
        assert load_settings().shadow_mode is False and shadow_flag() is False

    def test_no_third_reader_of_the_switch(self) -> None:
        """스위치를 읽는 길은 설정과 `shadow_flag()` 뿐 — 환경변수를 직접 읽는 셋째가 없다."""
        readers: list[str] = []
        for path in SRC.rglob("*.py"):
            text = path.read_text(encoding="utf-8")
            if '"SHADOW_MODE"' in text or "'SHADOW_MODE'" in text:
                readers.append(str(path.relative_to(SRC)))
        assert readers == ["common/config.py"]


# ── 9. 보고 — "어긴 것이 없다" 는 통과가 아니다 ──────────────────────


def _script(name: str) -> Any:
    import importlib.util
    import sys

    root = Path(__file__).resolve().parent.parent / "scripts/ops"
    spec = importlib.util.spec_from_file_location(name, root / f"{name}.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module  # dataclass 가 모듈을 이름으로 찾는다
    spec.loader.exec_module(module)
    return module


T0 = datetime(2026, 12, 7, 0, 0, tzinfo=UTC)


def _event(kind: str, minute: float, level: str = "info", **body: object) -> dict[str, Any]:
    from datetime import timedelta

    return {
        "event_type": kind,
        "level": level,
        "payload": body,
        "_at": T0 + timedelta(minutes=minute),
    }


class TestReportEvidence:
    def _verdict(self, items: list[dict[str, Any]], **kwargs: Any) -> Any:
        report = _script("shadow_report")
        kwargs.setdefault("intended_events", set())
        kwargs.setdefault("live_seen", {"outbound_failed"})
        return report.invariants(items, T0, **kwargs)

    def test_no_events_is_unseen_not_a_pass(self) -> None:
        """사건이 하나도 없으면(안 찍힘 · 이름 바뀜) 일곱 칸 모두 ⚠️ 못 봄이다 — ✅ 가 아니다."""
        verdict = self._verdict([])
        assert verdict.failed == []
        assert len(verdict.unseen) == len(verdict.checks) == 7
        assert {c.mark for c in verdict.checks} == {"⚠️"}

    def test_each_check_counts_its_own_evidence(self) -> None:
        items = [
            _event("live_rank_turn", 30, key="k|early", symbol="A", score="-0.2"),
            _event("live_rank_turn", 30.1, key="k|early", symbol="B", score="0.1"),
            _event("live_rank_turn", 30.2, key="solo|early", symbol="C", score="0.3"),
            _event("live_awaiting_fund", 0.1, symbol="A"),
            _event("fund_members_released", 1, members=["A", "B"]),
            _event("fund_rotation_step", 40, done=[]),
            _event("funding_settle_job_checked", 70, action="computed"),
            _event("live_early_step", 30, symbol="A"),
        ]
        by = {c.label[0]: c for c in self._verdict(items).checks}
        assert by["①"].seen == 1  # 판 둘 이상이 선 줄만 증거다(혼자 선 줄은 순서를 못 견준다)
        assert by["②"].seen == 1 and by["③"].seen == 1 and by["④"].seen == 1
        assert by["⑤"].seen == 4  # 조기 걸음 1 + 차례 줄 3
        assert by["⑥"].seen == len(items) and by["안"].seen == len(items)
        assert all(c.mark == "✅" for c in by.values())

    def test_early_job_results_are_not_evidence_for_the_second_check(self) -> None:
        """첫 바퀴(65 분) 안의 작업 결과만 있으면 ② 는 못 봄 — 실행이 짧았다는 뜻이다."""
        verdict = self._verdict([_event("funding_settle_job_checked", 10, action="computed")])
        second = next(c for c in verdict.checks if c.label.startswith("②"))
        assert second.ok and second.seen == 0 and second.mark == "⚠️" and "65 분" in second.need

    def test_violations_still_fail(self) -> None:
        items = [
            _event("live_rank_turn", 30, key="k|close", symbol="A", score="0.5"),
            _event("live_rank_turn", 30.1, key="k|close", symbol="B", score="-0.5"),
            _event("run_watch_alarm", 50, "error", code="steps_stall"),
            _event("live_audit_found", 51, "error", code="judgement_stalled"),
            _event("shadow_write_refused", 52, "error", method="POST"),
            _event("fund_rotation_member_failed", 53, "error"),
            _event("live_awaiting_fund", 0.1, symbol="Z"),
            _event("market_event_unknown", 80, "warning"),
        ]
        failed = " ".join(self._verdict(items).failed)
        for mark in ("①", "②", "③", "④", "⑤", "⑥", "안전"):
            assert mark in failed, mark

    def test_judged_candidates_count_as_step_evidence(self) -> None:
        verdict = self._verdict([], judged=3)
        fifth = next(c for c in verdict.checks if c.label.startswith("⑤"))
        assert fifth.seen == 3

    def test_event_names_the_report_reads_exist_in_the_source(self) -> None:
        """보고가 기대는 사건 · 코드 이름 — 소스에서 바뀌면 "증거 0" 이 아니라 여기서 깨진다."""
        report = _script("shadow_report")
        source = "\n".join(p.read_text(encoding="utf-8") for p in SRC.rglob("*.py"))
        names = (*report.SOURCE_EVENTS, *report.STALL_CODES, *report.STALL_EVENTS)
        missing = sorted(name for name in names if f'"{name}"' not in source)
        assert missing == []
        assert f'{report.JOB_RESULT_SUFFIX}"' in source

    def test_call_rates_split_the_first_minutes(self) -> None:
        report = _script("shadow_report")
        items = [
            _event("ratelimit_paths", 1, venue="GATE", total_n=100),
            _event("ratelimit_paths", 4, venue="GATE", total_n=50),
            _event("ratelimit_paths", 15, venue="GATE", total_n=20),
            _event("ratelimit_paths", 25, venue="BINANCE", total_n=40),
        ]
        rates = report.call_rates(items, T0)
        assert rates["GATE"]["first"] == 150 and rates["GATE"]["first_per_min"] == 30.0
        assert rates["GATE"]["later"] == 20 and rates["GATE"]["later_per_min"] == 1.0
        assert rates["BINANCE"]["total"] == 40 and rates["BINANCE"]["first"] == 0

    def test_resource_lines(self) -> None:
        report = _script("shadow_report")
        items = [
            _event("api_memory_beat", 30, rss_mb=410.5),
            _event("api_memory_beat", 60, rss_mb=436.0),
            _event("job_finished", 5, job="funding_settle"),
            _event("funding_settle_job_checked", 5, calls=27, archive_calls=3),
            _event('HTTP Request: GET https://fapi.binance.com/fapi/v1/x "HTTP/1.1 200 OK"', 5),
        ]
        assert report.rss_peak(items) == (436.0, 2)
        done, called = report.jobs_run(items)
        assert done == {"funding_settle": 1}
        assert called == {
            "funding_settle_job_checked:calls": 27,
            "funding_settle_job_checked:archive_calls": 3,
        }
        assert report.http_hosts(items) == {"fapi.binance.com": 1}

    def test_report_reads_a_packed_run(self, tmp_path: Path) -> None:
        import lzma

        report = _script("shadow_report")
        line = json.dumps({"event_type": "x", "ts": "2026-12-07T00:10:00Z", "payload": {}})
        with lzma.open(tmp_path / "api.jsonl.xz", "wt", encoding="utf-8") as handle:
            handle.write(line + "\n")
        found = report.events(tmp_path / "api.jsonl", T0, T0.replace(hour=1))
        assert [item["event_type"] for item in found] == ["x"]

    def test_exits_are_matched_by_symbol_entry_minute_and_leg(self, tmp_path: Path) -> None:
        """청산 맞대기 — 같은 매매(종목 · 진입 분 · 다리)가 15 분 안에 같은 결과로 닫히면 같다."""
        report = _script("shadow_report")
        live = tmp_path / "trades.tsv"
        live.write_text(
            "\n".join(
                [
                    _trade_line("r1", "ADA_USDT", "x1", closed="2026-12-07T00:00:21Z"),
                    _trade_line("r1", "SUI_USDT", "x2", closed="2026-12-07T00:00:30Z"),
                    _trade_line("r1", "LINK_USDT", "x3", closed="2026-12-07T02:10:00Z"),
                    _trade_line("r1", "BNB_USDT", "x4"),  # 열린 매매 — 청산이 아니다
                ]
            )
            + "\n",
            encoding="utf-8",
        )
        symbols = {"ADA_USDT", "SUI_USDT", "LINK_USDT", "BNB_USDT"}
        live_exits = report.exits_live(
            live, T0 - timedelta(hours=1), T0 + timedelta(hours=3), symbols
        )
        assert set(live_exits) == {
            ("ADA_USDT", "2026-12-04T23:55", "leg_a"),
            ("SUI_USDT", "2026-12-04T23:55", "leg_a"),
            ("LINK_USDT", "2026-12-04T23:55", "leg_a"),
        }

        def paper_exit(symbol: str, closed: str, outcome: str = "마감 청산") -> dict[str, Any]:
            return _event(
                "shadow_paper_exit",
                0,
                symbol=symbol,
                leg="leg_a@0.2.0",
                placed_at="2026-12-04T23:55:00+00:00",
                closed_at=closed,
                outcome=outcome,
            )

        shadow = report.exits_shadow(
            [
                paper_exit("ADA_USDT", "2026-12-06T23:55:00+00:00"),  # 26 초 + 5 분 — 같다
                paper_exit("SUI_USDT", "2026-12-06T23:55:00+00:00", outcome="손절"),  # 결과 다름
                paper_exit("BNB_USDT", "2026-12-06T23:55:00+00:00"),  # 실계좌는 아직 보유
            ]
        )
        rows = report.exit_rows(shadow, live_exits)
        assert [row.split(" | ")[0].strip("| ") for row in rows] == [
            "BNB_USDT",
            "LINK_USDT",
            "SUI_USDT",
        ]


def _trade_line(run: str, symbol: str, trade: str, *, closed: str = "") -> str:
    """`trades.tsv` 한 줄(`live_review_dump.sh` 2) 열 순서 · 26 칸)."""
    cells = [""] * 26
    cells[0], cells[1], cells[2], cells[3] = run, symbol, "pb1", trade
    cells[4], cells[5], cells[6], cells[7] = "leg_a@0.2.0", "롱", "마감 청산", "시스템"
    cells[8], cells[9], cells[10] = "2026-12-04T23:55:00Z", "2026-12-04T23:55:00Z", closed
    cells[11], cells[13], cells[14], cells[15] = "0.40", "0.36", "0.45", "6"
    cells[18], cells[24] = "20", "[]"
    if not closed:
        cells[6] = "보유중"
    return "\t".join(cells)


class TestSeedScript:
    """🔴 열린 매매 심기 — 스냅샷에서 읽은 것이 DB 에 같게 들었나(`compare_seed`)."""

    def _snapshot(self, tmp_path: Path) -> Path:
        snap = tmp_path / "trades.tsv"
        snap.write_text(
            "\n".join(
                [
                    _trade_line("r1", "ADA_USDT", "aaaaaaaa0001"),
                    _trade_line("r2", "SUI_USDT", "bbbbbbbb0002", closed="2026-12-05T00:00:00Z"),
                    _trade_line("r9", "XRP_USDT", "cccccccc0003"),  # 펀드 밖 판 — 안 심는다
                    "\t".join(_trade_line("r1", "LINK_USDT", "dddddddd0004").split("\t")[:25]),
                ]
            )
            + "\n",
            encoding="utf-8",
        )
        return snap

    def test_only_open_trades_of_seeded_runs(self, tmp_path: Path) -> None:
        seed = _script("shadow_seed")
        found = seed.open_trades(self._snapshot(tmp_path), {"r1", "r2"})
        assert [(t["symbol"], t["contracts"]) for t in found] == [
            ("ADA_USDT", 20),
            ("LINK_USDT", 20),
        ]
        assert found[1]["contract_adjust"] is None  # 옛 덤프(25 칸)도 읽는다
        assert found[0]["evidence"] == [] and found[0]["planned_target"] == "0.45"

    def test_first_target_comes_from_the_named_take_profit(self, tmp_path: Path) -> None:
        seed = _script("shadow_seed")
        trade = seed.open_trades(self._snapshot(tmp_path), {"r1"})[0]
        orders = [
            {"text": "t-abcdef-aaaaaaaa-tp-2", "price": "0.45"},
            {"text": "t-abcdef-aaaaaaaa-tp-1", "price": "0.42"},
        ]
        assert seed.planned_first_of(trade, orders) == "0.42"
        assert seed.planned_first_of(trade, orders[:1]) == "0.45"  # 1 차가 없으면 목표

    def test_compare_seed_catches_each_kind_of_drift(self, tmp_path: Path) -> None:
        seed = _script("shadow_seed")
        trades = seed.open_trades(self._snapshot(tmp_path), {"r1"})
        runs = [{"id": "r1", "margin_budget": "50"}]
        positions = [
            {"contract": "ADA_USDT", "size": 20},
            {"contract": "LINK_USDT", "size": 20},
            {"contract": "HYPE_USDT", "size": 2},
        ]
        db_runs = [("r1", "50")]
        db_trades = [
            (t["run_id"], t["symbol"], t["playbook"], t["placed_at"], t["contracts"])
            for t in trades
        ]
        problems, notes = seed.compare_seed(db_runs, db_trades, runs, trades, positions)
        assert problems == [] and len(notes) == 1 and "HYPE_USDT" in notes[0]

        stale = seed.compare_seed([*db_runs, ("old", "9")], db_trades, runs, trades, positions)[0]
        assert any("열린 판이 다르다" in p for p in stale)
        assert any("저장 예산 합" in p for p in stale)
        missing = seed.compare_seed(db_runs, db_trades[:1], runs, trades, positions)[0]
        assert any("열린 매매가 다르다" in p for p in missing)
        short = [{"contract": "ADA_USDT", "size": 10}, {"contract": "LINK_USDT", "size": 20}]
        assert any(
            "ADA_USDT" in p for p in seed.compare_seed(db_runs, db_trades, runs, trades, short)[0]
        )

    def test_half_taken_leaves_half_the_contracts(self, tmp_path: Path) -> None:
        """반익을 거둔 매매는 계약 - 계약 // 2 — 러너 `_half_closed` 와 같은 셈."""
        seed = _script("shadow_seed")
        trades = seed.open_trades(self._snapshot(tmp_path), {"r1"})[:1]
        trades[0]["half_at"] = "2026-12-05T04:00:00Z"
        db_trades = [("r1", "ADA_USDT", trades[0]["playbook"], trades[0]["placed_at"], 20)]
        problems, _ = seed.compare_seed(
            [("r1", "50")],
            db_trades,
            [{"id": "r1", "margin_budget": "50"}],
            trades,
            [{"contract": "ADA_USDT", "size": 10}],
        )
        assert problems == []


# ── 10. 산출물 보관 ──────────────────────────────────────────────────


class TestPrune:
    def _run(self, root: Path, stamp: str, *, body: str = "{}\n" * 2000) -> Path:
        folder = root / "runs" / stamp
        folder.mkdir(parents=True)
        (folder / "api.jsonl").write_text(body, encoding="utf-8")
        for name in ("report.md", "commit.txt", "stdout.txt", "started_at.txt"):
            (folder / name).write_text(name, encoding="utf-8")
        return folder

    def test_finished_runs_are_packed_and_old_runs_thinned(self, tmp_path: Path) -> None:
        import lzma

        prune = _script("shadow_prune")
        fresh = self._run(tmp_path, "20261206T000000Z")
        old = self._run(tmp_path, "20261120T000000Z")
        size = (fresh / "api.jsonl").stat().st_size
        done = prune.prune(tmp_path, now=T0, keep_days=14, xz=True)
        assert done["packed"] == 1 and done["thinned"] == 1 and done["saved_bytes"] > 0
        assert not (fresh / "api.jsonl").exists()
        packed = fresh / "api.jsonl.xz"
        assert packed.stat().st_size < size
        with lzma.open(packed, "rt", encoding="utf-8") as handle:
            assert handle.read() == "{}\n" * 2000  # 잃는 것 없이
        assert (fresh / "stdout.txt").exists()
        assert sorted(p.name for p in old.iterdir()) == ["commit.txt", "report.md"]
        # 두 번 돌려도 같다(이미 눌린 것 · 이미 줄인 것은 그대로).
        again = prune.prune(tmp_path, now=T0, keep_days=14, xz=True)
        assert again == {"packed": 0, "thinned": 0, "saved_bytes": 0}

    def test_running_run_is_left_alone(self, tmp_path: Path) -> None:
        import os

        prune = _script("shadow_prune")
        live = self._run(tmp_path, "20261101T000000Z")  # 묵었어도 돌고 있으면 안 건드린다
        (tmp_path / "pid").write_text(str(os.getpid()), encoding="utf-8")
        (tmp_path / "current").symlink_to(live)
        done = prune.prune(tmp_path, now=T0, keep_days=14, xz=True)
        assert done == {"packed": 0, "thinned": 0, "saved_bytes": 0}
        assert (live / "api.jsonl").exists() and (live / "stdout.txt").exists()

    def test_switches_come_from_the_environment(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        prune = _script("shadow_prune")
        folder = self._run(tmp_path, "20261206T000000Z")
        monkeypatch.setenv("SHADOW_XZ", "0")
        monkeypatch.setenv("SHADOW_KEEP_DAYS", "30")
        assert prune.main(["shadow_prune.py", str(tmp_path)]) == 0
        assert (folder / "api.jsonl").exists()
        assert "30 일" in capsys.readouterr().out
