"""그림자 판(T1180) ↔ 실계좌(옛 판) 맞대기 보고 — `logs_shadow/runs/<시각>/report.md`.

사용(워크트리 루트 · 그림자를 끈 뒤 또는 도는 중):
    (주 워크트리에서) make live-check      # 그림자 창을 덮는 실계좌 스냅샷을 새로 받는다
    python scripts/ops/shadow_report.py [--run DIR] [--live DIR] [--intended FILE]

맞대는 것 — 판정 키 = (종목 · 판정 봉 · 다리):
1. 막힌 후보의 까닭 코드(그림자 DB `event_logs` ↔ 실계좌 `blocked.tsv`)
2. 진입(그림자 `shadow_paper_entry` ↔ 실계좌 `trades.tsv` 의 진입 시각)
3. 청산(그림자 `shadow_paper_exit` ↔ 실계좌 `trades.tsv` 의 닫힌 시각 · 결과 — 심은 열린 매매가
   실계좌와 같은 봉에서 닫히는가)
4. 차례 줄 순서(`live_rank_turn`) · 엔진 작업 결과(정산 펀딩 · 순위 폭 · 교체 · 시장 사건)
5. 오류 · 경고 종류별 수

불변식(양쪽이 같아도 어기면 실패 — 옛 판에도 있던 결함을 잡는 칸):
  ① 차례 줄은 점수 순 ② 새 입력이 첫 바퀴 뒤에 "모름" 이 아님 ③ 종목 교체가 새 멤버를
  못 띄운 일 없음(`shadow_seed.py --shake 0.05` 로 심으면 총액 5% 낮춰 본다) ④ 재기동 뒤
  펀드 대기가 다음 판정 전에 풀림 ⑤ 판정 멈춤 · 자가 점검 이상 없음 ⑥ 새 오류 종류 없음 —
  그리고 안전 줄: 그림자가 거래소에 쓰려 한 일(`shadow_write_refused`) 0.

🔴 "어긴 것이 없다" 는 통과가 아니다 — 불변식마다 **본 증거 수**를 같이 센다. 증거가 0 이면
(사건이 안 찍혔거나 · 이름이 바뀌었거나 · 그 판정 주기를 못 지났거나) ✅ 가 아니라 ⚠️ 못 봄이다.
끝 한 줄 = `✅ 통과` · `⛔ 실패` · `⚠️ 못 본 불변식 n`(종료 코드 0 · 1 · 3 · 창이 안 맞으면 2).
이 보고가 기대는 사건 이름은 `SOURCE_EVENTS` 에 모아 두고 시험이 소스에 있는지 본다.

의도한 변경은 `--intended` 파일(한 줄에 `leg:<다리>` · `code:<까닭>` · `event:<사건>`)로
걸러 따로 싣는다.
"""

import argparse
import itertools
import json
import lzma
import re
import sys
from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "scripts" / "ops"))

from shadow_guard import read_env_file  # noqa: E402

FIRST_CYCLE = timedelta(minutes=65)
"""기동 뒤 첫 정시 판정 + 여유 — 그 전의 "모름" 은 첫 판정 전이라 불변식 ②에서 뺀다."""
UNKNOWN_MARKS = ("unknown", "missing", "unreadable")
STALL_CODES = {
    "judgement_stalled",
    "steps_stall",
    "task_dead",
    "no_runner",
    "frame_frozen",
    "frame_empty",
    "price_frame_behind",
    "born_dead",
}
"""판정이 멈췄다는 자가 점검 · 판 감시 코드. 🔴 v1 은 소스에 없는 이름 셋(`candles_stale` ·
`bars_stale` · `stream_stale`)을 봤고 `steps_stall` 은 다른 사건(`run_watch_alarm`)으로 찍혀
못 봤다(12-07 합침 때 찾음) — 이름은 시험이 소스와 맞댄다."""
STALL_EVENTS = ("live_audit_found", "run_watch_alarm")
"""멈춤 코드가 실리는 사건 — 러너 자가 점검 · API 의 판 감시."""
JOB_RESULT_SUFFIX = "_job_checked"
"""엔진 작업 결과 사건의 꼬리(`funding_settle_job_checked` 등)."""
STEP_MARKS = ("live_early_step", "live_rank_turn", "live_step_", "session_")
"""판이 걸음 · 판정을 돌았다는 사건 머리 — 불변식 ⑤ 의 증거."""
FIRST_MINUTES = 5
"""외부 호출을 "기동 첫 몇 분" 과 "그 뒤" 로 가르는 경계(되살리기 · 봉 채우기가 앞에 몰린다)."""
SOURCE_EVENTS = (
    "live_rank_turn",
    "fund_rotation_step",
    "fund_rotation_member_failed",
    "fund_rotation_member_stuck",
    "live_awaiting_fund",
    "fund_members_released",
    "live_audit_found",
    "run_watch_alarm",
    "live_early_step",
    "session_candidate_blocked",
    "shadow_write_refused",
    "shadow_paper_entry",
    "shadow_paper_exit",
    "shadow_trace_skipped",
    "notify_shadow_muted",
    "ratelimit_paths",
    "api_memory_beat",
    "job_finished",
    "funding_settle_job_checked",
    "ranked_breadth_job_checked",
)
"""이 보고가 글자로 기대는 사건 이름 — 소스에서 이름이 바뀌면 시험(`tests/test_shadow_mode.py`)이
깨진다. 조용히 "증거 0" 으로 넘어가지 않게."""
SHADOW_ONLY = {
    "notify_shadow_muted",
    "shadow_paper_entry",
    "shadow_paper_exit",
    "shadow_trace_skipped",
}
"""그림자에만 있는 것이 정상인 사건(새 종류로 안 센다)."""
EXIT_SLACK = timedelta(minutes=15)
"""같은 매매의 청산 시각 차이를 "같다" 로 보는 폭 — 그림자 종이 청산은 판정 봉(5 분 봉 시작)에
적히고 실계좌는 거래소 체결 시각이라 마감 청산도 몇 분 갈린다(근거: 12-07 00:00 마감 청산 ·
실계좌 00:00:2x · 그림자 23:55). 이보다 크면(예: 거래소 손절 대 봉 확인 손절) 차이로 센다."""
OBSERVE_TRACES = {
    "live_reconcile_no_fill",
    "reconcile_ghost_ledger",
    "ledger_mismatch",
    "live_false_close_cancelled",
    "share_mismatch",
    "share_size_mismatch",
}
"""관찰 전용 판이 냈을 진입을 원장에 적어 생기는 대조 사건(사건 이름 또는 `code`)."""
BLOCKED_CELLS = 2
"""`blocked.tsv` 한 줄의 열 수(시각 · payload)."""
TRADE_CELLS = 10
"""`trades.tsv` 에서 읽는 최소 열 수(`live_review_dump.sh` 2))."""


def parse_ts(value: str) -> datetime:
    """ISO 시각(Z · +00:00) → UTC."""
    return datetime.fromisoformat(value.replace("Z", "+00:00")).astimezone(UTC)


def read_lines(path: Path) -> list[str]:
    """사건 파일의 줄들 — 끝난 실행은 `shadow_down.sh` 가 xz 로 눌러 둔다(`<이름>.xz`)."""
    if path.is_file():
        return path.read_text(encoding="utf-8", errors="replace").splitlines()
    packed = path.with_name(path.name + ".xz")
    if packed.is_file():
        with lzma.open(packed, "rt", encoding="utf-8", errors="replace") as handle:
            return handle.read().splitlines()
    return []


def events(path: Path, start: datetime, end: datetime) -> list[dict[str, Any]]:
    """사건 줄(JSON) 가운데 창 안의 것."""
    found: list[dict[str, Any]] = []
    for line in read_lines(path):
        if not line.startswith("{") or '"event_type"' not in line:
            continue
        try:
            item = json.loads(line)
            at = parse_ts(str(item.get("ts", "")))
        except (ValueError, TypeError):
            continue
        if start <= at <= end:
            item["_at"] = at
            found.append(item)
    return found


def payload(item: dict[str, Any]) -> dict[str, Any]:
    """사건의 payload(없으면 빈 것)."""
    found = item.get("payload")
    return found if isinstance(found, dict) else {}


def leg_of(value: str) -> str:
    """다리 이름에서 버전을 뗀다(`a@0.2.0` → `a`)."""
    return value.split("@", 1)[0]


def blocked_live(
    path: Path, start: datetime, end: datetime, symbols: set[str]
) -> dict[tuple[str, str, str], str]:
    """실계좌 막힌 후보 — (종목 · 판정 봉 · 다리) → 까닭 코드."""
    out: dict[tuple[str, str, str], str] = {}
    if not path.is_file():
        return out
    for line in path.read_text(encoding="utf-8").splitlines():
        cells = line.split("\t", 1)
        if len(cells) != BLOCKED_CELLS:
            continue
        try:
            at = parse_ts(cells[0])
            body = json.loads(cells[1])
        except (ValueError, TypeError):
            continue
        if not (start <= at <= end) or body.get("symbol") not in symbols:
            continue
        out[(str(body.get("symbol")), str(body.get("at")), leg_of(str(body.get("leg", ""))))] = str(
            body.get("code")
        )
    return out


def blocked_shadow(db_url: str, start: datetime, end: datetime) -> dict[tuple[str, str, str], str]:
    """그림자 막힌 후보 — 그림자 DB `event_logs` 에서(읽기만)."""
    import psycopg

    out: dict[tuple[str, str, str], str] = {}
    url = db_url.replace("postgresql+psycopg://", "postgresql://")
    with psycopg.connect(url) as conn, conn.cursor() as cur:
        cur.execute(
            "SELECT payload_json FROM event_logs WHERE event_type = 'session_candidate_blocked' "
            "AND ts >= %s AND ts <= %s",
            (start, end),
        )
        for (body,) in cur.fetchall():
            item = body if isinstance(body, dict) else json.loads(body)
            out[
                (str(item.get("symbol")), str(item.get("at")), leg_of(str(item.get("leg", ""))))
            ] = str(item.get("code"))
    return out


def shadow_runs(db_url: str) -> list[tuple[str, Decimal | None]]:
    """그림자 DB 의 열린 판(종목 · 저장 예산)."""
    import psycopg

    url = db_url.replace("postgresql+psycopg://", "postgresql://")
    with psycopg.connect(url) as conn, conn.cursor() as cur:
        cur.execute(
            "SELECT symbol, margin_budget FROM wf_runs "
            "WHERE live AND closed_at IS NULL AND kind = 'session'"
        )
        return [(str(s), None if m is None else Decimal(str(m))) for s, m in cur.fetchall()]


def entries_live(
    path: Path, start: datetime, end: datetime, symbols: set[str]
) -> set[tuple[str, str, str]]:
    """실계좌 진입 — (종목 · 진입 시각(분까지) · 다리). 덤프 열 순서 `live_review_dump.sh` 2)."""
    out: set[tuple[str, str, str]] = set()
    if not path.is_file():
        return out
    for line in path.read_text(encoding="utf-8").splitlines():
        cells = line.split("\t")
        if len(cells) < TRADE_CELLS or cells[1] not in symbols:
            continue
        try:
            placed = parse_ts(cells[8])
        except ValueError:
            continue
        if start <= placed <= end:
            out.add((cells[1], placed.strftime("%Y-%m-%dT%H:%M"), leg_of(cells[4])))
    return out


def entries_shadow(items: list[dict[str, Any]]) -> set[tuple[str, str, str]]:
    """그림자가 냈을 진입."""
    out: set[tuple[str, str, str]] = set()
    for item in items:
        if item.get("event_type") != "shadow_paper_entry":
            continue
        body = payload(item)
        placed = parse_ts(str(body.get("placed_at")))
        out.add(
            (
                str(body.get("symbol")),
                placed.strftime("%Y-%m-%dT%H:%M"),
                leg_of(str(body.get("leg", ""))),
            )
        )
    return out


ExitKey = tuple[str, str, str]
"""청산 맞대기 키 — (종목 · 그 매매의 진입 시각(분) · 다리). 심은 매매는 실계좌와 진입 시각이
같다."""


def exits_live(
    path: Path, start: datetime, end: datetime, symbols: set[str]
) -> dict[ExitKey, tuple[datetime, str]]:
    """실계좌 청산 — 창 안에 닫힌 매매 → (닫힌 시각 · 결과) · 열 순서 `live_review_dump.sh` 2)."""
    out: dict[ExitKey, tuple[datetime, str]] = {}
    if not path.is_file():
        return out
    for line in path.read_text(encoding="utf-8").splitlines():
        cells = line.split("\t")
        if len(cells) < TRADE_CELLS + 1 or cells[1] not in symbols or not cells[10]:
            continue
        try:
            placed, closed = parse_ts(cells[8]), parse_ts(cells[10])
        except ValueError:
            continue
        if start <= closed <= end:
            key = (cells[1], placed.strftime("%Y-%m-%dT%H:%M"), leg_of(cells[4]))
            out[key] = (closed, cells[6])
    return out


def exits_shadow(items: list[dict[str, Any]]) -> dict[ExitKey, tuple[datetime, str]]:
    """그림자가 냈을 청산(`shadow_paper_exit`) → (닫힌 시각 · 결과)."""
    out: dict[ExitKey, tuple[datetime, str]] = {}
    for item in items:
        if item.get("event_type") != "shadow_paper_exit":
            continue
        body = payload(item)
        placed = parse_ts(str(body.get("placed_at")))
        key = (
            str(body.get("symbol")),
            placed.strftime("%Y-%m-%dT%H:%M"),
            leg_of(str(body.get("leg"))),
        )
        out[key] = (parse_ts(str(body.get("closed_at"))), str(body.get("outcome")))
    return out


def exit_rows(
    shadow: dict[ExitKey, tuple[datetime, str]], live: dict[ExitKey, tuple[datetime, str]]
) -> list[str]:
    """청산 차이 줄 — 한쪽에만 있거나, 닫힌 시각이 `EXIT_SLACK` 넘게 갈리거나, 결과가 다르다."""
    rows: list[str] = []
    for key in sorted(set(shadow) | set(live)):
        left, right = shadow.get(key), live.get(key)
        if left and right and abs(left[0] - right[0]) <= EXIT_SLACK and left[1] == right[1]:
            continue
        cell = lambda v: "—" if v is None else f"{v[0]:%m-%d %H:%M} {v[1]}"  # noqa: E731
        rows.append(f"| {key[0]} | {key[1]} | {key[2]} | {cell(left)} | {cell(right)} |")
    return rows


def rank_orders(items: list[dict[str, Any]]) -> dict[str, list[tuple[str, Decimal]]]:
    """차례 줄 — 키 → 들어온 순서의 (종목 · 점수)."""
    out: dict[str, list[tuple[str, Decimal]]] = defaultdict(list)
    for item in sorted(
        (i for i in items if i.get("event_type") == "live_rank_turn"), key=lambda i: i["_at"]
    ):
        body = payload(item)
        try:
            out[str(body.get("key"))].append(
                (str(body.get("symbol")), Decimal(str(body.get("score"))))
            )
        except ArithmeticError:
            continue
    return out


def kinds(items: list[dict[str, Any]], levels: tuple[str, ...]) -> Counter[str]:
    """오류 · 경고 종류별 수(사건 이름)."""
    return Counter(str(i.get("event_type")) for i in items if i.get("level") in levels)


def job_lines(items: list[dict[str, Any]]) -> Counter[str]:
    """엔진 작업 결과를 한 줄 꼴로 센다."""
    out: Counter[str] = Counter()
    for item in items:
        kind = str(item.get("event_type"))
        body = payload(item)
        if kind in ("funding_settle_job_checked", "ranked_breadth_job_checked"):
            out[f"{kind}:{body.get('action')}:{body.get('via', '')}"] += 1
        elif kind == "fund_rotation_step":
            done = body.get("done") or []
            out[f"fund_rotation_step:{'일함' if done else '빈 걸음'}"] += 1
        elif kind.startswith(("market_event_", "fund_rotation_member_")):
            out[kind] += 1
    return out


def calls(items: list[dict[str, Any]]) -> Counter[str]:
    """외부 호출 수(분마다 나는 `ratelimit_paths` 의 합)."""
    out: Counter[str] = Counter()
    for item in items:
        if item.get("event_type") == "ratelimit_paths":
            body = payload(item)
            out[str(body.get("venue"))] += int(body.get("total_n") or 0)
    return out


def call_rates(items: list[dict[str, Any]], started: datetime) -> dict[str, dict[str, float]]:
    """거래소별 외부 호출 — 합 · 기동 첫 `FIRST_MINUTES` 분 · 그 뒤(분당).

    Args:
        items: 창 안의 그림자 사건.
        started: 그림자 기동 시각.

    Returns:
        `{거래소: {total, first, first_per_min, later, later_per_min}}` — `ratelimit_paths` 의 합.
    """
    edge = started + timedelta(minutes=FIRST_MINUTES)
    last = max((i["_at"] for i in items), default=started)
    later_min = max((last - edge).total_seconds() / 60.0, 1.0)
    out: dict[str, dict[str, float]] = {}
    for item in items:
        if item.get("event_type") != "ratelimit_paths":
            continue
        body = payload(item)
        row = out.setdefault(str(body.get("venue")), {"total": 0.0, "first": 0.0, "later": 0.0})
        count = float(body.get("total_n") or 0)
        row["total"] += count
        row["first" if item["_at"] < edge else "later"] += count
    for row in out.values():
        row["first_per_min"] = round(row["first"] / FIRST_MINUTES, 1)
        row["later_per_min"] = round(row["later"] / later_min, 1)
    return out


_HTTP_LINE = re.compile(r"^HTTP Request: [A-Z]+ https?://([^/ ]+)")


def http_hosts(items: list[dict[str, Any]]) -> Counter[str]:
    """httpx 요청 줄을 호스트별로 센다 — `ratelimit_paths` 가 안 세는 길(공지 등)의 대조."""
    out: Counter[str] = Counter()
    for item in items:
        match = _HTTP_LINE.match(str(item.get("event_type")))
        if match:
            out[match.group(1)] += 1
    return out


def rss_peak(items: list[dict[str, Any]]) -> tuple[float | None, int]:
    """프로세스 상주 메모리 최고값(MiB)과 본 박동 수 — `api_memory_beat`(30 분마다)."""
    beats = [
        float(payload(i).get("rss_mb") or 0)
        for i in items
        if i.get("event_type") == "api_memory_beat"
    ]
    return (max(beats) if beats else None, len(beats))


def jobs_run(items: list[dict[str, Any]]) -> tuple[Counter[str], dict[str, int]]:
    """엔진 작업이 돌았나 — 끝난 작업 이름별 수 · 작업이 적은 바깥 호출 수(`calls` 류의 합)."""
    done: Counter[str] = Counter()
    called: dict[str, int] = defaultdict(int)
    for item in items:
        kind = str(item.get("event_type"))
        body = payload(item)
        if kind == "job_finished":
            done[str(body.get("job"))] += 1
        elif kind.endswith(JOB_RESULT_SUFFIX):
            for name in ("calls", "archive_calls"):
                if isinstance(body.get(name), int):
                    called[f"{kind}:{name}"] += int(body[name])
    return done, dict(called)


@dataclass(frozen=True)
class Check:
    """불변식 한 칸의 판정.

    Attributes:
        label: 칸 이름.
        ok: 어긴 것이 없다.
        seen: 본 증거 수 — 0 이면 "어긴 것이 없다" 가 아무 뜻도 없다(못 봄).
        detail: 값.
        need: 이 칸을 보려면 지나야 하는 것(설계 §3-2 의 판정 주기).
    """

    label: str
    ok: bool
    seen: int
    detail: object
    need: str

    @property
    def mark(self) -> str:
        """⛔ 어김 · ⚠️ 못 봄 · ✅ 봤고 안 어김."""
        if not self.ok:
            return "⛔"
        return "✅" if self.seen > 0 else "⚠️"


@dataclass(frozen=True)
class Verdict:
    """불변식 전체의 판정과 셈에서 뺀 것.

    Attributes:
        checks: 칸들(①~⑥ · 안전 줄).
        cut: 끌 때 잘린 작업 수(셈에서 뺌).
        traces: 관찰 전용 흔적 수(셈에서 뺌).
    """

    checks: list[Check]
    cut: int
    traces: int

    @property
    def failed(self) -> list[str]:
        """어긴 칸 이름."""
        return [c.label for c in self.checks if not c.ok]

    @property
    def unseen(self) -> list[Check]:
        """안 어겼지만 증거가 0 인 칸."""
        return [c for c in self.checks if c.ok and c.seen == 0]


def invariants(
    shadow_items: list[dict[str, Any]],
    started: datetime,
    *,
    intended_events: set[str],
    live_seen: set[str],
    judged: int = 0,
) -> Verdict:
    """불변식 여섯 + 안전 줄을 **증거 수와 함께** 판정한다.

    Args:
        shadow_items: 창 안의 그림자 사건(`_at` 이 붙은 것).
        started: 그림자 기동 시각.
        intended_events: 의도한 변경으로 적은 사건 이름.
        live_seen: 실계좌 스냅샷 전체에 있던 오류 · 경고 종류.
        judged: 그림자 DB 에 적힌 막힌 후보 수 — 판정이 돌았다는 덧 증거(⑤).

    Returns:
        칸마다 (어겼나 · 본 증거 수) — 증거가 0 이면 통과가 아니라 못 봄이다.
    """
    kind_of = lambda item: str(item.get("event_type"))  # noqa: E731
    ranks = rank_orders(shadow_items)
    bad_rank = [
        k for k, seq in ranks.items() if any(b[1] < a[1] for a, b in itertools.pairwise(seq))
    ]
    comparable = sum(1 for seq in ranks.values() if len(seq) > 1)
    after_first = [i for i in shadow_items if i["_at"] >= started + FIRST_CYCLE]
    late_unknown = Counter(
        kind_of(i)
        for i in after_first
        if i.get("level") in ("warning", "error")
        and any(mark in kind_of(i) for mark in UNKNOWN_MARKS)
        and kind_of(i) not in intended_events
    )
    late_jobs = sum(1 for i in after_first if kind_of(i).endswith(JOB_RESULT_SUFFIX))
    rot_fail = Counter(
        kind_of(i)
        for i in shadow_items
        if kind_of(i) in ("fund_rotation_member_failed", "fund_rotation_member_stuck")
    )
    rot_steps = sum(1 for i in shadow_items if kind_of(i) == "fund_rotation_step")
    waited = {
        (str(payload(i).get("symbol")), i["_at"])
        for i in shadow_items
        if kind_of(i) == "live_awaiting_fund"
    }
    released: list[tuple[datetime, set[str]]] = [
        (i["_at"], set(payload(i).get("members") or []))
        for i in shadow_items
        if kind_of(i) == "fund_members_released"
    ]
    stuck_wait = sorted(
        sym
        for sym, at in waited
        if not any(at <= r_at <= at + FIRST_CYCLE and sym in mem for r_at, mem in released)
    )
    audit = Counter(
        str(payload(i).get("code"))
        for i in shadow_items
        if kind_of(i) in STALL_EVENTS and str(payload(i).get("code")) in STALL_CODES
    )
    steps = sum(1 for i in shadow_items if kind_of(i).startswith(STEP_MARKS)) + judged
    # 그림자를 끌 때 잘린 작업(CancelledError)은 끄기의 흔적이지 결함이 아니다 — 따로 센다.
    cut = [
        i for i in shadow_items if "CancelledError" in json.dumps(payload(i).get("exc_info", ""))
    ]
    # 관찰 전용의 흔적 — 그림자가 냈을 진입을 원장에 적었는데 거래소(상태 파일)엔 포지션이 없어
    # 대조가 "원장만 있다" 고 외치는 것. 그 진입이 있는 종목에서만 따로 센다(결함 아님 · v1 한계).
    paper_syms = {
        str(payload(i).get("symbol")) for i in shadow_items if kind_of(i) == "shadow_paper_entry"
    }
    traces = [
        i
        for i in shadow_items
        if str(payload(i).get("symbol")) in paper_syms
        and (kind_of(i) in OBSERVE_TRACES or str(payload(i).get("code")) in OBSERVE_TRACES)
    ]
    shadow_err = kinds([i for i in shadow_items if i not in cut and i not in traces], ("error",))
    new_err = {
        k: v
        for k, v in shadow_err.items()
        if k not in live_seen and k not in SHADOW_ONLY and k not in intended_events
    }
    refused = sum(1 for i in shadow_items if kind_of(i) == "shadow_write_refused")
    total = len(shadow_items)
    checks = [
        Check(
            "① 차례 줄 점수 순",
            not bad_rank,
            comparable,
            f"어긴 키 {bad_rank[:5]}"
            if bad_rank
            else f"줄 {len(ranks)} 개(판 둘 이상이 선 줄 {comparable}) 모두 점수 순",
            "같은 봉 차례 줄에 판 둘 이상이 선 걸음 하나(신호 봉 마감 또는 :30 조기 걸음)",
        ),
        Check(
            "② 첫 바퀴 뒤 '모름' 없음",
            not late_unknown,
            late_jobs,
            dict(late_unknown) or f"없음 · 첫 바퀴 뒤 엔진 작업 결과 {late_jobs} 건",
            f"기동 뒤 {int(FIRST_CYCLE.total_seconds() // 60)} 분을 넘겨 엔진 작업 결과"
            f"(`*{JOB_RESULT_SUFFIX}`)가 한 번은 찍힘",
        ),
        Check(
            "③ 종목 교체가 새 멤버를 못 띄운 일 없음",
            not rot_fail,
            rot_steps,
            dict(rot_fail) or f"없음 · 교체 걸음 {rot_steps} 번",
            "펀드를 심고 종목 교체 걸음(`fund_rotation_step`) 하나",
        ),
        Check(
            "④ 펀드 대기가 다음 판정 전에 풀림",
            not stuck_wait,
            len(waited),
            stuck_wait or f"대기 {len(waited)} 건 모두 풀림(풀림 사건 {len(released)})",
            "펀드를 심은 채 기동(판이 `live_awaiting_fund` 를 찍음)",
        ),
        Check(
            "⑤ 판정 멈춤 · 자가 점검 이상 없음",
            not audit,
            steps,
            dict(audit) or f"없음 · 걸음 · 판정 사건 {steps} 건",
            "판이 걸음 · 판정 사건을 한 번은 찍음(조기 걸음 또는 정시 판정 하나)",
        ),
        Check(
            "⑥ 새 오류 종류 없음",
            not new_err,
            total if live_seen else 0,
            new_err or f"없음 · 그림자 사건 {total} · 실계좌에 있던 종류 {len(live_seen)}",
            "그림자 사건 줄(api.jsonl)과 실계좌 스냅샷의 오류 · 경고 종류(견줄 바탕)",
        ),
        Check(
            "안전: 거래소 쓰기 시도 0",
            refused == 0,
            total,
            f"{refused} 건 · 그림자 사건 {total} 줄에서",
            "그림자 사건 줄(api.jsonl)이 한 줄이라도 있음",
        ),
    ]
    return Verdict(checks, len(cut), len(traces))


def load_intended(path: Path | None) -> dict[str, set[str]]:
    """의도한 변경 목록."""
    out: dict[str, set[str]] = {"leg": set(), "code": set(), "event": set()}
    if path is None or not path.is_file():
        return out
    for line in path.read_text(encoding="utf-8").splitlines():
        if ":" in line and not line.startswith("#"):
            kind, value = line.split(":", 1)
            if kind.strip() in out:
                out[kind.strip()].add(value.strip())
    return out


def main() -> int:
    """보고를 쓴다. 종료 코드 0 = 통과 · 1 = 실패 · 2 = 창이 안 맞음 · 3 = 못 본 불변식."""
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--run", default=str(REPO / "logs_shadow" / "current"))
    parser.add_argument(
        "--live", default=str(REPO.parent / "up_and_down_invest/logs/live_review/snapshots/latest")
    )
    parser.add_argument("--env", default=str(REPO / ".env.shadow"))
    parser.add_argument("--intended", default="")
    parser.add_argument(
        "--invariants-only",
        action="store_true",
        help="실계좌와 안 맞대고 그림자 불변식만(연기 시험 · 실계좌에 없는 변경을 볼 때)",
    )
    args = parser.parse_args()

    run = Path(args.run).resolve()
    live = Path(args.live).resolve()
    env = read_env_file(Path(args.env))
    started = parse_ts((run / "started_at.txt").read_text(encoding="utf-8").strip())
    stopped_file = run / "stopped_at.txt"
    stopped = (
        parse_ts(stopped_file.read_text(encoding="utf-8").strip())
        if stopped_file.is_file()
        else datetime.now(UTC)
    )
    live_at = parse_ts(
        (live / "meta.txt").read_text(encoding="utf-8").split("at=", 1)[1].split()[0]
    )
    end = stopped if args.invariants_only else min(stopped, live_at)
    if end <= started:
        print("⛔ 실계좌 스냅샷이 그림자 기동보다 앞이다 — 주 워크트리에서 make live-check 다시")
        return 2
    intended = load_intended(Path(args.intended) if args.intended else None)

    shadow_items = events(run / "api.jsonl", started, end)
    live_items = [] if args.invariants_only else events(live / "events.jsonl", started, end)
    runs = shadow_runs(env["DATABASE_URL"])
    symbols = {s for s, _ in runs}
    lines: list[str] = []
    fails: list[str] = []

    # ── 맞대기 1: 막힌 후보
    b_shadow = blocked_shadow(env["DATABASE_URL"], started, end)
    b_live = (
        {} if args.invariants_only else blocked_live(live / "blocked.tsv", started, end, symbols)
    )
    judged = len(b_shadow)
    if args.invariants_only:
        b_shadow = {}
    differ: list[str] = []
    meant: list[str] = []
    for key in sorted(set(b_shadow) | set(b_live)):
        left, right = b_shadow.get(key, "—"), b_live.get(key, "—")
        if left == right:
            continue
        row = f"| {key[0]} | {key[1]} | {key[2]} | {left} | {right} |"
        if key[2] in intended["leg"] or left in intended["code"] or right in intended["code"]:
            meant.append(row)
        else:
            differ.append(row)
    # ── 맞대기 2: 진입
    e_shadow = set() if args.invariants_only else entries_shadow(shadow_items)
    e_live = (
        set() if args.invariants_only else entries_live(live / "trades.tsv", started, end, symbols)
    )
    state = json.loads((REPO / env["SHADOW_STATE_PATH"]).read_text())
    seeded = {str(t.get("symbol")) for t in state.get("seeded_trades", [])}
    # 심은 매매가 덮지 못한 보유(펀드 밖 판 · 엔진 다리 · `--no-trades`) — 그 종목은 판이 입양해
    # 원래 다리의 청산 · 자리를 못 따른다(v1 한계 ① 의 남은 몫).
    adopted = {str(p.get("contract")) for p in state.get("positions", [])} - seeded
    entry_rows: list[str] = []
    for key in sorted(e_shadow ^ e_live):
        side = "그림자만" if key in e_shadow else "실계좌만"
        row = f"| {key[0]} | {key[1]} | {key[2]} | {side} |"
        if key[2] in intended["leg"]:
            meant.append(row)
        else:
            entry_rows.append(
                row
                + (
                    " (심은 매매가 없는 실계좌 보유 종목 — 그림자는 입양했다)"
                    if key[0] in adopted
                    else ""
                )
            )
    # ── 맞대기 3: 청산(심은 매매 · 종이 진입) — 보유 봉 수가 같은지
    x_rows: list[str] = []
    if not args.invariants_only:
        for row in exit_rows(
            exits_shadow(shadow_items), exits_live(live / "trades.tsv", started, end, symbols)
        ):
            leg = row.split(" | ")[2]
            (meant if leg in intended["leg"] else x_rows).append(row)
    skipped = sum(1 for i in shadow_items if i.get("event_type") == "shadow_trace_skipped")
    differ_total = len(differ) + len(entry_rows) + len(x_rows)

    # ── 불변식 — "새 종류" = 실계좌 스냅샷 전체(최근 며칠)에 한 번도 없던 종류. 창만 보면 드문
    #    경고가 새로 보인다.
    whole = (datetime.min.replace(tzinfo=UTC), datetime.max.replace(tzinfo=UTC))
    live_seen = set(kinds(live_items, ("error", "warning"))) | set(
        kinds(events(live / "events.jsonl", *whole), ("error", "warning"))
    )
    verdict = invariants(
        shadow_items,
        started,
        intended_events=intended["event"],
        live_seen=live_seen,
        judged=judged,
    )
    for check in verdict.checks:
        lines.append(f"| {check.mark} | {check.label} | {check.seen} | {check.detail} |")
    fails.extend(verdict.failed)
    if differ_total:
        fails.append(f"걸러지지 않은 차이 {differ_total}")
    unseen = verdict.unseen

    total = Decimal(str(state["account"].get("total", "0")))
    budget_sum = sum((m for _, m in runs if m is not None), Decimal(0))
    share = total / len(runs) if runs else Decimal(0)
    if fails:
        headline, code = "⛔ 실패", 1
    elif unseen:
        headline, code = f"⚠️ 못 본 불변식 {len(unseen)}(통과 아님)", 3
    else:
        headline, code = "✅ 통과", 0
    rates = call_rates(shadow_items, started)
    peak, beats = rss_peak(shadow_items)
    done_jobs, job_calls = jobs_run(shadow_items)
    minutes = (end - started).total_seconds() / 60.0
    hwm_file = run / "rss_peak_kb.txt"
    hwm = (
        f"{int(hwm_file.read_text(encoding='utf-8').strip() or 0) / 1024:.0f} MiB"
        if hwm_file.is_file()
        else "못 봄(`shadow_down.sh` 로 끄면 적힌다)"
    )
    out: list[str] = [
        f"# 그림자 맞대기 — {headline}",
        "",
        *(
            ["- ⚠️ 불변식만 본 보고(`--invariants-only`) — 실계좌와의 차이 칸은 비어 있다"]
            if args.invariants_only
            else []
        ),
        f"- 창(UTC): {started:%m-%d %H:%M} ~ {end:%m-%d %H:%M} · "
        f"그림자 커밋 {(run / 'commit.txt').read_text().strip()} · 실계좌 스냅샷 {live.name}",
        f"- 그림자 판 {len(runs)} · 그림자 사건 {len(shadow_items)} · "
        f"실계좌 사건 {len(live_items)} · 외부 호출 {dict(calls(shadow_items))}",
        f"- 실패 까닭: {', '.join(fails) or '없음'} · 못 본 불변식: "
        f"{', '.join(c.label for c in unseen) or '없음'} · 끌 때 잘린 작업(셈에서 뺌) "
        f"{verdict.cut} · 관찰 전용 흔적(냈을 진입 종목의 대조 사건 · 셈에서 뺌) {verdict.traces}",
        f"- 심은 열린 매매 {len(state.get('seeded_trades', []))} · 심은 매매 없이 입양한 보유 "
        f"{sorted(adopted) or '없음'} · 종이 매매라 대조를 건너뛴 사건(`shadow_trace_skipped`) "
        f"{skipped}",
        "",
        "## 불변식",
        "",
        "| | 칸 | 본 증거 수 | 값 |",
        "|---|---|---|---|",
        *lines,
        "",
        "- ✅ = 증거를 봤고 안 어김 · ⚠️ = 어긴 것은 없지만 **증거가 0**(통과 아님) · ⛔ = 어김.",
        f"- 이 실행은 {minutes:.0f} 분 돌았다. 실행이 그 칸의 판정 주기(설계 §3-2)를 못 지났으면 "
        "⚠️ 가 정상이다 — 더 돌리거나 그 칸이 필요한 변경이 아니면 사람이 그렇게 적는다.",
        *(f"  - ⚠️ {c.label}: 보려면 {c.need}" for c in unseen),
        "",
        "## 자원 · 외부 호출",
        "",
        f"- 프로세스 상주 메모리 최고: 끌 때 커널 값(`VmHWM`) {hwm} · "
        f"박동(`api_memory_beat` · 30 분마다 · {beats} 번) 최고 "
        f"{'못 봄' if peak is None else f'{peak:.0f} MiB'}",
        f"- 거래소별 호출(`ratelimit_paths` 합 · 첫 {FIRST_MINUTES} 분 | 그 뒤):",
        *(
            f"  - {venue}: 합 {row['total']:.0f} · 첫 {FIRST_MINUTES} 분 {row['first']:.0f}"
            f"(분당 {row['first_per_min']}) | 그 뒤 {row['later']:.0f}(분당 {row['later_per_min']})"
            for venue, row in sorted(rates.items())
        ),
        "- httpx 요청 줄의 호스트별 수(한도 계수기가 안 세는 길 대조): "
        f"{dict(http_hosts(shadow_items))}",
        f"- 그림자 프로세스 안에서 끝난 엔진 작업: {dict(done_jobs) or '없음(안 돌았다)'}",
        f"- 엔진 작업이 적은 바깥 호출 수: {job_calls or '없음'}",
        "",
        f"- 참고(불변식 아님): 저장 예산 합 {budget_sum:.2f} + 한 몫 {share:.2f} = "
        f"{budget_sum + share:.2f} 대 그림자 계좌 총액 {total:.2f}(흔들기는 상태 파일 `shake`)",
        "",
        f"## 차이 — 막힌 후보 까닭({len(differ)})",
        "",
        "| 종목 | 판정 봉 | 다리 | 그림자 | 실계좌 |",
        "|---|---|---|---|---|",
        *differ[:200],
        "",
        f"## 차이 — 진입({len(entry_rows)})",
        "",
        "| 종목 | 진입 시각 | 다리 | 어느 쪽 |",
        "|---|---|---|---|",
        *entry_rows[:200],
        "",
        f"## 차이 — 청산({len(x_rows)})",
        "",
        "- 키 = 그 매매의 진입 시각 · 닫힌 시각이 "
        f"{int(EXIT_SLACK.total_seconds() // 60)} 분 안이고 결과가 같으면 같은 청산으로 본다"
        "(그림자는 판정 봉 시각 · 실계좌는 체결 시각).",
        "",
        "| 종목 | 진입 시각 | 다리 | 그림자(닫힘 · 결과) | 실계좌(닫힘 · 결과) |",
        "|---|---|---|---|---|",
        *x_rows[:200],
        "",
        f"## 의도한 변경으로 거른 것({len(meant)})",
        "",
        *meant[:200],
        "",
        "## 엔진 작업 · 교체 결과(그림자 | 실계좌)",
        "",
    ]
    jobs_s, jobs_l = job_lines(shadow_items), job_lines(live_items)
    for key in sorted(set(jobs_s) | set(jobs_l)):
        out.append(f"- {key}: {jobs_s.get(key, 0)} | {jobs_l.get(key, 0)}")
    out += ["", "## 오류 · 경고 종류(그림자 | 실계좌)", ""]
    ks, kl = kinds(shadow_items, ("error", "warning")), kinds(live_items, ("error", "warning"))
    for key in sorted(set(ks) | set(kl)):
        out.append(f"- {key}: {ks.get(key, 0)} | {kl.get(key, 0)}")
    (run / "report.md").write_text("\n".join(out) + "\n", encoding="utf-8")
    print(
        f"{headline} — {run / 'report.md'} · 실패 까닭: {', '.join(fails) or '없음'} · "
        f"못 본 불변식: {', '.join(c.label for c in unseen) or '없음'}"
    )
    return code


if __name__ == "__main__":
    sys.exit(main())
