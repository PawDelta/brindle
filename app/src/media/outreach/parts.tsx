import { useState, type ReactNode } from "react";
import { ChevronRightIcon } from "../../components/icons";
import { CARD, PersonFace, PlatformMark, segment, SEGMENTS, WorkspaceLogo } from "../parts";
import { HeartIcon, RepostIcon, SpeechIcon } from "./icons";
import type { Counts, Past, Who } from "./types";

/* Small pieces Replies, Listening, Outreach and Automation share. */

/* A person's face with the platform they are on at its lower right, as the mockups draw it. */
export function Avatar({ who, size = 28 }: { who: Pick<Who, "name" | "platform" | "tone">; size?: number }) {
  const badge = Math.round(size * 0.5);
  return (
    <span className="relative shrink-0" style={{ width: size, height: size }}>
      <PersonFace name={who.name} size={size} tone={who.tone} />
      <span className="absolute -bottom-1 -right-1.5 grid place-items-center rounded-full bg-canvas ring-1 ring-line" style={{ width: badge, height: badge }}>
        <PlatformMark platform={who.platform} size={Math.round(badge * 0.62)} />
      </span>
    </span>
  );
}

/* The brand's account: its logo, with the platform mark at its corner. */
export function BrandAvatar({ platform, size = 28 }: { platform: Who["platform"]; size?: number }) {
  const badge = Math.round(size * 0.5);
  return (
    <span className="relative shrink-0" style={{ width: size, height: size }}>
      <WorkspaceLogo size={size} />
      <span className="absolute -bottom-1 -right-1.5 grid place-items-center rounded-full bg-canvas ring-1 ring-line" style={{ width: badge, height: badge }}>
        <PlatformMark platform={platform} size={Math.round(badge * 0.62)} />
      </span>
    </span>
  );
}

/* The view's tabs, side by side next to its title: one is open, each with its count. */
export function Tabs<T extends string>({ label, tabs, value, onChange }: { label: string; tabs: { id: T; label: string; count?: number }[]; value: T; onChange(id: T): void }) {
  return (
    <div role="tablist" aria-label={label} className={SEGMENTS}>
      {tabs.map((t) => (
        <button
          key={t.id}
          type="button"
          role="tab"
          aria-selected={value === t.id}
          onClick={() => onChange(t.id)}
          className={segment(value === t.id)}
        >
          {t.label}
          {t.count !== undefined && <span className="font-mono text-xs text-ink-3">{t.count}</span>}
        </button>
      ))}
    </div>
  );
}

/* A post's replies, reposts and likes. */
export function CountsLine({ counts }: { counts?: Counts }) {
  if (!counts) return null;
  const item = (icon: ReactNode, n: number, label: string) => (
    <span className="flex items-center gap-1.5" aria-label={`${n} ${label}`}>
      {icon}
      {n}
    </span>
  );
  return (
    <p className="mt-s1 flex items-center gap-s3 text-[13px] text-ink-2">
      {item(<SpeechIcon size={16} />, counts.replies, "replies")}
      {item(<RepostIcon size={16} />, counts.reposts, "reposts")}
      {item(<HeartIcon size={16} />, counts.likes, "likes")}
    </p>
  );
}

/* A tab's body: the list on the left, the selected one on the right (stacked on a narrow window). */
export function Split({ list, detail }: { list: ReactNode; detail: ReactNode }) {
  return (
    <div className="flex min-h-0 flex-1 flex-col overflow-y-auto min-[1100px]:grid min-[1100px]:grid-cols-[minmax(0,1fr)_420px] min-[1100px]:grid-rows-[minmax(0,1fr)] min-[1100px]:gap-x-6 min-[1100px]:overflow-hidden">
      <div className="px-10 pb-s4 pt-2 min-[1100px]:overflow-y-auto min-[1100px]:pr-0">{list}</div>
      <aside className="px-10 pb-s4 pt-2 min-[1100px]:overflow-y-auto min-[1100px]:pl-0"><div className={`${CARD} px-6 py-5 empty:hidden`}>{detail}</div></aside>
    </div>
  );
}

/* One row of a list: a face, the person's name, a line, and what sits at its end. */
export function Row({ who, name, line, tail, selected, onSelect }: { who: Who; name: ReactNode; line: ReactNode; tail?: ReactNode; selected: boolean; onSelect(): void }) {
  return (
    <li>
      <button
        type="button"
        onClick={onSelect}
        aria-current={selected || undefined}
        className={`grid w-full grid-cols-[32px_minmax(0,1fr)_auto] items-center gap-x-4 rounded-2xl px-4 py-3.5 text-left ${selected ? "bg-[var(--m-selected-row)]" : "hover:bg-[var(--m-hover)]"}`}
      >
        <Avatar who={who} size={32} />
        <span className="min-w-0">
          <span className="block truncate text-sm leading-5">{name}</span>
          <span className="block truncate text-[13px] leading-[19px] text-ink-2">{line}</span>
        </span>
        <span className="flex items-center justify-end gap-s2 whitespace-nowrap text-[13px] text-ink-2">{tail}</span>
      </button>
    </li>
  );
}

/* A person's name and handle, as a list row's first line. */
export const NameLine = ({ who, extra }: { who: Who; extra?: string }) => (
  <>
    <span className="font-medium">{who.name}</span> <span className="text-ink-2">{who.handle}{extra}</span>
  </>
);

/* The selected row's person: face, name and handle, the time at the far end. */
export function DetailHead({ who, when }: { who: Who; when: string }) {
  return (
    <header className="flex items-center gap-s2">
      <Avatar who={who} size={40} />
      <div className="min-w-0 flex-1">
        <h2 className="truncate text-base font-semibold leading-5">{who.name}</h2>
        <p className="truncate text-[13px] text-ink-2">{who.handle}</p>
      </div>
      <span className="font-mono text-[13px] text-ink-3">{when}</span>
    </header>
  );
}

/* A list that stays folded until it is opened: "Set aside 4", with the rows it holds. */
export function Folded({ label, rows }: { label: string; rows: Past[] }) {
  const [open, setOpen] = useState(false);
  if (rows.length === 0) return null;
  return (
    <div className="mt-s4">
      <button type="button" aria-expanded={open} onClick={() => setOpen((o) => !o)} className="flex items-center gap-2 px-3 text-[13px] text-ink-2 hover:text-ink">
        <ChevronRightIcon size={14} className={open ? "rotate-90" : ""} />
        {label} <span className="font-mono text-xs text-ink-3">{rows.length}</span>
      </button>
      {open && (
        <ul aria-label={label} className="mt-s1">
          {rows.map((r) => (
            <li key={r.id} className="grid grid-cols-[32px_minmax(0,1fr)_auto] items-center gap-x-s2 border-t border-line px-3 py-[11px] first:border-t-0">
              <Avatar who={r.who} size={32} />
              <span className="min-w-0">
                <span className="block truncate text-sm leading-5 text-ink-2"><NameLine who={r.who} /></span>
                <span className="block truncate text-[13px] leading-[19px] text-ink-3">{r.line}</span>
              </span>
              <span className="flex items-center gap-s2 whitespace-nowrap text-[13px] text-ink-3">
                <span>{r.note}</span>
                <span className="w-12 text-right font-mono text-xs">{r.when}</span>
              </span>
            </li>
          ))}
        </ul>
      )}
    </div>
  );
}
