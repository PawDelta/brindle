import { useSyncExternalStore } from "react";

export type TimeFormat = "system" | "12-hour" | "24-hour";
export const TIME_FORMAT_KEY = "brindle.timeFormat";

function readTimeFormat(): TimeFormat {
  try {
    const stored = localStorage.getItem(TIME_FORMAT_KEY);
    return stored === "12-hour" || stored === "24-hour" ? stored : "system";
  } catch {
    return "system";
  }
}

let preference = readTimeFormat();
const listeners = new Set<() => void>();

function update(format: TimeFormat) {
  if (preference === format) return;
  preference = format;
  for (const listener of listeners) listener();
}

if (typeof window !== "undefined") {
  window.addEventListener("storage", (event) => {
    if (event.key === TIME_FORMAT_KEY || event.key === null) update(readTimeFormat());
  });
}

export function setTimeFormat(format: TimeFormat) {
  try {
    if (format === "system") localStorage.removeItem(TIME_FORMAT_KEY);
    else localStorage.setItem(TIME_FORMAT_KEY, format);
  } catch {
    // The preference still applies in this window.
  }
  update(format);
}

function subscribe(listener: () => void) {
  listeners.add(listener);
  return () => { listeners.delete(listener); };
}

export function useTimeFormat(): TimeFormat {
  return useSyncExternalStore(subscribe, () => preference);
}

export const hourCycle = () => preference === "12-hour" ? "h12" : preference === "24-hour" ? "h23" : undefined;

export function formatTime(at: Date, options: Intl.DateTimeFormatOptions = { hour: "numeric", minute: "2-digit" }): string {
  return at.toLocaleString(undefined, { ...options, hourCycle: hourCycle() });
}

export function dateTimeTitle(at: Date): string {
  return formatTime(at, { year: "numeric", month: "numeric", day: "numeric", hour: "numeric", minute: "numeric", second: "numeric" });
}
