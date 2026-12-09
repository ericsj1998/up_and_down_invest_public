"""설정 키 검사 빈틈 셋 (T1261 ② ③ ④).

② 선언 파서의 하위 칸 — 선택 칸을 오타로 적으면 말없이 기본값이던 곳에 모르는 칸 거절.
③ `config/risk.yml` 맨 위 — 모르는 키 거절(주석 둘이 "거부한다" 고 적은 것과 코드를 맞춤).
④ 선언 맨 위 참 · 거짓 칸 — `bool("false")` 가 참이던 것을 진짜 불만 받게.

🔴 DB 에 **이미 저장된** 선언은 ② ④ 에 걸려도 멈추지 않는다(경고 사건 + 옛 해석) — `load_playbooks`
가 파일과 DB 줄을 한 번에 돌려주므로 옛 저장본 한 줄이 배포 직후 서버 전체를 세우면 안 된다.
매매법 이름을 적지 않는다 — 합성 선언만 쓴다.
"""

from __future__ import annotations

import ast
import copy
from datetime import date
from pathlib import Path
from typing import Any, cast

import pytest

from updown.analysis.playbook import db_source, select
from updown.analysis.playbook.select import PlaybookConfigError, load_playbooks, parse_block
from updown.analysis.playbook.types import REF_REGIME_MULT_NAMES
from updown.decision.risk import policy
from updown.decision.risk.policy import RiskConfigError, load_settings, parse_settings

BASE: dict[str, Any] = {
    "version": "0.1.0",
    "market_groups": ["코인"],
    "timeframe": "4h",
    "regimes": ["RANGE"],
    "primary_family": "TREND",
    "setups": [],
}

# 하위 칸마다 (선언 키, 바른 값, 맨 위에 같이 있어야 하는 키). 값은 보기일 뿐이다.
SUBFIELDS: list[tuple[str, Any, dict[str, Any]]] = [
    ("entry_limit", {"count": 1, "hours": 24}, {}),
    ("entry_peer_open_max", {"leg": "x", "count": 4}, {}),
    ("entry_peer_open_boost", {"legs": ["x"], "min": 1, "mult": "1.5"}, {}),
    ("entry_ref_return_band", {"bars": 360, "low": "-0.15", "high": "0.15"}, {}),
    ("entry_ref_surge_cap", {"days": 7, "high": "0.08"}, {}),
    ("entry_ref_sma_down", {"bars": 50, "lag": 5}, {}),
    ("entry_ref_regime_tilt", {"state": "s4", "mults": {"hold_dn": "0.5"}}, {}),
    ("entry_ref_dist_tilt", {"days": 200, "bands": [{"high": "4.8", "mult": "0.5"}]}, {}),
    ("entry_ref_vol_off", {"days": 20, "min_pct": "3.5"}, {}),
    ("entry_ref_vol_rank", {"days": 30, "window": 365, "min_rank": "67"}, {}),
    ("entry_rel_lag", {"days": 20, "max_gap": "-0.02"}, {}),
    (
        "entry_washed",
        {
            "ref_days": 7,
            "breadth_ma": 20,
            "breadth_below": "0.4",
            "lag_days": 3,
            "lag_rank_days": 30,
            "need": 2,
        },
        {},
    ),
    ("entry_event_window", {"hours": 8, "kinds": ["cpi"]}, {}),
    ("trail_after_r", {"r": "1.0", "bars": 5}, {}),
    ("early_entry", {"minute": 30}, {}),
    ("entry_ref_vol_pct", {"bars": 120, "rank": 500, "low": "0.8"}, {}),
    ("add_on", {"confirm_pct": "0.1", "frac": "0.5"}, {"full_ride": True}),
    ("quiet_add", {"vol_ratio": "0.8", "frac": "0.5"}, {"full_ride": True}),
    ("depth_tilt", {"low": "0.5", "high": "1.5", "down": "0.5", "up": "1.5"}, {}),
    (
        "sma_tilts",
        [{"timeframe": "1d", "period": 20, "low": "3.9", "high": "9.2", "mult": "0.75"}],
        {},
    ),
    (
        "bar_tilts",
        [{"timeframe": "4h", "feature": "atr_pct", "period": 14, "high": "3.1", "mult": "0"}],
        {},
    ),
    (
        "size_windows",
        {
            "mult": "0.5",
            "evaluated_through": date(2026, 9, 30),
            "windows": [[date(2026, 4, 1), date(2026, 4, 28)]],
        },
        {},
    ),
    ("new_high_tilt", {"days": 120, "on": "1.8", "off": "0.9"}, {}),
    ("entry_vol_target", {"scale": "0.4", "days": 30, "low": "0.5", "high": "1.5"}, {}),
    ("trail_exit_atr_long", {"timeframe": "4h", "period": 14, "mult": "3"}, {}),
    ("conflicts", [{"family": "TREND", "at_or_below": -1}], {}),
    ("breadth_cap", {"min": 4, "cap": "3", "bars": 3}, {"notional_cap": "2", "slots": 3}),
]

TOP_FLAGS = [
    "guard_holdings",
    "trail_stops",
    "hold_while_trend",
    "needs_delta",
    "hold_level",
    "ratchet_boxes",
    "entry_off",
    "share_same_side",
    "drawdown_isolated",
    "relever",
    "relever_grow",
    "flip_on_turn",
    "full_ride",
    "hold_through_turn",
    "flat_at_close",
    "listed",
    "recommended",
    "consec_cut",
    "notional_fit",
    "flip_on_opposite",
    "macd_exit_below_long",
    "macd_exit_above_short",
]


def _with_typo(value: object) -> object:
    """값 안의 첫 매핑에 모르는 칸 하나를 더한 사본."""
    out = copy.deepcopy(value)
    first: object = out
    if isinstance(first, list):
        first = cast("list[object]", first)[0]
    cast("dict[str, object]", first)["typo_x"] = 1
    return out


def _block(key: str, value: Any, extra: dict[str, Any]) -> dict[str, Any]:
    return {**BASE, **extra, key: value}


@pytest.fixture
def warnings(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    """저장본 경고 사건을 모은다(한 번만 남기는 장부도 비운다)."""
    seen: list[dict[str, Any]] = []

    class _Logger:
        def warning(self, event: str, **kw: Any) -> None:
            seen.append({"event": event, **kw})

        def info(self, *_a: Any, **_kw: Any) -> None:
            return None

    monkeypatch.setattr(select, "_logger", _Logger())
    monkeypatch.setattr(select, "_STORED_WARNED", set[tuple[str, str]]())
    return seen


class TestSubfields:
    """② 하위 칸 — 모르는 칸은 오류 · 바른 꼴은 그대로."""

    @pytest.mark.parametrize(("key", "value", "extra"), SUBFIELDS, ids=[s[0] for s in SUBFIELDS])
    def test_clean_value_parses(self, key: str, value: Any, extra: dict[str, Any]) -> None:
        parse_block("t", _block(key, value, extra))

    @pytest.mark.parametrize(("key", "value", "extra"), SUBFIELDS, ids=[s[0] for s in SUBFIELDS])
    def test_typo_is_an_error(self, key: str, value: Any, extra: dict[str, Any]) -> None:
        with pytest.raises(PlaybookConfigError, match="typo_x"):
            parse_block("t", _block(key, _with_typo(value), extra))

    def test_dist_band_item_typo_is_an_error(self) -> None:
        """띠 하나 안의 `low` 오타(반쪽 띠)도 막는다."""
        bands = [{"hgih": "4.8", "mult": "0.5"}]
        with pytest.raises(PlaybookConfigError, match="hgih"):
            parse_block("t", _block("entry_ref_dist_tilt", {"days": 200, "bands": bands}, {}))

    def test_sma_tilt_back_typo_is_an_error(self) -> None:
        """`back` 을 잘못 적으면 기울기 띠가 거리 띠로 바뀌던 자리."""
        item = {"timeframe": "1d", "period": 50, "bakc": 5, "low": "0", "mult": "0"}
        with pytest.raises(PlaybookConfigError, match="bakc"):
            parse_block("t", _block("sma_tilts", [item], {}))

    @pytest.mark.parametrize("state", sorted(REF_REGIME_MULT_NAMES))
    def test_regime_names_outside_the_state_are_an_error(self, state: str) -> None:
        """국면 이름 오타는 늘 1 배가 되던 자리 — 그 상태의 이름만 받는다."""
        good = sorted(REF_REGIME_MULT_NAMES[state])[0]
        parse_block("t", _block("entry_ref_regime_tilt", {"state": state, "mults": {good: 1}}, {}))
        with pytest.raises(PlaybookConfigError, match="hold_dnn"):
            parse_block(
                "t", _block("entry_ref_regime_tilt", {"state": state, "mults": {"hold_dnn": 1}}, {})
            )

    def test_regime_names_match_the_runner(self) -> None:
        """이름 표는 러너가 주입하는 값(`pivot_states`)과 같은 글자다."""
        source = Path("src/updown/analysis/indicators/reference.py").read_text("utf-8")
        for names in REF_REGIME_MULT_NAMES.values():
            for name in names:
                assert f'"{name}"' in source, name

    def test_only_checked_readers_take_submappings(self) -> None:
        """하위 칸을 `_mapping` 만으로 읽는 새 자리가 생기면 잡는다(모르는 칸 검사를 거친다)."""
        tree = ast.parse(Path("src/updown/analysis/playbook/select.py").read_text("utf-8"))
        allowed = {
            "_known_fields",  # 검사 자체
            "_declared_body",  # 검사 자체(T1004)
            "_brake",  # 칸을 따로 막는다
            "_load_file",  # 파일 맨 위
            "_parse_declared",  # 선언 맨 위(`_KNOWN_KEYS` 로 막는다)
            "_ref_regime_tilt",  # 국면 이름 표 — 이름은 따로 맞댄다
            "coin_locks",  # 꼴(kind)만 먼저 보고 `_declared_body` 로 다시 읽는다
        }
        users: set[str] = set()
        for fn in ast.walk(tree):
            if not isinstance(fn, ast.FunctionDef):
                continue
            for node in ast.walk(fn):
                if (
                    isinstance(node, ast.Call)
                    and isinstance(node.func, ast.Name)
                    and node.func.id == "_mapping"
                ):
                    users.add(fn.name)
        assert users <= allowed, sorted(users - allowed)


class TestTopFlags:
    """④ 맨 위 참 · 거짓 — 진짜 불만."""

    @pytest.mark.parametrize("key", TOP_FLAGS)
    def test_quoted_false_is_an_error(self, key: str) -> None:
        with pytest.raises(PlaybookConfigError, match=key):
            parse_block("t", {**BASE, key: "false"})

    @pytest.mark.parametrize("key", TOP_FLAGS)
    def test_real_bools_parse(self, key: str) -> None:
        assert getattr(parse_block("t", {**BASE, key: False}), key) is False

    @pytest.mark.parametrize("bad", ["true", 1, 0, None])
    def test_other_non_bools_are_errors(self, bad: object) -> None:
        with pytest.raises(PlaybookConfigError, match="drawdown_isolated"):
            parse_block("t", {**BASE, "drawdown_isolated": bad})

    def test_defaults_are_unchanged(self) -> None:
        """칸이 없으면 지금까지의 기본값 그대로(거짓 · `relever_grow` 만 참 · 청산 칸은 None)."""
        book = parse_block("t", dict(BASE))
        for key in TOP_FLAGS:
            want = {"relever_grow": True}.get(key, False)
            if key.startswith("macd_exit_"):
                want = None
            assert getattr(book, key) is want, key

    def test_conflict_direction_flag_is_checked(self) -> None:
        rule = {"family": "TREND", "at_or_below": -1, "by_direction": "false"}
        with pytest.raises(PlaybookConfigError, match="by_direction"):
            parse_block("t", {**BASE, "conflicts": [rule]})

    def test_no_bool_cast_of_declared_values_left(self) -> None:
        """선언 값을 `bool(...)` 로 읽는 자리가 남지 않았다(정적)."""
        tree = ast.parse(Path("src/updown/analysis/playbook/select.py").read_text("utf-8"))
        casts = [
            node.lineno
            for node in ast.walk(tree)
            if isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id == "bool"
            and node.args
            and "body" in ast.unparse(node.args[0])
        ]
        assert casts == []


class TestStoredDeclarations:
    """DB 저장본은 새 검사에 걸려도 멈추지 않는다 — 경고 사건 한 번 + 옛 해석."""

    def test_stored_typo_warns_and_reads_the_old_way(self, warnings: list[dict[str, Any]]) -> None:
        body = _block("entry_limit", {"count": 1, "hours": 24, "typo_x": 1}, {})
        book = parse_block("db_x", body, stored=True)
        assert book.entry_limit is not None and book.entry_limit.count == 1
        assert [w["event"] for w in warnings] == ["playbook_stored_legacy_field"]
        assert warnings[0]["payload"]["playbook_id"] == "db_x"

    def test_stored_quoted_flag_keeps_the_old_meaning(self, warnings: list[dict[str, Any]]) -> None:
        """옛 해석 그대로(`bool("false")` = 참) — 배포 전과 판정이 같다. 경고로 드러낸다."""
        book = parse_block("db_x", {**BASE, "notional_fit": "false"}, stored=True)
        assert book.notional_fit is True
        assert len(warnings) == 1

    def test_warns_once_per_declaration(self, warnings: list[dict[str, Any]]) -> None:
        for _ in range(3):
            parse_block("db_x", {**BASE, "notional_fit": "false"}, stored=True)
        assert len(warnings) == 1

    def test_older_checks_still_stop_stored_declarations(self) -> None:
        """T1261 전부터 있던 검사(맨 위 모르는 키 등)는 저장본도 그대로 멈춘다(안 느슨해짐)."""
        with pytest.raises(PlaybookConfigError, match="모르는 키"):
            parse_block("db_x", {**BASE, "notinal_fit": True}, stored=True)

    @pytest.mark.usefixtures("warnings")
    def test_fresh_declarations_stay_strict_after_a_stored_one(self) -> None:
        parse_block("db_x", {**BASE, "notional_fit": "false"}, stored=True)
        with pytest.raises(PlaybookConfigError):
            parse_block("api_x", {**BASE, "notional_fit": "false"})

    def test_loader_reads_db_rows_as_stored(
        self, monkeypatch: pytest.MonkeyPatch, warnings: list[dict[str, Any]]
    ) -> None:
        """`load_playbooks` 의 DB 줄은 저장본 길로 읽힌다 — 옛 줄 하나가 전체 로드를 안 세운다."""
        row = db_source.DeclRow("db_legacy_t1261", {**BASE, "notional_fit": "false"})
        monkeypatch.setattr(db_source, "rows", lambda: (row,))
        books = {book.playbook_id: book for book in load_playbooks()}
        assert books["db_legacy_t1261"].notional_fit is True
        assert warnings and warnings[0]["payload"]["playbook_id"] == "db_legacy_t1261"


class TestRiskTopKeys:
    """③ `config/risk.yml` 맨 위 키."""

    def test_current_file_loads(self) -> None:
        load_settings()

    def test_typo_is_an_error(self) -> None:
        raw: dict[str, object] = {"anchors": {}, "stop_min_pcct": 0.005}
        with pytest.raises(RiskConfigError, match="stop_min_pcct"):
            parse_settings(raw)

    def test_top_keys_are_the_keys_read(self) -> None:
        """허용 목록 = `parse_settings` 가 `raw` 에서 읽는 키(정적)."""
        source = Path(policy.__file__).read_text("utf-8")
        fn = next(
            node
            for node in ast.walk(ast.parse(source))
            if isinstance(node, ast.FunctionDef) and node.name == "parse_settings"
        )
        read: set[str] = set()
        for node in ast.walk(fn):
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and node.func.attr == "get"
                and isinstance(node.func.value, ast.Name)
                and node.func.value.id == "raw"
                and isinstance(node.args[0], ast.Constant)
            ):
                read.add(str(node.args[0].value))
            if (
                isinstance(node, ast.Subscript)
                and isinstance(node.value, ast.Name)
                and node.value.id == "raw"
                and isinstance(node.slice, ast.Constant)
            ):
                read.add(str(node.slice.value))
        assert read == set(policy._TOP_KEYS)  # pyright: ignore[reportPrivateUsage]
