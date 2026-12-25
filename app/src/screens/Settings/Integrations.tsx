/* Settings › Integrations (library-redesign option A, state 10): connect Azure DevOps and Jira for the
   organization, map each repo to a project, pick the item types and done states, and say what brindle
   may do there. Shown to org owners and admins only (GET /account's `role`; the Library refuses anyone
   else too). Connecting is a browser sign-in on the Library's site (the provider redirects back to the
   browser that started it), so Connect opens that page; Test and Disconnect and the settings are the
   app's. brindle never holds a tracker token here: the Library seals it. */

import { useEffect, useRef, useState } from "react";
import type { ChatSlackState, DaemonClient, TrackerIntegrations, TrackerName, TrackerSettings } from "../../api/client";
import { openExternal, type OpenUrl } from "../../api/open";
import { plain } from "../../api/wording";
import { button, card, danger, field, h2, label, notice, quiet } from "../../components/ui";
import type { ChatConvDTO } from "../../store/chat";
import { chatAccountFresh, verifiedChatAccount, type ChatAccount } from "../../store/chatAccount";
import { useAppState, useStore } from "../../store/useStore";

export type SlackClient = Pick<DaemonClient, "chatState" | "chatSlack" | "chatSlackConnect" | "chatSlackDisconnect" | "chatSlackLink"
  | "chatSlackUnlink" | "chatSlackLinkUser" | "chatSlackUnlinkUser">;
export type IntegrationsClient = Pick<DaemonClient, "account" | "trackerIntegrations" | "saveTrackerSettings" | "testTracker" | "disconnectTracker">
  & Partial<SlackClient>;

const message = (e: unknown) => plain(e instanceof Error ? e.message : String(e));

const NAMES: Record<TrackerName, string> = { jira: "Jira", azure_devops: "Azure DevOps" };
const TYPES: Record<TrackerName, { design: string; task: string; passage: string }> = {
  jira: { design: "Epic", task: "Story", passage: "Task" },
  azure_devops: { design: "Epic", task: "User Story", passage: "Task" },
};
const DONE: Record<TrackerName, string[]> = { jira: ["Done"], azure_devops: ["Resolved", "Closed"] };
const WHO: [TrackerSettings["who_can_create"], string][] = [
  ["authors_and_reviewers", "A plan's author and reviewers"],
  ["editors", "Anyone who can edit the plan"],
  ["members", "Any member of the organization"],
  ["admins", "Org admins only"],
];
const ALLOW: [keyof TrackerSettings["allow"], string][] = [
  ["create_items", "Create items from a plan's tasks and passages"],
  ["link_back", "Add a link to the plan on each item it creates"],
  ["close_on_merge", "Close a story when its task's branch merges"],
  ["include_text", "Include the plan's text in created items (off: title, files and a link only)"],
];

const when = (v?: number | null) => (v ? new Date(v * 1000).toLocaleDateString() : null);

const parseStates = (text: string) => text.split(",").map((s) => s.trim()).filter(Boolean);

function complete(s: Partial<TrackerSettings> | undefined, connected: TrackerName[]): TrackerSettings {
  const types: TrackerSettings["types"] = {};
  const done: TrackerSettings["done_states"] = {};
  for (const t of connected) {
    types[t] = s?.types?.[t] ?? TYPES[t];
    done[t] = s?.done_states?.[t] ?? DONE[t];
  }
  return {
    repos: s?.repos ?? [],
    types,
    done_states: done,
    allow: { create_items: true, link_back: true, close_on_merge: false, include_text: false, ...s?.allow },
    who_can_create: s?.who_can_create ?? "authors_and_reviewers",
  };
}

/* The Slack card (Team chat card b2; spec.md 5.6, UC-63, UC-64): connect the organization's Slack workspace,
   link a channel to a Slack channel, and link the person's own Slack user. Connecting and linking a Slack
   user are Slack's own sign-ins, in the browser at the address the server gives, so the card reads the
   connection again when the person says they are done. Shown while Team chat and the organization's Slack
   setting are on; connecting and channel links are an admin's, the person's own Slack user anyone's. */
const isOpenChannel = (c: ChatConvDTO) => c.type === "channel" && c.visibility !== "private" && !c.ended_at && c.state !== "archived";
const slackName = (c: ChatConvDTO) => (c.slack_channel?.name ? ` #${c.slack_channel.name}` : c.slack_channel?.id ? ` ${c.slack_channel.id}` : "");

type SlackProps = { client: SlackClient; open?: OpenUrl; admin: boolean };

export function SlackCard(props: SlackProps) {
  const chat = useAppState((s) => s.chat);
  const account = verifiedChatAccount(chat);
  if (!account) return !chat.on && props.admin ? <div className={card} data-testid="slack-card">
    <strong>Slack</strong> Off for this organization: turn it on in Organization settings
  </div> : null;
  return <AccountSlack key={JSON.stringify(account)} {...props} account={account} />;
}

function AccountSlack({ client, open = openExternal, admin, account }: SlackProps & { account: ChatAccount }) {
  const store = useStore();
  const mounted = useRef(false);
  const fresh = () => mounted.current && chatAccountFresh(store.getState().chat, account);
  const [on, setOn] = useState<boolean | null>(null);
  const [state, setState] = useState<ChatSlackState | null>(null);
  const [convs, setConvs] = useState<ChatConvDTO[]>([]);
  const [busy, setBusy] = useState(false);
  const [said, setSaid] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [asking, setAsking] = useState<string | null>(null);     // "disconnect", or the channel to unlink
  const [waiting, setWaiting] = useState(false);                  // a sign-in is open in the browser
  const [pick, setPick] = useState("");
  const [slackChannel, setSlackChannel] = useState("");

  const load = async (live = fresh) => {
    if (!live()) return;
    const chat = await client.chatState();
    if (!live()) return;
    if (!chat.on || chat.org !== account.org || chat.me?.sub !== account.sub || chat.settings?.slack !== true) {
      setOn(false);
      setState(null);
      setConvs([]);
      return;
    }
    const got = await client.chatSlack(account);
    if (!live()) return;
    setConvs(chat.conversations ?? []);
    setState(got);
    setOn(true);
  };

  useEffect(() => {
    mounted.current = true;
    let cancelled = false;
    const live = () => !cancelled && fresh();
    load(live).catch(() => live() && setOn(false));
    return () => {
      cancelled = true;
      mounted.current = false;
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps -- once per client
  }, [client]);

  if (on === null || (!on && !admin)) return null;

  const run = async (what: () => Promise<string | null>) => {
    if (!fresh() || busy) return;
    setBusy(true);
    setError(null);
    setSaid(null);
    try {
      const result = await what();
      if (fresh()) setSaid(result);
    } catch (e) {
      if (fresh()) setError(message(e));
    } finally {
      if (fresh()) {
        setBusy(false);
        setAsking(null);
      }
    }
  };
  const replace = (got: ChatConvDTO) => setConvs((cs) => cs.map((c) => (c.conv === got.conv ? { ...c, ...got } : c)));
  const signIn = (start: () => Promise<{ url: string }>, then: string) => run(async () => {
    const { url } = await start();
    if (!fresh()) return null;
    await open(url);
    if (fresh()) setWaiting(true);
    return then;
  });

  const connected = !!state?.connected;
  const linked = convs.filter((c) => isOpenChannel(c) && c.slack);
  const free = convs.filter((c) => isOpenChannel(c) && !c.slack);
  const chosen = free.some((c) => c.conv === pick) ? pick : free[0]?.conv ?? "";

  return (
    <div className={`${card} flex flex-col gap-1 px-s2 py-s1 text-sm`} data-testid="slack-card" data-connected={connected}>
      <div className="flex flex-wrap items-center justify-between gap-s1">
        <span><strong>Slack</strong> <span className="text-ink-3">{!on ? "Off for this organization: turn it on in Organization settings"
          : connected ? `Connected · ${[state?.team?.name, state?.connected_by && `by ${state.connected_by}`, when(state?.connected_at)].filter(Boolean).join(" · ")}`
          : "Not connected"}</span></span>
        {on && admin && (
          <span className="flex gap-1">
            {connected && <button type="button" className={button} disabled={busy} onClick={() => setAsking("disconnect")}>Disconnect</button>}
            <button type="button" className={button} disabled={busy}
              onClick={() => void signIn(() => client.chatSlackConnect(account), "Finish connecting Slack in your browser, then check again here.")}>{connected ? "Reconnect…" : "Connect Slack…"}</button>
          </span>
        )}
      </div>
      {on && <span className="text-xs text-ink-3">Slack gets channel messages only; no direct messages or approvals. Messages written in Slack appear in the channel tagged “via Slack”.</span>}
      {on && connected && admin && asking === "disconnect" && (
        <div role="group" aria-label="Disconnect Slack" className="flex flex-wrap items-center gap-1 text-xs">
          <span>Disconnect Slack? Every channel link is removed; nothing already posted is.</span>
          <button type="button" className={danger} disabled={busy} onClick={() => void run(async () => {
            await client.chatSlackDisconnect(account);
            await load();
            return "Slack is disconnected and no channel is linked.";
          })}>Disconnect Slack</button>
          <button type="button" className={quiet} onClick={() => setAsking(null)}>Cancel</button>
        </div>
      )}
      {on && connected && admin && (
        <div className="flex flex-col gap-1" role="group" aria-label="Channels linked to Slack">
          {linked.length === 0 && <span className="text-xs text-ink-3">No channel is linked.</span>}
          {linked.map((c) => (
            <div key={c.conv} className="flex flex-wrap items-center gap-1" data-slack-link={c.conv}>
              <span className="font-mono text-xs"># {c.name || c.conv} ⇄ Slack{slackName(c)}</span>
              {asking === c.conv ? (
                <>
                  <span className="text-xs">{`Unlink # ${c.name || c.conv} from Slack? Messages stop flowing; nothing already posted is removed.`}</span>
                  <button type="button" className={danger} disabled={busy} onClick={() => void run(async () => {
                    const got = await client.chatSlackUnlink(c.conv, account);
                    if (fresh()) replace(got);
                    return `# ${c.name || c.conv} is no longer linked to Slack.`;
                  })}>Unlink</button>
                  <button type="button" className={quiet} onClick={() => setAsking(null)}>Cancel</button>
                </>
              ) : <button type="button" className={quiet} disabled={busy} onClick={() => setAsking(c.conv)}>Unlink…</button>}
            </div>
          ))}
          {free.length > 0 ? (
            <form className="flex flex-wrap items-center gap-1" onSubmit={(e) => {
              e.preventDefault();
              const id = slackChannel.trim();
              if (!id || !chosen) return;
              void run(async () => {
                const got = await client.chatSlackLink(chosen, id, account);
                if (!fresh()) return null;
                replace(got);
                setSlackChannel("");
                return `# ${got.name || got.conv} is linked to Slack${slackName(got)}. Its header shows the Slack mark.`;
              });
            }}>
              <select className={field} aria-label="Channel to link" value={chosen} onChange={(e) => setPick(e.target.value)}>
                {free.map((c) => <option key={c.conv} value={c.conv}># {c.name || c.conv}</option>)}
              </select>
              <input className={field} aria-label="Slack channel ID" placeholder="Slack channel ID, e.g. C0123ABCD" value={slackChannel}
                onChange={(e) => setSlackChannel(e.target.value)} />
              <button type="submit" className={button} disabled={busy || !slackChannel.trim()}>Link</button>
            </form>
          ) : linked.length > 0 && <span className="text-xs text-ink-3">Every open channel is linked.</span>}
        </div>
      )}
      {on && connected && (
        <div className="flex flex-wrap items-center gap-1 text-xs" data-testid="slack-me" data-linked={!!state?.user_linked}>
          <span>{state?.user_linked ? "Your Slack account is linked: what you write in Slack shows under your name." : "Link your Slack account so what you write in Slack shows under your name."}</span>
          {state?.user_linked
            ? <button type="button" className={quiet} disabled={busy} onClick={() => void run(async () => { await client.chatSlackUnlinkUser(account); await load(); return "Your Slack account is unlinked."; })}>Unlink my Slack account</button>
            : <button type="button" className={quiet} disabled={busy} onClick={() => void signIn(() => client.chatSlackLinkUser(account), "Finish signing in with Slack in your browser, then check again here.")}>Link my Slack account…</button>}
        </div>
      )}
      {waiting && <div><button type="button" className={quiet} disabled={busy} onClick={() => void run(async () => { await load(); if (fresh()) setWaiting(false); return null; })}>Check again</button></div>}
      {said && <p role="status" className={notice}>{said}</p>}
      {error && <p role="alert" className={notice}>{error}</p>}
    </div>
  );
}

const hasSlack = (client: IntegrationsClient): client is IntegrationsClient & SlackClient =>
  typeof client.chatState === "function" && typeof client.chatSlack === "function";

/* `reveal`: opened to be looked at (a channel's Slack pop-up), so scrolled to once it is there. */
type IntegrationsProps = { client: IntegrationsClient; open?: OpenUrl; reveal?: boolean };

export function Integrations(props: IntegrationsProps) {
  const chat = useAppState((s) => s.chat);
  const signedIn = useAppState((s) => s.account);
  const account = verifiedChatAccount(chat);
  // An account reset also invalidates the role, drafts and any open confirmation.
  const scope = account ?? [chat.gen, signedIn?.signed_in, signedIn?.org_id, signedIn?.subject];
  return <AccountIntegrations key={JSON.stringify(scope)} {...props} account={account} />;
}

function AccountIntegrations({ client, open = openExternal, account, reveal }: IntegrationsProps & { account: ChatAccount | null }) {
  const store = useStore();
  const [admin, setAdmin] = useState<boolean | null>(null);
  const top = useRef<HTMLElement | null>(null);
  useEffect(() => {
    if (reveal) top.current?.scrollIntoView?.({ block: "start" });
  }, [reveal, admin]);
  const [state, setState] = useState<TrackerIntegrations | null>(null);
  const [draft, setDraft] = useState<TrackerSettings | null>(null);
  /* The done states as typed: split only when saved, so a comma or a space can be typed. */
  const [doneText, setDoneText] = useState<Record<string, string>>({});
  const [busy, setBusy] = useState(false);
  const [said, setSaid] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);

  const load = (live: () => boolean) =>
    client.trackerIntegrations().then((got) => {
      if (!live()) return;
      setState(got);
      const connected = (Object.keys(got.trackers) as TrackerName[]).filter((t) => got.trackers[t].connected);
      const next = complete(got.settings, connected);
      setDraft(next);
      setDoneText(Object.fromEntries(connected.map((t) => [t, (next.done_states[t] ?? []).join(", ")])));
    }, (e) => live() && setError(message(e)));

  useEffect(() => {
    let live = true;
    client.account().then(
      (a) => {
        if (!live || !a.signed_in) return;
        if (account && (!chatAccountFresh(store.getState().chat, account)
          || a.org_id !== account.org || a.subject !== account.sub)) return;
        const isAdmin = a.role === "owner" || a.role === "admin";
        setAdmin(isAdmin);
        if (isAdmin) void load(() => live);
      },
      () => undefined,
    );
    return () => {
      live = false;
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps -- once per client
  }, [client]);

  if (admin === null) return null;
  // A member sees only the Slack card: their own Slack user (b2).
  if (!admin) return hasSlack(client) ? <div ref={(el) => { top.current = el; }}><SlackCard client={client} open={open} admin={false} /></div> : null;

  const run = async (what: () => Promise<string>, reload = false) => {
    setBusy(true);
    setError(null);
    setSaid(null);
    try {
      setSaid(await what());
      if (reload) await load(() => true);
    } catch (e) {
      setError(message(e));
    } finally {
      setBusy(false);
    }
  };

  const trackers = state ? (Object.keys(state.trackers) as TrackerName[]) : [];
  const connected = trackers.filter((t) => state?.trackers[t].connected);
  const mapping = (key: string) => draft?.repos.find((r) => r.repo_key === key);
  const mapRepo = (r: { repo: string; repo_key: string }, patch: Partial<TrackerSettings["repos"][number]> | null) =>
    setDraft((d) => d && {
      ...d,
      repos: patch === null ? d.repos.filter((m) => m.repo_key !== r.repo_key)
        : d.repos.some((m) => m.repo_key === r.repo_key) ? d.repos.map((m) => (m.repo_key === r.repo_key ? { ...m, ...patch } : m))
        : [...d.repos, { repo: r.repo, repo_key: r.repo_key, tracker: connected[0], project: "", ...patch }],
    });

  return (
    <section ref={(el) => { top.current = el; }} id="integrations" aria-labelledby="integrations-title" className="flex scroll-mt-s2 flex-col gap-s1" data-testid="integrations">
      <header className="flex flex-wrap items-baseline gap-x-s2">
        <h2 id="integrations-title" className={h2}>Integrations</h2>
        <span className="text-xs text-ink-3">Work trackers for your organization's plans. Members see linked items; only admins change what is here.</span>
      </header>
      {trackers.map((t) => {
        const c = state!.trackers[t];
        return (
          <div key={t} className={`${card} flex flex-col gap-1 px-s2 py-s1 text-sm`} data-tracker={t} data-connected={c.connected}>
            <div className="flex flex-wrap items-center justify-between gap-s1">
              <span><strong>{NAMES[t]}</strong> <span className="text-ink-3">{c.connected ? `Connected · ${[c.site, c.connected_by && `by ${c.connected_by}`, when(c.connected_at)].filter(Boolean).join(" · ")}` : c.configured ? "Not connected" : "Not available on this server yet"}</span></span>
              <span className="flex gap-1">
                {c.connected && <button type="button" className={button} disabled={busy} onClick={() => void run(async () => { await client.testTracker(t, state!.org_id); return `${NAMES[t]} answered.`; }, true)}>Test</button>}
                {c.connected && <button type="button" className={button} disabled={busy} onClick={() => void run(async () => { await client.disconnectTracker(t, state!.org_id); return `${NAMES[t]} is disconnected. Its sign-in is deleted here; revoke brindle in ${NAMES[t]}'s own app list too.`; }, true)}>Disconnect</button>}
                {c.configured && <button type="button" className={button} disabled={busy} onClick={() => void open(state!.connect_url)}>{c.connected ? "Reconnect…" : `Connect ${NAMES[t]}…`}</button>}
              </span>
            </div>
            {c.last_error && <span className="text-xs text-fail">{`${NAMES[t]} refused brindle's connection (${c.last_error.error}). Reconnect it.`}</span>}
          </div>
        );
      })}
      {draft && connected.length > 0 && (
        <div className={`${card} flex flex-col gap-s1 px-s2 py-s2 text-sm`} role="group" aria-label="What brindle may do">
          <div className="flex flex-col gap-1">
            <span className={label}>Repos and projects</span>
            {state!.repos.length === 0 && <span className="text-xs text-ink-3">No repo on this machine can be mapped yet.</span>}
            {state!.repos.map((r) => {
              const m = mapping(r.repo_key);
              return (
                <div key={r.repo_key} className="flex flex-wrap items-center gap-1" data-repo={r.repo}>
                  <span className="w-40 truncate font-mono text-xs">{r.repo}</span>
                  <select className={field} aria-label={`${r.repo} tracker`} value={m?.tracker ?? ""} onChange={(e) => mapRepo(r, e.target.value ? { tracker: e.target.value as TrackerName } : null)}>
                    <option value="">Not mapped</option>
                    {connected.map((t) => <option key={t} value={t}>{NAMES[t]}</option>)}
                  </select>
                  {m && <input className={field} aria-label={`${r.repo} project`} placeholder={m.tracker === "jira" ? "Project key (BRN)" : "Project"} value={m.project} onChange={(e) => mapRepo(r, { project: e.target.value })} />}
                  {m?.tracker === "azure_devops" && <input className={field} aria-label={`${r.repo} area`} placeholder="Area path (optional)" value={m.area ?? ""} onChange={(e) => mapRepo(r, { area: e.target.value || null })} />}
                </div>
              );
            })}
          </div>
          {connected.map((t) => (
            <div key={t} className="flex flex-col gap-1" data-types={t}>
              <span className={label}>{`${NAMES[t]} item types`}</span>
              <div className="flex flex-wrap items-center gap-1">
                {(["design", "task", "passage"] as const).map((k) => (
                  <label key={k} className="flex items-center gap-1 text-xs">{k === "design" ? "A plan" : k === "task" ? "A task of its split" : "A passage"} →
                    <input className={`${field} w-28`} aria-label={`${NAMES[t]} ${k === "design" ? "plan" : k} type`} value={draft.types[t]?.[k] ?? ""} onChange={(e) => setDraft({ ...draft, types: { ...draft.types, [t]: { ...(draft.types[t] ?? TYPES[t]), [k]: e.target.value } } })} />
                  </label>
                ))}
              </div>
              <label className="flex items-center gap-1 text-xs">Counted as done:
                <input className={field} aria-label={`${NAMES[t]} done states`} value={doneText[t] ?? ""} onChange={(e) => setDoneText({ ...doneText, [t]: e.target.value })} />
              </label>
            </div>
          ))}
          <div className="flex flex-col gap-1">
            <span className={label}>brindle may</span>
            <label className="flex items-center gap-2"><input type="checkbox" checked disabled /> Read the state of linked items <span className="text-xs text-ink-3">always, while connected</span></label>
            {ALLOW.map(([k, text]) => (
              <label key={k} className="flex items-center gap-2"><input type="checkbox" checked={draft.allow[k]} onChange={(e) => setDraft({ ...draft, allow: { ...draft.allow, [k]: e.target.checked } })} /> {text}</label>
            ))}
          </div>
          <label className="flex flex-col gap-0.5">
            <span className={label}>Who can create items</span>
            <select className={field} value={draft.who_can_create} onChange={(e) => setDraft({ ...draft, who_can_create: e.target.value as TrackerSettings["who_can_create"] })}>
              {WHO.map(([v, text]) => <option key={v} value={v}>{text}</option>)}
            </select>
          </label>
          <div>
            <button type="button" className={button} disabled={busy} onClick={() => void run(async () => { await client.saveTrackerSettings({ ...draft, done_states: Object.fromEntries(connected.map((t) => [t, parseStates(doneText[t] ?? "")])) }, state!.org_id); return "Saved."; }, true)}>Save</button>
          </div>
        </div>
      )}
      {hasSlack(client) && <SlackCard client={client} open={open} admin />}
      {said && <p role="status" className={notice}>{said}</p>}
      {error && <p role="alert" className={notice}>{error}</p>}
    </section>
  );
}
