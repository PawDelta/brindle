import { useEffect, useState } from "react";
import type { DaemonClient } from "../../api/client";
import type { MediaAnalyticsDTO } from "../../api/schema";
import { ScreenState, type LoadFailure } from "../ScreenState";
import { type Range, AnalyticsView } from "./AnalyticsView";
import { demoAnalytics } from "./analyticsFixture";
import { PLATFORM_NAMES } from "../types";
import { usableRange } from "./analyticsData";

/* The Insights page against the engine: a range and a network, and the analytics for them. Without a client (the
   demo) a made-up range stands in. */

type Loaded = { client: DaemonClient; query: string; data: MediaAnalyticsDTO } | { client: DaemonClient; query: string; failure: LoadFailure };

const pad = (n: number) => String(n).padStart(2, "0");
const day = (d: Date) => `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())}`;

/* The range as days of this machine's calendar, ending today. */
export function bounds(range: Range): { from: string; to: string } {
  if ("from" in range) return { from: range.from, to: range.to };
  const today = new Date();
  const from = new Date(today);
  from.setDate(today.getDate() - (range.days - 1));
  return { from: day(from), to: day(today) };
}

export function InsightsArea({ client, visit, onWentOut }: {
  client?: DaemonClient;
  visit?: number;
  onWentOut?(): void;
}) {
  const [range, setRange] = useState<Range>({ days: 30 });
  const [platform, setPlatform] = useState<string | "all">("all");
  const [loaded, setLoaded] = useState<Loaded>();
  const [accounts, setAccounts] = useState<{ client: DaemonClient; ids: string[] }>();
  const [seen, setSeen] = useState<{ client: DaemonClient; ids: string[] }>();
  const [again, setAgain] = useState(0);
  // A navigation to Insights again starts from the defaults
  useEffect(() => {
    setRange({ days: 30 });
    setPlatform("all");
  }, [visit]);
  useEffect(() => {
    let live = true;
    client?.mediaAccounts().then(
      (found) => { if (live) setAccounts({ client, ids: found.accounts.map((account) => account.platform) }); },
      () => {},     // the range's own posts still name their networks
    );
    return () => { live = false; };
  }, [client, again]);
  const { from, to } = bounds(range);
  const ready = usableRange(from, to);
  const query = `${from}/${to}/${platform}`;
  useEffect(() => {
    if (!client || !ready) return;
    let live = true;
    client.mediaAnalytics({ from, to, platform: platform === "all" ? undefined : platform }).then(
      (data) => {
        if (!live) return;
        setLoaded({ client, query, data });
        setSeen((last) => ({ client, ids: [...(last?.client === client ? last.ids : []), ...data.posts.map((post) => post.platform)] }));
      },
      (error) => { if (live) setLoaded({ client, query, failure: { error } }); },
    );
    return () => { live = false; };
  }, [client, again, from, to, platform, query, ready]);

  const held = client && loaded?.client === client ? loaded : undefined;
  if (held && "failure" in held) {
    return <ScreenState title="Insights" failure={held.failure} client={client}
      onAgain={() => { setLoaded(undefined); setAgain((n) => n + 1); }} />;
  }
  const data = client ? held?.data : ready ? demoAnalytics(from, to, platform) : demoAnalytics();
  if (!data) return <ScreenState title="Insights" loading />;
  const networks = (Object.keys(PLATFORM_NAMES) as (keyof typeof PLATFORM_NAMES)[]).filter(
    (id, index) => index < 3 || id === platform || data.posts.some((post) => post.platform === id)
      || (accounts?.client === client && accounts?.ids.includes(id))
      || (seen?.client === client && seen?.ids.includes(id)),
  );
  return (
    <AnalyticsView
      data={data}
      range={range}
      onRange={setRange}
      platform={platform}
      onPlatform={setPlatform}
      networks={networks}
      pending={!ready || Boolean(held && held.query !== query)}
      onWentOut={onWentOut}
    />
  );
}
