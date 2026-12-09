"""펀드 기억 — 여러 판에 걸친 상태 가운데 **원장으로 다시 못 짓는 것만** (T1275).

문(`gate.SlotGate`)은 종목 교체 · 전략 전환 때마다 새로 만들어진다(`wiring.wire_legs`). 그래서 문에
상태를 두면 다시 배선될 때 잃는다. 조정자가 이 기억을 들고(`Coordinator.memory`), 문은 그것을
**읽고 쓴다** — 낙폭 함수를 넘기는 것과 같은 꼴이다(값을 복사하면 첫 값에 얼어붙는다).

펀드 파일에는 **비어 있지 않은 칸만** 적는다(`to_dict`) — 선언이 없는 펀드의 파일 꼴은 한 글자도
안 바뀐다. 판단은 없다(적고 읽을 뿐 · orchestration 입주 조건).
"""

from __future__ import annotations

import contextlib
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Any, Protocol, cast, runtime_checkable

from updown.common.logging.setup import get_logger
from updown.decision.portfolio_rules import PeerExit

_logger = get_logger("rebalancer.memory")


@runtime_checkable
class StopExitSource(Protocol):
    """다리별 닫힌 매매(손절 몰림 셈의 입력)를 주는 세션 다리 — `SessionBridge` 가 구현한다."""

    def stop_exits_of(self, leg: str, since: datetime | None = None) -> list[PeerExit]:
        """그 다리(귀속 키)의 닫힌 시스템 매매 — `since` 를 주면 그 시각 이후에 닫힌 것만."""
        ...


@runtime_checkable
class ShadowSource(Protocol):
    """줄여 든 매매의 "안 줄였다면" 덧 몫을 주는 세션 다리 (T1275 C) — `SessionBridge` 가 구현."""

    def shadow_extras_of(self, excluded: frozenset[str]) -> list[tuple[str, Decimal | None]] | None:
        """닫힌 줄인 매매마다 (매매 id, 실현 x (1/k - 1) USDT · 모르면 None) — 못 믿으면 None."""
        ...


@dataclass(slots=True)
class BrakeShadow:
    """그림자 브레이크 장부 (T1275 C · 설계 §3-5) — 펀드 파일에 저장된다.

    Attributes:
        mult: 그림자 배수 m(처음 1) — 그림자 TWR 지수 = m x 브레이크 원장 TWR 지수.
        peak: 그림자 TWR 지수의 고점.
        applied: 이미 적은 매매 id → 덧 몫(USDT). 같은 매매의 손익이 나중에 고쳐지면 차이만 더
            적는다(정산 mark 와 같은 꼴 · 시각 없이 결정론).
        pending: 떼어진 판이 남긴 아직 안 적은 덧 몫(다음 틱이 흡수한다).
    """

    mult: Decimal = Decimal(1)
    peak: Decimal = Decimal(1)
    applied: dict[str, Decimal] = field(default_factory=dict[str, Decimal])
    pending: Decimal = Decimal(0)

    def to_dict(self) -> dict[str, Any]:
        """펀드 파일 칸."""
        return {
            "mult": str(self.mult),
            "peak": str(self.peak),
            "applied": {key: str(value) for key, value in sorted(self.applied.items())},
            "pending": str(self.pending),
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> BrakeShadow:
        """펀드 파일 칸에서 되살린다."""
        applied = cast("Mapping[str, Any]", data.get("applied") or {})
        return cls(
            mult=Decimal(str(data["mult"])),
            peak=Decimal(str(data["peak"])),
            applied={str(key): Decimal(str(value)) for key, value in applied.items()},
            pending=Decimal(str(data.get("pending", "0"))),
        )


@dataclass(slots=True)
class ClusterState:
    """무리 단위 청산 책의 기억 (T1275 D · 설계 §2-3 `cluster_done`) — 메모리만 · 저장하지 않는다.

    원장으로 다시 지을 수 있다(구성원 = 결정 봉에 든 기록 · 걸림 = 닫힌 구성원 `note` 의
    `cluster_exit:<결정 봉>`). 배선이 다시 돌아도(종목 교체) 책이 새로 만들어질 뿐 이 기억은 남는다.

    Attributes:
        members: `{(다리, 결정 봉): ((종목, 매매 id), …)}` — 첫 점검 때 한 번 모은 구성원(그 뒤엔
            새로 들 수 없다) · None = 무리가 아님(구성원 수 미달).
        done: `{(다리, 결정 봉): (걸린 점검 시각, 그 점검 값)}` — 무리마다 한 번.
        seen: `{(다리, 결정 봉, 점검 시각): 답}` — 같은 점검을 어느 판이 물어도 같은 답(판마다
            따로 걷는 차례가 답을 가르지 않게).
        hits: 걸린 무리마다 관측 줄(관측 규약 · 재현 결과가 분포를 싣는다).
        counts: 관측 수(`formed` 무리 · `checks` 판정한 점검 · `unknown` 모름으로 답한 물음 ·
            `hit` · `rebuilt` 원장 `note` 로 되살린 걸림).
    """

    members: dict[tuple[str, datetime], tuple[tuple[str, str], ...] | None] = field(
        default_factory=dict[tuple[str, datetime], tuple[tuple[str, str], ...] | None]
    )
    done: dict[tuple[str, datetime], tuple[datetime, Any]] = field(
        default_factory=dict[tuple[str, datetime], tuple[datetime, Any]]
    )
    seen: dict[tuple[str, datetime, datetime], Any] = field(
        default_factory=dict[tuple[str, datetime, datetime], Any]
    )
    hits: list[dict[str, Any]] = field(default_factory=list[dict[str, Any]])
    counts: dict[str, int] = field(default_factory=dict[str, int])


@dataclass(slots=True)
class FundMemory:
    """펀드가 판들을 건너 기억하는 것 (T1275 · 설계 §2-3).

    Attributes:
        episodes: `{다리 귀속 키: (사건 첫 신호 시각, 마지막 신호 시각)}` — 신호 사슬(쉰 신호는
            원장에 없어 다시 못 짓는다).
        released_exits: `{지켜보는 다리 귀속 키: 닫힌 매매들}` — 조정자에서 떼어진 판의 닫힌
            매매(떼어지면 그 원장이 포트에서 사라진다).
        watch: `{지켜보는 다리 귀속 키: 창 시간}` — 판을 뗄 때 옮길 다리와 범위. 배선이 선언에서
            채운다(`wiring.wire_legs`) · 저장하지 않는다.
        on_change: 저장할 칸이 바뀌면 부를 함수(펀드 파일 저장) — 없으면 안 부른다.
        rebuilt: 사슬 기억이 없어 원장으로 한 번 다시 지은 다리들 — 메모리만(경고를 한 번만).
        brake_shadow: 그림자 브레이크 장부(T1275 C) — 선언이 있을 때 조정자가 틱마다 고친다. None =
            없음(펀드 파일에 안 적힌다).
        shadow_mode: 그림자 꼴(`both` · `log`) — 배선이 다리 선언에서 채운다 · 저장하지 않는다.
            None = 그림자 없음(브레이크가 지금과 한 글자도 같다).
        cluster: 무리 단위 청산 책의 기억(T1275 D) — 메모리만 · 펀드 파일에 안 적힌다.
    """

    episodes: dict[str, tuple[datetime, datetime]] = field(
        default_factory=dict[str, tuple[datetime, datetime]]
    )
    released_exits: dict[str, tuple[PeerExit, ...]] = field(
        default_factory=dict[str, tuple[PeerExit, ...]]
    )
    watch: dict[str, int] = field(default_factory=dict[str, int])
    on_change: Callable[[], None] | None = None
    rebuilt: set[str] = field(default_factory=set[str])
    brake_shadow: BrakeShadow | None = None
    shadow_mode: str | None = None
    cluster: ClusterState = field(default_factory=ClusterState)

    def episode(self, leg: str) -> tuple[datetime, datetime] | None:
        """그 다리의 신호 사슬 — 없으면 None."""
        return self.episodes.get(leg)

    def set_episode(self, leg: str, first: datetime, last: datetime) -> bool:
        """사슬을 적는다 — 바뀌었으면 저장을 부른다.

        Returns:
            바뀌었으면 참.
        """
        if self.episodes.get(leg) == (first, last):
            return False
        self.episodes[leg] = (first, last)
        self.changed()
        return True

    def released(self, leg: str) -> tuple[PeerExit, ...]:
        """떼어진 판에서 옮겨 둔 그 다리의 닫힌 매매."""
        return self.released_exits.get(leg, ())

    def keep_released(self, leg: str, exits: Iterable[PeerExit], hours: int) -> int:
        """떼어지는 판의 닫힌 매매를 옮긴다 — 앞으로 물을 창에 들 수 있는 것만.

        Args:
            leg: 지켜보는 다리의 귀속 키.
            exits: 그 판의 그 다리 닫힌 매매.
            hours: 그 다리를 보는 창 길이(시간).

        Returns:
            새로 옮긴 수.

        Note:
            앞으로의 물음 시각은 지금(떼는 때) 이후이고, 지금은 그 판의 가장 늦은 청산 이후다 —
            그래서 `가장 늦은 청산 - hours` 앞에 닫힌 매매는 어떤 물음의 창에도 안 든다. 떼기까지
            며칠이 걸려도 필요한 것을 잃지 않는다(시계 없이 결정론).
        """
        rows = list(exits)
        if not rows:
            return 0
        floor = max(item.closed_at for item in rows) - timedelta(hours=hours)
        have = {(item.symbol, item.trade_id) for item in self.released(leg)}
        fresh = [
            item
            for item in rows
            if item.closed_at >= floor and (item.symbol, item.trade_id) not in have
        ]
        if not fresh:
            return 0
        self.released_exits[leg] = (*self.released(leg), *fresh)
        self.changed()
        return len(fresh)

    def forget_released_before(self, leg: str, before: datetime) -> None:
        """그 다리의 옮겨 둔 매매 가운데 `before` 앞에 닫힌 것을 버린다(저장은 다음 저장 때)."""
        rows = self.released(leg)
        kept = tuple(item for item in rows if item.closed_at >= before)
        if len(kept) == len(rows):
            return
        if kept:
            self.released_exits[leg] = kept
        else:
            self.released_exits.pop(leg, None)

    def changed(self) -> None:
        """저장할 칸이 바뀌었다 — 저장 함수를 부른다.

        Note:
            🔴 저장 실패가 판정을 막지 않는다 — 기억은 메모리에 그대로 있고 다음 저장(틱)이 다시
            적는다. 조용히 넘기지 않고 경고를 남긴다(절대 규칙 #8). 저장을 못 한 채 재기동하면
            사슬은 원장 진입으로 하한만 다시 짓는다(설계 §2-5).
        """
        hook = self.on_change
        if hook is None:
            return
        try:
            hook()
        except Exception as exc:
            with contextlib.suppress(Exception):
                _logger.warning("fund_memory_save_failed", payload={"error": repr(exc)})

    def to_dict(self) -> dict[str, Any]:
        """펀드 파일에 넣을 칸 — **비어 있는 칸은 안 적는다**(선언이 없는 펀드의 파일 꼴 그대로)."""
        out: dict[str, Any] = {}
        if self.episodes:
            out["episodes"] = {
                leg: {"first": first.isoformat(), "last": last.isoformat()}
                for leg, (first, last) in sorted(self.episodes.items())
            }
        if self.released_exits:
            out["released_exits"] = {
                leg: [_exit_dict(item) for item in rows]
                for leg, rows in sorted(self.released_exits.items())
                if rows
            }
        if self.brake_shadow is not None:
            out["brake_shadow"] = self.brake_shadow.to_dict()
        return out

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> FundMemory:
        """펀드 파일에서 되살린다 — 칸이 없으면(옛 파일 · 선언 없음) 빈 기억.

        Args:
            data: 펀드 파일 딕셔너리 전체.

        Returns:
            기억(저장 함수 · 지켜볼 다리는 비어 있다 — 배선 · 펀드가 다시 채운다).
        """
        memory = cls()
        raw_episodes = data.get("episodes")
        if isinstance(raw_episodes, Mapping):
            for leg, body in cast("Mapping[str, Any]", raw_episodes).items():
                row = cast("Mapping[str, Any]", body)
                memory.episodes[str(leg)] = (
                    datetime.fromisoformat(str(row["first"])),
                    datetime.fromisoformat(str(row["last"])),
                )
        raw_exits = data.get("released_exits")
        if isinstance(raw_exits, Mapping):
            for leg, rows in cast("Mapping[str, Any]", raw_exits).items():
                memory.released_exits[str(leg)] = tuple(
                    _exit_of(str(leg), cast("Mapping[str, Any]", row))
                    for row in cast("Iterable[object]", rows)
                )
        raw_shadow = data.get("brake_shadow")
        if isinstance(raw_shadow, Mapping):
            memory.brake_shadow = BrakeShadow.from_dict(cast("Mapping[str, Any]", raw_shadow))
        return memory


def _exit_dict(item: PeerExit) -> dict[str, Any]:
    return {
        "trade_id": item.trade_id,
        "symbol": item.symbol,
        "closed_at": item.closed_at.isoformat(),
        "net_pct": None if item.net_pct is None else str(item.net_pct),
        "stop_pct": None if item.stop_pct is None else str(item.stop_pct),
        "stop_outcome": item.stop_outcome,
    }


def _exit_of(leg: str, row: Mapping[str, Any]) -> PeerExit:
    net, stop = row.get("net_pct"), row.get("stop_pct")
    return PeerExit(
        trade_id=str(row["trade_id"]),
        leg=leg,
        symbol=str(row["symbol"]),
        closed_at=datetime.fromisoformat(str(row["closed_at"])),
        net_pct=None if net is None else Decimal(str(net)),
        stop_pct=None if stop is None else Decimal(str(stop)),
        stop_outcome=bool(row.get("stop_outcome", False)),
    )
