/**
 * 차트 시간축 글자는 한국시다 (절대 규칙 #7 — 저장 UTC · 표시 KST · 2026-12-05).
 *
 * 🔴 못 박는 것: 03:30 KST 에 든 매매가 "18:00" 자리에 보이던 것(라이브러리 기본 = UTC). 그리고
 * 날짜만 적힌 눈금은 **KST 자정**에 선 것뿐이다 — UTC 자정(= KST 09:00)에 선 굵은 날 눈금은
 * 날짜 + 시각으로 적는다(자리는 라이브러리가 UTC 로 골라 못 옮긴다).
 */

import { describe, expect, it } from "vitest";
import { kstCrosshair, kstTick, TICK } from "./kstAxis";

const at = (iso: string) => Date.parse(iso) / 1000;
const H1 = 3600;
const D1 = 86_400;
const KO = "ko-KR";

describe("kstTick — 눈금 글자", () => {
  it("🔴 시각 눈금은 KST 다 — 18:30Z 는 03:30", () => {
    expect(kstTick(at("2026-12-04T18:30:00Z"), TICK.time, KO, H1)).toBe("03:30");
    expect(kstTick(at("2026-12-04T03:00:00Z"), TICK.time, KO, H1)).toBe("12:00");
  });

  it("초 눈금은 초까지", () => {
    expect(kstTick(at("2026-12-04T18:30:10Z"), TICK.seconds, KO, 10)).toBe("03:30:10");
  });

  it("🔴 KST 자정에 선 눈금은 날짜만 — 그 날은 KST 달력 날이다(15:00Z = 다음 날 00:00)", () => {
    expect(kstTick(at("2026-12-04T15:00:00Z"), TICK.time, KO, H1)).toBe("5일");
  });

  it("KST 로 달 · 해가 바뀌는 자정은 달 · 해를 적는다", () => {
    expect(kstTick(at("2026-11-30T15:00:00Z"), TICK.time, KO, H1)).toBe("12월");
    expect(kstTick(at("2026-12-31T15:00:00Z"), TICK.time, KO, H1)).toBe("2027년");
  });

  it("🔴 UTC 자정에 선 '날' 눈금(시간 봉)은 날짜 + 시각 — 날짜만 적으면 아침 9 시가 날 경계로 읽힌다", () => {
    expect(kstTick(at("2026-12-04T00:00:00Z"), TICK.day, KO, H1)).toBe("4일 09:00");
    // 달 · 해 눈금으로 매겨져도(UTC 달 첫날 · 해 첫날) 시간 봉에서는 같은 꼴이다.
    expect(kstTick(at("2026-12-01T00:00:00Z"), TICK.month, KO, H1)).toBe("1일 09:00");
    expect(kstTick(at("2027-01-01T00:00:00Z"), TICK.year, KO, 900)).toBe("1일 09:00");
  });

  it("일봉 이상은 봉 하나가 하루 — 날짜 칸만(KST 달력 날 · 종류대로)", () => {
    expect(kstTick(at("2026-12-04T00:00:00Z"), TICK.day, KO, D1)).toBe("4일");
    expect(kstTick(at("2026-12-01T00:00:00Z"), TICK.month, KO, D1)).toBe("12월");
    expect(kstTick(at("2027-01-01T00:00:00Z"), TICK.year, KO, D1)).toBe("2027년");
  });

  it("숫자가 아닌 시각(영업일 꼴)은 null — 라이브러리 기본 서식에 맡긴다", () => {
    expect(kstTick({ year: 2026, month: 12, day: 4 }, TICK.day, KO, D1)).toBeNull();
    expect(kstTick("2026-12-04", TICK.day, KO, D1)).toBeNull();
  });
});

describe("kstCrosshair — 크로스헤어 아래 시각", () => {
  it("🔴 KST · 화면의 다른 시각과 같은 꼴(MM-DD HH:MM)", () => {
    expect(kstCrosshair(at("2026-12-04T18:30:00Z"))).toBe("12-05 03:30");
  });

  it("초 봉이면 초까지", () => {
    expect(kstCrosshair(at("2026-12-04T18:30:10Z"), true)).toBe("12-05 03:30:10");
  });

  it("숫자가 아니면 그대로 문자열", () => {
    expect(kstCrosshair("2026-12-04")).toBe("2026-12-04");
  });
});
