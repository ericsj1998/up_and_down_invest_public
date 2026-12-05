/**
 * **앞선 판의 매매를 차트 상자로** (T1181 · 사용자 2026-12-04 "진입점들이 박스로 표기돼야 하는 거 아니냐").
 *
 * 종목 교체(다리 묶음이 바뀌면 판을 거두고 새로 띄움)를 하면 매매가 옛 판 원장에 남는다. 판 화면은
 * 그 판의 `log` 로만 상자를 그려서, 교체 직후 새 판 차트가 텅 비었다 — 손절 넷이 있었던 자리에
 * 아무것도 없으니 "왜 진입점이 안 보이나" 로 읽혔다.
 *
 * 순수 함수만 둔다 — 서버 행 → `TradeMark`(옅게 · "옛 판") · 지금 판 매매와 합치기.
 */
import type { PriorTrade } from "../api";
import { addLabel, closedPct } from "../tradeAdd";
import type { TradeMark } from "./trades";

/** 숫자로 — 못 읽으면 NaN(호출 쪽이 거른다). */
function num(value: string | null | undefined): number {
  return value === null || value === undefined || value === "" ? Number.NaN : Number(value);
}

/**
 * 서버의 옛 판 매매 행 → 차트 표식.
 *
 * 닫힌 매매만 온다(서버가 열린 · 대기 · 이관 줄을 뺀다). 손익 % 는 지금 판의 닫힌 매매와 **같은 식**
 * (`closedPct` — 불타기 추가분까지 같은 분모)이고, % 의 분모는 그 매매를 낸 **옛 판의 예산**이다.
 *
 * @param rows 서버 행.
 * @param symbol 종목.
 * @param skip 지금 판 원장에 이미 있는 매매 id — 같은 매매를 두 번 그리지 않는다(이어받은 판 등).
 */
export function priorMarks(
  rows: readonly PriorTrade[],
  symbol: string,
  skip: ReadonlySet<string> = new Set(),
): TradeMark[] {
  const out: TradeMark[] = [];
  for (const row of rows) {
    if (skip.has(row.trade_id)) continue;
    if (row.opened_at === null || !row.closed_at || row.exit === null) continue;
    const entry = num(row.entry);
    const exit = num(row.exit);
    const stop = num(row.stop);
    const openedTs = Math.floor(Date.parse(row.opened_at) / 1000);
    const closedTs = Math.floor(Date.parse(row.closed_at) / 1000);
    if (![entry, exit, stop, openedTs, closedTs].every(Number.isFinite) || openedTs <= 0) continue;
    const budget = num(row.budget ?? null);
    const margin = num(row.margin_used ?? null);
    out.push({
      // 판 id 를 섞는다 — 상자 · 호버 id 가 지금 판 매매와 부딪치지 않게.
      id: `${row.run}:${row.trade_id}`,
      symbol,
      side: row.direction === "숏" ? -1 : 1,
      entry,
      exit,
      stop,
      openedTs,
      closedTs,
      pnl: closedPct(row.gain_pct, row.margin_used, row.add),
      reason: row.outcome,
      ...(row.leg ? { leg: row.leg } : {}),
      margin: Number.isFinite(margin) && margin > 0 ? margin : null,
      base: Number.isFinite(budget) && budget > 0 ? budget : null,
      add: addLabel(row.add),
      prior: true,
    });
  }
  return out;
}

/**
 * 지금 판 매매 + 옛 판 매매 → 차트에 넘길 한 줄(진입 이른 것부터).
 *
 * 🔴 **진입 순으로 세운다.** 차트는 끝에서 `MAX_TRADE_ZONES` 개만 그리는데(최근 것부터라는 뜻),
 * 판 원장은 최근 것이 앞에 오는 순서라 매매가 그보다 많으면 **오래된 것**이 남았다. 옛 판 매매를
 * 붙이면 그 어긋남이 바로 드러나므로 여기서 함께 바로잡는다.
 *
 * 같은 매매가 겹치는 것은 `priorMarks` 의 `skip` 이 이미 거른다.
 */
export function chartTrades(current: readonly TradeMark[], prior: readonly TradeMark[]): TradeMark[] {
  return [...current, ...prior].sort((a, b) => a.openedTs - b.openedTs);
}
