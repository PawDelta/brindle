import { useCallback, useEffect, useId, useLayoutEffect, useRef, useState, type ReactElement } from "react";
import { createPortal } from "react-dom";
import type { AnalysisDoc, AnalysisDocDetail, DaemonClient } from "../../api/client";
import { DaemonError } from "../../api/errors";
import { sharedDocs } from "../../api/libraryReads";
import { CheckIcon, FileIcon, SearchIcon } from "../../components/icons";
import { parseDeepLink, parseDocLink } from "../../lib/deeplink";
import { machine } from "../../lib/platform";
import { useLibraryChanges, useLibraryDocChanges, useLibraryPlanChanges, useLibrarySignIn } from "../../store/libraryReader";
import { useAppState } from "../../store/useStore";
import { BOARD_STAGES, changedAgo, isPlanDoc, newestFirst, signOffs, stageOf, type DesignRecord } from "../Library/libraryStages";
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
  channelStages: ReadonlyMap<string, string>;
  sharing: AnalysisDoc | null;
  share(doc: AnalysisDoc): void;
  closeShare(): void;
  invalidate(): void;
  refresh(): void;
}

export function planMentions(people: MentionScope | undefined, { docs, share, channelStages }: LinkableDocs, pick: (doc: AnalysisDoc) => void): MentionScope | undefined {
  const available = Array.isArray(docs) ? docs : [];
  if (!available.length) return people;
  return { ...(people ?? { people: [], repliesReach: false }), plans: available.map((doc) => ({
    key: doc.id, name: doc.title || doc.id, kind: `${kindOf(doc)}${onThisMac(doc) ? ` · Only on this ${machine()}` : ""}`,
    owner: people?.people.find((p) => p.key === doc.created_by)?.full, changed: changedAgo(doc.updated_at), stage: stageLabel(channelStages.get(doc.id)),
    pick: () => onThisMac(doc) ? share(doc) : pick(withStage(doc, stageLabel(channelStages.get(doc.id)))),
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
  const [channelStages, setChannelStages] = useState<ReadonlyMap<string, string>>(new Map());
  const invalid = useRef(false);
  const invalidate = useCallback(() => {
    invalid.current = true;
    setDocs("failed");
    setSharing(null);
    setChannelDocs(new Set());
    setChannelStages(new Map());
  }, []);
  const head = useAppState((s) => s.chat.convs[conv]?.head);
  useEffect(() => {
    if (!enabled || invalid.current) return;
    const account = currentAccount();
    if (!account) { setDocs("failed"); return; }
    let live = true;
    void sharedDocs(client, { drafts: true, expected_org: account.org, expected_sub: account.sub }, `${signIn.generation(changes, plans)}:${attempt}`).then(
      (got) => { if (live && !invalid.current && currentAccount() && signIn.current()) setDocs(got.docs.filter((d) => !onThisMac(d) || isPlan(d))); },
      (error: unknown) => {
        if (!live || !currentAccount()) return;
        if (error instanceof DaemonError && error.code === "account_changed") invalidate();
        else if (!invalid.current) setDocs((shown) => Array.isArray(shown) ? shown : "failed");
      });
    return () => { live = false; };
  }, [client, enabled, currentAccount, changes, attempt, plans, signIn, invalidate]);
  useEffect(() => {
    const account = currentAccount();
    if (!enabled || !account || invalid.current) return;
    if (typeof client.chatChannelPlans !== "function") {
      setChannelDocs((had) => had.size ? new Set() : had);
      setChannelStages((had) => had.size ? new Map() : had);
      return;
    }
    let live = true;
    void client.chatChannelPlans(conv, account).then(({ plans: found }) => {
      if (live && !invalid.current && currentAccount()) {
        const open = (found ?? []).filter((p) => p.can_open);
        setChannelDocs(new Set(open.map((p) => p.id)));
        setChannelStages(new Map(open.map((p) => [p.id, p.stage.replace("_", "-")])));
      }
    }, (error: unknown) => {
      if (live && currentAccount() && error instanceof DaemonError && error.code === "account_changed") invalidate();
    });
    return () => { live = false; };
  }, [client, conv, enabled, currentAccount, head, changes, invalidate]);
  return { docs: currentAccount() && !invalid.current ? docs : "failed", channelDocs, channelStages, sharing, invalidate, share: (doc) => { if (!invalid.current && currentAccount()) setSharing(doc); },
    closeShare: () => { setSharing(null); setAttempt((n) => n + 1); }, refresh: () => setAttempt((n) => n + 1) };
}

const kindOf = (doc: AnalysisDoc) => isPlan(doc) ? "Plan" : doc.kind === "analysis" ? "Note" : (doc.kind || "Document").replace(/^./, (c) => c.toUpperCase());
const stageLabel = (stage?: string | null) => BOARD_STAGES.find((s) => s.id === stage)?.label;
const withStage = (doc: AnalysisDoc, stage?: string) => stage ? { ...doc, chat_stage: stage } : doc;
const tabOf = (doc: AnalysisDoc) => isPlan(doc) ? "Plans" : doc.kind === "decision" ? "Decisions" : doc.kind === "design" ? "Designs" : "Docs";
function editedAgo(at?: number) {
  if (!at) return null;
  const seconds = Math.max(0, Date.now() / 1000 - at);
  const [value, unit] = seconds < 3600 ? [Math.max(1, Math.floor(seconds / 60)), "minute"] : seconds < 86400 ? [Math.floor(seconds / 3600), "hour"] : [Math.floor(seconds / 86400), "day"];
  return `edited ${value} ${unit}${value === 1 ? "" : "s"} ago`;
}
function distance(a: string, b: string): number {
  let previous = Array.from({ length: b.length + 1 }, (_, i) => i);
  let beforePrevious = previous;
  for (let i = 0; i < a.length; i++) {
    const next = [i + 1];
    for (let j = 0; j < b.length; j++) {
      const swap = i > 0 && j > 0 && a[i] === b[j - 1] && a[i - 1] === b[j] ? beforePrevious[j - 1] + 1 : Infinity;
      next.push(Math.min(next[j] + 1, previous[j + 1] + 1, previous[j] + Number(a[i] !== b[j]), swap));
    }
    beforePrevious = previous;
    previous = next;
  }
  return previous[b.length];
}
function closeness(query: string, doc: AnalysisDoc): number {
  const terms = query.toLowerCase().split(/[^a-z0-9]+/).filter(Boolean);
  const words = (doc.title ?? doc.id).toLowerCase().split(/[^a-z0-9]+/).filter(Boolean);
  if (!terms.length || !words.length) return Infinity;
  let score = 0;
  for (const term of terms) {
    const best = Math.min(...words.map((word) => distance(term, word)));
    if (best > (term.length < 3 ? 0 : Math.max(1, Math.floor(term.length / 3)))) return Infinity;
    score += best;
  }
  return score;
}

interface LibraryLinkProps extends LinkableDocs {
  client: DaemonClient;
  conv: string;
  visible: boolean;
  onClose(): void;
  onLink(doc: AnalysisDoc): void;
  disabled?: boolean;
}

export function LibraryLink({ client, conv, channelDocs, channelStages, docs, refresh, share, invalidate, onClose, onLink, disabled = false }: LibraryLinkProps): ReactElement {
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
  const trigger = useRef<HTMLButtonElement>(null);
  const selectedRow = useRef<HTMLButtonElement>(null);
  const keyboardMove = useRef(false);
  const listId = useId();
  const all = newestFirst(Array.isArray(docs) ? docs : []);
  const eligible = all.filter((d) => kind === "All" || tabOf(d) === kind);
  const docLink = parseDocLink(query.trim());
  const planLink = parseDeepLink(query.trim());
  const needle = (docLink?.doc ?? (resolved?.query === query ? resolved.id : query.trim())).toLowerCase();
  const linkQuery = !!docLink || !!planLink;
  const linkId = docLink ? (!docLink.org || docLink.org === currentAccount()?.org ? docLink.doc : null)
    : planLink && resolved?.query === query ? resolved.id : null;
  const matching = (linkQuery ? all : eligible).filter((d) => linkQuery ? !!linkId && d.id === linkId : !needle || `${d.title ?? ""} ${d.id}`.toLowerCase().includes(needle));
  const rows = matching.length || !needle || linkQuery ? matching.sort((a, b) => Number(!!channelDocs?.has(b.id)) - Number(!!channelDocs?.has(a.id)))
    : eligible.map((doc) => ({ doc, score: closeness(needle, doc) })).filter((row) => Number.isFinite(row.score))
      .sort((a, b) => a.score - b.score).slice(0, 3).map((row) => row.doc);
  const current = rows.find((d) => d.id === selected) ?? rows[0];
  const currentIndex = current ? rows.indexOf(current) : -1;
  useLayoutEffect(() => {
    if (keyboardMove.current) selectedRow.current?.scrollIntoView?.({ block: "nearest" });
    keyboardMove.current = false;
  }, [current?.id, open]);
  const docChange = useLibraryDocChanges(current?.id ?? "");
  useEffect(() => {
    const link = parseDeepLink(query.trim());
    if (!open || !link) return;
    let live = true;
    void client.shareLinkDesign(link.token).then((doc) => {
      if (live && currentAccount()) setResolved({ query, id: doc.id });
    }, (error: unknown) => { if (live && error instanceof DaemonError && error.code === "account_changed") invalidate(); });
    return () => { live = false; };
  }, [client, query, open, currentAccount, invalidate]);
  useEffect(() => {
    if (!open || !current) return;
    const id = current.id;
    let live = true;
    setDetail(undefined);
    const read = onThisMac(current)
      ? client.plan(current.local_plan_id ?? current.kept_plan_id ?? id).then((plan): AnalysisDocDetail => ({
        ...current, files: [{ name: "plan", md: plan.markdown || (plan.sections ?? []).map((section) => section.markdown).join("\n\n") }], mentions: [], shared_with: [],
      }))
      : client.doc(id);
    void read.then((value) => { if (live && currentAccount()) setDetail({ id, value }); }, (error: unknown) => {
      if (!live) return;
      if (error instanceof DaemonError && error.code === "account_changed") invalidate();
      else setDetail({ id, value: null });
    });
    return () => { live = false; };
  }, [client, current?.id, current?.local_plan_id, current?.kept_plan_id, open, currentAccount, invalidate, docChange]);
  useEffect(() => {
    if (!open || !current || onThisMac(current)) return;
    const account = currentAccount();
    if (!account) return;
    const id = current.id;
    let live = true;
    setAccess(undefined);
    void client.chatMembers(conv, account, id).then(({ members }) => {
      if (!live || !currentAccount()) return;
      const active = members.filter((m) => m.member !== false && !m.ai && (m.kind ?? "person") === "person");
      setAccess({ id, missing: !active.length || (people?.memberCount != null && people.memberCount !== active.length)
        || active.some((m) => !m.sub || m.can_open_plan == null) ? null : active.filter((m) => m.can_open_plan === false).length });
    }, (error: unknown) => {
      if (!live) return;
      if (error instanceof DaemonError && error.code === "account_changed") invalidate();
      else setAccess({ id, missing: null });
    });
    return () => { live = false; };
  }, [client, conv, current?.id, open, currentAccount, people?.memberKey, people?.memberCount, docChange, invalidate]);
  const pick = (doc: AnalysisDoc) => {
    if (onThisMac(doc)) { share(doc); return; }
    const read = detail?.id === doc.id ? detail.value : null;
    const stage = stageLabel(read ? stageOf(doc, new Map(), read) : channelStages.get(doc.id));
    onLink(withStage(doc, stage)); setOpen(false); onClose();
    trigger.current?.closest<HTMLElement>("[data-doc-finder-anchor]")?.querySelector<HTMLTextAreaElement>("textarea")?.focus();
  };
  const record = current && detail?.id === current.id ? detail.value : undefined;
  const previewAccess = current && access?.id === current.id ? access.missing : null;
  const owner = current?.created_by ? people?.rows.get(current.created_by) : undefined;
  const phase = current?.draft?.phase ?? current?.plan_phase;
  const stage = current && (onThisMac(current) ? (phase === "building" || phase === "shipped" ? phase : "drafting") : record ? stageOf(current, new Map(), record) : channelStages.get(current.id));
  const approvals = signOffs(record?.design);
  const anchor = trigger.current?.closest<HTMLElement>("[data-doc-finder-anchor]");
  return <>
    <button ref={trigger} type="button" data-action="library-link" disabled={disabled} aria-label="Link a Library document" title="Link a Library document"
      className={addChoice} onClick={() => { refresh(); setQuery(""); setKind("All"); setSelected(undefined); onClose(); setOpen(true); }}><FileIcon size={15} />Link a Library item</button>
    {open && anchor && createPortal(<div role="dialog" aria-label="Find a Library document" className="absolute bottom-full left-0 z-30 mb-2 flex h-[min(452px,60vh)] w-[min(860px,100%)] overflow-hidden rounded-[4px] border border-line-strong bg-surface shadow-[var(--popover-shadow)]" onKeyDown={(e) => { if (e.key === "Escape") { e.preventDefault(); e.stopPropagation(); setOpen(false); onClose(); } }}>
      <div className="flex min-w-0 flex-1 flex-col">
      <div className="flex items-center gap-2 border-b border-line px-[14px] py-[10px] text-ink-3"><SearchIcon size={15} />
      <input ref={input} autoFocus role="combobox" aria-label="Library document to link" aria-expanded="true" aria-controls={listId} aria-activedescendant={currentIndex < 0 ? undefined : `${listId}-${currentIndex}`} value={query}
        className="min-w-0 flex-1 bg-transparent text-sm text-ink outline-none placeholder:text-ink-3" placeholder="Find a doc, or paste a link" onChange={(e) => { setQuery(e.target.value); setSelected(undefined); }}
        onKeyDown={(e) => {
          if (e.key === "ArrowDown" || e.key === "ArrowUp") { e.preventDefault(); if (rows.length > 1) { keyboardMove.current = true; setSelected(rows[(Math.max(0, currentIndex) + (e.key === "ArrowDown" ? 1 : rows.length - 1)) % rows.length].id); } }
          if (e.key === "Enter" && current) { e.preventDefault(); pick(current); }
        }} /></div>
      <div className="flex gap-[18px] px-[14px] pt-[9px] text-[12.5px] text-ink-3" role="tablist" aria-label="Document kind">{["All", "Plans", "Decisions", "Designs", "Docs"].map((k) => <button key={k} type="button" role="tab" aria-selected={kind === k} onClick={() => { setKind(k); setSelected(undefined); input.current?.focus(); }} className="border-b-[1.5px] border-transparent pb-[5px] aria-selected:border-ink aria-selected:text-ink">{k}</button>)}</div>
      <div id={listId} role="listbox" className="min-h-0 min-w-0 flex-1 overflow-auto">
        {docs === "loading" ? <p role="status">Loading the Library…</p> : docs === "failed" ? <p role="alert">The Library couldn't be read.</p> : <>
          {!!needle && !matching.length && <p className="px-[14px] pb-2 pt-[18px] text-[13.5px] text-ink-2">Nothing in the Library matches. Closest names:</p>}
          {rows.map((d, i) => <div key={d.id}>
            {(needle ? matching.length > 0 && i === 0 : (!i || !!channelDocs?.has(d.id) !== !!channelDocs?.has(rows[i - 1].id))) && <div data-group-heading="" className="px-[14px] pb-[5px] pt-3 text-[11px] font-semibold uppercase tracking-[.09em] text-ink-3">{needle ? `${rows.length} docs` : channelDocs?.has(d.id) ? people?.channel ? `In #${people.channel}` : "In this conversation" : "Recent"}</div>}
            <button ref={current?.id === d.id ? selectedRow : undefined} id={`${listId}-${i}`} type="button" role="option" data-doc={d.id} aria-selected={current?.id === d.id} className="mx-1 grid w-[calc(100%-8px)] grid-cols-[18px_minmax(0,1fr)_auto] items-center gap-[10px] rounded-[4px] px-[10px] py-[6px] text-left text-sm aria-selected:bg-surface-2" onMouseEnter={() => setSelected(d.id)} onFocus={() => setSelected(d.id)} onClick={() => pick(d)}><FileIcon size={16} className="text-ink-3" /><span className="min-w-0"><span className="block truncate leading-5">{d.title || d.id}</span><span className="block truncate text-xs leading-[17px] text-ink-3">{kindOf(d)}{d.created_by && people?.rows.get(d.created_by) ? ` · ${people.rows.get(d.created_by)?.name || people.rows.get(d.created_by)?.handle}` : ""}{onThisMac(d) ? <> · <span className="text-sap">Only on this {machine()}</span></> : stageLabel(d.id === current?.id && record ? stageOf(d, new Map(), record) : channelStages.get(d.id)) ? ` · ${stageLabel(d.id === current?.id && record ? stageOf(d, new Map(), record) : channelStages.get(d.id))}` : ""}</span></span><span className="font-mono text-[11px] text-ink-3">{changedAgo(d.updated_at)}</span></button>
          </div>)}
        </>}
      </div><div className="mt-[6px] flex items-center gap-4 border-t border-line px-[14px] py-2 text-[11.5px] text-ink-3">{[["↑↓", "move"], ["↵", "link"], ["esc", "close"]].map(([key, label]) => <span key={key}><kbd className="inline-block rounded-[3px] border border-line-strong px-1 font-mono text-[11px] leading-4 text-ink-2">{key}</kbd> {label}</span>)}</div></div>
      <aside className="flex w-[min(340px,42%)] min-w-0 shrink-0 flex-col gap-2 overflow-auto border-l border-line px-[18px] py-4 text-sm" aria-live="polite">{current && <>
        <div className="text-xs font-semibold text-ink-2">{kindOf(current)}{stageLabel(stage) && ` · ${stageLabel(stage)}`}</div><h3 className="m-0 font-serif text-[19px] font-semibold leading-[25px]">{current.title || current.id}</h3>
        <p className="text-xs text-ink-3">{[owner?.name || owner?.handle || "Owner unknown", editedAgo(current.updated_at), approvals && `${approvals.signed} of ${approvals.required} approvals`].filter(Boolean).join(" · ")}</p>
        <p className="whitespace-pre-line font-serif text-[13.5px] leading-[21px] text-ink-2">{record?.files?.map((f) => f.md).join("\n").slice(0, 500) || current.summary || "Preview unavailable"}</p>
        <div data-testid="doc-finder-access" data-access={previewAccess === null ? "unknown" : previewAccess ? "missing" : "all"} className="mt-auto flex items-start gap-2 border-t border-line pt-3 text-[12.5px] leading-[19px] text-ink-2">{!onThisMac(current) && previewAccess === 0 && <CheckIcon size={14} className="mt-0.5 shrink-0 text-pass" />}<span>{onThisMac(current) ? `Only on this ${machine()}` : previewAccess === null ? "Access unknown" : previewAccess ? `${previewAccess} people can’t open this` : `Everyone in ${people?.channel ? `#${people.channel}` : "this conversation"} can open it.`}</span></div>
        {onThisMac(current) && <button type="button" data-action="doc-finder-pick" className="self-start rounded border border-line-strong px-3 py-1 text-xs" onClick={() => pick(current)}>Share plan…</button>}
      </>}</aside>
    </div>, anchor)}
  </>;
}

export function ShareLocalPlan({ client, sharing, closeShare }: Pick<LibraryLinkProps, "client" | "sharing" | "closeShare">) {
  return sharing && <div role="dialog" aria-label="Share plan" className="fixed inset-0 z-50 flex bg-canvas"><LibraryDesign client={client} docId={sharing.id} title={sharing.title} draft={sharing.draft} localPlan initialShare onBack={closeShare} /></div>;
}
