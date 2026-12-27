import { useEffect, useRef, useState, type ReactElement } from "react";
import type { AnalysisDoc, AnalysisDocDetail, DaemonClient } from "../../api/client";
import { sharedDocs } from "../../api/libraryReads";
import { FileIcon } from "../../components/icons";
import { parseDeepLink, parseDocLink } from "../../lib/deeplink";
import { useLibraryChanges, useLibraryDocChanges, useLibraryPlanChanges, useLibrarySignIn } from "../../store/libraryReader";
import { useAppState } from "../../store/useStore";
import { changedAgo, isPlanDoc, newestFirst, stageOf, type DesignRecord } from "../Library/libraryStages";
import { addChoice } from "../Session/Chat/Composer";
import { LibraryDesign } from "../Session/Visuals/LibraryDesign";
import type { MentionScope } from "../Session/Visuals/Mentions";
import { useChatPeople, useDirectoryAccount } from "./people";

const isPlan = (doc: AnalysisDoc, record?: DesignRecord) => doc.kind === "plan" || isPlanDoc(doc, record);
const onThisMac = (doc: AnalysisDoc) => !!doc.draft || !!doc.local_only;
export const isLinkablePlan = (doc: AnalysisDoc, record?: DesignRecord) => isPlan(doc, record) && !onThisMac(doc);
export interface LinkableDocs {
  docs: AnalysisDoc[] | "loading" | "failed";
  channelDocs: ReadonlySet<string>;
  sharing: AnalysisDoc | null;
  share(doc: AnalysisDoc): void;
  closeShare(): void;
  refresh(): void;
}

export function planMentions(people: MentionScope | undefined, { docs, share }: LinkableDocs, pick: (doc: AnalysisDoc) => void): MentionScope | undefined {
  const available = Array.isArray(docs) ? docs : [];
  if (!available.length) return people;
  return { ...(people ?? { people: [], repliesReach: false }), plans: available.map((doc) => ({
    key: doc.id, name: doc.title || doc.id, kind: `${kindOf(doc)}${onThisMac(doc) ? " · Only on this Mac" : ""}`,
    owner: people?.people.find((p) => p.key === doc.created_by)?.full, changed: changedAgo(doc.updated_at), pick: () => onThisMac(doc) ? share(doc) : pick(doc),
  })) };
}

export function useLinkableDocs(client: DaemonClient, conv: string, enabled: boolean): LinkableDocs {
  const currentAccount = useDirectoryAccount(conv);
  const signIn = useLibrarySignIn();
  const changes = useLibraryChanges();
  const plans = useLibraryPlanChanges(enabled);
  const [docs, setDocs] = useState<LinkableDocs["docs"]>("loading");
  const [attempt, setAttempt] = useState(0);
  const [sharing, setSharing] = useState<AnalysisDoc | null>(null);
  const [channelDocs, setChannelDocs] = useState<ReadonlySet<string>>(new Set());
  const head = useAppState((s) => s.chat.convs[conv]?.head);
  useEffect(() => {
    if (!enabled) return;
    const account = currentAccount();
    if (!account) { setDocs("failed"); return; }
    let live = true;
    void sharedDocs(client, { drafts: true, expected_org: account.org, expected_sub: account.sub }, `${signIn.generation(changes, plans)}:${attempt}`).then(
      (got) => { if (live && currentAccount() && signIn.current()) setDocs(got.docs.filter((d) => !onThisMac(d) || isPlan(d))); },
      () => { if (live && currentAccount()) setDocs((shown) => Array.isArray(shown) ? shown : "failed"); });
    return () => { live = false; };
  }, [client, enabled, currentAccount, changes, attempt, plans, signIn]);
  useEffect(() => {
    const account = currentAccount();
    if (!enabled || !account) return;
    let live = true;
    void client.chatChannelPlans(conv, account).then(({ plans: found }) => {
      if (live && currentAccount()) setChannelDocs(new Set((found ?? []).filter((p) => p.can_open).map((p) => p.id)));
    }, () => undefined);
    return () => { live = false; };
  }, [client, conv, enabled, currentAccount, head, changes]);
  return { docs: currentAccount() ? docs : "failed", channelDocs, sharing, share: (doc) => { if (currentAccount()) setSharing(doc); },
    closeShare: () => { setSharing(null); setAttempt((n) => n + 1); }, refresh: () => setAttempt((n) => n + 1) };
}

const kindOf = (doc: AnalysisDoc) => isPlan(doc) ? "Plan" : doc.kind === "analysis" ? "Note" : (doc.kind || "Document").replace(/^./, (c) => c.toUpperCase());
function distance(a: string, b: string): number {
  let row = Array.from({ length: b.length + 1 }, (_, i) => i);
  for (let i = 0; i < a.length; i++) {
    const next = [i + 1];
    for (let j = 0; j < b.length; j++) next.push(Math.min(next[j] + 1, row[j + 1] + 1, row[j] + Number(a[i] !== b[j])));
    row = next;
  }
  return row[b.length];
}

interface LibraryLinkProps extends LinkableDocs {
  client: DaemonClient;
  conv: string;
  visible: boolean;
  onClose(): void;
  onLink(doc: AnalysisDoc): void;
  disabled?: boolean;
}

export function LibraryLink({ client, conv, channelDocs, docs, refresh, share, visible, onClose, onLink, disabled = false }: LibraryLinkProps): ReactElement {
  const [open, setOpen] = useState(false);
  const [query, setQuery] = useState("");
  const [kind, setKind] = useState("All");
  const [selected, setSelected] = useState<string>();
  const [detail, setDetail] = useState<{ id: string; value: AnalysisDocDetail | null }>();
  const [access, setAccess] = useState<{ id: string; missing: number | null }>();
  const [resolved, setResolved] = useState<{ query: string; id: string }>();
  const currentAccount = useDirectoryAccount(conv);
  const people = useChatPeople();
  const input = useRef<HTMLInputElement>(null);
  if (!visible && open) setOpen(false);
  const all = newestFirst(Array.isArray(docs) ? docs : []);
  const kinds = [...new Set(all.map(kindOf))];
  const eligible = all.filter((d) => kind === "All" || kindOf(d) === kind);
  const docLink = parseDocLink(query.trim());
  const planLink = parseDeepLink(query.trim());
  const needle = (docLink?.doc ?? (resolved?.query === query ? resolved.id : query.trim())).toLowerCase();
  const linkQuery = !!docLink || !!planLink;
  const linkId = docLink ? (!docLink.org || docLink.org === currentAccount()?.org ? docLink.doc : null)
    : planLink && resolved?.query === query ? resolved.id : null;
  const matching = eligible.filter((d) => linkQuery ? !!linkId && d.id === linkId : !needle || `${d.title ?? ""} ${d.id}`.toLowerCase().includes(needle));
  const rows = matching.length || !needle || linkQuery ? matching.sort((a, b) => Number(!!channelDocs?.has(b.id)) - Number(!!channelDocs?.has(a.id)))
    : [...eligible].sort((a, b) => distance(needle, (a.title ?? a.id).toLowerCase()) - distance(needle, (b.title ?? b.id).toLowerCase())).slice(0, 5);
  const current = rows.find((d) => d.id === selected) ?? rows[0];
  const docChange = useLibraryDocChanges(current?.id ?? "");
  useEffect(() => {
    const link = parseDeepLink(query.trim());
    if (!open || !link) return;
    let live = true;
    void client.shareLinkDesign(link.token).then((doc) => {
      if (live && currentAccount()) setResolved({ query, id: doc.id });
    }, () => undefined);
    return () => { live = false; };
  }, [client, query, open, currentAccount]);
  useEffect(() => {
    if (!open || !current || onThisMac(current)) return;
    const id = current.id;
    let live = true;
    setDetail(undefined);
    void client.doc(id).then((value) => { if (live && currentAccount()) setDetail({ id, value }); }, () => { if (live) setDetail({ id, value: null }); });
    return () => { live = false; };
  }, [client, current?.id, open, currentAccount]);
  useEffect(() => {
    if (!open || !current || onThisMac(current)) return;
    const account = currentAccount();
    if (!account) return;
    const id = current.id;
    let live = true;
    setAccess(undefined);
    void client.chatMembers(conv, account, id).then(({ members }) => {
      if (!live || !currentAccount()) return;
      const others = members.filter((m) => m.sub && m.sub !== account.sub && m.member !== false && !m.ai && (m.kind ?? "person") === "person");
      setAccess({ id, missing: others.some((m) => m.can_open_plan == null) ? null : others.filter((m) => m.can_open_plan === false).length });
    }, () => { if (live) setAccess({ id, missing: null }); });
    return () => { live = false; };
  }, [client, conv, current?.id, open, currentAccount, people?.memberKey, docChange]);
  const pick = (doc: AnalysisDoc) => {
    if (onThisMac(doc)) { share(doc); return; }
    const read = detail?.id === doc.id ? detail.value : null;
    onLink(read ? { ...doc, chat_stage: stageOf(doc, new Map(), read) ?? undefined } : doc); setOpen(false); onClose();
  };
  const record = current && detail?.id === current.id ? detail.value : undefined;
  const previewAccess = current && access?.id === current.id ? access.missing : null;
  const owner = current?.created_by ? people?.rows.get(current.created_by) : undefined;
  return <>
    <button type="button" data-action="library-link" disabled={disabled} aria-label="Link a Library document" title="Link a Library document"
      className={addChoice} onClick={() => { refresh(); setQuery(""); setKind("All"); setSelected(undefined); setOpen(true); }}><FileIcon size={15} />Link a Library item</button>
    {open && <div role="dialog" aria-label="Find a Library document" className="absolute bottom-0 left-0 z-30 flex h-[min(450px,60vh)] w-[min(860px,calc(100vw-48px))] overflow-hidden rounded-lg border border-line-strong bg-surface shadow-lg" onKeyDown={(e) => { if (e.key === "Escape") { e.preventDefault(); e.stopPropagation(); setOpen(false); onClose(); } }}>
      <div className="flex min-w-0 flex-[3] flex-col">
      <input ref={input} autoFocus role="combobox" aria-label="Library document to link" aria-expanded="true" aria-controls="doc-finder-list" value={query}
        className="w-full border-b border-line bg-transparent px-4 py-3 text-sm text-ink outline-none" placeholder="Search or paste a link" onChange={(e) => { setQuery(e.target.value); setSelected(undefined); }}
        onKeyDown={(e) => {
          if (e.key === "ArrowDown" || e.key === "ArrowUp") { e.preventDefault(); if (rows.length) setSelected(rows[(Math.max(0, rows.indexOf(current)) + (e.key === "ArrowDown" ? 1 : rows.length - 1)) % rows.length].id); }
          if (e.key === "Enter" && current) { e.preventDefault(); pick(current); }
        }} />
      <div className="flex gap-1 border-b border-line px-3 py-2" role="tablist" aria-label="Document kind">{["All", ...kinds].map((k) => <button key={k} type="button" role="tab" aria-selected={kind === k} onClick={() => { setKind(k); setSelected(undefined); input.current?.focus(); }} className="rounded px-2 py-1 text-xs text-ink-2 aria-selected:bg-surface-2 aria-selected:text-ink">{k}</button>)}</div>
      <div id="doc-finder-list" role="listbox" className="min-h-0 min-w-0 flex-1 overflow-auto p-2">
        {docs === "loading" ? <p role="status">Loading the Library…</p> : docs === "failed" ? <p role="alert">The Library couldn't be read.</p> : <>
          {!!needle && !matching.length && <p className="px-2 py-1 text-xs text-ink-3">No exact matches. Closest names:</p>}
          {rows.map((d, i) => <div key={d.id}>
            {(!i || !!channelDocs?.has(d.id) !== !!channelDocs?.has(rows[i - 1].id)) && <div className="px-2 pt-2 text-xs font-semibold text-ink-3">{channelDocs?.has(d.id) ? "In this channel" : "Recent"}</div>}
            <button type="button" role="option" aria-selected={current?.id === d.id} className="flex w-full items-center gap-2 rounded px-2 py-2 text-left text-sm aria-selected:bg-surface-2" onMouseEnter={() => setSelected(d.id)} onFocus={() => setSelected(d.id)} onClick={() => setSelected(d.id)} onDoubleClick={() => pick(d)}><FileIcon size={16} /><span className="min-w-0 flex-1"><span className="block truncate">{d.title || d.id}</span><span className="block text-xs text-ink-3">{kindOf(d)}{d.created_by && people?.rows.get(d.created_by) ? ` · ${people.rows.get(d.created_by)?.name || people.rows.get(d.created_by)?.handle}` : ""}{onThisMac(d) ? " · Only on this Mac" : ""}</span></span><span className="text-xs text-ink-3">{changedAgo(d.updated_at)}</span></button>
          </div>)}
        </>}
      </div><div className="border-t border-line px-4 py-2 text-xs text-ink-3">↑↓ move · ↵ link · esc close</div></div>
      <aside className="flex min-w-0 flex-[2] flex-col overflow-auto border-l border-line p-4 text-sm" aria-live="polite">{current && <>
        <div className="text-xs text-ink-3">{kindOf(current)}{record && ` · ${stageOf(current, new Map(), record)}`}</div><h3 className="my-3 font-serif text-xl font-semibold">{current.title || current.id}</h3>
        <p className="text-xs text-ink-3">{owner?.name || owner?.handle || "Owner unknown"} · {changedAgo(current.updated_at)}</p>
        <p className="my-3 flex-1 whitespace-pre-line font-serif text-ink-2">{record?.files?.map((f) => f.md).join("\n").slice(0, 500) || current.summary || "Preview unavailable"}</p>
        <p className="border-t border-line pt-3 text-xs text-ink-2">{onThisMac(current) ? "Only on this Mac" : previewAccess === null ? "Access unknown" : previewAccess ? `${previewAccess} people can’t open this` : "Everyone in this conversation can open this"}</p>
        <button type="button" data-action="doc-finder-pick" className="mt-4 rounded border border-line-strong px-3 py-1" onClick={() => pick(current)}>{onThisMac(current) ? "Share…" : "Link document"}</button>
      </>}</aside>
    </div>}
  </>;
}

export function ShareLocalPlan({ client, sharing, closeShare }: Pick<LibraryLinkProps, "client" | "sharing" | "closeShare">) {
  return sharing && <div role="dialog" aria-label="Share plan" className="fixed inset-0 z-50 flex bg-canvas"><LibraryDesign client={client} docId={sharing.id} title={sharing.title} draft={sharing.draft} localPlan initialShare onBack={closeShare} /></div>;
}
