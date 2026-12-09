"""R 배 뒤 띠 위치 청산 판정 (T1275) — 이익이 R 배를 넘었고 볼린저 %B 가 문턱 위면 전량.

보유 중 진입 뒤 **닫힌** 판정 축 봉마다 한 번 본다. 그 봉 종가로 잰 이익이 처음 손절 거리의
R 배 이상이고, 그 봉의 볼린저 %B(모집단 편차)가 문턱 이상이면(숏은 1 - %B) 나간다.

결정 층에 두는 까닭: 청산 판정은 리스크 쪽 값이다(절대 규칙 #4). 세션은 점검 결과만 받아
신호 청산 길로 나가고, 지표(%B)는 분석 층의 자체 구현(`bollinger`)을 쓴다(절대 규칙 #9).
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal

from updown.analysis.indicators.bands import bollinger
from updown.common.domain.candle import Candle


@dataclass(frozen=True, slots=True)
class BandExitCheck:
    """닫힌 봉 하나의 점검 결과.

    Attributes:
        bar_ts: 점검한 봉의 시작 시각(점검 시각 = 봉 끝).
        index: 체결 뒤 닫힌 봉 가운데 몇 번째 점검인가(0 부터).
        hit: 나가야 하면 참 · 아니면 거짓 · 판정 재료를 몰라 못 정하면 None.
        r_now: 그 봉 종가로 잰 이익 ÷ 처음 손절 거리. 처음 손절 거리가 0 이하면 None.
        pct_b: 방향에 맞춘 %B(롱 = %B · 숏 = 1 - %B). 봉이 모자라거나 편차가 0 이면 None.
        armed_index: 이익이 처음 R 배를 넘은 점검 번호(이 점검까지 · 없으면 None) — 넘은 뒤
            켜지기까지의 지연을 관측에 싣는다.
    """

    bar_ts: datetime
    index: int
    hit: bool | None
    r_now: Decimal | None
    pct_b: Decimal | None
    armed_index: int | None


def band_exit_check(
    rows: Sequence[Candle],
    *,
    filled_at: datetime,
    span: timedelta,
    entry: Decimal,
    initial_stop: Decimal,
    long: bool,
    r_mult: Decimal,
    period: int,
    mult: Decimal,
    pct_b: Decimal,
) -> BandExitCheck | None:
    """마지막 닫힌 봉에서 띠 청산 점검을 한다.

    Args:
        rows: 판정 축의 **닫힌** 봉(오래된 것부터).
        filled_at: 체결 시각(체결 봉의 끝). 이 시각 **뒤에** 끝난 봉만 점검한다.
        span: 판정 축 봉 길이.
        entry: 진입가(평단).
        initial_stop: R 의 자가 되는 처음 손절가.
        long: 롱이면 참 · 숏이면 거짓.
        r_mult: 이익 문턱(처음 손절 거리의 배수).
        period: %B 의 이동평균 · 편차 봉 수.
        mult: %B 띠의 편차 배수.
        pct_b: %B 문턱(방향에 맞춘 값).

    Returns:
        점검 결과. 마지막 봉이 체결 뒤에 끝난 봉이 아니면(아직 점검할 봉이 없음) None.

    Note:
        점검은 마지막 봉 하나다 — 같은 봉이면 같은 답이라 걸음마다 다시 불러도 된다(절대 규칙
        #5). 이익이 문턱 아래면 %B 를 몰라도 "안 나감" 이 확정이다. 이익이 문턱 이상인데 %B 를
        모르면(봉 모자람 · 편차 0) None — 세션은 나가지 않고 모름으로 센다. 연구 정의(1H 를 UTC
        4 시간으로 묶은 봉 · 모집단 편차 · 첫 점검에서 이익 ≥ R 이고 %B ≥ 문턱)와 같은 식이다.
    """
    if not rows:
        return None
    last = rows[-1]
    if last.ts + span <= filled_at:
        return None
    walk = [row for row in rows if row.ts + span > filled_at]
    dist = entry - initial_stop if long else initial_stop - entry
    sign = Decimal(1) if long else Decimal(-1)
    r_now = None if dist <= 0 else (last.close - entry) * sign / dist
    armed = None
    if dist > 0:
        armed = next(
            (k for k, row in enumerate(walk) if (row.close - entry) * sign / dist >= r_mult),
            None,
        )
    position = None
    if len(rows) >= period:
        closes = [row.close for row in rows[-period:]]
        found = bollinger(closes, period=period, multiple=mult).position[-1]
        if found is not None:
            position = found if long else Decimal(1) - found
    if r_now is None:
        hit = None
    elif r_now < r_mult:
        hit = False
    elif position is None:
        hit = None
    else:
        hit = position >= pct_b
    return BandExitCheck(
        bar_ts=last.ts,
        index=len(walk) - 1,
        hit=hit,
        r_now=r_now,
        pct_b=position,
        armed_index=armed,
    )
