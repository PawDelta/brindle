/* On or off, as a switch: Settings' rows and the session menu's Private. */
export function Toggle({ id, label, describedBy, checked, disabled, onChange }: { id?: string; label: string; describedBy?: string; checked: boolean; disabled: boolean; onChange(on: boolean): void }) {
  return (
    <button
      id={id}
      type="button"
      role="switch"
      aria-checked={checked}
      aria-label={label}
      aria-describedby={describedBy}
      disabled={disabled}
      className={`relative h-5 w-9 shrink-0 rounded-full border transition-colors disabled:cursor-not-allowed disabled:opacity-50 ${checked ? "border-pass bg-pass" : "border-line-strong bg-surface-2"}`}
      onClick={() => onChange(!checked)}
    >
      <span aria-hidden className={`absolute top-0.5 size-3.5 rounded-full transition-[left] ${checked ? "left-[18px] bg-canvas" : "left-0.5 bg-ink-3"}`} />
    </button>
  );
}
