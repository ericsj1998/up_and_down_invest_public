"""그림자 판 시작 검사 (T1180) — 하나라도 어긋나면 그림자를 띄우지 않는다.

사용: `python scripts/ops/shadow_guard.py [그림자 env 파일]` (기본 `.env.shadow`).
종료 코드 0 = 통과.

보는 것(값은 안 찍는다 · 이름만):
- 그림자 env 파일과 지금 셸 환경 **둘 다**에 거래소 · 알림 · 거시 자료 키 이름이 없다
- `APP_ENV=dev` · `SHADOW_MODE=1` · 실주문 스위치 꺼짐 · `UPDOWN_MARKETS=GATE`
- DB 이름에 `shadow` · Redis 번호가 0 · 1(로컬 api · 데모)이 아님
- 산출물 · 펀드 · 상태 파일 경로가 `logs_shadow/` 아래 · 상태 파일이 있다

🔴 이중 잠금의 한 층이다. 프로세스 안의 층은 `Settings._shadow_never_holds_order_keys` ·
`execution/gateway.shadow_adapter`(쓰기 거부 클라이언트) · 관찰 전용 판이다. 이 검사는
설정 밖 환경변수(테스트넷 키 등)와 경로 · DB 섞임을 본다.
"""

import os
import re
import sys
from pathlib import Path

FORBIDDEN_NAMES = (
    "GATE_API_KEY",
    "GATE_API_SECRET",
    "GATE_TESTNET_API_KEY",
    "GATE_TESTNET_API_SECRET",
    "BINANCE_API_KEY",
    "BINANCE_API_SECRET",
    "BINANCE_TESTNET_API_KEY",
    "BINANCE_TESTNET_API_SECRET",
    "UPBIT_ACCESS_KEY",
    "UPBIT_SECRET_KEY",
    "TOSS_CLIENT_ID",
    "TOSS_CLIENT_SECRET",
    "TOSS_CERT_PATH",
    "TOSS_CERT_KEY_PATH",
    "TOSS_MARKETDATA_CLIENT_ID",
    "TOSS_MARKETDATA_CLIENT_SECRET",
    "TOSS_PROXY_URL",
    "TOSS_PROXY_TOKEN",
    "FRED_API_KEY",
    "FINNHUB_API_KEY",
    "DART_API_KEY",
    "SMTP_HOST",
    "SMTP_USER",
    "SMTP_PASSWORD",
    "NOTIFY_FROM_EMAIL",
    "REPORT_TO",
)
"""그림자에 있으면 안 되는 이름 — 주문 키 · 서버와 한도를 나눠 먹는 자료 키 · 알림 경로."""

ON = {"1", "true", "yes", "on"}


def read_env_file(path: Path) -> dict[str, str]:
    """`KEY=VALUE` 줄을 읽는다(따옴표 벗김 · 주석 무시). 값은 이 프로세스 안에서만 쓴다."""
    found: dict[str, str] = {}
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        name, value = line.split("=", 1)
        found[name.strip().removeprefix("export ").strip()] = value.strip().strip("'\"")
    return found


def problems(env_file: dict[str, str], shell: dict[str, str], repo: Path) -> list[str]:
    """어긋난 것들 — 비면 통과.

    Args:
        env_file: 그림자 env 파일의 이름 → 값.
        shell: 지금 셸 환경(그림자 프로세스가 물려받는다).
        repo: 저장소(또는 워크트리) 루트.

    Returns:
        사람이 읽는 까닭 목록(값은 안 담는다).
    """
    out: list[str] = []
    merged = {**shell, **env_file}
    for name in FORBIDDEN_NAMES:
        if env_file.get(name, "").strip():
            out.append(f"그림자 env 파일에 {name} 가 있다")
        if shell.get(name, "").strip():
            out.append(f"지금 셸 환경에 {name} 가 있다(그림자가 물려받는다)")
    if merged.get("APP_ENV", "").lower() != "dev":
        out.append("APP_ENV 가 dev 가 아니다")
    if merged.get("SHADOW_MODE", "").lower() not in ON:
        out.append("SHADOW_MODE=1 이 아니다")
    for name in ("LIVE_ORDERS", "STOCK_LIVE_ORDERS"):
        if merged.get(name, "").lower() in ON:
            out.append(f"{name} 가 켜져 있다")
    if merged.get("UPDOWN_MARKETS", "").upper() != "GATE":
        out.append("UPDOWN_MARKETS 가 GATE 가 아니다(토스 · 바이낸스 주문 경로를 열지 않는다)")
    if merged.get("AUTO_LIVE", "1") == "0":
        out.append("AUTO_LIVE=0 — 그림자 판이 안 뜬다")
    db = merged.get("DATABASE_URL", "")
    if "shadow" not in db.rsplit("/", 1)[-1]:
        out.append("DATABASE_URL 의 DB 이름에 shadow 가 없다(로컬 · 실계좌 DB 와 섞인다)")
    match = re.search(r"/(\d+)$", merged.get("REDIS_URL", ""))
    if match is None or match.group(1) in ("0", "1"):
        out.append("REDIS_URL 번호가 0 · 1 이거나 없다(로컬 api · 데모의 거래 리더 락과 섞인다)")
    shadow_root = (repo / "logs_shadow").resolve()
    for name in ("UPDOWN_LOGS_DIR", "FUNDS_ROOT", "SHADOW_STATE_PATH"):
        value = merged.get(name, "")
        if not value:
            out.append(f"{name} 가 없다")
            continue
        path = (repo / value).resolve() if not Path(value).is_absolute() else Path(value).resolve()
        if shadow_root not in (path, *path.parents):
            out.append(f"{name} 가 logs_shadow/ 아래가 아니다")
    state = merged.get("SHADOW_STATE_PATH", "")
    if state and not (repo / state if not Path(state).is_absolute() else Path(state)).is_file():
        out.append("SHADOW_STATE_PATH 파일이 없다 — shadow_seed.py 를 먼저 돌린다")
    return out


def main(argv: list[str]) -> int:
    """검사하고 결과를 찍는다."""
    repo = Path(__file__).resolve().parents[2]
    env_path = Path(argv[1]) if len(argv) > 1 else repo / ".env.shadow"
    if not env_path.is_file():
        print(f"⛔ 그림자 env 파일이 없다: {env_path} — scripts/ops/shadow_db.sh 가 만든다")
        return 2
    found = problems(read_env_file(env_path), dict(os.environ), repo)
    if found:
        print("⛔ 그림자 시작 검사 실패 — 띄우지 않는다:")
        for item in found:
            print(f"  - {item}")
        return 1
    print("✅ 그림자 시작 검사 통과(키 없음 · 실주문 꺼짐 · 자기 DB · 자기 Redis · logs_shadow/)")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
