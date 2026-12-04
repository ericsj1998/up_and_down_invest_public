"""같은 신호 봉 진입의 차례 — 앞 N 봉 수익이 작은 종목부터 (T1162 ⑥ · 연구 R).

"이 봉에 돌파 롱이 여럿 서면 누가 먼저 자리 · 증거금을 받나" 는 자본 배분 판단이라 이 계층에 둔다
(신호를 거르지 않는다 — 차례만). 값은 순수 함수뿐이다: 수익을 받아 차례를 낸다. 봉을 어디서 읽는지,
판을 언제 걷는지는 부르는 쪽(러너 · 재현)이 맡는다.

연구 엔진(`t296_wave62._lof_key` · `lordf=t1111/tbl_r120e`)의 열쇠와 같은 차례다:
(확인 시각 · 조기 줄 먼저) 안에서 점수 있는 줄 먼저 → 점수 큰 순(점수 = -수익 = 수익 작은 순) →
같으면 연구는 씨앗 무작위 · 실계좌는 종목 이름(결정론 · 규칙 #5).
"""

from __future__ import annotations

from collections.abc import Mapping
from decimal import Decimal


def lookback_return(now: Decimal | None, ref: Decimal | None) -> Decimal | None:
    """앞 N 봉 수익(`now ÷ ref - 1`) — 모르면 None.

    Args:
        now: 지금 값(신호 봉 종가 · 조기 줄은 그때 값).
        ref: N 봉 앞 봉 종가.

    Returns:
        수익. 둘 중 하나라도 없거나 0 이하면 None(연구 "점수 없는 줄").
    """
    if now is None or ref is None or now <= 0 or ref <= 0:
        return None
    return now / ref - 1


def rank_order(returns: Mapping[str, Decimal | None]) -> list[str]:
    """수익 작은 종목부터의 차례 — 수익을 모르는 종목은 맨 뒤.

    Args:
        returns: `{종목: 앞 N 봉 수익 | None}`.

    Returns:
        종목 차례(같은 값 · 모름끼리는 이름 순).
    """

    def key(symbol: str) -> tuple[int, Decimal, str]:
        """정렬 열쇠.

        Args:
            symbol: 종목.

        Returns:
            (모름 뒤로, 수익, 이름).
        """
        value = returns[symbol]
        return (1, Decimal(0), symbol) if value is None else (0, value, symbol)

    return sorted(returns, key=key)
