import { InboxIcon, SitesIcon, LinkIcon } from "../components/icons";
import type { MediaView } from "../routes";
import { ACCOUNTS, SOURCES, TODAY } from "./fixtures";
import { AccountsView } from "./AccountsView";
import { SourcesView } from "./SourcesView";
import { TodayView } from "./TodayView";

/* brindle Media's screens. Nothing here shows unless the person has turned Media on: `enabled` is that
   switch (media/enabled.ts; the daemon's own setting once the screens are wired, until then the views
   read fixtures). The view is the route's. */

const NAV: { id: MediaView; label: string; icon: typeof InboxIcon }[] = [
  { id: "today", label: "Today", icon: InboxIcon },
  { id: "sources", label: "Sources", icon: SitesIcon },
  { id: "accounts", label: "Accounts", icon: LinkIcon },
];

export function MediaScreen({ enabled, view = "today", onView }: { enabled: boolean; view?: MediaView; onView(view: MediaView): void }) {
  if (!enabled) return null;
  return (
    <div data-media className="flex min-h-0 flex-1">
      <nav aria-label="Media" className="flex w-[200px] shrink-0 flex-col gap-0.5 border-r border-line p-s1">
        {NAV.map(({ id, label, icon: Icon }) => (
          <button
            key={id}
            type="button"
            aria-current={view === id ? "page" : undefined}
            onClick={() => onView(id)}
            className={`flex items-center gap-s1 rounded-md px-s1 py-2 text-left text-sm ${view === id ? "bg-surface-2 text-ink" : "text-ink-2 hover:bg-surface-2/60 hover:text-ink"}`}
          >
            <Icon size={16} />
            {label}
          </button>
        ))}
      </nav>
      {view === "today" && <TodayView data={TODAY} />}
      {view === "sources" && <SourcesView data={SOURCES} />}
      {view === "accounts" && <AccountsView accounts={ACCOUNTS} />}
    </div>
  );
}
