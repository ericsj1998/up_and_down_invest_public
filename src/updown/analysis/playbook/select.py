"""선언을 읽고, 지금 도는 플레이북을 고른다 (T06b).

## ⛔ 조용한 실패를 만들지 않는다

선언 파일이 없거나 값이 틀리면 **즉시 터뜨린다.** 기본값으로 흘리면 "플레이북이
안 도는데 아무도 모르는" 상태가 되고, 그 상태의 측정은 옛 무플레이북 측정과 구분이
안 된다 (절대 규칙 #8).

## 왜 "고른 것"이 아니라 "고른 것들"인가

지금은 하나뿐이지만 나중에 같은 자리에서 둘이 돌 수 있다 — 상승장에서 눌림목과 돌파는
동시에 성립한다. 하나만 돌려주면 그때 이 함수를 다시 짜게 되고, 더 나쁘게는 **먼저
선언된 쪽이 조용히 이긴다.**
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from contextvars import ContextVar
from dataclasses import dataclass, fields
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any, cast

import yaml

from updown.analysis import plugins
from updown.analysis.playbook import db_source
from updown.analysis.playbook.types import (
    REF_REGIME_MULT_NAMES,
    AddOn,
    AnnouncementEntry,
    AtrTrailExit,
    BandExitAfterR,
    BarTilt,
    BrakeRelease,
    BreadthCap,
    ClusterExit,
    ClusterRiskCap,
    CoinFundingLock,
    CoinLock,
    CoinRsiLock,
    ConflictAction,
    ConflictRule,
    ConflictSide,
    DateWindows,
    DepthTilt,
    DrawdownBrake,
    EarlyEntry,
    EntryLimit,
    EntryRiskGuard,
    EpisodeCap,
    EventWindow,
    FundingRankRule,
    MarketLock,
    NewHighTilt,
    OpenBarAdd,
    OpenRiskCap,
    PeerOpenBoost,
    PeerOpenCap,
    PeerStopRest,
    Playbook,
    PlaybookRegime,
    QuietAdd,
    RankedBreadthGate,
    RefDistBand,
    RefDistTilt,
    RefRegimeTilt,
    RefReturnBand,
    RefSmaDown,
    RefSurgeCap,
    RefVolOff,
    RefVolPct,
    RefVolRank,
    RelLag,
    RoomTilt,
    SameBarRank,
    SmaTilt,
    TrailAfterR,
    VolTarget,
    WashedRule,
    WeakBarSkip,
)
from updown.common.domain.evidence import Family, Grade
from updown.common.domain.instrument import Market, MarketGroup, Timeframe
from updown.common.domain.reports import TrendDirection
from updown.common.logging.setup import get_logger
from updown.marketdata.ingest.timeframes import interval

_logger = get_logger(__name__)
DEFAULT_CONFIG_PATH = plugins.DEFAULT_PLAYBOOKS
"""선언의 단일 출처. `costs.yml` 과 같은 자리에 둔다."""


class PlaybookConfigError(ValueError):
    """선언이 없거나 읽을 수 없다.

    Note:
        기본값으로 흘리지 않는 이유: 플레이북이 안 도는 측정은 **옛 무플레이북
        측정과 구분이 안 된다.** 그러면 층을 넣은 효과를 영영 못 잰다.
    """


def _grade(raw: Any) -> Grade:
    """숫자를 등급으로. 범위를 벗어나면 터뜨린다."""
    try:
        return Grade(int(raw))
    except (TypeError, ValueError) as exc:
        raise PlaybookConfigError(f"등급 값이 잘못됐다: {raw!r} (-3~+3)") from exc


def _enum[T](kind: type[T], raw: Any, label: str) -> T:
    """문자열을 열거형으로. 모르는 값은 터뜨린다.

    Note:
        ⚠️ 오타를 조용히 넘기면 그 항목이 **선언에서 통째로 빠진다.** 계열 하나가
        빠져도 점수는 나오므로 아무도 눈치채지 못한다.
    """
    try:
        return kind(raw)  # type: ignore[call-arg]
    except ValueError as exc:
        raise PlaybookConfigError(f"{label} 에 모르는 값: {raw!r}") from exc


def _mapping(raw: object, label: str) -> Mapping[str, Any]:
    """YAML 이 준 것을 매핑으로 좁힌다.

    Args:
        raw: `yaml.safe_load` 결과의 한 조각.
        label: 오류 문구에 넣을 자리 이름.

    Returns:
        문자열 키 매핑.

    Raises:
        PlaybookConfigError: 매핑이 아닌 경우.

    Note:
        🔴 **경계에서 한 번만 좁힌다.** `yaml.safe_load` 는 `Any` 를 주므로 여기를
        안 막으면 그 `Any` 가 아래로 번져 타입 검사가 통째로 무력해진다 —
        `costs.py` 가 같은 자리에서 같은 방식을 쓴다.
    """
    if not isinstance(raw, dict):
        raise PlaybookConfigError(f"{label} 은 매핑이어야 한다 — 받은 값: {type(raw)}")
    return cast(Mapping[str, Any], raw)


def _items(raw: object, label: str) -> Sequence[Any]:
    """YAML 이 준 것을 열로 좁힌다.

    Args:
        raw: `yaml.safe_load` 결과의 한 조각.
        label: 오류 문구에 넣을 자리 이름.

    Returns:
        열. 값이 없으면 빈 열이다.

    Raises:
        PlaybookConfigError: 열이 아닌 경우.

    Note:
        ⚠️ 문자열도 열이라 `for` 가 돈다 — `setups: order_block` 처럼 대괄호를 빠뜨리면
        **글자 하나하나가 셋업이 된다.** 그래서 문자열을 따로 막는다.
    """
    if raw is None:
        return ()
    if isinstance(raw, str) or not isinstance(raw, list):
        raise PlaybookConfigError(f"{label} 은 목록이어야 한다 — 받은 값: {raw!r}")
    return cast(Sequence[Any], raw)


def _stop_mode(raw: object, name: str) -> str:
    """`stop_mode` 선언값 검증 — `close` 또는 `touch` 만 받는다 (T233 ②).

    Args:
        raw: 선언값.
        name: 플레이북 id (오류 문구용).

    Returns:
        검증된 문자열.

    Raises:
        PlaybookConfigError: 둘 중 하나가 아닐 때. 조용한 기본값 폴백은 손절 규칙을 바꾸는 오타를
            숨긴다.
    """
    value = str(raw).strip().lower()
    if value not in ("close", "touch"):
        raise PlaybookConfigError(f"{name}: stop_mode 는 close 또는 touch 다 — {raw!r} 는 모른다")
    return value


def _short_gate(raw: object, name: str) -> str:
    """숏의 문 선언을 읽는다 — `none` 또는 `structure` 만 (T52 ⑨)."""
    text = str(raw or "none")
    if text not in ("none", "structure"):
        raise PlaybookConfigError(f"{name}: short_gate 는 none|structure 여야 한다: {text!r}")
    return text


def _regime_source(raw: object, name: str) -> str:
    """`regime_source` 를 읽는다 — 모르는 값은 터진다.

    조용히 `trend` 로 떨어뜨리면 `box` 를 적었다고 믿는 측정이 판정기로 돈다 — 축이 안 갈린다.
    """
    value = str(raw)
    if value not in ("trend", "box"):
        raise PlaybookConfigError(f"{name}.regime_source 는 trend|box 다 — {value!r} 는 모른다")
    return value


_CONFLICT_KEYS = frozenset({"family", "at_or_below", "action", "by_direction", "side"})


def _conflict(raw: object, name: str) -> ConflictRule:
    """충돌 규칙 한 줄.

    Raises:
        PlaybookConfigError: 매핑이 아니거나 · 모르는 칸 · 참 · 거짓이 아닌 `by_direction`
            (T1261 — `action` · `side` 를 오타로 적으면 말없이 기본값이 된다).

    Note:
        ⛔ `by_direction` 기본값은 **거짓**이다 — 안 적은 매매법의 판정이 바뀌면
        동결 버전의 비교 대상이 사라진다 (§5.6.2).
    """
    where = f"{name}.conflicts"
    body = _known_fields(raw, where, _CONFLICT_KEYS)
    return ConflictRule(
        family=_enum(Family, body["family"], "conflicts.family"),
        at_or_below=_grade(body["at_or_below"]),
        action=_enum(ConflictAction, body.get("action", ConflictAction.RECORD), "conflicts.action"),
        by_direction=_top_flag(body, "by_direction", where, False),
        side=_enum(ConflictSide, body.get("side", ConflictSide.BOTH), "conflicts.side"),
    )


def _brake(raw: object, name: str, *, breadth_declared: bool = False) -> DrawdownBrake:
    """낙폭 브레이크 한 줄 — `{at: "0.12", scale: "0.5"}` (T286) · 풀기 `release` 는 선택(T985).

    Args:
        raw: 선언 조각.
        name: 오류에 붙일 자리 이름.
        breadth_declared: 같은 매매법이 조건부 상한(`breadth_cap`)을 선언했나 — 풀기의 동시 돌파
            폭은 그 선언이 있어야 세어진다.

    Raises:
        PlaybookConfigError: 문턱이 0~1 밖이거나 배수가 (0, 1] 밖인 경우 · 모르는 칸 · 폭을 못
            세는 매매법에 풀기를 선언한 경우.

    Note:
        범위 검사는 `DrawdownBrake` 자체가 한다 — 저장본 복원 경로도 같은 검사를 지나게
        하려면 자료형에 붙어 있어야 한다. 여기서는 선언 오류의 **자리 이름**만 붙여 준다.
    """
    body = _mapping(raw, f"{name}.drawdown_brake")
    # 🔴 모르는 칸을 조용히 넘기지 않는다 — `release` 를 오타로 적으면 풀기 없이 돈다(규칙 #8).
    extra = set(body) - {"at", "scale", "release"}
    if extra:
        raise PlaybookConfigError(f"{name}.drawdown_brake 에 모르는 칸: {sorted(extra)}")
    try:
        release: BrakeRelease | None = None
        if body.get("release") is not None:
            rel = _mapping(body["release"], f"{name}.drawdown_brake.release")
            days = ("breadth_ma", "lag_days", "lag_rank_days")
            extra = set(rel) - {"breadth_min", "alt_breadth_below", *days}
            if extra:
                raise PlaybookConfigError(
                    f"{name}.drawdown_brake.release 에 모르는 칸: {sorted(extra)}"
                )
            if not breadth_declared:
                # 동시 돌파 폭은 `breadth_cap` 을 선언한 다리의 종목에서만 센다 — 없으면 폭이
                # 늘 0 이라 적어 놓고 영영 안 풀리는 선언이 된다(규칙 #8).
                raise PlaybookConfigError(
                    f"{name}.drawdown_brake.release 는 breadth_cap 을 선언한 매매법에만 쓴다"
                )
            release = BrakeRelease(
                breadth_min=int(rel["breadth_min"]),
                alt_breadth_below=Decimal(str(rel["alt_breadth_below"])),
                **{key: int(rel[key]) for key in days if rel.get(key) is not None},
            )
        return DrawdownBrake(
            at=Decimal(str(body["at"])), scale=Decimal(str(body["scale"])), release=release
        )
    except PlaybookConfigError:
        raise
    except KeyError as exc:
        raise PlaybookConfigError(f"{name}.drawdown_brake — 빠진 칸 {exc}") from exc
    except (ArithmeticError, ValueError) as exc:
        raise PlaybookConfigError(f"{name}.drawdown_brake — {exc}") from exc


def _breadth(body: Mapping[str, object], name: str) -> BreadthCap:
    """조건부 총 명목 상한 한 줄 — `{min: 4, cap: "3", bars: 3}` (T289).

    Args:
        body: 플레이북 선언 전체 — 기본 상한(`notional_cap`)·`slots` 와 **같이** 봐야 한다.
        name: 오류에 붙일 자리 이름.

    Raises:
        PlaybookConfigError: 값이 범위 밖이거나, 기본 상한·자리 수가 없거나, `cap` 이 기본 상한
            이하인 경우.

    Note:
        🔴 **기본 상한 이하의 `cap` 을 거부한다.** 조용히 받으면 "시장 전체 돌파일 때 오히려
        조이는" 선언이 되고, 그것은 177차가 잰 것의 반대다. 기본 상한이 없는 선언도 거부한다 —
        문은 기본 상한이 없으면 조건부 상한도 안 쓰므로(`SlotGate._cap_at`) 적어 놓고 안 도는
        규칙이 된다.
    """
    raw = _known_fields(
        body["breadth_cap"], f"{name}.breadth_cap", frozenset({"min", "cap", "bars"})
    )
    try:
        made = BreadthCap(
            min=int(str(raw["min"])),
            cap=Decimal(str(raw["cap"])),
            bars=int(str(raw.get("bars", 3))),
        )
    except (ArithmeticError, ValueError) as exc:
        raise PlaybookConfigError(f"{name}.breadth_cap — {exc}") from exc
    base = body.get("notional_cap")
    if base is None or not int(str(body.get("slots", 0) or 0)):
        raise PlaybookConfigError(
            f"{name}.breadth_cap — notional_cap 과 slots 가 있어야 돈다"
            f"(없으면 적어 놓고 안 도는 규칙이다)"
        )
    if made.cap <= Decimal(str(base)):
        raise PlaybookConfigError(
            f"{name}.breadth_cap — cap {made.cap} 은 기본 상한 {base} 보다 커야 한다"
        )
    return made


def _split_legs(body: Mapping[str, object], name: str) -> bool:
    """`split_legs` 한 줄 — 묶음 없이 켜면 거부한다 (T291).

    Args:
        body: 플레이북 선언 전체 — `bundle` 과 같이 봐야 한다.
        name: 오류에 붙일 자리 이름.

    Raises:
        PlaybookConfigError: 구성원이 둘 미만인데 켠 경우 — 적어 놓고 안 도는 규칙이 된다.
    """
    wanted = _top_flag(body, "split_legs", name, False)
    if wanted and len(_items(body.get("bundle"), "bundle")) < 2:
        raise PlaybookConfigError(f"{name}.split_legs — bundle 구성원이 둘 이상이어야 한다")
    return wanted


def _engine_settings(body: Mapping[str, object], name: str) -> Mapping[str, object] | None:
    """`engine_settings` 한 줄 — 외부 엔진에 그대로 넘길 사전(뜻은 엔진이 안다 · T788).

    Args:
        body: 플레이북 선언 전체 — `engine` 이 같이 있어야 한다.
        name: 오류에 붙일 자리 이름.

    Raises:
        PlaybookConfigError: 사전이 아니거나 `engine` 없이 왔다(세션 다리에 엔진 값은 뜻이 없다 ·
            조용히 버리지 않는다).
    """
    raw = body.get("engine_settings")
    if raw is None:
        return None
    if not isinstance(raw, Mapping) or body.get("engine") is None:
        raise PlaybookConfigError(f"{name}.engine_settings — engine 과 함께 쓰는 사전이어야 한다")
    return dict(cast("Mapping[str, object]", raw))


def _leg_exposure(body: Mapping[str, object], name: str) -> Decimal | None:
    """`leg_exposure` 한 줄 — 거래소 배율(`leverage`)을 넘는 노출은 거부한다 (T291).

    Args:
        body: 플레이북 선언 전체 — `leverage` 와 같이 봐야 한다.
        name: 오류에 붙일 자리 이름.

    Raises:
        PlaybookConfigError: 0 이하이거나, `leverage` 가 없거나, `leverage` 보다 큰 경우 — 거래소
            배율보다 큰 명목은 주문이 거절된다.
    """
    raw = body.get("leg_exposure")
    if raw is None:
        return None
    try:
        made = Decimal(str(raw))
    except ArithmeticError as exc:
        raise PlaybookConfigError(f"{name}.leg_exposure — {exc}") from exc
    lever = body.get("leverage")
    if made <= 0 or lever is None or made > Decimal(str(lever)):
        raise PlaybookConfigError(
            f"{name}.leg_exposure {made} — 0 보다 크고 leverage({lever}) 이하여야 한다"
        )
    return made


def _entry_exposure_cap(body: Mapping[str, object], name: str) -> Decimal | None:
    """`entry_exposure_cap` 한 줄 — 한 건 처음 노출의 상한(명목 ÷ 자리 예산 · 452차 C75).

    Args:
        body: 플레이북 선언 전체.
        name: 오류에 붙일 자리 이름.

    Returns:
        상한. 없으면 None(동결).

    Raises:
        PlaybookConfigError: 숫자가 아니거나 0 이하인 경우.

    Note:
        거래소 배율(`leverage`)과 비교하지 않는다 — 크기 기울이기 · 변동성 목표 뒤의 실제 노출은
        선언 배율을 넘을 수 있고(증거금은 러너가 맞춘다), 이 상한은 그 **뒤**에 거는 값이다.
    """
    raw = body.get("entry_exposure_cap")
    if raw is None:
        return None
    try:
        made = Decimal(str(raw))
    except ArithmeticError as exc:
        raise PlaybookConfigError(f"{name}.entry_exposure_cap — {exc}") from exc
    if made <= 0:
        raise PlaybookConfigError(f"{name}.entry_exposure_cap {made} — 0 보다 커야 한다")
    return made


def entry_limit(raw: object, name: str) -> EntryLimit:
    """신규 진입 수 상한 한 줄 — `{count: 1, hours: 24}` (452차).

    Args:
        raw: 선언 값.
        name: 오류 메시지에 쓸 위치.

    Returns:
        선언.

    Raises:
        PlaybookConfigError: 키가 빠졌거나 값이 범위 밖인 경우.
    """
    body = _known_fields(raw, f"{name}.entry_limit", frozenset({"count", "hours"}))
    try:
        return EntryLimit(count=int(body["count"]), hours=int(body["hours"]))
    except (KeyError, TypeError, ValueError) as exc:
        raise PlaybookConfigError(f"{name}.entry_limit — {exc}") from exc


def peer_open_cap(raw: object, name: str) -> PeerOpenCap:
    """짝 다리 보유 문턱 한 줄 — `{leg: private_strategy, count: 4}` (512차 N4).

    Args:
        raw: 선언 값.
        name: 오류 메시지에 쓸 위치.

    Returns:
        선언.

    Raises:
        PlaybookConfigError: 키가 빠졌거나 값이 범위 밖인 경우.
    """
    body = _known_fields(raw, f"{name}.entry_peer_open_max", frozenset({"leg", "count"}))
    try:
        return PeerOpenCap(leg=str(body["leg"]), count=int(body["count"]))
    except (KeyError, TypeError, ValueError) as exc:
        raise PlaybookConfigError(f"{name}.entry_peer_open_max — {exc}") from exc


def peer_open_boost(raw: object, name: str) -> PeerOpenBoost:
    """짝 다리 보유로 키우기 한 줄 (T400) — `{legs: [삼각 · MACD 숏], min: 1, mult: "1.5"}`.

    Args:
        raw: 선언 값.
        name: 오류 메시지에 쓸 위치.

    Returns:
        선언.

    Raises:
        PlaybookConfigError: 키가 빠졌거나 값이 범위 밖인 경우.
    """
    body = _known_fields(raw, f"{name}.entry_peer_open_boost", frozenset({"legs", "min", "mult"}))
    try:
        where = f"{name}.entry_peer_open_boost.legs"
        legs = tuple(str(item) for item in _items(body["legs"], where))
        return PeerOpenBoost(legs=legs, min=int(body["min"]), mult=Decimal(str(body["mult"])))
    except (KeyError, TypeError, ValueError, ArithmeticError) as exc:
        raise PlaybookConfigError(f"{name}.entry_peer_open_boost — {exc}") from exc


def _declared_body(raw: object, where: str, allowed: frozenset[str]) -> Mapping[str, Any]:
    """선언 조각을 매핑으로 읽고 **모르는 칸을 오류로** 올린다 (T1004 · 규칙 #8).

    Args:
        raw: 선언 값.
        where: 오류 메시지에 쓸 위치.
        allowed: 허용 칸 이름.

    Returns:
        선언 매핑.

    Raises:
        PlaybookConfigError: 매핑이 아니거나 모르는 칸이 있는 경우 — 오타로 적은 칸이 조용히
            빠지면 선언한 규칙이 안 도는 채로 돈다.
    """
    body = _mapping(raw, where)
    extra = set(body) - allowed
    if extra:
        raise PlaybookConfigError(f"{where} 에 모르는 칸: {sorted(extra)}")
    return body


_STORED_DECL: ContextVar[str | None] = ContextVar("_STORED_DECL", default=None)
"""지금 읽는 선언이 **DB 저장본**이면 그 id — 파일 · API 선언이면 None (T1261)."""

_STORED_WARNED: set[tuple[str, str]] = set()
"""저장본 경고를 한 번만 남기려고 본 (id, 문구) — 선언은 걸음마다 다시 읽힌다."""


def _new_check_failed(message: str, where: str) -> None:
    """T1261 에서 새로 붙인 검사(하위 칸 · 맨 위 참 · 거짓)에 걸렸다.

    파일 · API 로 들어온 선언은 **멈춘다**(규칙 #8). DB 에 이미 저장된 선언(`load_playbooks` 의
    `db_source` 줄)은 멈추지 않고 경고 사건 `playbook_stored_legacy_field` 를 한 번 남긴 뒤 옛
    해석(모르는 칸은 안 읽음 · `bool(값)`)으로 읽는다.

    Args:
        message: 오류 문구.
        where: 걸린 자리(경고 사건에 싣는다).

    Raises:
        PlaybookConfigError: 저장본이 아닌 선언인 경우.

    Note:
        🔴 저장본을 멈추지 않는 까닭: `load_playbooks` 는 파일과 DB 줄을 **한 번에** 돌려주고
        세션 · 펀드 · 화면이 전부 이것을 부른다. 이 검사 전에 저장된 줄 하나가 새 검사에 걸려
        예외가 나면 배포 직후 서버 전체가 선언을 못 읽는다. 저장본은 저장할 때의 검사(그때의
        `parse_block`)를 이미 지났고, 옛 해석으로 읽으면 판정이 배포 전과 한 글자도 안 바뀐다.
        새로 넣는 선언(API · 파일)은 새 검사를 다 지나야 한다.
    """
    stored = _STORED_DECL.get()
    if stored is None:
        raise PlaybookConfigError(message)
    seen = (stored, message)
    if seen in _STORED_WARNED:
        return
    _STORED_WARNED.add(seen)
    _logger.warning(
        "playbook_stored_legacy_field",
        payload={
            "playbook_id": stored,
            "where": where,
            "problem": message,
            "note": "DB 저장본이라 멈추지 않고 옛 해석으로 읽었다 — 저장본을 고쳐 넣는다(T1261)",
        },
    )


def _known_fields(raw: object, where: str, allowed: frozenset[str]) -> Mapping[str, Any]:
    """하위 칸 매핑을 읽고 모르는 칸을 막는다 — 선택 칸이 있는 옛 하위 칸용 (T1261 ②).

    `_declared_body` 와 같은 검사다. 다른 점은 DB 저장본에서 걸리면 멈추지 않고 경고만 남긴다는
    것뿐이다(`_new_check_failed`) — 이 검사가 붙기 전에 저장된 선언이 있을 수 있다.

    Args:
        raw: 선언 값.
        where: 오류 메시지에 쓸 위치.
        allowed: 허용 칸 이름.

    Returns:
        선언 매핑.

    Raises:
        PlaybookConfigError: 매핑이 아니거나 · (저장본이 아닌데) 모르는 칸이 있는 경우. 선택 칸을
            오타로 적으면 말없이 기본값이 된다(예: 이평 띠의 `back` 이 빠지면 기울기 띠가
            거리 띠로).
    """
    body = _mapping(raw, where)
    extra = sorted(set(body) - allowed)
    if extra:
        _new_check_failed(f"{where} 에 모르는 칸: {extra} — 허용: {sorted(allowed)}", where)
    return body


def _top_flag(body: Mapping[str, object], key: str, where: str, default: bool) -> bool:
    """참 · 거짓 칸 — 진짜 YAML 불만 받는다 (T1261 ④).

    Args:
        body: 선언 매핑.
        key: 칸 이름.
        where: 오류 메시지에 쓸 위치(칸 이름 앞).
        default: 칸이 없을 때 값(지금까지의 기본값 그대로).

    Returns:
        읽은 값. 칸이 없으면 `default`.

    Raises:
        PlaybookConfigError: (저장본이 아닌데) 참 · 거짓이 아닌 값 — 따옴표 친 `"false"` 는
            `bool()` 로 읽으면 **참**이다. 끈 줄 알았던 스위치가 켜진다(규칙 #8). `null` 도
            막는다(옛 해석은 기본값과 상관없이 거짓이라 뜻이 갈린다).
    """
    if key not in body:
        return default
    value = body[key]
    if isinstance(value, bool):
        return value
    _new_check_failed(f"{where}.{key} — true · false 여야 한다: {value!r}", f"{where}.{key}")
    return bool(value)


def entry_risk_guard(raw: object, name: str) -> EntryRiskGuard:
    """손절 폭 대 허용 크기 검사 한 줄 (T1004) — `{maint_pct: "0.5"}`.

    Args:
        raw: 선언 값.
        name: 오류 메시지에 쓸 위치.

    Returns:
        선언.

    Raises:
        PlaybookConfigError: 칸이 빠졌거나 · 모르는 칸이 있거나 · 값이 범위 밖인 경우.
    """
    where = f"{name}.entry_risk_guard"
    body = _declared_body(raw, where, frozenset({"maint_pct"}))
    try:
        return EntryRiskGuard(maint_pct=Decimal(str(body["maint_pct"])))
    except (KeyError, TypeError, ValueError, ArithmeticError) as exc:
        raise PlaybookConfigError(f"{where} — {exc}") from exc


_BAND_EXIT_KEYS = frozenset({"r", "timeframe", "period", "mult", "pct_b"})


def band_exit_after_r(raw: object, name: str) -> BandExitAfterR:
    """R 배 뒤 띠 위치 청산 한 줄 (T1275).

    꼴(값은 보기): `{r: "1.5", timeframe: 1h, period: 14, mult: "2", pct_b: "0.7"}` — 칸은
    **모두 꼭** 적는다(코드 기본값 없음 · 임계값은 선언에서).

    Args:
        raw: 선언 값.
        name: 오류 메시지에 쓸 위치.

    Returns:
        선언.

    Raises:
        PlaybookConfigError: 칸이 빠졌거나 · 모르는 칸이 있거나 · 값이 범위 밖이거나 모양이 틀린
            경우(따옴표 없는 참 · 거짓 같은 값도 수로 받지 않는다).
    """
    where = f"{name}.band_exit_after_r"
    body = _declared_body(raw, where, _BAND_EXIT_KEYS)
    missing = sorted(_BAND_EXIT_KEYS - set(body))
    if missing:
        raise PlaybookConfigError(f"{where} 에 빠진 칸: {missing} — 칸은 모두 꼭 적는다")

    def number(key: str) -> Decimal:
        value = body[key]
        if isinstance(value, bool):
            raise ValueError(f"{key} 는 수여야 한다: {value!r}")
        return Decimal(str(value))

    try:
        return BandExitAfterR(
            r=number("r"),
            timeframe=Timeframe(str(body["timeframe"])),
            period=body["period"],
            mult=number("mult"),
            pct_b=number("pct_b"),
        )
    except (TypeError, ValueError, ArithmeticError) as exc:
        raise PlaybookConfigError(f"{where} — {exc}") from exc


_EPISODE_KEYS = frozenset({"gap_hours", "max_hours"})


def episode_cap(raw: object, name: str) -> EpisodeCap:
    """사건 안 늦은 진입 끊기 한 줄 (T1275) — `{gap_hours: 12, max_hours: 6}`(값은 보기).

    칸은 **모두 꼭** 적는다(코드 기본값 없음 · 임계값은 선언에서).

    Args:
        raw: 선언 값.
        name: 오류 메시지에 쓸 위치.

    Returns:
        선언.

    Raises:
        PlaybookConfigError: 칸이 빠졌거나 · 모르는 칸이 있거나 · 값이 1 이상의 정수가 아닌 경우
            (따옴표 친 수 · 참 거짓도 정수로 받지 않는다).
    """
    where = f"{name}.episode_cap"
    body = _declared_body(raw, where, _EPISODE_KEYS)
    missing = sorted(_EPISODE_KEYS - set(body))
    if missing:
        raise PlaybookConfigError(f"{where} 에 빠진 칸: {missing} — 칸은 모두 꼭 적는다")
    try:
        return EpisodeCap(gap_hours=body["gap_hours"], max_hours=body["max_hours"])
    except (TypeError, ValueError) as exc:
        raise PlaybookConfigError(f"{where} — {exc}") from exc


_PEER_STOP_KEYS = frozenset({"legs", "hours", "min_stops", "stop_frac"})


def rest_after_peer_stops(raw: object, name: str) -> PeerStopRest:
    """짝 다리 손절 몰림 뒤 쉼 한 줄 (T1275).

    꼴(값은 보기): `{legs: [다리 id, …], hours: 48, min_stops: 3, stop_frac: "0.8"}` — 칸은
    **모두 꼭** 적는다. 다리가 같은 묶음의 다른 구성원인지는 펀드 다리를 만들 때 본다.

    Args:
        raw: 선언 값.
        name: 오류 메시지에 쓸 위치.

    Returns:
        선언.

    Raises:
        PlaybookConfigError: 칸이 빠졌거나 · 모르는 칸이 있거나 · 값이 범위 밖이거나 모양이 틀린
            경우.
    """
    where = f"{name}.rest_after_peer_stops"
    body = _declared_body(raw, where, _PEER_STOP_KEYS)
    missing = sorted(_PEER_STOP_KEYS - set(body))
    if missing:
        raise PlaybookConfigError(f"{where} 에 빠진 칸: {missing} — 칸은 모두 꼭 적는다")
    frac = body["stop_frac"]
    if isinstance(frac, bool):
        raise PlaybookConfigError(f"{where} — stop_frac 는 수여야 한다: {frac!r}")
    try:
        return PeerStopRest(
            legs=tuple(_items(body["legs"], f"{where}.legs")),
            hours=body["hours"],
            min_stops=body["min_stops"],
            stop_frac=Decimal(str(frac)),
        )
    except (TypeError, ValueError, ArithmeticError) as exc:
        raise PlaybookConfigError(f"{where} — {exc}") from exc


_OPEN_RISK_KEYS = frozenset({"cap_pct", "shadow_brake"})


def open_risk_cap(raw: object, name: str) -> OpenRiskCap:
    """열린 위험 합 상한 한 줄 (T1275) — `{cap_pct: "10", shadow_brake: log}`(값은 보기).

    `cap_pct` 는 꼭 적는다(코드 기본값 없음). `shadow_brake` 만 선택이다 — 없으면 그림자 없음(지금
    브레이크). 글 값은 허용 목록(`both` · `log`)으로 거른다.

    Args:
        raw: 선언 값.
        name: 오류 메시지에 쓸 위치.

    Returns:
        선언.

    Raises:
        PlaybookConfigError: `cap_pct` 가 빠졌거나 · 모르는 칸이 있거나 · 값이 범위 밖이거나 모양이
            틀린 경우(따옴표 없는 참 · 거짓을 수로 받지 않는다 · 모르는 그림자 꼴).
    """
    where = f"{name}.open_risk_cap"
    body = _declared_body(raw, where, _OPEN_RISK_KEYS)
    if "cap_pct" not in body:
        raise PlaybookConfigError(f"{where} 에 빠진 칸: ['cap_pct'] — 상한은 꼭 적는다")
    cap = body["cap_pct"]
    if isinstance(cap, bool):
        raise PlaybookConfigError(f"{where} — cap_pct 는 수여야 한다: {cap!r}")
    mode = body.get("shadow_brake")
    if mode is not None and not isinstance(mode, str):
        raise PlaybookConfigError(f"{where} — shadow_brake 는 글이어야 한다: {mode!r}")
    try:
        return OpenRiskCap(cap_pct=Decimal(str(cap)), shadow_brake=mode)
    except (TypeError, ValueError, ArithmeticError) as exc:
        raise PlaybookConfigError(f"{where} — {exc}") from exc


_CLUSTER_EXIT_KEYS = frozenset({"min_members", "loss_frac", "timeframe", "check_bars"})


def cluster_exit(raw: object, name: str) -> ClusterExit:
    """무리 단위 청산 한 줄 (T1275).

    꼴(값은 보기): `{min_members: 4, loss_frac: "0.5", timeframe: 4h, check_bars: 12}` — 칸은
    **모두 꼭** 적는다(코드 기본값 없음 · 임계값은 선언에서). 축이 그 다리의 진입 축과 같은지는
    펀드 다리를 만들 때 본다.

    Args:
        raw: 선언 값.
        name: 오류 메시지에 쓸 위치.

    Returns:
        선언.

    Raises:
        PlaybookConfigError: 칸이 빠졌거나 · 모르는 칸이 있거나 · 값이 범위 밖이거나 모양이 틀린
            경우(따옴표 없는 참 · 거짓을 수로 받지 않는다 · 따옴표 친 수를 정수로 받지 않는다).
    """
    where = f"{name}.cluster_exit"
    body = _declared_body(raw, where, _CLUSTER_EXIT_KEYS)
    missing = sorted(_CLUSTER_EXIT_KEYS - set(body))
    if missing:
        raise PlaybookConfigError(f"{where} 에 빠진 칸: {missing} — 칸은 모두 꼭 적는다")
    frac = body["loss_frac"]
    if isinstance(frac, bool):
        raise PlaybookConfigError(f"{where} — loss_frac 는 수여야 한다: {frac!r}")
    try:
        return ClusterExit(
            min_members=body["min_members"],
            loss_frac=Decimal(str(frac)),
            timeframe=Timeframe(str(body["timeframe"])),
            check_bars=body["check_bars"],
        )
    except (TypeError, ValueError, ArithmeticError) as exc:
        raise PlaybookConfigError(f"{where} — {exc}") from exc


def cluster_risk_cap(raw: object, name: str) -> ClusterRiskCap:
    """같은 때 든 진입들의 위험 합 상한 한 줄 (T1004).

    꼴: `{cap_pct: "10", min_n: 3, window_minutes: 30}` — 뒤 둘은 선택이다.

    Args:
        raw: 선언 값.
        name: 오류 메시지에 쓸 위치.

    Returns:
        선언.

    Raises:
        PlaybookConfigError: 칸이 빠졌거나 · 모르는 칸이 있거나 · 값이 범위 밖인 경우.
    """
    where = f"{name}.cluster_risk_cap"
    optional = ("min_n", "window_minutes")
    body = _declared_body(raw, where, frozenset({"cap_pct", *optional}))
    try:
        return ClusterRiskCap(
            cap_pct=Decimal(str(body["cap_pct"])),
            **{key: int(body[key]) for key in optional if body.get(key) is not None},
        )
    except (KeyError, TypeError, ValueError, ArithmeticError) as exc:
        raise PlaybookConfigError(f"{where} — {exc}") from exc


def weak_bar_skip(raw: object, name: str) -> WeakBarSkip:
    """작은 신호 봉 건너뛰기 한 줄 (T1004).

    꼴: `{range_atr: "2", ext_pct: "1", atr_period: 14, lookback: 20}` — 뒤 둘은 선택이다.

    Args:
        raw: 선언 값.
        name: 오류 메시지에 쓸 위치.

    Returns:
        선언.

    Raises:
        PlaybookConfigError: 칸이 빠졌거나 · 모르는 칸이 있거나 · 값이 범위 밖인 경우.
    """
    where = f"{name}.weak_bar_skip"
    optional = ("atr_period", "lookback")
    body = _declared_body(raw, where, frozenset({"range_atr", "ext_pct", *optional}))
    try:
        return WeakBarSkip(
            range_atr=Decimal(str(body["range_atr"])),
            ext_pct=Decimal(str(body["ext_pct"])),
            **{key: int(body[key]) for key in optional if body.get(key) is not None},
        )
    except (KeyError, TypeError, ValueError, ArithmeticError) as exc:
        raise PlaybookConfigError(f"{where} — {exc}") from exc


def _ref_band(raw: object, name: str) -> RefReturnBand:
    """기준 종목 수익률 띠 한 줄 — `{bars: 360, low: "-0.15", high: "0.15"}` (T290).

    Args:
        raw: 선언 값.
        name: 오류에 붙일 자리 이름.

    Raises:
        PlaybookConfigError: 키가 빠졌거나 값이 범위 밖인 경우(빈 띠 · 봉 수 0).
    """
    where = f"{name}.entry_ref_return_band"
    body = _known_fields(raw, where, frozenset({"bars", "low", "high"}))
    try:
        return RefReturnBand(
            bars=int(str(body["bars"])),
            low=Decimal(str(body["low"])),
            high=Decimal(str(body["high"])),
        )
    except (ArithmeticError, KeyError, ValueError) as exc:
        raise PlaybookConfigError(f"{name}.entry_ref_return_band — {exc}") from exc


def _ref_surge(raw: object, name: str) -> RefSurgeCap:
    """기준 종목 급등 상한 한 줄 — `{days: 7, high: "0.082"}` (T304 #8).

    Args:
        raw: 선언 값.
        name: 오류에 붙일 자리 이름.

    Raises:
        PlaybookConfigError: 키가 빠졌거나 값이 범위 밖인 경우(일수 0 · 상한 ≤ 0).
    """
    body = _known_fields(raw, f"{name}.entry_ref_surge_cap", frozenset({"days", "high"}))
    try:
        return RefSurgeCap(days=int(str(body["days"])), high=Decimal(str(body["high"])))
    except (ArithmeticError, KeyError, ValueError) as exc:
        raise PlaybookConfigError(f"{name}.entry_ref_surge_cap — {exc}") from exc


def _ref_sma_down(raw: object, name: str) -> RefSmaDown:
    """기준 종목 SMA 하락 문 한 줄 — `{bars: 50, lag: 5}` (T304 #2).

    Raises:
        PlaybookConfigError: 키가 빠졌거나 값이 1 미만인 경우.
    """
    body = _known_fields(raw, f"{name}.entry_ref_sma_down", frozenset({"bars", "lag"}))
    try:
        return RefSmaDown(bars=int(str(body["bars"])), lag=int(str(body["lag"])))
    except (ArithmeticError, KeyError, ValueError) as exc:
        raise PlaybookConfigError(f"{name}.entry_ref_sma_down — {exc}") from exc


def _ref_regime_tilt(raw: object, name: str) -> RefRegimeTilt:
    """기준 종목 전고점 국면 배수 한 줄 (T436 · T557 · 혼합 4.3).

    예: `{state: s1, pivot: 3, confirm_days: 5, lookback_days: 60,
    mults: {안착: "1.5", 되밀림: "0.5"}}`.

    Raises:
        PlaybookConfigError: 키가 빠졌거나 · 모르는 칸 · 그 상태에 없는 국면 이름이거나 · 값이 범위
            밖인 경우(T1261 — 국면 이름을 잘못 적으면 그 배수는 영영 안 쓰이고 늘 1 배다).
    """
    where = f"{name}.entry_ref_regime_tilt"
    body = _known_fields(
        raw, where, frozenset({"state", "mults", "pivot", "confirm_days", "lookback_days"})
    )
    names = REF_REGIME_MULT_NAMES.get(str(body.get("state")))
    raw_mults = body.get("mults")
    if names is not None and isinstance(raw_mults, dict):
        wrong = sorted(
            str(k) for k in cast("dict[object, object]", raw_mults) if str(k) not in names
        )
        if wrong:
            _new_check_failed(
                f"{where}.mults 에 그 상태({body['state']})에 없는 국면 이름: {wrong} — "
                f"가능: {sorted(names)}",
                f"{where}.mults",
            )
    try:
        mults = _mapping(body["mults"], f"{name}.entry_ref_regime_tilt.mults")
        return RefRegimeTilt(
            state=str(body["state"]),
            mults={str(k): Decimal(str(v)) for k, v in mults.items()},
            pivot=int(str(body.get("pivot", 3))),
            confirm_days=int(str(body.get("confirm_days", 5))),
            lookback_days=int(str(body.get("lookback_days", 60))),
        )
    except (ArithmeticError, KeyError, TypeError, ValueError) as exc:
        raise PlaybookConfigError(f"{name}.entry_ref_regime_tilt — {exc}") from exc


def _ref_dist_tilt(raw: object, name: str) -> RefDistTilt:
    """기준 SMA 거리 띠 (T783 · P0).

    예: `{days: 200, bands: [{high: "4.86", mult: "0.5"}, {low: "4.86", mult: "1.75"}]}`.

    Raises:
        PlaybookConfigError: 키가 빠졌거나 값이 범위 밖인 경우.
    """
    where = f"{name}.entry_ref_dist_tilt"
    body = _known_fields(raw, where, frozenset({"days", "bands"}))
    try:
        bands: list[RefDistBand] = []
        for b in cast("list[object]", body["bands"]):
            band = _known_fields(b, f"{where}.bands", frozenset({"mult", "low", "high"}))
            bands.append(
                RefDistBand(
                    mult=Decimal(str(band["mult"])),
                    low=None if band.get("low") is None else Decimal(str(band["low"])),
                    high=None if band.get("high") is None else Decimal(str(band["high"])),
                )
            )
        return RefDistTilt(days=int(str(body["days"])), bands=tuple(bands))
    except PlaybookConfigError:
        raise
    except (ArithmeticError, KeyError, TypeError, ValueError, AttributeError) as exc:
        raise PlaybookConfigError(f"{name}.entry_ref_dist_tilt — {exc}") from exc


def _ref_vol_off(raw: object, name: str) -> RefVolOff:
    """기준 일봉 변동성 문 (T612 SV1 · 숏 보호).

    예: `{days: 20, min_pct: "3.5"}`.

    Raises:
        PlaybookConfigError: 키가 빠졌거나 값이 범위 밖인 경우.
    """
    body = _known_fields(raw, f"{name}.entry_ref_vol_off", frozenset({"days", "min_pct"}))
    try:
        return RefVolOff(days=int(str(body["days"])), min_pct=Decimal(str(body["min_pct"])))
    except (ArithmeticError, KeyError, TypeError, ValueError) as exc:
        raise PlaybookConfigError(f"{name}.entry_ref_vol_off — {exc}") from exc


def _ref_vol_rank(raw: object, name: str) -> RefVolRank:
    """기준 일봉 변동성 순위 문.

    예: `{days: 30, window: 365, min_rank: "67"}`.

    Raises:
        PlaybookConfigError: 키가 빠졌거나 값이 범위 밖인 경우.
    """
    body = _known_fields(
        raw, f"{name}.entry_ref_vol_rank", frozenset({"days", "window", "min_rank"})
    )
    try:
        return RefVolRank(
            days=int(str(body["days"])),
            window=int(str(body["window"])),
            min_rank=Decimal(str(body["min_rank"])),
        )
    except (ArithmeticError, KeyError, TypeError, ValueError) as exc:
        raise PlaybookConfigError(f"{name}.entry_ref_vol_rank — {exc}") from exc


def _rel_lag(raw: object, name: str) -> RelLag:
    """기준 종목보다 뒤처진 종목만 드는 문.

    예: `{days: 20, max_gap: "-0.018"}`.

    Raises:
        PlaybookConfigError: 키가 빠졌거나 값이 범위 밖인 경우.
    """
    body = _known_fields(raw, f"{name}.entry_rel_lag", frozenset({"days", "max_gap"}))
    try:
        return RelLag(days=int(str(body["days"])), max_gap=Decimal(str(body["max_gap"])))
    except (ArithmeticError, KeyError, TypeError, ValueError) as exc:
        raise PlaybookConfigError(f"{name}.entry_rel_lag — {exc}") from exc


def _washed(raw: object, name: str) -> WashedRule:
    """씻긴 시장 문.

    예: `{ref_days: 7, breadth_ma: 20, breadth_below: "0.4", lag_days: 3, lag_rank_days: 30,
    need: 2}`.

    Raises:
        PlaybookConfigError: 키가 빠졌거나 값이 범위 밖인 경우.
    """
    body = _known_fields(
        raw,
        f"{name}.entry_washed",
        frozenset({"ref_days", "breadth_ma", "breadth_below", "lag_days", "lag_rank_days", "need"}),
    )
    try:
        return WashedRule(
            ref_days=int(str(body["ref_days"])),
            breadth_ma=int(str(body["breadth_ma"])),
            breadth_below=Decimal(str(body["breadth_below"])),
            lag_days=int(str(body["lag_days"])),
            lag_rank_days=int(str(body["lag_rank_days"])),
            need=int(str(body["need"])),
        )
    except (ArithmeticError, KeyError, TypeError, ValueError) as exc:
        raise PlaybookConfigError(f"{name}.entry_washed — {exc}") from exc


def _event_window(raw: object, name: str) -> EventWindow:
    """발표 앞뒤 창 문.

    예: `{hours: 8, kinds: [cpi, jobs, fomc]}`.

    Raises:
        PlaybookConfigError: 키가 빠졌거나 값이 범위 밖인 경우.
    """
    body = _known_fields(raw, f"{name}.entry_event_window", frozenset({"hours", "kinds"}))
    try:
        kinds = body["kinds"]
        if not isinstance(kinds, list):
            raise TypeError("kinds 는 목록")
        return EventWindow(
            hours=Decimal(str(body["hours"])),
            kinds=tuple(str(k) for k in cast("list[object]", kinds)),
        )
    except (ArithmeticError, KeyError, TypeError, ValueError) as exc:
        raise PlaybookConfigError(f"{name}.entry_event_window — {exc}") from exc


def ranked_breadth(raw: object, name: str) -> RankedBreadthGate:
    """순위 폭 문 한 줄 (T1045).

    꼴: `{source, top, min_age_days, rank_days, ma_bars, below, exclude: [...]}`
    (`exclude` 는 선택).

    Args:
        raw: 선언 값.
        name: 오류 메시지에 쓸 위치.

    Returns:
        선언.

    Raises:
        PlaybookConfigError: 칸이 빠졌거나 · 모르는 칸이 있거나 · 값이 범위 밖인 경우 — 오타로 적은
            칸이 조용히 빠지면 선언한 문이 다른 값으로 돈다.
    """
    where = f"{name}.entry_ranked_breadth"
    body = _declared_body(
        raw,
        where,
        frozenset({"source", "top", "min_age_days", "rank_days", "ma_bars", "below", "exclude"}),
    )
    try:
        return RankedBreadthGate(
            source=str(body["source"]),
            top=int(str(body["top"])),
            min_age_days=int(str(body["min_age_days"])),
            rank_days=int(str(body["rank_days"])),
            ma_bars=int(str(body["ma_bars"])),
            below=Decimal(str(body["below"])),
            exclude=tuple(str(x) for x in _items(body.get("exclude"), f"{where}.exclude")),
        )
    except (ArithmeticError, KeyError, TypeError, ValueError) as exc:
        raise PlaybookConfigError(f"{where} — {exc}") from exc


def announcement_entry(raw: object, name: str) -> AnnouncementEntry:
    """공지 사건 다리 선언 한 줄 (T1045).

    꼴: `{kind: <공지 갈래>, active_hours: N, lead_hours: M}`(`active_hours` 선택 · 기본 2 ·
    `lead_hours` 선택 · 기본 0 — 미리 아는 사건만 쓴다 · T1052).

    Args:
        raw: 선언 값.
        name: 오류 메시지에 쓸 위치.

    Returns:
        선언.

    Raises:
        PlaybookConfigError: 칸이 빠졌거나 · 모르는 칸이 있거나 · 값이 범위 밖인 경우.
    """
    where = f"{name}.entry_announcement"
    body = _declared_body(raw, where, frozenset({"kind", "active_hours", "lead_hours"}))
    try:
        return AnnouncementEntry(
            kind=str(body["kind"]),
            active_hours=int(str(body.get("active_hours", 2))),
            lead_hours=int(str(body.get("lead_hours", 0))),
        )
    except (ArithmeticError, KeyError, TypeError, ValueError) as exc:
        raise PlaybookConfigError(f"{where} — {exc}") from exc


def open_bar_add(raw: object, name: str, *, full_ride: bool = True) -> OpenBarAdd:
    """개장 점검 봉 더 싣기 한 줄 (T1045).

    꼴: `{market: NASDAQ, timeframe: 1h, atr_period, atr_mult, frac}`.

    Args:
        raw: 선언 값.
        name: 오류 메시지에 쓸 위치.
        full_ride: 같은 매매법이 반익 없이 끝까지 가는가.

    Returns:
        선언.

    Raises:
        PlaybookConfigError: 칸이 빠졌거나 · 모르는 칸이 있거나 · 값이 범위 밖이거나 · 반익이 있는
            매매법인 경우(불타기와 같은 칸이라 같은 이유 — `_add_on` 주석).
    """
    where = f"{name}.open_bar_add"
    if not full_ride:
        raise PlaybookConfigError(f"{where} — 더 싣기는 반익 없는(full_ride) 매매법에만 켠다")
    body = _declared_body(
        raw, where, frozenset({"market", "timeframe", "atr_period", "atr_mult", "frac"})
    )
    try:
        return OpenBarAdd(
            market=_enum(Market, body["market"], f"{where}.market"),
            timeframe=_enum(Timeframe, body["timeframe"], f"{where}.timeframe"),
            atr_period=int(str(body["atr_period"])),
            atr_mult=Decimal(str(body["atr_mult"])),
            frac=Decimal(str(body["frac"])),
        )
    except (ArithmeticError, KeyError, TypeError, ValueError) as exc:
        raise PlaybookConfigError(f"{where} — {exc}") from exc


def market_lock(raw: object, name: str, *, full_ride: bool = True) -> MarketLock:
    """시장 상태 일부 확정 한 줄 (T1060).

    꼴: `{frac, check_hours, rank_max, ref_hours, ref_rise, funding: {source, settle_hours,
    min_symbols, avg, window_days, min_history}}`.

    Args:
        raw: 선언 값.
        name: 오류 메시지에 쓸 위치.
        full_ride: 같은 매매법이 반익 없이 끝까지 가는가.

    Returns:
        선언.

    Raises:
        PlaybookConfigError: 칸이 빠졌거나 · 모르는 칸이 있거나 · 값이 범위 밖이거나 · 반익이 있는
            매매법인 경우(원장의 반익 칸을 같이 쓴다 — 두 길이 한 칸을 다투면 한쪽이 조용히 빠진다).
    """
    where = f"{name}.market_lock"
    if not full_ride:
        raise PlaybookConfigError(f"{where} — 일부 확정은 반익 없는(full_ride) 매매법에만 켠다")
    body = _declared_body(
        raw,
        where,
        frozenset({"frac", "check_hours", "rank_max", "ref_hours", "ref_rise", "funding"}),
    )
    inner = _declared_body(
        body.get("funding"),
        f"{where}.funding",
        frozenset({"source", "settle_hours", "min_symbols", "avg", "window_days", "min_history"}),
    )
    try:
        return MarketLock(
            frac=Decimal(str(body["frac"])),
            check_hours=int(str(body["check_hours"])),
            rank_max=Decimal(str(body["rank_max"])),
            ref_hours=int(str(body["ref_hours"])),
            ref_rise=Decimal(str(body["ref_rise"])),
            funding=FundingRankRule(
                source=str(inner["source"]),
                settle_hours=int(str(inner["settle_hours"])),
                min_symbols=int(str(inner["min_symbols"])),
                avg=int(str(inner["avg"])),
                window_days=int(str(inner["window_days"])),
                min_history=int(str(inner["min_history"])),
            ),
        )
    except (ArithmeticError, KeyError, TypeError, ValueError) as exc:
        raise PlaybookConfigError(f"{where} — {exc}") from exc


_COIN_LOCK_KEYS = {
    "funding_up": frozenset(
        {"name", "kind", "frac", "check_hours", "first_on"}
        | {"ret_hours", "ret_min", "fund_hours", "fund_source"}
    ),
    "rsi_low": frozenset(
        {"name", "kind", "frac", "check_hours", "first_on"}
        | {"rsi_timeframe", "rsi_period", "rsi_max"}
    ),
}


def coin_locks(raw: object, name: str, *, full_ride: bool = True) -> tuple[CoinLock, ...]:
    """코인 상태 잠그기 열 (T1060 · 둘째 · 셋째 잠그기).

    꼴: `[{name, kind: funding_up, frac, check_hours, first_on, ret_hours, ret_min, fund_hours,
    fund_source}, {name, kind: rsi_low, frac, check_hours, first_on, rsi_timeframe, rsi_period,
    rsi_max}, …]` — 같은 점검 시각에는 이 차례로 본다.

    Args:
        raw: 선언 값(열).
        name: 오류 메시지에 쓸 위치.
        full_ride: 같은 매매법이 반익 없이 끝까지 가는가.

    Returns:
        선언 열.

    Raises:
        PlaybookConfigError: 열이 아니거나 · 칸이 빠졌거나 · 모르는 칸 · 꼴 · 이름이 겹치거나 ·
            값이 범위 밖이거나 · 반익이 있는 매매법인 경우.
    """
    where = f"{name}.coin_locks"
    if not full_ride:
        raise PlaybookConfigError(f"{where} — 일부 확정은 반익 없는(full_ride) 매매법에만 켠다")
    if not isinstance(raw, list):
        raise PlaybookConfigError(f"{where} — 열이어야 한다")
    out: list[CoinLock] = []
    for index, item in enumerate(cast("list[object]", raw)):
        at = f"{where}[{index}]"
        kind = str(_mapping(item, at).get("kind", ""))
        keys = _COIN_LOCK_KEYS.get(kind)
        if keys is None:
            raise PlaybookConfigError(f"{at} — 모르는 꼴 {kind!r}(funding_up · rsi_low)")
        body = _declared_body(item, at, keys)
        try:
            lock_name = str(body["name"])
            frac = Decimal(str(body["frac"]))
            check_hours = int(str(body["check_hours"]))
            first_on = _flag(body["first_on"], f"{at}.first_on")
            if kind == "funding_up":
                lock: CoinLock = CoinFundingLock(
                    name=lock_name,
                    frac=frac,
                    check_hours=check_hours,
                    first_on=first_on,
                    ret_hours=int(str(body["ret_hours"])),
                    ret_min=Decimal(str(body["ret_min"])),
                    fund_hours=int(str(body["fund_hours"])),
                    fund_source=str(body["fund_source"]),
                )
            else:
                lock = CoinRsiLock(
                    name=lock_name,
                    frac=frac,
                    check_hours=check_hours,
                    first_on=first_on,
                    frame=Timeframe(str(body["rsi_timeframe"])),
                    period=int(str(body["rsi_period"])),
                    rsi_max=Decimal(str(body["rsi_max"])),
                )
        except (ArithmeticError, KeyError, TypeError, ValueError) as exc:
            raise PlaybookConfigError(f"{at} — {exc}") from exc
        if any(other.name == lock.name for other in out):
            raise PlaybookConfigError(f"{at} — 이름 {lock.name!r} 이 겹친다")
        out.append(lock)
    return tuple(out)


def _flag(raw: object, where: str) -> bool:
    """참 · 거짓 칸 — YAML 불만 받는다(문자열 "false" 가 참으로 읽히지 않게)."""
    if not isinstance(raw, bool):
        raise PlaybookConfigError(f"{where} — true · false 여야 한다: {raw!r}")
    return raw


def _trail_after_r(raw: object, name: str) -> TrailAfterR:
    """R 배 뒤 따라가는 손절.

    예: `{r: "1.0", bars: 5}`.

    Raises:
        PlaybookConfigError: 키가 빠졌거나 값이 범위 밖인 경우.
    """
    body = _known_fields(raw, f"{name}.trail_after_r", frozenset({"r", "bars"}))
    try:
        return TrailAfterR(r=Decimal(str(body["r"])), bars=int(str(body["bars"])))
    except (ArithmeticError, KeyError, TypeError, ValueError) as exc:
        raise PlaybookConfigError(f"{name}.trail_after_r — {exc}") from exc


def _early_entry(raw: object, name: str) -> EarlyEntry:
    """조기 진입 한 줄 — `{minute: 30}` (T345 · P125B).

    Raises:
        PlaybookConfigError: 키가 빠졌거나 값이 범위 밖인 경우.
    """
    body = _known_fields(raw, f"{name}.early_entry", frozenset({"minute"}))
    try:
        return EarlyEntry(minute=int(str(body["minute"])))
    except (ArithmeticError, KeyError, ValueError) as exc:
        raise PlaybookConfigError(f"{name}.early_entry — {exc}") from exc


def _ref_vol_pct(raw: object, name: str) -> RefVolPct:
    """기준 종목 변동성 백분위 문 한 줄 — `{bars: 120, rank: 500, low: "0.816"}` (T329).

    Raises:
        PlaybookConfigError: 키가 빠졌거나 값이 범위 밖인 경우.
    """
    body = _known_fields(raw, f"{name}.entry_ref_vol_pct", frozenset({"bars", "rank", "low"}))
    try:
        return RefVolPct(
            bars=int(str(body["bars"])),
            rank=int(str(body["rank"])),
            low=Decimal(str(body["low"])),
        )
    except (ArithmeticError, KeyError, ValueError) as exc:
        raise PlaybookConfigError(f"{name}.entry_ref_vol_pct — {exc}") from exc


def _add_on(raw: object, name: str, *, full_ride: bool = True) -> AddOn:
    """불타기 한 줄 — `{confirm_pct: "0.105", frac: "0.5"}` (T308).

    Args:
        raw: 선언 값.
        name: 오류 메시지에 쓸 위치.
        full_ride: 같은 매매법이 반익 없이 끝까지 가는가.

    Raises:
        PlaybookConfigError: 키가 빠졌거나 값이 범위 밖이거나 · 반익이 있는 매매법인 경우.

    Note:
        🔴 **반익 없는 매매법(`full_ride`)에만 켠다.** 반익 주문은 처음 계약의 절반을 덜게 짜여 있어
        불타기로 커진 포지션과 섞이면 덜 계약 · 손익 · 청산가 계산이 모두 어긋난다. 잰 것도
        반익 없는 두 다리(돌파 롱 · MACD 숏)뿐이다.
    """
    if not full_ride:
        raise PlaybookConfigError(f"{name}.add_on — 불타기는 반익 없는(full_ride) 매매법에만 켠다")
    body = _known_fields(raw, f"{name}.add_on", frozenset({"confirm_pct", "frac"}))
    try:
        return AddOn(
            confirm_pct=Decimal(str(body["confirm_pct"])),
            frac=Decimal(str(body["frac"])),
        )
    except (ArithmeticError, KeyError, ValueError) as exc:
        raise PlaybookConfigError(f"{name}.add_on — {exc}") from exc


def quiet_add(raw: object, name: str, *, full_ride: bool = True) -> QuietAdd:
    """조용한 반등에 더 싣기 한 줄 — `{vol_ratio: "0.82…", frac: "0.5"}` (T318 · 494차).

    Args:
        raw: 선언 값.
        name: 오류 메시지에 쓸 위치.
        full_ride: 같은 매매법이 반익 없이 끝까지 가는가.

    Raises:
        PlaybookConfigError: 키가 빠졌거나 값이 범위 밖이거나 · 반익이 있는 매매법인 경우.

    Note:
        불타기(`add_on`)와 같은 칸(한 매매 한 번)을 쓰므로 같은 이유로 반익 없는 매매법에만 켠다.
    """
    if not full_ride:
        raise PlaybookConfigError(
            f"{name}.quiet_add — 더 싣기는 반익 없는(full_ride) 매매법에만 켠다"
        )
    body = _known_fields(raw, f"{name}.quiet_add", frozenset({"vol_ratio", "frac"}))
    try:
        return QuietAdd(
            vol_ratio=Decimal(str(body["vol_ratio"])),
            frac=Decimal(str(body["frac"])),
        )
    except (ArithmeticError, KeyError, ValueError) as exc:
        raise PlaybookConfigError(f"{name}.quiet_add — {exc}") from exc


def depth_tilt(raw: object, name: str) -> DepthTilt:
    """돌파 깊이 크기 기울이기 한 줄 — `{low, high, down, up}` (T307 · 468차).

    Args:
        raw: 선언 값.
        name: 오류 메시지에 쓸 위치.

    Returns:
        선언.

    Raises:
        PlaybookConfigError: 키가 빠졌거나 값이 범위 밖인 경우.
    """
    body = _known_fields(
        raw,
        f"{name}.depth_tilt",
        frozenset({"low", "high", "down", "up", "bb_period", "bb_k", "atr_period"}),
    )
    try:
        return DepthTilt(
            low=Decimal(str(body["low"])),
            high=Decimal(str(body["high"])),
            down=Decimal(str(body["down"])),
            up=Decimal(str(body["up"])),
            bb_period=int(body.get("bb_period", 20)),
            bb_k=Decimal(str(body.get("bb_k", "2"))),
            atr_period=int(body.get("atr_period", 14)),
        )
    except (ArithmeticError, KeyError, TypeError, ValueError) as exc:
        raise PlaybookConfigError(f"{name}.depth_tilt — {exc}") from exc


_SMA_TILT_KEYS = frozenset({"timeframe", "period", "mult", "back", "low", "high"})
_BAR_TILT_KEYS = frozenset({"timeframe", "feature", "mult", "period", "low", "high"})


def sma_tilts(raw: object, name: str) -> tuple[SmaTilt, ...]:
    """상위 봉 이평 띠 크기 목록 (T359).

    예: `[{timeframe: 1d, period: 20, low: "3.994", high: "9.249", mult: "0.75"}, …]`.

    Args:
        raw: 선언 값(목록).
        name: 오류 메시지에 쓸 위치.

    Returns:
        선언 튜플(적힌 순서 · 배수는 세션이 곱한다).

    Raises:
        PlaybookConfigError: 목록이 아니거나 키가 빠졌거나 값이 범위 밖인 경우.
    """
    if not isinstance(raw, list):
        raise PlaybookConfigError(f"{name}.sma_tilts 는 목록이다: {raw!r}")
    out: list[SmaTilt] = []
    for k, item in enumerate(cast("list[object]", raw)):
        body = _known_fields(item, f"{name}.sma_tilts[{k}]", _SMA_TILT_KEYS)
        try:
            out.append(
                SmaTilt(
                    timeframe=Timeframe(str(body["timeframe"])),
                    period=int(body["period"]),
                    mult=Decimal(str(body["mult"])),
                    back=int(body.get("back", 0)),
                    low=None if body.get("low") is None else Decimal(str(body["low"])),
                    high=None if body.get("high") is None else Decimal(str(body["high"])),
                )
            )
        except (ArithmeticError, KeyError, TypeError, ValueError) as exc:
            raise PlaybookConfigError(f"{name}.sma_tilts[{k}] — {exc}") from exc
    return tuple(out)


def bar_tilts(raw: object, name: str) -> tuple[BarTilt, ...]:
    """닫힌 상위 봉 하나의 ATR% · 몸통 비율 · SMA 기울기 띠 크기 목록 (T406 · CL0 · DB · T551 CDe).

    예: `[{timeframe: 4h, feature: atr_pct, period: 14, high: "3.1252", mult: "0"}]` ·
    `[{timeframe: 4h, feature: sma_slope5_pct, period: 20, low: "<값>", mult: "0"}]`
    (기울기가 띠 안이면 건너뜀).

    Args:
        raw: 선언 값(목록).
        name: 오류 메시지에 쓸 위치.

    Returns:
        선언 튜플(적힌 순서 · 배수는 세션이 곱한다).

    Raises:
        PlaybookConfigError: 목록이 아니거나 키가 빠졌거나 값이 범위 밖인 경우.
    """
    if not isinstance(raw, list):
        raise PlaybookConfigError(f"{name}.bar_tilts 는 목록이다: {raw!r}")
    out: list[BarTilt] = []
    for k, item in enumerate(cast("list[object]", raw)):
        body = _known_fields(item, f"{name}.bar_tilts[{k}]", _BAR_TILT_KEYS)
        try:
            out.append(
                BarTilt(
                    timeframe=Timeframe(str(body["timeframe"])),
                    feature=str(body["feature"]),
                    mult=Decimal(str(body["mult"])),
                    period=int(body.get("period", 14)),
                    low=None if body.get("low") is None else Decimal(str(body["low"])),
                    high=None if body.get("high") is None else Decimal(str(body["high"])),
                )
            )
        except (ArithmeticError, KeyError, TypeError, ValueError) as exc:
            raise PlaybookConfigError(f"{name}.bar_tilts[{k}] — {exc}") from exc
    return tuple(out)


_SAME_BAR_RANK_KEYS = frozenset({"timeframe", "lookback_bars", "wait_s"})


def same_bar_rank(raw: object, name: str) -> SameBarRank:
    """같은 신호 봉 진입 차례 한 줄 (T1162 ⑥).

    예: `{timeframe: 1h, lookback_bars: 2880, wait_s: "8"}`.

    Args:
        raw: 선언 값(사전).
        name: 오류 메시지에 쓸 위치.

    Returns:
        선언.

    Raises:
        PlaybookConfigError: 모르는 칸 · 빠진 칸 · 값이 범위 밖인 경우.
    """
    where = f"{name}.same_bar_rank"
    body = _declared_body(raw, where, _SAME_BAR_RANK_KEYS)
    try:
        return SameBarRank(
            timeframe=Timeframe(str(body["timeframe"])),
            lookback_bars=int(body["lookback_bars"]),
            wait_s=Decimal(str(body["wait_s"])),
        )
    except (ArithmeticError, KeyError, TypeError, ValueError) as exc:
        raise PlaybookConfigError(f"{where} — {exc}") from exc


_ROOM_TILT_KEYS = frozenset({"timeframe", "high", "mult", "pivot_k", "band_sigma", "min_bars"})


def room_tilt(raw: object, name: str) -> RoomTilt:
    """숏 앵커드 VWAP 아래 띠 깬 정도 기울임 한 줄 (T1162 ⑪).

    예: `{timeframe: 4h, high: "<문턱>", mult: "1.5", pivot_k: 3, band_sigma: "1", min_bars: 61}`.

    Args:
        raw: 선언 값(사전).
        name: 오류 메시지에 쓸 위치.

    Returns:
        선언.

    Raises:
        PlaybookConfigError: 모르는 칸 · 빠진 칸 · 값이 범위 밖인 경우.
    """
    where = f"{name}.room_tilt"
    body = _declared_body(raw, where, _ROOM_TILT_KEYS)
    try:
        return RoomTilt(
            timeframe=Timeframe(str(body["timeframe"])),
            high=Decimal(str(body["high"])),
            mult=Decimal(str(body["mult"])),
            pivot_k=int(body.get("pivot_k", 3)),
            band_sigma=Decimal(str(body.get("band_sigma", "1"))),
            min_bars=int(body.get("min_bars", 61)),
        )
    except (ArithmeticError, KeyError, TypeError, ValueError) as exc:
        raise PlaybookConfigError(f"{where} — {exc}") from exc


def size_windows(raw: object, name: str) -> DateWindows:
    """날짜 창 크기 (T389 · G2).

    예: `{mult: "0.5", evaluated_through: 2026-09-30, windows: [[2026-04-01, 2026-04-28], …]}`.

    Args:
        raw: 선언 값(사전).
        name: 오류 메시지에 쓸 위치.

    Returns:
        선언.

    Raises:
        PlaybookConfigError: 키가 빠졌거나 날짜 · 값이 말이 안 되는 경우.
    """
    body = _known_fields(
        raw, f"{name}.size_windows", frozenset({"mult", "windows", "evaluated_through"})
    )
    try:
        spans: object = body["windows"]
        if not isinstance(spans, list):
            raise TypeError(f"windows 는 목록이다: {spans!r}")
        windows: list[tuple[date, date]] = []
        for item in cast("list[object]", spans):
            if not isinstance(item, list) or len(cast("list[object]", item)) != 2:
                raise TypeError(f"창은 [첫날, 끝날] 이다: {item!r}")
            pair = cast("list[object]", item)
            windows.append((_day(pair[0]), _day(pair[1])))
        return DateWindows(
            mult=Decimal(str(body["mult"])),
            windows=tuple(windows),
            evaluated_through=_day(body["evaluated_through"]),
        )
    except (ArithmeticError, KeyError, TypeError, ValueError) as exc:
        raise PlaybookConfigError(f"{name}.size_windows — {exc}") from exc


def _day(raw: object) -> date:
    """YAML 날짜(이미 `date` 이거나 ISO 문자열) → `date`."""
    if isinstance(raw, datetime):
        raise TypeError(f"날짜만 받는다(시각 없음): {raw!r}")
    if isinstance(raw, date):
        return raw
    return date.fromisoformat(str(raw))


def new_high_tilt(raw: object, name: str) -> NewHighTilt:
    """전고점 크기 기울이기 한 줄 — `{days: 120, on: "1.88", off: "0.94"}` (446 · 447차).

    Args:
        raw: 선언 값.
        name: 오류 메시지에 쓸 위치.

    Returns:
        선언.

    Raises:
        PlaybookConfigError: 키가 빠졌거나 값이 범위 밖인 경우.
    """
    body = _known_fields(raw, f"{name}.new_high_tilt", frozenset({"days", "on", "off"}))
    try:
        return NewHighTilt(
            days=int(body["days"]),
            on=Decimal(str(body["on"])),
            off=Decimal(str(body["off"])),
        )
    except (ArithmeticError, KeyError, TypeError, ValueError) as exc:
        raise PlaybookConfigError(f"{name}.new_high_tilt — {exc}") from exc


def _vol_target(raw: object, name: str) -> VolTarget:
    """변동성 목표 크기 한 줄 — `{scale: "0.4276", days: 30, low: "0.5", high: "1.5"}` (T304).

    Raises:
        PlaybookConfigError: 키가 빠졌거나 값이 범위 밖인 경우.
    """
    body = _known_fields(
        raw, f"{name}.entry_vol_target", frozenset({"scale", "days", "low", "high"})
    )
    try:
        return VolTarget(
            scale=Decimal(str(body["scale"])),
            days=int(str(body["days"])),
            low=Decimal(str(body["low"])),
            high=Decimal(str(body["high"])),
        )
    except (ArithmeticError, KeyError, ValueError) as exc:
        raise PlaybookConfigError(f"{name}.entry_vol_target — {exc}") from exc


def _fund_dd_max(body: Mapping[str, object], name: str) -> Decimal | None:
    """`entry_fund_dd_max` 한 줄 — 0 < 값 < 1 (T304 #1).

    Raises:
        PlaybookConfigError: 숫자가 아니거나 0 과 1 사이가 아닌 경우.
    """
    raw = body.get("entry_fund_dd_max")
    if raw is None:
        return None
    try:
        made = Decimal(str(raw))
    except ArithmeticError as exc:
        raise PlaybookConfigError(f"{name}.entry_fund_dd_max — {exc}") from exc
    if not Decimal(0) < made < Decimal(1):
        raise PlaybookConfigError(f"{name}.entry_fund_dd_max {made} — 0 과 1 사이여야 한다")
    return made


def _positive_int(body: Mapping[str, object], key: str, name: str) -> int | None:
    """양의 정수 한 줄 — `max_hold_bars`(시간 청산) · `legs_revision`(다리 개정 번호) (411차).

    Raises:
        PlaybookConfigError: 정수가 아니거나 1 보다 작은 경우.
    """
    raw = body.get(key)
    if raw is None:
        return None
    if isinstance(raw, bool) or not isinstance(raw, int) or raw < 1:
        raise PlaybookConfigError(f"{name}.{key} {raw!r} — 1 이상의 정수여야 한다")
    return raw


def _positive_decimal(body: Mapping[str, object], key: str, name: str) -> Decimal | None:
    """양의 십진수 한 줄 — `take_profit_r`(R 배 고정 익절 · T1162).

    Raises:
        PlaybookConfigError: 수가 아니거나 0 이하인 경우(조용히 끄지 않는다 · 규칙 #8).
    """
    raw = body.get(key)
    if raw is None:
        return None
    try:
        value = Decimal(str(raw))
    except (ArithmeticError, ValueError) as exc:
        raise PlaybookConfigError(f"{name}.{key} {raw!r} — 수여야 한다") from exc
    if isinstance(raw, bool) or not value.is_finite() or value <= 0:
        raise PlaybookConfigError(f"{name}.{key} {raw!r} — 0 보다 큰 수여야 한다")
    return value


def _fresh_close_off(body: Mapping[str, object], name: str) -> str | None:
    """`fresh_close_off` — 신선도 문을 일부러 안 둔다는 선언과 그 까닭 (T1224).

    Args:
        body: 매매법 선언 전체(문 값과 같이 적혔는지 본다).
        name: 오류 문구용 이름.

    Returns:
        까닭 글(앞뒤 공백을 뗀 것). 없으면 None.

    Raises:
        PlaybookConfigError: 글이 아니거나 비었거나 · 문 값(`fresh_close_hours` ·
            `fresh_close_minutes`)과 같이 적힌 경우 — 문을 두면서 끈다고 적으면 어느 쪽이 뜻인지
            선언만 보고 가릴 수 없다.
    """
    raw = body.get("fresh_close_off")
    if raw is None:
        return None
    if not isinstance(raw, str) or not raw.strip():
        raise PlaybookConfigError(f"{name}.fresh_close_off {raw!r} — 까닭을 글로 적는다")
    if body.get("fresh_close_hours") is not None or body.get("fresh_close_minutes") is not None:
        raise PlaybookConfigError(
            f"{name}.fresh_close_off — 신선도 문 값(fresh_close_hours · fresh_close_minutes)과 "
            "같이 적을 수 없다(문을 두든 끄든 하나만)"
        )
    return raw.strip()


def _atr_trail_exit(body: Mapping[str, object], name: str) -> AtrTrailExit | None:
    """`trail_exit_atr_long: {timeframe, period, mult}` 한 줄 (T973).

    Raises:
        PlaybookConfigError: 모양이 틀렸거나 값이 범위 밖인 경우.
    """
    raw = body.get("trail_exit_atr_long")
    if raw is None:
        return None
    if not isinstance(raw, Mapping):
        raise PlaybookConfigError(
            f"{name}.trail_exit_atr_long — {{timeframe, period, mult}} 꼴이어야 한다"
        )
    spec = _known_fields(
        dict(cast("Mapping[str, object]", raw)),
        f"{name}.trail_exit_atr_long",
        frozenset({"timeframe", "period", "mult"}),
    )
    try:
        return AtrTrailExit(
            timeframe=Timeframe(str(spec["timeframe"])),
            period=int(str(spec["period"])),
            mult=Decimal(str(spec["mult"])),
        )
    except (KeyError, ValueError, ArithmeticError) as exc:
        raise PlaybookConfigError(f"{name}.trail_exit_atr_long — {exc}") from exc


def _size_mult_power(body: Mapping[str, object], name: str) -> Decimal | None:
    """`size_mult_power` 한 줄 — 0 < 값 ≤ 3(T15 기울기 제곱).

    Raises:
        PlaybookConfigError: 숫자가 아니거나 범위 밖인 경우.
    """
    raw = body.get("size_mult_power")
    if raw is None:
        return None
    try:
        made = Decimal(str(raw))
    except ArithmeticError as exc:
        raise PlaybookConfigError(f"{name}.size_mult_power — {exc}") from exc
    if not Decimal(0) < made <= Decimal(3):
        raise PlaybookConfigError(f"{name}.size_mult_power {made} — 0 초과 3 이하여야 한다")
    return made


_KNOWN_KEYS = frozenset(field.name for field in fields(Playbook)) - {"playbook_id"}
"""선언에 쓸 수 있는 키 — `Playbook` 의 필드에서 나온다(`playbook_id` 는 매핑의 키다).

🔴 **모르는 키를 조용히 넘기지 않기 위해 있다.** 이 검사가 없던 동안 `notional_fit` 같은 키는
파일에 적어도 아무 일이 없었고, 그래서 측정한 장치를 선언하지 못한 채 "코드에 없으니 적지 말자"는
주석만 쌓였다(T286). 오타 한 글자가 규칙을 통째로 지우는 것도 같은 구멍이다 — `risk.yml`·
`costs.yml`·구조물 파라미터는 이미 거부한다.
"""


def _load_file(target: Path) -> list[Playbook]:
    """선언 파일 하나를 읽는다.

    Args:
        target: 선언 파일.

    Returns:
        그 파일의 플레이북 전부. 선언 순서를 지킨다.

    Raises:
        PlaybookConfigError: 파일이 없거나 값이 잘못된 경우.

    Note:
        🔴 **선언 순서를 지킨다.** 정렬하면 파일을 읽는 사람이 보는 순서와 리포트에
        찍히는 순서가 갈라진다.
    """
    if not target.exists():
        raise PlaybookConfigError(
            f"{target} 이 없다 — 플레이북이 안 도는 측정은 옛 무플레이북 측정과 "
            f"구분이 안 된다. 선언을 만들어라"
        )
    try:
        parsed = yaml.safe_load(target.read_text(encoding="utf-8"))
    except (OSError, yaml.YAMLError) as exc:
        raise PlaybookConfigError(f"{target} 를 읽을 수 없다: {exc}") from exc
    declared = _mapping(parsed, f"{target} 최상위").get("playbooks")
    if not declared:
        raise PlaybookConfigError(f"{target} 에 playbooks 항목이 비어 있다")
    return _parse_declared(declared)


def parse_block(name: str, raw_body: object, *, stored: bool = False) -> Playbook:
    """선언 블록 하나(YAML 의 `playbooks.<name>` 값과 같은 모양)를 플레이북으로 (T349).

    Args:
        name: 플레이북 id.
        raw_body: 블록(매핑). DB 선언 · API 검증이 파일과 **같은 파서**로 읽으려고 연 문.
        stored: DB 에 **이미 저장된** 선언을 되읽는가. 참이면 T1261 에서 새로 붙인 검사(하위 칸 ·
            맨 위 참 · 거짓)에 걸려도 멈추지 않고 경고 사건을 남긴 뒤 옛 해석으로 읽는다
            (`_new_check_failed`). 새로 넣는 선언(API 검증)은 거짓 그대로 둔다.

    Returns:
        플레이북.

    Raises:
        PlaybookConfigError: 모르는 키 · 빠진 키 · 값 모양이 틀린 경우 — 파일과 같은 기준
            (`stored` 일 때 T1261 새 검사만 경고로 낮춘다 · 그 전부터 있던 검사는 그대로 멈춘다).
    """
    token = _STORED_DECL.set(str(name) if stored else None)
    try:
        return _parse_declared({name: raw_body})[0]
    finally:
        _STORED_DECL.reset(token)


def _parse_declared(declared: object) -> list[Playbook]:
    """`playbooks` 매핑 전부를 선언 순서대로 읽는다 — 파일 · DB 가 같은 길을 탄다."""
    out: list[Playbook] = []
    for name, raw_body in _mapping(declared, "playbooks").items():
        where = f"playbooks.{name}"
        body = _mapping(raw_body, where)
        unknown = sorted(set(body) - _KNOWN_KEYS)
        if unknown:
            raise PlaybookConfigError(
                f"playbooks.{name} 에 모르는 키가 있다: {unknown} — 조용히 무시하면 선언한 규칙이 "
                f"안 도는 채로 측정이 돈다. 허용: {sorted(_KNOWN_KEYS)}"
            )
        # T1261 ④ — 맨 위 참 · 거짓 칸은 진짜 불만 받는다(`bool("false")` 는 참이다).
        full_ride = _top_flag(body, "full_ride", where, False)
        try:
            out.append(
                Playbook(
                    playbook_id=str(name),
                    version=str(body["version"]),
                    market_groups=tuple(
                        _enum(MarketGroup, group, "market_groups")
                        for group in _items(body["market_groups"], "market_groups")
                    ),
                    timeframe=_enum(Timeframe, body["timeframe"], "timeframe"),
                    regimes=tuple(
                        _enum(PlaybookRegime, regime, "regimes")
                        for regime in _items(body["regimes"], "regimes")
                    ),
                    primary_family=_enum(Family, body["primary_family"], "primary_family"),
                    primary_flags=tuple(
                        str(flag) for flag in _items(body.get("primary_flags"), "primary_flags")
                    ),
                    supporting=tuple(
                        _enum(Family, family, "supporting")
                        for family in _items(body.get("supporting"), "supporting")
                    ),
                    setups=tuple(str(setup) for setup in _items(body.get("setups"), "setups")),
                    conflicts=tuple(
                        _conflict(rule, where)
                        for rule in _items(body.get("conflicts"), "conflicts")
                    ),
                    backtest_note=str(body.get("backtest_note", "")),
                    # ⭐ 펀드 배분 선언 (T201 · 2.0.0) — 없으면 None = 기존 동작 불변.
                    weight_mode=(
                        None if body.get("weight_mode") is None else str(body["weight_mode"])
                    ),
                    alt_leverage=(
                        None
                        if body.get("alt_leverage") is None
                        else Decimal(str(body["alt_leverage"]))
                    ),
                    # ⛔ 기본값 거짓 — 안 적은 동결 버전의 판정이 바뀌면 안 된다 (§5.6.2).
                    guard_holdings=_top_flag(body, "guard_holdings", where, False),
                    trail_stops=_top_flag(body, "trail_stops", where, False),
                    hold_while_trend=_top_flag(body, "hold_while_trend", where, False),
                    needs_delta=_top_flag(body, "needs_delta", where, False),
                    venue_bars=_positive_int(body, "venue_bars", where),
                    hold_level=_top_flag(body, "hold_level", where, False),
                    ratchet_boxes=_top_flag(body, "ratchet_boxes", where, False),
                    trail_ma=(None if body.get("trail_ma") is None else int(body["trail_ma"])),
                    trail_pad_atr=(
                        None
                        if body.get("trail_pad_atr") is None
                        else Decimal(str(body["trail_pad_atr"]))
                    ),
                    trail_lookback=(
                        None if body.get("trail_lookback") is None else int(body["trail_lookback"])
                    ),
                    adx_exit_long=(
                        None if body.get("adx_exit_long") is None else int(body["adx_exit_long"])
                    ),
                    adx_exit_short=(
                        None if body.get("adx_exit_short") is None else int(body["adx_exit_short"])
                    ),
                    adx_exit_above_long=(
                        None
                        if body.get("adx_exit_above_long") is None
                        else int(body["adx_exit_above_long"])
                    ),
                    ma_exit_below_long=(
                        None
                        if body.get("ma_exit_below_long") is None
                        else int(body["ma_exit_below_long"])
                    ),
                    ma_exit_above_short=(
                        None
                        if body.get("ma_exit_above_short") is None
                        else int(body["ma_exit_above_short"])
                    ),
                    high_exit_short=(
                        None
                        if body.get("high_exit_short") is None
                        else int(body["high_exit_short"])
                    ),
                    entry_off=_top_flag(body, "entry_off", where, False),
                    breakeven_after_r=(
                        None
                        if body.get("breakeven_after_r") is None
                        else Decimal(str(body["breakeven_after_r"]))
                    ),
                    trail_exit_atr_long=_atr_trail_exit(body, where),
                    band_exit_after_r=(
                        None
                        if body.get("band_exit_after_r") is None
                        else band_exit_after_r(body["band_exit_after_r"], where)
                    ),
                    take_profit_r=_positive_decimal(body, "take_profit_r", where),
                    trail_exit_pct_long=(
                        None
                        if body.get("trail_exit_pct_long") is None
                        else Decimal(str(body["trail_exit_pct_long"]))
                    ),
                    macd_exit_below_long=(
                        None
                        if body.get("macd_exit_below_long") is None
                        else _top_flag(body, "macd_exit_below_long", where, False)
                    ),
                    macd_exit_above_short=(
                        None
                        if body.get("macd_exit_above_short") is None
                        else _top_flag(body, "macd_exit_above_short", where, False)
                    ),
                    entry_ref_return_band=(
                        None
                        if body.get("entry_ref_return_band") is None
                        else _ref_band(body["entry_ref_return_band"], where)
                    ),
                    entry_ref_surge_cap=(
                        None
                        if body.get("entry_ref_surge_cap") is None
                        else _ref_surge(body["entry_ref_surge_cap"], where)
                    ),
                    entry_ref_sma_down=(
                        None
                        if body.get("entry_ref_sma_down") is None
                        else _ref_sma_down(body["entry_ref_sma_down"], where)
                    ),
                    entry_ref_vol_pct=(
                        None
                        if body.get("entry_ref_vol_pct") is None
                        else _ref_vol_pct(body["entry_ref_vol_pct"], where)
                    ),
                    entry_ref_dist_tilt=(
                        None
                        if body.get("entry_ref_dist_tilt") is None
                        else _ref_dist_tilt(body["entry_ref_dist_tilt"], where)
                    ),
                    entry_ref_vol_off=(
                        None
                        if body.get("entry_ref_vol_off") is None
                        else _ref_vol_off(body["entry_ref_vol_off"], where)
                    ),
                    entry_ref_vol_rank=(
                        None
                        if body.get("entry_ref_vol_rank") is None
                        else _ref_vol_rank(body["entry_ref_vol_rank"], where)
                    ),
                    entry_rel_lag=(
                        None
                        if body.get("entry_rel_lag") is None
                        else _rel_lag(body["entry_rel_lag"], where)
                    ),
                    entry_washed=(
                        None
                        if body.get("entry_washed") is None
                        else _washed(body["entry_washed"], where)
                    ),
                    entry_event_window=(
                        None
                        if body.get("entry_event_window") is None
                        else _event_window(body["entry_event_window"], where)
                    ),
                    entry_ranked_breadth=(
                        None
                        if body.get("entry_ranked_breadth") is None
                        else ranked_breadth(body["entry_ranked_breadth"], where)
                    ),
                    trail_after_r=(
                        None
                        if body.get("trail_after_r") is None
                        else _trail_after_r(body["trail_after_r"], where)
                    ),
                    entry_ref_regime_tilt=(
                        None
                        if body.get("entry_ref_regime_tilt") is None
                        else _ref_regime_tilt(body["entry_ref_regime_tilt"], where)
                    ),
                    early_entry=(
                        None
                        if body.get("early_entry") is None
                        else _early_entry(body["early_entry"], where)
                    ),
                    entry_vol_target=(
                        None
                        if body.get("entry_vol_target") is None
                        else _vol_target(body["entry_vol_target"], where)
                    ),
                    add_on=(
                        None
                        if body.get("add_on") is None
                        else _add_on(
                            body["add_on"],
                            where,
                            full_ride=full_ride,
                        )
                    ),
                    quiet_add=(
                        None
                        if body.get("quiet_add") is None
                        else quiet_add(
                            body["quiet_add"],
                            where,
                            full_ride=full_ride,
                        )
                    ),
                    open_bar_add=(
                        None
                        if body.get("open_bar_add") is None
                        else open_bar_add(
                            body["open_bar_add"],
                            where,
                            full_ride=full_ride,
                        )
                    ),
                    market_lock=(
                        None
                        if body.get("market_lock") is None
                        else market_lock(
                            body["market_lock"],
                            where,
                            full_ride=full_ride,
                        )
                    ),
                    coin_locks=(
                        ()
                        if body.get("coin_locks") is None
                        else coin_locks(
                            body["coin_locks"],
                            where,
                            full_ride=full_ride,
                        )
                    ),
                    new_high_tilt=(
                        None
                        if body.get("new_high_tilt") is None
                        else new_high_tilt(body["new_high_tilt"], where)
                    ),
                    depth_tilt=(
                        None
                        if body.get("depth_tilt") is None
                        else depth_tilt(body["depth_tilt"], where)
                    ),
                    sma_tilts=(
                        () if body.get("sma_tilts") is None else sma_tilts(body["sma_tilts"], where)
                    ),
                    bar_tilts=(
                        () if body.get("bar_tilts") is None else bar_tilts(body["bar_tilts"], where)
                    ),
                    room_tilt=(
                        None
                        if body.get("room_tilt") is None
                        else room_tilt(body["room_tilt"], where)
                    ),
                    same_bar_rank=(
                        None
                        if body.get("same_bar_rank") is None
                        else same_bar_rank(body["same_bar_rank"], where)
                    ),
                    size_windows=(
                        None
                        if body.get("size_windows") is None
                        else size_windows(body["size_windows"], where)
                    ),
                    fresh_close_hours=_positive_int(body, "fresh_close_hours", where),
                    fresh_close_minutes=_positive_int(body, "fresh_close_minutes", where),
                    fresh_close_off=_fresh_close_off(body, where),
                    entry_limit=(
                        None
                        if body.get("entry_limit") is None
                        else entry_limit(body["entry_limit"], where)
                    ),
                    entry_peer_open_max=(
                        None
                        if body.get("entry_peer_open_max") is None
                        else peer_open_cap(body["entry_peer_open_max"], where)
                    ),
                    entry_peer_open_boost=(
                        None
                        if body.get("entry_peer_open_boost") is None
                        else peer_open_boost(body["entry_peer_open_boost"], where)
                    ),
                    entry_risk_guard=(
                        None
                        if body.get("entry_risk_guard") is None
                        else entry_risk_guard(body["entry_risk_guard"], where)
                    ),
                    cluster_risk_cap=(
                        None
                        if body.get("cluster_risk_cap") is None
                        else cluster_risk_cap(body["cluster_risk_cap"], where)
                    ),
                    episode_cap=(
                        None
                        if body.get("episode_cap") is None
                        else episode_cap(body["episode_cap"], where)
                    ),
                    rest_after_peer_stops=(
                        None
                        if body.get("rest_after_peer_stops") is None
                        else rest_after_peer_stops(body["rest_after_peer_stops"], where)
                    ),
                    open_risk_cap=(
                        None
                        if body.get("open_risk_cap") is None
                        else open_risk_cap(body["open_risk_cap"], where)
                    ),
                    cluster_exit=(
                        None
                        if body.get("cluster_exit") is None
                        else cluster_exit(body["cluster_exit"], where)
                    ),
                    weak_bar_skip=(
                        None
                        if body.get("weak_bar_skip") is None
                        else weak_bar_skip(body["weak_bar_skip"], where)
                    ),
                    entry_exposure_cap=_entry_exposure_cap(body, where),
                    entry_fund_dd_max=_fund_dd_max(body, where),
                    max_hold_bars=_positive_int(body, "max_hold_bars", where),
                    size_mult_power=_size_mult_power(body, where),
                    entry_ref_ma_gate=(
                        None
                        if body.get("entry_ref_ma_gate") is None
                        else int(body["entry_ref_ma_gate"])
                    ),
                    bundle=tuple(str(x) for x in _items(body.get("bundle"), "bundle")),
                    split_legs=_split_legs(body, where),
                    share_same_side=_top_flag(body, "share_same_side", where, False),
                    yield_to=tuple(str(x) for x in _items(body.get("yield_to"), "yield_to")),
                    entry_announcement=(
                        None
                        if body.get("entry_announcement") is None
                        else announcement_entry(body["entry_announcement"], where)
                    ),
                    drawdown_isolated=_top_flag(body, "drawdown_isolated", where, False),
                    engine=None if body.get("engine") is None else str(body["engine"]),
                    engine_settings=_engine_settings(body, where),
                    legs_revision=_positive_int(body, "legs_revision", where),
                    universe=None if body.get("universe") is None else str(body["universe"]),
                    superseded_by=(
                        None if body.get("superseded_by") is None else str(body["superseded_by"])
                    ),
                    leg_exposure=_leg_exposure(body, where),
                    leg_slots=_positive_int(body, "leg_slots", where),
                    risk_pct=(
                        None if body.get("risk_pct") is None else Decimal(str(body["risk_pct"]))
                    ),
                    relever=_top_flag(body, "relever", where, False),
                    relever_band=Decimal(str(body.get("relever_band", "0.05"))),
                    relever_grow=_top_flag(body, "relever_grow", where, True),
                    maker_exit_bars=int(body.get("maker_exit_bars", 0)),
                    maker_exit_offset=Decimal(str(body.get("maker_exit_offset", "0"))),
                    funding_cap=(
                        None
                        if body.get("funding_cap") is None
                        else Decimal(str(body["funding_cap"]))
                    ),
                    short_size_mult=(
                        None
                        if body.get("short_size_mult") is None
                        else Decimal(str(body["short_size_mult"]))
                    ),
                    flip_on_turn=_top_flag(body, "flip_on_turn", where, False),
                    full_ride=full_ride,
                    hold_through_turn=_top_flag(body, "hold_through_turn", where, False),
                    flat_at_close=_top_flag(body, "flat_at_close", where, False),
                    stop_mode=_stop_mode(body.get("stop_mode", "close"), name),
                    long_gate=_short_gate(body.get("long_gate", "none"), name),
                    short_gate=_short_gate(body.get("short_gate", "none"), name),
                    listed=_top_flag(body, "listed", where, False),
                    recommended=_top_flag(body, "recommended", where, False),
                    leverage=(
                        None if body.get("leverage") is None else Decimal(str(body["leverage"]))
                    ),
                    consec_cut=_top_flag(body, "consec_cut", where, False),
                    slots=int(body.get("slots", 0) or 0),
                    notional_cap=(
                        None
                        if body.get("notional_cap") is None
                        else Decimal(str(body["notional_cap"]))
                    ),
                    halt_after_stops=int(body.get("halt_after_stops", 0) or 0),
                    notional_fit=_top_flag(body, "notional_fit", where, False),
                    drawdown_brake=(
                        None
                        if body.get("drawdown_brake") is None
                        else _brake(
                            body["drawdown_brake"],
                            where,
                            breadth_declared=body.get("breadth_cap") is not None,
                        )
                    ),
                    breadth_cap=(
                        None if body.get("breadth_cap") is None else _breadth(body, where)
                    ),
                    label=str(body.get("label", "") or ""),
                    short_label=str(body.get("short_label", "") or ""),
                    flip_on_opposite=_top_flag(body, "flip_on_opposite", where, False),
                    regime_source=_regime_source(body.get("regime_source", "trend"), name),
                )
            )
        except KeyError as exc:
            raise PlaybookConfigError(f"{name} 선언에 {exc} 가 없다") from exc
    return out


@dataclass(frozen=True, slots=True)
class StaleSignalGap:
    """신호 TF 보다 빨리 걷는 판에 실릴 수 있는데 신선도를 밝히지 않은 묶음 구성원 하나 (T1224).

    Attributes:
        bundle: 묶음 id.
        leg: 구성원 매매법 id.
        signal_frame: 그 다리의 신호 TF.
        fastest_axis: 그 다리가 실릴 수 있는 판 가운데 가장 빨리 걷는 축.
    """

    bundle: str
    leg: str
    signal_frame: Timeframe
    fastest_axis: Timeframe


def fresh_close_status(book: Playbook) -> str | None:
    """다리가 신선도를 어떻게 밝혔나 — `hours` · `minutes` · `off` · 안 밝힘(None) (T1224).

    Args:
        book: 매매법.

    Returns:
        밝힌 꼴. 셋 다 비었으면 None.
    """
    if book.fresh_close_minutes is not None:
        return "minutes"
    if book.fresh_close_hours is not None:
        return "hours"
    if book.fresh_close_off is not None:
        return "off"
    return None


def _proposes(book: Playbook) -> bool:
    """세션이 걸음마다 후보를 물을 다리인가 — 엔진 다리 · 셋업 없는 판은 후보를 안 낸다."""
    return book.engine is None and bool(book.setups)


def stale_signal_gaps(books: Sequence[Playbook]) -> tuple[StaleSignalGap, ...]:
    """묶음마다 **더 빨리 걷는 판에 실릴 수 있는데** 신선도를 안 밝힌 구성원 (T1224 · 순수).

    Args:
        books: 선언 전부(묶음과 그 구성원이 같이 들어 있어야 한다).

    Returns:
        빈 틈들(묶음 순서 · 구성원 순서). 없으면 빈 튜플.

    Note:
        🔴 왜: 판은 그 종목을 가진 **첫 구성원의 축**으로 걷는다(`walkforward.session.board_axis`).
        묶음에서 앞에 더 짧은 축 다리가 있으면 뒤 다리는 자기 신호 TF 보다 빨리 걷는 판에 실릴 수
        있고, 그 판은 걸음마다 **같은 닫힌 신호 봉**을 다시 판정한다 — 자리가 늦게 비면 늦은 값에
        들고, 손절 뒤 다음 걸음에 같은 신호로 다시 든다. 이 틈을 다리마다 사건이 난 뒤 한 줄씩
        막아 왔다(일봉 다리 · 4H 다리 둘). 그래서 선언을 읽을 때 **전부** 밝히게 한다 —
        `fresh_close_hours` · `fresh_close_minutes`(문 값) 또는 `fresh_close_off`(문 없음 + 까닭).

        가장 빠른 축 = 묶음에서 그 다리와 그 앞 구성원의 축 가운데 가장 짧은 것(종목 소속은 분기마다
        바뀌므로 겹칠 수 있다고 본다 · 보수적). 대체된 묶음(`superseded_by`)은 돌지 않아 안 본다.
        후보를 안 내는 다리(엔진 다리 · 셋업 없음)는 뺀다.
    """
    by_id = {book.playbook_id: book for book in books}
    out: list[StaleSignalGap] = []
    for wrap in books:
        if not wrap.bundle or wrap.superseded_by is not None:
            continue
        fastest: Timeframe | None = None
        for name in wrap.bundle:
            member = by_id.get(name)
            if member is None:
                continue  # 없는 구성원은 판을 띄울 때 따로 터진다(`start_books` 404)
            frame = member.timeframe
            if fastest is None or interval(frame) < interval(fastest):
                fastest = frame
            if (
                interval(frame) > interval(fastest)
                and _proposes(member)
                and fresh_close_status(member) is None
            ):
                out.append(StaleSignalGap(wrap.playbook_id, member.playbook_id, frame, fastest))
    return tuple(out)


def unguarded_stale_legs(books: Sequence[Playbook], axis: Timeframe) -> tuple[Playbook, ...]:
    """`axis` 로 걷는 판에서 신호 TF 가 더 길고 신선도를 안 밝힌 다리 (T1224 · 순수).

    Args:
        books: 그 판에 실은 매매법들.
        axis: 그 판이 걷는 축(`board_axis`).

    Returns:
        그런 다리들(받은 순서). 없으면 빈 튜플.

    Note:
        선언 로드 검사(`stale_signal_gaps`)는 묶음 순서로 본다. 실제 판은 펀드 저장본 순서 ·
        DB 에 저장한 선언 · 연구의 바꿔 끼운 선언으로도 뜨므로, 판을 띄우는 자리에서 이 함수로
        한 번 더 본다.
    """
    return tuple(
        book
        for book in books
        if interval(book.timeframe) > interval(axis)
        and _proposes(book)
        and fresh_close_status(book) is None
    )


def _require_fresh_status(books: Sequence[Playbook]) -> None:
    """선언 파일의 묶음 구성원이 신선도를 다 밝혔나 — 아니면 터뜨린다 (T1224 · 절대 규칙 #8).

    Raises:
        PlaybookConfigError: 밝히지 않은 구성원이 하나라도 있는 경우(전부 적는다).
    """
    gaps = stale_signal_gaps(books)
    if not gaps:
        return
    lines = " · ".join(
        f"{gap.bundle}/{gap.leg}(신호 {gap.signal_frame.value} · "
        f"판 축 {gap.fastest_axis.value} 까지)"
        for gap in gaps
    )
    raise PlaybookConfigError(
        "더 빨리 걷는 판에 실릴 수 있는 다리가 신선도를 밝히지 않았다 — "
        "fresh_close_hours · fresh_close_minutes 또는 fresh_close_off(까닭) 가운데 하나를 적는다: "
        + lines
    )


_FileSig = tuple[tuple[str, int, int], ...]
"""파일 묶음의 서명 — (경로, mtime_ns, size) 튜플들."""

_FILE_CACHE: dict[tuple[str, ...], tuple[_FileSig, tuple[Playbook, ...], dict[str, Path]]] = {}
"""파일 선언 캐시 — 열쇠는 파일 목록, 값은 (서명, 파싱 결과, id → 파일) (T759 ④').

🔴 2026-11-02 실계좌: 펀드 복원이 멤버 39 종마다 `start_books → _playbook → load_playbooks()` 를
불러 선언 YAML 전체를 **매번 다시 파싱**했고(로컬 75 ms/회 · 서버는 더), 그 동기 작업이 이벤트
루프를 43 ~ 50 초 막아 락 TTL 이 만료됐다. 파일이 바뀌지 않았으면(mtime · size 같음) 같은 튜플을
돌려준다 — **같은 입력 → 같은 출력**이라 선언 해석은 한 글자도 안 바뀐다. 바뀐 순간 다시 파싱한다.
"""


def _file_signature(files: Sequence[Path]) -> _FileSig:
    """파일들의 (경로 · mtime_ns · size).

    없는 파일은 (-1, -1) 로 적어 다음 호출이 다시 읽게 한다.
    """
    out: list[tuple[str, int, int]] = []
    for target in files:
        try:
            info = target.stat()
            out.append((str(target), info.st_mtime_ns, info.st_size))
        except OSError:
            out.append((str(target), -1, -1))
    return tuple(out)


def _load_files_cached(files: Sequence[Path]) -> tuple[list[Playbook], dict[str, Path]]:
    """파일 선언 전부 — 서명이 같으면 캐시, 다르면 다시 파싱한다.

    Args:
        files: 선언 파일들(접점 순서).

    Returns:
        (플레이북 목록 사본, id → 파일). 목록은 새 리스트라 부르는 쪽이 덧붙여도 캐시가 안 바뀐다.

    Raises:
        PlaybookConfigError: 파일이 없거나 값이 잘못되거나 같은 id 가 두 파일에 있거나 · 묶음
            구성원이 더 빨리 걷는 판에 실릴 수 있는데 신선도를 안 밝힌 경우(T1224) —
            실패는 캐시하지 않는다(다음 호출이 다시 읽는다 · 조용한 실패 금지).
    """
    key = tuple(str(target) for target in files)
    signature = _file_signature(files)
    hit = _FILE_CACHE.get(key)
    if hit is not None and hit[0] == signature:
        return list(hit[1]), dict(hit[2])
    out: list[Playbook] = []
    seen: dict[str, Path] = {}
    for target in files:
        for book in _load_file(target):
            if book.playbook_id in seen:
                raise PlaybookConfigError(
                    f"플레이북 id 가 겹친다: '{book.playbook_id}' "
                    f"({seen[book.playbook_id]} · {target})"
                )
            seen[book.playbook_id] = target
            out.append(book)
    # T1224 — 묶음 구성원의 신선도 선언 검사. 실패는 캐시하지 않는다(위 Raises).
    _require_fresh_status(out)
    _FILE_CACHE[key] = (signature, tuple(out), dict(seen))
    _logger.info(
        "playbook_files_parsed",
        payload={"files": list(key), "books": len(out), "note": "서명이 바뀌어 다시 읽었다"},
    )
    return out, seen


def forget_file_cache() -> None:
    """파일 선언 캐시를 비운다 — 시험과, 선언을 바꾼 것을 아는 사람이 쓴다."""
    _FILE_CACHE.clear()


def load_playbooks(path: Path | None = None) -> tuple[Playbook, ...]:
    """선언된 플레이북 전부 — 접점 순서로 파일들을 합친다 (T224).

    Args:
        path: 이 파일만 읽는다 (시험·도구용). None 이면 전략 패키지(entry point
            `updown.playbooks`) → 환경 변수 `UPDOWN_PLAYBOOK_FILES` → `config/playbooks.yml` 순.

    Returns:
        선언 순서를 지킨 전부. 파일이 여럿이면 접점 순서가 곧 파일 순서다.

    Raises:
        PlaybookConfigError: 파일이 하나도 없거나 · 같은 id 가 두 파일에 있거나 · 값이 잘못된 경우.

    Note:
        🔴 **선언 순서를 지킨다.** 정렬하면 파일을 읽는 사람이 보는 순서와 리포트에 찍히는
        순서가 갈라진다. `default_playbook` 이 첫 `recommended` 를 고르므로 **전략 패키지가
        앞**이다 — 공개 저장소의 예시 매매법은 전략 패키지가 없을 때만 기본이 된다.
    """
    files = plugins.playbook_files(path)
    if not files:
        raise PlaybookConfigError(
            "플레이북 선언이 없다 — config/playbooks.yml 도, 전략 패키지(entry point "
            "updown.playbooks)도 없다. 플레이북이 안 도는 측정은 옛 무플레이북 측정과 "
            "구분이 안 된다"
        )
    out, seen = _load_files_cached(files)
    # ⭐ T349 — DB 에 저장한 선언을 **뒤에** 붙인다. 파일이 SSoT: 같은 id 는 파일이 이기고
    #    DB 줄은 건너뛴다(조용히 덮어쓰면 리뷰 · 재현을 거친 선언이 API 한 번에 바뀐다).
    #    `path` 를 준 호출(시험 · 도구)은 파일만.
    if path is None:
        for row in db_source.rows():
            if row.playbook_id in seen:
                _logger.warning(
                    "playbook_db_shadowed_by_file",
                    payload={"playbook_id": row.playbook_id, "file": str(seen[row.playbook_id])},
                )
                continue
            # T1261 — 저장본은 새 검사(하위 칸 · 참 · 거짓)에 걸려도 멈추지 않는다(경고 사건).
            #   세션 · 펀드 · 화면이 다 이 함수를 부른다 — 옛 저장본 한 줄이 서버를 세우면 안 된다.
            out.append(parse_block(row.playbook_id, row.body, stored=True))
            seen[row.playbook_id] = Path("<db>")
    return tuple(out)


def default_playbook(path: Path | None = None) -> str:
    """화면·API 가 아무 지정 없이 쓸 기본 플레이북 id.

    `recommended: true` 인 첫 항목이 답이다 — 기본 선택의 SSoT 는 코드가 아니라
    playbooks.yml 이다 (T63 ②). 대청소 때 플레이북 이름 리터럴이 API·웹·스크립트
    세 군데에 박혀 있어 수동 교체했고, 한 곳(랜덤 백테스트)은 놓쳐서 아카이브된
    이름이 기본값으로 남아 있었다 — 그 사고의 재발 방지다.

    Args:
        path: 설정 파일. None 이면 기본 경로.

    Returns:
        플레이북 id.

    Raises:
        PlaybookConfigError: recommended 도 listed 도 없을 때. 조용한 폴백 리터럴은
            두지 않는다 — 낡은 문자열이 곧 사고다 (규칙 #8 정신).
    """
    books = load_playbooks(path)
    for item in books:
        if item.recommended:
            return item.playbook_id
    for item in books:
        if item.listed:
            return item.playbook_id
    raise PlaybookConfigError("playbooks.yml 에 recommended/listed 항목이 하나도 없다")


def active_playbooks(
    playbooks: Sequence[Playbook],
    *,
    market_group: MarketGroup,
    timeframe: Timeframe,
    trend: TrendDirection | None,
    has_box: bool,
) -> tuple[Playbook, ...]:
    """지금 이 자리에서 도는 플레이북들.

    Args:
        playbooks: 선언 전체.
        market_group: 종목의 운용 갈래.
        timeframe: 지금 시간축.
        trend: 상위 TF 주 추세. 판정 불가면 None.
        has_box: 유효한 박스가 있는가.

    Returns:
        도는 것들. 하나도 없으면 빈 튜플이다.

    Note:
        🔴 **빈 튜플이 정상적인 답이다.** "이 자리에서는 아는 매매법이 없다"는 사실이
        결과이고, 억지로 하나를 고르면 국면과 안 맞는 매매법이 돈다.

        ⚠️ 여러 개가 도는 것도 정상이다 — 상승장에서 눌림목과 돌파는 동시에 성립한다.
        하나만 돌려주면 **먼저 선언된 쪽이 조용히 이긴다.**
    """
    return tuple(
        playbook
        for playbook in playbooks
        if playbook.runs_in(
            market_group=market_group,
            timeframe=timeframe,
            trend=trend,
            has_box=has_box,
        )
    )
