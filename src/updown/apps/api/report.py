"""이메일 성과 리포트 API (T35) — 미리보기와 수동 발송.

🔴 **보내기 전에 본다.** 외부로 나가는 평문이라 `preview` 가 먼저고, `send` 는 화면이
확인 단계를 거친 뒤 부른다. 수신자를 안 주면 `.env` 의 기본 수신자다.

⚠️ 권한: 지금은 누구나 부를 수 있다. [T37](../../../../docs/planning/tasks/T37_roles_and_admin.md)
이 서면 **운용자 이상**으로 좁힌다 — 그 전까지는 로컬 전용 전제다.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from time import monotonic
from typing import Annotated, Any, cast
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Body, HTTPException, Request
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from updown.common.config import Settings
from updown.common.db.session import create_engine, create_session_factory
from updown.common.logging.setup import get_logger
from updown.orchestration.report import dashboard as dash
from updown.orchestration.report import equity
from updown.orchestration.report.compose import (
    build_console,
    build_run,
    build_run_rows,
    fund_labels_by_run,
)
from updown.orchestration.report.daily import (
    _capital_rows,  # pyright: ignore[reportPrivateUsage] — 자본금 입출금 같은 길
    _exchange_rows,  # pyright: ignore[reportPrivateUsage]
    _fund_rows,  # pyright: ignore[reportPrivateUsage] — 미리보기=발송 같은 길 (T35)
    _market_slices,  # pyright: ignore[reportPrivateUsage]
    build_performance,
    load_wallet,
    mail_settings_of,
    send_report,
    window_for,
)
from updown.orchestration.report.funds import load_fund_snapshots
from updown.orchestration.report.html import AccountSummary
from updown.orchestration.report.lite import brief_payload, lite_payload, recent_payload
from updown.orchestration.report.performance import (
    Performance,
    Window,
    book_kind,
    book_order_id,
    load_closed_trades,
    render_funds,
    render_market_breakdown,
    render_text,
    summarize_account_book,
)

router = APIRouter(prefix="/report", tags=["report"])

KST = ZoneInfo("Asia/Seoul")
"""표시·발송 시각의 기준 — 저장은 UTC 다 (절대 규칙 #7)."""

_logger = get_logger("apps.api.report")


def _when(window: Window) -> str:
    """헤더 시각 문자열 — 지금(KST) · 구간 길이. 표시만 KST (규칙 #7)."""
    kst = datetime.now(UTC) + timedelta(hours=9)
    hours = round((window.until - window.since).total_seconds() / 3600)
    return f"{kst:%Y-%m-%d %H:%M} KST · 지난 {hours}시간"


async def _account_summary(perf: Performance) -> AccountSummary:
    """계좌 전체 스냅샷 — 콘솔 총 자산과 같은 공식. 못 읽은 값은 None (규칙 #8).

    Note:
        🔴 **금고·잔액은 살아 있는 러너/거래소에만 있다.** 그래서 여기(apps)서 모아
        아래(orchestration)로 **주입**한다 — 경계를 지킨다. 스케줄러(engine)가 부르면
        러너가 없어 금고는 None 이 된다: 지어내지 않고 "—" 로 나간다.
    """
    # 순환 import 를 피해 함수 안에서 늦게 부른다 (두 라우터가 서로를 안 물게).
    from updown.apps.api.exchange import (
        _all_live,  # pyright: ignore[reportPrivateUsage]
        _orders_adapter,  # pyright: ignore[reportPrivateUsage]
        _tracked,  # pyright: ignore[reportPrivateUsage]
    )
    from updown.apps.api.walkforward import SESSIONS

    available: Decimal | None = None
    locked: Decimal | None = None
    unrealized: Decimal | None = None
    try:
        orders = _orders_adapter()
        balance = await orders.get_balance()
        available = Decimal(str(balance.cash))
        tracked = await _tracked(orders, "GATE")
        positions = (await _all_live(orders, "GATE", tracked)).get("positions", [])
        locked = sum((Decimal(str(p.get("margin", "0"))) for p in positions), Decimal(0))
        unrealized = sum(
            (Decimal(str(p.get("unrealised_pnl", "0"))) for p in positions), Decimal(0)
        )
    except Exception as exc:  # 외부 I/O — 리포트는 매매를 막지 않는다 (§1.2.1)
        _logger.warning("report_account_unavailable", payload={"reason": str(exc)[:200]})

    vault: Decimal | None = None
    try:
        books = [live.session.ledger for live in SESSIONS.values()]
        vault = sum((b.reserved - b.withdrawn for b in books), Decimal(0))
    except Exception as exc:
        _logger.warning("report_vault_unavailable", payload={"reason": str(exc)[:200]})

    total = None if available is None else available + (locked or Decimal(0))
    led = perf.ledger
    return AccountSummary(
        total=total,
        available=available,
        locked=locked,
        realized=perf.exchange.pnl if perf.exchange is not None else None,
        unrealized=unrealized,
        vault=vault,
        win_rate=led.win_rate,
        trades=led.trades,
        runs=len(SESSIONS),
        diverged=perf.diverged,
        note=perf.note,
    )


_factory: async_sessionmaker[AsyncSession] | None = None


def _sessions() -> async_sessionmaker[AsyncSession]:
    """세션 팩토리 — 첫 호출에 만든다 (요청마다 엔진을 만들지 않는다)."""
    global _factory
    if _factory is None:
        _factory = create_session_factory(create_engine(Settings().database_url))  # type: ignore[call-arg]
    return _factory


def _window(payload: dict[str, Any]) -> Window:
    """`hours` 또는 `since/until`(ISO, UTC) 로 구간을 만든다."""
    since, until = payload.get("since"), payload.get("until")
    if since and until:
        start = datetime.fromisoformat(str(since))
        end = datetime.fromisoformat(str(until))
        if start.tzinfo is None or end.tzinfo is None:
            raise HTTPException(400, "since/until 은 tz 가 있는 ISO8601 이어야 한다 (UTC)")
        finish = end.astimezone(UTC)
        return Window(
            since=equity.clipped_since(start.astimezone(UTC), finish, equity.load_account_start()),
            until=finish,
        )
    hours = int(payload.get("hours", 24))
    if hours <= 0 or hours > 24 * 31:
        raise HTTPException(400, f"hours 는 1~744 — 받은 값 {hours}")
    return window_for(hours)


async def compose_report(
    window: Window, *, market: str | None = None, symbol: object | None = None
) -> tuple[Performance, str, str | None]:
    """리포트 한 벌 — **평문과 HTML 을 같이** 만든다.

    Args:
        window: 구간.
        market: 거래소 범위. None 이면 전체 (그때만 [거래소별]·[펀드] 절이 붙는다).
        symbol: 종목 하나만 볼 때.

    Returns:
        `(성과, 평문, HTML)`. HTML 은 못 만드는 조합이면 None.

    Note:
        🔴 **미리보기·수동 발송·자동 발송이 이 함수 하나를 쓴다** (T35 원칙). 예전에는
        셋이 각자 조립했고, 그래서 갈렸다:

            화면 미리보기   평문만
            수동 발송       평문 + HTML(차트·주문표·계좌)
            자동 발송       평문만          ← 사용자가 받은 것

        같은 길이 아니면 *"메일에 뜬 숫자와 화면 숫자가 다르다"* 가 언젠가 난다.

        ⚠️ 거래소 범위 발송은 **평문만**이다 — HTML 콘솔 조립은 전체 기준이라 섞으면
        숫자가 두 말을 한다. 필요해지면 HTML 도 범위를 받게 확장한다.

        ⭐ 계좌 요약은 **살아 있는 러너**에서 온다 (`_account_summary`). 그래서 이 조립은
        API 프로세스에서만 성립한다 — 엔진이 따로 조립하면 그 칸이 빈다.
    """
    perf = await build_performance(_sessions(), window, market=market)
    body = render_text(perf)
    if market is None:
        body += render_market_breakdown(await _market_slices(_sessions(), window))
        body += render_funds(_fund_rows())
    when = _when(window)
    if symbol:
        return perf, body, await build_run(_sessions(), window, symbol=str(symbol), when=when)
    if market is None:
        account = await _account_summary(perf)
        return perf, body, await build_console(_sessions(), window, account, when=when)
    return perf, body, None


async def daily_report_loop() -> None:
    """매일 지정 시각(KST)에 **차트가 붙은** 리포트를 보낸다.

    Note:
        🔴 **엔진이 아니라 여기서 돈다** (사용자 확정 2026-08-30). 엔진 스케줄러가
        보내던 것은 `html` 을 안 넘겨 **평문만** 나갔다 — 기능이 없어진 것이 아니라
        자동 경로에 배선이 안 돼 있었다.

        ⇒ 계좌 요약이 **살아 있는 러너**에 있으므로, 조립도 그 러너가 있는 프로세스에서
        해야 한다. 엔진은 다른 프로세스라 그 값을 못 본다 — 거기서 조립하면 요청하신
        *"손익 등등"* 의 절반이 빈칸이 된다.

        ⛔ **엔진 쪽 잡은 등록하지 않는다** (`register_daily_report`). 둘 다 돌면 매일
        두 통이 가고, 한 통은 옛 형식이다.

        ⚠️ 실패해도 다시 잔다 — 리포트는 리스크 증가 행동이 아니므로 매매를 막지
        않는다 (§1.2.1). 이력은 `report_sends.jsonl` 에 남는다.
    """
    settings = Settings()  # type: ignore[call-arg]
    if mail_settings_of(settings) is None or not settings.report_to:
        _logger.warning(
            "daily_report_not_scheduled",
            payload={
                "reason": "SMTP 또는 REPORT_TO 설정이 없다 — .env 를 채우면 다음 기동에 붙는다"
            },
        )
        return
    _logger.info(
        "daily_report_scheduled",
        payload={"hour_kst": settings.report_hour_kst, "to": settings.report_to, "html": True},
    )
    while True:
        await asyncio.sleep(_until_next(settings.report_hour_kst))
        try:
            window = window_for(24)
            _perf, _body, html = await compose_report(window)
            sent, _again = await send_report(_sessions(), settings, window=window, html=html)
            _logger.info(
                "daily_report_job_finished", payload={"sent": sent, "html": html is not None}
            )
        except Exception as exc:  # 리포트 실패가 매매를 막지 않는다 (§1.2.1)
            _logger.error("daily_report_failed", payload={"error": str(exc)[:200]})


def _until_next(hour_kst: int, *, now: datetime | None = None) -> float:
    """다음 발송까지 남은 초 — **KST 기준 `hour_kst`:05**.

    Args:
        hour_kst: 보내는 시각 (KST, 0~23).
        now: 시험용 현재 시각 (UTC aware).

    Returns:
        남은 초. 이미 지났으면 내일 그 시각까지.

    Note:
        🔴 **KST 로 받고 tz 를 명시한다** (절대 규칙 #7). UTC 시(hour)로 바꿔 적어 두면
        사람이 읽을 때 틀린다.
    """
    clock = (now or datetime.now(UTC)).astimezone(KST)
    target = clock.replace(hour=hour_kst % 24, minute=5, second=0, microsecond=0)
    if target <= clock:
        target += timedelta(days=1)
    return (target - clock).total_seconds()


@router.get("/preview")
async def preview(
    hours: int = 24, market: str | None = None, symbol: str | None = None
) -> dict[str, Any]:
    """지난 `hours` 시간의 리포트 본문 — 보내지 않는다.

    Args:
        hours: 구간 길이 (1~744).
        market: 거래소로 좁힌다. 없으면 전체.
        symbol: 판 하나로 좁힌다.

    Returns:
        구간 · 본문(평문·HTML) · 기본 수신자 — 발송과 같은 재료.

    Note:
        발송과 **같은 본문**이어야 한다 (T35 — 자동·수동·미리보기가 같은 길).
        `market` 없으면 전체 = [거래소별]·[펀드] 절 포함 (2026-08-26).
        `symbol` 을 주면 그 판만 — 발송의 `symbol` 과 같은 길 (T220 · 대시보드 메일 카드의
        판 고르기).
    """
    window = _window({"hours": hours})
    scope = market.strip().upper() if market else None
    perf, body, html = await compose_report(
        window, market=scope, symbol=symbol.strip().upper() if symbol else None
    )
    settings = Settings()  # type: ignore[call-arg]
    return {
        "window": {"since": window.since.isoformat(), "until": window.until.isoformat()},
        "body": body,
        # 🔴 **차트가 붙은 그 본문을 화면도 본다** (사용자 요구 2026-08-30). 예전에는
        #    미리보기가 평문만 돌려줘서, 화면이 메일과 **다른 것**을 보여 주고 있었다 —
        #    이 파일 머리말이 *"자동·수동·미리보기가 같은 길"* 이라고 적어 둔 그 원칙이
        #    깨져 있었다.
        "html": html,
        "diverged": perf.diverged,
        "trades": perf.ledger.trades,
        "configured": mail_settings_of(settings) is not None,
        "default_to": [
            name.strip() for name in (settings.report_to or "").split(",") if name.strip()
        ],
    }


@router.get("/vault")
async def vault_balance() -> dict[str, Any]:
    """금고 **잔고** — 살아 있는 판들의 reserved 빼기 withdrawn 합 (T55).

    Returns:
        `{vault, runs}`. 못 읽으면 `vault` 는 None.

    Note:
        ⚠️ `Vault`(금고 **한도**) 카드와 다르다 — 저것은 재충전 상한(설정값)이고 이것은
        수익선 넘겨 실제로 **빼 둔 돈**이다. 못 읽으면 None (규칙 #8 · 0 으로 안 꾸민다).
    """
    from updown.apps.api.walkforward import SESSIONS

    try:
        books = [live.session.ledger for live in SESSIONS.values()]
        total = sum((b.reserved - b.withdrawn for b in books), Decimal(0))
        return {"vault": str(total), "runs": len(books)}
    except Exception as exc:  # 외부 상태 — 리포트는 매매를 막지 않는다 (§1.2.1)
        _logger.warning("report_vault_endpoint_failed", payload={"reason": str(exc)[:200]})
        return {"vault": None, "runs": 0}


LITE_TTL_S = 30.0
"""가벼운 첫 화면 다시 만들기 간격(초) — 탭이 여럿이어도 거래소 조회는 이 간격에 한 벌이다."""
_lite_cache: tuple[float, dict[str, Any]] | None = None


@router.get("/lite")
async def lite(request: Request) -> dict[str, Any]:
    """가벼운 첫 화면 — 계좌 · 자본금 · 손익 · 열린 포지션만 (사용자 2026-11-06).

    Args:
        request: 요청 — 거래 리더 여부를 읽는다.

    Returns:
        `lite_payload` 모양. 읽지 못한 칸은 None(규칙 #8).

    Note:
        화면 폴링이 서버 CPU 의 큰 몫이다. 한 벌 조회(`_all_live` → 10 초 캐시)와 잔고 · 장부만
        30 초에 한 번 읽는다. 대시보드(`/dashboard`)처럼 DB · 판 표를 읽지 않는다.
    """
    global _lite_cache
    now = monotonic()
    if _lite_cache is not None and now - _lite_cache[0] < LITE_TTL_S:
        return _lite_cache[1]
    from updown.apps.api.exchange import (
        _all_live,  # pyright: ignore[reportPrivateUsage]
        _orders_adapter,  # pyright: ignore[reportPrivateUsage]
        _tracked,  # pyright: ignore[reportPrivateUsage]
    )
    from updown.apps.api.rebalancer import engine_notes, engine_shares
    from updown.apps.api.walkforward import (
        LIVE_RUNNERS,
        SESSIONS,
        entries_halted,
        live_shares,
    )

    available: Decimal | None = None
    positions: list[dict[str, str]] | None = None
    stops: list[dict[str, str]] | None = None
    try:
        orders = _orders_adapter()
        available = Decimal(str((await orders.get_balance()).cash))
        tracked = await _tracked(orders, "GATE")
        book_now = await _all_live(orders, "GATE", tracked)
        positions = book_now.get("positions", [])
        stops = book_now.get("stops", [])
    except Exception as exc:  # 외부 I/O — 칸만 비운다
        _logger.warning("report_lite_account_failed", payload={"reason": str(exc)[:200]})
    window = window_for(24)
    realized: Decimal | None = None
    book = await _exchange_rows(limit=300)
    if book is not None:
        realized = summarize_account_book(book, window).net
    gate = getattr(request.app.state, "trading_leader", None)
    made = lite_payload(
        at=datetime.now(UTC),
        available=available,
        positions=positions,
        capital_moves=await _capital_rows("GATE", window.until),
        realized_24h=realized,
        runs=len(SESSIONS),
        leader=None if gate is None else bool(gate.is_leader),
        run_of={runner.instrument.symbol: key for key, runner in LIVE_RUNNERS.items()},
        shares_of=live_shares() | engine_shares(),
        stops=stops,
        halted=await entries_halted(),
        engine_of=engine_notes(),
    )
    _lite_cache = (now, made)
    return made


MARKET_TTL_S = 60.0
"""첫 화면 시장 칸 다시 만들기 간격(초) — 탭이 여럿이어도 공개 티커 · 거시 캐시는 한 벌."""
MARKET_SYMBOLS = ("BTC_USDT", "ETH_USDT", "NAS100_USDT")
"""첫 화면 시세 줄 — 기준(BTC) · 둘째 큰 코인 · 나스닥 엔진 계약."""
MARKET_MACRO = ("vix", "nq", "sp500", "us10y", "dxy")
"""첫 화면 거시 줄 — 거시 카드(`/macro`) 캐시에서 고른다."""
_market_cache: tuple[float, dict[str, Any]] | None = None
_vix_cache: tuple[datetime, dict[Any, Decimal]] | None = None


@router.get("/market")
async def market() -> dict[str, Any]:
    """첫 화면 시장 칸 — 시세 · 거시 지표 · 매매법이 지금 읽는 문 값(사용자 2026-11-21).

    Returns:
        `{at, prices, macro, gates, failures}` — 문 값은 실계좌 판이 이미 넣은 값 · 문턱은 판이 든
        선언(`market_strip.gate_rows`) · 못 읽은 칸은 비우고 `failures` 에 까닭(규칙 #8).

    Note:
        화면은 칸을 열 때만 부른다. 서버도 60 초 묶음 · 새 계산 없음(판 값 읽기 · 공개 티커 한 번 ·
        거시 캐시 · VIX 공식 종가 한 시간 캐시).
    """
    global _market_cache, _vix_cache
    now_m = monotonic()
    if _market_cache is not None and now_m - _market_cache[0] < MARKET_TTL_S:
        return _market_cache[1]
    from updown.apps.api.macro import macro_snapshot
    from updown.apps.api.market_strip import VIX_TTL, fear_row, gate_rows, price_rows
    from updown.apps.api.walkforward import LIVE_RUNNERS
    from updown.common.domain.instrument import Market
    from updown.marketdata.provider import MarketDataProvider, macro_adapter
    from updown.orchestration.leg_engines import running_on

    now = datetime.now(UTC)
    failures: list[dict[str, str]] = []
    prices: list[dict[str, str]] = []
    engines = running_on("GATE")
    # 누르면 갈 상세 — 판이 있으면 그 판 · 없고 엔진 다리면 엔진 다리(첫 화면 포지션 줄과 같은 규칙)
    run_of = {runner.instrument.symbol: key for key, runner in LIVE_RUNNERS.items()}
    try:
        quotes = MarketDataProvider().adapter_for(Market.GATE)
        prices = price_rows(
            await quotes.tickers(),  # type: ignore[attr-defined]
            MARKET_SYMBOLS,
            run_of,
            engines.keys(),
        )
    except Exception as exc:  # 외부 I/O — 칸만 비운다
        failures.append({"key": "prices", "reason": str(exc)[:160]})
    macro_rows: list[dict[str, Any]] = []
    try:
        snap = await macro_snapshot(MARKET_MACRO)
        macro_rows = list(snap.get("indicators", []))
        failures += [
            {"key": str(f.get("key")), "reason": str(f.get("reason"))}
            for f in snap.get("failures", [])
        ]
    except Exception as exc:
        failures.append({"key": "macro", "reason": str(exc)[:160]})
    sessions = [r._session for r in LIVE_RUNNERS.values()]  # pyright: ignore[reportPrivateUsage]
    # 기동 뒤 한 번도 안 건 판 — 문 값은 판정 걸음 안에서 넣으므로 그 전에는 비어 있다
    # (읽으려다 못 읽은 `모름` 과 가른다).
    unread = [
        r._session  # pyright: ignore[reportPrivateUsage]
        for r in LIVE_RUNNERS.values()
        if not r.steps
    ]
    gates = [g.as_json() for g in gate_rows(sessions, now, unread)]
    nas = engines.get("NAS100_USDT")
    threshold = None
    status: dict[str, Any] | None = None
    if nas is not None:
        params = getattr(getattr(nas, "config", None), "params", None)
        threshold = getattr(params, "fear_vix_at", None)
        status = nas.status()
    if threshold:
        if _vix_cache is None or now - _vix_cache[0] > VIX_TTL:
            try:
                _vix_cache = (now, dict(await macro_adapter().vix_closes()))
            except Exception as exc:
                failures.append({"key": "vix_closes", "reason": str(exc)[:160]})
        row = fear_row(status, float(threshold), None if _vix_cache is None else _vix_cache[1])
        if row is not None:
            gates.append(row.as_json())
    made = {
        "at": now.isoformat(),
        "prices": prices,
        "macro": macro_rows,
        "gates": gates,
        "failures": failures,
    }
    _market_cache = (now_m, made)
    return made


BRIEF_TTL_S = 60.0
"""약식 리포트 다시 만들기 간격(초) — 기간 단추를 오가도 DB · 거래소 조회는 이 간격에 한 벌이다."""
_brief_cache: dict[int, tuple[float, dict[str, Any]]] = {}


@router.get("/brief")
async def brief(hours: int = 168) -> dict[str, Any]:
    """첫 화면 약식 리포트 — 전체 리포트 맨 위 숫자만 (사용자 2026-11-06).

    Args:
        hours: 구간 길이 (1~744).

    Returns:
        `brief_payload` 모양.

    Note:
        `/dashboard` 는 판 표 · 곡선 · 지갑 · 펀드까지 읽어 무겁다. 여기는 `build_performance` 만
        읽고, 화면도 열 때와 기간을 바꿀 때만 부른다(폴링 없음).
    """
    now = monotonic()
    hit = _brief_cache.get(hours)
    if hit is not None and now - hit[0] < BRIEF_TTL_S:
        return hit[1]
    made = brief_payload(await build_performance(_sessions(), _window({"hours": hours})), hours)
    _brief_cache[hours] = (now, made)
    return made


RECENT_TTL_S = 60.0
"""최근 매매 목록 다시 만들기 간격(초) — 약식 리포트와 같은 값(관습값 · 잰 값이 아니다)."""
RECENT_LIMIT = 50
"""보여 줄 실현 주문 수 (사용자 2026-11-10 "최근 50건")."""
_recent_cache: tuple[float, dict[str, Any]] | None = None


async def _close_owners(book: list[dict[str, str]]) -> dict[str, dict[str, str]]:
    """장부 실현 줄의 주문 번호 → 그 주문을 낸 원장 매매의 다리 이름 · 롱/숏 (사용자 2026-11-12).

    Args:
        book: 거래소 자금 원장 줄.

    Returns:
        `{주문 번호: {leg, side}}`. 못 이은 번호는 빠진다. 무엇을 못 읽어도 빈 표다 — 곁들이는
        이름 때문에 목록이 안 뜨면 그쪽이 더 나쁘다 (규칙 #8-1 방향).

    Note:
        시각으로 맞추지 않는다. 끝난 주문 목록(거래소 호출 한 번 · 패널을 열 때만 · 60 초 묶음)에서
        주문 이름을 읽어 ① `t-…` 은 이름에 박힌 매매 id ② 거래소가 발동시킨 손절 `ao-{조건부 id}` 는
        원장 손절 주문의 조건부 번호로 매매를 찾는다 — 거래소 콘솔(`exchange._ledger_side`)과 같은
        길이다. 끝난 주문 목록(최근 1,000 개) 밖의 옛 실현은 이름이 비어 나온다.
    """
    from updown.apps.api.exchange import (
        _order_texts,  # pyright: ignore[reportPrivateUsage]
        _orders_adapter,  # pyright: ignore[reportPrivateUsage]
    )
    from updown.apps.api.walkforward import ledger_store, leg_names
    from updown.orchestration.walkforward.live_runner import trade_of_text

    wanted = {book_order_id(row) for row in book if book_kind(row) == "pnl"} - {""}
    store = ledger_store()
    if not wanted or store is None:
        return {}
    try:
        texts = await _order_texts(_orders_adapter())
    except Exception as exc:  # 외부 I/O · 503 — 이름만 비운다
        _logger.warning("report_recent_owners_failed", payload={"reason": str(exc)[:200]})
        return {}
    picked = {oid: text for oid, text in (texts or {}).items() if oid in wanted}
    fired = await store.stop_owners([t[3:] for t in picked.values() if t.startswith("ao-")])
    trade_of = {
        oid: fired.get(text[3:], "") if text.startswith("ao-") else trade_of_text(text)
        for oid, text in picked.items()
    }
    plans = await store.trace(list(trade_of.values()))
    names = leg_names()
    out: dict[str, dict[str, str]] = {}
    for oid, tid in trade_of.items():
        plan = plans.get(tid) if tid else None
        if plan is None:
            continue
        pid = str(plan.get("playbook", "")).split("@")[0]
        out[oid] = {"leg": names.get(pid, pid), "side": str(plan.get("direction", ""))}
    return out


@router.get("/recent")
async def recent() -> dict[str, Any]:
    """첫 화면 최근 매매 — 실현 주문 50 건의 손익 · 수수료 · 그 뒤 잔고 (T829).

    Returns:
        `recent_payload` 모양 + `at`. 장부를 못 읽으면 `rows` 는 None.

    Note:
        거래소 자금 원장을 한 번 읽는다(DB · 판 표는 안 읽는다). 화면은 패널을 열 때만 부르고
        (폴링 없음) 여기서도 60 초에 한 벌만 읽는다. 못 읽은 결과는 캐시하지 않는다.
    """
    global _recent_cache
    now = monotonic()
    if _recent_cache is not None and now - _recent_cache[0] < RECENT_TTL_S:
        return _recent_cache[1]
    book = await _exchange_rows(limit=1000)
    began = equity.load_account_start()
    owners = await _close_owners(book) if book else None
    made = recent_payload(
        book,
        limit=RECENT_LIMIT,
        since=None if began is None else began.at.astimezone(UTC),
        owners=owners,
    ) | {"at": datetime.now(UTC).isoformat()}
    if book is not None:
        _recent_cache = (now, made)
    return made


@router.post("/account-start")
async def set_account_start(
    request: Request, payload: Annotated[dict[str, Any], Body()]
) -> dict[str, Any]:
    """손익을 0 으로 새로 센다 — 지금 계좌 총액을 자본금의 출발로 삼는다 (사용자 2026-11-06).

    Args:
        request: 요청 — 슈퍼관리자(`manage_roles`)만. 호출자가 없으면(시험 · 내부) 통과한다.
        payload: `{admin_pw}` — 전 판 정지 스위치와 같은 관리자 비밀번호.

    Returns:
        `{at, balance}`.

    Raises:
        HTTPException: 권한 · 비밀번호(403 · 429 · 503) · 포지션 있음(409) · 계좌를 못 읽음(502).

    Note:
        옛 기록은 지우지 않고 화면 계산의 시작점만 옮긴다. 포지션이 열려 있으면 그 손익이
        어느 쪽인지 흐려지므로 평평할 때만 받는다.
    """
    global _lite_cache, _recent_cache
    _brief_cache.clear()
    _recent_cache = None
    from updown.apps.api.auth import Cap
    from updown.apps.api.exchange import (
        _all_live,  # pyright: ignore[reportPrivateUsage]
        _orders_adapter,  # pyright: ignore[reportPrivateUsage]
        _tracked,  # pyright: ignore[reportPrivateUsage]
    )
    from updown.apps.api.walkforward import (
        _check_admin_pw,  # pyright: ignore[reportPrivateUsage]
    )

    who = getattr(request.state, "caller", None)
    if who is not None and not who.has(Cap.MANAGE_ROLES):
        raise HTTPException(403, "손익 시작점은 슈퍼관리자만 옮길 수 있다")
    _check_admin_pw(payload)
    try:
        orders = _orders_adapter()
        available = Decimal(str((await orders.get_balance()).cash))
        tracked = await _tracked(orders, "GATE")
        positions = (await _all_live(orders, "GATE", tracked)).get("positions", [])
    except Exception as exc:
        raise HTTPException(502, f"계좌를 못 읽었다: {str(exc)[:120]}") from exc
    if any(Decimal(str(p.get("size", "0"))) != 0 for p in positions):
        raise HTTPException(409, "포지션이 열려 있다 — 평평할 때만 손익을 0 으로 새로 센다")
    start = equity.AccountStart(at=datetime.now(UTC), balance=available)
    equity.save_account_start(start)
    _lite_cache = None
    _logger.info(
        "report_account_start_set",
        payload={"at": start.at.isoformat(), "balance": str(start.balance)},
    )
    return {"at": start.at.isoformat(), "balance": str(start.balance)}


@router.get("/dashboard")
async def dashboard(hours: int = 24) -> dict[str, Any]:
    """리포트 **대시보드** JSON — 한 화면 (T220 2단계 · 사용자 2026-09-05).

    Args:
        hours: 구간 길이 (1~744).

    Returns:
        원장·거래소 집계 · 계좌(못 읽으면 None) · 판 표 · 누적 곡선 · 발송 설정.

    Note:
        🔴 메일과 **같은 숫자**다: `build_performance`(원장·거래소) · `_account_summary`(계좌) ·
        `meta_for`(판 제목줄)를
        그대로 쓴다. 차트 PNG 만 만들지 않는다 — 화면이 숫자로 스스로 그린다.
        `hours` 는 1~744 (미리보기와 같은 범위).
    """
    window = _window({"hours": hours})
    began = equity.load_account_start()
    start_at = None if began is None else began.at
    perf = await build_performance(_sessions(), window)
    account: AccountSummary | None
    try:
        account = await _account_summary(perf)
    except Exception as exc:  # 외부 상태 — 계좌 칸만 비운다 (규칙 #8 · 0 으로 안 꾸민다)
        _logger.warning("report_dashboard_account_failed", payload={"reason": str(exc)[:200]})
        account = None
    rows = await build_run_rows(_sessions(), window, fund_of=fund_labels_by_run())
    curve = dash.gain_curve(
        await load_closed_trades(_sessions(), window), {r.key: r.symbol for r in rows}
    )
    settings = Settings()  # type: ignore[call-arg]
    return dash.payload(
        perf,
        account,
        rows,
        curve,
        configured=mail_settings_of(settings) is not None,
        default_to=[name.strip() for name in (settings.report_to or "").split(",") if name.strip()],
        funds=dash.fund_rows(load_fund_snapshots()),
        equity=equity.monthly(equity.load(since=start_at)),
        wallet=await load_wallet(window),
    )


async def snapshot_equity() -> equity.EquityPoint:
    """지금 계좌 총액·펀드 잔고를 한 점 적는다 — 월별 자산 꺾은선의 원천 (사용자 2026-09-07).

    Returns:
        적은 점.

    Note:
        총액은 리포트 계좌 카드와 같은 정의(`_account_summary`: 가용 + 포지션 증거금). 못 읽은
        값은 None 으로 적는다 — 0 으로 꾸미지 않는다 (규칙 #8). 펀드 잔고는 메모리(`FUNDS`)의
        TWR 원장이다.
    """
    from updown.apps.api.rebalancer import FUNDS

    perf = await build_performance(_sessions(), window_for(24))
    account = await _account_summary(perf)
    point = equity.EquityPoint(
        at=datetime.now(UTC),
        total=account.total,
        available=account.available,
        locked=account.locked,
        unrealized=account.unrealized,
        vault=account.vault,
        funds={fid: fund.coordinator.engine.balance for fid, fund in FUNDS.items()},
    )
    equity.record(point)
    _logger.info(
        "equity_snapshot_recorded",
        payload={
            "total": None if point.total is None else str(point.total),
            "funds": len(point.funds),
        },
    )
    return point


async def equity_snapshot_loop() -> None:
    """매일 00:05 KST 자산 스냅샷 한 줄 — 기동 직후 오늘 것이 없으면 바로 하나 적는다.

    Note:
        리포트 루프와 같은 프로세스(거래 리더)에서 돈다 — 계좌 요약이 살아 있는 러너에 있기
        때문이다.
        실패해도 다음 날 다시 한다 — 스냅샷은 리스크 증가 행동이 아니다 (§1.2.1).
    """
    while True:
        try:
            if not equity.recorded_today(equity.load(), datetime.now(UTC)):
                await snapshot_equity()
        except Exception as exc:
            _logger.warning("equity_snapshot_failed", payload={"error": str(exc)[:200]})
        await asyncio.sleep(_until_next(0))


@router.post("/send")
async def send(payload: Annotated[dict[str, Any], Body()]) -> dict[str, Any]:
    """리포트를 보낸다 — `{hours | since+until, to?: [..], symbol?}`.

    Args:
        payload: 구간(`hours` 또는 `since`+`until`) · 수신자 · 판.

    Returns:
        `{ok, ...}` — 실패도 200 으로 `ok: false`.

    Note:
        🔴 실패는 500 이 아니라 `ok: false` 다 — 이력(`logs/report_sends.jsonl`)에
        남고, 화면이 그 사실을 말한다 (규칙 #8).

        ⭐ **`symbol` 이 있으면 그 판만** (판 이메일), 없으면 **전체 취합**(콘솔 이메일).
        HTML 을 못 만들면(그 판 매매가 구간에 없음) 평문만 나간다 — 조용히 안 죽는다.
    """
    window = _window(payload)
    raw_to = payload.get("to")
    recipients = (
        [str(name).strip() for name in cast("list[object]", raw_to)]
        if isinstance(raw_to, list)
        else None
    )
    symbol = payload.get("symbol")
    # ⭐ 거래소 범위 (사용자 요구 2026-08-26) — "전체 / GATE 전체 / BINANCE 전체".
    market = str(payload["market"]).strip().upper() if payload.get("market") else None
    _perf, _body, html = await compose_report(window, market=market, symbol=symbol)
    ok, body = await send_report(
        _sessions(),
        Settings(),  # type: ignore[call-arg]
        window=window,
        to=recipients,
        html=html,
        market=market,
    )
    return {"ok": ok, "body": body, "html": html is not None}
