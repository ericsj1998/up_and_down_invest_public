"""표준 매매 줄 · 안 든 판단 줄 (T1259 · 순수 · 읽는 쪽).

실계좌 기록은 여러 곳에 흩어져 있다(원장 · 주문 · 보정 기록 · 사건 · 앱 로그 · 거래소). 옛 줄을
고치지 않고 **읽을 때 한 꼴로 편다** — 매매 한 건 = `TradeRow` · 안 든 판단 한 건 = `HeldRow`.

못 채우는 칸은 지어내지 않는다: 값이 없으면 None 이고 보고서가 "못 채움" 으로 적는다. 실계좌 러너가
매매 단위로 남기지 않는 값(신호 봉 시각 · 통과한 문의 값 대 문턱 · 크기 배수 사슬 · 진입 때 브레이크
상태 · 전환 익절의 세부 규칙 · 손절 이동 이력)은 이 층이 채울 수 없다(`UNFILLABLE`).

"규칙대로 · 결함 의심" 한 칸은 **규칙이 시킨 대로 됐나**만 말한다 — 그 매매가 좋았나 · 그 규칙이
맞나는 말하지 않는다(판정 아님 · 사용자 2026-12-08).
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Any, cast

from updown.orchestration.live_review.attribution import TradeMoney, fill_basis, money_of
from updown.orchestration.live_review.snapshot import (
    Extras,
    Snapshot,
    Trade,
    blended_entry,
    dec,
    when,
)

KST_OFFSET = timedelta(hours=9)

MODEL_COST_PCT = 0.16
"""수수료 기록이 없을 때 쓰는 왕복 비용 %(Gate 실계좌 실측 · T860). 쓴 줄은 "모형 비용" 표시."""
R_FLOOR = -1.25
"""R 이 이보다 아래면 계획 위험보다 크게 잃은 것 — 표시 값(추론: 정상 손절은 R -0.92 ~ -1.04)."""
SIGN_MIN_PCT = 0.5
"""손익 부호 ↔ 값 움직임 부호를 견줄 때, 순 % 가 이보다 작으면 안 본다(비용 근처의 잡음)."""
SLIP_STOP_PCT = Decimal("0.3")
"""손절 체결이 손절가보다 이만큼(%) 넘게 불리하면 표시 — `check.SLIP_STOP_WARN` 과 같은 값."""
FILL_BP = 30.0
"""진입 체결가가 원장보다 이만큼(bp) 넘게 다르면 표시 — `check.FILL_BP_WARN` 과 같은 값."""
LEV_OVER = Decimal(2)
LEV_UNDER = Decimal("0.5")
"""체결 배율 ÷ 계획 배율이 이 밖이면 표시 — `check.LEV_OVER` · `check.LEV_UNDER` 와 같은 값."""
MATCH_WINDOW = timedelta(seconds=180)
"""막힌 후보 사건(적힌 시각)과 앱 로그 막힘 사건을 잇는 시각 창 — 같은 걸음 안에서 적힌다."""

RULE_OUTCOMES = frozenset(
    {"손절", "전환 익절", "마감 청산", "반익반본", "레벨 이탈", "확인 실패", "목표 익절"}
)
"""규칙이 닫은 청산 까닭 이름(원장 `outcome`). 이 밖(강제청산 · 취소 · 이관)은 규칙대로가 아니다."""
SYSTEM_ACTORS = frozenset({"시스템", "system", ""})
UNFILLABLE = (
    "신호 봉 시각",
    "통과한 문의 값 대 문턱",
    "크기 배수 사슬 각 항",
    "진입 때 낙폭 브레이크 상태",
    "전환 익절의 세부 규칙",
    "손절 이동 이력",
)
"""읽는 쪽이 채울 수 없는 칸 — 실계좌 코드가 남겨야 한다(T1259 §7-4 · 배포 필요)."""

VERDICT_OK = "규칙대로"
VERDICT_DEFECT = "결함 의심"
VERDICT_UNKNOWN = "못 가름"


@dataclass(frozen=True, slots=True)
class GateFit:
    """펀드 문이 크기를 바꾼 기록 — 앱 로그 `session_entry_gate_fit`(매매 id 없음 · 판 + 봉)."""

    want: str
    granted: str
    by: str
    ambiguous: bool
    """같은 판 · 같은 봉에 그 사건이 여럿이라 어느 것인지 못 가른다."""


@dataclass(frozen=True, slots=True)
class TradeRow:
    """매매 한 건 = 한 줄. 없는 값은 None(보고서가 "못 채움" 으로 적는다)."""

    trade_id: str
    run_key: str
    symbol: str
    playbook: str
    direction: str
    actor: str
    placed_at: datetime | None
    fill_at: datetime | None
    closed_at: datetime | None
    evidence: str
    planned_entry: Decimal | None
    entry: Decimal | None
    fill_gap_pct: float | None
    """체결 평단이 계획 진입가보다 불리한 정도 %(+ 가 불리)."""
    initial_stop: Decimal | None
    last_stop: Decimal | None
    stop_moved: bool | None
    stop_dist_pct: float | None
    target: Decimal | None
    leverage: Decimal | None
    filled_leverage: Decimal | None
    margin_used: Decimal | None
    contracts: int | None
    budget: Decimal | None
    wanted_contracts: Decimal | None
    sent_contracts: Decimal | None
    plan_risk_pct: float | None
    """계획 위험 = 손절 거리 % x 배율(판 예산 대비 %)."""
    fit: GateFit | None
    exit_price: Decimal | None
    stop_slip_pct: float | None
    outcome: str
    exit_roles: tuple[str, ...]
    close_path: str
    pnl: Decimal | None
    pnl_source: str
    net_pct: float | None
    cost_is_model: bool
    r: float | None
    r_on_last_stop: bool
    """처음 손절이 없어 마지막 손절로 R 을 셌다(옮긴 매매면 R 이 틀어진다)."""
    defects: tuple[str, ...]
    notes: tuple[str, ...]
    verdict: str
    """닫힌 매매만: 규칙대로 · 결함 의심 · 못 가름. 열린 매매는 빈 문자열."""

    @property
    def is_loss(self) -> bool:
        """손실 매매인가 — 돈(손익)이 있으면 돈으로, 없으면 순 % 로."""
        if self.pnl is not None:
            return self.pnl < 0
        return self.net_pct is not None and self.net_pct < 0


def net_pct_of(
    *,
    is_long: bool,
    entry: Decimal | None,
    exit_price: Decimal | None,
    half_price: Decimal | None,
    notional: Decimal | None,
    fee: Decimal | None,
    funding: Decimal | None,
) -> tuple[float | None, bool]:
    """건당 순 % = 방향 x 값 움직임(반익은 절반씩) - 수수료 ÷ 명목 - 펀딩 ÷ 명목.

    연구 엔진의 순 %(비용 뒤 값 움직임)와 같은 자로 재려는 값이다 — 돈(USDT)과 달리 크기를 안 본다.

    Args:
        is_long: 롱인가.
        entry: 체결 평단.
        exit_price: 청산가.
        half_price: 반익 가격(없으면 None).
        notional: 명목(증거금 x 체결 배율). 없으면 수수료 · 펀딩을 % 로 못 바꾼다.
        fee: 실제 수수료(USDT). None 이면 모형 비용을 쓴다.
        funding: 낸 펀딩(USDT · 낸 쪽이 +).

    Returns:
        (순 %, 모형 비용을 썼나). 진입 · 청산가가 없으면 (None, False).
    """
    if entry is None or exit_price is None or entry == 0:
        return None, False
    out = (exit_price + half_price) / 2 if half_price is not None else exit_price
    move = float((out - entry) / entry) * 100
    gross = move if is_long else -move
    model = fee is None or notional is None or notional <= 0
    if model or notional is None or fee is None:
        return gross - MODEL_COST_PCT, True
    cost = float(abs(fee) / notional) * 100
    fund = float((funding or Decimal(0)) / notional) * 100
    return gross - cost - fund, False


def _notional(
    margin: Decimal | None, filled: Decimal | None, plan: Decimal | None
) -> Decimal | None:
    lev = filled or plan
    if margin is None or lev is None:
        return None
    return margin * lev


def _scaled(notional: Decimal | None, scale: Decimal) -> Decimal | None:
    return None if notional is None else notional * scale


def _pct(a: Decimal | None, b: Decimal | None) -> float | None:
    if a is None or b is None or b == 0:
        return None
    return float((a / b - 1) * 100)


def _payload(event: Mapping[str, Any]) -> Mapping[str, Any] | None:
    p: object = event.get("payload")
    return cast("Mapping[str, Any]", p) if isinstance(p, Mapping) else None


def _dicts(v: object) -> list[dict[str, Any]]:
    rows = cast("list[object]", v) if isinstance(v, list) else []
    return [cast("dict[str, Any]", x) for x in rows if isinstance(x, dict)]


def _fits(events: Sequence[Mapping[str, Any]]) -> dict[tuple[str, datetime], list[GateFit]]:
    out: dict[tuple[str, datetime], list[GateFit]] = {}
    for e in events:
        if e.get("event_type") != "session_entry_gate_fit":
            continue
        p = _payload(e)
        if p is None:
            continue
        at = when(p.get("at"))
        run = str(p.get("run") or "")
        if at is None or not run:
            continue
        fit = GateFit(
            str(p.get("want", "")), str(p.get("granted", "")), str(p.get("by", "")), False
        )
        out.setdefault((run, at), []).append(fit)
    return out


def _defects(
    t: Trade,
    m: TradeMoney,
    row_r: float | None,
    net: float | None,
    fill_bp: float | None,
    slip: Decimal | None,
    filled_entry: bool,
) -> list[str]:
    out: list[str] = []
    if t.outcome == "강제청산":
        out.append("강제청산")
    if slip is not None and slip > SLIP_STOP_PCT:
        out.append(f"손절 체결이 손절가보다 {float(slip):.2f}% 불리")
    if fill_bp is not None and abs(fill_bp) > FILL_BP:
        out.append(f"진입 체결가가 원장보다 {fill_bp:+.0f}bp")
    if t.leverage and t.filled_leverage:
        ratio = t.filled_leverage / t.leverage
        if ratio >= LEV_OVER or ratio <= LEV_UNDER:
            out.append(f"체결 배율이 계획의 {float(ratio):.1f} 배")
    if t.closed and m.source != "exchange":
        out.append("거래소 닫힌 포지션 기록과 못 맞춤")
    if m.pnl is not None and net is not None and abs(net) > SIGN_MIN_PCT and float(m.pnl) * net < 0:
        out.append(f"손익 부호({float(m.pnl):+.2f} USDT)와 값 움직임 부호(순 {net:+.2f}%)가 반대")
    if row_r is not None and row_r < R_FLOOR:
        out.append(f"R {row_r:+.2f} — 계획 위험보다 크게 잃음")
    if t.actor not in SYSTEM_ACTORS:
        out.append(f"행위자 {t.actor}")
    if t.outcome == "취소" and filled_entry:
        out.append("취소인데 진입 체결 기록이 있음")
    return out


def trade_rows(snap: Snapshot, extras: Extras, since: datetime) -> list[TradeRow]:
    """최근 매매(진입이 기간 안이거나 아직 열림)를 표준 줄로 편다.

    Args:
        snap: 스냅샷(원장 · 주문 · 사건 · 거래소).
        extras: 덤프 9 절 재료(처음 손절 · 계획 진입가 · 청산 근거). 없는 파일은 None.
        since: 기간 시작(UTC).

    Returns:
        진입 시각 순 `TradeRow` 목록.
    """
    closes = _dicts(snap.exchange.get("position_close"))
    finished = _dicts(snap.exchange.get("finished_orders"))
    run_key = {r.id: r.key for r in snap.runs}
    fits = _fits(snap.events)
    out: list[TradeRow] = []
    for t in snap.trades:
        if t.opened_at is None or (t.opened_at < since and t.closed_at is not None):
            continue
        m = money_of(t, closes)
        fb = fill_basis(t, finished)
        fill_bp = float((fb[0] / t.entry - 1) * 10000) if fb is not None and t.entry else None
        plus = (extras.plus or {}).get(t.trade_id, {})
        cal = (extras.calibration or {}).get(t.trade_id, {})
        initial = dec(plus.get("initial_stop"))
        planned_entry = dec(cal.get("intended_price"))
        if planned_entry is None:
            planned_entry = next(
                (
                    o.price
                    for o in snap.orders
                    if o.trade_id == t.trade_id
                    and o.run_id == t.run_id
                    and o.role.startswith("진입")
                ),
                None,
            )
        gap = _pct(t.entry, planned_entry)
        if gap is not None and not t.is_long:
            gap = -gap
        stop0 = initial or t.planned_stop
        dist = None
        if t.entry and stop0 is not None and t.entry != stop0:
            dist = float(abs(t.entry - stop0) / t.entry) * 100
        add_n, add_px = dec(plus.get("add_contracts")), dec(plus.get("add_fill"))
        first_n = None if t.contracts is None else Decimal(t.contracts)
        avg, scale = blended_entry(t.entry, first_n, add_n, add_px)
        r = None
        if t.closed and t.exit_price is not None and avg and dist:
            move = float((t.exit_price - avg) / avg) * 100
            r = (move if t.is_long else -move) / dist
        net, model = (None, False)
        if t.closed:
            net, model = net_pct_of(
                is_long=t.is_long,
                entry=avg,
                exit_price=t.exit_price,
                half_price=t.half_price,
                notional=_scaled(_notional(t.margin_used, t.filled_leverage, t.leverage), scale),
                fee=t.fee_actual,
                funding=t.funding_paid,
            )
        slip: Decimal | None = None
        if t.closed and t.planned_stop and t.exit_price is not None and "손절" in t.outcome:
            raw = (t.exit_price / t.planned_stop - 1) * 100
            slip = -raw if t.is_long else raw
        key = run_key.get(t.run_id, "")
        hits = fits.get((key, t.placed_at), []) if t.placed_at is not None else []
        fit = (
            None if not hits else GateFit(hits[0].want, hits[0].granted, hits[0].by, len(hits) > 1)
        )
        roles = tuple(
            o.role
            for o in snap.orders
            if o.trade_id == t.trade_id
            and o.run_id == t.run_id
            and o.status == "filled"
            and not o.role.startswith(("진입", "불타기"))
        )
        basis = (extras.close_basis or {}).get(t.trade_id, {})
        defects = _defects(t, m, r, net, fill_bp, slip, fb is not None)
        notes: list[str] = []
        if avg is not None and avg != t.entry:
            notes.append(
                f"불타기 {add_n} 계약 @{_px(add_px)} — 평단 {float(avg):,.4f} 로 순 % · R 을 셈"
            )
        if model and t.closed:
            notes.append("모형 비용")
        if initial is None and t.planned_stop is not None:
            notes.append("처음 손절 없음(마지막 손절로 셈)")
        if fit is not None and fit.ambiguous:
            notes.append("펀드 문 맞춤 모호")
        verdict = ""
        if t.closed:
            if defects:
                verdict = VERDICT_DEFECT
            elif m.pnl is None or r is None or t.outcome not in RULE_OUTCOMES:
                verdict = VERDICT_UNKNOWN
            else:
                verdict = VERDICT_OK
        cal_extra: dict[str, Any] = cal.get("extra") or {}
        budget = dec(cal_extra.get("equity"))
        out.append(
            TradeRow(
                trade_id=t.trade_id,
                run_key=key,
                symbol=t.symbol,
                playbook=t.playbook,
                direction="롱" if t.is_long else "숏",
                actor=t.actor,
                placed_at=t.placed_at,
                fill_at=fb[1] if fb is not None else None,
                closed_at=t.closed_at,
                evidence=extras.evidence.get(t.trade_id, ""),
                planned_entry=planned_entry,
                entry=t.entry,
                fill_gap_pct=gap,
                initial_stop=initial,
                last_stop=t.planned_stop,
                stop_moved=None
                if initial is None or t.planned_stop is None
                else initial != t.planned_stop,
                stop_dist_pct=dist,
                target=t.planned_target,
                leverage=t.leverage,
                filled_leverage=t.filled_leverage,
                margin_used=t.margin_used,
                contracts=t.contracts,
                budget=budget,
                wanted_contracts=dec(cal.get("wanted_contracts")),
                sent_contracts=dec(cal.get("sent_contracts")),
                plan_risk_pct=None
                if dist is None or t.leverage is None
                else dist * float(t.leverage),
                fit=fit,
                exit_price=t.exit_price,
                stop_slip_pct=None if slip is None else float(slip),
                outcome=t.outcome,
                exit_roles=roles,
                close_path=str(basis.get("path") or ""),
                pnl=m.pnl,
                pnl_source=m.source,
                net_pct=net,
                cost_is_model=model,
                r=r,
                r_on_last_stop=initial is None,
                defects=tuple(defects),
                notes=tuple(notes),
                verdict=verdict,
            )
        )
    floor = datetime.min.replace(tzinfo=since.tzinfo)
    return sorted(out, key=lambda x: x.placed_at or floor)


@dataclass(frozen=True, slots=True)
class LossSummary:
    """손실 매매 요약 — "손실 N 건 = 규칙대로 N · 결함 의심 N · 못 가름 N"."""

    closed: int
    losses: int
    by_rule: int
    defect: int
    unknown: int


def loss_summary(rows: Sequence[TradeRow]) -> LossSummary:
    """닫힌 매매 가운데 손실 매매를 판정 칸으로 센다.

    Args:
        rows: 표준 매매 줄.

    Returns:
        닫힌 건수 · 손실 건수 · 판정 칸별 손실 건수.
    """
    closed = [r for r in rows if r.verdict]
    losses = [r for r in closed if r.is_loss]
    c = Counter(r.verdict for r in losses)
    return LossSummary(
        len(closed), len(losses), c[VERDICT_OK], c[VERDICT_DEFECT], c[VERDICT_UNKNOWN]
    )


# ── 안 든 판단 ────────────────────────────────────────────────────────────

_META_KEYS = frozenset({"note", "run", "market", "symbol", "at", "playbook", "book"})


@dataclass(frozen=True, slots=True)
class HeldRow:
    """안 들어간 판단 한 건 = 한 줄(`event_logs` `session_candidate_blocked` + 앱 로그의 값)."""

    at: datetime | None
    symbol: str
    leg: str
    direction: str
    code: str
    entry: str
    stop: str
    exposure: str
    size_mult: str
    values: str
    """막은 문이 남긴 값(앱 로그 막힘 사건을 판 + 시각으로 맞춤). 없으면 빈 문자열 = "못 채움"."""


def _held_event_fits(code: str, event_type: str, payload: Mapping[str, Any]) -> bool:
    tail = code.split(":", 1)[-1]
    if "rule" in payload:
        return str(payload.get("rule")) == tail
    if event_type == "session_entry_gate_held":
        return code.startswith("gate:") and str(payload.get("why", tail)) == tail
    return tail in event_type or tail.removesuffix("_hold") in event_type


def held_rows(snap: Snapshot, since: datetime) -> list[HeldRow]:
    """막힌 후보 사건을 표준 줄로 — 앱 로그 막힘 사건(`session_entry_*_held`)에서 값을 붙인다.

    Args:
        snap: 스냅샷(`blocked` = `event_logs` · `events` = 앱 로그).
        since: 기간 시작(UTC).

    Returns:
        봉 시각 순 `HeldRow`. 덤프에 막힌 후보 파일이 없으면 빈 목록.
    """
    by_run: dict[str, list[tuple[datetime, str, Mapping[str, Any]]]] = {}
    for e in snap.events:
        et = str(e.get("event_type") or "")
        p = _payload(e)
        if not (et.startswith("session_entry_") and et.endswith("_held")) or p is None:
            continue
        ts = when(e.get("ts"))
        if ts is not None:
            by_run.setdefault(str(p.get("run") or ""), []).append((ts, et, p))
    out: list[HeldRow] = []
    for b in snap.blocked or []:
        ts, at = when(b.get("ts")), when(b.get("at"))
        if ts is None or ts < since:
            continue
        code = str(b.get("code") or "")
        best: tuple[timedelta, Mapping[str, Any]] | None = None
        for ets, et, p in by_run.get(str(b.get("run") or ""), []):
            pat = when(p.get("at"))
            gap = timedelta(0) if pat is not None and pat == at else abs(ets - ts)
            if gap > MATCH_WINDOW or not _held_event_fits(code, et, p):
                continue
            if best is None or gap < best[0]:
                best = (gap, p)
        values = ""
        if best is not None:
            values = " · ".join(
                f"{k}={str(v)[:60]}"
                for k, v in best[1].items()
                if k not in _META_KEYS and v is not None
            )
        out.append(
            HeldRow(
                at=at,
                symbol=str(b.get("symbol") or ""),
                leg=str(b.get("playbook_id") or b.get("leg") or ""),
                direction=str(b.get("direction") or ""),
                code=code,
                entry=str(b.get("entry") or ""),
                stop=str(b.get("stop") or ""),
                exposure=str(b.get("exposure") or ""),
                size_mult=str(b.get("size_mult") or ""),
                values=values,
            )
        )
    floor = datetime.min.replace(tzinfo=since.tzinfo)
    return sorted(out, key=lambda x: x.at or floor)


def app_held_counts(snap: Snapshot, since: datetime) -> Counter[str]:
    """앱 로그 쪽 막힘 사건 수(사건 이름 · 규칙 이름) — 사건 기록(`blocked`)과 나란히 본다.

    `blocked` 는 같은 봉 · 종목 · 다리 · 방향 · 코드를 한 번만 남기고 순환 창이 50 건이라, 앱 로그
    수와 다를 수 있다(2026-12 분석에서 숏 문 막힘을 3 건으로 읽었다가 앱 로그에서 22 건을 찾았다).

    Args:
        snap: 스냅샷(`events` = 앱 로그).
        since: 기간 시작(UTC).

    Returns:
        `사건 이름:규칙 이름` → 건수.
    """
    out: Counter[str] = Counter()
    for e in snap.events:
        et = str(e.get("event_type") or "")
        if not (et.startswith("session_entry_") and et.endswith("_held")):
            continue
        ts = when(e.get("ts"))
        if ts is None or ts < since:
            continue
        p = _payload(e)
        rule = "" if p is None else str(p.get("rule") or p.get("why") or "")
        out[f"{et.removeprefix('session_entry_')}{':' + rule if rule else ''}"] += 1
    return out


# ── 그리기 ────────────────────────────────────────────────────────────────


def _kst(at: datetime | None) -> str:
    return "—" if at is None else (at + KST_OFFSET).strftime("%m-%d %H:%M")


def _n(v: Decimal | float | None, nd: int = 2, sign: bool = False) -> str:
    if v is None:
        return "못 채움"
    return f"{float(v):+,.{nd}f}" if sign else f"{float(v):,.{nd}f}"


def _px(v: Decimal | None) -> str:
    return "못 채움" if v is None else f"{v.normalize():f}"


def _table(head: Sequence[str], rows: Sequence[Sequence[str]]) -> list[str]:
    out = ["| " + " | ".join(head) + " |", "|" + "---|" * len(head)]
    out += ["| " + " | ".join(c.replace("|", "/") for c in r) + " |" for r in rows]
    return out


def defect_lines(rows: Sequence[TradeRow]) -> list[str]:
    """'먼저 볼 것' 에 올릴 줄 — 결함 의심 매매마다 한 줄.

    Args:
        rows: 표준 매매 줄.

    Returns:
        마크다운 줄 목록(결함 의심이 없으면 빈 목록).
    """
    return [
        f"- ⚠️ 표준 줄 {r.symbol} {r.playbook.split('@')[0]} {_kst(r.placed_at)} KST — 결함 의심: "
        + " · ".join(r.defects)
        for r in rows
        if r.verdict == VERDICT_DEFECT
    ]


def render_standard(
    rows: Sequence[TradeRow],
    held: Sequence[HeldRow],
    app_counts: Mapping[str, int],
    extras: Extras,
    days: int,
) -> list[str]:
    """`check.md` 4 절(표준 매매 줄) · 5 절(안 든 판단 요약).

    Args:
        rows: 표준 매매 줄.
        held: 안 든 판단 줄.
        app_counts: 앱 로그 쪽 막힘 사건 수(`app_held_counts`).
        extras: 덤프 9 절 재료 — 없는 파일을 머리말에 적는다.
        days: 기간(일).

    Returns:
        마크다운 줄 목록.
    """
    s = loss_summary(rows)
    missing = [
        name
        for name, got in (
            ("처음 손절(trades_plus)", extras.plus),
            ("계획 진입가 · 쓸 돈(calibration)", extras.calibration),
            ("청산 근거(close_basis)", extras.close_basis),
        )
        if got is None
    ]
    out = [
        f"## 4. 표준 매매 줄(최근 {days}일 · T1259)",
        "",
        "> 매매 한 건 = 한 줄 — 흩어진 기록(원장 · 주문 · 보정 기록 · 사건 · 앱 로그 · 거래소)을"
        " 읽을 때 한 꼴로 편 것. 시각 KST. **판정 칸은 '규칙이 시킨 대로 됐나' 만 말한다**"
        "(좋은 매매였나 · 규칙이 맞나는 말하지 않는다).",
        f"> 읽는 쪽이 채울 수 없는 칸(실계좌 코드가 남겨야 함): {' · '.join(UNFILLABLE)}.",
    ]
    if missing:
        out.append(
            f"> ⚠️ 이 스냅샷에 없는 재료(옛 덤프): {' · '.join(missing)} — 그 칸은 '못 채움'."
        )
    out += [
        "",
        f"- **닫힌 {s.closed} 건 · 손실 {s.losses} 건 = 규칙대로 {s.by_rule}"
        f" · 결함 의심 {s.defect} · 못 가름 {s.unknown}**",
        "",
    ]
    head = (
        "판정 시각",
        "종목",
        "다리",
        "방향",
        "계획가 → 체결(불리 %)",
        "처음 손절(거리 %) → 마지막",
        "배율(체결) · 증거금 · 계약",
        "쓸 돈 · 원함 → 보냄",
        "계획 위험 %",
        "펀드 문(원함 → 받음 · 장치)",
        "청산(까닭 · 주문 · 근거)",
        "청산가",
        "순 %",
        "R",
        "손익(출처)",
        "판정",
        "표시",
    )
    table: list[list[str]] = []
    for r in rows:
        stop = (
            "못 채움"
            if r.initial_stop is None
            else f"{_px(r.initial_stop)}({_n(r.stop_dist_pct)}%)"
        )
        moved = (
            ""
            if r.stop_moved is None
            else (" → " + _px(r.last_stop) if r.stop_moved else " → 그대로")
        )
        fit = (
            "기록 없음" if r.fit is None else f"{r.fit.want[:7]} → {r.fit.granted[:7]} · {r.fit.by}"
        )
        close = " · ".join(x for x in (r.outcome, "/".join(r.exit_roles), r.close_path) if x)
        table.append(
            [
                _kst(r.placed_at),
                r.symbol,
                r.playbook,
                r.direction,
                f"{_px(r.planned_entry)} → {_px(r.entry)}({_n(r.fill_gap_pct, 3, True)})",
                stop + moved,
                f"{_n(r.leverage)}({_n(r.filled_leverage)}) · {_n(r.margin_used)} · "
                f"{'못 채움' if r.contracts is None else r.contracts}",
                f"{_n(r.budget)} · {_n(r.wanted_contracts, 1)} → {_n(r.sent_contracts, 0)}",
                _n(r.plan_risk_pct),
                fit,
                close,
                "—" if r.exit_price is None else _px(r.exit_price),
                "—" if not r.verdict else _n(r.net_pct, 2, True),
                "—" if not r.verdict else _n(r.r, 2, True),
                "—(열림)" if not r.verdict else f"{_n(r.pnl, 2, True)}({r.pnl_source})",
                r.verdict or "보유중",
                " · ".join((*r.defects, *r.notes)) or "—",
            ]
        )
    out += _table(head, table) if table else ["- 기간 안 매매 없음."]
    out += ["", "근거 글(탐지기 문장 그대로 · 값이 문장 안에 있다):", ""]
    out += [
        f"- {_kst(r.placed_at)} {r.symbol} `{r.trade_id[:8]}` — {r.evidence[:220] or '없음'}"
        for r in rows
    ]
    by: dict[str, list[HeldRow]] = {}
    for h in held:
        by.setdefault(h.code, []).append(h)
    with_values = sum(1 for h in held if h.values)
    out += [
        "",
        f"## 5. 안 든 판단 요약(최근 {days}일 · T1259)",
        "",
        "> 안 들어간 판단 한 건 = 한 줄(`event_logs` 막힌 후보 + 앱 로그의 값)."
        " 사건이 안 남는 막힘(보유 중이라 자리 없음 · 한 종목 한 방향 · 룰이 막은 후보"
        " · 판이 없던 동안)은 여기 없다.",
        "",
        f"- 사건 기록 {len(held)} 줄 · 그 가운데 막은 문의 값이 붙은 줄 {with_values}"
        f"({(with_values / len(held) * 100) if held else 0:.0f}%)"
        " — 나머지는 값이 어디에도 안 남는다(못 채움).",
        "",
    ]
    rows5 = [
        [
            code,
            str(len(items)),
            " · ".join(sorted({h.leg for h in items}))[:120],
            str(len({h.symbol for h in items})),
            _kst(max((h.at for h in items if h.at), default=None)),
            next((h.values for h in reversed(items) if h.values), "못 채움")[:160],
        ]
        for code, items in sorted(by.items(), key=lambda kv: -len(kv[1]))
    ]
    out += (
        _table(("막은 문", "건수", "다리", "종목 수", "마지막 봉", "값(보기 · 마지막 줄)"), rows5)
        if rows5
        else ["- 막힌 후보 기록 없음."]
    )
    if app_counts:
        out += [
            "",
            "앱 로그 쪽 막힘 사건 수(사건 기록과 나란히"
            " — 사건 기록은 같은 봉 · 같은 코드를 한 번만 남긴다): "
            + " · ".join(f"{k} {v}" for k, v in sorted(app_counts.items(), key=lambda kv: -kv[1])),
        ]
    return out


def standard_json(rows: Sequence[TradeRow], held: Sequence[HeldRow]) -> dict[str, Any]:
    """기계가 읽을 표준 줄 — `check.json` 의 `standard` 칸.

    Args:
        rows: 표준 매매 줄.
        held: 안 든 판단 줄.

    Returns:
        JSON 으로 적을 사전(요약 · 못 채우는 칸 · 매매 줄 · 막은 문별 건수).
    """
    s = loss_summary(rows)

    def _one(r: TradeRow) -> dict[str, Any]:
        return {
            "trade_id": r.trade_id,
            "run": r.run_key,
            "symbol": r.symbol,
            "playbook": r.playbook,
            "direction": r.direction,
            "placed_at": r.placed_at.isoformat() if r.placed_at else None,
            "fill_at": r.fill_at.isoformat() if r.fill_at else None,
            "closed_at": r.closed_at.isoformat() if r.closed_at else None,
            "planned_entry": None if r.planned_entry is None else str(r.planned_entry),
            "entry": None if r.entry is None else str(r.entry),
            "fill_gap_pct": r.fill_gap_pct,
            "initial_stop": None if r.initial_stop is None else str(r.initial_stop),
            "last_stop": None if r.last_stop is None else str(r.last_stop),
            "stop_moved": r.stop_moved,
            "stop_dist_pct": r.stop_dist_pct,
            "plan_risk_pct": r.plan_risk_pct,
            "fit": None
            if r.fit is None
            else {"want": r.fit.want, "granted": r.fit.granted, "by": r.fit.by},
            "outcome": r.outcome,
            "exit_roles": list(r.exit_roles),
            "close_path": r.close_path,
            "pnl": None if r.pnl is None else str(r.pnl),
            "pnl_source": r.pnl_source,
            "net_pct": r.net_pct,
            "r": r.r,
            "verdict": r.verdict,
            "defects": list(r.defects),
            "notes": list(r.notes),
            "evidence": r.evidence,
        }

    return {
        "summary": {
            "closed": s.closed,
            "losses": s.losses,
            "by_rule": s.by_rule,
            "defect": s.defect,
            "unknown": s.unknown,
        },
        "unfillable": list(UNFILLABLE),
        "trades": [_one(r) for r in rows],
        "held_by_code": dict(Counter(h.code for h in held)),
    }
