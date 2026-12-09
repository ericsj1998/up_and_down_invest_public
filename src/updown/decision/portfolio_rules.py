"""포트폴리오 진입 규칙 — 동시 보유 상한(§23)과 같은 날 연속 손절 정지(§24) (T279 P3 · 2026-09-18).

## 왜 여기(decision)인가
"지금 새 자리를 열어도 되나"는 리스크 판단이다(절대 규칙 #4 — 수량·진입 허용은 decision 의
SSoT). 펀드 조정자(`orchestration/rebalancer/gate.py`)는 세션들의 사실(열린 수 · 청산 목록)을
모아 **여기 함수에 묻기만** 한다. 순수 함수라 결정론(규칙 #5)이고 가짜 원장으로 시험된다.

## 연구 엔진과의 대응
`scripts/research/scenarios/t279_sizing_combo.run` 의 `len(open_) >= cap` 과 `consec/halted` 를
그대로 옮겼다. 83차 톱 3 표는 그 루프로 잰 값이라, 여기가 달라지면 그 표와 다른 매매법이 된다.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal


@dataclass(frozen=True, slots=True)
class Grant:
    """진입 문의 답 — **얼마나 열어도 되나**, 그리고 요청보다 작다면 무엇이 줄였나 (T286).

    Attributes:
        size: 열어도 되는 노출(명목/증거금). 막혔으면 0.
        blocked: 막은 사유(깔때기 라벨) — `"slots"` · `"day_halt"` · `"notional"` · `"brake"`.
            열어도 되면 None.
        shrunk: 크기를 줄인 장치 — `"brake"` · `"notional"` · `"brake+notional"` · None.
        risk_k: 열린 위험 합 상한(T1275)이 줄인 비(0 초과 1 미만) — 줄이지 않았으면 None. 세션이 그
            매매 기록에 적고(`risk_cap_k`) 그림자 브레이크가 닫힐 때 읽는다.

    Note:
        🔴 **줄인 장치를 따로 적는 이유**(§1-0s 관측 규약 — *새 규칙이 값을 만들면 그 값의
        분포를 리포트에 싣는다*): 낙폭 브레이크는 진입의 59%, 총 명목 맞춤은 54~63% 에 걸린다.
        한 카운터에 섞으면 *"상한이 실제로 몇 번 일했나"* 를 되물을 수 없고, 그것이 123차에서
        "27% 가 조용히 버려지고 있었다" 를 늦게 안 이유다.

        여기(decision)에 두는 이유: 이것은 **판단의 결과**다. 세션은 `EntryGate` 프로토콜만
        알아야 하므로 문 구현(`orchestration/rebalancer/gate.py`)에 두면 세션이 그것을
        import 하게 되어 프로토콜의 존재 이유가 사라진다.
    """

    size: Decimal
    blocked: str | None = None
    shrunk: str | None = None
    risk_k: Decimal | None = None


def slot_free(open_count: int, slots: int) -> bool:
    """자리가 남았나 (§23 동시 보유 상한).

    Args:
        open_count: 펀드 전체에서 지금 열린 포지션 수.
        slots: 상한. 0 이하면 상한 없음.

    Returns:
        새 자리를 열어도 되면 True.
    """
    return slots <= 0 or open_count < slots


def peer_crowded(peer_open: int, limit: int) -> bool:
    """짝 다리가 이미 몰려 있나 — 그러면 이 다리는 새로 안 든다 (512차 N4).

    Args:
        peer_open: 펀드 전체에서 지금 열린 짝 다리 포지션 수.
        limit: 문턱. 0 이하면 규칙 없음.

    Returns:
        문턱 이상이면 True(막는다).

    Note:
        511 · 512차: 1H 돌파 롱이 4개 이상 열려 있을 때 난 일봉 채널 돌파는 건당 음수(알트가 이미
        한꺼번에 오른 뒤의 늦은 돌파) — 그 자리를 건너뛰면 같은 방향 노출이 쌓여 급락 때 브레이크를
        미는 일도 준다.
    """
    return limit > 0 and peer_open >= limit


def day_halted(exits: Iterable[tuple[datetime, bool]], at: datetime, after_stops: int) -> bool:
    """같은 날(UTC) 손절이 `after_stops` 번 **연속**이면 그날은 새로 안 산다 (§24).

    Args:
        exits: 펀드 전체의 청산 `(청산 시각, 손절이었나)`. 순서는 상관없다 — 여기서 시각순으로 센다.
        at: 지금(진입하려는 봉의 시각).
        after_stops: 연속 손절 문턱(P3 = 2). 0 이하면 규칙 없음.

    Returns:
        정지면 True.

    Note:
        손절이 아닌 청산(전환 익절·목표)이 끼면 연속이 끊겨 0 부터 다시 센다 — 연구 엔진
        `consec[d] = consec[d] + 1 if stop else 0`. 한 번 문턱에 닿은 날은 그날 끝까지 정지다
        (`halted.add(d)`). 날짜는 **청산 시각의 UTC 날짜**로 묶는다 — 진입 시각과 같은 잣대다.
    """
    if after_stops <= 0:
        return False
    day = at.astimezone(UTC).date()
    run = 0
    for when, stopped in sorted(exits, key=lambda item: item[0]):
        if when.astimezone(UTC).date() != day:
            continue
        run = run + 1 if stopped else 0
        if run >= after_stops:
            return True
    return False


def notional_free(held: Decimal, adding: Decimal, slots: int, cap: Decimal) -> bool:
    """총 명목 상한 — (열린 노출 합 + 새 노출) ÷ 자리 수 = 명목/자본 이 `cap` 배 이하인가 (93차 V2).

    Args:
        held: 지금 열린 자리들의 노출(명목/증거금) 합.
        adding: 열려는 자리의 노출.
        slots: 자리 수(각 자리 증거금 = 자본/자리 수). 0 이하면 상한 없음.
        cap: 자본 대비 총 명목 상한(P3 V2 = 2).

    Returns:
        열어도 되면 True.

    Note:
        급락 갭에서 계좌 손실 = Σ min(G x 노출_i, 100%) / 자리 수 이므로 노출 합을 자르는 것이
        파산을 없애는 유일한 손잡이였다(93차: 자리당 상한만으로는 파산 불변 · 총 명목 2x 는
        4.2 → 0.5%). 연구 `t279_gap_handles.walk` 의
        `(sum(eff) + eff) / CAP > notional_cap` 과 같은 식.
    """
    if slots <= 0 or cap <= 0:
        return True
    return (held + adding) / Decimal(slots) <= cap


def notional_room(held: Decimal, slots: int, cap: Decimal | None) -> Decimal | None:
    """총 명목 상한까지 **남은 여유** — 걸리는 진입을 버리지 않고 줄여서 받기 위한 값 (T286).

    Args:
        held: 지금 열린 자리들의 노출(명목/증거금) 합.
        slots: 자리 수. 0 이하면 상한 없음.
        cap: 자본 대비 총 명목 상한. None·0 이하면 상한 없음.

    Returns:
        남은 여유 노출. 상한이 없으면 None(= 자르지 않는다). 이미 넘겼으면 음수일 수 있다.

    Note:
        `notional_free` 와 같은 식을 여유 쪽에서 본 것이다 — `(held + adding) / slots <= cap`
        ⟺ `adding <= cap * slots - held`. 연구 걸음
        `scripts/research/scenarios/t279_leaderboard_bn.walk` 의 `room = cap * slots - sum(eff)`
        와 같은 값이고, 123·124차가 잰 "줄여서 진입" 은 이 값으로 자른 판이다.
    """
    if cap is None or slots <= 0 or cap <= 0:
        return None
    return cap * Decimal(slots) - held


def drawdown_scale(drawdown: Decimal, at: Decimal, scale: Decimal) -> Decimal:
    """낙폭 브레이크 — 고점 대비 `at` 이상이면 **신규 진입만** `scale` 배로 (T279 143~145차).

    Args:
        drawdown: 지금 고점 대비 낙폭(0~1 · 0 = 고점).
        at: 문턱(0.12 = 12%). 0 이하면 브레이크 없음.
        scale: 걸렸을 때 곱할 배수(0.5).

    Returns:
        진입 크기에 곱할 배수. 안 걸리면 1.

    Note:
        🔴 **비대칭이다** — 낙폭 쪽만 줄이고 고점 쪽은 건드리지 않는다. 146·147차에서 역(고점
        갱신 시 키우기)을 재보니 같은 평균 배율의 평평한 판에 -44% 로 졌다: **모든 낙폭은 정의상
        고점에서 시작**하므로 고점에서 크게 가는 것은 모든 낙폭의 출발점마다 크게 가는 것이다.

        ⚠️ **문턱은 배율 4x 에 묶인 값이다**(149차). 배율을 내리면 곡선이 눌려 낙폭이 얕아지고,
        브레이크는 지킬 것 없이 비용만 낸다 — 3x 이하에서 켜면 네 창 모두 잔고가 깎였다(짝 0/60).
        배율을 4x 미만으로 내리면 이 값을 끄거나 다시 재야 한다.

        연구 걸음은 `equity < peak * (1 - dd)` 이므로 **엄격 부등호**다. 낙폭이 문턱과 정확히
        같으면 안 걸린다 — 같은 자를 쓴다.
    """
    if at <= 0:
        return Decimal(1)
    return scale if drawdown > at else Decimal(1)


def stop_past_slot_margin(size: Decimal, stop_pct: Decimal, maint_pct: Decimal) -> bool:
    """손절 폭이 **자리 예산을 증거금으로 본 청산 거리** 이상인가 (T1004).

    Args:
        size: 허용 크기(명목 ÷ 자리 예산). 0 이하면 검사할 것이 없다.
        stop_pct: 손절 폭(진입가 대비 % · 양수).
        maint_pct: 유지 증거금 가정(%).

    Returns:
        `stop_pct >= 100 ÷ size - maint_pct` 면 True — 그 진입은 손절 전에 자리 하나 몫을
        다 잃을 수 있다.

    Note:
        자리 예산이 증거금의 전부라고 보면 배율은 `size` 이고 청산 거리는 `100 ÷ size - 유지` 다.
        연구 걸음(`scripts/research/scenarios/t296_wave62.py` 의 청산선 검사)과 같은 식 ·
        같은 부등호(`>=`)다.
    """
    if size <= 0:
        return False
    return stop_pct >= Decimal(100) / size - maint_pct


def cluster_risk_room(
    size: Decimal,
    stop_pct: Decimal,
    slots: int,
    *,
    used: Decimal,
    count: int,
    cap_pct: Decimal,
    min_n: int,
) -> Decimal | None:
    """같은 때 든 진입들의 위험 합 상한에 맞춘 **허용 크기** (T1004).

    Args:
        size: 이 진입의 허용 크기(명목 ÷ 자리 예산).
        stop_pct: 이 진입의 손절 폭(진입가 대비 % · 양수).
        slots: 자리 수. 0 이하면 위험을 계좌 비율로 못 바꾼다.
        used: 같은 창에 앞서 든 진입들의 위험 합(계좌 %).
        count: 같은 창에 앞서 든 진입 수.
        cap_pct: 위험 합 상한(계좌 %).
        min_n: 창 안에서 이 번째 진입부터 건다.

    Returns:
        줄여야 하면 남은 몫에 맞춘 크기(0 이하일 수 있다 — 호출자가 막는다). 안 줄여도 되면 None.

    Note:
        한 진입의 위험 = `size ÷ slots x stop_pct`. 연구 걸음(`t296_wave62.py` 의
        `long_risk_cap` · `long_risk_min_n`)과 같은 식이다 — 앞 `min_n - 1` 건은 상한을 넘겨도
        안 건드린다.
    """
    if slots <= 0 or stop_pct <= 0 or count + 1 < min_n:
        return None
    risk = size / Decimal(slots) * stop_pct
    if used + risk <= cap_pct:
        return None
    return (cap_pct - used) / stop_pct * Decimal(slots)


def stop_distance_pct(entry: Decimal, stop: Decimal) -> Decimal | None:
    """진입가에서 손절가까지의 거리(진입가의 %) — 방향과 무관한 크기 (T1004).

    Args:
        entry: 계획 진입가.
        stop: 손절가.

    Returns:
        거리 %. 진입가가 0 이하면 None(모름).
    """
    if entry <= 0:
        return None
    return abs(entry - stop) / entry * Decimal(100)


@dataclass(frozen=True, slots=True)
class EpisodeStep:
    """신호 사슬 한 걸음의 답 (T1275 · `episode_verdict`).

    Attributes:
        first: 이 신호가 든 사건의 첫 신호 시각.
        last: 이 신호까지의 마지막 신호 시각(사슬을 잇는 기준).
        late: 사건 첫 신호 뒤 상한 시간을 넘은 신호인가 — 참이면 그 진입은 안 든다.
        new: 이 신호로 새 사건이 열렸나(관측).
    """

    first: datetime
    last: datetime
    late: bool
    new: bool


def episode_verdict(
    first: datetime | None,
    last: datetime | None,
    at: datetime,
    *,
    gap_hours: int,
    max_hours: int,
) -> EpisodeStep:
    """신호를 사건으로 잇고 **사건 첫 신호 뒤 오래된 신호**인지 가린다 (T1275).

    Args:
        first: 지금 사건의 첫 신호 시각. 없으면 None(사슬 없음).
        last: 지금 사건의 마지막 신호 시각. 없으면 None.
        at: 이번 신호 시각.
        gap_hours: 앞 신호와 이 시간 **넘게** 떨어지면 새 사건이다.
        max_hours: 사건 첫 신호 뒤 이 시간을 **넘은** 신호는 늦다(안 든다).

    Returns:
        새 사슬 상태와 판정.

    Note:
        사슬은 **든 매매가 아니라 신호**로 잇는다 — 이 규칙으로 쉰 신호도 사슬을 잇는다. 부등호는
        둘 다 엄격하다(정확히 경계면 같은 사건 · 안 늦음). 같은 시각을 두 번 넣어도(재시도) 사슬이
        안 바뀐다. 앞 신호보다 이른 시각이 늦게 와도(판마다 따로 걷는다) 같은 사건으로 친다.
    """
    gap = timedelta(hours=gap_hours)
    if first is None or last is None or at - last > gap:
        return EpisodeStep(first=at, last=at, late=False, new=True)
    return EpisodeStep(
        first=first,
        last=max(last, at),
        late=at - first > timedelta(hours=max_hours),
        new=False,
    )


@dataclass(frozen=True, slots=True)
class PeerExit:
    """짝 다리의 닫힌 매매 한 건 — 손절 몰림 셈의 입력 (T1275).

    Attributes:
        trade_id: 매매 id(겹침을 없애는 열쇠 · 종목과 같이 쓴다).
        leg: 그 매매를 낸 다리의 귀속 키.
        symbol: 종목.
        closed_at: 청산 시각(원장 이름표).
        net_pct: 비용 뺀 가격 손익 %(배율 안 곱함 · 강제청산은 -100). 모르면 None.
        stop_pct: 처음 손절 거리(진입가의 %). 모르면 None.
        stop_outcome: 원장 결과가 손절(`STOP_LOSS`)이었나 — 판정에는 안 쓰고 갈린 수만 센다.
    """

    trade_id: str
    leg: str
    symbol: str
    closed_at: datetime
    net_pct: Decimal | None
    stop_pct: Decimal | None
    stop_outcome: bool


@dataclass(frozen=True, slots=True)
class PeerStopCount:
    """창 안 짝 다리 손절 셈 (T1275 · `peer_stops_in_window`).

    Attributes:
        stops: 손절로 센 매매(판정 = 이 수).
        proxy_only: 손익 어림으로는 손절인데 원장 결과는 손절이 아닌 수(관측).
        outcome_only: 원장 결과는 손절인데 손익 어림으로는 아닌 수(관측).
        seen: 창 안 닫힌 매매 수(관측).
    """

    stops: tuple[PeerExit, ...]
    proxy_only: int
    outcome_only: int
    seen: int

    @property
    def count(self) -> int:
        """손절로 센 수."""
        return len(self.stops)


def peer_stops_in_window(
    exits: Iterable[PeerExit],
    at: datetime,
    *,
    hours: int,
    stop_frac: Decimal,
) -> PeerStopCount | None:
    """`at` 앞 창 `[at - hours, at)` 에 닫힌 짝 다리 매매 가운데 **손절**을 센다 (T1275).

    Args:
        exits: 짝 다리들의 닫힌 매매(겹침 없이).
        at: 진입하려는 시각.
        hours: 창 길이(시간).
        stop_frac: 손절 어림의 배수 — 순 손익 % 가 `-stop_frac x 처음 손절 %` 이하면 손절이다.

    Returns:
        셈. 창 안 매매 가운데 손익 · 손절 거리를 모르는 것이 하나라도 있으면 None(모름 — 진입은
        위험을 늘리는 쪽이라 호출자가 보류한다 · 절대 규칙 #8-1).

    Note:
        손절은 원장 결과(`STOP_LOSS`)가 아니라 **손익 어림**으로 가린다 — 본전으로 옮긴 손절이나
        따라 내린 손절로 닫힌 매매는 결과가 손절이어도 잃은 것이 작다. 창 시작은 포함 · 끝(`at`)은
        뺀다(같은 시각에 닫힌 매매는 안 센다).
    """
    since = at - timedelta(hours=hours)
    stops: list[PeerExit] = []
    proxy_only = outcome_only = seen = 0
    for item in exits:
        if not since <= item.closed_at < at:
            continue
        seen += 1
        if item.net_pct is None or item.stop_pct is None or item.stop_pct <= 0:
            return None
        proxy = item.net_pct <= -stop_frac * item.stop_pct
        if proxy:
            stops.append(item)
        if proxy and not item.stop_outcome:
            proxy_only += 1
        elif item.stop_outcome and not proxy:
            outcome_only += 1
    return PeerStopCount(
        stops=tuple(sorted(stops, key=lambda item: (item.closed_at, item.symbol, item.trade_id))),
        proxy_only=proxy_only,
        outcome_only=outcome_only,
        seen=seen,
    )


@dataclass(frozen=True, slots=True)
class OpenRisk:
    """열린 매매 한 건의 위험 재료 — 열린 위험 합의 입력 (T1275).

    Attributes:
        trade_id: 매매 id(같은 시각 다른 규칙이 닫는 구성원을 뺄 때의 열쇠).
        exposure: 허용 노출(명목 ÷ 진입 때 자리 예산) — 처음 진입 + 문이 허락한 불타기 몫.
        stop_pct: 처음 손절 거리(진입가의 %). 모르면 None.
        budget: 진입 때 자리 예산(USDT) — 지금 총자본으로 환산하는 재료. 모르면 None.
    """

    trade_id: str
    exposure: Decimal
    stop_pct: Decimal | None
    budget: Decimal | None


@dataclass(frozen=True, slots=True)
class OpenRiskSum:
    """열린 위험 합 (T1275 · `open_risk_sum`).

    Attributes:
        total: 합(지금 총자본 대비 %).
        count: 센 열린 매매 수.
        unscaled: 진입 때 예산이나 지금 총자본을 몰라 환산 비 1 로 센 수(관측).
    """

    total: Decimal
    count: int
    unscaled: int


def open_risk_sum(
    rows: Iterable[OpenRisk], slots: int, capital: Decimal | None
) -> OpenRiskSum | None:
    """열린 매매들의 손절 기준 위험 합 — 지금 총자본 대비 % (T1275).

    Args:
        rows: 열린 매매들.
        slots: 자리 수(위험을 계좌 비율로 바꾸는 분모 · 진입 때 예산 = 그때 총자본 ÷ 자리).
        capital: 지금 총자본(USDT). 모르면 None.

    Returns:
        합. 자리가 0 이하거나 손절 거리를 모르는 매매가 하나라도 있으면 None(모름 — 새 진입은
        위험을 늘리는 쪽이라 호출자가 보류한다 · 절대 규칙 #8-1).

    Note:
        한 건 = `노출 ÷ 자리 x 손절 % x (진입 때 예산 x 자리 ÷ 지금 총자본)` — 진입 때 잔고 ÷ 지금
        잔고로 환산한 계좌 %. 예산이나 총자본을 모르면 비 1 로 세고 `unscaled` 에 센다(결정 B-3).
        노출에는 불타기 몫이 들고 손절 % 는 진입가 기준이다 — 측정한 엔진이 그렇게 셌다.
    """
    if slots <= 0:
        return None
    total = Decimal(0)
    count = unscaled = 0
    for row in rows:
        if row.stop_pct is None or row.stop_pct < 0:
            return None
        scale = Decimal(1)
        if row.budget is None or row.budget <= 0 or capital is None or capital <= 0:
            unscaled += 1
        else:
            scale = row.budget * Decimal(slots) / capital
        total += row.exposure / Decimal(slots) * row.stop_pct * scale
        count += 1
    return OpenRiskSum(total=total, count=count, unscaled=unscaled)


def shadow_mult(mult: Decimal, core_after: Decimal, extra: Decimal) -> Decimal:
    """그림자 배수 한 걸음 — 줄여 든 매매가 닫힌 몫을 "안 줄였다면" 으로 곱한다 (T1275 C).

    Args:
        mult: 지금 그림자 배수 m(그림자 장부 = m x 실제 브레이크 장부).
        core_after: 이번 걸음 뒤 실제 브레이크 장부 잔고 C.
        extra: 이번 걸음에 닫힌 줄인 매매들의 덧 몫 합 Σ d x (1/k - 1)(d = 실현 손익).

    Returns:
        새 배수 `m x (C + extra) ÷ C`. C 가 0 이하면 그대로 · 분자가 0 이하면 0(그림자 장부가 바닥).

    Note:
        곱셈 꼴이다 — 덧 몫을 달러로 쌓으면 큰 승자 뒤 그림자 낙폭이 줄어 브레이크가 둔해진다.
        한 번에 하나가 닫히면 `(C - d + d ÷ k) ÷ C` 와 같다(측정한 엔진의 닫힘마다 곱).
    """
    if core_after <= 0:
        return mult
    return mult * max(core_after + extra, Decimal(0)) / core_after


def shadow_drawdown(mult: Decimal, index: Decimal, peak: Decimal) -> Decimal:
    """그림자 낙폭(0 ~ 1) — `1 - m x 지수 ÷ 그림자 고점` (T1275 C).

    Args:
        mult: 그림자 배수 m.
        index: 실제 브레이크 장부의 TWR 지수.
        peak: 그림자 지수(m x 지수)의 고점.

    Returns:
        낙폭. 고점이 0 이하면 0 · 고점 위면 0.
    """
    if peak <= 0:
        return Decimal(0)
    return max(peak - mult * index, Decimal(0)) / peak


@dataclass(frozen=True, slots=True)
class OpenRiskRoom:
    """열린 위험 합 상한의 답 (T1275 · `open_risk_room`).

    Attributes:
        risk: 새 진입 위험(계좌 % · 줄이기 전 크기).
        open_sum: 열린 위험 합(계좌 %).
        k: 줄일 비(0 ~ 1). 1 = 그대로 · 0 이하 = 안 든다.
        size: 줄인 크기(`size x k` · k 가 0 이면 0).
    """

    risk: Decimal
    open_sum: Decimal
    k: Decimal
    size: Decimal


def open_risk_room(
    size: Decimal,
    stop_pct: Decimal,
    slots: int,
    *,
    open_sum: Decimal,
    cap_pct: Decimal,
) -> OpenRiskRoom | None:
    """새 진입을 열린 위험 합 상한의 남은 몫에 맞춘다 (T1275).

    Args:
        size: 이 진입의 허용 크기(명목 ÷ 자리 예산 · 앞 문들을 다 지난 줄이기 전 값).
        stop_pct: 이 진입이 실제로 걸 손절의 거리(진입가 대비 % · 청산선 상한으로 당긴 뒤).
        slots: 자리 수. 0 이하면 위험을 계좌 비율로 못 바꾼다.
        open_sum: 열린 매매들의 위험 합(계좌 % · `open_risk_sum`).
        cap_pct: 위험 합 상한(계좌 %).

    Returns:
        답. 자리가 0 이하면 None.

    Note:
        `k = (cap - open_sum) ÷ risk` 를 0 ~ 1 로 자른다 · 위험이 0 이하면 1(줄일 것이 없다). 최소
        진입 하한은 없다 — 0 이하만 건너뛴다(거래소 최소 주문은 집행이 따로 거른다).
    """
    if slots <= 0:
        return None
    risk = size / Decimal(slots) * stop_pct
    k = Decimal(1) if risk <= 0 else min(Decimal(1), max(Decimal(0), (cap_pct - open_sum) / risk))
    return OpenRiskRoom(risk=risk, open_sum=open_sum, k=k, size=size * k)
