/* Connect GitHub (optional): how brindle reaches private repositories over
   HTTPS. GitHub's sign-in with a code (the device flow, once the engine has an
   app to use), the GitHub CLI's own sign-in (`gh`; the same access gh has),
   or a fine-grained token pasted here. Used by the first launch's project
   step, the project picker's clone failures and Settings. The token is
   cleared the moment it is sent and never logged. */

import { useCallback, useEffect, useRef, useState, type FormEvent } from "react";
import { DaemonError, type DaemonClient, type GithubConnect, type GithubConnection } from "../api/client";
import { openExternal, type OpenUrl } from "../api/open";
import { plain } from "../api/wording";
import { machine } from "../lib/platform";
import { notice, button, card, main, quiet } from "./ui";
import { BrandMark } from "./BrandMark";

/* GitHub's form, already filled in: the person picks the repositories and copies the token. */
export const TOKEN_PAGE = "https://github.com/settings/personal-access-tokens/new?name=brindle&expires_in=90&contents=write&pull_requests=write&workflows=write&statuses=read";

const DEVICE_PAGE = "https://github.com/login/device";

const link = "text-ink underline underline-offset-2";

/* A device flow reaches only the repositories brindle's app is installed on. */
export function GithubRepositories({ conn, openUrl = openExternal }: { conn: GithubConnection; openUrl?: OpenUrl }) {
  const url = conn.install_url;
  if (!url) return null;
  return (
    <button type="button" className={link} onClick={() => void openUrl(url).catch(() => undefined)}>
      Choose repositories by installing the app on GitHub
    </button>
  );
}

/* What each refusal means to the person, in plain words. */
function describe(e: unknown): string {
  if (e instanceof DaemonError && e.code === "github_token_invalid") return "GitHub didn't accept that token. Check that you copied all of it and that it hasn't expired.";
  if (e instanceof DaemonError && e.code === "github_gh_unavailable") return `The GitHub CLI isn't signed in on this ${machine()}. Run gh auth login in Terminal, or paste a token instead.`;
  if (e instanceof DaemonError && e.code === "github_device_expired") return "The code ran out. Press Connect GitHub for a new one.";
  if (e instanceof DaemonError && e.code === "github_device_denied") return "The sign-in was cancelled on GitHub.";
  return plain(e instanceof Error ? e.message : String(e));
}

export interface Github {
  /* GET /github/connection as last read or written; null until read (or when the engine has no such route). */
  conn: GithubConnection | null;
  busy: boolean;
  error: string | null;
  /* A connection lands in `choosing`; a refusal in `error`. */
  connect(body: GithubConnect): Promise<void>;
  /* The code to type on GitHub, while a device flow waits for it. */
  code: string | null;
  /* The device flow, start to finish: `open` gets GitHub's page for the code. */
  signIn(open: (url: string) => void): Promise<void>;
  disconnect(): Promise<void>;
  cancel(): void;
  /* A connection just made: `conn` doesn't show it until `finish`, so no screen
     moves on before the person has been told. */
  choosing: GithubConnection | null;
  finish(): GithubConnection | null;
  /* Read the connection again (gh may have signed in since). */
  refresh(): void;
}

/* The connection, read once and written by the person. Every write and unmount bumps `seq`, so an
   answer that arrives after something else changed the state (or the screen left) is dropped. */
export function useGithub(client: DaemonClient): Github {
  const [conn, setConn] = useState<GithubConnection | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [code, setCode] = useState<string | null>(null);
  const [choosing, setChoosing] = useState<GithubConnection | null>(null);
  const seq = useRef(0);
  /* A write is in flight (so cancel has something to drop). */
  const writing = useRef(false);
  /* The device code of a flow still waiting. */
  const waiting = useRef<string | null>(null);

  /* End that flow in the engine too: a poll already on its way there mustn't connect. */
  const abandon = useCallback(() => {
    const device_code = waiting.current;
    waiting.current = null;
    return device_code ? client.connectGithub({ route: "device", device_code, cancel: true }) : null;
  }, [client]);

  useEffect(() => {
    const at = ++seq.current;
    client.githubConnection().then(
      (c) => seq.current === at && setConn(c),
      () => undefined,
    );
    return () => {
      seq.current++;
      void abandon()?.catch(() => undefined);
    };
  }, [client, abandon]);

  const write = useCallback(
    async (send: (stale: () => boolean) => Promise<GithubConnection | null>) => {
      const at = ++seq.current;
      writing.current = true;
      setBusy(true);
      setError(null);
      setCode(null);
      try {
        const c = await send(() => seq.current !== at);
        if (seq.current !== at || !c) return;
        if (c.connected) {
          setChoosing(c);
          return;
        }
        setChoosing(null);
        setConn(c);
      } catch (e) {
        if (seq.current === at) setError(describe(e));
      } finally {
        if (seq.current === at) {
          writing.current = false;
          setBusy(false);
          setCode(null);
        }
      }
    },
    [],
  );
  const connect = useCallback((body: GithubConnect) => write(() => client.connectGithub(body)), [client, write]);
  const signIn = useCallback(
    (open: (url: string) => void) =>
      write(async (stale) => {
        const flow = (await client.connectGithub({ route: "device" })).device;
        if (!flow?.device_code || !flow.user_code) return null;
        if (stale()) {      // cancelled before there was a flow to end: end this one, not whatever waits now
          void client.connectGithub({ route: "device", device_code: flow.device_code, cancel: true }).catch(() => undefined);
          return null;
        }
        waiting.current = flow.device_code;
        setCode(flow.user_code);
        open(flow.verification_uri ?? DEVICE_PAGE);
        const until = Date.now() + (flow.expires_in ?? 900) * 1000;
        let interval = flow.interval;
        while (Date.now() < until) {
          await new Promise((next) => window.setTimeout(next, interval * 1000));
          if (stale()) return null;
          try {
            const c = await client.connectGithub({ route: "device", device_code: flow.device_code, interval });
            if (!c.device) return c;
            interval = c.device.interval;
          } catch (e) {
            // GitHub out of reach for one look ends nothing.
            if (!(e instanceof DaemonError && e.code === "github_unreachable")) throw e;
          }
        }
        throw new DaemonError("github_device_expired", "the code ran out", 410);
      }),
    [client, write],
  );
  const disconnect = useCallback(() => write(() => client.disconnectGithub()), [client, write]);
  /* Leaving the card: an answer still on its way is dropped. */
  const cancel = useCallback(() => {
    if (writing.current) seq.current++;
    writing.current = false;
    setBusy(false);
    setError(null);
    setCode(null);
    /* The reply says where that left things, should the sign-in have landed first. */
    const at = seq.current;
    abandon()?.then(
      (c) => seq.current === at && setConn(c),
      () => undefined,
    );
  }, [abandon]);
  const finish = useCallback(() => {
    if (!choosing) return null;
    setChoosing(null);
    setConn(choosing);
    return choosing;
  }, [choosing]);
  const refresh = useCallback(() => {
    const at = seq.current;
    const underWay = writing.current;
    client.githubConnection().then(
      // Not over a sign-in still under way: its own answer says where it stands.
      (c) => seq.current === at && !underWay && !writing.current && setConn(c),
      () => undefined,
    );
  }, [client]);
  return { conn, busy, error, code, connect, signIn, disconnect, cancel, choosing, finish, refresh };
}

/* Whether brindle can use GitHub now: connected and not asking to be reconnected. */
export const githubReady = (c: GithubConnection | null) => !!c && c.connected && !c.needs_reconnect;

export function GithubConnectCard({ gh, openUrl = openExternal, onConnected, onSkip, skipLabel = "Skip for now", className = `${card} p-s2` }: {
  gh: Github;
  /* The box it stands in: a ruled section, unless a screen gives its own. */
  className?: string;
  openUrl?: OpenUrl;
  onConnected?(c: GithubConnection): void;
  /* The way out, always offered, errors included. */
  onSkip(): void;
  skipLabel?: string;
}) {
  const hasGh = gh.conn?.gh_available === true;
  const noGh = gh.conn?.gh_available === false;
  const hasDevice = gh.conn?.device_available === true;
  const [other, setOther] = useState<"gh" | "token" | null>(null);
  const [token, setToken] = useState("");

  /* Continue runs `onConnected` as it was when the sign-in started: what the person
     asked to resume then, not whatever the screen has moved on to since. */
  const asked = useRef<typeof onConnected>(undefined);
  const start = () => { asked.current = onConnected; };
  const done = () => {
    const c = gh.finish();
    if (c) (asked.current ?? onConnected)?.(c);
  };
  const useCli = () => { start(); void gh.connect({ route: "gh" }); };
  const signIn = () => { start(); void gh.signIn((url) => void openUrl(url).catch(() => undefined)); };
  const submit = (e: FormEvent) => {
    e.preventDefault();
    const value = token.trim();
    if (!value) return;
    setToken("");      // gone from the field as it is sent, whatever comes back
    start();
    void gh.connect({ route: "token", token: value });
  };

  return (
    <section className={`${className} py-3`} aria-label="Connect GitHub" data-testid="github-connect">
      <div className="flex items-center gap-3">
        <BrandMark name="github" height={28} />
        <div className="min-w-0 flex-1">
          <h2 className="text-base font-semibold leading-5">GitHub</h2>
          <p className="text-xs leading-[18px] text-ink-3">Optional</p>
        </div>
        {!gh.choosing && <button type="button" className={quiet} onClick={() => { gh.cancel(); onSkip(); }}>{skipLabel}</button>}
      </div>
      <div className="flex flex-col items-start gap-3 pt-2 sm:pl-11">
        <p className="text-[13px] text-ink-2">Clone and work in your private repositories over HTTPS.</p>
        {gh.choosing ? (
          <div className="flex w-full flex-col items-start gap-2 rounded-lg border border-line bg-surface p-3 text-[13px] text-ink-2" role="status">
            <p className="flex items-center gap-1.5 font-medium text-ink"><span aria-hidden className="text-pass">✓</span>Connected to GitHub{gh.choosing.login ? ` as @${gh.choosing.login}` : ""}</p>
            {gh.choosing.install_url && <p>One more step: choose which repositories brindle can reach.</p>}
            <GithubRepositories conn={gh.choosing} openUrl={openUrl} />
            <button type="button" className={main} onClick={done}>Continue</button>
          </div>
        ) : gh.code ? (
          <div className="flex w-full flex-col items-start gap-2 rounded-lg border border-line bg-surface p-3 text-[13px] text-ink-2" role="status">
            <p>Enter this code on GitHub</p>
            <strong className="select-all font-mono text-2xl tracking-[0.12em] text-ink" data-testid="github-code">{gh.code}</strong>
            <div className="flex gap-3">
              <button type="button" className={link} onClick={() => void openUrl(DEVICE_PAGE).catch(() => undefined)}>Open github.com/login/device</button>
              <button type="button" className={link} onClick={gh.cancel}>Cancel sign-in</button>
            </div>
          </div>
        ) : (
          <button type="button" className={`${main} min-w-44`} disabled={!hasDevice || gh.busy} onClick={signIn}>Connect GitHub</button>
        )}
        {!gh.choosing && <p className="text-xs text-ink-3">
          Or connect with{" "}
          <button type="button" className={link} aria-expanded={other === "gh"} onClick={() => { if (other !== "gh") gh.refresh(); setOther(other === "gh" ? null : "gh"); }}>the GitHub CLI</button>
          {" or "}
          <button type="button" className={link} aria-expanded={other === "token"} onClick={() => setOther(other === "token" ? null : "token")}>an access token</button>
        </p>}
        {!gh.choosing && other === "gh" && (
          <div className="flex w-full items-center gap-3 rounded-lg border border-line bg-surface p-3 text-[13px] text-ink-2">
            {hasGh ? (
              <>
                <p className="min-w-0 flex-1">You're signed in with <code className="font-mono text-ink">gh</code>. brindle gets the same access it has.</p>
                <button type="button" className={button} disabled={gh.busy} aria-label="Use my GitHub CLI sign-in" onClick={useCli}>Use it</button>
              </>
            ) : noGh ? (
              <p>Run <code className="select-all font-mono text-ink">gh auth login</code> in Terminal, then open this again.</p>
            ) : (
              <p>Checking for a GitHub CLI sign-in…</p>
            )}
          </div>
        )}
        {!gh.choosing && other === "token" && (
          <form className="flex w-full flex-col gap-2 rounded-lg border border-line bg-surface p-3" onSubmit={submit} aria-label="Paste a GitHub token">
            <p className="text-[13px] text-ink-2">
              <button type="button" className={link} onClick={() => void openUrl(TOKEN_PAGE).catch(() => undefined)}>Create a token on GitHub</button>
              {" "}(already filled in), choose its repositories, and paste it here.
            </p>
            <p className="text-xs text-ink-3">For an organization&rsquo;s repositories, set Resource owner to the organization.</p>
            <div className="flex gap-2">
              <input className="min-w-0 flex-1 rounded-md border border-line-strong bg-transparent px-2 py-1 font-mono text-sm text-ink focus:border-ink-2 focus:outline-none"
                type="password" name="github-token" aria-label="GitHub token" placeholder="github_pat_…" autoComplete="off" spellCheck={false}
                value={token} disabled={gh.busy} onChange={(e) => setToken(e.target.value)} />
              <button type="submit" className={button} disabled={!token.trim() || gh.busy}>Save token</button>
            </div>
          </form>
        )}
        {gh.error && <p className={notice} role="alert">{gh.error}</p>}
      </div>
    </section>
  );
}
