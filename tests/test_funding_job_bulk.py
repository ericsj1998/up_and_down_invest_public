"""T1172 — 정산 펀딩의 전 종목 길: 쪽 넘김 · 심볼별 길과 같은 줄 · 물러서기 (플랫폼 장치).

가짜 거래소는 공개 응답으로 확인한 규칙대로 답한다(2026-12-04): 창 양끝 포함 · 찍힌 ms 오름차순 ·
같은 ms 안은 심볼 이름순 · `limit` 까지. 값은 장치를 재는 중립 값이다.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest

from updown.analysis.announcements import AnnouncementConfigError
from updown.analysis.indicators.market_lock import funding_mean
from updown.analysis.playbook.types import FundingRankRule
from updown.marketdata.binance import universe_source
from updown.marketdata.binance.client import BinanceApiError
from updown.marketdata.binance.universe_source import BinanceUniverseSource, UniverseSourceError
from updown.orchestration.rebalancer import market_event_job
from updown.orchestration.rebalancer.funding_job import (
    FundingJobConfig,
    FundingOutcome,
    load_funding_job_config,
    run_funding_settles,
)
from updown.orchestration.walkforward import live_runner as lr

H = timedelta(hours=1)
RULE = FundingRankRule("SRC", 8, 1, 1, 3, 1)
NOW = datetime(2026, 3, 2, 1, 30, tzinfo=UTC)
FIRST = datetime(2026, 2, 26, 16, tzinfo=UTC)  # 창(2 월 27 일 8 시 ~)보다 앞에서 시작
LATEST = datetime(2026, 3, 2, 0, tzinfo=UTC)
SETTLES = 9
PATH = "/fapi/v1/fundingRate"

Row = tuple[str, int, str]
"""`(심볼, 찍힌 ms, 요율 글)`."""


def ms(at: datetime) -> int:
    return int(at.timestamp() * 1000)


def series(symbol: str, hours: int, rate: str, *, late_ms: int = 0) -> list[Row]:
    """`FIRST` 부터 `LATEST` 까지 `hours` 간격 정산 — 정각보다 `late_ms` 늦게 찍힌다."""
    out: list[Row] = []
    at = FIRST
    while at <= LATEST:
        out.append((symbol, ms(at) + late_ms, rate))
        at += hours * H
    return out


class Exchange:
    """바이낸스 공개 클라이언트 자리 — 정산 펀딩 길을 확인한 규칙대로 답하고 부른 것을 적는다."""

    def __init__(self, rows: list[Row], *, extra_listed: tuple[str, ...] = ()) -> None:
        self.rows = rows
        coins = {r[0] for r in rows if r[0].endswith("USDT")} - {"IDXUSDT"}
        self.coins = sorted(coins | set(extra_listed))
        self.calls: list[dict[str, str]] = []
        self.bulk_error: BaseException | None = None
        self.bulk_hide: Callable[[Row], bool] | None = None
        self.shuffle = False

    async def get_json(self, path: str, params: dict[str, str] | None = None) -> Any:
        if path == "/fapi/v1/exchangeInfo":
            listed = [(name, "PERPETUAL", "COIN", "USDT") for name in self.coins]
            listed.append(("IDXUSDT", "PERPETUAL", "INDEX", "USDT"))  # 코인이 아닌 계약
            listed.append(("AAAUSDC", "PERPETUAL", "COIN", "USDC"))  # 다른 결제 통화
            return {
                "symbols": [
                    {
                        "symbol": name,
                        "status": "TRADING",
                        "contractType": kind,
                        "underlyingType": under,
                        "quoteAsset": quote,
                    }
                    for name, kind, under, quote in listed
                ]
            }
        assert path == PATH and params is not None
        self.calls.append(dict(params))
        lo, hi, limit = int(params["startTime"]), int(params["endTime"]), int(params["limit"])
        if "symbol" in params:
            rows = [r for r in self.rows if r[0] == params["symbol"]]
        else:
            if self.bulk_error is not None:
                raise self.bulk_error
            hide = self.bulk_hide
            rows = [r for r in self.rows if hide is None or not hide(r)]
        picked = sorted((r for r in rows if lo <= r[1] <= hi), key=lambda r: (r[1], r[0]))[:limit]
        if self.shuffle and "symbol" not in params:
            picked = picked[::-1]
        return [{"symbol": s, "fundingTime": at, "fundingRate": rate} for s, at, rate in picked]

    async def aclose(self) -> None:
        return None

    def bulk_calls(self) -> list[dict[str, str]]:
        return [c for c in self.calls if "symbol" not in c]

    def symbol_calls(self) -> list[dict[str, str]]:
        return [c for c in self.calls if "symbol" in c]


def _source(exchange: Exchange) -> BinanceUniverseSource:
    return BinanceUniverseSource(cast("Any", exchange), pace_s=0.0, max_tries=1)


async def _pages(src: BinanceUniverseSource, start: datetime, end: datetime) -> list[Any]:
    return [row for page in [p async for p in src.funding_pages(start, end)] for row in page]


class TestPages:
    """읽개의 쪽 넘김 — 쪽이 ms 묶음 중간에서 끊겨도 빠짐 · 겹침이 없다."""

    def _rows(self) -> list[Row]:
        # 정산마다 다섯 심볼이 같은 ms(정각 + 6 ms)에 찍힌다 — 쪽 크기 7 이면 묶음 중간에서 끊긴다
        rows: list[Row] = []
        for k in range(5):
            rows += series(f"S{k}USDT", 8, f"0.000{k + 1}", late_ms=6)
        return rows

    def test_a_page_cut_inside_a_ms_group_loses_and_repeats_nothing(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(universe_source, "_FUNDING_PAGE", 7)
        exchange = Exchange(self._rows())
        got = asyncio.run(_pages(_source(exchange), FIRST, LATEST))
        want = [
            (s, datetime.fromtimestamp((at - 6) / 1000, tz=UTC), Decimal(rate))
            for s, at, rate in sorted(exchange.rows, key=lambda r: (r[1], r[0]))
        ]
        assert got == want  # 55 줄 전부 · 한 번씩 · 시각 순 · 분 단위로 맞춘 시각
        calls = exchange.bulk_calls()
        assert len(calls) > len(want) // 7  # 겹쳐 묻는 만큼 호출이 는다
        assert all(c["limit"] == "7" and "symbol" not in c for c in calls)
        # 다음 쪽은 앞 쪽 마지막 ms **부터**(포함) 묻는다 — `+ 1` 이면 묶음의 남은 줄이 빠진다
        assert calls[1]["startTime"] == str(ms(FIRST + 8 * H) + 6)

    def test_the_window_is_widened_by_the_minute_rounding(self) -> None:
        rows = series("AUSDT", 8, "0.0001", late_ms=6)
        rows.append(("AUSDT", ms(LATEST) + 40_000, "0.0009"))  # 40 초 늦음 — 다음 분의 줄
        exchange = Exchange(rows)
        got = asyncio.run(_pages(_source(exchange), FIRST, LATEST))
        assert got[-1] == ("AUSDT", LATEST, Decimal("0.0001"))  # 정각 + 6 ms 는 그 정각의 정산
        (call,) = exchange.bulk_calls()
        assert call["endTime"] == str(ms(LATEST) + 29_999)
        assert call["startTime"] == str(ms(FIRST) - 30_000)

    def test_a_ms_group_larger_than_a_page_is_refused(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(universe_source, "_FUNDING_PAGE", 4)
        exchange = Exchange(self._rows())  # 묶음 5 > 쪽 4 — 시각으로는 못 넘긴다
        with pytest.raises(UniverseSourceError, match="한 쪽"):
            asyncio.run(_pages(_source(exchange), FIRST, LATEST))

    def test_unordered_or_malformed_rows_are_refused(self) -> None:
        exchange = Exchange(self._rows())
        exchange.shuffle = True
        with pytest.raises(UniverseSourceError, match="시각 순서"):
            asyncio.run(_pages(_source(exchange), FIRST, LATEST))
        broken = Exchange([("AUSDT", ms(LATEST), "not-a-number")])
        with pytest.raises(UniverseSourceError, match="행 모양"):
            asyncio.run(_pages(_source(broken), FIRST, LATEST))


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


def _market(*, late_ms: int = 0) -> list[Row]:
    """간격이 섞인 시장 — 8 시간 여섯 · 4 시간 둘 · 1 시간 하나 · 목록 밖 계약 둘."""
    rows: list[Row] = []
    for k in range(6):
        rows += series(f"E{k}USDT", 8, f"0.000{k + 1}", late_ms=late_ms)
    rows += series("F0USDT", 4, "0.0002", late_ms=late_ms)
    rows += series("F1USDT", 4, "-0.0003", late_ms=late_ms)
    rows += series("G0USDT", 1, "0.00005", late_ms=late_ms)
    rows += series("IDXUSDT", 8, "0.5", late_ms=late_ms)  # 코인이 아닌 계약 — 모집단 밖
    rows += series("AAAUSDC", 8, "0.7", late_ms=late_ms)  # 다른 결제 통화 — 모집단 밖
    return rows


def _run(
    exchange: Exchange, *, store: MemStore | None = None, **over: Any
) -> tuple[FundingOutcome, MemStore]:
    base: dict[str, Any] = {"pace_s": 0, "settle_s": 0, "extra_days": 0, "fail_wait_s": 0}
    cfg = FundingJobConfig(**(base | over))
    store = store or MemStore()
    out = asyncio.run(run_funding_settles(store, _source(exchange), RULE, now=NOW, cfg=cfg))
    return out, store


class TestPerSymbolWindow:
    """심볼별 길도 같은 창 규칙 — 정각보다 늦게 찍힌 `end` 의 정산이 온다."""

    def test_per_symbol_asks_the_same_widened_window(self) -> None:
        exchange = Exchange(series("AUSDT", 8, "0.0001", late_ms=6))
        got = asyncio.run(_source(exchange).funding_history("AUSDT", FIRST, LATEST))
        assert got[0] == (FIRST, Decimal("0.0001")) and got[-1] == (LATEST, Decimal("0.0001"))
        assert len(got) == 11  # 정산 열하나 전부 — 끝의 정산(정각 + 6 ms)이 빠지지 않는다
        (call,) = exchange.symbol_calls()
        assert call["startTime"] == str(ms(FIRST) - 30_000)
        assert call["endTime"] == str(ms(LATEST) + 29_999)

    def test_a_settlement_outside_the_asked_minutes_is_not_dragged_in(self) -> None:
        # 창이 분 단위가 아니면 넓혀 물은 범위에 창 밖 정산이 든다 — 맞춘 시각으로 다시 거른다
        rows = series("AUSDT", 8, "0.0001", late_ms=6)
        late_start, early_end = FIRST + timedelta(seconds=20), LATEST - timedelta(seconds=15)
        src = _source(Exchange(rows))
        each = asyncio.run(src.funding_history("AUSDT", late_start, early_end))
        bulk = asyncio.run(_pages(src, late_start, early_end))
        want = [FIRST + 8 * H * k for k in range(1, 10)]  # 첫 정산 · 끝 정산(창 밖)은 안 든다
        assert [at for at, _rate in each] == want
        assert [at for _symbol, at, _rate in bulk] == want


class TestJobUsesTheBulkPath:
    @pytest.mark.parametrize("late_ms", [0, 6])
    def test_bulk_rows_equal_the_per_symbol_rows_to_the_digit(self, late_ms: int) -> None:
        rows = _market(late_ms=late_ms)
        rows.append(("E0USDT", ms(LATEST - 8 * H) + 5, "0.0099"))  # 같은 분의 둘째 줄 — 먼저 것만
        bulk_x = Exchange(rows, extra_listed=("GONEUSDT",))  # 목록엔 있고 줄은 없는 심볼
        each_x = Exchange(rows, extra_listed=("GONEUSDT",))
        bulk, bulk_store = _run(bulk_x)
        each, each_store = _run(each_x, bulk=False)
        assert (bulk.via, bulk.action, bulk.failed) == ("bulk", "computed", 0)
        assert (each.via, each.action, each.failed) == ("symbols", "computed", 0)
        assert bulk_store.data == each_store.data and len(bulk_store.data) == SETTLES
        assert {count for _m, count in bulk_store.data.values()} == {9}  # 목록 밖 둘은 안 든다
        assert bulk_x.symbol_calls() == [] and len(bulk_x.bulk_calls()) == bulk.pages == 1
        assert each_x.bulk_calls() == [] and len(each_x.symbol_calls()) == 10
        assert bulk.written == each.written == SETTLES and bulk.latest == each.latest

    def test_bulk_writes_a_newest_settlement_stamped_a_few_ms_late(self) -> None:
        # 거래소는 정산을 정각보다 몇 ms 늦게 찍는다 — 창 끝을 정각으로 물으면 가장 새 정산이 빠진다
        exchange = Exchange(_market(late_ms=6))
        out, store = _run(exchange)
        assert (out.via, out.deferred, out.written) == ("bulk", None, SETTLES)
        assert store.data[LATEST][1] == 9 and out.latest is not None and out.latest[0] == LATEST
        _ref, on_time = _run(Exchange(_market()))
        assert store.data == on_time.data  # 늦게 찍혀도 정각에 찍힌 것과 같은 줄

    def test_a_failed_bulk_call_falls_back_to_the_per_symbol_path(self) -> None:
        exchange = Exchange(_market())
        exchange.bulk_error = BinanceApiError("403 <html>forbidden</html>", status_code=403)
        out, store = _run(exchange)
        _ref, want = _run(Exchange(_market()), bulk=False)
        assert (out.via, out.pages, out.action) == ("symbols", 0, "computed")
        assert store.data == want.data
        assert len(exchange.bulk_calls()) == 1 and len(exchange.symbol_calls()) == 9

    def test_a_short_bulk_answer_is_thrown_away_before_the_per_symbol_path(self) -> None:
        exchange = Exchange(_market())
        hole = ms(LATEST - 16 * H)
        # 전 종목 길에서만 한 정산의 줄이 거의 다 빠진다(쪽이 빠진 꼴) — 9 가운데 1 만 남는다
        exchange.bulk_hide = lambda row: row[1] == hole and row[0] != "E0USDT"
        out, store = _run(exchange)
        _ref, want = _run(Exchange(_market()), bulk=False)
        assert out.via == "symbols" and store.data == want.data
        assert {count for _m, count in store.data.values()} == {9}  # 버린 값이 두 번 들지 않는다

    def test_an_empty_bulk_answer_is_not_taken_as_no_funding(self) -> None:
        def hide_all(row: Row) -> bool:
            del row
            return True

        exchange = Exchange(_market())
        exchange.bulk_hide = hide_all
        out, store = _run(exchange)
        assert out.via == "symbols" and len(store.data) == SETTLES
        assert all(count == 9 for _m, count in store.data.values())

    def test_a_thin_newest_settlement_is_still_deferred(self) -> None:
        rows = [r for r in _market() if r[1] != ms(LATEST) or r[0] == "E0USDT"]  # 거래소가 덜 적음
        out, store = _run(Exchange(rows))
        assert out.deferred == LATEST and LATEST not in store.data
        assert len(store.data) == SETTLES - 1 and out.via == "symbols"

    def test_the_first_window_row_is_checked_against_the_table(self) -> None:
        before = datetime(2026, 2, 27, 0, tzinfo=UTC)  # 창 바로 앞 정산 — 표에 30 종목으로 있다
        store = MemStore()
        store.data[before] = (Decimal("0.01"), 30)
        out, _store = _run(Exchange(_market()), store=store)
        assert out.via == "symbols"  # 9 < 30 x 0.9 — 전 종목 길의 값을 믿지 않고 다시 받는다
        loose = MemStore()
        loose.data[before] = (Decimal("0.01"), 30)
        out, _store = _run(Exchange(_market()), store=loose, bulk_min_ratio=0.2)
        assert out.via == "bulk"  # 9 ≥ 30 x 0.2

    def test_the_switch_turns_the_bulk_path_off(self) -> None:
        exchange = Exchange(_market())
        out, _store = _run(exchange, bulk=False)
        assert out.via == "symbols" and exchange.bulk_calls() == []


def _coin(*, newest: bool = True) -> list[Row]:
    """8 시간 계약 하나 — 정각 + 6 ms 에 찍히고 가장 새 정산만 요율이 다르다(평균에 드는지 본다)."""
    rows = series("E0USDT", 8, "0.0001", late_ms=6)[:-1]
    if newest:
        rows.append(("E0USDT", ms(LATEST) + 6, "0.0004"))
    return rows


class TestCallersAtTheSettlementHour:
    """심볼별 읽기를 쓰는 다른 두 곳 — 정산 정시에 그 정산을 읽고, 격자가 어긋나지 않는다."""

    def _means(self, exchange: Exchange, at: datetime) -> dict[str, Decimal | None]:
        src = _source(exchange)

        async def funding(name: str, start: datetime, end: datetime) -> Any:
            return await src.funding_history(name, start, end)

        rule = cast("Any", SimpleNamespace(pick_hours=24))
        cfg = market_event_job.MarketEventJobConfig()
        got = market_event_job._means(  # pyright: ignore[reportPrivateUsage]
            rule, frozenset({"E0USDT"}), funding, at, cfg
        )
        return asyncio.run(got)

    def test_symbol_means_take_the_settlement_at_the_hour(self) -> None:
        got = self._means(Exchange(_coin()), LATEST)
        # 앞 24 시간 정산 셋 = 0.01% · 0.01% · 0.04%(정각의 정산) → 평균 0.02%
        assert got == {"E0USDT": Decimal("0.02")}
        between = self._means(Exchange(_coin()), LATEST - 3 * H)  # 정산 사이 시각 — 그대로
        assert between == {"E0USDT": Decimal("0.01")}

    def test_symbol_means_still_wait_when_the_exchange_has_not_posted(self) -> None:
        with pytest.raises(market_event_job.MarketEventFeedError, match="아직 없다"):
            self._means(Exchange(_coin(newest=False)), LATEST)

    def _read(
        self, monkeypatch: pytest.MonkeyPatch, exchange: Exchange, at: datetime
    ) -> tuple[tuple[datetime, Decimal], ...] | None:
        def source(*, pace_s: float = 0.0) -> BinanceUniverseSource:
            del pace_s
            return _source(exchange)

        monkeypatch.setattr(lr, "universe_source", source)
        lr._COIN_FUNDING.clear()  # pyright: ignore[reportPrivateUsage]
        lr._COIN_FUNDING_MISS.clear()  # pyright: ignore[reportPrivateUsage]
        return asyncio.run(lr.coin_funding_now("BINANCE", "E0_USDT", at, 48))

    def test_board_reading_takes_the_settlement_at_the_hour_on_the_grid(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        got = self._read(monkeypatch, Exchange(_coin()), LATEST)
        assert got is not None
        # 앞 48 시간(양끝 포함) 정산 일곱 — 전부 8 시간 격자 정각 · 미래 줄 없음 · 끝이 정각의 정산
        assert [at for at, _v in got] == [LATEST - 8 * H * k for k in range(6, -1, -1)]
        assert got[-1] == (LATEST, Decimal("0.04")) and got[-2][1] == Decimal("0.01")
        assert funding_mean(got, LATEST, 24) == Decimal("0.02")

    def test_board_reading_between_settlements_is_unchanged(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        at = LATEST - 3 * H  # 21 시 — 다음 정산(0 시)은 아직 미래다
        got = self._read(monkeypatch, Exchange(_coin()), at)
        assert got is not None and got[-1][0] == LATEST - 8 * H
        assert all(when <= at for when, _v in got)

    def test_board_reading_waits_when_the_exchange_has_not_posted(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        assert self._read(monkeypatch, Exchange(_coin(newest=False)), LATEST) is None


class TestConfig:
    def test_bulk_keys_are_read_and_checked(self, tmp_path: Path) -> None:
        path = tmp_path / "jobs.yml"
        path.write_text("funding_job:\n  bulk: false\n  bulk_min_ratio: 0.8\n", encoding="utf-8")
        cfg = load_funding_job_config(path)
        assert cfg.bulk is False and cfg.bulk_min_ratio == 0.8
        assert FundingJobConfig().bulk is True
        path.write_text("funding_job:\n  bulk: 1\n", encoding="utf-8")
        with pytest.raises(AnnouncementConfigError):
            load_funding_job_config(path)
        with pytest.raises(AnnouncementConfigError):
            FundingJobConfig(bulk_min_ratio=0)
