"""T1222 — 공개 원천 읽개: 거절(방화벽 403 · IP 차단 418)은 다시 보내지 않는다 (플랫폼 장치).

종목마다 도는 작업(순위 폭 · 순위 문 · 분기 순위 · 코인 펀딩 읽기)이 이 읽개를 지난다. 막힌 동안
호출 하나를 네 번씩 두드리면 막힘이 길어진다 — 기다리면 풀리는 실패(시간 초과 · 5xx · 429)만
다시 보낸다. 값은 장치를 재는 중립 값이다.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from typing import Any, cast

import pytest

from updown.common.http.outbound import DEFAULT_RETRIABLE, REFUSED_STATUSES
from updown.marketdata.binance import universe_source
from updown.marketdata.binance.client import BinanceApiError
from updown.marketdata.binance.universe_source import BinanceUniverseSource, UniverseSourceError

T0 = datetime(2026, 3, 1, tzinfo=UTC)


class _Refusing:
    """공개 클라이언트 자리 — 늘 같은 상태로 실패하고 부른 수를 센다."""

    def __init__(self, status: int | None, text: str = "refused") -> None:
        self.status = status
        self.text = text
        self.calls = 0

    async def get_json(self, path: str, params: dict[str, str] | None = None) -> Any:
        del path, params
        self.calls += 1
        raise BinanceApiError(f"{self.status} {self.text}", status_code=self.status)

    async def aclose(self) -> None:
        return None


def _read(
    monkeypatch: pytest.MonkeyPatch, client: _Refusing, *, max_tries: int = 4
) -> tuple[UniverseSourceError, list[float]]:
    """1H 봉 한 번을 읽게 하고 `(던진 예외, 다시 보내기 전에 쉰 초들)` 을 돌려준다."""
    naps: list[float] = []

    async def nap(seconds: float) -> None:
        naps.append(seconds)

    monkeypatch.setattr(universe_source.asyncio, "sleep", nap)
    src = BinanceUniverseSource(cast("Any", client), pace_s=0.0, max_tries=max_tries)
    with pytest.raises(UniverseSourceError) as caught:
        asyncio.run(src.hourly_rows("AUSDT", T0, T0 + timedelta(hours=3)))
    return caught.value, [s for s in naps if s > 0]


def test_the_refused_set_is_outside_the_retriable_set() -> None:
    # 층(Outbound)도 이 상태를 다시 보내지 않는다 — 두 묶음이 겹치면 층이 먼저 두드린다
    assert frozenset({403, 418}) == REFUSED_STATUSES
    assert not REFUSED_STATUSES & DEFAULT_RETRIABLE


@pytest.mark.parametrize("status", sorted(REFUSED_STATUSES))
def test_a_refused_call_is_sent_once(monkeypatch: pytest.MonkeyPatch, status: int) -> None:
    client = _Refusing(status)
    err, naps = _read(monkeypatch, client)
    assert client.calls == 1 and naps == []  # 다시 안 보내고 · 쉬지도 않는다
    assert err.status_code == status  # 왜 못 받았는지는 그대로 올라간다(부르는 쪽 기록 · #8)


@pytest.mark.parametrize("status", [None, 500, 429])
def test_other_failures_are_still_retried(
    monkeypatch: pytest.MonkeyPatch, status: int | None
) -> None:
    client = _Refusing(status)
    err, naps = _read(monkeypatch, client)
    assert client.calls == 4 and naps == [2.0, 4.0, 8.0]
    assert err.status_code == status


def test_one_try_stays_one_try(monkeypatch: pytest.MonkeyPatch) -> None:
    # 정산 펀딩 작업은 읽개 재시도를 1 로 둔다 — 거절이 아니어도 한 번(작업이 스스로 다시 받는다)
    client = _Refusing(500)
    _err, naps = _read(monkeypatch, client, max_tries=1)
    assert client.calls == 1 and naps == []


def test_a_status_refusal_of_the_symbol_is_still_an_empty_answer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 400 `-1122`(상장 전 등)은 실패가 아니라 "봉이 없다" 는 답이다 — 거절 묶음과 섞이지 않는다
    async def nap(seconds: float) -> None:
        del seconds

    monkeypatch.setattr(universe_source.asyncio, "sleep", nap)
    client = _Refusing(400, "-1122 Invalid symbol status")
    src = BinanceUniverseSource(cast("Any", client), pace_s=0.0)
    got = asyncio.run(src.hourly_rows("NEWUSDT", T0, T0 + timedelta(hours=3)))
    assert got == [] and client.calls == 1 and src.invalid_status == ["NEWUSDT"]
