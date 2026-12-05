"""최후 시장가 청산의 오류 기록은 **실제로 보낼 때만** 남는다 (T1199).

실계좌 2026-12-04 22:40 BTC · 22:46 DOGE(UTC): 거래소 손절이 이미 몫을 닫은 직후 봉 사이 감시가
"손절가를 지났는데 안 터졌다" 로 최후 청산에 들어갔다. 몫이 거래소에서 이미 나간 것을 보고 던지지
않았는데(`live_runner_panic_share_gone` · 보낸 주문 0), 들어오자마자 남긴 오류 기록
`live_runner_panic_close`("시장가 전량 청산을 보낸다")가 "시장가 정리 둘" 로 읽혔다.

지키는 것:

- 이미 나간 몫 — 주문 0 · `live_runner_panic_close` 없음 · 안 던진 까닭(`why`)은 경고에 남는다.
- 남아 있는 몫 — 주문이 나가고 그 바로 앞에 `live_runner_panic_close` 가 한 번 남는다.
"""

from __future__ import annotations

import asyncio
from decimal import Decimal
from types import SimpleNamespace
from typing import Any

from test_share_runner import two_shares


def _capture(run: Any) -> list[tuple[str, str, dict[str, Any]]]:
    rows: list[tuple[str, str, dict[str, Any]]] = []

    def level(name: str) -> Any:
        def keep(ev: str, payload: dict[str, Any] | None = None, **kw: Any) -> None:
            del kw
            rows.append((name, ev, payload or {}))

        return keep

    run._log = SimpleNamespace(error=level("error"), warning=level("warning"), info=level("info"))
    return rows


def test_a_share_already_closed_by_the_exchange_logs_no_panic_close() -> None:
    run, exch, a, _b = two_shares(a_contracts=5)
    asyncio.run(run._guard_stop())  # pyright: ignore[reportPrivateUsage]
    exch.size = 3  # A 의 손절이 거래소에서 발동했다 — 남은 것은 B 몫뿐
    rows = _capture(run)
    sent = asyncio.run(run._panic_close(a, "손절가를 지났는데 거래소 손절이 안 터졌다"))  # pyright: ignore[reportPrivateUsage]
    assert sent is False and exch.closes == []
    assert not [ev for _lvl, ev, _p in rows if ev == "live_runner_panic_close"]
    gone = [p for _lvl, ev, p in rows if ev == "live_runner_panic_share_gone"]
    assert len(gone) == 1 and gone[0]["why"].startswith("손절가를 지났는데")
    assert not [ev for lvl, ev, _p in rows if lvl == "error"]


def test_a_share_still_on_the_exchange_is_thrown_and_logged_once() -> None:
    run, exch, a, _b = two_shares(a_contracts=5)
    asyncio.run(run._guard_stop())  # pyright: ignore[reportPrivateUsage]
    rows = _capture(run)
    sent = asyncio.run(run._panic_close(a, "시험"))  # pyright: ignore[reportPrivateUsage]
    assert sent is True and exch.closes == [Decimal(5)]
    panics = [(lvl, p) for lvl, ev, p in rows if ev == "live_runner_panic_close"]
    assert len(panics) == 1 and panics[0][0] == "error"
    assert panics[0][1]["contracts"] == 5 and panics[0][1]["share"] is True
    names = [ev for _lvl, ev, _p in rows]
    assert names.index("live_runner_panic_close") < names.index("live_runner_panic_closed")
