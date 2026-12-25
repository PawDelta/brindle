/* A conversation's members, from Members in its header (Team chat card c1; docs/design/team-chat/spec.md,
   section 5.8; UC-12, UC-35): who is in it, adding a person or a team (any member may), taking someone off,
   and for a channel the repositories linked to it. A member of a kind this app does not know (a role, an
   author) is listed by name, generically. A change of links that lost to another member's shows what
   changed and is not sent again. */

import { useCallback, useEffect, useLayoutEffect, useRef, useState, type ReactElement } from "react";
import type { DaemonClient, Repo } from "../../api/client";
import { LoadingButton } from "../../components/LoadingButton";
import { PersonAvatar } from "../../components/PersonAvatar";
import { PrincipalPicker, principalName } from "../../components/PrincipalPicker";
import { Sheet } from "../../components/Sheet";
import { button, quiet } from "../../components/ui";
import type { ChatConvDTO, ChatMemberDTO, Who } from "../../store/chat";
import { chatAccountFresh, chatCreationFresh, verifiedChatAccount, type ChatAccount } from "../../store/chatAccount";
import { useAppState, useStore } from "../../store/useStore";
import { ConflictNote, conflictOf } from "./conflict";
import { AiBadge, countMembers, memberCountLabel, useChatFeature } from "./people";
import { MessagePerson, PersonCard } from "./PersonCard";
import { directMembersChanged } from "./sidebarPeople";
import type { Route } from "../../routes";

export interface MembersProps {
  client: DaemonClient;
  conv: ChatConvDTO;
  onClose(): void;
  /* A direct conversation's people are fixed (UC-35): adding someone starts the group conversation of
     everyone in it and them, which opens here. */
  onGroup?(conv: ChatConvDTO): void;
  /* Where a person card's Message goes. */
  navigate?(route: Route): void;
}

const said = (e: unknown) => (e instanceof Error ? e.message : String(e));
const KNOWN = new Set(["person", "team"]);
const sectionLabel = "text-[11px] font-semibold uppercase tracking-[0.08em] text-ink-3";
const memberRow = "flex flex-wrap items-center gap-x-3 gap-y-1.5 py-2.5 text-sm text-ink";

// Capture the account and sheet at request time. Only a still-open sheet can act on the reply.
function useSourceRow(client: DaemonClient, conv: string) {
  const store = useStore();
  const lifetime = useRef(0);
  useLayoutEffect(() => () => { lifetime.current++; }, [client, store, conv]);
  return () => {
    const { gen } = store.getState().chat;
    const started = lifetime.current;
    return () => {
      const chat = store.getState().chat;
      return started === lifetime.current && chat.gen === gen ? chat.convs[conv] : undefined;
    };
  };
}

export function Members({ client, conv, onClose, onGroup, navigate }: MembersProps): ReactElement {
  const store = useStore();
  const channel = conv.type === "channel";
  // The person card open from a name, and the name it sits under.
  const [card, setCard] = useState<{ sub: string; name: string; handle?: string; ai?: boolean; at: HTMLElement } | null>(null);
  const named = (who: Omit<NonNullable<typeof card>, "at">) => (
    <button type="button" className="truncate text-left font-semibold hover:underline" aria-haspopup="dialog" aria-expanded={card?.sub === who.sub}
      onClick={(e) => { const at = e.currentTarget; setCard((open) => (open?.sub === who.sub ? null : { ...who, at })); }}>{who.name}</button>
  );
  const chat = useAppState((s) => s.chat);
  const generation = chat.gen;
  // The list and the selection belong to the person who opened the sheet.
  const [account] = useState(() => verifiedChatAccount(chat));
  const active = account && chatAccountFresh(chat, account);
  const captureSource = useSourceRow(client, conv.conv);
  const [members, setMembers] = useState<ChatMemberDTO[] | null>(null);
  const rosterVersion = useRef(0);
  const applyRoster = (next: ChatMemberDTO[]) => {
    // The picker can finish before the opening read. A successful change supersedes that read.
    rosterVersion.current++;
    setMembers(next);
  };
  const [adding, setAdding] = useState<Who[]>([]);
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  useEffect(() => {
    if (!account || !chatAccountFresh(store.getState().chat, account)) return;
    let live = true;
    const version = rosterVersion.current;
    const current = () => live && version === rosterVersion.current && chatAccountFresh(store.getState().chat, account);
    client.chatMembers(conv.conv, account).then(
      (got) => { if (current()) setMembers(got.members); },
      (e: unknown) => { if (current()) setError(said(e)); },
    );
    return () => { live = false; };
  }, [account, client, conv.conv, store]);

  const load = useCallback(async (q: string) => {
    if (!account || !chatAccountFresh(store.getState().chat, account)) return [];
    const got = await client.chatPeople(q, conv.conv, account);
    return chatAccountFresh(store.getState().chat, account) ? got.people : [];
  }, [account, client, conv.conv, store]);
  const change = <T,>(work: (actor: ChatAccount) => Promise<T>, done: (got: T) => void) => {
    const row = captureSource();
    if (!account) return;
    const current = () => row() && chatAccountFresh(store.getState().chat, account);
    if (!current()) return;
    setBusy(true);
    setError(null);
    work(account).then(
      (got) => { if (current()) done(got); },
      (e: unknown) => { if (current()) setError(said(e)); },
    ).finally(() => { if (current()) setBusy(false); });
  };

  const brindle = useChatFeature("brindle");
  // @brindle is in every channel (never a direct conversation), and is listed only where the server has it.
  const current = (members ?? []).filter((m) => m.member !== false && (!m.ai || (channel && brindle)));
  // A group from a direct conversation: everyone in it and the people added, as one new conversation (the
  // server answers the one that exists for that set of people).
  const group = () => {
    const people = [...current.filter((m) => (m.kind ?? "person") === "person" && m.sub).map((m) => ({ kind: "person" as const, id: m.sub! })), ...adding];
    const { rejoins } = store.getState().chat;
    change((actor) => client.chatCreate({ type: "dm", members: people }, actor), (made) => {
      if (!chatCreationFresh(store.getState().chat, rejoins, made.conv)) return;
      setAdding([]);
      onGroup?.(made);
    });
  };
  const add = () => change((actor) => client.chatAddMembers(conv.conv, adding, undefined, actor), (got) => {
    applyRoster(got.members);
    setAdding([]);
  });
  const remove = (sub: string) => change(async (actor) => {
    const got = await client.chatRemoveMember(conv.conv, sub, actor);
    if (conv.type === "dm" && chatAccountFresh(store.getState().chat, actor)) directMembersChanged(store, conv.conv);
    return got;
  }, (got) => applyRoster(got.members));
  const openChat = (route: Route) => { onClose(); navigate?.(route); };
  return (
    <Sheet label="Members" title="Members" subtitle={channel ? `#${conv.name ?? conv.conv}` : conv.name} onClose={onClose} testId="members">
      <div className="grid gap-5">
        {active && <section className="grid gap-2">
          <PrincipalPicker label={channel ? "Add people or teams" : "Add people"} value={adding} onChange={setAdding} load={load} kinds={channel ? ["person", "team"] : ["person"]} quietAvatars inline />
          {adding.length > 0 && (
            <div>{channel ? (
              <button type="button" className={`${button} px-2 text-xs`} disabled={busy} onClick={add}>
                Add {adding.length === 1 ? "1" : adding.length} to the channel
              </button>
            ) : (
              <button type="button" className={`${button} px-2 text-xs`} disabled={busy || members === null} data-action="start-group" onClick={group}>
                Start a group with {adding.length === 1 ? "them" : `these ${adding.length}`}
              </button>
            )}</div>
          )}
        </section>}
        {active && channel && brindle && <p className="text-xs text-ink-3">Adding someone lets them read this channel's messages and history, and ask @brindle about the plans on its Library board. @brindle names a plan they cannot open but does not link it or say what is in it.</p>}
        {active && error && <p role="alert" className="text-xs text-sap">{error}</p>}
        {active && members === null && !error && <p role="status" data-state="loading" className="text-xs text-ink-3">Loading members…</p>}
        {channel && <Links key={`${generation}:${conv.conv}`} client={client} conv={conv} />}
        {active && members !== null && (
          <section>
            <h3 className={sectionLabel}>{memberCountLabel(countMembers(current))}</h3>
            <ul className="divide-y divide-line" aria-label="Members">
              {current.map((m) => {
                const name = principalName(m);
                const kind = m.kind ?? "person";
                if (m.ai) {
                  return (
                    <li key="brindle" data-kind="ai" className={memberRow}>
                      <PersonAvatar name="brindle" sub="brindle" kind="brindle" quiet />
                      <span className="min-w-0 flex-1">
                        <span className="flex flex-wrap items-baseline gap-x-1.5">{named({ sub: "brindle", name: "brindle", handle: "brindle", ai: true })} <span className="font-mono text-xs text-ink-3">@brindle</span> <AiBadge /></span>
                        <small className="block text-xs text-ink-3">in every channel · answers from the Library board and passes questions and work requests to teammates · never accepts work for anyone</small>
                      </span>
                    </li>
                  );
                }
                const you = m.sub === account.sub;
                return (
                  <li key={`${kind}:${m.sub ?? name}`} data-kind={KNOWN.has(kind) ? kind : "other"} className={memberRow}>
                    <PersonAvatar name={m.name || m.handle || ""} sub={m.sub} quiet you={you} />
                    <span className="min-w-0 flex-1">
                      <span className="flex flex-wrap items-baseline gap-x-1.5">
                        {kind === "person" && m.sub
                          ? named({ sub: m.sub, name, handle: m.handle ?? undefined })
                          : <span className="truncate font-semibold">{name}</span>}
                        {m.name && m.handle && <span className="truncate font-mono text-xs text-ink-3">@{m.handle}</span>}
                      </span>
                      <small className="block text-xs text-ink-3">{you ? "you" : kind === "person" ? "member" : kind}</small>
                    </span>
                    {m.sub && KNOWN.has(kind) && (
                      <button type="button" className={`${quiet} px-1.5 text-xs`} disabled={busy} aria-label={`Remove ${name}`}
                        onClick={() => remove(m.sub!)}>Remove</button>
                    )}
                    {kind === "person" && m.sub && navigate && <MessagePerson client={client} sub={m.sub}
                      onOpen={(conv) => openChat({ screen: "chat", conv })} />}
                  </li>
                );
              })}
            </ul>
          </section>
        )}
      </div>
      {active && card && <PersonCard key={card.sub} client={client} navigate={openChat}
        sub={card.sub} name={card.name} handle={card.handle} ai={card.ai} anchor={card.at} onClose={() => setCard(null)}
        role={card.sub === account.sub ? "you" : channel && conv.name ? `member of # ${conv.name}` : undefined} />}
    </Sheet>
  );
}

/* The repositories linked to a channel: this machine's projects to tick, saved from the version shown. */
const roots = (row: ChatConvDTO) => (row.links ?? []).map((l) => l.repo_root).filter((r): r is string => !!r);

function Links({ client, conv }: { client: DaemonClient; conv: ChatConvDTO }) {
  const store = useStore();
  const brindle = useChatFeature("brindle");
  const captureSource = useSourceRow(client, conv.conv);
  const [repos, setRepos] = useState<Repo[]>([]);
  const account = verifiedChatAccount(useAppState((s) => s.chat));
  const [draft, setDraft] = useState<{ was: ChatConvDTO; chosen: string[]; account: ChatAccount } | null>(null);
  const chosen = draft?.chosen ?? roots(conv);
  const [saving, setSaving] = useState(false);
  const [conflict, setConflict] = useState<{ was: ChatConvDTO; now: ChatConvDTO } | null>(null);
  const [error, setError] = useState<string | null>(null);
  useEffect(() => {
    client.repos().then((got) => setRepos(got.filter((r) => !r.demo)), () => setRepos([]));
  }, [client]);
  const others = (conv.links ?? []).filter((l) => !l.repo_root);
  // Without a version the daemon would use its latest snapshot for this replacement.
  const editable = !saving && !!account && !!(draft?.was ?? conv).version;
  const toggle = (root: string, checked: boolean) => {
    if (!account || !editable) return;
    const was = draft?.was ?? conv;
    const next = checked ? [...chosen, root] : chosen.filter((x) => x !== root);
    const original = roots(was);
    const clean = next.length === original.length && next.every((r) => original.includes(r));
    setDraft(clean ? null : { was, chosen: next, account: draft?.account ?? account });
    setConflict(null);
    setError(null);
  };
  const save = async () => {
    const currentRow = captureSource();
    const base = currentRow();
    if (!base || !draft?.was.version || !chatAccountFresh(store.getState().chat, draft.account)) return;
    setConflict(null);
    setError(null);
    let next: ChatConvDTO;
    let conflict = false;
    setSaving(true);
    try {
      next = await client.chatLinks(conv.conv, draft.chosen, draft.was.version, draft.account);
    } catch (e) {
      const now = conflictOf(e);
      if (!now) {
        if (currentRow() && chatAccountFresh(store.getState().chat, draft.account)) setError(said(e));
        return;
      }
      next = now;
      conflict = true;
    } finally {
      setSaving(false);
    }
    const current = currentRow();
    if (!current || next.conv !== conv.conv || !chatAccountFresh(store.getState().chat, draft.account)) return;
    if (current.version != null && next.version != null && current.version > next.version) return;
    const row = { ...current, ...next };
    // A conflict can include cached message and read state from before a bus update.
    for (const key of ["head", "floor", "read_seq", "mentions", "muted", "unread", "behind"] as const) {
      if (current[key] !== base[key]) Object.assign(row, { [key]: current[key] });
    }
    if (conflict) setConflict({ was: draft.was, now: row });
    // Keep the edit for an explicit second save only after showing what changed.
    setDraft((active) => active !== draft ? active : conflict ? { ...draft, was: row } : null);
    store.dispatch({ type: "chat_conv", conv: conv.conv, row });
  };
  return (
    <section className="grid gap-2" aria-label="Linked repositories">
      <h3 className={sectionLabel}>Linked repositories</h3>
      {brindle && <p className="text-xs text-ink-3">Linking a repository puts its plans on the Library board, where @brindle looks for answers.</p>}
      {repos.length === 0 && <p className="text-xs text-ink-3">No projects on this machine to link.</p>}
      <ul className="divide-y divide-line">
        {repos.map((r) => (
          <li key={r.repo_root} className="py-2.5">
            <label className="flex items-center gap-2 font-mono text-sm text-ink">
              <input type="checkbox" checked={chosen.includes(r.repo_root)} disabled={!editable}
                onChange={(e) => toggle(r.repo_root, e.target.checked)} />
              {r.name}
            </label>
          </li>
        ))}
        {others.map((l) => (
          <li key={l.address} className="py-2.5">
            <span className="break-words font-mono text-sm text-ink">{l.address}</span>
            <small className="block text-xs text-ink-3">Linked · not on this machine</small>
          </li>
        ))}
      </ul>
      {conflict && <ConflictNote was={conflict.was} now={conflict.now} />}
      {error && <p role="alert" className="text-xs text-sap">{error}</p>}
      {repos.length > 0 && <div><LoadingButton className={button} disabled={!draft || !editable} onClick={save}>Save links</LoadingButton></div>}
    </section>
  );
}
