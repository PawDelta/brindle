import { reportFunnelStep } from "../../api/activePing";
import { useCallback, useEffect, useRef, useState, type ReactNode } from "react";
import { LOGIN_PROVIDERS, type DaemonClient, type KeyInfo, type ProviderConnection, type ProviderInstalled } from "../../api/client";
import type { OpenUrl, PickFolder } from "../../api/open";
import { plain } from "../../api/wording";
import { machine } from "../../lib/platform";
import { ProgressCard } from "../../components/ProgressCard";
import { Project } from "./Project";
import { ApiKeyPaste, CloudSetup, MODEL_PROVIDERS, ModelProviderPicker, PROVIDER_KEYS, type Lock, type Method } from "../../components/ProviderConnect";
import { SignInDetails, useProviderSignIn } from "../../components/ProviderSignIn";
import { notice, button, field, mainTone, quiet } from "../../components/ui";
import type { Route } from "../../routes";
import { useSessions } from "../../store/sessions";
import { useJob } from "../Branch/useJob";
import { Frame, Spinner } from "./Frame";
import { connected, factsOf, markOnboarded, signedIn } from "../../api/providers";
import { useInstalls, type Install } from "../../api/providersInstall";
import { Starting } from "./Starting";
import { BrandMark } from "../../components/BrandMark";
import { Permissions } from "./Permissions";

export interface OnboardingProps {
  client: DaemonClient;
  /* What the gate read: the flow starts where the person is. */
  providers: ProviderInstalled[];
  /* Opens a page in the system browser. */
  openUrl: OpenUrl;
  /* The native folder picker (Pick a project's Open a folder; none in a browser tab). */
  pickFolder?: PickFolder;
  /* Over: into the app, on New session in the project picked. */
  onDone(route?: Route): void;
}

type Step = "loading" | "signin" | "connect" | "provider-signin" | "permissions" | "project";

const big = `inline-flex items-center gap-1 rounded-md border px-s2 py-s1 ${mainTone}`;
const link = "text-ink underline underline-offset-2";
const fine = "text-xs text-ink-3";

/* ---- Sign in to brindle, in the browser. ---- */

/* The app needs a brindle account: App's sign-in gate shows this before
   anything else, and the flow's own step 1 is the same screen. No way past
   it but signing in; `problem` (the account couldn't be read) sits above
   the button with its own Retry. */
export function BrindleSignIn({ client, openUrl, onSignedIn, kicker, problem }: { client: DaemonClient; openUrl: OpenUrl; onSignedIn(): void; kicker?: string; problem?: ReactNode }) {
  const { job, busy, start } = useJob();
  const opened = useRef<string | null>(null);
  const url = job?.status === "running" ? (job.progress.find((line) => /^https?:\/\//.test(line)) ?? null) : null;
  useEffect(() => {
    void reportFunnelStep(client, "sign_in_shown");
  }, [client]);
  // The authorize URL arrives on the bus: open it once.
  useEffect(() => {
    if (!url || opened.current === url) return;
    opened.current = url;
    void openUrl(url).catch(() => undefined);
  }, [url, openUrl]);
  useEffect(() => {
    if (job?.status === "done") onSignedIn();
  }, [job?.status, onSignedIn]);

  // Try again restarts: a sign-in still running is ended and a fresh one opens in the browser.
  const begin = (restart = false) => {
    opened.current = null;
    void start("Sign in to brindle", () => client.accountLogin(false, restart));
  };
  const failed = job?.status === "failed";
  const tryAgain = <button type="button" className={button} onClick={() => begin(true)}>Try again</button>;
  return (
    <Frame step="signin" narrow kicker={kicker} title="Sign in to brindle">
      <div className="mt-s2 flex flex-col gap-s2">
      <p className="text-sm text-ink-2" data-testid="signin-free">
        Free account, no payment details. Your code stays on this {machine()}.
      </p>
      {problem}
      <div className="mt-s1 flex flex-wrap items-center gap-s2">
        {busy ? (
          <>
            <span className="inline-flex items-center gap-s1 text-sm" role="status">
              <Spinner />
              Waiting for the browser…
            </span>
            {url && (
              <button type="button" className={`${quiet} ${link}`} onClick={() => void openUrl(url).catch(() => undefined)}>
                Open the tab again
              </button>
            )}
            {tryAgain}
          </>
        ) : failed ? (
          tryAgain
        ) : (
          <button type="button" className={big} onClick={() => begin()}>
            Sign in with your browser
          </button>
        )}
      </div>
      {failed && (
        <p className={notice} role="alert">
          The sign-in didn't finish: {plain(job?.error ?? "")}
        </p>
      )}
      <p className={fine}>
        {busy ? "A tab opened in your browser. Finish there; this screen moves on by itself." : "A tab opens in your browser. Come back here when it's done; nothing to type here."}
      </p>
      </div>
    </Frame>
  );
}

/* ---- Tool selection and sign-in (design/first-run-setup.html). ---- */
const TOOL_DESCRIPTION: Record<string, string> = {
  claude: "Claude plan, API key or your cloud",
  codex: "ChatGPT plan or API key",
  opencode: "Runs on the model provider you choose",
  antigravity: "Google account or Gemini API key",
};

const LOGIN_OPTIONS: Record<string, { label: string; action: string; detail: string; method?: string }[]> = {
  claude: [
    { label: "Claude plan", action: "Sign in to Claude", detail: "Uses your Claude plan.", method: "claudeai" },
    { label: "API billing", action: "Sign in to Console", detail: "Billed per use to your Claude Console account.", method: "console" },
  ],
  codex: [
    { label: "ChatGPT plan", action: "Sign in with ChatGPT", detail: "Uses your ChatGPT plan." },
    { label: "With a code", action: "Get a code", detail: "Enter the code shown by Codex on the sign-in page.", method: "device" },
  ],
  antigravity: [
    { label: "Google account", action: "Sign in with Google", detail: "Uses your Google account. Antigravity shares its settings with your copy in ~/.gemini." },
  ],
};

const toolLine = "flex h-[52px] items-center gap-3";
const rowAction = `${button} w-[72px] shrink-0 justify-center px-0`;
/* One of a tool's ways to sign in: a segment, filled when picked. */
const segment = (on: boolean) => `rounded px-2.5 py-1 text-xs font-medium disabled:cursor-not-allowed disabled:opacity-45 ${on ? "bg-here text-ink" : "text-ink-3 enabled:hover:text-ink"}`;

function browserSignInReady(row: ProviderInstalled, connection?: ProviderConnection) {
  // Antigravity's install probe also reports true for an exported Gemini key.
  // The explicit sign-in connection probes for Google credentials without it.
  return signedIn(row) && (row.provider === "antigravity"
    ? connection?.method === "sign_in" && connection.ready?.ok === true
    : connection?.ready?.ok !== false);
}

function ToolSignIn({ row, option, lead, prepare, check, openUrl, onActive, locked, isReady, startedBefore, changing, setChanging }: {
  row: ProviderInstalled;
  /* The open tool whose button is the screen's main one. */
  lead: boolean;
  option: (typeof LOGIN_OPTIONS)[string][number];
  prepare(): Promise<boolean>;
  check(): Promise<boolean>;
  openUrl: OpenUrl;
  onActive(active: boolean): void;
  locked: boolean;
  isReady: boolean;
  startedBefore(): boolean;
  changing: boolean;
  setChanging(value: boolean): void;
}) {
  const { client, phase, link: tab, deviceCode, start, answer, cancel, pane, views, fitReader } = useProviderSignIn({ provider: row.provider, check, details: false });
  const [code, setCode] = useState("");
  const [details, setDetails] = useState(false);
  const [copied, setCopied] = useState(false);
  const [preparing, setPreparing] = useState(false);
  // Running agy when Google credentials exist opens its chat, not an account switch.
  // Nor can a switch finish without the pty views: only the CLI's screen says the new login worked.
  const canReplace = row.provider !== "antigravity" && !!views;
  const confirmed = phase.kind === "done" || (phase.kind === "idle" && !changing && isReady);
  useEffect(() => { if (phase.kind === "done") setChanging(false); }, [phase.kind, setChanging]);
  const failedTerminal = useRef<string | null>(null);
  failedTerminal.current = phase.kind === "failed" ? phase.terminal : null;
  useEffect(() => () => {
    const terminal = failedTerminal.current;
    if (terminal) void client.closeTerminal(terminal).catch(() => undefined);
  }, [client]);
  const active = preparing || (phase.kind !== "idle" && phase.kind !== "done");
  useEffect(() => {
    onActive(active && phase.kind !== "failed");
    return () => onActive(false);
  }, [active, phase.kind, onActive]);
  const terminal = "terminal" in phase ? phase.terminal : null;
  const begin = async (again = false) => {
    setPreparing(true);
    setCopied(false);
    try {
      if (await prepare()) await start(startedBefore() || again, option.method, canReplace && signedIn(row));
    } finally {
      setPreparing(false);
    }
  };
  return (
    <div className="flex flex-col" data-testid="onb-provider-signin" data-phase={phase.kind}>
      <form className="grid min-h-15 grid-cols-[minmax(0,1fr)_minmax(148px,176px)] items-center gap-3 text-[13px] text-ink-2" onSubmit={(e) => {
        e.preventDefault();
        if (phase.kind === "code" && code.trim()) void answer(phase.terminal, code.trim()).then((sent) => sent && setCode(""));
      }}>
        {confirmed ? <span>{views || row.provider === "antigravity" ? "Signed in." : "Signed in. To switch accounts, use the desktop app."}</span>
          : phase.kind === "idle" ? <span>{option.detail}</span>
          : phase.kind === "failed" ? <span className="text-fail" role="alert">{plain(phase.message)}</span>
          : phase.kind === "code" ? <input className={field} aria-label="Code from the browser" placeholder={phase.prompt} value={code} onChange={(e) => setCode(e.target.value)} />
          : phase.kind === "choose" ? <span>{phase.question}</span>
          : phase.kind === "waiting" && deviceCode && option.method === "device" ? <span>Enter <strong className="select-all font-mono">{deviceCode}</strong> on the sign-in page.</span>
          : <span className="inline-flex items-center gap-s1" role="status"><Spinner />{phase.kind === "checking" ? "Confirming your sign-in…" : option.method === "device" ? "Waiting for device sign-in…" : "Waiting for the browser…"}</span>}
        {(!confirmed || canReplace) && <button type={phase.kind === "code" ? "submit" : "button"}
          className={`${!lead || confirmed || (active && phase.kind !== "failed" && phase.kind !== "code") ? button : mainTone} h-8 justify-center`}
          disabled={locked || preparing || phase.kind === "starting" || (phase.kind === "code" && !code.trim())}
          onClick={phase.kind === "code" ? undefined : () => {
            if (confirmed) {
              setChanging(true);
              cancel();
            } else if (active && phase.kind !== "failed") cancel();
            else void begin(active);
          }}>
          {phase.kind === "code" ? "Submit code" : confirmed ? "Change" : phase.kind === "failed" ? "Try again" : active ? "Cancel" : option.action}
        </button>}
      </form>
      {phase.kind === "choose" && <div className="flex flex-wrap gap-s1">{phase.choices.map((choice) => (
        <button key={choice.n} type="button" className={button} onClick={() => void answer(phase.terminal, choice.n)}>{choice.label}</button>
      ))}</div>}
      <div className="-ml-2 flex min-h-7 flex-wrap items-center gap-1">
        {phase.kind === "failed" && <button type="button" className={quiet} onClick={cancel}>Cancel</button>}
        {active && tab && <>
          <button type="button" className={quiet} onClick={() => void openUrl(tab).catch(() => undefined)}>Open browser</button>
          {views && <button type="button" className={quiet} onClick={() => void views.copy(tab).then(() => setCopied(true), () => setCopied(false))}>{copied ? "Link copied" : "Copy sign-in link"}</button>}
        </>}
        {active && terminal && pane && views && <button type="button" className={quiet} aria-expanded={details} onClick={() => setDetails((show) => !show)}>{details ? "Hide details" : option.method === "device" ? "Show code" : "Show details"}</button>}
        {(phase.kind === "code" || phase.kind === "choose") && <button type="button" className={quiet} onClick={cancel}>Cancel</button>}
      </div>
      {details && active && terminal && pane && views && <div className="h-44 overflow-hidden rounded-md bg-shell-bg"><SignInDetails key={terminal} at={pane} views={views} fitReader={fitReader} /></div>}
    </div>
  );
}

function ToolSetup({ client, row, lead, method, connection, error, keys, openUrl, lock, choose, check, onConnection, onActive, startedBefore }: {
  client: DaemonClient;
  row: ProviderInstalled;
  lead: boolean;
  method: Method | null;
  connection?: ProviderConnection;
  error?: string;
  keys: KeyInfo[] | null;
  openUrl: OpenUrl;
  lock: Lock;
  choose(method: Method): Promise<boolean>;
  check(): Promise<boolean>;
  onConnection(connection: ProviderConnection): void;
  startedBefore(): boolean;
  onActive(active: boolean): void;
}) {
  const f = factsOf(row);
  const [login, setLogin] = useState(0);
  const [changing, setChanging] = useState(false);
  const [active, setActive] = useState(false);
  const [model, setModel] = useState(MODEL_PROVIDERS[0]);
  const opencode = row.provider === "opencode";
  const cloud = !!connection?.clouds?.length;
  const options = LOGIN_OPTIONS[row.provider] ?? [{ label: "Browser sign-in", action: "Sign in", detail: `Sign in through ${f.name}'s CLI.` }];
  const [draft, setDraft] = useState<Method | null>(null);
  const current = draft ?? method ?? "sign_in";
  const busy = lock.busy || active;
  const onLoginActive = useCallback((value: boolean) => {
    setActive(value);
    onActive(value);
  }, [onActive]);
  const select = async (next: Method, i = 0) => {
    if (await choose(next)) {
      setDraft(next === "sign_in" ? null : next);
      if (next === "sign_in" && i !== login) setChanging(true);
      setLogin(i);
    }
  };
  return (
    <div className="flex min-h-[124px] flex-col text-sm sm:pl-[36px]">
      <div className="-ml-2.5 flex min-h-7 flex-wrap gap-0.5" role="radiogroup" aria-label={`How to sign in to ${f.name}`}>
        {options.map((option, i) => <button key={option.label} type="button" role="radio" className={segment(current === "sign_in" && login === i)} aria-checked={current === "sign_in" && login === i} disabled={busy} onClick={() => void select("sign_in", i)}>{option.label}</button>)}
        <button type="button" role="radio" className={segment(current === "api_key")} aria-checked={current === "api_key"} disabled={busy} onClick={() => void select("api_key")}>{row.provider === "antigravity" ? "Gemini API key" : "API key"}</button>
        {cloud && <button type="button" role="radio" className={segment(current === "cloud")} aria-checked={current === "cloud"} disabled={busy} onClick={() => void select("cloud")}>Your cloud</button>}
      </div>
      {error && <p className={notice} role="alert">{error}</p>}
      {opencode && current !== "sign_in" && <ModelProviderPicker value={model.id} disabled={busy} onChange={(id) => {
        const next = MODEL_PROVIDERS.find((m) => m.id === id) ?? MODEL_PROVIDERS[0];
        setModel(next);
        if (next.cloud && cloud) void select("cloud");
      }} />}
      {current === "sign_in" && <ToolSignIn key={login} row={row} lead={lead} option={options[login]} isReady={browserSignInReady(row, connection)} startedBefore={startedBefore} prepare={() => choose("sign_in")} check={check}
        openUrl={openUrl} onActive={onLoginActive} locked={lock.busy} changing={changing} setChanging={setChanging} />}
      {current === "api_key" && (opencode && !model.key ? <p className={fine}>{model.name} connects through your cloud.</p> : (
        <ApiKeyPaste key={opencode ? model.id : row.provider} client={client} provider={row.provider}
          expect={(opencode ? model.key : undefined) ?? PROVIDER_KEYS[row.provider]?.[0] ?? "ANTHROPIC_API_KEY"}
          keys={keys} openUrl={openUrl} lock={lock}
          readiness={{ connection: connection?.method === "api_key" ? connection : null, onChanged: onConnection }}
          onSaved={(_, _last4, c) => { if (c) onConnection(c); }} />
      ))}
      {current === "cloud" && cloud && <CloudSetup client={client} provider={row.provider} name={f.name} route={opencode ? model.cloud : undefined}
        openUrl={openUrl} lock={lock} onSaved={onConnection} onSignedIn={(_route, c) => { if (c) onConnection(c); }} />}
    </div>
  );
}

function ToolRow({ row, isReady, open, install, skipped, onOpen, onInstall, onInstallAgain, onSkip, active, onActive, ...setup }: Omit<Parameters<typeof ToolSetup>[0], "onActive"> & {
  isReady: boolean;
  open: boolean;
  install?: Install;
  skipped: boolean;
  onOpen(): void;
  onInstall(): void;
  onInstallAgain(): void;
  onSkip(): void;
  active: boolean;
  onActive(provider: string, active: boolean): void;
}) {
  const f = factsOf(row);
  const installed = connected(row);
  const [log, setLog] = useState(false);
  const updateActive = useCallback((value: boolean) => onActive(row.provider, value), [onActive, row.provider]);
  const running = install?.status === "starting" || install?.status === "running";
  const signInStatus = setup.method === "api_key" || setup.method === "cloud" ? "Needs setup" :
    row.signed_in === null ? "Sign-in unconfirmed" : "Not signed in";
  const status = isReady ? "Ready" : installed ? signInStatus : skipped ? "Not installed" :
    install?.status === "failed" ? "Install failed" : install?.status === "done" ? "Checking install…" : running ? "Installing" : "Waiting to install";

  return (
    <section className="relative" aria-label={f.name} data-testid={`onb-tool-${row.provider}`} data-ready={isReady}>
      <div className={toolLine}>
        <BrandMark name={row.provider} />
        <h2 className="whitespace-nowrap font-medium" title={row.path ?? undefined}>{f.name}</h2>
        <p className="min-w-0 flex-1 truncate text-[13px] text-ink-3">{running && `Running ${f.maker}’s installer`}</p>
        <span className={`inline-flex shrink-0 items-center gap-1.5 whitespace-nowrap text-xs font-medium ${isReady ? "text-pass" : "text-ink-3"}`}>{isReady && <span aria-hidden>✓</span>}{status}</span>
        {installed ? (
          <button type="button" className={rowAction} aria-expanded={open} disabled={setup.lock.busy || active} onClick={onOpen}>{open ? "Close" : isReady ? "Change" : "Sign in"}</button>
        ) : skipped ? (
          <button type="button" className={rowAction} onClick={onInstall}>Install</button>
        ) : install ? (
          <button type="button" className={rowAction} aria-expanded={log || install.status === "failed"} disabled={install.status === "failed"} onClick={() => setLog((show) => !show)}>{log ? "Hide log" : "Show log"}</button>
        ) : <span className="w-[72px] shrink-0" />}
      </div>
      {running && !log && <div className="onb-bar absolute inset-x-0 bottom-0 h-0.5 overflow-hidden bg-line" role="progressbar" aria-label={`Installing ${f.name}`}><i /></div>}
      {!installed && install && (log || install.status === "failed") && <InstallCard row={row} install={install} openUrl={setup.openUrl} onRetry={onInstallAgain} onSkip={() => {
        setLog(false);
        onSkip();
      }} />}
      {installed && open && <ToolSetup {...setup} row={row} onActive={updateActive} />}
    </section>
  );
}

function InstallCard({ row, install, openUrl, onRetry, onSkip }: { row: ProviderInstalled; install: Install; openUrl: OpenUrl; onRetry(): void; onSkip(): void }) {
  const f = factsOf(row);
  return (
    <ProgressCard
      label={`Installing ${f.name}`}
      testId={`onb-install-${row.provider}`}
      title={
        <>
          <BrandMark name={row.provider} />
          <span className="font-semibold">{f.name}</span>
          <span className="text-sm text-ink-3">{f.maker}'s installer</span>
        </>
      }
      status={install.status === "starting" ? "running" : install.status}
      lines={install.lines}
      failure={{ headline: "Install failed.", message: plain(install.error ?? "") }}
      onRetry={onRetry}
      other={{ label: "Skip for now", onClick: onSkip }}
    >
      <dl className="grid grid-cols-[96px_1fr] gap-x-s2 gap-y-1 text-sm">
        {f.installer.label && (
          <>
            <dt className="text-ink-3">From</dt>
            <dd>
              <button type="button" className={link} onClick={() => void openUrl(f.installer.url).catch(() => undefined)}>
                {f.installer.label}
              </button>{" "}
              <span className="text-ink-2">· {f.maker}'s official installer, run as-is</span>
            </dd>
          </>
        )}
        <dt className="text-ink-3">Into</dt>
        <dd className="text-ink-2">Where {f.maker}'s installer always puts it; {f.name} keeps itself up to date</dd>
        {f.license.label && (
          <>
            <dt className="text-ink-3">License</dt>
            <dd>
              <button type="button" className={link} onClick={() => void openUrl(f.license.url).catch(() => undefined)}>
                {f.license.label}
              </button>{" "}
              <span className="text-ink-2">· installing accepts these with {f.maker}; brindle isn't a party to them</span>
            </dd>
          </>
        )}
      </dl>
    </ProgressCard>
  );
}

/* ---- The flow. ---- */

/* Setup offers only the tools it can sign in to; the others are set up in Settings. */
const signsIn = (row: ProviderInstalled) => (LOGIN_PROVIDERS as readonly string[]).includes(row.provider);

export function Onboarding({ client, providers, openUrl, pickFolder, onDone }: OnboardingProps) {
  const [step, setStep] = useState<Step>("loading");
  const [rows, setRows] = useState(() => providers.filter(signsIn));
  const [picks, setPicks] = useState(() => providers.filter((r) => signsIn(r) && connected(r)).map((r) => r.provider));
  const [open, setOpen] = useState<string[]>([]);
  const [skipped, setSkipped] = useState<string[]>([]);
  const [active, setActive] = useState<Record<string, boolean>>({});
  const [connections, setConnections] = useState<Record<string, ProviderConnection>>({});
  // A browser login can finish after leaving this step. If the user explicitly
  // starts another, replace the earlier terminal so it uses the current method.
  const startedLogins = useRef(new Set<string>());
  const [errors, setErrors] = useState<Record<string, string>>({});
  const [keys, setKeys] = useState<KeyInfo[] | null>(null);
  const [level, setLevel] = useState<string>();
  const [refreshError, setRefreshError] = useState<string | null>(null);
  const reads = useRef(0);
  const applied = useRef<{ at: number; rows: ProviderInstalled[] | null }>({ at: 0, rows: providers });
  const connectionReads = useRef<Record<string, number>>({});

  const putConnection = (provider: string, connection: ProviderConnection) => {
    connectionReads.current[provider] = (connectionReads.current[provider] ?? 0) + 1;
    setConnections((all) => ({ ...all, [provider]: connection }));
  };
  const reload = useCallback(async () => {
    const at = ++reads.current;
    try {
      const got = (await client.providersInstalled()).filter(signsIn);
      if (at >= applied.current.at) {
        applied.current = { at, rows: got };
        setRows(got);
        setRefreshError(null);
        for (const { provider } of got) {
          const read = (connectionReads.current[provider] ?? 0) + 1;
          connectionReads.current[provider] = read;
          void client.providerConnection(provider).then(
            (c) => { if (connectionReads.current[provider] === read) setConnections((all) => ({ ...all, [provider]: c })); },
            () => undefined,
          );
        }
      }
      return applied.current.rows;
    } catch (e) {
      if (at >= applied.current.at) {
        applied.current = { at, rows: null };
        setRefreshError(plain(e instanceof Error ? e.message : String(e)));
      }
      throw e;
    }
  }, [client]);

  const afterSignIn = useCallback(() => setStep("connect"), []);
  useEffect(() => {
    let live = true;
    client.account().then(
      (a) => live && (a.signed_in ? afterSignIn() : setStep("signin")),
      () => live && afterSignIn(),
    );
    return () => { live = false; };
  }, [client, afterSignIn]);

  useEffect(() => {
    if (step === "connect" || step === "provider-signin") void reload().catch(() => undefined);
    if (step !== "connect") return;
    client.config().then((c) => setKeys(c.keys), () => setKeys([]));
  }, [step, reload, client]);

  // A provider's route or key write owns its row until the daemon answers.
  const writing = useRef<Record<string, number>>({});
  const [busyRows, setBusyRows] = useState<string[]>([]);
  const lockOf = (p: string): Lock => ({
    busy: (writing.current[p] ?? 0) > 0,
    run: async <T,>(work: () => Promise<T>): Promise<T> => {
      writing.current[p] = (writing.current[p] ?? 0) + 1;
      setBusyRows(Object.keys(writing.current));
      try {
        return await work();
      } finally {
        if (--writing.current[p] === 0) delete writing.current[p];
        setBusyRows(Object.keys(writing.current));
      }
    },
  });
  const choose = async (p: string, method: Method) => {
    const lock = lockOf(p);
    if (lock.busy) return false;
    setErrors(({ [p]: _, ...rest }) => rest);
    // An explicit browser login must take precedence over keys in auto mode.
    if (method === "sign_in" && connections[p]?.method !== "sign_in") {
      try {
        putConnection(p, await lock.run(() => client.setProviderConnection(p, { method: "sign_in" })));
      } catch (e) {
        setErrors((all) => ({ ...all, [p]: plain(e instanceof Error ? e.message : String(e)) }));
        return false;
      }
    }
    return true;
  };
  const methodOf = (p: string): Method | null => {
    const saved = connections[p]?.method;
    return saved === "sign_in" || saved === "api_key" || saved === "cloud" ? saved : null;
  };
  const ready = (row: ProviderInstalled) => {
    if (!connected(row)) return false;
    const c = connections[row.provider];
    const method = methodOf(row.provider);
    if (method === "api_key" || method === "cloud") return c?.method === method && c.ready?.ok === true;
    // A usable automatic or organization-managed route counts for setup.
    // Only the Google panel requires readiness on an explicit sign-in route.
    if (row.provider === "antigravity" && (c?.method === "auto" || c?.method === "org")) {
      return signedIn(row) && c.ready?.ok === true;
    }
    return browserSignInReady(row, c);
  };
  const checkSignIn = async (provider: string) => {
    // A rejected Google connection stays pending even if the install probe sees a key.
    const connection = provider === "antigravity" ? await client.providerConnection(provider) : undefined;
    const current = (await reload())?.find((row) => row.provider === provider);
    return !!current && browserSignInReady(current, connection);
  };
  const finished = rows.some(ready);
  useEffect(() => {
    if (finished) markOnboarded();
  }, [finished]);

  const { installs, start, forget } = useInstalls(client, () => void reload().catch(() => undefined));
  const selected = rows.filter((row) => picks.includes(row.provider));
  const queue = selected.filter((row) => !connected(row) && !skipped.includes(row.provider));
  // The daemon runs the makers' installers in order, while sign-in has its own terminal.
  useEffect(() => {
    if (step !== "provider-signin" || Object.values(installs).some((i) => i.status === "running" || i.status === "starting") ||
        queue.some((r) => installs[r.provider]?.status === "failed")) return;
    const next = queue.find((r) => !installs[r.provider]);
    if (next) void start(next.provider);
  }, [step, queue, installs, start]);

  const updateActive = useCallback((provider: string, value: boolean) => {
    setActive((all) => !!all[provider] === value ? all : { ...all, [provider]: value });
  }, []);
  const { reload: reloadRepos } = useSessions();
  const picked = async (repo: string) => {
    await reloadRepos().catch(() => undefined);
    onDone({ screen: "new", repo });
  };
  const refreshProblem = refreshError && <div className={notice} role="alert" data-testid="onb-refresh-failed">
    Couldn't read your tools again: {refreshError}{" "}
    <button type="button" className={button} onClick={() => void reload().catch(() => undefined)}>Retry</button>
  </div>;
  const go = (label: string, action: () => void, disabled = false, primary = true) => <button type="button" className={`${primary ? mainTone : button} h-8 w-[156px] justify-center px-2 sm:w-[176px]`} onClick={action} disabled={disabled}>{label}</button>;
  const results = [
    selected.length > 1 ? `${selected.length} tools` : selected[0] && factsOf(selected[0]).name,
    { text: `${selected.filter(ready).length} of ${selected.length} ready`, open: !selected.some(ready) },
    level,
  ];

  switch (step) {
    case "loading":
      return <Starting />;
    case "signin":
      return <BrindleSignIn client={client} openUrl={openUrl} onSignedIn={afterSignIn} />;
    case "connect": {
      const installLabel = queue.length === 1 ? factsOf(queue[0]).name : `${queue.length} tools`;
      return (
        <Frame step="connect" title="Choose your coding tools" lede="brindle runs them for you. You can add others later in Settings."
          footerNote={!selected.length ? "Pick at least one." : undefined}
          footer={go(queue.length ? `Install ${installLabel}` : "Continue", () => {
            const first = selected.find((r) => connected(r) && !ready(r));
            if (first) setOpen((all) => all.includes(first.provider) ? all : [...all, first.provider]);
            setStep("provider-signin");
          }, !selected.length || !!refreshError)}>
          <div className="@container mt-6 divide-y divide-line border-y border-line">
            {rows.map((r) => {
              const f = factsOf(r);
              const on = picks.includes(r.provider);
              const here = connected(r);
              return (
                <button key={r.provider} type="button" role="checkbox" aria-checked={on} className={`group ${toolLine} w-full text-left focus-visible:outline-2`}
                  onClick={() => {
                    setPicks((all) => all.includes(r.provider) ? all.filter((p) => p !== r.provider) : [...all, r.provider]);
                    setSkipped((all) => all.filter((p) => p !== r.provider));
                  }}>
                  <span aria-hidden className={`grid size-4 shrink-0 place-items-center rounded-[3px] border text-[11px] font-bold ${on ? "border-ink bg-ink text-canvas" : "border-line-strong text-transparent group-hover:border-ink-3"}`}>✓</span>
                  <BrandMark name={r.provider} />
                  <span className={`w-[120px] shrink-0 whitespace-nowrap font-medium ${on ? "" : "text-ink-2"}`}>{f.name}</span>
                  {/* The description shows whole or not at all. */}
                  <span className="hidden min-w-0 flex-1 truncate text-[13px] text-ink-3 @min-[600px]:block">{TOOL_DESCRIPTION[r.provider] ?? f.blurb}</span>
                  {/* As wide as the main button below, so its words start where the button does. */}
                  <span className={`ml-auto grid w-[156px] shrink-0 grid-cols-[12px_auto] items-baseline justify-start gap-x-1.5 whitespace-nowrap text-xs font-medium sm:w-[176px] ${here ? "text-pass" : on ? "text-ink-2" : "text-ink-3"}`} title={r.path ?? undefined}>
                    <span aria-hidden className="text-center">{here && "✓"}</span>
                    <span>{here ? `On this ${machine()}` : on ? "Will install" : "Not installed"}</span>
                  </span>
                </button>
              );
            })}
          </div>
          {queue.length > 0 && <p className="mt-3 text-xs text-ink-3">brindle runs each maker’s own installer. Installing accepts the maker’s terms.{" "}
            {queue.map(factsOf).filter((f) => f.license.url).map((f) => <button key={f.name} type="button" className="mr-s1 text-ink-2 underline decoration-line-strong underline-offset-[3px] hover:text-ink" onClick={() => void openUrl(f.license.url).catch(() => undefined)}>{f.license.label}</button>)}
          </p>}
          {refreshProblem}
        </Frame>
      );
    }
    case "provider-signin": {
      const count = selected.filter(ready).length;
      const hasInstalled = selected.some(connected);
      const installing = queue.length > 0 || selected.some((r) => installs[r.provider]?.status === "running" || installs[r.provider]?.status === "starting");
      const held = busyRows.length > 0;
      const back = !held ? () => setStep("connect") : undefined;
      // The tool opened last has the main button; until it is ready, the footer's steps back.
      const lead = open.filter((p) => selected.some((r) => r.provider === p && connected(r))).at(-1);
      const leadPending = selected.some((r) => r.provider === lead && !ready(r));
      const later = hasInstalled && !count && !installing;
      return (
        <Frame step="provider-signin" title="Sign in to your tools" lede="With browser sign-in, brindle never sees your password."
          count={`${count} of ${selected.length} ready`} results={results} onBack={back}
          footerNote={installing ? "You can sign in to installed tools while this runs." : !hasInstalled ? "Choose a tool to install." : !count ? "Agents can’t run until one tool is signed in. Setup will open again next time." : count < selected.length ? "Finish signing in later in Settings." : undefined}
          footer={go(!hasInstalled && !installing ? "Choose tools" : later ? "Sign in later" : "Continue",
            () => setStep(hasInstalled ? "permissions" : "connect"), installing || held || !!refreshError, !later && !leadPending)}>
          <div className="mt-6 divide-y divide-line border-y border-line">
            {selected.map((r) => (
              <ToolRow key={r.provider} row={r} lead={r.provider === lead} isReady={ready(r)} open={open.includes(r.provider)} client={client}
                install={installs[r.provider]} skipped={skipped.includes(r.provider)}
                onOpen={() => setOpen((all) => all.includes(r.provider) ? all.filter((p) => p !== r.provider) : [...all, r.provider])}
                onInstallAgain={() => void start(r.provider)}
                onInstall={() => setSkipped((all) => all.filter((p) => p !== r.provider))}
                onSkip={() => {
                  forget(r.provider);
                  setSkipped((all) => [...all, r.provider]);
                }}
                method={methodOf(r.provider)} connection={connections[r.provider]} error={errors[r.provider]} keys={keys}
                openUrl={openUrl} lock={lockOf(r.provider)} choose={(method) => choose(r.provider, method)}
                check={() => checkSignIn(r.provider)}
                startedBefore={() => {
                  const had = startedLogins.current.has(r.provider);
                  startedLogins.current.add(r.provider);
                  return had;
                }}
                onConnection={(c) => putConnection(r.provider, c)} active={!!active[r.provider]} onActive={updateActive} />
            ))}
          </div>
          {refreshProblem}
        </Frame>
      );
    }
    case "permissions":
      return <Permissions client={client} results={results} onNext={(applied) => { if (applied) setLevel(applied); setStep("project"); }} onBack={() => setStep("provider-signin")} onTools={() => setStep("connect")} />;
    case "project":
      return (
        <Project client={client} pickFolder={pickFolder} openUrl={openUrl} ready={finished} results={results} onBack={() => setStep("permissions")}
          onPicked={(repo) => picked(repo.repo_root)} onStarted={(root, repo) => onDone({ screen: "session", root, repo, launched: true })} />
      );
  }
}
