/**
 * 옛 판 매매 상자 (T1181) — 종목 교체로 판이 바뀌어도 그 종목의 지난 매매가 차트에 남는가.
 *
 * 🔴 못 박는 것: 교체 직후 새 판 차트가 빈다(사용자 2026-12-04 "진입점들이 박스로 표기돼야 하는 거
 * 아니냐"). 옛 판 매매는 같은 색을 옅게 · "옛 판" 딱지로 갈리고, 지금 판 상자는 그대로다.
 */

import { describe, expect, it } from "vitest";
import type { PriorTrade } from "../api";
import { chartTrades, priorMarks } from "./priorTrades";
import { boxesOf, edgesOf, PRIOR_LABEL } from "./tradeBoxes";
import type { TradeMark } from "./trades";

const row = (over: Partial<PriorTrade>): PriorTrade => ({
  trade_id: "t1",
  run: "live_old",
  budget: "164.44",
  playbook: "leg_a@0.1.0",
  leg: "다리 A",
  outcome: "손절",
  direction: "롱",
  entry: "52950",
  exit: "51988.3",
  stop: "51901.094",
  gain_pct: -8.49,
  margin_used: "164.44",
  planned_rr: null,
  realized_rr: null,
  achievement: null,
  half_by: null,
  opened_at: "2026-12-03T11:15:00+00:00",
  closed_at: "2026-12-03T12:09:29+00:00",
  placed_at: "2026-12-03T11:15:00+00:00",
  ...over,
});

const mark = (over: Partial<TradeMark>): TradeMark => ({
  id: "now1",
  symbol: "BTC_USDT",
  side: 1,
  entry: 100,
  exit: 110,
  stop: 95,
  openedTs: 1000,
  closedTs: 2000,
  pnl: 10,
  reason: "목표 익절",
  ...over,
});

describe("priorMarks — 서버 행 → 옛 판 표식", () => {
  it("🔴 닫힌 옛 판 매매가 상자 재료가 된다(옅게 · 판 id 를 섞은 id · 옛 판 예산이 분모)", () => {
    const [got] = priorMarks([row({})], "BTC_USDT");
    expect(got).toBeDefined();
    expect(got!.prior).toBe(true);
    expect(got!.id).toBe("live_old:t1");
    expect(got!.side).toBe(1);
    expect([got!.entry, got!.exit, got!.stop]).toEqual([52950, 51988.3, 51901.094]);
    expect(got!.openedTs).toBe(Date.parse("2026-12-03T11:15:00+00:00") / 1000);
    expect(got!.base).toBeCloseTo(164.44);
    expect(got!.margin).toBeCloseTo(164.44);
    expect(got!.pnl).toBeCloseTo(-8.49);
    expect(got!.leg).toBe("다리 A");
  });

  it("숏은 -1 · 예산 · 증거금이 없으면 null(지어내지 않는다)", () => {
    const [got] = priorMarks([row({ direction: "숏", budget: null, margin_used: null })], "BTC_USDT");
    expect(got!.side).toBe(-1);
    expect(got!.base).toBeNull();
    expect(got!.margin).toBeNull();
  });

  it("지금 판 원장에 이미 있는 매매 · 닫힘이 없는 행은 뺀다", () => {
    const got = priorMarks(
      [row({ trade_id: "dup" }), row({ trade_id: "open", exit: null }), row({ trade_id: "ok" })],
      "BTC_USDT",
      new Set(["dup"]),
    );
    expect(got.map((t) => t.id)).toEqual(["live_old:ok"]);
  });
});

describe("chartTrades — 차트에 넘길 한 줄", () => {
  it("판이 하나뿐이면(옛 판 매매 없음) 지금 판 매매 그대로(진입 순)", () => {
    const now = [mark({ id: "b", openedTs: 3000, closedTs: 4000 }), mark({ id: "a", openedTs: 1000 })];
    expect(chartTrades(now, []).map((t) => t.id)).toEqual(["a", "b"]);
  });

  it("🔴 진입 순으로 세운다 — 차트는 끝에서 N 개만 그리므로 최근 것이 남아야 한다", () => {
    const after = Date.parse("2026-12-04T09:06:00+00:00") / 1000;
    const now = [mark({ id: "new", openedTs: after, closedTs: after + 600 })];
    const old = priorMarks(
      [
        row({
          trade_id: "o2",
          opened_at: "2026-12-04T03:00:00+00:00",
          closed_at: "2026-12-04T07:49:24+00:00",
        }),
        row({ trade_id: "o1" }),
      ],
      "BTC_USDT",
    );
    const merged = chartTrades(now, old);
    expect(merged.map((t) => t.id)).toEqual(["live_old:o1", "live_old:o2", "new"]);
  });
});

describe("상자 · 경계 — 옛 판은 옅게 · 딱지", () => {
  it("옛 판 매매의 상자 · 경계는 prior 표식을 단다 · 진입 딱지에 '옛 판'", () => {
    const [old] = priorMarks([row({})], "BTC_USDT");
    expect(boxesOf(old!, 3600).every((b) => b.prior === true)).toBe(true);
    const [start, end] = edgesOf(old!, 3600);
    expect(start!.label.startsWith(`${PRIOR_LABEL} · `)).toBe(true);
    expect(start!.prior).toBe(true);
    expect(end!.prior).toBe(true);
  });

  it("지금 판 매매의 상자 · 경계는 예전과 같다(prior 칸이 아예 없다 · 딱지 그대로)", () => {
    const now = mark({ leg: "다리 A" });
    expect(boxesOf(now, 3600).every((b) => !("prior" in b))).toBe(true);
    const [start] = edgesOf(now, 3600);
    expect("prior" in start!).toBe(false);
    expect(start!.label).toBe("다리 A 롱 진입");
  });
});
