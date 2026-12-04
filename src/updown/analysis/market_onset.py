"""시장 상태 발동 사건 — 시장 상태가 **처음 켜진** 정시에 종목 몇을 골라 사건으로 적는다 (T1060).

공지 사건(`analysis.announcements`) · 상장 시각 사건(`analysis.listings`) · 공급 일정 사건
(`analysis.supply_schedule`)과 같은 사건 표(`announcement_events`)에 들어가는 **그 시각에 아는
사건**이다. 시장 상태 = 시장 펀딩 순위 ≤ `rank_max` **그리고** 기준 종목 앞 `ref_hours` 시간 수익
≥ `ref_rise`(`indicators.market_lock.lock_state` 와 같은 식 · 같은 함수). 정시 봉 끝 t 에 켜졌고
t - 1 시간에 꺼져 있었으면 발동이다(둘 중 하나라도 모르면 발동 아님).

발동하면 그날 순위 문(거래대금 위 `rank_top` · 순위 창 `rank_days` 일 · 상장 나이)에 든 종목 가운데
앞 `pick_hours` 시간 펀딩 평균(정산 ≤ t · 간격으로 맞춘 %)이 `pick_below` **미만**인 것을 값 ·
이름 오름차순으로 `pick_n` 개 고른다. 값을 모르는 종목(앞 창에 정산 없음)은 후보가 아니다.
사건 시각 = t = 진입 봉 시작(룰 지연 0).

값(문턱 · 개수 · 창)은 **설정이 정한다**(`config/announcements.yml` 의 `market_events`). 실계좌
작업 · 펀드 재현이 같은 함수를 쓴다(T968 교훈). 순수 함수다(시각 · 네트워크 없음 · 절대 규칙 #5).
"""

from __future__ import annotations

from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any, cast

import yaml

from updown.analysis.announcements import DEFAULT_CONFIG_PATH, AnnouncementConfigError
from updown.analysis.indicators.market_lock import lock_state
from updown.analysis.playbook.types import FundingRankRule

HOUR = timedelta(hours=1)


@dataclass(frozen=True, slots=True)
class MarketOnsetRule:
    """시장 상태 발동 사건 갈래 하나의 규칙.

    Attributes:
        kind: 갈래 이름(설정 열쇠 · `Announcement.kind`).
        funding: 시장 펀딩 순위 정의(시장 상태 잠그기와 같은 정의 · 같은 표).
        rank_max: 펀딩 순위 문턱(이하면 켜짐 쪽).
        ref_hours: 기준 종목 수익을 재는 앞 시간.
        ref_rise: 기준 종목 앞 수익 문턱(비율 · 이상이면 켜짐 쪽).
        ref_symbol: 기준 종목(순위 거래소 이름).
        pick_n: 발동마다 고르는 종목 수.
        pick_hours: 종목 펀딩 평균을 내는 앞 시간.
        pick_below: 종목 펀딩 평균이 이 값 **미만**인 것만 후보(% / 정산 격자 시간).
        pick_source: 종목 펀딩을 받는 거래소.
        quote: 순위 거래소 결제 통화(이름 끝).
        exclude_prefix: 순위 거래소 이름이 이것으로 시작하면 셈에서 뺀다.
        rank_source: 순위 문을 재는 거래소.
        rank_top: 그날 거래대금 위 이만큼에 든 종목만.
        rank_days: 순위 창 일수(그날 앞 이만큼 날의 합 · 그날 자신은 안 든다).
        rank_min_age_days: 그날 - 상장 날이 이 일수를 **넘는** 종목만 순위에 든다.
    """

    kind: str
    funding: FundingRankRule
    rank_max: Decimal
    ref_hours: int
    ref_rise: Decimal
    ref_symbol: str
    pick_n: int
    pick_hours: int
    pick_below: Decimal
    pick_source: str
    quote: str
    exclude_prefix: tuple[str, ...]
    rank_source: str
    rank_top: int
    rank_days: int
    rank_min_age_days: int

    def __post_init__(self) -> None:
        """값이 말이 되는지 — 띄우기 전에 터뜨린다(절대 규칙 #8)."""
        if not self.kind or not self.quote or not self.ref_symbol:
            raise AnnouncementConfigError(f"시장 발동 갈래 {self.kind!r} 의 이름 · 통화 · 기준")
        if not Decimal(0) <= self.rank_max <= Decimal(1):
            raise AnnouncementConfigError(f"{self.kind}: 펀딩 순위 문턱은 0 ~ 1: {self.rank_max}")
        if self.ref_hours < 1 or self.pick_hours < 1 or self.pick_n < 1:
            raise AnnouncementConfigError(f"{self.kind}: 시간 · 고르는 수는 1 이상")
        if self.rank_top < 1 or self.rank_days < 1 or self.rank_min_age_days < 0:
            raise AnnouncementConfigError(f"{self.kind}: 순위 문 값")


_KEYS = frozenset(
    {
        "funding",
        "rank_max",
        "ref_hours",
        "ref_rise",
        "ref_symbol",
        "pick_n",
        "pick_hours",
        "pick_below",
        "pick_source",
        "quote",
        "exclude_prefix",
        "rank_source",
        "rank_top",
        "rank_days",
        "rank_min_age_days",
    }
)
_FUNDING_KEYS = frozenset(
    {"source", "settle_hours", "min_symbols", "avg", "window_days", "min_history"}
)


def load_onset_rules(path: Path = DEFAULT_CONFIG_PATH) -> dict[str, MarketOnsetRule]:
    """설정 파일의 `market_events` 갈래들을 읽는다.

    Args:
        path: 설정 파일(공지 규칙과 같은 파일).

    Returns:
        갈래 이름 → 규칙. 블록이 없으면 빈 사전.

    Raises:
        AnnouncementConfigError: 파일이 없거나 칸이 빠졌거나 모르는 칸이 있거나 값이 틀린 경우.

    Note:
        🔴 모든 칸이 필수다 — 매매에 닿는 값을 코드 기본값으로 조용히 채우지 않는다(규칙 #8).
    """
    if not path.exists():
        raise AnnouncementConfigError(f"공지 규칙 설정이 없다: {path}")
    raw = cast("dict[str, Any]", yaml.safe_load(path.read_text(encoding="utf-8")) or {})
    kinds = cast("dict[str, Any]", raw.get("market_events") or {})
    out: dict[str, MarketOnsetRule] = {}
    for name, body_raw in kinds.items():
        where = f"market_events.{name}"
        if not isinstance(body_raw, Mapping):
            raise AnnouncementConfigError(f"{where} 는 매핑이어야 한다")
        body = cast("Mapping[str, Any]", body_raw)
        extra = sorted(set(body) - _KEYS)
        missing = sorted(_KEYS - set(body))
        if extra or missing:
            raise AnnouncementConfigError(f"{where} 모르는 칸 {extra} · 빠진 칸 {missing}")
        inner_raw = body["funding"]
        if not isinstance(inner_raw, Mapping):
            raise AnnouncementConfigError(f"{where}.funding 은 매핑이어야 한다")
        inner = cast("Mapping[str, Any]", inner_raw)
        if frozenset(str(k) for k in inner) != _FUNDING_KEYS:
            raise AnnouncementConfigError(f"{where}.funding 칸은 {sorted(_FUNDING_KEYS)}")
        try:
            out[str(name)] = MarketOnsetRule(
                kind=str(name),
                funding=FundingRankRule(
                    source=str(inner["source"]),
                    settle_hours=int(str(inner["settle_hours"])),
                    min_symbols=int(str(inner["min_symbols"])),
                    avg=int(str(inner["avg"])),
                    window_days=int(str(inner["window_days"])),
                    min_history=int(str(inner["min_history"])),
                ),
                rank_max=Decimal(str(body["rank_max"])),
                ref_hours=int(str(body["ref_hours"])),
                ref_rise=Decimal(str(body["ref_rise"])),
                ref_symbol=str(body["ref_symbol"]),
                pick_n=int(str(body["pick_n"])),
                pick_hours=int(str(body["pick_hours"])),
                pick_below=Decimal(str(body["pick_below"])),
                pick_source=str(body["pick_source"]),
                quote=str(body["quote"]),
                exclude_prefix=tuple(str(x) for x in cast("list[Any]", body["exclude_prefix"])),
                rank_source=str(body["rank_source"]),
                rank_top=int(str(body["rank_top"])),
                rank_days=int(str(body["rank_days"])),
                rank_min_age_days=int(str(body["rank_min_age_days"])),
            )
        except (ArithmeticError, TypeError, ValueError) as exc:
            raise AnnouncementConfigError(f"{where} — {exc}") from exc
    return out


def onset_at(
    rule: MarketOnsetRule,
    ranks: Sequence[tuple[datetime, Decimal | None]],
    closes: Mapping[datetime, Decimal],
    at: datetime,
) -> tuple[bool | None, str]:
    """정시 `at` 이 발동인가 — 지금 켜짐 **그리고** 한 시간 앞 꺼짐.

    Args:
        rule: 갈래 규칙.
        ranks: 시장 펀딩 순위 열(`indicators.market_lock.funding_ranks`).
        closes: 기준 종목 `{1H 봉이 닫힌 시각: 종가}`.
        at: 정시(봉 끝).

    Returns:
        `(발동 | 아님 | None, 까닭)` — 까닭은 `off`(지금 꺼짐) · `held_on`(앞에도 켜짐) ·
        `unknown:funding` · `unknown:ref`(지금 또는 앞 시각을 모름 · 앞을 모르면 발동 아님과 같게
        모름으로 돌려준다 — 부르는 쪽이 센다). 발동이면 빈 문자열.
    """
    now, why = lock_state(rule, ranks, closes, at)
    if now is None:
        return None, f"unknown:{why}"
    if not now:
        return False, "off"
    before, why = lock_state(rule, ranks, closes, at - HOUR)
    if before is None:
        return None, f"unknown:{why}"
    if before:
        return False, "held_on"
    return True, ""


@dataclass(frozen=True, slots=True)
class OnsetPicks:
    """발동 하나의 고르기 결과.

    Attributes:
        picks: 고른 순위 거래소 이름(값 · 이름 오름차순 · 최대 `pick_n`).
        members: 순위 문에 든 종목 수.
        unknown: 펀딩 평균을 모르는 종목 수(앞 창에 정산 없음 — 후보 아님).
        above: 값이 문턱 이상이라 후보가 아닌 종목 수.
        values: 고른 종목의 펀딩 평균(같은 차례).
    """

    picks: tuple[str, ...]
    members: int
    unknown: int
    above: int
    values: tuple[Decimal, ...] = field(default=())


def pick_symbols(
    rule: MarketOnsetRule,
    members: Collection[str],
    means: Mapping[str, Decimal | None],
) -> OnsetPicks:
    """순위 문 종목 가운데 펀딩 평균이 가장 낮은 `pick_n` 개(문턱 미만만).

    Args:
        rule: 갈래 규칙.
        members: 그날 순위 문에 든 이름들.
        means: 이름 → 앞 `pick_hours` 시간 펀딩 평균(모르면 None · 없는 이름도 모름).

    Returns:
        고르기 결과. 같은 값이면 이름 차례(결정론).
    """
    known: list[tuple[Decimal, str]] = []
    unknown = above = 0
    for name in sorted(members):
        value = means.get(name)
        if value is None:
            unknown += 1
            continue
        if not value < rule.pick_below:
            above += 1
            continue
        known.append((value, name))
    known.sort()
    chosen = known[: rule.pick_n]
    return OnsetPicks(
        picks=tuple(n for _v, n in chosen),
        members=len(members),
        unknown=unknown,
        above=above,
        values=tuple(v for v, _n in chosen),
    )


__all__ = [
    "MarketOnsetRule",
    "OnsetPicks",
    "load_onset_rules",
    "onset_at",
    "pick_symbols",
]
