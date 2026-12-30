import { useEffect, useMemo, useRef, useState, type ReactElement, type ReactNode } from "react";
import type { ChatOpenChannelDTO, DaemonClient } from "../../api/client";
import { button } from "../../components/ui";
import type { Route } from "../../routes";
import type { ChatConvDTO } from "../../store/chat";
import { chatAccountFresh, chatCreationFresh, chatOffForOrg, type ChatAccount } from "../../store/chatAccount";
import { useAppState, useStore } from "../../store/useStore";
import { ChatSetupPrompt } from "./ChatSetupPrompt";

/* A channel name as the server keeps it: lower case, words joined by dashes. */
const channelName = (text: string) => text.trim().toLowerCase().replace(/^#/, "").replace(/[^a-z0-9_-]+/g, "-").replace(/^-+|-+$/g, "").slice(0, 80);

interface ChannelsPageProps {
  client: DaemonClient;
  navigate(route: Route): void;
}

const action = `${button} shrink-0 focus-visible:outline-ink`;

export function ChannelsPage({ client, navigate }: ChannelsPageProps): ReactElement {
  const on = useAppState((s) => s.chat.on);
  const offForOrg = useAppState((s) => chatOffForOrg(s.chat));
  const org = useAppState((s) => s.chat.org);
  const sub = useAppState((s) => s.chat.me?.sub);
  const gen = useAppState((s) => s.chat.gen);
  const account = useMemo(() => on && org && sub ? { org, sub, gen } : null, [on, org, sub, gen]);
  if (account) return <Directory key={JSON.stringify(account)} client={client} navigate={navigate} account={account} />;
  if (offForOrg) return <Page><ChatSetupPrompt navigate={navigate} /></Page>;
  return <Page><p role="status" className="text-sm text-ink-3">{on ? "Loading channels…" : "Team chat is off."}</p></Page>;
}

function Page({ children, newChannel, orgName }: { children: ReactNode; newChannel?: ReactNode; orgName?: string }): ReactElement {
  return (
    <section className="flex min-h-0 min-w-0 flex-1 flex-col" aria-label="Channels">
      <header className="flex min-h-[52px] shrink-0 items-center gap-3.5 border-b border-line px-6">
        <h1 className="text-base font-semibold text-ink">Channels</h1>
        {newChannel && <>
          <p className="hidden truncate text-xs text-ink-3 xl:block">Open to everyone {orgName ? `at ${orgName}` : "in your organization"}. Private channels are not listed.</p>
          <div className="ml-auto">{newChannel}</div>
        </>}
      </header>
      <div className="flex-1 overflow-y-auto px-6 pt-6 pb-8"><div className="max-w-[696px]">{children}</div></div>
    </section>
  );
}

function Row({ title, topic, detail, children }: { title: ReactNode; topic?: string; detail?: string; children: ReactNode }): ReactElement {
  return <li className="flex items-center gap-4 border-b border-line py-3.5 last:border-b-0 sm:gap-8">
    <div className="min-w-0 flex-1 wrap-anywhere">
      <h2 className="font-semibold text-ink">{title}</h2>
      {topic && <p className="text-ink-2">{topic}</p>}
      {detail && <p className="text-xs leading-5 text-ink-3">{detail}</p>}
    </div>
    {children}
  </li>;
}

function Directory({ client, navigate, account }: ChannelsPageProps & { account: ChatAccount }): ReactElement {
  const store = useStore();
  const orgName = useAppState((s) => s.account?.orgs?.find((org) => org.id === account.org)?.name.trim());
  const convs = useAppState((s) => s.chat.convs);
  const order = useAppState((s) => s.chat.order);
  const canPrivate = useAppState((s) => s.chat.settings?.private_channels !== false);
  const [directory, setDirectory] = useState<ChatOpenChannelDTO[] | null>();
  const [read, setRead] = useState(0);
  const [query, setQuery] = useState("");
  const [naming, setNaming] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const submitting = useRef(false);
  const input = useRef<HTMLInputElement>(null);

  useEffect(() => {
    let current = true;
    const publish = (rows: ChatOpenChannelDTO[] | null) => {
      if (current && chatAccountFresh(store.getState().chat, account)) setDirectory(rows);
    };
    void client.chatOpenChannels(account).then(({ conversations }) => publish(conversations), () => publish(null));
    return () => { current = false; };
  }, [account, client, read, store]);

  const search = query.trim();
  const text = search.toLowerCase().replace(/^#/, "");
  const name = channelName(query);
  const own = order.map((id) => convs[id]).filter((row) => row?.type === "channel" && row.state !== "archived");
  const openChannels = directory ?? [];
  const listed = new Map(openChannels.map((row) => [row.conv, row]));
  const channels = [
    ...own.map((row) => ({ ...listed.get(row.conv), ...row })),
    ...openChannels.filter((row) => !convs[row.conv]),
  ];
  const matches = channels.filter((row) => search
    ? (name && row.name?.includes(name)) || (text && row.topic?.toLowerCase().includes(text))
    : directory === null || !convs[row.conv]);
  const duplicate = !!name && channels.some((row) => row.name === name);
  const create = naming || (directory !== undefined && !!search && matches.length === 0);
  const searchLabel = naming ? "Name the new channel" : "Find a channel, or name a new one";

  const open = (id: string) => {
    // Settings keeps the previous page mounted under a hidden wrapper.
    if (input.current && !input.current.closest("[hidden]") && chatAccountFresh(store.getState().chat, account) && store.getState().chat.convs[id]) {
      navigate({ screen: "chat", conv: id });
    }
  };

  const change = async (submit: () => Promise<ChatConvDTO>, joining?: string) => {
    const before = store.getState().chat;
    if (submitting.current || !chatAccountFresh(before, account)) return;
    if (joining && before.convs[joining]) return open(joining);
    submitting.current = true;
    setBusy(true);
    setError(null);
    try {
      const row = await submit();
      const chat = store.getState().chat;
      if (!chatAccountFresh(chat, account)) return;
      if (!chat.convs[row.conv]) {
        // A deliberate join can restore a channel that was already left when the request began.
        const wasLeft = joining === row.conv && before.removed.get(account.org)?.has(row.conv);
        if (!chatCreationFresh(chat, before.rejoins, row.conv) &&
            !(wasLeft && chat.rejoins.get(row.conv) === before.rejoins.get(row.conv))) return;
        store.dispatch({ type: "chat_conv", conv: row.conv, row });
      }
      open(row.conv);
    } catch (e) {
      if (input.current && chatAccountFresh(store.getState().chat, account)) {
        const message = e instanceof Error && e.message;
        setError(message || (joining ? "Couldn't join the channel." : "Couldn't create the channel."));
      }
    } finally {
      submitting.current = false;
      if (input.current && chatAccountFresh(store.getState().chat, account)) setBusy(false);
    }
  };

  const choices = (["open", "private"] as const).filter((visibility) => visibility === "open" || canPrivate);
  return <Page orgName={orgName} newChannel={<button type="button" className={action} aria-pressed={naming} disabled={busy} onClick={() => {
    setNaming(!naming);
    setError(null);
    input.current?.focus();
  }}>New channel</button>}>
    <input ref={input} autoFocus autoComplete="off" spellCheck={false} className="h-9 w-full rounded-[4px] border border-line-strong bg-field px-[11px] text-sm text-ink placeholder:text-ink-3 focus:border-ink-3 focus:outline-none"
      aria-label={searchLabel} placeholder={searchLabel} value={query} readOnly={busy} onChange={(e) => { setQuery(e.target.value); setError(null); }} />
    <div className="pt-1.5 text-sm" aria-busy={busy}>
      {directory === undefined && !naming && <p role="status" className="pt-3 text-ink-3">Loading open channels…</p>}
      {directory === null && <div className="flex flex-wrap items-baseline gap-x-2 pt-3 text-ink-3">
        <p role="status">Couldn't load open channels.</p>
        <button type="button" className="text-ink underline" onClick={() => { setDirectory(undefined); setRead(read + 1); }}>Try again</button>
      </div>}
      {error && <p className="pt-3 text-ink" role="alert">{error}</p>}
      {create ? <>
        <p className="wrap-anywhere pt-3.5 text-ink-2">
          {!name ? (search ? "A name needs a letter or a number." : "Type a name for the new channel.")
            : duplicate ? <>There is already a channel called <strong className="text-ink">#{name}</strong>.</>
            : <>{!naming && directory !== null && "No channel matches. "}Create <strong className="text-ink">#{name}</strong>?</>}
        </p>
        {name && !duplicate && <ul aria-label="Channel visibility">
          {choices.map((visibility) => <Row key={visibility} title={visibility === "open" ? "Open" : "Private"}
            topic={visibility === "open" ? "Anyone in your organization can find and join it" : "Only people you add can see it"}>
            <button type="button" className={`${action} min-w-[68px]`} aria-label={`Create ${visibility} channel`} disabled={busy}
              onClick={() => {
                if (visibility === "private" && store.getState().chat.settings?.private_channels === false) return;
                void change(() => client.chatCreate({ type: "channel", name, visibility }, account));
              }}>Create</button>
          </Row>)}
        </ul>}
      </> : matches.length > 0 ? <ul aria-label="Available channels">
        {matches.map((row) => {
          const joined = !!convs[row.conv];
          const label = row.name || row.conv;
          const verb = joined ? "Open" : "Join";
          return <Row key={row.conv} title={<><span className="mr-1 font-normal text-ink-3" aria-hidden="true">#</span>{label}</>}
            topic={row.topic} detail={joined ? "You are in this one" : undefined}>
            <button type="button" className={`${action} min-w-[68px]`} aria-label={`${verb} ${label}`} disabled={busy}
              onClick={() => joined ? open(row.conv) : void change(() => client.chatJoin(row.conv, account), row.conv)}>{verb}</button>
          </Row>;
        })}
      </ul> : directory && <p role="status" data-state="empty" className="pt-3 text-ink-3">There are no open channels to join.</p>}
    </div>
  </Page>;
}
