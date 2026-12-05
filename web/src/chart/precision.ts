/**
 * 판 차트 가격 축 자릿수 — 가격이 아주 작은 코인(PEPE 류)도 축 숫자가 서로 갈리게.
 *
 * 전에는 소수 한 자리로 고정이라 0.00001 짜리 코인이 축에 전부 "0.0" 으로 찍혔다.
 * 1 미만은 유효 숫자 네 자리를 남긴다(0.00001234 → 소수 8 자리).
 */
export function axisPrecision(close: number | undefined): number {
  if (close === undefined || !Number.isFinite(close) || close <= 0) return 1;
  if (close >= 1000) return 1;
  if (close >= 10) return 2;
  if (close >= 1) return 3;
  return Math.min(10, Math.max(4, Math.ceil(-Math.log10(close)) + 3));
}

/**
 * 축 최소 눈금 — 자릿수 `digits` 에 맞는 10 의 거듭제곱(0.0001 · 0.00001 …).
 *
 * `10 ** -digits` 를 쓰면 안 된다. 자바스크립트에서 `10 ** -4` 는 0.0001 이 아니라
 * 0.00009999999999999999 이고(5 자리도 같다), 차트가 이 값으로 눈금을 맞추면 0.709 짜리
 * XRP 축이 0.9999 로 찍힌다(1 달러 아래 코인만 깨졌다 · 2026-12-05). 문자열 지수 표기를
 * 숫자로 바꾸면 그 자릿수에 가장 가까운 배정밀도 값이 나온다.
 */
export function minMoveOf(digits: number): number {
  return Number(`1e-${digits}`);
}
