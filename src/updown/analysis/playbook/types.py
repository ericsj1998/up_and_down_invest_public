"""플레이북 자료형 — **매매법을 선언·버전·성과 귀속의 단위로** 만든다 (T06b).

## 왜 이 층이 필요한가

셋업만으로는 성과를 귀속할 수 없다. 같은 `order_block` 이라도 익절·손절·보유 기한이
다르면 다른 매매법인데, 지금 기록에는 **같은 이름으로 섞인다.**

그리고 **같은 셋업이 국면에 따라 다른 매매법이 된다**:

```
order_block + RANGE      →  박스권 매매
order_block + UPTREND    →  눌림목 매매
```

⇒ `EntryStyle.of()` 가 셋업 이름만으로 전략을 정하는 것은 부정확하다.
**셋업 + 국면**이라야 매매법이 정해진다.

## 🔴 주력/보조가 매매법마다 다르다

옛 `SignalTier` 는 **전역 값**이라 모든 매매법에서 같은 층이었다. 추세선은 박스권에서
보조이고 돌파에서 주력인데 그 구분을 못 했다. 그래서 층 선언이 여기로 왔다.

## ⛔ "동적"은 실행 중에 고른다는 뜻이 아니다

플레이북은 **선언**이다. 런타임에 플래그를 고르면 같은 이름의 매매법이 실행마다 다른
것을 재게 되고, 그러면 성과 귀속이 무너진다. 구성을 바꾸는 것은 **새 버전**이다.
"""

from __future__ import annotations

import zlib
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date, timedelta
from decimal import Decimal
from enum import StrEnum
from typing import Protocol, cast

from updown.analysis.indicators.atr import atr
from updown.common.domain.candle import Candle
from updown.common.domain.evidence import Family, Grade
from updown.common.domain.instrument import Market, MarketGroup, Timeframe
from updown.common.domain.reports import TrendDirection
from updown.marketdata.ingest.timeframes import interval


class PlaybookRegime(StrEnum):
    """플레이북이 도는 국면.

    Attributes:
        RANGE: 횡보 **그리고 유효한 박스가 있다**.
        UPTREND: 상승.
        DOWNTREND: 하락.
        ANY: **어느 국면이든** — 국면을 안 쓰는 다리(MACD · 돌파 · 일봉 채널)용
            (2026-09-29 · 515차 §304-1).

    Note:
        🔴 **`RANGE` 는 추세 하나로 정해지지 않는다** (playbooks.md 확정 7).
        주 추세가 `SIDEWAYS` 라도 박스가 없으면 박스권 매매를 할 자리가 없다 —
        "방향이 없다"와 "왕복할 구간이 있다"는 다른 사실이다.

        ⚠️ 표준 국면 판정은 ADX<20 이지만 우리에겐 ADX 가 없고, 만들면 `TREND` 계열에
        이평과 중복되는 지표가 하나 더 생긴다. `trend.major` + `structure.box` 로
        답이 나오므로 **새 지표를 만들지 않는다.**
    """

    RANGE = "RANGE"
    UPTREND = "UPTREND"
    DOWNTREND = "DOWNTREND"
    ANY = "ANY"

    def matches(self, trend: TrendDirection | None, *, has_box: bool) -> bool:
        """지금 시장이 이 국면인가.

        Args:
            trend: 상위 TF 주 추세. 판정 불가면 None.
            has_box: 유효한 박스가 있는가.

        Returns:
            일치 여부. 추세를 모르면 **어느 국면도 아니다**.

        Note:
            ⛔ `None` 을 `SIDEWAYS` 로 보지 않는다. "방향을 모른다"와 "방향이 없다"는
            다르고, 섞으면 워밍업 구간이 전부 횡보로 잡혀 박스권 매매가 근거 없이
            돈다 (절대 규칙 #8).
        """
        # ⭐ ANY — 추세를 몰라도(워밍업) 돈다. 연구 원장에는 국면 층이 없어 이것이 연구와 같은
        #    동작이다. `[RANGE, UPTREND, DOWNTREND]` 는 "모든 국면" 이 아니었다 — 횡보인데 박스가
        #    없는 봉은 어느 국면도 아니어서 탐지기가 불리지도 않았다(515차 §304-1 · MACD 숏 379건
        #    중 3건 · 사용자 "1번으로").
        #    탐지기가 제 워밍업(일봉 MACD 26일 등)을 스스로 지키므로 여기서 더 막지 않는다.
        if self is PlaybookRegime.ANY:
            return True
        if trend is None:
            return False
        if self is PlaybookRegime.RANGE:
            return trend is TrendDirection.SIDEWAYS and has_box
        if self is PlaybookRegime.UPTREND:
            return trend is TrendDirection.UP
        return trend is TrendDirection.DOWN


class ConflictSide(StrEnum):
    """충돌 규칙이 어느 방향의 셋업에 적용되는가 (T40).

    Attributes:
        BOTH: 양방향 — 기본값. 지금까지의 모든 규칙이 이것이다.
        LONG: 롱 셋업에만.
        SHORT: 숏 셋업에만.

    Note:
        🔴 **비대칭 전제를 파라미터로 넣는 자리다** (T40: 거울상 코드, 비대칭 전제).
        예: 숏에만 `at_or_below: 0` 을 걸면 "숏은 횡보에서도 보류 = DOWN 선언에서만"
        이 되고, 롱은 그대로다. 코드를 가르지 않고 선언으로 가른다 — 코드를 가르면
        한쪽만 고쳐진다 (T25 의 교훈).
    """

    BOTH = "양쪽"
    LONG = "롱"
    SHORT = "숏"


class ConflictAction(StrEnum):
    """주력과 반대되는 근거가 나왔을 때 무엇을 하나.

    Attributes:
        RECORD: 기록만 한다 — **v1 기본값**.
        HOLD: 진입을 보류한다.

    Note:
        🔴 **v1 은 `RECORD` 다.** 지금 차단을 넣으면 표본이 바뀌어 *"충돌이 실제로
        승률을 낮추는가"* 를 영영 못 잰다 (T04 확정).

        차단을 켜는 것은 플레이북의 **새 버전**이고, 그 문턱도 측정 전에 고정한다.
    """

    RECORD = "기록"
    HOLD = "진입 보류"


@dataclass(frozen=True, slots=True)
class ConflictRule:
    """어느 계열이 얼마나 반대하면 어떻게 하나.

    Attributes:
        family: 감시할 계열.
        at_or_below: 이 등급 이하이면 발동한다 (음수).
        action: 발동 시 행동.

    Note:
        ⚠️ **계열을 지정한다.** "아무 근거나 반대하면"으로 두면 보조 계열의 약한
        반대까지 걸려 거의 항상 발동한다.
    """

    family: Family
    at_or_below: Grade
    action: ConflictAction = ConflictAction.RECORD
    side: ConflictSide = ConflictSide.BOTH
    """이 규칙이 **어느 방향의 셋업에** 적용되나 (T40).

    🔴 **비대칭 전제가 들어오는 자리다.** 시장은 우상향 편향이고 추세 판정도 비대칭이라
    (UP 이행 70% · DOWN 46.5%), 롱과 숏에 같은 문턱을 쓰면 숏이 과대 허용된다.
    예: 숏에만 `at_or_below: 0` 이면 "숏은 횡보에서도 보류 = DOWN 선언에서만"이 되고
    롱은 그대로다.

    ⛔ 기본값 `BOTH` — 안 적은 동결 버전은 한 글자도 안 달라진다 (§5.6.2).
    """

    by_direction: bool = False
    """등급을 **셋업 방향 기준**으로 볼 것인가 (T26 ①).

    🔴 **거짓이면 방향을 안 본다** — 그것이 2026-08-21 에 드러난 결함이다.
    `at_or_below: -2` 는 *"약세 계열이면"* 이라는 뜻이라, **상승추세 + 숏**이
    무사통과했다:

    ```
    TREND_GRADE[UP] = +2      +2 <= -2 은 거짓  →  안 걸린다
    ```

    라이브 실측에서 숏이 92.4% 였고 시장은 강한 상승추세였다. 마지막 그물이
    부등호 방향 때문에 통째로 못 봤다.

    ⭐ **참이면 숏 셋업에서 등급 부호를 뒤집는다.** 그러면 같은 `-2` 가
    *"추세가 이 방향과 2등급 이상 반대면"* 이 되어 롱·숏에 대칭으로 작동한다.

    ⛔ 기본값이 거짓인 이유: 동결 버전(§5.6.2)의 판정을 바꾸면 안 된다. 켜는 것은
    **플레이북의 새 버전**이다.
    """


class BreadthDays(Protocol):
    """그날의 시장 전체 값 줄을 찾는 **일수 셋** — `WashedRule` · `BrakeRelease` 가 맞춘다 (T985).

    러너 · 재현 장치의 시장 값 읽개는 선언이 무엇인지 몰라도 이 셋만 있으면 줄을 찾는다.
    """

    @property
    def breadth_ma(self) -> int:
        """종목 폭을 재는 이평 일수."""
        ...

    @property
    def lag_days(self) -> int:
        """뒤처진 묶음의 최근 수익 일수."""
        ...

    @property
    def lag_rank_days(self) -> int:
        """뒤처진 묶음을 고르는 수익 일수."""
        ...


@dataclass(frozen=True, slots=True)
class BrakeRelease:
    """낙폭 브레이크를 **그 진입에만** 풀어 주는 조건 — 동시 돌파 폭과 시장 폭으로 (T985).

    선언하지 않으면(None) 브레이크는 지금까지와 같다. 선언하면 아래 둘이 다 참인 진입만
    브레이크 배수를 안 맞는다.

    조건(둘 다 · 진입 시각까지 닫힌 값):
      ① 동시 돌파 폭(펀드 문이 다리 종목에서 세는 `band_breaks` 합 · 자기 포함) ≥ `breadth_min`
      ② 시장 폭(전체 종목 중 종가가 `breadth_ma` 일 이평 위인 비율 · 마지막 닫힌 UTC 날까지)
         < `alt_breadth_below`                                  (`Session.brake_release_breadth`)

    Attributes:
        breadth_min: 동시 돌파 폭 문턱.
        alt_breadth_below: 시장 폭 문턱(0 ~ 1) — 이 값 **미만**일 때만 푼다.
        breadth_ma: 시장 폭 이평 일수(기본 50).
        lag_days: 그날의 시장 값 줄을 찾는 열쇠(뒤처짐 값은 이 장치가 쓰지 않는다 · 기본 3).
        lag_rank_days: 위와 같다(기본 30).

    Raises:
        ValueError: 값이 말이 안 되는 경우.

    Note:
        🔴 풀기는 **위험을 늘리는 쪽**이다 — 시장 폭을 모르면(None) 풀지 않는다(규칙 #8-1).
        동시 돌파 폭은 조건부 상한(`breadth_cap`)과 같은 수를 쓴다 — 그 선언이 없는 다리는 폭이
        늘 0 이라 선언 파서가 거절한다(조용히 안 풀리는 선언을 만들지 않는다).
    """

    breadth_min: int
    alt_breadth_below: Decimal
    breadth_ma: int = 50
    lag_days: int = 3
    lag_rank_days: int = 30

    def __post_init__(self) -> None:
        """값이 말이 되는지 — 선언 경로와 복원 경로가 같은 검사를 지난다."""
        if self.breadth_min < 1:
            raise ValueError(f"브레이크 풀기의 동시 돌파 폭 문턱은 1 이상: {self.breadth_min}")
        if not (Decimal(0) < self.alt_breadth_below <= Decimal(1)):
            raise ValueError(
                f"브레이크 풀기의 시장 폭 문턱은 0 초과 1 이하: {self.alt_breadth_below}"
            )
        if min(self.breadth_ma, self.lag_days, self.lag_rank_days) < 1:
            raise ValueError("브레이크 풀기의 일수는 1 이상")

    def releases(self, breadth: int, market_breadth: Decimal | None) -> bool:
        """이 값들이면 그 진입의 브레이크를 푸는가 — 시장 폭을 모르면 안 푼다."""
        if market_breadth is None:
            return False
        return breadth >= self.breadth_min and market_breadth < self.alt_breadth_below


@dataclass(frozen=True, slots=True)
class DrawdownBrake:
    """낙폭 브레이크 선언 — 고점 대비 `at` 이상 빠져 있으면 신규 진입을 `scale` 배로 (T286).

    Attributes:
        at: 문턱(0~1 · `0.12` = 12%). 144차가 1% 단위로 쓸어 고른 10~13% 고원의 가운데.
        scale: 걸렸을 때 곱할 배수(`0.5`). 건너뛰는 것이 아니라 **크기만** 줄인다.
        release: 그 진입에만 브레이크를 푸는 조건(T985) — None = 없음(지금까지와 같다).

    Raises:
        ValueError: 문턱이 (0, 1) 밖이거나 배수가 (0, 1] 밖인 경우.

    Note:
        강도 0(신규 정지)은 **흡수 상태**가 된다 — 진입이 없으면 실현 잔고가 안 움직이고 고점을
        회복할 길이 사라져 영영 못 빠져나온다(143차 실측). 그래서 0 을 허용하지 않는다.
        1 초과도 막는다 — 낙폭에서 크기를 **키우는** 것은 이 장치의 뜻이 아니고, 146차에서
        그 방향은 이미 ⛔ 다.

        🔴 **검사가 자료형에 붙어 있다.** 선언 파서에만 두면 **저장본을 되살리는 경로가 그것을
        통째로 우회한다** — `{"scale": "0"}` 으로 복원된 펀드는 영영 매매를 안 하고 로그에
        `gate:brake` 만 남기며, `at: "12"`(% 를 분수로 잘못 적음)는 조용히 브레이크를 끈다.
    """

    at: Decimal
    scale: Decimal
    release: BrakeRelease | None = None

    def __post_init__(self) -> None:
        """값이 낙폭 브레이크로서 말이 되는지 — 선언 경로와 복원 경로가 같은 검사를 지난다."""
        if not (Decimal(0) < self.at < Decimal(1)):
            raise ValueError(f"낙폭 문턱은 0~1 사이다 — {self.at} 는 낙폭이 아니다 (12% = 0.12)")
        if not (Decimal(0) < self.scale <= Decimal(1)):
            raise ValueError(
                f"낙폭 브레이크 배수는 0 초과 1 이하다 — {self.scale} 는 "
                f"정지(흡수 상태)이거나 키우는 것이다"
            )


@dataclass(frozen=True, slots=True)
class RefReturnBand:
    """기준 종목(BTC) 수익률 띠 — 그 안일 때만 새로 들어간다 (T290 · 국면 문).

    Attributes:
        bars: 기준 종목 4H 마감 봉 몇 개 전과 비교하나(360 = 60일).
        low: 수익률 하한(비율 · -0.15 = -15%). **초과**여야 한다.
        high: 수익률 상한(비율 · 0.15). **미만**이어야 한다.

    Raises:
        ValueError: 봉 수가 1 미만이거나 하한이 상한 이상인 경우.

    Note:
        닫힌 삼각수렴 하방 이탈 숏은 **횡보 국면에서만** 양수였다 — 하락 -0.45% · 상승 +0.06%
        (T279 207·208·211차 · 세션 재현). 국면 정의는 183차 그대로다: BTC 직전 60일 수익률이
        +15% 이상이면 상승 · -15% 이하면 하락 · 그 사이가 횡보.

        🔴 **탐지기가 아니라 세션 진입에서 건다** — 탐지기는 자기 종목 봉만 본다. 값은 러너가
        주입한다(`Session.ref_return` · `entry_ref_ma_gate` 와 같은 통로). 🔴 다만 **모르면(None)
        진입을 보류한다** — 이 매매법은 국면 밖에서 음수라 잠들 폴백이 없다(절대 규칙 #8-1).
    """

    bars: int
    low: Decimal
    high: Decimal

    def __post_init__(self) -> None:
        """값이 띠로서 말이 되는지."""
        if self.bars < 1:
            raise ValueError(f"비교 봉 수는 1 이상이다: {self.bars}")
        if self.low >= self.high:
            raise ValueError(f"하한 {self.low} 이 상한 {self.high} 이상이다 — 빈 띠다")

    def holds(self, value: Decimal) -> bool:
        """수익률이 띠 **안**(양 끝 제외)인가.

        Args:
            value: 기준 종목의 `bars` 봉 수익률(비율).

        Returns:
            안이면 참.
        """
        return self.low < value < self.high


@dataclass(frozen=True, slots=True)
class RefSurgeCap:
    """기준 종목(BTC) 급등 상한 — 직전 `days` 일 수익률이 `high` 를 넘으면 새로 안 든다 (T304 #8).

    Attributes:
        days: UTC 일봉 종가 몇 개 전과 비교하나(7).
        high: 수익률 상한(비율 · 0.082 = +8.2%). **이하**여야 든다.

    Raises:
        ValueError: 일수가 1 미만이거나 상한이 0 이하인 경우.

    Note:
        329 · 332차: 삼각수렴 하방 이탈 숏은 BTC 가 1~2주 급등한 때 두 창 모두 건당 음수였다
        (앞 창 -0.70% · 뒤 창 -0.74% · 80% CI 둘 다 0 아래) — 알트가 같이 끌려 올라가 손절이 몰린다.
        문턱 +8.204% = 삼각 진입들의 앞 창(~2024-06) BTC 7일 수익률 90분위.
        `RefReturnBand` 처럼 탐지기가 아니라 세션 진입에서 건다 · 모르면 보류한다(규칙 #8-1).
    """

    days: int
    high: Decimal

    def __post_init__(self) -> None:
        """값이 상한으로서 말이 되는지."""
        if self.days < 1:
            raise ValueError(f"비교 일수는 1 이상이다: {self.days}")
        if self.high <= 0:
            raise ValueError(f"급등 상한은 0 보다 커야 한다: {self.high}")

    def holds(self, value: Decimal) -> bool:
        """수익률이 상한 **이하**인가(= 들어가도 되나).

        Args:
            value: 기준 종목의 `days` 일 수익률(비율).

        Returns:
            상한 이하면 참.
        """
        return value <= self.high


@dataclass(frozen=True, slots=True)
class RefSmaDown:
    """기준 종목(BTC) 4H SMA 가 **내려가는 중**일 때만 새로 든다 (T304 #2 · 혼합 2.0.0 MACD 다리).

    Attributes:
        bars: SMA 길이(50).
        lag: 몇 봉 전 SMA 와 비교하나(5). 지금 SMA < `lag` 봉 전 SMA 면 내려가는 중이다.

    Raises:
        ValueError: 길이나 비교 봉 수가 1 미만인 경우.

    Note:
        311차 최선 판의 문(연구 `t296_wave104.btc_regimes` 의 R2) — 신호 시각까지 **마감된** BTC 4H
        종가로 SMA50 을 내고 5봉 전과 비교한다. 값은 러너가 주입한다(`Session.ref_sma_down`) ·
        모르면 보류한다(규칙 #8-1).
    """

    bars: int
    lag: int

    def __post_init__(self) -> None:
        """값이 문으로서 말이 되는지."""
        if self.bars < 1 or self.lag < 1:
            raise ValueError(f"SMA 길이·비교 봉 수는 1 이상이다: {self.bars} · {self.lag}")


REF_REGIME_STATES = ("s1", "s4")

REF_REGIME_MULT_NAMES: dict[str, frozenset[str]] = {
    "s1": frozenset({"안착", "되밀림", "없음"}),
    "s4": frozenset({"hold_up", "fail_up", "hold_dn", "fail_dn"}),
}
"""상태마다 러너가 주입하는 국면 이름 — `reference.pivot_states` 가 내는 값 그대로.

선언 `entry_ref_regime_tilt.mults` 의 이름은 이 안에서만 받는다(T1261) — 이름을 잘못 적으면
`mult_of` 가 그 국면에서 영영 1 배를 돌려주고 아무도 모른다.
"""
"""`RefRegimeTilt.state` — s1 = 60 일 안 마지막 전고점 **돌파** 사건(안착 · 되밀림 · 없음) ·
s4 = 마지막 사건 넷 중 하나(hold_up · fail_up · hold_dn · fail_dn · 모름)."""


@dataclass(frozen=True, slots=True)
class RefDistBand:
    """기준 SMA 거리 띠 한 칸 — [low, high) 안이면 `mult` 배.

    Attributes:
        mult: 배수(0 이면 그 진입 건너뜀).
        low: 아래 끝(포함) · None 이면 없음.
        high: 위 끝(제외) · None 이면 없음.
    """

    mult: Decimal
    low: Decimal | None = None
    high: Decimal | None = None

    def holds(self, value: Decimal) -> bool:
        """값이 띠 안인가."""
        if self.low is not None and value < self.low:
            return False
        return not (self.high is not None and value >= self.high)


@dataclass(frozen=True, slots=True)
class RefVolOff:
    """기준 종목(BTC) 일봉 변동성이 문턱 이상인 날은 신규 진입을 하지 않는다 (T612 SV1 · 숏 보호).

    값 = 닫힌 BTC 일봉 종가의 로그수익 최근 `days` 개 **표본** 표준편차(ddof 1) x 100 —
    연구 `t612_short_vol_dmul.py` 의 `sd20` 와 같은 식이다. 값은 러너가 4H 마감마다 주입한다
    (`Session.ref_vol_sd_pct`) · 모르면 막지 않는다(연구 NaN = 0 → 낮음).
    보유 포지션은 건드리지 않는다 — 문이지 청산이 아니다.

    Attributes:
        days: 로그수익 개수(연구 20).
        min_pct: 이 값 이상이면 그날 신규 진입 0(%).

    Raises:
        ValueError: 일수 · 문턱이 말이 안 되는 경우.
    """

    days: int
    min_pct: Decimal

    def __post_init__(self) -> None:
        """값이 말이 되는지."""
        if not 2 <= self.days <= 400:
            raise ValueError(f"일수는 2 ~ 400: {self.days}")
        if self.min_pct <= 0:
            raise ValueError(f"문턱은 0 초과: {self.min_pct}")

    def blocks(self, value: Decimal) -> bool:
        """이 값이면 신규 진입을 막는가."""
        return value >= self.min_pct


@dataclass(frozen=True, slots=True)
class RefVolRank:
    """기준 종목(BTC) 일봉 변동성의 **순위**가 문턱 이상인 날은 신규 진입을 하지 않는다.

    값 = 닫힌 BTC 일봉 로그수익 `days` 개의 모집단 표준편차를, 그 날을 포함한 최근 `window` 일의
    같은 값 안에서 "더 낮은 값의 수 ÷ (개수 - 1) x 100" 으로 잰 순위(0 ~ 100).
    값은 러너가 4H 마감마다 주입한다(`Session.ref_vol_rank`). 🔴 **모르면(None) 보류한다**
    (규칙 #8-1). 보유 포지션은 건드리지 않는다 — 문이지 청산이 아니다.

    Attributes:
        days: 변동성 하나에 쓰는 일 로그수익 개수(30).
        window: 순위를 재는 창(일 · 자기 포함 · 365).
        min_rank: 이 순위 이상이면 그날 신규 진입 0(0 ~ 100).

    Raises:
        ValueError: 일수 · 창 · 문턱이 말이 안 되는 경우.
    """

    days: int
    window: int
    min_rank: Decimal

    def __post_init__(self) -> None:
        """값이 말이 되는지."""
        if not 2 <= self.days <= 400:
            raise ValueError(f"일수는 2 ~ 400: {self.days}")
        if not 2 <= self.window <= 800:
            raise ValueError(f"창은 2 ~ 800: {self.window}")
        if not 0 < self.min_rank <= 100:
            raise ValueError(f"문턱은 0 초과 100 이하: {self.min_rank}")

    def blocks(self, value: Decimal) -> bool:
        """이 순위면 신규 진입을 막는가."""
        return value >= self.min_rank


@dataclass(frozen=True, slots=True)
class RelLag:
    """그 종목이 기준 종목(BTC)보다 **뒤처져 있을 때만** 새로 든다.

    값 = 종목의 닫힌 일봉 `days` 일 수익 - 기준 종목의 `days` 일 수익. 이 값이 `max_gap` 이하여야
    든다. 종목 쪽은 세션이 들고 있는 일봉으로 재고, 기준 쪽은 러너가 주입한다
    (`Session.ref_lag_ret`). 🔴 **어느 쪽이든 모르면(None) 보류한다**(규칙 #8-1).

    Attributes:
        days: 수익을 재는 일수(20).
        max_gap: 수익 차의 상한(-0.018 = 기준보다 1.8%p 넘게 뒤처짐).

    Raises:
        ValueError: 일수가 말이 안 되는 경우.
    """

    days: int
    max_gap: Decimal

    def __post_init__(self) -> None:
        """값이 말이 되는지."""
        if not 1 <= self.days <= 400:
            raise ValueError(f"일수는 1 ~ 400: {self.days}")

    def holds(self, own: Decimal, ref: Decimal) -> bool:
        """이 수익 차면 들어도 되는가."""
        return own - ref <= self.max_gap


@dataclass(frozen=True, slots=True)
class TrailAfterR:
    """처음 손절 거리의 R 배만큼 유리하게 간 **뒤부터** 손절을 최근 봉의 끝으로 따라 옮긴다.

    걷기 봉(진입 뒤에 마감한 판정 TF 봉) 가운데 저가(숏) · 고가(롱)가
    "진입가 -/+ r x 처음 손절 거리" 에 닿은 봉이 켜는 봉이다. 켜진 봉부터 판정 TF 봉이 마감할
    때마다 손절 = min(지금 손절, 최근 `bars` 개 걷기 봉(지금 봉 포함)의 최고가) — 숏 기준 ·
    롱은 거울상. 값은 결정 층 `trail_after_r_stop` 이 정한다(규칙 #4) · 유리한 쪽으로만(규칙 #3).

    Attributes:
        r: 켜지는 R 배수(1 = 처음 손절 거리만큼 유리하게).
        bars: 따라가는 창(판정 TF 봉 수 · 5).

    Raises:
        ValueError: 배수 · 창이 말이 안 되는 경우.
    """

    r: Decimal
    bars: int

    def __post_init__(self) -> None:
        """값이 말이 되는지."""
        if self.r <= 0:
            raise ValueError(f"R 배수는 0 초과: {self.r}")
        if not 1 <= self.bars <= 200:
            raise ValueError(f"창은 1 ~ 200: {self.bars}")


@dataclass(frozen=True, slots=True)
class EventWindow:
    """예정된 큰 지표 발표의 앞뒤 창 안에서는 새로 들지 않는다.

    창 = `[발표 - hours, 발표 + hours)`. 판정 시각이 `kinds` 가운데 어느 발표의 창 안이면 그 봉엔
    새로 안 든다. 일정은 러너가 넣는다(`Session.release_schedule` · 미리 공개되는 일정).
    🔴 **일정을 모르면(None · 일정의 끝을 넘음) 보류한다**(규칙 #8-1). 보유 포지션은 그대로.

    Attributes:
        hours: 창의 반폭(시간).
        kinds: 볼 발표 종류(일정 설정의 이름).

    Raises:
        ValueError: 반폭이 0 이하이거나 종류가 비어 있는 경우.
    """

    hours: Decimal
    kinds: tuple[str, ...]

    def __post_init__(self) -> None:
        """값이 말이 되는지."""
        if not 0 < self.hours <= 72:
            raise ValueError(f"반폭은 0 초과 72 이하(시간): {self.hours}")
        if not self.kinds:
            raise ValueError("발표 종류가 비어 있다")


@dataclass(frozen=True, slots=True)
class WashedRule:
    """시장이 이미 씻겨 내려간 날에는 새로 들지 않는다 — 조건 넷 가운데 기준 종목 약세는 반드시.

    조건(전부 진입 시각까지 닫힌 값):
      ① 기준 종목(BTC) `ref_days` 일 수익 < 0                         (`Session.ref_washed_ret`)
      ② 전체 종목 중 `breadth_ma` 일 이평 위 비율 < `breadth_below`   (`Session.market_breadth`)
      ③ 뒤처진 묶음(`lag_rank_days` 일 수익 아래 1/3)의 최근 `lag_days` 일 수익 < 0
                                                                      (`Session.market_lag_ret`)
      ④ 그 종목 직전 펀딩 < 0                                          (`Session.recent_funding`)
    ① 이 참이고 ② ~ ④ 가운데 `need` 개 이상이 참이면 그 봉엔 새로 안 든다. 값은 러너가 주입한다.
    🔴 **①·②·③ 가운데 하나라도 모르면(None) 보류한다**(규칙 #8-1). 펀딩을 모르면 ④ 는 거짓으로
    센다(요율이 없는 종목 = 음수 아님). 보유 포지션은 건드리지 않는다.

    Attributes:
        ref_days: 기준 종목 수익 일수(7).
        breadth_ma: 종목 폭을 재는 이평 일수(20).
        breadth_below: 종목 폭 문턱(0.4).
        lag_days: 뒤처진 묶음의 최근 수익 일수(3).
        lag_rank_days: 뒤처진 묶음을 고르는 수익 일수(30).
        need: ② ~ ④ 가운데 참이어야 하는 개수(2).

    Raises:
        ValueError: 값이 말이 안 되는 경우.
    """

    ref_days: int
    breadth_ma: int
    breadth_below: Decimal
    lag_days: int
    lag_rank_days: int
    need: int

    def __post_init__(self) -> None:
        """값이 말이 되는지."""
        if min(self.ref_days, self.breadth_ma, self.lag_days, self.lag_rank_days) < 1:
            raise ValueError("일수는 1 이상")
        if not 0 < self.breadth_below < 1:
            raise ValueError(f"종목 폭 문턱은 0 ~ 1: {self.breadth_below}")
        if not 1 <= self.need <= 3:
            raise ValueError(f"필요 개수는 1 ~ 3: {self.need}")

    def blocks(
        self,
        ref_ret: Decimal,
        breadth: Decimal,
        lag_ret: Decimal,
        funding: Decimal | None,
    ) -> bool:
        """이 값들이면 신규 진입을 막는가."""
        if ref_ret >= 0:
            return False
        hits = (
            int(breadth < self.breadth_below)
            + int(lag_ret < 0)
            + int(funding is not None and funding < 0)
        )
        return hits >= self.need


@dataclass(frozen=True, slots=True)
class RankedBreadthGate:
    """거래대금 위 N 종목 가운데 1H 이평 위 비율이 문턱 아래인 날 신규 진입을 쉰다 (T1045).

    값(날 V · UTC) = `source` 거래소 코인 무기한(결제 USDT · `exclude` 접두 제외) 가운데
    V-`rank_days` ~ V-1 거래대금(1H 종가 x 거래량의 UTC 날 합) 위 `top` · 상장(첫 봉) 뒤
    `min_age_days` 일 넘음 — 각 종목의 V 00:00 앞에 닫힌 마지막 1H 종가가 1H `ma_bars` 봉 단순
    이평 위인 비율. 식은 `analysis.indicators.breadth` 의 순위 폭 함수들이다(실계좌 작업과 재현이
    같은 함수를 쓴다).

    판정 봉(진입 TF 마지막 마감 봉)의 **시작**이 든 UTC 날 V 의 값이 `below` 미만이면 그 봉엔
    새로 안 든다. 값은 러너가 주입한다(`Session.ranked_breadth` · 표 `market_breadth_days` 의
    `table_market` 줄).

    Attributes:
        source: 값을 내는 거래소(표의 열쇠 · 작업이 원천을 고른다).
        top: 거래대금 순위 위 몇 종목.
        min_age_days: 상장 뒤 이 일수를 **넘은** 종목만.
        rank_days: 거래대금을 더하는 일수.
        ma_bars: 1H 단순 이평 봉 수.
        below: 문턱(0 ~ 1) — 값이 이것 **미만**이면 쉰다.
        exclude: 종목 이름 접두 제외 목록(결제 통화 · 지수형 계약 등).

    Raises:
        ValueError: 값이 말이 안 되는 경우.

    Note:
        🔴 **모르면(줄 없음 · 일부 종목을 못 받아 줄을 안 씀) 보류한다**(규칙 #8-1). 보유 ·
        청산 · 다른 다리에는 닿지 않는다. 시장 값 표의 열쇠는 `BreadthDays` 꼴(`breadth_ma` ·
        `lag_days` · `lag_rank_days`)로도 읽혀 러너 · 재현의 읽개를 그대로 쓴다 — 정의 전체는
        `table_market` 문자열에 들어 있어 다른 시장 값 줄과 섞이지 않는다.
    """

    source: str
    top: int
    min_age_days: int
    rank_days: int
    ma_bars: int
    below: Decimal
    exclude: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        """값이 말이 되는지 — 선언 경로와 시험이 같은 검사를 지난다."""
        if not self.source:
            raise ValueError("순위 폭 원천 거래소가 비어 있다")
        if min(self.top, self.rank_days, self.ma_bars) < 1:
            raise ValueError("순위 폭의 종목 수 · 일수 · 봉 수는 1 이상")
        if self.min_age_days < 0:
            raise ValueError(f"상장 일수 하한은 0 이상: {self.min_age_days}")
        if not Decimal(0) < self.below < Decimal(1):
            raise ValueError(f"순위 폭 문턱은 0 ~ 1: {self.below}")

    @property
    def breadth_ma(self) -> int:
        """표 열쇠 — 이평 봉 수(`BreadthDays` 꼴)."""
        return self.ma_bars

    @property
    def lag_days(self) -> int:
        """표 열쇠 — 이 정의에는 뒤처짐 값이 없다(0)."""
        return 0

    @property
    def lag_rank_days(self) -> int:
        """표 열쇠 — 거래대금 일수(`BreadthDays` 꼴)."""
        return self.rank_days

    @property
    def table_market(self) -> str:
        """시장 값 표의 `market` 칸 — 정의 전체를 담아 선언이 다르면 줄도 따로다."""
        tag = zlib.crc32(",".join(sorted(self.exclude)).encode("utf-8")) & 0xFFFFFFFF
        return (
            f"{self.source}:rank:top{self.top}:age{self.min_age_days}:"
            f"d{self.rank_days}:h{self.ma_bars}:x{tag:08x}"
        )

    def blocks(self, value: Decimal) -> bool:
        """이 값이면 신규 진입을 쉬는가(값을 아는 때만 부른다)."""
        return value < self.below


@dataclass(frozen=True, slots=True)
class RefDistTilt:
    """기준 종목(BTC) 일봉 종가의 SMA(`days`) 거리 % 가 정하는 크기 배수 (T783 · P0 · T772).

    연구 `_t401f("BTC 200일 거리")` = 닫힌 BTC 일봉 종가 ÷ 직전 `days` 일 종가 평균 - 1 (x 100) ·
    판 토큰 `ftilt=macd:btc200:lo:hi:m0:m1:m2`. 띠는 겹치지 않게 적는다(한 칸만 걸린다).
    값은 러너가 4H 마감마다 주입한다(`Session.ref_dist_pct`) · 모르면 1 배(연구 NaN = 1).

    Attributes:
        days: SMA 일수(연구 200).
        bands: 띠들.

    Raises:
        ValueError: 일수 · 띠가 말이 안 되는 경우.
    """

    days: int
    bands: tuple[RefDistBand, ...]

    def __post_init__(self) -> None:
        """값이 말이 되는지."""
        if not 2 <= self.days <= 400:
            raise ValueError(f"일수는 2 ~ 400: {self.days}")
        if not self.bands:
            raise ValueError("띠가 하나는 있어야 한다")
        for band in self.bands:
            if band.mult < 0:
                raise ValueError(f"배수는 0 이상: {band.mult}")
            if band.low is None and band.high is None:
                raise ValueError("띠 끝이 하나는 있어야 한다")

    def mult_of(self, value: Decimal) -> Decimal:
        """값 → 배수(걸린 띠 배수의 곱 · 없으면 1)."""
        out = Decimal(1)
        for band in self.bands:
            if band.holds(value):
                out *= band.mult
        return out


@dataclass(frozen=True, slots=True)
class RefRegimeTilt:
    """기준 종목(BTC) 일봉 전고점 국면이 정하는 다리 크기 배수 (T436 · T557 · 혼합 4.3).

    연구(`t380_structure_census.events` · `t436_regime_wf.states_n`)와 같은 식:
    UTC 일봉에서 양옆 `pivot` 일 피벗 고점 · 저점을 잡고, 종가가 그 값을 넘으면 `confirm_days` 일
    안에 되마감하는지로 사건을 넷으로 나눈다(hold_up · fail_up · hold_dn · fail_dn ·
    사건 날 = 결과가 난 다음 날).
    - s1(급락 되돌림): 최근 `lookback_days` 일 안 마지막 "_up" 사건이 fail_up 이면 "되밀림" ·
      hold_up 이면 "안착" · 없으면 "없음".
    - s4(MACD 숏): 마지막 사건 이름 그대로.
    `mults` 에 적힌 상태면 그 배수 · 없는 상태(또는 모름)면 1 배 — 연구 "안 씀 = 1" 과 같다.

    Attributes:
        state: `s1` 또는 `s4`.
        mults: 상태 이름 → 배수(예: `{"안착": 1.5, "되밀림": 0.5}` ·
            `{"fail_up": 1.5, "hold_dn": 0.5}`).
        pivot: 피벗 양옆 일수(연구 3).
        confirm_days: 되마감 일수 N(걸어가며 고른 값 · 지금 5).
        lookback_days: s1 이 보는 창(연구 60).

    Raises:
        ValueError: 상태 이름 · 일수 · 배수가 말이 안 되는 경우.

    Note:
        반년(1 · 7 월)마다 `scripts/research/t436_regime_wf.py` 로 다시 고른다 — 바뀌면 선언 값만
        갱신한다. 값은 러너가 주입한다(`Session.ref_pivot_s1` · `ref_pivot_s4`) · 모르면 1 배
        (크기를 키우지도 줄이지도 않음).
    """

    state: str
    mults: Mapping[str, Decimal]
    pivot: int = 3
    confirm_days: int = 5
    lookback_days: int = 60

    def __post_init__(self) -> None:
        """값이 국면 배수로서 말이 되는지."""
        if self.state not in REF_REGIME_STATES:
            raise ValueError(f"상태는 {REF_REGIME_STATES} 중 하나: {self.state}")
        if self.pivot < 1 or self.confirm_days < 1 or self.lookback_days < 1:
            raise ValueError(
                "피벗 · 되마감 · 창 일수는 1 이상: "
                f"{self.pivot} · {self.confirm_days} · {self.lookback_days}"
            )
        if not self.mults or any(m < 0 for m in self.mults.values()):
            raise ValueError(f"배수는 하나 이상 · 0 이상이다: {dict(self.mults)}")

    def mult_of(self, state: str | None) -> Decimal:
        """주입된 상태 → 배수. 모름(None)이거나 표에 없으면 1."""
        if state is None:
            return Decimal(1)
        return self.mults.get(state, Decimal(1))


@dataclass(frozen=True, slots=True)
class EarlyEntry:
    """돌파 롱 조기 진입 선언 (T345 · 711 ~ 714 P125B · §495-2).

    Attributes:
        minute: 진입 TF 봉 시작부터 몇 분 지난 시점에 부분 봉으로 판정하나(30).

    Raises:
        ValueError: 분이 1 ~ 59 밖인 경우.

    Note:
        부분 봉의 관통 하한(1.25 ATR)과 손절 여유(min(부분 저가, 종가 - 0.2 ATR))는 **룰**
        (`private_strategy.yml` `early_pen_min_atr` · `early_stop_pad_atr`)이 든다 — 탐지기가 부분 봉
        (마감 전)을 받으면 그 값으로 판정하고, 관통 하한이 0 이면 부분 봉에서 셋업을 안 낸다.
        연구 원장 711 ~ 714: 진짜 돌파봉 안 30분 종가가 1H 종가보다 0.4 ~ 0.6% 싸다
        (짝 건당 +0.36 → +1.02) · 관통 1.25 ATR 부터 가짜(1H 미충족 · 승률 0 ~ 8%)의 손실이
        진짜의 이득보다 작다. 마감 때 룰을 못 채운 조기 진입은 **마감 종가에 나간다**
        (B 변형 · 익절 변형은 승격을 뺏어 더 낮았다).
    """

    minute: int

    def __post_init__(self) -> None:
        """값이 선언으로서 말이 되는지."""
        if not 1 <= self.minute <= 59:
            raise ValueError(f"조기 진입 시점은 1 ~ 59 분이다: {self.minute}")


@dataclass(frozen=True, slots=True)
class RefVolPct:
    """기준 종목(BTC) 4H 실현변동성 백분위가 `low` **이상**일 때만 새로 든다 (T329 급락 되돌림).

    Attributes:
        bars: 실현변동성 = 마감된 4H 로그수익 이 개(120)의 모집단 표준편차.
        rank: 그 변동성을 직전 이 개(500)의 값 안에서 백분위로(평균 순위 ÷ rank ·
            자기 포함).
        low: 백분위 하한(0.816). **이상**이어야 든다.

    Raises:
        ValueError: 봉 수가 2 미만이거나 하한이 0 ~ 1 밖인 경우.

    Note:
        573 · 574 · 577차: "24봉 수익 하위 20% x BTC 변동성 백분위 상위 20%" 의 둘째 조건.
        문턱 0.816 = 탐색 창(2022-03 ~ 2023-12 · 18종 봉)의 80분위 — 성과를 보고 만지지 않는다.
        연구(`t296_wave362.extras`)의 `실현변동성120.rolling(500).rank(pct=True)` 와 같은 식이다.
        값은 러너가 주입한다(`Session.ref_vol_pct`) · 모르면 보류한다(규칙 #8-1).
    """

    bars: int
    rank: int
    low: Decimal

    def __post_init__(self) -> None:
        """값이 문으로서 말이 되는지."""
        if self.bars < 2 or self.rank < 2:
            raise ValueError(f"봉 수는 2 이상이다: {self.bars} · {self.rank}")
        if not Decimal(0) <= self.low <= Decimal(1):
            raise ValueError(f"백분위 하한은 0 ~ 1 이다: {self.low}")

    def holds(self, value: Decimal) -> bool:
        """백분위가 하한 **이상**인가(= 들어가도 되나).

        Args:
            value: 기준 종목 변동성 백분위(0 ~ 1).

        Returns:
            하한 이상이면 참.
        """
        return value >= self.low


@dataclass(frozen=True, slots=True)
class VolTarget:
    """변동성 목표 크기 — 진입 노출 x clip(`scale` ÷ BTC `days` 일 변동성, `low`, `high`).

    T304 · 320 · 321차.

    Attributes:
        scale: 목표 변동성 ÷ 정규화 상수(연구 V-inv: 0.48432 ÷ 1.13274 = 0.427565) —
            배수 1 이 되는 변동성.
        days: 변동성을 재는 UTC 일봉 로그 수익률 개수(30). 연율 = 표본 표준편차(모집단) x √365.
        low: 배수 하한(0.5).
        high: 배수 상한(1.5).

    Raises:
        ValueError: 값이 범위 밖인 경우.

    Note:
        변동성이 **낮을 때 크게** 든다(321차: 높을 때 크게는 ⛔). 연구의 `norm`
        (전체 진입의 배수 평균)은
        사후 값이라 상수로 박았다 — 운영은 그 상수를 다시 계산하지 않는다(앞보기 없음).
        값은 러너가 주입한다(`Session.ref_vol`) · 모르면 진입을 보류한다(규칙 #8-1).
    """

    scale: Decimal
    days: int
    low: Decimal
    high: Decimal

    def __post_init__(self) -> None:
        """값이 배수로서 말이 되는지."""
        if self.scale <= 0 or self.days < 2:
            raise ValueError(f"목표·일수가 범위 밖이다: {self.scale} · {self.days}")
        if not Decimal(0) < self.low <= self.high:
            raise ValueError(f"배수 범위가 비었다: {self.low} ~ {self.high}")

    def mult(self, sigma: Decimal) -> Decimal:
        """이 변동성에서의 크기 배수.

        Args:
            sigma: BTC 연율 변동성(0.48 = 48%). 0 이하는 받지 않는다.

        Returns:
            `clip(scale ÷ sigma, low, high)`.

        Raises:
            ValueError: 변동성이 0 이하인 경우.
        """
        if sigma <= 0:
            raise ValueError(f"변동성은 0 보다 커야 한다: {sigma}")
        return min(self.high, max(self.low, self.scale / sigma))


@dataclass(frozen=True, slots=True)
class AddOn:
    """불타기 선언 — 확인된 강한 돌파에 한 번 더 싣는다 (T308 · 366 ~ 370차).

    진입 뒤 판정 축(`timeframe`) 종가가 한 번도 진입가 아래로 안 닫힌 채
    진입가 x (1 + `confirm_pct`) 이상에서 닫히면 그 종가에 처음 명목의 `frac` 배를 더 산다 —
    한 매매에 한 번. 숏은 거울이다(진입가 위 마감 없이 x (1 - `confirm_pct`) 이하 · 374 · 376차).

    Attributes:
        confirm_pct: 확인 문턱(0.105 = +10.5%).
        frac: 추가 크기 — 처음 명목 대비(0.5).

    Raises:
        ValueError: 값이 범위 밖인 경우.

    Note:
        세션은 **판정만** 기록한다(`TradeRecord.add_at` · `add_price`). 크기 · 명목 상한 · 증거금은
        펀드 층 · 러너의 일이다(T308 §3). 삼각 숏 추가는 374차에 ⛔ — 숏은 MACD 다리에만 켠다.
    """

    confirm_pct: Decimal
    frac: Decimal

    def __post_init__(self) -> None:
        """값이 불타기로서 말이 되는지."""
        if self.confirm_pct <= 0:
            raise ValueError(f"확인 문턱은 0 보다 커야 한다: {self.confirm_pct}")
        if not Decimal(0) < self.frac <= Decimal(1):
            raise ValueError(f"추가 크기는 0 초과 1 이하: {self.frac}")


@dataclass(frozen=True, slots=True)
class QuietAdd:
    """조용한 반등에 더 싣기 선언 — 진입 다음 봉이 **거래량 없이** 거꾸로 가면 (T318 · 494차).

    진입봉 다음 판정 축(`timeframe`) 봉이 닫힐 때 매매가 열려 있고 · 그 종가가 진입가의
    **불리한 쪽**(숏이면 위 · 롱이면 아래)이고 · 그 봉 거래량 ÷ 진입봉 거래량 < `vol_ratio` 이면
    그 종가에 처음 명목의 `frac` 배를 더 산다. 한 매매에 한 번 — 불타기(`add_on`)와 같은 칸을
    쓴다(먼저 오는 쪽 하나).

    Attributes:
        vol_ratio: 거래량 비 문턱(연구 앞 창 중앙 · 사후 값을 상수로 박는다).
        frac: 추가 크기 — 처음 명목 대비.

    Raises:
        ValueError: 값이 범위 밖인 경우.

    Note:
        494차: 반등이 거래량 없이 오면 되돌림 매수가 약하다 — 숏이 이어진다. 연구는 MACD 숏에서만
        ✅(롱 조용한 눌림 ⛔ · 497차). 판정만 세션이 하고 크기 · 증거금은 펀드 문 · 러너가
        정한다(T308 와 같다).
    """

    vol_ratio: Decimal
    frac: Decimal

    def __post_init__(self) -> None:
        """값이 더 싣기로서 말이 되는지."""
        if self.vol_ratio <= 0:
            raise ValueError(f"거래량 비 문턱은 0 보다 커야 한다: {self.vol_ratio}")
        if not Decimal(0) < self.frac <= Decimal(1):
            raise ValueError(f"추가 크기는 0 초과 1 이하: {self.frac}")


@dataclass(frozen=True, slots=True)
class AnnouncementEntry:
    """거래소 공지 사건으로 드는 다리의 선언 (T1045).

    사건 = 공지 갈래(`kind` · `config/announcements.yml`)의 **종목마다 가장 이른 공지**. 진입 시각 ·
    손절은 탐지기 룰이 정한다 — 이 선언은 우주 점검(어느 종목 판을 언제까지 띄우나)과 러너 · 재현의
    사건 주입(어느 갈래를 넣나)이 읽는다.

    Attributes:
        kind: 공지 갈래 이름.
        active_hours: 진입 봉 시작 뒤 이 시간까지 그 종목을 이 다리 범위에 둔다(판을 띄워 둔다).
            보유는 범위와 상관없이 청산까지 남는다(분기 교체의 `WIND_DOWN` · `NARROW` 와 같다).
        lead_hours: 사건 시각 **앞** 이 시간부터 그 종목을 범위에 둔다(T1052). 공지는 본 뒤에야
            알므로 0 이다(범위는 본 시각부터). 미리 아는 사건(상장 시각에서 셈한 날 ·
            `analysis.listings`)은 줄이 사건 훨씬 앞에 생기므로, 판을 그 앞 몇 시간만 띄워 봉을
            채우게 한다(판을 며칠씩 띄워 두지 않는다 — 1 GB 서버).

    Raises:
        ValueError: 이름이 비었거나 시간이 1 보다 작거나 앞 시간이 음수인 경우.
    """

    kind: str
    active_hours: int = 2
    lead_hours: int = 0

    def __post_init__(self) -> None:
        """값이 말이 되는지."""
        if not self.kind:
            raise ValueError("공지 갈래 이름이 비어 있다")
        if self.active_hours < 1:
            raise ValueError(f"범위에 두는 시간은 1 이상: {self.active_hours}")
        if self.lead_hours < 0:
            raise ValueError(f"사건 앞 범위 시간은 0 이상: {self.lead_hours}")


@dataclass(frozen=True, slots=True)
class OpenBarAdd:
    """다른 시장이 정규장을 여는 시각의 점검 봉 하나로 보유에 한 번 더 싣는 선언 (T1045).

    점검 봉 = 달력 시장(`market`)이 정규장을 여는 날, 개장 시각(UTC)을 `timeframe` 봉 경계로
    내린 시각에 시작하는 그 종목의 `timeframe` 봉. 그 봉이 닫힌 뒤
    (종가 - 시가) x 매매 방향 부호 ≥ `atr_mult` x 평균 참범위(`atr_period` 봉 **단순 평균** ·
    점검 봉 바로 앞 봉까지)이면 그 종가에 처음 명목의 `frac` 배를 더한다.

    자격: 점검 봉 **시작 시각에 이미 체결돼 들고 있던** 매매 · 한 매매에 한 번(불타기와 같은 칸 —
    이미 더한 매매는 안 본다) · 더할 때 아직 열려 있을 것. 손절 · 목표 · 시간 청산은 원 매매를
    그대로 따른다(세션은 판정만 적고 크기는 펀드 문 · 러너가 정한다 — 불타기와 같다).

    Attributes:
        market: 개장 시각을 읽는 달력 시장(`config/market_sessions.yml`).
        timeframe: 점검 봉 축(시간 축 — 더 잔 걸음 봉을 접어 만든다).
        atr_period: 평균 참범위 봉 수(단순 평균).
        atr_mult: 움직임 문턱(평균 참범위 배수 · 같으면 든다).
        frac: 추가 크기 — 처음 명목 대비.

    Raises:
        ValueError: 값이 범위 밖인 경우.

    Note:
        🔴 **모르면 안 더한다**(규칙 #8-1) — 달력 표 밖 날짜 · 점검 봉이나 그 앞 봉이 모자람 ·
        평균 참범위가 0 이하면 그 점검은 건너뛰고 센다(`open_add:unknown`).
    """

    market: Market
    timeframe: Timeframe
    atr_period: int
    atr_mult: Decimal
    frac: Decimal

    def __post_init__(self) -> None:
        """값이 더 싣기로서 말이 되는지."""
        if self.atr_period < 1:
            raise ValueError(f"평균 참범위 봉 수는 1 이상: {self.atr_period}")
        if self.atr_mult <= 0:
            raise ValueError(f"움직임 문턱은 0 보다 커야 한다: {self.atr_mult}")
        if not Decimal(0) < self.frac <= Decimal(1):
            raise ValueError(f"추가 크기는 0 초과 1 이하: {self.frac}")


@dataclass(frozen=True, slots=True)
class FundingRankRule:
    """시장 펀딩 순위 정의 — 정산마다 전 종목 펀딩 가운데값 평균을 앞 창에서 줄 세운 값 (T1060).

    값(정산 s) = `source` 거래소 코인 무기한(결제 USDT) 전부의 그 정산 펀딩(정산 간격으로 나눠
    `settle_hours` 시간 기준 % 로 맞춤) 가운데값 → 종목이 `min_symbols` 개 이상인 정산만 남긴 줄에서
    s 까지 `avg` 개 평균 → s 앞 `window_days` 일(s 는 뺀다) 안의 평균값들 가운데 지금보다 **작은**
    비율. 앞 값이 `min_history` 개 모자라면 값이 없다(모름). 시각 t 의 값은 t 이하 마지막 정산의 값.

    Attributes:
        source: 펀딩을 받는 거래소(작업이 원천을 고른다 · 표의 열쇠).
        settle_hours: 정산 격자(UTC 0 시부터 이 간격) — 이 격자 밖 정산은 안 센다.
        min_symbols: 가운데값을 쓰는 정산의 종목 수 하한.
        avg: 평균 내는 정산 수.
        window_days: 줄 세우는 앞 창(일).
        min_history: 앞 창 안 평균값이 이 개수 이상일 때만 값이 있다.

    Raises:
        ValueError: 값이 범위 밖인 경우.

    Note:
        식은 `analysis.indicators.market_lock` 에 있다 — 실계좌 작업 · 러너 · 펀드 재현이 같은
        함수를 쓴다. 표에는 정산마다 가운데값 한 줄만 적는다(평균 · 순위는 읽을 때 낸다).
    """

    source: str
    settle_hours: int
    min_symbols: int
    avg: int
    window_days: int
    min_history: int

    def __post_init__(self) -> None:
        """값이 말이 되는지 — 선언 경로와 시험이 같은 검사를 지난다."""
        if not self.source:
            raise ValueError("펀딩 순위 원천 거래소가 비어 있다")
        if self.settle_hours < 1 or 24 % self.settle_hours:
            raise ValueError(f"정산 격자는 24 의 약수 시간: {self.settle_hours}")
        if min(self.min_symbols, self.avg, self.window_days, self.min_history) < 1:
            raise ValueError("펀딩 순위의 종목 수 · 평균 수 · 일수 · 앞 값 수는 1 이상")

    @property
    def table_market(self) -> str:
        """정산 가운데값 표의 `market` 칸 — 원천과 격자가 다르면 줄도 따로다."""
        return f"{self.source}:funding:{self.settle_hours}h"


@dataclass(frozen=True, slots=True)
class MarketLock:
    """시장 상태가 **처음 켜진** 점검 시각에 이익 중인 숏 보유의 일부를 시장가로 확정한다 (T1060).

    점검 = UTC `check_hours` 시간 경계마다(그 시각에 닫힌 가격 봉 종가로 본다). 자격 = 그 시각에
    이미 체결돼 들고 있고 · 아직 일부 확정을 안 한 숏 · 점검 시각 종가가 진입가보다 낮다(이익 중).
    켜짐 = 시장 펀딩 순위(`funding`) ≤ `rank_max` **그리고** 기준 종목 앞 `ref_hours` 시간 수익
    (닫힌 1H 종가끼리) ≥ `ref_rise`. 지금 점검에 켜졌고 앞 점검(지금 - `check_hours` · 체결이 더
    늦으면 체결 시각)에 꺼져 있었으면 그 매매의 처음 계약 `frac` 몫을 판다(매매당 한 번). 남은 몫은
    원래 손절 · 청산 그대로다.

    Attributes:
        frac: 확정 몫 — 그때 **남은** 처음 계약 대비(불타기 몫은 안 판다 · 다른 잠그기가 먼저
            팔았으면 남은 것의 몫). 원장은 매매마다 잠그기 줄(`LockPart`)로 적는다.
        check_hours: 점검 간격(시간 · UTC 경계).
        rank_max: 펀딩 순위 문턱(이하면 켜짐 쪽).
        ref_hours: 기준 종목 수익을 재는 앞 시간.
        ref_rise: 기준 종목 앞 수익 문턱(비율 · 이상이면 켜짐 쪽).
        funding: 시장 펀딩 순위 정의.

    Raises:
        ValueError: 값이 범위 밖인 경우.

    Note:
        🔴 모르면(순위 · 기준 봉 · 점검 봉이 없음) 확정 않고 센다(`lock:market:unknown:*`) — 확정은
        리스크를 줄이는 쪽이지만 정의된 사건이 아닌 때 팔면 다른 매매법이 된다. 대신 실계좌 러너는
        입력이 늦게 오는 잠깐(정산 직후 등) 같은 점검을 다시 본다.
    """

    frac: Decimal
    check_hours: int
    rank_max: Decimal
    ref_hours: int
    ref_rise: Decimal
    funding: FundingRankRule

    def __post_init__(self) -> None:
        """값이 일부 확정으로서 말이 되는지."""
        _lock_common(self.frac, self.check_hours)
        if not Decimal(0) <= self.rank_max <= Decimal(1):
            raise ValueError(f"펀딩 순위 문턱은 0 ~ 1: {self.rank_max}")
        if self.ref_hours < 1:
            raise ValueError(f"기준 수익 시간은 1 이상: {self.ref_hours}")

    @property
    def name(self) -> str:
        """잠그기 이름 — 매매당 한 번의 열쇠 · 깔때기 이름(코인 잠그기 이름과 겹치면 안 된다)."""
        return MARKET_LOCK_NAME


MARKET_LOCK_NAME = "market"
"""시장 상태 잠그기(`MarketLock`)의 이름 — 코인 잠그기는 선언에서 이름을 받는다."""


def _lock_common(frac: Decimal, check_hours: int) -> None:
    """잠그기 공통 검사 — 몫은 남은 수량의 (0, 1) · 점검 간격은 24 의 약수 시간."""
    if not Decimal(0) < frac < Decimal(1):
        raise ValueError(f"일부 확정 몫은 0 초과 1 미만(남은 수량 대비): {frac}")
    if check_hours < 1 or 24 % check_hours:
        raise ValueError(f"점검 간격은 24 의 약수 시간: {check_hours}")


@dataclass(frozen=True, slots=True)
class CoinFundingLock:
    """코인 숏 쏠림 반등이 **처음 켜진** 점검에 남은 수량의 몫을 확정한다 (T1060 · 둘째 잠그기).

    그 숏 코인이 앞 시간 동안 크게 오르고 그 코인 펀딩이 음수(숏 쏠림)인 상태다.

    켜짐 = 그 코인 앞 `ret_hours` 시간 수익(닫힌 1H 종가끼리) ≥ `ret_min` **그리고** 그 코인 앞
    `fund_hours` 시간(정산 시각 ∈ (t - fund_hours, t]) 펀딩 평균(정산 간격으로 맞춘 %) < 0. 둘 중
    하나라도 모르면 모름. 자격 · 점검 · 처음 켜짐은 `MarketLock` 과 같다(`first_on`).

    Attributes:
        name: 잠그기 이름(매매당 한 번의 열쇠 · 깔때기 이름).
        frac: 그때 남은 처음 계약 대비 몫.
        check_hours: 점검 간격(시간 · UTC 경계).
        ret_hours: 코인 수익을 재는 앞 시간.
        ret_min: 코인 앞 수익 문턱(비율 · 이상이면 켜짐 쪽).
        fund_hours: 코인 펀딩 평균을 내는 앞 시간.
        fund_source: 코인 펀딩을 받는 거래소(공개 자료).
        first_on: 앞 점검이 꺼져 있었을 때만(처음 켜짐).

    Raises:
        ValueError: 값이 범위 밖인 경우.
    """

    name: str
    frac: Decimal
    check_hours: int
    ret_hours: int
    ret_min: Decimal
    fund_hours: int
    fund_source: str
    first_on: bool = True

    def __post_init__(self) -> None:
        """값이 잠그기로서 말이 되는지."""
        _lock_common(self.frac, self.check_hours)
        if not self.name or self.name == MARKET_LOCK_NAME:
            raise ValueError(f"코인 잠그기 이름이 비었거나 예약어다: {self.name!r}")
        if self.ret_hours < 1 or self.fund_hours < 1:
            raise ValueError("코인 수익 · 펀딩 시간은 1 이상")
        if not self.fund_source:
            raise ValueError("코인 펀딩 원천 거래소가 비어 있다")


@dataclass(frozen=True, slots=True)
class CoinRsiLock:
    """그 숏 코인의 RSI 가 아주 낮은(과매도) 점검에 남은 수량의 몫을 확정한다 (T1060 · 셋째 잠그기).

    켜짐 = 점검 시각에 닫힌 `frame` 봉까지의 Wilder RSI(`period`) ≤ `rsi_max`(그 시각에 끝난 봉이
    없으면 모름). `first_on` 이 거짓이면 앞 점검은 안 본다 — 켜져 있는 첫 점검(이익 중)에 판다.

    Attributes:
        name: 잠그기 이름.
        frac: 그때 남은 처음 계약 대비 몫.
        check_hours: 점검 간격(시간 · UTC 경계 · `frame` 봉 경계와 같아야 한다).
        frame: RSI 를 재는 봉 축.
        period: RSI 기간.
        rsi_max: 문턱(0 ~ 100 · 이하면 켜짐).
        first_on: 앞 점검이 꺼져 있었을 때만.

    Raises:
        ValueError: 값이 범위 밖인 경우.
    """

    name: str
    frac: Decimal
    check_hours: int
    frame: Timeframe
    period: int
    rsi_max: Decimal
    first_on: bool = False

    def __post_init__(self) -> None:
        """값이 잠그기로서 말이 되는지."""
        _lock_common(self.frac, self.check_hours)
        if not self.name or self.name == MARKET_LOCK_NAME:
            raise ValueError(f"코인 잠그기 이름이 비었거나 예약어다: {self.name!r}")
        if self.period < 2:
            raise ValueError(f"RSI 기간은 2 이상: {self.period}")
        if not Decimal(0) < self.rsi_max < Decimal(100):
            raise ValueError(f"RSI 문턱은 0 초과 100 미만: {self.rsi_max}")
        if timedelta(hours=self.check_hours) % interval(self.frame) != timedelta(0):
            raise ValueError(
                f"점검 간격 {self.check_hours} 시간이 RSI 봉 축 {self.frame.value} 의 배수가 아니다"
            )


CoinLock = CoinFundingLock | CoinRsiLock
"""코인 잠그기 — 같은 점검 시각에는 시장 잠그기(`MarketLock`) 뒤 선언 차례로 본다."""


@dataclass(frozen=True, slots=True)
class NewHighTilt:
    """전고점 크기 기울이기 선언 — 직전 `days` 일 최고가 위 돌파면 `on` 배 · 아니면 `off` 배.

    446 · 447차.

    사용자 2026-09-27: *"6개월 전고점 돌파 시에는 … 좀 더 손익을 효율적으로 굴릴 수 있을 것"* —
    447차 연구 원장에서
    NH120 같은 위험 기울이기(x1.88 · x0.94 · 평균 1)가 판정을 통과했다(효율 13.29 · 앞 창 +4.9).

    Attributes:
        days: 전고점 창(일) — 돌파봉 **앞** 닫힌 일봉 `days` 개 + 그날 돌파봉 앞 1H 봉의 최고가.
        on: 전고점 위 돌파의 크기 배수.
        off: 나머지 돌파의 크기 배수(모르면 이것 — 연구에서 표식 없음으로 셌다).

    Raises:
        ValueError: 값이 범위 밖인 경우.

    Note:
        크기만 바꾼다(진입 · 손절 · 청산은 그대로) — 같은 위험이 되려면 `on` · `off` 를
        표식 비율에 맞춰 평균 1 로 고른다(447차: 표식 7% → 1.88 · 0.94).
        펀드 문(자리 · 명목 상한 · 브레이크)은 그 뒤에 그대로 건다.
    """

    days: int
    on: Decimal
    off: Decimal

    def __post_init__(self) -> None:
        """값이 기울이기로서 말이 되는지."""
        if not 1 <= self.days <= 730:
            raise ValueError(f"전고점 창은 1 ~ 730일: {self.days}")
        if self.on <= 0 or self.off <= 0:
            raise ValueError(f"배수는 0 보다 커야 한다: on {self.on} · off {self.off}")


BAR_TILT_FEATURES = (
    "atr_pct",
    "body_ratio",
    "sma_slope5_pct",
    "sma_slope10_pct",
    "rsi",
    "volume_ratio",
)
"""`BarTilt.feature` 가 받는 이름 — 연구 `t401_entry_census.feats` 의
"ATR%" · "몸통 비율" · "4H SMA20 기울기" · "1D SMA50 기울기"(10 봉) · "RSI" · "거래량 배수"."""


def _rsi_last(closes: Sequence[Decimal], n: int) -> Decimal | None:
    """마지막 봉의 RSI — 연구 `t401_entry_census.rsi` 와 같은 식(첫 n 봉 단순 평균 뒤 Wilder).

    Note:
        Wilder 평활은 처음부터의 이력에 기대므로 봉 창이 다르면 끝자리가 조금 다르다
        (창 ≥ 수백 봉이면 띠 판정에 영향이 없는 크기). 값이 모자라면 None.
    """
    if len(closes) <= n:
        return None
    gain = loss = Decimal(0)
    for i in range(1, len(closes)):
        d = closes[i] - closes[i - 1]
        g, lo = max(d, Decimal(0)), max(-d, Decimal(0))
        if i <= n:
            gain += g / n
            loss += lo / n
        else:
            gain = (gain * (n - 1) + g) / n
            loss = (loss * (n - 1) + lo) / n
    if loss == 0:
        return Decimal(100)
    return 100 - 100 / (1 + gain / loss)


@dataclass(frozen=True, slots=True)
class BarTilt:
    """닫힌 상위 봉 하나의 변동성 · 모양 띠 크기 — 띠 안이면 `mult` 배 (T401 · T406).

    혼합 3.3 위 연구 판(971 ~ 986)에서 두 창 · 이웃 · 실계좌 순서(무작위)까지 넘은 옆 다리 손잡이
    둘을 적는다(연구 `t401_entry_census.feats` 와 같은 식):

    - CL0 = 급락 되돌림 · 신호봉(4H) ATR% < 3.1252 건너뜀(x0)
    - DB = 일봉 채널 · 일봉 마감 직전 4H 봉 몸통 비율 < 0.3092 x0.5
    - 세 번째 특징(이평 기울기 띠)은 선언이 정한다 — 값 식만 여기, 띠 끝은 `playbooks.yml`.

    Attributes:
        timeframe: 잴 봉 — 신호봉이 닫힌 순간까지 **닫힌 마지막 봉** 하나(상위 TF 문 규약).
        feature: `atr_pct` = TR 의 단순 평균(`period` 봉) ÷ 그 봉 종가 x 100 ·
            `body_ratio` = |종가 - 시가| ÷ (고가 - 저가) ·
            `sma_slope5_pct` = (SMA(`period`) 마지막 봉 ÷ 5 봉 전 SMA - 1) x 100
            (연구 `4H SMA20 기울기`) ·
            `sma_slope10_pct` = 같은 식 · 10 봉 전(연구 `1D SMA50 기울기` · T772) ·
            `rsi` = 종가 RSI(`period` · 첫 `period` 봉 단순 평균 뒤 Wilder · 연구 `rsi` 그대로) ·
            `volume_ratio` = 그 봉 거래량 ÷ 직전 `period` 봉 거래량 평균(연구 `거래량 배수` · 20).
        mult: 띠 안일 때 크기 배수. 0 이면 그 진입을 건너뛴다(한 건만 — 정지가 아니다).
        period: `atr_pct` 의 TR 평균 봉 수(연구 14) · `sma_slope5_pct` 의 SMA 길이(연구 20) ·
            `body_ratio` 는 안 쓴다.
        low: 띠 아래 끝(포함) · None 이면 아래 끝 없음.
        high: 띠 위 끝(제외) · None 이면 위 끝 없음.

    Raises:
        ValueError: 특징 이름 · 기간 · 배수 · 띠가 말이 안 되는 경우.

    Note:
        값을 모르면(봉 부족 · 그 봉이 아직 안 들어옴) 배수 1 — 연구에서 값이 없는 줄(NaN)을
        그대로 둔 것과 같다. ATR 은 Wilder 평활이 아니라 **단순 평균**이다
        (연구 `sma(tr, 14)` 그대로).
    """

    timeframe: Timeframe
    feature: str
    mult: Decimal
    period: int = 14
    low: Decimal | None = None
    high: Decimal | None = None

    def __post_init__(self) -> None:
        """값이 띠 기울이기로서 말이 되는지."""
        if self.feature not in BAR_TILT_FEATURES:
            raise ValueError(f"특징은 {BAR_TILT_FEATURES} 중 하나: {self.feature}")
        if self.period < 1:
            raise ValueError(f"기간 ≥ 1: {self.period}")
        if self.mult < 0:
            raise ValueError(f"배수는 0 이상이다(0 = 건너뜀): {self.mult}")
        if self.low is None and self.high is None:
            raise ValueError("띠 끝이 하나는 있어야 한다(low · high)")
        if self.low is not None and self.high is not None and not self.low < self.high:
            raise ValueError(f"띠는 low < high: {self.low} · {self.high}")

    def value(self, bars: Sequence[Candle]) -> Decimal | None:
        """닫힌 봉(오래된 것 → 최근) → 마지막 봉의 특징 값 · 모자라면 None."""
        if not bars:
            return None
        last = bars[-1]
        if self.feature == "body_ratio":
            rng = last.high - last.low
            if rng <= 0:
                return Decimal(0)
            return abs(last.close - last.open) / rng
        if self.feature in ("sma_slope5_pct", "sma_slope10_pct"):
            # 연구 `feats["4H SMA20 기울기"]` = (s20[i] / s20[i-5] - 1) x 100 · SMA 는 단순 평균
            #   `1D SMA50 기울기` = (d50[j] / d50[j-10] - 1) x 100 (T772 2 호)
            lag = 5 if self.feature == "sma_slope5_pct" else 10
            if len(bars) < self.period + lag:
                return None
            now = sum((c.close for c in bars[-self.period :]), Decimal(0)) / self.period
            then = sum((c.close for c in bars[-self.period - lag : -lag]), Decimal(0)) / self.period
            if then <= 0:
                return None
            return (now / then - 1) * 100
        if self.feature == "rsi":
            return _rsi_last([c.close for c in bars], self.period)
        if self.feature == "volume_ratio":
            # 연구 `b.v / fmean(직전 20 봉 v)` — 그 봉 자신은 평균에 안 든다
            if len(bars) < self.period + 1:
                return None
            prior = [c.volume for c in bars[-self.period - 1 : -1]]
            avg = sum(prior, Decimal(0)) / self.period
            return last.volume / avg if avg > 0 else None
        if len(bars) < self.period + 1 or last.close <= 0:
            return None
        trs = [
            max(
                bars[k].high - bars[k].low,
                abs(bars[k].high - bars[k - 1].close),
                abs(bars[k].low - bars[k - 1].close),
            )
            for k in range(len(bars) - self.period, len(bars))
        ]
        return sum(trs, Decimal(0)) / self.period / last.close * 100

    def holds(self, value: Decimal) -> bool:
        """값이 띠 [low, high) 안인가."""
        if self.low is not None and value < self.low:
            return False
        return not (self.high is not None and value >= self.high)


@dataclass(frozen=True, slots=True)
class SameBarRank:
    """같은 신호 봉에 이 다리 진입이 여럿이면 앞 N 봉 수익이 **작은** 종목부터 든다(T1162 ⑥).

    신호를 거르지 않는다 — 자리 · 증거금이 모자랄 때 "누가 먼저 드나" 만 정한다. 연구 엔진
    `lordf=t1111/tbl_r120e`(R · 고친 꼴): 열쇠 = (확인 시각 · 조기 줄 먼저 · 점수 있는 줄 먼저 ·
    점수 큰 순) · 점수 = -(신호 봉 종가 ÷ 2,880 봉 앞 종가 - 1) · 조기 줄은 그 줄의 30 분 종가로.

    Attributes:
        timeframe: 신호 봉 축(연구 1H).
        lookback_bars: 되돌아보는 봉 수(연구 2,880 = 120 일).
        wait_s: 같은 봉의 다른 판을 기다리는 최대 초(실계좌 러너 · 넘으면 온 판끼리 차례).

    Raises:
        ValueError: 값이 말이 안 되는 경우.
    """

    timeframe: Timeframe
    lookback_bars: int
    wait_s: Decimal

    def __post_init__(self) -> None:
        """값이 말이 되는지."""
        if self.lookback_bars < 1:
            raise ValueError(f"되돌아보는 봉 수 ≥ 1: {self.lookback_bars}")
        if not Decimal(0) < self.wait_s <= Decimal(60):
            raise ValueError(f"기다림 0 초과 60 초 이하: {self.wait_s}")


@dataclass(frozen=True, slots=True)
class RoomTilt:
    """숏이 최근 바닥 앵커드 VWAP 아래 띠를 이미 깬 정도로 크기를 기울인다(T1147 · T1162 ⑪).

    값 = (진입가 - (가운데 - `band_sigma` x sd)) ÷ (손절가 - 진입가) — 가운데 · sd 는 진입 앞 마지막
    닫힌 `timeframe` 봉 i 에서 확정된(p + k ≤ i) 가장 최근 바닥 피벗(좌우 `pivot_k` 봉)부터 i 까지의
    (고 + 저 + 종) ÷ 3 거래량 가중 평균 · 표준편차(`analysis.indicators.anchored_band`). 진입가 ·
    손절가 = 셋업의 계획 진입 · 처음 손절(연구 원장의 진입가 · 손절 %).

    Attributes:
        timeframe: 잴 봉(연구 4H).
        high: 값이 이보다 **작으면** 띠 안(제외 끝) — 연구 표지 "앞선 분포 자리 < 0.4" 를
            연구 창 전체
            분포에서 같은 판정이 되는 고정 문턱으로 옮긴 값.
        mult: 띠 안일 때 크기 배수(0 초과).
        pivot_k: 피벗 좌우 봉 수(연구 3).
        band_sigma: 띠 sd 배수(연구 1).
        min_bars: 봉이 이보다 적으면 모름(연구 i ≥ 60 = 61 봉).

    Raises:
        ValueError: 값이 말이 안 되는 경우.

    Note:
        숏 다리 전용(손절이 진입 위). 값을 모르면 배수 1(연구에서 표지가 없는 줄과 같다).
    """

    timeframe: Timeframe
    high: Decimal
    mult: Decimal
    pivot_k: int = 3
    band_sigma: Decimal = Decimal(1)
    min_bars: int = 61

    def __post_init__(self) -> None:
        """값이 기울임으로서 말이 되는지."""
        if self.mult <= 0:
            raise ValueError(f"배수는 0 보다 크다: {self.mult}")
        if self.pivot_k < 1 or self.min_bars < 2 * self.pivot_k + 1:
            raise ValueError(f"피벗 k ≥ 1 · 최소 봉 ≥ 2k + 1: {self.pivot_k} · {self.min_bars}")
        if self.band_sigma < 0:
            raise ValueError(f"띠 sd 배수 ≥ 0: {self.band_sigma}")

    def holds(self, value: float) -> bool:
        """값이 띠 안(< high)인가.

        Args:
            value: room 값.

        Returns:
            띠 안이면 참.
        """
        return value < float(self.high)


@dataclass(frozen=True, slots=True)
class SmaTilt:
    """상위 봉 이평 띠 크기 — 닫힌 `timeframe` 봉의 SMA 거리 · 기울기가 띠 안이면 `mult` 배 (T359).

    혼합 3.1 의 손잡이 넷을 한 자료형으로 적는다(연구 `fakebreak.features` 와 같은 식 ·
    판 861 · 874 ~ 876):

    - Q4 = 1D SMA20 거리 [+3.994, +9.249)% 돌파 x0.75
    - S2Z = 1D SMA50 5봉 기울기 [-1.946, -0.629)% 돌파 건너뜀
    - T = 4H SMA20 거리 >= +0.66% 삼각 숏 건너뜀
    - M = 4H SMA20 거리 >= -3.66% MACD 숏 x0.5

    Attributes:
        timeframe: 이평을 잴 봉 — 신호봉이 닫힌 순간까지 **닫힌** 봉만 쓴다(상위 TF 문 규약).
        period: SMA 기간.
        back: 0 이면 거리 = 마지막 종가 ÷ SMA - 1 · 양수면 기울기 = SMA ÷ `back` 봉 전 SMA - 1(%).
        low: 띠 아래 끝(포함 · %) · None 이면 아래 끝 없음.
        high: 띠 위 끝(제외 · %) · None 이면 위 끝 없음.
        mult: 띠 안일 때 크기 배수. 0 이면 그 진입을 건너뛴다(한 건만 — 정지가 아니다).

    Raises:
        ValueError: 기간 · 배수 · 띠가 말이 안 되는 경우.

    Note:
        값을 모르면(봉 부족) 배수 1 — 연구에서 값이 없는 줄(NaN)을 그대로 둔 것과 같다.
    """

    timeframe: Timeframe
    period: int
    mult: Decimal
    back: int = 0
    low: Decimal | None = None
    high: Decimal | None = None

    def __post_init__(self) -> None:
        """값이 띠 기울이기로서 말이 되는지."""
        if self.period < 2 or self.back < 0:
            raise ValueError(f"SMA 기간 ≥ 2 · 기울기 봉 ≥ 0: {self.period} · {self.back}")
        if self.mult < 0:
            raise ValueError(f"배수는 0 이상이다(0 = 건너뜀): {self.mult}")
        if self.low is None and self.high is None:
            raise ValueError("띠 끝이 하나는 있어야 한다(low · high)")
        if self.low is not None and self.high is not None and not self.low < self.high:
            raise ValueError(f"띠는 low < high: {self.low} · {self.high}")

    def value(self, closes: list[Decimal]) -> Decimal | None:
        """닫힌 봉 종가(오래된 것 → 최근) → 거리 · 기울기(%) · 모자라면 None."""
        need = self.period + self.back
        if len(closes) < need:
            return None
        sma_now = sum(closes[-self.period :], Decimal(0)) / self.period
        if sma_now <= 0:
            return None
        if self.back == 0:
            return (closes[-1] / sma_now - 1) * 100
        tail = closes[-need : len(closes) - self.back]
        sma_then = sum(tail, Decimal(0)) / self.period
        if sma_then <= 0:
            return None
        return (sma_now / sma_then - 1) * 100

    def holds(self, value: Decimal) -> bool:
        """값이 띠 [low, high) 안인가."""
        if self.low is not None and value < self.low:
            return False
        return not (self.high is not None and value >= self.high)


@dataclass(frozen=True, slots=True)
class DateWindows:
    """날짜 창 크기 — 신호봉 마감 날짜(UTC)가 창 안이면 `mult` 배 (T389 · T368 G2).

    G2 = BTC 월봉 저항 거부(`analysis.context.month_reject`) 달이 닫힌 다음 날부터 28일 돌파 롱
    x0.5. 월봉은 과거 수년이 있어야 판정되므로 라이브 급전(800봉)에서 다시 재지 않고, 만든 창을
    선언에 적는다(`scripts/research/t389_reject_windows.py` · 매달 새로 쓴다).

    Attributes:
        mult: 창 안일 때 크기 배수.
        windows: (첫날, 끝날) 목록 — 양 끝 포함.
        evaluated_through: 판정에 넣은 마지막 닫힌 달의 끝날.

    Raises:
        ValueError: 배수가 음수이거나 창의 끝이 첫날보다 앞인 경우.

    Note:
        `evaluated_through` 다음 달이 끝난 뒤의 날짜는 **표가 낡았다**(새 달이 판정되지 않았다) —
        세션이 `size_windows:stale` 을 세고 경고를 남긴다. 창 밖으로 치므로 크기는 1 배다.
    """

    mult: Decimal
    windows: tuple[tuple[date, date], ...]
    evaluated_through: date

    def __post_init__(self) -> None:
        """값이 날짜 창으로서 말이 되는지."""
        if self.mult < 0:
            raise ValueError(f"배수는 0 이상이다: {self.mult}")
        for first, last in self.windows:
            if last < first:
                raise ValueError(f"창 끝이 첫날보다 앞이다: {first} · {last}")

    def holds(self, day: date) -> bool:
        """그 날짜가 창 안인가."""
        return any(first <= day <= last for first, last in self.windows)

    def stale(self, day: date) -> bool:
        """그 날짜를 판정하기엔 표가 낡았나 — `evaluated_through` 다음 달 끝을 넘었다."""
        nxt = self.evaluated_through + timedelta(days=1)
        after = date(nxt.year + nxt.month // 12, nxt.month % 12 + 1, 1)
        return day >= after


@dataclass(frozen=True, slots=True)
class DepthTilt:
    """돌파 깊이 크기 기울이기 — 깊이 삼분위로 얕은 쪽 `down` 배 · 깊은 쪽 `up` 배 (T307 · 468차).

    사용자 2026-09-28: *"d 0.2 반영해줘"* — 468차(새 기준 판 T0.0 + E-L)에서 판 전체 배율보다 나은
    다이얼(🔵 · 무작위 대조 100분위) · 표준 자 ✅(연 +612.4 → +692.1% · 평가 MDD 35.1 → 39.0% ·
    효율 17.74 · 95분위 MDD 51.2 → 51.4%).

    Attributes:
        low: 얕은 쪽 문턱 — 깊이 < low 면 `down` 배(연구 앞 창 1/3 분위).
        high: 깊은 쪽 문턱 — 깊이 ≥ high 면 `up` 배(2/3 분위). 가운데는 1 배.
        down: 얕은 돌파의 크기 배수.
        up: 깊은 돌파의 크기 배수.
        bb_period: 볼린저 기간(탐지기 · 연구와 같은 20).
        bb_k: 볼린저 배수(2).
        atr_period: ATR 기간(14 · 돌파봉 **직전** 봉까지).

    Raises:
        ValueError: 값이 범위 밖인 경우.

    Note:
        깊이 = (돌파봉 종가 - BB 상단) ÷ ATR(직전 봉까지) — 탐지기의 관통 문(`pen_min_atr`)과
        같은 식. 크기만 바꾼다. `size_mult`(강한 돌파 기울기 · 1.5제곱)와 **따로** 곱한다 —
        연구는 x0.8 · x1.2 를 그대로 곱했다. 모르면(창 부족) 1 배.
    """

    low: Decimal
    high: Decimal
    down: Decimal
    up: Decimal
    bb_period: int = 20
    bb_k: Decimal = Decimal(2)
    atr_period: int = 14

    def __post_init__(self) -> None:
        """값이 기울이기로서 말이 되는지."""
        if not self.low < self.high:
            raise ValueError(f"문턱은 low < high: {self.low} · {self.high}")
        if self.down <= 0 or self.up <= 0:
            raise ValueError(f"배수는 0 보다 커야 한다: down {self.down} · up {self.up}")
        if self.bb_period < 2 or self.atr_period < 2 or self.bb_k <= 0:
            raise ValueError("기간 · 배수가 범위 밖이다")

    def mult(self, depth: Decimal | None) -> Decimal:
        """깊이 → 크기 배수(모르면 1)."""
        if depth is None:
            return Decimal(1)
        if depth < self.low:
            return self.down
        if depth >= self.high:
            return self.up
        return Decimal(1)


@dataclass(frozen=True, slots=True)
class EntryLimit:
    """다리의 **신규 진입 수 상한** — 펀드 전체에서 직전 `hours` 시간 안에 `count` 건까지 (452차).

    사용자 2026-09-27: *"한다면 그냥 1건 진입으로"* — 452차 연구 원장에서 MACD 롱 다리를
    24시간에 1건으로 묶자 평가 MDD 41.7 → 36.8% · 효율 13.29 → 15.28
    (k = 1 · 2 · 3 · 절반 네 칸 고원 · 브레이크 끈 판도 +).
    같은 날 여러 알트에 동시에 난 신호는 결과가 같이 움직여(24시간 안 쌍 상관 +0.31 · 452차 c)
    한 번의 큰 베팅이 된다 — 신호를 고르는 규칙이 아니라 **같은 결과에 여러 번 걸지 않는**
    규칙이다.

    Attributes:
        count: 창 안에 허용하는 신규 진입 수(1 이상).
        hours: 창 길이(시간 · 1 ~ 720).

    Raises:
        ValueError: 값이 범위 밖인 경우.

    Note:
        진입만 센다 — 불타기(추가)는 새 자리가 아니라서 안 센다(연구 원장과 같다).
        센 것은 원장의 기록(주문 낸 시각 `placed_at` · 취소 제외)이라 재시작해도 어긋나지 않는다.
    """

    count: int
    hours: int

    def __post_init__(self) -> None:
        """값이 상한으로서 말이 되는지."""
        if self.count < 1:
            raise ValueError(f"진입 수 상한은 1 이상: {self.count}")
        if not 1 <= self.hours <= 720:
            raise ValueError(f"창은 1 ~ 720시간: {self.hours}")


@dataclass(frozen=True, slots=True)
class AtrTrailExit:
    """다른 시간축 ATR 되돌림 청산 선언 (T973).

    롱 보유 중 **다른 시간축** 종가가 진입 뒤 그 축 종가 최고 - `mult` x ATR 아래로 마감하면
    나간다. 진입 축(예 15 분)보다 느린 축(예 1 시간)으로 되돌림을 재서, 오른 보유를
    추세가 꺾일 때까지 든다. 최고는 진입 뒤 마감한 그 축 봉의 종가로만 갱신한다(진입 봉이 든
    봉 포함 · 갱신한 봉에서 바로 판정 — 같은 봉이면 최고 = 종가라 안 걸린다).
    ATR 은 그 축 마감 봉의 TR 단순 평균(그 봉 포함).

    Attributes:
        timeframe: 재는 축.
        period: ATR 봉 수.
        mult: ATR 배수.

    Raises:
        ValueError: 값이 범위 밖인 경우.
    """

    timeframe: Timeframe
    period: int
    mult: Decimal

    def __post_init__(self) -> None:
        """값이 청산 규칙으로서 말이 되는지."""
        if self.period < 1:
            raise ValueError(f"ATR 봉 수는 1 이상: {self.period}")
        if self.mult <= 0:
            raise ValueError(f"ATR 배수는 0 보다 커야: {self.mult}")


@dataclass(frozen=True, slots=True)
class BandExitAfterR:
    """R 배 뒤 띠 위치 청산 선언 (T1275).

    보유 중 진입 뒤 **닫힌** `timeframe` 봉마다 한 번 본다. 그 봉 종가로 잰 이익이 처음 손절
    거리의 `r` 배 이상이고 그 봉의 볼린저 %B(`period` 봉 · 편차 x `mult` · 모집단 편차)가
    `pct_b` 이상이면(숏은 1 - %B) 전량 나간다. 판정은 결정 층 `band_exit_check` 가 한다.

    Attributes:
        r: 이익 문턱 — 처음 손절 거리의 배수.
        timeframe: 재는 축(그 축의 닫힌 봉으로 이익 · %B 를 잰다).
        period: %B 의 이동평균 · 편차 봉 수.
        mult: %B 띠의 편차 배수.
        pct_b: %B 문턱(방향에 맞춘 값).

    Raises:
        ValueError: 값이 범위 밖이거나 모양이 틀린 경우 — 조용히 끄지 않는다(절대 규칙 #8).

    Note:
        `timeframe` 은 글로 들어와도 `Timeframe` 으로 바꾼다 — 펀드 재현의 `--set` 이 YAML 사전으로
        선언 형을 바로 지을 때도 파서가 지은 것과 같은 값이 되게.
    """

    r: Decimal
    timeframe: Timeframe
    period: int
    mult: Decimal
    pct_b: Decimal

    def __post_init__(self) -> None:
        """값이 청산 규칙으로서 말이 되는지."""
        object.__setattr__(self, "timeframe", Timeframe(self.timeframe))
        if type(self.period) is not int or self.period < 2:  # 참 · 거짓 · 글은 정수가 아니다
            raise ValueError(f"%B 봉 수는 2 이상의 정수: {self.period!r}")
        for name in ("r", "mult", "pct_b"):
            value = getattr(self, name)
            if not isinstance(value, Decimal) or not value.is_finite() or value <= 0:
                raise ValueError(f"{name} 는 0 보다 큰 수: {value!r}")


def _whole_hours(name: str, value: object) -> None:
    """선언 시간 · 수 칸 — 1 이상의 정수만(참 · 거짓 · 글은 정수가 아니다 · 규칙 #8)."""
    if type(value) is not int or value < 1:
        raise ValueError(f"{name} 는 1 이상의 정수: {value!r}")


@dataclass(frozen=True, slots=True)
class EpisodeCap:
    """사건 안 늦은 진입 끊기 선언 — 신호 사슬의 첫 신호 뒤 오래된 신호로는 안 든다 (T1275).

    그 다리의 신호를 시각 차례로 잇는다(펀드 전체 · 종목 섞어서). 앞 신호와 `gap_hours` 시간
    안이면 같은 사건, 넘으면 새 사건이다. 사건 첫 신호 뒤 `max_hours` 시간을 넘은 신호는 안 든다.
    사슬은 든 매매가 아니라 **신호**로 잇는다(이 규칙에 쉰 신호 · 뒤 문에 막힌 신호도 잇는다) —
    판정은 결정 층 `episode_verdict`, 사슬은 펀드 기억이 든다.

    Attributes:
        gap_hours: 같은 사건으로 잇는 신호 간격 상한(시간 · 넘으면 새 사건).
        max_hours: 사건 첫 신호 뒤 들 수 있는 시간(넘으면 안 든다).

    Raises:
        ValueError: 값이 1 이상의 정수가 아닌 경우 — 조용히 끄지 않는다(절대 규칙 #8).
    """

    gap_hours: int
    max_hours: int

    def __post_init__(self) -> None:
        """값이 시간 문턱으로서 말이 되는지."""
        _whole_hours("gap_hours", self.gap_hours)
        _whole_hours("max_hours", self.max_hours)


@dataclass(frozen=True, slots=True)
class PeerStopRest:
    """짝 다리 손절 몰림 뒤 쉼 선언 — 지켜보는 다리들이 최근 손절을 몰아 냈으면 안 든다 (T1275).

    진입 시각 앞 `hours` 시간 창(창 시작 포함 · 진입 시각 제외)에 닫힌 지켜보는 다리 매매 가운데
    **손절**이 `min_stops` 건 이상이면 그 진입을 쉰다. 손절은 원장 결과가 아니라 손익 어림이다 —
    순 손익 % 가 `-stop_frac x 처음 손절 거리 %` 이하. 판정은 결정 층 `peer_stops_in_window`.

    Attributes:
        legs: 지켜보는 다리 — 선언은 매매법 id(같은 묶음의 다른 구성원) · 펀드 다리는 귀속 키.
        hours: 창 길이(시간).
        min_stops: 쉬는 손절 수 문턱(이상이면 쉰다).
        stop_frac: 손절 어림의 배수(0 초과 1 이하).

    Raises:
        ValueError: 값이 범위 밖이거나 모양이 틀린 경우.

    Note:
        `legs` 는 목록으로 들어와도 튜플로 바꾼다 — 펀드 재현의 `--set` 이 YAML 사전으로 선언 형을
        바로 지을 때도 파서가 지은 것과 같은 값이 되게(`BandExitAfterR.timeframe` 과 같은 까닭).
    """

    legs: tuple[str, ...]
    hours: int
    min_stops: int
    stop_frac: Decimal

    def __post_init__(self) -> None:
        """값이 쉼 규칙으로서 말이 되는지."""
        raw = cast("object", self.legs)
        if isinstance(raw, str) or not isinstance(raw, (list, tuple)):
            raise ValueError(f"legs 는 다리 id 목록: {raw!r}")
        legs = tuple(cast("list[object] | tuple[object, ...]", raw))
        if not legs or any(not isinstance(leg, str) or not leg for leg in legs):
            raise ValueError(f"legs 가 비었거나 id 가 아니다: {legs!r}")
        if len(set(legs)) != len(legs):
            raise ValueError(f"legs 에 겹친 다리: {legs!r}")
        object.__setattr__(self, "legs", cast("tuple[str, ...]", legs))
        _whole_hours("hours", self.hours)
        _whole_hours("min_stops", self.min_stops)
        frac = cast("object", self.stop_frac)
        if not isinstance(frac, Decimal) or not frac.is_finite() or not 0 < frac <= 1:
            raise ValueError(f"stop_frac 는 0 초과 1 이하의 수: {frac!r}")


@dataclass(frozen=True, slots=True)
class ClusterExit:
    """무리 단위 청산 선언 — 같은 결정 봉에 든 이 다리 매매들을 한 무리로 보고 함께 닫는다 (T1275).

    같은 결정 봉(진입 축 봉)에 실제로 든 이 다리 매매가 `min_members` 건 이상이면 한 무리다.
    결정 봉 마감 뒤 `timeframe` 봉 끝마다(`check_bars` 번) 무리 값(열린 매매 평가 몫 + 닫힌
    매매 확정 몫 · 진입 때 총자본 대비)을 보고, 무리 위험(든 크기 ÷ 자리 x 셋업 손절 거리)의
    `-loss_frac` 배 이하로 처음 내려가면 무리의 열린 매매를 모두 닫는다(무리마다 한 번).
    판정은 결정 층 `cluster_exit`, 무리를 묶고 값을 모으는 일은 펀드 책(판을 건넌다)이 한다.

    Attributes:
        min_members: 무리로 보는 든 매매 수 하한(2 이상).
        loss_frac: 닫는 문턱 — 무리 위험의 배수(0 초과).
        timeframe: 결정 봉을 묶고 점검하는 축 — 그 다리의 진입 축과 같아야 한다(다리를
            만들 때 본다).
        check_bars: 결정 봉 마감 뒤 점검하는 봉 수(1 이상).

    Raises:
        ValueError: 값이 범위 밖이거나 모양이 틀린 경우 — 조용히 끄지 않는다(절대 규칙 #8).

    Note:
        `timeframe` 은 글로 들어와도 `Timeframe` 으로 바꾼다(`BandExitAfterR.timeframe` 과
        같은 까닭 · 펀드 재현의 `--set` 이 YAML 사전으로 선언 형을 바로 짓는다).
    """

    min_members: int
    loss_frac: Decimal
    timeframe: Timeframe
    check_bars: int

    def __post_init__(self) -> None:
        """값이 무리 청산 규칙으로서 말이 되는지."""
        object.__setattr__(self, "timeframe", Timeframe(self.timeframe))
        if type(self.min_members) is not int or self.min_members < 2:
            raise ValueError(f"min_members 는 2 이상의 정수: {self.min_members!r}")
        _whole_hours("check_bars", self.check_bars)
        frac = cast("object", self.loss_frac)
        if not isinstance(frac, Decimal) or not frac.is_finite() or frac <= 0:
            raise ValueError(f"loss_frac 는 0 보다 큰 수: {frac!r}")


SHADOW_BRAKE_MODES = frozenset({"both", "log"})
"""그림자 브레이크 꼴(T1275) — `both` = 브레이크가 그림자 낙폭을 본다 · `log` = 셈 · 기록만."""


@dataclass(frozen=True, slots=True)
class OpenRiskCap:
    """열린 위험 합 상한 선언 — 새 진입 위험 + 열린 위험 합이 상한을 넘으면 새 진입을 줄인다(T1275).

    위험 = 허용 크기 ÷ 자리 x 손절 거리 %(계좌 %). 열린 매매는 그 진입 때 자리 예산 x 자리 수 ÷ 지금
    총자본으로 환산한다. 줄인 비 k = (상한 - 열린 합) ÷ 새 진입 위험(0 ~ 1) · 0 이하면 안 든다 ·
    최소 진입 하한은 없다. 판정은 결정 층 `open_risk_room`.

    Attributes:
        cap_pct: 위험 합 상한(계좌 %).
        shadow_brake: 그림자 브레이크 꼴(`SHADOW_BRAKE_MODES`) — 이 상한이 줄여 든 매매가 닫힐 때
            펀드 브레이크가 보는 장부에 "안 줄였다면" 의 손익을 곱셈 꼴로 적는다. None = 그림자 없음
            (지금 브레이크). 따로 켤 수 없다(줄인 매매가 있어야 그림자가 있다).

    Raises:
        ValueError: 값이 범위 밖이거나 모르는 꼴인 경우 — 조용히 끄지 않는다(절대 규칙 #8).
    """

    cap_pct: Decimal
    shadow_brake: str | None = None

    def __post_init__(self) -> None:
        """값이 상한으로서 말이 되는지."""
        cap = cast("object", self.cap_pct)
        if not isinstance(cap, Decimal) or not cap.is_finite() or cap <= 0:
            raise ValueError(f"cap_pct 는 0 보다 큰 수: {cap!r}")
        mode = cast("object", self.shadow_brake)
        if mode is not None and (not isinstance(mode, str) or mode not in SHADOW_BRAKE_MODES):
            raise ValueError(f"shadow_brake 는 {sorted(SHADOW_BRAKE_MODES)} 가운데 하나: {mode!r}")


@dataclass(frozen=True, slots=True)
class PeerOpenCap:
    """**다른 다리가 몰려 있으면** 이 다리는 새로 안 든다 — 짝 다리 보유가 `count` 이상 (512차 N4).

    511 · 512차: 일봉 채널 새 다리(DCH)의 신호 건당은 그 순간 열린 1H 돌파 롱이 0 · 1 · 2개면
    +11 · +10 · +16% 인데 4 · 5 · 6개면 -4 · -0.3 · -1.8% — 알트가 이미 한꺼번에 오른 뒤의 늦은
    돌파이고, 같은 방향 노출을 쌓아 급락 때 브레이크를 민다(509차). 4개 이상이면 건너뛰는 칸(N4)이
    이웃 2 · 3개와 함께 기준 대비 ✅ · 새 연구 기준 판 N4f.

    Attributes:
        leg: 짝 다리의 매매법 id(같은 묶음의 구성원) — 다리를 만들 때 귀속 키로 바꾼다.
        count: 짝 다리 보유가 이 값 **이상**이면 막는다(1 이상).

    Raises:
        ValueError: 값이 범위 밖인 경우.
    """

    leg: str
    count: int

    def __post_init__(self) -> None:
        """값이 문턱으로서 말이 되는지."""
        if not self.leg:
            raise ValueError("짝 다리 id 가 비었다")
        if self.count < 1:
            raise ValueError(f"짝 다리 보유 문턱은 1 이상: {self.count}")


@dataclass(frozen=True, slots=True)
class PeerOpenBoost:
    """**짝 다리(숏)가 열려 있으면** 이 다리 진입을 키운다 (T400 · 혼합 3.3 · 2026-10-07).

    짝 다리들 보유 합이 `min` 이상이면 x `mult`.

    T400 판 953 ~ 964(연구 엔진 · 문턱 다섯 · 씨앗 10): 돌파 롱 진입 앞서 삼각 숏 · MACD 숏이
    하나라도 열려 있으면 x1.5(BS15) — 연구 창 효율 26.87 → 36.64 · 창 밖 2020 ~ 21
    9.07 → 10.57 · 이웃(x1.25 · x2 · 숏 2+) 두 창 모두 ↑ · 숏이 판정 4 · 12시간 전에 열린 것만
    세도 효과 그대로(미래 참조 점검 · 판 963 · 964 · 열린 목록의 판정 뒤 줄 0건).
    까닭: 시장이 빠지는 중 혼자 뚫는 상대 강도 · 그때 열린 롱이 적어 키워도 같은 방향 위험이
    안 겹친다. ⚠️ 펀드 재현 매매로는 2022 ~ 24 에 숏 열림 돌파가 오히려 못했다.

    Attributes:
        legs: 짝 다리들의 매매법 id(같은 묶음의 구성원) — 다리를 만들 때 귀속 키로 바꾼다.
        min: 짝 다리들 보유(이 진입 **앞서** 연 것) 합이 이 값 **이상**이면 키운다(1 이상).
        mult: 키울 배수(0 초과).

    Raises:
        ValueError: 값이 범위 밖인 경우.
    """

    legs: tuple[str, ...]
    min: int
    mult: Decimal

    def __post_init__(self) -> None:
        """값이 배수로서 말이 되는지."""
        if not self.legs or any(not leg for leg in self.legs):
            raise ValueError("짝 다리 id 가 비었다")
        if self.min < 1:
            raise ValueError(f"짝 다리 보유 문턱은 1 이상: {self.min}")
        if self.mult <= 0:
            raise ValueError(f"키울 배수는 0 초과: {self.mult}")


@dataclass(frozen=True, slots=True)
class BreadthCap:
    """조건부 총 명목 상한 선언 — `min` 종목 이상이 같이 밴드를 뚫었을 때만 상한을 `cap` 으로.

    Attributes:
        min: 폭 문턱 — 최근 `bars` 개 마감 봉 안에 밴드 상단 밖에서 마감한 **종목 수**(자기 포함).
            177차: 핵심 6종 중 4.
        cap: 그때 쓸 총 명목 상한(자본 배수). 기본 상한(`notional_cap`)보다 **커야** 뜻이 있다.
        bars: 돌아볼 마감 봉 수(돌파봉 포함 · 177차 3).

    Raises:
        ValueError: 문턱이 1 미만 · 상한이 0 이하 · 봉 수가 1 미만인 경우.

    Note:
        176차: 폭 4~6 의 건당 EV 는 혼자 돌파의 3~20배인데, 바로 그 순간 상한 2x 가 차서 뒤쪽
        신호가 가장 많이 깎였다. 177~179차: 폭 ≥ 4 에만 3.0 을 쓰면 세 창 모두 연 ↑ · MDD 동일 ·
        청산 0 · 급락 주입 파산 0.07%.

        🔴 **통째로 푸는 것이 아니다** — 올린 상한도 상한이라 넘치면 줄여서 받는다. 상한을 없앤
        V2f 는 파산 1.7% 로 사용자가 거절했다(123·124차).
        🔴 **검사가 자료형에 붙어 있다** — 저장본 복원 경로도 같은 검사를 지난다
        (`DrawdownBrake` 와 같다).
        `cap` 이 기본 상한보다 큰지는 여기서 모른다(기본 상한은 플레이북 필드다) → 선언 파서가 본다.
    """

    min: int
    cap: Decimal
    bars: int = 3

    def __post_init__(self) -> None:
        """값이 조건부 상한으로서 말이 되는지."""
        if self.min < 1:
            raise ValueError(f"폭 문턱은 1 이상이다 — {self.min} 은 늘 참이라 조건이 아니다")
        if self.cap <= 0:
            raise ValueError(f"조건부 상한은 0 보다 커야 한다 — {self.cap}")
        if self.bars < 1:
            raise ValueError(f"돌아볼 봉 수는 1 이상이다 — {self.bars}")


@dataclass(frozen=True, slots=True)
class EntryRiskGuard:
    """진입 한 건의 **손절 폭 대 허용 크기** 검사 선언 — 넘으면 그 진입을 안 든다 (T1004).

    펀드 문이 허용 크기 S(명목 ÷ 자리 예산)를 정한 뒤, 손절 폭 d%(진입가 대비)가
    `100 ÷ S - maint_pct` 이상이면 막는다. 자리 예산을 증거금으로 본 청산 거리보다 손절이
    먼 진입 = 한 건이 자리 하나 몫을 통째로 잃을 수 있는 진입이다.

    Attributes:
        maint_pct: 유지 증거금 가정(% · 0 이상 100 미만). 검사식의 `100 ÷ S` 에서 뺀다.

    Raises:
        ValueError: 값이 범위 밖인 경우.

    Note:
        첫 진입에만 건다 — 더 싣기(추가)는 처음 실제 노출의 비율이라 따로 안 본다.
        판단식은 `decision.portfolio_rules.stop_past_slot_margin` 에 있다(여기는 선언 값만).
    """

    maint_pct: Decimal

    def __post_init__(self) -> None:
        """값이 유지 증거금 가정으로서 말이 되는지."""
        if not 0 <= self.maint_pct < 100:
            raise ValueError(f"유지 증거금 가정은 0 이상 100 미만(%): {self.maint_pct}")


@dataclass(frozen=True, slots=True)
class ClusterRiskCap:
    """같은 때 든 진입들의 **손절 기준 위험 합** 상한 선언 — 넘으면 뒤 진입을 줄인다 (T1004).

    한 진입의 위험 = 허용 크기 ÷ 자리 수 x 손절 폭 %(= 계좌 대비 %). 같은 다리에서 직전
    `window_minutes` 분 안에 든 진입들의 위험 합에 이 진입을 더해 `cap_pct` 를 넘으면, 이 진입이
    그 창의 `min_n` 번째 이상일 때만 남은 몫에 맞춰 줄인다(허용 하한보다 작으면 안 든다).

    Attributes:
        cap_pct: 위험 합 상한(계좌 % · 0 초과).
        min_n: 창 안에서 이 번째 진입부터 건다(1 이상). 앞의 `min_n - 1` 건은 안 건드린다.
        window_minutes: 같은 때로 보는 창(분 · 1 ~ 1440).

    Raises:
        ValueError: 값이 범위 밖인 경우.

    Note:
        진입만 센다 — 더 싣기(추가)는 안 센다. 센 것은 원장 기록(주문 낸 시각 · 그때 허용된
        크기 · 처음 손절)이라 재시작해도 어긋나지 않는다(`EntryLimit` 과 같다).
        판단식은 `decision.portfolio_rules.cluster_risk_room` 에 있다.
    """

    cap_pct: Decimal
    min_n: int = 3
    window_minutes: int = 30

    def __post_init__(self) -> None:
        """값이 위험 합 상한으로서 말이 되는지."""
        if self.cap_pct <= 0:
            raise ValueError(f"위험 합 상한은 0 보다 커야 한다(%): {self.cap_pct}")
        if self.min_n < 1:
            raise ValueError(f"거는 순번은 1 이상: {self.min_n}")
        if not 1 <= self.window_minutes <= 1440:
            raise ValueError(f"창은 1 ~ 1440분: {self.window_minutes}")


@dataclass(frozen=True, slots=True)
class WeakBarSkip:
    """신호 봉이 **작고 뚫은 자리 바로 위**면 그 진입을 건너뛰는 선언 (T1004).

    두 조건이 **다** 참일 때만 건너뛴다:

    - (고가 - 저가) ÷ ATR(`atr_period` · 직전 봉까지) < `range_atr`
    - (종가 ÷ 직전 `lookback` 봉 최고가 - 1) x 100 < `ext_pct`

    Attributes:
        range_atr: 봉 범위 문턱(ATR 배수 · 0 초과).
        ext_pct: 뚫은 자리 위 거리 문턱(% · 직전 최고가 대비).
        atr_period: ATR 봉 수(Wilder · 탐지기의 관통 깊이와 같은 ATR).
        lookback: 뚫은 자리를 재는 직전 봉 수(신호 봉 제외).

    Raises:
        ValueError: 값이 범위 밖인 경우.

    Note:
        값을 모르면(봉 부족 · ATR 0) 건너뛰지 않는다 — 판단 불가를 "약하다" 로 읽지 않는다.
    """

    range_atr: Decimal
    ext_pct: Decimal
    atr_period: int = 14
    lookback: int = 20

    def __post_init__(self) -> None:
        """값이 문턱으로서 말이 되는지."""
        if self.range_atr <= 0:
            raise ValueError(f"봉 범위 문턱은 0 보다 커야 한다(ATR 배수): {self.range_atr}")
        if self.atr_period < 1:
            raise ValueError(f"ATR 봉 수는 1 이상: {self.atr_period}")
        if self.lookback < 1:
            raise ValueError(f"돌아볼 봉 수는 1 이상: {self.lookback}")

    def measure(self, bars: Sequence[Candle]) -> tuple[Decimal, Decimal] | None:
        """신호 봉의 (범위 ÷ ATR, 뚫은 자리 위 거리 %) — 판정에 쓰는 두 값.

        Args:
            bars: 진입 축의 봉들(오래된 것 → 최근 · 마지막이 신호 봉). 조기 진입이면 마지막이
                그 시점까지의 부분 봉이다.

        Returns:
            (봉 범위 ÷ 직전 봉까지의 ATR, 종가가 직전 최고가 위로 나간 거리 %). 잴 수 없으면 None.
        """
        if len(bars) < max(self.lookback, self.atr_period + 1) + 1:
            return None
        spans = atr(
            [c.high for c in bars], [c.low for c in bars], [c.close for c in bars], self.atr_period
        )
        prior = spans[-2]
        last = bars[-1]
        top = max(c.high for c in bars[-1 - self.lookback : -1])
        if prior is None or prior <= 0 or top <= 0:
            return None
        return (last.high - last.low) / prior, (last.close / top - 1) * 100

    def weak(self, bars: Sequence[Candle]) -> bool | None:
        """닫힌 봉들(오래된 것 → 최근 · 마지막이 신호 봉)로 약한 봉인지 본다.

        Args:
            bars: 진입 축의 봉들. 조기 진입이면 마지막이 그 시점까지의 부분 봉이다.

        Returns:
            두 조건이 다 참이면 True · 하나라도 아니면 False · 잴 수 없으면 None.
        """
        got = self.measure(bars)
        if got is None:
            return None
        return got[0] < self.range_atr and got[1] < self.ext_pct


@dataclass(frozen=True, slots=True)
class Playbook:
    """매매법 하나의 선언.

    Attributes:
        playbook_id: 이름. 성과 귀속의 단위다.
        version: 버전. ⛔ 측정 전에 고정하고, 바꾸면 **새 후보**다.
        market_groups: 어느 갈래에서 도나.
        timeframe: 어느 시간축에서 도나.
        regimes: ⛔ 이 국면이 아니면 **안 돈다**.
        primary_family: 주력 계열.
        primary_flags: 주력으로 지명한 플래그 이름.
        supporting: 보조로 받을 계열.
        setups: 쓸 셋업 종류.
        conflicts: 주력과 반대되는 근거 처리.

    Note:
        🔴 **성과 귀속 단위는 `attribution`(= `id@version`) 이다.** 구성을 바꾸고
        같은 이름으로 두면 옛 성적과 새 성적이 한 줄에 섞인다 (§5.6.2).

        ⚠️ `primary_flags` 로 **이름을 지명**하는 이유는 계열이 굵기 때문이다.
        `LEVEL` 에는 박스·오더블록·VWAP·매물대가 다 들어 있어서 "계열이 주력"만으로는
        박스권 매매가 무엇을 보는지 정해지지 않는다.

        ⛔ 태그 축을 늘려 해결하지 않는다 — 플래그를 추가할 때마다 축을 다 맞춰야 하고,
        하나만 안 맞으면 조회에서 **조용히 빠진다** (절대 규칙 #8).
    """

    playbook_id: str
    version: str
    market_groups: tuple[MarketGroup, ...]
    timeframe: Timeframe
    regimes: tuple[PlaybookRegime, ...]
    primary_family: Family
    primary_flags: tuple[str, ...] = ()
    supporting: tuple[Family, ...] = ()
    setups: tuple[str, ...] = ()
    conflicts: tuple[ConflictRule, ...] = field(default_factory=tuple)
    trail_stops: bool = False
    """확정된 스윙 저점(롱)/고점(숏)을 따라 손절을 끌어올린다 (T32).

    🔴 추세를 "길게 먹는" 청산의 표준이다 — 목표가(측정 이동폭)는 천장일 뿐이고,
    실제 청산은 추세가 스윙 구조를 깨는 자리다. **상향만** 일어나므로 절대 규칙 #3
    과 정합하고, 새 지표가 없다 — 이미 있는 스윙 기계(`find_pivots`)를 쓴다.

    ⛔ 기본값 거짓 — 켜는 것은 표본을 바꾸므로 새 플레이북 버전이다 (§5.6.2).
    """
    needs_delta: bool = False
    """이 매매법이 **봉 델타(CVD)를 읽는가** (T28).

    참이면 세션이 델타 파일을 읽어 컨텍스트에 싣는다. 거짓이면 디스크를 건드리지도
    않는다 — 동결 버전은 한 걸음의 비용도 안 늘어난다 (§5.6.2).

    ⚠️ 이 값은 **선언일 뿐 판정이 아니다.** 실제 CVD 확인 여부는 셋업 룰의
    `cvd_confirm` 파라미터가 정한다. 둘을 나눈 이유: 플레이북은 "재료를 실어라",
    룰은 "그 재료로 무엇을 하라" 이기 때문이다.
    """
    venue_bars: int | None = None
    """다른 거래소 같은 종목 15 분봉(테이커 매수 포함)을 **이만큼** 실어라 (T973).

    주문 거래소 이력이 짧은 판정(1 년 문턱 등)용. 세션이 러너에서 받은 열을 컨텍스트
    `venue` 에 싣는다. 못 받았거나 늦으면 `venue` 가 None — 탐지기가 판정 불가로 센다(규칙 #8).
    ⛔ None 이면 동결이다 (§5.6.2) — 읽지도 받지도 않는다.
    """
    hold_while_trend: bool = False
    """**추세가 반대로 선언되기 전까지 보유한다** (T32 후보 D · 2026-08-22).

    전환 익절(캔들 패턴)·15m 트레일링 대신, 1h 주 추세가 포지션 방향과 **반대로
    선언될 때** 전량 청산한다. 횡보·판정전에서는 들고 간다 — 손절·목표·보유분
    조이기(`guard_holdings`)가 그동안 지킨다. T31 이 UP 지속을 70% 로 신뢰했으니
    그 신뢰를 진입이 아니라 보유에 쓴다. 측정 근거: 돌파 롱 11건이 일찍 끊겨 -2.43%.

    ⛔ 기본값 거짓 — 켜면 청산이 바뀌어 표본이 달라지므로 새 플레이북 버전이다.
    """
    guard_holdings: bool = False
    """국면이 보유 방향과 반대로 뒤집히면 **보유분 손절을 본절로 조인다** (T26 B).

    🔴 사용자 확정 2026-08-22 — 선택지 A(방치)/B(조임)/C(즉시 청산) 중 **B**.
    리스크 감소 방향이라 절대 규칙 #3(하향 금지)과 충돌하지 않고, 국면 판정이
    늦어도 손해가 없다. 청산은 전환 익절(`_turning`)이 계속 맡는다 — 역할 분리.

    ⚠️ **이익이 왕복 비용을 넘었을 때만** 조인다. 손실 중에 본절로 올리면 손절선이
    현재가의 반대쪽에 서서 즉시 청산(C)이 되어 버린다 — 신호 반익이 겪은 그 병이다.

    ⛔ 기본값은 거짓이다 — 켜는 것은 표본을 바꾸므로 **새 플레이북 버전**이다 (§5.6.2).
    """
    hold_level: bool = False
    """돌파 매매를 **뚫린 레벨이 다시 깨지기 전까지** 들고 간다 (T44 후보 B).

    전환 익절(15m 반대색 3연속)이 목표의 1/3 에서 끊는다 — 실측 건당 +0.28% vs 목표
    +0.60%. 켜면 `hold_level` 이 있는 매매(돌파)는 캔들 색을 안 보고, 진입 TF 몸통 중심이
    그 레벨을 다시 잃을 때 나온다 (손절과 같은 자). 레벨이 없는 매매(박스 왕복)는 그대로다.

    ⛔ 기본값 거짓 — 켜면 청산이 바뀌어 표본이 달라지므로 새 플레이북 버전이다.
    """
    ratchet_boxes: bool = False
    """진입 위에 **새 박스**가 서면 손절을 그 박스 하단으로 올린다 (T44 후보 C).

    사용자 흐름 ⑫ *"새 박스로 기준 이동"* 의 청산 쪽 구현. 상향만 일어난다 (절대 규칙 #3).
    `hold_level` 과 같이 켜는 것이 후보 C 다 — 따로 켜도 돌지만 후보로 안 잰다.

    ⛔ 기본값 거짓 — 새 플레이북 버전이다.
    """
    risk_pct: Decimal | None = None
    """건당 리스크 (자본 대비 · "0.01" = 1%) — 세션 T49 사이징 배선 (T66-e).

    있으면 배율을 건마다 `min(risk/손절거리, 판의 배율)` 로 도출한다 — 손절이 먼
    자리는 작게, 가까운 자리는 크게(상한은 판 배율). 캐리의 측정(risk 1%)과 라이브
    사이징을 같게 만드는 다리다. ⛔ None 이면 원장 고정 배율 그대로다 (동결 · §5.6.2).
    """
    trail_pad_atr: Decimal | None = None
    """스윙 트레일링(`trail_stops`)의 여유 — 손절 = 스윙 저점 - 이 값 x ATR(14 · 직전 봉).

    T279 28차 C2. None 이면 스윙 저점 그대로(T32 동결 동작). 연구 엔진 `trail_pad_atr` 과
    같은 식이며, 28차 사다리에서 0.2~0.5 는 현행(SMA20 청산)보다 나빴고 1.0~1.5 에 무릎이
    있었다. ⛔ 값이 있으면 새 플레이북 버전이다.
    """
    trail_lookback: int | None = None
    """스윙 트레일링이 보는 봉 수 — 마지막 N 봉 안의 확정 스윙 중 **가장 낮은** 저점(롱).

    T279 28차 C2. None 이면 가장 최근 스윙 하나(T32 동결 동작). 연구 엔진
    `confirmed_swing_low(i, 10)` 과 같게 하려면 10.
    """
    trail_ma: int | None = None
    """손절을 **이동평균(SMA N)** 을 따라 끌어올린다 (T58 B-3 · 추세 추종형 전용).

    close > SMA 추세필터의 청산이다 — 목표가는 사실상 없고(먼 천장), 실제 청산은 SMA 가
    받쳐 주던 자리를 잃는 것이다. 세션이 봉마다 진입 TF 의 SMA(N) 를 재서 손절을 그 위로
    **상향만** 올린다(절대 규칙 #3). 현재가를 넘는 SMA 는 버린다(즉시 청산 방지).

    ⛔ None 이면 아무 일도 안 한다(동결). 값이 있으면 새 플레이북 버전이다 (§5.6.2).
    """
    adx_exit_long: int | None = None
    """롱 보유 중 진입 TF ADX(14)가 이 값 **이하**로 마감하면 전량 익절한다 (0.7.0 · T62).

    T62 갭 분해의 발견: 격자(scripts/research/trend_grid.py)의 무상태 노출은 "ADX 약화 즉시
    청산" 매매를 재고 있었고, 그것이 SMA 트레일 단독(라이브 충실)을 전 구간·OOS 에서
    압도했다 (Gate +1912% vs +313% · MDD 40 vs 77). 이 필드가 그 청산을 세션에 넣는다.

    ⚠️ **진입 문턱보다 4 낮게 둔다** (히스테리시스 · hyst4). 문턱을 진입과 같이 두면
    거래소 간 종가 1.6bp 차가 ADX 평활을 타고 신호를 가르는 knife-edge 가 된다
    (실측: Gate↔Binance 격차 67%→13%). 검증: 두 거래소 OOS 5창 중 4승 (T62).

    ⛔ None 이면 아무 일도 안 한다(동결). 값이 있으면 새 플레이북 버전이다 (§5.6.2).
    """
    funding_cap: Decimal | None = None
    """8h 펀딩 요율이 이 값을 넘으면 **신규 롱 보류**, -이 값 밑이면 **신규 숏 보류** (0.8.1).

    극단 펀딩 = 보유 비용 최고점이자 쏠림의 단기 꼭짓점 근처다. 격자 검증(2026-08-25):
    0.0005(0.05%/8h)에서 두 거래소 **전 창 무해** +74%p(G)/+38%p(B). 보유분은 안 건드린다
    — 진입 게이트지 청산 규칙이 아니다. 요율은 러너가 주입한다 (`Session.recent_funding`).

    ⛔ None 이면 동결. 값을 넣는 것은 판정 변경 = 새 플레이북 버전이다 (§5.6.2).
    """
    maker_exit_bars: int = 0
    """신호 청산을 **지정가로 걸고 기다릴 판정 봉 수** (T126 · 1.1.0). 0 이면 시장가.

    ADX 약화·레짐 이탈로 나갈 때 시장가로 던지면 테이커 0.09% 를 문다. 지정가로 걸면
    메이커 0.02% 다 — **왕복 비용의 큰 조각**이고 신호 청산은 4.6년에 ~440건이다.

    실측 (BN 6종 · 3x · 겹치지 않는 1년 창 8칸): **2봉 +0.1% 가 8/8** ·
    창별 중앙 +3.06%p · 최악 칸도 +0.46%p. 전 기간 BN +1,187→+1,318% (Calmar
    2.94→3.16) · Gate +1,634→+1,736% (3.21→3.43).

    🔴 **이득의 정체는 가격 개선이 아니라 수수료다.** 15m 경로로 해상하면 오프셋을
    키워도 이득이 안 늘고(+67 → +76 → +68%p) 미체결만 는다 — T109 가 *"+23% 중
    2/3 가 체결 모형 의존"* 이라 경고한 그 부분은 4h 해상도의 선물이었다 (T125).
    남은 기제가 수수료라서 **조작할 다이얼이 없다** = 더 믿을 만하다.

    ⚠️ 만료되면 **반드시 시장가로 마무리한다.** 기다리는 동안 거래소측 조건부
    손절은 그대로 걸려 있으므로 무방비 구간은 아니다.
    ⛔ 값을 바꾸면 실현 경로가 바뀐다 = 새 플레이북 버전 (§5.6.2).
    """
    maker_exit_offset: Decimal = Decimal(0)
    """청산 지정가를 현재가보다 **유리한 쪽으로 물리는 폭** (롱은 위 · 숏은 아래).

    0 이면 현재가에 건다 (7/8 · 미체결이 훨씬 적다). 0.001 = 0.1% 가 승자다 (8/8).
    ⚠️ 크게 물릴수록 미체결이 급증한다 — 15m 경로에서 0.0%/0.1%/0.2% 의 늦은
    시장가가 10 / 90 / 172 건이었다. 그 대가는 위 실측치에 **이미 반영돼 있다**.
    """
    relever: bool = False
    """리밸런싱 봉마다 **보유 계약을 지금 자본의 목표 노출로 되맞춘다** (0.8.0).

    🔴 **2026-08-30 (T134) — 이 설정을 재검토해야 한다.** 아래 +2,465% 는 청산·펀딩·
    인트라바 손절이 없는 **격자 노출 모형**이다. 정직 엔진으로 재니 반대가 나왔다:
    BN +1,187%/MDD 25.4% → **+336%/71.9%** · Gate +1,634%/27.0% → **+787%/65.0%**.
    전문과 선택지는 `docs/planning/tasks/T134_relever_gap.md`.

    격자 백테스트(+2,465%)는 봉마다 자본의 3x 로 노출을 되맞추는 셈인데, 라이브는
    진입 때 계약 고정(설계 B)이라 같은 신호로 +1,309% 상당 — **자기 백테스트의 절반
    구조**였다 (2026-08-25 고정계약 모형 실측). 이 플래그가 그 갭을 닫는다: 늘어난
    자본만큼 계약을 더 사고(이익이 일한다 = 복리), 줄어든 자본만큼 덜어낸다(낙폭 완충).

    ⚠️ 목표 자본 = 원장 예산 + **거래소 미실현** — 집행 계층의 사실 대조이며
    `_usable_equity` 의 spare margin 과 같은 선례다. 판정(진입·청산)은 안 건드린다.
    ⛔ 기본값 거짓 — 켜면 실현 경로가 바뀌므로 새 플레이북 버전이다 (§5.6.2).
    """
    relever_grow: bool = True
    """되맞춤의 **늘리는 쪽**을 켤지 (T136 · 2026-08-30).

    🔴 재레버를 반으로 쪼개 재 보니 **도입 명분이었던 쪽이 해로운 쪽**이었다.
    (겹치지 않는 1년 창 8칸 · 정직 엔진 · 3x · `relever` 를 끈 것 대비)

    | 반쪽 | 8칸 승 | BN Calmar | Gate Calmar | BN MDD |
    |---|---|---|---|---|
    | 둘 다 (현행) | 2/8 | 2.94 → **0.53** | 3.21 → **0.94** | 25.4 → 71.9% |
    | **늘림만** | **0/8** | 2.94 → **0.29** | 3.21 → 3.26 | 25.4 → **92.4%** |
    | 줄임만 | 3/8 | 2.94 → **2.98** | 3.21 → **3.26** | 25.4 → **25.0%** |

    **늘림**은 이기는 동안 계약을 더 사는데, 사는 자리가 고점이고 SMA 트레일 손절은
    한참 아래다 — 되돌림이 오면 **커진 계약 + 올라간 평단**으로 맞는다.
    **줄임**은 무해하고 MDD 를 오히려 조금 깎는다 (리스크 감소 행동 · 규칙 #8-1 정합).

    ⚠️ Gate 의 "늘림만 +46,928%" 는 전 기간 복리 경로의 산물이다 — **창별로는 0/8**
    이고, 이것이 §5.6.2 가 경고한 *"전 기간 수치 vs 창별"* 함정의 교과서적 사례다.

    ⛔ 기본값 참 = 0.8.0 동작 그대로. 거짓으로 바꾸면 실현 경로가 바뀐다 =
      **새 플레이북 버전**이다. 근거 전문은 `docs/planning/tasks/T134_relever_gap.md`.
    """
    relever_band: Decimal = Decimal("0.05")
    """재레버 무시 폭 — |목표-현재| 가 현재 계약의 이 비율 미만이면 두다 (T63 ① 승격).

    잔차름을 고치는 수수료·슬리피지가 이득보다 크다. 0.8.0 검증은 ±5% 로 돌았다.
    ⛔ 값을 바꾸면 실현 경로가 바뀐다 = 새 플레이북 버전 (§5.6.2).
    """
    adx_exit_above_long: int | None = None
    """롱 보유 중 판정 TF ADX(14)가 이 값 **이상** 마감하면 전량 나간다 (T66-e · 본대 인계).

    캐리의 청산이자 0.8.1 의 진입이다 — 같은 종목·같은 방향이라 "캐리의 끝이 본대의
    시작"이 된다 (방식 B: 세션 분리 · 캐리 판이 나가고 본대 판이 자기 규칙대로 진입).
    백테스트는 이 마찰(왕복 1회)을 테이커 청산으로 보수 기록했으므로 측정치가 유효하다.

    ⚠️ `adx_exit_long`(이하 = 약화 청산)과 방향이 반대다 — 캐리는 추세가 **강해지면**
    본대에 넘기려 나간다. ⛔ None 이면 동결이다 (§5.6.2).
    """
    bundle: tuple[str, ...] = ()
    """묶음 선언 (T68) — 비어 있지 않으면 이 항목은 **바로가기**다: 판을 띄울 때
    여기 적힌 플레이북들로 펼쳐져 한 세션에 함께 돈다 (`Session.playbooks`).

    추세 0.8.1 + 현금캐리 0.3.0 처럼 **레짐이 상호배타**인 보완재를 한 선택지로 묶는
    용도다. 청산·사이징·귀속은 전부 구성원 플레이북의 것을 쓴다 (`_book_of` 배분) —
    묶음 항목 자체는 세션에 들어가지 않는다.
    """
    split_legs: bool = False
    """묶음의 구성원을 **다리**로 나눠 굴린다 (T291 · 이종 합성 매매법). `bundle` 이 있어야 한다.

    기본(False)은 지금까지의 묶음이다 — 구성원이 펀드의 자리·총 명목 상한을 **함께** 쓴다(레짐이
    상호배타라 겹치지 않는 추세+캐리). 켜면 구성원마다:

    - **자기 문**: 자리·연속 손절 정지·총 명목 상한·낙폭 브레이크·조건부 상한을 구성원
      선언에서 읽는다.
      다리끼리 자리와 상한을 나눠 쓰지 않는다(측정한 그대로 — 다리마다 자리 6).
    - **자기 종목**: `config/baskets.yml by_playbook[구성원 id]` 와 펀드 종목의 교집합에서만
      진입한다.
      그 종목의 세션에는 그 종목을 가진 다리만 실린다.
    - **자기 배율**: 구성원 선언의 `leverage` 가 그 다리의 거래소(격리) 배율이고 `leg_exposure` 가
      진입의 노출이다(없으면 `leverage`). 세션 배율은 그 종목에 실린 다리들의 `leverage` 최댓값이다.

    ⚠️ Gate 무기한은 종목당 포지션이 하나다 — 같은 종목에서 두 다리가 겹치면 **먼저 든 쪽이 자리를
    가진다**(같은 봉이면 묶음에 먼저 적힌 다리). 측정도 같은 제약으로 잰다.
    예외는 `share_same_side` 를 켠 다리끼리다(T320 — 같은 방향이면 한 포지션을 몫으로 나눠 쓴다).
    """
    share_same_side: bool = False
    """같은 종목 · **같은 방향**이면 다른 다리와 한 포지션을 **몫으로 나눠 쓴다** (T320 · 513차).

    Gate 무기한은 종목당 포지션이 하나라 지금까지는 먼저 든 다리가 종목을 가졌다. 켜진 다리끼리는
    같은 방향일 때 둘 다 든다 — 거래소 포지션은 하나이고 장부가 다리별 몫
    (`TradeRecord.contracts`)으로 나눈다. **양쪽 다리 모두** 켜져 있어야 겹친다. 같은 다리는
    한 종목에 하나 · 반대 방향은 여전히 막는다.

    ⚠️ 잰 것만 켠다 — 513차: 일봉 채널 새 다리 ↔ 1H 돌파 롱은 켬(새 연구 기준 판 N4f) · MACD 롱은
    겹치면 뒤 창 점수 -50 이라 끔. 연구 짝 = `t296_wave62.run(same_side_grps=…)`.
    ⛔ 러너가 몫 단위 주문(T320 P3)을 갖추기 전에는 실계좌 매매법에서 켜지 않는다.
    """
    yield_to: tuple[str, ...] = ()
    """이 다리가 들고 있는 종목에 **여기 적힌 다리**의 새 진입 후보가 오면, 그 걸음에 이 다리 보유를
    시장가로 닫고 자리를 내준다(양보 · T1045 · 연구 `xrows` 표식 R = `t296_wave62` `yield_grps`).

    Gate 무기한은 종목당 한 방향 포지션 하나라(반대 방향은 상쇄 · 같은 방향은 합쳐짐) 두 다리가 한
    종목에 같이 들 수 없다 — 닫고 나서 연다(러너는 닫기를 먼저 옮긴다 · T852 S1). 양보는 받는 다리의
    규칙 문(`entry_hold`) · 진입 범위 · 진입 끔 · 판 스위치가 다 열렸을 때만 한다 — 펀드 문(자리 ·
    증거금)에 막히면 닫기만 하고 못 들 수 있다(`yield:wasted` 로 센다). 비면 동결이다(§5.6.2).
    """
    entry_announcement: AnnouncementEntry | None = None
    """거래소 공지 사건으로 드는 다리(T1045) — 사건은 러너 · 재현이 넣는다(`Session.announcements`).

    종목은 분기 목록이 아니라 **사건이 정한다** — 우주 점검이 사건 종목을 이 다리 범위에 넣어 판을
    띄운다(`AnnouncementEntry.active_hours`). 🔴 사건 표를 모르면(작업이 멈춤 · 처음 받기 전) 그
    판은 사건을 못 받아 이 다리 새 진입이 없다(규칙 #8-1). ⛔ 선언이 None 이면 동결이다(§5.6.2).
    """
    drawdown_isolated: bool = False
    """다리로 돌 때 이 매매법의 손익을 **펀드 낙폭 브레이크에서 뺀다** (418 · 419 · 420차).

    옆 다리(MACD 롱) 손실이 펀드 낙폭을 키워 본 다리(돌파 롱 x0.5 · MACD 숏 x0.25)를 깎던
    통로를 끊는다 — 펀드는 이 다리 실현 손익을 뺀 "본 다리 원장"(`Coordinator.core`)의 낙폭으로
    브레이크를 건다. 실제 잔고 · MDD 에는 그대로 들어간다.
    연구 짝 = `t296_wave62.run(brake_excl=…)`.
    """
    legs_revision: int | None = None
    """다리 개정 번호 (411차).

    돌던 펀드의 저장본 다리가 이 번호보다 낮으면 되살릴 때 **계좌 층 값**(상한 · 브레이크 ·
    낙폭 멈춤 · 폭 · 배율)을 선언에서 다시 읽는다(`legs.refresh_legs`). 종목 · 귀속 키는
    저장본 그대로다. 🔴 다리 값을 돌던 펀드에 넣고 싶을 때만 올린다 — 저장본이 이기는
    원칙의 명시적 예외다. ⛔ None 이면 동결(0 과 같다)이다.
    """
    universe: str | None = None
    """분기 종목 우주 프로필(`config/universe.yml` `profiles` 이름 · T758).

    있으면 펀드 종목 · 다리 범위를 바구니(`baskets.yml`) 대신 그 분기 스냅샷
    (`universe_snapshots`)에서 받고 분기마다 바꾼다. None 이면 지금까지의 고정 바구니다.
    """
    engine: str | None = None
    """이 다리를 돌리는 **외부 엔진** 이름 (`orchestration.leg_engines` · entry point
    `updown.leg_engines`).

    None(기본)이면 지금까지처럼 세션(`Session` + 탐지기)이 돈다. 있으면 묶음의 이 다리는 세션 대신
    그 엔진이 자기 러너로 돈다 — 하루 한 번 걷고 한 포지션 안에 몫을 여럿 두는 다리처럼 세션 꼴에
    안 맞는 매매법을 위한 길이다. 그때 `setups` 는 비워 둔다(탐지기가 없다).
    """
    engine_settings: Mapping[str, object] | None = None
    """외부 엔진에 넘길 값(`LegEngineContext.settings`) — 플랫폼은 뜻을 모르고 그대로 건넨다.

    None 이면 빈 사전(엔진 기본값). 엔진이 모르는 키를 거르는 것은 엔진 몫이다.
    """
    superseded_by: str | None = None
    """이 매매법을 **대체하는** 매매법 id (T332 · 2026-09-30).

    돌던 펀드가 이 매매법이면 되살릴 때(리더 기동 뒤 · 마감 밖 창에서) 그 매매법으로 **자동
    전환**한다 — 화면에서 사람이 바꾸던 것(`PUT /rebalancer/{fund}/playbook`)과 같은 길이다.
    사용자(2026-09-30): *"매매법 이름 그냥 내가 펀드에서 안 바꿔도 되게 · 지금 기준 매매법을 대체"*.
    귀속(id@version)은 그대로 남는다 — 옛 선언을 지우지 않고 이 한 줄만 붙인다.
    """
    leg_slots: int | None = None
    """다리 자기 동시 보유 상한. None 이면 `slots`.

    `slots` 는 멤버 예산(총자본 ÷ 자리)을 정하므로 묶음과 같아야 한다. 예산은 그대로 두고 그 다리의
    동시 보유 수만 달리 잰 측정을 옮길 때 쓴다.
    """
    leg_exposure: Decimal | None = None
    """다리로 돌 때 이 매매법 진입의 **노출**(명목 ÷ 자리 예산 · T291). None 이면 `leverage`.

    거래소(격리) 배율과 노출을 따로 적는 이유: 노출 2x 를 격리 2x 로 들면 자리 6개가 계좌 증거금을
    전부 써서 다른 다리의 주문이 증거금 부족으로 거절된다(T290 증거금 모형: 2x 에서 60건 건너뜀 ·
    3x 에서 0건). `split_legs` 묶음의 구성원일 때만 읽힌다 — 단독으로 돌면 안 쓰인다.
    """
    entry_ref_ma_gate: int | None = None
    """기준 종목(BTC) 4h 종가가 자기 SMA(N) 위일 때만 **신규 진입** (T66-e F1 · 0.3.0).

    진단 실측: BTC 가 SMA200 아래면 알트 현금위 드리프트가 일제히 죽는다 (ETH -0.013 ·
    DOGE -0.132%/4h). 검증: ETH 캐리 +91→+109 · MDD 13.6→9.1, 홀드아웃 양쪽·연도 통과.
    청산은 안 건드린다 — 보유분은 자기 규칙(레짐·인계·hard)이 지킨다.

    ⚠️ 기준 레짐은 러너가 주입한다 (`Session.ref_above`) — funding_cap 과 같은 선례로
    **None(모름)이면 게이트가 잠들어** 0.2.0 동작이 된다 (sealed 백테스트 포함 · 랩이
    측정 SSoT). ⛔ None 이면 동결이다 (§5.6.2).
    """
    ma_exit_below_long: int | None = None
    """롱 보유 중 판정 TF 종가가 SMA(N) 아래로 **마감**하면 전량 나간다 (T66-e · 레짐 소멸).

    캐리 구간의 정의([현금 & close>SMA200])가 사라진 것이다. 🔴 **마감 기준**이 측정
    의미론이다 — 인트라바 SMA 터치(trail_ma 로 표현되는 0.3.0 변형)는 ETH -16%p 로
    기각됐다 (T66 §4j). ⛔ None 이면 동결이다 (§5.6.2).
    """
    ma_exit_above_short: int | None = None
    """숏 거울상 — 숏 보유 중 판정 TF 종가가 SMA(N) **위로 마감**하면 전량 나간다 (T290).

    닫힌 삼각수렴 하방 이탈 숏(`private_strategy`)의 청산이다. 고정 목표가를 쓰는 판은 전부 졌고
    (T279 200·202차) 살아남은 것은 이 느슨한 청산뿐이다(207·211차). 마감 기준인 이유는 위와 같다.

    ⛔ None 이면 동결이다 (§5.6.2) — 기존 매매법은 한 글자도 다르게 돌지 않는다.
    """
    high_exit_short: int | None = None
    """숏 보유 중 판정 TF 종가가 **직전 M 봉 고가 위로 마감**하면 전량 나간다.

    T783 · 연구 `texit=hi:M`(T446 걷기 규약): 걷기 봉 = 진입 뒤에 마감하는 판정 TF 봉 ·
    직전 M 봉이 모두 걷기 봉일 때부터 본다 · 손절이 먼저. `ma_exit_above_short` 와 같이
    두면 먼저 닿는 쪽이 이긴다(연구 변형은 SMA 청산을 이것으로 **바꾼다** — 선언에서
    `ma_exit_above_short` 를 빼고 `max_hold_bars: 240`). ⛔ None 이면 동결이다 (§5.6.2).
    """
    entry_off: bool = False
    """참이면 이 다리는 **새로 들지 않는다** — 열린 포지션의 청산 · 손절 · 손절 상향은 그대로.

    묶음 · 펀드 다리 목록을 바꾸지 않고 다리 하나의 신규 진입만 끄는 스위치다(분기 우주의
    `entry_legs` 와 같은 길 · 세션 `_enter` 에서 거르고 `entry_off_blocked` 로 센다). 펀드 다리
    목록에서 빼면 종목 판을 다시 띄워야 해서 그 사이 다른 다리 진입까지 멈춘다 — 그 대신 쓴다.
    거짓(기본)이면 지금까지와 한 글자도 다르지 않다.
    """
    breakeven_after_r: Decimal | None = None
    """처음 손절 거리의 R 배만큼 유리하게 간 판정 TF 봉이 **마감한 뒤** 손절을 진입가로 옮긴다.

    걷기 봉(진입 뒤에 마감한 판정 TF 봉) 가운데 저가(숏) · 고가(롱)가
    "진입가 -/+ R x 처음 손절 거리" 에 닿은 봉이 있으면, 그 뒤 판정에서 손절 = 진입가.
    한 번만 · 유리한 쪽으로만(규칙 #3) · 현재가를 넘지 않을 때만. R 의 기준은
    `TradeRecord.initial_stop`(없으면 지금 손절 — 진입 뒤 손절을 옮기는 규칙이 없는 다리 전용).
    ⛔ None 이면 동결이다 (§5.6.2).
    """
    take_profit_r: Decimal | None = None
    """처음 손절 거리의 R 배 자리에 **전량 익절 목표**를 건다(T1162 ⑬ 5R · ⑭ 8R).

    진입할 때 목표가 = 진입가 x (1 -/+ R x 손절 %)
    (손절 % = 셋업의 (손절 - 계획 진입) ÷ 계획 진입 · 결정 층 `r_multiple_target`) ·
    셋업이 낸 목표(형식 목표 포함)를 대신한다. 체결 = 세션 목표 판정(같은 봉이면 손절 먼저 ·
    지난 판단 뒤 봉 전부) + 러너의 reduce-only 지정가. 연구 엔진 T1146 ㉮ `texit=...+tp:R` ·
    T1143 보험 익절과 같은 식. ⛔ None 이면 동결이다 (§5.6.2).
    """
    trail_exit_pct_long: Decimal | None = None
    """롱 보유 중 판정 TF 종가가 **보유 뒤 최고가 대비 X% 아래로 마감**하면 전량 나간다.

    683차 R15 후보 · 세션 재현용. 최고가 = 진입가와 진입 뒤 판정 TF 봉 고가의 최댓값(연구
    `fakebreak/exits.py` trail 정의 그대로). SMA 마감 청산과 같은 봉에 둘 다 맞으면 결과는
    같다(종가 청산). ⛔ None 이면 동결이다 (§5.6.2) — 실계좌 매매법은 이 키를 안 쓴다.
    """
    trail_exit_atr_long: AtrTrailExit | None = None
    """롱 보유 중 다른 축 종가가 진입 뒤 최고 - k x ATR 아래로 마감하면 전량 나간다 (T973).

    모양은 `AtrTrailExit`.

    손절이 먼저다(같은 판정 걸음이면 손절). ⛔ None 이면 동결이다 (§5.6.2).
    """
    band_exit_after_r: BandExitAfterR | None = None
    """보유 중 이익이 처음 손절 거리의 R 배를 넘고 다른 축 %B 가 문턱 이상이면 전량 나간다 (T1275).

    모양은 `BandExitAfterR`. 진입 뒤 닫힌 그 축 봉마다 한 번 본다 · 신호 청산 길(그 걸음 종가 ·
    러너 시장가)로 나가고 기록 `note` 에 `band_exit` 를 남긴다. 손절 · 목표 · 시간 청산이 먼저다.
    롱 · 숏 모두 돈다(숏은 1 - %B). ⛔ None 이면 동결이다 (§5.6.2).
    """
    macd_exit_below_long: bool | None = None
    """롱 보유 중 판정 TF 의 MACD 선이 시그널 **아래에서 마감**하면 전량 나간다 (419 · 420차).

    MACD 3중 롱(`private_strategy`)의 청산 — `macd_exit_above_short` 의 거울이고 연구
    (`t296_wave202.gen_long` · `t296_wave92.exit_fn(+1)`)가 이 규칙으로 쟀다. ⛔ None 이면 동결이다.
    """
    macd_exit_above_short: bool | None = None
    """숏 보유 중 판정 TF 의 MACD 선이 시그널 **위에서 마감**하면 전량 나간다 (T302).

    4H MACD 3중 신호 숏(`private_strategy`)의 청산이다 — 연구(`t296_wave92.exit_fn` ·
    298~311차)가 이 규칙으로 쟀다. 진입이 "선이 시그널 아래로 교차" 이므로 처음
    위로 마감하는 봉이 곧 반대 교차다. 마감 기준인 이유는 `ma_exit_above_short` 와
    같다.

    ⛔ None 이면 동결이다 (§5.6.2).
    """
    entry_ref_return_band: RefReturnBand | None = None
    """기준 종목(BTC) 수익률이 이 띠 안일 때만 새로 들어간다 (T290 · 국면 문).

    `entry_ref_ma_gate` 의 형제다 — 값은 러너가 주입한다(`Session.ref_return`). 🔴 주입값이
    **None(모름)이면 진입을 보류한다**(형제와 반대 · 규칙 #8-1). 보유분은 안 건드린다.
    ⛔ 선언이 None 이면 동결이다 (§5.6.2).
    """
    entry_ref_surge_cap: RefSurgeCap | None = None
    """기준 종목(BTC)의 직전 `days` 일(UTC 일봉 종가) 수익률이 상한을 넘으면 새로 안 든다 (T304 #8).

    `entry_ref_return_band` 의 형제다 — 값은 러너가 주입한다(`Session.ref_surge`). 🔴 주입값이
    **None(모름)이면 진입을 보류한다**(규칙 #8-1). 보유분은 안 건드린다.
    ⛔ 선언이 None 이면 동결이다 (§5.6.2).
    """
    entry_ref_sma_down: RefSmaDown | None = None
    """기준 종목(BTC) 4H SMA 가 내려가는 중일 때만 새로 든다 (T304 #2 · MACD 3중 숏 다리).

    값은 러너가 주입한다(`Session.ref_sma_down`). 🔴 **None(모름)이면 진입을 보류한다**(규칙 #8-1).
    ⛔ 선언이 None 이면 동결이다 (§5.6.2).
    """
    early_entry: EarlyEntry | None = None
    """돌파 롱 **조기 진입**(T345 · P125B · 2026-10-01) — 진입 TF 봉이 닫히기 전 `minute` 분 시점에
    부분 봉으로 룰을 판정해 켜지면 그 시점 종가에 든다. 마감 때 룰을 못 채우면 마감 종가에 나간다.

    🔴 기본 None = 지금과 같다(§5.6.2 동결). 세션이 `price_frame` 봉으로 부분 봉을 합성한다 —
    `price_frame` 이 없으면 아무 일도 없다.
    """
    entry_ref_vol_pct: RefVolPct | None = None
    """기준 종목(BTC) 4H 실현변동성 백분위가 하한 이상일 때만 새로 든다 (T329 · 급락 되돌림 롱).

    값은 러너가 주입한다(`Session.ref_vol_pct`). 🔴 **None(모름)이면 진입을 보류한다**(규칙 #8-1).
    ⛔ 선언이 None 이면 동결이다 (§5.6.2).
    """
    entry_ref_dist_tilt: RefDistTilt | None = None
    """기준 종목(BTC) 일봉 SMA 거리가 정하는 **크기 배수** (T783 · P0) — 러너 주입
    (`Session.ref_dist_pct`) · 모름이면 1 배. ⛔ 선언이 None 이면 동결이다 (§5.6.2).
    """
    entry_ref_vol_off: RefVolOff | None = None
    """기준 종목(BTC) 일봉 변동성이 문턱 이상인 날 신규 진입을 하지 않는다 (T612 SV1 · 숏 보호) —
    러너 주입(`Session.ref_vol_sd_pct`) · 모르면 막지 않는다. ⛔ 선언이 None 이면 동결이다 (§5.6.2).
    """
    entry_ref_vol_rank: RefVolRank | None = None
    """기준 종목(BTC) 일봉 변동성 순위가 문턱 이상인 날 신규 진입을 하지 않는다 — 러너 주입
    (`Session.ref_vol_rank`). 🔴 모르면(None) 보류한다(규칙 #8-1).
    ⛔ 선언이 None 이면 동결이다 (§5.6.2).
    """
    entry_rel_lag: RelLag | None = None
    """그 종목이 기준 종목(BTC)보다 뒤처져 있을 때만 새로 든다 — 종목 쪽은 세션의 닫힌 일봉 ·
    기준 쪽은 러너 주입(`Session.ref_lag_ret`). 🔴 모르면(None) 보류한다(규칙 #8-1).
    ⛔ 선언이 None 이면 동결이다 (§5.6.2).
    """
    entry_washed: WashedRule | None = None
    """시장이 이미 씻겨 내려간 날 신규 진입을 하지 않는다 — 값은 러너가 주입한다
    (`Session.ref_washed_ret` · `market_breadth` · `market_lag_ret` · `recent_funding`).
    🔴 모르면(None) 보류한다(규칙 #8-1). ⛔ 선언이 None 이면 동결이다 (§5.6.2).
    """
    entry_event_window: EventWindow | None = None
    """예정된 큰 지표 발표의 앞뒤 창 안에서는 새로 들지 않는다 — 일정은 러너 주입
    (`Session.release_schedule`). 🔴 모르면(None) 보류한다(규칙 #8-1).
    ⛔ 선언이 None 이면 동결이다 (§5.6.2).
    """
    entry_ranked_breadth: RankedBreadthGate | None = None
    """거래대금 위 N 종목의 1H 이평 위 비율이 문턱 아래인 날 신규 진입을 쉰다(T1045) — 값은 러너
    주입(`Session.ranked_breadth`). 🔴 모르면 보류한다(규칙 #8-1).
    ⛔ 선언이 None 이면 동결이다 (§5.6.2).
    """
    trail_after_r: TrailAfterR | None = None
    """R 배만큼 유리하게 간 뒤부터 손절을 최근 봉의 끝으로 따라 옮긴다(`TrailAfterR`).

    값은 결정 층 `trail_after_r_stop` 이 정하고 세션은 그 값으로만 손절을 바꾼다. 유리한 쪽으로만
    (규칙 #3) · 현재가를 넘지 않을 때만. R 의 기준은 `TradeRecord.initial_stop`(없으면 지금 손절).
    ⛔ 선언이 None 이면 동결이다 (§5.6.2).
    """
    entry_ref_regime_tilt: RefRegimeTilt | None = None
    """기준 종목(BTC) 일봉 전고점 국면이 정하는 **크기 배수** (T436 · T557 · 혼합 4.3).

    문이 아니라 배수다 — 값은 러너가 주입한다(`Session.ref_pivot_s1` · `ref_pivot_s4`) ·
    모름이면 1 배(지금과 같음). ⛔ 선언이 None 이면 동결이다 (§5.6.2).
    """
    add_on: AddOn | None = None
    """불타기(T308) — 확인된 강한 돌파에 한 번 더. 세션은 판정만 기록한다.

    ⛔ 선언이 None 이면 동결이다 (§5.6.2)."""
    quiet_add: QuietAdd | None = None
    """조용한 반등에 더 싣기(T318 · 494차) — 진입 다음 봉이 거래량 없이 거꾸로 가면.

    불타기와 한 칸을 쓴다.

    ⛔ 선언이 None 이면 동결이다 (§5.6.2)."""
    open_bar_add: OpenBarAdd | None = None
    """다른 시장 개장 시각의 점검 봉으로 한 번 더 싣기(T1045) — 달력은 러너 주입
    (`Session.calendar`). 불타기와 한 칸을 쓴다 · 모르면 안 더한다(규칙 #8-1).

    ⛔ 선언이 None 이면 동결이다 (§5.6.2)."""
    market_lock: MarketLock | None = None
    """시장 상태가 처음 켜진 점검에 이익 중인 숏의 일부를 확정한다(T1060 · `MarketLock`) — 시장
    값(펀딩 순위 · 기준 1H 종가)은 러너 주입(`Session.market_lock_ranks` · `market_lock_ref`).
    원장은 잠그기 줄(`TradeRecord.locks`)에 적는다(반익 없는 매매법에만) · 모르면 안 판다.

    ⛔ 선언이 None 이면 동결이다 (§5.6.2)."""
    coin_locks: tuple[CoinLock, ...] = ()
    """그 숏 코인 상태로 남은 수량의 몫을 확정하는 잠그기들(T1060 · `CoinFundingLock` ·
    `CoinRsiLock`) — 같은 점검 시각에는 `market_lock` 다음 선언 차례 · 매매마다 저마다 한 번 · 몫 =
    그때 남은 수량의 몫. 코인 펀딩은 러너 주입(`Session.coin_funding`) · 가격 · RSI 는 판의 봉.

    ⛔ 비어 있으면 동결이다 (§5.6.2)."""
    new_high_tilt: NewHighTilt | None = None
    """전고점 크기 기울이기(446 · 447차) — 시장가 진입의 노출에 곱한다.

    ⛔ None 이면 동결이다 (§5.6.2)."""
    depth_tilt: DepthTilt | None = None
    """돌파 깊이 크기 기울이기(T307 · 468차) — 시장가 진입의 노출에 곱한다.

    ⛔ None 이면 동결이다 (§5.6.2)."""
    sma_tilts: tuple[SmaTilt, ...] = ()
    """상위 봉 이평 띠 크기(T359 · 혼합 3.1 Q4 · S2Z · T · M) — 진입 노출에 곱한다 · 0 = 건너뜀.

    ⛔ 비어 있으면 동결이다 (§5.6.2)."""
    bar_tilts: tuple[BarTilt, ...] = ()
    """닫힌 상위 봉 하나의 ATR% · 몸통 비율 띠 크기(T406 · CL0 · DB) — 진입 노출에 곱한다.

    0 이면 건너뜀.

    ⛔ 비어 있으면 동결이다 (§5.6.2)."""
    same_bar_rank: SameBarRank | None = None
    """같은 신호 봉 진입의 차례 = 앞 N 봉 수익 작은 종목부터(T1162 ⑥ · 러너 · 재현이 편다).

    ⛔ None 이면 동결이다 (§5.6.2) — 도착 차례(실계좌) · 씨앗 차례(재현) 그대로."""
    room_tilt: RoomTilt | None = None
    """숏이 최근 바닥 앵커드 VWAP 아래 띠를 깬 정도의 크기 기울임(T1162 ⑪) — 노출에 곱한다.

    ⛔ None 이면 동결이다 (§5.6.2)."""
    size_windows: DateWindows | None = None
    """날짜 창 크기(T389 · G2) — 신호봉 마감 날짜가 창 안이면 진입 노출에 곱한다.

    ⛔ None 이면 동결이다 (§5.6.2)."""
    fresh_close_hours: int | None = None
    """신호 TF 봉이 닫힌 뒤 이 시간 안의 걸음에서만 든다(T389 · 일봉 신호 A · T370).

    늦은 걸음에서 같은 신호로 드는 것(자리가 늦게 빈 경우 등)을 건너뛴다.

    ⛔ None 이면 동결이다 (§5.6.2)."""
    fresh_close_minutes: int | None = None
    """`fresh_close_hours` 의 분 단위 — 15 분 신호 TF 처럼 시간 단위가 너무 큰 축(T973).

    둘 다 있으면 분이 이긴다. ⛔ None 이면 동결이다 (§5.6.2)."""
    fresh_close_off: str | None = None
    """신선도 문을 **일부러 두지 않는다**는 선언 + 그 까닭(T1224) — 동작은 문 없음(None)과 같다.

    걷는 축보다 긴 신호 TF 로 판에 실릴 수 있는 다리는 `fresh_close_hours` ·
    `fresh_close_minutes` · 이 값 가운데 하나를 **반드시** 적는다(선언 로드 검사
    `stale_signal_gaps`). 세 칸이 다 비면 그 다리는 같은 신호 봉을 걸음마다 다시 판정해 늦게
    들거나 손절 뒤 다시 든다 — 그 사실을 사람이 알고 고른 것인지 선언만 보고는 가릴 수 없어서
    칸을 따로 둔다. 문 값과 같이 적으면 설정 오류다."""
    entry_limit: EntryLimit | None = None
    """다리의 신규 진입 수 상한(452차) — 펀드 문이 센다.

    펀드 다리 값이라 돌던 펀드엔 묶음 `legs_revision` 을 올려야 들어간다.

    ⛔ None 이면 동결이다 (§5.6.2)."""
    entry_peer_open_max: PeerOpenCap | None = None
    """짝 다리 보유가 문턱 이상이면 이 다리는 새로 안 든다(512차 N4) — 펀드 문이 센다.

    펀드 다리 값이라 돌던 펀드엔 묶음 `legs_revision` 을 올려야 들어간다.

    ⛔ None 이면 동결이다 (§5.6.2)."""
    entry_peer_open_boost: PeerOpenBoost | None = None
    """짝 다리(숏)가 이 진입 앞서 열려 있으면 진입을 키운다(T400 · 혼합 3.3) — 펀드 문이 센다.

    펀드 다리 값이라 돌던 펀드엔 묶음 `legs_revision` 을 올려야 들어간다.

    ⛔ None 이면 동결이다 (§5.6.2)."""
    entry_risk_guard: EntryRiskGuard | None = None
    """손절 폭이 허용 크기의 자리 증거금 청산 거리 이상이면 그 진입을 안 든다(T1004 · 펀드 문).

    펀드 다리 값이라 돌던 펀드엔 묶음 `legs_revision` 을 올려야 들어간다.

    ⛔ None 이면 동결이다 (§5.6.2)."""
    cluster_risk_cap: ClusterRiskCap | None = None
    """같은 때 든 진입들의 손절 기준 위험 합 상한(T1004) — 펀드 문이 뒤 진입을 줄인다.

    펀드 다리 값이라 돌던 펀드엔 묶음 `legs_revision` 을 올려야 들어간다.

    ⛔ None 이면 동결이다 (§5.6.2)."""
    episode_cap: EpisodeCap | None = None
    """사건 첫 신호 뒤 오래된 신호로는 안 든다(T1275) — 펀드 문이 신호 사슬(펀드 기억)로 가린다.

    펀드 다리 값이라 돌던 펀드엔 묶음 `legs_revision` 을 올려야 들어간다.

    ⛔ None 이면 동결이다 (§5.6.2)."""
    rest_after_peer_stops: PeerStopRest | None = None
    """지켜보는 다리들이 최근 손절을 몰아 냈으면 이 다리는 쉰다(T1275) — 펀드 문이 다른 다리의
    닫힌 기록(떼어진 판은 펀드 기억)을 센다.

    펀드 다리 값이라 돌던 펀드엔 묶음 `legs_revision` 을 올려야 들어간다.

    ⛔ None 이면 동결이다 (§5.6.2)."""
    open_risk_cap: OpenRiskCap | None = None
    """이 다리의 열린 위험 합 상한(T1275) — 펀드 문이 청산선 문 뒤에서 새 진입을 줄인다. 안의
    `shadow_brake` 는 펀드 브레이크(모든 다리)가 보는 장부를 바꾼다.

    펀드 다리 값이라 돌던 펀드엔 묶음 `legs_revision` 을 올려야 들어간다.

    ⛔ None 이면 동결이다 (§5.6.2)."""
    cluster_exit: ClusterExit | None = None
    """같은 결정 봉에 든 이 다리 매매들을 무리로 보고 무리 값이 문턱 아래면 함께 닫는다(T1275) —
    펀드 책이 판들을 건너 판정하고 세션은 그 답만 받아 신호 청산으로 나간다.

    펀드 다리 값이라 돌던 펀드엔 묶음 `legs_revision` 을 올려야 들어간다. 세션은 이 선언을 읽지
    않는다(펀드 다리 저장본만 판정한다 · 선언이 두 곳에서 갈리지 않게).

    ⛔ None 이면 동결이다 (§5.6.2)."""
    weak_bar_skip: WeakBarSkip | None = None
    """신호 봉이 작고 뚫은 자리 바로 위면 그 진입을 건너뛴다(T1004) — 세션이 진입 직전에 본다.

    ⛔ None 이면 동결이다 (§5.6.2)."""
    entry_exposure_cap: Decimal | None = None
    """한 건 **처음 노출**의 상한(명목 ÷ 자리 예산 · 452차 C75) — 펀드 문이 줄인다.

    자리 예산 = 펀드 총자본 ÷ 자리 수라, 자리 6 에서 4.5 = 펀드 잔고의 0.75배. 불타기는 처음 실제
    노출의 비율이라 같이 줄어든다(연구 원장과 같다). ⛔ None 이면 동결이다 (§5.6.2)."""
    max_hold_bars: int | None = None
    """시간 청산 (410 · 411차 · 영상 1 "26봉").

    체결 뒤 판정 TF 봉이 이 수만큼 **닫히면** 그 봉 종가에 전량 나간다. 손절 · 목표가
    먼저다(같은 봉이면 그쪽). 체결 봉(신호 봉)은 세지 않는다 — 불타기 판정(`_maybe_add`)과
    같은 셈이다. 연구 짝은 `t296_wave199.walk(most=26)`. ⛔ None 이면 동결이다.
    """
    size_mult_power: Decimal | None = None
    """탐지기 크기 기울기(`TradeSetup.size_mult`)에 거는 제곱 (405 · 406 · 411차 T15).

    돌파 롱 기울기 0.5 · 1.0 · 1.5 를 1.5제곱하면 0.354 · 1.0 · 1.837 이다(강한 돌파 1.84배).
    매매법 칸이라 같은 룰을 쓰는 다른 매매법은 안 바뀐다. ⛔ None 이면 동결(기울기 그대로)이다.
    """
    entry_vol_target: VolTarget | None = None
    """변동성 목표 크기 (T304 · 혼합 2.0.0-V) — 진입 노출에 BTC 변동성 배수를 곱한다.

    다리 노출(`leg_exposure`) 뒤 · 펀드 문(브레이크 · 명목 상한) 앞에서 곱한다 — 연구 원장
    (`t296_wave62.run` 의 `size_fn`)과 같은 순서다. 값은 러너가 주입한다(`Session.ref_vol`) ·
    🔴 모르면 진입을 보류한다(규칙 #8-1). ⛔ 선언이 None 이면 동결이다 (§5.6.2).
    """
    entry_fund_dd_max: Decimal | None = None
    """펀드 낙폭(고점 대비 · 0~1)이 이 값 **이상**이면 이 다리는 새로 안 든다 (T304 #1 · 311차).

    브레이크(`drawdown_brake` · 크기를 줄인다)와 다르다 — 이 다리의 신규 진입을 **통째로 끈다**.
    브레이크 배수 0 은 단일 다리 흡수 상태(143차)라 자료형이 막으므로, 옆 다리(다른 다리가 잔고를
    움직여 흡수가 안 생긴다)에만 붙는 별도 필드로 둔다. 연구와 같은 `>=` 다. `split_legs` 묶음의
    구성원일 때만 읽힌다. ⛔ None 이면 동결이다.
    """
    adx_exit_short: int | None = None
    """숏 거울상 — 진입 TF ADX 가 이 값 이하로 마감하면 숏을 전량 정리한다 (0.7.0).

    숏 진입 게이트(20)에 같은 -4 히스테리시스를 적용한 16 이 검증값이다 (T62).

    ⛔ None 이면 동결이다.
    """
    short_size_mult: Decimal | None = None
    """숏 진입 크기 = 롱의 이 배수 (T59 · 비대칭 레버리지). None 이면 1(동일).

    🔴 T59 실측: 롱3/숏3(대칭)은 낙폭을 깊게 해 롱온리보다 못 벌었다(+970 vs +1207).
    숏만 크기를 줄이면(롱3·숏1 = 0.34) 베어 수익은 챙기고 낙폭은 -87→-79%%로 얕아져
    롱온리 3x 를 수익·낙폭 둘 다 이긴다(+1795/-79). 숏 노출을 배수로 줄이는 것이다.

    ⚠️ 레버리지 자체는 RUN 이 정한다(절대 규칙 #4 · SSoT 는 RiskManager). 이 값은 숏
    **방향에만** 그 노출을 배수로 줄이는 힌트다 — 손절/수량 확정은 여전히 아래 계산이 한다.
    """
    flip_on_turn: bool = False
    """보유 중 **반대 전환이 확인되면 전량 청산하고 같은 걸음에 뒤집는다** (T51 · 사용자 설계).

    *"추세 전환되면 그냥 포지션 손절하고 바로 숏으로 갈아탈 수 있잖아."* 동결 경로는 첫 전환
    신호에 **절반**만 덜고 전량은 두 번째 신호였다 — 이 플래그는 그 반익 경로를 안 탄다.
    반대 진입은 같은 봉의 `trend_flip` 후보가 낸다 (세션 `step()` 이 청산 뒤 `_enter` 를 부른다).

    ⛔ 기본값 거짓 — 새 플레이북 버전이다.
    """
    full_ride: bool = False
    """반익을 끄고 **전량 목표까지** 들고 간다 (세트 0.2 · 손익비).

    Gate 32일 실측: 반익반본이 이기는 매매의 15% 를 목표의 1/5 에 가둬 손익비를 1 아래로
    눌렀다. 끄니 손익비 0.98 → 1.3~1.7, 복리 +15.7 → +24.2. 손익비를 처음 1 위로 올린 축.
    """
    stop_mode: str = "close"
    """손절 판정 방식 — `close`(기본) 또는 `touch` (T233 ② · 사용자 확정 2026-09-09).

    `close`: 진입 TF 봉이 **마감**된 뒤 몸통 중심이 손절선을 넘었으면 그 종가에 나간다 —
    봉인 백테스트가 T50 이후 늘 하던 판정이다. 라이브는 거래소에 **보호 손절**(청산 거리의
    `stop_protect_ratio` · 손절선보다 먼 자리)만 걸고, 정상 손절은 세션의 마감 판정 → 시장가.
    `touch`: 손절선에 닿으면 그 가격에 나간다 — 라이브는 손절선을 거래소 조건부 주문으로
    그대로 미러한다 (1.5.0 까지의 라이브 동작). 연구 엔진 `TrendGated` 의 `hard_sl` 도 이 방식.

    🔴 이 값이 매매법 정의의 일부다. 백테스트·라이브·연구 엔진이 같은 값을 읽어야 세 숫자가
    같은 매매법의 숫자다 — 1.5.0 까지는 백테스트가 close, 라이브가 touch 로 갈려 있었다
    (GATE 4h 1년 6종: +85.8% vs +68.9%).
    """
    hold_through_turn: bool = False
    """캔들 색 전환으로는 **안 나간다** (T50 C).

    나가는 길은 목표·손절·반익·반대 후보뿐이다.

    0.0.8 의 이기는 매매 69% 가 전환 익절로 목표의 1/3 에서 끊겼다 (24건 +0.35% vs 목표 11건
    +0.66%). 돌파 매매는 T44 가 `hold_level` 로 쟀고, 이 플래그는 **박스 매매**용이다.

    ⛔ 기본값 거짓 — 청산이 바뀌므로 새 플레이북 버전이다.
    """
    flat_at_close: bool = False
    """**그날 정규장 마지막 봉에서 전량 나간다** (T241 · 시초가 매매법).

    손절·목표가 먼저 보고, 남은 것이 마감 봉에서 `TIME_EXIT` 로 닫힌다. 야간 갭을 안 진다는 뜻이다.
    24시간 장에는 마감이 없어 선언하면 판을 띄울 때 거절된다 (`apply_playbook_knobs`).
    """
    long_gate: str = "none"
    """롱의 문 (T52 ⑨b). none · structure(진입 TF 구조가 DOWN 이면 롱 보류 — 1h 롱 보류 대체).

    ⑨(숏만 구조 문)에서 숏은 74→52 로 일했지만, 1h DOWN 에서 롱을 쉬게 하던 규칙이 빠져 롱이 220→348
    로 늘고 BTC 가 졌다. 판정기의 진짜 일은 하락 구간에서 롱을 쉬게 하는 것 — 구조로 대신한다.
    """
    short_gate: str = "none"
    """숏의 문 (T52 ⑨). `none`(충돌 규칙대로) · `structure`(진입 TF 구조가 DOWN 일 때만 숏 — 1h 0).

    ⑦b(국면 0)가 -47 로 진 이유는 상승 드리프트의 박스 숏 124~145건이었다. 1h 판정기 대신
    **가격이 실제로 한 일**(직전 스윙 저점을 잃은 뒤 · 고점 갱신 전)로 문을 만든다 —
    사용자 원칙 "추세는 입력이 아니라 출력".
    """
    listed: bool = False
    """**선택창에 보이나** (사용자 요청 2026-08-23 — *"나머지 전략 모두 선택창에서 안 보이게"*).

    ⛔ 기본값 거짓 — 새 플레이북은 실험용이고, 실험용이 콘솔에 보이면 라이브에 섞인다
    (8-19: `enabled: false` 룰로 4판이 돌던 사고의 모양). 라이브로 확정된 것만 `listed: true`.
    백테스트는 id 로 부르므로 영향이 없다 — 숨김 ≠ 비활성.
    """
    label: str = ""
    """화면 이름 (`박스 0.68` · `눌림목` …). 비면 `attribution`(id@version)을 쓴다."""
    short_label: str = ""
    """짧은 화면 이름 — 펀드 다리 묶음 머리 · 히트맵 칸(`돌파 롱` · `삼각 숏` …).

    비면 `label` 을 쓴다
    (사용자 2026-09-27: 펀드 종목을 매매법별로 묶어 보여 달라)."""
    recommended: bool = False
    """**라이브 세트(권장)** 그룹에 올릴지 (2026-08-24). 선택창의 '라이브 세트 (3배 권장)'
    묶음이 여기로 정해진다 — 하드코딩하던 것을 설정으로 옮겼다. `listed` 를 전제로 한다."""
    leverage: Decimal | None = None
    """**이 매매법이 측정된 배율** (2026-08-30). 없으면 화면이 알아서 정한다.

    🔴 배율은 판을 만들 때 정해지고 `config/` 어디에도 없었다 — 그래서 화면 기본값이
    리터럴 `3` 으로 박혀 있었고, 1.3.0 이 **6x 에서 측정**된 뒤에도 그대로였다.
    문서(live_trading_logic.md)와 화면이 다른 값을 말하면 사람이 손으로 고치다 틀린다.

    ⚠️ **강제가 아니라 기본값이다.** 사람이 다른 값으로 띄울 수 있고, 안전장치는
    따로 있다 — `decision.risk.require_stop_cap` 이 3x 초과에서 β 없는 판을 막는다.
    """
    backtest_note: str = ""
    """**기준 백테스트 한 줄** (기간 · 손익 · MDD) — 화면 표기 전용 (2026-09-03).

    레버리지 입력칸을 없애면서 사람이 고르는 근거(이 매매법이 어떤 성적에서
    측정됐나)를 선택창에 보여 주기 위한 선언이다. ⚠️ 값의 출처는 측정 문서
    (docs/measurements/t201_matrix_results.md 등)이며, 재측정으로 바뀌면 여기도 고친다 —
    화면에 박는 것보다 선언에 두는 이유는 그 갱신이 한 곳이기 때문이다.
    """
    weight_mode: str | None = None
    """**펀드 배분 방식 선언** (T201). `rank60` 이면 일봉 모멘텀 랭크 비중.

    🔴 `leverage` 와 같은 이유로 선언에 둔다 — 2.0.0 은 랭크비중에서 측정됐는데,
    펀드 생성 화면에 이 값을 넣는 칸이 없어서 이름만 2.0.0 이고 배분은 static 인
    펀드가 조용히 만들어질 수 있었다 (T202 중 발견). 없으면 펀드 기본(static)이다.
    ⚠️ 강제가 아니라 기본값이다 — 생성 페이로드가 명시하면 그쪽이 이긴다.
    """
    alt_leverage: Decimal | None = None
    """**비코어(알트) 배율 선언** (T201 · A5). 코어(BTC·ETH)는 `leverage` 그대로.

    없으면 전 종목이 `leverage` 하나로 돈다 — 기존 매매법 동작 불변.
    """
    consec_cut: bool = False
    """**연속 손절 사이즈 축소** (T60). 참이면 직전 연속 손절 수로 진입 노출을 줄인다 —
    2연속 x0.7 · 3+ x0.5. 낙폭·최악구간 완화(수익은 다소 깎임). 원장의 닫힌 기록을 읽어 결정."""
    slots: int = 0
    """**펀드 동시 보유 상한**(P3 · T279 83차 · 2026-09-18). 0 = 없음(기존 배분 그대로).

    양수면 펀드가 `weight_mode: slots` 로 돈다: 바스켓 종목마다 예산 = 총자본 ÷ slots(합이 총자본을
    넘는 것이 의도다), 그리고 펀드 전체 열린 포지션이 slots 개면 새 진입을 막는다(`EntryGate`).
    P3 = 3. 단일 세션(백테스트·RUN)에서는 뜻이 없다 — 상한은 펀드 층의 규칙이다.
    """
    notional_cap: Decimal | None = None
    """**펀드 총 명목 상한**(자본 배수 · 93차 V2 = 2). None = 없음.

    열린 노출 합 + 새 자리 노출 을 자리 수로 나눈 값(명목/자본)이 이 값을 넘는 진입을 펀드 문이
    막는다. 급락 갭 합성에서 파산 4.2 → 0.5% 로 내리는 손잡이(대가: 연 +224 → +152%).
    `slots` 가 있어야 뜻이 있다.
    """
    halt_after_stops: int = 0
    """**같은 날 연속 손절 N 번이면 그날 신규 진입 정지**(§24 · P3 = 2). 0 = 없음.

    펀드 전체(모든 종목)의 청산을 시각순으로 세어 손절이 N 번 이어지면 그날(UTC)은
    더 안 산다 — 손절이 아닌 청산이 끼면 다시 0 부터. 연구 엔진 `t279_sizing_combo.run` 의
    `consec/halted` 와 같다.
    `consec_cut`(크기 축소)과는 다른 규칙이라 둘을 같이 켤 수도 있다 — P3 는 이것만 켠다.
    """
    notional_fit: bool = False
    """**총 명목 상한에 걸리면 남은 여유만큼 줄여서 진입**한다 (T286 · A 구성 · 2026-09-19).

    False(기본) = 지금까지처럼 그 진입을 **통째로 버린다**. 그런데 버려지던 매매가 OOS·Gate 의
    27% 였고 그 탈락분의 기대값이 받은 쪽보다 **높았다**(123·124차) — 상한이 위험을 자르는 동시에
    좋은 자리도 같이 자르고 있었다. 줄여서 받으면 같은 순서끼리 짝지어 수익 99~100/100 승이다.
    `notional_cap` 이 있어야 뜻이 있다. 줄인 크기가 기준 배율의 1/4 에 못 미치면 그때는 건너뛴다
    (부스러기 진입은 거래소 최소 주문에 걸린다).
    """
    drawdown_brake: DrawdownBrake | None = None
    """**낙폭 브레이크** — 실현 잔고가 고점 대비 `at` 이상 아래면 신규 진입을 `scale` 배로.

    143차: 수익은 그대로 두고 MDD 만 46 → 33% 로 내린다(줄여서 진입이 수익 담당, 이쪽이 MDD 담당).
    144차: 10~13% 가 고원이라 가운데인 **12%** 를 골랐다. 145차: 4.47년 중 56% 의 날이 켜져 있고
    진입의 59% 가 걸린다 — 비상 장치가 아니라 **상시 절반쯤 걸려 있는 크기 조절기**다.

    🔴 **비대칭이다.** 고점 쪽은 건드리지 않는다 — 146·147차에서 역(고점 갱신 시 키우기)은 같은
    평균 배율의 평평한 판에 -44% 로 졌다(모든 낙폭은 정의상 고점에서 시작한다).
    ⚠️ **배율 4x 에 묶인 값이다**(149차) — 3x 이하에서 켜면 네 창 모두 잔고가 깎인다(짝 0/60).
    배율을 내리면 끄거나 다시 재야 한다.
    """
    breadth_cap: BreadthCap | None = None
    """**조건부 총 명목 상한** — 시장 전체 돌파(폭 ≥ `min`)일 때만 상한을 `cap` 으로 (T289 · 177차).

    None(기본) = 늘 `notional_cap`. `notional_cap` · `slots` 가 있어야 뜻이 있고 `cap` 은 그보다
    커야 한다(아니면 선언 파서가 거부한다). 폭은 펀드 문이 멤버 세션들에게 물어 센다
    (`SessionBridge.band_breaks`).
    """
    flip_on_opposite: bool = False
    """반대 방향 후보가 뜨면 보유분을 **즉시 청산**하고 같은 걸음에 뒤집는다 (T46 ①).

    사용자 2026-08-22: *"상단에서 숏을 쳤는데 돌파하면, 즉시 청산하고 롱으로 바꿔서 잡으면
    되는 거잖아."* 지금까지 이 스위치는 룰의 `symmetric`(0.2)에만 묶여 있어 세트에서는
    꺼져 있었다 — 숏이 손절선까지 버티는 동안 포지션 1개 제한이 돌파 롱을 막았다.

    ⛔ 기본값 거짓 — 켜면 청산·진입이 바뀌어 표본이 달라지므로 새 플레이북 버전이다.
    """
    regime_source: str = "trend"
    """국면을 **누가** 정하나 (T46 ②③) — `trend`(1h 판정기 · 지금) 또는 `box`(박스의 반응).

    `box` 면 세션이 선언 상태를 든다: 돌파 매매의 리테스트 체결 뒤 **첫 진입 TF 마감**이
    진입가의 추세 쪽이면 그 방향을 선언하고(UP/DOWN), 뚫린 띠의 반대편 변을 몸통 중심이
    잃으면 해제한다. 선언이 없으면 SIDEWAYS 다. 국면 스위치와 충돌 규칙이 **같은 값**을
    읽는다 — 1h 판정기는 보유분 조이기에만 남는다.

    실측 2026-08-22: 첫 마감이 띠 바깥이면 이행 90.9%(33건), 띠 안이면 24.4%(45건).
    1h DOWN 선언은 46.5% 였다. ⛔ 기본값 `trend` — 동결 버전은 한 비트도 안 달라진다.
    """

    @property
    def attribution(self) -> str:
        """성과를 가르는 키 — `sample_ma_cross@0.1.0`."""
        return f"{self.playbook_id}@{self.version}"

    def runs_in(
        self,
        *,
        market_group: MarketGroup,
        timeframe: Timeframe,
        trend: TrendDirection | None,
        has_box: bool,
    ) -> bool:
        """지금 이 자리에서 이 플레이북이 도는가.

        Args:
            market_group: 종목의 운용 갈래.
            timeframe: 지금 시간축.
            trend: 상위 TF 주 추세.
            has_box: 유효한 박스가 있는가.

        Returns:
            돌면 True.

        Note:
            🔴 **국면이 안 맞으면 셋업이 나와도 후보가 아니다.** 이것이 이 층의 핵심
            효능이다 — 옛 구조에서는 `order_block` 이 나오면 국면과 무관하게 후보였고,
            그래서 상승장의 눌림목과 횡보장의 왕복이 **한 줄에 섞여 기록**됐다.
        """
        if market_group not in self.market_groups or timeframe is not self.timeframe:
            return False
        return any(regime.matches(trend, has_box=has_box) for regime in self.regimes)
