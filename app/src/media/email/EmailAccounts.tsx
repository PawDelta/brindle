import { useCallback, useEffect, useRef, useState, type ReactNode } from "react";
import type { DaemonClient } from "../../api/client";
import { PlusIcon } from "../../components/icons";
import { danger } from "../../components/ui";
import { SearchGlyph } from "../icons";
import { CARD, main, SectionHead } from "../parts";
import type { EmailAccount, EmailAccountChanges, EmailAudiences, EmailData, EmailProviderInfo } from "./types";

/* The Email part of Accounts. Which tools can be connected is the engine's list, so a tool added there shows up here
   with no change. Some tools also ask for the installation or data center URL. The key is sent to the engine once and
   never comes back to the screen. */

const FIELD = "min-h-[42px] w-full rounded-xl border border-line-strong bg-transparent px-3.5 py-2 text-sm leading-5 text-ink placeholder:text-ink-3 focus:border-ink-3 focus:outline-none";
export const ADD = "add" as const;
export type EmailSelection = string | typeof ADD | null;

const failure = (e: unknown) => (e instanceof Error && e.message ? e.message : "That did not work. Try again.");

/* A plain tile with the tool's first letter: the tools' own logos are theirs, not ours to draw. */
export function ProviderMark({ name, size = 28 }: { name: string; size?: number }) {
  return (
    <span aria-hidden data-provider-mark className="grid shrink-0 place-items-center rounded-lg bg-surface-2 font-semibold text-ink-2" style={{ width: size, height: size, fontSize: Math.round(size * 0.45) }}>
      {name.slice(0, 1).toUpperCase()}
    </span>
  );
}

export function useEmail(client: DaemonClient | null | undefined): { data: EmailData | null; reload(): Promise<boolean> } {
  const [data, setData] = useState<EmailData | null>(null);
  const reload = useCallback(async () => {
    if (!client) return false;
    try { setData(await client.mediaEmail()); return true; } catch { return false; /* the section simply stays as it was */ }
  }, [client]);
  useEffect(() => {
    let current = true;
    client?.mediaEmail().then((d) => { if (current) setData(d); }, () => {});
    return () => { current = false; };
  }, [client]);
  return { data, reload };
}

const stateWord = (a: EmailAccount) => (a.state === "paused" ? "Paused" : a.live ? "Connected" : "Preview only");

/* The list's Email section: the tools already connected, then the way to add one. */
export function EmailSection({ data, selected, onSelect }: { data: EmailData; selected: EmailSelection; onSelect(id: EmailSelection): void }) {
  const mine = data.accounts.filter((a) => a.state !== "not-connected");
  return (
    <section aria-label="Email" className="mt-s3">
      <div className="pb-3"><SectionHead count={mine.length}>Email</SectionHead></div>
      <ul className={`${CARD} space-y-0.5 p-2`}>
        {mine.map((a) => (
          <li key={a.id}>
            <button type="button" onClick={() => onSelect(a.id)} aria-current={selected === a.id || undefined} className={`grid w-full grid-cols-[28px_minmax(0,1fr)_auto] items-center gap-x-[14px] rounded-2xl px-3 py-2 text-left ${selected === a.id ? "bg-[var(--m-selected-row)]" : "hover:bg-[var(--m-hover)]"}`}>
              <ProviderMark name={a.name} />
              <span className="min-w-0">
                <span className="block truncate text-sm font-medium leading-[18px]">{a.name}</span>
                <span className="block truncate text-xs leading-4 text-ink-2">{a.audienceName ?? "Choose who emails go to"}</span>
              </span>
              <span data-state={a.state} className="flex items-center gap-2 whitespace-nowrap text-sm text-ink-2">
                <span aria-hidden className={`size-1.5 rounded-full ${a.state === "connected" ? "bg-pass" : "bg-sap"}`} />
                {stateWord(a)}
              </span>
            </button>
          </li>
        ))}
        <li>
          <button type="button" onClick={() => onSelect(ADD)} aria-current={selected === ADD || undefined} className={`flex w-full items-center gap-[14px] rounded-2xl px-3 py-2 text-left text-sm text-ink-2 hover:text-ink ${selected === ADD ? "bg-[var(--m-selected-row)]" : "hover:bg-[var(--m-hover)]"}`}>
            <span aria-hidden className="grid size-7 place-items-center rounded-lg border border-dashed border-line-strong"><PlusIcon size={13} /></span>
            Connect an email tool
          </button>
        </li>
      </ul>
    </section>
  );
}

/* Pick a tool, then paste its key (or sign in). */
function Connect({ client, data, onDone }: { client: DaemonClient; data: EmailData; onDone(account: EmailAccount): void }) {
  const [query, setQuery] = useState("");
  const [pick, setPick] = useState<EmailProviderInfo | null>(null);
  const [key, setKey] = useState("");
  const [baseUrl, setBaseUrl] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const q = query.trim().toLowerCase();
  const shown = data.providers.filter((p) => !q || p.name.toLowerCase().includes(q));
  const connected = new Set(data.accounts.filter((a) => a.state !== "not-connected").map((a) => a.provider));

  const connect = async () => {
    if (!pick || busy) return;
    setBusy(true);
    setError("");
    try {
      if (pick.auth === "oauth") {
        const { url } = await client.startMediaEmailSignIn(pick.key, window.location.origin, crypto.randomUUID());
        window.open(url, "_blank", "noopener");
        return;
      }
      const account = pick.requiresUrl
        ? await client.connectMediaEmail(pick.key, key, baseUrl.trim())
        : await client.connectMediaEmail(pick.key, key.trim());
      setKey("");
      setBaseUrl("");
      onDone(account);
    } catch (e) {
      setError(failure(e));
    } finally {
      setBusy(false);
    }
  };

  return (
    <section aria-label="Connect an email tool" className={`${CARD} px-6 py-5`}>
      <h2 className="text-lg font-semibold leading-6">Connect an email tool</h2>
      <p className="mt-1 text-[13px] text-ink-2">Encore writes the email. Your own tool sends it to your list, so your list stays with you.</p>
      <label className="relative mt-s3 block">
        <span className="sr-only">Search email tools</span>
        <SearchGlyph size={15} className="pointer-events-none absolute left-3 top-1/2 -translate-y-1/2 text-ink-3" />
        <input type="search" value={query} onChange={(e) => setQuery(e.target.value)} placeholder="Search email tools" className={`${FIELD} pl-9`} />
      </label>
      {shown.length === 0 && <p className="mt-s3 text-sm text-ink-3">No email tool matches.</p>}
      <ul className="mt-s2 grid gap-2 min-[1100px]:grid-cols-2">
        {shown.map((p) => (
          <li key={p.key}>
            <button type="button" disabled={busy} onClick={() => { setPick(p); setKey(""); setBaseUrl(""); setError(""); }} aria-pressed={pick?.key === p.key} className={`flex w-full items-center gap-3 rounded-xl border px-3 py-3 text-left ${pick?.key === p.key ? "border-pass/50 bg-pass-soft" : "border-transparent bg-surface-2 hover:bg-[var(--m-press)]"}`}>
              <ProviderMark name={p.name} size={32} />
              <span className="min-w-0 flex-1">
                <span className="block text-sm font-medium">{p.name}</span>
                <span className="block text-xs text-ink-3">{p.auth === "oauth" ? "Sign in to connect" : "Connects with a key"}</span>
              </span>
              {connected.has(p.key) && <span className="text-xs text-pass">Connected</span>}
            </button>
          </li>
        ))}
      </ul>
      {pick && (
        <form onSubmit={(e) => { e.preventDefault(); void connect(); }} className="mt-s3 border-t border-line pt-s3" data-connect-form={pick.key}>
          {pick.auth === "api_key" ? (
            <>
              {pick.requiresUrl && (
                <label className="mb-2 block text-[13px] text-ink-2">
                  {pick.urlLabel ?? "Installation URL"}
                  <input type="url" required value={baseUrl} onChange={(e) => setBaseUrl(e.target.value)} className={`${FIELD} mt-1`} />
                </label>
              )}
              <label className="block text-[13px] text-ink-2" htmlFor="email-key">{pick.name} {pick.keyLabel}</label>
              <input id="email-key" type="password" autoComplete="off" spellCheck={false} value={key} onChange={(e) => setKey(e.target.value)} placeholder="Paste it here" className={`${FIELD} mt-1 font-mono`} />
              <p data-where className="mt-2 text-[13px] text-ink-2">{pick.setupHelp}</p>
              <p className="mt-1 text-xs text-ink-3">It is kept on this computer only, and used to talk to {pick.name} for you.</p>
            </>
          ) : (
            <p data-where className="text-[13px] text-ink-2">{pick.setupHelp}</p>
          )}
          {error && <p role="alert" className="mt-2 text-sm text-fail">{error}</p>}
          <div className="mt-s2">
            <button type="submit" disabled={busy || (pick.auth === "api_key" && (!key.trim() || (pick.requiresUrl && !baseUrl.trim())))} title={pick.auth === "api_key" && (!key.trim() || (pick.requiresUrl && !baseUrl.trim())) ? "Fill in the fields above first" : undefined} className={main}>Connect</button>
          </div>
        </form>
      )}
    </section>
  );
}

function Row({ label, children }: { label: string; children: ReactNode }) {
  return (
    <div className="grid grid-cols-[168px_minmax(0,1fr)] gap-x-s2 border-t border-line py-4">
      <dt className="self-start pt-1 text-[13px] text-ink-2">{label}</dt>
      <dd>{children}</dd>
    </div>
  );
}

type Sender = { name: string; email: string; replyTo: string };

function Detail({ client, account, onChanged, onGone }: { client: DaemonClient; account: EmailAccount; onChanged(a: EmailAccount): Promise<boolean>; onGone(): void }) {
  const [audiences, setAudiences] = useState<EmailAudiences | null>(null);
  // Only what the person has typed and not saved: the rest is read from the account, so a save or a reload
  // never overwrites a field they are in.
  const [typed, setTyped] = useState<Partial<Sender>>({});
  const stored: Sender = { name: account.senderName, email: account.senderEmail, replyTo: account.replyTo };
  const sender: Sender = { ...stored, ...typed };
  const saving = useRef<Sender | null>(null); // the last one sent, until it is read back
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);
  useEffect(() => {
    let current = true;
    setAudiences(null);
    client.mediaEmailAudiences(account.id).then((a) => { if (current) setAudiences(a); }, (e) => { if (current) setError(failure(e)); });
    return () => { current = false; };
  }, [client, account.id]);

  const change = async (changes: EmailAccountChanges) => {
    setBusy(true);
    setError("");
    try { return await onChanged(await client.updateMediaEmailAccount(account.id, changes)); } catch (e) { setError(failure(e)); return false; } finally { setBusy(false); }
  };
  const saveSender = () => {
    const known = saving.current ?? stored;
    if (sender.name === known.name && sender.email === known.email && sender.replyTo === known.replyTo) {
      if (!saving.current) setTyped({}); // typed and undone: follow the account again
      return;
    }
    saving.current = sender;
    void change({ senderName: sender.name, senderEmail: sender.email, replyTo: sender.replyTo }).then((shown) => {
      const last = saving.current;
      if (!last) return; // a newer one was read back already
      if (last === sender) saving.current = null;
      // Saved and read back: let go of what hasn't been typed over since, here or in a newer one on its way.
      if (shown) setTyped((now) => Object.fromEntries(Object.entries(now).filter(([key, value]) => {
        const field = key as keyof Sender;
        return value !== sender[field] || value !== last[field];
      })));
    });
  };
  const disconnect = async () => {
    setBusy(true);
    try { await client.disconnectMediaEmail(account.id); onGone(); } catch (e) { setError(failure(e)); setBusy(false); }
  };
  const paused = account.state === "paused";

  return (
    <section aria-label={`${account.name} details`} className={`${CARD} px-6 py-5`}>
      <header className="flex items-center gap-s2">
        <ProviderMark name={account.name} size={44} />
        <div className="min-w-0 flex-1">
          <h2 className="truncate text-lg font-semibold leading-6">{account.name}</h2>
          <p className="text-[13px] text-ink-2">Sends your emails to your own list</p>
        </div>
        <span data-state={account.state} className={`flex items-center gap-2 whitespace-nowrap text-[13px] ${paused ? "text-sap" : "text-pass"}`}>
          <span aria-hidden className={`size-1.5 rounded-full ${paused ? "bg-sap" : "bg-pass"}`} />
          {paused ? "Paused" : "Connected"}
        </span>
      </header>
      {error && <p role="alert" className="mt-s2 text-sm text-fail">{error}</p>}
      <dl className="mt-s3">
        <Row label="Emails go to">
          <select aria-label="Audience" disabled={busy || !audiences} value={account.audienceId ?? ""} onChange={(e) => {
            const pick = audiences?.audiences.find((a) => a.id === e.target.value);
            void change({ audienceId: pick?.id ?? null, audienceName: pick?.name ?? "" });
          }} className={`${FIELD} max-w-[320px]`}>
            {!account.audienceId && <option value="">{audiences ? "Choose an audience" : "Loading…"}</option>}
            {audiences?.audiences.map((a) => <option key={a.id} value={a.id}>{a.name}{a.size !== null ? ` (${a.size.toLocaleString("en-US")})` : ""}</option>)}
          </select>
        </Row>
        <Row label="Emails come from">
          <div onKeyDown={(e) => { if (e.key === "Enter") saveSender(); }} onBlur={(e) => { if (!e.currentTarget.contains(e.relatedTarget as Node | null)) saveSender(); }} className="grid max-w-[420px] gap-2">
            <input aria-label="Sender name" placeholder="Name, such as Acme" value={sender.name} onChange={(e) => setTyped((now) => ({ ...now, name: e.target.value }))} className={FIELD} />
            <input aria-label="Sender address" type="email" placeholder="Address, such as news@acme.com" value={sender.email} onChange={(e) => setTyped((now) => ({ ...now, email: e.target.value }))} className={FIELD} />
            <input aria-label="Reply-to address" type="email" placeholder="Replies go to (optional)" value={sender.replyTo} onChange={(e) => setTyped((now) => ({ ...now, replyTo: e.target.value }))} className={FIELD} />
          </div>
          {audiences?.audiences.some((a) => a.fromEmail) && !account.senderEmail && (
            <p className="mt-2 text-xs text-ink-3">{account.name} already has an address on file for your list. Add one here to use another.</p>
          )}
        </Row>
        <Row label="Sending">
          <label className="flex items-center gap-3 text-sm">
            <input type="checkbox" role="switch" aria-label="Send for real" checked={account.live} disabled={busy} onChange={(e) => void change({ live: e.target.checked })} className="size-4 accent-[var(--pass)]" />
            <span data-sending={account.live ? "live" : "preview"}>{account.live ? "On: approved emails go to your list" : "Preview only: nothing is sent yet"}</span>
          </label>
          <label className="mt-3 flex items-center gap-3 text-sm">
            <input type="checkbox" role="switch" aria-label="Pause emails" checked={paused} disabled={busy} onChange={(e) => void change({ paused: e.target.checked })} className="size-4 accent-[var(--pass)]" />
            <span>{paused ? "Paused: Encore writes no emails" : "Not paused"}</span>
          </label>
        </Row>
        <Row label="Connection">
          <button type="button" onClick={() => void disconnect()} disabled={busy} className={danger}>Disconnect</button>
          <p className="mt-2 text-xs text-ink-3">This removes the key from this computer. Emails already written stay in Encore.</p>
        </Row>
      </dl>
    </section>
  );
}

/* The right-hand pane for whatever the list has selected. */
export function EmailPane({ client, data, selected, reload, onSelect }: { client: DaemonClient; data: EmailData; selected: string; reload(): Promise<boolean>; onSelect(id: EmailSelection): void }) {
  const account = data.accounts.find((a) => a.id === selected);
  if (selected === ADD || !account) return <Connect client={client} data={data} onDone={(a) => { void reload(); onSelect(a.id); }} />;
  return <Detail key={account.id} client={client} account={account} onChanged={() => reload()} onGone={() => { void reload(); onSelect(null); }} />;
}
