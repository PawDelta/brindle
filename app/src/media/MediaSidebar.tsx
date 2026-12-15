import { useState, type ComponentType } from "react";
import type { MediaView } from "../routes";
import { NAV_COUNTS } from "./fixtures";
import { AtIcon, CalendarIcon, ChevronsUpDownIcon, LayersIcon, PenIcon, RepliesIcon, SearchGlyph, SettingsIcon, TodayNavIcon } from "./icons";
import { PersonFace, WorkspaceLogo } from "./parts";

/* Media's own sidebar: it stands in the app's place while Media is open. At the top the workspace (and the way
   back to the Dev sidebar), a search, then Today, Calendar, Drafts, Replies, Sources and Accounts, with
   Settings and the person at the foot. */

const NAV: { id: MediaView; label: string; icon: ComponentType<{ size?: number }>; count?: number }[] = [
  { id: "today", label: "Today", icon: TodayNavIcon, count: NAV_COUNTS.today },
  { id: "calendar", label: "Calendar", icon: CalendarIcon },
  { id: "drafts", label: "Drafts", icon: PenIcon, count: NAV_COUNTS.drafts },
  { id: "replies", label: "Replies", icon: RepliesIcon },
  { id: "sources", label: "Sources", icon: LayersIcon },
  { id: "accounts", label: "Accounts", icon: AtIcon },
];

const WORKSPACE = "Coldframe";
const PERSON = "Sam Ortiz";

export function MediaSidebar({ view, onView, onDev, onSettings }: { view: MediaView; onView(view: MediaView): void; onDev(): void; onSettings(): void }) {
  const [switching, setSwitching] = useState(false);
  return (
    <aside className="flex min-h-0 w-[232px] shrink-0 flex-col border-r border-line bg-canvas-2 px-s1 pb-s1 pt-s2 text-[13px] text-ink" aria-label="Media sidebar">
      <div className="relative px-1">
        <button
          type="button"
          aria-haspopup="menu"
          aria-expanded={switching}
          onClick={() => setSwitching((o) => !o)}
          className="flex w-full items-center gap-2 rounded-md px-1 py-1 text-left hover:bg-surface-2"
        >
          <WorkspaceLogo size={24} />
          <span className="min-w-0 flex-1 truncate text-sm font-medium">{WORKSPACE}</span>
          <ChevronsUpDownIcon size={14} className="text-ink-3" />
        </button>
        {switching && (
          <div role="menu" aria-label="Switch workspace" className="absolute inset-x-1 top-full z-10 mt-1 rounded-md border border-line-strong bg-canvas-2 p-1 shadow-lg">
            <button type="button" role="menuitemradio" aria-checked="true" onClick={() => setSwitching(false)} className="flex w-full items-center gap-2 rounded-md px-2 py-1.5 text-left hover:bg-surface-2">
              <WorkspaceLogo size={18} />
              {WORKSPACE}
            </button>
            <button type="button" role="menuitemradio" aria-checked="false" onClick={onDev} className="flex w-full items-center gap-2 rounded-md px-2 py-1.5 text-left text-ink-2 hover:bg-surface-2 hover:text-ink">
              <span aria-hidden className="grid size-[18px] place-items-center rounded-full bg-surface-2 text-[10px] font-semibold">d</span>
              Dev
            </button>
          </div>
        )}
      </div>
      <div className="px-1 pt-s2">
        <button type="button" className="flex w-full items-center gap-2 rounded-md border border-line-strong px-2 py-[5px] text-left text-ink-3 hover:text-ink-2">
          <SearchGlyph size={15} />
          <span className="flex-1">Search</span>
          <kbd className="rounded border border-line-strong px-1 font-mono text-[10px] leading-4">⌘K</kbd>
        </button>
      </div>
      <nav aria-label="Media" className="mt-s2 flex flex-col gap-0.5 px-1">
        {NAV.map(({ id, label, icon: Icon, count }) => (
          <button
            key={id}
            type="button"
            aria-current={view === id ? "page" : undefined}
            onClick={() => onView(id)}
            className={`flex items-center gap-2.5 rounded-md px-2 py-[7px] text-left ${view === id ? "bg-surface-2 text-ink" : "text-ink-2 hover:bg-surface-2/60 hover:text-ink"}`}
          >
            <Icon size={17} />
            <span className="flex-1">{label}</span>
            {count !== undefined && <span className="font-mono text-xs text-ink-3">{count}</span>}
          </button>
        ))}
      </nav>
      <span className="flex-1" />
      <div className="px-1">
        <button type="button" onClick={onSettings} className="flex w-full items-center gap-2.5 rounded-md px-2 py-[7px] text-left text-ink-2 hover:bg-surface-2/60 hover:text-ink">
          <SettingsIcon size={17} />
          Settings
        </button>
      </div>
      <div className="mx-1 mt-s1 flex items-center gap-2.5 border-t border-line px-2 pt-s1">
        <PersonFace name={PERSON} size={24} tone={0} />
        <span className="truncate text-ink-2">{PERSON}</span>
      </div>
    </aside>
  );
}
