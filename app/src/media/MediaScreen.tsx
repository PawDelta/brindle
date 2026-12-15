import { useEffect, useState } from "react";
import type { DaemonClient } from "../api/client";
import { PageHeader } from "../components/PageHeader";
import type { MediaView } from "../routes";
import { ACCOUNTS, SOURCES, TODAY } from "./fixtures";
import { AccountsView } from "./AccountsView";
import { SourcesView } from "./SourcesView";
import { TodayView } from "./TodayView";
import type { MediaAccount, SourcesData, TodayData } from "./types";

/* brindle Media's screens. Nothing here shows unless the person has turned Media on: `enabled` is that
   switch (media/enabled.ts; the engine's own setting, read through the DaemonClient; the views read the engine's data too, and the
   fixtures only when there is no client). The view is the route's, and Media's own sidebar (MediaSidebar.tsx, which the app shows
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

/* What the engine holds for a view, read when the view opens. Null until it answers, and when it can't. */
function useLoaded<T>(load: (() => Promise<T>) | null): T | null {
  const [data, setData] = useState<T | null>(null);
  useEffect(() => {
    if (!load) return;
    let live = true;
    load().then((d) => { if (live) setData(d); }, () => {});
    return () => { live = false; };
    // The loader is rebuilt on every render; the client is what it depends on.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);
  return load ? data : null;
}

/* Each view's own loader, so it reads its data once, when it opens. Without a client (the demo) the
   fixtures stand in. */
function Today({ client, focus, visit }: { client?: DaemonClient; focus?: string; visit: number }) {
  const data = useLoaded<TodayData>(client ? () => client.mediaToday() : null) ?? (client ? null : TODAY);
  return data && <TodayView data={data} focus={focus} visit={visit} />;
}

function Sources({ client, focus, visit }: { client?: DaemonClient; focus?: string; visit: number }) {
  const data = useLoaded<SourcesData>(client ? () => client.mediaSources() : null) ?? (client ? null : SOURCES);
  return data && <SourcesView data={data} focus={focus} visit={visit} onRule={client && (async (id, rule, was) => (await client.setMediaSourceRule(id, rule, was)).rule)} />;
}

function Accounts({ client, focus, visit }: { client?: DaemonClient; focus?: string; visit: number }) {
  const data = useLoaded<{ accounts: MediaAccount[] }>(client ? () => client.mediaAccounts() : null)?.accounts ?? (client ? null : ACCOUNTS);
  return data && <AccountsView accounts={data} focus={focus} visit={visit} />;
}

/* `item` is what a search opened and `visit` the shell's count of navigations: the view stays mounted (so a
   source's rule edits survive) and selects the item again on each navigation, even a repeated hit. */
export function MediaScreen({ client, enabled, view = "today", item, visit = 0 }: { client?: DaemonClient; enabled: boolean; view?: MediaView; item?: string; visit?: number }) {
  if (!enabled) return null;
  return (
    <div data-media className="flex min-h-0 flex-1">
      {view === "today" && <Today client={client} focus={item} visit={visit} />}
      {view === "sources" && <Sources client={client} focus={item} visit={visit} />}
      {view === "accounts" && <Accounts client={client} focus={item} visit={visit} />}
      {TITLES[view] && <Placeholder title={TITLES[view]!} />}
    </div>
  );
}
