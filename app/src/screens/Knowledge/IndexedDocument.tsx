import { useEffect, useState } from "react";
import type { DaemonClient } from "../../api/client";
import { card } from "../../components/ui";
import { BackButton, message } from "../Session/Visuals/chrome";
import { Markdown } from "./Markdown";

export function IndexedDocument({ client, repo, id, section, onBack, backLabel = "Inbox" }: {
  backLabel?: string;
  client: DaemonClient;
  repo: string;
  id: number;
  section?: string;
  onBack(): void;
}) {
  const [doc, setDoc] = useState<Awaited<ReturnType<DaemonClient["kbDoc"]>>>();
  const [error, setError] = useState<string>();
  useEffect(() => {
    let live = true;
    client.kbDoc(repo, String(id)).then(
      (doc) => { if (live) setDoc(doc); },
      (error: unknown) => { if (live) setError(message(error)); },
    );
    return () => { live = false; };
  }, [client, repo, id]);

  return <div className="flex min-h-0 flex-1 flex-col gap-s2 overflow-auto p-s3">
    <BackButton onBack={onBack} label={backLabel} />
    {error && <p role="alert">{error}</p>}
    {!doc && !error && <p role="status">Opening…</p>}
    {doc && <article className={`${card} flex min-w-0 flex-col gap-s2 px-s3 py-s2`}>
      {doc.title && <h2 className="text-xl font-semibold tracking-tight">{doc.title}</h2>}
      <Markdown text={doc.text} section={section} />
    </article>}
  </div>;
}
