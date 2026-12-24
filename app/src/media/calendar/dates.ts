/* Days as "YYYY-MM-DD" strings, worked in UTC so a time zone never moves one. */

const DAY = 86_400_000;
export const WEEKDAYS = ["Sun", "Mon", "Tue", "Wed", "Thu", "Fri", "Sat"];
export const MONTH_NAMES = ["January", "February", "March", "April", "May", "June", "July", "August", "September", "October", "November", "December"];

const parse = (day: string) => {
  const [y, m, d] = day.split("-").map(Number);
  return new Date(Date.UTC(y, m - 1, d));
};
const stamp = (date: Date) => date.toISOString().slice(0, 10);

export const addDays = (day: string, n: number) => stamp(new Date(parse(day).getTime() + n * DAY));
export const weekday = (day: string) => parse(day).getUTCDay();
export const dayOfMonth = (day: string) => parse(day).getUTCDate();
export const isWeekend = (day: string) => weekday(day) === 0 || weekday(day) === 6;

/* "Fri 11" */
export const dayLabel = (day: string) => `${WEEKDAYS[weekday(day)]} ${dayOfMonth(day)}`;
/* "Tue", for a preview's header */
export const weekdayName = (day: string) => WEEKDAYS[weekday(day)];

/* "2026-12" for a day, and the months around it. */
export const monthOf = (day: string) => day.slice(0, 7);
export function shiftMonth(month: string, by: number): string {
  const [y, m] = month.split("-").map(Number);
  const d = new Date(Date.UTC(y, m - 1 + by, 1));
  return stamp(d).slice(0, 7);
}
export function monthTitle(month: string): string {
  const [y, m] = month.split("-").map(Number);
  return `${MONTH_NAMES[m - 1]} ${y}`;
}

/* The weeks (Monday first) a month's grid shows, with the days that spill in from the months either side. */
export function monthWeeks(month: string): string[][] {
  const first = `${month}-01`;
  const lead = (weekday(first) + 6) % 7;
  const start = addDays(first, -lead);
  const next = `${shiftMonth(month, 1)}-01`;
  const days = Math.round((parse(next).getTime() - parse(first).getTime()) / DAY);
  const weeks = Math.ceil((lead + days) / 7);
  return Array.from({ length: weeks }, (_, w) => Array.from({ length: 7 }, (_, d) => addDays(start, w * 7 + d)));
}
