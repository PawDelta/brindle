import { useEffect, useState } from "react";
import type { DaemonClient } from "../../api/client";
import { useSessions } from "../../store/sessions";
import { folderOf, placedFolders } from "../Library/libraryStages";
import { BackButton, message } from "../Session/Visuals/chrome";
import { LibraryDesign } from "../Session/Visuals/LibraryDesign";

type Resolution = { repo?: string; error?: string };

export function InboxDesign({ client, docId, title, repo, sessionRoot, onBack }: {
  client: DaemonClient;
  docId: string;
  title?: string;
  repo?: string;
  sessionRoot?: string;
  onBack(): void;
}) {
  const { repos, repoOf, error: feedError } = useSessions();
  const linkedRepo = repo ?? (sessionRoot ? repoOf(sessionRoot) : null);
  const waitingForSession = !!sessionRoot && repos === null && feedError === null;
  const [resolved, setResolved] = useState<{ client: DaemonClient; docId: string; result: Resolution }>();
  useEffect(() => {
    if (linkedRepo || waitingForSession) return;
    let live = true;
    // A plan without a session repo can still belong to a project through its Library folder.
    client.doc(docId).then(async (doc) => {
      const folder = folderOf(doc);
      if (!folder) return undefined;
      const { scopes } = await client.libraryFolders();
      return placedFolders(scopes).find((entry) => entry.key === folder)?.repo ?? undefined;
    }).then(
      (repo) => { if (live) setResolved({ client, docId, result: { repo } }); },
      (error) => { if (live) setResolved({ client, docId, result: { error: message(error) } }); },
    );
    return () => { live = false; };
  }, [client, docId, linkedRepo, waitingForSession]);

  const result = resolved?.client === client && resolved.docId === docId ? resolved.result : undefined;
  const error = result?.error ?? (result && sessionRoot && repos === null && !result.repo ? feedError : null);
  if (linkedRepo || (!waitingForSession && result && error === null)) {
    return <LibraryDesign client={client} docId={docId} title={title} repo={linkedRepo ?? result?.repo} onBack={onBack} backLabel="Inbox" hideSidebar />;
  }
  return (
    <div className="p-s3">
      <BackButton onBack={onBack} label="Inbox" />
      <p className="text-sm text-ink-3" role={error ? "alert" : "status"}>{error ? `Couldn't open this plan: ${error}` : "Opening…"}</p>
    </div>
  );
}
