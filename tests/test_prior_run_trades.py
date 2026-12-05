"""판 화면 차트의 **옛 판 매매** (T1181) — 종목 교체로 판이 바뀌어도 그 종목의 지난 매매가 보이는가.

막아야 하는 실패:

1. 🔴 종목 교체(다리 묶음 변경 → 옛 판을 거두고 새 판)를 하면 매매가 옛 판 원장에 남아 새 판 차트가
   텅 빈다 — 사용자 2026-12-04 "진입점들이 박스로 표기돼야 하는 거 아니냐" (BTC 손절 넷이 안 보임).
2. 다른 종목 · 다른 경로(실계좌가 아닌 판) · 지금 판 자신의 매매가 섞이는 것.
3. 이관(새 판으로 물려준 열린 줄)이 옛 판 쪽에도 그려져 같은 매매가 두 번 보이는 것.
4. 화면이 부를 때마다 DB 를 읽는 것(캐시) · 못 읽으면 화면이 죽는 것(규칙 #8).

DB 시험은 `DATABASE_URL` 이 없으면 skip 한다(conftest). 엔드포인트 시험은 가짜 저장소로 돈다.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import TYPE_CHECKING, Any

import pytest
import sqlalchemy as sa
from fastapi import HTTPException

from updown.apps.api import walkforward as wf
from updown.common.db.session import create_engine, create_session_factory
from updown.orchestration.walkforward.ledger import Actor, Direction, Outcome, TradeRecord
from updown.orchestration.walkforward.store import RunStore, RunStoreError

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

AT = datetime(2026, 12, 3, 11, 15, tzinfo=UTC)


def _trade(trade_id: str, *, outcome: Outcome = Outcome.STOP_LOSS, **over: object) -> TradeRecord:
    """닫힌 롱 하나(기본 = 손절)."""
    closed = outcome not in (Outcome.OPEN, Outcome.PENDING)
    fields: dict[str, object] = {
        "trade_id": trade_id,
        "playbook": "leg_a@0.1.0",
        "actor": Actor.SYSTEM,
        "direction": Direction.LONG,
        "placed_at": AT,
        "opened_at": AT,
        "closed_at": AT + timedelta(hours=1) if closed else None,
        "entry": Decimal("52950"),
        "exit_price": Decimal("51988.3") if closed else None,
        "planned_stop": Decimal("51901"),
        "planned_first": Decimal("60000"),
        "planned_target": Decimal("70000"),
        "outcome": outcome,
        "cost_pct": Decimal("0.0016"),
        "leverage": Decimal("4.5"),
        "margin_used": Decimal("164.44"),
    }
    fields.update(over)
    return TradeRecord(**fields)  # pyright: ignore[reportArgumentType]


# ── 저장소(실제 DB) ─────────────────────────────────────────────


@pytest.fixture
async def store(migrated_test_database: str) -> AsyncIterator[RunStore]:
    """테스트 전용 DB 의 저장소 — 쓴 판은 지운다(`TEST_` 종목)."""
    engine = create_engine(migrated_test_database)
    yield RunStore(create_session_factory(engine))
    async with engine.begin() as conn:
        await conn.execute(sa.text("DELETE FROM wf_runs WHERE symbol LIKE 'TEST\\_%'"))
    await engine.dispose()


async def _open(
    store: RunStore, symbol: str, key: str, *, live: bool = True, playbook: str = "a@0.1"
):
    return await store.open(
        key=key,
        market="GATE",
        symbol=symbol,
        playbook=playbook,
        playbook_id=playbook.split("@")[0],
        live=live,
        seed_cash=Decimal("1000"),
        margin_budget=Decimal("164.44"),
        leverage=Decimal(6),
        skim_pct=Decimal(0),
        meta={},
    )


@pytest.mark.db
class TestStore:
    async def test_new_run_sees_the_closed_trades_of_the_run_it_replaced(
        self, store: RunStore
    ) -> None:
        """🔴 교체 뒤 새 판이 옛 판의 닫힌 매매를 받는다.

        열린 · 이관 줄 · 자기 매매 · 남의 종목 · 다른 경로(실계좌가 아닌 판)는 빠진다.
        """
        sym = f"TEST_{uuid.uuid4().hex[:8]}"
        tag = uuid.uuid4().hex[:6]
        old = await _open(store, sym, f"o{tag}")
        await store.save(
            old.run_id,
            [
                _trade("loss1"),
                _trade("gone1", outcome=Outcome.TRANSFERRED),
                _trade("ghost", outcome=Outcome.OPEN),
            ],
        )
        await store.close(f"o{tag}", reason="교체")
        new = await _open(store, sym, f"n{tag}", playbook="a@0.2")
        await store.save(new.run_id, [_trade("mine", opened_at=AT + timedelta(hours=5))])
        other = await _open(store, f"TEST_{uuid.uuid4().hex[:8]}", f"x{tag}")
        await store.save(other.run_id, [_trade("elsewhere")])
        paper = await _open(store, sym, f"p{tag}", live=False, playbook="a@0.3")
        await store.save(paper.run_id, [_trade("paper1")])

        got = await store.prior_closed_trades(f"n{tag}", since=AT - timedelta(days=1), limit=24)

        assert [item.trade_id for _, item in got] == ["loss1"]
        meta, item = got[0]
        assert meta["run"] == f"o{tag}"
        assert Decimal(str(meta["budget"])) == Decimal("164.44")
        assert item.outcome is Outcome.STOP_LOSS
        assert item.exit_price == Decimal("51988.3")

    async def test_since_and_limit_cut_the_window(self, store: RunStore) -> None:
        """창 밖(그 전에 닫힘)은 안 실리고, 상한이면 **최근 것**이 남는다(진입 순으로 돌려준다)."""
        sym = f"TEST_{uuid.uuid4().hex[:8]}"
        tag = uuid.uuid4().hex[:6]
        old = await _open(store, sym, f"o{tag}")
        await store.save(
            old.run_id,
            [
                _trade(
                    f"t{i}",
                    opened_at=AT + timedelta(hours=i),
                    closed_at=AT + timedelta(hours=i, minutes=30),
                )
                for i in range(5)
            ],
        )
        await store.close(f"o{tag}", reason="교체")
        await _open(store, sym, f"n{tag}", playbook="a@0.2")

        assert (
            await store.prior_closed_trades(f"n{tag}", since=AT + timedelta(days=1), limit=24) == []
        )
        got = await store.prior_closed_trades(f"n{tag}", since=AT - timedelta(days=1), limit=2)
        assert [item.trade_id for _, item in got] == ["t3", "t4"]

    async def test_unknown_run_is_empty(self, store: RunStore) -> None:
        """없는 판 → 빈 목록(던지지 않는다 — 화면 판이 막 닫힌 경우)."""
        assert await store.prior_closed_trades("nope_nope", since=AT, limit=24) == []


# ── 저장소 질의(DB 없이 — 문장이 서는가 · 결과를 어떻게 돌려주나) ─────────


class _Result:
    def __init__(self, first: object = None, rows: list[tuple[object, ...]] | None = None) -> None:
        self._first = first
        self._rows = rows or []

    def first(self) -> object:
        return self._first

    def all(self) -> list[tuple[object, ...]]:
        return self._rows


class _Sess:
    def __init__(self, results: list[_Result]) -> None:
        self.results = results
        self.statements: list[Any] = []

    async def execute(self, stmt: Any) -> _Result:
        self.statements.append(stmt)
        return self.results.pop(0)

    async def __aenter__(self) -> _Sess:
        return self

    async def __aexit__(self, *exc: object) -> bool:
        return False


def _row(trade_id: str, hours: int) -> Any:
    from updown.common.db.models.walkforward import WalkforwardTrade

    return WalkforwardTrade(
        trade_id=trade_id,
        playbook="leg_a@0.1.0",
        actor=Actor.SYSTEM.value,
        direction=Direction.LONG.value,
        outcome=Outcome.STOP_LOSS.value,
        placed_at=AT + timedelta(hours=hours),
        opened_at=AT + timedelta(hours=hours),
        closed_at=AT + timedelta(hours=hours, minutes=50),
        entry=Decimal("52950"),
        exit_price=Decimal("51988.3"),
        planned_stop=Decimal("51901"),
        planned_first=Decimal("60000"),
        planned_target=Decimal("70000"),
        cost_pct=Decimal("0.0016"),
        leverage=Decimal("4.5"),
        margin_used=Decimal("164.44"),
        evidence_json=[],
    )


async def test_store_query_builds_and_returns_oldest_first() -> None:
    """질의가 PostgreSQL 문장으로 서고, DB 가 최근 것부터 준 줄을 **진입 이른 것부터** 돌려준다."""
    from sqlalchemy.dialects import postgresql

    me = type(
        "Me", (), {"id": uuid.uuid4(), "market": "GATE", "symbol": "BTC_USDT", "live": True}
    )()
    sess = _Sess(
        [
            _Result(first=me),
            _Result(
                rows=[
                    (_row("late", 5), "k_old", Decimal("164.44")),
                    (_row("early", 1), "k_old", None),
                ]
            ),
        ]
    )
    store = RunStore(lambda: sess)  # pyright: ignore[reportArgumentType]
    got = await store.prior_closed_trades("k_new", since=AT, limit=24)
    assert [item.trade_id for _, item in got] == ["early", "late"]
    assert got[0][0] == {"run": "k_old", "budget": None}
    assert got[1][0] == {"run": "k_old", "budget": "164.44"}
    sql = str(sess.statements[1].compile(dialect=postgresql.dialect()))
    # 같은 시장 · 종목 · 경로 · 세션 판 · 다른 판 · 닫힌 줄만 · 창 · 최근 것부터 · 상한
    for piece in (
        "wf_runs.market",
        "wf_runs.symbol",
        "wf_runs.live",
        "wf_runs.kind",
        "wf_runs.id !=",
        "closed_at IS NOT NULL",
        "exit_price IS NOT NULL",
        "NOT IN",
        "ORDER BY",
        "DESC",
        "LIMIT",
    ):
        assert piece in sql, piece


async def test_store_unknown_key_is_empty_without_second_query() -> None:
    """보고 있는 판이 DB 에 없으면 빈 목록 — 두 번째 질의를 안 한다."""
    sess = _Sess([_Result(first=None)])
    store = RunStore(lambda: sess)  # pyright: ignore[reportArgumentType]
    assert await store.prior_closed_trades("k_gone", since=AT, limit=24) == []
    assert len(sess.statements) == 1


# ── 엔드포인트(가짜 저장소) ─────────────────────────────────────


@dataclass
class _Book:
    attribution: str
    short_label: str | None = None
    label: str | None = None


def _books() -> list[_Book]:
    return []


@dataclass
class _Session:
    playbooks: list[_Book] = field(default_factory=_books)


@dataclass
class _Live:
    session: _Session


class _FakeStore:
    def __init__(
        self, rows: list[tuple[dict[str, Any], TradeRecord]] | None = None, *, fail: bool = False
    ) -> None:
        self.rows = rows or []
        self.fail = fail
        self.calls: list[tuple[str, datetime, int]] = []

    async def prior_closed_trades(
        self, key: str, *, since: datetime, limit: int
    ) -> list[tuple[dict[str, Any], TradeRecord]]:
        self.calls.append((key, since, limit))
        if self.fail:
            raise RunStoreError("DB 없음")
        return self.rows


@pytest.fixture
def screen(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """새 판(k_new · 다리 a 만) + 다른 판(k_other · 교체로 빠진 다리 b 를 실음)."""
    sessions = {
        "k_new": _Live(_Session([_Book("leg_a@0.1.0", short_label="다리 A")])),
        "k_other": _Live(_Session([_Book("leg_b@0.1.0", short_label="다리 B")])),
    }
    monkeypatch.setattr(wf, "SESSIONS", sessions)
    monkeypatch.setattr(wf, "_PRIOR_CACHE", {})
    return sessions


@pytest.mark.usefixtures("screen")
async def test_endpoint_rows_carry_leg_run_budget(monkeypatch: pytest.MonkeyPatch) -> None:
    """행은 `log` 와 같은 꼴 + 다리 이름 · 판 · 예산. 지금 판에 없는 다리는 다른 판의 이름으로."""
    fake = _FakeStore(
        [
            ({"run": "k_old", "budget": "164.44"}, _trade("t1")),
            ({"run": "k_old", "budget": "164.44"}, _trade("t2", playbook="leg_b@0.1.0")),
            ({"run": "k_old", "budget": None}, _trade("t3", playbook="leg_c@0.1.0")),
        ]
    )
    monkeypatch.setattr(wf, "_store", fake)
    body = await wf.prior_trades("k_new", since="2026-12-01T05:30:00+00:00")
    rows = body["trades"]
    assert [r["trade_id"] for r in rows] == ["t1", "t2", "t3"]
    assert [r["leg"] for r in rows] == ["다리 A", "다리 B", "leg_c"]
    assert rows[0]["run"] == "k_old" and rows[0]["budget"] == "164.44" and rows[2]["budget"] is None
    # `log` 행과 같은 칸(화면이 같은 식으로 상자를 만든다)
    assert {
        "entry",
        "exit",
        "stop",
        "opened_at",
        "closed_at",
        "gain_pct",
        "margin_used",
        "outcome",
        "add",
    } <= set(rows[0])
    # 창 왼쪽 끝은 날 단위로 내린다(같은 날 창 이동은 한 답)
    assert fake.calls[0][1] == datetime(2026, 12, 1, tzinfo=UTC)
    assert fake.calls[0][2] == wf.PRIOR_TRADES_MAX


@pytest.mark.usefixtures("screen")
async def test_endpoint_caches_and_does_not_poll_the_db(monkeypatch: pytest.MonkeyPatch) -> None:
    """같은 판 · 같은 날이면 두 번째는 DB 를 안 읽는다(판 화면은 자주 불린다)."""
    fake = _FakeStore([({"run": "k_old", "budget": "1"}, _trade("t1"))])
    monkeypatch.setattr(wf, "_store", fake)
    await wf.prior_trades("k_new", since="2026-12-01T05:30:00+00:00")
    await wf.prior_trades("k_new", since="2026-12-01T23:00:00+00:00")
    assert len(fake.calls) == 1
    await wf.prior_trades("k_new", since="2026-12-02T01:00:00+00:00")
    assert len(fake.calls) == 2


@pytest.mark.usefixtures("screen")
async def test_endpoint_failure_keeps_the_screen_alive(monkeypatch: pytest.MonkeyPatch) -> None:
    """🔴 못 읽으면 빈 목록 + 까닭(차트만 옛 상자가 빈다 · 화면은 산다 · 규칙 #8)."""
    monkeypatch.setattr(wf, "_store", _FakeStore(fail=True))
    body = await wf.prior_trades("k_new")
    assert body["trades"] == [] and body["reason"]
    monkeypatch.setattr(wf, "_store", None)
    body = await wf.prior_trades("k_new")
    assert body["trades"] == [] and body["reason"]


@pytest.mark.usefixtures("screen")
async def test_endpoint_unknown_run_and_bad_since(monkeypatch: pytest.MonkeyPatch) -> None:
    """없는 판은 404 · 못 읽는 since 는 400."""
    monkeypatch.setattr(wf, "_store", _FakeStore())
    with pytest.raises(HTTPException) as gone:
        await wf.prior_trades("k_missing")
    assert gone.value.status_code == 404
    with pytest.raises(HTTPException) as bad:
        await wf.prior_trades("k_new", since="어제")
    assert bad.value.status_code == 400
