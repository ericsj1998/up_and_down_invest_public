"""T1222 — 배포 뒤 점검 스크립트가 **걸려야 할 때 걸리는가** (플랫폼 장치).

실서버에 돌리면 평소에는 전부 통과다 — 통과만 본 점검은 실패 갈래가 도는지 모른다(빈 통과).
가짜 `docker`(답을 폴더의 파일에서 읽는다)를 PATH 앞에 두고 스크립트를 그대로 돌려, 항목마다
걸리는 꼴을 하나씩 넣어 본다. 사건 줄은 실서버 로그와 같은 칸 차례(모듈 · payload · 등급 · 시각 ·
추적 · 사건 이름)로 만든다. 갈래 이름 · 종목은 중립 값이다.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "ops" / "post_deploy_check.sh"

pytestmark = pytest.mark.skipif(
    os.name == "nt" or shutil.which("bash") is None or not SCRIPT.exists(),
    reason="bash 가 없거나(윈도) 스크립트가 없는 사본(공개본)",
)

FAKE_DOCKER = r"""#!/usr/bin/env bash
# 가짜 docker — FAKE_DIR 의 파일로 답한다(시험 전용).
case "$1" in
  ps) cat "$FAKE_DIR/ps" ;;
  logs) cat "$FAKE_DIR/log" ;;
  inspect)
    case "$3" in
      *Config.Image*) echo "registry.example/app:v$(cat "$FAKE_DIR/version")" ;;
      *StartedAt*) cat "$FAKE_DIR/started" ;;
      *RestartCount*) echo 0 ;;
      *OOMKilled*) echo false ;;
    esac ;;
  exec)
    shift
    if [ "$1" = "-i" ]; then cat > /dev/null; cat "$FAKE_DIR/gate"; exit 0; fi
    shift
    case "$1" in
      python) cat "$FAKE_DIR/leader" ;;
      redis-cli) cat "$FAKE_DIR/ttl" ;;
      psql)
        q="${*: -1}"
        case "$q" in
          *"from wf_runs where"*) echo 3 ;;
          *wf_trades*) echo "2|2" ;;
          *announcement_feeds*) cat "$FAKE_DIR/feeds" ;;
          *market_funding_settles*) cat "$FAKE_DIR/settles" ;;
          *market_breadth_days*) cat "$FAKE_DIR/breadth" ;;
        esac ;;
    esac ;;
esac
"""

BOOT = datetime.now(UTC).replace(microsecond=0) - timedelta(hours=2)
API = "updown_live-api_b-1"


def line(event: str, grade: str = "info", minutes: float = 1.0, /, **payload: Any) -> str:
    """실서버 로그와 같은 칸 차례의 한 줄 — 기동 뒤 `minutes` 분에 찍힌 것으로.

    Args:
        event: 사건 이름.
        grade: 줄의 등급(`info` · `warning` · `error`).
        minutes: 기동 뒤 몇 분에 찍혔나.
        **payload: payload 칸(실서버처럼 `level` 같은 칸도 들 수 있다 — 앞 셋은 자리 인자다).
    """
    ts = (BOOT + timedelta(minutes=minutes)).strftime("%Y-%m-%dT%H:%M:%S.000000Z")
    row = {
        "module": "test",
        "payload": payload,
        "level": grade,
        "ts": ts,
        "trace_id": None,
        "event_type": event,
    }
    return json.dumps(row, ensure_ascii=False)


HEALTHY_LOG = [
    line("api_started", "info", 0.1),
    line("trader_promoted", "info", 0.2),
    line("job_registered", "info", 0.3, job="funding_settles"),
    line("live_audit_found", "error", 1.5, code="awaiting_fund", level="warn", symbol="AAA_USDT"),
    line("live_audit_cleared", "info", 4, code="awaiting_fund"),
    line("fund_members_released", "info", 4, members=["AAA_USDT"]),
    line("live_rank_turn", "info", 60, key="k|close", symbol="AAA_USDT"),
    line("funding_settle_job_checked", "info", 61, action="computed", failed=0, via="bulk"),
    line("ranked_breadth_job_checked", "info", 61, action="exists", failed=0),
    line("breadth_job_checked", "info", 61, action="exists", failed=0),
    line("market_event_fired", "warning", 62, kind="kind_a", verdict="fire"),
    line("gate_ws_reconnect", "warning", 70, error="closed"),
    'INFO:     127.0.0.1:1 - "GET /health HTTP/1.0" 200 OK',
]


def run(tmp_path: Path, log: list[str] | None = None, **over: str) -> tuple[int, str]:
    """가짜 서버 한 벌을 차리고 스크립트를 돌린다 — `(종료 코드, 출력)`.

    Args:
        tmp_path: 시험 폴더.
        log: 기동 뒤 로그 줄들. None 이면 멀쩡한 로그.
        **over: 가짜 답 파일을 바꿔 쓴다(`version` · `gate` · `feeds` · `settles` · `breadth` ·
            `leader` · `ttl` · `want`).
    """
    fake = tmp_path / "fake"
    bins = tmp_path / "bin"
    fake.mkdir()
    bins.mkdir()
    docker = bins / "docker"
    docker.write_text(FAKE_DOCKER, encoding="utf-8")
    docker.chmod(0o755)
    yesterday = (datetime.now(UTC) - timedelta(days=1)).date().isoformat()
    files = {
        "ps": API,
        "version": "9.9.9",
        "started": BOOT.strftime("%Y-%m-%dT%H:%M:%S.000000000Z"),
        "leader": "True",
        "ttl": "25",
        "gate": "G SUM positions=2 stops=2 covered=2\nG NAKED -\nG THIN -\nG ORPHAN -",
        "feeds": "kind_a|30|ok|off|2026-01-01T00:00:00+00:00|0|\nkind_b|700|ok|||0|",
        "settles": "SRC:funding:8h|01-01 00:00|40|500|1000",
        "breadth": f"SRC|30|{yesterday}|t|5",
        "log": "\n".join(HEALTHY_LOG if log is None else log),
    }
    want = over.pop("want", "v9.9.9")
    files.update(over)
    for name, text in files.items():
        (fake / name).write_text(text + "\n", encoding="utf-8")
    env = dict(os.environ, FAKE_DIR=str(fake), PATH=f"{bins}{os.pathsep}{os.environ['PATH']}")
    args = ["bash", str(SCRIPT)] + ([want] if want else [])
    done = subprocess.run(args, env=env, capture_output=True, text=True, timeout=60, check=False)
    return done.returncode, done.stdout + done.stderr


def marks(out: str, mark: str) -> list[str]:
    return [row for row in out.splitlines() if row.startswith(mark)]


def test_a_healthy_server_passes_and_names_the_known_transient(tmp_path: Path) -> None:
    code, out = run(tmp_path)
    assert code == 0 and "=== 통과" in out, out
    assert marks(out, "⛔") == [] and marks(out, "⚠️") == []
    assert "서버 버전 9.9.9 = 기대 9.9.9" in out
    assert "포지션 2 · 손절이 덮은 포지션 2" in out
    assert "같은 봉 차례 줄 1 번 · 실패 0" in out
    assert "알려진 일시적인 것 따로 1 건" in out  # 기동 직후 awaiting_fund 는 오류로 안 센다
    assert "대기 발견 1 · 풀림 1" in out
    assert "갈래 kind_a" in out and "기동 뒤 발동 1 · 모름 0" in out
    assert "bash: " not in out and "awk: " not in out  # 스크립트 자체 오류가 섞이지 않는다


def test_a_wrong_version_fails(tmp_path: Path) -> None:
    code, out = run(tmp_path, version="9.9.8")
    assert code == 1 and "=== 실패" in out
    assert any("서버 버전 9.9.8 ≠ 기대 9.9.9" in row for row in marks(out, "⛔"))


def test_no_expected_version_is_a_warning_not_a_pass_line(tmp_path: Path) -> None:
    code, out = run(tmp_path, want="")
    assert code == 0 and any("기대 버전을 안 줬다" in row for row in marks(out, "⚠️"))


def test_no_leader_and_no_lock_fail(tmp_path: Path) -> None:
    code, out = run(tmp_path, leader="False", ttl="-2")
    assert code == 1
    assert any("리더 0 개" in row for row in marks(out, "⛔"))
    assert any("거래 리더 락 없음" in row for row in marks(out, "⛔"))


def test_a_position_without_a_stop_fails(tmp_path: Path) -> None:
    gate = "G SUM positions=2 stops=1 covered=1\nG NAKED BBB_USDT\nG THIN -\nG ORPHAN CCC_USDT"
    code, out = run(tmp_path, gate=gate)
    assert code == 1 and any("손절 없음: BBB_USDT" in row for row in marks(out, "⛔"))
    assert any("CCC_USDT" in row for row in marks(out, "⚠️"))


def test_an_unanswered_exchange_fails(tmp_path: Path) -> None:
    code, out = run(tmp_path, gate="")
    assert code == 1 and any("거래소를 못 물었다" in row for row in marks(out, "⛔"))


def test_a_refused_external_call_fails_and_is_listed_by_name(tmp_path: Path) -> None:
    log = [
        *HEALTHY_LOG,
        line("funding_settle_bulk_failed", "warning", 61, status=403, error="403 forbidden"),
        line("market_event_pick_unreadable", "warning", 62, kind="kind_a", error="GET /x → 403"),
        line("market_event_unknown", "error", 69, kind="kind_a", why="unknown:picks"),
    ]
    code, out = run(tmp_path, log=log)
    assert code == 1
    assert any("거절(403 · 418)" in row for row in marks(out, "⛔"))
    assert "상태 403 · funding_settle_bulk_failed x1" in out
    assert "상태 403 · market_event_pick_unreadable x1" in out  # 오류 글 속 상태도 센다
    assert any("입력을 못 받은 사건" in row for row in marks(out, "⛔"))
    assert any("갈래 kind_a" in row and "모름 1" in row for row in marks(out, "⛔"))
    assert any("오류 등급 사건이 있다" in row for row in marks(out, "⛔"))
    assert "market_event_unknown x1" in out


def test_a_rate_limit_on_a_harmless_path_is_only_a_warning(tmp_path: Path) -> None:
    log = [*HEALTHY_LOG, line("live_probe_failed", "warning", 30, error="GATE 429 too many")]
    code, out = run(tmp_path, log=log)
    assert code == 0 and any("429 · 5xx" in row for row in marks(out, "⚠️"))
    assert "상태 429 · live_probe_failed x1" in out


def test_numbers_that_only_look_like_a_status_are_not_counted(tmp_path: Path) -> None:
    log = [*HEALTHY_LOG, line("live_step_slow", "warning", 30, error="price 403.5 took 5031 ms")]
    code, out = run(tmp_path, log=log)
    assert code == 0 and "가 든 경고 · 오류 0" in out


def test_events_after_boot_fail(tmp_path: Path) -> None:
    log = [
        *HEALTHY_LOG,
        line("live_rank_turn_failed", "warning", 61, error="TimeoutError: x"),
        line("live_runner_panic_close", "error", 62, symbol="AAA_USDT"),
        line("reconcile_finding", "error", 63, code="reconcile_ghost_ledger", symbol="AAA_USDT"),
        line("live_audit_found", "error", 64, code="judgement_stalled", symbol="BBB_USDT"),
    ]
    code, out = run(tmp_path, log=log)
    bad = "\n".join(marks(out, "⛔"))
    assert code == 1
    assert "차례 줄 1 번 · 실패 1" in bad and "최후 청산 1 번" in bad
    assert "reconcile_ghost_ledger x1" in bad and "판정 멈춤 1 번: BBB_USDT" in bad


def test_a_blown_cover_closed_at_market_is_a_warning(tmp_path: Path) -> None:
    """T1225 — 지난 손절선이라 덮이지 않은 계약을 시장가로 다 닫았다: ⚠️ · 못 닫았을 때만 ⛔."""
    log = [*HEALTHY_LOG, line("live_uncovered_stop_blown", "warning", 30, symbol="AAA_USDT")]
    code, out = run(tmp_path, log=log)
    assert code == 0, out
    assert any("시장가로 닫음 1 번" in row for row in marks(out, "⚠️")), out
    assert marks(out, "⛔") == [], out


def test_an_in_flight_reconcile_finding_is_a_warning(tmp_path: Path) -> None:
    log = [*HEALTHY_LOG, line("reconcile_finding", "error", 63, code="reconcile_in_flight")]
    _code, out = run(tmp_path, log=log)
    assert any("반영 중(경고 코드)뿐" in row for row in marks(out, "⚠️"))


def test_a_late_unreleased_fund_wait_fails(tmp_path: Path) -> None:
    log = [*HEALTHY_LOG, line("live_audit_found", "error", 40, code="awaiting_fund", symbol="X")]
    code, out = run(tmp_path, log=log)
    bad = "\n".join(marks(out, "⛔"))
    assert code == 1 and "대기 발견 2 · 풀림 1" in bad
    assert "live_audit_found(awaiting_fund) x1" in out  # 기동 15 분 뒤 것은 오류로 센다


def test_stale_inputs_fail(tmp_path: Path) -> None:
    old = (datetime.now(UTC) - timedelta(days=3)).date().isoformat()
    code, out = run(
        tmp_path,
        feeds="kind_a|-|ERR||||never\nkind_b|4000|ok|||0|",
        settles="SRC:funding:8h|01-01 00:00|1500|500|1000",
        breadth=f"SRC|30|{old}|f|5",
    )
    bad = "\n".join(marks(out, "⛔"))
    assert code == 1
    assert "갈래 kind_a" in bad and "한 번도 성공한 적 없다" in bad
    assert "갈래 kind_b" in bad and "정산 펀딩 SRC:funding:8h" in bad and "시장 폭 SRC" in bad


def test_a_failed_job_check_is_a_warning(tmp_path: Path) -> None:
    log = [
        *HEALTHY_LOG,
        line("ranked_breadth_job_checked", "warning", 61, action="skipped", failed=1),
    ]
    code, out = run(tmp_path, log=log)
    assert code == 1  # 그 입력을 못 받은 사건(4)은 ⛔ · 줄이 있으면 5 는 ⚠️ 로 남긴다
    assert any("못 받아 건너뛴 점검" in row for row in marks(out, "⚠️"))
    assert "ranked_breadth_job_checked x1" in out


def test_an_unreadable_log_shape_fails(tmp_path: Path) -> None:
    code, out = run(tmp_path, log=["plain text line", "another one"])
    assert code == 1 and any("로그 꼴을 못 읽었다" in row for row in marks(out, "⛔"))
