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

export function MediaScreen({ enabled, view = "today", item }: { enabled: boolean; view?: MediaView; item?: string }) {
  if (!enabled) return null;
  // `item` is what a search opened: the view starts with it selected (a new one starts the view afresh)
  return (
    <div data-media className="flex min-h-0 flex-1">
      {view === "today" && <TodayView key={item} data={TODAY} focus={item} />}
      {view === "sources" && <SourcesView key={item} data={SOURCES} focus={item} />}
      {view === "accounts" && <AccountsView key={item} accounts={ACCOUNTS} focus={item} />}
      {TITLES[view] && <Placeholder title={TITLES[view]!} />}
    </div>
  );
}
