/* The doc reader's client in a browser on the website (readerClient.ts): the same Library routes the
   daemon calls for the app (brindle/pro/shared_reader.py, share_access.py, share_links.py;
   docs/shared-designs-api.md in pawdelta-web), sent from the page with the website's sign-in cookie
   (credentials: "include") and the site's CSRF token on every write. The Library makes every check,
   as it does for the daemon: this client offers nothing the server wouldn't let this account do.

   What only the app can do (Build, Send back, Keep, the session's workers, typing in the live text)
   isn't here: the reader offers "Open in brindle" in its place (openInApp), a brindle://doc link. */

import { checkBaseline, DaemonError } from "../api/errors";
import { LIVE_RELOAD } from "../api/liveProtocol";
import type { DesignShareLink, LibraryPerson, PeopleQuery, ShareAccess, ShareAccessLevel, ShareLinkScope, SharedDesign } from "../api/client";
import type { DesignReaderClient, LiveReview, LiveReviewHandlers } from "../screens/Session/Visuals/readerClient";
import { approvalNumber, can, content, sharedDesign, type View } from "./libraryView";
import { compare, timeline } from "./revisions";

/* The header the site's CSRF token travels in, on every request that writes. */
export const CSRF_HEADER = "X-CSRF-Token";

export interface WebReaderConfig {
  /* Where the Library's routes are served to this page: the prefix before /analysis-docs. */
  api: string;
  /* The site's CSRF token for this page. */
  csrf: string;
  /* The signed-in account's id: the Library's `sub`. */
  me: string;
  /* The organization the page was opened for (?org_id=), when it names one. */
  org?: string;
  fetch?: typeof fetch;
  /* Goes to a link (Open in brindle): the page's own location by default. */
  open?(url: string): void;
}

/* The app's own link to a doc: brindle://doc/{id}?org=… (lib/deeplink.ts). */
export function appLink(doc: string, org?: string): string {
  return `brindle://doc/${encodeURIComponent(doc)}${org ? `?org=${encodeURIComponent(org)}` : ""}`;
}

const q = encodeURIComponent;
const isObj = (raw: unknown): raw is View => typeof raw === "object" && raw !== null && !Array.isArray(raw);
const str = (raw: unknown): raw is string => typeof raw === "string";
const LEVELS: ShareAccessLevel[] = ["view", "comment", "edit"];
const ON_PLAN_ROLES = ["author", "required", "optional", "editor", "suggester", "commenter"];
const LINK_ACCESS = ["anyone", "org", "team", "off"];

type Method = "GET" | "POST" | "PUT" | "DELETE";
export type WebReaderClient = DesignReaderClient & Required<Pick<DesignReaderClient,
  "sharedDesignHistory" | "sharedDesignRevisionChanges" | "restoreSharedDesign" | "designPeople" | "designAccess"
  | "inviteDesignPerson" | "setDesignPersonAccess" | "setDesignPersonSignOff" | "removeDesignPerson" | "removeDesignScope"
  | "unshareDesign" | "designShareLink" | "copyDesignShareLink" | "updateDesignShareLink" | "revokeDesignShareLink" | "liveReview" | "openInApp">>;

export function webReaderClient(config: WebReaderConfig, doc: string): WebReaderClient {
  const send = config.fetch ?? ((input: RequestInfo | URL, init?: RequestInit) => fetch(input, init));
  const base = config.api.replace(/\/+$/, "");
  const me = config.me;

  async function call<T = View>(method: Method, path: string, body?: unknown): Promise<T> {
    const headers: Record<string, string> = { Accept: "application/json" };
    if (method !== "GET") headers[CSRF_HEADER] = config.csrf;
    if (body !== undefined) headers["Content-Type"] = "application/json";
    let response: Response;
    try {
      response = await send(base + path, { method, headers, credentials: "include", body: body === undefined ? undefined : JSON.stringify(body) });
    } catch {
      throw new DaemonError("unreachable", "Can't reach brindle right now. Check your connection and try again.", 0);
    }
    const got: unknown = await response.json().catch(() => ({}));
    if (!response.ok) {
      const error = isObj(got) && str(got.error) ? got.error : "http";
      const why = isObj(got) && str(got.error_description) && got.error_description.trim() ? got.error_description
        : response.status === 401 ? "Sign in again to keep reading this plan." : `The server answered ${response.status}.`;
      throw new DaemonError(error, why, response.status);
    }
    return (isObj(got) ? got : {}) as T;
  }

  const doc_ = (id: string, tail = "") => `/analysis-docs/${q(id)}${tail}`;
  const design = (id: string, tail = "") => doc_(id, `/design${tail}`);

  /* The org's members by sub, this account too (the people search below leaves nobody out, but is editors' only). */
  let roster: Promise<Record<string, string>> | null = null;
  const members = (): Promise<Record<string, string>> => (roster ??= !config.org ? Promise.resolve({} as Record<string, string>) : call("GET", `/orgs/${q(config.org)}/members`).then((got) => Object.fromEntries(
    (Array.isArray(got.members) ? got.members : []).flatMap((m) => {
      if (!isObj(m) || !str(m.sub)) return [];
      const name = [m.display_name, m.name, [m.first_name, m.last_name].filter(str).join(" "), m.email].find((n) => str(n) && n.trim());
      return name ? [[m.sub, (name as string).trim()]] : [];
    })), () => { roster = null; return {} as Record<string, string>; }));

  /* The directory's names: the people search for an editor, else the org's members. */
  const names = async (id: string, view: View, directory?: Awaited<ReturnType<typeof people>>["people"]) => {
    const known = await members();
    const rows = directory ?? (can(view, me, "can_edit") ? await people(id, {}).then((got) => got.people, () => null) : null);
    const found = rows && Object.fromEntries(rows.map((p) => [p.id, p.display_name.trim() || p.email.trim() || "A teammate"]));
    return found ? { ...known, ...found } : Object.keys(known).length ? known : null;
  };

  /* The design as `view` leaves it, titled from the doc's own entry when the view has none. */
  async function shown(id: string, view: View): Promise<SharedDesign> {
    let titled = view;
    if (!(str(view.title) && view.title.trim())) {
      const meta = await call("GET", doc_(id)).catch(() => ({} as View));
      if (str(meta.title) && meta.title.trim()) titled = { ...view, title: meta.title };
    }
    return sharedDesign(id, titled, me, await names(id, view));
  }

  /* The doc's open live reviews (review below), told of each view of it this page reads, newest
     first: a read that started before the last one told them answers too late to count. */
  const watchers = new Map<string, Set<(view: View) => void>>();
  const order = new Map<string, { started: number; told: number }>();
  const ticket = (id: string) => {
    const seen = order.get(id) ?? { started: 0, told: 0 };
    order.set(id, seen);
    return { seen, n: ++seen.started };
  };
  const tell = (id: string, view: View, at: { seen: { told: number }; n: number }) => {
    if (at.n <= at.seen.told) return;
    at.seen.told = at.n;
    for (const watch of [...(watchers.get(id) ?? [])]) watch(view);
  };
  async function readView(id: string): Promise<View> {
    const at = ticket(id);
    const view = await call("GET", design(id));
    tell(id, view, at);
    return view;
  }

  /* After a write: an open review reads the view again. A write's own answer isn't told to it,
     since that answer can arrive after a read that started later and saw more (a Reopen). */
  const reviewAgain = (id: string) => {
    if (watchers.get(id)?.size) readView(id).catch(() => {});
  };

  const read = async (id: string) => shown(id, await readView(id));
  /* A write whose answer is the design view; read again when it isn't one (an older Library). */
  const viewAfter = async (id: string, answer: View) => {
    if (typeof answer.rev !== "number") return shown(id, await readView(id));
    reviewAgain(id);
    return shown(id, answer);
  };

  async function people(id: string, query: PeopleQuery) {
    const params = new URLSearchParams(Object.entries(query).filter((e): e is [string, string] => str(e[1]) && ["q", "team", "role", "on_plan", "include_unshared"].includes(e[0])));
    const got = await call("GET", design(id, "/people") + (params.toString() ? `?${params}` : ""));
    const rows = Array.isArray(got.people) ? got.people : [];
    return {
      people: rows.flatMap((raw) => {
        if (!isObj(raw) || !str(raw.id) || !raw.id) return [];
        const email = str(raw.email) ? raw.email : "", role = raw.on_plan_role;
        return [{
          id: raw.id, display_name: (str(raw.display_name) ? raw.display_name.trim() : "") || email || raw.id, email,
          teams: (Array.isArray(raw.teams) ? raw.teams : []).flatMap((t) => isObj(t) && str(t.id) && t.id ? [{ id: t.id, name: (str(t.name) && t.name) || t.id }] : []),
          role: str(raw.role) ? raw.role : "", on_plan: typeof raw.on_plan === "boolean" ? raw.on_plan : !!role,
          on_plan_role: ON_PLAN_ROLES.includes(role as string) ? role : null,
        }];
      }),
    } as { people: { id: string; display_name: string; email: string; on_plan: boolean; on_plan_role: string | null; role: string; teams: { id: string; name: string }[] }[] };
  }

  /* Who has the design (share_access.summary): its teams and org, and each person given it or asked to sign. */
  async function access(id: string): Promise<ShareAccess> {
    const [meta, view] = await Promise.all([call("GET", doc_(id)), readView(id)]);
    const found = await people(id, {}).then((got) => got.people, () => []);
    const directory = await names(id, view, found).catch(() => null);
    const teams = new Map(found.flatMap((p) => p.teams.map((t) => [t.id, t.name] as const)));
    const owner = isObj(meta.scope) ? meta.scope : {};
    const leftOut = new Set([owner.kind === "user" ? owner.id : undefined, view.author]);
    const scopes = (Array.isArray(meta.scopes) ? meta.scopes : []).filter((s): s is View => isObj(s) && str(s.id));
    const grants = isObj(view.permissions) ? view.permissions : {};
    const reviewers = new Map((Array.isArray(view.reviewers) ? view.reviewers : []).flatMap((r) => isObj(r) && str(r.sub) ? [[r.sub, r] as const] : []));
    const subs = [...new Set([...scopes.filter((s) => s.kind === "user").map((s) => s.id as string), ...Object.keys(grants), ...reviewers.keys()])];
    return {
      shared: true, kept_here: null,
      scopes: scopes.filter((s) => s.kind === "group" || s.kind === "org").map((s) => ({
        kind: s.kind as string, id: s.id as string, access: savedLevel(s.access),
        ...(s.kind === "group" && teams.has(s.id as string) ? { name: teams.get(s.id as string) } : {}),
      })),
      people: subs.filter((sub) => !leftOut.has(sub)).map((sub) => {
        const grant = isObj(grants[sub]) ? grants[sub] as View : {};
        const signer = reviewers.get(sub);
        return {
          sub, name: directory?.[sub] ?? null, access: grant.can_edit ? "edit" : grant.can_comment ? "comment" : "view",
          sign_off: signer === undefined ? null : signer.required ?? true ? "required" : "optional",
        };
      }),
    };
  }

  function level(raw: unknown): ShareAccessLevel {
    if (!LEVELS.includes(raw as ShareAccessLevel)) throw new DaemonError("invalid", "access is view, comment or edit", 400);
    return raw as ShareAccessLevel;
  }

  function savedLevel(raw: unknown): ShareAccessLevel {
    return raw === "comment" || raw === "edit" ? raw : "view";
  }

  const answered = async (id: string, answer: View) => {
    if (!isObj(answer.design)) return readView(id);
    reviewAgain(id);
    return answer.design;
  };
  const person = (id: string, sub: string) => design(id, `/permissions/${q(sub)}`);

  /* A design's share link (share_links._link): none, or one this page can't read, is null. */
  function link(raw: unknown) {
    if (!isObj(raw) || !str(raw.url) || !raw.url.startsWith("https://")) return null;
    return {
      url: raw.url, created_at: typeof raw.created_at === "number" ? raw.created_at : null,
      access: LINK_ACCESS.includes(raw.access as string) ? raw.access : "anyone",
      permission: savedLevel(raw.permission), scope: isObj(raw.scope) ? raw.scope : null,
    } as DesignShareLink["link"];
  }
  async function linkCall(method: Method, id: string, body?: unknown) {
    return link((await call(method, design(id, "/share-link"), body)).link);
  }
  async function readLink(id: string): Promise<DesignShareLink> {
    try {
      const got = await linkCall("GET", id);
      return (got?.access === "off" ? { available: true, link: got, access: "off" } : { available: true, link: got }) as DesignShareLink;
    } catch (e) {
      // No share links on this account's plan (below Pro): nothing to offer.
      if (e instanceof DaemonError && e.status === 402) return { available: false, link: null } as DesignShareLink;
      if (e instanceof DaemonError && e.status === 404 && e.code === "not_found") return { available: true, link: null } as DesignShareLink;
      throw e;
    }
  }

  /* A review change to the design, as the reader writes it (docSource.sharedSource): `tail` under
     /design, the body the Library takes (client_id travels as its idempotency key). */
  async function write(id: string, tail: string, body: Record<string, unknown>): Promise<SharedDesign> {
    const { client_id, repo: _repo, ...rest } = body;
    const key = str(client_id) ? { idempotency_key: client_id } : {};
    if (tail === "comments" || tail === "suggestions") return viewAfter(id, await call("POST", design(id, `/${tail}`), { ...rest, ...key }));
    if (tail === "sign-offs") {
      const { version, ...signed } = rest;
      return viewAfter(id, await call("POST", design(id, "/sign-offs"), typeof version === "number" ? { ...signed, rev: version } : signed));
    }
    if (tail === "answers") {
      const answer = `own-${[...crypto.getRandomValues(new Uint8Array(6))].map((b) => b.toString(16).padStart(2, "0")).join("")}`;
      await call("POST", design(id, "/answers"), { rev: rest.rev, decision: rest.decision, id: answer, text: rest.text });
      return viewAfter(id, await call("POST", design(id, "/votes"), { rev: rest.rev, decision: rest.decision, option: answer }));
    }
    if (tail.startsWith("answers/")) {
      return viewAfter(id, rest.remove === true
        ? await call("DELETE", design(id, `/${tail}?${new URLSearchParams({ rev: String(rest.rev) })}`))
        : await call("PUT", design(id, `/${tail}`), { rev: rest.rev, text: rest.text }));
    }
    if (tail === "votes" || tail.startsWith("threads/") || tail.startsWith("access-requests")) {
      return viewAfter(id, await call("POST", design(id, `/${tail}`), rest));
    }
    throw new DaemonError("invalid", "This change can't be made here.", 400);
  }

  const readRevision = (id: string, rev: number) => call("GET", design(id, `/revisions/${rev}`));
  async function revision(id: string, rev: number) {
    return { rev, ...content(await readRevision(id, rev)) };
  }

  async function restore(id: string, rev: number, from: number): Promise<SharedDesign> {
    if (!Number.isSafeInteger(rev) || !Number.isSafeInteger(from) || from <= 0 || from >= rev) {
      throw new DaemonError("invalid", "Choose an earlier revision to restore.", 400);
    }
    const view = await readView(id);
    if (!can(view, me, "can_edit")) throw new DaemonError("forbidden", "Editing access is required to restore a revision.", 403);
    // A live draft takes a restore through POST /restore, on servers that offer live_restore.
    const live = isObj(view.draft) && Array.isArray(view.features) && view.features.includes("live_restore");
    if (isObj(view.draft)) {
      if (view.draft.frozen) throw new DaemonError("frozen", "This version is frozen for approval. Reopen it before changing the plan.", 409);
      if (!live) throw new DaemonError("live_draft", "The Library has a live draft and cannot restore a whole revision.", 409);
    }
    if (view.rev !== rev) throw new DaemonError("stale", "The Library has moved on. Read the plan again before restoring.", 409);
    if (live) return viewAfter(id, await call("POST", design(id, "/restore"), { rev, from_rev: from }));
    // Send the archived content, preserving fields that the reading projection masks or omits.
    const { lede, sections, decisions, split, ask } = await readRevision(id, from);
    return viewAfter(id, await call("POST", design(id, "/revisions"), { rev, lede, sections, decisions, split, ask }));
  }

  const client: WebReaderClient = {
    canAskBrindle: false,
    sharedDesign: (id) => read(id),
    writeSharedDesign: (id, tail, body) => write(id, tail, body),
    libraryPeople: async () => {
      if (!config.org) return { people: [], me };
      const got = await call("GET", `/orgs/${q(config.org)}/members`);
      const people: LibraryPerson[] = (Array.isArray(got.members) ? got.members : []).flatMap((m) => isObj(m) && str(m.sub) && m.sub !== me ? [{
        sub: m.sub, email: str(m.email) ? m.email : "",
        ...Object.fromEntries(["display_name", "first_name", "last_name", "name"].filter((k) => str(m[k])).map((k) => [k, m[k]])),
      } as LibraryPerson] : []);
      return { people, me };
    },
    sharedDesignHistory: async (id) => timeline(await readView(id), me),
    /* `against` names the baseline and is refused as the daemon refuses it (shared_reader.comparison). */
    sharedDesignRevisionChanges: async (id, rev, _repo, against) => {
      checkBaseline(against);
      const view = await readView(id);
      const listed = (Array.isArray(view.revisions) ? view.revisions : []).flatMap((r) => isObj(r) && typeof r.rev === "number" ? [r.rev] : []);
      if (against !== undefined) {
        // An unknown revision, the target too, is a 404 before a baseline that isn't earlier is a 400.
        if (!listed.includes(against) || (against >= rev && !listed.includes(rev))) throw new DaemonError("not_found", "No such revision.", 404);
        if (against >= rev) throw new DaemonError("invalid", "Choose an earlier revision to compare with.", 400);
        const [target, baseline] = await Promise.all([revision(id, rev), revision(id, against)]);
        return compare(target, baseline);
      }
      const older = listed.filter((n) => n < rev);
      const [current, previous] = await Promise.all([revision(id, rev), older.length ? revision(id, Math.max(...older)) : null]);
      return compare(current, previous);
    },
    restoreSharedDesign: restore,
    designPeople: (id, query = {}) => people(id, query) as never,
    designAccess: (id) => access(id),
    inviteDesignPerson: async (id, sub, accessLevel, signOff) => shown(id, await answered(id, await call("POST", doc_(id, "/share"),
      { scope: { kind: "user", id: sub }, access: level(accessLevel), sign_off: signOff ? "required" : "none" }))),
    setDesignPersonAccess: async (id, sub, accessLevel) => viewAfter(id, await call("PUT", person(id, sub), { access: level(accessLevel) })),
    setDesignPersonSignOff: async (id, sub, must) => viewAfter(id, await call("PUT", person(id, sub), { sign_off: must ? "required" : "none" })),
    removeDesignPerson: async (id, sub) => shown(id, await answered(id, await call("DELETE", doc_(id, `/share/user/${q(sub)}`)))),
    removeDesignScope: async (id, scope) => {
      if ((scope.kind !== "group" && scope.kind !== "org") || !scope.id) throw new DaemonError("invalid", "a scope is a team (group) or the org, by id", 400);
      await call("DELETE", doc_(id, `/share/${scope.kind}/${q(scope.id)}`));
      return read(id);
    },
    /* Stop sharing with everyone: every scope and person but the owner's, as the daemon does (shared_docs._unshare). */
    unshareDesign: async (id) => {
      const [meta, view] = await Promise.all([call("GET", doc_(id)), readView(id)]);
      const owner = isObj(meta.scope) ? meta.scope : {};
      // Only a link, scope or person already gone counts as done; a refusal stops here and says so.
      const gone = (e: unknown) => { if (!(e instanceof DaemonError && e.status === 404)) throw e; };
      // The share link first: it would keep the plan open to anyone who has it.
      await call("DELETE", design(id, "/share-link")).catch(gone);
      const targets = new Map<string, string>();
      for (const s of Array.isArray(meta.scopes) ? meta.scopes : []) {
        if (isObj(s) && str(s.kind) && str(s.id) && !(s.kind === owner.kind && s.id === owner.id)) targets.set(`${s.kind}/${s.id}`, `${q(s.kind)}/${q(s.id)}`);
      }
      // People who have the design only through its permissions or as reviewers.
      const keep = new Set([owner.kind === "user" ? owner.id : undefined, view.author, me]);
      const sole = [...Object.keys(isObj(view.permissions) ? view.permissions : {}),
        ...(Array.isArray(view.reviewers) ? view.reviewers : []).flatMap((r) => isObj(r) && str(r.sub) ? [r.sub] : [])];
      for (const sub of sole) if (!keep.has(sub)) targets.set(`user/${sub}`, `user/${q(sub)}`);
      for (const path of targets.values()) await call("DELETE", doc_(id, `/share/${path}`)).catch(gone);
      return read(id);
    },
    designShareLink: (id) => readLink(id),
    copyDesignShareLink: async (id, _repo, scope?: ShareLinkScope) => {
      const state = await readLink(id);
      if (!state.available) throw new DaemonError("not_entitled", "Share links come with brindle Pro.", 402);
      const body = { ...(scope?.scope ? { scope: scope.scope } : {}), ...(scope?.team ? { team: scope.team } : {}), ...(scope?.permission ? { permission: scope.permission } : {}) };
      const existing = (state.link?.scope ?? {}) as { kind?: string; team?: string };
      let made = state.link;
      if (!made || (scope?.scope != null && (existing.kind !== scope.scope || (existing.team ?? null) !== (scope.team ?? null)))) made = await linkCall("POST", id, Object.keys(body).length ? body : undefined);
      else if (scope?.permission && made.permission !== scope.permission) made = await linkCall("PUT", id, body);
      if (!made) throw new DaemonError("upstream", "The Library made no link.", 502);
      return { ...state, link: made };
    },
    updateDesignShareLink: async (id, settings) => {
      const state = await readLink(id);
      const body = Object.fromEntries(Object.entries(settings).filter(([k]) => ["scope", "team", "permission"].includes(k)));
      return { ...state, link: await linkCall("PUT", id, body) };
    },
    revokeDesignShareLink: async (id) => {
      await call("DELETE", design(id, "/share-link"));
      return { available: true, link: null } as DesignShareLink;
    },
    liveReview: (id, handlers) => review(id, handlers),
    openInApp: () => (config.open ?? ((url: string) => window.location.assign(url)))(appLink(doc, config.org)),
  };

  /* The live review over plain HTTP. It follows the design as this page reads it: every read of the
     view (the reader's own reads as it reads the design again, a read after each write, and its own
     after a sign-off, Freeze or Reopen) tells the open reviews of that doc, so a Freeze or Reopen
     made elsewhere shows at the reader's next read. A view names the draft (its base revision and
     the version frozen, if any); its text, writers and snapshot come from GET /draft, taken only
     when it names that same draft, with the approvals of the version it froze. A read that fails
     changes nothing: the next one brings the review. The text itself is typed in the app. */
  function review(id: string, handlers: LiveReviewHandlers): LiveReview {
    let closed = false;
    let rev = 0;
    let frozen: number | null = null;
    // A review state was shown: if the draft then ends, the reader opens the review again to find the next.
    let live = false;
    // The latest view this review took: an older one's draft read that answers later is dropped.
    let latest = 0;
    // The draft moved between a view and its draft read: the view is read again, once, for a coherent pair.
    let settling = false;
    const stop = () => {
      closed = true;
      watchers.get(id)?.delete(take);
    };
    async function take(view: View) {
      if (closed) return;
      const n = ++latest;
      rev = typeof view.rev === "number" ? view.rev : rev;
      const named = isObj(view.draft) ? view.draft : null;
      if (!named) {
        // No live draft: nothing to show until there is one (the reader approves the head revision).
        frozen = null;
        if (live) {
          stop();
          handlers.onClose?.(LIVE_RELOAD);
        }
        return;
      }
      const pinned = typeof named.frozen === "number" ? named.frozen : null;
      let draft: View;
      try {
        draft = await call("GET", design(id, "/draft"));
      } catch {
        return;
      }
      if (closed || n !== latest) return;
      const drafted = typeof draft.frozen === "number" ? draft.frozen : null;
      if (drafted !== pinned || (named.base_rev !== undefined && draft.base_rev !== named.base_rev)) {
        if (!settling) {
          settling = true;
          refresh();
        }
        return;
      }
      settling = false;
      frozen = pinned;
      live = true;
      const known = await members();
      if (closed || n !== latest) return;
      const nameOf = (sub: string) => (sub === me ? known[sub] ?? "You" : known[sub] ?? "A teammate");
      const history = Array.isArray(view.revisions) ? view.revisions.filter(isObj) : [];
      const author = history[0]?.author ?? view.author;
      const writers = (Array.isArray(draft.writers) ? draft.writers : []).flatMap((w) => isObj(w) && str(w.sub) ? [nameOf(w.sub)] : []);
      const signs = (Array.isArray(view.sign_offs) ? view.sign_offs : []).filter((s): s is View => isObj(s) && s.rev === pinned && str(s.sub));
      handlers.onState({
        // The strip says "Frozen by {author}": by name, as the daemon's live state does.
        author: str(author) ? nameOf(author) : "",
        lock: pinned !== null ? "sign_off" : draft.author_offline ? "author_offline" : null,
        // The signers as the daemon sends them (pro/live_docs.py): every signer's account id, this
        // account's too, in signOffs, and the optional ones again in optionalSignOffs.
        version: pinned === null ? null : {
          id: pinned, approvalNumber: approvalNumber(view, pinned), writers, snapshot: str(draft.snapshot) ? draft.snapshot : "",
          signOffs: signs.map((s) => s.sub as string),
          optionalSignOffs: signs.filter((s) => s.optional).map((s) => s.sub as string),
        },
      });
    }
    const refresh = () => {
      if (!closed) readView(id).catch(() => {});
    };
    const act = (action: "freeze" | "reopen") => {
      call("POST", design(id, `/${action}`), { rev: action === "reopen" && frozen !== null ? frozen : rev })
        .then(refresh, (e: unknown) => handlers.onRefused?.({ action, reason: e instanceof Error ? e.message : String(e) }));
    };
    if (!watchers.has(id)) watchers.set(id, new Set());
    watchers.get(id)!.add(take);
    refresh();
    return { freeze: () => act("freeze"), reopen: () => act("reopen"), refresh, close: stop };
  }

  return client;
}
