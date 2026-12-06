"""시장 상태 발동 사건 작업 — 매시 봉 마감 직후 발동을 보고 종목을 골라 사건 줄을 적는다 (T1060).

판단은 하지 않는다 — 발동 · 고르기는 `analysis.market_onset`(`onset_at` · `pick_symbols`), 시장 펀딩
순위는 `analysis.indicators.market_lock`(`funding_ranks` · 시장 상태 잠그기와 같은 정의 · 같은 표),
순위 문(그날 거래대금 위 N)은 `supply_job.rank_members`(공급 일정 사건과 같은 셈), 계약 짝짓기는
`announce_job.make_event_mapper`(분기 목록과 같은 이름 사슬 · 가격비 확인)가 한다. 여기는
순서 · 실패 처리 · 저장만 조립한다(orchestration 입주 조건). 표는 공지 사건과 같은
`announcement_events` · `announcement_feeds` 다(마이그레이션 없음).

매시 몇 번(`check_minutes`) 점검한다 — 정시 t 의 판정 하나를 정할 때까지:

1. 시장 펀딩 순위(엔진 작업 `funding_settles` 가 적은 정산 줄) · 기준 종목 1H 종가로 t 가
   발동인지 본다. 입력을 아직 모르면(정산 직후 줄이 늦음 · 봉이 늦음) 다음 점검 분에 다시 —
   `give_up_minute` 를 넘기면 그 정시를 "모름" 으로 정하고 오류로 남긴다(그 발동은 없다 · #8).
2. 발동이 아니면 끝(받기 상태만 성공으로 — 러너가 갈래를 안다). 펀딩 순위가 이미 문턱 안이면
   그날 순위 문을 미리 지어 둔다(발동 때 몇 분을 아낀다 · 하루 한 번).
3. 발동이면 순위 문 종목의 앞 펀딩을 공개 원천의 **전 종목 길로 한 번에** 받아(호출 몇 번)
   종목마다 평균을 내고 가장 낮은 몇을 고른 뒤, **그때의** 주문 거래소 계약 표 · 가격비로
   짝짓는다. 짝을 못 지은 종목(계약 없음 · 멈춤 · 폐지 공지)은 건너뛰고 센다 — 🔴 다음 순위로
   채우지 않는다. 사건 시각 = t(진입 봉 시작) · 본 시각 = 지금. 짝을 지은 줄만 러너 · 우주
   점검에 보인다(판은 본 시각부터 뜬다).

🔴 **부분 자료로 고르지 않는다** — 전 종목 펀딩을 못 받거나(오류) 순위 문 종목 하나라도 정산이
지났는데 원천에 아직 없으면 그 점검은 고르지 않고 다음 점검 분에 다시 한다(경계의 종목 하나가
빠져도 고른 셋이 달라진다).
앞 창에 정산이 없는 종목(상장 직후 등)은 "값 없음" 으로 후보가 아니다(연구 셈과 같다).

🔴 **종목마다 펀딩을 부르지 않는다** — 순위 문 약 200 종목을 하나씩 부르던 꼴이 실서버 IP 에서
403 으로 거절당했다(2026-12-05 ~ 06 · 발동 정시 넷을 "모름" 으로 버림 · 정산 작업도 같은 까닭으로
전 종목 길로 바꿨다 · T1172). 전 종목 길이 실패해도 종목별 길로 물러서지 않는다 — 그 길이 다시
403 을 부른다. 다음 점검 분에 전 종목 길로 다시 본다.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field, fields
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any, Protocol, cast

import yaml

from updown.analysis.announcements import DEFAULT_CONFIG_PATH, AnnouncementConfigError
from updown.analysis.indicators.market_lock import (
    floor_hours,
    funding_mean,
    funding_ranks,
    normalized_rows,
    rank_at,
)
from updown.analysis.market_onset import (
    MarketOnsetRule,
    OnsetPicks,
    load_onset_rules,
    onset_at,
    pick_symbols,
)
from updown.analysis.playbook.types import FundingRankRule
from updown.common.logging.setup import get_logger
from updown.orchestration.rebalancer.announce_job import (
    EventMapper,
    EventRow,
    FeedState,
    fund_announcement_kinds,
)

_logger = get_logger("orchestration.rebalancer.market_event_job")

HOUR = timedelta(hours=1)
REASON_UNKNOWN = "unknown"
"""그 정시의 입력을 끝내 몰라 판정하지 못했다(받기 상태 칸에 센다 · 줄은 안 적는다)."""


class MarketEventFeedError(RuntimeError):
    """그 점검의 입력을 쓸 수 없다(순위 · 기준 봉 · 펀딩 · 순위 문을 모름) — 다음 점검 분에 다시."""


# ───────────────────────── 설정 ─────────────────────────
@dataclass(frozen=True, slots=True)
class MarketEventJobConfig:
    """작업 설정(`config/announcements.yml` 의 `market_event_job` 블록).

    Attributes:
        check_minutes: 매시 이 분들에 점검한다(앞 점검에서 정했으면 건너뛴다).
        give_up_minute: 정시 뒤 이 분을 넘긴 점검에서도 모르면 그 정시를 "모름" 으로 정한다.
        stale_h: 마지막 성공(판정을 정함)이 이보다 오래면 러너가 그 갈래를 모름으로 읽는다.
        rank_days_back: 순위 열을 내려고 읽는 정산 줄의 앞 여유(일 · 창 일수에 더한다).
        fund_pad_hours: 종목 펀딩을 받을 때 평균 창 앞으로 더 받는 시간(첫 정산 간격을 셀 줄).
        rank_pace_s: 순위 문 봉 받기 간격(초).
        fund_pace_s: 전 종목 펀딩 쪽 받기 간격(초) — 공개 원천 펀딩 길 한도(IP 마다 5 분 500 번)
            안이다(발동 점검 한 번에 쪽 열두 개 안팎).
    """

    check_minutes: tuple[int, ...] = (1, 3, 5, 8)
    give_up_minute: int = 8
    stale_h: float = 3.0
    rank_days_back: int = 3
    fund_pad_hours: int = 24
    rank_pace_s: float = 0.25
    fund_pace_s: float = 0.3

    def __post_init__(self) -> None:
        """값이 말이 되는지 — 띄우기 전에 터뜨린다(절대 규칙 #8)."""
        if not self.check_minutes or any(not 0 <= m <= 59 for m in self.check_minutes):
            raise AnnouncementConfigError(f"market_event_job.check_minutes: {self.check_minutes}")
        if not 0 <= self.give_up_minute <= 59 or self.give_up_minute < min(self.check_minutes):
            raise AnnouncementConfigError(
                f"market_event_job.give_up_minute: {self.give_up_minute} — 첫 점검 분보다 뒤"
            )
        if self.stale_h < 2:
            raise AnnouncementConfigError(
                f"market_event_job.stale_h({self.stale_h}) < 2 — 매시 정하므로 늘 모름이 된다"
            )


def load_market_event_job_config(path: Path = DEFAULT_CONFIG_PATH) -> MarketEventJobConfig:
    """`market_event_job` 블록을 읽는다 — 없으면 기본값 · 모르는 칸은 거절한다.

    Raises:
        AnnouncementConfigError: 모르는 칸(오타로 값이 조용히 기본값이 되는 것을 막는다 · #8).
    """
    if not path.exists():
        return MarketEventJobConfig()
    raw = cast("dict[str, Any]", yaml.safe_load(path.read_text(encoding="utf-8")) or {})
    body = cast("dict[str, Any]", raw.get("market_event_job") or {})
    extra = sorted(set(body) - {f.name for f in fields(MarketEventJobConfig)})
    if extra:
        raise AnnouncementConfigError(f"market_event_job 에 모르는 칸: {extra}")
    base = MarketEventJobConfig()
    minutes = body.get("check_minutes", base.check_minutes)
    return MarketEventJobConfig(
        check_minutes=tuple(int(m) for m in cast("Sequence[Any]", minutes)),
        give_up_minute=int(body.get("give_up_minute", base.give_up_minute)),
        stale_h=float(body.get("stale_h", base.stale_h)),
        rank_days_back=int(body.get("rank_days_back", base.rank_days_back)),
        fund_pad_hours=int(body.get("fund_pad_hours", base.fund_pad_hours)),
        rank_pace_s=float(body.get("rank_pace_s", base.rank_pace_s)),
        fund_pace_s=float(body.get("fund_pace_s", base.fund_pace_s)),
    )


def onset_kinds(playbooks: Any, rules: Mapping[str, MarketOnsetRule]) -> tuple[str, ...]:
    """펀드가 돌릴 수 있는 사건 다리 갈래 가운데 시장 발동 갈래(정렬 · 고유) — 없으면 할 일 없음."""
    return tuple(k for k in fund_announcement_kinds(playbooks) if k in rules)


def market_event_stale_by_kind(path: Path = DEFAULT_CONFIG_PATH) -> dict[str, float]:
    """러너가 읽는 갈래별 받기 허용 나이(초) — 시장 발동 갈래만 · 설정이 없으면 빈 사전."""
    try:
        rules = load_onset_rules(path)
    except AnnouncementConfigError:
        return {}
    cfg = load_market_event_job_config(path)
    return dict.fromkeys(rules, cfg.stale_h * 3600)


# ───────────────────────── 원천 · 표 ─────────────────────────
type RanksSource = Callable[
    [FundingRankRule, datetime, datetime],
    Awaitable[Sequence[tuple[datetime, Decimal | None, int]]],
]
"""(순위 정의, 시작, 끝) → 정산 가운데값 줄 `(정산 시각, 가운데값 %, 종목 수)` — 못 읽으면 예외."""
type RefSource = Callable[[str, datetime, datetime], Awaitable[Mapping[datetime, Decimal]]]
"""(기준 이름, 시작, 끝) → `{1H 봉이 닫힌 시각: 종가}` — 못 읽으면 예외."""
type MembersSource = Callable[[MarketOnsetRule, date, datetime], Awaitable[frozenset[str]]]
"""(규칙, 그날, 지금) → 그날 순위 문 이름들 — 한 종목이라도 못 받으면 예외."""
type FundingSource = Callable[
    [frozenset[str], datetime, datetime],
    Awaitable[Mapping[str, Sequence[tuple[datetime, Decimal]]]],
]
"""(순위 문 이름들, 시작, 끝) → `{이름: 정산 (시각, 요율 소수) 오름차순}` — 전 종목 길로 한 번에.

이름마다 심볼별 길(`funding_history`)과 같은 줄이어야 한다. 상장 전은 빈 열(열쇠가 없어도 빈 열로
읽는다) · 끝까지 못 받으면 예외(받은 일부를 돌려주지 않는다)."""


class MarketEventStore(Protocol):
    """작업이 읽고 쓰는 표(실제는 `AnnouncementStore` · 시험은 가짜)."""

    async def feed(self, kind: str) -> FeedState | None:
        """갈래 받기 상태."""
        ...

    async def add(self, rows: Sequence[EventRow]) -> int:
        """줄을 더한다 — 이미 있는 열쇠는 안 바꾼다."""
        ...

    async def mark(
        self,
        kind: str,
        *,
        now: datetime,
        ok: bool,
        backfilled: bool = False,
        error: str | None = None,
        stats: Mapping[str, Any] | None = None,
    ) -> None:
        """받기 상태를 적는다."""
        ...


@dataclass
class MarketEventState:
    """프로세스에 하나 — 정한 정시 · 미리 지은 순위 문(재시작하면 비고, 다음 점검이 다시 낸다)."""

    decided: dict[str, datetime] = field(default_factory=dict[str, datetime])
    members: dict[tuple[str, date], frozenset[str]] = field(
        default_factory=dict[tuple[str, date], frozenset[str]]
    )


@dataclass(frozen=True, slots=True)
class MarketEventOutcome:
    """갈래 하나의 한 번 점검 결과(로그 · 시험용)."""

    kind: str
    at: datetime
    verdict: str
    """`fire` · `off` · `held_on` · `unknown:*`(다시 봄) · `given_up:*`(정한 모름) · `done`."""
    picks: tuple[str, ...] = ()
    rows: tuple[EventRow, ...] = ()
    stats: Mapping[str, Any] = field(default_factory=dict[str, Any])


def _stale_next(rows: Sequence[tuple[datetime, Decimal]], at: datetime) -> bool:
    """그 종목의 다음 정산 시각이 `at` 이하인데 원천에 아직 없나(원천이 몇 분 늦게 낸다)."""
    if len(rows) < 2:
        return False
    gap = rows[-1][0] - rows[-2][0]
    return gap > timedelta(0) and rows[-1][0] + gap <= at


async def _means(
    rule: MarketOnsetRule,
    members: frozenset[str],
    funding: FundingSource,
    at: datetime,
    cfg: MarketEventJobConfig,
) -> dict[str, Decimal | None]:
    """순위 문 종목마다 앞 `pick_hours` 시간 펀딩 평균 — 전 종목 펀딩을 한 번 받아 나눈다.

    Args:
        rule: 갈래 규칙(`pick_hours`).
        members: 그날 순위 문 이름들.
        funding: 전 종목 펀딩 원천(점검 한 번에 한 번 부른다).
        at: 발동 정시.
        cfg: 설정(`fund_pad_hours` — 첫 정산 간격을 셀 앞 여유).

    Returns:
        `{이름: 평균 % / 8h}` — 앞 창에 정산이 없으면 None(상장 전 = 빈 열).

    Raises:
        MarketEventFeedError: 전 종목 펀딩을 못 받았거나, 한 종목이라도 정산이 지났는데 원천에
            아직 없을 때 — 다음 점검 분에 다시(부분 자료로 고르지 않는다).

    Note:
        종목마다 `normalized_rows` → `_stale_next` → `funding_mean` 은 종목별로 받던 때와 같다 —
        받는 길만 바뀌었다(같은 정산 줄이면 같은 평균 · 같은 고르기).
    """
    start = at - timedelta(hours=rule.pick_hours + cfg.fund_pad_hours)
    try:
        got = await funding(members, start, at)
    except Exception as exc:
        raise MarketEventFeedError(
            f"펀딩(전 종목 · 순위 문 {len(members)}): {type(exc).__name__}: {exc}"[:200]
        ) from exc
    out: dict[str, Decimal | None] = {}
    for name in sorted(members):
        rows = normalized_rows(got.get(name, ()))
        if _stale_next(rows, at):
            raise MarketEventFeedError(f"펀딩 {name}: 정산이 지났는데 원천에 아직 없다")
        out[name] = funding_mean(rows, at, rule.pick_hours)
    return out


def _title(rule: MarketOnsetRule, rank: str, value: Decimal, got: OnsetPicks) -> str:
    return (
        f"발동 · {rank} 앞 {rule.pick_hours}h 펀딩 평균 {value:.6f}% · 순위 문 {got.members} · "
        f"값 없음 {got.unknown} · 문턱 위 {got.above}"
    )[:300]


async def _one(
    store: MarketEventStore,
    rule: MarketOnsetRule,
    *,
    ranks: RanksSource,
    ref: RefSource,
    members: MembersSource,
    funding: FundingSource,
    mapper: EventMapper,
    now: datetime,
    cfg: MarketEventJobConfig,
    state: MarketEventState,
) -> MarketEventOutcome:
    """갈래 하나의 한 번 점검."""
    at = floor_hours(now, 1)
    if state.decided.get(rule.kind) == at:
        return MarketEventOutcome(rule.kind, at, "done")
    late = now - at > timedelta(minutes=cfg.give_up_minute)
    why = "unknown:input"
    series: list[tuple[datetime, Decimal | None]] | None = None
    closes: Mapping[datetime, Decimal] | None = None
    try:
        f = rule.funding
        settles = await ranks(f, at - timedelta(days=f.window_days + cfg.rank_days_back), now)
        series = funding_ranks(
            [(t, m, n) for t, m, n in settles if m is not None],
            f,
            since=at - timedelta(days=cfg.rank_days_back),
        )
        closes = await ref(rule.ref_symbol, at - HOUR * (rule.ref_hours + 2), at)
    except Exception as exc:
        series, closes = None, None
        why = f"unknown:input:{type(exc).__name__}"
        _logger.warning(
            "market_event_input_unreadable",
            payload={"kind": rule.kind, "at": at.isoformat(), "error": str(exc)[:160]},
        )
    if series is not None and closes is not None:
        fire, why = onset_at(rule, series, closes, at)
    else:
        fire = None
    if fire is None:
        if not late:
            return MarketEventOutcome(rule.kind, at, why)
        return await _give_up(store, rule, at, why, now=now, state=state)
    if not fire:
        state.decided[rule.kind] = at
        await _mark_ok(store, rule.kind, now, {"last": at.isoformat(), "verdict": why})
        rank_now = rank_at(series or (), at, rule.funding.settle_hours)
        if rank_now is not None and rank_now <= rule.rank_max:
            await _warm_members(rule, members, at, now, state)
        return MarketEventOutcome(rule.kind, at, why)
    # 발동 — 순위 문 · 펀딩 · 고르기 · 짝
    try:
        day = at.date()
        mem = state.members.get((rule.kind, day))
        if mem is None:
            mem = await members(rule, day, now)
            state.members[(rule.kind, day)] = mem
        means = await _means(rule, mem, funding, at, cfg)
    except Exception as exc:
        why = f"unknown:{'picks' if isinstance(exc, MarketEventFeedError) else 'members'}"
        _logger.warning(
            "market_event_pick_unreadable",
            payload={"kind": rule.kind, "at": at.isoformat(), "error": str(exc)[:200]},
        )
        if not late:
            return MarketEventOutcome(rule.kind, at, why)
        return await _give_up(store, rule, at, why, now=now, state=state)
    got = pick_symbols(rule, mem, means)
    paired: Mapping[str, tuple[str | None, str | None, str]] = (
        await mapper(list(got.picks)) if got.picks else {}
    )
    rows: list[EventRow] = []
    skipped: dict[str, str] = {}
    for rank, value in zip(got.picks, got.values, strict=True):
        name, contract, reason = paired.get(rank, (None, None, "no_rank"))
        if contract is None:
            skipped[rank] = reason
        rows.append(
            EventRow(
                kind=rule.kind,
                token=f"{rank}@{at:%Y-%m-%dT%H}",
                announced_at=at,
                seen_at=now,
                article_id="",
                title=_title(rule, rank, value, got),
                rank_symbol=name or rank,
                contract=contract,
                reason=reason,
            )
        )
    await store.add(rows)
    stats = {
        "last": at.isoformat(),
        "verdict": "fire",
        "members": got.members,
        "unknown_fund": got.unknown,
        "above": got.above,
        "picks": list(got.picks),
        "skipped": skipped,
    }
    state.decided[rule.kind] = at
    await _mark_ok(store, rule.kind, now, stats)
    _logger.warning(
        "market_event_fired",
        payload={
            "kind": rule.kind,
            "at": at.isoformat(),
            **stats,
            "contracts": [r.contract for r in rows],
            "note": "시장 상태 발동 — 짝을 지은 종목은 우주 점검이 판을 띄우고 진입 봉에 판정 · "
            "짝을 못 지은 종목은 건너뛴다(다음 순위로 안 채움)",
        },
    )
    return MarketEventOutcome(rule.kind, at, "fire", got.picks, tuple(rows), stats)


async def _mark_ok(
    store: MarketEventStore, kind: str, now: datetime, stats: Mapping[str, Any]
) -> None:
    feed = await store.feed(kind)
    prev = {} if feed is None else dict(feed.stats)
    merged = {**prev, **stats}
    await store.mark(
        kind,
        now=now,
        ok=True,
        backfilled=feed is None or feed.backfilled_at is None,
        stats=merged,
    )


async def _give_up(
    store: MarketEventStore,
    rule: MarketOnsetRule,
    at: datetime,
    why: str,
    *,
    now: datetime,
    state: MarketEventState,
) -> MarketEventOutcome:
    """그 정시를 "모름" 으로 정한다 — 오류로 남기고 받기 상태에 센다(그 발동은 없다 · #8)."""
    state.decided[rule.kind] = at
    feed = await store.feed(rule.kind)
    prev = {} if feed is None else dict(feed.stats)
    count = int(prev.get(REASON_UNKNOWN) or 0) + 1
    await store.mark(
        rule.kind,
        now=now,
        ok=False,
        error=f"{at:%Y-%m-%dT%H} {why}",
        stats={**prev, REASON_UNKNOWN: count, "last_unknown": at.isoformat()},
    )
    _logger.error(
        "market_event_unknown",
        payload={
            "kind": rule.kind,
            "at": at.isoformat(),
            "why": why,
            "unknown_hours": count,
            "note": "그 정시의 시장 발동 입력을 끝내 몰랐다 — 그 시각 발동이 있었어도 진입 없음 · "
            "마지막 성공이 오래되면 러너가 그 갈래를 모름으로 읽어 새 진입을 쉰다(#8-1)",
        },
    )
    return MarketEventOutcome(rule.kind, at, f"given_up:{why}")


async def _warm_members(
    rule: MarketOnsetRule,
    members: MembersSource,
    at: datetime,
    now: datetime,
    state: MarketEventState,
) -> None:
    """펀딩 순위가 문턱 안이면 그날 순위 문을 미리 짓는다(하루 한 번 · 실패하면 발동 때 다시)."""
    key = (rule.kind, at.date())
    if key in state.members:
        return
    try:
        state.members[key] = await members(rule, at.date(), now)
    except Exception as exc:
        _logger.warning(
            "market_event_members_unreadable",
            payload={"kind": rule.kind, "day": at.date().isoformat(), "error": str(exc)[:160]},
        )
    for old in [k for k in state.members if k[1] < at.date()]:
        del state.members[old]


async def run_market_events(
    store: MarketEventStore,
    rules: Sequence[MarketOnsetRule],
    *,
    ranks: RanksSource,
    ref: RefSource,
    members: MembersSource,
    funding: FundingSource,
    mapper: EventMapper,
    now: datetime,
    cfg: MarketEventJobConfig,
    state: MarketEventState,
) -> tuple[MarketEventOutcome, ...]:
    """한 번 점검한다 — 갈래마다 정시 하나를 정할 때까지(한 갈래가 터져도 다음 갈래는 본다).

    Args:
        store: 표.
        rules: 갈래 규칙들(선언한 것만).
        ranks: 정산 가운데값 줄 원천.
        ref: 기준 종목 1H 종가 원천.
        members: 순위 문 원천.
        funding: 전 종목 펀딩 원천(순위 문 이름들을 한 번에 · 종목마다 부르지 않는다).
        mapper: 계약 짝짓기(순위 이름 그대로 · `exact`).
        now: 지금(UTC · 결정론 시험을 위해 받는다).
        cfg: 설정.
        state: 프로세스 상태.

    Returns:
        갈래마다 결과.
    """
    now = now.astimezone(UTC)
    out: list[MarketEventOutcome] = []
    for rule in rules:
        try:
            out.append(
                await _one(
                    store,
                    rule,
                    ranks=ranks,
                    ref=ref,
                    members=members,
                    funding=funding,
                    mapper=mapper,
                    now=now,
                    cfg=cfg,
                    state=state,
                )
            )
        except Exception as exc:
            _logger.error(
                "market_event_failed",
                payload={"kind": rule.kind, "error": f"{type(exc).__name__}: {exc}"[:200]},
            )
            out.append(MarketEventOutcome(rule.kind, floor_hours(now, 1), f"error:{exc}"[:80]))
    return tuple(out)


__all__ = [
    "REASON_UNKNOWN",
    "MarketEventFeedError",
    "MarketEventJobConfig",
    "MarketEventOutcome",
    "MarketEventState",
    "MarketEventStore",
    "load_market_event_job_config",
    "market_event_stale_by_kind",
    "onset_kinds",
    "run_market_events",
]
