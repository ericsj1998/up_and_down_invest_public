"""시장 상태 일부 확정의 값들 — 시장 펀딩 순위 · 기준 종목 앞 수익 · 처음 켜짐 판정 (순수 · T1060).

선언은 `analysis.playbook.types.MarketLock` · `FundingRankRule` 이다. 이 모듈은 값을
**어디서 받는지** 모른다 — 정산마다 가운데값 열 · 기준 종목 1H 종가 표 · 시각을 받아 값만 낸다.
실계좌 작업(정산 가운데값을 적는다) · 러너(순위를 읽어 세션에 넣는다) · 펀드 재현(과거 표) · 연구
맞대기가 **같은 함수**를 쓴다.

🔴 **모르면 None 이다.** 정산 줄이 없거나 · 앞 값이 모자라거나 · 기준 봉이 빠졌으면 판정하지
않는다 — 부르는 쪽이 "모름" 으로 센다(규칙 #8). 값은 전부 `Decimal` 이다(규칙 #5).
"""

from __future__ import annotations

from bisect import bisect_left, bisect_right, insort
from collections import deque
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from statistics import median
from typing import Protocol

from updown.analysis.indicators.rsi import rsi
from updown.analysis.playbook.types import (
    CoinFundingLock,
    CoinRsiLock,
    FundingRankRule,
    MarketLock,
)
from updown.common.domain.candle import Candle
from updown.marketdata.ingest.timeframes import interval

HOUR = timedelta(hours=1)
_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
HUNDRED = Decimal(100)


class MarketStateRule(Protocol):
    """시장 상태 정의 — 잠그기(`MarketLock`) · 시장 발동 사건(`analysis.market_onset`) 공용."""

    @property
    def funding(self) -> FundingRankRule:
        """시장 펀딩 순위 정의."""
        ...

    @property
    def rank_max(self) -> Decimal:
        """펀딩 순위 문턱(이하면 켜짐 쪽)."""
        ...

    @property
    def ref_hours(self) -> int:
        """기준 종목 수익을 재는 앞 시간."""
        ...

    @property
    def ref_rise(self) -> Decimal:
        """기준 종목 앞 수익 문턱(이상이면 켜짐 쪽)."""
        ...


def floor_hours(moment: datetime, hours: int) -> datetime:
    """`moment` 를 UTC 0 시부터 `hours` 시간 격자로 내린다."""
    span = timedelta(hours=hours)
    return _EPOCH + ((moment - _EPOCH) // span) * span


def normalized_rate(rate: Decimal, interval_hours: Decimal, settle_hours: int) -> Decimal:
    """정산 한 번의 펀딩 요율(소수) → `settle_hours` 시간 기준 퍼센트.

    Args:
        rate: 거래소가 낸 요율(소수 · 0.0001 = 0.01%).
        interval_hours: 그 정산의 간격(시간) — 간격이 짧은 계약은 한 번 요율이 작다.
        settle_hours: 맞출 기준 간격(정산 격자).

    Returns:
        `rate x settle_hours ÷ interval_hours x 100`.

    Raises:
        ValueError: 간격이 0 이하인 경우.
    """
    if interval_hours <= 0:
        raise ValueError(f"정산 간격은 0 보다 커야 한다: {interval_hours}")
    return rate * Decimal(settle_hours) / interval_hours * HUNDRED


def settle_median(rates: Iterable[Decimal]) -> Decimal | None:
    """한 정산의 종목 요율 가운데값 — 짝수 개면 가운데 둘의 평균. 비었으면 None."""
    values = sorted(rates)
    if not values:
        return None
    return Decimal(median(values))


def funding_ranks(
    rows: Sequence[tuple[datetime, Decimal, int]],
    rule: FundingRankRule,
    *,
    since: datetime | None = None,
) -> list[tuple[datetime, Decimal | None]]:
    """정산 가운데값 열 → 정산마다 시장 펀딩 순위.

    Args:
        rows: `(정산 시각, 가운데값 %, 종목 수)` 오름차순.
        rule: 순위 정의.
        since: 주면 이 시각 이상의 정산만 돌려준다(앞 줄은 창을 채우는 데만 쓴다).

    Returns:
        `(정산 시각, 순위 | None)` — 종목 수가 `min_symbols` 미만인 정산은 빠진다. 순위 = 그 정산의
        `avg` 개 평균보다 **작은** 앞 평균값의 비율(앞 `window_days` 일 · 그 정산 뺌 · 값이
        `min_history` 개 이상일 때만).

    Note:
        평균은 종목 수 문을 지난 정산 줄에서 **줄 순서로** 앞 `avg` 개다(시각 간격을 안 본다 ·
        연구 표와 같은 셈). 창 밖으로 나간 값은 빼고 들어온 값은 정렬된 자리에 넣는다.
    """
    kept = [(at, value) for at, value, count in rows if count >= rule.min_symbols]
    window = timedelta(days=rule.window_days)
    averages: list[Decimal | None] = []
    for index in range(len(kept)):
        if index + 1 < rule.avg:
            averages.append(None)
            continue
        part = [value for _at, value in kept[index + 1 - rule.avg : index + 1]]
        averages.append(sum(part, Decimal(0)) / Decimal(rule.avg))
    ordered: list[Decimal] = []
    inside: deque[tuple[datetime, Decimal]] = deque()
    out: list[tuple[datetime, Decimal | None]] = []
    for index, (at, _value) in enumerate(kept):
        if index > 0 and averages[index - 1] is not None:
            past = averages[index - 1]
            assert past is not None
            inside.append((kept[index - 1][0], past))
            insort(ordered, past)
        while inside and inside[0][0] < at - window:
            _old_at, old = inside.popleft()
            del ordered[bisect_left(ordered, old)]
        now = averages[index]
        if since is not None and at < since:
            continue
        if now is None or len(ordered) < rule.min_history:
            out.append((at, None))
            continue
        out.append((at, Decimal(bisect_left(ordered, now)) / Decimal(len(ordered))))
    return out


def rank_at(
    ranks: Sequence[tuple[datetime, Decimal | None]], at: datetime, settle_hours: int
) -> Decimal | None:
    """시각 `at` 의 시장 펀딩 순위 — `at` 이하 마지막 정산의 값.

    Args:
        ranks: `funding_ranks` 의 결과(오름차순).
        at: 묻는 시각.
        settle_hours: 정산 격자.

    Returns:
        순위. 그 시각이 든 격자 칸의 정산 줄이 없으면(아직 안 적힘 · 표 밖) None — 앞 정산 값을
        끌어 쓰지 않는다(낡은 값으로 판정하지 않는다).
    """
    want = floor_hours(at, settle_hours)
    k = bisect_right(ranks, at, key=lambda row: row[0]) - 1
    if k < 0 or ranks[k][0] != want:
        return None
    return ranks[k][1]


def ref_return(closes: Mapping[datetime, Decimal], at: datetime, hours: int) -> Decimal | None:
    """기준 종목의 앞 `hours` 시간 수익 — `at` 에 닫힌 1H 종가 ÷ `hours` 앞에 닫힌 1H 종가 - 1.

    Args:
        closes: `{1H 봉이 닫힌 시각: 종가}`.
        at: 묻는 시각(정시 아래는 내린다 — 그 시각 이하에 닫힌 봉).
        hours: 앞 시간.

    Returns:
        비율. 두 봉 가운데 하나라도 없거나 앞 종가가 0 이하이면 None.
    """
    end = floor_hours(at, 1)
    now = closes.get(end)
    then = closes.get(end - HOUR * hours)
    if now is None or then is None or then <= 0:
        return None
    return now / then - 1


def lock_state(
    rule: MarketStateRule,
    ranks: Sequence[tuple[datetime, Decimal | None]],
    closes: Mapping[datetime, Decimal],
    at: datetime,
) -> tuple[bool | None, str]:
    """그 시각에 시장 상태가 켜졌나.

    Returns:
        `(켜짐 | 꺼짐 | None, 모르는 까닭)` — 까닭은 `funding` · `ref` (알면 빈 문자열). 둘 중
        하나라도 모르면 모름이다(한쪽이 꺼짐이어도 — 연구 표의 셈과 같다).
    """
    rank = rank_at(ranks, at, rule.funding.settle_hours)
    move = ref_return(closes, at, rule.ref_hours)
    if rank is None:
        return None, "funding"
    if move is None:
        return None, "ref"
    return rank <= rule.rank_max and move >= rule.ref_rise, ""


@dataclass(frozen=True, slots=True)
class LockVerdict:
    """한 점검의 판정.

    Attributes:
        fire: 지금 확정하나. None = 모름(입력이 없다).
        why: 확정하지 않는 까닭(`loss` 이익 아님 · `off` 지금 꺼짐 · `held_on` 앞에도 켜짐 ·
            `unknown:funding` · `unknown:ref`) — 확정이면 빈 문자열.
        gain: 점검 시각 종가 기준 숏 수익 비율(비용 전).
        now: 지금 상태.
        before: 앞 점검 상태(지금이 켜졌을 때만 본다).
    """

    fire: bool | None
    why: str
    gain: Decimal
    now: bool | None = None
    before: bool | None = None


def lock_verdict(
    rule: MarketLock,
    *,
    entry: Decimal,
    close: Decimal,
    ranks: Sequence[tuple[datetime, Decimal | None]],
    closes: Mapping[datetime, Decimal],
    at: datetime,
    prev: datetime,
) -> LockVerdict:
    """숏 보유 하나의 점검 — 이익 중이고 지금 처음 켜졌으면 확정.

    Args:
        rule: 선언.
        entry: 진입가.
        close: 점검 시각에 닫힌 가격 봉 종가.
        ranks: 시장 펀딩 순위 열.
        closes: 기준 종목 1H 종가 표.
        at: 점검 시각.
        prev: 앞 점검 시각(`at - check_hours` 와 체결 시각 가운데 늦은 쪽).

    Returns:
        판정. 이익이 아니면 시장 상태를 안 본다(대상 점검이 아니다).
    """
    gain = Decimal(1) - close / entry if entry > 0 else Decimal(0)
    if not gain > 0:
        return LockVerdict(False, "loss", gain)
    now, why = lock_state(rule, ranks, closes, at)
    if now is None:
        return LockVerdict(None, f"unknown:{why}", gain)
    if not now:
        return LockVerdict(False, "off", gain, now=False)
    before, why = lock_state(rule, ranks, closes, prev)
    if before is None:
        return LockVerdict(None, f"unknown:{why}", gain, now=True)
    if before:
        return LockVerdict(False, "held_on", gain, now=True, before=True)
    return LockVerdict(True, "", gain, now=True, before=False)


# ── 코인 잠그기(둘째 · 셋째 · T1060) ─────────────────────────────────────────────────────────


def funding_mean(
    rows: Sequence[tuple[datetime, Decimal]], at: datetime, hours: int
) -> Decimal | None:
    """정산 시각이 `(at - hours, at]` 인 펀딩의 평균 — 없으면 None.

    Args:
        rows: `(정산 시각, 간격으로 맞춘 %)` 오름차순.
        at: 묻는 시각.
        hours: 앞 시간.
    """
    low = at - timedelta(hours=hours)
    picked = [value for settled, value in rows if low < settled <= at]
    if not picked:
        return None
    return sum(picked, Decimal(0)) / Decimal(len(picked))


def normalized_rows(
    raw: Sequence[tuple[datetime, Decimal]],
) -> tuple[tuple[datetime, Decimal], ...]:
    """한 종목의 정산 요율 열 → `(정산 시각, % / 8h)` — 간격 = 앞 정산과의 차(첫 줄은 뒤 정산과).

    Args:
        raw: `(정산 시각, 요율 소수)` 오름차순(같은 원천 · 한 종목).

    Returns:
        간격으로 맞춘 퍼센트 열. 간격을 모르는 줄(한 줄뿐)은 8 시간으로 본다(정산 격자 기본).
    """
    out: list[tuple[datetime, Decimal]] = []
    for index, (settled, rate) in enumerate(raw):
        if index > 0:
            gap = settled - raw[index - 1][0]
        elif len(raw) > 1:
            gap = raw[1][0] - settled
        else:
            gap = timedelta(hours=8)
        hours = Decimal(int(gap.total_seconds())) / Decimal(3600)
        if hours <= 0:
            continue
        out.append((settled, normalized_rate(rate, hours, 8)))
    return tuple(out)


def coin_funding_state(
    rule: CoinFundingLock,
    closes: Mapping[datetime, Decimal],
    funding: Sequence[tuple[datetime, Decimal]] | None,
    at: datetime,
) -> tuple[bool | None, str]:
    """그 시각에 코인 숏 쏠림 반등 상태가 켜졌나 — 코인 앞 수익 ≥ 문턱 **그리고** 펀딩 평균 < 0.

    Args:
        rule: 선언.
        closes: 그 코인 `{1H 봉이 닫힌 시각: 종가}`(`at` · `at - ret_hours` 칸이 있어야 한다).
        funding: 그 코인 `(정산 시각, % / 8h)` — None 이면 모름.
        at: 묻는 시각.

    Returns:
        `(켜짐 | 꺼짐 | None, 모르는 까닭)` — 까닭은 `bars` · `funding`. 코인 앞 수익이 문턱
        아래면 펀딩을 안 보고 꺼짐이다(펀딩과 상관없이 켜질 수 없다 · 러너는 그때 펀딩을 안 받는다).
    """
    move = ref_return(closes, at, rule.ret_hours)
    if move is None:
        return None, "bars"
    if move < rule.ret_min:
        return False, ""
    avg = None if funding is None else funding_mean(funding, at, rule.fund_hours)
    if avg is None:
        return None, "funding"
    return avg < 0, ""


def last_rsi(closes: Sequence[Decimal], period: int) -> Decimal | None:
    """종가 열의 마지막 Wilder RSI(`indicators.rsi.rsi` · 단순 평균 시드) · 없으면 None."""
    if len(closes) <= period:
        return None
    value = rsi(list(closes), period)[-1]
    return None if value is None else Decimal(str(value))


def coin_rsi_state(
    rule: CoinRsiLock, rows: Sequence[Candle], at: datetime
) -> tuple[bool | None, str]:
    """그 시각에 닫힌 `rule.frame` 봉까지의 RSI 가 문턱 이하인가.

    Args:
        rule: 선언.
        rows: 그 코인의 `rule.frame` 봉(오름차순 · 닫힌 봉).
        at: 묻는 시각 — 그 봉 축 경계로 내린 시각에 끝난 봉이 있어야 한다(없으면 모름 · 낡은 봉으로
            보지 않는다).

    Returns:
        `(켜짐 | 꺼짐 | None, 모르는 까닭)` — 까닭은 `bars` · `rsi`.
    """
    span = interval(rule.frame)
    end = _EPOCH + ((at - _EPOCH) // span) * span
    k = bisect_right(rows, end - span, key=lambda row: row.ts)
    if k <= 0 or rows[k - 1].ts + span != end:
        return None, "bars"
    value = last_rsi([row.close for row in rows[:k]], rule.period)
    if value is None:
        return None, "rsi"
    return value <= rule.rsi_max, ""


def state_verdict(
    *,
    entry: Decimal,
    close: Decimal,
    now: Callable[[], tuple[bool | None, str]],
    before: Callable[[], tuple[bool | None, str]],
    first_on: bool,
) -> LockVerdict:
    """숏 보유 하나의 점검(꼴 무관) — 이익 중이고 지금 켜졌고(`first_on` 이면 앞에 꺼짐) 이면 확정.

    Args:
        entry: 진입가.
        close: 점검 시각에 닫힌 가격 봉 종가.
        now: 지금 상태(`(켜짐 | 꺼짐 | None, 까닭)`).
        before: 앞 점검 상태 — `first_on` 이고 지금 켜졌을 때만 부른다.
        first_on: 처음 켜짐만 볼까.

    Returns:
        판정. 이익이 아니면 상태를 안 본다(대상 점검이 아니다).
    """
    gain = Decimal(1) - close / entry if entry > 0 else Decimal(0)
    if not gain > 0:
        return LockVerdict(False, "loss", gain)
    state, why = now()
    if state is None:
        return LockVerdict(None, f"unknown:{why}", gain)
    if not state:
        return LockVerdict(False, "off", gain, now=False)
    if not first_on:
        return LockVerdict(True, "", gain, now=True)
    earlier, why = before()
    if earlier is None:
        return LockVerdict(None, f"unknown:{why}", gain, now=True)
    if earlier:
        return LockVerdict(False, "held_on", gain, now=True, before=True)
    return LockVerdict(True, "", gain, now=True, before=False)


__all__ = [
    "HOUR",
    "LockVerdict",
    "coin_funding_state",
    "coin_rsi_state",
    "floor_hours",
    "funding_mean",
    "funding_ranks",
    "last_rsi",
    "lock_state",
    "lock_verdict",
    "normalized_rate",
    "normalized_rows",
    "rank_at",
    "ref_return",
    "settle_median",
    "state_verdict",
]
