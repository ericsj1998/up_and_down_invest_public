"""정산 펀딩 가운데값 작업 — 시장 펀딩 순위의 재료를 하루 세 번(정산마다) 적는다 (T1060).

보유 일부 확정 선언(`Playbook.market_lock`)이 읽는 **시장 펀딩 순위**는 정산마다 전 종목 펀딩
가운데값에서 나온다(`analysis.indicators.market_lock`). 이 작업은 원천 거래소(선언의 `source` ·
지금은 바이낸스 공개 API · 키 없음)에서 코인 무기한마다 정산 펀딩을 받아, 정산마다 가운데값 한 줄을
`market_funding_settles` 에 적는다. 러너는 읽기만 한다.

🔴 **처음 한 번은 창 전체를 채운다.** 순위는 앞 `window_days` 일 값이 있어야 나온다 — 표가 비어
있으면 그 창(+ 여유 일수)의 빈 정산을 전부 받는다. 끝난 달은 **공개 월간 아카이브**(폐지 심볼 포함 ·
그 정산의 간격 칸 · 연구 자료와 같은 원천)에서, 아카이브가 아직 없는 최근 달은 공개 API(지금 목록의
심볼)에서. 공개 API 만으로 채우면 그 사이 폐지된 심볼이 빠져 가운데값이 달라진다(생존 편향 · T1060
맞대기 `logs/t279/t1060/funding_rank_check.md`). 그 뒤에는 새 정산 하나씩이다(공개 API).

🔴 **부분 자료로 줄을 적지 않는다.** 한 심볼이라도 끝내 못 받으면 그 번엔 아무 줄도 안 적는다 —
다음 정시가 다시 한다(그동안 러너는 그 정산을 모름으로 읽고 확정하지 않는다 · 규칙 #8). 가장 새
정산이 앞 정산보다 종목이 눈에 띄게 적으면(거래소가 아직 다 안 적었다) 그 줄만 다음으로 미룬다.

값 셈은 연구 표(T1059 표 스크립트)와 같다: 요율 x 격자 시간 ÷ 정산 간격 x 100 을
부동소수로 셈하고 가운데값을 그 정확한 십진 표현으로 적는다. 정산 간격은 그 심볼의 앞 정산과의
시간 차로 읽는다(간격이 바뀐 계약도 그 정산의 간격으로 맞춘다).
"""

from __future__ import annotations

import statistics
from array import array
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Protocol

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from updown.analysis.indicators.market_lock import floor_hours
from updown.analysis.playbook.types import FundingRankRule, Playbook
from updown.common.db.models.market import MarketFundingSettle
from updown.common.logging.setup import get_logger

_logger = get_logger("orchestration.rebalancer.funding_job")

FundingRow = tuple[datetime, Decimal | None, int]
"""`(정산 시각, 가운데값 % | None, 종목 수)` — 값이 없는 줄은 종목 0(그 정산에 펀딩이 없었다)."""


@dataclass(frozen=True, slots=True)
class FundingJobConfig:
    """정산 펀딩 작업 설정.

    Attributes:
        pace_s: 원천 호출 사이 최소 간격(초) — 바이낸스 정산 펀딩 길은 IP 마다 5 분 500 번이라
            0.65 초(5 분 약 460 번).
        settle_s: 정산 뒤 이 초가 지나야 그 정산을 받는다(거래소가 그 정산을 적을 틈).
        extra_days: 선언 창(`window_days`) 위에 더 채우는 일수.
        thin_ratio: 가장 새 정산의 종목 수가 앞 정산의 이 비율 아래면 그 줄은 미룬다.
    """

    pace_s: float = 0.65
    settle_s: int = 60
    extra_days: int = 3
    thin_ratio: float = 0.9
    archive_pace_s: float = 0.05
    archive_lag_days: int = 3


class FundingSource(Protocol):
    """정산 펀딩 원천(`marketdata.binance.universe_source.BinanceUniverseSource` 꼴)."""

    async def funding_symbols(self) -> tuple[str, ...]:
        """코인 무기한 이름들."""
        ...

    async def funding_excluded(self) -> tuple[str, ...]:
        """코인 무기한이 **아닌** 이름들(지수 · 전통 자산) — 아카이브 목록에서 뺀다."""
        ...

    async def funding_history(
        self, symbol: str, start: datetime, end: datetime
    ) -> list[tuple[datetime, Decimal]]:
        """`[start, end]` 정산 `(시각, 요율)` 오름차순."""
        ...


class FundingArchive(Protocol):
    """월간 아카이브(`marketdata.binance.funding_archive.BinanceFundingArchive` 꼴)."""

    async def symbols(self) -> tuple[str, ...]:
        """아카이브에 펀딩 폴더가 있는 심볼 전부(폐지 포함)."""
        ...

    async def month(
        self, symbol: str, year: int, month: int
    ) -> list[tuple[datetime, Decimal, Decimal | None]] | None:
        """그 달 `(정산 시각, 요율, 간격 시간 | None)` — 파일이 없으면 None."""
        ...


class FundingStore(Protocol):
    """작업 · 러너가 쓰는 저장소의 꼴(`FundingSettleStore`) — 시험은 메모리 대역을 넣는다."""

    async def settled(self, market: str, start: datetime, end: datetime) -> set[datetime]:
        """`[start, end]` 에 이미 적힌 정산 시각."""
        ...

    async def rows(self, market: str, start: datetime, end: datetime) -> list[FundingRow]:
        """`[start, end]` 줄 오름차순."""
        ...

    async def add(self, market: str, rows: Sequence[FundingRow]) -> None:
        """줄 더하기 — 이미 있는 정산은 그대로 둔다."""
        ...


class FundingSettleStore:
    """`market_funding_settles` 읽기 · 더하기 — 먼저 적힌 값이 남는다."""

    def __init__(self, factory: async_sessionmaker[AsyncSession]) -> None:
        """세션 팩토리를 받는다.

        Args:
            factory: DB 세션 팩토리.
        """
        self._factory = factory

    async def settled(self, market: str, start: datetime, end: datetime) -> set[datetime]:
        """`[start, end]` 에 이미 적힌 정산 시각."""
        async with self._factory() as session:
            got = await session.execute(
                sa.select(MarketFundingSettle.settled_at).where(
                    MarketFundingSettle.market == market,
                    MarketFundingSettle.settled_at >= start,
                    MarketFundingSettle.settled_at <= end,
                )
            )
            return {row[0].astimezone(UTC) for row in got}

    async def rows(self, market: str, start: datetime, end: datetime) -> list[FundingRow]:
        """`[start, end]` 줄 오름차순."""
        async with self._factory() as session:
            got = await session.execute(
                sa.select(
                    MarketFundingSettle.settled_at,
                    MarketFundingSettle.median,
                    MarketFundingSettle.symbols,
                )
                .where(
                    MarketFundingSettle.market == market,
                    MarketFundingSettle.settled_at >= start,
                    MarketFundingSettle.settled_at <= end,
                )
                .order_by(MarketFundingSettle.settled_at)
            )
            return [(row[0].astimezone(UTC), row[1], int(row[2])) for row in got]

    async def add(self, market: str, rows: Sequence[FundingRow]) -> None:
        """줄을 더한다 — 이미 있는 정산은 그대로 둔다."""
        if not rows:
            return
        async with self._factory() as session:
            for k in range(0, len(rows), 1000):
                chunk = [
                    {"market": market, "settled_at": at, "median": median, "symbols": count}
                    for at, median, count in rows[k : k + 1000]
                ]
                await session.execute(
                    pg_insert(MarketFundingSettle).values(chunk).on_conflict_do_nothing()
                )
            await session.commit()


def funding_rules_of(playbooks: Iterable[Playbook]) -> tuple[FundingRankRule, ...]:
    """보유 일부 확정을 선언한 매매법들의 펀딩 순위 정의 — 표 열쇠마다 가장 긴 창 하나.

    Args:
        playbooks: 선언 전부.

    Returns:
        정의들(열쇠 순). 없으면 빈 튜플(= 작업이 할 일이 없다).
    """
    found: dict[str, FundingRankRule] = {}
    for book in playbooks:
        lock = getattr(book, "market_lock", None)
        if lock is None:
            continue
        rule = lock.funding
        held = found.get(rule.table_market)
        if held is None or rule.window_days > held.window_days:
            found[rule.table_market] = rule
    return tuple(found[key] for key in sorted(found))


def settle_grid(start: datetime, end: datetime, hours: int) -> list[datetime]:
    """`[start, end]` 안의 정산 격자 시각(UTC 0 시부터 `hours` 간격) 오름차순."""
    step = timedelta(hours=hours)
    at = floor_hours(start, hours)
    if at < start:
        at += step
    out: list[datetime] = []
    while at <= end:
        out.append(at)
        at += step
    return out


def interval_of(prev: datetime | None, at: datetime, nxt: datetime | None, settle: int) -> float:
    """그 정산의 간격(시간) — 앞 정산과의 차(그 요율이 쌓인 시간)를 먼저 본다.

    Args:
        prev: 같은 심볼의 앞 정산 시각. 없으면 None.
        at: 이 정산 시각.
        nxt: 같은 심볼의 다음 정산 시각. 없으면 None.
        settle: 정산 격자(시간) — 차가 이보다 길면(자료 구멍) 다음 차, 그것도 없으면 이 값.

    Returns:
        간격(시간).
    """
    for edge, here in ((prev, at), (at, nxt)):
        if edge is None or here is None:
            continue
        gap = (here - edge).total_seconds() / 3600
        if 0 < gap <= settle:
            return gap
    return float(settle)


@dataclass(frozen=True, slots=True)
class FundingOutcome:
    """작업 한 번의 결과(로그 · 시험용).

    Attributes:
        market: 표 열쇠.
        action: `exists` · `computed` · `skipped`.
        written: 새로 적은 정산 수.
        symbols: 받으려 한 심볼 수.
        failed: 못 받은 심볼 수.
        deferred: 종목이 얇아 미룬 가장 새 정산(없으면 None).
        reason: `skipped` 의 까닭.
        latest: 이번에 적은 가장 새 정산과 그 가운데값 · 종목 수(관측용).
    """

    market: str
    action: str
    written: int = 0
    symbols: int = 0
    failed: int = 0
    deferred: datetime | None = None
    reason: str = ""
    latest: FundingRow | None = None


def month_after(year: int, month: int) -> datetime:
    """그 달 다음 달 1 일 0 시(UTC)."""
    return datetime(year + month // 12, month % 12 + 1, 1, tzinfo=UTC)


async def _archive_month(
    archive: FundingArchive,
    names: Sequence[str],
    year: int,
    month: int,
    want: Sequence[datetime],
    settle: int,
) -> tuple[list[FundingRow], int, int]:
    """아카이브 한 달 — 그 달 빈 정산들의 가운데값 줄.

    Returns:
        `(줄들, 못 받은 심볼 수, 파일이 있던 심볼 수)`. 파일이 하나도 없으면(아직 안 냈다) 줄 없음.
    """
    wanted = set(want)
    values: dict[datetime, array[float]] = {at: array("d") for at in want}
    failed = hits = 0
    for name in names:
        try:
            rows = await archive.month(name, year, month)
        except Exception as exc:
            failed += 1
            _logger.warning(
                "funding_archive_failed",
                payload={"symbol": name, "month": f"{year}-{month:02d}", "error": str(exc)[:120]},
            )
            continue
        if rows is None:
            continue
        hits += 1
        for k, (at, rate, hours) in enumerate(rows):
            if at not in wanted:
                continue
            if hours is not None and hours > 0:
                span = float(hours)
            else:
                prev = rows[k - 1][0] if k > 0 else None
                nxt = rows[k + 1][0] if k + 1 < len(rows) else None
                span = interval_of(prev, at, nxt, settle)
            values[at].append(float(rate) * float(settle) / span * 100)
    if failed or not hits:
        return [], failed, hits
    out: list[FundingRow] = []
    for at in want:
        bucket = sorted(values[at])
        out.append(
            (at, Decimal(statistics.median(bucket)), len(bucket)) if bucket else (at, None, 0)
        )
    return out, 0, hits


async def run_funding_settles(
    store: FundingStore,
    source: FundingSource,
    rule: FundingRankRule,
    *,
    now: datetime,
    cfg: FundingJobConfig,
    archive: FundingArchive | None = None,
) -> FundingOutcome:
    """창 안의 빈 정산 줄을 받아 적는다 — 다 있으면 원천에 묻지 않는다.

    Args:
        store: 저장소.
        source: 원천(공개 API · 지금 목록의 심볼).
        rule: 펀딩 순위 정의(`funding_rules_of`).
        now: 지금(UTC · 결정론 시험을 위해 받는다).
        cfg: 설정.
        archive: 월간 아카이브(폐지 심볼 포함). 주면 끝난 지 `archive_lag_days` 가 지난 달의 빈
            정산은 아카이브에서 받는다(처음 채우기의 생존 편향을 없앤다). 그 달 파일이 하나도 없으면
            (아직 안 냈다) 공개 API 로 받는다.

    Returns:
        무엇을 했는지(아카이브 · 공개 API 로 적은 줄을 합쳐 센다).
    """
    market = rule.table_market
    settle = rule.settle_hours
    latest = floor_hours(now - timedelta(seconds=cfg.settle_s), settle)
    first = now - timedelta(days=rule.window_days + cfg.extra_days)
    targets = settle_grid(first, latest, settle)
    have = await store.settled(market, targets[0], latest) if targets else set[datetime]()
    missing = [at for at in targets if at not in have]
    if not missing:
        return FundingOutcome(market=market, action="exists")
    archived = 0
    if archive is not None:
        lag = timedelta(days=cfg.archive_lag_days)
        months = sorted(
            {(at.year, at.month) for at in missing if month_after(at.year, at.month) + lag <= now}
        )
        if months:
            excluded = set(await source.funding_excluded())
            names = [
                name
                for name in await archive.symbols()
                if name.endswith("USDT") and name not in excluded
            ]
            done: set[datetime] = set()
            for year, month in months:
                want = [at for at in missing if (at.year, at.month) == (year, month)]
                rows, failed, hits = await _archive_month(archive, names, year, month, want, settle)
                if failed:
                    # 부분 자료로 안 적는다 — 그 달과 뒤 달은 다음 정시가 다시 받는다.
                    return FundingOutcome(
                        market=market,
                        action="skipped" if not archived else "computed",
                        written=archived,
                        symbols=len(names),
                        failed=failed,
                        reason=f"아카이브 {year}-{month:02d} 를 다 못 받았다 — 부분으로 안 적는다",
                    )
                if not hits:
                    continue  # 그 달 파일을 아직 안 냈다 — 공개 API 길이 받는다
                await store.add(market, rows)
                archived += len(rows)
                done.update(want)
            missing = [at for at in missing if at not in done]
            if not missing:
                return FundingOutcome(
                    market=market, action="computed", written=archived, symbols=len(names)
                )
    symbols = await source.funding_symbols()
    start = missing[0] - timedelta(hours=settle + 1)
    end = missing[-1]
    want = set(missing)
    values: dict[datetime, array[float]] = {at: array("d") for at in missing}
    failed = 0
    for symbol in symbols:
        try:
            rows = await source.funding_history(symbol, start, end)
        except Exception as exc:
            failed += 1
            _logger.warning(
                "funding_settle_symbol_failed", payload={"symbol": symbol, "error": str(exc)[:120]}
            )
            continue
        for k, (at, rate) in enumerate(rows):
            if at not in want:
                continue
            prev = rows[k - 1][0] if k > 0 else None
            nxt = rows[k + 1][0] if k + 1 < len(rows) else None
            hours = interval_of(prev, at, nxt, settle)
            # 연구 표와 같은 순서의 부동소수 셈(요율 x 격자 ÷ 간격 x 100)
            values[at].append(float(rate) * float(settle) / hours * 100)
    if failed:
        return FundingOutcome(
            market=market,
            action="skipped" if not archived else "computed",
            written=archived,
            symbols=len(symbols),
            failed=failed,
            reason="못 받은 심볼이 있다 — 부분 자료로 줄을 안 적는다",
        )
    out: list[FundingRow] = []
    deferred: datetime | None = None
    for at in missing:
        bucket = sorted(values[at])
        if at == latest:
            floor_count = await _previous_count(store, market, out, at, settle)
            if not bucket or len(bucket) < cfg.thin_ratio * floor_count:
                # 거래소가 그 정산을 아직 다 안 적었다 — 다음 정시가 다시 받는다.
                deferred = at
                continue
        if not bucket:
            out.append((at, None, 0))
            continue
        out.append((at, Decimal(statistics.median(bucket)), len(bucket)))
    if not out:
        return FundingOutcome(
            market=market,
            action="skipped" if not archived else "computed",
            written=archived,
            symbols=len(symbols),
            deferred=deferred,
            reason="새 정산이 아직 얇다 — 다음에 다시",
        )
    await store.add(market, out)
    return FundingOutcome(
        market=market,
        action="computed",
        written=archived + len(out),
        symbols=len(symbols),
        deferred=deferred,
        latest=out[-1],
    )


async def _previous_count(
    store: FundingStore, market: str, out: Sequence[FundingRow], at: datetime, settle: int
) -> int:
    """`at` 바로 앞 정산의 종목 수 — 이번에 낸 줄에 있으면 그것, 없으면 표에서(없으면 0)."""
    before = at - timedelta(hours=settle)
    for row in reversed(out):
        if row[0] == before:
            return row[2]
    got = await store.rows(market, before, before)
    return got[-1][2] if got else 0


__all__ = [
    "FundingArchive",
    "FundingJobConfig",
    "FundingOutcome",
    "FundingRow",
    "FundingSettleStore",
    "FundingSource",
    "FundingStore",
    "funding_rules_of",
    "interval_of",
    "run_funding_settles",
    "settle_grid",
]
