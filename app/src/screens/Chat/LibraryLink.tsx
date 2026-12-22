/* The Composer's add slot in a channel (Team chat card l2; docs/design/team-chat/spec.md, section 5.8):
   link one Library document to the next message. The list is the person's own Library (client.docs, local
   drafts left out: a teammate could never open one); the message carries the document's id, and the server
   keeps its title and kind with it, so a member without access still sees what it is. */

import { useEffect, useState, type ReactElement } from "react";
import type { AnalysisDoc, DaemonClient } from "../../api/client";
import { CloseIcon, FileIcon } from "../../components/icons";
import { field } from "../../components/ui";
import { useDirectoryAccount } from "./people";

export interface LibraryLinkProps {
  client: DaemonClient;
  conv: string;
  linked: AnalysisDoc | null;
  onLink(doc: AnalysisDoc | null): void;
  disabled?: boolean;
}

export function LibraryLink({ client, conv, linked, onLink, disabled = false }: LibraryLinkProps): ReactElement {
  const currentAccount = useDirectoryAccount(conv);
  const [open, setOpen] = useState(false);
  const [docs, setDocs] = useState<AnalysisDoc[] | "loading" | "failed">("loading");
  useEffect(() => {
    if (!open) return;
    const account = currentAccount();
    if (!account) {
      setDocs("failed");
      return;
    }
    let live = true;
    setDocs("loading");
    client.docs({ expected_org: account.org, expected_sub: account.sub }).then(
      (got) => { if (live && currentAccount()) setDocs(got.docs.filter((d) => !d.draft && !d.local_only)); },
      () => { if (live && currentAccount()) setDocs("failed"); });
    return () => { live = false; };
  }, [client, open, currentAccount]);

  if (linked) {
    return (
      <span data-testid="library-linked" data-doc={linked.id}
        className="inline-flex max-w-[260px] items-center gap-1 rounded-md border border-line px-1.5 py-0.5 text-xs text-ink-2">
        <FileIcon size={13} className="flex-none text-ink-3" />
        <span className="truncate">{linked.title || "Untitled"}</span>
        <button type="button" aria-label="Remove the Library link" className="text-ink-3 hover:text-ink" onClick={() => onLink(null)}>
          <CloseIcon size={12} />
        </button>
      </span>
    );
  }
  if (!open) {
    return (
      <button type="button" data-action="library-link" disabled={disabled} aria-label="Link a Library document" title="Link a Library document"
        className="inline-flex size-7 shrink-0 items-center justify-center rounded-md text-ink-3 hover:bg-surface-2 hover:text-ink focus-visible:outline-2 focus-visible:outline-branch"
        onClick={() => setOpen(true)}>
        <FileIcon size={15} />
      </button>
    );
  }
  return (
    <select aria-label="Library document to link" className={`${field} max-w-[260px] py-0.5 text-xs`} autoFocus value=""
      disabled={!Array.isArray(docs)}
      onBlur={() => setOpen(false)}
      onKeyDown={(e) => { if (e.key === "Escape") setOpen(false); }}
      onChange={(e) => {
        const doc = Array.isArray(docs) ? docs.find((d) => d.id === e.target.value) : undefined;
        if (doc && currentAccount()) onLink(doc);
        setOpen(false);
      }}>
      <option value="">{docs === "loading" ? "Loading the Library…" : docs === "failed" ? "The Library couldn't be read" : "Link a document…"}</option>
      {Array.isArray(docs) && docs.map((d) => <option key={d.id} value={d.id}>{d.title || d.id}</option>)}
    </select>
  );
}
