"""무리 단위 청산 펀드 책 (T1275 D · 설계 §3-6 ②) — 판들을 건너 무리를 묶고 값을 모아 묻는다.

스스로 판단하지 않는다(orchestration 입주 조건): 구성원 · 종가 같은 **사실**을 포트에서 모아
결정 층 `decision.cluster_exit.cluster_check` 에 묻고, 답을 펀드 기억(`ClusterState`)에 적어
어느 판이 물어도 같은 답을 준다. 세션은 이 책의 답만 받아 신호 청산으로 나간다
(`Session._cluster_exit`).

## 같은 답 조건(측정 엔진과)
- 무리 = 같은 결정 봉(주문 시각을 다리 축으로 내림)에 **든** 이 다리 매매 ≥ `min_members`.
- 기준 = 결정 봉 종가 · 점검 = 결정 봉 마감 뒤 축 봉 끝(1 ~ `check_bars`) · 무리 위험 = 셋업
  손절(β 앞).
- 무리마다 한 번 — 걸린 뒤 남은 열린 구성원은 묻는 대로 닫는다(늦게 묻는 판도 같은 답).

## 실계좌가 다르게 하는 자리(설계 §2-6 · §11-4)
- 판마다 따로 걷는다 — 묻는 순간 다른 구성원 판이 그 봉을 아직 못 받았으면 모름(다시 묻는다) ·
  같은 점검에서 먼저 닫힌 구성원은 판이 먼저 걸었을 때만 닫힌 몫으로 보인다(아니면 그 점검 종가).
- 닫는 값 = 걸음 봉 종가(기록) · 러너 시장가(실제) — 측정은 점검 봉 종가.
"""

from __future__ import annotations

import contextlib
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Protocol, runtime_checkable

from updown.analysis.playbook.types import ClusterExit
from updown.common.domain.instrument import Timeframe
from updown.common.logging.setup import get_logger
from updown.decision.cluster_exit import (
    ClusterCall,
    ClusterCheck,
    ClusterMember,
    MemberMark,
    cluster_check,
    due_check,
)
from updown.decision.portfolio_rules import stop_distance_pct
from updown.marketdata.ingest.timeframes import interval
from updown.orchestration.rebalancer.memory import ClusterState
from updown.orchestration.walkforward.ledger import (
    Actor,
    Direction,
    Outcome,
    TradeRecord,
    member_pnl,
)

_logger = get_logger(__name__)

NOTE_PREFIX = "cluster_exit:"
"""무리 청산으로 닫힌 기록의 `note` 머리 — 뒤에 결정 봉 ISO(되살리기 열쇠)."""


@runtime_checkable
class ClusterSource(Protocol):
    """무리 구성원 · 종가를 줄 수 있는 판 포트 — `SessionBridge` 가 구현한다."""

    def cluster_records_of(self, leg: str, start: datetime, end: datetime) -> list[TradeRecord]:
        """그 다리의 든 시스템 매매 가운데 주문 시각이 `[start, end)` 인 것."""
        ...

    def record_of(self, trade_id: str) -> TradeRecord | None:
        """그 매매 기록 지금 값."""
        ...

    def close_at(self, frame: Timeframe, end: datetime) -> Decimal | None:
        """그 축에서 `end` 에 끝난 봉의 종가(받은 봉에서만)."""
        ...


def _floor(at: datetime, span: timedelta) -> datetime:
    """`at` 을 축 경계로 내린다(UTC 기준 · 1H · 4H 경계는 UTC 정시)."""
    epoch = datetime(1970, 1, 1, tzinfo=at.tzinfo)
    return at - (at - epoch) % span


@dataclass(slots=True)
class ClusterExitBook:
    """다리들의 무리 단위 청산을 판정하는 책 — 모든 판이 같은 것 하나를 본다(배선이 끼운다).

    Attributes:
        ports: 펀드 조정자의 `{종목: 포트}` — 복사하지 않는다(종목을 넣고 빼면 따라간다).
        rules: `{다리 귀속 키: 선언}` — 선언한 다리만.
        slots: `{다리 귀속 키: 자리 수}` — 무게(허용 노출 ÷ 자리)의 분모.
        state: 펀드 기억의 책 칸(`FundMemory.cluster`) — 배선이 다시 돌아도 남는다.
    """

    ports: Mapping[str, object]
    rules: Mapping[str, ClusterExit]
    slots: Mapping[str, int]
    state: ClusterState

    def __post_init__(self) -> None:
        """자리가 없으면 무게를 못 잰다 — 만들 때 멈춘다(#8)."""
        for leg in self.rules:
            if self.slots.get(leg, 0) <= 0:
                raise ValueError(f"{leg} — 무리 단위 청산은 자리 수가 있어야 한다(무게의 분모)")

    def wants_setup_stop(self, leg: str) -> bool:
        """그 다리 기록에 셋업 손절을 적어야 하나 — 선언한 다리만."""
        return leg in self.rules

    def cluster_verdict(self, record: TradeRecord, now: datetime) -> ClusterCall | None:
        """보유 매매 하나의 무리 답.

        Args:
            record: 묻는 판의 보유 기록.
            now: 묻는 판이 본 마지막 봉 끝(지금까지 닫힌 시각).

        Returns:
            답 — 걸렸으면 `hit` 참(늦게 물어도 같은 답) · 모르면 `hit` None. 선언 없는 다리 · 사람
            매매 · 무리가 아님 · 점검 창 밖이면 None.
        """
        rule = self.rules.get(record.playbook)
        if rule is None or record.actor is not Actor.SYSTEM:
            return None
        span = interval(rule.timeframe)
        bar = _floor(record.placed_at, span)
        key = (record.playbook, bar)
        done = self.state.done.get(key)
        if done is not None:
            return ClusterCall(True, bar, done[0], done[1])
        due = due_check(bar, span, rule.check_bars, now)
        if due is None:
            return None
        h, at = due
        seen = self.state.seen.get((record.playbook, bar, at))
        if seen is not None:
            return seen
        members = self._members(record.playbook, bar, span, rule)
        if members is None:
            return None
        rebuilt = self._rebuilt(key, bar, members, at)
        if rebuilt is not None:
            return rebuilt
        facts = self._facts(record.playbook, bar, span, at, members)
        if facts is None:
            self._count("unknown")
            return ClusterCall(None, bar, at)
        cluster, marks = facts
        check = cluster_check(cluster, marks, rule.loss_frac)
        if check is None:
            self._count("unknown")
            return ClusterCall(None, bar, at)
        call = ClusterCall(check.hit, bar, at, check)
        self.state.seen[(record.playbook, bar, at)] = call
        self._count("checks")
        if check.hit:
            self.state.done[key] = (at, check)
            self._note_hit(record.playbook, bar, h, at, check, cluster, marks)
        self._forget_old(now)
        return call

    def closing_ids(self, at: datetime) -> frozenset[str]:
        """걸린 무리의 구성원 매매 id — 열린 위험 합에서 뺄 것(T1275 결정 B-5 · 문이 부른다).

        Args:
            at: 진입하려는 봉의 시각(문이 받는 값) — 그보다 오래 전에 끝난 점검 창의 무리는 안 본다.

        Returns:
            걸린 무리 구성원 id(닫혔든 아니든 — 문은 열린 매매 가운데 이 id 만 뺀다).

        Note:
            측정은 같은 시각 무리 점검을 새 진입보다 먼저 본다. 실계좌는 판마다 따로 걸어 그 시각의
            답이 아직 없을 수 있다 — 그때는 구성원을 열린 위험에 센다(더 작게 드는 쪽).
        """
        out: set[str] = set()
        for (leg, bar), _hit in self.state.done.items():
            rule = self.rules.get(leg)
            if rule is None:
                continue
            span = interval(rule.timeframe)
            if at > bar + span * (rule.check_bars + 2):
                continue
            ids = self.state.members.get((leg, bar))
            if ids:
                out.update(tid for _, tid in ids)
        return frozenset(out)

    def stats(self) -> dict[str, object]:
        """관측 — 수(`counts`)와 걸린 무리 줄(`hits`) 사본(관측 규약 · 재현 결과)."""
        return {"counts": dict(self.state.counts), "hits": list(self.state.hits)}

    # ── 사실 모으기 ─────────────────────────────────────────────────────────

    def _members(
        self, leg: str, bar: datetime, span: timedelta, rule: ClusterExit
    ) -> tuple[tuple[str, str], ...] | None:
        """결정 봉의 구성원(종목 · 매매 id) — 첫 점검 때 한 번 모아 기억 · 무리가 아니면 None."""
        key = (leg, bar)
        if key in self.state.members:
            return self.state.members[key]
        found: list[tuple[str, str]] = []
        for symbol, port in self.ports.items():
            if not isinstance(port, ClusterSource):
                continue
            found.extend(
                (symbol, item.trade_id) for item in port.cluster_records_of(leg, bar, bar + span)
            )
        members = tuple(sorted(found)) if len(found) >= rule.min_members else None
        self.state.members[key] = members
        if members is not None:
            self._count("formed")
        return members

    def _record(self, symbol: str, trade_id: str) -> TradeRecord | None:
        port = self.ports.get(symbol)
        return port.record_of(trade_id) if isinstance(port, ClusterSource) else None

    def _rebuilt(
        self,
        key: tuple[str, datetime],
        bar: datetime,
        members: tuple[tuple[str, str], ...],
        at: datetime,
    ) -> ClusterCall | None:
        """원장 `note` 로 걸림을 되살린다(재기동 · 리더 교체 뒤 · 기억이 비었을 때)."""
        mark = f"{NOTE_PREFIX}{bar.isoformat()}"
        for symbol, tid in members:
            item = self._record(symbol, tid)
            if item is not None and item.note == mark:
                self.state.done[key] = (at, None)
                self._count("rebuilt")
                return ClusterCall(True, bar, at, None)
        return None

    def _facts(
        self,
        leg: str,
        bar: datetime,
        span: timedelta,
        at: datetime,
        members: tuple[tuple[str, str], ...],
    ) -> tuple[list[ClusterMember], dict[str, MemberMark]] | None:
        """구성원 판정 재료 · 열린 구성원 종가 — 하나라도 모르면 None(판정 안 함 · 다시 묻는다)."""
        slots = Decimal(self.slots[leg])
        rule = self.rules[leg]
        cluster: list[ClusterMember] = []
        marks: dict[str, MemberMark] = {}
        for symbol, tid in members:
            item = self._record(symbol, tid)
            if item is None or item.setup_stop is None:
                return None
            # 점검 시각까지 닫힌 구성원만 닫힌 몫 — 점검 뒤에 닫힌 것은 그 점검엔 열려 있었다.
            closed = (
                item.outcome is not Outcome.OPEN
                and item.closed_at is not None
                and item.closed_at < at
            )
            value: Decimal | None = None
            if closed:
                budget = item.margin_used
                if budget is None or budget <= 0:
                    return None
                value = member_pnl(item) / (budget * slots)
            # 불타기 몫은 점검 시각보다 앞서 정해진 것만(측정: 같은 시각 점검이 불타기보다 먼저).
            add = (
                item.add_exposure
                if item.add_exposure > 0 and item.add_at is not None and item.add_at < at
                else Decimal(0)
            )
            cluster.append(
                ClusterMember(
                    trade_id=tid,
                    side=1 if item.direction is Direction.LONG else -1,
                    weight=item.leverage / slots,
                    stop_pct=stop_distance_pct(item.entry, item.setup_stop),
                    add_weight=add / slots,
                    closed=closed,
                    closed_value=value,
                )
            )
            if closed:
                continue
            port = self.ports.get(symbol)
            if not isinstance(port, ClusterSource):
                return None
            base = port.close_at(rule.timeframe, bar + span)
            now = port.close_at(rule.timeframe, at)
            if base is None or now is None:
                return None
            marks[tid] = MemberMark(
                base=base, now=now, add_base=item.add_price if add > 0 else None
            )
        return cluster, marks

    # ── 관측 ────────────────────────────────────────────────────────────────

    def _count(self, name: str) -> None:
        self.state.counts[name] = self.state.counts.get(name, 0) + 1

    def _note_hit(
        self,
        leg: str,
        bar: datetime,
        h: int,
        at: datetime,
        check: ClusterCheck,
        cluster: list[ClusterMember],
        marks: Mapping[str, MemberMark],
    ) -> None:
        """걸린 무리 한 줄 — 관측 규약(무리 크기 · 걸린 시간 · 값 ÷ 위험 · 그 점검 종가)."""
        self._count("hit")
        row: dict[str, object] = {
            "leg": leg,
            "bar": bar.isoformat(),
            "at": at.isoformat(),
            "h": h,
            "members": check.members,
            "open": check.open,
            "value": str(check.value),
            "risk": str(check.risk),
            "ratio": None if check.ratio is None else str(check.ratio),
            # 닫을 구성원의 점검 봉 종가 — 실제 체결가와 견줄 값(측정 엔진이 닫은 값)
            "closes": {m.trade_id: str(marks[m.trade_id].now) for m in cluster if not m.closed},
        }
        self.state.hits.append(row)
        with contextlib.suppress(Exception):
            _logger.info("fund_cluster_exit", payload=row)

    def _forget_old(self, now: datetime) -> None:
        """오래된 점검 답을 버린다 — 점검 창이 다 지난 무리의 `seen`(구성원 · 걸림은 남긴다)."""
        if len(self.state.seen) < 4096:
            return
        for key in list(self.state.seen):
            leg, bar, _at = key
            rule = self.rules.get(leg)
            span = timedelta(hours=1) if rule is None else interval(rule.timeframe)
            limit = 24 if rule is None else rule.check_bars
            if now > bar + span * (limit + 2):
                del self.state.seen[key]
