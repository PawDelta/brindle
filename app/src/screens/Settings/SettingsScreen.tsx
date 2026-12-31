/* Settings: everything the person sets, in one place behind the sidebar's
   account entry, as tabs (routes.ts SETTINGS_TABS; the older Account and
   Project settings routes open it on their tab): Account (the plan,
   sign-in and spend: screens/Account AccountPanel), Usage (UsagePanel),
   General (appearance, Your settings, editable and saved to
   ~/.brindle/config.json for every project, the doc library's switches and
   the team's export destination), Workers & providers (one row per provider
   CLI, with how it connects, its state and its buttons, and GitHub),
   Permissions (how Claude's permission requests are handled, your
   permission rules, the organization's approvals), Storage, Project (the
   repo's own: RepoSettings in ProjectSettingsScreen.tsx, the same rows with
   where each value comes from, for the session's repo or one picked) and
   About (Engine & health: the engine's version and update, the
   command-line tool, and the doctor as a short health list with a fix
   where the app has one; Staff only; the app's About). A tab's panel mounts on
   its first visit and stays (hidden) after, so work started in it carries on;
   the config, doctor and providers are read once for the screen.

   Providers (design/connect/ step 8, with the owner's final model): brindle
   detects each CLI (GET /v1/providers/installed) and uses it as-is; the CLI
   keeps itself up to date, so there is nothing here about updates. A row
   says where the CLI was found and its version, or that it isn't
   installed, and whether it is signed in. Connect runs the maker's
   official installer as-is (POST /v1/providers/{p}/install, a job whose
   lines stream into the row's progress card), then the rows are read
   again (the card stays until that look succeeds, with Look again if it
   fails); Sign in is the CLI's own browser login; Remove from brindle
   (DELETE /v1/providers/{p}) turns it off, never uninstalling it, and
   Connect on a provider that is off turns it back on with the copy still
   found (POST /v1/providers/{p}/use-mine), no installer run. The rows and installs are the app's (store/providers), so a problem
   also reaches the sidebar's status line, which opens this section.
   A declarative coding CLI's row (GET /v1/coding-tools) is set up there
   instead of signed in to (CodingToolSetup.tsx).
   Each row also says how the provider connects (GET
   /v1/providers/{p}/connection; components/ProviderConnect): its own
   sign-in (Sign in, Sign out), an API key (••••last4, verified or rejected
   and when, rejected in the fail colour naming the agents it stopped; Test
   POST /v1/keys/{name}/test, Replace, Remove DELETE /v1/keys/{name}) or a
   cloud (the route and its settings, the login's time left; Renew login
   POST .../cloud-sign-in), and Change method offers the three choices
   again. A key the shell exports but brindle doesn't keep is offered for
   Import (POST /v1/keys/{name}/import).

   Your settings (GET /v1/config's `user`, with `overrides` saying which keys
   a project's files set) are edited as a draft and saved with PATCH /v1/config
   (scope user). The Claude
   permission mode is the person's own (GET and PATCH /v1/user-settings) and
   saves as soon as it is picked. Keys show as their last four characters
   only; setting one is pasted into a password field and stored write-only
   (PUT /v1/keys/{name}, routes_actions.put_key): the value never comes back.
   A provider's sign-in is the browser-first card (components/ProviderSignIn,
   POST /v1/providers/{p}/login) and the engine's update the background
   progress card (components/EngineUpgrade: POST /v1/engine/upgrade's job,
   followed on the bus). No terminal is shown anywhere here, and how each
   went comes from the engine's answer or its job events, never from a
   pane. The doctor (GET /v1/doctor) is read once per repo and on demand;
   its update line feeds the engine row (its sign-in lines stay out of the
   health list: the provider rows say that).
   Organization (OrgApprovals.tsx, read only when opened): the organization's
   members, roles and approval limits (/v1/org-permissions). The command-line
   tool's install is the shell's (install_cli, api/tauri.ts): App passes it
   in the app, where the row then says where the link went; in a browser
   tab there is none and the button stays disabled. Staff alone (GET
   /v1/debug's `staff`) get one section before About, Staff only, marked as
   not public: Debug logging, one switch (PUT /v1/debug) for uploading debug
   logs to brindle (api/debug.ts). In the app staff also get App update: one
   Update button that checks this build's feed (a release candidate's rc
   channel) and installs what it finds, then offers a restart. It is how a
   release candidate updates at all: an rc build never checks by itself
   (src-tauri/src/updates.rs). Beside it, staff can install the release
   branch's latest build, before it ships, and restart into it
   (ReleaseBuildUpdate), and go back to stable (Return to stable).
   Storage (Storage.tsx): brindle's disk use by category and the abandoned
   worktrees, each with Clean, and Clean all, asked before anything goes.
   Last, About: the app's version and its license files (About.tsx). */

import { Fragment, useCallback, useContext, useEffect, useId, useMemo, useRef, useState, type ReactNode } from "react";
import type { ClaudePermissionMode, CodingToolChange, CodingToolDTO, Config, DaemonClient, DebugState, DoctorCheck, KeyInfo, Meta, OpenCodePermissionMode, ProviderConnection, ProviderInstalled, UserSettings } from "../../api/client";
import { LOGIN_PROVIDERS } from "../../api/client";
import { ProviderUpdatesSetting } from "./ProviderUpdatesSetting";
import { debugState, setDebugLogging } from "../../api/debug";
import { connected, factsOf, settingsNote, turnedOff } from "../../api/providers";
import { VisualsSetting } from "./VisualsSetting";
import { MediaSetting, useMediaEnabled } from "../../media";
import { MediaAutomation } from "../../media/outreach/AutomationView";
import type { Install } from "../../api/providersInstall";
import type { About as AboutInfo, AppUpdater, AppUpdates, CliLink, ReleaseBuildUpdater } from "../../api/tauri";
import { plain } from "../../api/wording";
import { keyPlace } from "../../lib/platform";
import { UpgradeCard, useEngineUpgrade } from "../../components/EngineUpgrade";
import { BrandMark } from "../../components/BrandMark";
import { GithubConnectCard, GithubRepositories, useGithub } from "../../components/GithubConnect";
import { PageHeader } from "../../components/PageHeader";
import { ProgressCard } from "../../components/ProgressCard";
import { ago, ApiKeyPaste, CLOUD_NAME, CloudSetup, KEYS, MethodChoice, MODEL_PROVIDERS, ModelProviderPicker, PROVIDER_KEYS, ReadyNote, RenewLogin, useLock, type Lock, type Method, keyTitle } from "../../components/ProviderConnect";
import { ProviderSignIn } from "../../components/ProviderSignIn";
import { ThemeToggle } from "../../components/ThemeToggle";
import { TimeFormatChoices } from "../../components/TimeFormatChoices";
import { Toggle } from "../../components/Toggle";
import { About } from "./About";
import { authChoices, authName, CodingToolSetup, toolChosen, useCodingTools } from "./CodingToolSetup";
import { DocFormat } from "./DocFormat";
import { DocSwitches } from "./DocSwitches";
import { Storage } from "./Storage";
import { Privacy } from "./Privacy";
import { TeamDestination } from "./TeamDestination";
import { Integrations } from "./Integrations";
import { OrgApprovals } from "./OrgApprovals";
import { Organization } from "./Organization";
import { MemberDiskPolicy } from "./MemberDiskPolicy";
import { memberOrgId } from "../../store/store";
import { ReviewPolicies } from "./ReviewPolicies";
import { Permissions } from "./Permissions";
import { ReleaseBuildUpdate } from "./ReleaseBuildUpdate";
import { NO_REPO, RepoSelect, useRepo } from "../../components/RepoSelect";
import { openExternal, type OpenUrl } from "../../api/open";
import { visibleSettingsTab, type SettingsTab } from "../../routes";
import { AccountPanel, UsagePanel } from "../Account";
import { RepoSettings } from "./ProjectSettingsScreen";
import { LoadingButton } from "../../components/LoadingButton";
import { button, card, field, h2, main, mono, notice, pill, quiet } from "../../components/ui";
import { StateMark, stateAppearance } from "../../components/StateMark";
import { useProviders } from "../../store/providers";
import { LocalModels } from "./LocalModels";
import { Notifications } from "./Notifications";
import { chatServed } from "../../store/chatAccount";
import { StoreContext, useAppState } from "../../store/useStore";
import {
  SETTINGS,
  YOURS,
  carryEdits,
  changed,
  draftOf,
  fixFor,
  inSignInRows,
  invalid,
  isOptional,
  listOf,
  listText,
  updateNotice,
  userLines,
  values,
  type Draft,
  type Fix,
  type Setting,
} from "./settings";

export interface SettingsScreenProps {
  onTab?(tab: SettingsTab): void;
  client: DaemonClient;
  /* Puts the `brindle` command on the PATH (the shell's install_cli,
     api/tauri.ts, which answers with the link it made). Without one (a
     browser tab) the button is disabled. */
  installCli?: () => Promise<CliLink | void>;
  /* The app's own Update (the shell's app_update_install and app_restart,
     api/tauri.ts), shown to staff only. Without one (a browser tab) there is
     no such row. */
  appUpdater?: AppUpdater;
  /* Staff's install of the release branch's latest build (the shell's
     app_release_build_install, api/tauri.ts): a row under App update. */
  releaseBuildUpdater?: ReleaseBuildUpdater;
  /* About's license files (the shell's about_read, api/tauri.ts). Without
     one (a browser tab) About only names them. */
  readAbout?: () => Promise<AboutInfo>;
  /* About's updates for a build that updates by itself: last checked, Check
     now, Restart to update (the shell's, api/tauri.ts AppUpdates). */
  appUpdates?: AppUpdates;
  /* The tab to open on (routes.ts settingsTab): General when none is named. */
  tab?: SettingsTab;
  /* Counts the app's navigations: a new value opens `tab` again, the screen already
     open on another (the sidebar's entry clicked again). */
  visit?: number;
  /* A section opened from the sidebar or Inbox. */
  section?: "providers" | "permissions" | "storage" | "integrations";
  /* A new value asks to open `tab` and scroll to `section` again, the page already open. */
  ask?: number;
  /* A permission rule to open in its editor (the Inbox's "Open the deny rule"). */
  rule?: string;
  /* An org a brindle://org link named, for the Account tab (with `ask`: each link acts once). */
  org?: string;
  /* The repo the Project tab shows (the sidebar's repo header, the old project-settings route). */
  repo?: string;
  /* The current session's repo: the one the Project tab starts on when no route names one. */
  current?: string;
  /* Opens a page in the system browser (the Account tab's billing, plans and sign-in). */
  openUrl?: OpenUrl;
  /* Opens Agents or the Library from the Account tab. */
  onNavigate?(screen: "agents" | "knowledge"): void;
}

export const message = (e: unknown) => plain(e instanceof Error ? e.message : String(e));

/* Each tab's one line under the title. Account's is the panel's own (it follows the plan). */
const LEDE: Record<SettingsTab, string> = {
  notifications: "What from Team chat notifies you, a pause, and muted conversations.",
  account: "Your brindle plan, sign-in and what brindle is spending.",
  usage: "Each provider's subscription windows: how much is used and when it resets.",
  general: "Your settings apply to every project; a project can override them.",
  automation: "What Encore may do without asking, each with its own switch.",
  providers: "How brindle reaches each model and your repositories.",
  permissions: "How Claude's permission requests are handled, your rules, and your organization's limits.",
  format: "The templates plans start from, how they are named, and what an empty required section stops.",
  storage: "What brindle keeps on this machine.",
  privacy: "Manage the active-install count and optional usage counts.",
  project: "This repo's settings: what the team sets, what is just for you, and what follows your own.",
  organization: "What your organization sets for everyone.",
  about: "The engine's version and health, and this app.",
};

/* A tab's panel: mounted on the tab's first visit and kept after, hidden while
   another tab is open, so what runs in it (an app update, a provider's
   sign-in, an unsaved rule) outlives a look at another tab. */
function Pane({ id, tab, seen, children }: { id: SettingsTab; tab: SettingsTab; seen: ReadonlySet<SettingsTab>; children: ReactNode }) {
  if (!seen.has(id)) return null;
  const open = tab === id;
  return (
    <div id={`settings-panel-${id}`} role="tabpanel" aria-labelledby={`settings-tab-${id}`} hidden={!open} className={open ? `flex min-h-0 flex-col gap-s3 ${id === "automation" ? "" : "ink-controls"}` : "hidden"}>
      {children}
    </div>
  );
}

/* A section: its heading and one-line blurb, actions on the right, and a card of rows. */
export function Section({ id, title, blurb, actions, children, testId, staff = false }: { id: string; title: string; blurb?: ReactNode; actions?: ReactNode; children: ReactNode; testId: string; staff?: boolean }) {
  return (
    <section id={id} aria-labelledby={`${id}-title`} className="flex scroll-mt-s2 flex-col gap-s1" data-testid={testId}>
      <header className="flex flex-wrap items-baseline gap-x-s2 gap-y-0.5">
        <h2 id={`${id}-title`} className={h2}>
          {title}
        </h2>
        {staff && <span className={`${pill} text-ink-2`}>STAFF</span>}
        {blurb && <span className="text-xs text-ink-3">{blurb}</span>}
        <span className="flex-1" />
        {actions}
      </header>
      <div className={`${card} flex flex-col divide-y divide-line`}>{children}</div>
    </section>
  );
}

/* One row of a section: a label with its one-line help on the left, the
   control (or the state and one button) on the right; `wide` puts the
   control under the label, for a list. */
function Row({ label: text, help, htmlFor, badges, wide = false, children, testId, data }: { label: ReactNode; help?: ReactNode; htmlFor?: string; badges?: ReactNode; wide?: boolean; children?: ReactNode; testId?: string; data?: Record<string, string | undefined> }) {
  const heading = (
    <>
      {text}
      {badges}
    </>
  );
  const headingClass = "flex flex-wrap items-center gap-x-s1 text-sm font-medium";
  return (
    <div className={`grid gap-x-s3 gap-y-1 px-s2 py-s1 ${wide ? "grid-cols-1" : "grid-cols-[minmax(0,1fr)_auto] items-center"}`} data-testid={testId} {...Object.fromEntries(Object.entries(data ?? {}).map(([k, v]) => [`data-${k}`, v]))}>
      <div className="min-w-0">
        {htmlFor ? (
          <label htmlFor={htmlFor} className={headingClass}>
            {heading}
          </label>
        ) : (
          <div className={headingClass}>{heading}</div>
        )}
        {help && <p className="text-xs text-ink-3">{help}</p>}
      </div>
      {children && <div className={`flex min-w-0 flex-wrap items-center gap-s1 ${wide ? "" : "justify-end"}`}>{children}</div>}
    </div>
  );
}

/* Unix seconds or an ISO date, as a date; the raw text when it is neither. */
function expiry(at: string | number): string {
  const d = new Date(typeof at === "number" ? at * 1000 : at);
  return Number.isNaN(d.getTime()) ? String(at) : d.toLocaleDateString();
}

/* The GitHub connection: connected as @login (how, and when it expires), Connect / Reconnect
   (the same card as the first launch) and Disconnect. */
function GithubRow({ client }: { client: DaemonClient }) {
  const gh = useGithub(client);
  const [open, setOpen] = useState(false);
  const [details, setDetails] = useState(false);
  const c = gh.conn;
  const how = c?.route === "device" ? "through GitHub's sign-in" : c?.route === "gh" ? "through the GitHub CLI" : c?.route === "token" ? `with a token${c.storage === "keychain" ? " in your keychain" : c.storage === "file" ? " in a file" : ""}` : "";
  const disconnect = () => void gh.disconnect();
  return (
    <>
      <div className="border-b border-line px-s2" data-testid="github-row" data-connected={String(!!c?.connected)}>
        <div className="flex h-[52px] items-center gap-3">
          <BrandMark name="github" />
          <h3 className="w-[120px] shrink-0 text-sm font-medium">GitHub</h3>
          <p className="min-w-0 flex-1 truncate text-[13px] text-ink-3">{c?.connected ? <GithubRepositories conn={c} /> : "Optional: public repositories clone without it"}</p>
          {c?.connected && (
            <button type="button" className={`inline-flex shrink-0 items-center gap-1.5 text-xs font-medium focus-visible:outline-2 focus-visible:outline-ink ${c.needs_reconnect ? "text-ink-3" : "text-pass"}`} aria-expanded={details} aria-controls="github-connection-details" onClick={() => setDetails(!details)}>
              {c.needs_reconnect ? "Needs reconnecting" : <><span aria-hidden>✓</span>@{c.login ?? "unknown"}</>}
              <span className="sr-only"> · GitHub connection details</span>
            </button>
          )}
          <span className="flex shrink-0 justify-end">
            {c?.connected && !c.needs_reconnect ? (
              <button type="button" className={textAction} disabled={gh.busy} onClick={disconnect}>Sign out</button>
            ) : !open && (
              <button type="button" className={solid} disabled={gh.busy || !c} onClick={() => setOpen(true)}>{c?.needs_reconnect ? "Reconnect" : "Connect"}</button>
            )}
          </span>
        </div>
        {c?.connected && (
          <div id="github-connection-details" hidden={!details} className="pb-3 pl-9 text-xs text-ink-3">
            Connected as @{c.login ?? "unknown"}{how && ` ${how}`}{c.expires_at != null && ` · expires ${expiry(c.expires_at)}`}
            {c.needs_reconnect && <button type="button" className={`${textAction} ml-3`} disabled={gh.busy} onClick={disconnect}>Sign out</button>}
          </div>
        )}
      </div>
      {!open && gh.error && (
        <p className={`${notice} mx-s2`} role="alert">
          {gh.error}
        </p>
      )}
      {open && c && (!c.connected || c.needs_reconnect) && <GithubConnectCard gh={gh} skipLabel="Cancel" onSkip={() => setOpen(false)} onConnected={() => setOpen(false)} />}
    </>
  );
}

const Edited = () => <span className={`${pill} text-ink-2`}>edited</span>;

/* One entry per line, kept as typed (spaces, a trailing newline) and read
   as the engine's list on each change; the text follows the draft only
   when the draft moves away from it (a discard, a reload). */
function ListField({ id, s, value, disabled, onChange }: { id: string; s: Setting; value: unknown; disabled: boolean; onChange(value: unknown): void }) {
  const [text, setText] = useState(() => listText(value));
  useEffect(() => {
    setText((t) => (JSON.stringify(listOf(t)) === JSON.stringify(value) ? t : listText(value)));
  }, [value]);
  return (
    <textarea
      id={id}
      className={`${field} min-h-16 w-full resize-y font-mono`}
      aria-label={s.label}
      value={text}
      disabled={disabled}
      rows={Math.max(2, text.split("\n").length + 1)}
      placeholder="npm test"
      onChange={(e) => {
        setText(e.target.value);
        onChange(listOf(e.target.value));
      }}
    />
  );
}

/* `id`: the row's own (SettingRow's useId), so the same setting on two tabs (General's and Project's) keeps its label to its own control. */
function Field({ id, s, value, disabled, onChange }: { id: string; s: Setting; value: unknown; disabled: boolean; onChange(value: unknown): void }) {
  switch (s.kind) {
    case "list":
      return <ListField id={id} s={s} value={value} disabled={disabled} onChange={onChange} />;
    case "number":
      return (
        <>
          <input
            id={id}
            type="number"
            min={0}
            required
            className={`${field} w-20 text-right ${typeof value !== "number" ? "border-fail" : ""}`}
            aria-label={s.label}
            aria-invalid={typeof value !== "number" || undefined}
            value={typeof value === "number" ? value : ""}
            disabled={disabled}
            onChange={(e) => onChange(e.target.value === "" ? "" : Number(e.target.value))}
          />
          {s.unit && <span className="text-xs text-ink-3">{s.unit}</span>}
        </>
      );
    case "text":
      return <input id={id} type="text" className={`${field} w-56`} aria-label={s.label} value={typeof value === "string" ? value : ""} disabled={disabled} onChange={(e) => onChange(e.target.value === "" ? null : e.target.value)} />;
    case "boolean":
      return <Toggle id={id} label={s.label} checked={value === true} disabled={disabled} onChange={onChange} />;
    case "choice":
      return (
        <select
          id={id}
          className={`${field} max-w-72`}
          aria-label={s.label}
          value={value == null ? "" : String(value)}
          disabled={disabled}
          onChange={(e) => {
            // Preserve the choice's type: coordinator writes booleans,
            // while the other choices write strings or the default null.
            const choice = s.choices?.find((c) => String(c.value ?? "") === e.target.value);
            onChange(choice?.value ?? null);
          }}
        >
          {(s.choices ?? []).map((c) => (
            <option key={String(c.value ?? "")} value={String(c.value ?? "")}>
              {c.label}
            </option>
          ))}
        </select>
      );
  }
}

export function SettingRow({ s, value, dirty, disabled, onChange, override }: { s: Setting; value: unknown; dirty: boolean; disabled: boolean; onChange(value: unknown): void; override?: ReactNode }) {
  const id = `setting-${s.key}-${useId()}`;
  return (
    <Row
      label={s.label}
      help={
        override ? (
          <>
            {s.blurb}
            {override}
          </>
        ) : (
          s.blurb
        )
      }
      htmlFor={id}
      wide={s.kind === "list"}
      badges={
        <>
          {s.pro && <span className={`${pill} text-ink-2`}>Pro</span>}
          {dirty && <Edited />}
        </>
      }
      data={{ setting: s.key }}
    >
      <Field id={id} s={s} value={value} disabled={disabled} onChange={onChange} />
    </Row>
  );
}

/* A disclosure under a card's rows: More / Less. */
export function More({ open, onToggle, label: text = "More", count }: { open: boolean; onToggle(): void; label?: string; count?: number }) {
  return (
    <button type="button" className={`${quiet} self-start text-xs`} aria-expanded={open} onClick={onToggle}>
      {open ? "Less" : text}
      {count !== undefined && !open ? ` (${count})` : ""} {open ? "▴" : "▾"}
    </button>
  );
}

/* The settings from the config the screen doesn't edit, as key: value lines. */
export function RestOfConfig({ lines, testId, note }: { lines: [string, string][]; testId: string; note: string }) {
  return (
    <div className="flex flex-col gap-1">
      <dl className="grid grid-cols-[auto_1fr] gap-x-s2 gap-y-0.5 text-xs" data-testid={testId}>
        {lines.map(([k, v]) => (
          <div key={k} className="contents">
            <dt className={`${mono} text-ink-3`}>{k}</dt>
            <dd className={`${mono} min-w-0 break-all`}>{v}</dd>
          </div>
        ))}
      </dl>
      <p className="text-xs text-ink-3">{note}</p>
    </div>
  );
}

/* The person's choice of how each CLI's permission requests are handled,
   saved the moment it is picked (PATCH /v1/user-settings). One row per CLI
   that has the setting; a profile's own permission_mode still wins. */
type ModeKey = "claude_permission_mode" | "opencode_permission_mode";
type ModeChoice = { value: ClaudePermissionMode | OpenCodePermissionMode; label: string; blurb: string };
const MODE_ROWS: { key: ModeKey; name: string; testId: string; modes: ModeChoice[] }[] = [
  {
    key: "claude_permission_mode",
    name: "Claude",
    testId: "permission-mode",
    modes: [
      { value: "default", label: "Normal", blurb: "Claude's held permission requests show up in the Inbox for you to answer." },
      { value: "auto", label: "Auto", blurb: "Claude approves most commands itself; only what it can't decide reaches you." },
    ],
  },
  {
    key: "opencode_permission_mode",
    name: "OpenCode",
    testId: "opencode-permission-mode",
    modes: [
      { value: "ask", label: "Ask", blurb: "OpenCode asks in its own pane before edits and commands its profile doesn't allow." },
      { value: "auto", label: "Auto", blurb: "OpenCode edits files without asking; commands its profile doesn't allow still ask." },
      { value: "autonomous", label: "Autonomous", blurb: "OpenCode asks nothing: brindle's rules decide each call and refuse what they'd ask about or can't check. With the rules off, OpenCode asks." },
    ],
  },
];

/* Local extension until the shared client includes the new daemon setting. */
type QuotaSettings = UserSettings & { quota_switch?: "ask" | "auto" };

function QuotaSwitchSetting({ client }: { client: DaemonClient }) {
  const id = useId();
  const [mode, setMode] = useState<"ask" | "auto" | null>(null);
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const seq = useRef(0);
  useEffect(() => {
    const mine = ++seq.current;
    setMode(null);
    setSaving(false);
    setError(null);
    client.userSettings().then(
      (s: QuotaSettings) => { if (mine === seq.current) setMode(s.quota_switch ?? "ask"); },
      (e: unknown) => { if (mine === seq.current) setError(message(e)); },
    );
    return () => { ++seq.current; };
  }, [client]);
  const pick = async (next: "ask" | "auto") => {
    if (mode === null || saving || mode === next) return;
    const mine = ++seq.current;
    setSaving(true);
    setError(null);
    try {
      const body: Partial<QuotaSettings> = { quota_switch: next };
      const settings: QuotaSettings = await client.patchUserSettings(body);
      if (mine === seq.current) setMode(settings.quota_switch ?? "ask");
    } catch (e) {
      if (mine === seq.current) setError(message(e));
    } finally {
      if (mine === seq.current) setSaving(false);
    }
  };
  return <Row label="When quota runs out" htmlFor={id} help="Choose whether brindle asks before switching providers.">
    <select id={id} className={`${field} max-w-72`} value={mode ?? "ask"} disabled={mode === null || saving}
      onChange={(e) => void pick(e.target.value as "ask" | "auto")}>
      <option value="ask">Ask me</option>
      <option value="auto">Switch automatically</option>
    </select>
    {error && <span role="alert">{error}</span>}
  </Row>;
}

function PausedSessionRetention({ client }: { client: DaemonClient }) {
  const id = useId();
  type Choice = NonNullable<UserSettings["paused_session_retention"]>;
  const [choice, setChoice] = useState<Choice>();
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const generation = useRef(0);
  useEffect(() => {
    const current = ++generation.current;
    setChoice(undefined);
    setSaving(false);
    setError(null);
    client.userSettings().then(
      (settings) => { if (generation.current === current) setChoice(settings.paused_session_retention); },
      (err: unknown) => { if (generation.current === current) setError(message(err)); },
    );
    return () => { ++generation.current; };
  }, [client]);
  const save = async (next: Choice) => {
    if (!choice || next === choice || saving) return;
    const current = generation.current;
    setSaving(true);
    setError(null);
    try {
      const settings = await client.patchUserSettings({ paused_session_retention: next });
      if (generation.current === current) setChoice(settings.paused_session_retention);
    } catch (err) {
      if (generation.current === current) setError(message(err));
    } finally {
      if (generation.current === current) setSaving(false);
    }
  };
  if (!choice && !error) return null;
  return <Row label="Keep paused sessions" htmlFor={id} help="Paused sessions are removed after this long. Their branches stay.">
    <select id={id} className={`${field} max-w-72`} value={choice ?? ""} disabled={!choice || saving}
      onChange={(e) => void save(e.target.value as Choice)}>
      <option value="7">7 days</option>
      <option value="30">30 days</option>
      <option value="forever">Until I remove them</option>
    </select>
    {error && <span role="alert">{error}</span>}
  </Row>;
}

function PermissionMode({ client }: { client: DaemonClient }) {
  const [settings, setSettings] = useState<UserSettings | null>(null);
  const [unavailable, setUnavailable] = useState<string | null>(null);
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState<string | null>(null);
  useEffect(() => {
    let live = true;
    client.userSettings().then(
      (s) => live && setSettings(s),
      (e: unknown) => live && setUnavailable(message(e)),
    );
    return () => {
      live = false;
    };
  }, [client]);
  const pick = async (key: ModeKey, mode: ModeChoice["value"]) => {
    if (!settings || saving || settings[key] === mode) return;
    setSaving(true);
    setError(null);
    try {
      setSettings(await client.patchUserSettings({ [key]: mode }));
    } catch (e) {
      setError(message(e));
    } finally {
      setSaving(false);
    }
  };
  // An engine older than a setting doesn't return it: that row isn't offered.
  const rows = MODE_ROWS.filter((r) => r.key === "claude_permission_mode" || !settings || settings[r.key] !== undefined);
  return (
    <>
      {rows.map((r) => {
        const current = settings?.[r.key];
        return (
          <Row
            key={r.key}
            label={`${r.name} permission mode`}
            help={unavailable ? `Not offered by this engine: ${unavailable}` : (r.modes.find((m) => m.value === current)?.blurb ?? `How ${r.name}'s permission requests are handled.`)}
            testId={r.testId}
            data={{ mode: current }}
          >
            {!unavailable && (
              <div role="radiogroup" aria-label={`${r.name} permission mode`} className="inline-flex rounded-md border border-line p-0.5">
                {r.modes.map((m) => (
                  <button
                    key={m.value}
                    type="button"
                    role="radio"
                    aria-checked={current === m.value}
                    disabled={saving || !settings}
                    title={m.blurb}
                    className={`rounded-sm px-s2 py-0.5 text-sm disabled:opacity-50 ${current === m.value ? "bg-here font-medium text-ink" : "text-ink-2 hover:bg-surface-2"}`}
                    onClick={() => void pick(r.key, m.value)}
                  >
                    {m.label}
                  </button>
                ))}
              </div>
            )}
          </Row>
        );
      })}
      {error && (
        <p role="alert" className={`${notice} w-full`}>
          Could not save: {error}
        </p>
      )}
    </>
  );
}

/* GET /debug shows the effective setting for confirmed staff accounts.
   Logging starts on by default, and PUT /debug saves the person's choice. */
function DebugLogging({ client }: { client: DaemonClient }) {
  const [state, setState] = useState<DebugState | null>(null);
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState<string | null>(null);
  useEffect(() => {
    let live = true;
    client.debug().then(
      (s) => {
        if (!live) return;
        setState(s);
        debugState(client, s);
      },
      () => {},
    );
    return () => {
      live = false;
    };
  }, [client]);
  if (!state?.staff) return null;
  const turn = async (on: boolean) => {
    setSaving(true);
    setError(null);
    try {
      const s = await setDebugLogging(client, on);
      setState(s);
    } catch (e) {
      setError(message(e));
    } finally {
      setSaving(false);
    }
  };
  return (
    <div className="contents" data-testid="debug-logging">
      <Row label="Upload debug logs" htmlFor="debug-logging" help="While this is on, brindle's and this app's debug logs upload to brindle." testId="debug-row">
        <Toggle id="debug-logging" label="Debug logging" checked={state.enabled} disabled={saving} onChange={(on) => void turn(on)} />
      </Row>
      {error && (
        <p role="alert" className={`${notice} m-s2`}>
          Could not save: {error}
        </p>
      )}
    </div>
  );
}

/* Staff-only app update (owner decision): a release candidate never updates
   by itself, so staff update it here, and can install the release branch's
   latest build (ReleaseBuildUpdate). Shown only when GET /debug says this
   account is staff and the shell gives an updater; anyone else sees nothing.
   The shell checks staff again before installing. */
function AppUpdate({ client, updater, release, readAbout }: { client: DaemonClient; updater?: AppUpdater; release?: ReleaseBuildUpdater; readAbout?: () => Promise<AboutInfo> }) {
  const [staff, setStaff] = useState(false);
  /* This build's version, for Return to stable (shown on a release-branch build only). */
  const [version, setVersion] = useState<string | null>(null);
  useEffect(() => {
    let live = true;
    if (release && readAbout)
      readAbout().then(
        (a) => {
          if (live) setVersion(a.version);
        },
        () => {},
      );
    return () => {
      live = false;
    };
  }, [release, readAbout]);
  const [state, setState] = useState<"idle" | "checking" | "latest" | "installed" | "restarting">("idle");
  const [installed, setInstalled] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);
  useEffect(() => {
    let live = true;
    client.debug().then(
      (s) => {
        if (live) setStaff(s.staff);
      },
      () => {},
    );
    return () => {
      live = false;
    };
  }, [client]);
  if (!staff || (!updater && !release)) return null;
  const update = async (updater: AppUpdater) => {
    setState("checking");
    setError(null);
    try {
      const version = await updater.install();
      setInstalled(version);
      setState(version ? "installed" : "latest");
    } catch (e) {
      setError(message(e));
      setState("idle");
    }
  };
  const restart = async (updater: AppUpdater) => {
    setState("restarting");
    try {
      await updater.restart();
    } catch (e) {
      setError(message(e));
      setState("installed");
    }
  };
  const help =
    state === "installed"
      ? `brindle ${installed} is installed. Restart to use it.`
      : state === "latest"
        ? "This is the latest build."
        : "Checks for a newer build of this app (a beta checks the beta channel) and installs it.";
  return (
    <div className="contents" data-testid="app-update">
      {updater && (
        <Row label="Update the app" help={help} testId="app-update-row">
          {state === "installed" || state === "restarting" ? (
            <button type="button" className={button} disabled={state === "restarting"} onClick={() => void restart(updater)}>
              Restart
            </button>
          ) : (
            <button type="button" className={button} disabled={state === "checking"} onClick={() => void update(updater)}>
              {state === "checking" ? "Updating…" : "Update"}
            </button>
          )}
        </Row>
      )}
      {release && <ReleaseBuildUpdate updater={release} version={version} />}
      {error && (
        <p role="alert" className={`${notice} m-s2`}>
          Could not update: {error}
        </p>
      )}
    </div>
  );
}

/* The key a provider runs on: OpenCode's model provider's own (`model`),
   any other provider's first stored one. */
const keyOf = (provider: string, keys: KeyInfo[] | null, model?: string): KeyInfo | undefined =>
  (model ? [model] : (PROVIDER_KEYS[provider] ?? [])).map((n) => keys?.find((k) => k.name === n && k.set)).find(Boolean);

/* OpenCode's model providers that take a key: the one shown first is the first with a key stored. */
const KEY_MODELS = MODEL_PROVIDERS.filter((m) => m.key);
const firstModel = (keys: KeyInfo[] | null) => KEY_MODELS.find((m) => keys?.some((k) => k.name === m.key && k.set)) ?? KEY_MODELS[0];

/* Keys no provider reads (a profile's api_key_env): kept, in a row of their own. */
const PROVIDER_KEY_NAMES = new Set(Object.values(PROVIDER_KEYS).flat());
const otherKey = (k: KeyInfo) => !k.provider && !PROVIDER_KEY_NAMES.has(k.name);


/* "40 min", "3h", "2d" until `ts` (seconds). */
function until(ts: number, now = Date.now() / 1000): string {
  const m = Math.max(0, Math.round((ts - now) / 60));
  return m < 60 ? `${m} min` : m < 1440 ? `${Math.floor(m / 60)}h` : `${Math.floor(m / 1440)}d`;
}

/* The agents that stopped on this provider's credentials (the engine's stopped_agents), by name. */
const stoppedOn = (agents: { name: string }[]) => (agents.length ? ` Stopped ${agents.length === 1 ? "1 agent" : `${agents.length} agents`}: ${agents.map((a) => a.name).join(", ")}.` : "");

const expiring = (at: number) => at - Date.now() / 1000 < 3600;

/* How a key or a cloud connection is doing, in one line: verified with when,
   the cloud login's time left, or what's wrong in the fail colour, naming
   the agents it stopped. `keyLine`: the key's line on a row left to auto. */
function Health({ connection, keyInfo, keyLine = false }: { connection: ProviderConnection; keyInfo: KeyInfo | undefined; keyLine?: boolean }) {
  const stopped = connection.stopped_agents ?? [];
  const line = (state: "done" | "waiting" | "failed" | "idle", text: string) => {
    const { mark, wordClass } = stateAppearance(state === "waiting" ? "attention" : state);
    return <span className={`flex items-center gap-1 ${wordClass}`} data-testid="provider-health" data-state={state} data-stopped={stopped.length}>
      <StateMark mark={mark} />
      {text}
    </span>;
  };
  if (connection.method === "api_key" || keyLine) {
    if (!keyInfo) return line("waiting", "No key stored: Replace adds one.");
    const billing = KEYS[keyInfo.name]?.billing.replace(/^B/, "b");
    if (keyInfo.status === "rejected") return line("failed", `Rejected ${ago(keyInfo.checked_at)}: ${KEYS[keyInfo.name]?.maker ?? "the provider"} refused this key.${stoppedOn(stopped)}`);
    if (keyInfo.status === "verified") return line("done", `Verified ${ago(keyInfo.checked_at)}${billing ? ` · ${billing}` : ""}`);
    return line("idle", "Saved, not checked yet");
  }
  const login = connection.login;
  if (login?.valid) {
    if (login.expires_at == null) return line("done", "Cloud login valid");
    return line(expiring(login.expires_at) ? "waiting" : "done", `Cloud login expires in ${until(login.expires_at)}`);
  }
  if (login?.expired) return line("failed", `Cloud login expired.${stoppedOn(stopped)}`);
  return line("idle", `Not signed in to ${CLOUD_NAME[connection.cloud ?? ""] ?? "the cloud"} yet`);
}

/* Change method: the three choices (Your cloud only where the engine has a
   route), and the chosen one's setup, in the row. Sign in is saved as soon
   as it is picked, over auto too, so a stored or exported key stops billing. */
function ChangeMethod({ client, row, connection, keys, repo, model: rowModel, onModel, lock, onChanged, onClose }: {
  client: DaemonClient;
  row: ProviderInstalled;
  connection: ProviderConnection;
  keys: KeyInfo[] | null;
  repo: string | null;
  /* OpenCode: the row's model provider, where this starts, and where a key saved here moves it. */
  model: (typeof MODEL_PROVIDERS)[number];
  onModel(model: (typeof MODEL_PROVIDERS)[number]): void;
  /* The row's write lock: a Sign in, a key or a cloud route saved here holds it until it settles. */
  lock: Lock;
  onChanged(): void;
  onClose(): void;
}) {
  const f = factsOf(row);
  const saved = connection.method;
  const [choice, setChoice] = useState<Method | null>(saved === "api_key" || saved === "cloud" || saved === "sign_in" ? saved : null);
  const [error, setError] = useState<string | null>(null);
  const opencode = row.provider === "opencode";
  const [model, setModel] = useState(rowModel);
  const cloud = (connection.clouds ?? []).length > 0;
  const busy = lock.busy;
  const done = () => {
    onChanged();
    onClose();
  };
  const pick = async (m: Method) => {
    if (busy) return;
    setChoice(m);
    setError(null);
    if (m !== "sign_in" || saved === "sign_in") return;
    const got = await lock.run(() => client.setProviderConnection(row.provider, { method: "sign_in", ...(repo ? { repo } : {}) }).then(() => null, (e: unknown) => message(e)));
    if (got) setError(got);
    else done();
  };
  return (
    <div className="flex w-full flex-col gap-s2 pt-s1" data-testid={`change-method-${row.provider}`}>
      {opencode && (
        <ModelProviderPicker
          value={model.id}
          disabled={busy}
          onChange={(id) => {
            const next = MODEL_PROVIDERS.find((x) => x.id === id) ?? MODEL_PROVIDERS[0];
            setModel(next);
            if (next.cloud && cloud) setChoice("cloud");
          }}
        />
      )}
      <MethodChoice provider={row.provider} name={f.name} value={choice} cloud={cloud} disabled={busy} onChange={(m) => void pick(m)} />
      {choice === "api_key" &&
        (opencode && !model.key ? (
          <p className="text-xs text-ink-3">{model.name} connects through your cloud, not a key.</p>
        ) : (
          <ApiKeyPaste
            key={model.id}
            client={client}
            provider={row.provider}
            expect={(opencode ? model.key : undefined) ?? PROVIDER_KEYS[row.provider]?.[0] ?? "ANTHROPIC_API_KEY"}
            keys={keys}
            repo={repo}
            lock={lock}
            onSaved={() => {
              // The row's key controls follow the model provider whose key was just saved.
              if (opencode && model.key) onModel(model);
              done();
            }}
            onCancel={onClose}
          />
        ))}
      {choice === "cloud" && cloud && <CloudSetup client={client} provider={row.provider} name={f.name} route={opencode ? model.cloud : undefined} repo={repo} lock={lock} onSignedIn={done} />}
      {error && (
        <p className={notice} role="alert">
          Couldn't change how {f.name} connects: {error}
        </p>
      )}
    </div>
  );
}

type RowState = "signed_in" | "signed_out" | "unknown" | "not_installed" | "off";
const STATE_TEXT: Record<RowState, string> = { signed_in: "Signed in", signed_out: "Not signed in", unknown: "Sign-in not checked", not_installed: "Not installed", off: "Removed from brindle" };
const SIGN_IN_HELP: Record<RowState, string> = {
  signed_in: "Your account is connected.",
  signed_out: "Sign in with your account to use this provider. Continue in your browser.",
  unknown: "We couldn't confirm your sign-in. Sign in to connect your account.",
  not_installed: "Install this provider, then sign in with your account.",
  off: "Connect to use this provider in brindle again.",
};

function rowState(row: ProviderInstalled): RowState {
  if (connected(row)) return row.signed_in === true ? "signed_in" : row.signed_in === false ? "signed_out" : "unknown";
  return turnedOff(row) ? "off" : "not_installed";
}

/* A provider's row (design/connect/ step 8, the owner's final model): where
   brindle found the CLI and its version, or that it isn't installed; signed
   in or not. Connect runs the maker's official installer as-is, its lines
   streaming into the calm progress card (a failure stays there with Retry,
   and in the sidebar's status line, until dismissed); Sign in is the CLI's
   own browser login (the browser-first card); Remove from brindle stops
   brindle using it and leaves it installed. No update controls: each CLI
   keeps itself up to date. */
const TOOL_DESCRIPTION: Record<string, string> = {
  claude: "Claude plan, API key or your cloud",
  codex: "ChatGPT plan or API key",
  antigravity: "Google account or API key",
  opencode: "Many model providers, one key",
};
const textAction = "text-[13px] font-medium text-ink-2 hover:text-ink focus-visible:outline-2 focus-visible:outline-ink disabled:opacity-45";
const solid = "h-[30px] rounded-md border border-pass/40 bg-pass/12 px-3 text-[13px] font-medium text-pass hover:bg-pass/20 focus-visible:outline-2 focus-visible:outline-ink disabled:opacity-45";
const soft = "h-[30px] rounded-md bg-surface-2 px-3 text-[13px] font-medium text-ink-2 hover:text-ink focus-visible:outline-2 focus-visible:outline-ink disabled:opacity-45";
const chevron = "grid size-7 place-items-center rounded-md text-ink-3 hover:bg-surface-2 hover:text-ink focus-visible:outline-2 focus-visible:outline-ink disabled:opacity-45";

function ProviderRowView({ client, repo, connection, keys, onChanged, row, install, detectError, check, onInstall, onTurnOn, onDismiss, onRemove, onSignOut, onLookAgain, setup, onSetup }: {
  client: DaemonClient;
  repo: string | null;
  /* How it connects (GET /providers/{p}/connection: its readiness and the agents stopped on it); null until read, or from an engine without the route. */
  connection: ProviderConnection | null;
  /* GET /config's keys. */
  keys: KeyInfo[] | null;
  /* The connection or a key changed here: read both again. */
  onChanged(): void;
  row: ProviderInstalled;
  install: Install | undefined;
  /* Why the rows couldn't be read again (after a finished install, its row is stale until they are). */
  detectError: string | null;
  check(): Promise<boolean>;
  onInstall(): void;
  onTurnOn(path: string): Promise<void>;
  onDismiss(): void;
  onRemove(): Promise<void>;
  onSignOut(): Promise<void>;
  onLookAgain(): void;
  /* A declarative coding CLI (GET /coding-tools): its sign-in type is chosen here, not signed in to. */
  setup: CodingToolDTO | undefined;
  onSetup(change: CodingToolChange): Promise<void>;
}) {
  const f = factsOf(row);
  const state = rowState(row);
  const on = connected(row);
  // Known without the setup read: brindle's login route refuses any other provider.
  const signsIn = (LOGIN_PROVIDERS as readonly string[]).includes(row.provider);
  const [signing, setSigning] = useState(false);
  const [renewing, setRenewing] = useState(false);
  const [expanded, setExpanded] = useState(false);
  const [busy, setBusy] = useState<"removing" | "connecting" | "signing-out" | "testing" | "removing-key" | null>(null);
  const [actionError, setActionError] = useState<string | null>(null);
  // One editor at a time: Change method or Replace, never both.
  const [editor, setEditor] = useState<"change" | "replace" | null>(null);
  const changing = editor === "change";
  const replacing = editor === "replace";
  const setReplacing = (on: boolean) => setEditor(on ? "replace" : null);
  /* The row's connection writes (a key saved, a method chosen, a key removed): while one is in
     flight nothing else in the row can write, open, close or switch, whichever form started it. */
  const lock = useLock();
  const locked = lock.busy || renewing;
  const installing = install?.status === "starting" || install?.status === "running";
  // A key or a cloud, as saved; its own sign-in (sign_in); auto, a key when one is set, else
  // its sign-in; or the org's say.
  const method = connection?.method;
  const viaKey = method === "api_key";
  const viaCloud = method === "cloud" && !!connection?.cloud;
  const auto = !!connection && method === "auto";
  // Interactive Codex prefers its ChatGPT login. Antigravity needs explicit Gemini setup.
  const canUseAutoKey = row.provider !== "antigravity" && !(row.provider === "codex" && row.signed_in === true);
  const opencode = row.provider === "opencode";
  const [model, setModel] = useState(firstModel(keys));
  const keyInfo = keyOf(row.provider, keys, opencode ? model.key : undefined);
  // A stored key stays manageable whether it was chosen here, imported, or set before (auto).
  const keyed = viaKey || (auto && (!!keyInfo || (opencode && KEY_MODELS.some((m) => keyOf(row.provider, keys, m.key)))));
  const act = async (kind: "removing" | "connecting" | "signing-out" | "testing" | "removing-key", run: () => Promise<void>, what: string) => {
    setBusy(kind);
    setActionError(null);
    try {
      await run();
    } catch (e) {
      setActionError(`Couldn't ${what} ${f.name}: ${message(e)}`);
    } finally {
      setBusy(null);
    }
  };
  const remove = () => act("removing", onRemove, "remove");
  // Brindle's own copy only; offered where the engine can sign it out.
  const canSignOut = row.provider === "claude" || row.provider === "codex";
  // An off provider still found comes back as it is; one missing runs the maker's installer.
  const connectNow = () => (turnedOff(row) && row.path ? void act("connecting", () => onTurnOn(row.path!), "connect") : onInstall());
  const installAction = turnedOff(row) && row.path ? "Connect" : "Install";
  const keyName = (opencode ? model.key : undefined) ?? keyInfo?.name ?? PROVIDER_KEYS[row.provider]?.[0];
  const testKey = () => act("testing", async () => void (await client.testKey(keyInfo!.name), onChanged()), "test the key of");
  // The key goes; chosen as the method, the method goes too and the provider is back on auto.
  const removeKey = () =>
    act(
      "removing-key",
      async () => {
        await lock.run(async () => {
          if (keyInfo) await client.deleteKey(keyInfo.name);
          if (viaKey) await client.setProviderConnection(row.provider, { method: "auto", ...(repo ? { repo } : {}) });
        });
        onChanged();
      },
      "remove the key of",
    );
  const ready = connection?.ready;
  const readyWarning = on && !!ready && !ready.ok;
  const managed = method === "org" || !!connection?.managed;
  const login = viaCloud ? connection?.login : null;
  const healthWarning = on && ((keyed && keyInfo?.status === "rejected") ||
    (!!login && (!login.valid || (login.expires_at != null && expiring(login.expires_at)))));
  const help = (
    <>
      {connection?.managed && <span className="block">{plain(connection.managed)}</span>}
      {(viaKey || viaCloud) && connection ? (
        <>
          {viaCloud && Object.values(connection.settings ?? {}).filter(Boolean).length > 0 && (
            <span className={`${mono} block`}>{Object.values(connection.settings ?? {}).filter(Boolean).join(" · ")}</span>
          )}
          <Health connection={connection} keyInfo={keyInfo} />
        </>
      ) : managed || !signsIn ? null : auto ? (
        <>
          <span className="block" data-testid="provider-auto">
            {canUseAutoKey ? `Uses your key if set, else ${f.name}'s own sign-in.` : SIGN_IN_HELP[state]}
            {keyInfo && <span className={mono}> · key ••••{keyInfo.last4}</span>}
          </span>
          {keyed && <Health connection={connection!} keyInfo={keyInfo} keyLine />}
        </>
      ) : (
        <span className="block">{SIGN_IN_HELP[state]}</span>
      )}
      {connection && readyWarning && <ReadyNote client={client} connection={connection} showRenew={false} onSetKey={() => setReplacing(true)} onChanged={onChanged} />}
      <button type="button" className="mt-1 underline underline-offset-2 hover:text-ink" aria-expanded={expanded} aria-controls={`provider-details-${row.provider}`} onClick={() => setExpanded((value) => !value)}>
        Connection details
      </button>
      {expanded && (
        <span id={`provider-details-${row.provider}`} className="mt-s1 block break-words">
          {on ? (
            <>
              Found at <span className={mono}>{row.path}</span>
              {row.version && <> · {row.version}</>}. {signsIn && settingsNote(row)}
            </>
          ) : turnedOff(row) && row.path ? (
            <>
              Still installed at <span className={mono}>{row.path}</span>; brindle doesn't use it. Connect brings it back.
            </>
          ) : (
            <>Connect runs {f.maker}'s official installer{f.installer.label && <> ({f.installer.label})</>}, as-is.</>
          )}
          {on && !signing && (
            <button type="button" className={`${quiet} block`} aria-label={`Remove ${f.name} from brindle`} disabled={busy !== null || locked} onClick={() => void remove()}>
              {busy === "removing" ? "Removing…" : "Remove from brindle"}
            </button>
          )}
        </span>
      )}
      {actionError && (
        <span className="block text-fail" role="alert">
          {actionError}
        </span>
      )}
    </>
  );
  const [open, setOpen] = useState(false);
  const needsAttention = !!install || !!actionError || readyWarning || healthWarning;
  const panel = open || signing || renewing || needsAttention || changing || replacing;
  const autoKey = auto && canUseAutoKey && keyed;
  const good = signsIn && !readyWarning && !healthWarning && (viaKey || viaCloud || state === "signed_in" || ((autoKey || managed) && ready?.ok === true));
  // Something is left to do here: a coding CLI's choices, else a sign-in.
  const todo = setup ? !toolChosen(setup) : signsIn && !good;
  const statusText = setup ? (setup.auth ? authName(setup.auth) : "Not set up")
    : managed ? "Managed by your organization"
    : viaKey || (autoKey && keyInfo) ? `API key ${keyInfo ? `••••${keyInfo.last4}` : "not stored"}`
    : viaCloud ? CLOUD_NAME[connection!.cloud!] ?? connection!.cloud!
    : good ? "Ready" : STATE_TEXT[state];
  const panelId = `provider-panel-${row.provider}`;
  return (
    <section data-testid={`provider-${row.provider}`} data-provider={row.provider} data-state={state} data-method={method ?? "auto"}>
      <div className="flex h-[52px] items-center gap-3">
        <BrandMark name={row.provider} />
        <h3 className="w-[120px] shrink-0 whitespace-nowrap text-sm font-medium">{f.name}</h3>
        <p className="min-w-0 flex-1 truncate text-[13px] text-ink-3">{setup ? authChoices(setup.allowed_auth) : TOOL_DESCRIPTION[row.provider] ?? f.blurb}</p>
        {(setup || (signsIn && on && (good || panel || method === "org"))) && <span className={`inline-flex shrink-0 items-center gap-1.5 whitespace-nowrap text-xs font-medium ${good ? "text-pass" : "text-ink-3"}`} data-testid={viaKey || viaCloud ? "provider-method" : undefined}>{good && <span aria-hidden>✓</span>}{statusText}</span>}
        <span className="flex shrink-0 justify-end gap-1">
          {!on && !install && (
            <button type="button" className={soft} aria-label={`${installAction} ${f.name}`} disabled={busy !== null} onClick={connectNow}>{busy === "connecting" ? "Connecting…" : installAction}</button>
          )}
          {on && todo && !panel && !viaKey && !viaCloud ? (
            <button type="button" className={solid} aria-label={setup ? `Set up ${f.name}` : `Sign in to ${f.name}`} aria-expanded={false} aria-controls={panelId} onClick={() => setOpen(true)}>{setup ? "Set up" : "Sign in"}</button>
          ) : (
            <button type="button" className={chevron} aria-label={`${panel ? "Close" : on ? "Change" : "Show details for"} ${f.name}`} aria-expanded={panel} aria-controls={panelId} disabled={signing || needsAttention || changing || replacing || locked || busy !== null} onClick={() => setOpen(!open)}>
              <svg aria-hidden width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round" style={{ transform: panel ? "rotate(180deg)" : undefined }}><path d="m6 9 6 6 6-6" /></svg>
            </button>
          )}
        </span>
      </div>
      <div id={panelId} hidden={!panel}>
        <div className="flex flex-col items-start gap-2 pb-3 pl-9">
          <div className="flex w-full flex-wrap items-center gap-x-4 gap-y-2">
            {setup && <CodingToolSetup tool={setup} onSave={onSetup} />}
            {on && signsIn && !viaKey && !viaCloud && (row.signed_in !== true || signing) && <ProviderSignIn provider={row.provider} check={check} onActive={setSigning} details={false} />}
            {on && keyed && opencode && !changing && (
              <label className="flex items-center gap-s1 text-xs text-ink-2">
                Model provider
                <select
                  className={field}
                  value={model.id}
                  onChange={(e) => {
                    setModel(KEY_MODELS.find((m) => m.id === e.target.value) ?? KEY_MODELS[0]);
                    setReplacing(false);
                  }}
                >
                  {KEY_MODELS.map((m) => (
                    <option key={m.id} value={m.id}>
                      {m.name}
                    </option>
                  ))}
                </select>
              </label>
            )}
            {on && keyed && !replacing && (
              <>
                {keyInfo && (
                  <button type="button" className={textAction} disabled={busy !== null || locked} onClick={() => void testKey()}>
                    {busy === "testing" ? "Testing…" : "Test key"}
                  </button>
                )}
                <button type="button" className={textAction} disabled={busy !== null || locked} onClick={() => setReplacing(true)}>
                  {keyInfo ? "Replace key" : "Add a key"}
                </button>
                {(keyInfo || viaKey) && (
                  <button type="button" className={textAction} disabled={busy !== null || locked} onClick={() => void removeKey()}>
                    {busy === "removing-key" ? "Removing…" : "Remove key"}
                  </button>
                )}
              </>
            )}
            {on && replacing && keyName && (
              <div className="w-full">
                <ApiKeyPaste key={keyName} client={client} provider={row.provider} expect={keyName} keys={keys} repo={repo} lock={lock} onSaved={() => (setReplacing(false), onChanged())} onCancel={() => setReplacing(false)} />
              </div>
            )}
            {on && viaCloud && !managed && !changing && <RenewLogin key={connection!.cloud} client={client} provider={row.provider} route={connection!.cloud!} onSignedIn={onChanged} onBusy={setRenewing} />}
            {on && !viaKey && !viaCloud && canSignOut && state === "signed_in" && !signing && (
              <button type="button" className={textAction} aria-label={`Sign out of ${f.name}`} disabled={busy !== null || locked} onClick={() => void act("signing-out", onSignOut, "sign out of")}>
                {busy === "signing-out" ? "Signing out…" : "Sign out"}
              </button>
            )}
            {on && connection && !managed && !signing && (
              <button type="button" className={textAction} aria-expanded={changing} disabled={locked} onClick={() => setEditor(changing ? null : "change")}>
                Change method {changing ? "▴" : "▾"}
              </button>
            )}
            {changing && connection && (
              <ChangeMethod
                client={client}
                row={row}
                connection={connection}
                keys={keys}
                repo={repo}
                model={model}
                onModel={(m) => setModel(KEY_MODELS.find((k) => k.id === m.id) ?? model)}
                lock={lock}
                onChanged={onChanged}
                onClose={() => setEditor(null)}
              />
            )}
            {install && (
              <div className="w-full">
                <ProgressCard
                  label={`Installing ${f.name}`}
                  testId={`provider-install-${row.provider}`}
                  title={
                    <>
                      <span className="font-semibold">{f.name}</span>
                      <span className="text-sm text-ink-3">{f.maker}'s official installer</span>
                    </>
                  }
                  status={installing ? "running" : install.status}
                  lines={install.lines}
                  failure={{ headline: "Install failed.", message: plain(install.error ?? "") }}
                  onRetry={onInstall}
                  other={{ label: "Dismiss", onClick: onDismiss }}
                >
                  {/* Installed; the card stays until brindle has looked for the CLI again. Looking again runs no installer. */}
                  {install.status === "done" && (
                    <p className="flex flex-wrap items-center gap-s1 text-sm text-ink-2" data-testid={`provider-install-${row.provider}-detect`}>
                      {detectError ? (
                        <>
                          <span className="text-fail" role="alert">
                            {f.name} is installed, but brindle couldn't look for it again: {plain(detectError)}
                          </span>
                          <button type="button" className={button} onClick={onLookAgain}>
                            Look again
                          </button>
                        </>
                      ) : (
                        <>{f.name} is installed. Looking for it…</>
                      )}
                    </p>
                  )}
                </ProgressCard>
              </div>
            )}
          </div>
          <div className="text-xs text-ink-3 [&_[data-testid]]:ml-0 [&_[data-testid]]:pl-0">{help}</div>
        </div>
      </div>
    </section>
  );
}

/* A doctor line as a health row: its mark, name and words, and a fix where the app has one. */
function HealthRow({ c, busy, onFix }: { c: DoctorCheck; busy: boolean; onFix(fix: Fix): void }) {
  // The doctor marks a pending update ok (nothing is broken); here it is something to do.
  const level = c.name === "brindle update" ? "warn" : c.level;
  const { mark } = stateAppearance(level === "ok" ? "done" : level === "warn" ? "attention" : level === "fail" ? "failed" : "idle");
  const fix = fixFor(c);
  return (
    <li className="flex items-start gap-s1 px-s2 py-1 text-sm" data-check={c.name} data-level={level}>
      <StateMark mark={mark} className="mt-1" />
      <span className="w-36 shrink-0 font-medium">{c.name}</span>
      {/* The doctor's install pointers (a bare command after "Install:") stay: they are the fix. */}
      <span className="min-w-0 flex-1 break-words text-ink-2">{fix ? plain(c.detail) : c.detail}</span>
      {fix && (
        <button type="button" className={`${button} shrink-0`} disabled={busy} onClick={() => onFix(fix)}>
          Update
        </button>
      )}
    </li>
  );
}

export function SettingsScreen({ client, installCli, appUpdater, appUpdates, releaseBuildUpdater, readAbout, tab: routedTab, visit, section, ask, rule, org, repo: routed, current, openUrl = openExternal, onNavigate, onTab }: SettingsScreenProps) {
  const store = useContext(StoreContext);
  if (!store) throw new Error("SettingsScreen needs a <StoreContext.Provider>");
  const connection = useAppState((state) => state.connection);
  const updateStatus = useAppState((state) => state.appUpdate);
  const account = useAppState((state) => state.account);
  const orgAdmin = account?.signed_in && (account.role === "owner" || account.role === "admin");
  const memberOrg = memberOrgId(account);
  const pick = useRepo();
  const { repos, setRepo } = pick;
  /* The repo a route names is the one on screen from the first paint, before the repos are known. */
  const repo = pick.repo ?? routed ?? current ?? null;
  /* The tab a route asks for (or the one its section lives on); the person's clicks after that. */
  // Integrations is a part of General, not a tab.
  const wanted: SettingsTab = routedTab ?? (section === "integrations" ? "general" : section) ?? (routed ? "project" : "general");
  const chat = useAppState((s) => chatServed(s.chat));
  const [requested, setTab] = useState<SettingsTab>(wanted);
  // Automation is Media's: with Media off its tab is not offered, and a route or history entry for it lands on General.
  const media = useMediaEnabled();
  const visible = visibleSettingsTab(requested, chat);
  const tab: SettingsTab = visible === "automation" && !media ? "general" : visible;
  // Every navigation here (a new `visit`) opens its tab again, even one to the same route.
  useEffect(() => {
    setTab(wanted);
  }, [wanted, ask, visit]);
  /* The tabs opened so far: their panels stay mounted (Pane). */
  const [seen, setSeen] = useState<ReadonlySet<SettingsTab>>(() => new Set([tab]));
  if (!seen.has(tab)) setSeen(new Set(seen).add(tab));
  const panes = { tab, seen };
  /* Start on the repo the route names, else the current session's. */
  useEffect(() => {
    const first = routed ?? current;
    if (first) setRepo(first);
  }, [routed, current, setRepo]);
  const [config, setConfig] = useState<Config | null>(null);
  const [checks, setChecks] = useState<DoctorCheck[] | null>(null);
  const [doctorError, setDoctorError] = useState<string | null>(null);
  const [meta, setMeta] = useState<Meta | null>(null);
  const [loadError, setLoadError] = useState<string | null>(null);
  const [checking, setChecking] = useState(false);
  const seq = useRef(0);
  /* Staff alone get the Staff only section and its nav button (GET /debug's `staff`). */
  const [staff, setStaff] = useState(false);
  useEffect(() => {
    let live = true;
    client.debug().then(
      (s) => {
        if (live) setStaff(s.staff);
      },
      () => {},
    );
    return () => {
      live = false;
    };
  }, [client]);

  const loadConfig = useCallback(() => {
    const mine = ++seq.current;
    return client.config(repo ?? undefined).then(
      (c) => {
        if (mine !== seq.current) return;
        setConfig(c);
        setLoadError(null);
      },
      (e: unknown) => {
        if (mine === seq.current) setLoadError(message(e));
      },
    );
  }, [client, repo]);

  const doctor = useCallback(() => {
    setChecking(true);
    // A doctor that didn't answer is a failure to show, never a clean bill.
    return client
      .doctor(repo ?? undefined)
      .then(
        (found) => {
          setChecks(found);
          setDoctorError(null);
        },
        (e: unknown) => {
          setChecks(null);
          setDoctorError(message(e));
        },
      )
      .finally(() => setChecking(false));
  }, [client, repo]);

  const loadMeta = useCallback(() => client.meta().then(setMeta, () => setMeta(null)), [client]);

  // Once the repos are known: the config and the doctor are asked for the repo on screen.
  const known = repos !== null;
  useEffect(() => {
    setConfig(null);
    if (known) void loadConfig();
  }, [loadConfig, known]);
  useEffect(() => {
    setChecks(null);
    if (known) void doctor();
  }, [doctor, known]);
  useEffect(() => {
    void loadMeta();
  }, [loadMeta]);

  /* The person's own settings (~/.brindle/config.json) as a second draft, for every project. */
  const userLoaded = useMemo(() => draftOf(config?.user ?? {}), [config]);
  const [userBase, setUserBase] = useState<Draft>(userLoaded);
  const [userDraft, setUserDraft] = useState<Draft>(userLoaded);
  if (config && userBase !== userLoaded) {
    setUserBase(userLoaded);
    setUserDraft(carryEdits(userBase, userDraft, userLoaded));
  }
  const [saving, setSaving] = useState(false);
  const [userSaved, setUserSaved] = useState<string | null>(null);
  const [userError, setUserError] = useState<string | null>(null);
  const [more, setMore] = useState(false);
  const [yours, setYours] = useState(false);
  const [optional, setOptional] = useState(false);
  /* Engine & health's Details: null follows the health (open when bad), a click decides. */
  const [details, setDetails] = useState<boolean | null>(null);
  const userDirty = changed(userLoaded, userDraft);
  const userMissing = invalid(userDraft);
  const editUser = (key: string, v: unknown) => {
    setUserSaved(null);
    setUserDraft((d) => ({ ...d, [key]: v }));
  };
  /* Your settings: saved to the person's own file, so they apply to every project. */
  const saveUser = async () => {
    if (userDirty.length === 0 || saving || userMissing.length > 0) return;
    setSaving(true);
    setUserError(null);
    try {
      const ack = await client.patchConfig({ scope: "user", values: values(userLoaded, userDraft) });
      setUserSaved(`Saved ${ack.updated.join(", ")} for every project to ${ack.path}`);
      await loadConfig();
    } catch (e) {
      setUserError(message(e));
    } finally {
      setSaving(false);
    }
  };

  const [cliState, setCliState] = useState<"idle" | "installing" | "installed" | "failed">("idle");
  const [cliError, setCliError] = useState<string | null>(null);
  /* The link the shell made, to say where: the row's own line, never a popup. */
  const [cliLink, setCliLink] = useState<string | null>(null);
  /* The engine's update: its job followed on the bus; done, the engine and the doctor are read again. */
  const upgrade = useEngineUpgrade(client, store);
  const upgraded = upgrade.state.kind === "done";
  useEffect(() => {
    if (upgraded) {
      void doctor();
      void loadMeta();
    }
  }, [upgraded, doctor, loadMeta]);
  const updating = upgrade.state.kind === "starting" || upgrade.state.kind === "running";
  const update = () => void upgrade.start();
  const fix = (f: Fix) => (f.kind === "update" ? update() : undefined);
  /* The provider rows, and the installs started from them (the app's: store/providers). */
  const providers = useProviders();
  const coding = useCodingTools(client);
  /* A sign-in ended: the rows read again say whether the provider is signed in now. */
  const signedIn = (provider: string) => async () => (await providers.reload())?.find((r) => r.provider === provider)?.signed_in === true;
  // The page shows the providers as they are now, not as of the last minute's look.
  const { reload: reloadProviders } = providers;
  useEffect(() => {
    void reloadProviders();
  }, [reloadProviders]);
  /* How each provider connects (GET /providers/{p}/connection), read with the rows and after a change. */
  const [connections, setConnections] = useState<Record<string, ProviderConnection>>({});
  /* Per provider, the newest read asked for: an older one answering late is dropped. */
  const asked = useRef<Record<string, number>>({});
  const loadConnection = useCallback(
    (provider: string) => {
      const mine = (asked.current[provider] = (asked.current[provider] ?? 0) + 1);
      return client.providerConnection(provider, repo ?? undefined).then(
        (c) => asked.current[provider] === mine && setConnections((all) => ({ ...all, [provider]: c })),
        () => undefined,
      );
    },
    [client, repo],
  );
  // Read again with every look at the providers: a sign-in, sign-out, install or turn-on changes whether each is ready.
  const rows = providers.rows;
  useEffect(() => {
    for (const r of rows ?? []) void loadConnection(r.provider);
  }, [rows, loadConnection]);
  /* A key no provider reads being set or replaced (its name). */
  const [otherEditing, setOtherEditing] = useState<string | null>(null);
  const [addingKey, setAddingKey] = useState(false);
  const [otherError, setOtherError] = useState<string | null>(null);
  const removeOther = async (name: string) => {
    setOtherError(null);
    try {
      await client.deleteKey(name);
      await loadConfig();
    } catch (e) {
      setOtherError(`Couldn't remove ${name}: ${message(e)}`);
    }
  };
  const pasteOther = (name: string) => (
    <ApiKeyPaste
      key={name}
      client={client}
      provider={null}
      expect={name}
      keys={config?.keys ?? []}
      repo={repo}
      onSaved={() => {
        setOtherEditing(null);
        setAddingKey(false);
        void loadConfig();
      }}
      onCancel={() => setOtherEditing(null)}
    />
  );
  /* A key the shell has and brindle doesn't, imported on request (POST /keys/{name}/import). */
  const [importError, setImportError] = useState<string | null>(null);
  const importShellKey = async (name: string) => {
    setImportError(null);
    try {
      await client.importKey(name, repo ?? undefined);
      await loadConfig();
      // The key may make its provider ready to launch.
      for (const r of rows ?? []) void loadConnection(r.provider);
    } catch (e) {
      setImportError(`Couldn't import ${name}: ${message(e)}`);
    }
  };
  // Opened from the sidebar's problem line: scrolled to Providers, again once the sections above it have loaded.
  const placed = config !== null;
  useEffect(() => {
    if (section && tab === section) document.getElementById(section)?.scrollIntoView?.({ behavior: "smooth", block: "start" });
  }, [section, ask, placed, tab]);
  const install = async () => {
    if (!installCli) return;
    setCliState("installing");
    setCliError(null);
    try {
      const link = await installCli();
      setCliLink(link && typeof link === "object" && typeof link.path === "string" ? link.path : null);
      setCliState("installed");
    } catch (e) {
      setCliState("failed");
      setCliError(message(e));
    }
  };

  const health = checks?.filter((c) => !isOptional(c) && !inSignInRows(c)) ?? [];
  const optionals = checks?.filter((c) => isOptional(c) && !inSignInRows(c)) ?? [];
  // What needs attention here: the sign-in rows show their own state in their own section.
  const wrong = health.filter((c) => c.level !== "ok" || c.name === "brindle update").length;
  const upgradeNotice = checks ? updateNotice(checks) : undefined;
  // Details: closed unless health is bad (a failed check or a doctor that didn't answer), until the user chooses.
  const healthBad = !!doctorError || health.some((c) => c.level === "fail");
  const detailsOpen = details ?? healthBad;
  const common = YOURS.filter((s) => s.common);
  const others = YOURS.filter((s) => !s.common);
  const shown = SETTINGS.map((s) => s.key);
  // What the person set for every repo that has no row here (permission_policy_default is brindle's, not theirs).
  const yourLines = userLines(config?.user ?? {}).filter(([k]) => !shown.includes(k) && k !== "permission_policy_default" && k !== "paused_session_retention");
  const yourRow = (s: Setting) => <SettingRow key={s.key} s={s} value={userDraft[s.key]} dirty={userDirty.includes(s.key)} disabled={saving} onChange={(v) => editUser(s.key, v)} />;
  /* What a tab needs a repo for (the config and doctor are read for it), when there is none yet. */
  const noRepo = repos && repos.length === 0 && <p className="text-ink-3">{NO_REPO}</p>;

  return (
    <section className="flex min-h-0 flex-col gap-s3" aria-label="Settings">
      <PageHeader title="Settings" lede={LEDE[tab]} />
      <div className="flex min-h-0 flex-col gap-s3" data-tab={tab}>
      {tab !== "account" && tab !== "usage" && tab !== "project" && tab !== "privacy" && noRepo}
      {tab !== "account" && tab !== "usage" && tab !== "project" && tab !== "privacy" && loadError && (
        <div role="alert" className={`${notice} flex items-center justify-between gap-s2`}>
          <span>Could not load settings: {loadError}</span>
          <button type="button" className={button} onClick={() => void loadConfig()}>
            Retry
          </button>
        </div>
      )}
      {chat && (
        <Pane id="notifications" {...panes}>
          <Notifications client={client} />
        </Pane>
      )}
      <Pane id="account" {...panes}>
        <AccountPanel client={client} openUrl={openUrl} orgLink={org ? { org, ask: ask ?? 0 } : undefined} onNavigate={(to) => (to === "settings" ? (onTab ? onTab("general") : setTab("general")) : onNavigate?.(to))} />
      </Pane>
      <Pane id="usage" {...panes}>
        <UsagePanel ask={ask} />
      </Pane>
      <Pane id="project" {...panes}>
        {repo ? (
          <section className="flex min-h-0 flex-col gap-s3" aria-label="Project settings" data-testid="project-settings">
            <div className="flex flex-wrap items-center gap-s1 text-sm text-ink-2">
              <span>Settings for</span>
              {repos && repos.length > 1 ? <RepoSelect {...pick} repo={repo} /> : <span className="font-medium text-ink">{repos?.find((r) => r.repo_root === repo)?.name ?? repo.split("/").filter(Boolean).pop()}</span>}
            </div>
            <RepoSettings key={repo} client={client} repo={repo} />
          </section>
        ) : (
          noRepo
        )}
      </Pane>
      <Pane id="general" {...panes}>
        {tab === "general" && <ProviderUpdatesSetting key={account?.org_id ?? ""} client={client} />}
        <VisualsSetting client={client} field="visuals_enabled" />
        <VisualsSetting client={client} />
        <VisualsSetting client={client} field="definition_review" />
        <MediaSetting client={client} active={tab === "general"} onAutomation={() => (onTab ? onTab("automation") : setTab("automation"))} />
      <div className="border-t border-line">
        <Row label="Appearance">
          <ThemeToggle choices />
        </Row>
        <Row label="Time format">
          <TimeFormatChoices />
        </Row>
      </div>
      {config && (
        <Section id="your-settings" title="Your settings" blurb="Saved to ~/.brindle/config.json and applied to every project, unless a repo sets one itself." testId="your-settings">
          {common.map(yourRow)}
          <QuotaSwitchSetting client={client} />
          <PausedSessionRetention client={client} />
          {more && others.map(yourRow)}
          <div className="flex flex-col gap-1 px-s2 py-1">
            <div className="flex flex-wrap items-center gap-s2">
              <More open={more} onToggle={() => setMore((m) => !m)} count={others.length} />
              {yourLines.length > 0 && <More open={yours} onToggle={() => setYours((y) => !y)} label="Other settings you have" count={yourLines.length} />}
            </div>
            {yours && <RestOfConfig lines={yourLines} testId="user-rest" note="~/.brindle/config.json: what you have set for every repo, which a repo's own files override." />}
          </div>
          {(userDirty.length > 0 || userSaved || userError) && (
            <div className="flex flex-col gap-s1 px-s2 py-s1" data-testid="user-save">
              {userDirty.length > 0 && (
                <div className="flex flex-wrap items-center gap-s2">
                  <span className="text-sm font-medium">{userDirty.length === 1 ? "1 change" : `${userDirty.length} changes`}, for every project</span>
                  <span className="flex-1" />
                  <button type="button" className={quiet} disabled={saving} onClick={() => setUserDraft(userLoaded)}>
                    Discard
                  </button>
                  <LoadingButton className={button} busy={saving} disabled={saving || userMissing.length > 0} onClick={() => saveUser()}>
                    Save your settings
                  </LoadingButton>
                </div>
              )}
              {userMissing.length > 0 && userDirty.length > 0 && (
                <p className={notice} data-testid="settings-invalid">
                  {userMissing.map((k) => SETTINGS.find((s) => s.key === k)?.label ?? k).join(", ")} needs a number: the engine keeps what is saved as it is, and an empty value would break it.
                </p>
              )}
              {userSaved && userDirty.length === 0 && (
                <p role="status" className={notice}>
                  {userSaved}
                </p>
              )}
              {userError && (
                <p role="alert" className={notice}>
                  Could not save: {userError}
                </p>
              )}
            </div>
          )}
        </Section>
      )}

      <DocSwitches client={client} />
      <TeamDestination client={client} />
      <Integrations client={client} reveal={section === "integrations"} />
      </Pane>

      <Pane id="automation" {...panes}>
        {media && tab === "automation" && <MediaAutomation client={client} />}
      </Pane>
      <Pane id="permissions" {...panes}>
          {config && (
            <Section id="you" title="How your agents ask you" blurb="For each CLI, whether its requests wait for you or it decides more itself. A profile's own permission mode wins." testId="user-settings">
              <PermissionMode client={client} />
            </Section>
          )}

          <Permissions client={client} rule={rule} ask={ask} />

          <Section id="organization" title="Organization" blurb="Your organization's members, their roles, and the approval limits it sets." testId="org-approvals">
            <Row label="Organization approvals" help="For an organization's admins: assign roles and set which approvals members may save." wide>
              <OrgApprovals client={client} />
            </Row>
            <Row label="Review policies" help="Enterprise: who must approve a plan before it is built." wide>
              <ReviewPolicies client={client} />
            </Row>
          </Section>
      </Pane>

      <Pane id="providers" {...panes}>
      <Section
        id="providers"
        title="Coding tools"
        blurb="The agents brindle runs for you."
        testId="providers"
      >
        {coding.error && (
          <p className={`${notice} mx-s2 my-s1`} role="alert">
            Couldn't read the coding tools' setup: {coding.error}{" "}
            <button type="button" className={textAction} onClick={coding.reload}>
              Try again
            </button>
          </p>
        )}
        {providers.rows === null ? (
          <div className="flex items-center gap-s2 px-s2 py-s1 text-sm text-ink-3" data-testid="providers-loading">
            {providers.error ? (
              <>
                <span className="text-fail">Couldn't look for the providers: {plain(providers.error)}</span>
                <button type="button" className={quiet} onClick={() => void providers.reload()}>
                  Try again
                </button>
              </>
            ) : (
              "Looking for the providers…"
            )}
          </div>
        ) : (
          <>
            {/* The rows kept from the last look, and why the newest look failed. */}
            {providers.error && (
              <div className="flex flex-wrap items-center gap-s2 px-s2 py-s1 text-sm" role="alert" data-testid="providers-refresh-error">
                <span className="text-fail">Couldn't look for the providers again: {plain(providers.error)}</span>
                <button type="button" className={quiet} onClick={() => void providers.reload()}>
                  Try again
                </button>
              </div>
            )}
            <div className="divide-y divide-line border-b border-line px-s2">
              {providers.rows.map((r) => (
                <ProviderRowView
                  key={r.provider}
                  client={client}
                  repo={repo}
                  connection={connections[r.provider] ?? null}
                  keys={config?.keys ?? null}
                  onChanged={() => {
                    void loadConnection(r.provider);
                    void loadConfig();
                  }}
                  row={r}
                  install={providers.installs[r.provider]}
                  detectError={providers.error}
                  check={signedIn(r.provider)}
                  onInstall={() => void providers.install(r.provider)}
                  onTurnOn={(path) => providers.turnOn(r.provider, path)}
                  onDismiss={() => providers.dismiss(r.provider)}
                  onRemove={() => providers.remove(r.provider)}
                  onSignOut={() => providers.signOut(r.provider)}
                  onLookAgain={() => void providers.reload()}
                  setup={coding.tools.find((t) => t.name === r.provider)}
                  onSetup={(change) => coding.save(r.provider, change)}
                />
              ))}
            </div>
          </>
        )}
        {/* A key the shell exports and brindle doesn't keep yet: imported on request, never on its own. */}
        {config?.keys
          .filter((k) => k.importable)
          .map((k) => (
            <div key={k.name} className="flex flex-wrap items-center gap-s2 px-s2 py-s1 text-sm text-ink-2" data-testid={`key-import-${k.name}`}>
              <span>
                Found <span className={mono}>{k.name}</span> in your shell, not saved in brindle.
              </span>
              <button type="button" className={button} onClick={() => void importShellKey(k.name)}>
                Import
              </button>
            </div>
          ))}
        {importError && (
          <p className={`${notice} mx-s2 my-s1`} role="alert">
            {importError}
          </p>
        )}
      </Section>

      <LocalModels key={repo ?? ""} client={client} repo={repo ?? undefined} />

      <Section id="github" title="Code hosting" blurb="Private repositories, pull requests and CI results." testId="github">
        <GithubRow client={client} />
      </Section>

      {/* Keys a profile names (api_key_env) that no provider reads: only the added ones are listed. */}
      {config && config.keys.some(otherKey) && (
        <Section id="model-keys" title="API keys" blurb={`For agents that use another model provider. Stored ${keyPlace()}.`} testId="other-keys">
          <ul className="divide-y divide-line border-b border-line px-s2">
            {config.keys.filter((k) => otherKey(k) && k.set).map((k) => (
              <li key={k.name} data-testid={`other-key-${k.name}`} data-set={k.set}>
                <div className="flex h-[52px] items-center gap-3">
                  <BrandMark name={keyTitle(k.name)} />
                  <span className="w-[120px] shrink-0 truncate text-sm font-medium">{keyTitle(k.name)}</span>
                  <span className={`min-w-0 flex-1 truncate text-[13px] text-ink-3 ${mono}`}>{k.name}</span>
                  <span className="inline-flex shrink-0 items-center gap-1.5 text-xs font-medium text-pass"><span aria-hidden>✓</span><span className={mono}>••••{k.last4}</span></span>
                  <button type="button" className={textAction} onClick={() => setOtherEditing(otherEditing === k.name ? null : k.name)}>Replace</button>
                  <button type="button" className={textAction} onClick={() => void removeOther(k.name)}>Remove</button>
                </div>
                {otherEditing === k.name && <div className="pb-3 pl-9">{pasteOther(k.name)}</div>}
              </li>
            ))}
            {config.keys.some((k) => otherKey(k) && !k.set) && (
              <li>
                <button type="button" className="flex h-[52px] w-full items-center gap-3 text-left focus-visible:outline-2 focus-visible:outline-ink" aria-expanded={addingKey} onClick={() => { setAddingKey(!addingKey); setOtherEditing(null); }}>
                  <span aria-hidden className="grid size-6 shrink-0 place-items-center text-lg text-ink-3">+</span>
                  <span className="w-[120px] shrink-0 whitespace-nowrap text-sm font-medium">More providers</span>
                  <span className="min-w-0 flex-1 truncate text-[13px] text-ink-3">{addingKey ? "Pick one to paste its key" : `${config.keys.filter((k) => otherKey(k) && !k.set).slice(0, 4).map((k) => keyTitle(k.name)).join(", ")} and others, with your own key`}</span>
                  <span aria-hidden className="grid size-7 place-items-center text-ink-3">
                    <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round" style={{ transform: addingKey ? "rotate(180deg)" : undefined }}><path d="m6 9 6 6 6-6" /></svg>
                  </span>
                </button>
                {addingKey && (
                  <ul className="grid grid-cols-1 gap-x-s3 border-t border-line py-1 sm:grid-cols-2">
                    {config.keys.filter((k) => otherKey(k) && !k.set).map((k, i, unset) => {
                      /* The key box opens under the pair of rows that holds the picked one. */
                      const picked = unset.findIndex((u) => u.name === otherEditing);
                      const rowEnd = i % 2 === 1 || i === unset.length - 1;
                      return (
                        <Fragment key={k.name}>
                          <li>
                            <button type="button" data-testid={`other-key-${k.name}`} data-set={k.set} aria-expanded={otherEditing === k.name} className={`flex h-11 w-full items-center gap-3 rounded-md px-1 text-left hover:bg-surface-2 focus-visible:outline-2 focus-visible:outline-ink ${otherEditing === k.name ? "bg-surface-2" : ""}`} onClick={() => setOtherEditing(otherEditing === k.name ? null : k.name)}>
                              <BrandMark name={keyTitle(k.name)} />
                              <span className="min-w-0 flex-1 truncate text-sm">{keyTitle(k.name)}</span>
                              <svg aria-hidden width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round" className="text-ink-3" style={{ transform: otherEditing === k.name ? "rotate(90deg)" : undefined }}><path d="m9 6 6 6-6 6" /></svg>
                            </button>
                          </li>
                          {rowEnd && picked >= 0 && picked >> 1 === i >> 1 && <li className="py-s1 pl-10 sm:col-span-2">{pasteOther(otherEditing!)}</li>}
                        </Fragment>
                      );
                    })}
                  </ul>
                )}
              </li>
            )}
          </ul>
          {otherError && (
            <p className={notice} role="alert">
              {otherError}
            </p>
          )}
        </Section>
      )}
      </Pane>

      <Pane id="format" {...panes}>
        <DocFormat client={client} />
      </Pane>

      <Pane id="organization" {...panes}>
        {orgAdmin ? <Organization key={`${account.org_id}:${account.email}`} client={client} adminOrgId={account.org_id} />
          : memberOrg ? <MemberDiskPolicy key={JSON.stringify([memberOrg, account?.subject])} client={client} org={memberOrg} subject={account?.subject} />
          : <p className="text-sm text-ink-3">Sign in to an organization to see its settings.</p>}
      </Pane>
      <Pane id="storage" {...panes}>
        <Storage client={client} />
      </Pane>
      <Pane id="privacy" {...panes}>
        <Privacy client={client} openUrl={openUrl} />
      </Pane>

      <Pane id="about" {...panes}>
      <Section
        id="engine"
        title="Engine & health"
        blurb={doctorError ? "The checks didn't run." : checks === null ? "Checking…" : wrong === 0 ? "Everything brindle needs is here." : wrong === 1 ? "1 thing needs attention." : `${wrong} things need attention.`}
        actions={
          <button type="button" className={quiet} disabled={checking} onClick={() => void doctor()}>
            {checking ? "Checking…" : doctorError ? "Try again" : "Check again"}
          </button>
        }
        testId="engine"
      >
        <div className="flex flex-col gap-s1 px-s2 py-s1" data-testid="engine-health-summary">
          <div className="flex flex-wrap items-center gap-x-s2 gap-y-1 text-xs text-ink-2">
            {meta ? <span className={mono}>brindle {meta.engine_version}</span> : <span>No engine</span>}
            <span data-testid="health-status" data-bad={healthBad ? "true" : "false"} className={healthBad ? "text-fail" : undefined}>
              {doctorError ? "Checks didn't run" : checks === null ? "Checking…" : wrong === 0 ? "Healthy" : wrong === 1 ? "1 needs attention" : `${wrong} need attention`}
            </span>
            {cliState !== "idle" && (
              <span data-testid="cli-status">{cliState === "installing" ? "Installing CLI…" : cliState === "installed" ? "CLI installed" : "CLI install failed"}</span>
            )}
            <span className="flex-1" />
            {upgradeNotice && upgrade.state.kind === "idle" && (
              <button type="button" className={main} onClick={update}>
                Update brindle
              </button>
            )}
            {upgrade.state.kind !== "idle" && (
              <span data-testid="update-status">{upgrade.state.kind === "done" ? "Updated" : upgrade.state.kind === "failed" ? "Update failed: see Details" : "Updating…"}</span>
            )}
            <More open={detailsOpen} onToggle={() => setDetails(!detailsOpen)} label="Details" />
          </div>
        </div>
        {detailsOpen && (
          <div data-testid="engine-details">
            {upgrade.state.kind !== "idle" && (
              <div className="px-s2 py-1">
                <UpgradeCard state={upgrade.state} onDismiss={upgrade.dismiss} />
              </div>
            )}
        <Row label="Daemon connection" help="The live connection between the app and brindle." testId="daemon-connection">
          <span className="text-xs text-ink-2" data-testid="connection">daemon · {connection === "open" ? "connected" : connection === "closed" ? "reconnecting…" : connection === "unauthorized" ? "token refused" : connection === "connecting" ? "connecting…" : "no engine"}</span>
        </Row>
        <Row
          label="Engine"
          help={
            upgradeNotice ? (
              <span className="font-medium text-ink" data-testid="update-notice">
                {plain(upgradeNotice)}
              </span>
            ) : upgradeNotice === undefined ? (
              meta ? "Whether a newer brindle is out comes from the health check, which hasn't answered." : "Not connected."
            ) : (
              "Up to date, as far as the last check against PyPI went."
            )
          }
          testId="engine-row"
        >
          {meta && (
            <span className={`${mono} text-xs text-ink-2`}>
              brindle {meta.engine_version} · API {meta.api_version}
              {meta.airgap ? " · air-gapped" : ""}
            </span>
          )}
        </Row>
        <Row
          label="Command-line tool"
          help={cliState === "installed" ? `Installed${cliLink ? ` as ${cliLink}` : ""}: a terminal can run brindle now.` : cliError ? `Could not install: ${cliError}` : installCli ? "Puts the brindle command on your PATH, so a terminal can run it." : "Puts the brindle command on your PATH. Not in this build yet: it comes with the bundled engine."}
          testId="install-cli"
        >
          <button type="button" className={button} disabled={!installCli || cliState === "installing" || cliState === "installed"} title={installCli ? undefined : "Not in this build yet"} onClick={() => void install()}>
            {cliState === "installing" ? "Installing…" : cliState === "installed" ? "Installed" : "Install command-line tool"}
          </button>
        </Row>
        {doctorError && (
          <p role="alert" className={`${notice} m-s2`} data-testid="doctor-error">
            Could not run the checks: {doctorError}
          </p>
        )}
        {checks && (
          <ul className="flex flex-col py-1" data-testid="doctor">
            {health.map((c) => (
              <HealthRow key={`${c.name}:${c.detail}`} c={c} busy={updating} onFix={fix} />
            ))}
          </ul>
        )}
        {optionals.length > 0 && (
          <div className="flex flex-col gap-1 px-s2 py-1">
            <More open={optional} onToggle={() => setOptional((o) => !o)} label="Only some setups need these" count={optionals.length} />
            {optional && (
              <ul className="-mx-s2 flex flex-col" data-testid="doctor-optional">
                {optionals.map((c) => (
                  <HealthRow key={`${c.name}:${c.detail}`} c={c} busy={updating} onFix={fix} />
                ))}
              </ul>
            )}
          </div>
        )}
          </div>
        )}
      </Section>

      {staff && (
        <Section id="staff" title="Staff only" blurb="Internal tools for Brindle staff. Not shown to customers." staff testId="staff-only">
          <DebugLogging client={client} />
          <AppUpdate client={client} updater={appUpdater} release={releaseBuildUpdater} readAbout={readAbout} />
        </Section>
      )}

      <About read={readAbout} updates={appUpdates} status={updateStatus} engine={meta?.engine_version} />
      </Pane>
      </div>
    </section>
  );
}
