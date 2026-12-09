"""라이브 러너 — 웹소켓 봉을 세션에 먹이고 주문을 낸다 (T13 조립).

## 이 파일이 하는 일은 **조립뿐**이다

판단은 세션이, 주문은 어댑터가, 봉 관리는 급전이 한다. 여기에 계산이 생기면
`orchestration/` 입주 조건을 어긴 것이고 해당 도메인으로 내려보내야 한다.

    웹소켓 (GateCandleStream)
       ↓  LiveCandle(candle, closed)
    LiveFeed.push          미마감은 pending 에만
       ↓  True (마감 봉 도착)
    Session.step()         판단 — 과거와 **같은 코드**
       ↓  Snapshot
    주문 어댑터             OrderGateway 가 준 것만

## 🔴 주문 어댑터를 직접 만들지 않는다

`OrderGateway` 가 준 것을 받는다 (절대 규칙 #0). 러너가 만들면 게이트를 우회하는
경로가 생기고, 그게 열리면 이중 게이트가 뜻을 잃는다.

## 🔴 봉 구멍을 메운다

웹소켓이 끊기면 그 사이 봉이 안 온다. `LiveFeed.gaps` 가 0 이 아니면 REST 로 받아
`backfill` 한다 — 빈 봉은 "거래가 없었다" 와 구별되지 않고, 그 상태로 판정하면 지표가
조용히 틀린다.
"""

import asyncio
import contextlib
import functools
import json
import os
import time
import uuid
import zlib
from collections import deque
from collections.abc import Awaitable, Callable, Generator, Iterable, Mapping, Sequence
from contextvars import ContextVar
from dataclasses import dataclass
from dataclasses import replace as dc_replace
from datetime import UTC, date, datetime, timedelta
from decimal import ROUND_CEILING, ROUND_FLOOR, Decimal
from itertools import pairwise
from types import SimpleNamespace
from typing import Any, Protocol, cast, runtime_checkable

import structlog

from updown.analysis.detectors.registry import SetupRegistry
from updown.analysis.detectors.rules import load_rules
from updown.analysis.indicators.market_lock import floor_hours, funding_ranks, normalized_rows
from updown.analysis.indicators.reference import RefNeeds, btc_vol_pct_series, reference_regime
from updown.analysis.indicators.reference import btc_daily_vol as btc_daily_vol
from updown.analysis.indicators.reference import needs_of as ref_needs_of
from updown.analysis.playbook.types import (
    BreadthDays,
    CoinFundingLock,
    CoinLock,
    CoinRsiLock,
    FundingRankRule,
    MarketLock,
    OpenBarAdd,
    RefVolPct,
    SameBarRank,
)
from updown.common.costs import DEFAULT_CONFIG_PATH, load_cost_table
from updown.common.db.models.enums import LogLevel
from updown.common.domain.announcement import Announcement
from updown.common.domain.candle import Candle
from updown.common.domain.capabilities import capabilities_of
from updown.common.domain.instrument import Instrument, Market, Timeframe
from updown.common.domain.market import Balance, Quote
from updown.common.domain.order import OrderKind, OrderResult, OrderStatus
from updown.common.domain.releases import (
    DEFAULT_CONFIG_PATH as RELEASES_PATH,
)
from updown.common.domain.releases import (
    ReleaseConfigError,
    ReleaseSchedule,
    load_release_schedule,
)
from updown.common.domain.session import DEFAULT_CONFIG_PATH as SESSIONS_PATH
from updown.common.domain.session import (
    MarketCalendar,
    SessionConfigError,
    Tradability,
    load_calendar,
)
from updown.common.logging.setup import get_logger
from updown.decision.rank_order import lookback_return
from updown.decision.risk.merged_liquidation import MergedLeg, check_merged_liquidation
from updown.decision.risk.policy import funding_shortfall
from updown.decision.risk.policy import load_settings as load_risk_settings
from updown.decision.sizing import MAINTENANCE_MARGIN, capped_stop
from updown.marketdata.adapter import BrokerAdapter, QuoteAdapter, RequestCounting
from updown.marketdata.ingest.timeframes import interval_seconds
from updown.marketdata.provider import universe_source, venue_flow_source
from updown.marketdata.shared_read import shared as shared_read
from updown.marketdata.stream import CandleStream
from updown.orchestration import leg_engines
from updown.orchestration.leftovers import held_size, sweep
from updown.orchestration.liquidity import probe_book
from updown.orchestration.playbook_run import TF_LADDER
from updown.orchestration.reconcile import UNKNOWN, covered
from updown.orchestration.walkforward import pending as pending_mod
from updown.orchestration.walkforward import rank_turn
from updown.orchestration.walkforward.funding import attribute_funding
from updown.orchestration.walkforward.ledger import (
    Actor,
    Direction,
    Funding,
    HalfBy,
    Ledger,
    LockPart,
    Outcome,
    TradeRecord,
    contract_adjust_of,
    new_trade_id,
    plan_fault,
    stop_outcome,
)
from updown.orchestration.walkforward.live_feed import LiveFeed
from updown.orchestration.walkforward.live_filler import LiveFiller, Want
from updown.orchestration.walkforward.order_mapping import (
    MAX_SIZE_MULT,
    RUN_CHARS,
    SENTINEL_RR,
    TRADE_CHARS,
    add_key,
    add_order,
    can_size,
    close_limit_order,
    close_order,
    contracts_for,
    entry_order,
    fit_to_margin,
    gate_text,
    has_real_target,
    limit_entry_order,
    lock_kind,
    lock_order,
    order_key,
    resize_order,
    rounding_drift_pct,
    run_tag,
    same_share,
    share_target_order,
    take_profit_orders,
)
from updown.orchestration.walkforward.ref_inputs import (
    announcement_kinds_of,
    apply_ref_regime,
    brake_release_of,
    clear_ref_regime,
    market_day_of,
    ranked_breadth_of,
    ranked_days,
    ref_fetch_bars,
    ref_warm_extra,
    washed_rule_of,
)
from updown.orchestration.walkforward.session import (
    STEP_FRAME,
    Session,
    between_marks,
    sub_frames,
    walkable_sub_frames,
)
from updown.orchestration.walkforward.store import RunStore
from updown.orchestration.walkforward.venue_inputs import (
    VenueCache,
    venue_bars_of,
    venue_symbol,
)

_logger = get_logger("walkforward.live_runner")


@functools.cache
def _warm_registry() -> SetupRegistry:
    """판 시작 가상 보유(T811)가 탐지기를 꺼낼 레지스트리 — 프로세스에서 한 번만 만든다.

    판 57 개가 한꺼번에 열릴 때 판마다 룰 YAML · entry point 를 다시 읽으면 시작 부하가 겹친다
    (T759 — 판마다 선언 파싱이 루프를 43 ~ 50 초 막았다). 룰은 배포 사이에 안 바뀐다.
    """
    return SetupRegistry.from_plugins(load_rules())


def warm_stop_cap(ratio: Decimal | None, leverage: Decimal) -> Decimal | None:
    """가상 보유 걷기(T811)의 손절 거리 상한 — 세션이 진입 손절을 당기는 그 값 (T1283).

    Args:
        ratio: 세션의 β(`stop_cap_ratio` · `config/risk.yml` `stop_liquidation_cap_ratio`).
            None 이면 세션도 안 당긴다.
        leverage: 판 배율(세션 원장 `ledger.leverage` — `_cap_to_liquidation` 이 쓰는 값).

    Returns:
        진입가 대비 비율(6 배 판 0.064666… · 4 배 판 0.098). β 가 없으면 None(걷기는 룰 값 그대로).

    Raises:
        ValueError: 그 배율에 청산 여유가 없을 때(`capped_stop` 과 같다 — 그런 판은 세션이 먼저
            멈춘다).

    Note:
        세션과 **같은 함수**(`capped_stop`)로 셈한다 — 가장 먼 롱 손절(0)을 넣으면 상한 선이
        그대로 나오고, 그 선은 진입가에 비례하므로 거리 비율은 진입가와 상관없다. 탐지기는 결정
        층을 부를 수 없어(import-linter) 이 비율을 값으로 받는다. 룰 값보다 넓으면 탐지기가 룰
        값을 쓴다(당기기만).
    """
    if ratio is None:
        return None
    one = Decimal(1)
    floor = capped_stop(entry=one, stop=Decimal(0), leverage=leverage, ratio=ratio, short=False)
    return one - floor


WARM_BARS = 5
"""이미 데워진 축을 새로고침할 때 받는 봉 수.

🔴 **한 번에 하나씩만 닫힌다.** TTL 이 봉 간격의 1/10 이므로 새로 닫힌 봉은 많아야
하나인데 400 개를 받고 있었다 — 5 는 재연결·시계 오차에 여유를 둔 값이다.

⚠️ 처음이거나 오래 끊겼으면 **400 으로 되돌아간다** (`wide`). 좁은 창만 고집하면
그 사이 구멍이 영영 안 메워진다.
"""

ENTRY_LOCK_WAIT_S = 30.0
"""계좌 진입 줄에서 기다리는 최대 초 — 넘으면 줄 없이 보낸다(앞 판이 멈춰도 굶기지 않는다)."""

_ENTRY_LOCKS: dict[tuple[str, int], asyncio.Lock] = {}


def _entry_lock(account: str) -> asyncio.Lock:
    """그 계좌(거래소)의 진입 줄 — 이벤트 루프마다 하나(루프가 다르면 자물쇠를 나눠 쓸 수 없다)."""
    key = (account, id(asyncio.get_running_loop()))
    lock = _ENTRY_LOCKS.get(key)
    if lock is None:
        lock = _ENTRY_LOCKS[key] = asyncio.Lock()
    return lock


async def serialized_entry(
    account: str,
    send: Callable[[], Awaitable[None]],
    *,
    wait_s: float = ENTRY_LOCK_WAIT_S,
    on_timeout: Callable[[], None] | None = None,
) -> None:
    """진입 주문 하나를 **계좌마다 한 줄로** 보낸다 (2026-11-23 XRP 사고).

    Args:
        account: 줄을 나눠 쓰는 계좌 이름(거래소).
        send: 가용 증거금 읽기 → 양보 → 맞춤 → 주문까지 하는 함수.
        wait_s: 줄에서 기다리는 최대 초.
        on_timeout: 그 안에 차례가 안 오면 부른다(흔적용) — 그 뒤 줄 없이 보낸다.

    Note:
        🔴 **왜**: 판마다 "가용 증거금 읽기 → 맞춤 → 주문" 을 따로 한다. 같은 봉 마감에 여러 종목이
        신호를 내면 판들이 **같은 가용**을 읽고 다 온전한 크기로 내서, 늦게 도착한 주문을 거래소가
        `INSUFFICIENT_AVAILABLE` 로 거절한다(여섯 종목 동시 돌파 · 마지막 XRP 가 거절돼 30 분 뒤
        2.9% 비싸게 다시 들었다). 한 줄로 세우면 뒤 판은 앞 판이 쓴 뒤의 가용을 읽어
        **줄여서 들거나 엔진 다리에 양보를 묻는다** — 펀드 재현(`fund_replay.harness`)의 순서 모형과
        같아진다. 크기 · 문 · 주문 내용은 그대로다(순서만).

        기다리다 못 얻으면 줄 없이 보낸다 — 앞 판의 주문이 응답 없이 멈춰도 다른 판의 진입을
        막지 않는다(그때는 예전처럼 거래소가 거절할 수 있고 그 흔적은 `placed` 에 남는다).
    """
    lock = _entry_lock(account)
    try:
        await asyncio.wait_for(lock.acquire(), wait_s)
    except TimeoutError:
        if on_timeout is not None:
            on_timeout()
        await send()
        return
    try:
        await send()
    finally:
        lock.release()


MARGIN_HEADROOM = Decimal("0.99")
"""라이브 주문 크기에 두는 여유 (1%).

🔴 **거래소가 요구하는 증거금은 우리 계산보다 크다** (2026-08-18 실측): 234계약에 우리는
499.70 을 셌는데 Gate 는 502.19 를 요구해 `400 INSUFFICIENT_AVAILABLE` 이 났다. 차이는
표시가(mark)와 체결가의 차 + 수수료다.

⚠️ 증거금을 잔액에 딱 맞춰 넣으면 **항상 거부되고**, 그 실패는 화면에서 "주문 0건" 으로만
보여 신호가 없는 것과 구별되지 않는다 (절대 규칙 #8).

⛔ 백테스트에는 적용하지 않는다 — 같은 입력에 같은 출력이어야 한다 (절대 규칙 #5).
   여기(라이브 경로)에만 둔다.
"""

STOP_GUARD_LIMIT = 3
"""손절을 **연속 몇 번** 못 걸면 포지션을 던지는가 (사용자 요구 2026-08-18).

> *"익절 ㅡ 손절 주문에 실패하면 (...) 최악의 경우 시장가로 던질 수 있게라도"*

🔴 **손절 없는 레버리지 포지션이 계좌를 지우는 유일한 것이다.** 익절이 없으면 이익을
놓칠 뿐이지만, 손절이 없으면 **손실에 바닥이 없다.** 그래서 둘을 다르게 다룬다:

    익절 실패  →  다음 걸음에 다시 건다 (포지션은 손절이 지킨다)
    손절 실패  →  다시 건다. 연속 3번 못 걸면 **시장가로 청산한다**

⚠️ 3 인 이유: 1 이면 일시적인 네트워크 오류에 멀쩡한 포지션을 던진다. 판정이 15분마다
   도므로 3번은 **45분**이고, 그 사이 한 번이라도 성공하면 계수가 0 으로 돌아간다.

⛔ 던지는 것은 **되돌릴 수 없다.** 그래도 손절 없이 45분을 더 버티는 것보다 낫다 —
   이 판단은 리스크를 줄이는 방향이므로 절대 규칙 #3 과 #8-1 에 부합한다.
"""

FRESH_TICK = 1.0
REFRESH_BACKOFF_MAX_S = 60.0


def refresh_backoff_s(failures: int) -> float:
    """연속 실패 n 회 뒤 그 축을 쉬는 시간 — 2^n 초, 최대 60초 (T268 #5).

    Args:
        failures: 연속 실패 횟수(1 부터).

    Returns:
        초. 0 이하면 0.
    """
    if failures <= 0:
        return 0.0
    return min(REFRESH_BACKOFF_MAX_S, float(2 ** min(failures, 16)))


"""급전 갱신 루프가 도는 간격(초).

⚠️ 이것이 **조회 주기가 아니다.** 축마다 자기 TTL(`refresh`)이 있어서, 1초마다 훑어도
실제 조회는 그 축의 간격에 맞춰 나간다 — 1d 봉을 초 단위로 묻지 않는다.
"""

WATCH_TTL = 90.0
STEP_WINDOW = 200
"""걸음 소요 표본 창 — 최근 200걸음(15m 판이면 이틀치)."""
BLOCKED_EVENT = "session_candidate_blocked"
"""막힌 후보 한 건을 `event_logs` 에 남길 때의 이벤트 이름 (T562 · `make live-check` 가 읽는다)."""
CLOSE_BASIS_EVENT = "live_close_basis"
"""봉 마감을 기다리지 않고 원장을 닫은(또는 시장가로 던진) **까닭 한 건**의 이벤트 이름 (T832).

거래소가 먼저 닫아 대조가 따라 닫은 것 · 목표에 닿아 시장가로 뺀 것 · 손절을 지나 던진 것. 그 판단에
쓴 사실(거래소 0 을 처음 본 때 · 기다린 시간 · 청산가를 어디서 읽었나)은 앱 로그에만 있었고,
앱 로그는 배포 때 컨테이너와 함께 사라진다."""
STEP_SLOW_MS = 250.0
"""이보다 느린 걸음은 `live_step_slow` 로 남긴다.

백테스트 실측(0% 100ms → 80% 282ms · 최대 1.4초)의 가운데다.
"""
MS_PER_S = 1000.0
"""보기용 축을 **마지막으로 본 뒤** 이만큼은 계속 데운다 (초).

⚠️ 너무 짧으면 화면을 보는 중에 축이 식어 봉이 늙는다. 너무 길면 탭을 닫아도
한참 동안 계속 당긴다. 화면 폴링이 1.5초이므로 90초면 **60번 놓쳐야** 식는다.
"""

PREVIEW_WINDOW_FLOOR_S = 600
PREVIEW_WINDOW_CAP_S = 1800
"""마감 전 예비 신호를 재는 창(초) — 축 간격의 1/4 을 [10분, 30분] 으로 자른다 (T331).

1H 판은 매시 45분 뒤 · 4H · 1D 판은 마감 30분 전부터만 형성 중 봉을 묻고 탐지기를 돌린다.
그 전에는 봉이 어차피 크게 바뀌므로 "지금 값으로 닫히면" 이 뜻이 없고, 40판 x 2분 훑기가
평시 CPU 의 약 10%p 를 먹어 크레딧을 바닥냈다(2026-09-30 20:17 리더 락 상실).
"""

PRICE_CATCHUP_TRIES = 6
PRICE_CATCHUP_WAIT_S = 0.5
"""판정 걸음에서 가격 축(5m)이 판정 축 마감보다 뒤처졌을 때 TTL 을 무시하고
다시 받는 횟수 · 사이 간격(초) (T372).

최대 약 2.5초 기다린다 — 거래소가 방금 닫힌 봉을 내기까지의 틈이다. 판정을 미루면 다음 걸음이
판정 축 한 칸 뒤(1H 판이면 1시간 뒤)라 진입이 그만큼 늦는다 — 그래서 미루지 않고 잠깐 기다린다.
"""

ENTRY_FILL_SANITY_PCT = Decimal(3)
"""시장가 진입 평단이 원장 진입가와 이만큼(%) 넘게 다르면 원장 진입가를 고치지 않는다 (T372).

슬리피지는 보통 0.3% 안이다 — 그보다 훨씬 크면 응답 해석이 틀렸을 수 있어
지어내지 않고 경고만 남긴다(규칙 #8).
"""


def closed_rows(rows: Sequence[Candle], frame: Timeframe, now: datetime) -> list[Candle]:
    """REST 로 받은 봉 중 **조회 시각까지 닫힌 것만** (순수 · T372 · 2026-10-04).

    Args:
        rows: 거래소가 준 봉(시각 오름차순 · 마지막이 진행 중일 수도 아닐 수도 있다).
        frame: 그 봉의 시간축.
        now: 조회를 보낸 시각(UTC) — 그 전에 닫힌 봉만 확정값이다.

    Returns:
        `봉 시작 + 간격 <= now` 인 봉.

    Note:
        🔴 예전 `rows[:-1]` 은 "마지막 = 진행 중" 이라 가정했다. 마감 직후 거래소가 새 봉을 아직
        안 열었으면 마지막이 **방금 닫힌 봉**이라 그것을 버렸고, 1H 마감 걸음의 진입가 · 시각이
        5분 낡은 봉으로 적혔다. 웹소켓(`ws.py`)과 `forming()` 이 이미 쓰는 같은 기준으로 맞춘다.
    """
    span = timedelta(seconds=interval_seconds(frame))
    return [row for row in rows if row.ts + span <= now]


def near_close(seconds: int, now_epoch: float) -> bool:
    """이 축의 다음 마감이 예비 신호 창 안에 있나 (순수 · T331).

    Args:
        seconds: 축 간격(초). Gate 봉은 에포크 배수에 정렬된다(4H = 00 · 04 · 08 … UTC).
        now_epoch: 지금(에포크 초).

    Returns:
        마감까지 남은 시간이 창 이하면 True. 창의 두 배보다 짧은 축(15m 이하)은 늘 True —
        5분 훑기 사이에 창을 통째로 건너뛸 수 있어서다.
    """
    if seconds <= 2 * PREVIEW_WINDOW_FLOOR_S:
        return True
    window = max(PREVIEW_WINDOW_FLOOR_S, min(seconds // 4, PREVIEW_WINDOW_CAP_S))
    left = seconds - (now_epoch % seconds)
    return left <= window


FORMING_TTL = 0.7
"""진행 중 봉을 거래소에 다시 묻기까지의 최소 간격(초).

🔴 **화면이 얼마나 자주 부르든 조회는 이 간격을 넘지 않는다.** 꼬리가 흔들리는 것을
보려면 초 단위로 봐야 하는데, 그 요청이 그대로 거래소로 나가면 레이트리밋에 걸리고
**판정용 조회까지 같이 막힌다** (`refresh()` 주석과 같은 사고다).

⚠️ 0.7 인 이유는 화면 폴링(1초)보다 **조금 짧아야** 매 폴링이 새 값을 받기 때문이다.
같거나 길면 두 번에 한 번씩 같은 값이 와서 화면이 멈춘 것처럼 보인다.
"""

FEE_OPEN_SLACK_S = 900.0
"""몫 모드 수수료 맞춤에서 원장 진입 시각이 거래소 생애 시작보다 **앞설 수 있는** 폭(초).

🔴 2026-10-06 — 원장 `opened_at` 은 가격 축 5분봉의 **시작 이름표**다(1.34.0 T372 뒤
판정 봉 마감에 닫히는 5분봉 · 그 전엔 한 봉 더 낡은 봉). 거래소 `first_open_time` 은 실제
체결(판정 봉 마감 + 몇 초)이라 원장이 5 ~ 10분 앞선다(SAND 03:50 대 04:00:14 · CRV 07:50 대
08:00:11). 60초만 봐줘서 지금 판들의 닫힌 몫 다섯이 하나도 안 맞고 감사 주기마다(1분) 다시
물었다. 청산 쪽 여유(+900)와 같은 폭이다.
"""

PNL_DRIFT = Decimal("0.30")
"""원장과 거래소의 실현 손익 차이 허용치 (T20 ①).

⚠️ **넉넉하다.** 슬리피지·펀딩비·부분 체결이 정당하게 갈리게 만들고, 그것을 매번
경보로 올리면 사람이 경보를 안 믿게 된다.

🔴 **엄한 것은 크기가 아니라 부호다** (`pnl_sign_split`). *"둘 다 이겼는데 조금
다르다"* 와 *"한쪽은 이기고 한쪽은 졌다"* 는 전혀 다른 사건이고, 2026-08-19 결함은
후자였다 — 문턱으로는 초반 몇 건을 놓쳤을 것이다.
"""

WALLET_DRIFT = Decimal("0.05")
"""원장과 거래소 잔액이 이만큼 벌어지면 경보 (T14-2 · 5%).

⚠️ 0 으로 두면 늘 울린다 — 미실현 손익·펀딩비·반올림 때문에 완전히 같을 수 없다.
⛔ 성과를 보고 조정하지 않는다. 이것은 *"원장이 사실과 갈렸나"* 를 묻는 값이다.
"""

LIQ_LOOKBACK = 20
"""청산 흔적을 찾을 때 훑는 자금 원장 줄 수 (T14-2).

⚠️ 넓게 잡으면 **옛 청산**을 이번 것으로 오인한다. 한 판에서 청산은 드물고, 나면 그
직후에 조회하므로 최근 몇 줄이면 충분하다.
"""

ZERO_CONFIRM_SECONDS = 20
"""포지션 0 을 **이름 없는 체결**로 닫기 전에 0 이 이어져야 하는 시간(초) (T599 · 2026-10-24).

🔴 10-23 SUSHI: 진입 체결 0.5 초 뒤 포지션 조회가 아직 0 이었다(P0 · 조회 지연). 대조는 그 0 을
믿고, 이름으로 못 찾은 청산 체결 대신 "가장 최근 체결"(= 방금 낸 진입 체결)을 청산가로 잡아 원장만
닫고 몫 손절을 거뒀다 — 거래소 포지션이 손절 없이 4 시간 남았다. 발동한 손절(`ao-{id}`) · 우리
청산처럼 **이름으로 찾는 체결**은 기다리지 않는다(손절 발동을 늦게 따라가지 않게). 대조는 30 초마다.
"""

LIQ_MARKS = ("liq", "adl", "강제")
"""청산으로 읽는 문구 조각들.

⛔ Gate 는 청산 전용 `type` 을 주지 않는다 — 강제청산도 `pnl` 로 들어오고 구별은
`text` 에 남는다. 문구가 바뀌면 못 잡지만, 그때는 **손절로 세어진다** — 그 방향이
덜 거짓말한다 (`_was_liquidated` 참고).
"""

STALL_BARS = 2
"""진입 축 봉이 이만큼 마감됐는데 판정이 안 늘면 **정지**로 본다 (T15-4).

⚠️ 1 이면 오경보가 난다 — 방금 마감된 봉을 아직 판정하기 전인 순간이 늘 있다.
⛔ 성과를 보고 조정하지 않는다. 이것은 판정 자체가 도는지 묻는 값이다.
"""

TRIGGER_TICK = 1.0
"""방아쇠 축을 다시 묻는 주기(초) — T17.

⭐ `refresh` 의 TTL 이 간격의 1/10 이라 10초봉은 1초에 한 번까지 실제로 조회된다.
그보다 자주 물어도 캐시에 막혀 새 봉이 없다.

⛔ 진입 축과 방아쇠 축이 같으면(0.1) 이 루프는 아예 돌지 않는다.
"""

WITHDRAW_RETRIES = 10
"""닫힌 몫의 남은 주문 거두기를 점검 루프에서 다시 해 보는 횟수 (T831 · 운영값 · 손익과 무관)."""

_RECONCILE_MEMO: ContextVar[dict[int, dict[str, Any]] | None] = ContextVar(
    "live_reconcile_memo", default=None
)
"""몫 대조 한 번 안에서만 쓰는 끝난 주문 목록 · 발동 조건부 주인 표 — 러너(id) 별 (T831).

⛔ 러너 속성이 아니라 `ContextVar` 다 — 대조는 점검 태스크에서도 돌아, 속성에 두면 같은 때 걸음
태스크가 낡은 목록을 읽었다(Fable 점검 4번). 태스크마다 따로 보인다.
"""

ZERO_STALE_SECONDS = 600
"""대조가 처음 본 0 의 시각이 이보다 오래면 버리고 다시 센다 (T831 · Fable 점검 1번).

운영값이다(손익과 무관). 점검 주기(`PROBE_TICK` 60 초)보다 넉넉히 커야 이어진 0 을 정상으로
센다 — 짧으면 이름 없는 체결로 닫는 길이 영영 안 열린다. 진입을 보낼 때 · 열린 매매가 없을 때는
바로 지운다.
"""

PROBE_TICK = 60.0
"""점검(reconcile·감사) 배경 주기(초) — 30→60 (§1 레이트리밋 · 2026-09-01).

🔴 러너 6종이 30초마다 reconcile+감사로 `positionRisk`·`openAlgoOrders` 등을 때려
BINANCE 한도를 넘었다(실측 141%, `pnl_audit` 스로틀 뒤에도 피크 119%). 레이트리미터는
**진단용**이라 요청을 안 막으므로(러너가 못 붙는 사고를 막으려 그렇게 뒀다), 초과는
곧 IP 밴이다 — **덜 부르는 것이 유일한 방어**다.

⚠️ 대가: 거래소-우선 청산·무방비 탐지 지연이 30→60초. 그러나 **손절 재장착은 매 걸음
별도로 돌고**(진입축), 브로커측 조건부 손절이 그 사이 포지션을 지킨다 — 이 배경 점검은
백스톱이지 1차 방어가 아니다. 60초 백스톱은 안전 여유 안이다.
"""

PROBE_IDLE_TICK = float(os.environ.get("LIVE_PROBE_IDLE_S", "300"))
"""포지션 · 대기 표 · 몫이 **없는** 판의 점검 주기(초 · 기본 300 · env `LIVE_PROBE_IDLE_S`).

🔴 2026-09-30 CPU 예산: 40판이 60초마다 포지션 · 주문 · 조건부 · 봉을 REST 로 물어 시간당 2만 번을
넘겼다 — 1 GB 버스트 서버의 크레딧을 평시에 갉아먹는 첫째 원인. 빈 판은 따라잡을 사실(체결 · 손절 ·
펀딩)이 없으므로 길게 잔다. 포지션이나 걸린 표가 생기면 다음 잠부터 `PROBE_TICK` 으로 돌아온다.
"""
FUNDING_SYNC_INTERVAL = 300.0
"""거래소 자금 원장에서 펀딩 정산을 읽어 열린 매매에 붙이는 주기 (T226). 정산은 8시간마다다."""

PNL_AUDIT_INTERVAL = 300.0
"""회계 대조(`_pnl_audit`)의 최소 간격(초) — **레이트리밋 방어** (2026-09-01).

🔴 `_pnl_audit` 은 `position_closes`(BINANCE `allOrders`+`income`, 가중치 큼)를 부른다.
걸음·30초 점검마다 부르면 6종 러너가 BINANCE 한도(2,400/분)를 **141% 로 초과**했다
(실측). 라이브면 IP 밴이고, 밴 중에는 손절·청산이 못 나간다.

⇒ 회계 갈림은 **느리게 움직이므로** 5분마다면 충분하다. 손절·포지션 안전 점검
(positionRisk·openAlgoOrders)은 그대로 30초에 둔다 — 그건 무겁지 않고 안전에 직결된다.
"""
"""자동 점검 간격(초).

⚠️ 거래소에 REST 를 따로 때리는 일이다. 봉이 흐르는지 보려고 **봉보다 자주** 물을
이유가 없다.
"""

PNL_WINDOW_SLACK = timedelta(hours=1)
"""회계 대조가 거래소에 묻는 창을 원장 첫 매매보다 **앞당기는** 여유 (T1292).

원장 진입 시각은 5분봉 이름표라 실제 체결보다 앞서는 쪽이지만(`FEE_OPEN_SLACK_S`), 이어받은
매매 · 시계 차이를 넉넉히 덮는다. 창 밖 남의 청산은 귀속(`attribute_closes`)이 어차피 뺀다 —
넓혀도 값은 안 바뀐다.
"""

EXIT_WATCH_TICK = float(os.environ.get("LIVE_EXIT_WATCH_S", "5"))
"""보유 중 시세를 다시 보는 주기(초 · T816). 포지션이 없으면 `EXIT_WATCH_IDLE` 로 쉰다.

값 자체는 관습이다. 닿았는데 안 닫힌 것을 발견하면 **추가 유예 없이** 바로 뺀다 — T817 B(Gate 체결
틱 · 닿음 2,251 건): 유예 0 ~ 5 초는 서로 차이 없고 10 초부터 뚜렷이 나쁘다(600 USDT · 1 초 대 10 초
+2.7 bp [+2.1, +3.4] · 두 구간 같은 부호). 이 주기가 만드는 발견 지연 0 ~ 5 초가 이미 그 고원
안이고, 1 초로 줄여 얻을 것은 닿음당 최대 약 1.4 bp 라 호출 5 배와 바꾸지 않는다.

손절 쪽도 "즉시" 다 — T817 C(손절 닿음 3,086 건): 0 초보다 나은 유예가 없고 60 초까지는 차이
없음 · 120 초부터 뚜렷이 나쁘다. 측정은 한 다리 사건에서만 했다(다른 다리는 T824)."""

EARLY_SETTLE_S = 3.0
"""조기 판정 분이 지난 뒤 5 분봉 마감이 거래소에 반영되기를 기다리는 초 (T814)."""

EARLY_REFRESH_TRIES = 5
"""조기 판정에 쓸 5 분봉을 다시 받아 보는 횟수 (T814)."""

CLOSE_CLOCK_GRACE_S = 20.0
"""진입 축 봉이 닫힌 뒤 소켓의 마감 알림을 기다려 주는 초 — 넘기면 시계가 봉을 받아 판정한다.

🔴 마감 판정은 "닫힌 뒤에 온 그 봉의 소켓 프레임" 에만 기대고 있었다(`frame_to_candles` 의
`closed`). 한산한 종목은 그 프레임이 안 오거나 구독이 조용히 멎어, 무갱신 재연결(900 초)이
돌 때까지 그 봉의 진입 · 청산 판정이 밀렸다 — 2026-11-21 ~ 25 실측: 따라잡기 54 번 가운데
12 번이 5 ~ 24 분(한 번은 67 분) 늦었고 전부 한산한 알트였다(11-25 13:05 GIGGLE 숏이 5 분 늦게
들어 0.19% 불리). 값의 근거 = 제때 온 나머지 42 번은 전부 마감 뒤 10 초 안이었다 — 그 두 배.
"""

CLOSE_CLOCK_SPREAD_S = 20
"""판마다 위 유예에 더하는 흩뿌림의 폭(초 · 종목 이름으로 정해진다) — 소켓이 한꺼번에 조용할 때
판 58 개의 봉 조회가 같은 초에 몰리지 않게 한다(조회 한도)."""

CLOSE_CLOCK_RETRY_S = 60.0
"""시계가 깨웠는데 닫힌 봉을 못 받았을 때 다시 묻기까지의 첫 간격(초) — 못 받을 때마다 두 배."""

CLOSE_CLOCK_RETRY_MAX_S = 900.0
"""위 간격의 상한 — 장이 닫힌 시장의 판이 봉을 계속 조르지 않게 한다(무갱신 재연결과 같은 값)."""

EXIT_WATCH_IDLE = 30.0
"""포지션이 없을 때 감시 주기(초)."""

QUOTE_SHARE_S = 1.0
"""보유 감시의 시세 한 번을 **같은 종목 판끼리** 나눠 쓰는 시간(초 · T832).

같은 종목을 여러 판이 몫으로 나눠 들면 판마다 5 초에 한 번씩 같은 시세를 따로 물었다. 같은 종목
판들이 같은 순간에 깨도록 맞추고(`exit_watch_delay`), 먼저 깬 판이 받은 답을 나머지가 같이 읽는다.
⚠️ 잰 값이 아니다 — 깨는 시각이 조금씩 어긋나는 것을 덮을 만큼만 둔 값이다. 닿음을 알아채는 때는
늦어지지 않는다: 같은 눈금에 깬 판들은 같은 조회를 같이 읽고, 늦게 깬 판이 최대 이만큼 낡은 값을
읽어도 다음 눈금에 다시 본다(흉내로 확인 · 평소 평균 2.8 → 2.7 초 · 최악 5.6 → 5.3 초 · T832 문서
"C 점검"). 종목마다 판이 하나뿐이면 줄어드는 조회도 없다. 서로 다른 종목끼리는 나눠 쓰지 않는다(전
종목 시세 한 벌은 약 0.5 MB 라 한 종목 0.5 KB 를 여러 번 묻는 것보다 무겁다 · 2026-11-11 실측)."""


def exit_watch_delay(symbol: str, tick: float, now: float) -> float:
    """보유 감시가 다음에 깰 때까지의 잠(초) — **같은 종목 판은 같은 순간에** 깬다 (T832).

    Args:
        symbol: 종목. 종목마다 깨는 자리가 다르다(전 판이 한순간에 몰리지 않게).
        tick: 감시 주기(초).
        now: 지금(단조 시계 · 초).

    Returns:
        0 보다 크고 `tick` 을 넘지 않는 잠. 판마다 따로 `tick` 씩 자던 예전보다 길어지지 않는다.

    Note:
        판마다 제 박자로 자면 같은 종목 판 다섯이 5 초 안에 다섯 번 묻는다. 주기를 종목별 눈금에
        맞추면 다섯이 같은 순간에 깨서 한 번만 묻는다(`QUOTE_SHARE_S`).
    """
    if tick <= 0:
        return 0.0
    offset = (zlib.crc32(symbol.encode()) % 1000) / 1000 * tick
    rest = tick - ((now - offset) % tick)
    return rest if rest > 0 else tick


PERSIST_REFRESH_S = 3600.0
"""원장이 그대로여도 이만큼 지나면 DB 에 한 번 다시 쓴다(초 · T832).

`_persist` 는 마지막에 쓴 원장과 같으면 쓰기를 건너뛴다. 그러면 밖에서 DB 행이 바뀌었을 때(손으로
고침 · 백업 복원) 러너가 그것을 다시 덮어쓸 계기가 없어진다 — 예전에는 걸음마다 덮어썼다. 이 값은 그
받침이다. ⚠️ 잰 값이 아니다(운영값 · 손익과 무관). 진입 축이 1 시간 이상인 판은 걸음마다 한 번 쓰던
것과 같아진다."""

EXIT_RETRY_BACKOFF_S = 60.0
"""청산 주문이 거부된 뒤 다시 시도하기까지(초 · T815 C1).

운영값이다(손익과 무관 · 거부가 이어질 때 5 초마다 주문 · 로그가 쏟아지지 않게). 첫 시도는 유예 없이
바로 나간다(T817 B)."""

BOOK_TICK = 300.0
"""호가창을 다시 보는 주기(초) — 사용자 제안 2026-08-20.

🔴 유동성은 **들어갈 때 한 번만** 봤다. 사용자 지적: *"들고 있는 동안 호가가 마르는
경우"*. SPCX 가 그 상태로 끝났다 — 증거금 420 이 15시간 묶였다.

⚠️ **걸음마다 재지 않는다.** 걸음은 1초에 한 번 도는데 그때마다 호가창을 부르면 판
하나당 하루 86,400번이고 판이 셋이면 26만이다. Gate 한도에 걸린다.

⭐ 5분이면 판당 하루 288번이다. 호가가 마르는 것은 초 단위 사건이 아니라 **분 단위**로
진행되므로, 이 주기로 놓치는 것은 없다.
"""

RECONNECT_WAIT = 3.0
"""스트림이 끊긴 뒤 다시 붙기까지 기다리는 초.

⚠️ 곧바로 다시 붙지 않는 이유 — 거래소가 막고 있는 경우 초당 재연결은 레이트리밋을
부르고, 그러면 **조회까지 같이 막힌다.**
"""

SEED_BARS = 800
"""시드로 받아 올 봉 수.

🔴 지표가 데워지려면 과거가 필요하다. 웹소켓만 쓰면 15m 에서 며칠을 기다려야 하고,
그동안 판정이 **불완전한 지표로** 돈다 — 그게 라이브 첫날 성적을 못 믿게 만든다.

⚠️ 세션이 보는 창과 같아야 한다. 적게 주면 화면·셋업이 다른 레벨을 보고, 이 프로젝트가
   그 사고를 세 번 겪었다 (화면 200봉 vs 셋업 800봉).
"""


@runtime_checkable
class StopAware(Protocol):
    """조건부 주문을 말할 수 있는 어댑터."""

    async def open_stops(self, instrument: Instrument) -> list[dict[str, str]]:
        """걸려 있는 조건부 주문들.

        Args:
            instrument: 종목.

        Returns:
            조건부 행들.
        """
        ...


@runtime_checkable
class LeverageAware(Protocol):
    """배율을 바꿀 수 있는 어댑터 (2026-08-19).

    Note:
        🔴 **거래소와 원장이 같은 배율을 봐야 한다.** 원장만 바꾸면 우리가 계산한
        계약수와 거래소가 잡는 증거금이 어긋난다.
    """

    async def set_leverage(self, instrument: Instrument, leverage: Decimal) -> None:
        """그 계약의 격리 마진 배율.

        Args:
            instrument: 종목.
            leverage: 배율.
        """
        ...


@runtime_checkable
class MarginAware(Protocol):
    """계정 전체가 잡고 있는 증거금을 읽을 수 있는 어댑터 (2026-08-19).

    Note:
        🔴 **`available` 에서 빠진 돈은 잃은 돈이 아니다.** 포지션이 열리면 거래소가
        증거금을 떼어 붙일 뿐이고, 그것을 손실로 세면 감사가 거짓 경보를 낸다.
    """

    async def account_margin(self) -> Decimal:
        """모든 포지션이 잡고 있는 증거금의 합.

        Returns:
            증거금 합. 없으면 0.
        """
        ...


@runtime_checkable
class BookAware(Protocol):
    """자금 변동 원장을 읽을 수 있는 어댑터 (T14-2).

    Note:
        🔴 **청산과 우리 손절 체결을 가르는 유일한 근거다.** "포지션이 사라졌다" 만
        보면 둘이 똑같이 보이고, 구별하지 못하면 정상 손절을 `강제청산`(-100%)으로
        세어 성적이 통째로 망가진다.
    """

    async def account_book(self, limit: int = 30) -> list[dict[str, str]]:
        """최근 자금 변동.

        Args:
            limit: 최근 몇 건.

        Returns:
            변동 행들.
        """
        ...


@runtime_checkable
class OrdersAware(Protocol):
    """미결 지정가 주문을 말할 수 있는 어댑터.

    Note:
        ⭐ 포지션을 이어받을 때 **계획을 여기서 되읽는다** — 우리가 걸어 둔 익절 두
        다리가 1차·목표를 그대로 들고 있다.
    """

    async def open_orders(self, instrument: Instrument) -> list[dict[str, str]]:
        """걸려 있는 미결 지정가 주문들.

        Args:
            instrument: 종목.

        Returns:
            미결 주문 행들.
        """
        ...


# 🔴 **원장이 자기 불변식을 안다** (2026-08-19 사고 ⑦). 여기 있던 시절에는 세션이
#    부를 수 없었고(러너가 세션을 import 한다), 그래서 검사가 **기록을 만든 뒤**에
#    돌았다 — 주문만 막고 **유령 보유 기록**이 남았다.
geometry_fault = plan_fault


class StopBlownError(RuntimeError):
    """손절선을 **이미 지났다** — 못 건 것이 아니다 (2026-08-20).

    Note:
        🔴 Gate 가 `TRIGGER_PRICE_{LESS,GREATE}_LAST` 를 두 번(원값·1틱 완화) 냈다는 것은
        발동가가 현재가의 반대쪽이라는 뜻이고, 그 말은 **손절이 발동했다**는 것이다.

        ⛔ 실패로 세면 3회를 기다리게 되고, 그 동안 포지션은 조건부 없이 남는다.
    """


def _on_tick(price: Decimal, tick: Decimal, *, long: bool) -> Decimal:
    """발동가를 계약 **호가 눈금**에 맞춘다 — 느슨한 쪽으로.

    Args:
        price: 원장이 정한 손절가.
        tick: 계약의 최소 호가 단위.
        long: 보유가 롱인가.

    Returns:
        눈금의 배수인 가격.

    Note:
        🔴 **어긋나면 그 손절은 영영 안 걸린다** (실측 18건). 원장의 손절가는 봉 가격에서
        나오므로 계약 눈금의 배수라는 보장이 없다.

        ⚠️ **느슨한 쪽으로 간다** (롱은 내림·숏은 올림). 촘촘한 쪽으로 반올림하면 계획보다
        이른 손절이 되고, 그것은 원장이 정한 값을 집행이 바꾸는 일이다 (절대 규칙 #4).
    """
    if tick <= 0:
        return price
    steps = (price / tick).to_integral_value(rounding=ROUND_FLOOR if long else ROUND_CEILING)
    return steps * tick


TRIGGER_REJECTED = ("TRIGGER_PRICE",)
"""조건부 발동가가 **현재가의 잘못된 쪽**이라 거절당했을 때 Gate 가 쓰는 표딱지.

🔴 **본절에서 반드시 만난다** (2026-08-20). 반익이 발동하면 손절이 진입가로 올라가고
(`손절 == 진입`), 가격이 그 자리로 돌아오는 순간 발동가와 현재가가 **같아진다**:

```
숏 손절은 rule 1 (>=) — 발동가가 현재가보다 커야 받는다
진입 68508.1 · 본절 손절 68508.1 · 현재가 68508.1  →  400 거절
```

⇒ 세 번 연속 거절되면 `panic_close` 가 시장가로 던진다. 실제로 40초마다 그 고리가
  돌았다 — 손절이 **없어서**가 아니라 **정확히 본절이라서** 못 걸린 것이다.

⚠️ 표딱지 전체가 아니라 조각으로 본다 — Gate 가 `LESS_LAST`·`GREATE_LAST`(오타 그대로)·
`INVALID_PARAM_TRIGGER_PRICE` 를 섞어 쓰고, 그 목록은 우리가 못 고정한다.
"""


@runtime_checkable
class PositionAware(Protocol):
    """거래소 포지션을 말할 수 있는 어댑터.

    Note:
        🔴 `BrokerAdapter` 본체에 넣지 않는다 — 조회 전용 어댑터(업비트)까지 포지션을
        알아야 하게 되고, 그것은 없는 개념이다. **말할 수 있는 것만** 이 좁은 약속을
        따르고, 러너는 `isinstance` 로 확인한 뒤 묻는다.
    """

    async def position_snapshot(self, instrument: Instrument) -> dict[str, str]:
        """포지션 스냅샷.

        Args:
            instrument: 종목.

        Returns:
            거래소가 말하는 포지션. 없으면 빈 사전.
        """
        ...


@runtime_checkable
class PositionLister(Protocol):
    """계정에 **무엇이 열려 있는지** 통째로 말할 수 있는 어댑터.

    Note:
        🔴 `PositionAware` 와 **따로 둔다.** 하나로 합치면 `position_snapshot` 만 가진
        어댑터가 `isinstance` 에서 탈락해 이어받기가 조용히 죽는다 — 프로토콜을 넓히면
        기존 구현이 말없이 빠지는 것이 `runtime_checkable` 의 성질이다.

        묻는 방식이 반대라 쓰임도 다르다: 저쪽은 *"이 종목의 포지션"*(러너가 자기
        종목을 볼 때), 이쪽은 *"무엇이 열려 있나"*(콘솔이 **고아 포지션**을 찾을 때).
    """

    async def open_positions(self) -> list[dict[str, str]]:
        """열려 있는 포지션 전부 (`size` 0 은 뺀다).

        Returns:
            각 행에 `symbol` 이 있는 포지션 행들.
        """
        ...


@runtime_checkable
class BookSnapshotter(Protocol):
    """계정의 포지션 · 미결 · 조건부를 **전 종목 한 벌**로 말할 수 있는 어댑터 (T330 · 화면 전용).

    Note:
        🔴 `PositionLister` 와 따로 둔다(같은 이유 — 프로토콜을 넓히면 기존 구현이 말없이 빠진다).
        화면(RUN 카드 40개 · 콘솔 상태)이 종목마다 거래소를 묻던 것을 한 벌로 바꾸는 자리이고,
        **러너의 매매 경로는 이것을 쓰지 않는다** — 한 벌은 최대 10초 낡을 수 있다.
    """

    async def book_snapshot(self) -> dict[str, dict[str, Any]]:
        """`{positions: {종목: 칸}, orders: {종목: [줄]}, stops: {종목: [줄]}}` — 종목별 칸."""
        ...

    async def get_balance(self) -> Balance:
        """계좌 잔고."""
        ...


def adopted_id(orders: Sequence[dict[str, str]]) -> str:
    """이어받을 매매의 id — 우리가 걸어 둔 주문 이름에서 되뽑는다.

    Args:
        orders: 거래소 미결 주문들.

    Returns:
        주문 이름에 박힌 매매 id. 못 찾으면 새 id.

    Note:
        ⭐ 되뽑으면 **저널·화면의 매매 id 가 재시작 전과 같아진다.** 새로 뽑으면 같은
        포지션이 두 이름으로 남아 나중에 이력을 못 잇는다.

        🔴 **두 형식을 다 받는다** (T18 ⑤ 전환기). 이름 규격을 바꾸기 전에 나간 주문이
        아직 거래소에 떠 있을 수 있고, 그것을 못 읽으면 **이어받기가 통째로 실패해서
        포지션이 고아가 된다** — 규격 변경이 그 사고를 만들면 안 된다.

        ```
        옛   t-<trade 12>-take_profit-1
        새   t-<run 6>-<trade 8>-tp1
        ```

        ⚠️ 가르는 법은 **토막 수**다. 새 형식은 `-` 로 넷, 옛 형식은 넷이지만 두 번째
        토막이 12자다. 그래서 두 번째가 `RUN_CHARS` 자면 판 표식으로 본다.
    """
    for row in orders:
        found = trade_of_text(str(row.get("text", "")))
        if found:
            return found
    return new_trade_id()


def funnel_delta(now: Mapping[str, int], saved: Mapping[str, int]) -> dict[str, int]:
    """깔때기의 **늘어난 몫** — `now - saved` 중 양수만 (T445 · 순수).

    Args:
        now: 지금 세션 깔때기.
        saved: 마지막으로 DB 에 더한 값(이번 세션 기준).

    Returns:
        키마다 늘어난 수. 변화가 없으면 빈 dict — 그러면 저장을 건너뛴다.
    """
    out: dict[str, int] = {}
    for key, val in now.items():
        gain = int(val) - int(saved.get(key, 0))
        if gain > 0:
            out[key] = gain
    return out


def trade_of_text(text: str) -> str:
    """주문 이름에서 **매매 id** 를 되뽑는다 (T18 ⑤).

    Args:
        text: 거래소 주문의 `text`.

    Returns:
        매매 id — **앞자리만일 수 있다.** 우리 이름이 아니면 빈 문자열.

    Note:
        🔴 **주문 이름은 30자 제한이 있다** (`TEXT_LIMIT`). 판 표식이 붙는 새 형식에서는
        매매 id 가 **8자로 잘려** 들어간다:

        ```
        t-72bb3b4690f3-cl-0      옛 형식 — 판 표식 없음 · 매매 id 12자
        t-82e456-72bb3b46-cl-1   새 형식 — 판 표식 6자 + 매매 id 8자
        ```

        ⇒ 원장과 맞출 때는 **앞자리로** 맞춰야 한다. 완전 일치로 찾으면 새 형식이
        전부 안 맞는다 (`RunStore.trace`).

        ⛔ **`ao-` 는 못 읽는다.** 조건부가 발동해 Gate 가 만든 주문이라 이름이 우리
        것이 아니다 — 어느 방법으로도 이름으로는 못 잇는다. 그런 주문은 **"판 미상"**
        으로 남기고 아무 판에나 붙이지 않는다.
    """
    if not text.startswith("t-"):
        return ""
    parts = text.split("-")
    if len(parts) < 3 or not parts[1]:
        return ""
    if len(parts) >= 4 and len(parts[1]) == RUN_CHARS and parts[2]:
        # 새 형식: t-<run 6>-<trade 8>-tp1
        return parts[2]
    return parts[1]


EXIT_KINDS = frozenset({"tp", "sl", "cl", "take_profit", "stop_loss", "close"})
"""포지션을 **줄이는** 우리 주문 종류(이름 속 코드 · 옛 긴 이름). 진입(`en`) · 추가(`add`) ·
사다리 재배치(`resize`)는 진입 방향이라 청산 체결이 아니다 (T599 · T831)."""


def names_exit_of(text: str, trade_id: str) -> bool:
    """거래소 주문 이름이 **이 매매를 닫는 우리 주문**인가 (T831).

    Args:
        text: 거래소 주문의 `text`.
        trade_id: 원장의 매매 id(12자).

    Returns:
        매매 id 앞자리가 맞고 종류가 목표 · 손절 · 청산이면 참.

    Note:
        🔴 새 형식 이름에는 매매 id 가 **8 자만** 들어간다(`t-<판 6>-<매매 8>-tp-1`). 전체 id 로
        찾으면 우리 목표 지정가 체결을 못 알아봐, 대조가 거래소 0 을 20 초 더 기다렸다(H_USDT
        11-11). 종류까지 보는 것은 진입 체결을 청산가로 잡은 사고(T599 SUSHI)를 막기 위해서다.
    """
    kind = _kind_after_trade(text, trade_id)
    return kind is not None and kind in EXIT_KINDS


def _history_reaches(rows: Sequence[Mapping[str, str]], item: TradeRecord) -> bool:
    """끝난 주문 목록이 이 매매의 **진입까지** 닿는가 — 그 뒤 체결을 다 볼 수 있나 (T1225).

    Args:
        rows: 끝난 주문 목록(최근 것이 앞 · 거래소가 종목마다 자른다).
        item: 매매 기록.

    Returns:
        그 매매 이름의 진입 주문 줄이 있거나, 그 매매가 들기 전에 끝난 줄이 있으면 True.

    Note:
        목록은 최근 것부터 이어진 한 토막이라, 진입보다 오래된 줄이 보이면 그 뒤 체결은 빠짐없이
        들어 있다. 못 닿으면 이름 있는 청산 체결을 덜 세어 "다 못 닫았다" 로 잘못 읽을 수 있다 —
        그때는 근거로 쓰지 않는다.
    """
    begun = item.opened_at or item.placed_at
    start = begun.timestamp()
    for row in rows:
        if _kind_after_trade(str(row.get("text", "")), item.trade_id) in ("en", "entry"):
            return True
        try:
            done = float(str(row.get("finish_time") or 0))
        except ValueError:
            continue
        if 0 < done <= start:
            return True
    return False


def _closed_by_name(
    rows: Sequence[Mapping[str, str]], item: TradeRecord, owners: Mapping[str, str]
) -> int:
    """이 매매를 **이름 있는 체결**이 닫은 계약 합 — 우리 청산 · 목표 · 그 매매 손절의 발동 (T1225).

    Args:
        rows: 끝난 주문 목록.
        item: 매매 기록.
        owners: 발동한 조건부 id → 주인 매매 id(`_fired_stop_owners`).

    Returns:
        닫는 쪽(`closes_side`) 체결 계약의 합. 수량을 못 읽는 줄은 안 센다.
    """
    total = 0
    for row in rows:
        if not row.get("fill_price") or not closes_side(row, item.direction):
            continue
        text = str(row.get("text", ""))
        mine = names_exit_of(text, item.trade_id) or (
            text.startswith("ao-") and owners.get(text[3:]) == item.trade_id
        )
        if not mine:
            continue
        try:
            got = abs(int(Decimal(str(row.get("size") or 0)))) - abs(
                int(Decimal(str(row.get("left") or 0)))
            )
        except (ArithmeticError, ValueError):
            continue
        total += max(0, got)
    return total


REF_SPAN = timedelta(hours=4)
"""기준(BTC) 봉의 간격 — 국면값은 4H 마감 봉으로 낸다."""

_REF_ROWS: dict[str, tuple[datetime, int, list[Candle]]] = {}
"""출처 · 종목 → (지금 4H 봉의 시작 · 받은 봉 수 · 봉 목록) — **마지막 한 벌만** 든다 (T852 E1)."""
_REF_FLIGHTS: dict[str, tuple[datetime, int, asyncio.Future[list[Candle]]]] = {}
"""출처 · 종목 → (4H 봉의 시작 · 요청한 봉 수 · **지금 날아가는 조회**) — 같이 기다릴 한 건."""


EARLY_META_KEY = "early_ids"
"""판 메타(`wf_runs.meta_json`)에서 조기 진입 표식을 두는 키 (T852 S4)."""


def early_ids_alive(
    saved: Sequence[object],
    records: Sequence[TradeRecord],
    playbooks: Sequence[Any],
    now: datetime,
) -> set[str]:
    """저장된 조기 진입 표식 중 **지금도 유효한 것** — 판이 다시 뜰 때 세션에 되살릴 몫 (순수).

    Args:
        saved: 판 메타에 남아 있던 매매 id 들.
        records: 되살린 원장 기록.
        playbooks: 이 판의 매매법들(`attribution` · `timeframe` · `early_entry`).
        now: 지금(UTC).

    Returns:
        되살릴 매매 id. 조건: 아직 열려 있고 · 그 다리가 조기 진입을 선언했고 · **진입한 봉이
        아직 안 닫혔다.**

    Note:
        🔴 봉이 이미 닫힌 표식은 되살리지 않는다. 표식이 남아 있으면 세션은 "이 봉이 닫혔으니
        마감 룰을 채웠는지 본다 → 못 채웠으면 종가에 나간다" 를 한 번 하는데, 그 확인을 이미
        마친 매매의 표식이 저장 실패 · 재시작 틈으로 남아 있었다면 **엉뚱한 봉의 후보로 다시
        판정해 멀쩡한 매매를 닫는다.** 표식이 지키려는 것(진입 전 봉으로 손절 판정 안 하기)은
        진입한 봉이 닫히기 전에만 필요하다 — 그 뒤에는 마지막 마감 봉이 곧 진입한 봉이다.
        재시작이 봉 마감을 넘겼으면 마감 확인은 예전처럼 빠진다(잘못 닫는 것보다 안전한 쪽).
    """
    wanted = {str(item) for item in saved}
    frames = {
        str(book.attribution): book.timeframe
        for book in playbooks
        if getattr(book, "early_entry", None) is not None
    }
    alive: set[str] = set()
    for item in records:
        if item.trade_id not in wanted or item.outcome is not Outcome.OPEN:
            continue
        frame = frames.get(item.playbook)
        if frame is None or item.opened_at is None:
            continue
        span = interval_seconds(frame)
        start = int(item.opened_at.timestamp()) // span * span
        if now.timestamp() < start + span:
            alive.add(item.trade_id)
    return alive


MarketValuesReader = Callable[
    [str, date, BreadthDays], Awaitable[tuple[Decimal | None, Decimal | None] | None]
]
"""`(거래소, 날, 선언) → (종목 폭, 뒤처진 묶음 수익)` — 줄이 없으면 None(앱이 읽개를 꽂는다)."""

_market_reader: MarketValuesReader | None = None
_MARKET_DAYS: dict[tuple[str, date, int, int, int], tuple[Decimal | None, Decimal | None]] = {}
_MARKET_LOCKS: dict[tuple[str, date, int, int, int], asyncio.Lock] = {}
_MARKET_MISS: dict[tuple[str, date, int, int, int], float] = {}
"""기다리지 않는 읽기(`wait=False`)가 줄을 못 찾은 때(monotonic) — 잠깐 다시 안 묻는다(T1045)."""


def set_market_values_reader(reader: MarketValuesReader | None) -> None:
    """그날의 시장 전체 값을 읽는 길을 꽂는다 — 프로세스에 하나(앱이 뜰 때 한 번).

    Args:
        reader: 읽개. None 이면 값을 모르는 것으로 돈다(그 문을 선언한 다리는 진입을 보류한다).

    Note:
        세션 · 러너는 DB 를 모른다 — 값은 봉과 같은 사실 입력이고 앱이 길을 댄다. 읽개가 바뀌면
        기억해 둔 값도 버린다(시험 사이에 새지 않게).
    """
    global _market_reader
    _market_reader = reader
    _MARKET_DAYS.clear()
    _MARKET_LOCKS.clear()
    _MARKET_MISS.clear()


AnnouncementReader = Callable[
    [tuple[str, ...], str, datetime], Awaitable[tuple[Announcement, ...] | None]
]
"""`(공지 갈래들, 계약 이름, 지금) → 그 계약의 사건(본 것)` — 표를 모르면 None (T1045)."""

_announce_reader: AnnouncementReader | None = None


def set_announcement_reader(reader: AnnouncementReader | None) -> None:
    """거래소 공지 사건을 읽는 길을 꽂는다 — 프로세스에 하나(앱이 뜰 때 한 번 · T1045).

    Args:
        reader: 읽개. None 이면 사건을 모르는 것으로 돈다(그 선언의 다리는 새로 들지 않는다).

    Note:
        사건 표는 엔진 작업(`announcements`)이 쓰고 러너는 읽기만 한다 — 세션 · 러너는 DB 를
        모르므로 앱이 길을 댄다. 기억해 두지 않는다 — 사건 판은 몇 개뿐이고, 진입 봉 직전에 본
        공지를 그 걸음이 바로 읽어야 한다(기억이 한 걸음 늦추면 진입 봉을 놓친다).
    """
    global _announce_reader
    _announce_reader = reader


FundingRowsReader = Callable[
    [str, datetime, datetime],
    Awaitable[Sequence[tuple[datetime, Decimal | None, int]] | None],
]
"""`(표 열쇠, 시작, 끝) → 정산 가운데값 줄` — 표를 못 읽으면 None (T1060 · 앱이 읽개를 꽂는다)."""

_funding_reader: FundingRowsReader | None = None
_LockKey = tuple[str, int, int, int, int]
_LOCK_RANKS: dict[
    _LockKey, tuple[datetime | None, tuple[tuple[datetime, Decimal | None], ...]]
] = {}
"""펀딩 순위 정의 → (가장 새 정산 · 순위 열) — 같은 프로세스의 판들이 정산마다 한 번만 낸다."""
_LOCK_MISS: dict[_LockKey, float] = {}
"""가장 새 정산 줄을 못 찾은 때(monotonic) — `LOCK_RANKS_MISS_S` 동안 DB 에 다시 안 묻는다."""
_LOCK_GUARDS: dict[_LockKey, asyncio.Lock] = {}


def set_funding_rows_reader(reader: FundingRowsReader | None) -> None:
    """정산 펀딩 가운데값 줄을 읽는 길을 꽂는다 — 프로세스에 하나(앱이 뜰 때 한 번 · T1060).

    Args:
        reader: 읽개. None 이면 순위를 모르는 것으로 돈다(그 선언의 보유는 확정하지 않는다).

    Note:
        줄은 엔진 작업(`funding_settles`)이 쓰고 러너는 읽기만 한다. 읽개가 바뀌면 기억도 버린다.
    """
    global _funding_reader
    _funding_reader = reader
    _LOCK_RANKS.clear()
    _LOCK_MISS.clear()
    _LOCK_GUARDS.clear()


async def lock_ranks_now(
    rule: FundingRankRule, now: datetime
) -> tuple[tuple[datetime, Decimal | None], ...] | None:
    """최근 며칠의 시장 펀딩 순위 열 — **같은 프로세스의 판들이 정산마다 한 번만 낸다** (T1060).

    Args:
        rule: 순위 정의.
        now: 지금(UTC).

    Returns:
        `(정산 시각, 순위)` 오름차순(`LOCK_RANK_DAYS` 일). 읽개가 없거나 못 읽으면 None(모름).

    Note:
        가장 새 정산(`now` 가 든 격자 칸)의 줄이 아직 없으면(작업이 정산 뒤 몇 분 걸려 적는다) 있는
        열을 돌려주고 `LOCK_RANKS_MISS_S` 동안 다시 안 묻는다 — 그 정산을 묻는 점검만 모름이 된다
        (세션이 센다 · 러너가 잠깐 뒤 다시 본다). 줄은 고쳐지지 않으므로 오래 기억해도 값이 같다.
    """
    key: _LockKey = (
        rule.table_market,
        rule.min_symbols,
        rule.avg,
        rule.window_days,
        rule.min_history,
    )
    want = floor_hours(now, rule.settle_hours)
    held = _LOCK_RANKS.get(key)
    if held is not None and held[0] == want:
        return held[1]
    missed = _LOCK_MISS.get(key)
    if held is not None and missed is not None and time.monotonic() - missed < LOCK_RANKS_MISS_S:
        return held[1]
    reader = _funding_reader
    if reader is None:
        return None
    guard = _LOCK_GUARDS.setdefault(key, asyncio.Lock())
    async with guard:
        held = _LOCK_RANKS.get(key)
        if held is not None and held[0] == want:
            return held[1]
        start = now - timedelta(days=rule.window_days + LOCK_RANK_DAYS + 2)
        rows = await reader(rule.table_market, start, now)
        if rows is None:
            return None if held is None else held[1]
        ranks = tuple(
            funding_ranks(
                [(at, median, count) for at, median, count in rows if median is not None],
                rule,
                since=now - timedelta(days=LOCK_RANK_DAYS),
            )
        )
        latest = ranks[-1][0] if ranks else None
        _LOCK_RANKS[key] = (latest, ranks)
        if latest == want:
            _LOCK_MISS.pop(key, None)
        else:
            _LOCK_MISS[key] = time.monotonic()
        return ranks


COIN_FUNDING_PAD_HOURS = 24
"""코인 펀딩을 받을 때 평균 창 앞으로 더 받는 시간 — 첫 정산의 간격(앞 정산과의 차)을 셀 줄."""
COIN_FUNDING_MISS_S = 60.0
"""코인 펀딩을 못 받았을 때(빈 열 · 그 시각 정산이 아직 없음) 같은 점검을 다시 묻기까지."""
_COIN_FUNDING: dict[tuple[str, str, datetime], tuple[tuple[datetime, Decimal], ...]] = {}
_COIN_FUNDING_MISS: dict[tuple[str, str, datetime], float] = {}
_COIN_FUNDING_MAX = 512


def binance_symbol(symbol: str) -> str:
    """Gate 이름 → 바이낸스 USDT-M 이름(`1000BONK_USDT` → `1000BONKUSDT` · 없는 짝은 빈 열)."""
    return symbol.replace("_", "").upper()


async def coin_funding_now(
    source: str, symbol: str, at: datetime, hours: int
) -> tuple[tuple[datetime, Decimal], ...] | None:
    """그 코인의 최근 정산 펀딩(간격으로 맞춘 %) — **(코인 · 점검 시각)마다 한 번** (T1060).

    Args:
        source: 원천 거래소(선언 `CoinFundingLock.fund_source` · 지금은 바이낸스 공개 자료만).
        symbol: 판 종목 이름(Gate).
        at: 점검 시각(정시).
        hours: `at` 앞으로 받을 시간.

    Returns:
        `(정산 시각, % / 8h)` 오름차순. 못 받았거나 · 빈 열이거나 · 그 코인의 다음 정산 시각이 `at`
        이하인데 아직 안 왔으면(정산 직후 · 원천이 몇 분 늦게 낸다) None = 모름 —
        `COIN_FUNDING_MISS_S` 동안 다시 안 묻는다(러너가 잠깐 뒤 그 점검을 다시 본다).

    Raises:
        ValueError: 모르는 원천.
    """
    if source != "BINANCE":
        raise ValueError(f"코인 펀딩 원천 {source!r} 을 모른다(BINANCE 만)")
    key = (source, symbol, at)
    held = _COIN_FUNDING.get(key)
    if held is not None:
        return held
    missed = _COIN_FUNDING_MISS.get(key)
    if missed is not None and time.monotonic() - missed < COIN_FUNDING_MISS_S:
        return None
    reader = universe_source(pace_s=0.0)
    try:
        raw = await reader.funding_history(binance_symbol(symbol), at - timedelta(hours=hours), at)
    finally:
        await reader.aclose()
    rows = normalized_rows(raw)
    if len(rows) >= 2:
        gap = rows[-1][0] - rows[-2][0]
        if gap > timedelta(0) and rows[-1][0] + gap <= at:
            rows = ()  # 그 코인의 다음 정산이 이미 지났는데 원천에 아직 없다 — 모름
    if not rows:
        _COIN_FUNDING_MISS[key] = time.monotonic()
        return None
    if len(_COIN_FUNDING) >= _COIN_FUNDING_MAX:
        _COIN_FUNDING.clear()
        _COIN_FUNDING_MISS.clear()
    _COIN_FUNDING[key] = rows
    _COIN_FUNDING_MISS.pop(key, None)
    return rows


_releases: tuple[float, ReleaseSchedule] | None = None


def release_schedule_now() -> ReleaseSchedule:
    """발표 일정 — **같은 프로세스의 판들이 한 번만 읽는다**(설정 파일이 바뀌면 다시 읽는다).

    Raises:
        ReleaseConfigError: 설정을 못 읽었거나 꼴이 틀린 경우 — 부르는 쪽이 "모름" 으로 받는다.
    """
    global _releases
    try:
        stamp = RELEASES_PATH.stat().st_mtime
    except OSError as exc:
        raise ReleaseConfigError(f"발표 일정 설정이 없다: {RELEASES_PATH}") from exc
    if _releases is None or _releases[0] != stamp:
        _releases = (stamp, load_release_schedule(RELEASES_PATH))
    return _releases[1]


_calendar: tuple[float, MarketCalendar] | None = None


def event_calendar_now() -> MarketCalendar:
    """시장 달력 — **같은 프로세스의 판들이 한 번만 읽는다**(파일이 바뀌면 다시 읽는다 · T1045).

    Raises:
        SessionConfigError: 설정을 못 읽었거나 꼴이 틀린 경우 — 부르는 쪽이 "모름" 으로 받는다.
    """
    global _calendar
    path = SESSIONS_PATH
    try:
        stamp = path.stat().st_mtime
    except OSError as exc:
        raise SessionConfigError(f"시장 달력 설정이 없다: {path}") from exc
    if _calendar is None or _calendar[0] != stamp:
        _calendar = (stamp, load_calendar(path))
    return _calendar[1]


async def market_day_values(
    market: str, day: date, rule: BreadthDays, *, now: datetime, wait: bool = True
) -> tuple[Decimal | None, Decimal | None] | None:
    """그날(`day` 종가까지)의 시장 전체 값 — **같은 프로세스의 판들이 한 번만 읽는다**.

    Args:
        market: 거래소 이름.
        day: 값에 들어간 마지막 닫힌 UTC 날.
        rule: 일수를 정하는 선언.
        now: 지금 시각 — 자정 직후인지 가른다.
        wait: 자정 직후 줄이 없으면 잠깐씩 다시 읽나. 거짓이면 한 번만 읽고, 없으면
            `MARKET_MISS_TTL_S` 동안 다시 안 읽는다(T1045 · 자정 뒤 몇 분 걸려 적히는 줄 — 판마다
            기다리면 자정 걸음이 판 수만큼 늦어진다).

    Returns:
        `(종목 폭, 뒤처진 묶음 수익)`. 줄이 없거나 읽개가 없으면 None(모름).

    Note:
        자정 직후(`MARKET_VALUES_FRESH_S` 안)에는 줄이 막 적히는 중일 수 있어 잠깐씩 다시 읽는다.
        그 밖의 시각에 없으면 바로 None 이다. 읽은 줄은 그날 내내 기억한다(줄은 고쳐지지 않는다).
        읽기 실패(예외)는 부르는 쪽이 "모름" 으로 받는다.
    """
    key = (market, day, rule.breadth_ma, rule.lag_days, rule.lag_rank_days)
    held = _MARKET_DAYS.get(key)
    if held is not None:
        return held
    reader = _market_reader
    if reader is None:
        return None
    if not wait:
        missed = _MARKET_MISS.get(key)
        if missed is not None and time.monotonic() - missed < MARKET_MISS_TTL_S:
            return None
    lock = _MARKET_LOCKS.setdefault(key, asyncio.Lock())
    async with lock:
        held = _MARKET_DAYS.get(key)
        if held is not None:
            return held
        midnight = now.replace(hour=0, minute=0, second=0, microsecond=0)
        fresh = wait and (now - midnight).total_seconds() <= MARKET_VALUES_FRESH_S
        if not wait:
            missed = _MARKET_MISS.get(key)
            if missed is not None and time.monotonic() - missed < MARKET_MISS_TTL_S:
                return None  # 자물쇠를 기다리는 동안 다른 판이 막 읽고 없음을 적었다
        for attempt in range(MARKET_VALUES_TRIES if fresh else 1):
            got = await reader(market, day, rule)
            if got is not None:
                # T1045 — 순위 폭은 며칠 치를 같이 읽는다(`ranked_days`) · 그 줄들이 서로를
                # 지우지 않게 며칠 앞까지는 남긴다(줄은 고쳐지지 않아 오래 둬도 값이 같다).
                floor = day - timedelta(days=MARKET_DAYS_KEEP)
                for old in [k for k in _MARKET_DAYS if k[1] < floor]:
                    _MARKET_DAYS.pop(old, None)
                    _MARKET_LOCKS.pop(old, None)
                _MARKET_DAYS[key] = got
                _MARKET_MISS.pop(key, None)
                return got
            if attempt + 1 < (MARKET_VALUES_TRIES if fresh else 1):
                await asyncio.sleep(MARKET_VALUES_WAIT)
        if not wait:
            _MARKET_MISS[key] = time.monotonic()
    return None


async def ref_rows(
    quotes: Any,
    ref: Instrument,
    bars: int,
    end: datetime,
    *,
    frame: Timeframe = Timeframe.H4,
) -> Sequence[Candle]:
    """기준 종목의 봉 — **같은 프로세스의 판들이 한 번만 받는다** (T852 E1).

    Args:
        quotes: 조회 어댑터.
        ref: 기준 종목(BTC 무기한).
        bars: 필요한 봉 수(끝에서부터).
        end: 지금 시각(UTC).
        frame: 봉 축 — 기본 4H(국면값). 시장 일부 확정(T1060)은 1H 를 받는다.

    Returns:
        `end - bars x 축` 이후의 봉들(진행 중 봉 포함 — 부르는 쪽이 마감 봉만 고른다).

    Note:
        🔴 판 58 개가 4H 마감마다 **같은 요청**을 따로 보냈다. 공개 조회는 프로세스에 클라이언트
        하나라 그 요청들이 봉 조회 줄에 한 줄로 섰고, 그 뒤에 선 판일수록 판정 · 주문이 늦게
        나갔다(실측: 4H 마감 뒤 주문이 13 ~ 21 초에 나감 · 그 분의 봉 조회 233 ~ 276 번).
        닫힌 봉은 바뀌지 않으니 한 번 받은 것을 같은 4H 봉 동안 나눠 쓴다.

        🔴 **방금 닫힌 봉까지 들어 있을 때만** 기억한다. 4H 경계 직후 거래소가 그 봉을 아직 안
        냈으면 기억하지 않는다 — 기억하면 다음 경계까지 모든 판이 한 봉 낡은 값을 받는다.

        나눠 써도 된다고 밝힌 조회 어댑터(`quote_share_key`)만 나눠 쓴다. 그 이름이 없으면
        (재현의 가짜 조회 · 시험 대역) 예전처럼 판마다 받는다. 돌려주는 목록은 부른 쪽이 요청한
        창으로 자른다 — 더 긴 창을 받아 둔 판이 있어도 값이 달라지지 않게.

        🔴 **날아가는 조회 하나를 같이 기다린다 — 성공도 실패도 같이 받는다.** 처음에는 자물쇠로
        한 줄을 세웠는데, 그러면 조회가 느리게 실패할 때(시한 초과) 판마다 **차례로** 같은
        실패를 처음부터 겪는다 — 맨 뒤 판은 판 수 x 시한만큼 판정(세션발 청산 포함)을 못 했다
        (배포 전 검토에서 찾음). 예전(판마다 따로)에는 다 같이 한 번에 실패하고 "모름" 으로
        판정했다. 같은 조회를 기다리면 그 성질이 그대로다: 실패하면 기다리던 판이 **같은
        순간에** 실패를 받는다. 실패는 기억하지 않는다 — 그 뒤에 오는 판은 새로 묻는다.
    """
    span = REF_SPAN if frame is Timeframe.H4 else timedelta(seconds=interval_seconds(frame))
    start = end - span * bars
    key = getattr(quotes, "quote_share_key", None)
    if not isinstance(key, str) or not key:
        return cast("Sequence[Candle]", await quotes.get_candles(ref, frame, start, end))
    seconds = int(span.total_seconds())
    edge = datetime.fromtimestamp(int(end.timestamp()) // seconds * seconds, tz=UTC)
    # 4H 는 예전 이름 그대로(같은 기억을 나눠 쓴다) · 다른 축은 축 이름을 붙여 따로 든다.
    name = f"{key}:{ref.symbol}" if frame is Timeframe.H4 else f"{key}:{ref.symbol}:{frame.value}"
    held = _REF_ROWS.get(name)
    if held is not None and held[0] == edge and held[1] >= bars:
        return [item for item in held[2] if item.ts >= start]
    flight = _REF_FLIGHTS.get(name)
    if flight is None or flight[0] != edge or flight[1] < bars or flight[2].done():

        async def fetch() -> list[Candle]:
            rows = list(cast("Sequence[Candle]", await quotes.get_candles(ref, frame, start, end)))
            newest = max((item.ts for item in rows if item.ts + span <= end), default=None)
            if newest == edge - span:
                _REF_ROWS[name] = (edge, bars, rows)
            return rows

        task = asyncio.ensure_future(fetch())
        # 기다리던 판이 전부 취소돼도 "아무도 안 받은 예외" 경고가 안 남게 결과를 한 번 읽는다.
        task.add_done_callback(lambda done: done.cancelled() or done.exception())
        flight = (edge, bars, task)
        _REF_FLIGHTS[name] = flight
    # ⚠️ shield — 기다리던 판 하나가 취소돼도(판 내림) 남의 조회까지 끊지 않는다.
    rows = await asyncio.shield(flight[2])
    return [item for item in rows if item.ts >= start]


def exchange_outcome(
    held: TradeRecord, fill: Decimal, cause: str, *, liquidated: bool = False
) -> Outcome:
    """거래소가 먼저 닫은 매매의 **결과 이름** — 무엇이 닫았나로 정한다 (T852 C7).

    Args:
        held: 닫힌 매매(몫).
        fill: 그 매매를 닫은 체결가.
        cause: `"stop"`(이 매매의 손절이 발동) · `"target"`(목표 지정가 체결) · `""`(모름).
        liquidated: 강제청산 흔적이 있었나.

    Returns:
        결과 이름.

    Note:
        🔴 예전에는 체결가가 진입가보다 유리하면 익절, 아니면 손절로 적었다. 그런데 세션(재현)은
        손절선에 닿으면 **손익과 상관없이** 손절로 적는다(`Session._settle` — 반익 뒤면 반익 본절).
        같은 사건이 어느 길이 먼저 닫았느냐에 따라 이름이 갈렸고, 손절을 본전 · 이익 구간으로 옮긴
        매매(본전 옮기기 · 따라가는 손절)가 거래소에서 나가면 실계좌는 익절 · 재현은 손절로 셌다.
        펀드의 하루 손절 정지는 이 이름으로 센다 — 실계좌가 검증한 재현과 다르게 돌았다.

        무엇이 닫았는지 아는 경우엔 세션과 같은 이름을 쓴다. 모르면(이름 없는 체결) 예전처럼
        가격으로 가른다 — 지어내지 않는다.
    """
    long_side = held.direction is Direction.LONG
    gained = (fill > held.entry) if long_side else (fill < held.entry)
    if liquidated and not gained:
        return Outcome.LIQUIDATED
    if cause == "stop":
        return stop_outcome(held)  # T1060 — 시장 일부 확정 뒤 손절은 그냥 손절이다
    if cause == "target":
        return Outcome.TAKE_PROFIT
    return Outcome.TAKE_PROFIT if gained else Outcome.STOP_LOSS


def _finished_before(row: Mapping[str, Any], since: float | None) -> bool:
    """끝난 주문 줄이 `since`(유닉스 초) **전에** 끝났나 — 시각을 모르면 거짓 (T852 C2).

    Args:
        row: `recent_orders` 줄(`finish_time` 이 유닉스 초).
        since: 기준 시각. None 이면 거르지 않는다.

    Returns:
        끝난 시각을 읽었고 그것이 기준보다 이르면 참.
    """
    if since is None:
        return False
    raw = row.get("finish_time")
    if raw in (None, "", 0, "0"):
        return False
    try:
        return float(str(raw)) < since
    except ValueError:
        return False


def _kind_after_trade(text: str, trade_id: str) -> str | None:
    """우리 주문 이름에서 이 매매 id 조각 **바로 뒤의 종류 코드** — 이 매매의 주문이 아니면 None.

    Note:
        🔴 하이픈으로 쪼개 자리를 세지 않는다 — 판 key 는 `-` · `_` 를 쓸 수 있어(`_safe_key`) 판
        표식 6 자에 하이픈이 섞이면 자리가 밀린다. `-{매매 id}-`(옛 12 자) 또는 `-{앞 8 자}-` 를
        직접 찾는다(몫 판 `_names_mine` 과 같은 방식).
    """
    if not text.startswith("t-") or not trade_id:
        return None
    for probe in (trade_id, trade_id[:TRADE_CHARS]):
        mark = f"-{probe}-"
        at = text.find(mark)
        if at >= 0:
            return text[at + len(mark) :].split("-", 1)[0]
    return None


ADD_STALE = timedelta(minutes=30)
"""불타기 판정 뒤 이만큼 지나도 못 보냈으면 버린다 (T308 ⑤).

확인 봉 종가에 산다는 규칙이다 — 조회 실패로 한참 뒤에 사면 측정한 매매가 아니다.
걸음은 5분마다라 30분이면 여섯 번 다시 해 본 셈이다."""

LOCK_RANK_DAYS = 3
"""시장 일부 확정(T1060) — 세션에 넣는 펀딩 순위 열의 일수(앞 점검 · 지금 점검을 덮는다)."""
LOCK_RANKS_MISS_S = 15.0
"""가장 새 정산 줄을 못 찾으면 이 초 동안 DB 에 다시 안 묻는다(판 · 다시 보기마다 안 묻게)."""
LOCK_RETRY_S = 20.0
"""입력을 몰라 못 본 일부 확정 점검을 다시 거는 간격(초)."""
LOCK_RETRY_WINDOW_S = 900.0
"""못 본 점검을 다시 거는 시간(초) — 정산 펀딩 작업이 새 정산을 적는 데 몇 분(심볼마다 한 번 · 약
6 분) 걸리므로 그보다 넉넉히. 지나면 그 점검은 모름으로 끝낸다(`Session.lock_give_up`)."""
LOCK_SETTLE_S = 3.0
"""점검 시각이 지난 뒤 5 분봉 마감이 거래소에 반영되기를 기다리는 초(봉 사이 점검 시계)."""
LOCK_GIVE_UP_TRIES = 5
"""일부 확정 주문이 체결 0 으로 이만큼 끝나면 원장의 확정을 되돌린다(거래소와 갈리지 않게)."""
LOCK_REF_TRIES = 3
"""기준(BTC) 1H 봉이 방금 닫힌 봉까지 안 왔을 때 다시 받아 보는 횟수."""
LOCK_REF_WAIT = 2.0
"""그 사이 쉬는 초."""


def add_pnl_of(record: TradeRecord, multiplier: Decimal) -> Decimal | None:
    """불타기 추가분의 실현 손익 USDT — 청산가 · 추가 평단 · 계약 · 비용 비율로 (T308 ⑥).

    Args:
        record: 닫힌 원장 기록(`add_contracts > 0`).
        multiplier: 계약 승수.

    Returns:
        (청산가 - 추가 평단) x 방향 x 계약 x 승수 - 비용 비율 x 추가 명목.
        추가가 없거나 아직 안 닫혔으면 None.

    Note:
        비용 비율은 원 매매와 같은 `cost_pct` 다 — 거래소 수수료로 맞춘 뒤라면(T236) 그 비율이
        추가분까지 포함한 청산 행에서 나왔으므로 같은 자로 떼는 것이 맞다.
    """
    if (
        record.add_contracts <= 0
        or record.add_fill is None
        or record.exit_price is None
        or multiplier <= 0
    ):
        return None
    size = Decimal(record.add_contracts) * multiplier
    gross = (record.exit_price - record.add_fill) * record.direction.sign * size
    return gross - record.cost_pct * record.add_fill * size


def fee_from_close(row: dict[str, object], multiplier: Decimal) -> tuple[Decimal, Decimal] | None:
    """거래소 청산 행(`position_close`)에서 **실제 수수료와 그 비율**을 읽는다 (T236).

    Args:
        row: Gate `position_close` 한 줄 — `pnl_fee`(음수 = 냈다) · `max_size` ·
            `long_price`/`short_price` · `side`.
        multiplier: 계약 승수(`quanto_multiplier`).

    Returns:
        `(수수료 USDT · 양수, 진입 명목 대비 비율)`. 필드가 없거나 명목이 0 이면 None —
        지어내지 않는다.

    Note:
        비율의 분모는 **최대 보유 계약 x 평균 진입가 x 승수** — 원장 `cost_pct` 가 "명목 대비
        왕복 비용" 이라 같은 잣대다. 반익 뒤 남은 절반은 원장이 `filled_ratio` 로 이미 줄여
        세므로 여기서 다시 나누지 않는다.
    """
    try:
        fee = abs(Decimal(str(row.get("pnl_fee"))))
        size = abs(Decimal(str(row.get("max_size"))))
        side = str(row.get("side") or "")
        price = Decimal(str(row.get("short_price" if side == "short" else "long_price")))
    except Exception as exc:
        # T269 #2 — 조용히 None 이면 수수료 대조가 빠진 채 지나간다. 사실은 로그에 남긴다.
        _logger.warning(
            "live_fee_row_unreadable", payload={"row": str(row)[:160], "error": str(exc)[:80]}
        )
        return None
    notional = size * price * multiplier
    if notional <= 0:
        return None
    return fee, fee / notional


def attribute_closes(
    closes: Sequence[dict[str, str]],
    mine_tag: str,
    intervals: Sequence[tuple[float, float]],
    since: float = 0.0,
) -> tuple[Decimal, int, int]:
    """거래소 청산 손익을 **내 것만** 골라 합한다 — 태그 + 소유권 창 (벽돌 3·4 · 2026-09-01).

    Args:
        closes: 거래소 청산 이력 (`{time, pnl, text, ...}`).
        mine_tag: 내 판 표식(`run_tag`). 비면(옛 형식) 태그 대신 소유권 창만으로 가른다.
        intervals: 내가 **그 계약을 들고 있던 시간창** 목록 `(시작 epoch, 끝 epoch)`.
            열린 포지션은 끝이 `+inf`. 선물은 계약당 포지션이 하나라(시스템이 강제),
            이 창 안의 청산은 태그가 없어도(강제청산 `ao-`) **내 것**이다.
        since: 재정렬(resync) 워터마크 epoch. 이 시각 이전 청산은 태그·창과 무관하게
            **전부 무시**한다 (복구 불가한 과거를 버린다). 0 이면 워터마크 없음.

    Returns:
        `(내 실현손익 합, 내 청산 건수, 그중 무태그(강제청산·수동청산) 건수)`.

    Note:
        🔴 **한 계정에서 여러 전략을 돌려도 내 것만 센다 — 서브계정 불필요** (2026-09-01
        사용자 지적). 재사용된 계정엔 여러 런 태그 + `ao-` 강제청산 + 수동정리가 며칠치
        쌓인다. 예전 시각 컷은 이 전부를 합쳐 가짜 `pnl_sign_split` 을 냈다.

        ⭐ **귀속 규칙 두 가지**:
        - 주문 이름에 **내 태그**가 박혔으면 → 언제든 내 것 (태그가 증명한다).
        - 태그가 없으면(`ao-` 강제청산·수동청산) → **내 소유권 창 안이면** 내 것.
          창 밖(내가 그 계약을 들기 전)은 이전 소유자의 잔재라 뺀다.

        ⚠️ 내가 강제청산됐는데 원장이 그걸 놓쳤으면, 이제 `theirs` 에 그 손실이 잡혀
        원장(`mine`)과 갈린다 — **그게 맞다**. 감사가 "너 청산됐는데 원장은 모른다" 를
        정확히 짚는다 (예전엔 태그 없다고 빼서 놓쳤다).
    """

    def owned(row: dict[str, str]) -> tuple[bool, bool]:
        """이 주문·조건부가 내 판의 것인가.

        Args:
            row: 거래소 행 (`text` 에 판 표식이 있을 수 있다).

        Returns:
            `(내 것인가, 무태그인가)`. 태그가 있으면 태그가 정하고, 없으면 소유권 창이 정한다.
        """
        tag = run_of_text(str(row.get("text", "")))
        if mine_tag and tag:
            return tag == mine_tag, False  # 태그가 정한다
        # 무태그(또는 내 태그를 모름) — 소유권 창이 정한다
        try:
            ts = float(row.get("time") or "nan")
        except (TypeError, ValueError):
            return False, True
        return any(lo <= ts < hi for lo, hi in intervals), True

    theirs = Decimal(0)
    counted = liq = 0
    for row in closes:
        if since > 0:
            try:
                if float(row.get("time") or "0") < since:
                    continue  # 재정렬 이전 — 버린 과거
            except (TypeError, ValueError):
                continue
        mine, untagged = owned(row)
        if not mine:
            continue
        if untagged:
            liq += 1  # 무태그인데 내 창 안 = 내 강제청산/수동청산
        with contextlib.suppress(Exception):
            theirs += Decimal(str(row.get("pnl", "0") or "0"))
            counted += 1
    return theirs, counted, liq


def run_of_text(text: str) -> str:
    """주문 이름에서 **판 표식** 을 되뽑는다 (T18 ⑤).

    Args:
        text: 거래소 주문의 `text`.

    Returns:
        판 표식 6자. 옛 형식이거나 우리 이름이 아니면 빈 문자열.

    Note:
        🔴 **거래소 콘솔이 이것으로 판을 가른다** (사용자 요구 2026-08-19). 빈 값은
        *"판 미상"* 이고, 그것을 아무 판에나 붙이지 않는다 — 붙이면 남의 판 성적에
        남의 주문이 섞인다.
    """
    if not text.startswith("t-"):
        return ""
    parts = text.split("-")
    if len(parts) >= 4 and len(parts[1]) == RUN_CHARS and parts[2]:
        return parts[1]
    return ""


_NOT_REALISED = (Outcome.OPEN, Outcome.PENDING, Outcome.CANCELLED, Outcome.TRANSFERRED)
"""돈이 움직이지 않은 결말 — 취소(못 채운 계획) · 이관은 청산이 아니다."""

SHARE_WITHDRAW_RECHECK_S = 0.4
"""몫 손절을 거둔 뒤 거래소 목록을 다시 읽기 전 기다리는 초 — 취소 전파 지연(2026-09-30 SAND)."""
SHARE_EXIT_RETRIES = 3
"""몫 청산이 막혔을 때 다음 걸음에서 다시 닫아 보는 횟수 — 그 뒤는 손절만 두고 사람에게 넘긴다."""
SHARE_HELD_REREADS = 3
"""몫 청산 앞 — 같은 걸음에 다른 몫이 방금 들었을 때 포지션을 다시 읽는 횟수 (2026-11-17 SUI)."""
SHARE_HELD_REREAD_S = 0.7
"""다시 읽기 사이 쉼(초) — 거래소 포지션 조회가 방금 체결을 반영할 틈."""
LEVERAGE_SYNC_TRIES = 3
"""판이 뜰 때 거래소 배율 맞추기를 해 보는 횟수(처음 포함) (T852 C3)."""
LEVERAGE_SYNC_WAIT = 1.0
"""배율 맞추기 다시 하기 사이 쉼(초)."""
REF_REGIME_TRIES = 3
"""기준(BTC) 4H 봉을 못 받았을 때 받아 보는 횟수(처음 포함) — 새 봉이 닫힌 뒤일 때만 (T852 A3)."""
REF_REGIME_WAIT = 1.0
"""기준 봉 다시 받기 사이 쉼(초)."""
VENUE_TRIES = 2
"""다른 거래소 15 분봉을 못 받았을 때 받아 보는 횟수(처음 포함 · T973)."""
VENUE_WAIT = 3.0
"""다시 받기 사이 쉼(초) — 봉이 닫힌 직후 그 거래소가 아직 안 낸 경우."""
LIVE_VENUE = VenueCache(venue_flow_source)
"""프로세스 하나에 하나 — 판(세션)이 여럿이어도 한 종목은 한 번만 받는다(T973)."""
MARKET_VALUES_TRIES = 5
"""그날의 시장 전체 값 줄이 아직 없을 때 읽어 보는 횟수(처음 포함) — 자정 직후일 때만."""
MARKET_VALUES_WAIT = 1.0
"""시장 전체 값 다시 읽기 사이 쉼(초)."""
MARKET_VALUES_FRESH_S = 90
"""자정 뒤 이 초 안에서만 다시 읽는다 — 그 뒤에 없으면 잡이 못 낸 것이다(기다려도 같다)."""
MARKET_DAYS_KEEP = 3
"""기억해 둔 시장 값 줄을 며칠 앞까지 남기나(T1045 · 여러 날을 같이 읽는 문이 있다)."""
MARKET_MISS_TTL_S = 60.0
"""기다리지 않는 읽기가 줄을 못 찾으면 이 초 동안 DB 에 다시 안 묻는다(판 · 걸음마다 안 묻게)."""
STEP_REDO_TRIES = 5
"""봉 판정이 겹쳐 건너뛰었거나 미뤄졌을 때 다시 걸어 보는 횟수 (T852 D7)."""
STEP_REDO_WAIT = 2.0
"""다시 걸기 사이 쉼(초) — 봉 사이 감시의 청산 · 불타기 왕복이 끝날 틈."""
HTTP_CLIENT_ERROR = 400
HTTP_SERVER_ERROR = 500
"""주문 예외의 `status_code` 가 이 사이(4xx)면 거래소가 **분명히 거절**한 것이다 — 주문은 안
나갔다. 그 밖(없음 · 5xx)은 보냈는지 모른다(시간 초과 · 서버 오류)."""
SHARE_CLOSE_ATTEMPTS = 2
"""몫 청산 시장가가 덜 체결됐을 때 그 자리에서 남은 만큼 다시 내는 횟수(처음 포함)."""
SHARE_EXIT_WATCH_RETRIES = 10
"""막힌 몫 청산을 감시 루프가 다시 닫아 보는 횟수 — 그 뒤로는 걸음 시작마다 한 번씩만."""
SHARE_FRESH_S = 30.0
"""진입 · 불타기 주문을 보낸 뒤 **포지션 조회를 그대로 믿지 않는** 시간(초) — 그 사이 조회가 몫
합보다 적으면 방금 체결이 아직 안 보이는 것일 수 있다(2026-11-17 SUI: 1 초 뒤 조회가 옛 값)."""
SHARE_STALE_RETRY_S = 10.0
"""늦은 조회 때문에 미룬 몫 청산을 감시 루프가 다시 닫아 보는 간격(초) — 다음 걸음(4H 판이면
4 시간)까지 원장은 닫혔는데 거래소엔 남은 채로 두지 않는다."""
ADOPT_STOP_LOOKBACK = timedelta(hours=48)
"""거래소에 손절이 없는 포지션을 이어받을 때 원장의 마지막 계획을 믿는 시간 창."""
ADOPT_RETRY_S = 60.0
"""고아 포지션(이어받기 거부 · 원장 없는 보유)을 다시 이어받아 보는 간격(초)."""
MISMATCH_CONFIRM_S = float(os.environ.get("LIVE_MISMATCH_CONFIRM_S", str(SHARE_FRESH_S)))
"""감사가 본 "원장 ≠ 거래소" 갈림을 **다음 한 번으로 셀 수 있는** 최소 간격(초) — T1225.

🔴 2026-12-01 18:00 UTC 실계좌 SOL: 우리 신호 청산(시장가 9 계약)이 응답으로
"체결 · 남은 0" 을 받은 0.7 초 뒤에도 포지션 조회는 옛 값(9)을 돌려줬다. 걸음 안의
감사와 점검 루프의 감사(자물쇠 밖)가 0.6 초 간격으로 그 **같은 늦은 값**을 두 번 읽어
"두 번 연속" 이 됐고, 이어받기가 이미 닫은 포지션을 되읽어 진짜 청산 줄을 취소로
바꿨다. 횟수로만 세면 한 지연을 두 번 읽은 것이 독립된 두 관측이 된다.

값의 근거(추론 · 실측 하나): 체결 뒤 조회 지연 실측 0.7 초 이상(위) · 1 초(11-17 SUI).
주문 뒤 조회를 그대로 안 믿는 시간(`SHARE_FRESH_S` 30 초)과 같게 둔다. 점검 루프
간격(`PROBE_TICK` 60 초)보다 짧아 평소 확진(점검 두 바퀴)은 늦어지지 않는다.
환경변수 `LIVE_MISMATCH_CONFIRM_S` 로 바꾼다.
"""
STALE_READ_WINDOW_S = float(os.environ.get("LIVE_STALE_READ_WINDOW_S", "120"))
"""우리 이름의 청산 체결 뒤 **이 초 안에서만** "조회가 늦다" 로 보고 이어받기를 미룬다(T1225).

독립 검토 보완(12-07): 예전엔 쌍둥이 기록 창(`ADOPT_STOP_LOOKBACK` 48 시간) 내내 봐줘서, 그
사이 같은 방향 · 같은 크기의 진짜 고아가 생기면 끝내 이어받지 않았다(손절이 안 섬).

값의 근거(추론 · 실측 둘): 체결 뒤 조회 지연 실측 0.7 초(12-01 SOL) · 1 초(11-17 SUI) — 그
100 배 넘게. 이어받기는 `ADOPT_RETRY_S`(60 초)마다 다시 묻고 감사 확진은 `MISMATCH_CONFIRM_S`
(30 초) 뒤라, 120 초면 늦은 조회를 두 번 다시 봐준 뒤 진짜 고아를 이어받는다. 계좌 대조의
반영 중 유예(`FLIGHT_GRACE_S` 60 초)의 두 배. 환경변수 `LIVE_STALE_READ_WINDOW_S` 로 바꾼다.
"""
UNCOVERED_STOP_GRACE_S = float(os.environ.get("LIVE_UNCOVERED_STOP_GRACE_S", "240"))
"""계좌 대조가 **덮이지 않은 계약**(축 D)을 처음 본 뒤 이 초가 지나도 그대로면 그 종목 판이
원장의 계획 손절로 그 계약을 덮는다(`LiveRunner.cover_uncovered` · T1225 결정 1 ·
2026-12-07 사용자 "권장대로"). 덮기 손절이 덮던 계약이 다른 길로 사라졌을 때 그 손절을 거두기
전에도 같은 시간을 본다.

값의 근거(문서 · 추론 · 실측 아님): T1225 §5 결정 1 권장 (b) 의 "유예 = 축 D 연속 2 회(4 분)" —
대조 주기(120 초) 두 번. 그 안에 진입 직후 손절이 걸리기 전 몇 초 · 몫 손절 발동 뒤 원장 반영
(실측 13 ~ 53 초 · T1199) · 몫 청산 미룸(`SHARE_SHORT_DEFER_S` 120 초)이 끝나고, 손절 지킴이
(`_guard_stop` · 점검 60 초)가 네 번 돈다 — 그래도 안 덮이면 지킴이가 못 고치는 꼴이다.
횟수가 아니라 시간으로 센다(사람이 콘솔에서 대조를 더 돌려도 당겨지지 않게). 환경변수
`LIVE_UNCOVERED_STOP_GRACE_S`.
"""
UNCOVERED_STOP_LEG = 9
"""덮기 손절 · 그 최후 시장가의 멱등키 다리 번호 — 몫 손절(0)과 키가 달라, 몫 손절 지킴이 ·
몫 거두기(`same_share` 꼬리 비교)가 덮기 손절을 제 것으로 읽지도 거두지도 않는다."""
COVER_STOP_ROLE = "손절(남은 계약)"
"""덮기 손절의 주문 기록 역할 — 근거 매매의 원래 손절 행(`손절`)을 덮어쓰지 않게 따로 둔다. 발동한
덮기(`ao-{id}`)의 주인은 저장소가 역할과 무관하게 이 id 로 찾는다(`RunStore.stop_owners`)."""
COVER_CLOSE_ROLE = "청산(남은 계약)"
"""덮을 손절선이 이미 지나 시장가로 닫은 주문의 기록 역할."""
UNCOVERED_BLOWN_CLOSE = True
"""덮을 손절선을 가격이 **이미 지났을 때** 덮이지 않은 계약을 시장가로 닫나 (`_cover_blown`).

🔴 사용자 12-07 확정 — 기존 최후 수단과 같은 정책(몫 손절 지킴이의 `StopBlownError →
_panic_close_share` 를 원장에서 닫힌 남은 계약까지 넓힌 것 · 안전장치도 같은 수준 `_blown_amount`).
거짓이면 닫지 않고 `live_uncovered_stop_no_basis`(까닭 = 손절선이 이미 지났다)를 남긴다 — 그 갈래는
시험이 지킨다. 환경변수가 아니다(돈에 닿는 정책은 코드 · 커밋으로만 바꾼다)."""
SHARE_SHORT_DEFER_S = float(os.environ.get("LIVE_SHARE_SHORT_DEFER_S", "120"))
"""몫 청산 앞 — 거래소가 원장 몫 합보다 적게 보이는데(방금 진입 아님) 내 몫이 줄었다는 이름 있는
증거가 없으면 닫지 않고 미루는 **상한**(초 · T1225 결정 2 · 2026-12-07 사용자 "권장대로").

미루는 동안 내 몫 손절은 그대로 걸려 있고 `SHARE_STALE_RETRY_S`(10 초)마다 다시 닫아 본다
(띄엄띄엄 다시 읽기). 상한을 넘기면 예전 길(거래소 - 다른 몫 만큼만 닫기)로 가고
`live_share_exit_short_expired` 를 남긴다 — 그때 남는 계약은 계좌 대조의 덮기
(`UNCOVERED_STOP_GRACE_S`)가 원장 계획으로 덮는다.

값의 근거(추론 · 실측 하나): 적게 보이는 까닭으로 본 것은 "다른 몫 손절이 방금 발동했는데 원장이
그 몫을 아직 든다" 뿐이고, 그 반영이 거래소 체결 13 ~ 53 초 뒤였다(실계좌 11-28 ~ 12-05 · T1199
다섯 건). 그 두 배 남짓 · `STALE_READ_WINDOW_S` 와 같게 둔다. 환경변수 `LIVE_SHARE_SHORT_DEFER_S`.
"""


def foreign_stop_ids(stops: Sequence[dict[str, str]], key: str) -> list[str]:
    """이어받는 몫의 키가 **아닌** 조건부 손절 id — 콘솔 · 운영 스크립트로 건 것 (2026-10-01).

    Args:
        stops: 거래소에 걸린 조건부들(발동가 있는 것).
        key: 이어받는 몫의 손절 멱등키.

    Returns:
        우리 이름이 아닌 손절 id 들. 우리 몫 손절이 걸린 **뒤에** 거둔다 — 그 전엔 그것이
        유일한 보호다.

    Note:
        SAND 사고 뒤 운영 스크립트로 건 손절(`ops-…`)로 이어받으면 `_guard_stop` 이 우리 키로
        하나 더 걸어 손절이 둘이 된다. 둘을 두면 다음 재시작의 `adopt()` 가 "몫 여럿" 으로
        거부한다(T320) — 그래서 우리 것이 선 뒤 남의 것을 거둬 **정확히 하나**만 남긴다.
    """
    return [
        str(row["id"])
        for row in stops
        if row.get("id") and not same_share(str(row.get("text", "")), key)
    ]


def closes_side(row: Mapping[str, object], direction: Direction | None) -> bool:
    """끝난 주문 한 줄이 그 방향 포지션을 **닫는 쪽** 체결일 수 있나 (T599 · 2026-10-24).

    Args:
        row: `recent_orders` 한 줄 — `size` 는 Gate 처럼 매수 양수 · 매도 음수(세 어댑터 공통).
        direction: 닫히는 매매의 방향. 모르면 None.

    Returns:
        롱이면 매도(음수) · 숏이면 매수(양수) 줄이면 True. 방향을 모르거나 `size` 가 없거나 0 이거나
        못 읽으면 True(예전처럼 거르지 않는다).

    Note:
        🔴 10-23 SUSHI 숏: 체결 직후 조회 지연에 "가장 최근 체결" 로 물러선 청산가가 방금 낸 **진입
        체결**(매도 74 계약)이었다 — 진입가로 원장을 닫고 손절을 거둬 포지션이 4 시간 무방비였다.
        진입과 같은 방향 체결은 그 포지션을 닫을 수 없다.
    """
    if direction is None:
        return True
    try:
        size = Decimal(str(row.get("size") or "0"))
    except Exception:
        return True
    if size == 0:
        return True
    return (size < 0) if direction is Direction.LONG else (size > 0)


def _notice_closes(runner: object, before: int) -> None:
    """실현된 기록이 늘었으면 러너의 `on_closed` 를 부른다 — 걸음과 60초 프로브가 같이 쓴다.

    Args:
        runner: 러너(또는 대역).
        before: 견줄 기준(그 전의 `_closed_count`).

    Note:
        시장가 청산은 `_apply_exit` 이 체결을 기다렸고, 거래소 조건부 손절은 `reconcile` 이
        체결 뒤에 원장에 적는다 — 둘 다 이 시점에 지갑에 실현 손익이 들어와 있다.
        ⚠️ 훅이 던져도 여기서 삼킨다 — 예산 갱신은 다음 4h 경계가 어차피 한다.
        모듈 함수인 이유는 `_closed_count` 와 같다(껍데기 대역).
    """
    if _closed_count(runner) <= before:
        return
    hook = getattr(runner, "on_closed", None)
    try:
        if hook is not None:
            hook()
    except Exception as exc:
        log = getattr(runner, "_log", None)
        if log is not None:
            log.warning("on_closed_hook_failed", payload={"error": str(exc)[:120]})


def _closed_count(runner: object) -> int:
    """러너 원장에서 **실현된** 기록 수 — 전후를 견줘 방금 무엇이 닫혔는지 안다.

    Note:
        모듈 함수다 — `_one_step` 만 빌려 쓰는 껍데기 대역(`test_step_overlap`)에는 세션이 없다.
        그때 0. 취소·대기는 안 센다 — 지갑이 안 바뀌었는데 펀드를 다시 앵커할 이유가 없다
        (배포 전 검토 2026-09-22).
    """
    session = getattr(runner, "_session", None)
    ledger = getattr(session, "ledger", None)
    if ledger is None:
        return 0
    return sum(
        1 for r in ledger.records if r.opened_at is not None and r.outcome not in _NOT_REALISED
    )


class _Laps:
    """걸음 구간별 걸린 시간 — 줄 차례를 쥔 걸음이 **어디서** 시간을 썼나 (T1170).

    Note:
        🔴 2026-12-04 실서버: 앞 판이 차례를 받고 넘기기까지 8 초(`wait_s`)를 넘겨 뒤 판들이 늘
        시한을 다 기다렸는데, 걸음의 어느 대목(봉 받기 · 값 주입 · 판정 · 주문)이 긴지 기록이
        없었다. 재기만 한다 — 걸음의 순서 · 값은 건드리지 않는다.
    """

    def __init__(self) -> None:
        self._marks: list[tuple[str, float]] = [("", time.perf_counter())]
        self._hold = 0

    def mark(self, name: str, *, hold: bool = False) -> None:
        """구간 하나가 끝났다.

        Args:
            name: 방금 끝난 구간 이름.
            hold: 여기서 줄 차례를 받았다(T1199) — 쥔 시간(`held_ms`)을 이 자리부터 잰다.
        """
        self._marks.append((name, time.perf_counter()))
        if hold:
            self._hold = len(self._marks) - 1

    def payload(self) -> dict[str, object]:
        """기록에 실을 꼴.

        Returns:
            `held_ms`(차례를 받은 자리 ~ 마지막 구간 끝 · 받은 자리를 안 적었으면 처음부터) ·
            `stages`(구간별 ms — 준비 · 줄 기다림 `rank_wait` 까지 · 1 ms 못 되는 구간은 뺀다).
        """
        stages: dict[str, int] = {}
        for (_prev, before), (name, after) in pairwise(self._marks):
            took = round((after - before) * MS_PER_S)
            if took >= 1:
                stages[name] = stages.get(name, 0) + took
        held = round((self._marks[-1][1] - self._marks[self._hold][1]) * MS_PER_S)
        return {"held_ms": held, "stages": stages}


@dataclass(frozen=True, slots=True)
class _RankPlan:
    """걸음이 설 같은 봉 차례 줄 — 알린 때 정해 줄 설 때까지 그대로 쓴다 (T1199).

    Attributes:
        account: 줄을 나눠 쓰는 계좌 이름.
        key: 봉 열쇠(신호 봉 시작 · 조기 / 마감).
        symbol: 판 종목.
        rule: 선언(`same_bar_rank`).
        early: 조기 줄인가.
        start: 신호 봉 시작.
    """

    account: str
    key: str
    symbol: str
    rule: SameBarRank
    early: bool
    start: datetime


def _plain(value: object) -> object:
    """사건 기록(JSON)에 실을 수 있는 꼴로 — 값은 바꾸지 않고 적는 꼴만 바꾼다 (T832).

    Args:
        value: 판단한 자리가 본 값.

    Returns:
        불 · 정수 · 문자열 · None 은 그대로, 날짜는 ISO 문자열, 목록은 원소마다, 나머지(Decimal ·
        실수 등)는 문자열. 실수를 문자열로 적는 것은 가격이 지수 꼴 · 반올림으로 달라 보이지 않게다.
    """
    if value is None or isinstance(value, bool | int | str):
        return value
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, list | tuple | set | frozenset):
        return [_plain(item) for item in cast("Iterable[object]", value)]
    return str(value)


class LiveRunner:
    """웹소켓 봉으로 세션을 걸어간다.

    Note:
        ⚠️ **한 종목·한 진입 시간축**이다. 여러 종목은 러너를 여러 개 띄운다 — 하나에
        묶으면 한 종목의 봉 지연이 다른 종목 판정을 늦춘다.
    """

    _last_pnl_at: float = 0.0
    """마지막 회계 대조 시각 (monotonic) — `PNL_AUDIT_INTERVAL` 스로틀용."""
    _entry_spare: Decimal | None = None
    """마지막 `_usable_equity` 가 읽은 거래소 가용 — `_send` 가 증거금 맞춤(`fit_to_margin`)에 쓴다.
    None = 모른다(자르지 않는다 · 시험 대역처럼 `_usable_equity` 를 갈아 끼운 경우도 여기)."""
    _pnl_findings: list[dict[str, str]] | None = None
    """마지막 회계 대조 결과 — 스로틀 중에는 이 캐시를 돌려준다 (accounting_ok 유지)."""

    _adopt_refused: str | None = None
    """입양을 거부한 이유 — 감사가 이것을 **끈적한 발견**으로 올린다 (2026-08-25).

    GT ADA 고아(원장-무소유 116계약 · 손절 없음)가 화면 어디에도 안 보였다:
    `ledger_mismatch` 는 2연속 감사를 요구하는데 재시작이 streak 를 리셋했고, 원장
    기준으로 그리는 화면(펀드 표·RUN 목록)은 원장이 모르는 포지션을 정확히 못 그린다.
    거부 순간이 곧 확진이므로 streak 없이 즉시, 상태가 풀릴 때까지 계속 올린다.
    """

    _revived_open: frozenset[str] = frozenset()
    _unsent_open: frozenset[str] = frozenset()
    """되살아난 보유 기록 중 거래소에 포지션도 체결 조각도 없던 것 (T254 ③) — 감사 `unsent_open`."""
    _panic_unknown: frozenset[str] = frozenset()
    """닫아야 했는데 계약 수를 몰라 못 던진 몫 (T826) — 감사 `panic_share_unknown`.

    사용자 결정 2026-11-10: 거래소 포지션 크기로 추정해 던지는 폴백은 **두지 않고**(남의 몫을
    닫는다) 대신 경보를 띄운다. 감사 항목이 되면 화면 점검 줄과 웹 푸시가 같이 읽는다."""
    """클래스 기본값 —  로 조립하는 테스트 더블이 옛 경로를 그대로 타게 한다.
    실제 러너는 생성자가 원장을 보고 인스턴스 값으로 덮는다."""

    _log: structlog.stdlib.BoundLogger = _logger
    """클래스 기본값 — **생성자를 우회해 조립하는 테스트 더블**도 로그를 남긴다.

    실제 러너는 생성자가 판·종목·거래소를 묶은 로거로 덮고, `identify()` 가 판
    식별자까지 붙인다 (T76). 여기 기본값이 없으면 더블이 로그 한 줄에 터진다 —
    로깅이 실패해서 판정이 죽는 것은 본말전도다.
    """

    def __init__(
        self,
        session: Session,
        feed: LiveFeed,
        stream: CandleStream,
        quotes: QuoteAdapter,
        orders: BrokerAdapter,
        *,
        decision_frames: Iterable[Timeframe] = (),
    ) -> None:
        """러너를 만든다.

        Args:
            session: 판단·원장. **과거와 같은 세션 클래스**다.
            feed: 라이브 급전. `session.feed` 와 **같은 객체**여야 한다.
            stream: 웹소켓 캔들 스트림.
            quotes: 공개 조회 어댑터 — 봉 구멍을 메울 때 쓴다.
            orders: 주문 어댑터. **`OrderGateway` 가 준 것**이어야 한다 (절대 규칙 #0).
            decision_frames: 판정이 읽는 축(T313 · `decision_frames()`) — 늘 데우고 안
                내린다. 주면 그 밖의 축은 **보기용**이라 화면이 볼 때 싣고 안 보면 내린다.
                비면 예전처럼 급전의 축을 그대로 둔다.

        Raises:
            ValueError: `session.feed` 가 `feed` 와 다른 객체인 경우 · 몫 나눠 쓰기
                (`share_same_side`) 판에 몫 모드가 못 옮기는 선언이 있는 경우(`share_mode_faults`).

        Note:
            🔴 **같은 객체인지 확인한다.** 다르면 러너가 밀어 넣은 봉을 세션이 못 보고,
            세션은 영원히 시드만 보며 "새 봉이 없다"고 판단한다 — 예외 없이 아무 일도
            일어나지 않는 종류의 사고다.

            🔴 **몫 모드는 거래소 포지션 전체를 겨누는 길과 섞이면 안 된다** (T320). 몫 단위 주문
            (P3) · 대조 · 재시작 · 감사(P4) · 펀딩 · 수수료 · 화면(P5)은 몫을 안다. 지정가 진입 ·
            메이커 청산 · 재레버 · 반익은 모른다 — 그런 선언이 실린 판은 여기서 멈춘다.
            ⚠️ 몫 모드를 켜는 스위치는 매매법 선언(`share_same_side`)이다 — 실계좌 다리 선언은
            세션 · 펀드 재현과 사용자 결정 뒤에 따로 한다.
        """
        if session.feed is not feed:
            raise ValueError(
                "session.feed 와 러너의 feed 가 다른 객체다 — 러너가 밀어 넣은 봉을 "
                "세션이 못 본다. 예외가 안 나고 아무 일도 안 일어난다"
            )
        if any(book.share_same_side for book in session.playbooks):
            faults = share_mode_faults(session)
            if faults:
                raise ValueError(
                    "몫 나눠 쓰기(share_same_side) 판에 몫 모드가 못 옮기는 선언이 있다 — "
                    f"{', '.join(faults)}"
                )
        self._session = session
        self._feed = feed
        self._decision: frozenset[Timeframe] = frozenset(decision_frames)
        """판정 축 — 늘 데우고 안 내린다 (T313). 비면 보기용 축 싣기 · 내리기를 안 한다."""
        self._refresh_state: dict[Timeframe, tuple[int, float]] = {}
        """축 → (연속 실패 수, 다음 시도 monotonic) — 갱신 백오프 (T268 #5)."""
        self._stream = stream
        self._quotes = quotes
        self._orders = orders
        self.run_key = ""
        """판 식별자 (`live7c37a84d`) — API 가 러너를 만든 뒤 `identify()` 로 넣어 준다.

        🔴 **로그에 어느 판인지가 없으면 11개 중 누구의 오류인지 모른다**
        (사용자 지적 2026-08-28). `trace_id` 는 전 세션이 같아 구분에 못 쓴다.
        """
        self._log: structlog.stdlib.BoundLogger = _logger.bind(  # pyright: ignore[reportAttributeAccessIssue]
            market=session.instrument.market.value,
            symbol=session.instrument.symbol,
            book=session.playbook.attribution,
        )
        """이 러너의 로그 — 판을 가리키는 값이 **모든 줄에** 묶여 나간다.

        ⚠️ `run` 은 `identify()` 뒤에야 붙는다 (생성 시점에는 API 가 아직 안 정했다).
        """
        self.steps = 0
        """판정한 봉 수."""
        self.step_ms: deque[float] = deque(maxlen=STEP_WINDOW)
        """최근 걸음의 소요(ms) — 이벤트 루프를 얼마나 붙잡는지 (T265 눈금 · `step_stats`)."""
        self.backfilled = 0
        """REST 로 메운 봉 수 — **0 이 아니면 웹소켓이 끊겼던 것**이다."""
        self.orders = 0
        """보낸 주문 수."""
        self.last_probe: dict[str, object] | None = None
        """마지막 자동 점검 결과. 화면이 **누르기 전에도** 답을 볼 수 있게 한다."""
        self.findings: list[dict[str, str]] = []
        # 🔴 **보기용 축은 누가 볼 때만 데운다** (2026-08-29 요율 한도 사고).
        #    축 → 마지막으로 화면이 물어본 시각(monotonic).
        self._watched: dict[Timeframe, float] = {}
        """마지막 감사에서 나온 이상들. 화면이 그대로 보여 준다.

        🔴 비어 있는 것이 정상이다 — 하나라도 있으면 **판정을 믿으면 안 된다.**
        """
        self._ladder_pending: dict[str, int] = {}
        self.short_by: str | None = None
        """예산 합이 계좌를 **얼마나 넘었나** (사용자 신고 2026-08-21). 넉넉하면 None.

        ⭐ 막기만 하면 사람이 얼마를 줄여야 할지 모른다 — 예산 문(`sizing_of`)이 필요
        금액을 말하는 것과 같은 이유다.
        """
        self.dry: dict[str, str] | None = None
        """호가가 **말랐을 때** 그 사실 (사용자 제안 2026-08-20). 멀쩡하면 None.

        ⭐ 화면이 이 값으로 배너를 그리고, 나갈 값을 사람에게 계산해 보여 준다 —
        기계가 정할 값이 아니다 (실측: 던졌으면 -420, 기다렸더니 -74).
        """
        self._stepping = asyncio.Lock()
        """걸음이 **겹쳐 돌지 못하게** (사용자 신고 2026-08-21).

        🔴 `_one_step` 은 두 곳에서 불린다 — 방아쇠(1초마다)와 스트림(봉마다). 안에서
        네트워크를 여러 번 기다리므로 한쪽이 도는 중에 다른 쪽이 들어왔고, 우편함의
        대기 목록을 **둘이 같이 읽어** 사다리가 두 번 나갔다.

        ⚠️ 실측: 진입 다리 114개 중 **10개**가 겹쳤고, 그중 넷은 간격이 **0~1ms** 였다.
        """
        self._arming = asyncio.Lock()
        """손절 무장이 **겹쳐 돌지 못하게** (2026-08-31).

        🔴 `_guard_stop` 도 이제 두 곳에서 불린다 — 걸음과 점검 루프(30초). `stops_for`
        는 *목록 → 취소 → 등록* 이라 둘이 겹치면 **둘 다 옛 손절을 보고 둘 다 등록**해
        조건부가 두 개 남거나, 취소와 등록 사이의 빈틈이 겹쳐 늘어난다.

        ⚠️ **기다리지 않고 건너뛴다** (`_stepping` 과 같은 규칙). 무장은 30초 뒤에
        어차피 다시 확인하고, 줄을 세우면 옛 값으로 뒤늦게 거는 일이 생긴다.
        """
        self.swept: list[str] = []
        """판을 띄우며 **치운 잔재** — 조용히 지우지 않기 위한 기록 (2026-08-21).

        🔴 주인 없는 조건부는 새 포지션을 통째로 닫으므로 시작할 때 묻지 않고 거둔다.
        그러면 사람이 나중에 *"내 손절 어디 갔지"* 라고 물을 수 있으므로, **무엇을
        치웠는지**가 판 상세에 남아야 한다 (절대 규칙 #8).
        """

        self.overlaps = 0
        """겹쳐 들어와 **건너뛴** 걸음 수 (§1-0s).

        ⭐ 0 이 아닌 것 자체는 정상이다 — 두 루프가 같은 함수를 쓰는 설계의 결과다.
        급증하면 **걸음이 너무 오래 걸린다**는 뜻이므로 그때 봐야 한다.
        """
        self._exit_retry: dict[str, TradeRecord] = {}
        """막힌 몫 청산 — 다음 걸음에 다시 닫는다(2026-09-30 SAND 사고 · `_retry_share_exits`)."""
        self._exit_failed: list[TradeRecord] | None = None
        """이번 `_apply_exit`(몫 판)에서 **거래소로 못 옮긴 몫들** — 걸음이 그 몫만 보유로
        되돌린다(T852). None 이면 아직 안 돌았다(던진 경우 포함 — 그때는 전부를 본다)."""
        self._exit_tries: dict[str, int] = {}
        """몫 청산을 미룬 횟수 — `SHARE_EXIT_RETRIES` 를 넘으면 손절만 두고 사람에게 넘긴다."""
        self._exit_due: dict[str, float] = {}
        """늦은 포지션 조회 때문에 미룬 몫 청산 → 다시 닫아 볼 monotonic 시각. 감시 루프가
        `SHARE_STALE_RETRY_S` 뒤에 다시 닫는다(`_retry_stale_share_exits` · 2026-11-17 SUI)."""
        self._exit_stale_seen: set[str] = set()
        """늦은 조회로 한 번 미룬 몫 — 진입 시각 기억이 없을 때(재시작 직후) 끝없이 미루지 않게."""
        self._entry_sent_mono: float | None = None
        """진입 · 불타기 주문을 마지막으로 보낸 monotonic 시각 — `SHARE_FRESH_S` 동안은 포지션
        조회가 그 체결을 아직 못 봤을 수 있다고 본다."""
        self._add_retry_at: float | None = None
        """일시적 까닭으로 미룬 불타기를 감시 루프가 다시 실어 볼 monotonic 시각 — 없으면 None
        (`_defer_add` · `_retry_deferred_adds`)."""
        self._lock_retry_at: float | None = None
        """못 끝낸 시장 일부 확정(T1060)을 감시 루프가 다시 내 볼 monotonic 시각 — 없으면 None
        (`_defer_lock` · `_retry_deferred_locks`)."""
        self._lock_tries: dict[tuple[str, int], int] = {}
        """시장 일부 확정 주문이 체결 0 으로 끝난 횟수(매매별) — 한도면 원장을 되돌린다."""
        self._lock_sent_mono: dict[tuple[str, int], float] = {}
        """시장 일부 확정 주문을 보낸 monotonic 시각(매매별) — `SHARE_FRESH_S` 안이면 이력에 아직
        없을 수 있어 다시 보내지 않는다(규칙 #6)."""
        self._share_stop_ids: dict[str, str] = {}
        """몫 모드(T320 P3)에서 몫(매매 id)마다 걸린 조건부 손절 id — 발동 기록을 몫에 잇는 열쇠."""
        self._share_misses: dict[str, int] = {}
        """몫 모드에서 몫마다 **연속** 손절 실패 수 — 멀쩡한 몫의 성공이 다른 몫의 실패를 지우지
        않게 따로 센다 (`stop_misses` 는 그중 최댓값을 보인다)."""
        self._share_mismatch = ""
        """몫 모드 대조(T320 P4)가 **어느 몫이 나갔는지 못 가른** 사정 — 비면 갈림 없음. 감사가
        `share_mismatch` 로 올리고, 그 판은 새 진입을 안 받는다(D2 · 추정하지 않는다)."""
        self._share_size_first: float | None = None
        """감사가 "거래소 계약 수 ≠ 몫 합" 을 처음 본 monotonic 시각 — 그 어긋남이
        `ZERO_CONFIRM_SECONDS` 넘게 이어지면 올린다(T852 C9). 맞으면 None."""
        self._share_size_streak = 0
        """위 어긋남의 단계 — 0 맞음 · 1 처음 봄 · 2 이어짐(올린다)."""
        self._zero_seen_at: datetime | None = None
        """대조가 거래소 포지션 0 을 처음 본 시각 — 이름 없는 체결로 닫기 전 `ZERO_CONFIRM_SECONDS`
        를 센다(T599). 0 이 아닌 크기를 읽거나 원장을 닫으면 None."""
        self._stop_id: str = ""
        """지금 걸려 있는 **조건부 주문 id** (사용자 신고 2026-08-20).

        🔴 조건부가 발동하면 Gate 가 `ao-{id}` 라는 이름으로 주문을 만든다. 그 이름에는
        **우리 매매 id 가 없어서**, 이 값을 안 적어 두면 콘솔이 손절 체결을 매매에
        영영 못 잇는다 — 실측: 화면이 *"RUN 미상 · 배율 — · 수익률 —"* 로 떴다.

        ⭐ **추정이 아니라 정확한 열쇠다.** 시각·종목으로 맞추는 방법도 있지만 그것은
        틀릴 여지가 있고, id 는 하나뿐이다.
        """
        self._armed_for = ""
        """**손절을 걸어 본 매매** — 아직 안 걸어 본 매매를 무방비로 외치지 않는다.

        🔴 사용자 신고 2026-08-20: *"실제 손절 주문이 발행되기 전에 바로 뜨네. 그래서
        얼럿 알림이 먼저 와."* 맞다. 감사는 걸음과 **따로 도는 타이머**(`_keep_probing`)
        에서도 돌아서, 체결과 `_arm` 사이에 끼어들면 *"포지션이 있는데 조건부가 0건"*
        을 본다 — **사실이지만 정상적인 무장 중**이다.

        ⇒ *"걸 기회가 있었는데도 없다"* 만 무방비로 센다. `_guard_stop` 이 이 매매에
          대해 한 번이라도 돌면 여기에 id 가 박히고, 그 뒤의 0건은 진짜다.

        ⚠️ **시계로 재지 않는다.** *"몇 초 지났으면"* 은 근거 없는 상수이고, 느린 날에는
        거짓 경보가 그대로 난다. 기준은 시간이 아니라 **기회**다.
        """
        self.shadow = False
        """배포 전 그림자 판인가(T1180) — 참이면 처음부터 관찰 전용이고 막힌 후보 · 냈을
        진입을 자기 DB · 사건으로 남긴다. 띄우는 쪽(`apps/api/walkforward._live_start`)이
        세운다."""
        self.observe_only = False
        """**주문을 한 건도 안 낸다** — 판정만 돌린다 (2026-08-19 · 토큰화 주식).

        🔴 **조회 거래소와 주문 거래소가 다른 데서 생긴 상태다.** SNDK·SKHY 는 라이브
        API 에 있고 testnet 에는 없다 — 봉도 오고 박스도 서고 방아쇠도 켜지는데
        주문만 못 낸다.

        ⇒ 막는 대신 **판정을 돌려 보고 주문만 뺀다.** 그 자리가 어떻게 생겼는지는
        볼 수 있고, 못 보는 것은 체결·슬리피지·손절 발동이다.

        ⛔ **이 판의 성적을 실주문 판과 한 표에 올리지 않는다.** 여기 손익은 **원장의
        모형**이고, 체결 실패도 슬리피지도 없다 — 2026-08-19 에 거짓말한 것이 정확히
        그 모형이다. 나란히 놓으면 *"안 낸 주문이 잘 됐다"* 가 성적이 된다.
        """

        self._stopped_at: dict[str, Decimal] = {}
        """손절을 건 시점의 **채워진 비중** — 늘면 다시 건다 (T19).

        🔴 다리1 만 덮는 손절은 **조용히** 절반을 무방비로 둔다. 포지션도 있고 손절도
        있어서 화면상 정상으로 보인다.
        """

        self._halved: set[str] = set()
        """신호 반익을 **거래소에서도** 처리한 매매들 (2026-08-19 사고 ③-b).

        🔴 **원장만 반익하고 있었다.** 전환 신호가 뜨면 원장은 절반을 덜었다고 적는데,
        거래소에는 아무 주문도 안 나가고 1차 익절 지정가가 계획가에 그대로 걸려 있었다 —
        가격은 거기 가지 않으므로 **포지션은 전량 그대로**였다.

        ⚠️ 한 번만 한다. 걸음마다 물으면 같은 반익으로 계속 던다.
        """
        """익절을 **못 건** 매매들 → 체결 수량. 매 걸음 다시 시도한다.

        🔴 안 남기면 영영 안 걸린다 — `_sent` 가 이미 보냈다고 기억하기 때문이다.
        """
        self.stop_misses = 0
        """손절을 **연속으로** 못 건 횟수. `STOP_GUARD_LIMIT` 에 닿으면 던진다.

        ⚠️ 한 번이라도 성공하면 0 으로 돌아간다 — 누적이 아니라 **연속**이다.
        """
        self._restarts = 0
        """스트림이 끝나 **러너가 새로 붙은** 횟수 (스트림 내부 재연결과 별개다)."""
        self.failures = 0
        """판정이 터진 횟수. 🔴 0 이 아니면 그만큼의 봉이 **판정 없이 지나갔다**."""
        self._noted_skip: str | None = None
        """`event_logs` 에 마지막으로 남긴 건너뜀 사유 — 같은 사유를 되풀이해 적지 않는다."""
        self.last_error = ""
        """마지막 실패 문구 — 화면이 그대로 보여 준다.

        🔴 사용자 요구 2026-08-18: *"주문이 안들어가는 오류 발생, 주문 실패 시 이걸
        사용자가 알 수 있어야 해."* 로그에만 있으면 아무도 안 본다.
        """
        self._refreshed: dict[Timeframe, float] = {}
        # ⭐ 진행 중 봉 캐시 — `{축: (조회 시각, 봉)}`. **급전과 별개로 둔다**:
        #    여기 값이 급전으로 새어 들어가면 판정이 미마감 봉을 보게 된다.
        self._forming: dict[Timeframe, tuple[float, Candle | None]] = {}
        """축마다 마지막으로 거래소에 물어본 시각 (`monotonic`).

        ⚠️ 벽시계가 아니라 단조 시계다 — 시스템 시각이 뒤로 가면 TTL 이 영원히 안 풀린다.
        """
        # 🔴 교정 원장(T185)의 잡음 거르개 — 조건부 손절은 걸음마다 재장착되므로
        #    같은 상태를 다시 적지 않는다. 프로세스가 살아 있는 동안만 유효하고,
        #    재기동하면 첫 걸음에 한 번 더 적힌다 (그 정도 중복은 분석에서 지운다).
        self._calibrated: dict[tuple[str, str], str] = {}
        # T832 — **같은 내용을 DB 에 다시 쓰지 않는다.** 마지막에 쓴 원장 · 주문 행을 기억해 두고
        #    같으면 건너뛴다(프로세스 수명 · 재기동하면 첫 번에 다시 쓴다). 자물쇠는 쓰기 순서와
        #    기억 순서를 같게 한다 — 두 태스크가 겹쳐 쓰면 DB 에 남은 것과 기억이 갈릴 수 있다.
        self._persisted: tuple[TradeRecord, ...] | None = None
        self._persisted_at: float = 0.0
        self._persisting = asyncio.Lock()
        self._order_noted: dict[tuple[str, str], tuple[str, str, str, Decimal | None, str]] = {}
        self._order_noting = asyncio.Lock()
        self._funding_seen: str = ""
        self.placed: dict[str, dict[str, str]] = {}
        """매매 id → 거래소 주문의 흔적 `{order_id, status, contracts}`.

        🔴 **원장에 보유중인데 여기 없으면 유령 포지션이다** (사용자 발견 2026-08-18):

        > *"포지션 증거금에 돈이 안들어가 있는데, 어떻게 주문이 체결된거야???"*

        맞는 의심이었다. 거래소에 물어보니 포지션 0 · 증거금 0 · 미결 0 인데 화면은
        `보유중 롱 64,182` 였다. **원장은 판정만으로 보유를 적고**(`Session.step`),
        주문 전송은 러너가 **따로** 한다 — 전송이 실패해도 원장의 보유는 남는다.

        ⇒ 그래서 전송 결과를 매매별로 남긴다. 화면이 이 값을 나란히 보여 주면
          *"내쪽에서만 체결됐다"* 를 **눈으로** 잡을 수 있다 (§1-0s 관측 규약).

        ⛔ 이것으로 원장을 고치지 않는다 — 고치는 것은 T14 다. 여기서 원장을 되돌리면
          결정론 코어가 거래소 응답에 따라 달라진다 (절대 규칙 #5).
        """
        self._sent: set[str] = set()
        """이미 주문을 보낸 계획 id 들 — **중복 주문을 막는 마지막 방어선**이다.

        ⚠️ 멱등키가 서버 쪽 방어이고 이것이 우리 쪽이다. 둘 다 있어야 하는 이유는
        Gate 가 같은 `text` 를 거부하는지 확인되지 않았기 때문이다.
        """
        self._revived_open: frozenset[str] = frozenset(
            item.trade_id for item in session.ledger.records if item.outcome is Outcome.OPEN
        )
        """러너가 태어날 때 **이미 열려 있던** 매매 — 진입을 다시 보내면 안 된다 (2026-08-25).

        🔴 실측 사고: `_sent` 는 프로세스마다 빈 집합으로 시작하는데, 시장가로 들어간
        기록은 `entry_fills` 가 비어 있어 되살아난 판의 **첫 걸음마다 진입이 또 나갔다** —
        재시작이 잦았던 날 Gate BTC 가 원장 67계약 vs 거래소 333계약이 됐다.
        멱등키도 못 막는다: 재전송은 revision 이 같아도 **다른 프로세스**라 서버가
        같은 text 를 거부하지 않았다.

        ⇒ 여기 있는 매매는 `_place` 가 진입 대신 **보호만** 건다 (`_protect`).
          손절·익절을 다시 거는 길은 그대로 산다 — 막는 것은 진입 다리 하나다.
        """
        # 🔴 **회계 대조 위상 스태거** (§1 · 2026-09-01) — 6종 러너가 동시에 부팅하면
        #    첫 `pnl_audit` 가 한꺼번에 터져 `income`+`allOrders` 버스트가 난다. 첫
        #    대조를 종목 해시(0~90초)만큼 미뤄 부하를 퍼뜨린다. `_pnl_findings=[]` 로
        #    두면 그 사이 accounting_ok 는 참(=아직 안 갈림)으로 안전하게 유지된다.
        self._last_pnl_at = time.monotonic() - PNL_AUDIT_INTERVAL
        self._pnl_findings = []
        self._last_funding_at = 0.0
        self._funding_rows_seen: set[str] = set()
        self._resized_at: dict[str, int] = {}
        self._maker_exit: dict[str, tuple[int, int]] = {}
        """메이커 청산 대기표 — 매매 id → (건 봉 순번, 계약 수) (T126 · 1.1.0).

        🔴 **여기 든 것은 반드시 나가야 한다.** `_expire_maker_exit` 가 매 걸음 돌며
        `maker_exit_bars` 봉이 지나면 시장가로 마무리한다. 이 표가 비지 않으면
        청산 신호가 뜬 포지션이 조용히 남아 있다는 뜻이다.
        """
        self._ref_regime_at: datetime | None = None
        """기준(BTC) 레짐을 마지막으로 계산한 4h 마감봉 ts (T66-e F1 · 봉당 1회)."""
        self._warm_pending = True
        """판 시작 몫(T811)을 아직 안 넣었다 — 첫 국면값 주입 때 한 번만."""
        self._early_step = False
        """이번 걸음이 봉 사이 조기 진입 걸음인가 (T814)."""
        self.early_steps = 0
        """정해진 분에 돈 조기 판정 수 (T814 · E1 이 센다 · 선언 판에서 0 이면 배선이 죽었다)."""
        self._sub_at: datetime | None = None
        """이번 봉 사이 걸음이 볼 짧은 축 봉의 마감 시각 (T973 · 그 봉을 받았을 때만)."""
        self.sub_steps = 0
        """짧은 축 다리의 봉 사이 판정이 돈 수 (T973 · 그런 판에서 0 이면 배선이 죽었다)."""
        self._exit_backoff: dict[str, float] = {}
        """매매 → 청산 재시도를 미룰 monotonic 시각 (T815 C1 · 거부 뒤 `EXIT_RETRY_BACKOFF_S`)."""
        self._share_tp_seen: set[str] = set()
        """익절 지정가를 걸었거나 걸린 것을 본 몫 — "걸려 있다 사라짐" 과 "한 번도 안 걸림" 을
        가른다 (T826 A1 · `_touch_wait_reason`). 기억만 한다 — 재기동 뒤 첫 점검이 다시 채운다."""
        self._share_tp_placed: dict[str, str] = {}
        """몫 → 우리가 마지막으로 **성공적으로 건** 익절 지정가의 거래소 주문 번호 (T833).
        걸린 주문 목록이 방금 건 주문을 아직 안 보여 줄 때 번호로 직접 물어 두 번 걸지 않는다
        (`_ensure_share_target`). 기억만 한다 — 재기동 뒤에는 목록이 이미 따라잡았다."""
        self._share_tp_done: dict[str, int] = {}
        """몫 → 주문을 거두며 확인한 **익절 지정가 체결 계약 수** (T831) — 그만큼은 시장가로 또
        팔지 않는다(`_apply_exit_share` · `_panic_close_share`)."""
        self._withdraw_retry: dict[str, tuple[TradeRecord, int]] = {}
        """닫힌 몫인데 주문을 다 못 거둔 것 → (기록, 시도 수) — 점검 루프가 다시 거둔다 (T831)."""
        """매매별 마지막 재레버 봉 순번 (0.8.0) — 같은 봉에 두 번 조정하지 않는다."""
        self._spec: dict[str, str] | None = None
        self._bars_at_step = 0
        """마지막 판정 때 진입 축 마감 봉이 몇 개였나 (T15-4).

        🔴 **`steps` 만으로는 정지를 못 잡는다.** 0 인 것이 *"아직 봉이 안 왔다"* 인지
        *"봉은 왔는데 판정이 안 돈다"* 인지 구별되지 않는데, 후자가 실제로 있었다
        (전진 축 불일치 — 예외도 로그도 안 났고 증상은 이 숫자뿐이었다).
        """

        self._run_key = ""
        """주문 이름에 넣는 판 표식 (T18 ⑤). 비면 옛 형식으로 나간다."""

        self.guards: dict[str, dict[str, str]] = {}
        """안전장치가 **실제로 발동한 기록** — `{이름: {횟수, 마지막, 무엇}}`.

        🔴 **안 도는 안전장치는 없는 것과 같다.** 이 프로젝트의 방어선은 전부 코드와
        테스트로만 증명돼 있고, 실전에서 한 번도 발동한 적이 없다:

        ```
        panic_close    손절을 3번 연속 못 걸면 시장가로 던진다
        geometry       이익이 날 수 없는 계획의 주문을 막는다
        adopt          판이 죽어도 거래소 포지션을 원장으로 되읽는다
        reconcile      거래소가 먼저 닫으면 30초 안에 원장도 닫는다
        margin_share   다른 판이 지갑을 쓰면 예산을 줄인다
        liquidation    강제청산을 손절과 갈라 센다
        ```

        ⛔ **"테스트가 통과했으니 된다" 로 넘어가지 않는다.** 오늘 나온 결함 넷 중
        단위 테스트가 잡은 것은 0개였다 — 전부 조립에서만 드러났다 (T15-5).

        ⚠️ **0 인 것이 나쁘다는 뜻은 아니다.** 발동할 일이 없었다는 뜻일 수도 있다.
        구별하는 것은 사람이며, 이 표는 그 판단의 재료다 (§1-0s 관측 규약).
        """

        self.leverage_ok = False
        """거래소 배율이 **원장과 같다고 확인됐나** (2026-08-20 사고 ⓔ).

        🔴 **이것이 거짓이면 계약 수 계산이 통째로 틀린다.** 원장이 20배로 명목을 잡고
        거래소가 3배로 증거금을 떼면 필요 증거금이 **6.7배**가 된다 — 실측:

        ```
        예산 138.14 x 다리 0.5 = 69.07  →  20배 명목 1381.4
        Gate 실제 배율 3       →  증거금 460.5
        거절: INSUFFICIENT_AVAILABLE margin 461.36 while available 24.39
        ```

        ⚠️ 그리고 **주문이 통과했다면 더 나빴다** — 원장은 20배 손익을 적는데 실제는
        3배라, 자가 점검의 `원장 +94.26 vs 거래소 -10.19` 가 그 모습이다.
        """

        self.peers: Callable[[], int] = lambda: 0
        """같은 계좌에서 **함께 도는 다른 판의 수** — API 가 꽂는다 (2026-08-20 ⓓ).

        🔴 **판마다 원장이 계좌 전체를 자기 것으로 여긴다** (`seed_cash` = 계좌 총액).
        그래서 판이 둘이면 둘 다 *"원장 981 vs 계정 895"* 라고 외치는데, 둘 다
        맞는 말이 아니다 — 나눌 근거가 없을 뿐이다.

        ⚠️ 값이 아니라 **함수**다. 판은 러너가 도는 동안에도 뜨고 죽으므로, 시작할 때
        센 숫자를 들고 있으면 곧 낡는다.
        """

        self.on_closed: Callable[[], None] = lambda: None
        """걸음이 **기록을 닫았을 때** 부른다 — API 가 꽂는다 (2026-09-22 · 사용자 지적).

        🔴 펀드 멤버의 사이징 예산(총자본 ÷ 자리)은 펀드 틱에서만 갱신되고, 틱은 4h 경계였다.
        경계 봉에서 익절이 나면 그 실현 손익은 틱이 지갑을 읽은 **뒤에** 들어와 다음 틱(4시간
        뒤)에야
        크기에 반영됐다. 이 훅으로 펀드가 "닫혔다" 를 알고 잠시 뒤 한 번 더 앵커한다 — 러너는
        펀드를 모른다(상위 계층의 일).

        ⚠️ 실패해도 걸음을 막지 않는다 — 예산 갱신은 다음 4h 경계가 어차피 한다.
        """

        self.account_settled: Callable[[], bool] = lambda: True
        """같은 계좌 판들의 원장 합을 **믿어도 되는가** — API 가 꽂는다 (T293).

        🔴 펀드를 기다리는 멤버의 원장은 아직 격리 전이라 저마다 계좌 전액을 자기 것으로 센다.
        재기동 직후 실측: *"판 11개 원장 합 4101.46 > 계정 372.86"* = 11 x 계좌. 그 합으로
        `wallet_drift` 를 외치면 거짓 경보다 — 하나라도 기다리는 중이면 거짓을 돌려준다.
        """

        self._stack_deferred: dict[str, tuple[TradeRecord, int]] = {}
        """펀드를 기다리느라 **미뤄 둔 겹침 검사** — 매매 id → (기록, 거래소 계약 수) (T293)."""

        self.account_modelled: Callable[[], Decimal | None] = lambda: None
        """같은 계좌 판들의 **원장 평가액 합** — API 가 꽂는다 (2026-08-30).

        🔴 이것이 `wallet_unattributable` 을 **살아 있는 검사로 되돌린다.** 판이 여럿일
        때 감사는 *"가를 수 없다"* 며 손을 놓았는데, 그 사이 원장-사실 대조가 **몇 달째
        한 번도 안 돌았다** — 경고가 매 걸음 떠서 아무도 안 보는 상태였다.

        가를 수 없는 것은 **판 하나의 몫**이지 **합계**가 아니다. 판마다 예산
        (`margin_budget`)이 따로 있으므로 합은 계정 총액과 맞아야 한다:

            계정 총액(쓸 수 있는 돈 + 잡힌 증거금)  ==  Σ 판별 원장 평가액

        ⚠️ 합을 못 낼 때만(`None`) 예전처럼 "가를 수 없다" 로 물러선다.
        """

        self.squeezed: dict[str, str] | None = None
        """다른 판이 지갑을 쓰고 있어 **예산보다 적게** 주문한 흔적 (ㄷ).

        🔴 **화면이 이 사실을 말해야 한다.** 선착순은 규칙이지만, 말하지 않으면 사람은
        *"왜 주문이 작아졌지"* 를 전략 문제로 오해한다 (§1-0s 관측 규약).
        """

        self._store: RunStore | None = None
        """판 저장소 (T16 ②). 없으면 원장이 이 프로세스와 함께 죽는다."""

        self._run_id: uuid.UUID | None = None
        self._pending_json: str | None = None
        """마지막으로 저장한 대기 계획(JSON 문자열) — 같으면 다시 안 쓴다 (T218)."""
        self._early_saved: tuple[str, ...] = ()
        """마지막으로 저장한 조기 진입 표식 — 같으면 다시 안 쓴다 (T852 S4)."""
        self._funnel_saved: dict[str, int] = {}
        """DB 에 이미 더한 깔때기 값 — 이번 세션 기준 (T445). 걸음마다 늘어난 만큼만 더한다."""
        self._blocked_noted = 0
        """`event_logs` 로 옮긴 막힌 후보의 마지막 일련번호 (T562 · `Session.blocked_since`)."""
        self._born_at = datetime.now(UTC)
        """이 러너가 선 시각(UTC) — 막힌 후보 기록에 싣는다(T562). `awaiting_fund` 는 기동(배포 ·
        재기동) 직후 펀드가 붙기 전에만 정상이라, live-check 가 이 값과 견준다."""

    def use_store(self, store: RunStore | None, run_id: uuid.UUID, key: str = "") -> None:
        """판 저장소를 붙인다 (T16 ②).

        Args:
            store: 저장소. None 이면 안 쓴다.
            run_id: 이 러너가 속한 판.
            key: 판의 짧은 id — **주문 이름에 들어가는 표식**이다 (T18 ⑤).

        Note:
            🔴 **생성자가 아니라 여기서 받는다.** 러너는 `orchestration/` 이고 저장소도
            같은 층이지만, 러너를 세우는 시점에는 아직 판이 안 열려 있다 — 판을 여는
            것은 API 의 일이고 그 결과가 `run_id` 다.
        """
        self._store = store
        self._run_id = run_id
        # 판이 바뀌면 "이미 썼다" 는 기억도 버린다 (T832) — 새 판 밑에는 아직 아무것도 없다.
        self._persisted = None
        self._order_noted = {}
        # ⭐ **주문 이름에 들어가는 표식** (T18 ⑤). DB id 가 아니라 사람이 쓰는 짧은
        #    id 다 — 거래소 콘솔에서 눈으로 판을 가르는 것이 목적이므로.
        self._run_key = key

    async def _persist_pending(self) -> None:
        """대기 중 진입 계획을 `wf_runs.meta_json` 에 남긴다 (T218).

        Note:
            🔴 세션의 `_waiting` 은 메모리에만 있었다 — 그래서 재시작하면 거래소에 걸린 진입
            지정가가 주인을 잃고 좀비로 거둬졌다. 걸음마다 스냅샷을 비교해 **바뀐 때만** 쓴다.

            ⚠️ 실패해도 걸음을 막지 않는다 (규칙 #8-1) — 경고만 남기고 다음 걸음에 다시 쓴다.
        """
        if self._store is None or self._run_id is None or self.observe_only:
            return
        filler = self._session.filler
        if not isinstance(filler, LiveFiller):
            return
        try:
            snap = pending_mod.snapshot(self._session, filler)
            payload = None if snap is None else pending_mod.to_json(snap)
            encoded: str | None = None if payload is None else json.dumps(payload, sort_keys=True)
            if encoded == self._pending_json:
                return
            await self._store.put_meta(self._run_id, pending_mod.META_KEY, payload)
            self._pending_json = encoded
        except Exception as exc:
            self._log.warning("live_pending_persist_failed", payload={"error": str(exc)[:160]})

    async def _persist_early(self) -> None:
        """조기 진입 표식(`Session.early_ids`)을 판 메타에 남긴다 — 바뀐 때만 (T852 S4).

        Note:
            🔴 표식은 세션 메모리에만 있었다. 조기 진입(:30) 뒤 그 봉이 닫히기 전에 판이 다시 뜨면
            표식이 사라져, 그 매매를 **진입 전에 닫힌 봉**으로 손절 판정했다 — 조기 진입은 부분
            봉의 저가에 손절을 두므로 앞 봉 몸통은 그 아래에 있기 마련이고, 가격이 손절에 닿지도
            않았는데 다음 걸음에 손절로 나간다(연구 판에서 그 결함으로 조기 63 건 중 59 건이
            그렇게 나갔다 · T345). 대기 진입 계획(T218)과 같은 길로 남기고 되살린다.

            빈 목록에서 빈 목록으로는 쓰지 않는다(조기 진입 선언이 없는 판은 호출 0).
            ⚠️ 실패해도 걸음을 막지 않는다 (규칙 #8-1) — 다음 걸음에 다시 쓴다.
        """
        if self._store is None or self._run_id is None or self.observe_only:
            return
        ids = cast("set[str] | None", getattr(self._session, "early_ids", None))
        if ids is None:
            return
        now = tuple(sorted(ids))
        if now == cast("tuple[str, ...]", self.__dict__.get("_early_saved", ())):
            return
        try:
            await self._store.put_meta(self._run_id, EARLY_META_KEY, list(now))
            self._early_saved = now
        except Exception as exc:
            self._log.warning("live_early_persist_failed", payload={"error": str(exc)[:160]})

    async def _persist_funnel(self) -> None:
        """세션 깔때기(후보 · 막힘 · 문 · 진입)를 판 메타 `funnel` 에 증분으로 더한다 (T445).

        Note:
            사용자 2026-10-09 "왜 지금 진입을 안 했지?" — 깔때기는 메모리에만 있어 재배포 때마다
            사라졌고, 라이브 매매 분석기(T444)가 "후보 → 막힘 → 진입" 표를 못 채웠다. 걸음마다
            지난 저장 뒤 늘어난 만큼만 더하므로 재기동을 넘어 판이 열린 뒤 전체 누적이 DB 에 남는다.
            ⚠️ 실패해도 걸음을 막지 않는다 (규칙 #8-1) — 기록은 리스크 감소 행동이 아니다.
        """
        if self._store is None or self._run_id is None:
            return
        delta = funnel_delta(self._session.funnel, self._funnel_saved)
        if not delta:
            return
        try:
            await self._store.add_meta_counts(
                self._run_id, "funnel", delta, stamp=datetime.now(UTC).isoformat()
            )
            self._funnel_saved = dict(self._session.funnel)
        except Exception as exc:
            self._log.warning("live_funnel_persist_failed", payload={"error": str(exc)[:160]})

    async def _note_close_basis(
        self, trade: TradeRecord, *, path: str, basis: Mapping[str, object]
    ) -> None:
        """원장을 닫은(또는 시장가로 던진) 까닭 한 건을 `event_logs` 에 **추가만** 한다 (T832).

        Args:
            trade: 그 매매의 지금 기록(닫혔으면 닫힌 기록).
            path: 어느 길이었나 — `reconcile` · `reconcile_share` · `target_touch` · `stop_missed`.
            basis: 그 판단에 쓴 사실. 값은 여기서 만들지 않는다 — 판단한 자리가 본 것 그대로다.

        Note:
            2026-11-11 H_USDT 청산을 되짚을 때 "거래소 0 을 언제 봤고 얼마나 기다렸나 · 청산가를
            어느 체결에서 읽었나" 가 앱 로그에만 있었다. 앱 로그는 배포가 컨테이너를 갈면 사라진다.

            ⛔ 실패해도 던지지 않는다 — 이 기록은 청산이 **끝난 뒤** 남기는 것이고, 못 남겼다고
            청산 · 손절 거두기를 막으면 안 된다(절대 규칙 #8-1). 조용히 삼키지도 않는다(경고 한 줄).
            ⛔ UPDATE · DELETE 하지 않는다(절대 규칙 #8-2).
        """
        store = getattr(self, "_store", None)
        if store is None or getattr(self, "observe_only", False):
            return
        payload: dict[str, Any] = {
            "trade_id": trade.trade_id,
            "market": self.instrument.market.value,
            "symbol": self.instrument.symbol,
            "run": getattr(self, "_run_key", ""),
            "playbook": trade.playbook,
            "direction": trade.direction.value,
            "path": path,
            "outcome": trade.outcome.value,
            "entry": str(trade.entry),
            "exit": str(trade.exit_price) if trade.exit_price is not None else "",
            "stop": str(trade.planned_stop),
            "target": str(trade.planned_target),
            **{key: _plain(value) for key, value in basis.items()},
        }
        try:
            await store.note_event(CLOSE_BASIS_EVENT, payload, level=LogLevel.INFO)
        except Exception as exc:
            self._log.warning(
                "live_close_basis_unsaved",
                payload={
                    "trade_id": trade.trade_id,
                    "path": path,
                    "error": str(exc)[:160],
                    "note": "청산 까닭을 event_logs 에 못 남겼다 — 매매는 그대로다 (T832)",
                },
            )

    async def _note_blocked_candidates(self) -> None:
        """새로 막힌 후보를 `event_logs` 에 한 줄씩 **추가만** 한다 (T562).

        Note:
            깔때기(`_persist_funnel`)는 개수만 남겨 *"재현은 들어가고 라이브는 못 들어간 자리"* 를
            사후에 못 찾았다(T561 §9 · 생존자 편향). 세션이 남긴 기록(`Session.blocked_since`)을
            옮기기만 하고 값은 안 바꾼다. 직렬화는 여기서만 한다 — 펀드 재현 · 연구는 이 길이 없다.

            ⛔ UPDATE · DELETE 하지 않는다(절대 규칙 #8-2 · `RunStore.note_event`).
            ⚠️ 실패해도 걸음을 막지 않는다 — 막힌 후보는 이미 안 들어간 자리라 기록 실패가 막는
            행동이 없다(규칙 #8-1 분류는 보류 쪽 그대로). 그러나 조용히 삼키지 않는다(규칙 #8):
            경고를 남기고 다음 걸음에 남은 것부터 다시 적는다. 순환 창이 넘쳐 잃은 것도 센다.
        """
        # 🔴 T1180 — 그림자 판은 관찰 전용이어도 막힌 후보를 **자기 DB** 에 적는다(맞대기
        #    보고의 재료 · 실계좌 DB 가 아니다). 비상 관찰 전용(배율 못 맞춤)은 예전처럼 안
        #    적는다.
        if self._store is None or (self.observe_only and not self.shadow):
            return
        fresh = self._session.blocked_since(self._blocked_noted)
        if not fresh:
            return
        lost = fresh[0].seq - self._blocked_noted - 1
        if lost > 0:
            self._log.warning(
                "live_blocked_note_lost",
                payload={
                    "lost": lost,
                    "note": "막힌 후보가 순환 창(blocked_recent)에서 밀려나 event_logs 에 못 갔다",
                },
            )
        for item in fresh:
            payload: dict[str, Any] = {
                **item.as_row(),
                "market": self.instrument.market.value,
                "run": self._run_key,
                "runner_started": self._born_at.isoformat(),
            }
            try:
                await self._store.note_event(BLOCKED_EVENT, payload, level=LogLevel.INFO)
            except Exception as exc:
                self._log.warning(
                    "live_blocked_note_failed",
                    payload={
                        "error": str(exc)[:160],
                        "pending": fresh[-1].seq - self._blocked_noted,
                        "note": "막힌 후보를 event_logs 에 못 남겼다 — 다음 걸음에 다시 (T562)",
                    },
                )
                return
            self._blocked_noted = item.seq

    async def restore_pending(self, saved: pending_mod.PendingEntry) -> set[str]:
        """저장돼 있던 대기 계획을 **거래소 사실과 대조해** 이어받는다 (T218).

        Args:
            saved: `wf_runs.meta_json["pending_entry"]` 에서 꺼낸 계획.

        Returns:
            이어받은 거래소 주문 id 들 — 좀비 정리가 이것들을 건너뛴다.

        Note:
            표마다: 거래소에 아직 있으면 우편함에 심는다 · 보낸 적이 없으면 다시 부탁한다 ·
            그 사이 채워졌으면 체결로 넣는다(세션이 다음 걸음에 원장에 적는다) · 거래소에 없고
            체결도 아니면 버린다. 되살릴 것이 하나도 없으면 계획을 접고 저장도 지운다.
        """
        filler = self._session.filler
        if not isinstance(filler, LiveFiller):
            return set()
        rows: list[dict[str, str]] = []
        if isinstance(self._orders, OrdersAware):
            with contextlib.suppress(Exception):
                rows = await self._orders.open_orders(self.instrument)
        prices: dict[str, Decimal | None] = {}
        open_ids = {str(row.get("id", "")) for row in rows}
        for leg in saved.tickets:
            if leg.order_id is not None and leg.order_id not in open_ids:
                with contextlib.suppress(Exception):
                    prices[leg.order_id] = await self._fill_price(leg.order_id)
        plan = pending_mod.plan_restore(saved, rows, lambda oid: prices.get(oid))
        if not plan.alive:
            self._log.info(
                "live_pending_dropped",
                payload={
                    "trade_id": saved.record.trade_id,
                    "dropped": len(plan.dropped),
                    "note": "저장된 대기 계획이 거래소에 남아 있지 않다 — 접는다",
                },
            )
            if self._store is not None and self._run_id is not None:
                with contextlib.suppress(Exception):
                    await self._store.put_meta(self._run_id, pending_mod.META_KEY, None)
            return set()
        kept: list[str] = []
        for leg in plan.inherit:
            assert leg.order_id is not None
            filler.inherit(leg.ticket, leg.order_id, leg.ratio)
            kept.append(leg.ticket)
        for leg in plan.place:
            filler.place(leg.ticket, price=leg.price, ratio=leg.ratio, long=leg.long)
            kept.append(leg.ticket)
        for leg, price in plan.filled:
            filler.inherit(leg.ticket, leg.order_id or "", leg.ratio)
            filler.note(leg.ticket, price=price, ratio=leg.ratio)
            kept.append(leg.ticket)
        ok = self._session.restore_pending(saved.record, tuple(kept), saved.waiting_until)
        # 🔴 **저장돼 있던 값을 기억해 둔다** (1.0.3 · 2026-09-06 실측). `_persist_pending` 은
        #    마지막으로 쓴 값과 같으면 안 쓴다 — 복원 뒤 그 기억이 None 이면 대기가 끝나
        #    (체결 흡수) 지워야 할 때도 "None == None" 으로 건너뛰어 **메타가 영원히 남는다.**
        #    다음 재시작이 이미 열린 매매의 대기 계획을 또 되살리려 든다 (세션이 거절하지만
        #    우편함에 죽은 체결이 남는다).
        self._pending_json = json.dumps(pending_mod.to_json(saved), sort_keys=True)
        self._log.info(
            "live_pending_restored" if ok else "live_pending_restore_refused",
            payload={
                "trade_id": saved.record.trade_id,
                "inherited": len(plan.inherit),
                "placed": len(plan.place),
                "filled": len(plan.filled),
                "dropped": len(plan.dropped),
            },
        )
        if not ok:
            # 세션이 거절했다(이미 보유 중이거나 대기 중) — 저장된 계획은 더 이상 사실이 아니다.
            await self._persist_pending()
            return set()
        return {leg.order_id for leg in plan.inherit if leg.order_id is not None}

    async def _persist(self) -> None:
        """원장을 DB 에 통째로 다시 쓴다 — **마지막에 쓴 것과 다를 때만**.

        Note:
            ⚠️ **쓸 때는 통째로 쓴다** — 파일 저널이 하던 그대로다. 이어쓰기로 두면
            갱신(대기 → 체결 → 청산)을 표현할 수 없다.

            ⭐ **같으면 건너뛴다** (T832). 걸음마다 불리는데 원장은 대개 그대로다 — 봉 마감에
            판 수십 개가 한꺼번에 같은 내용을 다시 쓰고 있었다. 매매 기록은 바뀌지 않는
            값(frozen)이라 `==` 가 곧 "DB 에 쓸 내용이 같다" 다. `PERSIST_REFRESH_S` 가 지나면
            같아도 한 번 쓴다(밖에서 DB 가 바뀐 경우의 받침).

            ⛔ **실패해도 던지지 않는다** (절대 규칙 #8-1). 저장 실패가 손절·청산 같은
            리스크 감소 행동을 막으면 안 된다 — 로그로 크게 남기고 매매는 계속 돈다.
            실패한 내용은 "썼다" 고 기억하지 않으므로 다음에 다시 쓴다.
        """
        if self._store is None or self._run_id is None:
            return
        async with self._persisting:
            # ⚠️ 자물쇠를 잡은 **뒤에** 원장을 읽는다 — 기다리는 사이 바뀐 것까지 싣는다.
            records = tuple(self._session.ledger.records)
            now = time.monotonic()
            if (
                self._persisted is not None
                and now - self._persisted_at < PERSIST_REFRESH_S
                and self._persisted == records
            ):
                return
            try:
                await self._store.save(self._run_id, records)
            except Exception as exc:
                self._persisted = None
                self.last_error = f"원장 저장 실패: {exc}"[:200]
                self._log.error(
                    "live_ledger_unsaved",
                    payload={
                        "run_id": str(self._run_id),
                        "error": str(exc)[:200],
                        "note": "매매는 계속 돈다 — 다음 걸음에 다시 쓴다 (§1.2.1)",
                    },
                )
                return
            self._persisted = records
            self._persisted_at = now

    def note_guard(self, name: str, detail: str) -> None:
        """**밖에서** 안전장치 발동을 적는다 (T20 ④-b).

        Args:
            name: 안전장치 이름.
            detail: 무엇 때문이었나.

        Note:
            🔴 **감시자는 러너 밖에 있다.** 그런데 *"감시자가 되살렸다"* 는 사실은
            **판 화면**에 남아야 한다 — 로그에만 두면 아무도 안 본다.

            ⚠️ *"판이 잘 돌고 있다"* 와 *"두 번 죽었다가 되살아났다"* 는 전혀 다른
            상태이고, 후자는 **원인이 아직 남아 있다**는 뜻이다.
        """
        self._fired(name, detail)

    def _fired(self, name: str, detail: str) -> None:
        """안전장치 하나가 발동했다고 적는다.

        Args:
            name: 안전장치 이름.
            detail: 무엇 때문이었나.

        Note:
            ⚠️ **횟수만 세지 않는다.** 숫자 하나는 *"세 번 돌았다"* 까지만 말하고,
            사람이 알아야 하는 것은 *"무엇 때문에"* 다.
        """
        was = self.guards.get(name, {})
        self.guards[name] = {
            "count": str(int(was.get("count", "0")) + 1),
            "at": datetime.now(UTC).isoformat(),
            "why": detail[:160],
        }
        self._log.info("live_guard_fired", payload={"guard": name, "why": detail[:160]})

    async def set_leverage(self, leverage: Decimal) -> None:
        """거래소 쪽 배율을 바꾼다 (사용자 요구 2026-08-19).

        Args:
            leverage: 새 배율.

        Raises:
            RuntimeError: 어댑터가 배율 변경을 모르는 경우.

        Note:
            ⛔ **원장은 여기서 안 바꾼다.** 원장의 배율은 손익 계산의 근거이고, 그것을
            바꾸는 것은 API 층의 결정이다 — 여기서 같이 바꾸면 거래소만 성공하고 원장이
            실패하는 순간을 표현할 자리가 없어진다.
        """
        if not isinstance(self._orders, LeverageAware):
            raise RuntimeError("이 어댑터는 배율 변경을 모른다")
        await self._orders.set_leverage(self.instrument, leverage)
        self._fired("leverage", f"배율을 {leverage} 로 바꿨다 — 청산가가 진입에 가까워진다")

    async def _sync_leverage(self) -> None:
        """거래소 배율을 **원장과 같게** 만든다 — 판이 뜰 때 한 번 (2026-08-20 ⓔ).

        Note:
            🔴 **이것이 없어서 사고가 났다.** `set_leverage` 는 사람이 화면에서 *"배율
            바꾸기"* 를 누를 때만 불렸다. 그래서 20배로 만든 판이 거래소에 남아 있던
            **3배**로 돌았고, 계약 수는 20배 기준으로 계산됐다.

            ```
            우리 계산   예산 69.07 x 20배 = 명목 1381.4  →  증거금 69.07 이라 믿는다
            Gate 계산   명목 1381.4 / 3배             →  증거금 460.5 를 요구한다
            ```

            거절되면 그나마 낫다 — **통과하면** 원장은 20배 손익을 적고 실제는 3배라
            수치가 조용히 6.7배 갈린다. 이 클래스의 `LeverageAware` docstring 이 이미
            *"거래소와 원장이 같은 배율을 봐야 한다"* 고 적어 뒀는데, 아무도 안 불렀다.

            🔴 **못 맞추면 주문을 아예 안 낸다** (`observe_only`). 배율을 모르는 채로
            내는 주문은 크기를 모르는 주문이고, 그 실패는 화면에서 조용하다 (규칙 #8).
            판은 계속 뜬 채로 판정만 하므로 사람이 보고 고칠 수 있다.

            ⚠️ **매 걸음 확인하지 않는다.** Gate 의 배율은 계약별 계정 설정이라 우리가
            바꾸지 않는 한 유지되고, 한 종목에 한 판이라 다른 판이 바꿀 수도 없다.
        """
        if self.observe_only:
            # ⛔ 관찰 전용은 주문을 안 내므로 배율이 뜻이 없다.
            return
        wanted = self._session.ledger.leverage
        if not isinstance(self._orders, LeverageAware):
            self._log.warning(
                "live_leverage_unsupported",
                payload={
                    "wanted": str(wanted),
                    "note": "이 어댑터는 배율을 못 바꾼다 — 거래소 설정 그대로 나간다",
                },
            )
            return
        # 🔴 T852 C3 — 한 번의 실패(판 수십 개가 한꺼번에 뜰 때의 요청 한도 · 시간 초과)로 판을
        #    관찰 전용으로 못 박지 않는다. 몇 번 다시 해 보고, 그래도 안 되면 관찰 전용으로 두되
        #    점검 루프가 계속 다시 맞춘다(`_resync_leverage`). 예전에는 재시작 전까지 손절 점검 ·
        #    세션발 청산 · 목표 감시가 꺼진 채였고, 무방비 경보도 안 떴다.
        fault: Exception | None = None
        for attempt in range(LEVERAGE_SYNC_TRIES):
            try:
                await self._orders.set_leverage(self.instrument, wanted)
            except Exception as exc:
                fault = exc
                if attempt + 1 < LEVERAGE_SYNC_TRIES:
                    await asyncio.sleep(LEVERAGE_SYNC_WAIT)
                continue
            fault = None
            break
        if fault is not None:
            exc = fault
            self.failures += 1
            self.observe_only = True
            self._leverage_desync = True
            self.last_error = f"배율 {wanted} 을 못 걸어 주문을 멈췄다: {exc}"[:200]
            self._fired(
                "leverage_desync",
                f"거래소 배율을 {wanted} 로 못 바꿨다 — 주문을 내지 않는다",
            )
            self._log.error(
                "live_leverage_sync_failed",
                payload={
                    "wanted": str(wanted),
                    "error": f"{type(exc).__name__}: {exc}",
                    "note": "계약 수 계산의 전제가 깨졌다 — 주문을 내면 크기가 틀린다",
                },
            )
            return
        self.leverage_ok = True
        self._log.info(
            "live_leverage_synced",
            payload={"symbol": self.instrument.symbol, "leverage": str(wanted)},
        )

    async def _resync_leverage(self) -> None:
        """배율을 못 맞춰 관찰 전용이 된 판을 **다시 맞춰 되살린다** — 점검 루프가 부른다 (T852 C3).

        Note:
            관찰 전용 까닭이 "배율을 못 맞춤" 일 때만 돈다(주문 경로에 계약이 없어 관찰 전용인
            판은 건드리지 않는다). 맞추면 주문 · 손절 점검 · 감시가 다시 돈다.

            🔴 못 맞춘 동안 세션이 원장에 적은 진입은 주문이 안 나간 **종이 진입**이다. 그대로
            두면 되살아난 다음 걸음에 묵은 계획이 시장가로 나간다 — 거둔다(`_void_entry` · 체결
            증거가 있거나 되살아난 보유 기록은 안 건드린다).
        """
        if not self.__dict__.get("_leverage_desync"):
            return
        if not isinstance(self._orders, LeverageAware) or self._stepping.locked():
            return
        wanted = self._session.ledger.leverage
        await self._orders.set_leverage(self.instrument, wanted)
        async with self._stepping:
            for record in list(self._session.ledger.records):
                if (
                    record.outcome is Outcome.OPEN
                    and record.trade_id not in self._sent
                    and record.trade_id not in self._revived_open
                ):
                    self._sent.add(record.trade_id)
                    self._void_entry(record, "배율을 못 맞춘 동안 적힌 진입 — 주문이 안 나갔다")
            self._leverage_desync = False
            self.observe_only = False
            self.leverage_ok = True
            await self._persist()
        self._fired("leverage_synced", f"거래소 배율을 {wanted} 로 맞췄다 — 주문을 다시 낸다")
        self._log.warning(
            "live_leverage_resynced",
            payload={
                "symbol": self.instrument.symbol,
                "leverage": str(wanted),
                "note": "관찰 전용을 풀었다 — 손절 점검 · 청산 · 감시가 다시 돈다",
            },
        )

    async def _spare_margin(self) -> Decimal | None:
        """계정이 **지금 쓸 수 있는 돈** — 다른 판이 잡은 증거금을 뺀 값 (ㄷ).

        Returns:
            가용 금액. 못 읽으면 None (그러면 예산 그대로 간다).

        Note:
            🔴 **Gate 의 `available` 이 이미 그 값이다.** 격리 마진에서 포지션이 열리면
            거래소가 필요한 증거금을 `available` 에서 떼어 포지션에 붙인다 — 즉 다른
            판이 굴리는 돈은 여기서 이미 빠져 있다. 우리가 따로 셀 필요가 없다.

            ⚠️ **못 읽으면 자르지 않는다.** 조회 실패로 주문을 0계약으로 만들면, 그
            실패가 화면에서 "신호가 없었다" 와 구별되지 않는다 (절대 규칙 #8). 대신
            거래소가 `INSUFFICIENT_AVAILABLE` 로 거절하고 그것은 `placed` 에 남는다.
        """
        try:
            account = await self._orders.get_balance()
        except Exception as exc:
            self._log.warning("live_balance_unreadable", payload={"error": str(exc)[:140]})
            return None
        return Decimal(str(account.cash))

    async def _note_order(
        self,
        trade_id: str,
        *,
        role: str,
        status: str,
        order_id: str = "",
        contracts: str = "",
        price: Decimal | None = None,
        error: str = "",
        raw: dict[str, object] | None = None,
    ) -> None:
        """주문 하나의 지금 상태를 판 밑에 적는다 (T16 ②).

        Args:
            trade_id: 매매의 짧은 id.
            role: 진입 · 익절1 · 익절2 · 손절 · 청산.
            status: 거래소가 말한 상태.
            order_id: 거래소 주문 id.
            contracts: 계약 수.
            price: 지정가·발동가.
            error: 실패 문구.
            raw: 되짚기용 원문. **로그가 아니라 표에 남는다** — 컨테이너 로그는 재기동에
                날아가고, 그때 남은 것이 없으면 원인을 좁힐 수 없다 (2026-08-29 실측:
                post-only 거절 18건의 의도 가격을 사후에 구하지 못했다).

        Note:
            🔴 **원장이 보유중인데 여기 행이 없으면 유령 포지션이다.** 원장은 판정만으로
            보유를 적고 전송은 러너가 따로 한다 — 전송이 실패해도 보유는 남는다.

            ⭐ **같은 행은 다시 쓰지 않는다** (T832). 손절 점검이 30 초마다 "걸려 있다" 를 같은
            값으로 다시 적고 있었다(보유 몫마다). 원문(`raw`)이 딸린 호출은 늘 쓴다 — 그리고
            원문 없는 같은 호출이 그 원문을 빈 값으로 덮어쓰던 일도 같이 사라진다.
            ⚠️ 저장이 실패하면 기억하지 않는다 — 다음 호출이 다시 쓴다.
        """
        if self._store is None or self._run_id is None:
            return
        key = (trade_id, role)
        mark = (status, order_id, contracts, price, error)
        async with self._order_noting:
            if raw is not None or self._order_noted.get(key) != mark:
                saved = await self._store.record_order(
                    self._run_id,
                    trade_id,
                    role=role,
                    status=status,
                    exchange_order_id=order_id,
                    contracts=contracts,
                    price=price,
                    error=error,
                    raw=raw,
                )
                if saved is False:
                    self._order_noted.pop(key, None)
                else:
                    self._order_noted[key] = mark
        # 🔴 교정 원장 (T185) — **상태가 바뀔 때만** 남긴다.
        #
        #    조건부 손절은 24시간에 만료돼 **매 걸음 다시 걸린다**. 그대로 적으면
        #    하루에 수천 행이 쌓이고, 정작 세려는 *"몇 번 시도해서 몇 번 어긋났나"*
        #    가 재장착 잡음에 묻힌다.
        #
        #    ⚠️ 그렇다고 `wf_orders` 처럼 덮어쓰면 안 된다 — 거절 3회 뒤 체결 1회가
        #      "체결 1회" 로만 보인다. 그래서 **변화만 추가**한다.
        seen = self._calibrated.get((trade_id, role))
        if seen != status:
            self._calibrated[(trade_id, role)] = status
            await self._note_calibration(
                kind="entry" if role == "진입" else "exit",
                trade_id=trade_id,
                role=role,
                intended_price=price,
                sent_contracts=Decimal(contracts) if contracts else None,
                extra={
                    "status": status,
                    "order_id": order_id,
                    "error": error,
                    "symbol": self.instrument.symbol,
                    "raw": dict(raw or {}),
                },
            )

    async def _note_calibration(
        self,
        *,
        kind: str,
        trade_id: str = "",
        role: str = "",
        intended_price: Decimal | None = None,
        judge_close: Decimal | None = None,
        judge_ts: datetime | None = None,
        rvol: Decimal | None = None,
        wanted_contracts: Decimal | None = None,
        sent_contracts: Decimal | None = None,
        amount: Decimal | None = None,
        extra: dict[str, object] | None = None,
    ) -> None:
        """교정 원장에 한 줄 더한다 (T185) — **관측 전용**.

        Note:
            🔴 **못 되찾는 값만 남기면 된다.** `judge_close` 와 `rvol` 은 `judge_ts`
            만 있으면 봉에서 **다시 계산**할 수 있다 (둘 다 데이터의 결정론적 함수다).
            반면 *러너가 걸려고 한 가격* 과 *증거금 한도 없었으면 걸었을 수량* 은
            사후에 만들 수 없다 — 실제로 2026-08-29 post-only 거절 18건의 의도
            가격을 못 구했다.

            그래도 `judge_close` 는 손에 있으면 같이 적는다. 데이터가 개정되면
            재계산이 그때의 값과 달라지기 때문이다.

            ⚠️ 실패해도 던지지 않는다 (절대 규칙 #8-1).
        """
        if self._store is None or self._run_id is None:
            return
        await self._store.record_calibration(
            self._run_id,
            kind=kind,
            trade_id=trade_id,
            role=role,
            intended_price=intended_price,
            judge_close=judge_close,
            judge_ts=judge_ts,
            rvol=rvol,
            wanted_contracts=wanted_contracts,
            sent_contracts=sent_contracts,
            amount=amount,
            extra=dict(extra or {}),
        )

    async def _note_funding(self) -> None:
        """펀딩 요율을 본 순간을 교정 원장에 남긴다 (T185 ⑤).

        Note:
            같은 요율을 같은 8시간 구간에서 여러 번 보므로 **값이 바뀔 때만** 적는다.
            시점 오차를 재는 데 필요한 것은 *"언제 얼마로 바뀌었나"* 이지 폴링 기록이
            아니다.
        """
        rate = self._session.recent_funding
        if rate is None:
            return
        mark = f"{rate}"
        if self._funding_seen == mark:
            return
        self._funding_seen = mark
        held = self._first_held()
        await self._note_calibration(
            kind="funding",
            amount=Decimal(str(rate)),
            extra={
                "symbol": self.instrument.symbol,
                "observed_at": datetime.now(UTC).isoformat(),
                "trade_id": held.trade_id if held else "",
                "entry": str(held.entry) if held else "",
                "leverage": str(held.leverage) if held else "",
                "note": "요율이다 — 정산액은 계좌원장 API 가 따로 필요하다",
            },
        )

    @property
    def instrument(self) -> Instrument:
        """대상 종목."""
        return self._session.instrument

    @property
    def ledger(self) -> Ledger:
        """이 판의 원장 — **읽기용**이다.

        Note:
            API 가 같은 계좌 판들의 평가액을 합할 때 쓴다 (`account_modelled`).
            ⛔ 밖에서 고치지 않는다 — 원장을 바꾸는 것은 러너와 세션의 일이다.
        """
        return self._session.ledger

    @property
    def beat(self) -> Timeframe:
        """**걸음이 도는 박자** — 감시자가 정지를 재는 기준 (사용자 신고 2026-08-21).

        Returns:
            방아쇠 축이 따로 돌면 그것, 아니면 판정 축.

        Note:
            🔴 **방아쇠가 없는 룰이 있다.** 봉 마감 판정형 플레이북은
            `trigger_timeframe` 을 선언하지 않아 `_chase_trigger` 가 즉시 반환한다 —
            그 판은 **판정 축 봉이 마감돼야** 한 걸음 간다.

            감시자가 상수 300초로 재는 바람에 멀쩡한 15분봉 판 둘이 *"걸음이 541초째
            그대로다"* 로 붉게 떴다. 그 문구는 *"아무도 관리하지 않는다"* 라고 겁을
            주는데, 늘 떠 있으면 **진짜일 때 아무도 안 본다.**

            ⚠️ `price_frame` 과 다르다 — 저것은 *진입가를 적는 축*이고 방아쇠가 없으면
            `STEP_FRAME`(5m) 으로 떨어진다. 걸음의 박자와는 다른 값이다.
        """
        trigger = self._session.price_frame
        return self.entry if trigger is None or trigger is self.entry else trigger

    @property
    def price_frame(self) -> Timeframe:
        """**진입가를 적는 축** — 세션이 정하고 없으면 `STEP_FRAME` (T17 ③).

        Note:
            🔴 **판정 축과 다르다.** 계획은 판정 축(15m)으로 서고 진입가는 이 축의 마지막
            마감 봉 종가로 적힌다. 둘이 벌어지면 한 계획 안에 두 시점이 섞여 익절이
            진입 아래로 갈 수 있다 — 2026-08-18 에 4건이 그렇게 나갔다.
        """
        return self._session.price_frame or STEP_FRAME

    @property
    def entry(self) -> Timeframe:
        """진입 시간축."""
        return self._feed.entry

    @property
    def gaps(self) -> int:
        """급전에 남은 봉 구멍 — 0 이 아니면 시리즈에 빈 곳이 있다."""
        return self._feed.gaps

    @property
    def reconnects(self) -> int:
        """웹소켓 재연결 횟수 — 0 이 아니면 그 사이 봉을 놓쳤을 수 있다.

        Note:
            🔴 **두 곳에서 끊긴다.** 스트림 내부가 스스로 다시 붙는 경우와, 스트림
            **자체가 끝나** 러너가 새로 붙는 경우다. 둘을 합쳐 세지 않으면 화면이
            *"재연결 0"* 이라고 적는 동안 러너는 다섯 번 다시 붙어 있을 수 있다.
        """
        return self._stream.reconnects + self._restarts

    @property
    def stepping(self) -> bool:
        """지금 걸음(또는 원장을 바꾸는 점검 단계) 중인가 (T852 F2).

        Note:
            걸음은 원장을 먼저 고치고(세션) 그 뒤에 거래소로 옮긴다 — 그 사이 원장과 거래소는
            잠깐 갈린다. 계좌 대조가 이 값을 원장과 **같은 순간에** 읽어, 갈림이 반영 중인지
            가른다. 읽기만 한다.
        """
        return self._stepping.locked()

    def pending_bar(self) -> Candle | None:
        """진행 중인 봉 — 화면이 "살아 있나" 를 보는 근거다.

        Returns:
            미마감 봉. 없으면 None.

        Note:
            ⚠️ **None 이 오래 이어지면 스트림이 죽은 것이다.** Gate 는 진행 중인 봉을
            몇 초마다 보내므로, 정상이라면 거의 항상 있다.
        """
        return self._feed.pending(self.entry)

    def identify(self, run_key: str) -> None:
        """판 식별자를 붙인다 — 이후 이 러너의 모든 로그에 `run` 이 박힌다.

        Args:
            run_key: API 가 정한 판 handle (`live7c37a84d`).

        Note:
            생성자에서 못 받는 이유는 handle 이 **러너를 만든 뒤** 정해지기 때문이다.
            안 부르면 로그에 `run` 만 빠지고 나머지는 그대로 나간다 (조용한 실패 아님).
        """
        self.run_key = run_key
        self._log = self._log.bind(run=run_key)  # pyright: ignore[reportAttributeAccessIssue]

    async def run(self) -> None:
        """봉이 올 때마다 세션을 한 걸음 걷는다 (끝나지 않는다).

        Note:
            ⛔ **`finished` 로 끝나지 않는다.** 라이브는 끝이 없다. 멈추는 것은 취소
            (`asyncio.CancelledError`)뿐이며, 그때 스트림이 정리된다.

            ⚠️ 미마감 봉도 `push` 한다 — `pending` 에 담겨 화면이 쓴다. `advance` 가
            False 를 주므로 판정은 안 돈다.
        """
        # ⭐ **이 태스크에서 나가는 모든 로그에 판을 박는다** (T76). 러너 자신의
        #    로그는 `self._log` 가 이미 달고 나가지만, 어댑터(`gate_stop_placed` ·
        #    `binance_order_submit` 등)는 판을 모른다 — contextvars 로 흘려 준다.
        structlog.contextvars.bind_contextvars(
            run=self.run_key,
            market=self.instrument.market.value,
            symbol=self.instrument.symbol,
        )
        self._log.info(
            "live_runner_started",
            payload={
                "symbol": self.instrument.symbol,
                "entry": self.entry.value,
                # T973 — 걷는 축보다 짧은 축의 다리(봉 사이 시계가 따로 깨운다). 비면 없음.
                "sub": [frame.value for frame in self._sub_frames()],
                "testnet_orders": getattr(self._orders, "is_testnet", None),
                "live_data": not self._stream.is_testnet,
            },
        )
        # 🔴 **스트림이 끝나면 러너가 죽었다.** `async for` 가 정상 종료로 빠져나오면
        #    `run()` 이 반환하고 판은 조용히 멈춘다 — 화면에는 `running=false` 만 뜨고
        #    이유가 없다. 웹소켓은 끊긴다. 그것이 예외인지 정상 종료인지와 무관하게
        #    **다시 붙어야 한다** (사용자 요구 2026-08-18: *"끊겼을 때 자동으로 연결을
        #    시도해야 해"*).
        #
        # ⛔ 취소(`CancelledError`)만 끝이다 — 사람이 멈춘 것이므로 되살리지 않는다.
        # 🔴 **급전 채우기와 점검을 배경으로 돌린다.** 화면 요청에 묶여 있으면 안 보는
        #    축은 영원히 낡고, 보는 축도 화면이 멈추면 같이 멈춘다.
        #
        # ⚠️ 스트림 루프와 **같은 태스크에 두지 않는다.** 스트림은 봉을 기다리며 오래
        #    막히므로, 거기 섞으면 갱신도 같이 막힌다.
        # 🔴 **거래소에 이미 열려 있는 포지션을 이어받는다** (사용자 지적 2026-08-18:
        #    *"연결이 끊겨버리면 1차 익절이나 그런 대응 자체가 불가능하잖아"*).
        # 🔴 **포지션을 잡기 전에 배율부터 맞춘다** (2026-08-20 사고 ⓔ). 이어받기가
        #    먼저 오면 남의 배율로 잡힌 포지션을 우리 배율이라 믿고 손익을 적는다.
        await self._recall_rejections()
        await self._sync_leverage()
        await self.adopt()
        # 🔴 **재시작으로 사라진 메이커 청산을 마무리한다** (§C · F3 · 2026-09-01).
        #    `adopt` 는 "원장이 모르는 포지션" 을 되받지만, 원장이 이미 `SIGNAL_EXIT` 로
        #    닫아 둔 포지션은 되받으면 안 된다 — 전략의 청산 결정을 존중해 **마무리**한다.
        with contextlib.suppress(Exception):
            await self._recover_pending_exits()
        # 🔴 T852 D5 — 몫 판: 재시작으로 사라진 "다시 닫기 줄" 을 원장 + 거래소에서 되찾는다.
        with contextlib.suppress(Exception):
            await self._recover_pending_share_exits()
        # 🔴 **판정보다 손절이 먼저다** (2026-08-20 · B3). 되살아나는 순간 포지션은 이미
        #    있는데, 예전에는 `_guard_stop` 이 첫 판정 뒤에야 돌았다 — 그 사이가 무방비다.
        #
        #    WSL 업데이트로 06:47 에 죽고 06:48 에 돌아왔을 때, 포지션 넷 중 셋에
        #    조건부가 없었다. 돌아온 뒤 제일 먼저 할 일은 **지키는 것**이다.
        #
        # ⛔ 실패해도 여기서 안 멈춘다 — 걸음이 돌면 매번 다시 시도한다.
        with contextlib.suppress(Exception):
            await self._guard_stop()
        # ⭐ T815 — 새 코드가 생긴 보호는 재시작 전에 든 매매에도 건다(이어받기).
        await self._ensure_share_targets()
        helpers = [
            asyncio.create_task(self._keep_fresh(), name="live-fresh"),
            asyncio.create_task(self._keep_probing(), name="live-probe"),
            # ⭐ T816 — 목표 · 손절에 닿았는데 거래소에서 안 닫힌 것을 봉 사이에 뺀다.
            asyncio.create_task(self._keep_watching_exits(), name="live-exits"),
            # ⭐ T814 — 조기 진입 선언이 있는 판만 정해진 분에 걷는다.
            asyncio.create_task(self._keep_early_clock(), name="live-early"),
            # ⭐ 들고 있는 동안에도 나갈 수 있는지 본다 (5분마다).
            asyncio.create_task(self._keep_watching_book(), name="live-book"),
            # ⭐ 방아쇠 축이 진입 축과 다를 때만 실제로 돈다 (0.1 은 즉시 반환).
            asyncio.create_task(self._chase_trigger(), name="live-trigger"),
            # ⭐ 소켓의 마감 알림이 안 와도 그 봉을 판정한다 (2026-11-25 · `CLOSE_CLOCK_GRACE_S`).
            asyncio.create_task(self._keep_close_clock(), name="live-close"),
            # ⭐ T1060 — 시장 일부 확정 · 개장 점검 봉 더 싣기를 선언한 판만 걷는 축 사이 정시에
            #    깨고(볼 보유가 있을 때만) 못 본 확정 점검을 다시 본다.
            asyncio.create_task(self._keep_hour_clock(), name="live-hour"),
        ]
        for task in helpers:
            task.add_done_callback(self._helper_done)
        try:
            await self._loop()
        finally:
            # ⛔ 러너가 끝나면 배경도 끝난다 — 안 거두면 죽은 판의 조회가 계속 나간다.
            for task in helpers:
                task.cancel()

    def _helper_done(self, task: asyncio.Task[None]) -> None:
        """배경 루프 하나가 끝났다 — **예외로 끝났으면 조용히 두지 않는다** (T852 F3).

        Args:
            task: 끝난 배경 태스크.

        Note:
            🔴 배경 루프(점검 · 청산 감시 · 급전 채우기 · 호가 감시)는 러너 태스크와 따로 돈다.
            하나가 예외로 죽어도 러너는 계속 걷고 감시견은 "걸음이 돈다" 만 본다 — 손절 다시
            걸기나 닿은 목표 빼기가 멎었는데 아무도 모른다(규칙 #8). 여기서 사건으로 남기고 판
            화면의 안전장치 목록에 적는다.

            취소(러너가 끝나며 거둠) · 정상 반환(조기 진입 선언이 없는 판의 시계 · 방아쇠 축이
            없는 판)은 사건이 아니다. ⛔ 다시 띄우지 않는다 — 같은 원인으로 곧 또 죽는 루프를
            쉼 없이 되살리면 그것이 새 부하다. 원인은 사건 기록이 말한다.
        """
        if task.cancelled():
            return
        fault = task.exception()
        if fault is None:
            return
        name = task.get_name()
        self.last_error = f"배경 루프 {name} 가 죽었다: {fault}"[:200]
        self._log.error(
            "live_helper_dead",
            payload={
                "helper": name,
                "error": f"{type(fault).__name__}: {fault}"[:200],
                "note": "이 판의 배경 점검 하나가 멎었다 — 판을 다시 띄워야 돌아온다",
            },
        )
        self._fired("helper_dead", f"배경 루프 {name} 가 예외로 끝났다 — {fault}"[:160])

    async def _recall_rejections(self) -> None:
        """재시작 전에 **거절당한 주문**을 되살린다 (사용자 신고 2026-08-20).

        Note:
            🔴 `failures`·`last_error` 는 메모리라 프로세스가 다시 뜨면 0 이 된다. 그래서
            **한 건도 못 내는 판**과 **자리가 아직 안 난 판**이 화면에서 똑같이
            *"첫 판정 대기 · 0/0"* 으로 보였다 — 사용자가 7시간 뒤에야 물었다.

            실측: SOL 판이 15:30 에 두 번 거절됐는데(예산이 1계약을 못 샀다) 19:27
            재시작 뒤 화면은 `failures 0 · last_error ""` 였다. **사실은 DB 에 있었다.**

            ⚠️ **한 번만 읽는다.** 폴링 경로에 두면 판마다 몇 초 간격으로 DB 를 때린다.

            ⛔ 실패해도 안 던진다 — 표시용 값이 판을 못 뜨게 하면 안 된다 (§1.2.1).
        """
        if self._store is None or self._run_id is None:
            return
        with contextlib.suppress(Exception):
            count, why = await self._store.rejections(self._run_id)
            if count <= 0:
                return
            self.failures = count
            self.last_error = f"재시작 전 거절 {count}건 — {why}"[:200]

    def _stop_from_ledger(self, size: Decimal) -> Decimal | None:
        """거래소에 손절이 없는 포지션의 손절을 **원장의 마지막 계획**에서 되찾는다 (SAND 사고).

        Args:
            size: 거래소 포지션 크기(부호 = 방향).

        Returns:
            그 기록의 `planned_stop`. 같은 방향 · 같은 계약 수(몫) · `ADOPT_STOP_LOOKBACK` 안에 닫힌
            기록이 없으면 None(= 전처럼 입양 거부).

        Note:
            세션발 청산이 거래소 닫기에 실패하면 원장은 닫혔고 손절은 거둬진 채 포지션만 남는다.
            그때 이어받기가 "손절 없음" 으로 거부하면 아무도 안 지키는 포지션이 된다(SAND
            5,104계약 · 7시간 · 2026-09-30).
            그 기록의 손절은 지어낸 값이 아니라 **이 포지션에 쓰던 계획**이다 — 그것으로 이어받고
            `_guard_stop` 이 같은 값으로 손절을 다시 건다.
        """
        item = self._false_close_twin(size)
        if item is None or item.planned_stop <= 0:
            return None
        self._log.warning(
            "live_adopt_stop_from_ledger",
            payload={
                "trade_id": item.trade_id,
                "planned_stop": str(item.planned_stop),
                "size": str(size),
                "note": "거래소에 손절이 없어 원장의 마지막 계획으로 이어받는다 — "
                "손절은 _guard_stop 이 건다",
            },
        )
        return item.planned_stop

    def _false_close_twin(self, size: Decimal) -> TradeRecord | None:
        """거래소가 아직 든 이 포지션을 원장이 **먼저 닫아 버린** 기록 (T606 ③).

        같은 방향 · 같은 계약 수 · `ADOPT_STOP_LOOKBACK` 안에 닫힌 마지막 것.

        Args:
            size: 거래소 포지션 크기(부호 = 방향).

        Returns:
            그 기록. 없으면 None. `_stop_from_ledger` 의 손절 복구와 `adopt` 의 거짓 청산 취소가
            같이 쓴다.
        """
        want = Direction.SHORT if size < 0 else Direction.LONG
        when = self._session.cursor
        for item in reversed(self._session.ledger.records):
            if item.outcome in _NOT_REALISED or item.direction is not want:
                continue
            if item.contracts and int(abs(size)) != int(item.contracts):
                continue
            closed = item.closed_at or item.opened_at
            if closed is None or when - closed > ADOPT_STOP_LOOKBACK:
                continue
            return item
        return None

    async def _own_close_of(self, size: Decimal) -> tuple[TradeRecord | None, int, float | None]:
        """원장이 최근 닫은 같은 포지션(쌍둥이)과 **그것을 닫은 우리 이름 체결** (T1225).

        Args:
            size: 거래소 포지션 크기(부호 = 방향).

        Returns:
            (쌍둥이 기록 · 그 기록의 우리 이름 청산 · 목표 체결 계약 합 · 그 체결 가운데 가장 늦은
            끝난 시각(epoch 초)). 쌍둥이가 없거나 끝난 주문을 못 읽으면 체결 합 0 · 시각 None.
            세어진 체결 가운데 하나라도 끝난 시각을 못 읽으면 시각은 None(모름 — 면제하지 않는다).

        Note:
            쌍둥이는 `_false_close_twin`(같은 방향 · 같은 계약 수 · `ADOPT_STOP_LOOKBACK` 48 시간)
            이다. 이 창은 손절 계획을 되찾는 창이지 "늦은 조회" 를 봐주는 창이 아니다 — 그 판정은
            체결 시각으로 따로 한다(`_read_lags_own_close` · 독립 검토 보완).
        """
        twin = self._false_close_twin(size)
        if twin is None:
            return None, 0, None
        try:
            rows = await self._recent_rows(fresh=True)
        except Exception:
            return twin, 0, None
        closed = 0
        last: float | None = None
        known = True
        for row in rows:
            if not row.get("fill_price"):
                continue
            if not names_exit_of(str(row.get("text", "")), twin.trade_id):
                continue
            if not closes_side(row, twin.direction):
                continue
            try:
                got = abs(int(Decimal(str(row.get("size") or 0)))) - abs(
                    int(Decimal(str(row.get("left") or 0)))
                )
            except Exception:
                continue
            if got <= 0:
                continue
            closed += got
            try:
                when = float(str(row.get("finish_time") or ""))
            except (TypeError, ValueError):
                known = False
                continue
            if when <= 0:
                known = False
                continue
            last = when if last is None else max(last, when)
        return twin, closed, (last if known else None)

    def _read_lags_own_close(
        self, size: Decimal, twin: TradeRecord | None, closed: int, last: float | None
    ) -> bool:
        """이 포지션 조회가 **우리가 방금 닫은 계약**을 아직 보여 주는가 (T1225).

        Args:
            size: 거래소 포지션 크기(부호 = 방향).
            twin: `_own_close_of` 의 쌍둥이 기록.
            closed: 그 기록의 우리 이름 청산 · 목표 체결 계약 합.
            last: 그 체결 가운데 가장 늦은 끝난 시각(epoch 초) · 모르면 None.

        Returns:
            참이면 조회가 늦은 것이다 — 이어받지 않고 다음에 다시 묻는다(`ADOPT_RETRY_S`).
            쌍둥이가 없거나 · 우리 이름의 청산 체결이 그 기록을 다 닫지 않았거나(남을 수 있는 크기
            이하) · **그 체결이 `STALE_READ_WINDOW_S` 보다 오래됐거나 · 시각을 모르면** 거짓
            (예전 길 = 이어받는다).

        Note:
            🔴 2026-12-01 18:00 UTC 실계좌 SOL(사건 기록 T1225): 신호 청산 시장가 9 계약이
            응답으로 "체결 · 남은 0 · 73.08" 을 받았는데 0.7 초 뒤 포지션 조회가 옛 값 9 를
            돌려줬다. 이어받기가 그 9 를 되읽어 ① 진짜 청산 줄(시스템 매매 · 손익 -5.94)을
            "거래소는 닫은 적이 없다" 며 취소로 바꾸고 ② 손절 없는 보유 기록을 2 분 동안 열었다가
            "거래소가 먼저 닫았다 — 손절" 로 닫았다. 돈은 한 번만 셌지만 결말 · 주인이 바뀌었다.

            거짓 청산 취소(T606 ③)의 전제는 "거래소는 이 포지션을 닫은 적이 없다" 이다. 그
            전제를 **이름 있는 체결로 확인한다** — 우리 청산 · 목표 주문(`names_exit_of`)이 그
            기록의 계약을 채운 만큼은 거래소에 더 없다. 조회가 그보다 많이 보이면 늦은 조회다
            (포지션 `update_id` 비교는 어댑터가 그 칸을 안 실어 아직 못 쓴다 · T852 E2).

            10-23 SUSHI(T599)처럼 원장이 늦은 0 을 믿고 **주문 없이** 닫은 거짓 청산은 이름
            있는 청산 체결이 없으므로 여기서 걸리지 않는다 — 그 이어받기는 예전처럼 돈다.

            🔴 독립 검토 보완(12-07): 봐주는 것은 **그 체결 뒤 `STALE_READ_WINDOW_S` 안**뿐이다.
            예전엔 쌍둥이 창(48 시간) 내내 봐줘서, 우리 청산 뒤 48 시간 안에 같은 방향 · 같은
            크기의 **진짜 고아**가 생기면 끝내 이어받지 않았다(손절을 세우는 길이 막힘). 창을
            넘겨서도 보이면 진짜 고아로 이어받는다 — 그때도 진짜 청산 줄은 취소하지 않는다
            (`_cancel_false_close` 의 `closed_by_name`). 시각을 모르면 봐주지 않는다(규칙 #8-1 —
            이어받기는 손절을 세우는 쪽이다). 시계 어긋남(거래소 시각이 조금 앞섬)은 창 안이면
            같은 "방금" 으로 본다.

            ⛔ 못 읽으면 막지 않는다(`_own_close_of` 가 체결 합 0 을 낸다).
        """
        if twin is None or closed <= 0:
            return False
        whole = int(twin.contracts) + int(twin.add_contracts)
        room = max(0, whole - closed)
        if int(abs(size)) <= room:
            return False
        age = None if last is None else time.time() - last
        if age is None or abs(age) > STALE_READ_WINDOW_S:
            self._log.warning(
                "live_adopt_after_own_close",
                payload={
                    "trade_id": twin.trade_id,
                    "on_exchange": str(size),
                    "closed_by_name": closed,
                    "close_age_s": None if age is None else round(age, 1),
                    "window_s": STALE_READ_WINDOW_S,
                    "note": "우리 이름의 청산이 그 기록을 닫은 지 오래됐거나 시각을 모른다 — "
                    "늦은 조회로 봐주지 않고 진짜 고아로 이어받는다(그 청산 줄은 그대로 둔다)",
                },
            )
            return False
        self._log.warning(
            "live_adopt_stale_read",
            payload={
                "trade_id": twin.trade_id,
                "on_exchange": str(size),
                "closed_by_name": closed,
                "whole": whole,
                "close_age_s": round(age, 1),
                "note": "원장이 닫은 기록을 우리 이름의 청산 체결이 방금 닫았다 — 포지션 조회가 "
                "늦은 것이다. 이어받지 않고 다음에 다시 묻는다",
            },
        )
        return True

    def _cancel_false_close(
        self, size: Decimal, adopted_id: str, *, closed_by_name: int = 0
    ) -> None:
        """이어받은 포지션을 원장이 먼저 닫아 둔 **거짓 청산 줄을 취소로 바꾼다** (T606 ③).

        Args:
            size: 거래소 포지션 크기(부호 = 방향).
            adopted_id: 방금 이어받은 기록의 id — 그 줄은 건드리지 않는다.
            closed_by_name: 그 쌍둥이 기록을 닫은 **우리 이름의 청산 · 목표 체결** 계약 합
                (`_own_close_of`). 0 보다 크면 거래소가 그 포지션을 실제로 닫은 것이다 — "닫은 적이
                없다" 는 전제가 거짓이므로 **취소하지 않는다**(T1225 · 독립 검토 보완).

        Note:
            🔴 10-23 SUSHI: 진입 0.5 초 뒤 거래소 0 을 잘못 읽어 원장이 손절(-0.01)로 닫았고(T599
            원인), 4 시간 뒤 같은 포지션을 이어받아 익절(+0.80)로 끝났다 — 한 포지션이 두 줄.
            거짓 손절
            줄은 **시스템 매매**라 하루 손절 2 번 정지(`exits`) · 연속 손절 크기 축소 · 승률에 들고,
            진짜 결과(이어받음)는 빠진다 → 다음 포지션 크기가 한 단계 깎일 수 있다(진짜 돈).
            `CANCELLED`(돈이 움직이지 않은 결말)로 바꾸면 `ledger.closed` · `exits` · 연속 손절 ·
            수수료 맞춤이 모두 그 줄을 건너뛴다. 거래소 사실은 이어받은 줄이 들고 간다.
            원장 사본 하나 갈아 끼우는 산술이라 자원 비용은 없다.
        """
        twin = self._false_close_twin(size)
        if twin is None or twin.trade_id == adopted_id:
            return
        if closed_by_name > 0:
            self._log.warning(
                "live_false_close_kept",
                payload={
                    "trade_id": twin.trade_id,
                    "closed_by_name": closed_by_name,
                    "adopted": adopted_id,
                    "note": "우리 이름의 체결이 그 기록을 실제로 닫았다 — 진짜 청산 줄이라 "
                    "취소하지 않는다. 이어받은 포지션은 그 뒤에 생긴 다른 포지션이다",
                },
            )
            return
        self._session.ledger.replace(
            twin.closed(
                at=twin.closed_at or self._session.cursor,
                price=twin.entry,
                outcome=Outcome.CANCELLED,
            )
        )
        self._log.warning(
            "live_false_close_cancelled",
            payload={
                "trade_id": twin.trade_id,
                "was": twin.outcome.value,
                "exit": str(twin.exit_price),
                "adopted": adopted_id,
                "note": "거래소는 이 포지션을 닫은 적이 없다 — 원장이 먼저 닫은 줄을 취소로(돈 0)"
                " · 하루 정지 · 연속 손절 · 승률에서 뺀다 · 결과는 이어받은 줄이 든다",
            },
        )

    async def adopt(self) -> bool:
        """거래소에 **이미 열려 있는 포지션**을 원장으로 이어받는다.

        Returns:
            이어받았으면 True.

        Note:
            🔴 사용자 지적 2026-08-18: *"연결이 끊겨버리면 1차 익절이나 그런 대응 자체가
            불가능하잖아."* 맞다. `src/` 를 고치면 API 가 리로드되고 판이 새로 뜨는데,
            **원장은 비어 있고 거래소 포지션은 남는다.** 그 순간부터 아무도 그 포지션을
            관리하지 않는다 — 반익도, 본절 상향도, 손절 재장착도 멈춘다.

            ⭐ **계획을 지어내지 않는다. 거래소에서 되읽는다.** 우리가 걸어 둔 주문이
            계획을 그대로 들고 있기 때문이다:

            ```
            진입가   포지션 스냅샷의 entry_price
            손절     조건부 주문의 trigger price
            1차·목표  reduce_only 지정가 두 개 (방향에 따라 가까운 쪽이 1차)
            매매 id   주문 text `t-<id>-take_profit-1` 에서 되뽑는다
            ```

            ⛔ **손절을 못 찾으면 이어받지 않는다.** 손절 없이 원장에 넣으면 세션이
            그것을 관리 대상으로 여기면서 `planned_stop` 자리에 아무 값이나 들어간다 —
            그 값이 곧 주문이 된다 (절대 규칙 #4·#8). 그때는 감사(`ledger_mismatch`)가
            사람에게 넘긴다.

            ⚠️ **actor 는 SYSTEM 이 아니다.** 이 기록은 판정으로 만들어진 것이 아니라
            **주워 온 것**이므로 성과 표본에 섞이면 안 된다.
        """
        if not isinstance(self._orders, PositionAware):
            return False
        if any(item.outcome is Outcome.OPEN for item in self._session.ledger.records):
            return False
        try:
            held = await self._orders.position_snapshot(self.instrument)
        except Exception as exc:
            self._log.warning("live_adopt_unreadable", payload={"error": str(exc)[:140]})
            return False
        size = Decimal(str(held.get("size", "0") or "0"))
        if size == 0:
            return False

        stops: list[dict[str, str]] = []
        orders: list[dict[str, str]] = []
        # 🔴 T852 C8 — 조회 실패를 "없음" 으로 읽지 않는다. 예전에는 조건부 조회가 한 번 실패하면
        #    "조건부 손절 없음 — 입양 거부 … 콘솔 청산으로 정리한다" 가 떠, 멀쩡히 손절이 걸린
        #    포지션을 사람이 닫을 수 있었다. 걸린 주문 조회가 실패하면 남의 판 검사 · 목표 복구도
        #    건너뛰었다. 못 읽었으면 이번엔 이어받지 않고 다음에 다시 묻는다(60 초).
        try:
            if isinstance(self._orders, StopAware):
                stops = await self._orders.open_stops(self.instrument)
            if isinstance(self._orders, OrdersAware):
                orders = await self._orders.open_orders(self.instrument)
        except Exception as exc:
            self._log.warning("live_adopt_unreadable", payload={"error": str(exc)[:140]})
            return False

        # 🔴 T1225 — 원장이 방금 닫은 그 포지션을 **우리 이름의 청산 체결이 이미 다 닫았는데**
        #    조회가 옛 값을 보여 주는 것이면 고아가 아니다(2026-12-01 SOL). 이어받으면 진짜 청산
        #    줄을 거짓 청산으로 취소하고(아래 `_cancel_false_close`) 없는 포지션을 원장에 연다.
        twin, closed_by_name, last_close = await self._own_close_of(size)
        if self._read_lags_own_close(size, twin, closed_by_name, last_close):
            return False

        trigger = next(
            (Decimal(str(row["trigger_price"])) for row in stops if row.get("trigger_price")),
            None,
        )
        if trigger is None:
            trigger = self._stop_from_ledger(size)
        if trigger is None:
            # ⛔ 계획의 뿌리가 없다 — 지어내지 않고 사람에게 넘긴다.
            self._adopt_refused = (
                f"거래소 보유 {size}계약 · 조건부 손절 없음 — 입양 거부. "
                "원장이 모르는 포지션이라 화면 표에는 안 나온다. 콘솔 청산으로 정리한다"
            )
            self._log.error(
                "live_adopt_refused",
                payload={
                    "size": str(size),
                    "reason": "조건부 손절이 없어 계획을 복구할 수 없다",
                    "note": "감사가 adopt_refused 발견으로 올린다 — 콘솔에서 정리한다",
                },
            )
            return False
        armed = [row for row in stops if row.get("trigger_price")]
        if self._shared and len(armed) > 1:
            # 🔴 T320 — 조건부 손절이 여럿 = 몫이 여럿이다. 한 기록으로 합쳐 이어받으면 몫마다
            #    다른 손절 · 크기를 잃는다(첫 손절이 전량의 계획이 된다). 원장이 되살리지 못한
            #    몫은 사람이 본다 — 거래소의 몫 손절은 그대로 지킨다.
            self._adopt_refused = (
                f"거래소 보유 {size}계약 · 조건부 손절 {len(armed)}건(몫 여럿) — 한 기록으로 합쳐 "
                "이어받지 않는다. 몫 손절은 거래소에 남아 지킨다. 원장 복구는 사람이 한다"
            )
            self._log.error(
                "live_adopt_refused",
                payload={
                    "size": str(size),
                    "stops": len(armed),
                    "reason": "몫 여럿을 한 기록으로 합치지 않는다 (T320)",
                },
            )
            return False

        # 🔴 **남의 판 포지션을 주워 오지 않는다** (다중 RUN ③). Gate 무기한은 종목당
        #    포지션이 하나라, 두 판이 같은 종목을 돌면 거래소는 그것이 누구 것인지
        #    모른다 — 이름에 박힌 판 표식이 유일한 근거다 (T18 ⑤).
        #
        # ⚠️ **표식이 없으면 주워 온다.** 규격을 바꾸기 전에 나간 주문이 아직 떠 있을
        #    수 있고, 그때 거부하면 포지션이 고아가 된다 — 그쪽이 더 나쁘다.
        if self._run_key:
            tags = {run_of_text(str(row.get("text", ""))) for row in orders}
            tags.discard("")
            mine = run_tag(self._run_key)
            if tags and mine not in tags:
                self._log.error(
                    "live_adopt_not_mine",
                    payload={
                        "mine": mine,
                        "found": sorted(tags),
                        "note": "다른 판의 포지션이다 — 줍지 않는다 (다중 RUN ③)",
                    },
                )
                return False

        short = size < 0
        entry = Decimal(str(held.get("entry_price", "0") or "0"))
        # ⭐ **가까운 쪽이 1차다.** 숏은 목표가 아래에 있으므로 내림차순으로 세우고,
        #    롱은 위에 있으므로 오름차순으로 센다.
        legs = sorted(
            (Decimal(str(row["price"])) for row in orders if row.get("price")),
            reverse=short,
        )
        if legs:
            first, target = legs[0], legs[-1]
        else:
            # 🔴 익절 주문이 없다 = 추세 판(센티널 익절 생략)일 가능성이 가장 높다.
            #    trigger(손절가)를 익절로 적으면 롱의 익절이 진입 **아래**가 되어
            #    다음 걸음에 지정가가 즉시 크로스 → 포지션이 시장가로 청산된다
            #    (2026-08-26 발견). 센티널을 재구성해 "익절 없음"을 그대로 보존한다.
            risk = abs(entry - trigger)
            far = risk * SENTINEL_RR * 2
            first = target = entry - far if short else entry + far
        # 🔴 T332 후속(2026-09-30 22:39 KST 자동 전환 뒤 실측) — 몫 모드는 익절 주문이 없어
        #    `orders` 만 보면 **새 매매 id 를 만든다**. 그러면 T328 꼬리 비교(매매 8자)가 옛 손절과
        #    안 맞아 종목마다 조건부 손절이 둘이 됐다(XRP · LINK · CRV). 손절 이름에도 같은 매매 id
        #    가 박혀 있으므로 거기서도 되뽑는다 — 이어받은 기록이 옛 손절을 제 것으로 알아본다.
        trade_id = adopted_id([*orders, *stops])
        cost = load_cost_table(DEFAULT_CONFIG_PATH).for_market(self.instrument.market)
        # ⭐ T291 — 되읽은 포지션은 **그 방향을 드는 매매법**에 귀속한다. 한 세션에 1H 롱 · 4H 숏
        #    두 다리가 실리면 대표(롱 다리)로 적힌 숏은 자기 청산 규칙을 잃는다.
        #    매매법이 하나면 늘 대표다.
        keeper = self._session.book_for(Direction.SHORT if short else Direction.LONG)
        record = TradeRecord(
            trade_id=trade_id,
            playbook=keeper.attribution,
            actor=Actor.ADOPTED,
            direction=Direction.SHORT if short else Direction.LONG,
            placed_at=self._session.cursor,
            opened_at=self._session.cursor,
            entry=entry,
            planned_stop=trigger,
            planned_first=first,
            planned_target=target,
            outcome=Outcome.OPEN,
            cost_pct=cost.round_trip_pct,
            leverage=self._session.leg_leverage.get(
                keeper.attribution, self._session.ledger.leverage
            ),
        )
        # 🔴 T604(2026-10-27 실계좌) — 이어받은 포지션이 **실제로 만든 노출**(계약 x 승수 x 평단 ÷
        #    예산)을 `filled_leverage` 에 적는다(정상 진입의 `_record_filled_exposure` 와 같은
        #    자리).
        #    ⛔ 명세 · 예산을 못 읽으면 지어내지 않고 비워 둔 채 기록한다(규칙 #8).
        actual = await self._adopted_exposure(abs(size), entry, record.leverage)
        if actual is not None:
            record = dc_replace(record, filled_leverage=actual)
        if self._shared:
            # ⭐ T320 — 몫 하나로 이어받는다: 그 몫의 계약 수 = 거래소 전량(몫 손절이 그
            #    크기로 걸린다).
            record = dc_replace(record, contracts=int(abs(size)))
            if actual is not None:
                # 🔴 T604 — 몫 모드는 `leverage` 도 실측으로. 다리 선언 배율(2.25)을 적었더니 펀드
                #    장부가 SUSHI 청산 몫을 +1.77 로 더했는데 거래소 손익은 +0.80 이었다(장부 > 지갑
                #    +0.88). 손익률(`gain_pct`)이 `leverage` 를 곱하므로 의도가 아닌 사실을 적는다 —
                #    입양 기록에는 "의도" 가 없다. 몫 모드는 재레버가 꺼져(`share_mode_faults`)
                #    `held.leverage` 를 목표 크기로 읽는 곳이 없다. 몫 모드 밖은 재레버 목표가
                #    `leverage` 를 쓰므로 건드리지 않는다(반쯤 줄어든 포지션을 의도로 굳히지 않게).
                record = dc_replace(record, leverage=actual)
            # ⭐ 2026-10-01 — 남의 이름(콘솔 · 운영 스크립트)의 손절로 이어받았으면 봐 둔다.
            #    우리 몫 손절이 걸린 뒤 `_withdraw_foreign_stops` 가 거둬 손절을 하나로 만든다.
            foreign = foreign_stop_ids(armed, self._share_stop_key(record))
            if foreign:
                self._foreign_stops()[trade_id] = foreign
                self._log.info(
                    "live_adopt_foreign_stop",
                    payload={
                        "trade_id": trade_id,
                        "stops": foreign,
                        "note": "우리 키가 아닌 손절로 이어받는다 — 우리 손절이 선 뒤 거둔다",
                    },
                )
        if any(item.outcome is Outcome.OPEN for item in self._session.ledger.records):
            # T852 D8 — 위에서 조회를 기다리는 사이 걸음이 새 기록을 열었다. 겹쳐 이어받지 않는다.
            return False
        self._fired("adopt", f"거래소 포지션 {size} 계약을 원장으로 되읽었다")
        # 🔴 T852 C8 — "보낸 것" 표시를 원장에 넣기 **전에** 한다. 넣은 뒤 세션 등록이 던지면
        #    그 기록이 "아직 안 보낸 새 계획" 으로 읽혀 다음 걸음에 진입이 한 번 더 나간다
        #    (2026-09-30 XRP 사고와 같은 꼴).
        self._sent.add(trade_id)
        self._session.ledger.add(record)
        self._session.adopt(record)
        # ⭐ T606 ③ — 이 포지션을 원장이 먼저 닫아 둔 줄이 있으면(T599 거짓 청산) 취소로 바꾼다.
        #    T1225 — 우리 이름의 체결이 그 줄을 실제로 닫았으면 진짜 청산이다 — 그대로 둔다.
        self._cancel_false_close(size, trade_id, closed_by_name=closed_by_name)
        # 🔴 **이어받은 기록에 진입 주문을 보내지 않는다** (2026-09-30 실계좌 사고 · T332 후속).
        #    `_place()` 는 "열림 · 아직 안 보낸 · 체결 기록 없는" 원장 기록을 새 계획으로 보고
        #    진입을 보낸다. 되살린 기록은 `_revived_open` 으로 비켜 가지만 **입양 기록은 그 목록에
        #    없어** 다음 걸음에 진입이 한 번 더 나갔다 — XRP 32계약을 이어받은 뒤 14:00Z 에
        #    51계약을 또 사서 83계약 · 손절 51 이 됐다. 이 포지션은 이미 거래소에 있다 —
        #    보낸 것으로 표시해 `_place` 가 건드리지 않게 한다(손절은 `_guard_stop` 이 건다).
        self._sent.add(trade_id)
        self.placed[trade_id] = {
            "order_id": "adopted",
            "status": "adopted",
            "contracts": str(abs(size)),
        }
        self._log.info(
            "live_adopted",
            payload={
                "trade_id": trade_id,
                "direction": "숏" if short else "롱",
                "contracts": str(abs(size)),
                "entry": str(entry),
                "stop": str(trigger),
                "first": str(first),
                "target": str(target),
                "note": "거래소에서 되읽었다 — 판정으로 만든 기록이 아니다",
            },
        )
        return True

    async def _adopted_exposure(
        self, contracts: Decimal, entry: Decimal, intended: Decimal
    ) -> Decimal | None:
        """이어받은 포지션이 **실제로 만든 노출**(명목 ÷ 사이징 기준) — T604.

        `_record_filled_exposure` · `fund_replay.runner_rules.filled_exposure` 와 같은 식이다
        (저쪽이 이 모듈을 import 하므로 여기서 되가져오지 않는다).

        Args:
            contracts: 거래소 보유 계약 수(절댓값).
            entry: 거래소 평단.
            intended: 다리 선언 배율 — 기록에 같이 남겨 실측과의 차를 나중에 볼 수 있게.

        Returns:
            노출 배율. 계약 명세 · 사이징 기준을 못 읽거나 0 이면 None — 호출자가 선언 배율을
            그대로 둔다.

        Note:
            분모는 `sizing_base`(펀드 멤버면 예산)다 — 원장이 `margin_used` 에 같은 값을 적고
            `_walk_wallet` 이 `margin_used x gain_pct(leverage 곱)` 로 몫을 세므로, 여기 배율이
            실제 명목 ÷ 그 예산이어야 장부 몫 = 거래소 손익(수수료 · 펀딩 차 안)이 된다.
        """
        try:
            spec = await self._contract_spec()
            multiplier = Decimal(str(spec["quanto_multiplier"]))
            base = self._session.ledger.sizing_base
        except Exception as exc:
            self._log.warning(
                "live_adopt_exposure_unknown",
                payload={
                    "error": str(exc)[:140],
                    "note": "명세 · 예산을 못 읽어 선언 배율을 둔다(규칙 #8)",
                },
            )
            return None
        if contracts <= 0 or entry <= 0 or multiplier <= 0 or base <= 0:
            self._log.warning(
                "live_adopt_exposure_unknown",
                payload={
                    "contracts": str(contracts),
                    "entry": str(entry),
                    "multiplier": str(multiplier),
                    "sizing_base": str(base),
                    "note": "노출을 못 만든다 — 선언 배율을 둔다(규칙 #8)",
                },
            )
            return None
        actual = contracts * entry * multiplier / base
        self._log.info(
            "live_adopt_exposure",
            payload={
                "contracts": str(contracts),
                "entry": str(entry),
                "multiplier": str(multiplier),
                "sizing_base": str(base),
                "intended": str(intended),
                "filled": str(actual),
                "note": "이어받은 포지션의 실측 노출 = 명목 ÷ 예산 (T604 · 몫 모드는 손익률도)",
            },
        )
        return actual

    async def manual_adopt(self) -> dict[str, str]:
        """콘솔에서 **고아 포지션을 다시 이어받는다** (사용자 요구 2026-09-01).

        자동 이어받기(`adopt`)는 판이 뜰 때 **한 번만** 돈다. 매매법을 바꾸려고 판을
        지우고 새로 만들면 거래소 포지션이 남는데, 새 판의 원장이 그것을 모르면
        아무도 관리하지 않는 고아가 된다. 매번 판을 지웠다 다시 만들지 않고, 이
        창구가 `adopt` 를 **다시** 불러 그 포지션을 원장으로 되받는다.

        Returns:
            `{adopted, reason}`. `adopted` 가 `"yes"` 면 되받았다 — 다음 대조에서
            고아 경고가 풀린다. `"no"` 면 `reason` 이 왜인지 말한다 (손절이 없으면
            계획을 복구할 근거가 없으므로 콘솔 청산으로 정리해야 한다).

        Note:
            🔴 **스텝 락을 잡고 돈다.** 걸음 루프가 같은 원장을 건드리는 중에 이어받으면
            레코드가 꼬인다 (절대 규칙 #5·#8). `adopt` 는 원래 기동 시점(락 밖)에만
            불렸으므로, 도중에 부르는 이 경로는 직접 직렬화한다.

            ⛔ **손절을 못 찾으면 이어받지 않는다** — `adopt` 의 안전 규약을 그대로
            쓴다. 계획의 뿌리(조건부 손절)가 없으면 원장에 아무 값이나 넣지 않고
            사람에게 넘긴다 (절대 규칙 #4).

            ⚠️ **이미 원장이 보유 중이면 아무 일도 안 한다** — 그 경우는 고아가 아니라
            수량 불일치(naked)라 다른 손잡이(청산·탈출)의 몫이다.
        """
        async with self._stepping:
            self._adopt_refused = None
            ok = await self.adopt()
            if ok:
                await self._guard_adopted()  # T1225 — 이어받은 그 자리에서 손절
        if ok:
            return {"adopted": "yes", "reason": "거래소 포지션을 원장으로 되받았다 — 이제 관리한다"}
        if self._adopt_refused:
            return {"adopted": "no", "reason": self._adopt_refused}
        return {
            "adopted": "no",
            "reason": (
                "이어받을 것이 없다 — 거래소 포지션이 0 이거나 원장이 이미 관리 중이다. "
                "수량이 어긋난 것이면 청산·탈출으로 정리한다"
            ),
        }

    async def resync_ledger(self) -> dict[str, str]:
        """**원장을 지금 거래소 상태로 재정렬한다** — 복구 불가한 과거를 앵커한다 (2026-09-01).

        Returns:
            무엇을 옮겼는지 사람이 읽을 요약.

        Note:
            🔴 **왜 필요한가**: 재사용된 계정에 며칠치가 쌓이고 원장이 재개(resume)로
            낡으면, 원장 실현도 거래소 귀속도 어느 것도 진짜가 아닌 **복구 불가** 상태가
            된다. 외과적으로 과거를 고칠 수 없으니, 사람이 이 버튼을 눌러 *"지금 거래소
            상태"* 에 앵커한다 — 과거 fiction 은 버리고 **지금부터 정확히** 추적한다.

            ⭐ **비파괴다.** 원장 기록은 안 지운다(감사 추적용). 대신:
            - `audit_since = now` — 감사가 지금 이전 청산을 무시한다.
            - `realized_anchor = 지금 실현` — 표시·대조가 *지금 이후 실현*만 센다.
            - 거래소 포지션을 다시 이어받고(adopt), 갈림 플래그를 푼다.

            ⛔ **리셋이 아니다.** 거래소 계정·돈·포지션은 안 건드린다 — 우리 회계의
            기준점만 지금으로 옮긴다.
        """
        now = datetime.now(UTC)
        self._session.audit_since = now
        self._session.realized_anchor = self._session.ledger.realized_cash
        self._session.verified_realized = None
        # 거래소 포지션을 원장이 다시 알게 한다 (있으면). 손절 없으면 adopt 가 거부하지만
        # 워터마크·앵커는 이미 잡혔으므로 재정렬 자체는 성립한다.
        adopted = False
        with contextlib.suppress(Exception):
            adopted = await self.adopt()
        if adopted:
            await self._guard_adopted()  # T1225 — 이어받은 그 자리에서 손절
        # 갈림 플래그를 푼다 — 앵커로 회계 대조가 지금부터 다시 시작한다.
        self._session.accounting_ok = True
        self._session.reconciled = True
        self._log.warning(
            "live_ledger_resynced",
            payload={
                "at": now.isoformat(),
                "realized_anchor": str(self._session.realized_anchor),
                "readopted": str(adopted),
                "note": "복구 불가한 과거를 버리고 지금 거래소 상태에 앵커했다 — 계정은 안 건드림",
            },
        )
        return {
            "resynced": "yes",
            "anchor": str(self._session.realized_anchor),
            "readopted": "yes" if adopted else "no",
        }

    async def _recover_pending_exits(self) -> None:
        """재시작 뒤 **원장은 닫았는데 거래소는 아직 보유중**인 청산을 마무리한다 (§C · F3).

        Note:
            🔴 **왜 필요한가**: 세션이 신호로 전량 청산을 결정하면 원장은 그 자리에서
            `SIGNAL_EXIT` 로 닫고(손익 확정), `_apply_exit` 가 메이커 지정가로 거래소
            포지션을 닫는다. 그 대기 상태(`_maker_exit`)는 **메모리에만** 있어서 `src/`
            리로드·재시작이면 소멸한다 — 그러면 `_expire_maker_exit` 가 안 돌아 지정가가
            영영 안 채워진 채 남고, **원장은 이익을 찍었는데 거래소는 포지션을 든** 고아가
            된다. 사용자가 매매법을 바꾸느라 리로드할 때마다 이 창이 열렸다.

            ⭐ **되받기(`adopt`)가 아니라 마무리다.** 전략은 이미 나가기로 결정했으므로
            그 결정을 존중해 **닫는다** — 다시 여는 것은 청산한 매매를 되살리는 일이다.
            그래서 `adopt`(재개)와 배타적으로, 원장 마지막이 `SIGNAL_EXIT` 이고 거래소
            방향이 그와 같을 때만 여기서 처리한다.

            ⭐ **기존 만료 경로를 그대로 탄다.** `_maker_exit` 에 **이미 만료된** 순번으로
            등록해, 다음 걸음의 `_expire_maker_exit` 가 스냅샷을 다시 확인하고 시장가로
            마무리한다(또는 그새 채워졌으면 정리만). 새 집행 로직을 만들지 않는다.

            ⛔ 실패해도 던지지 않는다 — 청산 마무리는 리스크 **감소** 행동이라 다음
            걸음이 다시 시도한다 (절대 규칙 #8-1).
        """
        if self.observe_only or not isinstance(self._orders, PositionAware):
            return
        if any(item.outcome is Outcome.OPEN for item in self._session.ledger.records):
            return  # 열린 기록이 있으면 재개(adopt)·대조(reconcile)의 몫이다
        try:
            snapshot = await self._orders.position_snapshot(self.instrument)
        except Exception as exc:
            self._log.warning("recover_exit_unreadable", payload={"error": str(exc)[:140]})
            return
        size = held_size(snapshot)
        if size == 0:
            return  # 거래소도 비었다 — 청산이 끝났다
        # 🔴 T852 D6 — **가장 최근에 닫힌 기록**이 신호 · 시간 청산이고 그것이 최근일 때만 마무리
        #    한다(설명 그대로 "원장 마지막"). 예전에는 과거 아무 신호 · 시간 청산 기록이나 잡아,
        #    이어받기가 "지어내지 않고 사람에게 넘긴다" 고 거부한 포지션(저장 전에 죽은 새 진입 ·
        #    주인 모를 계약)을 며칠 전 기록을 핑계로 통째로 시장가로 닫을 수 있었다.
        done = [
            item
            for item in self._session.ledger.records
            if item.closed_at is not None and item.outcome not in _NOT_REALISED
        ]
        last = max(done, key=lambda item: cast("datetime", item.closed_at), default=None)
        exited = (
            last
            if last is not None
            and last.outcome in (Outcome.SIGNAL_EXIT, Outcome.TIME_EXIT)  # 411차 시간 청산도
            and datetime.now(UTC) - cast("datetime", last.closed_at) <= ADOPT_STOP_LOOKBACK
            else None
        )
        if exited is None:
            return  # 마지막이 신호청산이 아니면 다른 상황 — 대조에 맡긴다
        long_held = size > 0
        if (exited.direction is Direction.LONG) != long_held:
            return  # 방향이 다르다 — 그 청산의 잔량이 아니다
        if exited.trade_id in self._maker_exit:
            return  # 이미 대기줄에 있다
        # 🔴 **이미 만료된** 순번으로 넣는다 — 다음 `_expire_maker_exit` 가 곧장
        #    시장가로 마무리한다 (bars 가 0 이어도 성립: now - placed = bars+1 >= bars).
        bars = self._session.playbook.maker_exit_bars
        self._maker_exit[exited.trade_id] = (self._step_seq() - bars - 1, abs(size))
        self._fired(
            "recover_exit",
            f"재시작 복구 — 원장은 닫았는데 거래소가 {size:+d} 계약 보유중, 청산을 마무리한다",
        )
        self._log.warning(
            "live_recover_pending_exit",
            payload={
                "trade_id": exited.trade_id,
                "size": str(size),
                "note": "메이커 청산 대기가 재시작으로 사라졌다 — 시장가로 마무리한다 (§C)",
            },
        )

    async def reconcile(self) -> bool:
        """거래소가 **이미 닫은** 포지션을 원장에도 닫는다.

        Returns:
            닫았으면 True.

        Note:
            🔴 사용자 지적 2026-08-18: *"실제 주문은 이미 손절 난 상태야. (…) 현재
            화면에서는 해당 포지션을 보유 중인걸로 보여."*

            청산 판정(`Session._settle`)은 **진입 축 봉이 마감돼야** 도는데, 브로커측
            조건부 손절은 **가격이 닿는 순간** 발동한다. 그 사이 최대 한 봉(15분) 동안
            원장은 "보유중", 거래소는 "없음" 이다 — 화면이 그 시간 내내 거짓말한다.

            ⭐ **30초마다 돈다** (`_keep_probing`). 판정 주기와 무관하게 사실을 따라가는
            일이므로 봉을 기다릴 이유가 없다.

            ⛔ **청산가를 지어내지 않는다.** 거래소 체결 이력에서 실제 체결가를 읽고,
            못 찾으면 닫지 않고 감사에 맡긴다 (절대 규칙 #4·#8).

            ⚠️ 이것은 **판정이 아니다.** 진입 판단은 여전히 봉 마감에서만 돈다 —
            그 둘을 섞으면 라이브와 백테스트가 다른 규칙으로 돌게 된다 (절대 규칙 #5).

            T1180 — 그림자 판이 스스로 낸 종이 매매로 상태 파일과 갈렸으면 건너뛴다
            (`shadow_trace` · 그림자가 아니면 늘 빈 값이라 이 줄은 아무 일도 안 한다).
        """
        if self._shadow_skip("reconcile"):
            return False
        if self._shared:
            return await self._reconcile_shares()
        held = next(
            (item for item in self._session.ledger.records if item.outcome is Outcome.OPEN),
            None,
        )
        if held is None:
            # T831 — 원장이 다른 길로 닫혔으면 그 0 의 시각은 다음 매매의 증거가 아니다.
            self._zero_seen_at = None
            return False
        if not isinstance(self._orders, PositionAware):
            return False
        try:
            snapshot = await self._orders.position_snapshot(self.instrument)
        except Exception as exc:
            self._log.warning("live_reconcile_unreadable", payload={"error": str(exc)[:140]})
            return False
        if Decimal(str(snapshot.get("size", "0") or "0")) != 0:
            self._zero_seen_at = None
            return False

        # 🔴 T599 — 이름 있는 청산 체결이 없으면 0 이 이어질 때까지 기다린다(조회 지연 · 진입 오인)
        fill = await self._closing_fill(held.trade_id, named_only=True)
        named = fill is not None
        if fill is None:
            if not self._zero_confirmed():
                return False
            fill = await self._closing_fill(held.trade_id)
        if fill is None:
            self._log.error(
                "live_reconcile_no_fill",
                payload={
                    "trade_id": held.trade_id,
                    "note": "거래소는 비었는데 체결가를 못 찾았다 — 감사가 사람에게 넘긴다",
                },
            )
            return False
        zero_seen = cast("datetime | None", getattr(self, "_zero_seen_at", None))

        long_side = held.direction is Direction.LONG
        gained = (fill > held.entry) if long_side else (fill < held.entry)
        # 🔴 **청산인지 먼저 묻는다** (T14-2). 포지션이 사라진 것만으로는 우리 손절이
        #    체결된 것과 구별되지 않는데, 둘은 손익이 전혀 다른 사건이다.
        outcome = Outcome.TAKE_PROFIT if gained else Outcome.STOP_LOSS
        if not gained and await self._was_liquidated():
            outcome = Outcome.LIQUIDATED
            self._fired("liquidation", f"강제청산 — 진입 {held.entry} · 청산 {fill}")
        done = held.closed(at=datetime.now(UTC), price=fill, outcome=outcome)
        self._fired("reconcile", f"거래소가 먼저 닫았다 — {outcome.value} @ {fill}")
        self._zero_seen_at = None
        self._session.ledger.replace(done)
        self._session.release()
        await self._align_fee(done.trade_id)
        await self._book_adds()
        self._log.info(
            "live_reconciled",
            payload={
                "trade_id": held.trade_id,
                "entry": str(held.entry),
                "exit": str(fill),
                "outcome": done.outcome.value,
                "note": "거래소가 먼저 닫았다 — 봉 마감을 기다리지 않고 따라잡았다",
            },
        )
        # 🔴 T831 — 목표 지정가로 닫혔으면 조건부 손절이, 손절로 닫혔으면 목표 지정가가 남는다.
        await self._sweep_after_close("거래소 청산 뒤")
        # T832 — 까닭은 **거둔 뒤에** 남긴다(기록이 손절 거두기를 늦추지 않게).
        await self._note_close_basis(
            done,
            path="reconcile",
            basis={
                "on_exchange": "0",
                "fill_from": "이름 있는 청산 체결" if named else "가장 최근 청산 체결",
                "zero_first_seen": zero_seen,
                "zero_waited_s": (
                    round((done.closed_at - zero_seen).total_seconds(), 1)
                    if zero_seen is not None and done.closed_at is not None
                    else None
                ),
                "liquidated": outcome is Outcome.LIQUIDATED,
            },
        )
        return True

    async def _sweep_after_close(self, why: str) -> None:
        """거래소 포지션이 0 인 채로 원장을 닫았다 — 남은 손절 · 줄이는 주문을 거둔다 (T831).

        Args:
            why: 로그에 남길 까닭.

        Note:
            🔴 2026-11-11 H_USDT: 목표 지정가가 거래소에서 체결돼 포지션이 0 이 됐는데, 원장을 닫은
            길(대조 · 목표 닿음 감시)이 조건부 손절(크기 0 = "포지션 전량 닫기")을 안 거뒀다. 판이
            다시 뜰 때(판 시작 청소)까지 남았고, 그 사이 같은 종목에 새 포지션이 생기면 그 손절이 새
            포지션을 통째로 닫는다.

            ⭐ `sweep` 은 거래소 포지션이 **정말 0 일 때만** 거둔다 — 살아 있는 손절은 안 지운다.
            ⛔ 실패해도 던지지 않는다 — 원장 닫기는 끝났고, 판 시작 청소가 받침이다.
        """
        if getattr(self, "observe_only", False):
            return
        try:
            await sweep(self._orders, self.instrument, why=why)
        except Exception as exc:
            self._log.warning(
                "live_leftover_sweep_failed",
                payload={
                    "why": why,
                    "error": str(exc)[:160],
                    "note": "남은 손절 · 목표 주문을 못 거뒀다 — 판 시작 청소가 다시 본다",
                },
            )

    async def _reconcile_shares(self) -> bool:
        """몫 대조 한 번 — 끝난 주문 목록 · 발동 조건부 주인 표를 **한 번만** 읽어 몫마다 나눠 쓴다.

        Returns:
            하나라도 닫았으면 True (`_reconcile_shares_once`).

        Note:
            🔴 T831 — 몫마다 같은 목록을 따로 읽어 포지션 0 일 때 몫 수 x 2 번씩 거래소 · DB 를
            불렀다. 이 안에서는 주문을 새로 내지 않으므로(거두기만) 한 번 읽은 끝난 주문 목록이
            유효하다. 거래소가 비었고 열린 몫이 없으면 남은 손절 · 줄이는 주문도 거둔다.

            ⛔ 기억은 **이 태스크 안에서만** 보인다(`ContextVar`). 대조는 30 초 점검 태스크에서도
            자물쇠 없이 돌기 때문에, 러너 속성에 두면 같은 때 걸음 태스크의 청산 판단이 낡은 목록을
            읽어 남의 몫을 팔 수 있었다(Fable 점검 4번). 체결 여부를 가르는 판단
            (`_tp_after_failed_cancel`)은 기억을 쓰지 않고 늘 새로 읽는다.
        """
        token = _RECONCILE_MEMO.set({id(self): {"recent": None, "owners": {}}})
        notes: list[tuple[TradeRecord, dict[str, object]]] = []
        try:
            closed = await self._reconcile_shares_once(notes)
        finally:
            _RECONCILE_MEMO.reset(token)
        if closed and not any(
            item.outcome is Outcome.OPEN for item in self._session.ledger.records
        ):
            await self._sweep_after_close("거래소 청산 뒤(몫)")
        # T832 — 까닭은 **거둔 뒤에** 남긴다(기록이 손절 거두기를 늦추지 않게).
        for done, basis in notes:
            await self._note_close_basis(done, path="reconcile_share", basis=basis)
        return closed

    async def _reconcile_shares_once(
        self, notes: list[tuple[TradeRecord, dict[str, object]]] | None = None
    ) -> bool:
        """몫 모드(T320 P4)의 `reconcile` — 거래소가 **먼저 닫은 몫**만 원장에서 닫는다.

        Args:
            notes: 닫은 몫마다 `(닫힌 기록, 그 판단에 쓴 사실)` 을 여기 담는다(T832 · 부른 쪽이
                남은 주문을 거둔 뒤 `event_logs` 에 적는다). None 이면 담지 않는다.

        Returns:
            하나라도 닫았으면 True.

        Note:
            🔴 몫 손절은 그 크기만 닫으므로 포지션이 0 이 아니라 **줄어든다**. 줄어든 것이
            어느 몫인지는 그 몫의 조건부 손절(text = 몫 키)이 거래소에서 **사라졌는가**로
            가린다 — 걸려 있는 손절은 아직 발동하지 않았다. 사라진 몫들의 계약 합이 줄어든
            양과 **정확히 같을 때만** 닫는다.

            ⛔ 다르면(부분 체결 · 사람 개입 · 만료된 손절) 추정하지 않는다(D2) — `share_mismatch` 를
            남겨 감사가 알리고 새 진입을 막는다. 손절이 남은 몫은 계속 지켜진다.

            ⚠️ 체결 직후 포지션 조회는 늦게 따라온다(P0) — 줄었는데 사라진 손절이 없거나, 손절은
            사라졌는데 아직 안 줄었으면 이번엔 아무것도 안 한다(다음 점검이 다시 본다).

            포지션이 0 이면 전부 나갔다 — 손절이 남았어도 지킬 것이 없으니 닫는다(강제청산이면 전부
            `LIQUIDATED`). 청산가는 그 몫의 체결에서만 읽는다(`_share_closing_fill`) — 못 찾으면
            그 몫은 닫지 않는다(규칙 #4 · #8).
        """
        shares = [item for item in self._session.ledger.records if item.outcome is Outcome.OPEN]
        if not shares:
            self._zero_seen_at = None  # T831 — 열린 몫이 없으면 그 0 의 시각은 낡은 것이다
            return False
        if not isinstance(self._orders, PositionAware):
            return False
        try:
            size = abs(held_size(await self._orders.position_snapshot(self.instrument)))
        except Exception as exc:
            self._log.warning("live_reconcile_unreadable", payload={"error": str(exc)[:140]})
            return False
        owed = sum(self._share_contracts(item) for item in shares)
        # 🔴 T1225 결정 2 — 청산을 미룬 몫(원장은 닫음 · 그 몫 손절은 걸려 있음)의 계약도
        #    거래소에 있다. 안 세면 "다른 몫 손절이 방금 발동해 내 청산을 미뤘다" 꼴에서 줄어든
        #    양이 사라진 손절의 몫과 안 맞아(D2) 그 몫을 원장에서 끝내 못 닫고, 미룬 청산도
        #    풀리지 않는다.
        parked = await self._parked_contracts()
        if parked is None:
            return False  # 조건부 목록을 못 읽었다 — 다음 점검이 다시 본다
        owed += parked
        if size:
            self._zero_seen_at = None
        # 🔴 T826 A1 — 계약 수를 모르는(0) 몫이 섞이면 `size` 대 `owed` 산수가 뜻을 잃는다. 다른
        #    몫의 익절 지정가가 체결돼 줄어든 크기가 "아는 몫 합" 과 우연히 같아져 일치로 읽혔다.
        #    그때는 수량을 안 보고 **이름 있는 체결**이 있는 몫만 닫는다.
        proven: dict[str, Decimal] = {}
        if size > 0 and any(self._share_contracts(item) <= 0 for item in shares):
            proven = await self._shares_closed_by_name(
                [item for item in shares if self._share_contracts(item) > 0]
            )
            if not proven:
                return False  # 증거 없음 — 경보(`panic_share_unknown` 등)는 그대로 둔다
        elif size == owed and size > 0:
            self._share_mismatch = ""
            return False
        elif size > owed:
            return False  # 주인 없는 계약 — 감사(`share_size_mismatch`)가 연속으로 보면 막는다
        if proven:
            gone = [item for item in shares if item.trade_id in proven]
        elif size == 0:
            gone = shares
            # 🔴 T599 — 몫마다 이름 있는 청산 체결(발동한 손절 `ao-` · 우리 청산)이 없으면 0 이
            #    이어질 때까지 기다린다. 조회 지연에 진입 체결을 청산가로 잡은 사고(10-23 SUSHI).
            named = [await self._share_closing_fill(item, sole=False) for item in gone]
            if any(fill is None for fill in named) and not self._zero_confirmed():
                return False
        else:
            if not isinstance(self._orders, StopAware):
                return False
            try:
                stops = await self._orders.open_stops(self.instrument)
            except Exception as exc:
                self._log.warning("live_reconcile_unreadable", payload={"error": str(exc)[:140]})
                return False
            # T328 — 러너가 붙잡은 손절 id 가 있으면 **그 id 가 사라졌는가**로 본다. 표식이 달라진
            #    옛 손절(고아)이 남아 있어도 이 몫은 나간 것이다(고아는 닫는 길에서 거둔다). id 를
            #    모르면(재시작) 판 표식이 달라진 손절도 "살아 있다" 로 센다(꼬리 비교).
            alive_ids = {str(row.get("id", "")) for row in stops} - {""}
            alive = [str(row.get("text", "")) for row in stops]
            # T814 — 목표 지정가로 나간 몫은 손절이 남아 있다. 그 몫 이름의 체결로 가린다.
            target_done = {
                item.trade_id for item in shares if await self._share_target_filled(item)
            }
            gone = [
                item
                for item in shares
                if self._share_stop_gone(item, alive_ids, alive) or item.trade_id in target_done
            ]
            if not gone:
                return False  # 조회 지연 — 손절은 다 걸려 있다
            dropped = owed - size
            if sum(self._share_contracts(item) for item in gone) != dropped:
                self._share_mismatch = (
                    f"거래소 {size} · 몫 합 {owed} · 손절이 사라진 몫 "
                    f"{', '.join(item.trade_id for item in gone)} — 어느 몫이 나갔는지 못 가른다"
                )
                self._log.error(
                    "live_share_reconcile_ambiguous",
                    payload={
                        "on_exchange": size,
                        "owed": owed,
                        "gone": [item.trade_id for item in gone],
                        "note": "추정하지 않는다(D2) — 새 진입을 막고 사람에게 넘긴다",
                    },
                )
                return False
        if not proven:
            self._share_mismatch = ""  # 모르는 몫이 남아 있으면 합은 여전히 안 맞는다 — 안 지운다
        liquidated = size == 0 and await self._was_liquidated()
        zero_seen = cast("datetime | None", getattr(self, "_zero_seen_at", None))
        how = (
            "이름 있는 체결(계약 수 모르는 몫이 섞임)"
            if proven
            else "거래소 포지션 0"
            if size == 0
            else "그 몫의 손절 · 목표 주문이 사라짐"
        )
        closed_any = False
        for held in gone:
            fill = proven.get(held.trade_id)
            by_name = fill is not None
            # T852 C7 — **무엇이 닫았나**도 같이 받는다(같은 조회 · 대조 안에서는 기억을 쓴다).
            found, cause = await self._share_closing(
                held, sole=fill is None and len(gone) == 1 and len(shares) == 1
            )
            if fill is None:
                fill = found
            if fill is None:
                self._log.error(
                    "live_reconcile_no_fill",
                    payload={
                        "trade_id": held.trade_id,
                        "share": True,
                        "note": "거래소가 그 몫을 닫았는데 체결가를 못 찾았다 — "
                        "감사가 사람에게 넘긴다",
                    },
                )
                continue
            outcome = exchange_outcome(held, fill, cause, liquidated=liquidated)
            done = held.closed(at=datetime.now(UTC), price=fill, outcome=outcome)
            self._fired("reconcile", f"거래소가 몫을 먼저 닫았다 — {outcome.value} @ {fill}")
            self._zero_seen_at = None
            self._session.ledger.replace(done)
            self._session.release(leg=held.playbook)
            # 🔴 T328 — 거래소가 이 몫을 닫았으면(손절 발동 · 강제 청산) **이 몫 이름의 손절 잔재를
            #    거둔다**. 발동한 손절은 이미 사라졌지만 판 표식이 달라진 옛 손절(펀드 전환 ·
            #    되살리기)이 남아 다음 포지션을 옛 값에서 닫을 수 있다. 실패해도 나가는 길을 막지
            #    않는다(규칙 #8-1).
            withdrawn = False
            with contextlib.suppress(Exception):
                withdrawn = await self._withdraw_share_orders(held)
            self._tp_done_map().pop(held.trade_id, None)
            if not withdrawn:
                self._queue_withdraw_retry(held)  # T831 — 원장은 닫혔으니 아무도 다시 안 본다
            self._share_stop_ids.pop(held.trade_id, None)
            await self._align_fee(done.trade_id)
            closed_any = True
            if notes is not None:
                notes.append(
                    (
                        done,
                        {
                            "on_exchange": size,
                            "shares_owed": owed,
                            "gone_by": how,
                            "fill_from": (
                                "이름 있는 체결"
                                if by_name
                                else "그 몫 이름의 체결(혼자 남은 몫이면 가장 최근 체결)"
                            ),
                            "contracts": self._share_contracts(held),
                            "zero_first_seen": zero_seen if size == 0 else None,
                            "liquidated": outcome is Outcome.LIQUIDATED,
                        },
                    )
                )
            self._log.info(
                "live_reconciled",
                payload={
                    "trade_id": held.trade_id,
                    "entry": str(held.entry),
                    "exit": str(fill),
                    "outcome": done.outcome.value,
                    "share": True,
                    "contracts": self._share_contracts(held),
                    "note": "거래소가 그 몫을 먼저 닫았다 — 다른 몫은 그대로",
                },
            )
        if closed_any:
            await self._book_adds()
        return closed_any

    def _share_stop_gone(self, item: TradeRecord, alive_ids: set[str], alive: list[str]) -> bool:
        """이 몫의 조건부 손절이 거래소에 걸린 목록에서 사라졌나 (T328).

        Args:
            item: 몫 기록.
            alive_ids: 걸려 있는 조건부 id 들.
            alive: 걸려 있는 조건부 text 들.

        Returns:
            러너가 붙잡은 id 가 있으면 그 id 가 없을 때 True. id 를 모르면(재시작) 같은 몫 키의
            text 가 없을 때 True.
        """
        tracked = self._share_stop_ids.get(item.trade_id, "")
        if tracked:
            return tracked not in alive_ids
        return not any(same_share(text, self._share_stop_key(item)) for text in alive)

    async def _fired_stop_owners_memo(self, filled: Sequence[Mapping[str, str]]) -> dict[str, str]:
        """`_fired_stop_owners` — 몫 대조 한 번 안에서는 같은 체결 묶음에 한 번만 묻는다 (T831)."""
        scope = _RECONCILE_MEMO.get()
        entry = None if scope is None else scope.get(id(self))
        if entry is None:
            return await self._fired_stop_owners(filled)
        memo = cast("dict[tuple[str, ...], dict[str, str]]", entry["owners"])
        key = tuple(str(row.get("text", "")) for row in filled)
        if key not in memo:
            memo[key] = await self._fired_stop_owners(filled)
        return memo[key]

    async def _fired_stop_owners(self, filled: Sequence[Mapping[str, str]]) -> dict[str, str]:
        """발동한 조건부(`ao-{id}`) id → 그 손절의 주인 몫 id — 기억과 저장소(`stop_owners`)에서."""
        return (await self._fired_stop_owners_read(filled))[0]

    async def _fired_stop_owners_read(
        self, filled: Sequence[Mapping[str, str]]
    ) -> tuple[dict[str, str], bool]:
        """`_fired_stop_owners` + 저장소를 **읽었나** (T1225 독립 검토 발견 4).

        Args:
            filled: 발동한 조건부 체결 줄들.

        Returns:
            (주인 표 · 저장소를 읽었거나 저장소가 없으면 참). 저장소가 던지면 기억만으로 만든 표와
            거짓 — 덮기 근거처럼 "덜 세면 위험한" 쪽은 이것을 보고 근거를 버린다.
        """
        fired = [str(row.get("text", ""))[3:] for row in filled]
        fired = [item for item in fired if item]
        owners = {stop_id: trade for trade, stop_id in self._share_stop_ids.items() if stop_id}
        # T1225 — 이 판이 건 덮기 손절도 근거 매매의 것이다(저장소가 없을 때의 받침 · 있으면
        # 같은 답).
        covers = self._cover_map().items()
        owners.update({stop_id: trade for trade, (stop_id, _n) in covers if stop_id})
        read = True
        if self._store is not None:
            try:
                owners.update(await self._store.stop_owners(fired))
            except Exception:
                read = False
        return owners, read

    async def _shares_closed_by_name(self, known: Sequence[TradeRecord]) -> dict[str, Decimal]:
        """계약 수 모르는 몫이 섞였을 때 **이름 있는 체결**이 있는 몫만 나간 것으로 본다 (T826 A1).

        Args:
            known: 계약 수를 아는 열린 몫들.

        Returns:
            나간 몫 id → 그 몫을 닫은 체결가. 증거가 없는 몫은 빠진다.

        Note:
            🔴 계약 수 0(모름)인 몫이 있으면 거래소 크기와 몫 합을 맞대는 산수가 뜻을 잃는다. 다른
            몫의 익절 지정가가 체결돼 줄어든 크기가 우연히 "아는 몫 합" 과 같아져 일치로 읽혔고,
            감시가 같은 몫을 시장가로 한 번 더 닫아 **모르는 몫의 물량**을 팔았다(T826 4 번 A1 ·
            합성). 손절이 발동해도 같은 꼴이다 — 못 알아보고 그 손절을 남의 물량에 다시 건다.
            그래서 이 길은 수량을 안 보고 증거 둘만 받는다:

            - 이 몫 이름의 목표 지정가(`-tp-`)가 몫 크기만큼 체결됐다.
            - 이 몫의 손절이 걸린 목록에서 사라졌고, 발동한 그 손절(`ao-{조건부 id}` · 주인이 이
              몫)의 체결이 있다.

            ⛔ 반익 · 옛 청산처럼 매매 id 만 든 체결로는 닫지 않는다 — 원장만 닫고 그 몫의 손절을
            거두는 쪽이 더 위험하다(규칙 #4 · #8). 조회가 실패하면 아무것도 닫지 않는다.
        """
        if not known or not hasattr(self._orders, "recent_orders"):
            return {}
        try:
            rows = cast(
                "list[dict[str, str]]",
                await self._orders.recent_orders(self.instrument),  # type: ignore[attr-defined]
            )
        except Exception as exc:
            self._log.warning("live_reconcile_unreadable", payload={"error": str(exc)[:140]})
            return {}
        filled = [row for row in rows if row.get("fill_price")]
        alive_ids: set[str] | None = None
        alive: list[str] = []
        if isinstance(self._orders, StopAware):
            try:
                stops = await self._orders.open_stops(self.instrument)
            except Exception as exc:
                self._log.warning("live_reconcile_unreadable", payload={"error": str(exc)[:140]})
            else:
                alive_ids = {str(row.get("id", "")) for row in stops} - {""}
                alive = [str(row.get("text", "")) for row in stops]
        owners = await self._fired_stop_owners(filled)
        out: dict[str, Decimal] = {}
        for held in known:
            price = self._share_target_fill(held, filled)
            if (
                price is None
                and alive_ids is not None
                and self._share_stop_gone(held, alive_ids, alive)
            ):
                for row in filled:
                    text = str(row.get("text", ""))
                    if (
                        closes_side(row, held.direction)
                        and text.startswith("ao-")
                        and owners.get(text[3:]) == held.trade_id
                    ):
                        with contextlib.suppress(Exception):
                            price = Decimal(str(row["fill_price"]))
                        break
            if price is not None:
                out[held.trade_id] = price
        return out

    def _share_target_fill(
        self, held: TradeRecord, filled: Sequence[Mapping[str, str]]
    ) -> Decimal | None:
        """이 몫의 목표 지정가가 몫 크기만큼 체결됐으면 그 체결가 (T814 · T826 A1).

        Args:
            held: 몫 기록.
            filled: 체결가가 있는 `recent_orders` 줄들(최근 순).

        Returns:
            가장 최근 목표 체결 줄의 체결가. 체결 합이 몫 크기에 못 미치면 None.
        """
        mine = [
            row
            for row in filled
            if self._names_mine(str(row.get("text", "")), held, "tp")
            and closes_side(row, held.direction)
        ]
        done = sum(
            abs(int(str(row.get("size") or 0))) - abs(int(str(row.get("left") or 0)))
            for row in mine
        )
        if not mine or done <= 0 or done < self._share_contracts(held):
            return None
        with contextlib.suppress(Exception):
            return Decimal(str(mine[0]["fill_price"]))
        return None

    async def _share_closing_fill(self, held: TradeRecord, *, sole: bool) -> Decimal | None:
        """그 **몫**을 닫은 체결가 — `_share_closing` 의 값만 (T320 P4)."""
        return (await self._share_closing(held, sole=sole))[0]

    async def _share_closing(self, held: TradeRecord, *, sole: bool) -> tuple[Decimal | None, str]:
        """그 **몫**을 닫은 체결가와 **무엇이 닫았나** — 몫 모드(T320 P4)의 `_closing_fill`.

        Args:
            held: 거래소가 닫은 몫.
            sole: 열린 몫이 이것 하나뿐이었나 — 그때만 가장 최근 체결로 물러선다(예전 길).

        Returns:
            `(체결가, 까닭)`. 까닭은 `"stop"`(이 몫의 손절이 발동) · `"target"`(이 몫의 목표
            지정가 체결) · `""`(우리 시장가 청산 · 이름 없는 체결 — 가격으로 가른다). 못 찾으면
            `(None, "")`.

        Note:
            🔴 한 포지션에 몫이 여럿이면 "가장 최근 체결" 은 남의 몫 체결일 수 있다. 그래서 이 몫의
            것임을 **이름으로** 확인한 행만 쓴다 — 이름에 매매 id(우리가 보낸 청산 · text 가 남은
            조건부), 또는 `ao-{조건부 id}` 인데 그 id 가 이 몫의 손절(기억 · 저장소
            `stop_owners`)일 때.

            까닭은 결과 이름을 정하는 데 쓴다(`exchange_outcome` · T852 C7) — 같은 줄에서 읽으니
            거래소 조회가 늘지 않는다.
        """
        if not hasattr(self._orders, "recent_orders"):
            return None, ""
        try:
            rows = await self._recent_rows()
        except Exception as exc:
            self._log.warning(
                "live_closing_fill_lookup_failed",
                payload={"trade": held.trade_id, "error": str(exc)[:120]},
            )
            return None, ""
        filled = [row for row in rows if row.get("fill_price")]
        owners = await self._fired_stop_owners_memo(filled)
        for row in filled:
            text = str(row.get("text", ""))
            if not closes_side(row, held.direction):
                continue  # T599 — 진입과 같은 방향 체결(진입 자신 · 옛 형식 이름)은 청산이 아니다
            fired = text.startswith("ao-") and owners.get(text[3:]) == held.trade_id
            if (
                # T831 — 매매 id 앞자리 + 청산 종류(목표 · 손절 · 우리 시장가 청산 `cl`)
                names_exit_of(text, held.trade_id)
                or self._names_mine(text, held, "tp")  # T814 — 목표 지정가 체결
                or fired
            ):
                kind = _kind_after_trade(text, held.trade_id) or ""
                cause = (
                    "stop"
                    if fired or kind in ("sl", "stop_loss")
                    else "target"
                    if kind in ("tp", "take_profit") or self._names_mine(text, held, "tp")
                    else ""
                )
                with contextlib.suppress(Exception):
                    return Decimal(str(row["fill_price"])), cause
        if sole:
            return await self._closing_fill(held.trade_id), ""
        return None, ""

    def _zero_confirmed(self) -> bool:
        """포지션 0 이 `ZERO_CONFIRM_SECONDS` 넘게 이어졌나 — 처음 본 0 은 조회 지연으로 (T599).

        Returns:
            처음 0 을 본 뒤 그 시간이 지났으면 True. 처음 보면 그 시각을 적고 False.

        Note:
            0 이 아닌 크기를 한 번이라도 읽으면(또는 원장을 닫으면) 시각을 지운다 — 다음 0 은 다시
            처음부터 센다. 이름으로 찾은 청산 체결(발동한 손절 · 우리 청산)은 이 문을 거치지 않는다.
        """
        now = datetime.now(UTC)
        seen = cast("datetime | None", getattr(self, "_zero_seen_at", None))
        if seen is not None and (now - seen).total_seconds() > ZERO_STALE_SECONDS:
            # 🔴 T831(Fable 점검 1번) — 오래전에 찍힌 시각은 **이번** 0 의 증거가 아니다. 원장이
            #    다른 길로 닫혀 지워지지 않은 채 다음 매매가 들어왔고, 진입 직후 조회 지연의 0 을
            #    "이어진 0" 으로 읽으면 앞 매매 청산가로 새 매매를 닫고 손절까지 거둔다. 다시 센다.
            seen = None
        if seen is None:
            self._zero_seen_at = now
            self._log.info(
                "live_reconcile_zero_wait",
                payload={
                    "seconds": ZERO_CONFIRM_SECONDS,
                    "note": "거래소 포지션 0 — 이름 있는 청산 체결이 없어 조회 지연인지 더 본다",
                },
            )
            return False
        return (now - seen).total_seconds() >= ZERO_CONFIRM_SECONDS

    def _closed_by_exchange_pending(self) -> bool:
        """대조가 거래소 0 을 봤고 아직 기다리는 중인가 (T831 — 목표 닿음 감시가 양보할 때).

        Returns:
            0 을 처음 본 뒤 `ZERO_CONFIRM_SECONDS` 가 안 지났으면 True. 0 을 못 봤거나(포지션 있음 ·
            조회 실패) 기다림이 끝났으면 False.

        Note:
            추가 조회 없이 대조가 남긴 시각만 읽는다(호출량). 대조는 0 이 아닌 크기를 읽거나 원장을
            닫으면 이 시각을 지운다. 기다림이 끝났는데 열려 있다면 대조가 체결가를 못 찾은 것이라
            양보하지 않는다 — 감시가 옛 길로 닫는다(원장이 끝없이 열려 있지 않게).
        """
        seen = cast("datetime | None", getattr(self, "_zero_seen_at", None))
        if seen is None:
            return False
        return (datetime.now(UTC) - seen).total_seconds() < ZERO_CONFIRM_SECONDS

    def _zero_held_long(self) -> bool:
        """대조가 본 0 이 `ZERO_CONFIRM_SECONDS` 넘게 **이어졌나** — 시각을 바꾸지 않는다 (T831).

        Note:
            패닉이 "거래소 0" 을 믿고 안 던지려면 이 확인이 있어야 한다. 처음 읽은 0 은 진입 직후
            조회 지연일 수 있다(Fable 점검 2번) — 그때는 예전처럼 던진다(reduce-only 라 비었으면
            거절될 뿐이다). 낡은 시각(`ZERO_STALE_SECONDS` 넘음)은 증거가 아니다.
        """
        seen = cast("datetime | None", getattr(self, "_zero_seen_at", None))
        if seen is None:
            return False
        age = (datetime.now(UTC) - seen).total_seconds()
        return ZERO_CONFIRM_SECONDS <= age <= ZERO_STALE_SECONDS

    async def _was_liquidated(self) -> bool:
        """방금 사라진 포지션이 **강제청산**이었나 (T14-2).

        Returns:
            청산 흔적을 찾았으면 True. 못 읽거나 흔적이 없으면 False.

        Note:
            🔴 **구별하지 못하면 성적이 망가진다.** 청산은 `gain_pct` 가 -100% 로
            기록되는 사건이고(지갑이 빈다), 정상 손절은 계획한 만큼만 잃는다. 둘을
            뭉개면 손절 한 건이 계좌를 날린 것으로 세어진다.

            ⚠️ **문자열로 가른다.** Gate 는 청산 전용 `type` 을 주지 않고 강제청산도
            `pnl` 로 들어온다 — 구별은 `text` 에 남는다. 그래서 거래소 문구에 의존하며,
            문구가 바뀌면 **False 로 떨어진다**(청산을 손절로 본다).

            ⛔ 그 방향이 맞다. 손절을 청산으로 잘못 세면 성적이 -100% 로 튀지만, 청산을
            손절로 세면 실제 손실만큼만 적힌다 — 틀리더라도 **덜 거짓말하는 쪽**이다.
            대신 감사가 지갑 대조(`wallet_drift`)로 그 차이를 잡는다.
        """
        if not isinstance(self._orders, BookAware):
            return False
        try:
            rows = await self._orders.account_book(limit=LIQ_LOOKBACK)
        except Exception as exc:
            self._log.warning("live_account_book_unreadable", payload={"error": str(exc)[:140]})
            return False
        for row in rows:
            text = f"{row.get('text', '')} {row.get('type', '')}".lower()
            if any(mark in text for mark in LIQ_MARKS):
                self._log.error(
                    "live_liquidation_seen",
                    payload={
                        "row": str(row)[:200],
                        "note": "강제청산이다 — 손절 체결과 다르게 센다 (-100%)",
                    },
                )
                return True
        return False

    async def _closing_fill(self, trade_id: str, *, named_only: bool = False) -> Decimal | None:
        """그 매매를 **닫은** 체결가 — 거래소 이력에서 읽는다.

        Args:
            trade_id: 원장의 매매 id.
            named_only: 이름으로 찾는 체결(우리 id · 붙잡은 손절의 `ao-{id}`)만 — 가장 최근 체결로
                물러서지 않는다 (T599).

        Returns:
            체결가. 못 찾으면 None.

        Note:
            ⭐ 조건부가 발동해 생긴 주문은 Gate 가 `ao-` 이름을 붙인다 — 우리 id 가 안
            달려 있으므로 **가장 최근 체결**을 쓴다. 우리 이름이 붙은 청산 주문
            (`take_profit`·`cclose`)이 있으면 그쪽이 우선이다.

            🔴 T599 — 진입과 **같은 방향** 체결은 청산이 아니다. 체결 직후 조회 지연에 "가장 최근
            체결" 이 방금 낸 진입 체결이어서 진입가로 원장을 닫은 사고(10-23 SUSHI)가 있었다.
        """
        held = next(
            (item for item in self._session.ledger.records if item.trade_id == trade_id), None
        )
        side = held.direction if held is not None else None
        # 단독 판만 — 몫 판의 `_stop_id` 는 마지막으로 건 다른 몫의 것일 수 있다
        stop_id = "" if getattr(self, "_shared", False) else getattr(self, "_stop_id", "")
        if not hasattr(self._orders, "recent_orders"):
            return None
        try:
            rows = await self._orders.recent_orders(self.instrument)  # type: ignore[attr-defined]
        except Exception as exc:
            # T269 #2 — 체결가를 못 읽으면 원장이 계획가로 남는다. 그 사실을 적는다.
            self._log.warning(
                "live_closing_fill_lookup_failed",
                payload={"trade": trade_id, "error": str(exc)[:120]},
            )
            return None
        # 🔴 T852 C2 — 이 매매가 **열리기 전에 끝난** 체결은 이 매매를 닫은 것일 수 없다. 예전에는
        #    시각을 안 봐서, 거래소에 없던 매매(거절된 진입)나 이름 없는 청산을 며칠 전 앞 매매의
        #    청산 체결가로 닫을 수 있었다. 줄에 끝난 시각이 없으면(옛 어댑터 · 대역) 거르지 않는다.
        since = held.opened_at.timestamp() if held is not None and held.opened_at else None
        listed = [
            row
            for row in cast("list[dict[str, str]]", rows)
            if row.get("fill_price") and closes_side(row, side) and not _finished_before(row, since)
        ]
        # 🔴 T831 — 이름은 매매 id 앞 8 자만 싣는다. 전체 id 로 찾으면 우리 목표 · 청산 체결이
        #    "이름 없음" 으로 떨어져 0 확인(20 초)을 기다린다.
        ours = [
            row
            for row in listed
            if names_exit_of(str(row.get("text", "")), trade_id)
            or (stop_id and str(row.get("text", "")) == f"ao-{stop_id}")
        ]
        fills = [row for row in listed if str(row.get("finish_as")) == "filled"]
        pick = ours[0] if ours else None
        if pick is not None and fills and pick is not fills[0]:
            # 🔴 T831 — 이름이 맞아도 **가장 최근 청산 체결이 아니면** 이 매매를 끝낸 체결이 아니다.
            #    예: 반익 다리(`-tp-1`)가 먼저 체결되고, 남은 절반을 이름 모를 조건부(`ao-` · 재시작
            #    뒤 `_stop_id` 빈 판)가 닫았다 — 반익가를 청산가로 적으면 손절이 익절로 적힌다.
            pick = None
        if pick is None and not named_only:
            # ⚠️ `ao-` 는 이름에 우리 id 가 없다. 체결된 것 중 가장 최근을 쓴다.
            pick = fills[0] if fills else None
        if pick is None:
            return None
        try:
            return Decimal(str(pick["fill_price"]))
        except Exception as exc:
            self._log.warning(
                "live_fill_price_unreadable",
                payload={"row": str(pick)[:160], "error": str(exc)[:80]},
            )
            return None

    async def _align_fee(self, trade_id: str) -> None:
        """닫힌 매매의 비용을 **거래소가 실제로 뗀 수수료**로 맞춘다 (T236 · 2026-09-09).

        Args:
            trade_id: 원장의 매매 id.

        Note:
            원장은 모형 왕복 비용(`cost_pct` · costs.yml 테이커 0.15%)을 빼고 거래소는 계정
            요율(메이커 0.02% · 테이커 0.05% 등)로 뗀다. 작은 매매에서 그 차이가 부호를
            뒤집었다(데모 DOGE 원장 -0.40 vs 거래소 +0.25 · `pnl_sign_split`). 청산 이력에서 이
            매매 창 안의 `position_close` 행을 찾아 `pnl_fee` 를 붙이고 `cost_pct` 를 실제
            비율로 바꾼다 — 원장 산식은 그대로다.

            ⛔ 못 찾으면 안 바꾼다(모형값 유지 · 규칙 #4·#8). 한 번 맞추면 `fee_actual` 이 남아
            다시 안 한다.
        """
        if self._shared:
            await self._align_fee_shares(trade_id)
            return
        record = next(
            (item for item in self._session.ledger.records if item.trade_id == trade_id), None
        )
        if record is None or record.closed_at is None or record.opened_at is None:
            self._log.info(
                "live_fee_align_skipped",
                payload={"trade_id": trade_id, "why": "기록 없음 또는 열린/미체결 기록"},
            )
            return
        if record.fee_actual is not None:
            return
        if not hasattr(self._orders, "position_closes"):
            self._log.info(
                "live_fee_align_skipped",
                payload={
                    "trade_id": trade_id,
                    "why": f"어댑터에 청산 이력이 없다 ({type(self._orders).__name__})",
                },
            )
            return
        try:
            rows = cast(
                "list[dict[str, object]]",
                await self._orders.position_closes(self.instrument),  # type: ignore[attr-defined]
            )
            spec = await self._contract_spec()
            multiplier = Decimal(str(spec["quanto_multiplier"]))
        except Exception as exc:
            self._log.warning(
                "live_fee_align_unreadable", payload={"trade_id": trade_id, "error": str(exc)[:140]}
            )
            return
        lo = record.opened_at.timestamp() - 60
        hi = record.closed_at.timestamp() + 900
        picked: dict[str, object] | None = None
        for row in rows:
            try:
                ts = float(str(row.get("time") or "nan"))
            except ValueError:
                continue
            if lo <= ts <= hi:
                picked = row  # 최신순이라 첫 번째가 가장 늦은 청산
                break
        if picked is None:
            self._log.info(
                "live_fee_align_skipped",
                payload={"trade_id": trade_id, "why": f"창 안 청산 행 없음 (행 {len(rows)}개)"},
            )
            return
        found = fee_from_close(picked, multiplier)
        if found is None:
            self._log.info(
                "live_fee_align_skipped",
                payload={"trade_id": trade_id, "why": "청산 행에 pnl_fee/max_size/가격이 없다"},
            )
            return
        fee, ratio = found
        before = record.cost_pct
        aligned = dc_replace(record, cost_pct=ratio, fee_actual=fee)
        self._session.ledger.replace(aligned)
        self._log.info(
            "live_fee_aligned",
            payload={
                "trade_id": trade_id,
                "fee": str(fee),
                "cost_pct_model": str(before),
                "cost_pct_actual": str(ratio),
                "note": "모형 비용 → 거래소 실제 수수료 비율 (원장 실현 = 거래소 실현 · T236)",
            },
        )
        await self._persist()

    async def _align_fee_shares(self, trade_id: str) -> None:
        """몫 모드(T320 P5)의 `_align_fee` — 청산 행 하나의 수수료를 **그 생애의 몫들에** 나눈다.

        Args:
            trade_id: 닫힌 몫의 매매 id.

        Note:
            🔴 Gate 청산 행은 포지션 하나의 생애(처음 연 때 ~ 0 이 된 때)에 한 줄이고, 분할 청산은
            그 한 줄로 합쳐진다(`position_closes` Note). 몫이 여럿이면 그 줄의 `pnl_fee` 는 생애 안
            모든 몫의 진입 · 청산 수수료 합이다 — 한 몫에 다 붙이면 그 몫이 남의 수수료를 낸다.

            ⇒ 몫마다 **거래 명목**(진입 + 불타기 + 청산 계약 x 가격)에 비례해 나눈다(수수료는 거래
              명목에 비례한다). 비율(`cost_pct`)의 분모는 예전과 같은 잣대인 그 몫의 진입 명목
              (불타기 포함)이다.

            ⛔ 생애가 아직 안 끝났거나(행 없음 · 포지션이 남았다) · 생애 안 몫이 원장에서 아직
            열려 있거나 · 계약 수를 모르는 몫이 있으면 안 바꾼다(모형값 유지 · 다음 감사 주기에
            다시 본다).
        """
        record = next(
            (item for item in self._session.ledger.records if item.trade_id == trade_id), None
        )
        if record is None or record.closed_at is None or record.opened_at is None:
            return
        if record.fee_actual is not None or not hasattr(self._orders, "position_closes"):
            return
        if any(item.outcome is Outcome.OPEN for item in self._session.ledger.records):
            # ⭐ 2026-10-28 — 우리 원장에 열린 몫이 있으면 거래소 생애(포지션 0)가 끝났을 수 없다
            #    → 묻지 않는다(`_pnl_audit` 과 같은 규칙). 전에는 감사 주기마다 `position_closes`
            #    GET 을 보내고 "생애가 아직 안 끝났다" 로 버렸다(28 일 17,870 회 · SUSHI 10 일 동안
            #    매 155 초). 포지션이 0 이 되는 걸음에서 바로 맞춰지므로 정확성은 그대로다.
            return
        try:
            rows = cast(
                "list[dict[str, object]]",
                await self._orders.position_closes(self.instrument),  # type: ignore[attr-defined]
            )
            spec = await self._contract_spec()
            multiplier = Decimal(str(spec["quanto_multiplier"]))
        except Exception as exc:
            self._log.warning(
                "live_fee_align_unreadable", payload={"trade_id": trade_id, "error": str(exc)[:140]}
            )
            return
        opened = record.opened_at.timestamp()
        shut = record.closed_at.timestamp()
        life: tuple[float, float, Decimal] | None = None
        for row in rows:
            try:
                first = float(str(row.get("first_open_time") or "nan"))
                end = float(str(row.get("time") or "nan"))
                fee = abs(Decimal(str(row.get("pnl_fee"))))
            except (ValueError, ArithmeticError):
                continue
            if first - FEE_OPEN_SLACK_S <= opened <= end and shut <= end + 900:
                life = (first, end, fee)
                break
        if life is None:
            self._log.info(
                "live_fee_align_skipped",
                payload={"trade_id": trade_id, "why": "생애가 아직 안 끝났다(청산 행 없음)"},
            )
            return
        first, end, fee = life
        members = [
            item
            for item in self._session.ledger.records
            if item.opened_at is not None
            and first - FEE_OPEN_SLACK_S <= item.opened_at.timestamp() <= end
            and (item.closed_at is None or item.closed_at.timestamp() <= end + 900)
            and item.outcome is not Outcome.CANCELLED
        ]
        if any(item.closed_at is None for item in members):
            self._log.warning(
                "live_fee_align_skipped",
                payload={"trade_id": trade_id, "why": "생애가 끝났는데 원장에 열린 몫이 있다"},
            )
            return
        traded = {item.trade_id: share_traded_notional(item, multiplier) for item in members}
        total = sum(traded.values())
        if total <= 0 or any(value <= 0 for value in traded.values()):
            self._log.warning(
                "live_fee_align_skipped",
                payload={"trade_id": trade_id, "why": "계약 수를 모르는 몫이 있어 못 나눈다"},
            )
            return
        for item in members:
            if item.fee_actual is not None:
                continue
            part = fee * traded[item.trade_id] / total
            basis = (
                Decimal(item.contracts) * item.entry
                + Decimal(item.add_contracts) * (item.add_fill or item.entry)
            ) * multiplier
            ratio = part / basis if basis > 0 else item.cost_pct
            self._session.ledger.replace(dc_replace(item, cost_pct=ratio, fee_actual=part))
            self._log.info(
                "live_fee_aligned",
                payload={
                    "trade_id": item.trade_id,
                    "fee": str(part),
                    "life_fee": str(fee),
                    "cost_pct_actual": str(ratio),
                    "note": "몫 모드 — 생애 수수료를 거래 명목 비로 나눴다 (T320)",
                },
            )
        await self._persist()

    def _correct_exit_from_response(self, trade_id: str, done: OrderResult) -> None:
        """시장가 청산 **응답에 든 평단**으로 원장 청산가를 고친다 (T606 ③ · 2026-10-28).

        Args:
            trade_id: 원장의 매매 id.
            done: 청산 주문의 거래소 응답 — `average_price` 가 있으면 그것이 체결가다.

        Note:
            `_correct_exit_to_fill` 은 거래소에 체결 이력을 **다시 물어** 고치는데(메이커 경로
            하나만 불렀다) 몫 청산 · 단독 시장가 청산은 아무 보정이 없어 30 일 동안
            `live_exit_price_corrected` 가 0 건이었다 — 매매마다 ±0.02 ~ 0.06 USDT 가 원장에
            남았다(AR +0.236% · XMR -0.173%).
            응답은 이미 손에 있으니 **요청을 더 보내지 않고** 고친다(서버 자원 제약 · 사용자 10-28).
            ⛔ 평단이 없거나 0 · 원장 청산가와 `ENTRY_FILL_SANITY_PCT` 넘게 멀면 안 고친다(규칙 #8).
            수수료 맞춤(`_align_fee`)은 기존 감사 주기가 하던 대로 둔다 — 여기서 더 묻지 않는다.
        """
        fill = getattr(done, "average_price", None)  # 어댑터 더블은 평단을 안 줄 수 있다
        if not fill or fill <= 0:
            return
        if getattr(done, "status", OrderStatus.FILLED) is not OrderStatus.FILLED:
            # 부분 체결의 평단을 전량 청산가로 적으면 남은 수량의 청산가 근거가 사라진다 —
            # 전량 체결만 고친다.
            return
        record = next(
            (item for item in self._session.ledger.records if item.trade_id == trade_id), None
        )
        if record is None or record.exit_price is None or record.exit_price <= 0:
            return
        if fill == record.exit_price:
            return
        gap = abs(Decimal(fill) / record.exit_price - 1) * 100
        if gap > ENTRY_FILL_SANITY_PCT:
            self._log.warning(
                "live_exit_fill_far",
                payload={
                    "trade_id": trade_id,
                    "exit": str(record.exit_price),
                    "average_price": str(fill),
                    "gap_pct": f"{gap:.3f}",
                    "note": "평단이 원장 청산가와 너무 멀다 — 고치지 않는다(규칙 #8)",
                },
            )
            return
        corrected = record.closed(
            at=record.closed_at or datetime.now(UTC), price=fill, outcome=record.outcome
        )
        self._session.ledger.replace(corrected)
        self._log.info(
            "live_exit_price_corrected",
            payload={
                "trade_id": trade_id,
                "from": str(record.exit_price),
                "to": str(fill),
                "gap_pct": f"{gap:.3f}",
                "note": "신호가 → 시장가 응답 평단 (요청 없이 · 거래소가 진실)",
            },
        )

    async def _correct_share_exit(self, trade_id: str) -> None:
        """거래소가 먼저 닫은 **몫**의 원장 청산가를 그 몫 이름의 체결가로 고친다 (T831).

        Args:
            trade_id: 몫의 매매 id.

        Note:
            목표 닿음 감시 · 세션은 원장을 지금 가격으로 닫는다(`close_touched`). 그런데 거래소의
            익절 지정가가 먼저 채워졌으면 진짜 청산가는 그 체결가다(H_USDT 와 같은 어긋남 · 몫 판).
            이 몫의 것임을 이름으로 확인한 체결만 쓴다(`_share_closing_fill` · `sole=False`) — 남의
            몫 체결로 고치지 않는다. 못 찾으면 그대로 둔다(규칙 #8).
        """
        record = next(
            (item for item in self._session.ledger.records if item.trade_id == trade_id), None
        )
        if record is None or record.exit_price is None or record.outcome is Outcome.OPEN:
            return
        fill, cause = await self._share_closing(record, sole=False)
        if fill is None or fill == record.exit_price:
            return
        outcome = record.outcome
        if outcome in (Outcome.TAKE_PROFIT, Outcome.STOP_LOSS):
            # T831(Fable 점검 8번) — 목표 닿음으로 닫혔는데 실제로는 그 몫의 손절이 먼저 나갔으면
            # 가격만 고치면 손절이 익절로 세진다. 대조(`reconcile`)와 같은 기준으로 다시 가른다.
            # 신호 · 시간 청산은 왜 닫았는지가 라벨이라 그대로 둔다.
            outcome = exchange_outcome(record, fill, cause)
        self._session.ledger.replace(
            record.closed(at=record.closed_at or datetime.now(UTC), price=fill, outcome=outcome)
        )
        self._log.info(
            "live_exit_price_corrected",
            payload={
                "trade_id": trade_id,
                "from": str(record.exit_price),
                "to": str(fill),
                "outcome": outcome.value,
                "share": True,
                "note": "지금 가격 → 이 몫 이름의 실제 체결가(T831)",
            },
        )
        await self._align_fee(trade_id)

    async def _correct_exit_to_fill(self, trade_id: str) -> None:
        """청산된 매매의 원장 청산가를 **거래소 실측 체결가로 교정한다** (자동 재구성 · 벽돌 1).

        Note:
            🔴 **원장은 판정 시점 신호가로 청산을 확정한다**(결정론 코어 · 규칙 #5).
            실제 체결가는 메이커 오프셋·슬리피지만큼 다르므로, 그대로 두면 실현손익이
            **신호가 기준 허구**로 남아 펀드 손익에 섞인다. `reconcile()` 이 거래소-우선
            청산에서 이미 하는 교정을 **메이커 청산 체결**에도 적용한다 — 거래소가 진실.

            ⛔ **못 읽으면 안 바꾼다.** 체결가를 못 찾으면 지어내지 않고 신호가를 둔다
            (규칙 #4·#8) — 감사가 `pnl_drift` 로 잡는다.

            ⚠️ 라이브가 백테스트와 갈리는 지점이다 — 그것이 맞다. 백테스트는 모형가로
            일관되게, 라이브는 **실제 체결가**로 일관되게 잰다 (reconcile 과 같은 철학).
        """
        record = next(
            (item for item in self._session.ledger.records if item.trade_id == trade_id), None
        )
        if record is None or record.exit_price is None:
            return
        fill = await self._closing_fill(trade_id)
        if fill is None or fill == record.exit_price:
            return
        corrected = record.closed(
            at=record.closed_at or datetime.now(UTC), price=fill, outcome=record.outcome
        )
        self._session.ledger.replace(corrected)
        self._log.info(
            "live_exit_price_corrected",
            payload={
                "trade_id": trade_id,
                "from": str(record.exit_price),
                "to": str(fill),
                "note": "신호가 → 실제 체결가 (거래소가 진실 · 자동 재구성)",
            },
        )
        await self._align_fee(trade_id)
        await self._book_adds()

    async def _loop(self) -> None:
        """스트림을 먹으며 끝나지 않는다 — 끊기면 다시 붙는다."""
        while True:
            try:
                await self._consume()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self._restarts += 1
                self.last_error = f"스트림: {exc}"[:200]
                self._log.error(
                    "live_runner_stream_died",
                    payload={
                        "error": str(exc)[:200],
                        "restarts": self._restarts,
                        "note": "다시 붙는다 — 그 사이 봉은 REST 로 메운다",
                    },
                )
            else:
                self._restarts += 1
                self._log.warning(
                    "live_runner_stream_ended",
                    payload={"restarts": self._restarts, "note": "예외 없이 끝났다 — 다시 붙는다"},
                )
            # ⚠️ 곧바로 다시 붙지 않는다. 거래소가 막고 있는 경우 초당 재연결은
            #    레이트리밋을 부르고, 그러면 조회까지 같이 막힌다.
            await asyncio.sleep(RECONNECT_WAIT)
            # 🔴 끊긴 동안의 봉을 메운다 — 안 메우면 그 구간이 판정에서 통째로 빠지고,
            #    빈 봉의 ATR·MA 는 **조용히 틀린다**.
            try:
                await self._heal()
                await self._catch_up_entry()
            except Exception as exc:
                self._log.error("live_runner_heal_failed", payload={"error": str(exc)[:200]})

    async def _catch_up_entry(self) -> None:
        """끊긴 사이 닫힌 진입축 봉을 받아 **그 봉을 판정한다** (T815 N1).

        Note:
            `_heal` 은 커서 앞만 메우고 커서를 안 민다. 봉 마감 순간에 끊기면 그 봉의 마감 알림이
            영영 안 와서, 신호가 있어도 다음 봉까지 판정이 없었다. 끊긴 동안 여러 봉이 닫혔어도
            판정은 한 번이다 — 늦은 신호는 신선도 문이 거른다.
        """
        now = datetime.now(UTC)
        span = timedelta(seconds=interval_seconds(self.entry))
        cursor = self._feed.cursor
        rows = await self._quotes.get_candles(self.instrument, self.entry, cursor, now)
        moved = False
        for candle in rows:
            if candle.ts + span <= now and candle.ts + span > self._feed.cursor:
                moved = self._feed.push(self.entry, candle, closed=True) or moved
        if moved:
            self._log.warning(
                "live_runner_caught_up",
                payload={
                    "cursor": self._feed.cursor.isoformat(),
                    "note": "끊긴 사이 닫힌 봉을 판정한다",
                },
            )
            await self._step_this_bar()

    async def _close_clock_once(self, retry: float) -> tuple[float, float]:
        """진입 축 봉이 닫혔는데 마감 알림이 안 왔으면 **봉을 받아 판정한다** — 한 번.

        Args:
            retry: 이번에 봉을 못 받으면 다시 묻기까지 기다릴 초.

        Returns:
            (다음에 깨기까지 잘 초, 다음 번의 `retry`).

        Note:
            소켓이 제때 마감 봉을 주면 커서가 이미 넘어가 있어 **거래소에 묻지 않는다** — 유예
            (`CLOSE_CLOCK_GRACE_S` + 판마다 흩뿌림)가 지나도 커서가 그대로일 때만 한 번 받는다.
            받는 길은 재연결 뒤 따라잡기와 같다(`_catch_up_entry` — 같은 봉을 두 번 넣어도 걸음은
            한 번이다 · 늦은 신호는 신선도 문이 거른다). 못 받으면(거래소가 아직 안 냈거나 장이
            닫힌 시장) 간격을 두 배씩 늘려 다시 묻는다.
        """
        span = timedelta(seconds=interval_seconds(self.entry))
        spread = zlib.crc32(self.instrument.symbol.encode()) % CLOSE_CLOCK_SPREAD_S
        grace = CLOSE_CLOCK_GRACE_S + spread
        late = (datetime.now(UTC) - (self._feed.cursor + span)).total_seconds()
        if late < grace:
            return grace - late, CLOSE_CLOCK_RETRY_S
        before = self._feed.cursor
        await self._catch_up_entry()
        if self._feed.cursor == before:
            return retry, min(retry * 2, CLOSE_CLOCK_RETRY_MAX_S)
        self._log.warning(
            "live_close_clock_caught",
            payload={
                "late_s": round(late, 1),
                "cursor": self._feed.cursor.isoformat(),
                "note": "소켓의 마감 알림이 안 와서 시계가 봉을 받아 판정했다",
            },
        )
        return 1.0, CLOSE_CLOCK_RETRY_S

    async def _keep_close_clock(self) -> None:
        """봉 마감을 **시계로도** 지킨다 — 소켓이 조용해도 그 봉의 판정이 밀리지 않게.

        Note:
            24 시간 장에서만 돈다(능력표 `always_open`). 장이 닫히는 시장은 "봉이 안 온다" 가
            정상이라 시계가 깨울 까닭이 없고, 그쪽 급전은 이미 시계로 봉을 닫는다.
        """
        if not capabilities_of(self.instrument.market).always_open:
            return
        retry = CLOSE_CLOCK_RETRY_S
        while True:
            try:
                nap, retry = await self._close_clock_once(retry)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self._log.error("live_close_clock_failed", payload={"error": str(exc)[:200]})
                nap, retry = retry, min(retry * 2, CLOSE_CLOCK_RETRY_MAX_S)
            await asyncio.sleep(max(nap, 1.0))

    def _sub_frames(self) -> tuple[Timeframe, ...]:
        """걷는 축보다 짧은 축을 가진 다리들의 축 — 봉 사이 시계가 깨울 축 (T973).

        Returns:
            짧은 축부터. 급전에 없는 축 · 걷는 축 봉을 고르게 못 나누는 축은 뺀다(시계가 경고한다).
        """
        # T1224 ③ — 펀드 재현 하니스와 같은 함수 하나(`session.walkable_sub_frames`).
        return walkable_sub_frames(self._session.playbooks, self.entry, self._feed.timeframes)

    def _between_marks(self, now: float) -> tuple[float, bool, tuple[Timeframe, ...]]:
        """지금 뒤 **가장 가까운 봉 사이 판정 시각** (T973 · T814).

        Args:
            now: 지금(유닉스 초).

        Returns:
            (시각 · 조기 진입을 볼 분인가 · 그 시각에 봉이 닫히는 짧은 축들). 볼 것이 없는 판이면
            시각이 무한대다.

        Note:
            조기 진입은 선언한 분(매시 N 분), 짧은 축 다리는 그 축 봉이 닫히는 시각 가운데 걷는
            축 마감과 **안 겹치는** 것만이다 — 겹치는 시각은 마감 걸음이 그 봉을 본다.

            T1224 ③ — 셈은 `session.between_marks` 하나다(펀드 재현 하니스가 같은 함수로 걷는다).
        """
        return between_marks(self._session.playbooks, self.entry, self._feed.timeframes, now)

    async def _keep_early_clock(self) -> None:
        """봉 사이에 볼 것이 있는 판을 **정해진 시각에 깨운다** (T814 · T345 · T973).

        Note:
            🔴 걸음은 진입축 마감 · 방아쇠 축에서만 돌아 :30 판정이 라이브에서 한 번도 안 돌았다
            (재현은 15 분 걸음이라 돌았다). 선언 없는 판은 바로 끝난다.

            🔴 T973 — 같은 뿌리로, 걷는 축(1h)보다 짧은 축(15 분) 다리가 정시에만 판정됐다
            (1.51.0). 그 축 봉이 닫히는 시각에도 깨워 **그 다리의 진입만** 본다(`step_early` 의
            `sub_at`). 그 봉을 거래소에서 못 받았으면 낡은 봉으로 보지 않고 건너뛴다.
        """
        subs = self._sub_frames()
        wanted = sub_frames(self._session.playbooks, self.entry)
        if set(wanted) - set(subs):
            # 조용한 실패 금지(#8) — 그 다리는 걷는 축 마감에만 판정된다(1.51.0 의 결함 그대로).
            self._log.error(
                "live_sub_frame_unwalkable",
                payload={
                    "frames": [frame.value for frame in wanted if frame not in subs],
                    "entry": self.entry.value,
                    "note": "짧은 축 다리를 봉 사이에 못 깨운다 — 급전에 축이 없거나 못 나눈다",
                },
            )
        if self._between_marks(datetime.now(UTC).timestamp())[0] == float("inf"):
            return
        step = interval_seconds(STEP_FRAME)
        while True:
            now = datetime.now(UTC).timestamp()
            mark, early, due = self._between_marks(now)
            await asyncio.sleep(mark - now + EARLY_SETTLE_S)
            try:
                for _ in range(EARLY_REFRESH_TRIES):
                    await self.refresh(STEP_FRAME, force=True)
                    rows = self._feed.observed(STEP_FRAME)
                    if rows and rows[-1].ts.timestamp() + step >= mark:
                        break
                    await asyncio.sleep(EARLY_SETTLE_S)
                else:
                    self._log.warning(
                        "live_early_stale",
                        payload={"note": "5 분봉이 안 와서 이번 조기 판정을 건너뛴다"},
                    )
                    continue
                sub_at = await self._sub_mark(mark, due)
                if sub_at is None and not early:
                    continue
                # T852 D7 — 겹쳐 건너뛰었으면 잠깐 뒤 다시 건다. 돈 것만 "돌았다" 로 센다(예전엔
                # 건너뛰어도 세고 기록해, 눈금이 거짓말했다). 조기 깃발은 걸음이 자물쇠 안에서
                # 켠다(T852 S8) — 여기서 켜 두지 않는다.
                # 🔴 T1170 — 이 걸음이 **선언한 조기 분**의 것인지(`early`)를 걸음까지 넘긴다.
                #    봉 사이 걸음은 전부 `early=True`(= `step_early` 길)로 불려, 짧은 축만의 걸음
                #    (:15 · :45)이 같은 봉 차례의 조기 줄을 미리 세워 버렸다(`_one_step` 의 Note).
                ran = False
                for attempt in range(STEP_REDO_TRIES + 1):
                    ran = await self._one_step(early=True, sub_at=sub_at, early_minute=early)
                    if ran or attempt == STEP_REDO_TRIES:
                        break
                    await asyncio.sleep(STEP_REDO_WAIT)
                if ran:
                    if early:
                        self.early_steps += 1
                    if sub_at is not None:
                        self.sub_steps += 1
                    self._log.info(
                        "live_early_step",
                        payload={
                            "n": self.early_steps,
                            "sub_n": self.sub_steps,
                            "sub": None if sub_at is None else sub_at.isoformat(),
                            "at": datetime.now(UTC).isoformat(),
                        },
                    )
                else:
                    self._log.error(
                        "live_early_step_not_taken",
                        payload={"note": "조기 판정을 못 했다 — 걸음이 겹친 채였다"},
                    )
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self.failures += 1
                self.last_error = f"조기 판정: {exc}"[:200]
                self._log.error("live_early_step_failed", payload={"error": str(exc)[:200]})

    async def _sub_mark(self, mark: float, due: tuple[Timeframe, ...]) -> datetime | None:
        """이 시각에 닫힌 **짧은 축 봉을 받아 두고** 그 마감 시각을 돌려준다 (T973).

        Args:
            mark: 봉 사이 판정 시각(유닉스 초).
            due: 그 시각에 봉이 닫히는 짧은 축들.

        Returns:
            한 축이라도 그 봉을 받았으면 마감 시각. 볼 축이 없거나 전부 못 받았으면 None.

        Note:
            ⛔ 못 받은 축은 낡은 봉으로 판정하지 않는다 — 세션(`_sub_enter`)이 마지막 봉의 끝이 이
            시각과 같은 축만 본다. 여기서는 받기를 몇 번 시도하고 못 받은 사실만 남긴다(#8).
        """
        if not due:
            return None
        left = list(due)
        for attempt in range(EARLY_REFRESH_TRIES):
            if attempt:
                await asyncio.sleep(EARLY_SETTLE_S)
            for frame in list(left):
                try:
                    await self.refresh(frame, force=True)
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    # 조회 실패가 같은 시각의 조기 진입(:30)까지 막지 않게 여기서 삼킨다 — 그 축은
                    # 아래에서 "못 받음" 으로 남는다.
                    self._log.warning(
                        "live_sub_refresh_failed",
                        payload={"frame": frame.value, "error": str(exc)[:140]},
                    )
                    continue
                rows = self._feed.observed(frame)
                if rows and rows[-1].ts.timestamp() + interval_seconds(frame) >= mark:
                    left.remove(frame)
            if not left:
                break
        if left:
            self._log.warning(
                "live_sub_stale",
                payload={
                    "frames": [frame.value for frame in left],
                    "note": "짧은 축 봉이 안 와서 이번 봉 사이 판정에서 그 축을 건너뛴다",
                },
            )
        if len(left) == len(due):
            return None
        return datetime.fromtimestamp(mark, UTC)

    async def _keep_watching_exits(self) -> None:
        """목표 · 손절에 닿았는데 **거래소에서 안 닫힌 포지션**을 뺀다 (T816 · T815 S1 · T1).

        Note:
            정상 길은 거래소가 닫는 것이다(손절 조건부 · 목표 지정가). 여기는 그것이 안 됐을 때의
            받침이고, 발견하면 **바로** 뺀다(유예 없음 · T817 B · `EXIT_WATCH_TICK` 설명). 포지션이
            있는 판만 시세를 자주 본다(호출량).
        """
        rounds = 0
        while True:
            # 늦은 조회로 미룬 몫 청산이 있으면 보유가 없어 보여도 깨어 있는다(원장은 닫혔다).
            busy = any(r.outcome is Outcome.OPEN for r in self._session.ledger.records) or bool(
                self._exit_due_map()
            )
            # ⭐ T832 — 보유 중이면 종목별 눈금에 맞춰 깬다(같은 종목 판이 시세를 같이 읽게).
            await asyncio.sleep(
                exit_watch_delay(self.instrument.symbol, EXIT_WATCH_TICK, time.monotonic())
                if busy
                else EXIT_WATCH_IDLE
            )
            if not busy or self.observe_only:
                continue
            try:
                await self._retry_stale_share_exits()
                await self._retry_deferred_adds()
                await self._retry_deferred_locks()
                await self._retry_cluster_exits()
                await self._watch_exits_once()
                rounds += 1
                if rounds % 12 == 0 and not self._stepping.locked():
                    # 1 분마다 — 사라진 목표 주문을 다시 건다. T852 D8 — 걸음과 **같은 자물쇠
                    # 안**에서(밖에서 돌면 걸음이 그 몫을 닫고 익절을 거두는 사이 낡은 기록으로
                    # 다시 건다). 걸음이 도는 중이면 다음 틱에.
                    async with self._stepping:
                        await self._ensure_share_targets()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self._log.warning("live_exit_watch_failed", payload={"error": str(exc)[:160]})

    async def _watch_exits_once(self) -> None:
        """시세 한 번 — 닿았는데 안 닫힌 것이 있으면 하나를 바로 뺀다(나머지는 다음 틱).

        Note:
            목표 닿음은 지금 가격 **또는** 지난 5 분봉 고저(`target_touched`)로 본다 — 조회 틈에
            스친 꼬리와 재시작 전에 닿은 이력을 둘 다 잡는다. 손해 · 지난 시간을 따지지 않는다(T817
            A · A2: 어느 칸에서도 "지금 뺌" 이 유지보다 뚜렷이 나쁘지 않았다).
        """
        records = [r for r in self._session.ledger.records if r.outcome is Outcome.OPEN]
        if not records:
            return
        last = (await self._watch_quote()).last_price
        now = time.monotonic()
        for held in records:
            if self._exit_backoff.get(held.trade_id, 0.0) > now:
                continue  # 방금 거부당했다 — 잠시 뒤 다시
            long = held.direction is Direction.LONG
            if has_real_target(held):
                live = last >= held.planned_target if long else last <= held.planned_target
                if live or self._session.target_touched(held) is not None:
                    await self._exit_touched(held, last)
                    return
            if self._session.stop_mode_of(held) != "touch":
                continue
            if last < held.planned_stop if long else last > held.planned_stop:
                await self._exit_stop_missed(held, last)
                return

    async def _watch_quote(self) -> Quote:
        """보유 감시가 쓰는 시세 — 같은 종목 판이 방금 받은 것이 있으면 같이 읽는다 (T832).

        Returns:
            시세.

        Note:
            🔴 **나눠 써도 된다고 밝힌 조회 어댑터만** 나눠 쓴다(`quote_share_key` — 어느 거래소
            어느 주소의 시세인지). 그 이름이 없으면 예전처럼 판마다 새로 묻는다 — 서로 다른 곳을
            보는 두 어댑터가 같은 이름으로 섞이는 것을 막는다.

            ⛔ 여기서 받은 값은 **닿았는지 보는 데만** 쓴다. 체결 여부 · 청산가는 이 값이 아니라
            거래소에 새로 물어 정한다.
        """
        source = getattr(self._quotes, "quote_share_key", None)
        if not isinstance(source, str) or not source:
            return await self._quotes.get_quote(self.instrument)
        return cast(
            "Quote",
            await shared_read(
                f"quote:{source}:{self.instrument.symbol}",
                lambda: self._quotes.get_quote(self.instrument),
                ttl=QUOTE_SHARE_S,
            ),
        )

    def _ledger_record(self, held: TradeRecord) -> TradeRecord:
        """이 매매의 **지금** 원장 기록 — 없으면 받은 기록 그대로 (T832 · 까닭 기록용)."""
        return next((r for r in self._session.ledger.records if r.trade_id == held.trade_id), held)

    async def _exit_locked(self) -> bool:
        """걸음이 도는 중이면 이번엔 건너뛴다 — 다음 틱이 다시 본다."""
        return self._stepping.locked()

    async def _still_open(self, held: TradeRecord) -> TradeRecord | None:
        """거래소가 먼저 닫았는지 맞춘 뒤 아직 열린 기록을 돌려준다."""
        await self.reconcile()
        return next(
            (
                r
                for r in self._session.ledger.records
                if r.trade_id == held.trade_id and r.outcome is Outcome.OPEN
            ),
            None,
        )

    async def _exit_touched(self, held: TradeRecord, last: Decimal) -> None:
        """목표에 닿았는데 거래소가 안 닫았다 — 시장가로 뺀다 (T816 · T817).

        Args:
            held: 보유 기록.
            last: 지금 가격.
        """
        if await self._exit_locked():
            return
        async with self._stepping:
            before = _closed_count(self)
            try:
                now = await self._still_open(held)
                if now is None:
                    return
                if not self._shared and self._closed_by_exchange_pending():
                    # 🔴 T831 — 거래소는 이미 0 인데(목표 지정가 체결) 대조가 아직 0 이
                    #    이어지는지 기다리는 중이다. 여기서 "지금 가격" 으로 닫으면 원장 청산가가
                    #    거래소 체결가와 갈린다(H_USDT 11-11: 0.03502 대 0.0350293). 대조가 실제
                    #    체결가로 닫게 둔다 — 다음 틱의 `_still_open` 이 다시 대조를 부른다.
                    #    기다림이 끝났는데도 체결가를 못 찾았으면(`live_reconcile_no_fill`) 아래
                    #    옛 길로 지금 가격에 닫는다.
                    self._log.info(
                        "live_target_left_to_reconcile",
                        payload={
                            "trade_id": held.trade_id,
                            "last": str(last),
                            "note": "거래소가 이미 닫았다 — 대조가 실제 체결가로 닫게 둔다(T831)",
                        },
                    )
                    return
                if self._shared and any(
                    self._share_contracts(item) <= 0
                    for item in self._session.ledger.records
                    if item.outcome is Outcome.OPEN
                ):
                    # 🔴 T826 A1 — 계약 수 모르는 몫이 열려 있으면 "남은 내 몫" 계산
                    #    (`거래소 - 다른 몫 합`)이 넘친다. 이 몫의 익절 지정가가 이미 체결됐는데
                    #    조회가 늦으면 시장가가 **모르는 몫의 물량**을 판다. 그래서 익절 지정가가
                    #    걸려 있으면(또는 걸려 있다 사라졌으면) 쉬고, 한 번도 안 걸린 몫만 그 몫
                    #    크기만큼 시장가로 뺀다(손절 놓침 · 신호 청산 · 패닉은 안 막는다 · #8-1).
                    wait = await self._touch_wait_reason(now)
                    if wait is not None:
                        self._exit_backoff[now.trade_id] = time.monotonic() + EXIT_RETRY_BACKOFF_S
                        self._log.warning(
                            "live_target_touch_held",
                            payload={
                                "trade_id": held.trade_id,
                                "target": str(held.planned_target),
                                "last": str(last),
                                "reason": wait,
                                "note": "계약 수 모르는 몫이 열려 있다 — 시장가로 빼지 않고 "
                                "익절 지정가 체결을 기다린다(T826 A1)",
                            },
                        )
                        return
                self._log.warning(
                    "live_target_not_filled",
                    payload={
                        "trade_id": held.trade_id,
                        "target": str(held.planned_target),
                        "last": str(last),
                        "note": "목표에 닿았는데 체결이 안 됐다 — 시장가로 뺀다(T816)",
                    },
                )
                self._session.close_touched(now, at=datetime.now(UTC), price=last)
                # 🔴 T815 C1 — 거래소 청산이 거부되면 원장을 보유 중으로 되돌린다. 안 되돌리면
                #    "원장 닫힘 · 거래소 보유" 로 갈린 채 아무도 다시 닫지 않는다(손절은
                #    `_apply_exit_share` 가 되돌려 걸었다). 재시도는 `EXIT_RETRY_BACKOFF_S` 뒤.
                try:
                    sent = await self._apply_exit(now, shares=[now])
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    # T852 D9 — 던지면 되돌리기 · 저장이 빠져 원장만 닫힌 채 남는다. 실패로 다룬다.
                    sent = False
                    self._log.error(
                        "live_target_exit_raised",
                        payload={"trade_id": now.trade_id, "error": str(exc)[:200]},
                    )
                if not sent:
                    self._rehold_unfilled(
                        [now], outcomes=(Outcome.TAKE_PROFIT, Outcome.SIGNAL_EXIT)
                    )
                    self._exit_backoff[now.trade_id] = time.monotonic() + EXIT_RETRY_BACKOFF_S
                await self._persist()
                if sent:
                    # T832 — 시장가가 나간 뒤에만 남긴다(거부돼 되돌린 것은 닫힌 것이 아니다).
                    await self._note_close_basis(
                        self._ledger_record(now),
                        path="target_touch",
                        basis={
                            "last": last,
                            "touched_by": (
                                "지금 가격"
                                if (
                                    last >= now.planned_target
                                    if now.direction is Direction.LONG
                                    else last <= now.planned_target
                                )
                                else "지난 봉의 고저"
                            ),
                            "note": "목표에 닿았는데 체결이 안 됐다 — 시장가로 뺐다",
                        },
                    )
            finally:
                _notice_closes(self, before)

    async def _touch_wait_reason(self, held: TradeRecord) -> str | None:
        """계약 수 모르는 몫이 열려 있을 때, 목표에 닿은 이 몫의 시장가를 **쉴 까닭** (T826 A1).

        Args:
            held: 목표에 닿은 몫(대조를 거쳐 아직 열려 있다).

        Returns:
            쉴 까닭. 이 몫 크기만큼 시장가로 빼도 되면 None.

        Note:
            사용자 결정(2026-11-10): 익절 지정가가 걸려 있으면 쉬고(거래소가 체결한다), 안 걸려
            있으면 **계약 수를 아는 이 몫만큼만** 시장가로 닫는다.

            🔴 "걸려 있다 사라졌다" 는 "안 걸려 있다" 와 다르다. 익절 지정가가 방금 체결됐는데 체결
            기록 조회가 늦으면 걸린 목록에도 기록에도 없다 — 그때 시장가를 내면 모르는 몫의 물량이
            나간다(A1 결함이 되살아난다). 그래서 이 러너가 걸었거나 걸린 것을 본 몫은 쉰다: 체결이면
            다음 대조가 이름으로 닫고, 누가 거둔 것이면 1 분 안에 `_ensure_share_target` 이 다시
            건다(가격이 목표를 지났으면 그 지정가가 바로 체결된다). 다시 걸기가 실패하면 표식을
            지우므로 다음 닿음에서 시장가가 나간다. 이 가름은 추론이다 — 체결 기록이 얼마나 늦는지는
            재지 않았다.
        """
        if self._share_contracts(held) <= 0:
            return "이 몫의 계약 수를 모른다"
        if not isinstance(self._orders, OrdersAware):
            return None
        try:
            rows = await self._orders.open_orders(self.instrument)
        except Exception as exc:
            self._log.warning("live_reconcile_unreadable", payload={"error": str(exc)[:140]})
            return "걸린 주문을 못 읽었다"
        if any(self._names_mine(str(row.get("text", "")), held, "tp") for row in rows):
            self._share_tp_seen.add(held.trade_id)
            return "익절 지정가가 걸려 있다"
        if held.trade_id in self._share_tp_seen:
            return "걸려 있던 익절 지정가가 사라졌다"
        return None

    def _rehold_unfilled(
        self, shares: Sequence[TradeRecord], *, outcomes: tuple[Outcome, ...]
    ) -> None:
        """원장은 닫혔는데 거래소 청산이 안 나간 기록을 **보유 중으로 되돌린다** (T815 C1).

        Args:
            shares: 판정 전에 열려 있던 기록(OPEN 그대로) — 이것으로 되돌린다.
            outcomes: 되돌릴 지금 결과. 목표 청산만 되돌리고 다른 청산은 기존 재시도 길에 둔다.

        Note:
            되돌린 기록은 다음 틱(감시) · 다음 걸음(세션 판정)이 닿음을 다시 보고 다시 닫는다. 값은
            만들지 않는다 — 판정 전 기록 그대로다(규칙 #4).
        """
        for share in shares:
            cur = next(
                (r for r in self._session.ledger.records if r.trade_id == share.trade_id), None
            )
            if cur is None or cur.outcome not in outcomes:
                continue
            self._session.ledger.replace(share)
            self._session.rehold(share)
            # 보유 중으로 되돌렸으니 미뤄 둔 다시 닫기는 뜻이 없다 — 감시가 닿음을 다시 본다.
            self._exit_state()[0].pop(share.trade_id, None)
            self._exit_due_map().pop(share.trade_id, None)
            self._exit_stale_set().discard(share.trade_id)
            self._log.warning(
                "live_exit_reverted",
                payload={
                    "trade_id": share.trade_id,
                    "was": cur.outcome.value,
                    "note": "청산 주문이 안 나가 원장을 보유 중으로 되돌렸다 — 다시 시도한다",
                },
            )
        self._session.journal()

    async def _exit_stop_missed(self, held: TradeRecord, last: Decimal) -> None:
        """손절가를 지났는데 거래소 조건부가 안 터졌다 — 시장가로 던진다 (T815 S1).

        Args:
            held: 보유 기록.
            last: 지금 가격.
        """
        if await self._exit_locked():
            return
        async with self._stepping:
            before = _closed_count(self)
            try:
                now = await self._still_open(held)
                if now is None:
                    return
                # 🔴 T831 — 대조가 거래소 0 을 확인하는 중이어도 **기다리지 않고** 던진다(Fable
                #    점검 2번: 그 0 이 진입 직후 조회 지연이면 손절 없는 포지션이 20 초 남는다).
                #    던지는 쪽이 안전하게 고쳐졌다 — 한 다리 판은 이어진 0 이면 안 던지고 처음 0
                #    이면 reduce-only(비었으면 거절될 뿐), 몫 판은 내 몫이 남았을 때만 던진다.
                pending = self._closed_by_exchange_pending()
                self._fired(
                    "stop_missed", f"손절가 {now.planned_stop} 를 지났는데 안 터졌다 @ {last}"
                )
                sent = await self._panic_close(now, "손절가를 지났는데 거래소 손절이 안 터졌다")
                if pending or not sent:
                    # 거래소가 이미 닫았을 가능성이 크다 — 대조가 닫을 때까지 5 초마다 같은 시장가 ·
                    # 거절 · 경보를 되풀이하지 않는다(다음 시도는 0 확인 시간 뒤).
                    self._exit_backoff[now.trade_id] = time.monotonic() + ZERO_CONFIRM_SECONDS
                await self.reconcile()
                await self._persist()
                # T832 — 던졌다는 사실과 그때 본 값. 대조가 닫았으면 그쪽이 까닭을 따로 남긴다.
                await self._note_close_basis(
                    self._ledger_record(now),
                    path="stop_missed",
                    basis={
                        "last": last,
                        "market_order_sent": sent,
                        "zero_pending": pending,
                        "note": "손절가를 지났는데 거래소 손절이 안 터졌다 — 시장가로 던졌다",
                    },
                )
            finally:
                _notice_closes(self, before)

    @staticmethod
    def _names_mine(text: str, held: TradeRecord, kind: str) -> bool:
        """주문 이름이 이 매매의 `kind`(en · tp) 다리인가 — 판 표식이 있어도 매매 앞 8 자는 있다."""
        return held.trade_id[:8] in text and f"-{kind}-" in text

    async def _ensure_share_targets(self) -> None:
        """몫 모드의 열린 매매마다 목표가 지정가가 걸려 있게 한다 (T814 · 이어받기 포함)."""
        if not self._shared or self.observe_only or not isinstance(self._orders, OrdersAware):
            return
        shares = [r for r in self._session.ledger.records if r.outcome is Outcome.OPEN]
        if not any(self._share_contracts(r) > 0 and has_real_target(r) for r in shares):
            return
        # T831 — 걸린 주문 목록을 한 번만 읽어 몫마다 나눠 쓴다(몫은 자기 이름의 줄만 본다).
        try:
            rows = cast("list[dict[str, Any]]", await self._orders.open_orders(self.instrument))
        except Exception:
            return
        for held in shares:
            with contextlib.suppress(Exception):
                await self._ensure_share_target(held, rows)

    async def _ensure_share_target(
        self, held: TradeRecord, rows: Sequence[Mapping[str, Any]] | None = None
    ) -> None:
        """이 몫의 목표가 지정가 하나 — 멱등 (T814).

        Args:
            held: 몫 기록.
            rows: 걸린 주문 목록(이미 읽었으면). None 이면 여기서 읽는다.

        Note:
            먼 형식 목표 · 계약 수를 모르는 몫에는 안 건다. 일부 체결된 주문이 있으면 건드리지
            않는다 — 남은 양은 감시(`_exit_touched`)가 닫는다. 이미 다 체결됐으면 대조가 닫는다.
        """
        contracts = self._share_contracts(held)
        if contracts <= 0 or not has_real_target(held):
            return
        if rows is None:
            rows = cast(
                "list[dict[str, Any]]",
                await self._orders.open_orders(self.instrument),  # type: ignore[attr-defined]
            )
        mine = [r for r in rows if self._names_mine(str(r.get("text", "")), held, "tp")]
        placed_done = False
        if not mine:
            # 목록에 없으면 주문 번호로 **한 번만** 묻는다 — 아직 걸려 있나 · 체결돼 끝났나를 같은
            # 답에서 읽는다(T852 — 같은 조회를 두 번 하지 않는다).
            mine, placed_done = await self._placed_target_state(held)
        left = sum(abs(int(str(r.get("left") or 0))) for r in mine)
        if mine:
            self._share_tp_seen.add(held.trade_id)
            if left == contracts or any(
                abs(int(str(r.get("left") or 0))) != abs(int(str(r.get("size") or 0))) for r in mine
            ):
                return
            for row in mine:
                gone = await self._orders.cancel_order(str(row["id"]))
                got = getattr(gone, "filled_quantity", None)
                if got and Decimal(str(got)) > 0:
                    # T852 B7 — 거두는 사이 (일부) 체결됐다. 원장 크기 전부로 다시 걸면 그만큼
                    # 남의 몫 계약을 판다 — 남은 것은 대조 · 감시가 다룬다.
                    return
        elif placed_done or await self._share_target_filled(held):
            return
        # 🔴 T852 B7 · D8 — 위에서 조회를 기다리는 사이 이 몫이 닫혔으면 걸지 않는다(닫힌 몫의
        #    줄이기 전용 지정가는 나중에 남의 몫을 판다).
        if self._ledger_record(held).outcome is not Outcome.OPEN:
            return
        order = share_target_order(held, self.instrument, contracts, run=self._run_key)
        try:
            done = await self._orders.submit_order(order)
        except Exception as exc:
            self._log.warning(
                "live_share_target_failed",
                payload={
                    "trade_id": held.trade_id,
                    "error": str(exc)[:160],
                    "note": "목표 주문을 못 걸었다 — 1 분 뒤 다시 걸고 감시가 받친다",
                },
            )
            self._share_tp_seen.discard(held.trade_id)
            return
        self._share_tp_seen.add(held.trade_id)
        if done.broker_order_id:
            self._share_tp_placed[held.trade_id] = str(done.broker_order_id)
        self.orders += 1
        await self._note_order(
            held.trade_id,
            role="익절",
            status=done.status.value,
            order_id=str(done.broker_order_id or ""),
            contracts=str(contracts),
            price=held.planned_target,
        )

    async def _placed_target_state(self, held: TradeRecord) -> tuple[list[dict[str, str]], bool]:
        """목록에 없는 우리 익절 지정가를 **주문 번호로 직접** 묻는다 (T833 · T852 B7).

        Args:
            held: 몫 기록.

        Returns:
            `(걸려 있는 줄, 체결돼 끝났나)`. 아직 걸려 있으면 그 한 줄과 거짓. 끝났고 체결 수량이
            있으면 빈 목록과 참 — 다시 걸지 않는다(원장은 대조가 그 체결가로 닫는다). 번호를
            모르거나 · 못 읽거나 · 체결 없이 끝났으면 빈 목록과 거짓(예전 길 그대로 다시 건다).

        Note:
            🔴 T852 B7 — 익절 지정가가 방금 다 체결되면 걸린 목록에서 사라지고, 끝난 주문 목록에는
            아직 안 실렸을 수 있다. 그 틈에 "없네" 하고 같은 크기의 줄이기 전용 지정가를 또 내면,
            가격이 이미 목표라 **같은 종목의 다른 몫 계약이 그 자리에서 팔린다**. 번호로 물은 답은
            목록 지연과 무관하다. 한 번 물어 두 가지를 다 읽는다(조회를 늘리지 않는다).

            🔴 실측(2026-11-10 16:00 UTC · DASH · WLD): 진입 직후 보호 걸기가 익절을 걸고(응답
            `open`) 0.15 초 뒤 걸음 끝 점검이 걸린 주문 목록을 읽었는데 그 주문이 아직 안 보였다
            → 같은 이름을 또 내서 거래소가 `REDUCE_ONLY_FAIL` 로 거절했다. 돈은 안 움직였지만
            경고 · 헛 호출이 남고 "한 번도 안 걸림" 으로 표식이 지워졌다. 시각 문턱을 두지
            않는다 — 번호로 물은 답만 믿는다. 물을 수 없거나 · 못 찾거나 · 이미 끝났으면 아무것도
            바꾸지 않는다.
        """
        order_id = self._share_tp_placed.get(held.trade_id)
        if not order_id or not hasattr(self._orders, "order_detail"):
            return [], False
        try:
            found = cast(
                "dict[str, str] | None",
                await self._orders.order_detail(order_id),  # type: ignore[attr-defined]
            )
            if not found or not self._names_mine(str(found.get("text", "")), held, "tp"):
                return [], False
            if str(found.get("status", "")) == "open":
                return [dict(found)], False
            size = abs(int(str(found.get("size") or 0)))
            left = abs(int(str(found.get("left") or 0)))
        except Exception:
            return [], False
        return [], size - left > 0

    async def _share_target_filled(self, held: TradeRecord) -> bool:
        """이 몫의 목표가 지정가가 몫 크기만큼 체결됐나 (T814)."""
        if not hasattr(self._orders, "recent_orders"):
            return False
        rows = await self._recent_rows()
        filled = 0
        for row in rows:
            if self._names_mine(str(row.get("text", "")), held, "tp") and row.get("fill_price"):
                size, left = (
                    abs(int(str(row.get("size") or 0))),
                    abs(int(str(row.get("left") or 0))),
                )
                filled += size - left
        return filled > 0 and filled >= self._share_contracts(held)

    async def _recover_share_contracts(self, held: TradeRecord) -> int:
        """진입 응답을 못 받은 몫의 계약 수를 **거래소 체결 기록**에서 되찾는다 (T815 C2 · R2).

        Args:
            held: 몫 기록.

        Returns:
            되찾은 계약 수. 기록에 이 몫의 진입 체결이 없으면 0.

        Note:
            🔴 몫 모드는 계약 수를 모르면 손절을 못 건다. 응답이 유실되면 체결됐는데도 0 으로 남아
            포지션이 무방비였다. 추정이 아니라 이 매매 이름의 체결만 읽는다(규칙 #6).
        """
        if not hasattr(self._orders, "recent_orders"):
            return 0
        rows = cast(
            "list[dict[str, str]]",
            await self._orders.recent_orders(self.instrument),  # type: ignore[attr-defined]
        )
        got = 0
        for row in rows:
            if self._names_mine(str(row.get("text", "")), held, "en") and row.get("fill_price"):
                size, left = (
                    abs(int(str(row.get("size") or 0))),
                    abs(int(str(row.get("left") or 0))),
                )
                got += size - left
        if got <= 0:
            return 0
        self._session.ledger.replace(dc_replace(held, contracts=got))
        self._log.warning(
            "live_share_contracts_recovered",
            payload={
                "trade_id": held.trade_id,
                "contracts": got,
                "note": "진입 응답을 못 받았다 — 거래소 체결 기록에서 계약 수를 되찾았다",
            },
        )
        return got

    async def _keep_fresh(self) -> None:
        """**모든 축을 스스로 채운다** — 화면이 보든 말든.

        Note:
            🔴 사용자 지적 2026-08-18: *"지금 봉 갱신이 실시간으로는 아예 안되는거야?
            거의 다 딜레이가 2배씩인데"*. 맞다. 실측 (간격 대비 배수):

                10s 3.67x · 30s 2.22x · 1m 3.61x · 5m 2.12x · 15m 1.71x · 1d 1.46x

            갱신이 **화면 요청에 묶여 있었다** — `/state?frame=X` 가 올 때만 그 축을
            채웠다. 그래서 안 보는 축은 영원히 낡고, 보는 축도 화면이 멈추면 같이 멈춘다.

            ⇒ 급전을 채우는 것은 **화면의 일이 아니다.** 러너가 자기 주기로 돈다.

            ⚠️ 축마다 자기 간격으로만 조회한다 (`refresh` 의 TTL). 9개 축을 같은 주기로
            때리면 1d 봉을 초 단위로 묻게 되고, 그것은 레이트리밋을 부른다.

            ⛔ 예외가 나도 멈추지 않는다. 급전 채우기가 실패한다고 판정이 멈추면
            **점검이 위험 자체가 된다** — 그 실패는 감사가 잡는다.
        """
        while True:
            await asyncio.sleep(FRESH_TICK)
            # ⭐ T313 — 화면이 고른 보기용 축이 아직 안 실렸으면 이번 차례에 싣는다(`refresh`) ·
            #    아무도 안 보게 된 보기용 축은 내린다.
            watched_new = (
                [
                    frame
                    for frame, seen in self._watched.items()
                    if frame not in self._feed.timeframes and time.monotonic() - seen < WATCH_TTL
                ]
                if self._decision
                else []
            )
            self._drop_unwatched()
            for frame in (*self._feed.timeframes, *watched_new):
                # 🔴 **아무도 안 보는 축은 안 당긴다** (2026-08-29 실측으로 잡았다).
                #
                #    계측이 붙고 나서야 숫자가 나왔다: 한도의 **156%** 를 쓰고 있었다
                #    (`used 3747 / limit 2400`). 판 6개가 각자 9개 축을 계속 데우는데,
                #    사람은 그중 하나를 본다 — 나머지 여덟은 밴을 부르는 값이다.
                #
                #    ⇒ 판정에 필요한 축은 언제나 데우고, **보기용은 누가 볼 때만** 데운다.
                if not self._needs(frame):
                    continue
                # ⭐ T268 #5 — 연속 실패한 축은 지수 백오프로 쉰다(≤60s). 로그는 상태가 바뀔 때만:
                #    첫 실패와 회복. 매 초 같은 경고를 찍으면 밴 중에 로그가 디스크를 먹는다.
                failures, until = self._refresh_state.get(frame, (0, 0.0))
                if failures and time.monotonic() < until:
                    continue
                try:
                    await self.refresh(frame)
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    failures += 1
                    self._refresh_state[frame] = (
                        failures,
                        time.monotonic() + refresh_backoff_s(failures),
                    )
                    if failures == 1:
                        self._log.warning(
                            "live_refresh_failed",
                            payload={"frame": frame.value, "error": str(exc)[:140]},
                        )
                else:
                    if failures:
                        self._log.info(
                            "live_refresh_recovered",
                            payload={"frame": frame.value, "after": failures},
                        )
                    self._refresh_state.pop(frame, None)

    async def _chase_trigger(self) -> None:
        """**방아쇠 축을 쫓는다** — 그 축 봉이 마감되면 한 걸음 돈다 (T17).

        Note:
            🔴 **웹소켓은 진입 축만 준다.** 축마다 구독하면 10초봉이 초당 수십 프레임을
            밀어 넣고 그 대부분은 아무도 안 보는 축이다 — 그래서 방아쇠 축만 REST 로
            촘촘히 채운다.

            ⭐ `refresh` 의 TTL 이 간격의 1/10 이라 10초봉은 1초에 한 번까지 물을 수
            있다. 그보다 자주 물어도 새 봉이 없다.

            ⛔ **진입 축과 같으면 아예 안 돈다** — 0.1 은 이 루프가 없는 것과 같다.

            ⚠️ 여기서 `_one_step` 을 직접 부른다. 스트림 루프와 **같은 함수**를 쓰므로
            판정 경로는 여전히 하나다 (원칙 P3).
        """
        trigger = self._session.price_frame
        if trigger is None or trigger is self.entry:
            return
        while True:
            await asyncio.sleep(TRIGGER_TICK)
            try:
                if not await self.refresh(trigger):
                    continue
                # 🔴 **REST 로 채운 봉은 스스로 판정을 깨우지 않는다.** `refresh` 는
                #    `backfill` 을 쓰고, 그것은 `_arrived` 를 안 켠다 — 켜면 0.1 이
                #    구멍을 메울 때마다 한 걸음 더 돈다. 그래서 여기서 명시적으로 깨운다.
                self._feed.wake()
                await self._one_step()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self.failures += 1
                self.last_error = f"방아쇠 판정: {exc}"[:200]
                self._log.error(
                    "live_trigger_step_failed",
                    payload={"error": str(exc)[:200], "frame": trigger.value},
                )

    async def _keep_watching_book(self) -> None:
        """**들고 있는 동안에도 나갈 수 있는지** 본다 (사용자 제안 2026-08-20).

        Note:
            🔴 사용자 지적: *"들고 있는 동안 호가가 마르는 경우"*. 유동성 문은 판을
            **띄울 때 한 번만** 돌았고, 그 뒤로는 아무도 다시 안 봤다 — 나갈 때가 되어서야
            알았고, SPCX 는 그 상태로 증거금 420 을 15시간 묶었다.

            ⛔ **말랐다고 던지지 않는다.** 실측이 반대를 가리킨다:

            ```
            그때 시장가로 던졌다면   -420   (호가가 표시가에서 22% 아래였다)
            표시가 아래에서 기다렸더니 -74
            ```

            호가는 잠깐 얇아졌다 돌아오는 일이 흔하고, 그때마다 던지면 멀쩡한 포지션을
            매번 손해 보고 닫는다.

            ⇒ 자동으로 하는 것은 **더 묶이지 않게 하는 것뿐**이다 (`liquid = False`).
              나가는 값은 사람이 정한다 — 화면이 계산해 버튼으로 내놓는다.

            ⛔ **못 읽으면 막지 않는다** (§1.2.1). 조회 실패로 새 진입이 멎으면 그것도
            조용한 고장이다.
        """
        if self.observe_only:
            # ⛔ 주문을 안 내는 판이다 — 호가를 볼 이유가 없다.
            return
        while True:
            await asyncio.sleep(BOOK_TICK)
            with contextlib.suppress(Exception):
                await self.check_book()
            # ⭐ **같은 박자로 본다** — 예산 합도 계좌도 분 단위로 움직인다. 걸음마다
            #   재면 판 여섯에 DB·거래소 왕복이 그만큼 곱해진다.
            with contextlib.suppress(Exception):
                await self.check_funding()

    async def check_funding(self) -> None:
        """**판들의 예산 합이 계좌 안에 드는가** (사용자 신고 2026-08-21).

        Note:
            🔴 이 검사는 판을 **띄울 때만** 돌았다 (`_budget_room`). 실측:

            ```
            띄울 때    판 6개 x 예산 50 = 300  <  계좌 348   ✅ 통과
            두 시간 뒤  예산 합 300           >  계좌 278   🔴 넘었다
            ```

            예산은 그대로인데 **계좌가 줄었다.** 그때부터 새 주문마다 Gate 가
            `LIQUIDATE_IMMEDIATELY` 로 거절했다 — 실측 실패 3회.

            ⚠️ **`available` 이 아니라 총액으로 잰다.** 포지션에 들어간 돈은 사라진 돈이
            아니다 — 이 프로젝트가 반복해서 틀린 지점이다.

            ⛔ **예산을 자동으로 줄이지 않는다.** 어느 판을 깎을지는 사람이 정한다.
            ⛔ **못 읽으면 막지 않는다** (§1.2.1) — 조회 실패가 곧 정지가 되면 안 된다.

            🔴 **펀드 판은 이 검사를 안 쓴다** (2026-09-26). 펀드 판의 저장 예산은 판을 만든 날의
            몫(총자본 ÷ 종목 수)이고 갱신되지 않아, 합이 늘 **그날의 자본**이다 — 펀드가 2% 만
            잃어도 40판이 전부 멈췄고(2026-09-25 17:30 UTC · 예산 합 417.31 > 계좌 406.82) 새
            진입이 없으니 스스로 풀리지도 않았다. 펀드 판의 크기는 `_usable_equity`(예산 · 거래소
            가용 중 작은 쪽 x 0.99)가 이미 계좌 안으로 잡고, 예산은 틱마다 지갑 총액에 다시 맞춘다 —
            이 검사가 막으려던 `LIQUIDATE_IMMEDIATELY` 가 생기지 않는다. 단독 판은 그대로 잰다.
        """
        if getattr(self._session, "fund_name", None) is not None:
            if not self._session.funded:
                self._log.info(
                    "live_funded_again",
                    payload={"note": "펀드 판 — 계좌 예산 검사를 안 쓴다(2026-09-26)"},
                )
            self._session.funded = True
            self.short_by = None
            return
        if self.observe_only or self._store is None:
            return
        if not isinstance(self._orders, MarginAware):
            return
        try:
            cash = Decimal(str((await self._orders.get_balance()).cash))
            total = cash + await self._orders.account_margin()
            taken = sum(
                (
                    Decimal(str(row["margin"]))
                    for row in await self._store.open_runs(live=True)
                    if row.get("margin")
                ),
                Decimal(0),
            )
        except Exception as exc:
            self._log.warning("live_funding_unreadable", payload={"error": str(exc)[:140]})
            return
        if total <= 0 or taken <= 0:
            return
        # ⭐ 허용치는 `config/risk.yml` 의 `funding_shortfall_tolerance_pct` (2026-09-06). 예산 합은
        #    띄울 때의 자본이고 계좌는 수수료·미실현 손익으로 매 봉 움직인다 — 자본을 전부 예산으로
        #    쓴 펀드가 첫 수수료 한 푼(0.0049)에 "0.00 많다" 로 전 판의 새 진입이 막혔다(실계좌
        #    실측). 판정은 decision 층의 몫이다.
        short = funding_shortfall(load_risk_settings(), budgets=taken, account=total)
        was = self._session.funded
        self._session.funded = short is None
        self.short_by = None if short is None else f"{short:.2f}"
        if was and not self._session.funded:
            # 🔴 **바뀌는 순간에만 크게 남긴다** — 걸음마다 쌓으면 진짜 사건이 묻힌다.
            self._fired("underfunded", f"예산 합 {taken:.2f} > 계좌 {total:.2f}")
            self._log.error(
                "live_underfunded",
                payload={
                    "budgets": f"{taken:.2f}",
                    "account": f"{total:.2f}",
                    "short_by": self.short_by,
                    "note": "새 진입을 막았다 — 어느 판의 예산을 줄일지는 사람이 정한다",
                },
            )
        elif not was and self._session.funded:
            self._log.info("live_funded_again", payload={"account": f"{total:.2f}"})

    async def check_book(self) -> None:
        """호가창을 한 번 재고 결과를 `dry` 에 담는다.

        Note:
            ⭐ **명목은 이 판이 실제로 굴리는 크기**다 — 예산 x 배율. 판마다 크기가
            다르므로 같은 호가창이라도 답이 다를 수 있다.

            ⚠️ **못 읽었으면 아무것도 안 바꾼다.** `read=False` 를 "말랐다" 로 읽으면
            네트워크가 흔들릴 때마다 새 진입이 멎는다.
        """
        book = self._session.ledger
        notional = book.sizing_base * book.leverage
        got = await probe_book(self._orders, self.instrument, notional)
        if not got.read:
            return
        was = self._session.liquid
        self._session.liquid = got.ok
        self.dry = (
            None
            if got.ok
            else {
                "why": got.why,
                "mark": str(got.mark),
                "bid": str(got.bid or ""),
                "bid_gap_pct": f"{got.bid_gap_pct:.2f}",
                "bid_depth": f"{got.bid_depth:.0f}",
                "note": "던지지 않는다 — 새 진입만 막았다. 나갈 값은 사람이 정한다",
            }
        )
        if was and not got.ok:
            # 🔴 **바뀌는 순간에만 크게 남긴다.** 5분마다 같은 줄을 쌓으면 진짜 사건이
            #    그 안에 묻힌다 (밤사이 `live_account_unreadable` 3979줄을 겪었다).
            self._fired("book_dry", got.why)
            # 경고 등급(오류 아님) — 시장 상태다(얇은 알트 호가가 몇 분씩 마르고 돌아온다).
            # 오류로 적으면 점검표 "오류" 칸이 이 깜박임으로 차서 진짜 오류가 묻힌다
            # (2026-11-21 · 24 시간 73 번). 막는 동작은 그대로 · 점검표가 따로 센다.
            self._log.warning(
                "live_book_dry",
                payload={**(self.dry or {}), "symbol": self.instrument.symbol},
            )
        elif not was and got.ok:
            self._log.info(
                "live_book_wet",
                payload={"symbol": self.instrument.symbol, "note": "호가가 돌아왔다"},
            )

    def _probe_busy(self) -> bool:
        """지금 자주 점검해야 하나 — 열린 매매 · 걸린 표 · 감사 이상 중 하나라도 있으면.

        Note:
            빈 판의 점검을 늦추는 것이지 끄는 것이 아니다(`PROBE_IDLE_TICK`). 감사가 이상을
            남겼으면(고아 포지션 · 무방비) 원장이 비어 있어도 자주 돈다 — 유령 포지션을 늦게
            알면 안 된다.
        """
        session = self._session
        if any(item.outcome is Outcome.OPEN for item in session.ledger.records):
            return True
        if session.waiting_trade is not None or session.positions:
            return True
        return bool(self.findings)

    async def _keep_probing(self) -> None:
        """**점검을 스스로 돈다** — 사람이 누를 때까지 기다리지 않는다.

        Note:
            🔴 사용자 지적 2026-08-18: *"난 봉 점검을 사람이 굳이 굳이 눌러서 점검해야
            하는 이유를 전혀 모르겠어."* 맞다. 점검은 *"봉이 흐르는가"* 를 묻는 일이고,
            그 답은 **사람이 궁금해하기 전에** 알고 있어야 한다.

            ⚠️ 버튼은 남긴다 — *"지금 당장 확인"* 은 여전히 필요하다. 다만 **누르기
            전에는 모른다** 는 상태가 없어진다.

            ⚠️ 주기를 길게 잡는다. 거래소에 REST 를 따로 때리는 일이라, 봉이 흐르는지
            보려고 봉보다 자주 물을 이유가 없다.
        """
        while True:
            await asyncio.sleep(PROBE_TICK if self._probe_busy() else PROBE_IDLE_TICK)
            # 🔴 T852 D3 — 단계마다 따로 돈다(`_tolerate`). 예전에는 한 try 에 줄줄이 묶여, 맨 앞의
            #    봉 조회(`probe` · 화면용)가 한 번 실패하면 그 회차의 대조 · 감사 · 손절 다시 걸기 ·
            #    거두기 재시도 · 이어받기가 전부 빠졌다. 뒤 단계들은 주문 쪽 조회만 쓴다.
            with self._tolerate("leverage"):
                # T852 C3 — 배율을 못 맞춰 관찰 전용이 된 판을 다시 맞춘다(맨 앞 — 풀리면 아래
                # 손절 점검이 이 회차에 바로 돈다).
                await self._resync_leverage()
            with self._tolerate("probe"):
                self.last_probe = await self.probe()
            with self._tolerate("absorb"):
                # 🔴 **거래소가 먼저 채웠는지도 여기서 따라잡는다** (2026-09-06 사고 —
                #    4h 축에서 지정가가 봉 중간에 채워졌는데 원장이 4시간 동안 몰랐다).
                await self._absorb_between_bars()
            # 🔴 T852 D8 — **원장을 바꾸는 단계는 걸음과 같은 자물쇠 안에서** 돈다(펀딩 붙이기 ·
            #    대조 · 손절 다시 걸기 · 거두기). 예전에는 "잡으면 그사이 걸음이 통째로
            #    건너뛰어진다" 며 시작할 때만 걸음 중인지 보고 자물쇠는 안 잡았다 — 그래서 조회를
            #    기다리는 사이
            #    걸음이 같은 기록을 바꾸면 낡은 사본으로 원장을 덮거나, 닫힌 몫의 손절을 다시
            #    걸 수 있었다. 이제 걸음이 겹치면 잠깐 뒤 다시 걸므로(`_step_this_bar`) 잡아도 된다.
            #    걸음이 도는 중이면 이 회차는 건너뛴다 — 걸음 안에서도 같은 단계가 돈다.
            with self._tolerate("funding"):
                # ⭐ 펀딩 정산을 열린 매매에 (T226) — 5분마다 · 실패는 경고만.
                if not self._stepping.locked():
                    async with self._stepping:
                        await self._sync_funding()
            with self._tolerate("entries"):
                # T852 A5 — 응답을 못 받은 진입을 거래소 기록으로 가른다. 대조보다 **먼저** —
                # 대조가 "거래소 0" 을 보고 남의 체결가로 닫기 전에 거둔다. 걸음과 겹치지 않게.
                if self._entry_unknown_map() and not self._stepping.locked():
                    async with self._stepping:
                        await self._resolve_unknown_entries()
                        await self._persist()
            with self._tolerate("reconcile"):
                # 🔴 **거래소가 먼저 닫았는지 여기서 따라잡는다** (사용자 지적
                #    2026-08-18: *"실제 주문은 이미 손절 난 상태야. (…) 화면에서는
                #    해당 포지션을 보유 중인걸로 보여"*).
                #
                #    청산 판정은 봉이 마감돼야 도는데 조건부 손절은 **가격이 닿는
                #    순간** 발동한다. 봉을 기다리면 최대 15분 동안 화면이 거짓말한다.
                #
                # ⚠️ 이것은 **판정이 아니라 사실 확인**이다 — 진입 판단은 여전히 봉
                #    마감에서만 돈다 (절대 규칙 #5).
                before = _closed_count(self)
                # 🔴 T831 — 걸음(청산 · 진입 판단)이 도는 중이면 이번 대조는 건너뛴다. 같은 몫을 두
                #    태스크가 동시에 판단하지 않게(걸음 안에서도 대조가 돈다 · 30 초 뒤 다시 본다).
                #    T852 D8 — 자물쇠를 잡고 돈다(위 설명).
                if not self._stepping.locked():
                    async with self._stepping:
                        if await self.reconcile():
                            # 🔴 원장이 바뀌었다 — 봉 마감을 기다리면 최대 15분 동안 DB 가
                            #    보유중이라고 말한다.
                            await self._persist()
                            # ⭐ 거래소 손절(`stop_mode: touch`)은 **여기서** 닫힌다 — 걸음이
                            #    아니라. 펀드에 알려야 실현 손실이 다음 4h 경계를 안 기다리고
                            #    크기에 들어간다 (2026-09-22).
                            _notice_closes(self, before)
            with self._tolerate("audit"):
                # 🔴 **감사도 여기서 돈다** (T15-4). 걸음에서만 돌면 판정이 멈춘 순간
                #    감사도 같이 멈춘다 — 정지를 재는 항목이 정지에 같이 죽는다.
                #
                # ⚠️ 거짓 경보 수명도 짧아진다. 예전에는 잘못된 경보가 **15분 동안**
                #    화면에 붙어 있었다 (진입 축 간격이 곧 갱신 주기였다).
                await self._run_audit()
            with self._tolerate("guard_stop"):
                # 🔴 **무방비를 봤으면 다음 걸음까지 기다리지 않는다** (2026-08-31).
                #
                #    감사는 30초 만에 알았는데 고치는 자리(`_guard_stop`)가 걸음 안에만
                #    있었고, 라이브 급전은 **진입축**(4h)으로 걸음을 준다 — 알고도
                #    2시간 12분을 무방비로 뒀다 (`_guard_stop` docstring 의 실측).
                #
                # ⭐ **감사 결과를 조건으로 쓴다.** 매 틱 거래소에 조건부를 물으면
                #    판 수만큼 왕복이 늘고, 그 목록은 감사가 방금 읽었다 (항목 ⑤) —
                #    같은 사실을 두 번 묻지 않는다.
                #
                # ⛔ **고치는 것은 감사가 아니라 이 루프다.** 감사는 보는 일만 한다
                #    (`audit` docstring) — 섞으면 점검이 상태를 바꿔서 다음에 무엇이
                #    원인이었는지 알 수 없게 된다.
                #
                # 🔴 T852 — 진입 문(`guarded`)이 닫혀 있을 때도 다시 건다. 손절 걸기 호출만 한 번
                #    실패하고 옛 손절은 걸려 있으면 감사에 `stop_missing` 이 안 떠, 다음 걸음까지
                #    (1 ~ 4 시간) 그 종목 새 진입이 막힌 채였다.
                if (
                    any(item["code"] == "stop_missing" for item in self.findings)
                    or not self._session.guarded
                ) and not self._stepping.locked():
                    async with self._stepping:
                        await self._guard_stop(escalate=False)
            with self._tolerate("share_exit_recover"):
                # T852 D5 — "거래소 계약 수 ≠ 몫 합" 이 이어지면, 원장은 닫혔는데 거래소엔 남은
                # 몫이 있는지 본다(다시 닫기 줄이 사라진 경우). 어긋남이 이어질 때만 묻는다.
                if self._share_size_streak >= 2 and not self._stepping.locked():
                    async with self._stepping:
                        await self._recover_pending_share_exits()
            with self._tolerate("withdrawals"):
                # 🔴 T831 — 닫힌 몫인데 못 거둔 손절 · 익절을 다시 거둔다(남으면 남의 몫을 닫는다).
                if self._withdraw_retry_map() and not self._stepping.locked():
                    async with self._stepping:
                        await self._retry_withdrawals()
            with self._tolerate("uncovered_tidy"):
                # T1225 결정 1 — 이 판이 덮기 손절을 걸었을 때만 그것이 덮던 계약이 아직 있는지 본다
                # (없어진 채 유예를 넘기면 거둔다 — 열린 몫 계약을 옛 값에서 닫지 않게).
                if self._cover_map() and not self._stepping.locked():
                    async with self._stepping:
                        await self._tidy_covers()
            with self._tolerate("adopt"):
                # 🔴 **고아도 다음 걸음까지 기다리지 않는다** (T599 · 2026-10-24). 감사는 1 분 안에
                #    "원장 없음 / 거래소 보유중" 을 봤는데 이어받기(`_retry_adopt`)가 걸음 안에만
                #    있어 4h 판은 4 시간 뒤에야 이어받고 손절을 다시 걸었다(10-23 SUSHI). 감사
                #    뒤에 부른다 — 감사가 센 연속 수(`_mismatch_streak`)가 조건 · 60 초 묶음 그대로.
                #
                # 🔴 T852 D8 — 걸음과 **같은 자물쇠 안**에서 부른다(`manual_adopt` 와 같다). 밖에서
                #    부르면 이어받기가 조회를 기다리는 사이 걸음이 새 몫을 들어, 원장에 넣은 기록이
                #    "아직 안 보낸 새 계획" 으로 읽혀 진입이 한 번 더 나갈 수 있다. 걸음이 도는
                #    중이면 건너뛴다 — 걸음 시작에서도 부른다.
                if not self._stepping.locked():
                    async with self._stepping:
                        await self._retry_adopt()

    @contextlib.contextmanager
    def _tolerate(self, stage: str) -> Generator[None]:
        """점검 루프의 한 단계 — 던지면 경고만 남기고 **다음 단계로 간다** (T852 D3).

        Args:
            stage: 단계 이름(로그).

        Note:
            취소(`CancelledError`)는 `Exception` 이 아니라 그대로 올라간다 — 루프가 멈춰야 한다.
        """
        try:
            yield
        except Exception as exc:
            self._log.warning(
                "live_probe_failed", payload={"stage": stage, "error": str(exc)[:140]}
            )

    async def _consume(self) -> None:
        """스트림 한 번 — 끊기면 반환한다 (`run` 이 다시 부른다)."""
        linked = getattr(self._stream, "reconnects", 0)
        async for item in self._stream.stream():
            # 🔴 T852 E4 — 스트림이 **안에서 스스로 다시 붙었으면** 그 사이 닫힌 봉을 메우고
            #    판정한다. 재연결은 스트림 안에 숨어 있어 이 함수가 끝나지 않는다 — 그래서 끊긴
            #    뒤의 메우기 · 따라잡기(`_loop` · T815 N1)가 소켓 끊김에는 한 번도 안 닿았고,
            #    봉 마감을 낀 채 끊겼다 붙으면 그 봉의 판정이 빠졌다. 두 층이 저마다 재연결을
            #    맡으면서 안쪽이 바깥에 필요한 신호를 삼킨 것이다.
            now_linked = getattr(self._stream, "reconnects", 0)
            if now_linked != linked:
                linked = now_linked
                try:
                    await self._after_relink()
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    self._log.error("live_runner_heal_failed", payload={"error": str(exc)[:200]})
            moved = self._feed.push(self.entry, item.candle, closed=item.closed)
            if not moved:
                continue
            if self._feed.gaps > 0 and not await self._heal_before_step():
                continue
            # ⛔ **한 걸음이 터져도 러너는 산다.** 판정 하나가 예외를 내면 예전에는
            #    루프가 통째로 끝났다 — 봉 하나 때문에 판 전체가 조용히 멈추는 것은
            #    가장 나쁜 실패다 (절대 규칙 #8).
            try:
                await self._step_this_bar()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self.failures += 1
                self.last_error = f"판정: {exc}"[:200]
                self._log.error(
                    "live_runner_step_failed",
                    payload={
                        "error": str(exc)[:200],
                        "failures": self.failures,
                        "note": "이 봉은 건너뛴다 — 다음 봉에서 계속한다",
                    },
                )
                # 🔴 **앱 로그만으로는 배포 한 번에 사라진다** (2026-09-21 실측). ETH 가 건너뛴
                #    봉 때문에 진입 하나를 잃었는데, 원인을 찾으려 했을 때 그 줄이 있던 컨테이너는
                #    이미 재생성된 뒤였다(블루그린). 건너뛴 봉은 **진입이 사라지는 사건**이라
                #    `event_logs`(append-only)에 남긴다 — `setting_cleared` 와 같은 이유다.
                await self._note_skipped(exc)

    async def _after_relink(self) -> None:
        """소켓이 다시 붙은 뒤 — 끊긴 사이 닫힌 진입축 봉이 있으면 받아서 판정한다 (T852 E4).

        Note:
            🔴 **끊긴 사이 닫힌 봉이 없으면 거래소에 묻지 않는다.** 재연결의 대부분은 봉 중간이고
            그때는 놓친 것이 없다 — 판 58 개가 재연결마다 봉을 다시 받으면 그것이 새 부하다.
            봉 경계를 넘겼을 때만 한 번 받는다(`_catch_up_entry` · 닫힌 봉을 차례로 넣으므로
            구멍이 안 생긴다). **방금 닫힌 봉**을 거래소가 아직 안 냈을 때만 잠깐 뒤 다시 묻고,
            끝내 안 오면 남긴다 — 다음 마감 봉이 올 때 구멍 메우기(`_heal_before_step`)가 그
            봉을 채운다. 닫힌 지 오래인데 봉이 없으면(장이 닫힌 시장) 한 번 묻고 끝낸다.
        """
        span = timedelta(seconds=interval_seconds(self.entry))
        if datetime.now(UTC) < self._feed.cursor + span:
            return
        if self._feed.gaps > 0:
            await self._heal()
        await self._catch_up_entry()
        just = STEP_REDO_TRIES * STEP_REDO_WAIT
        for _ in range(STEP_REDO_TRIES):
            late = (datetime.now(UTC) - (self._feed.cursor + span)).total_seconds()
            if late < 0 or late > just:
                return
            await asyncio.sleep(STEP_REDO_WAIT)
            await self._catch_up_entry()
        if datetime.now(UTC) < self._feed.cursor + span:
            return
        self._log.warning(
            "live_relink_bar_missing",
            payload={
                "cursor": self._feed.cursor.isoformat(),
                "note": "다시 붙은 뒤에도 닫힌 봉을 못 받았다 — 다음 마감 봉에서 메운다",
            },
        )

    async def _heal_before_step(self) -> bool:
        """판정 전에 봉 구멍을 메운다 — 실패하면 잠깐 뒤 다시 해 보고, 끝내 안 되면 남긴다.

        Returns:
            구멍이 메워졌으면 참. 거짓이면 이 봉은 판정하지 않는다(빈 봉의 ATR · MA 는 조용히
            틀린다).

        Note:
            🔴 T852 D7 — 예전에는 메우기(REST)가 한 번 실패하면 예외가 스트림 루프를 끊었고
            ("스트림이 죽었다"), 다시 붙은 뒤의 따라잡기는 커서가 움직였을 때만 걸어서 **그 봉은
            판정 없이 · 흔적 없이** 지나갔다. 이제 실패를 여기서 받고, 판정을 못 한 봉은 사건으로
            남긴다.
        """
        fault: Exception | None = None
        for attempt in range(STEP_REDO_TRIES + 1):
            try:
                await self._heal()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                fault = exc
            if self._feed.gaps == 0:
                return True
            if attempt < STEP_REDO_TRIES:
                await asyncio.sleep(STEP_REDO_WAIT)
        self.failures += 1
        self.last_error = f"봉 구멍을 못 메워 판정을 건너뛰었다: {fault}"[:200]
        self._log.error(
            "live_runner_heal_failed",
            payload={
                "error": str(fault)[:200],
                "gaps": self._feed.gaps,
                "note": "이 봉은 판정하지 않는다 — 빈 봉으로 지표를 내지 않는다",
            },
        )
        await self._note_skipped(RuntimeError(self.last_error))
        return False

    async def _note_skipped(self, exc: Exception) -> None:
        """건너뛴 봉을 `event_logs` 에 남긴다 — **사유가 바뀔 때만** (2026-09-21).

        Args:
            exc: 걸음을 멈춘 예외.

        Note:
            ⚠️ 같은 사유가 5분마다 되풀이되면 하루 288줄이 된다. 사유가 바뀔 때만 적어
            "무슨 일이 몇 번" 이 아니라 **"무슨 일이 있었나"** 를 남긴다 — 횟수는 화면이
            `failures` 로 센다.

            ⛔ 기록이 실패해도 러너는 계속 돈다 — 관측이 판을 멈추면 안 된다 (§1.2.1).
        """
        why = str(exc)[:200]
        if self._store is None or why == self._noted_skip:
            return
        self._noted_skip = why
        with contextlib.suppress(Exception):
            await self._store.note_event(
                "live_runner_step_skipped",
                {
                    "symbol": self.instrument.symbol,
                    "market": self.instrument.market.value,
                    "run": self._run_key,
                    "book": self._session.playbook.attribution,
                    "error": why,
                    "failures": self.failures,
                    "note": "이 봉의 진입 자리는 사라졌다",
                },
            )

    def price_drift(self) -> str:
        """**진입가 축이 판정 축보다 뒤처졌는가** (T15-3).

        Returns:
            뒤처졌으면 사람이 읽는 이유, 아니면 빈 문자열.

        Note:
            🔴 **한 계획 안에 두 시점이 섞이는 것을 막는다.** 계획(손절·사다리)은 진입
            축(15m) 가격으로 서고, 원장에 적히는 진입가는 `STEP_FRAME`(5m) 종가다. 두
            축이 벌어지면 **익절이 진입 아래**로 갈 수 있다. 실측 (2026-08-18):

            ```
            기록 진입   64441.7    ← 9시간 전 5분봉 종가 (그 축이 동결됐다)
            1차 익절    64425.2    ← 15분봉 현재가 기준으로 계산
            reach       -16.5      ← 음수. 이 사다리는 나오면 안 됐다
            ```

            4건이 그 계획으로 나가 원장에 `-4.48%` 로 적혔다. 라벨은 `반익반본` 인데
            1차 익절이 손실 가격이었으므로 **익절 라벨이 붙은 손실**이다.

            ⛔ **판정을 미룬다, 버리지 않는다.** 봉은 급전에 남아 있고 `_arrived` 도 켜져
            있으므로, 축이 따라잡으면 다음 걸음이 그 봉을 판정한다.

            ⚠️ **백테스트에서는 늘 빈 문자열이다.** 모든 축이 미리 적재돼 있어 두 축의
            마감 시각이 같다 — 그래서 이 가드는 골든 테스트를 흔들지 않는다.
        """
        price_rows = self._feed.observed(self.price_frame)
        judge_rows = self._feed.observed(self.entry)
        if not price_rows:
            return f"{self.price_frame.value} 봉이 없다 — 진입가를 정할 축이 비었다"
        if not judge_rows:
            return ""
        price_closed = price_rows[-1].ts + timedelta(seconds=interval_seconds(self.price_frame))
        judge_closed = judge_rows[-1].ts + timedelta(seconds=interval_seconds(self.entry))
        behind = (judge_closed - price_closed).total_seconds()
        # ⚠️ 한 진입 축 간격까지는 정상이다 — 두 축의 마감이 정확히 겹치지 않는다.
        if behind <= interval_seconds(self.entry):
            return ""
        return (
            f"{self.price_frame.value}(진입가 축)가 {self.entry.value}(판정 축)보다 "
            f"{int(behind)}초 뒤처졌다 — 이 상태로 판정하면 계획과 진입가가 "
            f"다른 시점에서 나온다 (2026-08-18 에 4건이 그렇게 나갔다)"
        )

    def _price_frame_lags(self) -> bool:
        """가격 축(5m) 마지막 봉의 마감이 판정 축 마지막 봉의 마감보다 이른가 (T372).

        Returns:
            이르면 True. 두 축 중 하나가 비었거나 가격 축이 곧 판정 축이면 False.

        Note:
            `price_drift` 는 판정 축 한 칸까지 봐준다(두 축 마감이 정확히 안 겹치는 것을 정상으로) —
            그 너그러움 때문에 1H 마감 걸음이 5분 낡은 가격 봉으로 판정됐다. 여기는 **판정 축 마감을
            가격 축이 덮었는가**만 묻는다(덮지 못했으면 다시 받을 이유가 있다).
        """
        if self.price_frame is self.entry:
            return False
        price_rows = self._feed.observed(self.price_frame)
        judge_rows = self._feed.observed(self.entry)
        if not price_rows or not judge_rows:
            return False
        price_closed = price_rows[-1].ts + timedelta(seconds=interval_seconds(self.price_frame))
        judge_closed = judge_rows[-1].ts + timedelta(seconds=interval_seconds(self.entry))
        return price_closed < judge_closed

    async def _catch_up_price_frame(
        self, tries: int = PRICE_CATCHUP_TRIES, wait: float = PRICE_CATCHUP_WAIT_S
    ) -> None:
        """판정 걸음에서 가격 축이 판정 축 마감을 못 덮었으면 TTL 을 무시하고 다시 받는다 (T372).

        Args:
            tries: 최대 조회 횟수.
            wait: 두 번째 조회부터 사이에 기다리는 초.

        Note:
            🔴 **왜**: `refresh` 는 TTL(간격의 1/10 = 30초) 로 막히고 `_keep_fresh` 가 1초마다
            그 TTL 을 새로 걸어, HH:00 판정 걸음에서 가격 축이 대개 HH:59:3x 에 받은 그대로였다 —
            그때 :55 봉은 진행 중이라 빠져 마지막이 :50 봉이었다. 실계좌 돌파 롱 14건 중 11건의
            원장 진입 시각이 :50 · 진입가가 그 봉 종가로 적혔다(주문은 HH:00:04 ~ 21 에 정상으로
            나갔다 · `scripts/ops/probe_entry_orders.sh` · 2026-10-04).

            ⛔ 판정은 미루지 않는다 — 다 해도 못 따라잡으면 경고만 남기고 기존 `price_drift`
            가드에 맡긴다. 미루면 다음 걸음이 판정 축 한 칸 뒤라 진입이 그만큼 늦는다.
        """
        for attempt in range(tries):
            if not self._price_frame_lags():
                return
            if attempt:
                await asyncio.sleep(wait)
            try:
                await self.refresh(self.price_frame, force=True)
            except Exception as exc:  # 조회 실패는 기존 가드(price_drift)가 다룬다
                self._log.warning("live_price_catchup_failed", payload={"error": str(exc)[:140]})
                return
        if self._price_frame_lags():
            self._log.warning(
                "live_price_frame_stale",
                payload={
                    "frame": self.price_frame.value,
                    "tries": tries,
                    "note": (
                        "가격 축이 판정 축 마감을 못 덮었다 — 진입가가 앞 봉 값일 수 있다"
                        "(price_drift 가드 그대로)"
                    ),
                },
            )

    def _stale_decision_frames(self, now: datetime | None = None) -> list[Timeframe]:
        """판정이 읽는 축 중 **지금 닫혀 있어야 할 마지막 봉이 아직 급전에 없는** 축 (2026-10-06).

        Args:
            now: 기준 시각(시험용 · 없으면 지금).

        Returns:
            다시 받아야 할 축들(짧은 축부터). 진입 축(웹소켓) · 가격 축(T372)은 뺀다.

        Note:
            🔴 **왜**: 진입 축 · 가격 축이 아닌 축은 TTL(간격의 1/10)로만 받는다 —
            일봉은 2.4시간마다라 판을 띄운 시각에 맞춰 매일 23:48 → 02:12Z 처럼 돌았고,
            일봉 마감(00:00Z) 뒤 첫 1시간에는 한 번도 안 받았다. 그래서 일봉 신호 A
            (마감 뒤 첫 1시간만 · `fresh_close_hours`)가 막 닫힌 일봉을 늘 못 봐
            **일봉 채널 다리가 한 건도 못 들어갔다**(ADA 10-06 00:00Z 신호 놓침 ·
            `scripts/ops/probe_1d_fetch_times.sh`). 1D 이평 띠(Q4 · S2Z)도 그 사이
            앞날 종가로 쟀다.
        """
        when = now or datetime.now(UTC)
        sec = int(when.timestamp())
        out: list[Timeframe] = []
        for frame in sorted(self._decision, key=interval_seconds):
            if (
                frame is self.entry
                or frame is self.price_frame
                or frame not in self._feed.timeframes
            ):
                continue
            rows = self._feed.observed(frame)
            if not rows:
                continue
            span = interval_seconds(frame)
            newest = datetime.fromtimestamp(sec - sec % span - span, UTC)
            if rows[-1].ts < newest:
                out.append(frame)
        return out

    async def _catch_up_decision_frames(
        self, tries: int = PRICE_CATCHUP_TRIES, wait: float = PRICE_CATCHUP_WAIT_S
    ) -> None:
        """판정 걸음에서 판정 축(일봉 · 4H …)이 막 닫힌 봉을 못 받았으면 TTL 을 무시하고 받는다.

        Args:
            tries: 최대 조회 횟수.
            wait: 두 번째 조회부터 사이에 기다리는 초.

        Note:
            `_catch_up_price_frame`(T372)을 판정 축 전부로 넓힌 것(`_stale_decision_frames` 의 왜).
            ⛔ 판정은 미루지 않는다 — 못 따라잡으면 경고만 남긴다.
        """
        for attempt in range(tries):
            stale = self._stale_decision_frames()
            if not stale:
                return
            if attempt:
                await asyncio.sleep(wait)
            for frame in stale:
                try:
                    await self.refresh(frame, force=True)
                except Exception as exc:  # 조회 실패는 다음 걸음 TTL 갱신이 다시 본다
                    self._log.warning(
                        "live_decision_catchup_failed",
                        payload={"frame": frame.value, "error": str(exc)[:140]},
                    )
                    return
        left = self._stale_decision_frames()
        if left:
            self._log.warning(
                "live_decision_frame_stale",
                payload={
                    "frames": [frame.value for frame in left],
                    "tries": tries,
                    "note": "판정 축이 막 닫힌 봉을 못 받았다 — 이 걸음은 앞 봉으로 판정한다",
                },
            )

    async def _one_step(
        self,
        *,
        early: bool = False,
        sub_at: datetime | None = None,
        early_minute: bool | None = None,
    ) -> bool:
        """봉 하나를 판정하고 주문까지 낸다 — **한 번에 하나만 돈다**.

        Args:
            early: 봉 사이 걸음(`Session.step_early` 길 — 조기 진입 분 · 짧은 축 봉 마감)인가.
                기본은 닫힌 봉 판정.
            sub_at: 봉 사이 걸음이 볼 짧은 축 봉의 마감 시각(T973 · `early` 일 때만 뜻이 있다).
            early_minute: 봉 사이 걸음이 **선언한 조기 분**(`early_entry.minute`)의 것인가 — 봉 사이
                시계(`_keep_early_clock`)가 넘긴다. None 이면 `early` 와 같다(조기 분만 깨우던 옛
                부름). 같은 봉 차례 줄(`_rank_turn`)만 읽는다 — 세션에 넘기는 깃발은 그대로다.

        Returns:
            걸음이 **돌았으면** 참. 다른 걸음 · 감시가 자물쇠를 쥐고 있어 건너뛰었거나, 가격 축이
            뒤처져 판정을 미뤘으면 거짓 — 부르는 쪽이 잠깐 뒤 다시 건다(`_step_this_bar`).

        Note:
            🔴 **겹쳐 들면 같은 사다리가 두 번 나간다** (사용자 신고 2026-08-21).

            이 함수는 두 곳에서 불린다 — `_chase_trigger`(1초마다)와 `_loop`(봉마다).
            그것은 의도된 설계다 (원칙 P3: 판정 경로는 하나). 그런데 안에서 네트워크를
            여러 번 기다리므로, 한쪽이 도는 중에 다른 쪽이 **그대로 들어왔다.**

            우편함이 그 겹침을 못 막는다 — `to_place()` 는 대기 목록을 **읽기만** 하고
            지우는 것은 `sent()` 다. 둘이 같은 목록을 읽고 둘 다 보낸다:

            ```
            02:15:05.763  숏 -599  en-1
            02:15:05.764  숏 -599  en-1   ← 1ms 뒤 같은 다리
            02:15:06.210  숏 -599  en-0
            02:15:06.210  숏 -599  en-0   ← 0.1ms 뒤 같은 다리
                          합계 -2396      (계획은 -1198)
            ```

            **예산의 두 배가 나갔고, 청산은 원장이 아는 절반만 닫아 나머지가 유령이
            됐다.** 실측: 진입 다리 114개 중 **10개**가 그렇게 겹쳤다.

            ⚠️ 어젯밤 `REDUCE_ONLY_FAIL`(`pending order == 포지션 전량`)도 같은 뿌리다 —
            익절도 두 번 걸렸다.

            ⭐ **기다리지 않고 건너뛴다.** 줄을 세우면 밀린 걸음이 뒤늦게 옛 값으로
            판정한다 — 방아쇠는 1초 뒤에 어차피 다시 온다.

            🔴 T1170(2026-12-04 실서버) — 봉 사이 걸음은 전부 `early=True` 로 불린다(세션의
            `step_early` 길). 그 값을 같은 봉 차례 줄에 그대로 넘겨, 짧은 축만의 걸음(:15)이 열쇠
            `<봉 시작>|early` 로 조기 줄을 미리 세웠다 — 안 올 판을 `wait_s` 다 기다린 뒤 걸었고
            (그 걸음의 짧은 축 다리 진입이 그만큼 늦음), :30 진짜 조기 걸음의 판들은 이미 선 줄에
            "늦게 온 판" 으로 붙어 **도착 차례**로 걸었다. 줄에는 조기 분인지(`early_minute`)를
            넘긴다.
        """
        # ⛔ **`locked()` 와 `acquire()` 사이에 await 가 없다** — 그래서 이 검사는
        #    asyncio 에서 안전하다. 사이에 다른 코드를 넣으면 그 순간 다시 깨진다.
        if self._stepping.locked():
            self.overlaps += 1
            return False
        async with self._stepping:
            before = _closed_count(self)
            self._step_deferred = False
            # 🔴 T852 S8 — "조기 걸음" 깃발은 **자물쇠를 쥔 동안만** 켠다. 예전에는 조기 시계가
            #    자물쇠 밖에서 켜고 걸음을 불렀다 — 겹쳐서 다시 거는 동안(몇 초) 깃발이 켜진 채라,
            #    그 사이 다른 길(끊긴 뒤 따라잡기)이 걸으면 닫힌 봉 판정 대신 조기 판정이 불려
            #    그 봉의 청산 · 진입 판정이 빠질 수 있었다.
            self._early_step = early
            self._sub_at = sub_at if early else None
            # ⭐ T1162 ⑥ — 같은 신호 봉 진입 차례(`same_bar_rank`)를 선언한 판은 그 봉의 다른 판과
            #    줄을 서서 수익 작은 종목부터 걷는다. 차례는 주문까지 보낸 뒤(`place`) 넘긴다.
            #    🔴 T1170 — 조기 줄에는 **선언한 조기 분의 걸음만** 선다. 짧은 축만의 봉 사이
            #    걸음은 줄에 안 서고 자격만 적는다(`_rank_turn` 의 `early=False · sub_at`).
            #    🔴 T1199 — 여기서는 "온다" 고 **알리기만** 하고, 줄에는 준비(봉 받기 · 값 주입)를
            #    마친 뒤 판정 바로 앞에서 선다(걸음 본체의 `_join_rank_turn`). 준비를 쥔 채 줄
            #    앞에 서면 첫 판의 준비(4H 마감에 16 ~ 24 초)가 `wait_s` 를 넘겨 줄이 도착 차례로
            #    무너졌다.
            rank_early = early and early_minute is not False
            self._rank_release = None
            if early and not rank_early and sub_at is None:
                # 조기 분도 아니고 볼 짧은 축 봉도 없는 봉 사이 걸음(시계가 건너뛰는 꼴) — 신호 봉
                # 마감 걸음이 아니니 마감 줄에 세우지 않는다.
                self._rank_plan = None
            else:
                self._rank_plan = self._rank_announce(early=rank_early, sub_at=sub_at)
            try:
                await self._walk_once()
            finally:
                self._drop_rank_plan()
                self._end_rank_turn()
                self._early_step = False
                self._sub_at = None
                # 걸음이 뒤쪽(대조·감사·저장)에서 터져도 앞쪽에서 닫은 기록은 닫힌 것이다 —
                # 훅은 finally 에서 본다 (배포 전 검토 2026-09-22).
                _notice_closes(self, before)
        return not self._step_deferred

    _rank_release: Callable[[], None] | None = None
    """T1162 ⑥ — 이번 걸음이 선 줄의 차례 넘김(없으면 None)."""
    _rank_plan: _RankPlan | None = None
    """T1199 — 이번 걸음이 "온다" 고 알린 줄(판정 바로 앞에서 서면 비운다 · 없으면 None)."""
    _rank_refs: dict[datetime, Decimal | None] | None = None
    """T1162 ⑥ — 앞 N 봉 봉 종가 기억(판마다 · 처음 쓸 때 만든다)."""

    async def _join_rank_turn(self, laps: _Laps | None = None) -> None:
        """알려 둔 줄에 **판정 바로 앞에서** 선다 — 걸음 본체가 준비를 마친 자리에서 부른다 (T1199).

        Args:
            laps: 걸음 구간 시간 — 줄 기다림을 `rank_wait` 로 적고, 차례를 쥔 시간은 그 뒤부터 잰다.

        Note:
            🔴 2026-12-05 09:00 KST 실서버: 첫 차례 판(DOGE)이 줄을 쥔 채 봉 받기(11.5 초) · 기준
            국면(6.2 초) 등 준비에 24 초를 써 나머지 다섯 판이 `wait_s`(8 초) 뒤 한꺼번에 도착
            차례로 걸었다(1.56.0 뒤 4H 마감 걸음 여섯 번 모두). 준비는 펀드 문(자리 · 명목 ·
            증거금)을 안 건드린다 — 차례가 정하는 것은 판정(`step`) · 주문(`place`) 뿐이라 그 둘만
            쥔다. 줄 서기가 끝나기 전에 걸음이 취소되면 알림은 `_drop_rank_plan` 이 거둔다.
        """
        plan = self._rank_plan
        if plan is None:
            return
        self._rank_release = await LiveRunner._rank_take(self, plan)
        self._rank_plan = None
        if laps is not None:
            laps.mark("rank_wait", hold=True)

    def _drop_rank_plan(self) -> None:
        """알려 놓고 줄에 못 선 걸음(판정 미룸 · 예외)의 알림을 거둔다 (T1199).

        Note:
            거두지 않으면 줄이 오지 않을 이 판을 `rank_turn.ANNOUNCED_WAIT_S` 까지 기다린다.
        """
        plan, self._rank_plan = self._rank_plan, None
        if plan is None:
            return
        with contextlib.suppress(Exception):  # 줄은 차례만 정한다 — 실패가 걸음을 막지 않는다
            rank_turn.withdraw(plan.account, plan.key, plan.symbol)

    def _end_rank_turn(self, laps: _Laps | None = None) -> None:
        """줄 차례를 넘긴다 — 여러 번 불러도 한 번만 일한다.

        Args:
            laps: 걸음 구간 시간(진입 주문까지 보낸 자리에서 넘길 때만 준다) — 차례를 쥔 동안
                어디서 시간을 썼는지 `live_rank_turn_held` 로 남긴다(T1170 · 재기만 한다).
        """
        release, self._rank_release = self._rank_release, None
        if release is None:
            return
        release()
        if laps is not None:
            # 재는 기록이 걸음 뒤쪽(손절 확인 · 대조 · 저장)을 막지 않게 삼킨다(#8-1).
            with contextlib.suppress(Exception):
                self._log.info("live_rank_turn_held", payload=laps.payload())

    async def _rank_turn(
        self, *, early: bool, sub_at: datetime | None
    ) -> Callable[[], None] | None:
        """같은 신호 봉 진입 차례에 줄을 선다 (T1162 ⑥ · 선언 `same_bar_rank`).

        Args:
            early: **선언한 조기 분**의 걸음인가 — 봉 사이 걸음이라는 뜻이 아니다(`_one_step` 이
                `early_minute` 로 가려 넘긴다 · T1170).
            sub_at: 봉 사이 짧은 축 걸음이면 그 시각. 짧은 축만의 걸음(:15 · :45)은 줄에 안 서고,
                조기 분과 겹친 걸음(:30)은 조기 줄에 선다 — `step_early(sub_at)` 이 그 걸음에서
                조기 진입도 본다.

        Returns:
            차례 넘김 함수. 선언이 없거나 · 자격이 없거나 · 신호 봉 마감 · 조기 걸음이 아니면 None.

        Note:
            🔴 T1165 — 예전에는 `sub_at` 이 있으면 조기 걸음이어도 줄에 안 섰다. 15 분 다리를
            실은 판(BTC · ETH)은 :30 에 조기 + 짧은 축 걸음을 한 번에 걸어,
            자격(`set_member`)은 적고 줄에는 안 와 같은 :30 줄의 다른 판이 늘 `wait_s` 를 다
            기다렸고(`waited_out`), 그 두 판의 조기 진입은 차례 없이 먼저 걸었다(재현 · 연구는
            그 둘도 조기 줄에 세운다).

            점수 = 신호 봉 값 ÷ 앞 `lookback_bars` 봉의 봉 종가 - 1(결정 층 `lookback_return`) ·
            마감 걸음은 방금 닫힌 신호 봉 종가 · 조기 걸음은 그 봉의 지금 값(웹소켓 진행 봉). 앞 봉
            종가는 급전 창(800 봉) 밖이라 REST 로 그 봉 하나를 받아 둔다(판마다 신호 봉당 한 번 ·
            3 초 안 · 못 받으면 점수 없음 = 맨 뒤 · 연구의 "점수 없는 줄"). 어떤 실패도 걸음을
            막지 않는다(줄 없이 걷는다).

            T1199 — 알리기(`_rank_announce`)와 줄 서기(`_rank_take`)를 한 번에 한다. 실계좌 걸음은
            둘 사이에 준비를 끼운다(`_one_step` → 걸음 본체의 `_join_rank_turn`).
        """
        plan = LiveRunner._rank_announce(self, early=early, sub_at=sub_at)
        if plan is None:
            return None
        return await LiveRunner._rank_take(self, plan)

    def _rank_announce(self, *, early: bool, sub_at: datetime | None) -> _RankPlan | None:
        """자격을 적고, 이 걸음이 줄에 설 걸음이면 그 봉의 줄에 "온다" 고 알린다 (T1199).

        Args:
            early: 선언한 조기 분의 걸음인가(`_rank_turn` 과 같다).
            sub_at: 봉 사이 짧은 축 걸음이면 그 시각(`_rank_turn` 과 같다).

        Returns:
            설 줄. 선언이 없거나 · 자격이 없거나 · 신호 봉 마감 · 조기 걸음이 아니면 None.

        Note:
            봉 열쇠는 여기서 한 번 정해 줄 서기까지 그대로 쓴다 — 준비가 길어도 같은 봉의 줄에 선다.
        """
        try:
            book = next((b for b in self._session.playbooks if b.same_bar_rank is not None), None)
            rule = None if book is None else book.same_bar_rank
            if book is None or rule is None:
                return None
            account = self.instrument.market.value
            legs = self._session.entry_legs
            eligible = bool(self._session.auto) and (legs is None or book.playbook_id in legs)
            rank_turn.set_member(account, self.instrument.symbol, eligible)
            if not eligible or (sub_at is not None and not early) or self.entry != rule.timeframe:
                return None
            secs = interval_seconds(rule.timeframe)
            now = datetime.now(UTC)
            top = datetime.fromtimestamp(int(now.timestamp()) // secs * secs, tz=UTC)
            start = top if early else top - timedelta(seconds=secs)
            key = f"{start.isoformat()}|{'early' if early else 'close'}"
            plan = _RankPlan(account, key, self.instrument.symbol, rule, early, start)
            rank_turn.announce(account, key, plan.symbol)
            return plan
        except Exception as exc:  # 줄은 차례만 정한다 — 실패가 걸음을 막지 않는다
            self._log.warning(
                "live_rank_turn_failed", payload={"error": f"{type(exc).__name__}: {exc}"[:200]}
            )
            return None

    async def _rank_take(self, plan: _RankPlan) -> Callable[[], None] | None:
        """알린 줄에 점수를 들고 서서 차례를 기다린다 (T1199 · 점수 · 기록은 예전 그대로).

        Args:
            plan: `_rank_announce` 가 낸 줄.

        Returns:
            차례 넘김 함수. 실패하면 None(줄 없이 걷는다 · 알림은 거둔다).
        """
        rule, start = plan.rule, plan.start
        try:
            secs = interval_seconds(rule.timeframe)
            if plan.early:
                forming = self._feed.pending(rule.timeframe)
                value = None if forming is None or forming.ts != start else forming.close
            else:
                rows = self._feed.judged(rule.timeframe)
                value = rows[-1].close if rows and rows[-1].ts == start else None
            ref = await self._rank_ref(start - timedelta(seconds=secs * rule.lookback_bars))
            score = lookback_return(value, ref)
            release = await rank_turn.take_turn(
                plan.account, plan.key, plan.symbol, score, wait_s=float(rule.wait_s)
            )
            self._log.info(
                "live_rank_turn",
                payload={
                    "key": plan.key,
                    "score": None if score is None else str(score),
                    "expected": rank_turn.expected(plan.account),
                },
            )
            return release
        except Exception as exc:  # 줄은 차례만 정한다 — 실패가 걸음을 막지 않는다
            with contextlib.suppress(Exception):
                rank_turn.withdraw(plan.account, plan.key, plan.symbol)
            self._log.warning(
                "live_rank_turn_failed", payload={"error": f"{type(exc).__name__}: {exc}"[:200]}
            )
            return None

    async def _rank_ref(self, at: datetime) -> Decimal | None:
        """앞 N 봉 봉 종가(시작 = `at`) — 판마다 기억 · REST 한 번(3 초)."""
        cache = self._rank_refs
        if cache is None:
            cache = {}
            self._rank_refs = cache
        if at in cache:
            return cache[at]
        frame = Timeframe.H1
        for book in self._session.playbooks:
            if book.same_bar_rank is not None:
                frame = book.same_bar_rank.timeframe
        span = timedelta(seconds=interval_seconds(frame))
        try:
            rows = await asyncio.wait_for(
                self._quotes.get_candles(self.instrument, frame, at, at + span), 3.0
            )
        except Exception as exc:
            # 예외 형 이름을 같이 남긴다 — 시한 초과(`TimeoutError`)는 글이 비어 원인이 안 보였다
            # (T1170 · 2026-12-04 실서버 `error=''`).
            self._log.warning(
                "live_rank_ref_unread",
                payload={"at": at.isoformat(), "error": f"{type(exc).__name__}: {exc}"[:120]},
            )
            return None  # 기억하지 않는다 — 다음 신호 봉에 다시 묻는다
        got = next((c.close for c in rows if c.ts == at), None)
        cache[at] = got
        while len(cache) > 64:
            cache.pop(next(iter(cache)))
        return got

    async def _step_this_bar(self) -> None:
        """이 봉을 판정한다 — 겹쳐 건너뛰었거나 미뤘으면 **잠깐 뒤 다시** (T852 D7).

        Note:
            🔴 `_one_step` 은 자물쇠가 잡혀 있으면 기다리지 않고 돌아간다("방아쇠는 1 초 뒤에 다시
            온다"). 그런데 방아쇠 축이 없는 판(봉 마감 판정형)은 다시 부르는 사람이 없어, 그 순간
            봉 사이 감시가 청산 · 불타기로 자물쇠를 쥐고 있었으면 **그 봉의 진입 · 청산 판정이
            다음 봉까지 통째로 밀렸다**(1 ~ 4 시간 · 흔적은 `overlaps` 숫자뿐). 가격 축이 뒤처져
            판정을 미룬 경우도 같다 — "축이 따라잡으면 다시 본다" 고 적혀 있었지만 부르는 사람이
            없었다.

            다시 걸어도 주문은 겹치지 않는다 — 세션이 그 봉을 이미 소비했으면 `shot is None` 으로
            바로 돌아간다. 몇 번 해도 안 되면 그 사실을 남긴다(봉을 잃은 것은 사건이다).
        """
        for attempt in range(STEP_REDO_TRIES + 1):
            if await self._one_step():
                return
            if attempt < STEP_REDO_TRIES:
                await asyncio.sleep(STEP_REDO_WAIT)
        self.failures += 1
        self.last_error = "이 봉을 판정하지 못했다 — 걸음이 겹치거나 가격 축이 뒤처진 채였다"
        self._log.error(
            "live_step_not_taken",
            payload={
                "tries": STEP_REDO_TRIES + 1,
                "overlaps": self.overlaps,
                "note": "이 봉의 진입 · 청산 판정이 없다 — 다음 봉에서 계속한다",
            },
        )
        await self._note_skipped(RuntimeError(self.last_error))

    async def _absorb_between_bars(self) -> None:
        """봉 사이에 **대기 지정가의 체결을 원장에 옮긴다** — 30초 점검에서 부른다.

        Note:
            🔴 2026-09-06 실계좌 사고(`docs/incidents/2026-09-06_limit_fill_between_bars.md`):
            NEAR 지정가가 12:04 에 채워졌는데 판정 축이 4h 라 체결 확인(`_pump_fills`)·
            원장 기록(`Session._collect`)이 16:00 까지 안 돌았다. 그 4시간 동안 **조건부
            손절이 없었고** 대조·감사는 고아 경보를 냈다.

            ⚠️ **판정이 아니라 사실 확인이다** (절대 규칙 #5). 우편함을 채우고
            (`_pump_fills`), 전량 체결이면 세션이 원장에 적고(`absorb_fills`), 그 즉시
            손절을 건다(`_guard_stop`). 계획을 접을지는 여전히 봉 마감이 정한다.

            ⛔ 걸음과 **같은 자물쇠**(`_stepping`) 안에서 돈다 — 걸음 도중에 우편함을
            건드리면 같은 체결을 두 번 세거나 `_collect` 와 경합한다. 걸음이 돌고 있으면
            건너뛴다 (30초 뒤에 다시 온다).
        """
        box = self._mailbox
        if box is None or self._session.waiting_trade is None:
            return
        # ⛔ **`resting()` 으로 문을 잠그지 않는다** (1.0.2 · 2026-09-06 실측). 블루그린 복원의
        #    "체결로" 경로(`restore_pending`)는 표를 우편함에 **이미 넣어 둔다** — 그 순간
        #    resting 은 비어 있고 체결은 우편함 안에 있다. resting 을 조건으로 걸면 바로 그
        #    체결을 영원히 못 옮긴다 (배포 뒤 3분 동안 NEAR 손절이 안 걸렸다).
        #    `_pump_fills` 는 스스로 resting 이 없으면 돌아가므로 여기서 거를 이유가 없다.
        # ⛔ `locked()` 와 `acquire()` 사이에 await 가 없다 (`_one_step` 과 같은 이유).
        if self._stepping.locked():
            return
        async with self._stepping:
            await self._pump_fills()
            # ⭐ 진입 시각은 **흡수한 지금**이다 — 마지막 마감 봉은 재시작 직후 몇 시간 전 것일
            #    수 있다 (1.0.2 실측: 12:04 체결이 11:55 로 적혔다). 결정론 코어는 시계를
            #    못 보므로 러너가 준다.
            if not self._session.absorb_fills(datetime.now(UTC)):
                await self._persist_pending()
                return
            opened = self._first_held()
            self._log.info(
                "live_fill_absorbed",
                payload={
                    "symbol": self.instrument.symbol,
                    "trade_id": opened.trade_id if opened else None,
                    "entry": str(opened.entry) if opened else None,
                    "note": "봉 사이에 지정가가 전량 채워졌다 — 원장에 적고 손절을 건다",
                },
            )
            await self._persist_pending()
            await self._guard_stop()
            await self._persist()

    async def _sync_funding(self) -> None:
        """거래소가 뗀 펀딩 정산을 열린 매매에 붙인다 (T226 · 사용자 2026-09-07).

        Note:
            자금 원장(`account_book`)의 `fund`/`FUNDING_FEE` 행 중 이 종목 · 열린 매매 구간 ·
            아직 안 붙인 것만. 명목(`position_snapshot.value`)으로 나눠 비율도 적는다 —
            `gain_pct` 가 `cost_pct` 처럼 뺀다.
            ⛔ 세션의 모형 정산(`model_funding`)은 라이브에서 꺼져 있다 — 켜 두면 두 번 낸다.
            조회 실패는 경고만 — 펀딩 표기는 리스크 감소 행동이 아니다 (§1.2.1).
        """
        if self._shared:
            await self._sync_funding_shares()
            return
        held = self._session.position
        book = getattr(self._orders, "account_book", None)
        if held is None or book is None:
            return
        now = time.monotonic()
        if now - self._last_funding_at < FUNDING_SYNC_INTERVAL:
            return
        self._last_funding_at = now
        try:
            rows = cast("list[dict[str, str]]", await book(limit=100))
        except Exception as exc:
            self._log.warning("live_funding_unreadable", payload={"error": str(exc)[:140]})
            return
        # 열쇠는 매매와 함께 저장된다 (0114) — 재시작 뒤 첫 동기화는 저장된 열쇠로 시작한다.
        #   메모리 집합만 믿던 때는 블루그린 승격마다 열린 구간의 정산이 전부 다시 붙었다
        #   (2026-09-08 실측: 원장이 거래소 합의 2.7배).
        legacy = False
        if not self._funding_rows_seen:
            if held.funding_keys:
                self._funding_rows_seen = set(held.funding_keys)
            elif held.funding_paid != 0:
                # 열쇠 없이 누적만 있는 옛 매매 — 부푼 값을 버리고 거래소 합으로 다시 맞춘다.
                legacy = True
        fresh, self._funding_rows_seen = attribute_funding(
            rows,
            symbol=self.instrument.symbol,
            opened_at=held.opened_at or held.placed_at,
            closed_at=None,
            seen=self._funding_rows_seen,
        )
        if not fresh:
            return
        paid = sum((-row.change for row in fresh), Decimal(0))
        notional = Decimal(0)
        if isinstance(self._orders, PositionAware):
            try:
                snap = await self._orders.position_snapshot(self.instrument)
                notional = abs(Decimal(str(snap.get("value") or "0")))
                if notional == 0:
                    size = abs(Decimal(str(snap.get("size") or "0")))
                    price = Decimal(str(snap.get("mark_price") or snap.get("entry_price") or "0"))
                    notional = size * price
            except Exception:
                notional = Decimal(0)
        pct = paid / notional if notional > 0 else Decimal(0)
        before = held.funding_paid
        self._session.apply_funding(
            paid=paid, pct=pct, keys=tuple(row.key for row in fresh), reset=legacy
        )
        self._log.info(
            "live_funding_synced",
            payload={
                "symbol": self.instrument.symbol,
                "trade_id": held.trade_id,
                "settlements": len(fresh),
                "paid": str(paid),
                "pct": str(pct),
                "reset_from": str(before) if legacy else None,
                "note": "거래소 펀딩 정산을 열린 매매에 붙였다 — 원장 손익이 이만큼 준다",
            },
        )
        await self._persist()

    async def _sync_funding_shares(self) -> None:
        """몫 모드(T320 P5)의 `_sync_funding` — 정산 한 줄을 **그때 든 몫들에 계약 비로** 나눈다.

        Note:
            펀딩은 포지션 명목에 비례하고 몫들은 한 포지션(같은 표시가)을 나눠 쓰므로, 정산 시각에
            열려 있던 몫의 계약 수 비가 곧 명목 비다. 비율(`pct` = 정산액 ÷ 명목)은 몫마다 같다.

            ⭐ 정산 뒤에 닫힌 몫도 제 몫을 받는다(원장 기록에 직접) — 남은 몫에 몰아 주면 그 몫
            손익이 틀린다. 창은 **지금 열린 몫 중 가장 먼저 연 시각** 뒤다(그 앞은 예전 길과 같이
            안 본다). 불타기 계약은 불타기 뒤 정산부터 센다.

            ⛔ 그 시각에 든 몫이 없거나 계약 수를 모르면 안 붙인다(로그) — 추정하지 않는다.
        """
        records = self._session.ledger.records
        shares = [item for item in records if item.outcome is Outcome.OPEN]
        book = getattr(self._orders, "account_book", None)
        if not shares or book is None:
            return
        now = time.monotonic()
        if now - self._last_funding_at < FUNDING_SYNC_INTERVAL:
            return
        self._last_funding_at = now
        try:
            rows = cast("list[dict[str, str]]", await book(limit=100))
        except Exception as exc:
            self._log.warning("live_funding_unreadable", payload={"error": str(exc)[:140]})
            return
        if not self._funding_rows_seen:
            self._funding_rows_seen = {key for item in records for key in item.funding_keys}
        start = min(item.opened_at or item.placed_at for item in shares)
        fresh, self._funding_rows_seen = attribute_funding(
            rows,
            symbol=self.instrument.symbol,
            opened_at=start,
            closed_at=None,
            seen=self._funding_rows_seen,
        )
        if not fresh:
            return
        notional = Decimal(0)
        if isinstance(self._orders, PositionAware):
            try:
                snap = await self._orders.position_snapshot(self.instrument)
                notional = abs(Decimal(str(snap.get("value") or "0")))
                if notional == 0:
                    size = abs(Decimal(str(snap.get("size") or "0")))
                    price = Decimal(str(snap.get("mark_price") or snap.get("entry_price") or "0"))
                    notional = size * price
            except Exception:
                notional = Decimal(0)
        for row in fresh:
            weights = {
                item.trade_id: funding_weight(item, row.at)
                for item in records
                if item.opened_at is not None
                and item.opened_at < row.at
                and (item.closed_at is None or row.at <= item.closed_at)
            }
            total = sum(weights.values())
            if total <= 0:
                self._log.warning(
                    "live_share_funding_unowned",
                    payload={
                        "key": row.key,
                        "change": str(row.change),
                        "note": "그때 든 몫이 없다",
                    },
                )
                continue
            paid = -row.change
            pct = paid / notional if notional > 0 else Decimal(0)
            for trade_id, weight in weights.items():
                if weight <= 0:
                    continue
                part = paid * weight / total
                self._charge_share_funding(trade_id, part, pct, row.key)
            self._log.info(
                "live_funding_synced",
                payload={
                    "symbol": self.instrument.symbol,
                    "key": row.key,
                    "paid": str(paid),
                    "shares": {tid: w for tid, w in weights.items() if w > 0},
                    "note": "몫 모드 — 정산을 그때 든 몫들에 계약 비로 나눴다",
                },
            )
        await self._persist()

    def _charge_share_funding(self, trade_id: str, part: Decimal, pct: Decimal, key: str) -> None:
        """펀딩 한 조각을 몫 하나에 붙인다 — 열린 몫은 세션으로, 닫힌 몫은 원장 기록에 바로.

        Args:
            trade_id: 몫 매매 id.
            part: 이 몫이 낸 USDT(양수 = 냈다).
            pct: 명목 대비 비율(몫마다 같다).
            key: 정산 열쇠 — 재시작 뒤 같은 정산을 거른다.
        """
        record = next(
            (item for item in self._session.ledger.records if item.trade_id == trade_id), None
        )
        if record is None:
            return
        if record.outcome is Outcome.OPEN:
            self._session.apply_funding(paid=part, pct=pct, keys=(key,), leg=record.playbook)
            return
        self._session.ledger.replace(
            dc_replace(
                record,
                funding_paid=record.funding_paid + part,
                funding_pct=record.funding_pct + pct,
                funding_keys=tuple(dict.fromkeys((*record.funding_keys, key))),
            )
        )

    async def _walk_once(self) -> None:
        """걸음 한 번의 본체 — **`_one_step` 만 부른다** (겹침 방어가 거기 있다)."""
        # T852 — 앞단의 뒷정리(막힌 청산 다시 닫기 · 이어받기 다시 묻기)가 던져도 **이 봉의
        # 판정은 한다**. 예전에는 그 예외 하나가 봉 판정을 통째로 건너뛰게 했다.
        head: list[Exception] = []
        # T1170 — 구간별 걸린 시간(재기만 한다 · 줄 차례를 쥔 걸음이면 넘길 때 남긴다).
        laps = _Laps()
        await self._stage("retry_share_exits", self._retry_share_exits(), head)
        await self._stage("retry_adopt", self._retry_adopt(), head)
        laps.mark("housekeeping")
        # 🔴 **체결 판정용 봉을 먼저 채운다.** `Session._tick()` 은 `STEP_FRAME`(5m) 의
        #    마지막 봉으로 **진입가와 체결·청산**을 정하는데, 라이브에서 그 축은 웹소켓이
        #    구독하지 않아 **시드 이후 한 번도 갱신되지 않았다.**
        #
        #    죽은 봉 하나로 4시간 동안 판정한 결과 (2026-08-18 실측 · 4건 전부):
        #
        #      진입가  64441.7   네 건 **전부 동일** (죽은 봉의 종가)
        #      시각    23:40     네 건 **전부 동일** · 진입과 청산이 같은 순간
        #      1차익절 64425.2   진입보다 **아래** — 롱인데 손실 방향
        #      planned_rr = null · 네 건 모두 손실 · 합계 -4.48%
        #
        #    계획(15m)은 살아 있는 값으로 서고 진입가는 죽은 5m 종가로 적히니, 한 계획
        #    안에서 **두 시점이 섞였다.** 익절이 진입 아래로 간 것이 그 결과다.
        #
        # ⛔ 화면이 보는 축과 **다르다.** 이 축은 판정에 필요하므로 사람이 보든 말든 매
        #   걸음 채운다 — `refresh()` 의 TTL(간격의 절반)이 과한 조회를 막는다.
        # 🔴 **돈이 없으면 새 진입을 안 한다** (T14-2 · 사용자 요구: *"포지션 금액이
        #    다 떨어지면 매매가 멈춘다"*). 밖에서 넣었다고 가정하지 않는다.
        #
        # ⚠️ **판을 죽이지는 않는다.** 보유 중인 포지션은 손절·반익이 계속 관리해야
        #    하고, 그것이 끝나면 증거금이 돌아와 다시 돌 수 있다 (§1.2.1 — 리스크를
        #    줄이는 행동은 막지 않는다).
        if self._session.ledger.halted_at and self._session.auto:
            self._session.auto = False
            self._log.error(
                "live_margin_exhausted",
                payload={
                    "halted_at": self._session.ledger.halted_at,
                    "note": "새 진입을 멈춘다 — 보유 포지션 관리는 계속한다",
                },
            )
        # 🔴 **T22 브레이커** — 고점 대비 낙폭이 문턱에 닿으면 **새 진입만** 멈춘다.
        #    손절·반익·스탑 상향은 계속한다 (§1.2.1 — 리스크를 줄이는 행동은 막지
        #    않는다). ⛔ 자동 재개 없음 — 사람이 보고 `auto` 를 다시 켠다.
        book = self._session.ledger
        if book.tripped_at and self._session.auto:
            self._session.auto = False
            self._log.error(
                "live_breaker_tripped",
                payload={
                    "tripped_at": book.tripped_at,
                    "drawdown_pct": str(book.drawdown_pct),
                    "stop_pct": str(book.drawdown_stop_pct),
                    "note": "낙폭 브레이커 — 새 진입을 멈춘다. 보유 포지션 관리는 계속한다",
                },
            )
        # T852 — 가격 축 조회가 던져도 아래 `price_drift()` 가 "뒤처졌나" 로 가른다(뒤처졌으면
        # 판정을 미루고, 이미 받아 둔 봉이 충분하면 그대로 판정한다).
        await self._stage("refresh_price", self.refresh(self.price_frame), head)
        laps.mark("refresh_price")
        # 🔴 T372 — 판정 축이 막 닫혔는데 가격 축 마지막 봉이 그보다 이르면(대개 5분 낡은 :50 봉)
        #    TTL 을 무시하고 잠깐 다시 받는다. 안 그러면 진입가 · 진입 시각이 그 낡은 봉으로 적힌다.
        await self._catch_up_price_frame()
        laps.mark("catch_up_price")
        # 🔴 2026-10-06 — 판정이 읽는 다른 축(일봉 · 4H)도 막 닫힌 봉을 받아 둔다
        #    (일봉 신호 A 가 늘 막혔다 · `_stale_decision_frames`).
        await self._catch_up_decision_frames()
        laps.mark("catch_up_decision")
        # 🔴 **채웠는데도 뒤처져 있으면 판정하지 않는다** (T15-3). 위 `refresh` 가 조용히
        #    실패했을 수 있고, 그 상태로 판정하면 계획과 진입가가 다른 시점에서 나온다.
        #
        # ⛔ 봉은 버리지 않는다 — 급전에 남아 있으므로 축이 따라잡으면 다음 걸음이 본다.
        drift = self.price_drift()
        if drift:
            self.failures += 1
            self.last_error = f"진입가 축 지연으로 판정을 미뤘다: {drift}"[:200]
            self._log.error(
                "live_price_frame_behind",
                payload={
                    "detail": drift,
                    "note": "판정을 미뤘다 — 봉은 남아 있고 축이 따라잡으면 다시 본다",
                },
            )
            self._step_deferred = True  # T852 D7 — 부르는 쪽이 잠깐 뒤 다시 건다
            return
        # 🔴 **판정 전에 우편함을 채운다** (T19 ⑤). 세션은 동기라 네트워크를 못
        #    기다린다 — 여기서 거래소에 묻고 넣어 둬야 그 걸음이 채워진 것을 본다.
        await self._pump_fills()
        laps.mark("pump_fills")
        # 🔴 펀딩 요율 주입 (0.8.1) — 세션은 네트워크를 모르므로 여기서 넣는다.
        #    실패는 None = 게이트 잠듦 (보수 방향이며 로그는 남긴다).
        try:
            self._session.recent_funding = await self._quotes.funding_rate(self.instrument)
            # 🔴 교정 원장 (T185 ⑤) — **정산 시점 오차**를 재려면 우리가 언제 무엇을
            #    봤는지가 남아야 한다. 백테스트는 8시간 경계에 정확히 문다고 가정하는데
            #    거래소가 실제로 언제 무는지는 안 재봤다.
            #
            #    ⚠️ 여기 남는 것은 **요율**이지 정산액이 아니다. 정산액은 거래소
            #      계좌원장 API(Gate `/futures/{settle}/account_book?type=fund`)를
            #      따로 불러야 하고, 그것은 어댑터 추가라 별도 건이다. 요율 + 명목 +
            #      관측 시각이면 **시점**은 답이 나온다.
            await self._note_funding()
        except Exception as exc:
            self._session.recent_funding = None
            self._log.warning("live_funding_unreadable", payload={"error": str(exc)[:120]})
        laps.mark("funding")
        await self._inject_ref_regime()
        laps.mark("ref_regime")
        await self._inject_market_values()
        laps.mark("market_values")
        await self._inject_venue()
        laps.mark("venue")
        await self._inject_announcements()
        laps.mark("announcements")
        await self._inject_market_lock(datetime.now(UTC))
        laps.mark("market_lock")
        # 🔴 T1199 — 같은 봉 차례 줄에는 **여기서** 선다(준비를 마친 뒤 · 판정 바로 앞). 위 준비는
        #    펀드 문을 안 건드려 줄 밖에서 판들이 같이 하고, 차례는 판정 · 주문만 쥔다.
        await self._join_rank_turn(laps)
        before = next(
            (item for item in self._session.ledger.records if item.outcome is Outcome.OPEN),
            None,
        )
        # ⭐ T320 몫 모드 — 판정 전에 열려 있던 몫 전부(몫마다 세션발 청산을 옮긴다).
        shares_before = [
            item for item in self._session.ledger.records if item.outcome is Outcome.OPEN
        ]
        started = time.perf_counter()
        if not self._early_step:
            shot = self._session.step()
        elif self._sub_at is None:
            shot = self._session.step_early()
        else:
            shot = self._session.step_early(self._sub_at)
        took_ms = (time.perf_counter() - started) * MS_PER_S
        laps.mark("step")
        self.step_ms.append(took_ms)
        if took_ms >= STEP_SLOW_MS:
            # ⭐ T265 — 걸음은 이벤트 루프 **위에서** 돈다. 이 시간만큼 API·다른 판·MCP 가
            #    전부 선다.
            #    수십 ms 면 두고, 수백 ms 가 잦으면 `to_thread`/엔진 이전을 정한다(눈금이 먼저).
            self._log.warning(
                "live_step_slow",
                payload={"took_ms": round(took_ms, 1), "steps": self.steps, **self.step_stats()},
            )
        if shot is None:
            # 세션이 멈춰 있다(일시정지). 봉은 이미 급전에 들어갔으므로 잃지 않는다.
            return
        self.steps += 1
        # ⭐ **판정 정지 기준선** (T15-4). 이 값이 뒤처지기 시작하면 봉은 흐르는데
        #    판정이 안 도는 것이다.
        self._bars_at_step = len(self._feed.observed(self.entry))
        # 🔴 T852 D1 — 여기부터는 **단계마다 따로** 돈다(`_stage`). 예전에는 한 단계가 던지면
        #    뒤의 손절 확인 · 대조 · 저장이 통째로 빠졌다(진입은 나갔는데 원장이 DB 에 없음 →
        #    그 상태로 재시작하면 주인 없는 계약). 위험을 줄이는 단계는 앞 단계 실패와 무관하게
        #    돌고(규칙 #8-1), 첫 실패는 끝에서 다시 던져 부르는 쪽이 지금처럼 알린다.
        faults: list[Exception] = []
        # 🔴 T852 S1 — **닫기를 먼저, 열기를 나중에** 옮긴다(세션과 같은 순서 — 세션은 `_settle`
        #    로 닫고 나서 `_enter` 로 연다). 예전에는 거꾸로였다: 새 몫 진입을 먼저 보내고 옛 몫을
        #    닫았다. 그래서 옛 몫을 닫을 때 "거래소 포지션 - 다른 몫" 산수에 방금 보낸 진입이
        #    끼었고, 포지션 조회가 그 체결을 아직 못 봤으면 그만큼 **덜 닫혔다** — 2026-11-17 SUI
        #    사고(118 계약 중 58 만 닫힘)의 뿌리다. 사흘 기록에 같은 꼴(시간 청산 + 같은 봉
        #    재진입)이 세 번 있었다. 닫기를 먼저 하면 그 순간 새 몫은 원장에만 있고 계약 수가
        #    0 이라 산수가 정확하다 — 조회 지연에 기댈 일이 없다. 새 진입의 쓸 돈도 옛 몫의
        #    증거금이 풀린 뒤에 잰다(재현과 같다).
        #
        # 🔴 **원장이 신호로 전량 닫았으면 거래소에서도 닫는다** (0.7.0 · ADX 약화 청산).
        #    던지면 못 닫은 것으로 다룬다(목표 청산을 보유로 되돌린다).
        self._exit_failed = None
        if not await self._stage(
            "apply_exit", self._apply_exit(before, shares=shares_before), faults, default=False
        ):
            # 🔴 T815 C1 — 목표 청산이 거래소에서 거부됐으면 원장을 보유 중으로 되돌린다. 안 그러면
            #    "원장 닫힘 · 거래소 보유" 로 갈려 대조가 사후 입양(목표 없는 기록)으로 넘긴다.
            #    목표가 아닌 청산(신호 · 시간 · 마감 손절)은 다시 닫기 줄이 받는다.
            #    T852 — **못 닫은 몫만** 되돌린다(예전엔 하나만 실패해도 목표 청산인 몫 전부를
            #    되돌렸다 — 거래소에서 닫힌 몫까지). 되돌리기 전에, 그 몫과 같이 못 드는 새 진입
            #    (같은 다리 · 반대 방향)은 아직 안 보냈으니 거둔다.
            back = shares_before if self._exit_failed is None else self._exit_failed
            self._void_conflicting_entries(back)
            self._rehold_unfilled(back, outcomes=(Outcome.TAKE_PROFIT,))
        # 🔴 **다시 닫기 줄에 선 몫이 하나라도 있으면**, 그 몫과 반대 방향인 새 진입은 보내지
        #    않는다(둘째 검토에서 찾음). 줄에 선 몫은 원장에서는 닫혔지만 그 계약은 아직 거래소에
        #    있다 — 이 걸음에 일부만 체결된 몫(닫기는 "참" 을 돌려준다)도, 앞 걸음에서 못 닫아
        #    아직 줄에 있는 몫도 같다. 반대 방향 진입이 나가면 남은 계약을 상쇄하고, 다시 닫기가
        #    또 팔아 원장과 거래소가 반대로 굳는다. 보유로 되돌리는 것이 아니므로 같은 다리
        #    규칙은 안 건다. 같은 방향 새 진입은 그대로 든다.
        waiting = list(self._exit_state()[0].values())
        if waiting:
            self._void_conflicting_entries(waiting, reverting=False)
        laps.mark("apply_exit")
        await self._stage("place", self._place(), faults)
        laps.mark("place")
        # T1162 ⑥ — 진입 주문을 보냈으면 다음 판에 차례를 넘긴다. 펀드 문 · 크기 · 증거금 맞춤은
        # 판정(`step`)과 주문(`place`) 안이라 이보다 앞에서는 못 넘긴다(걸음 차례 = 문 차례).
        # T1170 — 차례를 쥔 동안 구간별로 걸린 시간을 같이 남긴다(`live_rank_turn_held`).
        self._end_rank_turn(laps)
        # 🔴 **부탁받은 지정가를 보낸다** (T19 ⑤). 판정 뒤라야 이 걸음에서 새로 생긴
        #    부탁까지 나간다.
        await self._stage("pump_orders", self._pump_orders(), faults)
        # ⭐ 대기 계획을 DB 에 남긴다 (T218) — 다음에 판이 다시 떠도 걸린 표를 이어받게.
        await self._stage("persist_pending", self._persist_pending(), faults)
        # ⭐ 조기 진입 표식을 DB 에 남긴다 (T852 S4) — 재시작 뒤에도 그 매매를 진입 전 봉으로
        #    손절 판정하지 않게.
        await self._stage("persist_early", self._persist_early(), faults)
        # ⭐ 깔때기 증분을 DB 에 더한다 (T445) — "왜 안 들어갔나" 가 재배포를 넘어 남게.
        await self._stage("persist_funnel", self._persist_funnel(), faults)
        # ⭐ 막힌 후보를 한 건씩 남긴다 (T562) — 개수가 아니라 "무엇이 막혔나" 가 남게.
        await self._stage("note_blocked", self._note_blocked_candidates(), faults)
        # 🔴 **채워진 만큼 손절을 다시 건다** (T19 · 사다리의 가장 위험한 자리).
        await self._stage("resize_stop", self._resize_stop(), faults)
        # 🔴 **원장이 반익했으면 거래소에서도 던다** (사고 ③-b).
        await self._stage("apply_half", self._apply_half(), faults)
        # ⭐ T1060 — 시장 일부 확정을 거래소로 옮긴다(리스크를 줄이는 쪽 · 앞 단계 실패와 무관).
        await self._stage("apply_lock", self._apply_lock(), faults)
        # 🔴 **못 건 익절을 다시 건다.** 안 하면 포지션은 열려 있는데 목표에 닿아도
        #    아무 일이 안 일어난다.
        await self._stage("retry_ladders", self._retry_ladders(), faults)
        # 🔴 **손절을 먼저 걸고, 그 다음에 점검한다** (순서가 뒤집혀 있었다).
        #
        #    진입한 그 걸음에서 감사가 손절보다 **먼저** 돌아서, 아직 걸리지도 않은
        #    손절을 "0건 — 무방비다" 로 보고했다. 실측 (2026-08-18 22:45:01):
        #
        #      22:45:01.???  live_runner_sizing        진입 주문
        #      22:45:01.???  live_audit_found          stop_missing ← 거짓
        #      22:45:01.698  gate_stop_placed          64265.0 · 숏 · rule 1
        #
        #    거래소에 물어보면 손절은 멀쩡히 걸려 있었다. 그런데 감사는 **다음 15분봉**
        #    까지 다시 안 돌므로, 그 거짓 경보가 15분 동안 화면에 붙어 있었다.
        #
        # ⛔ **거짓 경보는 무해하지 않다.** 이 화면의 경보는 *"판정을 믿지 말라"* 는
        #    뜻이고, 그것이 자주 틀리면 진짜일 때도 안 믿게 된다.
        #
        # 🔴 조건부 주문은 24시간에 만료되고 그 소멸이 **조용하다** — 걸었다는 기억은
        #    만료를 모르므로 매 걸음 거래소에 다시 묻는다.
        # 🔴 **거래소가 먼저 닫았을 수 있다** — 손절을 다시 걸기 전에 확인한다.
        await self._stage("reconcile", self.reconcile(), faults)
        # 🔴 **메이커 청산이 안 채워졌으면 시장가로 마무리한다** (T126 · 1.1.0).
        #    reconcile 뒤라야 거래소의 진짜 잔량을 보고 판단한다.
        await self._stage("expire_maker_exit", self._expire_maker_exit(), faults)
        if faults:
            # 리스크를 **늘리는** 단계는 앞 단계가 터진 걸음에는 쉰다(#8-1 — 모르면 보류).
            # 불타기는 잃지 않게 감시 루프가 곧 다시 본다(`_retry_deferred_adds`).
            self._add_retry_at = time.monotonic() + EXIT_RETRY_BACKOFF_S
        else:
            # 🔴 **불타기** (T308 ⑤) — reconcile · 청산 뒤라야 포지션이 아직 있는지 안다.
            #    재레버 · 손절 확인이 그 뒤에 온다(손절은 포지션 전량 닫기라 수량이 따라간다).
            await self._stage("apply_add", self._apply_add(), faults)
            # 🔴 **보유 계약을 지금 자본의 목표 노출로 되맞춘다** (0.8.0 재레버).
            await self._stage("resize_position", self._resize_position(), faults)
        # T852 A5 — 응답을 못 받은 진입을 거래소 기록으로 가른다(체결됐으면 바로 뒤에서 손절).
        await self._stage("resolve_entries", self._resolve_unknown_entries(), faults)
        await self._stage("guard_stop", self._guard_stop(), faults)
        await self._stage("ensure_share_targets", self._ensure_share_targets(), faults)
        # 🔴 **걸음마다 스스로 점검한다** (사용자 요구 2026-08-18). 오늘 나온 버그가
        #    전부 같은 모양이었다 — 무언가 조용히 얼어 있고 아무도 모른다.
        await self._stage("run_audit", self._run_audit(), faults)
        # ⭐ 닫힌 매매의 불타기 추가분 손익을 청산가로 적는다 (T308 ⑥ · 겹쳐 쌓지 않는다).
        await self._stage("book_adds", self._book_adds(), faults)
        # 🔴 **원장을 DB 에 남긴다** (T16 ②). 여기서 안 남기면 다음 리로드에 이 걸음의
        #    판정이 통째로 사라지고, 거래소 포지션만 관리자 없이 남는다.
        await self._stage("persist", self._persist(), faults)
        if faults:
            raise faults[0]

    async def _stage[T](
        self, name: str, work: Awaitable[T], faults: list[Exception], *, default: T | None = None
    ) -> T | None:
        """걸음의 한 단계를 돌린다 — 던지면 적어 두고 **다음 단계로 간다** (T852 D1).

        Args:
            name: 단계 이름(로그).
            work: 그 단계의 코루틴.
            faults: 실패를 모으는 목록 — 걸음 끝에서 첫 실패를 다시 던진다.
            default: 던졌을 때 돌려줄 값.

        Returns:
            단계의 반환값. 던졌으면 `default`.

        Note:
            취소(`CancelledError`)는 삼키지 않는다 — 판을 내릴 때 걸음이 멈춰야 한다.
        """
        try:
            return await work
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            faults.append(exc)
            self._log.error(
                "live_step_stage_failed",
                payload={
                    "stage": name,
                    "error": str(exc)[:200],
                    "note": "이 단계만 건너뛰고 걸음을 이어 간다 — 손절 확인 · 대조 · 저장은 돈다",
                },
            )
            return default

    async def exchange(self) -> dict[str, object]:
        """거래소 잔고·포지션을 읽는다 — **사실**이다.

        Returns:
            `{available, position_margin, position: {...}}`. 못 읽으면 `{}`.

        Note:
            🔴 **원장(`Ledger`)과 다른 값이다.** 원장은 손익률을 곱해 나가는 모형이고
            이것은 계좌다. 둘을 나란히 두는 이유는 갈리는 순간이 반드시 오기 때문이다 —
            반올림 드리프트·수수료·펀딩·부분체결이 전부 원장에 없다.

            ⚠️ **판정에 쓰지 않는다.** 표시용이다. 여기 값을 수량 산정에 끌어들이면
            결정론이 깨진다 (절대 규칙 #5) — 같은 봉에 계좌 상태에 따라 다른 주문이 난다.
        """
        balance = await self._orders.get_balance()
        held: dict[str, str] = {}
        if isinstance(self._orders, PositionAware):
            held = await self._orders.position_snapshot(self.instrument)
        return self.exchange_view(balance, held)

    @property
    def order_adapter(self) -> Any:
        """이 판의 주문 어댑터 — 화면이 **전 종목 스냅샷**(T330 `venue_snapshot`)을 얻는 데 쓴다.

        Note:
            ⛔ 주문을 내는 데 쓰지 않는다 — 주문 경로는 러너 안에 있고 게이트가 어댑터 획득을
            독점한다(절대 규칙 #0). 여기는 이미 얻은 어댑터를 **읽기용으로 보여 주는** 창이다.
        """
        return self._orders

    def exchange_view(self, balance: Balance, held: dict[str, str]) -> dict[str, object]:
        """`exchange()` 의 **모양 만들기** — 이미 읽은 잔고 · 포지션으로 (T330).

        Args:
            balance: 계좌 잔고.
            held: 이 종목의 포지션 칸(`position_snapshot` 과 같은 칸). 없으면 빈 사전.

        Returns:
            `exchange()` 와 같은 사전.

        Note:
            화면이 40판을 10초마다 물을 때 러너마다 거래소를 다시 묻지 않고, 시장별 한 벌
            (`venue_snapshot`)에서 자기 종목을 꺼내 여기로 넘긴다 — 값의 **모양과 뜻은 그대로**다.
        """
        # 🔴 **계좌의 `position_margin` 은 0 으로 온다** (2026-08-18 실측). 포지션이
        #    `margin=500.85` 로 열려 있는데도 계좌 요약은 0 이었다 — 격리 마진 포지션을
        #    계좌 수준에서 세지 않는 것으로 보인다.
        #
        #    ⇒ **포지션이 말하는 값을 진짜로 쓴다.** 계좌 요약을 믿으면 화면이
        #      *"증거금 0"* 이라고 적고, 사용자는 돈이 안 들어간 줄 안다 (실제로 그랬다).
        #
        # ⚠️ 계좌 값도 함께 낸다 — 둘이 다른 것 자체가 정보이고, 감추면 다음에 또 헷갈린다.
        locked = held.get("margin") or str(balance.positions_value)
        return {
            "available": str(balance.cash),
            "position_margin": locked,
            "account_position_margin": str(balance.positions_value),
            "broker": balance.broker,
            "position": held,
        }

    async def close_all(self) -> dict[str, object]:
        """열린 포지션을 **닫고** 조건부·줄이는 주문을 거둔다 (RUN 삭제 시).

        Returns:
            `{closed, contracts, swept}`. 포지션이 없으면 `closed=False` 지만
            **거두기는 그래도 돈다**.

        Note:
            🔴 **RUN 을 지우면 포지션이 남는다 — 그것을 막는다** (사용자 질문 2026-08-18:
            *"내가 RUN 을 지웠을 때, 해당 포지션 증거금이 어떤식으로 동작하는 지"*).

            예전에는 러너만 취소하고 끝났다. 그러면 거래소에 **아무도 관리하지 않는
            포지션**이 남는다 — 조건부 손절은 24시간에 만료되므로 그 뒤로는 손절도 없다.
            증거금은 계속 잡혀 있고, 다음 RUN 이 같은 종목이면 그 포지션에 **얹힌다**.

            🔴 **그런데 주문은 계속 남고 있었다** (사용자 신고 2026-08-21: *"내가 xrp
            삭제한건데, 왜 포지션이 남아있지?"*). 이 함수는 문서에 *"조건부 주문을
            거둔다"* 라고 적고 반환값에 `stops_cancelled` 까지 두면서 **본문에 거두는
            코드가 없었다.** 문서가 처리한다고 말하니 아무도 다시 안 봤다 — 가장 나쁜
            종류의 결함이다.

            그리고 포지션이 없으면 그 앞에서 빠져나갔다. XRP 는 이미 손절로 닫힌
            뒤였고, 그래서 조건부만 고아로 남았다 — **"닫을 포지션이 없다" 와 "치울 것이
            없다" 는 다르다.**

            ⭐ **닫기가 먼저, 거두기가 나중이다** (§1.2.1). 조건부를 먼저 거두면 청산이
            실패했을 때 **무방비 포지션**이 된다. 이 순서면 최악이 *"이미 닫힌 것에
            트리거가 남았다"*(무해)이고, 뒤집으면 *"손절 없는 포지션"*(치명)이 된다.

            ⚠️ 실패해도 예외를 밖으로 내지 않는다 — 삭제는 끝나야 한다. 대신 결과를
            돌려주고 로그에 남긴다. 못 닫았으면 사람이 거래소에서 닫아야 한다 (규칙 #8).
        """
        result: dict[str, object] = {"closed": False, "contracts": 0, "swept": 0}
        if not isinstance(self._orders, PositionAware):
            return result
        held = await self._orders.position_snapshot(self.instrument)
        size = held_size(held)
        record = next(
            (item for item in self._session.ledger.records if item.outcome is Outcome.OPEN),
            None,
        )
        if size != 0 and record is None:
            # 원장에 보유 기록이 없는데 거래소에는 있다 — 유령의 반대 경우다.
            # ⛔ 닫지 못하므로 **거두지도 않는다** — 그 조건부가 유일한 보호막이다.
            self._log.warning(
                "live_close_without_record",
                payload={"contracts": size, "note": "거래소에만 있는 포지션 — 사람이 확인한다"},
            )
            return result
        if size != 0 and record is not None:
            done = await self._orders.submit_order(
                close_order(record, self.instrument, abs(size), run=self._run_key, revision=0)
            )
            result["closed"] = True
            result["contracts"] = abs(size)
            result["status"] = done.status.value
            self._log.info(
                "live_position_closed",
                payload={"contracts": abs(size), "status": done.status.value, "reason": "RUN 삭제"},
            )
            if done.status in (OrderStatus.FILLED, OrderStatus.PARTIALLY_FILLED):
                await self._close_ledger_on_drop(done, held)
        # ⭐ **포지션이 없어도 여기까지 온다** — 이 한 줄이 XRP 조건부를 남겼던 자리다.
        #   `sweep` 이 스스로 포지션을 다시 확인하므로 위에서 못 닫았으면 아무것도 안 거둔다.
        result["swept"] = len(await sweep(self._orders, self.instrument, why="RUN 삭제"))
        return result

    async def _close_ledger_on_drop(self, done: OrderResult, held: Mapping[str, str]) -> None:
        """RUN 삭제로 거래소 포지션을 닫았으면 **원장의 보유중 줄도 닫는다**.

        Args:
            done: 청산 주문 결과(평균 체결가).
            held: 닫기 전 거래소 포지션 스냅샷 — 체결가를 모를 때 표시가로 쓴다.

        Note:
            🔴 2026-11-02 새 출발 때 ONE_USDT 판을 지우며 숏 2654 계약을 거래소에서 닫았는데
            원장 줄은 "보유중" 으로 남았다(11-08 라이브 점검 · 손으로 정리). 포지션은 닫혔는데
            장부가 안 닫히면 화면 · 점검이 없는 포지션을 들고 있다고 말한다.

            결과는 `TIME_EXIT`("마감 청산" · 판이 끝나 닫음) · 시각은 지금 · 가격은 평균
            체결가(없으면 표시가 → 진입가). 판이 곧 지워지므로 먼저 멈춰 다음 걸음이 옛 상태를
            다시 쓰지 않게 한다.
            ⛔ 실패해도 던지지 않는다 — 삭제는 끝나야 한다(§1.2.1). 남기고 넘어간다.
        """
        try:
            self._session.paused = True
            avg = done.average_price
            mark = held.get("mark_price") if held else None
            now = datetime.now(UTC)
            closed: list[str] = []
            for item in list(self._session.ledger.records):
                if item.outcome is not Outcome.OPEN:
                    continue
                price = (
                    avg
                    if avg is not None and avg > 0
                    else (Decimal(str(mark)) if mark else item.entry)
                )
                self._session.ledger.replace(
                    item.closed(at=now, price=price, outcome=Outcome.TIME_EXIT)
                )
                closed.append(item.trade_id)
            if closed:
                await self._persist()
                self._log.info(
                    "live_ledger_closed_on_drop",
                    payload={
                        "trades": closed,
                        "price": None if avg is None else str(avg),
                        "note": "RUN 삭제 — 거래소 청산과 같이 원장 줄도 닫았다",
                    },
                )
        except Exception as exc:
            self._log.error(
                "live_ledger_close_on_drop_failed",
                payload={
                    "error": str(exc)[:200],
                    "note": "거래소는 닫혔는데 원장 줄이 보유중으로 남을 수 있다 — 사람이 확인한다",
                },
            )

    def watch(self, frame: Timeframe) -> None:
        """이 축을 **누가 보고 있다** — 화면이 부를 때마다 알린다.

        Args:
            frame: 화면이 지금 그리는 축.

        Note:
            🔴 알림이 없으면 그 축은 곧 식는다 (`WATCH_TTL`). 그것이 요점이다 —
            아무도 안 보는 축을 데우는 데 요율 한도를 쓰고 있었다.

            ⚠️ **판정 축은 이 목록과 무관하게 언제나 데운다** (`_needs`). 화면을 닫으면
            판정이 멈추는 일이 있어서는 안 된다.
        """
        self._watched[frame] = time.monotonic()

    def _needs(self, frame: Timeframe) -> bool:
        """이 축을 지금 데워야 하나.

        Args:
            frame: 시간축.

        Returns:
            판정에 쓰이거나, 최근에 누가 봤으면 참.

        Note:
            🔴 **판정에 쓰이는 축은 무조건 참이다.** 걸음(STEP_FRAME)·진입·방아쇠·
            가격 축이 그것이고, 이 넷이 식으면 매매가 멈춘다 — 화면을 닫았다고 판정이
            멈추면 그것이 사고다 (§1.2.1 의 정신).

            ⚠️ 나머지(보기용)는 **마지막으로 본 지 `WATCH_TTL` 안**일 때만 데운다.
            사람이 탭을 닫거나 다른 축으로 옮기면 조용히 식는다.
        """
        # ⭐ T313 — 판정 축 전부(진입 한 칸 위 · 1d 포함). 예전엔 넷만 데워 주 추세 축(4h · 1d)이
        #    시드 때 값에 얼어 있었다 — 연구 · 재현 세션은 늘 지금 값을 본다.
        if frame in {STEP_FRAME, self.entry, self.price_frame} or frame in self._decision:
            return True
        seen = self._watched.get(frame)
        return seen is not None and time.monotonic() - seen < WATCH_TTL

    def viewable(self, frames: Iterable[Timeframe]) -> tuple[Timeframe, ...]:
        """화면이 고를 수 있는 축 — 지금 실은 축 + 이 거래소가 주는 축 (T313).

        Args:
            frames: 화면이 아는 축 목록(`FRAMES`).

        Returns:
            짧은 축부터.
        """
        offered = set(self._feed.timeframes)
        if self._decision:  # 예전 방식 러너(폴링 브로커)는 실은 축만 — 볼 때 싣지 않는다
            offered |= set(self._quotes.supported_frames(tuple(frames)))
        return tuple(sorted(offered, key=interval_seconds))

    def _drop_unwatched(self) -> None:
        """아무도 안 보는 보기용 축을 내린다 — 봉과 세션 계산 캐시를 같이 놓는다 (T313).

        Note:
            ⚠️ 판정 축이 비어 있으면(예전 방식으로 만든 러너) 아무것도 안 내린다.
        """
        if not self._decision:
            return
        now = time.monotonic()
        for frame in self._feed.timeframes:
            if self._needs(frame):
                continue
            seen = self._watched.get(frame)
            if seen is not None and now - seen < WATCH_TTL:
                continue
            if self._feed.drop_frame(frame):
                self._session.forget_frame(frame)
                self._refreshed.pop(frame, None)
                self._refresh_state.pop(frame, None)

    async def refresh(self, frame: Timeframe, *, force: bool = False) -> int:
        """**보고 있는 축**을 거래소에서 새로 받아 채운다.

        Args:
            frame: 갱신할 시간축.
            force: TTL 을 무시하고 지금 받는다 — 판정 걸음에서 가격 축이 판정 축보다 뒤처졌을 때만
                (T372 · `_catch_up_price_frame`).

        Returns:
            새로 들어간 봉 수. 이미 최신이면 0.

        Note:
            🔴 **웹소켓은 진입 축 하나만 구독한다.** 그래서 나머지 축은 시드 때 한 번
            받고 **영원히 얼어 있었다** (사용자 신고 2026-08-18: *"타임라인 10초봉이 뭐
            그냥 안움직이는데?"*).

            15m 은 진입 축이라 살아 있어서 눈에 안 띄었다. 10초봉은 10초마다 봉이
            바뀌어야 하므로 **얼어 있는 것이 즉시 보였다.**

            ⚠️ 축마다 웹소켓을 더 구독하지 않는다. 9개 축을 다 구독하면 10초봉이 초당
            수십 개 프레임을 밀어 넣고, 그 대부분은 **아무도 안 보는 축**이다.
            ⇒ **보고 있는 축만, 요청이 올 때** 채운다.

            ⛔ **진행 중 봉은 넣지 않는다.** 마감 안 된 봉이 급전에 들어가면 판정이 그것을
            보고, 같은 입력에 다른 출력이 난다 (절대 규칙 #5). 그래서 화면은 *"마지막
            마감 봉"* 까지만 본다 — 꼬리가 실시간으로 흔들리지 않는 이유가 이것이다.

            ⚠️ 진입 축은 여기서 만지지 않는다. 웹소켓이 이미 채우고 있고, 두 경로가 같은
            축을 밀면 커서가 어느 쪽 것인지 모르게 된다.
        """
        if frame is self.entry:
            return 0
        # ⭐ T313 — 화면이 고른 보기용 축이 아직 없으면 시드만큼 받아 싣는다(판정과 무관 · 화면용).
        if frame not in self._feed.timeframes:
            if not self._decision or frame not in self._quotes.supported_frames((frame,)):
                return 0
            span = timedelta(seconds=interval_seconds(frame))
            now = datetime.now(UTC)
            rows = await self._quotes.get_candles(
                self.instrument, frame, now - span * SEED_BARS, now
            )
            self._refreshed[frame] = time.monotonic()
            # ⛔ 진행 중 봉은 버린다(시드와 같다) — 시각으로 가린다(T372 · `closed_rows`).
            return self._feed.add_frame(frame, closed_rows(rows, frame, now))
        # 🔴 **그 축의 간격보다 자주 조회하지 않는다.** 화면은 `/state` 를 700ms 마다
        #    치는데, 그때마다 거래소에 물으면 10초봉 하나를 보는 동안 초당 한 번씩
        #    REST 를 때린다 — 새 봉은 10초에 하나뿐인데 14번은 헛걸음이고, 그러다
        #    레이트리밋에 걸리면 **판정용 조회까지 같이 막힌다.**
        #
        # 🔴 **간격의 1/10 이다** (사용자 지적 2026-08-18: *"10초봉을 보러 갔는데 최신봉이
        #    15초 전이면 어떻게 해"*).
        #
        #    절반(5초)으로 뒀더니 최악의 경우 나이가 **봉 간격 + TTL = 15초**까지 갔다 —
        #    10초봉인데 15초 전 봉을 보는 것은 그 축을 보는 뜻이 없다.
        #
        #    ⇒ 나이 상한이 **간격의 1.1배**가 되게 잡는다:
        #
        #        10s  → 1초    (최신 봉이 최대 11초 전)
        #        1m   → 6초
        #        15m  → 90초
        #
        # ⚠️ 하한 1초는 남긴다. 화면이 1.5초마다 당기므로 그보다 짧게 잡을 이유가 없고,
        #    렌더 한 번에 여러 번 부르는 경우를 막는다.
        seconds = interval_seconds(frame)
        # 🔴 T852 E6 — **새 마감 봉이 생길 수 없는 동안은 묻지 않는다.** 급전은 마감된 봉만
        #    쥔다. 마지막으로 받은 봉(시작 `t`)의 다음 봉은 `t + 2 x 간격` 에야 닫힌다 — 그
        #    전에는 물어도 새 봉이 없다. 예전에는 시계(TTL = 간격 / 10)로만 재서 5 분봉을 봉
        #    하나당 열 번 묻고 아홉 번은 빈손이었다(실측: 평소 전체 거래소 호출의 약 37% · 봉
        #    조회가 한도에서 가장 빡빡한 길이다). 그때가 지났는데 아직 새 봉이 없으면(거래소가
        #    늦게 냄) 아래 TTL 간격으로 다시 묻는다 — 그 길은 예전과 같다.
        last_of = getattr(self._feed, "last_ts", None)  # 급전 대역에는 없을 수 있다
        if not force and last_of is not None:
            newest = cast("datetime | None", last_of(frame))
            if newest is not None and datetime.now(UTC) < newest + timedelta(seconds=2 * seconds):
                return 0
        ttl = max(1.0, seconds / 10)
        now_mono = time.monotonic()
        last = self._refreshed.get(frame)
        if not force and last is not None and now_mono - last < ttl:
            return 0
        # 🔴 **이미 받은 봉을 다시 받지 않는다** (2026-08-29 요율 제한 사고).
        #
        #    예전에는 새로고침마다 **400봉**을 통째로 받았다. 그런데 지난번 조회 뒤로
        #    새로 닫힌 봉은 보통 **한두 개**다 — 나머지 398 개는 이미 급전에 있고,
        #    `backfill` 이 어차피 겹치는 것을 버린다.
        #
        #    실측(6분 · BINANCE): `klines` 647회 중 1m 이 354회. 판 6개가 각자 6초마다
        #    400봉을 받고 있었다. 그 무게가 한도를 갉아 IP 밴으로 이어졌다.
        #
        # ⚠️ **끊겼다 돌아오면 넓게 받는다.** 좁은 창만 고집하면 그 사이 구멍이 영영
        #    안 메워지고, 구멍 난 시리즈로 낸 판정은 조용히 틀린다 (규칙 #8).
        #    판단은 **벽시계 경과**로 한다 — 급전 내부를 안 들여다봐도 자가 교정된다.
        gone = 0.0 if last is None else now_mono - last
        wide = last is None or gone > seconds * WARM_BARS
        self._refreshed[frame] = now_mono
        span = timedelta(seconds=seconds)
        now = datetime.now(UTC)
        bars = 400 if wide else WARM_BARS
        rows = await self._quotes.get_candles(self.instrument, frame, now - span * bars, now)
        if not rows:
            return 0
        # ⛔ **진행 중 봉은 버린다 — 시각으로 가린다**(T372 · 2026-10-04).
        #    예전에는 `rows[:-1]` 로 마지막 봉을 무조건 버렸다. 마감 직후 거래소가 새 봉을 아직
        #    안 열었으면 마지막 봉이 **방금 닫힌 봉**인데 그것까지 버려, 1H 마감 걸음의 진입가 ·
        #    진입 시각이 5분 낡은 :50 봉으로 원장에 적혔다(실계좌 돌파 롱 14건 중 11건).
        closed = closed_rows(rows, frame, now)
        if not closed:
            return 0
        return self._feed.backfill(frame, closed)

    async def forming(self, frame: Timeframe) -> Candle | None:
        """**지금 만들어지고 있는 봉** — 화면 전용 (사용자 요구 2026-08-18).

        Args:
            frame: 보고 있는 시간축.

        Returns:
            미마감 봉. 아직 못 받았으면 None.

        Note:
            🔴 사용자 요구: *"주가창에서 꼬리 위아래로 왔다갔다 하는 거, 10초 축으로
            실제 호가를 보고 싶다."* 지금 화면은 **마감된 봉까지만** 그린다 —
            `refresh()` 가 `rows[:-1]` 로 진행 중 봉을 버리기 때문이고, 그것이
            꼬리가 안 흔들리는 이유다.

            ⛔ **급전에 넣지 않는다.** 미마감 봉이 급전에 들어가면 판정이 그것을 보고,
            같은 상황에서 매 틱 다른 답이 난다 (절대 규칙 #5). 이 함수는 값을
            **돌려주기만** 하고 `_feed` 를 건드리지 않는다 — 그래서 판정 경로와
            물리적으로 갈라져 있다.

            🔴 **TTL 을 반드시 둔다.** 화면이 초당 여러 번 부를 수 있는데 그때마다
            거래소에 물으면 레이트리밋에 걸리고, 그러면 **판정용 조회까지 같이
            막힌다** (`refresh()` 주석과 같은 이유다).

            ⚠️ 진입 축은 웹소켓이 이미 미마감 봉을 주므로 그것을 쓴다 — 같은 축을
            REST 로 또 당길 이유가 없다.
        """
        held = self._feed.pending(frame)
        if held is not None:
            return held
        now_mono = time.monotonic()
        cached = self._forming.get(frame)
        if cached is not None and now_mono - cached[0] < FORMING_TTL:
            return cached[1]
        span = timedelta(seconds=interval_seconds(frame))
        now = datetime.now(UTC)
        try:
            rows = await self._quotes.get_candles(self.instrument, frame, now - span * 3, now)
        except Exception as exc:  # 화면용이라 어떤 실패도 판정을 막지 않는다
            self._log.warning(
                "live_forming_failed",
                payload={"timeframe": frame.value, "error": str(exc)[:140]},
            )
            self._forming[frame] = (now_mono, None)
            return None
        # ⭐ **마지막이 진행 중인 봉이다** — `refresh()` 가 버리는 바로 그것을 여기서 쓴다.
        latest = rows[-1] if rows else None
        # ⚠️ 이미 마감된 봉이면 진행 중이 아니다. 거래소가 새 봉을 아직 안 열었을 때
        #    그 값을 "지금"으로 그리면 화면이 한 봉 과거를 현재로 말한다.
        if latest is not None and latest.ts + span <= now:
            latest = None
        self._forming[frame] = (now_mono, latest)
        return latest

    async def preview(self) -> dict[str, Any] | None:
        """**진입 가능성** 한 줄 — 걸어 둔 진입 표 또는 마감 전 예비 신호 (화면 전용 · 2026-09-27).

        Returns:
            `{kind, side, leg, frame, entry, stop}` · 없으면 None.
            `kind` 는 `waiting`(지정가 진입 표가 걸려 있다) · `signal`(형성 중 봉이
            지금 값으로 닫히면
            같은 탐지기가 후보를 낸다).

        Note:
            ⛔ **판정 · 원장 · 주문을 안 건드린다** — `Session.preview` 가 판정 캐시 밖에서 잰다.
            형성 중 봉은 `forming()` 그대로(TTL · 실패는 None). 예비라서 펀드 문(자리 · 상한 ·
            브레이크)은 안 거친다 — 깜빡여도 진입이 약속된 것이 아니다.

            ⭐ T331 — **마감이 가까운 축만** 묻는다(`near_close`). 걸어 둔 진입 표(`waiting`)는
            조회가 없어 늘 낸다. 벽시계를 읽지만 화면 전용이라 판정 경로(규칙 #5)와 무관하다.
        """
        session = self._session
        waiting = session.waiting_trade
        if waiting is not None:
            return {
                "kind": "waiting",
                "side": waiting.direction.value,
                "leg": waiting.playbook,
                "frame": "",
                "entry": str(waiting.entry),
                "stop": str(waiting.planned_stop),
            }
        if self._first_held() is not None:
            return None
        held = set(self._feed.timeframes)
        forming: dict[Timeframe, Candle] = {}
        now_epoch = datetime.now(UTC).timestamp()
        for frame in {book.timeframe for book in session.playbooks}:
            if frame not in held or not near_close(interval_seconds(frame), now_epoch):
                continue
            bar = await self.forming(frame)
            if bar is not None:
                forming[frame] = bar
        if not forming:
            return None
        found = session.preview(forming)
        if not found:
            return None
        item = found[0]
        short = item.setup.stop_loss > item.setup.avg_entry
        return {
            "kind": "signal",
            "side": (Direction.SHORT if short else Direction.LONG).value,
            "leg": item.playbook.attribution,
            "frame": item.playbook.timeframe.value,
            "entry": str(item.setup.avg_entry),
            "stop": str(item.setup.stop_loss),
        }

    async def frame_ages(self) -> dict[str, float]:
        """축마다 **마지막 봉이 몇 초 됐는지** — 화면이 신선도를 보여 줄 수 있게.

        Returns:
            `{시간축: 초}`. 봉이 없으면 그 축은 빠진다.

        Note:
            🔴 사용자 요구 2026-08-18: *"사용자가 갱신이 되고 있는지 알 수 있으면 참
            좋을텐데."* 얼어 있는 축과 **원래 느린 축**은 화면상 구별되지 않는다 —
            1d 봉이 6시간째 그대로인 것은 정상이고, 10s 봉이 6분째 그대로면 고장이다.

            ⇒ 나이를 **그 축의 간격으로 나눈 배수**로 읽으면 둘이 갈린다. 화면이 그
            판단을 한다.
        """
        now = datetime.now(UTC)
        out: dict[str, float] = {}
        for frame in self._feed.timeframes:
            # 🔴 **화면용 보기로 잰다.** `view()` 는 커서까지만 주는데 커서는 진입 축
            #    봉이 마감될 때만 움직인다 — 그것으로 재면 10초봉이 15분째 그대로라고
            #    보고하게 되고, 실제로 그런 오진을 냈다 (2026-08-18).
            rows = self._feed.observed(frame)
            if rows:
                # 🔴 **봉이 닫힌 뒤로 잰다** (2026-08-18 정정). `ts` 는 봉이 **여는**
                #    시각이고 그 봉은 한 간격 뒤에 닫힌다 — ts 로 재면 마지막 마감 봉이
                #    늘 `1~2 x 간격` 으로 나온다.
                #
                #    그래서 10초봉이 22초, 1분봉이 122초로 보였고, 나는 그것을
                #    *"두 배씩 밀렸다"* 로 읽었다. **밀린 것이 아니라 재는 법이 틀렸다.**
                #
                # ⇒ 닫힌 시각(`ts + 간격`) 기준으로 재면 0 에 가까운 것이 정상이고,
                #   한 간격을 넘으면 **진짜로 한 봉을 놓친 것**이다.
                closed_at = rows[-1].ts + timedelta(seconds=interval_seconds(frame))
                out[frame.value] = max(0.0, (now - closed_at).total_seconds())
        return out

    async def _run_audit(self) -> None:
        """감사를 돌리고 결과를 보관한다 — 화면이 읽는다.

        Note:
            ⛔ **감사가 판을 멈추지 않는다.** 여기서 예외가 나 러너가 죽으면 감사가
            위험 자체가 된다 (절대 규칙 #8 은 조용한 실패를 막는 것이지, 점검이 본업을
            막게 하라는 뜻이 아니다).

            ⚠️ 이상이 **사라진 것**도 남긴다. 고쳐졌는지 사람이 알아야 하고, 목록만
            비우면 *"봤는데 없어졌다"* 와 *"아직 안 봤다"* 가 같아진다.
        """
        # ⭐ T236 — 아직 실제 수수료를 못 붙인 닫힌 매매를 감사 주기마다 셋씩 따라잡는다
        #    (닫힐 때 거래소 이력이 늦게 도착한 경우 · 옛 행). 실패해도 감사는 돈다.
        # ⛔ 돈이 안 움직인 결말(취소 · 이관)은 거래소 청산 행이 없다 — 영원히 재시도하며 요청만
        #    낸다(T606 ③ 거짓 청산 취소 줄은 opened_at · closed_at 이 둘 다 있어 이 거름 없이는
        #    매 주기 GET).
        pending = [
            item.trade_id
            for item in self._session.ledger.records
            if item.closed_at is not None
            and item.fee_actual is None
            and item.outcome not in _NOT_REALISED
        ][-3:]
        for trade_id in pending:
            try:
                await self._align_fee(trade_id)
            except Exception as exc:
                self._log.warning(
                    "live_fee_align_failed",
                    payload={"trade_id": trade_id, "error": f"{type(exc).__name__}: {exc}"[:200]},
                )
        try:
            found = await self.audit()
        except Exception as exc:
            self._log.error("live_audit_failed", payload={"error": str(exc)[:200]})
            return
        was = {item["code"] for item in self.findings}
        now = {item["code"] for item in found}
        for code in sorted(now - was):
            item = next(one for one in found if one["code"] == code)
            self._log.error(
                "live_audit_found",
                payload={"code": code, "level": item["level"], "detail": item["detail"]},
            )
        for code in sorted(was - now):
            self._log.info("live_audit_cleared", payload={"code": code})
        self.findings = found
        # 🔴 **회계가 증명 가능하게 틀리면 펀드 격리 신호를 세션에 꽂는다** (벽돌 2).
        #    `pnl_sign_split` = 원장·거래소 실현손익 부호 반대. 펀드가 이 세션의 허구
        #    손익을 총자본·TWR 에 안 넣게 한다 (`SessionBridge` 가 읽는다).
        self._session.accounting_ok = not any(item["code"] == "pnl_sign_split" for item in found)

    def step_stats(self) -> dict[str, float | int]:
        """최근 걸음 소요의 요약 — 화면(`/walkforward/state`)과 느린 걸음 로그가 같이 쓴다.

        Returns:
            `step_stats_of(self.step_ms)`.
        """
        return step_stats_of(self.step_ms)

    async def audit(self) -> list[dict[str, str]]:
        """**스스로 점검한다** — 걸음마다. 이상이 있으면 목록으로 낸다.

        Returns:
            발견 목록. 각 항목은 `{code, level, detail}`. 이상이 없으면 빈 목록.

        Note:
            🔴 사용자 요구 2026-08-18: *"이런 걸 좀 알아서 안터지게 보완해둘수 없나?
            일정 시간마다 검증한다던가."*

            맞다. 오늘 나온 버그가 **전부 같은 모양**이었다 — 무언가 조용히 얼어 있고
            아무도 모른다. 하나씩 잡는 대신 **불변식을 걸음마다 확인한다.**

            여기 있는 항목은 전부 **실제로 터진 것**이다. 가상의 위험이 아니다:

                축 동결      10s·5m 이 시드 뒤로 안 움직였다 (판정이 죽은 봉을 봤다)
                판정 정지    봉은 느는데 걸음이 안 늘었다
                가격 축 지연  계획은 15m, 진입가는 9시간 전 5m 종가였다 (4건 -4.48%)
                기하 역전    롱인데 1차 익절이 진입 아래였다
                손절 소멸    조건부가 24시간에 사라졌다 (포지션 무방비)
                원장 불일치  원장은 보유중인데 거래소는 비어 있었다

            ⚠️ **여기서 고치지 않는다.** 감사는 보는 일이고 고치는 것은 각자의 자리가
            있다 — 섞으면 감사가 상태를 바꿔서, 다음에 무엇이 원인인지 알 수 없게 된다.

            ⛔ 실패해도 판정을 막지 않는다. 감사가 판을 멈추면 감사가 위험이 된다.
        """
        found: list[dict[str, str]] = []
        now = datetime.now(UTC)
        # ⭐ T254 ③ — 주문이 나가기 전 재시작으로 원장만 보유중인 기록. 재전송하지 않으니
        #    사람이 봐야 한다.
        found.extend(unsent_open_findings(self._unsent_open))
        # ⭐ T826 — 못 던진 몫은 원장에서 열려 있는 동안만 말한다(사람이 닫으면 사라진다).
        #    여기서 집합을 고치지 않는다 — 감사는 보기만 한다.
        found.extend(panic_unknown_findings(self._panic_unknown_open()))

        # ① 축이 흐르는가 — 판정 축과 진입 축은 **반드시**.
        #
        # 🔴 **`observed` 로 잰다** (T15-4 · 2026-08-18 정정). 예전에는 `judged` 로
        #    쟀는데 그 보기는 커서까지만 주고, 커서는 진입 축 봉이 마감될 때만 움직인다 —
        #    즉 **감사가 막힌 눈으로** 보고 있었다. 축이 동결됐는데 정상이라고 답했고,
        #    같은 계약을 쓰는 한 감사도 같이 눈이 먼다.
        # 🔴 **진입가를 적는 축도 본다** (T20 ②). 2026-08-19 ① 은 *"10초봉이 15분마다만
        #    갱신된다"* 였는데 **아무 예외도 안 났다** — 값이 있고 갱신만 안 됐기 때문이다.
        #    그 축이 얼면 진입가가 조용히 낡고, 낡은 가격으로 계획이 선다.
        held_instrument = getattr(self._session, "instrument", None)
        open_for = (
            open_seconds(getattr(self._session, "calendar", None), held_instrument.market, now)
            if held_instrument is not None
            else None
        )
        for frame in {STEP_FRAME, self.entry, self.price_frame}:
            rows = self._feed.observed(frame)
            if not rows:
                found.append(
                    {"code": "frame_empty", "level": "error", "detail": f"{frame.value} 봉이 없다"}
                )
                continue
            age = (now - rows[-1].ts).total_seconds()
            span = interval_seconds(frame)
            # ⭐ T259 2차 — 닫힌 장에서 봉이 멈추는 것은 **정상**이다(휴장 중 AAPL 1h 오탐 실측).
            #    달력이 열렸다 할 때만 재고, 막 연 뒤에는 개장 뒤 지난 시간으로 잰다 — 전날 마지막
            #    봉을 기준으로 재면 개장 직후 몇 시간이 전부 "동결" 로 보인다.
            if open_for is not None:
                if open_for <= 0:
                    continue
                age = min(age, open_for)
            # 세 배를 넘으면 봉 두 개를 통째로 건너뛴 것이다.
            if age > span * 3:
                found.append(
                    {
                        "code": "frame_frozen",
                        "level": "error",
                        "detail": (
                            f"{frame.value} 가 {int(age)}초째 그대로다 "
                            f"(간격 {span}초) — 판정이 죽은 봉을 보고 있다"
                        ),
                    }
                )

        # ② **봉은 느는데 판정이 안 도는가** (T15-4 새 항목).
        #
        # 🔴 이것이 없어서 놓쳤다. `steps` 가 0 인 것은 *"아직 봉이 안 왔다"* 와
        #    *"봉은 왔는데 판정이 안 돈다"* 를 똑같이 보이게 하는데, 후자가 실제로
        #    있었다 (전진 축 불일치) — 예외도 로그도 없었고 증상은 그 숫자 하나였다.
        #
        # ⚠️ 한 봉 차이는 정상이다 — 방금 마감된 봉을 아직 판정하기 전일 수 있다.
        behind = len(self._feed.observed(self.entry)) - self._bars_at_step
        if self.steps and behind >= STALL_BARS:
            found.append(
                {
                    "code": "judgement_stalled",
                    "level": "error",
                    "detail": (
                        f"{self.entry.value} 봉이 {behind}개 마감됐는데 판정이 안 늘었다 "
                        f"(걸음 {self.steps}) — 봉은 흐르는데 로직이 안 돈다"
                    ),
                }
            )

        # ③ **계획과 진입가가 같은 시점에서 나오는가** (T15-3).
        #
        # 🔴 `_one_step` 이 이미 막지만 화면에는 안 보인다 — 사람에게는 "판정 0 회" 로만
        #    나타나고, 그것은 정상 대기와 구별되지 않는다 (절대 규칙 #8).
        behind_price = self.price_drift()
        if behind_price:
            found.append({"code": "price_frame_behind", "level": "error", "detail": behind_price})

        # ④ 보유 중이면 계획 기하가 성립하는가.
        held = next(
            (item for item in self._session.ledger.records if item.outcome is Outcome.OPEN),
            None,
        )
        if held is not None:
            broken = geometry_fault(held)
            if broken:
                # 🔴 **무슨 일인지 이름을 붙인다** (사용자 확정 2026-08-21).
                #
                #    체결이 손절선을 넘어 들어오면 기하가 뒤집힌다. 사실이지만
                #    *"숏인데 손절이 진입 아래다"* 만으로는 **행동으로 이어지지 않고**,
                #    매 걸음 붉게 떠서 진짜 이상을 그 밑에 묻는다 (무방비 경보에서 겪었다).
                #
                #    실측 (ETH · 2026-08-21):
                #
                #      진입 2374.95  손절 2370.92   ← "진입 아래" 는 맞다
                #      표시가 2351.95 · 조건부 2370.95 걸림 · 미실현 +4.60
                #
                #    손절은 **현재가 위**에 정상으로 걸려 있었다. 뒤집힌 것은 계획이지
                #    보호가 아니다.
                #
                # ⛔ **입을 막는 것이 아니다.** 손절이 정말로 없는 경우는 바로 아래
                #    `stop_missing` 이 **error** 로 잡는다 — 위험한 절반은 거기 있다.
                #
                # ⭐ RR 통계에는 이미 안 섞인다 — 손절이 진입 반대쪽이면 `risk <= 0` 이라
                #   `realized_rr` 가 None 을 낸다.
                dead = "손절선 너머" in held.note
                found.append(
                    {
                        "code": "born_dead" if dead else "plan_geometry",
                        "level": "warn" if dead else "error",
                        "detail": (
                            f"{broken} — 체결가가 손절선을 넘어 들어왔다. 손절이 걸려 "
                            "있는지는 아래 항목이 따로 본다. 이 매매는 RR 통계에 "
                            "안 들어간다"
                        )
                        if dead
                        else broken,
                    }
                )

        # ⑤ 보유 중이면 브로커측 손절이 실제로 걸려 있는가.
        #
        # 🔴 **아직 걸어 보지도 않은 것을 무방비로 외치지 않는다** (사용자 신고 2026-08-20:
        #    *"실제 손절 주문이 발행되기 전에 바로 뜨네. 그래서 얼럿 알림이 먼저 와."*).
        #
        #    감사는 걸음과 **따로 도는 타이머**에서도 돈다. 체결로 원장에 보유가 생긴
        #    순간과 `_arm` 이 조건부를 거는 순간 사이에 끼어들면 *"포지션이 있는데 조건부
        #    0건"* 이 보인다 — **사실이지만 정상적인 무장 중**이고, 경보음까지 울렸다.
        #
        # ⚠️ **시계로 재지 않는다.** *"몇 초 지났으면"* 은 근거 없는 상수이고 느린 날에는
        #    거짓 경보가 그대로 난다. 기준은 시간이 아니라 **기회**다 — `_guard_stop` 이
        #    이 매매에 대해 한 번이라도 돌았나. 그 루프는 걸음마다 도므로 억누르는 창은
        #    한 걸음뿐이고, 진짜 무방비는 다음 걸음에 그대로 뜬다.
        if held is not None and not self._shared and isinstance(self._orders, StopAware):
            try:
                stops = await self._orders.open_stops(self.instrument)
                if not stops and self._armed_for == held.trade_id:
                    found.append(
                        {
                            "code": "stop_missing",
                            "level": "error",
                            "detail": "포지션이 있는데 조건부 손절이 0건이다 — 무방비다",
                        }
                    )
            except Exception as exc:
                found.append({"code": "stop_unreadable", "level": "warn", "detail": str(exc)[:120]})
        elif held is not None and isinstance(self._orders, StopAware):
            # ⭐ T320 — 몫마다 자기 손절(text = 몫 키)이 있는가. 한 몫의 손절이 걸려 있다고
            #    다른 몫이 지켜지는 것이 아니다. 걸 기회를 한 번 가진 몫만 센다
            #    (`_share_misses` 에 이름이 있다).
            try:
                stops = await self._orders.open_stops(self.instrument)
                texts = [str(row.get("text", "")) for row in stops]
                open_shares = [
                    item
                    for item in self._session.ledger.records
                    if item.outcome is Outcome.OPEN and item.trade_id in self._share_misses
                ]
                # T328 — 판 표식이 달라도 꼬리가 같으면 그 몫의 손절이다.
                counts = {
                    item.trade_id: sum(
                        1 for text in texts if same_share(text, self._share_stop_key(item))
                    )
                    for item in open_shares
                }
                bare = [tid for tid, n in counts.items() if n == 0]
                if bare:
                    found.append(
                        {
                            "code": "stop_missing",
                            "level": "error",
                            "detail": (
                                f"몫 {', '.join(bare)} 의 조건부 손절이 없다 — 그 몫이 무방비다"
                            ),
                        }
                    )
                dup = [f"{tid} x{n}" for tid, n in counts.items() if n > 1]
                if dup:
                    # 🔴 T328 — 같은 몫에 손절이 둘 이상(옛 판 표식 잔재). 발동 때 둘째는 무효라
                    #    무해하나 포지션이 닫힌 뒤 고아로 남아 다음 포지션을 옛 값에서 닫을 수
                    #    있다 — 다음 점검(`_guard_stop`)이 여분을 거둔다.
                    found.append(
                        {
                            "code": "stop_dup",
                            "level": "warn",
                            "detail": (
                                f"몫 {', '.join(dup)} 의 조건부 손절이 겹친다 — 여분을 거둔다"
                            ),
                        }
                    )
            except Exception as exc:
                found.append({"code": "stop_unreadable", "level": "warn", "detail": str(exc)[:120]})

        # ⑤-0 **판들의 예산 합이 계좌 안에 드는가** (사용자 신고 2026-08-21).
        #      넘으면 새 주문마다 Gate 가 `LIQUIDATE_IMMEDIATELY` 로 거절한다.
        if self.short_by is not None:
            found.append(
                {
                    "code": "underfunded",
                    "level": "error",
                    "detail": (
                        f"열린 판들의 예산 합이 계좌보다 {self.short_by} USDT 많다 — "
                        "새 진입을 막았다. 판을 줄이거나 어느 판의 예산을 낮춘다 "
                        "(어느 쪽인지는 코드가 정하지 않는다)"
                    ),
                }
            )

        # ⑤-1 **나갈 호가가 있는가** (사용자 제안 2026-08-20). `_keep_watching_book` 이
        #      5분마다 채운다 — 여기서 다시 조회하지 않는다 (감사는 30초마다 돈다).
        if self.dry is not None:
            found.append(
                {
                    "code": "book_dry",
                    # ⚠️ 보유 중이면 **error**(못 나갈 수 있다), 아니면 **warn**(못 들어갈
                    #    뿐이다). 같은 사실이라도 포지션이 있고 없고가 위험을 가른다.
                    "level": "error" if held is not None else "warn",
                    "detail": (
                        f"{self.dry['why']} — 새 진입은 막았다. "
                        + (
                            "들고 있는 것은 **던지지 않는다** (실측: 던졌으면 -420, "
                            "표시가 아래에서 기다렸더니 -74). 나갈 값은 사람이 정한다"
                            if held is not None
                            else "포지션이 없으니 지금은 손해가 없다"
                        )
                    ),
                }
            )

        # ⑥ **증거금이 바닥나 멈췄는가** (T14-2).
        #
        # 🔴 조용히 멈추면 "판정 0회" 와 구별되지 않는다 (절대 규칙 #8). 사용자가 요구한
        #    *"포지션 금액이 다 떨어지면 매매가 멈춘다"* 는 **멈춘 것을 말해야** 완성이다.
        book = self._session.ledger
        stopped = book.halted_at
        if stopped:
            found.append(
                {
                    "code": "margin_exhausted",
                    "level": "error",
                    "detail": (
                        f"매매 {stopped[:6]} 뒤로 펀드 몫을 다 잃었다(증거금 0) — 그 뒤는 안 센다"
                        if not book.refill
                        else f"매매 {stopped[:6]} 뒤로 증거금을 목표치까지 못 채웠다 — "
                        "지갑이 모자란다. 그 뒤 매매는 성적에 안 센다"
                    ),
                }
            )
        # ⑥-b **브레이커가 닿았는가** (T22). 멈춘 이유를 화면이 말한다.
        if book.tripped_at:
            found.append(
                {
                    "code": "breaker_tripped",
                    "level": "error",
                    "detail": (
                        f"매매 {book.tripped_at[:6]} 에서 고점 대비 낙폭 "
                        f"{book.max_drawdown_pct:.1f}% 가 브레이커 {book.drawdown_stop_pct}% 에 "
                        "닿아 새 진입을 멈췄다 — 사람이 보고 다시 켠다"
                    ),
                }
            )

        # ⑦ **원장이 말하는 돈과 거래소가 말하는 돈이 같은가** (T14-2).
        #
        # 🔴 원장은 **모형**이고 거래소는 **사실**이다. 둘이 갈리는 것을 예전에는 아무도
        #    몰랐다 — 실측에서 원장 1000 / 거래소 800 이었고, 그 차이만큼의 주문이
        #    거부됐다. 원장을 여기서 고치지는 않는다 (절대 규칙 #5).
        # ⭐ 능력 확인이 필요 없다 — `get_balance` 는 `BrokerAdapter` 계약에 있다.
        if book.funding is Funding.WALLET:
            try:
                account = await self._orders.get_balance()
            except Exception as exc:
                found.append(
                    {"code": "balance_unreadable", "level": "warn", "detail": str(exc)[:120]}
                )
            else:
                # 🔴 **포지션에 들어간 돈은 잃은 돈이 아니다** (2026-08-19 사고).
                #    `available` 만 보면 진입하는 순간 그만큼이 사라진 것으로 보이고,
                #    감사가 *"원장이 사실과 갈렸다"* 고 외친다 — 실측에서 29.8% 차이가
                #    났는데 잡힌 증거금 297 을 더하니 계정은 멀쩡했다.
                #
                # ⛔ 이 프로젝트가 반복하는 실수다: **옮긴 것을 잃은 것으로 센다.**
                locked = Decimal(0)
                if isinstance(self._orders, MarginAware):
                    with contextlib.suppress(Exception):
                        locked = await self._orders.account_margin()
                real = Decimal(str(account.cash)) + locked
                modelled = book.equity
                # 🔴 **판이 여럿이면 이 대조가 성립하지 않는다** (2026-08-20 ⓓ).
                #    판마다 원장이 `seed_cash = 계좌 총액` 으로 시작한다 — 즉 판이 둘이면
                #    둘 다 *"계좌 전체가 내 것"* 이라 여기고, 둘 다 갈렸다고 외친다.
                #    실제로 나온 8.8% 는 **틀린 계산이 낸 숫자**이지 사실의 차이가 아니다.
                #
                # ⇒ 나눌 근거가 없으면 **가를 수 없다고 말한다.** 조용히 넘기면 진짜
                #   갈림을 놓치고, 그대로 외치면 늘 붉어서 아무도 안 본다 — 둘 다 나쁘다.
                others = self.peers()
                # 🔴 T293 — **격리 전 원장으로는 대조하지 않는다.** 펀드를 기다리는 판(나든
                #    남이든)이
                #    있으면 합계가 N x 계좌로 부푼다 — 그것은 갈림이 아니라 아직 안 끝난 기동이다.
                #    ⚠️ 조용히 넘기지 않는다: 기다리는 동안은 `awaiting_fund` 가 말한다 (아래 ⑦-1).
                settled = self.fund_ready and self._account_settled()
                # 🔴 **합계로 대조하되, 위험한 방향만 외친다** (2026-08-30).
                #
                #    ㄱ) 판이 여럿이면 예전엔 손을 놓고 warn 만 뱉었다. 판을 여럿 띄우는
                #        것이 상시라 **대조가 한 번도 안 돌았다** — 가를 수 없는 것은
                #        *판 하나의 몫*이지 *합계*가 아니다.
                #
                #    ㄴ) 그런데 합계도 계정 총액과 **같을 이유가 없다.** 사람은 계좌의
                #        일부만 굴린다 (실측 2026-08-30: 판 6개 원장 합 1000 ·
                #        계정 총액 4956 — 이건 갈린 것이 아니라 **안 쓴 돈**이다).
                #
                # ⇒ **초과분만** 사고다. 원장이 계좌에 없는 돈을 자기 것으로 세면 그만큼의
                #   주문이 거절된다. 모자란 쪽(안 쓴 돈)은 정상이므로 입을 다문다.
                #
                # ⚠️ 이것이 옛 검사를 좁히는 것은 맞다. 대신 **더 센 검사가 따로 있다** —
                #   ⑧-0 `_pnl_audit` 이 **끝난 매매 단위로** 원장 손익과 거래소 손익을
                #   맞춰 본다. 잔액은 다 잃은 뒤에야 갈리지만 그쪽은 첫 건에서 갈린다.
                pooled = self.account_modelled() if others > 0 else modelled
                if not settled:
                    pass
                elif self.fund_member:
                    # 🔴 **펀드 판은 이 대조를 안 쓴다** (2026-10-15 · 사용자 "판 장부 합이 지갑보다
                    #    큰게 문제야?"). 펀드 판의 원장은 펀드가 처음 나눠 준 몫에서 그 종목 매매법
                    #    손익만 더하고 뺀 숫자라, 매매법 밖으로 빠진 돈(수동 매매 손익 — 1.40.2 부터
                    #    펀드 입출금 흐름)을 일부러 모른다. 실측 10-15 23:17 KST: *"판 40개 원장 합
                    #    144.30 > 계정 총액 74.09 (48.7% 초과)"* 가 6시간마다 울렸고, 늘 켜진 경보는
                    #    진짜 이상을 가린다.
                    #    "그만큼의 주문이 거절된다" 는 판이 자기 원장으로 크기를 정하던 때의
                    #    말이다 — 펀드 판은 펀드 예산(매시 지갑 총액에 앵커)으로 정하고
                    #    (`sizing_base`) 진입 직전에 거래소 가용을 본다(`_usable_equity`). 계좌
                    #    예산 검사(`check_funding`)와 같은 면제다. 단독 판은 그대로 잰다(합계에서
                    #    펀드 판을 뺀다 — API).
                    pass
                elif pooled is None:
                    found.append(
                        {
                            "code": "wallet_unattributable",
                            "level": "warn",
                            "detail": (
                                f"판이 {others + 1}개인데 합계를 못 냈다 — 원장"
                                f"({modelled:.2f})과 계정 총액({real:.2f})을 가를 수 없다"
                            ),
                        }
                    )
                elif pooled > 0 and real >= 0 and pooled - real > pooled * WALLET_DRIFT:
                    over = (pooled - real) / pooled
                    whose = (
                        f"판 {others + 1}개 원장 합 {pooled:.2f}"
                        if others > 0
                        else f"원장 {pooled:.2f}"
                    )
                    found.append(
                        {
                            "code": "wallet_drift",
                            "level": "error",
                            "detail": (
                                f"{whose} > 계정 총액 {real:.2f} ({over * 100:.1f}% 초과) — "
                                "원장이 **계좌에 없는 돈**을 자기 것으로 센다. "
                                "그만큼의 주문이 거절된다. "
                                "계정 총액 = 쓸 수 있는 돈 + 포지션에 잡힌 증거금"
                            ),
                        }
                    )

        # ⑦-1 🔴 **펀드를 기다리는 중인가** (T293). 기다리는 동안은 신규 진입이 보류된다 —
        #    그 사실이 화면에 없으면 *"신호가 났는데 왜 안 들어가지"* 에 답이 없다. 기동 직후
        #    수십 초는 정상이고(판을 전부 되살린 뒤 펀드가 붙는다), 오래 남으면 펀드 복원이
        #    실패한 것이다(`funds_pending`).
        if not self.fund_ready:
            found.append(
                {
                    "code": "awaiting_fund",
                    "level": "warn",
                    "detail": (
                        "펀드가 아직 문·예산을 안 붙였다 — 신규 진입 보류 중 (손절·청산은 돈다). "
                        "기동 직후가 아닌데 남아 있으면 펀드 복원이 실패한 것이다"
                    ),
                }
            )

        # ⑧-0 🔴 **원장이 말하는 손익과 거래소가 말하는 손익** (T20 ①).
        #
        #    지금까지 감사는 **잔액**만 봤다. 그런데 잔액은 **다 잃은 뒤에야** 갈린다 —
        #    2026-08-19 에 이 경보가 처음 뜬 것은 28건 중 20건 넘게 끝난 뒤였고,
        #    그 3시간 동안 화면은 승률 100% 를 띄우고 있었다.
        #
        #    ⇒ **끝난 매매 단위로** 잰다. 그러면 첫 건에서 갈린다:
        #
        #      1건 끝난 시점   원장 +2.3%   거래소 -3.7%   →  즉시 경보
        #
        # 🔴 T293 — **펀드를 기다리는 판은 대조하지 않는다** (⑦ 잔액 대조와 같은 문).
        #    격리 전 원장은 단독 판처럼(refill) DB 의 옛 예산에서 걷는다 — 2026-09-27 17:46 UTC
        #    재기동 2분 뒤 SOL 이 원장 -0.97(옛 예산 10.17 x -9.53%) 대 거래소 -8.32 로
        #    `pnl_drift` 를 냈고, 붙은 뒤(-6.46) 7분 만에 풀렸다. 부호까지 갈리면
        #    `accounting_ok` 가 꺼져 펀드가 멀쩡한 판을 격리한다.
        #    기다리는 동안은 `awaiting_fund` 가 말한다.
        if self.fund_ready:
            found += await self._pnl_audit()

        # ⑧ 원장과 거래소가 같은 것을 말하는가.
        # ⭐ T759 ① — 이 바퀴에서 거래소가 말한 포지션을 ⑨(청산가)가 다시 묻지 않고 그대로 쓴다.
        #    같은 순간의 같은 값이라 판정은 한 글자도 안 바뀌고, 보유 판의 `positions/<SYM>` 조회가
        #    바퀴마다 2 → 1 로 준다(2026-11-02 실측: 보유 판 84 회 / 16 분 중 절반이 이 중복).
        position_seen: dict[str, str] | None = None
        # T1180 — 그림자 판이 스스로 낸 종이 매매로 상태 파일과 갈렸으면 ⑧ · ⑨ 를 건너뛴다
        #    (`shadow_trace` · 그림자가 아니면 늘 거짓이라 예전 그대로). 갈림 연속 수도 안 센다 —
        #    세면 고아 이어받기(`_retry_adopt`)가 종이로 닫은 심은 매매를 다시 줍는다.
        shadow_split = self._shadow_skip("audit_position")
        if isinstance(self._orders, PositionAware) and not shadow_split:
            try:
                position = await self._audit_position(on_book=held is not None)
            except Exception:
                position = {}
            else:
                position_seen = position
                on_book = held is not None
                on_exchange = bool(position)
                # ⭐ 입양 거부는 streak 를 기다리지 않는다 — 거부 순간이 곧 확진이고,
                #   재시작마다 streak 가 리셋돼 화면에 못 오르던 구멍을 막는다.
                if self._adopt_refused is not None:
                    if on_exchange and not on_book:
                        found.append(
                            {
                                "code": "adopt_refused",
                                "level": "error",
                                "detail": self._adopt_refused,
                            }
                        )
                    else:
                        self._adopt_refused = None  # 정리됐다 — 발견도 걷는다
                # ⭐ 체결 직후 한 걸음은 원장이 아직 모른다 (거래소 → 우편함 → 세션 걸음). 한 번은
                #    한 번은 넘어가고 두 번 연속이면 진짜다 — 사용자 2026-08-23: 체결마다 경고.
                # ⭐ 그 판이 걸어 둔 지정가가 **봉 사이에** 채워진 것은 갈림이 아니라 반영
                #    대기다 — 30초 안에 `_absorb_between_bars` 가 옮긴다 (2026-09-06 사고).
                pending_fill = (
                    on_exchange and not on_book and self._session.waiting_trade is not None
                )
                # 🔴 T1225 — "두 번 연속" 은 **독립된 두 관측**이어야 한다(`_count_mismatch`).
                streak = self._count_mismatch(on_book != on_exchange and not pending_fill)
                if on_book != on_exchange and streak >= 2:
                    found.append(
                        {
                            "code": "ledger_mismatch",
                            "level": "error",
                            "detail": (
                                f"원장 {'보유중' if on_book else '없음'} / "
                                f"거래소 {'보유중' if on_exchange else '없음'}"
                            ),
                        }
                    )
                if self._shared and on_book and on_exchange:
                    found += await self._share_audit(abs(held_size(position)))

        # ⑨ 🔴 **거래소가 말하는 청산가 vs 우리 손절** (2026-08-30 · β 배선의 짝).
        #
        #    사용자 지적: *"테스트넷에서 청산이 나오는 경우의 수를 테스트할 수가 없다 —
        #    주가가 그렇게 빠질 수가 없는데 어떻게 청산 테스트를 하나?"* 맞다.
        #    6x 에서 청산이 나려면 16% 역행이 필요하고 그건 기다려서 볼 일이 아니다.
        #
        #    ⇒ **기다릴 필요가 없다.** 거래소가 포지션마다 청산가를 계산해 준다.
        #      첫 포지션이 열리는 순간 우리 모형이 맞는지 알 수 있다:
        #
        #        · 유지증거금이 계단식이면 거래소 청산가가 우리 계산보다 **가깝다**
        #        · β 의 전제는 "손절이 청산보다 안쪽" 인데, 거래소 청산가가 손절보다
        #          안쪽이면 그 전제가 깨진 것이고 **손절은 장식**이다 (T120 이 센 바로 그 판)
        #
        #    이것이 청산을 실제로 일으키지 않고 청산 모형을 검사하는 유일한 방법이다
        #    (`gate/trade_client.position_of` 가 같은 말을 적어 뒀다).
        held = next(
            (item for item in self._session.ledger.records if item.outcome is Outcome.OPEN),
            None,
        )
        if held is not None and isinstance(self._orders, PositionAware) and not shadow_split:
            try:
                snapshot = (
                    position_seen
                    if position_seen is not None
                    else await self._orders.position_snapshot(self.instrument)
                )
                raw_liq = str(snapshot.get("liq_price", "") or "")
                exchange_liq = Decimal(raw_liq) if raw_liq else None
            except Exception:
                exchange_liq = None
            if exchange_liq is not None and exchange_liq > 0:
                # ⭐ T320 — 청산가는 **합친 포지션 하나**의 값이다. 몫이 여럿이면 몫마다 자기 손절과
                #    댄다 — 첫 몫 손절만 보면 더 먼 손절을 둔 몫이 청산가 바깥에 있어도 모른다.
                if self._shared:
                    for item in self._session.ledger.records:
                        if item.outcome is Outcome.OPEN:
                            found += liq_findings(item, exchange_liq, share=True)
                else:
                    found += liq_findings(held, exchange_liq)
        return found

    def _count_mismatch(self, split: bool) -> int:
        """감사가 본 "원장 ≠ 거래소" 를 **독립된 관측으로만** 센다 (T1225).

        Args:
            split: 이번 감사에서 원장과 거래소가 갈렸나(반영 대기 지정가는 뺀 값).

        Returns:
            지금 연속 수(`_mismatch_streak`). 갈리지 않았으면 0 으로 되돌린다.

        Note:
            🔴 감사는 걸음 끝과 점검 루프(자물쇠 밖) 두 곳에서 돈다 — 둘이 1 초 안에 겹치면
            체결 직후의 **같은 늦은 조회**를 두 번 읽어 "두 번 연속" 이 된다(2026-12-01 SOL ·
            0.6 초 간격). 그래서 앞 관측 뒤 `MISMATCH_CONFIRM_S` 가 지나야 다음 관측으로 센다.
            그 안의 관측은 버리지도(연속을 끊지도) 세지도 않는다 — 진짜 갈림은 다음 점검(60 초)에
            그대로 센다.

            이 수가 `ledger_mismatch` 경보와 고아 이어받기(`_retry_adopt`)의 조건이다 — 둘이
            같은 정의를 쓴다.
        """
        state = self.__dict__
        if not split:
            state["_mismatch_streak"] = 0
            state.pop("_mismatch_seen_at", None)
            return 0
        streak = int(state.get("_mismatch_streak", 0))
        last = state.get("_mismatch_seen_at")
        now = time.monotonic()
        if streak == 0 or last is None or now - float(last) >= MISMATCH_CONFIRM_S:
            streak += 1
            state["_mismatch_seen_at"] = now
        state["_mismatch_streak"] = streak
        return streak

    async def _audit_position(self, *, on_book: bool) -> dict[str, str]:
        """감사가 보는 거래소 포지션 — 판들이 나눠 쓰는 계좌 전체 한 벌에서 먼저 찾는다 (T832).

        Args:
            on_book: 원장이 보유 중이라고 말하는가.

        Returns:
            거래소가 말하는 포지션. 없으면 빈 사전.

        Raises:
            Exception: 종목별 조회 실패 — 부르는 쪽(감사)이 이번 바퀴를 건너뛴다.

        Note:
            ⭐ 감사는 30 초마다 판마다 `positions/<종목>` 을 물었다 — 판이 수십 개면 대부분 "없음"
            이라는 같은 답이다. 계좌 전체 한 벌(수명 2 초)에 이미 그 답이 있다.

            🔴 **맞을 때만 믿는다.** 한 벌은 최대 2 초 낡을 수 있다. 원장과 같은 말을 하면 그대로
            쓰고, 어긋나 보이면(또는 못 읽거나 못 가리면) 예전처럼 **종목별로 새로 읽어** 그 답으로
            판정한다 — 낡은 값 때문에 `ledger_mismatch` 가 뜨는 일은 없다. 반대로 진짜 갈림이
            낡은 값에 2 초 가려질 수는 있다 — 그 경보는 원래도 두 바퀴 연속을 기다린다.

            ⛔ 대조(`reconcile`) · 손절 · 청산은 이 길을 쓰지 않는다 — 판단은 늘 새로 읽는다.
        """
        orders = cast("PositionAware", self._orders)
        if hasattr(orders, "position_from_account"):
            with contextlib.suppress(Exception):
                seen = cast(
                    "dict[str, str] | None",
                    await orders.position_from_account(self.instrument),  # type: ignore[attr-defined]
                )
                if seen is not None and bool(seen) == on_book:
                    return seen
        return await orders.position_snapshot(self.instrument)

    async def _share_audit(self, size: int) -> list[dict[str, str]]:
        """몫 합 감사(`_share_size_findings`)에 **청산을 미룬 몫**을 넣어 부른다 (T1225 발견 6).

        Args:
            size: 거래소 보유 계약 수(절댓값).

        Returns:
            발견들.

        Note:
            미룬 몫은 원장은 닫혔지만 계약이 거래소에 남아 제 손절이 지킨다(결정 2). 감사가 그
            계약을 빼고 세면 미룰 때마다 `share_size_mismatch` 로 `_share_mismatch` 를 채워 새
            진입을 막고, 그 갈림이 덮기 쪽 "원장을 못 믿는다"(발견 1)까지 켠다. 조건부 목록을 못
            읽어 미룬 몫의 계약을 모르면 이번 바퀴 합은 안 잰다(갈림을 지어내지 않는다).
        """
        parked = await self._parked_contracts()
        return self._share_size_findings(size, parked=parked)

    def _share_size_findings(self, size: int, *, parked: int | None = 0) -> list[dict[str, str]]:
        """몫 모드(T320 P4) 감사 — 거래소 계약 수와 **몫 합**이 같은가.

        Args:
            size: 거래소 보유 계약 수(절댓값).
            parked: 청산을 미룬 몫이 거래소에 아직 든 계약(`_parked_contracts`). None 이면 모른다 —
                이번 바퀴 합은 안 잰다.

        Returns:
            발견들. 대조가 못 가른 갈림(`share_mismatch`)은 바로, 합의 차이(`share_size_mismatch`)는
            두 번 연속일 때 올린다 — 체결 직후 조회가 늦게 따라오는 한 번은 갈림이 아니다(P0).

        Note:
            ⭐ 두 번 연속이면 `_share_mismatch` 를 채워 새 진입을 막는다(D2) — 주인 모를 계약은
            어느 몫 손절도 안 지킨다. 대조가 합이 맞는 것을 보면 푼다.
        """
        found: list[dict[str, str]] = []
        if self._share_mismatch:
            found.append(
                {"code": "share_mismatch", "level": "error", "detail": self._share_mismatch}
            )
        if parked is None:
            return found
        shares = [item for item in self._session.ledger.records if item.outcome is Outcome.OPEN]
        owed = sum(self._share_contracts(item) for item in shares) + parked
        unknown = [item.trade_id for item in shares if self._share_contracts(item) <= 0]
        # 🔴 T852 C9 — "두 번 연속" 을 **횟수가 아니라 시간**으로 센다. 감사는 걸음 끝과 점검
        #    루프에서 따로 돌아, 진입 직후 1 초 안에 두 번 연달아 늦은 조회를 보면 "두 번" 이
        #    채워져 거짓 오류가 뜨고 새 진입이 막혔다. 어긋남이 `ZERO_CONFIRM_SECONDS`(대조가
        #    "조회 지연인지 더 본다" 에 쓰는 같은 값) 넘게 **이어질 때** 올린다.
        at = time.monotonic()
        if size != owed or unknown:
            first = cast("float | None", self.__dict__.get("_share_size_first")) or at
            self._share_size_first = first
            self._share_size_streak = 2 if at - first >= ZERO_CONFIRM_SECONDS else 1
        else:
            self._share_size_first = None
            self._share_size_streak = 0
        if self._share_size_streak >= 2:
            detail = f"거래소 {size} 계약 · 몫 합 {owed} 계약" + (
                f" · 계약 수 모르는 몫 {', '.join(unknown)}" if unknown else ""
            )
            found.append({"code": "share_size_mismatch", "level": "error", "detail": detail})
            if not self._share_mismatch:
                self._share_mismatch = f"{detail} — 새 진입을 막았다. 사람이 정리한다"
        return found

    def _commit_pnl(self, found: list[dict[str, str]]) -> list[dict[str, str]]:
        """회계 대조 결과를 캐시하고 스로틀 시계를 지금으로 (성공 완료 시에만)."""
        self._last_pnl_at = time.monotonic()
        self._pnl_findings = found
        return found

    def _audit_window_start(self, book: Ledger) -> datetime | None:
        """회계 대조가 거래소에 물을 창의 시작 — **원장이 세는 창과 같게** (T1292).

        Args:
            book: 이 판의 원장.

        Returns:
            원장 매매 가운데 가장 이른 진입(없으면 청산) 시각 - `PNL_WINDOW_SLACK`. 재정렬
            워터마크(`audit_since`)가 더 늦으면 그것. 든 매매가 하나도 없으면 None(예전처럼 창
            없이 묻는다).

        Note:
            원장 쪽(`realized_cash - realized_anchor`)은 재기동해도 판의 첫 매매부터 다시 센다
            (앵커는 재정렬 버튼만 옮기고 저장되지 않는다). 그러니 거래소 쪽도 거기부터 받아야
            같은 매매들을 댄다.
        """
        times = [
            item.opened_at or item.closed_at
            for item in book.records
            if item.opened_at is not None or item.closed_at is not None
        ]
        stamps = [at for at in times if at is not None]
        if not stamps:
            return None
        start = min(stamps) - PNL_WINDOW_SLACK
        since = self._session.audit_since
        return max(start, since) if since is not None else start

    async def _pnl_audit(self) -> list[dict[str, str]]:
        """원장 실현 손익 vs **거래소 실현 손익** (T20 ①).

        Returns:
            어긋난 것들. 없으면 빈 목록.

        Note:
            🔴 **잔액은 다 잃은 뒤에야 갈린다.** `wallet_drift` 가 처음 외친 것은
            2026-08-19 에 28건 중 20건 넘게 끝난 뒤였고, 그 3시간 동안 화면은 승률
            100% 를 띄웠다. 끝난 매매 단위로 재면 **첫 건에서** 갈린다.

            🔴 **부호가 다르면 크기와 무관하게 경보다.** 그때 원장은 +2.255%,
            사실은 -3.725% 였다 — 퍼센트 문턱만 봤으면 초반 몇 건은 통과했을 것이다.
            *"둘 다 이겼는데 조금 다르다"* 와 *"한쪽은 이기고 한쪽은 졌다"* 는 전혀
            다른 사건이다.

            ⚠️ **갈릴 정당한 이유가 있다** — 슬리피지(원장은 봉 종가, 거래소는 실제
            체결가) · 펀딩비(무기한은 8시간마다 정산되고 원장에 없다) · 부분 체결.
            그래서 크기 차이는 넉넉히 보고 **부호**를 엄하게 본다.

            ⚠️ **귀속**: Gate 는 계약당 포지션이 하나이고 판마다 종목이 하나라 종목으로
            갈린다. 두 판이 같은 종목을 돌면 못 가르며, 그때는 **가를 수 없다고 말한다**
            — 조용히 합치면 남의 손익을 내 성적으로 읽는다.

            ⛔ **이 감사가 원장을 고치지 않는다** (절대 규칙 #5). 말하는 것까지가 일이다.

            🔴 **스로틀** (2026-09-01): `position_closes`(BINANCE `allOrders`+`income`)는
            가중치가 커서, 걸음·30초마다 부르면 한도를 초과해 IP 밴을 부른다(실측 141%).
            회계 갈림은 느리므로 `PNL_AUDIT_INTERVAL`(5분)마다만 새로 재고, 그 사이엔
            마지막 결과를 돌려준다 — 그래야 `accounting_ok` 가 유지된다. 손절·포지션
            점검은 이 스로틀 밖이라 여전히 30초다 (안전 직결 · 가중치 작음).

            🔴 **두 쪽이 같은 창을 센다** (T1292 · 2026-12-10). 원장 쪽은 판의 첫 매매부터(앵커
            뒤) 전부를 세는데, 거래소에는 창 없이 물어 **최근 30 일**만 받았다 — 30 일 넘은
            매매가 거래소 쪽에서만 빠져 거짓 `pnl_drift` 가 났다(2026-12-09 WLD · 원장 +4.49 대
            거래소 +7.58 = 빠진 첫 매매 -3.09). 부호가 갈리면 거짓 `pnl_sign_split` →
            `accounting_ok` 거짓 → 펀드가 원장 실현을 30 일치 거래소 값으로 갈아끼워 브레이크
            원장이 한 번 움직인다. 이제 원장이 세는 첫 매매(`_audit_window_start`)부터 지금까지를
            거래소에 묻는다. 어댑터가 그만큼 옛날을 다 못 준다고 밝히면(`close_history_reach`)
            묻지 않고 **"못 봄"**(`pnl_unaudited`)으로 말한다 — 반쪽을 맞대고 맞다고 하지
            않는다(규칙 #8).
        """
        found: list[dict[str, str]] = []
        if not hasattr(self._orders, "position_closes"):
            return self._commit_pnl(found)  # 조회 못 하는 어댑터 — 회계 대조 없음
        # 🔴 **종목별 위상 오프셋** (§1 · 2026-09-01) — 6종 러너가 동시에 시작하면
        #    스로틀 만료가 겹쳐 `income`+`allOrders` 를 한꺼번에 발사한다(실측 버스트).
        #    간격에 종목 해시 기반 0~90초를 더해 서로 어긋나게 한다 — 부하가 5분 창에
        #    퍼진다. 결정론 코어가 아니라 타이밍이라 규칙 #5 와 무관하다.
        phase = abs(hash(self.instrument.symbol)) % 90
        if (
            time.monotonic() - self._last_pnl_at < PNL_AUDIT_INTERVAL + phase
            and self._pnl_findings is not None
        ):
            return self._pnl_findings  # 스로틀 — 무거운 거래소 조회(allOrders·income)를 아낀다
        book = self._session.ledger
        if self._shared and any(item.outcome is Outcome.OPEN for item in book.records):
            # ⭐ T320 몫 모드 — 거래소 청산 행은 포지션이 0 이 될 때 한 줄이다(생애 단위). 몫이 남은
            #    동안 원장은 닫힌 몫의 실현을 세고 거래소는 아직 안 세므로 둘을 대면 거짓 갈림이다.
            #    **원장이 비었을 때만** 잰다 — 그때 두 쪽이 같은 생애들을 담는다. 그 사이엔 마지막
            #    결과를 둔다(`accounting_ok` 가 흔들리지 않게).
            return self._pnl_findings or []
        ours = [item for item in book.closed if item.gain_pct is not None]
        if not ours:
            return self._commit_pnl(found)
        # 🔴 T1292 — 거래소에 묻는 창 = 원장이 세는 창(판의 첫 매매 · 워터마크 뒤 ~ 지금).
        start = self._audit_window_start(book)
        now = datetime.now(UTC)
        reach = getattr(self._orders, "close_history_reach", None)
        if start is not None and isinstance(reach, timedelta) and now - start > reach:
            # 거래소가 그만큼 옛날을 다 못 준다 — 묻지 않고 "못 봄". 반쪽 실측은 지운다
            # (펀드 격리가 그 값을 원장 대신 쓰지 않게).
            self._session.verified_realized = None
            found.append(
                {
                    "code": "pnl_unaudited",
                    "level": "warn",
                    "detail": (
                        f"못 봄 — 원장이 세는 첫 매매({start:%Y-%m-%d %H:%M} UTC)가 거래소 "
                        f"청산 이력이 닿는 {reach.days}일 밖이다. 같은 창으로 못 맞대 손익 "
                        "대조를 안 했다(맞다는 뜻이 아니다)"
                    ),
                }
            )
            return self._commit_pnl(found)
        try:
            if start is None:
                raw = await self._orders.position_closes(self.instrument)  # type: ignore[attr-defined]
            else:
                raw = await self._orders.position_closes(  # type: ignore[attr-defined]
                    self.instrument, since=start, until=now
                )
            closes = cast("list[dict[str, str]]", raw)
        except Exception as exc:
            # ⚠️ 조회 실패는 **스로틀·캐시하지 않는다** — 일시적일 수 있으니 다음 걸음에
            #    다시 시도한다. 캐시하면 5분간 옛 회계를 붙들거나 갈림을 지운다.
            return [{"code": "closes_unreadable", "level": "warn", "detail": str(exc)[:120]}]
        # ⚠️ 판이 뜨기 전의 청산은 남의 것이다 — **첫 매매 시각**으로 자른다.
        #    원장에 판 시작 시각이 없어서 이것이 가장 가까운 경계다.
        # 🔴 **내 판 표식 + 소유권 창으로 귀속한다** (벽돌 3·4 · 2026-09-01) — 재사용된
        #    한 계정에 쌓인 남의 런·잔재 청산을 뺀다. 무태그 강제청산은 **내가 그 계약을
        #    들고 있던 창 안**이면 내 것으로 센다 (선물은 계약당 포지션 하나).
        intervals: list[tuple[float, float]] = []
        for item in book.records:
            if item.opened_at is None:
                continue
            end = item.closed_at.timestamp() if item.closed_at else float("inf")
            intervals.append((item.opened_at.timestamp(), end))
        # 🔴 재정렬 워터마크 — 이 시각 이전 청산은 감사에서 버린다 (resync).
        since = self._session.audit_since.timestamp() if self._session.audit_since else 0.0
        theirs, counted, liq = attribute_closes(
            closes, run_tag(self._run_key), intervals, since=since
        )
        if not counted:
            return self._commit_pnl(found)
        # 🔴 **귀속된 실측 실현손익을 세션에 남긴다** (벽돌 3 write · 2026-09-01). 원장이
        #    거래소와 갈리면 펀드 격리가 원장 허구 대신 이 값을 쓴다 — 재시작하며 이미
        #    갈린 채로 떠도 허구가 아니라 실측을 반영한다.
        self._session.verified_realized = theirs
        # 🔴 **지금 증거금으로 과거를 곱하면 안 된다** (2026-08-20 ⓓ). 예전에는
        #    `sizing_base x 손익률 합` 으로 셌는데, 증거금은 매매마다 달라진다 — 벌면
        #    커지고 청산나면 금고에서 채워진다. 그래서 오래 돈 판일수록 원장 쪽이
        #    부풀었고, `원장 +94.26 vs 거래소 -10.19` 라는 **부호까지 틀린** 대조를 냈다.
        #
        # ⇒ 원장이 굴러가는 그 자리에서 **그때의 증거금으로** 센 값을 쓴다.
        # 🔴 **재정렬 이후 실현**만 원장 쪽으로 센다 — 앵커 이전 fiction 은 뺀다.
        mine = book.realized_cash - self._session.realized_anchor
        # ⚠️ 내 창 안의 무태그 청산(=내 강제청산/수동청산)이 있으면 사실을 남긴다 —
        #    원장이 그걸 놓쳤으면 아래 부호 대조가 그것을 짚어 준다.
        tail = f" · 내 강제/수동청산 {liq}건 포함" if liq else ""
        if (mine > 0) != (theirs > 0) and (abs(mine) > 0 or abs(theirs) > 0):
            found.append(
                {
                    "code": "pnl_sign_split",
                    "level": "error",
                    "detail": (
                        f"🔴 원장 {mine:+.2f} vs 거래소(내 판) {theirs:+.2f} — **부호가 "
                        f"다르다**. 끝난 매매 {len(ours)}건 / 내 청산 {counted}건{tail}. "
                        "회계가 틀렸다는 뜻이므로 판정을 믿으면 안 된다"
                    ),
                }
            )
        elif abs(theirs) > 0 and abs(mine - theirs) / max(abs(theirs), Decimal(1)) > PNL_DRIFT:
            found.append(
                {
                    "code": "pnl_drift",
                    "level": "warn",
                    "detail": (
                        f"원장 {mine:+.2f} vs 거래소 {theirs:+.2f} — 슬리피지·펀딩비로 "
                        f"설명되는 범위를 넘었다 (끝난 매매 {len(ours)}건)"
                    ),
                }
            )
        return self._commit_pnl(found)

    async def probe(self) -> dict[str, object]:
        """**거래소에 직접 물어** 봉이 실시간으로 흐르는지 본다.

        Returns:
            `{exchange_latest, feed_cursor, lag_seconds, frame_seconds, verdict, streaming}`.

        Note:
            🔴 **`running` 만으로는 살아 있는지 알 수 없다.** 그것은 *"루프가 안 죽었다"*
            일 뿐이고, 웹소켓이 조용히 끊겨도 태스크는 멀쩡히 대기한다. 실제로 겪은
            사고가 그 모습이었다 — 예외도 로그도 없이 40분간 아무 일이 없었다.

            ⇒ 그래서 **REST 로 따로 물어** 거래소의 최신 봉과 급전의 커서를 비교한다.
              둘이 한 봉 이상 벌어지면 스트림이 뒤처진 것이다.

            ⚠️ 판정에 쓰지 않는다 — 점검이다. 여기서 받은 봉을 급전에 넣으면 사람이
              버튼을 누른 시각이 원장에 섞여 결정론이 깨진다 (절대 규칙 #5).
        """
        span = timedelta(seconds=interval_seconds(self.entry))
        now = datetime.now(UTC)
        rows = await self._quotes.get_candles(self.instrument, self.entry, now - span * 5, now)
        latest = rows[-1].ts if rows else None
        cursor = self._feed.cursor
        frame_seconds = interval_seconds(self.entry)
        lag = None if latest is None else (latest - cursor).total_seconds()
        if latest is None:
            verdict = "거래소가 봉을 안 준다 — 조회 자체가 실패다"
        elif lag is not None and lag <= 0:
            verdict = "최신이다 — 급전이 거래소를 따라잡았다"
        elif lag is not None and lag < frame_seconds:
            verdict = "진행 중 봉 하나 차이 — 정상이다 (마감을 기다린다)"
        else:
            verdict = "🔴 한 봉 이상 뒤처졌다 — 스트림이 끊겼을 수 있다"
        # 🔴 **화면이 실제로 가진 마지막 봉을 따로 낸다** (사용자 신고 2026-08-18:
        #    깜빡임이 안 나온다).
        #
        #    원인: `exchange_latest` 는 거래소의 **진행 중 봉**이고, 급전은 진행 중 봉을
        #    버린다(마감된 것만 넣는다). 그래서 그 ts 는 차트에 **없는 봉**을 가리켰고,
        #    화면은 맞는 봉을 못 찾아 아무것도 안 그렸다 — 정상 상태였는데도 그랬다.
        #
        # ⇒ 깜빡일 대상은 **차트가 가진 마지막 봉**이다. 거래소 최신 봉은 지연 판정용으로
        #   그대로 남긴다 (둘은 다른 질문에 답한다).
        drawn = self._feed.judged(self.entry)
        last_drawn = drawn[-1].ts if drawn else None
        return {
            "exchange_latest": None if latest is None else latest.isoformat(),
            "chart_latest": None if last_drawn is None else last_drawn.isoformat(),
            "feed_cursor": cursor.isoformat(),
            "lag_seconds": lag,
            "frame_seconds": frame_seconds,
            "frame": self.entry.value,
            "verdict": verdict,
            "streaming": bool(rows) and lag is not None and lag < frame_seconds,
            "probed_at": now.isoformat(),
        }

    async def _heal(self) -> None:
        """봉 구멍을 REST 로 메운다.

        Note:
            🔴 **구멍을 두고 판정하지 않는다.** 빈 봉은 "거래가 없었다" 와 구별되지 않고,
            그 상태의 ATR·MA 는 조용히 틀린다.

            ⚠️ 커서는 안 움직인다 (`LiveFeed.backfill`). 과거를 채우는 일이다.
        """
        span = timedelta(seconds=interval_seconds(self.entry))
        end = self._feed.cursor
        start = end - span * SEED_BARS
        rows = await self._quotes.get_candles(self.instrument, self.entry, start, end)
        added = self._feed.backfill(self.entry, rows)
        self.backfilled += added
        self._log.warning(
            "live_runner_healed",
            payload={
                "added": added,
                "gaps_left": self._feed.gaps,
                "backfilled_total": self.backfilled,
            },
        )

    def _shadow_inherited(self) -> set[str]:
        """그림자 판(T1180)이 **물려받은** 보유 — 심은 열린 매매(되살린 기록) · 입양 기록.

        Returns:
            매매 id 들. 그림자가 스스로 낸 진입(종이 진입)은 여기 없다.
        """
        revived: frozenset[str] = getattr(self, "_revived_open", frozenset())
        placed: dict[str, dict[str, str]] = getattr(self, "placed", {})
        return set(revived) | {k for k, v in placed.items() if v.get("status") == "adopted"}

    def shadow_trace(self) -> str:
        """그림자 판의 원장이 **스스로 낸 종이 매매**로 상태 파일과 일부러 갈렸나 (T1180).

        Returns:
            갈렸으면 까닭(`paper_entry:<매매 id>` · `paper_exit:<매매 id>`), 아니면 빈 문자열.
            🔴 그림자가 아니면(실계좌 · 배율 못 맞춘 비상 관찰 전용) **언제나 빈 문자열**이다 —
            이 값을 보는 대조 · 감사 · 고아 이어받기는 그때 예전과 한 글자도 다르지 않다.

        Note:
            그림자의 "거래소" 는 심은 실계좌 스냅샷(상태 파일)이라 그림자가 낸 진입 · 청산을
            모른다. 그 뒤의 원장 ≠ 거래소 는 결함이 아니라 관찰 전용의 흔적이다. 대조 · 감사가
            그것을 유령 · 고아로 읽으면 가짜 오류가 쌓이고(12-07 둘째 실행 104 건) 대조가 그 종목
            진입을 막으며, 고아 이어받기는 종이로 닫은 심은 매매를 다시 주워 실계좌와 다른 보유가
            된다. 종이 매매가 없는 판은 그대로 대조한다 — 심은 매매가 스냅샷과 같은지 보는 눈이다.
        """
        if not getattr(self, "shadow", False):
            return ""
        inherited = self._shadow_inherited()
        for item in self._session.ledger.records:
            if item.outcome is Outcome.OPEN and item.trade_id not in inherited:
                return f"paper_entry:{item.trade_id}"
            if item.trade_id in inherited and item.outcome is not Outcome.OPEN:
                return f"paper_exit:{item.trade_id}"
        return ""

    def _shadow_skip(self, where: str) -> bool:
        """그림자 흔적이 있으면 이 대조 단계를 건너뛴다 — 건너뛴 사실은 까닭마다 한 번 남긴다.

        Args:
            where: 건너뛴 단계 이름(`reconcile` · `audit_position` · `retry_adopt`).

        Returns:
            건너뛰면 참. 그림자가 아니면 언제나 거짓(`shadow_trace`).
        """
        trace = self.shadow_trace()
        if not trace:
            return False
        noted = self.__dict__.setdefault("_shadow_skipped", set())
        if (where, trace) not in noted:
            noted.add((where, trace))
            self._log.info(
                "shadow_trace_skipped",
                payload={
                    "where": where,
                    "trace": trace,
                    "note": "그림자가 낸 종이 매매라 상태 파일(실계좌 스냅샷)과 다르다 — "
                    "대조 · 감사 · 이어받기를 건너뛴다(결함 아님)",
                },
            )
        return True

    def _note_shadow_entries(self) -> None:
        """그림자 판(T1180)이 **냈을** 진입 · 청산을 한 번씩 사건으로 남긴다 — 주문은 안 낸다.

        Note:
            맞대기 보고(`scripts/ops/shadow_report.py`)가 같은 판정 봉의 실계좌 진입 · 청산
            (`trades.tsv`)과 견준다. 값은 원장 기록 그대로 옮긴다(바꾸지 않는다 · 절대
            규칙 #4). 청산은 심은 매매(실계좌와 같은 매매 id)든 종이 진입이든 원장이 닫으면
            남긴다 — 심은 매매의 보유 봉 수가 실계좌와 같은지 보는 증거다.
        """
        noted = self.__dict__.setdefault("_shadow_noted", set())
        exits = self.__dict__.setdefault("_shadow_exits", set())
        # 이어받은 보유(되살린 기록 `_revived_open` · 입양 기록 `placed[..].status == adopted`)는
        # 그림자가 낸 진입이 아니다(첫 실전 12-05: BTC 입양이 냈을 진입으로 섞임).
        inherited = self._shadow_inherited()
        for item in self._session.ledger.records:
            if item.closed_at is not None and item.trade_id not in exits:
                if item.trade_id in inherited or item.trade_id in noted:
                    exits.add(item.trade_id)
                    self._log.info(
                        "shadow_paper_exit",
                        payload={
                            "trade_id": item.trade_id,
                            "leg": item.playbook,
                            "inherited": item.trade_id in inherited,
                            "placed_at": item.placed_at.isoformat(),
                            "closed_at": item.closed_at.isoformat(),
                            "outcome": str(getattr(item.outcome, "value", item.outcome)),
                            "exit": None if item.exit_price is None else str(item.exit_price),
                            "note": "그림자 판 — 청산 주문은 안 냈다",
                        },
                    )
                continue
            if item.outcome is not Outcome.OPEN or item.trade_id in noted:
                continue
            if item.trade_id in inherited:
                noted.add(item.trade_id)
                continue
            noted.add(item.trade_id)
            self._log.info(
                "shadow_paper_entry",
                payload={
                    "trade_id": item.trade_id,
                    "leg": item.playbook,
                    "direction": str(getattr(item.direction, "value", item.direction)),
                    "placed_at": item.placed_at.isoformat(),
                    "entry": str(item.entry),
                    "stop": str(item.planned_stop),
                    "target": str(item.planned_target),
                    "note": "그림자 판 — 주문은 안 냈다",
                },
            )

    async def _place(self) -> None:
        """새로 생긴 계획을 주문으로 보낸다.

        Note:
            ⭐ **스냅샷이 아니라 원장을 본다.** 무엇을 주문할지의 근거는 원장이고,
            스냅샷은 그 순간의 화면이다 — 스냅샷을 보면 원장에 안 남은 것을 주문하거나
            원장에 남은 것을 놓칠 수 있다.

            🔴 **여기서 값을 바꾸지 않는다.** 손절·익절·수량의 SSoT 는 원장·RiskManager
            이고 집행은 값을 바꿀 권한이 없다 (절대 규칙 #4). 러너는 **옮기기만** 한다 —
            수량 계산조차 `order_mapping` 이 하고 이 함수는 그 결과를 보낸다.

            🔴 **진입 → 익절 순서다.** 익절을 먼저 보내면 없는 포지션을 줄이려 해서
            `reduce_only` 가 거부한다. 그리고 진입이 실패하면 익절을 **아예 안 보낸다** —
            보내면 반대 포지션이 열린다.

            🔴 **손절은 안 보낸다.** `CONDITIONAL_ORDERS` 를 능력표에 안 넣었으므로
            브로커측 스탑이 없고, 발동은 세션이 감시해 `_settle` 에서 처리한다.
            ⚠️ 그래서 **서버가 죽으면 손절이 안 걸린다** — 지금 구조의 가장 큰 구멍이고
            페이크머니 구간에 메워야 한다 (spec §7 · §12.6).

            ⚠️ **재시도하지 않는다.** 실패는 로그에 남기고 넘어간다. 재시도는
            `find_order` 로 체결 여부를 먼저 확인해야 하고(절대 규칙 #6), 그 경로를
            여기에 두면 "확인 없이 다시 보내는" 코드가 언젠가 생긴다.
        """
        if self.observe_only:
            # ⛔ 관찰 전용이다 — 주문 경로를 통째로 건너뛴다.
            # 🔴 T1180 — 그림자 판은 "냈을 진입" 을 사건으로 남긴다(맞대기 보고가 실계좌
            #    진입과 견준다).
            if self.shadow:
                self._note_shadow_entries()
            return
        # T293 — 펀드가 붙었으면, 기다리느라 미뤄 둔 겹침 검사를 이제 맞는 분모로 잰다.
        await self._recheck_stacked()
        # 🔴 **끝난 기록은 주문이 아니다** (사용자 신고 2026-08-20). `_sent` 는 러너가
        #    뜰 때 **빈 집합**이고 원장은 저장소에서 통째로 되살아난다 — 그래서 재시작
        #    할 때마다 **이미 닫힌 매매 전부**가 "아직 안 보낸 것" 으로 보였다. 실측:
        #
        #      live14ee7408  failures 10 · placed 10건 전부 contracts 0
        #      그 10건은 14:30~17:09 에 손절·익절로 **닫힌 매매**였다
        #
        #    이번엔 `entry_fills` 가 차 있어 `_protect`(읽기만) 로 빠져 무해했지만,
        #    시장가 판(0.1·0.4)이었으면 **몇 시간 전에 닫힌 매매 10건을 다시 열었다.**
        #
        # ⭐ 보유 중인 기록은 그대로 통과한다 — 재시작 뒤 손절·익절을 다시 거는 길이
        #   그것이고, 그 경로가 없으면 되찾은 포지션이 무방비가 된다.
        fresh = [
            item
            for item in self._session.ledger.records
            if item.trade_id not in self._sent
            and item.opened_at is not None
            and item.outcome is Outcome.OPEN
        ]
        if not fresh:
            return
        try:
            spec = await self._contract_spec()
        except Exception as exc:
            # 🔴 T852 A6 — 명세를 못 읽으면 이 걸음엔 못 보낸다. 예전에는 예외가 걸음을 끊고
            #    그 기록이 `_sent` 밖에 남아, **다음 걸음(한 봉 뒤)에 묵은 계획이 시장가로**
            #    나갔다(다른 값으로 들어감). 주문은 안 나갔으니 원장에서 거둔다.
            for record in fresh:
                self._sent.add(record.trade_id)
                if not (record.entry_fills or record.trade_id in self._revived_open):
                    self._void_entry(record, f"계약 명세를 못 읽었다: {exc}")
            raise
        for record in fresh:
            self._sent.add(record.trade_id)
            protecting = bool(record.entry_fills or record.trade_id in self._revived_open)
            try:
                # 🔴 **지정가로 이미 샀으면 다시 사지 않는다** (2026-08-20 사고 ⓐ).
                #    `entry_fills` 는 거래소가 채웠다고 알려 온 조각들이다 — 그것이
                #    있다는 것은 **포지션이 이미 열려 있다**는 뜻이고, 여기서 시장가를
                #    또 내면 계획의 두 배가 열린다.
                #
                #    실제로 그렇게 돌았다: 0.51(지정가 판)의 로그에 시장가 경로에만
                #    있는 `live_runner_sizing`·`geometry_blocked` 가 찍혔고, 40초마다
                #    진입 → 기하 차단 → 손절 실패 → panic_close 가 반복됐다.
                if record.entry_fills or record.trade_id in self._revived_open:
                    # 🔴 지정가로 이미 샀거나(위) **되살아난 보유 기록**(2026-08-25 재전송
                    #    사고)이면 진입을 다시 내지 않는다 — 포지션은 이미 거래소에 있고,
                    #    여기서 또 사면 원장 몰래 계약이 쌓인다 (실측 BTC 67→333).
                    await self._protect(record)
                else:
                    # T992 — 같은 마감에 여러 판이 같은 가용 증거금을 읽고 다 큰 크기로 내지 않게
                    #   계좌마다 한 줄로 보낸다(뒤 판은 줄여서 들거나 양보를 묻는다).
                    await serialized_entry(
                        self.instrument.market.value,
                        lambda record=record: self._send(record, spec),
                        on_timeout=lambda record=record: self._log.warning(
                            "live_entry_lock_timeout",
                            payload={
                                "trade_id": record.trade_id,
                                "wait_s": ENTRY_LOCK_WAIT_S,
                                "note": "진입 줄에서 차례가 안 와 줄 없이 보낸다",
                            },
                        ),
                    )
            except Exception as exc:
                # ⛔ 삼키지 않고 남긴다. 주문이 안 나간 채로 원장만 진입한 상태이므로
                #    사람이 봐야 한다 (절대 규칙 #8).
                self.failures += 1
                self.last_error = f"주문: {exc}"[:200]
                was = str(self.placed.get(record.trade_id, {}).get("status", ""))
                # 🔴 **화면이 볼 수 있게 남긴다.** 로그에만 두면 아무도 안 본다 —
                #    밤새 익절이 세 번 거절됐는데 아침에야 알았다 (2026-08-18).
                self.placed[record.trade_id] = {
                    "status": "rejected",
                    "order_id": "",
                    "contracts": "0",
                    "error": str(exc)[:180],
                }
                # 🔴 T852 A1 · A5 — 진입이 **어디까지 갔는지**로 가른다. 예전에는 셋 다 원장을
                #    "보유 중" 으로 남겨, 대조가 20 초 뒤 남의 매매 체결가로 닫아 가짜 손익을
                #    만들었다(하루 손절 정지 · 연속 손절 축소 · 펀드 장부가 그 줄을 셌다).
                if not protecting:
                    code = getattr(exc, "status_code", None)
                    if was == "":
                        # "보낸다" 표시(`sending`)도 하기 전에 터졌다 — 주문은 안 나갔다.
                        self._void_entry(record, f"보내기 전에 실패: {exc}")
                    elif (
                        was == "sending"
                        and isinstance(code, int)
                        and HTTP_CLIENT_ERROR <= code < HTTP_SERVER_ERROR
                    ):
                        # 거래소가 분명히 거절했다(증거금 부족 · 한도 · 요청 한도) — 안 나갔다.
                        self._void_entry(record, f"거래소가 거절: {exc}")
                    else:
                        # ① 보냈는지 모른다(시간 초과 · 5xx) ② 🔴 **응답까지 받은 뒤**(체결
                        # 상태가 적힌 뒤) 그다음 단계에서 터졌다 — 둘 다 포지션이 거래소에 있을
                        # 수 있다. 절대 거두지 않고, 거래소 기록으로 가를 때까지 열어 둔다
                        # (`_resolve_unknown_entries` 가 계약 수 · 평단을 붙이고 손절이 뒤따른다).
                        self.placed[record.trade_id]["status"] = "unknown"
                        self._entry_unknown_map()[record.trade_id] = time.monotonic()
                self._log.error(
                    "live_runner_order_failed",
                    payload={
                        "trade_id": record.trade_id,
                        "error": f"{type(exc).__name__}: {exc}",
                        "note": "주문이 거절됐다 — **어느 다리인지 `text` 로 갈린다** "
                        "(entry=진입 · take_profit=익절 · stop=손절). 진입이 성공한 뒤 "
                        "익절만 거절되면 포지션은 열려 있고 익절이 없는 상태다",
                    },
                )

    def _void_conflicting_entries(
        self, back: Sequence[TradeRecord], *, reverting: bool = True
    ) -> None:
        """보유로 되돌릴 몫과 **같이 못 드는 새 진입**을 먼저 거둔다 (T852 S1 · S3).

        Args:
            back: 이 걸음에 닫으려다 거래소에서 못 닫은 몫들(판정 전 기록).
            reverting: 목표 청산인 몫을 보유로 되돌릴 것인가. 거짓이면(일부만 체결돼 다시 닫기
                줄에 선 몫 — 되돌리지 않는다) 같은 다리 규칙은 안 걸고 반대 방향 규칙만 건다.

        Note:
            세션은 그 몫이 닫혔다고 보고 같은 걸음에 새 진입을 원장에 적었을 수 있다. 그런데
            거래소 청산이 실패해 그 몫을 보유로 되돌리면(목표 청산만), 다음 둘은 같이 못 든다:

            - **같은 다리**의 새 진입 — 세션은 다리마다 보유 한 칸이라, 되돌린 몫이 그 칸의 새
              진입을 덮어쓴다(새 진입은 원장엔 열려 있는데 세션은 모르는 몫이 된다).
            - **반대 방향**의 새 진입 — 한 방향 포지션이라 그 주문이 되돌린 몫을 상쇄한다.

            닫기를 먼저 옮기므로(S1) 새 진입은 아직 안 보냈다 — 주문 없이 원장만 거둔다. 닫기가
            실패하지 않았으면 아무것도 안 한다.

            🔴 **반대 방향은 못 닫은 몫 전부를 본다**(목표 청산만이 아니다 · 배포 전 검토에서 찾음).
            시간 · 신호 청산이 거래소에서 실패하면 그 몫은 원장에서는 닫힌 채 "다시 닫기 줄" 에
            서는데, 그 계약은 아직 거래소에 있다. 같은 걸음의 반대 방향 진입(줄이기 전용이
            아니다)이 그대로 나가면 그 계약을 상쇄하고, 다시 닫기가 또 팔아 **원장과 거래소가
            반대 방향으로 굳는다**(새 진입의 손절은 그 포지션을 못 지킨다). 같은 다리 규칙은
            보유로 되돌리는 몫(목표 청산)에만 걸린다 — 안 되돌리면 그 칸은 새 진입의 것이다.
        """
        # 이 걸음에 세션이 닫은 몫만 본다(원장에서 더는 열려 있지 않은 것) — 닫기 단계가 통째로
        # 던지면 `back` 에 이 걸음에 안 닫은 몫도 섞여 온다.
        closing = [item for item in back if self._ledger_record(item).outcome is not Outcome.OPEN]
        if not closing:
            return
        legs = {
            item.playbook
            for item in closing
            if reverting and self._ledger_record(item).outcome is Outcome.TAKE_PROFIT
        }
        sides = {item.direction for item in closing}
        for record in list(self._session.ledger.records):
            if (
                record.outcome is not Outcome.OPEN
                or record.trade_id in self._sent
                or record.trade_id in self._revived_open
                or record.entry_fills
                or self._share_contracts(record) > 0
            ):
                continue
            if record.playbook in legs or record.direction not in sides:
                self._sent.add(record.trade_id)
                self._void_entry(
                    record,
                    "같은 걸음에 닫으려던 몫을 거래소에서 못 닫아 보유로 되돌렸다 — 같이 못 든다",
                )

    def _entry_unknown_map(self) -> dict[str, float]:
        """보냈는지 모르는 진입(응답 유실) → 보낸 monotonic 시각 (T852 A5) — 더블에도 있게."""
        return cast("dict[str, float]", self.__dict__.setdefault("_entry_unknown", {}))

    def _void_entry(self, record: TradeRecord, why: str) -> bool:
        """거래소에 **안 나간 것이 확실한** 진입을 원장에서 거둔다 (T852 A1 · D4).

        Args:
            record: 방금 원장에 적힌 진입 기록.
            why: 거두는 까닭(로그 · 화면).

        Returns:
            거뒀으면 참. 이미 닫혔거나 체결 증거가 있으면 거짓(안 건드린다).

        Note:
            🔴 주문이 거절 · 미체결 · 전송 전 실패로 끝났는데 원장이 "보유 중" 이면, 거래소 0 을 본
            대조가 20 초 뒤 **가장 최근 청산 쪽 체결**(앞 매매의 것)로 그 기록을 닫는다 — 있지도
            않은 매매의 손익이 원장에 실려 하루 손절 정지 · 연속 손절 크기 축소 · 펀드 장부로
            번진다. 닫을 체결이 없으면 영영 열린 채 자리를 차지하고(다른 종목 진입까지 막음),
            몫 판에서는 "계약 수 모르는 몫" 이 돼 그 종목의 손절 걸기 · 새 몫 진입을 막는다.

            `_skip_unfillable`(T286)과 같은 처리다 — `CANCELLED` 로 닫고 세션의 그 몫을 놓는다.
            손절로 적지 않는다(없던 손실을 세지 않는다).

            ⛔ 체결 증거(계약 수 · 지정가 체결 조각)가 있는 기록은 거두지 않는다 — 실제 포지션의
            원장을 지우면 손절 관리가 끊긴다.
        """
        live = next(
            (item for item in self._session.ledger.records if item.trade_id == record.trade_id),
            None,
        )
        if live is None or live.outcome is not Outcome.OPEN:
            return False
        if self._share_contracts(live) > 0 or live.entry_fills:
            return False
        self._log.error(
            "live_runner_entry_voided",
            payload={
                "trade_id": live.trade_id,
                "playbook": live.playbook,
                "why": why[:200],
                "note": "주문이 거래소에 안 나갔다 — 원장을 거둔다(취소 · 손익 0). "
                "매매법이 정한 진입 하나를 놓쳤다",
            },
        )
        self.placed[live.trade_id] = {
            "status": "voided",
            "order_id": "",
            "contracts": "0",
            "error": why[:180],
        }
        self._session.ledger.replace(
            live.closed(at=live.placed_at, price=live.entry, outcome=Outcome.CANCELLED)
        )
        self._entry_unknown_map().pop(live.trade_id, None)
        if self._shared:
            self._session.release(leg=live.playbook)
        else:
            self._session.release()
        return True

    async def _resolve_unknown_entries(self) -> None:
        """보냈는지 모르는 진입을 **거래소 기록으로** 가른다 (T852 A5 · 규칙 #6).

        Note:
            응답을 못 받은 진입(시간 초과 · 5xx)은 체결됐을 수도 안 나갔을 수도 있다. 다시 보내지
            않고 묻는다:

            - 이 매매 이름의 진입(`-en-`) 체결이 끝난 주문 목록에 있다 → 계약 수 · 평단을 원장에
              붙인다(정상 진입과 같은 `_record_filled_exposure`). 손절 · 익절 지정가는 뒤따르는
              `_guard_stop` · `_ensure_share_targets` 가 건다.
            - 목록에 없고, 보낸 지 `SHARE_FRESH_S` 가 지났고, 거래소 포지션이 다른 몫 합을 넘지
              않는다(이 진입 몫이 거래소에 없다) → 안 나간 것으로 보고 거둔다(`_void_entry`).
            - 그 밖(못 읽음 · 아직 이름 · 포지션에 주인 없는 계약이 있음) → 그대로 두고 다음에
              다시 묻는다. 감사가 갈린 상태를 알린다.
        """
        unknown = self._entry_unknown_map()
        if not unknown or self.observe_only:
            return
        if not hasattr(self._orders, "recent_orders") or not isinstance(
            self._orders, PositionAware
        ):
            return
        records = {item.trade_id: item for item in self._session.ledger.records}
        for trade_id, sent_at in list(unknown.items()):
            live = records.get(trade_id)
            if live is None or live.outcome is not Outcome.OPEN or self._share_contracts(live) > 0:
                unknown.pop(trade_id, None)
                continue
            try:
                rows = await self._recent_rows(fresh=True)
                spec = await self._contract_spec()
                held = abs(held_size(await self._orders.position_snapshot(self.instrument)))
            except Exception as exc:
                self._log.warning(
                    "live_entry_unknown_unreadable",
                    payload={"trade_id": trade_id, "error": str(exc)[:140]},
                )
                return
            mine = [
                row
                for row in rows
                if self._names_mine(str(row.get("text", "")), live, "en") and row.get("fill_price")
            ]
            got = 0
            for row in mine:
                with contextlib.suppress(Exception):
                    got += abs(int(str(row.get("size") or 0))) - abs(int(str(row.get("left") or 0)))
            if got > 0:
                price: Decimal | None = None
                with contextlib.suppress(Exception):
                    price = Decimal(str(mine[0]["fill_price"]))
                filled = SimpleNamespace(filled_quantity=Decimal(got), average_price=price)
                await self._record_filled_exposure(
                    live, cast("OrderResult", filled), Decimal(str(spec["quanto_multiplier"]))
                )
                self.placed[trade_id] = {
                    "status": "filled",
                    "order_id": str(mine[0].get("id", "")),
                    "contracts": str(got),
                }
                self._log.warning(
                    "live_entry_unknown_filled",
                    payload={
                        "trade_id": trade_id,
                        "contracts": got,
                        "note": "응답은 못 받았지만 체결됐다 — 거래소 기록으로 원장에 붙였다",
                    },
                )
                unknown.pop(trade_id, None)
                continue
            if time.monotonic() - sent_at < SHARE_FRESH_S:
                continue  # 끝난 주문 목록이 아직 안 따라왔을 수 있다
            others = sum(
                self._share_contracts(item)
                for item in records.values()
                if item.outcome is Outcome.OPEN and item.trade_id != trade_id
            )
            if held <= others:
                self._void_entry(live, "응답을 못 받았고 거래소 기록 · 포지션에도 없다")
                records = {item.trade_id: item for item in self._session.ledger.records}

    def _skip_unfillable(
        self, record: TradeRecord, equity: Decimal, multiplier: Decimal, size_min: int
    ) -> None:
        """계약을 못 만드는 진입을 **원장에서 거둔다** (T286 · 2026-09-19).

        Args:
            record: 방금 원장에 적힌 진입 기록.
            equity: 이 자리에 쓰려던 증거금.
            multiplier: 계약 승수.
            size_min: 거래소 최소 계약 수.

        Note:
            🔴 **`CANCELLED` 로 닫는다** — 원장의 뜻 그대로 *"체결 전에 계획이 사라져 주문을
            거뒀다"* 다. 손절로 적으면 승률·손익이 없던 손실을 세고, `OPEN` 으로 두면 거래소에
            없는 포지션이 원장에 남아 자가 점검이 고아로 올린다.

            ⚠️ **조용히 넘기지 않는다** (규칙 #8). 이것은 *"자본이 그 종목의 계약 하나도 못 산다"*
            는 뜻이고, 자주 나면 자리 수를 줄이거나 자본을 키워야 한다는 신호다. 화면(`placed`)과
            로그 양쪽에 남긴다 — 다만 **주문 거절이 아니므로** `failures` 는 올리지 않는다.
        """
        per = record.entry * multiplier
        self._log.warning(
            "live_runner_unfillable",
            payload={
                "trade_id": record.trade_id,
                "symbol": self._session.instrument.symbol,
                "equity": str(equity),
                "leverage": str(record.leverage),
                "contract_notional": str(per),
                "size_min": size_min,
                "note": "계약 1개를 못 산다 — 원장을 거둔다(주문은 안 나갔다). "
                "자리 예산 < 계약 하나의 명목이면 자본을 키우거나 자리를 줄여야 한다",
            },
        )
        self.placed[record.trade_id] = {
            "status": "unfillable",
            "order_id": "",
            "contracts": "0",
            "error": f"계약 1개의 명목 {per} 가 자리 예산 {equity} x {record.leverage}배 보다 크다",
        }
        self._session.ledger.replace(
            record.closed(at=record.placed_at, price=record.entry, outcome=Outcome.CANCELLED)
        )
        # 세션의 "보유 중" 표시도 놓는다 — 안 놓으면 자리가 영원히 잡혀 다음 신호를 못 받는다.
        # ⭐ T320 몫 모드는 **그 몫만** 놓는다 — 통째로 놓으면 다른 다리 몫까지 세션이 잊는다.
        if self._shared:
            self._session.release(leg=record.playbook)
        else:
            self._session.release()

    def _merged_liq_legs(
        self, exclude: str, multiplier: Decimal, snapshot: Mapping[str, str] | None
    ) -> list[MergedLeg] | None:
        """지금 거래소에 든 몫들을 합친 포지션의 조각으로 — 실제 계약 수로 (T741).

        Args:
            exclude: 빼놓을 기록(들려는 새 몫 자신 — 원장엔 있지만 거래소엔 아직 없다).
            multiplier: 계약 승수 — 수량을 코인 단위로 바꾼다(명목 = 수량 x 값).
            snapshot: 거래소 포지션 칸. 몫 모드가 아니고 원장이 계약 수를 모르면 여기 `size` 로
                대신한다.

        Returns:
            조각들. 어느 몫의 계약 수를 **모르면 None** — 추정해 재지 않는다(규칙 #8-1 · 몫 모드
            D2 와 같은 태도). 든 몫이 없으면 빈 목록.
        """
        legs: list[MergedLeg] = []
        held = [
            item
            for item in self._session.ledger.records
            if item.outcome is Outcome.OPEN and item.trade_id != exclude
        ]
        for item in held:
            quantity = self._share_contracts(item)
            entry = item.entry
            if quantity <= 0:
                # 원장이 계약 수를 모른다 — 포지션이 이 기록 하나뿐일 때만 거래소 크기로 대신한다.
                if snapshot is None or self._shared or len(held) != 1:
                    return None
                quantity = abs(held_size(snapshot))
                if quantity <= 0:
                    return None
                raw_entry = str(snapshot.get("entry_price") or "")
                entry = Decimal(raw_entry) if raw_entry else item.entry
            base = Decimal(quantity - item.add_contracts) * multiplier
            if base > 0:
                legs.append(MergedLeg(base, entry, item.planned_stop))
            if item.add_contracts > 0:
                fill = item.add_fill or item.add_price or item.entry
                legs.append(
                    MergedLeg(Decimal(item.add_contracts) * multiplier, fill, item.planned_stop)
                )
        return legs

    def _merged_liq_contracts(
        self,
        *,
        role: str,
        record: TradeRecord,
        contracts: int,
        price: Decimal,
        stop: Decimal,
        direction: Direction,
        multiplier: Decimal,
        leverage: Decimal,
        spec: Mapping[str, str],
        snapshot: Mapping[str, str] | None,
    ) -> tuple[int, str] | None:
        """합친 청산가 검사에 맞춘 계약 수 — 둘째 몫 · 불타기 공용 (T741 · spec §4.2 ②).

        Args:
            role: `share`(둘째 몫 진입) · `add`(불타기).
            record: 새 몫 기록 또는 불타기할 몫.
            contracts: 보내려던 계약 수.
            price: 더하려는 값.
            stop: 그 조각을 지키는 손절.
            direction: 방향.
            multiplier: 계약 승수.
            leverage: 포지션 배율(거래소 격리 배율).
            spec: 계약 명세 — `maintenance_rate` 가 있으면 원장 상수와 **큰 쪽**을 쓴다(보수적).
            snapshot: 거래소 포지션 칸(불타기 때 이미 읽은 것). 없으면 None.

        Returns:
            `(계약 수, 설명)`. 검사가 꺼져 있거나 든 몫이 없으면 요청 그대로. 0 이면 호출자가
            버린다. **None 이면 지금은 못 잰다**(어느 몫의 계약 수를 모른다) — 호출자가 보류 ·
            재시도를 정한다(불타기는 다음 걸음 · 둘째 몫은 안 든다).

        Note:
            🔴 **먼저 적고 그 다음 줄인다**(P5). 줄이거나 막으면 화면에도 올린다(`_fired`) —
            로그에만 두면 아무도 안 본다. 계약 수를 모르는 몫은 추정하지 않는다 — 리스크 증가
            행동은 불확실하면 보류다(규칙 #8-1). 영구 버림이 아니라 **보류**인 이유: 모름의 흔한
            원인(전송 예외 뒤 `contracts=0` 으로 남은 OPEN 기록)은 사람이 정리하면 풀린다.
        """
        buffer = getattr(self._session, "merged_liq_buffer_ratio", None)
        if buffer is None or contracts <= 0 or leverage <= 1 or multiplier <= 0:
            return contracts, ""
        # 둘째 몫은 자기 기록을 뺀다(원장엔 있지만 거래소엔 아직 없다) · 불타기는 자기 몫도 든 몫.
        held = self._merged_liq_legs(
            record.trade_id if role == "share" else "", multiplier, snapshot
        )
        if held is None:
            self._log.warning(
                "live_merged_liq_unreadable",
                payload={
                    "trade_id": record.trade_id,
                    "role": role,
                    "note": "어느 몫의 계약 수를 모른다 — 합친 청산가를 못 재어 지금은 더 싣지 "
                    "않는다(불타기는 다음 걸음에 다시 · 둘째 몫은 안 든다)",
                },
            )
            return None
        if not held:
            return contracts, ""
        raw = str(spec.get("maintenance_rate", "") or "")
        maintenance = max(Decimal(raw) if raw else Decimal(0), MAINTENANCE_MARGIN)
        verdict = check_merged_liquidation(
            held=held,
            new=MergedLeg(Decimal(contracts) * multiplier, price, stop),
            long=direction is Direction.LONG,
            leverage=leverage,
            buffer_ratio=Decimal(str(buffer)),
            maintenance=maintenance,
        )
        allowed = int((verdict.quantity / multiplier).to_integral_value(rounding=ROUND_FLOOR))
        allowed = min(allowed, contracts)
        detail = (
            f"{verdict.why} · 청산 {verdict.liq_before} → {verdict.liq_after} · "
            f"묶은 손절 {verdict.binding_stop} · 계약 {contracts} → {allowed}"
        )
        payload = {
            "trade_id": record.trade_id,
            "role": role,
            "action": verdict.action if allowed > 0 else "block",
            "why": verdict.why,
            "wanted": contracts,
            "granted": allowed,
            "liq_before": None if verdict.liq_before is None else str(verdict.liq_before),
            "liq_after": None if verdict.liq_after is None else str(verdict.liq_after),
            "binding_stop": None if verdict.binding_stop is None else str(verdict.binding_stop),
            "leverage": str(leverage),
            "maintenance": str(maintenance),
            "buffer": str(buffer),
            "note": "합친 청산가 vs 모든 몫 손절 + 버퍼 — 어기면 계약을 줄이고 0 이면 안 싣는다",
        }
        if allowed >= contracts:
            self._log.info("live_merged_liq_check", payload=payload)
            return contracts, detail
        self._log.warning("live_merged_liq_check", payload=payload)
        self._fired("merged_liq", f"{role} {'막음' if allowed <= 0 else '줄임'} — {detail}"[:160])
        return allowed, detail

    async def _skip_merged_liq(self, record: TradeRecord, detail: str) -> None:
        """합친 청산가 검사가 막은 둘째 몫을 **원장에서 거둔다** (T741 · `_skip_unfillable` 의 길).

        Args:
            record: 방금 원장에 적힌 새 몫 기록. 주문은 안 나갔다.
            detail: 검사 설명.

        Note:
            `CANCELLED` 로 닫는다 — 체결 전에 계획이 사라져 주문을 거둔 것이다. `OPEN` 으로 두면
            거래소에 없는 포지션이 원장에 남아 자가 점검이 고아로 올린다. 세션의 그 몫만 놓는다.
        """
        self._log.warning(
            "live_merged_liq_blocked",
            payload={
                "trade_id": record.trade_id,
                "symbol": self._session.instrument.symbol,
                "detail": detail[:200],
                "note": "둘째 몫을 들면 합친 청산가가 어느 몫 손절 안쪽이다 — 원장을 거둔다",
            },
        )
        self.placed[record.trade_id] = {
            "status": "blocked",
            "order_id": "",
            "contracts": "0",
            "error": f"합친 청산가 검사 — {detail}"[:180],
        }
        await self._note_order(record.trade_id, role="진입", status="blocked", error=detail[:180])
        self._session.ledger.replace(
            record.closed(at=record.placed_at, price=record.entry, outcome=Outcome.CANCELLED)
        )
        if self._shared:
            self._session.release(leg=record.playbook)
        else:
            self._session.release()

    async def _protect(self, record: TradeRecord) -> None:
        """**지정가 사다리로 이미 산** 매매에 손절·익절만 건다 (2026-08-20 ⓐ).

        Args:
            record: 원장 기록. `entry_fills` 가 차 있다.

        Note:
            🔴 **계약 수를 거래소에 묻는다.** 원장은 *비중*(계획의 몇 %)만 알고 계약
            수는 모른다 — 다리마다 값이 다르고 반올림이 끼기 때문이다. 여기서 지어내면
            익절이 포지션보다 크거나 작아지고, 큰 쪽은 `reduce_only` 로 조용히 실패한다.

            ⚠️ **포지션이 없으면 갈린 것이다.** 우편함은 채워졌다는데 거래소에 포지션이
            없다면 둘 중 하나가 거짓말이다 — 손절을 걸 대상이 없으므로 남기고 멈춘다
            (절대 규칙 #8).
        """
        if not isinstance(self._orders, PositionAware):
            return
        if self._shared:
            await self._protect_share(record)
            return
        snapshot = await self._orders.position_snapshot(self.instrument)
        filled = abs(int(Decimal(str(snapshot.get("size", "0"))))) if snapshot else 0
        self.placed[record.trade_id] = {
            "status": "limit_filled",
            "order_id": "",
            "contracts": str(filled),
        }
        if filled <= 0:
            self.failures += 1
            if not record.entry_fills and record.trade_id in self._revived_open:
                # ⭐ T254 ③ — 되살아난 보유 기록인데 체결 조각도 포지션도 없다 = **주문이 나가기
                #    전에** 재시작됐다. 재전송은 2026-08-25 사고(67→333계약)의 길이라 안 한다 —
                #    감사 `unsent_open` 으로 사람에게 말하고, 원장을 닫거나 손으로 내는 것은 사람이.
                self._unsent_open = self._unsent_open | {record.trade_id}
                self.last_error = "보유 기록인데 주문이 나간 흔적이 없다 — 감사 unsent_open"[:200]
                self._log.error(
                    "unsent_open",
                    payload={"trade_id": record.trade_id, "entry": str(record.entry)},
                )
                return
            self.last_error = "지정가는 채워졌다는데 거래소에 포지션이 없다"[:200]
            self._log.error(
                "live_limit_position_missing",
                payload={
                    "trade_id": record.trade_id,
                    "fills": len(record.entry_fills),
                    "note": "원장과 거래소가 갈렸다 — 손절을 걸 대상이 없다",
                },
            )
            return
        self._log.info(
            "live_limit_protecting",
            payload={
                "trade_id": record.trade_id,
                "contracts": filled,
                "legs": len(record.entry_fills),
                "entry": str(record.entry),
                "note": "지정가로 샀다 — 시장가 진입을 내지 않고 보호만 건다",
            },
        )
        await self._warn_if_stacked(record, filled)
        await self._arm(record, filled)

    async def _protect_share(self, record: TradeRecord) -> None:
        """몫 모드(T320 P3)의 `_protect` — 거래소 전량이 아니라 **그 몫의 계약 수**로 지킨다.

        Args:
            record: 몫 기록(재시작으로 되살아났거나 이미 산 몫).

        Note:
            🔴 한 포지션을 여러 몫이 나눠 쓰므로 거래소 크기는 몫 합이다 — 그 값으로 걸면 한 몫의
            손절이 전부를 닫는다. 몫의 계약 수는 원장(`contracts` · 반익 · 불타기)이 든다.
            ⛔ 모르면(0) 추정하지 않는다 — 손절 점검이 그 몫을 무방비로 세어 새 진입을 막고,
            사람이 본다.
        """
        filled = self._share_contracts(record)
        self.placed[record.trade_id] = {
            "status": "limit_filled",
            "order_id": "",
            "contracts": str(filled),
        }
        if filled <= 0:
            self.failures += 1
            self.last_error = f"몫 {record.trade_id} 의 계약 수를 모른다 — 손절을 못 건다"[:200]
            self._log.error(
                "live_share_contracts_unknown",
                payload={
                    "trade_id": record.trade_id,
                    "note": "몫 모드 — 거래소 전량으로 대신 걸지 않는다(다른 몫까지 닫는다)",
                },
            )
            return
        self._log.info(
            "live_share_protecting",
            payload={"trade_id": record.trade_id, "contracts": filled, "entry": str(record.entry)},
        )
        await self._warn_if_stacked(record, filled)
        await self._arm(record, filled)

    @property
    def fund_ready(self) -> bool:
        """이 판의 세션이 신규 진입을 받을 준비가 됐나 — 펀드 멤버가 아니면 늘 참 (T293)."""
        return bool(getattr(self._session, "fund_ready", True))

    @property
    def fund_member(self) -> bool:
        """펀드가 띄운 판인가 — 단독 판이면 거짓 (`session.fund_name` · 2026-09-26).

        Note:
            `fund_ready` 는 펀드가 문을 붙이면 참으로 돌아가 흔적이 사라진다 — 지갑 대조처럼
            "이 원장이 계좌의 몫을 말하나" 를 물을 때는 이것을 본다 (2026-10-15).
        """
        return getattr(self._session, "fund_name", None) is not None

    def _account_settled(self) -> bool:
        """같은 계좌의 판들이 전부 격리를 마쳤나 — 꽂힌 함수가 없으면 참."""
        probe = getattr(self, "account_settled", None)
        return True if probe is None else bool(probe())

    async def _recheck_stacked(self) -> None:
        """펀드를 기다리느라 미뤄 둔 겹침 검사를 **붙은 뒤에** 다시 잰다 (T293)."""
        waiting = getattr(self, "_stack_deferred", None)
        if not waiting or not self.fund_ready:
            return
        held, self._stack_deferred = dict(waiting), {}
        for record, filled in held.values():
            if record.outcome is Outcome.OPEN:
                await self._warn_if_stacked(record, filled)

    async def _warn_if_stacked(self, record: TradeRecord, filled: int) -> None:
        """거래소 포지션이 **이 매매가 연 것보다 큰지** 본다 (2026-08-20).

        Args:
            record: 원장 기록.
            filled: 거래소가 말한 계약 수.

        Note:
            🔴 **겹쳐 쌓인 것을 아무도 세지 않았다.** 사고 당시 `placed` 에는 기록
            다섯이 **전부 같은 2544 계약**을 들고 있었다 — Gate 는 계약당 포지션이
            하나라, 판이 여러 번 진입하면 원장은 다섯 건인데 거래소는 하나로 합친다.

            ```
            의도    예산 185 x 20배 / 68577 → 약 540 계약
            사실    2544 계약 · 증거금 886 (계좌의 99.9%) · 청산까지 4.36%
            ```

            ⚠️ **그 상태는 조용하다.** 포지션도 있고 손절도 있으니 화면상 정상이고,
            자가 점검의 어느 항목도 *"계획보다 다섯 배 크다"* 를 묻지 않았다.

            ⛔ **막지는 않는다.** 포지션은 이미 열려 있고, 여기서 보호를 건너뛰면
            무방비가 된다 — 더 나쁘다. 말하는 것까지가 이 함수의 일이다 (규칙 #8).

            ⚠️ 넉넉히 본다(1.5배). 반올림·부분 체결·다리 비중으로 정확히는 안 맞는다.

            🔴 **펀드를 기다리는 동안은 재지 않고 미룬다** (T293). 계획 계약 수의 분모
            (`sizing_base`)가 아직 장부값(총자본 ÷ 종목 수)이라 몫(총자본 ÷ 자리)의 1/3 로 나온다 —
            2026-09-22 재기동에서 멀쩡한 포지션 넷이 *"계획의 3.0배"* 로 찍혔다(33 vs 11 계약).
            ⛔ 버리지 않는다 — 펀드가 붙은 뒤 첫 걸음에서 **같은 기록을 다시 잰다**
            (`_recheck_stacked`).
        """
        if not self.fund_ready:
            self._stack_deferred[record.trade_id] = (record, filled)
            return
        spec = await self._contract_spec()
        multiplier = Decimal(str(spec["quanto_multiplier"]))
        # 🔴 계획은 **그 매매가 들 때의 예산**으로 센다(원장 `margin_used` · `_budget_of` 와 같다).
        #    지금 예산(`sizing_base`)으로 다시 세면, 든 뒤에 계좌가 줄었을 때 멀쩡한 몫이 "계획의
        #    2 배" 로 읽힌다 — 2026-11-24 PEPE: 들 때 예산 191 로 1.5 계약 → 2 계약을 샀는데,
        #    손실 뒤 예산 162 로 다시 세니 1 계약이라 거짓 경보가 두 번 떴고 그 판의 진입 문이
        #    보유가 끝날 때까지 닫혔다. 찍힌 값이 없는 기록(단독 판 · 옛 기록)만 지금 예산을 쓴다.
        #    반올림도 들 때와 같게 한다(진입은 0.5 계약부터 올려 산다 — 내림으로 세면 1.5 계약을
        #    2 로 산 몫이 계획 1 로 읽힌다). 경보용 셈이라 배율 상한은 안 건다(넉넉한 쪽).
        stamped = record.margin_used
        budget = (
            stamped if stamped is not None and stamped > 0 else self._session.ledger.sizing_base
        )
        try:
            want = contracts_for(
                budget * record.filled_ratio,
                record.leverage,
                record.entry,
                multiplier,
                size_min=int(spec.get("order_size_min", 1)),
                size_max=int(spec.get("order_size_max", 0)) or None,
                round_to_nearest=True,
            )
        except Exception:
            # ⛔ 크기를 못 세면 조용히 넘긴다 — 이것은 경보이지 관문이 아니다.
            return
        # 🔴 계획이 0 계약으로 나오는 몫이 있다 — 예산 x 배율이 계약 하나 값보다 작아 **최소 한
        #    계약으로 올려 산** 몫이다(2026-11-17 SOL · 계획 배율 0.28 · 체결 1 계약). 그 몫을
        #    든 채 판이 다시 뜨면 아래 나눗셈이 0 으로 나눠 던졌고, 이 함수 뒤의 손절 걸기
        #    (`_arm`)가 그 걸음에 안 돌았다(1.48.0 배포 직후 실측 — 손절은 이미 거래소에 걸려
        #    있었고 손절 점검이 따로 확인해 무방비는 없었다). 경보가 보호를 막으면 안 된다 —
        #    계획은 최소 주문 수량 아래로 내려가지 않는다고 보고 잰다.
        want = max(want, int(spec.get("order_size_min", 1)), 1)
        # ⭐ 불타기로 더 산 계약은 계획 안이다 (T308) — 빼고 재면 추가마다 거짓 겹침 경보가 뜬다.
        if filled <= (want + record.add_contracts) * 3 // 2:
            return
        self.last_error = f"포지션이 계획의 {filled / want:.1f}배다 — 판이 겹쳐 쌓였다"[:200]
        self._fired("stacked", f"거래소 {filled} 계약 vs 계획 {want} 계약")
        self._log.error(
            "live_position_stacked",
            payload={
                "trade_id": record.trade_id,
                "on_exchange": filled,
                "planned": want,
                "note": "Gate 는 계약당 포지션이 하나다 — 앞선 매매가 안 닫혔다",
            },
        )

    @property
    def _mailbox(self) -> LiveFiller | None:
        """이 판이 쓰는 우편함 — 시장가 판이면 없다."""
        found = self._session.filler
        return found if isinstance(found, LiveFiller) else None

    async def _inject_ref_regime(self, *, attempt: int = 0) -> None:
        """기준 종목(BTC) 4h 레짐을 세션에 주입한다 (T66-e F1 · funding 주입과 같은 선례).

        Args:
            attempt: 다시 받아 보는 횟수(안에서만 쓴다).

        Note:
            🔴 T852 A3 — 기억한 값이 지금도 마지막으로 닫힌 4H 봉의 것이면(그 봉 시작 + 8 시간
            전) **거래소에 묻지 않고 그대로 쓴다**. 예전에는 같은 4H 봉 안의 걸음에서도 네트워크를
            탔고, 그 한 번이 실패하면 값을 전부 지워 그 걸음의 문이 매매법과 달라졌다(이평 문은
            열리고 · 나머지 문은 진입 보류 · 크기 배수는 기본값). 원인(필요 없는 조회)을 없앴다.
            새 봉이 닫힌 뒤인데 못 받았으면 잠깐 뒤 다시 받아 보고, 그래도 안 되면 예전처럼
            지운다(모름 = 문 잠듦).

            게이트를 선언한 플레이북이 없으면 아무것도 안 한다 (0.8.1 판 비용 0).
            실패는 None = 게이트 잠듦(0.2.0 동작 · 검증된 폴백)이며 로그는 남긴다 (#8).
            4h 봉당 1회만 계산한다 — 마지막 마감봉 ts 가 같으면 재사용.
            식은 `analysis.indicators.reference` 에 있다(T309 ① — 펀드 재현 도구가 같은 식을
            과거 봉에서 부른다).
        """
        needs = ref_needs_of(self._session.playbooks)
        if needs.empty:
            return
        ref = dc_replace(self.instrument, symbol="BTC_USDT", name="BTC 무기한 (기준)")
        need = needs.bars
        # T811 — 가상 보유는 지난 봉마다 변동성 문 값이 필요해 창을 더 받는다(보유 x 3 + 여유).
        #   판이 열린 뒤 첫 주입 + 그 뒤 기준 4H 봉이 새로 닫힐 때마다 다시 건다(T812 — 펀드 문이
        #   첫 급락 봉을 막은 뒤 늦은 진입). 칸이 없는 대역(시험의 자리표)은 "안 함" 으로 읽는다.
        warm = bool(getattr(self, "_warm_pending", False))
        warm_extra = (
            ref_warm_extra(needs, self._session.playbooks) if hasattr(self, "_warm_pending") else 0
        )
        # ⭐ T852 — 기억한 값이 **지금도 마지막으로 닫힌 4H 봉의 것**이면 거래소에 묻지 않는다.
        #    그 봉(시작 `at`)은 `at + 4h` 에 닫혔고, 다음 닫힌 봉은 `at + 8h` 에야 생긴다 — 그
        #    전에는 받아 와도 "같은 4H 봉 — 재계산 불필요" 로 돌아갈 뿐이었다. 1H 판은 네 걸음 중
        #    셋에서 봉 조회 한 번을 아낀다(봉 조회가 거래소 한도에서 가장 빡빡한 길이다). 조회가
        #    없으니 그 걸음에서 실패해 값을 지울 일도 없다. 가상 보유를 다시 넣어야 하면 받는다.
        at = self._ref_regime_at
        if isinstance(at, datetime) and not warm and datetime.now(UTC) < at + timedelta(hours=8):
            return
        try:
            end = datetime.now(UTC)
            # T852 E1 — 판들이 같은 기준 봉을 한 번만 받는다(`ref_rows`).
            rows = await ref_rows(self._quotes, ref, ref_fetch_bars(needs, warm_extra), end)
            # 마감봉만 (마지막 봉이 진행 중이면 제외 — 판정은 닫힌 봉으로)
            closed = [c for c in rows if c.ts + timedelta(hours=4) <= end]
            if len(closed) <= need:
                raise ValueError(f"기준 캔들 부족: {len(closed)} <= {need}")
            last_ts = closed[-1].ts
            if warm_extra and (warm or self._ref_regime_at != last_ts):
                self._inject_warm_holds(closed, needs, warm_extra)
            if self._ref_regime_at == last_ts:
                return  # 같은 4h 봉 — 재계산 불필요 (주입값 유지)
            got = reference_regime(closed, needs)
            apply_ref_regime(self._session, needs, got)  # T968 — 재현과 같은 한 길
            self._ref_regime_at = last_ts
        except Exception as exc:
            if attempt + 1 < REF_REGIME_TRIES and not isinstance(exc, ValueError):
                # 조회 실패(통신 · 요청 한도)만 다시 받는다 — 봉이 모자란 것은 다시 받아도 같다.
                # 클래스 함수로 부른다(이 함수를 빌려 쓰는 대역에도 돌게).
                await asyncio.sleep(REF_REGIME_WAIT)
                await LiveRunner._inject_ref_regime(self, attempt=attempt + 1)
                return
            clear_ref_regime(
                self._session
            )  # 모름 = 문 보류 · 배수 기본값(T968 — 재현과 같은 한 길)
            self._ref_regime_at = None
            self._log.warning("live_ref_regime_unreadable", payload={"error": str(exc)[:140]})

    async def _inject_venue(self) -> None:
        """다른 거래소 같은 종목 15 분봉 열을 세션에 넣는다 — `venue_bars` 를 선언한 판만 (T973).

        Note:
            새 봉이 닫힌 뒤 첫 걸음에서 덧붙여 받는다(같은 15 분 안의 걸음은 기억을 쓴다 · 거래소
            조회 없음).
            🔴 못 받았거나 마지막으로 닫힌 봉이 없으면 잠깐 뒤 한 번 더 받고, 그래도 안 되면 None =
            모름 →
            그 선언을 가진 다리는 새 진입만 쉰다(규칙 #8-1) · 로그는 남긴다(#8). 보유 · 손절 ·
            청산에는
            닿지 않는다. 선언이 없으면 아무것도 안 한다(비용 0).
        """
        want = venue_bars_of(self._session.playbooks)
        if not want:
            return
        symbol = venue_symbol(self.instrument.symbol)
        # 끊긴 동안 걸음마다 경고가 쌓이지 않게(재현: 9 일 끊김 = 1,119 줄) 상태가 바뀔 때만 남긴다.
        was_bad = bool(getattr(self, "_venue_bad", False))
        for attempt in range(VENUE_TRIES):
            try:
                self._session.venue_series = await LIVE_VENUE.get(symbol, want, datetime.now(UTC))
            except Exception as exc:
                if attempt + 1 < VENUE_TRIES:
                    await asyncio.sleep(VENUE_WAIT)
                    continue
                self._session.venue_series = None
                self._venue_bad = True
                if not was_bad:
                    self._log.warning(
                        "live_venue_unreadable",
                        payload={"symbol": symbol, "error": str(exc)[:160]},
                    )
                return
            if was_bad:
                self._venue_bad = False
                self._log.info("live_venue_recovered", payload={"symbol": symbol})
            return

    async def _inject_announcements(self) -> None:
        """거래소 공지 사건(그때까지 본 것)을 세션에 넣는다 — 공지 사건 다리가 있는 판만 (T1045).

        Note:
            사건 표는 엔진 작업이 쓰고 러너는 읽기만 한다(`set_announcement_reader`). 🔴 읽개가
            없거나 · 못 읽었거나 · 그 갈래 받기가 오래 멈췄으면(`stale_s`) None = 모름 → 세션이
            그 다리 새 진입을 하지 않는다(규칙 #8-1) · 상태가 바뀔 때 한 번 경고한다. 보유 ·
            손절 · 청산에는 닿지 않는다. 선언이 없으면 아무것도 안 한다(비용 0).
        """
        kinds = announcement_kinds_of(self._session.playbooks)
        if not kinds:
            return
        reader = _announce_reader
        got: tuple[Announcement, ...] | None = None
        error = "읽개 없음"
        if reader is not None:
            try:
                got = await reader(kinds, self.instrument.symbol, datetime.now(UTC))
                error = "사건 표 모름(처음 받기 전 · 받기가 오래 멈춤)"
            except Exception as exc:
                error = f"{type(exc).__name__}: {str(exc)[:120]}"
        self._session.announcements = got
        was = bool(getattr(self, "_announce_unknown", False))
        if got is None and not was:
            self._log.warning(
                "live_announcements_unknown",
                payload={
                    "kinds": list(kinds),
                    "error": error,
                    "note": "공지 사건을 모른다 — 그 다리는 새로 들지 않는다(#8-1)",
                },
            )
        elif got is not None and was:
            self._log.info("live_announcements_recovered", payload={"kinds": list(kinds)})
        self._announce_unknown = got is None

    async def _inject_market_values(self) -> None:
        """시장 전체 값(종목 폭 · 뒤처진 묶음 수익) · 발표 일정을 세션에 넣는다 — 선언한 판만.

        Note:
            값의 날 = 지금 기준 마지막으로 닫힌 UTC 날. 그날 줄을 하루에 한 번 읽고 기억한다
            (`market_day_values`). 🔴 못 읽으면 None = 모름 → 세션이 그 문을 선언한 다리의 신규
            진입을 보류한다(규칙 #8-1) · 로그는 남긴다(#8). 보유 · 손절 · 청산에는 닿지 않는다.
            선언이 없으면 아무것도 안 한다(비용 0).
        """
        if any(b.entry_event_window is not None for b in self._session.playbooks):
            # 발표 일정(미리 공개되는 일정 · 설정 파일) — 못 읽으면 None = 모름 → 그 문은 보류한다.
            try:
                self._session.release_schedule = release_schedule_now()
            except ReleaseConfigError as exc:
                self._session.release_schedule = None
                self._log.warning("live_releases_unreadable", payload={"error": str(exc)[:140]})
        now = datetime.now(UTC)
        day = market_day_of(now)
        release = brake_release_of(self._session.playbooks)
        if release is not None:
            # T985 — 브레이크 풀기가 보는 시장 폭(이평 일수가 풀기 선언의 것). 못 읽으면 None =
            # 모름 → 펀드 문이 안 푼다(풀기는 위험을 늘리는 쪽 · #8-1).
            try:
                freed = await market_day_values(self.instrument.market.value, day, release, now=now)
            except Exception as exc:
                freed = None
                self._log.warning(
                    "live_market_values_unreadable", payload={"error": str(exc)[:140]}
                )
            self._session.brake_release_breadth = None if freed is None else freed[0]
        self._inject_event_calendar()
        await self._inject_ranked_breadth(now)
        rule = washed_rule_of(self._session.playbooks)
        if rule is None:
            return
        try:
            got = await market_day_values(self.instrument.market.value, day, rule, now=now)
        except Exception as exc:
            got = None
            self._log.warning("live_market_values_unreadable", payload={"error": str(exc)[:140]})
        if got is None:
            self._session.market_breadth = None
            self._session.market_lag_ret = None
            return
        self._session.market_breadth, self._session.market_lag_ret = got

    def _inject_event_calendar(self) -> None:
        """다른 시장 개장 시각(점검 봉)을 읽는 달력을 세션에 넣는다 — 더 싣기를 선언한 판만 (T1045).

        Note:
            설정 파일 · 미리 정해진 사실이라 같은 프로세스의 판들이 한 번만 읽는다
            (`event_calendar_now`). 못 읽으면 None = 모름 → 세션이 더 싣지 않는다(리스크 증가
            행동 · #8-1). 걷기와 봉 사이 정시 시계(`_keep_hour_clock`)가 같이 부른다.
        """
        if not any(b.open_bar_add is not None for b in self._session.playbooks):
            return
        try:
            self._session.event_calendar = event_calendar_now()
        except SessionConfigError as exc:
            self._session.event_calendar = None
            self._log.warning("live_calendar_unreadable", payload={"error": str(exc)[:140]})

    async def _inject_ranked_breadth(self, now: datetime) -> None:
        """순위 폭 줄(최근 며칠 · `ranked_days`)을 세션에 넣는다 — 선언한 판만 (T1045).

        Args:
            now: 지금(UTC).

        Note:
            줄은 엔진 작업(`ranked_breadth`)이 쓰고 러너는 읽기만 한다 — 같은 프로세스의 판들이 한
            번만 읽는다(`market_day_values`). 🔴 못 읽은 날은 칸을 비운다 = 모름 → 세션이 그 문을
            선언한 다리의 **신규 진입만** 쉰다(규칙 #8-1) · 보유 · 손절 · 청산에는 닿지 않는다.
            판정 봉 시작의 날 줄이 비면 세션이 보류를 세고(`rank_breadth:unknown`) 이 함수가 경고를
            남긴다.
        """
        rule = ranked_breadth_of(self._session.playbooks)
        if rule is None:
            return
        got: dict[date, Decimal | None] = {}
        missing: list[str] = []
        for day in ranked_days(now):
            try:
                # 기다리지 않는다 — 그날 줄은 자정 뒤 몇 분 걸려 적히고(그동안 그날 판정 봉은 전날
                # 줄을 읽는다) 판마다 기다리면 자정 걸음이 판 수만큼 늦어진다.
                row = await market_day_values(rule.table_market, day, rule, now=now, wait=False)
            except Exception as exc:
                row = None
                self._log.warning(
                    "live_ranked_breadth_unreadable", payload={"error": str(exc)[:140]}
                )
            if row is None or row[0] is None:
                missing.append(day.isoformat())
                continue
            got[day] = row[0]
        self._session.ranked_breadth = got
        was = bool(getattr(self, "_ranked_missing", False))
        # 자정 직후 그날 줄은 작업이 몇 분 뒤에 적는다 — 그 줄만 빠진 것은 정상(그날 판정 봉은 전날
        # 줄을 읽는다). 앞날 줄까지 빠졌으면 작업이 멈춘 것이라 상태가 바뀔 때 한 번 남긴다.
        stale = any(d != ranked_days(now)[-1].isoformat() for d in missing)
        if stale and not was:
            self._log.warning(
                "live_ranked_breadth_missing",
                payload={
                    "market": rule.table_market,
                    "days": missing,
                    "note": "순위 폭 줄이 없다 — 그 문을 선언한 다리는 새 진입을 쉰다(#8-1)",
                },
            )
        self._ranked_missing = stale

    def _inject_warm_holds(self, closed: Sequence[Candle], needs: RefNeeds, extra: int) -> None:
        """연구라면 들고 있었을 몫을 세션에 넣는다 (T811 · T812).

        Args:
            closed: 마감된 기준(BTC) 4H 봉.
            needs: 국면값 필요(`RefNeeds`).
            extra: 기준 봉을 더 받은 수(지난 봉 문 값을 낼 창).

        Note:
            🔴 판 재시작(11-06 21:48 KST) 뒤 첫 판정 봉에 급락 조건이 이미 켜져 있어
            RIVER · NEAR · ENA 가 연구에 없는 늦은 진입을 했다. 탐지기가 `warm_holds` 를 내주는
            다리 · 변동성 문을 선언한 다리만 본다. 계산은 analysis 쪽(누적합 백분위 · 탐지기
            걷기)이고 여기는 조립만 한다.

            🔴 T812 — 판이 열린 뒤 첫 한 번만이 아니라 **기준 4H 봉이 새로 닫힐 때마다** 다시
            건다. 판이 도는 중에 펀드 문(자금 대기 등)이 첫 급락 봉을 막으면, 연구 줄은 그 봉에서
            사서 보유 구간 동안 다시 안 사지만 세션은 다음 봉에 조건이 켜져 있으면 늦게 샀다.
            연구에서 새로 사는 봉은 `진입 = J` 라 막히지 않는다(`진입 < J < 청산` 만 막음).

            ⚡ 성능: 4H 에 한 번 · 판마다 기준 봉 수백 개 누적합 한 번 + 걷기 수십 봉(판당 약
            1 ms). 레지스트리는 프로세스에서 한 번만 만든다(`_warm_registry`). 로그는 구간이
            바뀔 때만 남긴다. 진입 봉이 아직 안 쌓였으면 다음 주입 때 다시 본다. 실패는 지금까지
            동작(막지 않음)으로 두고 남긴다(규칙 #8).

            🔴 T1283 — 걷기 손절은 세션이 실제로 거는 손절과 같은 거리로 걷는다(`warm_stop_cap` ·
            판 배율 · β). 6 배 판에서 걷기만 룰 10% 로 걸어, 연구가 6.47% 손절 봉에서 다시 사는
            봉을 막았다(T1282 §7 ①).
        """
        try:
            window: list[Candle] | None = None
            out: dict[str, tuple[tuple[datetime, datetime], ...]] = {}
            stop_cap = warm_stop_cap(self._session.stop_cap_ratio, self._session.ledger.leverage)
            for book in self._session.playbooks:
                vpct = book.entry_ref_vol_pct
                hold = book.max_hold_bars
                if vpct is None or not hold or needs.vol_pct_bars is None:
                    continue
                window = list(self._session.feed.judged(book.timeframe))
                if len(window) < 2:
                    return  # 봉이 아직 안 쌓였다 — 다음 주입 때 다시
                pct = btc_vol_pct_series(closed, vpct.bars, vpct.rank, last=extra + 2)

                def ref_ok(
                    ts: datetime, pct: Mapping[datetime, Decimal] = pct, gate: RefVolPct = vpct
                ) -> bool:
                    value = pct.get(ts)
                    return value is not None and gate.holds(value)

                spans: list[tuple[datetime, datetime]] = []
                for rule_id in book.setups:
                    walker = getattr(_warm_registry().get(rule_id).detector, "warm_holds", None)
                    if walker is not None:
                        spans += walker(window, hold_bars=hold, ref_ok=ref_ok, stop_cap=stop_cap)
                if spans:
                    out[book.playbook_id] = tuple(sorted(spans))
            changed = out != self._session.warm_holds
            self._session.warm_holds = out
            self._warm_pending = False
            if out and changed:
                self._log.info(
                    "live_warm_holds",
                    payload={
                        "spans": {
                            k: [[a.isoformat(), b.isoformat()] for a, b in v]
                            for k, v in out.items()
                        },
                        "note": "연구라면 보유 중인 봉에서는 새로 안 든다 (T811 · T812 4H 마다)",
                    },
                )
        except Exception as exc:
            self._warm_pending = False
            self._log.warning("live_warm_holds_failed", payload={"error": str(exc)[:160]})

    async def _pump_fills(self) -> None:
        """거래소에 **채워졌나** 물어 우편함에 넣는다 (T19 ⑤).

        Note:
            🔴 **세션이 판정하기 전에 돈다.** 세션은 동기라 네트워크를 못 기다리므로,
            여기서 미리 넣어 둬야 그 걸음이 채워진 것을 보고 판정한다.

            ⚠️ **비중은 거래소가 모른다.** *"채워졌다"* 까지만 말하고 그것이 계획의
            절반인지 전부인지는 우리가 부를 때 정한 값이다 (`ratio_of`).

            ⛔ **실패해도 던지지 않는다.** 조회 실패로 걸음이 멎으면 손절 감시도 같이
            멎는다 (절대 규칙 #8-1).
        """
        box = self._mailbox
        if box is None or not box.resting():
            return
        if not isinstance(self._orders, OrdersAware):
            return
        try:
            rows = await self._orders.open_orders(self.instrument)
        except Exception as exc:
            self._log.warning("live_fill_poll_failed", payload={"error": str(exc)[:140]})
            return
        alive = {str(row.get("id", "")) for row in rows}
        for ticket in box.resting():
            order_id = box.mine(ticket)
            ratio = box.ratio_of(ticket)
            if order_id is None or ratio is None or order_id in alive:
                continue
            # ⭐ 미결에서 사라졌다 = 채워졌거나 취소됐다. **어느 쪽인지 물어본다** —
            #   지어내면 안 산 것을 샀다고 적는다 (사고 ③ 과 같은 병).
            got = await self._finished_fill(order_id)
            if got is None:
                box.dropped(ticket)
                continue
            price, part = got
            if part < 1:
                # 🔴 T831(Fable 점검 11번) — 우리가 아닌 쪽(재시작 청소 · 사람)이 취소한 지정가가 그
                #    전에 **일부 체결**됐다. 예전에는 "체결 완료" 만 받아 버렸다 — 산 조각이 원장 ·
                #    손절 없이 남았다. 산 만큼의 비중으로 싣는다.
                self._log.error(
                    "live_entry_partial_on_cancel",
                    payload={
                        "ticket": ticket,
                        "price": str(price),
                        "part": str(part),
                        "note": "취소된 지정가 진입이 일부 체결돼 있었다 — 산 만큼 싣는다",
                    },
                )
            box.note(ticket, price=price, ratio=Decimal(ratio) * part)
            await self._note_order(
                self._waiting_id(), role=f"진입{ticket[-1]}", status="filled", price=price
            )

    async def _finished_row(
        self, order_id: str, *, loud: bool = False, extra: dict[str, object] | None = None
    ) -> tuple[bool, dict[str, str] | None]:
        """끝난 주문 목록에서 그 주문 한 줄을 찾는다 (T832 — 세 군데에 따로 있던 같은 조회).

        Args:
            order_id: 거래소 주문 id.
            loud: 못 읽었을 때 경고 대신 에러로 남길지(부분 체결을 놓칠 수 있는 길).
            extra: 못 읽었을 때 로그에 더 실을 것.

        Returns:
            (목록을 읽었나, 그 줄). 못 읽었거나 어댑터가 목록을 못 주면 (False, None) ·
            읽었는데 없으면 (True, None).

        Note:
            ⛔ 목록을 기억해 두지 않는다. 체결 여부는 늘 거래소에 새로 묻는다 — 낡은 목록은
            "안 채워졌다" 는 거짓 답을 만든다(T831).
        """
        if not hasattr(self._orders, "recent_orders"):
            return False, None
        try:
            rows = cast(
                "list[dict[str, str]]",
                await self._orders.recent_orders(self.instrument),  # type: ignore[attr-defined]
            )
        except Exception as exc:
            emit = self._log.error if loud else self._log.warning
            emit(
                "live_fill_lookup_failed",
                payload={"order": order_id, "error": str(exc)[:120], **(extra or {})},
            )
            return False, None
        return True, next((r for r in rows if str(r.get("id", "")) == order_id), None)

    async def _finished_fill(self, order_id: str) -> tuple[Decimal, Decimal] | None:
        """끝난 지정가 진입의 (체결가 · 체결 비율) — 다 찼으면 비율 1, 일부면 `채움/크기` (T831).

        Args:
            order_id: 거래소 주문 id.

        Returns:
            체결이 있으면 (체결가, 0 초과 1 이하 비율). 없거나 · 못 읽거나 · 목록에 없으면 None.

        Note:
            🔴 거래소가 말한 값만 쓴다(`_fill_price` 와 같다). 취소로 끝났어도 `size - left` 가
            0 보다 크면 산 것이 있다.
        """
        _, row = await self._finished_row(order_id)
        if row is None:
            return None
        try:
            price = Decimal(str(row.get("fill_price") or row.get("price") or "0"))
            if str(row.get("finish_as", "")) == "filled":
                return (price, Decimal(1)) if price > 0 else None
            size = abs(Decimal(str(row.get("size") or 0)))
            left = abs(Decimal(str(row.get("left") or 0)))
        except Exception:
            return None
        got = size - left
        if size <= 0 or got <= 0 or price <= 0 or not row.get("fill_price"):
            return None
        return price, got / size

    async def _fill_price(self, order_id: str) -> Decimal | None:
        """그 주문이 **얼마에** 채워졌나.

        Args:
            order_id: 거래소 주문 id.

        Returns:
            체결가. 안 채워졌으면 None.

        Note:
            🔴 **거래소가 말한 값을 그대로 쓴다.** 우리가 부른 지정가로 대신하면
            슬리피지가 사라져 원장이 사실보다 나은 말을 한다.
        """
        _, row = await self._finished_row(order_id)
        if row is None or str(row.get("finish_as", "")) != "filled":
            return None
        with contextlib.suppress(Exception):
            return Decimal(str(row.get("fill_price") or row.get("price") or "0")) or None
        return None

    async def _adopt_partial_before_cancel(
        self, box: Any, ticket: str, order_id: str, filled_hint: object = None
    ) -> None:
        """취소한 지정가 진입이 **그 전에 일부 체결**됐으면 그 몫을 원장으로 되살린다 (T831).

        Args:
            box: 지정가 우편함(`ratio_of` 를 말한다).
            ticket: 표 이름 — `{매매 id}:{다리}`.
            order_id: 거래소 주문 id.
            filled_hint: 취소 응답의 체결 수량(`OrderResult.filled_quantity`). 0 이면 볼 것이 없어
                조회하지 않는다. None(응답이 말하지 않음)이면 끝난 목록에서 찾는다.

        Note:
            전부 체결 뒤 취소가 실패한 경우(2026-08-23)와 같은 길(`adopt_late_fill`)을 쓰고, 다리
            비중을 **체결된 비율만큼** 줄여 싣는다 — 실제로 산 만큼만 원장에 있게. 되살릴 대기
            기록이 없거나 · 응답은 체결이 있다는데 목록에서 못 찾으면 에러로 남겨 감사 · 사람이
            보게 한다(조용히 버리지 않는다 · 규칙 #8 · Fable 점검 7번).
            ⛔ 못 읽으면 추정하지 않는다.
        """
        hint: Decimal | None = None
        with contextlib.suppress(Exception):
            hint = abs(Decimal(str(filled_hint))) if filled_hint is not None else None
        if hint is not None and hint <= 0:
            return  # 응답이 "체결 0" 이라고 했다 — 거래소에 더 묻지 않는다
        read, row = await self._finished_row(
            order_id,
            loud=True,
            extra={
                "filled_hint": str(hint),
                "note": "취소한 진입의 부분 체결을 못 읽었다 — 감사 · 사람이 본다",
            },
        )
        if not read:
            return
        if row is None:
            if hint is not None:
                self._log.error(
                    "live_cancel_partial_unseen",
                    payload={
                        "ticket": ticket,
                        "filled_hint": str(hint),
                        "note": "취소 응답엔 체결이 있는데 끝난 목록에 없다 — 사람이 본다",
                    },
                )
            return
        try:
            size = abs(Decimal(str(row.get("size") or 0)))
            left = abs(Decimal(str(row.get("left") or 0)))
            price = Decimal(str(row.get("fill_price") or 0))
        except Exception:
            return
        got = size - left
        if size <= 0 or got <= 0 or price <= 0:
            return
        ratio = box.ratio_of(ticket)
        adopted = None
        if ratio is not None:
            adopted = self._session.adopt_late_fill(
                ticket.rsplit(":", 1)[0], price, Decimal(ratio) * got / size
            )
        self._log.error(
            "live_cancel_partial_fill",
            payload={
                "ticket": ticket,
                "price": str(price),
                "filled": str(got),
                "size": str(size),
                "adopted": adopted is not None,
                "note": (
                    "취소 전에 일부 체결됐다 — 체결된 만큼 원장으로 되살렸다"
                    if adopted is not None
                    else "취소 전에 일부 체결됐는데 되살릴 대기 기록이 없다 — 감사 · 사람이 본다"
                ),
            },
        )

    def _waiting_id(self) -> str:
        """대기 중인 매매의 id — 없으면 빈 문자열."""
        waiting = self._session.waiting_trade
        return "" if waiting is None else waiting.trade_id

    async def _pump_orders(self) -> None:
        """부탁받은 지정가를 **보내고**, 거두라는 것을 **거둔다** (T19 ⑤).

        Note:
            ⛔ **거절은 다시 안 보낸다.** 대개 규격 문제라 반복되고, 2026-08-19 에
            손절이 그 모양으로 27번 거절됐다 — 그 자리는 버리고 세는 쪽이 정직하다.
        """
        if self.observe_only:
            # ⛔ 관찰 전용이다 — 주문 경로를 통째로 건너뛴다.
            return
        box = self._mailbox
        if box is None:
            return
        for ticket, order_id in box.to_cancel():
            cancelled: object = None
            try:
                cancelled = await self._orders.cancel_order(order_id)
            except Exception as exc:
                self._log.warning(
                    "live_limit_cancel_failed",
                    payload={"ticket": ticket, "error": str(exc)[:140]},
                )
                # 🔴 취소 실패의 가장 흔한 이유는 이미 채워졌다는 것 (2026-08-23 · 원장 없음 /
                #    거래소 보유중). 체결을 버리면 관리되지 않는 포지션이 남는다 — 되살린다.
                price = await self._fill_price(order_id)
                ratio = box.ratio_of(ticket)
                if price is not None and ratio is not None:
                    adopted = self._session.adopt_late_fill(ticket.rsplit(":", 1)[0], price, ratio)
                    self._log.error(
                        "live_cancel_raced_fill",
                        payload={
                            "ticket": ticket,
                            "price": str(price),
                            "adopted": adopted is not None,
                            "note": (
                                "취소 전에 체결됐다 — 원장으로 되살렸다"
                                if adopted is not None
                                else "취소 전에 체결됐는데 되살릴 대기 기록이 없다 — 감사가 올린다"
                            ),
                        },
                    )
            else:
                # 🔴 T831 — 취소가 **성공해도** 그 전에 일부가 체결됐을 수 있다. 예전에는 보지 않고
                #    버려서, 체결된 계약이 원장 · 손절 없이 남았다(이어받기는 손절이 있어야 받는다).
                try:
                    await self._adopt_partial_before_cancel(
                        box, ticket, order_id, getattr(cancelled, "filled_quantity", None)
                    )
                except Exception as exc:
                    self._log.error(
                        "live_cancel_partial_check_failed",
                        payload={"ticket": ticket, "error": str(exc)[:140]},
                    )
            # ⚠️ 실패해도 뗀다 — 이미 채워졌거나 만료된 것이 대부분이고, 안 떼면
            #    걸음마다 같은 취소를 다시 보낸다.
            box.dropped(ticket)
        wants = box.to_place()
        if not wants:
            return
        waiting = self._session.waiting_trade
        if waiting is None:
            for want in wants:
                box.failed(want.ticket)
            return
        spec = await self._contract_spec()
        multiplier = Decimal(str(spec["quanto_multiplier"]))
        # 🔴 **시장가와 같은 계산을 쓴다** (2026-08-20 사고 ⓕ). 여기만 `sizing_base` 를
        #    날것으로 써서, 다른 판이 지갑을 먹은 상태에도 예산 전액으로 주문을 냈다.
        equity = await self._usable_equity(waiting.trade_id, waiting.leverage)
        for want in wants:
            try:
                contracts = contracts_for(
                    equity * want.ratio,
                    # 🔴 방향별 사이징 (T59): 세션이 계산한 방향 스케일 노출(롱3/숏1.02)을 쓴다 —
                    #    ledger.leverage(플랫)를 쓰면 숏도 3x 로 나가 검증된 롱3/숏1 이 깨진다.
                    waiting.leverage,
                    want.price,
                    multiplier,
                    size_min=int(spec.get("order_size_min", 1)),
                    size_max=int(spec.get("order_size_max", 0)) or None,
                )
                # 🔴 T741 — 지정가 다리도 같은 검사(시장가 `_send` 와 같은 자 · spec §4.2 ②).
                #    몫 모드는 `share_mode_faults` 가 지정가를 막아 지금 라이브에선 든 몫이 없어
                #    그대로 지나가지만, 그 전제가 풀려도 이 구멍은 열리지 않게 둔다. 0 · 모름이면
                #    이 다리는 보내지 않는다.
                merged = self._merged_liq_contracts(
                    role="share",
                    record=waiting,
                    contracts=contracts,
                    price=want.price,
                    stop=waiting.planned_stop,
                    direction=waiting.direction,
                    multiplier=multiplier,
                    leverage=self._session.ledger.leverage,
                    spec=spec,
                    snapshot=None,
                )
                contracts, merged_detail = merged if merged is not None else (0, "몫 계약 수 모름")
                if contracts <= 0:
                    box.failed(want.ticket)
                    self._log.warning(
                        "live_limit_entry_merged_liq",
                        payload={"ticket": want.ticket, "detail": merged_detail[:200]},
                    )
                    continue
                sent = await self._orders.submit_order(
                    limit_entry_order(
                        waiting,
                        self.instrument,
                        contracts,
                        want.price,
                        leg=int(want.ticket.rsplit(":", 1)[-1]),
                        run=self._run_key,
                        # ⭐ 룰이 선언하면 poc — 크로스 거부로 메이커 요율 보장 (T60 축④).
                        #   거부는 아래 except 로 떨어져 다음 판정에서 재시도된다.
                        post_only=self._session.post_only_entry,
                    )
                )
            except Exception as exc:
                box.failed(want.ticket)
                self.failures += 1
                self.last_error = f"지정가 진입 거절: {exc}"[:200]
                # 🔴 **거절은 값을 남겨야 진단이 된다** (2026-08-29).
                #
                #    post-only 거절 18건이 났는데, 남은 것이 "거절됐다" 뿐이라 원인을
                #    사후에 못 좁혔다 — `raw_json` 은 `{}` 였고 컨테이너 로그는 재기동에
                #    날아갔다. 그래서 **다음 한 건이면 갈리도록** 세 값을 같이 남긴다:
                #
                #      물러선 폭(plan)  원장이 계획한 평단이 종가에서 얼마나 물러났나
                #      나간 폭(leg)     실제로 거래소에 나간 지정가가 얼마나 물러났나
                #
                #    둘이 다르면 손실 지점은 **사다리**이고, 둘 다 0 이면 **탐지기 위쪽**이다.
                #    실측 대조군: 탐지기는 80,216.23 을 내는데 나간 값은 80,457.60(종가)였다.
                #
                # ⚠️ 진단이 주문 경로를 멈추면 안 된다 (절대 규칙 #8-1) — 값을 못 구하면
                #    그 칸만 비우고 간다.
                await self._note_order(
                    waiting.trade_id,
                    role=f"진입{want.ticket[-1]}",
                    status="rejected",
                    price=want.price,
                    error=str(exc)[:180],
                    raw=self._entry_forensics(want, waiting),
                )
                self._log.error(
                    "live_limit_entry_failed",
                    payload={
                        "ticket": want.ticket,
                        "error": str(exc)[:200],
                        **self._entry_forensics(want, waiting),
                    },
                )
                continue
            self.orders += 1
            box.sent(want.ticket, str(sent.broker_order_id or ""))
            await self._note_order(
                waiting.trade_id,
                role=f"진입{want.ticket[-1]}",
                status=sent.status.value,
                order_id=str(sent.broker_order_id or ""),
                contracts=str(contracts),
                price=want.price,
            )

    def _entry_forensics(self, want: Want, waiting: TradeRecord) -> dict[str, object]:
        """지정가 진입이 거절됐을 때 **원인을 가르는 값들**.

        Args:
            want: 거래소로 나간 주문 희망 (`price` · `long`).
            waiting: 원장의 대기 매매 (`entry` = 계획 평단).

        Returns:
            `{close, plan, sent, plan_pct, leg_pct, long}`. 못 구한 칸은 뺀다.

        Note:
            🔴 **`plan_pct` 와 `leg_pct` 가 이 함수의 존재 이유다.** 진입 지정가는 종가에서
            `entry_offset_pct`(0.30%) 만큼 물러나 있어야 한다 — 롱은 아래, 숏은 위. 그
            값이 사라지면 지정가가 **종가 그대로** 나가고, post-only 는 호가를 넘는 순간
            거부하므로 진입이 동전 던지기가 된다.

            ⚠️ 두 값을 **따로** 재는 이유: 원장까지는 물러나 있는데 나간 값만 종가면
            손실 지점이 사다리이고, 둘 다 0 이면 탐지기 위쪽이다. 하나만 재면 그 구분이
            안 되고, 구분이 안 되면 다음 거절에서도 똑같이 못 좁힌다.

            ⛔ 조회·계산이 실패해도 **던지지 않는다** — 진단 때문에 주문 경로가 멈추는
            것은 규칙 #8-1 위반이다.
        """
        out: dict[str, object] = {
            "sent": str(want.price),
            "plan": str(waiting.entry),
            "long": want.long,
        }
        try:
            rows = self._feed.observed(self.entry)
            close = rows[-1].close if rows else None
            if close is None or close <= 0:
                return out
            out["close"] = str(close)
            out["plan_pct"] = f"{(waiting.entry / close - 1) * 100:+.4f}"
            out["leg_pct"] = f"{(want.price / close - 1) * 100:+.4f}"
        except Exception as exc:  # 진단이 주문을 막지 않는다 (규칙 #8-1)
            out["forensics_error"] = str(exc)[:100]
        return out

    async def _resize_stop(self) -> None:
        """다리가 더 채워졌으면 손절 수량을 **늘린다** (T19).

        Note:
            🔴 **사다리에서 가장 위험한 자리다.** 다리1 만 채워진 상태로 손절을 걸었는데
            나중에 다리2 가 채워지면, 손절이 **절반만 덮어** 나머지 절반이 무방비로
            남는다. 그 상태는 조용하다 — 포지션도 있고 손절도 있으니 화면상 정상이다.

            ⭐ Gate 조건부는 포지션 전량을 닫는 형태로 걸리므로(`size=0` · `close=true`)
            수량이 자동으로 따라온다. 그래도 **다시 건다** — 어댑터가 바뀌거나 부분
            수량으로 걸리는 구현에서 조용히 뚫리는 것을 막는다.

            ⚠️ 값은 원장이 정한다 (절대 규칙 #4). 여기서는 **다시 걸기만** 한다.
        """
        box = self._mailbox
        if box is None:
            return
        held = next(
            (item for item in self._session.ledger.records if item.outcome is Outcome.OPEN),
            None,
        )
        if held is None:
            return
        seen = self._stopped_at.get(held.trade_id)
        if seen == held.filled_ratio:
            return
        self._stopped_at[held.trade_id] = held.filled_ratio
        if seen is not None:
            self._log.info(
                "live_stop_resized",
                payload={
                    "trade_id": held.trade_id,
                    "was": str(seen),
                    "now": str(held.filled_ratio),
                    "note": "다리가 더 채워졌다 — 손절을 다시 건다",
                },
            )
        await self._guard_stop()

    async def _apply_half(self) -> None:
        """원장이 **신호 반익**을 적었으면 거래소에서도 절반을 던다 (사고 ③-b).

        Note:
            🔴 **원장과 거래소가 다른 말을 하고 있었다.** 원장은 *"절반 뺐다"* 고
            적는데 거래소에는 주문이 안 나갔다. 1차 익절 지정가는 **계획가**에 걸려
            있고 신호 반익은 그 가격에 닿지 않은 채로 나는 사건이라, 영영 안 채워진다.

            ⇒ 둘 중 하나는 거짓말이고, 고칠 쪽은 **집행**이다 — 매매법이 *"하락 추세전환
              신호가 있을 경우 절반 익절"* 이라고 말하기 때문이다 (사용자 흐름 ⑤).

            ⭐ **목표 도달 반익은 여기 오지 않는다.** 그쪽은 지정가가 실제로 채워져서
              난 사건이므로 거래소가 이미 처리했다 — `half_by` 가 그 둘을 가른다.

            ⚠️ **1차 익절 지정가를 먼저 취소한다.** 안 하면 나중에 가격이 계획가에
              닿았을 때 이미 없는 절반을 또 줄이려 한다.

            ⛔ 실패해도 던지지 않는다. 반익은 이익 쪽 행동이라 못 해도 포지션은 손절이
              지킨다 (익절 실패와 같은 등급 — 절대 규칙 #8-1).
        """
        if self.observe_only:
            return
        if self._shared:
            # ⛔ 몫 다리는 반익이 없다(`share_mode_faults` 가 막는다). 그래도 원장이 적었으면
            #    갈린 것이다 — 몫 크기의 반을 추정해 덜지 않고 사람에게 말한다.
            for item in self._session.ledger.records:
                if (
                    item.outcome is Outcome.OPEN
                    and item.half_by is HalfBy.SIGNAL
                    and item.trade_id not in self._halved
                ):
                    self._halved.add(item.trade_id)
                    self.failures += 1
                    self.last_error = (
                        f"몫 모드에 신호 반익이 적혔다 — 거래소는 그대로다 ({item.trade_id})"[:200]
                    )
                    self._log.error(
                        "live_share_half_unsupported", payload={"trade_id": item.trade_id}
                    )
            return
        held = next(
            (item for item in self._session.ledger.records if item.outcome is Outcome.OPEN),
            None,
        )
        if held is None or held.half_at is None or held.half_by is not HalfBy.SIGNAL:
            return
        if held.trade_id in self._halved:
            return
        self._halved.add(held.trade_id)
        if not isinstance(self._orders, PositionAware):
            return
        try:
            snapshot = await self._orders.position_snapshot(self.instrument)
            size = abs(int(Decimal(str(snapshot.get("size", "0")))) if snapshot else 0)
            half = size // 2
            if half <= 0:
                self._log.warning(
                    "live_half_too_small",
                    payload={"trade_id": held.trade_id, "size": size},
                )
                return
            # ⭐ 걸려 있던 1차 익절을 거둔다 — 그 절반은 지금 나간다.
            #    🔴 1차 익절은 다리 **1** 이고(`take_profit_orders`) 거래소 text 는 콜론이 `-` 다.
            #    예전 비교(다리 0 · 콜론 그대로)는 한 번도 맞지 않았다 (T321).
            #    🔴 T831(Fable 점검 10번) — 판 표식과 무관하게 매매 id 앞자리 + `-tp-1` 로 찾는다.
            #    지금 표식과 정확히 같아야 했을 때는 펀드 전환 · 되살리기로 표식이 바뀐 매매의 1 차
            #    익절이 남아, 신호 반익 뒤 남은 절반을 1 차 가격에 닫았다.
            if isinstance(self._orders, OrdersAware):
                for row in await self._orders.open_orders(self.instrument):
                    text = str(row.get("text", ""))
                    if self._is_trade_order(text, held) and text.endswith("-tp-1"):
                        with contextlib.suppress(Exception):
                            await self._orders.cancel_order(str(row["id"]))
            done = await self._orders.submit_order(
                close_order(held, self.instrument, half, run=self._run_key, revision=1)
            )
            self.orders += 1
            await self._note_order(
                held.trade_id,
                role="신호반익",
                status=done.status.value,
                order_id=str(done.broker_order_id or ""),
                contracts=str(half),
                price=held.half_price,
            )
            self._fired("signal_half", f"전환 신호로 {half} 계약을 덜었다")
        except Exception as exc:
            self.failures += 1
            self.last_error = f"신호 반익 실패: {exc}"[:200]
            self._log.error(
                "live_signal_half_failed",
                payload={
                    "trade_id": held.trade_id,
                    "error": str(exc)[:200],
                    "note": "원장은 절반을 뺐다고 적었는데 거래소는 전량이다 — 갈렸다",
                },
            )
            await self._note_order(
                held.trade_id, role="신호반익", status="rejected", error=str(exc)[:180]
            )

    # ── 잠그기(시장 · 코인 상태 일부 확정 · T1060) ───────────────────────────────────────────
    #
    # 세션이 잠그기 줄(`TradeRecord.locks`)에 "남은 처음 계약의 몫을 이 시각 종가에 확정" 을 적으면
    # 러너가 그 몫만 줄이기 전용 시장가로 판다 — 줄 차례대로(앞 줄이 끝나야 다음 줄 · 남은 계약으로
    # 다음 몫을 셈한다). 계약 = 그때 남은 처음 계약 x 선언 몫(내림) · 1 계약이 안 되면 그 줄을
    # 건너뛴 줄로(`lock:<이름>:small` 로 셈). 판 뒤 몫(`frac`)은 판 계약 ÷ 처음 계약으로 고쳐
    # 적는다(원장 손익 = 거래소 손익). 몫 모드면 그 몫의 손절 · 목표 주문 크기가 걸음 꼬리의
    # 손절 점검(`_guard_stop`) · 목표 점검(`_ensure_share_targets`)에서 남은 크기로 다시 걸린다.
    # 순서: 보낸다고 먼저 적고(`sent`) → 보내고 → 체결 계약 · 평단을 그 줄에 붙인다. 응답을 못
    # 받았으면 다음 번에 거래소 이력을 먼저 본다(#6 · 이름 = `{뿌리}:lock{줄}:{시도}`).
    # 🔴 리스크를 줄이는 행동이라 늦어도 버리지 않는다(규칙 #8-1). 포지션이 이미 없거나 거듭 체결
    #    0 이면 그 줄을 건너뛴 줄로 적는다(몫 0 · 원장 손익 = 거래소 손익).

    async def _inject_market_lock(self, now: datetime, at: datetime | None = None) -> None:
        """잠그기의 바깥 값을 세션에 넣는다 — 선언한 판 · 볼 보유가 있을 때만 (T1060).

        Args:
            now: 지금(UTC).
            at: 점검 시각(봉 사이 점검 · 다시 보기는 그 시각) — 없으면 `now` 를 정시로 내린 시각.

        Note:
            시장 잠그기: 시장 펀딩 순위(엔진 작업이 적은 정산 줄 · 같은 프로세스의 판들이 정산마다
            한 번만 · `lock_ranks_now`) · 기준 BTC 1H 종가(판들이 한 번만 · `ref_rows`).
            코인 펀딩 잠그기: 그 코인 정산 펀딩(공개 원천 · `coin_funding_now`) — 가격 쪽이 켜질 수
            있을 때만 묻는다(`Session.coin_funding_wanted` · 호출량). 볼 보유가 없으면
            (`Session.lock_due` 거짓) 아무것도 안 받는다(호출량 0). 🔴 못 받은 값은 비운다 = 모름 →
            세션이 그 점검을 확정하지 않고 세며 러너가 잠깐 뒤 다시 본다(`_keep_hour_clock`).
        """
        locks: dict[str, MarketLock] = {
            rule.funding.table_market: rule
            for book in self._session.playbooks
            if (rule := cast("MarketLock | None", getattr(book, "market_lock", None))) is not None
        }
        coins = [
            rule
            for book in self._session.playbooks
            for rule in cast("tuple[CoinLock, ...]", getattr(book, "coin_locks", ()) or ())
            if isinstance(rule, CoinFundingLock)
        ]
        if not locks and not any(
            getattr(book, "coin_locks", ()) or () for book in self._session.playbooks
        ):
            return
        self._session.lock_retry = True
        if not self._session.lock_due():
            return
        if locks:
            await self._inject_lock_market(locks, now)
        if coins:
            edge = floor_hours(now, 1) if at is None else at
            funding = None
            if self._session.coin_funding_wanted(edge):
                hours = max(rule.fund_hours for rule in coins) + COIN_FUNDING_PAD_HOURS
                try:
                    funding = await coin_funding_now(
                        coins[0].fund_source, self.instrument.symbol, edge, hours
                    )
                except Exception as exc:
                    self._log.warning(
                        "live_coin_funding_unreadable", payload={"error": str(exc)[:140]}
                    )
            self._session.coin_funding = funding

    async def _inject_lock_market(self, locks: dict[str, MarketLock], now: datetime) -> None:
        """시장 잠그기의 시장 값 — 순위 열 · 기준 BTC 1H 종가 (`_inject_market_lock` 의 한 갈래)."""
        ranks: dict[str, tuple[tuple[datetime, Decimal | None], ...]] = {}
        for key, lock in locks.items():
            try:
                got = await lock_ranks_now(lock.funding, now)
            except Exception as exc:
                got = None
                self._log.warning("live_lock_ranks_unreadable", payload={"error": str(exc)[:140]})
            if got is not None:
                ranks[key] = got
        self._session.market_lock_ranks = ranks
        hours = max(lock.ref_hours for lock in locks.values())
        ref = dc_replace(self.instrument, symbol="BTC_USDT", name="BTC 무기한 (기준)")
        edge = floor_hours(now, 1)
        closes: dict[datetime, Decimal] | None = None
        for attempt in range(LOCK_REF_TRIES):
            try:
                rows = await ref_rows(self._quotes, ref, hours + 4, now, frame=Timeframe.H1)
                closes = {
                    row.ts + timedelta(hours=1): row.close
                    for row in rows
                    if row.ts + timedelta(hours=1) <= now
                }
            except Exception as exc:
                self._log.warning("live_lock_ref_unreadable", payload={"error": str(exc)[:140]})
            if closes is not None and edge in closes:
                break
            if attempt + 1 < LOCK_REF_TRIES:
                # 방금 닫힌 봉을 거래소가 아직 안 냈다 — 잠깐 뒤 다시(그 봉이 든 때만 기억한다).
                await asyncio.sleep(LOCK_REF_WAIT)
        self._session.market_lock_ref = closes

    async def _apply_lock(self) -> None:
        """세션이 적은 잠그기 줄을 거래소에서도 판다 (T1060).

        Note:
            체결 계약이 아직 없는 줄마다 줄 차례대로 한 번. 한 매매에서 터져도 다음 매매는 본다
            (리스크를 줄이는 행동 · 규칙 #8-1).
        """
        if self.observe_only:
            return
        pending = [
            item
            for item in self._session.ledger.records
            if item.outcome is Outcome.OPEN and any(_lock_pending(part) for part in item.locks)
        ]
        for held in pending:
            try:
                await self._apply_lock_parts(held)
            except Exception as exc:
                self.failures += 1
                self.last_error = f"잠그기 실패: {exc}"[:200]
                self._log.error(
                    "live_lock_raised",
                    payload={"trade_id": held.trade_id, "error": str(exc)[:200]},
                )
                self._defer_lock(held, "예외")

    async def _apply_lock_parts(self, held: TradeRecord) -> None:
        """한 매매의 안 판 잠그기 줄을 차례로 — 한 줄이 미뤄지면 뒤 줄은 다음 번에 본다."""
        index = 0
        while True:
            live = self._ledger_record(held)
            if live.outcome is not Outcome.OPEN or index >= len(live.locks):
                return
            if not _lock_pending(live.locks[index]):
                index += 1
                continue
            if not await self._apply_lock_one(live, index):
                return
            index += 1

    async def _apply_lock_one(self, held: TradeRecord, index: int) -> bool:
        """잠그기 줄 하나 — `_apply_lock` 의 본체.

        Args:
            held: 보유 기록(줄 `index` 가 아직 체결 계약이 없다).
            index: 잠그기 줄 번호.

        Returns:
            이 줄이 끝났으면(팔았음 · 거뒀음) 참 · 미뤘으면 거짓.
        """
        if not isinstance(self._orders, PositionAware):
            return False
        part = held.locks[index]
        sent_key = (held.trade_id, index)
        if part.sent:
            found = await self._recover_lock(held, index)
            if found is None:
                self._defer_lock(held, "주문 이력을 못 읽었다 — 다시 보내지 않고 다시 묻는다")
                return False
            if found:
                return True
            sent = self._lock_sent_mono.get(sent_key)
            if sent is not None and time.monotonic() - sent < SHARE_FRESH_S:
                self._defer_lock(
                    held, "방금 보낸 확정이 이력에 아직 없다", after=SHARE_STALE_RETRY_S
                )
                return False
            # 보냈는데 이력에 체결이 없다 — 줄이는 주문이라 다시 낸다(안 내면 원장이 갈린다).
        try:
            snapshot = await self._orders.position_snapshot(self.instrument)
            size = held_size(snapshot)
        except Exception as exc:
            self._log.warning(
                "live_lock_unreadable", payload={"trade_id": held.trade_id, "error": str(exc)[:140]}
            )
            self._defer_lock(held, "포지션 조회 실패")
            return False
        long = held.direction is Direction.LONG
        if size == 0 or (size > 0) != long:
            self._undo_lock(held, index, "거래소에 같은 방향 포지션이 없다")
            return True
        sold = sum(item.contracts for item in held.locks[:index])
        base = held.contracts
        if base <= 0 and self._shared:
            with contextlib.suppress(Exception):
                base = await self._recover_share_contracts(held)
            if base <= 0:
                self._defer_lock(held, "몫 계약 수를 모른다")
                return False
        if base <= 0:
            # 단독 판 — 진입 계약 수를 모르면 포지션 + 앞 줄이 판 것 - 불타기 몫이 처음 계약이다.
            base = max(0, abs(size) + sold - held.add_contracts)
        want = int((Decimal(base - sold) * part.share).to_integral_value(rounding=ROUND_FLOOR))
        if want <= 0:
            self._count_lock(part.rule, "small")
            self._undo_lock(held, index, f"남은 계약 {base - sold} x {part.share} < 1")
            return True
        if self._shared:
            others = sum(
                self._share_contracts(item)
                for item in self._session.ledger.records
                if item.outcome is Outcome.OPEN and item.trade_id != held.trade_id
            )
            avail = abs(size) - others
        else:
            avail = abs(size)
        qty = min(want, avail)
        if qty <= 0:
            self._undo_lock(held, index, f"이 몫 계약이 거래소에 없다(거래소 {abs(size)})")
            return True
        live = self._ledger_record(held)
        sent_rec = _with_part(live, index, sent=True)
        self._session.ledger.replace(sent_rec)
        await self._persist()
        self._lock_sent_mono[sent_key] = time.monotonic()
        filled = 0
        paid = Decimal(0)
        failure: Exception | None = None
        left = qty
        for attempt in range(SHARE_CLOSE_ATTEMPTS):
            try:
                done = await self._orders.submit_order(
                    lock_order(
                        sent_rec,
                        self.instrument,
                        left,
                        run=self._run_key,
                        attempt=attempt,
                        part=index,
                    )
                )
            except Exception as exc:
                failure = exc
                break
            self.orders += 1
            got = self._filled_of(done, left)
            if got > 0:
                price = Decimal(str(done.average_price)) if done.average_price else part.price
                filled += got
                paid += price * got
            left -= got
            if left <= 0:
                break
        if filled <= 0:
            tries = self._lock_tries.get(sent_key, 0) + 1
            self._lock_tries[sent_key] = tries
            detail = str(failure) if failure is not None else "체결 0(IOC 가 호가를 못 만남)"
            self.failures += 1
            self.last_error = f"잠그기 체결 0: {detail}"[:200]
            self._log.error(
                "live_lock_unfilled",
                payload={
                    "trade_id": held.trade_id,
                    "rule": part.rule,
                    "contracts": qty,
                    "tries": tries,
                    "error": detail[:200],
                    "note": "줄이는 주문 — 곧 거래소 이력을 보고 다시 낸다",
                },
            )
            await self._note_order(
                held.trade_id, role="일부확정", status="rejected", error=detail[:180]
            )
            if tries >= LOCK_GIVE_UP_TRIES:
                self._undo_lock(held, index, f"{tries} 번 체결 0")
                return True
            self._defer_lock(held, "체결 0")
            return False
        if filled < qty:
            self._log.warning(
                "live_lock_partial",
                payload={
                    "trade_id": held.trade_id,
                    "rule": part.rule,
                    "filled": filled,
                    "wanted": qty,
                    "note": "일부만 팔렸다 — 판 만큼만 몫으로 적는다",
                },
            )
        await self._record_lock(
            held.trade_id, index, filled, paid / Decimal(filled), base=base, want=want
        )
        return True

    async def _recover_lock(self, held: TradeRecord, index: int) -> bool | None:
        """보냈는데 결과를 모르는 잠그기를 **거래소 주문 이력에서** 찾는다 (규칙 #6).

        Args:
            held: `sent` 이고 체결 계약이 안 적힌 줄이 있는 보유 기록.
            index: 그 줄 번호.

        Returns:
            찾아서 붙였으면 참 · 이력에 이 줄의 체결이 없으면 거짓 · 이력을 못 읽으면 None.
        """
        if not hasattr(self._orders, "recent_orders"):
            return False
        try:
            rows = cast(
                "list[dict[str, str]]",
                await self._orders.recent_orders(self.instrument),  # type: ignore[attr-defined]
            )
        except Exception as exc:
            self._log.warning(
                "live_lock_recover_unreadable",
                payload={"trade_id": held.trade_id, "error": str(exc)[:140]},
            )
            return None
        kind = lock_kind(index)
        filled = 0
        paid = Decimal(0)
        for row in rows:
            if _kind_after_trade(str(row.get("text", "")), held.trade_id) != kind:
                continue
            try:
                size = abs(int(Decimal(str(row.get("size") or 0))))
                left = abs(int(Decimal(str(row.get("left") or 0))))
                fill = Decimal(str(row.get("fill_price") or 0))
            except Exception:
                continue
            if size - left > 0 and fill > 0:
                filled += size - left
                paid += fill * (size - left)
        if filled <= 0:
            return False
        await self._record_lock(
            held.trade_id, index, filled, paid / Decimal(filled), base=held.contracts, want=None
        )
        return True

    async def _record_lock(
        self,
        trade_id: str,
        index: int,
        contracts: int,
        fill: Decimal,
        *,
        base: int,
        want: int | None,
    ) -> None:
        """잠그기 체결을 그 줄에 붙인다 — 판 계약 · 평단(관측) · 몫(판 계약 ÷ 처음 계약) (T1060).

        Args:
            trade_id: 매매 id.
            index: 잠그기 줄 번호.
            contracts: 판 계약 수.
            fill: 체결 평단.
            base: 처음 계약 수(몫의 분모).
            want: 팔려던 계약 수(로그용 · 이력에서 되찾았으면 None).
        """
        live = next(
            (item for item in self._session.ledger.records if item.trade_id == trade_id), None
        )
        if live is None or index >= len(live.locks):
            return
        frac = Decimal(contracts) / Decimal(base) if base > 0 else live.locks[index].frac
        done = _with_part(live, index, sent=True, contracts=contracts, fill=fill, frac=frac)
        self._session.ledger.replace(done)
        self._lock_tries.pop((trade_id, index), None)
        part = done.locks[index]
        self._fired("market_lock", f"잠그기 {part.rule} {contracts} 계약 @ {fill}")
        self._log.info(
            "live_lock_filled",
            payload={
                "trade_id": trade_id,
                "rule": part.rule,
                "contracts": contracts,
                "wanted": want,
                "base": base,
                "frac": str(part.frac),
                "fill": str(fill),
                "decided": str(part.price),
                "at": part.at.isoformat(),
                "left": self._share_contracts(done) if self._shared else None,
                "note": "남은 몫 손절 · 목표는 그대로(몫 모드는 걸음 꼬리 점검이 크기를 다시 건다)",
            },
        )
        await self._note_order(
            trade_id, role="일부확정", status="filled", contracts=str(contracts), price=fill
        )
        await self._persist()

    def _undo_lock(self, held: TradeRecord, index: int, why: str) -> None:
        """잠그기 줄을 **건너뛴 줄로** 적는다 — 거래소에서 팔 수 없게 된 때 (T1060).

        Args:
            held: 보유 기록.
            index: 잠그기 줄 번호.
            why: 까닭(로그 · 줄의 `skipped`).

        Note:
            판 계약이 있으면 건드리지 않는다. 줄은 남기고 몫만 0 으로(원장 손익이 거래소 손익과
            같게) — 그 잠그기는 그 매매에서 한 번 쓴 것이다(매매마다 한 번 · 다시 켜져도 안 판다).
        """
        live = self._ledger_record(held)
        if index >= len(live.locks) or live.locks[index].contracts > 0:
            return
        rule = live.locks[index].rule
        self._session.ledger.replace(
            _with_part(live, index, frac=Decimal(0), sent=False, skipped=why[:60] or "skipped")
        )
        self._lock_tries.pop((held.trade_id, index), None)
        self._fired("market_lock_undone", f"{rule} — {why}"[:160])
        self._log.warning(
            "live_lock_undone",
            payload={
                "trade_id": held.trade_id,
                "rule": rule,
                "why": why[:160],
                "note": "잠그기를 거래소에서 못 판다 — 원장의 그 줄을 거뒀다",
            },
        )

    def _count_lock(self, rule: str, what: str) -> None:
        """잠그기 집행 셈을 세션 깔때기에 더한다(`lock:<이름>:<무엇>`)."""
        funnel = getattr(self._session, "funnel", None)
        if isinstance(funnel, dict):
            key = f"lock:{rule}:{what}"
            board = cast("dict[str, int]", funnel)
            board[key] = board.get(key, 0) + 1

    def _defer_lock(
        self, held: TradeRecord, why: str, *, after: float = EXIT_RETRY_BACKOFF_S
    ) -> None:
        """이번 잠그기를 **미룬다** — 감시 루프가 곧 다시 낸다 (T1060 · 버리지 않는다).

        Args:
            held: 보유 기록.
            why: 까닭(로그).
            after: 다시 볼 때까지의 초.
        """
        self._lock_retry_at = time.monotonic() + after
        self._log.warning(
            "live_lock_deferred",
            payload={
                "trade_id": held.trade_id,
                "why": why[:160],
                "note": "잠그기를 미뤘다 — 곧 다시 낸다(줄이는 행동이라 버리지 않는다)",
            },
        )

    async def _retry_deferred_locks(self) -> None:
        """미룬 잠그기를 **걸음을 기다리지 않고** 다시 낸다 — 감시 루프가 부른다 (T1060)."""
        at = self._lock_retry_at
        if at is None or at > time.monotonic() or self._stepping.locked():
            return
        async with self._stepping:
            self._lock_retry_at = None
            await self._apply_lock()
            await self._guard_stop()
            await self._ensure_share_targets()
            await self._persist()

    async def _retry_cluster_exits(self) -> None:
        """무리 답을 몰라 미룬 보유를 **걸음을 기다리지 않고** 다시 묻는다 (T1275 D · 감시 루프).

        Note:
            판마다 따로 걷기 때문에, 정시 걸음에서 다른 구성원 판이 그 봉을 아직 못 받았으면
            무리 답이 모름이다(세션이 `cluster_waiting` 에 남긴다). 여기서 몇 초마다 다시 묻고,
            걸렸으면 원장이 신호 청산으로 닫은 몫을 거래소에서도 바로 닫는다(`_apply_exit`).
            무리 단위 청산은 **위험을 줄이는 행동**이다(#8-1) — 저장 · 로그가 실패해도 청산
            주문은 먼저 나간다. 걸음이 도는 중이면 다음 틱에(걸음이 같은 점검을 다시 묻는다).
            미룬 것이 없으면 아무것도 안 한다.

            🔴 닫힌 몫은 세션이 돌려준 값이 아니라 **원장**으로 가린다 — 세션이 원장을 닫은 뒤
            저널 적재에서 던져도 그 몫은 거래소에서 닫고, 오류는 끝에 다시 던진다(감시 루프가
            `live_exit_watch_failed` 로 남긴다 · #8-1 · T1275 호출 5 시험이 찾음).
        """
        if self._session.cluster_waiting is None or self._stepping.locked():
            return
        async with self._stepping:
            shares = [r for r in self._session.ledger.records if r.outcome is Outcome.OPEN]
            fault: Exception | None = None
            try:
                self._session.cluster_recheck()
            except Exception as exc:
                fault = exc
            closed = [
                share.trade_id
                for share in shares
                if (now := self._session.ledger.find(share.trade_id)) is not None
                and now.outcome is not Outcome.OPEN
            ]
            if closed:
                self._exit_failed = None
                await self._apply_exit(shares[0], shares=shares)
                with contextlib.suppress(Exception):
                    self._log.info(
                        "live_cluster_exit_retry",
                        payload={"closed": closed, "note": "무리 답이 늦게 섰다"},
                    )
                await self._guard_stop()
                await self._ensure_share_targets()
                await self._persist_funnel()
                await self._persist()
            if fault is not None:
                raise fault

    def _hour_rules(self) -> tuple[int | None, int | None]:
        """봉 사이 정시 시계가 볼 간격(초) — (확정 점검 · 개장 점검 봉). 선언 없으면 None."""
        locks = [
            rule
            for book in self._session.playbooks
            if (rule := cast("MarketLock | None", getattr(book, "market_lock", None))) is not None
        ]
        adds = [
            rule
            for book in self._session.playbooks
            if (rule := cast("OpenBarAdd | None", getattr(book, "open_bar_add", None))) is not None
        ]
        hours = [lock.check_hours for lock in locks] + [
            rule.check_hours
            for book in self._session.playbooks
            for rule in cast("tuple[CoinLock, ...]", getattr(book, "coin_locks", ()) or ())
        ]
        lock_s = min(hours) * 3600 if hours else None
        add_s = min(interval_seconds(add.timeframe) for add in adds) if adds else None
        return lock_s, add_s

    def _lock_frames(self) -> tuple[Timeframe, ...]:
        """코인 RSI 잠그기가 보는 봉 축 — 급전에 있는 것만(없으면 세션이 모름으로 센다)."""
        frames = {
            rule.frame
            for book in self._session.playbooks
            for rule in cast("tuple[CoinLock, ...]", getattr(book, "coin_locks", ()) or ())
            if isinstance(rule, CoinRsiLock)
        }
        return tuple(
            frame
            for frame in sorted(frames, key=interval_seconds)
            if frame in self._feed.timeframes
        )

    def _hour_due(self, mark: float, lock_s: int | None, add_s: int | None) -> tuple[bool, bool]:
        """이 시각에 봉 사이 점검을 할까 — (시장 일부 확정 · 개장 점검 봉 더 싣기).

        Args:
            mark: 정시(유닉스 초).
            lock_s: 확정 점검 간격(초 · 선언 없으면 None).
            add_s: 점검 봉 축 간격(초 · 선언 없으면 None).

        Returns:
            둘 다 거짓이면 깨우지 않는다. 걷는 축 마감 시각은 마감 걸음(`_settle`)이 보므로 늘
            거짓이다 · 걷는 축이 그 간격보다 굵지 않은 판(1H 판)도 거짓이다(걸음이 매번 본다).
            볼 보유가 없으면 거짓(조회 0) — 더 싣기는 그 시장의 점검 봉이 이 시각에 닫힐 때만 참.
        """
        axis = interval_seconds(self.entry)
        if int(mark) % axis == 0:
            return False, False
        lock = (
            lock_s is not None
            and axis > lock_s
            and int(mark) % lock_s == 0
            and self._session.lock_due()
        )
        add = (
            add_s is not None
            and axis > add_s
            and int(mark) % add_s == 0
            and self._session.open_add_due(datetime.fromtimestamp(mark, UTC))
        )
        return lock, add

    async def _keep_hour_clock(self) -> None:
        """걷는 축 사이 정시에 판을 깨워 확정 점검 · 개장 점검 봉 더 싣기를 본다 (T1060 · T1045 D).

        Note:
            걷는 축이 점검 간격보다 굵은 판(4H 판의 1H 점검)은 걷기 마감 걸음만으로는 점검 시각을
            못 본다 — 걷기 마감이 아닌 정시마다, **볼 보유가 있을 때만** 깨운다(없으면 조회 0 ·
            `_hour_due`). 걷기 마감 시각은 마감 걸음(`_settle`)이 본다.

            🔴 개장 점검 봉 더 싣기(T1045 D)는 이 시계 전에는 4H 판에서 한 번도 못 나갔다 — 마감
            걸음이 점검 봉 끝(서머타임 14 시 · 표준시 15 시 UTC)보다 한두 시간 뒤(16 시)에 판정해
            러너가 늘 `ADD_STALE`(30 분)로 버렸다(T1060 확인 · 연구는 점검 봉 종가에 더 판다).

            확정 점검은 입력(정산 줄 · 기준 봉 · 점검 봉)이 늦어 모름이면 세션이 `lock_waiting` 에
            남기고, 이 시계가 `LOCK_RETRY_S` 마다 `LOCK_RETRY_WINDOW_S` 동안 같은 점검을 다시 본다
            (정산 시각의 점검은 그 정산 줄이 몇 분 늦게 적힌다). 선언 없는 판은 바로 끝난다.
        """
        lock_s, add_s = self._hour_rules()
        ticks = [span for span in (lock_s, add_s) if span is not None]
        if not ticks:
            return
        tick = min(ticks)
        while True:
            try:
                waiting = self._session.lock_waiting if lock_s is not None else None
                now = datetime.now(UTC).timestamp()
                if waiting is not None:
                    if now - waiting.timestamp() > LOCK_RETRY_WINDOW_S:
                        self._session.lock_give_up(waiting)
                        self._log.warning(
                            "live_lock_gave_up",
                            payload={
                                "at": waiting.isoformat(),
                                "note": "점검 입력이 끝내 안 왔다 — 그 점검은 확정 없이 끝낸다",
                            },
                        )
                        continue
                    await asyncio.sleep(LOCK_RETRY_S)
                    await self._hour_step(waiting, lock=True, add=False)
                    continue
                mark = now - now % tick + tick
                await asyncio.sleep(mark - now + LOCK_SETTLE_S)
                if add_s is not None:
                    self._inject_event_calendar()
                lock, add = self._hour_due(mark, lock_s, add_s)
                if lock or add:
                    await self._hour_step(datetime.fromtimestamp(mark, UTC), lock=lock, add=add)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self.failures += 1
                self.last_error = f"봉 사이 정시 점검: {exc}"[:200]
                self._log.error("live_hour_clock_failed", payload={"error": str(exc)[:200]})
                await asyncio.sleep(LOCK_RETRY_S)

    async def _hour_step(self, at: datetime, *, lock: bool, add: bool) -> None:
        """봉 사이 점검 한 번 — 5m 받기 · 확정(시장 값 · 점검 · 거래소) · 더 싣기(점검 · 주문).

        Args:
            at: 점검 시각(정시).
            lock: 시장 일부 확정 점검을 하나(T1060).
            add: 개장 점검 봉 더 싣기를 보나(T1045 D).

        Note:
            걸음과 같은 자물쇠 안에서 돈다(원장을 바꾼다). 걸음이 도는 중이면 잠깐 기다려 다시 보고,
            끝내 못 잡으면 남긴다 — 확정 점검은 세션이 아직 안 봤으면 다음 시계가 다시 건다.
            🔴 더 싣기는 점검 봉 5m 칸을 다 받았을 때만 본다 — 못 받은 채 보면 "모름" 으로 그
            점검 봉을 써 버린다(규칙 #8-1 · 리스크 증가 행동). 그때는 걷기 마감이 그 봉을 보고
            러너가 낡음으로 버린다(로그가 남는다).
        """
        for _ in range(STEP_REDO_TRIES):
            if not self._stepping.locked():
                break
            await asyncio.sleep(STEP_REDO_WAIT)
        else:
            self._log.warning(
                "live_hour_step_busy",
                payload={"at": at.isoformat(), "note": "걸음이 겹쳐 이번 점검을 미뤘다"},
            )
            return
        async with self._stepping:
            step = interval_seconds(STEP_FRAME)
            fresh = False
            for attempt in range(EARLY_REFRESH_TRIES):
                try:
                    await self.refresh(STEP_FRAME, force=True)
                except Exception as exc:
                    self._log.warning("live_hour_refresh_failed", payload={"error": str(exc)[:140]})
                rows = self._feed.observed(STEP_FRAME)
                if rows and rows[-1].ts.timestamp() + step >= at.timestamp():
                    fresh = True
                    break
                if attempt + 1 < EARLY_REFRESH_TRIES:
                    await asyncio.sleep(EARLY_SETTLE_S)
            if lock:
                # T1060 — 코인 RSI 잠그기는 그 축(4H) 봉으로 본다
                #   (다시 보기에서도 막 닫힌 봉을 받는다).
                for frame in self._lock_frames():
                    try:
                        await self.refresh(frame, force=True)
                    except Exception as exc:
                        self._log.warning(
                            "live_hour_refresh_failed",
                            payload={"frame": frame.value, "error": str(exc)[:140]},
                        )
                await self._inject_market_lock(datetime.now(UTC), at)
                self._session.lock_check(at)
                await self._apply_lock()
            if add and not fresh:
                self._log.warning(
                    "live_open_add_bars_stale",
                    payload={
                        "at": at.isoformat(),
                        "note": "점검 봉 5m 를 다 못 받아 더 싣기를 봉 사이에 안 본다",
                    },
                )
            elif add:
                self._session.open_add_check(at)
                await self._apply_add()
            await self._guard_stop()
            await self._ensure_share_targets()
            await self._persist_funnel()
            await self._persist()

    def _step_seq(self) -> int:
        """지금 걸음의 판정 봉 순번 — 메이커 청산 만료를 세는 단위 (T126)."""
        rows = self._feed.observed(self.entry)
        if not rows:
            return 0
        judge = self._session.playbook.timeframe
        return int(rows[-1].ts.timestamp()) // max(interval_seconds(judge), 1)

    async def _maker_exit_price(self, record: TradeRecord) -> Decimal | None:
        """청산 지정가 — 현재가에서 **유리한 쪽**으로 offset 만큼 (T126).

        Args:
            record: 닫으려는 원장 기록.

        Returns:
            눈금에 맞춘 지정가. 가격을 못 구하면 None (호출부가 시장가로 간다).

        Note:
            롱 청산은 파는 것이므로 현재가 **위**, 숏 청산은 사는 것이므로 **아래**다.
            그쪽이라야 post-only 가 즉시 크로스하지 않는다.

            ⚠️ 눈금 반올림은 `_on_tick` 의 손절 규약과 **반대 방향**이다. 손절은
            느슨한 쪽(롱=내림)으로 가지만, 청산 지정가는 크로스를 피해야 하므로
            롱은 **올림**이다 — 그래서 `long=` 을 뒤집어 넘긴다.
        """
        rows = self._feed.observed(self.entry)
        if not rows:
            return None
        px = rows[-1].close
        if px <= 0:
            return None
        long = record.direction is Direction.LONG
        off = self._session.playbook.maker_exit_offset
        want = px * (Decimal(1) + off) if long else px * (Decimal(1) - off)
        spec = await self._contract_spec()
        tick = Decimal(str(spec.get("order_price_round", "0.1")))
        return _on_tick(want, tick, long=not long)

    async def _expire_maker_exit(self) -> None:
        """메이커 청산이 안 채워졌으면 **시장가로 마무리한다** (T126 · 대가 ①).

        Note:
            🔴 **이 함수가 이 기능의 안전장치 전부다.** 지정가는 안 채워질 수 있고,
            청산 신호가 뜬 뒤의 보유는 계획에 없는 위험이다. `maker_exit_bars` 봉이
            지나면 무조건 던진다 — 값이 좋아질 때까지 기다리지 않는다.

            ⭐ 기다리는 동안에도 거래소측 조건부 손절은 걸려 있다 (무방비 아님).
            ⛔ 청산은 리스크 **감소** 행동이라 로그가 실패해도 집행한다 (#8-1).
        """
        if self.observe_only or not self._maker_exit:
            return
        if not isinstance(self._orders, PositionAware):
            return
        bars = self._session.playbook.maker_exit_bars
        now_seq = self._step_seq()
        for trade_id, (placed_seq, _size) in list(self._maker_exit.items()):
            record = next(
                (item for item in self._session.ledger.records if item.trade_id == trade_id),
                None,
            )
            try:
                snapshot = await self._orders.position_snapshot(self.instrument)
                size = held_size(snapshot)
            except Exception as exc:
                self._log.warning("maker_exit_snapshot_failed", payload={"error": str(exc)[:140]})
                continue
            if size == 0:  # 채워졌다 — 고아 정리를 이제 한다
                # 🔴 **실현손익을 실제 체결가로 교정한다** (자동 재구성 벽돌 1).
                #    원장은 신호가로 청산을 찍었는데 실제 체결은 오프셋·슬리피지만큼
                #    다르다 — 거래소가 진실이므로 실측 체결가로 맞춘다.
                with contextlib.suppress(Exception):
                    await self._correct_exit_to_fill(trade_id)
                self._maker_exit.pop(trade_id, None)
                self._log.info(
                    "maker_exit_filled",
                    payload={"trade_id": trade_id, "waited_bars": now_seq - placed_seq},
                )
                await sweep(self._orders, self.instrument, why="메이커 청산 체결")
                continue
            if now_seq - placed_seq < bars or record is None:
                continue  # 아직 기다린다
            # 만료 — 시장가로 던진다
            self._maker_exit.pop(trade_id, None)
            try:
                # 🔴 T831 — 포지션이 남아 있으면 `sweep` 은 아무것도 안 거둔다(0 일 때만). 그래서
                #    걸린 메이커 청산 지정가 · 익절 지정가(줄이기 전용)가 그대로라 시장가가
                #    `REDUCE_ONLY_FAIL` 로 거절될 수 있었다. 이 매매의 줄이는 **지정가만** 먼저
                #    거둔다 — 조건부 손절은 포지션을 지키므로 남긴다.
                await self._cancel_reduce_orders_of(record)
                done = await self._orders.submit_order(
                    close_order(record, self.instrument, abs(size), run=self._run_key, revision=1)
                )
                self.orders += 1
                self._correct_exit_from_response(trade_id, done)  # T831 — 응답 평단으로(요청 없음)
                self._log.warning(
                    "maker_exit_expired_to_market",
                    payload={
                        "trade_id": trade_id,
                        "waited_bars": now_seq - placed_seq,
                        "contracts": abs(size),
                        "note": "지정가가 안 채워졌다 — 계획대로 시장가로 마무리한다",
                    },
                )
                await self._note_order(
                    trade_id,
                    role="신호청산(만료시장가)",
                    status=done.status.value,
                    order_id=str(done.broker_order_id or ""),
                    contracts=str(abs(size)),
                )
                # 닫기가 먼저, 거두기가 나중이다 — 남은 조건부 손절 · 지정가 잔재(포지션 0 일 때만).
                await self._sweep_after_close("메이커 청산 만료")
            except Exception as exc:
                self.failures += 1
                self.last_error = f"메이커 청산 만료 시장가 실패 ({exc})"[:200]
                # 🔴 T831 — 다시 줄에 세운다. 예전에는 표에서 이미 뺀 뒤라 다시 시도하지 않아
                #    "원장 닫힘 · 거래소 보유" 로 남았다. 다음 걸음이 거래소 크기를 다시 읽어
                #    시장가를 다시 낸다(청산은 리스크 감소 행동 · 규칙 #8-1). 그 사이에도 조건부
                #    손절은 걸려 있다.
                self._maker_exit[trade_id] = (placed_seq, _size)
                self._log.error(
                    "maker_exit_expiry_failed",
                    payload={
                        "trade_id": trade_id,
                        "error": str(exc)[:140],
                        "note": "다음 걸음에 다시 시장가를 낸다",
                    },
                )

    async def _cancel_reduce_orders_of(self, record: TradeRecord) -> None:
        """이 매매의 **줄이기 전용 지정가**만 거둔다 — 조건부 손절은 남긴다 (T831).

        Args:
            record: 매매 기록.

        Note:
            ⛔ 실패해도 던지지 않는다 — 시장가가 거절되면 다음 걸음이 다시 한다. 다른 매매 · 진입
            지정가는 안 건드린다(매매 id 앞자리 + `is_reduce_only`).
        """
        if not isinstance(self._orders, OrdersAware):
            return
        try:
            rows = await self._orders.open_orders(self.instrument)
        except Exception as exc:
            self._log.warning("live_reduce_unreadable", payload={"error": str(exc)[:140]})
            return
        for row in rows:
            if str(row.get("is_reduce_only", "")) != "True":
                continue
            if not self._is_trade_order(str(row.get("text", "")), record):
                continue
            with contextlib.suppress(Exception):
                await self._orders.cancel_order(str(row.get("id", "")))

    async def _apply_add(self) -> None:
        """세션이 불타기를 판정했으면 거래소에 **같은 방향으로 한 번 더** 싣는다 (T308 ⑤).

        Note:
            🔴 **리스크 증가 행동이다**(절대 규칙 #8-1). 조금이라도 불확실하면 이번 추가를
            **버린다**(`add_held` 에 사유 · `add_exposure` 0 — 총 명목 상한이 없는 추가를 안 세게).
            원 포지션 · 손절은 그대로다.

            순서: 사유 확인(호가 마름 · 낙폭 브레이커 · 새 진입 멈춤 · 펀드 대기 · 늦음) →
            거래소 포지션이 같은 방향으로 있나 → 계약 수(진입과 같은 반올림 · 0 이면 버림) →
            **증거금 여유** → 보낸다고 먼저 적고(`add_sent`) → 시장가 → 체결을 원장에 붙인다.

            ⚠️ 응답 전에 죽거나 예외가 나면 `add_sent` 만 남는다 — 다음 걸음에 **거래소에 먼저
            묻고**(`_recover_add`) 다시 보내지 않는다(규칙 #6).
        """
        if self.observe_only:
            return
        if self._shared:
            # ⭐ T320 — 몫마다 따로 싣는다(불타기 계약은 그 몫에 붙고, 손절 점검이 몫 손절
            #    크기를 키운다).
            for item in [r for r in self._session.ledger.records if r.outcome is Outcome.OPEN]:
                await self._apply_add_one(item)
            return
        held = next(
            (item for item in self._session.ledger.records if item.outcome is Outcome.OPEN),
            None,
        )
        if held is None:
            return
        await self._apply_add_one(held)

    async def _apply_add_one(self, held: TradeRecord) -> None:
        """보유 기록 하나의 불타기 — `_apply_add` 의 본체 (T308 ⑤ · T320 몫 모드는 몫마다 부른다).

        Args:
            held: 보유 기록.
        """
        if held.add_at is None or held.add_exposure <= 0:
            return
        if held.add_contracts > 0 or held.add_held is not None:
            return
        if held.add_sent:
            await self._recover_add(held)
            return
        if not isinstance(self._orders, PositionAware):
            return
        if self.dry is not None:
            # 🔴 T852 B6 — "호가가 말랐다" 표식은 5 분마다 한 번 잰 값이라 최대 5 분 낡았다. 낡은
            #    표식으로 매매법이 정한 불타기를 버리지 않고 **지금 한 번 다시 잰다**(불타기는
            #    드물어 호출이 거의 안 는다). 다시 재도 말랐으면 규칙대로 버린다 — 미루지 않는다.
            with contextlib.suppress(Exception):
                await self.check_book()
        why = None
        if self.dry is not None:
            why = "book_dry"
        elif self._session.ledger.tripped_at:
            why = "breaker"
        elif not self._session.auto:
            why = "paused"
        elif datetime.now(UTC) - held.add_at > ADD_STALE:
            why = "stale"
        elif not self.fund_ready:
            # T852 B6 — 펀드가 아직 안 붙었다(판이 뜬 직후 수십 초). 곧 풀리는 사정이라 버리지
            # 않고 잠깐 뒤 다시 본다 — 판정 뒤 `ADD_STALE` 이 지나면 위에서 버린다.
            self._defer_add(held, "펀드 연결 대기")
            return
        if why is not None:
            self._drop_add(held, why)
            return
        try:
            snapshot = await self._orders.position_snapshot(self.instrument)
            spec = await self._contract_spec()
        except Exception as exc:
            self._log.warning(
                "live_add_unreadable",
                payload={"trade_id": held.trade_id, "error": str(exc)[:140]},
            )
            # 한 번 못 읽은 것으로 이 불타기를 잃지 않는다 — 다음 걸음은 `ADD_STALE` 보다 늦을
            # 수 있다(1H · 4H 판). 감시 루프가 곧 다시 본다(늦으면 `stale` 로 버린다).
            self._defer_add(held, "조회 실패")
            return
        size = Decimal(str(snapshot.get("size", "0") or "0"))
        long = held.direction is Direction.LONG
        owed = (
            sum(
                self._share_contracts(item)
                for item in self._session.ledger.records
                if item.outcome is Outcome.OPEN
            )
            if self._shared
            else 0
        )

        def short(now: Decimal) -> bool:
            """포지션이 없거나 · 반대 방향이거나 · 몫 합보다 적게 보인다."""
            return now == 0 or (now > 0) != long or abs(now) < owed

        if short(size) and self._entry_fresh():
            # 🔴 2026-11-17 점검 — 방금 진입 · 다른 몫의 불타기를 보냈으면 조회가 그 체결을 아직
            #    못 봤을 수 있다. 그 옛 값으로 "어느 몫이 나갔다" · "포지션이 없다" 고 읽으면
            #    매매법이 정한 불타기를 **영구히** 버린다. 짧게 다시 읽고, 그래도 안 보이면
            #    버리지 않고 감시 루프가 곧 다시 싣게 둔다(리스크를 늘리는 행동이라 안 보이는
            #    채로 싣지는 않는다 · #8-1). 방금이 지나도 모자라면 예전처럼 버린다.
            for _ in range(SHARE_HELD_REREADS):
                await asyncio.sleep(SHARE_HELD_REREAD_S)
                try:
                    snapshot = await self._orders.position_snapshot(self.instrument)
                except Exception:
                    break
                size = Decimal(str(snapshot.get("size", "0") or "0"))
                if not short(size):
                    break
            if short(size):
                self._defer_add(
                    held,
                    f"방금 든 몫이 조회에 아직 없다(거래소 {abs(size)} · 몫 합 {owed})",
                    after=SHARE_STALE_RETRY_S,
                )
                return
        if size == 0 or (size > 0) != long:
            self._drop_add(held, "no_position")
            return
        if self._shared and abs(size) < owed:
            # 🔴 T320 — 거래소가 몫 합보다 적게 들었으면 어느 몫이 이미 나갔다(손절 발동 ·
            #    못 본 청산). 누구 것인지 모르는 채 싣지 않는다 — 리스크 증가 행동이다(#8-1).
            self._drop_add(held, "share_short", detail=f"거래소 {abs(size)} · 몫 합 {owed}")
            return
        multiplier = Decimal(str(spec["quanto_multiplier"]))
        size_min = int(spec.get("order_size_min", 1))
        size_max = int(spec.get("order_size_max", 0)) or None
        price = held.add_price if held.add_price else held.entry
        base = self._session.ledger.sizing_base
        envelope = self._session.ledger.leverage * MAX_SIZE_MULT
        if not can_size(
            base,
            held.add_exposure,
            price,
            multiplier,
            size_min=size_min,
            round_to_nearest=True,
            max_leverage=envelope,
        ):
            self._drop_add(held, "size")
            return
        contracts = contracts_for(
            base,
            held.add_exposure,
            price,
            multiplier,
            size_min=size_min,
            size_max=size_max,
            round_to_nearest=True,
            max_leverage=envelope,
        )
        lev = Decimal(str(snapshot.get("leverage") or 0)) or self._session.ledger.leverage
        # 🔴 T741 — 합친 청산가가 **모든** 몫 손절 바깥 + 버퍼인지 실제 계약 수로 다시 본다
        #    (spec §4.2 ②). 세션이 노출로 한 번 봤지만 여기는 반올림 · 거래소 배율 · 명세
        #    유지증거금으로 잰 값이다.
        merged = self._merged_liq_contracts(
            role="add",
            record=held,
            contracts=contracts,
            price=price,
            stop=held.planned_stop,
            direction=held.direction,
            multiplier=multiplier,
            leverage=lev,
            spec=spec,
            snapshot=snapshot,
        )
        if merged is None:
            # 몫 계약 수를 모른다 — 되찾으면 싣게 감시 루프가 다시 본다(늦으면 `stale` 로 버린다).
            self._defer_add(held, "몫 계약 수 모름")
            return
        contracts, merged_detail = merged
        if contracts <= 0:
            self._drop_add(held, "merged_liq", detail=merged_detail)
            return
        need = Decimal(contracts) * price * multiplier / lev if lev > 0 else Decimal(0)
        spare = await self._spare_margin()
        if spare is not None and need > spare * MARGIN_HEADROOM:
            spare = await self._yield_for_add(need, spare, held.trade_id)
        if spare is not None and need > spare * MARGIN_HEADROOM:
            self._drop_add(held, "margin", detail=f"필요 {need:.2f} · 가용 {spare:.2f}")
            return
        # 🔴 **보내기 전에 적는다** — 응답을 못 받으면 이 표시가 "보내려 했다" 의 유일한 흔적이다.
        self._session.ledger.replace(dc_replace(held, add_sent=True))
        await self._persist()
        # 포지션이 커진다 — 잠시 조회를 그대로 믿지 않는다(`_mark_entry_sent` 와 같은 값 ·
        # 이 함수를 빌려 쓰는 대역에도 돌게 속성으로 적는다).
        self._entry_sent_mono = time.monotonic()
        try:
            done = await self._orders.submit_order(
                add_order(held, self.instrument, contracts, run=self._run_key)
            )
        except Exception as exc:
            self.failures += 1
            self.last_error = f"불타기 전송 실패: {exc}"[:200]
            self._log.error(
                "live_add_send_failed",
                payload={
                    "trade_id": held.trade_id,
                    "contracts": contracts,
                    "error": str(exc)[:200],
                    "note": "곧 거래소에 먼저 묻는다 — 다시 보내지 않는다 (규칙 #6)",
                },
            )
            # 🔴 T852 B4 — 응답만 잃고 체결됐을 수 있다. 다음 걸음(1 ~ 4 시간)까지 두면 그동안
            #    이 몫의 손절 · 청산 크기에 불타기 계약이 빠진다. 감시 루프가 곧 이력을 묻는다.
            self._defer_add(held, "전송 실패 — 이력 확인", after=SHARE_STALE_RETRY_S)
            return
        self.orders += 1
        await self._note_order(
            held.trade_id,
            role="불타기",
            status=done.status.value,
            order_id=str(done.broker_order_id or ""),
            contracts=str(contracts),
            price=price,
        )
        filled = Decimal(str(done.filled_quantity or 0))
        if done.status not in {OrderStatus.FILLED, OrderStatus.PARTIALLY_FILLED} or filled <= 0:
            self._drop_add(held, "unfilled", detail=done.status.value)
            return
        avg = Decimal(str(done.average_price)) if done.average_price else price
        await self._record_add(held.trade_id, int(filled), avg, multiplier)

    async def _recover_add(self, held: TradeRecord) -> None:
        """보냈는데 결과를 모르는 불타기를 **거래소 주문 이력에서** 찾는다 (T308 ⑤ · 규칙 #6).

        Args:
            held: `add_sent` 이고 체결이 안 적힌 보유 기록.

        Note:
            ⛔ **다시 보내지 않는다.** 찾으면 체결을 붙이고, 이력에 없으면 `lost` 로 버린다 —
            이중 주문(2026-08-25 67 → 333 계약)의 길이 재전송이다. 이력을 못 읽으면 다음 걸음에.
        """
        if not hasattr(self._orders, "recent_orders"):
            self._drop_add(held, "lost", detail="어댑터에 주문 이력이 없다")
            return
        try:
            rows = cast(
                "list[dict[str, str]]",
                await self._orders.recent_orders(self.instrument),  # type: ignore[attr-defined]
            )
            spec = await self._contract_spec()
        except Exception as exc:
            self._log.warning(
                "live_add_recover_unreadable",
                payload={"trade_id": held.trade_id, "error": str(exc)[:140]},
            )
            self._defer_add(held, "이력 조회 실패")  # T852 B4 — 걸음을 기다리지 않고 다시 묻는다
            return
        want = add_key(held.trade_id, self._run_key).replace(":", "-")
        for row in rows:
            if str(row.get("text", "")).removeprefix("t-") != want:
                continue
            try:
                size = abs(Decimal(str(row.get("size") or 0)))
                left = abs(Decimal(str(row.get("left") or 0)))
                fill = Decimal(str(row.get("fill_price") or 0))
            except Exception:
                break
            if size - left > 0 and fill > 0:
                multiplier = Decimal(str(spec["quanto_multiplier"]))
                await self._record_add(held.trade_id, int(size - left), fill, multiplier)
                return
            break
        if self._entry_fresh():
            # 🔴 T852 B4 — 방금 보냈다. 끝난 주문 목록이 아직 안 따라왔을 수 있어, 한 번 못
            #    찾았다고 버리지 않는다(체결된 계약이 원장 밖에 남는다). 창이 지나면 버린다.
            self._defer_add(held, "방금 보낸 불타기가 이력에 아직 없다", after=SHARE_STALE_RETRY_S)
            return
        self._drop_add(held, "lost", detail="보냈는데 거래소 이력에 체결이 없다 — 다시 안 보낸다")

    async def _record_add(
        self, trade_id: str, contracts: int, fill: Decimal, multiplier: Decimal
    ) -> None:
        """불타기 체결을 원장에 붙인다 — 계약 · 평단 · 실측 노출(총 명목 상한 회계) (T308 ⑤).

        Args:
            trade_id: 매매 id.
            contracts: 채워진 계약 수.
            fill: 체결 평단.
            multiplier: 계약 승수.
        """
        live = next(
            (item for item in self._session.ledger.records if item.trade_id == trade_id), None
        )
        if live is None:
            return
        base = self._session.ledger.sizing_base
        filled = Decimal(contracts) * fill * multiplier / base if base > 0 else None
        self._session.ledger.replace(
            dc_replace(
                live, add_sent=True, add_contracts=contracts, add_fill=fill, add_filled=filled
            )
        )
        self._fired("added", f"불타기 {contracts} 계약 @ {fill}")
        self._log.info(
            "live_add_filled",
            payload={
                "trade_id": trade_id,
                "contracts": contracts,
                "fill": str(fill),
                "granted": str(live.add_exposure),
                "filled_exposure": None if filled is None else str(filled),
                "note": "손절가는 그대로 · 손절 주문은 포지션 전량을 닫는다",
            },
        )
        await self._persist()

    def _defer_add(
        self, held: TradeRecord, why: str, *, after: float = EXIT_RETRY_BACKOFF_S
    ) -> None:
        """이번 불타기를 **버리지 않고 미룬다** — 감시 루프가 곧 다시 싣는다 (2026-11-17 점검).

        Args:
            held: 보유 기록.
            why: 미루는 까닭(로그).
            after: 다시 볼 때까지의 초. 늦은 조회는 짧게(`SHARE_STALE_RETRY_S`), 조회 실패 ·
                계약 수 모름은 길게(기본 60 초 — 거래소를 자주 두드리지 않는다).

        Note:
            일시적 까닭(조회 실패 · 방금 든 몫이 조회에 아직 없음)으로 매매법이 정한 불타기를
            잃지 않게 한다. 다음 걸음은 `ADD_STALE`(30 분)보다 늦을 수 있어(1H · 4H 판) 걸음을
            기다리면 사실상 버리는 것과 같다. 끝없이 미루지 않는다 — 판정 뒤 `ADD_STALE` 이
            지나면 `_apply_add_one` 이 `stale` 로 버린다.
        """
        self._add_retry_at = time.monotonic() + after
        self._log.warning(
            "live_add_deferred",
            payload={
                "trade_id": held.trade_id,
                "why": why[:160],
                "note": "불타기를 버리지 않았다 — 곧 다시 본다(늦으면 stale 로 버린다)",
            },
        )

    async def _retry_deferred_adds(self) -> None:
        """미룬 불타기를 **걸음을 기다리지 않고** 다시 싣는다 — 감시 루프가 부른다.

        Note:
            걸음 꼬리와 같은 순서로 돈다: 불타기 → 손절 크기 맞추기(`_guard_stop`) → 익절 지정가
            맞추기 → 저장. 걸음이 도는 중이면 건너뛴다 — 다음 틱이 다시 본다. 이미 실었거나
            버린 불타기는 `_apply_add_one` 이 건너뛴다.
        """
        at = cast("float | None", self.__dict__.get("_add_retry_at"))
        if at is None or at > time.monotonic() or self._stepping.locked():
            return
        async with self._stepping:
            self._add_retry_at = None
            await self._apply_add()
            await self._guard_stop()
            await self._ensure_share_targets()
            await self._persist()

    def _drop_add(self, held: TradeRecord, why: str, *, detail: str = "") -> None:
        """이번 불타기를 **버린다** — 사유를 남기고 노출을 0 으로 (원 포지션은 그대로 · T308 ⑤).

        Args:
            held: 보유 기록.
            why: 사유 코드(`add_held`).
            detail: 로그에 남길 설명.
        """
        live = next(
            (item for item in self._session.ledger.records if item.trade_id == held.trade_id),
            held,
        )
        if live.add_contracts > 0:
            return
        self._session.ledger.replace(
            dc_replace(live, add_held=why, add_exposure=Decimal(0), add_filled=None)
        )
        self._log.warning(
            "live_add_dropped",
            payload={
                "trade_id": held.trade_id,
                "why": why,
                "detail": detail[:160],
                "note": "불타기만 버린다 — 원 포지션과 손절은 그대로다",
            },
        )

    async def _book_adds(self) -> None:
        """닫힌 매매의 **계약 기준 돈**을 다시 적는다 — 불타기 추가분(T308 ⑥) · 계약 손익 차(T606).

        Note:
            청산가 · 수수료는 나중에 고쳐질 수 있다(`_correct_exit_to_fill` · `_align_fee`) — 그래서
            누적이 아니라 매번 다시 계산해 **바뀌었을 때만** 갈아 끼운다. 명세는 캐시(`_spec`)라
            거래소 요청은 없고, 닫힌 기록을 한 번 훑는 산술뿐이다(서버 자원 제약 · 사용자 10-28).
        """
        done = [
            item
            for item in self._session.ledger.records
            if item.exit_price is not None
            and item.closed_at is not None
            and (item.add_contracts > 0 or item.contracts > 0)
        ]
        if not done:
            return
        try:
            spec = await self._contract_spec()
            multiplier = Decimal(str(spec["quanto_multiplier"]))
        except Exception as exc:
            self._log.warning("live_add_book_unreadable", payload={"error": str(exc)[:140]})
            return
        ledger = self._session.ledger
        ledger_leverage = ledger.leverage
        for item in done:
            if item.add_contracts > 0:
                pnl = add_pnl_of(item, multiplier)
                if pnl is not None and pnl != item.add_pnl:
                    item = dc_replace(item, add_pnl=pnl)
                    ledger.replace(item)
                    self._log.info(
                        "live_add_booked",
                        payload={
                            "trade_id": item.trade_id,
                            "add_pnl": str(pnl),
                            "exit": str(item.exit_price),
                            "add_fill": str(item.add_fill),
                            "contracts": item.add_contracts,
                        },
                    )
            # ⭐ T606 — 계약 손익 - 의도 손익. 거래소가 진실 · 장부 몫 = 거래소 몫.
            #    펀드 멤버(`margin_used` 있음)만 · 재레버로 줄인 매매는 건너뜀 — 식은
            #    `ledger.contract_adjust_of`(펀드 재현과 같은 함수).
            adj = contract_adjust_of(item, item.contracts, multiplier, ledger_leverage)
            if adj is None or adj == item.contract_adjust:
                continue
            ledger.replace(dc_replace(item, contract_adjust=adj))
            self._log.info(
                "live_contract_adjust_booked",
                payload={
                    "trade_id": item.trade_id,
                    "contract_adjust": str(adj),
                    "contracts": item.contracts,
                    "leverage": str(item.leverage),
                    "filled_leverage": str(item.filled_leverage),
                    "exit": str(item.exit_price),
                    "note": "계약 손익 - 의도 손익(leverage x gain_pct) · 걷기가 더함(T606)",
                },
            )

    async def _resize_position(self) -> None:
        """보유 계약을 **지금 자본의 목표 노출**로 되맞춘다 (0.8.0 · 설계 B 개정).

        Note:
            🔴 격자 백테스트(+2,465%)는 봉마다 자본의 3x 로 노출을 되맞추는 셈인데
            라이브는 진입 때 계약 고정(+1,309% 상당)이었다 — 이익이 계좌에서 놀았다.
            사용자 승인(2026-08-25)으로 그 갭을 닫는다: 목표 자본 = 원장 예산 +
            **거래소 미실현**, 목표 계약 = 자본 x 방향배율 / 가격.

            ⚠️ **±5% 이내는 안 건드린다** — 잔조정은 수수료만 나간다.
            ⚠️ 미실현은 집행 계층의 사실 대조다 (`_usable_equity` 의 spare margin 과
              같은 선례) — 판정(진입·청산·손절값)에는 안 들어간다 (규칙 #5 경계 유지).
            ⚠️ 늘림은 리스크 증가라 호가가 말랐으면 보류한다 (#8-1 분류). 줄임은 항상.
            ⭐ 멱등키가 봉 시각 기반이라 재시작·중복 걸음에도 같은 봉엔 한 번만 나간다.
        """
        if self.observe_only or not self._session.playbook.relever:
            return
        if self._shared:
            # ⛔ 몫 모드는 재레버를 안 한다(`share_mode_faults` 가 막는다) — 목표가 몫마다
            #    따로 없다.
            return
        if not self.fund_ready:
            # 🔴 T293 — 펀드를 기다리는 동안은 예산이 **장부값**(총자본 ÷ 종목 수)이다. 그 값으로
            #    되맞추면 멀쩡한 포지션을 몫의 1/3 로 **팔아 내린다.** 틀린 분모로 낸 줄임은
            #    리스크 감소가 아니라 오작동이다 — 펀드가 붙은 다음 걸음에 맞는 값으로 한다.
            return
        held = next(
            (item for item in self._session.ledger.records if item.outcome is Outcome.OPEN),
            None,
        )
        if held is None or not isinstance(self._orders, PositionAware):
            return
        if held.add_sent or held.add_contracts > 0:
            # 🔴 불타기 한 매매는 되맞추지 않는다 (T308) — 재레버 목표는 처음 크기(`leverage`)만
            #    알아 추가분을 되판다.
            return
        rows = self._feed.observed(self.entry)
        if not rows:
            return
        bar = rows[-1]
        seq = int(bar.ts.timestamp()) // max(interval_seconds(self.entry), 1)
        if self._resized_at.get(held.trade_id) == seq:
            return
        try:
            snapshot = await self._orders.position_snapshot(self.instrument)
        except Exception as exc:
            self._log.warning("live_resize_unreadable", payload={"error": str(exc)[:140]})
            return
        size = int(Decimal(str(snapshot.get("size", "0") or "0")))
        if size == 0:
            return  # 포지션이 없다 — reconcile 소관
        unreal = Decimal(str(snapshot.get("unrealised_pnl", "0") or "0"))
        # 🔴 기준은 **펀드의 지금 배분**(margin_budget)이다 (2026-08-25 12:00 실측).
        #    sizing_base(WALLET rolling)는 진입 순간의 증거금에 동결돼 있어 — 예산이
        #    177.55 로 갱신됐는데 150 기준으로 조정했다 — 리밸런싱이 보유 포지션에
        #    영영 안 닿는다. 예산이 없는 단독 판은 sizing_base 로 폴백한다.
        base = self._session.ledger.margin_budget
        if base is None:
            base = self._session.ledger.sizing_base
        capital = base * held.filled_ratio + unreal
        if capital <= 0:
            return  # 자본이 잠식됐다 — 청산은 손절·ADX 규칙이 맡는다
        try:
            spec = await self._contract_spec()
            multiplier = Decimal(str(spec["quanto_multiplier"]))
            target = contracts_for(
                capital,
                held.leverage,
                bar.close,
                multiplier,
                size_min=int(spec.get("order_size_min", 1)),
                size_max=int(spec.get("order_size_max", 0)) or None,
            )
        except Exception as exc:
            self._log.warning("live_resize_spec_failed", payload={"error": str(exc)[:140]})
            return
        current = abs(size)
        delta = target - current
        # 무시 폭 = playbook.relever_band (기본 ±5% · T63 ① 승격 — 값은 설정이 SSoT).
        band = self._session.playbook.relever_band
        if delta == 0 or Decimal(abs(delta)) < Decimal(current) * band:
            self._resized_at[held.trade_id] = seq  # 이 봉은 볼 일 없다
            return
        grow = delta > 0
        if grow and not self._session.playbook.relever_grow:
            # 🔴 되맞춤의 **늘리는 쪽만** 껐다 (T136). 사는 자리가 고점이고 SMA 트레일
            #    손절은 한참 아래라, 되돌림에 커진 계약 + 올라간 평단으로 맞는다.
            #    줄임(리스크 감소)은 아래로 계속 간다.
            self._resized_at[held.trade_id] = seq
            return
        if grow and (self.dry is not None or self._session.ledger.tripped_at):
            # 호가 마름·낙폭 브레이커 — 리스크 **증가**는 보류한다 (#8-1 분류).
            # 줄임은 아래로 계속 간다 — 리스크 감소는 막지 않는다.
            return
        try:
            done = await self._orders.submit_order(
                resize_order(
                    held, self.instrument, abs(delta), grow=grow, seq=seq, run=self._run_key
                )
            )
            self.orders += 1
            self._resized_at[held.trade_id] = seq
            await self._note_order(
                held.trade_id,
                role="재레버",
                status=done.status.value,
                order_id=str(done.broker_order_id or ""),
                contracts=f"{'+' if grow else '-'}{abs(delta)}",
                price=bar.close,
            )
            self._fired(
                "resized",
                f"재레버 {current}→{target} 계약 (자본 {capital:.2f} · 미실현 {unreal:.2f})",
            )
            # ⭐ 익절 다리를 새 크기로 다시 건다 — 안 하면 늘린 뒤 다리가 포지션보다
            #   작아, 목표에 닿아도 일부만 나간다.
            await self._rearm_ladders(held, target)
            # 🔴 T229 — 줄이는 재레버는 그 계약의 손익을 **지금** 실현한다. 원장이 청산까지
            #    안 세면 마감 때 `pnl_drift` 가 난다 (NEAR 29→26 · BTC 3→1 실측). 체결 평단이
            #    응답에 있으면 (평단 - 진입) x 방향 x 계약 x 승수 를 매매에 누적한다.
            adjust = Decimal(0)
            avg_fill = getattr(done, "average_price", None)
            filled = Decimal(str(getattr(done, "filled_quantity", 0) or 0))
            if not grow and avg_fill is not None and filled > 0:
                adjust = (
                    (Decimal(str(avg_fill)) - held.entry)
                    * held.direction.sign
                    * filled
                    * multiplier
                )
                self._session.apply_realized_adjust(adjust)
            elif not grow:
                self._log.warning(
                    "live_resize_pnl_unknown",
                    payload={
                        "trade_id": held.trade_id,
                        "note": "감축 체결 평단이 응답에 없다 — 실현 조정을 못 적었다 (T229)",
                    },
                )
            self._log.info(
                "live_resized",
                payload={
                    "trade_id": held.trade_id,
                    "from": current,
                    "to": target,
                    "capital": str(capital),
                    "unrealised": str(unreal),
                    "status": done.status.value,
                    "realized_adjust": str(adjust),
                },
            )
        except Exception as exc:
            self.failures += 1
            self.last_error = f"재레버 실패: {exc}"[:200]
            self._log.error(
                "live_resize_failed",
                payload={
                    "trade_id": held.trade_id,
                    "delta": delta,
                    "error": str(exc)[:200],
                    "note": "포지션은 그대로다 — 손절이 전량을 덮고 있고 다음 봉에 다시 본다",
                },
            )

    async def _rearm_ladders(self, held: TradeRecord, total: int) -> None:
        """익절 다리를 **지금 크기**로 다시 건다 (0.8.0 재레버의 뒤처리).

        Note:
            🔴 재레버로 계약이 늘면 옛 익절 다리는 포지션보다 작다 — 목표에 닿아도
            일부만 나간다. 옛 다리를 거두고 같은 멱등키로 새 크기를 건다 (Gate 는
            취소 후 같은 text 재사용을 받는다 — 2026-08-25 00:00 reduce_slot 실측).

            ⛔ 실패해도 던지지 않는다 — 익절 부재는 손절 부재와 등급이 다르다 (#8-1).
        """
        if not isinstance(self._orders, OrdersAware):
            return
        try:
            legs = take_profit_orders(held, self.instrument, total, run=self._run_key)

            def clean(text: str) -> str:
                """멱등키 조각을 거래소가 받는 문자로 — 접두 `t-` 와 `:` 를 뗀다.

                Args:
                    text: 원 조각.

                Returns:
                    정리된 조각.
                """
                return text.lstrip("t-").replace(":", "-")

            keys = {clean(order.idempotency_key) for order in legs}
            for row in await self._orders.open_orders(self.instrument):
                if clean(str(row.get("text", ""))) in keys:
                    with contextlib.suppress(Exception):
                        await self._orders.cancel_order(str(row["id"]))
            for order in legs:
                await self._orders.submit_order(order)
                self.orders += 1
            self._log.info(
                "live_resize_ladder_rearmed",
                payload={"trade_id": held.trade_id, "contracts": total, "legs": len(legs)},
            )
        except Exception as exc:
            self._log.warning(
                "live_resize_ladder_failed",
                payload={"trade_id": held.trade_id, "error": str(exc)[:160]},
            )

    async def _apply_exit(
        self, before: TradeRecord | None, *, shares: Sequence[TradeRecord] = ()
    ) -> bool:
        """원장이 **신호로 전량 닫았으면** 거래소 포지션도 닫는다 (0.7.0 · ADX 약화 청산).

        Args:
            before: 이 걸음의 판정 **전에** 열려 있던 기록. 없었으면 None.
            shares: 판정 전에 열려 있던 기록 전부 — 몫 모드(T320 P3)는 몫마다 옮긴다.

        Returns:
            거래소 쪽을 옮겼거나 옮길 것이 없으면 참. 주문이 거부 · 실패했으면 거짓(T815 C1 —
            부른 쪽이 목표 청산이면 원장을 보유 중으로 되돌린다).

        Note:
            🔴 **세션 전량 청산에는 미러가 없었다.** 반익은 `_apply_half` 가 옮기는데
            전량(SIGNAL_EXIT)은 아무도 안 옮겼다 — 지금까지 무해했던 이유는 SMA 트레일
            손절이 거래소측 조건부라 전량 청산이 항상 **거래소가 먼저** 였기 때문이다
            (`reconcile` 방향). ADX 약화 청산은 가격이 SMA 위에 멀리 있을 때 나는
            **세션발** 사건이라, 이 미러가 없으면 원장만 닫히고 포지션이 남는다.

            ⭐ **같은 걸음에 뒤집었으면(플립) 여기 안 온다** — 원장에 새 OPEN 기록이
              있으면 진입 주문 경로가 처리한다. 이 함수는 "닫고 현금" 만 옮긴다.

            ⛔ 실패해도 던지지 않는다 — 거래소측 조건부 손절이 아직 지키고 있고,
              감사(`ledger_mismatch`)가 갈린 상태를 사람에게 알린다 (절대 규칙 #8-1:
              청산은 리스크 감소 행동이므로 로그 실패가 집행을 막지 않는다).
        """
        if self.observe_only:
            return True
        if self._shared:
            # T852 — **못 닫은 몫을 적어 둔다**. 부르는 쪽이 그 몫만 보유로 되돌린다(예전엔
            # 하나만 실패해도 목표 청산인 몫 전부를 되돌렸다).
            failed = [item for item in shares if not await self._apply_exit_share(item)]
            self._exit_failed = failed
            return not failed
        if before is None:
            return True
        now = next(
            (item for item in self._session.ledger.records if item.trade_id == before.trade_id),
            None,
        )
        if now is None:
            return True
        # ⭐ T233 ② — close 매매법은 손절도 세션이 마감 몸통으로 판정한다(거래소엔 보호 손절만
        #    있다). 그 STOP_LOSS·HALF_BREAKEVEN 은 아무도 안 옮기면 원장만 닫히고 포지션이
        #    남는다 → 여기서 시장가.
        #    touch 매매법의 손절은 거래소 조건부가 먼저 나가므로 예전처럼 reconcile 소관이다.
        mode_of = getattr(self._session, "stop_mode_of", None)
        mode = "touch" if mode_of is None else str(mode_of(before))
        stop_by_close = mode == "close" and now.outcome in (
            Outcome.STOP_LOSS,
            Outcome.HALF_BREAKEVEN,
        )
        # ⭐ 411차 — 시간 청산(`max_hold_bars`)도 세션발 전량 청산이다. 신호 청산과 같은 길로 옮긴다
        #    (안 옮기면 원장만 닫히고 포지션이 남는다).
        timed = now.outcome is Outcome.TIME_EXIT
        # ⭐ 411차 — 목표(2.5R) 청산은 거래소 지정가 익절이 보통 먼저 채운다
        #    (그러면 아래 size 0 에서 끝).
        #    세션이 닿음을 먼저 봤는데 지정가가 아직 안 채워졌으면 여기서 시장가로 마무리한다.
        took = now.outcome is Outcome.TAKE_PROFIT
        if now.outcome is not Outcome.SIGNAL_EXIT and not (timed or took) and not stop_by_close:
            return True
        if any(item.outcome is Outcome.OPEN for item in self._session.ledger.records):
            # 같은 걸음에 뒤집었다 — 반대 진입 주문이 그쪽 경로로 나간다.
            return True
        if not isinstance(self._orders, PositionAware):
            return True
        try:
            snapshot = await self._orders.position_snapshot(self.instrument)
            size = held_size(snapshot)
            if size == 0:
                # 거래소도 이미 없다 (손절 · 목표 지정가가 먼저 나갔다). 원장은 이미 닫혔으니
                # 대조는 볼 매매가 없다 — 남은 주문은 여기서 거둔다 (T831).
                await self._sweep_after_close("거래소 이미 0")
                return True
            # ── 메이커 청산 (T126 · 1.1.0) — 지정가로 걸고 기다린다 ──
            #   기다리는 동안 거래소측 조건부 손절은 그대로다 (무방비 아님).
            #   만료는 `_expire_maker_exit` 가 시장가로 마무리한다 — **반드시** 돈다.
            bars = self._session.playbook.maker_exit_bars
            # 손절은 손절이다 — 마감 판정 손절은 지정가로 기다리지 않는다.
            limit = (
                await self._maker_exit_price(now)
                if (bars > 0 and not stop_by_close and not took)
                else None
            )
            if limit is not None:
                done = await self._orders.submit_order(
                    close_limit_order(
                        now, self.instrument, abs(size), limit, run=self._run_key, revision=0
                    )
                )
                self._maker_exit[now.trade_id] = (self._step_seq(), abs(size))
                role, note = "신호청산(지정가)", f"{limit} 에 걸고 {bars}봉 기다린다"
            else:
                done = await self._orders.submit_order(
                    close_order(now, self.instrument, abs(size), run=self._run_key, revision=0)
                )
                role, note = (
                    ("손절(마감판정)", "시장가 전량 — close 매매법의 손절은 세션이 판정한다")
                    if stop_by_close
                    else ("시간청산", "시장가 전량 — 보유 봉 수를 채웠다")
                    if timed
                    else ("목표청산", "시장가 전량 — 목표에 닿았는데 지정가 익절이 안 채워졌다")
                    if took
                    else ("신호청산", "시장가 전량")
                )
            self.orders += 1
            await self._note_order(
                now.trade_id,
                role=role,
                status=done.status.value,
                order_id=str(done.broker_order_id or ""),
                contracts=str(abs(size)),
            )
            if limit is None:
                # T606 ③ — 시장가 전량 청산은 응답 평단으로 바로 고친다(요청 없음). 지정가(메이커)는
                # 체결이 나중이라 `_correct_exit_to_fill` 이 맡는다.
                self._correct_exit_from_response(now.trade_id, done)
            kind = "마감 판정 손절" if stop_by_close else "신호 청산"
            self._fired(
                "stop_exit" if stop_by_close else "signal_exit",
                f"{kind} — {abs(size)} 계약 ({note})",
            )
            if limit is not None:
                return True  # 아직 안 닫혔다 — 고아 정리(sweep)는 체결·만료 뒤에 한다
            # ⭐ 닫기가 먼저, 거두기가 나중이다 (§1.2.1) — 익절 지정가·조건부 손절이
            #   고아로 남으면 다음 진입 때 없는 포지션을 줄이려 든다.
            await sweep(self._orders, self.instrument, why="신호 청산")
            return True
        except Exception as exc:
            self.failures += 1
            self.last_error = f"신호 청산 실패: {exc}"[:200]
            self._log.error(
                "live_signal_exit_failed",
                payload={
                    "trade_id": now.trade_id,
                    "error": str(exc)[:200],
                    "note": "원장은 닫았는데 거래소는 보유다 — 조건부 손절이 아직 "
                    "지키고 있고, 감사가 갈린 상태를 알린다",
                },
            )
            await self._note_order(
                now.trade_id, role="신호청산", status="rejected", error=str(exc)[:180]
            )
            return False

    async def _apply_exit_share(self, before: TradeRecord) -> bool:
        """몫 모드(T320 P3)의 세션발 청산 — **그 몫만** 닫는다.

        Args:
            before: 이 걸음의 판정 전에 열려 있던 몫.

        Returns:
            닫았거나 닫을 것이 없으면 참. 계약 수를 모름 · 포지션을 못 읽음 · 손절을 못 거둠 ·
            주문 거부면 거짓.

        Note:
            🔴 순서가 요점이다:

            1. 거래소 포지션을 읽는다 — 다른 열린 몫이 든 만큼은 내 것이 아니다. 남는 것이 없으면 이
               몫은 이미 나갔다(몫 손절 발동) — 닫지 않고 남은 주문만 거둔다.
            2. 이 몫의 손절 · 주문을 **먼저** 거둔다 — 닫은 뒤 남은 몫 손절이 발동하면 다른 몫의
               계약을 닫는다. 못 거둔 것을 확인하면 닫지 않는다(몫 손절이 계속 지킨다).
            3. 남은 내 몫만큼 reduce-only 시장가. 실패하면 거둔 손절을 **다시 건다**.

            ⛔ 메이커 청산 · 전량 청산 · 전량 거두기(sweep)는 안 쓴다 — 다른 몫이 같은 포지션에
            있다.
            ⛔ touch 손절은 여기 안 온다 — 거래소 몫 손절이 먼저 나간다(대조는 P4 reconcile).
        """
        records = self._session.ledger.records
        now = next((item for item in records if item.trade_id == before.trade_id), None)
        if now is None or now.outcome is Outcome.OPEN:
            return True
        mode_of = getattr(self._session, "stop_mode_of", None)
        mode = "touch" if mode_of is None else str(mode_of(before))
        stop_by_close = mode == "close" and now.outcome in (
            Outcome.STOP_LOSS,
            Outcome.HALF_BREAKEVEN,
        )
        timed = now.outcome is Outcome.TIME_EXIT
        took = now.outcome is Outcome.TAKE_PROFIT
        if now.outcome is not Outcome.SIGNAL_EXIT and not (timed or took or stop_by_close):
            return True
        if not isinstance(self._orders, PositionAware):
            return True
        role = (
            "손절(마감판정)"
            if stop_by_close
            else "시간청산"
            if timed
            else "목표청산"
            if took
            else "신호청산"
        )
        mine = self._share_contracts(now)
        others = sum(
            self._share_contracts(item)
            for item in records
            if item.outcome is Outcome.OPEN and item.trade_id != now.trade_id
        )
        if mine <= 0:
            # 진입 응답을 못 받은 몫이다 — 거래소 체결 기록에서 계약 수를 되찾아 본다(T815 C2).
            with contextlib.suppress(Exception):
                got = await self._recover_share_contracts(now)
                if got > 0:
                    now = dc_replace(now, contracts=got)
                    mine = self._share_contracts(now)
        if mine <= 0:
            self.failures += 1
            self.last_error = f"몫 {now.trade_id} 계약 수를 몰라 청산을 못 옮겼다"[:200]
            self._log.error("live_share_exit_unknown", payload={"trade_id": now.trade_id})
            self._queue_share_exit(before, after=EXIT_RETRY_BACKOFF_S)
            return False
        # 앞선 시도에서 일부만 체결됐으면 남은 만큼만 닫는다(T852 B1).
        mine = min(mine, self._exit_left_map().get(now.trade_id, mine))
        try:
            held = abs(held_size(await self._orders.position_snapshot(self.instrument)))
        except Exception as exc:
            self.failures += 1
            self.last_error = f"몫 청산 전 포지션을 못 읽었다: {exc}"[:200]
            self._log.error(
                "live_share_exit_unreadable",
                payload={
                    "trade_id": now.trade_id,
                    "error": str(exc)[:160],
                    "note": "안 닫았다 — 몫 손절이 계속 지킨다 · 곧 다시 닫는다",
                },
            )
            # 🔴 T852 B2 — 한 번 못 읽은 것으로 세션이 정한 청산을 잃지 않는다. 걸음은 목표
            #    청산만 보유로 되돌리므로, 신호 · 시간 · 마감 손절 청산은 여기서 줄에 안 올리면
            #    아무도 다시 닫지 않는다(원장 닫힘 · 거래소 보유).
            self._queue_share_exit(before, after=EXIT_RETRY_BACKOFF_S)
            return False
        # 🔴 같은 걸음에 다른 몫이 **방금 들었으면** 포지션 조회가 그 체결을 아직 못 봤을 수 있다
        #    (2026-11-17 01:00 KST 사고 — 새 몫 60 체결 1 초 뒤 조회가 옛 118 을 돌려줘
        #    min(118, 118 - 60) = 58 계약만 닫았고 60 계약이 손절 없이 남았다).
        #    그때만 짧게 다시 읽고, 그래도 원장 몫 합에 못 미치면 **닫지 않고** 다음 걸음에
        #    다시 닫는다 — 덜 닫으면 손절 없는 계약이 남고 더 닫으면 남의 몫이 나간다.
        #    이 몫 손절은 아직 안 거뒀다.
        #
        #    "방금" 은 둘로 본다: ① 이 러너가 `SHARE_FRESH_S` 안에 진입 · 불타기 주문을 보냈다
        #    (걸음 · 감시 어느 길로 와도 같다 — 감시가 닫은 시각은 지금이라 ② 로는 못 잡는다)
        #    ② 이 몫이 닫힌 봉에 다른 몫이 열렸다(보낸 시각 기억이 없을 때의 받침 · 한 번만).
        #    ① 이 끝나면 거래소를 믿는다 — 그때도 적으면 이 몫 손절이 발동한 것이다.
        #    🔴 ② 는 **계약 수가 적힌 몫**만 센다(배포 전 검토에서 찾음). 닫기를 먼저 옮기므로
        #    (S1) 같은 걸음의 새 진입은 아직 안 보냈다 — 계약 수 0 인 몫은 거래소에 없으니 "조회에
        #    아직 안 보인다" 의 까닭이 될 수 없다. 안 가르면, 이 몫의 익절 지정가가 걸음 직전에
        #    체결된 때(거래소 0 · 내 몫은 이미 나감)를 조회 지연으로 읽어 닫기 실패로 돌려주고,
        #    걸음이 이 몫을 보유로 되돌리며 같은 다리의 새 진입을 거둔다(정상 진입 하나를 놓침).
        same_bar = now.closed_at is not None and any(
            item.outcome is Outcome.OPEN
            and item.trade_id != now.trade_id
            and item.opened_at is not None
            and item.opened_at >= now.closed_at
            and self._share_contracts(item) > 0
            for item in records
        )
        stale_seen = self._exit_stale_set()
        fresh = self._entry_fresh() or (same_bar and now.trade_id not in stale_seen)
        # 조회가 적게 보이는 까닭은 둘이다 — 방금 든 몫이 아직 안 보이거나, **내 몫이 이미
        # 나갔거나**. 뒤쪽은 이름 있는 체결이 사실로 말해 준다 — 기다리기 전에 그것부터 본다.
        out_early = await self._share_out_by_name(now) if fresh and held < mine + others else None
        if fresh and held < mine + others and out_early is None:
            seen_first = held
            rereads = 0
            for _ in range(SHARE_HELD_REREADS):
                await asyncio.sleep(SHARE_HELD_REREAD_S)
                rereads += 1
                try:
                    held = abs(held_size(await self._orders.position_snapshot(self.instrument)))
                except Exception:
                    break
                if held >= mine + others:
                    break
            self._note_read_lag("share_exit", rereads, seen_first, held, mine + others)
            if held < mine + others:
                stale_seen.add(now.trade_id)
                self._exit_state()[0][now.trade_id] = before
                self._exit_due_map()[now.trade_id] = time.monotonic() + SHARE_STALE_RETRY_S
                self.failures += 1
                self.last_error = (
                    f"몫 {now.trade_id} 청산 미룸 — 방금 든 몫이 포지션 조회에 아직 없다"[:200]
                )
                self._log.error(
                    "live_share_exit_stale_position",
                    payload={
                        "trade_id": now.trade_id,
                        "on_exchange": held,
                        "others": others,
                        "mine": mine,
                        "note": "방금 다른 몫이 들었는데 거래소 포지션이 몫 합보다 적다 — "
                        "안 닫았다(이 몫 손절이 계속 지킨다) · 곧 다시 닫는다",
                    },
                )
                return False
        size = min(mine, held - others)
        # 🔴 반대쪽(많게 보이는 조회) — 이 몫의 목표 지정가가 방금 다 체결됐거나 이 몫 손절이
        #    방금 발동했는데 포지션 조회가 옛 값이면, 위 셈은 이미 나간 내 몫을 "남았다" 로 읽고
        #    시장가가 **남의 몫 계약**을 판다. 이름 있는 체결이 있으면 이미 나간 것으로 본다
        #    (손절 id 기억을 지우는 거두기 **전에** 본다 · 못 읽으면 예전 길 그대로).
        out_by = out_early
        # 🔴 T1225 결정 2 — 적게 보이는데(0 < 거래소 < 원장 몫 합) 방금 진입은 아니다. 예전에는
        #    남은 만큼만 닫거나(0 이하면 "이미 나갔다") 내 몫 손절을 거둬, 다른 몫 손절이 방금
        #    발동해 원장이 그 몫을 아직 든 때(T1199 · 13 ~ 53 초) **내 남은 계약이 손절 없이**
        #    남았다(§3 13 번). 다른 몫이 없으면(`others == 0`) 미루지 않는다 — 적게 보이는 까닭
        #    ①(다른 몫이 이미 나갔는데 원장이 든다)이 없어 미뤄도 얻을 것이 없고, 원장이 빈 채
        #    감사가 `ledger_mismatch` 를 올리며 줄이는 행동만 늦는다(규칙 #8-1 · 독립 검토 덧).
        short = others > 0 and 0 < held < mine + others
        if out_by is None and (size > 0 or short):
            out_by = await self._share_out_by_name(now)
        if (
            short
            and out_by is None
            and await self._defer_short_exit(before, now, held=held, mine=mine, others=others)
        ):
            return False
        if size <= 0 or out_by is not None:
            self._log.warning(
                "live_share_exit_gone",
                payload={
                    "trade_id": now.trade_id,
                    "on_exchange": held,
                    "others": others,
                    "mine": mine,
                    "by_name": out_by,
                    "note": "이 몫은 거래소에서 이미 나갔다(몫 손절 발동 · 목표 체결) — "
                    "남은 주문만 거둔다",
                },
            )
            # 🔴 T831 — 원장은 세션 · 감시가 지금 가격으로 닫았다. 거래소 실제 체결가로 고친다.
            #    거두기 **전에** 한다 — 거두면서 이 몫 손절 id 기억을 지워, 발동한 손절(`ao-`)의
            #    주인을 못 찾게 된다.
            await self._correct_share_exit(now.trade_id)
            if not await self._withdraw_share_orders(now):
                self._queue_withdraw_retry(now)  # T831 — 남은 몫 손절이 남의 몫을 닫지 않게
            self._tp_done_map().pop(now.trade_id, None)
            self._exit_settled(now.trade_id)
            return True
        withdrawn = await self._withdraw_share_orders(now)
        tp_done = self._tp_done_map().pop(now.trade_id, 0)
        if tp_done > 0:
            # 🔴 T831 — 거두면서 이 몫의 익절 지정가가 이미 (일부) 체결된 것을 거래소 응답 · 끝난
            #    목록으로 **보았다**. 포지션 조회가 늦어 위 셈에 아직 안 보였을 수 있다 — 그만큼은
            #    팔지 않는다(두 상한 중 작은 쪽 · 두 번 빼지 않는다). 또 팔면 남의 계약이 나간다.
            size = min(size, mine - tp_done)
            if size <= 0:
                if not withdrawn:
                    self._queue_withdraw_retry(now)
                self._exit_settled(now.trade_id)
                await self._correct_share_exit(now.trade_id)
                return True
        if not withdrawn:
            self.failures += 1
            self.last_error = f"몫 {now.trade_id} 손절을 못 거둬 청산을 미뤘다"[:200]
            self._log.error(
                "live_share_exit_stop_stuck",
                payload={
                    "trade_id": now.trade_id,
                    "note": "남은 몫 손절이 다른 몫을 닫을 수 있어 안 닫았다 — "
                    "손절을 되돌려 걸고 다음 걸음에 다시 닫는다",
                },
            )
            # 🔴 거둔 손절이 실제로는 사라졌을 수 있다(2026-09-30 SAND) — 되돌려 걸어 무방비를 막고,
            #    다음 걸음에 다시 닫는다. 거듭 막히면 손절만 두고 사람에게 넘긴다.
            again = await self._rearm_share_stop(now)
            if again is not None:
                self._log.error(
                    "live_share_exit_rearm_failed",
                    payload={"trade_id": now.trade_id, "error": str(again)[:160]},
                )
            self._queue_share_exit(before, after=EXIT_RETRY_BACKOFF_S)
            return False
        # 🔴 T852 B1 — 응답의 **체결 수량**을 본다. 시장가(IOC)는 예외 없이 0 · 일부 체결로 끝날
        #    수 있다(어댑터가 `EXPIRED` · `PARTIALLY_FILLED` 로 가려 준다). 안 보면 손절은 이미
        #    거뒀는데 계약이 남는다. 덜 체결됐으면 그 자리에서 남은 만큼 한 번 더 낸다.
        left = size
        done = None
        failure: Exception | None = None
        for _ in range(SHARE_CLOSE_ATTEMPTS):
            try:
                done = await self._orders.submit_order(
                    close_order(now, self.instrument, left, run=self._run_key, revision=0)
                )
            except Exception as exc:
                failure = exc
                break
            self.orders += 1
            left -= self._filled_of(done, left)
            if left <= 0:
                break
        closed = size - left
        if closed <= 0:
            detail = str(failure) if failure is not None else "체결 0(IOC 가 호가를 못 만남)"
            self.failures += 1
            self.last_error = f"몫 청산 실패: {detail}"[:200]
            self._log.error(
                "live_signal_exit_failed",
                payload={"trade_id": now.trade_id, "error": detail[:200], "share": True},
            )
            await self._note_order(now.trade_id, role=role, status="rejected", error=detail[:180])
            # 🔴 거둔 몫 손절을 되돌려 건다 — 닫지도 못하고 손절도 없으면 그 몫은 무방비다.
            again = await self._rearm_share_stop(now)
            if again is not None:
                self._log.error(
                    "live_share_exit_rearm_failed",
                    payload={"trade_id": now.trade_id, "error": str(again)[:160]},
                )
            # T852 B2 — 목표 청산은 부르는 쪽이 보유로 되돌리고(그때 이 줄도 지운다), 그 밖의
            # 청산은 감시 루프가 곧 다시 닫는다.
            self._queue_share_exit(before, after=EXIT_RETRY_BACKOFF_S)
            return False
        assert done is not None
        if left > 0:
            # 일부만 나갔다 — 원장은 닫힌 그대로 두고(되돌리면 거래소와 크기가 갈린다), 남은
            # 만큼만 지키는 손절을 걸어 두고 곧 다시 닫는다.
            self._exit_left_map()[now.trade_id] = left
            again = await self._rearm_share_stop(dc_replace(now, contracts=left, add_contracts=0))
            self._log.error(
                "live_share_exit_partial",
                payload={
                    "trade_id": now.trade_id,
                    "closed": closed,
                    "left": left,
                    "rearm_error": None if again is None else str(again)[:160],
                    "error": None if failure is None else str(failure)[:160],
                    "note": "몫 청산이 일부만 체결됐다 — 남은 만큼 손절을 걸고 곧 다시 닫는다",
                },
            )
            self.failures += 1
            self.last_error = f"몫 {now.trade_id} 청산 일부 체결 — {left} 계약 남음"[:200]
            self._queue_share_exit(before, after=SHARE_STALE_RETRY_S, count=False)
        else:
            self._exit_settled(now.trade_id)
        await self._note_order(
            now.trade_id,
            role=role,
            status=done.status.value,
            order_id=str(done.broker_order_id or ""),
            contracts=str(closed),
        )
        self._correct_exit_from_response(now.trade_id, done)  # T606 ③ — 응답 평단으로 · 요청 없음
        self._fired(
            "stop_exit" if stop_by_close else "signal_exit",
            f"{role} — 몫 {closed} 계약 (다른 몫 {others} 계약은 그대로)",
        )
        if left > 0:
            return True  # 나머지는 줄에 있다 — 부르는 쪽이 원장을 보유로 되돌리지 않게 참
        if size < mine:
            self._log.warning(
                "live_share_exit_short",
                payload={
                    "trade_id": now.trade_id,
                    "closed": size,
                    "mine": mine,
                    "note": "거래소에 몫보다 적게 남아 있었다 — 남은 만큼만 닫았다",
                },
            )
        return True

    async def _defer_short_exit(
        self, before: TradeRecord, now: TradeRecord, *, held: int, mine: int, others: int
    ) -> bool:
        """적게 보이는 몫 청산을 **미룰지** 정한다 — 미루면 다시 닫기 줄에 올린다 (T1225 결정 2).

        Args:
            before: 판정 전에 열려 있던 몫(다시 닫을 때 그대로 넘긴다).
            now: 원장이 닫은 그 몫.
            held: 거래소 계약 수(절댓값).
            mine: 이 몫 계약 수.
            others: 다른 열린 몫 계약 합.

        Returns:
            참이면 미뤘다(부르는 쪽은 닫지 않고 거짓을 돌려준다 · 이 몫 손절은 그대로 걸려
            있다). 거짓이면 예전 길로 간다 — 내 몫이 줄었다는 이름 있는 증거가 있거나, 미룬 지
            `SHARE_SHORT_DEFER_S` 가 지났다.

        Note:
            적게 보이는 까닭은 둘이다. ① 다른 몫이 거래소에서 이미 나갔는데 원장이 아직 든다
            (그 몫 손절 발동 뒤 점검이 원장을 닫기까지 13 ~ 53 초 · T1199). ② 내 몫이 이미 (일부)
            나갔다. ① 이면 지금 닫으면 덜 닫거나(남은 내 계약이 손절 없이 남는다) 아무것도 안
            닫고 내 손절만 거둔다. ② 는 이름 있는 체결이 말해 준다(`_share_shrunk_by_name`) —
            그때만 예전 길로 간다. 증거가 없으면 손절을 그대로 두고 `SHARE_STALE_RETRY_S` 뒤 다시
            닫는다. 그사이 점검이 다른 몫을 원장에서 닫으면(미룬 몫의 계약을 셈에 넣는다 ·
            `_parked_contracts`) 다음 시도가 내 몫을 다 닫는다.

            ⛔ 끝없이 미루지 않는다(규칙 #8-1 — 줄이는 행동을 막지 않는다). 상한을 넘기면 오류
            `live_share_exit_short_expired` 를 남기고 예전 길로 간다 — 그때 남는 계약은 계좌 대조의
            덮기(`cover_uncovered`)가 원장 계획 손절로 덮는다.
        """
        first = self._exit_short_map().setdefault(now.trade_id, time.monotonic())
        waited = time.monotonic() - first
        evidence = await self._share_shrunk_by_name(now)
        if evidence is not None:
            self._exit_short_map().pop(now.trade_id, None)
            self._log.warning(
                "live_share_exit_short_explained",
                payload={
                    "trade_id": now.trade_id,
                    "on_exchange": held,
                    "others": others,
                    "mine": mine,
                    "by_name": evidence,
                    "note": "내 몫이 줄었다는 이름 있는 체결이 있다 — 남은 만큼 닫는다",
                },
            )
            return False
        if waited >= SHARE_SHORT_DEFER_S:
            # 처음 미룬 시각은 남긴다 — 예전 길이 막혀(손절 못 거둠 · 주문 거절) 다시 닫을 때 미룸이
            # 새로 시작되지 않게. 끝나면 `_exit_settled` 가 지운다.
            self._log.error(
                "live_share_exit_short_expired",
                payload={
                    "trade_id": now.trade_id,
                    "on_exchange": held,
                    "others": others,
                    "mine": mine,
                    "waited_s": round(waited, 1),
                    "cap_s": SHARE_SHORT_DEFER_S,
                    "note": "적게 보이는 채 상한까지 갔다 — 예전 길(남은 만큼 닫기)로 간다 · 남는 "
                    "계약은 계좌 대조가 원장 계획 손절로 덮는다(유예 뒤)",
                },
            )
            return False
        self._exit_state()[0][now.trade_id] = before
        self._exit_due_map()[now.trade_id] = time.monotonic() + SHARE_STALE_RETRY_S
        self._log.warning(
            "live_share_exit_short_deferred",
            payload={
                "trade_id": now.trade_id,
                "on_exchange": held,
                "others": others,
                "mine": mine,
                "waited_s": round(waited, 1),
                "cap_s": SHARE_SHORT_DEFER_S,
                "note": "거래소가 원장 몫 합보다 적은데 내 몫이 줄었다는 이름 있는 증거가 없다 — "
                "안 닫았다(내 몫 손절이 계속 지킨다) · 곧 다시 닫는다",
            },
        )
        return True

    async def _share_shrunk_by_name(self, held: TradeRecord) -> str | None:
        """이 몫이 거래소에서 **줄었다는** 이름 있는 증거 — 다 나갔다는 증거보다 약한 쪽.

        T1225 결정 2.

        Args:
            held: 닫으려는 몫.

        Returns:
            증거 이름(`"목표 지정가 체결"` · `"몫 손절 발동"` · `"우리 청산 체결"`). 없거나 못
            읽으면 None — 부르는 쪽은 미룬다(손절 유지 · 상한 안).

        Note:
            - 이 몫 이름의 목표 지정가 체결 합이 원장이 아는 반익 · 잠그기 몫(`_half_closed`)보다
              크다 — 원장 모르게 더 팔렸다.
            - 발동한 조건부(`ao-{id}`)의 주인이 이 몫이다(일부 체결이어도).
            - 우리 시장가 청산(`cl`) 체결이 있는데 일부 체결 기억(`_exit_left_map`)이 없다 — 응답을
              못 받은 청산이 나갔다.

            ⛔ 매매 id 만 맞는 진입 · 불타기 체결은 증거가 아니다(닫는 쪽 체결만 센다 ·
            `closes_side`).
        """
        if not hasattr(self._orders, "recent_orders"):
            return None
        try:
            rows = await self._recent_rows(fresh=True)
        except Exception:
            return None
        filled = [row for row in rows if row.get("fill_price") and closes_side(row, held.direction)]

        def got(row: Mapping[str, str]) -> int:
            try:
                return max(
                    0, abs(int(str(row.get("size") or 0))) - abs(int(str(row.get("left") or 0)))
                )
            except ValueError:
                return 0

        sold_tp = sum(
            got(row) for row in filled if self._names_mine(str(row.get("text", "")), held, "tp")
        )
        if sold_tp > _half_closed(held):
            return "목표 지정가 체결"
        sold_cl = sum(
            got(row)
            for row in filled
            if _kind_after_trade(str(row.get("text", "")), held.trade_id) in ("cl", "close")
        )
        if sold_cl > 0 and held.trade_id not in self._exit_left_map():
            return "우리 청산 체결"
        fired = [row for row in filled if str(row.get("text", "")).startswith("ao-")]
        if not fired:
            return None
        owners = await self._fired_stop_owners(fired)
        if any(owners.get(str(row.get("text", ""))[3:]) == held.trade_id for row in fired):
            return "몫 손절 발동"
        return None

    async def _retry_share_exits(self) -> None:
        """막혔던 몫 청산을 다음 걸음에 다시 닫는다 (2026-09-30 SAND 사고).

        Note:
            `_apply_exit_share` 가 손절을 못 거둔 것으로 판정하면 닫지 않고 여기 적는다. 그 사이
            손절은 되돌려 걸려 있다. 다시 닫을 때 `_withdraw_share_orders` 가 되돌린 손절을 거두고
            시장가로 닫는다.
        """
        pending, tries_of = self._exit_state()
        if not pending:
            return
        due = self._exit_due_map()
        for trade_id, before in list(pending.items()):
            pending.pop(trade_id, None)
            due.pop(trade_id, None)
            self._log.warning(
                "live_share_exit_retry",
                payload={"trade_id": trade_id, "tries": tries_of.get(trade_id, 0)},
            )
            await self._reclose_share(before)

    async def _reclose_share(self, before: TradeRecord) -> None:
        """줄에서 꺼낸 몫 청산을 다시 닫는다 — **던지지 않고**, 터지면 다시 줄에 올린다 (T852 D9).

        Note:
            줄에서 먼저 빼고 부르므로, 안쪽이 예외를 내면 그 청산은 사라졌다(다시 안 닫음). 또
            걸음 시작에서 부르는 길은 예외가 그 봉의 판정까지 통째로 건너뛰게 했다.
        """
        try:
            await self._apply_exit_share(before)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            self.failures += 1
            self.last_error = f"몫 {before.trade_id} 다시 닫기 실패: {exc}"[:200]
            self._log.error(
                "live_share_exit_retry_failed",
                payload={"trade_id": before.trade_id, "error": str(exc)[:200]},
            )
            self._queue_share_exit(before, after=EXIT_RETRY_BACKOFF_S)

    async def _recover_pending_share_exits(self) -> None:
        """원장은 닫혔는데 거래소엔 남은 **몫 하나**를 찾아 다시 닫기 줄에 올린다 (T852 D5).

        Note:
            🔴 다시 닫기 줄(`_exit_retry`)은 메모리에만 있다. 청산이 미뤄진 사이에 판이 다시
            뜨면(배포 · 리더 상실) 줄이 사라져, 다른 몫이 열려 있는 한 **아무도 그 몫을 다시 닫지
            않았다**(이어받기 · 청산 복구는 "열린 기록 있음" 에서 돌아간다). 줄을 저장하는 대신
            **남아 있는 사실에서 되찾는다** — 상태가 하나 더 생기지 않고, 줄이 다른 까닭으로
            사라져도 같은 길이 받는다.

            아래가 **전부** 맞을 때만 올린다(추정하지 않는다 · D2):

            - (거래소 계약 수) 빼기 (열린 몫 합) = 최근(`ADOPT_STOP_LOOKBACK`) 세션이 닫은 기록
              **하나**의 계약 수(같은 방향)
            - 그 기록의 몫 손절이 거래소에 **아직 걸려 있다**(= 그 몫은 거래소에서 안 나갔다)
            - 그 몫 이름의 청산 · 목표 체결이 없다

            판이 뜰 때 한 번, 그리고 감사가 "거래소 계약 수 ≠ 몫 합" 이 이어진다고 볼 때 점검
            루프에서 돈다 — 평소에는 거래소를 묻지 않는다.
        """
        if self.observe_only or not self._shared or self._exit_state()[0]:
            return
        if not isinstance(self._orders, PositionAware) or not isinstance(self._orders, StopAware):
            return
        try:
            size = held_size(await self._orders.position_snapshot(self.instrument))
            if size == 0:
                return
            stops = await self._orders.open_stops(self.instrument)
        except Exception as exc:
            self._log.warning(
                "live_share_exit_recover_unreadable", payload={"error": str(exc)[:140]}
            )
            return
        records = self._session.ledger.records
        owed = sum(self._share_contracts(item) for item in records if item.outcome is Outcome.OPEN)
        extra = abs(size) - owed
        if extra <= 0:
            return
        alive_ids = {str(row.get("id", "")) for row in stops} - {""}
        alive = [str(row.get("text", "")) for row in stops]
        mode_of = getattr(self._session, "stop_mode_of", None)
        now = datetime.now(UTC)

        def unfinished(item: TradeRecord) -> bool:
            """세션이 닫았고 · 러너가 거래소로 옮기는 종류이고 · 그 몫 손절이 아직 걸려 있다."""
            if item.closed_at is None or now - item.closed_at > ADOPT_STOP_LOOKBACK:
                return False
            if (item.direction is Direction.LONG) != (size > 0):
                return False
            moved = item.outcome in (Outcome.SIGNAL_EXIT, Outcome.TIME_EXIT, Outcome.TAKE_PROFIT)
            if item.outcome in (Outcome.STOP_LOSS, Outcome.HALF_BREAKEVEN):
                moved = mode_of is not None and str(mode_of(item)) == "close"
            return (
                moved
                and self._share_contracts(item) == extra
                and not self._share_stop_gone(item, alive_ids, alive)
            )

        found = [item for item in records if unfinished(item)]
        if len(found) != 1:
            return
        target = found[0]
        if await self._share_out_by_name(target) is not None:
            return
        self._log.error(
            "live_share_exit_recovered",
            payload={
                "trade_id": target.trade_id,
                "outcome": target.outcome.value,
                "on_exchange": abs(size),
                "owed": owed,
                "note": "원장은 닫혔는데 거래소에 그 몫이 남아 있다(손절은 걸려 있다) — "
                "다시 닫기 줄에 올린다",
            },
        )
        self._queue_share_exit(target, after=0.0, count=False)

    async def _retry_stale_share_exits(self) -> None:
        """늦은 포지션 조회 때문에 미룬 몫 청산을 **걸음을 기다리지 않고** 다시 닫는다.

        Note:
            `_apply_exit_share` 가 "방금 든 몫이 조회에 아직 없다" 로 미루면 원장은 닫혔는데
            거래소에는 그 몫이 남는다(손절은 걸려 있다). 다음 걸음은 4H 판이면 4 시간 뒤라, 감시
            루프가 `SHARE_STALE_RETRY_S` 뒤에 다시 닫는다(2026-11-17 SUI 점검). 손절을 못 거둬
            미룬 것(`live_share_exit_stop_stuck`)은 여기서 안 본다 — 예전처럼 다음 걸음에 닫는다.

            걸음이 도는 중이면 건너뛴다 — 다음 틱이 다시 본다. 걸음 시작의 `_retry_share_exits`
            가 먼저 닫았으면 대기줄에 없어 아무것도 안 한다.
        """
        due = self._exit_due_map()
        if not due:
            return
        at = time.monotonic()
        ready = [trade_id for trade_id, when in due.items() if when <= at]
        if not ready or self._stepping.locked():
            return
        async with self._stepping:
            pending, _ = self._exit_state()
            for trade_id in ready:
                due.pop(trade_id, None)
                before = pending.pop(trade_id, None)
                if before is None:
                    continue
                self._log.warning(
                    "live_share_exit_retry",
                    payload={"trade_id": trade_id, "why": "watch"},
                )
                await self._reclose_share(before)
            await self._persist()

    async def cover_uncovered(self) -> str:
        """덮이지 않은 계약(축 D)에 **원장의 계획 손절**을 건다 — 계좌 대조가 유예 뒤에 부른다.

        T1225 결정 1.

        Returns:
            `placed`(걸었다) · `closed`(그 손절선을 가격이 이미 지나 덮이지 않은 계약만 시장가로
            닫았다) · `failed`(걸기 · 닫기 · 조회 실패 — 다음 대조가 다시 부른다) · `no_basis`
            (원장 근거가 없어 안 걸었다) · `covered`(이미 덮였다) · `flat`(포지션 0) · `busy`
            (걸음 중 · 방금 진입 · 방금 건 덮기의 목록 반영 대기) · `skipped`(그림자 · 관찰 전용 ·
            어댑터가 못 한다).

        Note:
            🔴 사건(T1225 §3 13 번 · 11-17 SUI): 몫 청산이 덜 닫고 내 몫 손절을 거둬 계약이 손절
            없이 남았고, 감사는 진입만 막은 채 사람을 8 시간 기다렸다. 사용자 결정(2026-12-07
            "권장대로" · §5 결정 1 (b)): **원장 근거가 있을 때만** 그 기록의 손절 계획으로 감량
            전용 몫 손절을 새 키(`UNCOVERED_STOP_LEG`)로 건다. 실현은 그 손절이 발동할 때뿐이다 —
            사람 몰래 손익을 확정하지 않는다(손절선이 이미 지난 때만 최후 수단
            `_panic_close_share` 와 같이 시장가 · `live_uncovered_stop_blown`).

            근거(`_cover_basis`): 최근(`ADOPT_STOP_LOOKBACK`) 원장이 닫은 같은 방향 **시스템**
            매매 하나 · 그 몫 손절은 거래소에 없고 · 끝난 주문 목록이 그 진입까지 닿고 · 이름 있는
            청산 체결(우리 청산 · 목표 · 그 몫 손절 발동)이 그 계약을 다 못 닫았다. 거는 계약 수 =
            min(덮이지 않은 계약 · 열린 몫과 미룬 몫 밖 계약 · 그 기록이 못 닫은 계약) · 덮기 합도
            뒤의 둘을 안 넘는다. 값 = 그 기록의 거래소 손절 자리(`_guard_price` — touch 면
            `planned_stop`)를 계약 눈금에 느슨한 쪽으로 맞춘 것(`_arm_stop` 과 같은 규칙) — 값을
            새로 만들지 않는다.

            ⛔ 안 거는 꼴(지금처럼 발견 · 진입 막음 · 사람): 몫 모드가 아니다(전량 손절 지킴이 ·
            이어받기가 맡는다) · 덮이지 않은 계약이 열린 몫의 것이다(몫 손절 지킴이가 건다) ·
            근거가 없거나 여럿이다(사람 주문 · 이어받은 몫 · 엔진 다리 · 목록이 진입까지 안 닿음).
            까닭은 `live_uncovered_stop_no_basis`.

            걸음 자물쇠 안에서 돈다(걸음 중이면 건너뛴다 · 다음 대조가 다시 부른다). 걸기 바로 앞에
            포지션 · 조건부를 다시 읽어 그사이 닫혔거나 덮였으면 안 건다. 같은 근거에 방금
            (`UNCOVERED_STOP_GRACE_S` 안) 걸었으면 목록이 아직 못 보여 줘도 또 걸지 않는다.
        """
        if self.observe_only or getattr(self, "shadow", False):
            self._log.info(
                "live_uncovered_stop_skipped",
                payload={
                    "symbol": self.instrument.symbol,
                    "reason": "그림자 · 관찰 전용 판 — 주문을 내지 않는다",
                },
            )
            return "skipped"
        if self._stepping.locked():
            return "busy"
        async with self._stepping:
            return await self._cover_uncovered_once()

    async def _cover_uncovered_once(self) -> str:
        """`cover_uncovered` 의 본체 — 걸음 자물쇠 안에서 돈다."""
        orders = self._orders
        if not self._shared:
            return self._cover_no_basis("몫 모드가 아니다 — 전량 손절 지킴이 · 이어받기가 맡는다")
        if (
            not isinstance(orders, PositionAware)
            or not isinstance(orders, StopAware)
            or not hasattr(orders, "stops_for")
        ):
            self._log.info(
                "live_uncovered_stop_skipped",
                payload={
                    "symbol": self.instrument.symbol,
                    "reason": "어댑터가 포지션 · 조건부를 못 읽거나 몫 손절을 못 건다",
                },
            )
            return "skipped"
        if self._entry_fresh():
            return "busy"  # 방금 든 계약이 아직 원장 · 손절에 안 실렸을 수 있다
        try:
            size = held_size(await orders.position_snapshot(self.instrument))
            stops = await orders.open_stops(self.instrument)
        except Exception as exc:
            return self._cover_failed(None, f"포지션 · 조건부 조회 실패: {exc}")
        if size == 0:
            return "flat"
        unread = "조건부 크기를 못 읽었다 — 덮인 계약을 셀 수 없다"
        guard = covered(stops, size)
        if guard == UNKNOWN:
            return self._cover_no_basis(unread, held=size)
        gap = abs(size) - guard
        if gap <= 0:
            return "covered"
        owed = await self._owed_on_exchange(stops)
        if abs(size) - owed <= 0:
            return self._cover_no_basis(
                "덮이지 않은 계약이 열린 몫의 것이다 — 몫 손절 지킴이가 건다",
                held=size,
                gap=gap,
                owed=owed,
            )
        try:
            rows = await self._recent_rows(fresh=True)
        except Exception as exc:
            return self._cover_failed(None, f"끝난 주문 조회 실패: {exc}")
        waiting = getattr(self._session, "waiting_trade", None)
        if waiting is not None and any(
            row.get("fill_price") and _kind_after_trade(str(row.get("text", "")), waiting.trade_id)
            for row in rows
        ):
            return "busy"  # 대기 진입 지정가가 채워졌는데 아직 원장에 안 옮겨졌다(30 초 점검)
        basis, unclosed, why = await self._cover_basis(rows, stops, long=size > 0)
        if basis is None:
            return self._cover_no_basis(why, held=size, gap=gap, owed=owed)
        sent = self._cover_sent_map().get(basis.trade_id)
        if sent is not None and time.monotonic() - sent < UNCOVERED_STOP_GRACE_S:
            return "busy"  # 방금 걸었다 — 목록 반영 전에 또 걸지 않는다
        want = min(gap, abs(size) - owed, unclosed)
        # 🔴 걸기 바로 앞에 다시 읽는다 — 그사이 닫혔거나(사람 · 다른 길) 덮였으면 안 건다.
        try:
            again = held_size(await orders.position_snapshot(self.instrument))
            stops = await orders.open_stops(self.instrument)
        except Exception as exc:
            return self._cover_failed(basis, f"걸기 전 다시 읽기 실패: {exc}")
        if again == 0 or (again > 0) != (size > 0):
            self._log.info(
                "live_uncovered_stop_skipped",
                payload={
                    "symbol": self.instrument.symbol,
                    "trade_id": basis.trade_id,
                    "reason": "걸기 전 다시 읽으니 포지션이 닫혔다(또는 방향이 바뀌었다)",
                },
            )
            return "flat"
        guard = covered(stops, again)
        if guard == UNKNOWN:
            return self._cover_no_basis(unread, held=again)
        owed = await self._owed_on_exchange(stops)
        want = min(want, abs(again) - guard)
        # 🔴 독립 검토 발견 2 — 덮기 **합**(이미 건 것 + 더 걸 것)이 원장 밖 계약 · 근거 기록이 못
        #    닫은 계약을 넘지 않는다. 더 걸 크기만 보면 틈이 다른 길(열린 몫 손절 빠짐)로 커질 때
        #    이미 덮은 몫 위에 쌓여 남의 몫 계약을 근거의 계획값 밑에 둔다.
        cap = min(abs(again) - owed, unclosed)
        if want <= 0 or cap <= 0:
            return "covered"
        return await self._place_cover(
            basis, want, stops, cap=cap, long=again > 0, held=again, owed=owed
        )

    async def _owed_on_exchange(self, stops: Sequence[Mapping[str, str]]) -> int:
        """원장이 거래소에 있다고 아는 계약 — 열린 몫 + 청산을 미룬 몫(손절이 걸린 것) (T1225).

        Args:
            stops: 걸린 조건부 목록.

        Returns:
            계약 합.

        Note:
            🔴 몫 갈림(`_share_mismatch` — 몫 점검이 어느 몫이 나갔는지 못 가름 · 감사 합 갈림)
            중에는 **손절이 목록에 없는 열린 몫**을 세지 않는다(독립 검토 발견 1). 그 몫은
            거래소에서 이미 나갔는데 원장만 든 유령일 수 있고, 세면 남은 계약을 "열린 몫의 것" 으로
            읽어 끝내 못 덮는다. 진짜로 남은 몫이어도 손해가 작다 — 제 손절은 몫 손절 지킴이가
            다시 걸고, 덮기 크기는 근거 기록이 못 닫은 계약을 안 넘으며(감량 전용), 최악이 잠깐의
            이중이다.
            갈림이 없을 때는 넣지 않는다 — 지킴이가 손절을 다시 거는 몇 초 사이 남의 계획값으로 그
            몫 계약을 덮지 않게.
        """
        opened = [item for item in self._session.ledger.records if item.outcome is Outcome.OPEN]
        if getattr(self, "_share_mismatch", ""):
            alive_ids = {str(row.get("id", "")) for row in stops} - {""}
            alive = [str(row.get("text", "")) for row in stops]
            opened = [item for item in opened if not self._share_stop_gone(item, alive_ids, alive)]
        mine = sum(self._share_contracts(item) for item in opened)
        return mine + (await self._parked_contracts(stops) or 0)

    def _ledger_doubt(self, stops: Sequence[Mapping[str, str]]) -> str:
        """원장 셈을 **지금 믿을 수 없는** 까닭 — 없으면 빈 문자열 (T1225 독립 검토 발견 1).

        Args:
            stops: 걸린 조건부 목록.

        Returns:
            몫 갈림(`_share_mismatch`) · 계약 수 모르는 열린 몫 · 손절이 목록에 없는 열린 몫 가운데
            처음 본 것.

        Note:
            덮기 거두기 · 줄이기(`_tidy_covers`)는 이 동안 아무것도 안 한다 — 원장 밖 계약을
            원장으로 세는데 원장이 틀렸으면 살아 있는 남은 계약의 덮기를 거둔다. 무방비보다 이중이
            낫다.
        """
        mismatch = str(getattr(self, "_share_mismatch", "") or "")
        if mismatch:
            return f"몫 갈림 — {mismatch[:80]}"
        alive_ids = {str(row.get("id", "")) for row in stops} - {""}
        alive = [str(row.get("text", "")) for row in stops]
        for item in self._session.ledger.records:
            if item.outcome is not Outcome.OPEN:
                continue
            if self._share_contracts(item) <= 0:
                return f"계약 수 모르는 열린 몫 {item.trade_id}"
            if self._share_stop_gone(item, alive_ids, alive):
                return f"손절이 목록에 없는 열린 몫 {item.trade_id}"
        return ""

    async def _cover_basis(
        self, rows: Sequence[Mapping[str, str]], stops: Sequence[Mapping[str, str]], *, long: bool
    ) -> tuple[TradeRecord | None, int, str]:
        """덮이지 않은 계약의 **원장 근거** — 그 계약을 남긴 것으로 보이는 닫힌 시스템 매매 하나.

        T1225 결정 1.

        Args:
            rows: 끝난 주문 목록(새로 읽은 것).
            stops: 걸린 조건부 목록.
            long: 거래소 포지션이 롱인가.

        Returns:
            (근거 기록 · 그 기록을 이름 있는 체결이 못 닫은 계약 수 · 근거가 없을 때의 까닭).
            근거가 없으면 (None, 0, 까닭).

        Note:
            ⛔ 추정하지 않는다(D2). 후보가 둘 이상이거나, 목록이 어느 후보의 진입까지 안 닿아 그
            후보의 이름 있는 체결을 다 셀 수 없으면 근거 없음이다 — 다른 매매의 계획을 남의 계약에
            걸지 않는다. 사람(`HUMAN`) · 이어받은(`ADOPTED`) · AI 기록은 세션이 정한 계획이 아니라
            후보가 아니다. 청산을 미룬 몫은 제 손절이 지키므로 후보가 아니다.

            독립 검토 발견 4 — 강제청산(`LIQUIDATED`)으로 닫힌 기록은 후보가 아니다(강제청산 ·
            ADL 체결엔 우리 이름이 없어 "다 못 닫았다" 로 잘못 읽힌다). 발동한 조건부(`ao-`)의
            주인을 저장소에서 **못 읽었고** 주인 모를 발동 체결이 있으면 근거 없음이다 — 그 체결이
            후보의 것일 수 있어 덜 세면 "다 못 닫았다" 로 읽는다.
        """
        want = Direction.LONG if long else Direction.SHORT
        when = self._session.cursor
        pending = self._exit_state()[0]
        alive_ids = {str(row.get("id", "")) for row in stops} - {""}
        alive = [str(row.get("text", "")) for row in stops]
        fired = [
            row
            for row in rows
            if str(row.get("text", "")).startswith("ao-") and row.get("fill_price")
        ]
        owners, read = await self._fired_stop_owners_read(fired) if fired else ({}, True)
        if not read and any(str(row.get("text", ""))[3:] not in owners for row in fired):
            return (
                None,
                0,
                "발동한 손절의 주인을 저장소에서 못 읽었다 — 이름 있는 체결을 다 셀 수 없다",
            )
        found: list[tuple[TradeRecord, int]] = []
        blind: list[str] = []
        for item in self._session.ledger.records:
            if item.outcome in _NOT_REALISED or item.actor is not Actor.SYSTEM:
                continue
            if item.outcome is Outcome.LIQUIDATED:
                continue
            if item.direction is not want or item.trade_id in pending:
                continue
            if item.closed_at is None or when - item.closed_at > ADOPT_STOP_LOOKBACK:
                continue
            whole = int(item.contracts) + int(item.add_contracts)
            if whole <= 0 or item.planned_stop <= 0:
                continue
            if not self._share_stop_gone(item, alive_ids, alive):
                continue  # 제 몫 손절이 아직 걸려 있다 — 그 계약은 덮여 있다(D5 몫)
            if not _history_reaches(rows, item):
                blind.append(item.trade_id)
                continue
            left = whole - _closed_by_name(rows, item, owners)
            if left > 0:
                found.append((item, left))
        if len(found) == 1 and not blind:
            return found[0][0], found[0][1], ""
        if len(found) + len(blind) > 1:
            names = ", ".join([item.trade_id for item, _ in found] + blind)
            return None, 0, f"근거 후보가 여럿이다({names}) — 어느 계획인지 가르지 않는다"
        if blind:
            return (
                None,
                0,
                f"끝난 주문 목록이 근거 후보({blind[0]})의 진입까지 안 닿는다 — "
                "이름 있는 체결을 다 셀 수 없다",
            )
        return (
            None,
            0,
            "최근 원장이 닫은 같은 방향 시스템 매매 가운데 이름 있는 체결이 다 못 닫은 것이 "
            "없다 — 사람 주문 · 이어받은 몫 · 엔진 다리 · 지난 판의 계약일 수 있다",
        )

    async def _place_cover(
        self,
        basis: TradeRecord,
        want: int,
        stops: Sequence[Mapping[str, str]],
        *,
        cap: int,
        long: bool,
        held: int,
        owed: int,
    ) -> str:
        """근거 기록의 계획 손절로 `want` 계약을 더 덮는다 — 덮기 키 하나에 크기를 모아 건다.

        T1225 결정 1.

        Args:
            basis: 근거 기록.
            want: 더 덮을 계약 수(덮이지 않은 계약 안).
            stops: 걸기 전에 다시 읽은 조건부 목록.
            cap: 덮기 **합**의 상한 — min(원장 밖 계약 · 근거 기록이 못 닫은 계약).
            long: 거래소 포지션이 롱인가.
            held: 걸기 전에 다시 읽은 거래소 포지션(부호 포함).
            owed: 원장이 아는 계약(열린 몫 + 미룬 몫).

        Returns:
            `placed` · `covered`(같은 값 · 크기가 이미 있었다 · 상한까지 이미 덮었다) · `closed` ·
            `failed` · `no_basis`.

        Note:
            같은 키(`UNCOVERED_STOP_LEG`)의 덮기가 이미 있으면 그 크기에 더해 **갈아 끼운다**
            (어댑터의 몫 손절 규칙 — 새로 건 뒤 옛것을 거둔다 · 무방비보다 이중이 낫다). 키 하나라
            겹쳐 쌓이지 않는다. 합은 `cap` 을 안 넘는다(독립 검토 발견 2).

            값은 `_arm_stop` 과 같은 길(`_guard_price` → 눈금 느슨한 쪽)이다(발견 8) — touch 면
            계획 손절, close 면(청산이 있는 시장) 보호 손절. 선언 94 가운데 close 가 4 라(12-07)
            값 차가 0 이라고 못 한다 — 계획 손절을 그대로 걸면 close 매매법 기록의 남은 계약을
            닿기만 해도 닫는다.
        """
        kind = OrderKind.STOP_LOSS.value
        key = order_key(basis.trade_id, kind, UNCOVERED_STOP_LEG, self._run_key)
        memo = self._cover_map()
        known = memo.get(basis.trade_id, ("", 0))[0]
        have = 0
        for row in stops:
            if not row.get("trigger_price"):
                continue
            if (known and str(row.get("id", "")) == known) or same_share(
                str(row.get("text", "")), key
            ):
                with contextlib.suppress(ArithmeticError, ValueError):
                    have += abs(int(Decimal(str(row.get("size") or 0))))
        want = min(want, cap - have)
        if want <= 0:
            return "covered"  # 상한까지 이미 덮었다 — 남은 틈은 근거 밖(열린 몫 손절 등)이다
        total = have + want
        try:
            spec = await self._contract_spec()
        except Exception as exc:
            return self._cover_failed(basis, f"계약 명세 조회 실패: {exc}")
        tick = Decimal(str(spec.get("order_price_round", "0.1")))
        price = _on_tick(self._guard_price(basis), tick, long=long)
        place = self._orders.stops_for  # type: ignore[attr-defined]
        try:
            made = cast(
                "str | None", await place(self.instrument, price, long=long, size=total, key=key)
            )
        except Exception as first:
            if not any(label in str(first) for label in TRIGGER_REJECTED):
                return self._cover_failed(basis, str(first))
            # `_arm_stop` 과 같다 — 발동가 == 현재가 거절이면 한 눈금만 느슨하게 다시. 그래도 같은
            # 소리면 가격이 이미 지났다.
            loose = price - tick if long else price + tick
            try:
                made = cast(
                    "str | None",
                    await place(self.instrument, loose, long=long, size=total, key=key),
                )
            except Exception as again:
                if any(label in str(again) for label in TRIGGER_REJECTED):
                    return await self._cover_blown(basis, want, str(again), long=long)
                return self._cover_failed(basis, str(again))
            price = loose
        self._cover_sent_map()[basis.trade_id] = time.monotonic()
        if not made:
            return "covered"  # 같은 값 · 같은 크기가 이미 걸려 있었다(목록이 아까 못 보여 줬다)
        memo[basis.trade_id] = (str(made), total)
        self._cover_long_map()[basis.trade_id] = long
        confirmed: bool | None = None
        with contextlib.suppress(Exception):
            after = await cast("StopAware", self._orders).open_stops(self.instrument)
            confirmed = any(str(row.get("id", "")) == str(made) for row in after)
        self._log.warning(
            "live_uncovered_stop_placed",
            payload={
                "symbol": self.instrument.symbol,
                "trade_id": basis.trade_id,
                "playbook": basis.playbook,
                "direction": "롱" if long else "숏",
                "contracts": want,
                "total": total,
                "stop": str(price),
                "planned_stop": str(basis.planned_stop),
                "on_exchange": held,
                "owed": owed,
                "stop_id": str(made),
                "listed": confirmed,
                "note": "원장이 닫은 그 매매의 계획 손절로 덮이지 않은 계약을 덮었다"
                "(감량 전용 · 새 키) — 실현은 발동할 때뿐 · 원장 · 거래소 크기 갈림은 그대로 "
                "사람이 본다",
            },
        )
        self._fired("uncovered_stop", f"덮이지 않은 {want} 계약에 원장 계획 손절 {price} 을 걸었다")
        await self._note_order(
            basis.trade_id,
            role=COVER_STOP_ROLE,
            status="open",
            order_id=str(made),
            contracts=str(total),
            price=price,
        )
        return "placed"

    async def _cover_blown(self, basis: TradeRecord, want: int, error: str, *, long: bool) -> str:
        """덮을 손절선을 가격이 **이미 지났다** — 최후 수단과 같이 덮이지 않은 계약만 시장가로.

        Args:
            basis: 근거 기록.
            want: 덮이지 않은 계약 수(닫을 수의 상한).
            error: 거래소 거절 문구.
            long: 덮으려던 포지션이 롱인가.

        Returns:
            `closed`(다 닫았다) · `failed`(못 읽음 · 시장가 실패 · 일부만 체결 — 다음 대조가 다시) ·
            `covered` · `flat`(던지기 전 다시 읽으니 닫을 것이 없다) · `no_basis`(스위치 꺼짐).

        Note:
            몫 손절 지킴이의 `StopBlownError → _panic_close_share` 와 같은 정책이다 — 그 손절이
            걸려 있었다면 이미 발동했을 자리다(사용자 12-07 확정). 안전장치도 같은 수준으로 둔다
            (독립 검토 발견 3): 던지기 **바로 앞에** 포지션 · 조건부 · 끝난 주문을 다시 읽어
            닫을 수를 다시 세고(`_blown_amount`), 크기를 모르면 던지지 않는다. 응답의 체결 수를
            보고(`_filled_of`) 다 닫았을 때만 `closed` 다 — 덜 닫혔으면 `failed` 로 돌려 다음 대조가
            남은 만큼 다시 본다. 보낸 시각(`_cover_sent_map`)은 다 닫았을 때만 적는다 — 던지다
            실패했는데 적으면 다음 대조가 유예 내내 "방금 보냈다" 로 건너뛴다.

            주문 이름은 근거 기록의 청산(`cl`) · 다리 `UNCOVERED_STOP_LEG` 라 다시 셀 때 이름 있는
            체결로 세어져(`_closed_by_name`) 두 번 닫지 않는다. 감량 전용 시장가라 넘쳐도 안
            뒤집힌다. 던지기 앞에 `live_uncovered_stop_blown`(⚠️) · 다 닫으면
            `live_uncovered_stop_closed`(정보) · 못 닫았을 때만 `live_uncovered_stop_failed`(⛔).
        """
        if not UNCOVERED_BLOWN_CLOSE:
            return self._cover_no_basis(
                "손절선이 이미 지났다 — 시장가로 닫지 않는다(UNCOVERED_BLOWN_CLOSE 꺼짐)",
                contracts=want,
            )
        why = "덮을 원장 계획 손절선을 가격이 이미 지났다(T1225 결정 1)"
        amount, reason = await self._blown_amount(basis, want, long=long)
        if amount is None:
            return self._cover_failed(basis, f"던지기 전 다시 읽기 실패 — 안 던졌다: {reason}")
        if amount <= 0:
            self._log.info(
                "live_uncovered_stop_skipped",
                payload={
                    "symbol": self.instrument.symbol,
                    "trade_id": basis.trade_id,
                    "reason": f"던지기 전 다시 읽으니 닫을 것이 없다 — {reason}",
                },
            )
            return "flat" if reason.startswith("포지션") else "covered"
        # 로그를 먼저(P5) — 던질 것을 경고로 남긴다. `live_runner_panic_close`(몫 손절 지킴이의
        # 최후 수단 · 점검이 ⛔ 로 센다)는 쓰지 않는다: 다 닫히면 이 일은 ⚠️ 이고(사람이 원장 ·
        # 거래소 갈림을 본다), 못 닫았을 때만 `live_uncovered_stop_failed` 가 ⛔ 다.
        self._log.warning(
            "live_uncovered_stop_blown",
            payload={
                "symbol": self.instrument.symbol,
                "trade_id": basis.trade_id,
                "contracts": amount,
                "stop": str(self._guard_price(basis)),
                "why": why,
                "error": error[:200],
                "note": "손절선이 이미 지나 손절을 못 건다 — 최후 수단과 같이 덮이지 않은 "
                "계약만 시장가로 닫는다(감량 전용)",
            },
        )
        try:
            done = await self._orders.submit_order(
                close_order(
                    basis, self.instrument, amount, run=self._run_key, revision=UNCOVERED_STOP_LEG
                )
            )
        except Exception as exc:
            await self._note_order(
                basis.trade_id, role=COVER_CLOSE_ROLE, status="rejected", error=str(exc)[:180]
            )
            return self._cover_failed(
                basis,
                f"🔴 덮기 손절도 시장가도 실패 — 덮이지 않은 계약이 무방비 · 다음 대조가 다시: "
                f"{exc}",
            )
        self.orders += 1
        got = self._filled_of(done, amount)
        await self._note_order(
            basis.trade_id,
            role=COVER_CLOSE_ROLE,
            status=done.status.value,
            order_id=str(done.broker_order_id or ""),
            contracts=str(got),
        )
        if got < amount:
            self.failures += 1
            self.last_error = f"덮기 시장가가 {amount} 가운데 {got} 만 체결 — 다음 대조가 다시"[
                :200
            ]
            self._log.error(
                "live_uncovered_stop_failed",
                payload={
                    "symbol": self.instrument.symbol,
                    "trade_id": basis.trade_id,
                    "closed": got,
                    "left": amount - got,
                    "status": done.status.value,
                    "note": "시장가(IOC)가 일부만 체결됐다 — 남은 계약은 다음 대조가 다시 본다",
                },
            )
            return "failed"
        self._cover_sent_map()[basis.trade_id] = time.monotonic()
        self.last_error = f"덮기 손절선이 이미 지나 {amount} 계약을 시장가로 닫았다"[:200]
        self._log.info(
            "live_uncovered_stop_closed",
            payload={
                "symbol": self.instrument.symbol,
                "trade_id": basis.trade_id,
                "contracts": got,
                "status": done.status.value,
                "order_id": str(done.broker_order_id or ""),
            },
        )
        self._fired("uncovered_close", f"덮을 손절선이 이미 지나 {amount} 계약을 시장가로 닫았다")
        return "closed"

    async def _blown_amount(
        self, basis: TradeRecord, want: int, *, long: bool
    ) -> tuple[int | None, str]:
        """지난 손절선 시장가로 **지금** 닫을 계약 수 — 던지기 바로 앞에 다시 읽어 센다.

        Args:
            basis: 근거 기록.
            want: 처음 센 덮이지 않은 계약 수(상한).
            long: 덮으려던 포지션이 롱인가.

        Returns:
            (닫을 수 · 까닭). 못 읽거나 크기를 모르면 (None, 까닭) — 부르는 쪽은 던지지 않는다
            (`_panic_close_share` 처럼 추정해 던지면 남의 몫을 판다). 0 이면 닫을 것이 없다.

        Note:
            닫을 수 = min(처음 센 수 · 덮이지 않은 계약 · 원장 밖 계약 · 근거 기록을 이름 있는
            체결이 못 닫은 계약). 포지션이 0 이거나 뒤집혔으면 0.
        """
        orders = self._orders
        if not isinstance(orders, PositionAware) or not isinstance(orders, StopAware):
            return None, "어댑터가 포지션 · 조건부를 못 읽는다"
        try:
            size = held_size(await orders.position_snapshot(self.instrument))
            stops = await orders.open_stops(self.instrument)
            rows = await self._recent_rows(fresh=True)
        except Exception as exc:
            return None, str(exc)[:140]
        if size == 0 or (size > 0) != long:
            return 0, "포지션이 닫혔거나 뒤집혔다"
        guard = covered(stops, size)
        if guard == UNKNOWN:
            return None, "조건부 크기를 못 읽었다"
        if not _history_reaches(rows, basis):
            return None, "끝난 주문 목록이 근거 기록의 진입까지 안 닿는다"
        fired = [
            row
            for row in rows
            if str(row.get("text", "")).startswith("ao-") and row.get("fill_price")
        ]
        owners, read = await self._fired_stop_owners_read(fired) if fired else ({}, True)
        if not read and any(str(row.get("text", ""))[3:] not in owners for row in fired):
            return None, "발동한 손절의 주인을 저장소에서 못 읽었다"
        owed = await self._owed_on_exchange(stops)
        whole = int(basis.contracts) + int(basis.add_contracts)
        unclosed = whole - _closed_by_name(rows, basis, owners)
        amount = min(want, abs(size) - guard, abs(size) - owed, unclosed)
        return max(0, amount), "덮였거나 원장 밖 계약 · 근거가 못 닫은 계약이 없다"

    def _cover_no_basis(self, reason: str, **facts: int) -> str:
        """덮기 손절을 **안 건** 까닭을 남긴다 — 발견 · 진입 막음은 그대로(사람)."""
        self._log.error(
            "live_uncovered_stop_no_basis",
            payload={
                "symbol": self.instrument.symbol,
                "reason": reason,
                **facts,
                "note": "손절을 걸지 않았다 — 계좌 대조가 그 종목 진입을 막고 사람이 본다"
                "(지금까지와 같음)",
            },
        )
        return "no_basis"

    def _cover_failed(self, basis: TradeRecord | None, error: str) -> str:
        """덮기 손절을 못 걸었다 — 다음 대조가 다시 부른다(유예가 지난 채면 대조 주기마다)."""
        self.failures += 1
        self.last_error = f"덮이지 않은 계약에 손절을 못 걸었다: {error}"[:200]
        self._log.error(
            "live_uncovered_stop_failed",
            payload={
                "symbol": self.instrument.symbol,
                "trade_id": None if basis is None else basis.trade_id,
                "error": error[:200],
                "note": "덮기 손절을 못 걸었다 — 다음 대조가 다시 부른다",
            },
        )
        return "failed"

    def _cover_map(self) -> dict[str, tuple[str, int]]:
        """근거 매매 id → (건 덮기 손절 id · 그 크기) — 거두기 · 발동 주인 찾기에 쓴다."""
        return cast("dict[str, tuple[str, int]]", self.__dict__.setdefault("_cover_stops", {}))

    def _cover_sent_map(self) -> dict[str, float]:
        """근거 매매 id → 덮기를 마지막으로 보낸 monotonic 시각 — 목록 반영 전 두 번 걸기 막기."""
        return cast("dict[str, float]", self.__dict__.setdefault("_cover_sent", {}))

    def _cover_spare_map(self) -> dict[str, float]:
        """근거 매매 id → 덮던 계약이 사라진 것을 처음 본 monotonic 시각 (`_tidy_covers`)."""
        return cast("dict[str, float]", self.__dict__.setdefault("_cover_spare", {}))

    def _cover_long_map(self) -> dict[str, bool]:
        """근거 매매 id → 덮기를 건 때 포지션이 롱이었나 (독립 검토 발견 7).

        포지션이 뒤집힌 뒤 덮기를 그 새 방향으로 갈아 끼우면 옛 근거의 계획값이 반대편 계약에
        걸린다 — 거둘지 줄일지를 가르는 데 건 때의 방향을 쓴다.
        """
        return cast("dict[str, bool]", self.__dict__.setdefault("_cover_long", {}))

    async def _tidy_covers(self) -> None:
        """덮던 계약이 **다른 길로 사라졌으면** 그 덮기 손절을 거둔다 — 열린 몫 계약을 닫지 않게.

        T1225 결정 1.

        Note:
            덮기 손절은 감량 전용이라 포지션 전체에서 그 크기만큼 닫는다. 덮던 남은 계약을 사람이
            닫거나 다른 길이 치우면, 남은 덮기가 나중에 열린 몫의 계약을 그 옛 계획 값에서 닫는다.
            원장 밖 계약(거래소 - 열린 몫 - 미룬 몫)이 덮기 크기보다 적은 채
            `UNCOVERED_STOP_GRACE_S` 넘게 이어지면 — 한 번 본 것으로는 안 고친다(원장 반영 지연 ·
            T1199 13 ~ 53 초) — 원장 밖 계약이 아직 있으면 **같은 키 · 같은 값으로 그 크기만
            갈아 끼우고**(`_resize_cover` · 통째로 거두면 남은 계약이 다음 유예 동안 무방비다),
            0 이면 거둔다. 덮기가 여럿이면 원장 밖 계약을 기억 순서대로 나눠 준다.

            ⚠️ 이 판이 **건 것만** 본다(기억 · `_cover_map`). 판이 다시 뜨면 기억이 비어 옛 덮기는
            여기서 안 거둔다 — 포지션이 0 이 되면 남은 주문 거두기(`_sweep_after_close`)가 받고, 그
            전에는 거래소 목록에 남는다(T1225 문서 남은 일).

            🔴 원장을 못 믿는 동안(`_ledger_doubt` — 몫 갈림 · 계약 수 모르는 열린 몫 · 손절이
            목록에 없는 열린 몫)은 거두지도 줄이지도 않는다(독립 검토 발견 1). 원장 밖 계약을
            원장으로 세는데, 거래소에서 나간 유령 몫을 원장이 들고 있으면 원장 밖 계약이 음수로 보여
            살아 있는 남은 계약의 덮기를 거둔다. 유예도 그동안 다시 센다. 포지션이 **건 때와 반대
            방향**이면 줄이지 않고 유예 뒤 거둔다(발견 7 — 옛 근거의 계획값을 반대편 계약에 걸지
            않는다).
        """
        memo = self._cover_map()
        if not memo or self.observe_only:
            return
        orders = self._orders
        if not isinstance(orders, PositionAware) or not isinstance(orders, StopAware):
            return
        try:
            size = held_size(await orders.position_snapshot(self.instrument))
            stops = await orders.open_stops(self.instrument)
        except Exception as exc:
            self._log.warning(
                "live_uncovered_stop_tidy_unreadable", payload={"error": str(exc)[:140]}
            )
            return
        listed = {str(row.get("id", "")): row for row in stops}
        listed.pop("", None)
        doubt = self._ledger_doubt(stops)
        spare = abs(size) - await self._owed_on_exchange(stops) if size and not doubt else 0
        room = spare  # 덮기 여럿이면 원장 밖 계약을 차례로 나눠 준다
        first_seen = self._cover_spare_map()
        sides = self._cover_long_map()
        for trade_id, (stop_id, contracts) in list(memo.items()):
            if stop_id not in listed:
                memo.pop(trade_id, None)
                first_seen.pop(trade_id, None)
                sides.pop(trade_id, None)
                self._log.info(
                    "live_uncovered_stop_gone",
                    payload={
                        "trade_id": trade_id,
                        "stop_id": stop_id,
                        "note": "덮기 손절이 목록에 없다(발동 · 만료 · 사람 · 남은 주문 "
                        "거두기) — 기억을 지운다",
                    },
                )
                continue
            if doubt:
                if first_seen.pop(trade_id, None) is not None:
                    self._log.info(
                        "live_uncovered_stop_tidy_held",
                        payload={
                            "trade_id": trade_id,
                            "stop_id": stop_id,
                            "doubt": doubt,
                            "note": "원장을 못 믿는 동안은 덮기를 거두지도 줄이지도 않는다 — "
                            "무방비보다 이중이 낫다",
                        },
                    )
                continue
            long = sides.get(trade_id, size > 0)
            flipped = size != 0 and (size > 0) != long
            if not flipped and room >= contracts:
                room -= contracts
                first_seen.pop(trade_id, None)
                continue
            since = first_seen.setdefault(trade_id, time.monotonic())
            if time.monotonic() - since < UNCOVERED_STOP_GRACE_S:
                if not flipped:
                    room = max(0, room - contracts)
                continue
            if room > 0 and not flipped:
                # 🔴 일부만 남았다 — 통째로 거두면 남은 계약이 다음 유예 동안 무방비다.
                #    같은 키 · 같은 값으로 남은 크기만 갈아 끼운다(어댑터: 새로 건 뒤 옛것을 거둠).
                keep = room
                room = 0
                await self._resize_cover(
                    trade_id, listed[stop_id], keep, long=long, on_exchange=size
                )
                continue
            cancel = getattr(orders, "cancel_stop", None)
            if cancel is None:
                continue
            try:
                await cancel(stop_id)
            except Exception as exc:
                self._log.warning(
                    "live_uncovered_stop_withdraw_failed",
                    payload={"trade_id": trade_id, "stop_id": stop_id, "error": str(exc)[:140]},
                )
                continue
            memo.pop(trade_id, None)
            first_seen.pop(trade_id, None)
            sides.pop(trade_id, None)
            self._log.warning(
                "live_uncovered_stop_withdrawn",
                payload={
                    "trade_id": trade_id,
                    "stop_id": stop_id,
                    "covered": contracts,
                    "spare": spare,
                    "on_exchange": size,
                    "flipped": flipped,
                    "note": "덮던 남은 계약이 다른 길로 사라졌다(또는 포지션이 뒤집혔다) — 열린 "
                    "몫 계약을 닫지 않게 거뒀다",
                },
            )

    async def _resize_cover(
        self,
        trade_id: str,
        row: Mapping[str, str],
        keep: int,
        *,
        long: bool,
        on_exchange: int,
    ) -> None:
        """덮기 손절을 **같은 키 · 같은 값**으로 `keep` 계약만 남게 갈아 끼운다 (T1225 결정 1).

        Args:
            trade_id: 근거 매매 id(덮기 키의 주인).
            row: 지금 걸린 덮기 조건부 줄(값을 거기서 읽는다 — 새로 만들지 않는다).
            keep: 남길 계약 수(원장 밖 계약 · 0 보다 크다).
            long: 거래소 포지션이 롱인가.
            on_exchange: 거래소 포지션(부호 포함 · 기록용).

        Note:
            어댑터 몫 손절 규칙(`stops_for` · 크기가 다르면 새로 건 뒤 옛것을 거둔다)을 그대로 쓴다.
            값을 못 읽거나 갈아 끼우기가 던지면 옛 덮기를 **그대로 두고** 경고만 남긴다 — 무방비보다
            이중이 낫다. 다음 점검이 다시 해 본다.
        """
        stop_id = str(row.get("id", ""))
        key = order_key(trade_id, OrderKind.STOP_LOSS.value, UNCOVERED_STOP_LEG, self._run_key)
        try:
            price = Decimal(str(row.get("trigger_price") or ""))
            place = self._orders.stops_for  # type: ignore[attr-defined]
            made = cast(
                "str | None",
                await place(self.instrument, price, long=long, size=keep, key=key),
            )
        except Exception as exc:
            self._log.warning(
                "live_uncovered_stop_resize_failed",
                payload={
                    "trade_id": trade_id,
                    "stop_id": stop_id,
                    "keep": keep,
                    "error": str(exc)[:140],
                    "note": "갈아 끼우기 실패 — 옛 덮기를 그대로 둔다(무방비보다 이중) · 다음 "
                    "점검이 다시 본다",
                },
            )
            return
        new_id = str(made) if made else stop_id
        self._cover_map()[trade_id] = (new_id, keep)
        self._cover_spare_map().pop(trade_id, None)
        self._cover_sent_map()[trade_id] = time.monotonic()
        self._log.warning(
            "live_uncovered_stop_resized",
            payload={
                "trade_id": trade_id,
                "old_stop_id": stop_id,
                "stop_id": new_id,
                "contracts": keep,
                "stop": str(price),
                "on_exchange": on_exchange,
                "note": "덮던 계약 일부가 다른 길로 사라졌다 — 같은 값으로 남은 크기만 덮는다",
            },
        )
        await self._note_order(
            trade_id,
            role=COVER_STOP_ROLE,
            status="open",
            order_id=new_id,
            contracts=str(keep),
            price=price,
        )

    def _exit_state(self) -> tuple[dict[str, TradeRecord], dict[str, int]]:
        """막힌 몫 청산 대기줄과 미룬 횟수 — 생성자를 우회한 더블에도 안전하게 만든다."""
        state = self.__dict__
        retry = state.setdefault("_exit_retry", {})
        tries = state.setdefault("_exit_tries", {})
        return retry, tries

    def _exit_due_map(self) -> dict[str, float]:
        """늦은 조회로 미룬 몫 청산 → 다시 닫아 볼 monotonic 시각 — 더블에도 있게."""
        return cast("dict[str, float]", self.__dict__.setdefault("_exit_due", {}))

    def _exit_stale_set(self) -> set[str]:
        """늦은 조회로 한 번 미룬 몫 id — 더블에도 있게."""
        return cast("set[str]", self.__dict__.setdefault("_exit_stale_seen", set()))

    def _exit_left_map(self) -> dict[str, int]:
        """몫 → 청산이 일부만 체결돼 **아직 닫을 계약 수** (T852 B1) — 더블에도 있게."""
        return cast("dict[str, int]", self.__dict__.setdefault("_exit_left", {}))

    def _exit_short_map(self) -> dict[str, float]:
        """적게 보여 미룬 몫 청산 → 처음 미룬 monotonic 시각 (T1225 결정 2) — 더블에도 있게."""
        return cast("dict[str, float]", self.__dict__.setdefault("_exit_short_since", {}))

    async def _parked_contracts(
        self, stops: Sequence[Mapping[str, str]] | None = None
    ) -> int | None:
        """청산을 미룬 몫(원장은 닫음)이 거래소에 **아직 든** 계약 합 (T1225 결정 2).

        Args:
            stops: 이미 읽은 조건부 목록. None 이면 미룬 몫이 있을 때만 새로 읽는다.

        Returns:
            그 몫 손절이 아직 걸려 있는 미룬 몫들의 계약 합(일부 체결 기억이 있으면 남은 만큼).
            미룬 몫이 없으면 0(거래소를 안 묻는다). 조건부 목록을 못 읽으면 None.

        Note:
            손절이 사라진 미룬 몫은 세지 않는다 — 그 몫은 거래소에서 이미 나갔을 수 있고, 다시
            닫기가 이름 있는 체결로 가른다(`_share_out_by_name`). 원장에서 다시 열린 몫(목표 청산
            되돌림)은 열린 몫으로 이미 세어진다.
        """
        pending = self._exit_state()[0]
        if not pending:
            return 0
        opened = {
            item.trade_id for item in self._session.ledger.records if item.outcome is Outcome.OPEN
        }
        parked = [before for trade_id, before in pending.items() if trade_id not in opened]
        if not parked:
            return 0
        if stops is None:
            if not isinstance(self._orders, StopAware):
                return 0
            try:
                stops = await self._orders.open_stops(self.instrument)
            except Exception:
                return None
        alive_ids = {str(row.get("id", "")) for row in stops} - {""}
        alive = [str(row.get("text", "")) for row in stops]
        left = self._exit_left_map()
        return sum(
            min(self._share_contracts(before), left.get(before.trade_id, 10**12))
            for before in parked
            if not self._share_stop_gone(before, alive_ids, alive)
        )

    def _exit_settled(self, trade_id: str) -> None:
        """이 몫의 청산이 끝났다(닫았거나 이미 나갔다) — 미룬 흔적을 지운다."""
        self._exit_state()[1].pop(trade_id, None)
        self._exit_due_map().pop(trade_id, None)
        self._exit_stale_set().discard(trade_id)
        self._exit_left_map().pop(trade_id, None)
        self._exit_short_map().pop(trade_id, None)

    def _queue_share_exit(self, before: TradeRecord, *, after: float, count: bool = True) -> None:
        """닫지 못한 몫 청산을 **다시 닫기 줄**에 올린다 — 감시 루프가 `after` 초 뒤 다시 닫는다.

        Args:
            before: 판정 전에 열려 있던 몫(다시 닫을 때 `_apply_exit_share` 에 그대로 넘긴다).
            after: 다시 닫아 볼 때까지의 초.
            count: 실패 횟수로 셀지. 늦은 조회 · 일부 체결처럼 "곧 풀리는" 미룸은 안 센다.

        Note:
            🔴 세션이 정한 청산은 **끝내 포기하지 않는다** (T852 B2 · 규칙 #8-1). 예전에는 포지션을
            못 읽거나 주문이 거절되면 줄에 안 올려, 신호 · 시간 · 마감 손절 청산이 한 번의 실패로
            영영 안 나갔다(원장 닫힘 · 거래소 보유). 감시 루프 재시도는 `SHARE_EXIT_WATCH_RETRIES`
            번까지고, 그 뒤로는 걸음 시작(`_retry_share_exits`)마다 한 번씩만 다시 닫아 본다 —
            그 사이 몫 손절은 되돌려 걸려 있고, 감사가 갈린 상태를 사람에게 알린다.
        """
        retry, tries_of = self._exit_state()
        retry[before.trade_id] = before
        tries = tries_of.get(before.trade_id, 0)
        if count:
            tries += 1
            tries_of[before.trade_id] = tries
        if tries <= SHARE_EXIT_WATCH_RETRIES:
            self._exit_due_map()[before.trade_id] = time.monotonic() + after
            return
        self._exit_due_map().pop(before.trade_id, None)
        self._log.error(
            "live_share_exit_abandoned",
            payload={
                "trade_id": before.trade_id,
                "tries": tries,
                "note": "몫 청산이 거듭 막혔다 — 이제 걸음마다 한 번씩만 다시 닫아 본다 · "
                "손절은 걸려 있다 · 사람이 본다",
            },
        )

    @staticmethod
    def _filled_of(done: Any, asked: int) -> int:
        """주문 응답이 말하는 **체결 계약 수** — `asked` 를 넘지 않는다 (T852 B1).

        Args:
            done: `submit_order` 응답.
            asked: 낸 계약 수.

        Returns:
            체결 수. 응답이 수량을 안 알려 주면(옛 어댑터 · 대역) `asked` — 예전처럼 다 나간
            것으로 본다. 하나도 못 채우고 끝난 상태(`EXPIRED` · `CANCELLED` · `FAILED`)면 0.
        """
        status = getattr(done, "status", None)
        if status in (OrderStatus.EXPIRED, OrderStatus.CANCELLED, OrderStatus.FAILED):
            return 0
        raw = getattr(done, "filled_quantity", None)
        if raw is None:
            return asked
        try:
            got = int(Decimal(str(raw)))
        except Exception:
            return asked
        return max(0, min(asked, got))

    def _note_read_lag(self, where: str, rereads: int, first: int, last: int, want: int) -> None:
        """주문 직후 포지션 조회가 **얼마나 늦었나**를 남긴다 — 받침 값의 근거를 재려고 (T852).

        Args:
            where: 어느 길인가(`share_exit` · `panic` · `add`).
            rereads: 다시 읽은 횟수.
            first: 처음 읽은 계약 수(늦은 값).
            last: 마지막으로 읽은 계약 수.
            want: 보여야 할 계약 수(원장 몫 합).

        Note:
            🔴 "주문 뒤 `SHARE_FRESH_S`(30 초)는 조회를 그대로 안 믿는다" · "0.7 초 간격 세 번 다시
            읽는다" 는 **측정값이 아니라 추론**이다(근거는 2026-11-17 SUI — 1 초 뒤 조회가 옛 값).
            이 줄이 쌓이면 실제 지연 분포로 값을 다시 정한다. 늦은 조회가 났을 때만 남는다.
        """
        self._log.warning(
            "live_position_read_lagged",
            payload={
                "where": where,
                "rereads": rereads,
                "waited_s": round(rereads * SHARE_HELD_REREAD_S, 2),
                "first": first,
                "last": last,
                "want": want,
                "caught_up": last >= want,
                "since_entry_s": self._since_entry_s(),
            },
        )

    def _since_entry_s(self) -> float | None:
        """마지막 진입 · 불타기 주문을 보낸 뒤 지난 초 — 기억이 없으면 None."""
        sent = cast("float | None", self.__dict__.get("_entry_sent_mono"))
        return None if sent is None else round(time.monotonic() - sent, 2)

    def _mark_entry_sent(self) -> None:
        """진입 · 불타기 주문을 보낸다 — `SHARE_FRESH_S` 동안 포지션 조회를 그대로 믿지 않는다."""
        self._entry_sent_mono = time.monotonic()

    def _entry_fresh(self) -> bool:
        """방금(`SHARE_FRESH_S` 안) 진입 · 불타기 주문을 보냈나 — 포지션 조회가 늦을 수 있는 때.

        Returns:
            보낸 시각 기억이 있고 그 시간이 안 지났으면 참. 기억이 없으면(재시작 직후 · 더블) 거짓.
        """
        sent = cast("float | None", self.__dict__.get("_entry_sent_mono"))
        return sent is not None and time.monotonic() - sent < SHARE_FRESH_S

    async def _share_out_by_name(self, held: TradeRecord) -> str | None:
        """이 몫이 거래소에서 **이미 다 나갔다는 이름 있는 증거** (2026-11-17 SUI 점검).

        Args:
            held: 닫으려는 · 던지려는 몫.

        Returns:
            증거 이름(`"목표 지정가 체결"` · `"몫 손절 발동"`). 증거가 없거나 못 읽으면 None —
            부르는 쪽은 예전 길 그대로 간다.

        Note:
            🔴 포지션 조회는 체결 직후 옛 값을 돌려줄 수 있다. 적게 보이면 덜 닫고(SUI), 많게
            보이면 이미 나간 내 몫만큼 **남의 몫**을 시장가로 판다. 많게 보이는 쪽은 수량으로는
            못 가르므로 이 몫 이름의 체결만 본다:

            - 이 몫 이름의 목표 지정가(`-tp-`) 체결 합이 **처음 든 크기 전부**(진입 + 불타기)
              이상이다. 반익 다리도 같은 이름을 쓰므로 "지금 든 크기" 로 재면 반익만 체결된 몫을
              다 나간 것으로 잘못 읽는다 — 그래서 전부와 맞댄다(모자라면 증거 아님).
            - 이 몫의 손절이 걸린 목록에서 사라졌고, 발동한 그 손절(`ao-{조건부 id}` · 주인이 이
              몫)의 체결이 있다.

            ⛔ 매매 id 만 든 다른 체결(반익 · 옛 청산)은 증거가 아니다. 증거를 잘못 읽으면 닫을
            것을 안 닫고 손절까지 거두므로, 애매하면 None 이다(규칙 #8-1 — 줄이는 행동을 막지
            않는다).
        """
        if not hasattr(self._orders, "recent_orders"):
            return None
        try:
            rows = await self._recent_rows(fresh=True)
        except Exception:
            return None
        filled = [row for row in rows if row.get("fill_price")]
        whole = held.contracts + held.add_contracts
        try:
            done = sum(
                abs(int(str(row.get("size") or 0))) - abs(int(str(row.get("left") or 0)))
                for row in filled
                if self._names_mine(str(row.get("text", "")), held, "tp")
                and closes_side(row, held.direction)
            )
        except Exception:
            done = 0
        if whole > 0 and done >= whole:
            return "목표 지정가 체결"
        # T852 — 우리 시장가 청산(`cl`)이 이미 다 체결됐다. 응답을 못 받고(시간 초과) 다시 닫는
        # 길에서 포지션 조회가 옛 값이면 한 번 더 팔아 남의 몫이 나간다(규칙 #6 — 재시도 전에
        # 체결 여부를 먼저 묻는다).
        try:
            sold = sum(
                abs(int(str(row.get("size") or 0))) - abs(int(str(row.get("left") or 0)))
                for row in filled
                if _kind_after_trade(str(row.get("text", "")), held.trade_id) in ("cl", "close")
                and closes_side(row, held.direction)
            )
        except Exception:
            sold = 0
        if whole > 0 and sold >= whole:
            return "우리 청산 체결"
        fired = [
            row
            for row in filled
            if str(row.get("text", "")).startswith("ao-") and closes_side(row, held.direction)
        ]
        if not fired:
            return None
        owners = await self._fired_stop_owners(fired)
        if not any(owners.get(str(row.get("text", ""))[3:]) == held.trade_id for row in fired):
            return None
        if not isinstance(self._orders, StopAware):
            return None
        try:
            stops = await self._orders.open_stops(self.instrument)
        except Exception:
            return None
        alive_ids = {str(row.get("id", "")) for row in stops} - {""}
        alive = [str(row.get("text", "")) for row in stops]
        if not self._share_stop_gone(held, alive_ids, alive):
            return None
        return "몫 손절 발동"

    def _foreign_stops(self) -> dict[str, list[str]]:
        """이어받을 때 봐 둔 **남의 이름의 손절** id — 몫(매매 id)별 (2026-10-01)."""
        return cast("dict[str, list[str]]", self.__dict__.setdefault("_adopt_foreign", {}))

    async def _retry_adopt(self) -> None:
        """고아 포지션을 걸음마다 다시 이어받아 본다 — 손절이 생기면 경고가 스스로 풀린다.

        Note:
            `adopt()` 는 판이 뜰 때 한 번만 돌았다. 그래서 "조건부 손절 없음" 으로 거부된 뒤
            사람이 손절을 걸어도 **누군가 콘솔 단추를 누르기 전까지** 경고가 서 있었고 포지션은
            관리 밖이었다(SAND · 2026-10-01). 거부됐거나 감사가 두 번 연속 "거래소엔 있는데
            원장엔 없다" 를 본 종목은 `ADOPT_RETRY_S` 마다 다시 이어받아 본다.

            ⛔ **보호가 생겨야만 이어받는다** — `adopt()` 의 안전 규약(손절 없으면 거부 · 남의 판
            포지션은 안 줍는다)은 그대로다. 여기는 *다시 묻는 것*만 더한다.

            이어받으면 `_guard_stop` 이 우리 키로 손절을 걸고, 남의 이름 손절은 그 뒤 거둔다
            (`_withdraw_foreign_stops`) — 손절은 끝내 정확히 하나다.
        """
        state = self.__dict__
        streak = int(state.get("_mismatch_streak", 0))
        if self._adopt_refused is None and streak < 2:
            return
        if any(item.outcome is Outcome.OPEN for item in self._session.ledger.records):
            return
        if self._shadow_skip("retry_adopt"):
            return  # T1180 — 종이로 닫은 심은 매매를 상태 파일에서 다시 줍지 않는다
        if getattr(self._session, "waiting_trade", None) is not None:
            return  # 우리 지정가가 봉 사이에 채워진 것 — 고아가 아니라 반영 대기다
        if getattr(self, "_maker_exit", None) or self._exit_state()[0]:
            # T599 — **나가는 중**이다(메이커 청산 대기 · 막힌 몫 청산 재시도). 원장은 닫았고
            #    거래소는 아직 들고 있어 감사가 갈림으로 세지만, 이어받으면 마무리 경로와 다툰다.
            #    점검 루프에서도 부르게 된 뒤(30 초) 이 창이 걸음 간격보다 훨씬 자주 열린다.
            return
        now = time.monotonic()
        last = state.get("_adopt_retry_at")
        # 첫 번은 바로 묻는다 — 기본값 0 이면 부팅 1시간 안(monotonic < 간격)엔 첫 번도 건너뛰었다.
        if last is not None and now - float(last) < ADOPT_RETRY_S:
            return
        state["_adopt_retry_at"] = now
        if await self.adopt():
            self._adopt_refused = None
            state["_mismatch_streak"] = 0
            self._log.info(
                "live_adopt_recovered",
                payload={"note": "고아였던 포지션을 다시 이어받았다 — 경고를 스스로 걷는다"},
            )
            # 🔴 T1225 — 이어받은 그 자리에서 손절을 건다(원장 보유 ⇒ 손절이 덮는다).
            await self._guard_adopted()

    async def _guard_adopted(self) -> None:
        """이어받은 **그 자리에서** 손절을 건다 — 원장이 보유를 말하면 손절이 덮는다 (T1225).

        Note:
            🔴 판이 뜰 때의 이어받기는 바로 뒤에 `_guard_stop` 이 돌지만(`run`), 점검 루프 ·
            콘솔 · 원장 재정렬의 이어받기는 다음 손절 확인을 **다음 걸음**(1H · 4H 판은 최대
            4 시간)까지 기다렸다. 점검 루프의 손절 다시 걸기는 감사의 `stop_missing` 이나 닫힌
            진입 문에서만 도는데, 갓 이어받은 기록은 손절을 걸 기회를 한 번도 안 가져
            (`_armed_for` · `_share_misses`) 그 발견이 뜨지 않는다. 이어받기가 손절을 원장의
            마지막 계획에서 되찾은 경우(`_stop_from_ledger` — 거래소에 손절이 없다)가 바로 그
            무방비 창이다.

            `escalate=False` — 시장가 던지기까지 세는 것은 걸음이다(`_guard_stop` Note).
            ⛔ 던지지 않는다 — 실패는 오류로 남기고 다음 점검 · 걸음이 다시 건다(규칙 #8).
        """
        try:
            await self._guard_stop(escalate=False)
        except Exception as exc:
            self._log.error(
                "live_adopt_guard_failed",
                payload={
                    "error": f"{type(exc).__name__}: {exc}"[:200],
                    "note": "이어받은 포지션에 손절을 바로 못 걸었다 — "
                    "다음 점검 · 걸음이 다시 건다",
                },
            )

    async def _withdraw_foreign_stops(self, held: TradeRecord) -> None:
        """이어받을 때 봐 둔 남의 이름의 손절을 **우리 몫 손절이 걸린 뒤** 거둔다 (2026-10-01).

        Args:
            held: 방금 손절을 건 몫.

        Note:
            우리 손절 id 를 모르면(걸기 실패 · 되찾기 실패) 거두지 않는다 — 그때는 남의 손절이
            유일한 보호다. 못 거둔 것은 남겨 다음 걸음이 다시 본다.
        """
        pending = self._foreign_stops()
        ids = pending.get(held.trade_id)
        if not ids:
            return
        if not self._share_stop_ids.get(held.trade_id):
            return
        cancel = getattr(self._orders, "cancel_stop", None)
        if cancel is None:
            return
        # 🔴 2026-11-07 — 거래소가 이름을 출처 표시(`api`)로 돌려주면 우리 손절도 이어받을 때
        #    "남의 것" 으로 적힌다. 걸고 난 지금 다시 보고 이미 없는 것 · 우리 것이 된 것은
        #    안 거둔다(안 그러면 방금 찾은 우리 손절을 거둬 무방비가 된다).
        want = self._share_stop_key(held)
        if isinstance(self._orders, StopAware):
            try:
                rows = await self._orders.open_stops(self.instrument)
            except Exception:
                return  # 못 읽으면 다음 걸음이 다시 본다
            alive = {str(row.get("id", "")): str(row.get("text", "")) for row in rows}
            ids = [one for one in ids if one in alive and not same_share(alive[one], want)]
            if not ids:
                pending.pop(held.trade_id, None)
                return
        left: list[str] = []
        for stop_id in ids:
            try:
                await cancel(stop_id)
            except Exception as exc:
                left.append(stop_id)
                self._log.warning(
                    "live_adopt_foreign_stop_kept",
                    payload={"trade_id": held.trade_id, "stop": stop_id, "error": str(exc)[:120]},
                )
        if left:
            pending[held.trade_id] = left
        else:
            pending.pop(held.trade_id, None)
        self._log.info(
            "live_adopt_foreign_stop_withdrawn",
            payload={
                "trade_id": held.trade_id,
                "withdrawn": [one for one in ids if one not in left],
                "ours": self._share_stop_ids.get(held.trade_id, ""),
                "note": "우리 몫 손절이 섰다 — 남의 이름 손절을 거둬 손절을 하나로 둔다",
            },
        )

    async def _guard_stop(self, *, escalate: bool = True) -> None:
        """포지션이 있으면 브로커측 손절이 걸려 있는지 확인하고, 없으면 건다.

        Args:
            escalate: 못 걸었을 때 **연속 실패로 세어 시장가 청산까지 갈 것인가**.
                걸음에서 부를 때만 참이다 (아래 Note).

        Note:
            🔴 **이것이 서버 다운 중 손절의 유일한 방어선이다** (spec §7 · §12.6).
            우리가 감시하는 손절은 프로세스가 살아 있어야 돈다 — 정전·재부팅·인터넷
            끊김에 포지션이 무방비로 남는다.

            🔴 **만료 때문에 매 걸음 확인한다.** Gate 조건부 주문은 기본 24시간에
            사라지고, 사라지는 것이 **조용하다** — 포지션은 있는데 손절이 없는 상태가
            되고 아무 신호도 안 난다. 그래서 "걸었다" 를 기억하지 않고 **거래소에 묻는다**
            (우리 기억은 만료를 모른다).

            🔴 **"매 걸음" 이 4시간이었다** (2026-08-31 실측). 이 함수는 `_walk_once`
            안에서 `session.step()` 의 조기 반환 **뒤에** 있고, 라이브 급전의
            `advance()` 는 `STEP_FRAME`(5m) 을 무시하고 **진입축** 기준으로 답한다
            (`live_feed.advance` 의 Note). 진입축이 4h 인 판에서는 이 함수가
            **4시간에 한 번** 돈다:

            ```
            08-31 00:00:00  조건부 등록          trigger 76504.4 · close_long
            08-31 13:47:53  Gate 가 죽였다        "price deviated too much from mark"
            08-31 13:48:22  감사 stop_missing     ← 29초 만에 알았다
            08-31 16:00:00  다음 4h 걸음          ← 여기까지 2시간 12분 무방비
            ```

            같은 날 ETH 도 05:31 에 취소되어 08:00 걸음까지 **2시간 29분** 무방비였다.
            저절로 나으니 화면에서는 배너가 깜빡이는 것으로 보인다.

            ⇒ 점검 루프(`_keep_probing` · 30초)도 이 함수를 부른다. **탐지 주기와
              복구 주기를 같게** 만드는 것이 요점이다 — 30초 만에 알고 4시간을
              기다리는 것은 아는 것이 아니다.

            ⚠️ **점검 루프에서는 `escalate=False`** 다. 연속 실패 문턱
            (`STOP_GUARD_LIMIT`)은 *걸음* 을 세도록 골라진 값이라, 30초 루프에 그대로
            두면 일시적인 레이트리밋 세 번에 **90초 만에 시장가로 던진다**. 문턱을
            시간 기준으로 바꾸는 것은 별개 축이다 (절대 규칙 #12: 한 번에 한 축).

            ⚠️ 손절 가격은 원장이 정한다 (절대 규칙 #4). 러너는 옮기기만 한다 —
            본절 상향도 원장이 `planned_stop` 을 올리면 여기서 새 값으로 다시 건다.

            ⛔ 실패를 삼키지 않는다. 손절을 못 걸었다는 것은 **포지션이 무방비**라는
            뜻이므로 사람이 봐야 한다 (절대 규칙 #8).
        """
        # ⛔ **겹쳐 돌면 조건부가 두 개 남는다** — `_arming` docstring 참고.
        #    ⚠️ `locked()` 와 `acquire()` 사이에 await 가 없어야 이 검사가 성립한다.
        if self._arming.locked():
            return
        async with self._arming:
            await self._guard_stop_once(escalate=escalate)

    async def _guard_stop_once(self, *, escalate: bool, share: TradeRecord | None = None) -> None:
        """`_guard_stop` 의 본체 — **`_guard_stop` 만 부른다** (겹침 방어가 거기 있다).

        Args:
            escalate: 실패를 걸음 수로 셀지(점검 루프는 안 센다).
            share: 몫 모드(T320 P3)에서 이번에 지킬 몫. None 이면 — 몫 모드는 열린 몫마다 이 함수를
                다시 부르고, 아니면 예전처럼 첫 보유 기록을 지킨다.
        """
        if self.observe_only:
            # ⛔ 관찰 전용이다 — 걸 포지션이 없으므로 손절도 없다.
            return
        if share is None and self._shared:
            # ⭐ T320 — 몫마다 자기 크기 · 자기 키의 조건부 손절(다른 몫 손절은 안 건드린다).
            # 🔴 연속 실패와 "지켜진다" 는 몫마다 따로 본다 — 마지막 몫의 성공이 앞 몫의
            #    실패를 덮으면 무방비 몫이 있는데 새 진입이 열리고, 그 몫은 영영 던질 문턱에
            #    못 간다.
            shares = [r for r in self._session.ledger.records if r.outcome is Outcome.OPEN]
            if not shares:
                await self._reopen_gate_when_flat()
                return
            guarded = True
            for item in shares:
                self.stop_misses = self._share_misses.get(item.trade_id, 0)
                self._session.guarded = True
                try:
                    await self._guard_stop_once(escalate=escalate, share=item)
                except Exception as exc:
                    # T852 B9 — 한 몫에서 터져도 뒤 몫의 손절 확인은 돈다. 이 몫은 못 지킨
                    # 것으로 본다(새 진입을 막고 다음 점검이 다시 건다).
                    self._session.guarded = False
                    self._log.error(
                        "live_runner_stop_guard_raised",
                        payload={"trade_id": item.trade_id, "error": str(exc)[:200]},
                    )
                self._share_misses[item.trade_id] = self.stop_misses
                guarded = guarded and self._session.guarded
            live = {r.trade_id for r in shares}
            self._share_misses = {k: v for k, v in self._share_misses.items() if k in live}
            self.stop_misses = max(self._share_misses.values(), default=0)
            # 🔴 D2 — 어느 몫 것인지 모르는 계약이 있으면(`_share_mismatch`) 그 계약을 지키는 손절도
            #    없다. 새 진입을 막는다(사람이 정리하면 대조가 풀고, 다음 점검이 다시 연다).
            self._session.guarded = guarded and not self._share_mismatch
            return
        held = share or next(
            (item for item in self._session.ledger.records if item.outcome is Outcome.OPEN),
            None,
        )
        if held is None:
            await self._reopen_gate_when_flat()
            return
        if not hasattr(self._orders, "stops_for"):
            # 조건부를 못 거는 어댑터다 — 능력표에 없으면 여기 오지 않는다.
            return
        # ⭐ T233 ② — 어디에 걸지는 매매법의 `stop_mode` 가 정한다: touch 면 손절선,
        #    close 면 보호 손절 (`_guard_price`).
        guard = self._guard_price(held)
        failed = await self._arm_stop(held)
        # ⭐ **걸 기회를 가졌다** — 성공이든 실패든. 이 뒤의 "조건부 0건" 은 진짜 무방비다
        #    (사용자 신고 2026-08-20: 손절이 나가기 **전에** 경보가 먼저 울렸다).
        self._armed_for = held.trade_id
        if failed is None and self._shared:
            await self._withdraw_foreign_stops(held)
        if isinstance(failed, StopBlownError):
            # 🔴 **이건 "못 걸었다" 가 아니라 "이미 지났다" 다** (2026-08-20 실측).
            #
            #    Gate 의 `TRIGGER_PRICE_{LESS,GREATE}_LAST` 는 발동가가 현재가의 반대쪽
            #    이라는 뜻이고, 그 말은 **손절선을 이미 통과했다**는 것이다. 1틱 완화로도
            #    안 되면 남은 해석은 하나뿐이다.
            #
            #    ⛔ 그런데 지금까지는 실패로 세고 **3회를 기다렸다.** 밤사이 실측:
            #
            #      stop_guard_failed 33회 (전부 GREATE_LAST) → misses 1·2·3 → panic 10회
            #
            #    기다리는 동안 포지션은 **조건부 없이** 남는다. 백엔드가 그 사이에 죽으면
            #    (실제로 06:47 에 죽었다) 아무도 안 지킨다.
            #
            # ⇒ 기다리지 않는다. 손절이 발동한 것이므로 **그 자리에서 던진다.**
            self.stop_misses = 0
            self._fired("stop_hit", f"손절선({guard})을 이미 지났다 — 즉시 청산")
            self._log.error(
                "live_stop_already_through",
                payload={
                    "trade_id": held.trade_id,
                    "stop": str(guard),
                    "planned_stop": str(held.planned_stop),
                    "error": str(failed)[:180],
                    "note": "발동가가 현재가 반대쪽이다 = 손절이 이미 발동했다 — 시장가로 던진다",
                },
            )
            await self._note_order(held.trade_id, role="손절", status="through", price=guard)
            await self._panic_close(held, "손절선을 이미 지났다 — 조건부를 걸 수 없다")
            return
        if failed is not None:
            exc = failed
            self._log.error(
                "live_runner_stop_guard_failed",
                payload={
                    "trade_id": held.trade_id,
                    "stop": str(guard),
                    "planned_stop": str(held.planned_stop),
                    "error": f"{type(exc).__name__}: {exc}",
                    "misses": self.stop_misses + (1 if escalate else 0),
                    "limit": STOP_GUARD_LIMIT,
                    "escalate": escalate,
                    "note": "포지션이 무방비다 — 브로커측 손절이 없다",
                },
            )
            # ⚠️ **점검 루프(30초)에서는 안 센다.** 문턱이 *걸음* 을 세도록 골라진
            #    값이라 여기서 같이 세면 레이트리밋 세 번에 90초 만에 시장가 청산이
            #    난다 (`_guard_stop` docstring). 다음 걸음이 여전히 못 걸면 그때 센다.
            if escalate:
                self.stop_misses += 1
            # 🔴 **못 지키는 동안은 새로 사지 않는다** (2026-08-20 · A3). 무방비인데 또
            #    사면 무방비가 하나 더 는다 — 밤사이 XRP 17건이 그 고리였다.
            self._session.guarded = False
            self.last_error = f"손절 실패 {self.stop_misses}/{STOP_GUARD_LIMIT}: {exc}"[:200]
            # 🔴 **무방비를 기록에 남긴다.** 화면 문구는 다음 재시작에 사라지지만
            #    이 행은 남는다 — "그때 손절이 없었다" 를 나중에 증명할 유일한 근거다.
            await self._note_order(
                held.trade_id,
                role="손절",
                status="failed",
                price=guard,
                error=str(exc)[:180],
            )
            if escalate and self.stop_misses >= STOP_GUARD_LIMIT:
                if await self._old_stop_alive(held):
                    # 🔴 T852 — **옛 손절이 걸려 있으면 던지지 않는다.** 여기까지 온 실패가
                    #    "손절이 없다" 가 아니라 "새 값으로 못 옮겼다" 일 수 있다(거래소는 새 손절을
                    #    먼저 걸고 옛것을 거두므로, 거절되면 옛 손절이 남는다). 그때 시장가로
                    #    던지는 것은 되돌릴 수 없는 청산을 "무방비" 라는 틀린 전제로 내는 일이다.
                    #    새 손절가는 봉 사이 감시(`_exit_stop_missed`)가 5 초마다 원장 값으로 본다.
                    #    옮기기는 다음 걸음 · 점검이 계속 다시 한다.
                    self._log.error(
                        "live_stop_move_stuck",
                        payload={
                            "trade_id": held.trade_id,
                            "stop": str(guard),
                            "misses": self.stop_misses,
                            "note": "손절을 새 값으로 못 옮겼지만 옛 손절이 걸려 있다 — "
                            "던지지 않는다(감시가 새 손절가를 본다)",
                        },
                    )
                    return
                # 🔴 **던진다.** 손절 없는 레버리지 포지션은 손실에 바닥이 없다 —
                #    연속 실패가 여기까지 왔으면 다음 걸음을 기다릴 이유가 없다.
                #
                # ⛔ **점검 루프는 여기 못 온다** (`escalate=False`). 시장가 청산은
                #    되돌릴 수 없고, 30초 루프가 그 방아쇠를 쥐면 `_panic_close` 가
                #    실패했을 때 **30초마다 다시 던진다**. 새 경로는 *거는 일*만 한다.
                self._fired("panic_close", f"손절 {self.stop_misses}회 연속 실패")
                await self._panic_close(held, f"손절을 {self.stop_misses}번 연속 못 걸었다")
        else:
            # ⭐ 한 번이라도 성공하면 **연속**이 끊긴다.
            if self.stop_misses:
                self._log.info(
                    "live_runner_stop_recovered",
                    payload={"trade_id": held.trade_id, "after_misses": self.stop_misses},
                )
            self.stop_misses = 0
            # ⭐ 다시 지켜지고 있다 — 새 진입을 받는다 (A3 의 반대 방향).
            self._session.guarded = True
            # ⚠️ 매 걸음 갈아 끼운다 — 역할당 행이 하나라 **지금 걸린 값**이 남는다.
            # 🔴 **조건부 주문 id 를 같이 적는다** (사용자 신고 2026-08-20). 발동하면
            #    Gate 가 `ao-{id}` 로 주문을 만드는데 그 이름에 우리 매매 id 가 없다 —
            #    이 값이 **손절 체결을 매매에 잇는 유일한 열쇠**다.
            await self._note_order(
                held.trade_id,
                role="손절",
                status="placed",
                price=guard,
                order_id=self._stop_id,
            )

    async def _old_stop_alive(self, held: TradeRecord) -> bool:
        """이 매매(몫)를 지키는 조건부 손절이 **지금 거래소에 걸려 있나** (T852).

        Args:
            held: 보유 기록.

        Returns:
            걸려 있음을 **읽어서 확인했으면** 참. 못 읽거나 없으면 거짓 — 부르는 쪽은 예전처럼
            무방비로 다룬다(규칙 #8-1 — 줄이는 행동을 막지 않는다).

        Note:
            손절 걸기가 연속으로 실패했을 때만 부른다(평소 길에는 조회를 더하지 않는다).
        """
        if not isinstance(self._orders, StopAware):
            return False
        try:
            rows = await self._orders.open_stops(self.instrument)
        except Exception:
            return False
        if not self._shared:
            return any(row.get("trigger_price") or row.get("id") for row in rows)
        want = self._share_stop_key(held)
        tracked = self._share_stop_ids.get(held.trade_id, "")
        return any(
            (tracked and str(row.get("id", "")) == tracked)
            or same_share(str(row.get("text", "")), want)
            for row in rows
        )

    async def _reopen_gate_when_flat(self) -> None:
        """보유 기록이 없을 때 — 닫혀 있던 진입 문을 **거래소도 비었으면** 다시 연다 (T852 A2 · C1).

        Note:
            🔴 `session.guarded` 를 참으로 되돌리는 곳은 "열린 기록에 손절을 거는 데 성공" 뿐이었다.
            그래서 손절 걸기가 한 번 실패한 뒤 그 포지션이 사라지면(거래소 손절 발동 · 급히
            던짐 · 세션 청산) 되돌릴 기회가 없어, **재시작 전까지 그 종목은 새 진입이 없었다** —
            경보도 깔때기 흔적도 없이. 몫 대조가 못 가른 사정(`_share_mismatch`)도 열린 몫이 다
            닫히면 지울 길이 없었다.

            거래소 포지션이 0 인 것을 **읽어서 확인한 때만** 연다. 못 읽었거나 계약이 남아
            있으면(주인 없는 계약) 그대로 둔다 — 그쪽은 이어받기 · 계좌 대조가 다룬다. 문이
            이미 열려 있으면 거래소를 묻지 않는다(호출량).
        """
        if (
            self._session.guarded
            and not self._share_mismatch
            and not self.stop_misses
            and not self._share_misses
        ):
            return
        if isinstance(self._orders, PositionAware):
            try:
                size = held_size(await self._orders.position_snapshot(self.instrument))
            except Exception:
                return
            if size != 0:
                return
        self._log.warning(
            "live_guard_reopened",
            payload={
                "was_guarded": self._session.guarded,
                "share_mismatch": self._share_mismatch[:120],
                "stop_misses": self.stop_misses,
                "note": "보유가 없고 거래소도 비었다 — 닫혀 있던 진입 문을 다시 연다",
            },
        )
        self._session.guarded = True
        self.stop_misses = 0
        self._share_misses = {}
        self._share_mismatch = ""
        self._share_size_streak = 0
        self._share_size_first = None

    def _first_held(self) -> TradeRecord | None:
        """보유 기록 하나 — 몫 모드면 가장 먼저 든 몫 (T320).

        Returns:
            보유 기록. 없으면 None.

        Note:
            교정 기록 · 로그 · 미리보기처럼 **대표 하나면 되는** 곳만 쓴다. `session.position` 은
            몫이 여럿이면 멈춘다(어느 것인지 모른다) — 몫마다 다뤄야 하는 곳은 몫을 돈다.
        """
        if self._shared:
            return next(iter(self._session.positions), None)
        return self._session.position

    @property
    def _shared(self) -> bool:
        """**몫 모드**인가 — 몫 나눠 쓰기(`share_same_side`)를 선언한 다리가 실렸다 (T320 P3).

        Note:
            몫 모드가 아니면(지금 도는 모든 판) 손절 · 청산 코드 경로가 한 글자도 안 바뀐다.
        """
        books = getattr(self._session, "playbooks", ()) or ()
        return any(getattr(book, "share_same_side", False) for book in books)

    @staticmethod
    def _share_contracts(held: TradeRecord) -> int:
        """이 몫이 **지금 든** 계약 수 = 진입 계약 - 반익으로 판 절반 + 불타기 (T320 P3).

        Args:
            held: 몫 기록.

        Returns:
            계약 수. 반익은 1차 익절(`floor(계약 x 0.5)`)이든 신호 반익(`계약 // 2`)이든 같은 수다.
            잠그기(T1060)는 줄마다 거래소에서 **실제로 판** 계약(아직이면 0)을 뺀다 — 판정과 주문
            사이에도 몫 크기가 거래소와 같게.
        """
        return max(0, held.contracts - _half_closed(held)) + held.add_contracts

    def _panic_unknown_open(self) -> frozenset[str]:
        """못 던진 몫 중 원장에서 **아직 열려 있는** 것 — 감사 `panic_share_unknown` 의 재료 (T826).

        Returns:
            몫 id 들. 사람이 닫아 원장이 닫히면 빠진다 — 지난 일이 경보를 끌지 않게.
        """
        if not self._panic_unknown:
            return frozenset()
        return self._panic_unknown & {
            item.trade_id for item in self._session.ledger.records if item.outcome is Outcome.OPEN
        }

    def _share_stop_key(self, held: TradeRecord) -> str:
        """몫 손절의 멱등키 — 몫을 찾는 열쇠 (T320 P3)."""
        return order_key(held.trade_id, OrderKind.STOP_LOSS.value, 0, self._run_key)

    async def _withdraw_share_orders(self, held: TradeRecord) -> bool:
        """이 몫의 걸린 주문(익절 · 손절)만 거둔다 — 다른 몫 것은 안 건드린다 (T320 P3).

        Args:
            held: 몫 기록.

        Returns:
            이 몫의 조건부 손절이 거래소에 **더 없음을 확인했나**. 조건부 목록을 못 읽으면 거짓.

        Note:
            🔴 손절은 기억한 id 와 **text(몫 키)** 둘 다로 찾는다 — 재시작하면 id 기억이 비고, 남은
            몫 손절은 나중에 발동해 **다른 몫의 계약을 닫는다**.

            ⛔ 실패해도 던지지 않는다 — 나가는 길을 막지 않는다(규칙 #8-1). 확인 결과만 돌려준다.
        """
        # 🔴 T831 — 지정가도 **매매 id 앞자리**로 찾는다(판 표식 무관). 예전에는 지금 판 표식
        #    앞머리가 같아야 해서, 펀드 전환 · 되살리기로 표식이 바뀐 몫의 익절 지정가가 고아로
        #    남아 나중에 다른 몫의 계약을 닫았다(손절은 T328 꼬리 비교로 이미 찾았다).
        tp_stuck: list[str] = []
        if isinstance(self._orders, OrdersAware):
            rows: Sequence[Mapping[str, Any]] = []
            try:
                rows = await self._orders.open_orders(self.instrument)
            except Exception as exc:
                # 🔴 T852 B5 — 걸린 주문 목록을 못 읽었다 = 이 몫의 익절 지정가를 **거뒀는지
                #    모른다**. 예전에는 조용히 삼켜, 닫힌 몫의 줄이기 전용 익절이 걸린 채 남았고
                #    나중에 목표가에서 남의 몫 계약을 팔 수 있었다. 나가는 길은 막지 않고(#8-1),
                #    점검 루프가 다시 거두게 줄에 올린다.
                self._log.warning(
                    "live_share_withdraw_unlisted",
                    payload={"trade_id": held.trade_id, "error": str(exc)[:140]},
                )
                self._queue_withdraw_retry(held)
            with contextlib.suppress(Exception):
                for row in rows:
                    text = str(row.get("text", ""))
                    if not self._is_trade_order(text, held):
                        continue
                    is_tp = self._names_mine(text, held, "tp")
                    try:
                        done = await self._orders.cancel_order(str(row["id"]))
                    except Exception:
                        if is_tp:
                            tp_stuck.append(str(row.get("id", "")))
                        continue
                    if is_tp:
                        # 🔴 T831 — 취소 응답에 **취소 전 체결 수량**이 실린다. 버리면 일부 체결된
                        #    익절만큼 남의 몫을 더 판다(Fable 점검 5번).
                        self._note_tp_done(held, getattr(done, "filled_quantity", None))
        tp_state = await self._tp_after_failed_cancel(held, tp_stuck) if tp_stuck else ""
        # 🔴 T328 — 판 표식이 달라진 옛 손절(펀드 전환 · 되살리기)도 **꼬리(매매 8자 · sl · 몫)** 로
        #    찾아 거둔다. text 를 통째로 비교하면 옛 표식 손절이 고아로 남아 다음 포지션을 옛 값에서
        #    닫는다.
        want = self._share_stop_key(held)
        ids = {self._share_stop_ids.pop(held.trade_id, "")} - {""}
        stops = self._orders if isinstance(self._orders, StopAware) else None
        if stops is not None:
            with contextlib.suppress(Exception):
                ids |= {
                    str(row.get("id", ""))
                    for row in await stops.open_stops(self.instrument)
                    if same_share(str(row.get("text", "")), want)
                }
        cancel = getattr(self._orders, "cancel_stop", None)
        if cancel is not None:
            for stop_id in ids:
                with contextlib.suppress(Exception):
                    await cancel(stop_id)
        if tp_state == "open":
            # 익절 지정가가 아직 걸려 있는데 못 거뒀다 — "못 거뒀다" 로 돌려준다. 부르는 쪽
            # (`_apply_exit_share`)은 시장가를 미루고 손절을 되돌려 건 뒤 다음 걸음에 다시 한다.
            return False
        if stops is None:
            return True
        # 🔴 2026-09-30 SAND 사고 — 거둔 **직후** 되읽은 목록에 그 손절이 아직 보여 "못 거뒀다" 로
        #    판정했고, 그래서 청산을 미뤘는데 손절은 실제로 사라져 **무방비 고아**가 됐다(원장은
        #    닫힘 · 거래소 5,104계약 · 조건부 0). 거둔 직후의 목록은 전파 지연일 수 있다 — 잠깐
        #    기다려 세 번까지 다시 읽는다. 그래도 남으면 "못 거뒀다" 다(호출자가 손절을 되돌려 걸고
        #    다음 걸음에 다시 닫는다 — 남은 몫 손절이 다른 몫을 닫는 위험은 끝까지 안 진다).
        for attempt in range(3):
            try:
                left = await stops.open_stops(self.instrument)
            except Exception:
                return False
            if not any(same_share(str(row.get("text", "")), want) for row in left):
                return True
            if attempt < 2:
                await asyncio.sleep(SHARE_WITHDRAW_RECHECK_S)
        return False

    @staticmethod
    def _is_trade_order(text: str, held: TradeRecord) -> bool:
        """거래소 주문 이름이 이 매매의 것인가 — 판 표식과 무관하게 매매 id 앞자리로 (T831)."""
        return _kind_after_trade(text, held.trade_id) is not None

    async def _tp_after_failed_cancel(self, held: TradeRecord, ids: Sequence[str]) -> str:
        """취소가 실패한 익절 지정가가 **지금 어떤 상태인가** — 거래소에 다시 묻는다 (T831).

        Args:
            held: 몫 기록.
            ids: 취소가 실패한 익절 지정가 id 들.

        Returns:
            `filled`(끝난 주문 목록에 체결 완료) · `gone`(끝난 목록에 취소로 있음 — 일부 체결분은
            `_note_tp_done` 에 적는다) · `open`(아직 걸려 있음 · 어디에도 없음 · 못 읽음).

        Note:
            🔴 취소 실패만으로 "체결됐다" 고 단정하지 않는다 — 통신 오류일 수 있고, 그때 시장가를
            안 내면 손절도 거둔 몫이 무방비로 남는다. 체결 완료를 **본** 때만 `filled` 다.
            🔴 어디에도 없으면 `open` 이다 — 방금 체결돼 끝난 목록에 아직 안 실린 것일 수 있다
            (Fable 점검 5번). 부르는 쪽은 시장가를 한 걸음 미루고 손절을 되돌려 건다(안전한 쪽).
            ⛔ 대조의 기억(`_recent_rows`)을 쓰지 않고 늘 새로 읽는다 — 낡은 목록은 체결을 못 본다.
        """
        want = set(ids) - {""}
        try:
            recent = await self._recent_rows(fresh=True)
        except Exception:
            return "open"
        mine = [row for row in recent if str(row.get("id", "")) in want]
        for row in mine:
            with contextlib.suppress(Exception):
                size = abs(Decimal(str(row.get("size") or 0)))
                left = abs(Decimal(str(row.get("left") or 0)))
                self._note_tp_done(held, size - left)
        if any(str(row.get("finish_as", "")) == "filled" for row in mine):
            self._log.warning(
                "live_share_tp_filled_on_cancel",
                payload={
                    "trade_id": held.trade_id,
                    "note": "익절 지정가를 거두려는데 이미 체결돼 있었다 — 그만큼 시장가로 안 판다",
                },
            )
            return "filled"
        if mine:
            return "gone"  # 끝난 목록에 취소로 있다 — 일부 체결분은 위에서 적었다
        self._log.warning(
            "live_share_tp_cancel_stuck",
            payload={
                "trade_id": held.trade_id,
                "note": "익절 지정가를 못 거뒀고 끝난 목록에도 없다 — 시장가를 한 걸음 미룬다",
            },
        )
        return "open"

    def _tp_done_map(self) -> dict[str, int]:
        """몫 → 거둘 때 확인한 **익절 지정가 체결 계약 수** (T831) — 대역에도 있게."""
        return cast("dict[str, int]", self.__dict__.setdefault("_share_tp_done", {}))

    def _note_tp_done(self, held: TradeRecord, qty: object) -> None:
        """익절 지정가 체결 수량을 적는다 — 0 · 못 읽음이면 아무것도 안 한다."""
        try:
            got = abs(int(Decimal(str(qty))))
        except Exception:
            return
        if got > 0:
            done = self._tp_done_map()
            done[held.trade_id] = done.get(held.trade_id, 0) + got

    def _withdraw_retry_map(self) -> dict[str, tuple[TradeRecord, int]]:
        """닫힌 몫인데 주문을 다 못 거둔 것 → (기록, 시도 수) (T831 · Fable 점검 3번)."""
        return cast(
            "dict[str, tuple[TradeRecord, int]]", self.__dict__.setdefault("_withdraw_retry", {})
        )

    def _queue_withdraw_retry(self, held: TradeRecord) -> None:
        """닫힌 몫의 남은 손절 · 익절을 다음 점검에 다시 거두게 줄 세운다."""
        queue = self._withdraw_retry_map()
        _record, tries = queue.get(held.trade_id, (held, 0))
        queue[held.trade_id] = (held, tries)
        self._log.error(
            "live_share_withdraw_pending",
            payload={
                "trade_id": held.trade_id,
                "note": "닫힌 몫의 주문을 다 못 거뒀다 — 다음 점검에 다시 거둔다",
            },
        )

    async def _retry_withdrawals(self) -> None:
        """줄 선 몫 주문 거두기를 다시 해 본다 — 점검 루프마다 (T831).

        Note:
            `WITHDRAW_RETRIES` 번 넘게 못 거두면 줄에서 빼고 에러로 남긴다 — 사람이 거래소에서 본다.
        """
        queue = self._withdraw_retry_map()
        for trade_id, (record, tries) in list(queue.items()):
            if self._ledger_record(record).outcome is Outcome.OPEN:
                # T852 — 아직(또는 다시) 열린 몫이다(급히 던지기 전 · 보유로 되돌림). 지금 거두면
                # 그 몫의 손절 · 익절이 사라진다 — 닫힌 뒤에 거둔다.
                continue
            ok = False
            with contextlib.suppress(Exception):
                ok = await self._withdraw_share_orders(record)
            self._tp_done_map().pop(trade_id, None)
            if ok:
                queue.pop(trade_id, None)
                self._log.info("live_share_withdraw_recovered", payload={"trade_id": trade_id})
                continue
            if tries + 1 >= WITHDRAW_RETRIES:
                queue.pop(trade_id, None)
                self.last_error = f"🔴 닫힌 몫 {trade_id} 주문을 못 거뒀다 — 거래소에서 확인"[:200]
                self._log.error(
                    "live_share_withdraw_abandoned",
                    payload={"trade_id": trade_id, "tries": tries + 1},
                )
            else:
                queue[trade_id] = (record, tries + 1)

    async def _recent_rows(self, *, fresh: bool = False) -> list[dict[str, str]]:
        """끝난 주문 목록 — 몫 대조 한 번 안에서는 한 번만 읽는다 (T831 · 호출량).

        Args:
            fresh: 참이면 기억을 쓰지 않고 새로 읽는다(체결 여부를 가르는 판단).

        Raises:
            Exception: 어댑터가 목록을 못 읽었을 때 — 부르는 쪽이 지금처럼 다룬다.
        """
        scope = _RECONCILE_MEMO.get()
        entry = None if scope is None else scope.get(id(self))
        if not fresh and entry is not None and entry["recent"] is not None:
            return cast("list[dict[str, str]]", entry["recent"])
        if not hasattr(self._orders, "recent_orders"):
            return []
        rows = cast(
            "list[dict[str, str]]",
            await self._orders.recent_orders(self.instrument),  # type: ignore[attr-defined]
        )
        if entry is not None:  # 대조 중 — 나머지 몫이 다시 쓴다(이 태스크 안에서만)
            entry["recent"] = rows
        return rows

    async def _find_share_stop_id(self, held: TradeRecord) -> str:
        """거래소에 걸린 **이 몫의 조건부 손절 id** — text(몫 키)로 찾는다 (T320 P4).

        Args:
            held: 몫 기록.

        Returns:
            조건부 id. 못 읽거나 없으면 빈 문자열.
        """
        if not isinstance(self._orders, StopAware):
            return ""
        want = self._share_stop_key(held)
        try:
            rows = await self._orders.open_stops(self.instrument)
        except Exception:
            return ""
        # T328 — 판 표식이 달라도 꼬리가 같으면 이 몫의 손절이다. 겹치면 **지금 표식의 것**을
        #    먼저 — 어댑터(`_share_stop`)가 남기는 것과 같은 손절을 붙잡아야 대조가 엇갈리지 않는다.
        mine = [row for row in rows if same_share(str(row.get("text", "")), want)]
        now = gate_text(want)
        best = next((row for row in mine if str(row.get("text", "")) == now), None)
        if best is None and mine:
            best = mine[0]
        return "" if best is None else str(best.get("id", ""))

    async def _recall_share_stop(self, held: TradeRecord, key: str) -> None:
        """재시작 뒤 처음 — 이 몫 손절의 id 를 저장소에서 되찾아 어댑터에 알린다 (T852 E3).

        Args:
            held: 몫 기록.
            key: 몫 손절 키.

        Note:
            🔴 러너가 기억하는 "몫 → 손절 id" 는 재시작에 사라진다. 값 · 크기가 그대로인 손절은
            어댑터가 그것으로 다시 알아보지만, 재시작을 낀 채 값이 바뀐 손절(본전 옮김 · 크기
            변화)은 못 알아봐 **손절이 둘**이 됐고 옛것은 아무도 안 거뒀다. id 는 저장소의 손절
            행에 이미 있다 — 기억이 아니라 **기록에서 되찾는다.**

            몫마다 한 번만 묻는다(빈 값을 넣어 표시한다 — 못 찾아도 다시 안 묻는다). 실제로 걸려
            있는 손절의 id 는 아래 `stops_for` · `_find_share_stop_id` 가 거래소 목록에서 정한다 —
            여기서는 어댑터가 그 손절을 **알아볼 수 있게만** 한다.

            ⛔ 던지지 않는다 — 손절 걸기를 이 조회가 막으면 안 된다(규칙 #8-1).
        """
        self._share_stop_ids[held.trade_id] = ""
        recall = getattr(self._orders, "recall_share_stop", None)
        store = getattr(self, "_store", None)
        if recall is None or store is None:
            return
        try:
            stop_id = await store.last_stop_id(held.trade_id)
            if stop_id:
                recall(stop_id, key)
        except Exception as exc:
            self._log.warning(
                "live_share_stop_recall_failed",
                payload={"trade_id": held.trade_id, "error": str(exc)[:160]},
            )

    def _guard_price(self, held: TradeRecord) -> Decimal:
        """거래소에 걸 조건부 손절 자리 — `Session.guard_price` (T233 ②).

        Args:
            held: 보유 중인 기록.

        Returns:
            touch 매매법은 손절선, close 매매법은 보호 손절. 세션에 그 메서드가 없으면(시험의 가짜)
            손절선 그대로 — 1.5.0 까지의 동작.
        """
        guard_of = getattr(self._session, "guard_price", None)
        if guard_of is None:
            return held.planned_stop
        return cast("Decimal", guard_of(held))

    async def _rearm_share_stop(self, held: TradeRecord) -> Exception | None:
        """청산이 막혀 거둔 몫 손절을 **되돌려 걸고** 그 id 를 저장소에 남긴다 (T1225 발견 4).

        Args:
            held: 다시 지킬 몫(일부 체결이면 남은 계약만 든 사본 · trade_id 는 같다).

        Returns:
            `_arm_stop` 의 실패. 걸었으면 None.

        Note:
            `_guard_stop` 은 손절을 걸 때마다 id 를 `_note_order` 로 남긴다 — 발동 체결(`ao-{id}`)의
            주인을 재기동 뒤에도 잇는 유일한 열쇠다(`stop_owners`). 청산 길의 되돌려 걸기는
            `_arm_stop` 만 불러 그 줄이 없었다. 그 손절이 발동한 뒤 판이 다시 뜨면 그 체결을 주인
            모를 것으로 읽어, 덮기가 닫힌 몫을 "이름 있는 체결이 다 못 닫았다" 로 세었다(유령 근거).
        """
        failed = await self._arm_stop(held)
        if failed is None:
            await self._note_order(
                held.trade_id,
                role="손절",
                status="placed",
                price=self._guard_price(held),
                order_id=self._share_stop_ids.get(held.trade_id) or self._stop_id or "",
            )
        return failed

    async def _arm_stop(self, held: TradeRecord) -> Exception | None:
        """손절을 건다 — **본절이 문턱에 걸리면 1틱 띄워** 한 번 더 시도한다.

        Args:
            held: 보유 중인 기록.

        Returns:
            끝내 못 걸었으면 그 예외. 걸었으면 None.

        Note:
            🔴 **본절이 거래소 문턱과 정확히 겹친다** (2026-08-20). 반익 뒤 손절은
            진입가로 올라가는데, 가격이 그 자리로 돌아오면 발동가 == 현재가가 되어
            Gate 가 거부한다. 그러면 3회 연속 실패 → `panic_close` → 재진입 → 반복이다.

            ⇒ 그 거절에 한해 **1틱만** 느슨한 쪽으로 옮겨 다시 건다. 롱이면 진입 아래로,
              숏이면 위로 — 본절보다 딱 한 눈금 나쁜 자리다.

            ⚠️ **현재가가 아니라 원장 값 기준으로 옮긴다.** 현재가를 따라가면 가격이
            멀어질 때마다 손절도 같이 멀어져 **끌려간다** — 그것은 손절이 아니다.
            한 번 옮겨도 안 되면 그 손절은 이미 뚫린 것이므로, 옛 경로(3회 → 시장가
            청산)가 그대로 받는다.

            ⛔ **원장을 안 고친다** (절대 규칙 #4·#5). 거래소에 건 값만 한 눈금 다르고,
            판정과 손익 계산의 근거는 여전히 `planned_stop` 이다.
        """
        long = held.direction is Direction.LONG
        # 🔴 T852 B9 — 조회 실패는 **돌려준다**(던지지 않는다). 던지면 몫 손절 순회가 그 자리에서
        #    끊겨 뒤 몫이 이번 손절 확인을 못 받고, 실패 횟수 · `guarded=False` 도 안 선다.
        try:
            spec = await self._contract_spec()
        except Exception as exc:
            return exc
        tick = Decimal(str(spec.get("order_price_round", "0.1")))
        # 🔴 **눈금에 맞춰 보낸다** (2026-08-20 실측 18건: `trigger.price price is not an
        #    integer multiple of a price unit`). 원장의 손절가는 봉 가격에서 나오므로
        #    계약 눈금의 배수라는 보장이 없다 — 어긋나면 그 손절은 **영영 안 걸린다.**
        #
        # ⚠️ **느슨한 쪽으로 내린다.** 촘촘한 쪽으로 반올림하면 계획보다 이른 손절이 되고,
        #    그것은 원장이 정한 값을 집행이 바꾸는 일이다 (절대 규칙 #4).
        # ⭐ T233 ② — touch 는 손절선, close 는 보호 손절 (`_guard_price`).
        guard = self._guard_price(held)
        wanted = _on_tick(guard, tick, long=long)
        share: dict[str, Any] = {}
        if self._shared:
            # ⭐ T320 몫 손절 — 그 몫의 크기 · 그 몫의 키로만 건다. 크기를 모르면 전량으로 대신 걸지
            #    않는다(다른 몫까지 닫는다) — 실패로 다뤄 새 진입을 막고, 다음 걸음이 다시 본다.
            size = self._share_contracts(held)
            if size <= 0:
                # T815 C2 — 응답이 유실된 진입은 거래소 체결 기록에서 계약 수를 되찾는다.
                try:
                    size = await self._recover_share_contracts(held)
                except Exception as exc:
                    return exc  # T852 B9 — 끝난 주문 조회 실패도 "못 걸었다" 로 돌려준다
            if size <= 0:
                return RuntimeError(f"몫 {held.trade_id} 의 계약 수를 모른다 — 몫 손절을 못 건다")
            share = {"size": size, "key": self._share_stop_key(held)}
            if held.trade_id not in self._share_stop_ids:
                await self._recall_share_stop(held, str(share["key"]))
            self._stop_id = self._share_stop_ids.get(held.trade_id, "")
        try:
            # 🔴 **조건부 주문 id 를 붙잡는다** (사용자 신고 2026-08-20). 이것이 발동하면
            #    Gate 가 `ao-{id}` 라는 이름으로 주문을 만드는데, 그 이름에는 우리 매매
            #    id 가 없다 — 이 값을 안 적어 두면 **콘솔이 손절 체결을 영영 못 잇는다**
            #    (실측: 화면이 "RUN 미상 · 배율 — · 수익률 —" 로 떴다).
            #
            # ⚠️ 이미 맞게 걸려 있으면 None 이 온다. 그때는 **덮어쓰지 않는다** — 옛 id 가
            #    여전히 유효한 열쇠다.
            made = cast(
                "str | None",
                await self._orders.stops_for(  # type: ignore[attr-defined]
                    self.instrument, wanted, long=long, **share
                ),
            )
            self._stop_id = made or self._stop_id
            if share:
                if not self._stop_id:
                    # ⭐ 재시작 — 이미 맞게 걸린 몫 손절의 id 를 기억이 모른다. 발동 체결
                    #    (`ao-{id}`)을 몫에 잇는 열쇠라 거래소 목록에서 text 로 되찾는다.
                    self._stop_id = await self._find_share_stop_id(held)
                self._share_stop_ids[held.trade_id] = self._stop_id
        except Exception as first:
            if not any(label in str(first) for label in TRIGGER_REJECTED):
                return first
            loose = wanted - tick if long else wanted + tick
            try:
                again_id = cast(
                    "str | None",
                    await self._orders.stops_for(  # type: ignore[attr-defined]
                        self.instrument, loose, long=long, **share
                    ),
                )
                self._stop_id = again_id or self._stop_id
                if share:
                    self._share_stop_ids[held.trade_id] = self._stop_id
            except Exception as again:
                if any(label in str(again) for label in TRIGGER_REJECTED):
                    # ⭐ 한 눈금 물러나도 같은 소리를 한다 = **가격이 이미 멀리 지났다.**
                    return StopBlownError(str(again))
                return again
            self._fired("stop_nudged", f"본절 손절을 1틱 띄워 {loose} 로 걸었다")
            self._log.warning(
                "live_stop_nudged",
                payload={
                    "trade_id": held.trade_id,
                    "planned": str(held.planned_stop),
                    "placed": str(loose),
                    "tick": str(tick),
                    "note": "발동가가 현재가와 같아 거절됐다 — 본절의 정상 모습이다",
                },
            )
        return None

    async def _panic_close(self, held: TradeRecord, why: str) -> bool:
        """포지션을 **시장가로 던진다** — 손절을 못 거는 최후 수단.

        Args:
            held: 보유 중인 매매 기록.
            why: 왜 던지는가. 로그와 화면에 그대로 나간다.

        Returns:
            시장가를 보냈으면 참. 거래소 포지션이 이미 0 임을 **읽어서** 확인했거나(T831) 몫 크기를
            몰라 못 던졌으면 거짓.

        Note:
            🔴 사용자 요구 2026-08-18: *"최악의 경우 시장가로 던질 수 있게라도"*.

            ⛔ **되돌릴 수 없다.** 그래도 손절 없이 버티는 것보다 낫다 — 이 판단은
            리스크를 줄이는 방향이므로 절대 규칙 #3 과 #8-1 에 부합한다.

            ⚠️ **이것마저 실패하면 사람이 봐야 한다.** 그때는 앱이 할 수 있는 것이 없다 —
            거래소 콘솔에서 손으로 닫는 수밖에 없고, 그 사실을 에러로 남긴다.

            ⚠️ 원장은 여기서 안 고친다. 거래소 응답으로 원장을 되돌리면 결정론 코어가
            계좌 상태에 따라 달라진다 (절대 규칙 #5) — T14 가 그 경계를 정한다.

            🔴 T1199 — 오류 기록 `live_runner_panic_close`("시장가 청산을 보낸다")는 **실제로
            보내기 바로 앞에서만** 남긴다. 예전에는 들어오자마자 남겨, 거래소가 이미 닫은 몫(던지지
            않음 · `live_runner_panic_share_gone`)까지 "시장가 정리" 로 읽혔다(12-04 BTC · DOGE —
            보낸 주문 0).
        """
        if self._shared:
            return await self._panic_close_share(held, why)
        try:
            # 🔴 **거래소 실제 포지션 크기를 읽어 그만큼 닫는다** (§2 · 2026-09-01).
            #    예전에는 `sizing_base` 로 계약 수를 **재계산**했다 — 재레버·부분체결로
            #    실제 포지션이 더 크면 일부만 닫히고 잔량이 무방비로 남았다. `reduce_only`
            #    는 과대청산(뒤집힘)만 막지 과소청산은 못 막는다. 최후 안전장치가 전량을
            #    보장 못 하면 안전장치가 아니다.
            contracts = 0
            read = False
            if isinstance(self._orders, PositionAware):
                with contextlib.suppress(Exception):
                    snapshot = await self._orders.position_snapshot(self.instrument)
                    contracts = abs(held_size(snapshot))
                    read = True
            if read and contracts == 0 and self._zero_held_long():
                # 🔴 T831 — "못 읽음" 과 "0" 은 다르다. 0 이 **이어졌으면** 거래소 손절 · 목표가
                #    이미 닫았다 — 계산한 수량으로 또 던지면 거절되고 "무방비" 거짓 경보가 난다.
                #    처음 읽은 0 은 진입 직후 조회 지연일 수 있어(Fable 점검 2번) 아래 옛 길로
                #    던진다(reduce-only 라 정말 비었으면 거절될 뿐 · 있으면 닫힌다).
                self._log.warning(
                    "live_runner_panic_flat",
                    payload={
                        "trade_id": held.trade_id,
                        "why": why,
                        "note": "거래소 포지션이 이미 0 — 던질 것이 없다(대조가 닫는다)",
                    },
                )
                return False
            if contracts == 0:
                # 스냅샷을 못 읽었다 — 계산값으로 폴백한다 (전량보장은 못 하지만 안 던지는
                # 것보다 낫다). reduce_only 라 넘쳐도 뒤집히지는 않는다.
                spec = await self._contract_spec()
                multiplier = Decimal(str(spec["quanto_multiplier"]))
                contracts = contracts_for(
                    self._session.ledger.sizing_base,
                    held.leverage,
                    held.entry,
                    multiplier,
                    size_min=int(spec.get("order_size_min", 1)),
                    size_max=int(spec.get("order_size_max", 0)) or None,
                )
                # ⭐ 불타기로 더 산 계약도 같이 던진다 (T308) — 처음 크기만 세면
                #    추가분이 무방비로 남는다.
                contracts += held.add_contracts
            self._log.error(
                "live_runner_panic_close",
                payload={
                    "trade_id": held.trade_id,
                    "why": why,
                    "contracts": contracts,
                    "note": "시장가 전량 청산을 보낸다",
                },
            )
            done = await self._orders.submit_order(
                close_order(held, self.instrument, contracts, revision=0)
            )
            self.orders += 1
            self.stop_misses = 0
            self.last_error = f"손절 불가로 시장가 청산했다 ({why})"[:200]
            self._log.error(
                "live_runner_panic_closed",
                payload={"trade_id": held.trade_id, "status": done.status.value, "why": why},
            )
            return True
        except Exception as exc:
            # 🔴 여기까지 실패하면 앱이 할 수 있는 것이 없다.
            self.last_error = f"🔴 손절도 청산도 실패 — 거래소 콘솔에서 손으로 닫는다: {exc}"[:200]
            self._log.error(
                "live_runner_panic_close_failed",
                payload={
                    "trade_id": held.trade_id,
                    "error": str(exc)[:200],
                    "note": "포지션이 무방비로 남았다 — 사람이 거래소에서 닫아야 한다",
                },
            )
            return True  # 보내려 했다 — 실패는 위 경보가 사람에게 넘긴다(다시 시도는 막지 않는다)

    async def _panic_close_share(self, held: TradeRecord, why: str) -> bool:
        """몫 모드(T320 P3)의 최후 수단 — **그 몫만** 시장가로 던진다.

        Args:
            held: 던질 몫.
            why: 왜 던지는가.

        Note:
            🔴 거래소 포지션 전체를 던지면 손절이 멀쩡한 다른 몫까지 닫힌다. 그 몫의 익절 · 손절을
            먼저 거두고(남으면 줄어든 포지션에 reduce-only 합이 넘친다), 그 몫의 계약만
            reduce-only 로
            닫는다. 크기를 모르면(0) 던지지 않고 사람에게 넘긴다 — 추정해 던지면 남의 몫을 닫는다.
        """
        contracts = self._share_contracts(held)
        if contracts <= 0:
            self.last_error = f"🔴 몫 {held.trade_id} 계약 수를 몰라 못 던졌다 — 사람이 닫는다"[
                :200
            ]
            # ⭐ 한 줄 오류는 다음 실패가 덮는다 — 감사 항목으로 올려 그 몫이 닫힐 때까지 남긴다.
            self._panic_unknown = self._panic_unknown | {held.trade_id}
            self._log.error(
                "live_runner_panic_share_unknown",
                payload={"trade_id": held.trade_id, "why": why},
            )
            return False
        # 🔴 T831 — 거래소 포지션에 **내 몫이 남아 있는지** 먼저 본다. 이 몫이 거래소 손절로 이미
        #    나갔는데 몫 크기를 그대로 던지면 다른 몫의 계약을 판다(남은 것이 없으면 안 던진다).
        #    조금이라도 남았으면 몫 크기를 던진다 — 다른 몫 진입 직후 조회 지연이면 덜 던져 남은
        #    조각이 손절 없이 남는다(Fable 점검 9번). 못 읽으면 예전처럼 몫 크기로 던진다.
        if isinstance(self._orders, PositionAware):
            try:
                on_exchange = abs(held_size(await self._orders.position_snapshot(self.instrument)))
            except Exception:
                on_exchange = None
            if on_exchange is not None:
                others = sum(
                    self._share_contracts(item)
                    for item in self._session.ledger.records
                    if item.outcome is Outcome.OPEN and item.trade_id != held.trade_id
                )
                # 🔴 2026-11-17 점검 — 방금 진입 · 불타기를 보냈으면 조회가 그 체결을 아직 못 봤을
                #    수 있다. 그때 "남은 것이 없다" 로 읽으면 손절 없는 몫을 안 던진다 — 짧게 다시
                #    읽는다(그래도 없으면 예전처럼 안 던지고, 부르는 쪽이 잠시 뒤 다시 본다).
                if self._entry_fresh() and on_exchange < contracts + others:
                    for _ in range(SHARE_HELD_REREADS):
                        await asyncio.sleep(SHARE_HELD_REREAD_S)
                        try:
                            on_exchange = abs(
                                held_size(await self._orders.position_snapshot(self.instrument))
                            )
                        except Exception:
                            break
                        if on_exchange >= contracts + others:
                            break
                if on_exchange - others <= 0:
                    self._log.warning(
                        "live_runner_panic_share_gone",
                        payload={
                            "trade_id": held.trade_id,
                            "why": why,
                            "on_exchange": on_exchange,
                            "others": others,
                            "mine": contracts,
                            "note": "이 몫은 거래소에서 이미 나갔다 — 던지지 않는다(대조가 닫는다)",
                        },
                    )
                    return False
        # 🔴 2026-11-17 점검 — 이 몫 손절이 방금 발동했거나 목표 지정가가 방금 다 체결됐는데 포지션
        #    조회가 옛 값(많게 보임)이면, 몫 크기를 던지는 시장가가 **남의 몫 계약**을 판다. 이름
        #    있는 체결이 있으면 안 던진다(대조가 닫는다 · 손절 id 기억을 지우는 거두기 전에 본다).
        #    증거가 없거나 못 읽으면 예전처럼 던진다(규칙 #8-1).
        out_by = await self._share_out_by_name(held)
        if out_by is not None:
            self._log.warning(
                "live_runner_panic_share_gone",
                payload={
                    "trade_id": held.trade_id,
                    "why": why,
                    "mine": contracts,
                    "by_name": out_by,
                    "note": "이 몫은 거래소에서 이미 나갔다(이름 있는 체결) — 던지지 않는다"
                    "(대조가 닫는다)",
                },
            )
            return False
        try:
            withdrawn = await self._withdraw_share_orders(held)
            # 🔴 T831(Fable 점검 6번) — 거두면서 이 몫의 익절 지정가 체결을 보았으면 그만큼 뺀다.
            contracts -= self._tp_done_map().pop(held.trade_id, 0)
            if contracts <= 0:
                if not withdrawn:
                    self._queue_withdraw_retry(held)
                self._log.warning(
                    "live_runner_panic_share_tp_filled",
                    payload={
                        "trade_id": held.trade_id,
                        "why": why,
                        "note": "익절 지정가가 이미 다 체결됐다 — 던지지 않는다(대조가 닫는다)",
                    },
                )
                return False
            self._log.error(
                "live_runner_panic_close",
                payload={
                    "trade_id": held.trade_id,
                    "why": why,
                    "contracts": contracts,
                    "share": True,
                    "note": "그 몫만 시장가로 청산을 보낸다",
                },
            )
            done = await self._orders.submit_order(
                close_order(held, self.instrument, contracts, revision=0)
            )
            self.orders += 1
            self.stop_misses = 0
            self.last_error = f"손절 불가로 몫을 시장가 청산했다 ({why})"[:200]
            self._log.error(
                "live_runner_panic_closed",
                payload={
                    "trade_id": held.trade_id,
                    "status": done.status.value,
                    "why": why,
                    "contracts": contracts,
                    "share": True,
                },
            )
            return True
        except Exception as exc:
            self.last_error = f"🔴 몫 손절도 청산도 실패 — 거래소 콘솔에서 손으로 닫는다: {exc}"[
                :200
            ]
            self._log.error(
                "live_runner_panic_close_failed",
                payload={"trade_id": held.trade_id, "error": str(exc)[:200], "share": True},
            )
            return True

    async def _contract_spec(self) -> dict[str, str]:
        """계약 명세 — 승수·최소·최대를 읽는다 (캐시).

        Returns:
            명세 원문.

        Note:
            ⛔ 승수를 상수로 박지 않는다. 계약마다 다르고 거래소가 바꿀 수 있으며,
            testnet 과 라이브도 다르다 (`maintenance_rate` 0.004 vs 0.003 실측).

            🔴 **주문 어댑터에게 먼저 묻는다** (2026-08-19 사고 ① 의 남은 절반).
            아침에 `GatePaperAdapter.contract_spec` 을 만들어 testnet 을 보게 했는데,
            **여기가 여전히 조회 어댑터(`_quotes` = 라이브 API)를 부르고 있었다** —
            고친 것이 배선되지 않아 그대로였다.

            그 차이가 만든 사고: ETH 손절 발동가 1919.02 를 보냈는데 400 이 왔다.
            **라이브** 명세의 호가 단위 0.01 로는 정당한 값이지만, 주문은 testnet 으로
            나가고 있었다. 20배 숏이 손절 없이 굴렀고 안전장치가 세 번 실패한 뒤
            시장가로 던졌다.

            ⚠️ **어느 거래소의 값인지가 곧 그 값의 뜻이다.** 계약 명세는 수량·눈금·
            레버리지 한도를 정한다 — 다른 곳 값으로 만든 가격은 전부 무효다.

            ⚠️ 조회 어댑터로 떨어지는 길을 남긴다. 주문 어댑터가 이 능력을 안 가진
            구현일 수 있고, 그때 명세 자체를 못 읽으면 판이 통째로 안 뜬다.
        """
        if self._spec is None:
            source = self._orders if hasattr(self._orders, "contract_spec") else self._quotes
            self._spec = cast(
                "dict[str, str]",
                await source.contract_spec(self.instrument),  # type: ignore[union-attr]
            )
        return self._spec

    async def _ask_yield(self, budget: Decimal, exposure: Decimal, trade_id: str) -> None:
        """같은 계좌의 엔진 다리에게 이 진입의 증거금을 비켜 달라고 묻는다 (T533 양보).

        Args:
            budget: 이 진입의 예산(`sizing_base`).
            exposure: 이 진입의 노출 배수(기록의 `leverage`).
            trade_id: 흔적에 남길 매매 id.

        Note:
            목표 가용 = max(예산, 이 진입 증거금) — 쓸 돈이 `min(예산, 가용)` 이라 가용이 예산보다
            작으면 진입이 줄어든다. 엔진 다리는 계좌 가용이 목표 이상이 될 때까지 늦게
            든 몫부터 닫는다. 도는 엔진이 없으면 아무것도 안 한다(지금까지와 같다).
        """
        market = self.instrument.market.value
        if not leg_engines.running_on(market):
            return
        lev = self._session.ledger.leverage
        want = max(budget, budget * exposure / lev) if lev > 0 else budget
        spare = await self._spare_margin()
        if spare is None or spare >= want:
            return
        freed = await leg_engines.request_margin(market, want)
        self._log.info(
            "live_margin_yield",
            payload={
                "trade_id": trade_id,
                "want": str(want),
                "spare": str(spare),
                "freed": str(freed),
                "note": "엔진 다리가 늦게 든 몫부터 닫아 증거금을 비켰다(T533)",
            },
        )

    async def _yield_for_add(self, need: Decimal, spare: Decimal, trade_id: str) -> Decimal | None:
        """불타기 증거금이 모자랄 때 엔진 다리에 먼저 묻고 가용을 다시 읽는다.

        Args:
            need: 이 불타기에 필요한 증거금.
            spare: 지금 읽은 계좌 가용.
            trade_id: 흔적에 남길 매매 id.

        Returns:
            다시 읽은 가용. 도는 엔진이 없으면 받은 값 그대로.

        Note:
            진입은 `_ask_yield` 로 묻는데 불타기는 묻지 않아, 엔진 다리가 쥔 증거금이 코인
            다리의 불타기를 통째로 버리게 했다(펀드 재현에서 확인 · T791). 문은 `need >
            spare x MARGIN_HEADROOM` 이므로 목표 가용은 `need ÷ MARGIN_HEADROOM` 이다.
        """
        market = self.instrument.market.value
        if not leg_engines.running_on(market):
            return spare
        want = need / MARGIN_HEADROOM
        freed = await leg_engines.request_margin(market, want)
        self._log.info(
            "live_margin_yield",
            payload={
                "trade_id": trade_id,
                "want": str(want),
                "spare": str(spare),
                "freed": str(freed),
                "note": "불타기 — 엔진 다리가 늦게 든 몫부터 닫아 증거금을 비켰다",
            },
        )
        return await self._spare_margin()

    def _budget_of(self, trade_id: str) -> Decimal:
        """이 진입의 **크기 기준(예산)** — 판정 순간 원장에 찍힌 값 (T852 F5).

        Args:
            trade_id: 매매 id.

        Returns:
            그 기록의 `margin_used`(판정 때의 예산). 없으면(단독 판 · 옛 기록) 지금 `sizing_base`.

        Note:
            🔴 예전에는 진입 한 건 안에서 예산을 **세 번 따로** 읽었다 — 판정 때(원장
            `margin_used`) · 계약 수를 정할 때 · 체결 뒤 실제 노출을 잴 때. 그 사이 주문을
            기다리는 동안 다른 종목의 청산이 펀드 예산을 바꾸면 계약 수와 노출 분모가 서로 다른
            예산에서 나왔다(실측 2026-11-17 00:00 — 진입 4 건 중 2 건 · 0.55%). 판정 때 찍은 값
            하나를 끝까지 들고 간다 — 원장 손익(`margin_used x …`)과도 같은 자다.
        """
        record = next(
            (item for item in self._session.ledger.records if item.trade_id == trade_id), None
        )
        stamped = None if record is None else record.margin_used
        if stamped is not None and stamped > 0:
            return stamped
        return self._session.ledger.sizing_base

    async def _usable_equity(self, trade_id: str, exposure: Decimal | None = None) -> Decimal:
        """이 주문에 **실제로 쓸 수 있는 돈** — 예산과 계좌 가용의 작은 쪽.

        Args:
            trade_id: 흔적에 남길 매매 id.
            exposure: 이 진입의 노출 배수. 주면 가용이 모자랄 때 엔진 다리에 먼저 양보를 묻는다.

        Returns:
            여유를 뺀 금액.

        Note:
            🔴 **시장가 경로에만 있던 계산이다** (2026-08-20 사고 ⓕ). 지정가 사다리는
            `sizing_base` 를 그대로 썼고, 그래서 다른 판이 지갑을 먹은 상태에서도
            예산 전액으로 주문을 냈다 — `INSUFFICIENT_AVAILABLE` 이 반복된 이유의 절반이
            여기다 (나머지 절반은 배율 ⓔ).

            ⇒ 두 경로가 **같은 계산**을 쓰게 뽑아냈다. 한쪽에만 있는 안전장치는
              언젠가 다른 쪽에서 사고가 난다.
        """
        budget = self._budget_of(trade_id)
        if exposure is not None:
            await self._ask_yield(budget, exposure, trade_id)
        spare = await self._spare_margin()
        self._entry_spare = spare
        equity = (budget if spare is None else min(budget, spare)) * MARGIN_HEADROOM
        if spare is not None and spare < budget:
            self.squeezed = {
                "budget": str(budget),
                "usable": str(spare),
                "note": "다른 판이 지갑을 쓰고 있다 — 선착순이다",
            }
            self._fired("margin_share", f"예산 {budget} 중 {spare} 만 쓸 수 있다")
            self._log.warning(
                "live_margin_shared",
                payload={**self.squeezed, "trade_id": trade_id},
            )
        else:
            self.squeezed = None
        return equity

    async def _record_filled_exposure(
        self, record: TradeRecord, entry: OrderResult, multiplier: Decimal
    ) -> None:
        """체결된 계약이 **실제로 만든 노출**을 원장에 붙인다 (T288 · 총 명목 상한 회계).

        Args:
            record: 진입 기록.
            entry: 진입 주문의 거래소 응답 — 체결 수량·평단이 여기 있다.
            multiplier: 계약 승수.

        Note:
            🔴 **왜 필요한가.** `leverage` 는 *의도한* 배율인데 계약은 정수라 실제와 다르다.
            총 명목 상한(`open_exposure`)이 의도를 세면 **두 방향으로** 틀린다 — 덜 산 만큼
            방이 묶여 놀고, v1.10.3 반올림 이후로는 **더 산 만큼 상한을 넘겨도 안 보인다.**
            뒤쪽이 안전 쪽 결함이라 고친다 (158차: 수익 효과는 네 창 부호 불일치 · CI 전부
            0 을 지남 — **성과가 아니라 정확성이 사유다**).

            ⛔ **`leverage` 를 안 건드린다.** 손익률이 그것을 쓰고 결정론 코어는 같은 입력에
            같은 출력을 내야 한다 (규칙 #5). 백테스트에는 정수 계약 자체가 없다.

            ⛔ **체결이 0 이면 안 쓴다** (규칙 #4·#8) — 살 것이 없었다. None 으로 두면
            `open_exposure` 가 예전처럼 `leverage` 를 센다.

            ⚠️ **평단이 없으면(또는 0 이면) 계획가로 근사한다 — 비우지 않는다.** 비우면 상한이
            의도를 세는데, 반올림으로 더 산 자리에서 그것은 **과소계상**이라 이 고침이 막으려던
            구멍으로 되돌아간다. 근삿값이 안전 방향이고, 슬리피지 차이는 교정 원장이 따로 잰다.

            ⚠️ 분모는 `sizing_base`(자리 예산)다. 상한이 `cap x 자리 수` 로 비교되므로
            같은 자를 써야 한다 — 쥐어짜인 `equity` 를 쓰면 작게 산 것이 크게 잡힌다.
        """
        base = self._budget_of(record.trade_id)
        price = entry.average_price if entry.average_price else record.entry
        qty = entry.filled_quantity
        live = next(
            (item for item in self._session.ledger.records if item.trade_id == record.trade_id),
            None,
        )
        if live is not None and qty > 0:
            # ⭐ 몫의 계약 수(T320 P1) — 노출을 못 세도 체결 수량은 사실이라 먼저 적는다.
            live = dc_replace(live, contracts=int(qty))
            self._session.ledger.replace(live)
            # 🔴 T372 — 원장 진입가를 **거래소 평단**으로 맞춘다(청산가 보정
            #    `live_exit_price_corrected` 와 대칭 · 거래소가 진실). 예전에는 평단을 배율 · 계약
            #    수에만 쓰고 원장 진입가는 판정 봉 종가로 남아, 원장 손익이 "낡은 진입가 + 실제
            #    청산가" 로 섞였다.
            #    ⛔ 평단이 없거나 너무 멀면(응답 해석이 틀렸을 수 있다) 지어내지 않는다(규칙 #8).
            avg = entry.average_price
            if avg and avg > 0 and live.entry > 0 and avg != live.entry:
                gap = abs(avg / live.entry - 1) * 100
                if gap <= ENTRY_FILL_SANITY_PCT:
                    self._log.info(
                        "live_entry_price_corrected",
                        payload={
                            "trade_id": record.trade_id,
                            "from": str(live.entry),
                            "to": str(avg),
                            "gap_pct": f"{gap:.3f}",
                            "note": "판정 봉 종가 → 거래소 평단 (청산가 보정과 대칭)",
                        },
                    )
                    live = dc_replace(live, entry=avg)
                    self._session.ledger.replace(live)
                else:
                    self._log.warning(
                        "live_entry_fill_far",
                        payload={
                            "trade_id": record.trade_id,
                            "entry": str(live.entry),
                            "average_price": str(avg),
                            "gap_pct": f"{gap:.3f}",
                            "note": "평단이 원장 진입가와 너무 멀다 — 고치지 않는다(규칙 #8)",
                        },
                    )
        if base <= 0 or qty <= 0 or price <= 0 or multiplier <= 0:
            self._log.warning(
                "live_filled_exposure_unknown",
                payload={
                    "trade_id": record.trade_id,
                    "sizing_base": str(base),
                    "filled_quantity": str(qty),
                    "price": str(price),
                    "note": "실측 노출을 못 만든다 — 의도한 leverage 로 상한을 센다 (규칙 #8)",
                },
            )
            if live is not None and qty > 0:
                await self._persist()  # 계약 수는 적었다
            return
        if live is None:
            return
        filled = qty * price * multiplier / base
        self._session.ledger.replace(dc_replace(live, filled_leverage=filled))
        self._log.info(
            "live_filled_exposure",
            payload={
                "trade_id": record.trade_id,
                "intended": str(record.leverage),
                "filled": str(filled),
                "contracts": str(qty),
                "avg_price": str(price),
                "sizing_base": str(base),
                "note": "총 명목 상한은 이 값을 센다 — leverage(의도)는 손익률용이라 그대로다",
            },
        )
        await self._persist()

    async def _send(self, record: TradeRecord, spec: dict[str, str]) -> None:
        """계획 하나를 진입 + 익절 주문으로 보낸다.

        Args:
            record: 원장 기록 (체결된 진입).
            spec: 계약 명세.

        Raises:
            OrderMappingError: 수량을 만들 수 없는 경우.

        Note:
            🔴 **반올림 드리프트를 기록한다.** 계약이 정수라 원장이 가정한 "자본 전액"
            과 어긋나고, 그 차이를 안 남기면 나중에 "라이브가 백테스트보다 나쁘다" 의
            원인을 전략으로 오해한다 (§1-0s 관측 규약).
        """
        # 🔴 T831 — 앞 매매에서 남은 "0 을 처음 본 시각" 을 지운다. 진입 직후 조회 지연의 0 을
        #    이어진 0 으로 읽어 새 매매를 앞 매매 청산가로 닫지 않게(Fable 점검 1번).
        self._zero_seen_at = None
        multiplier = Decimal(str(spec["quanto_multiplier"]))
        size_min = int(spec.get("order_size_min", 1))
        size_max = int(spec.get("order_size_max", 0)) or None
        # 🔴 **증거금으로 계산한다** (T14-3 · 2026-08-18). `equity` 를 쓰면 금고 돈이
        #    증거금이 되어 유보가 아무 일도 하지 않는다 (실측: 유보 100% 에 주문 2.4% 감소).
        #
        # ⚠️ **거래소가 요구하는 증거금은 우리 계산보다 크다** (2026-08-18 실측):
        #
        #      우리 계산   234계약 → 499.70 USDT
        #      Gate 요구   502.19 USDT  → 400 INSUFFICIENT_AVAILABLE
        #
        #    차이는 **표시가(mark) 와 체결가의 차 + 수수료**다. 증거금을 잔액에 딱 맞춰
        #    넣으면 **항상 거부된다** — 그리고 그 실패는 화면에서 "주문 0건" 으로만 보인다.
        #
        # ⇒ 라이브에서만 여유를 둔다. 백테스트 원장은 손대지 않는다 (같은 입력에 같은
        #   출력이어야 한다 — 절대 규칙 #5).
        # 🔴 **판들이 지갑을 나눠 쓴다** (ㄷ · 사용자 확정 2026-08-18). 원장의
        #    `sizing_base` 는 **이 판의 예산**이고, 거래소 `available` 은 **계정 전체가
        #    지금 쓸 수 있는 돈**이다 — 다른 판이 이미 잡은 증거금은 거기서 빠져 있다.
        #
        #    둘 중 작은 쪽이 실제로 쓸 수 있는 것이다. 안 자르면 두 판이 각각 300 을
        #    굴린다고 믿으면서 같은 지갑에서 600 을 쓰려 하고, 판마다 "내 예산은 300"
        #    이라 **아무도 초과를 모른다.**
        #
        # ⚠️ **선착순이 된다** — 먼저 진입한 판이 지갑을 먹고 뒤의 판은 못 들어간다.
        #    그것을 버그가 아니라 **규칙으로** 받아들이고, 화면이 그 사실을 말한다
        #    (`budget` 필드).
        #
        # ⛔ 백테스트 원장은 손대지 않는다 — 여기(라이브 경로)에만 있다 (규칙 #5).
        equity = await self._usable_equity(record.trade_id, record.leverage)
        # 🔴 방향별 사이징 (T59): 세션이 계산한 방향 스케일 노출(record.leverage — 롱3/숏1.02)을
        #    쓴다. ledger.leverage(플랫 3)를 쓰면 숏도 3x 로 나가 검증된 롱3/숏1 이 깨진다.
        leverage = record.leverage
        # 🔴 **살 수 없으면 원장을 거둔다** (T286 · 2026-09-19 실계좌 실측).
        #
        #    계약은 정수이고 계약 하나의 명목이 종목마다 다르다 — Gate 실측에서 DOGE 0.87 ·
        #    **SOL 111.55 USDT** 로 128배 차이다. 자리 예산이 작거나(실계좌 373 USDT → 자리 62)
        #    낙폭 브레이크가 크기를 절반으로 줄이면 **SOL 은 계약이 0 개**가 된다.
        #
        # ⛔ 그대로 두면 `contracts_for` 가 예외를 내는데, 그때는 **원장에 이미 "보유중" 이 써진
        #    뒤**다(`Session._enter` 의 `ledger.add`). 주문은 안 나갔으므로 원장은 있고 거래소에는
        #    없는 상태가 남고, 자가 점검이 그것을 고아로 올린다 — 돈은 안 잃지만 **원장이 거짓말**을
        #    한다. 그래서 예외를 기다리지 않고 여기서 먼저 접는다.
        #
        # ⭐ 크기를 **키워서** 맞추지 않는다. 156차에서 정수 계약의 대가를 쟀더니 4.47년 복리에서
        #    -0.4% 였다(자본이 커지면 계약 수가 늘어 저절로 사라진다 · SOL 96.9% → 99.8%).
        #    0.4% 를 쫓아 자리 예산을 넘기면 총 명목 상한 회계가 어긋난다.
        #    그 거래를 **안 하는 것**이 옳다 — 자리는 다음 신호에 다시 쓴다.
        # ⭐ **반올림한다** (157차 · 사용자 승인 2026-09-19). 자리 예산이 작으면 비싼 계약을
        #    하나도 못 사서 신호를 통째로 놓친다 — 실계좌 373 USDT 기준 배율 6.2% 손실에
        #    신호의 2.8% 를 건너뛰었다. 반올림하면 각각 0.1% · 0% 다.
        #    ⚠️ 상한은 **이 매매법이 가장 크게 살 때**(선언 배율 x 크기 승수 천장)다 — 올림이
        #       커지는 자리는 원래 작게 사려던 칸이라 안전하지만, 크게 사려던 칸에서 한 계약을
        #       얹으면 청산선이 실제로 가까워진다(6배 → 7.2배 = 청산 거리 16% → 12%).
        #    ⛔ 진입 경로에만 켠다 — 재레버·청산은 재본 적이 없으므로 손대지 않는다.
        envelope = self._session.ledger.leverage * MAX_SIZE_MULT
        if not can_size(
            equity,
            leverage,
            record.entry,
            multiplier,
            size_min=size_min,
            round_to_nearest=True,
            max_leverage=envelope,
        ):
            self._skip_unfillable(record, equity, multiplier, size_min)
            return
        contracts = contracts_for(
            equity,
            leverage,
            record.entry,
            multiplier,
            size_min=size_min,
            size_max=size_max,
            round_to_nearest=True,
            max_leverage=envelope,
        )
        # 🔴 **증거금이 가용 안에 들게 줄인다** (2026-09-26 · 돌파 롱 크기 x1.2).
        #    노출(변동성 배수 포함)이 거래소 배율을 넘으면 증거금 = 쓸 돈 x 노출 ÷ 배율
        #    이 쓸 돈보다 크다 — 거래소가 거절하면 원장만 "보유중" 으로 남는다.
        #    펀드 재현(`runner_rules.entry_contracts`)도 같은 함수를 부른다.
        spare = self._entry_spare
        fitted = fit_to_margin(
            contracts,
            record.entry,
            multiplier,
            self._session.ledger.leverage,
            None if spare is None else spare * MARGIN_HEADROOM,
        )
        if fitted < contracts:
            self._log.warning(
                "live_entry_fit_margin",
                payload={
                    "trade_id": record.trade_id,
                    "wanted": contracts,
                    "fitted": fitted,
                    "spare": None if spare is None else str(spare),
                    "leverage": str(leverage),
                    "note": "증거금이 가용을 넘어 계약을 줄였다 — 노출이 거래소 배율보다 크다",
                },
            )
            if fitted < max(size_min, 1):
                self._skip_unfillable(record, equity, multiplier, size_min)
                return
            contracts = fitted
        # 🔴 T741 — 둘째 몫이면 합친 청산가가 **모든** 몫 손절 바깥 + 버퍼인지 실제 계약 수로 본다
        #    (spec §4.2 ②). 세션(`_fit_merged_share`)이 노출로 먼저 봤고, 여기는 반올림 · 명세
        #    유지증거금을 넣어 다시 잰다. 0 이면 원장을 거둔다(주문은 안 나갔다).
        merged = self._merged_liq_contracts(
            role="share",
            record=record,
            contracts=contracts,
            price=record.entry,
            stop=record.planned_stop,
            direction=record.direction,
            multiplier=multiplier,
            leverage=self._session.ledger.leverage,
            spec=spec,
            snapshot=None,
        )
        # 다른 몫의 계약 수를 모르면 새 몫은 안 든다(몫 모드 D2 와 같은 태도) — 거둔다.
        contracts, merged_detail = merged if merged is not None else (0, "몫 계약 수 모름")
        if contracts <= 0:
            await self._skip_merged_liq(record, merged_detail)
            return
        drift = rounding_drift_pct(contracts, equity, leverage, record.entry, multiplier)
        self._log.info(
            "live_runner_sizing",
            payload={
                "trade_id": record.trade_id,
                "contracts": contracts,
                "equity": str(equity),
                "leverage": str(leverage),
                "rounding_drift_pct": f"{drift * 100:.4f}",
                "note": "원장은 자본 전액을 가정한다 — 이 드리프트만큼 실제가 작다",
            },
        )

        # ⚠️ **보내기 전에 표시한다.** 예외가 나면 `sending` 이 남고, 그것이 곧
        #    *"보내려 했는데 응답을 못 받았다"* 는 뜻이다 — 흔적이 없으면 시도조차
        #    안 한 것과 구별되지 않는다 (절대 규칙 #8).
        self.placed[record.trade_id] = {
            "status": "sending",
            "order_id": "",
            "contracts": str(contracts),
        }
        # 🔴 **기하가 뒤집힌 계획은 주문을 안 낸다** (2026-08-18: 롱인데 1차 익절이
        #    진입 아래인 계획으로 4건이 나가 -4.48% 로 끝났다).
        #
        #    이익을 내려면 가격이 반대로 가야 하는 익절은 **매매가 아니다.** 돈을 걸기
        #    전에 막는 것이 유일하게 싼 지점이다.
        #
        # ⚠️ 원장은 그대로 둔다 — 거래소 응답으로 원장을 되돌리면 결정론이 깨진다
        #    (절대 규칙 #5). 대신 `placed` 에 남겨 화면이 **거래소에 없다**고 말한다.
        fault = geometry_fault(record)
        if fault:
            self.failures += 1
            self.last_error = f"계획 기하 오류로 주문을 막았다: {fault}"[:200]
            self._fired("geometry", fault)
            self.placed[record.trade_id] = {
                "status": "blocked",
                "order_id": "",
                "contracts": "0",
                "error": fault[:180],
            }
            self._log.error(
                "live_runner_geometry_blocked",
                payload={
                    "trade_id": record.trade_id,
                    "direction": record.direction.value,
                    "entry": str(record.entry),
                    "stop": str(record.planned_stop),
                    "first": str(record.planned_first),
                    "target": str(record.planned_target),
                    "fault": fault,
                    "note": "주문을 내지 않았다 — 이 계획으로는 이익이 날 수 없다",
                },
            )
            # 🔴 **막은 것도 남긴다.** 아무 행이 없으면 "주문을 안 냈다" 와 "냈는데
            #    거래소가 못 받았다" 가 구별되지 않는다 (절대 규칙 #8).
            await self._note_order(
                record.trade_id, role="진입", status="blocked", error=fault[:180]
            )
            # 🔴 T852 A1 — 주문이 안 나갔으니 원장도 거둔다(`_skip_unfillable` 과 같은 처리).
            #    "보유 중" 으로 두면 대조가 남의 체결가로 닫아 없던 손익을 만든다.
            self._void_entry(record, f"계획 기하 오류: {fault}")
            return
        # 보내기 **전에** 적는다 — 응답을 못 받아도(시간 초과) 체결됐을 수 있다
        # (`_mark_entry_sent` 와 같은 값 · 이 함수를 빌려 쓰는 대역에도 돌게 속성으로 적는다).
        self._entry_sent_mono = time.monotonic()
        entry = await self._orders.submit_order(
            entry_order(record, self.instrument, contracts, run=self._run_key)
        )
        self.orders += 1
        self.placed[record.trade_id] = {
            "status": entry.status.value,
            "order_id": str(entry.broker_order_id or ""),
            "contracts": str(contracts),
        }
        await self._note_order(
            record.trade_id,
            role="진입",
            status=entry.status.value,
            order_id=str(entry.broker_order_id or ""),
            contracts=str(contracts),
            price=record.entry,
        )
        # 🔴 교정 원장 (T185) — 백테스트 가정과의 차이를 나중에 재려면 여기가 유일한
        #    자리다. `contracts_for` 가 호가·최소·최대로 깎기 **전** 값을 같이 남긴다.
        wanted = (
            (equity * leverage / (record.entry * multiplier))
            if record.entry > 0 and multiplier > 0
            else None
        )
        await self._note_calibration(
            kind="entry",
            trade_id=record.trade_id,
            role="진입",
            intended_price=record.entry,
            judge_ts=record.placed_at,
            wanted_contracts=wanted,
            sent_contracts=Decimal(str(contracts)),
            extra={
                "equity": str(equity),
                "leverage": str(leverage),
                "multiplier": str(multiplier),
                "size_min": str(size_min),
                "size_max": str(size_max),
                "status": entry.status.value,
                "direction": record.direction.value,
                "planned_stop": str(record.planned_stop),
                "symbol": self.instrument.symbol,
            },
        )
        if entry.status not in {OrderStatus.FILLED, OrderStatus.PARTIALLY_FILLED}:
            # 🔴 진입이 안 채워졌으면 익절을 **안 보낸다** — 보내면 반대 포지션이 열린다.
            self._log.warning(
                "live_runner_entry_unfilled",
                payload={
                    "trade_id": record.trade_id,
                    "status": entry.status.value,
                    "note": "익절을 걸지 않는다 — 없는 포지션을 줄이려 하면 반대가 열린다",
                },
            )
            # 🔴 T852 A1 — 하나도 못 채우고 **끝난** 주문이면 포지션이 없다 — 원장을 거둔다.
            #    아직 끝나지 않은 상태(접수됨)는 채워질 수 있으니 거래소 기록으로 가를 때까지
            #    열어 둔다(`_resolve_unknown_entries`).
            if (
                entry.status in (OrderStatus.EXPIRED, OrderStatus.CANCELLED, OrderStatus.FAILED)
                and not entry.filled_quantity
            ):
                self._void_entry(record, f"진입이 체결 없이 끝났다({entry.status.value})")
            else:
                self._entry_unknown_map()[record.trade_id] = time.monotonic()
            return
        await self._record_filled_exposure(record, entry, multiplier)

        # 🔴 **손절을 익절보다 먼저 건다** (T20 ⑤ · 2026-08-19 실측).
        #
        #    진입 체결부터 손절이 걸리기까지 중앙 **107.7ms** 동안 포지션이 무방비였다.
        #    그 사이에 익절 두 다리(각 35ms)가 끼어 있었기 때문이다.
        #
        # ⚠️ **익절 실패와 손절 실패는 위험도가 다르다.** 익절이 없으면 이익을 놓칠
        #    뿐이고 포지션은 손절이 지킨다 — 그러니 지키는 쪽이 먼저다.
        #
        # ⭐ 걸음 끝의 `_guard_stop` 은 그대로 둔다. 여기서 한 번 더 부르는 것은
        #   **멱등**이다 (거래소에 물어보고 이미 걸려 있으면 갈아 끼운다).
        await self._arm(record, int(entry.filled_quantity))

    async def _clear_reduce(self, record: TradeRecord) -> None:
        """익절을 걸기 전에 **남아 있는 줄이는 주문을 거둔다** (사용자 신고 2026-08-20).

        Args:
            record: 이 매매의 기록 — 로그에 남길 용도다.

        Note:
            🔴 익절이 `REDUCE_ONLY_FAIL` 로 거절됐다. 실측 5건이 전부 같은 모양이다:

            ```
            position size -256  pending order 256  while reduce order 128
            position size  -80  pending order  80  while reduce order  80
            position size   -8  pending order   8  while reduce order   4
            position size -274  pending order 274  while reduce order 137
            ```

            ⚠️ **`pending order` 가 언제나 포지션 전량과 같다.** 익절이 나가기도 전에
            누군가 그 자리를 통째로 잡고 있었다는 뜻이고, 그래서 그 매매는 **익절 없이**
            손절만 들고 돌았다.

            ⛔ **무엇이 잡고 있었는지 추정하지 않는다.** 이전 매매의 익절일 수도,
            조건부의 `auto_size` 일 수도 있다 — 답은 거래소에 있다. 그래서 **묻고 거둔다.**

            ⭐ **거둔 것을 남긴다** (§1-0s). 이 로그가 다음에 *"무엇이 자리를 잡고
            있었나"* 에 답한다 — 고침이 관측을 같이 만든다.

            ⛔ **실패해도 던지지 않는다.** 익절을 못 거는 것보다 나쁘지 않고, 포지션은
            손절이 지킨다 (§1.2.1).
        """
        if not isinstance(self._orders, OrdersAware):
            return
        try:
            rows = await self._orders.open_orders(self.instrument)
        except Exception as exc:
            self._log.warning("live_reduce_unreadable", payload={"error": str(exc)[:140]})
            return
        stale = [row for row in rows if str(row.get("is_reduce_only", "")) == "True"]
        if not stale:
            return
        self._log.warning(
            "live_reduce_slot_taken",
            payload={
                "trade_id": record.trade_id,
                "found": [
                    {"id": str(row.get("id", "")), "size": str(row.get("size", ""))}
                    for row in stale
                ],
                "note": "익절을 걸기 전에 남아 있던 줄이는 주문이다 — 거둔다",
            },
        )
        for row in stale:
            with contextlib.suppress(Exception):
                await self._orders.cancel_order(str(row.get("id", "")))

    async def _arm(self, record: TradeRecord, filled: int) -> None:
        """열린 포지션에 **손절과 익절을 건다** — 어떻게 샀는지와 무관하다.

        Args:
            record: 원장 기록.
            filled: 실제로 열린 계약 수.

        Note:
            🔴 **진입 경로에서 떼어냈다** (2026-08-20 사고 ⓐ). 예전에는 이 일이 시장가
            전송 함수 안에 붙어 있어서, 지정가로 산 매매는 보호를 받으려면 **시장가
            주문을 또 내는 수밖에** 없었다. 실제로 그렇게 돌았다.

            ⇒ 보호는 *"포지션이 있다"* 에만 딸린 일이다. 그 자리를 따로 만든다.
        """
        await self._guard_stop()

        if self._shared:
            # ⭐ T320 몫 모드는 지정가 익절을 안 건다. 몫 다리는 전부 반익 없는 추세 타기(먼 목표)라
            #    걸 것이 없고(`share_mode_faults`), 목표 청산은 세션이 판정해 그 몫 크기만 시장가로
            #    닫는다(`_apply_exit_share`). 몫 크기를 모르는 지정가가 채워지면 다른 몫을 줄인다.
            # 🔴 T814 — 수축 숏 · MACD 처럼 **진짜 목표**가 있는 몫은 그 몫 크기로 지정가를 건다.
            await self._ensure_share_targets()
            return
        if filled <= 1:
            self._log.warning(
                "live_runner_too_small_to_ladder",
                payload={"trade_id": record.trade_id, "filled": filled},
            )
            return
        # 🔴 **한 다리가 실패해도 나머지는 건다** (사용자 요구 2026-08-18).
        #    예전에는 첫 다리에서 예외가 나면 둘째 다리를 시도조차 안 했다 — 실제로
        #    밤새 그랬다(호가 자릿수 거절). 그리고 **다시 걸지도 않았다.**
        #
        # ⚠️ 익절 실패는 손절 실패와 **위험도가 다르다.** 익절이 없으면 이익을 놓칠
        #    뿐이고 포지션은 손절이 지킨다. 그래서 여기서는 던지지 않고 **다시 건다.**
        #
        # ⭐ **두 다리를 동시에 보낸다** (T20 ⑤). 서로 독립인데 순차라 왕복이 두 번
        #   쌓였다 — 거래소 왕복 중앙 35.2ms 이므로 그만큼 줄어든다.
        #
        # ⚠️ `return_exceptions=True` 라야 한 다리가 터져도 나머지 결과를 받는다.
        #   그것이 위 "한 다리가 실패해도 나머지는 건다" 를 지키는 방법이다.
        missing: list[int] = []
        await self._clear_reduce(record)
        legs = list(take_profit_orders(record, self.instrument, filled, run=self._run_key))
        done = await asyncio.gather(
            *(self._orders.submit_order(order) for order in legs), return_exceptions=True
        )
        for leg, (order, got) in enumerate(zip(legs, done, strict=True)):
            try:
                if isinstance(got, BaseException):
                    raise got
                sent = got
                self.orders += 1
            except Exception as exc:
                missing.append(leg)
                await self._note_order(
                    record.trade_id,
                    role=f"익절{leg + 1}",
                    status="rejected",
                    price=order.price,
                    error=str(exc)[:180],
                )
                self.failures += 1
                self.last_error = f"익절 {leg + 1}단 실패: {exc}"[:200]
                self._log.error(
                    "live_runner_take_profit_failed",
                    payload={
                        "trade_id": record.trade_id,
                        "leg": leg,
                        "error": str(exc)[:200],
                        "note": "다음 걸음에 다시 건다 — 포지션은 손절이 지킨다",
                    },
                )
            else:
                await self._note_order(
                    record.trade_id,
                    role=f"익절{leg + 1}",
                    status=sent.status.value,
                    order_id=str(sent.broker_order_id or ""),
                    price=order.price,
                )
        if missing:
            # 🔴 다음 걸음이 다시 시도하도록 표시한다. 안 남기면 **영영 안 걸린다** —
            #    `_sent` 가 이미 이 매매를 보냈다고 기억하기 때문이다.
            self._ladder_pending[record.trade_id] = filled
        else:
            self._ladder_pending.pop(record.trade_id, None)

    async def _retry_ladders(self) -> None:
        """못 건 익절을 **다시 건다** — 매 걸음.

        Note:
            🔴 익절이 거절되면 포지션은 열려 있는데 이익 실현 주문이 없다. 손절은 있으니
            무방비는 아니지만, **목표에 닿아도 아무 일이 안 일어난다.**

            ⚠️ 이미 걸린 다리를 또 걸지 않는다 — 거래소에 물어 확인하고, 없는 것만 건다.
            멱등키가 같으므로 중복은 거래소도 막지만, 그 실패는 로그를 더럽힌다.
        """
        if not self._ladder_pending:
            return
        # 🔴 T831 — 설명대로 **거래소에 먼저 묻는다**. 예전에는 묻지 않고 두 다리를 다 다시 내서, 한
        #    다리만 실패해도 걸려 있던 1 차 익절이 하나 더 걸릴 수 있었다(전량이 1 차가에서 나감).
        #    걸려 있거나 이미 체결된 다리(같은 이름)는 건너뛴다. 못 읽으면 이번엔 안 건다 —
        #    포지션은 손절이 지키고 다음 걸음이 다시 본다.
        try:
            placed = await self._ladder_texts()
        except Exception as exc:
            self._log.warning("live_ladder_lookup_failed", payload={"error": str(exc)[:140]})
            return
        for trade_id, filled in list(self._ladder_pending.items()):
            record = next(
                (item for item in self._session.ledger.records if item.trade_id == trade_id),
                None,
            )
            if record is None or record.outcome is not Outcome.OPEN:
                # 이미 끝난 매매다 — 걸 이유가 없다.
                self._ladder_pending.pop(trade_id, None)
                continue
            done = True
            for leg, order in enumerate(
                take_profit_orders(record, self.instrument, filled, run=self._run_key)
            ):
                if placed is not None and gate_text(order.idempotency_key) in placed:
                    continue  # 이미 걸려 있거나 체결됐다
                try:
                    await self._orders.submit_order(order)
                    self.orders += 1
                    self._log.info(
                        "live_runner_take_profit_recovered",
                        payload={"trade_id": trade_id, "leg": leg},
                    )
                except Exception as exc:
                    done = False
                    self._log.warning(
                        "live_runner_take_profit_retry_failed",
                        payload={"trade_id": trade_id, "leg": leg, "error": str(exc)[:160]},
                    )
            if done:
                self._ladder_pending.pop(trade_id, None)

    async def _ladder_texts(self) -> set[str] | None:
        """걸려 있거나 체결 완료된 주문 이름들 — 익절 다리를 다시 걸기 전 확인 (T831).

        Returns:
            이름 집합. 어댑터가 목록을 말하지 못하면 None(예전처럼 묻지 않고 건다).

        Raises:
            Exception: 목록을 읽다 실패했을 때 — 부르는 쪽은 이번엔 안 건다.
        """
        if not isinstance(self._orders, OrdersAware):
            return None
        texts = {
            str(row.get("text", "")) for row in await self._orders.open_orders(self.instrument)
        }
        if hasattr(self._orders, "recent_orders"):
            for row in cast(
                "list[dict[str, str]]",
                await self._orders.recent_orders(self.instrument),  # type: ignore[attr-defined]
            ):
                if str(row.get("finish_as", "")) == "filled":
                    texts.add(str(row.get("text", "")))
        return texts - {""}


def step_stats_of(values: Sequence[float]) -> dict[str, float | int]:
    """걸음 소요(ms) 표본의 요약 (T265 눈금).

    Args:
        values: 최근 걸음의 ms.

    Returns:
        `{n, last_ms, p50_ms, max_ms}` — 비면 전부 0. 값은 소수 첫째 자리.

    Note:
        평균은 안 낸다 — 한 번 1.4초 걸린 걸음이 평균을 끌어올려 "늘 느린가" 를 못 가른다.
        p50 이 평소, max 가 최악이다.
    """
    if not values:
        return {"n": 0, "last_ms": 0.0, "p50_ms": 0.0, "max_ms": 0.0}
    ordered = sorted(values)
    return {
        "n": len(values),
        "last_ms": round(values[-1], 1),
        "p50_ms": round(ordered[len(ordered) // 2], 1),
        "max_ms": round(ordered[-1], 1),
    }


def liq_findings(
    held: TradeRecord, exchange_liq: Decimal, *, share: bool = False
) -> list[dict[str, str]]:
    """거래소 청산가 대 손절 — 손절이 청산보다 안쪽인가 (감사 ⑨ · 2026-08-30 · T320 몫마다).

    Args:
        held: 보유 기록(몫 모드면 몫 하나).
        exchange_liq: 거래소가 계산한 청산가(합친 포지션).
        share: 몫 모드인가 — 참이면 발견 문장 앞에 몫 id 를 붙인다.

    Returns:
        `liq_inside_stop`(error) · `stop_near_liquidation`(warn) 발견. 없으면 빈 목록.

    Note:
        β 의 전제는 "손절이 청산보다 안쪽" 이다. 거래소 청산가가 손절보다 안쪽이면 손절은 장식이고
        청산이 먼저 온다. 여유가 청산 거리의 80% 를 넘으면 갭 한 번에 뒤집힌다.
    """
    if held.entry <= 0 or exchange_liq <= 0:
        return []
    head = f"몫 {held.trade_id} — " if share else ""
    long = held.direction is Direction.LONG
    stop_room = abs(held.entry - held.planned_stop) / held.entry
    liq_room = abs(held.entry - exchange_liq) / held.entry
    if (exchange_liq >= held.planned_stop) if long else (exchange_liq <= held.planned_stop):
        return [
            {
                "code": "liq_inside_stop",
                "level": "error",
                "detail": (
                    f"{head}거래소 청산가 {exchange_liq} 가 손절 {held.planned_stop} 보다 "
                    f"**안쪽**이다 (청산 {liq_room * 100:.2f}% / 손절 "
                    f"{stop_room * 100:.2f}%) — 손절이 장식이고 청산이 먼저 온다. "
                    f"배율을 낮추거나 β 를 조여야 한다"
                ),
            }
        ]
    if liq_room > 0 and stop_room / liq_room > Decimal("0.8"):
        return [
            {
                "code": "stop_near_liquidation",
                "level": "warn",
                "detail": (
                    f"{head}손절이 청산거리의 {stop_room / liq_room * 100:.0f}% 지점이다 "
                    f"(청산 {liq_room * 100:.2f}% / 손절 {stop_room * 100:.2f}%) "
                    f"— 여유가 얇다. 갭 한 번이면 청산이 먼저다"
                ),
            }
        ]
    return []


def funding_weight(record: TradeRecord, at: datetime) -> int:
    """정산 시각에 이 몫이 든 계약 수 — 펀딩을 몫에 나누는 무게 (T320 P5).

    Args:
        record: 몫 기록.
        at: 정산 시각.

    Returns:
        진입 계약 - 반익 절반(반익이 그 전이면) - 그 전에 판 잠그기 계약 + 불타기(그 전이면).
        모르면 0.
    """
    if record.contracts <= 0:
        return 0
    base = record.contracts
    if record.half_at is not None and record.half_at < at:
        base -= record.contracts // 2
    base -= sum(part.contracts for part in record.locks if part.at < at)
    add = record.add_contracts if record.add_at is not None and record.add_at < at else 0
    return max(0, base) + add


def _half_closed(record: TradeRecord) -> int:
    """반익 · 잠그기로 거래소에서 판 처음 계약 수 (T1060).

    Args:
        record: 몫 기록.

    Returns:
        반익이면 `계약 // 2` + 잠그기 줄마다 실제로 판 계약(아직이면 0).
    """
    half = record.contracts // 2 if record.half_at is not None else 0
    return half + record.locked_contracts


def _lock_pending(part: LockPart) -> bool:
    """아직 거래소에서 안 판(건너뛰지도 않은) 잠그기 줄인가."""
    return part.contracts <= 0 and part.skipped is None


def _with_part(record: TradeRecord, index: int, **changes: Any) -> TradeRecord:
    """잠그기 줄 하나만 바꾼 사본."""
    parts = list(record.locks)
    parts[index] = dc_replace(parts[index], **changes)
    return dc_replace(record, locks=tuple(parts))


def share_traded_notional(record: TradeRecord, multiplier: Decimal) -> Decimal:
    """몫이 거래한 명목 — 진입 + 불타기 + 청산 (T320 P5 · 생애 수수료를 나누는 무게).

    Args:
        record: 닫힌 몫 기록.
        multiplier: 계약 승수.

    Returns:
        USDT 명목. 계약 수나 청산가를 모르면 0.
    """
    if record.contracts <= 0 or record.exit_price is None:
        return Decimal(0)
    held = Decimal(record.contracts) + Decimal(record.add_contracts)
    bought = Decimal(record.contracts) * record.entry + Decimal(record.add_contracts) * (
        record.add_fill or record.entry
    )
    return (bought + held * record.exit_price) * multiplier


def share_mode_faults(session: Session) -> list[str]:
    """몫 모드(T320 P3) 러너가 **못 옮기는** 선언 — 하나라도 있으면 그 판을 몫 모드로 돌리지 않는다.

    Args:
        session: 몫 나눠 쓰기(`share_same_side`) 다리가 실린 세션.

    Returns:
        막는 사유들(빈 목록이면 돌려도 된다).

    Note:
        몫 모드 러너는 시장가 진입 · 몫 손절(크기 · 키) · 세션발 청산의 몫 크기 시장가 · 몫 불타기만
        옮긴다. 아래는 **거래소 포지션 전체**를 겨누는 길이라 몫과 섞이면 다른 몫을 줄이거나 닫는다:

        - 지정가 진입(`limit_entry`) — 우편함 체결이 몫 계약 수를 안 남긴다.
        - 메이커 청산(`maker_exit_bars`) — 체결 확인이 포지션 0 을 본다.
        - 재레버(`relever`) — 목표 계약이 전량 기준이다.
        - 반익(`full_ride` 아님) — 반익 주문이 전량의 반을 덜어낸다.

        ⭐ 지금 몫 다리(돌파 롱 · 일봉 채널)는 전부 해당이 없다 — 막는 것은 나중에 실릴 다리다.
    """
    faults: list[str] = []
    if getattr(session, "limit_entry", False):
        faults.append("지정가 진입(limit_entry)")
    for book in session.playbooks:
        name = book.attribution
        if book.maker_exit_bars > 0:
            faults.append(f"{name}: 메이커 청산(maker_exit_bars)")
        if book.relever:
            faults.append(f"{name}: 재레버(relever)")
        if not book.full_ride:
            faults.append(f"{name}: 반익(full_ride 아님)")
    return faults


def open_seconds(calendar: MarketCalendar | None, market: Market, now: datetime) -> float | None:
    """지금 정규장이 열린 지 몇 초인가 (T259 2차 · 축 동결 감사의 자).

    Args:
        calendar: 마켓 캘린더. None 이면 모른다.
        market: 시장.
        now: 지금(UTC).

    Returns:
        열려 있으면 개장 뒤 지난 초(0 이상). 닫혀 있거나 판정 불가면 0. 달력이 없거나 24시간
        장(코인)이면 None — 옛 기준(마지막 봉 나이)을 그대로 쓴다.
    """
    if calendar is None:
        return None
    try:
        hours = calendar.hours_for(market)
    except SessionConfigError:
        return None
    if hours.always_open or hours.regular is None:
        return None
    state, _why = calendar.tradability(market, now)
    if state is not Tradability.OPEN:
        return 0.0
    local = calendar.local(market, now)
    start = local.replace(
        hour=hours.regular.start.hour, minute=hours.regular.start.minute, second=0, microsecond=0
    )
    return max(0.0, (local - start).total_seconds())


def unsent_open_findings(trade_ids: Iterable[str]) -> list[dict[str, str]]:
    """감사 항목 `unsent_open` — 되살아난 보유 기록인데 거래소에 흔적이 없는 매매들 (T254 ③).

    Args:
        trade_ids: 그런 기록의 id 들.

    Returns:
        `{code, level, detail}` 목록 — 비어 있으면 빈 목록. 순서는 id 정렬.
    """
    return [
        {
            "code": "unsent_open",
            "level": "error",
            "detail": (
                f"{trade_id[:8]} 원장은 보유중인데 거래소에 포지션도 체결 조각도 없다 — "
                "주문이 나가기 전에 재시작된 기록이다. 재전송하지 않는다: 원장을 닫거나 손으로 낸다"
            ),
        }
        for trade_id in sorted(trade_ids)
    ]


def panic_unknown_findings(trade_ids: Iterable[str]) -> list[dict[str, str]]:
    """감사 항목 `panic_share_unknown` — 닫아야 하는데 계약 수를 몰라 못 던진 몫들 (T826).

    Args:
        trade_ids: 그런 몫의 id 들(원장에서 아직 열려 있는 것만 넘긴다).

    Returns:
        `{code, level, detail}` 목록 — 비어 있으면 빈 목록. 순서는 id 정렬.

    Note:
        사용자 결정 2026-11-10: 거래소 포지션 크기로 대신 던지지 않는다 — 같은 방향 포지션은
        한 줄로 합쳐져 있어 남의 몫까지 닫는다. 대신 사람이 볼 때까지 경보를 남긴다.
    """
    return [
        {
            "code": "panic_share_unknown",
            "level": "error",
            "detail": (
                f"{trade_id[:8]} 닫아야 하는 몫인데 계약 수를 몰라 시장가로 못 던졌다 — "
                "추정해 던지지 않는다(남의 몫을 닫는다): 거래소에서 이 몫을 손으로 닫는다"
            ),
        }
        for trade_id in sorted(trade_ids)
    ]


async def build_live_feed(
    quotes: QuoteAdapter,
    instrument: Instrument,
    frames: Sequence[Timeframe],
    entry: Timeframe,
    *,
    bars: int = SEED_BARS,
) -> LiveFeed:
    """REST 로 시드를 받아 라이브 급전을 만든다.

    Args:
        quotes: 공개 조회 어댑터.
        instrument: 대상 종목.
        frames: 필요한 시간축들 (멀티 TF 판정용).
        entry: 진입 시간축.
        bars: 시간축마다 받을 봉 수.

    Returns:
        시드가 채워진 급전.

    Note:
        🔴 **시간축마다 자기 길이로 받는다.** 같은 시각 범위로 받으면 1d 는 몇 봉밖에
        안 들어오고, 그 상태의 상위 TF 추세는 판정이 안 된다.

        ⚠️ 마지막 봉은 **진행 중일 수 있다.** REST 도 미마감 봉을 준다 — 시드에서 빼면
        웹소켓이 그 봉을 다시 줄 때 채워지고, 안 빼면 미마감 값이 확정으로 남는다.
        그래서 **마지막 봉을 버린다.**
    """
    now = datetime.now(UTC)
    seed: dict[Timeframe, Sequence[object]] = {}
    for frame in frames:
        span = timedelta(seconds=interval_seconds(frame))
        rows = await quotes.get_candles(instrument, frame, now - span * bars, now)
        # ⛔ 진행 중 봉을 버린다 — 미마감 값이 확정으로 남으면 안 된다. 시각으로 가린다(T372):
        #    마지막 봉이 이미 닫힌 봉이면(거래소가 새 봉을 아직 안 열었다) 그것은 남긴다.
        seed[frame] = closed_rows(rows, frame, now)
    # ⭐ T313 — 판정 창 = 시드 길이(연구 · 재현의 800봉 창과 같다) · 급전이 안 자란다
    return LiveFeed(cast("dict[Timeframe, Sequence[object]]", seed), entry, window=bars)  # type: ignore[arg-type]


def decision_frames(
    entries: Iterable[Timeframe], *, step: Timeframe, extra: Iterable[Timeframe] = ()
) -> tuple[Timeframe, ...]:
    """판정이 읽는 시간축 — 이것만 시드하고 늘 데운다 (T313 · 2026-09-26).

    Args:
        entries: 판의 매매법들의 진입 축.
        step: 세션 걸음 축(`STEP_FRAME`).
        extra: 더 넣을 축 — 룰 방아쇠 축 · 셋업 없는 판의 방아쇠 축.

    Returns:
        걸음 · 진입 · 진입 **한 칸 위**(주 추세 — `major_trend` 가 `TF_LADDER` 에서
        읽는다) · 1d · 방아쇠. 짧은 축부터.

    Note:
        🔴 그 밖의 축(10s · 30s · 1m · 15m · 30m 등)은 **화면용**이다 — 진입 축보다 잘은
        축은 추세를 안 재고(`TF_RANK`) 셋업 · 충돌 · 국면은 진입 축과 한 칸 위만 읽는다.
        웹소켓 판이 9개 축을 다 시드해 판 40개가 약 28.8만 봉(api 메모리의 대부분)을 쥐고
        있었다. 보기용 축은 볼 때 싣는다(`LiveRunner`).
    """
    wanted = {step, Timeframe.D1, *entries, *extra}
    for entry in list(wanted & set(entries)):
        if entry in TF_LADDER:
            above = TF_LADDER.index(entry) + 1
            if above < len(TF_LADDER):
                wanted.add(TF_LADDER[above])
    return tuple(sorted(wanted, key=interval_seconds))


async def seed_within_budget(
    quotes: QuoteAdapter,
    instrument: Instrument,
    frames: Sequence[Timeframe],
    entry: Timeframe,
    *,
    cap: int,
    counter: object | None = None,
    bars: int = SEED_BARS,
) -> tuple[LiveFeed, int | None]:
    """시드를 받되 **브로커 요청 수를 세고 상한을 건다** (T253).

    Args:
        quotes: 조회 어댑터 (DB 캐시가 감싼 것이어도 된다).
        instrument: 대상 종목.
        frames: 필요한 시간축들.
        entry: 진입 시간축.
        cap: 판 시작 한 번의 요청 상한. 0 이면 무제한.
        counter: 요청을 세는 쪽 — 캐시가 감싸고 있으면 그 **안쪽** 어댑터. None 이면 `quotes`.
        bars: 시간축마다 받을 봉 수.

    Returns:
        (급전, 쓴 요청 수). 세지 못하는 어댑터(웹소켓 거래소)면 요청 수는 None.

    Raises:
        RequestBudgetExceededError: 상한을 넘었다 — 잡는 쪽이 사람에게 말한다(규칙 #8).

    Note:
        실측(2026-09-09): 선언 4h 주식 판 하나가 2분에 454요청 → 데모 API 재시작. 그 뒤로
        `custom` 은 차트 축(1h · 58요청)을 쓰지만 셋업 있는 매매법은 선언 축 그대로라,
        이 눈금과 상한이 없으면 같은 사고가 다시 난다. 요청 수는 로그 한 줄
        (`run_start_requests`)로 남는다 — T253 DoD.
    """
    meter = counter if counter is not None else quotes
    counting = meter if isinstance(meter, RequestCounting) else None
    before = counting.requests if counting is not None else 0
    # 상한이 0(무제한)이어도 블록은 연다 — 눈금(`budget_used`)이 있어야 로그가 값을 남긴다.
    guard = counting.budget(cap) if counting is not None else contextlib.nullcontext()
    # ⭐ 실패해도 눈금을 남긴다 (2026-09-11). 상한을 넘으면 예외가 이 줄 **앞에서** 나가
    #    "얼마나 썼나" 가 로그에 없었다 — 사람은 503 만 보고 어느 축이 비쌌는지 모른다.
    #    T253 의 DoD 는 눈금이지 성공 로그가 아니다.
    used: int | None = None
    try:
        with guard:
            try:
                feed = await build_live_feed(quotes, instrument, frames, entry, bars=bars)
            finally:
                # 눈금은 **블록을 나가기 전에** 읽는다 — 나가면 예산이 풀려 None 이 된다.
                used = counting.budget_used if counting is not None else None
    finally:
        _logger.info(
            "run_start_requests",
            payload={
                "symbol": instrument.symbol,
                "market": instrument.market.value,
                "frames": [f.value for f in frames],
                "bars": bars,
                # 이 판이 쓴 수 / 그동안 프로세스 전체가 쓴 수 — 둘이 크게 벌어지면 배경 작업이
                # 같이 돌던 것이고, 상한에 걸린 쪽은 앞의 수다.
                "requests": used,
                "process_requests": (counting.requests - before) if counting is not None else None,
                "cap": cap,
            },
        )
    return feed, used


def attach(session: Session, feed: LiveFeed) -> None:
    """세션에 라이브 급전을 붙인다.

    Args:
        session: 세션.
        feed: 라이브 급전.

    Note:
        ✅ **cast 가 없어졌다** (2026-08-17). `LiveFeed` 가 `seal` 을 갖게 되어
        `Session.feed` 주석을 `Feed` 프로토콜로 넓힐 수 있었다 (`feed_protocol.py`).

        ⚠️ 함수를 남겨 두는 이유는 **같은 객체를 쓰라는 것**을 한 곳에서 강제하기
        위해서다. 러너가 밀어 넣은 봉을 세션이 못 보면 예외 없이 아무 일도 안 일어난다 —
        `LiveRunner` 생성자가 그것을 확인한다.
    """
    session.feed = feed


async def wait_cancelled(task: asyncio.Task[None]) -> None:
    """러너를 정리한다.

    Args:
        task: `run()` 을 도는 태스크.

    Note:
        ⚠️ 라이브는 스스로 끝나지 않으므로 **취소가 정상 종료 경로**다. `CancelledError`
        를 오류로 적으면 매번 종료가 실패로 보인다.
    """
    task.cancel()
    try:
        await task
    except asyncio.CancelledError:
        _logger.info("live_runner_stopped", payload={"reason": "cancelled"})
