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
from datetime import UTC, datetime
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
