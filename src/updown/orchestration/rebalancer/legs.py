"""펀드의 **다리**(leg) — 한 펀드 안에서 따로 굴리는 매매법 하나의 계좌 층 (T291).

Gate 무기한은 종목당 포지션이 하나라, 시간축·방향이 다른 두 매매법(1H 돌파 롱 · 4H 삼각수렴 숏)을
같은 계좌에서 같이 돌리려면 **한 펀드 · 한 세션**이어야 한다. 그런데 측정은 다리마다 자기 자리(6)와
자기 상한으로 쟀다 — 자리와 총 명목 상한을 나눠 쓰면 숏이 열린 동안 롱 진입이 깎여 다른
매매법이 된다(이종 합성 매매법).

이 모듈은 선언(`Playbook.split_legs` + 구성원 선언 + 종목 범위)에서 다리들을 만들고, 다리마다 문을
세운다. 판단은 없다 — 선언을 읽어 `SlotGate` 를 조립할 뿐이다(orchestration 입주 조건).
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import datetime
from decimal import Decimal
from typing import Any, cast

from updown.analysis.playbook.types import (
    BrakeRelease,
    BreadthCap,
    ClusterExit,
    ClusterRiskCap,
    DrawdownBrake,
    EntryLimit,
    EntryRiskGuard,
    EpisodeCap,
    OpenRiskCap,
    PeerStopRest,
    Playbook,
)
from updown.common.domain.instrument import Timeframe
from updown.decision.portfolio_rules import drawdown_scale
from updown.orchestration.rebalancer.gate import LegGate, LegPorts, SlotGate
from updown.orchestration.rebalancer.memory import FundMemory


class LegError(ValueError):
    """다리 선언이 서로 안 맞는다 — 펀드를 만들기 전에 터뜨린다 (절대 규칙 #8)."""


@dataclass(slots=True, frozen=True)
class FundLeg:
    """펀드의 다리 하나 — 구성원 매매법의 계좌 층 + 종목 범위.

    Attributes:
        playbook: 구성원 매매법 id (세션에 실을 이름).
        attribution: 귀속 키(`Playbook.attribution` = `TradeRecord.playbook`) — 문이 자기 매매를
            세는 열쇠.
        symbols: 이 다리가 진입하는 종목(펀드 종목과의 교집합).
        leverage: 이 다리의 거래소(격리) 배율 — 세션 배율은 그 종목에 실린 다리들의 최댓값이다.
        exposure: 이 다리 진입의 노출(명목/자리 예산). 선언(`leg_exposure`)이 없으면 `leverage`.
        timeframe: 진입 축 — 폭(`breadth_cap`)을 세는 축.
        slots: 동시 보유 상한.
        halt_after_stops: 같은 날 연속 손절 정지 문턱. 0 = 없음.
        notional_cap: 총 명목 상한(자본 배수). None = 없음.
        notional_fit: 상한에 걸리면 줄여서 진입.
        drawdown_brake: 낙폭 브레이크. None = 없음.
        breadth_cap: 조건부 총 명목 상한. None = 없음.
        halt_dd_at: 펀드 낙폭이 이 값 이상이면 이 다리는 새로 안 든다(T304 #1). None = 없음.
        isolated: 이 다리의 손익을 펀드 낙폭 브레이크에서 뺀다(420차 · `Coordinator.core`).
        entry_limit: 펀드 전체에서 이 다리의 신규 진입 수 상한(452차). None = 없음.
        entry_cap: 한 건 처음 노출 상한(명목 ÷ 자리 예산 · 452차 C75). None = 없음.
        peer_open_max: (짝 다리 귀속 키, 문턱) — 짝 다리 보유가 문턱 이상이면 새로 안 든다
            (512차 N4). None = 없음.
        peer_open_boost: (짝 다리 귀속 키들, 문턱, 배수) — 짝 다리들 보유(이 진입 앞서 연 것)가 문턱
            이상이면 신규 진입 x 배수(T400 · 혼합 3.3). None = 없음.
        risk_guard: 손절 폭이 허용 크기의 자리 증거금 청산 거리 이상이면 안 든다(T1004).
        cluster_risk: 같은 때 든 진입들의 손절 기준 위험 합 상한(T1004). None = 없음.
        engine: 이 다리를 돌리는 외부 엔진 이름(`orchestration.leg_engines`). None = 세션 다리.
        engine_settings: 그 엔진에 넘길 선언 값(`Playbook.engine_settings`). None = 빈 값.
        episode_cap: 사건 첫 신호 뒤 오래된 신호로는 안 든다(T1275). None = 없음.
        peer_stop_rest: 지켜보는 다리(귀속 키)들의 손절 몰림 뒤 쉼(T1275). None = 없음.
        open_risk: 이 다리의 열린 위험 합 상한(T1275 · 안의 `shadow_brake` 는 펀드 브레이크 장부).
            None = 없음.
        cluster_exit: 같은 결정 봉에 든 이 다리 매매들의 무리 단위 청산(T1275 · 펀드 책이 판정).
            None = 없음.
    """

    playbook: str
    attribution: str
    symbols: tuple[str, ...]
    leverage: Decimal
    exposure: Decimal
    timeframe: str
    slots: int
    halt_after_stops: int = 0
    notional_cap: Decimal | None = None
    notional_fit: bool = False
    drawdown_brake: DrawdownBrake | None = None
    breadth_cap: BreadthCap | None = None
    halt_dd_at: Decimal | None = None
    isolated: bool = False
    entry_limit: EntryLimit | None = None
    entry_cap: Decimal | None = None
    peer_open_max: tuple[str, int] | None = None
    peer_open_boost: tuple[tuple[str, ...], int, Decimal] | None = None
    risk_guard: EntryRiskGuard | None = None
    cluster_risk: ClusterRiskCap | None = None
    engine: str | None = None
    engine_settings: Mapping[str, Any] | None = None
    episode_cap: EpisodeCap | None = None
    peer_stop_rest: PeerStopRest | None = None
    open_risk: OpenRiskCap | None = None
    cluster_exit: ClusterExit | None = None

    def to_dict(self) -> dict[str, Any]:
        """저장용 딕셔너리 — 돌던 펀드의 다리는 선언이 바뀌어도 안 바뀐다(저장본이 이긴다)."""
        return {
            "playbook": self.playbook,
            "attribution": self.attribution,
            "symbols": list(self.symbols),
            "leverage": str(self.leverage),
            "exposure": str(self.exposure),
            "timeframe": self.timeframe,
            "slots": self.slots,
            "halt_after_stops": self.halt_after_stops,
            "notional_cap": None if self.notional_cap is None else str(self.notional_cap),
            "notional_fit": self.notional_fit,
            "drawdown_brake": (
                None
                if self.drawdown_brake is None
                else {
                    "at": str(self.drawdown_brake.at),
                    "scale": str(self.drawdown_brake.scale),
                    # T985 — 풀기 선언이 있을 때만 적는다(없는 다리의 저장본 꼴은 그대로).
                    **(
                        {}
                        if self.drawdown_brake.release is None
                        else {
                            "release": {
                                "breadth_min": self.drawdown_brake.release.breadth_min,
                                "alt_breadth_below": str(
                                    self.drawdown_brake.release.alt_breadth_below
                                ),
                                "breadth_ma": self.drawdown_brake.release.breadth_ma,
                                "lag_days": self.drawdown_brake.release.lag_days,
                                "lag_rank_days": self.drawdown_brake.release.lag_rank_days,
                            }
                        }
                    ),
                }
            ),
            "breadth_cap": (
                None
                if self.breadth_cap is None
                else {
                    "min": self.breadth_cap.min,
                    "cap": str(self.breadth_cap.cap),
                    "bars": self.breadth_cap.bars,
                }
            ),
            "halt_dd_at": None if self.halt_dd_at is None else str(self.halt_dd_at),
            "isolated": self.isolated,
            "entry_limit": (
                None
                if self.entry_limit is None
                else {"count": self.entry_limit.count, "hours": self.entry_limit.hours}
            ),
            "entry_cap": None if self.entry_cap is None else str(self.entry_cap),
            "peer_open_max": (
                None
                if self.peer_open_max is None
                else {"leg": self.peer_open_max[0], "count": self.peer_open_max[1]}
            ),
            "peer_open_boost": (
                None
                if self.peer_open_boost is None
                else {
                    "legs": list(self.peer_open_boost[0]),
                    "min": self.peer_open_boost[1],
                    "mult": str(self.peer_open_boost[2]),
                }
            ),
            "engine": self.engine,
            "engine_settings": None if self.engine_settings is None else dict(self.engine_settings),
            # T1004 — 선언이 있을 때만 적는다(없는 다리의 저장본 꼴은 그대로).
            **(
                {}
                if self.risk_guard is None
                else {"entry_risk_guard": {"maint_pct": str(self.risk_guard.maint_pct)}}
            ),
            **(
                {}
                if self.cluster_risk is None
                else {
                    "cluster_risk_cap": {
                        "cap_pct": str(self.cluster_risk.cap_pct),
                        "min_n": self.cluster_risk.min_n,
                        "window_minutes": self.cluster_risk.window_minutes,
                    }
                }
            ),
            # T1275 — 선언이 있을 때만 적는다(없는 다리의 저장본 꼴은 그대로).
            **(
                {}
                if self.episode_cap is None
                else {
                    "episode_cap": {
                        "gap_hours": self.episode_cap.gap_hours,
                        "max_hours": self.episode_cap.max_hours,
                    }
                }
            ),
            **(
                {}
                if self.peer_stop_rest is None
                else {
                    "rest_after_peer_stops": {
                        "legs": list(self.peer_stop_rest.legs),
                        "hours": self.peer_stop_rest.hours,
                        "min_stops": self.peer_stop_rest.min_stops,
                        "stop_frac": str(self.peer_stop_rest.stop_frac),
                    }
                }
            ),
            **(
                {}
                if self.open_risk is None
                else {
                    "open_risk_cap": {
                        "cap_pct": str(self.open_risk.cap_pct),
                        # 그림자 꼴은 선언이 있을 때만(없으면 그림자 없음 · 키 없음)
                        **(
                            {}
                            if self.open_risk.shadow_brake is None
                            else {"shadow_brake": self.open_risk.shadow_brake}
                        ),
                    }
                }
            ),
            **(
                {}
                if self.cluster_exit is None
                else {
                    "cluster_exit": {
                        "min_members": self.cluster_exit.min_members,
                        "loss_frac": str(self.cluster_exit.loss_frac),
                        "timeframe": self.cluster_exit.timeframe.value,
                        "check_bars": self.cluster_exit.check_bars,
                    }
                }
            ),
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> FundLeg:
        """저장본에서 되살린다.

        Args:
            data: `to_dict` 가 쓴 딕셔너리.

        Returns:
            다리.
        """
        raw_cap = data.get("notional_cap")
        raw_brake = data.get("drawdown_brake")
        raw_breadth = data.get("breadth_cap")
        raw_halt = data.get("halt_dd_at")  # 1.17.0 앞 저장본엔 없다 — 없으면 끔(그때 돌던 그대로)
        raw_limit = data.get("entry_limit")  # 1.23.0 앞 저장본엔 없다 — 없으면 끔
        raw_entry_cap = data.get("entry_cap")
        raw_peer = data.get("peer_open_max")  # T320 앞 저장본엔 없다 — 없으면 끔
        raw_boost = data.get("peer_open_boost")  # 1.36.0 앞 저장본엔 없다 — 없으면 끔
        boost: tuple[tuple[str, ...], int, Decimal] | None = None
        if isinstance(raw_boost, Mapping):
            body = cast("Mapping[str, Any]", raw_boost)
            boost = (
                tuple(str(item) for item in cast("Sequence[object]", body["legs"])),
                int(body["min"]),
                Decimal(str(body["mult"])),
            )
        peer = None
        if isinstance(raw_peer, Mapping):
            body = cast("Mapping[str, Any]", raw_peer)
            peer = (str(body["leg"]), int(body["count"]))
        limit = None
        if isinstance(raw_limit, Mapping):
            body = cast("Mapping[str, Any]", raw_limit)
            limit = EntryLimit(count=int(body["count"]), hours=int(body["hours"]))
        brake = None
        if isinstance(raw_brake, Mapping):
            body = cast("Mapping[str, Any]", raw_brake)
            raw_release = body.get("release")  # T985 앞 저장본엔 없다 — 없으면 풀기 없음
            release = None
            if isinstance(raw_release, Mapping):
                rel = cast("Mapping[str, Any]", raw_release)
                release = BrakeRelease(
                    breadth_min=int(rel["breadth_min"]),
                    alt_breadth_below=Decimal(str(rel["alt_breadth_below"])),
                    breadth_ma=int(rel["breadth_ma"]),
                    lag_days=int(rel["lag_days"]),
                    lag_rank_days=int(rel["lag_rank_days"]),
                )
            brake = DrawdownBrake(
                at=Decimal(str(body["at"])), scale=Decimal(str(body["scale"])), release=release
            )
        raw_guard = data.get("entry_risk_guard")  # T1004 앞 저장본엔 없다 — 없으면 끔
        guard = None
        if isinstance(raw_guard, Mapping):
            body = cast("Mapping[str, Any]", raw_guard)
            guard = EntryRiskGuard(maint_pct=Decimal(str(body["maint_pct"])))
        raw_cluster = data.get("cluster_risk_cap")  # T1004 앞 저장본엔 없다 — 없으면 끔
        cluster = None
        if isinstance(raw_cluster, Mapping):
            body = cast("Mapping[str, Any]", raw_cluster)
            cluster = ClusterRiskCap(
                cap_pct=Decimal(str(body["cap_pct"])),
                min_n=int(body["min_n"]),
                window_minutes=int(body["window_minutes"]),
            )
        breadth = None
        if isinstance(raw_breadth, Mapping):
            body = cast("Mapping[str, Any]", raw_breadth)
            breadth = BreadthCap(
                min=int(body["min"]), cap=Decimal(str(body["cap"])), bars=int(body.get("bars", 3))
            )
        raw_episode = data.get("episode_cap")  # T1275 앞 저장본엔 없다 — 없으면 끔
        episode = None
        if isinstance(raw_episode, Mapping):
            body = cast("Mapping[str, Any]", raw_episode)
            episode = EpisodeCap(gap_hours=body["gap_hours"], max_hours=body["max_hours"])
        raw_rest = data.get("rest_after_peer_stops")  # T1275 앞 저장본엔 없다 — 없으면 끔
        rest = None
        if isinstance(raw_rest, Mapping):
            body = cast("Mapping[str, Any]", raw_rest)
            rest = PeerStopRest(
                legs=tuple(str(item) for item in cast("Sequence[object]", body["legs"])),
                hours=body["hours"],
                min_stops=body["min_stops"],
                stop_frac=Decimal(str(body["stop_frac"])),
            )
        raw_open = data.get("open_risk_cap")  # T1275 앞 저장본엔 없다 — 없으면 끔
        open_risk = None
        if isinstance(raw_open, Mapping):
            body = cast("Mapping[str, Any]", raw_open)
            mode = body.get("shadow_brake")
            open_risk = OpenRiskCap(
                cap_pct=Decimal(str(body["cap_pct"])),
                shadow_brake=None if mode is None else str(mode),
            )
        raw_cx = data.get("cluster_exit")  # T1275 앞 저장본엔 없다 — 없으면 끔
        cluster_exit = None
        if isinstance(raw_cx, Mapping):
            body = cast("Mapping[str, Any]", raw_cx)
            cluster_exit = ClusterExit(
                min_members=body["min_members"],
                loss_frac=Decimal(str(body["loss_frac"])),
                timeframe=Timeframe(str(body["timeframe"])),
                check_bars=body["check_bars"],
            )
        return cls(
            playbook=str(data["playbook"]),
            attribution=str(data["attribution"]),
            symbols=tuple(str(item) for item in cast("Sequence[object]", data["symbols"])),
            leverage=Decimal(str(data["leverage"])),
            exposure=Decimal(str(data.get("exposure") or data["leverage"])),
            timeframe=str(data["timeframe"]),
            slots=int(data["slots"]),
            halt_after_stops=int(data.get("halt_after_stops", 0) or 0),
            notional_cap=None if raw_cap in (None, "") else Decimal(str(raw_cap)),
            notional_fit=bool(data.get("notional_fit", False)),
            drawdown_brake=brake,
            breadth_cap=breadth,
            halt_dd_at=None if raw_halt in (None, "") else Decimal(str(raw_halt)),
            isolated=bool(data.get("isolated", False)),  # 1.20 앞 저장본엔 없다 — 없으면 섞음
            entry_limit=limit,
            entry_cap=None if raw_entry_cap in (None, "") else Decimal(str(raw_entry_cap)),
            peer_open_max=peer,
            peer_open_boost=boost,
            risk_guard=guard,
            cluster_risk=cluster,
            # 엔진 다리 앞 저장본엔 없다 — 없으면 세션 다리(그때 돌던 그대로)
            engine=None if data.get("engine") in (None, "") else str(data["engine"]),
            # 엔진 값 앞 저장본엔 없다 — 없으면 빈 값(엔진 기본값 · 그때 돌던 그대로)
            engine_settings=(
                dict(cast("Mapping[str, Any]", data["engine_settings"]))
                if isinstance(data.get("engine_settings"), Mapping)
                else None
            ),
            episode_cap=episode,
            peer_stop_rest=rest,
            open_risk=open_risk,
            cluster_exit=cluster_exit,
        )


def declared_legs(
    wrapper: Playbook,
    books: Sequence[Playbook],
    scopes: Mapping[str, Sequence[str]],
    members: Sequence[str],
) -> tuple[FundLeg, ...]:
    """묶음 선언에서 다리들을 만든다 — `split_legs` 가 꺼져 있으면 빈 튜플(지금까지의 펀드).

    Args:
        wrapper: 펀드가 고른 매매법(묶음 항목).
        books: 선언된 매매법 전부.
        scopes: `{구성원 id: 종목들}` — `config/baskets.yml by_playbook`.
        members: 펀드의 종목.

    Returns:
        묶음에 적힌 순서의 다리들.

    Raises:
        LegError: 구성원 선언이 없거나 · 자리 배분이 아니거나 · 자리 수가 묶음과 다르거나 ·
            배율이 없거나 · 종목 범위가 없거나 · 어느 다리에도 안 속하는 펀드 종목이 있는 경우.

    Note:
        🔴 **자리 수는 묶음과 같아야 한다.** 멤버 예산은 펀드가 `총자본 ÷ 자리` 로 하나만 낸다 —
        다리마다 자리 수가 다르면 한 종목의 예산이 다리에 따라 달라져야 하는데 세션 예산은 하나다.
    """
    if not wrapper.split_legs:
        return ()
    by_id = {item.playbook_id: item for item in books}
    out: list[FundLeg] = []
    for name in wrapper.bundle:
        scope = [str(item) for item in scopes.get(name, ())]
        announced = getattr(by_id.get(name), "entry_announcement", None) is not None
        if not scope and announced:
            # ⭐ T1045 — 공지 사건 다리는 종목을 사건이 정한다(우주 점검이 사건 종목 판을 띄운다) —
            #    고정 범위가 없어도 종목 없는 다리로 만든다.
            out.append(_leg_of(wrapper, by_id, name, ()))
            continue
        if not scope:
            # 구성원 선언 검사가 먼저다(옛 순서) — 선언 없는 다리를 "범위 없음" 으로 말하지 않는다.
            _member_book(wrapper, by_id, name)
            raise LegError(f"{name} — 종목 범위(baskets.yml by_playbook.{name})가 없다")
        mine = tuple(symbol for symbol in members if symbol in set(scope))
        if not mine and announced:
            out.append(_leg_of(wrapper, by_id, name, ()))
            continue
        if not mine:
            _member_book(wrapper, by_id, name)
            raise LegError(f"{name} — 펀드 종목 중에 이 다리의 종목이 하나도 없다")
        out.append(_leg_of(wrapper, by_id, name, mine))
    covered = {symbol for leg in out for symbol in leg.symbols}
    orphans = [symbol for symbol in members if symbol not in covered]
    if orphans:
        raise LegError(f"어느 다리에도 안 속하는 종목이 있다: {', '.join(orphans)}")
    return tuple(out)


def redeclared_legs(
    wrapper: Playbook,
    books: Sequence[Playbook],
    stored: Sequence[FundLeg],
    *,
    append_new: bool = False,
) -> tuple[FundLeg, ...]:
    """돌던 펀드 다리를 **지금 선언 값으로** 다시 만든다 — 종목은 저장본 그대로 (411차 · 1.50.0).

    Args:
        wrapper: 펀드가 도는 묶음 매매법.
        books: 선언된 매매법 전부.
        stored: 저장본 다리들(종목 범위를 여기서 받는다).
        append_new: 저장본에 없는 구성원도 종목 없는 다리로 만든다(분기 우주 펀드만 · T973).

    Returns:
        묶음에 적힌 순서의 다리들 — 저장본에 없는 구성원(새 다리)은 빠진다(`refresh_legs` 는
        귀속 키로 짝짓고, 새 다리를 돌던 펀드에 붙이는 것은 갱신이 아니라 전환이다).

    Raises:
        LegError: 구성원 선언이 없거나 · 자리 배분이 아니거나 · 자리 수가 다르거나 · 배율이
            없는 경우.

    Note:
        🔴 `declared_legs` 는 종목 범위를 고정 바구니(`baskets.yml by_playbook`)에서 받아 펀드
        종목을 **다시 검사**한다. 분기 우주 펀드(T758)는 범위가 그 분기 스냅샷이라, 그 길로 다시
        만들면 "어느 다리에도 안 속하는 종목" 으로 거절되고 새 값이 안 들어간다 — 1.50.0 배포
        (2026-11-22 01:16 KST) 실계좌가 그랬다(`fund_legs_refresh_failed` · 나스닥 공포 조각이
        꺼진 채 되살아남). 갱신이 바꾸는 것은 계좌 층 값뿐이므로(종목 · 귀속은 저장본 ·
        `refresh_legs`) 범위 검사를 다시 하지 않고 저장본 범위를 그대로 쓴다.

        ⭐ T973 — `append_new` 면(분기 우주 펀드만) 저장본에 없는 구성원도 **종목 없는** 다리로
        만든다.
        종목은 우주 점검(`_universe_step` · `plan_rotation`)이 스냅샷과 지금 세션 세트를 맞대며
        붙인다 —
        평평한 판은 새 세트로 다시 띄우고(RESPAWN), 포지션이 있는 판은 평평해진 뒤 띄운다. 종목을
        처음부터
        넣으면 "이미 싣고 있다" 로 읽혀 다시 띄우지 않는다.
    """
    if not wrapper.split_legs:
        return ()
    by_id = {item.playbook_id: item for item in books}
    mine = {leg.playbook: leg.symbols for leg in stored}
    return tuple(
        _leg_of(wrapper, by_id, name, mine.get(name, ()))
        for name in wrapper.bundle
        if name in mine or append_new
    )


def _member_book(wrapper: Playbook, by_id: Mapping[str, Playbook], name: str) -> Playbook:
    """묶음 구성원 선언 — 다리가 될 수 있는지(자리 배분 · 자리 수 · 배율)까지 본다.

    Raises:
        LegError: 선언이 없거나 다리 조건을 못 채운다.
    """
    book = by_id.get(name)
    if book is None:
        raise LegError(f"{wrapper.playbook_id}.bundle 의 {name!r} 선언이 없다")
    if book.weight_mode != "slots" or book.slots <= 0:
        raise LegError(f"{name} — 다리는 자리 배분(weight_mode: slots · slots)이어야 한다")
    if book.slots != wrapper.slots:
        raise LegError(f"{name}.slots {book.slots} 가 묶음의 자리 수 {wrapper.slots} 와 다르다")
    if book.leverage is None or book.leverage <= 0:
        raise LegError(f"{name} — 다리는 leverage 를 선언해야 한다")
    return book


def _leg_of(
    wrapper: Playbook,
    by_id: Mapping[str, Playbook],
    name: str,
    symbols: tuple[str, ...],
) -> FundLeg:
    """구성원 선언 하나 → 다리 하나(종목은 받은 그대로 · `declared_legs` · `redeclared_legs` 공용).

    Raises:
        LegError: 구성원 선언이 다리 조건을 못 채우거나 짝 다리 선언이 틀렸다.
    """
    book = _member_book(wrapper, by_id, name)
    leverage = book.leverage
    if leverage is None:  # _member_book 이 이미 막는다 — 타입 좁히기
        raise LegError(f"{name} — 다리는 leverage 를 선언해야 한다")
    peer: tuple[str, int] | None = None
    if book.entry_peer_open_max is not None:
        cap = book.entry_peer_open_max
        peer_book = by_id.get(cap.leg)
        if peer_book is None or cap.leg not in wrapper.bundle or cap.leg == name:
            raise LegError(
                f"{name}.entry_peer_open_max.leg {cap.leg!r} — 같은 묶음의 다른 구성원이 아니다"
            )
        peer = (peer_book.attribution, cap.count)
    boost: tuple[tuple[str, ...], int, Decimal] | None = None
    if book.entry_peer_open_boost is not None:
        spec = book.entry_peer_open_boost
        attrs: list[str] = []
        for peer_name in spec.legs:
            boost_book = by_id.get(peer_name)
            if boost_book is None or peer_name not in wrapper.bundle or peer_name == name:
                raise LegError(
                    f"{name}.entry_peer_open_boost.legs {peer_name!r} — "
                    "같은 묶음의 다른 구성원이 아니다"
                )
            attrs.append(boost_book.attribution)
        boost = (tuple(attrs), spec.min, spec.mult)
    for target in book.yield_to:
        # T1045 — 양보 받는 다리를 오타로 적으면 양보가 조용히 안 돈다(규칙 #8).
        if target not in wrapper.bundle or target == name:
            raise LegError(f"{name}.yield_to {target!r} — 같은 묶음의 다른 구성원이 아니다")
    rest: PeerStopRest | None = None
    if book.rest_after_peer_stops is not None:
        # T1275 — 지켜볼 다리를 오타로 적으면 쉼이 조용히 덜 돈다(규칙 #8) — 귀속 키로 바꾼다.
        spec = book.rest_after_peer_stops
        watched: list[str] = []
        for peer_name in spec.legs:
            peer_book = by_id.get(peer_name)
            if peer_book is None or peer_name not in wrapper.bundle or peer_name == name:
                raise LegError(
                    f"{name}.rest_after_peer_stops.legs {peer_name!r} — "
                    "같은 묶음의 다른 구성원이 아니다"
                )
            watched.append(peer_book.attribution)
        rest = replace(spec, legs=tuple(watched))
    cx = book.cluster_exit
    if cx is not None and cx.timeframe is not book.timeframe:
        # T1275 — 결정 봉을 묶는 축이 진입 축과 다르면 무리가 조용히 틀리게 묶인다(규칙 #8).
        raise LegError(
            f"{name}.cluster_exit.timeframe {cx.timeframe.value} — 진입 축"
            f" {book.timeframe.value} 와 같아야 한다(결정 봉을 그 축으로 묶는다)"
        )
    return FundLeg(
        playbook=book.playbook_id,
        attribution=book.attribution,
        symbols=symbols,
        leverage=leverage,
        exposure=leverage if book.leg_exposure is None else book.leg_exposure,
        timeframe=book.timeframe.value,
        slots=book.slots if book.leg_slots is None else book.leg_slots,
        halt_after_stops=book.halt_after_stops,
        notional_cap=book.notional_cap,
        notional_fit=book.notional_fit,
        drawdown_brake=book.drawdown_brake,
        breadth_cap=book.breadth_cap,
        halt_dd_at=book.entry_fund_dd_max,
        isolated=book.drawdown_isolated,
        entry_limit=book.entry_limit,
        entry_cap=book.entry_exposure_cap,
        peer_open_max=peer,
        peer_open_boost=boost,
        risk_guard=book.entry_risk_guard,
        cluster_risk=book.cluster_risk_cap,
        engine=book.engine,
        engine_settings=(None if book.engine_settings is None else dict(book.engine_settings)),
        episode_cap=book.episode_cap,
        peer_stop_rest=rest,
        open_risk=book.open_risk_cap,
        cluster_exit=cx,
    )


def refresh_legs(
    stored: Sequence[FundLeg], declared: Sequence[FundLeg]
) -> tuple[tuple[FundLeg, ...], tuple[str, ...]]:
    """돌던 펀드의 다리 **계좌 층 값**을 선언에서 다시 읽는다 (411차 · 다리 개정 번호가 오를 때만).

    저장본이 선언을 이기는 원칙(T286 · T291)의 **명시적 예외**다 — 묶음 매매법이 `legs_revision` 을
    올렸을 때만 불린다. 종목(`symbols`)과 귀속 키(`attribution`)는 저장본 그대로다: 종목은 사람이
    바구니에서 고친 것이고, 귀속 키가 바뀌면 펀드 문이 모든 진입을 막는다.

    Args:
        stored: 저장본 다리들.
        declared: 지금 선언으로 만든 다리들.

    Returns:
        (새 다리들, 바뀐 다리 설명). 선언에 없는 귀속 키의 다리는 그대로 둔다(설명에 적는다).
    """
    by = {leg.attribution: leg for leg in declared}
    out: list[FundLeg] = []
    notes: list[str] = []
    for leg in stored:
        fresh = by.get(leg.attribution)
        if fresh is None:
            out.append(leg)
            notes.append(f"{leg.attribution}: 선언에 같은 귀속 키가 없어 저장본 그대로")
            continue
        made = replace(fresh, symbols=leg.symbols)
        if made != leg:
            notes.append(f"{leg.attribution}: {leg.to_dict()} → {made.to_dict()}")
        out.append(made)
    return tuple(out), tuple(notes)


def new_member_legs(stored: Sequence[FundLeg], declared: Sequence[FundLeg]) -> tuple[FundLeg, ...]:
    """선언에 새로 든 구성원의 다리 — 저장본에 같은 매매법 id 가 없는 것만 · 종목 없이 (T973).

    Args:
        stored: 저장본 다리들.
        declared: 지금 선언으로 만든 다리들(`redeclared_legs(append_new=True)`).

    Returns:
        붙일 다리들(묶음 순서). 종목은 우주 점검이 판을 띄울 때 붙는다.

    Note:
        매매법 id 로 가른다 — 귀속 키(버전)만 바뀐 다리는 새 다리가 아니다(`refresh_legs` 가
        저장본을 그대로 둔다). 귀속 키로 가르면 같은 다리가 두 번 붙는다.
    """
    have = {leg.playbook for leg in stored}
    return tuple(replace(leg, symbols=()) for leg in declared if leg.playbook not in have)


def isolated_attributions(legs: Sequence[FundLeg]) -> frozenset[str]:
    """브레이크에서 뺀 다리들의 귀속 키 (420차)."""
    return frozenset(leg.attribution for leg in legs if leg.isolated)


def legs_on(legs: Sequence[FundLeg], symbol: str) -> tuple[FundLeg, ...]:
    """그 종목에 실리는 다리들 — 묶음에 적힌 순서."""
    return tuple(leg for leg in legs if symbol in leg.symbols)


def member_playbook(legs: Sequence[FundLeg], symbol: str) -> str:
    """그 종목의 세션에 실을 매매법 이름 — `a+b`(세션 세트 문법).

    Args:
        legs: 펀드의 다리들.
        symbol: 종목.

    Returns:
        그 종목을 가진 다리들의 id 를 `+` 로 이은 것.

    Raises:
        LegError: 그 종목을 가진 다리가 없다.
    """
    mine = legs_on(legs, symbol)
    if not mine:
        raise LegError(f"{symbol} 은 어느 다리의 종목도 아니다")
    return "+".join(leg.playbook for leg in mine)


def member_leverage(legs: Sequence[FundLeg], symbol: str) -> Decimal:
    """그 종목의 세션(거래소) 배율 — 실린 다리들의 최댓값.

    Raises:
        LegError: 그 종목을 가진 다리가 없다.
    """
    mine = legs_on(legs, symbol)
    if not mine:
        raise LegError(f"{symbol} 은 어느 다리의 종목도 아니다")
    return max(leg.leverage for leg in mine)


def leg_gate(
    ports: Mapping[str, object],
    legs: Sequence[FundLeg],
    drawdown: Callable[[], Decimal],
    memory: FundMemory | None = None,
    capital: Callable[[], Decimal] | None = None,
    closing: Callable[[datetime], frozenset[str]] | None = None,
) -> LegGate:
    """다리마다 문을 세워 하나로 묶는다.

    Args:
        ports: 펀드 조정자의 `{종목: 포트}` — 복사하지 않는다(종목을 넣고 빼면 문도 따라간다).
        legs: 펀드의 다리들.
        drawdown: 펀드의 고점 대비 낙폭(0~1) — 브레이크나 낙폭 끄기(`halt_dd_at`)를
            선언한 다리만 쓴다.
        memory: 조정자의 펀드 기억(T1275) — 판을 건너 상태를 드는 선언(사건 상한 · 짝 다리 손절
            몰림)만 쓴다. 그 선언이 있는데 없으면 문을 만들 때 멈춘다.
        capital: 지금 펀드 총자본을 주는 함수(T1275) — 열린 위험 합 상한을 선언한 다리만 쓴다(매번
            읽는다 · 값을 복사하면 첫 값에 얼어붙는다). 그 선언이 있는데 없으면 문을 만들 때 멈춘다.
        closing: 걸린 무리의 구성원 매매 id 를 주는 함수(T1275 D · 무리 단위 청산 책) — 열린 위험
            합 상한을 선언한 다리의 문이 그 매매를 열린 위험에서 뺀다(결정 B-5). None = 뺄 것 없음.

    Returns:
        다리별 문.

    Note:
        줄여서 진입의 허용 하한은 단일 문과 같은 규칙(다리 배율 ÷ 4)이다.
    """
    gates: dict[str, SlotGate] = {}
    by_attr = {leg.attribution: leg for leg in legs}
    for leg in legs:
        brake = leg.drawdown_brake
        breadth = leg.breadth_cap
        watch = brake is not None or leg.halt_dd_at is not None
        peer_ports: LegPorts | None = None
        peer_max = 0
        if leg.peer_open_max is not None:
            peer_attr, peer_max = leg.peer_open_max
            peer_leg = by_attr.get(peer_attr)
            # 짝 다리가 저장본에 없으면(묶음을 바꿔 되살림) 모르는 채 세지 않는다 — 빈 범위로 센다.
            scope: frozenset[str] = frozenset() if peer_leg is None else frozenset(peer_leg.symbols)
            peer_ports = LegPorts(ports, peer_attr, scope)
        boost_ports: tuple[LegPorts, ...] = ()
        boost_min, boost_mult = 0, Decimal(1)
        if leg.peer_open_boost is not None:
            boost_attrs, boost_min, boost_mult = leg.peer_open_boost
            # 짝 다리가 저장본에 없으면 빈 범위 — 보유 수는 범위와 무관하게 그 다리 기록을 센다.
            boost_ports = tuple(
                LegPorts(
                    ports,
                    attr,
                    frozenset() if by_attr.get(attr) is None else frozenset(by_attr[attr].symbols),
                )
                for attr in boost_attrs
            )
        gates[leg.attribution] = SlotGate(
            ports=LegPorts(ports, leg.attribution, frozenset(leg.symbols)),
            slots=leg.slots,
            halt_after_stops=leg.halt_after_stops,
            notional_cap=leg.notional_cap,
            notional_fit=leg.notional_fit,
            min_grant=leg.exposure / Decimal(4),
            drawdown=drawdown if watch else None,
            brake_at=Decimal(0) if brake is None else brake.at,
            brake_scale=Decimal(1) if brake is None else brake.scale,
            brake_release=None if brake is None else brake.release,
            breadth_min=0 if breadth is None else breadth.min,
            breadth_cap=None if breadth is None else breadth.cap,
            halt_dd_at=Decimal(0) if leg.halt_dd_at is None else leg.halt_dd_at,
            entry_limit=0 if leg.entry_limit is None else leg.entry_limit.count,
            entry_window_hours=24 if leg.entry_limit is None else leg.entry_limit.hours,
            entry_cap=leg.entry_cap,
            peer_ports=peer_ports,
            peer_open_max=peer_max,
            boost_ports=boost_ports,
            boost_open_min=boost_min,
            boost_mult=boost_mult,
            risk_guard=leg.risk_guard,
            cluster_risk=leg.cluster_risk,
            memory=memory,
            leg_key=leg.attribution,
            episode_cap=leg.episode_cap,
            peer_stop_rest=leg.peer_stop_rest,
            peer_stop_ports=(
                ()
                if leg.peer_stop_rest is None
                else tuple(
                    # 범위는 폭에만 쓰인다 — 닫힌 기록은 범위와 무관하게 그 다리 기록을 센다.
                    LegPorts(
                        ports,
                        attr,
                        frozenset()
                        if by_attr.get(attr) is None
                        else frozenset(by_attr[attr].symbols),
                    )
                    for attr in leg.peer_stop_rest.legs
                )
            ),
            open_risk=leg.open_risk,
            capital=None if leg.open_risk is None else capital,
            # T1275 B-5 — 같은 때 무리 청산이 닫는 구성원은 열린 위험 합에서 뺀다.
            open_risk_skip=None if leg.open_risk is None else closing,
        )
    return LegGate(gates)


def watched_hours(legs: Sequence[FundLeg]) -> dict[str, int]:
    """다른 다리가 손절 몰림으로 지켜보는 다리 → 가장 긴 창(시간) (T1275 · 펀드 기억 `watch`).

    Args:
        legs: 펀드의 다리들.

    Returns:
        `{지켜보는 다리 귀속 키: 창 시간}`. 쉼 선언이 없으면 빈 딕셔너리(떼어진 판을 안 옮긴다).
    """
    out: dict[str, int] = {}
    for leg in legs:
        rule = leg.peer_stop_rest
        if rule is None:
            continue
        for attr in rule.legs:
            out[attr] = max(out.get(attr, 0), rule.hours)
    return out


def brake_view(
    legs: Sequence[FundLeg],
    drawdown: Decimal,
    *,
    fund_brake: DrawdownBrake | None = None,
    own_pnl: bool,
    names: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """지금 **브레이크가 걸려 있나** — 화면 · 프로브가 읽는 한 덩어리 (사용자 2026-10-09).

    Args:
        legs: 펀드의 다리들(저장본). 비어 있으면 `fund_brake` 하나로 본다.
        drawdown: 브레이크가 보는 낙폭(0~1 · `Coordinator.brake_drawdown`).
        fund_brake: 다리 없는 펀드의 브레이크 선언. 다리가 있으면 안 읽는다.
        own_pnl: 참이면 낙폭 출처가 **매매법 실현만**(브레이크 원장 · T387)이다 — 같은
            계좌의 수동 매매 · 입출금은 안 들어간다. 거짓이면 펀드 원장(계좌 총액 앵커).
        names: 다리 귀속 키 → 짧은 이름. 없으면 매매법 id.

    Returns:
        `{source, drawdown_pct, engaged, scale, recover_pct, legs}`.
        `scale` = 지금 신규 진입에 곱해지는 가장 작은 배수(안 걸리면 "1") ·
        `recover_pct` = 고점으로 돌아가는 데 필요한 실현 수익률(%) ·
        `legs` = 다리마다 `{playbook, name, at, scale, engaged, isolated}`
        (브레이크 없는 다리는 `at` None).

    Note:
        사용자 2026-10-09 — 수동 매매로 100 달러쯤 잃고 "브레이크가 걸려 있나" 물었다.
        그날 펀드 원장 낙폭 41.6% · 브레이크 원장 0% 였는데 화면엔 계좌 낙폭 하나뿐이라
        둘이 같은 것으로 읽혔다. 걸림 판정은 다리 문과 **같은 자**(`drawdown_scale` ·
        엄격 부등호)다 — 화면이 따로 세면 문과 화면이 갈린다. 판단은 없다(읽어 적을 뿐).
    """
    dd = max(drawdown, Decimal(0))
    rows: list[dict[str, Any]] = []
    scales: list[Decimal] = []

    def row(key: str, name: str, brake: DrawdownBrake | None, isolated: bool) -> None:
        now = Decimal(1) if brake is None else drawdown_scale(dd, brake.at, brake.scale)
        if brake is not None and not isolated:
            scales.append(now)
        rows.append(
            {
                "playbook": key,
                "name": name,
                "at": None if brake is None else str(brake.at),
                "scale": None if brake is None else str(brake.scale),
                "engaged": now != 1 and not isolated,
                "isolated": isolated,
            }
        )

    if legs:
        for leg in legs:
            label = (
                (names or {}).get(leg.attribution)
                or (names or {}).get(leg.playbook)
                or leg.playbook
            )
            row(leg.attribution, label, leg.drawdown_brake, leg.isolated)
    elif fund_brake is not None:
        row("", "펀드", fund_brake, False)
    scale = min(scales) if scales else Decimal(1)
    recover = (
        None if dd <= 0 or dd >= 1 else (Decimal(1) / (Decimal(1) - dd) - Decimal(1)) * Decimal(100)
    )
    return {
        "source": "own_pnl" if own_pnl else "fund",
        "drawdown_pct": str(dd * Decimal(100)),
        "engaged": scale != 1,
        "scale": str(scale),
        "recover_pct": None if recover is None else str(recover),
        "legs": rows,
    }
