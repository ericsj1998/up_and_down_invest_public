# pyright: reportPrivateUsage=false
"""T1175 — 순위 폭 작업이 메우는 날 = 러너가 넣는 날.

2026-12-04 실계좌: 작업은 이틀 치(12-02 · 12-03 줄)만 메우고 "다 있다" 고 했는데, 러너는 사흘 치
(12-01 ~ 12-03)를 넣으며 12-01 줄이 없다고 판이 뜰 때마다 경고했다(50 건). 그 줄은 그날 어떤 판정
봉도 읽지 않아 진입은 안 막혔지만, 경고가 진짜 멈춤과 구별되지 않았다.

등록 함수(`register_ranked_breadth_job`)가 건 작업을 그대로 돌려, 빈 표에서 적는 줄이 러너의
`ranked_days` 와 같은지 본다.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Coroutine, Sequence
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any, ClassVar

import pytest

from updown.analysis.indicators.breadth import MarketValues
from updown.analysis.playbook.types import Family, Playbook, RankedBreadthGate
from updown.apps.engine import scheduler as sch
from updown.common.domain.instrument import MarketGroup, Timeframe
from updown.orchestration.rebalancer import breadth_job
from updown.orchestration.rebalancer.breadth_job import BreadthParams, run_ranked_day
from updown.orchestration.walkforward.ref_inputs import RANKED_DAYS_BACK, ranked_days

RULE = RankedBreadthGate(
    source="BINANCE",
    top=2,
    min_age_days=3,
    rank_days=2,
    ma_bars=3,
    below=Decimal("0.5"),
    exclude=(),
)


class _Rows:
    """`MarketCloseStore` 의 순위 폭 쪽 메모리 대역 — 등록 함수가 만드는 저장소 자리에 끼운다."""

    shared: ClassVar[dict[tuple[str, date, BreadthParams], MarketValues]] = {}

    def __init__(self, factory: object = None) -> None:
        del factory

    async def breadth(self, market: str, day: date, params: BreadthParams) -> MarketValues | None:
        return self.shared.get((market, day, params))

    async def add_breadth(
        self, market: str, day: date, params: BreadthParams, values: MarketValues
    ) -> None:
        self.shared.setdefault((market, day, params), values)

    async def days_with_closes(self, market: str, since: date, min_symbols: int) -> set[date]:
        raise AssertionError(f"순위 폭 작업은 종가 표를 안 쓴다({market} {since} {min_symbols})")

    async def add_closes(
        self, market: str, rows: Sequence[tuple[str, date, Decimal]], source: str
    ) -> None:
        raise AssertionError(f"순위 폭 작업은 종가 표를 안 쓴다({market} {len(rows)} {source})")

    async def table(self, market: str, days: Sequence[date]) -> dict[str, list[Decimal | None]]:
        raise AssertionError(f"순위 폭 작업은 종가 표를 안 쓴다({market} {len(days)})")


class _Source:
    """종목 둘의 평평한 1H 봉."""

    calls = 0
    weight_max = 0

    async def listed_symbols(self) -> dict[str, date | None]:
        return {"AUSDT": date(2026, 1, 1), "BUSDT": date(2026, 1, 1)}

    async def hourly_rows(
        self, symbol: str, start: datetime, end: datetime
    ) -> list[tuple[datetime, Decimal, Decimal]]:
        del symbol
        out: list[tuple[datetime, Decimal, Decimal]] = []
        t = start
        while t < end:
            out.append((t, Decimal(10), Decimal(1)))
            t += timedelta(hours=1)
        return out

    async def aclose(self) -> None:
        return None


def _book() -> Playbook:
    return Playbook(
        playbook_id="ranked",
        version="0",
        market_groups=(MarketGroup.COIN,),
        timeframe=Timeframe.H4,
        regimes=(),
        primary_family=Family.MOMENTUM,
        setups=(),
        entry_ranked_breadth=RULE,
    )


def _row_days() -> set[date]:
    return {day for (_market, day, _params) in _Rows.shared}


@pytest.mark.parametrize(
    "now",
    [
        datetime(2026, 12, 4, 3, 14, 50, tzinfo=UTC),  # 실계좌에서 작업이 처음 돈 시각
        datetime(2026, 12, 4, 0, 0, 45, tzinfo=UTC),  # 자정 뒤 첫 점검
        datetime(2026, 12, 4, 23, 0, 45, tzinfo=UTC),
        datetime(2027, 1, 1, 12, 0, 45, tzinfo=UTC),  # 달 · 해가 넘어가는 날
    ],
)
def test_job_fills_every_day_the_runner_injects(now: datetime) -> None:
    _Rows.shared = {}
    got = asyncio.run(
        run_ranked_day(_Rows(), _Source(), (RULE,), now=now, cfg=sch.ranked_job_config())
    )
    assert got.action == "computed"
    assert _row_days() == set(ranked_days(now))  # 러너가 넣는 사흘 = 작업이 적는 사흘
    # 다 있으면 다시 안 받는다 — 그때 러너가 넣는 날 가운데 빈 줄은 없다
    again = asyncio.run(
        run_ranked_day(_Rows(), _Source(), (RULE,), now=now, cfg=sch.ranked_job_config())
    )
    assert again.action == "exists" and again.days == ()


def test_the_old_default_left_the_oldest_injected_day_empty() -> None:
    """결함의 꼴 — 옛 기본(앞날 하루)은 러너가 넣는 가장 앞 줄을 끝내 안 만든다."""
    now = datetime(2026, 12, 4, 3, 14, 50, tzinfo=UTC)
    _Rows.shared = {}
    asyncio.run(
        run_ranked_day(
            _Rows(), _Source(), (RULE,), now=now, cfg=breadth_job.RankedJobConfig(days_back=1)
        )
    )
    assert sorted(set(ranked_days(now)) - _row_days()) == [date(2026, 12, 1)]


def test_config_follows_the_runner_constant() -> None:
    assert sch.ranked_job_config().days_back == RANKED_DAYS_BACK


def test_registered_job_writes_the_runner_days(monkeypatch: pytest.MonkeyPatch) -> None:
    """등록 함수가 건 작업을 그대로 돌린다 — 설정이 등록 길에서 빠지지 않았나."""
    held: dict[str, Callable[[], Coroutine[Any, Any, None]]] = {}

    class _Scheduler:
        def add_job(self, func: Callable[[], Coroutine[Any, Any, None]], **kw: Any) -> None:
            held[str(kw["id"])] = func

    import updown.marketdata.provider as provider

    monkeypatch.setattr(breadth_job, "MarketCloseStore", _Rows)
    monkeypatch.setattr(provider, "universe_source", lambda: _Source())
    _Rows.shared = {}
    sch.register_ranked_breadth_job(_Scheduler(), None, [_book()])  # type: ignore[arg-type]
    before = datetime.now(UTC)
    asyncio.run(held["ranked_breadth"]())
    after = datetime.now(UTC)
    if before.date() != after.date() or (after.hour, after.minute) == (0, 0):
        pytest.skip("자정을 걸쳐 돌았다 — 작업이 자정 직후 틈(30 초)에 쉴 수 있다")
    assert _row_days() == set(ranked_days(after))
