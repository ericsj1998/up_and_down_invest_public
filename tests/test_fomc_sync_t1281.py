"""T1281 — 발표 일정(FOMC) 출처 하나로 + 어긋남 경보.

## 무엇을 막으려는 시험인가

1. 연준이 회의 날짜를 옮겼는데 화면 달력(`config/calendar.yml`)만 고쳐지고 매매 문 재료
   (`config/market_releases.yml`)는 옛 날짜로 남는 것(T1279 · 2027-12-08 → 11-17).
2. 동기화가 지난 줄 · 다른 발표(CPI · 고용) 줄 · 주석 · since · horizon 을 건드리는 것 — 지난 기록은
   연구가 읽는다.
3. 서머타임을 손으로 세어 3 월 · 11 월 회의 시각(UTC 18:00 / 19:00)이 한 시간 어긋나는 것.
4. 페이지를 못 받았거나 못 읽었는데 점검 줄이 ✅ 로 조용히 넘어가는 것(규칙 #8).
"""

from __future__ import annotations

import importlib.util
import sys
from datetime import UTC, date, datetime, time
from pathlib import Path
from types import ModuleType
from zoneinfo import ZoneInfo

import httpx
import pytest

from updown.common.domain.releases import ReleaseSchedule, load_release_schedule
from updown.marketdata.calendar.config import Fomc, load_calendar_config
from updown.marketdata.calendar.fomc import decision_times
from updown.orchestration.live_review.check import Row, fomc_agreement, releases_row
from updown.orchestration.live_review.snapshot import PageFetch, load_snapshot

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "ops" / "sync_fomc.py"
REAL_CALENDAR = ROOT / "config" / "calendar.yml"
REAL_RELEASES = ROOT / "config" / "market_releases.yml"
NY = ZoneInfo("America/New_York")
NOW = datetime(2026, 12, 9, 0, 0, tzinfo=UTC)
"""2026-12-09 FOMC(19:00 UTC) 의 그날 아침 — 그 회의는 아직 '앞으로 올' 쪽이다."""
H14 = time(14, 0)


def _sync() -> ModuleType:
    """스크립트를 모듈로 (패키지가 아니다)."""
    spec = importlib.util.spec_from_file_location("sync_fomc_t1281", SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules["sync_fomc_t1281"] = module
    spec.loader.exec_module(module)
    return module


def _page(*years: tuple[int, list[tuple[str, str]]]) -> str:
    """연준 페이지와 같은 꼴(연도 머리 · 달 · 날짜 줄)의 작은 조각."""
    out: list[str] = []
    for year, meetings in years:
        out.append(f'<div class="panel"><h4><a id="1">{year} FOMC Meetings</a></h4></div>')
        for month, days in meetings:
            out.append(f'<div class="fomc-meeting__month col-xs-5"><strong>{month}</strong></div>')
            out.append(f'<div class="fomc-meeting__date col-xs-4">{days}</div>')
    return "\n".join(out) + "\n"


MOVED = _page(
    (2026, [("October", "27-28"), ("December", "8-9*")]),
    (2027, [("March", "16-17"), ("October", "26-27"), ("November", "16-17")]),
)
"""연준이 2027 년 마지막 회의를 12 월 7-8 → 11 월 16-17 로 옮긴 뒤의 페이지(줄인 꼴)."""

CALENDAR = """\
# 주요 일정 달력 — 머리 주석은 그대로 남아야 한다
fred:
  releases:
    - id: 10
      label: 미국 CPI
      time: "08:30"
fomc:
  # 배치가 쓰는 줄 — 이 주석도 그대로
  label: FOMC 금리 결정
  time: "14:00"
  dates:
    - 2026-10-28
    - 2026-12-09
    - 2027-03-17
    - 2027-10-27
    - 2027-12-08
earnings:
  scope: universe
days_ahead: 30
"""

RELEASES = """\
# 미국 지표 발표 일정(UTC) — 머리 주석
#   둘째 줄 주석도 그대로
since: "2021-01-01T00:00:00+00:00"
horizon: "2027-12-04T13:30:00+00:00"
events:
  cpi:
    - "2026-11-10T13:30:00+00:00"
    - "2027-11-10T13:30:00+00:00"
  fomc:
    - "2026-10-28T18:00:00+00:00"
    - "2026-12-09T19:00:00+00:00"
    - "2027-03-17T18:00:00+00:00"
    - "2027-10-27T18:00:00+00:00"
    - "2027-12-08T19:00:00+00:00"
  jobs:
    - "2027-12-03T13:30:00+00:00"
"""
"""옛 날짜(12-08)를 든 두 파일 — fomc 뒤에 다른 발표(jobs)를 두어 블록 뒤도 그대로인지 본다."""


def _files(tmp_path: Path, calendar: str = CALENDAR, releases: str = RELEASES) -> tuple[Path, Path]:
    cal = tmp_path / "calendar.yml"
    rel = tmp_path / "market_releases.yml"
    cal.write_text(calendar, encoding="utf-8")
    rel.write_text(releases, encoding="utf-8")
    return cal, rel


def _run(sync: ModuleType, html: str, cal: Path, rel: Path, *, check: bool) -> int:
    return int(sync.sync(html, NOW, calendar_path=cal, releases_path=rel, check=check))


# ── 1. 동기화 — 두 파일을 한 출처에서 ────────────────────────────────────────


class TestSync:
    def test_moved_meeting_fixes_both_files_and_nothing_else(self, tmp_path: Path) -> None:
        sync = _sync()
        cal, rel = _files(tmp_path)
        # --check 는 고치지 않고 1.
        assert _run(sync, MOVED, cal, rel, check=True) == 1
        assert cal.read_text(encoding="utf-8") == CALENDAR
        assert rel.read_text(encoding="utf-8") == RELEASES
        # 고치기 — 두 파일에서 그 한 줄씩만 바뀐다(주석 · CPI · jobs · since · horizon 그대로).
        assert _run(sync, MOVED, cal, rel, check=False) == 0
        assert cal.read_text(encoding="utf-8") == CALENDAR.replace(
            "    - 2027-12-08\n", "    - 2027-11-17\n"
        )
        assert rel.read_text(encoding="utf-8") == RELEASES.replace(
            '"2027-12-08T19:00:00+00:00"', '"2027-11-17T19:00:00+00:00"'
        )
        # 고친 뒤에는 같다 → 0 · 매매 문이 읽는 로더로도 읽힌다.
        assert _run(sync, MOVED, cal, rel, check=True) == 0
        got = load_release_schedule(rel)
        assert got.times["fomc"][-1] == datetime(2027, 11, 17, 19, 0, tzinfo=UTC)
        assert got.horizon == datetime(2027, 12, 4, 13, 30, tzinfo=UTC)

    def test_in_sync_is_zero_and_files_untouched(self, tmp_path: Path) -> None:
        sync = _sync()
        fixed_cal = CALENDAR.replace("2027-12-08", "2027-11-17")
        fixed_rel = RELEASES.replace("2027-12-08T19:00", "2027-11-17T19:00")
        cal, rel = _files(tmp_path, fixed_cal, fixed_rel)
        assert _run(sync, MOVED, cal, rel, check=True) == 0
        assert _run(sync, MOVED, cal, rel, check=False) == 0
        assert cal.read_text(encoding="utf-8") == fixed_cal
        assert rel.read_text(encoding="utf-8") == fixed_rel

    def test_past_rows_stay_even_when_the_page_disagrees(self, tmp_path: Path) -> None:
        """지난 회의(2026-10-28)를 페이지가 다르게 적어도 매매 문 재료의 지난 줄은 안 바뀐다."""
        sync = _sync()
        page = _page(
            (2026, [("October", "20-21"), ("December", "8-9*")]),  # 지난 회의 — 일부러 다르게
            (2027, [("March", "16-17"), ("October", "26-27"), ("November", "16-17")]),
        )
        cal, rel = _files(tmp_path)
        assert _run(sync, page, cal, rel, check=False) == 0
        assert rel.read_text(encoding="utf-8") == RELEASES.replace(
            '"2027-12-08T19:00:00+00:00"', '"2027-11-17T19:00:00+00:00"'
        )
        # 화면 달력은 원래 규칙(올해와 그 뒤 = 페이지 값) 그대로다.
        assert "    - 2026-10-21\n" in cal.read_text(encoding="utf-8")

    def test_page_only_change_in_the_past_leaves_releases_alone(self, tmp_path: Path) -> None:
        sync = _sync()
        page = _page(
            (2026, [("October", "20-21"), ("December", "8-9*")]),
            (2027, [("March", "16-17"), ("October", "26-27"), ("December", "7-8")]),
        )
        cal, rel = _files(tmp_path)
        assert _run(sync, page, cal, rel, check=True) == 1  # 달력만 다르다
        assert _run(sync, page, cal, rel, check=False) == 0
        assert rel.read_text(encoding="utf-8") == RELEASES

    def test_new_meeting_beyond_the_file_is_appended(self, tmp_path: Path) -> None:
        sync = _sync()
        page = _page(
            (2026, [("October", "27-28"), ("December", "8-9*")]),
            (2027, [("March", "16-17"), ("October", "26-27"), ("December", "7-8")]),
            (2028, [("January", "25-26")]),
        )
        cal, rel = _files(tmp_path)
        assert _run(sync, page, cal, rel, check=False) == 0
        text = rel.read_text(encoding="utf-8")
        assert text == RELEASES.replace(
            '    - "2027-12-08T19:00:00+00:00"\n',
            '    - "2027-12-08T19:00:00+00:00"\n    - "2028-01-26T19:00:00+00:00"\n',
        )
        # horizon 은 FOMC 만으로 안 늘린다(다른 발표까지 다 적힌 끝이다).
        assert 'horizon: "2027-12-04T13:30:00+00:00"' in text


# ── 2. 서머타임 — tz DB 가 정한다 ─────────────────────────────────────────


class TestDaylightSaving:
    def test_boundaries_come_from_the_tz_db(self) -> None:
        # 2027 미국 서머타임: 03-14 시작 · 11-07 끝.
        days = [date(2027, 3, 12), date(2027, 3, 15), date(2027, 11, 5), date(2027, 11, 8)]
        got = decision_times(days, H14, datetime(2027, 1, 1, tzinfo=UTC))
        assert [t.hour for t in got] == [19, 18, 18, 19]
        # 실제 회의: 3 월 · 11 월 회의는 같은 14:00 뉴욕이라도 UTC 가 갈린다.
        real = decision_times(
            [date(2026, 3, 18), date(2026, 12, 9), date(2027, 3, 17), date(2027, 11, 17)],
            H14,
            datetime(2026, 1, 1, tzinfo=UTC),
        )
        assert [f"{t:%m-%d %H:%M}" for t in real] == [
            "03-18 18:00",
            "12-09 19:00",
            "03-17 18:00",
            "11-17 19:00",
        ]

    def test_wrong_hour_is_a_difference_and_gets_fixed(self, tmp_path: Path) -> None:
        """날짜는 같아도 서머타임을 틀린 시각(3 월 19:00)은 다름이고, 고치면 18:00 이 된다."""
        sync = _sync()
        fixed_cal = CALENDAR.replace("2027-12-08", "2027-11-17")
        good = RELEASES.replace("2027-12-08T19:00", "2027-11-17T19:00")
        wrong = good.replace("2027-03-17T18:00", "2027-03-17T19:00")
        cal, rel = _files(tmp_path, fixed_cal, wrong)
        assert _run(sync, MOVED, cal, rel, check=True) == 1
        assert _run(sync, MOVED, cal, rel, check=False) == 0
        assert rel.read_text(encoding="utf-8") == good

    def test_every_real_fomc_row_is_14h_new_york(self) -> None:
        """지금 매매 문 재료의 FOMC 줄은 전부 뉴욕 14:00 이다(지난 줄 포함 · tz DB 로 다시 셈)."""
        rows = load_release_schedule(REAL_RELEASES).times["fomc"]
        assert len(rows) >= 50
        for at in rows:
            assert at.astimezone(NY).time() == H14, at
            assert decision_times([at.astimezone(NY).date()], H14, at) == [at]


# ── 3. 지금 저장소 파일 ──────────────────────────────────────────────────


class TestRealFiles:
    @pytest.mark.parametrize(
        "cut",
        [
            NOW,
            datetime(2026, 12, 9, 20, 0, tzinfo=UTC),  # 그날 회의(19:00) 뒤
            datetime(2027, 6, 1, tzinfo=UTC),
        ],
    )
    def test_real_past_rows_never_change(self, cut: datetime, tmp_path: Path) -> None:
        """지금 `market_releases.yml` 을 어떤 앞날로 고쳐도 `cut` 앞 줄은 한 글자도 안 바뀐다."""
        sync = _sync()
        old = REAL_RELEASES.read_text(encoding="utf-8")
        future = [datetime(2028, 1, 26, 19, 0, tzinfo=UTC)]  # 일부러 지금 앞날과 다른 목록
        new = sync.rewrite_releases(old, future, cut)
        lines = old.splitlines(keepends=True)
        fomc_head = lines.index("  fomc:\n")
        assert all(line.startswith('    - "') for line in lines[fomc_head + 1 :]), (
            "지금 파일은 fomc 가 마지막 블록이다(바뀌면 이 시험을 고친다)"
        )
        first_future = next(
            i
            for i, line in enumerate(lines)
            if i > fomc_head and datetime.fromisoformat(line.strip()[3:-1]) >= cut
        )
        head = "".join(lines[:first_future])
        assert new.startswith(head), "지난 줄 · 머리 주석 · CPI · 고용 · since · horizon 은 그대로"
        assert new[len(head) :] == '    - "2028-01-26T19:00:00+00:00"\n'
        # 매매 문이 읽는 로더로 다시 읽어도 CPI · 고용 · 범위는 같다.
        (tmp_path / "old.yml").write_text(old, encoding="utf-8")
        (tmp_path / "new.yml").write_text(new, encoding="utf-8")
        a = load_release_schedule(tmp_path / "old.yml")
        b = load_release_schedule(tmp_path / "new.yml")
        assert (a.since, a.horizon) == (b.since, b.horizon)
        assert {k: v for k, v in a.times.items() if k != "fomc"} == {
            k: v for k, v in b.times.items() if k != "fomc"
        }
        assert [t for t in b.times["fomc"] if t < cut] == [t for t in a.times["fomc"] if t < cut]

    def test_repo_calendar_and_releases_agree(self) -> None:
        """저장소 두 파일의 앞으로 올 FOMC 결정 시각은 같아야 한다(T1279 꼴 어긋남을 CI 에서)."""
        cfg = load_calendar_config(REAL_CALENDAR).fomc
        assert cfg.local_time == H14
        rel = load_release_schedule(REAL_RELEASES).times["fomc"]
        cut = max(NOW, datetime(min(cfg.dates).year, 1, 1, tzinfo=UTC))
        assert decision_times(cfg.dates, H14, cut) == [t for t in rel if t >= cut]


# ── 4. 종료 코드 · 못 받음 ───────────────────────────────────────────────


class TestExitCodes:
    def test_unreadable_page_is_two_and_touches_nothing(self, tmp_path: Path) -> None:
        sync = _sync()
        cal, rel = _files(tmp_path)
        assert _run(sync, "<html><body>nothing</body></html>", cal, rel, check=False) == 2
        past_only = _page((2025, [("December", "9-10*")]))
        assert _run(sync, past_only, cal, rel, check=False) == 2  # 앞으로 올 회의가 없다
        assert cal.read_text(encoding="utf-8") == CALENDAR
        assert rel.read_text(encoding="utf-8") == RELEASES

    def test_broken_file_shape_is_two(self, tmp_path: Path) -> None:
        sync = _sync()
        no_block = RELEASES.replace("  fomc:\n", "  fomc_old:\n")
        cal, rel = _files(tmp_path, releases=no_block)
        assert _run(sync, MOVED, cal, rel, check=False) == 2
        assert rel.read_text(encoding="utf-8") == no_block
        assert cal.read_text(encoding="utf-8") == CALENDAR, "한쪽만 고치지 않는다"
        # 달력에 결정 시각(뉴욕)이 없으면 UTC 를 못 적는다 — 지어내지 않고 2.
        other = tmp_path / "no_time"
        other.mkdir()
        cal2, rel2 = _files(other, CALENDAR.replace('  time: "14:00"\n', ""))
        assert _run(sync, MOVED, cal2, rel2, check=False) == 2
        assert rel2.read_text(encoding="utf-8") == RELEASES

    def test_fetch_failure_is_two(self, monkeypatch: pytest.MonkeyPatch) -> None:
        sync = _sync()

        def boom() -> str:
            raise httpx.ConnectError("no route")

        monkeypatch.setattr(sync, "fetch_page", boom)
        assert sync.main(["--check"]) == 2

    def test_save_page_writes_body_or_reason(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        sync = _sync()
        target = tmp_path / "snap" / "fomc_page.html"
        monkeypatch.setattr(sync, "fetch_page", lambda: MOVED)
        assert sync.main(["--save-page", str(target)]) == 0
        assert target.read_text(encoding="utf-8") == MOVED
        assert not target.with_suffix(".err").exists()

        def boom() -> str:
            raise httpx.ReadTimeout("slow")

        monkeypatch.setattr(sync, "fetch_page", boom)
        assert sync.main(["--save-page", str(target)]) == 2
        assert not target.exists(), "못 받았으면 옛 본문을 남기지 않는다"
        assert target.with_suffix(".err").read_text(encoding="utf-8").strip() == "ReadTimeout"

    def test_user_agent_is_generic(self) -> None:
        sync = _sync()
        assert "UpAndDown" not in sync.USER_AGENT and "@" not in sync.USER_AGENT


# ── 5. 점검 줄 — 맞음 · 다름 ⚠️ · 못 봄 ⚠️ ─────────────────────────────────


def _at(text: str) -> datetime:
    return datetime.fromisoformat(text)


GOOD_RELEASES = (
    _at("2026-10-28T18:00:00+00:00"),
    _at("2026-12-09T19:00:00+00:00"),
    _at("2027-03-17T18:00:00+00:00"),
    _at("2027-10-27T18:00:00+00:00"),
    _at("2027-11-17T19:00:00+00:00"),
)
OLD_RELEASES = (*GOOD_RELEASES[:-1], _at("2027-12-08T19:00:00+00:00"))
GOOD_DAYS = (date(2026, 10, 28), date(2026, 12, 9), date(2027, 3, 17), date(2027, 10, 27))
GOOD_CAL = Fomc("FOMC", "", None, (*GOOD_DAYS, date(2027, 11, 17)), H14)
OLD_CAL = Fomc("FOMC", "", None, (*GOOD_DAYS, date(2027, 12, 8)), H14)


def _schedule(
    fomc: tuple[datetime, ...], horizon: str = "2027-12-04T13:30:00+00:00"
) -> ReleaseSchedule:
    return ReleaseSchedule(
        since=_at("2021-01-01T00:00:00+00:00"),
        horizon=_at(horizon),
        times={"cpi": (_at("2026-12-10T13:30:00+00:00"),), "fomc": fomc},
    )


def _row(
    schedule: ReleaseSchedule, cal: Fomc | None, page: PageFetch, declared: bool = True
) -> Row:
    return releases_row(schedule, NOW, declared=declared, fomc=cal, page=page)


class TestCheckRow:
    def test_all_three_agree_is_ok(self) -> None:
        row = _row(_schedule(GOOD_RELEASES), GOOD_CAL, PageFetch(text=MOVED))
        assert row.status == "ok"
        assert "앞으로 FOMC 4 회 달력 = 일정" in row.value and "연준 표와 같음" in row.value
        assert "⚠️" not in row.value

    def test_calendar_vs_releases_mismatch_warns(self) -> None:
        """(가) 파일만 읽는 맞대기 — 페이지 없이도 어긋남을 잡는다."""
        row = _row(_schedule(OLD_RELEASES), GOOD_CAL, PageFetch(text=MOVED))
        assert row.status == "warn"
        assert (
            "⚠️ 달력 ↔ 일정 다름(일정에만 2027-12-08 19:00 · 달력에만 2027-11-17 19:00)" in row.value
        )
        assert "일정: 일정에만 2027-12-08 19:00 · 표에만 2027-11-17 19:00" in row.value

    def test_both_files_stale_vs_page_warns(self) -> None:
        """(나) 두 파일이 서로 같아도 연준 표와 다르면 ⚠️."""
        row = _row(_schedule(OLD_RELEASES), OLD_CAL, PageFetch(text=MOVED))
        assert row.status == "warn"
        assert "달력 = 일정" in row.value and "⚠️ 연준 표와 다름" in row.value
        assert "달력: 달력에만 2027-12-08 19:00 · 표에만 2027-11-17 19:00" in row.value

    @pytest.mark.parametrize(
        ("page", "why"),
        [
            (PageFetch(error="ConnectTimeout"), "받기 실패 ConnectTimeout"),
            (PageFetch(), "이 스냅샷에 없음"),
            (PageFetch(text="<html>nothing</html>"), "페이지에서 회의를 못 읽음"),
        ],
    )
    def test_unseen_page_is_a_warning_not_silence(self, page: PageFetch, why: str) -> None:
        row = _row(_schedule(GOOD_RELEASES), GOOD_CAL, page)
        assert row.status == "warn"
        assert "⚠️ 연준 표 못 봄" in row.value and why in row.value
        assert "달력 = 일정" in row.value, "파일끼리 맞대기는 페이지 없이도 돈다"

    def test_horizon_and_declaration_rules_stay(self) -> None:
        past = _schedule(GOOD_RELEASES, horizon="2026-12-01T00:00:00+00:00")
        assert _row(past, GOOD_CAL, PageFetch(text=MOVED)).status == "bad"
        assert (
            _row(_schedule(GOOD_RELEASES), GOOD_CAL, PageFetch(), declared=False).status == "info"
        )
        assert (
            releases_row(None, NOW, declared=True, fomc=GOOD_CAL, page=PageFetch()).status == "bad"
        )

    def test_unreadable_calendar_is_unseen(self) -> None:
        text, off = fomc_agreement(GOOD_RELEASES, None, PageFetch(text=MOVED), NOW)
        assert off and "못 봄" in text
        no_time = Fomc("FOMC", "", None, GOOD_CAL.dates, None)
        assert fomc_agreement(GOOD_RELEASES, no_time, PageFetch(text=MOVED), NOW)[1]
        assert fomc_agreement(None, GOOD_CAL, PageFetch(text=MOVED), NOW)[1]

    def test_deterministic_same_inputs_same_row(self) -> None:
        args = (_schedule(OLD_RELEASES), GOOD_CAL, PageFetch(text=MOVED))
        assert _row(*args) == _row(*args)


# ── 6. 스냅샷 — 끌어오기 단계가 둔 페이지를 읽는다 ─────────────────────────


def test_snapshot_reads_page_reason_or_nothing(tmp_path: Path) -> None:
    got = tmp_path / "got"
    got.mkdir()
    (got / "fomc_page.html").write_text(MOVED, encoding="utf-8")
    assert load_snapshot(got).fomc_page == PageFetch(text=MOVED)
    failed = tmp_path / "failed"
    failed.mkdir()
    (failed / "fomc_page.err").write_text("HTTPStatusError 503\n", encoding="utf-8")
    assert load_snapshot(failed).fomc_page == PageFetch(error="HTTPStatusError 503")
    old = tmp_path / "old"
    old.mkdir()
    assert load_snapshot(old).fomc_page == PageFetch()
