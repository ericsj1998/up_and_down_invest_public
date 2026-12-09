"""다리 문 배선 — 펀드의 모든 판에 다리 문을 끼운다 (T291).

T309 ① 에서 `apps/api/rebalancer._wire_gate` 로부터 꺼냈다. 실계좌 API 와 펀드 재현 도구(T309)가
**같은 배선**을 쓰게 하려고 `orchestration` 에 둔다 — 배선이 두 벌이면 재현이 아니다.
스스로 판단하지 않고 다리 선언을 판에 옮겨 적기만 한다.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from updown.common.domain.instrument import Timeframe
from updown.orchestration.rebalancer.cluster_exit import ClusterExitBook
from updown.orchestration.rebalancer.legs import leg_gate, legs_on, watched_hours
from updown.orchestration.rebalancer.live_adapter import SessionBridge

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping, Sequence
    from decimal import Decimal

    from updown.orchestration.rebalancer.gate import LegGate
    from updown.orchestration.rebalancer.legs import FundLeg
    from updown.orchestration.rebalancer.memory import FundMemory


def wire_legs(
    ports: Mapping[str, object],
    legs: Sequence[FundLeg],
    drawdown: Callable[[], Decimal],
    memory: FundMemory | None = None,
    capital: Callable[[], Decimal] | None = None,
) -> LegGate:
    """다리마다 자기 문을 세워 모든 판에 끼운다.

    Args:
        ports: `{종목: 포트}` — 조정자의 포트 매핑을 **그대로** 넘긴다(종목을 넣고 빼면
            문도 따라간다).
        legs: 다리들(묶음에 적힌 순서).
        drawdown: 지금 펀드 낙폭(0 ~ 1)을 주는 함수 — **매번 장부에서 읽는다**(값을 복사하면
            틱마다 갱신되는 낙폭이 문에 안 닿아 브레이크가 첫 값에 얼어붙는다).
        memory: 조정자의 펀드 기억(T1275) — 문이 **그대로** 읽고 쓴다(복사하지 않는다). 판을 건너
            상태를 드는 다리 선언이 있으면 꼭 넘긴다(없으면 문을 만들 때 멈춘다).
        capital: 지금 펀드 총자본을 주는 함수(T1275) — 열린 위험 합 상한을 선언한 다리가 있으면 꼭
            넘긴다(없으면 문을 만들 때 멈춘다).

    Returns:
        끼운 다리 문(모든 판이 같은 것 하나를 본다).

    Raises:
        ValueError: 그림자 브레이크(`open_risk_cap.shadow_brake`)를 선언한 다리가 있는데 펀드 기억이
            없거나 · 다리마다 꼴이 다른 경우(브레이크 장부는 펀드에 하나다 · 조용히 고르지 않는다) ·
            무리 단위 청산(`cluster_exit`)을 선언했는데 펀드 기억이 없는 경우.

    Note:
        판에는 그 종목에 실린 다리의 노출을 심고, 폭(동시 돌파 수)은 조건부 상한을 선언한 다리의
        **종목에서만** 센다 — 측정이 핵심 6종만 셌다(18종으로 세면 폭 ≥ 4 가 흔해진다).

        ⭐ T1275 C — 그림자 꼴을 펀드 기억(`shadow_mode`)에 적는다. 조정자의 `brake_drawdown` 이
        그것을 보고 **모든 다리**의 브레이크에 그림자 낙폭을 준다(`both`) · 선언이 없으면 None.
    """
    modes = sorted(
        {
            leg.open_risk.shadow_brake
            for leg in legs
            if leg.open_risk is not None and leg.open_risk.shadow_brake is not None
        }
    )
    if len(modes) > 1:
        raise ValueError(f"그림자 브레이크 꼴이 다리마다 다르다: {modes} — 펀드 장부는 하나다")
    if modes and memory is None:
        raise ValueError("그림자 브레이크는 펀드 기억이 있어야 한다(그림자 장부를 둘 곳)")
    # T1275 D — 무리 단위 청산을 선언한 다리가 있으면 책 하나를 세워 모든 판에 끼운다(진입 문과 따로
    #    · 결정 D-7). 기억은 펀드 기억의 책 칸 — 다시 배선돼도 걸린 무리 · 점검 답이 남는다.
    rules = {leg.attribution: leg.cluster_exit for leg in legs if leg.cluster_exit is not None}
    exits: ClusterExitBook | None = None
    if rules:
        if memory is None:
            raise ValueError("무리 단위 청산은 펀드 기억이 있어야 한다(걸린 무리를 둘 곳)")
        exits = ClusterExitBook(
            ports=ports,
            rules=rules,
            slots={leg.attribution: leg.slots for leg in legs if leg.attribution in rules},
            state=memory.cluster,
        )
    split = leg_gate(
        ports, legs, drawdown, memory, capital, None if exits is None else exits.closing_ids
    )
    if memory is not None:
        # T1275 — 판을 뗄 때 옮길 다리(쉼 선언이 지켜보는 다리) · 선언이 없으면 비운다.
        memory.watch = watched_hours(legs)
        # T1275 C — 그림자 꼴(선언이 없으면 None · 장부는 조정자가 틱에서 연다).
        memory.shadow_mode = modes[0] if modes else None
    for symbol, port in ports.items():
        if not isinstance(port, SessionBridge):
            continue
        mine = legs_on(legs, symbol)
        port.session.entry_gate = split
        port.session.fund_exits = exits
        port.session.leg_leverage = {leg.attribution: leg.exposure for leg in mine}
        wide = next((leg for leg in mine if leg.breadth_cap is not None), None)
        port.breadth_bars = 0 if wide is None or wide.breadth_cap is None else wide.breadth_cap.bars
        port.breadth_frame = None if wide is None else Timeframe(wide.timeframe)
    return split
