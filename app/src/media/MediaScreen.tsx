import { PageHeader } from "../components/PageHeader";
import type { MediaView } from "../routes";
import { ACCOUNTS, SOURCES, TODAY } from "./fixtures";
import { AccountsView } from "./AccountsView";
import { SourcesView } from "./SourcesView";
import { TodayView } from "./TodayView";

/* brindle Media's screens. Nothing here shows unless the person has turned Media on: `enabled` is that
   switch (media/enabled.ts; the daemon's own setting once the screens are wired, until then the views
   read fixtures). The view is the route's, and Media's own sidebar (MediaSidebar.tsx, which the app shows
   in the Dev sidebar's place) is what changes it. */

const TITLES: Partial<Record<MediaView, string>> = { calendar: "Calendar", drafts: "Drafts", replies: "Replies" };

/* Calendar, Drafts and Replies are drawn later: until then they open on their title and a line. */
function Placeholder({ title }: { title: string }) {
  return (
    <div className="flex min-h-0 flex-1 flex-col">
      <div className="border-b border-line px-s4 py-s2">
        <PageHeader title={title} />
      </div>
      <p className="px-s4 py-s3 text-sm text-ink-3">Coming soon.</p>
    </div>
  );
}

/* `item` is what a search opened and `visit` the shell's count of navigations: the view stays mounted (so a
   source's rule edits survive) and selects the item again on each navigation, even a repeated hit. */
export function MediaScreen({ enabled, view = "today", item, visit = 0 }: { enabled: boolean; view?: MediaView; item?: string; visit?: number }) {
  if (!enabled) return null;
  return (
    <div data-media className="flex min-h-0 flex-1">
      {view === "today" && <TodayView data={TODAY} focus={item} visit={visit} />}
      {view === "sources" && <SourcesView data={SOURCES} focus={item} visit={visit} />}
      {view === "accounts" && <AccountsView accounts={ACCOUNTS} focus={item} visit={visit} />}
      {TITLES[view] && <Placeholder title={TITLES[view]!} />}
    </div>
  );
}
