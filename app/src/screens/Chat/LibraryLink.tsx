/* The Composer's add slot in a channel (Team chat card l2; docs/design/team-chat/spec.md, section 5.8):
   link one Library document to the next message. The list is the person's own Library (client.docs),
   plans first. A plan that is only on this Mac can't be picked, since a teammate could never open it: it says
   to share it first. The message carries the document's id, and the server keeps its title and kind with it,
   so a member without access still sees what it is. */

import { useEffect, useRef, useState, type ReactElement } from "react";
import type { AnalysisDoc, DaemonClient } from "../../api/client";
import { FileIcon } from "../../components/icons";
import { field } from "../../components/ui";
import { useLibraryChanges } from "../../store/libraryReader";
import { isPlanDoc, type DesignRecord } from "../Library/libraryStages";
import { addChoice } from "../Session/Chat/Composer";
import type { MentionScope } from "../Session/Visuals/Mentions";
import { useDirectoryAccount } from "./people";

interface LibraryLinkProps extends LinkableDocs {
  visible: boolean;
  onClose(): void;
  onLink(doc: AnalysisDoc): void;
  disabled?: boolean;
}

const isPlan = (doc: AnalysisDoc, record?: DesignRecord) => doc.kind === "plan" || isPlanDoc(doc, record);
const onThisMac = (doc: AnalysisDoc) => !!doc.draft || !!doc.local_only;
export const isLinkablePlan = (doc: AnalysisDoc, record?: DesignRecord) => isPlan(doc, record) && !onThisMac(doc);
export interface LinkableDocs {
  docs: AnalysisDoc[] | "loading" | "failed";
  refresh(): void;
}

export function planMentions(people: MentionScope | undefined, { docs }: LinkableDocs, pick: (doc: AnalysisDoc) => void): MentionScope | undefined {
  const plans = Array.isArray(docs) ? docs.filter((doc) => isLinkablePlan(doc)) : [];
  if (!plans.length) return people;
  return { ...(people ?? { people: [], repliesReach: false }), plans: plans.map((doc) => ({
    key: doc.id, name: doc.title || doc.id, pick: () => pick(doc),
  })) };
}

const optionText = (doc: AnalysisDoc) => {
  const title = doc.title || doc.id;
  if (!onThisMac(doc)) return title;
  return `${title} (${doc.draft?.shared ? "shared in another organization" : "share it first"})`;
};

export function useLinkableDocs(client: DaemonClient, conv: string, enabled: boolean): LinkableDocs {
  const currentAccount = useDirectoryAccount(conv);
  const changes = useLibraryChanges();
  const [docs, setDocs] = useState<LinkableDocs["docs"]>("loading");
  const [attempt, setAttempt] = useState(0);
  const answered = useRef(attempt);
  useEffect(() => {
    // Opening the picker reads the list again; the one already here stays up until the new one arrives.
    const again = answered.current !== attempt;
    answered.current = attempt;
    if (!enabled) return;
    const account = currentAccount();
    if (!account) {
      setDocs("failed");
      return;
    }
    let live = true;
    setDocs((shown) => again && Array.isArray(shown) ? shown : "loading");
    client.docs({ drafts: true, expected_org: account.org, expected_sub: account.sub }).then(
      (got) => { if (live && currentAccount()) setDocs([...got.docs.filter((d) => isPlan(d)), ...got.docs.filter((d) => !isPlan(d) && !onThisMac(d))]); },
      () => { if (live && currentAccount()) setDocs((shown) => Array.isArray(shown) ? shown : "failed"); });
    return () => { live = false; };
  }, [client, enabled, currentAccount, changes, attempt]);
  return { docs: currentAccount() ? docs : "failed", refresh: () => setAttempt((n) => n + 1) };
}

export function LibraryLink({ docs, refresh, visible, onClose, onLink, disabled = false }: LibraryLinkProps): ReactElement {
  const [open, setOpen] = useState(false);
  if (!visible && open) setOpen(false);
  if (!open) {
    return (
      <button type="button" data-action="library-link" disabled={disabled} aria-label="Link a Library document" title="Link a Library document"
        className={addChoice}
        onClick={() => { refresh(); setOpen(true); }}>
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
        if (doc && !onThisMac(doc)) {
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
