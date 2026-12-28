/* The Library's design view (GET /analysis-docs/{id}/design, docs/shared-designs-api.md in pawdelta-web)
   as the doc reader reads it: the SharedDesign the daemon builds from the same view
   (brindle/pro/shared_reader.py `_dto`, with plans.tally and pro/review_policies for the approvals).
   The web host has no daemon in between, so it reads the view here, by the same rules: a gate it
   can't read stays shut, and nothing is shown that the Library didn't send. */

import type { SharedDesign } from "../api/client";
import type { PlanDecisionDTO, PlanGateDTO, PlanSectionDTO, PlanThreadDTO } from "../api/schema";
import { mask, maskData } from "../lib/redact";

export type View = Record<string, unknown>;
export const PERSON = "person";
const UNTITLED = "Plan";
const ANCHOR_KINDS = ["text", "diagram", "decision", "section"];
const ANCHOR_FIELDS = ["kind", "section", "start", "end", "quote", "decision", "option", "state"];
const STATUSES = ["open", "resolved", "accepted", "rejected"];
const REVISION_SOURCES = ["proposal", "edit", "suggestion", "freeze"];
const ANSWER_ID = /^own-[A-Za-z0-9_-]{1,28}$/;
const SIGNED = "signed_off", CHANGES = "changes_requested", WAITING = "waiting", WAIVED = "waived";
const MET = [SIGNED, WAIVED];

const isObj = (raw: unknown): raw is View => typeof raw === "object" && raw !== null && !Array.isArray(raw);
const isInt = (raw: unknown): raw is number => typeof raw === "number" && Number.isInteger(raw);
const str = (raw: unknown): raw is string => typeof raw === "string";
const named = (raw: unknown): raw is string => str(raw) && raw.length > 0;
const list = (raw: unknown): unknown[] => (Array.isArray(raw) ? raw : []);
const at = (raw: unknown): number => (typeof raw === "number" ? raw : 0);
const subs = (raw: unknown): raw is string[] => Array.isArray(raw) && raw.every(str);
const who = (sub: unknown, me: string): string => (sub === me ? PERSON : String(sub));
/* The author's profile name the Library sends on a thread or reply (shared_docs.written_name). */
const writtenName = (raw: unknown): string | null => (str(raw) && mask(raw.trim()).slice(0, 200)) || null;

export function approvalNumber(view: View, rev: number): number | null {
  // Re-asking for approval of the same revision can leave earlier, withdrawn numbers on it.
  const numbers = list(view.versions).flatMap((v) =>
    isObj(v) && v.rev === rev && isInt(v.version) && v.version > 0 ? [v.version] : []);
  return numbers.length ? Math.max(...numbers) : null;
}

function anchor(raw: unknown): Record<string, unknown> | null {
  if (!isObj(raw) || !ANCHOR_KINDS.includes(raw.kind as string)) return null;
  const out = Object.fromEntries(ANCHOR_FIELDS.filter((k) => raw[k] !== undefined && raw[k] !== null).map((k) => [k, raw[k]]));
  if ("quote" in out) out.quote = mask(out.quote);
  return out;
}

function thread(t: unknown, me: string): PlanThreadDTO | null {
  if (!isObj(t) || !isInt(t.id) || (t.kind !== "comment" && t.kind !== "suggestion") || !STATUSES.includes(t.status as string) || !str(t.author)) return null;
  const where = anchor(t.anchor);
  if (!where) return null;
  const replies = list(t.replies).flatMap((r) => isObj(r) && isInt(r.id) && str(r.author)
    ? [{ id: r.id, author: who(r.author, me), author_name: writtenName(r.author_name), text: str(r.text) ? mask(r.text) : "", at: at(r.at), from_supervisor: r.from_supervisor === true }] : []);
  return {
    id: t.id, kind: t.kind, rev: isInt(t.rev) ? t.rev : 0, author: who(t.author, me), author_name: writtenName(t.author_name), text: str(t.text) ? mask(t.text) : "",
    anchor: where, status: t.status, at: at(t.at), question: t.question === true, replies,
    ...(t.kind === "suggestion" ? { before: str(where.quote) ? where.quote : "", after: str(t.after) ? mask(t.after) : "" } : {}),
  } as unknown as PlanThreadDTO;
}

/* A policy_reviewers row says enough to be counted (review_policies.readable). */
function readableRule(rule: unknown): rule is View {
  return isObj(rule) && named(rule.org_id) && named(rule.policy) && isInt(rule.approvals) && rule.approvals >= 1
    && subs(rule.on_list) && subs(rule.met_by);
}

function pendingAgrees(pending: unknown, rules: View[]): boolean {
  if (pending === undefined || pending === null) return true;
  if (!Array.isArray(pending)) return false;
  const waiting = rules.filter((r) => r.status !== "met" && r.status !== "waived").map((r) => `${r.org_id}\n${r.policy}`);
  return pending.every((p) => isObj(p) && waiting.includes(`${p.org_id}\n${p.policy}`));
}

function waiver(rule: View) {
  const raw = rule.waiver;
  return isObj(raw) && named(raw.by) && named(raw.reason) ? { by: raw.by, at: typeof raw.at === "number" ? raw.at : null, reason: raw.reason } : null;
}

function backed(rule: View): boolean {
  if (rule.status === "met") return new Set(rule.met_by as string[]).size >= (rule.approvals as number);
  if (rule.status === "waived") return waiver(rule) !== null;
  return true;
}

const ruleName = (rule: View) => String(rule.name || rule.policy);
const text = (raw: unknown) => (named(raw) ? raw : null);
const num = (raw: unknown) => (typeof raw === "number" ? raw : null);
const strings = (raw: unknown) => list(raw).filter(str);

function policyRow(rule: View, state: string, metBy: string[], changesBy: string[]) {
  const when = isObj(rule.when) ? rule.when : {};
  const needs = isObj(rule.needs) ? rule.needs : {};
  return {
    org_id: rule.org_id, policy: rule.policy, name: ruleName(rule), note: text(rule.note), when: text(when.kind), label: text(when.label),
    paths: strings(when.paths), matched: strings(rule.matched), needs_kind: text(needs.kind), needs_name: text(needs.name),
    approvals: rule.approvals, eligible: isInt(rule.eligible) ? rule.eligible : null, status: state, met_by: metBy, changes_by: changesBy,
    waiver: state === WAIVED ? waiver(rule) : null,
    stand_ins: list(rule.stand_ins).flatMap((s) => isObj(s) && named(s.stand_in) && typeof s.until === "number"
      ? [{ stand_in: s.stand_in, until: s.until, by: text(s.by), at: num(s.at) }] : []),
    asked_at: num(rule.asked_at),
    opened_by: list(rule.opened_by).flatMap((s) => isObj(s) && named(s.sub) ? [{ sub: s.sub, at: num(s.at) }] : []),
    set_by: text(rule.set_by), set_at: num(rule.set_at),
  };
}

/* The reviewers as {sub: required} and the rules, or null when a row can't be read (plans._review_rows). */
function reviewRows(view: View): [Map<string, boolean>, View[]] | null {
  const people = view.reviewers, rules = view.policy_reviewers;
  if (!Array.isArray(people) || !Array.isArray(rules)) return null;
  const out = new Map<string, boolean>();
  for (const r of people) {
    if (!isObj(r) || !named(r.sub)) return null;
    out.set(r.sub, (out.get(r.sub) ?? false) || !!r.required);
  }
  if (!rules.every(readableRule) || !pendingAgrees(view.pending_policies, rules as View[])) return null;
  return [out, rules as View[]];
}

/* Who signed the head revision, and when. */
function signed(view: View): Map<string, number> {
  return new Map(list(view.sign_offs).flatMap((s) => isObj(s) && str(s.sub) && s.rev === view.rev ? [[s.sub, at(s.at)] as const] : []));
}

/* The review's standing as this account sees it (shared_reader._gate over plans.tally). */
export function gate(view: View, me: string, scope: "current" | "history" = "current"): PlanGateDTO {
  const read = reviewRows(view);
  // A version updated to match the code has nothing to approve.
  const asBuilt = view.as_built === true;
  const [people, rules] = !read ? [new Map<string, boolean>(), []] : asBuilt ? [new Map([...read[0].keys()].map((sub) => [sub, false])), []] : read;
  const asked = new Map<string, number>();
  for (const t of list(view.threads)) {
    if (!isObj(t) || t.status !== "open" || t.question || !str(t.author)) continue;
    // Only discard known earlier feedback. Legacy threads may have no revision.
    if (scope === "current" && isInt(t.rev) && isInt(view.rev) && t.rev < view.rev) continue;
    asked.set(t.author, Math.max(asked.get(t.author) ?? 0, at(t.at)));
  }
  const signs = signed(view);
  const withdrawn = list(view.revisions).some(r => isObj(r) && r.rev === view.rev && r.withdrawn === true);
  const activeRequests = view.active_change_requests;
  const change_request_threads = Array.isArray(activeRequests) ? activeRequests.filter(isInt)
    : withdrawn ? [] : list(view.threads).flatMap(t =>
      isObj(t) && isInt(t.id) && t.kind === "comment" && t.request === true && t.status === "open" && t.rev === view.rev
        && str(t.author) && typeof t.at === "number" && (signs.get(t.author) ?? -1) <= t.at ? [t.id] : []);
  const current = read !== null;
  const askedSince = (sub: string) => asked.has(sub) && asked.get(sub)! > (signs.get(sub) ?? -1);
  const status = (sub: string) => (askedSince(sub) ? CHANGES : signs.has(sub) ? SIGNED : WAITING);
  type Row = { sub: string | null; name: string | null; required: boolean; status: string; met_by: string[]; changes_by: string[]; meets: string[]; you: boolean };
  const rows: Row[] = [...people].map(([sub, required]) => ({ sub, name: null, required, status: status(sub), met_by: [], changes_by: [], meets: [], you: sub === me }));
  const bySub = new Map(rows.map((r) => [r.sub!, r]));
  const policies = [];
  for (const rule of rules) {
    const name = ruleName(rule);
    let state = current && backed(rule) ? ({ met: SIGNED, waived: WAIVED } as Record<string, string>)[rule.status as string] ?? WAITING : WAITING;
    let metBy = current ? (rule.met_by as string[]) : [];
    const withdrawn = state === SIGNED ? metBy.filter(askedSince) : [];
    const approvals = rule.approvals as number;
    if (withdrawn.length) {
      metBy = metBy.filter((s) => !withdrawn.includes(s));
      if (metBy.length < approvals) state = CHANGES;
    }
    policies.push(policyRow(rule, state, metBy, state === CHANGES ? withdrawn : []));
    const listed = (rule.on_list as string[]).flatMap((s) => (bySub.get(s)?.required ? [bySub.get(s)!] : []));
    if (listed.length && approvals === 1 && (MET.includes(state) || listed.some((r) => r.status !== SIGNED))) {
      for (const r of listed) r.meets.push(name);
    } else {
      rows.push({ sub: null, name, required: true, status: state, met_by: metBy, changes_by: state === CHANGES ? withdrawn : [], meets: [], you: false });
    }
  }
  const required = rows.filter((r) => r.required);
  const met = required.filter((r) => MET.includes(r.status)).length;
  const unmet = required.filter((r) => !MET.includes(r.status)).map((r) => r.sub ?? r.name!);
  const changes = required.filter((r) => r.status === CHANGES).flatMap((r) => (r.sub ? [r.sub] : r.changes_by));
  const [state, reason] = !current ? [WAITING, "brindle can't read this plan's review state."]
    : asBuilt ? ["closed", "Updated to match the code: it needs no approval."]
    : changes.length ? [CHANGES, `Changes requested by ${changes.join(", ")}.`]
    : unmet.length ? [WAITING, `Waiting on ${unmet.join(", ")} (${met} of ${required.length} required sign-offs).`]
    : ["ready", null];
  return { state, reason, required: required.length, signed: met, waiting_on: unmet, reviewers: rows, policies, change_request_threads, live: !!view.draft,
    live_restore: isObj(view.draft) && !view.draft.frozen && Array.isArray(view.features) && view.features.includes("live_restore") } as PlanGateDTO;
}

/* What the Library says this account may do: its own flag, else its row of the grants (_can). */
export function can(view: View, me: string, name: "can_edit" | "can_comment" | "can_suggest"): boolean {
  if (typeof view[name] === "boolean") return view[name] as boolean;
  const grants = view.permissions;
  const own = isObj(grants) ? grants[me] : undefined;
  return isObj(own) && !!(own[name] || own.can_edit);
}

function canSign(view: View, me: string, author: unknown): boolean {
  if ("can_sign_off" in view) return view.can_sign_off === true;
  return me === author || list(view.policy_reviewers).length > 0 || list(view.reviewers).some((r) => isObj(r) && r.sub === me);
}

function sections(raw: unknown): PlanSectionDTO[] {
  return list(raw).flatMap((s, n) => isObj(s) && str(s.markdown) ? [{
    id: named(s.id) ? s.id : `s${n + 1}`, title: str(s.title) ? s.title : "", kind: (named(s.kind) ? s.kind : "markdown") as PlanSectionDTO["kind"],
    markdown: s.markdown.trim(), caption: str(s.caption) ? s.caption : null,
  }] : []);
}

/* A revision as one markdown text (plan_docs.render). */
export function render(lede: string, parts: PlanSectionDTO[]): string {
  const out = lede.trim() ? [lede.replace(/^\n+/, "")] : [];
  for (const s of parts) {
    let body = s.kind === "markdown" ? s.markdown : `\`\`\`${s.kind}\n${s.markdown}\n\`\`\``;
    if (s.caption) body += `\n\n*${s.caption}*`;
    out.push(`## ${s.title}\n\n${body}`.trimEnd());
  }
  return out.join("\n\n").trimEnd();
}

/* A revision's content (the view, or GET /revisions/{rev}): lede, sections, decisions with their
   anchors, with secrets masked as the daemon masks them (shared_docs._readable). */
export function content(raw: View) {
  const view: View = maskData({ lede: raw.lede, sections: raw.sections, decisions: raw.decisions, ask: raw.ask });
  const lede = str(view.lede) ? view.lede.trim() : "";
  const parts = sections(view.sections);
  const ids = new Set(parts.map((s) => s.id));
  const decisions = list(view.decisions).flatMap((d) => isObj(d) && named(d.id) ? [{
    id: d.id, title: str(d.title) ? d.title : "", mine: str(d.mine) ? d.mine : null, challenge: str(d.challenge) ? d.challenge : null,
    section: str(d.section) && ids.has(d.section) ? d.section : null,
    options: list(d.options).flatMap((o) => isObj(o) && named(o.id) ? [{
      id: o.id, label: str(o.label) ? o.label : o.id, detail: str(o.detail) ? o.detail : null,
      pros: strings(o.pros), cons: strings(o.cons), touches: strings(o.touches),
    }] : []),
  }] : []);
  return { lede, sections: parts, decisions, ask: str(view.ask) ? view.ask : null, markdown: render(lede, parts) };
}

function answers(view: View, decision: string, cast: Map<string, string[]>, me: string) {
  return list(view.decisions).flatMap((d) => isObj(d) && d.id === decision ? list(d.answers) : [])
    .flatMap((a) => isObj(a) && str(a.id) && ANSWER_ID.test(a.id) && str(a.text) && str(a.author)
      ? [{ id: a.id, text: mask(a.text).slice(0, 500), author: who(a.author, me), at: at(a.at), locked: (cast.get(a.id) ?? []).some((s) => s !== a.author) }] : []);
}

/* The design as the reader shows it (shared_reader._dto). `names`: the directory's, for an editor. */
export function sharedDesign(docId: string, view: View, me: string, names?: Record<string, string> | null): SharedDesign {
  if (!isInt(view.rev)) throw new Error("the Library's answer has no revision");
  const body = content(view);
  const votes = new Map(list(view.decisions).flatMap((d) => isObj(d) && str(d.id) ? [[d.id, isObj(d.votes) ? d.votes : {}] as const] : []));
  const decisions = body.decisions.map((d) => {
    const cast = new Map(Object.entries(votes.get(d.id) ?? {}).flatMap(([option, who]) => Array.isArray(who) ? [[option, who.map(String)] as const] : []));
    return {
      ...d, votes: Object.fromEntries([...cast].map(([option, them]) => [option, them.map((s) => who(s, me))])),
      confirmed: [...cast].find(([, them]) => them.includes(me))?.[0] ?? null, answers: answers(view, d.id, cast, me),
    };
  }) as unknown as PlanDecisionDTO[];
  const history = list(view.revisions).filter((r): r is View => isObj(r) && isInt(r.rev) && REVISION_SOURCES.includes(r.source as string));
  const author = history.length ? history[0].author : view.author;
  const threads = list(view.threads).flatMap((t) => thread(t, me) ?? []);
  const written: Record<string, string> = {};     // the names the Library wrote win over the directory's
  for (const t of threads) {
    for (const row of [t, ...(t.replies ?? [])] as { author: string; author_name?: string | null }[]) {
      if (row.author !== PERSON && row.author_name) written[row.author] = row.author_name;
      row.author_name = row.author === PERSON ? null : row.author_name ?? names?.[row.author] ?? "A teammate";
    }
  }
  const signOffs = list(view.sign_offs).flatMap((s) => isObj(s) && str(s.sub) && isInt(s.rev)
    ? [{ sub: s.sub, rev: s.rev, at: at(s.at), optional: (s.optional ?? null) as boolean | null }] : []);
  const signOff = view.sign_off === "required" || view.sign_off === "optional" ? view.sign_off : null;
  return {
    id: docId, session: "", title: named(view.title) && view.title.trim() ? mask(view.title) : UNTITLED, rev: view.rev, state: "open", ask: body.ask,
    markdown: body.markdown, lede: body.lede, sections: body.sections, decisions, split: [], queued: 0,
    created_at: history.length ? at(history[0].at) : 0, reference: str(view.reference) ? mask(view.reference) : null,
    revisions: history.map((r) => ({ rev: r.rev as number, author: who(r.author, me), source: r.source, title: str(r.title) ? mask(r.title) : null, changed: list(r.changed), at: at(r.at) })),
    threads, teammate_names: { ...names, ...written }, gate: gate(view, me), me,
    author: str(author) ? who(author, me) : null,
    can_edit: can(view, me, "can_edit"), can_comment: can(view, me, "can_comment"), can_suggest: can(view, me, "can_suggest"),
    can_sign_off: view.as_built !== true && canSign(view, me, author), sign_off: signOff, sign_offs: signOffs,
    access_request: (view.access_request ?? null) as SharedDesign["access_request"],
    signed_off: signOffs.some((s) => s.sub === me && s.rev === view.rev),
  } as SharedDesign;
}
