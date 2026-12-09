"""펀드 재현 걸음 — 판 여러 개 · 한 펀드 · 한 시계 (T309 ② · B).

판마다 실계좌와 같은 `Session`(봉인 피드)을 들고, 펀드는 실계좌와 같은 조정자(`Coordinator` ·
`RebalanceEngine` · `TwrLedger`) · 다리 문(`wire_legs`) · 판 연결(`SessionBridge`)을 쓴다. 한 시간씩
시계를 밀며 그 시각에 걸음이 닿는 판을 (씨앗으로 섞은) 순서대로 걷게 하고, 걸음마다 러너 크기
규칙(`runner_rules`)을 얹는다.

실계좌와 다른 곳(알고 두는 근사 — T309 §4 ② 설계):

- 틱: 실계좌는 4H 경계 + 청산 뒤 **비동기**, 여기는 4H 경계 + 청산 직후 **동기**.
- 지갑: 실계좌는 거래소 지갑 총액에 닻을 내린다. 여기는 원장 실현 손익을 계약 손익으로 맞춘 합.
- 체결: 봉인 걸음 봉의 종가(실계좌 5m) · 거래소 손절 상주 없음(봉이 닿으면) · 재시도 · 정합 없음.
- 러너의 다른 진입 스위치(호가 · 손절 미상주 · 정합 · 가격 괴리)는 재현하지 않는다.
"""

from __future__ import annotations

import asyncio
import random
from bisect import bisect_right
from contextlib import contextmanager
from dataclasses import dataclass, field
from dataclasses import replace as dc_replace
from datetime import UTC, date, datetime, timedelta
from decimal import ROUND_FLOOR, Decimal
from typing import TYPE_CHECKING, Any, cast

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping

from updown.analysis.indicators.open_bar import OPEN_LOOKBACK_DAYS
from updown.analysis.indicators.reference import RefNeeds, needs_of, reference_regime
from updown.analysis.playbook.types import (
    BreadthDays,
    CoinFundingLock,
    CoinLock,
    MarketLock,
    OpenBarAdd,
)
from updown.common.domain.instrument import Timeframe
from updown.common.domain.releases import ReleaseSchedule
from updown.common.domain.session import MarketCalendar
from updown.common.domain.venue_series import VenueSeries
from updown.decision.allocation import Basket, as_members
from updown.decision.rank_order import lookback_return, rank_order
from updown.marketdata.ingest.timeframes import interval
from updown.orchestration.fund_replay.runner_rules import (
    ContractSpec,
    add_contracts,
    add_wanted_spare,
    booked_add,
    dropped_add,
    entry_contracts,
    filled_exposure,
    isolated_margin,
    wallet_adjust,
    with_add,
)
from updown.orchestration.rebalancer.coordinator import Coordinator
from updown.orchestration.rebalancer.engine import RebalanceEngine
from updown.orchestration.rebalancer.legs import isolated_attributions
from updown.orchestration.rebalancer.live_adapter import SessionBridge
from updown.orchestration.rebalancer.wiring import wire_legs
from updown.orchestration.walkforward.ledger import Outcome
from updown.orchestration.walkforward.ref_inputs import (
    announcement_kinds_of,
    apply_ref_regime,
    brake_release_of,
    clear_ref_regime,
    market_day_of,
    ranked_breadth_of,
    ranked_days,
    washed_rule_of,
)
from updown.orchestration.walkforward.sealed import SealBreachError
from updown.orchestration.walkforward.session import between_marks
from updown.orchestration.walkforward.venue_inputs import venue_bars_of
from updown.portfolio.performance import TwrLedger

if TYPE_CHECKING:
    from collections.abc import Generator, Sequence

    from updown.common.domain.announcement import Announcement
    from updown.common.domain.candle import Candle
    from updown.orchestration.fund_replay.engine_leg import ReplayEngineLeg
    from updown.orchestration.rebalancer.legs import FundLeg
    from updown.orchestration.walkforward.ledger import TradeRecord
    from updown.orchestration.walkforward.session import Session

HOUR = timedelta(hours=1)
FOUR = timedelta(hours=4)
QUARTER = timedelta(minutes=15)
"""봉 사이 시계(`marks`)의 눈금 — 재현이 가진 가장 잔 봉(15 분) · 거래소 상주 주문도 이 간격."""


class MarkFeed:
    """봉 사이 시계의 급전 보기 — 실계좌 급전과 같은 꼴 (T1224 ③).

    실계좌 러너는 봉 사이(:15 · :30 · :45)에 세션 커서를 걷는 축 마감에 둔 채 **받은 봉**(관측)만
    늘려 `step_early(sub_at)` 를 부른다. 봉인 급전은 관측 = 판정(커서까지)이라 그 꼴을 낼 수
    없어서, 이 보기가 판정(`judged`)은 커서(걷는 축 마감)까지 · 관측(`observed`)은 시계 시각까지
    내준다. 봉인 급전의 커서는 하니스가 시계 시각으로 잠깐 옮겨 두고(봉인 검사는 그대로) 이
    보기의 `cursor` 는 옛 커서를 말한다 — `_sub_enter` 의 "커서 < 봉 시각 < 커서 + 축" 검사가
    실계좌와 같게 선다. `entry` 는 실계좌 급전의 걷는 축(`LiveFeed.entry`)과 같은 뜻이다.
    """

    def __init__(self, feed: Any, cursor: datetime, axis: Timeframe) -> None:
        """보기를 만든다.

        Args:
            feed: 판 세션의 급전(창 상한 감싸개 · 봉인 급전).
            cursor: 판 커서(걷는 축 마감 · 판정 끝).
            axis: 판 걷는 축.
        """
        self._feed = feed
        self._cursor = cursor
        self.entry = axis

    @property
    def cursor(self) -> datetime:
        """판정 시계 — 걷는 축 마감(봉 사이에는 안 움직인다 · 실계좌와 같다)."""
        return self._cursor

    def judged(self, frame: Timeframe, *, at: datetime | None = None) -> Sequence[Candle]:
        """판정 창 — 커서까지 닫힌 봉(실계좌 `judged` 와 같다)."""
        return cast(
            "Sequence[Candle]", self._feed.judged(frame, at=self._cursor if at is None else at)
        )

    def observed(self, frame: Timeframe) -> Sequence[Candle]:
        """관측 창 — 시계 시각까지 닫힌 봉(실계좌가 받은 봉과 같다)."""
        return cast("Sequence[Candle]", self._feed.observed(frame))

    def __getattr__(self, name: str) -> object:
        """나머지(축 목록 · 끝 여부 …)는 판 급전 그대로."""
        return getattr(self._feed, name)


def marked_pnl(record: TradeRecord, mark: Decimal) -> Decimal:
    """열린 매매 하나의 **평가 손익**(USDT · 비용 · 펀딩 전) — 걷기 식을 지금 값으로 (T971).

    Args:
        record: 보유 중인 매매(`margin_used` 가 있는 펀드 멤버 기록).
        mark: 지금 값(그 판의 마지막 닫힌 봉 종가).

    Returns:
        `margin_used x 실제 노출 x 값 변화율` + 불타기 추가분 + 이미 실현된 보정.
        실제 노출 = 체결이 만든 노출(`filled_leverage` · 재현은 계약으로 채운다) · 없으면
        `채운 비율 x 배율`(원장 의도 식). `margin_used` 가 없거나 값이 0 이하면 0.

    Note:
        청산 때 재현이 지갑에 닻 내리는 값은 계약 손익(= 실제 노출)이라 같은 자로 평가한다 — 청산
        순간 평가 ≈ 실현(비용 · 펀딩만 다르다). 반익을 덜었으면 그 절반은 덜어 낸 값, 나머지는 지금
        값으로 평균한다(`exit_average` 와 같다). 실현 잔고만 재면 열린 매매가 깊이 물린 날이 낙폭에
        안 잡혀 효율이 부풀었다(T968 §11 ③ — 재현 MDD 가 자정 실현 잔고라 평가 MDD 보다 얕을 수
        있음).
    """
    if record.margin_used is None or record.entry <= 0 or mark <= 0:
        return Decimal(0)
    sign = record.direction.sign
    average = record.average_with(mark)  # 반익 · 잠그기 줄을 반영(`exit_average` 와 같은 식)
    base = record.margin_used
    exposure = (
        record.filled_leverage
        if record.filled_leverage is not None
        else record.filled_ratio * record.leverage
    )
    pnl = base * exposure * (average - record.entry) * sign / record.entry
    if record.add_exposure > 0 and record.add_price is not None and record.add_price > 0:
        pnl += base * record.add_exposure * (mark - record.add_price) * sign / record.add_price
    return pnl + record.realized_adjust


class ReplayInputError(RuntimeError):
    """재현에 판이 선언한 진입 문의 입력이 빠졌다 — 걷기 전에 멈춘다(T968 · 규칙 #8)."""


@dataclass(frozen=True, slots=True)
class MarketLockTables:
    """시장 일부 확정(`market_lock` · T1060)의 재현 입력 — 과거 표를 읽은 것.

    Attributes:
        ranks: `FundingRankRule.table_market → (정산 시각, 순위)` 오름차순 — 실계좌는 엔진 작업이
            적은 정산 줄로 러너가 낸다(`lock_ranks_now`).
        ref: 기준 종목(BTC) 1H 종가 `{봉이 닫힌 시각: 종가}` — 실계좌는 러너가 받는다.
        end: 표 끝(이 뒤 시각은 모름).
        coin_funding: 판 종목 → 그 코인 `(정산 시각, % / 8h)` 오름차순(코인 펀딩 잠그기 ·
            실계좌는 러너가 공개 원천에서 받는다 · `coin_funding_now`). 없는 종목은 모름.

    Note:
        걸음마다 그 시각까지의 최근 몇 줄만 세션에 넣는다(실계좌 러너와 같은 꼴 · 앞보기 없음).
    """

    ranks: Mapping[str, Sequence[tuple[datetime, Decimal | None]]]
    ref: Mapping[datetime, Decimal]
    end: datetime
    coin_funding: Mapping[str, Sequence[tuple[datetime, Decimal]]] = field(
        default_factory=lambda: dict[str, Sequence[tuple[datetime, Decimal]]]()
    )


LOCK_RANK_ROWS = 12
"""재현이 걸음마다 넣는 펀딩 순위 줄 수(정산 12 번 = 4 일 · 실계좌 `LOCK_RANK_DAYS` 를 덮는다)."""
LOCK_REF_HOURS_PAD = 6
"""기준 1H 종가를 선언 시간 위로 더 넣는 시간(앞 점검 · 체결 시각 점검을 덮는다)."""
COIN_FUNDING_HOURS = 48
"""재현이 걸음마다 넣는 코인 펀딩 앞 시간(평균 창 24h + 앞 점검 · 실계좌 러너가 받는 폭과 같다)."""


_FRAME_MINUTES = {Timeframe.M15: 15, Timeframe.H1: 60, Timeframe.H4: 240}


@dataclass(slots=True)
class ReplayBoard:
    """판 하나 — 세션과 러너 규칙이 기억할 것.

    Attributes:
        symbol: 종목.
        session: 실계좌와 같은 설정의 봉인 세션(`fund_name` · 원장 · 스위치는 조립하는 쪽이 넣는다).
        spec: 거래소 계약 명세.
        funding: `(정산 시각, 요율)` 오름차순 — 러너가 주입하는 `recent_funding` 의 대리값.
        contracts: 매매 id → 진입 계약 수.
        seen: 크기를 정한 진입.
        settled: 계약 손익으로 맞춘 청산.
    """

    symbol: str
    session: Session
    spec: ContractSpec
    funding: Sequence[tuple[datetime, Decimal]] = ()
    contracts: dict[str, int] = field(default_factory=dict[str, int])
    seen: set[str] = field(default_factory=set[str])
    settled: set[str] = field(default_factory=set[str])
    needs: RefNeeds | None = None

    @property
    def minutes(self) -> int:
        """걸음 간격(분) — 세션의 걸음 축. 15분은 T345 조기 진입 재현(2026-10-02)."""
        return _FRAME_MINUTES[self.session.step_frame]

    @property
    def hours(self) -> int:
        """걸음 간격(시간 · 15분 걸음은 1) — 예전 호출 자리용."""
        return max(1, self.minutes // 60)


@dataclass(frozen=True, slots=True)
class ReplayEvent:
    """러너 규칙이 한 일 한 줄 (감사 · 대조용).

    Attributes:
        at: 시계 시각.
        symbol: 종목.
        kind: `entry` · `unfillable` · `add` · `add_dropped` · `close` · `margin_exhausted`.
        trade_id: 매매 id.
        detail: 계약 수 · 사유 · 보정액.
    """

    at: datetime
    symbol: str
    kind: str
    trade_id: str
    detail: str


@dataclass(slots=True)
class ReplayResult:
    """한 번 걸은 결과.

    Attributes:
        equity: `(UTC 자정, 펀드 잔고)` — 틱이 본 실현 잔고.
        events: 러너 규칙 사건.
        mtm: `(UTC 자정, 평가 잔고)` — 실현 잔고 + 열린 매매 평가 손익(코인 판 · 엔진 다리 ·
            비용 · 펀딩 전 · T971). 연구 엔진의 평가 MDD 와 같은 자로 재려고 둔다.
    """

    equity: list[tuple[datetime, Decimal]] = field(default_factory=list[tuple[datetime, Decimal]])
    events: list[ReplayEvent] = field(default_factory=list[ReplayEvent])
    mtm: list[tuple[datetime, Decimal]] = field(default_factory=list[tuple[datetime, Decimal]])
    shadow: list[tuple[datetime, dict[str, str]]] = field(
        default_factory=list[tuple[datetime, dict[str, str]]]
    )
    """`(UTC 자정, 그림자 장부 한눈)` — 그림자 브레이크를 선언했을 때만 찬다(T1275 C · 관측 ·
    날마다 실제 낙폭 · 그림자 낙폭 · 배수 · 연구 `xobs.r1x.bs` 의 날 칸과 같은 재료)."""
    cluster: dict[str, object] | None = None
    """무리 단위 청산 관측(T1275 D · 선언했을 때만) — `counts`(무리 · 점검 · 모름 · 걸림 · 되살림) ·
    `hits`(걸린 무리마다 걸린 시간 · 크기 · 값 ÷ 위험 · 점검 종가) · `fills`(닫힌 구성원의 청산가
    대 점검 종가 — 측정 엔진이 닫은 값과의 차)."""


def assemble(
    boards: Sequence[ReplayBoard],
    legs: Sequence[FundLeg],
    capital: Decimal,
    slots: int,
    engines: Sequence[ReplayEngineLeg] = (),
) -> Coordinator:
    """판들을 한 펀드로 묶는다 — 실계좌 펀드 생성과 같은 순서.

    `_create_fund` · `_wire_gate` · 첫 틱 순서를 따른다.

    Args:
        boards: 판들(세션 원장은 실계좌처럼 지갑 · 몫 · 예산이 들어 있어야 한다).
        legs: 다리 선언(`declared_legs`).
        capital: 시작 총자본.
        slots: 자리 수(예산 = 총자본 ÷ 자리).
        engines: 엔진 다리들(T608) — 실계좌처럼 조정자 포트로 끼운다(실현이 총자본에 든다 ·
            브레이크에서 뺀 다리면 `isolate` 가 귀속 키로 가린다 · 다리 문은 세션 포트만 받는다).

    Returns:
        조정자 — 첫 틱으로 예산을 나눠 준 뒤다. 판은 `fund_ready` 로 풀려 있다.
    """
    names = [(b.symbol, Decimal(1)) for b in boards] + [(e.symbol, Decimal(1)) for e in engines]
    basket = Basket(members=as_members(names))
    engine = RebalanceEngine(basket=basket, ledger=TwrLedger(equity=capital), slots=slots)
    ports: dict[str, Any] = {b.symbol: SessionBridge(session=b.session) for b in boards}
    for leg in engines:
        ports[leg.symbol] = leg.engine
    coordinator = Coordinator(engine=engine, ports=dict(ports))
    # ⭐ 420차 — 실계좌 `_wire_gate` 와 같다: 브레이크에서 뺀 다리가 있으면
    #    본 다리 원장 낙폭을 준다.
    coordinator.isolate(isolated_attributions(legs))
    wire_legs(
        coordinator.ports,
        legs,
        coordinator.brake_drawdown,
        coordinator.memory,
        lambda: coordinator.engine.balance,
    )
    coordinator.tick()
    for b in boards:
        b.session.fund_ready = True
        b.needs = needs_of(b.session.playbooks)
    return coordinator


class FundReplay:
    """판들을 한 시계로 걷는다."""

    def __init__(
        self,
        boards: Sequence[ReplayBoard],
        coordinator: Coordinator,
        ref_4h: Sequence[Candle],
        *,
        seed: int,
        engines: Sequence[ReplayEngineLeg] = (),
        membership: Callable[[str, datetime], frozenset[str] | None] | None = None,
        market_values: Callable[[date, BreadthDays], tuple[Decimal | None, Decimal | None] | None]
        | None = None,
        release_schedule: ReleaseSchedule | None = None,
        allow_unknown_inputs: bool = False,
        event_calendar: MarketCalendar | None = None,
        announcements: Sequence[Announcement] | None = None,
        market_lock: MarketLockTables | None = None,
        live_walk: bool = False,
        venue: Mapping[str, VenueSeries] | None = None,
        rank_refs: Callable[[str, Timeframe, datetime], Decimal | None] | None = None,
        marks: bool = False,
    ) -> None:
        """걸음을 준비한다.

        Args:
            boards: 판들(`assemble` 뒤).
            coordinator: 펀드 조정자.
            ref_4h: 기준(BTC) 4H 봉 오름차순 — 국면값을 여기서 낸다.
            seed: 같은 시각 판 순서를 섞는 씨앗(실계좌는 도착 순서).
            engines: 엔진 다리들(T608) — 정시마다 봉을 흘리고 마감을 처리한다 · 증거금을 나눠 쓴다.
            membership: `(종목, 시각) → 신규 진입을 허용할 다리 id`(T786 · 분기 우주 펀드) —
                실계좌 `_universe_step` 이 세션에 거는 `entry_legs` 와 같다. 빈 집합이고 보유가
                없으면 그 걸음은 커서만 민다(`Session.idle_advance` · 실계좌는 그 판을 내린다).
                None 이면 예전과 같다(고정 목록).
            market_values: `(날, 선언) → (종목 폭, 뒤처진 묶음 수익)` — 그날 종가까지로 잰 시장
                전체 값. 실계좌는 러너가 DB 줄을 읽어 넣는다(`_inject_market_values`). None 이면
                값을 모르는 것으로 돈다(`entry_washed` 를 선언한 다리는 진입을 보류한다).
            release_schedule: 발표 일정(`entry_event_window`) — 실계좌는 러너가 설정 파일에서
                읽어 넣는다. None 이면 모르는 것으로 돈다(그 문을 선언한 다리는 진입 보류).
            allow_unknown_inputs: 참이면 선언한 문의 입력(일정 · 시장 값)이 없어도 돈다(옛 재현과
                맞대기용). 거짓(기본)이면 시작 점검(`check_inputs`)이 막는다.
            event_calendar: 다른 시장의 정규장 달력(`open_bar_add` · T1045) — 실계좌는 러너가
                설정 파일에서 읽어 넣는다. None 이면 모르는 것으로 돈다(그 선언의 다리는 안 싣는다).
                `market_values` 는 순위 폭 선언(`entry_ranked_breadth`)도 받는다 — 그때 값은
                `(순위 폭, None)` 이다(실계좌 표 줄과 같은 꼴).
            announcements: 거래소 공지 사건 전부(T1045 · 실계좌 작업과 같은 제목 규칙 ·
                짝짓기로 만든 것). 걸음마다 그 판 계약 · 그 판 다리 갈래 · **본 시각(`seen_at`)
                ≤ 시계** 인 것만 세션에 넣는다(실계좌 러너 `_inject_announcements` 와 같은 꼴 ·
                앞보기 없음). None 이면 모르는 것으로 돈다(그 선언의 다리는 진입 0 — 시작 점검이
                막는다).
            market_lock: 시장 일부 확정의 과거 표(T1060 · 펀딩 순위 · 기준 1H 종가). 걸음마다 그
                시각까지의 최근 줄만 세션에 넣는다. None 이면 모르는 것으로 돈다(확정 0 — 시작
                점검이 막는다).
            live_walk: 실계좌 걸음 꼴(T1060 · `FR_WALK=live`) — 판은 판 축으로 걷고 축 사이 정시엔
                러너의 봉 사이 시계와 같은 점검만 한다(`_between`). 기본 = 옛 걸음.
            venue: 다른 거래소 15 분봉 열(판 계약 이름 → 과거 전체 열 · T973 `venue_bars` · 폭락
                바닥 롱의 판정 자료). 걸음마다 **그 시각까지 닫힌 봉**의 끝 `venue_bars` 개를 세션에
                넣는다(실계좌 러너 `_inject_venue` · `VenueCache.get` 과 같은 꼴 · 앞보기 없음).
                None(기본)이면 예전과 같다 — 넣지 않는다(그 선언의 다리는 판정 자료 없음 = 진입 0).
            rank_refs: `(종목, 축, 봉 시작) → 그 봉 종가` — 같은 봉 차례(`same_bar_rank` ·
                T1162 ⑥)의 앞 N 봉 종가가 판 봉 창(창 시작 앞 수백 봉) 밖일 때 읽는 과거
                표(T1165). 실계좌 러너는 급전 창(800 봉) 밖이라 REST 로 그 봉 하나를 받는다
                (`LiveRunner._rank_ref`) — 재현은 같은 거래소 과거 표로 대신한다. 표에도
                없으면 점수 없음(맨 뒤 · 실계좌 "못 받으면 맨 뒤"). None 이면 받을 길이 없다 —
                그 선언이 있으면 시작 점검이 막고(`allow_unknown_inputs` 로만 돈다), 그때 창
                밖인 판은 차례에서 뺀다(씨앗 자리 그대로 · `rank_stats` 에 센다).
            marks: 실계좌 봉 사이 시계(T1224 ③) — 판은 걷는 축 마감에만 `step()` 하고, 그
                사이에는 판마다 러너와 같은 시각(`session.between_marks` · 조기 분 · 짧은 축 봉
                마감)에 `step_early(sub_at)` 만 한다(`MarkFeed` 보기로 · 실계좌 꼴). 가격 축이 있는
                판은 15 분마다 거래소에 걸어 둔 주문(`Session.settle_resident`)을 본다 — 실계좌는
                거래소가 집행한다. 시계 눈금은 15 분. 기본 거짓 = 옛 걸음(지난 재현 숫자 그대로).

        Raises:
            ReplayInputError: 판의 매매법이 선언한 문의 입력이 없을 때(`allow_unknown_inputs` 거짓).
        """
        self.boards = list(boards)
        self.coordinator = coordinator
        self.engines = list(engines)
        self._loop: asyncio.AbstractEventLoop | None = asyncio.new_event_loop() if engines else None
        self._ref = list(ref_4h)
        self._ref_ends = [c.ts + FOUR for c in self._ref]
        self._rnd = random.Random(seed)
        self._membership = membership
        self._market_values = market_values
        self._release_schedule = release_schedule
        self._allow_unknown = allow_unknown_inputs
        self._event_calendar = event_calendar
        self._announcements = announcements
        self._lock = market_lock
        self._live_walk = live_walk
        """실계좌 걸음 꼴(T1060 · `FR_WALK=live`) — 판 축으로 걷고 축 사이 정시엔 점검만."""
        self._lock_times: dict[str, list[datetime]] = (
            {}
            if market_lock is None
            else {key: [row[0] for row in rows] for key, rows in market_lock.ranks.items()}
        )
        self._coin_times: dict[str, list[datetime]] = {}
        self._venue = venue
        self._rank_refs = rank_refs
        self._marks = marks
        self.mark_stats: dict[str, int] = {}
        """봉 사이 시계 셈(T1224 ③) — `early`(조기 분 걸음) · `sub`(짧은 축 봉 걸음) · `opened`(그
        걸음에 든 매매) · `resident`(거래소 상주 주문으로 닫힌 매매)."""
        self.rank_stats: dict[str, int] = {}
        """같은 봉 차례 깔때기(T1165) — `ranked`(차례를 편 시각) · `reordered`(씨앗 차례와
        달라짐) · `ref_window`(앞 종가를 판 봉 창에서) · `ref_table`(과거 표에서) ·
        `ref_missing`(표에도 없음 = 점수 없음 · 맨 뒤) · `no_ref_source`(받을 길 없음 = 차례에서
        뺌) · `board_ended`(봉인 끝 · 멈춘 판 = 걷지 않으므로 뺌). 재현 결과에 싣는다 — 차례가
        한 번도 안 선 것을 숫자로 본다."""
        self._funding_times: dict[int, list[datetime]] = {}
        """판(id)마다 정산 시각 열 — `_inject_funding` 이 처음 쓸 때 짓는다."""
        """코인 펀딩 표의 종목별 정산 시각 열(처음 넣을 때 한 번 만든다)."""
        # T1045 — 판마다 넣을 사건(그 판 계약 · 그 판 다리 갈래 · 본 시각 순)과 그 시각 열.
        self._announced: dict[str, tuple[list[datetime], list[Announcement]]] = {}
        for board in self.boards:
            board.session.release_schedule = release_schedule
            if any(getattr(b, "open_bar_add", None) is not None for b in board.session.playbooks):
                board.session.event_calendar = event_calendar
            kinds = announcement_kinds_of(board.session.playbooks)
            if kinds and announcements is not None:
                mine = sorted(
                    (e for e in announcements if e.symbol == board.symbol and e.kind in kinds),
                    key=lambda e: (e.seen_at, e.announced_at, e.token),
                )
                self._announced[board.symbol] = ([e.seen_at for e in mine], mine)
        self.result = ReplayResult()
        if not allow_unknown_inputs:
            self.check_inputs()

    def check_inputs(self, start: datetime | None = None, end: datetime | None = None) -> None:
        """판들이 선언한 진입 문의 **입력이 다 들어왔나** 걷기 전에 본다 (T968).

        실계좌 러너는 일정 · 시장 전체 값 · 기준 봉을 넣는데 재현이 빠뜨리면 세션은 "모름 = 보류"
        (규칙 #8-1)로 그 다리 진입을 조용히 막고, 결과는 그럴듯한 숫자로 나온다(T968 — 숏 다리
        0 · 열 달 거의 무매매). 그래서 재현에서는 모름을 결과로 두지 않고 시작 전에 멈춘다.

        Args:
            start: 걷기 시작(주면 기준 봉 · 일정이 그 시각을 덮는지도 본다).
            end: 걷기 끝(주면 일정 끝도 본다).

        Raises:
            ReplayInputError: 빠진 입력 · 모자란 기준 봉 · 창을 못 덮는 일정.
        """
        books = [b for board in self.boards for b in board.session.playbooks]
        missing: list[str] = []
        windows = [b.entry_event_window for b in books if b.entry_event_window is not None]
        if windows and self._release_schedule is None:
            missing.append("발표 일정(entry_event_window)")
        if windows and self._release_schedule is not None and start is not None and end is not None:
            span = max(timedelta(hours=float(w.hours)) for w in windows)
            if (
                start - span < self._release_schedule.since
                or end + span > self._release_schedule.horizon
            ):
                missing.append(
                    f"발표 일정이 창을 못 덮음({self._release_schedule.since:%Y-%m-%d} ~ "
                    f"{self._release_schedule.horizon:%Y-%m-%d})"
                )
        if any(b.entry_washed is not None for b in books) and self._market_values is None:
            missing.append("시장 전체 값(entry_washed)")
        if brake_release_of(books) is not None and self._market_values is None:
            missing.append("시장 전체 값(drawdown_brake.release)")
        if ranked_breadth_of(books) is not None and self._market_values is None:
            missing.append("순위 폭(entry_ranked_breadth)")
        if announcement_kinds_of(books) and self._announcements is None:
            missing.append("공지 사건(entry_announcement)")
        if (
            any(getattr(b, "same_bar_rank", None) is not None for b in books)
            and self._rank_refs is None
        ):
            # T1165 — 앞 N 봉(2,880 = 120 일) 종가는 창 앞쪽 몇 달 동안 판 봉 창 밖이다. 받을 길이
            # 없으면 그동안 차례가 반쯤만 서는데 결과는 그럴듯하게 나온다(T968 과 같은 꼴).
            missing.append("같은 봉 차례의 창 밖 앞 종가(same_bar_rank · rank_refs)")
        missing += self._open_add_gaps(start, end)
        missing += self._lock_gaps(start, end)
        if start is not None:
            have = bisect_right(self._ref_ends, start)
            need = max(
                (
                    board.needs.bars
                    for board in self.boards
                    if board.needs and not board.needs.empty
                ),
                default=0,
            )
            if need and have <= need:
                missing.append(f"기준 4H 봉 {have} 개 ≤ 국면값 요구 {need} 개(시작 전 마감 봉)")
        if missing:
            raise ReplayInputError("재현 입력 빠짐 — " + " · ".join(missing))

    def _open_add_gaps(self, start: datetime | None, end: datetime | None) -> list[str]:
        """개장 점검 봉 더 싣기(`open_bar_add`)를 선언한 판의 입력 빠짐 (T1045 · T968 같은 꼴).

        Args:
            start: 걷기 시작(주면 달력이 그 시각부터 덮는지 본다).
            end: 걷기 끝.

        Returns:
            빠진 것 설명들 — 달력 없음 · 달력이 창을 못 덮음 · 점검 봉 축(또는 5m)이 없는 판.
        """
        out: list[str] = []
        rules: list[tuple[ReplayBoard, OpenBarAdd]] = [
            (board, cast("OpenBarAdd", rule))
            for board in self.boards
            for b in board.session.playbooks
            if (rule := getattr(b, "open_bar_add", None)) is not None
        ]
        if not rules:
            return out
        if self._event_calendar is None:
            out.append("시장 달력(open_bar_add)")
        elif start is not None and end is not None:
            for market in sorted({rule.market for _board, rule in rules}):
                known = self._event_calendar.known_range.get(market)
                lo = (start - timedelta(days=OPEN_LOOKBACK_DAYS)).date()
                if known is None or known[0] > lo or known[1] < end.date():
                    have = "없음" if known is None else f"{known[0]} ~ {known[1]}"
                    out.append(f"시장 달력 {market} 이 창을 못 덮음({have})")
        bare = sorted(
            {
                board.symbol
                for board, rule in rules
                if Timeframe.M5 not in board.session.feed.timeframes
                and rule.timeframe not in board.session.feed.timeframes
            }
        )
        if bare:
            out.append(f"점검 봉 축이 없는 판 {len(bare)}개({', '.join(bare[:5])})")
        if start is not None:
            # 시작 전에 점검 봉 앞 봉(평균 참범위 창)이 없으면 창 앞쪽 점검이 통째로 "모름" 이 된다.
            short = sorted(
                {
                    board.symbol
                    for board, rule in rules
                    if board.symbol not in bare
                    and len(
                        board.session.feed.judged(
                            Timeframe.M5
                            if Timeframe.M5 in board.session.feed.timeframes
                            else rule.timeframe
                        )
                    )
                    <= rule.atr_period + 1
                }
            )
            if short:
                out.append(
                    f"시작 전 점검 봉 축 봉이 모자란 판 {len(short)}개({', '.join(short[:5])})"
                )
        # 걸음이 점검 봉보다 굵으면 점검 봉이 닫힌 뒤 몇 시간 늦게 지난 값으로 더 싣게 된다(실계좌는
        # 5m 걸음 · 30 분 넘으면 버림) — 재현 판은 점검 봉 축 이하로 걸어야 한다.
        coarse = sorted(
            {
                board.symbol
                for board, rule in rules
                if timedelta(minutes=board.minutes) > interval(rule.timeframe)
            }
        )
        if coarse and not self._live_walk:
            out.append(f"점검 봉보다 굵게 걷는 판 {len(coarse)}개({', '.join(coarse[:5])})")
        return out

    def _lock_gaps(self, start: datetime | None, end: datetime | None) -> list[str]:
        """시장 일부 확정(`market_lock`)을 선언한 판의 입력 빠짐 (T1060 · T968 같은 꼴).

        Args:
            start: 걷기 시작(주면 표가 그 시각부터 덮는지 본다).
            end: 걷기 끝.

        Returns:
            빠진 것 설명들 — 표 없음 · 순위 · 기준 봉이 창을 못 덮음 · 점검 간격보다 굵게 걷는 판.
        """
        rules: list[tuple[ReplayBoard, MarketLock]] = [
            (board, cast("MarketLock", rule))
            for board in self.boards
            for b in board.session.playbooks
            if (rule := getattr(b, "market_lock", None)) is not None
        ]
        coins: list[tuple[ReplayBoard, CoinLock]] = [
            (board, rule)
            for board in self.boards
            for b in board.session.playbooks
            for rule in cast("tuple[CoinLock, ...]", getattr(b, "coin_locks", ()) or ())
        ]
        if not rules and not coins:
            return []
        out: list[str] = []
        lock = self._lock
        if lock is None:
            out.append("시장 일부 확정 표(market_lock)")
        elif (
            coins
            and not lock.coin_funding
            and any(isinstance(rule, CoinFundingLock) for _b, rule in coins)
        ):
            # 펀딩 표가 통째로 없으면 멈춘다 — 종목 하나가 빠진 것은 그 잠그기만 모름으로 센다
            # (실계좌도 원천에 없는 짝은 모름이다).
            out.append("코인 펀딩 표(coin_locks)")
        if lock is not None and rules and start is not None and end is not None:
            for key in sorted({rule.funding.table_market for _board, rule in rules}):
                rows = lock.ranks.get(key, ())
                known = [at for at, value in rows if value is not None]
                if not known or known[0] > start or rows[-1][0] < end - timedelta(hours=8):
                    have = "없음" if not known else f"{known[0]:%Y-%m-%d} ~ {rows[-1][0]:%Y-%m-%d}"
                    out.append(f"펀딩 순위 {key} 가 창을 못 덮음({have})")
            hours = max(rule.ref_hours for _board, rule in rules)
            first = utc_hour(start) - timedelta(hours=hours + LOCK_REF_HOURS_PAD)
            # 마지막 점검 = 끝 시각을 정시로 내린 시각(그 뒤 15 분 걸음은 같은 점검을 다시 본다) —
            # 표 끝이 그 정시면 창을 덮는다(23:45 끝 창 · 23 시 끝 표 · F 재현 첫 띄움에서 멈췄다).
            last = utc_hour(end)
            if first not in lock.ref or last not in lock.ref or lock.end < last:
                out.append(f"기준 1H 종가 표가 창을 못 덮음(끝 {lock.end:%Y-%m-%d %H} 시)")
        # 걸음이 점검 간격보다 굵으면 점검 시각을 몇 시간 늦게 지난 값으로 보게 된다(실계좌는
        # 정시마다 깨운다) — 재현 판은 점검 간격 이하로 걸어야 한다.
        every: list[tuple[ReplayBoard, MarketLock | CoinLock]] = [*rules, *coins]
        coarse = sorted(
            {
                board.symbol
                for board, rule in every
                if timedelta(minutes=board.minutes) > timedelta(hours=rule.check_hours)
            }
        )
        if coarse and not self._live_walk:
            out.append(f"일부 확정 점검보다 굵게 걷는 판 {len(coarse)}개({', '.join(coarse[:5])})")
        return out

    def _inject_lock(self, board: ReplayBoard, t: datetime) -> None:
        """그 판에 잠그기의 바깥 값(그 시각까지 최근 줄)을 넣는다 — 실계좌 러너와 같은 꼴.

        선언이 없는 판은 손대지 않는다. 표가 없으면 비운다(모름 · 시작 점검이 먼저 막는다).
        코인 펀딩은 그 판 종목의 `t` 이하 정산(앞 `COIN_FUNDING_HOURS` 시간)만.
        """
        locks: dict[str, MarketLock] = {
            rule.funding.table_market: rule
            for b in board.session.playbooks
            if (rule := cast("MarketLock | None", getattr(b, "market_lock", None))) is not None
        }
        coins = any(
            isinstance(rule, CoinFundingLock)
            for b in board.session.playbooks
            for rule in cast("tuple[CoinLock, ...]", getattr(b, "coin_locks", ()) or ())
        )
        if not locks and not coins:
            return
        s = board.session
        lock = self._lock
        if lock is None or t > lock.end:
            s.market_lock_ranks = {}
            s.market_lock_ref = None
            s.coin_funding = None
            return
        if coins:
            rows = lock.coin_funding.get(board.symbol)
            if rows is None:
                s.coin_funding = None
            else:
                times = self._coin_times.setdefault(board.symbol, [at for at, _v in rows])
                hi = bisect_right(times, t)
                lo = bisect_right(times, t - timedelta(hours=COIN_FUNDING_HOURS))
                s.coin_funding = tuple(rows[lo:hi])
        if not locks:
            return
        ranks: dict[str, tuple[tuple[datetime, Decimal | None], ...]] = {}
        for key in locks:
            rows_r = lock.ranks.get(key)
            if rows_r is None:
                continue
            k = bisect_right(self._lock_times[key], t)
            ranks[key] = tuple(rows_r[max(0, k - LOCK_RANK_ROWS) : k])
        s.market_lock_ranks = ranks
        hours = max(rule.ref_hours for rule in locks.values()) + LOCK_REF_HOURS_PAD
        top = utc_hour(t)
        s.market_lock_ref = {
            at: lock.ref[at]
            for at in (top - timedelta(hours=h) for h in range(hours + 1))
            if at in lock.ref
        }

    def run(self, start: datetime, end: datetime) -> ReplayResult:
        """`start` 다음 시간부터 `end` 까지 한 시간씩 민다.

        Args:
            start: 판들의 봉인 시작(세션 커서)과 같은 시각(UTC · 정시).
            end: 끝 시각.

        Returns:
            걸은 결과.
        """
        # ⭐ 시계 눈금 = 판들 걸음 중 가장 잔 것(최대 1시간). 전부 1H · 4H 면 예전과 한 시간씩 ·
        #    같은 순서 · 같은 난수 소비라 결과가 한 비트도 안 바뀐다. 15분 판(T345 조기 진입)이
        #    있으면 15분씩 밀되 정시 일(기준 국면 · 펀딩 · 펀드 틱 · 자정 잔고)은 정시에만 한다.
        if not self._allow_unknown:
            self.check_inputs(start, end)
        tick = min([HOUR, *(timedelta(minutes=b.minutes) for b in self.boards)])
        if self._marks:
            tick = min(tick, QUARTER)
        t = start
        while t < end:
            t += tick
            on_hour = t.minute == 0
            if on_hour and t.hour % 4 == 0:
                self._inject_ref(t)
                self._inject_market(t)
            if on_hour:
                self._inject_funding(t)
            if on_hour and self.engines:
                self._advance_engines(t)
            of_day = t.hour * 60 + t.minute
            due = [b for b in self.boards if of_day % b.minutes == 0]
            self._rnd.shuffle(due)
            due = self._rank_due(due, t)
            if self._marks:
                # T1224 ③ — 거래소에 걸어 둔 주문은 봉 안에서 집행된다(걷는 판은 `_settle` 이 본다).
                self._resident(t, due)
            for board in due:
                if self._membership is not None:
                    allowed = self._membership(board.symbol, t)
                    if board.session.entry_legs != allowed:
                        board.session.entry_legs = allowed
                    if board.session.idle_advance():
                        continue
                self._halt_if_exhausted(board, t)
                self._inject_announcements(board, t)
                self._inject_lock(board, t)
                self._inject_venue(board, t)
                board.session.step()
                self._after_step(board, t)
            # T1275 D — 같은 시각 판들이 다 걸은 뒤, 무리 답을 몰라(형제 판의 그 봉이 아직
            #    없었다) 미룬 판을 한 번 쓸어 다시 묻는다 — 걸렸으면 그 걸음 종가로 닫힌다(러너의
            #    다시 묻기와 같은 일). 책이 없으면 `cluster_waiting` 이 늘 None 이라 아무 일도 없다.
            for board in due:
                if getattr(board.session, "cluster_waiting", None) is None:
                    continue
                if board.session.cluster_recheck():
                    self._after_step(board, t)
            if self._live_walk and on_hour:
                # T1060 — 실계좌 걸음 꼴: 판 축(4H) 사이 정시엔 러너의 봉 사이 시계와 같은 점검만
                for board in self.boards:
                    if board.minutes > 60 and of_day % board.minutes != 0:
                        self._between(board, t, entries=not self._marks)
            if self._marks:
                self._mark_steps(t, due)
            if on_hour and t.hour % 4 == 0:
                self.coordinator.tick()
            if on_hour and t.hour == 0:
                balance = self.coordinator.engine.balance
                self.result.equity.append((t, balance))
                self.result.mtm.append((t, balance + self.open_value()))
                view = self.coordinator.brake_shadow_view()
                if view is not None:  # T1275 C — 선언이 없으면 아무것도 안 쌓는다
                    self.result.shadow.append((t, view))
        self._note_clusters()
        return self.result

    def _note_clusters(self) -> None:
        """무리 단위 청산이 만든 값을 결과에 싣는다 (T1275 D · 관측 규약) — 책이 없으면 그대로.

        걸린 무리마다 그 점검 봉 종가(측정 엔진이 닫은 값)와 구성원 기록의 실제 청산가 · 청산 시각 ·
        `note` 를 나란히 둔다 — 재현 리포트가 "닫힌 값 ÷ 점검 종가" 를 세는 재료다.
        """
        state = self.coordinator.memory.cluster
        if not state.counts and not any(
            getattr(b.session, "fund_exits", None) is not None for b in self.boards
        ):
            return
        records = {r.trade_id: r for b in self.boards for r in b.session.ledger.records}
        fills: list[dict[str, object]] = []
        for row in state.hits:
            closes = cast("dict[str, str]", row.get("closes", {}))
            for tid, close_t in closes.items():
                rec = records.get(tid)
                fills.append(
                    {
                        "trade_id": tid,
                        "bar": row["bar"],
                        "at": row["at"],
                        "close_at_check": close_t,
                        "exit_price": None
                        if rec is None or rec.exit_price is None
                        else str(rec.exit_price),
                        "closed_at": None
                        if rec is None or rec.closed_at is None
                        else rec.closed_at.isoformat(),
                        "note": None if rec is None else rec.note,
                    }
                )
        self.result.cluster = {
            "counts": dict(state.counts),
            "hits": list(state.hits),
            "fills": fills,
        }

    def _rank_due(self, due: list[ReplayBoard], t: datetime) -> list[ReplayBoard]:
        """같은 신호 봉 진입 차례(`same_bar_rank` · T1162 ⑥)를 선언한 판만 그 차례로 다시 편다.

        실계좌 러너의 판 사이 줄(`walkforward.rank_turn`)과 같은 셈이다 — 그 시각이 신호 봉 마감
        (축 경계) 또는 조기 진입 분이고 그 다리에 자격이 있는 판들의 자리에, 수익 작은 종목부터
        (`decision.rank_order`) 다시 넣는다. 다른 판의 자리 · 씨앗 차례는 그대로다.

        Args:
            due: 이 시각에 걸을 판(씨앗으로 섞인 차례).
            t: 시각.

        Returns:
            새 차례. 선언한 판이 둘 미만이면 그대로.

        Raises:
            SealBreachError: 판 커서가 시계보다 한 걸음 넘게 뒤다(`_closed_at` · 진짜 미래 요구).
            KeyError: 선언한 축을 판 급전이 안 들고 있다(설정 결함 — 차례 없이 조용히 걷지 않는다).

        Note:
            🔴 T1165 결함(12-03): 봉을 `inner.judged(tf, at=t)` 로 읽었는데 이 함수는 판 걸음
            (`session.step()` = 커서를 한 걸음 민 뒤 판정) **앞**에서 불려 그때 커서는 아직
            `t - 걸음` 이다 — 봉인 급전이 `SealBreachError` 를 냈고 `except Exception: continue` 가
            삼켜 자격 판이 늘 0 이었다(재현에서 차례가 한 번도 안 섰다 · 흔적 없음). 이제 `t` 에
            닫힌 봉을 `_closed_at` 으로 읽고(실계좌 러너도 그 봉을 받은 뒤 줄을 선다) 예외는 삼키지
            않는다. 앞 N 봉 종가가 판 봉 창 밖이면 `rank_refs`(과거 표)에서 읽는다.
        """
        slots: list[int] = []
        scores: dict[str, Decimal | None] = {}
        stats = self.rank_stats
        for k, board in enumerate(due):
            s = board.session
            book = next((b for b in s.playbooks if b.same_bar_rank is not None), None)
            rule = None if book is None else book.same_bar_rank
            if book is None or rule is None:
                continue
            legs = s.entry_legs if self._membership is None else self._membership(board.symbol, t)
            if not s.auto or (legs is not None and book.playbook_id not in legs):
                continue
            span = interval(rule.timeframe)
            secs = int(span.total_seconds())
            stamp = int(t.timestamp())
            early_min = None if book.early_entry is None else book.early_entry.minute
            if stamp % secs == 0:
                early, start = False, t - span
            elif early_min is not None and (stamp % secs) == early_min * 60:
                early, start = True, datetime.fromtimestamp(stamp - stamp % secs, tz=UTC)
            else:
                continue
            inner = getattr(s.feed, "_inner", s.feed)
            if getattr(s, "paused", False) or getattr(inner, "finished", False):
                # 봉인 끝(자료가 창 끝보다 먼저 끝난 종목) · 멈춘 판은 이 시각에 걷지 않는다
                # (`step()` 이 커서를 못 민다) — 줄에 세울 걸음이 없다.
                stats["board_ended"] = stats.get("board_ended", 0) + 1
                continue
            rows = self._closed_at(board, rule.timeframe, t)
            ref_at = start - span * rule.lookback_bars
            i = bisect_right(rows, ref_at, key=lambda c: c.ts) - 1
            ref = rows[i].close if i >= 0 and rows[i].ts == ref_at else None
            if ref is not None:
                stats["ref_window"] = stats.get("ref_window", 0) + 1
            elif self._rank_refs is None:
                # 받을 길이 없다(`allow_unknown_inputs` 로만 여기 온다) — 점수 없음으로 맨 뒤에
                # 몰면 이름 순이 씨앗 차례를 덮는다. 차례에서 빼 씨앗 자리 그대로 둔다.
                stats["no_ref_source"] = stats.get("no_ref_source", 0) + 1
                continue
            else:
                ref = self._rank_refs(board.symbol, rule.timeframe, ref_at)
                key = "ref_table" if ref is not None else "ref_missing"
                stats[key] = stats.get(key, 0) + 1
            if early:
                frame = s.price_frame or s.step_frame
                sub = self._closed_at(board, frame, t)
                value = sub[-1].close if len(sub) and sub[-1].ts >= start else None
            else:
                value = rows[-1].close if len(rows) and rows[-1].ts == start else None
            slots.append(k)
            scores[board.symbol] = lookback_return(value, ref)
        if len(slots) < 2:
            return due
        by_symbol = {due[k].symbol: due[k] for k in slots}
        out = list(due)
        for k, symbol in zip(slots, rank_order(scores), strict=True):
            out[k] = by_symbol[symbol]
        stats["ranked"] = stats.get("ranked", 0) + 1
        if [b.symbol for b in out] != [b.symbol for b in due]:
            stats["reordered"] = stats.get("reordered", 0) + 1
        return out

    @staticmethod
    def _closed_at(board: ReplayBoard, frame: Timeframe, t: datetime) -> Sequence[Candle]:
        """판 급전에서 시각 `t` 에 **닫힌** 봉까지 — 그 판이 `t` 로 걷기 **앞**에 읽는다 (T1165).

        Args:
            board: 이 시각에 걸을 판.
            frame: 읽을 축.
            t: 시계 시각(그 판이 곧 걸어갈 시각).

        Returns:
            `t` 까지 마감된 봉(`AsOfSequence` — 그 뒤 봉은 안 보인다).

        Raises:
            SealBreachError: 판 커서가 `t` 보다 한 걸음 넘게 뒤 — 이 판은 `t` 로 걷지 않으므로
                `t` 의 봉은 그 판에게 미래다(걸음 결함).
            KeyError: 판 급전에 그 축이 없다.

        Note:
            차례는 판 걸음(커서를 한 걸음 민 뒤 판정) 앞에 정해야 해서 그때 커서는 `t - 걸음` 이다.
            시계는 이미 `t` 이고 이 판은 곧 `t` 로 걸으므로 `t` 에 닫힌 봉은 앞보기가 아니다 —
            실계좌 러너도 방금 닫힌 봉을 받은 뒤 줄을 선다. 그래서 **한 걸음 안에서만** 커서를 잠깐
            `t` 로 옮겨 읽고 되돌린다(`_between` 과 같은 꼴 · 봉인 검사는 `judged` 가 그대로 한다).
        """
        feed = board.session.feed
        inner = getattr(feed, "_inner", feed)
        saved = cast("datetime", inner.cursor)
        if t <= saved:
            return inner.judged(frame, at=t)
        if t - saved > timedelta(minutes=board.minutes):
            raise SealBreachError(
                f"{board.symbol} 커서 {saved.isoformat()} 가 시계 {t.isoformat()} 보다 한 걸음"
                f"({board.minutes} 분) 넘게 뒤다 — 이 판은 {t.isoformat()} 로 걷지 않는다"
            )
        inner._cursor = t  # pyright: ignore[reportAttributeAccessIssue]
        try:
            return inner.judged(frame, at=t)
        finally:
            inner._cursor = saved  # pyright: ignore[reportAttributeAccessIssue]

    def _between(self, board: ReplayBoard, t: datetime, *, entries: bool = True) -> None:
        """축 사이 정시 — 실계좌 러너의 봉 사이 시계와 같은 일만 한다 (T1060 · `FR_WALK=live`).

        실계좌는 판 축(첫 다리 축) 마감에만 걷고, 그 사이 정시에는 잠그기 점검(`_hour_step` →
        `Session.lock_check`) · 개장 점검 봉 더 싣기(`open_add_check`) · 짧은 축 다리의 진입
        (`_keep_early_clock` → `step_early(sub_at)`)만 한다 — 청산 · 손절 판정 · 판 축 다리의
        진입은 축 걸음에서만. 볼 것이 없으면(볼 보유 · 점검 봉 · 짧은 축 다리 없음) 안 한다.

        봉인 급전은 커서까지의 봉만 내므로 그 시각까지 잠깐 커서를 옮겨 읽고 되돌린다 — 그 시각에
        닫힌 봉만 본다(앞보기 아님 · 되감기 시계가 그 시각이다).

        Args:
            board: 판.
            t: 시계 시각(정시).
            entries: 짧은 축 다리 진입(`step_early`)까지 하나. 봉 사이 시계(`marks`)가 켜져
                있으면 그 진입은 `_mark_steps` 가 실계좌 꼴로 하므로 여기서는 점검만 한다(T1224 ③).

        Note:
            🔴 T1224 ③ 에서 찾은 결함(옛 꼴 그대로 둔다 · 지난 숫자를 다시 내려고): 여기
            `step_early(t)` 는 봉인 급전에 걷는 축(`entry`)이 없어 `_sub_enter` 가 바로 돌아가고,
            있더라도 커서를 `t` 로 옮긴 뒤라 "커서 < 봉 시각" 검사가 거짓이다 — 짧은 축 다리
            진입이 한 번도 안 돈다. 실계좌 꼴은 `marks` 로 걷는다.
        """
        s = board.session
        lock = s.lock_due()
        add = s.open_add_due(t)
        sub = (
            entries
            and interval(Timeframe.H1) < timedelta(minutes=board.minutes)
            and any(
                interval(book.timeframe) < timedelta(minutes=board.minutes) for book in s.playbooks
            )
        )
        if not (lock or add or sub):
            return
        feed = s.feed
        inner = getattr(feed, "_inner", feed)
        saved = cast("datetime", inner._cursor)  # pyright: ignore[reportAttributeAccessIssue, reportUnknownMemberType]
        if t <= saved:
            return
        if self._membership is not None:
            allowed = self._membership(board.symbol, t)
            if s.entry_legs != allowed:
                s.entry_legs = allowed
        self._halt_if_exhausted(board, t)
        self._inject_announcements(board, t)
        self._inject_lock(board, t)
        self._inject_venue(board, t)
        inner._cursor = t  # pyright: ignore[reportAttributeAccessIssue]
        try:
            if lock:
                s.lock_check(t)
            if add:
                s.open_add_check(t)
            if sub:
                s.step_early(t)
        finally:
            inner._cursor = saved  # pyright: ignore[reportAttributeAccessIssue]
        self._after_step(board, t)

    @contextmanager
    def _marked(self, board: ReplayBoard, t: datetime) -> Generator[bool, None, None]:
        """그 판 세션이 시각 `t` 를 실계좌 봉 사이처럼 보게 한다(`MarkFeed`) — 빠져나가면 되돌린다.

        Args:
            board: 판.
            t: 시계 시각(판 커서보다 뒤 · 걷는 축 한 걸음 안).

        Yields:
            보기를 끼웠으면 참. 판 커서가 이미 `t` 이상 · 봉인이 끝난 판이면 거짓(아무것도 안 바꿈).
        """
        s = board.session
        feed = s.feed
        inner = getattr(feed, "_inner", feed)
        saved = cast("datetime", inner._cursor)  # pyright: ignore[reportAttributeAccessIssue, reportUnknownMemberType]
        if t <= saved or getattr(inner, "finished", False):
            yield False
            return
        inner._cursor = t  # pyright: ignore[reportAttributeAccessIssue]
        s.feed = cast("Any", MarkFeed(feed, saved, s.step_frame))
        try:
            yield True
        finally:
            s.feed = feed
            inner._cursor = saved  # pyright: ignore[reportAttributeAccessIssue]

    def _mark_of(
        self, board: ReplayBoard, t: datetime
    ) -> tuple[bool, tuple[Timeframe, ...]] | None:
        """시각 `t` 가 그 판의 봉 사이 시각인가 — 실계좌 러너 `_between_marks` 와 같은 셈.

        Returns:
            (조기 분인가 · 그 시각에 봉이 닫히는 짧은 축들). 봉 사이 시각이 아니면 None.
        """
        s = board.session
        frames = tuple(s.feed.timeframes)
        now = t.timestamp()
        mark, early, due = between_marks(s.playbooks, s.step_frame, frames, now - 1)
        if mark != now:
            return None
        return early, due

    def _resident(self, t: datetime, due: Sequence[ReplayBoard]) -> None:
        """거래소에 걸어 둔 주문을 방금 닫힌 15 분 봉으로 본다 (T1224 ③).

        강제청산 · 닿음 손절 · 목표 지정가뿐이다(`Session.settle_resident`). 이 시각에 걷는 판은
        `step()` 의 `_settle` 이 같은 봉을 보므로 뺀다. 가격 축이 없는 판(걷는 축 봉으로 체결을 보는
        판)은 아무것도 안 한다.
        """
        stepping = {id(b) for b in due}
        for board in self.boards:
            s = board.session
            if id(board) in stepping or s.price_frame is None or not s.positions:
                continue
            with self._marked(board, t) as ok:
                closed = s.settle_resident() if ok else ()
            if closed:
                self.mark_stats["resident"] = self.mark_stats.get("resident", 0) + len(closed)
                self._after_step(board, t)

    def _mark_steps(self, t: datetime, due: Sequence[ReplayBoard]) -> None:
        """봉 사이 시각의 판들 — 실계좌 `_keep_early_clock` 처럼 그 판의 진입만 본다 (T1224 ③).

        조기 분(`early_entry.minute`)이거나 짧은 축 봉이 닫힌 시각이면 `step_early(sub_at)` 를
        부른다(`sub_at` = 짧은 축 봉이 닫혔으면 그 시각 · 아니면 None). 판 차례는 씨앗으로 섞고
        같은 봉 차례(`_rank_due` · 조기 분만)를 얹는다 — 실계좌는 도착 차례 + 조기 줄이다.
        """
        stepping = {id(b) for b in due}
        found: dict[int, tuple[bool, tuple[Timeframe, ...]]] = {}
        order: list[ReplayBoard] = []
        for board in self.boards:
            if id(board) in stepping:
                continue
            mark = self._mark_of(board, t)
            if mark is None:
                continue
            found[id(board)] = mark
            order.append(board)
        if not order:
            return
        self._rnd.shuffle(order)
        order = self._rank_due(order, t)
        for board in order:
            _early, frames = found[id(board)]
            sub_at = t if frames else None
            s = board.session
            if self._membership is not None:
                allowed = self._membership(board.symbol, t)
                if s.entry_legs != allowed:
                    s.entry_legs = allowed
            self._halt_if_exhausted(board, t)
            self._inject_announcements(board, t)
            self._inject_lock(board, t)
            self._inject_venue(board, t)
            with self._marked(board, t) as ok:
                shot = s.step_early(sub_at) if ok else None
            if shot is None:
                continue
            key = "early" if sub_at is None else "sub"
            self.mark_stats[key] = self.mark_stats.get(key, 0) + 1
            if shot.opened is not None:
                self.mark_stats["opened"] = self.mark_stats.get("opened", 0) + 1
            self._after_step(board, t)

    def open_value(self) -> Decimal:
        """지금 열린 매매 전부의 평가 손익 — 코인 판(마지막 닫힌 봉 종가) + 엔진 다리 몫 (T971).

        Returns:
            USDT 합(비용 · 펀딩 전). 보유가 없으면 0.
        """
        total = Decimal(0)
        for board in self.boards:
            held = board.session.positions
            if not held:
                continue
            bars = board.session.feed.judged(board.session.step_frame)
            if not bars:
                continue
            mark = Decimal(str(bars[-1].close))
            total += sum((marked_pnl(record, mark) for record in held), Decimal(0))
        for leg in self.engines:
            total += leg.unrealized()
        return total

    def _halt_if_exhausted(self, board: ReplayBoard, t: datetime) -> None:
        """러너와 같다 — 판 원장이 몫을 다 잃었으면(`halted_at`) 새 진입을 끈다.

        실계좌 `_walk_once` 의 `live_margin_exhausted` 와 같은 규칙이다
        (보유 관리는 계속 · 자동 재개 없음). T312(2026-09-26) 뒤로 펀드 멤버 원장은
        몫으로 `halted_at` 을 세우지 않으므로 여기서 걸리는 것은 단독 판뿐이다.
        """
        s = board.session
        if s.auto and s.ledger.halted_at:
            s.auto = False
            self._note(t, board, "margin_exhausted", str(s.ledger.halted_at), "")

    def _inject_ref(self, t: datetime) -> None:
        """4H 경계마다 기준 봉(마감된 것만)으로 국면값을 넣는다.

        실계좌 `_inject_ref_regime` 과 같은 식(`reference_regime`)이다.
        """
        k = bisect_right(self._ref_ends, t)
        closed = self._ref[:k]
        # 같은 필요(`RefNeeds` · 값 동등)는 한 번만 계산한다 — 판이 많은 동적 재현(T786)에서
        # 같은 식을 판마다 되풀이하던 몫. 결과는 같다(순수 함수 · 같은 입력).
        memo: dict[RefNeeds, Any] = {}
        for board in self.boards:
            needs = board.needs
            if needs is None or needs.empty:
                continue
            s = board.session
            try:
                if needs not in memo:
                    try:
                        memo[needs] = reference_regime(closed, needs)
                    except ValueError as exc:
                        memo[needs] = exc
                got = memo[needs]
                if isinstance(got, ValueError):
                    raise got
            except ValueError:
                clear_ref_regime(s)  # T968 — 실계좌 러너와 같은 한 길(ref_inputs)
                continue
            apply_ref_regime(s, needs, got)

    def _inject_market(self, t: datetime) -> None:
        """4H 경계마다 시장 전체 값(전날 종가까지)을 넣는다 — `entry_washed` 를 선언한 판만.

        실계좌 `_inject_market_values` 와 같은 날 셈이다: 값의 날 = `t` 기준 마지막으로 닫힌 UTC 날.
        """
        day = market_day_of(t)
        ranked_memo: dict[tuple[str, date], Decimal | None] = {}
        for board in self.boards:
            s = board.session
            release = brake_release_of(s.playbooks)
            if release is not None:
                # T985 — 브레이크 풀기가 보는 시장 폭(실계좌 러너와 같은 날 셈 · 모르면 안 푼다).
                freed = None if self._market_values is None else self._market_values(day, release)
                s.brake_release_breadth = None if freed is None else freed[0]
            ranked = ranked_breadth_of(s.playbooks)
            if ranked is not None:
                # T1045 — 실계좌 러너 `_inject_ranked_breadth` 와 같은 날들 · 같은 꼴
                #   (못 구한 날은 칸 없음 = 모름 → 그 다리 새 진입 보류).
                rows: dict[date, Decimal | None] = {}
                for d in ranked_days(t):
                    key = (ranked.table_market, d)
                    if key not in ranked_memo:
                        got = (
                            None if self._market_values is None else self._market_values(d, ranked)
                        )
                        ranked_memo[key] = None if got is None else got[0]
                    if ranked_memo[key] is not None:
                        rows[d] = ranked_memo[key]
                s.ranked_breadth = rows
            rule = washed_rule_of(s.playbooks)
            if rule is None:
                continue
            got = None if self._market_values is None else self._market_values(day, rule)
            s.market_breadth, s.market_lag_ret = (None, None) if got is None else got

    def _inject_announcements(self, board: ReplayBoard, t: datetime) -> None:
        """그 판에 공지 사건(본 시각 ≤ `t`)을 넣는다 — 실계좌 러너 `_inject_announcements` 와 같다.

        사건 다리가 없는 판은 손대지 않는다. 사건 표를 안 받았으면(`announcements` None) None =
        모름 — 그 다리 진입 0(시작 점검이 먼저 막는다 · `allow_unknown_inputs` 일 때만 여기 온다).
        """
        if not announcement_kinds_of(board.session.playbooks):
            return
        got = self._announced.get(board.symbol)
        if self._announcements is None:
            board.session.announcements = None
            return
        if got is None:
            board.session.announcements = ()
            return
        stamps, rows = got
        board.session.announcements = tuple(rows[: bisect_right(stamps, t)])

    def _inject_venue(self, board: ReplayBoard, t: datetime) -> None:
        """그 판에 다른 거래소 15 분봉 열(`t` 까지 닫힌 봉 · 끝 `venue_bars` 개)을 넣는다 (T973).

        실계좌 러너 `_inject_venue` → `VenueCache.get(symbol, venue_bars, now)` 와 같은 꼴이다:
        마지막으로 닫힌 봉 = 시작 시각 ≤ `t` - 15 분. 열을 안 받았으면(`venue` None · 기본) 손대지
        않는다 — 예전 재현과
        같다. 받았는데 그 판 열이 없으면 None = 모름(그 다리 새 진입 0 · 실계좌의 못 받음과 같다).
        """
        if self._venue is None:
            return
        want = venue_bars_of(board.session.playbooks)
        if not want:
            return
        full = self._venue.get(board.symbol)
        board.session.venue_series = None if full is None else venue_window(full, t, want)

    def _inject_funding(self, t: datetime) -> None:
        """가장 최근 정산 요율을 `recent_funding` 으로 — 러너가 거래소 요율을 넣는 자리."""
        for board in self.boards:
            if not board.funding:
                continue
            # T1060 성능 — 정산 시각 열을 정시마다 판마다 새로 짓지 않는다(프로파일 1%) · 같은 열 ·
            #   같은 bisect 라 값이 같다(열이 바뀌면 길이로 알아보고 다시 짓는다).
            times = self._funding_times.get(id(board))
            if times is None or len(times) != len(board.funding):
                times = [at for at, _ in board.funding]
                self._funding_times[id(board)] = times
            k = bisect_right(times, t) - 1
            if k >= 0:
                board.session.recent_funding = board.funding[k][1]

    def spare(self) -> Decimal:
        """거래소 가용 — 펀드 잔고 - 열린 포지션(원 · 추가)의 격리 증거금 합."""
        held = Decimal(0)
        for board in self.boards:
            led = board.session.ledger
            for rec in led.records:
                if rec.outcome is not Outcome.OPEN:
                    continue
                # T1060 — 잠그기로 판 계약의 증거금은 풀렸다(실계좌 격리 포지션과 같다).
                sold = rec.locked_contracts
                held += isolated_margin(
                    board.contracts.get(rec.trade_id, 0) - sold,
                    rec.entry,
                    board.spec.multiplier,
                    led.leverage,
                )
                if rec.add_contracts > 0 and rec.add_fill is not None:
                    held += isolated_margin(
                        rec.add_contracts, rec.add_fill, board.spec.multiplier, led.leverage
                    )
        for leg in self.engines:
            held += leg.held_margin()
        return self.coordinator.engine.balance - held

    def wait(self, coro: Any) -> Any:
        """엔진 코루틴을 되감기 루프에서 끝까지 돈다(엔진 다리가 있을 때만 루프가 있다)."""
        if self._loop is None:
            raise RuntimeError("엔진 다리가 없는 되감기에는 루프가 없다")
        return self._loop.run_until_complete(coro)

    def _advance_engines(self, t: datetime) -> None:
        """정시 — 엔진마다 끝난 1H 봉을 모의 거래소에 흘리고, 처리 시각이 지난 거래일을 마감한다."""
        for leg in self.engines:
            for kind, detail in self.wait(leg.advance(t)):
                self.result.events.append(ReplayEvent(t, leg.symbol, kind, "", detail))

    def _ask_yield(self, board: ReplayBoard, rec: Any, t: datetime) -> None:
        """러너 `_ask_yield`(T533)와 같다.

        가용이 max(예산, 이 진입 증거금) 보다 작으면 엔진 다리에 비켜 달라고 묻고, 엔진은 늦게 든
        몫부터 닫는다. 엔진이 없으면 아무것도 안 한다.
        """
        if not self.engines:
            return
        led = board.session.ledger
        budget = led.sizing_base
        lev = led.leverage
        want = max(budget, budget * rec.leverage / lev) if lev > 0 else budget
        spare = self.spare()
        if spare >= want:
            return
        freed = Decimal(0)
        for leg in self.engines:
            freed += self.wait(leg.engine.yield_margin(want))
        self._note(
            t, board, "yield", rec.trade_id, f"want {want:.2f} spare {spare:.2f} freed {freed:.2f}"
        )

    def _note(self, t: datetime, board: ReplayBoard, kind: str, tid: str, detail: str) -> None:
        self.result.events.append(ReplayEvent(t, board.symbol, kind, tid, detail))

    def _after_step(self, board: ReplayBoard, t: datetime) -> None:
        """러너가 걸음 뒤에 하는 크기 일 — 진입 계약 · 못 사면 거둠 · 불타기 · 청산 손익 맞춤."""
        led = board.session.ledger
        mult = board.spec.multiplier
        closed_any = False
        for tid in [r.trade_id for r in led.records]:
            rec = led.find(tid)
            if rec is None or rec.outcome is Outcome.CANCELLED:
                continue
            if tid not in board.seen and rec.outcome is not Outcome.PENDING:
                board.seen.add(tid)
                self._ask_yield(board, rec, t)
                n = entry_contracts(
                    rec,
                    budget=led.sizing_base,
                    spare=self.spare(),
                    spec=board.spec,
                    ledger_leverage=led.leverage,
                )
                if n == 0:
                    led.replace(
                        rec.closed(at=rec.placed_at, price=rec.entry, outcome=Outcome.CANCELLED)
                    )
                    if rec.outcome is Outcome.OPEN:
                        # 실계좌 `_skip_unfillable` 과 같다 — 몫 모드면 그 몫만 놓는다.
                        #   통째로 놓으면 몫이 여럿일 때 T320 오류로 멈췄다(2026-10-03).
                        if any(
                            getattr(b, "share_same_side", False) for b in board.session.playbooks
                        ):
                            board.session.release(leg=rec.playbook)
                        else:
                            board.session.release()
                    self._note(t, board, "unfillable", tid, f"budget {led.sizing_base:.2f}")
                    continue
                board.contracts[tid] = n
                led.replace(
                    dc_replace(
                        rec, filled_leverage=filled_exposure(n, rec.entry, mult, led.sizing_base)
                    )
                )
                self._note(t, board, "entry", tid, f"{n}")
                rec = led.find(tid)
                assert rec is not None
            if (
                rec.outcome is Outcome.OPEN
                and rec.add_exposure > 0
                and rec.add_contracts == 0
                and rec.add_held is None
                and not rec.add_sent
            ):
                n_add, why = add_contracts(
                    rec,
                    sizing_base=led.sizing_base,
                    spare=self.spare(),
                    spec=board.spec,
                    ledger_leverage=led.leverage,
                )
                if why == "margin" and self.engines:
                    # 실계좌 `_yield_for_add` 와 같다 — 버리기 전에 엔진 다리에 먼저 묻는다.
                    want = add_wanted_spare(
                        rec,
                        sizing_base=led.sizing_base,
                        spec=board.spec,
                        ledger_leverage=led.leverage,
                    )
                    spare = self.spare()
                    freed = Decimal(0)
                    for leg in self.engines:
                        freed += self.wait(leg.engine.yield_margin(want))
                    self._note(
                        t,
                        board,
                        "yield",
                        tid,
                        f"add want {want:.2f} spare {spare:.2f} freed {freed:.2f}",
                    )
                    n_add, why = add_contracts(
                        rec,
                        sizing_base=led.sizing_base,
                        spare=self.spare(),
                        spec=board.spec,
                        ledger_leverage=led.leverage,
                    )
                if why is None:
                    led.replace(with_add(rec, n_add, led.sizing_base, mult))
                    self._note(t, board, "add", tid, f"{n_add}")
                else:
                    led.replace(dropped_add(rec, why))
                    self._note(t, board, "add_dropped", tid, why)
                rec = led.find(tid)
                assert rec is not None
            if rec.outcome is Outcome.OPEN and any(
                part.contracts <= 0 and part.skipped is None for part in rec.locks
            ):
                # T1060 — 실계좌 `_apply_lock` 과 같다: 줄 차례대로 남은 처음 계약 x 선언 몫(내림)을
                #   판다 · 1 계약이 안 되면 건너뛴 줄로(몫 0) · 판 뒤 몫 = 판 계약 ÷ 처음 계약.
                #   체결가 = 점검 시각 종가(`price`).
                base = board.contracts.get(tid, 0)
                parts = list(rec.locks)
                sold = 0
                for k, part in enumerate(parts):
                    if part.contracts > 0:
                        sold += part.contracts
                        continue
                    if part.skipped is not None:
                        continue
                    n_lock = int(
                        (Decimal(base - sold) * part.share).to_integral_value(rounding=ROUND_FLOOR)
                    )
                    if n_lock > 0 and base > 0:
                        parts[k] = dc_replace(
                            part,
                            sent=True,
                            contracts=n_lock,
                            fill=part.price,
                            frac=Decimal(n_lock) / Decimal(base),
                        )
                        sold += n_lock
                        self._note(t, board, "lock", tid, f"{part.rule} {n_lock} @ {part.price}")
                    else:
                        parts[k] = dc_replace(part, frac=Decimal(0), skipped="small")
                        board.session.funnel[f"lock:{part.rule}:small"] = (
                            board.session.funnel.get(f"lock:{part.rule}:small", 0) + 1
                        )
                        self._note(t, board, "lock_undone", tid, f"{part.rule} 남은 {base - sold}")
                led.replace(dc_replace(rec, locks=tuple(parts)))
                rec = led.find(tid)
                assert rec is not None
            if (
                rec.closed_at is not None
                and rec.exit_price is not None
                and tid not in board.settled
            ):
                board.settled.add(tid)
                adj = wallet_adjust(rec, board.contracts.get(tid, 0), mult, led.leverage)
                led.replace(
                    booked_add(dc_replace(rec, realized_adjust=rec.realized_adjust + adj), mult)
                )
                self._note(t, board, "close", tid, f"{adj:.4f}")
                closed_any = True
        if closed_any:
            self.coordinator.tick()


def venue_window(full: VenueSeries, t: datetime, count: int) -> VenueSeries:
    """시각 `t` 에 마지막으로 닫힌 봉(시작 ≤ `t` - 봉 길이)까지의 끝 `count` 봉 (T973 재현).

    `full.until(t_ms - frame_ms).tail(count)` 와 같은 열이다 — 뒤에서 한 칸씩 걷지 않고 bisect 로
    자른다(긴 재현에서 판마다 15 분마다 부른다).
    """
    edge = int(t.timestamp() * 1000) - full.frame_ms
    end = bisect_right(full.ts, edge)
    start = max(0, end - count)
    return VenueSeries(
        symbol=full.symbol,
        frame_ms=full.frame_ms,
        ts=full.ts[start:end],
        open=full.open[start:end],
        high=full.high[start:end],
        low=full.low[start:end],
        close=full.close[start:end],
        volume=full.volume[start:end],
        taker_buy=full.taker_buy[start:end],
    )


def utc_hour(moment: datetime) -> datetime:
    """UTC 정시로 내린다 — 시계 시작 시각을 정할 때."""
    return moment.astimezone(UTC).replace(minute=0, second=0, microsecond=0)
