/* Settings, Organization, Outside agents: register, scope, rotate and revoke (Team chat card a3;
   docs/design/team-chat/spec.md, section 5.8). Each agent's row shows its grants for chat, the
   Library, rules and learnings (none, read, or read and propose). A token is shown once, in the
   answer that made it, and never kept. */

import { useEffect, useState, type ReactElement } from "react";
import type { DaemonClient } from "../../api/client";
import { plain } from "../../api/wording";
import { alert, danger, field, h2, label, main, mono, notice, quiet } from "../../components/ui";
import type { ChatAgentDTO, ChatConvDTO, ChatGrantLevel, ChatGrantsDTO } from "../../store/chat";
import { chatAccountFresh, verifiedChatAccount, type ChatAccount } from "../../store/chatAccount";
import { useAppState, useStore } from "../../store/useStore";

export interface OutsideAgentsProps {
  client: DaemonClient;
  org: string;
  actor: string;
  canControl: boolean;
}

const AREAS = ["library", "rules", "learnings"] as const;
const LEVELS: { value: ChatGrantLevel; name: string }[] = [
  { value: "none", name: "None" }, { value: "read", name: "Read" }, { value: "propose", name: "Read and propose" },
];
const AREA_NAMES: Record<(typeof AREAS)[number], string> = { library: "Library", rules: "Rules", learnings: "Learnings" };

export function grantsLine(g: ChatGrantsDTO | undefined): string {
  const level = (v?: ChatGrantLevel) => LEVELS.find((l) => l.value === (v ?? "none"))?.name.toLowerCase() ?? "none";
  return [`chat ${g?.chat ? `in ${g.channels?.length ?? 0} channel${g.channels?.length === 1 ? "" : "s"}` : "none"}`,
    ...AREAS.map((a) => `${AREA_NAMES[a]} ${level(g?.[a])}`), g?.work_requests ? "work requests" : null]
    .filter(Boolean).join(" · ");
}

function GrantsForm({ grants, channels, onChange }: { grants: ChatGrantsDTO; channels: ChatConvDTO[]; onChange(g: ChatGrantsDTO): void }) {
  const picked = new Set(grants.channels ?? []);
  const choices = new Map(channels.filter((c) => (c.type ?? "channel") === "channel")
    .map((c) => [c.conv, `#${c.name ?? c.conv}`]));
  for (const id of picked) {
    if (!choices.has(id)) choices.set(id, `Unavailable channel (${id})`);
  }
  return (
    <div className="grid gap-2">
      <label className="flex items-center gap-2 text-sm"><input type="checkbox" checked={!!grants.chat} onChange={(e) => onChange({ ...grants, chat: e.target.checked })} />Chat in the channels below</label>
      {/* Where it may work at all, with chat or without: it reaches nothing outside these channels. */}
      <div className="flex flex-wrap gap-x-3 gap-y-1 pl-6" aria-label="Channels">
        {Array.from(choices, ([id, name]) => (
          <label key={id} className="flex items-center gap-1.5 text-sm">
            <input type="checkbox" checked={picked.has(id)} onChange={(e) => {
              const next = new Set(picked);
              if (e.target.checked) next.add(id); else next.delete(id);
              onChange({ ...grants, channels: [...next] });
            }} />{name}
          </label>
        ))}
      </div>
      <label className="flex items-center gap-2 text-sm"><input type="checkbox" checked={!!grants.work_requests} onChange={(e) => onChange({ ...grants, work_requests: e.target.checked })} />Send work requests</label>
      {AREAS.map((a) => (
        <label key={a} className="flex items-center gap-2 text-sm">{AREA_NAMES[a]}
          <select className={field} aria-label={AREA_NAMES[a]} value={grants[a] ?? "none"} onChange={(e) => onChange({ ...grants, [a]: e.target.value as ChatGrantLevel })}>
            {LEVELS.map((l) => <option key={l.value} value={l.value}>{l.name}</option>)}
          </select>
        </label>
      ))}
    </div>
  );
}

export function OutsideAgents(props: OutsideAgentsProps): ReactElement | null {
  const chat = useAppState((s) => s.chat);
  const account = verifiedChatAccount(chat);
  if (!account || account.org !== props.org || account.sub !== props.actor) return null;
  return <AccountAgents key={JSON.stringify(account)} {...props} account={account} channels={Object.values(chat.convs)} />;
}

function AccountAgents({ client, channels, canControl, account }: OutsideAgentsProps & { account: ChatAccount; channels: ChatConvDTO[] }) {
  const store = useStore();
  const fresh = () => chatAccountFresh(store.getState().chat, account);
  const [agents, setAgents] = useState<ChatAgentDTO[] | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const [adding, setAdding] = useState(false);
  const [name, setName] = useState("");
  const [callback, setCallback] = useState("");
  const [addGrants, setAddGrants] = useState<ChatGrantsDTO>({});
  const [editing, setEditing] = useState<ChatAgentDTO | null>(null);
  const [revoking, setRevoking] = useState<string | null>(null);
  const [token, setToken] = useState<{ agent: string; token: string } | null>(null);
  const [turn, setTurn] = useState(0);

  useEffect(() => {
    let live = true;
    if (!fresh()) return;
    client.chatAgents(account).then((got) => { if (live && fresh()) setAgents(got.agents); },
      (e: unknown) => { if (live && fresh()) setError(plain(String(e))); });
    return () => { live = false; };
  }, [client, turn]);

  const run = (work: () => Promise<ChatAgentDTO | unknown>, done?: () => void) => {
    if (busy || !fresh()) return;
    setBusy(true);
    setError(null);
    work().then((got) => {
      if (!fresh()) return;
      const made = got as ChatAgentDTO | undefined;
      if (made?.token) setToken({ agent: made.name || made.agent, token: made.token });
      done?.();
      setTurn((t) => t + 1);
    }, (e: unknown) => { if (fresh()) setError(plain(String(e))); }).finally(() => { if (fresh()) setBusy(false); });
  };

  return (
    <section className="flex flex-col gap-s2" aria-label="Outside agents" data-testid="outside-agents">
      <header className="flex flex-wrap items-baseline gap-x-s2"><h2 className={h2}>Outside agents</h2><span className="text-xs text-ink-3">Agents outside brindle that may read and post where you let them.</span></header>
      {token && (
        <div className={notice} data-testid="agent-token">
          The token for {token.agent}, shown this once: <code className={mono}>{token.token}</code>
          <button type="button" className={`${quiet} ml-2 text-xs`} onClick={() => setToken(null)}>Done</button>
        </div>
      )}
      {!agents && !error && <p role="status" className="text-sm text-ink-3">Loading outside agents…</p>}
      {agents?.length === 0 && <p className="px-s2 text-sm text-ink-3">No outside agents yet.</p>}
      {agents?.map((a) => (
        <div key={a.agent} className="border-t border-line px-s2 py-s1" data-testid="outside-agent" data-agent={a.agent}>
          <div className="flex flex-wrap items-baseline justify-between gap-s2">
            <div><h3 className="text-sm font-medium">{a.name || a.agent}</h3><p className="text-xs text-ink-3" data-testid="agent-grants">{grantsLine(a.grants)}</p></div>
            {canControl && editing?.agent !== a.agent && (
              <div className="flex gap-1">
                <button type="button" className={`${quiet} text-xs`} disabled={busy} onClick={() => setEditing(a)}>Change</button>
                <button type="button" className={`${quiet} text-xs`} disabled={busy} onClick={() => run(() => client.chatRotateAgent(a.agent, account))}>New token</button>
                <button type="button" className={`${danger} text-xs`} disabled={busy} onClick={() => setRevoking(a.agent)}>Revoke</button>
              </div>
            )}
          </div>
          {canControl && revoking === a.agent && (
            <div className="mt-s1 flex flex-wrap items-center gap-1 text-[12.5px]" data-state="confirm-revoke">
              <span className="text-ink-2">Revoke {a.name || a.agent}? {a.name || a.agent} can no longer post or send work requests here, and its credential stops working at once.</span>
              <button type="button" className={`${danger} text-xs`} disabled={busy} data-action="revoke-confirm"
                onClick={() => run(() => client.chatRevokeAgent(a.agent, account), () => setRevoking(null))}>Revoke</button>
              <button type="button" className={`${quiet} text-xs`} disabled={busy} onClick={() => setRevoking(null)}>Cancel</button>
            </div>
          )}
          {editing && editing.agent === a.agent && (
            <div className="mt-s1 grid gap-s1">
              <GrantsForm grants={editing.grants ?? {}} channels={channels} onChange={(grants) => setEditing({ ...editing, grants })} />
              {editing.version !== a.version && <p role="alert">These grants changed. Cancel and reopen to review them.</p>}
              <div className="flex justify-end gap-s1">
                <button type="button" className={quiet} disabled={busy} onClick={() => setEditing(null)}>Cancel</button>
                <button type="button" className={main} disabled={busy || !editing.version || editing.version !== a.version}
                  onClick={() => run(() => client.chatPatchAgent(a.agent, { grants: editing.grants ?? {}, if_version: editing.version! }, account), () => setEditing(null))}>Save</button>
              </div>
            </div>
          )}
        </div>
      ))}
      {canControl && !adding && <div><button type="button" className={quiet} onClick={() => { setAdding(true); setAddGrants({}); }}>Register an agent</button></div>}
      {canControl && adding && (
        <form className="grid gap-s1 border-t border-line px-s2 py-s1" onSubmit={(e) => {
          e.preventDefault();
          if (!name.trim()) return;
          if (!addGrants.channels?.length) {
            setError("Tick at least one channel. An outside agent cannot be registered for all of them.");
            return;
          }
          run(() => client.chatCreateAgent({ name: name.trim(), grants: addGrants, ...(callback.trim() ? { callback_url: callback.trim() } : {}) }, account),
            () => { setAdding(false); setName(""); setCallback(""); });
        }}>
          <label className="grid gap-1"><span className={label}>Name</span><input className={field} value={name} maxLength={100} onChange={(e) => setName(e.target.value)} /></label>
          <label className="grid gap-1"><span className={label}>Callback address (optional)</span><input className={field} value={callback} placeholder="https://" onChange={(e) => setCallback(e.target.value)} /></label>
          <p className="text-xs text-ink-3">Without one, the agent asks for what's new when it next runs.</p>
          <GrantsForm grants={addGrants} channels={channels} onChange={setAddGrants} />
          <div className="flex justify-end gap-s1">
            <button type="button" className={quiet} disabled={busy} onClick={() => setAdding(false)}>Cancel</button>
            <button type="submit" className={main} disabled={busy || !name.trim()}>Register</button>
          </div>
        </form>
      )}
      {error && <div role="alert" className={alert}>{error}</div>}
    </section>
  );
}
