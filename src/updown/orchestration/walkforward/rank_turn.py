"""같은 신호 봉의 판 걸음을 점수 차례로 편다 — 실계좌 러너의 판 사이 줄 (T1162 ⑥).

판(종목 하나 · 러너 하나)은 봉 마감을 저마다 받아 따로 걷는다 — 펀드 문(자리 · 명목 · 증거금)은
먼저 걸은 판이 먼저 받는다(도착 차례). 매매법이 같은 봉 진입의 차례를 선언했으면(`same_bar_rank`)
그 봉에 걸을 판들이 여기 모여, 다 오면(또는 `wait_s` 가 지나면) **수익 작은 종목부터**
한 판씩 걷는다.

- 판마다 자기 자격을 걸음마다 적는다(`set_member`) — 기다릴 판 수가 거기서 나온다.
- 판은 걸음을 시작할 때 "이 봉에 온다" 고 알리고(`announce`), 봉 받기 · 값 주입 같은 **준비를 줄
  밖에서** 마친 뒤 판정 바로 앞에서 줄에 선다(`take_turn`). 알린 판은 준비가 `wait_s` 보다 길어도
  `ANNOUNCED_WAIT_S` 까지 기다려 준다 — 준비를 못 마치고 걸음을 접으면 알림을 거둔다(`withdraw`).
- 늦게 온 판(줄이 이미 시작된 뒤)은 맨 뒤에 붙는다.
- 앞 판이 끝나기를 `wait_s` 넘게 기다리지 않는다 — 한 판이 멈춰도 다른 판의 진입을 막지 않는다
  (그때는 도착 차례로 돌아간다 · 흔적은 `stats`).

값 · 차례 판단은 결정 층(`decision.rank_order`)이 한다 — 여기는 기다림만 다룬다. 같은 이벤트 루프
안의 판들만 묶는다(실계좌 API 프로세스 하나에 펀드 판이 다 산다).
"""

from __future__ import annotations

import asyncio
import contextlib
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from decimal import Decimal

from updown.decision.rank_order import rank_order

_KEEP_BATCHES = 64
"""계좌마다 남겨 두는 지난 봉 줄 수 — 늦게 온 판이 지난 줄을 찾을 수 있을 만큼만."""
MEMBER_FRESH_S = 3 * 3600.0
"""자격을 이만큼 안 고친 판은 기다릴 판 수에서 뺀다 — 죽은 판(내려간 · 멈춘 판)이 줄을 안 붙잡게.
1H 판은 걸음마다(한 시간) 고친다. 시계는 이벤트 루프 시각(재현의 가상 시계와 같은 눈금)."""
ANNOUNCED_WAIT_S = 30.0
"""걸음을 시작했다고 알린 판(`announce`)이 준비를 마치고 줄에 오기를 기다리는 상한(초 · 줄이 처음
생긴 때부터).

값의 근거(실측 · 2026-12-04 ~ 05 실서버 `live_rank_turn_held` 49 줄 280 걸음): 판정 앞
준비(봉 받기 · 값 주입)는 가운데 0.03 초 · 90 분위 3.2 초 · 99 분위 16.9 초 · 최대 24.1 초였고 긴
것은 모두 4H 마감 걸음(판 사십여 개가 같은 순간 거래소에 봉을 묻는다)이었다. 최대보다 넉넉하고
1H 봉 안에서 진입을 반 분 넘게 늦추지 않는 값으로 잡았다. 알리지 않은 판(죽은 판 · 이 봉에 안
걷는 판)은 예전처럼 `wait_s` 만 기다린다 — 이 상한은 **살아서 준비 중인 판**에만 쓴다.
집행 시한이지 매매 값이 아니다."""


@dataclass
class _Batch:
    """봉 하나의 줄."""

    created: float
    scores: dict[str, Decimal | None] = field(default_factory=dict[str, Decimal | None])
    order: list[str] | None = None
    done: set[str] = field(default_factory=set[str])
    coming: set[str] = field(default_factory=set[str])
    """걸음을 시작했다고 알렸지만 아직 줄에 안 선 판(`announce` · `withdraw`)."""
    cond: asyncio.Condition = field(default_factory=asyncio.Condition)


_MEMBERS: dict[str, dict[str, tuple[bool, float]]] = {}
_BATCHES: dict[str, dict[str, _Batch]] = {}
stats: dict[str, int] = {"turns": 0, "waited_out": 0, "late": 0, "ahead_timeout": 0}
"""깔때기 — 줄이 몇 번 섰나 · 기다림이 끝까지 갔나 · 늦게 온 판 · 앞 판을 못 기다림(§1-0s)."""


def announce(
    account: str, key: str, symbol: str, *, clock: Callable[[], float] | None = None
) -> None:
    """이 봉의 줄에 **곧 온다** 고 알린다 — 걸음을 시작할 때(준비 앞에서) 부른다.

    Args:
        account: 계좌 이름.
        key: 봉 열쇠(`take_turn` 과 같은 값).
        symbol: 판 종목.
        clock: 단조 시계 — 없으면 이벤트 루프 시각(`take_turn` 과 같은 눈금).

    Note:
        🔴 T1199(2026-12-05 실서버) — 줄을 준비(봉 받기 · 값 주입) **앞에서** 서던 때는 첫 차례 판이
        준비에 16 ~ 24 초를 쓰는 동안 차례를 쥐어, 뒤 판들이 `wait_s`(8 초) 뒤 도착 차례로 걸었다
        (4H 마감 걸음 49 줄 가운데 8 줄). 이제 판은 준비를 줄 밖에서 하고 판정 바로 앞에서 줄에
        서는데, 그러면 준비가 긴 판이 늦게 와 줄에서 빠질 수 있다 — 그래서 "온다" 를 먼저 알려
        두면 줄이 그 판을 `ANNOUNCED_WAIT_S` 까지 기다린다.
    """
    batch = _batch(account, key, (clock or _now)())
    if batch.order is None:
        batch.coming.add(symbol)


def withdraw(account: str, key: str, symbol: str) -> None:
    """알림을 거둔다 — 준비를 마치지 못하고 걸음을 접은 판(판정 미룸 · 예외).

    Args:
        account: 계좌 이름.
        key: 봉 열쇠.
        symbol: 판 종목.

    Note:
        거두지 않으면 줄이 오지 않을 판을 `ANNOUNCED_WAIT_S` 까지 기다린다. 기다리는 판들을 깨운다
        (`release` 와 같은 길 · 돌고 있는 루프가 없으면 깨울 판도 없다).
    """
    batch = _BATCHES.get(account, {}).get(key)
    if batch is None or symbol not in batch.coming:
        return
    batch.coming.discard(symbol)

    async def _wake() -> None:
        async with batch.cond:
            batch.cond.notify_all()

    with contextlib.suppress(RuntimeError):
        asyncio.get_running_loop().create_task(_wake())


def set_member(account: str, symbol: str, eligible: bool, *, at: float | None = None) -> None:
    """판의 자격을 적는다 — 이 봉에 차례 다리로 들 수 있는 판인가.

    Args:
        account: 줄을 나눠 쓰는 계좌 이름.
        symbol: 판 종목.
        eligible: 자격.
        at: 적은 시각(이벤트 루프 시각 · 없으면 지금 루프 시각).
    """
    _MEMBERS.setdefault(account, {})[symbol] = (eligible, _now() if at is None else at)


def drop_member(account: str, symbol: str) -> None:
    """판이 내려가면 줄에서 뺀다.

    Args:
        account: 계좌 이름.
        symbol: 판 종목.
    """
    _MEMBERS.get(account, {}).pop(symbol, None)


def _now() -> float:
    try:
        return asyncio.get_running_loop().time()
    except RuntimeError:
        return time.monotonic()


def expected(account: str, *, at: float | None = None) -> int:
    """지금 자격 있는 판 수 — `MEMBER_FRESH_S` 안에 자격을 고친 판만.

    Args:
        account: 계좌 이름.
        at: 기준 시각(없으면 지금 루프 시각).

    Returns:
        자격 있는 판 수.
    """
    now = _now() if at is None else at
    return sum(
        1
        for on, seen in _MEMBERS.get(account, {}).values()
        if on and abs(now - seen) <= MEMBER_FRESH_S
    )


def _batch(account: str, key: str, now: float) -> _Batch:
    table = _BATCHES.setdefault(account, {})
    got = table.get(key)
    if got is None:
        got = _Batch(created=now)
        table[key] = got
        while len(table) > _KEEP_BATCHES:
            table.pop(next(iter(table)))
    return got


async def take_turn(
    account: str,
    key: str,
    symbol: str,
    score: Decimal | None,
    *,
    wait_s: float,
    clock: Callable[[], float] | None = None,
) -> Callable[[], None]:
    """줄에 서서 차례가 오면 돌아온다 — 돌려받은 함수를 걸음이 끝날 때 부른다(차례 넘김).

    Args:
        account: 계좌 이름.
        key: 봉 열쇠(신호 봉 시작 · 조기 / 마감).
        symbol: 판 종목.
        score: 앞 N 봉 수익(모르면 None — 맨 뒤).
        wait_s: 다른 판 · 앞 판을 기다리는 최대 초.
        clock: 단조 시계 — 없으면 이벤트 루프 시각.
            🔴 기다림 시한과 같은 눈금이어야 한다 — 재현의 가상 루프에서 실제 시계로
            시한을 재면 가상 시각만 몇 시간씩 흘러 걸음이 밀렸다(T1164 배포 전 점검).

    Returns:
        차례 넘김 함수(여러 번 불러도 한 번만 일한다).
    """
    clock = clock or _now
    batch = _batch(account, key, clock())
    async with batch.cond:
        if batch.order is not None:
            stats["late"] += 1
            batch.order.append(symbol)
        batch.scores[symbol] = score
        batch.coming.discard(symbol)
        batch.cond.notify_all()
    # ① 다 모이기를 기다린다(또는 줄이 이미 섰다). 알린 판(`announce`)이 아직 준비 중이면
    #    `ANNOUNCED_WAIT_S` 까지, 아니면 `wait_s` 까지(T1199).
    deadline = batch.created + wait_s
    cap = batch.created + max(wait_s, ANNOUNCED_WAIT_S)
    async with batch.cond:
        while batch.order is None:
            if len(batch.scores) >= max(1, expected(account, at=clock())):
                batch.order = rank_order(batch.scores)
                stats["turns"] += 1
                batch.cond.notify_all()
                break
            left = (cap if batch.coming else deadline) - clock()
            if left <= 0:
                batch.order = rank_order(batch.scores)
                stats["turns"] += 1
                stats["waited_out"] += 1
                batch.cond.notify_all()
                break
            try:
                await asyncio.wait_for(batch.cond.wait(), left)
            except TimeoutError:
                continue
    # ② 앞 판들이 끝나기를 기다린다
    started = clock()
    async with batch.cond:
        while True:
            order = batch.order or []
            ahead = order[: order.index(symbol)] if symbol in order else []
            if all(s in batch.done for s in ahead):
                break
            left = started + wait_s - clock()
            if left <= 0:
                stats["ahead_timeout"] += 1
                break
            try:
                await asyncio.wait_for(batch.cond.wait(), left)
            except TimeoutError:
                continue

    released = False

    def release() -> None:
        """차례를 넘긴다(한 번만)."""
        nonlocal released
        if released:
            return
        released = True
        batch.done.add(symbol)

        async def _wake() -> None:
            async with batch.cond:
                batch.cond.notify_all()

        with contextlib.suppress(RuntimeError):  # 돌고 있는 루프가 없으면 깨울 판도 없다
            asyncio.get_running_loop().create_task(_wake())

    return release


def reset() -> None:
    """시험용 — 줄 · 자격을 비운다."""
    _MEMBERS.clear()
    _BATCHES.clear()
    for k in stats:
        stats[k] = 0
