import { setTimeFormat, useTimeFormat, type TimeFormat } from "../lib/timeFormat";

const choices: { value: TimeFormat; label: string }[] = [
  { value: "system", label: "System" },
  { value: "12-hour", label: "12-hour" },
  { value: "24-hour", label: "24-hour" },
];

export function TimeFormatChoices() {
  const format = useTimeFormat();
  return (
    <div role="group" aria-label="Time format" className="flex items-center gap-1">
      {choices.map(({ value, label }) => (
        <button key={value} type="button" aria-pressed={format === value} className={`flex-1 rounded-md px-2 py-1 text-[11px] hover:text-ink ${format === value ? "bg-surface-2 text-ink" : "text-ink-3"}`} onClick={() => setTimeFormat(value)}>
          {label}
        </button>
      ))}
    </div>
  );
}
