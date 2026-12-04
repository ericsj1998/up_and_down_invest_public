"""바이낸스 USDT-M 정산 펀딩 **공개 월간 아카이브** 읽기 — 폐지 계약 포함 · 키 없음 (T1060).

정산 펀딩 작업(`orchestration.rebalancer.funding_job`)이 처음 한 번 순위 창(선언 `window_days`)을
채울 때 쓴다. 공개 API(`/fapi/v1/fundingRate`)는 **지금 목록에 있는 심볼**의 이력만 주므로, 그 사이
폐지된 심볼이 빠진 가운데값이 된다(생존 편향). 월간 아카이브는 폐지 심볼도 남아 있고 그 정산의 간격
칸까지 있다.

주소: 목록 = S3 목록(`?delimiter=/&prefix=data/futures/um/monthly/fundingRate/`) · 파일 =
`data/futures/um/monthly/fundingRate/<SYM>/<SYM>-fundingRate-YYYY-MM.zip`(열 `calc_time,
funding_interval_hours,last_funding_rate`). 그 달에 상장 전 · 폐지 뒤인 심볼은 404 다(정상).

🔴 조용히 넘기지 않는다(규칙 #8) — 404 가 아닌 실패는 예외로 올린다. 부르는 쪽이 그 달 줄을 안 적고
다음에 다시 한다. 개인 정보를 싣지 않는다(일반 User-Agent).
"""

from __future__ import annotations

import asyncio
import io
import re
import zipfile
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation

from updown.common.http.outbound import Outbound, OutboundError, RetryPolicy

ARCHIVE_BASE = "https://data.binance.vision"
LIST_BASE = "https://s3-ap-northeast-1.amazonaws.com/data.binance.vision"
PREFIX = "data/futures/um/monthly/fundingRate/"
USER_AGENT = "Mozilla/5.0"
"""일반 이름 — 개인 정보 · 제품 이름을 싣지 않는다."""

ArchiveRow = tuple[datetime, Decimal, Decimal | None]
"""`(정산 시각 · 분 단위로 맞춤, 요율, 정산 간격 시간 | None)`."""


class FundingArchiveError(RuntimeError):
    """아카이브를 못 읽었다(404 아님) — 그 달 줄을 안 적는다."""


def parse_month_zip(blob: bytes) -> list[ArchiveRow]:
    """월간 zip → 정산 열(오름차순 · 같은 분은 처음 것).

    Args:
        blob: zip 바이트.

    Returns:
        정산 열. 머리 줄 · 숫자가 아닌 줄은 건너뛴다.

    Raises:
        FundingArchiveError: zip 이 아니거나 비었거나 요율 칸을 못 읽을 때.

    Note:
        `calc_time` 은 ms(가끔 µs) 이고 정시에서 몇 ms 벗어나 찍히는 줄이 있어 분 단위로 맞춘다(연구
        자료와 같다). 간격 칸이 비면 None(부르는 쪽이 앞 정산과의 차로 읽는다).
    """
    try:
        with zipfile.ZipFile(io.BytesIO(blob)) as packed:
            names = packed.namelist()
            if not names:
                raise FundingArchiveError("빈 zip")
            text = packed.read(names[0]).decode("utf-8", errors="replace")
    except zipfile.BadZipFile as exc:
        raise FundingArchiveError(f"zip 이 아니다: {exc}") from exc
    seen: set[datetime] = set()
    out: list[ArchiveRow] = []
    for line in text.splitlines():
        cells = line.split(",")
        if len(cells) < 3 or not cells[0].strip().isdigit():
            continue
        stamp = int(cells[0])
        if stamp > 10**14:
            stamp //= 1000
        minute = (stamp + 30_000) // 60_000 * 60_000
        at = datetime.fromtimestamp(minute / 1000, tz=UTC)
        try:
            rate = Decimal(cells[2].strip())
            hours = Decimal(cells[1].strip()) if cells[1].strip() else None
        except InvalidOperation as exc:
            raise FundingArchiveError(f"행 모양이 틀렸다: {line[:80]}") from exc
        if at in seen:
            continue
        seen.add(at)
        out.append((at, rate, hours))
    out.sort(key=lambda row: row[0])
    return out


def parse_prefixes(xml: str) -> tuple[list[str], str | None]:
    """S3 목록 응답 → (심볼 이름들, 다음 표식 | None)."""
    names = [
        item[len(PREFIX) :].strip("/")
        for item in re.findall(r"<Prefix>([^<]+)</Prefix>", xml)
        if item.startswith(PREFIX) and item != PREFIX
    ]
    truncated = "<IsTruncated>true</IsTruncated>" in xml
    nxt = re.search(r"<NextMarker>([^<]*)</NextMarker>", xml)
    return names, (nxt.group(1) if truncated and nxt else None)


class BinanceFundingArchive:
    """월간 정산 펀딩 아카이브 — 목록 한 번 + 심볼 · 달마다 파일 하나.

    Note:
        호출량은 심볼 약 700 x 창의 달 수(대개 404 로 바로 끝난다 · 작은 파일). `pace_s`
        간격으로 늦춘다. 바이낸스 API 한도와 따로 센다(정적 파일 저장소).
    """

    def __init__(self, http: Outbound, *, pace_s: float = 0.05) -> None:
        """연결과 속도를 받는다.

        Args:
            http: 아웃바운드 연결(재시도는 429 · 5xx 만).
            pace_s: 요청 사이 최소 간격(초).
        """
        self._http = http
        self._pace_s = pace_s
        self.calls = 0

    async def aclose(self) -> None:
        """연결을 닫는다."""
        await self._http.aclose()

    async def symbols(self) -> tuple[str, ...]:
        """아카이브에 펀딩 폴더가 있는 심볼 전부(폐지 포함 · 이름 순).

        Raises:
            FundingArchiveError: 목록을 못 받았을 때(부분 목록을 돌려주지 않는다).
        """
        out: list[str] = []
        marker: str | None = ""
        while marker is not None:
            params = {"delimiter": "/", "prefix": PREFIX}
            if marker:
                params["marker"] = marker
            text = await self._get_text(f"{LIST_BASE}", params)
            if text is None:
                raise FundingArchiveError("아카이브 목록이 404")
            names, marker = parse_prefixes(text)
            out += names
        return tuple(sorted(set(out)))

    async def month(self, symbol: str, year: int, month: int) -> list[ArchiveRow] | None:
        """심볼 하나 · 달 하나의 정산 열 — 그 달 파일이 없으면 None(상장 전 · 폐지 뒤 · 아직 안 냄).

        Raises:
            FundingArchiveError: 404 가 아닌 실패 · 파일 모양이 틀렸을 때.
        """
        url = f"{ARCHIVE_BASE}/{PREFIX}{symbol}/{symbol}-fundingRate-{year:04d}-{month:02d}.zip"
        blob = await self._get_bytes(url)
        return None if blob is None else parse_month_zip(blob)

    async def _get_text(self, url: str, params: dict[str, str]) -> str | None:
        blob = await self._get_bytes(url, params)
        return None if blob is None else blob.decode("utf-8", errors="replace")

    async def _get_bytes(self, url: str, params: dict[str, str] | None = None) -> bytes | None:
        if self._pace_s > 0:
            await asyncio.sleep(self._pace_s)
        self.calls += 1
        try:
            response = await self._http.request("GET", url, params=params)
        except OutboundError as exc:
            raise FundingArchiveError(f"아카이브 받기 실패: {exc}") from exc
        if response.status_code == 404:
            return None
        if response.status_code != 200:
            raise FundingArchiveError(f"아카이브 응답 {response.status_code}: {url[-80:]}")
        return response.content


def new_funding_archive(*, pace_s: float = 0.05, timeout_s: float = 30.0) -> BinanceFundingArchive:
    """아카이브 읽개 하나 — 부르는 쪽이 닫는다(`await archive.aclose()`).

    Args:
        pace_s: 요청 사이 최소 간격(초).
        timeout_s: 요청 타임아웃(초).

    Returns:
        읽개(키 없음 · 공개 정적 파일).
    """
    http = Outbound(
        "BINANCE_ARCHIVE",
        timeout=timeout_s,
        headers={"User-Agent": USER_AGENT},
        policy=RetryPolicy(max_retries=3, retriable=frozenset({429, 500, 502, 503, 504})),
    )
    return BinanceFundingArchive(http, pace_s=pace_s)


__all__ = [
    "ARCHIVE_BASE",
    "ArchiveRow",
    "BinanceFundingArchive",
    "FundingArchiveError",
    "new_funding_archive",
    "parse_month_zip",
    "parse_prefixes",
]
