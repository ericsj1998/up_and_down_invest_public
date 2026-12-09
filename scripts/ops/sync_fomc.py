"""연준 회의 일정 페이지 → 화면 달력 + 매매 문 재료 (T276 · T1281).

    uv run python scripts/ops/sync_fomc.py                # 다르면 두 파일을 고친다
    uv run python scripts/ops/sync_fomc.py --check        # 고치지 않고 다르면 종료 1
    uv run python scripts/ops/sync_fomc.py --save-page P  # 페이지만 받아 둔다(live-check)

연준은 일정을 API 로 주지 않는다(FRED 101 은 자료 갱신일이라 매일 한 줄). 그래서 페이지를 긁되
**앱이 페이지에 기대지 않는다** — 앱은 파일만 읽고, 이 배치가 파일을 채운다. 파일에 값이 있으니
무엇을 보여 주는지 항상 눈으로 확인된다.

맞추는 파일 둘 — **한 출처(이 페이지)에서** 같이 맞춘다(T1281). 화면 달력만 고쳐지고 매매 문
재료는 옛 날짜로 남았던 일이 있다(T1279 · 2027-12-08 → 11-17).

- 화면 달력 `config/calendar.yml` `fomc.dates` — 올해와 그 뒤 연도의 결정일.
  지난해는 뺀다(달력은 앞을 본다).
- 매매 문 재료 `config/market_releases.yml` `events.fomc` — 결정 발표 시각(UTC).
  시각 = 결정일 + 달력의 `fomc.time`(뉴욕 현지)을 tz DB 로 바꾼 것(`fomc.decision_times` ·
  서머타임을 손으로 세지 않는다 · 실계좌 점검이 맞댈 때도 같은 함수).
  🔴 **지금보다 앞선 줄은 한 글자도 안 건드린다** — 지난 기록은 연구가 읽는다. 앞으로 올
  줄만 페이지 값으로 다시 쓴다. `since` · `horizon` · 다른 발표(CPI · 고용) 줄 · 주석 · 꼴은
  그대로다(통째로 다시 쓰지 않는다). `horizon` 은 "모든 종류가 다 적힌 끝" 이라 FOMC 만으로
  늘리지 않는다.

🔴 페이지에서 회의를 하나도 못 읽으면 "일정 없음" 이 아니라 **실패(종료 2)** 다. 구조가 바뀐
것이지 회의가 없어진 것이 아니다(규칙 #8). 앞으로 올 회의가 하나도 없을 때도 같다.

⛔ 서버 파일은 안 바꾼다 — 고친 파일은 커밋 → 다음 배포로만 서버에 간다(T1281 §2-3).
"""

from __future__ import annotations

import argparse
import re
import sys
from collections.abc import Iterable, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, cast

import httpx
import yaml

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))

from updown.marketdata.calendar.config import load_calendar_config  # noqa: E402
from updown.marketdata.calendar.fomc import decision_times, parse_fomc_page  # noqa: E402

PAGE = "https://www.federalreserve.gov/monetarypolicy/fomccalendars.htm"
CONFIG = ROOT / "config" / "calendar.yml"
RELEASES = ROOT / "config" / "market_releases.yml"
USER_AGENT = "Mozilla/5.0 (compatible; calendar-sync/1.0)"
"""일반 이름만 보낸다 — 사람 · 메일 · 프로젝트 이름을 싣지 않는다(T1281)."""
_DATES_BLOCK = re.compile(
    r"(?P<head>^  dates:\n)(?P<rows>(?:    - \d{4}-\d{2}-\d{2}\n)+)",
    re.MULTILINE,
)
_RELEASES_FOMC = re.compile(
    r'(?P<head>^  fomc:\n)(?P<rows>(?:    - "[^"\n]*"(?:\n|\Z))+)',
    re.MULTILINE,
)
_RELEASE_ROW = re.compile(r'^    - "(?P<at>[^"\n]*)"')


def fetch_page() -> str:
    """페이지 원문을 받는다.

    Returns:
        HTML.

    Raises:
        httpx.HTTPError: 못 받았다 — 조용히 빈 문자열로 만들지 않는다.
    """
    headers = {"User-Agent": USER_AGENT}
    with httpx.Client(timeout=20.0, headers=headers, follow_redirects=True) as http:
        response = http.get(PAGE)
        response.raise_for_status()
        return response.text


def _why(exc: httpx.HTTPError) -> str:
    """못 받은 까닭 한 줄 — 예외 이름(+ HTTP 상태). 주소 · 머리는 싣지 않는다."""
    if isinstance(exc, httpx.HTTPStatusError):
        return f"{type(exc).__name__} {exc.response.status_code}"
    return type(exc).__name__


def save_page(path: Path) -> int:
    """페이지만 받아 둔다 — live-check **끌어오기 단계**용(T1281). 판정은 보고서 단계가 한다.

    Args:
        path: 받은 본문을 둘 곳(스냅샷 폴더의 `fomc_page.html`).

    Returns:
        0 받음(`path` 에 본문 · 옆 `.err` 는 지움) · 2 못 받음(`path` 는 지우고 옆 `.err` 에
        까닭 한 줄 — 보고서가 "못 봄" 으로 적는다 · 규칙 #8).
    """
    err = path.with_suffix(".err")
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        html = fetch_page()
    except httpx.HTTPError as exc:
        path.unlink(missing_ok=True)
        err.write_text(_why(exc) + "\n", encoding="utf-8")
        print(f"⚠️ 연준 페이지를 못 받았다: {_why(exc)} — 점검 보고서가 '못 봄' 으로 적는다")
        return 2
    path.write_text(html, encoding="utf-8")
    err.unlink(missing_ok=True)
    print(f"연준 페이지 → {path.name} ({len(html):,} 자)")
    return 0


def rewrite(text: str, dates: list[str]) -> str:
    """설정 본문에서 `fomc.dates` 목록만 바꾼다 — 주석·다른 절은 그대로.

    Args:
        text: `calendar.yml` 본문.
        dates: ISO 날짜들(정렬돼 있어야 한다).

    Returns:
        새 본문.

    Raises:
        ValueError: `dates:` 블록을 못 찾았다 — 파일 모양이 바뀌었으면 사람이 본다.
    """
    rows = "".join(f"    - {d}\n" for d in dates)
    new, count = _DATES_BLOCK.subn(lambda m: m.group("head") + rows, text, count=1)
    if count != 1:
        raise ValueError("calendar.yml 에서 fomc.dates 블록을 못 찾았다")
    return new


def _release_rows(text: str) -> tuple[re.Match[str], list[tuple[str, datetime]]]:
    """`events.fomc` 블록과 그 줄들(원문 · 시각).

    Raises:
        ValueError: 블록이 없거나 둘 이상 · 시각이 ISO 가 아니거나 시간대가 없다.
    """
    found = list(_RELEASES_FOMC.finditer(text))
    if len(found) != 1:
        raise ValueError(f"events.fomc 블록이 {len(found)}개다(1개여야)")
    block = found[0]
    rows: list[tuple[str, datetime]] = []
    for line in block.group("rows").splitlines(keepends=True):
        hit = _RELEASE_ROW.match(line)
        if hit is None:  # 블록 꼴이 정규식과 같아 오지 않는다 — 와도 조용히 안 넘긴다
            raise ValueError(f"fomc 줄 꼴이 다르다: {line!r}")
        at = datetime.fromisoformat(hit.group("at"))
        if at.tzinfo is None:
            raise ValueError(f"fomc 줄에 시간대가 없다: {line!r}")
        rows.append((line, at))
    return block, rows


def future_release_times(text: str, now: datetime) -> list[datetime]:
    """매매 문 재료의 앞으로 올 FOMC 시각(UTC · 오름차순 · 중복 없음).

    Args:
        text: `market_releases.yml` 본문.
        now: 이 시각 이상만.

    Returns:
        시각들.

    Raises:
        ValueError: 블록 꼴이 틀렸다(`_release_rows`).
    """
    _, rows = _release_rows(text)
    return sorted({at for _, at in rows if at >= now})


def rewrite_releases(text: str, future: Sequence[datetime], now: datetime) -> str:
    """매매 문 재료에서 **앞으로 올** FOMC 줄만 바꾼다.

    지금보다 앞선 줄은 원문 그대로(글자 하나 안 바꿈) 두고 그 뒤에 `future` 를 같은 꼴
    (`    - "<UTC ISO>"`)로 잇는다. 블록 밖(머리 주석 · since · horizon · 다른 발표)은
    손대지 않는다.

    Args:
        text: `market_releases.yml` 본문.
        future: 앞으로 올 결정 시각(UTC · 모두 `now` 이상).
        now: 지난 줄과 앞으로 올 줄을 가르는 시각.

    Returns:
        새 본문.

    Raises:
        ValueError: 블록을 못 찾았거나 · 고친 뒤 YAML 로 다시 읽어 보니 블록 밖 값이나 지난
            줄이 달라졌다 — 파일 모양이 바뀐 것이니 사람이 본다.
    """
    if any(at < now for at in future):
        raise ValueError("앞으로 올 시각에 지난 시각이 섞였다")
    block, rows = _release_rows(text)
    kept = [line if line.endswith("\n") else line + "\n" for line, at in rows if at < now]
    fresh = [f'    - "{at.astimezone(UTC).isoformat()}"\n' for at in sorted(set(future))]
    new = text[: block.start("rows")] + "".join(kept) + "".join(fresh) + text[block.end("rows") :]
    _verify(text, new, now, len(rows))
    return new


def _verify(old_text: str, new_text: str, now: datetime, rows_seen: int) -> None:
    """고친 본문을 YAML 로 다시 읽어 바뀐 곳이 앞으로 올 FOMC 뿐인지 본다.

    Raises:
        ValueError: 블록이 FOMC 목록 전체가 아니었거나(정규식이 일부만 잡음) · 블록 밖 값이
            달라졌거나 · 지난 FOMC 값이 달라졌다.
    """
    old = cast("dict[str, Any]", yaml.safe_load(old_text))
    new = cast("dict[str, Any]", yaml.safe_load(new_text))
    old_events = cast("dict[str, list[object]]", old.get("events") or {})
    new_events = cast("dict[str, list[object]]", new.get("events") or {})
    if len(old_events.get("fomc") or []) != rows_seen:
        raise ValueError("events.fomc 블록이 목록 전체가 아니다 — 파일 꼴이 바뀌었다")
    if {k: v for k, v in old.items() if k != "events"} != {
        k: v for k, v in new.items() if k != "events"
    }:
        raise ValueError("고친 뒤 since · horizon 등 블록 밖 값이 달라졌다")
    if {k: v for k, v in old_events.items() if k != "fomc"} != {
        k: v for k, v in new_events.items() if k != "fomc"
    }:
        raise ValueError("고친 뒤 다른 발표(CPI · 고용) 줄이 달라졌다")

    def past(items: list[object]) -> list[str]:
        return [str(x) for x in items if datetime.fromisoformat(str(x)) < now]

    if past(old_events["fomc"]) != past(new_events.get("fomc") or []):
        raise ValueError("고친 뒤 지난 FOMC 줄이 달라졌다")


def _fmt(at: datetime) -> str:
    return f"{at.astimezone(UTC):%Y-%m-%d %H:%M}"


def _show(items: Iterable[object]) -> list[str]:
    return [_fmt(x) if isinstance(x, datetime) else str(x) for x in items]


def _diff_line(name: str, current: Sequence[object], wanted: Sequence[object]) -> str:
    gone = sorted(set(current) - set(wanted), key=str)
    new = sorted(set(wanted) - set(current), key=str)
    bits = [f"빠짐 {_show(gone)}" if gone else "", f"새로 {_show(new)}" if new else ""]
    return f"차이 {name} — " + " ".join(b for b in bits if b)


def sync(
    html: str,
    now: datetime,
    *,
    calendar_path: Path,
    releases_path: Path,
    check: bool,
) -> int:
    """받은 페이지로 두 파일을 맞댄다(다르면 고친다).

    Args:
        html: 연준 일정 페이지 원문.
        now: 지금(UTC) — 올해 · 앞으로 올 회의를 가른다.
        calendar_path: 화면 달력 설정.
        releases_path: 매매 문 재료.
        check: True 면 고치지 않는다.

    Returns:
        0 같거나 고침 · 1 `check` 에서 다름 · 2 맞출 수 없음(회의를 못 읽음 · 앞으로 올
        회의가 없음 · 설정을 못 읽음 · 파일 꼴이 틀림). 2 면 두 파일 다 안 고친다.
    """
    meetings = parse_fomc_page(html)
    if not meetings:
        print("🔴 페이지에서 회의를 하나도 못 읽었다 — 구조가 바뀌었다.")
        print("   파서(marketdata/calendar/fomc.py)와 픽스처를 본다.")
        return 2
    try:
        cfg = load_calendar_config(calendar_path)
        cal_text = calendar_path.read_text(encoding="utf-8")
        rel_text = releases_path.read_text(encoding="utf-8")
    except (OSError, ValueError) as exc:
        print(f"🔴 설정을 못 읽었다: {exc}")
        return 2
    local = cfg.fomc.local_time
    if local is None:
        print("🔴 calendar.yml fomc.time 이 없다 — 결정 시각(뉴욕)을 모르면 UTC 를 못 적는다")
        return 2

    this_year = now.year
    cal_wanted = sorted({m.decides.isoformat() for m in meetings if m.decides.year >= this_year})
    cal_now = [d.isoformat() for d in cfg.fomc.dates]
    rel_wanted = decision_times((m.decides for m in meetings), local, now)
    if not rel_wanted:
        print("🔴 페이지에 앞으로 올 회의가 없다 — 구조가 바뀌었거나 덜 받았다(안 고친다)")
        return 2
    try:
        rel_now = future_release_times(rel_text, now)
        new_cal = rewrite(cal_text, cal_wanted)
        new_rel = rewrite_releases(rel_text, rel_wanted, now)
    except ValueError as exc:
        print(f"🔴 파일 꼴이 틀렸다: {exc}")
        return 2

    print(
        f"페이지: {len(meetings)}회 읽음 · {this_year}년 이후 {len(cal_wanted)}회 · "
        f"앞으로 {len(rel_wanted)}회(결정 {local:%H:%M} 뉴욕)"
    )
    cal_same = cal_wanted == cal_now
    rel_same = rel_wanted == rel_now
    if cal_same and rel_same:
        print("✅ calendar.yml · market_releases.yml(앞으로 올 FOMC) 모두 연준 표와 같다")
        return 0
    if not cal_same:
        print(_diff_line("calendar.yml fomc.dates", cal_now, cal_wanted))
    if not rel_same:
        print(_diff_line("market_releases.yml events.fomc(UTC · 앞으로)", rel_now, rel_wanted))
    if check:
        return 1
    if not cal_same:
        calendar_path.write_text(new_cal, encoding="utf-8")
        print(f"✍️  calendar.yml fomc.dates 를 {len(cal_wanted)}개로 고쳤다")
    if not rel_same:
        releases_path.write_text(new_rel, encoding="utf-8")
        print(
            f"✍️  market_releases.yml 앞으로 올 FOMC 를 {len(rel_wanted)}개로 고쳤다"
            "(지난 줄 그대로 · 서버에는 배포로만)"
        )
    return 0


def main(argv: list[str] | None = None) -> int:
    """페이지 → 두 파일.

    Args:
        argv: 명령행. None 이면 `sys.argv`.

    Returns:
        0 같거나 고침 · 1 `--check` 에서 다름 · 2 페이지를 못 읽음 · 맞출 수 없음.
    """
    parser = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    parser.add_argument("--check", action="store_true", help="고치지 않는다. 다르면 종료 1")
    parser.add_argument(
        "--save-page",
        type=Path,
        metavar="PATH",
        help="페이지만 받아 PATH 에 둔다(맞대지 않음 · 못 받으면 옆 .err · 종료 2)",
    )
    args = parser.parse_args(argv)
    if args.save_page is not None:
        return save_page(Path(args.save_page))

    try:
        html = fetch_page()
    except httpx.HTTPError as exc:
        print(f"🔴 연준 페이지를 못 받았다: {_why(exc)}")
        return 2
    return sync(
        html,
        datetime.now(UTC),
        calendar_path=CONFIG,
        releases_path=RELEASES,
        check=bool(args.check),
    )


if __name__ == "__main__":
    raise SystemExit(main())
