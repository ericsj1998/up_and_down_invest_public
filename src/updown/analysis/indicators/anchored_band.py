"""피벗에 앵커한 거래량 가중 평단(앵커드 VWAP)과 그 띠 — 순수 함수 (T1145 · T1147 · T1162 ⑪).

"가장 최근 확정된 바닥 피벗에서 시작한 거래량 가중 평단" 의 아래 띠(가운데 - sd)를 진입가가 이미
깼는가를 손절 거리로 잰다(`room_below_band`). 값을 어디에 쓰는지(크기 기울임 문턱 · 배수)는 선언이
정한다 — 이 모듈은 봉 열에서 값만 낸다.

연구 정의(`scripts/research/t1145_anchored_vwap_census.py`)와 같은 식이다:

- 피벗 바닥: 봉 p 의 저가가 왼쪽 k 봉 · 오른쪽 k 봉 저가보다 모두 낮음(같으면 아님) ·
  확정 = p + k ≤ i.
- A1 앵커 = 마지막 닫힌 봉 i 에서 확정된 가장 최근 바닥 피벗.
- 선: 앵커 봉부터 i 까지(둘 다 넣음) (고 + 저 + 종) ÷ 3 의 거래량 가중 평균 = 가운데 ·
  같은 가중의 표준편차 sd(모집단 꼴 · ÷ Σ 거래량).
- 숏 room = (진입가 - (가운데 - sd)) ÷ (손절가 - 진입가).

🔴 **모르면 None 이다**(봉 부족 · 피벗 없음 · 거래량 합 0 · sd 0 · 손절 거리 0 이하) — 부르는 쪽이
"모름" 으로 센다. 닫힌 봉만 받는다(미래 봉을 넣지 않는 것은 부르는 쪽 책임).
"""

from __future__ import annotations

import math
from collections.abc import Sequence
from dataclasses import dataclass
from decimal import Decimal

from updown.common.domain.candle import Candle


@dataclass(frozen=True, slots=True)
class AnchoredBand:
    """앵커드 VWAP 한 줄의 값.

    Attributes:
        anchor: 앵커 봉 번호(받은 봉 열 안).
        mid: 가운데(거래량 가중 평균).
        sd: 거래량 가중 표준편차(모집단 꼴).
    """

    anchor: int
    mid: float
    sd: float


def last_pivot_low(lows: Sequence[float], k: int) -> int | None:
    """마지막 봉(i = 끝)에서 확정된 가장 최근 바닥 피벗 번호.

    Args:
        lows: 저가 열(오래된 것 → 최근 · 닫힌 봉만).
        k: 좌우 봉 수.

    Returns:
        피벗 번호. p 는 k ≤ p 이고 p + k ≤ i 이며 저가가 좌우 k 봉 모두보다 낮다. 없으면 None.
    """
    i = len(lows) - 1
    for p in range(i - k, k - 1, -1):
        low = lows[p]
        if all(low < lows[p - j] for j in range(1, k + 1)) and all(
            low < lows[p + j] for j in range(1, k + 1)
        ):
            return p
    return None


def anchored_vwap(bars: Sequence[Candle], anchor: int) -> AnchoredBand | None:
    """앵커 봉부터 마지막 봉까지의 거래량 가중 평단 · sd.

    Args:
        bars: 닫힌 봉 열(오래된 것 → 최근).
        anchor: 앵커 봉 번호.

    Returns:
        값. 거래량 합이 0 이하면 None.
    """
    seg = bars[anchor:]
    weights = [float(c.volume) for c in seg]
    total = math.fsum(weights)
    if not total > 0:
        return None
    typical = [(float(c.high) + float(c.low) + float(c.close)) / 3 for c in seg]
    mid = math.fsum(w * t for w, t in zip(weights, typical, strict=True)) / total
    var = math.fsum(w * (t - mid) ** 2 for w, t in zip(weights, typical, strict=True)) / total
    return AnchoredBand(anchor=anchor, mid=mid, sd=math.sqrt(max(var, 0.0)))


def room_below_band(
    bars: Sequence[Candle],
    *,
    entry: Decimal,
    stop: Decimal,
    pivot_k: int,
    band_sigma: Decimal,
    min_bars: int,
) -> float | None:
    """숏의 저압 아래 띠까지 남은 몫(손절 거리 단위) — 음수면 이미 아래 띠를 깼다.

    Args:
        bars: 닫힌 봉 열(오래된 것 → 최근 · 마지막 = 진입 앞 마지막 닫힌 봉).
        entry: 진입가.
        stop: 처음 손절가(숏이라 진입가 위).
        pivot_k: 피벗 좌우 봉 수(연구 k = 3).
        band_sigma: 띠 sd 배수(연구 1).
        min_bars: 이보다 봉이 적으면 None(연구 `last_closed` 의 i ≥ 60 = 61 봉).

    Returns:
        (진입가 - (가운데 - band_sigma x sd)) ÷ (손절가 - 진입가). 모르면 None.
    """
    if len(bars) < min_bars or entry <= 0 or stop <= entry:
        return None
    anchor = last_pivot_low([float(c.low) for c in bars], pivot_k)
    if anchor is None:
        return None
    band = anchored_vwap(bars, anchor)
    if band is None or not band.sd > 0:
        return None
    e = float(entry)
    lower = band.mid - float(band_sigma) * band.sd
    return (e - lower) / (float(stop) - e)
