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
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any, cast

from updown.common.logging.setup import get_logger
from updown.marketdata.binance.client import BinanceApiError, BinanceClient
from updown.marketdata.ratelimit import peak_used_1m

_logger = get_logger("marketdata.binance.universe_source")

_MINUTE_WEIGHT = 2400
"""바이낸스 IP 분당 가중치 한도(실측 2026-11-03 · `probe_binance_public.sh`)."""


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
            max_tries: 심볼 하나의 재시도 횟수(클라이언트 자체 재시도 위에).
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
                if attempt == self._max_tries:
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
            ms 늦게 찍는 일이 있어 분 단위로 맞춘다(연구 자료와 같게). 이 길의 호출 한도는 IP 마다
            5 분 500 번이다 — 부르는 쪽이 `pace_s` 를 그에 맞춘다(작업 설정).
        """
        cursor, stop = _ms_at(start), _ms_at(end)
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
                minute = (at_ms + 30_000) // 60_000 * 60_000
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
