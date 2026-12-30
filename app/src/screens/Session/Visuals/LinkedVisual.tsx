import { useEffect, useMemo, useState } from "react";
import { DaemonError, type DaemonClient, type VisualDTO } from "../../../api/client";
import type { Visuals } from "./useVisuals";
import { VisualReader } from "./VisualReader";

/* SessionScreen already watches its own list. A Library plan only needs it once.
   Answers to a link outside that list stay with this reader. */
export function LinkedVisual({ client, root, id, repo, back, source, asking }: {
  client: DaemonClient; root: string; id: string; repo?: string; back(): void;
  source?: Visuals; asking?: boolean;
}) {
  const local = source?.visuals?.find(row => row.id === id);
  const lookup = !source ? "library" : local || source.loading ? null : "linked";
  const request = useMemo(() => lookup && { client, root, id, lookup }, [client, root, id, lookup]);
  const [result, setResult] = useState<{ request: typeof request; visual: VisualDTO | null; failed?: boolean }>();
  useEffect(() => {
    if (!request) return;
    const { client, root, id, lookup } = request;
    let live = true;
    async function read() {
      try {
        const localRow = lookup === "library" ? (await client.visuals(root)).find(row => row.id === id) : undefined;
        if (!live) return;
        const row = localRow ?? await client.linkedVisual(root, id);
        if (live) setResult({ request, visual: row.id === id && row.kind !== "plan" ? row : null });
      } catch (error) {
        if (live) setResult({ request, visual: null, failed: !(error instanceof DaemonError && error.status === 404) });
      }
    }
    void read();
    return () => { live = false; };
  }, [request]);
  const current = result?.request === request ? result : undefined;
  const visual = local ?? current?.visual ?? null;
  // A linked visual can be another repo's: Export follows that repo's policy.
  return <VisualReader client={client} repo={visual?.repo ?? repo} asking={asking} onBack={back}
    visual={visual} loading={!local && !current}
    missing={current?.failed ? <span role="alert">Couldn't load this visual.</span> : <span data-state="unavailable">This visual isn't available.</span>}
    onRead={local ? source?.read : undefined}
    onAnswered={local && source ? source.put : visual => setResult(old => old?.request === request ? { request, visual } : old)} />;
}
