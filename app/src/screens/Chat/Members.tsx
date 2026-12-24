/* A conversation's members, from Members in its header (Team chat card c1; docs/design/team-chat/spec.md,
   section 5.8; UC-12, UC-35): who is in it, who was (Former), adding a person or a team (any member may),
   taking someone off, leaving, messaging one of them, and for a channel the repositories linked to it. The
   company channel holds the whole organization, so nobody is added, removed or leaves, and no repository is
   linked.
   A member of a kind this app does not know (a role, an author) is listed by name, generically. A change
   of links that lost to another member's shows what changed and is not sent again. */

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
import { AiBadge, PresenceDot, useChatFeature } from "./people";
import { PersonCard, useDirectMessage } from "./PersonCard";
import { useMemberReads } from "./presence";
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
  /* Whether this conversation is still the screen shown: a leave answered after moving on stays put. */
  stillShown?(): boolean;
}

const said = (e: unknown) => (e instanceof Error ? e.message : String(e));
const KNOWN = new Set(["person", "team"]);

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

export function Members({ client, conv, onClose, onGroup, navigate, stillShown }: MembersProps): ReactElement {
  const store = useStore();
  const channel = conv.type === "channel";
  const company = !!conv.company;
  // The person card open from a name, and the name it sits under.
  const [card, setCard] = useState<{ sub: string; name: string; handle?: string; ai?: boolean; at: HTMLElement } | null>(null);
  const named = (who: Omit<NonNullable<typeof card>, "at">) => (
    <button type="button" className="truncate text-left hover:underline" aria-haspopup="dialog" aria-expanded={card?.sub === who.sub}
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
  // A private channel is left in two steps: coming back takes an invite.
  const [asking, setAsking] = useState(false);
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
  const dm = useDirectMessage(client, account, (route) => { onClose(); navigate?.(route); });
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
  const remove = (sub: string) => change((actor) => client.chatRemoveMember(conv.conv, sub, actor), (got) => applyRoster(got.members));
  // Leaving is removing yourself. The channel can leave the cache, and close this sheet, before the reply does.
  const leave = () => {
    const row = captureSource();
    if (!account || !chatAccountFresh(store.getState().chat, account)) return;
    setBusy(true);
    setError(null);
    client.chatRemoveMember(conv.conv, account.sub, account).then(() => {
      const now = store.getState().chat;
      // A sheet closed by hand, with the channel still listed, doesn't take the screen.
      if (!chatAccountFresh(now, account) || (!row() && now.convs[conv.conv]) || stillShown?.() === false) return;
      onClose();
      navigate?.({ screen: "inbox" });
    }, (e: unknown) => {
      if (!row()) return;
      setError(said(e));
      setBusy(false);
    });
  };
  return (
    <Sheet label="Members" title="Members" subtitle={channel ? `#${conv.name ?? conv.conv}` : conv.name} onClose={onClose} testId="members">
      <div className="grid gap-5">
        {active && !company && <section className="grid gap-2">
          <PrincipalPicker label={channel ? "Add people or teams" : "Add people"} value={adding} onChange={setAdding} load={load} kinds={channel ? ["person", "team"] : ["person"]} />
          {adding.length > 0 && (
            <div>{channel ? (
              <button type="button" className={button} disabled={busy} onClick={add}>
                Add {adding.length === 1 ? "1" : adding.length} to the channel
              </button>
            ) : (
              <button type="button" className={button} disabled={busy || members === null} data-action="start-group" onClick={group}>
                Start a group with {adding.length === 1 ? "them" : `these ${adding.length}`}
              </button>
            )}</div>
          )}
          {channel && (asking ? (
            <div className="flex flex-wrap items-center gap-1 text-[12.5px]" data-state="confirm-leave">
              <span className="text-ink-2">Leave # {conv.name ?? conv.conv}? It is private: you need an invite to come back.</span>
              <button type="button" className={`${button} px-2 py-0.5 text-xs`} disabled={busy} data-action="leave-confirm" onClick={leave}>Leave</button>
              <button type="button" className={`${quiet} px-1.5 py-0.5 text-xs`} disabled={busy} onClick={() => setAsking(false)}>Stay</button>
            </div>
          ) : <div><button type="button" className={`${quiet} px-1.5 text-xs`} disabled={busy} data-action="leave" onClick={conv.visibility === "private" ? () => setAsking(true) : leave}>Leave # {conv.name ?? conv.conv}</button></div>)}
        </section>}
        {active && channel && !company && brindle && <p className="text-[12.5px] text-ink-3">Adding someone lets them read this channel's messages and history, and ask @brindle about the plans on its Library board. @brindle names a plan they cannot open but does not link it or say what is in it.</p>}
        {active && (error ?? dm.error) && <p role="alert" className="text-[12.5px] text-sap">{error ?? dm.error}</p>}
        {active && members === null && !error && <p role="status" data-state="loading" className="text-[12.5px] text-ink-3">Loading members…</p>}
        {active && members !== null && (
          <ul className="grid gap-1" aria-label="Members">
            {current.map((m) => {
              const name = principalName(m);
              const kind = m.kind ?? "person";
              if (m.ai) {
                return (
                  <li key="brindle" data-kind="ai" className="flex items-center gap-2.5 rounded-md px-1 py-1">
                    <PersonAvatar name="brindle" sub="brindle" kind="brindle" />
                    <span className="grid min-w-0 flex-1 gap-0.5">
                      <span className="flex items-center gap-1.5 text-[13.5px] text-ink">{named({ sub: "brindle", name: "brindle", handle: "brindle", ai: true })} <AiBadge /> <span className="font-mono text-[12px] text-ink-3">@brindle</span></span>
                      <small className="text-[12px] text-ink-3">in every channel · answers from the Library board and passes questions and work requests to teammates · never accepts work for anyone</small>
                    </span>
                  </li>
                );
              }
              return (
                <li key={`${kind}:${m.sub ?? name}`} data-kind={KNOWN.has(kind) ? kind : "other"} className="flex items-center gap-2.5 rounded-md px-1 py-1">
                  <PersonAvatar name={name} sub={m.sub} kind="person" />
                  <span className="flex min-w-0 flex-1 items-center gap-1.5 text-[13.5px] text-ink">{kind === "person" && m.sub
                    ? named({ sub: m.sub, name, handle: m.handle ?? undefined })
                    : <span className="truncate">{name}</span>}{kind === "person" && <PresenceDot presence={m.presence} />}</span>
                  {!KNOWN.has(kind) && <span className="text-xs text-ink-3">{kind}</span>}
                  {kind === "team" && <span className="text-xs text-ink-3">team</span>}
                  {kind === "person" && m.sub && m.sub !== account.sub && (
                    <button type="button" className={`${quiet} px-1.5 text-xs`} disabled={dm.busy} aria-label={`Message ${name}`}
                      onClick={() => dm.message(m.sub!)}>Message</button>
                  )}
                  {!company && m.sub && KNOWN.has(kind) && !(channel && m.sub === account.sub) && (
                    <button type="button" className={`${quiet} px-1.5 text-xs`} disabled={busy} aria-label={`Remove ${name}`}
                      onClick={() => remove(m.sub!)}>Remove</button>
                  )}
                </li>
              );
            })}
          </ul>
        )}
        {active && former.length > 0 && (
          <section className="grid gap-2">
            <h3 className="text-[13px] font-semibold text-ink">Former</h3>
            <ul className="grid gap-1" aria-label="Former">
              {former.map((m) => {
                const name = principalName(m);
                return (
                  <li key={`${m.kind ?? "person"}:${m.sub ?? name}`} className="flex items-center gap-2.5 rounded-md px-1 py-1">
                    <PersonAvatar name={name} sub={m.sub} kind="person" />
                    <span className="grid min-w-0 flex-1 gap-0.5">
                      <span className="truncate text-[13.5px] text-ink">{name}</span>
                      <small className="text-[12px] text-ink-3">Can no longer read {channel ? `# ${conv.name ?? conv.conv}` : "this conversation"}; the messages they wrote stay.</small>
                    </span>
                  </li>
                );
              })}
            </ul>
          </section>
        )}
        {channel && !company && <Links key={`${generation}:${conv.conv}`} client={client} conv={conv} />}
      </div>
      {active && card && <PersonCard key={card.sub} client={client} navigate={(route) => { onClose(); navigate?.(route); }}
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
      <h3 className="text-[13px] font-semibold text-ink">Linked repositories</h3>
      {brindle && <p className="text-[12.5px] text-ink-3">Linking a repository puts its plans on the Library board, where @brindle looks for answers.</p>}
      {others.length > 0 && <p className="text-[12.5px] text-ink-3">Also linked, not on this machine: {others.map((l) => l.address).join(", ")}</p>}
      {repos.length === 0 && <p className="text-[12.5px] text-ink-3">No projects on this machine to link.</p>}
      <ul className="grid gap-1">
        {repos.map((r) => (
          <li key={r.repo_root}>
            <label className="flex items-center gap-2 text-[13px] text-ink">
              <input type="checkbox" checked={chosen.includes(r.repo_root)} disabled={!editable}
                onChange={(e) => toggle(r.repo_root, e.target.checked)} />
              {r.name}
            </label>
          </li>
        ))}
      </ul>
      {conflict && <ConflictNote was={conflict.was} now={conflict.now} />}
      {error && <p role="alert" className="text-[12.5px] text-sap">{error}</p>}
      {repos.length > 0 && <div><LoadingButton className={button} disabled={!draft || !editable} onClick={save}>Save links</LoadingButton></div>}
    </section>
  );
}
