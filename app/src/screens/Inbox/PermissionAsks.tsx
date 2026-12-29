/* The Inbox's permission cards (design/inbox-permission-card.html): one
   card for every request that needs a person, whoever holds it. A request
   brindle's hook holds comes grouped by the daemon (GET /permissions/asks),
   one card per kind and general form, decided at once for every request in
   it (POST /permissions/asks/decide); a prompt only the agent's own window
   can take is the same card with a note and a button to that window instead
   of the choices. The card says who asks for what, in a `group › item` chip
   (the capability group and subcategory the daemon's baseline named), why it
   reached the person, and three actions: Deny, Allow once and Allow ▾
   (this session, a duration, or always for the chip's group item, which
   sets that subcategory's override: PUT /permissions/groups; an exact
   request can still be saved as an action). The requests, the scope and the
   rule sit under Details, collapsed. Above the cards, the stall banner: one
   line, and a button to the first card. */

import { useCallback, useEffect, useReducer, useRef, useState, type ReactNode } from "react";
import type { AskDecide, DaemonClient } from "../../api/client";
import { UNITS, covered, limitsText, minutesText, scopeWithin, splitMinutes, toMinutes, type Unit } from "../../api/permissions";
import type { AskDTO, AskDecisionDTO, AskGroupDTO, AskResultDTO, InboxItemDTO, OrgControlViewDTO } from "../../api/schema";
import { plain } from "../../api/wording";
import { LoadingButton } from "../../components/LoadingButton";
import { StateMark } from "../../components/StateMark";
import { button, card, field, mainTone, quiet } from "../../components/ui";
import { formatAge } from "../../store/overview";
import { BrindleAvatar } from "../../components/BrindleAvatar";
import { askKey, describeItem, isSetAside, itemKey, permissionAnswer, permissionLine, seenAt, seenKey, setAsideRequests } from "./items";
import type { useInboxActions } from "./useInboxActions";

const message = (e: unknown) => {
  const text = e instanceof Error ? e.message : String(e);
  if (/nothing in this scope can be approved|this can't be saved/i.test(text)) {
    return "This approval no longer applies. Choose Allow once for this request, or refresh the Inbox to see the available choices.";
  }
  return plain(text);
};
const requests = (n: number) => `${n} request${n === 1 ? "" : "s"}`;
const workers = (n: number) => `${n} worker${n === 1 ? "" : "s"}`;
const distinct = (list: { agent_id: string }[]) => new Set(list.map((a) => a.agent_id)).size;
const ago = (since: number) => {
  const age = formatAge(Date.now() / 1000 - since);
  return age === "just now" ? age : `${age} ago`;
};
const skippedText = (skipped: AskResultDTO[] | undefined) =>
  skipped?.length ? ` ${requests(skipped.length)} left waiting: ${skipped.map((s) => `${s.exact}${s.why ? ` (${s.why})` : ""}`).join(", ")}.` : "";

/* The card's buttons: one size; Deny is quiet, Allow once secondary, Allow
   the main action (ui.ts), each a LoadingButton while its answer is out. */
const SHAPE = "min-h-8 gap-2 px-4";
const BTN = SHAPE;
const DENY = quiet;
const PLAIN = button;
const LINK = "text-xs text-ink underline underline-offset-2 disabled:opacity-50";

const GROUP_NAMES: Record<string, string> = { files: "Files", shell: "Shell", git: "Git", network: "Network", mcp: "MCP" };
const ITEM_NAMES: Record<string, string> = {
  read: "Read files",
  "write-worktree": "Write in the worktree",
  "write-outside": "Write outside the worktree",
  readonly: "Read-only commands",
  "dev-tools": "Dev tools",
  install: "Package installs",
  destructive: "Destructive commands",
  other: "Other commands",
  commit: "Commits",
  "push-feature": "Push to a feature branch",
  "push-protected": "Push to the default branch",
  fetch: "Fetch pages",
  search: "Web search",
  tool: "Tool calls",
};

/* The capability group and subcategory whose baseline made a request ask: the daemon's reason names them
   ("the shell/install baseline is ask"); none when a rule, or no group, asked. */
export function groupItem(reason: string | undefined): { group: string; sub: string; label: string } | null {
  const m = reason?.match(/the ([a-z]+)\/([a-z-]+) baseline is ask/);
  if (!m || !GROUP_NAMES[m[1]]) return null;
  const [, group, sub] = m;
  return { group, sub, label: `${GROUP_NAMES[group]} › ${ITEM_NAMES[sub] ?? sub}` };
}

/* The held requests, grouped, read again whenever the inbox changes. */
export function usePermissionAsks(client: DaemonClient, inbox: InboxItemDTO[]) {
  const [groups, setGroups] = useState<AskGroupDTO[]>([]);
  const [loaded, setLoaded] = useState(false);
  const current = useRef({ client, active: false, generation: 0 });
  current.current.client = client;
  const reload = useCallback(
    () => {
      if (!current.current.active || current.current.client !== client) return Promise.resolve();
      const generation = ++current.current.generation;
      return client.permissionAsks().then((g) => {
        // A decision, new inbox or daemon can start another read while this
        // one is pending. Only the newest live request can replace the cards.
        if (!current.current.active || current.current.client !== client || current.current.generation !== generation) return;
        setGroups(g);
        setLoaded(true);
      }, () => undefined);
    },
    [client],
  );
  useEffect(() => {
    current.current.active = true;
    void reload();
    return () => {
      current.current.active = false;
      current.current.generation++;
    };
  }, [reload, inbox]);
  /* An /inbox card for a request one of these items holds. */
  const held = useCallback(
    (item: InboxItemDTO) => item.kind === "permission" && item.permission?.via === "hook" && groups.some((g) => g.items.some((a) => a.agent_id === item.agent_id && a.request_id === item.permission?.request_id)),
    [groups],
  );
  return { groups, loaded, reload, held };
}

export interface PermissionAsksProps {
  requests?: Map<string, InboxItemDTO>;
  client: DaemonClient;
  groups: AskGroupDTO[];
  /* askKeys of the requests not shown on this page before: their card is marked new. */
  fresh?: Set<string>;
  /* After a decision: the asks and the inbox read again. */
  onDone(): void;
  /* Settings › Permissions, with that rule's editor open (none: the unmatched setting). */
  onOpenRule?(rule?: string): void;
  sessionName?(root: string): string;
  onOpenSession?(ask: AskDTO): void;
}

type Run = (work: () => Promise<string>) => Promise<void>;

export function PermissionAsks({ client, groups, requests, fresh, onDone, onOpenRule, sessionName, onOpenSession }: PermissionAsksProps) {
  const [busy, setBusy] = useState(false);
  const [said, setSaid] = useState<{ text: string; failed?: boolean } | null>(null);
  const inflight = useRef(false);
  const run: Run = async (work) => {
    // One decision at a time: a second click while one is out waits for its answer.
    if (inflight.current) return;
    inflight.current = true;
    setBusy(true);
    try {
      setSaid({ text: await work() });
    } catch (e) {
      setSaid({ text: message(e), failed: true });
    } finally {
      inflight.current = false;
      setBusy(false);
      onDone();
    }
  };
  if (groups.length === 0 && !said) return null;
  return (
    <section className="flex flex-col gap-s1" aria-label="Permissions waiting">
      {groups.length > 0 && <StallBanner groups={groups} />}
      {said && (
        <p role={said.failed ? "alert" : "status"} className={`rounded-md px-s2 py-s1 text-[12.5px] ${said.failed ? "bg-surface-2 text-fail" : "bg-pass-soft text-pass"}`} data-testid="permission-resolution">
          {said.text}
        </p>
      )}
      {groups.map((g) => (
        <AskCard key={g.key} client={client} g={g} groups={groups} isNew={!!fresh && g.items.some((a) => fresh.has(askKey(a)))} busy={busy} run={run} onOpenRule={onOpenRule}
          sessions={[...new Map(g.items.map((ask) => [ask.root_id, ask])).values()].map((ask) => <PermissionSession key={ask.root_id}
            repo={ask.repo.split(/[\\/]/).pop()} items={g.items.filter((a) => a.root_id === ask.root_id)
              .flatMap((a) => requests?.get(askKey(a)) ?? [])}
            title={sessionName?.(ask.root_id) ?? `Untitled session · ${ask.root_id.slice(-8)}`} onOpen={onOpenSession && (() => onOpenSession(ask))} />)} />
      ))}
    </section>
  );
}

/* What a decision did, in a line. */
function decided(g: AskGroupDTO, got: AskDecisionDTO, duration: string): string {
  const resumed = got.resumed ?? [];
  const stopped = got.stopped ?? [];
  const tail = (list: AskResultDTO[], verb: string) => ` ${requests(list.length)} ${verb}${list.length ? ` (${workers(distinct(list))})` : ""}.`;
  switch (got.mode) {
    case "forever":
      return `Always allowed: ${got.scope.label}. Kept in Saved actions until you delete it.${tail(resumed, "resumed")}${skippedText(got.skipped)}`;
    case "session":
      return `Allowed for this session: ${got.scope.label}.${tail(resumed, "resumed")}${skippedText(got.skipped)}`;
    case "timed":
      return `Allowed for ${duration}: ${got.scope.label}.${tail(resumed, "resumed")}${skippedText(got.skipped)}`;
    case "once":
      return `Allowed once: ${resumed.map((r) => r.exact).join(", ")}. The next request like it asks again.${tail(resumed, "resumed")}`;
    case "always-deny":
      return `Denied and saved: ${got.scope.label}. Matching requests stop without asking; edit or delete the deny in Saved actions.${tail(stopped, "stopped")}`;
    default:
      return `Denied: ${g.title.replace(/^Allow /, "").replace(/\?$/, "")}. No decision saved.${tail(stopped, "stopped")}`;
  }
}

/* The one permission card: who asks for what, its chip, why it reached the person, the actions it is
   given, and the details collapsed. */
export function PermissionCard({ label, source, isNew, id, dataKey, who, what, chip, age, why, note, details, sessions, children }: {
  label: string;
  source: "hook" | "window";
  /* Not shown on this page before: marked "new" and briefly highlighted. */
  isNew?: boolean;
  id?: string;
  dataKey?: string;
  who: ReactNode;
  what: ReactNode;
  chip: string | null;
  age: string;
  why: ReactNode;
  note?: ReactNode;
  details: ReactNode;
  sessions?: ReactNode;
  children?: ReactNode;
}) {
  return (
    <article id={id} tabIndex={-1} aria-label={label} data-testid="permission-card" data-source={source} data-key={dataKey} data-new={isNew || undefined} className={`${isNew ? "inbox-new " : ""}${card} relative flex scroll-mt-s3 flex-col gap-s1 rounded-md bg-here-block py-s2 pl-5 pr-4 outline-none focus:ring-2 focus:ring-ink`}
      onKeyDown={(event) => {
        if (event.defaultPrevented || event.repeat || event.metaKey || event.ctrlKey || event.altKey || !["1", "2"].includes(event.key)) return;
        if ((event.target as HTMLElement).closest("input, textarea, select, [contenteditable=true], [role=menu]")) return;
        const answer = event.currentTarget.querySelector<HTMLButtonElement>(`[data-answer-key="${event.key}"]:enabled`);
        if (!answer) return;
        event.preventDefault();
        answer.click();
      }}>
      <div className="flex items-start justify-between gap-3">
        <div className="min-w-0">
          <h3 className="text-[15px] font-semibold leading-[1.4]">
            {isNew && <span className="mr-2 rounded-full bg-here px-1.5 align-middle text-[10px] font-semibold leading-4 text-ink" data-testid="new-mark">new</span>}
            {who} <span className="font-normal text-ink-2">{what}</span>
          </h3>
          {chip && (
            <span className="mt-2 inline-flex items-center text-xs text-ink-2" data-testid="permission-chip">
              {chip}
            </span>
          )}
        </div>
        <span className="whitespace-nowrap pt-0.5 text-xs text-ink-3">{age}</span>
      </div>
      {sessions && <div className="flex flex-wrap gap-2 text-xs text-ink-2">{sessions}</div>}
      <p className="flex items-center gap-2 text-[13px] text-ink-2" data-testid="permission-why">
        <StateMark mark="needs" label="Needs you" />
        <span className="text-ink">{why}</span>
      </p>
      {note}
      {children}
      <details className="border-t border-line pt-2 text-xs text-ink-3">
        <summary className="cursor-pointer text-ink-3 hover:text-ink">Details</summary>
        <div className="mt-2 flex flex-col gap-2">{details}</div>
      </details>
    </article>
  );
}

/* mock.html's Later: a request set aside, neither answered nor lost. It stays listed and counted, and
   Answer now brings its answers back. */
function useSetAside(keys: string[]): [boolean, (aside: boolean) => void] {
  const [, drawn] = useReducer((n: number) => n + 1, 0);
  return [isSetAside(keys), (aside) => { setAsideRequests(keys, aside); drawn(); }];
}

function Later({ onClick }: { onClick(): void }) {
  return (
    <button type="button" className={`${quiet} ml-s2 text-xs`} title="Set it aside. It stays here and in your Inbox, still needs you." onClick={onClick}>
      Later
    </button>
  );
}

function SetAside({ who, onBack }: { who: ReactNode; onBack(): void }) {
  return (
    <div className="mt-1 flex flex-wrap items-center justify-end gap-2" data-testid="permission-aside">
      <span className="text-[13px] text-ink-2">Set aside · still needs you</span>
      <button type="button" className={`${BTN} ${PLAIN}`} onClick={onBack}>Answer now</button>
      <span className="basis-full text-right text-xs text-ink-3">{who} carries on with what it can. The request stays in your Inbox and stays counted.</span>
    </div>
  );
}

/* Allow ▾: the Allow button, and the other ways to allow in a menu. */
function AllowSplit({ label, disabled, busy, onPrimary, children }: { label: string; disabled: boolean; busy?: boolean; /* none: Allow only opens the menu */ onPrimary?(): unknown; children(): ReactNode }) {
  const [open, setOpen] = useState(false);
  const close = () => setOpen(false);
  return (
    <div className="relative inline-flex" onKeyDown={(e) => e.key === "Escape" && close()}>
      <LoadingButton className={`${SHAPE} ${mainTone} rounded-r-none border-r-0`} busy={busy} disabled={disabled} onClick={onPrimary ?? (() => setOpen((o) => !o))}>
        {label}
      </LoadingButton>
      <button type="button" className={`${SHAPE} ${mainTone} min-w-8 rounded-l-none px-2.5`} disabled={disabled} aria-haspopup="menu" aria-expanded={open} aria-label="More ways to allow" onClick={() => setOpen((o) => !o)}>
        ▾
      </button>
      {open && (
        // An item closes the menu once it has run, unless it only opens more of it (`keep`).
        <div role="menu" aria-label="Allow" className="absolute right-0 top-[calc(100%+6px)] z-20 flex min-w-72 flex-col rounded-lg border border-line-strong bg-surface p-1 shadow-lg" onClick={(e) => (e.target as HTMLElement).closest("[role=menuitem]:not([data-keep]), [data-close]") && close()}>
          {children()}
        </div>
      )}
    </div>
  );
}

function MenuItem({ title, hint, keep, disabled, onClick }: { title: string; hint: string; keep?: boolean; disabled?: boolean; onClick(): void }) {
  return (
    <button type="button" role="menuitem" disabled={disabled} data-keep={keep ? "" : undefined} className="flex w-full flex-col items-start rounded-md px-2.5 py-2 text-left text-sm font-medium hover:bg-surface-2 disabled:opacity-50" onClick={onClick}>
      {title}
      <small className="text-xs font-normal text-ink-3">{hint}</small>
    </button>
  );
}

/* Why an org control holds this: its name and plain reason, never a rule id. Only the org changes it. */
function OrgWhy({ org, blocked }: { org: OrgControlViewDTO; blocked?: boolean }) {
  return (
    <span data-testid="org-why" data-org={org.name} data-reason={org.reason} data-setting={blocked ? "deny" : "ask"}>
      <span className="font-medium text-ink-2">{blocked ? `Blocked by ${org.name} policy` : "Your organization asks for approval"}</span>
      {` · ${blocked ? "" : `${org.name}: `}${org.reason || `set for ${org.what}`}.`}
      <span className="text-ink-3"> Only an organization admin can change this.</span>
    </span>
  );
}

/* A request brindle's hook holds, with the others like it. */
function PermissionSession({ title, repo, items, onOpen }: { title: string; repo?: string | null; items: InboxItemDTO[]; onOpen?(): void }) {
  const context = new Set([repo, ...items.flatMap((item) => [item.session_goal !== title && item.session_goal, item.worker_task])]);
  return <span className="break-words">
    {onOpen ? <button type="button" className={LINK} onClick={onOpen}>{title}</button> : title}
    {[...context].map((part) => part && <span key={part}> · {part}</span>)}
  </span>;
}

function AskCard({ client, g, groups, isNew, busy, run, onOpenRule, sessions }: { client: DaemonClient; g: AskGroupDTO; groups: AskGroupDTO[]; isNew: boolean; busy: boolean; run: Run; onOpenRule?(rule?: string): void; sessions: ReactNode }) {
  const fits = (value: string) => {
    const candidate = g.scopes.find((s) => s.value === value);
    return !!candidate && (candidate.modes != null ? candidate.modes.length > 0 : scopeWithin(candidate, g.limits));
  };
  const [scope, setScope] = useState(fits(g.general.value) ? g.general.value : (g.scopes.find((s) => fits(s.value))?.value ?? g.general.value));
  const cap = g.limits?.life === "time" ? (g.limits.minutes ?? null) : null;
  const start = splitMinutes(cap !== null && cap < 30 ? cap : 30);
  const [amount, setAmount] = useState(String(start.value));
  const [unit, setUnit] = useState<Unit>(start.unit);
  const [timing, setTiming] = useState(false);
  const [help, setHelp] = useState<string | null>(null);
  const picked = g.scopes.find((s) => s.value === scope) ?? g.general;
  const modes = picked.modes ?? g.modes ?? [];
  const rep = g.items[0];
  const exact = g.scopes.find((s) => s.value === "exact");
  const minutes = toMinutes(Number(amount), unit);
  const duration = `${amount} ${Number(amount) === 1 ? unit.slice(0, -1) : unit}`;
  const total = groups.reduce((n, x) => n + x.items.length, 0);
  const hits = covered(groups, g, picked);
  const timed = modes.includes("timed");
  const session = modes.includes("session");
  const slot = g.rule || g.blocked ? null : groupItem(rep.reason);
  // The shell/unchecked entry of the groups table asked (its reason names it), or the engine's synthetic
  // d-shell-syntax rule did ("shell syntax cannot be checked safely"): not a rule the editor holds.
  const unchecked = !g.blocked && (g.rule === "d-shell-syntax" || /\bshell\/unchecked\b/.test(rep.reason ?? ""));
  const subject = g.title.replace(/^Allow /, "").replace(/\?$/, "");
  const hasRoot = g.items.some((a) => a.agent_id === a.root_id);
  const names = [...new Set(g.items.filter((a) => a.agent_id !== a.root_id).map((a) => a.worker || a.agent_id))];
  const [aside, setAside] = useSetAside(g.items.map(askKey));

  const decide = (mode: AskDecide["mode"], inMinutes = minutes, forScope = picked.value) => {
    if (mode === "timed" && !(inMinutes > 0)) return setHelp("Choose a valid positive duration.");
    if (mode === "timed" && cap !== null && inMinutes > cap) return setHelp(`${g.org ? `${g.org.name} lets` : "Your rule lets"} an approval last up to ${minutesText(cap)}.`);
    setHelp(null);
    return run(async () => decided(g, await client.decidePermissionAsks({ key: g.key, scope: forScope, mode, ...(mode === "timed" ? { minutes: inMinutes } : {}) }), duration));
  };
  /* Always for the chip's group item: that subcategory's override becomes allow (the baseline's answer, not a
     saved action), and the requests waiting on it resume once. */
  const alwaysForItem = () => {
    if (!slot) return;
    const via: AskDecide["mode"] = modes.includes("once") ? "once" : session ? "session" : "timed";
    void run(async () => {
      await client.setPermissionGroups({ [slot.group]: { subcategories: { [slot.sub]: "allow" } } });
      const got = await client.decidePermissionAsks({ key: g.key, scope: picked.value, mode: via, ...(via === "timed" ? { minutes: cap ?? 30 } : {}) });
      const resumed = got.resumed ?? [];
      return `Always allowed: ${slot.label}. Saved as an override in Settings › Permissions. ${requests(resumed.length)} resumed (${workers(distinct(resumed))}).`;
    });
  };
  // An unchecked command is allowed once or denied, never remembered; the way out of asking is the Settings opt-in.
  const allowable = !g.blocked && !unchecked && (session || timed);

  return (
    <PermissionCard
      label={g.title}
      source="hook"
      isNew={isNew}
      id={`ask-${g.key}`}
      dataKey={g.key}
      sessions={<>{sessions}
        <ul className="flex w-full flex-col gap-1 break-words" aria-label="Requests">
          {g.items.map((a) => (
            <li key={askKey(a)}>
              <code className="whitespace-pre-wrap font-mono">{a.exact}</code>{" "}
              <small className="text-ink-3">
                · {a.agent_id === a.root_id ? "brindle" : a.worker || a.agent_id} · {ago(a.waiting_since)}
              </small>
            </li>
          ))}
        </ul>
      </>}
      who={<>{hasRoot && <span className="inline-flex items-center gap-1 align-middle"><BrindleAvatar small />brindle</span>}{hasRoot && names.length > 0 && ", "}{names.join(", ")}</>}
      what={`asks to allow ${subject}`}
      chip={slot?.label ?? null}
      age={`waiting ${ago(Math.min(...g.items.map((a) => a.waiting_since))).replace(/ ago$/, "")}`}
      note={g.save_reason}
      why={
        g.org ? (
          <OrgWhy org={g.org} blocked={g.blocked} />
        ) : (
        <>
          {rep.escalation && !g.blocked ? rep.escalation : g.blocked ? "A deny rule blocks this." : g.rule ?`Your rule asks: ${limitsText(g.limits).toLowerCase()}.` : slot ? `${slot.label} is set to ask.` : (rep.reason ? plain(rep.reason) : "No rule covers this, and unmatched actions ask you.")}
          {onOpenRule && !unchecked && (g.rule || !g.blocked) && (
            <button type="button" className={`${LINK} ml-2`} onClick={() => onOpenRule(g.rule ?? undefined)}>
              {g.blocked ? "Change the rule that blocks this" : g.rule ? "Change the rule" : "Add a rule"}
            </button>
          )}
        </>
        )
      }
      details={
        <>
          <pre className="whitespace-pre-wrap rounded-md border border-line bg-canvas-2 p-s1 font-mono text-xs text-ink-2">{g.items.map((a) => a.summary).join("\n")}</pre>
          {!g.blocked && (
            <>
              <div className="flex flex-wrap items-center gap-2">
                <label className="flex items-center gap-1">
                  Apply to
                  <select className={`${field} max-w-full py-0.5 text-xs`} aria-label="Approval scope" value={scope} onChange={(e) => setScope(e.target.value)}>
                    {g.scopes.map((s) => (
                      <option key={s.value} value={s.value} disabled={!fits(s.value)}>
                        {s.label}
                      </option>
                    ))}
                  </select>
                </label>
                {exact && exact.value !== g.general.value && (
                  <button type="button" className={LINK} disabled={scope === "exact" || !fits("exact")} onClick={() => setScope("exact")}>
                    Narrow to this request
                  </button>
                )}
              </div>
              <p data-testid="ask-resume">
                This grant resumes {hits.length === total ? `all ${requests(total)}` : `${requests(hits.length)} of ${total}`} ({workers(distinct(hits))}).
                {picked.value === "exact" && g.items.length > 1 ? ` Choose “${g.general.label}” to resume the other ${g.items.length - 1} in this item with one grant.` : ""}
              </p>
            </>
          )}
        </>
      }
    >
      {aside ? <SetAside who={names.length ? names.join(", ") : "brindle"} onBack={() => setAside(false)} /> : (
      <div className="mt-1 flex flex-wrap items-center justify-end gap-2">
      {modes.length > 0 && (
        <div className="flex flex-wrap items-center justify-end gap-2" role="group" aria-label="Decision">
          {modes.includes("deny") && (
            <LoadingButton className={`${BTN} ${DENY}`} data-answer-key="2" disabled={busy} onClick={() => decide("deny")}>
              Deny
            </LoadingButton>
          )}
          {modes.includes("once") && (
            <LoadingButton className={`${BTN} ${PLAIN}`} data-answer-key="1" disabled={busy} onClick={() => decide("once")}>
              Allow once
            </LoadingButton>
          )}
          {allowable && (
            <AllowSplit label="Allow" disabled={busy} onPrimary={() => decide(session ? "session" : "timed")}>
              {() => (
                <>
                  {session && <MenuItem disabled={busy} title="For this session" hint="Until the session ends" onClick={() => decide("session")} />}
                  {timed && <MenuItem keep disabled={busy} title={`For ${duration}…`} hint="Choose how long" onClick={() => setTiming(true)} />}
                  {timing && timed && (
                    <div className="flex items-center gap-2 px-2.5 py-2 text-[13px] text-ink-2">
                      <input type="number" min={1} className={`${field} w-16 py-0.5 text-xs`} aria-label="Approval duration" value={amount} onChange={(e) => setAmount(e.target.value)} />
                      <select className={`${field} py-0.5 text-xs`} aria-label="Approval duration unit" value={unit} onChange={(e) => setUnit(e.target.value as Unit)}>
                        {UNITS.map((u) => (
                          <option key={u.value} value={u.value}>
                            {u.label}
                          </option>
                        ))}
                      </select>
                      {cap !== null && <span>Up to {minutesText(cap)}</span>}
                      <button type="button" data-close className={`${BTN} ${PLAIN} ml-auto min-h-7 px-3`} disabled={busy} onClick={() => decide("timed")}>
                        Allow for {duration}
                      </button>
                    </div>
                  )}
                  {slot && (picked.modes == null || modes.includes("forever")) && <MenuItem disabled={busy} title={`Always for ${slot.label}`} hint="Saved as an override in Settings" onClick={alwaysForItem} />}
                  {exact && fits("exact") && (exact.modes ?? g.modes ?? []).includes("forever") && <MenuItem disabled={busy} title="Always allow this exact request" hint="Kept in Saved actions" onClick={() => decide("forever", minutes, "exact")} />}
                </>
              )}
            </AllowSplit>
          )}
        </div>
      )}
      <Later onClick={() => setAside(true)} />
      </div>
      )}
      {!aside && unchecked && onOpenRule && (
        <button type="button" className={`${LINK} self-end`} onClick={() => onOpenRule("unchecked-commands")}>
          Stop asking for these…
        </button>
      )}
      {help && (
        <p role="alert" className="text-xs text-fail">
          {help}
        </p>
      )}
    </PermissionCard>
  );
}

/* A permission /inbox lists as an item of its own: a prompt only the agent's window can take (a note, and the
   way to that window), or a hold brindle's hook has no group for (the provider's own choices). */
export function PermissionItemCard({ item, isNew, actions, who, isRoot, onGo, sessionTitle, repoName, onOpenSession }: { item: InboxItemDTO; isNew?: boolean; actions: ReturnType<typeof useInboxActions>; who: string; isRoot?: boolean; onGo?(): void; sessionTitle?: string | null; repoName?: string | null; onOpenSession?(): void }) {
  const p = item.permission;
  const line = permissionLine(item);
  const choices = p?.terminal ? [] : (p?.choices ?? []);
  const busy = actions.busy.has(itemKey(item));
  // Which choice is out, so only its button shows the wait.
  const [answering, setAnswering] = useState<string | null>(null);
  const answer = (choice: string) => {
    setAnswering(choice);
    actions.run(item, "permission", permissionAnswer(item, choice));
  };
  const once = choices.find((c) => c.choice.endsWith("once"));
  const deny = choices.find((c) => c.choice === "deny");
  const more = choices.filter((c) => c !== once && c !== deny);
  // Allow itself answers only with an explicit session choice; a permanent one stays a labelled menu item.
  const session = more.find((c) => c.choice.includes("session"));
  const sent = actions.notes[itemKey(item)];
  const window = choices.length === 0;
  const age = formatAge((Date.now() - seenAt(item)) / 1000);
  const [aside, setAside] = useSetAside([seenKey(item)]);
  return (
    <PermissionCard
      label={`${who} permission`}
      source={window ? "window" : "hook"}
      isNew={isNew}
      sessions={sessionTitle && <PermissionSession title={sessionTitle} repo={repoName} items={[item]} onOpen={onOpenSession} />}
      who={isRoot ? <span className="inline-flex items-center gap-1 align-middle"><BrindleAvatar small />{who}</span> : who}
      what={
        p?.via === "pane" && line.lead ? (
          <>{line.lead}</>
        ) : window ? (
          <>asks: <span className="whitespace-pre-wrap break-words">{line.whole}</span></>
        ) : (
          <>wants to run <code className="font-mono text-[13px]">{line.code ?? line.whole}</code></>
        )
      }
      chip={window ? "Agent prompt" : null}
      age={`waiting ${age}`}
      why={window ? (p?.terminal ?? "Brindle can't answer this one: it is a question for the agent itself") : (item.reason || "Held by brindle")}
      note={
        <>
          {sent && (
            <p role={sent.failed ? "alert" : "status"} className={`text-xs ${sent.failed ? "text-fail" : "text-pass"}`}>
              {sent.text}
            </p>
          )}
          {window && (
            <div className="flex items-center gap-2 rounded-lg bg-here px-3 py-2 text-[13px] font-medium text-ink" data-testid="permission-terminal">
              <span className="flex-1">Answer in the agent’s window</span>
              {onGo && (
                <button type="button" className={`${BTN} min-h-7 border-line-strong px-3 text-ink underline underline-offset-2`} onClick={onGo}>
                  Open {who}
                </button>
              )}
            </div>
          )}
        </>
      }
      details={
        <>
          <pre className="whitespace-pre-wrap rounded-md border border-line bg-canvas-2 p-s1 font-mono text-xs text-ink-2">{line.whole || describeItem(item)}</pre>
        </>
      }
    >
      {aside ? <SetAside who={who} onBack={() => setAside(false)} /> : (
      <div className="mt-1 flex flex-wrap items-center justify-end gap-2">
      {!window && (
        <div className="flex flex-wrap items-center justify-end gap-2" role="group" aria-label="Decision">
          {deny && (
            <LoadingButton className={`${BTN} ${DENY}`} data-answer-key="2" busy={busy && answering === deny.choice} disabled={busy} title={deny.rule ?? undefined} onClick={() => answer(deny.choice)}>
              Deny
            </LoadingButton>
          )}
          {once && (
            <LoadingButton className={`${BTN} ${PLAIN}`} data-answer-key="1" busy={busy && answering === once.choice} disabled={busy} title={once.rule ?? undefined} onClick={() => answer(once.choice)}>
              Allow once
            </LoadingButton>
          )}
          {more.length > 0 && (
            <AllowSplit label="Allow" disabled={busy} busy={!!session && busy && answering === session.choice} onPrimary={session ? () => answer(session.choice) : undefined}>
              {() => more.map((c) => <MenuItem key={c.choice} title={c.label} hint={c.rule ?? "Answered at once"} onClick={() => answer(c.choice)} disabled={busy} />)}
            </AllowSplit>
          )}
        </div>
      )}
      <Later onClick={() => setAside(true)} />
      </div>
      )}
    </PermissionCard>
  );
}

/* The stall banner: one line, and the way to the first card. The cards carry every action. */
function StallBanner({ groups }: { groups: AskGroupDTO[] }) {
  const items = groups.flatMap((g) => g.items);
  const review = () => {
    const el = document.getElementById(`ask-${groups[0].key}`);
    el?.scrollIntoView?.({ behavior: "smooth", block: "start" });
    el?.focus();
  };
  return (
    <div className="flex items-center gap-2 rounded-lg border border-line bg-here-block py-1.5 pl-3 pr-2 text-[13px]" role="status" data-testid="stall-notice">
      <span className="text-ink" aria-hidden>
        ●
      </span>
      <span>
        <strong className="font-medium">{workers(distinct(items))} waiting</strong> · {requests(items.length)} in {groups.length} item{groups.length === 1 ? "" : "s"}
      </span>
      <button type="button" className="ml-auto rounded-md px-2 py-0.5 text-ink underline underline-offset-2 hover:bg-surface-2" onClick={review}>
        Review all
      </button>
    </div>
  );
}
