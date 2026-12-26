/* The Composer's add slot in a channel (Team chat card l2; docs/design/team-chat/spec.md, section 5.8):
   link one Library document to the next message. The list is the person's own Library (client.docs),
   plans first. A plan that is only on this Mac can't be picked, since a teammate could never open it: it says
   to share it first. The message carries the document's id, and the server keeps its title and kind with it,
   so a member without access still sees what it is. */

import { useEffect, useState, type ReactElement } from "react";
import type { AnalysisDoc, DaemonClient } from "../../api/client";
import { FileIcon } from "../../components/icons";
import { field } from "../../components/ui";
import { isPlanDoc } from "../Library/libraryStages";
import { addChoice } from "../Session/Chat/Composer";
import { useDirectoryAccount } from "./people";

export interface LibraryLinkProps {
  client: DaemonClient;
  conv: string;
  visible: boolean;
  onClose(): void;
  onLink(doc: AnalysisDoc | null): void;
  disabled?: boolean;
}

const isPlan = (doc: AnalysisDoc) => doc.kind === "plan" || isPlanDoc(doc);
const onThisMac = (doc: AnalysisDoc) => !!doc.draft || !!doc.local_only;
const optionText = (doc: AnalysisDoc) => {
  const title = doc.title || doc.id;
  if (!onThisMac(doc)) return title;
  return `${title} (${doc.draft?.shared ? "shared in another organization" : "share it first"})`;
};

export function LibraryLink({ client, conv, visible, onClose, onLink, disabled = false }: LibraryLinkProps): ReactElement {
  const currentAccount = useDirectoryAccount(conv);
  const [open, setOpen] = useState(false);
  const [docs, setDocs] = useState<AnalysisDoc[] | "loading" | "failed">("loading");
  useEffect(() => {
    if (!visible || !open) return;
    const account = currentAccount();
    if (!account) {
      setDocs("failed");
      return;
    }
    let live = true;
    setDocs("loading");
    client.docs({ drafts: true, expected_org: account.org, expected_sub: account.sub }).then(
      (got) => { if (live && currentAccount()) setDocs([...got.docs.filter(isPlan), ...got.docs.filter((d) => !isPlan(d) && !onThisMac(d))]); },
      () => { if (live && currentAccount()) setDocs("failed"); });
    return () => { live = false; };
  }, [client, visible, open, currentAccount]);
  if (!visible && open) setOpen(false);
  if (!open) {
    return (
      <button type="button" data-action="library-link" disabled={disabled} aria-label="Link a Library document" title="Link a Library document"
        className={addChoice}
        onClick={() => {
          setDocs("loading");
          setOpen(true);
        }}>
        <FileIcon size={15} />
        Link a Library item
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
        if (doc && currentAccount()) {
          onLink(doc);
          onClose();
        }
        setOpen(false);
      }}>
      <option value="">{docs === "loading" ? "Loading the Library…" : docs === "failed" ? "The Library couldn't be read" : "Link a document…"}</option>
      {Array.isArray(docs) && docs.map((d) => <option key={d.id} value={d.id} disabled={onThisMac(d)}>{optionText(d)}</option>)}
    </select>
  );
}
