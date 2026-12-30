/* What an opened permission row holds (InboxQueue.tsx draws the row itself,
   in the one sorted queue). A request brindle's hook holds comes grouped by
   the daemon (GET /permissions/asks), one row per kind and general form,
   decided at once for every request in it (POST /permissions/asks/decide); a
   prompt only the agent's own window can take has a note and a button to that
   window instead of the choices. The body says who asks for what, in a
   `group › item` chip (the capability group and subcategory the daemon's
   baseline named), why it reached the person, and the answers as numbered
   lines: Allow, Deny and Allow ▾ (this session, a duration, or always for
   the chip's group item, which sets that subcategory's override:
   PUT /permissions/groups; an exact request can still be saved as an action).
   The requests, the scope and the rule sit under Details, collapsed. */

import { useCallback, useEffect, useRef, useState, type ReactNode } from "react";
import type { AskDecide, DaemonClient } from "../../api/client";
import { UNITS, covered, limitsText, minutesText, scopeWithin, splitMinutes, toMinutes, type Unit } from "../../api/permissions";
import type { AskDTO, AskDecisionDTO, AskGroupDTO, AskResultDTO, InboxItemDTO, OrgControlViewDTO } from "../../api/schema";
import { plain } from "../../api/wording";
import { LoadingButton } from "../../components/LoadingButton";
import { button, field } from "../../components/ui";
import { formatAge } from "../../store/overview";
import { BrindleAvatar } from "../../components/BrindleAvatar";
import { TerminalIcon } from "../../components/icons";
import { ItemActionLink } from "./ItemLinks";
import { askKey, describeItem, itemKey, permissionAnswer, permissionLine } from "./items";
import type { useInboxActions } from "./useInboxActions";

const message = (e: unknown) => {
  const text = e instanceof Error ? e.message : String(e);
  if (/nothing in this scope can be approved|this can't be saved/i.test(text)) {
    return "This approval no longer applies. Choose Allow for this request, or refresh the Inbox to see the available choices.";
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

/* The answers are numbered lines (.iq-answer), each a LoadingButton while its
   answer is out; BTN is what the menu and the window button use. */
const BTN = "min-h-8 gap-2 px-4";
const PLAIN = button;
const ANSWER = "iq-answer";
const key = (n: number, label: string) => <><span>{label}</span><kbd aria-hidden="true">{n}</kbd></>;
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

type Run = (work: () => Promise<string>) => Promise<void>;

/* The decisions on held requests: one at a time across every row, and what the last one did. `onDone`
   reads the asks and the inbox again. */
export function useAskDecisions(onDone: () => void) {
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
  const resolution = said && (
    <p role={said.failed ? "alert" : "status"} className={`rounded-md px-s2 py-s1 text-[12.5px] ${said.failed ? "bg-surface-2 text-fail" : "bg-pass-soft text-pass"}`} data-testid="permission-resolution">
      {said.text}
    </p>
  );
  return { busy, run, resolution };
}

export interface AskBodyProps {
  client: DaemonClient;
  g: AskGroupDTO;
  groups: AskGroupDTO[];
  /* The inbox items of held requests, by askKey: their session's context. */
  requests: Map<string, InboxItemDTO>;
  decisions: ReturnType<typeof useAskDecisions>;
  /* Settings › Permissions, with that rule's editor open (none: the unmatched setting). */
  onOpenRule?(rule?: string): void;
  sessionName(root: string): string;
  onOpenSession?(ask: AskDTO): void;
}

/* One group's opened row. */
export function AskBody({ client, g, groups, requests, decisions, onOpenRule, sessionName, onOpenSession }: AskBodyProps) {
  const asked = [...new Map(g.items.map((ask) => [ask.root_id, ask])).values()];
  return <AskCard key={g.key} client={client} g={g} groups={groups} busy={decisions.busy} run={decisions.run} onOpenRule={onOpenRule}
    sessions={asked.map((ask) => <PermissionSession key={ask.root_id} named={asked.length > 1}
      repo={ask.repo.split(/[\\/]/).pop()} items={g.items.filter((a) => a.root_id === ask.root_id)
        .flatMap((a) => requests.get(askKey(a)) ?? [])}
      title={sessionName(ask.root_id)} onOpen={onOpenSession && (() => onOpenSession(ask))} />)} />;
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

/* Who asks for what, its chip, why it reached the person, the answers it is given, and the details
   collapsed. The row above (InboxQueue.tsx) has the headline and age. */
function PermissionCard({ label, source, who, what, bare, chip, why, note, details, sessions, footer, children }: {
  label: string;
  source: "hook" | "window";
  who: ReactNode;
  what: ReactNode;
  bare?: boolean;   // the row's headline already says who asks and what
  chip: string | null;
  why: ReactNode;
  note?: ReactNode;
  details: ReactNode;
  sessions?: ReactNode;
  footer?: ReactNode;   // beside Details, under the answers
  children?: ReactNode;
}) {
  return (
    <article tabIndex={-1} aria-label={label} data-testid="permission-card" data-source={source} className="flex scroll-mt-s3 flex-col gap-s1 outline-none">
      {!bare && (
        <p>
          {who} <span>{what}</span>
        </p>
      )}
      {chip && <span className="text-xs text-ink-2" data-testid="permission-chip">{chip}</span>}
      {why && <p data-testid="permission-why">{why}</p>}
      {sessions && <div className="flex flex-wrap gap-2 text-xs text-ink-2">{sessions}</div>}
      {note}
      {children}
      <div className="flex flex-wrap items-center gap-x-4 gap-y-1">
        {footer}
        <details className="text-xs text-ink-3 open:basis-full">
          <summary className="cursor-pointer text-ink-3 hover:text-ink">Details</summary>
          <div className="mt-2 flex flex-col gap-2">{details}</div>
        </details>
      </div>
    </article>
  );
}

/* ▾ beside Allow: the longer-lasting ways to allow, in a menu. */
function AllowSplit({ disabled, busy, children }: { disabled: boolean; busy?: boolean; children(): ReactNode }) {
  const [open, setOpen] = useState(false);
  const close = () => setOpen(false);
  return (
    <div className="iq-split relative flex items-center gap-1" onKeyDown={(e) => e.key === "Escape" && close()}>
      <LoadingButton className={`${ANSWER} iq-more`} data-answer-key="3" busy={busy} disabled={disabled} aria-haspopup="menu" aria-expanded={open} aria-label="More ways to allow" onClick={() => setOpen((o) => !o)}>
        ▾
      </LoadingButton>
      {open && (
        // An item closes the menu once it has run, unless it only opens more of it (`keep`).
        <div role="menu" aria-label="Allow" className="absolute left-0 top-[calc(100%+6px)] z-20 flex min-w-72 flex-col rounded-lg border border-line-strong bg-surface p-1 shadow-lg" onClick={(e) => (e.target as HTMLElement).closest("[role=menuitem]:not([data-keep]), [data-close]") && close()}>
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

// A push exact key has "?" for a name the command leaves unsaid ("? → main @ origin").
const unnamed = (exact: string) => /(^| )\?( |,|$)/.test(exact);

// The destination or remote is unsaid: there the reason a push saves less is only that.
const noTarget = (exact: string) => /(→|@) \?( |,|$)/.test(exact);

/* What a push request says it pushes: its names, or the command itself where one is unsaid. */
export const pushCommand = (a: { exact: string; summary: string }) => (unnamed(a.exact) ? a.summary.replace(/^Bash: /, "") : a.exact);

/* The way to a request's session: the row's second line names a single one, so only several (`named`) say
   which each is, and what it was doing. */
function PermissionSession({ named, title, repo, items, onOpen }: { named?: boolean; title: string; repo?: string | null; items: InboxItemDTO[]; onOpen?(): void }) {
  if (!named) return onOpen ? <ItemActionLink label="Open the session" icon={TerminalIcon} onOpen={onOpen} /> : null;
  const context = new Set([repo, ...items.flatMap((item) => [item.session_goal !== title && item.session_goal, item.worker_task])]);
  return <span className="break-words">
    {onOpen ? <button type="button" className={LINK} onClick={onOpen}>{title}</button> : title}
    {[...context].map((part) => part && <span key={part}> · {part}</span>)}
  </span>;
}

function AskCard({ client, g, groups, busy, run, onOpenRule, sessions }: { client: DaemonClient; g: AskGroupDTO; groups: AskGroupDTO[]; busy: boolean; run: Run; onOpenRule?(rule?: string): void; sessions: ReactNode }) {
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
  // Allow is the narrowest approval on offer; the others sit in its menu.
  const allow: AskDecide["mode"] | null = modes.includes("once") ? "once" : !allowable ? null : session ? "session" : "timed";
  const push = g.kind === "push";
  // Nothing to explain on the card itself: the rule's link and why it saves less go under Details.
  const compact = push && !g.blocked && !g.org && !rep.escalation;
  // One session's push keeps the card to who, what and the answer: its link goes under them.
  const linkBelow = push && new Set(g.items.map((a) => a.root_id)).size === 1;

  return (
    <PermissionCard
      label={g.title}
      source="hook"
      footer={linkBelow ? sessions : null}
      sessions={<>{!linkBelow && sessions}
        <ul className="flex w-full flex-col gap-1 break-words" aria-label="Requests">
          {g.items.map((a) => (
            <li key={askKey(a)} className="iq-cmd">
              <span>
                <code className="font-mono">{push ? pushCommand(a) : a.exact}</code>{" "}
                {/* Alone on a push card, the row already says who and how long. */}
                {!(push && g.items.length === 1) && (
                  <small className="text-ink-3">
                    · {a.agent_id === a.root_id ? "brindle" : a.worker || a.agent_id} · {ago(a.waiting_since)}
                  </small>
                )}
              </span>
            </li>
          ))}
        </ul>
      </>}
      who={<>{hasRoot && <span className="inline-flex items-center gap-1 align-middle"><BrindleAvatar small />brindle</span>}{hasRoot && names.length > 0 && ", "}{names.join(", ")}</>}
      what={`asks to allow ${subject}`}
      bare={push}
      chip={slot?.label ?? null}
      note={push ? null : g.save_reason}
      why={
        compact ? null : g.org ? (
          <OrgWhy org={g.org} blocked={g.blocked} />
        ) : (
        <>
          {rep.escalation && !g.blocked ? rep.escalation : g.blocked ? "A deny rule blocks this." : g.rule ? (allowable ? `Your rule asks: ${limitsText(g.limits).toLowerCase()}.` : "Your rule asks before this.") : slot ? `${slot.label} is set to ask.` : (rep.reason ? plain(rep.reason) : "No rule covers this, and unmatched actions ask you.")}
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
          {push && g.save_reason && !g.items.some((a) => noTarget(a.exact)) && <p>{g.save_reason}</p>}
          {compact && onOpenRule && !unchecked && (
            <button type="button" className={`${LINK} self-start`} onClick={() => onOpenRule(g.rule ?? undefined)}>{g.rule ? "Change the rule" : "Add a rule"}</button>
          )}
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
      {modes.length > 0 && (
        <div className="iq-answers iq-decide" role="group" aria-label="Decision">
          {allow && (
            <LoadingButton className={`${ANSWER} iq-go`} data-answer-key="1" disabled={busy} onClick={() => decide(allow)}>
              {key(1, "Allow")}
            </LoadingButton>
          )}
          {allowable && (
            <AllowSplit disabled={busy}>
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
          {modes.includes("deny") && (
            <LoadingButton className={`${ANSWER} iq-no`} data-answer-key="2" disabled={busy} onClick={() => decide("deny")}>
              {key(2, "Deny")}
            </LoadingButton>
          )}
        </div>
      )}
      {unchecked && onOpenRule && (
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
export function PermissionItemCard({ item, actions, who, isRoot, onGo, onOpenSession }: { item: InboxItemDTO; actions: ReturnType<typeof useInboxActions>; who: string; isRoot?: boolean; onGo?(): void; onOpenSession?(): void }) {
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
  return (
    <PermissionCard
      label={`${who} permission`}
      source={window ? "window" : "hook"}
      // A window prompt's own button already goes to the session.
      sessions={!(window && onGo) && onOpenSession && <ItemActionLink label="Open the session" icon={TerminalIcon} onOpen={onOpenSession} />}
      who={isRoot ? <span className="inline-flex items-center gap-1 align-middle"><BrindleAvatar small />{who}</span> : who}
      what={
        p?.via === "pane" && line.lead ? (
          <>{line.lead}</>
        ) : window ? (
          <>asks: <span className="whitespace-pre-wrap break-words">{line.whole}</span></>
        ) : (
          <>wants to run <code className="iq-cmd"><span>{line.code ?? line.whole}</span></code></>
        )
      }
      chip={window ? "Agent prompt" : null}
      // The engine's plain "asks permission" says nothing the line above doesn't.
      why={window ? (p?.terminal ?? "Brindle can't answer this one: it is a question for the agent itself") : item.reason === "asks permission" ? null : (item.reason || "Held by brindle")}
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
      {!window && (
        <div className="iq-answers iq-decide" role="group" aria-label="Decision">
          {once && (
            <LoadingButton className={`${ANSWER} iq-go`} data-answer-key="1" busy={busy && answering === once.choice} disabled={busy} title={once.rule ?? undefined} onClick={() => answer(once.choice)}>
              {key(1, "Allow")}
            </LoadingButton>
          )}
          {more.length > 0 && (
            <AllowSplit disabled={busy} busy={!!session && busy && answering === session.choice}>
              {() => more.map((c) => <MenuItem key={c.choice} title={c.label} hint={c.rule ?? "Answered at once"} onClick={() => answer(c.choice)} disabled={busy} />)}
            </AllowSplit>
          )}
          {deny && (
            <LoadingButton className={`${ANSWER} iq-no`} data-answer-key="2" busy={busy && answering === deny.choice} disabled={busy} title={deny.rule ?? undefined} onClick={() => answer(deny.choice)}>
              {key(2, "Deny")}
            </LoadingButton>
          )}
        </div>
      )}
    </PermissionCard>
  );
}
