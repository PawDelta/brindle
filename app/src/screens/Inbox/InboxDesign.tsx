import { useEffect, useState } from "react";
import type { DaemonClient } from "../../api/client";
import { OrgSwitchPrompt } from "../../components/OrgSwitchPrompt";
import { useSessions } from "../../store/sessions";
import { folderOf, placedFolders } from "../Library/libraryStages";
import { BackButton, message } from "../Session/Visuals/chrome";
import { LibraryDesign } from "../Session/Visuals/LibraryDesign";

type Resolution = { kind: "ready"; repo?: string } | { kind: "failed"; error: string };

export function InboxDesign({ client, docId, title, repo, sessionRoot, onBack, onOpenAccount, refresh }: {
  client: DaemonClient;
  docId: string;
  title?: string;
  repo?: string;
  sessionRoot?: string;
  onBack(): void;
  onOpenAccount?(): void;
  refresh?(): Promise<void>;
}) {
  const { repos, repoOf, error: feedError } = useSessions();
  const linkedRepo = repo ?? (sessionRoot ? repoOf(sessionRoot) : null);
  const waitingForSession = !!sessionRoot && repos === null && feedError === null;
  const sessionError = sessionRoot && repos === null ? feedError : null;
  const [resolved, setResolved] = useState<{ client: DaemonClient; docId: string; result: Resolution }>();
  const [orgVersion, setOrgVersion] = useState(0);
  const result = resolved?.client === client && resolved.docId === docId ? resolved.result : undefined;
  const ready = result?.kind === "ready";
  useEffect(() => {
    // Keep the project's scope for the open reader even if its session leaves the feed.
    if (ready) return;
    if (linkedRepo) {
      setResolved({ client, docId, result: { kind: "ready", repo: linkedRepo } });
      return;
    }
    if (waitingForSession) return;
    let live = true;
    // A plan without a session repo can still belong to a project through its Library folder.
    client.doc(docId).then(async (doc) => {
      const folder = folderOf(doc);
      if (!folder) return undefined;
      const { scopes } = await client.libraryFolders();
      return placedFolders(scopes).find((entry) => entry.key === folder)?.repo ?? undefined;
    }).then(
      (repo) => {
        if (!live) return;
        const result: Resolution = !repo && sessionError ? { kind: "failed", error: sessionError } : { kind: "ready", repo };
        setResolved({ client, docId, result });
      },
      (error) => { if (live) setResolved({ client, docId, result: { kind: "failed", error: message(error) } }); },
    );
    return () => { live = false; };
  }, [client, docId, linkedRepo, ready, sessionError, waitingForSession, orgVersion]);

  if (result?.kind === "ready") {
    return <LibraryDesign client={client} docId={docId} title={title} repo={result.repo} onBack={onBack} onOpenAccount={onOpenAccount} refresh={refresh} backLabel="Inbox" hideSidebar />;
  }
  const error = result?.kind === "failed" ? result.error : null;
  return (
    <div className="p-s3">
      <BackButton onBack={onBack} label="Inbox" />
      {error ? (
        <div className="mt-9 max-w-[780px]">
          <p className="text-sm text-ink-3" role="alert">{`Couldn't open this plan: ${error}`}</p>
          <OrgSwitchPrompt key={docId} client={client} surface="plan" className="mt-s1" refresh={refresh}
            onOpenAccount={onOpenAccount} onSwitched={() => setOrgVersion(version => version + 1)} />
        </div>
      ) : <p className="text-sm text-ink-3" role="status">Opening…</p>}
    </div>
  );
}
