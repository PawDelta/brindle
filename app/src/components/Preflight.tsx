/* What a provider's CLI needs before brindle can launch it, as native UI
   instead of a launch that would stop at the CLI's own prompt: a sign-in
   (ProviderSignIn, browser first), a key (a password field, PUT
   /v1/keys/{name}), the CLI's trust of the folder or a consent it asks for
   once (a button, POST /v1/providers/{p}/preflight/{item}). The engine
   answers GET /v1/providers/{p}/preflight (branch desktop/provider-preflight)
   and refuses a start or continue with 409 {preflight} while an item is
   open; this card shows that answer, settles the items, and offers the
   launch again once every item reads done. */

import { useEffect, useState, type FormEvent } from "react";
import { useDaemon } from "../api/context";
import type { PreflightDTO, PreflightItem } from "../api/client";
import { providerName } from "../store/overview";
import { LoadingButton } from "./LoadingButton";
import { ProviderSignIn } from "./ProviderSignIn";
import { StateMark, stateAppearance } from "./StateMark";
import { button, card, field, main, notice } from "./ui";

export interface PreflightProps {
  preflight: PreflightDTO;
  /* The items again, after one was settled (GET /providers/{p}/preflight). */
  onRefresh(next: PreflightDTO): void;
  /* Every item is done: launch again. */
  onLaunch?(): void;
  /* What the launch is: "Start" or "Continue". */
  launchLabel?: string;
  /* The repo (a sign-in's check). */
  repo?: string | null;
  /* The launch is under way: its button waits. */
  launching?: boolean;
  /* The launch on another CLI, offered (one per CLI installed here) when
     this one's CLI is missing or turned off: nothing in the card settles that. */
  onUseInstead?(provider: string): void;
  /* The CLIs that can run here (GET /providers/usable): offered instead of
     whatever is merely installed. */
  usable?: string[] | null;
}

const message = (e: unknown) => (e instanceof Error ? e.message : String(e));

function KeyField({ item, provider, onDone }: { item: PreflightItem; provider: string; onDone(): void }) {
  const client = useDaemon();
  const name = item.key_name ?? "API_KEY";
  const [value, setValue] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const submit = async (e: FormEvent) => {
    e.preventDefault();
    setBusy(true);
    setError(null);
    try {
      await client.putKey(name, value);
      setValue("");
      onDone();
    } catch (err) {
      setError(message(err));
    } finally {
      setBusy(false);
    }
  };
  return (
    <form className="flex flex-col gap-1" aria-label={`Value for ${name}`} onSubmit={submit}>
      <div className="flex gap-s1">
        <input type="password" className={`${field} w-full font-mono`} aria-label={`${name} value`} placeholder={`${name} for ${providerName(provider)}`} value={value} autoComplete="off" onChange={(e) => setValue(e.target.value)} />
        <button type="submit" className={button} disabled={busy || !value.trim()}>
          Save
        </button>
      </div>
      {error && (
        <p className={notice} role="alert">
          {error}
        </p>
      )}
    </form>
  );
}

function Settle({ item, provider, onDone, label, repo }: { item: PreflightItem; provider: string; onDone(next: PreflightDTO): void; label: string; repo?: string | null }) {
  const client = useDaemon();
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const run = async () => {
    setBusy(true);
    setError(null);
    try {
      onDone(await client.settlePreflight(provider, item.id, item.action, repo));
    } catch (e) {
      setError(message(e));
    } finally {
      setBusy(false);
    }
  };
  return (
    <div className="flex flex-wrap items-center gap-s1">
      <button type="button" className={button} disabled={busy} onClick={() => void run()}>
        {label}
      </button>
      {error && <span className="text-sm text-fail">{error}</span>}
    </div>
  );
}

/* A consent the CLI asks for once: a real checkbox (mouse and keyboard) that records the agreement when ticked. */
function ConsentBox({ item, provider, name, onDone, repo }: { item: PreflightItem; provider: string; name: string; onDone(next: PreflightDTO): void; repo?: string | null }) {
  const client = useDaemon();
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const agree = async () => {
    setBusy(true);
    setError(null);
    try {
      onDone(await client.settlePreflight(provider, item.id, item.action, repo));
    } catch (e) {
      setError(message(e));
    } finally {
      setBusy(false);
    }
  };
  return (
    <>
      <label className="flex cursor-pointer items-center gap-s1">
        <input type="checkbox" className="size-4 shrink-0" checked={false} disabled={busy} onChange={() => void agree()} />
        <span className="text-xs font-medium uppercase tracking-wider text-ink-3">{KIND_LABEL.consent}</span>
        <span className="text-sm font-medium">{item.label}</span>
      </label>
      <p className="basis-full pl-6 text-xs text-ink-3">Tick the box to confirm. brindle records your choice for {name} on this computer.</p>
      {error && <span className="basis-full pl-6 text-sm text-fail">{error}</span>}
    </>
  );
}

const KIND_LABEL: Record<PreflightItem["kind"], string> = { signin: "Sign in", key: "API key", trust: "Trust", consent: "Consent", setup: "Install", off: "Turned off" };

/* The other CLIs brindle finds installed and in use here, for a launch whose own CLI is missing or off. */
function useInstalledElsewhere(provider: string, wanted: boolean): string[] {
  const client = useDaemon();
  const [found, setFound] = useState<string[]>([]);
  useEffect(() => {
    if (!wanted) return;
    let live = true;
    client
      .providersInstalled()
      .then((rows) => live && setFound(rows.filter((r) => r.state === "installed" && r.provider !== provider).map((r) => r.provider)))
      .catch(() => undefined);
    return () => {
      live = false;
    };
  }, [client, provider, wanted]);
  return wanted ? found : [];
}

export function Preflight({ preflight, onRefresh, onLaunch, launchLabel = "Start", repo, launching = false, onUseInstead, usable }: PreflightProps) {
  const client = useDaemon();
  const { provider, items } = preflight;
  const name = providerName(provider);
  const open = items.filter((i) => !i.done);
  const refresh = () => void client.preflight(provider, repo).then(onRefresh).catch(() => undefined);
  // The CLI itself isn't there (not installed, or turned off in brindle): the card can't settle that.
  const absent = open.some((i) => i.kind === "off" || (i.kind === "setup" && i.id === `${provider}.install`));
  const installed = useInstalledElsewhere(provider, absent && !!onUseInstead && !usable);
  const instead = usable ? (absent && onUseInstead ? usable.filter((p) => p !== provider) : []) : installed;
  return (
    <section className={`${card} flex w-full max-w-xl flex-col gap-s2 px-s3 py-s2`} aria-label={`Before ${name} can start`} data-testid="preflight">
      <div>
        <h2 className="text-base font-semibold">
          {open.length === 0 ? `${name} is ready` : `Before ${name} can start`}
        </h2>
        <p className="text-sm text-ink-2">
          {open.length === 0 ? "Everything it asked for is settled." : `${name} asks for ${open.length === 1 ? "one thing" : `${open.length} things`} first. Nothing here opens a terminal.`}
        </p>
      </div>
      <ul className="flex flex-col gap-s2">
        {items.map((item) => (
          <li key={item.id} className="flex flex-col gap-1" data-testid={`preflight-${item.kind}`} data-done={item.done}>
            <div className="flex flex-wrap items-center gap-s1">
              {item.kind === "consent" && !item.done ? (
                <ConsentBox item={item} provider={provider} name={name} onDone={onRefresh} repo={repo} />
              ) : (
              <>
              <StateMark mark={stateAppearance(item.done ? "done" : "waiting").mark} label={item.done ? "Complete" : "Pending"} className="mx-[3px]" />
              <span className="text-xs font-medium uppercase tracking-wider text-ink-3">{KIND_LABEL[item.kind]}</span>
              <span className={`text-sm ${item.done ? "text-ink-3 line-through" : "font-medium"}`}>{item.label}</span>
              </>
              )}
            </div>
            {!item.done && item.detail && <p className="pl-6 text-sm text-ink-2">{item.detail}</p>}
            {!item.done && (
              <div className="pl-6">
                {item.kind === "signin" && item.action?.name === "check" && (
                  <Settle item={item} provider={provider} onDone={onRefresh} label="Check again" repo={repo} />
                )}
                {item.kind === "signin" && item.action?.name !== "check" && (
                  <ProviderSignIn
                    provider={provider}
                    loginContext={item.action?.body}
                    check={async () => {
                      const next = await client.preflight(provider, repo, item.action?.body);
                      return !next.items.some((i) => i.id === item.id && !i.done);
                    }}
                    onDone={() => void client.preflight(provider, repo, item.action?.body).then(onRefresh).catch(() => undefined)}
                  />
                )}
                {/* A key set in a profile or the environment is changed there: its detail says where. */}
                {item.kind === "key" && item.key_name && <KeyField item={item} provider={provider} onDone={refresh} />}
                {item.kind === "trust" && <Settle item={item} provider={provider} onDone={onRefresh} label="Trust this folder" repo={repo} />}
                {/* Settled outside the card (installed, turned back on): asked again, it reads done. */}
                {(item.kind === "setup" || item.kind === "off") && (
                  <button type="button" className={button} onClick={refresh}>
                    Check again
                  </button>
                )}
              </div>
            )}
          </li>
        ))}
      </ul>
      <div className="flex items-center gap-s1">
        {onLaunch && <LoadingButton className={main} busy={launching} disabled={open.length > 0 || launching} onClick={onLaunch}>
          {launchLabel}
        </LoadingButton>}
        {instead.map((p) => (
          <button key={p} type="button" className={button} disabled={launching} onClick={() => onUseInstead?.(p)}>
            {launchLabel} on {providerName(p)} instead
          </button>
        ))}
        {open.length > 0 && <span className="text-xs text-ink-3">{repo ? `in ${repo}` : ""}</span>}
      </div>
    </section>
  );
}
