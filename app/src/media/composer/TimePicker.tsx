import { useId, useLayoutEffect, useMemo, useRef, useState, type KeyboardEvent } from "react";
import { flushSync } from "react-dom";
import { ClockIcon } from "../../components/icons";
import { useTimeFormat } from "../../lib/timeFormat";
import { button } from "../parts";
import { clock, clockTime, formatTime } from "../timeFormat";
import { useDismiss } from "../useDismiss";

/* What the picker shows and reads for one clock (../timeFormat). */
function partsOf(clock: Intl.DateTimeFormat) {
  const { locale, hour12: twelveHour, hourCycle } = clock.resolvedOptions();
  const part = (hour: number, type: Intl.DateTimeFormatPartTypes) =>
    clock.formatToParts(clockTime(hour)).find((entry) => entry.type === type)?.value ?? "";
  const periods = [part(0, "dayPeriod"), part(12, "dayPeriod")];
  const sample = clock.formatToParts(clockTime(14, 37));
  return {
    locale, twelveHour, hourCycle, periods,
    periodMarkers: [[periods[0], "am"], [periods[1], "pm"], ["am", "am"], ["pm", "pm"]] as const,
    separator: sample.slice(sample.findIndex((entry) => entry.type === "hour") + 1,
      sample.findIndex((entry) => entry.type === "minute")).map((entry) => entry.value).join(""),
    hours: Array.from({ length: twelveHour ? 12 : 24 }, (_, index) =>
      part(twelveHour ? (index + 1) % 12 : index, "hour")),
    minutes: Array.from({ length: 60 }, (_, minute) =>
      minute.toLocaleString(locale, { minimumIntegerDigits: 2, useGrouping: false })),
    digits: Array.from({ length: 10 }, (_, digit) => digit.toLocaleString(locale)),
  };
}
const pad = (value: number) => String(value).padStart(2, "0");
const pack = (hour: number, minute: number) => `${pad(hour)}:${pad(minute)}`;

function parseTime(text: string, { locale, digits, periodMarkers, separator, hourCycle }: ReturnType<typeof partsOf>) {
  let normalized = text.trim().toLocaleLowerCase(locale);
  digits.forEach((digit, number) => { normalized = normalized.replaceAll(digit, String(number)); });
  for (const [period, suffix] of periodMarkers) {
    if (!period) continue;
    const marker = period.toLocaleLowerCase(locale);
    if (normalized.endsWith(marker)) normalized = normalized.slice(0, -marker.length) + suffix;
    else if (normalized.startsWith(marker)) normalized = normalized.slice(marker.length).trimStart() + suffix;
    else continue;
    break;
  }
  if (separator) normalized = normalized.replace(separator.toLocaleLowerCase(locale), ":");
  const match = /^(\d{1,2})[:.]?(\d{2})\s*(am|pm)?$/.exec(normalized);
  if (!match) return null;
  let hour = Number(match[1]);
  const minute = Number(match[2]);
  const period = match[3];
  if (!period && hour === 24 && hourCycle === "h24") hour = 0;
  if (minute > 59 || (period ? hour < 1 || hour > 12 : hour > 23)) return null;
  if (period) hour = hour % 12 + (period === "pm" ? 12 : 0);
  return pack(hour, minute);
}

function centerSelection(list: HTMLElement) {
  const option = list.querySelector<HTMLElement>('[aria-selected="true"]');
  if (option) list.scrollTop = option.offsetTop - (list.clientHeight - option.offsetHeight) / 2;
}

function Column({ label, values, selected, onSelect, onAccept, emphasizeStep, hideHeading }: {
  label: string; values: string[]; selected: number; onSelect(index: number): void;
  onAccept(): void; emphasizeStep?: boolean; hideHeading?: boolean;
}) {
  const list = useRef<HTMLDivElement>(null);
  useLayoutEffect(() => {
    if (list.current) centerSelection(list.current);
  }, [selected]);

  const navigate = (event: KeyboardEvent) => {
    const steps = emphasizeStep ? FIVE_MINUTE_KEYS : ARROW_KEYS;
    const step = steps.get(event.key);
    if (step) {
      event.preventDefault();
      const index = (selected + step + values.length) % values.length;
      onSelect(index);
      list.current?.querySelectorAll("button")[index]?.focus({ preventScroll: true });
    } else if (event.key === "Enter" && !event.metaKey && !event.ctrlKey) {
      event.preventDefault();
      onAccept();
    }
  };

  return (
    <div className="flex min-h-0 min-w-0 flex-col">
      <span className={`mb-1 text-center text-xs text-ink-3 ${hideHeading ? "invisible" : ""}`}>{label}</span>
      <div ref={list} role="listbox" aria-label={label} onKeyDown={navigate}
        className="relative min-h-0 overflow-y-auto overscroll-contain rounded-[var(--m-r-sm)] bg-surface-2 p-0.5">
        {values.map((name, index) => (
          <button key={index} type="button" role="option"
            aria-selected={selected === index} tabIndex={selected === index ? 0 : -1}
            onClick={(event) => { event.currentTarget.focus({ preventScroll: true }); onSelect(index); }}
            className={`block h-7 w-full rounded-[var(--m-r-sm)] px-1 text-sm tabular-nums focus-visible:outline-2 focus-visible:-outline-offset-2 focus-visible:outline-branch ${selected === index ? "bg-[var(--m-selected)] font-semibold text-ink" : "text-ink-2 hover:bg-[var(--m-press)]"} ${emphasizeStep && index % 5 === 0 ? "font-semibold text-ink" : ""}`}>
            {name}
          </button>
        ))}
      </div>
    </div>
  );
}

const ARROW_KEYS = new Map([["ArrowDown", 1], ["ArrowUp", -1]]);
const FIVE_MINUTE_KEYS = new Map([...ARROW_KEYS, ["PageDown", 5], ["PageUp", -5]]);
const WIDTH = 256;
const HEIGHT = 240;
const MIN_HEIGHT = 160;
const EDGE = 8;
const GAP = 6;
const topLayer = typeof HTMLElement !== "undefined" && "showPopover" in HTMLElement.prototype;

export function TimePicker({ label, value, onChange, disabled, className, pill }: {
  label: string; value: string; onChange(time: string): void; disabled?: boolean; className?: string; pill?: boolean;
}) {
  const [editing, setEditing] = useState(false);
  const [picked, setPicked] = useState<string>();
  const [typed, setTyped] = useState<string>();
  const [invalid, setInvalid] = useState(false);
  const trigger = useRef<HTMLButtonElement>(null);
  const panel = useRef<HTMLDivElement>(null);
  const input = useRef<HTMLInputElement>(null);
  const id = useId();
  const open = editing && !disabled;
  useTimeFormat();
  const current = clock();
  const parts = useMemo(() => partsOf(current), [current]);
  const { twelveHour, periods, hours, minutes } = parts;
  const candidate = typed?.trim() ? parseTime(typed, parts) : picked;
  const selected = candidate ?? picked ?? (value || "09:00");
  const [hour, minute] = selected.split(":").map(Number);
  const shown = value ? formatTime(value) : "Pick a time";
  const close = () => setEditing(false);
  const markInvalid = () => {
    setInvalid(true);
    input.current?.focus();
  };
  useDismiss(open, {
    beforeOutsideClick: true,
    close: (how) => {
      // Schedule and other actions on the same click read the committed value.
      if (how === "outside") {
        if (candidate === null) {
          markInvalid();
          return false;
        }
        if (candidate && candidate !== value) flushSync(() => onChange(candidate));
      }
      close();
    },
  }, trigger, panel);

  useLayoutEffect(() => {
    if (disabled) close();
  }, [disabled]);

  useLayoutEffect(() => {
    if (!open || !trigger.current || !panel.current) return;
    const anchor = trigger.current;
    const popup = panel.current;
    if (topLayer) popup.showPopover();
    const place = () => {
      const rect = anchor.getBoundingClientRect();
      const above = rect.top - EDGE - GAP;
      const below = window.innerHeight - rect.bottom - EDGE - GAP;
      const upward = below < HEIGHT && above > below;
      const width = Math.min(WIDTH, window.innerWidth - 2 * EDGE);
      const height = Math.min(HEIGHT, Math.max(MIN_HEIGHT, upward ? above : below), window.innerHeight - 2 * EDGE);
      const top = upward ? rect.top - GAP - height : rect.bottom + GAP;
      Object.assign(popup.style, {
        left: `${Math.max(EDGE, Math.min(rect.right - width, window.innerWidth - EDGE - width))}px`,
        right: "auto",
        width: `${width}px`,
        height: `${height}px`,
        top: `${Math.max(EDGE, Math.min(top, window.innerHeight - EDGE - height))}px`,
        bottom: "auto",
      });
    };
    place();
    popup.querySelectorAll<HTMLElement>('[role="listbox"]').forEach(centerSelection);
    input.current?.focus({ preventScroll: true });
    window.addEventListener("resize", place);
    window.addEventListener("scroll", place, true);
    return () => {
      window.removeEventListener("resize", place);
      window.removeEventListener("scroll", place, true);
      if (topLayer && popup.isConnected) popup.hidePopover();
    };
  }, [open]);

  const select = (nextHour: number, nextMinute: number) => {
    setPicked(pack(nextHour, nextMinute));
    setTyped(undefined);
    setInvalid(false);
  };
  const accept = () => {
    if (candidate === null) {
      markInvalid();
      return;
    }
    if (selected !== value) onChange(selected);
    trigger.current?.focus({ preventScroll: true });
    close();
  };

  return (
    <>
      <button ref={trigger} type="button" aria-label={label} aria-describedby={`${id}-value`} aria-expanded={open}
        aria-haspopup="dialog" aria-controls={open ? id : undefined} disabled={disabled}
        onClick={() => {
          if (open) { accept(); return; }
          setPicked(undefined);
          setTyped(undefined);
          setInvalid(false);
          setEditing(true);
        }}
        className={className ?? "flex h-[var(--m-h-lg)] min-w-0 items-center gap-2.5 whitespace-nowrap rounded-[var(--m-r-sm)] border border-line-strong px-3 text-sm text-ink focus-visible:outline-2 focus-visible:outline-branch disabled:opacity-50 @max-[420px]:gap-1.5 @max-[420px]:px-2"}>
        {pill && <ClockIcon size={16} className="shrink-0 text-ink-3" />}
        <span id={`${id}-value`} className="truncate">{shown}</span>
      </button>
      {open && (
        <div id={id} ref={panel} popover={topLayer ? "manual" : undefined} role="dialog" aria-label={label}
          onKeyDown={(e) => {
            if (e.key !== "ArrowLeft" && e.key !== "ArrowRight") return;
            const columns = Array.from(e.currentTarget.querySelectorAll('[role="listbox"]'));
            const column = columns.findIndex((item) => item.contains(e.target as Node));
            if (column < 0) return;
            e.preventDefault();
            const next = column + (e.key === "ArrowRight" ? 1 : -1);
            columns[next]?.querySelector<HTMLButtonElement>('[aria-selected="true"]')?.focus();
          }}
          className="fixed z-50 m-0 flex flex-col gap-2 overflow-y-auto rounded-[var(--m-r-md)] border border-line bg-popover p-3 text-ink shadow-[var(--m-shadow-float)]">
          <input ref={input} type="text" aria-label="Type a time" aria-invalid={invalid}
            value={typed ?? formatTime(selected)}
            onFocus={(e) => e.currentTarget.select()}
            onMouseDown={(e) => {
              if (e.button !== 0 || document.activeElement === e.currentTarget) return;
              e.preventDefault();
              e.currentTarget.focus();
            }}
            onChange={(e) => { setTyped(e.target.value); setInvalid(false); }}
            onKeyDown={(e) => {
              if (e.key === "Enter" && !e.metaKey && !e.ctrlKey) { e.preventDefault(); accept(); }
              if (e.key === "ArrowDown") {
                e.preventDefault();
                panel.current?.querySelector<HTMLButtonElement>('[role="option"][aria-selected="true"]')?.focus();
              }
            }}
            className="h-8 w-full shrink-0 rounded-[var(--m-r-sm)] bg-surface-2 px-2 text-sm text-ink focus-visible:outline-2 focus-visible:outline-branch" />
          {invalid && <p role="alert" className="text-xs text-fail">Enter a time such as 9:05 or 2:37 PM.</p>}
          <div className="grid min-h-0 flex-1 auto-cols-fr grid-flow-col gap-2">
            <Column label="Hour" values={hours} selected={twelveHour ? (hour + 11) % 12 : hour} onAccept={accept}
              onSelect={(index) => select(twelveHour ? (index + 1) % 12 + (hour >= 12 ? 12 : 0) : index, minute)} />
            <Column label="Minute" values={minutes} selected={minute} onAccept={accept} emphasizeStep
              onSelect={(index) => select(hour, index)} />
            {twelveHour && <Column label="Period" values={periods} selected={hour >= 12 ? 1 : 0} onAccept={accept} hideHeading
              onSelect={(index) => select(hour % 12 + index * 12, minute)} />}
          </div>
          <button type="button" onClick={accept} className={`${button} shrink-0 self-end`}>Done</button>
        </div>
      )}
    </>
  );
}

/* Keep an empty schedule incomplete until both fields have been picked. */
export function DateTimeFields({ dateLabel, timeLabel, value, onChange, fieldClass, className }: {
  dateLabel: string; timeLabel: string; value: string; onChange(value: string): void;
  fieldClass: string; className?: string;
}) {
  const [partialDate, setPartialDate] = useState("");
  const [date, time = ""] = (value || partialDate).split("T");
  return (
    <div className={`flex min-w-0 flex-wrap gap-2 ${className ?? ""}`}>
      <input type="date" aria-label={dateLabel} value={date}
        className={`${fieldClass} !w-auto min-w-0`}
        onChange={(e) => {
          const next = e.target.value;
          if (next && !time) setPartialDate(next);
          else {
            setPartialDate("");
            onChange(next ? `${next}T${time}` : "");
          }
        }} />
      <TimePicker label={timeLabel} value={time} disabled={!date}
        className={`${fieldClass} !w-auto disabled:opacity-50`}
        onChange={(next) => {
          setPartialDate("");
          onChange(`${date}T${next}`);
        }} />
    </div>
  );
}
