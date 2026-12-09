"""룰 파일 `params:` 키 검사 (T1261 ①).

탐지기는 `p.as_int("키", 기본값)` 꼴로 읽어서, 룰 파일에 키를 잘못 적으면 오류 없이 코드 기본값으로
돈다. 탐지 모듈마다 읽는 키를 `PARAM_KEYS` 로 적고, 로더가 그 밖의 키를 멈춘다. 여기서는

1. 목록과 탐지기가 **실제로 읽는 키**가 같은가(정적 · AST),
2. 탐지기 밖에서 룰 값을 읽는 곳(세션 · 화면)도 목록 안의 키만 읽는가,
3. 지금 룰 파일이 전부 통과하고 · 오타는 로드 오류인가

를 본다. 매매법 이름을 적지 않는다 — 공개 견본 룰(`sample_ma_cross`)로만 오타를 만든다.
"""

from __future__ import annotations

import ast
import importlib
import importlib.util
from collections.abc import Mapping
from pathlib import Path
from typing import cast

import pytest
import yaml

from updown.analysis import plugins
from updown.analysis.detectors.base import DetectorFactory, RuleParams
from updown.analysis.detectors.rules import (
    PARAM_KEYS_ATTR,
    SESSION_PARAM_KEYS,
    RuleConfigError,
    declared_param_keys,
    load_rules,
    param_keys_by_rule,
    parse_rule,
)

SRC = Path("src/updown")
DETECTORS = SRC / "analysis" / "detectors"
SAMPLE = Path("config/rules/sample_ma_cross.yml")
_READERS = frozenset({"as_int", "as_decimal"})


def _text_key(node: ast.AST | None) -> str | None:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    return None


def _keys_read(tree: ast.AST, *, helpers: bool) -> set[str]:
    """룰 값을 글자 키로 읽는 자리의 키.

    `X.as_int("k")` · `X.as_decimal("k")` · `X.values.get("k")` · `X.values["k"]` ·
    `"k" in X.values` · `X.params.get("k")` · `X.params["k"]`. `helpers` 면 탐지 모듈 안의
    `f(params, "k", …)` 꼴(모듈 지역 읽기 함수)도 센다 — 탐지 모듈 밖(`helpers=False`)에서는
    `.values.get` 을 `params.values.get` 꼴로만 센다(다른 표의 `values` 와 섞이지 않게).
    """
    out: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            func = node.func
            first = node.args[0] if node.args else None
            if isinstance(func, ast.Attribute) and func.attr in _READERS:
                key = _text_key(first)
                if key is not None:
                    out.add(key)
            if (
                isinstance(func, ast.Attribute)
                and func.attr == "get"
                and isinstance(func.value, ast.Attribute)
                and (
                    func.value.attr == "params"
                    or (
                        func.value.attr == "values"
                        and (helpers or "params" in ast.unparse(func.value.value))
                    )
                )
            ):
                key = _text_key(first)
                if key is not None:
                    out.add(key)
            if helpers and len(node.args) >= 2 and isinstance(node.args[0], ast.Name):
                key = _text_key(node.args[1])
                if node.args[0].id in {"params", "p"} and key is not None:
                    out.add(key)
        if isinstance(node, ast.Subscript):
            value = node.value
            key = _text_key(node.slice)
            if isinstance(value, ast.Attribute) and value.attr in {"values", "params"} and key:
                out.add(key)
        if isinstance(node, ast.Compare):
            key = _text_key(node.left)
            for op, comp in zip(node.ops, node.comparators, strict=True):
                if (
                    key is not None
                    and isinstance(op, ast.In | ast.NotIn)
                    and isinstance(comp, ast.Attribute)
                    and comp.attr in {"values", "params"}
                ):
                    out.add(key)
    return out


def _module_file(module: str) -> Path:
    spec = importlib.util.find_spec(module)
    assert spec is not None and spec.origin is not None, module
    return Path(spec.origin)


def _factories_by_module() -> dict[str, list[tuple[str, DetectorFactory]]]:
    out: dict[str, list[tuple[str, DetectorFactory]]] = {}
    for rule_id, factory in plugins.discovered_detectors():
        out.setdefault(factory.__module__, []).append((rule_id, factory))
    return out


class TestDeclaredKeysAreTheKeysRead:
    """탐지 모듈의 `PARAM_KEYS` = 그 모듈이 읽는 키(정적)."""

    def test_every_detector_declares_its_keys(self) -> None:
        """설치된 탐지기 전부가 목록을 적었다 — 없으면 로드가 멈춘다."""
        for rule_id, factory in plugins.discovered_detectors():
            assert declared_param_keys(rule_id, factory), rule_id

    @pytest.mark.parametrize("module", sorted(_factories_by_module()))
    def test_declared_list_equals_the_keys_read(self, module: str) -> None:
        """목록에 빠진 키(읽는데 안 적음)도 · 남는 키(적었는데 안 읽음)도 없다."""
        declared: set[str] = set()
        for rule_id, factory in _factories_by_module()[module]:
            declared |= declared_param_keys(rule_id, factory)
        read = _keys_read(ast.parse(_module_file(module).read_text("utf-8")), helpers=True)
        assert read - declared == set(), f"{module}: 읽는데 PARAM_KEYS 에 없다"
        assert declared - read == set(), f"{module}: PARAM_KEYS 에 있는데 안 읽는다"

    def test_per_rule_lists_name_registered_rules_only(self) -> None:
        """룰 id 별 목록(`{id: 키}`)은 그 모듈이 등록한 id 만 적는다."""
        for module, pairs in _factories_by_module().items():
            declared: object = getattr(importlib.import_module(module), PARAM_KEYS_ATTR)
            if isinstance(declared, Mapping):
                names = set(cast("Mapping[str, object]", declared))
                assert names == {rule_id for rule_id, _ in pairs}, module

    def test_readers_outside_the_detectors_read_declared_keys(self) -> None:
        """세션 · 화면 · 점검이 룰 값에서 읽는 키도 목록(+ 세션 집행 칸) 안에 있다."""
        if set(param_keys_by_rule()) <= {"sample_ma_cross"}:
            pytest.skip("공개본 — 견본 탐지기뿐이라 바깥 읽기 키를 맞댈 목록이 없다")
        allowed = set(SESSION_PARAM_KEYS)
        for keys in param_keys_by_rule().values():
            allowed |= keys
        stray: dict[str, set[str]] = {}
        for path in SRC.rglob("*.py"):
            if path.parent == DETECTORS:
                continue
            read = _keys_read(ast.parse(path.read_text("utf-8")), helpers=False)
            if read - allowed:
                stray[str(path)] = read - allowed
        assert stray == {}, "룰 값을 읽는데 어느 탐지기 목록에도 없는 키"

    def test_session_keys_are_read_by_the_session(self) -> None:
        """세션 집행 칸은 탐지기 밖 어딘가가 실제로 읽는다(안 읽는 이름을 허용하지 않는다)."""
        read: set[str] = set()
        for path in SRC.rglob("*.py"):
            if path.parent != DETECTORS:
                read |= _keys_read(ast.parse(path.read_text("utf-8")), helpers=False)
        assert read >= SESSION_PARAM_KEYS


class TestRuleFilesAreChecked:
    """로드할 때 `params:` 키를 맞댄다."""

    def test_current_rule_files_pass(self) -> None:
        """지금 룰 파일 전부가 새 검사를 지난다 — 키가 다 목록 안이다."""
        known = param_keys_by_rule()
        catalog = load_rules()
        assert catalog
        for rule_id, config in catalog.items():
            assert set(config.params) <= known[rule_id], rule_id

    def _write(self, tmp_path: Path, params: dict[str, object]) -> None:
        raw = yaml.safe_load(SAMPLE.read_text("utf-8"))
        raw["params"] = params
        (tmp_path / SAMPLE.name).write_text(yaml.safe_dump(raw, allow_unicode=True), "utf-8")

    def test_typo_is_a_load_error(self, tmp_path: Path) -> None:
        """`fast` 를 `fsat` 로 적으면 기본값으로 돌지 않고 로드가 멈춘다."""
        params = dict(yaml.safe_load(SAMPLE.read_text("utf-8"))["params"])
        params["fsat"] = params.pop("fast")
        self._write(tmp_path, params)
        with pytest.raises(RuleConfigError, match="fsat"):
            load_rules(tmp_path)

    def test_known_keys_load(self, tmp_path: Path) -> None:
        """같은 파일에 바른 이름 · 세션 집행 칸은 받는다."""
        params = dict(yaml.safe_load(SAMPLE.read_text("utf-8"))["params"])
        self._write(tmp_path, {**params, "limit_entry": True})
        assert load_rules(tmp_path)["sample_ma_cross"].params["limit_entry"] is True

    def test_unregistered_rule_is_left_to_the_registry(self) -> None:
        """등록 안 된 id 는 키를 안 맞댄다(레지스트리가 '코드 없는 설정' 으로 따로 막는다)."""
        raw: dict[str, object] = {
            "rule_id": "r",
            "version": "1",
            "buckets": [],
            "params": {"anything": 1},
        }
        assert parse_rule(raw, "r").params == {"anything": 1}

    def test_explicit_list_rejects(self) -> None:
        """목록을 주면 밖의 키는 오류다."""
        raw: dict[str, object] = {
            "rule_id": "r",
            "version": "1",
            "buckets": [],
            "params": {"a": 1, "b": 2},
        }
        with pytest.raises(RuleConfigError, match="'b'"):
            parse_rule(raw, "r", frozenset({"a"}))


def _undeclared_factory(params: RuleParams) -> object:  # 이 시험 모듈엔 PARAM_KEYS 가 없다
    return params


class TestUndeclaredDetector:
    """목록을 안 적은 탐지기는 '아무 키나 받음' 이 아니라 오류다."""

    def test_missing_list_is_an_error(self) -> None:
        with pytest.raises(RuleConfigError, match="PARAM_KEYS"):
            declared_param_keys("x", _undeclared_factory)  # type: ignore[arg-type]
