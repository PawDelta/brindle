import { formatTime } from "../../lib/timeFormat";

export const clockTime = (at: Date) => formatTime(at, { hour: "2-digit", minute: "2-digit" });

export function dayLabel(day: Date, short = false): string {
  const today = new Date();
  const yesterday = new Date(today.getFullYear(), today.getMonth(), today.getDate() - 1);
  if (day.toDateString() === today.toDateString()) return "Today";
  if (day.toDateString() === yesterday.toDateString()) return "Yesterday";
  return day.toLocaleDateString(undefined, {
    weekday: short ? undefined : "long",
    month: "short",
    day: "numeric",
    year: short && day.getFullYear() !== today.getFullYear() ? "numeric" : undefined,
  });
}

export function datedTime(at: Date, inSentence = false): string {
  const day = dayLabel(at, true);
  if (day === "Today") return clockTime(at);
  return `${inSentence && day === "Yesterday" ? "yesterday" : day} ${clockTime(at)}`;
}
