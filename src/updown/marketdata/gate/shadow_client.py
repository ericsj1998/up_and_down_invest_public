"""그림자 판의 Gate "서명" 클라이언트 — 서명도 쓰기도 안 한다 (T1180).

배포 전 그림자 단계(`docs/planning/tasks/T1180_pre_deploy_shadow_stage.md`)에서 새 판을
실제 시세로 돌릴 때, 주문 어댑터(`GatePaperAdapter`)는 그대로 두고 그 밑의 클라이언트만
이것으로 바꾼다. 모든 요청이 `_request` 한 곳을 지나므로 막을 자리도 한 곳이다.

| 요청 | 답 |
|---|---|
| GET 계좌 · 포지션 · 주문 · 조건부 · 원장 | 그림자 상태 파일(실계좌 스냅샷)에서 |
| GET 공개(계약 명세 · 호가 · 시세) | 실계좌 공개 API 에 **서명 없이** |
| 그 밖의 GET | 예외(모르는 길은 지어내지 않는다 · 규칙 #8) |
| POST · PUT · DELETE(주문 · 취소 · 배율 · 손절) | **언제나 예외** |

🔴 이중 잠금의 한 층이다. 다른 층: ① `APP_ENV=live` 가 아니면 실계좌 어댑터가 안
만들어진다(`execution/gateway.live_adapter`) ② 그림자 판은 처음부터 관찰 전용이라 쓰기를
안 부른다(`apps/api/walkforward._live_start`) ③ 그림자 설정은 거래소 키 · `LIVE_ORDERS`
와 같이 안 뜬다(`common/config.Settings`). 이 파일은 ②가 깨져도 아무것도 안 나가게 한다.

⛔ 직접 만들지 않는다 — `execution/gateway.shadow_adapter` 만 만든다(절대 규칙 #0).
"""

import json
import re
from pathlib import Path
from typing import Any, Final, cast

from updown.common.http.outbound import NO_RETRY, Outbound, OutboundError
from updown.common.logging.setup import get_logger
from updown.marketdata.gate.client import LIVE_BASE_URL, TESTNET_BASE_URL, GateApiError
from updown.marketdata.gate.trade_client import SETTLE, GateTradeClient

_logger = get_logger("marketdata.gate.shadow")

_PLACEHOLDER: Final = "shadow-no-key"
"""부모 생성자가 빈 키를 거부해 넣는 자리표시 — 서명에 안 쓰인다(`_request` 를 덮음)."""

_HTTP_OK: Final = 200
_HTTP_NOT_FOUND: Final = 404

PUBLIC_PATHS: Final = (
    re.compile(rf"^/futures/{SETTLE}/contracts(/[A-Za-z0-9_]+)?$"),
    re.compile(rf"^/futures/{SETTLE}/order_book$"),
    re.compile(rf"^/futures/{SETTLE}/tickers$"),
    re.compile(rf"^/futures/{SETTLE}/candlesticks$"),
    re.compile(rf"^/futures/{SETTLE}/funding_rate$"),
)
"""실계좌 공개 API 로 서명 없이 넘기는 GET 길 — 계좌와 무관한 시장 사실뿐."""

_EMPTY_LISTS: Final = frozenset(
    {
        f"/futures/{SETTLE}/orders",
        f"/futures/{SETTLE}/price_orders",
        f"/futures/{SETTLE}/account_book",
        f"/futures/{SETTLE}/position_close",
        f"/futures/{SETTLE}/my_trades",
    }
)
"""그림자에는 주문 · 원장이 없다 — 빈 목록으로 답하는 길."""


def _contract_of(row: dict[str, Any]) -> str | None:
    """주문 줄의 계약 이름 — 조건부는 `initial.contract` 에 있다."""
    initial: object = row.get("initial")
    if isinstance(initial, dict):
        named = cast("dict[str, Any]", initial).get("contract")
        if named:
            return str(named)
    found = row.get("contract")
    return None if found is None else str(found)


class ShadowWriteRefusedError(GateApiError):
    """그림자 판이 거래소에 쓰려 했다 — 그림자에서는 어떤 쓰기도 안 나간다."""


class ShadowTradeClient(GateTradeClient):
    """그림자 상태 파일로 답하는 클라이언트.

    Note:
        `is_testnet` 은 참으로 둔다(부모 기본 베이스) — `GatePaperAdapter` 의 "testnet 만"
        문을 그대로 지나가게. 실제로는 테스트넷에도 안 보낸다(`_request` 를 덮음).
        `is_shadow` 로 가른다.
    """

    def __init__(self, state_path: Path, *, public: Outbound | None = None) -> None:
        """만든다.

        Args:
            state_path: 그림자 상태 파일(JSON · `account` · `positions`). 요청마다 바뀌었나
                보고 다시 읽는다 — 심는 스크립트가 총액을 다시 덮어쓸 수 있게.
            public: 공개 GET 을 보낼 연결(시험이 주입). None 이면 실계좌 공개 API.

        Raises:
            FileNotFoundError: 상태 파일이 없다 — 지어낸 잔고로 뜨지 않는다(규칙 #8).
        """
        super().__init__(_PLACEHOLDER, _PLACEHOLDER, base_url=TESTNET_BASE_URL)
        if not state_path.is_file():
            raise FileNotFoundError(
                f"그림자 상태 파일이 없다: {state_path} — shadow_seed.py 로 먼저 심는다"
            )
        self._state_path = state_path
        self._state: dict[str, Any] = {}
        self._state_mtime = -1.0
        self._public = public or Outbound(
            "GATE",
            base_url=LIVE_BASE_URL,
            timeout=15.0,
            headers={"Accept": "application/json"},
            policy=NO_RETRY,
        )
        self.refused = 0
        """막은 쓰기 수 — 보고가 센다(0 이어야 한다)."""

    @property
    def is_shadow(self) -> bool:
        """그림자 클라이언트인가 — 언제나 참."""
        return True

    async def aclose(self) -> None:
        """연결을 닫는다."""
        await self._public.aclose()
        await super().aclose()

    def _load(self) -> dict[str, Any]:
        """상태 파일을 (바뀌었으면) 다시 읽는다."""
        mtime = self._state_path.stat().st_mtime
        if mtime != self._state_mtime:
            self._state = json.loads(self._state_path.read_text(encoding="utf-8"))
            self._state_mtime = mtime
        return self._state

    async def _request(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, str] | None = None,
        body: dict[str, Any] | None = None,
    ) -> object:
        """서명 없이 답한다 — 쓰기는 언제나 예외.

        Args:
            method: HTTP 메서드.
            path: 접두 없는 경로.
            params: 쿼리.
            body: 본문(쓰기에서만 온다 · 기록하지 않는다).

        Returns:
            상태 파일 또는 공개 API 의 답.

        Raises:
            ShadowWriteRefusedError: GET 이 아닌 모든 요청.
            GateApiError: 모르는 GET 길 · 공개 API 실패 · 없는 주문(404).
        """
        del body  # 쓰기 본문은 남기지 않는다(값이 계좌 사실이 아니다)
        if method.upper() != "GET":
            self.refused += 1
            _logger.error(
                "shadow_write_refused",
                payload={
                    "method": method,
                    "path": path,
                    "note": "그림자 판이 거래소에 쓰려 했다 — 막았다(관찰 전용이 깨졌다)",
                },
            )
            raise ShadowWriteRefusedError(
                f"그림자 판은 거래소에 쓰지 않는다({method} {path})",
                status_code=None,
                payload="",
            )
        if any(pattern.match(path) for pattern in PUBLIC_PATHS):
            return await self._public_get(path, params)
        return self._from_state(path, params or {})

    async def _public_get(self, path: str, params: dict[str, str] | None) -> object:
        """공개 GET — 서명 헤더 없이 실계좌 공개 API 에."""
        try:
            response = await self._public.request("GET", path, params=params)
        except OutboundError as exc:
            raise GateApiError(
                f"공개 조회 실패(GET {path}): {exc}", status_code=None, payload=""
            ) from exc
        if response.status_code == _HTTP_OK:
            return response.json()
        raise GateApiError(
            f"공개 조회 오류(GET {path}): {response.status_code} {response.text[:200]}",
            status_code=response.status_code,
            payload=response.text,
        )

    def _from_state(self, path: str, params: dict[str, str]) -> object:
        """계좌 쪽 GET — 상태 파일에서.

        Note:
            걸린 조건부(손절) · 대기 주문은 스냅샷 것을 그대로 준다 — 실계좌 보유 포지션을 그림자
            판이 손절에서 계획을 되읽어 이어받게(`LiveRunner.adopt`). 끝난 주문 · 원장은 빈 목록.
        """
        state = self._load()
        base = f"/futures/{SETTLE}"
        contract = params.get("contract")
        is_open = params.get("status", "open") == "open"
        if path == f"{base}/accounts":
            return dict(state.get("account", {}))
        if path == f"{base}/positions":
            return list(state.get("positions", []))
        if path in (f"{base}/price_orders", f"{base}/orders") and is_open:
            kind = "price_orders" if path.endswith("price_orders") else "open_orders"
            rows = list(state.get(kind, []))
            return [r for r in rows if contract is None or _contract_of(r) == contract]
        if path.startswith(f"{base}/positions/"):
            contract = path.rsplit("/", 1)[-1]
            found = next(
                (p for p in state.get("positions", []) if p.get("contract") == contract), None
            )
            return dict(found) if found else {"contract": contract, "size": 0}
        if path in _EMPTY_LISTS:
            return []
        if path.startswith((f"{base}/orders/", f"{base}/price_orders/")):
            raise GateApiError(
                f"그림자에는 주문이 없다(GET {path})",
                status_code=_HTTP_NOT_FOUND,
                payload="",
            )
        if path == "/account/detail":
            return {"user_id": "shadow", "ip_whitelist": [], "tier": 0}
        raise GateApiError(
            f"그림자 클라이언트가 모르는 길이다(GET {path}) — 지어내지 않는다",
            status_code=None,
            payload="",
        )
