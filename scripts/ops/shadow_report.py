"""그림자 판(T1180) ↔ 실계좌(옛 판) 맞대기 보고 — `logs_shadow/runs/<시각>/report.md`.

사용(워크트리 루트 · 그림자를 끈 뒤 또는 도는 중):
    (주 워크트리에서) make live-check      # 그림자 창을 덮는 실계좌 스냅샷을 새로 받는다
    python scripts/ops/shadow_report.py [--run DIR] [--live DIR] [--intended FILE]

맞대는 것 — 판정 키 = (종목 · 판정 봉 · 다리):
1. 막힌 후보의 까닭 코드(그림자 DB `event_logs` ↔ 실계좌 `blocked.tsv`)
2. 진입(그림자 `shadow_paper_entry` ↔ 실계좌 `trades.tsv` 의 진입 시각)
3. 차례 줄 순서(`live_rank_turn`) · 엔진 작업 결과(정산 펀딩 · 순위 폭 · 교체 · 시장 사건)
4. 오류 · 경고 종류별 수

불변식(양쪽이 같아도 어기면 실패 — 옛 판에도 있던 결함을 잡는 칸):
  ① 차례 줄은 점수 순 ② 새 입력이 첫 바퀴 뒤에 "모름" 이 아님 ③ 종목 교체가 새 멤버를
  못 띄운 일 없음(`shadow_seed.py --shake 0.05` 로 심으면 총액 5% 낮춰 본다) ④ 재기동 뒤
  펀드 대기가 다음 판정 전에 풀림 ⑤ 판정 멈춤 · 자가 점검 이상 없음 ⑥ 새 오류 종류 없음 —
  그리고 안전 줄: 그림자가 거래소에 쓰려 한 일(`shadow_write_refused`) 0.

의도한 변경은 `--intended` 파일(한 줄에 `leg:<다리>` · `code:<까닭>` · `event:<사건>`)로
걸러 따로 싣는다.
"""

import argparse
import itertools
import json
import sys
from collections import Counter, defaultdict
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
STALL_CODES = {"judgement_stalled", "steps_stall", "candles_stale", "bars_stale", "stream_stale"}
SHADOW_ONLY = {"notify_shadow_muted", "shadow_paper_entry"}
"""그림자에만 있는 것이 정상인 사건(새 종류로 안 센다)."""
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


def events(path: Path, start: datetime, end: datetime) -> list[dict[str, Any]]:
    """사건 줄(JSON) 가운데 창 안의 것."""
    found: list[dict[str, Any]] = []
    if not path.is_file():
        return found
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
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
    """보고를 쓴다. 종료 코드 0 = 통과 · 1 = 실패 · 2 = 창이 안 맞음."""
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
    held = {
        str(p.get("contract"))
        for p in json.loads((REPO / env["SHADOW_STATE_PATH"]).read_text()).get("positions", [])
    }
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
                    " (실계좌 보유 중 종목 — 그림자 원장엔 열린 매매가 없다 · v1 한계)"
                    if key[0] in held
                    else ""
                )
            )
    differ_total = len(differ) + len(entry_rows)

    # ── 불변식
    ranks = rank_orders(shadow_items)
    bad_rank = [
        k for k, seq in ranks.items() if any(b[1] < a[1] for a, b in itertools.pairwise(seq))
    ]
    inv1 = not bad_rank
    late_unknown = Counter(
        str(i.get("event_type"))
        for i in shadow_items
        if i["_at"] >= started + FIRST_CYCLE
        and i.get("level") in ("warning", "error")
        and any(mark in str(i.get("event_type")) for mark in UNKNOWN_MARKS)
        and str(i.get("event_type")) not in intended["event"]
    )
    inv2 = not late_unknown
    rot_fail = Counter(
        str(i.get("event_type"))
        for i in shadow_items
        if str(i.get("event_type")) in ("fund_rotation_member_failed", "fund_rotation_member_stuck")
    )
    inv3 = not rot_fail
    waited = {
        (str(payload(i).get("symbol")), i["_at"])
        for i in shadow_items
        if i.get("event_type") == "live_awaiting_fund"
    }
    released: list[tuple[datetime, set[str]]] = [
        (i["_at"], set(payload(i).get("members") or []))
        for i in shadow_items
        if i.get("event_type") == "fund_members_released"
    ]
    stuck_wait = sorted(
        sym
        for sym, at in waited
        if not any(at <= r_at <= at + FIRST_CYCLE and sym in mem for r_at, mem in released)
    )
    inv4 = not stuck_wait
    audit = Counter(
        str(payload(i).get("code"))
        for i in shadow_items
        if i.get("event_type") == "live_audit_found"
        and (str(payload(i).get("code")) in STALL_CODES)
    )
    inv5 = not audit
    # 그림자를 끌 때 잘린 작업(CancelledError)은 끄기의 흔적이지 결함이 아니다 — 따로 센다.
    cut = [
        i for i in shadow_items if "CancelledError" in json.dumps(payload(i).get("exc_info", ""))
    ]
    # 관찰 전용의 흔적 — 그림자가 냈을 진입을 원장에 적었는데 거래소(상태 파일)엔 포지션이 없어
    # 대조가 "원장만 있다" 고 외치는 것. 그 진입이 있는 종목에서만 따로 센다(결함 아님 · v1 한계).
    paper_syms = {
        str(payload(i).get("symbol"))
        for i in shadow_items
        if i.get("event_type") == "shadow_paper_entry"
    }
    traces = [
        i
        for i in shadow_items
        if str(payload(i).get("symbol")) in paper_syms
        and (
            str(i.get("event_type")) in OBSERVE_TRACES
            or str(payload(i).get("code")) in OBSERVE_TRACES
        )
    ]
    shadow_err = kinds([i for i in shadow_items if i not in cut and i not in traces], ("error",))
    live_seen = kinds(live_items, ("error", "warning"))
    # "새 종류" = 실계좌 스냅샷 전체(최근 며칠)에 한 번도 없던 종류 — 창만 보면 드문 경고가
    # 새로 보인다.
    whole = (datetime.min.replace(tzinfo=UTC), datetime.max.replace(tzinfo=UTC))
    live_seen = live_seen | kinds(events(live / "events.jsonl", *whole), ("error", "warning"))
    new_err = {
        k: v
        for k, v in shadow_err.items()
        if k not in live_seen and k not in SHADOW_ONLY and k not in intended["event"]
    }
    inv6 = not new_err
    refused = sum(1 for i in shadow_items if i.get("event_type") == "shadow_write_refused")

    for ok, label, detail in (
        (
            inv1,
            "① 차례 줄 점수 순",
            f"어긴 키 {bad_rank[:5]}" if bad_rank else f"키 {len(ranks)} 개 모두 점수 순",
        ),
        (inv2, "② 첫 바퀴 뒤 '모름' 없음", dict(late_unknown) or "없음"),
        (inv3, "③ 종목 교체가 새 멤버를 못 띄운 일 없음", dict(rot_fail) or "없음"),
        (inv4, "④ 펀드 대기가 다음 판정 전에 풀림", stuck_wait or "풀림(또는 펀드 없음)"),
        (inv5, "⑤ 판정 멈춤 · 자가 점검 이상 없음", dict(audit) or "없음"),
        (inv6, "⑥ 새 오류 종류 없음", new_err or "없음"),
        (refused == 0, "안전: 거래소 쓰기 시도 0", refused),
    ):
        if not ok:
            fails.append(label)
        lines.append(f"| {'✅' if ok else '⛔'} | {label} | {detail} |")
    if differ_total:
        fails.append(f"걸러지지 않은 차이 {differ_total}")

    total = Decimal(
        str(json.loads((REPO / env["SHADOW_STATE_PATH"]).read_text())["account"].get("total", "0"))
    )
    budget_sum = sum((m for _, m in runs if m is not None), Decimal(0))
    share = total / len(runs) if runs else Decimal(0)
    ok_all = not fails
    out: list[str] = [
        f"# 그림자 맞대기 — {'✅ 통과' if ok_all else '⛔ 실패'}",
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
        f"- 실패 까닭: {', '.join(fails) or '없음'} · 끌 때 잘린 작업(셈에서 뺌) {len(cut)} · "
        f"관찰 전용 흔적(냈을 진입 종목의 대조 사건 · 셈에서 뺌) {len(traces)}",
        "",
        "## 불변식",
        "",
        "| | 칸 | 값 |",
        "|---|---|---|",
        *lines,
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
    verdict = "✅ 통과" if ok_all else "⛔ 실패"
    print(f"{verdict} — {run / 'report.md'} · 실패 까닭: {', '.join(fails) or '없음'}")
    return 0 if ok_all else 1


if __name__ == "__main__":
    sys.exit(main())
