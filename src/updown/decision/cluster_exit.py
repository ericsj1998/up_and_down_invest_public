"""무리 단위 청산 판정 (T1275 · 설계 §3-6) — 같은 결정 봉에 든 매매 무리의 값 · 위험 · 문턱.

## 왜 여기(decision)인가
"이 매매들을 지금 닫나" 는 청산 판정이다(절대 규칙 #4 — 손절 · 익절 · 청산의 SSoT 는 결정
층). 무리는 여러 판(종목)에 걸치므로 사실(기록 · 종가)은 펀드 책
(`orchestration/rebalancer/cluster_exit.py`)이 모으고, 여기 순수 함수에 묻기만 한다. 같은
입력이면 같은 답이다(규칙 #5 · 현재 시각을 안 본다).

## 셈(모든 값은 진입 때 총자본 대비 몫)
- 무게 w = 허용 노출 ÷ 자리 수(자리 예산 x 자리 수 = 그때 총자본이라 명목 ÷ 총자본과 같다).
- 무리 위험 R = Σ w x 셋업 손절 거리 % ÷ 100(불타기 몫은 안 센다).
- 무리 값 V = Σ 열린 매매 [w x 방향 x (점검 종가 ÷ 결정 봉 종가 - 1) + 불타기 무게 x 방향 x
  (점검 종가 ÷ 불타기 기준 종가 - 1)] + Σ 닫힌 매매 확정 몫(실현 손익 ÷ 진입 때 총자본).
- 점검 = 결정 봉 마감 뒤 축 봉 끝마다(1 번째 ~ `check_bars` 번째) · V ≤ -문턱 x R 이고 R > 0 인
  첫 점검에서 무리의 열린 매매를 모두 닫는다(무리마다 한 번 · 기억은 펀드 책).
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal


@dataclass(frozen=True, slots=True)
class ClusterMember:
    """무리 구성원 하나(든 매매 하나)의 판정 재료.

    Attributes:
        trade_id: 매매 id.
        side: 방향 부호(롱 +1 · 숏 -1).
        weight: 본 몫 무게 — 허용 노출 ÷ 자리 수.
        stop_pct: 셋업 손절 거리 %(청산선 상한으로 당기기 전) — 모르면 None(무리 위험을 모른다).
        add_weight: 불타기 몫 무게(없으면 0).
        closed: 이미 닫혔나.
        closed_value: 닫혔으면 확정 몫(실현 손익 ÷ 진입 때 총자본) — 닫혔는데 모르면 None.
    """

    trade_id: str
    side: int
    weight: Decimal
    stop_pct: Decimal | None
    add_weight: Decimal = Decimal(0)
    closed: bool = False
    closed_value: Decimal | None = None


@dataclass(frozen=True, slots=True)
class MemberMark:
    """열린 구성원 하나의 값 재료(종가 셋).

    Attributes:
        base: 결정 봉 종가(본 몫의 기준).
        now: 점검 봉 종가.
        add_base: 불타기 기준 종가(불타기 몫이 있을 때만 · 없으면 None).
    """

    base: Decimal
    now: Decimal
    add_base: Decimal | None = None


@dataclass(frozen=True, slots=True)
class ClusterCheck:
    """한 점검의 답 — 관측(값 · 위험 · 비)까지 같이 낸다(관측 규약 · 새 규칙이 만든 값의 분포).

    Attributes:
        hit: 문턱에 닿았나(닫는다).
        value: 무리 값 V.
        risk: 무리 위험 R.
        ratio: V ÷ R — R 이 0 이하면 None.
        members: 구성원 수.
        open: 열린 구성원 수.
    """

    hit: bool
    value: Decimal
    risk: Decimal
    ratio: Decimal | None
    members: int
    open: int


@dataclass(frozen=True, slots=True)
class ClusterCall:
    """펀드 책이 한 보유 매매에 주는 답 — 세션은 이것만 받아 나갈지 정한다.

    Attributes:
        hit: 그 무리가 걸렸나(참 = 지금 닫는다) — None 이면 모름(다시 묻는다).
        bar: 무리의 결정 봉 시작.
        at: 답이 선 점검 시각(걸렸으면 걸린 점검 · 모르면 기다리는 점검).
        check: 걸린(또는 이번) 점검의 값 — 기억에서 되살린 걸림은 None.
    """

    hit: bool | None
    bar: datetime
    at: datetime
    check: ClusterCheck | None = None


def check_times(bar: datetime, span: timedelta, check_bars: int) -> tuple[datetime, ...]:
    """결정 봉의 점검 시각들 — 결정 봉 마감 뒤 축 봉 끝(1 번째 ~ `check_bars` 번째).

    Args:
        bar: 결정 봉 시작(축 경계 · UTC).
        span: 축 한 봉의 길이.
        check_bars: 점검 봉 수.

    Returns:
        점검 시각(봉 끝) — 결정 봉 끝 + h 봉(h = 1 ~ `check_bars`).
    """
    close = bar + span
    return tuple(close + span * h for h in range(1, check_bars + 1))


def due_check(
    bar: datetime, span: timedelta, check_bars: int, now: datetime
) -> tuple[int, datetime] | None:
    """`now` 까지 끝난 가장 늦은 점검 — (점검 번호 h, 점검 시각).

    Args:
        bar: 결정 봉 시작.
        span: 축 한 봉의 길이.
        check_bars: 점검 봉 수.
        now: 지금까지 닫힌 시각(묻는 판이 본 마지막 봉 끝).

    Returns:
        (h, 시각). 첫 점검 전이거나 마지막 점검 봉을 지나 한 봉이 더 끝났으면 None.

    Note:
        점검 시각 사이(봉 안)에 물으면 바로 앞 점검을 돌려준다 — 같은 점검을 여러 번 묻는 것은
        부르는 쪽(펀드 책)이 기억으로 한 번으로 만든다.
    """
    if span <= timedelta(0):
        raise ValueError(f"축 길이는 0 보다 길어야 한다: {span}")
    first = bar + span + span
    if now < first:
        return None
    h = 1 + (now - first) // span
    if h > check_bars:
        return None
    return h, bar + span + span * h


def cluster_risk(members: Sequence[ClusterMember]) -> Decimal | None:
    """무리 위험 R = Σ 무게 x 셋업 손절 거리 % ÷ 100 — 하나라도 손절을 모르면 None."""
    total = Decimal(0)
    for member in members:
        if member.stop_pct is None:
            return None
        total += member.weight * member.stop_pct / Decimal(100)
    return total


def open_value(member: ClusterMember, mark: MemberMark) -> Decimal | None:
    """열린 구성원 하나의 평가 몫 — 기준 종가가 0 이하이거나 불타기 기준을 모르면 None."""
    if mark.base <= 0:
        return None
    sign = Decimal(member.side)
    value = member.weight * sign * (mark.now / mark.base - 1)
    if member.add_weight > 0:
        if mark.add_base is None or mark.add_base <= 0:
            return None
        value += member.add_weight * sign * (mark.now / mark.add_base - 1)
    return value


def cluster_value(
    members: Sequence[ClusterMember], marks: Mapping[str, MemberMark]
) -> Decimal | None:
    """무리 값 V — 열린 구성원은 평가 몫 · 닫힌 구성원은 확정 몫. 하나라도 모르면 None.

    Args:
        members: 구성원들.
        marks: 열린 구성원의 `{매매 id: 종가 재료}` — 닫힌 구성원은 안 본다.

    Returns:
        V. 열린 구성원의 종가를 모르거나 닫힌 구성원의 확정 몫을 모르면 None(판정 안 함 ·
        다시 묻는다).
    """
    total = Decimal(0)
    for member in members:
        if member.closed:
            if member.closed_value is None:
                return None
            total += member.closed_value
            continue
        mark = marks.get(member.trade_id)
        if mark is None:
            return None
        value = open_value(member, mark)
        if value is None:
            return None
        total += value
    return total


def cluster_exit_due(value: Decimal, risk: Decimal, loss_frac: Decimal) -> bool:
    """닫나 — 무리 위험이 0 보다 크고 무리 값이 `-loss_frac x 위험` 이하(같음 포함)."""
    return risk > 0 and value <= -loss_frac * risk


def cluster_check(
    members: Sequence[ClusterMember],
    marks: Mapping[str, MemberMark],
    loss_frac: Decimal,
) -> ClusterCheck | None:
    """한 점검 — 값 · 위험 · 문턱을 한 번에(모르면 None).

    Args:
        members: 구성원들(무리를 이루는지는 부르는 쪽이 본다).
        marks: 열린 구성원의 종가 재료.
        loss_frac: 닫는 문턱(무리 위험의 배수).

    Returns:
        답. 손절 · 종가 · 확정 몫 가운데 하나라도 모르면 None.
    """
    risk = cluster_risk(members)
    if risk is None:
        return None
    value = cluster_value(members, marks)
    if value is None:
        return None
    return ClusterCheck(
        hit=cluster_exit_due(value, risk, loss_frac),
        value=value,
        risk=risk,
        ratio=value / risk if risk > 0 else None,
        members=len(members),
        open=sum(1 for member in members if not member.closed),
    )
