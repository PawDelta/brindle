import { hourCycle } from "../lib/timeFormat";

let made: { cycle: ReturnType<typeof hourCycle>; clock: Intl.DateTimeFormat } | undefined;

/* The clock for the person's time format: the same one until that changes. */
export function clock(): Intl.DateTimeFormat {
  const cycle = hourCycle();
  if (!made || made.cycle !== cycle) {
    made = { cycle, clock: new Intl.DateTimeFormat(undefined, { hour: "numeric", minute: "2-digit", timeZone: "UTC", hourCycle: cycle }) };
  }
  return made.clock;
}

// A stored wall-clock time has no time zone. Use UTC so daylight saving cannot move the displayed hour.
export const clockTime = (hour: number, minute = 0) => new Date(Date.UTC(2000, 0, 1, hour, minute));

export function formatTime(value: Date | string): string {
  const time = typeof value === "string" ? value.split(":").map(Number) : [value.getHours(), value.getMinutes()];
  const date = clockTime(time[0], time[1]);
  return Number.isNaN(date.getTime()) ? String(value) : clock().format(date);
}
