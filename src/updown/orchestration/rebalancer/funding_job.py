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

🔴 **못 받은 심볼은 그 돌림 안에서 다시 받는다** (T1171 · 2026-12-04). 심볼이 수백 개라 몇 % 만
못 받아도 "한 번에 전부" 는 사실상 안 나온다(실서버 첫 돌림 655 가운데 116 실패 · 줄 0). 못 받으면
쉬고(잇달아 못 받으면 두 배씩 · 원천이 `Retry-After` 를 주면 그 값을 지킨다) 한 바퀴 뒤 못 받은
것만 다시 받는다. 바퀴 수 · 쉰 시간 합에 상한이 있고, 그래도 남으면 위 원칙대로 안 적는다. 공개 API
길은 심볼을 다 받아야 줄이 나오므로 돌림이 끊기면(재기동) 받은 것은 버려지고 다음 돌림이 전부 다시
받는다(아카이브 길은 달마다 적으므로 적힌 달은 다시 안 받는다).

🔴 **공개 API 는 전 종목 길을 먼저 쓴다** (T1172 · 2026-12-04). 심볼 없이 부르면 정산 하나(전 종목
약 800 줄)가 호출 한 번에 온다 — 심볼마다 부르는 꼴(수백 번 · 5 분 약 460 번)은 실서버 IP 에서
주기적으로 403 으로 거절당했다. 모집단은 같은 심볼 목록으로 거르고 셈도 같다 — 같은 닷새 창을 두
길로 받아 맞대니 심볼마다 받은 줄이 같고 적는 줄도 글자까지 같았다(정산 15 개 모두). 두 길은 같은
창 규칙으로 묻는다: 거래소가 정산을 정각보다 몇 ms 늦게 찍어서 창 끝을 정각으로 물으면 가장 새
정산이 안 온다(심볼별 길이 처음에 그랬다 — 가장 새 정산을 늘 미뤘다) → 분 맞춤의 반올림 폭만큼
넓혀 묻는다. 전 종목 길을 못 받거나(오류) 받은 종목 수가 앞 정산보다 눈에 띄게 모자라면 까닭을
남기고 심볼별 길(위 다시 받기)로 물러선다. 어느 길로 받았는지는 결과 `via` 에 있다.

🔴 **전 종목 길이 거절당하면 물러서지 않는다** (T1222 · 2026-12-07). 응답이 방화벽 403 · IP 차단
418(`REFUSED_STATUSES`)이면 그 순간 이 IP 가 막힌 것이다 — 심볼별 길은 같은 주소를 심볼 수만큼
(수백 번) 더 부르는 꼴이라 막힘을 다시 부르고, 같은 주소를 쓰는 다른 작업(시장 상태 발동 사건의
펀딩 읽기)까지 그 정시에 못 받게 만든다. 그 돌림은 줄을 안 적고 접는다(못 받은 수 = 심볼 전부 ·
경고) — 다음 정시 점검이 전 종목 길로 다시 받는다. 시간 초과 · 5xx · 모양 오류처럼 거절이 아닌
실패는 지금처럼 심볼별 길로 물러선다.

값 셈은 연구 표(T1059 표 스크립트)와 같다: 요율 x 격자 시간 ÷ 정산 간격 x 100 을
부동소수로 셈하고 가운데값을 그 정확한 십진 표현으로 적는다. 정산 간격은 그 심볼의 앞 정산과의
시간 차로 읽는다(간격이 바뀐 계약도 그 정산의 간격으로 맞춘다).
"""

from __future__ import annotations

import asyncio
import statistics
from array import array
from collections.abc import AsyncIterator, Awaitable, Callable, Iterable, Sequence
from dataclasses import dataclass, field, fields
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any, Protocol, cast

import sqlalchemy as sa
import yaml
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from updown.analysis.announcements import DEFAULT_CONFIG_PATH, AnnouncementConfigError
from updown.analysis.indicators.market_lock import floor_hours
from updown.analysis.playbook.types import FundingRankRule, Playbook
from updown.common.db.models.market import MarketFundingSettle
from updown.common.http.outbound import REFUSED_STATUSES
from updown.common.logging.setup import get_logger

_logger = get_logger("orchestration.rebalancer.funding_job")

FundingRow = tuple[datetime, Decimal | None, int]
"""`(정산 시각, 가운데값 % | None, 종목 수)` — 값이 없는 줄은 종목 0(그 정산에 펀딩이 없었다)."""

_WAIT_DOUBLINGS = 16
"""잇달아 못 받을 때 쉼을 두 배로 늘리는 횟수의 상한 — 셈이 넘치지 않게(값은 설정 상한이 묶는다)."""
_ERROR_TEXT = 300
"""기록에 남기는 오류 글 길이 — 넘으면 앞 절반과 꼬리 절반을 남긴다(요청 글에 이유가 안 묻히게)."""
_CAUSE_DEPTH = 6
"""오류의 원인 사슬을 따라 내려가는 깊이의 상한."""


@dataclass(frozen=True, slots=True)
class FundingJobConfig:
    """정산 펀딩 작업 설정(`config/announcements.yml` 의 `funding_job` 블록 · 없으면 이 기본값).

    Attributes:
        pace_s: 원천 호출 사이 최소 간격(초) — 바이낸스 정산 펀딩 길은 IP 마다 5 분 500 번이라
            0.65 초(5 분 약 460 번). 다른 IP 에서 이 간격으로 심볼 655 개가 실패 없이 받아졌다
            (2026-12-04 실측 · 459.5 초). 늘리면 한도 여유는 생기지만 정산 정시의 줄이 그만큼 늦게
            적힌다 — 그 줄을 정시 뒤 몇 분 안에 읽는 작업이 있으면 같이 따져야 한다.
        settle_s: 정산 뒤 이 초가 지나야 그 정산을 받는다(거래소가 그 정산을 적을 틈).
        extra_days: 선언 창(`window_days`) 위에 더 채우는 일수.
        thin_ratio: 가장 새 정산의 종목 수가 앞 정산의 이 비율 아래면 그 줄은 미룬다.
        archive_pace_s: 월간 아카이브 요청 사이 최소 간격(초).
        archive_lag_days: 달이 끝나고 이 일수가 지나야 그 달을 아카이브에서 받는다.
        source_tries: 원천 읽개가 호출 하나를 스스로 다시 보내는 횟수. 1 = 다시 받기는 이 작업만
            한다(막힌 동안 같은 호출을 거듭 두드리지 않는다).
        retry_rounds: 못 받은 심볼만 모아 다시 받는 바퀴 수(첫 바퀴 뒤). 0 이면 다시 안 받는다.
        fail_wait_s: 심볼 하나를 못 받은 뒤 다음 호출까지 쉬는 초 — 잇달아 못 받으면 두 배씩.
        fail_wait_max_s: 그 쉼의 상한(초). 원천이 `Retry-After` 를 더 길게 주면 그 값을 지킨다.
        retry_budget_s: 한 돌림에서 못 받아 쉰 초의 합 상한 — 다음 쉼이 이를 넘기면 그 돌림을
            접는다(줄을 안 적고 다음 정시가 다시).
        bulk: 전 종목 길(심볼 없이 한 번에 · 정산 하나에 호출 두세 번)을 먼저 쓴다. 거짓이면
            심볼별 길만 쓴다. 이 길이 거절(403 · 418)당한 돌림은 심볼별 길로 물러서지 않고 접는다.
        bulk_min_ratio: 전 종목 길로 받은 어느 정산의 종목 수가 바로 앞 정산의 이 비율 아래면
            그 길의 값을 버리고 심볼별 길로 다시 받는다(쪽이 빠져 조용히 모자란 값을 막는다).
    """

    pace_s: float = 0.65
    settle_s: int = 60
    extra_days: int = 3
    thin_ratio: float = 0.9
    archive_pace_s: float = 0.05
    archive_lag_days: int = 3
    source_tries: int = 1
    retry_rounds: int = 3
    fail_wait_s: float = 20.0
    fail_wait_max_s: float = 300.0
    retry_budget_s: float = 2400.0
    bulk: bool = True
    bulk_min_ratio: float = 0.9

    def __post_init__(self) -> None:
        """값이 말이 되는지 — 띄우기 전에 터뜨린다(절대 규칙 #8)."""
        if not 0 < self.bulk_min_ratio <= 1:
            raise AnnouncementConfigError(
                f"funding_job.bulk_min_ratio({self.bulk_min_ratio}) 는 0 초과 1 이하"
            )
        if self.pace_s < 0 or self.archive_pace_s < 0:
            raise AnnouncementConfigError(
                f"funding_job 간격이 음수다: {self.pace_s} · {self.archive_pace_s}"
            )
        if self.source_tries < 1 or self.retry_rounds < 0:
            raise AnnouncementConfigError(
                f"funding_job.source_tries({self.source_tries}) ≥ 1 · "
                f"retry_rounds({self.retry_rounds}) ≥ 0 이어야 한다"
            )
        if self.fail_wait_s < 0 or self.fail_wait_max_s < self.fail_wait_s:
            raise AnnouncementConfigError(
                f"funding_job.fail_wait_s({self.fail_wait_s}) ≥ 0 · "
                f"fail_wait_max_s({self.fail_wait_max_s}) ≥ fail_wait_s 이어야 한다"
            )
        if self.retry_budget_s < 0:
            raise AnnouncementConfigError(f"funding_job.retry_budget_s: {self.retry_budget_s}")


def load_funding_job_config(path: Path = DEFAULT_CONFIG_PATH) -> FundingJobConfig:
    """`funding_job` 블록을 읽는다 — 없으면 기본값 · 모르는 칸은 거절한다.

    Args:
        path: 설정 파일(사건 작업들과 같은 파일).

    Returns:
        작업 설정.

    Raises:
        AnnouncementConfigError: 모르는 칸(오타로 값이 조용히 기본값이 되는 것을 막는다 · #8) ·
            말이 안 되는 값.
    """
    if not path.exists():
        return FundingJobConfig()
    raw = cast("dict[str, Any]", yaml.safe_load(path.read_text(encoding="utf-8")) or {})
    body = cast("dict[str, Any]", raw.get("funding_job") or {})
    extra = sorted(set(body) - {f.name for f in fields(FundingJobConfig)})
    if extra:
        raise AnnouncementConfigError(f"funding_job 에 모르는 칸: {extra}")
    whole = {"settle_s", "extra_days", "archive_lag_days", "source_tries", "retry_rounds"}
    flags = {"bulk"}
    values: dict[str, Any] = {}
    for name, value in body.items():
        if name in flags:
            if not isinstance(value, bool):
                raise AnnouncementConfigError(f"funding_job.{name} 은 true · false: {value!r}")
            values[name] = value
            continue
        try:
            values[name] = int(value) if name in whole else float(value)
        except (TypeError, ValueError) as exc:
            raise AnnouncementConfigError(f"funding_job 값이 수가 아니다: {body}") from exc
    return FundingJobConfig(**values)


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
        retried: 처음엔 못 받았다가 다시 받아 받은 심볼 수.
        rounds: 다시 받은 바퀴 수(첫 바퀴 빼고).
        waited_s: 못 받아 쉰 초의 합.
        via: 공개 API 를 어느 길로 받았나 — `bulk`(전 종목 한 번에) · `symbols`(심볼별) ·
            빈 글(공개 API 에 안 물었다). 전 종목 길이 거절당해 접은 돌림도 `bulk` 다(`failed` 가
            심볼 전부 · `reason` 에 응답 상태).
        pages: 전 종목 길로 받은 쪽 수(= 호출 수). 그 길을 안 썼으면 0.
    """

    market: str
    action: str
    written: int = 0
    symbols: int = 0
    failed: int = 0
    deferred: datetime | None = None
    reason: str = ""
    latest: FundingRow | None = None
    retried: int = 0
    rounds: int = 0
    waited_s: float = 0.0
    via: str = ""
    pages: int = 0


def month_after(year: int, month: int) -> datetime:
    """그 달 다음 달 1 일 0 시(UTC)."""
    return datetime(year + month // 12, month % 12 + 1, 1, tzinfo=UTC)


def error_fields(exc: BaseException) -> dict[str, Any]:
    """오류에서 기록할 칸 — 형 이름 · 응답 상태 · `Retry-After` · 글(길면 앞과 꼬리).

    Args:
        exc: 원천이 던진 예외. 원인 사슬(`__cause__`)을 따라 내려가며 상태를 찾는다.

    Returns:
        `{error_type, status, retry_after_s, error}`. `error_type` 은 형 이름에 전송 예외 이름
        (`ReadTimeout` 등)이 있으면 붙인다. 상태 · `Retry-After` 를 모르면 None.

    Note:
        앞부분만 남기면 요청 글이 자리를 다 먹어 "왜" 가 안 보였다(2026-12-04 실서버 — 한도인지 ·
        시간 초과인지 · 빈 응답인지 기록으로 가를 수 없었다 · 규칙 #8).
    """
    status: int | None = None
    retry_after: float | None = None
    transport = ""
    cur: BaseException | None = exc
    for _ in range(_CAUSE_DEPTH):
        if cur is None:
            break
        found = getattr(cur, "status_code", None)
        if status is None and isinstance(found, int):
            status = found
        hint = getattr(cur, "retry_after_s", None)
        if retry_after is None and isinstance(hint, int | float) and hint >= 0:
            retry_after = float(hint)
        name = getattr(cur, "exc_type", "")
        if not transport and isinstance(name, str):
            transport = name
        cur = cur.__cause__
    text = str(exc)
    if len(text) > _ERROR_TEXT:
        half = _ERROR_TEXT // 2
        text = f"{text[:half]} … {text[-half:]}"
    kind = type(exc).__name__
    return {
        "error_type": f"{kind}/{transport}" if transport else kind,
        "status": status,
        "retry_after_s": retry_after,
        "error": text,
    }


def fail_wait(cfg: FundingJobConfig, streak: int, retry_after: float | None) -> float:
    """못 받은 뒤 다음 호출까지 쉴 초.

    Args:
        cfg: 설정.
        streak: 잇달아 못 받은 수(이번 것 포함 · 1 부터).
        retry_after: 원천이 준 `Retry-After`(초). 없으면 None.

    Returns:
        `fail_wait_s` 를 잇달아 못 받을 때마다 두 배(상한 `fail_wait_max_s`). 원천이 더 길게 쉬라고
        했으면 그 값 — 그보다 일찍 다시 보내지 않는다(한도에 걸린 채 두드리면 막힘이 길어진다).
    """
    grown = cfg.fail_wait_s * 2 ** min(max(streak, 1) - 1, _WAIT_DOUBLINGS)
    base = min(grown, cfg.fail_wait_max_s)
    return base if retry_after is None else max(base, retry_after)


@dataclass(slots=True)
class _Fetch:
    """심볼 받기 한 번의 결과.

    Attributes:
        failed: 끝내 못 받은 심볼(시한으로 접었으면 시도하지 못한 것도 든다).
        retried: 다시 받아 받은 심볼 수.
        rounds: 다시 받은 바퀴 수.
        waited_s: 못 받아 쉰 초의 합.
        over_budget: 쉰 시간 상한 때문에 접었나.
    """

    failed: list[str] = field(default_factory=list[str])
    retried: int = 0
    rounds: int = 0
    waited_s: float = 0.0
    over_budget: bool = False


async def _fetch_symbols(
    source: FundingSource,
    symbols: Sequence[str],
    start: datetime,
    end: datetime,
    cfg: FundingJobConfig,
    fold: Callable[[list[tuple[datetime, Decimal]]], None],
    sleep: Callable[[float], Awaitable[None]],
) -> _Fetch:
    """심볼마다 정산 펀딩을 받아 `fold` 에 넘긴다 — 못 받은 것은 한 바퀴 뒤 다시 받는다.

    Args:
        source: 원천(호출 사이 간격은 원천이 지킨다 — 다시 받기도 같은 원천을 지나므로 같은 간격).
        symbols: 받을 심볼.
        start: 받을 첫 정산(포함).
        end: 받을 마지막 정산(포함).
        cfg: 설정(바퀴 수 · 쉼 · 쉰 시간 상한).
        fold: 받은 심볼의 줄을 넘겨받는 함수(심볼마다 한 번만 불린다).
        sleep: 쉬는 함수(시험이 가짜를 넣는다).

    Returns:
        못 받은 심볼과 다시 받기 통계.

    Note:
        못 받을 때마다 기록하고(형 · 상태 · `Retry-After` · 쉴 초) 쉰다 — 한도에 걸린 동안 다음
        심볼을 바로 두드리면 못 받는 심볼만 늘고 막힘이 길어진다. 다음 쉼이 쉰 시간 상한을 넘기면
        거기서 접는다(남은 심볼은 못 받은 것으로 센다 · 줄은 안 적힌다).
    """
    out = _Fetch()
    pending = list(symbols)
    streak = 0
    while True:
        failed: list[str] = []
        last_round = out.rounds >= cfg.retry_rounds
        for k, symbol in enumerate(pending):
            try:
                rows = await source.funding_history(symbol, start, end)
            except Exception as exc:
                failed.append(symbol)
                streak += 1
                found = error_fields(exc)
                # 마지막 바퀴의 마지막 심볼 뒤에는 다시 보낼 것이 없다 — 쉬지 않는다.
                wait = (
                    0.0
                    if last_round and k == len(pending) - 1
                    else fail_wait(cfg, streak, found["retry_after_s"])
                )
                over = out.waited_s + wait > cfg.retry_budget_s
                _logger.warning(
                    "funding_settle_symbol_failed",
                    payload={
                        "symbol": symbol,
                        "round": out.rounds,
                        **found,
                        "streak": streak,
                        "wait_s": round(wait, 1),
                        "waited_s": round(out.waited_s, 1),
                        "over_budget": over,
                    },
                )
                if over:
                    out.failed = failed + pending[k + 1 :]
                    out.over_budget = True
                    return out
                if wait > 0:
                    await sleep(wait)
                    out.waited_s += wait
                continue
            streak = 0
            if out.rounds:
                out.retried += 1
            fold(rows)
        if not failed or last_round:
            out.failed = failed
            return out
        out.rounds += 1
        pending = failed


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
                payload={"symbol": name, "month": f"{year}-{month:02d}", **error_fields(exc)},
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
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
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
        sleep: 못 받은 뒤 쉬는 함수(시험이 가짜를 넣는다).

    Returns:
        무엇을 했는지(아카이브 · 공개 API 로 적은 줄을 합쳐 센다). 못 받은 심볼은 그 돌림 안에서
        다시 받고(`_fetch_symbols`), 그래도 남으면 줄을 안 적고 못 받은 수를 싣는다.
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

    def fold(rows: Sequence[tuple[datetime, Decimal | float]]) -> None:
        """받은 심볼 하나의 줄을 정산마다의 값 배열에 넣는다.

        Args:
            rows: 그 심볼의 `(정산 시각, 요율)` 오름차순.
        """
        for k, (at, rate) in enumerate(rows):
            if at not in want:
                continue
            prev = rows[k - 1][0] if k > 0 else None
            nxt = rows[k + 1][0] if k + 1 < len(rows) else None
            hours = interval_of(prev, at, nxt, settle)
            # 연구 표와 같은 순서의 부동소수 셈(요율 x 격자 ÷ 간격 x 100)
            values[at].append(float(rate) * float(settle) / hours * 100)

    # 전 종목 길 먼저(호출 몇 번) — 못 받거나 모자라면 심볼별 길로 물러선다(T1172).
    via, pages = "symbols", 0
    bulk, refused = await _fetch_bulk(source, symbols, start, end, cfg)
    if refused is not None:
        # 🔴 거절(방화벽 · 차단)이면 물러서지 않는다 — 심볼별 길은 막힌 주소를 심볼 수만큼 더
        #    부르는 꼴이다(T1222 · 모듈 머리말). 줄을 안 적고 다음 정시가 전 종목 길로 다시 받는다.
        return FundingOutcome(
            market=market,
            action="skipped" if not archived else "computed",
            written=archived,
            symbols=len(symbols),
            failed=len(symbols),
            reason=(
                f"전 종목 길이 거절당했다(응답 {refused}) — 심볼별 길로 물러서지 않는다 · "
                "다음 정시가 다시 받는다"
            ),
            via="bulk",
        )
    if bulk is not None:
        for symbol in symbols:
            rows = bulk.rows_of(symbol)
            if rows:
                fold(rows)
        short = await _bulk_short(store, market, missing, values, settle, cfg.bulk_min_ratio)
        if short:
            # 조용히 넘기지 않는다(#8) — 까닭을 남기고 받은 값을 버린 뒤 심볼별 길로 다시 받는다.
            _logger.warning(
                "funding_settle_bulk_rejected",
                payload={"market": market, "reason": short, "pages": bulk.pages, "rows": bulk.rows},
            )
            for bucket in values.values():
                del bucket[:]
        else:
            via, pages = "bulk", bulk.pages
    fetch = _Fetch()
    if via == "symbols":
        fetch = await _fetch_symbols(source, symbols, start, end, cfg, fold, sleep)
    if fetch.failed:
        return FundingOutcome(
            market=market,
            action="skipped" if not archived else "computed",
            written=archived,
            symbols=len(symbols),
            failed=len(fetch.failed),
            reason=(
                "못 받아 쉰 시간이 상한을 넘었다 — 이 돌림을 접는다(부분 자료로 줄을 안 적는다)"
                if fetch.over_budget
                else "다시 받아도 못 받은 심볼이 있다 — 부분 자료로 줄을 안 적는다"
            ),
            retried=fetch.retried,
            rounds=fetch.rounds,
            waited_s=fetch.waited_s,
            via=via,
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
            retried=fetch.retried,
            rounds=fetch.rounds,
            waited_s=fetch.waited_s,
            via=via,
            pages=pages,
        )
    await store.add(market, out)
    return FundingOutcome(
        market=market,
        action="computed",
        written=archived + len(out),
        symbols=len(symbols),
        deferred=deferred,
        latest=out[-1],
        retried=fetch.retried,
        rounds=fetch.rounds,
        waited_s=fetch.waited_s,
        via=via,
        pages=pages,
    )


@dataclass(slots=True)
class _Bulk:
    """전 종목 길로 받은 줄 — 심볼마다 `(분 단위 정산 시각(초), 요율)` 을 수 배열로 든다.

    Attributes:
        times: 심볼 → 정산 시각(epoch 초 · 분 단위) 오름차순.
        rates: 심볼 → 요율(부동소수 · `times` 와 같은 자리).
        pages: 받은 쪽 수(= 호출 수).
        rows: 모집단 심볼의 줄 수.

    Note:
        처음 채우기는 한 달 치(약 10 만 줄)를 한꺼번에 든다 — 파이썬 객체로 들면 수십 MB 라 수
        배열로 든다(약 1.5 MB). 요율은 심볼별 길의 셈(`float(rate)`)과 같은 변환을 먼저 한 값이다.
    """

    times: dict[str, array[int]] = field(default_factory=dict[str, "array[int]"])
    rates: dict[str, array[float]] = field(default_factory=dict[str, "array[float]"])
    pages: int = 0
    rows: int = 0

    def rows_of(self, symbol: str) -> list[tuple[datetime, float]]:
        """그 심볼의 줄을 셈하는 꼴로 돌려준다.

        Args:
            symbol: 심볼.

        Returns:
            `(정산 시각, 요율)` 오름차순 — 받은 줄이 없으면 빈 열.
        """
        stamps = self.times.get(symbol)
        if stamps is None:
            return []
        rates = self.rates[symbol]
        return [(datetime.fromtimestamp(s, tz=UTC), rates[k]) for k, s in enumerate(stamps)]


async def _fetch_bulk(
    source: FundingSource,
    symbols: Sequence[str],
    start: datetime,
    end: datetime,
    cfg: FundingJobConfig,
) -> tuple[_Bulk | None, int | None]:
    """전 종목 길로 창 전체를 받는다 — 못 쓰면 None(부르는 쪽이 심볼별 길로 물러선다).

    Args:
        source: 원천. `funding_pages(start, end)` 가 없으면(옛 원천 · 시험 대역) 이 길을 안 쓴다.
        symbols: 모집단 심볼(이 밖의 줄 — 코인이 아닌 계약 · 다른 결제 통화 — 은 버린다).
        start: 받을 첫 정산(포함).
        end: 받을 마지막 정산(포함).
        cfg: 설정(`bulk` 가 거짓이면 이 길을 안 쓴다).

    Returns:
        `(받은 줄, 거절 상태)`. 받은 줄은 설정이 껐거나 · 원천에 그 길이 없거나 · 받다가 실패했으면
        None — 실패는 경고로 남긴다(형 · 상태 · `Retry-After` · 받은 쪽 수 · 거절인지 · #8). 받은
        일부는 쓰지 않는다. 거절 상태는 실패의 응답이 `REFUSED_STATUSES`(방화벽 403 · IP 차단
        418)일 때 그 값, 아니면 None — 값이 있으면 부르는 쪽이 심볼별 길로 물러서지 않는다.

    Note:
        같은 심볼 · 같은 분의 줄이 둘이면 먼저 온 것만 든다(심볼별 길과 같다 · 시각 오름차순이라
        바로 앞 줄과만 견주면 된다).
    """
    pages = getattr(source, "funding_pages", None)
    if not cfg.bulk or not callable(pages):
        return None, None
    reader = cast(
        "Callable[[datetime, datetime], AsyncIterator[list[tuple[str, datetime, Decimal]]]]", pages
    )
    wanted = set(symbols)
    out = _Bulk()
    try:
        async for page in reader(start, end):
            out.pages += 1
            for symbol, at, rate in page:
                if symbol not in wanted:
                    continue
                stamp = int(at.timestamp())
                stamps = out.times.get(symbol)
                if stamps is None:
                    stamps = out.times[symbol] = array("q")
                    out.rates[symbol] = array("d")
                elif stamps[-1] == stamp:
                    continue
                stamps.append(stamp)
                out.rates[symbol].append(float(rate))
                out.rows += 1
    except Exception as exc:
        found = error_fields(exc)
        status = found["status"]
        refused = status if status in REFUSED_STATUSES else None
        _logger.warning(
            "funding_settle_bulk_failed",
            payload={
                **found,
                "pages": out.pages,
                "rows": out.rows,
                "refused": refused is not None,
            },
        )
        return None, refused
    _logger.info(
        "funding_settle_bulk_fetched",
        payload={"pages": out.pages, "rows": out.rows, "symbols": len(out.times)},
    )
    return out, None


async def _bulk_short(
    store: FundingStore,
    market: str,
    missing: Sequence[datetime],
    values: dict[datetime, array[float]],
    settle: int,
    ratio: float,
) -> str:
    """전 종목 길로 받은 값이 모자란 정산이 있으면 그 까닭 — 없으면 빈 글.

    Args:
        store: 저장소(창 밖 앞 정산의 종목 수를 읽는다).
        market: 표 열쇠.
        missing: 이번에 채울 정산(오름차순).
        values: 정산마다 받은 값.
        settle: 정산 격자(시간).
        ratio: 앞 정산 종목 수의 이 비율 아래면 모자란 것으로 본다.

    Returns:
        까닭. 받은 줄이 하나도 없거나, 어느 정산의 종목 수가 바로 앞 정산(이번 창 안이면 그 값 ·
        아니면 표)의 `ratio` 배 아래일 때. 앞 정산을 모르면(표가 비었다) 그 정산은 안 본다.

    Note:
        전 종목 길은 쪽을 이어 받는다 — 쪽이 빠지면 값이 조용히 모자란다. 심볼별 길은 못 받은
        심볼을 세지만 이 길은 셀 것이 없어 종목 수로 가늠한다. 가장 새 정산이 얇은 것(거래소가
        아직 덜 적음)도 여기 걸린다 — 심볼별 길이 몇 분 뒤 다시 받아 본다.
    """
    if not any(len(values[at]) for at in missing):
        return "받은 줄이 없다"
    step = timedelta(hours=settle)
    for k, at in enumerate(missing):
        before = at - step
        if k and missing[k - 1] == before:
            floor_count = len(values[before])
        else:
            got = await store.rows(market, before, before)
            floor_count = got[-1][2] if got else 0
        if floor_count and len(values[at]) < ratio * floor_count:
            return f"{at.isoformat()} 종목 {len(values[at])} < 앞 정산 {floor_count} x {ratio}"
    return ""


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
    "error_fields",
    "fail_wait",
    "funding_rules_of",
    "interval_of",
    "load_funding_job_config",
    "run_funding_settles",
    "settle_grid",
]
