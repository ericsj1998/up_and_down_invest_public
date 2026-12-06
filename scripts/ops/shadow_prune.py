"""그림자 판(T1180) 산출물 보관 — 끝난 실행의 사건 줄을 누르고 묵은 실행을 줄인다.

사용: `python scripts/ops/shadow_prune.py [logs_shadow 경로]` — `shadow_down.sh` 가 끈 뒤 부른다.

하는 일(`logs_shadow/runs/<UTC 시각>/` 마다):
1. 끝난 실행의 `api.jsonl` → `api.jsonl.xz`(원본은 지움). 보고(`shadow_report.py`)는 둘 다 읽는다.
2. `SHADOW_KEEP_DAYS` 일(기본 14)보다 묵은 실행 폴더는 `report.md` · `commit.txt` 만 남긴다.

값의 근거:
- 누르기(`SHADOW_XZ=0` 이면 끔) — 측정: 12-04 ~ 05 실행 넷의 `api.jsonl` 은 시간당 약 2.5 ~ 3.2 MB
  (2 시간 45 분에 6.8 MB · 판 57). `shadow_up.sh` 는 실행마다 쌓기만 해서 그대로 두면 하루
  실행 하나에 약 70 MB 씩 는다(2026-12-07 디스크가 찬 날 정함). 같은 네 실행을 xz 로 눌러 보면
  6.82 → 0.26 MB · 5.37 → 0.21 MB · 1.89 → 0.08 MB · 1.17 → 0.04 MB(약 25 분의 1 · 측정).
- 14 일 — 측정이 아니라 추론이다: 실계좌 스냅샷(`make live-check`)의 창이 7 일이라 그보다 묵은
  그림자 실행은 다시 맞댈 실계좌 사건이 없다. 그 두 배를 둔다(배포 뒤 한 주 동안 "그때 그림자는
  뭐라 했나" 를 사건 줄까지 되짚을 수 있게). 판정(보고)과 어느 코드였는지(커밋)는 계속 남긴다.

⛔ 돌고 있는 실행(`logs_shadow/pid` 가 살아 있고 `current` 가 가리키는 폴더)은 건드리지 않는다.
"""

import lzma
import os
import shutil
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

KEEP_DAYS_DEFAULT = 14
"""묵은 실행을 줄이는 나이(일) — 근거는 모듈 머리말(추론 · 측정 아님)."""
KEEP_FILES = ("report.md", "commit.txt")
"""묵은 실행에 남기는 것 — 판정과 어느 코드였는지."""
EVENTS_FILE = "api.jsonl"
STAMP = "%Y%m%dT%H%M%SZ"
"""실행 폴더 이름 꼴(`shadow_up.sh` 의 `date -u`)."""
OFF = {"0", "false", "no", "off"}


def run_started(folder: Path) -> datetime:
    """실행 폴더의 시작 시각 — 이름에서(이름이 다른 꼴이면 폴더 수정 시각)."""
    try:
        return datetime.strptime(folder.name, STAMP).replace(tzinfo=UTC)
    except ValueError:
        return datetime.fromtimestamp(folder.stat().st_mtime, tz=UTC)


def running_folder(root: Path) -> Path | None:
    """지금 돌고 있는 실행 폴더 — pid 파일의 프로세스가 살아 있을 때만."""
    pid_file = root / "pid"
    if not pid_file.is_file():
        return None
    try:
        os.kill(int(pid_file.read_text(encoding="utf-8").strip()), 0)
    except (ValueError, ProcessLookupError):
        return None
    except PermissionError:
        pass  # 살아 있다(남의 프로세스) — 안전한 쪽으로 "돈다" 고 본다
    current = root / "current"
    return current.resolve() if current.exists() else None


def pack(folder: Path) -> int:
    """사건 줄을 xz 로 누른다 — 줄인 바이트 수(이미 눌렸거나 없으면 0)."""
    plain = folder / EVENTS_FILE
    if not plain.is_file():
        return 0
    packed = folder / f"{EVENTS_FILE}.xz"
    partial = folder / f"{EVENTS_FILE}.xz.part"
    with plain.open("rb") as source, lzma.open(partial, "wb") as target:
        shutil.copyfileobj(source, target, 1 << 20)
    partial.replace(packed)  # 다 쓴 뒤에만 이름을 바꾼다 — 중간에 죽어도 원본이 남는다
    saved = plain.stat().st_size - packed.stat().st_size
    plain.unlink()
    return saved


def thin(folder: Path) -> int:
    """묵은 실행 폴더에서 `KEEP_FILES` 밖을 지운다 — 지운 바이트 수."""
    freed = 0
    for item in folder.iterdir():
        if item.name in KEEP_FILES:
            continue
        if item.is_dir() and not item.is_symlink():
            freed += sum(f.stat().st_size for f in item.rglob("*") if f.is_file())
            shutil.rmtree(item)
        else:
            freed += item.lstat().st_size
            item.unlink()
    return freed


def prune(root: Path, *, now: datetime, keep_days: int, xz: bool) -> dict[str, int]:
    """실행 폴더들을 보관 규칙대로 정리한다.

    Args:
        root: `logs_shadow` 뿌리.
        now: 지금(UTC) — 시험이 넣는다.
        keep_days: 이보다 묵은 실행은 `KEEP_FILES` 만 남긴다.
        xz: 끝난 실행의 사건 줄을 누르나.

    Returns:
        `{packed, thinned, saved_bytes}`.
    """
    out = {"packed": 0, "thinned": 0, "saved_bytes": 0}
    runs = root / "runs"
    if not runs.is_dir():
        return out
    live = running_folder(root)
    for folder in sorted(p for p in runs.iterdir() if p.is_dir()):
        if live is not None and folder.resolve() == live:
            continue
        if now - run_started(folder) > timedelta(days=keep_days):
            freed = thin(folder)
            if freed:
                out["thinned"] += 1
                out["saved_bytes"] += freed
            continue
        if xz:
            saved = pack(folder)
            if saved:
                out["packed"] += 1
                out["saved_bytes"] += saved
    return out


def main(argv: list[str]) -> int:
    """정리하고 한 줄로 알린다."""
    root = Path(argv[1]) if len(argv) > 1 else Path(__file__).resolve().parents[2] / "logs_shadow"
    keep_days = int(os.environ.get("SHADOW_KEEP_DAYS", str(KEEP_DAYS_DEFAULT)))
    xz = os.environ.get("SHADOW_XZ", "1").strip().lower() not in OFF
    done = prune(root, now=datetime.now(UTC), keep_days=keep_days, xz=xz)
    print(
        f"그림자 산출물 보관 — 누름 {done['packed']} · 줄임({keep_days} 일 넘음) "
        f"{done['thinned']} · 비운 {done['saved_bytes'] / 1e6:.1f} MB"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
