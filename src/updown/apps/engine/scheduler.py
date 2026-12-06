"""잡 등록 지점 (P0-9-2 · spec §4.2, §12.5).

## 잡 등록 규약

- **`max_instances=1`** — 같은 잡이 겹쳐 돌면 캔들을 두 번 수집한다. 락은 프로세스 **간**
  중복을, 이것은 프로세스 **내** 중복을 막는다
- **`coalesce=True`** — 밀린 실행을 하나로 합친다. 5분 멈췄다 살아났을 때 5m 잡을 몰아 돌릴
  이유가 없다. 마지막 한 번이 갭을 메운다
- **`misfire_grace_time` = TF 간격의 절반** — 이보다 늦은 실행은 **건너뛴다.** 봉마감 기준
  잡(§4.2)이 다음 봉 시각에 도달했다면 그 실행은 이미 의미가 없다

## 봉마감 "직후"에 돌린다

cron 을 정확히 경계(`second=0`)에 두지 않고 20초 늦춘다. 거래소가 마감 봉을 확정하는 데
시간이 걸리고, 경계에 요청하면 아직 형성 중인 봉을 받는다 (업비트 실측). `drop_unclosed` 가
걸러내지만 그러면 최신 봉을 **한 주기 늦게** 받게 된다.
"""

from collections.abc import Callable, Coroutine
from functools import partial
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

    from updown.common.config import Settings
    from updown.orchestration.rebalancer.breadth_job import RankedJobConfig

from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.cron import CronTrigger

from updown.common.domain.instrument import Timeframe
from updown.common.logging.context import trace_context
from updown.common.logging.setup import get_logger
from updown.marketdata.adapter import BrokerAdapter
from updown.marketdata.ingest.backfill import BackfillScope
from updown.marketdata.ingest.collector import collect_timeframe
from updown.marketdata.ingest.integrity import IntegrityThresholds
from updown.marketdata.ingest.repository import CandleRepository
from updown.marketdata.ingest.timeframes import interval

_logger = get_logger("apps.engine.scheduler")

AsyncJob = Callable[[], Coroutine[Any, Any, object]]
"""등록 가능한 잡 — 인자 없는 async 함수.

인자는 `functools.partial` 로 묶어 넘긴다. 스케줄러가 인자를 들고 있으면 잡 정의와
호출 규약이 두 곳에 흩어진다.

반환 타입이 `None` 이 아니라 `object` 인 이유: 스케줄러는 반환값을 쓰지 않으므로 잡이
결과 객체를 돌려줘도 된다. `None` 으로 못박으면 `collect_timeframe`(→`CollectionRun`)
처럼 결과를 반환하는 함수를 등록할 수 없고, 결과를 버리는 래퍼를 하나 더 만들어야 한다.
"""

#: Timeframe 별 봉마감 직후 실행을 나타내는 cron 표현.
#:
#: **봉마감 "직후"에 돌리려면 약간 늦춰야 한다** — 거래소가 마감 봉을 확정하는 데 시간이
#: 걸리고, 정확히 경계에 요청하면 아직 미완성인 봉을 받는다 (업비트 실측: 응답에 형성 중인
#: 봉이 포함된다). `drop_unclosed` 가 그것을 걸러내지만, 그러면 최신 봉을 한 주기 늦게
#: 받게 된다. 20초 지연이 그 낭비를 없앤다.
_CRON_BY_TIMEFRAME: dict[Timeframe, dict[str, str]] = {
    Timeframe.M5: {"minute": "*/5", "second": "20"},
    Timeframe.M15: {"minute": "*/15", "second": "20"},
    Timeframe.H1: {"minute": "0", "second": "20"},
    Timeframe.H4: {"hour": "*/4", "minute": "0", "second": "20"},
    Timeframe.D1: {"hour": "0", "minute": "1", "second": "0"},
}


def job_ids(scheduler: AsyncIOScheduler) -> list[str]:
    """등록된 잡 id 목록.

    Args:
        scheduler: 대상 스케줄러.

    Returns:
        잡 id 목록.

    Note:
        APScheduler 는 타입 스텁이 없어 `get_jobs()` 의 원소 타입을 pyright 가 모른다.
        무시 주석을 호출부마다 흩뿌리지 않도록 **여기 한 곳에 격리**한다.
    """
    return [str(job.id) for job in scheduler.get_jobs()]  # pyright: ignore[reportUnknownMemberType, reportUnknownVariableType, reportUnknownArgumentType]


def build_scheduler() -> AsyncIOScheduler:
    """스케줄러를 만든다.

    Returns:
        아직 시작되지 않은 스케줄러.

    Note:
        타임존을 **UTC 로 고정**한다 (spec §12.3, 절대 규칙 #7). 기본값은 시스템 타임존이라
        컨테이너와 로컬에서 잡 실행 시각이 달라진다 — 봉마감 기준 잡에서는 그 차이가
        "왜 봉이 하나 늦게 들어오지"로 나타난다.
    """
    return AsyncIOScheduler(timezone="UTC")


def _traced(name: str, job: AsyncJob) -> AsyncJob:
    """잡을 trace 컨텍스트로 감싼다 (spec §4.14).

    Args:
        name: 잡 이름 (로그용).
        job: 원본 잡.

    Returns:
        감싼 잡.

    Note:
        **잡 실행 1회마다 새 trace_id** 다 (§4.14) — 웹 요청 없는 경로도 추적 가능해야 한다.
        블록을 벗어나면 자동 복원되므로 다음 잡 로그에 이전 잡의 trace_id 가 새지 않는다.

        예외를 삼키지 않는다. APScheduler 가 잡 예외를 잡아 로그를 남기고 다음 실행을
        계속하는데, 여기서 삼키면 "실패했는데 성공처럼 보이는" 로그가 된다 (spec §7).
    """

    async def wrapper() -> None:
        """잡 한 번 — trace_id 를 새로 열고 시작·실패·종료를 로그로 남긴다.

        Raises:
            Exception: 잡의 예외를 로그로 남긴 뒤 그대로 올린다 — APScheduler 가 실패로 센다.
        """
        with trace_context() as trace_id:
            _logger.info("job_started", payload={"job": name, "trace_id": trace_id})
            try:
                await job()
            except Exception as exc:
                _logger.error(
                    "job_failed",
                    payload={"job": name, "error": f"{type(exc).__name__}: {exc}"},
                )
                raise
            _logger.info("job_finished", payload={"job": name})

    return wrapper


def register_timeframe_job(
    scheduler: AsyncIOScheduler,
    name: str,
    timeframe: Timeframe,
    job: AsyncJob,
) -> None:
    """봉마감 직후 실행되는 잡을 등록한다.

    Args:
        scheduler: 대상 스케줄러.
        name: 잡 id. 같은 id 로 다시 등록하면 교체된다.
        timeframe: 실행 주기를 정하는 시간축.
        job: 인자 없는 async 함수.

    Raises:
        KeyError: cron 표가 없는 시간축 (새 Timeframe 추가 시 표를 안 채운 경우).

    Note:
        `misfire_grace_time` 을 **TF 간격의 절반**으로 둔다. 그보다 늦은 실행은 이미 다음 봉
        구간에 들어섰다는 뜻이라 건너뛰는 편이 맞다 — 밀린 실행이 최신 봉을 받는 잡을
        뒤로 밀면 갭이 더 커진다. 밀린 구간은 다음 실행의 **갭 메움**이 처리한다 (P0-8-6).
    """
    cron = _CRON_BY_TIMEFRAME[timeframe]
    grace = int(interval(timeframe).total_seconds() / 2)
    # APScheduler 는 타입 스텁이 없어 pyright strict 가 인자 타입을 모른다. 우리 쪽
    # 시그니처는 위에서 이미 좁혀 두었으므로 여기서만 무시한다.
    scheduler.add_job(  # pyright: ignore[reportUnknownMemberType]
        _traced(name, job),
        trigger=CronTrigger(timezone="UTC", **cron),
        id=name,
        name=name,
        max_instances=1,
        coalesce=True,
        misfire_grace_time=grace,
        replace_existing=True,
    )
    _logger.info(
        "job_registered",
        payload={
            "job": name,
            "timeframe": timeframe.value,
            "cron": cron,
            "misfire_grace_seconds": grace,
        },
    )


def register_candle_collection(
    scheduler: AsyncIOScheduler,
    adapter: BrokerAdapter,
    repository: CandleRepository,
    scope: BackfillScope,
    thresholds: IntegrityThresholds,
) -> list[str]:
    """캔들 주기 수집 잡을 시간축별로 등록한다 (P0-9-7).

    Args:
        scheduler: 대상 스케줄러.
        adapter: 시세 어댑터.
        repository: 캔들 저장소.
        scope: 수집 범위 (유니버스·시간축·갭 파라미터).
        thresholds: 무결성 임계값.

    Returns:
        등록한 잡 id 목록.

    Note:
        **시간축당 잡 1개**이고 그 안에서 유니버스를 순회한다. 종목마다 잡을 만들면
        `max_instances=1` 이 종목 단위가 되어 같은 시간축의 여러 종목이 동시에 요청을 쏘고,
        rate limit 스로틀이 그 경합을 흡수하느라 실행이 길어진다. 순회는 순차이므로
        스로틀이 자연스럽게 간격을 만든다.

        `scope.timeframes` 에서 읽으므로 **설정에 시간축을 추가하면 그대로 등록된다** —
        코드를 고칠 필요가 없다 (D-15).
    """
    registered: list[str] = []
    for timeframe in scope.timeframes:
        name = f"collect_candles_{timeframe.value}"
        register_timeframe_job(
            scheduler,
            name,
            timeframe,
            partial(collect_timeframe, adapter, repository, scope, thresholds, timeframe),
        )
        registered.append(name)

    _logger.info(
        "candle_collection_registered",
        payload={
            "jobs": registered,
            "universe": list(scope.universe),
            "gap_lookback_bars": scope.gap_lookback_bars,
            "all_jobs": job_ids(scheduler),
        },
    )
    return registered


def register_daily_report(
    scheduler: AsyncIOScheduler,
    factory: "async_sessionmaker[AsyncSession]",
    settings: "Settings",
) -> None:
    """일간 이메일 리포트 잡 (T35) — 지정 시각(KST)에 지난 24시간을 보낸다.

    Args:
        scheduler: 엔진 스케줄러.
        factory: DB 세션 팩토리.
        settings: 앱 설정 — `report_hour_kst` · SMTP · 기본 수신자.

    Note:
        🔴 **시각은 KST 로 받고 스케줄은 tz 를 명시한다** (절대 규칙 #7). 하드코딩한
        UTC 시(hour) 로 바꿔 적으면 서머타임은 없어도 사람이 읽을 때 틀린다.

        ⚠️ 실패해도 매매를 막지 않는다 (§1.2.1) — 발송기가 거짓을 돌려주고 이력에
        남긴다. 다음 날 다시 시도한다. 설정이 없으면 잡을 **등록하지 않고** 로그로
        말한다 — 매일 실패 로그를 쌓는 것보다 낫다.
    """
    # 🔴 **이 잡은 더 이상 등록하지 않는다** (사용자 확정 2026-08-30).
    #
    #    여기서 보내던 리포트는 `send_report(...)` 를 `html` 없이 불렀고, 그래서
    #    **평문만** 나갔다 — 차트·주문표·계좌 요약이 빠진 옛 형식이다. 기능이 없어진
    #    것이 아니라 자동 경로에 배선이 안 돼 있었다.
    #
    # ⚠️ 엔진에서 고칠 수 없는 이유: 계좌 요약이 **살아 있는 러너**에 있고, 러너는
    #    API 프로세스의 태스크다. 엔진이 조립하면 그 칸이 빈칸이 되는데, 그것이 바로
    #    사용자가 요구한 "손익 등등" 의 절반이다.
    #
    # ⇒ `apps/api/report.daily_report_loop` 가 맡는다. 둘 다 돌면 매일 두 통이 가고
    #   한 통은 옛 형식이므로, 여기서는 **아무것도 안 한다.**
    del scheduler, factory, settings
    _logger.info(
        "daily_report_owned_by_api",
        payload={"note": "리포트는 API 가 보낸다 — 계좌 요약이 그쪽 러너에 있다"},
    )


def register_universe_job(
    scheduler: AsyncIOScheduler,
    factory: "async_sessionmaker[AsyncSession]",
    *,
    run_soon_s: float | None = None,
) -> None:
    """분기 우주 스냅샷 잡 (T758 3 단계) — 매시 한 번 점검 · 없을 때만 바이낸스에서 받아 계산한다.

    Args:
        scheduler: 엔진 스케줄러.
        factory: DB 세션 팩토리.
        run_soon_s: 등록 뒤 이 초 뒤에 한 번 먼저 돈다. None 이면 다음 정해진 분까지 기다린다.

    Note:
        🔴 실계좌(1 GB)는 engine 컨테이너가 없어 `inproc_engine` 이 리더 안에서 부른다(2026-11-06 ·
        여기만 등록돼 있어 실서버에서 안 돌았다). 호출 ≈ 660 회는 간격을 두고 await 하고, 계산은
        `run_quarter` 가 스레드로 보내 이벤트 루프를 막지 않는다(T759).
        이미 그 분기 `ok` 행이 있으면 DB 한 번 읽고 끝이라 매시 점검의 비용은 0 에 가깝다.
        실패하면 다음 시각에
        다시 한다(이전 분기 목록은 리더가 그대로 쓴다). 설정 `config/universe.yml` 의
        `job.enabled` 가 거짓이면
        등록하지 않는다.
    """
    from datetime import UTC, datetime, timedelta

    from updown.decision.universe import DEFAULT_CONFIG_PATH, load_universe_config
    from updown.decision.universe_names import load_name_chain
    from updown.marketdata.provider import gate_universe_facts, universe_source
    from updown.orchestration.rebalancer.universe_job import (
        UniverseSnapshotStore,
        load_job_config,
        make_name_chain,
        run_quarter,
    )

    job_cfg = load_job_config()
    if not job_cfg.enabled:
        _logger.info("universe_job_disabled", payload={})
        return
    store = UniverseSnapshotStore(factory)

    async def job() -> None:
        cfg = load_universe_config()
        source = universe_source(pace_s=job_cfg.pace_s)
        facts = gate_universe_facts()
        names = make_name_chain(source, facts, load_name_chain(DEFAULT_CONFIG_PATH))
        try:
            out = await run_quarter(
                store, source, cfg, now=datetime.now(UTC), job=job_cfg, names=names
            )
        finally:
            await source.aclose()
            await facts.aclose()
        _logger.info(
            "universe_job_checked",
            payload={
                "quarter": out.quarter.isoformat(),
                "action": out.action,
                "legs_quarter": None if out.legs_quarter is None else out.legs_quarter.isoformat(),
            },
        )

    soon: dict[str, datetime] = {}
    if run_soon_s is not None:
        soon["next_run_time"] = datetime.now(UTC) + timedelta(seconds=run_soon_s)
    scheduler.add_job(  # pyright: ignore[reportUnknownMemberType]
        _traced("universe_snapshot", job),
        trigger=CronTrigger(timezone="UTC", minute=job_cfg.check_minute),
        id="universe_snapshot",
        name="universe_snapshot",
        max_instances=1,
        coalesce=True,
        misfire_grace_time=1800,
        replace_existing=True,
        **soon,
    )
    _logger.info(
        "job_registered", payload={"job": "universe_snapshot", "minute": job_cfg.check_minute}
    )


BREADTH_CAPTURE_AT = (23, 59, 45)
"""전 종목 시세를 받는 시각(UTC 시 · 분 · 초) — 자정 정각의 걸음보다 먼저 그날 줄을 만든다.

15 초 이른 시세를 그날 종가로 친다.
"""
BREADTH_CHECK_SECOND = 30
"""매시 정각 뒤 이 초에 그날 줄이 있는지 점검한다 — 없으면 메운다(자정 것을 놓쳤을 때)."""


def register_breadth_job(
    scheduler: AsyncIOScheduler,
    factory: "async_sessionmaker[AsyncSession]",
    *,
    run_soon_s: float | None = None,
) -> None:
    """시장 전체 값 잡 — 자정 직전 한 번 받고 매시 한 번 점검한다(줄이 없을 때만 거래소에 묻는다).

    Args:
        scheduler: 엔진 스케줄러.
        factory: DB 세션 팩토리.
        run_soon_s: 등록 뒤 이 초 뒤에 한 번 먼저 돈다. None 이면 다음 정각까지 기다린다.

    Note:
        `entry_washed` 를 선언한 매매법이 하나도 없으면 등록하지 않는다(할 일이 없다).
        자정 직전 한 번은 전 종목 시세 **한 번**으로 끝난다. 줄이 이미 있으면 DB 한 번 읽고
        끝이라 매시 점검의 비용은 0 에 가깝다. 처음 한 번 · 자정을 놓친 날은 종목마다 일봉을
        받아 메운다 — 호출 사이를 쉬며 await 하므로 리더 안에서 돌아도 이벤트 루프를 막지 않는다.
        실패하면 다음 정각에 다시 한다 — 그동안 러너는 "모름" 으로 읽고 그 문을 보류한다.
    """
    from datetime import UTC, datetime, timedelta

    from updown.analysis.playbook.select import load_playbooks
    from updown.marketdata.provider import gate_universe_facts
    from updown.orchestration.rebalancer.breadth_job import (
        BreadthJobConfig,
        MarketCloseStore,
        params_of,
        run_day,
    )

    books = load_playbooks()
    register_ranked_breadth_job(scheduler, factory, books, run_soon_s=run_soon_s)
    register_funding_settle_job(scheduler, factory, books, run_soon_s=run_soon_s)
    params = params_of(books)
    if not params:
        _logger.info("breadth_job_idle", payload={"note": "선언한 매매법이 없다"})
        return
    store = MarketCloseStore(factory)
    cfg = BreadthJobConfig()

    async def job() -> None:
        facts = gate_universe_facts()
        try:
            out = await run_day(store, facts, params, now=datetime.now(UTC), cfg=cfg)
        finally:
            await facts.aclose()
        _logger.info(
            "breadth_job_checked",
            payload={
                "day": out.day.isoformat(),
                "action": out.action,
                "captured": out.captured,
                "filled": out.filled,
                "failed": out.failed,
                "reason": out.reason,
            },
        )

    soon: dict[str, Any] = {}
    if run_soon_s is not None:
        soon["next_run_time"] = datetime.now(UTC) + timedelta(seconds=run_soon_s)
    hour, minute, second = BREADTH_CAPTURE_AT
    scheduler.add_job(  # pyright: ignore[reportUnknownMemberType]
        _traced("market_breadth", job),
        trigger=CronTrigger(timezone="UTC", hour=hour, minute=minute, second=second),
        id="market_breadth",
        name="market_breadth",
        max_instances=1,
        coalesce=True,
        misfire_grace_time=60,
        replace_existing=True,
    )
    scheduler.add_job(  # pyright: ignore[reportUnknownMemberType]
        _traced("market_breadth_check", job),
        trigger=CronTrigger(timezone="UTC", minute=0, second=BREADTH_CHECK_SECOND),
        id="market_breadth_check",
        name="market_breadth_check",
        max_instances=1,
        coalesce=True,
        misfire_grace_time=1800,
        replace_existing=True,
        **soon,
    )
    _logger.info("job_registered", payload={"job": "market_breadth", "params": len(params)})


RANKED_CHECK_SECOND = 45
"""매시 정각 뒤 이 초에 순위 폭 줄이 있는지 점검한다 — 없으면 원천에서 받아 낸다(T1045).

자정 정각 뒤 첫 점검이 그날 줄을 낸다(자정에 닫힌 1H 봉이 원천에 적힐 틈 ·
`RankedJobConfig.settle_s`).
"""
RANKED_SOURCES = frozenset({"BINANCE"})
"""순위 폭 작업이 받을 줄 아는 원천 — 선언의 `source` 가 이 밖이면 등록하지 않고 오류를 남긴다."""


def ranked_job_config() -> "RankedJobConfig":
    """순위 폭 작업 설정 — **러너가 넣는 날들을 작업이 다 메우게** 맞춘다 (T1175).

    Returns:
        `RankedJobConfig`(앞날 메우기 `days_back` = 러너의 `RANKED_DAYS_BACK`).

    Note:
        러너는 순위 폭 줄을 사흘 치 넣고(`ref_inputs.ranked_days` · 어제 줄과 그 앞 이틀), 그
        가운데 마지막 날이 아닌 줄이 비면 "작업이 멈췄다" 로 경고한다
        (`live_ranked_breadth_missing`). 작업이 이틀 치만 메우면(옛 기본 `days_back` 1) 작업이 처음
        돈 날 · 하루 넘게 쉰 다음 날에는 가장 앞 줄이 끝내 안 생겨, 작업은 "다 있다" 고 하는데
        러너는 판이 뜰 때마다 경고를 냈다(2026-12-04 실계좌 50 건). 그 줄은 그날 어떤 판정 봉도
        읽지 않아 진입이 막히지는 않았지만, 경고가 진짜 멈춤과 구별되지 않는다. 받는 요청 수는
        같다 — 구간이 하루 길어질 뿐이고, 빈 줄이 있을 때만 받는다.
    """
    from updown.orchestration.rebalancer.breadth_job import RankedJobConfig
    from updown.orchestration.walkforward.ref_inputs import RANKED_DAYS_BACK

    return RankedJobConfig(days_back=RANKED_DAYS_BACK)


def register_ranked_breadth_job(
    scheduler: AsyncIOScheduler,
    factory: "async_sessionmaker[AsyncSession]",
    books: Any,
    *,
    run_soon_s: float | None = None,
) -> None:
    """순위 폭 작업 — 매시 한 번 점검하고 그날 줄이 없을 때만 원천에 묻는다 (T1045).

    Args:
        scheduler: 엔진 스케줄러.
        factory: DB 세션 팩토리.
        books: 매매법 선언 전부(`load_playbooks()`).
        run_soon_s: 등록 뒤 이 초 뒤에 한 번 먼저 돈다. None 이면 다음 정각까지 기다린다.

    Note:
        `entry_ranked_breadth` 를 선언한 매매법이 없으면 등록하지 않는다(할 일이 없다). 하루
        한 번 원천의 코인 무기한 전부(바이낸스 약 550 종)를 1H 봉 한 요청씩 받는다(가중치 5 ·
        호출 간격 0.25 초 · 약 2 ~ 3 분) — await 하며 쉬므로 이벤트 루프를 막지 않는다. 줄이 이미
        있으면 DB 한 번 읽기로 끝난다. 실패하면 다음 정각에 다시 한다 — 그동안 러너는 "모름" 으로
        읽고 그 문을 선언한 다리의 신규 진입을 쉰다(규칙 #8-1).
    """
    from datetime import UTC, datetime, timedelta

    from updown.marketdata.provider import universe_source
    from updown.orchestration.rebalancer.breadth_job import (
        MarketCloseStore,
        ranked_rules_of,
        run_ranked_day,
    )

    rules = ranked_rules_of(books)
    if not rules:
        _logger.info("ranked_breadth_job_idle", payload={"note": "선언한 매매법이 없다"})
        return
    unknown = sorted({r.source for r in rules} - RANKED_SOURCES)
    if unknown:
        # 🔴 조용히 넘기지 않는다(규칙 #8) — 줄이 안 생기면 러너가 그 문의 다리 진입을 쉰다.
        _logger.error(
            "ranked_breadth_job_unsupported",
            payload={"sources": unknown, "note": "모르는 원천 — 작업을 등록하지 않는다"},
        )
        return
    store = MarketCloseStore(factory)
    cfg = ranked_job_config()

    async def job() -> None:
        source = universe_source()
        try:
            out = await run_ranked_day(store, source, rules, now=datetime.now(UTC), cfg=cfg)
        finally:
            await source.aclose()
        # 못 받아 줄을 못 적은 것은 경고(그날 그 문의 다리가 새 진입을 쉰다) · 나머지는 정보.
        bad = out.action == "skipped" and out.failed > 0
        log = _logger.warning if bad else _logger.info
        log(
            "ranked_breadth_job_checked",
            payload={
                "days": [d.isoformat() for d in out.days],
                "action": out.action,
                "symbols": out.symbols,
                "failed": out.failed,
                "unlisted": out.unlisted,
                "reason": out.reason,
                "values": [list(v) for v in out.values],
                "calls": source.calls,
                "weight_max": source.weight_max,
            },
        )

    soon: dict[str, Any] = {}
    if run_soon_s is not None:
        soon["next_run_time"] = datetime.now(UTC) + timedelta(seconds=run_soon_s)
    scheduler.add_job(  # pyright: ignore[reportUnknownMemberType]
        _traced("ranked_breadth", job),
        trigger=CronTrigger(timezone="UTC", minute=0, second=RANKED_CHECK_SECOND),
        id="ranked_breadth",
        name="ranked_breadth",
        max_instances=1,
        coalesce=True,
        misfire_grace_time=1800,
        replace_existing=True,
        **soon,
    )
    _logger.info("job_registered", payload={"job": "ranked_breadth", "rules": len(rules)})


FUNDING_CHECK_MINUTE = 1
"""매시 이 분(정각 뒤 1 분)에 정산 펀딩 줄이 있는지 점검한다 — 정산 시각(UTC 0 · 8 · 16 시) 뒤 첫
점검이 그 정산 줄을 낸다(T1060 · 거래소가 그 정산을 적을 틈 · `FundingJobConfig.settle_s`)."""
FUNDING_SOURCES = frozenset({"BINANCE"})
"""정산 펀딩 작업이 받을 줄 아는 원천 — 선언의 `source` 가 이 밖이면 등록하지 않고 오류를 남긴다."""


def register_funding_settle_job(
    scheduler: AsyncIOScheduler,
    factory: "async_sessionmaker[AsyncSession]",
    books: Any,
    *,
    run_soon_s: float | None = None,
) -> None:
    """정산 펀딩 가운데값 작업 — 매시 한 번 점검하고 빈 정산 줄이 있을 때만 원천에 묻는다 (T1060).

    Args:
        scheduler: 엔진 스케줄러.
        factory: DB 세션 팩토리.
        books: 매매법 선언 전부(`load_playbooks()`).
        run_soon_s: 등록 뒤 이 초 뒤에 한 번 먼저 돈다. None 이면 다음 정시 점검까지 기다린다.

    Note:
        `market_lock` 을 선언한 매매법이 없으면 등록하지 않는다(할 일이 없다). 처음 한 번은 순위 창
        (선언 `window_days` + 여유) 전체를 채운다 — 끝난 달은 공개 월간 아카이브(폐지 심볼 포함 ·
        심볼 약 700 x 창의 달 수 · 대개 404 로 바로 끝남 · 십여 분), 이번 달은 공개 API. 공개 API 는
        전 종목 길을 먼저 쓴다(심볼 없이 한 번에 · 정산 하나에 호출 두세 번 · 하루 치 약 네 번 ·
        T1172). 그 길을 못 받거나 종목 수가 모자라면 심볼별 길로 물러선다(지금 목록 심볼마다 한 번 ·
        호출 사이 `pace_s` 0.65 초 · 약 7 분 · 못 받은 심볼은 그 돌림 안에서 쉬고 다시 받는다 ·
        바퀴 수 · 쉰 시간 상한은 설정 `funding_job` 블록 · T1171). await 하며 쉬므로 이벤트 루프를
        막지 않는다. 메모리는 정산마다 부동소수 배열 하나(한 달 약 0.5 MB) + 전 종목 길의 심볼별 수
        배열(한 달 약 1.5 MB). 끝내 못 받으면 다음 정시에 다시 한다 — 그동안 러너는 그 정산을
        "모름" 으로 읽고 확정하지 않는다(규칙 #8).
    """
    from datetime import UTC, datetime, timedelta

    from updown.marketdata.provider import funding_archive, universe_source
    from updown.orchestration.rebalancer.funding_job import (
        FundingSettleStore,
        funding_rules_of,
        load_funding_job_config,
        run_funding_settles,
    )

    rules = funding_rules_of(books)
    if not rules:
        _logger.info("funding_settle_job_idle", payload={"note": "선언한 매매법이 없다"})
        return
    unknown = sorted({r.source for r in rules} - FUNDING_SOURCES)
    if unknown:
        # 🔴 조용히 넘기지 않는다(규칙 #8) — 줄이 안 생기면 러너가 그 선언의 확정을 모름으로 읽는다.
        _logger.error(
            "funding_settle_job_unsupported",
            payload={"sources": unknown, "note": "모르는 원천 — 작업을 등록하지 않는다"},
        )
        return
    store = FundingSettleStore(factory)
    cfg = load_funding_job_config()

    async def job() -> None:
        for rule in rules:
            source = universe_source(pace_s=cfg.pace_s, max_tries=cfg.source_tries)
            archive = funding_archive(pace_s=cfg.archive_pace_s)
            try:
                out = await run_funding_settles(
                    store, source, rule, now=datetime.now(UTC), cfg=cfg, archive=archive
                )
            finally:
                await source.aclose()
                await archive.aclose()
            # 못 받은 심볼이 남았으면 아카이브 줄을 적었더라도 경고다(가장 새 정산 줄이 없다 · #8).
            bad = out.failed > 0
            log = _logger.warning if bad else _logger.info
            latest = out.latest
            log(
                "funding_settle_job_checked",
                payload={
                    "market": out.market,
                    "action": out.action,
                    "written": out.written,
                    "symbols": out.symbols,
                    "failed": out.failed,
                    "via": out.via,
                    "pages": out.pages,
                    "retried": out.retried,
                    "rounds": out.rounds,
                    "waited_s": round(out.waited_s, 1),
                    "deferred": None if out.deferred is None else out.deferred.isoformat(),
                    "reason": out.reason,
                    "latest": None
                    if latest is None
                    else [latest[0].isoformat(), str(latest[1]), latest[2]],
                    "calls": source.calls,
                    "archive_calls": archive.calls,
                    "weight_max": source.weight_max,
                },
            )

    soon: dict[str, Any] = {}
    if run_soon_s is not None:
        soon["next_run_time"] = datetime.now(UTC) + timedelta(seconds=run_soon_s)
    scheduler.add_job(  # pyright: ignore[reportUnknownMemberType]
        _traced("funding_settles", job),
        trigger=CronTrigger(timezone="UTC", minute=FUNDING_CHECK_MINUTE, second=0),
        id="funding_settles",
        name="funding_settles",
        max_instances=1,
        coalesce=True,
        misfire_grace_time=1800,
        replace_existing=True,
        **soon,
    )
    _logger.info("job_registered", payload={"job": "funding_settles", "rules": len(rules)})


def register_announcement_job(
    scheduler: AsyncIOScheduler,
    factory: "async_sessionmaker[AsyncSession]",
    *,
    run_soon_s: float | None = 15.0,
) -> None:
    """거래소 공지 사건 작업 — `poll_s` 마다 갈래별 목록 첫 쪽을 받는다 (T1045).

    Args:
        scheduler: 엔진 스케줄러.
        factory: DB 세션 팩토리.
        run_soon_s: 등록 뒤 이 초 뒤에 한 번 먼저 돈다(처음 받기를 바로 시작). None 이면 한 간격 뒤.

    Note:
        `entry_announcement` 를 선언한 매매법이 없으면 등록하지 않는다(할 일이 없다 · 묶음 구성원도
        목록에 오른 것도 아닌 선언은 세지 않는다 — `fund_announcement_kinds`). 처음 한 번은
        갈래마다 목록 전체(쪽 50 · 쪽 사이 0.4 초)를 받고, 그 뒤로는 갈래마다 요청 하나(첫 쪽)다.
        새 이름이 있을 때만 두 거래소 시세 · 계약 표를 한 번씩 읽어 계약에 짝짓는다(분기 목록과 같은
        이름 사슬 · 가격비 확인). 걸음마다 시작 · 끝을 적지 않는다(1 분 작업이라 로그가 덮인다) —
        새 사건 · 실패 · 처음 받기만 남긴다. 실패는 작업 안에서 표 · 경고 · 알림으로 남는다(#8).
        상장 시각 갈래(설정 `listings` · T1052)는 같은 표를 쓰는 다른 작업(`listing_events` ·
        `register_listing_job`)이, 공급 일정 갈래(설정 `supply_events` · T1057)는 `supply_events`
        (`register_supply_job`)가 맡는다 — 이 함수가 함께 등록한다.
    """
    from datetime import UTC, datetime, timedelta

    from apscheduler.triggers.interval import IntervalTrigger

    from updown.analysis.announcements import load_title_rules
    from updown.analysis.listings import load_listing_rules
    from updown.analysis.market_onset import load_onset_rules
    from updown.analysis.playbook.select import load_playbooks
    from updown.analysis.supply_schedule import load_supply_rules
    from updown.decision.universe import DEFAULT_CONFIG_PATH as UNIVERSE_PATH
    from updown.decision.universe_names import load_name_chain
    from updown.marketdata.provider import announcement_source, gate_universe_facts, universe_source
    from updown.orchestration.rebalancer.announce_job import (
        AnnouncementStore,
        fund_announcement_kinds,
        load_announce_job_config,
        make_event_mapper,
        run_announcements,
    )

    # T1052 — 펀드가 돌릴 수 있는 매매법(묶음 구성원 · 목록)의 갈래만(묶음에서 뺀 다리는 안 받는다)
    kinds = fund_announcement_kinds(load_playbooks())
    if not kinds:
        _logger.info("announcement_job_idle", payload={"note": "선언한 매매법이 없다"})
        return
    # 하위 작업(상장 시각 · 공급 일정)의 설정 · 등록이 깨져도 공지 작업은 등록한다 — 깨진 갈래만
    # 빠지고 오류(알림)로 남는다(규칙 #8 · 그 다리는 사건을 못 받아 새 진입이 없다).
    listing_all = _load_or_log(load_listing_rules, "listings")
    supply_all = _load_or_log(load_supply_rules, "supply_events")
    onset_all = _load_or_log(load_onset_rules, "market_events")
    rules_all = _load_or_log(load_title_rules, "kinds")
    tables = (listing_all, supply_all, onset_all, rules_all)
    twice = [k for k in kinds if sum(k in table for table in tables) > 1]
    title_kinds = [
        k
        for k in kinds
        if k not in listing_all and k not in supply_all and k not in onset_all and k not in twice
    ]
    missing = [k for k in title_kinds if k not in rules_all]
    if missing or twice:
        # 🔴 조용히 넘기지 않는다(규칙 #8) — 사건이 안 생기면 그 다리는 진입이 없다.
        _logger.error(
            "announcement_job_unconfigured",
            payload={
                "kinds": missing,
                "both": twice,
                "note": "선언한 공지 갈래의 규칙이 없거나 두 설정에 다 있다 — 그 갈래만 등록 안 함",
            },
        )
    title_kinds = [k for k in title_kinds if k not in missing]
    listing_rules = [listing_all[k] for k in kinds if k in listing_all and k not in twice]
    if listing_rules:
        _register_or_log(
            "listing_events",
            lambda: register_listing_job(
                scheduler,
                factory,
                listing_rules,
                run_soon_s=None if run_soon_s is None else run_soon_s + 30.0,
            ),
        )
    supply_rules = [supply_all[k] for k in kinds if k in supply_all and k not in twice]
    if supply_rules:
        # 먼저 한 번 돌리지 않는다 — 받기 프로세스(약 90 MB)가 리더가 뜨며 판을 되살리는 때와
        # 겹치지 않게 다음 점검 분(`check_minute`)을 기다린다(같은 컨테이너 메모리 한도).
        _register_or_log(
            "supply_events",
            lambda: register_supply_job(scheduler, factory, supply_rules, run_soon_s=None),
        )
    onset_rules = [onset_all[k] for k in kinds if k in onset_all and k not in twice]
    if onset_rules:
        # T1060 — 시장 상태 발동 갈래(설정 `market_events`): 매시 봉 마감 직후 몇 번 점검.
        _register_or_log(
            "market_events",
            lambda: register_market_event_job(scheduler, factory, onset_rules),
        )
    if not title_kinds:
        return
    rules = [rules_all[k] for k in title_kinds]
    cfg = load_announce_job_config()
    chain = load_name_chain(UNIVERSE_PATH)
    store = AnnouncementStore(factory)

    async def mapper(tokens: Any) -> Any:
        # 새 이름이 있을 때만 두 거래소 클라이언트를 연다(평소 1 분 받기는 공지 목록 요청 하나뿐).
        rank = universe_source()
        order = gate_universe_facts()
        try:
            return await make_event_mapper(rank, order, chain)(tokens)
        finally:
            await rank.aclose()
            await order.aclose()

    # 목록 원천은 프로세스 수명 동안 하나(연결 풀을 1 분마다 새로 열지 않는다).
    sources = {name: announcement_source(name) for name in sorted({r.source for r in rules})}

    async def job() -> None:
        try:
            outcomes = await run_announcements(
                store, sources, mapper, rules, now=datetime.now(UTC), cfg=cfg
            )
        except Exception as exc:  # 표를 못 읽는 등 작업 전체 실패 — 다음 간격에 다시
            _logger.error(
                "announcement_job_failed", payload={"error": f"{type(exc).__name__}: {exc}"[:200]}
            )
            return
        for out in outcomes:
            if out.action == "backfilled" or out.new_tokens:
                _logger.info(
                    "announcement_job_checked",
                    payload={
                        "kind": out.kind,
                        "action": out.action,
                        "pages": out.pages,
                        "articles": out.articles,
                        "new": out.new_tokens,
                        "mapped": out.mapped,
                        "stats": dict(out.stats),
                    },
                )

    soon: dict[str, Any] = {}
    if run_soon_s is not None:
        soon["next_run_time"] = datetime.now(UTC) + timedelta(seconds=run_soon_s)
    scheduler.add_job(  # pyright: ignore[reportUnknownMemberType]
        job,
        trigger=IntervalTrigger(seconds=max(1, round(cfg.poll_s)), timezone="UTC"),
        id="announcements",
        name="announcements",
        max_instances=1,
        coalesce=True,
        misfire_grace_time=int(max(cfg.poll_s, 30)),
        replace_existing=True,
        **soon,
    )
    _logger.info(
        "job_registered",
        payload={"job": "announcements", "kinds": list(title_kinds), "poll_s": cfg.poll_s},
    )


def _load_or_log(load: Callable[[], dict[str, Any]], block: str) -> dict[str, Any]:
    """사건 갈래 설정 한 블록을 읽는다 — 깨졌으면 오류(알림)로 남기고 빈 사전(그 갈래만 빠진다)."""
    try:
        return load()
    except Exception as exc:
        _logger.error(
            "announcement_config_broken",
            payload={"block": block, "error": f"{type(exc).__name__}: {exc}"[:200]},
        )
        return {}


def _register_or_log(job: str, register: Callable[[], None]) -> None:
    """하위 작업 하나를 등록한다 — 실패해도 다른 작업 등록을 막지 않는다(오류로 남긴다)."""
    try:
        register()
    except Exception as exc:
        _logger.error(
            "job_register_failed",
            payload={"job": job, "error": f"{type(exc).__name__}: {exc}"[:200]},
        )


def register_listing_job(
    scheduler: AsyncIOScheduler,
    factory: "async_sessionmaker[AsyncSession]",
    rules: Any,
    *,
    run_soon_s: float | None = 45.0,
) -> None:
    """상장 시각 사건 작업 — 매시 한 번 점검 · 하루 한 번 목록 새로 읽기 · 사건 앞 짝짓기 (T1052).

    Args:
        scheduler: 엔진 스케줄러.
        factory: DB 세션 팩토리.
        rules: 상장 시각 갈래 규칙들(`analysis.listings.ListingRule` · 선언한 것만).
        run_soon_s: 등록 뒤 이 초 뒤에 한 번 먼저 돈다. None 이면 다음 점검 분까지 기다린다.

    Note:
        점검 한 번 = DB 읽기 몇 번이 거의 전부다. 목록 새로 읽기(`refresh_h` · 하루 한 번)만 원천을
        연다 — 무기한 목록 한 번(약 1.2 MB · 가중치 1) + 표에 없는 계약마다 1H 봉 하나(가중치 1)와
        같은 시각 기준 계약 1H 봉 하나(가중치 1 · 같은 시각은 한 번). 처음 한 번은 최근 상장
        (`recent_days`) 계약 수백 개를 묻는다(호출 간격 `pace_s` · 몇 분) — await 하며 쉬므로 이벤트
        루프를 막지 않는다. 짝짓기는 사건이 `pair_within_h` 안에 있을 때만 두 거래소 시세 · 계약
        표를 한 번씩 읽는다. 실패는 작업 안에서 표 · 경고 · 알림으로 남는다(#8).
    """
    from datetime import UTC, datetime, timedelta

    from updown.decision.universe import DEFAULT_CONFIG_PATH as UNIVERSE_PATH
    from updown.decision.universe_names import load_name_chain
    from updown.marketdata.provider import gate_universe_facts, universe_source
    from updown.orchestration.rebalancer.announce_job import AnnouncementStore, make_event_mapper
    from updown.orchestration.rebalancer.listing_job import (
        load_listing_job_config,
        refresh_due,
        run_listing_events,
    )

    if not rules:
        return
    cfg = load_listing_job_config()
    chain = load_name_chain(UNIVERSE_PATH)
    store = AnnouncementStore(factory)

    async def mapper(tokens: Any) -> Any:
        # 짝을 기다리는 사건이 있을 때만 두 거래소 클라이언트를 연다.
        rank = universe_source()
        order = gate_universe_facts()
        try:
            return await make_event_mapper(rank, order, chain, exact=True)(tokens)
        finally:
            await rank.aclose()
            await order.aclose()

    async def job() -> None:
        now = datetime.now(UTC)
        try:
            feeds = [await store.feed(r.kind) for r in rules]
            source = (
                universe_source(pace_s=cfg.pace_s)
                if any(refresh_due(f, now, cfg) for f in feeds)
                else None
            )
            try:
                await run_listing_events(store, source, mapper, rules, now=now, cfg=cfg)
            finally:
                if source is not None:
                    await source.aclose()
        except Exception as exc:  # 표를 못 읽는 등 작업 전체 실패 — 다음 점검에 다시
            _logger.error(
                "listing_job_failed", payload={"error": f"{type(exc).__name__}: {exc}"[:200]}
            )

    soon: dict[str, Any] = {}
    if run_soon_s is not None:
        soon["next_run_time"] = datetime.now(UTC) + timedelta(seconds=run_soon_s)
    scheduler.add_job(  # pyright: ignore[reportUnknownMemberType]
        _traced("listing_events", job),
        trigger=CronTrigger(timezone="UTC", minute=cfg.check_minute, second=30),
        id="listing_events",
        name="listing_events",
        max_instances=1,
        coalesce=True,
        misfire_grace_time=1800,
        replace_existing=True,
        **soon,
    )
    _logger.info(
        "job_registered",
        payload={
            "job": "listing_events",
            "kinds": [r.kind for r in rules],
            "check_minute": cfg.check_minute,
            "refresh_h": cfg.refresh_h,
        },
    )


SUPPLY_FETCH_MODULE = "updown.apps.supply_fetch"
"""공급 일정 받기 프로세스 — 같은 이미지 · 같은 파이썬으로 띄운다(짧게 살고 사라진다)."""


def register_supply_job(
    scheduler: AsyncIOScheduler,
    factory: "async_sessionmaker[AsyncSession]",
    rules: Any,
    *,
    run_soon_s: float | None = None,
) -> None:
    """공급 일정 사건 작업 — 매시 한 번 점검 · 하루 한 번 일정 받기(따로 된 프로세스) (T1057).

    Args:
        scheduler: 엔진 스케줄러.
        factory: DB 세션 팩토리.
        rules: 공급 일정 갈래 규칙들(`analysis.supply_schedule.SupplyRule` · 선언한 것만).
        run_soon_s: 등록 뒤 이 초 뒤에 한 번 먼저 돈다. None 이면 다음 점검 분까지 기다린다.

    Note:
        점검 한 번 = DB 읽기 몇 번이 거의 전부다. 하루 한 번(`refresh_hour` 시 UTC 뒤) 무기한
        목록 한 번(순위 거래소 · 가중치 1)을 읽어 **따로 된 짧은 프로세스**(`SUPPLY_FETCH_MODULE` ·
        시크릿 없는 최소 환경 · 컨테이너 메모리 여유를 먼저 봄)를 띄운다 — 일정 파일 수백 개를
        흘려 받는 메모리(최대 약 100 MB)가 이 프로세스(실계좌는 리더 api)에 남지 않는다.
        짝짓기(사건 `pair_within_h` 앞 · 사건 있는 날만)는 순위 문 1H 봉을 순위 거래소 무기한마다
        한 번(약 650 번 · 가중치 5 · 간격 `rank_pace_s` · 몇 분)과 두 거래소 시세 · 계약 표를 한
        번씩 읽는다 — await 하며 쉬므로 이벤트 루프를 막지 않는다. 실패는 작업 안에서 표 · 경고 ·
        알림으로 남는다(#8).
    """
    import sys
    from datetime import UTC, date, datetime, timedelta

    from updown.analysis.supply_schedule import SupplyRule
    from updown.common.resources import cgroup_memory
    from updown.decision.universe import DEFAULT_CONFIG_PATH as UNIVERSE_PATH
    from updown.decision.universe_names import load_name_chain
    from updown.marketdata.provider import (
        gate_universe_facts,
        rank_turnover_source,
        universe_source,
    )
    from updown.orchestration.rebalancer.announce_job import AnnouncementStore, make_event_mapper
    from updown.orchestration.rebalancer.supply_job import (
        load_supply_job_config,
        memory_headroom_mb,
        rank_members,
        run_supply_events,
        spawn_fetch,
    )

    if not rules:
        return
    cfg = load_supply_job_config()
    chain = load_name_chain(UNIVERSE_PATH)
    store = AnnouncementStore(factory)

    async def names() -> Any:
        src = universe_source()
        try:
            return sorted(await src.listed_symbols())
        finally:
            await src.aclose()

    async def members(rule: SupplyRule, day: date, now: datetime) -> frozenset[str]:
        src = rank_turnover_source(rule.rank_source, pace_s=cfg.rank_pace_s)
        try:
            return await rank_members(src, rule, day, now)
        finally:
            await src.aclose()

    async def mapper(tokens: Any) -> Any:
        rank = universe_source()
        order = gate_universe_facts()
        try:
            return await make_event_mapper(rank, order, chain, exact=True)(tokens)
        finally:
            await rank.aclose()
            await order.aclose()

    async def fetch(payload: Any) -> Any:
        return await spawn_fetch(
            [sys.executable, "-m", SUPPLY_FETCH_MODULE], payload, timeout_s=cfg.fetch_timeout_s
        )

    async def job() -> None:
        try:
            await run_supply_events(
                store,
                rules,
                fetch=fetch,
                names=names,
                members=members,
                mapper=mapper,
                now=datetime.now(UTC),
                cfg=cfg,
                headroom=lambda: memory_headroom_mb(cgroup_memory()),
            )
        except Exception as exc:  # 표를 못 읽는 등 작업 전체 실패 — 다음 점검에 다시
            _logger.error(
                "supply_job_failed", payload={"error": f"{type(exc).__name__}: {exc}"[:200]}
            )

    soon: dict[str, Any] = {}
    if run_soon_s is not None:
        soon["next_run_time"] = datetime.now(UTC) + timedelta(seconds=run_soon_s)
    scheduler.add_job(  # pyright: ignore[reportUnknownMemberType]
        _traced("supply_events", job),
        trigger=CronTrigger(timezone="UTC", minute=cfg.check_minute, second=40),
        id="supply_events",
        name="supply_events",
        max_instances=1,
        coalesce=True,
        misfire_grace_time=1800,
        replace_existing=True,
        **soon,
    )
    _logger.info(
        "job_registered",
        payload={
            "job": "supply_events",
            "kinds": [r.kind for r in rules],
            "check_minute": cfg.check_minute,
            "refresh_hour": cfg.refresh_hour,
        },
    )


def register_market_event_job(
    scheduler: AsyncIOScheduler,
    factory: "async_sessionmaker[AsyncSession]",
    rules: Any,
) -> None:
    """시장 상태 발동 사건 작업 — 매시 봉 마감 직후 몇 번(`check_minutes`) 점검 (T1060).

    Args:
        scheduler: 엔진 스케줄러.
        factory: DB 세션 팩토리.
        rules: 시장 발동 갈래 규칙들(`analysis.market_onset.MarketOnsetRule` · 선언한 것만).

    Note:
        점검 한 번 = 정산 가운데값 줄 DB 읽기 하나 + 기준 종목 1H 봉 한 번(순위 거래소 공개 ·
        가중치 1)이 거의 전부다. 펀딩 순위가 문턱 안인 날은 그날 순위 문(순위 거래소 무기한마다
        30 일 1H 봉 · 약 650 번 · 간격 `rank_pace_s`)을 한 번 미리 짓는다. 발동한 정시에만 순위 문
        종목의 앞 펀딩(전 종목 길 · 창 48 시간이면 호출 열두 번 안팎 · 간격 `fund_pace_s`) ·
        두 거래소 시세 · 계약 표를 한 번씩. 🔴 펀딩을 종목마다(약 200 번) 부르면 실서버 IP 에서
        403 으로 거절당한다(2026-12-05 ~ 06 · 발동 정시 넷이 모름) — 그 길로 물러서지 않는다.
        정한 정시는 프로세스 기억에 둔다(재시작하면 그 정시를 다시 본다 — 같은 열쇠 줄은 먼저 적힌
        것이 남는다). 실패는 작업 안에서 표 · 경고 · 알림으로 남는다(#8).
    """
    from datetime import UTC, date, datetime, timedelta

    from updown.analysis.market_onset import MarketOnsetRule
    from updown.decision.universe import DEFAULT_CONFIG_PATH as UNIVERSE_PATH
    from updown.decision.universe_names import load_name_chain
    from updown.marketdata.provider import (
        gate_universe_facts,
        rank_turnover_source,
        universe_source,
    )
    from updown.orchestration.rebalancer.announce_job import AnnouncementStore, make_event_mapper
    from updown.orchestration.rebalancer.funding_job import FundingSettleStore
    from updown.orchestration.rebalancer.market_event_job import (
        MarketEventState,
        load_market_event_job_config,
        run_market_events,
    )
    from updown.orchestration.rebalancer.supply_job import rank_members

    if not rules:
        return
    cfg = load_market_event_job_config()
    chain = load_name_chain(UNIVERSE_PATH)
    store = AnnouncementStore(factory)
    settles = FundingSettleStore(factory)
    state = MarketEventState()

    async def ranks(rule: Any, start: datetime, end: datetime) -> Any:
        return await settles.rows(rule.table_market, start, end)

    async def ref(symbol: str, start: datetime, end: datetime) -> Any:
        src = rank_turnover_source("BINANCE", pace_s=0.0)
        try:
            rows = await src.hourly_rows(symbol, start, end)
        finally:
            await src.aclose()
        return {t + timedelta(hours=1): close for t, close, _v in rows}

    async def members(rule: MarketOnsetRule, day: date, now: datetime) -> frozenset[str]:
        src = rank_turnover_source(rule.rank_source, pace_s=cfg.rank_pace_s)
        try:
            return await rank_members(src, rule, day, now)
        finally:
            await src.aclose()

    async def funding(names: frozenset[str], start: datetime, end: datetime) -> Any:
        # 전 종목 길로 한 번에 — 종목마다 부르는 꼴은 실서버 IP 에서 403 이다(T1172 · 위 Note).
        src = universe_source(pace_s=cfg.fund_pace_s)
        try:
            return await src.funding_histories(names, start, end)
        finally:
            await src.aclose()

    async def mapper(tokens: Any) -> Any:
        rank = universe_source()
        order = gate_universe_facts()
        try:
            return await make_event_mapper(rank, order, chain, exact=True)(tokens)
        finally:
            await rank.aclose()
            await order.aclose()

    async def job() -> None:
        try:
            await run_market_events(
                store,
                rules,
                ranks=ranks,
                ref=ref,
                members=members,
                funding=funding,
                mapper=mapper,
                now=datetime.now(UTC),
                cfg=cfg,
                state=state,
            )
        except Exception as exc:  # 작업 전체 실패 — 다음 점검 분에 다시
            _logger.error(
                "market_event_job_failed", payload={"error": f"{type(exc).__name__}: {exc}"[:200]}
            )

    scheduler.add_job(  # pyright: ignore[reportUnknownMemberType]
        _traced("market_events", job),
        trigger=CronTrigger(
            timezone="UTC", minute=",".join(str(m) for m in cfg.check_minutes), second=30
        ),
        id="market_events",
        name="market_events",
        max_instances=1,
        coalesce=True,
        misfire_grace_time=300,
        replace_existing=True,
    )
    _logger.info(
        "job_registered",
        payload={
            "job": "market_events",
            "kinds": [r.kind for r in rules],
            "check_minutes": list(cfg.check_minutes),
        },
    )
