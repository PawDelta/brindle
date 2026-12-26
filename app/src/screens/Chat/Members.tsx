/* A conversation's members, from Members in its header (Team chat card c1; docs/design/team-chat/spec.md,
   section 5.8; UC-12, UC-35): who is in it, who was (Former), adding a person or a team (any member may),
   taking someone off, messaging one of them, and for a channel the repositories linked to it. Leaving is in
   the header's channel menu. The company channel holds the whole organization, so nobody is added or removed,
   and no repository is linked.
   A member of a kind this app does not know (a role, an author) is listed by name, generically. A change
   of links that lost to another member's shows what changed and is not sent again. */

import { useCallback, useContext, useEffect, useLayoutEffect, useRef, useState, type ReactElement } from "react";
import type { DaemonClient, Repo } from "../../api/client";
import { LoadingButton } from "../../components/LoadingButton";
import { PersonAvatar } from "../../components/PersonAvatar";
import { PrincipalPicker, principalName } from "../../components/PrincipalPicker";
import { Sheet } from "../../components/Sheet";
import { button, quiet } from "../../components/ui";
import type { ChatConvDTO, ChatMemberDTO, Who } from "../../store/chat";
import { chatAccountFresh, chatCreationFresh, verifiedChatAccount, type ChatAccount } from "../../store/chatAccount";
import { SessionsContext } from "../../store/sessions";
import { useAppState, useStore } from "../../store/useStore";
import { ConflictNote, conflictOf } from "./conflict";
import { AiBadge, countMembers, memberCountLabel, PresenceDot, useChatFeature } from "./people";
import { MessagePerson, PersonCard } from "./PersonCard";
import { useMemberReads } from "./presence";
import { directMembersChanged } from "./sidebarPeople";
import { useRepoChannels } from "./useRepoChannels";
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
  const company = !!conv.company;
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
  useMemberReads(client, conv.conv, account, rosterVersion, (got) => {
    // Where the opening read failed, this one brings the list: its error no longer stands.
    if (members === null) setError(null);
    setMembers(got);
  });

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
  // Who has left, or was taken off: the server keeps their rows.
  const former = (members ?? []).filter((m) => m.member === false && !m.ai);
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
  // Who added someone, by their first name; nothing where it was themselves or a name this list hasn't got.
  const addedBy = (m: ChatMemberDTO) => {
    if (!m.added_by || m.added_by === m.sub) return null;
    if (m.added_by === account?.sub) return "you";
    const who = members?.find((p) => p.sub === m.added_by);
    return who?.name?.trim().split(/\s+/)[0] || who?.handle || (m.added_by === "brindle" ? "brindle" : null);
  };
  const channelName = `# ${conv.name ?? conv.conv}`;
  return (
    <Sheet label="Members" title="Members" subtitle={channel ? `#${conv.name ?? conv.conv}` : conv.name} onClose={onClose} testId="members">
      <div className="grid gap-5">
        {channel && !company && <p className="text-[13px] text-ink-2">
          Anyone can create a channel and choose who is in it, and any member can add people.
          {conv.visibility === "private" && ` ${channelName} is private: only its members can read it.`}
          {conv.visibility === "open" && conv.state !== "archived" && ` ${channelName} is an open channel: everyone in your organization can find it and join.`}
        </p>}
        {active && !company && <section className="grid gap-2">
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
        {active && channel && !company && brindle && <p className="text-xs text-ink-3">Adding someone lets them read this channel's messages and history, and ask @brindle about the plans on its Library board. @brindle names a plan they cannot open but does not link it or say what is in it.</p>}
        {active && error && <p role="alert" className="text-xs text-sap">{error}</p>}
        {active && members === null && !error && <p role="status" data-state="loading" className="text-xs text-ink-3">Loading members…</p>}
        {channel && !company && <Links key={`${generation}:${conv.conv}`} client={client} conv={conv} />}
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
                const by = addedBy(m);
                return (
                  <li key={`${kind}:${m.sub ?? name}`} data-kind={KNOWN.has(kind) ? kind : "other"} className={memberRow}>
                    <PersonAvatar name={m.name || m.handle || ""} sub={m.sub} quiet you={you} />
                    <span className="min-w-0 flex-1">
                      <span className="flex flex-wrap items-baseline gap-x-1.5">
                        {kind === "person" && m.sub
                          ? named({ sub: m.sub, name, handle: m.handle ?? undefined })
                          : <span className="truncate font-semibold">{name}</span>}
                        {kind === "person" && <PresenceDot presence={m.presence} />}
                        {m.name && m.handle && <span className="truncate font-mono text-xs text-ink-3">@{m.handle}</span>}
                      </span>
                      <small className="block text-xs text-ink-3">{you ? "you" : kind !== "person" ? kind : by ? `added by ${by}` : "member"}</small>
                    </span>
                    {!company && m.sub && KNOWN.has(kind) && !(channel && you) && (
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
        {active && former.length > 0 && (
          <section>
            <h3 className={sectionLabel}>Former</h3>
            <ul className="divide-y divide-line" aria-label="Former">
              {former.map((m) => {
                const name = principalName(m);
                return (
                  <li key={`${m.kind ?? "person"}:${m.sub ?? name}`} className={memberRow}>
                    <PersonAvatar name={m.name || m.handle || ""} sub={m.sub} quiet />
                    <span className="min-w-0 flex-1">
                      <span className="flex flex-wrap items-baseline gap-x-1.5">
                        <span className="truncate font-semibold">{name}</span>
                        {m.name && m.handle && <span className="truncate font-mono text-xs text-ink-3">@{m.handle}</span>}
                      </span>
                      <small className="block text-xs text-ink-3">Can no longer read {channel ? `# ${conv.name ?? conv.conv}` : "this conversation"}; the messages they wrote stay.</small>
                    </span>
                  </li>
                );
              })}
            </ul>
          </section>
        )}
      </div>
      {active && card && <PersonCard key={card.sub} client={client} navigate={openChat}
        sub={card.sub} name={card.name} handle={card.handle} ai={card.ai} anchor={card.at} onClose={() => setCard(null)}
        presence={card.ai ? undefined : members?.find((m) => m.sub === card.sub)?.presence}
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
  const links = conv.links ?? [];
  const feed = useContext(SessionsContext);
  const { addresses, knows } = useRepoChannels(feed && links.length ? client : null, repos.map((r) => r.repo_root));
  const convs = useAppState((s) => s.chat.convs);
  // The other channels that link the same repository.
  const also = (address: string) => {
    const elsewhere = Object.values(convs).filter((c) => c.type === "channel" && c.conv !== conv.conv && !c.company && !c.ended_at && c.state !== "archived"
      && c.links?.some((l) => l.address === address)).map((c) => `# ${c.name ?? c.conv}`);
    return elsewhere.length ? ` · also linked to ${elsewhere.join(", ")}` : "";
  };
  // Your own sessions in it, over every checkout of the address on this machine.
  const sessions = (link: { address: string; repo_root?: string | null }) => {
    if (!feed?.repos) return "";
    const count = feed.repos.filter((r) => r.repo_root === link.repo_root || addresses[r.repo_root] === link.address)
      .reduce((n, r) => n + (feed.sessions[r.repo_root]?.length ?? 0), 0);
    if (count) return ` · ${count} ${count === 1 ? "session" : "sessions"} of yours`;
    // "None" only once every checkout with a session has had its address read.
    const known = feed.repos.every((r) => r.demo || !feed.sessions[r.repo_root]?.length || knows(r.repo_root));
    return known ? " · no sessions of yours yet" : "";
  };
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
      <h3 className={sectionLabel}>{links.length ? `${links.length} linked ${links.length === 1 ? "repository" : "repositories"}` : "Linked repositories"}</h3>
      {brindle && <p className="text-xs text-ink-3">Linking a repository puts its plans on the Library board, where @brindle looks for answers.</p>}
      {repos.length === 0 && <p className="text-xs text-ink-3">No projects on this machine to link.</p>}
      <ul className="divide-y divide-line">
        {repos.map((r) => {
          const link = links.find((l) => l.repo_root === r.repo_root);
          return (
            <li key={r.repo_root} className="py-2.5">
              <label className="flex items-center gap-2 font-mono text-sm text-ink">
                <input type="checkbox" checked={chosen.includes(r.repo_root)} disabled={!editable}
                  onChange={(e) => toggle(r.repo_root, e.target.checked)} />
                {r.name}
              </label>
              {link && <small className="block text-xs text-ink-3">Linked{sessions(link)}{also(link.address)}</small>}
            </li>
          );
        })}
        {others.map((l) => (
          <li key={l.address} className="py-2.5">
            <span className="break-words font-mono text-sm text-ink">{l.address}</span>
            <small className="block text-xs text-ink-3">Linked · not on this machine{also(l.address)}</small>
          </li>
        ))}
      </ul>
      {conflict && <ConflictNote was={conflict.was} now={conflict.now} />}
      {error && <p role="alert" className="text-xs text-sap">{error}</p>}
      {repos.length > 0 && <div><LoadingButton className={button} disabled={!draft || !editable} onClick={save}>Save links</LoadingButton></div>}
    </section>
  );
}
