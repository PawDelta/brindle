import type { ReactNode } from "react";
import { segment, SEGMENTS } from "../parts";

/* Small controls Set up, Team and Pause share: an on/off switch, a segmented choice, and the few icons only these
   screens draw. */

export function Switch({ on, label, onChange, describedBy, disabled }: { on: boolean; label: string; onChange(on: boolean): void; describedBy?: string; disabled?: boolean }) {
  return (
    <button
      type="button"
      role="switch"
      aria-label={label}
      aria-describedby={describedBy}
      aria-checked={on}
      disabled={disabled}
      onClick={() => onChange(!on)}
      className={`relative h-[22px] w-10 shrink-0 rounded-full border transition-colors disabled:opacity-45 ${on ? "border-pass bg-pass-soft" : "border-line-strong bg-surface-2"}`}
    >
      <span aria-hidden className={`absolute top-[2px] size-4 rounded-full transition-all ${on ? "left-[20px] bg-pass" : "left-[2px] bg-ink-3"}`} />
    </button>
  );
}

/* One of a few choices, drawn as the editor's switch. */
export function Segmented<T extends string>({ options, value, label, onChange }: { options: { id: T; label: ReactNode; name?: string }[]; value: T; label: string; onChange(v: T): void }) {
  return (
    <div role="radiogroup" aria-label={label} className={SEGMENTS}>
      {options.map((o) => (
        <button
          key={o.id}
          type="button"
          role="radio"
          aria-checked={o.id === value}
          aria-label={o.name}
          onClick={() => onChange(o.id)}
          className={segment(o.id === value)}
        >
          {o.label}
        </button>
      ))}
    </div>
  );
}

type Props = { size?: number; className?: string };

function Icon({ size = 16, className, children }: Props & { children: ReactNode }) {
  return (
    <svg aria-hidden="true" width={size} height={size} viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.6" strokeLinecap="round" strokeLinejoin="round" className={`shrink-0 ${className ?? ""}`}>
      {children}
    </svg>
  );
}

export const PlaneIcon = (p: Props) => (
  <Icon {...p}>
    <path d="M21 4 10.5 14.5M21 4l-6.5 16-4-5.5L5 11z" />
  </Icon>
);
export const PauseIcon = (p: Props) => (
  <Icon {...p}>
    <rect x="6" y="5" width="4" height="14" rx="1" />
    <rect x="14" y="5" width="4" height="14" rx="1" />
  </Icon>
);
export const UserPlusIcon = (p: Props) => (
  <Icon {...p}>
    <circle cx="9.5" cy="8" r="3.5" />
    <path d="M3 20c.5-3.5 3.2-5.5 6.5-5.5M17 9v6M14 12h6" />
  </Icon>
);
