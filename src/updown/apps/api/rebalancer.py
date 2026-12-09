"""리밸런싱 펀드 API (T61 M1) — 바스켓을 하나의 능동형 인덱스로 굴린다.

## 무엇을 하나
- **생성**: 바스켓 종목마다 `_live_start` 로 **이미 검증된 라이브 세션**을 띄우고, 각 세션을
  `SessionBridge` 로 감싸 `Coordinator` 에 묶는다. 펀드 = 세션 핸들 집합 하나.
- **틱**: 각 세션 평가금액을 모아 목표 예산을 다시 나눠 각 세션 `margin_budget` 을 갱신한다
  (다음 진입에 적용). **주문은 안 낸다** — 세션의 러너가 자기 신호로 매매한다 (설계 B).
- **입출금**: `CashFlow` 로 흡수하고 즉시 재분배. TWR 로 성과를 입출금과 분리해 잰다.

## ⛔ 별도 취급 (T61)
이건 RUN 이 아니다. 자기 저장소(`FUNDS`)에 있고, 개별 세션은 펀드가 **소유**한다.

## ⚠️ 검증 상태
순수 코어(allocation·TWR·engine·coordinator·adapter)는 테스트 완료. 이 API 층은 **testnet
페이퍼로 백테스트(B)↔실제 일치**를 확인하기 전에는 실사용 금지 — 자동 4h 루프는 그 확인 뒤에 켠다.
"""

# 이 조립 지점은 walkforward 의 세션 생성·정리 내부 함수를 의도적으로 재사용한다.
# pyright: reportPrivateUsage=false
from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import time
from collections.abc import AsyncGenerator, Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, date, datetime, timedelta
from decimal import ROUND_DOWN, Decimal
from functools import partial
from pathlib import Path
from typing import Annotated, Any, cast
from uuid import uuid4

import yaml
from fastapi import APIRouter, Body, HTTPException, Request
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from updown.analysis.playbook import db_source as playbook_db_source
from updown.analysis.playbook.select import default_playbook, load_playbooks
from updown.analysis.playbook.types import BreadthCap, DrawdownBrake, Playbook
from updown.apps.api.admin import instrument_of
from updown.apps.api.auth import Cap, require_market_trade, require_playbook_trade
from updown.apps.api.preview import preview_of, touch
from updown.apps.api.walkforward import (
    LIVE_RUNNERS,
    ON_TRADE_CLOSED,
    REPLACING,
    SESSIONS,
    FundRoom,
    PlannedStart,
    StartBlock,
    _check_admin_pw,
    _close_live_position,
    _drop_one,
    _live_start,
    budget_facts,
    leg_label,
    run_margins,
    run_store,
    settings_store,
    start_blockers,
    start_books,
)
from updown.common.cache import TtlCache
from updown.common.domain.capabilities import capabilities_of
from updown.common.domain.instrument import Market, MarketGroup, Timeframe
from updown.common.domain.session import load_calendar
from updown.common.logging.setup import get_logger
from updown.decision.allocation import Basket, BasketError, BasketMember, as_members, rank_members
from updown.decision.universe import DEFAULT_CONFIG_PATH as DEFAULT_UNIVERSE_CONFIG
from updown.decision.universe import load_universe_config, quarter_start
from updown.execution.gateway import engine_order_adapter
from updown.marketdata.ingest.timeframes import interval
from updown.marketdata.provider import MarketDataProvider, gate_universe_facts
from updown.orchestration import leg_engines
from updown.orchestration.leg_ledger import EngineLedger
from updown.orchestration.rebalancer import (
    Coordinator,
    PositionPort,
    RebalanceEngine,
    SessionBridge,
    SlotGate,
)
from updown.orchestration.rebalancer.anchor import (
    MODE_ACCOUNT,
    Anchored,
    AnchorState,
    anchored,
    dnw_since,
    initial_state,
    manual_flow,
    names_needed,
    outside_since,
    rows_reach,
)
from updown.orchestration.rebalancer.announce_job import AnnouncementStore
from updown.orchestration.rebalancer.coordinator import (
    TickReport,
    brake_key,
    restored_brake_key,
)
from updown.orchestration.rebalancer.legs import (
    FundLeg,
    LegError,
    brake_view,
    declared_legs,
    isolated_attributions,
    member_leverage,
    member_playbook,
    new_member_legs,
    redeclared_legs,
    refresh_legs,
)
from updown.orchestration.rebalancer.memory import FundMemory
from updown.orchestration.rebalancer.rotation import (
    DROP,
    KEEP,
    NARROW,
    RESPAWN,
    SPAWN,
    WIND_DOWN,
    RotationConfig,
    load_rotation_config,
    plan_rotation,
)
from updown.orchestration.rebalancer.universe_job import UniverseSnapshotStore, legs_of_row
from updown.orchestration.rebalancer.wiring import wire_legs
from updown.orchestration.walkforward.ledger import Outcome, TradeRecord
from updown.portfolio.performance import CashFlow, TwrLedger

router = APIRouter(prefix="/rebalancer", tags=["rebalancer"])


@dataclass(slots=True)
class Fund:
    """능동형 인덱스 하나 — 조정자 + 소유한 세션 핸들들.

    Attributes:
        fund_id: 펀드 식별자.
        label: 화면 이름.
        coordinator: 배분+성과 조정자.
        handles: `{종목: 세션 handle}` — 펀드가 소유한 라이브 세션들.
        leverage: 세션 레버리지 (롱 기준 — 숏은 short_size_mult 로 축소).
        playbook: 각 세션이 도는 전략 (기본 = `recommended: true` 플레이북).
    """

    fund_id: str
    label: str
    coordinator: Coordinator
    handles: dict[str, str]
    leverage: Decimal
    playbook: str
    market: str = "GATE"
    weight_mode: str = "static"
    """비중 방식 — "static"(기존 · 저장 비중 고정) | "rank60"(일봉 N일 수익 랭크 · 일 1회 갱신).

    기본은 static — 기존 펀드는 한 톨도 안 바뀐다 (T201 배선 원칙).
    """
    alt_leverage: Decimal | None = None
    """코어(BTC·ETH) 밖 종목의 배율 오버라이드 (2.0.0 A5 = 5). None = 전 종목 `leverage`."""
    slots: int = 0
    """P3 자리 수(T279 83차). 양수면 `weight_mode: slots` — 예산 = 총자본 ÷ slots ·
    진입 문이 상한을 건다."""
    halt_after_stops: int = 0
    """P3 같은 날 연속 손절 정지 문턱(§24 · 2). 0 = 없음."""
    notional_cap: Decimal | None = None
    """총 명목 상한(자본 배수 · 93차 V2 = 2). None = 없음."""
    notional_fit: bool = False
    """상한에 걸리면 **남은 여유만큼 줄여서** 진입한다 (T286 · A 구성). False = 통째로 건너뛴다."""
    drawdown_brake: DrawdownBrake | None = None
    """낙폭 브레이크 — 고점 대비 `at` 이상 빠져 있으면 신규 진입 크기를 `scale` 배로 (T286).

    낙폭의 출처는 **펀드 장부의 TWR 지수**(`engine.ledger.drawdown_pct`)다 — 이미 저장·복원되고
    입출금 중립이라(입금이 낙폭을 메우지 않는다) T286 의 "정할 것 ②" 가 여기서 해결된다.
    입출금이 없는 백테스트에서는 실현 잔고 낙폭과 **같은 값**이라 143~145차 측정과 같은 자다.
    """
    breadth_cap: BreadthCap | None = None
    """조건부 총 명목 상한 — 폭 ≥ `min` 일 때만 상한을 `cap` 으로 (T289). None = 늘 `notional_cap`.

    폭은 문이 멤버 세션들의 `band_breaks` 를 합해 센다 — 돌아볼 봉 수·축은 `_attach_gate` 가 심는다.
    """
    legs: tuple[FundLeg, ...] = ()
    """**다리** (T291 · 이종 합성 매매법) — 비어 있으면 지금까지의 펀드(문 하나 · 매매법 하나).

    있으면 다리마다 자기 문(자리·상한·브레이크·폭)·자기 종목·자기 배율로 돈다. 그때 위의
    `halt_after_stops`·`notional_cap`·`notional_fit`·`drawdown_brake`·`breadth_cap` 은 **안 쓰인다**
    (다리 것이 쓰인다) — `slots` 만 멤버 예산(`총자본 ÷ 자리`)에 쓰인다.
    """
    legs_revision: int = 0
    """저장본 다리의 개정 번호 (411차) — 묶음 선언의 `legs_revision` 이 이보다 크면 되살릴 때 다리
    계좌 층 값을 선언에서 다시 읽는다(`_refresh_stored_legs`). 옛 저장본은 0 이다."""
    anchor: AnchorState | None = None
    """자동 앵커 상태 (T285) — 첫 틱에서 잡히고 펀드 파일에 저장된다. None = 아직 앵커 전."""
    anchor_skipped: str | None = None
    """마지막 틱에서 앵커를 못 한 이유(다른 펀드·단독 판·계좌 못 읽음).

    None = 앵커됨. 화면에 그대로 보여 준다.
    """
    universe: str | None = None
    """분기 우주 프로필(T758) — None 이면 고정 바구니 펀드(지금까지와 같다)."""
    universe_quarter: str | None = None
    """지금 멤버가 따르는 스냅샷 분기(`2026-10-01`) — 새 분기 스냅샷이 오면 교체한다."""
    entry_legs: dict[str, tuple[str, ...]] = field(default_factory=dict[str, tuple[str, ...]])
    """`{종목: 신규 진입을 허용할 다리 id}`(T758 · 세션 `entry_legs`) — 우주 펀드만.

    저장 · 복원 때 세션에 다시 건다.
    """
    absent: dict[str, dict[str, Any]] = field(default_factory=dict[str, dict[str, Any]])
    """`{종목: {weight, seed?, mark?, leg_mark?, entry?}}` — 복원 때 **판이 못 뜬 멤버** (T852 F1).

    🔴 못 뜬 것은 일시적인 일(조회 실패 · 같은 종목 판이 아직 안 살아남)인데, 예전에는 그 종목을
    바스켓에서 빼고 그 구성을 저장해 **영구 편집**이 됐다 — 다음 재기동에도 안 돌아오고, 그 사이
    감시견이 되살린 판은 "펀드 종목이 아니다" 로 읽혀 문 없는 단독 판이 됐다. 여기 적어 두고
    저장할 때 바스켓 · 몫 · 정산 mark 에 도로 넣는다(`_fund_data`) — 파일은 온전한 구성을 지킨다.
    판이 돌아오면 `rebind_member` 가 다시 묶고 지운다. 도는 동안의 배분에는 안 들어간다.
    """
    engines: dict[str, Any] = field(default_factory=dict[str, Any])
    """`{종목: 엔진}` — 세션 대신 외부 엔진이 도는 다리의 종목(`FundLeg.engine` · `leg_engines`).

    엔진은 조정자 포트로도 끼어 실현이 총자본에 든다. 펀드 파일에는 안 적는다 — 엔진이 자기
    상태 파일(`ENGINES_ROOT`)을 들고, 되살릴 때 다리 선언으로 다시 띄운다.
    """


FUNDS: dict[str, Fund] = {}
"""펀드 저장소 — RUN(SESSIONS)과 **분리**된 별도 원장 (T61 별도 취급)."""


def _fund_or_404(fund_id: str, *, pop: bool = False) -> Fund:
    """펀드를 찾는다 — 없으면 404. 라우터 7곳이 같은 세 줄을 적던 것을 모았다 (2026-09-06).

    Args:
        fund_id: 펀드 id.
        pop: 참이면 저장소에서 **빼면서** 돌려준다 (접기).

    Returns:
        펀드.

    Raises:
        HTTPException: 404 — 펀드가 없다.
    """
    fund = FUNDS.pop(fund_id, None) if pop else FUNDS.get(fund_id)
    if fund is None:
        raise HTTPException(404, f"{fund_id} 펀드가 없다")
    return fund


_FUND_LOCKS: dict[str, tuple[asyncio.AbstractEventLoop, asyncio.Lock]] = {}
"""펀드 id → (이벤트 루프, 락) — `_fund_lock` 이 만든다 (T563)."""


def _fund_lock(fund_id: str) -> asyncio.Lock:
    """그 펀드의 락 — 판 묶음 · 바스켓 · 계좌 층 · 장부를 바꾸는 일은 한 번에 하나다 (T563).

    Args:
        fund_id: 펀드 id.

    Returns:
        그 펀드의 `asyncio.Lock` (지금 이벤트 루프에 묶인 것).

    Note:
        🔴 전에는 락이 없어 화면 전환(`PUT /playbook`) · 바스켓 편집 · 재정렬 · 자동 대체(미룬 동안
        매시) · 틱이 같은 펀드에 겹칠 수 있었다 — `_switch_playbook` 두 벌이 같이 돌면 서로의 판을
        거두고 띄운다. 매매법 전환 · 바스켓 편집 · 재정렬 · 입출금 · 수동 틱 · 4h 틱 · 닫힘 앵커가
        이 락을 같이 쓴다. ⚠️ 다시 들어갈 수 없다 — 락 안에서 부르는 몸통(`_switch_playbook` ·
        `_tick`)은 락을 잡지 않는다. 루프가 바뀌면(시험) 새로 만든다 — 다른 루프에 묶인 락을
        기다리면 예외가 난다.
    """
    loop = asyncio.get_running_loop()
    found = _FUND_LOCKS.get(fund_id)
    if found is None or found[0] is not loop:
        found = (loop, asyncio.Lock())
        _FUND_LOCKS[fund_id] = found
    return found[1]


@contextlib.asynccontextmanager
async def _fund_locked(fund_id: str, *, pop: bool = False) -> AsyncGenerator[Fund]:
    """펀드 락을 잡고 그 펀드를 준다 — 기다리는 사이 접혔으면 404 (T563).

    Args:
        fund_id: 펀드 id.
        pop: 참이면 락 안에서 저장소에서 **빼면서** 준다(접기).

    Yields:
        펀드.

    Raises:
        HTTPException: 404 — 펀드가 없다(기다리기 전이든 뒤든).
    """
    _fund_or_404(fund_id)  # 없는 펀드는 기다리지 않는다
    async with _fund_lock(fund_id):
        yield _fund_or_404(fund_id, pop=pop)


_logger = logging.getLogger("rebalancer")
_events = get_logger("rebalancer.gate")
"""구조화 로그(`event_type` 으로 찾는다) — 운영 프로브가 서버 로그에서 읽는 줄은 이쪽으로 남긴다."""

CORE_SYMBOLS = ("BTC_USDT", "ETH_USDT", "BTCUSDT", "ETHUSDT")
"""코어 종목 — `alt_leverage` 오버라이드에서 제외 (GATE·BINANCE 두 표기)."""

RANK_WINDOW_DAYS = 60
"""rank60 모멘텀 창(일). 창 길이는 측정으로 정한다 — 값은 매매법 쪽 문서에."""


def _ensure_brake_key(coordinator: Coordinator, fund_id: str, key: str, why: str) -> None:
    """브레이크 원장의 매매법 열쇠를 맞춘다 — 다르면 로그를 남기고 **원장은 승계**한다 (T414).

    Args:
        coordinator: 펀드 조정자.
        fund_id: 로그용 펀드 id.
        key: 지금 매매법 열쇠(`brake_key`).
        why: 로그용 사유(`restore` · `switch`).

    Note:
        🔴 사용자 결정(2026-10-07 저녁 · T414 판 1002 · 1003): 매매법(또는 다리 개정)이 바뀌어도
        브레이크 고점 · 낙폭을 **물려받는다**. 연구에서 열쇠가 바뀔 때마다 고점을 지금 잔고로 내리면
        어떤 주기든 실현 MDD 27 → 35 ~ 45% · 효율 38.6 → 21 ~ 33 이었다 — 며칠마다
        매매법을 바꾸는 운영에선 리셋이 브레이크를 끄는 것과 같다. 옛 결정(2026-10-05 리셋)은
        그래서 뒤집었다.
        수동 매매 · 입출금은 원장에 애초에 안 들어간다(T387)고 두 결정이 모순되지 않는다.
        실제 잔고(펀드 원장)는 그대로다. 열쇠가 같으면 아무것도 안 바꾼다(재기동은 이어간다).
        `Coordinator.reset_brake` 는 남겨 두되 여기서는 부르지 않는다.
    """
    if coordinator.core_key == key:
        return
    old = coordinator.core
    _events.info(
        "fund_brake_inherited",
        payload={
            "fund_id": fund_id,
            "why": why,
            "from": coordinator.core_key,
            "to": key,
            "drawdown_pct": None if old is None else str(old.drawdown_pct),
            "note": "새 매매법 · 다리 개정 → 브레이크 원장(고점 · 낙폭) 승계 · 열쇠만 갱신 (T414)",
        },
    )
    coordinator.core_key = key


def _attach_gate(
    coordinator: Coordinator,
    slots: int,
    halt_after_stops: int,
    notional_cap: Decimal | None = None,
    *,
    notional_fit: bool = False,
    brake: DrawdownBrake | None = None,
    breadth: BreadthCap | None = None,
    leverage: Decimal | None = None,
    legs: Sequence[FundLeg] = (),
) -> None:
    """진입 문을 끼우고, **그 다음에** 멤버들의 신규 진입을 푼다 (T293).

    Args:
        coordinator: 펀드 조정자.
        slots: 동시 보유 상한. 0 = 없음.
        halt_after_stops: 같은 날 연속 손절 정지 문턱. 0 = 없음.
        notional_cap: 총 명목 상한(자본 배수). None = 없음.
        notional_fit: 상한에 걸릴 때 남은 여유만큼 줄여서 진입할지.
        brake: 낙폭 브레이크 선언.
        breadth: 조건부 총 명목 상한 선언.
        leverage: 펀드 선언 배율.
        legs: 다리들.

    Note:
        🔴 **순서가 곧 안전장치다.** 문을 끼우다 예외가 나면 아래 줄에 닿지 않으므로 멤버들은
        `fund_ready=False` 그대로 남는다 — *"문 없이 풀린 판"* 은 만들어지지 않는다.

        ⭐ 규칙이 하나도 없는 펀드(비중 배분 · 문 없음)도 여기서 풀린다. 그 펀드의 멤버도 원장
        격리(`wallet_start=0` · 몫 예산)는 펀드가 붙어야 생기므로, 기다리는 이유는 같다.
    """
    _wire_gate(
        coordinator,
        slots,
        halt_after_stops,
        notional_cap,
        notional_fit=notional_fit,
        brake=brake,
        breadth=breadth,
        leverage=leverage,
        legs=legs,
    )
    _release_members(coordinator)


def _release_members(coordinator: Coordinator) -> None:
    """펀드가 붙었다 — 멤버 세션의 `fund_ready` 를 참으로 되돌린다 (T293).

    Args:
        coordinator: 펀드 조정자. 그 포트의 세션들이 대상이다.

    Note:
        호출 시점에는 원장 격리(`_restore_one` · `_spawn_session`)와 문(`_wire_gate`)이 둘 다 끝나
        있다 — 이 함수를 부르는 자리는 `_attach_gate` 하나다.
    """
    freed: list[str] = []
    for symbol, port in coordinator.ports.items():
        if isinstance(port, SessionBridge) and not port.session.fund_ready:
            port.session.fund_ready = True
            freed.append(symbol)
    if freed:
        _events.info(
            "fund_members_released",
            payload={"members": sorted(freed), "note": "문·예산이 붙었다 — 신규 진입을 받는다"},
        )


def _wire_gate(
    coordinator: Coordinator,
    slots: int,
    halt_after_stops: int,
    notional_cap: Decimal | None = None,
    *,
    notional_fit: bool = False,
    brake: DrawdownBrake | None = None,
    breadth: BreadthCap | None = None,
    leverage: Decimal | None = None,
    legs: Sequence[FundLeg] = (),
) -> None:
    """P3 진입 문을 펀드의 모든 세션에 끼운다 (T279 83차 · 2026-09-18 · T286 으로 크기까지).

    Args:
        coordinator: 펀드 조정자 — 문은 **조정자의 포트 매핑을 그대로** 본다. 종목을 넣고 빼면
            같은 매핑이 바뀌므로 문도 따라간다.
        slots: 동시 보유 상한. 0 = 없음.
        halt_after_stops: 같은 날 연속 손절 정지 문턱. 0 = 없음.
        notional_cap: 총 명목 상한(자본 배수). None = 없음.
        notional_fit: 상한에 걸릴 때 남은 여유만큼 줄여서 진입할지 (T286).
        brake: 낙폭 브레이크 선언. None = 없음.
        breadth: 조건부 총 명목 상한 선언 (T289). None = 늘 `notional_cap`.
        leverage: 펀드 선언 배율 — 줄여서 진입의 **허용 하한**(1/4)을 여기서 만든다.
        legs: 다리들 (T291). 있으면 위 규칙 인자 대신 **다리마다 자기 문**을 세운다.

    Note:
        아무 규칙도 없으면 안 끼운다 — 기존 펀드(비중 배분)는 한 톨도 안 바뀐다. 종목을 나중에
        더하면 이 함수를 다시 불러 새 세션에도 같은 문을 준다(멱등).

        🔴 낙폭은 **조정자 장부에서 매번 읽는다**(람다) — 값을 복사해 두면 틱마다 갱신되는 낙폭이
        문에 반영되지 않아 브레이크가 첫 값에 얼어붙는다.
    """
    if legs:
        # ⭐ T291 — 다리마다 자기 문(배선은 `orchestration.rebalancer.wiring` · T309 ① 에서 꺼냄 —
        #    펀드 재현 도구가 같은 배선을 쓴다).
        # ⭐ 420차 · T387 — 브레이크 원장(자기 매매 실현만 · 뺀 다리 몫 제외)을 열고 그 낙폭을 준다.
        coordinator.isolate(isolated_attributions(legs))
        # ⭐ T1275 — 문은 조정자의 펀드 기억을 읽고 쓴다(다시 배선돼도 상태를 안 잃는다) · 열린 위험
        #    합 상한은 지금 총자본을 매번 읽는다(람다).
        wire_legs(
            coordinator.ports,
            legs,
            coordinator.brake_drawdown,
            coordinator.memory,
            lambda: coordinator.engine.balance,
        )
        return
    if slots <= 0 and halt_after_stops <= 0 and brake is None:
        return
    if brake is not None:
        # ⭐ T387 — 문 하나 펀드도 브레이크는 자기 매매 실현 원장을 본다(계좌 앵커 교정 몫 제외).
        coordinator.isolate(frozenset())
    ports = cast(dict[str, PositionPort], coordinator.ports)
    gate = SlotGate(
        ports=ports,
        slots=slots,
        halt_after_stops=halt_after_stops,
        notional_cap=notional_cap,
        notional_fit=notional_fit,
        min_grant=(Decimal(0) if leverage is None else leverage / Decimal(4)),
        drawdown=(None if brake is None else coordinator.brake_drawdown),
        brake_at=(Decimal(0) if brake is None else brake.at),
        brake_scale=(Decimal(1) if brake is None else brake.scale),
        breadth_min=(0 if breadth is None else breadth.min),
        breadth_cap=(None if breadth is None else breadth.cap),
    )
    for port in coordinator.ports.values():
        if isinstance(port, SessionBridge):
            port.session.entry_gate = gate
            # T289 — 폭을 셀 봉 수·축을 세션 다리에 심는다. 선언이 없으면 0 으로 **되돌린다**
            #   (매매법 전환으로 선언이 사라졌는데 다리가 계속 세면 꺼진 규칙의 흔적이 남는다).
            books = port.session.playbooks
            port.breadth_bars = 0 if breadth is None else breadth.bars
            port.breadth_frame = books[0].timeframe if breadth is not None and books else None


def _reattach_gate(fund: Fund) -> None:
    """펀드의 **지금 규칙**으로 문을 다시 끼운다 — 종목 추가·전략 전환 뒤 (멱등).

    Args:
        fund: 대상 펀드.

    Note:
        호출부가 인자를 하나씩 적던 것을 모았다 — T286 이 인자를 셋 더 늘리면서 두 곳 중 하나만
        고치면 **그 경로의 세션만 규칙 없이 도는** 조용한 실패가 된다(전략 전환 뒤 브레이크가
        사라지는 식).
    """
    _attach_gate(
        fund.coordinator,
        fund.slots,
        fund.halt_after_stops,
        fund.notional_cap,
        notional_fit=fund.notional_fit,
        brake=fund.drawdown_brake,
        breadth=fund.breadth_cap,
        leverage=fund.leverage,
        legs=fund.legs,
    )
    _log_gate(fund)


def _log_gate(fund: Fund) -> None:
    """펀드의 세션들에 **실제로 끼워진 것**을 로그 한 줄로 남긴다 (2026-09-21 · 규칙 #8).

    Args:
        fund: 대상 펀드.

    Note:
        🔴 진입 문·다리 노출·사이징 예산·폭 설정은 **도는 프로세스의 메모리에만** 있다. 파일에도
        DB 에도 없어, 문이 안 끼워진 채 돌아도 밖에서는 아무 흔적이 없었다(실계좌 점검에서 이 셋을
        확인할 길이 없었다). 선언이 아니라 **세션에서 읽은 값**을 적는다 — 선언과 다르면
        그것이 결함이다.
        생성·복원·종목 편집·매매법 전환 때마다 남는다. 시크릿은 없다(이름·수·배율·예산).
    """
    try:
        _log_gate_unguarded(fund)
    except Exception as exc:
        # 관측 실패가 펀드 복원(= 열린 포지션 관리)을 막으면 안 된다 (#8-1). 흔적은 남긴다.
        _logger.warning("fund_gate_log_failed: %s %s", fund.fund_id, str(exc)[:160])


def _log_gate_unguarded(fund: Fund) -> None:
    """`_log_gate` 의 본문 — 예외는 호출자가 받는다."""
    members: dict[str, dict[str, object]] = {}
    for symbol, port in fund.coordinator.ports.items():
        if not isinstance(port, SessionBridge):
            continue
        session = port.session
        gate = session.entry_gate
        members[symbol] = {
            "books": [item.playbook_id for item in session.playbooks],
            "leverage": str(session.ledger.leverage),
            "budget": (
                None
                if session.ledger.margin_budget is None
                else str(session.ledger.margin_budget.quantize(Decimal("0.01")))
            ),
            "gate": None if gate is None else type(gate).__name__,
            "leg_exposure": {name: str(size) for name, size in session.leg_leverage.items()},
            "breadth": (
                None
                if port.breadth_frame is None or port.breadth_bars < 1
                else f"{port.breadth_frame.value}x{port.breadth_bars}"
            ),
        }
    _events.info(
        "fund_gate_attached",
        payload={
            "fund_id": fund.fund_id,
            "playbook": fund.playbook,
            "slots": fund.slots,
            "legs": [
                {
                    "playbook": leg.playbook,
                    "symbols": len(leg.symbols),
                    "slots": leg.slots,
                    "exposure": str(leg.exposure),
                    "cap": None if leg.notional_cap is None else str(leg.notional_cap),
                    "brake": leg.drawdown_brake is not None,
                    "breadth": leg.breadth_cap is not None,
                    "halt_dd": None if leg.halt_dd_at is None else str(leg.halt_dd_at),
                }
                for leg in fund.legs
            ],
            "members": members,
            "ungated": sorted(name for name, body in members.items() if body["gate"] is None),
        },
    )


def _member_terms(
    playbook: str,
    leverage: Decimal,
    alt_leverage: Decimal | None,
    legs: Sequence[FundLeg],
    symbol: str,
) -> tuple[str, Decimal]:
    """그 종목의 세션에 실을 `(매매법 이름, 배율)` — 생성·복원·종목 추가·전환이 공유한다 (T291).

    Args:
        playbook: 펀드의 매매법 id.
        leverage: 펀드 배율.
        alt_leverage: 알트 배율 오버라이드.
        legs: 펀드의 다리들. 비어 있으면 지금까지의 규칙(펀드 매매법 · `_member_leverage`).
        symbol: 종목.

    Returns:
        다리가 있으면 그 종목을 가진 다리들의 `a+b` 와 그 최댓값 배율.

    Raises:
        LegError: 다리가 있는데 그 종목을 가진 다리가 없다.
    """
    if not legs:
        return playbook, _member_leverage(leverage, alt_leverage, symbol)
    return member_playbook(legs, symbol), member_leverage(legs, symbol)


def _legs_of_symbol(legs: Sequence[FundLeg], symbol: str) -> tuple[str, ...]:
    """그 종목을 싣는 다리 id 들(정렬) — 우주 펀드 세션의 진입 범위 기본값 (T758)."""
    return tuple(sorted(leg.playbook for leg in legs if symbol in leg.symbols))


_universe_store: UniverseSnapshotStore | None = None
"""분기 우주 스냅샷 읽기 (T758) — 앱 시작 때 `attach_universe_store` 가 붙인다. 리더는 읽기만."""


def attach_universe_store(factory: async_sessionmaker[AsyncSession]) -> None:
    """스냅샷 저장소를 붙인다 — `apps/api/main.py` 시작에서."""
    global _universe_store, _announce_store
    _universe_store = UniverseSnapshotStore(factory)
    _announce_store = AnnouncementStore(factory)


_announce_store: AnnouncementStore | None = None
"""거래소 공지 사건 표 읽기 (T1045) — 우주 점검이 사건 종목을 공지 사건 다리 범위에 넣는다."""
_ANNOUNCE_WARNED: set[str] = set()
"""사건 표 읽기 실패를 경고한 펀드 — 5 분 점검마다 같은 경고를 쌓지 않는다."""


async def _announcement_scopes(fund: Fund, now: datetime) -> dict[str, tuple[str, ...]]:
    """공지 사건 다리마다 지금 범위에 둘 종목 — 사건이 정한다 (T1045).

    Args:
        fund: 우주 펀드.
        now: 지금(UTC).

    Returns:
        `{다리 id: 계약 이름들}` — (본 시각 · 사건 시각 - `lead_hours` 가운데 늦은 것) ~ 사건 +
        1 시간 + `active_hours` 안의 사건 종목(짝을 지은 것만). 사건 다리가 없거나 표를 못 읽으면
        빈 사전(경고 · 이미 뜬 판 · 보유는 그대로 — 계획이 진입 범위만 좁힌다).

    Note:
        진입 봉 = 공지 + 지연(룰 값 · 1 분) 뒤 첫 정시라 공지 + 1 시간 + 지연 안이다 — 범위를
        공지 + 1 시간 + `active_hours` 까지 두면 진입 봉 판정 걸음을 덮는다. 보유는 범위 밖이 돼도
        청산까지 남는다(`plan_rotation` 의 `WIND_DOWN` · `NARROW`). 판은 펀드 종목이 아닌 계약에도
        뜬다(사건 종목은 대개 분기 목록 밖) — Gate 폐지 공지가 붙은 계약은 짝을 안 지어 여기
        안 온다. 미리 아는 사건(T1052 · 줄이 사건보다 몇 시간 앞에 생김)은 `lead_hours` 앞부터만
        띄운다 — 공지는 본 시각 ≥ 공지 시각이라 `lead_hours` 0 이면 옛 범위와 같다.
    """
    books = {b.playbook_id: b for b in load_playbooks()}
    wanted: dict[str, tuple[str, int, int]] = {}
    for leg in fund.legs:
        book = books.get(leg.playbook)
        rule = None if book is None or leg.engine is not None else book.entry_announcement
        if rule is not None:
            wanted[leg.playbook] = (rule.kind, rule.active_hours, rule.lead_hours)
    if not wanted or _announce_store is None:
        return {}
    longest = max(hours for _kind, hours, _lead in wanted.values())
    since = now - timedelta(hours=longest + 1)
    try:
        rows = await _announce_store.active(sorted({k for k, _h, _l in wanted.values()}), since)
    except Exception as exc:
        if fund.fund_id not in _ANNOUNCE_WARNED:
            _ANNOUNCE_WARNED.add(fund.fund_id)
            _events.warning(
                "fund_announcements_unreadable",
                payload={"fund_id": fund.fund_id, "error": str(exc)[:200]},
            )
        return {}
    _ANNOUNCE_WARNED.discard(fund.fund_id)
    out: dict[str, tuple[str, ...]] = {}
    for leg_id, (kind, hours, lead) in wanted.items():
        until = timedelta(hours=hours + 1)
        ahead = timedelta(hours=lead)
        syms = {
            r.contract
            for r in rows
            if r.kind == kind
            and r.contract
            and max(r.seen_at, r.announced_at - ahead) <= now < r.announced_at + until
        }
        if syms:
            out[leg_id] = tuple(sorted(syms))
    return out


async def _universe_legs(profile: str, quarter: date) -> dict[str, tuple[str, ...]] | None:
    """그 분기 · 프로필의 `ok` 스냅샷 다리 목록(주문 계약 이름) — 없으면 None.

    Note:
        규칙 지문까지 맞아야 한다 — 설정을 바꾼 뒤 옛 규칙 스냅샷으로 펀드를 만들지 않는다.
    """
    if _universe_store is None:
        return None
    cfg = load_universe_config(profile=profile)
    row = await _universe_store.ok_for(quarter, cfg.profile, cfg.seed_tag, cfg.digest())
    return None if row is None else legs_of_row(row)


def _member_leverage(fund_leverage: Decimal, alt_leverage: Decimal | None, symbol: str) -> Decimal:
    """종목별 세션 배율 — 알트만 오버라이드한다 (2.0.0 A5: 코어 6x · 알트 5x).

    Note:
        `alt_leverage` 가 None 이면 기존 경로 그대로다 (기본 꺼짐 · T201 배선 원칙).
    """
    if alt_leverage is not None and symbol not in CORE_SYMBOLS:
        return alt_leverage
    return fund_leverage


async def _rank_weights(fund: Fund) -> tuple[BasketMember, ...] | None:
    """60일 수익 랭크 비중을 계산한다 — 실패하면 None (기존 비중 유지).

    Note:
        측정과 같은 정의: 일봉 종가 기준 60일 수익 내림차순 랭크 → 점수 N..1 (T201 D2).
        데이터가 모자라거나 조회가 실패하면 **비중을 안 바꾼다** — 비중 갱신 실패가
        매매를 막지 않는다 (규칙 8-1 정신 · 기존 비중은 유효한 상태다).
    """
    market = Market(fund.market)
    end = datetime.now(UTC)
    start = end - timedelta(days=RANK_WINDOW_DAYS + 5)
    momenta: dict[str, Decimal] = {}
    try:
        async with MarketDataProvider() as provider:
            adapter = provider.adapter_for(market)
            for member in fund.coordinator.engine.basket.members:
                rows = await adapter.get_candles(
                    instrument_of(member.symbol, market), Timeframe.D1, start, end
                )
                if len(rows) <= RANK_WINDOW_DAYS:
                    _logger.warning(
                        "rank_weights_short: %s %s %d봉", fund.fund_id, member.symbol, len(rows)
                    )
                    return None
                momenta[member.symbol] = rows[-1].close / rows[-1 - RANK_WINDOW_DAYS].close - 1
    except Exception as exc:
        _logger.warning("rank_weights_failed: %s %s", fund.fund_id, exc)
        return None
    return rank_members(momenta)


async def _refresh_rank(fund: Fund) -> None:
    """rank60 펀드의 바스켓 비중을 갱신한다 (일 1회 · 00 UTC 틱 · 생성 직후)."""
    members = await _rank_weights(fund)
    if members is None:
        return
    engine = fund.coordinator.engine
    engine.basket = Basket(members, version=engine.basket.version)
    _logger.info(
        "rank_weights_applied: %s %s",
        fund.fund_id,
        {m.symbol: str(m.weight) for m in members},
    )


def _signal_hours() -> int:
    """기본 플레이북 신호 TF 의 시간 수 — 리밸런싱 주기의 원천 (T63 ②).

    Returns:
        신호 TF 시간 수 (지금 4).

    Raises:
        ValueError: TF 가 1시간 미만이거나 24 의 약수가 아닐 때 — `_next_boundary` 의
            경계 산술이 성립하지 않으므로 조용히 도는 대신 기동을 멈춘다 (규칙 #8).
    """
    book = next(b for b in load_playbooks() if b.playbook_id == default_playbook())
    hours = int(interval(book.timeframe).total_seconds() // 3600)
    if hours < 1 or 24 % hours != 0:
        raise ValueError(f"신호 TF {book.timeframe.value} 로는 리밸런싱 경계를 못 만든다")
    return hours


REBALANCE_INTERVAL_H = _signal_hours()
"""리밸런싱 주기(시간) = 기본 플레이북의 신호 TF (T63 ② — 4 는 우연이 아니라 파생).

봉 마감에 리밸런싱하는 것이 설계라, TF 를 옮기면 이 값도 같이 옮겨져야 한다 —
두 상수로 두면 한쪽만 바뀐다.
"""

_next_tick_at: datetime | None = None
"""다음 자동 리밸런싱 시각 (UTC) — 화면 카운트다운이 읽는다. 루프가 갱신한다."""


def _next_boundary(now: datetime) -> datetime:
    """다음 4h 경계 (UTC 00·04·08·12·16·20) — 봉 마감에 맞춰 리밸런싱한다."""
    step = REBALANCE_INTERVAL_H
    hour = (now.hour // step + 1) * step
    base = now.replace(minute=0, second=0, microsecond=0)
    if hour >= 24:
        return (base + timedelta(days=1)).replace(hour=0)
    return base.replace(hour=hour)


_ANCHOR_DIRTY: set[str] = set()
"""닫힘을 들었지만 아직 앵커하지 않은 펀드 id — 한 걸음에 여러 멤버가 닫혀도 앵커는 한 번이다."""
_ANCHOR_TASKS: dict[str, asyncio.Task[None]] = {}
"""펀드 id → 도는 중인 닫힘 앵커 태스크 (참조를 들고 있어야 GC 가 안 거둔다)."""


def note_closed(handle: str) -> str | None:
    """판이 기록을 닫았다 — 그 판이 속한 펀드를 **지금** 거래소 지갑에 다시 앵커한다 (2026-09-22).

    Args:
        handle: 닫힌 판의 핸들.

    Returns:
        앵커를 건 펀드 id. 단독 판이면 None.

    Note:
        🔴 사용자 지적: 사이징 예산(총자본 ÷ 자리)이 4h 경계 틱에서만 갱신돼, 경계 봉의 익절은 다음
        틱(4시간 뒤)에야 크기에 들어갔다.

        두 번 틀렸다. ① 15초 뒤 재앵커 — *"거래소가 잔고를 정산했겠지"* 라는 시간 추측(땜빵).
        ② 원장 증분으로 그 자리에서 셈하기 — 원장은 거래소보다 **늦다**(조건부 손절은 60초 대조가
        적는다). 손절 체결 뒤 원장이 적기 전에 앵커 틱이 지갑을 읽으면 그 손실이 앵커 값에 들어가고,
        곧 대조가 적은 뒤 증분으로 **또** 들어간다(배포 전 검토가 잡았다 · TWR 고점·MDD 는
        되돌아오지 않는다).

        총자본의 진실은 **거래소 지갑** 하나다(`앵커의 계좌 총액 = 거래소 지갑 총액`). 그래서 닫힘은
        "지갑을 지금 다시 읽어라" 라는 **사건**이지 산술이 아니다 — 시계도 원장도 안 끼운다. 시장가
        청산은 체결 응답이 돌아온 뒤에, 거래소 손절은 대조가 포지션 소멸을 본 뒤에 이 훅이 불리므로
        지갑에는 이미 들어와 있다. 4h 경계 틱과 같은 `_tick` 을 탄다(같은 앵커 경로 하나 · 수동 틱과
        같다).

        걸음 안에서 불리므로 여기서는 표시만 하고 태스크로 넘긴다 — 걸음을 안 막는다. 같은 펀드의
        멤버 여럿이 한 걸음에 닫혀도 태스크 하나가 돌고, 도는 중에 또 들으면 끝난 뒤 한 번 더
        읽는다.
    """
    for fund in FUNDS.values():
        if handle not in fund.handles.values():
            continue
        _ANCHOR_DIRTY.add(fund.fund_id)
        running = _ANCHOR_TASKS.get(fund.fund_id)
        if running is None or running.done():
            _ANCHOR_TASKS[fund.fund_id] = asyncio.get_running_loop().create_task(
                _anchor_on_close(fund.fund_id), name=f"fund-close-anchor-{fund.fund_id}"
            )
        return fund.fund_id
    return None


_MEMORY_DIRTY: set[str] = set()
"""펀드 기억(T1275)이 바뀌어 파일에 다시 적어야 하는 펀드 id."""
_MEMORY_TASKS: dict[str, asyncio.Task[None]] = {}


def _watch_memory(fund: Fund) -> None:
    """펀드 기억이 바뀌면 펀드 파일을 다시 적게 한다 (T1275 · 설계 §2-3 · 결정 u-2).

    Args:
        fund: 막 만든 · 되살린 펀드(`FUNDS` 에 든 뒤).

    Note:
        신호 사슬은 틱 없이(걸음 안 문에서) 바뀐다 — 틱만 기다리면 그 사이 재기동에 잃는다.
        걸음 안에서 불리므로 `note_closed` 처럼 표시만 하고 태스크로 넘긴다(펀드 잠금 아래에서
        적는다 · 전환 · 편집과 겹치지 않게).
    """
    fund.coordinator.memory.on_change = partial(_memory_changed, fund.fund_id)


def _memory_changed(fund_id: str) -> None:
    """기억이 바뀌었다는 표시 — 도는 루프가 있으면 태스크로, 없으면(시험 · 도구) 바로 적는다."""
    _MEMORY_DIRTY.add(fund_id)
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        fund = FUNDS.get(fund_id)
        _MEMORY_DIRTY.discard(fund_id)
        if fund is not None:
            _save_fund(fund)
        return
    running = _MEMORY_TASKS.get(fund_id)
    if running is None or running.done():
        _MEMORY_TASKS[fund_id] = loop.create_task(
            _save_memory(fund_id), name=f"fund-memory-save-{fund_id}"
        )


async def _save_memory(fund_id: str) -> None:
    """표시가 있는 동안 펀드 파일을 다시 적는다 — 도는 중에 새 표시가 오면 끝난 뒤 한 번 더."""
    while fund_id in _MEMORY_DIRTY:
        _MEMORY_DIRTY.discard(fund_id)
        async with _fund_lock(fund_id):
            fund = FUNDS.get(fund_id)
            if fund is None:
                return
            _save_fund(fund)


async def _anchor_on_close(fund_id: str) -> None:
    """닫힘 표시가 있는 동안 펀드를 앵커한다 — 도는 중에 새 표시가 오면 끝난 뒤 한 번 더."""
    while fund_id in _ANCHOR_DIRTY:
        _ANCHOR_DIRTY.discard(fund_id)
        # T563 — 전환 · 편집이 도는 동안은 기다린다(판 묶음이 바뀌는 중에 틱하지 않는다).
        async with _fund_lock(fund_id):
            fund = FUNDS.get(fund_id)
            if fund is None:
                return
            before = fund.coordinator.engine.balance
            try:
                report = await _tick(fund)
            except Exception as exc:
                # 다음 4h 경계가 어차피 앵커한다 — 여기서 영원히 재시도하지 않는다.
                _logger.warning("fund_close_anchor_failed: %s %s", fund_id, exc)
                return
        _logger.info(
            "fund_close_anchored: %s balance=%s -> %s budget=%s",
            fund_id,
            before.quantize(Decimal("0.01")),
            report.balance.quantize(Decimal("0.01")),
            next(iter(report.budgets.values()), Decimal(0)).quantize(Decimal("0.01")),
        )


ON_TRADE_CLOSED.append(note_closed)


async def rebalance_loop() -> None:
    """4h 경계마다 모든 펀드를 리밸런싱한다 — "앉아서 지켜보기"의 심장 (T61).

    Note:
        🔴 틱은 **예산만 갱신**한다(주문 아님) — 세션이 자기 신호로 매매한다(설계 B). 그래서
        이 루프는 저위험이다. 한 펀드가 실패해도 나머지는 돈다. 펀드가 0 개여도 카운트다운을
        위해 계속 돌며 다음 경계만 갱신한다.

        ⭐ 멤버가 익절·손절로 닫히면 경계를 안 기다린다 — `note_closed` 가 그 순간 같은 `_tick`
        (지갑 앵커)을 태스크로 돌린다(2026-09-22). 이 루프는 4h 경계의 정기 앵커를 맡는다.
    """
    global _next_tick_at
    while True:
        now = datetime.now(UTC)
        _next_tick_at = _next_boundary(now)
        await asyncio.sleep(max((_next_tick_at - now).total_seconds(), 1.0))
        for fund in list(FUNDS.values()):
            try:
                async with _fund_lock(fund.fund_id):  # T563 — 전환 · 편집과 겹치지 않게
                    if FUNDS.get(fund.fund_id) is not fund:
                        continue  # 기다리는 사이 접혔다
                    # rank60 — 하루 한 번(00 UTC 경계) 비중을 랭크로 갱신 (측정과 같은 일 리밸)
                    if fund.weight_mode == "rank60" and _next_tick_at.hour == 0:
                        await _refresh_rank(fund)
                    await _tick(fund)
            except Exception as exc:
                _logger.warning("fund_auto_tick_failed: %s %s", fund.fund_id, exc)
        if FUNDS:
            _logger.info("funds_rebalanced: %d", len(FUNDS))


FUNDS_ROOT = Path(os.environ.get("FUNDS_ROOT", "logs/funds"))
"""펀드 정의·성과를 디스크에 남기는 곳 (영속화, T61).

🔴 **메모리에만 두면 재시작에 증발한다** — 배포·재부팅·크래시는 몇 달 돌리면 반드시 온다.
그때 펀드도, 열린 포지션 관리도 다 잃는다. 그래서 상태 변화마다 여기 저장하고 시작 때 복구한다.

⚠️ `logs/` 밑에 둔다 — 세션 저널과 같은 **마운트된 볼륨**(runlogs)이라 컨테이너 재시작에도 남는다.
컨테이너 fs 에 두면 재시작에 같이 날아가 저장의 의미가 없다.
"""


def _fund_data(fund: Fund) -> dict[str, Any]:
    """펀드를 저장 가능한 딕셔너리로 — 바스켓·레버·전략·TWR 상태."""
    basket = fund.coordinator.engine.basket
    # T852 F1 — 판이 못 뜬 멤버를 파일에는 그대로 둔다(일시 실패가 구성을 바꾸지 않게).
    away = {sym: gone for sym, gone in fund.absent.items() if sym not in basket.symbols}
    return {
        "fund_id": fund.fund_id,
        "label": fund.label,
        "playbook": fund.playbook,
        "leverage": str(fund.leverage),
        "market": fund.market,
        "weight_mode": fund.weight_mode,
        "alt_leverage": None if fund.alt_leverage is None else str(fund.alt_leverage),
        "slots": fund.slots,
        "halt_after_stops": fund.halt_after_stops,
        "notional_cap": None if fund.notional_cap is None else str(fund.notional_cap),
        # ⭐ T286 — 줄여서 진입 · 낙폭 브레이크. 돌던 펀드의 규칙은 선언이 바뀌어도 안 바뀐다.
        #    낙폭 **고점**은 여기 안 적는다 — `twr` 의 `twr_peak` 이 이미 그 값이고 입출금 중립이다.
        "notional_fit": fund.notional_fit,
        "drawdown_brake": (
            None
            if fund.drawdown_brake is None
            else {"at": str(fund.drawdown_brake.at), "scale": str(fund.drawdown_brake.scale)}
        ),
        "breadth_cap": (
            None
            if fund.breadth_cap is None
            else {
                "min": fund.breadth_cap.min,
                "cap": str(fund.breadth_cap.cap),
                "bars": fund.breadth_cap.bars,
            }
        ),
        # ⭐ T291 — 다리. 옛 저장본에는 없다(빈 목록 = 지금까지의 펀드). 저장본이 선언을 이긴다.
        "legs": [leg.to_dict() for leg in fund.legs],
        "legs_revision": fund.legs_revision,
        "basket": {
            "version": basket.version,
            "members": [
                *({"symbol": m.symbol, "weight": str(m.weight)} for m in basket.members),
                *({"symbol": sym, "weight": str(gone["weight"])} for sym, gone in away.items()),
            ],
        },
        "twr": fund.coordinator.engine.ledger.to_dict(),
        # ⭐ 420차 · T387 — 브레이크 원장(자기 매매 실현만) · 매매법 열쇠 · 뺀 다리 증분 mark
        "core_twr": None if fund.coordinator.core is None else fund.coordinator.core.to_dict(),
        "core_key": fund.coordinator.core_key,
        "leg_marks": {
            **{sym: str(gone["leg_mark"]) for sym, gone in away.items() if "leg_mark" in gone},
            **{sym: str(mark) for sym, mark in fund.coordinator.leg_marks.items()},
        },
        # 판 → 펀드 매핑 (2026-09-04). 지금까지 메모리(`handles`)에만 있어 리포트(스케줄러
        # 프로세스)가 판을 펀드로 못 묶었다 — 파일에 남겨 어느 프로세스든 읽게 한다.
        "runs": dict(fund.handles),
        # ⭐ T285 — 멤버가 받은 몫(원장 걷기 시작점)과 마지막 정산의 누적 실현.
        #    재기동이 이 둘을 되살려야 과거 손익이 다시 세어지지 않는다
        #    (예전엔 seed 를 현재 몫으로 덮어 재기동마다 샜다).
        "seeds": {
            **{sym: str(gone["seed"]) for sym, gone in away.items() if "seed" in gone},
            **{
                sym: str(SESSIONS[handle].session.ledger.seed_cash)
                for sym, handle in fund.handles.items()
                if handle in SESSIONS
            },
        },
        "marks": {
            **{sym: str(gone["mark"]) for sym, gone in away.items() if "mark" in gone},
            **{sym: str(mark) for sym, mark in fund.coordinator.marks.items()},
        },
        "anchor": None if fund.anchor is None else fund.anchor.to_dict(),
        # T606 — 마지막 틱에서 앵커를 건너뛴 이유(없으면 None). 라이브 점검이 읽어 "장부 차가
        #    저절로 안 맞춰진다" 고 말한다 — 화면 응답에만 있던 값을 파일에도 남긴다.
        "anchor_skipped": fund.anchor_skipped,
        # ⭐ T758 — 분기 우주. 옛 저장본에는 없다(고정 바구니).
        "universe": fund.universe,
        "universe_quarter": fund.universe_quarter,
        "entry_legs": {
            **{sym: list(gone["entry"]) for sym, gone in away.items() if "entry" in gone},
            **{sym: list(v) for sym, v in fund.entry_legs.items()},
        },
        # ⭐ T1275 — 펀드 기억(신호 사슬 · 떼어진 판의 닫힌 매매). 비어 있으면 키를 안 적는다
        #    (선언이 없는 펀드의 파일 꼴은 그대로).
        **fund.coordinator.memory.to_dict(),
    }


def _save_fund(fund: Fund) -> None:
    """펀드 상태를 디스크에 쓴다 — 생성·편집·입출금·틱 뒤에 부른다.

    Note:
        8-1: 저장 실패가 리스크 감소를 막지 않는다 — 여기 실패는 신규(저장)라 보류가 맞고,
        조용히 넘기지 않고 경고를 남긴다 (규칙 #8).
    """
    try:
        FUNDS_ROOT.mkdir(parents=True, exist_ok=True)
        path = FUNDS_ROOT / f"{fund.fund_id}.json"
        path.write_text(
            json.dumps(_fund_data(fund), ensure_ascii=False, indent=2), encoding="utf-8"
        )
    except OSError as exc:
        _logger.warning("fund_save_failed: %s %s", fund.fund_id, exc)


def _archive_fund_file(fund_id: str, *, root: Path | None = None) -> Path | None:
    """접은 펀드의 정의를 **보관**한다 — 지우지 않는다 (T266 · 2026-09-10).

    Args:
        fund_id: 펀드 id.
        root: 펀드 저장 루트. None 이면 `FUNDS_ROOT`.

    Returns:
        보관 파일 경로. 원본이 없었으면 None.

    Note:
        판·체결(`wf_runs`·`wf_trades`)은 펀드 id 로 남는데 정의 파일(이름·바스켓·비중·전략)을
        지우면 리포트·매매일지가 "펀드 ?" 가 된다. `archive/` 로 옮기고 `dropped_at` 을 적는다 —
        기동 복원은 루트의 `*.json` 만 읽으므로 목록에서만 사라진다.
    """
    base = root or FUNDS_ROOT
    source = base / f"{fund_id}.json"
    if not source.exists():
        return None
    try:
        data = json.loads(source.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        data = {"fund_id": fund_id}
    if isinstance(data, dict):
        payload = cast("dict[str, Any]", data)
        payload["dropped_at"] = datetime.now(UTC).isoformat()
    else:
        payload = {"fund_id": fund_id, "dropped_at": datetime.now(UTC).isoformat()}
    archive = base / "archive"
    archive.mkdir(parents=True, exist_ok=True)
    target = archive / f"{fund_id}.json"
    target.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    source.unlink(missing_ok=True)
    return target


RETRY_EVERY = 120.0
"""못 붙인 펀드를 다시 시도하는 간격(초).

⚠️ 짧게 두면 요율 제한으로 실패한 것을 빠르게 두드려 **밴을 연장시킨다.** 실측 밴이
2분이었으므로 그보다 짧게 두지 않는다.
"""

PENDING_FUNDS: set[str] = set()
"""복구에 **실패해서 아직 못 붙인** 펀드 파일 이름들 — `fund_retry_loop` 가 다시 시도한다.

🔴 **한 번 놓치면 다음 재기동까지 반쪽으로 돈다** (2026-08-29 실측). 기동 순간 거래소가
`418 -1003 (IP banned; way too many requests)` 을 주자 BINANCE 펀드 복구가 통째로
실패했고, `warning` 한 줄만 남긴 채 **그 판 6개가 예산 없이 계속 돌았다.** 원장은
저마다 시드(계좌 전액 4,956)를 자기 것으로 여겼고 — 합이 20,325 대 계정 4,956 —
감사가 `wallet_drift` 를 외쳤다. 사람 눈에는 *"BN 판이 전부 이상 1건"* 으로 보였다.

⚠️ **일시적 실패를 영구 상태로 만든 것이 결함이다.** 요율 제한·네트워크 끊김은 정상
범주이고, 그때 한 번 놓친 것을 **스스로 다시 붙이지 못하는 것**이 문제다.

⛔ 조용히 포기하지 않는다 (절대 규칙 #8) — 남아 있는 동안은 계속 시끄럽다.
"""


async def restore_funds() -> int:
    """저장된 펀드들을 복구한다 — api 시작 때 부른다.

    Returns:
        복구한 펀드 수.

    Note:
        🔴 각 펀드는 세션을 다시 띄운다 — 러너가 거래소의 기존 포지션을 원장으로 되읽어
        (`adopt`) 손절 관리를 이어간다. 한 펀드가 실패해도 나머지는 복구한다 (앱을 안 죽인다).

        ⭐ **실패한 것은 버리지 않고 `PENDING_FUNDS` 에 남긴다** — `fund_retry_loop` 가
        다시 붙인다. 예전에는 여기서 끝이라, 기동 순간의 요율 제한 한 번이 그 펀드를
        **다음 재기동까지** 없는 것으로 만들었다.

        🔴 펀드마다 **펀드 락 안에서** 되살린다 (T563 두 번째 리뷰 §4). 리더를 잃은 같은 프로세스가
        다시 리더가 되면 이 함수가 도는데, 그때 앞선 자동 대체(shield 안 · 수 분)가 아직 돌 수 있다.
        락이 없으면 여기서 `FUNDS[id]` 를 새 객체로 바꾸고 판을 띄우거나 빼는 동안 그 전환은 옛
        객체로 판을 바꾸고 파일을 덮어쓴다(같은 펀드를 두 곳에서 바꿈). 파일은 락을 잡은 **뒤에**
        다시 읽는다 — 기다리는 사이 전환이 새로 썼을 수 있다. 기다리는 사이 접혔으면(보관) 건너뛴다.
        ⚠️ 락 안의 `_restore_one` · `_tick` 은 락을 잡지 않는 몸통이다(다시 들어가면 교착).
    """
    if not FUNDS_ROOT.exists():
        return 0
    restored = 0
    for path in sorted(FUNDS_ROOT.glob("*.json")):
        try:
            fund_id = str(json.loads(path.read_text(encoding="utf-8"))["fund_id"])
            async with _fund_lock(fund_id):
                if not path.exists():  # 기다리는 사이 접혔다(`drop` 이 보관) — 되살릴 것이 없다
                    PENDING_FUNDS.discard(path.name)
                    continue
                data = json.loads(path.read_text(encoding="utf-8"))
                await _restore_one(data)
                restored += 1
                PENDING_FUNDS.discard(path.name)
                # ⭐ 복원 직후 한 번 틱 — 거래소 계좌에 총자본을 맞추고(자동 앵커 · T285) 예산을
                #    준다. 실패해도 복원은 된 것이다 — 다음 4h 경계가 다시 시도한다.
                try:
                    await _tick(FUNDS[fund_id])
                except Exception as exc:
                    _logger.warning("fund_restore_tick_failed: %s %s", fund_id, exc)
        except Exception as exc:
            PENDING_FUNDS.add(path.name)
            _logger.warning("fund_restore_failed: %s %s", path.name, exc)
    if restored:
        _logger.info("funds_restored: %d", restored)
        _schedule_supersede()  # T332 — 대체 선언이 있으면 마감 밖 창에서 자동 전환
    if PENDING_FUNDS:
        # 🔴 error 다 — 이 상태로 돌면 그 펀드의 판들이 **예산 없이** 매매한다.
        #    원장이 저마다 계좌 전액을 자기 것으로 세므로 주문이 서로를 밀어낸다.
        # ⚠️ 이 로거는 표준 `logging` 이다 (structlog 아님) — printf 서식을 쓴다.
        _logger.error(
            "funds_pending: %s — 예산이 안 붙은 판이 있다 (원장이 계좌 전액을 자기 것으로 센다)",
            ", ".join(sorted(PENDING_FUNDS)),
        )
    return restored


async def fund_retry_loop(*, every: float = RETRY_EVERY) -> None:
    """못 붙인 펀드를 **다시 붙인다** — 붙을 때까지.

    Args:
        every: 시도 간격(초).

    Note:
        🔴 기동 순간은 거래소 호출이 가장 몰리는 때다 (판마다 캔들 워밍업 + 계좌 조회 +
        대조 1회). 그때 요율 제한에 걸린 것을 **조금 뒤에 다시 하면 대개 붙는다** —
        실측에서 밴은 2분 만에 풀렸다.

        ⚠️ 간격을 짧게 두지 않는다. 요율 제한 때문에 실패한 것을 빠르게 재시도하면
        밴을 연장시킨다 — 고치려는 것이 원인을 더한다.

        ⛔ **횟수 제한을 두지 않는다.** 몇 번 해보고 포기하면 결국 예전과 같은 반쪽
        상태이고, 그 상태는 조용하다. 안 붙는 동안은 `funds_pending` 이 계속 남는다.
    """
    while True:
        await asyncio.sleep(every)
        if not PENDING_FUNDS:
            continue
        _logger.info("funds_retrying: %s", ", ".join(sorted(PENDING_FUNDS)))
        await restore_funds()


def _running_handle(symbol: str, market: str = "GATE") -> str | None:
    """지금 이 (거래소, 종목)으로 도는 세션의 handle — autostart 가 되살린 것을 찾는다."""
    for handle, live in SESSIONS.items():
        if (
            live.session.instrument.symbol == symbol
            and live.session.instrument.market.value == market
            and live.running
        ):
            return handle
    return None


def absent_entry(data: Mapping[str, Any], member: BasketMember) -> dict[str, Any]:
    """복원 때 판이 못 뜬 멤버를 **저장본 값 그대로** 적어 둘 한 칸 (T852 F1 · 순수).

    Args:
        data: 펀드 저장 딕셔너리.
        member: 못 뜬 멤버.

    Returns:
        `{weight, seed?, mark?, leg_mark?, entry?}` — 저장본에 있던 값만 싣는다(없는 것을 지어내지
        않는다). 다음 저장이 이것을 바스켓 · 몫 · 정산 mark 에 도로 넣는다.
    """
    out: dict[str, Any] = {"weight": str(member.weight)}
    for name, source in (("seed", "seeds"), ("mark", "marks"), ("leg_mark", "leg_marks")):
        held = cast("dict[str, Any]", data.get(source) or {})
        if member.symbol in held:
            out[name] = str(held[member.symbol])
    entry = cast("dict[str, Any]", data.get("entry_legs") or {})
    if member.symbol in entry:
        out["entry"] = [str(item) for item in cast("list[object]", entry[member.symbol])]
    return out


def _readmit(fund: Fund, symbol: str, handle: str, session: Any) -> None:
    """복원 때 빠졌던 멤버의 판이 돌아왔다 — **펀드에 다시 넣는다** (T852 F1).

    Args:
        fund: 펀드.
        symbol: 종목(`fund.absent` 에 있다).
        handle: 돌아온 판의 핸들.
        session: 그 세션.

    Note:
        몫 · 정산 mark 는 **저장본 값**을 되살린다(`_restore_one` 이 도는 판에 하는 것과 같다) —
        mark 를 되살려야 빠져 있던 동안의 실현 손익이 다음 틱에 펀드로 들어온다. 저장본에 mark 가
        없으면 첫 틱이 지금 값으로 잡는다(새 멤버와 같다). 문은 `_reattach_gate` 가 붙인다 —
        그 전까지 `fund_ready` 는 꺼 둔다.
    """
    gone = fund.absent.pop(symbol)
    engine = fund.coordinator.engine
    weight = Decimal(str(gone["weight"]))
    engine.basket = Basket(
        (*engine.basket.members, BasketMember(symbol=symbol, weight=weight)),
        version=engine.basket.version,
    )
    total, wsum = engine.balance, engine.basket.weight_sum
    session.fund_ready = False
    session.ledger.wallet_start = Decimal(0)
    session.ledger.refill = False
    session.ledger.seed_cash = (
        Decimal(str(gone["seed"])) if "seed" in gone else total * weight / wsum
    )
    session.ledger.margin_budget = (
        total / Decimal(fund.slots) if fund.slots > 0 else total * weight / wsum
    )
    fund.coordinator.ports[symbol] = SessionBridge(session)  # type: ignore[index]
    if "mark" in gone:
        fund.coordinator.marks[symbol] = Decimal(str(gone["mark"]))
    if "leg_mark" in gone:
        fund.coordinator.leg_marks[symbol] = Decimal(str(gone["leg_mark"]))
    if fund.universe is not None:
        legs = tuple(str(item) for item in gone.get("entry", _legs_of_symbol(fund.legs, symbol)))
        session.entry_legs = frozenset(legs)
        if "entry" in gone:
            fund.entry_legs[symbol] = legs
    fund.handles[symbol] = handle
    _reattach_gate(fund)
    _save_fund(fund)
    _logger.warning(
        "fund_member_readmitted: %s %s — 복원 때 못 뜬 판이 돌아와 다시 묶었다",
        fund.fund_id,
        symbol,
    )


def rebind_member(handle: str) -> str | None:
    """되살아난 멤버 세션을 **펀드에 다시 묶는다** — 감시견 부활 뒤 (T293).

    Args:
        handle: 새로 뜬 세션의 핸들.

    Returns:
        묶은 펀드 id. 어느 펀드의 멤버도 아니면 None.

    Note:
        🔴 감시견(`_revive`)은 같은 키로 **새 Session** 을 만든다. 펀드의 포트는 죽은 세션을 계속
        감싸고 있어서, 전에는 되살아난 멤버가 **문도 예산 격리도 없이** 다음 재기동까지 돌았다
        (T293 지도에서 찾은 같은 부류의 결함 — 창이 100초가 아니라 무기한이다).

        원장 격리는 복원(`_restore_one`)과 같은 식이다: 지갑 0 · 채우기 끔 · 예산 = 몫.
        `seed_cash` 는 **죽은 세션의 값을 물려받는다** — 저장된 몫이고, 지금 몫으로 덮으면 원장
        걷기가 과거 매매를 새 시작점에서 다시 센다(T285).
    """
    live = SESSIONS.get(handle)
    if live is None:
        return None
    session = live.session
    symbol, market = session.instrument.symbol, session.instrument.market.value
    for fund in FUNDS.values():
        if fund.market != market:
            continue
        if symbol in fund.absent and symbol not in fund.coordinator.ports:
            # T852 F1 — 복원 때 판이 못 떠서 빠져 있던 멤버다. 바스켓에 도로 넣고 묶는다.
            _readmit(fund, symbol, handle, session)
            return fund.fund_id
        if symbol not in fund.coordinator.ports:
            continue
        old = fund.coordinator.ports[symbol]
        if isinstance(old, SessionBridge) and old.session is session:
            _reattach_gate(fund)  # 이미 같은 세션이다 — 문만 다시 확인하고 푼다
            return fund.fund_id
        engine = fund.coordinator.engine
        total, wsum = engine.balance, engine.basket.weight_sum
        weight = next((m.weight for m in engine.basket.members if m.symbol == symbol), None)
        if weight is None:
            continue
        share = total / Decimal(fund.slots) if fund.slots > 0 else total * weight / wsum
        session.ledger.wallet_start = Decimal(0)
        session.ledger.refill = False
        if isinstance(old, SessionBridge):
            session.ledger.seed_cash = old.session.ledger.seed_cash
        else:
            session.ledger.seed_cash = total * weight / wsum
        session.ledger.margin_budget = share
        fund.coordinator.ports[symbol] = SessionBridge(session)  # type: ignore[index]
        fund.handles[symbol] = handle
        _reattach_gate(fund)
        _save_fund(fund)
        return fund.fund_id
    return None


async def _restore_one(data: dict[str, Any]) -> None:
    """저장 딕셔너리 하나에서 펀드를 되살린다 — 세션 재기동 + TWR 이어받기.

    Note:
        🔴 `autostart_live` 가 이미 열린 RUN(펀드 멤버 포함)을 store 에서 되살렸으므로,
        같은 종목을 또 띄우면 409(종목당 포지션 하나)다. **도는 세션이 있으면 재사용**하고
        (펀드 격리 재적용), 없을 때만 새로 띄운다.
    """
    restore_started = time.perf_counter()
    members = as_members(
        [(str(m["symbol"]), Decimal(str(m["weight"]))) for m in data["basket"]["members"]]
    )
    basket = Basket(members, version=str(data["basket"].get("version", "v1")))
    ledger = TwrLedger.from_dict(data["twr"])
    leverage = Decimal(str(data["leverage"]))
    playbook = str(data["playbook"])
    fund_market = str(data.get("market", "GATE"))  # 옛 저장본은 GATE 다
    weight_mode = str(data.get("weight_mode", "static"))  # 옛 저장본은 static — 불변
    raw_alt = data.get("alt_leverage")
    alt_leverage = None if raw_alt in (None, "") else Decimal(str(raw_alt))
    slots = int(data.get("slots", 0) or 0)  # 옛 저장본은 0 — 비중 배분 그대로
    halt_after_stops = int(data.get("halt_after_stops", 0) or 0)
    raw_cap = data.get("notional_cap")
    notional_cap = None if raw_cap in (None, "") else Decimal(str(raw_cap))
    # ⭐ T286 — 옛 저장본에는 없다(둘 다 꺼짐). 있으면 그대로 되살린다: 펀드를 만든 뒤 선언이
    #    바뀌어도 **돌던 펀드의 규칙은 안 바뀐다**(저장본이 이긴다 — slots·cap 과 같은 원칙).
    notional_fit = bool(data.get("notional_fit", False))
    raw_brake = data.get("drawdown_brake")
    drawdown_brake: DrawdownBrake | None = None
    if isinstance(raw_brake, Mapping):
        brake_body = cast("Mapping[str, Any]", raw_brake)
        drawdown_brake = DrawdownBrake(
            at=Decimal(str(brake_body["at"])), scale=Decimal(str(brake_body["scale"]))
        )
    # ⭐ T289 — 옛 저장본에는 없다(꺼짐). 있으면 그대로 되살린다(저장본이 이긴다 · T286 과 같다).
    raw_breadth = data.get("breadth_cap")
    breadth_cap: BreadthCap | None = None
    if isinstance(raw_breadth, Mapping):
        breadth_body = cast("Mapping[str, Any]", raw_breadth)
        breadth_cap = BreadthCap(
            min=int(breadth_body["min"]),
            cap=Decimal(str(breadth_body["cap"])),
            bars=int(breadth_body.get("bars", 3)),
        )
    # ⭐ T291 — 다리. 옛 저장본에는 없다(빈 튜플 = 문 하나 · 매매법 하나 · 지금까지의 경로 그대로).
    legs = tuple(
        FundLeg.from_dict(cast("Mapping[str, Any]", item))
        for item in cast("list[object]", data.get("legs") or [])
        if isinstance(item, Mapping)
    )
    # ⭐ 411차 — 묶음 선언이 다리 개정 번호를 올렸으면 계좌 층 값을 선언에서 다시 읽는다
    #    (종목 · 귀속 그대로).
    legs, legs_revision = _refresh_stored_legs(
        str(data["fund_id"]),
        playbook,
        legs,
        int(data.get("legs_revision", 0) or 0),
        [m.symbol for m in basket.members],
    )
    universe = None if data.get("universe") in (None, "") else str(data["universe"])
    saved_entry = {
        str(k): tuple(str(x) for x in cast("list[object]", v))
        for k, v in cast("dict[str, Any]", data.get("entry_legs") or {}).items()
    }
    total = ledger.balance
    wsum = basket.weight_sum
    # ⭐ T285 — 저장된 몫(seed)·정산 mark. 옛 저장본(없음)은 지금 몫을 seed 로, mark 는 첫 틱이 지금
    #    값으로 잡는다 — 과거 손익을 다시 세지 않는다(재기동마다 누적 손익률이 다시 곱히던 결함).
    seeds = cast("dict[str, Any]", data.get("seeds") or {})
    saved_marks = cast("dict[str, Any]", data.get("marks") or {})
    corrected: dict[str, tuple[Decimal, Decimal]] = {}
    handles: dict[str, str] = {}
    ports: dict[str, Any] = {}
    engines: dict[str, Any] = {}
    kept: list[BasketMember] = []
    absent: dict[str, dict[str, Any]] = {}
    loop_started = time.perf_counter()
    for member in basket.members:
        # ⭐ T759 ④' — 멤버마다 한 번 양보한다. 2026-11-02 실계좌에서 이 루프(39 종)가 한 번도
        #    양보하지 않아 이벤트 루프가 43 ~ 50 초 막혔고, 락 심장박동 · 웹소켓 핑이 그 사이
        #    굶었다. 양보는 순서를 바꾸지 않는다(펀드 락 안 · 멤버 순서 그대로).
        await asyncio.sleep(0)
        engine_leg = _engine_leg(legs, member.symbol)
        if engine_leg is not None:  # 엔진 다리 — 자기 상태 파일에서 이어 받는다
            try:
                engines[member.symbol] = await _spawn_engine(
                    str(data["fund_id"]), engine_leg, member.symbol, fund_market
                )
            except Exception as exc:
                _logger.warning(
                    "fund_member_skipped: %s %s — %s",
                    data.get("fund_id"),
                    member.symbol,
                    str(exc)[:160],
                )
                continue
            ports[member.symbol] = engines[member.symbol]
            kept.append(member)
            continue
        share = total / Decimal(slots) if slots > 0 else total * member.weight / wsum
        capital = total * member.weight / wsum
        seed = Decimal(str(seeds[member.symbol])) if member.symbol in seeds else capital
        handle = _running_handle(member.symbol, fund_market)
        if handle is not None:  # autostart 가 되살린 세션 재사용 — 펀드 격리 재적용
            session = SESSIONS[handle].session
            # ⭐ T759 검토 3-a — 원장을 바꾸기 **전에** 문을 닫는다. 펀드 파일을 못 읽어
            #    단독 판으로 뜬 세션은 `fund_ready=True` 라, 아래 양보(`sleep(0)`) 사이에 걸으면
            #    예산만 바뀌고 문은 없는 반쪽 원장으로 진입할 수 있다. 끝의 `_attach_gate` 가
            #    다시 True 로 되돌린다.
            session.fund_ready = False
            session.ledger.wallet_start = Decimal(0)
            session.ledger.refill = False  # T235 — 몫 안에서 굴린다 (채울 지갑이 없다)
            # 🔴 seed 는 **저장된 몫**으로 (T285). 현재 몫으로 덮으면 원장 걷기가 새 시작점에서
            #    과거 매매를 다시 세어 재기동마다 총자본이 샌다.
            session.ledger.seed_cash = seed
            # 🔴 예산도 몫으로 되돌린다 (2026-08-25). 안 되돌리면 판이 저장해 둔 **낡은
            #    예산**이 살아나고, WALLET 모형의 equity 가 그 값으로 수렴해 화면
            #    평가금액이 비중과 어긋난다 (실측: w2 와 w1 이 똑같이 150).
            session.ledger.margin_budget = share
            port = SessionBridge(session)
            _note_mismatch(
                str(data["fund_id"]), member.symbol, session, playbook, leverage, alt_leverage, legs
            )
        else:  # 안 도는 종목만 새로 띄운다
            try:
                member_book, member_lev = _member_terms(
                    playbook, leverage, alt_leverage, legs, member.symbol
                )
                handle, port = await _spawn_session(
                    member.symbol,
                    share,
                    member_lev,
                    member_book,
                    market=fund_market,
                    capital=seed,
                    booked=min(share, capital) if legs else None,
                )
            except Exception as exc:
                # ⭐ 한 종목이 못 떠도 펀드는 산다 (2026-09-08 실측: 데모 서버의 펀드가 테스트넷에
                #    없는 계약 하나 때문에 통째로 복구 실패 → 30번 재시도 · 화면에 펀드 없음).
                #    빠진 종목은 경고로 남기고 나머지로 돈다 — 그 몫은 다음 리밸런싱이 다시 나눈다.
                _logger.warning(
                    "fund_member_skipped: %s %s — %s",
                    data.get("fund_id"),
                    member.symbol,
                    str(exc)[:160],
                )
                # T852 F1 — 빠진 종목을 **잊지 않는다.** 파일에는 그대로 두고(`_fund_data`),
                # 그 판이 돌아오면 다시 묶는다(`rebind_member`).
                absent[member.symbol] = absent_entry(data, member)
                continue
        # 🔴 **매매 기록이 없는 판은 지금 몫에서 시작한다** (1.17.1 · 2026-09-24).
        #    T285 가 저장된 seed 를 지키는 이유는 "과거 매매를 새 시작점에서 다시 세지 않게" 인데,
        #    기록이 없으면 다시 셀 과거가 없다. 1.17.0 전환이 seed 를 예산(총자본 ÷ 자리 =
        #    69.55)으로 잘못 저장해 판 40개 원장 합이 계좌의 6.7배로 잡혔다(`wallet_drift`) —
        #    여기서 바로잡는다.
        #    mark 도 버려 첫 틱이 지금 값으로 잡게 한다(안 버리면 seed 차이가 **가짜 손실**로
        #    펀드 낙폭에 들어가 브레이크 · MACD 끄기를 건드린다).
        fixed = fresh_seed(port.session.ledger.seed_cash, capital, port.session.ledger.records)
        if fixed is not None:
            corrected[member.symbol] = (port.session.ledger.seed_cash, fixed)
            port.session.ledger.seed_cash = fixed
        if universe is not None:
            # ⭐ T758 — 분기 우주 진입 범위(문이 붙기 전에 · fund_ready 가 꺼진 사이).
            #    저장본이 없으면 그 종목 세트 전부 — 교체 점검이 다음에 다시 맞춘다.
            port.session.entry_legs = frozenset(
                saved_entry.get(member.symbol, _legs_of_symbol(legs, member.symbol))
            )
        handles[member.symbol] = handle
        ports[member.symbol] = port
        kept.append(member)
    # 🔴 T818 — 엔진 다리가 선언한 종목이 저장된 바스켓에 없으면 선언에서 되살린다(위 Note 참고 ·
    #    2026-11-09 NAS100). 바스켓에 있다가 못 뜬 종목은 여기서 다시 시도하지 않는다(위 루프가 이미
    #    경고를 남겼다).
    for leg, sym in missing_engine_symbols(legs, (m.symbol for m in basket.members)):
        await asyncio.sleep(0)
        try:
            engines[sym] = await _spawn_engine(str(data["fund_id"]), leg, sym, fund_market)
        except Exception as exc:
            _logger.warning(
                "fund_member_skipped: %s %s — %s", data.get("fund_id"), sym, str(exc)[:160]
            )
            continue
        ports[sym] = engines[sym]
        kept.append(BasketMember(symbol=sym, weight=Decimal(1)))
        _logger.warning(
            "fund_engine_member_restored: %s %s — 바스켓에 없던 엔진 다리 종목을 선언에서 되살렸다",
            data.get("fund_id"),
            sym,
        )
    # ⭐ T759 ④' 관측 규약 — 새로 재는 값은 분포를 남긴다. 배포 뒤 이 값이 43,000 → 1,000 아래로
    #    내려갔는지가 캐시 가설(선언 파싱 반복)의 검증이다.
    _events.info(
        "fund_restore_timing",
        payload={
            "fund_id": str(data.get("fund_id")),
            "members": len(basket.members),
            "kept": len(kept),
            "loop_ms": round((time.perf_counter() - loop_started) * 1000),
            # 검토 3-b — 함수 머리(`_refresh_stored_legs` 포함)부터의 소요.
            #   공백 ② 의 양끝에 더 가깝다.
            "since_start_ms": round((time.perf_counter() - restore_started) * 1000),
        },
    )
    if not kept:
        raise RuntimeError("펀드 구성원이 하나도 뜨지 않았다")
    if corrected:
        _logger.warning(
            "fund_seed_corrected: %s %d종 — %s",
            data.get("fund_id"),
            len(corrected),
            ", ".join(
                f"{sym} {old:.2f}→{new:.2f}" for sym, (old, new) in sorted(corrected.items())
            ),
        )
    if len(kept) != len(basket.members):
        basket = Basket(tuple(kept), version=basket.version)
    engine = RebalanceEngine(basket=basket, ledger=ledger, slots=slots)
    marks = {
        sym: Decimal(str(saved_marks[sym]))
        for sym in ports
        if sym in saved_marks and sym not in corrected
    }  # 되살린 세션만 · 새로 띄운 세션과 seed 를 바로잡은 세션은 첫 틱이 mark 를 잡는다
    raw_core = data.get("core_twr")
    saved_leg_marks = cast("dict[str, Any]", data.get("leg_marks") or {})
    coordinator = Coordinator(
        engine=engine,
        ports=dict(ports),  # type: ignore[arg-type]
        marks=marks,
        # ⭐ 420차 — 저장된 본 다리 원장. 없으면 `_attach_gate` → `isolate` 가
        #    펀드 원장에서 복제한다.
        core=(
            None
            if not isinstance(raw_core, dict)
            else TwrLedger.from_dict(cast("dict[str, Any]", raw_core))
        ),
        leg_marks={
            sym: Decimal(str(saved_leg_marks[sym])) for sym in marks if sym in saved_leg_marks
        },
        core_key=restored_brake_key(
            data.get("core_key"), playbook, int(data.get("legs_revision", 0) or 0)
        ),
        # ⭐ T1275 — 펀드 기억. 옛 파일 · 선언 없는 펀드는 칸이 없어 빈 기억이다.
        memory=FundMemory.from_dict(data),
    )
    # ⭐ T387 — 다리를 선언에서 다시 읽어 개정 번호가 올랐으면(= 새 매매법) 새 브레이크로 연다.
    #    문을 끼우기 **전에** — 옛 고점으로 줄인 진입이 한 번이라도 나가지 않게.
    if coordinator.core is not None or legs:
        _ensure_brake_key(
            coordinator, str(data["fund_id"]), brake_key(playbook, legs_revision), "restore"
        )
    _attach_gate(
        coordinator,
        slots,
        halt_after_stops,
        notional_cap,
        notional_fit=notional_fit,
        brake=drawdown_brake,
        breadth=breadth_cap,
        leverage=leverage,
        legs=legs,
    )
    fund = Fund(
        legs=legs,
        legs_revision=legs_revision,
        fund_id=str(data["fund_id"]),
        label=str(data["label"]),
        coordinator=coordinator,
        handles=handles,
        engines=engines,
        leverage=leverage,
        playbook=playbook,
        market=fund_market,
        weight_mode=weight_mode,
        alt_leverage=alt_leverage,
        slots=slots,
        halt_after_stops=halt_after_stops,
        notional_cap=notional_cap,
        notional_fit=notional_fit,
        drawdown_brake=drawdown_brake,
        breadth_cap=breadth_cap,
        universe=universe,
        universe_quarter=(
            None if data.get("universe_quarter") is None else str(data["universe_quarter"])
        ),
        entry_legs={k: v for k, v in saved_entry.items() if k in handles},
        absent=absent,
    )
    raw_anchor = data.get("anchor")
    if isinstance(raw_anchor, dict):
        fund.anchor = AnchorState.from_dict(cast("dict[str, Any]", raw_anchor))
    FUNDS[fund.fund_id] = fund
    _watch_memory(fund)
    _log_gate(fund)


def _note_mismatch(
    fund_id: str,
    symbol: str,
    session: Any,
    playbook: str,
    leverage: Decimal,
    alt_leverage: Decimal | None,
    legs: Sequence[FundLeg],
) -> None:
    """되살려 다시 묶는 판의 매매법이 펀드 선언과 다르면 알린다 (T563).

    Args:
        fund_id: 펀드 id.
        symbol: 종목.
        session: 되살아난 세션(`playbooks` 를 읽는다).
        playbook: 펀드 파일의 매매법.
        leverage: 펀드 배율.
        alt_leverage: 알트 배율 오버라이드.
        legs: 펀드 다리.

    Note:
        복원은 종목으로 도는 판을 찾아 그대로 묶는다(`_running_handle`). 반쪽 전환 뒤 재기동이면
        새 매매법으로 뜬 판이 옛 매매법 펀드에 묶일 수 있다 — 다리 펀드라면 펀드 다리에 없는 다리의
        신규 진입은 문이 막고(`LegGate` "leg") 청산은 돈다(안전한 쪽). 그래도 조용히 두지 않는다
        (규칙 #8). 대체 선언이 있으면 다음 전환이 모든 판을 새로 띄워 맞춘다. 묶는 동작은 안 바꾼다.
        ⛔ 관측이 복원(= 열린 포지션 관리)을 막으면 안 된다 — 못 재면 흔적만 남기고 지나간다(#8-1).
        펀드 다리에 이 종목이 없으면(`LegError`) 다리 펀드에서 이 판의 신규 진입이 **전부** 막힌다 —
        오히려 알려야 하는 경우라 같은 경고에 이유(`no_leg`)를 붙인다(리뷰 T563 ④).
    """
    try:
        running = {item.playbook_id for item in session.playbooks}
        book, _ = _member_terms(playbook, leverage, alt_leverage, legs, symbol)
        expected = {item.playbook_id for item in start_books({"playbook": book})}
    except (LegError, HTTPException) as exc:
        _events.warning(
            "fund_member_playbook_mismatch",
            payload={
                "fund_id": fund_id,
                "symbol": symbol,
                "fund": [],
                "reason": "no_leg" if isinstance(exc, LegError) else "unknown_playbook",
                "error": str(getattr(exc, "detail", exc))[:200],
                "note": "펀드 선언에서 이 종목의 매매법을 못 낸다 — 다리 펀드면 이 판의 "
                "신규 진입이 다 막힌다(청산은 돈다). 반쪽 전환의 흔적일 수 있다",
            },
        )
        return
    except Exception as exc:
        _logger.warning("fund_mismatch_unchecked: %s %s %s", fund_id, symbol, str(exc)[:160])
        return
    if running == expected:
        return
    _events.warning(
        "fund_member_playbook_mismatch",
        payload={
            "fund_id": fund_id,
            "symbol": symbol,
            "session": sorted(running),
            "fund": sorted(expected),
            "note": "되살린 판의 매매법이 펀드 선언과 다르다 — 반쪽 전환의 흔적일 수 있다",
        },
    )


async def _spawn_session(
    symbol: str,
    share: Decimal,
    leverage: Decimal,
    playbook: str,
    *,
    market: str = "GATE",
    adopt_from: str | None = None,
    inherit: Sequence[TradeRecord] = (),
    capital: Decimal | None = None,
    booked: Decimal | None = None,
    keep_managing: bool = False,
    fund_room: FundRoom | None = None,
) -> tuple[str, SessionBridge]:
    """종목 하나에 펀드 멤버 세션을 띄운다 — 생성·바스켓 추가·전략 전환이 공유한다.

    Args:
        symbol: 종목 (예: BTC_USDT).
        share: 이 세션의 **예산**(사이징 기준 · 자리 배분이면 총자본 ÷ 자리).
        leverage: 레버리지 (롱 기준).
        playbook: 세션 전략 id.
        market: 거래소 (GATE/BINANCE) — 펀드가 고른다 (T62 P3b).
        adopt_from: **무중단 전략 전환**용 (T61). 앞 세션의 handle 을 주면, 새 세션이 그
            표식(run_key)을 물려받아 거래소에 **열린 채 남은 포지션을 이어받는다**(`adopt`).
            그때는 증거금이 이미 포지션에 들어가 있으므로 `reviving=True` 로 잔액 검사를
            건너뛴다 — 안 그러면 "쓸 돈 없음" 으로 시작이 거부된다.
        inherit: 앞 세션의 **열린 원장 기록** 사본(T333). 있으면 새 세션이 거래소에서 되읽지 않고
            이 기록을 그대로 잇는다 — 매매 id · 진입 시각 · 계약이 보존돼 손절 겹침 · 이중 진입 ·
            차트 상자 소실이 없다(2026-09-30 사고 셋). 빈 튜플이면 예전처럼 `adopt`.
        capital: 이 세션이 **받은 몫**(원장 걷기 시작점 `seed_cash` · T285). 없으면 예산과 같다.
            자리 배분에서는 예산(총자본 ÷ 자리)과 몫(총자본 ÷ 종목 수)이 다르다.
        booked: 판 저장소에 **계좌 예산으로 적을 값** (T291). None 이면 `share`(지금까지의 동작).
            다리 펀드는 종목(18)이 자리(6)보다 많아 `share` 를 적으면 예산 합이 총자본의 3배가 되고,
            계좌 예산 검사(`_budget_room`)가 생성을 막고 러너의 `check_funding` 이 전 종목의 진입을
            막는다. 펀드가 계좌에서 실제로 가진 돈은 몫의 합(= 총자본)이므로 그것을 적는다 —
            사이징 예산은 아래에서 `share` 로 되돌린다.
        keep_managing: 포지션을 관리 밖에 두지 않으려고 띄우는가 — 전환 되돌리기만 넘긴다(T563).
            열린 기록을 물려받으면 유동성 · 1계약 문을 경고로 낮춘다(`_live_start`).
        fund_room: 돌고 있는 펀드에 **새 멤버 판**을 붙일 때 넘기는 펀드 쪽 사실(T1175 · 분기 종목
            교체). 있으면 판 예산 문을 펀드 단위로 잰다 — 다른 멤버 판들의 저장 예산은 띄운 날의
            몫이라, 판 단위 합으로 재면 손실 · 교체 뒤 새 멤버가 "계좌를 넘는다" 로 막힌다.

    Note:
        🔴 예산 파라미터는 `margin` 이다 (없으면 계좌 전액). 그리고 펀드 멤버는 **자기 몫**만
        자본이라 `wallet_start=0`·`seed_cash=몫` 으로 격리한다 — 안 그러면 equity 가 계좌
        전액으로 잡혀 펀드 총자본이 종목수배 부풀고 배분이 통째로 틀린다.
    """
    payload = _member_payload(
        symbol, share, leverage, playbook, market=market, adopt_from=adopt_from, booked=booked
    )
    # 🔴 T293 — 펀드가 띄우는 판은 **문이 붙을 때까지 신규 진입을 안 받는다.** 문은 멤버를 전부
    #    띄운 뒤에야 붙는데(`_attach_gate`), 러너는 `_live_start` 안에서 바로 돌기 시작한다 —
    #    18종을 띄우는 동안 먼저 뜬 판이 문 없이 걷는 창이 생성 때도 똑같이 있다.
    payload["fund_member"] = "fund"
    # 펀드 쪽 사실은 넘길 때만 싣는다 — 안 넘기는 길(생성 · 전환)은 부르는 꼴이 그대로다.
    room: dict[str, Any] = {} if fund_room is None else {"fund_room": fund_room}
    result = await _live_start(
        payload, reviving=bool(adopt_from), inherit=inherit, keep_managing=keep_managing, **room
    )
    handle = str(result["session_id"])
    session = SESSIONS[handle].session
    session.ledger.wallet_start = Decimal(0)
    session.ledger.refill = False  # T235 — 몫 안에서 굴린다 (채울 지갑이 없다)
    session.ledger.seed_cash = share if capital is None else capital
    session.ledger.margin_budget = share  # 예산 — 다음 틱 전까지의 사이징 기준
    return handle, SessionBridge(session)


def _member_payload(
    symbol: str,
    share: Decimal,
    leverage: Decimal,
    playbook: str,
    *,
    market: str,
    adopt_from: str | None,
    booked: Decimal | None,
) -> dict[str, Any]:
    """펀드 멤버 판의 시작 요청 — `_spawn_session` 과 전환의 미리 재기(T563)가 같은 것을 쓴다.

    Args:
        symbol: 종목.
        share: 사이징 예산.
        leverage: 배율.
        playbook: 세션 매매법.
        market: 거래소 — 펀드가 고른다 (T62 P3b · 기본 GATE).
        adopt_from: 이어받을 앞 판(표식 `run_key`).
        booked: 판 저장소에 적을 계좌 예산 (T291). None 이면 `share`.

    Returns:
        `_live_start` 요청(펀드 표시 `fund_member` 는 띄우는 쪽이 붙인다).
    """
    payload: dict[str, Any] = {
        "playbook": playbook,
        "symbol": symbol,
        "market": market,
        "margin": str(share if booked is None else booked),
        "leverage": str(leverage),
    }
    if adopt_from:
        payload["run_key"] = adopt_from
    return payload


ENGINES_ROOT = FUNDS_ROOT / "engines"
"""엔진 다리 상태 파일(장부 · 모의 계좌)을 두는 곳 — 펀드 파일과 같은 마운트된 볼륨."""

_ENGINE_TASKS: dict[tuple[str, str], asyncio.Task[None]] = {}
"""`(펀드, 종목)` → 엔진 러너 태스크(멈출 때 거둔다)."""

_ENGINE_LEDGERS: dict[tuple[str, str], tuple[str, EngineLedger]] = {}
"""`(펀드, 종목)` → (엔진 기록 판 key, 원장 사본 기록기) — T830."""


async def _engine_ledger(
    fund_id: str, leg: FundLeg, symbol: str, market: str
) -> EngineLedger | None:
    """엔진 다리의 원장 사본 기록기를 연다(T830) — 못 열어도 엔진은 뜬다(규칙 8-1).

    Returns:
        기록기(배경 쓰기 시작됨). 저장소가 없거나 판을 못 열면 None — 오류 로그만 남긴다.
    """
    held = _ENGINE_LEDGERS.get((fund_id, symbol))
    if held is not None:
        return held[1]
    store = run_store()
    if store is None:
        return None
    try:
        opened = await store.open_engine_run(
            market=market,
            symbol=symbol,
            playbook=leg.attribution,
            leverage=leg.leverage,
            meta={"fund_id": fund_id, "engine": str(leg.engine)},
        )
    except Exception as exc:
        _events.error(
            "fund_engine_ledger_unavailable",
            payload={
                "fund_id": fund_id,
                "symbol": symbol,
                "error": repr(exc)[:200],
                "note": "엔진은 그대로 뜬다 — 원장 사본만 못 쓴다(T830)",
            },
        )
        return None
    ledger = EngineLedger(
        store,
        opened.run_id,
        playbook=leg.attribution,
        leverage=leg.leverage,
        fallback=ENGINES_ROOT / f"{fund_id}_{symbol}_ledger_fallback.jsonl",
    )
    ledger.start()
    _ENGINE_LEDGERS[(fund_id, symbol)] = (opened.key, ledger)
    return ledger


def _engine_leg(legs: Sequence[FundLeg], symbol: str) -> FundLeg | None:
    """그 종목을 맡은 엔진 다리 — 없으면 None(세션 다리)."""
    return next((leg for leg in legs if leg.engine and symbol in leg.symbols), None)


def missing_engine_symbols(
    legs: Sequence[FundLeg], basket_symbols: Iterable[str]
) -> list[tuple[FundLeg, str]]:
    """엔진 다리가 선언했는데 바스켓에 없는 종목 — 복원이 선언에서 되살린다 (T818 · 순수).

    Args:
        legs: 펀드 다리 선언.
        basket_symbols: 저장된 바스켓의 종목.

    Returns:
        `(엔진 다리, 종목)` — 선언 순서.

    Note:
        2026-11-09 리더 재승격 복원이 "이미 엔진이 돈다" 로 NAS100 멤버를 건너뛰고 그 바스켓을
        저장해, 펀드가 자기 엔진 다리 종목을 잃었다(화면 "엔진 다리가 아니다" · 실현이 총자본에
        안 듦 · 다음 재기동 뒤엔 포지션이 고아). 엔진 다리는 종목을 선언에 명시하므로 선언이
        바스켓을 고칠 수 있다 — 세션 다리(분기 우주)는 반대로 바스켓이 선언을 고친다
        (`_apply_carry`).
    """
    have = set(basket_symbols)
    return [(leg, sym) for leg in legs if leg.engine for sym in leg.symbols if sym not in have]


def _fund_capital(fund_id: str) -> Decimal:
    """펀드 총자본(엔진 몫 크기의 바탕) — 펀드가 아직 등록 전이면 0(진입 안 함)."""
    fund = FUNDS.get(fund_id)
    return Decimal(0) if fund is None else fund.coordinator.engine.balance


async def _spawn_engine(fund_id: str, leg: FundLeg, symbol: str, market: str) -> Any:
    """엔진 다리 하나를 띄운다 — 엔진은 자기 상태 파일에서 이어 받는다.

    Args:
        fund_id: 펀드 id.
        leg: 엔진 다리.
        symbol: 종목.
        market: 거래소.

    Returns:
        도는 엔진(`leg_engines.LegEngine`).

    Raises:
        RuntimeError: 그 이름의 엔진이 설치돼 있지 않다(조용히 빼지 않는다 · 규칙 #8) · 그 종목의
            엔진을 **다른** 펀드가 돌리고 있다.

    Note:
        🔴 T818 — 같은 펀드의 엔진이 이미 돌고 있으면(리더 상실 → 재승격 복원 · 2026-11-09)
        새로 띄우지 않고 **그 엔진을 이어 받는다**. 강등은 관리 루프만 거두고 엔진 태스크는 살려
        두는데(`main._stop_trading`), 복원이 새 엔진을 등록하려다 "이미 돈다" 로 멤버를 건너뛰어
        펀드가 자기 엔진을 잃었다. 끝난(죽은) 엔진이 표에 남았으면 치우고 새로 띄운다.
    """
    running = leg_engines.RUNNING.get((market, symbol))
    if running is not None:
        mine = _ENGINE_TASKS.get((fund_id, symbol))
        if mine is not None and not mine.done():
            _events.info(
                "fund_engine_adopted",
                payload={
                    "fund_id": fund_id,
                    "symbol": symbol,
                    "engine": str(leg.engine),
                    "leg": leg.attribution,
                    "note": "같은 펀드의 엔진이 이미 돈다 — 새로 띄우지 않고 이어 받는다(T818)",
                },
            )
            return running
        others = [
            key[0]
            for key, task in _ENGINE_TASKS.items()
            if key[1] == symbol and key[0] != fund_id and not task.done()
        ]
        if others:
            raise RuntimeError(f"{market}:{symbol} 엔진은 다른 펀드 {others[0]} 가 돌리고 있다")
        leg_engines.unregister_running(market, symbol)
        _ENGINE_TASKS.pop((fund_id, symbol), None)
        _events.warning(
            "fund_engine_stale_cleared",
            payload={
                "fund_id": fund_id,
                "symbol": symbol,
                "note": "끝난 엔진이 도는 표에 남아 있었다 — 치우고 새로 띄운다(T818)",
            },
        )
    factory = leg_engines.discovered_leg_engines().get(str(leg.engine))
    if factory is None:
        raise RuntimeError(
            f"다리 엔진 {leg.engine!r} 이 설치되지 않았다 — "
            "entry point updown.leg_engines 를 확인하라"
        )
    venue = Market(market)
    quotes = MarketDataProvider().adapter_for(venue)
    orders = engine_order_adapter(
        quotes, user_id="fund", sim_state=ENGINES_ROOT / f"{fund_id}_{symbol}_sim.json"
    )
    trades = await _engine_ledger(fund_id, leg, symbol, market)
    engine = factory(
        leg_engines.LegEngineContext(
            fund_id=fund_id,
            attribution=leg.attribution,
            instrument=instrument_of(symbol, venue),
            orders=orders,
            quotes=quotes,
            calendar=load_calendar(),
            capital=lambda: _fund_capital(fund_id),
            state_dir=ENGINES_ROOT,
            leverage=leg.leverage,
            settings=dict(leg.engine_settings or {}),
            trades=trades,
        )
    )
    leg_engines.register_running(market, engine)
    _ENGINE_TASKS[(fund_id, symbol)] = asyncio.create_task(
        engine.run(), name=f"engine:{fund_id}:{symbol}"
    )
    _events.info(
        "fund_engine_started",
        payload={
            "fund_id": fund_id,
            "symbol": symbol,
            "engine": leg.engine,
            "leg": leg.attribution,
        },
    )
    return engine


async def _stop_engine(fund_id: str, market: str, symbol: str, engine: Any, *, close: bool) -> None:
    """엔진을 멈춘다 — `close` 면 포지션을 닫고 주문 · 손절을 거둔 뒤(다리를 뺄 때).

    Note:
        닫지 않고 멈추면 포지션 · 손절은 거래소에 그대로 남는다(재기동 · 무중단 전환용 — 다음
        엔진이 장부 파일에서 이어 받는다).
    """
    try:
        if close:
            await engine.wind_down()
        else:
            engine.stop()
    finally:
        leg_engines.unregister_running(market, symbol)
        task = _ENGINE_TASKS.pop((fund_id, symbol), None)
        if task is not None and close:
            task.cancel()
        if close:
            await _close_engine_ledger(fund_id, symbol)
        _events.info(
            "fund_engine_stopped",
            payload={"fund_id": fund_id, "symbol": symbol, "closed": close},
        )


async def _close_engine_ledger(fund_id: str, symbol: str) -> None:
    """다리를 뺄 때 원장 사본을 마저 쓰고 엔진 기록 판을 닫는다(T830) — 실패는 로그만."""
    held = _ENGINE_LEDGERS.pop((fund_id, symbol), None)
    if held is None:
        return
    key, ledger = held
    try:
        await asyncio.wait_for(ledger.flush(), timeout=30)
    except Exception as exc:
        _events.error(
            "fund_engine_ledger_flush_failed", payload={"symbol": symbol, "error": repr(exc)[:200]}
        )
    ledger.stop()
    store = run_store()
    if store is not None:
        await store.close(key, reason="엔진 다리를 펀드에서 뺐다")


def _orders_go_live() -> bool:
    """지금 이 프로세스의 주문이 실계좌로 가나 — `execution.gateway.order_adapter` 와 같은 조건."""
    try:
        from updown.common.config import AppEnv, load_settings

        s = load_settings()
        return s.app_env is AppEnv.LIVE and bool(s.live_orders)
    except Exception:  # 설정을 못 읽으면 테스트넷으로 본다 — 종목을 더 빼는 쪽이 안전하다
        return False


SEED_FIX_TOLERANCE = Decimal("0.01")
"""`fresh_seed` 가 바로잡는 최소 차이(몫 대비 비율).

센트 내림(`member_share`) 같은 자투리는 안 건드린다."""


def fresh_seed(seed: Decimal, capital: Decimal, records: Sequence[object]) -> Decimal | None:
    """매매 기록이 없는 판의 seed 가 몫과 다르면 **몫**을 돌려준다 (1.17.1).

    바로잡을 것이 없으면 None 이다.

    Args:
        seed: 되살린 원장의 걷기 시작점.
        capital: 지금 몫(총자본 x 비중 ÷ 비중 합).
        records: 그 판의 매매 기록(열린 것 · 닫힌 것 모두).

    Returns:
        바로잡을 seed(= `capital`) 또는 None.

    Note:
        🔴 기록이 **하나라도** 있으면 손대지 않는다 — T285: 시작점을 바꾸면 과거 매매가
        새 시작점에서 다시 세여 총자본이 샌다. 기록이 없으면 다시 셀 과거가 없어 안전하다.
        부르는 쪽은 그 종목의 저장된 mark 도 버려야 한다(첫 틱이 새 값으로 잡는다).
    """
    if records or capital <= 0:
        return None
    if abs(seed - capital) <= capital * SEED_FIX_TOLERANCE:
        return None
    return capital


def member_share(total_cash: Decimal, weight: Decimal, weight_sum: Decimal) -> Decimal:
    """종목 하나의 시작 예산 — **센트 아래는 버린다**.

    `total x w / Σw` 를 28자리 Decimal 로 나누면 1/7 같은 무한소수가 **올림**될 수 있어 다섯 몫의
    합이 `300.000…0857` 이 되고, 계좌 총액 검사(`_budget_room`)가 "300 을 넘는다" 로 펀드 생성을
    거절했다 (2026-09-05 실계좌 첫 펀드). 버리면 합은 항상 총액 이하이고 남는 것은 몇 센트다.

    Args:
        total_cash: 펀드 총 현금.
        weight: 이 종목의 비중.
        weight_sum: 비중 합.

    Returns:
        센트 단위로 내림한 예산.
    """
    return (total_cash * weight / weight_sum).quantize(Decimal("0.01"), rounding=ROUND_DOWN)


async def _create_fund(
    *,
    basket: Basket,
    total_cash: Decimal,
    leverage: Decimal,
    playbook: str,
    label: str,
    market: str = "GATE",
    weight_mode: str = "static",
    alt_leverage: Decimal | None = None,
    slots: int = 0,
    halt_after_stops: int = 0,
    notional_cap: Decimal | None = None,
    notional_fit: bool = False,
    drawdown_brake: DrawdownBrake | None = None,
    breadth_cap: BreadthCap | None = None,
    legs: Sequence[FundLeg] = (),
    universe: str | None = None,
    universe_quarter: str | None = None,
) -> Fund:
    """바스켓 종목마다 세션을 띄우고 조정자로 묶는다.

    Args:
        basket: 구성 종목·비중.
        total_cash: 펀드 전체 시작 자본 (종목별로 비중대로 나뉜다).
        leverage: 세션 레버리지.
        playbook: 세션 전략 (기본 = `recommended: true` 플레이북).
        label: 화면 이름.
        market: 거래소 (GATE/BINANCE) — 모든 세션이 이 거래소로 나간다 (T62 P3b).
        weight_mode: 비중 방식 — "static"(입력 비중 고정) | "rank60"(일봉 수익 랭크) |
            "slots"(P3 자리 배분 · `slots` 가 양수여야 한다).
        alt_leverage: 알트 배율 오버라이드 (2.0.0 A5 = 5). None 이면 전 종목 `leverage`.
        slots: P3 동시 보유 상한(예산 = 총자본 ÷ slots · 진입 문). 0 = 없음.
        halt_after_stops: P3 같은 날 연속 손절 정지 문턱. 0 = 없음.
        notional_cap: 총 명목 상한(자본 배수 · V2 = 2). None = 없음.
        notional_fit: 상한에 걸릴 때 남은 여유만큼 줄여서 진입할지 (T286 · A 구성).
        drawdown_brake: 낙폭 브레이크 선언. None = 없음.
        breadth_cap: 조건부 총 명목 상한 선언 (T289). None = 없음.
        legs: 다리들 (T291 · 이종 합성 매매법). 있으면 종목마다 그 종목의 다리만 실은 세션을 띄우고
            문을 다리별로 세운다. 비어 있으면 지금까지의 경로 그대로다.
        universe: 분기 우주 프로필(T758). 있으면 세션마다 진입 범위(`entry_legs`)를
            그 종목 다리로 건다.
        universe_quarter: 따른 스냅샷 분기.

    Returns:
        만들어진 펀드. `FUNDS` 에 등록된다.

    Note:
        🔴 각 세션은 **`_live_start` 로 띄운 검증된 라이브 러너**다 — 여기서 새로 만들지 않는다.
        초기 예산 = `total x 비중/비중합`(자리 배분이면 `total ÷ slots`). 조정자는 이후 매 틱
        이 예산을 다시 나눈다.
    """
    wsum = basket.weight_sum
    fund_id = f"fund{uuid4().hex[:8]}"
    handles: dict[str, str] = {}
    ports: dict[str, Any] = {}
    engines: dict[str, Any] = {}
    try:
        for member in basket.members:
            engine_leg = _engine_leg(legs, member.symbol)
            if engine_leg is not None:  # 세션 대신 엔진 다리(`leg_engines`)
                engines[member.symbol] = await _spawn_engine(
                    fund_id, engine_leg, member.symbol, market
                )
                ports[member.symbol] = engines[member.symbol]
                continue
            # 몫(capital · 원장 걷기 시작점)은 비중대로, 예산(share · 사이징)은
            # 자리 배분이면 총자본 ÷ 자리. 자리 배분에서 예산 합은 총자본을 넘는 것이
            # 의도다(동시 보유만 자리 수로 막는다) — 총자본은
            # 펀드가 들고 세션은 증분만 보고하므로 예산 합이 커도 장부가 부풀지 않는다 (T285).
            capital = member_share(total_cash, member.weight, wsum)
            share = total_cash / Decimal(slots) if slots > 0 else capital
            member_book, member_lev = _member_terms(
                playbook, leverage, alt_leverage, legs, member.symbol
            )
            handle, port = await _spawn_session(
                member.symbol,
                share,
                member_lev,
                member_book,
                market=market,
                capital=capital,
                booked=min(share, capital) if legs else None,
            )
            if universe is not None:
                port.session.entry_legs = frozenset(_legs_of_symbol(legs, member.symbol))
            handles[member.symbol] = handle
            ports[member.symbol] = port
    except Exception:
        # ⛔ 부분 생성은 정리한다 — 한 종목이 실패하면 앞서 뜬 세션이 증거금을 잡은 채
        #    고아로 남는다. 만든 것을 되돌리고 예외를 그대로 올린다 (규칙 #8).
        for handle in handles.values():
            await _close_live_position(handle)
            await _drop_one(handle)
        for sym, made in engines.items():
            await _stop_engine(fund_id, market, sym, made, close=True)
        raise

    engine = RebalanceEngine(basket=basket, ledger=TwrLedger(equity=total_cash), slots=slots)
    coordinator = Coordinator(
        engine=engine,
        ports=dict(ports),  # type: ignore[arg-type]
        # ⭐ T387 — 새 펀드의 브레이크 원장 열쇠(되살릴 때 매매법 · 다리 개정이 바뀌었는지 가린다)
        core_key=brake_key(playbook, _declared_legs_revision(playbook) if legs else 0),
    )
    _attach_gate(
        coordinator,
        slots,
        halt_after_stops,
        notional_cap,
        notional_fit=notional_fit,
        brake=drawdown_brake,
        breadth=breadth_cap,
        leverage=leverage,
        legs=legs,
    )
    fund = Fund(
        legs=tuple(legs),
        legs_revision=_declared_legs_revision(playbook) if legs else 0,
        fund_id=fund_id,
        label=label,
        coordinator=coordinator,
        handles=handles,
        engines=engines,
        leverage=leverage,
        playbook=playbook,
        market=market,
        weight_mode=weight_mode,
        alt_leverage=alt_leverage,
        slots=slots,
        halt_after_stops=halt_after_stops,
        notional_cap=notional_cap,
        notional_fit=notional_fit,
        drawdown_brake=drawdown_brake,
        breadth_cap=breadth_cap,
        universe=universe,
        universe_quarter=universe_quarter,
        entry_legs=({s: _legs_of_symbol(legs, s) for s in handles} if universe is not None else {}),
    )
    FUNDS[fund.fund_id] = fund
    _watch_memory(fund)
    _log_gate(fund)
    if weight_mode == "rank60":
        # 첫 비중부터 랭크로 — 실패하면 입력 비중으로 시작하고 다음 00 UTC 에 다시 시도한다.
        await _refresh_rank(fund)
    # 첫 틱 — 앵커 모드를 정하고(계좌가 곧 펀드인가 · 펀드 밖 유휴 현금이 있나) 예산을 준다 (T285).
    await _tick(fund)
    return fund


_UNREAL_TTL = 20.0
"""handle -> (미실현손익, 포지션 증거금) · 20초. 잦은 폴링이 거래소를 안 두드리게 짧게 캐시."""

_UNREAL_CACHE = TtlCache[tuple[str, str]]("fund.unreal", _UNREAL_TTL)
"""T217 (2026-09-04): 8s 였다. 화면이 4s 폴링이라 핸들당 7.5회/분 x positionRisk(weight 5) x
6핸들 = 분당 225 였다. 20s 면 90. 미실현손익은 표시값이라 20초 지연은 문제가 아니다."""


_MARKS: dict[str, tuple[Decimal, Decimal] | None] = {}
"""판 → (표시가 · 계약 승수) — `_exchange_facts` 가 같은 조회에서 채운다(몫별 미실현 · T320)."""


def mark_and_multiplier(snap: Mapping[str, object]) -> tuple[Decimal, Decimal] | None:
    """포지션 조회에서 (표시가 · 계약 승수) — 승수 = 명목 ÷ (계약 x 표시가).

    Args:
        snap: 거래소 포지션 조회(`mark_price` · `value` · `size`).

    Returns:
        둘 다 읽히면 그 값, 아니면 None.
    """
    try:
        mark = Decimal(str(snap.get("mark_price") or "0"))
        value = abs(Decimal(str(snap.get("value") or "0")))
        size = abs(Decimal(str(snap.get("size") or "0")))
    except ArithmeticError:
        return None
    if mark <= 0 or value <= 0 or size <= 0:
        return None
    return mark, value / (size * mark)


def split_unrealized(
    shares: Sequence[TradeRecord], total: Decimal, marks: tuple[Decimal, Decimal] | None
) -> dict[str, Decimal]:
    """한 포지션의 미실현을 **몫(다리)마다** 나눈다 — 몫 계약 x (표시가 - 몫 평단) (T320 P5 · D3).

    Args:
        shares: 그 종목의 열린 몫들.
        total: 거래소 미실현(포지션 전체).
        marks: (표시가 · 계약 승수). 없으면 계약 비로 나눈다(근사 — 평단 차이를 못 본다).

    Returns:
        매매법 id → 미실현. 합은 `total` 과 같다(표시가로 잰 몫들의 차이를 계약 비로 맞춘다).
    """
    held = {item.trade_id: Decimal(item.contracts + item.add_contracts) for item in shares}
    count = sum(held.values())
    out: dict[str, Decimal] = {}
    if count <= 0:
        return out
    raw: dict[str, Decimal] = {}
    for item in shares:
        pid = item.playbook.split("@")[0]
        if marks is None:
            raw[pid] = raw.get(pid, Decimal(0)) + total * held[item.trade_id] / count
            continue
        mark, multiplier = marks
        cost = Decimal(item.contracts) * item.entry + Decimal(item.add_contracts) * (
            item.add_fill or item.entry
        )
        gain = (held[item.trade_id] * mark - cost) * multiplier * item.direction.sign
        raw[pid] = raw.get(pid, Decimal(0)) + gain
    gap = total - sum(raw.values())
    for item in shares:
        pid = item.playbook.split("@")[0]
        out[pid] = out.get(pid, raw[pid]) + gap * held[item.trade_id] / count
    return out


async def _exchange_facts(handle: str) -> tuple[str, str]:
    """세션의 (미실현 손익, 포지션 증거금) — 거래소 포지션에서 읽는다 (짧은 캐시).

    Returns:
        `(unrealised_pnl, margin)` 문자열. 포지션이 없으면 `("0", "0")`.

    Note:
        🔴 데이터는 판 단위에 이미 있다 (`position_snapshot` 의 `unrealised_pnl` · `margin`). 여기서
        그것을 펀드로 끌어올릴 뿐이다. 화면이 폴링하므로 TTL 로 거래소 호출을 아낀다.

        ⭐ 증거금을 따로 올리는 이유 (사용자 지적 2026-09-07): 종목 행의 "평가금액" 은 **배정 예산 +
        손익**이라 입금하면 주문 없이도 뛴다. 거래소가 실제로 잡고 있는 돈은 이 값이다 — 둘을 한
        열에 섞으면 입금이 곧 매수로 읽힌다.
    """
    kept = _UNREAL_CACHE.fresh(handle)
    if kept is not None:
        return kept[1]
    stale = _UNREAL_CACHE.peek(handle)
    runner = LIVE_RUNNERS.get(handle)
    unreal, margin = stale[1] if stale is not None else ("0", "0")
    if runner is not None:
        try:
            orders: Any = runner._orders  # position_snapshot 은 구체 어댑터에만 있다
            snap: dict[str, str] = await orders.position_snapshot(runner.instrument)
            unreal = str(snap.get("unrealised_pnl", "0") or "0")
            margin = str(snap.get("margin", "0") or "0")
            _MARKS[handle] = mark_and_multiplier(snap)
        except Exception:  # 조회 실패는 표시값일 뿐 — 마지막 값 유지
            pass
    return _UNREAL_CACHE.put(handle, (unreal, margin))


def _member_share_now(fund: Fund, sym: str) -> Decimal:
    """종목 하나에 펀드가 지금 든 몫 — 배정 예산 + 마지막 정산 이후 실현 손익 (표시용 · T285).

    Args:
        fund: 펀드.
        sym: 종목.

    Returns:
        예산(없으면 시드) + 정산 뒤 증분. 아직 정산이 없으면 예산 그대로.
    """
    live = SESSIONS.get(fund.handles.get(sym, ""))
    port = fund.coordinator.ports.get(sym)
    mark = fund.coordinator.marks.get(sym)
    if live is None:
        return Decimal(0)
    budget = live.session.ledger.margin_budget
    base = budget if budget is not None else live.session.ledger.seed_cash
    if port is None or mark is None:
        return base
    return base + port.realized() - mark


def engine_row(status: Mapping[str, Any], weight: str, name: str, leg: str) -> dict[str, Any]:
    """엔진 다리 종목 줄 — 세션 종목 줄과 같은 칸(화면이 같은 표에 그린다 · 순수).

    Args:
        status: 엔진 `status()`.
        weight: 바스켓 비중.
        name: 다리 짧은 이름.
        leg: 다리 매매법 id.

    Returns:
        `_per_symbol` 과 같은 꼴 + `engine`(엔진 요약 그대로).
    """
    units = _held_units(status)
    contracts = sum(int(u.get("contracts") or 0) for u in units)
    cost = sum(
        (Decimal(str(u.get("fill") or 0)) * int(u.get("contracts") or 0) for u in units),
        Decimal(0),
    )
    row: dict[str, Any] = {
        "handle": "",
        "weight": weight,
        "equity": "",
        "margin": str(status.get("margin") or ""),
        "realized": str(status.get("realized") or "0"),
        "unrealized": str(status.get("unrealized") or ""),
        "holding": contracts > 0,
        "preview": None,
        "reconciled": not status.get("findings"),
        "accounting_ok": True,
        "verified_realized": None,
        "engine": dict(status),
    }
    if contracts > 0:
        row["position"] = {
            "side": "롱",
            "leg": leg,
            "name": name,
            "entry": str((cost / contracts).quantize(Decimal("0.01"))),
            "target": "",
            "stop": str(min(Decimal(str(u.get("stop") or 0)) for u in units)),
            "opened_at": None,
            "full_ride": True,
        }
        row["shares"] = [
            {
                "leg": leg,
                "name": f"{name} {u.get('name') or u.get('key')}",
                "side": "롱",
                "entry": str(u.get("fill")),
                "stop": str(u.get("stop") or ""),
                "contracts": int(u.get("contracts") or 0),
                "opened_at": u.get("opened"),
                "unrealized": None,
                "margin": None,
                "exit": u.get("exit"),
                "exit_how": str(u.get("exit_how") or ""),
            }
            for u in units
        ]
    return row


def _held_units(status: Mapping[str, Any]) -> list[dict[str, Any]]:
    """돈이 들어간 몫들 — 유령은 빼고, 낮에 찼고 다음 마감에 몫이 될 계약은 넣는다(순수)."""
    units = [
        u
        for u in cast("list[dict[str, Any]]", status.get("units") or [])
        if not u.get("ghost") and int(u.get("contracts") or 0) > 0
    ]
    buy = cast("dict[str, Any]", status.get("buy") or {})
    if int(buy.get("filled") or 0) > 0:
        units.append(
            {
                "key": f"계단 {buy.get('slot')}",
                "name": buy.get("name"),
                "contracts": int(buy["filled"]),
                "fill": buy.get("fill") or buy.get("level"),
                "stop": buy.get("stop"),
                "opened": buy.get("filled_at"),
            }
        )
    return units


def _engine_name(fund: Fund, sym: str) -> str:
    """엔진 다리의 짧은 이름 — 선언에서 못 찾으면 빈 값."""
    leg = _engine_leg(fund.legs, sym)
    books = {b.playbook_id: b for b in load_playbooks()}
    book = books.get(leg.playbook) if leg is not None else None
    return (book.short_label or book.label) if book is not None else ""


def engine_shares() -> dict[str, list[dict[str, Any]]]:
    """엔진 다리의 보유 몫 — 첫 화면이 세션 판과 같은 꼴로 적는다 (사용자 2026-11-07).

    Returns:
        `{종목: [{name, stop, opened_at, exit, exit_how}]}`. 체결을 엔진이 아직 안 잡았으면 몫이
        비어도 이름은 있어야 하므로 손절 빈 줄 하나를 낸다 — 거래소 포지션의 다리 이름이 사라지지
        않게. `exit` · `exit_how` 는 그 몫이 팔리는 자리와 방식(엔진 요약 그대로 · T822).
        메모리만 읽는다.
    """
    out: dict[str, list[dict[str, Any]]] = {}
    for fund in FUNDS.values():
        for sym, engine in fund.engines.items():
            name = _engine_name(fund, sym) or sym
            rows: list[dict[str, Any]] = [
                {
                    "name": f"{name} {u.get('name')}".strip(),
                    "stop": str(u.get("stop") or ""),
                    "opened_at": u.get("opened"),
                    "exit": u.get("exit"),
                    "exit_how": str(u.get("exit_how") or ""),
                }
                for u in _held_units(engine.status())
            ]
            out[sym] = rows or [{"name": name, "stop": "", "opened_at": None}]
    return out


def engine_note(status: Mapping[str, Any]) -> dict[str, Any]:
    """엔진 요약 → 첫 화면 한 줄 요약(순수 · T822).

    Args:
        status: 엔진 `status()`.

    Returns:
        `{step_units, max_units, next_step, next_close}`. 걸린 지정가가 없거나 다 찼으면
        `next_step` 은 None 이다. 요약에 없는 칸은 None.
    """
    buy = cast("dict[str, Any]", status.get("buy") or {})
    pending = bool(buy) and int(buy.get("filled") or 0) < int(buy.get("contracts") or 0)
    return {
        "step_units": status.get("step_units"),
        "max_units": status.get("max_units"),
        "next_step": str(buy.get("level")) if pending else None,
        "next_close": status.get("next_close"),
    }


def engine_notes() -> dict[str, dict[str, Any]]:
    """엔진 다리마다 한 줄 요약 — 첫 화면 포지션 줄이 쓴다. 메모리만 읽는다 (T822)."""
    return {
        sym: engine_note(engine.status())
        for fund in FUNDS.values()
        for sym, engine in fund.engines.items()
    }


async def _per_symbol(fund: Fund, sym: str) -> dict[str, Any]:
    """한 종목의 상세 — 평가금액·비중·실현손익·미실현손익·현재 포지션."""
    weight_of = next(
        (str(m.weight) for m in fund.coordinator.engine.basket.members if m.symbol == sym), ""
    )
    if sym in fund.engines:
        leg = _engine_leg(fund.legs, sym)
        name = _engine_name(fund, sym)
        await fund.engines[sym].refresh()
        status = fund.engines[sym].status()
        return engine_row(status, weight_of, name or sym, "" if leg is None else leg.playbook)
    handle = fund.handles.get(sym, "")
    live = SESSIONS.get(handle)
    weight = next(
        (str(m.weight) for m in fund.coordinator.engine.basket.members if m.symbol == sym), ""
    )
    if live is None:
        return {"handle": handle, "weight": weight, "missing": True}
    session = live.session
    # ⭐ T320 — 몫이 여럿이면 `position` 이 멈춘다. 카드는 첫 몫, `shares` 는 몫 전부.
    shares = session.positions
    held = next(iter(shares), None)
    unreal, margin = await _exchange_facts(handle)
    row: dict[str, Any] = {
        "handle": handle,
        # ⚠️ equity = 배정 예산 + 마지막 정산 이후 실현 (펀드가 이 종목에 든 몫 · T285).
        #    거래소가 잡은
        #    돈은 margin 이다. 원장 equity(시드 + 누적)를 그대로 쓰면 예산 재배분이 안 보인다.
        "equity": str(_member_share_now(fund, sym)),
        "margin": margin,
        "weight": weight,
        # 🔴 재정렬(resync) 앵커 이후 실현만 — 복구 불가한 과거는 뺀다 (2026-09-01).
        "realized": str(session.ledger.realized_cash - session.realized_anchor),
        "unrealized": unreal,
        "holding": held is not None,
        # ⭐ 진입 가능성(깜빡임 · 2026-09-27) — 걸어 둔 진입 표 또는 마감 전 예비 신호.
        #    없거나 낡으면 None. ⭐ 2026-09-30 사용자 "예비 신호에도 다리 이름" — `name` 을 붙인다.
        "preview": _named_preview(session, preview_of(handle)),
        # 🔴 **원장과 거래소가 갈리면 이 종목 손익은 미확정이다** (2026-09-01 사용자
        #    신고). 두 신호를 나눠 싣는다: `reconciled` = 포지션 갈림(고아·유령·무방비),
        #    `accounting_ok` = 실현손익 회계가 거래소와 부호까지 맞나(`pnl_sign_split`).
        #    둘 중 하나라도 거짓이면 이 세션 손익은 미확정이고, 펀드 총자본·TWR 에서
        #    **동결 격리**된다 (`SessionBridge` · 벽돌 2). 화면도 회색 표식으로 그린다.
        "reconciled": session.reconciled,
        "accounting_ok": session.accounting_ok,
        # 🔴 갈렸을 때, 거래소 실측으로 귀속된 **진짜 실현손익**. 화면이 원장 허구(+21)
        #    대신 이 값(-4.22)을 그린다 — 원장 청산가 fiction 을 안 보여준다 (2026-09-01).
        "verified_realized": (
            None if session.verified_realized is None else str(session.verified_realized)
        ),
    }
    if held is not None:
        row["position"] = {
            "side": "롱" if held.direction.sign > 0 else "숏",
            # ⭐ 2026-09-30 사용자 "어떤 매매법으로 그 포지션에 들어갔는지 종목 표에서" —
            #    다리 id · 짧은 이름.
            "leg": held.playbook.split("@")[0],
            "name": leg_label(session, held.playbook),
            "entry": str(held.entry),
            "target": str(held.planned_target),
            "stop": str(held.planned_stop),
            # 🔴 **상자를 그리려면 언제 들어갔는지가 있어야 한다** (사용자 요구 2026-09-21:
            #    *"여기에도 진입가, 손절가, 박스 그려줘"*). 가격 셋만으로는 가로선밖에 못 긋는다.
            "opened_at": None if held.opened_at is None else held.opened_at.isoformat(),
            # 🔴 **목표가 익절선이 아닐 수 있다** (사용자 지적 2026-09-21: *"우리 익절선이 따로
            #    없는 거 아냐? 이게 계산되고 있어?"* — 맞다).
            #
            #    추세추종(`full_ride`)은 고정 익절이 없고 `planned_target` 은 진입+100R 짜리
            #    **자리표시자**다(RIDE_R). 그 값을 '목표' 로 적으면 화면이 "218만 달러 대기" 처럼
            #    거짓말한다 — 2026-08-24 에 RUN 차트에서 같은 지적을 받아 고쳤는데, 이 카드에는
            #    그 판단이 안 실려 있었다. 플래그를 같이 실어 화면이 가린다.
            "full_ride": session.playbook.full_ride,
        }
    if len(shares) > 1:
        # ⭐ T320 — 몫마다 한 줄. 카드 · 표가 종목 줄 아래에 그린다(D3 ①).
        row["shares"] = share_rows(
            shares,
            unreal,
            margin,
            _MARKS.get(handle),
            {item.playbook: leg_label(session, item.playbook) for item in shares},
        )
    return row


def _named_preview(session: Any, preview: dict[str, Any] | None) -> dict[str, Any] | None:
    """예비 신호에 다리 짧은 이름(`name`)을 붙인다 — 화면이 "예비 신호 · 롱 · MACD 롱" 으로 적는다.

    Args:
        session: 그 판의 세션(다리 선언을 안다).
        preview: `preview_of` 결과(`leg` = 귀속 키) 또는 None.

    Returns:
        같은 사전 + `name`. None 이면 None.
    """
    if preview is None:
        return None
    leg = str(preview.get("leg", ""))
    name = leg_label(session, leg) if leg else ""
    return {**preview, "name": name or leg.split("@")[0]}


def share_rows(
    shares: Sequence[TradeRecord],
    unreal: str,
    margin: str,
    marks: tuple[Decimal, Decimal] | None,
    names: Mapping[str, str],
) -> list[dict[str, Any]]:
    """한 종목을 나눠 쓰는 몫들의 화면 줄 (T320 · 순수).

    Args:
        shares: 열린 몫들(둘 이상).
        unreal: 거래소 미실현(포지션 전체 · 문자열).
        margin: 거래소 증거금(포지션 전체 · 문자열).
        marks: (표시가 · 계약 승수) — `split_unrealized` 가 쓴다. 없으면 계약 비로 나눈다.
        names: 귀속 키 → 다리 짧은 이름.

    Returns:
        몫마다 `{leg, name, side, entry, stop, contracts, opened_at, unrealized, margin}`.
        미실현 · 증거금을 못 나누면(거래소 값을 못 읽음) None.

    Note:
        증거금은 **진입 명목 비**로 나눈다 — 격리 증거금은 진입 명목에 비례해 잡힌다. 화면은
        몫 미실현 ÷ 몫 증거금 으로 % 를 적는다(종목 줄과 같은 자).
    """
    try:
        total: Decimal | None = Decimal(str(unreal))
    except ArithmeticError:
        total = None
    try:
        held: Decimal | None = Decimal(str(margin))
    except ArithmeticError:
        held = None
    split = split_unrealized(shares, total, marks) if total is not None else {}
    cost = {
        item.trade_id: Decimal(item.contracts) * item.entry
        + Decimal(item.add_contracts) * (item.add_fill or item.entry)
        for item in shares
    }
    cost_sum = sum(cost.values(), Decimal(0))
    step = Decimal("0.0001")
    out: list[dict[str, Any]] = []
    for item in shares:
        pid = item.playbook.split("@")[0]
        out.append(
            {
                "leg": pid,
                "name": names.get(item.playbook, pid),
                "side": "롱" if item.direction.sign > 0 else "숏",
                "entry": str(item.entry),
                "stop": str(item.planned_stop),
                "contracts": item.contracts + item.add_contracts,
                "opened_at": None if item.opened_at is None else item.opened_at.isoformat(),
                "unrealized": str(split[pid].quantize(step)) if pid in split else None,
                "margin": (
                    str((held * cost[item.trade_id] / cost_sum).quantize(step))
                    if held is not None and cost_sum > 0
                    else None
                ),
            }
        )
    return out


async def _status(fund: Fund) -> dict[str, Any]:
    """펀드 현황 — 잔고·TWR·종목별 상세 (표시용)."""
    coord = fund.coordinator
    per_symbol = {sym: await _per_symbol(fund, sym) for sym in coord.ports}
    # 🔴 **거래소와 갈린 종목** — 포지션 갈림(reconciled) 또는 회계 갈림(accounting_ok)
    #    어느 쪽이든. 이 목록이 비어 있지 않으면 그 세션들은 총자본·TWR 에서 **동결
    #    격리**돼 있고(허구 손익 제외 · 벽돌 2), 화면은 헤드라인에 경고를 그린다.
    pnl = leg_pnl(fund.legs, _boards_pnl(fund, per_symbol), coord.engine.balance)
    legs = leg_summary(fund.legs, load_playbooks())
    mismatch = [
        sym
        for sym, row in per_symbol.items()
        if row.get("reconciled") is False or row.get("accounting_ok") is False
    ]
    return {
        "fund_id": fund.fund_id,
        "label": fund.label,
        "playbook": fund.playbook,
        "market": fund.market,
        "basket": coord.engine.basket.version,
        "symbols": list(coord.engine.basket.symbols),
        "leverage": str(fund.leverage),
        "balance": str(coord.engine.balance),
        "twr_return": str(coord.engine.twr_return),
        "mismatch": mismatch,
        # 🔴 펀드 전체 낙폭 (2026-08-30 사용자 요구). RUN 별 낙폭은 판마다의 것이라
        #    백테스트 MDD(포트폴리오 곡선)와 비교가 안 된다 — 펀드 층에서 재야 같은 자다.
        "drawdown_pct": str(coord.engine.ledger.drawdown_pct),
        "max_drawdown_pct": str(coord.engine.ledger.max_drawdown_pct),
        "next_tick": _next_tick_at.isoformat() if _next_tick_at else None,
        # ⭐ 자동 앵커 (T285) — 총자본이 거래소 계좌에 맞춰졌나 · 못 맞췄으면 이유.
        "anchor": (
            None
            if fund.anchor is None and fund.anchor_skipped is None
            else {
                "mode": None if fund.anchor is None else fund.anchor.mode,
                "at": None
                if fund.anchor is None or fund.anchor.at is None
                else fund.anchor.at.isoformat(),
                "idle": None if fund.anchor is None else str(fund.anchor.idle),
                "skipped": fund.anchor_skipped,
            }
        ),
        "per_symbol": per_symbol,
        # ⭐ T758 — 분기 우주(없으면 None · 고정 바구니).
        "universe": (
            None
            if fund.universe is None
            else {
                "profile": fund.universe,
                "quarter": fund.universe_quarter,
                "entry_legs": {k: list(v) for k, v in fund.entry_legs.items()},
                "entry_zero": sorted(k for k, v in fund.entry_legs.items() if not v),
            }
        ),
        # ⭐ 다리(매매법)별 손익 — 금액 · 펀드 대비 % (사용자 2026-09-27).
        "legs": [leg | pnl.get(leg["playbook"], {}) for leg in legs],
        # ⭐ 지금 브레이크가 걸려 있나 (사용자 2026-10-09) — 다리 문과 같은 자로 판정.
        #    위 `drawdown_pct` 는 계좌(펀드 원장 · 수동 매매 포함) 낙폭이고 이것은
        #    매매법 실현만의 낙폭(T387 브레이크 원장)이다 — 한 칸에 두면 "41% 빠졌는데
        #    브레이크가 안 걸렸다" 로 읽힌다.
        "brake": brake_view(
            fund.legs,
            coord.brake_drawdown(),
            fund_brake=fund.drawdown_brake,
            own_pnl=coord.core is not None,
            names={leg["playbook"]: leg["name"] for leg in legs},
        ),
    }


def leg_summary(legs: Sequence[FundLeg], books: Sequence[Playbook]) -> list[dict[str, Any]]:
    """펀드 다리 요약 — 화면이 종목을 매매법별로 묶고 이름을 붙이는 재료 (순수 · 2026-09-27).

    Args:
        legs: 펀드의 다리들(저장본 순서 = 선언 순서).
        books: 매매법 선언들 — 짧은 이름(`short_label`)을 찾는다.

    Returns:
        `[{playbook, name, symbols, slots, exposure, isolated, entry_off}]`. 이름은
        `short_label` → `label` → 매매법 id 순으로 있는 것. 다리 없는 펀드는 빈 목록(화면이
        한 묶음으로 그린다). `entry_off` 는 선언이 신규 진입만 끈 다리(열린 포지션은 청산까지
        관리) — 화면이 칩에 표시한다(2026-12-05 · 끈 다리가 살아 있는 것으로 보였다).

    Note:
        사용자 2026-09-27: *"각 매매법마다로 그루핑되어야 할 것 같고"* — 묶음 규칙(어느 다리들이 그
        종목을 덮나)은 화면 `fundLayout.ts` 가 정한다. 여기는 사실만 싣는다.
    """
    by_id = {b.playbook_id: b for b in books}
    out: list[dict[str, Any]] = []
    for leg in legs:
        book = by_id.get(leg.playbook)
        name = (book.short_label or book.label) if book is not None else ""
        out.append(
            {
                "playbook": leg.playbook,
                "name": name or leg.playbook,
                "symbols": list(leg.symbols),
                "slots": leg.slots,
                "exposure": str(leg.exposure),
                "isolated": leg.isolated,
                "entry_off": bool(book is not None and book.entry_off),
            }
        )
    return out


@dataclass(frozen=True, slots=True)
class BoardPnl:
    """판 하나의 다리별 재료 — `leg_pnl` 의 입력(순수 계산을 위해 원장에서 꺼내 둔 값).

    Attributes:
        realized: 매매법 id → 그 매매법 귀속 매매의 실현 금액(원장 `realized_of`).
        held: 지금 들고 있는 매매의 매매법 id(없으면 None).
        unrealized: 거래소 미실현(없거나 못 읽으면 None).
    """

    realized: Mapping[str, Decimal]
    held: str | None
    unrealized: Decimal | None
    held_split: Mapping[str, Decimal] | None = None
    """몫이 여럿일 때 매매법 id → 그 몫의 미실현(`split_unrealized` · T320).

    있으면 `held` 대신 쓴다."""


def leg_pnl(
    legs: Sequence[FundLeg], boards: Sequence[BoardPnl], balance: Decimal
) -> dict[str, dict[str, str]]:
    """다리(매매법)별 손익 — 실현 + 미실현 · 금액과 펀드 대비 % (순수 · 사용자 2026-09-27).

    > *"각 매매법 별로도 옆에 손익퍼센트랑, 손익금액이 나왔으면 좋겠네."*

    Args:
        legs: 펀드 다리.
        boards: 판마다 다리별 실현 · 보유 다리 · 미실현.
        balance: 펀드 총자본 — % 의 분모.

    Returns:
        `{매매법 id: {realized, unrealized, pnl, pct}}`. 문자열 금액 · `pct` 는 펀드 총자본 대비(%).

    Note:
        🔴 % 의 분모는 **펀드 총자본**이다 — 다리들은 종목을 나눠 쓰고 자리도 겹쳐
        "그 다리만의 돈" 이 없다. 펀드 대비면 다리들의 % 를 더하면 펀드 손익 % 가 된다(더해지는 자).
        실현은 원장 전체(그 판이 생긴 뒤)다 — 표의 "실현손익" 칸은 재정렬 기준점 이후라, 재정렬한
        판이 있으면 두 값이 다를 수 있다.
    """
    out: dict[str, list[Decimal]] = {leg.playbook: [Decimal(0), Decimal(0)] for leg in legs}
    for board in boards:
        for pid, amount in board.realized.items():
            if pid in out:
                out[pid][0] += amount
        if board.held_split is not None:
            for pid, amount in board.held_split.items():
                if pid in out:
                    out[pid][1] += amount
        elif board.held in out and board.unrealized is not None:
            out[board.held][1] += board.unrealized
    result: dict[str, dict[str, str]] = {}
    for pid, (real, unreal) in out.items():
        total = real + unreal
        pct = total / balance * 100 if balance > 0 else Decimal(0)
        result[pid] = {
            "realized": str(real.quantize(Decimal("0.01"))),
            "unrealized": str(unreal.quantize(Decimal("0.01"))),
            "pnl": str(total.quantize(Decimal("0.01"))),
            "pct": str(pct.quantize(Decimal("0.01"))),
        }
    return result


def _boards_pnl(fund: Fund, per_symbol: Mapping[str, Mapping[str, Any]]) -> list[BoardPnl]:
    """판마다 다리별 실현(원장 귀속 키 앞부분 = 매매법 id) · 보유 다리 · 미실현."""
    out: list[BoardPnl] = []
    for sym, engine in fund.engines.items():  # 엔진 다리 — 엔진이 실현 누계를 안다
        leg = _engine_leg(fund.legs, sym)
        if leg is None:
            continue
        raw = per_symbol.get(sym, {}).get("unrealized")
        try:
            unreal_e = Decimal(str(raw)) if raw not in (None, "") else None
        except ArithmeticError:
            unreal_e = None
        out.append(
            BoardPnl(
                realized={leg.playbook: engine.realized()},
                held=leg.playbook if engine.held_contracts() > 0 else None,
                unrealized=unreal_e,
            )
        )
    for sym, handle in fund.handles.items():
        live = SESSIONS.get(handle)
        if live is None:
            continue
        ledger = live.session.ledger
        keys: dict[str, set[str]] = {}
        for record in ledger.records:
            keys.setdefault(record.playbook.split("@")[0], set()).add(record.playbook)
        realized = {pid: ledger.realized_of(attrs) for pid, attrs in keys.items()}
        shares = live.session.positions
        held = next(iter(shares), None)
        raw = per_symbol.get(sym, {}).get("unrealized")
        try:
            unreal = Decimal(str(raw)) if raw not in (None, "") else None
        except ArithmeticError:
            unreal = None
        out.append(
            BoardPnl(
                realized=realized,
                held=None if held is None else held.playbook.split("@")[0],
                unrealized=unreal,
                held_split=(
                    split_unrealized(shares, unreal, _MARKS.get(handle))
                    if len(shares) > 1 and unreal is not None
                    else None
                ),
            )
        )
    return out


BASKETS_CONFIG = Path(os.environ.get("BASKETS_CONFIG", "config/baskets.yml"))


def basket_block_of(market: str) -> str:
    """시장 → `config/baskets.yml` 블록 이름.

    코인 `default` · 해외주식 `foreign_stock` · 국내주식 `domestic_stock`.

    Args:
        market: 시장 이름. 모르는 이름이면 `default`.

    Returns:
        블록 이름.
    """
    try:
        group = MarketGroup.of(Market(market))
    except ValueError:
        return "default"
    if group is MarketGroup.FOREIGN_STOCK:
        return "foreign_stock"
    if group is MarketGroup.DOMESTIC_STOCK:
        return "domestic_stock"
    return "default"


def _default_basket(market: str, playbook: str = "") -> tuple[list[dict[str, str]], list[str]]:
    """기본 바스켓 (config/baskets.yml) 을 대상 거래소에 맞춰 거른다.

    Args:
        market: 거래소·시장. 코인(GATE/BINANCE)은 `default` 블록에서 testnet 에 계약이 없는 종목을
            빼고, 해외주식은 `foreign_stock`, 국내주식은 `domestic_stock` 블록을 쓴다.
        playbook: 매매법 id. `by_playbook` 에 그 매매법의 바스켓이 있고 시장 묶음(`block`)이 맞으면
            그것이 우선이다(측정된 우주 = 펀드 종목 · 2026-09-17). 없으면 묶음 블록.

    Returns:
        (남는 멤버들, 이 거래소라서 뺀 종목들). 파일이 없거나 그 묶음의 블록이 비면 둘 다 빈 목록 —
        조용히 엉뚱한 기본값(주식 펀드에 코인)을 만들지 않는다 (규칙 #8 · 2026-09-10 실측).
    """
    try:
        raw: object = yaml.safe_load(BASKETS_CONFIG.read_text(encoding="utf-8"))
    except OSError:
        return [], []
    if not isinstance(raw, dict):
        return [], []
    top = cast("dict[str, Any]", raw)
    # ⭐ 매매법별 바스켓이 있으면 그것이 우선 (2026-09-17 · T279 데모). 매매법이 측정된 우주와 펀드
    #    종목이 같아야 리더보드 성적이 그 펀드의 기대치다. 다른 시장 묶음(코인 매매법에 주식
    #    거래소)이면 안 쓴다.
    body: object = None
    if playbook:
        by_book = cast("dict[str, Any]", top.get("by_playbook") or {})
        candidate = by_book.get(playbook)
        if candidate is None:
            # ⭐ T349 — 파일에 없으면 DB 선언의 바스켓 (파일이 이긴다)
            candidate = next(
                (r.basket for r in playbook_db_source.rows() if r.playbook_id == playbook),
                None,
            )
        if isinstance(candidate, dict):
            book_spec = cast("dict[str, Any]", candidate)
            if str(book_spec.get("block", "default")) == basket_block_of(market):
                body = book_spec
    if body is None:
        body = top.get(basket_block_of(market))
    if not isinstance(body, dict):
        return [], []
    spec = cast("dict[str, Any]", body)
    by_market = cast("dict[str, Any]", spec.get("testnet_missing") or {})
    # 🔴 `testnet_missing` 은 **주문이 테스트넷으로 갈 때만** 뺀다 (2026-09-05 실계좌 첫 펀드에서
    #    NEAR 가 빠져 6종 계획이 5종으로 떴다). 실계좌(APP_ENV=live + LIVE_ORDERS=1)에는
    #    NEAR 가 있다.
    missing: set[str] = set()
    if not _orders_go_live():
        missing = {str(item) for item in cast("list[object]", by_market.get(market) or [])}
    members = [
        {"symbol": str(row["symbol"]), "weight": str(row["weight"])}
        for row in cast("list[dict[str, Any]]", spec.get("members") or [])
        if str(row["symbol"]) not in missing
    ]
    return members, sorted(missing)


def _leg_scopes() -> dict[str, list[str]]:
    """매매법별 종목 범위 `{매매법 id: 종목들}` — `config/baskets.yml by_playbook` (T291).

    Returns:
        파일이 없거나 모양이 다르면 빈 딕셔너리 — 그러면 `declared_legs` 가 "종목 범위가 없다" 로
        펀드 생성을 막는다(조용히 전 종목으로 풀지 않는다 · 규칙 #8).
    """
    try:
        raw: object = yaml.safe_load(BASKETS_CONFIG.read_text(encoding="utf-8"))
    except OSError:
        return {}
    if not isinstance(raw, dict):
        return {}
    by_book = cast("dict[str, Any]", cast("dict[str, Any]", raw).get("by_playbook") or {})
    # ⭐ T349 — DB 선언의 바스켓을 먼저 깔고 파일로 덮는다 (같은 id 는 파일이 이긴다)
    out: dict[str, list[str]] = dict(playbook_db_source.baskets())
    for name, body in by_book.items():
        if isinstance(body, dict):
            rows = cast("list[dict[str, Any]]", cast("dict[str, Any]", body).get("members") or [])
            out[str(name)] = [str(row["symbol"]) for row in rows]
    return out


def _declared_legs_revision(playbook_id: str) -> int:
    """묶음 선언의 다리 개정 번호 — 선언이 없거나 None 이면 0 (411차)."""
    wrapper = next((item for item in load_playbooks() if item.playbook_id == playbook_id), None)
    return 0 if wrapper is None or wrapper.legs_revision is None else wrapper.legs_revision


def _refresh_stored_legs(
    fund_id: str,
    playbook_id: str,
    legs: tuple[FundLeg, ...],
    stored_revision: int,
    members: Sequence[str],
) -> tuple[tuple[FundLeg, ...], int]:
    """되살릴 때 다리 개정 번호가 올랐으면 계좌 층 값을 선언에서 다시 읽는다 (411차).

    Args:
        fund_id: 펀드 식별자(로그용).
        playbook_id: 펀드가 도는 묶음 매매법.
        legs: 저장본 다리들.
        stored_revision: 저장본의 개정 번호(옛 저장본 0).
        members: 펀드 종목 — 선언 다리를 만들 때 쓴다(종목은 저장본 다리 것을 그대로 둔다).

    Returns:
        (다리들, 개정 번호). 번호가 안 올랐거나 다리가 없거나 선언이 안 맞으면 저장본 그대로.

    Note:
        ⛔ 선언이 안 맞으면(LegError) 던지지 않고 저장본으로 되살린다 — 펀드를 못 되살리면
        열린 포지션 관리까지 잃는다. 대신 오류 로그를 남긴다(규칙 #8 · 조용한 실패 금지).
    """
    declared_rev = _declared_legs_revision(playbook_id)
    if not legs or declared_rev <= stored_revision:
        return legs, stored_revision
    del members  # 🔴 종목 범위는 저장본 다리에서 받는다(아래) — 펀드 종목으로 다시 검사하지 않는다
    books = load_playbooks()
    wrapper = next((item for item in books if item.playbook_id == playbook_id), None)
    try:
        if wrapper is None:
            raise LegError(f"묶음 선언 {playbook_id!r} 이 없다")
        # 🔴 1.50.0 배포 사고(2026-11-22 · 분기 우주 펀드): 고정 바구니 범위로 다리를 다시 만들어
        #    "어느 다리에도 안 속하는 종목" 으로 거절됐다 → 저장본 범위 그대로 값만 다시 읽는다.
        # ⭐ T973 — 분기 우주 펀드는 선언에 새로 든 다리도 붙인다(종목은 우주 점검이 판을 띄울 때).
        declared = redeclared_legs(wrapper, books, legs, append_new=wrapper.universe is not None)
    except LegError as exc:
        _events.error(
            "fund_legs_refresh_failed",
            payload={
                "fund_id": fund_id,
                "from": stored_revision,
                "to": declared_rev,
                "error": str(exc)[:300],
                "note": "선언이 안 맞아 저장본 다리로 되살렸다 — 새 다리 값이 안 들어갔다",
            },
        )
        return legs, stored_revision
    fresh, notes = refresh_legs(legs, declared)
    added = new_member_legs(legs, declared)
    if added:  # ⭐ T973 — 우주 펀드에 새 다리(종목 없이 · 우주 점검이 판을 띄울 때 붙음)
        fresh = (*fresh, *added)
        notes = (*notes, *(f"{leg.attribution}: 새 다리 붙음(종목은 우주 점검이)" for leg in added))
    _events.warning(
        "fund_legs_refreshed",
        payload={
            "fund_id": fund_id,
            "from": stored_revision,
            "to": declared_rev,
            "changes": list(notes) or ["값 변화 없음"],
        },
    )
    return fresh, declared_rev


def _legs_for(
    playbook_id: str,
    members: Sequence[str],
    scopes: Mapping[str, Sequence[str]] | None = None,
) -> tuple[FundLeg, ...]:
    """그 매매법이 다리로 나뉘는 묶음이면 다리들을 만든다 — 아니면 빈 튜플 (T291).

    Args:
        playbook_id: 펀드가 고른 매매법.
        members: 펀드의 종목.
        scopes: 다리별 종목 범위. None 이면 `baskets.yml by_playbook`(고정 바구니) ·
            우주 펀드는 스냅샷.

    Returns:
        다리들. `split_legs` 가 아닌 매매법(지금까지의 전부)은 빈 튜플.

    Raises:
        HTTPException: 400 — 다리 선언이 서로 안 맞는다(자리 수·배율·종목 범위).
    """
    books = load_playbooks()
    wrapper = next((item for item in books if item.playbook_id == playbook_id), None)
    if wrapper is None or not wrapper.split_legs:
        return ()
    try:
        scope = _leg_scopes() if scopes is None else {k: list(v) for k, v in scopes.items()}
        return declared_legs(wrapper, books, scope, members)
    except LegError as exc:
        raise HTTPException(400, f"다리 선언이 맞지 않는다: {exc}") from exc


@router.get("/defaults")
async def defaults(market: str = "GATE", playbook: str = "") -> dict[str, Any]:
    """펀드 생성 폼의 기본값 — 화면 하드코딩의 대체 (T63 ②).

    Args:
        market: 대상 거래소. 그 testnet 에 없는 종목은 걸러서 준다.
        playbook: 고른 매매법 — 매매법별 바스켓(`baskets.yml by_playbook`)이 있으면 그것을
            준다(2026-09-17). 비면 기본 매매법.

    Returns:
        `{playbook, leverage, members, missing}`. `missing` 은 걸러진 종목 — 화면이
        "실계좌에선 포함" 안내를 그릴 수 있다.

    Note:
        바스켓 SSoT 는 config/baskets.yml 이다. 화면 상수("코어4")가 낡아 실제 라이브
        6종과 어긋났던 것이 이 엔드포인트가 생긴 이유다 (T63 §0).

        🔴 **배율도 같은 이유로 여기서 준다** (2026-08-30). 화면에 리터럴 `3` 이
        박혀 있어서 6x 로 측정한 1.3.0 을 골라도 3 이 떴다 — 문서와 화면이 다른 값을
        말하면 사람이 손으로 고치다 틀리고, 성적이 어느 배율의 것인지 모르게 된다.
    """
    members, missing = _default_basket(market, playbook)
    book = playbook or default_playbook()
    found = next((item for item in load_playbooks() if item.playbook_id == book), None)
    return {
        "playbook": book,
        "leverage": None if found is None or found.leverage is None else str(found.leverage),
        "members": members,
        "missing": missing,
        "universe": None if found is None else found.universe,
    }


def _floor_cents(value: Decimal) -> Decimal:
    """센트 아래를 버린다 · 음수는 0 — "전액" 이 문을 한 푼도 넘지 않게."""
    return max(value, Decimal(0)).quantize(Decimal("0.01"), rounding=ROUND_DOWN)


@router.get("/room")
async def room(market: str = "GATE") -> dict[str, Any]:
    """전액 단추가 넣을 값 — 지금 펀드 생성 · 입금이 받을 수 있는 최대 (사용자 2026-10-02).

    사용자: *"펀드 생성이나 자금 추가 할 때 '전액' 을 선택할 수 있게 해줘."*

    Args:
        market: 거래소.

    Returns:
        `{market, total, budgets, create_max, pooled, deposit_max}` — 금액은 문자열(USDT).
        `create_max` = 계좌 총액 - 같은 거래소 열린 판들의 예산 합(판 예산 문과 같은 자 ·
        `budget_facts`). `deposit_max` = 계좌 총액 - 같은 거래소 세션 원장 합(입금 문과 같은 자 ·
        `_account_headroom`). 둘 다 센트 아래를 버린다(종목 예산이 센트 내림이라 합이 넘지 않는다).
        못 읽으면 그 칸은 None.

    Raises:
        HTTPException: 모르는 거래소면 400 · 주문 어댑터를 못 얻으면 503.

    Note:
        두 값이 다른 까닭: 판을 띄우는 문은 **판 예산**(margin_budget)을, 입금 문은 **원장
        평가금**(equity)을 계좌 총액과 견준다. 화면이 하나의 숫자로 둘을 채우면 한쪽 문이
        막는다. 증거금 계좌가 아닌 시장(주식 페이퍼)은 판 예산 문이 없어 `create_max` 를 그
        계좌 현금으로 준다.
    """
    from updown.apps.api.exchange import _orders_adapter  # pyright: ignore[reportPrivateUsage]

    try:
        venue = Market(market)
    except ValueError as exc:
        raise HTTPException(400, f"모르는 거래소다: {market}") from exc
    orders = _orders_adapter(market)
    out: dict[str, Any] = {
        "market": venue.value,
        "total": None,
        "budgets": None,
        "create_max": None,
        "pooled": None,
        "deposit_max": None,
    }
    facts = await budget_facts(orders, venue)
    if facts is not None:
        total, taken = facts
        out |= {
            "total": str(total.quantize(Decimal("0.01"))),
            "budgets": str(taken.quantize(Decimal("0.01"))),
            "create_max": str(_floor_cents(total - taken)),
        }
    else:
        try:
            cash = Decimal(str((await orders.get_balance()).cash))
            out |= {
                "total": str(cash.quantize(Decimal("0.01"))),
                "create_max": str(_floor_cents(cash)),
            }
        except Exception as exc:
            _logger.warning("fund_room_unavailable: %s %s", market, str(exc)[:160])
    head = await _account_headroom(venue.value)
    if head is not None:
        total_h, pooled = head
        out |= {
            "pooled": str(pooled.quantize(Decimal("0.01"))),
            "deposit_max": str(_floor_cents(total_h - pooled)),
        }
        if out["total"] is None:
            out["total"] = str(total_h.quantize(Decimal("0.01")))
    return out


def fallback_leverage(market: Market) -> str:
    """선언도 페이로드도 없을 때의 펀드 배율.

    옛 판들의 값 3 을 유지하되, 능력표가 배율을 막는 시장(주식 현물)은 1 이다 — 3 이면
    원장이 거절해 펀드 생성이 "일부 롤백됨" 으로 끝난다 (T271 실측 2026-09-10 · 채팅
    위저드로 NASDAQ 펀드를 만들다 발견).

    Args:
        market: 펀드가 나갈 시장.

    Returns:
        배율 문자열 — `Decimal` 로 바로 읽는다.
    """
    return "3" if capabilities_of(market).leverage_allowed else "1"


@router.post("")
async def create(request: Request, payload: Annotated[dict[str, Any], Body()]) -> dict[str, Any]:
    """펀드를 만든다 — 바스켓·시작자본·레버리지.

    Args:
        request: 요청 — 이 매매법으로 펀드를 열 권한을 본다 (T230).
        payload: `{label, total_cash, leverage, playbook, market, members: [{symbol, weight}]}`.
            `market` 은 GATE(기본)/BINANCE — 펀드의 모든 세션이 그 거래소로 나간다 (T62 P3b).

    Returns:
        펀드 현황.

    Raises:
        HTTPException: 바스켓/값이 잘못됐으면 400.
    """
    try:
        members = as_members(
            [(str(m["symbol"]), Decimal(str(m["weight"]))) for m in payload.get("members", [])]
        )
        basket = Basket(members, version=str(payload.get("basket_version", "v1")))
        total = Decimal(str(payload.get("total_cash", "0")))
    except (KeyError, ArithmeticError, ValueError) as exc:
        raise HTTPException(400, f"펀드 정의가 잘못됐다: {exc}") from exc
    if total <= 0:
        raise HTTPException(400, f"시작 자본이 0 이하다: {total}")
    book = str(payload.get("playbook") or default_playbook())
    require_playbook_trade(request, (book,))  # T230 — 이 매매법으로 펀드를 열 권한
    require_market_trade(request, Market(str(payload.get("market") or Market.GATE.value)))  # T242
    # 🔴 **배율을 안 주면 매매법이 선언한 값을 쓴다** (2026-08-30). 리터럴 `3` 이
    #    여기 박혀 있어서, 6x 에서 측정한 1.3.0 을 배율 없이 만들면 조용히 3x 로 떴다.
    #    ⛔ 선언이 없는 매매법에서만 3 으로 떨어진다 (옛 판들의 값 — 동작 불변).
    declared_book = next((item for item in load_playbooks() if item.playbook_id == book), None)
    declared = None if declared_book is None else declared_book.leverage
    # ⭐ T758 — 분기 우주: 종목은 그 분기 스냅샷이 정한다(화면 바구니는 쓰지 않는다).
    universe = None if declared_book is None else declared_book.universe
    universe_quarter: str | None = None
    universe_scopes: dict[str, tuple[str, ...]] | None = None
    if universe is not None and declared_book is not None:
        q = quarter_start(datetime.now(UTC).date())
        found = await _universe_legs(universe, q)
        if found is None:
            raise HTTPException(
                409, f"{q} 분기 우주 스냅샷이 아직 없다 — 엔진 잡(universe_snapshot)을 확인한다"
            )
        universe_scopes = {k: v for k, v in found.items() if k in declared_book.bundle}
        wanted = sorted({sym for v in universe_scopes.values() for sym in v})
        if not wanted:
            raise HTTPException(409, f"{q} 스냅샷에 이 묶음 다리의 종목이 없다")
        basket = Basket(
            as_members([(sym, Decimal(1)) for sym in wanted]), version=f"universe:{q.isoformat()}"
        )
        universe_quarter = q.isoformat()
    # ⭐ 배분 방식·알트 배율도 배율과 같은 규칙이다 (T202 중 발견) — 페이로드가 없으면
    #    **매매법 선언을 쓴다**. 화면에 입력칸이 없어서 2.0.0 을 골라도 static 으로
    #    뜨던 함정을 선언 폴백으로 막는다. 페이로드가 명시하면 그쪽이 이긴다.
    declared_mode = None if declared_book is None else declared_book.weight_mode
    declared_alt = None if declared_book is None else declared_book.alt_leverage
    # ⭐ P3(T279 83차) — 자리 수·연속 손절 정지도 매매법 선언이 기본이고 페이로드가 명시하면
    #    그쪽이다.
    #    `weight_mode` 가 slots 가 아니면 자리 배분은 꺼진다(선언 실수로 두 모형이 섞이지 않게).
    mode = str(payload.get("weight_mode") or declared_mode or "static")
    slots = int(payload.get("slots") or (0 if declared_book is None else declared_book.slots) or 0)
    halt = int(
        payload.get("halt_after_stops")
        or (0 if declared_book is None else declared_book.halt_after_stops)
        or 0
    )
    raw_cap = payload.get("notional_cap")
    notional_cap = (
        (None if declared_book is None else declared_book.notional_cap)
        if raw_cap in (None, "")
        else Decimal(str(raw_cap))
    )
    # ⭐ T286 — 줄여서 진입 · 낙폭 브레이크. 화면에 입력칸이 없으므로 **선언이 유일한 출처**다.
    notional_fit = bool(
        payload.get("notional_fit")
        if payload.get("notional_fit") is not None
        else (False if declared_book is None else declared_book.notional_fit)
    )
    drawdown_brake = None if declared_book is None else declared_book.drawdown_brake
    breadth_cap = (
        None if declared_book is None else declared_book.breadth_cap
    )  # T289 · 선언이 유일한 출처
    if mode == "slots" and slots <= 0:
        raise HTTPException(400, "weight_mode 가 slots 인데 slots 가 없다 — 매매법 선언을 본다")
    raw_alt = payload.get("alt_leverage")
    fallback = fallback_leverage(Market(str(payload.get("market") or Market.GATE.value)))
    # ⭐ T291 — 다리로 나뉘는 묶음이면 다리를 만든다(선언이 안 맞으면 여기서 400 · 세션 띄우기 전).
    legs = _legs_for(book, list(basket.symbols), universe_scopes)
    if legs and mode != "slots":
        # 조용히 문 하나짜리 묶음으로 뜨면 두 다리가 자리·상한을 나눠 써 측정과 다른 매매법이 된다.
        raise HTTPException(400, "다리로 나뉘는 매매법은 자리 배분(weight_mode: slots)이어야 한다")
    try:
        # 🔴 **브라우저가 끊어도 생성은 끝까지 간다** (2026-09-05 실측). 느린 서버에서 종목당
        #    15초라 6종목이 20초 시한을 넘겼고, 클라이언트가 연결을 닫자(nginx 499) 요청 태스크가
        #    취소돼 만든 판 4개를 롤백했다 — 사람 눈엔 "펀드 생성이 안 된다". shield 로 생성
        #    태스크를 요청 수명에서 떼어 낸다. 결과는 어차피 화면 폴링(`GET /rebalancer`)이
        #    보여 준다.
        fund = await asyncio.shield(
            _create_fund(
                basket=basket,
                total_cash=total,
                leverage=Decimal(str(payload.get("leverage") or declared or fallback)),
                playbook=book,
                label=str(payload.get("label", "리밸런싱 펀드")),
                market=str(payload.get("market", "GATE")),
                weight_mode=mode,
                alt_leverage=(declared_alt if raw_alt in (None, "") else Decimal(str(raw_alt))),
                slots=slots if mode == "slots" else 0,
                halt_after_stops=halt,
                notional_cap=notional_cap if mode == "slots" else None,
                notional_fit=notional_fit if mode == "slots" else False,
                drawdown_brake=drawdown_brake,
                breadth_cap=breadth_cap if mode == "slots" else None,
                legs=legs,
                universe=universe,
                universe_quarter=universe_quarter,
            )
        )
    except HTTPException:
        raise
    except Exception as exc:
        # 🔴 거래소에 없는 종목(testnet 에 ZEC/NEAR 없음) 등은 500 이 아니라 이유를 준다.
        #    부분 생성은 _create_fund 가 이미 정리했다 (규칙 #8).
        raise HTTPException(400, f"펀드 생성 실패 (일부 롤백됨): {exc}") from exc
    return await _status(fund)


@router.get("")
async def listing() -> dict[str, Any]:
    """도는 펀드 전부 — 콘솔이 RUN 위에 이 목록을 그린다 (T61 별도 취급).

    Returns:
        `{funds: [펀드 현황...]}`.
    """
    touch()  # 누가 펀드 화면을 보고 있다 — 진입 가능성 계산을 깨운다(`preview.py`)
    return {"funds": [await _status(fund) for fund in FUNDS.values()]}


MEMBER_BARS = 90
"""상세보기가 그리는 봉 수 (기본)."""
MEMBER_FRAMES = (Timeframe.H1, Timeframe.H4, Timeframe.D1)
"""상세보기가 고를 수 있는 시간축 — 화면이 한 번에 바꾼다.

사용자 2026-09-27: *"일괄로 1시간봉, 4시간봉 등을 선택해서 볼 수 있으면 좋겠어."*
"""
MEMBERS_TTL_S = 300.0
"""상세 응답 기억 시간 — 종목마다 브로커 일봉이라 폴링마다 부르지 않는다."""
_MEMBERS_CACHE = TtlCache[dict[str, Any]]("fund.members", MEMBERS_TTL_S)


def bar_changes(closes: Sequence[Decimal]) -> dict[str, str | None]:
    """마지막 종가 기준 1일·5일 등락(%) — 상세 카드의 상태 한 줄 (순수 · T261).

    Args:
        closes: 일봉 종가 오름차순.

    Returns:
        `{last, change_1d_pct, change_5d_pct}` — 봉이 모자라면 그 칸은 None.
    """

    def _pct(back: int) -> str | None:
        if len(closes) <= back or closes[-1 - back] == 0:
            return None
        return str(((closes[-1] / closes[-1 - back]) - 1) * 100)

    return {
        "last": str(closes[-1]) if closes else None,
        "change_1d_pct": _pct(1),
        "change_5d_pct": _pct(5),
    }


def time_changes(stamps: Sequence[datetime], closes: Sequence[Decimal]) -> dict[str, str | None]:
    """마지막 종가 기준 1일 · 5일 등락(%) — **시각으로** 잰다 (순수 · 2026-09-27).

    Args:
        stamps: 봉 시작 시각 오름차순.
        closes: 같은 순서의 종가.

    Returns:
        `{last, change_1d_pct, change_5d_pct}` — 그만큼 거슬러 갈 봉이 없으면 그 칸은 None.

    Note:
        시간축을 고르게 되면서(1시간 · 4시간 · 일봉) "1일" 이 "1봉 전" 이 아니게 됐다. 마지막 봉
        시작에서 하루(닷새) 전 이하인 가장 늦은 봉과 견준다 — 일봉이면 `bar_changes` 와 같다.
    """
    out: dict[str, str | None] = {
        "last": str(closes[-1]) if closes else None,
        "change_1d_pct": None,
        "change_5d_pct": None,
    }
    if not closes:
        return out
    for days, key in ((1, "change_1d_pct"), (5, "change_5d_pct")):
        target = stamps[-1] - timedelta(days=days)
        back = [i for i, t in enumerate(stamps) if t <= target]
        if back and closes[back[-1]] != 0:
            out[key] = str(((closes[-1] / closes[back[-1]]) - 1) * 100)
    return out


def member_frame(raw: str) -> Timeframe:
    """상세보기 시간축 문자열 → `Timeframe` — 고를 수 있는 것만.

    Args:
        raw: `1h` · `4h` · `1d`.

    Returns:
        시간축.

    Raises:
        HTTPException: 400 — 목록 밖.
    """
    for frame in MEMBER_FRAMES:
        if frame.value == raw:
            return frame
    allowed = ", ".join(f.value for f in MEMBER_FRAMES)
    raise HTTPException(400, f"상세보기 시간축은 {allowed} 중 하나 — 받은 값 {raw!r}")


@router.get("/{fund_id}/members")
async def members(
    fund_id: str, bars: int = MEMBER_BARS, timeframe: str = Timeframe.D1.value
) -> dict[str, Any]:
    """펀드 종목 상세 — 종목마다 마감 봉과 간단한 상태 (사용자 요구 2026-09-10 "상세보기").

    Args:
        fund_id: 펀드 id.
        bars: 봉 수 (10~250).
        timeframe: 시간축 — `1h` · `4h` · `1d`(기본 · 전과 같다). 화면이 카드 전부를 한 번에 바꾼다
            (사용자 2026-09-27).

    Returns:
        `{fund_id, market, at, members: [{symbol, weight, equity, holding, position, unrealized,
        last, change_1d_pct, change_5d_pct, bars: [{time, open, high, low, close, volume}]}]}`.
        봉을 못 받은 종목은 `bars` 가 비고 `bars_error` 에 이유가 있다.

    Raises:
        HTTPException: 404 — 펀드가 없다.
    """
    fund = _fund_or_404(fund_id)
    frame = member_frame(timeframe)
    wanted = max(10, min(int(bars), 250))
    key = f"{fund_id}:{frame.value}:{wanted}"
    cached = _MEMBERS_CACHE.get(key)
    if cached is not None:
        return cached
    market = Market(fund.market)
    end = datetime.now(UTC)
    span = interval(frame)
    # 일봉이면 전과 같다(봉 수 x 1.6 일 + 7일 — 휴장 · 빠진 봉 여유).
    start = end - span * int(wanted * 1.6) - timedelta(days=7)
    rows: list[dict[str, Any]] = []
    async with MarketDataProvider() as provider:
        adapter = provider.adapter_for(market)
        for sym in fund.coordinator.engine.basket.symbols:
            leg = await _per_symbol(fund, sym)
            candles: list[Any] = []
            try:
                candles = list(
                    await adapter.get_candles(instrument_of(sym, market), frame, start, end)
                )
            except Exception as exc:
                leg["bars_error"] = str(exc)[:120]
            # 마지막 봉이 아직 진행 중이면 뺀다 — 형성 중인 봉을 마감처럼 그리지 않는다.
            if candles and candles[-1].ts + span > end:
                candles = candles[:-1]
            closed = candles[-wanted:]
            rows.append(
                {
                    **leg,
                    "symbol": sym,
                    **time_changes([c.ts for c in closed], [c.close for c in closed]),
                    "bars": [
                        {
                            "time": int(c.ts.timestamp()),
                            "open": str(c.open),
                            "high": str(c.high),
                            "low": str(c.low),
                            "close": str(c.close),
                            "volume": str(c.volume),
                        }
                        for c in closed
                    ],
                }
            )
    body: dict[str, Any] = {
        "fund_id": fund.fund_id,
        "market": market.value,
        "at": end.isoformat(),
        "timeframe": frame.value,
        "members": rows,
    }
    _MEMBERS_CACHE.put(key, body)
    return body


@router.get("/{fund_id}")
async def status(fund_id: str) -> dict[str, Any]:
    """펀드 현황.

    Args:
        fund_id: 펀드 id.

    Returns:
        예산·잔고·TWR·세션 목록.

    Raises:
        HTTPException: 404 — 펀드가 없다.
    """
    fund = _fund_or_404(fund_id)
    return await _status(fund)


@router.post("/{fund_id}/tick")
async def tick(fund_id: str) -> dict[str, Any]:
    """한 주기 리밸런싱을 **수동으로** 돈다 — 각 세션 예산 갱신 (주문 아님).

    Args:
        fund_id: 펀드 id.

    Returns:
        새 예산·잔고 등 이번 틱의 보고.

    Raises:
        HTTPException: 404 — 펀드가 없다.

    Note:
        자동 4h 루프는 testnet 검증 뒤에 켠다. 그전엔 이 수동 틱으로 동작을 확인한다.
    """
    async with _fund_locked(fund_id) as fund:  # T563 — 전환 · 편집과 겹치지 않게
        report = await _tick(fund)
    return {
        "budgets": {s: str(b) for s, b in report.budgets.items()},
        "balance": str(report.balance),
        "twr_return": str(report.twr_return),
        "missing": list(report.missing),
        "winding_down": list(report.winding_down),
    }


@router.delete("/{fund_id}")
async def drop(fund_id: str) -> dict[str, Any]:
    """펀드를 접는다 — 세션을 전부 청산·정리하고 정의 파일은 `archive/` 로 **보관** (T266).

    Args:
        fund_id: 펀드 id.

    Returns:
        `{dropped, sessions}` — 지운 펀드와 거둔 세션 핸들.

    Raises:
        HTTPException: 404 — 펀드가 없다.

    Note:
        🔴 세션의 열린 포지션까지 닫는다 (`_close_live_position`) — 러너만 죽이면 거래소에
        관리자 없는 포지션이 남는다.
    """
    # T563 — 도는 전환 · 편집이 끝난 뒤에 접는다(락 안에서 저장소에서 뺀다).
    async with _fund_locked(fund_id, pop=True) as fund:
        for handle in fund.handles.values():
            await _close_live_position(handle)
            await _drop_one(handle)
        for sym, engine in list(fund.engines.items()):
            await _stop_engine(fund_id, fund.market, sym, engine, close=True)
        _archive_fund_file(fund_id)
    return {"dropped": fund_id, "sessions": list(fund.handles.values())}


@router.put("/{fund_id}/basket")
async def edit_basket(fund_id: str, payload: Annotated[dict[str, Any], Body()]) -> dict[str, Any]:
    """바스켓을 바꾼다 — 본문은 `_edit_basket` · 브라우저가 끊어도 끝까지 간다 (1.17.1 · shield).

    Note:
        종목을 넣고 빼며 세션을 띄우고 청산한다 — 도중에 취소되면 청산만 되고 새 세션은 안 뜬
        펀드가 남는다. `change_playbook` 과 같은 이유로 요청 수명에서 떼어 낸다.
    """
    return await asyncio.shield(_edit_basket(fund_id, payload))


async def _edit_basket(fund_id: str, payload: Mapping[str, Any]) -> dict[str, Any]:
    """바스켓을 바꾼다 — 펀드 락 안에서 `_edit_basket_locked` (T563 · 전환 · 틱과 겹치지 않게)."""
    _fund_or_404(fund_id)  # 없는 펀드는 기다리지 않는다
    async with _fund_lock(fund_id):
        return await _edit_basket_locked(fund_id, payload)


async def _edit_basket_locked(fund_id: str, payload: Mapping[str, Any]) -> dict[str, Any]:
    """바스켓을 바꾼다 — 종목 추가/제거 + 비중 조절 (동적, 무중단).

    Args:
        fund_id: 펀드.
        payload: `{members: [{symbol, weight}], basket_version}`. 새 구성 전체.

    Returns:
        갱신된 펀드 현황.

    Raises:
        HTTPException: 404 펀드 없음 · 400 바스켓 정의 오류 또는 종목 추가 실패(되돌림).

    Note:
        🔴 새 종목은 지금 잔고에서 비중대로 세션을 띄우고, 빠진 종목은 청산·정리한다. 남은
        종목은 다음 진입부터 새 비중을 쓴다 (보유 중 강제 리사이즈 안 함 — 설계 B). basket 버전을
        올려 바꾸기 전/후 성과를 안 섞는다. 추가가 실패하면 방금 띄운 세션만 되돌리고 펀드는 그대로.
    """
    fund = _fund_or_404(fund_id)
    try:
        members = as_members(
            [(str(m["symbol"]), Decimal(str(m["weight"]))) for m in payload.get("members", [])]
        )
        new_basket = Basket(members, version=str(payload.get("basket_version", "v2")))
    except (KeyError, ArithmeticError, ValueError, BasketError) as exc:
        raise HTTPException(400, f"바스켓 정의가 잘못됐다: {exc}") from exc

    engine = fund.coordinator.engine
    old_basket = engine.basket
    old = set(old_basket.symbols)
    new = set(new_basket.symbols)
    # ⭐ T291 — 다리 펀드는 새 종목 구성으로 다리의 종목 범위를 다시 낸다(어느 다리에도 안 속하는
    #    종목이 있으면 여기서 400 · 아무것도 건드리기 전). 계좌 층 값은 **돌던 다리의 것**을 지킨다.
    old_legs = fund.legs
    if old_legs:
        fresh = {leg.playbook: leg for leg in _legs_for(fund.playbook, list(new_basket.symbols))}
        if set(fresh) != {leg.playbook for leg in old_legs}:
            raise HTTPException(400, "이 종목 구성으로는 다리 하나가 비게 된다")
        fund.legs = tuple(replace(leg, symbols=fresh[leg.playbook].symbols) for leg in old_legs)

    # 🔴 순서: **빠진 종목 청산 → 틱 → 새 종목 스폰 → 빠진 세션 정리** (T285 · 2026-09-17).
    #    빠진 종목의 강제 청산 손익이 원장에 적힌 뒤에 틱이 돌아야 그 증분이 총자본에 든다(정리는
    #    `release` 라 그 뒤 실현도 다음 틱이 흡수한다). 총자본은 펀드가 들고 세션은
    #    증분만 보고하므로 스폰 순서가 돈을 만들지 않는다(2026-08-25 "허공에서 +12.5%" 는
    #    평가금액 합산 구조의 결함이었다).
    #    새 멤버 예산은 틱이 낸 것 · 기존 멤버는 보유 중이면 다음 진입부터(설계 B).
    for sym in old - new:
        handle = fund.handles.get(sym, "")
        if handle:
            await _close_live_position(handle)
    engine.basket = new_basket
    report = await _tick(fund)

    added: list[str] = []
    try:
        for member in new_basket.members:
            if member.symbol in old:
                continue
            engine_leg = _engine_leg(fund.legs, member.symbol)
            if engine_leg is not None:
                fund.engines[member.symbol] = await _spawn_engine(
                    fund.fund_id, engine_leg, member.symbol, fund.market
                )
                fund.coordinator.ports[member.symbol] = fund.engines[member.symbol]
                added.append(member.symbol)
                continue
            share = report.budgets.get(member.symbol, Decimal(0))
            # 🔴 몫(capital · 원장 걷기 시작점)은 생성 · 전환과 같게 넘긴다 (1.17.1) —
            #    빠뜨리면 원장이 예산에서 시작해 원장 합이 계좌보다 커 보인다(`wallet_drift`).
            capital = member_share(engine.balance, member.weight, new_basket.weight_sum)
            member_book, member_lev = _member_terms(
                fund.playbook, fund.leverage, fund.alt_leverage, fund.legs, member.symbol
            )
            handle, port = await _spawn_session(
                member.symbol,
                share,
                member_lev,
                member_book,
                market=fund.market,
                capital=capital,
                booked=min(share, capital) if fund.legs else None,
            )
            fund.handles[member.symbol] = handle
            fund.coordinator.ports[member.symbol] = port  # type: ignore[index]
            added.append(member.symbol)
        _reattach_gate(fund)  # 새 세션에도
    except Exception as exc:
        for sym in added:  # 방금 띄운 것만 되돌린다 — 펀드는 그대로
            handle = fund.handles.pop(sym, "")
            fund.coordinator.ports.pop(sym, None)
            if handle:
                await _close_live_position(handle)
                await _drop_one(handle)
            made = fund.engines.pop(sym, None)
            if made is not None:
                await _stop_engine(fund.fund_id, fund.market, sym, made, close=True)
        engine.basket = old_basket  # 바스켓·예산도 원상 복구
        fund.legs = old_legs
        _reattach_gate(fund)
        fund.coordinator.tick()
        raise HTTPException(400, f"종목 추가 실패 (되돌림): {exc}") from exc

    for sym in old - new:  # 빠진 종목 정리 (청산은 위에서 · 미정산 증분은 release 가 다음 틱으로)
        handle = fund.handles.pop(sym, "")
        fund.coordinator.release(sym)
        if handle:
            await _drop_one(handle)

    # T852 F1 — 사람이 구성을 새로 정했다. 복원 때 못 떠서 적어 둔 멤버는 이 구성에 들어 있으면
    # 위에서 새로 떴고, 없으면 뺀 것이다 — 어느 쪽이든 더 들고 있을 것이 없다.
    fund.absent.clear()
    _save_fund(fund)
    return await _status(fund)


def _widened_basket(
    current: Basket, new_pb: str, market: str, payload: Mapping[str, Any]
) -> Basket | None:
    """매매법을 바꿀 때 **넓힐 종목 구성** — 없으면 None(지금 종목 그대로 · T304).

    Args:
        current: 지금 바스켓.
        new_pb: 새 매매법 id.
        market: 펀드 거래소 — 선언 바스켓을 그 거래소에 맞춰 거른다.
        payload: 요청 본문. `members: [{symbol, weight}]` 가 있으면 그것이 이긴다.

    Returns:
        새 바스켓(지금 종목을 **전부 포함**하고 더 넓다) 또는 None.

    Raises:
        HTTPException: 400 — `members` 가 잘못됐거나 지금 종목을 빼려는 경우
            (빼기는 바스켓 편집으로).

    Note:
        🔴 **빼지 않는다.** 종목을 빼면 그 포지션을 닫아야 하는데 매매법 전환은 무중단 이어받기다 —
        빼기는 `PUT /basket` 이 청산 순서까지 맞춰 한다. 요청에 `members` 가 없으면 새 매매법이
        **다리 묶음**일 때만 선언 바스켓(`baskets.yml by_playbook`)으로 넓힌다 —
        추세추종+삼각수렴(18종)
        → 혼합 2.0.0-V(40종)처럼 새 다리의 종목이 지금 펀드에 하나도 없으면 다리를 낼 수 없어서다.
        선언 바스켓이 지금 종목을 다 포함하지 않으면 넓히지 않는다(추측하지 않는다).
    """
    raw = payload.get("members")
    explicit = raw is not None
    if explicit:
        try:
            rows = [
                (str(m["symbol"]), Decimal(str(m["weight"])))
                for m in cast("list[dict[str, Any]]", raw)
            ]
        except (KeyError, TypeError, ArithmeticError) as exc:
            raise HTTPException(400, f"members 가 잘못됐다: {exc}") from exc
    else:
        declared = next((p for p in load_playbooks() if p.playbook_id == new_pb), None)
        if declared is None or not declared.split_legs:
            return None
        found, _ = _default_basket(market, new_pb)
        if not found:
            return None
        rows = [(row["symbol"], Decimal(row["weight"])) for row in found]
    try:
        widened = Basket(
            as_members(rows), version=str(payload.get("basket_version") or f"{new_pb}-wide")
        )
    except (ValueError, BasketError) as exc:
        raise HTTPException(400, f"members 가 잘못됐다: {exc}") from exc
    old, new = set(current.symbols), set(widened.symbols)
    if not old <= new:
        if explicit:
            gone = ", ".join(sorted(old - new))
            raise HTTPException(
                400, f"매매법 전환은 종목을 빼지 않는다({gone}) — 바스켓 편집으로 먼저 뺀다"
            )
        return None
    return None if new == old else widened


@router.put("/{fund_id}/playbook")
async def change_playbook(
    request: Request, fund_id: str, payload: Annotated[dict[str, Any], Body()]
) -> dict[str, Any]:
    """전략(매매법)을 바꾼다 — 본문은 `_change_playbook` · 브라우저가 끊어도 끝까지 간다.

    Note:
        🔴 **shield** (2026-09-24 · 1.17.1). 혼합 2.0.0-V 로 바꾸며 40종을 띄우느라 2분 반 걸렸고,
        화면(20초 시한)이 먼저 끊어 nginx 499 가 났다. 이번엔 서버가 끝까지 갔지만 요청 태스크가
        취소되면 옛 러너는 거둬졌는데 새 세션은 일부만 뜬 **반쯤 바뀐 펀드**가 남는다 — 생성
        (`create`)이 2026-09-05 에 겪은 것과 같은 구멍이라 같은 방법으로 막는다.
    """
    return await asyncio.shield(_change_playbook(request, fund_id, payload))


async def _change_playbook(
    request: Request, fund_id: str, payload: Mapping[str, Any]
) -> dict[str, Any]:
    """전략(매매법)을 바꾼다 — 모든 세션을 새 전략으로 다시 띄운다 (동적 전환).

    Args:
        request: 요청 — 새 매매법을 쓸 권한을 본다 (T230).
        fund_id: 펀드.
        payload: `{playbook}` — 새 전략 id (예: `sample_ma_cross`).

    Returns:
        갱신된 펀드 현황.

    Raises:
        HTTPException: 404 펀드 없음 · 400 모르는 전략 또는 전환 실패.

    Note:
        🔴 **세션의 매매법은 생성 때 박힌다** — 바꾸려면 각 세션을 새 전략으로 재기동해야 한다.
        ✅ **무중단 전환** (T61): 열린 포지션을 **닫지 않는다**. 앞 세션의 러너만 거두고
        (`_drop_one`, 거래소 포지션·주문은 그대로), 새 전략 세션이 그 포지션을 이어받는다
        (`adopt`) — 표식(run_key)을 물려줘 "내 포지션" 으로 인식시키고, 증거금이 이미
        포지션에 있으므로 잔액 검사를 건너뛴다(`reviving`). 현금 대기 중이면 이어받을 것이
        없어 그냥 새로 시작한다. 예산·비중·TWR 은 그대로 이어간다.

        ⚠️ **손절이 거래소에 남아 있어야 이어받는다** (live_runner.adopt). 앞 세션이 손절을
        걸어 뒀으면 문제없다 — 못 찾으면 안 줍고 감사가 사람에게 넘긴다(규칙 #4·#8).
    """
    fund = _fund_or_404(fund_id)
    new_pb = str(payload.get("playbook", ""))
    if new_pb not in {p.playbook_id for p in load_playbooks()}:
        raise HTTPException(400, f"모르는 전략: {new_pb!r}")
    require_playbook_trade(request, (new_pb,))  # T230
    require_market_trade(request, Market(fund.market))  # T242
    # T563 — 같은 펀드의 자동 대체 · 바스켓 편집 · 틱과 겹치지 않게 락 안에서 · 같은 매매법인지도
    #    락 안에서 본다(기다리는 사이 자동 대체가 이미 바꿨을 수 있다).
    async with _fund_locked(fund_id) as fund:
        if new_pb == fund.playbook:
            return await _status(fund)
        try:
            await _switch_playbook(fund, new_pb, payload)
        except SwitchDeferredError as exc:  # T563 — 아무것도 안 바꿨다 · 409 로 이유를 돌려준다
            _events.warning("fund_playbook_switch_deferred", payload=exc.payload)
            raise
    return await _status(fund)


async def _switch_playbook(fund: Fund, new_pb: str, payload: Mapping[str, Any]) -> None:
    """펀드의 매매법을 갈아 끼운다 — 화면(`_change_playbook`)과 자동 대체(T332)가 같이 쓰는 몸통.

    Args:
        fund: 펀드.
        new_pb: 새 매매법 id (선언에 있어야 한다 — 부르는 쪽이 확인했다).
        payload: `{members?}` — 바스켓을 넓힐 때만 읽는다(T304).

    Raises:
        HTTPException: 400 — 다리 선언이 안 맞거나 세션 전환 실패(되돌린 뒤).
        SwitchDeferredError: 409 — 미리 잰 시작 문에 막힌 판이 있어 **아무것도 안 바꿨다** (T563).

    Note:
        🔴 **원자적이다** (T563). 전에는 종목마다 옛 판을 거두고 새 판을 띄우다 중간 종목 하나가
        시작 문(1계약 · 예산 합 등)에 막히면 바스켓만 되돌리고 던졌다 — 앞 종목은 새 판이 떴으나
        펀드에 안 묶여 신규 진입이 영영 보류(T293)되고, 막힌 종목은 판이 없고, 재기동마다
        되풀이됐다.
        이제 ① 아무것도 바꾸기 전에 모든 멤버의 시작 문을 잰다(`start_blockers` · 부작용 없음 ·
        틱도 안 한다) — 하나라도 막히면 `SwitchDeferredError`(옛 매매법 · 옛 판 · 옛 묶음 그대로).
        ② 다 지나면 **옛 계좌 층 · 옛 바스켓 그대로** 틱을 한 번 해 총자본을 맞춘다(보통의 앵커
        틱이다). 총자본이 바뀌었으면(오르든 내리든) 새 총자본으로 한 번 더 잰다 — 막히면 그대로
        미룬다(이 틱 말고는 바꾼 것이 없다). ③ 그 뒤에야 계좌 층 · 바스켓을 바꾸고 판을 갈아 끼운다.
        ④ 그래도 중간에 실패하면(일시 오류) 이미 바꾼 종목을 옛 매매법으로 되돌린다(`_undo_switch` ·
        못 되돌리면 방금 돌던 새 매매법 판으로 대피 — 포지션을 든 종목을 관리 밖에 두지 않는다).
        판은 **옛 판이 있는 종목 먼저 · 새 종목 나중**에 띄운다 — 예산 합 문이 옛 판의 낡은 저장
        예산이 아니라 전환 뒤의 예산으로 새 종목을 재게 하려는 순서다(매매 크기와는 무관).
        부르는 쪽(화면 · 자동 대체)이 펀드 락(`_fund_lock`)을 쥔다 — 여기서는 안 잡는다.
    """
    # 🔴 **계좌 층도 새 매매법의 것으로 바꾼다** (T286 · 2026-09-19). 전에는 진입·청산만 갈아
    #    끼우고 자리·상한·줄여서 진입·낙폭 브레이크는 **옛 매매법의 값이 그대로 남았다**.
    #    그러면 a6 로 바꾼 펀드가 a6 의 진입을 하면서 계좌 층이 없는 A0 (MDD 45%)로 돌고,
    #    화면 라벨과 성적은 A (MDD 33%)를 말한다 — 측정과 현실이 조용히 갈라진다.
    #    ⚠️ 배율은 안 건드린다 — 사람이 펀드를 만들 때 정한 값이고, 바꾸면 이미 열린 포지션의
    #       증거금 전제가 달라진다. 선언 배율과 다르면 화면이 그 사실을 보여 준다.
    declared_new = next((p for p in load_playbooks() if p.playbook_id == new_pb), None)
    # ⭐ T291 — 새 매매법이 다리로 나뉘는 묶음이면 **지금 종목으로** 다리를 낸다(안 맞으면 여기서
    #    400 · 세션을 건드리기 전). 다리 없는 매매법으로 가면 빈 튜플 — 문 하나로 돌아간다.
    #    ⚠️ 종목은 빼지 않는다. 핵심 6종 펀드를 18종 매매법으로 바꾸면 숏 다리도 그 6종에서만 돈다 —
    #       나머지 종목은 바스켓 편집으로 더한다(측정된 우주는 `baskets.yml by_playbook` 에 있다).
    # ⭐ T304 — 단, 요청 `members` 가 있거나 새 매매법이 다리 묶음이면 **넓힐 수는 있다**
    #    (`_widened_basket`).
    #    18종 → 혼합 2.0.0-V 40종: 새 MACD 다리의 22종이 지금 펀드에 없어 다리를 못 내던 자리다.
    old_basket = fund.coordinator.engine.basket
    widened = _widened_basket(old_basket, new_pb, fund.market, payload)
    symbols = list((widened or old_basket).symbols)
    new_legs = _legs_for(new_pb, symbols)
    if new_legs and (declared_new is None or declared_new.weight_mode != "slots"):
        raise HTTPException(400, "다리로 나뉘는 매매법은 자리 배분(weight_mode: slots)이어야 한다")
    # ⭐ T563 ① — 미리 잰다. 지금 장부 총자본(마지막 틱)으로 · 아무것도 안 바꾸고 · 틱도 안 한다
    #    (미룬 시도가 예산 갱신 주기를 바꾸면 매매 크기가 달라진다).
    planned_total = fund.coordinator.engine.balance
    new_slots = declared_new.slots if declared_new is not None else fund.slots
    basket = widened or old_basket
    try:
        sessions, engine_starts = _switch_starts(
            fund, basket, new_pb, new_legs, planned_total, new_slots
        )
    except LegError as exc:
        raise HTTPException(400, f"다리 선언이 맞지 않는다: {exc}") from exc
    blocked = await _switch_blockers(fund, sessions, engine_starts)
    if blocked:
        raise _deferral(fund, new_pb, blocked, sessions, planned_total)
    # ⭐ T563 ② — 총자본 갱신(앵커)은 **옛 계좌 층 · 옛 바스켓 그대로** 한 번 한다. 보통의 앵커
    #    틱(4h · 닫힘)과 같은 일이라 여기서 미뤄도 되돌릴 것이 없다 — 전에는 계좌 층 · 바스켓을 먼저
    #    바꾸고 틱해 그 구성이 펀드 파일에 저장됐고, 다시 재서 미루면 되돌리느라 틱을 한 번 더 했다.
    #    새 판의 예산은 아래 `_switch_starts` 가 총자본에서 바로 내고, 끝의 틱이 새 구성으로 나눈다.
    try:
        await _tick(fund)
    except Exception as exc:  # 아무것도 안 바꿨다
        raise HTTPException(400, f"전략 전환 실패 (판은 그대로): {exc}") from exc
    total = fund.coordinator.engine.balance
    if total != planned_total:
        # 틱이 총자본을 바꿨다 — 예산이 달라져 미리 잰 문의 답이 달라질 수 있다(줄면 1계약 문 ·
        #    늘면 유동성 · 잔액 · 예산 합 문). 판을 건드리기 전에 새 총자본으로 다시 잰다. 막히면
        #    그대로 미룬다(이 틱 말고는 바꾼 것이 없다).
        # 자리 배분이면 `총자본 ÷ 자리`(합이 총자본을 넘는 것이 의도) · 아니면 비중대로 — 생성·복원
        #    경로와 같은 식(T286). 몫(capital · 원장 걷기 시작점)도 생성과 같게 넘긴다(1.17.1 ·
        #    빠뜨리면 원장 합이 계좌의 몇 배로 잡힌다 `wallet_drift`). 식은 `_switch_starts` 하나다.
        sessions, engine_starts = _switch_starts(fund, basket, new_pb, new_legs, total, new_slots)
        blocked = await _switch_blockers(fund, sessions, engine_starts)
        if blocked:
            raise _deferral(fund, new_pb, blocked, sessions, total)
    rules_before = _rules_of(fund)
    if declared_new is not None:
        fund.weight_mode = declared_new.weight_mode or fund.weight_mode
        fund.slots = declared_new.slots
        fund.halt_after_stops = declared_new.halt_after_stops
        fund.notional_cap = declared_new.notional_cap if declared_new.slots > 0 else None
        fund.notional_fit = declared_new.notional_fit and declared_new.slots > 0
        fund.drawdown_brake = declared_new.drawdown_brake
        fund.breadth_cap = declared_new.breadth_cap if declared_new.slots > 0 else None
        # 🔴 엔진의 자리 수도 같이 — 예산을 `총자본 ÷ 자리` 로 낼지 비중으로 낼지가 여기서 갈린다.
        #    안 바꾸면 자리 6 을 선언해 놓고 예산은 비중대로 나가 두 모형이 섞인다.
        fund.coordinator.engine.slots = declared_new.slots
        _logger.info(
            "fund_rules_switched",
            extra={
                "fund_id": fund.fund_id,
                "playbook": new_pb,
                "slots": fund.slots,
                "notional_cap": None if fund.notional_cap is None else str(fund.notional_cap),
                "notional_fit": fund.notional_fit,
                "brake": None if fund.drawdown_brake is None else str(fund.drawdown_brake.at),
                "breadth_cap": None if fund.breadth_cap is None else str(fund.breadth_cap.cap),
                "note": "매매법을 바꾸면 계좌 층도 그 선언의 것으로 간다 (T286)",
            },
        )

    if widened is not None:
        # 새 종목의 예산은 끝의 틱이 새 구성으로 낸다(띄울 때는 `_switch_starts` 의 몫).
        fund.coordinator.engine.basket = widened
        _events.info(
            "fund_members_widened",
            payload={
                "fund_id": fund.fund_id,
                "playbook": new_pb,
                "before": len(old_basket.symbols),
                "after": len(widened.symbols),
                "added": sorted(set(widened.symbols) - set(old_basket.symbols)),
                "note": "매매법 전환 — 새 다리의 종목을 더했다(빼지 않는다 · T304)",
            },
        )
    # 되돌릴 때 옛 판을 **저장돼 있던 예산 그대로** 다시 띄운다(되살리기와 같은 값).
    margins = await run_margins(Market(fund.market))
    new_handles: dict[str, str] = {}
    new_ports: dict[str, Any] = {}
    new_engines: dict[str, Any] = {}
    spawned: list[str] = []  # 이번에 새로 띄운 엔진(되돌릴 때 멈춘다)
    swapped: list[tuple[str, str | None, str]] = []  # (종목, 옛 판, 새 판) — 되돌릴 때 거꾸로
    hanging: tuple[str, str | None, tuple[TradeRecord, ...]] | None = None  # 거뒀는데 못 띄운 판
    # 🔴 감시자가 거둔 옛 판을 옛 매매법으로 되살리지 않게 한다 (1.17.1 · `REPLACING`).
    replacing = set(fund.handles.values())
    REPLACING.update(replacing)
    try:
        # 엔진 다리 먼저 — 판을 거두지 않으므로 실패해도 되돌릴 것이 적다.
        for symbol, engine_leg in engine_starts:
            running = _reusable_engine(fund, symbol, engine_leg)
            if running is not None:
                new_engines[symbol] = running  # 같은 엔진 다리 — 그대로 돈다
            else:
                new_engines[symbol] = await _spawn_engine(
                    fund.fund_id, engine_leg, symbol, fund.market
                )
                spawned.append(symbol)
            new_ports[symbol] = new_engines[symbol]
        for start in sessions:  # 옛 판이 있는 종목 먼저 · 새 종목 나중 (`_switch_starts`)
            old = start.old
            # ⭐ T333 — 거두기 **전에** 앞 세션의 열린 기록을 챙긴다. 새 세션이 이것을 물려받아
            #    거래소 되읽기(입양)를 안 한다 — 매매 id · 진입 시각 · 계약이 그대로라 손절 겹침 ·
            #    이중 진입 · 차트 상자 소실(2026-09-30 사고 셋)이 없다.
            inherited = open_records_of(old)
            hanging = (start.symbol, old, inherited)
            if old:  # 러너만 거둔다 — 거래소 포지션·주문은 그대로 (무중단)
                await _drop_one(old)
            # old 를 물려주면 새 세션이 그 포지션을 이어받는다 (없으면 새로 시작)
            handle, port = await _spawn_session(
                start.symbol,
                start.share,
                start.leverage,
                start.book,
                market=fund.market,
                adopt_from=old,
                inherit=inherited,
                capital=start.capital,
                booked=start.booked,
            )
            hanging = None
            new_handles[start.symbol] = handle
            new_ports[start.symbol] = port
            swapped.append((start.symbol, old, handle))
            # ⭐ 물려준 열린 기록은 옛 판 쪽에서 이관으로 닫는다(2026-10-01) — 안 하면 "보유중"
            #    유령이 남는다. 실패해도 판은 이미 떠서 포지션을 맡았다 — 경고만
            #    (`_transfer_records`).
            await _transfer_records(old, inherited, handle)
    except Exception as exc:
        # ⭐ T563 ② — 이미 바꾼 종목을 옛 매매법으로 되돌린다(바스켓 · 계좌 층 포함). 전에는
        #    바스켓만 되돌려 앞 종목이 묶이지 않은 새 판으로 남았다.
        try:
            await _undo_switch(
                fund,
                new_pb=new_pb,
                error=exc,
                old_basket=old_basket,
                rules=rules_before,
                swapped=swapped,
                hanging=hanging,
                spawned={symbol: new_engines[symbol] for symbol in spawned},
                margins=margins,
                starts={item.symbol: item for item in sessions},
            )
        except Exception as undo_exc:  # 되돌리기의 결함이 원래 실패를 가리지 않게
            _events.error(
                "fund_playbook_switch_undo_failed",
                payload={
                    "fund_id": fund.fund_id,
                    "to": new_pb,
                    "error": str(undo_exc)[:300],
                    "note": "전환 되돌리기가 중간에 멈췄다 — 펀드 판 묶음을 사람이 확인한다",
                },
            )
        raise HTTPException(400, f"전략 전환 실패 (옛 매매법으로 되돌림): {exc}") from exc
    finally:
        REPLACING.difference_update(replacing)

    for sym, gone in list(fund.engines.items()):  # 새 매매법에 없는 엔진 다리는 닫는다
        if new_engines.get(sym) is not gone:
            await _stop_engine(fund.fund_id, fund.market, sym, gone, close=True)
    order = list(basket.symbols)  # 띄운 순서와 상관없이 바스켓 순서로 둔다
    fund.engines = new_engines
    fund.handles = {sym: new_handles[sym] for sym in order if sym in new_handles}
    fund.coordinator.ports = {sym: new_ports[sym] for sym in order if sym in new_ports}
    # 새 세션의 원장은 0 부터 — 옛 정산 mark 를 물려주면 증분이 틀린다 (T285)
    fund.coordinator.marks = {}
    fund.coordinator.leg_marks = {}  # 420차 — 뺀 다리 증분도 같다
    fund.playbook = new_pb
    fund.legs = new_legs
    fund.legs_revision = _declared_legs_revision(new_pb) if new_legs else 0
    # ⭐ T387 — 새 매매법은 새 브레이크(옛 고점 · 낙폭을 안 물려받는다 · 실제 잔고는 그대로).
    _ensure_brake_key(
        fund.coordinator, fund.fund_id, brake_key(new_pb, fund.legs_revision), "switch"
    )
    _reattach_gate(fund)  # 갈아 끼운 세션에도
    await _tick(fund)


@dataclass(frozen=True, slots=True)
class _MemberStart:
    """매매법 전환에서 띄울 세션 멤버 하나 — 미리 재기와 실제 전환이 **같은 값**을 쓴다 (T563).

    Attributes:
        symbol: 종목.
        old: 거둘 옛 판(지금 펀드의 핸들). None 이면 이번 전환이 더하는 종목.
        book: 세션 매매법(`a+b`).
        leverage: 세션 배율.
        share: 사이징 예산(`총자본 ÷ 자리` 또는 몫).
        capital: 몫(원장 걷기 시작점 · T285).
        booked: 판 저장소에 적을 계좌 예산(T291). None 이면 `share`.
    """

    symbol: str
    old: str | None
    book: str
    leverage: Decimal
    share: Decimal
    capital: Decimal
    booked: Decimal | None

    def planned(self, market: str) -> PlannedStart:
        """이 멤버를 띄울 `_live_start` 요청 — `_spawn_session` 이 만드는 것과 같다."""
        payload = _member_payload(
            self.symbol,
            self.share,
            self.leverage,
            self.book,
            market=market,
            adopt_from=self.old,
            booked=self.booked,
        )
        return PlannedStart(payload, replacing=self.old)


def _switch_starts(
    fund: Fund,
    basket: Basket,
    new_pb: str,
    new_legs: Sequence[FundLeg],
    total: Decimal,
    slots: int,
) -> tuple[list[_MemberStart], list[tuple[str, FundLeg]]]:
    """전환이 띄울 것들 — (세션 멤버 · 엔진 다리). 세션은 **옛 판이 있는 종목 먼저** 둔다.

    Args:
        fund: 펀드(지금 핸들 · 배율을 읽는다).
        basket: 전환 뒤 바스켓(넓혔으면 넓힌 것).
        new_pb: 새 매매법.
        new_legs: 새 다리.
        total: 총자본.
        slots: 새 자리 수(0 이면 비중 배분).

    Returns:
        `(세션 멤버들, [(종목, 엔진 다리)])`.

    Raises:
        LegError: 다리가 있는데 그 종목을 가진 다리가 없다.

    Note:
        순서의 이유: 새 종목은 되살리기가 아니라 판 예산 합 문(`_budget_room`)을 지난다. 그 합은
        DB 의 열린 판 예산이라, 옛 판(만들 때의 큰 예산이 그대로 저장돼 있다)을 먼저 새 예산으로
        바꿔 놓아야 전환 뒤의 합으로 잰다. 바스켓 순서대로면 앞쪽 새 종목이 옛 판들의 낡은 예산
        합에 막힌다. 같은 무리 안에서는 바스켓 순서 그대로다(안정 정렬).
    """
    sessions: list[_MemberStart] = []
    engines: list[tuple[str, FundLeg]] = []
    wsum = basket.weight_sum
    for member in basket.members:
        leg = _engine_leg(new_legs, member.symbol)
        if leg is not None:
            engines.append((member.symbol, leg))
            continue
        capital = member_share(total, member.weight, wsum)
        share = total / Decimal(slots) if slots > 0 else capital
        book, lev = _member_terms(new_pb, fund.leverage, fund.alt_leverage, new_legs, member.symbol)
        sessions.append(
            _MemberStart(
                symbol=member.symbol,
                old=fund.handles.get(member.symbol) or None,
                book=book,
                leverage=lev,
                share=share,
                capital=capital,
                booked=min(share, capital) if new_legs else None,
            )
        )
    sessions.sort(key=lambda item: item.old is None)
    return sessions, engines


def _reusable_engine(fund: Fund, symbol: str, leg: FundLeg) -> Any | None:
    """지금 도는 엔진이 새 다리와 같은 엔진 · 귀속이면 그것 — 전환이 그대로 둔다."""
    running = fund.engines.get(symbol)
    same = _engine_leg(fund.legs, symbol)
    if (
        running is not None
        and same is not None
        and (same.engine, same.attribution) == (leg.engine, leg.attribution)
    ):
        return running
    return None


async def _switch_blockers(
    fund: Fund, sessions: Sequence[_MemberStart], engines: Sequence[tuple[str, FundLeg]]
) -> list[tuple[str, StartBlock]]:
    """전환이 띄울 것 **전부**의 시작 문을 미리 잰다 — 부작용 없음 (T563).

    Returns:
        `(종목, 막을 문)` 목록. 비면 다 뜬다.
    """
    blocked: list[tuple[str, StartBlock]] = []
    for symbol, leg in engines:
        if _reusable_engine(fund, symbol, leg) is None and (
            leg_engines.discovered_leg_engines().get(str(leg.engine)) is None
        ):
            blocked.append(
                (symbol, StartBlock("engine", f"다리 엔진 {leg.engine!r} 이 설치되지 않았다"))
            )
    blocked.extend(
        await start_blockers([item.planned(fund.market) for item in sessions], Market(fund.market))
    )
    return blocked


class SwitchDeferredError(HTTPException):
    """매매법 전환을 **미뤘다** — 막힌 판이 있어 아무것도 안 바꿨다 (T563 · 409).

    Attributes:
        payload: 사건 본문(펀드 · 전후 매매법 · 막힌 판 · 필요 총자본) — 부르는 쪽이 로그로 남긴다.
    """

    def __init__(self, payload: dict[str, Any], detail: str) -> None:
        """409 와 사람이 읽을 이유(`detail`) · 사건 본문(`payload`)을 함께 든다."""
        super().__init__(409, detail)
        self.payload = payload


def _deferral(
    fund: Fund,
    new_pb: str,
    blocked: Sequence[tuple[str, StartBlock]],
    sessions: Sequence[_MemberStart],
    total: Decimal,
) -> SwitchDeferredError:
    """막힌 판들로 미룸 예외를 만든다 — 무엇이 · 왜 · 총자본이 얼마면 지나는지.

    Note:
        멤버 예산은 총자본에 비례한다(`총자본 ÷ 자리` · 몫). 그래서 1계약 문의 바닥(`floor`)에 닿는
        총자본은 `바닥 x 총자본 ÷ 그 판 예산` 이다(가격이 그대로일 때의 어림).
    """
    budgets = {item.symbol: item.share if item.booked is None else item.booked for item in sessions}
    cent = Decimal("0.01")
    rows: list[dict[str, Any]] = []
    need: Decimal | None = None
    for symbol, block in blocked:
        row: dict[str, Any] = {"symbol": symbol, "gate": block.gate, "why": block.why[:200]}
        budget = budgets.get(symbol)
        if block.floor is not None and budget and budget > 0 and total > 0:
            want = (block.floor * total / budget).quantize(cent)
            row["floor"] = str(block.floor.quantize(cent))
            row["need_total"] = str(want)
            need = want if need is None else max(need, want)
        rows.append(row)
    payload: dict[str, Any] = {
        "fund_id": fund.fund_id,
        "from": fund.playbook,
        "to": new_pb,
        "total": str(total.quantize(cent)),
        "blocked": rows,
        "need_total": None if need is None else str(need),
        "note": "아무것도 안 바꿨다 — 옛 매매법 · 옛 판 · 옛 펀드 묶음 그대로",
    }
    names = ", ".join(f"{row['symbol']}({row['gate']})" for row in rows)
    detail = f"매매법 전환을 미뤘다 — 아무것도 안 바꿨다. 막힌 판 {len(rows)}: {names}"
    if need is not None:
        detail += f" · 필요 총자본 약 {need}"
    return SwitchDeferredError(payload, detail)


_RULE_FIELDS = (
    "weight_mode",
    "slots",
    "halt_after_stops",
    "notional_cap",
    "notional_fit",
    "drawdown_brake",
    "breadth_cap",
)
"""전환이 새 선언으로 바꾸는 펀드 계좌 층 칸(T286) — 되돌릴 때 같은 칸을 되돌린다."""


def _rules_of(fund: Fund) -> tuple[tuple[Any, ...], int]:
    """펀드 계좌 층의 지금 값 — `(칸들, 엔진 자리 수)`."""
    return tuple(getattr(fund, name) for name in _RULE_FIELDS), fund.coordinator.engine.slots


def _put_rules(fund: Fund, rules: tuple[tuple[Any, ...], int]) -> None:
    """`_rules_of` 로 잡아 둔 계좌 층 값으로 되돌린다."""
    values, slots = rules
    for name, value in zip(_RULE_FIELDS, values, strict=True):
        setattr(fund, name, value)
    fund.coordinator.engine.slots = slots


UNDO_RETRY_WAITS_S: tuple[float, ...] = (5.0, 30.0, 120.0)
"""전환 되돌리기에서 판을 못 띄운 종목을 다시 시도하기 전에 기다리는 초 (T563 · 바퀴마다 하나).

처음 실패가 요율 제한 · 네트워크였다면 같은 순간에 다시 띄우면 같이 실패한다. 종목마다 기다리지
않고 **한 바퀴씩** 기다린다(못 띄운 것만 모아 다시) — 기다림 합이 종목 수에 비례하지 않는다.
마지막 120초는 실측 요율 제한 밴(약 2분 · `RETRY_EVERY`)을 넘긴다. 결정적 실패(400 · 404 · 409)는
다시 하지 않는다.
"""


@dataclass(slots=True)
class _PutBack:
    """전환 되돌리기가 다시 띄울 종목 하나 (T563).

    Attributes:
        symbol: 종목.
        old: 전환 전의 판 — 그 판의 저장 예산으로 옛 매매법 판을 띄운다.
        source: 이어받을 판(새 판이 떴으면 그것 · 아니면 옛 판).
        inherited: 물려줄 열린 기록(T333). 있으면 포지션을 든 종목이다.
        dropped: 새 판(`source`)을 이미 거뒀나 — 다시 시도할 때 또 거두지 않는다.
        transient: 이번 시도의 실패 가운데 잠시 뒤 다시 하면 될 수 있는 것이 있었나.
        error: 이번 시도의 실패 이유(단계별).
    """

    symbol: str
    old: str
    source: str
    inherited: tuple[TradeRecord, ...]
    dropped: bool = False
    transient: bool = False
    error: str = ""

    def failed(self, step: str, exc: BaseException) -> None:
        """한 단계의 실패를 적는다 — 하나라도 일시 실패면 다시 시도할 거리다."""
        self.transient = self.transient or _transient(exc)
        detail = f"{step}: {str(getattr(exc, 'detail', exc))[:200]}"
        self.error = f"{self.error} · {detail}" if self.error else detail


def _transient(exc: BaseException) -> bool:
    """잠시 뒤 다시 하면 될 수 있는 실패인가 — 되돌리기의 재시도 판정 (T563).

    Note:
        사람이 읽을 이유가 있는 결정적 거절(400 · 404 · 409 — 시작 문 · 선언)은 기다려도 같다.
        5xx(저장소 · 자격증명 · 요청 상한) · 429 · 그 밖의 예외(네트워크 · 시간 초과 · 거래소
        오류)는 잠시 뒤 다시 한다.
    """
    if isinstance(exc, HTTPException):
        return exc.status_code >= 500 or exc.status_code == 429
    return True


async def _transfer_records(
    source: str | None, inherited: Sequence[TradeRecord], to_key: str
) -> None:
    """물려준 열린 기록을 앞 판 행에서 이관으로 닫는다 — 실패해도 판은 그대로 둔다 (T333 · T563).

    Args:
        source: 기록을 물려준 앞 판.
        inherited: 물려준 열린 기록.
        to_key: 물려받은 판.

    Note:
        안 하면 앞 판 행에 "보유중" 유령이 남는다(2026-10-01). 그러나 이것은 장부 표시의 일이고 판은
        이미 떠서 포지션을 맡았다 — 여기서 던지면 되돌리기는 떠 있는 판을 거두지도 묶지도 않은 채
        "러너 없음" 으로 적고, 전환은 잘 뜬 판들을 통째로 되돌린다(리뷰 T563 ①-d). 경고만 남긴다.
    """
    store = run_store()
    if not source or not inherited or store is None or source == to_key:
        return
    trades = [item.trade_id for item in inherited]
    try:
        await store.transfer_open_trades(source, trades, to_key=to_key)
    except Exception as exc:
        _events.warning(
            "fund_trade_transfer_failed",
            payload={
                "from": source,
                "to": to_key,
                "trades": trades,
                "error": str(exc)[:200],
                "note": "판은 떠서 포지션을 맡았다 — 앞 판 행에 열린 기록이 남는다(표시 유령)",
            },
        )


async def _respawn(
    fund: Fund,
    job: _PutBack,
    *,
    book: str,
    leverage: Decimal,
    total: Decimal,
    booked: Decimal | None,
) -> tuple[str, SessionBridge]:
    """그 종목의 판을 **지금 펀드 몫**(옛 계좌 층 · 옛 바스켓)으로 다시 띄운다 — 되돌리기 (T563).

    Args:
        fund: 펀드(매매법 · 다리 · 바스켓 · 계좌 층은 이미 옛 것이다).
        job: 되돌릴 종목.
        book: 세션 매매법 — 옛 매매법(대피면 방금 돌던 새 매매법).
        leverage: 세션 배율.
        total: 총자본.
        booked: 판 저장소에 적을 예산. 옛 판이면 전환 전 저장 예산 그대로(되살리기
            `autostart_live` 가 넘기는 값과 같아 시작 문이 전환 전과 같은 답을 낸다). None 이면
            생성 · 복원과 같은 식.

    Returns:
        `(새 핸들, 포트)`.

    Note:
        `keep_managing` 으로 띄운다 — 열린 기록을 물려받으면(포지션을 든 종목) 유동성 · 1계약 문이
        막지 않고 경고만 한다(#8-1 · `_live_start`). 이관 실패는 경고만 한다(`_transfer_records`).
    """
    basket = fund.coordinator.engine.basket
    weight = next((m.weight for m in basket.members if m.symbol == job.symbol), Decimal(1))
    capital = member_share(total, weight, basket.weight_sum)
    share = total / Decimal(fund.slots) if fund.slots > 0 else capital
    if booked is None and fund.legs:
        booked = min(share, capital)
    handle, port = await _spawn_session(
        job.symbol,
        share,
        leverage,
        book,
        market=fund.market,
        adopt_from=job.source,
        inherit=job.inherited,
        capital=capital,
        booked=booked,
        keep_managing=True,
    )
    await _transfer_records(job.source, job.inherited, handle)
    return handle, port


async def _put_back(
    fund: Fund,
    job: _PutBack,
    start: _MemberStart | None,
    *,
    total: Decimal,
    margins: Mapping[str, Decimal],
) -> tuple[str, str, SessionBridge] | None:
    """한 종목의 판을 되돌린다 — 옛 매매법으로 · 안 되면 방금 돌던 새 매매법으로 대피 (T563).

    Args:
        fund: 펀드(이미 옛 계좌 층 · 옛 바스켓).
        job: 되돌릴 종목.
        start: 그 종목의 새 매매법 시작값(대피용). None 이면 대피하지 않는다.
        total: 총자본.
        margins: `{옛 판: 저장 예산}` — 전환 전에 읽은 것.

    Returns:
        `("old" | "new", 핸들, 포트)` — 묶을 판. 둘 다 못 띄우면 None
        (`job.error` · `job.transient` 에 이유).

    Note:
        🔴 리뷰(T563 ①): 되돌리기는 잘 돌던 새 판을 **먼저** 거두고 옛 판을 띄운다(한 종목에 러너
        둘은 안 된다). 옛 판이 시작 문(옛 저장 예산 기준 1계약 · 유동성 · 요율 · 네트워크)에
        막히면 그 종목은 러너가 없다 — 고치기 전이라면 "러너는 살아 있고 진입만 보류" 였을
        종목이다. 그래서
        ① 옛 판이 안 뜨면 방금 돌던 새 매매법 판을 다시 띄워 펀드에 묶는다(펀드 선언과 어긋나는 것은
        경고 · 다리 펀드면 다리에 없는 다리의 신규 진입은 문이 막고 청산은 돈다) ② 새 판을 거두지도
        못했으면(러너가 그대로 돈다) 그 판을 그대로 묶는다.
    """
    job.transient = False
    job.error = ""
    if not job.dropped and job.source != job.old:
        try:
            await _drop_one(job.source)
        except Exception as exc:
            job.failed("거두기", exc)
            live = SESSIONS.get(job.source)
            if job.source in LIVE_RUNNERS and live is not None:
                # 거두지도 못했다 — 새 판이 그대로 포지션을 맡고 있다. 그 판을 묶는다.
                return "new", job.source, SessionBridge(live.session)
            # 메모리에서는 빠졌다(행 닫기 · 저널만 실패) — 다시 띄운다
    job.dropped = True
    try:
        book, lev = _member_terms(
            fund.playbook, fund.leverage, fund.alt_leverage, fund.legs, job.symbol
        )
        handle, port = await _respawn(
            fund, job, book=book, leverage=lev, total=total, booked=margins.get(job.old)
        )
        return "old", handle, port
    except Exception as exc:
        job.failed("옛 매매법", exc)
    if start is not None:
        try:
            handle, port = await _respawn(
                fund,
                job,
                book=start.book,
                leverage=start.leverage,
                total=total,
                booked=start.booked,
            )
            return "new", handle, port
        except Exception as exc:
            job.failed("새 매매법(대피)", exc)
    return None


def _lost(fund: Fund, job: _PutBack) -> None:
    """끝까지 못 띄운 종목을 펀드에서 떼고 오류로 알린다 — 사람이 볼 일이다 (T563)."""
    fund.handles.pop(job.symbol, None)
    fund.coordinator.release(job.symbol)
    holding = bool(job.inherited)
    running: str | None = None
    with contextlib.suppress(Exception):  # 알림이 나머지 되돌리기를 막지 않게
        running = _running_handle(job.symbol, fund.market)
    _events.error(
        "fund_member_unmanaged",
        payload={
            "fund_id": fund.fund_id,
            "symbol": job.symbol,
            "holding": holding,
            "running": running,
            "error": job.error[:300],
            "note": (
                "전환 되돌리기에서 이 종목의 판을 옛 매매법으로도 새 매매법으로도 못 띄웠다 — "
                "러너가 없다. 거래소 포지션 · 손절은 그대로 있다(본절 · 추적 · 익절 · 신호 청산은 "
                "멈춤). 사람이 콘솔에서 확인한다"
                if holding
                else "전환 되돌리기에서 이 종목의 판을 못 띄웠다 — 열린 기록은 없었다. "
                "펀드에서 빠진 채 돈다. 사람이 확인한다"
            ),
        },
    )


async def _undo_switch(
    fund: Fund,
    *,
    new_pb: str,
    error: Exception,
    old_basket: Basket,
    rules: tuple[tuple[Any, ...], int],
    swapped: Sequence[tuple[str, str | None, str]],
    hanging: tuple[str, str | None, tuple[TradeRecord, ...]] | None,
    spawned: Mapping[str, Any],
    margins: Mapping[str, Decimal],
    starts: Mapping[str, _MemberStart] | None = None,
) -> None:
    """반쯤 간 매매법 전환을 **옛 매매법으로 되돌린다** (T563 ②).

    Args:
        fund: 펀드(매매법 · 다리는 아직 옛 것이다 — 성공한 뒤에만 바뀐다).
        new_pb: 가려던 매매법(로그용).
        error: 전환을 멈춘 예외.
        old_basket: 전환 전 바스켓.
        rules: 전환 전 계좌 층(`_rules_of`).
        swapped: 이미 바꾼 종목 `(종목, 옛 판, 새 판)` — 띄운 순서.
        hanging: 옛 판을 거뒀는데 새 판이 안 뜬 종목 `(종목, 옛 판, 물려줄 기록)`.
        spawned: 이번에 새로 띄운 엔진 `{종목: 엔진}`.
        margins: `{옛 판: 저장 예산}`.
        starts: 새 매매법 멤버 시작값 `{종목: _MemberStart}` — 옛 판을 못 띄우면 이것으로 대피한다.

    Note:
        로그를 먼저 남긴다(P5). 종목마다 `_put_back` — 옛 매매법으로 · 안 되면 방금 돌던 새 매매법
        판으로 대피(`fund_member_kept_new` 경고). 열린 기록을 물려받는 판은 유동성 · 1계약 문이
        막지 않는다(`keep_managing`). 둘 다 못 띄운 종목은 일시 실패(요율 · 네트워크)면 한 바퀴씩
        기다렸다(`UNDO_RETRY_WAITS_S`) 다시 한다. 끝까지 못 띄운 종목만
        `fund_member_unmanaged`(오류)로 남기고 나머지를 계속 되돌린다(하나 때문에 다른 종목을 관리
        밖에 두지 않는다 · #8-1). 거래소 포지션 · 손절은 판을 거둬도 그대로다.
        이번 전환이 더한 종목(옛 판 없음)은 새 판만 거둔다 — 펀드 문이 안 붙어 신규 진입을 못
        했다. 그 판이 열린 기록을 들고 있으면 거두지 않는다(펀드 밖 판으로 손절 · 청산을 잇는다 ·
        오류로 알린다).
    """
    _events.warning(
        "fund_playbook_switch_rolling_back",
        payload={
            "fund_id": fund.fund_id,
            "from": fund.playbook,
            "to": new_pb,
            "swapped": [symbol for symbol, _, _ in swapped],
            "hanging": None if hanging is None else hanging[0],
            "error": str(getattr(error, "detail", error))[:300],
        },
    )
    starts = starts or {}
    restored: list[str] = []
    kept_new: list[str] = []
    unmanaged: list[str] = []
    left: list[str] = []
    dropping = {new for _, _, new in swapped}
    REPLACING.update(dropping)  # 거두는 새 판을 감시자가 새 매매법으로 되살리지 않게
    try:
        for symbol, made in spawned.items():
            try:
                await _stop_engine(fund.fund_id, fund.market, symbol, made, close=True)
            except Exception as exc:
                _logger.warning("fund_engine_undo_failed: %s %s", symbol, str(exc)[:160])
        fund.coordinator.engine.basket = old_basket
        _put_rules(fund, rules)
        total = fund.coordinator.engine.balance
        jobs: list[_PutBack] = []
        for symbol, was, new in reversed(swapped):
            if was is None:
                if open_records_of(new):  # 포지션을 들었다 — 거두면 관리 밖이 된다
                    left.append(symbol)
                    continue
                with contextlib.suppress(Exception):
                    await _drop_one(new)
                continue
            jobs.append(_PutBack(symbol, was, new, open_records_of(new)))
        if hanging is not None:
            symbol, was, inherited = hanging
            if was and was in SESSIONS:  # 거두기 전에 멈췄다 — 옛 판이 그대로 돈다
                restored.append(symbol)
            elif was:
                jobs.append(_PutBack(symbol, was, was, tuple(inherited), dropped=True))
        waits = (0.0, *UNDO_RETRY_WAITS_S)
        for turn, wait in enumerate(waits):
            if not jobs:
                break
            if wait > 0:
                _logger.warning(
                    "fund_undo_retry_wait: %s %.0fs %s",
                    fund.fund_id,
                    wait,
                    ", ".join(job.symbol for job in jobs),
                )
                await asyncio.sleep(wait)
            last = turn == len(waits) - 1
            again: list[_PutBack] = []
            for job in jobs:
                got = await _put_back(
                    fund, job, starts.get(job.symbol), total=total, margins=margins
                )
                if got is None:
                    if job.transient and not last:
                        again.append(job)  # 요율 · 네트워크 — 다음 바퀴에 다시
                    else:
                        unmanaged.append(job.symbol)
                        _lost(fund, job)
                    continue
                kind, handle, port = got
                fund.coordinator.release(job.symbol)  # 거둔 판의 미정산 실현은 다음 틱이 흡수
                fund.handles[job.symbol] = handle
                fund.coordinator.ports[job.symbol] = port  # type: ignore[index]
                if kind == "old":
                    restored.append(job.symbol)
                    continue
                kept_new.append(job.symbol)
                _events.warning(
                    "fund_member_kept_new",
                    payload={
                        "fund_id": fund.fund_id,
                        "symbol": job.symbol,
                        "session": handle,
                        "fund_playbook": fund.playbook,
                        "holding": bool(job.inherited),
                        "error": job.error[:300],
                        "note": "옛 매매법 판을 못 띄워 방금 돌던 새 매매법 판을 펀드에 묶었다 — "
                        "펀드 선언과 어긋난다(다리 펀드면 다리에 없는 다리의 신규 진입은 문이 막고 "
                        "청산은 돈다). 다음 전환(재기동 자동 대체 · 화면)이 맞춘다",
                    },
                )
            jobs = again
        for symbol in left:
            _events.error(
                "fund_member_left_running",
                payload={
                    "fund_id": fund.fund_id,
                    "symbol": symbol,
                    "note": "이번 전환이 더한 종목인데 열린 기록을 들고 있어 거두지 않았다 — "
                    "펀드 밖 판으로 손절 · 청산을 잇는다(신규 진입은 보류). 사람이 확인한다",
                },
            )
        _reattach_gate(fund)  # 되살린 판에 옛 문을 끼우고 신규 진입을 푼다(T293)
        try:
            await _tick(fund)
        except Exception as exc:
            _logger.warning("fund_undo_tick_failed: %s %s", fund.fund_id, str(exc)[:160])
    finally:
        REPLACING.difference_update(dropping)
    result = _events.error if unmanaged or left else _events.warning
    if unmanaged:
        note = "옛 매매법으로 되돌렸으나 러너 없는 종목이 있다 — 사람이 확인한다"
    elif left:
        note = "옛 매매법으로 되돌렸으나 펀드 밖에 남긴 판이 있다 — 사람이 확인한다"
    elif kept_new:
        note = "옛 매매법으로 되돌렸다 — 일부 종목은 새 매매법 판으로 대피했다(어긋남)"
    else:
        note = "옛 매매법으로 되돌렸다"
    result(
        "fund_playbook_switch_rolled_back",
        payload={
            "fund_id": fund.fund_id,
            "playbook": fund.playbook,
            "to": new_pb,
            "restored": sorted(restored),
            "kept_new": sorted(kept_new),
            "unmanaged": sorted(unmanaged),
            "left_running": sorted(left),
            "note": note,
        },
    )


def open_records_of(handle: str | None) -> tuple[TradeRecord, ...]:
    """살아 있는 세션의 **열린** 원장 기록 사본 — 매매법 전환이 새 세션에 물려준다 (T333).

    Args:
        handle: 앞 세션의 판 id. None 이거나 세션이 없으면 빈 튜플(새로 시작 · 거래소 되읽기).

    Returns:
        열린 기록들(사본). 닫힌 기록은 옛 판에 남긴다 — 성과 귀속을 두 판에 세지 않는다.
    """
    if not handle:
        return ()
    live = SESSIONS.get(handle)
    if live is None:
        return ()
    return tuple(
        replace(item) for item in live.session.ledger.records if item.outcome is Outcome.OPEN
    )


def superseding_playbook(current: str, books: Sequence[Playbook]) -> str | None:
    """`current` 를 대체하는 매매법 id — 선언의 `superseded_by` 를 따라간다 (순수 · T332).

    Args:
        current: 펀드가 지금 도는 매매법 id.
        books: 선언 전부.

    Returns:
        끝까지 따라간 대체 id. 대체 선언이 없거나 그 id 가 선언에 없으면 None(그대로 돈다).
        고리(a → b → a)는 5단에서 끊고 None.
    """
    by = {item.playbook_id: item for item in books}
    seen: set[str] = set()
    here = current
    for _ in range(5):
        item = by.get(here)
        nxt = None if item is None else item.superseded_by
        if not nxt or nxt not in by or nxt in seen or nxt == here:
            break
        seen.add(here)
        here = nxt
    return None if here == current else here


SUPERSEDE_BASE_S = 600
"""리더 기동 뒤 자동 전환까지 기다리는 최소 초 — 되살리기 · 블루그린 옛 슬롯 종료가 끝난 뒤
(1 GB 서버)."""
SUPERSEDE_LEAD_S = 300
SUPERSEDE_TAIL_S = 900
"""전환(약 2.5분 · 40판 재기동)이 정시 마감에 걸치지 않게 — 매시 05분 ~ 45분 창에서만 시작한다
(1.27.0 교체가 10:00Z 마감과 겹쳐 그 봉을 아무도 판정하지 않았다 · `deploy-not-at-bar-close`)."""


SUPERSEDE_RETRY_S = 3600
"""미룬 자동 전환(T563)을 다시 재는 간격의 바탕(초) — 마감 밖 창(`supersede_delay_s`)에 맞춘다.

미룬 시도는 부작용이 없다(판 · 펀드 · 틱 그대로) — 시작 문 조회(시세 · 호가 · 명세)만 한다."""


def supersede_delay_s(now: datetime, base: int = SUPERSEDE_BASE_S) -> float:
    """자동 전환 시작까지 기다릴 초 (순수 · T332).

    Args:
        now: 지금(UTC).
        base: 최소로 기다릴 초 — 기동 뒤 첫 시도는 `SUPERSEDE_BASE_S`, 미룬 뒤 다시 재기는
            `SUPERSEDE_RETRY_S`(T563).

    Returns:
        `base` 뒤. 그 시각이 정시 마감 앞뒤(`LEAD` · `TAIL`) 안이면 다음 창(정시 + LEAD)
        까지 더.
    """
    at = now + timedelta(seconds=base)
    into = at.minute * 60 + at.second
    extra = 0
    if into < SUPERSEDE_LEAD_S:
        extra = SUPERSEDE_LEAD_S - into
    elif into > 3600 - SUPERSEDE_TAIL_S:
        extra = 3600 - into + SUPERSEDE_LEAD_S
    return float(base + extra)


SUPERSEDE_DEFERRED: dict[str, dict[str, Any]] = {}
"""자동 전환이 **미뤄진** 펀드 → 마지막 미룸 사건 본문 (T563). 비면 다시 잴 것이 없다."""

_supersede_task: asyncio.Task[None] | None = None

_leader_check: Callable[[], bool] | None = None
"""이 프로세스가 지금 **거래 리더**인가 — `main` 이 리더가 될 때 꽂는다 (T563). None 이면 묻지
않는다(리더 게이트가 없는 단일 인스턴스 · 시험)."""


def bind_leader(check: Callable[[], bool] | None) -> None:
    """자동 대체가 시도마다 물을 리더 판정을 꽂는다 (T563 · `main._start_trading`).

    Args:
        check: 지금 리더면 참을 내는 함수. None 이면 묻지 않는다.

    Note:
        🔴 자동 대체 고리는 `_trade_tasks` 밖에서 산다 — 리더를 잃어도(2026-09-29 락 상실 같은 때)
        고리가 멈추지 않으면 강등된 프로세스가 판을 거두고 띄운다. 시도마다 이 판정을 보고, 리더를
        놓을 때는 `stop_supersede` 가 고리를 거둔다.
    """
    global _leader_check
    _leader_check = check


def _still_leader() -> bool:
    """지금 리더인가 — 못 읽으면 아니라고 본다(전환은 미뤄도 되는 일이다)."""
    check = _leader_check
    if check is None:
        return True
    try:
        return bool(check())
    except Exception:
        return False


SUPERSEDE_STOP_WAIT_S = 480.0
"""리더를 놓을 때 도는 자동 대체 시도를 기다리는 시한(초) (T563 두 번째 리뷰 §4).

리더 정지 시한(`leader.STOP_TIMEOUT_S` 600초) 안이어야 한다 — 넘기면 정지 전체가 그 시한에 걸린다.
가장 긴 전환(약 2.5분 + 되돌리기 재시도 155초 + 다시 띄우기)이 들어가게 잡았다.
"""


async def stop_supersede(*, wait: bool = True, timeout: float | None = None) -> None:
    """자동 대체 고리를 거둔다 — 리더를 놓을 때(`main._stop_trading`) 부른다 (T563).

    Args:
        wait: 참이면 도는 전환(`_SUPERSEDE_INFLIGHT`)이 끝날 때까지 기다린다(리더 상실). 종료 때는
            거짓 — 락을 이미 놓아 새 리더가 뜨는 중이므로 이 프로세스가 전환을 더 끌면 안 된다.
        timeout: 기다리는 시한(초). None 이면 `SUPERSEDE_STOP_WAIT_S`.

    Note:
        기다리는 중이면 바로 멈춘다. 전환이 도는 중이면 **그 전환은 끝까지 간다** — 몸통을
        `asyncio.shield` 로 감쌌다(중간에 끊으면 옛 판만 거둔 반쪽 전환이 남는다). 다음 시도는 없다.

        🔴 두 번째 리뷰 §4 — 예전에는 고리만 거두고 바로 끝나, 같은 프로세스가 약 5초 뒤 다시 리더가
        되면(`leader._await_promotion` 은 정지만 기다린다) 복원이 도는 전환과 겹쳤다. 이제 정지가 그
        전환을 기다린다. 시한을 넘기면 끊지 않고 경고만 남긴다 — 그 뒤 복원은 펀드 락을 기다린다
        (`restore_funds`). 기다림이 취소돼도(리더 정지 시한) 전환은 끊기지 않는다(`asyncio.wait`).
    """
    global _supersede_task
    task, _supersede_task = _supersede_task, None
    if task is not None and not task.done():
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError, Exception):
            await task
    inflight = set(_SUPERSEDE_INFLIGHT)
    if not wait or not inflight:
        return
    limit = SUPERSEDE_STOP_WAIT_S if timeout is None else timeout
    _events.info(
        "fund_supersede_stop_waiting",
        payload={"inflight": len(inflight), "timeout_s": limit},
    )
    _, pending = await asyncio.wait(inflight, timeout=limit)
    if pending:
        _events.warning(
            "fund_supersede_stop_timeout",
            payload={
                "inflight": len(pending),
                "timeout_s": limit,
                "note": "도는 전환이 시한 안에 안 끝났다 — 끊지 않는다(반쪽 전환 방지). "
                "다시 리더가 되면 복원이 펀드 락을 기다린다",
            },
        )


def _schedule_supersede() -> None:
    """되살린 펀드 중 대체 선언이 있는 것을 뒤에 전환한다 — 한 번에 하나만 걸어 둔다."""
    global _supersede_task
    if not any(superseding_playbook(fund.playbook, load_playbooks()) for fund in FUNDS.values()):
        return
    if _supersede_task is not None and not _supersede_task.done():
        return
    _supersede_task = asyncio.create_task(_supersede_later(), name="fund-supersede")


async def _supersede_later() -> None:
    """기동 뒤 마감 밖 창에서 자동 대체 · 미룬 동안은 한 시간마다 다시 잰다 (T332 · T563).

    Note:
        리더가 아니면 시도하지 않고 고리를 끝낸다(`_still_leader` · 새 리더가 기동 뒤에 한다). 한
        바퀴가 예외로 끝나도(선언 읽기 등) 고리는 죽지 않는다 — 오류를 남기고 다음 창에 다시.
    """
    wait = supersede_delay_s(datetime.now(UTC))
    _logger.info("fund_supersede_scheduled: %.0fs", wait)
    await asyncio.sleep(wait)
    await _supersede_round()
    # ⭐ T563 — 미룬 펀드가 있으면 다음 마감 밖 창에 다시 잰다(입금 · 가격 변화로 문이 열린다).
    #    실패(되돌림)는 다시 시도하지 않는다 — 다음 재기동이 한다(예전과 같다).
    while SUPERSEDE_DEFERRED and _still_leader():
        wait = supersede_delay_s(datetime.now(UTC), base=SUPERSEDE_RETRY_S)
        _logger.info("fund_supersede_retry_scheduled: %.0fs", wait)
        await asyncio.sleep(wait)
        await _supersede_round()


async def _supersede_round() -> None:
    """자동 대체 한 바퀴 — 예외가 고리를 조용히 죽이지 않게 (T563)."""
    try:
        await _supersede_funds()
    except Exception as exc:
        _events.error(
            "fund_supersede_round_failed",
            payload={
                "error": str(exc)[:300],
                "note": "자동 대체 한 바퀴가 예외로 끝났다 — 미룬 펀드가 있으면 다음 창에 다시",
            },
        )


async def _supersede_funds() -> int:
    """`superseded_by` 가 선언된 매매법으로 도는 펀드를 그 대체 매매법으로 바꾼다 (T332).

    Returns:
        바꾼 펀드 수.

    Note:
        화면 전환(`PUT /playbook`)과 같은 몸통(`_switch_playbook`) — 열린 포지션은 새 세션이
        이어받는다. ⛔ 실패하면 그 펀드는 옛 매매법으로 계속 돈다(신규 진입을 늘리는 행동이라
        보류가 기본 · 규칙 #8-1) — 오류 로그를 남기고 다음 되살리기(재기동)가 다시 시도한다.

        ⭐ T563 — 시작 문에 막힌 판이 있으면 전환이 **아무것도 안 바꾸고** 미룬다
        (`SwitchDeferredError`). 그때는 경고 `fund_supersede_deferred`(막힌 종목 · 이유 · 필요
        총자본)를 남기고 `SUPERSEDE_DEFERRED` 에 적어 다음 창에 다시 잰다.
        펀드마다 시도 전에 리더인지 본다(아니면 멈춘다). 한 펀드의 시도는 펀드 락 안에서 돌고
        (`_supersede_one`) `asyncio.shield` 로 감싼다 — 고리가 취소돼도(리더 상실 · 종료) 도는
        전환은 끝까지 간다(중간에 끊으면 반쪽 전환).
    """
    done = 0
    for gone in [fund_id for fund_id in SUPERSEDE_DEFERRED if fund_id not in FUNDS]:
        SUPERSEDE_DEFERRED.pop(gone, None)  # 접힌 펀드 — 다시 잴 것이 없다
    for fund in list(FUNDS.values()):
        if not _still_leader():
            _events.warning(
                "fund_supersede_not_leader",
                payload={
                    "fund_id": fund.fund_id,
                    "note": "거래 리더가 아니다 — 전환을 시도하지 않는다(새 리더가 기동 뒤에 한다)",
                },
            )
            break
        attempt = asyncio.ensure_future(_supersede_one(fund))
        _SUPERSEDE_INFLIGHT.add(attempt)  # 고리가 취소돼도 끝까지 가도록 참조를 쥔다
        attempt.add_done_callback(_SUPERSEDE_INFLIGHT.discard)
        if await asyncio.shield(attempt):
            done += 1
    return done


_SUPERSEDE_INFLIGHT: set[asyncio.Future[bool]] = set()
"""도는 자동 대체 시도 — `asyncio.shield` 안쪽 태스크의 참조(루프는 태스크를 약하게만 쥔다)."""


async def _supersede_one(fund: Fund) -> bool:
    """펀드 하나를 대체 매매법으로 바꾼다 — 펀드 락 안에서 (T332 · T563).

    Returns:
        바꿨으면 참. 대체 선언이 없거나 · 미뤘거나 · 실패(되돌림)했거나 · 기다리는 사이
        접혔으면 거짓.

    Note:
        대체 대상은 락 안에서 다시 낸다 — 기다리는 사이 화면 전환이 이미 바꿨을 수 있다.
    """
    async with _fund_lock(fund.fund_id):
        if FUNDS.get(fund.fund_id) is not fund:
            return False  # 기다리는 사이 접혔다
        target = superseding_playbook(fund.playbook, load_playbooks())
        if target is None:
            SUPERSEDE_DEFERRED.pop(fund.fund_id, None)
            return False
        before = fund.playbook
        _events.info(
            "fund_playbook_superseding",
            payload={"fund_id": fund.fund_id, "from": before, "to": target},
        )
        try:
            await _switch_playbook(fund, target, {})
        except SwitchDeferredError as exc:
            SUPERSEDE_DEFERRED[fund.fund_id] = exc.payload
            _events.warning(
                "fund_supersede_deferred",
                payload={
                    **exc.payload,
                    "retry_after_s": SUPERSEDE_RETRY_S,
                    "note": "아무것도 안 바꿨다 — 옛 매매법 · 옛 판 · 옛 펀드 묶음 그대로. "
                    "다음 마감 밖 창(또는 다음 재기동)에 다시 잰다",
                },
            )
            return False
        except Exception as exc:
            SUPERSEDE_DEFERRED.pop(fund.fund_id, None)
            _events.error(
                "fund_playbook_supersede_failed",
                payload={
                    "fund_id": fund.fund_id,
                    "from": before,
                    "to": target,
                    "error": str(getattr(exc, "detail", exc))[:300],
                    "note": "옛 매매법으로 계속 돈다 — 다음 재기동이 다시 시도한다",
                },
            )
            return False
        SUPERSEDE_DEFERRED.pop(fund.fund_id, None)
        _events.info(
            "fund_playbook_superseded",
            payload={
                "fund_id": fund.fund_id,
                "from": before,
                "to": target,
                "members": len(fund.handles),
                "legs": [leg.attribution for leg in fund.legs],
            },
        )
        return True


@router.post("/{fund_id}/resync")
async def resync(fund_id: str) -> dict[str, Any]:
    """**갈린 세션의 원장을 지금 거래소 상태로 재정렬한다** (사용자 요구 2026-09-01).

    Args:
        fund_id: 펀드.

    Returns:
        갱신된 펀드 현황 + 재정렬한 종목들.

    Raises:
        HTTPException: 404 — 펀드가 없다.

    Note:
        🔴 **복구 불가한 과거를 버리고 앵커한다.** 재사용된 계정에 며칠치가 쌓이고
        원장이 재개로 낡으면 어느 손익도 진짜가 아닌 복구 불가 상태가 된다. 외과적
        교정 대신, 갈린 세션(포지션 갈림·회계 갈림)만 골라 *지금 거래소 상태* 에
        앵커한다 — 워터마크·실현 앵커를 지금으로, 포지션 재이어받기, 갈림 플래그 해제.

        ⛔ **리셋이 아니다.** 거래소 계정·돈·포지션은 안 건드린다. **깨끗한 세션은
        안 건드린다** — 갈린 것만 재정렬해 정상 세션의 실적을 안 지운다.

        ⚠️ 공유 계정에선 세션별 거래소 현금을 못 가르므로 equity 는 원장 기준을
        유지한다(라이브 전용 계정이면 진짜 잔고로 앵커 가능). 지금은 표시 실현·감사
        기준점만 옮긴다 — 그래도 허구 손익이 화면·대조에서 사라진다.
    """
    resynced: list[str] = []
    async with _fund_locked(fund_id) as fund:  # T563 — 전환 · 편집과 겹치지 않게
        for sym, handle in fund.handles.items():
            live = SESSIONS.get(handle)
            runner = LIVE_RUNNERS.get(handle)
            if live is None or runner is None:
                continue
            # 🔴 **갈린 세션만** — 깨끗한 세션의 정상 실적을 안 지운다.
            if live.session.reconciled and live.session.accounting_ok:
                continue
            with contextlib.suppress(Exception):
                await runner.resync_ledger()
                resynced.append(sym)
        await _tick(fund)  # 재정렬된 실현으로 총자본·TWR 갱신 (앵커 포함)
    status = await _status(fund)
    status["resynced"] = resynced
    return status


async def _account_headroom(market: str) -> tuple[Decimal, Decimal] | None:
    """(계좌 총액, 이미 원장에 배정된 합) — 입금이 실제 돈에 덮이는지 보는 두 값.

    Args:
        market: 거래소.

    Returns:
        `(total, pooled)`. 계좌를 못 읽으면 None — 그때는 입금을 **확인할 수 없다**고 말해야
        한다 (조용히 통과시키지 않는다 · 절대 규칙 #8).

    Note:
        총액 = 쓸 수 있는 돈 + 포지션에 잡힌 증거금 (리포트 `_account_summary` 와 같은 정의).
        배정 합 = 이 거래소에서 도는 모든 세션 원장의 equity — 펀드 안팎을 가리지 않는다.
        같은 계좌를 여러 판이 나눠 쓰므로, 남은 자리(headroom) = 총액 - 배정 합이다.
    """
    from updown.apps.api.exchange import (
        _all_live,  # pyright: ignore[reportPrivateUsage]
        _orders_adapter,  # pyright: ignore[reportPrivateUsage]
        _tracked,  # pyright: ignore[reportPrivateUsage]
    )

    try:
        orders = _orders_adapter(market)
        balance = await orders.get_balance()
        tracked = await _tracked(orders, market)
        positions = (await _all_live(orders, market, tracked)).get("positions", [])
        locked = sum((Decimal(str(p.get("margin", "0") or "0")) for p in positions), Decimal(0))
        total = Decimal(str(balance.cash)) + locked
    except Exception as exc:
        _logger.warning("fund_headroom_unavailable: %s %s", market, str(exc)[:160])
        return None
    pooled = Decimal(0)
    for handle, live in SESSIONS.items():
        runner = LIVE_RUNNERS.get(handle)
        if runner is not None and runner.instrument.market.value == market:
            pooled += live.session.ledger.equity
    return total, pooled


async def _wallet_total(market: str) -> Decimal | None:
    """거래소가 **직접 말하는** 지갑 총액 — 앵커의 기준 (T285 · 2026-09-18).

    Args:
        market: 거래소.

    Returns:
        지갑 총액(가용 + 포지션 증거금 + **대기 주문 증거금** · 미실현 제외). 못 읽으면 None.

    Note:
        🔴 총액을 `가용 + 포지션 증거금` 으로 **재구성하면 안 된다** (2026-09-17~18 실계좌 실측).
        16:00 에 낸 지정가 진입 주문이 04:00 까지 걸려 있는 동안 그 주문 증거금 33.5 USDT 가
        빠져 계좌가 298.09 → 264.58 로 읽혔고, 앵커가 그것을 손실로 적어 세 틱 동안 예산이
        11% 줄고 없던 낙폭 11.8% 가 장부에 남았다. 돈은 한 푼도 안 움직였다. 어댑터의
        `margins()` 가 주는 거래소의 `total` 을 그대로 쓴다. `margins()` 가 없는 어댑터만
        예전 재구성 값으로 떨어진다.
    """
    try:
        from updown.apps.api.exchange import _orders_adapter  # pyright: ignore[reportPrivateUsage]

        orders: Any = _orders_adapter(market)
        if hasattr(orders, "margins"):
            raw = cast("dict[str, str]", await orders.margins())
            return Decimal(str(raw["total"]))
    except Exception as exc:
        _logger.warning("fund_wallet_total_unavailable: %s %s", market, str(exc)[:160])
        return None
    facts = await _account_headroom(market)
    return None if facts is None else facts[0]


async def _anchor_for(fund: Fund) -> Anchored | None:
    """이번 틱의 자동 앵커 — 유일한 소유자일 때 계좌 총액과 입출금을 읽는다 (T285).

    Args:
        fund: 펀드.

    Returns:
        앵커 결과. 못 하면 None — 이유는 `fund.anchor_skipped` 에 남기고 화면이 그대로 보여 준다.

    Note:
        🔴 거래소는 "이 펀드의 돈" 을 모른다. 같은 거래소에 다른 펀드나 펀드 밖 단독 판이
        있으면 계좌 총액을 나눌 근거가 없어 앵커하지 않는다(증분 모형 그대로 · 조용히 넘기지
        않고 이유를 적는다).
        첫 앵커는 모드만 정하고 과거 입출금은 세지 않는다 — 그 전 돈은 이미 장부(투입 원금)에 있다.
    """
    market = fund.market
    others = [f.fund_id for f in FUNDS.values() if f.fund_id != fund.fund_id and f.market == market]
    if others:
        return _anchor_skip(fund, f"같은 거래소에 다른 펀드 {len(others)}개")
    mine = set(fund.handles.values())
    strangers: list[str] = []
    for handle in SESSIONS:
        runner = LIVE_RUNNERS.get(handle)
        if handle not in mine and runner is not None and runner.instrument.market.value == market:
            strangers.append(runner.instrument.symbol)
    if strangers:
        return _anchor_skip(
            fund, f"펀드 밖 단독 판 {len(strangers)}개({' '.join(sorted(strangers)[:8])})"
        )
    total = await _wallet_total(market)
    if total is None:
        return _anchor_skip(fund, "거래소 계좌를 읽을 수 없음")
    try:
        from updown.apps.api.exchange import _orders_adapter  # pyright: ignore[reportPrivateUsage]

        orders = _orders_adapter(market)
        rows: list[dict[str, Any]] = await orders.account_book(limit=ANCHOR_BOOK_ROWS)
    except Exception as exc:
        return _anchor_skip(fund, f"자금 원장을 읽을 수 없음: {str(exc)[:60]}")
    now = datetime.now(UTC)
    ledger = fund.coordinator.engine.ledger
    state = fund.anchor
    outside = Decimal(0)
    if state is None:
        state = initial_state(total, ledger.contributed, ledger.balance)
        _, seen = dnw_since(rows, None, ())  # 지금까지의 입출금은 열쇠만 기억 — 다시 안 센다
        state = replace(state, seen=seen)
        dnw = Decimal(0)
    else:
        dnw, seen = dnw_since(rows, state.at, state.seen)
        state = replace(state, seen=seen)
        outside = await _outside_pnl(fund, orders, rows, state.at)
    result = anchored(state, total, dnw, now, outside)
    fund.anchor_skipped = None
    _logger.info(
        "fund_anchored: %s mode=%s total=%s before=%s dnw=%s outside=%s idle=%s",
        fund.fund_id,
        result.state.mode,
        f"{total:.2f}",
        f"{result.equity_before_flow:.2f}",
        f"{dnw:.2f}",
        f"{outside:.2f}",
        f"{result.state.idle:.2f}",
    )
    return result


def _anchor_skip(fund: Fund, why: str) -> None:
    """앵커를 건너뛴다 — 이유를 펀드에 적고 **로그에도 남긴다** (T606 · 2026-10-28).

    Note:
        🔴 10-16 ~ 10-27 실계좌: 반쪽 전환이 남긴 펀드 밖 판 8 개 때문에 앵커가 11 일 동안 한 번도
        안 돌았는데 `fund.anchor_skipped` 만 바뀌어(화면 한 줄) 로그 · 사건 어디에도 없었다. 그 사이
        원장 ≠ 거래소 차(입양 배율 · 반올림 · 청산가)가 펀드 잔고에 영구히 쌓였다(+0.88). 4H 틱
        한 번에 한 줄이라 서버 자원에 뜻있는 비용은 없다. 사유가 같으면 WARNING 을 거듭 찍지 않는다
        (INFO).
    """
    level = _logger.info if fund.anchor_skipped == why else _logger.warning
    fund.anchor_skipped = why
    level("fund_anchor_skipped: %s %s", fund.fund_id, why)
    return None


ANCHOR_BOOK_ROWS = 300
"""앵커가 읽는 자금 원장 줄 수 — 한 시간에 사람 매매가 몰려도(10-08 BTC 7회전 ≈ 50줄) 넉넉하게."""


async def _outside_pnl(
    fund: Fund, orders: Any, rows: list[dict[str, Any]], after: datetime | None
) -> Decimal:
    """마지막 앵커 뒤 매매법 밖 주문(사람)의 손익 · 수수료 — 흐름으로 뺄 몫 (사용자 2026-10-15).

    Args:
        fund: 펀드(종목 = 매매법이 도는 계약).
        orders: 주문 어댑터(`finished_orders` · `finished_stops`).
        rows: 자금 원장 행들.
        after: 마지막 앵커 시각.

    Returns:
        사람 몫 합. 이름 표를 못 읽으면 0 — 앵커는 그대로 하고(성과에 섞이는 쪽) 경고만 남긴다.
    """
    if after is None:
        return Decimal(0)
    read_orders = getattr(orders, "finished_orders", None)
    read_stops = getattr(orders, "finished_stops", None)
    if read_orders is None or read_stops is None:
        return Decimal(0)
    members = frozenset(fund.coordinator.engine.basket.symbols)
    # T852 F4 — 경보는 **정말 앞을 못 봤을 때만**(가장 오래된 줄도 마지막 앵커보다 새것). 예전에는
    # 받은 줄 수가 상한에 찼는지만 봐서 틱마다 떴다(57 / 57) — 늘 뜨는 경보는 경보가 아니다.
    if len(rows) >= ANCHOR_BOOK_ROWS and not rows_reach(rows, after):
        _logger.warning(
            "fund_outside_rows_capped: %s — 자금 원장 %d줄이 마지막 앵커(%s)까지 못 닿았다",
            fund.fund_id,
            len(rows),
            after.isoformat(),
        )
    # 이름표는 펀드 종목의 손익 · 수수료 줄을 가를 때만 쓴다 — 그런 줄이 없으면 안 받는다.
    if not names_needed(rows, after, members):
        return outside_since(rows, after, members, {}, {})
    try:
        found = cast("list[dict[str, str]]", await read_orders(limit=1000))
        stop_texts = cast("dict[str, str]", await read_stops(limit=ANCHOR_BOOK_ROWS))
    except Exception as exc:
        _logger.warning("fund_outside_unreadable: %s %s", fund.fund_id, str(exc)[:120])
        return Decimal(0)
    texts = {str(o.get("id", "")): str(o.get("text", "")) for o in found if o.get("id")}
    return outside_since(rows, after, members, texts, stop_texts)


async def _tick(fund: Fund, flow: CashFlow | None = None) -> TickReport:
    """펀드 틱 — 거래소 계좌에 총자본을 맞춘 뒤(자동 앵커) 예산을 다시 나누고 저장한다 (T285).

    Args:
        fund: 펀드.
        flow: 화면에서 기록한 입출금 (없으면 None). `drift` 모드에선 유휴 현금에서 펀드로
            옮겨 온 것이다.

    Returns:
        이번 틱 보고.

    Note:
        모든 틱(4h 루프 · 수동 · 입출금 · 편집 · 전략 전환 · 재정렬 · 복원)이 여기를 지난다 — 앵커가
        빠지는 경로가 없어야 장부가 다시 새지 않는다. 앵커를 못 하면 증분 모형으로 돈다.
    """
    found = await _anchor_for(fund)
    anchor_value: Decimal | None = None
    auto_flow: CashFlow | None = None
    if found is not None:
        anchor_value = found.equity_before_flow
        state = found.state
        if found.flow != 0:
            note = "거래소 입출금 자동 반영"
            if found.outside != 0:
                note = (
                    "매매법 밖 주문(수동) 손익 — 성과가 아니라 입출금으로(사용자 2026-10-15)"
                    if found.flow == found.outside
                    else "거래소 입출금 · 매매법 밖 주문(수동) 손익 자동 반영"
                )
            auto_flow = CashFlow(at=state.at or datetime.now(UTC), amount=found.flow, note=note)
        if flow is not None:
            state = manual_flow(state, flow.amount)
        fund.anchor = state
    report = fund.coordinator.tick(flow if flow is not None else auto_flow, anchor=anchor_value)
    _save_fund(fund)
    return report


@router.post("/{fund_id}/deposit")
async def deposit(fund_id: str, payload: Annotated[dict[str, Any], Body()]) -> dict[str, Any]:
    """입출금 — 양수 입금, 음수 출금. 흡수하고 즉시 재분배한다.

    Args:
        fund_id: 펀드.
        payload: `{amount, note}`. `amount` 양수=입금, 음수=출금.

    Returns:
        갱신된 펀드 현황.

    Raises:
        HTTPException: 404 펀드 없음 · 400 금액을 못 읽음 · 0 · 잔고를 넘는 출금.

    Note:
        🔴 입금은 **성과가 아니다** — TWR 은 안 오르고 잔고만 는다 (§4.18). 배치는 이 틱에서.

        ⚠️ 출금이 잔고를 넘으면 거절한다 (2026-09-07). 전에는 `TwrLedger.step` 이 0 으로
        **조용히** 잘라 펀드가 빈 채로 돌았다 — 조용한 실패는 금지다 (절대 규칙 #8).
        ⛔ 거래소 이체는 여기서 하지 않는다 — 이것은 원장 사건이고 돈은 사람이 옮긴다.
    """
    _fund_or_404(fund_id)
    try:
        amount = Decimal(str(payload["amount"]))
    except (KeyError, ArithmeticError, ValueError) as exc:
        raise HTTPException(400, f"금액을 못 읽었다: {payload.get('amount')!r}") from exc
    if amount == 0:
        raise HTTPException(400, "금액이 0 이다 — 입금은 양수, 출금은 음수")
    async with _fund_lock(fund_id):  # T563 — 전환 · 편집 · 틱과 겹치지 않게
        return await _deposit_locked(_fund_or_404(fund_id), amount, payload)


async def _deposit_locked(
    fund: Fund, amount: Decimal, payload: Mapping[str, Any]
) -> dict[str, Any]:
    """입출금 몸통 — 펀드 락 안에서 (`deposit` · T563)."""
    balance = fund.coordinator.engine.balance
    if amount < 0 and -amount > balance:
        raise HTTPException(400, f"출금 {-amount} 이 펀드 잔고 {balance} 를 넘는다")
    if amount > 0:
        # 🔴 거래소에 없는 돈은 원장에 못 넣는다 (사용자 2026-09-07) — 넣으면 다음 진입이 없는
        #    돈으로 사이징돼 거절되고 감사에 wallet_drift 가 뜬다. 여기서 막고 얼마 부족한지 말한다.
        facts = await _account_headroom(fund.market)
        if facts is None:
            raise HTTPException(
                503, "거래소 계좌를 읽을 수 없어 입금을 확인할 수 없다 — 잠시 뒤 다시"
            )
        total, pooled = facts
        headroom = total - pooled
        if amount > headroom:
            short = amount - headroom
            room = max(headroom, Decimal(0))
            raise HTTPException(
                400,
                f"잔고가 {short:.2f} USDT 부족합니다 — 계좌 총액 {total:.2f} 중 이미 배정된 "
                f"원장 합이 {pooled:.2f} 라 넣을 수 있는 최대는 {room:.2f} 입니다",
            )
    if fund.anchor is not None and fund.anchor.mode == MODE_ACCOUNT:
        # ⭐ 계좌 모드(계좌 = 펀드)는 거래소 입출금을 자금 원장에서 자동으로 읽는다 (T285).
        #    여기서 또
        #    적으면 두 번 센다 — 거래소에 넣고 "지금 리밸런싱" 을 누르면 반영된다.
        raise HTTPException(
            400,
            "이 펀드는 계좌 전체를 굴려서 거래소 입출금을 자동으로 읽습니다 — 거래소에 넣고 "
            "'지금 리밸런싱' 을 누르면 반영됩니다",
        )
    flow = CashFlow(at=datetime.now(UTC), amount=amount, note=str(payload.get("note", "")))
    report = await _tick(fund, flow)
    return {
        "balance": str(report.balance),
        "twr_return": str(report.twr_return),
        "flow": str(amount),
    }


# ───────────────────────── 낙폭 브레이크 한 번 풀기 (사람의 결정) ─────────────────────────

BRAKE_RELEASE_KEY = "fund_brake_release"
"""app_settings 키 — **풀기 요청**. 값이 `all` 이거나 펀드 id 면 리더가 그 펀드의 브레이크 원장을
지금 잔고에서 다시 열고 키를 지운다(`consume_brake_release`). 서버에서 사람이 스크립트로 적는다
(`scripts/ops/request_brake_release.sh`) — 화면 버튼(관리자 비밀번호)과 같은 일을 한다."""

BRAKE_RELEASE_LAST_KEY = "fund_brake_release_last"
"""app_settings 키 — **마지막으로 푼 기록**(`시각|펀드|누가|풀기 전 낙폭 %`). 프로세스 로그는
재배포에 사라지므로 누가 언제 풀었는지를 DB 에 남긴다. 새 상태가 아니다 — 읽기 전용 꼬리표."""

BRAKE_RELEASE_EVERY = 60.0
"""풀기 요청을 보는 간격(초) — 사람이 기다릴 만한 길이. DB 한 줄 읽기라 싸다."""


def _release_brake(fund: Fund, by: str) -> dict[str, Any]:
    """펀드의 브레이크 원장을 **지금 잔고에서 고점 1.0 으로** 다시 연다 — 펀드 락 안에서 부른다.

    Args:
        fund: 펀드.
        by: 누가 풀었나(이메일 · 요청 경로).

    Returns:
        `{fund_id, by, at, drawdown_before_pct, key, balance}`.

    Raises:
        HTTPException: 409 — 브레이크 원장이 아직 없다(문이 안 붙은 펀드 · 풀 것이 없다).

    Note:
        🔴 **리스크를 늘리는 행동이다** — 다음 새 진입부터 줄이지 않은 크기로 든다. 그래서
        사람의 결정(관리자 비밀번호 버튼 · 서버 스크립트)으로만 오고, 로그를 먼저 남긴다(P5).
        다리 개정 · 매매법이 바뀌는 것만으로는 풀리지 않는다(`_ensure_brake_key` · T414 승계) —
        이 길은 그 결정을 뒤집지 않고 "사람이 한 번 푼다" 를 따로 둔 것이다.
        펀드 원장(실제 잔고) · 포지션 · 주문은 안 건드린다. 열쇠는 그대로 둔다.
    """
    coord = fund.coordinator
    if coord.core is None:
        raise HTTPException(409, f"{fund.fund_id} 에는 브레이크 원장이 아직 없다 — 풀 것이 없다")
    before = coord.core.drawdown_pct
    at = datetime.now(UTC)
    out = {
        "fund_id": fund.fund_id,
        "by": by,
        "at": at.isoformat(),
        "drawdown_before_pct": str(before),
        "key": coord.core_key,
        "balance": str(coord.engine.balance),
    }
    _events.warning(
        "fund_brake_released",
        payload=out | {"note": "사람의 결정으로 브레이크 원장을 지금 잔고에서 다시 연다"},
    )
    coord.reset_brake(coord.core_key)
    _save_fund(fund)
    return out


async def _note_brake_release(done: Mapping[str, Any]) -> None:
    """마지막 풀기를 DB 에 남긴다 — 못 남겨도 풀기는 이미 끝났다(경고만)."""
    store = settings_store()
    if store is None:
        return
    line = "|".join(str(done.get(k, "")) for k in ("at", "fund_id", "by", "drawdown_before_pct"))
    try:
        await store.put(BRAKE_RELEASE_LAST_KEY, line, by=str(done.get("by", "")))
    except Exception as exc:
        _logger.warning("fund_brake_release_note_failed: %s", str(exc)[:160])


@router.post("/{fund_id}/brake/release")
async def release_brake(
    fund_id: str, request: Request, payload: Annotated[dict[str, Any], Body()]
) -> dict[str, Any]:
    """낙폭 브레이크를 **한 번 푼다** — 브레이크 원장의 고점을 지금 잔고로 (사용자 2026-11-24).

    Args:
        fund_id: 펀드.
        request: 요청 — 슈퍼관리자(`manage_roles`)만. 호출자가 없으면(시험 · 내부) 통과한다.
        payload: `{admin_pw}` — 전 판 정지 스위치와 같은 관리자 비밀번호.

    Returns:
        `{fund_id, by, at, drawdown_before_pct, key, balance}`.

    Raises:
        HTTPException: 권한 · 비밀번호(403 · 429 · 503) · 펀드 없음(404) · 브레이크 원장 없음(409).

    Note:
        새 진입 크기가 바로 돌아온다(문은 낙폭을 매번 읽는다). 든 포지션 · 손절은 그대로다.
    """
    who = getattr(request.state, "caller", None)
    if who is not None and not who.has(Cap.MANAGE_ROLES):
        raise HTTPException(403, "브레이크 풀기는 슈퍼관리자만 할 수 있다")
    _check_admin_pw(payload)
    by = str(getattr(who, "email", "") or "") or "brake/release"
    async with _fund_locked(fund_id) as fund:
        done = _release_brake(fund, by)
    await _note_brake_release(done)
    return done


async def consume_brake_release() -> list[dict[str, Any]]:
    """DB 에 남은 풀기 요청이 있으면 한 번 풀고 요청을 지운다 (리더만).

    Returns:
        푼 펀드들의 기록. 요청이 없거나 리더가 아니면 빈 목록.

    Note:
        🔴 **요청을 먼저 지운다.** 풀고 나서 지우다 실패하면 1 분마다 다시 풀려 브레이크가 꺼진
        것과 같아진다 — 지우기가 실패하면(DB 불통) 풀지 않고 다음 바퀴에 다시 본다.
        펀드가 아직 다 안 붙었으면(기동 직후) 요청을 그대로 둔다 — 없는 펀드에 쓰고 버리지 않는다.
    """
    store = settings_store()
    if store is None or not _still_leader() or not FUNDS or PENDING_FUNDS:
        return []
    wanted = (await store.get(BRAKE_RELEASE_KEY) or "").strip()
    if not wanted:
        return []
    await store.put(BRAKE_RELEASE_KEY, "", by="ops-request")
    targets = list(FUNDS) if wanted == "all" else [wanted]
    done: list[dict[str, Any]] = []
    for fund_id in targets:
        async with _fund_lock(fund_id):
            fund = FUNDS.get(fund_id)
            if fund is None:
                _logger.warning("fund_brake_release_unknown: %s", fund_id)
                continue
            try:
                done.append(_release_brake(fund, "ops-request"))
            except HTTPException as exc:
                _logger.warning("fund_brake_release_skipped: %s %s", fund_id, exc.detail)
    for item in done:
        await _note_brake_release(item)
    return done


async def brake_release_loop(*, every: float = BRAKE_RELEASE_EVERY) -> None:
    """풀기 요청을 주기적으로 본다 — 한 바퀴가 실패해도 고리는 산다.

    Args:
        every: 간격(초).
    """
    while True:
        await asyncio.sleep(every)
        try:
            await consume_brake_release()
        except Exception as exc:
            _logger.warning("fund_brake_release_failed: %s", str(exc)[:160])


# ───────────────────────── T758 5 단계 — 분기 우주 교체(리더) ─────────────────────────


def _session_busy(handle: str) -> bool:
    """그 판에 열린 포지션 · 대기 진입 계획이 있나 — 있으면 세션을 다시 띄우지 않는다(D12)."""
    live = SESSIONS.get(handle)
    if live is None:
        return False
    session = live.session
    if any(item.outcome is Outcome.OPEN for item in session.ledger.records):
        return True
    return session.pending_entry() is not None


def _rss_mb() -> float:
    """이 프로세스의 RSS(MB) — 리눅스 `/proc/self/status` · 못 읽으면 0(검사 건너뜀)."""
    try:
        for line in Path("/proc/self/status").read_text(encoding="utf-8").splitlines():
            if line.startswith("VmRSS:"):
                return float(line.split()[1]) / 1024
    except (OSError, ValueError, IndexError):
        return 0.0
    return 0.0


def _set_entry(fund: Fund, symbol: str, legs: Sequence[str]) -> None:
    handle = fund.handles.get(symbol)
    if handle and handle in SESSIONS:
        SESSIONS[handle].session.entry_legs = frozenset(legs)
    fund.entry_legs[symbol] = tuple(sorted(legs))


def _apply_carry(fund: Fund, carry: Mapping[str, Sequence[str]], quarter: str) -> None:
    """다리 범위(`FundLeg.symbols`) · 바구니를 "세션이 실제로 싣는 것" 으로 맞춘다.

    엔진 다리는 그대로 둔다.
    """
    leg_syms: dict[str, set[str]] = {}
    for sym, legs in carry.items():
        for leg in legs:
            leg_syms.setdefault(leg, set()).add(sym)
    fund.legs = tuple(
        leg
        if leg.engine is not None
        else replace(leg, symbols=tuple(sorted(leg_syms.get(leg.playbook, ()))))
        for leg in fund.legs
    )
    engine_syms = [s for s in fund.handles if _engine_leg(fund.legs, s) is not None]
    engine_syms += [s for s in fund.engines if s not in engine_syms]
    members = sorted(set(carry) | set(engine_syms))
    fund.coordinator.engine.basket = Basket(
        as_members([(s, Decimal(1)) for s in members]), version=f"universe:{quarter}"
    )


_DELIST_CACHE: dict[str, Any] = {"at": None, "names": frozenset()}
"""Gate 폐지 공지 계약(4 시간 캐시) — 점검마다 거래소를 두드리지 않는다."""
_DELIST_CLOSED: set[str] = set()
"""폐지 공지로 이미 닫으라고 한 종목 — 같은 공지로 닫기를 거듭 부르지 않는다."""


async def _delisting_now(now: datetime, cfg: RotationConfig) -> frozenset[str]:
    """Gate 에서 폐지 공지가 붙은 계약 이름들 — 4 시간에 한 번 읽는다(실패면 지난 값 · 경고).

    Args:
        now: 지금(UTC).
        cfg: 교체 실행 설정(캐시 간격).

    Returns:
        계약 이름들.
    """
    at = cast("datetime | None", _DELIST_CACHE["at"])
    if at is not None and now - at < timedelta(seconds=cfg.delist_every_s):
        return cast("frozenset[str]", _DELIST_CACHE["names"])
    facts = gate_universe_facts()
    try:
        table = await facts.contracts()
    except Exception as exc:  # 못 읽으면 지난 값으로 — 다음 점검이 다시(조용히 넘기지 않음)
        _events.warning("universe_delisting_unreadable", payload={"error": str(exc)[:200]})
        return cast("frozenset[str]", _DELIST_CACHE["names"])
    finally:
        await facts.aclose()
    names = frozenset(n for n, (_trading, delisting) in table.items() if delisting)
    _DELIST_CACHE.update(at=now, names=names)
    return names


_NO_SNAPSHOT_WARNED: set[tuple[str, date]] = set()
"""목록 없음 경고를 낸 (펀드, 분기) — 5 분 점검마다 같은 경고를 내지 않는다."""

ROTATION_STUCK_AFTER = 3
"""교체가 같은 종목을 이만큼 **연달아** 못 띄우면 오류로 한 번 올린다(T1175 · 규칙 #8).

점검 간격이 5 분이라 세 번 = 15 분 = 가장 짧은 판정 봉 하나다 — 그 종목은 그동안 판이 없어 진입도
관리도 없다. 2026-12-04 에 한 종목이 두 시간 넘게(18 번) 못 떴는데 경고만 쌓였다. 관측 문턱이고
매매 값이 아니다.
"""

_ROTATION_FAILS: dict[tuple[str, str], int] = {}
"""`(펀드, 종목)` → 교체가 연달아 못 띄운 횟수 — 뜨면 지운다."""


def _note_spawn_failure(fund_id: str, symbol: str, error: str) -> None:
    """교체의 띄우기 실패를 세고, 문턱에 닿는 순간 오류로 한 번 올린다 (T1175).

    Args:
        fund_id: 펀드.
        symbol: 못 띄운 종목.
        error: 실패 문구.
    """
    seen = _ROTATION_FAILS.get((fund_id, symbol), 0) + 1
    _ROTATION_FAILS[(fund_id, symbol)] = seen
    if seen == ROTATION_STUCK_AFTER:
        _events.error(
            "fund_rotation_member_stuck",
            payload={
                "fund_id": fund_id,
                "symbol": symbol,
                "fails": seen,
                "error": error[:200],
                "note": "교체가 이 종목을 연달아 못 띄웠다 — 그동안 판이 없다(진입 · 관리 없음)",
            },
        )


async def _apply_delistings(fund: Fund, now: datetime, cfg: RotationConfig) -> None:
    """폐지 공지 종목의 신규 진입을 막고 보유를 닫는다(D6 · 리스크 감소 · 쉬는 분에도).

    Args:
        fund: 우주 펀드(펀드 락 안에서 부른다).
        now: 지금(UTC).
        cfg: 교체 실행 설정.
    """
    for sym in sorted(await _delisting_now(now, cfg)):
        handle = fund.handles.get(sym)
        if handle is None:
            continue
        _set_entry(fund, sym, ())
        if _session_busy(handle) and sym not in _DELIST_CLOSED:
            _DELIST_CLOSED.add(sym)
            _events.warning(
                "universe_delisting_seen",
                payload={
                    "fund_id": fund.fund_id,
                    "symbol": sym,
                    "note": "폐지 공지 — 진입 0 · 보유 닫음(D6)",
                },
            )
            await _close_live_position(handle)


async def _universe_step(fund: Fund, now: datetime, cfg: RotationConfig) -> dict[str, Any]:
    """우주 펀드 한 번 점검 — 계획을 다시 세우고 진입 범위는 바로, 띄우기 · 거두기는 묶음만큼.

    Args:
        fund: 우주 펀드(펀드 락 안에서 부른다).
        now: 지금(UTC).
        cfg: 교체 실행 설정.

    Returns:
        요약(로그 · 시험용).

    Note:
        🔴 같은 입력이면 같은 계획이다 — 중간에 멈춰도(재기동 · 리더 상실) 다음 점검이
        남은 것만 한다.
        진입 범위 좁히기는 I/O 가 없어 즉시 다 한다(새 분기가 오는 순간 빠진 다리의 신규 진입 0).
        띄우기 · 거두기는 한 번에 `batch` 종목 · 종목 사이 `stagger_s` · 종목마다 양보
        (T759 루프 공백).
    """
    if fund.universe is None:
        return {"action": "not_universe"}
    q = quarter_start(now.date())
    legs_gate = await _universe_legs(fund.universe, q)
    quarter = q.isoformat()
    if legs_gate is None and fund.universe_quarter:
        # 이번 분기 스냅샷이 아직 없다(실패 · 계산 전) — 지난 목록으로 수렴만 계속한다(R4).
        quarter = fund.universe_quarter
        legs_gate = await _universe_legs(fund.universe, date.fromisoformat(quarter))
    if legs_gate is None:
        # 목록이 없어도(규칙 변경 · 작업 실패) 돌던 펀드는 그대로 둔다. 경고는 낸다(규칙 #8).
        # 폐지 공지 처리는 리스크 감소라 목록과 상관없이 돈다(규칙 #8-1).
        if (fund.fund_id, q) not in _NO_SNAPSHOT_WARNED:
            _NO_SNAPSHOT_WARNED.add((fund.fund_id, q))
            _events.warning(
                "fund_universe_no_snapshot",
                payload={
                    "fund_id": fund.fund_id,
                    "quarter": q.isoformat(),
                    "kept_quarter": fund.universe_quarter,
                    "note": "지금 규칙의 목록이 없다 — 돌던 종목 · 다리를 그대로 둔다",
                },
            )
        await _apply_delistings(fund, now, cfg)
        _save_fund(fund)
        return {"action": "no_snapshot", "quarter": q.isoformat()}
    mine = {leg.playbook for leg in fund.legs if leg.engine is None}
    scopes = {k: v for k, v in legs_gate.items() if k in mine}
    # ⭐ T1045 — 공지 사건 다리: 종목은 분기 목록이 아니라 사건이 정한다(진입 봉 판정 동안 판을
    #    띄운다).
    for leg_id, syms in (await _announcement_scopes(fund, now)).items():
        scopes[leg_id] = tuple(sorted({*scopes.get(leg_id, ()), *syms}))
    # T852 F1 — 복원 때 못 떠서 적어 둔 멤버 중 **이번 목록에 없는 것은 잊는다**(파일에 도로
    # 쓰이지 않게). 목록에 있는 것은 아래 계획이 띄우거나, 판이 돌아오면 다시 묶인다.
    listed = {sym for syms in scopes.values() for sym in syms}
    for sym in [s for s in fund.absent if s not in listed]:
        del fund.absent[sym]
    session_syms = [s for s in fund.handles if _engine_leg(fund.legs, s) is None]
    running = {s: _legs_of_symbol(fund.legs, s) for s in session_syms}
    busy = {s: _session_busy(fund.handles[s]) for s in session_syms}
    actions = plan_rotation(scopes, running, busy)
    todo = [a for a in actions if a.action in (SPAWN, RESPAWN, DROP)]
    if fund.universe_quarter != quarter:
        _events.info(
            "fund_rotation_planned",
            payload={
                "fund_id": fund.fund_id,
                "from": fund.universe_quarter,
                "to": quarter,
                "counts": {
                    k: sum(1 for a in actions if a.action == k)
                    for k in sorted({a.action for a in actions})
                },
                "spawn": [a.symbol for a in actions if a.action == SPAWN],
                "drop": [a.symbol for a in actions if a.action == DROP],
                "wind_down": [a.symbol for a in actions if a.action == WIND_DOWN],
            },
        )
        fund.universe_quarter = quarter
    # ① 진입 범위 — 즉시. 거둘 것(목록 밖)은 먼저 0 으로. 다시 띄울 것은 거두는 걸음까지
    #    **남는 다리**(지금 세트 ∩ 새 목록)만 연다(T1178) — 쉬는 분 · 묶음 대기 동안 규칙이 그대로인
    #    다리의 진입을 놓치지 않게. 거두기 직전에 0 으로 닫는다(아래 ② — 거두기 전 새 진입이 끼지
    #    않게 하는 옛 문은 그 자리로 옮겼다).
    for a in actions:
        if a.action in (KEEP, NARROW, WIND_DOWN):
            _set_entry(fund, a.symbol, a.entry_legs)
        elif a.action == RESPAWN and a.symbol in fund.handles:
            _set_entry(fund, a.symbol, a.hold_legs)
        elif a.action == DROP and a.symbol in fund.handles:
            _set_entry(fund, a.symbol, ())
    # ①-2 분기 중 폐지 공지(D6) — 모든 다리 신규 진입 0 · 보유는 닫는다(리스크 감소 · 쉬는 분에도)
    await _apply_delistings(fund, now, cfg)
    done: list[str] = []
    skipped = ""
    if todo and cfg.quiet(now.minute):
        skipped = "quiet"
    elif todo:
        spawns = [a for a in todo if a.action in (SPAWN, RESPAWN)][: cfg.batch]
        rss = _rss_mb()
        if spawns and rss and rss + len(spawns) * cfg.board_mb > cfg.rss_limit_mb:
            _events.warning(
                "fund_rotation_memory_hold",
                payload={
                    "fund_id": fund.fund_id,
                    "rss_mb": round(rss),
                    "want": len(spawns),
                    "limit_mb": cfg.rss_limit_mb,
                },
            )
            spawns = []
            skipped = "memory"
        drops = [a for a in todo if a.action in (DROP, RESPAWN)]
        drops = [a for a in drops if a.action == DROP][: cfg.batch] + [
            a for a in drops if a in spawns
        ]
        # ② 거두기 — 평평한 것만(계획 뒤 진입이 끼었으면 다음 점검으로)
        for a in drops:
            await asyncio.sleep(0)
            handle = fund.handles.get(a.symbol, "")
            # 🔴 T1178 — 문을 **먼저** 닫고(동기) 그다음 평평한지 본다. 이 둘 사이에는 양보가 없어
            #    닫은 뒤 · 거두는 동안 새 진입이 끼지 못한다. 이미 끼어 있었으면 문을 되돌리고
            #    다음 점검으로 넘긴다(그 점검의 계획이 보유 종목의 길로 다시 정한다).
            was = fund.entry_legs.get(a.symbol)
            if handle and a.action == RESPAWN:
                _set_entry(fund, a.symbol, ())
            if handle and _session_busy(handle):
                if a.action == RESPAWN and was is not None:
                    _set_entry(fund, a.symbol, was)
                continue
            fund.handles.pop(a.symbol, None)
            fund.coordinator.release(a.symbol)
            fund.entry_legs.pop(a.symbol, None)
            if handle:
                await _drop_one(handle)
            done.append(f"drop:{a.symbol}")
        # ③ 다리 범위 · 바구니 — 띄울 종목을 미리 넣는다
        #    (`_member_terms` 가 다리 범위에서 세트를 낸다)
        fresh = [a for a in spawns if a.symbol not in fund.handles]
        carried = {s: running[s] for s in running if s in fund.handles}
        _apply_carry(fund, {**carried, **{a.symbol: a.legs for a in fresh}}, quarter)
        # ④ 띄우기 — 묶음 · 간격 · 양보
        if fresh:
            report = await _tick(fund)
            engine = fund.coordinator.engine
            # 🔴 T1175 — 새 멤버의 판 예산 문은 **펀드 단위**로 잰다. 다른 멤버 판들의 저장 예산은
            #    띄운 날의 몫(그날 자본 ÷ 그때 종목 수)이라 합이 지금 자본과 어긋난다 — 판 단위로
            #    재면 손실 · 교체 뒤 새 멤버가 막히고, 이미 내린 종목은 판 없이 남는다(2026-12-04).
            #    총자본은 바로 위 틱이 계좌에 맞춘 값이다.
            room = FundRoom(capital=engine.balance, symbols=frozenset(engine.basket.symbols))
            for a in fresh:
                await asyncio.sleep(cfg.stagger_s)
                share = report.budgets.get(a.symbol, Decimal(0))
                capital = member_share(engine.balance, Decimal(1), engine.basket.weight_sum)
                member_book, member_lev = _member_terms(
                    fund.playbook, fund.leverage, fund.alt_leverage, fund.legs, a.symbol
                )
                try:
                    handle, port = await _spawn_session(
                        a.symbol,
                        share,
                        member_lev,
                        member_book,
                        market=fund.market,
                        capital=capital,
                        booked=min(share, capital),
                        fund_room=room,
                    )
                except Exception as exc:  # 한 종목 실패가 교체를 멈추지 않는다 — 다음 점검이 다시
                    _events.warning(
                        "fund_rotation_member_failed",
                        payload={
                            "fund_id": fund.fund_id,
                            "symbol": a.symbol,
                            "error": str(exc)[:200],
                        },
                    )
                    _note_spawn_failure(fund.fund_id, a.symbol, str(exc))
                    continue
                _ROTATION_FAILS.pop((fund.fund_id, a.symbol), None)
                port.session.entry_legs = frozenset(a.entry_legs)
                fund.entry_legs[a.symbol] = a.entry_legs
                fund.handles[a.symbol] = handle
                fund.coordinator.ports[a.symbol] = port  # type: ignore[index]
                carried[a.symbol] = a.legs
                done.append(f"{a.action}:{a.symbol}")
            # 실제로 뜬 것만 남긴다 — 실패한 종목은 다리 범위 · 바구니에서 뺐다가 다음 점검이 다시
            _apply_carry(fund, carried, quarter)
            _reattach_gate(fund)
    _save_fund(fund)
    left = len(todo) - len(done)
    out = {
        "fund_id": fund.fund_id,
        "quarter": quarter,
        "done": done,
        "left": max(0, left),
        "skipped": skipped,
    }
    if done or todo:
        _events.info("fund_rotation_step", payload=out)
    return out


async def universe_loop() -> None:
    """우주 펀드를 `check_every_s` 마다 점검한다 — 리더에서만 돈다(펀드 락 안 · 저위험 · 수렴)."""
    cfg = load_rotation_config(DEFAULT_UNIVERSE_CONFIG)
    while True:
        await asyncio.sleep(cfg.check_every_s)
        for fund_id in [f.fund_id for f in FUNDS.values() if f.universe is not None]:
            try:
                async with _fund_lock(fund_id):
                    fund = FUNDS.get(fund_id)
                    if fund is not None:
                        await _universe_step(fund, datetime.now(UTC), cfg)
            except Exception as exc:  # 한 펀드 실패가 다른 펀드 · 루프를 멈추지 않는다(경보는 남김)
                _events.error(
                    "fund_rotation_failed",
                    payload={"fund_id": fund_id, "error": f"{type(exc).__name__}: {exc}"[:300]},
                )
