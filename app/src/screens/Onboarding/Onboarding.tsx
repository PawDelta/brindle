import { reportFunnelStep } from "../../api/activePing";
import { useCallback, useEffect, useRef, useState, type KeyboardEvent, type ReactNode } from "react";
import type { DaemonClient, KeyInfo, PermissionPreset, ProviderConnection, ProviderInstalled } from "../../api/client";
import type { OpenUrl, PickFolder } from "../../api/open";
import { plain } from "../../api/wording";
import { machine, onMac } from "../../lib/platform";
import { ProgressCard } from "../../components/ProgressCard";
import { ProjectPicker } from "../../components/ProjectPicker";
import { ApiKeyPaste, CloudSetup, MODEL_PROVIDERS, ModelProviderPicker, PROVIDER_KEYS, type Lock, type Method } from "../../components/ProviderConnect";
import { SignInDetails, useProviderSignIn } from "../../components/ProviderSignIn";
import { notice, button, card, field, mainTone, quiet } from "../../components/ui";
import type { Route } from "../../routes";
import { useSessions } from "../../store/sessions";
import { useJob } from "../Branch/useJob";
import { Frame, Spinner } from "./Frame";
import { connected, factsOf, markOnboarded, signedIn } from "../../api/providers";
import { useInstalls, type Install } from "../../api/providersInstall";
import { Starting } from "./Starting";
import { BrandMark } from "../../components/BrandMark";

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

const toolLine = "flex min-h-13 items-center gap-s1 py-1 sm:gap-s2";
const rowAction = `${button} w-[76px] shrink-0 justify-center px-1`;

function browserSignInReady(row: ProviderInstalled, connection?: ProviderConnection) {
  // Antigravity's install probe also reports true for an exported Gemini key.
  // The explicit sign-in connection probes for Google credentials without it.
  return signedIn(row) && (row.provider === "antigravity"
    ? connection?.method === "sign_in" && connection.ready?.ok === true
    : connection?.ready?.ok !== false);
}

function ToolSignIn({ row, option, prepare, check, openUrl, onActive, locked, isReady, startedBefore, changing, setChanging }: {
  row: ProviderInstalled;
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
  const canReplace = row.provider !== "antigravity";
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
    <div className="flex flex-col gap-s1" data-testid="onb-provider-signin" data-phase={phase.kind}>
      <form className="grid min-h-9 grid-cols-[minmax(0,1fr)_minmax(148px,168px)] items-start gap-s1" onSubmit={(e) => {
        e.preventDefault();
        if (phase.kind === "code" && code.trim()) void answer(phase.terminal, code.trim()).then((sent) => sent && setCode(""));
      }}>
        {confirmed ? <span className="text-pass">Signed in</span>
          : phase.kind === "idle" ? <span>{option.detail}</span>
          : phase.kind === "failed" ? <span className="text-fail" role="alert">{plain(phase.message)}</span>
          : phase.kind === "code" ? <input className={field} aria-label="Code from the browser" placeholder={phase.prompt} value={code} onChange={(e) => setCode(e.target.value)} />
          : phase.kind === "choose" ? <span>{phase.question}</span>
          : phase.kind === "waiting" && deviceCode && option.method === "device" ? <span>Enter <strong className="select-all font-mono">{deviceCode}</strong> on the sign-in page.</span>
          : <span className="inline-flex items-center gap-s1" role="status"><Spinner />{phase.kind === "checking" ? "Confirming your sign-in…" : option.method === "device" ? "Waiting for device sign-in…" : "Waiting for the browser…"}</span>}
        {(!confirmed || canReplace) && <button type={phase.kind === "code" ? "submit" : "button"}
          className={`${confirmed || (active && phase.kind !== "failed" && phase.kind !== "code") ? button : mainTone} h-8`}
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
      <div className="flex min-h-8 flex-wrap items-center gap-s1">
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

function ToolSetup({ client, row, method, connection, error, keys, openUrl, lock, choose, check, onConnection, onActive, startedBefore }: {
  client: DaemonClient;
  row: ProviderInstalled;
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
    <div className="flex flex-col gap-s1 pb-s1 text-sm sm:pl-[36px]">
      <div className="flex flex-wrap gap-1" role="radiogroup" aria-label={`How to sign in to ${f.name}`}>
        {options.map((option, i) => <button key={option.label} type="button" role="radio" className={current === "sign_in" && login === i ? mainTone : button} aria-checked={current === "sign_in" && login === i} disabled={busy} onClick={() => void select("sign_in", i)}>{option.label}</button>)}
        <button type="button" role="radio" className={current === "api_key" ? mainTone : button} aria-checked={current === "api_key"} disabled={busy} onClick={() => void select("api_key")}>{row.provider === "antigravity" ? "Gemini API key" : "API key"}</button>
        {cloud && <button type="button" role="radio" className={current === "cloud" ? mainTone : button} aria-checked={current === "cloud"} disabled={busy} onClick={() => void select("cloud")}>Your cloud</button>}
      </div>
      {error && <p className={notice} role="alert">{error}</p>}
      {opencode && current !== "sign_in" && <ModelProviderPicker value={model.id} disabled={busy} onChange={(id) => {
        const next = MODEL_PROVIDERS.find((m) => m.id === id) ?? MODEL_PROVIDERS[0];
        setModel(next);
        if (next.cloud && cloud) void select("cloud");
      }} />}
      {current === "sign_in" && <ToolSignIn key={login} row={row} option={options[login]} isReady={browserSignInReady(row, connection)} startedBefore={startedBefore} prepare={() => choose("sign_in")} check={check}
        openUrl={openUrl} onActive={onLoginActive} locked={lock.busy} changing={changing} setChanging={setChanging} />}
      {current === "api_key" && (opencode && !model.key ? <p className={fine}>{model.name} connects through your cloud.</p> : (
        <ApiKeyPaste key={opencode ? model.id : row.provider} client={client} provider={row.provider}
          expect={(opencode ? model.key : undefined) ?? PROVIDER_KEYS[row.provider]?.[0] ?? "ANTHROPIC_API_KEY"}
          keys={keys} openUrl={openUrl} lock={lock}
          readiness={{ connection: connection?.method === "api_key" ? connection : null, onChanged: onConnection }}
          onSaved={(_, _last4, c) => { if (c) onConnection(c); }} />
      ))}
      {current === "cloud" && cloud && <CloudSetup client={client} provider={row.provider} name={f.name} route={opencode ? model.cloud : undefined}
        openUrl={openUrl} lock={lock} onSignedIn={(_route, c) => { if (c) onConnection(c); }} />}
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
        <div className="min-w-0 flex-1">
          <h2 className="font-semibold">{f.name}</h2>
          {running && <p className={fine}>Running {f.maker}’s installer</p>}
          {installed && row.path && <p className={`${fine} truncate`} title={row.path}>{install?.status === "done" ? "Installed at" : "Found at"} {row.path}{row.version && ` · ${row.version}`}</p>}
        </div>
        <span className={`w-[96px] shrink-0 text-right text-xs ${isReady ? "text-pass" : "text-ink-3"}`}>{status}</span>
        {installed ? (
          <button type="button" className={rowAction} aria-expanded={open} disabled={setup.lock.busy || active} onClick={onOpen}>{open ? "Close" : isReady ? "Change" : "Sign in"}</button>
        ) : skipped ? (
          <button type="button" className={rowAction} onClick={onInstall}>Install</button>
        ) : install ? (
          <button type="button" className={rowAction} aria-expanded={log || install.status === "failed"} disabled={install.status === "failed"} onClick={() => setLog((show) => !show)}>{log ? "Hide log" : "Show log"}</button>
        ) : <span className="w-[76px] shrink-0" />}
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

/* ---- Permissions: how much the agents do on their own (design/setup-presets.html). ---- */

interface PresetCopy {
  preset: PermissionPreset;
  name: string;
  who: string;
  runs: string;
  asks: string;
  blocked: string;
  /* Of 4: how many bars of the interruptions meter are lit. */
  bars: number;
  often: string;
  note: string;
}

const PRESETS: PresetCopy[] = [
  {
    preset: "autonomous",
    name: "Autonomous",
    who: "Agents work start to finish without stopping. Best for most people: you review the result, not every step.",
    runs: "Anything no rule covers: reading, writing and editing files, running commands, fetching, pushing to work branches",
    asks: "Pushing into your default branch (remembered answers can last), pushing into release/* (every time)",
    blocked: "Force pushes, deleting the root or home folder, reading credential files (~/.ssh, ~/.aws, .env)",
    bars: 1,
    often: "rarely",
    note: "With Autonomous, brindle also groups similar requests (for example every push into your default branch) so one answer covers them all.",
  },
  {
    preset: "permissive",
    name: "Permissive",
    who: "Files in the worktree and everyday tools run freely; other requests ask, and you can remember the answer.",
    runs: "Reading tracked files, reading, writing and editing files in the worktree, everyday dev tools (npm, uv, pytest, docker, gh...), checks, read-only commands",
    asks: "Other commands, files outside the worktree, pushes, web and connected tools; pushing into release/* every time",
    blocked: "Force pushes, deleting the root or home folder, reading credential files",
    bars: 2,
    often: "sometimes",
    note: "Permissive asks for other commands, files outside the worktree and pushes. Remembered answers stop repeat questions.",
  },
  {
    preset: "standard",
    name: "Standard",
    who: "Agents read and run everyday tools freely but ask before writing or editing files directly. Good while you're getting to know brindle.",
    runs: "Reading tracked files, everyday dev tools (npm, uv, pytest, docker, gh...; these can change files), checks",
    asks: "Direct file writes and edits, other commands, pushes, web and tool access; pushing into release/* every time",
    blocked: "Force pushes, deleting the root or home folder, reading credential files",
    bars: 3,
    often: "often",
    note: "Standard pauses agents often. If they stall, switch to Autonomous in Settings → Permissions, or allow the noisiest rules there.",
  },
  {
    preset: "secure",
    name: "Secure",
    who: "For sensitive code: almost everything asks, approvals last at most 15 minutes, and anything no rule covers is denied.",
    runs: "Reading tracked files",
    asks: "Every write, edit, command, fetch and push (remembered for at most 15 minutes); pushing into release/* every time",
    blocked: "Force pushes, deleting the root or home folder, credential files, anything no rule covers",
    bars: 4,
    often: "constantly",
    note: "Secure pauses agents on almost every step and denies anything no rule covers. Expect to approve requests often.",
  },
];

function PresetCard({ copy, on, disabled, buttonRef, onPick, onKey }: { copy: PresetCopy; on: boolean; disabled: boolean; buttonRef(el: HTMLButtonElement | null): void; onPick(): void; onKey(e: KeyboardEvent<HTMLButtonElement>): void }) {
  return (
    <button
      ref={buttonRef}
      type="button"
      role="radio"
      aria-checked={on}
      disabled={disabled}
      tabIndex={on ? 0 : -1}
      data-testid={`onb-preset-${copy.preset}`}
      className={`${card} flex flex-col items-stretch gap-s1 p-s2 text-left aria-checked:border-pass aria-checked:bg-here`}
      onClick={onPick}
      onKeyDown={onKey}
    >
      <span className="flex items-center gap-s1">
        <span aria-hidden className={`size-[18px] shrink-0 rounded-full border-2 ${on ? "border-pass bg-pass shadow-[inset_0_0_0_4px_var(--surface)]" : "border-line-strong"}`} />
        <span className="text-base font-semibold">{copy.name}</span>
        {copy.preset === "autonomous" && <span className="ml-auto rounded-sm bg-surface-2 px-1.5 py-0.5 text-[10px] font-semibold tracking-wide text-ink">RECOMMENDED</span>}
      </span>
      <span className="text-[13px] text-ink-2">{copy.who}</span>
      <span className="grid gap-1 border-t border-line pt-s1 text-[13px]">
        {(
          [
            ["Runs on its own", copy.runs, "text-pass"],
            ["Asks you", copy.asks, "text-ink"],
            ["Blocked", copy.blocked, "text-fail"],
          ] as const
        ).map(([k, v, tone]) => (
          <span key={k} className="grid grid-cols-[96px_1fr] gap-s1">
            <span className={`pt-0.5 text-[11px] font-semibold uppercase tracking-wide ${tone}`}>{k}</span>
            <span className="text-ink-2">{v}</span>
          </span>
        ))}
      </span>
      <span className="flex items-center gap-s1 text-xs text-ink-3">
        Interruptions
        <span aria-hidden className="flex gap-[3px]">
          {[1, 2, 3, 4].map((n) => (
            <i key={n} className={`h-1.5 w-3.5 rounded-sm ${n <= copy.bars ? "bg-fail" : "bg-line-strong"}`} />
          ))}
        </span>
        {copy.often}
      </span>
    </button>
  );
}

/* Continue applies the choice (PUT /permissions/preset); Skip for now keeps the
   existing policy. Read it before offering a choice so CLI settings are respected. */
export function Permissions({ client, onNext, onBack, onTools }: { client: DaemonClient; onNext(): void; onBack?(): void; onTools?(): void }) {
  const [choice, setChoice] = useState<PermissionPreset | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const refs = useRef<Record<string, HTMLButtonElement | null>>({});
  const copy = PRESETS.find((p) => p.preset === choice) ?? PRESETS[0];

  useEffect(() => {
    let live = true;
    client.permissions().then(
      (policy) => {
        if (live) setChoice(PRESETS.find((p) => p.preset === policy.preset)?.preset ?? "autonomous");
      },
      () => {
        if (live) onNext();
      },
    );
    return () => {
      live = false;
    };
    // The destination belongs to this visit; changing it must not restart the read.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [client]);

  const move = (from: number, step: number) => {
    const next = PRESETS[(from + step + PRESETS.length) % PRESETS.length];
    setChoice(next.preset);
    refs.current[next.preset]?.focus();
  };
  const apply = async () => {
    if (choice === null) return;
    setBusy(true);
    setError(null);
    try {
      await client.setPermissionPreset(choice);
      onNext();
    } catch (e) {
      setError(plain(e instanceof Error ? e.message : String(e)));
      setBusy(false);
    }
  };

  if (choice === null) return <Starting />;
  return (
    <Frame standalone={!onBack} step="permissions" kicker="Permissions" title="How much should your agents do on their own?" lede="Agents stop and wait whenever they need your permission. Pick how often that happens. You can change this, and edit or remove any rule it adds, in Settings → Permissions."
      onBack={busy ? undefined : onBack} onTools={busy ? undefined : onTools} footerNote="Nothing is locked in. Every rule a preset adds can be edited or removed later." footer={
      <div className="flex justify-end gap-s1">
        <button type="button" className={quiet} disabled={busy} onClick={onNext}>
          Skip for now
        </button>
        <button type="button" className={big} disabled={busy} onClick={() => void apply()}>
          Continue with {copy.name}
        </button>
      </div>
    }>
      <div className="mt-s1 grid gap-s2 sm:grid-cols-2" role="radiogroup" aria-label="Permission preset">
        {PRESETS.map((p, i) => (
          <PresetCard
            key={p.preset}
            copy={p}
            on={p.preset === choice}
            disabled={busy}
            buttonRef={(el) => void (refs.current[p.preset] = el)}
            onPick={() => setChoice(p.preset)}
            onKey={(e) => {
              const d = ({ ArrowRight: 1, ArrowDown: 1, ArrowLeft: -1, ArrowUp: -1 } as Record<string, number>)[e.key];
              if (!d) return;
              e.preventDefault();
              move(i, d);
            }}
          />
        ))}
      </div>
      <p className="flex items-start gap-s1 rounded-md bg-canvas-2 px-s2 py-s1 text-[13px] text-ink-2" data-testid="onb-preset-note">
        <span aria-hidden className="text-ink">◇</span>
        {copy.note}
      </p>
      {error && (
        <p className={notice} role="alert">
          Couldn't apply {copy.name}: {error}
        </p>
      )}
    </Frame>
  );
}

/* ---- The flow. ---- */

export function Onboarding({ client, providers, openUrl, pickFolder, onDone }: OnboardingProps) {
  const [step, setStep] = useState<Step>("loading");
  const [rows, setRows] = useState(providers);
  const [picks, setPicks] = useState(() => providers.filter(connected).map((r) => r.provider));
  const [open, setOpen] = useState<string[]>([]);
  const [skipped, setSkipped] = useState<string[]>([]);
  const [active, setActive] = useState<Record<string, boolean>>({});
  const [connections, setConnections] = useState<Record<string, ProviderConnection>>({});
  // A browser login can finish after leaving this step. If the user explicitly
  // starts another, replace the earlier terminal so it uses the current method.
  const startedLogins = useRef(new Set<string>());
  const [errors, setErrors] = useState<Record<string, string>>({});
  const [keys, setKeys] = useState<KeyInfo[] | null>(null);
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
      const got = await client.providersInstalled();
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
  const go = (label: string, action: () => void, disabled = false) => <button type="button" className={`${big} min-h-8 w-[156px] justify-center sm:w-[176px]`} onClick={action} disabled={disabled}>{label}</button>;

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
          <div className="mt-s1 divide-y divide-line border-y border-line">
            {rows.map((r) => {
              const f = factsOf(r);
              const on = picks.includes(r.provider);
              return (
                <button key={r.provider} type="button" role="checkbox" aria-checked={on} className={`${toolLine} w-full text-left hover:bg-here focus-visible:outline-2`}
                  onClick={() => {
                    setPicks((all) => all.includes(r.provider) ? all.filter((p) => p !== r.provider) : [...all, r.provider]);
                    setSkipped((all) => all.filter((p) => p !== r.provider));
                  }}>
                  <span aria-hidden className={`grid size-4 shrink-0 place-items-center rounded border text-xs ${on ? "border-pass text-pass" : "border-line-strong text-transparent"}`}>✓</span>
                  <BrandMark name={r.provider} />
                  <span className="min-w-0 flex-1 font-semibold sm:flex-none">{f.name}</span>
                  <span className="hidden min-w-0 flex-1 text-sm text-ink-3 sm:block">{TOOL_DESCRIPTION[r.provider] ?? f.blurb}</span>
                  <span className={`${fine} w-[84px] shrink-0 text-right`} title={r.path ?? undefined}>{connected(r) ? `On this ${machine()}` : on ? "Will install" : "Not installed"}</span>
                </button>
              );
            })}
          </div>
          {queue.length > 0 && <p className={fine}>brindle runs each maker’s own installer. Installing accepts the maker’s terms.{" "}
            {queue.map(factsOf).filter((f) => f.license.url).map((f) => <button key={f.name} type="button" className={`${link} mr-s1`} onClick={() => void openUrl(f.license.url).catch(() => undefined)}>{f.license.label}</button>)}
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
      return (
        <Frame step="provider-signin" title="Sign in to your tools" lede="With browser sign-in, brindle never sees your password."
          count={`${count} of ${selected.length} ready`} onBack={back}
          footerNote={installing ? "You can sign in to installed tools while this runs." : !hasInstalled ? "Choose a tool to install." : !count ? "Setup will open again next time so you can finish signing in." : count < selected.length ? "Finish signing in later in Settings." : undefined}
          footer={go(!hasInstalled && !installing ? "Choose tools" : !count && !installing ? "Sign in later" : "Continue",
            () => setStep(hasInstalled ? "permissions" : "connect"), installing || held || !!refreshError)}>
          <div className="mt-s1 divide-y divide-line border-y border-line">
            {selected.map((r) => (
              <ToolRow key={r.provider} row={r} isReady={ready(r)} open={open.includes(r.provider)} client={client}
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
      return <Permissions client={client} onNext={() => setStep("project")} onBack={() => setStep("provider-signin")} onTools={() => setStep("connect")} />;
    case "project":
      return (
        <Frame step="project" kicker="Ready" title="Pick a project" lede={`The folder brindle works in: one on this ${machine()}, or a repository to clone. Your first session starts there.`}>
          <ProjectPicker client={client} pickFolder={pickFolder} offerGithub openUrl={openUrl} onPicked={(repo) => void picked(repo.repo_root)} />
          {onMac() && <p className={fine}>
            macOS may ask for your permission when brindle opens a project: to let its engine, which can appear as python3, into a folder in Documents, Desktop or Downloads, or to install Apple's command line tools for git. brindle can't work in the project without them.
          </p>}
        </Frame>
      );
  }
}
