"""T1171 — 정산 펀딩 작업의 다시 받기: 못 받은 심볼을 그 돌림 안에서 쉬고 다시 받는다 (플랫폼 장치).

가짜 원천으로 본다: 몇 % 가 첫 호출에 실패해도 줄이 적힌다 · 끝내 못 받으면 안 적고 수를 남긴다 ·
쉼(두 배 · `Retry-After`) · 쉰 시간 상한 · 다시 받기도 원천의 호출 간격을 지난다 · 오류 기록 칸.
값은 장치를 재는 중립 값이다.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any, cast

import httpx
import pytest

from updown.analysis.announcements import AnnouncementConfigError
from updown.analysis.playbook.types import FundingRankRule
from updown.common.http import NO_RETRY, Outbound, OutboundError, RetryPolicy
from updown.marketdata.binance.client import BinanceApiError
from updown.marketdata.binance.universe_source import BinanceUniverseSource, UniverseSourceError
from updown.orchestration.rebalancer.funding_job import (
    FundingJobConfig,
    error_fields,
    fail_wait,
    load_funding_job_config,
    run_funding_settles,
)

H = timedelta(hours=1)
RULE = FundingRankRule("SRC", 8, 1, 1, 3, 1)
NOW = datetime(2026, 3, 2, 1, 30, tzinfo=UTC)
GRID = [datetime(2026, 2, 26, 16, tzinfo=UTC) + 8 * H * k for k in range(11)]  # … 3 월 2 일 0 시
SETTLES = 9  # 창 3 일(2 월 27 일 8 시 ~ 3 월 2 일 0 시)의 정산 수
RATE = Decimal("0.0001")


class SourceDownError(RuntimeError):
    """가짜 원천이 던지는 오류 — 진짜 원천처럼 상태 · `Retry-After` · 전송 예외 이름을 든다."""

    def __init__(
        self,
        text: str,
        *,
        status_code: int | None = None,
        retry_after_s: float | None = None,
        exc_type: str = "",
    ) -> None:
        super().__init__(text)
        self.status_code = status_code
        self.retry_after_s = retry_after_s
        self.exc_type = exc_type


class FlakySource:
    """심볼마다 앞에서부터 정해 둔 오류를 던지고, 다 쓰면 줄을 준다."""

    def __init__(self, names: list[str], plan: dict[str, list[BaseException]]) -> None:
        self.names = names
        self.plan = plan
        self.calls: list[str] = []

    async def funding_symbols(self) -> tuple[str, ...]:
        return tuple(self.names)

    async def funding_excluded(self) -> tuple[str, ...]:
        return ()

    async def funding_history(
        self, symbol: str, start: datetime, end: datetime
    ) -> list[tuple[datetime, Decimal]]:
        self.calls.append(symbol)
        queue = self.plan.get(symbol)
        if queue:
            raise queue.pop(0)
        return [(at, RATE) for at in GRID if start <= at <= end]


class MemStore:
    def __init__(self) -> None:
        self.data: dict[datetime, tuple[Decimal | None, int]] = {}

    async def settled(self, market: str, start: datetime, end: datetime) -> set[datetime]:
        del market
        return {t for t in self.data if start <= t <= end}

    async def rows(self, market: str, start: datetime, end: datetime) -> list[Any]:
        del market
        return sorted((t, *v) for t, v in self.data.items() if start <= t <= end)

    async def add(self, market: str, rows: Any) -> None:
        del market
        for t, m, n in rows:
            self.data.setdefault(t, (m, n))


def _cfg(**over: Any) -> FundingJobConfig:
    base: dict[str, Any] = {"pace_s": 0, "settle_s": 0, "extra_days": 0}
    return FundingJobConfig(**(base | over))


def _run(source: FlakySource, cfg: FundingJobConfig) -> tuple[Any, MemStore, list[float]]:
    store = MemStore()
    waits: list[float] = []

    async def nap(seconds: float) -> None:
        waits.append(seconds)

    out = asyncio.run(run_funding_settles(store, source, RULE, now=NOW, cfg=cfg, sleep=nap))
    return out, store, waits


def _names(n: int) -> list[str]:
    return [f"S{k:02d}USDT" for k in range(n)]


class TestRetryInTheSameRun:
    def test_first_call_failures_are_fetched_again_and_rows_are_written(self) -> None:
        names = _names(40)
        plan: dict[str, list[BaseException]] = {
            "S03USDT": [SourceDownError("too many", status_code=429, retry_after_s=7.0)],
            "S11USDT": [SourceDownError("timed out", exc_type="ReadTimeout")],
            "S12USDT": [SourceDownError("blocked", status_code=403)],
            "S30USDT": [RuntimeError("empty body")],
        }  # 40 가운데 4(10%)가 첫 호출에 실패
        source = FlakySource(names, plan)
        out, store, waits = _run(source, _cfg())
        assert (out.action, out.failed, out.retried, out.rounds) == ("computed", 0, 4, 1)
        assert out.written == SETTLES and len(store.data) == SETTLES
        # 심볼마다 한 번만 센다(다시 받은 심볼이 두 번 들지 않는다) · 가운데값 = 0.01%
        assert {count for _median, count in store.data.values()} == {40}
        assert all(float(m or 0) == pytest.approx(0.01) for m, _n in store.data.values())
        assert source.calls[:40] == names  # 첫 바퀴는 전부 한 번씩
        assert source.calls[40:] == ["S03USDT", "S11USDT", "S12USDT", "S30USDT"]  # 못 받은 것만
        assert waits == [20.0, 20.0, 40.0, 20.0] and out.waited_s == 100.0  # 잇달으면 두 배

    def test_a_symbol_that_never_comes_writes_nothing_and_is_counted(self) -> None:
        names = _names(12)
        plan: dict[str, list[BaseException]] = {
            "S05USDT": [SourceDownError("down", status_code=503) for _ in range(10)]
        }
        source = FlakySource(names, plan)
        out, store, waits = _run(source, _cfg(retry_rounds=2, fail_wait_s=5))
        assert (out.action, out.failed, out.rounds, out.retried) == ("skipped", 1, 2, 0)
        assert store.data == {} and out.written == 0 and "부분 자료" in out.reason
        assert source.calls.count("S05USDT") == 3  # 첫 바퀴 + 다시 두 바퀴
        assert waits == [5.0, 5.0]  # 마지막 바퀴의 마지막 심볼 뒤에는 쉬지 않는다

    def test_no_rounds_means_one_try_like_before(self) -> None:
        source = FlakySource(_names(3), {"S01USDT": [RuntimeError("down")]})
        out, store, waits = _run(source, _cfg(retry_rounds=0))
        assert (out.failed, out.rounds, len(source.calls)) == (1, 0, 3)
        assert store.data == {} and waits == [20.0]  # 다음 심볼 앞에서는 쉰다


class TestWaits:
    def test_wait_doubles_on_a_streak_and_keeps_the_server_hint(self) -> None:
        cfg = _cfg()
        assert [fail_wait(cfg, k, None) for k in (1, 2, 3, 4, 5, 6, 60)] == [
            20.0,
            40.0,
            80.0,
            160.0,
            300.0,
            300.0,
            300.0,
        ]
        assert fail_wait(cfg, 1, 7.0) == 20.0  # 짧은 Retry-After 는 밑값이 덮는다
        assert fail_wait(cfg, 1, 90.0) == 90.0
        assert fail_wait(cfg, 1, 600.0) == 600.0  # 상한보다 길어도 원천이 준 값은 지킨다
        assert fail_wait(_cfg(fail_wait_s=0, fail_wait_max_s=0), 3, None) == 0.0

    def test_the_run_waits_what_the_source_asked(self) -> None:
        plan: dict[str, list[BaseException]] = {
            "S01USDT": [SourceDownError("too many", status_code=429, retry_after_s=90.0)],
            "S02USDT": [SourceDownError("too many", status_code=429)],
            "S03USDT": [SourceDownError("too many", status_code=429)],
        }
        source = FlakySource(_names(6), plan)
        out, _store, waits = _run(source, _cfg())
        assert waits == [90.0, 40.0, 80.0] and out.failed == 0 and out.retried == 3

    def test_the_wait_budget_ends_the_run_without_hammering(self) -> None:
        names = _names(6)
        plan: dict[str, list[BaseException]] = {
            name: [SourceDownError("banned", status_code=418) for _ in range(9)] for name in names
        }
        source = FlakySource(names, plan)
        out, store, waits = _run(source, _cfg(retry_budget_s=50))
        # 20 초 쉬고 다음 쉼(40 초)이 상한 50 초를 넘긴다 → 거기서 접는다(남은 넷은 두드리지 않는다)
        assert source.calls == ["S00USDT", "S01USDT"] and waits == [20.0]
        assert (out.action, out.failed) == ("skipped", 6) and "상한" in out.reason
        assert store.data == {}


class _Client:
    """바이낸스 공개 클라이언트 자리 — 부른 차례를 적고, 정해 둔 심볼은 첫 호출에 한도 오류."""

    def __init__(self, events: list[tuple[str, Any]], names: list[str], limited: set[str]) -> None:
        self.events = events
        self.names = names
        self.limited = limited

    async def get_json(self, path: str, params: dict[str, str] | None = None) -> Any:
        if path == "/fapi/v1/exchangeInfo":
            self.events.append(("call", "exchangeInfo"))
            return {
                "symbols": [
                    {
                        "symbol": name,
                        "status": "TRADING",
                        "contractType": "PERPETUAL",
                        "underlyingType": "COIN",
                        "quoteAsset": "USDT",
                    }
                    for name in self.names
                ]
            }
        symbol = (params or {})["symbol"]
        self.events.append(("call", symbol))
        if symbol in self.limited:
            self.limited.discard(symbol)
            raise BinanceApiError(
                "바이낸스 오류 응답(GET /fapi/v1/fundingRate): 429 too many requests",
                status_code=429,
                retry_after_s=3.0,
            )
        return [
            {"fundingTime": int(at.timestamp() * 1000), "fundingRate": str(RATE)} for at in GRID
        ]

    async def aclose(self) -> None:
        return None


PACE = 0.75


class TestRetriesKeepThePace:
    def test_every_call_including_retries_waits_the_pace_first(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        events: list[tuple[str, Any]] = []
        names = _names(8)

        async def pace(seconds: float) -> None:
            events.append(("pace", seconds))

        async def nap(seconds: float) -> None:
            events.append(("wait", seconds))

        monkeypatch.setattr(asyncio, "sleep", pace)  # 원천의 호출 간격 쉼을 적는다(진짜로 안 쉰다)
        client = _Client(events, names, {"S02USDT", "S05USDT"})
        source = BinanceUniverseSource(cast("Any", client), pace_s=PACE, max_tries=1)
        store = MemStore()
        cfg = _cfg(pace_s=PACE, fail_wait_s=1, bulk=False)  # 심볼별 길의 간격을 본다
        out = asyncio.run(run_funding_settles(store, source, RULE, now=NOW, cfg=cfg, sleep=nap))
        assert (out.action, out.failed, out.retried) == ("computed", 0, 2)
        calls = [k for k, ev in enumerate(events) if ev[0] == "call"]
        assert len(calls) == 1 + 8 + 2  # 목록 한 번 + 심볼 여덟 + 다시 받기 둘
        assert all(events[k - 1] == ("pace", PACE) for k in calls)  # 호출마다 간격 쉼이 앞선다
        for name in ("S02USDT", "S05USDT"):
            first = events.index(("call", name))
            # 한도 오류 뒤: 원천이 말한 3 초(밑값 1 초보다 길다)를 쉬고서야 간격 쉼 → 다음 호출
            assert events[first + 1 : first + 3] == [("wait", 3.0), ("pace", PACE)]
            assert [ev for ev in events if ev == ("call", name)] == [("call", name)] * 2
        assert source.calls == len(calls)  # 원천은 스스로 다시 보내지 않았다(max_tries 1)


class TestErrorRecord:
    def test_source_error_carries_status_and_puts_the_reason_first(self) -> None:
        class _Blocked:
            async def get_json(self, path: str, params: dict[str, str] | None = None) -> Any:
                del params
                raise BinanceApiError(
                    f"바이낸스 오류 응답(GET {path}): 403 <html>forbidden</html>",
                    status_code=403,
                    retry_after_s=12.0,
                )

        src = BinanceUniverseSource(cast("Any", _Blocked()), pace_s=0.0, max_tries=1)
        with pytest.raises(UniverseSourceError) as info:
            asyncio.run(src.funding_history("AUSDT", GRID[0], GRID[-1]))
        err = info.value
        assert (err.status_code, err.retry_after_s, src.calls) == (403, 12.0, 1)
        got = error_fields(err)
        assert got["error_type"] == "UniverseSourceError" and got["status"] == 403
        assert got["retry_after_s"] == 12.0
        text = str(got["error"])
        assert text.index("403") < text.index("startTime")  # 이유가 요청 글보다 앞

    def test_fields_walk_the_cause_chain_and_keep_the_tail_of_a_long_text(self) -> None:
        inner = SourceDownError("read timed out", exc_type="ReadTimeout", status_code=None)
        try:
            raise RuntimeError("x" * 500 + " TAIL") from inner
        except RuntimeError as exc:
            got = error_fields(exc)
        assert got["error_type"] == "RuntimeError/ReadTimeout" and got["status"] is None
        assert got["retry_after_s"] is None
        assert str(got["error"]).endswith(" TAIL") and len(str(got["error"])) < 320

    def test_http_layer_reports_retry_after_on_the_error(self) -> None:
        def ban(request: httpx.Request) -> httpx.Response:
            del request
            return httpx.Response(418, text="banned", headers={"Retry-After": "600"})

        def limit(request: httpx.Request) -> httpx.Response:
            del request
            return httpx.Response(429, text="slow down", headers={"Retry-After": "0"})

        async def ask(handler: Any, policy: RetryPolicy) -> OutboundError:
            http = Outbound(
                "X",
                timeout=1.0,
                base_url="https://x.test",
                policy=policy,
                transport=httpx.MockTransport(handler),
            )
            try:
                with pytest.raises(OutboundError) as info:
                    await http.get_json("/p")
                return info.value
            finally:
                await http.aclose()

        banned = asyncio.run(ask(ban, NO_RETRY))  # 다시 안 보내는 상태 — 응답 그대로 오류가 된다
        assert (banned.status_code, banned.retry_after_s) == (418, 600.0)
        fast = RetryPolicy(max_retries=1, base_delay_s=0.0, jitter_s=0.0)
        limited = asyncio.run(ask(limit, fast))  # 다시 보내고도 한도 — 마지막 응답의 값을 싣는다
        assert (limited.status_code, limited.retry_after_s) == (429, 0.0)


class TestConfig:
    def test_block_overrides_defaults_and_unknown_keys_are_refused(self, tmp_path: Path) -> None:
        path = tmp_path / "jobs.yml"
        path.write_text("funding_job:\n  pace_s: 1.5\n  retry_rounds: 2\n", encoding="utf-8")
        cfg = load_funding_job_config(path)
        assert (cfg.pace_s, cfg.retry_rounds) == (1.5, 2) and isinstance(cfg.retry_rounds, int)
        assert cfg.fail_wait_s == FundingJobConfig().fail_wait_s  # 안 적은 칸은 기본값
        assert load_funding_job_config(tmp_path / "none.yml") == FundingJobConfig()
        path.write_text("funding_job:\n  pase_s: 1.5\n", encoding="utf-8")
        with pytest.raises(AnnouncementConfigError):
            load_funding_job_config(path)
        path.write_text("funding_job:\n  fail_wait_s: 30\n  fail_wait_max_s: 10\n", "utf-8")
        with pytest.raises(AnnouncementConfigError):
            load_funding_job_config(path)

    def test_the_shipped_config_loads(self) -> None:
        cfg = load_funding_job_config()  # 설정 파일이 있으면 그 블록 · 없으면 기본값
        assert cfg.source_tries >= 1 and cfg.retry_rounds >= 0 and cfg.pace_s > 0
        # 한도(5 분 500 번) 아래로 — 간격만으로 5 분에 500 번을 못 넘긴다
        assert 300 / cfg.pace_s < 500
