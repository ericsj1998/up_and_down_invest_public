"""분기 우주 순위 재료 — 바이낸스 USDT-M 공개 API 에서 무기한 목록 · 일봉 거래대금을 받는다 (T758).

순위 규칙(`decision.universe`)이 바이낸스 선물 거래대금으로 정의돼 있어서, 원천을 Gate 로 바꾸면
다른 규칙이 된다. 키 없이 공개 엔드포인트만 쓴다 — 주문 경로가 아니다.

🔴 **닫힌 일봉만 돌려준다.** 분기 첫날 q 의 일봉(아직 형성 중)은 `close_time < q` 로 버린다 —
진짜 앞보기를 막는 것은 이 한 줄이다.

🔴 **부분 자료를 돌려주지 않는다.** 한 심볼이라도 끝내 못 받으면 예외를 던진다 — 순위 경계에서
한 종목만 빠져도 임의 추출이 통째로 달라지므로, 부르는 쪽이 이전 분기 목록을 유지한다
(규칙 #8 · T758 §2).
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Collection
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any, cast

from updown.common.http.outbound import REFUSED_STATUSES
from updown.common.logging.setup import get_logger
from updown.marketdata.binance.client import BinanceApiError, BinanceClient
from updown.marketdata.ratelimit import peak_used_1m

_logger = get_logger("marketdata.binance.universe_source")

_MINUTE_WEIGHT = 2400
"""바이낸스 IP 분당 가중치 한도(실측 2026-11-03 · `probe_binance_public.sh`)."""

_STAMP_LATE_MS = 29_999
"""정산 펀딩 창의 끝을 이만큼 넓혀 묻는다 — 정산 시각은 분 단위로 맞추므로(`+30 초` 뒤 내림)
정각보다 이만큼 늦게 찍힌 줄까지가 그 정각의 정산이다(실측: 정각 + 1 ~ 6 ms)."""
_STAMP_EARLY_MS = 30_000
"""같은 까닭으로 창의 앞을 이만큼 넓혀 묻는다(정각보다 일찍 찍힌 줄도 그 정각으로 맞춰진다)."""
_FUNDING_PAGE = 1000
"""정산 펀딩 길의 한 쪽 줄 수 상한(거래소 한도 — 더 크게 주면 제대로 안 온다)."""
_FUNDING_MAX_PAGES = 400
"""전 종목 길의 쪽 수 상한 — 하루 약 3 쪽이라 넉 달 치를 넘는 창은 잘못 부른 것으로 본다."""


class UniverseSourceError(RuntimeError):
    """순위 재료를 온전히 받지 못했다 — 이전 분기 목록을 유지할 일이다.

    Attributes:
        status_code: 마지막 응답의 HTTP 상태. 전송 실패 · 모양 오류면 None.
        retry_after_s: 마지막 응답의 `Retry-After`(초). 없으면 None.
        exc_type: 마지막 전송 예외의 클래스 이름. 응답이 있었으면 빈 문자열.
    """

    def __init__(
        self,
        message: str,
        *,
        status_code: int | None = None,
        retry_after_s: float | None = None,
        exc_type: str = "",
    ) -> None:
        """이유와 마지막 응답의 상태를 담는다(규칙 #8 — 왜 못 받았는지가 기록에 남게).

        Args:
            message: 사람이 읽을 이유.
            status_code: 마지막 응답 상태.
            retry_after_s: 마지막 응답의 `Retry-After`(초).
            exc_type: 마지막 전송 예외의 클래스 이름.
        """
        super().__init__(message)
        self.status_code = status_code
        self.retry_after_s = retry_after_s
        self.exc_type = exc_type


class InvalidSymbolStatusError(UniverseSourceError):
    """거래소가 그 심볼의 봉을 상태 때문에 거절했다(`-1122` · 상장 전 등) — 봉이 없다는 답."""


@dataclass(frozen=True, slots=True)
class PerpSymbol:
    """바이낸스 USDT-M 심볼 하나(상태 무관).

    Attributes:
        symbol: 바이낸스 이름(`1000PEPEUSDT`).
        status: `TRADING` · `SETTLING` 등 — 거래 중 판정은 봉으로 하므로 기록만 한다.
        contract_type: `PERPETUAL` · `TRADIFI_PERPETUAL` 등.
        underlying_type: `COIN` 등.
        quote_asset: 결제 통화.
    """

    symbol: str
    status: str
    contract_type: str
    underlying_type: str
    quote_asset: str
    onboard_ms: int | None = None
    """상장 시각(`onboardDate` · ms) — 없으면 None(상장 일수를 모른다)."""

    @property
    def is_coin_perpetual(self) -> bool:
        """코인 무기한인가 — 순위 모집단 판정."""
        return self.contract_type == "PERPETUAL" and self.underlying_type == "COIN"

    @property
    def listed_day(self) -> date | None:
        """상장 UTC 날 — `onboard_ms` 가 없으면 None."""
        if self.onboard_ms is None:
            return None
        return datetime.fromtimestamp(self.onboard_ms / 1000, tz=UTC).date()


def _ms(day: date) -> int:
    return int(datetime(day.year, day.month, day.day, tzinfo=UTC).timestamp() * 1000)


def _ms_at(moment: datetime) -> int:
    return int(moment.astimezone(UTC).timestamp() * 1000)


def funding_ask_window(start: datetime, end: datetime) -> tuple[int, int]:
    """정산 펀딩 창 `[start, end]` 을 거래소에 묻는 ms 범위(양끝 포함) — 심볼별 · 전 종목 길 공통.

    Args:
        start: 첫 정산(포함 · 분 단위로 맞춘 시각 기준).
        end: 마지막 정산(포함 · 분 단위로 맞춘 시각 기준).

    Returns:
        `(startTime, endTime)` — 분 맞춤의 반올림 폭만큼 앞뒤로 넓힌 값.

    Note:
        거래소는 정산을 정각보다 몇 ms 늦게 찍는다(2026-12-04 실측 — 같은 정산에 + 1 ms 251 줄 ·
        + 6 ms 574 줄 · 정각에 찍힌 줄 0). `endTime` 을 정각으로 주면 그 정산이 통째로 안 온다 —
        받은 뒤 분으로 맞추는 것만으로는 못 건진다. 넓혀 물은 뒤 `settle_minute_ms` 로 맞춘 시각이
        창 안인 줄만 쓴다(창이 분 단위가 아닐 때 창 밖 정산이 딸려 오지 않게).
    """
    return _ms_at(start) - _STAMP_EARLY_MS, _ms_at(end) + _STAMP_LATE_MS


def settle_minute_ms(stamped_ms: int) -> int:
    """찍힌 ms 를 정산 시각(분 단위 ms)으로 맞춘다 — 30 초를 더해 분으로 내린다(연구 자료와 같게).

    Args:
        stamped_ms: 거래소가 찍은 정산 시각(ms).

    Returns:
        분 단위 ms.
    """
    return (stamped_ms + 30_000) // 60_000 * 60_000


def parse_daily_bars(rows: list[Any], q: date) -> dict[date, tuple[float, float, float]]:
    """Klines 1d 응답 → `{UTC 날: (거래대금, 고가, 종가)}` — q 전에 닫힌 봉만.

    거래대금은 순위 재료 · 고가 · 종가는 약한 반 규칙의 고점 거리 재료
    (T1162 ⑦ · 같은 응답이라 호출이 늘지 않는다).

    Args:
        rows: `/fapi/v1/klines` 응답 배열
            (열 0 = 시작 ms · 2 = 고가 · 4 = 종가 · 6 = 마감 ms · 7 = quote volume).
        q: 분기 첫날.

    Returns:
        닫힌 일봉의 값.

    Raises:
        UniverseSourceError: 행 모양이 틀렸을 때(조용히 건너뛰지 않는다).
    """
    cut = _ms(q)
    out: dict[date, tuple[float, float, float]] = {}
    for raw in rows:
        try:
            row = cast("list[Any]", raw)
            open_ms, close_ms, quote = int(row[0]), int(row[6]), float(row[7])
            high, close = float(row[2]), float(row[4])
        except (TypeError, ValueError, IndexError) as exc:
            raise UniverseSourceError(f"klines 행 모양이 틀렸다: {raw!r:.80}") from exc
        if close_ms >= cut:
            continue
        out[datetime.fromtimestamp(open_ms / 1000, tz=UTC).date()] = (quote, high, close)
    return out


def parse_daily_quotes(rows: list[Any], q: date) -> dict[date, float]:
    """Klines 1d 응답 → `{UTC 날: 결제 통화 거래대금}` — q 전에 닫힌 봉만.

    Args:
        rows: `/fapi/v1/klines` 응답 배열(열 0 = 시작 ms · 6 = 마감 ms · 7 = quote volume).
        q: 분기 첫날.

    Returns:
        닫힌 일봉의 거래대금.

    Raises:
        UniverseSourceError: 행 모양이 틀렸을 때(조용히 건너뛰지 않는다).
    """
    cut = _ms(q)
    out: dict[date, float] = {}
    for raw in rows:
        try:
            row = cast("list[Any]", raw)
            open_ms, close_ms, quote = int(row[0]), int(row[6]), float(row[7])
        except (TypeError, ValueError, IndexError) as exc:
            raise UniverseSourceError(f"klines 행 모양이 틀렸다: {raw!r:.80}") from exc
        if close_ms >= cut:
            continue
        out[datetime.fromtimestamp(open_ms / 1000, tz=UTC).date()] = quote
    return out


class BinanceUniverseSource:
    """순위 재료 읽기 — 심볼 목록 한 번 + 심볼마다 일봉 한 번.

    Note:
        호출량은 코인 무기한 ≈ 660 x 가중치 2 ≈ 1,320 / 분기. `pace_s` 간격(기본 0.25 초 =
        초당 4 회)으로 늦추고, 헤더로 잰 분당 사용량이 한도의 `pause_ratio` 를 넘으면 쉰다.
        리더 루프 밖(엔진)에서 돈다.
    """

    def __init__(
        self,
        client: BinanceClient,
        *,
        pace_s: float = 0.25,
        pause_ratio: float = 0.6,
        max_tries: int = 4,
    ) -> None:
        """클라이언트와 속도를 받는다.

        Args:
            client: 바이낸스 공개 클라이언트(실거래 주소 · 키 없음).
            pace_s: 호출 사이 최소 간격(초).
            pause_ratio: 분당 가중치가 한도의 이 비율을 넘으면 쉰다.
            max_tries: 심볼 하나의 재시도 횟수(클라이언트 자체 재시도 위에). 거절 상태
                (`REFUSED_STATUSES` · 403 · 418)는 이 횟수와 무관하게 한 번만 보낸다.
        """
        self._client = client
        self._pace_s = pace_s
        self._pause_ratio = pause_ratio
        self._max_tries = max_tries
        self.weight_max = 0
        self.calls = 0
        self.invalid_status: list[str] = []
        """봉 조회를 상태 때문에 거절당한 심볼 — 스냅샷 출처에 남긴다."""

    async def aclose(self) -> None:
        """클라이언트 연결을 닫는다."""
        await self._client.aclose()

    async def _get(
        self, path: str, params: dict[str, str] | None = None
    ) -> list[Any] | dict[str, Any]:
        for attempt in range(1, self._max_tries + 1):
            used = peak_used_1m("BINANCE")
            self.weight_max = max(self.weight_max, used)
            if used > self._pause_ratio * _MINUTE_WEIGHT:
                await asyncio.sleep(15.0)
            await asyncio.sleep(self._pace_s)
            try:
                self.calls += 1
                return await self._client.get_json(path, params)
            except BinanceApiError as exc:
                # 2026-11-04 G3 실측 — 상장 전 심볼(GAIBUSDT)은 400 `-1122 Invalid symbol status`.
                #    다시 물어도 같은 답이라 재시도 안 함(실패로 세면 분기 스냅샷이 통째로 막힌다).
                if exc.status_code == 400 and "-1122" in str(exc):
                    raise InvalidSymbolStatusError(f"{path} {params} — {exc}") from exc
                # 거절(방화벽 403 · IP 차단 418)은 다시 보내지 않는다 — 몇 초 뒤 같은 호출도 같은
                #    답이고(실서버 실측: 403 뒤 몇 분은 첫 호출부터 403) 두드릴수록 막힘이 길어진다.
                #    종목마다 도는 작업이 막힌 동안 종목 하나에 네 번씩 두드리던 것을 없앤다(T1222).
                refused = exc.status_code in REFUSED_STATUSES
                if attempt == self._max_tries or refused:
                    # 이유(상태 · 본문)를 앞에 둔다 — 기록이 글 앞부분만 남겨도 안 묻히게.
                    raise UniverseSourceError(
                        f"{path} — {exc} · 요청 {params}",
                        status_code=exc.status_code,
                        retry_after_s=exc.retry_after_s,
                        exc_type=exc.exc_type,
                    ) from exc
                await asyncio.sleep(2.0**attempt)
        raise UniverseSourceError(f"{path} 재시도 소진")  # pragma: no cover - 위에서 끝난다

    async def perpetual_symbols(self) -> tuple[PerpSymbol, ...]:
        """USDT-M 전 심볼(상태 무관) — `exchangeInfo`.

        Returns:
            심볼들(이름 순).

        Raises:
            UniverseSourceError: 응답을 못 받았거나 모양이 틀렸을 때.
        """
        body = await self._get("/fapi/v1/exchangeInfo")
        if not isinstance(body, dict) or not isinstance(body.get("symbols"), list):
            raise UniverseSourceError("exchangeInfo 모양이 틀렸다")
        out: list[PerpSymbol] = []
        for raw in cast("list[dict[str, Any]]", body["symbols"]):
            onboard = raw.get("onboardDate")
            try:
                onboard_ms = int(onboard) if onboard not in (None, "") else None
            except (TypeError, ValueError):
                onboard_ms = None
            out.append(
                PerpSymbol(
                    symbol=str(raw.get("symbol", "")),
                    status=str(raw.get("status", "")),
                    contract_type=str(raw.get("contractType", "")),
                    underlying_type=str(raw.get("underlyingType", "")),
                    quote_asset=str(raw.get("quoteAsset", "")),
                    onboard_ms=onboard_ms,
                )
            )
        out.sort(key=lambda s: s.symbol)
        return tuple(out)

    async def listed_symbols(self) -> dict[str, date | None]:
        """코인 무기한 · 결제 USDT · 이름이 `…USDT` 인 심볼(상태 무관) → 상장 날 (T1045 순위 폭).

        Returns:
            `{심볼: 상장 UTC 날 | None}`. 상태(`TRADING` · `SETTLING` …)를 거르지 않는다 — 폐지
            직전 종목도 순위 창 안 거래대금이 있으면 순위에 든다(과거 표와 같은 모집단).

        Raises:
            UniverseSourceError: 목록을 못 받았을 때(부분 목록을 돌려주지 않는다).
        """
        return {
            s.symbol: s.listed_day
            for s in await self.perpetual_symbols()
            if s.is_coin_perpetual
            and s.quote_asset == "USDT"
            and s.symbol.isascii()
            and s.symbol.endswith("USDT")
        }

    async def hourly_rows(
        self, symbol: str, start: datetime, end: datetime
    ) -> list[tuple[datetime, Decimal, Decimal]]:
        """심볼 하나의 `[start, end)` 에 시작한 1H 봉 `(시작, 종가, 거래량)` — 닫힌 봉만 (T1045).

        Args:
            symbol: 바이낸스 이름.
            start: 첫 봉 시작(포함 · UTC).
            end: 끝(제외 · UTC) — 이 시각에 닫히는 봉까지 든다. 부르는 쪽이 `end` 가 지난 뒤에
                부른다(봉 마감 시각 = 다음 봉 시작).

        Returns:
            봉 열(오름차순). 봉이 없으면 빈 열(상장 전 · 폐지 뒤는 정상).

        Raises:
            UniverseSourceError: 재시도 뒤에도 못 받았거나 행 모양이 틀렸을 때.

        Note:
            한 요청에 최대 1,500 봉 — 그보다 긴 구간은 이어 받는다. 가중치: 봉 500 ~ 1,000 개 = 5.
        """
        hour_ms = 3_600_000
        cursor, stop = _ms_at(start), _ms_at(end)
        out: list[tuple[datetime, Decimal, Decimal]] = []
        while cursor < stop:
            want = min(1500, (stop - cursor) // hour_ms)
            if want <= 0:
                break
            try:
                body = await self._get(
                    "/fapi/v1/klines",
                    {
                        "symbol": symbol,
                        "interval": "1h",
                        "startTime": str(cursor),
                        "endTime": str(stop - 1),
                        "limit": str(want),
                    },
                )
            except InvalidSymbolStatusError:
                self.invalid_status.append(symbol)
                return out
            if not isinstance(body, list):
                raise UniverseSourceError(f"{symbol} klines 모양이 틀렸다")
            if not body:
                break
            last = cursor
            for raw in body:
                try:
                    row = cast("list[Any]", raw)
                    open_ms = int(row[0])
                    close = Decimal(str(row[4]))
                    volume = Decimal(str(row[5]))
                except (TypeError, ValueError, IndexError, ArithmeticError) as exc:
                    raise UniverseSourceError(f"klines 행 모양이 틀렸다: {raw!r:.80}") from exc
                if cursor <= open_ms < stop:
                    out.append((datetime.fromtimestamp(open_ms / 1000, tz=UTC), close, volume))
                last = max(last, open_ms)
            cursor = last + hour_ms
        return out

    async def _one_hour(
        self, symbol: str, start_ms: int
    ) -> tuple[datetime, Decimal, Decimal] | None:
        """`start_ms` 이후 첫 1H 봉 `(시작, 종가, 거래량)` — 없으면 None(T1052).

        가중치 1(`limit=1`). 상장 전 심볼(`-1122`)은 봉이 없다는 답이라 None 이다.
        """
        try:
            body = await self._get(
                "/fapi/v1/klines",
                {"symbol": symbol, "interval": "1h", "startTime": str(start_ms), "limit": "1"},
            )
        except InvalidSymbolStatusError:
            self.invalid_status.append(symbol)
            return None
        if not isinstance(body, list):
            raise UniverseSourceError(f"{symbol} klines 모양이 틀렸다")
        if not body:
            return None
        try:
            row = cast("list[Any]", body[0])
            open_ms = int(row[0])
            close = Decimal(str(row[4]))
            volume = Decimal(str(row[5]))
        except (TypeError, ValueError, IndexError, ArithmeticError) as exc:
            raise UniverseSourceError(f"klines 행 모양이 틀렸다: {body[0]!r:.80}") from exc
        return datetime.fromtimestamp(open_ms / 1000, tz=UTC), close, volume

    async def first_hour(self, symbol: str) -> tuple[datetime, Decimal, Decimal] | None:
        """심볼의 **첫** 1H 봉 `(시작, 종가, 거래량)` — 상장 시각 재료 (T1052).

        Args:
            symbol: 바이낸스 이름.

        Returns:
            첫 봉. 봉이 없으면(상장 전) None.

        Raises:
            UniverseSourceError: 재시도 뒤에도 못 받았거나 행 모양이 틀렸을 때.

        Note:
            `startTime=0` 이면 거래소가 가진 가장 이른 봉을 준다(가중치 1). 같은 이름으로 다시
            상장한 심볼은 거래소가 새 상장 뒤 봉만 내준다(옛 봉은 API 에 없다 — T1052 §4 실측).
        """
        return await self._one_hour(symbol, 0)

    async def hour_at(self, symbol: str, at: datetime) -> tuple[Decimal, Decimal] | None:
        """`at` 에 시작한 1H 봉 `(종가, 거래량)` — 그 시각 봉이 없으면 None (T1052).

        Args:
            symbol: 바이낸스 이름.
            at: 봉 시작(UTC · 정시).

        Returns:
            종가 · 거래량. 그 시각에 시작한 봉이 없으면(뒤 봉만 있음 · 상장 전) None.

        Raises:
            UniverseSourceError: 재시도 뒤에도 못 받았거나 행 모양이 틀렸을 때.
        """
        got = await self._one_hour(symbol, _ms_at(at))
        if got is None or got[0] != at:
            return None
        return got[1], got[2]

    async def funding_symbols(self) -> tuple[str, ...]:
        """코인 무기한 · 결제 USDT 심볼 전부(상태 무관 · 이름 글자 무관) — 정산 펀딩 모집단 (T1060).

        Returns:
            이름 순 심볼들.

        Raises:
            UniverseSourceError: 목록을 못 받았을 때(부분 목록을 돌려주지 않는다).

        Note:
            `listed_symbols` 와 달리 ASCII 가 아닌 이름도 넣는다 — 펀딩 모집단은 그 정산에 펀딩이
            있던 코인 무기한 전부다(연구 표와 같은 모집단 · 이름 끝 `USDT` 만 본다).
        """
        return tuple(
            s.symbol
            for s in await self.perpetual_symbols()
            if s.is_coin_perpetual and s.quote_asset == "USDT" and s.symbol.endswith("USDT")
        )

    async def funding_excluded(self) -> tuple[str, ...]:
        """코인 무기한이 **아닌** USDT-M 심볼(지수 · 전통 자산) — 아카이브에서 뺀다 (T1060).

        Returns:
            이름 순 심볼들. 지금 목록에 없는(오래전 폐지) 심볼은 모른다 — 부르는 쪽이 코인으로 본다
            (전통 자산 무기한은 최근 상품이라 지금 목록에 있다).

        Raises:
            UniverseSourceError: 목록을 못 받았을 때.
        """
        return tuple(s.symbol for s in await self.perpetual_symbols() if not s.is_coin_perpetual)

    async def funding_history(
        self, symbol: str, start: datetime, end: datetime
    ) -> list[tuple[datetime, Decimal]]:
        """심볼 하나의 `[start, end]` 정산 펀딩 `(정산 시각 · 요율)` — 오름차순 (T1060).

        Args:
            symbol: 바이낸스 이름.
            start: 첫 정산(포함 · UTC).
            end: 마지막 정산(포함 · UTC).

        Returns:
            정산 열. 상장 전 · 폐지 뒤 · 상태 때문에 거절된 심볼은 빈 열(정상).

        Raises:
            UniverseSourceError: 재시도 뒤에도 못 받았거나 행 모양이 틀렸을 때.

        Note:
            `/fapi/v1/fundingRate` — 한 요청 최대 1,000 건이라 이어 받는다. 정산 시각은 거래소가 몇
            ms 늦게 찍어 분 단위로 맞춘다(연구 자료와 같게). 그래서 창도 그 반올림 폭만큼 넓혀
            묻는다(`funding_ask_window` · 전 종목 길과 같은 규칙) — `endTime` 을 정각으로 물으면
            `end` 정각의 정산이 안 왔다(T1172 · 2026-12-04 실측). 분으로 맞춘 시각이 `[start, end]`
            밖인 줄은 버린다. 이 길의 호출 한도는 IP 마다 5 분 500 번이다 — 부르는 쪽이 `pace_s` 를
            그에 맞춘다(작업 설정).
        """
        low, high = _ms_at(start), _ms_at(end)
        cursor, stop = funding_ask_window(start, end)
        out: list[tuple[datetime, Decimal]] = []
        seen: set[datetime] = set()
        while cursor <= stop:
            try:
                body = await self._get(
                    "/fapi/v1/fundingRate",
                    {
                        "symbol": symbol,
                        "startTime": str(cursor),
                        "endTime": str(stop),
                        "limit": "1000",
                    },
                )
            except InvalidSymbolStatusError:
                self.invalid_status.append(symbol)
                return out
            if not isinstance(body, list):
                raise UniverseSourceError(f"{symbol} fundingRate 모양이 틀렸다")
            if not body:
                break
            last = cursor
            for raw in body:
                try:
                    row = cast("dict[str, Any]", raw)
                    at_ms = int(row["fundingTime"])
                    rate = Decimal(str(row["fundingRate"]))
                except (TypeError, ValueError, KeyError, ArithmeticError) as exc:
                    raise UniverseSourceError(f"fundingRate 행 모양이 틀렸다: {raw!r:.80}") from exc
                last = max(last, at_ms)
                minute = settle_minute_ms(at_ms)
                if not low <= minute <= high:
                    continue
                at = datetime.fromtimestamp(minute / 1000, tz=UTC)
                if at in seen:
                    continue
                seen.add(at)
                out.append((at, rate))
            if len(body) < 1000:
                break
            cursor = last + 1
        out.sort(key=lambda item: item[0])
        return out

    async def funding_pages(
        self, start: datetime, end: datetime
    ) -> AsyncIterator[list[tuple[str, datetime, Decimal]]]:
        """전 종목의 `[start, end]` 정산 펀딩을 쪽마다 — `(심볼 · 정산 시각 · 요율)` (T1172).

        Args:
            start: 첫 정산(포함 · UTC · 분 단위로 맞춘 시각 기준).
            end: 마지막 정산(포함 · UTC · 분 단위로 맞춘 시각 기준).

        Yields:
            한 쪽의 줄들. 거래소가 가진 **모든** 무기한(코인이 아닌 계약 · 다른 결제 통화 포함)이
            섞여 온다 — 모집단은 부르는 쪽이 고른다. 같은 `(심볼, 찍힌 ms)` 줄은 한 번만 준다.

        Raises:
            UniverseSourceError: 못 받았거나 · 행 모양이 틀렸거나 · 시각 순서가 아니거나 · 찍힌 ms
                하나에 한 쪽을 넘는 줄이 있어 시각으로 쪽을 넘길 수 없을 때. 그때까지 준 쪽은 부분
                자료다 — 부르는 쪽이 버리고 심볼별 길로 물러선다.

        Note:
            `/fapi/v1/fundingRate` 를 심볼 없이 부른다 — 정산 하나(전 종목 약 800 줄)가 호출 한 번에
            온다(심볼마다 부르면 수백 번 · 그 꼴이 실서버 IP 에서 403 으로 거절당했다 · 2026-12-04).
            응답으로 확인한 규칙(2026-12-04 공개 응답 실측 — 호출 스무 번):

            - 차례 = 찍힌 ms 오름차순 · 같은 ms 안은 심볼 이름순(두 번 불러 같은 차례).
            - `startTime` · `endTime` 둘 다 **포함**. `limit` 은 1,000 까지(1,500 은 7 줄만 왔다).
            - 정산 시각은 정각보다 몇 ms 늦게 찍힌다(같은 정산에 +1 ms 251 줄 · +6 ms 574 줄) —
              `endTime` 을 정각으로 주면 그 정산이 통째로 빠진다. 그래서 창 끝을 분 맞춤의 반올림
              폭만큼 넓혀 묻는다(`_STAMP_LATE_MS`).
            - 쪽이 ms 묶음 중간에서 끊긴다(438 줄 묶음 가운데 120 줄만 온 쪽이 있었다) — 다음 쪽을
              `마지막 ms + 1` 부터 물으면 남은 318 줄이 빠진다. 그래서 **마지막 ms 부터 다시**(포함)
              묻고 이미 준 `(심볼, ms)` 는 거른다.
        """
        low, high = _ms_at(start), _ms_at(end)
        cursor, stop = funding_ask_window(start, end)
        given: set[str] = set()  # 커서 ms 에서 이미 준 심볼(다음 쪽이 그 ms 부터 다시 온다)
        for _ in range(_FUNDING_MAX_PAGES):
            body = await self._get(
                "/fapi/v1/fundingRate",
                {"startTime": str(cursor), "endTime": str(stop), "limit": str(_FUNDING_PAGE)},
            )
            if not isinstance(body, list):
                raise UniverseSourceError("fundingRate(전 종목) 모양이 틀렸다")
            page: list[tuple[str, datetime, Decimal]] = []
            last = cursor
            at_last: set[str] = set(given)
            for raw in body:
                try:
                    row = cast("dict[str, Any]", raw)
                    symbol = str(row["symbol"])
                    at_ms = int(row["fundingTime"])
                    rate = Decimal(str(row["fundingRate"]))
                except (TypeError, ValueError, KeyError, ArithmeticError) as exc:
                    raise UniverseSourceError(f"fundingRate 행 모양이 틀렸다: {raw!r:.80}") from exc
                if at_ms < last:
                    # 쪽 넘김의 전제(시각 오름차순)가 깨졌다 — 빠진 줄을 모른 채 넘기지 않는다.
                    raise UniverseSourceError(
                        f"fundingRate(전 종목) 가 시각 순서가 아니다: {at_ms} < {last}"
                    )
                if at_ms > last:
                    last = at_ms
                    at_last = set()
                elif symbol in at_last:
                    continue  # 앞 쪽이 이미 준 줄(커서 ms) · 같은 쪽 안 겹침
                at_last.add(symbol)
                minute = settle_minute_ms(at_ms)
                if low <= minute <= high:
                    page.append((symbol, datetime.fromtimestamp(minute / 1000, tz=UTC), rate))
            if page:
                yield page
            if len(body) < _FUNDING_PAGE:
                return
            if last == cursor:
                # 가득 찬 쪽이 전부 커서 ms — 다시 물어도 같은 쪽이 온다(시각으로는 못 넘긴다).
                raise UniverseSourceError(
                    f"fundingRate(전 종목) 한 ms({last})의 줄이 한 쪽({_FUNDING_PAGE})을 넘는다"
                )
            cursor, given = last, at_last
        raise UniverseSourceError(f"fundingRate(전 종목) 쪽 수가 {_FUNDING_MAX_PAGES} 를 넘었다")

    async def funding_histories(
        self, symbols: Collection[str], start: datetime, end: datetime
    ) -> dict[str, list[tuple[datetime, Decimal]]]:
        """여러 심볼의 정산 펀딩을 전 종목 길로 한 번에 — 심볼마다 `funding_history` 와 같은 줄.

        Args:
            symbols: 바이낸스 이름들(시장 상태 발동 사건의 순위 문 등).
            start: 첫 정산(포함 · UTC).
            end: 마지막 정산(포함 · UTC).

        Returns:
            `{심볼: [(정산 시각, 요율)] 오름차순}` — 물은 심볼은 모두 열쇠로 든다. 창 안에
            정산이 없는 심볼(상장 전 · 폐지 뒤)은 빈 열이다(심볼별 길과 같다).

        Raises:
            UniverseSourceError: 전 종목 길을 끝까지 못 받았을 때(`funding_pages`). 받은 일부는
                돌려주지 않는다 — 부분 자료로 고르지 않게(#8).

        Note:
            심볼마다 `/fapi/v1/fundingRate?symbol=` 을 부르면 수백 번이다 — 그 꼴이 실서버 IP 에서
            403 으로 거절당했다(정산 작업 2026-12-04 · 시장 상태 발동 작업 2026-12-05 ~ 06: 1 분에
            심볼 백수십 개를 받은 뒤 403 · 그 뒤 몇 분은 첫 호출부터 403). 이 길은 창 48 시간이면
            호출 열두 번 안팎이다(닷새 창 31 번 실측 · T1172 에서 비례). 심볼별 길과 같은 줄이 되는
            까닭:

            - 창 · 분 맞춤 규칙이 같다(`funding_ask_window` · `settle_minute_ms` · 맞춘 시각이 창
              밖이면 버림 — 둘 다 `funding_pages` · `funding_history` 안에서 같은 함수로 한다).
            - 같은 심볼 · 같은 분의 줄이 둘이면 먼저 온 것만 든다. 두 길 모두 찍힌 ms 오름차순으로
              오므로 "먼저" 가 같은 줄이다(`funding_history` 의 `seen`).
            - 끝에 시각으로 다시 정렬한다(`funding_history` 와 같은 안정 정렬).

            다른 점 하나: 심볼별 길은 거래소가 상태로 거절한 심볼(`-1122`)을 빈 열로 두지만 전 종목
            길에는 그런 거절이 없다 — 거래소가 낸 줄은 그대로 든다.
        """
        wanted = frozenset(symbols)
        out: dict[str, list[tuple[datetime, Decimal]]] = {name: [] for name in sorted(wanted)}
        seen: set[tuple[str, datetime]] = set()
        async for page in self.funding_pages(start, end):
            for symbol, at, rate in page:
                if symbol not in wanted or (symbol, at) in seen:
                    continue
                seen.add((symbol, at))
                out[symbol].append((at, rate))
        for rows in out.values():
            rows.sort(key=lambda item: item[0])
        return out

    async def daily_quotes(self, symbol: str, q: date, lookback_days: int) -> dict[date, float]:
        """심볼 하나의 [q - lookback - 1 일, q) 닫힌 일봉 거래대금.

        Args:
            symbol: 바이낸스 이름.
            q: 분기 첫날.
            lookback_days: 순위 창 길이(일).

        Returns:
            `{UTC 날: 거래대금}` — 봉이 없으면 빈 사전(신규 · 폐지 종목은 정상).

        Raises:
            UniverseSourceError: 재시도 뒤에도 못 받았을 때.
        """
        return {d: v[0] for d, v in (await self.daily_bars(symbol, q, lookback_days)).items()}

    async def daily_bars(
        self, symbol: str, q: date, lookback_days: int
    ) -> dict[date, tuple[float, float, float]]:
        """심볼 하나의 [q - lookback - 1 일, q) 닫힌 일봉 — `(거래대금, 고가, 종가)`.

        Args:
            symbol: 바이낸스 이름.
            q: 분기 첫날.
            lookback_days: 순위 창 길이(일).

        Returns:
            `{UTC 날: (거래대금, 고가, 종가)}` — 봉이 없으면 빈 사전(신규 · 폐지 종목은 정상).

        Raises:
            UniverseSourceError: 재시도 뒤에도 못 받았을 때.
        """
        start = q - timedelta(days=lookback_days + 1)
        try:
            body = await self._get(
                "/fapi/v1/klines",
                {
                    "symbol": symbol,
                    "interval": "1d",
                    "startTime": str(_ms(start)),
                    "endTime": str(_ms(q) - 1),
                    "limit": str(min(1500, lookback_days + 5)),
                },
            )
        except InvalidSymbolStatusError:
            self.invalid_status.append(symbol)
            return {}
        if not isinstance(body, list):
            raise UniverseSourceError(f"{symbol} klines 모양이 틀렸다")
        return parse_daily_bars(body, q)

    async def last_prices(self) -> dict[str, float]:
        """`{심볼: 최근 체결가}` — 이름 사슬 가격비 검사용.

        `/fapi/v1/ticker/price` 한 번 · 가중치 2.

        Raises:
            UniverseSourceError: 응답을 못 받았거나 모양이 틀렸을 때.
        """
        body = await self._get("/fapi/v1/ticker/price")
        if not isinstance(body, list):
            raise UniverseSourceError("ticker/price 모양이 틀렸다")
        out: dict[str, float] = {}
        for raw in cast("list[dict[str, Any]]", body):
            try:
                out[str(raw["symbol"])] = float(raw["price"])
            except (KeyError, TypeError, ValueError):
                continue
        return out
