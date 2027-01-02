/* The session header's usage reading, beside Token saving and Pause: the plan usage of the provider the
   agent on screen runs on, by name ("Claude 41%" beside a small meter), from the same reads Account › Usage
   and Agents use. Quiet while there is room; near a limit it names the window that is filling, and at a
   limit says so in red. A second provider joins it only when that one is running low or at its limit.
   Hover or focus keeps the full plan details available, even when the session has no inline reading: when
   each window resets, and the session's tokens so far. A click opens Account › Usage, or, given a `menu`
   (the session's Save capacity switches), a small menu with it and a way on to Account › Usage. */

import { useTimeFormat } from "../../lib/timeFormat";
import { useContext, useEffect, useId, useMemo, useRef, useState, type ReactNode } from "react";
import type { ProviderUsage, Usage } from "../../api/client";
import { DaemonContext } from "../../api/context";
import { connected } from "../../api/providers";
import type { AgentDTO, Forecast } from "../../api/schema";
import type { Route } from "../../routes";
import { fullest, nowSeconds, planWindows, providerName, when, WARN } from "../../screens/Account/usage";
import { tokenCount } from "../../screens/Session/Native/Header";
import { useProviders } from "../../store/providers";
import { UsageContext, weeklyReading, type WeeklyReading } from "../../store/usage";
import { useDismiss } from "../../media/useDismiss";
import { useNarrowMenuStyle } from "../../screens/Session/AgentMenu";
import { LeafIcon } from "../icons";
import { TIP } from "../ui";
import { answerWithin } from "../../lib/answerWithin";

/* A provider's status, from the same read Agents uses: on track, running low (token saving is on for it:
   a forecast alone warns of nothing), a confirmed limit, or unknown (neutral). The words go with the colour. */
type UsageStatus = "ok" | "warn" | "limit" | "unknown";
const STATUS_LABEL: Record<UsageStatus, string> = { ok: "On track", warn: "Running low", limit: "Limit reached", unknown: "Usage unknown" };
const FORECAST_STATUS: Record<Forecast["state"], UsageStatus> = { on_track: "ok", shortfall: "ok", limited: "limit", unknown: "unknown" };

interface ShownProvider {
  provider: string;
  /* % used of its weekly window; null while the provider has no reading yet. */
  used: number | null;
  resetsAt: number | null;
  /* When the forecast says the window runs out (a shortfall). */
  exhaustsAt: number | null;
  status: UsageStatus;
}

/* Antigravity reports one weekly window per model group ("<group> weekly"), which planWindows leaves out:
   its reading is the fullest of them. */
function groupedWeekly(provider: ProviderUsage): WeeklyReading | undefined {
  if (provider.provider !== "antigravity") return undefined;
  const weeklies = provider.known ? provider.windows.filter((w) => w.minutes === 10080) : [];
  if (weeklies.length === 0) return undefined;
  const top = weeklies.reduce((a, b) => (b.used > a.used ? b : a));
  return { provider: provider.provider, used: top.used, resetsAt: top.resets_at };
}

/* The window the inline words are about when the provider's own line doesn't name it: a 5-hour (or other)
   window that is filling or at its limit, beside the weekly reading that line carries. */
interface Bound {
  provider: string;
  name: string;
  /* % used of it; null for a limit no window accounts for. */
  used: number | null;
  resetsAt: number;
}

function boundWindow(own: ShownProvider | undefined, live: ProviderUsage | undefined): Bound | null {
  if (!own || !live) return null;
  let window = null;
  if (own.status === "limit") {
    const at = live.limited_until ?? own.resetsAt;
    window = planWindows(live).find((w) => w.resets_at === at) ?? null;
    // No window resets then: the limit's own time still has to be said.
    if (!window && at != null && at !== own.resetsAt) return { provider: own.provider, name: "Limit", used: null, resetsAt: at };
  } else {
    const top = fullest(live);
    if (top && top.used >= WARN) window = top;
  }
  if (window?.resets_at == null || (window.name === "weekly" && window.resets_at === own.resetsAt)) return null;
  return { provider: own.provider, name: `${window.name} limit`, used: window.used, resetsAt: window.resets_at };
}

const boundWords = (bound: Bound, now: number) => `${bound.name} resets ${when(bound.resetsAt, now)}`;

/* The reading's accessible name: each provider's name, status and % used, the window the reading is about
   when that isn't the weekly one, whether Save capacity is on, then where a click goes. Resets are the
   hover's, its description. */
const usageLabel = (shown: ShownProvider[], bound: Bound | null, menu = false, saving = false) => [
  ...shown.map((s) => `${providerName(s.provider)} ${STATUS_LABEL[s.status]}${s.used != null ? `, ${Math.round(s.used)}% used` : ""}`),
  ...(bound?.used != null ? [`${bound.name} ${Math.round(bound.used)}% used`] : []),
  ...(saving ? ["Saving capacity"] : []),
  menu ? "Usage and saving" : "Open Account Usage",
].join(". ");

/* The run-out of the window that governs the forecast (not an overage-buffered window that doesn't bind). */
function exhaustionOf(forecast?: Forecast): number | null {
  return forecast?.windows.find((w) => w.scope === forecast.governing_window)?.exhausts_at ?? null;
}

/* Refresh when the feed reports a different reading or account. */
const NO_FORECAST: { forecasts: Forecast[]; saving: string[] } = { forecasts: [], saving: [] };
const FORECAST_MAX_AGE_SECONDS = 120;

function useForecasts(repo: string | undefined, usage: Usage | null): typeof NO_FORECAST {
  const client = useContext(DaemonContext);
  const [read, setRead] = useState(NO_FORECAST);
  const revision = usage && JSON.stringify([
    usage.claude_usage_scope ?? null, usage.codex_usage_scope ?? null,
    usage.providers.map((p) => [
      // Codex's live usage stamps the read time even when the windows are unchanged.
      p.provider, p.known, p.limited, p.limited_until, p.provider === "codex" ? null : p.updated_at,
      p.windows.map((w) => [w.name, w.used, w.resets_at, w.minutes]),
    ]),
  ]);
  // A changed reading invalidates an in-flight result. Equivalent polls can
  // still refresh an expired projection or rediscover settings and profiles.
  const request = useMemo(() => ({
    active: false, pending: false, refreshAt: 0, client, repo, revision,
  }), [client, repo, revision]);
  useEffect(() => {
    request.active = true;
    return () => { request.active = false; };
  }, [request]);
  useEffect(() => {
    const { client, repo } = request;
    if (!client || !repo || request.pending || Date.now() / 1000 < request.refreshAt) return;
    request.pending = true;
    const started = Date.now() / 1000;
    void answerWithin(client.routing(repo, { learned: false })).then((routing) => {
      if (!request.active) return;
      const forecasts = routing.forecast ?? [];
      request.refreshAt = Math.min(started + FORECAST_MAX_AGE_SECONDS,
        ...forecasts.flatMap((f) => f.next_expiry == null ? [] : [f.next_expiry]));
      setRead({ forecasts, saving: routing.saving ?? [] });
    }, () => {
      request.refreshAt = 0;
      if (request.active) setRead(NO_FORECAST);
    }).finally(() => { request.pending = false; });
  }, [request, usage]);
  return read;
}

/* Each click is its own request, so a second one with Account open scrolls back to Usage. */
let usageAsks = 0;
export const usageRoute = (): Route => ({ screen: "account", section: "usage", ask: ++usageAsks });

/* Live readings win over saved ones. The tooltip keeps the fullest remaining plan after any confirmed
   limit. The inline warning can surface a different provider that's running short. */
function useSessionUsage(repo: string, provider: string | undefined, sessionProvider: string | undefined) {
  const client = useContext(DaemonContext);
  const feed = useContext(UsageContext);
  const usage = feed?.usage ?? null;
  const { rows: providerRows } = useProviders();
  const rowOf = (name: string) => providerRows?.find((r) => r.provider === name);
  const reports = !!provider && provider !== "native" && provider !== "opencode" && rowOf(provider)?.signed_in !== false;
  const { forecasts, saving } = useForecasts(reports || sessionProvider ? repo : undefined, usage);

  const readings = new Map<string, WeeklyReading>();
  for (const reading of [...(usage?.providers.flatMap((p) => weeklyReading(p) ?? groupedWeekly(p) ?? []) ?? []), ...(feed?.saved ?? [])]) {
    if (rowOf(reading.provider)?.signed_in !== false && !readings.has(reading.provider)) readings.set(reading.provider, reading);
  }
  // Every connected provider gets an entry: one with no reading yet (or a limit) shows neutral (or red) rather than none.
  const withReading = [...readings.values()].map((r) => ({ ...r, limited: usage?.providers.find((p) => p.provider === r.provider)?.limited ?? false }));
  // Connected: the provider's row in the providers feed when it has one (not signed out), else usage knows it.
  const withoutReading = (usage?.providers ?? [])
    .filter((p) => {
      const row = rowOf(p.provider);
      return (row ? connected(row) && row.signed_in !== false : p.known) && !readings.has(p.provider);
    })
    .map((p) => ({ provider: p.provider, used: null, resetsAt: p.limited ? p.limited_until : null, limited: p.limited }));
  // A limit comes first (it is what the person must see), then the fullest reading, then a provider with none.
  const ranked = [...withReading, ...withoutReading].sort((a, b) => Number(b.limited) - Number(a.limited) || (b.used ?? -1) - (a.used ?? -1));
  const described = ranked.map((entry): ShownProvider => {
    const warned = saving.includes(entry.provider);
    // Saving may be for one model's cap, whose own forecast is the one running short.
    const forecast = forecasts.find((f) => f.provider === entry.provider && (!warned || f.state === "shortfall"));
    // A confirmed limit wins over the forecast, which may be stale or from another repo.
    const status: UsageStatus = entry.limited ? "limit" : !forecast ? "unknown" : warned ? "warn" : FORECAST_STATUS[forecast.state];
    return { ...entry, exhaustsAt: exhaustionOf(forecast), status };
  });
  const own = reports ? described.find((entry) => entry.provider === provider) : undefined;
  const others = described.filter((entry) => entry !== own);
  const second = others.find((entry) => entry.status === "limit") ?? others.find((entry) => entry.status === "warn");
  const primary = own ?? described.find((entry) => entry.provider === sessionProvider);
  const shown = primary ? [primary, ...described.filter((entry) => entry !== primary).slice(0, 1)] : [];
  const live = reports ? usage?.providers.find((p) => p.provider === provider) : undefined;
  const warning = !!live && (live.limited || planWindows(live).some((window) => window.used >= WARN));
  const failed = feed?.error != null;
  const pending = feed?.checking || (client && feed && !usage && !failed);
  const checking = reports && !!pending && (provider === "claude" || provider === "codex");
  return { own, second, shown, live, warning, failed: reports && failed, checking };
}

/* The session's tokens, asked for each time the hover opens. Null (no line) from an older engine or after a
   failed read; an answer for another session is dropped. */
function useSessionTokens(root: string | undefined, open: boolean): number | null {
  const client = useContext(DaemonContext);
  const [read, setRead] = useState<{ root: string; tokens: number | null } | null>(null);
  useEffect(() => {
    if (!client || !root || !open) return;
    let current = true;
    void client.sessionTokens(root).then(
      (tokens) => { if (current) setRead({ root, tokens }); },
      () => { if (current) setRead(null); },
    );
    return () => { current = false; };
  }, [client, root, open]);
  return read && read.root === root ? read.tokens : null;
}

/* On hover or focus: each provider's full name, status, % used, projected run-out and reset, then the
   session's tokens. */
function UsageTip({ id, shown, bound, root, open }: { id: string; shown: ShownProvider[]; bound: Bound | null; root?: string; open: boolean }) {
  useTimeFormat();
  const now = nowSeconds();
  const tokens = useSessionTokens(root, open);
  return (
    <span role="tooltip" id={id} hidden={!open} className={`${TIP} right-0 top-full mt-2 py-2 font-normal`} data-testid="usage-tip">
      {shown.map((s) => (
        <span key={s.provider} className="block" data-testid="usage-provider" data-provider={s.provider} data-state={s.status}>
          <b className="font-semibold">{providerName(s.provider)}</b> · {STATUS_LABEL[s.status]}{s.used != null && <> · {Math.round(s.used)}% used</>}
          {s.status === "warn" && s.exhaustsAt != null && <> · May run out {when(s.exhaustsAt, now)}</>}
          {/* With no weekly reading, the line's only reset is the limit's, which the named window then says. */}
          {s.resetsAt != null && !(s.used == null && bound?.provider === s.provider && bound.resetsAt === s.resetsAt) && <> · Resets {when(s.resetsAt, now)}</>}
          {bound?.provider === s.provider && <> · {boundWords(bound, now)}</>}
        </span>
      ))}
      {tokens != null && <span className="block" data-testid="usage-tokens">This session · {tokenCount(tokens)} tokens</span>}
    </span>
  );
}

type Tone = "ok" | "warn" | "limit";
const TONE_TEXT: Record<Tone, string> = { ok: "text-ink-2", warn: "font-medium text-ink", limit: "font-medium text-fail" };
/* The Account page's meter, smaller: grey while there is room, ink when close, red at the limit. */
const TONE_FILL: Record<Tone, string> = { ok: "bg-ink-3", warn: "bg-ink", limit: "bg-fail" };

/* The reading's words and how full its meter is: the weekly window while there is room; the window that is
   filling once one is close; the limit once it is reached. When a window resets is the hover's to say. */
function reading(own: ShownProvider, live: ProviderUsage | undefined, now: number): { text: string; used: number | null } {
  const name = providerName(own.provider);
  if (own.status === "limit") return { text: `${name} limit reached`, used: 100 };
  const top = live ? fullest(live) : null;
  if (top && top.used >= WARN) return { text: `${name} ${Math.round(top.used)}% of ${top.name} limit`, used: top.used };
  if (own.used == null) return { text: `${name} ${STATUS_LABEL[own.status].toLowerCase()}`, used: null };
  const percent = `${name} ${Math.round(own.used)}%`;
  if (own.status === "warn" && own.exhaustsAt != null) return { text: `${percent} · may run out ${when(own.exhaustsAt, now)}`, used: own.used };
  return { text: percent, used: own.used };
}

export function SessionUsage({ repo, root, agent, sessionProvider = agent?.provider, onOpen, menu, saving }: {
  repo: string;
  /* The session's root agent, whose tokens the hover counts. */
  root?: string;
  /* The agent on screen; none while no agent is shown. */
  agent?: Pick<AgentDTO, "provider" | "route"> | null;
  /* The supervisor's provider for the card when the selected agent has no plan reading. */
  sessionProvider?: string;
  /* To Account › Usage. */
  onOpen?(): void;
  /* Controls a click shows above the way to Account › Usage. */
  menu?: ReactNode;
  /* Save capacity is on: a leaf before the reading. */
  saving?: boolean;
}) {
  useTimeFormat();
  // Requests that go by a route of their own (an API key, a cloud account, a model on this machine) spend no plan.
  const provider = agent && !agent.route ? agent.provider : undefined;
  const { own, second, shown, live, warning, failed, checking } = useSessionUsage(repo, provider, sessionProvider);
  const tone: Tone = own?.status === "limit" ? "limit" : warning || own?.status === "warn" ? "warn" : "ok";
  // A provider with no weekly reading says nothing while all is well: the header already names its model.
  const said = own && (own.used != null || tone !== "ok") ? reading(own, live, nowSeconds()) : null;
  const state = said ? "reading" : checking ? "checking" : failed ? "failed" : shown.length ? "details" : "none";
  // With no session there is nothing to count; with one, the button stays for its tokens on hover.
  if (state === "none" && root == null) return null;
  return (
    <UsageButton shown={shown} bound={boundWindow(own, live)} root={root} provider={own?.provider ?? shown[0]?.provider ?? provider}
      state={state} tone={said ? tone : undefined} onOpen={onOpen} menu={menu} saving={saving}>
      {saving && <span className="flex-none text-pass" data-testid="usage-saving" title="Saving capacity"><LeafIcon size={13} /></span>}
      {said ? (
        <>
          {said.used != null && (
            <span aria-hidden="true" className="h-[5px] w-10 flex-none overflow-hidden rounded-[3px] bg-line-strong" data-testid="usage-meter">
              <span className={`block h-full rounded-[3px] ${TONE_FILL[tone]}`} style={{ width: `${Math.min(100, Math.max(4, said.used))}%` }} />
            </span>
          )}
          <span>{said.text}</span>
          {second && (
            <span className={second.status === "limit" ? "font-medium text-fail" : "font-medium text-ink"} data-testid="usage-second" data-provider={second.provider} data-state={second.status}>
              {providerName(second.provider)} {STATUS_LABEL[second.status].toLowerCase()}
            </span>
          )}
        </>
      ) : state === "checking" ? "Checking usage…" : state === "failed" ? "Usage unavailable" : "Usage"}
    </UsageButton>
  );
}

function UsageButton({ shown, bound, root, provider, state, tone, onOpen, menu, saving, children }: {
  shown: ShownProvider[];
  bound: Bound | null;
  root?: string;
  provider?: string;
  state: "reading" | "checking" | "failed" | "details" | "none";
  tone?: Tone;
  onOpen?(): void;
  menu?: ReactNode;
  saving?: boolean;
  children: ReactNode;
}) {
  const tipId = useId();
  const [hovered, setHovered] = useState(false);
  const [focused, setFocused] = useState(false);
  const [open, setOpen] = useState(false);
  const here = useRef<HTMLDivElement>(null);
  useDismiss(open, () => setOpen(false), here);
  // A wrapped header can put the meter near the pane's left edge: keep the menu inside it (AgentMenu's).
  const narrow = useNarrowMenuStyle(here, open);
  // A session's tokens are a tip of their own, so the button has one even with no plan reading.
  const tipped = shown.length > 0 || root != null;
  const label = state === "reading" || state === "details" ? usageLabel(shown, bound, !!menu, saving) : undefined;
  const reading = (
    <button
      type="button"
      className={`relative inline-flex h-7 flex-none items-center gap-2 whitespace-nowrap rounded-md px-2 text-[12.5px] tabular-nums hover:bg-surface-2 focus-visible:outline-2 focus-visible:outline-ink ${tone ? TONE_TEXT[tone] : "text-ink-3"}`}
      aria-label={label}
      aria-describedby={tipped ? tipId : undefined}
      aria-haspopup={menu ? "dialog" : undefined}
      aria-expanded={menu ? open : undefined}
      title={tipped ? undefined : menu ? "Usage and saving" : "Open Account Usage"}
      data-testid="session-usage"
      data-provider={provider}
      data-state={state}
      data-tone={tone}
      onClick={menu ? () => setOpen((o) => !o) : onOpen}
      onMouseEnter={() => setHovered(true)}
      onMouseLeave={() => setHovered(false)}
      onFocus={() => setFocused(true)}
      onBlur={() => setFocused(false)}
    >
      {children}
      {menu && <span aria-hidden className="text-[10px] text-ink-3">▾</span>}
      {tipped && <UsageTip id={tipId} shown={shown} bound={bound} root={root} open={!open && (hovered || focused)} />}
    </button>
  );
  if (!menu) return reading;
  // Kept mounted while closed, so the switches keep reading their state for the leaf.
  return (
    <div ref={here} className="relative flex-none">
      {reading}
      {/* A dialog only while open: a closed one would still hold focus off the terminal (SessionScreen). */}
      <div role={open ? "dialog" : undefined} aria-label={open ? "Usage and saving" : undefined} hidden={!open} data-testid="usage-menu" style={narrow}
        className="absolute right-0 top-full z-20 mt-1.5 w-[280px] rounded-[14px] border border-line-strong bg-[var(--popover)] p-1.5 shadow-[var(--popover-shadow)]">
        {menu}
        <div className="mx-1 my-1 h-px bg-line" />
        <button type="button" data-testid="usage-details" onClick={() => { setOpen(false); onOpen?.(); }}
          className="flex w-full items-center rounded-[10px] px-2.5 py-2 text-left text-[13px] text-ink-2 outline-none hover:bg-surface-2 hover:text-ink focus-visible:bg-surface-2">
          Usage details
        </button>
      </div>
    </div>
  );
}
