/**
 * 차트 시간축을 **한국시(KST)** 로 — 눈금과 크로스헤어 (절대 규칙 #7: 저장 UTC · 표시 KST).
 *
 * 봉 시각은 UTC 초 그대로 둔다(상자 · 마커 · 호버가 그 값으로 자리를 찾는다). 글자만 바꾼다.
 *
 * 🔴 **눈금의 자리는 라이브러리가 UTC 로 고른다** — 굵은 "날" 눈금은 UTC 자정(= KST 09:00)에 선다.
 * 글자만 바꾸는 이 길로는 그 자리를 KST 자정으로 못 옮긴다(옮기려면 차트에 넣는 시각을 전부
 * +9 시간 밀어야 하고, 그러면 상자 · 마커 · 호버가 다 따라 바뀌어야 한다). 그래서:
 *
 * - KST 자정에 선 눈금 → 날짜만(`5일`).
 * - UTC 자정에 선 "날" 눈금(분 · 시간 봉) → **날짜 + 시각**(`5일 09:00`) — 날짜만 적으면 KST 로
 *   아침 9 시인 자리가 "날이 바뀌는 곳" 으로 읽힌다.
 * - 일봉 이상은 봉 하나가 하루라 날짜만(KST 달력 날).
 *
 * 문자열은 `ui.tsx` 의 `clock` · `whenSec`(KST 단일 출처)가 만들고, 날짜 칸(일 · 월 · 해)은
 * 라이브러리 기본 서식과 **같은 Intl 옵션**으로 적는다 — 시간대만 다르다.
 */
import { clock, kstDate, whenSec } from "../ui";

/** 라이브러리 `TickMarkType` 의 값 — 형만 가져오면 시험이 캔버스 없이 돈다. */
export const TICK = { year: 0, month: 1, day: 2, time: 3, seconds: 4 } as const;

const DAY_S = 86_400;

type Part = "year" | "month" | "day";

/** KST 달력 칸 하나 — 라이브러리 기본 눈금과 같은 옵션(해 numeric · 달 short · 날 numeric). */
function datePart(ms: number, part: Part, locale: string): string {
  const options: Intl.DateTimeFormatOptions =
    part === "year" ? { year: "numeric" } : part === "month" ? { month: "short" } : { day: "numeric" };
  // KST 벽시계를 UTC 칸에 담은 Date 를 UTC 로 읽는다 — 실행 환경의 시간대에 안 흔들린다.
  return kstDate(ms).toLocaleString(locale, { ...options, timeZone: "UTC" });
}

/**
 * 눈금 글자.
 *
 * @param time 봉 시각(UTC 초). 숫자가 아니면(영업일 꼴) null — 라이브러리 기본 서식에 맡긴다.
 * @param type 라이브러리가 그 눈금에 매긴 종류(`TICK`).
 * @param locale 라이브러리가 넘기는 로케일.
 * @param stepSeconds 보고 있는 봉의 길이(초) — 일봉 이상인지 가른다.
 */
export function kstTick(
  time: unknown,
  type: number,
  locale: string,
  stepSeconds: number,
): string | null {
  if (typeof time !== "number" || !Number.isFinite(time)) return null;
  const ms = time * 1000;
  const iso = new Date(ms).toISOString();
  const k = kstDate(ms);
  const midnight = k.getUTCHours() === 0 && k.getUTCMinutes() === 0 && k.getUTCSeconds() === 0;
  if (midnight) {
    // KST 로 날이 바뀌는 자리 — 해 첫날은 해, 달 첫날은 달, 아니면 날.
    if (k.getUTCDate() === 1) return datePart(ms, k.getUTCMonth() === 0 ? "year" : "month", locale);
    return datePart(ms, "day", locale);
  }
  if (type === TICK.time) return clock(iso);
  if (type === TICK.seconds) return clock(iso, true);
  // 라이브러리가 "날 · 달 · 해" 로 매긴 눈금인데 KST 자정이 아니다(= UTC 자정).
  if (stepSeconds >= DAY_S) {
    return datePart(ms, type === TICK.year ? "year" : type === TICK.month ? "month" : "day", locale);
  }
  return `${datePart(ms, "day", locale)} ${clock(iso)}`;
}

/**
 * 크로스헤어 아래 시각 — `12-05 03:30` (KST · 화면의 다른 시각과 같은 꼴). 초 봉이면 초까지.
 *
 * @param time 봉 시각(UTC 초). 숫자가 아니면 그대로 문자열로.
 */
export function kstCrosshair(time: unknown, withSeconds = false): string {
  if (typeof time !== "number" || !Number.isFinite(time)) return String(time);
  const stamp = whenSec(String(time));
  if (!withSeconds) return stamp;
  return `${stamp.slice(0, 5)} ${clock(new Date(time * 1000).toISOString(), true)}`;
}
