import { describe, expect, it } from "vitest";
import { axisPrecision, minMoveOf } from "./precision";

describe("minMoveOf", () => {
  it("자릿수마다 정확한 10 의 거듭제곱 — 10 ** -4 · 10 ** -5 의 오차가 없다", () => {
    expect(minMoveOf(0)).toBe(1);
    expect(minMoveOf(2)).toBe(0.01);
    expect(minMoveOf(4)).toBe(0.0001);
    expect(minMoveOf(5)).toBe(0.00001);
    expect(minMoveOf(8)).toBe(0.00000001);
    expect(minMoveOf(10)).toBe(0.0000000001);
  });
});

describe("axisPrecision", () => {
  it("큰 값은 지금처럼 소수 한 자리", () => {
    expect(axisPrecision(95000)).toBe(1);
  });
  it("10 ~ 1000 은 두 자리 · 1 ~ 10 은 세 자리", () => {
    expect(axisPrecision(150)).toBe(2);
    expect(axisPrecision(2.5)).toBe(3);
  });
  it("1 미만은 유효 숫자 네 자리", () => {
    expect(axisPrecision(0.5)).toBe(4);
    expect(axisPrecision(0.0123)).toBe(5);
    expect(axisPrecision(0.00001234)).toBe(8);
  });
  it("값이 없거나 0 이하면 기본 한 자리", () => {
    expect(axisPrecision(undefined)).toBe(1);
    expect(axisPrecision(0)).toBe(1);
  });
});
