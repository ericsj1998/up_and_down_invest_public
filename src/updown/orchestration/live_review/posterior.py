"""다리별 기대 대 실계좌 — 연구 기대값(사전)과 실계좌 매매(증거)를 무게로 섞는다 (T1259 · 순수).

**보는 값이다.** 이 값으로 다리를 끄거나 줄이는 규칙은 없다 — 실계좌 러너는 이 모듈을 모른다.

섞는 식(분산을 안다고 둔 정규 근사): 사후 기대 = (무게 x 연구 평균 + 실계좌 건수 x 실계좌 평균) ÷
(무게 + 건수) · 띠 = 건당 흩어짐 ÷ √(무게 + 건수).
"무게" 는 연구 기대값을 실계좌 몇 건어치로 믿느냐다.

꼬리: 건당 순 % 는 큰 매매 몇에 평균이 달려 있어, 연구 분포의 아래 · 위 문턱으로 잘라 낸 값을 쓰고
(윈저화) 같은 문턱을 실계좌에도 댄다. 그래서 이 표의 기대값은 가늠자이지 수익 예측이 아니다.
"""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from statistics import NormalDist
from typing import Any, cast

import yaml

from updown.orchestration.live_review.snapshot import ClosedTrade, blended_entry
from updown.orchestration.live_review.standard import net_pct_of

Z80 = 1.2816
"""10 ~ 90% 띠의 z."""
Z_DETECT = 1.2816 + 0.8416
"""최소 기록 길이 — 거짓 경보 10% · 놓침 20%(한쪽)."""
DEFAULT_WEIGHT = 30.0
DEFAULT_SIDE_WEIGHTS = (10.0, 100.0)
DEFAULT_MIN_N = 30
DEFAULT_P_POS = 0.20
DEFAULT_BINOM = 0.05
DEFAULT_BINOM_MIN_N = 5
EXCLUDED_OUTCOMES = frozenset({"취소", "이관", "대기", "보유중"})
_NORMAL = NormalDist()


@dataclass(frozen=True, slots=True)
class Prior:
    """다리 하나의 연구 기대값 — `config/live_review_prior.yml` 한 줄."""

    leg: str
    label: str
    n: float
    per_year: float
    mean: float
    sd: float
    lo: float
    hi: float
    wmean: float
    wsd: float
    win: float
    share_mean: float | None
    unit_ok: bool
    """건당 순 % 로 기대를 세울 수 있나 — 순 % 평균과 계좌 몫의 부호가 갈리는 다리는 False."""


@dataclass(frozen=True, slots=True)
class Settings:
    """표의 무게 · 표시 문턱(보는 값 · 사전 파일에서 읽고 없으면 기본값)."""

    weight: float = DEFAULT_WEIGHT
    side_weights: tuple[float, ...] = DEFAULT_SIDE_WEIGHTS
    min_n: int = DEFAULT_MIN_N
    p_pos: float = DEFAULT_P_POS
    binom: float = DEFAULT_BINOM
    binom_min_n: int = DEFAULT_BINOM_MIN_N


def _float(v: object, default: float = 0.0) -> float:
    try:
        return float(str(v))
    except (TypeError, ValueError):
        return default


def read_priors(text: str) -> tuple[dict[str, Prior], Settings, str]:
    """사전 파일을 읽는다.

    Args:
        text: `config/live_review_prior.yml` 본문.

    Returns:
        (다리 이름 → `Prior`, 무게 · 표시 문턱, 출처 한 줄).
    """
    doc_raw: object = yaml.safe_load(text) or {}
    doc = cast("dict[str, Any]", doc_raw) if isinstance(doc_raw, dict) else {}
    legs_raw: object = doc.get("legs") or {}
    legs = cast("dict[str, Any]", legs_raw) if isinstance(legs_raw, dict) else {}
    out: dict[str, Prior] = {}
    for leg, row_raw in legs.items():
        if not isinstance(row_raw, dict):
            continue
        row = cast("dict[str, Any]", row_raw)
        share = row.get("share_mean")
        out[str(leg)] = Prior(
            leg=str(leg),
            label=str(row.get("label") or leg),
            n=_float(row.get("n")),
            per_year=_float(row.get("per_year")),
            mean=_float(row.get("mean")),
            sd=_float(row.get("sd")),
            lo=_float(row.get("lo")),
            hi=_float(row.get("hi")),
            wmean=_float(row.get("wmean")),
            wsd=_float(row.get("wsd")),
            win=_float(row.get("win")),
            share_mean=None if share is None else _float(share),
            unit_ok=bool(row.get("unit_ok", True)),
        )
    flags_raw: object = doc.get("flags") or {}
    flags = cast("dict[str, Any]", flags_raw) if isinstance(flags_raw, dict) else {}
    side_raw: object = doc.get("side_weights") or DEFAULT_SIDE_WEIGHTS
    side = cast("list[Any]", side_raw) if isinstance(side_raw, (list, tuple)) else []
    settings = Settings(
        weight=_float(doc.get("weight"), DEFAULT_WEIGHT),
        side_weights=tuple(_float(x) for x in side),
        min_n=int(_float(flags.get("min_n"), DEFAULT_MIN_N)),
        p_pos=_float(flags.get("p_pos"), DEFAULT_P_POS),
        binom=_float(flags.get("binom"), DEFAULT_BINOM),
        binom_min_n=int(_float(flags.get("binom_min_n"), DEFAULT_BINOM_MIN_N)),
    )
    return out, settings, str(doc.get("source") or "")


@dataclass(frozen=True, slots=True)
class Obs:
    """실계좌 매매 한 건(증거) — 순 % · 진입 날(UTC) · 판 버전 · 어림 손익."""

    net_pct: float
    day: str
    version: str
    cost_is_model: bool
    pnl: float | None


def evidence_of(closed: Sequence[ClosedTrade]) -> dict[str, list[Obs]]:
    """닫힌 매매를 다리별 증거로 — 취소 · 이관은 빼고 같은 매매 id 는 한 번만(마지막 줄).

    Args:
        closed: 전 기간 닫힌 매매 요약(`trades_all.tsv`).

    Returns:
        다리 이름(`@` 앞) → `Obs` 목록(진입 시각 순).
    """
    last: dict[str, ClosedTrade] = {}
    for t in closed:
        if t.outcome in EXCLUDED_OUTCOMES:
            continue
        last[t.trade_id] = t
    out: dict[str, list[Obs]] = {}
    for t in sorted(last.values(), key=lambda x: (x.opened_at is None, x.opened_at)):
        lev = t.filled_leverage or t.leverage
        avg, scale = blended_entry(t.entry, t.contracts, t.add_contracts, t.add_fill)
        notional = (
            t.margin_used * lev * scale if t.margin_used is not None and lev is not None else None
        )
        net, model = net_pct_of(
            is_long=t.is_long,
            entry=avg,
            exit_price=t.exit_price,
            half_price=t.half_price,
            notional=notional,
            fee=t.fee_actual,
            funding=t.funding_paid,
        )
        if net is None:
            continue
        pnl = None if notional is None else net / 100 * float(notional)
        version = t.playbook.split("@", 1)[1] if "@" in t.playbook else ""
        day = t.opened_at.strftime("%Y-%m-%d") if t.opened_at else ""
        out.setdefault(t.leg, []).append(Obs(net, day, version, model, pnl))
    return out


def clip(x: float, lo: float, hi: float) -> float:
    """윈저화 — 문턱 밖 값을 문턱으로.

    Args:
        x: 값.
        lo: 아래 문턱.
        hi: 위 문턱.

    Returns:
        문턱 안으로 잘라 낸 값.
    """
    return min(max(x, lo), hi)


def mix(
    prior_mean: float, unit_sd: float, weight: float, xs: Sequence[float]
) -> tuple[float, float]:
    """사전과 증거를 무게로 섞는다.

    Args:
        prior_mean: 연구 평균.
        unit_sd: 건당 흩어짐(연구 값).
        weight: 사전 무게(실계좌 몇 건어치).
        xs: 실계좌 값들.

    Returns:
        (사후 평균, 사후 흩어짐).
    """
    n = len(xs)
    total = weight + n
    if total <= 0:
        return prior_mean, float("inf")
    mean = (weight * prior_mean + sum(xs)) / total
    return mean, unit_sd / math.sqrt(total)


def p_positive(mean: float, sd: float) -> float:
    """기대가 0 위일 확률(정규 근사).

    Args:
        mean: 사후 평균.
        sd: 사후 평균의 흩어짐. 0 이하 · 무한이면 부호만 본다.

    Returns:
        0 ~ 1 확률.
    """
    if sd <= 0 or math.isinf(sd):
        return 1.0 if mean > 0 else 0.0
    return 1.0 - _NORMAL.cdf(-mean / sd)


def binom_tail(k: int, n: int, p: float) -> float:
    """연구 승률이 맞다면 n 건에서 k 건 이하로 이길 확률.

    Args:
        k: 실계좌에서 이긴 건수.
        n: 실계좌 건수.
        p: 연구 승률(0 ~ 1).

    Returns:
        이항 분포의 아래 꼬리 확률.
    """
    return sum(math.comb(n, i) * p**i * (1 - p) ** (n - i) for i in range(k + 1))


def beta_band(p: float, weight: float, wins: int, n: int) -> tuple[float, float, float]:
    """사후 승률(베타) 평균과 10 ~ 90% 띠(정규 근사).

    Args:
        p: 연구 승률(0 ~ 1).
        weight: 사전 무게(실계좌 몇 건어치).
        wins: 실계좌에서 이긴 건수.
        n: 실계좌 건수.

    Returns:
        (사후 평균, 띠 아래, 띠 위). 무게와 건수가 모두 0 이면 (p, 0, 1).
    """
    a, b = weight * p + wins, weight * (1 - p) + (n - wins)
    if a + b <= 0:
        return p, 0.0, 1.0
    mean = a / (a + b)
    sd = math.sqrt(a * b / ((a + b) ** 2 * (a + b + 1)))
    return mean, max(0.0, mean - Z80 * sd), min(1.0, mean + Z80 * sd)


def min_record(mean: float, sd: float) -> float | None:
    """실계좌만으로 "기대대로" 와 "기대 0" 을 가르는 데 필요한 건수.

    Args:
        mean: 연구 기대(건당).
        sd: 건당 흩어짐.

    Returns:
        필요한 건수. 기대가 0 이하면 None(가를 차가 없다).
    """
    if mean <= 0:
        return None
    return (Z_DETECT * sd / mean) ** 2


@dataclass(frozen=True, slots=True)
class LegPosterior:
    """다리 한 줄 — 연구 기대 · 실계좌 · 사후 · 표시."""

    prior: Prior
    n: int
    live_mean: float | None
    live_raw_mean: float | None
    wins: int
    clipped: int
    model_cost: int
    days: int
    versions: Mapping[str, int]
    post_mean: float
    post_lo: float
    post_hi: float
    p_pos: float
    side: tuple[tuple[float, float, float], ...]
    """곁 무게마다 (무게, 사후 평균, 기대 > 0 확률)."""
    day_mean: float
    day_lo: float
    day_hi: float
    day_p_pos: float
    win_mean: float
    win_lo: float
    win_hi: float
    tail: float | None
    need: float | None
    live_share: float | None
    marks: tuple[str, ...]


def leg_posterior(
    prior: Prior, obs: Sequence[Obs], settings: Settings, book: float | None
) -> LegPosterior:
    """다리 하나의 사후 줄.

    Args:
        prior: 연구 기대값.
        obs: 실계좌 증거(같은 다리 이름 전부).
        settings: 무게 · 표시 문턱.
        book: 지금 펀드 장부(USDT) — 건당 계좌 몫 어림의 분모. 없으면 그 칸은 None.

    Returns:
        `LegPosterior`. 표시(`marks`)는 보는 값이다 — 무게에 달린 표시는 곁 무게 값을 같이 적는다.
    """
    xs = [clip(o.net_pct, prior.lo, prior.hi) for o in obs]
    n = len(xs)
    wins = sum(1 for o in obs if o.net_pct > 0)
    mean, sd = mix(prior.wmean, prior.wsd, settings.weight, xs)
    by_day: dict[str, list[float]] = {}
    for o, x in zip(obs, xs, strict=True):
        by_day.setdefault(o.day, []).append(x)
    day_xs = [sum(v) / len(v) for v in by_day.values()]
    dmean, dsd = mix(prior.wmean, prior.wsd, settings.weight, day_xs)
    side_rows: list[tuple[float, float, float]] = []
    for w in settings.side_weights:
        sm, ss = mix(prior.wmean, prior.wsd, w, xs)
        side_rows.append((w, sm, p_positive(sm, ss)))
    side = tuple(side_rows)
    wm, wlo, whi = beta_band(prior.win, settings.weight, wins, n)
    tail = binom_tail(wins, n, prior.win) if n else None
    versions: dict[str, int] = {}
    for o in obs:
        versions[o.version] = versions.get(o.version, 0) + 1
    pp = p_positive(mean, sd)
    marks: list[str] = []
    if not prior.unit_ok:
        marks.append("단위 안 맞음(순 % 평균과 계좌 몫의 부호가 갈림 — 승률 칸만 본다)")
    if n < settings.min_n:
        marks.append(f"표본 부족({n} 건 < {settings.min_n})")
    elif prior.unit_ok and pp < settings.p_pos:
        other = " · ".join(f"무게 {w:.0f} 이면 {p * 100:.0f}%" for w, _, p in side)
        marks.append(
            f"기대 아래(무게 {settings.weight:.0f} 기준 기대 > 0 확률 {pp * 100:.0f}% · {other})"
        )
    if tail is not None and n >= settings.binom_min_n and tail < settings.binom:
        marks.append(
            f"이김 수 적음(연구 승률이면 이만큼 적을 확률 {tail * 100:.1f}%"
            f" · 하루 묶음 {len(by_day)})"
        )
    pnls = [o.pnl for o in obs if o.pnl is not None]
    share = None
    if book and pnls:
        share = sum(pnls) / len(pnls) / book * 100
    return LegPosterior(
        prior=prior,
        n=n,
        live_mean=sum(xs) / n if n else None,
        live_raw_mean=sum(o.net_pct for o in obs) / n if n else None,
        wins=wins,
        clipped=sum(1 for o, x in zip(obs, xs, strict=True) if o.net_pct != x),
        model_cost=sum(1 for o in obs if o.cost_is_model),
        days=len(by_day),
        versions=versions,
        post_mean=mean,
        post_lo=mean - Z80 * sd,
        post_hi=mean + Z80 * sd,
        p_pos=pp,
        side=side,
        day_mean=dmean,
        day_lo=dmean - Z80 * dsd,
        day_hi=dmean + Z80 * dsd,
        day_p_pos=p_positive(dmean, dsd),
        win_mean=wm,
        win_lo=wlo,
        win_hi=whi,
        tail=tail,
        need=min_record(prior.wmean, prior.wsd) if prior.unit_ok else None,
        live_share=share,
        marks=tuple(marks),
    )


def posterior_table(
    priors: Mapping[str, Prior],
    evidence: Mapping[str, Sequence[Obs]],
    settings: Settings,
    book: float | None,
) -> tuple[list[LegPosterior], dict[str, int]]:
    """사전이 있는 다리마다 한 줄 + 사전이 없는 다리의 실계좌 건수.

    Args:
        priors: 다리 이름 → 연구 기대값(사전).
        evidence: 다리 이름 → 실계좌 매매(증거).
        settings: 무게 · 표시 문턱.
        book: 지금 장부(USDT). 건당 계좌 몫 어림에 쓴다 · 없으면 그 칸을 비운다.

    Returns:
        (줄 목록 — 실계좌 건수 많은 순, 사전 없는 다리 → 건수).
    """
    rows = [leg_posterior(p, evidence.get(leg, ()), settings, book) for leg, p in priors.items()]
    rows.sort(key=lambda r: -r.n)
    orphan = {leg: len(v) for leg, v in evidence.items() if leg not in priors}
    return rows, orphan


def _s(v: float | None, nd: int = 2) -> str:
    return "—" if v is None else f"{v:+.{nd}f}"


def render_posterior(
    rows: Sequence[LegPosterior], orphan: Mapping[str, int], settings: Settings, source: str
) -> list[str]:
    """`check.md` 6 절 — 다리별 기대 대 실계좌.

    Args:
        rows: `posterior_table` 의 줄.
        orphan: 사전 없는 다리 → 실계좌 건수.
        settings: 무게 · 표시 문턱.
        source: 사전 출처 글(판 · 칸 · 기간 · 만든 때).

    Returns:
        마크다운 줄 목록.
    """
    out = [
        "## 6. 다리별 기대 대 실계좌(베이즈 갱신 · T1259)",
        "",
        "> **보는 값이다 — 다리를 끄거나 줄이는 규칙이 아니다.**"
        " 연구 기대값(사전)과 실계좌 매매(증거)를 무게로 섞은 값."
        f" 무게 = 연구 값을 실계좌 {settings.weight:.0f} 건어치로 믿음(근거: 추론)."
        " 단위 = 건당 순 %(비용 뒤 · 연구 분포의"
        " 아래 2.5% · 위 97.5% 문턱으로 잘라 냄 — 큰 승자가 잘리므로 수익 예측이 아니라 가늠자).",
        "> 실계좌 쪽은 그 기간 여러 판(버전)이 섞여 있고 같은 날 여러 건은 서로 독립이 아니다 —"
        " '하루 묶음' 칸이 같은 다리 · 같은 날(UTC)을 한 건으로 센 띠다."
        " 표시는 무게에 달린 값이라 곁 무게 값을 같은 칸에 적는다.",
        f"> 사전 출처: {source or '적히지 않음'}",
        "",
    ]
    if not rows:
        return [
            *out,
            "- 사전 파일(`config/live_review_prior.yml`)이 없거나 비었다 — 이 표는 비운다.",
        ]
    head = (
        "다리",
        "연구 기대(순 % 잘라 냄) · 흩어짐 · 승률 · 매매 수",
        "실계좌 건수(하루 묶음) · 평균(잘라 냄 / 그대로) · 이김",
        f"사후 기대(10 ~ 90% 띠) · 무게 {settings.weight:.0f}",
        "기대 > 0 확률",
        "하루 묶음으로 센 사후(띠) · 확률",
        "곁 무게(사후 · 확률)",
        "사후 승률(띠)",
        "이만큼 적게 이길 확률",
        "최소 기록 길이 대 지금",
        "건당 계좌 몫 %p(연구 / 실계좌 어림)",
        "판(버전: 건)",
        "표시",
    )
    table: list[list[str]] = []
    for r in rows:
        p = r.prior
        table.append(
            [
                p.leg,
                (f"{p.wmean:+.2f}" if p.unit_ok else "단위 안 맞음")
                + f" · {p.wsd:.2f} · {p.win * 100:.0f}% · {p.n:.0f}",
                f"{r.n}({r.days}) · {_s(r.live_mean)} / {_s(r.live_raw_mean)} · {r.wins}",
                f"**{r.post_mean:+.2f}**({r.post_lo:+.2f} ~ {r.post_hi:+.2f})"
                if p.unit_ok
                else "—",
                f"{r.p_pos * 100:.0f}%" if p.unit_ok else "—",
                f"{r.day_mean:+.2f}({r.day_lo:+.2f} ~ {r.day_hi:+.2f}) · {r.day_p_pos * 100:.0f}%"
                if p.unit_ok
                else "—",
                " · ".join(f"{w:.0f}: {m:+.2f} · {pp * 100:.0f}%" for w, m, pp in r.side)
                if p.unit_ok
                else "—",
                f"{r.win_mean * 100:.0f}%({r.win_lo * 100:.0f} ~ {r.win_hi * 100:.0f})",
                "—" if r.tail is None else f"{r.tail * 100:.1f}%",
                "—" if r.need is None else f"{r.need:,.0f} 대 {r.n}",
                f"{_s(p.share_mean, 3)} / {_s(r.live_share, 3)}",
                " · ".join(f"{k or '?'}: {v}" for k, v in sorted(r.versions.items())) or "—",
                " · ".join(r.marks) or "—",
            ]
        )
    out.append("| " + " | ".join(head) + " |")
    out.append("|" + "---|" * len(head))
    out += ["| " + " | ".join(c.replace("|", "/") for c in row) + " |" for row in table]
    clipped = sum(r.clipped for r in rows)
    model = sum(r.model_cost for r in rows)
    total = sum(r.n for r in rows)
    out += [
        "",
        f"- 이 표가 만든 값: 실계좌 {total} 건 가운데 문턱으로 잘라 낸 건 {clipped}"
        f" · 수수료가 모형값(0.16%)인 건 {model}"
        f" · 하루 묶음 합 {sum(r.days for r in rows)}.",
        "- 실계좌 건당 계좌 몫은 어림이다(순 % x 명목 ÷ **지금** 장부"
        " — 진입 때 장부가 매매마다 안 남는다).",
    ]
    if orphan:
        out.append(
            "- 사전 없는 다리(실계좌 건수만): "
            + " · ".join(f"{k} {v}" for k, v in sorted(orphan.items(), key=lambda kv: -kv[1]))
        )
    return out


def posterior_json(rows: Sequence[LegPosterior], settings: Settings) -> dict[str, Any]:
    """기계가 읽을 사후 표 — `check.json` 의 `posterior` 칸.

    Args:
        rows: `posterior_table` 의 줄.
        settings: 무게 · 표시 문턱.

    Returns:
        JSON 으로 적을 사전.
    """
    return {
        "weight": settings.weight,
        "legs": [
            {
                "leg": r.prior.leg,
                "unit_ok": r.prior.unit_ok,
                "prior_wmean": r.prior.wmean,
                "prior_wsd": r.prior.wsd,
                "prior_win": r.prior.win,
                "prior_n": r.prior.n,
                "n": r.n,
                "days": r.days,
                "live_mean": r.live_mean,
                "wins": r.wins,
                "post_mean": r.post_mean,
                "post_lo": r.post_lo,
                "post_hi": r.post_hi,
                "p_pos": r.p_pos,
                "day_p_pos": r.day_p_pos,
                "side": [list(x) for x in r.side],
                "tail": r.tail,
                "need": r.need,
                "versions": dict(r.versions),
                "marks": list(r.marks),
            }
            for r in rows
        ],
    }
