import { useEffect, useState } from "react";
import type { DaemonClient } from "../../api/client";
import { folderOf, placedFolders } from "../Library/libraryStages";
import { BackButton, message } from "../Session/Visuals/chrome";
import { LibraryDesign } from "../Session/Visuals/LibraryDesign";

type Resolution = { repo?: string; error?: string };

export function InboxDesign({ client, docId, title, repo, onBack }: {
  client: DaemonClient;
  docId: string;
  title?: string;
  repo?: string;
  onBack(): void;
}) {
  const [resolved, setResolved] = useState<{ client: DaemonClient; docId: string; result: Resolution }>();
  useEffect(() => {
    if (repo) return;
    let live = true;
    // An Inbox card without a session can still belong to a project through its Library folder.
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
  }, [client, docId, repo]);

  const result = resolved?.client === client && resolved.docId === docId ? resolved.result : undefined;
  if (repo || (result && result.error === undefined)) {
    return <LibraryDesign client={client} docId={docId} title={title} repo={repo ?? result?.repo} onBack={onBack} backLabel="Inbox" hideSidebar />;
  }
  return (
    <div className="p-s3">
      <BackButton onBack={onBack} label="Inbox" />
      <p className="text-sm text-ink-3" role={result ? "alert" : "status"}>{result ? `Couldn't open this plan: ${result.error}` : "Opening…"}</p>
    </div>
  );
}
