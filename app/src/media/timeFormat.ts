export const clock = new Intl.DateTimeFormat(undefined, { hour: "numeric", minute: "2-digit", timeZone: "UTC" });

// A stored wall-clock time has no time zone. Use UTC so daylight saving cannot move the displayed hour.
export const clockTime = (hour: number, minute = 0) => new Date(Date.UTC(2000, 0, 1, hour, minute));

export function formatTime(value: Date | string): string {
  const time = typeof value === "string" ? value.split(":").map(Number) : [value.getHours(), value.getMinutes()];
  const date = clockTime(time[0], time[1]);
  return Number.isNaN(date.getTime()) ? String(value) : clock.format(date);
}
