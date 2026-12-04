"""R 배 고정 익절 — 처음 손절 거리의 R 배에 전량 익절 지정가 (T1162 ⑬ · ⑭).

매매법 선언 `take_profit_r` 을 둔 다리에서, 진입할 때 목표가를 "진입가 -/+ R x 처음 손절 거리" 로
정한다. 손절 · 익절의 값은 결정 층이 정한다(절대 규칙 #4) — 세션은 이 값을 기록에 박을 뿐이다.

연구 엔진 정의(T1146 ㉮ `t446_tri_exit_rows.walk(tp_r=R)`)와 같은 식이다:
`목표 = 진입가 x (1 -/+ R x 손절 %)` · 손절 % = 셋업의 (손절 - 계획 진입) ÷ 계획 진입.
체결 판정 차례(같은 봉이면 손절 먼저 · 갭이면 시가)는 세션의 목표 판정이 맡는다.
"""

from __future__ import annotations

from decimal import Decimal


def r_multiple_target(
    *,
    long: bool,
    entry: Decimal,
    plan_entry: Decimal,
    plan_stop: Decimal,
    r_mult: Decimal,
) -> Decimal | None:
    """처음 손절 거리의 `r_mult` 배 자리의 익절 목표가.

    Args:
        long: 롱이면 참(목표가 위) · 숏이면 거짓(목표가 아래).
        entry: 실제로 들 가격(세션의 진입 기준가).
        plan_entry: 셋업의 계획 진입가 — 손절 %의 분모.
        plan_stop: 셋업의 처음 손절가.
        r_mult: R 배수(0 초과).

    Returns:
        목표가. 손절이 진입의 잘못된 쪽이거나(거리 0 이하) 숏 목표가 0 이하로 떨어지면 None
        (닿을 수 없는 목표 — 부르는 쪽은 셋업의 목표를 그대로 둔다).
    """
    if entry <= 0 or plan_entry <= 0 or r_mult <= 0:
        return None
    dist = (plan_entry - plan_stop) / plan_entry if long else (plan_stop - plan_entry) / plan_entry
    if dist <= 0:
        return None
    target = entry * (Decimal(1) + r_mult * dist) if long else entry * (Decimal(1) - r_mult * dist)
    return target if target > 0 else None
