import { useContext, useEffect, useState } from "react";
import type { DaemonClient } from "../../api/client";
import { SessionsContext } from "../../store/sessions";
import { folderOf, placedFolders } from "../Library/libraryStages";
import { message } from "../Session/Visuals/chrome";
import { sharedPlanUnavailable } from "../Session/Visuals/docSource";

type Resolution = { kind: "ready"; repo?: string } | { kind: "unavailable"; message: string } | { kind: "failed"; error: string };
type Client = Partial<Pick<DaemonClient, "doc" | "libraryFolders">>;

export function useInboxDesignRepo(client: Client, docId: string, { repo, sessionRoot, orgVersion, fromWorkRequest }: {
  repo?: string; sessionRoot?: string; orgVersion?: number; fromWorkRequest?: boolean;
}): Resolution | undefined {
  const feed = useContext(SessionsContext);
  const linkedRepo = repo ?? (sessionRoot ? feed?.repoOf(sessionRoot) : null);
  const waitingForSession = !!sessionRoot && feed?.repos === null && feed.error === null;
  const sessionError = sessionRoot && feed?.repos === null ? feed.error : null;
  const [resolved, setResolved] = useState<{ client: Client; docId: string; result: Resolution }>();
  const result = resolved?.client === client && resolved.docId === docId ? resolved.result : undefined;
  const ready = result?.kind === "ready";
  useEffect(() => {
    // Keep the project's scope for the open reader even if its session leaves the feed.
    if (ready) return;
    if (linkedRepo || !client.doc || !client.libraryFolders) {
      setResolved({ client, docId, result: { kind: "ready", repo: linkedRepo ?? undefined } });
      return;
    }
    if (waitingForSession) return;
    let live = true;
    // A plan without a session repo can still belong to a project through its Library folder.
    const resolving = client.doc(docId).then(async (doc): Promise<Resolution> => {
      const folder = folderOf(doc);
      const repo = folder ? placedFolders((await client.libraryFolders!()).scopes).find(entry => entry.key === folder)?.repo ?? undefined : undefined;
      return !repo && sessionError ? { kind: "failed", error: sessionError } : { kind: "ready", repo };
    }, (error): Resolution => {
      const unavailable = fromWorkRequest && sharedPlanUnavailable(error);
      return unavailable ? { kind: "unavailable", message: unavailable } : { kind: "failed", error: message(error) };
    });
    resolving.then(
      (result) => { if (live) setResolved({ client, docId, result }); },
      (error) => { if (live) setResolved({ client, docId, result: { kind: "failed", error: message(error) } }); },
    );
    return () => { live = false; };
  }, [client, docId, linkedRepo, ready, sessionError, waitingForSession, orgVersion, fromWorkRequest]);
  return result;
}
