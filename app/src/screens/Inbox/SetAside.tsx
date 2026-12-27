import { useEffect, useId, useLayoutEffect, useRef, useState } from "react";
import { DaemonError, type DaemonClient } from "../../api/client";
import { PersonAvatar } from "../../components/PersonAvatar";
import { field } from "../../components/ui";
import type { Route } from "../../routes";
import { chatDraftKey, type ChatPrincipalDTO, type ChatRequestDTO } from "../../store/chat";
import { chatAccountFresh, chatCreationFresh, type ChatAccount } from "../../store/chatAccount";
import { useStore } from "../../store/useStore";
import { newClientId } from "../Chat/Pending";
import { useDraftLink, useDraftText } from "../Session/Chat/Composer";
import { readSaved, savedItemIds, saveDurably, storageKey } from "./inboxDrafts";
import type { SentWorkItem } from "./items";

function dateLabel(value?: string | null) {
  if (!value) return null;
  // A date without a time belongs to the local calendar, including west of UTC.
  const date = new Date(/^\d{4}-\d{2}-\d{2}$/.test(value) ? value + "T00:00:00" : value);
  if (!Number.isFinite(date.getTime())) return null;
  const today = new Date();
  today.setHours(0, 0, 0, 0);
  const week = new Date(today);
  week.setDate(week.getDate() + 7);
  return date.toLocaleDateString(undefined, date >= today && date < week
    ? { weekday: "long" }
    : { month: "short", day: "numeric", ...(date.getFullYear() !== today.getFullYear() && { year: "numeric" }) });
}

export function useSetAside(account?: ChatAccount | null) {
  const [, redraw] = useState(0);
  const refreshAside = () => redraw((n) => n + 1);
  const setAside = (item: SentWorkItem) => {
    if (!item.set_aside || !item.set_aside_at || !account) return;
    const key = storageKey({
      owner: JSON.stringify([account.org, account.sub]),
      item: `set-aside:${item.request_id}`,
      revision: item.set_aside_at,
    });
    if (readSaved<boolean>(key) || readSaved<Replacement>(replacementKey(account, item))?.phase === "done") return;
    return {
      date: dateLabel(item.set_aside_until),
      accept() {
        saveDurably(key, true);
        refreshAside();
      },
    };
  };
  return { setAside, refreshAside };
}

type Person = ChatPrincipalDTO & { sub: string };
type Replacement = {
  person: Person; conv: string; id: string; phase: "sending" | "created" | "settled" | "done";
  title?: string; assignee?: SentWorkItem["to_person"]; ended?: boolean; asideAt?: string | null;
};
const changes = new Set<string>();
const replacementKey = (account: ChatAccount, item: Pick<SentWorkItem, "request_id">) => storageKey({
  owner: JSON.stringify([account.org, account.sub]), item: `replacement:${item.request_id}`,
});
export function hasUnfinishedReplacement(account: ChatAccount, item: SentWorkItem) {
  const saved = readSaved<Replacement>(replacementKey(account, item));
  return !!saved && saved.phase !== "done";
}
export function missingReplacements(account: ChatAccount, present: Set<string>): SentWorkItem[] {
  const rows: SentWorkItem[] = [];
  for (const request_id of savedItemIds(JSON.stringify([account.org, account.sub]), "replacement:")) {
    if (!request_id || present.has(request_id)) continue;
    const saved = readSaved<Replacement>(replacementKey(account, { request_id }));
    if (!saved?.person?.sub || !saved.id || !saved.conv || saved.phase === "done") continue;
    rows.push({ kind: "sent_work_request", request_id, reason: saved.title || request_id, to_person: saved.assignee });
  }
  return rows;
}
type Name = { name?: string | null; handle?: string | null };
const name = (p: Name) => p.name || p.handle || "A teammate";
const first = (p: Name) => (p.name || p.handle)?.trim().split(/\s+/)[0] || "teammate";
const planOf = (request: ChatRequestDTO) => typeof request.about?.plan === "string" ? request.about.plan : undefined;
const sameWork = (a: ChatRequestDTO, b: ChatRequestDTO) => planOf(a)
  ? planOf(a) === planOf(b)
  : !planOf(b) && a.title === b.title && (a.text ?? "") === (b.text ?? "") && a.about?.repo === b.about?.repo;

async function previouslyAsked(client: DaemonClient, account: ChatAccount, source: ChatRequestDTO) {
  const people = new Set<string>();
  let cursor: string | undefined;
  const seen = new Set<string>();
  do {
    const page = await client.chatRequests({ role: "sender", open: true, cursor }, account);
    for (const ask of page.requests) if (ask.to?.sub && sameWork(source, ask)) people.add(ask.to.sub);
    if (!page.more) return people;
    if (!page.cursor || seen.has(page.cursor)) throw new Error("Couldn’t read who has already been asked.");
    seen.add(page.cursor);
    cursor = page.cursor;
  } while (cursor);
  return people;
}

export interface SetAsideChat {
  client: DaemonClient;
  account: ChatAccount;
  refresh: () => Promise<void>;
  navigate?: (route: Route) => void;
}

export function SetAsideActions({ item, noteId, alert, chat, onResolved }: {
  onResolved(): void;
  item: SentWorkItem;
  noteId: string;
  alert?: { date: string | null; accept(): void };
  chat: SetAsideChat;
}) {
  const { client, account, navigate, refresh } = chat;
  const store = useStore();
  const key = replacementKey(account, item);
  const [replacement, setReplacement] = useState(() => readSaved<Replacement>(key));
  const [picking, setPicking] = useState(false);
  const [source, setSource] = useState<ChatRequestDTO>();
  const [sourceUnavailable, setSourceUnavailable] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [message, setMessage] = useState<{ conv: string; title: string; doc?: string }>();
  const draft = message ? chatDraftKey(store.getState().chat, message.conv) : key;
  const [linked, setLinked] = useDraftLink(draft);
  const [, setText] = useDraftText(draft);
  const ask = useRef<HTMLButtonElement>(null);
  const progress = useRef<HTMLParagraphElement>(null);
  const returnFocus = useRef(false);
  const mounted = useRef(false);
  const current = () => mounted.current && chatAccountFresh(store.getState().chat, account);
  const rowCurrent = () => current() && store.getState().inbox.some((row) => row.kind === item.kind
    && row.request_id === item.request_id && row.to_person?.sub === item.to_person?.sub
    && row.set_aside && row.set_aside_at === item.set_aside_at);
  useLayoutEffect(() => {
    mounted.current = true;
    return () => { mounted.current = false; };
  }, []);
  useLayoutEffect(() => {
    if (!picking && returnFocus.current) {
      returnFocus.current = false;
      ask.current?.focus();
    }
  }, [picking, replacement]);
  useLayoutEffect(() => {
    if (replacement && document.activeElement === document.body) progress.current?.focus();
  }, [replacement]);

  async function loadSource(attempt?: Replacement) {
    const got = await client.chatRequest(item.request_id, account);
    // Older attempts only have the original request ID when the feed row is gone.
    const assignee = attempt?.assignee?.sub ?? item.to_person?.sub;
    if (got.request !== item.request_id || got.mine !== "sender" || got.from?.sub !== account.sub
      || (assignee ? got.to?.sub !== assignee : !attempt)) throw new Error("This request has changed.");
    return got;
  }

  useEffect(() => {
    if (replacement) return;
    let live = true;
    void loadSource().then((got) => {
      if (live && current()) setSource(got);
    }, () => {
      if (live && current()) setSourceUnavailable(true);
    });
    return () => { live = false; };
  }, [client, key, item.set_aside_at, replacement]);

  useLayoutEffect(() => {
    if (!message || !rowCurrent()) return;
    if (message.doc && linked && linked.id !== message.doc) {
      setError("This conversation already has a different link in its draft.");
    } else {
      if (message.doc && !linked) setLinked({ id: message.doc, title: message.title });
      if (!message.doc) setText((text) => text.split("\n\n").includes(message.title)
        ? text : [text, message.title].filter(Boolean).join("\n\n"));
      navigate?.({ screen: "chat", conv: message.conv });
    }
    setMessage(undefined);
  }, [message]);

  async function openDirect(sub: string) {
    const before = store.getState().chat.rejoins;
    const made = await client.chatCreate({ type: "dm", members: [{ kind: "person", id: sub }] }, account);
    const now = store.getState().chat;
    if (!rowCurrent() || !chatCreationFresh(now, before, made.conv)) throw new Error("That conversation changed.");
    store.dispatch({ type: "chat_conv", conv: made.conv, row: { ...made, ...now.convs[made.conv] } });
    return made.conv;
  }

  async function act(person?: Person) {
    let attempt = person ? readSaved<Replacement>(key) : undefined;
    if (person && replacement && attempt?.id !== replacement.id) {
      // The shelf can close and reopen while the previous view finishes.
      // A stale progress button cannot start a fresh ask.
      setReplacement(attempt ?? undefined);
      setPicking(false);
      return;
    }
    if (changes.has(key) || !(attempt ? current() : rowCurrent())) return;
    changes.add(key);
    setBusy(true);
    setError("");
    try {
      if (!person) {
        const original = await loadSource();
        if (!rowCurrent()) return;
        const conv = await openDirect(item.to_person!.sub);
        setMessage({ conv, title: original.title || item.detail || item.reason, doc: planOf(original) });
        return;
      }
      const record = (next: Replacement) => {
        saveDurably(key, next);
        if (current()) setReplacement(next);
        return next;
      };
      if (!attempt) {
        const original = await loadSource();
        if (!rowCurrent()) return;
        if (!original.conv || original.state !== "submitted" || original.offer === "part" || original.via) {
          throw new Error("The original request is no longer available to move.");
        }
        const asked = await previouslyAsked(client, account, original);
        if (!rowCurrent()) return;
        if (asked.has(person.sub)) throw new Error(`${name(person)} already has this request.`);
        const roster = await client.chatMembers(original.conv, account);
        if (!rowCurrent()) return;
        const inConversation = roster.members.some((member) => member.sub === person.sub && member.member !== false);
        const conv = inConversation ? original.conv : await openDirect(person.sub);
        const plan = planOf(original);
        if (plan) {
          const eligible = await client.chatMembers(conv, account, plan);
          if (!rowCurrent()) return;
          if (!eligible.members.some((member) => member.sub === person.sub && member.member !== false && member.can_take_plan === true)) {
            throw new Error(`${name(person)} can’t take this request.`);
          }
        }
        if (!rowCurrent()) return;
        attempt = record({ person, conv, id: newClientId(), phase: "sending",
          title: original.title || item.detail || item.reason, assignee: item.to_person, asideAt: item.set_aside_at });
      }
      if (attempt.phase === "done" || attempt.phase === "settled") {
        setReplacement(attempt);
        return;
      }
      if (attempt.phase === "sending") {
        const result = await client.chatAskTeammate(attempt.conv, {
          to: attempt.person.sub, client_id: attempt.id, request: item.request_id,
        }, account).catch((failure: unknown) => {
          if (failure instanceof DaemonError && failure.code === "replacement_refused") {
            saveDurably(key, null);
            if (current()) {
              setReplacement(undefined);
              returnFocus.current = true;
              setPicking(false);
            }
          }
          throw failure;
        });
        if (result.conv !== attempt.conv || result.client_id !== attempt.id || result.state !== "sent") {
          throw new Error("The new request hasn’t been confirmed. The original is still in place.");
        }
        attempt = record({ ...attempt, phase: "created" });
      }
      if (!current()) return;
      const original = await loadSource(attempt);
      if (!current()) return;
      if (!original.state) throw new Error("This request has changed.");
      if (original.state !== "submitted") {
        record({ ...attempt, phase: "settled", ended: ["canceled", "completed", "failed"].includes(original.state) });
        return;
      }
      const result = await client.chatAct(item.request_id, { action: "delete" }, account);
      if (result.pending || result.request.request !== item.request_id || result.request.state !== "canceled") {
        throw new Error("The withdrawal hasn’t been confirmed.");
      }
      record({ ...attempt, phase: "done" });
      if (current()) onResolved();
      await refresh();
    } catch (failure) {
      if (!current()) return;
      const saved = readSaved<Replacement>(key);
      if (saved?.phase === "created") setError(`${name(saved.person)} was asked. The original withdrawal hasn’t been confirmed.`);
      else if (saved?.phase === "sending") setError(rowCurrent()
        ? "The new request hasn’t been confirmed. The original is still in place." : "The new request hasn’t been confirmed.");
      else setError(failure instanceof Error ? failure.message : "Couldn’t update the request.");
    } finally {
      changes.delete(key);
      if (current()) setBusy(false);
    }
  }

  const close = () => {
    returnFocus.current = true;
    setPicking(false);
    setError("");
  };
  const startPicking = async () => {
    if (busy || !rowCurrent()) return;
    setError("");
    if (source) {
      setPicking(true);
      return;
    }
    setBusy(true);
    try {
      const got = await loadSource();
      if (!rowCurrent()) return;
      setSource(got);
      if (got.conv && !got.via && got.offer !== "part" && got.state === "submitted") setPicking(true);
      else setError("The original request is no longer available to move.");
    } catch (failure) {
      if (rowCurrent()) setError(failure instanceof Error ? failure.message : "Couldn’t read the request.");
    } finally {
      if (current()) setBusy(false);
    }
  };
  return <div className="inbox-shelf-aside">
    {alert && item.set_aside_note && <p id={noteId}><q>{item.set_aside_note}</q></p>}
    {replacement ? <div className="iq-acts">
      <p ref={progress} role="status" tabIndex={-1}>{replacement.phase === "done" ? `Asked ${name(replacement.person)} and withdrew the original.`
        : replacement.ended ? `${name(replacement.person)} was asked. The original request had already ended.`
        : replacement.phase === "settled" ? `${name(replacement.person)} was asked. The original request can no longer be withdrawn.`
        : replacement.phase === "created" ? `${name(replacement.person)} was asked.` : `Waiting to confirm the request to ${name(replacement.person)}.`}</p>
      {replacement.phase === "settled" && <button type="button" className="btn btn-quiet text-xs" onClick={(event) => {
        try {
          if (item.set_aside_at === replacement.asideAt) alert?.accept();   // a later set-aside still shows
          saveDurably(key, null);
          setReplacement(undefined);
          onResolved();
          event.currentTarget.closest(".inbox-shelf-item")?.querySelector<HTMLButtonElement>(".inbox-shelf-row")?.focus();
        } catch {
          setError("Couldn’t dismiss this notice.");
        }
      }}>Dismiss</button>}
      {(replacement.phase === "sending" || replacement.phase === "created") && <button type="button" className="btn btn-secondary text-xs" disabled={busy}
        onClick={() => void act(replacement.person)}>{replacement.phase === "created" ? "Finish withdrawal" : "Check and finish"}</button>}
    </div> : alert && (picking && source ? <AskElse key={item.set_aside_at} client={client} account={account} source={source} assignee={first(item.to_person ?? {})}
      busy={busy} close={close} confirm={(person) => void act(person)} />
      : <div className="iq-acts">
        <button type="button" className="btn btn-primary text-xs" disabled={busy} onClick={(event) => {
          try {
            alert.accept();
            event.currentTarget.closest(".inbox-shelf-item")?.querySelector<HTMLButtonElement>(".inbox-shelf-row")?.focus();
          } catch {
            setError("Couldn’t save your response.");
          }
        }}>{alert.date ? `${alert.date} is fine` : "That’s fine"}</button>
        {((!source && sourceUnavailable) || (source?.conv && source.offer !== "part" && !source.via && source.state === "submitted")) && <button ref={ask} type="button"
          className="btn btn-secondary text-xs" aria-disabled={busy || undefined} onClick={() => void startPicking()}>Ask someone else</button>}
        {navigate && item.to_person && <button type="button" className="btn btn-quiet text-xs" disabled={busy}
          onClick={() => void act()}>Message {first(item.to_person)}</button>}
      </div>)}
    {error && <p role="alert">{error}</p>}
  </div>;
}

function AskElse({ client, account, source, assignee, busy, close, confirm }: {
  client: DaemonClient;
  account: ChatAccount;
  source: ChatRequestDTO;
  assignee: string;
  busy: boolean;
  close(): void;
  confirm(person: Person): void;
}) {
  const store = useStore();
  const id = useId();
  const [query, setQuery] = useState("");
  const [choice, choose] = useState<Person>();
  const [index, setIndex] = useState(-1);
  const [data, setData] = useState<{ members: Person[]; asked: Set<string> }>();
  const [results, setResults] = useState<{ q: string; people: Person[] }>();
  const [problem, setProblem] = useState("");
  const q = query.trim();
  const eligible = (p: ChatPrincipalDTO): p is Person => !!p.sub && (p.kind ?? "person") === "person" && !p.ai
    && p.sub !== account.sub && p.sub !== source.to?.sub;

  useEffect(() => {
    let live = true;
    if (source.conv) void Promise.all([client.chatMembers(source.conv, account), previouslyAsked(client, account, source)])
      .then(([roster, asked]) => {
        if (live && chatAccountFresh(store.getState().chat, account)) {
          setData({ members: roster.members.filter((p) => p.member !== false).filter(eligible), asked });
        }
      }, () => { if (live) setProblem("Couldn’t read the conversation’s people."); });
    return () => { live = false; };
  }, [client, source, account.org, account.sub, account.gen, store]);

  useEffect(() => {
    let live = true;
    if (q) void client.chatPeople(q, undefined, account).then(({ people }) => {
      if (live && chatAccountFresh(store.getState().chat, account)) setResults({ q, people: people.filter(eligible) });
    }, () => { if (live) setProblem("Couldn’t search people."); });
    return () => { live = false; };
  }, [client, source, account.org, account.sub, account.gen, store, q]);

  const ready = !!data && (!q || results?.q === q);
  const people = ready ? (q ? results!.people : data.members).filter((p) => !data.asked.has(p.sub)) : [];
  const selected = Math.min(index, people.length - 1);
  const channel = source.conv ? store.getState().chat.convs[source.conv] : undefined;
  const origin = channel?.name ? `in #${channel.name}` : "in this conversation";
  useLayoutEffect(() => {
    if (selected >= 0) document.getElementById(`${id}-person-${selected}`)?.scrollIntoView?.({ block: "nearest" });
  }, [id, q, selected]);

  return <div className="inbox-shelf-ask" onKeyDown={(event) => {
    if (event.key === "Escape" && !busy) { event.stopPropagation(); close(); }
  }}>
    <p id={`${id}-label`} className="text-xs text-ink">Who should take it instead?</p>
    {choice ? <>
      <button type="button" className="inbox-shelf-choice" aria-label={`Remove ${name(choice)}`} disabled={busy} onClick={() => choose(undefined)}>
        <PersonAvatar name={name(choice)} sub={choice.sub} size="sm" quiet />{name(choice)} <span aria-hidden="true" className="px-1">✕</span>
      </button>
      <p className="text-xs">{assignee} is told, and it leaves {assignee}’s Inbox.</p>
      <div className="iq-acts">
        <button type="button" className="btn btn-primary text-xs" autoFocus aria-disabled={busy || undefined}
          onClick={() => { if (!busy) confirm(choice); }}>Ask {first(choice)}</button>
        <button type="button" className="btn btn-quiet text-xs" disabled={busy} onClick={close}>Cancel</button>
      </div>
    </> : <>
      <div className="inbox-shelf-ask-field">
        <input className={field} role="combobox" aria-label="Search people" placeholder="Search people" autoFocus
          aria-controls={`${id}-people`} aria-expanded={people.length > 0} aria-autocomplete="list"
          aria-activedescendant={selected < 0 ? undefined : `${id}-person-${selected}`}
          value={query} onChange={(event) => {
            setQuery(event.currentTarget.value);
            setIndex(event.currentTarget.value.trim() ? 0 : -1);
            setProblem("");
          }} onKeyDown={(event) => {
            if (!people.length) return;
            if (event.key === "Enter" && selected >= 0) {
              event.preventDefault();
              choose(people[selected]);
            } else if (event.key === "ArrowDown" || event.key === "ArrowUp") {
              event.preventDefault();
              setIndex(event.key === "ArrowDown" ? (selected + 1) % people.length
                : selected <= 0 ? people.length - 1 : selected - 1);
            }
          }} />
        <button type="button" className="btn btn-quiet text-xs" onClick={close}>Cancel</button>
      </div>
      <ul id={`${id}-people`} role="listbox" aria-labelledby={`${id}-label`} hidden={!people.length}>
        {people.map((person, i) => <li key={person.sub} id={`${id}-person-${i}`} role="option"
          aria-selected={i === selected} className="inbox-shelf-person" onMouseDown={(event) => event.preventDefault()}
          onClick={() => choose(person)}>
          <PersonAvatar name={name(person)} sub={person.sub} size="sm" quiet />
          <span>{name(person)}</span>
          {data?.members.some((p) => p.sub === person.sub) && <small>{origin}</small>}
        </li>)}
      </ul>
      {problem ? <p role="alert">{problem}</p> : ready && !people.length && <p className="text-xs" role="status">
        {q ? `Nobody who can take this matches “${q}”.` : "Nobody else in this conversation can take this. Search people in your organization."}
      </p>}
    </>}
  </div>;
}
