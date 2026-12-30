/* The Library as a board (library-redesign option A, state 2): the same designs as the list, each
   in the column of the stage it has reached (Drafting, In review, Approved, Building, Shipped),
   newest first in each. A card carries what a row carries: its folder, reviewers with their
   sign-off rings and open threads, the linked work item, its plan's tasks once building and the
   briefs it went into once shipped. A card that waits on you has an orange foot saying what for.
   A stage is a fact about the design, not something set by hand: a card never changes column by a drag. Within
   Drafting, In review and Approved a channel's members order the cards (Team chat r2), by drag or the arrows. */

import { useContext, useEffect, useMemo, useRef, useState, useSyncExternalStore, type Dispatch, type DragEvent, type ReactNode, type SetStateAction } from "react";
import { DaemonError, type AnalysisDoc, type DaemonClient } from "../../api/client";
import { sharedOrder } from "../../api/libraryReads";
import type { ChatOrderDTO, ChatProposalDTO } from "../../store/chat";
import type { InboxItemDTO } from "../../api/schema";
import { StoreContext } from "../../store/useStore";
import { CommentIcon, LockIcon } from "../../components/icons";
import { StateMark, stateAppearance } from "../../components/StateMark";
import type { LibraryDocs } from "../../components/useLibraryDocs";
import { useChatFeature } from "../Chat/people";
import { planQuestions } from "../Chat/channelPlans";
import { useOpenRequests, type RequestsClient } from "../Chat/useOpenRequests";
import { PlanRequest, planRequests, type PlanRequestClient } from "./PlanRequest";
import { AskTeammate, type AskTeammateProps } from "./AskTeammate";
import { applyMove, asksTeammate, BOARD_STAGES, cardMove, changedAgo, isAsBuilt, isPlanDoc, latestRows, needsYou, newestFirst, openItems, ORDER_COLUMNS, orderedColumn, signOffs, stageOf, taskProgress, versionLine, type BoardChannel, type CardMove, type DesignRecord, type DesignStage, type OrderColumn, type Queue } from "./libraryStages";
import { archiveCall, Face, ownPhase, PlanArchiveAction, PlanShipAction, SignOffs, VersionTag, WorkItem, type PlanArchiveClient } from "./parts";
import { ProposalCard } from "./ProposalCard";
import { useLibraryChat, type LibraryChat } from "./useLibraryChat";
import { behindHere, isMine, nameOf, needsFooter, OwnerLine, OwnershipActions, partsOf, sharedInLibrary, ShippedBy, shipsHere, showsOwner, type Ownership } from "./PlanOwnership";
import { BoardTaskWindow, type TaskClient, type TaskDraft } from "./BoardTaskWindow";
import { givenName, useWho } from "./people";

const plural = (n: number, one: string, many = `${one}s`) => `${n} ${n === 1 ? one : many}`;

/* The card's middle line: what moves the design on from where it is. */
function Meta({ doc, stage, record }: { doc: AnalysisDoc; stage: DesignStage; record?: DesignRecord | null }) {
  const who = useWho();
  const threads = openItems(doc, record).threads;
  const comments = threads > 0 && (
    <>
      <span className="flex-1" />
      <CommentIcon size={14} />
      <span>{threads}</span>
    </>
  );
  const p = taskProgress(record);
  if ((stage === "building" || stage === "shipped") && p) {
    const { mark, fraction } = stateAppearance(p.merged >= p.total ? "done" : "building", p.merged / p.total);
    return (
      <span className="flex flex-wrap items-center gap-2 text-[11.5px] text-ink-3" title={`${plural(p.total, "task")}: ${p.merged} merged, ${p.review} in review`}>
        <StateMark mark={mark} fraction={fraction} label={`${p.merged} of ${p.total} tasks merged`} />
        <span>{stage === "shipped" ? "merged" : `${p.merged} of ${p.total} green`}</span>
      </span>
    );
  }
  if (stage === "building" && record?.design?.ownership?.build) {
    return <span className="text-[11.5px] text-ink-3" data-state="claimed">build claimed, not started</span>;
  }
  if (stage === "approved" && isAsBuilt(record)) {
    return <span className="flex flex-wrap items-center gap-2 text-[11.5px] text-ink-3" data-as-built>as built{comments}</span>;
  }
  const s = signOffs(record?.design);
  if (s) {
    const said = stage === "approved" && record?.design?.rev ? `approved version ${record.design.rev}` : s.required ? `${s.signed} of ${s.required} approvals` : "optional reviewers";
    return (
      <span className="flex flex-wrap items-center gap-2 text-[11.5px] text-ink-3">
        <SignOffs record={record} say={said} />
        {comments}
      </span>
    );
  }
  if (doc.created_by) {
    return (
      <span className="flex flex-wrap items-center gap-2 text-[11.5px] text-ink-3">
        <Face sub={doc.created_by} />
        <span className="truncate">by {who(doc.created_by)}</span>
        {comments}
      </span>
    );
  }
  return null;
}

/* The article draws the card; the button that opens the plan lies over its border (-m-px), so its
   click target and focus ring are the card's own. A footer's controls sit outside that button. */
export function Card({ doc, record, queue, folder, onOpen, footer, owner, mine = false }: { doc: AnalysisDoc; record?: DesignRecord | null; queue: Queue; folder?: { label: string; private: boolean }; onOpen(trigger: HTMLButtonElement): void; footer?: ReactNode;
  /* Who owns a shared plan (PlanOwnership.OwnerLine) and whether it belongs to the viewer. */
  owner?: ReactNode; mine?: boolean }) {
  const stage = stageOf(doc.id, queue, record);
  const need = needsYou(doc.id, queue);
  const work = record?.work_item ?? doc.work_item;
  const decide = openItems(doc, record).decide;
  const briefs = doc.used_in_briefs ?? 0;
  return (
    <article data-mine={mine || undefined} className={`flex flex-col rounded-md border bg-canvas-2 transition-[border-color,transform] duration-[120ms] hover:-translate-y-px hover:border-ink-3 ${need ? "border-[color-mix(in_srgb,var(--sap)_55%,transparent)]" : "border-line-strong"}`}>
      <button
        type="button"
        data-doc={doc.id}
        data-needs-you={need ?? undefined}
        onClick={(event) => onOpen(event.currentTarget)}
        className="-m-px grid grid-cols-[minmax(0,1fr)] gap-[7px] rounded-md border border-transparent px-3 pb-2.5 pt-[11px] text-left"
      >
        <span className="flex items-center gap-1.5 text-[11.5px] text-ink-3">
          {folder && <span className="min-w-0 truncate">{folder.label}</span>}
          {folder?.private && <LockIcon size={13} className="shrink-0" />}
          <span className="flex-1" />
          <span className="shrink-0 whitespace-nowrap">{changedAgo(doc.updated_at ?? doc.created_at)}</span>
        </span>
        <span className="text-[13.5px] font-semibold leading-[1.3] text-ink">{doc.title || doc.id}</span>
        {isPlanDoc(doc, record) && <VersionTag line={versionLine(doc, record)} />}
        {doc.summary && <span className="line-clamp-2 text-xs leading-[1.4] text-ink-3">{doc.summary}</span>}
        {owner}
        <Meta doc={doc} stage={stage} record={record} />
        {(work || (stage === "shipped" && briefs > 0)) && (
          <span className="flex flex-wrap items-center gap-x-2 gap-y-1 text-[11.5px] text-ink-3">
            <WorkItem item={work} />
            {stage === "shipped" && briefs > 0 && <span className="ml-auto whitespace-nowrap">{plural(briefs, "brief")}</span>}
          </span>
        )}
        {need && (
          <span className="-mx-3 -mb-2.5 mt-0.5 rounded-b-[5px] border-t border-[color-mix(in_srgb,var(--sap)_35%,transparent)] bg-sap-soft px-3 py-1.5 text-xs text-ink">
            <b className="font-medium text-sap">{need === "review" ? "Needs your approval" : "Changes requested"}</b>
            {need === "review" && decide > 0 && ` · ${plural(decide, "decision")} to take`}
          </span>
        )}
      </button>
      {footer && <div className="border-t border-line px-3 py-2">{footer}</div>}
    </article>
  );
}

/* A record with the board's own replies laid over its ownership block, until the record is read again. */
function withApplied(records: Map<string, DesignRecord>, means?: Ownership | null): Map<string, DesignRecord> {
  if (!means) return records;
  const out = new Map(records);
  for (const [id, record] of records) {
    const ownership = means.effective(id, record.design?.ownership);
    if (record.design && ownership !== record.design.ownership) out.set(id, { ...record, design: { ...record.design, ownership } });
  }
  return out;
}

/* Team chat r2 (UC-46, UC-47): a channel's stored order for the first three columns. Read once, saved whole from
   the version read or last saved. Each move is kept as the card's neighbours (CardMove) until it is saved, so the
   cards a filter hides keep their places, a move made while an earlier one is saving goes after it, on the version
   that save returned, and a save another member beat is made again on their order, keeping their move too. */
export type BoardOrderProps = { conv: string; client: Pick<DaemonClient, "chatOrder" | "chatPutOrder"> };

/* A board showing a channel's order: what it draws and the note it shows. */
type OrderBoard = { show(order: ChatOrderDTO): void; tell(note: string): void };
/* A channel's moves not saved yet, on top of the order last read or saved (`saved`), whether a save is on its way,
   and the board showing them now, if any. */
type Unsaved = { conv: string; chat: LibraryChat; saved: ChatOrderDTO; moves: CardMove[]; saving: boolean; board?: OrderBoard };
/* How many saves another member may beat in a row before the board shows their order and stops. */
const BEATEN_AT_MOST = 2;
/* The unsaved moves of each client's channels, kept past the board that made them: a board that closes before they
   are saved leaves them saving, and a board opened on the channel meanwhile shows them and adds its moves after
   them, so a newer move is never saved before an older one. A channel's entry goes once its moves are saved. */
const unsavedOrders = new WeakMap<object, Map<string, Unsaved>>();
const orderKey = (chat: LibraryChat, conv: string) => JSON.stringify([chat.account, conv, chat.membership(conv)]);

const unsavedShown = (u: Unsaved) => u.moves.reduce(applyMove, u.saved);

/* Saves ``u``'s moves in turn, to the channel and client they were made for, whether or not a board still shows
   them; a board that does is told what was saved. */
async function flushOrder(u: Unsaved, put: BoardOrderProps["client"]) {
  const { account } = u.chat;
  const fresh = () => u.chat.fresh(u.conv);
  u.saving = true;
  let beaten = 0;                                                         // saves of this batch another member beat
  try {
    while (u.moves.length > 0 && fresh()) {
      const sent = u.moves.length;
      try {
        const saved = await put.chatPutOrder(u.conv, unsavedShown(u), account);
        if (!fresh()) return;
        u.saved = saved;
        u.moves.splice(0, sent);
        beaten = 0;
      } catch (e) {
        if (!fresh()) return;
        const lost = e instanceof DaemonError && e.status === 409;
        const theirs = lost ? await put.chatOrder(u.conv, account).catch(() => null) : null;
        if (!fresh()) return;
        if (theirs) u.saved = theirs;
        if (theirs && beaten++ < BEATEN_AT_MOST) {
          u.board?.tell("Someone moved a plan first; your move was made on their order.");
          continue;
        }
        u.moves = [];
        u.board?.show(u.saved);
        u.board?.tell(lost ? "Someone moved a plan first; their order is shown. Move it again if you still want to."
          : e instanceof Error ? e.message : String(e));
        return;
      }
    }
    if (fresh()) u.board?.show(unsavedShown(u));
  } finally {
    u.saving = false;
    const byConv = unsavedOrders.get(put);
    const key = orderKey(u.chat, u.conv);
    if (byConv?.get(key) === u) byConv.delete(key);
  }
}

export function useBoardOrder(chat: LibraryChat | null, order?: BoardOrderProps | null) {
  const [state, setState] = useState<{ conv: string; order: ChatOrderDTO } | null>(null);
  const [note, setNote] = useState<string | null>(null);
  const asked = useRef(0);
  const board = useRef<OrderBoard | undefined>(undefined);
  const conv = order?.conv, client = order?.client;
  useEffect(() => {
    if (!conv || !client || !chat?.fresh(conv)) return;
    const key = orderKey(chat, conv);
    const n = ++asked.current;
    const me: OrderBoard = { show: (got) => setState({ conv, order: got }), tell: setNote };
    board.current = me;
    const busy = unsavedOrders.get(client)?.get(key);
    // Moves of this channel still saving (from a board closed since) are shown and joined, not read over.
    if (busy) {
      busy.board = me;
      me.show(unsavedShown(busy));
    } else sharedOrder(client, conv, chat.account, chat.membership(conv)).then((got) => {
      if (n !== asked.current || !chat.fresh(conv)) return;
      const joined = unsavedOrders.get(client)?.get(key);
      me.show(joined ? unsavedShown(joined) : got);
    }, () => undefined);
    return () => {
      asked.current++;
      board.current = undefined;
      const mine = unsavedOrders.get(client)?.get(key);
      if (mine?.board === me) mine.board = undefined;
    };
  }, [conv, client, chat]);
  const current = state && state.conv === conv ? state.order : null;
  const save = (move: CardMove) => {
    if (!conv || !client || !current || !chat?.fresh(conv)) return;
    asked.current++;                                                      // a read still on its way no longer counts
    let byConv = unsavedOrders.get(client);
    if (!byConv) unsavedOrders.set(client, (byConv = new Map()));
    const key = orderKey(chat, conv);
    let u = byConv.get(key);
    if (!u) byConv.set(key, (u = { conv, chat, saved: current, moves: [], saving: false }));
    u.board = board.current;
    u.moves.push(move);
    setState({ conv, order: unsavedShown(u) });
    setNote(null);
    if (!u.saving) void flushOrder(u, client);
  };
  return { order: conv ? current : null, save, note, setNote };
}

/* Team chat UC-84: the outside agents' Library proposals waiting on a person, in the board's channel (all of the
   person's without one). A decided card stays where it was, saying what was decided, until the board is read again. */
export type BoardProposalsProps = { conv?: string | null; client: Pick<DaemonClient, "chatProposals" | "chatDecide"> };

function useProposals(chat: LibraryChat | null, props?: BoardProposalsProps | null) {
  const [got, setGot] = useState<{
    conv: string; chat: LibraryChat; list: ChatProposalDTO[]; more?: () => void; loading: boolean; failed: boolean;
  } | null>(null);
  const conv = props?.conv ?? "", client = props?.client;
  useEffect(() => {
    if (!client || !chat?.fresh(conv)) return;
    let live = true, busy = false;
    const cards = new Map<string, ChatProposalDTO>();
    const load = async (cursor?: string) => {
      if (!live || busy || !chat.fresh(conv)) return;
      busy = true;
      if (cursor) setGot((old) => old && { ...old, loading: true, failed: false });
      try {
        const page = await client.chatProposals(conv || undefined, chat.account, undefined, cursor);
        if (!live || !chat.fresh(conv)) return;
        for (const p of page.proposals ?? []) {
          if (chat.fresh(p.conv)) cards.set(p.proposal, p);
        }
        const next = page.next_cursor;
        setGot({ conv, chat, list: [...cards.values()], loading: false, failed: false,
          more: next ? () => load(next) : undefined });
      } catch {
        if (cursor && live && chat.fresh(conv)) setGot((old) => old && { ...old, loading: false, failed: true });
      } finally {
        busy = false;
      }
    };
    void load();
    return () => { live = false; };
  }, [client, conv, chat]);
  return {
    list: got && got.conv === conv ? got.list.filter((p) => got.chat.fresh(p.conv)) : [],
    more: got && got.chat === chat && got.conv === conv ? got.more : undefined,
    loading: got?.loading, failed: got?.failed,
  };
}

/* The arrows (the keyboard path) and the drag handle's label for a card in an ordered column. */
function OrderArrows({ title, first, last, onMove }: { title: string; first: boolean; last: boolean; onMove(by: -1 | 1): void }) {
  return (
    <span className="flex items-center gap-0.5" data-testid="card-order">
      <button type="button" className="rounded px-1 text-xs text-ink-3 hover:text-ink disabled:opacity-40" aria-label={`Move ${title} up`} disabled={first} onClick={() => onMove(-1)}>↑</button>
      <button type="button" className="rounded px-1 text-xs text-ink-3 hover:text-ink disabled:opacity-40" aria-label={`Move ${title} down`} disabled={last} onClick={() => onMove(1)}>↓</button>
    </span>
  );
}

/* r2 (UC-46): whose order the board shows, as a channel's name, and the channels it may show instead. */
export type BoardChannelProps = { conv: string; name: string; channels: BoardChannel[]; filter?: string; pick(conv: string): void };

function BoardChannelPick({ channel }: { channel: BoardChannelProps }) {
  return (
    <label className="flex items-center gap-1.5" data-testid="board-channel" data-conv={channel.conv}>
      <span>{channel.conv ? "Order of" : "Channel"}</span>
      {!!channel.conv && !channel.filter && channel.channels.length > 0 && <span className="font-medium text-ink"># {channel.name}</span>}
      {channel.channels.length > 0 ? (
        <select className="rounded border border-line bg-canvas px-1 py-0.5 text-xs text-ink" aria-label="Board channel"
          value={channel.filter ?? ""} onChange={(e) => channel.pick(e.target.value)}>
          <option value="">All plans</option>
          {channel.channels.map((c) => <option key={c.conv} value={c.conv}># {c.name}</option>)}
        </select>
      ) : <span className="font-medium text-ink"># {channel.name}</span>}
    </label>
  );
}

export const localCardIds = (docs: AnalysisDoc[]) => new Set(docs.filter((d) => d.draft || d.local_only).map((d) => d.id));

type LibraryBoardProps = { docs: AnalysisDoc[]; queue: Queue; records: Map<string, DesignRecord>; folderOf(id: string): { label: string; private: boolean } | undefined; onOpen(id: string): void;
  questionSource?: LibraryDocs;
  /* The plans or their records are from before the Library last changed: being read again, or that failed. */
  refreshing?: boolean;
  unavailable?: { id: string; title: string }[];
  taskClient?: TaskClient;
  taskRepo?(id: string): string | undefined;
  taskDraftState?: [Map<string, TaskDraft>, Dispatch<SetStateAction<Map<string, TaskDraft>>>];
  onOpenTaskLink?(url: string): void;
  refresh?(): Promise<void>;
  /* A whole-order save must also exclude local cards hidden by search or other filters. */
  localIds?: ReadonlySet<string>;
  /* r2: the channel the order is, with its switcher (absent without one, or while Team chat is off). */
  channel?: BoardChannelProps | null;
  /* UC-84: outside agents' proposals, Drafting cards marked with the agent's name (absent while Team chat is off). */
  proposals?: BoardProposalsProps | null;
  /* Archive or restore a local plan from its card. */
  archiveClient?: PlanArchiveClient;
  /* Plan ownership on approved shared plans (DocsView's useOwnership): absent on a daemon without its routes. */
  ownership?: Ownership | null;
  /* l2: Ask a teammate in the footer, beside the ownership controls: absent while Team chat is off. */
  ask?: Omit<AskTeammateProps, "docId" | "title"> | null;
  /* The open requests to take a plan, answered or withdrawn on its card (absent while Team chat is off). */
  takes?: (RequestsClient & PlanRequestClient) | null;
  /* r2: the channel's stored order (absent without a channel: newest first); a card to bring into view and
     light (a plan @brindle named); one of its parts, to open the card at (an Inbox notice's). */
  order?: BoardOrderProps | null; card?: string; part?: string };

export function LibraryBoard(props: LibraryBoardProps) {
  const chat = useLibraryChat();
  const order = chat?.fresh(props.order?.conv) ? props.order : null;
  const proposals = chat?.fresh(props.proposals?.conv ?? undefined) ? props.proposals : null;
  const channel = chat && !chat.fresh(props.channel?.conv) ? null : props.channel;
  // Reset the displayed order, notes, drag and proposals together, even on a return to the same account.
  const key = [chat?.account, order?.conv, order && chat?.membership(order.conv),
    proposals?.conv, proposals?.conv && chat?.membership(proposals.conv)];
  return <Board key={JSON.stringify(key)} {...props}
    chat={chat} order={order} proposals={proposals} channel={channel} />;
}

const NO_INBOX: InboxItemDTO[] = [];
const noStore = () => () => undefined;
const BOTH = ["assignee", "sender"] as const;

function Board({ docs, refreshing, unavailable, localIds, queue, records: read, questionSource, folderOf, onOpen, archiveClient, ownership: means, ask, takes, order: ordering, channel, card: focus, part: focusPart, proposals: proposing, chat,
  taskClient, taskRepo, taskDraftState, onOpenTaskLink, refresh }: LibraryBoardProps & { chat: LibraryChat | null }) {
  const records = useMemo(() => withApplied(read, means), [read, means]);
  const who = useWho();
  const taking = useOpenRequests(takes, BOTH);
  const board = useBoardOrder(chat, ordering);
  const proposed = useProposals(chat, proposing);
  const brindle = useChatFeature("brindle");
  const [dragging, setDragging] = useState<{ id: string; column: string } | null>(null);
  const boardElement = useRef<HTMLDivElement>(null);
  const [task, setTask] = useState<{ id: string; restoreFocus(): void }>();
  const localDraftState = useState(() => new Map<string, TaskDraft>());
  const [drafts, setDrafts] = taskDraftState ?? localDraftState;
  const store = useContext(StoreContext);
  const inbox = useSyncExternalStore(store?.subscribe ?? noStore, () => store?.getState().inbox ?? NO_INBOX);
  useEffect(() => {
    if (focus) document.querySelector(`[data-doc="${CSS.escape(focus)}"]`)?.scrollIntoView?.({ block: "nearest" });
  }, [focus]);
  const owned = (d: AnalysisDoc) => {
    const record = records.get(d.id);
    const unread = d.draft ? !!d.copy_unchecked : !(record && "design" in record) || !!record.stale;    // its Library copy isn't read yet, or couldn't be
    // Shared by either read's word: the listing may be the last one kept, from before it was shared.
    const shared = unread || sharedInLibrary(d) || (!!record && sharedInLibrary(record));
    const stale = refreshing || !!record?.stale;     // no new mark from either button on what was read before
    const { here, ownership } = shipsHere(ownPhase(d, archiveClient), record?.design?.ownership, shared, behindHere(record?.design?.rev, d.copy_rev));
    const archive = here || archiveCall(d, archiveClient)
      ? <span className="inline-flex flex-wrap items-center gap-1.5">{here && <PlanShipAction doc={d} client={archiveClient!} to={here} stale={stale} />}<PlanArchiveAction doc={d} client={archiveClient} /></span> : undefined;
    if (!means || !ownership) return { footer: archive };
    // Only an approved, building or shipped plan has an owner to show; any other keeps the actions `can` allows.
    const stage = stageOf(d.id, queue, record);
    const approved = showsOwner(stage);
    return {
      owner: approved ? <><OwnerLine ownership={ownership} viewer={means.viewer} /><ShippedBy ownership={ownership} viewer={means.viewer} /></> : undefined,
      mine: approved && isMine(ownership, means.viewer),
      footer: needsFooter(ownership, stage, means.request(d.id))
        ? <><OwnershipActions key={d.id} docId={d.id} ownership={ownership} parts={partsOf(record?.design)} rev={record?.design?.rev} asBuilt={isAsBuilt(record)} means={means} approved={approved} tasks={record?.tasks} stale={stale} />{archive}</> : archive,
    };
  };
  const parts = (d: AnalysisDoc) => {
    const got: { owner?: ReactNode; mine?: boolean; footer?: ReactNode } = owned(d);
    if (!ask || !asksTeammate(d, stageOf(d.id, queue, records.get(d.id)), records.get(d.id))) return got;
    const holder = records.get(d.id)?.design?.ownership?.owner?.id;
    if (holder && holder !== ask.account.sub) return got;
    const asking = <AskTeammate key={`ask-${d.id}-${ask.account.gen}`} {...ask} docId={d.id} title={d.title || "Untitled"} onShare={() => onOpen(d.id)} />;
    return { ...got, footer: got.footer ? <div className="flex flex-wrap items-center gap-1.5">{got.footer}{asking}</div> : asking };
  };
  const sorted = newestFirst(latestRows(docs.filter((d) => !d.archived), records));
  const selected = sorted.find((doc) => doc.id === task?.id);
  const me = means?.viewer.id ?? chat?.account.sub;
  const questionRecords = questionSource?.records ?? read;
  const question = selected ? planQuestions(questionSource?.docs ?? docs,
    questionRecords === read ? records : withApplied(questionRecords, means), inbox, me ?? "").get(selected.id) : undefined;
  useEffect(() => {
    if (task && !selected) setTask(undefined);
  }, [task, selected]);
  // A notice about a part opens its plan's card at that part, once the card is here; closed, it stays closed.
  const arrived = useRef<string>(undefined);
  const arriving = focus && focusPart && sorted.some((doc) => doc.id === focus) ? JSON.stringify([focus, focusPart]) : undefined;
  useEffect(() => {
    if (!arriving || arrived.current === arriving) return;
    arrived.current = arriving;
    openCard(focus!);
  });
  const openCard = (id: string, trigger?: HTMLButtonElement) => {
    if (!taskClient) return onOpen(id);
    setTask({ id, restoreFocus: () => {
      const card = trigger?.isConnected ? trigger : [...(boardElement.current?.querySelectorAll<HTMLButtonElement>("button[data-doc]") ?? [])]
        .find((button) => button.dataset.doc === id);
      card?.focus({ preventScroll: true });
    } });
  };
  const local = localCardIds(docs);
  localIds?.forEach((id) => local.add(id));
  const move = (column: OrderColumn, shown: string[], id: string, index: number) => {
    if (!shown.includes(id)) return;
    const next = board.order && cardMove(board.order, id, column, column, index, shown);
    if (next) board.save({ ...next, local });
  };
  const builtBy = (d: AnalysisDoc): ReactNode => {
    const owner = records.get(d.id)?.design?.ownership?.owner;
    if (!owner) return null;
    return <span key="builder" className="text-[11.5px] text-ink-2" data-testid="card-builder">Built by {nameOf(owner, means?.viewer, who)}</span>;
  };
  const withFooter = (got: { owner?: ReactNode; mine?: boolean; footer?: ReactNode }, ...more: ReactNode[]) => {
    const extra = more.filter(Boolean);
    if (!extra.length) return got;
    return { ...got, footer: <div className="flex flex-wrap items-center gap-1.5">{got.footer}{extra}</div> };
  };
  const changedBy = board.order?.changed_by;
  const changedAt = board.order?.changed_at;
  const viewer = chat ? { id: chat.account.sub, org: chat.account.org } : means?.viewer;
  let changer = changedBy && changedBy === viewer?.id ? nameOf({ id: changedBy }, viewer, who) : undefined;
  if (changedBy && !changer) {
    for (const record of records.values()) {
      const ownership = record.design?.ownership;
      const person = [ownership?.author, ownership?.owner].find((p) => p?.id === changedBy && p.name);
      if (person) {
        changer = nameOf(person, viewer, who);
        break;
      }
    }
    changer ??= givenName(changedBy, who(changedBy));
  }
  const orderNote = changer || changedAt
    ? `Order last changed${changer ? ` by ${changer}` : ""}${changedAt ? `${changer ? "," : ""} ${changedAgo(changedAt)}` : ""}.`
    : null;
  return (
    <div ref={boardElement} className="flex min-h-0 min-w-0 flex-1 flex-col" data-testid="library-board">
      {(channel || board.note || orderNote) && (
        <div className="flex flex-wrap items-center gap-x-3 gap-y-1 border-t border-line px-3 py-1.5 text-xs text-ink-3">
          {channel && <BoardChannelPick channel={channel} />}
          {channel?.conv && brindle && <p data-testid="board-ask-brindle">To find out where a plan stands, ask @brindle in # {channel.name}: it answers from this board.</p>}
          {(board.note || orderNote) && (
            <p role={board.note ? "alert" : undefined} data-testid="board-order-note">
              {board.note ?? orderNote}
            </p>
          )}
        </div>
      )}
      <div className="grid min-h-0 min-w-0 flex-1 grid-cols-[repeat(5,minmax(244px,1fr))] overflow-auto border-t border-line">
        {BOARD_STAGES.map((column) => {
          const inColumn = sorted.filter((d) => stageOf(d.id, queue, records.get(d.id)) === column.id);
          const key = ORDER_COLUMNS[column.id];
          const cards = key && board.order ? orderedColumn(inColumn, board.order.columns?.[key] ?? []) : inColumn;
          // Drops use the number of shared cards above the target, even over a local card.
          const ids: string[] = [];
          const positions = cards.map((d) => {
            const index = ids.length;
            if (!local.has(d.id)) ids.push(d.id);
            return index;
          });
          const proposals = column.id === "drafting" && proposing ? proposed.list : [];
          const { mark } = stateAppearance(column.id);
          const drop = (index: number) => (e: DragEvent) => {
            e.preventDefault();
            const from = dragging;
            setDragging(null);
            if (!from) return;
            if (!key || from.column !== column.id) {
              board.setNote("A plan moves to another column only when its stage changes; drag it up or down within its column.");
              return;
            }
            move(key, ids, from.id, index);
          };
          return (
            <section key={column.id} aria-label={column.label} data-column={column.id} onDragOver={(e) => e.preventDefault()} onDrop={drop(ids.length)}
              className="flex min-w-0 flex-col gap-2.5 border-r border-line px-3 pb-5 pt-3.5 last:border-r-0">
              <h5 className="mx-0.5 mb-0.5 flex items-center gap-[7px] text-[11px] font-medium uppercase tracking-[0.07em] text-ink-3">
                <StateMark mark={mark} shape="dot" className="size-2!" />
                {column.label}
                <small className="ml-auto font-mono text-[11px] tracking-normal">{cards.length + proposals.length}</small>
              </h5>
              {proposing && proposals.map((p) => <ProposalCard key={p.proposal} proposal={p} client={proposing.client} />)}
              {column.id === "drafting" && proposed.more && (
                <button type="button" data-testid="more-proposals" disabled={proposed.loading} onClick={proposed.more}
                  className="rounded border border-line px-2 py-1 text-xs text-ink-2 hover:text-ink disabled:opacity-50">
                  {proposed.loading ? "Loading…" : proposed.failed ? "Couldn’t load older proposals. Try again" : "Load older proposals"}
                </button>
              )}
              {cards.map((d, i) => {
                const index = positions[i];
                const arrows = key && board.order && !local.has(d.id)
                  ? <OrderArrows key="order" title={d.title || d.id} first={index === 0} last={index === ids.length - 1} onMove={(by) => move(key, ids, d.id, index + by)} /> : null;
                const asked = takes ? planRequests(taking.requests, d.id).map((r) =>
                  <PlanRequest key={r.request} request={r} client={takes} onDone={taking.reload} />) : [];
                const shown = withFooter(parts(d), column.id === "building" ? builtBy(d) : null, ...asked, arrows);
                return (
                  <div key={d.id} draggable={!!arrows} data-card={d.id} data-focused={focus === d.id || undefined}
                    className="rounded-md data-[focused]:outline data-[focused]:outline-2 data-[focused]:outline-offset-2 data-[focused]:outline-ink"
                    onDragStart={() => { if (arrows) setDragging({ id: d.id, column: column.id }); }} onDragEnd={() => setDragging(null)}
                    onDragOver={(e) => e.preventDefault()} onDrop={(e) => { e.stopPropagation(); drop(index)(e); }}>
                    <Card doc={d} record={records.get(d.id)} queue={queue} folder={folderOf(d.id)} onOpen={(trigger) => openCard(d.id, trigger)} {...shown} />
                  </div>
                );
              })}
            </section>
          );
        })}
      </div>
      {!!unavailable?.length && <ul className="max-h-32 shrink-0 overflow-auto border-t border-line px-3 py-2 text-sm text-ink-3">
        {unavailable.map(({ id, title }) => <li key={id} className="py-1">{title}</li>)}
      </ul>}
      {taskClient && task && selected && <BoardTaskWindow key={selected.id} client={taskClient} doc={selected}
        repo={selected.draft?.repo ?? taskRepo?.(selected.id) ?? selected.plan_repo} record={records.get(selected.id)} queue={queue}
        folder={folderOf(selected.id)?.label} means={means} me={me} ask={ask} part={selected.id === focus ? focusPart : undefined} question={question} refresh={refresh} restoreFocus={task.restoreFocus}
        draft={drafts.get(selected.id)} updateDraft={(update) => setDrafts((current) => {
          const changed = new Map(current);
          changed.set(selected.id, update(current.get(selected.id) ?? { text: "" }));
          return changed;
        })}
        onClose={() => setTask(undefined)} onOpen={() => { setTask(undefined); onOpen(selected.id); }} onOpenLink={onOpenTaskLink} />}
    </div>
  );
}
