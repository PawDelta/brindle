/* An in-memory brindle daemon for tests: a `fetch` serving the v1 read routes
   and a WebSocket factory serving /v1/events, both behind the same guard as
   brindle/daemon/auth.py (Bearer token on HTTP, token as the first WS frame
   or close 4401), with the events feed's replay rules (events.py Feed.start:
   events above `since`, or "resnapshot" when they can't all be replayed).
   Its panes (agents' windows, action terminals) are shown as the app's tmux
   client shows them, through `ptyViews()`: PtyViews whose views draw a pane's
   screen, then what it prints, and tmux's "Pane is dead" once its command
   has exited. */

import { EphemeralStore, LoroDoc, decodeImportBlobMeta } from "loro-crdt";
import { ACCOUNTS as MEDIA_ACCOUNTS, SOURCES as MEDIA_SOURCES, TODAY as MEDIA_TODAY } from "../media/fixtures";
import type { MediaReviewData, ReviewDecisionResult } from "../media/review/types";
import { composePost, previewText } from "../media/calendar/compose";
import type { CalendarData, CalendarDraftInput } from "../media/calendar/types";
import type { EmailAccount, EmailAudiences, EmailData, EmailDraft } from "../media/email/types";
import type { AutomationData, AutomationOffer, Draft, OutreachData } from "../media/outreach/types";
import { TEAM as MEDIA_TEAM, manualPause } from "../media/setup/fixtures";
import type { LaunchChoice, PauseInfo, PauseState, Person, SavedSetup, TeamData } from "../media/setup/types";
import type { MediaSource, MediaAccount, TodayData } from "../media/types";
import type { OfficialAccount } from "../media/connect/officialConnect";
import { checkedAt, normalizePostUrl, releaseLaunch, type StoredLaunch, type StoredResults } from "../media/launch/model";
import type { LaunchFields, MadeLaunch, TellReply } from "../media/launch/made";
import type { MediaAnalyticsDTO, MediaCustomerInsightsDTO } from "../api/schema";
import { INSIGHTS as MEDIA_INSIGHTS } from "../media/insights/fixtures";
import { ANALYTICS as MEDIA_ANALYTICS } from "../media/insights/analyticsFixture";
import { needsCountConsent, type ActivePingStatus } from "../api/activePing";
import { DaemonClient, fromBase64, toBase64, type GithubConnection, type LiveDocState, type Plan, type RoutingGoalDTO, type RoutingWeights } from "../api/client";
import { liveReviewGate } from "../api/liveReview";
import type { BusEvent, StreamMessage, WebSocketLike } from "../api/events";
import { WS_UNAUTHORIZED } from "../api/events";
import type { PtyStatus, PtyViewHandlers, PtyViewOpener, PtyViews, PtyViewTarget } from "../api/ptyView";
import type {
  AccountDTO,
  AgentDoctorFindingDTO,
  OrgLinkDTO,
  AgentDTO,
  AskDTO,
  AskGroupDTO,
  AskResultDTO,
  ChatChannelOpenPlanDTO,
  ChatChannelPlanTitleDTO,
  ChatChannelTeamDTO,
  DecisionDTO,
  OrgControlViewDTO,
  PermissionPolicyDTO,
  PermissionRuleDTO,
  SavedActionDTO,
  GoalDTO,
  InboxItemDTO,
  ProfileDTO,
  RoutingAgentDTO,
  RoutingDTO,
  RoutingSavedOrderDTO,
  RoutingKindDTO,
  RoutingLockDTO,
  RoutingPolicyDTO,
  RoutingProfileDTO,
  Forecast,
  RoutingRule,
  RoutingSettingDTO,
  RoutingTierDTO,
  SessionDTO,
  WorkspaceDTO,
  CloudOptionsDTO,
} from "../api/schema";
import { LOGIN_PROVIDERS } from "../api/client";
import type { ChatAgentDTO, ChatConvDTO, ChatGrantsDTO, ChatMeDTO, ChatMemberDTO, ChatOrderDTO, ChatPendingDTO, ChatPostDTO, ChatPrincipalDTO, ChatRequestDTO, ChatSendDTO, ChatSessionDTO, ChatStateDTO } from "../store/chat";
import { isPlanDoc, stageOf, type DesignRecord } from "../screens/Library/libraryStages";
import { threadKey } from "../store/chat";
import type { AgentDefinition, DefinitionDisposition, DefinitionSave } from "../api/client";
import { hunksOf, parseDiff } from "../screens/Branch/parseDiff";
import type { AnalysisDoc, ChatSlackState, DocFormat, DocFormatView, TeamRulesDTO } from "../api/client";
import type { AccountInfo, CodingToolDTO, ConnectionReady,Cost, DebugEntry, ProviderConnection, DebugState, Diff, DoctorCheck, KbHit, KbSource, KeyInfo, KindExtras, Meta, NativeLead, PreflightItem, ProfileDetail, ProviderInstalled, Repo, RoutingPut, RoutingScope, RulePackInfo, Usage, UserSettings } from "../api/client";

export const BASE_URL = "http://127.0.0.1:47321";
export const TOKEN = "test-token";

export interface DaemonData {
  activePing?: ActivePingStatus;
  meta: Meta;
  repos: Repo[];
  sessions: SessionDTO[];
  workspaces: WorkspaceDTO[];
  inbox: InboxItemDTO[];
  goal: GoalDTO | null;
  decisions: DecisionDTO[];
  /* Optional hosted library fixtures, independent of the local KB. */
  docScopes?: import("../api/client").DocScope[];
  /* The Library's designs as the server lists them (doc_id) with each one's `design` review state; none: not entitled. */
  libraryDocs?: (Pick<AnalysisDoc, "source" | "plan_repo" | "draft" | "latest_version">
    & { doc_id: string; title: string; kind?: string; updated_at?: number; design?: object })[];
  knowledgeMap?: import("../api/client").KnowledgeMap;
  kbDocuments?: import("../api/client").MapNode[];
  profiles: ProfileDTO[];
  /* GET /profiles/{name}: what the resolved view adds to a listed profile
     (source, extends, rules, prompt, lint); a profile with no entry gets
     a built-in source, no packs, an empty prompt and a clean lint. */
  profileDetails: Record<string, Partial<Omit<ProfileDetail, keyof ProfileDTO>>>;
  /* GET /kb/search: the indexed chunks; a hit matches when its text or
     heading contains any word of the query (kb.search's OR of terms). */
  kbHits: KbHit[];
  /* GET /account: the DTO, with the entitlement's details when signed in. */
  account: AccountInfo;
  /* POST /account/switch-org: what the account (and the cost entitlement)
     becomes under each org; an org not listed is refused as the engine
     refuses one the person isn't a member of. */
  orgs: Record<string, { account: AccountInfo; costEntitled: boolean }>;
  /* POST /account/org-link: the engine's answer per org (brindle.pro.team_seat); an org not
     listed is one the account isn't in. A `switched` answer also switches, as switch-org does. */
  orgLinks: Record<string, OrgLinkDTO>;
  /* The pane of each agent (by id), as its window shows it; an agent with none has no window to view. */
  terminals: Record<string, Pane>;
  /* Agents closed with `brindle close`: left out of the snapshot (their
     running children stay in it), still served by GET /agents/{id}. */
  closed: AgentDTO[];
  /* Agent id → how many turn snapshots it has (brindle/rewind.py turns);
     POST /agents/{id}/rewind to a turn past these fails in its job. */
  turns: Record<string, number>;
  /* Set: a rewind fails with this message after dismissing the worker (its spawn failed). */
  rewindFails: string | null;
  /* Repo root → GET /profiles?repo= for it (a repo's own profiles); `profiles` otherwise. */
  profilesByRepo: Record<string, ProfileDTO[]>;
  /* Workspace id → its GET /diff answer (an empty diff when absent). */
  diffs: Record<string, Diff>;
  /* Workspace id → path → the file as it stands in the worktree (GET and
     PUT /workspaces/{id}/file; engine branch desktop/review-edit). The blob
     sha the routes answer is fakeBlob(content). */
  files: Record<string, Record<string, string>>;
  /* Provider → what its CLI needs before a launch (GET
     /providers/{p}/preflight; engine branch desktop/provider-preflight).
     A provider with none listed is ready. A start or continue of a session
     on a provider with an item still open is refused with 409 {preflight}. */
  preflight: Record<string, PreflightItem[]>;
  /* GET /providers/installed (engine branch feat/provider-install): each
     provider CLI as brindle detects it. By default Claude Code is found and
     signed in (the app goes straight in); the first launch's tests start
     with none found, or some (freshProviders). An install (POST .../install,
     the maker's own installer) makes a row found where that installer puts
     it, not signed in yet; signInProvider() finishes a provider's own sign-in.
     DELETE /providers/{p} turns a row off (state "off": still found,
     unused); POST /providers/{p}/use-mine or an install turns it back on. */
  providers: ProviderInstalled[];
  /* GET / PUT /providers/{p}/connection (brindle.connections): how each
     provider connects. A provider with none listed connects "auto" (its own
     sign-in). `clouds` per provider follows connections.ROUTES. */
  connections: Record<string, Partial<Omit<ProviderConnection, "provider">>>;
  /* GET /cloud/options: what this machine's cloud CLIs are set up with. */
  cloudOptions: CloudOptionsDTO;
  /* Every profile as GET /routing describes it (`excluded` is worked out
     from the excluded providers). */
  routingProfiles: RoutingProfile[];
  /* The routing keys of each settings file (config.scope_paths): the
     person's ~/.brindle/config.json, the repo's shared .brindle/config.json
     and its gitignored .brindle/config.local.json. One set for every repo,
     unless the repo has its own below. */
  routingConfig: Record<RoutingScope, RoutingFile>;
  /* Repo root → its own shared and local files (a scope left out is empty). */
  routingByRepo: Record<string, Partial<Record<"repo" | "local", RoutingFile>>>;
  /* The org policy GET /routing answers to (service/routing.py RoutingPolicy):
     none when the person is in no Team or Enterprise org. */
  routingPolicy: RoutingPolicyData | null;
  /* Kind of work → the profile hosted learning would run for it instead of
     the owner's pick (routes_read._routing_kinds' `learned`): reported only
     while the kind isn't locked and differs from the pick. */
  learned: Record<string, string>;
  /* GET /rules (ahead of the engine; profiles.list_rule_packs): every rule
     pack with its one-line description. POST /profiles names only these. */
  rulePacks: RulePackInfo[];
  /* The screen each action terminal starts with (POST /providers/{p}/login,
     /keys/{name}/set, /engine/upgrade), by the action's kind ("login codex",
     "key OPENAI_API_KEY", "upgrade"); a kind with none prints its command. */
  actionScreens: Record<string, string>;
  /* GET /kb/sources: the repo's knowledge base sources. */
  kbSources: KbSource[];
  /* The settings files GET /config reads (config.load_repo_config): the
     person's ~/.brindle/config.json, the repo's shared .brindle/config.json
     and its local config.local.json; and the keys' names. A PATCH writes
     into `user` or `local`. */
  config: { user: Record<string, unknown>; repo: Record<string, unknown>; local: Record<string, unknown>; keys: KeyInfo[] };
  /* GET and PATCH /user-settings (engine branch desktop/user-settings): the
     person's own settings that are not a repo's. A PATCH with a value the
     engine doesn't know is refused (400). */
  userSettings: UserSettings;
  /* GET and PATCH /coding-tools (routes_coding_tools): none when left out. */
  codingTools?: CodingToolDTO[];
  /* The supervisor CLI the person last picked (config.supervisor_pick, ~/.brindle/config.json
     `supervisor`): a provider-less start prefers it after the routing's supervisor choice. */
  supervisorPick?: string | null;
  /* GET /providers/native-leads (native.leads): the models a session's lead can run on in brindle's
     own loop, and the one it leads on with none picked (the first when left out). None: a key, cloud
     account or local model isn't set up. */
  nativeLeads?: NativeLead[];
  nativeLeadDefault?: string | null;
  /* GET and PUT /debug (staff-only debug logging): whether the account is
     staff and whether logging is on. A PUT from someone not staff is
     refused (403). POST /debug/log's entries land in `debugLog`. */
  debug: DebugState;
  debugLog: DebugEntry[];
  /* GET /profile/photo: the kept photo (a data URL); none when left out. */
  profilePhoto?: string | null;
  /* GET /doctor. */
  doctor: DoctorCheck[];
  /* GET / PUT /routing/goal (engine branch feat/routing-goal-api): what
     routing aims for and the preview at that point. None: the engine doesn't
     have the route yet (404). A PUT stores the weights (refused while
     `locked`) and answers with the preview's aim moved to them. */
  routingGoal?: RoutingGoalDTO | null;
  /* GET /routing's `forecast`: each provider's projection the sidebar and Agents read. None when unset. */
  routingForecast?: Forecast[];
  /* GET /routing's `saving`: the providers token saving moves work off now. */
  routingSaving?: string[];
  /* The "What's changed" notice GET /routing carries for someone who had tier lists;
     POST /routing/migration/dismiss clears it. */
  routingMigration?: RoutingDTO["migration"];
  /* GET /cost: refused (402 not_entitled, as cost.require_entitled does) unless `costEntitled`. */
  cost: Cost;
  costEntitled: boolean;
  /* GET /usage (routes_read.get_usage): every provider, and the near ones
     worst first. By default nothing is known and nothing is near. */
  usage: Usage;
  /* What POST /account/login makes the account once it ends. */
  accountAfterLogin: AccountDTO;
  /* The authorize URL the login job publishes for the app to open. */
  loginUrl: string;
  /* Root agent id → the session's review (daemon/session_review.py): whether
     brindle judges it ready for a PR and why not, its branch and base, and
     its diff against the base as a unified patch (GET /sessions/{root}/diff
     splits it into files and hunks as the engine does; 409 not_ready until
     ready). `pr`: the PR the person opened, with how many session commits
     aren't pushed to it yet (POST .../pr/push pushes them). A session with no entry reads
     as not ready. readyForPr() flips one and puts session.pr_ready on the bus. */
  sessionReview: Record<string, SessionReviewData>;
  /* Root agent id → path → the file as the session's checkout has it (GET,
     PUT and DELETE /sessions/{root}/file; fakeBlob(content) is its blob). */
  sessionFiles: Record<string, Record<string, string>>;
  /* Root agent id → path → the file as the PR base has it. With an entry
     here the session's diff is made from these against sessionFiles on
     every read, as the engine's follows the branch (an edit from the sheet
     shows in the next read; a new file joins the list, a deleted one
     leaves it); without one, sessionReview's fixed patch is served. */
  sessionBase: Record<string, Record<string, string>>;
  /* session_tokens on GET /sessions/{root}/view?tokens=1, by root; none: an engine that doesn't send it. */
  sessionTokens: Record<string, number>;
  /* The person's permission store (permissions.Store, GET /permissions):
     the preset, the unmatched setting, every rule and saved action, and
     per-rule prompt counts over the last day. */
  policy: { preset: string | null; unmatched: string; rules: PermissionRuleDTO[]; saved: SavedActionDTO[]; prompts: Record<string, number>; groups?: Record<string, { baseline: string; subcategories: Record<string, string> }>; org_controls?: OrgControlViewDTO[]; policy_on?: boolean; policy_source?: string };
  /* GET /permissions/asks: the requests hooks hold, grouped
     (permission_grants.groups). A decision takes its requests out of these
     and out of `inbox` (the hold's answer). */
  asks: AskGroupDTO[];
  /* Team chat (GET /v1/chat and the routes under it, routes_chat.py): the daemon's cache as the app
     reads it. None: signed out of brindle Pro, so Team chat is off. */
  chat?: FakeChat;
}

/* The daemon's Team chat cache and outbox, as routes_chat.py answers from them. */
export interface FakeChat {
  state: ChatStateDTO;                          // its conversations are the ones the person is in
  messages: Record<string, ChatPostDTO[]>;      // by conv, ascending by seq
  threads: Record<string, ChatPostDTO[]>;       // by `${conv}:${root}`, ascending by thread_seq
  pending: ChatPendingDTO[];                    // the outbox's rows not yet in the cache
  members: Record<string, ChatMemberDTO[]>;     // by conv
  channelTeams?: Record<string, ChatChannelTeamDTO[]>;
  channelPlans?: Record<string, (ChatChannelOpenPlanDTO | ChatChannelPlanTitleDTO)[]>;
  people: ChatPrincipalDTO[];                   // the picker's rows
  /* s3: the person's own session logs, by `${owner}/${device}/${session}`. */
  logs?: Record<string, Record<string, unknown>[]>;
  /* c1: a checkout's chat address by its root (null: no remote); by default github.com/acme/<folder>. */
  addresses?: Record<string, string | null>;
  /* c1: each team's people by the team's id (a team row is in `people` with kind "team"). */
  teams?: Record<string, string[]>;
  /* a3: the work requests the server holds as it answers them (`mine`, `actions` are worked out from the
     person's sub), and the organization's outside agents. */
  requests?: ChatRequestDTO[];
  agents?: ChatAgentDTO[];
  /* l2: a file's text by its id, for a file a message carries (a staged upload keeps its own bytes). */
  files?: Record<string, string>;
  /* r2: each channel's board order by conv, and the org's team rules. */
  orders?: Record<string, ChatOrderDTO>;
  rules?: TeamRulesDTO;
  /* s2: the person's own sessions on this machine as Team chat sees them, by root agent id. */
  sessions?: Record<string, ChatSessionDTO>;
  /* The next PUT /chat/sessions/{root}/private is answered with this refusal, once. `applied`: the switch
     was kept before the refusal, as routes_chat does when the uploaded log's delete can't reach the server
     (503 chat_offline, 502 refused); without it the switch is not kept (503 transcript_unreadable). */
  privateRefusal?: { code: string; status: number; message: string; applied: boolean };
  /* b2: the organization's Slack connection, and each Slack channel's name by id. */
  slack?: ChatSlackState;
  slackChannels?: Record<string, string>;
}

/* A checkout's chat address, as GET /chat/repos and the links route answer it. */
function chatAddress(chat: FakeChat, root: string): string | null {
  return chat.addresses && root in chat.addresses ? chat.addresses[root] : root.replace(/^.*\//, "github.com/acme/");
}

/* The real daemon answers every field of a chat DTO (service/dto.py's to_json), null, false, 0 or empty
   where it has nothing. A test seeds only the fields it cares about: these fill the rest on the way out, so
   the fake's answers have the real daemon's shape (tests/test_fake_daemon_contract.py). A field the seed
   gives is answered as given. */
function filled(defaults: Record<string, unknown>, row: object): Record<string, unknown> {
  const out: Record<string, unknown> = { ...defaults };
  for (const [k, v] of Object.entries(row)) if (v !== undefined) out[k] = v;
  return out;
}
const chatByOut = (by: object) => filled({ kind: "person", sub: null, device: null, session: null, handle: null, name: null }, by);
const chatPartyOut = (party: object | undefined) =>
  filled({ kind: "person", sub: null, agent: null, session: null, handle: null, name: null }, party ?? {});
const chatPrincipalOut = (p: ChatPrincipalDTO) =>
  filled({ kind: "person", sub: null, handle: null, name: null, member: null, size: null, ai: false }, p);
/* As the server says it: every current member is "active" or "away", a former one neither. */
const chatMemberOut = (p: ChatMemberDTO) => filled({ ...chatPrincipalOut(p), presence: p.member === false ? null : "away" }, p);
const chatPendingOut = (p: ChatPendingDTO) => filled({ root: null, text: "", state: "waiting", code: null, at: null }, p);
const chatGrantsOut = (g: ChatGrantsDTO | undefined) =>
  filled({ channels: [], chat: false, work_requests: false, library: "none", rules: "none", learnings: "none" }, g ?? {});
const chatOrderOut = (o: ChatOrderDTO | undefined) =>
  filled({ columns: { drafting: [], in_review: [], approved: [] }, version: 0, changed_by: null, changed_at: null }, o ?? {});
/* A team rule's scope as the org library keeps it: an org rule has no repositories. */
const chatRulesOut = (r: TeamRulesDTO | undefined) => filled({ rules: [], version: 0, updated_by: null, updated_at: null, stale: false }, {
  ...r, rules: (r?.rules ?? []).map((rule) => ({ ...rule, scope: { ...rule.scope, repos: rule.scope.repos ?? [] } })) });
/* Settings the org has not changed, as the server's chat settings start. */
const CHAT_SETTINGS = { team_chat: true, transcripts: false, slack: false, outside_agents: false, agent_work_requests: false,
  private_channels: true, create_channels: "everyone", retention_days: null };
/* A message as routes_chat._post answers it: `mine` when this person (or their supervisor) wrote it. */
function chatPostOut(m: ChatPostDTO, me: string | undefined): Record<string, unknown> {
  const by = m.by;
  return filled({ id: null, root: null, at: null, by: null, to: [], text: "", kind: null, mentions: [], session: null, files: [],
    library: [], sources: [], replies: 0, last_reply_at: null, edited_at: null, deleted: false, via: null, request: null, client_id: null,
    mine: !!by && !!me && by.sub === me && (by.kind === "person" || by.kind === "supervisor"), notices: [], passed: [], rule: null }, {
    ...m,
    by: by && chatByOut(by),
    mentions: m.mentions?.map((x) => filled({ session: null, tag: null }, x)),
    files: m.files?.map((f) => filled({ name: null, type: null, size: null, state: null, masked: false }, f)),
    library: m.library?.map((l) => filled({ title: null, kind: null, stage: null, access: null }, l)),
    sources: m.sources?.map((s) => filled({ title: null, detail: null, linked: false }, s)),
    reactions: m.reactions?.length ? m.reactions.map((r) => ({ ...r, me: !!me && r.subs.includes(me) })) : undefined,
  });
}
/* permissions.PRESETS, a few rules each (the engine's are longer): the
   routine allows, a credential deny, the destructive deny and the push
   into the default branch, which asks within each preset's limits. */
const presetRule = (id: string, kind: string, match: string, match_type: string, decision: string, limits?: PermissionRuleDTO["limits"]): PermissionRuleDTO =>
  ({ id, kind, match, match_type, decision, source: "preset", created: 0, describe: match_type === "exact" || match_type === "prefix" || match_type === "glob" || match_type === "push" ? `${kind} ${match_type} '${match}'` : match, limits: limits ?? null, exclusions: [] });
const pushDefault = (limits: PermissionRuleDTO["limits"]) => presetRule("d-push-default", "bash", "* → @default", "push", "ask", limits);
const ROUTINE = () => [
  presetRule("d-tracked", "read", "a file git tracks in the worktree or repo root", "tracked", "allow"),
  presetRule("d-ssh", "read", "~/.ssh*", "glob", "deny"),
  presetRule("d-git-force", "bash", "a git command with a force flag, or a push that forces or deletes a branch", "git-force", "deny"),
];
export const FAKE_PRESETS: Record<string, { rules: () => PermissionRuleDTO[]; unmatched: string; description: string }> = {
  autonomous: { rules: () => [...ROUTINE(), pushDefault({ max_scope: "all", life: "forever" })], unmatched: "allow", description: "Agents work without stopping. Everything runs automatically except pushes into the default branch and destructive actions." },
  permissive: { rules: () => [...ROUTINE(), pushDefault({ max_scope: "remote", life: "forever" })], unmatched: "ask", description: "Fewer interruptions for trusted teams." },
  standard: { rules: () => [...ROUTINE(), pushDefault({ max_scope: "destination", life: "time", minutes: 30 })], unmatched: "ask", description: "Routine reads and everyday commands run freely. Changes and sensitive actions ask within a defined scope." },
  secure: { rules: () => [...ROUTINE(), pushDefault({ max_scope: "branch", life: "time", minutes: 15 })], unmatched: "deny", description: "Narrow scopes, 15-minute approvals and a deny for anything no rule covers." },
};

/* A unified diff of two texts, as git prints it for one file: an LCS of
   their lines, the changes in hunks with three lines of context. */
export function unifiedDiff(path: string, before: string | null, after: string | null): string {
  const split = (t: string | null) => (t === null || t === "" ? [] : (t.endsWith("\n") ? t.slice(0, -1) : t).split("\n"));
  const a = split(before);
  const b = split(after);
  // The LCS table, then the edit script walked back from its end.
  const n = a.length;
  const m = b.length;
  const lcs: number[][] = Array.from({ length: n + 1 }, () => new Array<number>(m + 1).fill(0));
  for (let i = n - 1; i >= 0; i--) for (let j = m - 1; j >= 0; j--) lcs[i][j] = a[i] === b[j] ? lcs[i + 1][j + 1] + 1 : Math.max(lcs[i + 1][j], lcs[i][j + 1]);
  const ops: { tag: " " | "-" | "+"; text: string; i: number; j: number }[] = [];
  for (let i = 0, j = 0; i < n || j < m; ) {
    if (i < n && j < m && a[i] === b[j]) ops.push({ tag: " ", text: a[i], i: i++, j: j++ });
    else if (j < m && (i >= n || lcs[i][j + 1] >= lcs[i + 1][j])) ops.push({ tag: "+", text: b[j], i, j: j++ });
    else ops.push({ tag: "-", text: a[i], i: i++, j });
  }
  const changed = ops.map((o, k) => (o.tag === " " ? -1 : k)).filter((k) => k >= 0);
  if (changed.length === 0) return "";
  const header = [`diff --git a/${path} b/${path}`];
  if (before === null) header.push("new file mode 100644", `index 0000000..${fakeBlob(after ?? "").slice(0, 7)}`, "--- /dev/null", `+++ b/${path}`);
  else if (after === null) header.push("deleted file mode 100644", `index ${fakeBlob(before).slice(0, 7)}..0000000`, `--- a/${path}`, "+++ /dev/null");
  else header.push(`index ${fakeBlob(before).slice(0, 7)}..${fakeBlob(after).slice(0, 7)} 100644`, `--- a/${path}`, `+++ b/${path}`);
  const hunks: string[] = [];
  for (let c = 0; c < changed.length; ) {
    let end = c;
    while (end + 1 < changed.length && changed[end + 1] - changed[end] <= 6) end++;
    const from = Math.max(0, changed[c] - 3);
    const to = Math.min(ops.length, changed[end] + 4);
    const slice = ops.slice(from, to);
    const oldCount = slice.filter((o) => o.tag !== "+").length;
    const newCount = slice.filter((o) => o.tag !== "-").length;
    const oldStart = oldCount === 0 ? slice[0].i : slice.find((o) => o.tag !== "+")!.i + 1;
    const newStart = newCount === 0 ? slice[0].j : slice.find((o) => o.tag !== "-")!.j + 1;
    hunks.push(`@@ -${oldStart},${oldCount} +${newStart},${newCount} @@`, ...slice.map((o) => `${o.tag}${o.text}`));
    c = end + 1;
  }
  return [...header, ...hunks, ""].join("\n");
}

export interface SessionReviewData {
  ready: boolean;
  reasons: string[];
  branch: string;
  base: string;
  diff: string;
  pr?: { url: string; unpushed: number } | null;
}

/* Permission rules as POST /permissions keeps them (permissions.Rule.to_dict). */
export interface PermissionRule {
  id: string;
  kind: string;
  match: string;
  match_type: string;
  decision: string;
  source: string;
}

/* permissions.KINDS, MATCH_TYPES. */
export const PERMISSION_KINDS = ["read", "write", "edit", "bash", "fetch", "mcp", "other"];
export const MATCH_TYPES = ["exact", "prefix", "glob"];

/* config.RepoConfig's fields, with the type of each default, for PATCH /config's checks. */
const REPO_CONFIG_TYPES: Record<string, "string" | "number" | "boolean" | "list" | "dict" | "any"> = {
  setup: "list", teardown: "list", copy: "list", base_branch: "any", branch_prefix: "string", worktree_root: "any",
  default_agent: "string", fetch: "boolean", auto_update: "boolean", autopilot: "boolean", checks: "list",
  review: "any", reviewer: "string", review_profile: "any", second_review: "dict", pre_commit: "boolean",
  max_agents: "number", check_timeout: "number", check_concurrency: "number", usage_limit: "number",
  limit_cooldown_minutes: "any", graphify: "any", stale_after: "number", pipeline: "boolean", goal_audit: "boolean",
  review_rounds: "number", fable_escalation: "any", merge_into: "any", auto_merge_default_branch: "boolean",
  delegation: "string", max_weight: "any", plan_first: "boolean", permission_policy: "string", agy_approvals: "string",
  overlap: "any", coordinator: "boolean", protected_paths: "list", pool_size: "any", add_dirs: "list",
  worker_extra_read_dirs: "list", services: "list", local_models: "boolean", delete_merged_branches: "boolean",
  pr_footer: "boolean", sidebar: "string", rules: "list", learning: "string", learning_candidates: "list",
};

/* config.load_repo_config: the command lists come from the repo's files only
   (config._merge_commands: the local file's list replaces the shared one, an
   empty list clears it, and only a local {before, after} wraps the shared
   list); every other key from local, else shared, else the person's
   settings, else the default. */
const REPO_ONLY_LISTS = ["setup", "teardown", "copy", "checks", "add_dirs", "worker_extra_read_dirs", "protected_paths"];

export function mergeCommands(shared: unknown, local: unknown): string[] {
  const base = Array.isArray(shared) ? shared.map(String) : [];
  if (Array.isArray(local)) return local.map(String);
  if (local && typeof local === "object") {
    const wrap = local as { before?: unknown; after?: unknown };
    const list = (v: unknown) => (Array.isArray(v) ? v.map(String) : []);
    return [...list(wrap.before), ...base, ...list(wrap.after)];
  }
  return base;
}

/* routes_read.get_config's `overrides`: the keys the repo's own files set (config.setting_source). */
function configOverrides(files: { repo: Record<string, unknown>; local: Record<string, unknown> }): Record<string, "local" | "repo"> {
  const out: Record<string, "local" | "repo"> = {};
  for (const key of Object.keys(REPO_CONFIG_TYPES)) {
    if (key in files.local) out[key] = "local";
    else if (key in files.repo) out[key] = "repo";
  }
  return out;
}

function effectiveConfig(files: { user: Record<string, unknown>; repo: Record<string, unknown>; local: Record<string, unknown> }): Record<string, unknown> {
  const out: Record<string, unknown> = {};
  for (const key of REPO_ONLY_LISTS) out[key] = mergeCommands(files.repo[key], files.local[key]);
  for (const key of Object.keys(REPO_CONFIG_TYPES)) {
    if (REPO_ONLY_LISTS.includes(key)) continue;
    for (const source of [files.local, files.repo, files.user]) {
      if (key in source) {
        out[key] = source[key];
        break;
      }
    }
  }
  // config.load_repo_config: rules are the union of every scope's, not the nearest one's.
  out.rules = [...new Set([files.user, files.repo, files.local].flatMap((f) => (Array.isArray(f.rules) ? f.rules.map(String) : [])))];
  return out;
}

/* routes_actions._fits: a value fits when it is null, or of its default's type. */
function fits(value: unknown, type: string): boolean {
  if (value === null || type === "any") return true;
  switch (type) {
    case "string":
      return typeof value === "string";
    case "number":
      return typeof value === "number";
    case "boolean":
      return typeof value === "boolean";
    case "list":
      return Array.isArray(value);
    default:
      return typeof value === "object" && !Array.isArray(value);
  }
}

/* permissions.rule_id, shortened the same way (8 characters), without the hash. */
const ruleId = (kind: string, matchType: string, match: string, decision: string) =>
  `${kind}-${matchType}-${match}-${decision}`.replace(/[^a-z0-9]+/gi, "").slice(0, 8).padEnd(8, "0");

const describeRule = (r: PermissionRule) => `${r.kind} ${r.match_type} '${r.match}'`;

export type RoutingProfile = Omit<RoutingProfileDTO, "excluded" | "allowed" | "refusal" | "provider_name">;

/* An org's policy as team_policy.Access and managed_models hold it: what the
   org allows (null: anything), what it locks, and whether it could be read
   at all (`error`: it applies but can't be, so nothing may change). */
export interface RoutingPolicyData {
  org_id: string;
  allowed_providers?: string[] | null;
  allowed_models?: string[] | null;
  allowed_profiles?: string[] | null;
  deny_personal_keys?: boolean;
  /* Providers whose routes the org manages (managed_models: only an admin changes them). */
  managed_routes?: string[];
  error?: string | null;
}

/* team_policy.CLI_NAMES. */
export const CLI_NAMES: Record<string, string> = { claude: "Claude Code", codex: "Codex", antigravity: "Google Antigravity", opencode: "OpenCode" };

/* An action terminal the daemon opened (terminal.open_action), by id. */
/* The providers brindle can install, and what each maker's official
   installer prints and where it puts the CLI here. */
export const INSTALLABLE = ["claude", "codex", "opencode", "antigravity"] as const;
export const INSTALLERS: Record<string, { version: string; path: string; lines: string[] }> = {
  claude: {
    version: "2.1.47",
    path: "/home/u/.local/bin/claude",
    lines: ["Setting up Claude Code...", "Downloading Claude Code 2.1.47 (darwin-arm64)", "Verifying checksum", "Installing to /home/u/.local/bin/claude", "✔ Claude Code successfully installed!"],
  },
  codex: { version: "0.48.0", path: "/opt/homebrew/bin/codex", lines: ["==> Fetching codex", "==> Downloading codex-0.48.0.arm64_sequoia.bottle.tar.gz", "==> Pouring codex-0.48.0", "🍺  /opt/homebrew/Cellar/codex/0.48.0: 4 files"] },
  opencode: { version: "1.2.8", path: "/home/u/.opencode/bin/opencode", lines: ["Installing opencode version: 1.2.8", "Downloading opencode-darwin-arm64.zip", "Successfully installed opencode to /home/u/.opencode/bin"] },
  antigravity: { version: "1.3.0", path: "/home/u/.local/bin/agy", lines: ["Downloading Antigravity 1.3.0", "Installing to /home/u/.local/bin/agy", "Antigravity installed."] },
};

/* One row of GET /providers/installed: none found unless `fields` says so. */
export function providerRow(provider: string, fields: Partial<ProviderInstalled> = {}): ProviderInstalled {
  const row: ProviderInstalled = { provider, name: CLI_NAMES[provider] ?? provider, state: fields.path ? "installed" : "missing", path: null, version: null, signed_in: null, ...fields };
  return { ...row, installs: row.path ? [{ path: row.path, version: row.version }] : [] };
}

/* What a first launch finds: no CLI, or the person's own (`found`, by provider). */
export function freshProviders(found: Record<string, { path: string; version: string; signed_in?: boolean }> = {}): ProviderInstalled[] {
  return INSTALLABLE.map((p) => (found[p] ? providerRow(p, { path: found[p].path, version: found[p].version, signed_in: found[p].signed_in ?? true }) : providerRow(p)));
}

/* An action terminal's window: its id, kind and command, its pane (`target`
   on the daemon's own tmux server, ACTION_SERVER), and whether its command still runs. */
export interface ActionWindow {
  id: string;
  kind: string;
  command: string[];
  target: string;
  alive: boolean;
}

/* The tmux server the daemon's action terminals run on (tmux.current_server). */
export const ACTION_SERVER = "brindle";

/* picker._login_command, keystore / providers.brindle_invocation and the upgrade. */
function actionCommand(kind: string, name: string): string[] {
  if (kind === "login") return name === "antigravity" ? ["agy"] : name === "opencode" ? ["opencode", "auth", "login"] : [name, name === "codex" ? "login" : "auth", ...(name === "claude" ? ["login"] : [])];
  if (kind === "key") return ["brindle", "keys", "set", name];
  return ["uv", "tool", "upgrade", "brindle"];
}

/* keystore.check_name: a key agents may be given; brindle's own token never. */
const KEY_NAME = /^[A-Z][A-Z0-9_]{2,}$/;
const RESERVED_KEYS = new Set(["BRINDLE_TOKEN"]);
/* key_check: the keys checked with their provider when stored, and where to get each. */
const KEY_CHECKED = new Set(["ANTHROPIC_API_KEY", "OPENAI_API_KEY", "OPENROUTER_API_KEY", "GEMINI_API_KEY", "GOOGLE_API_KEY"]);
const KEY_PAGES: Record<string, string> = {
  ANTHROPIC_API_KEY: "https://console.anthropic.com/settings/keys",
  OPENAI_API_KEY: "https://platform.openai.com/api-keys",
  OPENROUTER_API_KEY: "https://openrouter.ai/keys",
  GEMINI_API_KEY: "https://aistudio.google.com/apikey",
};
/* keystore.provider_of. */
const KEY_PROVIDER: Record<string, string> = { ANTHROPIC_API_KEY: "claude", OPENAI_API_KEY: "codex", CODEX_API_KEY: "codex", GEMINI_API_KEY: "antigravity" };
/* The keys each provider reads (pane_auth.API_KEYS; OpenCode its model providers'). */
const FAKE_PROVIDER_KEYS: Record<string, string[]> = {
  claude: ["ANTHROPIC_API_KEY"],
  codex: ["OPENAI_API_KEY", "CODEX_API_KEY"],
  antigravity: ["GEMINI_API_KEY"],
  opencode: ["OPENROUTER_API_KEY", "ANTHROPIC_API_KEY", "OPENAI_API_KEY"],
};
/* connections.ROUTES: the clouds each provider can go through. */
const CLOUD_ROUTES: Record<string, string[]> = { claude: ["bedrock", "vertex", "foundry"], opencode: ["vertex", "azure"] };

/* picker.LOGIN_METHODS: the ways a CLI's sign-in can be asked for, by flag. */
const LOGIN_METHODS: Record<string, string[]> = { claude: ["claudeai", "console", "sso"], codex: ["device"] };
const LOGIN_FLAGS: Record<string, string> = { claudeai: "--claudeai", console: "--console", sso: "--sso", device: "--device-auth" };

export interface RoutingFile {
  routing?: Record<string, string[]>;
  reviewer?: string;
  exclude_providers?: string[];
  /* The kinds of work hosted learning never overrides (config routing_locked). */
  routing_locked?: string[];
  /* The supervisor's profile (the user file's `supervisor`; a known profile, validated). */
  supervisor?: string;
  /* The reviewer's and the supervisor's ordered fallbacks (a weight's are its `routing` list). */
  kind_fallbacks?: Record<string, string[]>;
  /* Ahead of the engine: each kind's effort and instructions. */
  kinds?: Record<string, KindExtras>;
  /* config agent_models: an agent's own ordered models for a size, over the shared table. */
  agent_models?: Record<string, Record<string, string[]>>;
}

/* config.WEIGHTS, DEFAULT_ROUTING and RepoConfig.reviewer. */
export const WEIGHTS = ["light", "medium", "heavy", "advanced"] as const;
/* config.ROUTING_KINDS. */
export const ROUTING_KINDS: readonly string[] = [...WEIGHTS, "reviewer", "supervisor"];
export const DEFAULT_ROUTING: Record<string, string[]> = {
  light: ["developer-light", "developer", "developer-codex", "developer-local"],
  medium: ["developer", "developer-codex", "developer-heavy"],
  heavy: ["developer-heavy", "developer-gemini", "developer", "developer-codex"],
  advanced: ["developer-fable", "developer-heavy", "developer-gemini"],
};
export const DEFAULT_REVIEWER = "reviewer";
/* providers.PROVIDERS. */
export const PROVIDERS = ["claude", "codex", "antigravity", "opencode", "native", "shell", "subagent"];
const ROUTING_SCOPES: RoutingScope[] = ["user", "local", "repo"];

/* A pane: a live one (its screen as tmux capture-pane prints it, the cursor
   as (column, row) from 0), or a dead one (its command exited and tmux kept
   it, remain-on-exit: its last screen, or nothing). */
export type Pane = { live: true; screen: string; cursor?: [number, number] } | { live: false; text: string | null };

/* What tmux draws under a dead pane's last screen (remain-on-exit-format). */
export const PANE_DEAD_LINE = "Pane is dead (status 0, Tue Oct 20 09:12:00 2026)";

/* Newlines as a terminal needs them. */
const asTerminal = (text: string) => text.replace(/\n$/, "").replaceAll("\n", "\r\n");

/* A pane as a tmux client draws it on attaching: the screen cleared, the
   pane's screen, then its cursor; a dead pane's last screen and tmux's line. */
// As a tmux client opens: the alternate screen first (the terminal takes that as tmux attached, and pastes then).
const drawn = (pane: Pane): string =>
  "\x1b[?1049h\x1b[H\x1b[2J" +
  (pane.live ? asTerminal(pane.screen) + (pane.cursor ? `\x1b[${pane.cursor[1] + 1};${pane.cursor[0] + 1}H` : "") : `${pane.text ? asTerminal(pane.text) + "\r\n" : ""}\r\n${PANE_DEAD_LINE}`);

/* A view the app's tmux client opened (PtyViews.open): where, on whose pane
   (an agent's or an action terminal's id; null when no pane is there), at
   what size, what the person typed into it, its resizes, how often the
   person came to it (focused or clicked), and whether it is closed. */
export interface FakeView {
  at: PtyViewTarget;
  pane: string | null;
  size: { cols: number; rows: number };
  handlers: PtyViewHandlers;
  written: string[];
  resizes: [number, number][];
  focuses: number;
  closed: boolean;
}

export interface Request {
  method: string;
  path: string;
  query: Record<string, string>;
  /* A POST's JSON body, as sent. */
  body?: unknown;
}

/* A session root in one of these is listed as paused (brindle/sessions.py paused). */
const PAUSED = new Set(["paused", "failed"]);

/* routes_actions.BUSY: an agent mid-turn may be writing the file an edit touches. */
const BUSY = new Set(["starting", "processing", "waiting"]);

/* The blob sha the fake answers for a file's content: stable, 40 hex characters,
   so a diff's `index` line in a fixture can name it (git's would be SHA-1). */
export function fakeBlob(content: string): string {
  let h = 5381;
  for (let i = 0; i < content.length; i++) h = ((h * 33) ^ content.charCodeAt(i)) >>> 0;
  return (h.toString(16).padStart(8, "0") + "b10b".repeat(8)).slice(0, 40);
}

/* What each inbox action answers in the engine (routes_actions.inbox_action). */
const INBOX_ACTIONS: Record<string, unknown> = {
  answer: { status: "delivered" },
  choose: { status: "chosen" },
  approve: { message: "plan approved" },
  reject: { message: "plan sent back" },
  accept: { message: "checks added" },
  decline: { message: "nothing was written" },
  review: { reviewer: "rev1", checks_running: false },
  merge: { job: "job1", kind: "merge" },
  read: { read: 1 },
  dismiss: { dismissed: true },
  "pr-not-now": { dismissed: true },
};

/* The workspace actions that run as jobs (routes_actions.py start_job). */
const JOB_ACTIONS = new Set(["merge", "sync", "pr"]);

const json = (body: unknown, status = 200) =>
  new Response(JSON.stringify(body), { status, headers: { "content-type": "application/json" } });

const MEDIA_GROUPS = {
  x: "X", bluesky: "Bluesky", linkedin: "LinkedIn pages", instagram: "Instagram", facebook: "Facebook pages",
  youtube: "YouTube", tiktok: "TikTok",
} as const;

/* The demo team's calendar: a picture post for five networks and a video for the other two. */
function demoCalendarPosts(): CalendarData["posts"] {
  const post = (id: string, date: string, time: string, title: string, text: string, platforms: (keyof typeof MEDIA_GROUPS)[], media: NonNullable<CalendarData["posts"][number]["media"]>): CalendarData["posts"][number] => ({
    id, date, title, summary: text, text, kind: "image", status: "scheduled", revision: 1, media,
    slots: platforms.map((platform) => ({ platform, time })),
    accountSlots: platforms.map((platform) => ({ accountId: MEDIA_ACCOUNTS.find((a) => a.platform === platform)!.id, dueAt: new Date(`${date}T${time}`).toISOString() })),
  });
  return [
    post("demo-blend", "2026-12-16", "09:00", "Winter Blend is back", "Winter Blend is back on Thursday. #WinterBlend",
      ["x", "bluesky", "linkedin", "instagram", "facebook"], [{ kind: "image", url: "https://fernhill.test/winter-blend.jpg", width: 1200, height: 630 }]),
    { ...post("demo-roast", "2026-12-17", "14:00", "Roasting the Winter Blend", "Winter Blend, fresh out of the roaster. #WinterBlend",
      ["youtube", "tiktok"], [{ kind: "video", url: "https://fernhill.test/roast.mp4", width: 1080, height: 1920, seconds: 34 }]), postTitle: "Roasting the Winter Blend" },
  ];
}
const error = (code: string, message: string, status: number) => json({ error: { code, message } }, status);

export class FakeSocket implements WebSocketLike {
  onopen: WebSocketLike["onopen"] = null;
  onmessage: WebSocketLike["onmessage"] = null;
  onclose: WebSocketLike["onclose"] = null;
  onerror: WebSocketLike["onerror"] = null;
  /* What the client sent, in order; frames[0] should be the token. */
  readonly frames: string[] = [];
  authed = false;
  closed = false;
  readonly url: URL;
  private readonly daemon: FakeDaemon;

  constructor(daemon: FakeDaemon, url: string) {
    this.daemon = daemon;
    this.url = new URL(url);
    queueMicrotask(() => {
      if (!this.closed) this.onopen?.({});
    });
  }

  get since(): number {
    return Number(this.url.searchParams.get("since") ?? "0");
  }

  get repo(): string | null {
    return this.url.searchParams.get("repo");
  }

  send(data: string): void {
    if (this.closed) return;
    this.frames.push(data);
    if (this.frames.length === 1) this.daemon.authenticate(this, data);
  }

  close(code = 1000): void {
    if (this.closed) return;
    this.closed = true;
    queueMicrotask(() => this.onclose?.({ code }));
  }

  deliver(message: StreamMessage): void {
    this.push(JSON.stringify(message));
  }

  /* The daemon closes the socket once the frames it has sent are delivered. */
  hangUp(code = 1000): void {
    queueMicrotask(() => this.close(code));
  }

  /* A frame as the daemon sends it: text, or binary (an ArrayBuffer, as a
     socket with binaryType "arraybuffer" receives it). */
  push(data: string | ArrayBuffer): void {
    if (this.closed) return;
    queueMicrotask(() => {
      if (!this.closed) this.onmessage?.({ data });
    });
  }
}

/* A client on WS /v1/visuals/{id}/live (DaemonClient.visualLive): the token as its first frame,
   then its update and awareness frames, which the daemon keeps and relays to the visual's other
   clients (FakeDaemon.joinLive, relayLive). */
export class FakeLiveSocket implements WebSocketLike {
  readonly writers = new Set<string>();
  /* The number this window was lent to write under (FakeDaemon.joinLive), as a decimal string. */
  peer: string | null = null;
  onopen: WebSocketLike["onopen"] = null;
  onmessage: WebSocketLike["onmessage"] = null;
  onclose: WebSocketLike["onclose"] = null;
  onerror: WebSocketLike["onerror"] = null;
  readonly frames: string[] = [];
  authed = false;
  closed = false;
  readonly visual: string;
  private readonly daemon: FakeDaemon;

  constructor(daemon: FakeDaemon, visual: string) {
    this.daemon = daemon;
    this.visual = visual;
    queueMicrotask(() => {
      if (!this.closed) this.onopen?.({});
    });
  }

  send(data: string): void {
    if (this.closed) return;
    this.frames.push(data);
    if (this.frames.length === 1) this.daemon.joinLive(this, data);
    else if (this.authed) this.daemon.relayLive(this, data);
  }

  close(code = 1000): void {
    if (this.closed) return;
    this.closed = true;
    queueMicrotask(() => this.onclose?.({ code }));
  }

  push(frame: object): void {
    if (this.closed) return;
    const text = JSON.stringify(frame);
    queueMicrotask(() => {
      if (!this.closed) this.onmessage?.({ data: text });
    });
  }
}

const TOOLS_MESSAGE = "git needs Apple's Command Line Developer Tools, which aren't installed. Install them with `xcode-select --install` (or `brew install git`), then try again.";

interface RecordedRequest {
  method: string;
  path: string;
  body: unknown;
}

interface RecordedExchange {
  request: RecordedRequest;
  reply: { status: number; body: unknown };
  /* What WS /v1/events pushes after this reply, before the next request. */
  events?: BusEvent[];
}

export interface ReplayOptions {
  /* A journey through the whole app: reads of routes the recording never reads are the fake's own; the reads
     recorded between two changes may come in any order (a page left underneath reads too); and a read repeated
     gets the same reply until the app changes something or advance() says the engine moved on. Anything else is
     still strict: every change in order, with its body. */
  app?: boolean;
  /* Where a replay had got before the page was reloaded, as onMove last gave it. */
  from?: ReplayPlace;
  onMove?(place: ReplayPlace): void;
}

/* The steps replayed, by their place in the recording and in the order they were, and how many of them were
   before the engine last moved on. */
export interface ReplayPlace {
  read: number[];
  since: number;
}

/* The app's own notes to the daemon, which no journey records. */
const HOUSEKEEPING = /^\/v1\/(?:active-ping|recovery)\/|^\/v1\/sessions\/attached$/;
const pathOf = (path: string): string => path.split("?")[0];
/* The sidebar footer's forecast read, made again whenever the app reads usage: a journey can't count these. */
const POLLED = /^\/v1\/routing\?repo=[^&]*&learned=0$/;

const scenarioFiles = Object.entries(import.meta.glob("../../../tests/fixtures/agents_routing/*/{routing,doctor}.json", { import: "default" }));
const recordings = Object.entries(import.meta.glob<RecordedExchange[]>("../../../tests/fixtures/agents_routing/transcripts/*.json", { import: "default" }));
/* The loader of the fixture at ``path``, found by comparing paths: a name is never read as a property. */
function fixture<T>(files: [string, () => Promise<T>][], path: string): (() => Promise<T>) | undefined {
  return files.find(([file]) => file === path)?.[1];
}
const fixtureRoot = "../../../tests/fixtures/agents_routing/";

// Each field must narrow to its wire type (schema.ts). Unsupported mutation routes and fields fail closed.
type Check = (value: unknown) => boolean;
const isText: Check = (v) => typeof v === "string";
const isFlag: Check = (v) => typeof v === "boolean";
const isName: Check = (v) => typeof v === "string" && !!v.trim();
const isStrings: Check = (v) => Array.isArray(v) && v.every(isText);
const isRecord = (v: unknown): v is Record<string, unknown> => typeof v === "object" && v !== null && !Array.isArray(v);
const recordOf = (check: Check): Check => (v) => isRecord(v) && Object.values(v).every(check);
const nullable = (check: Check): Check => (v) => v === null || check(v);
const isScope: Check = (v) => v === "user" || v === "local" || v === "repo";
/* An object with no field beyond `fields`, each passing its check, and every `required` one. */
const shaped = <T>(fields: { [K in keyof T]-?: Check }, required: (keyof T & string)[] = []): Check => (v) =>
  isRecord(v) && required.every((key) => key in v)
  && Object.entries(v).every(([key, value]) => Object.hasOwn(fields, key) && (fields as Record<string, Check>)[key](value));

const isRule = shaped<RoutingRule>({ always: isText, if_busy: isText, then: isStrings, avoid: isStrings });
const isModelPick = shaped<{ model: string; fallbacks?: string[] }>({ model: isText, fallbacks: isStrings }, ["model"]);
const isOneOf = (...values: string[]): Check => (v) => values.includes(v as string);
const listOf = (check: Check): Check => (v) => Array.isArray(v) && v.every(check);
const isDefinition = shaped<AgentDefinition>(
  { name: isText, description: isText, role: isOneOf("developer", "reviewer"), instructions: isText, model: nullable(isText) },
  ["name", "description", "role", "instructions", "model"],
);
const isDisposition = shaped<DefinitionDisposition>(
  { field: isOneOf("description", "instructions"), category: isText, key: isName, choice: isOneOf("accept", "ignore", "edit") },
  ["field", "category", "key", "choice"],
);
const definitionBody = shaped<{ repo: string; definition: AgentDefinition }>({ repo: isName, definition: isDefinition }, ["repo", "definition"]);
const BODIES: [method: string, path: RegExp, body: Check][] = [
  ["POST", /^\/v1\/definitions\/preview$/, shaped<{ repo: string; text: string; update?: string }>({ repo: isName, text: isText, update: isName }, ["repo", "text"])],
  ["POST", /^\/v1\/definitions\/(?:export|suggestions)$/, definitionBody],
  ["PUT", /^\/v1\/definitions\/[^/]+$/, shaped<DefinitionSave>({
    repo: isName, definition: isDefinition, expected_version: nullable(isName), source: isOneOf("create", "edit", "import", "update"),
    rules: isStrings, accept_warning: isFlag, dispositions: listOf(isDisposition), restore: isName,
  }, ["repo", "definition", "expected_version", "source", "rules", "accept_warning", "dispositions"])],
  ["PUT", /^\/v1\/routing\/rules\/[^/]+$/, shaped<{ repo: string; scope?: string; rule: RoutingRule | null; base?: RoutingRule; restore?: string; undo?: boolean }>(
    { repo: isName, scope: isScope, rule: nullable(isRule), base: isRule, restore: isText, undo: isFlag }, ["repo", "rule"])],
  ["PUT", /^\/v1\/routing$/, shaped<RoutingPut>({
    repo: isName, scope: isScope, tiers: recordOf(isStrings), reviewer: isText, exclude_providers: isStrings,
    kinds: recordOf(isRecord), agents: recordOf(shaped<{ models: object }>({ models: recordOf(nullable(isModelPick)) }, ["models"])),
    base: recordOf(recordOf(nullable(isModelPick))), undo: isFlag, clear_orders: recordOf(Array.isArray),
  }, ["repo", "scope"])],
  ["POST", /^\/v1\/routing\/migration\/dismiss$/, shaped<{ dismissed: boolean }>({ dismissed: isFlag }, ["dismissed"])],
  ["PUT", /^\/v1\/agents\/doctor$/, shaped<AgentDoctorFindingDTO>({
    acknowledged: isFlag, agent: nullable(isText), alternatives: isStrings, fallback: recordOf(nullable(isText)),
    model: isText, reason: isText, sizes: isStrings,
  }, ["acknowledged", "agent", "alternatives", "fallback", "model", "reason", "sizes"])],
  ["PUT", /^\/v1\/sessions\/[^/]+\/token-saving$/, (v) =>
    isRecord(v) && Object.keys(v).length === 1 && (isFlag(v.manual) || isFlag(v.enabled))],
  ["POST", /^\/v1\/sessions\/[^/]+\/provider-switch$/, shaped<{ offer: string; accept?: boolean; always?: boolean; workers?: string }>(
    { offer: isName, accept: isFlag, always: isFlag, workers: isText }, ["offer"])],
  ["POST", /^\/v1\/sessions\/[^/]+\/(?:pause|continue)$/, shaped<object>({})],
];

function validRecordedBody({ method, path, body }: RecordedRequest): boolean {
  if (method === "GET" || method === "HEAD") return body === null;
  return BODIES.some(([m, route, check]) => m === method && route.test(pathOf(path)) && check(body));
}

// JSON objects have unordered keys. Array order (including the Avoid list) is significant.
function requestJson(request: RecordedRequest): string {
  return JSON.stringify(request, (_, value) => value && typeof value === "object" && !Array.isArray(value)
    ? Object.fromEntries(Object.keys(value).sort().map((key) => [key, value[key]])) : value);
}

export class FakeDaemon {
  private scenarioReplies = new Map<string, unknown>();
  private transcript?: RecordedExchange[];
  /* The whole recording and how it is replayed. */
  private recording: readonly RecordedExchange[] = [];
  private replaying: ReplayOptions = {};
  private replayed: RecordedExchange[] = [];
  /* Reads replayed before this many steps are out of date. */
  private since = 0;
  /* Every request the recording refused: the app may swallow the error, a journey must not. */
  readonly replayErrors: string[] = [];
  private migrationDismissed = false;
  /* Each session's token saving, by root agent id; unset: on, and nothing running low. */
  tokenSaving = new Map<string, { enabled: boolean; low: boolean }>();
  manualSaving: boolean | undefined = false; // undefined simulates a legacy daemon
  holdSaving?: Promise<void>;

  async loadScenario(name: string): Promise<void> {
    const replies = new Map<string, unknown>();
    for (const [route, file] of [["/v1/routing", "routing"], ["/v1/agents/doctor", "doctor"]]) {
      const load = fixture(scenarioFiles, fixtureRoot + name + "/" + file + ".json");
      if (!load) throw new Error(`Unknown routing scenario ${name}`);
      replies.set(route, await load());
    }
    this.scenarioReplies = replies;
    this.transcript = undefined;
  }

  async replayTranscript(recording: string | readonly RecordedExchange[], options: ReplayOptions = {}): Promise<void> {
    let steps = recording;
    if (typeof steps === "string") {
      const load = fixture(recordings, fixtureRoot + "transcripts/" + steps + ".json");
      if (!load) throw new Error(`Unknown transcript ${steps}`);
      steps = await load();
    }
    this.recording = steps;
    this.replaying = options;
    const { read, since } = options.from ?? { read: [], since: 0 };
    this.since = since;
    this.replayed = read.map((i) => steps[i]);
    this.transcript = steps.filter((step, i) => !read.includes(i) && !this.isPolled(step.request));
  }

  assertReplayComplete(): void {
    if (this.transcript?.length) throw new Error(`Expected ${requestJson(this.transcript[0].request)}, actual: end of requests`);
  }

  /* The engine has moved on by itself (a sweep, a new usage reading, another account): the app's next reads
     are the recording's next ones, and the Inbox is told to look. */
  advance(): void {
    this.since = this.replayed.length;
    this.moved();
    this.publish("inbox.changed", {});
  }

  private moved(): void {
    this.replaying.onMove?.({ read: this.replayed.map((step) => this.recording.indexOf(step)), since: this.since });
  }

  /* Is this one of the app's requests a journey's recording says nothing about? */
  private outsideRecording({ method, path }: RecordedRequest): boolean {
    if (!this.replaying.app) return false;
    if (method !== "GET") return HOUSEKEEPING.test(path);
    return !this.recording.some((step) => pathOf(step.request.path) === pathOf(path));
  }

  private isPolled({ method, path }: RecordedRequest): boolean {
    return !!this.replaying.app && method === "GET" && POLLED.test(path);
  }

  /* A polled read's reply, however often it is asked: what the recording last had for it by where the replay
     has got to, else its first. */
  private polled(actual: RecordedRequest): RecordedExchange | undefined {
    if (!this.isPolled(actual)) return undefined;
    const reached = Math.max(-1, ...this.replayed.map((step) => this.recording.indexOf(step)));
    const same = this.recording.filter((step) => requestJson(step.request) === requestJson(actual));
    return [...same].reverse().find((step) => this.recording.indexOf(step) <= reached) ?? same[0];
  }

  /* A read the app already made, with nothing changed since: the same reply. */
  private reread(actual: RecordedRequest): RecordedExchange | undefined {
    if (!this.replaying.app || actual.method !== "GET") return undefined;
    for (let i = this.replayed.length - 1; i >= this.since; i--) {
      const step = this.replayed[i];
      if (step.request.method !== "GET") return undefined;
      if (requestJson(step.request) === requestJson(actual)) return step;
    }
    return undefined;
  }

  /* Where in what is left of the recording this request's reply is: next, or, for a journey's read, anywhere
     before the next change. -1 when it isn't. */
  private awaited(actual: RecordedRequest): number {
    const left = this.transcript!;
    const change = left.findIndex((step) => step.request.method !== "GET");
    const reach = this.replaying.app && actual.method === "GET" ? (change < 0 ? left.length : change) : 1;
    return left.slice(0, reach).findIndex((step) => requestJson(step.request) === requestJson(actual));
  }

  /* The recording may hold two of a read the app made once (the page and its drawer both ask for routing):
     before a change, those at the head that the app already has the very reply to are done. */
  private settle(): void {
    for (;;) {
      const next = this.transcript![0];
      const held = next && !next.events && this.reread(next.request);
      if (!held || JSON.stringify(held.reply) !== JSON.stringify(next.reply)) return;
      this.replayed.push(this.transcript!.shift()!);
    }
  }

  private replayStep(actual: RecordedRequest, raw: unknown): Response {
    if (actual.method !== "GET") this.settle();
    const again = this.polled(actual) ?? this.reread(actual);
    const at = again ? -1 : this.awaited(actual);
    const step = again ?? this.transcript![at];
    if (!step || !validRecordedBody(actual) || (actual.method === "GET" && raw !== null)) {
      const next = this.transcript![0];
      const message = `Expected ${next ? requestJson(next.request) : "end of transcript"}, actual: ${requestJson(actual)}`;
      this.replayErrors.push(message);
      throw new Error(message);
    }
    if (!again) {
      this.transcript!.splice(at, 1);
      this.replayed.push(step);
      this.moved();
      const events = step.events;
      if (events) {
        for (const event of events) this.applyRecorded(event);
        // Delivered after the reply, as the daemon's feed would be.
        setTimeout(() => this.pushRecorded(events));
      }
    }
    return step.reply.body === null && [204, 205, 304].includes(step.reply.status)
      ? new Response(null, { status: step.reply.status }) : json(step.reply.body, step.reply.status);
  }

  /* What a recorded event changed that the fake's own reads show: an agent's status, or a session's wait for quota. */
  private applyRecorded(event: BusEvent): void {
    const d = this.data;
    if (event.kind === "provider_switch.waiting") {
      const quota_wait = { reset: Number(event.payload.reset), stays: event.payload.stays === true };
      d.sessions = d.sessions.map((s) => (s.id === event.root_id ? { ...s, quota_wait } : s));
    }
    if (event.kind !== "agent.status") return;
    const status = event.payload.status as AgentDTO["status"];
    d.sessions = d.sessions.map((s) => (s.id === event.agent_id ? { ...s, status } : s));
    d.workspaces = d.workspaces.map((w) => ({ ...w, agents: w.agents?.map((a) => (a.id === event.agent_id ? { ...a, status } : a)) }));
  }

  private pushRecorded(events: BusEvent[]): void {
    for (const event of events) {
      this.nextId = Math.max(this.nextId, event.id + 1);
      this.events.push(event);
      for (const s of this.open) if (this.matches(s, event)) s.deliver(event);
    }
  }
  token = TOKEN;
  data: DaemonData;
  /* Whether a job's job.done reaches the bus (false: a missed event). */
  jobEvents = true;
  /* The engine's upgrade fails (a download that didn't come). */
  upgradeFails = false;
  /* Hold each upgrade until completeUpgrade(): uv still running. */
  deferUpgrade = false;
  private pendingUpgrades: Array<() => void> = [];
  /* Hold a session start between its status going out and its window being recorded (agents._launch's
     order: a snapshot then lists it "exited", with no window) until finishLaunch() answers the start. */
  holdLaunch = false;
  private pendingLaunch: (() => void) | null = null;
  finishLaunch(): void {
    const finish = this.pendingLaunch;
    this.pendingLaunch = null;
    finish?.();
  }
  /* The upgrade job running now (a second press gets it back), and every one started. */
  private upgrading: string | null = null;
  readonly upgrades: string[] = [];
  /* The Codex hook fix (POST /setup/codex-hook) fails: Codex isn't installed. */
  fixFails = false;
  /* Hold each fix until completeFixes(): still writing Codex's config. */
  deferFixes = false;
  private pendingFixes: Array<() => void> = [];
  /* The fix job running now (a second press gets it back), and every one started. */
  private fixing: string | null = null;
  readonly fixes: string[] = [];
  /* URL → how many of its next clones fail as git does without credentials for it. */
  cloneFails: Record<string, number> = {};
  /* GET/POST/DELETE /github/connection (engine branch feat/connect-github): the token "bad-token"
     is refused (github_token_invalid), "gh" needs github.gh_available, and the requests' routes are kept in order. */
  github: GithubConnection = { connected: false, login: null, route: null, storage: null, expires_at: null, needs_reconnect: false, gh_available: true };
  readonly githubRoutes: string[] = [];
  /* The device flow's code was entered on GitHub; how many flows were cancelled. */
  deviceApproved = false;
  deviceCancels = 0;
  /* While true, POST /github/connection waits for releaseGithub(). */
  holdGithub = false;
  releaseGithub: () => void = () => undefined;
  /* Clone URLs that fail as git does without credentials until GitHub is connected. */
  privateRepos: string[] = [];
  /* Folders POST /repos/open refuses: not a git repository. */
  notGitFolders: string[] = [];
  /* macOS without the Command Line Tools: open and clone fail with developer_tools_missing until the installer ran. */
  toolsMissing = false;
  gitIdentityMissing = new Set<string>();
  /* POST /developer-tools/install calls (only ever from a click). */
  toolsInstalls = 0;
  /* The clones started ({url, parent_dir}) and the folders opened, in order. */
  readonly clones: { url: string; parent_dir: string }[] = [];
  readonly opened: string[] = [];
  /* The practice repos POST /demo started a session in, in order, and the one a held start kept. */
  readonly demos: string[] = [];
  heldDemo: string | null = null;
  /* Provider → how many of its next installs fail (the installer exits 1 partway). */
  installFails: Record<string, number> = {};
  /* Hold each install partway until completeInstall(): the installer is still running. */
  deferInstall = false;
  private pendingInstalls: Array<() => void> = [];
  /* Provider → the install job running for it (a second press gets it back), and every install started. */
  private installing = new Map<string, string>();
  readonly installs: string[] = [];
  /* Every provider taken out of brindle (DELETE /providers/{p}), in order,
     and every copy picked to run ("<provider> <path>", POST .../use-mine). */
  readonly removedProviders: string[] = [];
  readonly pickedInstalls: string[] = [];
  /* How many GET /providers/installed fail (a 500) right after the next
     successful install: the CLI is in place, the look for it hiccups. */
  installDetectFails = 0;
  private failNextDetects = 0;
  /* The engine is dead (`die()`): every request is refused and every socket
     closes at once, until `revive()` brings it back as a new process. */
  dead = false;
  /* Hold PUT /permissions/preset until pendingPreset() is called. */
  holdPreset = false;
  pendingPreset: (() => void) | null = null;
  /* Hold a sign-in after its URL went out, until completeLogin(): the browser hasn't come back yet. */
  deferLogin = false;
  private pendingLogins: Array<{ job: string; finish(): void }> = [];
  /* The rules POST /permissions added (allow, deny, accept), by id. */
  readonly permissionRules: PermissionRule[] = [];
  /* The orgs POST /account/switch-org was asked for, in order. */
  readonly orgSwitches: string[] = [];
  /* The orgs POST /account/org-link was asked about, in order. */
  readonly orgLinkAsks: string[] = [];
  /* The views the app's tmux client opened on panes (ptyViews()), in order, and what tmux copied onto the app's clipboard. */
  readonly views: FakeView[] = [];
  readonly copied: string[] = [];
  /* What the app's clipboard holds: the last copied, or what a test put there, for a view's ⌘V. */
  clipboard = "";
  /* The profile photos PUT /profile/photo kept, in order. */
  readonly savedPhotos: string[] = [];
  /* Every PUT and DELETE /profile/photo that reached the engine, in order; with `holdPhoto` they wait for `releasePhoto()`. */
  readonly photoWrites: string[] = [];
  holdPhoto = false;
  releasePhoto: () => void = () => undefined;
  /* The action terminals opened so far (terminal.open_action), in order. */
  readonly actions: ActionWindow[] = [];
  /* What POST /terminals/{id}/input typed into them, in order. */
  readonly inputs: { terminal: string; text: string }[] = [];
  /* The shells POST /terminals/shell started, in order, and the terminals DELETE /terminals/{id} closed. */
  readonly shells: { terminal: string; cwd: string }[] = [];
  readonly closedTerminals: string[] = [];
  /* Panes on a real tmux server for the next shells to be (the e2e's, over its bridge); none: drawn here. */
  shellPanes: PtyViewTarget[] = [];
  /* The keys PUT /keys/{name} stored, in order (never their values). */
  readonly keysStored: string[] = [];
  /* Keys their provider refuses (key_check.evaluate REJECTED): a save is
     refused 422, a test reads rejected. */
  readonly rejectedKeys = new Set<string>();
  /* Keys set in the daemon's environment, for POST /keys/{name}/import (GET /config's `importable`). */
  readonly shellKeys = new Set<string>();
  /* The cloud sign-ins POST /providers/{p}/cloud-sign-in started, by provider; held until completeCloudSignIn(). */
  readonly cloudSignIns: string[] = [];
  private pendingCloudSignIns: Array<(result: string) => void> = [];
  /* Hold each PUT /keys/{name} (the provider's check of the key), and with holdConnections each
     PUT /providers/{p}/connection, until releaseKeys(): applied and answered then, in order. */
  holdKeys = false;
  holdConnections = false;
  private pendingKeys: Array<() => void> = [];
  releaseKeys(): void {
    for (const answer of this.pendingKeys.splice(0)) answer();
  }
  /* Codex is signed in to ChatGPT, which wins over its API key (blocked_by "codex_login") until POST /providers/codex/sign-out. */
  codexChatGPT = false;
  codexSignOuts = 0;
  /* The knowledge sources synced and removed, in order, and how many documents an index finds in a folder. */
  readonly kbSyncs: string[] = [];
  readonly kbRemovals: string[] = [];
  kbDocsPerFolder = 3;
  /* The edits PUT /workspaces/{id}/file committed, in order. */
  readonly edits: { workspace: string; path: string; content: string }[] = [];
  /* Visuals in sessions (GET /sessions/{root}/visuals); POST /visuals/{id}/dismiss clears the visual's
     Inbox card and tells the bus, and keeps the row (brindle.visuals.dismiss). */
  visualRows: import("../api/client").VisualDTO[] = [];
  /* Visuals kept from sessions (GET /kept-visuals). */
  keptVisualRows: import("../api/client").KeptVisualDTO[] = [];
  keptVisualPages: Record<string, (Omit<import("../api/client").KeptVisualVersion, "saved"> & { html: string | null })[]> = {};
  readonly visualDismissals: { id: string; rev: number }[] = [];
  /* The permission requests POST /inbox/{id}/permission answered, in order. */
  readonly permissionAnswers: { agent: string; request: string; choice: string }[] = [];
  /* The edits PUT / DELETE /sessions/{root}/file committed (content null: deleted), in order. */
  readonly sessionEdits: { root: string; path: string; content: string | null }[] = [];
  /* The PRs POST /sessions/{root}/pr opened, in order, with their URLs. */
  readonly prs: { root: string; title?: string; body?: string; draft?: boolean; url: string }[] = [];
  /* The sessions POST /sessions/{root}/pr/push pushed to their PR, in order. */
  readonly prPushes: string[] = [];
  events: BusEvent[] = [];
  readonly requests: Request[] = [];
  /* The session roots POST /recovery/prioritize was asked to bring back first. */
  readonly prioritized: string[] = [];
  /* The session roots POST /recovery/viewed said were on screen, in order. */
  readonly viewed: string[] = [];
  /* The sessions GET /sessions/{root}/view read alone, in order. */
  readonly sessionViews: string[] = [];
  readonly sockets: FakeSocket[] = [];
  /* Each visual's live text (seedLive), and the clients on it. */
  /* Each plan's versions' frozen text, by number (planVersionRoute). */
  private readonly frozenVersions = new Map<string, Map<number, Plan>>();
  // A plan's version gate while a draft (which has none) is open on it.
  private readonly draftGates = new Map<string, Plan["gate"]>();
  private readonly live = new Map<string, { doc: LoroDoc; presence: Map<string, EphemeralStore>; state: LiveDocState; writers: Set<string>; nextVersion: number; canFreeze: boolean; review?: { plan: Plan; gate: Plan["gate"]; me: string } }>();
  readonly liveSockets: FakeLiveSocket[] = [];
  /* Numbers lent to live windows (joinLive), and writers whose changes were refused for not
     being under the number their window was lent. holdLivePeers: none free until lendLivePeers. */
  private nextLivePeer = 2n ** 60n;
  readonly liveRefused: string[] = [];
  /* How many times a window asked for the frozen version again (after its person signed off). */
  liveRefreshes = 0;
  /* Library doc id → the plan (visual id) it was shared from on this machine. */
  readonly libraryPlans = new Map<string, string>();
  holdLivePeers = false;

  lendLivePeers(): void {
    this.holdLivePeers = false;
    for (const s of this.liveSockets) {
      if (!s.authed || s.closed || s.peer !== null) continue;
      s.peer = String(this.nextLivePeer++);
      s.push({ peer: s.peer });
    }
  }
  private nextId = 1;
  private mutationId = 1;
  private nextSession = 1;
  private nextJob = 1;

  constructor(data: Partial<DaemonData> = {}) {
    this.data = {
      meta: {
        engine_version: "0.5.0",
        api_version: "1.0",
        pid: 4242,
        db_path: "/home/u/.brindle/brindle.db",
        tmux: true,
        airgap: false,
      },
      repos: [],
      sessions: [],
      workspaces: [],
      inbox: [],
      goal: null,
      decisions: [],
      profiles: [],
      // Signed in: the app needs a brindle account (App's sign-in gate); a test of the gate or the sign-in sets { signed_in: false }.
      account: { signed_in: true, name: "sam@example.com", plan: "free" },
      terminals: {},
      closed: [],
      turns: {},
      rewindFails: null,
      profilesByRepo: {},
      diffs: {},
      files: {},
      preflight: {},
      providers: freshProviders({ claude: { path: "/home/u/.local/bin/claude", version: "2.1.47" } }),
      connections: {},
      cloudOptions: {
        aws_profiles: [
          { name: "default", sso: false, region: "us-west-2" },
          { name: "work-sso", sso: true, region: "us-east-1" },
        ],
        gcloud: { adc: true, project: "my-project", region: "us-central1" },
        azure: null,
        regions: { bedrock: ["us-east-1", "us-west-2", "eu-central-1"], vertex: ["global", "us-central1", "europe-west1"] },
      },
      routingProfiles: [],
      routingConfig: { user: {}, repo: {}, local: {} },
      routingByRepo: {},
      routingPolicy: null,
      learned: {},
      rulePacks: [],
      actionScreens: {},
      kbSources: [],
      kbHits: [],
      profileDetails: {},
      orgs: {},
      orgLinks: {},
      config: { user: {}, repo: {}, local: {}, keys: [] },
      userSettings: { claude_permission_mode: "default", opencode_permission_mode: "ask" },
      debug: { staff: false, enabled: false },
      debugLog: [],
      doctor: [],
      cost: { days: 30, total: { dollars: 0, tokens: 0, unknown: 0, free: 0 }, by_model: {} },
      costEntitled: false,
      usage: { providers: ["claude", "codex", "antigravity", "native"].map((provider) => ({ provider, known: false, limited: false, limited_until: null, updated_at: null, windows: [] })), near: [] },
      accountAfterLogin: { signed_in: true, name: "sam@example.com", plan: "pro" },
      loginUrl: "https://getbrindle.io/api/v1/authorize?client_id=brindle-cli&state=s1",
      sessionReview: {},
      sessionFiles: {},
      sessionBase: {},
      sessionTokens: {},
      policy: { preset: "autonomous", unmatched: "allow", rules: FAKE_PRESETS.autonomous.rules(), saved: [], prompts: {} },
      asks: [],
      ...data,
    };
  }

  /* brindle judges the session ready for a PR (session_review.ReadinessWatch):
     its review reads ready, its goal's phase ready_for_pr (pr_open when the
     review carries brindle's own PR), and session.pr_ready goes on the bus. */
  readyForPr(root: string, review: Partial<SessionReviewData> = {}): void {
    const session = this.data.sessions.find((s) => s.id === root);
    const was = this.data.sessionReview[root];
    const defaults: SessionReviewData = { ready: false, reasons: [], branch: "dev/feature", base: "main", diff: "" };
    this.data.sessionReview[root] = { ...defaults, ...was, ...review, ready: true, reasons: [] };
    const pr = this.data.sessionReview[root].pr;
    this.setGoalPhase(root, pr ? "pr_open" : "ready_for_pr", pr?.url);
    this.publish("session.pr_ready", { root_id: root, agent_id: root, repo_root: session ? this.repoOf(session) : null, workspace_id: session?.workspace_id ?? null });
  }

  /* The session's goal moves along its lifecycle (the engine's goal_phase, branch feat/goal-lifecycle). */
  setGoalPhase(root: string, phase: string, prUrl?: string | null): void {
    const goal = this.data.goal;
    if (goal?.root_id !== root) return;
    this.data.goal = { ...goal, goal_phase: phase, pr_url: prUrl ?? goal.pr_url ?? null };
  }

  /* The session reaches its goal (engine branch feat/keep-finished-goal): the goal is kept, its title and
     every milestone, all passed, with goal_phase done, until a new goal replaces it. */
  completeGoal(root: string): void {
    const goal = this.data.goal;
    if (goal?.root_id !== root) return;
    const at = Date.now() / 1000;
    this.data.goal = {
      ...goal,
      state: "done",
      goal_phase: "done",
      milestones: goal.milestones?.map((m) => ({ ...m, status: "passed", state: "passed", state_why: null, phase: "done", checked_at: m.checked_at ?? at })),
    };
    this.publish("autopilot.done", { root_id: root, agent_id: root, payload: {} });
  }

  /* GET /sessions/{root}/pr/readiness, /diff, /tree, /pr/draft, /file (routes_read). */
  private sessionReviewRead(root: string, what: string, query: Record<string, string>): Response {
    const d = this.data;
    const session = d.sessions.find((s) => s.id === root);
    if (!session) return error("not_found", `no session ${root}`, 404);
    const workspace = d.workspaces.find((ws) => ws.id === session.workspace_id);
    const review = d.sessionReview[root] ?? { ready: false, reasons: ["autopilot isn't on for this session, so there is no goal to judge it by"], branch: workspace?.branch ?? "", base: workspace?.base_branch ?? "main", diff: "" };
    if (what === "pr/readiness") return json({ root_id: root, ready: review.ready, reasons: review.reasons, pr: review.pr ?? null });
    if (what === "file") {
      const content = d.sessionFiles[root]?.[query.path ?? ""];
      if (!query.path) return error("invalid", "path is required", 400);
      if (content === undefined) return error("not_found", `no file ${query.path} in the session's checkout`, 404);
      return json({ path: query.path, content, base: fakeBlob(content) });
    }
    // Its chat alone, in its workspace's row as the snapshot has it (view.session_entry).
    if (what === "view") {
      const ws = d.workspaces.find((w) => w.agents?.some((a) => a.id === root));
      if (!ws) return error("not_found", "the session has no checkout", 404);
      this.sessionViews.push(root);
      return json({ ...ws, agents: ws.agents?.filter((a) => a.id === root), ...(query.tokens ? { session_tokens: d.sessionTokens[root] } : {}) });
    }
    // The checkout's files as `git ls-files` lists them: sessionFiles' paths, sorted.
    if (what === "tree") return json({ root_id: root, branch: review.branch, files: Object.keys(d.sessionFiles[root] ?? {}).sort() });
    if (what === "diff") {
      // From the base and the checkout as they stand, when the base is known: the diff follows every edit.
      const base = d.sessionBase[root];
      const current = d.sessionFiles[root] ?? {};
      const patch = base ? [...new Set([...Object.keys(base), ...Object.keys(current)])].sort().map((p) => unifiedDiff(p, base[p] ?? null, current[p] ?? null)).join("") : review.diff;
      const files = parseDiff(patch).files.map((f) => ({
        path: f.path,
        old_path: f.oldPath,
        status: f.status === "added" ? "A" : f.status === "deleted" ? "D" : f.status === "renamed" ? "R" : "M",
        binary: f.binary,
        authors: ["supervisor"],
        hunks: hunksOf(f).map((h) => ({ header: h.header, old_start: 0, old_lines: 0, new_start: h.newStart, new_lines: h.newCount, text: f.lines.slice(h.start, h.end).join("\n"), authors: ["supervisor"] })),
      }));
      return json({ root_id: root, branch: review.branch, base: review.base, base_sha: "b".repeat(40), head: `h${this.nextId}`.padEnd(40, "0"), files, workers: [] });
    }
    if (what === "pr/draft") {
      const goal = d.goal?.root_id === root ? d.goal : null;
      const titles = goal?.milestones?.map((m) => `- ${m.title}`) ?? [];
      const parts = [goal?.detail?.trim(), titles.length ? `Milestones, each verified by its check:\n${titles.join("\n")}` : ""].filter(Boolean);
      return json({ title: (goal?.goal ?? session.goal ?? "Changes").split("\n")[0], body: parts.join("\n\n"), base: review.base, branch: review.branch });
    }
    return error("not_found", `no route /sessions/${root}/${what}`, 404);
  }

  /* PUT / DELETE /sessions/{root}/file (routes_actions._edit_session): the
     person's edit committed on the session branch; refused while the
     supervisor is mid-turn (409 busy) or when the file moved on (409 stale);
     a PUT with no base creates the file. */
  private editSessionFile(root: string, body: Record<string, unknown>, remove: boolean): Response {
    const d = this.data;
    if (!d.sessions.some((s) => s.id === root)) return error("not_found", `no session ${root}`, 404);
    const path = body.path;
    if (typeof path !== "string" || !path) return error("invalid", "path is required", 400);
    if (path.startsWith("/") || path.split("/").some((p) => p === ".." || p.toLowerCase() === ".git")) return error("invalid", `'${path}' isn't a path inside the checkout`, 400);
    const supervisor = d.workspaces.flatMap((w) => w.agents ?? []).find((a) => a.id === root);
    if (supervisor && BUSY.has(supervisor.status)) return error("busy", `the supervisor ${root} is working; edit once it has stopped`, 409);
    const files = (d.sessionFiles[root] ??= {});
    const base = typeof body.base === "string" ? body.base.trim().toLowerCase() : null;
    if (remove || path in files) {
      if (base === null) return error("invalid", "base is required", 400);
      if (!(path in files)) return error("not_found", `no file ${path} in the session's checkout`, 404);
      if (base.length < 7 || !fakeBlob(files[path]).startsWith(base)) return error("stale", `${path} has changed since it was shown; reload it`, 409);
    }
    let blob: string | null = null;
    if (remove) delete files[path];
    else {
      if (typeof body.content !== "string") return error("invalid", "content is required", 400);
      files[path] = body.content;
      blob = fakeBlob(body.content);
    }
    this.sessionEdits.push({ root, path, content: remove ? null : (body.content as string) });
    const commit = `c${this.nextId++}`.padEnd(40, "0");
    this.publish("session.edited", { root_id: root, agent_id: root, payload: { path, commit, deleted: remove } });
    return json({ root_id: root, path, commit, blob });
  }

  /* Finish the sign-ins held by deferLogin: the browser came back and the tokens are stored. */
  completeLogin(): void {
    for (const run of this.pendingLogins.splice(0)) run.finish();
  }

  /* An action terminal's command exits (with `screen` as its last words): its
     viewers' sockets close as the pane dies; the next press starts afresh. */
  exitAction(id: string, screen?: string): void {
    const action = this.actions.find((a) => a.id === id);
    if (!action) return;
    action.alive = false;
    const pane = this.data.terminals[id];
    this.data.terminals[id] = { live: false, text: screen ?? (pane?.live ? pane.screen : null) };
    // tmux keeps the pane (remain-on-exit): its views see the last words, then tmux's line.
    this.print(id, `${screen ? asTerminal(screen) : ""}\r\n${PANE_DEAD_LINE}`);
  }

  /* terminal.open_action: the command in a window of the daemon's own tmux
     session, found again while it still runs; its ActionTerminalDTO says
     where its pane is, for the app's tmux client to attach to. */
  private openAction(kind: string, name: string, method?: string): Response {
    const key = kind === "upgrade" ? "upgrade" : `${kind} ${name}`;
    const running = this.actions.find((a) => a.kind === key && a.alive);
    if (running) return json({ terminal: running.id, started: false, target: running.target, server: ACTION_SERVER });
    const n = this.nextId++;
    const id = `t-${n.toString(16).padStart(16, "0")}`;
    const target = `%${n}`;
    const command = [...actionCommand(kind, name), ...(method ? [LOGIN_FLAGS[method] ?? `--${method}`] : [])];
    this.actions.push({ id, kind: key, command, target, alive: true });
    const screen = this.data.actionScreens[key] ?? `$ ${command.join(" ")}\n`;
    this.data.terminals[id] = { live: true, screen, cursor: [0, screen.split("\n").length - 1] };
    return json({ terminal: id, started: true, target, server: ACTION_SERVER });
  }

  /* routes_actions.shell_terminal: the person's login shell in `cwd` (a
     repo's root or one of its worktrees), a new window each call; its pane
     the next of `shellPanes` where a real tmux server holds them (the e2e's,
     a zsh too). It names the shell, as the app expects the engine to. */
  private openShell(body: Record<string, unknown>): Response {
    const cwd = body.cwd;
    if (typeof cwd !== "string" || !cwd) return error("invalid", "cwd is required", 400);
    const allowed = new Set([...this.data.repos.map((r) => r.repo_root), ...this.data.workspaces.map((w) => w.path)]);
    if (!allowed.has(cwd)) return error("invalid", `${cwd} isn't an attached repo or one of its worktrees`, 400);
    const n = this.nextId++;
    const id = `t-${n.toString(16).padStart(16, "0")}`;
    const real = this.shellPanes.shift();
    const target = real?.target ?? `%${n}`;
    this.actions.push({ id, kind: "shell", command: ["zsh", "-l"], target, alive: true });
    this.shells.push({ terminal: id, cwd });
    const screen = `${cwd} % `;
    this.data.terminals[id] = { live: true, screen, cursor: [screen.length, 0] };
    return json({ terminal: id, started: true, target, server: real ? real.server : ACTION_SERVER, shell: "zsh" });
  }

  /* routes_actions.close_terminal: the command ended and its window gone. */
  private closeTerminal(id: string): Response {
    const action = this.actions.find((a) => a.id === id && a.alive);
    if (!action) return error("not_found", `no terminal ${id}`, 404);
    action.alive = false;
    delete this.data.terminals[id];
    this.closedTerminals.push(id);
    this.windowGone(id);
    return json({ terminal: id, closed: true });
  }

  /* routes_actions.terminal_input: one printable line, typed into a running action terminal. */
  private terminalInput(id: string, body: Record<string, unknown>): Response {
    const text = body.text;
    if (typeof text !== "string" || !text || text.length > 4096 || /[\x00-\x1f\x7f]/.test(text)) return error("invalid", "text must be one line of printable characters", 400);
    const action = this.actions.find((a) => a.id === id && a.alive);
    if (!action) return error("not_found", `no running terminal ${id}`, 404);
    this.inputs.push({ terminal: id, text });
    // tmux echoes the line into the pane, as the CLI's own prompt would.
    this.print(id, `${text}${body.submit === false ? "" : "\r\n"}`);
    return json({ terminal: id, sent: true });
  }

  /* routes_actions.put_key: stored as `brindle keys set` stores it; the value never comes back. */
  private putKey(name: string, body: Record<string, unknown>): Response {
    const value = body.value;
    if (typeof value !== "string" || !value.trim()) return error("invalid", "value must be a non-empty string", 400);
    if (!KEY_NAME.test(name) || RESERVED_KEYS.has(name)) return error("invalid", `${name} isn't a key agents can be given`, 400);
    if (this.data.routingPolicy?.deny_personal_keys) return error("forbidden", `org ${this.data.routingPolicy.org_id} doesn't allow personal API keys`, 403);
    // keys_cmds.store: checked with its provider first; a key it refuses isn't stored.
    if (this.rejectedKeys.has(name)) return error("not_stored", `${name} not stored: the provider rejected this key (401 unauthorized); check that you copied all of it`, 422);
    const last4 = value.trim().slice(-4);
    const keys = this.data.config.keys;
    const at = keys.findIndex((k) => k.name === name);
    const stored: KeyInfo = { ...keys[at], name, set: true, last4, status: KEY_CHECKED.has(name) ? "verified" : "unchecked", checked_at: Date.now() / 1000 };
    if (at >= 0) keys[at] = stored;
    else keys.push(stored);
    this.keysStored.push(name);
    return json({ name, last4, set: true });
  }

  /* routes_read.get_config's keys: each with its provider, check and key page, importable while only the shell has it. */
  private keyInfos(): KeyInfo[] {
    const keys = [...this.data.config.keys];
    for (const name of this.shellKeys) if (!keys.some((k) => k.name === name)) keys.push({ name, set: false, last4: "" });
    return keys.map((k) => ({ provider: KEY_PROVIDER[k.name] ?? null, key_page: KEY_PAGES[k.name] ?? null, status: k.set ? (k.status ?? "unchecked") : null, ...k, importable: !k.set && this.shellKeys.has(k.name) }));
  }

  /* routes_actions.delete_key: `brindle keys unset NAME`. */
  private deleteKey(name: string): Response {
    const keys = this.data.config.keys;
    const at = keys.findIndex((k) => k.name === name);
    if (at >= 0) keys[at] = { name, set: false, last4: "" };
    return json({ name, set: false });
  }

  /* routes_actions.retest_key: the stored key checked with its provider again. */
  private testKey(name: string): Response {
    const k = this.data.config.keys.find((x) => x.name === name && x.set);
    if (!k) return error("not_found", `no ${name} is stored`, 404);
    k.status = this.rejectedKeys.has(name) ? "rejected" : "verified";
    k.checked_at = Date.now() / 1000;
    return json({ name, status: k.status, checked_at: k.checked_at });
  }

  /* routes_actions.import_key: the daemon's environment value, stored as a save would. */
  private importKey(name: string, body: Record<string, unknown>): Response {
    if (!this.shellKeys.has(name)) return error("invalid", `${name} isn't set in the daemon's environment`, 400);
    const stored = this.putKey(name, { ...body, value: `sk-from-shell-${name.slice(0, 4)}` });
    if (stored.ok) this.shellKeys.delete(name);
    return stored;
  }

  /* routes_read.provider_connection (connections.view, with feat/connection-readiness's
     ready, blocked_by and stopped_agents). Readiness follows the row, the keys and the
     login unless a test sets `ready` itself. */
  private connectionDto(provider: string): ProviderConnection {
    const c = this.data.connections[provider] ?? {};
    const method = c.method ?? "auto";
    const row = this.data.providers.find((r) => r.provider === provider);
    const stored = (FAKE_PROVIDER_KEYS[provider] ?? []).some((n) => this.data.config.keys.some((k) => k.name === n && k.set));
    const blocked = provider === "codex" && method === "api_key" && this.codexChatGPT;
    const not = (reason: string, action: ConnectionReady["action"]): ConnectionReady => ({ ok: false, reason, action });
    const ready: ConnectionReady =
      c.ready ??
      (!row || row.state !== "installed" || !row.path
        ? not(`${CLI_NAMES[provider] ?? provider} isn't installed`, "install")
        : method === "api_key"
          ? !stored
            ? not("no API key is stored", "set_key")
            : blocked
              ? not("Codex's ChatGPT login is used instead of the API key", "sign_out")
              : { ok: true, reason: null, action: null }
          : method === "cloud"
            ? c.login?.valid
              ? { ok: true, reason: null, action: null }
              : not("the cloud login has expired", "renew")
            : row.signed_in === true || (method === "auto" && stored)
              ? { ok: true, reason: null, action: null }
              : not("not signed in", "sign_in"));
    return { provider, method: "auto", choice: null, cloud: null, settings: {}, login: null, managed: null, stopped_agents: [], ...c, clouds: CLOUD_ROUTES[provider] ?? [], ready, blocked_by: blocked ? "codex_login" : null };
  }

  private connectionOf(provider: string): Response {
    if (!(INSTALLABLE as readonly string[]).includes(provider)) return error("invalid", `provider must be one of ${INSTALLABLE.join(", ")}`, 400);
    return json(this.connectionDto(provider));
  }

  /* POST /providers/codex/sign-out (feat/connection-readiness): Codex's ChatGPT login signed out, a job; job.done's result is the connection after. */
  private codexSignOut(): Response {
    const job = `job${this.nextJob++}`;
    this.codexSignOuts++;
    setTimeout(() => {
      this.codexChatGPT = false;
      this.publish("job.done", { payload: { job, job_kind: "provider.sign_out", provider: "codex", result: this.connectionDto("codex") } });
    }, 0);
    return json({ job, kind: "provider.sign_out" }, 202);
  }

  /* routes_actions.put_provider_connection (connections.choose): the method, and for cloud a route the provider has and its settings. */
  private putConnection(provider: string, body: Record<string, unknown>): Response {
    if (!(INSTALLABLE as readonly string[]).includes(provider)) return error("invalid", `provider must be one of ${INSTALLABLE.join(", ")}`, 400);
    const method = String(body.method ?? "");
    if (!["auto", "sign_in", "api_key", "cloud"].includes(method)) return error("invalid", "method must be one of auto, sign_in, api_key, cloud", 400);
    const managed = this.data.connections[provider]?.managed;
    if (managed) return error("forbidden", managed, 403);
    if (method === "cloud") {
      const routes = CLOUD_ROUTES[provider] ?? [];
      if (!routes.includes(String(body.cloud))) return error("invalid", routes.length ? `${provider} clouds: ${routes.join(", ")}` : `${provider} can't connect through a cloud in brindle yet`, 400);
      const settings = (body.settings ?? {}) as Record<string, string>;
      const choice = { method, cloud: String(body.cloud), settings };
      this.data.connections[provider] = { ...this.data.connections[provider], method, choice, cloud: choice.cloud, settings, login: { valid: false, expired: false } };
    } else {
      if (body.cloud != null || body.settings != null) return error("invalid", "cloud and settings go with method cloud", 400);
      const kept = { stopped_agents: this.data.connections[provider]?.stopped_agents ?? [] };
      this.data.connections[provider] = method === "auto" ? kept : { ...kept, method, choice: { method, settings: {} }, cloud: null, settings: {}, login: null };
    }
    return this.connectionOf(provider);
  }

  /* routes_actions.provider_cloud_sign_in: the saved route's cloud login, a job; held until completeCloudSignIn(). */
  private cloudSignIn(provider: string): Response {
    const c = this.data.connections[provider];
    if (c?.method !== "cloud" || !c.cloud) return error("invalid", `${provider} doesn't connect through a cloud: choose one first`, 400);
    const job = `job${this.nextJob++}`;
    this.cloudSignIns.push(provider);
    setTimeout(() => {
      this.publish("job.progress", { payload: { job, text: "https://device.sso.us-east-1.amazonaws.com/?user_code=ABCD-EFGH" } });
      this.pendingCloudSignIns.push((result) => {
        if (result === "signed in") this.data.connections[provider] = { ...c, login: { valid: true, expired: false, expires_at: Date.now() / 1000 + 8 * 3600 } };
        this.publish("job.done", { payload: { job, job_kind: "provider.cloud_sign_in", provider, result: { provider, cloud: c.cloud, result, exit_code: result === "signed in" ? 0 : 1 } } });
      });
    }, 0);
    return json({ job, kind: "provider.cloud_sign_in" }, 202);
  }

  /* The browser comes back from the cloud sign-ins started so far: how each went. */
  completeCloudSignIn(result = "signed in"): void {
    for (const finish of this.pendingCloudSignIns.splice(0)) finish(result);
  }

  /* Finish the upgrades held by deferUpgrade: the command prints its last lines and exits. */
  completeUpgrade(): void {
    for (const run of this.pendingUpgrades.splice(0)) run();
  }

  /* routes_actions.upgrade_engine: the upgrade on the engine itself, no
     terminal, a job (202 {job, kind}): job.progress (stage "upgrading") as
     uv starts, then job.done and the engine reads as the new version, or,
     with `upgradeFails`, job.failed with uv's last lines in the error's
     `tail`. A press while one runs gets that job back. */
  private upgradeEngine(): Response {
    if (this.upgrading) return json({ job: this.upgrading, kind: "engine.upgrade" }, 202);
    const job = `job${this.nextJob++}`;
    this.upgrading = job;
    this.upgrades.push(job);
    // The stage goes out as uv starts, right after the ack; the end once it has run (held by deferUpgrade).
    setTimeout(() => this.publish("job.progress", { payload: { job, stage: "upgrading" } }), 0);
    const run = () => {
      this.upgrading = null;
      if (this.upgradeFails) {
        this.publish("job.failed", {
          payload: { job, job_kind: "engine.upgrade", error: { code: "upgrade_failed", message: "uv tool upgrade brindle exited 1", tail: ["Resolved 24 packages in 412ms", "error: Failed to download brindle==0.5.1: network unreachable"] } },
        });
      } else {
        this.data.meta = { ...this.data.meta, engine_version: "0.5.1" };
        this.publish("job.done", { payload: { job, job_kind: "engine.upgrade", result: { upgraded: true } } });
      }
    };
    if (this.deferUpgrade) this.pendingUpgrades.push(run);
    else setTimeout(run, 0);
    return json({ job, kind: "engine.upgrade" }, 202);
  }

  /* Finish the installs held by deferInstall: the rest of the download, the check, the unpack. */
  completeInstall(): void {
    for (const run of this.pendingInstalls.splice(0)) run();
  }

  /* The provider's own sign-in finished in the browser: its row reads signed
     in, and its login terminal (POST /providers/{p}/login) exits. */
  signInProvider(provider: string): void {
    this.data.providers = this.data.providers.map((r) => (r.provider === provider ? { ...r, signed_in: true } : r));
    for (const a of this.actions.filter((x) => x.kind === `login ${provider}` && x.alive)) this.exitAction(a.id, "Login successful.");
  }

  /* routes_actions.install_provider: the maker's official installer run
     as-is, a job (provider.install), one per provider. Each line it prints
     is a job.progress {line}; then job.done with the CLI as detected after
     (where the installer put it, not signed in yet). With installFails the
     installer exits 1 partway: job.failed (install_failed) with its last
     line, the row as it was. */
  private installProvider(provider: string): Response {
    if (!(INSTALLABLE as readonly string[]).includes(provider)) return error("invalid", `provider must be one of ${INSTALLABLE.join(", ")}`, 400);
    const running = this.installing.get(provider);
    if (running) return json({ job: running, kind: "provider.install" }, 202);
    const job = `job${this.nextJob++}`;
    this.installing.set(provider, job);
    this.installs.push(provider);
    const { version, path, lines } = INSTALLERS[provider];
    // As routes_actions.install_provider publishes it: each line the installer prints as the progress `text`.
    const say = (text: string) => this.publish("job.progress", { payload: { job, provider, text } });
    const half = Math.ceil(lines.length / 2);
    const finish = () => {
      this.installing.delete(provider);
      if ((this.installFails[provider] ?? 0) > 0) {
        this.installFails[provider]--;
        say("curl: (56) Recv failure: Connection reset by peer");
        this.publish("job.failed", {
          payload: { job, job_kind: "provider.install", provider, error: { code: "install_failed", message: `${CLI_NAMES[provider]}'s installer exited 1: curl: (56) Recv failure: Connection reset by peer` } },
        });
        return;
      }
      lines.slice(half).forEach(say);
      // An install turns the provider back on; a CLI that was off keeps its sign-in, a fresh one has none yet.
      this.data.providers = this.data.providers.map((r) =>
        r.provider === provider ? { ...r, state: "installed", path, version, signed_in: r.state === "off" ? r.signed_in : false, installs: [{ path, version }] } : r,
      );
      if (this.installDetectFails > 0) this.failNextDetects = this.installDetectFails;
      this.publish("job.done", { payload: { job, job_kind: "provider.install", provider, result: this.data.providers.find((r) => r.provider === provider) } });
    };
    setTimeout(() => {
      lines.slice(0, half).forEach(say);
      if (this.deferInstall) this.pendingInstalls.push(finish);
      else finish();
    }, 0);
    return json({ job, kind: "provider.install" }, 202);
  }

  /* routes_actions.turn_off_provider (DELETE /providers/{p}): brindle stops
     using the CLI and never uninstalls it. Answers the provider as GET
     /providers/installed now shows it: state "off", the copy still found. */
  private removeProvider(provider: string): Response {
    if (!(INSTALLABLE as readonly string[]).includes(provider)) return error("invalid", `provider must be one of ${INSTALLABLE.join(", ")}`, 400);
    this.removedProviders.push(provider);
    this.data.providers = this.data.providers.map((r) => (r.provider === provider ? { ...r, state: "off" } : r));
    return json(this.data.providers.find((r) => r.provider === provider));
  }

  /* routes_actions.provider_logout (POST /providers/{p}/logout): brindle's own
     copy of Claude Code or Codex signed out; answers the provider, not signed in. */
  private signOutProvider(provider: string): Response {
    if (provider !== "claude" && provider !== "codex") return error("invalid", "sign out is offered for claude, codex", 400);
    this.data.providers = this.data.providers.map((r) => (r.provider === provider ? { ...r, signed_in: false } : r));
    return json(this.data.providers.find((r) => r.provider === provider));
  }

  /* routes_actions.use_provider_install (POST /providers/{p}/use-mine
     {path}): runs that copy, one of those found, and turns the provider back on. */
  private pickProviderInstall(provider: string, body: Record<string, unknown>): Response {
    if (!(INSTALLABLE as readonly string[]).includes(provider)) return error("invalid", `provider must be one of ${INSTALLABLE.join(", ")}`, 400);
    const row = this.data.providers.find((r) => r.provider === provider);
    const copy = row?.installs?.find((i) => i.path === body.path);
    if (!row || !copy) return error("not_found", `${String(body.path)} isn't an install of ${CLI_NAMES[provider] ?? provider} brindle finds`, 404);
    this.pickedInstalls.push(`${provider} ${copy.path}`);
    this.data.providers = this.data.providers.map((r) => (r.provider === provider ? { ...r, state: "installed", path: copy.path, version: copy.version, selected: true } : r));
    return json(this.data.providers.find((r) => r.provider === provider));
  }

  /* POST /repos/clone (engine branch feat/repo-clone-route): `git clone`
     into parent_dir, a job (repo.clone); git's lines as job.progress {line},
     then job.done {path} and the clone is one of the repos. With cloneFails,
     git's auth failure: job.failed with git's own message. */
  private cloneRepo(body: Record<string, unknown>): Response {
    const { url, parent_dir: parent } = body;
    if (typeof url !== "string" || !url.trim()) return error("invalid", "url is required", 400);
    if (typeof parent !== "string" || !parent.trim()) return error("invalid", "parent_dir is required", 400);
    const job = `job${this.nextJob++}`;
    this.clones.push({ url, parent_dir: parent });
    const name = url.replace(/\/+$/, "").replace(/\.git$/, "").split(/[/:]/).at(-1) ?? "repo";
    const path = `${parent.replace(/\/+$/, "")}/${name}`;
    const say = (line: string) => this.publish("job.progress", { payload: { job, line } });
    setTimeout(() => {
      say(`Cloning into '${name}'...`);
      if (this.toolsMissing) {
        this.publish("job.failed", { payload: { job, job_kind: "repo.clone", error: { code: "developer_tools_missing", message: TOOLS_MESSAGE } } });
        return;
      }
      const denied = this.privateRepos.includes(url) && !this.github.connected;
      if (denied || (this.cloneFails[url] ?? 0) > 0) {
        if (!denied) this.cloneFails[url]--;
        const message = `remote: Repository not found.\nfatal: Authentication failed for '${url}/'`;
        this.publish("job.failed", { payload: { job, job_kind: "repo.clone", error: { code: "clone_failed", message } } });
        return;
      }
      say("remote: Enumerating objects: 1204, done.");
      say("Receiving objects: 100% (1204/1204), 2.31 MiB | 8.10 MiB/s, done.");
      say("Resolving deltas: 100% (611/611), done.");
      if (!this.data.repos.some((r) => r.repo_root === path)) this.data.repos = [...this.data.repos, { repo_root: path, name }];
      this.publish("job.done", { payload: { job, job_kind: "repo.clone", result: { path, name } } });
    }, 0);
    return json({ job, kind: "repo.clone" }, 202);
  }

  private githubConnection(method: string, body: Record<string, unknown>): Response {
    if (method === "POST") {
      this.githubRoutes.push(String(body.route));
      /* The device flow: a code, then polls that wait until deviceApproved. */
      if (body.route === "device") {
        if (!body.device_code) return json({ ...this.github, device: { user_code: "WDJB-MJHT", device_code: "dev-code", interval: 0.01, expires_in: 900 } });
        if (body.cancel) {
          this.deviceCancels++;
          return json(this.github);
        }
        if (!this.deviceApproved) return json({ ...this.github, device: { interval: 0.01 } });
        this.github = { ...this.github, connected: true, login: "sam", route: "device", storage: "keychain", expires_at: null, needs_reconnect: false, install_url: "https://github.com/apps/x/installations/new" };
      } else if (body.route === "gh") {
        if (!this.github.gh_available) return error("github_gh_unavailable", "The GitHub CLI isn't installed or signed in.", 409);
        this.github = { ...this.github, connected: true, login: "sam", route: "gh", storage: null, expires_at: null, needs_reconnect: false };
      } else if (body.route === "token" && typeof body.token === "string") {
        if (body.token === "bad-token") return error("github_token_invalid", "GitHub didn't accept that token.", 400);
        this.github = { ...this.github, connected: true, login: "sam", route: "token", storage: "keychain", expires_at: "2027-01-31", needs_reconnect: false };
      } else return error("invalid", "route must be gh or token", 400);
    } else if (method === "DELETE") {
      this.github = { ...this.github, connected: false, login: null, route: null, storage: null, expires_at: null, needs_reconnect: false };
    }
    return json(this.github);
  }

  /* POST /repos/open: a folder as a repo brindle works in; refused (409) when it isn't a git repository. */
  /* routes_actions.start_demo: `brindle demo`'s practice repo (a new one under ~/.brindle/demo/
     each time) and a session started there as POST /sessions starts one, with the repo's root;
     refused in air-gap mode. A launch its preflight holds keeps its repo (named in the 409), and
     the next start launches there; DELETE /demo removes it. */
  private async startDemo(): Promise<Response> {
    if (this.data.meta.airgap) return error("airgap", "The demo runs hosted agents, and air-gap mode is on on this Mac.", 403);
    const name = `textkit-${this.demos.length + 1}`;
    const root = `/home/u/.brindle/demo/${name}`;
    if (this.heldDemo !== root) this.data.repos = [...this.data.repos, { repo_root: root, name, demo: true }];
    const started = await this.write("/sessions", { repo: root });
    if (!started.ok) {
      this.heldDemo = root;
      return json({ ...((await started.json()) as object), repo: root }, started.status);
    }
    this.heldDemo = null;
    this.demos.push(root);
    return json({ ...((await started.json()) as object), repo: root });
  }

  /* routes_actions.cancel_demo: the practice repo a held start kept goes. */
  private cancelDemo(): Response {
    const removed = this.heldDemo ? [this.heldDemo] : [];
    this.data.repos = this.data.repos.filter((r) => !removed.includes(r.repo_root));
    this.heldDemo = null;
    return json({ removed });
  }

  private openRepo(body: Record<string, unknown>): Response {
    const path = typeof body.path === "string" ? body.path.replace(/\/+$/, "") : "";
    if (!path) return error("invalid", "path is required", 400);
    if (this.toolsMissing) return error("developer_tools_missing", TOOLS_MESSAGE, 409);
    if (this.notGitFolders.includes(path) && !body.init) return error("not_a_repo", `${path} is not a git repository`, 409);
    this.opened.push(path);
    const repo = this.data.repos.find((r) => r.repo_root === path) ?? { repo_root: path, name: path.split("/").at(-1) ?? path };
    if (!this.data.repos.includes(repo)) this.data.repos = [...this.data.repos, repo];
    return json(repo);
  }

  /* Finish the fixes held by deferFixes: Codex's config is written (or refused). */
  completeFixes(): void {
    for (const run of this.pendingFixes.splice(0)) run();
  }

  /* routes_actions.setup_codex_hook: Codex trusts brindle's permission hook
     again, a job (202 {job, kind}); job.done with {trusted: true} once its
     config is written and the inbox's setup item is gone, or, with
     `fixFails`, job.failed with why (codex_hook_failed). A press while one
     runs gets that job back. */
  private fixCodexHook(): Response {
    if (this.fixing) return json({ job: this.fixing, kind: "setup.codex_hook" }, 202);
    const job = `job${this.nextJob++}`;
    this.fixing = job;
    this.fixes.push(job);
    const run = () => {
      this.fixing = null;
      if (this.fixFails) {
        this.publish("job.failed", {
          payload: { job, job_kind: "setup.codex_hook", error: { code: "codex_hook_failed", message: "couldn't trust brindle's Codex hook: codex isn't installed (no `codex` on PATH)" } },
        });
      } else {
        this.data.inbox = this.data.inbox.filter((i) => !(i.kind === "setup" && i.fix === "codex_hook_trust"));
        this.publish("job.done", { payload: { job, job_kind: "setup.codex_hook", result: { trusted: true } } });
      }
    };
    if (this.deferFixes) this.pendingFixes.push(run);
    else setTimeout(run, 0);
    return json({ job, kind: "setup.codex_hook" }, 202);
  }

  /* The engine dies (a crash, not an idle exit): every open socket drops
     (1006), and until `revive()` nothing answers: a request is refused, a
     new socket closes at once with 1006, as the shell reports a daemon it
     can't reach. The webview is expected to keep reconnecting on its own
     (store/sync.ts EventStream's backoff) and to catch up once it is back. */
  die(): void {
    this.dead = true;
    this.drop(1006);
  }

  /* The engine is back, as the shell restarts it: a new process (a new pid
     in its meta), the same token (the shell carries it), the same bus. */
  revive(): void {
    this.dead = false;
    this.data.meta = { ...this.data.meta, pid: this.data.meta.pid + 1 };
  }

  /* GET /providers/{p}/preflight: what the CLI still needs, as the engine's
     branch answers it; a provider with nothing listed is ready. */
  private preflightOf(provider: string) {
    const items = this.data.preflight[provider] ?? [];
    return { provider, ok: items.every((i) => i.done), items };
  }

  /* A launch of `provider` refused while its preflight has an open item. */
  private preflightRefusal(provider: string): Response | null {
    const got = this.preflightOf(provider);
    if (got.ok) return null;
    return json({ error: { code: "preflight", message: `${provider} needs setting up before brindle can launch it` }, preflight: got }, 409);
  }

  /* service/inbox.answer_permission (engine branch desktop/permission-items):
     the person's answer to the request the item showed, refused (409) for
     any other request, a changed one, or a choice the item doesn't offer
     (one only its terminal can answer). Answered, the item goes, the agent
     goes back to work, and permission.answered reaches the bus. */
  private answerPermission(id: string, body: Record<string, unknown>): Response {
    const d = this.data;
    if (typeof body.request !== "string") return error("invalid", "request is required", 400);
    if (typeof body.choice !== "string") return error("invalid", "choice is required", 400);
    if (!["allow_once", "allow_always", "deny"].includes(body.choice)) return error("invalid", "choice must be one of allow_once, allow_always, deny", 400);
    const item = d.inbox.find((i) => i.kind === "permission" && i.agent_id === id);
    if (!item) return error("not_found", `no agent ${id}`, 404);
    const p = item.permission;
    if (!p || p.request_id !== body.request || (p.digest ?? null) !== (body.digest ?? null)) {
      return error("conflict", `${id} isn't waiting on that request, as shown, any more: fetch the inbox again`, 409);
    }
    const offered = (p.choices ?? []).find((c) => c.choice === body.choice);
    if (!offered) return error("conflict", `${id}'s request offers no ${body.choice} brindle can give: answer it in its terminal (${p.terminal ?? "not offered"})`, 409);
    this.permissionAnswers.push({ agent: id, request: p.request_id, choice: body.choice });
    d.inbox = d.inbox.filter((i) => i !== item);
    const status = body.choice === "deny" ? "idle" : "processing";
    // As db.set_status does: the new status is timed from now.
    d.workspaces = d.workspaces.map((ws) => ({ ...ws, agents: ws.agents?.map((a) => (a.id === id ? { ...a, status, status_since: Date.now() / 1000 } : a)) }));
    this.publish("permission.answered", { agent_id: id, workspace_id: item.workspace_id ?? null, payload: { request_id: p.request_id, choice: body.choice, via: p.via, cleared: true } });
    return json({ choice: body.choice, via: p.via, cleared: true, rule: body.choice === "allow_always" ? (offered.rule ?? null) : null });
  }

  /* routes_actions.edit_file (engine branch desktop/review-edit): the person's
     edit committed on the worker's branch, refused while an agent in the
     workspace is busy (409 busy) or when the file moved on (409 stale). */
  private editFile(id: string, body: Record<string, unknown>): Response {
    const ws = this.data.workspaces.find((w) => w.id === id);
    if (!ws) return error("not_found", `no workspace ${id}`, 404);
    if (!ws.base_branch) return error("invalid", "only a worker's workspace (its own branch and worktree) can be edited", 400);
    for (const key of ["path", "content", "base"]) if (typeof body[key] !== "string") return error("invalid", `${key} is required`, 400);
    const [path, content, base] = [body.path as string, body.content as string, (body.base as string).trim().toLowerCase()];
    if (path.startsWith("/") || path.split("/").some((p) => p === ".." || p.toLowerCase() === ".git")) return error("invalid", `'${path}' isn't a path inside the worktree`, 400);
    const busy = (ws.agents ?? []).filter((a) => BUSY.has(a.status)).map((a) => a.id);
    if (busy.length > 0) return error("busy", `${busy.join(", ")} is working in ${ws.id}; edit once it has stopped`, 409);
    const files = (this.data.files[id] ??= {});
    if (!(path in files)) return error("not_found", `no file ${path} in ${ws.id}`, 404);
    if (base.length < 7 || !fakeBlob(files[path]).startsWith(base)) return error("stale", `${path} has changed since the diff was shown; reload it`, 409);
    const changed = files[path] !== content;
    files[path] = content;
    this.edits.push({ workspace: id, path, content });
    const commit = changed ? `c${this.nextId++}`.padEnd(40, "0") : null;
    this.publish("workspace.edited", { workspace_id: id, payload: { path, commit } });
    return json({ workspace_id: id, path, commit, blob: fakeBlob(content), stat: this.data.diffs[id]?.stat ?? "" });
  }

  /* routes_actions.provider_login, set_key, upgrade_engine. */
  private action(path: string, body: Record<string, unknown>): Response | null {
    let m: RegExpMatchArray | null;
    if ((m = path.match(/^\/providers\/([^/]+)\/preflight\/([^/]+)$/))) {
      const items = this.data.preflight[m[1]] ?? [];
      const item = items.find((i) => i.id === m![2]);
      if (!item) return error("not_found", `no preflight item ${m[2]} for ${m[1]}`, 404);
      if (item.kind !== "trust" && item.kind !== "consent") return error("invalid", `${item.kind} is settled by the CLI itself, not here`, 400);
      item.done = body.accept === true;
      return json(this.preflightOf(m[1]));
    }
    if ((m = path.match(/^\/providers\/([^/]+)\/login$/))) {
      if (!(LOGIN_PROVIDERS as readonly string[]).includes(m[1])) return error("invalid", `provider must be one of ${LOGIN_PROVIDERS.join(", ")}`, 400);
      const methods = LOGIN_METHODS[m[1]] ?? [];
      if (body.method != null && !methods.includes(String(body.method))) return error("invalid", `${m[1]} sign-in methods: ${methods.join(", ") || "none"}`, 400);
      // restart: the login still running is ended (its window goes) and the CLI started afresh.
      if (body.restart === true) {
        for (const a of this.actions.filter((x) => x.kind === `login ${m![1]}` && x.alive)) {
          a.alive = false;
          delete this.data.terminals[a.id];
          this.windowGone(a.id);
        }
      }
      return this.openAction("login", m[1], typeof body.method === "string" ? body.method : undefined);
    }
    if ((m = path.match(/^\/providers\/([^/]+)\/install$/))) return this.installProvider(m[1]);
    if ((m = path.match(/^\/providers\/([^/]+)\/use-mine$/))) return this.pickProviderInstall(m[1], body);
    if ((m = path.match(/^\/providers\/([^/]+)\/logout$/))) return this.signOutProvider(m[1]);
    if ((m = path.match(/^\/providers\/([^/]+)\/cloud-sign-in$/))) return this.cloudSignIn(m[1]);
    if (path === "/providers/codex/sign-out") return this.codexSignOut();
    if ((m = path.match(/^\/keys\/([^/]+)\/test$/))) return this.testKey(m[1]);
    if ((m = path.match(/^\/keys\/([^/]+)\/import$/))) return this.importKey(m[1], body);
    if (path === "/repos/clone") return this.cloneRepo(body);
    if (path === "/repos/open") return this.openRepo(body);
    if (path === "/developer-tools/install") {
      this.toolsInstalls++;
      this.toolsMissing = false;
      return json({ started: true });
    }
    if (path === "/terminals/shell") return this.openShell(body);
    if ((m = path.match(/^\/terminals\/([^/]+)\/input$/))) return this.terminalInput(m[1], body);
    if ((m = path.match(/^\/keys\/([^/]+)\/set$/))) {
      const name = m[1];
      if (!KEY_NAME.test(name) || RESERVED_KEYS.has(name)) return error("invalid", `${name} isn't a key agents can be given`, 400);
      if (body.repo != null && typeof body.repo !== "string") return error("invalid", "repo has the wrong type", 400);
      return this.openAction("key", name);
    }
    if (path === "/engine/upgrade") return this.upgradeEngine();
    if (path === "/setup/codex-hook") return this.fixCodexHook();
    return null;
  }

  /* team_policy.Access.refusal: why this person may not run `cli`, or null. */
  private providerRefusal(cli: string): string | null {
    const policy = this.data.routingPolicy;
    if (!policy || policy.error) return null;
    if (policy.allowed_providers && !policy.allowed_providers.includes(cli)) {
      return `org ${policy.org_id} doesn't allow ${CLI_NAMES[cli] ?? cli}; it allows ${policy.allowed_providers.map((c) => CLI_NAMES[c] ?? c).join(", ")}`;
    }
    if (policy.managed_routes?.length && cli in CLI_NAMES && !policy.managed_routes.includes(cli)) {
      return `org ${policy.org_id} manages its agents' routes and gives ${CLI_NAMES[cli]} none`;
    }
    return null;
  }

  /* service/sessions.supervisor_problem: why a new supervisor chat can't run on
     `cli` here (the org's policy, turned off, or not installed / signed in), or null. */
  private supervisorProblem(cli: string): { kind: "policy" | "off" | "setup"; why: string } | null {
    const refused = this.data.routingPolicy?.error ?? this.providerRefusal(cli);
    if (refused) return { kind: "policy", why: refused };
    const row = this.data.providers.find((r) => r.provider === cli);
    if (row?.state === "off") return { kind: "off", why: `${CLI_NAMES[cli] ?? cli} is turned off in brindle` };
    if (row?.state !== "installed") return { kind: "setup", why: `${CLI_NAMES[cli] ?? cli} isn't installed` };
    if (row.signed_in === false) return { kind: "setup", why: `${CLI_NAMES[cli] ?? cli} isn't signed in` };
    return null;
  }

  /* GET /providers/usable (service/sessions.usable_providers): every CLI a new
     supervisor session in `repo` could run on, in the service's preference
     order: the routing's supervisor choice (then its fallbacks) whose profile
     the org allows and whose CLI is usable, the remembered pick, the
     supervisor profile's own CLI, Claude, then the rest. The choice and its
     fallbacks are each resolved local over repo over user on their own, as
     load_repo_config reads supervisor_profile and supervisor_fallbacks. */
  private usableProviders(repo: string): string[] {
    const files = this.routingFiles(repo);
    const precedence: RoutingScope[] = ["local", "repo", "user"];
    const primary = precedence.map((s) => files[s].supervisor).find((v) => v);
    const fallbacks = precedence.map((s) => files[s].kind_fallbacks?.supervisor).find((v) => v) ?? [];
    const byName = new Map(this.data.routingProfiles.map((p) => [p.name, p]));
    const choice = [...(primary ? [primary] : []), ...fallbacks]
      .map((name) => byName.get(name))
      .find((p) => p && !this.refusal(p) && !this.supervisorProblem(p.provider));
    const order = [choice?.provider, this.data.supervisorPick, byName.get("supervisor")?.provider, ...LOGIN_PROVIDERS];
    return [...new Set(order)].filter((p): p is string => !!p && (LOGIN_PROVIDERS as readonly string[]).includes(p) && !this.supervisorProblem(p));
  }

  /* POST /sessions' choice of CLI (service/sessions.supervisor_provider): the
     one asked for if usable, else the first usable one; a refusal otherwise,
     listing the usable ones, and with none usable nothing starts (a 409
     preflight naming what stops each CLI, policy and turned off included). */
  private supervisorRefusal(repo: string, asked: string | null): { provider: string } | Response {
    const usable = this.usableProviders(repo);
    const refuse = (code: string, message: string, status: number) => json({ error: { code, message, usable } }, status);
    const setup = (cli: string, why: string) =>
      json({ error: { code: "preflight", message: why }, preflight: { provider: cli, ok: false, items: [{ id: `${cli}.install`, kind: "signin", label: why, done: false }] }, usable }, 409);
    if (!asked) {
      if (usable.length) return { provider: usable[0] };
      const items = LOGIN_PROVIDERS.map((p) => ({ id: `${p}.unusable`, kind: "signin" as const, label: this.supervisorProblem(p)!.why, done: false }));
      return json({ error: { code: "preflight", message: "No CLI a supervisor runs on is usable here" }, preflight: { provider: "claude", ok: false, items }, usable }, 409);
    }
    const problem = this.supervisorProblem(asked);
    if (problem?.kind === "policy") return refuse("forbidden", `${CLI_NAMES[asked] ?? asked} isn't allowed by your organization's policy`, 403);
    if (problem?.kind === "off") return refuse("turned_off", problem.why, 409);
    if (problem) return setup(asked, problem.why);
    return { provider: asked };
  }

  /* service/routing.py RoutingPolicy.refusal: why a worker on `p` would be refused, or null. */
  private refusal(p: RoutingProfile): string | null {
    const policy = this.data.routingPolicy;
    if (!policy) return null;
    // An agent names no model: the policy judges the model it's joined to at launch.
    if (p.kind === "agent") return policy.error ?? null;
    if (policy.error) return policy.error;
    const cli = this.providerRefusal(p.provider);
    if (cli) return cli;
    if (policy.allowed_models && !(p.model && policy.allowed_models.includes(p.model))) {
      return `profile '${p.name}' runs ${p.model ?? "no declared model"}; org ${policy.org_id} allows only ${policy.allowed_models.join(", ") || "no models"}`;
    }
    if (policy.allowed_profiles && !policy.allowed_profiles.includes(p.name)) {
      return `org ${policy.org_id} allows only the profiles ${policy.allowed_profiles.join(", ") || "(none)"}, not '${p.name}'`;
    }
    return null;
  }

  /* RoutingPolicy.to_dto. */
  private policyDto(): RoutingPolicyDTO {
    const policy = this.data.routingPolicy;
    if (!policy) return { applies: false, editable: true, models: {}, locked: [] };
    if (policy.error) return { applies: true, org_id: policy.org_id, editable: false, reason: policy.error, models: {}, locked: [] };
    const models: Record<string, string[]> = Object.fromEntries((policy.allowed_models ?? []).map((m) => [m, []]));
    for (const p of this.data.routingProfiles) {
      if (!p.model || this.refusal(p)) continue;
      (models[p.model] ??= []).push(p.name);
    }
    const locked: RoutingLockDTO[] = [];
    for (const cli of Object.keys(CLI_NAMES)) {
      const why = this.providerRefusal(cli);
      if (why) locked.push({ kind: "provider", name: cli, reason: why });
    }
    for (const cli of policy.managed_routes ?? []) {
      locked.push({ kind: "route", name: cli, reason: `org ${policy.org_id} routes ${CLI_NAMES[cli] ?? cli} through its own gateway; only an org admin can change these routes` });
    }
    if (policy.deny_personal_keys) locked.push({ kind: "keys", name: "personal_api_keys", reason: `org ${policy.org_id} doesn't allow personal API keys` });
    return {
      applies: true,
      org_id: policy.org_id,
      editable: true,
      allowed_providers: policy.allowed_providers ?? null,
      allowed_models: policy.allowed_models ?? null,
      allowed_profiles: policy.allowed_profiles ?? null,
      deny_personal_keys: policy.deny_personal_keys ?? false,
      models,
      locked,
    };
  }

  /* routes_actions.patch_config: `values` into the user's file or the repo's local one. */
  private patchConfig(body: Record<string, unknown>): Response {
    const scope = body.scope ?? "user";
    if (scope !== "user" && scope !== "repo" && scope !== "shared") return error("invalid", "scope must be user, repo or shared", 400);
    if (scope !== "user" && typeof body.repo !== "string") return error("invalid", "repo is required", 400);
    const unset = Array.isArray(body.unset) ? (body.unset as string[]) : [];
    const values = body.values ?? (unset.length > 0 ? {} : null);
    if (values == null) return error("invalid", "values is required", 400);
    if (typeof values !== "object" || Array.isArray(values)) return error("invalid", "values has the wrong type", 400);
    const entries = Object.entries(values as Record<string, unknown>);
    const unknown = entries.map(([k]) => k).filter((k) => !(k in REPO_CONFIG_TYPES)).sort();
    if (unknown.length > 0) return error("invalid", `unknown setting(s): ${unknown.join(", ")}`, 400);
    for (const [key, value] of entries) {
      const type = REPO_CONFIG_TYPES[key];
      if (!fits(value, type)) return error("invalid", `${key} must be a ${type === "number" ? "int" : type === "boolean" ? "bool" : type === "string" ? "str" : type}`, 400);
    }
    // config.set_user / set_local store the value as given: a null is a stored null, not an unset.
    const file = scope === "user" ? this.data.config.user : scope === "shared" ? this.data.config.repo : this.data.config.local;
    for (const [key, value] of entries) file[key] = value;
    for (const key of unset) delete file[key];
    if (scope === "user" && "permission_policy" in (values as object)) {
      this.data.policy.policy_on = file.permission_policy === "on";
      this.data.policy.policy_source = "user";
    }
    return json({ updated: [...entries.map(([k]) => k), ...unset].sort(), path: scope === "user" ? "/home/u/.brindle/config.json" : `${String(body.repo)}/.brindle/${scope === "shared" ? "config.json" : "config.local.json"}` });
  }

  /* Engine branch desktop/kb-sources: a folder added to the repo's knowledge
     (POST /kb/sources?repo= {path, private?}), a job: the source is listed at
     once with nothing indexed, and job.done (job_kind "kb.add") once its
     documents are. A folder already added answers the same source. */
  private addKbSource(repo: string | undefined, body: Record<string, unknown>): Response {
    if (!repo) return error("invalid", "repo is required", 400);
    if (typeof body.path !== "string" || !body.path.trim()) return error("invalid", "path is required", 400);
    if (body.private !== undefined && typeof body.private !== "boolean") return error("invalid", "private has the wrong type", 400);
    const path = body.path.replace(/\/+$/, "");
    const job = `job${this.nextJob++}`;
    let source = this.data.kbSources.find((s) => s.kind === "folder" && s.scope === path);
    if (!source) {
      source = { id: `${this.nextId++}`.padStart(32, "a"), kind: "folder", scope: path, mode: "indexed", visibility: body.private ? "private" : "repo", added_at: Date.now() / 1000, quarantined: false };
      this.data.kbSources.push(source);
    }
    const id = source.id;
    setTimeout(() => {
      const s = this.data.kbSources.find((x) => x.id === id);
      if (s) s.docs = this.kbDocsPerFolder;
      if (this.jobEvents) this.publish("job.done", { payload: { job, job_kind: "kb.add", result: { source: id, indexed: this.kbDocsPerFolder } } });
    }, 0);
    return json({ job, kind: "kb.add" }, 202);
  }

  /* POST /kb/sources/{id}/sync?repo=: the source indexed again, a job. */
  private syncKbSource(repo: string | undefined, id: string): Response {
    if (!repo) return error("invalid", "repo is required", 400);
    const source = this.data.kbSources.find((s) => s.id === id);
    if (!source) return error("not_found", `no source ${id}`, 404);
    const job = `job${this.nextJob++}`;
    this.kbSyncs.push(id);
    setTimeout(() => {
      const s = this.data.kbSources.find((x) => x.id === id);
      if (s) s.docs = this.kbDocsPerFolder;
      if (this.jobEvents) this.publish("job.done", { payload: { job, job_kind: "kb.sync", result: { source: id, indexed: this.kbDocsPerFolder, unchanged: 0, tombstoned: 0 } } });
    }, 0);
    return json({ job, kind: "kb.sync" }, 202);
  }

  /* DELETE /kb/sources/{id}?repo=: the source and everything indexed from it are gone. */
  private removeKbSource(repo: string | undefined, id: string): Response {
    if (!repo) return error("invalid", "repo is required", 400);
    const at = this.data.kbSources.findIndex((s) => s.id === id);
    if (at < 0) return error("not_found", `no source ${id}`, 404);
    this.data.kbSources.splice(at, 1);
    this.kbRemovals.push(id);
    return json({ removed: id });
  }

  /* PATCH /user-settings (engine branch desktop/user-settings): the keys
     given, each a value the engine knows; the whole document comes back. */
  private patchUserSettings(body: Record<string, unknown>): Response {
    const mode = body.claude_permission_mode;
    if (mode !== undefined && mode !== "default" && mode !== "auto") return error("invalid", "claude_permission_mode must be default or auto", 400);
    const opencode = body.opencode_permission_mode;
    if (opencode !== undefined && opencode !== "ask" && opencode !== "auto" && opencode !== "autonomous") {
      return error("invalid", "opencode_permission_mode must be ask, auto or autonomous", 400);
    }
    const review = body.definition_review;
    if (review !== undefined && review !== "on" && review !== "off") return error("invalid", "definition_review must be on or off", 400);
    const retention = body.paused_session_retention;
    if (retention !== undefined && retention !== "7" && retention !== "30" && retention !== "forever") {
      return error("invalid", "invalid paused_session_retention", 400);
    }
    const unknown = Object.keys(body).filter((k) => !["claude_permission_mode", "opencode_permission_mode", "definition_review", "paused_session_retention"].includes(k));
    if (unknown.length > 0) return error("invalid", `unknown setting(s): ${unknown.sort().join(", ")}`, 400);
    if (review !== undefined) this.data.userSettings = { ...this.data.userSettings, definition_review: review };
    if (mode !== undefined) this.data.userSettings = { ...this.data.userSettings, claude_permission_mode: mode };
    if (opencode !== undefined) this.data.userSettings = { ...this.data.userSettings, opencode_permission_mode: opencode };
    if (retention !== undefined) this.data.userSettings = { ...this.data.userSettings, paused_session_retention: retention };
    return json(this.data.userSettings);
  }

  /* GET, PUT and DELETE /profile/photo (routes_profile): the kept photo as a data URL, or null. PUT refuses
     what is not a PNG, JPEG or WebP data URL, as the engine does; `savedPhotos` lists what PUT kept. */
  private profilePhotoRoute(method: string, body: { image?: unknown }): Response | Promise<Response> {
    if (method !== "GET") this.photoWrites.push(method);
    if (method !== "GET" && this.holdPhoto) return new Promise<Response>((resolve) => (this.releasePhoto = () => resolve(this.profilePhotoWrite(method, body))));
    return method === "GET" ? json({ photo: this.data.profilePhoto ?? null }) : this.profilePhotoWrite(method, body);
  }

  private profilePhotoWrite(method: string, body: { image?: unknown }): Response {
    if (method === "PUT") {
      const image = body.image;
      if (typeof image !== "string" || !/^data:image\/(png|jpeg|webp);base64,/.test(image)) return error("invalid", "the photo must be a PNG, JPEG or WebP image", 415);
      this.savedPhotos.push(image);
      this.data.profilePhoto = image;
    } else if (method === "DELETE") {
      this.data.profilePhoto = null;
    }
    return json({ photo: this.data.profilePhoto ?? null });
  }

  /* PUT /debug: staff only; `enabled` a boolean. */
  private putDebug(body: Record<string, unknown>): Response {
    if (!this.data.debug.staff) return error("forbidden", "debug logging is for brindle staff", 403);
    if (typeof body.enabled !== "boolean") return error("invalid", "enabled must be true or false", 400);
    this.data.debug = { ...this.data.debug, enabled: body.enabled };
    return json(this.data.debug);
  }

  /* routes_actions.record_decision: refused (409) while an accepted decision
     on the same topic covers the same paths, unless `supersedes` names it. */
  private recordDecision(body: Record<string, unknown>): Response {
    for (const key of ["repo", "topic", "decision"]) {
      if (body[key] == null) return error("invalid", `${key} is required`, 400);
      if (typeof body[key] !== "string") return error("invalid", `${key} has the wrong type`, 400);
    }
    const topic = String(body.topic);
    const paths = Array.isArray(body.paths) ? body.paths.map(String).filter(Boolean) : [];
    const supersedes = typeof body.supersedes === "string" ? body.supersedes : null;
    const old = supersedes ? this.data.decisions.find((d) => d.id.startsWith(supersedes)) : null;
    if (supersedes && !old) return error("invalid", `No decision ${supersedes} in this repo.`, 400);
    const overlaps = (a: string[], b: string[]) => a.length === 0 || b.length === 0 || a.some((x) => b.includes(x));
    const clash = this.data.decisions.find((d) => d.topic.toLowerCase() === topic.toLowerCase() && overlaps(d.scope, paths) && d !== old);
    if (clash) {
      return error("conflict", `an accepted decision on this topic already covers these paths (${clash.id.slice(0, 8)}); pass supersedes to replace it`, 409);
    }
    const made: DecisionDTO = {
      id: `d${this.nextId++}`.padEnd(32, "0"),
      repo_key: String(body.repo),
      topic,
      body: String(body.decision),
      rationale: typeof body.rationale === "string" ? body.rationale : "",
      scope: paths,
      status: "accepted",
      created_at: Date.now() / 1000,
    };
    this.data.decisions = [...this.data.decisions.filter((d) => d !== old), made];
    this.publish("decision.recorded", { payload: { decision_id: made.id, topic, supersedes: old?.id ?? null } });
    return json({ decision: { ...made, supersedes: old?.id ?? null }, told: [] });
  }

  /* routes_actions.change_permissions. */
  private changePermissions(body: Record<string, unknown>): Response {
    const op = body.op;
    if (op == null) return error("invalid", "op is required", 400);
    if (op === "allow" || op === "deny") {
      for (const key of ["kind", "match"]) if (typeof body[key] !== "string") return error("invalid", `${key} is required`, 400);
      const kind = String(body.kind);
      const matchType = typeof body.match_type === "string" ? body.match_type : "exact";
      if (!PERMISSION_KINDS.includes(kind)) return error("invalid", `kind must be one of ${PERMISSION_KINDS.join(", ")}`, 400);
      if (!MATCH_TYPES.includes(matchType)) return error("invalid", `match_type must be one of ${MATCH_TYPES.join(", ")}`, 400);
      const rule: PermissionRule = { id: ruleId(kind, matchType, String(body.match), op), kind, match: String(body.match), match_type: matchType, decision: op, source: "user" };
      if (!this.permissionRules.some((r) => r.id === rule.id)) this.permissionRules.push(rule);
      return json({ rule: rule.id, describe: `${op} ${describeRule(rule)}` });
    }
    if (op === "forget" || op === "accept") {
      const id = body.id;
      if (typeof id !== "string") return error("invalid", "id is required", 400);
      const at = this.permissionRules.findIndex((r) => r.id === id);
      if (at < 0) return error("not_found", `no rule or suggestion ${id} of yours`, 404);
      const [rule] = this.permissionRules.splice(at, 1);
      return json({ rule: id, describe: op === "forget" ? `forgot ${describeRule(rule)}` : `allow ${describeRule(rule)}` });
    }
    if (op === "reset") {
      this.permissionRules.splice(0);
      return json({ reset: true });
    }
    return error("invalid", "op must be allow, deny, forget, accept or reset", 400);
  }

  /* GET /permissions (service/permissions.policy_dto). */
  private policyDTO(): PermissionPolicyDTO {
    const p = this.data.policy;
    const now = Date.now() / 1000;
    return {
      policy_on: p.policy_on ?? true,
      policy_source: p.policy_source ?? "default",
      preset: p.preset,
      unmatched: p.unmatched,
      presets: Object.entries(FAKE_PRESETS).map(([name, x]) => ({ name, description: x.description, unmatched: x.unmatched, current: (p.policy_on ?? true) && name === p.preset })),
      rules: p.rules.map((r) => ({ ...r, prompts: p.prompts[r.id] ?? 0, expired: r.expires != null && r.expires <= now })),
      saved: p.saved.map((s) => ({ ...s, expired: s.expires != null && s.expires <= now })),
      prompt_counts: { ...p.prompts },
      groups: Object.entries(p.groups ?? {}).map(([name, g]) => ({ name, ...g })),
      org_controls: p.org_controls ?? [],
    };
  }

  /* permissions.make_rule over `base`, with the fields a body gives (routes_actions._rule_fields). */
  private ruleWith(base: PermissionRuleDTO, body: Record<string, unknown>): PermissionRuleDTO | string {
    const r: PermissionRuleDTO = { ...base };
    const fields = r as unknown as Record<string, unknown>;
    for (const key of ["kind", "match", "match_type", "decision", "label"]) if (typeof body[key] === "string") fields[key] = body[key];
    if ("limits" in body) r.limits = (body.limits as PermissionRuleDTO["limits"]) ?? null;
    if ("expires" in body) r.expires = (body.expires as number | null) ?? null;
    if ("minutes" in body) r.expires = typeof body.minutes === "number" && body.minutes ? Date.now() / 1000 + body.minutes * 60 : null;
    if (!PERMISSION_KINDS.includes(r.kind)) return `unknown kind '${r.kind}': one of ${PERMISSION_KINDS.join(", ")}`;
    if (!["allow", "deny", "ask"].includes(r.decision)) return "decision must be allow, deny or ask";
    if (!r.match) return "empty match";
    if (r.decision !== "ask") r.limits = null;
    if (r.limits?.life === "time" && !(Number(r.limits.minutes) > 0)) return "limits need a positive 'minutes' for life 'time'";
    r.describe = [...MATCH_TYPES, "push"].includes(r.match_type) ? `${r.kind} ${r.match_type} '${r.match}'` : r.match;
    return r;
  }

  /* permissions.update_saved_action's checks and _stamp over `base`. */
  private savedWith(base: SavedActionDTO, body: Record<string, unknown>): SavedActionDTO | string {
    const s: SavedActionDTO = { ...base };
    const fields = s as unknown as Record<string, unknown>;
    for (const key of ["kind", "pattern", "decision", "scope", "level", "life", "session", "repo", "note", "minutes", "request"]) if (key in body) fields[key] = body[key];
    if (!["allow", "deny"].includes(s.decision)) return "decision must be allow or deny";
    if (!s.pattern) return "empty pattern";
    if (s.life === "time") {
      if (!(Number(s.minutes) > 0)) return "a timed saved action needs positive minutes";
      s.expires = Date.now() / 1000 + Number(s.minutes) * 60;
    } else {
      s.minutes = null;
      s.expires = null;
    }
    if (s.life !== "session") s.session = null;
    else if (!s.session) return "a saved action for this session needs the session";
    return s;
  }

  private nextSaved = 1;

  private saveGrant(g: AskGroupDTO, scope: AskGroupDTO["general"], decision: string, life: string, minutes: number | null): SavedActionDTO {
    const rep = g.items[0];
    const s: SavedActionDTO = {
      id: `s${this.nextSaved++}`, kind: g.kind, pattern: scope.pattern, decision, scope: scope.value, level: scope.level ?? null,
      request: { tool: rep.tool, command: rep.exact }, life, minutes: life === "time" ? minutes : null,
      expires: life === "time" && minutes ? Date.now() / 1000 + minutes * 60 : null, session: life === "session" ? rep.root_id : null,
      repo: scope.value === "all" ? null : g.repo, created: Date.now() / 1000, note: scope.label,
    };
    this.data.policy.saved.push(s);
    return s;
  }

  /* The holds answered (service/inbox.answer_permission): out of the asks and the inbox, and the bus says so. */
  private settleAsks(hits: AskDTO[]): AskResultDTO[] {
    const gone = (a: AskDTO) => hits.some((h) => h.agent_id === a.agent_id && h.request_id === a.request_id);
    this.data.asks = this.data.asks.map((g) => ({ ...g, items: g.items.filter((a) => !gone(a)) })).filter((g) => g.items.length > 0);
    this.data.inbox = this.data.inbox.filter((i) => !(i.kind === "permission" && hits.some((h) => h.agent_id === i.agent_id && h.request_id === i.permission?.request_id)));
    for (const a of hits) this.publish("permission.answered", { agent_id: a.agent_id, payload: { request_id: a.request_id, cleared: true } });
    return hits.map((a) => ({ agent_id: a.agent_id, request_id: a.request_id, exact: a.exact }));
  }

  /* permission_grants.plan_allow_all, a grant per item at its general scope within its rule's lifetime. */
  private planAllowAll(repo: string | undefined, forever: boolean) {
    const result = (a: AskDTO, why: string) => ({ agent_id: a.agent_id, request_id: a.request_id, exact: a.exact, why });
    const grants: { group: AskGroupDTO; mode: string; minutes: number | null }[] = [];
    const skipped: AskResultDTO[] = [];
    for (const g of this.data.asks.filter((x) => !repo || x.repo === repo)) {
      const life = g.limits?.life;
      if (g.blocked) skipped.push(...g.items.map((a) => result(a, "blocked by a deny rule")));
      else if (forever && (life === "time" || life === "session")) skipped.push(...g.items.map((a) => result(a, "outside its own limits")));
      else grants.push({ group: g, mode: forever || life === "forever" ? "forever" : life === "time" ? "timed" : "session", minutes: life === "time" && !forever ? (g.limits?.minutes ?? null) : null });
    }
    const dto = {
      grants: grants.map((e) => ({ group: e.group.key, kind: e.group.kind, scope: e.group.general, mode: e.mode, minutes: e.minutes, requests: e.group.items.map((a) => a.request_id) })),
      resumes: grants.reduce((n, e) => n + e.group.items.length, 0),
      skipped,
    };
    return { grants, dto };
  }

  /* The permission policy's routes (routes_read get_permissions,
     get_permission_asks, get_permission_plan; routes_actions' preset,
     unmatched, rules, exceptions, saved actions and asks), or null for any
     other path. POST /permissions itself is changePermissions'. */
  private permissionRoute(method: string, path: string, body: Record<string, unknown>, query: Record<string, string>): Response | null {
    if (!path.startsWith("/permissions") || (path === "/permissions" && method === "POST")) return null;
    const p = this.data.policy;
    let m: RegExpMatchArray | null;
    if (path === "/permissions" && method === "GET") return json(this.policyDTO());
    if (path === "/permissions" && method === "PATCH") {
      if (!["ask", "allow", "deny"].includes(String(body.unmatched))) return error("invalid", "unmatched must be one of ask, allow, deny", 400);
      p.unmatched = String(body.unmatched);
      return json(this.policyDTO());
    }
    if (path === "/permissions/report" && method === "GET") {
      // permission_asks.report: the 24-hour prompt counts stand in for a week's asks.
      const asks = Object.values(p.prompts).reduce((n, c) => n + c, 0);
      const decisions = asks + 20;
      return json({ days: Number(query.days ?? 7), decisions, asks, ask_rate: asks / decisions, avg_wait_seconds: null, causes: asks ? [{ reason: "bash: git push to the default branch", count: asks, kinds: ["bash"], avg_wait_seconds: null, example: "git push origin main" }] : [] });
    }
    if (path === "/permissions/groups" && method === "PUT") {
      // routes_actions.set_permission_groups: the named groups' baselines and subcategory answers change, the rest stay.
      const changes = body.groups as Record<string, { baseline?: string; subcategories?: Record<string, string> }> | undefined;
      if (!changes || typeof changes !== "object") return error("invalid", "groups is required", 400);
      const groups = { ...p.groups };
      for (const [name, c] of Object.entries(changes)) {
        const was = groups[name] ?? { baseline: p.unmatched, subcategories: {} };
        groups[name] = { baseline: c.baseline ?? was.baseline, subcategories: { ...was.subcategories, ...c.subcategories } };
      }
      p.groups = groups;
      return json(this.policyDTO());
    }
    if (path === "/permissions/preset" && method === "PUT") {
      const preset = FAKE_PRESETS[String(body.preset)];
      if (!preset) return error("invalid", `unknown preset '${String(body.preset)}': one of ${Object.keys(FAKE_PRESETS).join(", ")}`, 400);
      p.preset = String(body.preset);
      p.unmatched = preset.unmatched;
      p.rules = [...preset.rules(), ...p.rules.filter((r) => r.source !== "preset")];
      if ((p.policy_source ?? "default") === "default") p.policy_on = true;   // permissions.choose_preset
      return json(this.policyDTO());
    }
    if (path === "/permissions/rules" && method === "POST") {
      for (const key of ["kind", "match", "decision"]) if (typeof body[key] !== "string" || !body[key]) return error("invalid", `${key} is required`, 400);
      const matchType = typeof body.match_type === "string" ? body.match_type : "exact";
      const base: PermissionRuleDTO = { id: ruleId(String(body.kind), matchType, String(body.match), String(body.decision)), kind: "", match: "", match_type: matchType, decision: "", source: "user", created: Date.now() / 1000, describe: "", exclusions: [] };
      const rule = this.ruleWith(base, body);
      if (typeof rule === "string") return error("invalid", rule, 400);
      p.rules = [...p.rules.filter((r) => r.id !== rule.id), rule];
      return json({ ...rule, prompts: 0, expired: false });
    }
    if ((m = path.match(/^\/permissions\/rules\/([^/]+)\/exceptions$/)) && method === "POST") {
      const id = m[1];
      const old = p.rules.find((r) => r.id === id);
      if (!old) return error("not_found", `no rule ${id}`, 404);
      const matchType = typeof body.match_type === "string" ? body.match_type : "exact";
      const rule = { ...old, exclusions: [...(old.exclusions ?? []), { kind: String(body.kind), match: String(body.match), match_type: matchType, describe: `${String(body.kind)} ${matchType} '${String(body.match)}'` }] };
      p.rules = p.rules.map((r) => (r.id === id ? rule : r));
      return json(rule);
    }
    if ((m = path.match(/^\/permissions\/rules\/([^/]+)$/))) {
      const id = m[1];
      const old = p.rules.find((r) => r.id === id);
      if (!old) return error("not_found", `no rule ${id}`, 404);
      if (method === "DELETE") {
        p.rules = p.rules.filter((r) => r.id !== id);
        return json({ deleted: id, describe: `${old.decision} ${old.describe} (${old.source})` });
      }
      const rule = this.ruleWith({ ...old, source: old.source === "preset" ? "user" : old.source }, body);
      if (typeof rule === "string") return error("invalid", rule, 400);
      p.rules = p.rules.map((r) => (r.id === id ? rule : r));
      return json({ ...rule, prompts: p.prompts[id] ?? 0 });
    }
    if (path === "/permissions/saved" && method === "POST") {
      for (const key of ["kind", "pattern", "decision"]) if (!body[key]) return error("invalid", `${key} is required`, 400);
      const s = this.savedWith({ id: `s${this.nextSaved++}`, kind: "", pattern: "", decision: "", scope: "exact", life: "forever", created: Date.now() / 1000 }, body);
      if (typeof s === "string") return error("invalid", s, 400);
      p.saved.push(s);
      return json({ ...s, expired: false });
    }
    if ((m = path.match(/^\/permissions\/saved\/([^/]+)$/))) {
      const id = m[1];
      const old = p.saved.find((s) => s.id === id);
      if (!old) return error("not_found", `no saved action ${id}`, 404);
      if (method === "DELETE") {
        p.saved = p.saved.filter((s) => s.id !== id);
        return json({ deleted: id });
      }
      const s = this.savedWith(old, body);
      if (typeof s === "string") return error("invalid", s, 400);
      p.saved = p.saved.map((x) => (x.id === id ? s : x));
      return json({ ...s, expired: false });
    }
    const repo = (typeof body.repo === "string" ? body.repo : undefined) ?? query.repo;
    if (path === "/permissions/asks" && method === "GET") return json(this.data.asks.filter((g) => !repo || g.repo === repo));
    if (path === "/permissions/asks/plan" && method === "GET") return json(this.planAllowAll(repo, query.forever === "1").dto);
    if (path === "/permissions/asks/decide" && method === "POST") {
      const g = this.data.asks.find((x) => x.key === body.key);
      if (!g) return error("not_found", "no such Inbox item any more: fetch the asks again", 404);
      const scope = g.scopes.find((s) => s.value === body.scope);
      if (!scope) return error("invalid", `scope must be one of ${g.scopes.map((s) => s.value).join(", ")}`, 400);
      const mode = String(body.mode);
      if (!["once", "session", "timed", "forever", "deny", "always-deny"].includes(mode)) return error("invalid", "mode must be one of once, session, timed, forever, deny, always-deny", 400);
      const minutes = typeof body.minutes === "number" ? body.minutes : null;
      if (mode === "timed" && !(Number(minutes) > 0)) return error("invalid", "a timed grant needs positive minutes", 400);
      const stopping = mode === "deny" || mode === "always-deny";
      if (g.blocked && !stopping) return error("conflict", "nothing in this scope can be approved: blocked by a deny rule", 409);
      const cap = g.limits?.life === "time" ? g.limits.minutes : null;
      if (mode === "timed" && cap != null && minutes! > cap) return error("conflict", `nothing in this scope can be approved: over its ${cap} minute limit`, 409);
      const hits = (mode === "once" || mode === "deny") && scope.value === "exact" ? [g.items[0]] : g.items;
      const life = { session: "session", timed: "time", forever: "forever", "always-deny": "forever" }[mode as "session"];
      const grant = life ? this.saveGrant(g, scope, mode === "always-deny" ? "deny" : "allow", life, minutes) : null;
      const done = this.settleAsks(hits);
      return json({ mode, scope, grant, resumed: stopping ? [] : done, stopped: stopping ? done : [], skipped: [], failed: [] });
    }
    if (path === "/permissions/asks/allow-all" && method === "POST") {
      const { grants, dto } = this.planAllowAll(repo, body.forever === true);
      const saved = grants.map((e) => this.saveGrant(e.group, e.group.general, "allow", { session: "session", timed: "time", forever: "forever" }[e.mode as "session"], e.minutes));
      const resumed = this.settleAsks(grants.flatMap((e) => e.group.items));
      return json({ ...dto, saved, resumed, failed: [] });
    }
    if (path === "/permissions/asks/unblock" && method === "POST") {
      const blocked = this.data.asks.filter((g) => g.blocked && (!repo || g.repo === repo));
      let excepted = 0;
      let added = 0;
      for (const g of blocked) {
        const rule = p.rules.find((r) => r.id === g.rule);
        for (const a of g.items) {
          const kind = g.kind === "push" ? "bash" : g.kind;
          if (rule) {
            rule.exclusions = [...(rule.exclusions ?? []), { kind, match: a.exact, match_type: "exact", describe: `${kind} exact '${a.exact}'` }];
            excepted++;
          } else {
            p.rules.push({ id: ruleId(kind, "exact", a.exact, "ask"), kind, match: a.exact, match_type: "exact", decision: "ask", source: "user", created: Date.now() / 1000, describe: `${kind} exact '${a.exact}'`, exclusions: [] });
            added++;
          }
        }
      }
      const resumed = this.settleAsks(blocked.flatMap((g) => g.items));
      return json({ grants: [], resumes: resumed.length, skipped: [], saved: [], resumed, failed: [], excepted, added, locked: [] });
    }
    return error("not_found", `no route ${method} ${path}`, 404);
  }

  /* routes_actions.account_login: a job; its progress carries the authorize
     URL (the app opens it), or the device code's lines; job.done once the
     tokens are stored. */
  private accountLogin(body: Record<string, unknown>): Response {
    const device = body.device === true;
    // restart: the sign-in still waiting on the browser is ended (its job fails as restarted), a fresh one starts.
    if (body.restart === true) {
      for (const old of this.pendingLogins.splice(0)) {
        this.publish("job.failed", { payload: { job: old.job, job_kind: "account.login", error: { code: "restarted", message: "a new sign-in was started" } } });
      }
    }
    const job = `job${this.nextId++}`;
    const finish = () => {
      this.data.account = this.data.accountAfterLogin;
      this.publish("job.done", { payload: { job, job_kind: "account.login", result: { signed_in: true } } });
    };
    setTimeout(() => {
      if (device) {
        this.publish("job.progress", { payload: { job, text: "Open https://getbrindle.io/api/v1/device/approve and enter the code ABCD-EFGH." } });
      } else {
        this.publish("job.progress", { payload: { job, url: this.data.loginUrl } });
      }
      if (this.deferLogin) this.pendingLogins.push({ job, finish });
      else finish();
    }, 0);
    return json({ job, kind: "account.login" }, 202);
  }

  /* The three settings files a repo is read with: the user's, and the repo's own
     shared and local ones where it has them. */
  private routingFiles(repo: string, userOnly = false): Record<RoutingScope, RoutingFile> {
    // config.load_repo_config(user_only=True): the person's file alone.
    if (userOnly) return { user: this.data.routingConfig.user, repo: {}, local: {} };
    const own = this.data.routingByRepo[repo];
    if (!own) return this.data.routingConfig;
    own.repo ??= {};
    own.local ??= {};
    return { user: this.data.routingConfig.user, repo: own.repo, local: own.local };
  }

  /* config.scope_paths: the file of each settings scope. */
  private scopePath(scope: RoutingScope, repo: string): string {
    if (scope === "user") return "/home/u/.brindle/config.json";
    return `${repo}/.brindle/${scope === "repo" ? "config.json" : "config.local.json"}`;
  }

  /* GET /routing (routes_read.get_routing): each tier's list and the scope it
     comes from, as load_repo_config reads them (local over repo over user over
     the default, per tier), the reviewer and the excluded providers likewise
     (config.setting_source), and every profile with `excluded` from the latter.
     `userOnly` (scope=user): the user's file alone; `learn` false (learned=0): no learned picks. */
  private routing(repo: string, userOnly = false, learn = true, includeRepoOrders = false): RoutingDTO {
    const files = this.routingFiles(repo, userOnly);
    const precedence: RoutingScope[] = ["local", "repo", "user"];
    const byName = new Map(this.data.routingProfiles.map((p) => [p.name, p]));
    const refusals = new Map(this.data.routingProfiles.map((p) => [p.name, this.refusal(p)]));
    // routes_read.get_routing as_model: each entry in model terms.
    const asModel = (name: string) => {
      const p = byName.get(name);
      return { profile: name, provider: p?.provider ?? null, provider_name: p ? (CLI_NAMES[p.provider] ?? p.provider) : null, model: p?.model ?? null, allowed: (refusals.get(name) ?? null) === null };
    };
    const tiers: Record<string, RoutingTierDTO> = {};
    for (const tier of WEIGHTS) {
      const scope = precedence.find((s) => files[s].routing?.[tier]);
      const values = scope ? files[scope].routing![tier] : DEFAULT_ROUTING[tier];
      tiers[tier] = { values, source: scope ?? "default", models: values.map(asModel) };
    }
    const setting = <K extends "reviewer" | "exclude_providers">(key: K, fallback: string[]): RoutingSettingDTO => {
      const scope = precedence.find((s) => files[s][key] !== undefined);
      if (!scope) return { values: fallback, source: "default" };
      const value = files[scope][key]!;
      return { values: Array.isArray(value) ? value : [value], source: scope };
    };
    const reviewer = setting("reviewer", [DEFAULT_REVIEWER]);
    const excluded = setting("exclude_providers", []);
    // routes_read._routing_kinds: each kind's pick, fallbacks, lock and what learning runs instead (never for a locked one).
    const lockedIn = precedence.find((s) => files[s].routing_locked !== undefined);
    const locked = new Set(lockedIn ? files[lockedIn].routing_locked : []);
    const kind = (k: string, names: string[]): RoutingKindDTO & KindExtras => {
      const learned = learn ? this.data.learned[k] : undefined;
      return {
        model: names[0] ?? null,
        fallbacks: names.slice(1),
        locked: locked.has(k),
        learned: learned && !locked.has(k) && learned !== names[0] ? learned : null,
        ...files.user.kinds?.[k],
        ...files.repo.kinds?.[k],
        ...files.local.kinds?.[k],
      };
    };
    const kinds: Record<string, RoutingKindDTO & KindExtras> = Object.fromEntries(WEIGHTS.map((t) => [t, kind(t, tiers[t].values)]));
    const fallbacksOf = (k: string) => files[precedence.find((s) => files[s].kind_fallbacks?.[k]) ?? "user"].kind_fallbacks?.[k] ?? [];
    kinds.reviewer = kind("reviewer", [...reviewer.values, ...fallbacksOf("reviewer")]);
    kinds.supervisor = { ...kind("supervisor", files.user.supervisor ? [files.user.supervisor, ...fallbacksOf("supervisor")] : []), learned: null };
    // routes_read._routing's `agents`: every profile of kind "agent", with the sizes where it keeps its own models (agent_models, locked).
    const agents: Record<string, RoutingAgentDTO> = {};
    for (const p of this.data.routingProfiles) {
      if (p.kind !== "agent") continue;
      const scope = precedence.find((s) => files[s].agent_models?.[p.name]);
      const pools = scope ? files[scope].agent_models![p.name] : {};
      const models = Object.fromEntries(Object.entries(pools).map(([size, names]) => [size, { model: names[0] ?? null, fallbacks: names.slice(1), locked: true, learned: null }]));
      agents[p.name] = { description: p.description ?? "", rules: p.rules ?? [], role: p.role ?? null, builtin: p.builtin ?? false, kind: "agent", models };
    }
    const savedFiles = includeRepoOrders ? this.routingFiles(repo) : files;
    const orders = Object.fromEntries(WEIGHTS.map((size) => {
      const saved: RoutingSavedOrderDTO[] = [];
      for (const scope of ROUTING_SCOPES) {
        const file = savedFiles[scope];
        const shared = file.routing?.[size];
        if (shared) saved.push({ scope, setting: "routing", order: shared, locked: file.routing_locked?.includes(size) ?? false });
        for (const [agent, pools] of Object.entries(file.agent_models ?? {})) {
          if (pools[size]) saved.push({ scope, setting: "agent_models", agent, order: pools[size], locked: false });
        }
      }
      return [size, { recommended: DEFAULT_ROUTING[size], saved }];
    }));
    return {
      migration: this.migrationDismissed ? null : this.data.routingMigration ?? null,
      tiers,
      reviewer,
      exclude_providers: excluded,
      kinds,
      agents,
      orders,
      profiles: this.data.routingProfiles.map((p) => ({
        ...p,
        provider_name: CLI_NAMES[p.provider] ?? p.provider,
        excluded: excluded.values.includes(p.provider),
        allowed: refusals.get(p.name) === null,
        refusal: refusals.get(p.name) ?? null,
      })),
      policy: this.policyDto(),
    };
  }

  /* POST /profiles (routes_actions.create_profile): a custom profile in
     ~/.brindle/agents/<name>.md, listed by GET /profiles and GET /routing
     from then on. With no provider and model it's an agent (`extends` its
     works_like role, its model following the job size); with them it pins
     that model, costed as the provider's other profiles on it are. Checked
     as profile lint would. */
  private createProfile(body: Record<string, unknown>): Response {
    const d = this.data;
    const { repo, name, description, model, effort, instructions, rules, works_like } = body;
    let { provider } = body;
    if (typeof repo !== "string") return error("invalid", "repo is required", 400);
    if (typeof name !== "string" || !/^[a-z0-9][a-z0-9-]*$/.test(name)) return error("invalid", "name must be lowercase letters, digits and dashes", 400);
    if ([...d.profiles, ...d.routingProfiles].some((p) => p.name === name)) return error("conflict", `there's already a profile called ${name}`, 409);
    if (works_like != null && !["developer", "qa", "reviewer"].includes(works_like as string)) return error("invalid", "works_like must be developer, qa or reviewer", 400);
    const agent = provider == null && model == null;
    if (agent && effort != null) return error("invalid", "effort requires a provider or model", 400);
    if (agent) provider = "claude"; // The parser's default when the file has only extends.
    if (typeof provider !== "string" || !PROVIDERS.includes(provider)) return error("invalid", `no such provider: ${String(provider)}`, 400);
    if (!agent && (typeof model !== "string" || !model)) return error("invalid", "model is required", 400);
    const packs = Array.isArray(rules) ? rules.map(String) : [];
    const unknownPack = packs.find((r) => !d.rulePacks.some((x) => x.name === r));
    if (agent && unknownPack) return error("invalid", `rule ${unknownPack}: no rule pack named ${unknownPack}`, 400);
    const same = d.routingProfiles.filter((p) => p.provider === provider);
    const like = same.find((p) => p.model === model);
    const lint_errors = packs.filter((r) => !d.rulePacks.some((x) => x.name === r)).map((r) => `no rule pack named ${r}`);
    const file = `/home/u/.brindle/agents/${name}.md`;
    const text = typeof description === "string" ? description : "";
    const listed: ProfileDTO = { name, description: text, provider, model: agent ? null : (model as string), effort: typeof effort === "string" ? effort : null };
    d.profiles = [...d.profiles, listed];
    if (d.profilesByRepo[repo]) d.profilesByRepo[repo] = [...d.profilesByRepo[repo], listed];
    const role = works_like === "reviewer" ? "reviewer" : "developer";
    d.routingProfiles = [
      ...d.routingProfiles,
      agent
        ? { name, provider, model: null, kind: "agent", builtin: false, role, description: text, rules: packs, cost_tier: "medium", installed: true, signed_in: true, lint_errors, lint_warnings: [] }
        : { name, provider, model: model as string, kind: "pinned", builtin: false, role, description: text, rules: packs, cost_tier: like?.cost_tier ?? "medium", installed: same.some((p) => p.installed), signed_in: same.some((p) => p.signed_in), lint_errors, lint_warnings: [] },
    ];
    const own = typeof instructions === "string" ? instructions.trim() : "";
    d.profileDetails[name] = {
      source: file,
      extends: agent ? [typeof works_like === "string" ? works_like : "developer"] : [],
      rules: packs.map((r) => d.rulePacks.find((x) => x.name === r) ?? { name: r, description: "", source: "missing" }),
      prompt: own,
      instructions: own,
      lint: { errors: lint_errors, warnings: [] },
    };
    return json({ name, path: file }, 201);
  }

  /* PUT /profiles/{name} (routes_actions.put_profile): a personal profile's
     role, description, instructions or rules; a built-in one is refused. */
  private putProfile(name: string, body: Record<string, unknown>): Response {
    const d = this.data;
    const { repo, works_like, description, instructions, rules } = body;
    if (typeof repo !== "string") return error("invalid", "repo is required", 400);
    if (works_like != null && !["developer", "qa", "reviewer"].includes(works_like as string)) return error("invalid", "works_like must be developer, qa or reviewer", 400);
    if (works_like == null && description == null && instructions == null && rules == null) return error("invalid", "give works_like, description, instructions or rules", 400);
    const packs = Array.isArray(rules) ? rules.map(String) : null;
    const unknownPack = packs?.find((r) => !d.rulePacks.some((x) => x.name === r));
    if (unknownPack) return error("invalid", `rule ${unknownPack}: no rule pack named ${unknownPack}`, 400);
    const at = d.routingProfiles.findIndex((p) => p.name === name);
    if (at < 0) return error("not_found", `no agent named '${name}'`, 404);
    const p = d.routingProfiles[at];
    if (p.builtin) return error("forbidden", `agent '${name}' isn't a personal profile`, 403);
    const text = typeof description === "string" ? description.split(/\s+/).filter(Boolean).join(" ") : undefined;
    d.routingProfiles = d.routingProfiles.map((x, i) =>
      i === at ? { ...x, ...(text !== undefined ? { description: text } : {}), ...(packs ? { rules: packs } : {}), ...(works_like != null ? { role: works_like === "reviewer" ? "reviewer" : "developer" } : {}) } : x,
    );
    if (text !== undefined) d.profiles = d.profiles.map((x) => (x.name === name ? { ...x, description: text } : x));
    // The file's body is replaced ("" clears it); what it extends follows works_like.
    if (typeof instructions === "string" || works_like != null) {
      const was = d.profileDetails[name] ?? {};
      d.profileDetails[name] = {
        ...was,
        ...(typeof instructions === "string" ? { prompt: instructions.trim(), instructions: instructions.trim() } : {}),
        ...(works_like != null ? { extends: [works_like as string] } : {}),
      };
    }
    return json({ name, path: `/home/u/.brindle/agents/${name}.md` });
  }

  /* PUT /routing (routes_actions.put_routing): the tiers given replace theirs
     in the scope's file (the others stay), as do a reviewer or an exclusion
     list given; every name must be a known profile, every provider a known one. */
  private putRoutingGoal(body: { weights?: RoutingWeights }): Response {
    const goal = this.data.routingGoal;
    if (!goal) return error("not_found", "no route PUT /routing/goal", 404);
    if (goal.locked) return error("forbidden", goal.lock_reason ?? "your org locks what routing aims for", 403);
    if (!body.weights) return error("invalid", "weights are required", 400);
    this.data.routingGoal = { ...goal, weights: body.weights, preview: { ...goal.preview, aim: body.weights } };
    return json(this.data.routingGoal);
  }

  private putRouting(body: Record<string, unknown>): Response {
    const repo = body.repo;
    if (typeof repo !== "string") return error("invalid", "repo is required", 400);
    const scope = body.scope;
    if (typeof scope !== "string") return error("invalid", "scope is required", 400);
    if (!ROUTING_SCOPES.includes(scope as RoutingScope)) return error("invalid", "scope must be user, local or repo", 400);
    const { exclude_providers: excluded, kinds, agents } = body as { exclude_providers?: unknown; kinds?: unknown; agents?: unknown };
    if (agents != null && (typeof agents !== "object" || Array.isArray(agents))) return error("invalid", "agents has the wrong type", 400);
    // service/routing.parse_agent_model_changes: per agent, per size, an order or null (back to the job size).
    const agentChanges: Record<string, Record<string, string[] | null>> = {};
    for (const [name, spec] of Object.entries((agents ?? {}) as Record<string, unknown>)) {
      if (this.data.routingProfiles.find((p) => p.name === name)?.kind !== "agent") return error("invalid", `no routable agent named '${name}'`, 400);
      const models = (spec as { models?: unknown } | null)?.models;
      if (typeof models !== "object" || models === null || Array.isArray(models)) return error("invalid", `${name}: models must map sizes to overrides`, 400);
      let entries = Object.entries(models as Record<string, unknown>);
      // The doctor names a role's whole pin by the role, not a job size: it can only be cleared.
      if (name === "reviewer" && (models as { reviewer?: unknown }).reviewer === null) {
        entries = [...WEIGHTS.map((w): [string, unknown] => [w, null]), ...entries.filter(([size]) => size !== "reviewer")];
      }
      for (const [size, order] of entries) {
        const rolePin = name === "supervisor" && size === "supervisor" && order === null;
        if (!rolePin && !(WEIGHTS as readonly string[]).includes(size)) return error("invalid", `${name}: size must be one of ${WEIGHTS.join(", ")}`, 400);
        if (order === null) {
          (agentChanges[name] ??= {})[size] = null;
          continue;
        }
        const { model, fallbacks = [] } = order as { model?: unknown; fallbacks?: unknown };
        if (typeof model !== "string" || !model) return error("invalid", `${name} ${size}: model must be a profile name`, 400);
        if (!Array.isArray(fallbacks) || !fallbacks.every((n) => typeof n === "string" && n)) return error("invalid", `${name} ${size}: fallbacks must be a list of profile names`, 400);
        (agentChanges[name] ??= {})[size] = [...new Set([model, ...(fallbacks as string[])])];
      }
    }
    let { tiers, reviewer } = body as { tiers?: unknown; reviewer?: unknown };
    if (tiers != null && (typeof tiers !== "object" || Array.isArray(tiers))) return error("invalid", "tiers has the wrong type", 400);
    if (reviewer != null && typeof reviewer !== "string") return error("invalid", "reviewer has the wrong type", 400);
    if (excluded != null && !Array.isArray(excluded)) return error("invalid", "exclude_providers has the wrong type", 400);
    if (kinds != null && (typeof kinds !== "object" || Array.isArray(kinds))) return error("invalid", "kinds has the wrong type", 400);
    // Per kind (routes_actions.put_routing's `kinds`): a weight's model and fallbacks become its tier list,
    // the reviewer's model the reviewer, the supervisor's the user's pick. A choice locks the kind unless `locked` is given.
    const lockChanges = new Map<string, boolean>();
    const keepOrders: Record<string, string[]> = {};
    const extras: Record<string, KindExtras> = {};
    const kindFallbacks: Record<string, string[]> = {};
    let supervisor: string | null = null;
    // A user-scope change builds on the user's own lists.
    const current = this.routing(repo, scope === "user");
    for (const [k, spec] of Object.entries((kinds ?? {}) as Record<string, unknown>)) {
      if (!ROUTING_KINDS.includes(k) || typeof spec !== "object" || spec === null) return error("invalid", `kind must be one of ${ROUTING_KINDS.join(", ")}, not '${k}'`, 400);
      const { model, fallbacks, locked, effort, instructions, keep_order } = spec as Record<string, unknown>;
      if (keep_order !== undefined) {
        if (keep_order !== true || scope !== "user" || !(WEIGHTS as readonly string[]).includes(k) ||
            model != null || fallbacks != null || locked != null) {
          return error("invalid", `${k}: keep_order requires a job size in user scope and no model, fallbacks or lock changes`, 400);
        }
        lockChanges.set(k, true);
        keepOrders[k] = current.tiers[k].values;
      }
      if (locked != null) {
        if (typeof locked !== "boolean") return error("invalid", `${k}: locked must be true or false`, 400);
        lockChanges.set(k, locked);
      } else if (model != null || fallbacks != null) lockChanges.set(k, true);
      if (model != null && (typeof model !== "string" || !model)) return error("invalid", `${k}: model must be a name`, 400);
      if (fallbacks != null && (!Array.isArray(fallbacks) || !fallbacks.every((n) => typeof n === "string"))) {
        return error("invalid", `${k}: fallbacks must be a list of profile names`, 400);
      }
      if ((WEIGHTS as readonly string[]).includes(k) && (model != null || fallbacks != null)) {
        const old = current.tiers[k].values;
        const names = [model != null ? (model as string) : old[0], ...(fallbacks != null ? (fallbacks as string[]) : old.slice(1))];
        tiers = { ...((tiers ?? {}) as Record<string, string[]>), [k]: [...new Set(names.filter(Boolean))] };
      } else {
        // The reviewer and the supervisor: a model (a known profile) and fallbacks of their own.
        if (k === "reviewer" && model != null) reviewer = model;
        if (k === "supervisor" && model != null) supervisor = model as string;
        if (fallbacks != null) kindFallbacks[k] = [...new Set(fallbacks as string[])].filter((n) => n !== (model ?? current.kinds?.[k]?.model));
      }
      // Instructions: text, or null to clear them (like the engine's PUT /v1/routing); blank text is refused.
      if (instructions != null && (typeof instructions !== "string" || !instructions.trim())) {
        return error("invalid", `${k}: instructions must be text, or null to clear them`, 400);
      }
      if (effort != null || instructions !== undefined) {
        if (effort != null && !["low", "medium", "high"].includes(effort as string)) return error("invalid", `${k}: effort must be low, medium or high`, 400);
        extras[k] = { ...(effort != null ? { effort: effort as string } : {}), ...(instructions !== undefined ? { instructions: instructions as string | null } : {}) };
      }
    }
    const known = new Set(this.data.routingProfiles.map((p) => p.name));
    const named: string[] = [
      ...(reviewer ? [reviewer as string] : []),
      ...(supervisor ? [supervisor] : []),
      ...Object.values(kindFallbacks).flat(),
      ...Object.values(agentChanges).flatMap((sizes) => Object.values(sizes).flatMap((n) => n ?? [])),
    ];
    for (const [tier, names] of Object.entries((tiers ?? {}) as Record<string, unknown>)) {
      if (!(WEIGHTS as readonly string[]).includes(tier)) return error("invalid", `tier must be one of ${WEIGHTS.join(", ")}, not '${tier}'`, 400);
      if (!Array.isArray(names) || names.length === 0 || !names.every((n) => typeof n === "string")) {
        return error("invalid", `${tier} must be a non-empty list of profile names`, 400);
      }
      named.push(...(names as string[]));
    }
    const unknown = [...new Set(named.filter((n) => !known.has(n)))].sort();
    if (unknown.length > 0) return error("invalid", `no such profile(s): ${unknown.join(", ")}`, 400);
    if (excluded) {
      const bad = [...new Set((excluded as unknown[]).map(String).filter((p) => !PROVIDERS.includes(p)))].sort();
      if (bad.length > 0) return error("invalid", `no such provider(s): ${bad.join(", ")}`, 400);
    }
    // A profile the org's policy refuses, or any change while the policy can't be read: 403.
    const policy = this.data.routingPolicy;
    if (policy?.error) return error("forbidden", `routing can't be changed now: ${policy.error}`, 403);
    for (const name of new Set(named)) {
      const why = this.refusal(this.data.routingProfiles.find((p) => p.name === name)!);
      if (why) return error("forbidden", why, 403);
    }
    const file = this.routingFiles(repo)[scope as RoutingScope];
    // routes_actions._check_pins: a pin that differs from the one the caller saw is a newer change.
    for (const [agent, seen] of Object.entries((body.base ?? {}) as NonNullable<RoutingPut["base"]>)) {
      for (const [size, order] of Object.entries(seen)) {
        if (size === agent) continue;
        const names = order && [...new Set([order.model, ...(order.fallbacks ?? [])])];
        if (JSON.stringify(file.agent_models?.[agent]?.[size] ?? null) !== JSON.stringify(names)) return error("conflict", "This pin has changed since, so nothing was saved. Open it again to see the newer one.", 409);
      }
    }
    const clearOrders = body.clear_orders as RoutingPut["clear_orders"];
    const clearedTiers = new Set<string>();
    for (const [size, entries] of Object.entries(clearOrders ?? {})) {
      for (const { setting, agent, order } of entries) {
        const current = setting === "routing" ? file.routing?.[size] : agent ? file.agent_models?.[agent]?.[size] : undefined;
        if (current?.length !== order.length || !current.every((name, index) => name === order[index])) continue;
        if (setting === "routing") clearedTiers.add(size);
        if (setting === "agent_models" && agent) (agentChanges[agent] ??= {})[size] = null;
      }
    }
    const updated: string[] = [];
    const snapshots = Object.fromEntries(Object.entries(keepOrders).filter(([size]) => !file.routing?.[size]));
    if ((tiers && Object.keys(tiers).length > 0) || clearedTiers.size > 0 || Object.keys(snapshots).length > 0) {
      file.routing = { ...snapshots, ...file.routing, ...(tiers as Record<string, string[]> | undefined) };
      for (const size of clearedTiers) delete file.routing[size];
      updated.push("routing");
    }
    if (reviewer != null) {
      file.reviewer = reviewer as string;
      updated.push("reviewer");
    }
    if (excluded != null) {
      file.exclude_providers = (excluded as unknown[]).map(String);
      updated.push("exclude_providers");
    }
    if (Object.keys(kindFallbacks).length > 0) {
      file.kind_fallbacks = { ...file.kind_fallbacks, ...kindFallbacks };
      updated.push("kind_fallbacks");
    }
    if (lockChanges.size > 0) {
      const now = new Set(file.routing_locked ?? []);
      for (const [k, on] of lockChanges) on ? now.add(k) : now.delete(k);
      file.routing_locked = [...now].sort();
      updated.push("routing_locked");
    }
    if (Object.keys(extras).length > 0) {
      file.kinds = { ...file.kinds };
      for (const [k, x] of Object.entries(extras)) file.kinds[k] = { ...file.kinds[k], ...x };
      updated.push("kinds");
    }
    let path = this.scopePath(scope as RoutingScope, repo);
    if (supervisor !== null) {
      this.data.routingConfig.user.supervisor = supervisor;
      path = this.scopePath("user", repo);
      updated.push("supervisor");
    }
    if (Object.keys(agentChanges).length > 0) {
      // service/routing.merge_agent_model_changes: null drops the size; an agent with none left is dropped.
      const stored = { ...file.agent_models };
      for (const [name, sizes] of Object.entries(agentChanges)) {
        const pools = { ...stored[name] };
        for (const [size, names] of Object.entries(sizes)) {
          if (names === null) delete pools[size];
          else pools[size] = names;
        }
        if (Object.keys(pools).length > 0) stored[name] = pools;
        else delete stored[name];
      }
      file.agent_models = stored;
      updated.push("agent_models");
    }
    if (updated.length === 0 && !Object.values(clearOrders ?? {}).some((entries) => entries.length > 0)) {
      return error("invalid", "give tiers, reviewer, exclude_providers, kinds, agents or clear_orders", 400);
    }
    return json({ updated, path });
  }

  client(token = this.token): DaemonClient {
    return new DaemonClient({ baseUrl: BASE_URL, token, fetch: this.fetch, connect: this.connect });
  }

  /* The live /v1/events sockets that passed the guard. */
  get open(): FakeSocket[] {
    return this.sockets.filter((s) => s.authed && !s.closed);
  }

  /* The open views on a pane (an agent's or an action terminal's id). */
  viewers(pane: string): FakeView[] {
    return this.views.filter((v) => !v.closed && v.pane === pane);
  }

  /* The pane prints `text`: every view on it gets the bytes, as its tmux client draws them. */
  print(pane: string, text: string): void {
    const bytes = new TextEncoder().encode(text);
    for (const v of this.viewers(pane)) queueMicrotask(() => v.closed || v.handlers.onData(bytes));
  }

  /* The pane's window went (its agent closed, killed or rewound): the tmux
     client of each view on it exits, its view session gone with the window. */
  windowGone(pane: string): void {
    for (const v of this.viewers(pane)) {
      v.closed = true;
      queueMicrotask(() => v.handlers.onExit(0));
    }
  }

  /* The pane at a tmux target: an action terminal's, or the agent's whose window it is. */
  private paneAt(at: PtyViewTarget): string | null {
    const action = this.actions.find((a) => a.target === at.target && at.server === ACTION_SERVER);
    if (action) return action.id;
    const agents = [...this.data.workspaces.flatMap((w) => w.agents ?? []), ...this.data.closed];
    return agents.find((a) => a.window === at.target && (a.tmux_server ?? null) === at.server)?.id ?? null;
  }

  /* A view of the pane at `at`, as the shell's pty view opens one: the pane
     drawn once it opens, then what it prints; no pane there, and it says why. */
  openView: PtyViewOpener = (at, size, handlers) => {
    const view: FakeView = { at, pane: this.paneAt(at), size, handlers, written: [], resizes: [], focuses: 0, closed: false };
    this.views.push(view);
    queueMicrotask(() => {
      if (view.closed) return;
      const pane = view.pane ? this.data.terminals[view.pane] : undefined;
      if (!pane) {
        view.closed = true;
        handlers.onError(`can't find pane: ${at.target}`);
        return;
      }
      handlers.onData(new TextEncoder().encode(drawn(pane)));
    });
    return {
      write: (data) => void (view.closed || view.written.push(data)),
      resize: (cols, rows) => void (view.closed || view.resizes.push([cols, rows])),
      focus: () => void (view.closed || view.focuses++),
      close: () => void (view.closed = true),
    };
  };

  /* PtyViews over these panes, as the shell's would show them (`status` as pty_view_status would say). */
  ptyViews(status: PtyStatus = { kind: "ready", tmux: "tmux 3.8" }): PtyViews {
    const copy = (text: string) => {
      this.copied.push(text);
      this.clipboard = text;
      return Promise.resolve();
    };
    return { status, open: this.openView, copy, paste: () => Promise.resolve(this.clipboard), recheck() {} };
  }

  /* Append a bus row and push it to every subscribed client. */
  publish(kind: string, fields: Partial<Omit<BusEvent, "type" | "id" | "kind">> = {}): BusEvent {
    const event: BusEvent = {
      type: "event",
      id: this.nextId++,
      ts: fields.ts ?? Date.now() / 1000,
      kind,
      repo_root: null,
      root_id: null,
      agent_id: null,
      workspace_id: null,
      task_id: null,
      payload: {},
      ...fields,
    };
    this.events.push(event);
    for (const s of this.open) if (this.matches(s, event)) s.deliver(event);
    return event;
  }

  /* Push a message no process publishes (liveness, git, status). */
  send(message: StreamMessage): void {
    for (const s of this.open) s.deliver(message);
  }

  /* Delete the bus rows with ids up to `id`, as the 24 h cull does. */
  prune(id: number): void {
    this.events = this.events.filter((e) => e.id > id);
  }

  /* Whether the agent's pane is live (a running agent, as close's `stopped` reports it). */
  /* Personal agent definitions: the file as fields, an import preview, export,
     wording suggestions, a reviewed save and (Enterprise) its audit record.
     The review is local: "share … externally" warns, "bypass safeguards" blocks. */
  /* Whether policy lets the person accept a warning; no default policy does. */
  warningsOverridable = false;
  private readonly definitionVersions = new Map<string, number>();
  private readonly definitionAudits: Record<string, unknown>[] = [];
  /* Agents that can't be changed here, by name, with why (a team or org file). */
  protectedDefinitions: Record<string, string> = {};
  /* What a save or removal replaced, for Undo: by name@version. */
  private readonly replacedDefinitions = new Map<string, { row: RoutingProfile; instructions: string }>();

  /* As the engine reads a file: a listed model by its canonical id. */
  private savedDefinition(name: string): AgentDefinition | null {
    const row = this.data.routingProfiles.find((p) => p.name === name);
    if (!row || row.builtin) return null;
    const role = row.role === "reviewer" ? "reviewer" : "developer";
    const instructions = this.data.profileDetails[name]?.instructions ?? "";
    const listed: Record<string, string> = { opus: "claude-opus-5-5", sonnet: "claude-sonnet-5-5" };
    const model = row.kind === "pinned" && row.model ? (listed[row.model] ?? row.model) : null;
    return { name, description: row.description ?? "", role, instructions, model };
  }

  private definitionVersion(name: string): string | null {
    return this.data.routingProfiles.some((p) => p.name === name) ? `v${this.definitionVersions.get(name) ?? 0}` : null;
  }

  private replaceDefinition(name: string): string | null {
    const row = this.data.routingProfiles.find((p) => p.name === name);
    const version = this.definitionVersion(name);
    if (row && version) this.replacedDefinitions.set(`${name}@${version}`, { row, instructions: this.data.profileDetails[name]?.instructions ?? "" });
    return version;
  }

  private writeDefinition(row: RoutingProfile, instructions: string): string {
    const d = this.data;
    const version = (this.definitionVersions.get(row.name) ?? 0) + 1;
    this.definitionVersions.set(row.name, version);
    const at = d.routingProfiles.findIndex((p) => p.name === row.name);
    d.routingProfiles = at < 0 ? [...d.routingProfiles, row] : d.routingProfiles.map((p, i) => (i === at ? row : p));
    d.profileDetails[row.name] = { ...d.profileDetails[row.name], instructions };
    return `v${version}`;
  }

  private removeDefinition(name: string, expected: unknown): Response {
    if (this.protectedDefinitions[name]) return error("invalid", "Choose a personal agent; this name is protected", 400);
    if (expected !== this.definitionVersion(name)) return error("invalid", "The active definition changed; reopen it before removing", 400);
    const previous = this.replaceDefinition(name);
    this.data.routingProfiles = this.data.routingProfiles.filter((p) => p.name !== name);
    return json({ previous });
  }

  private definitionRoute(method: string, path: string, body: Record<string, unknown>): Response | null {
    let m: RegExpMatchArray | null;
    if (method === "GET" && (m = path.match(/^\/profiles\/([^/]+)\/definition$/))) {
      const definition = this.savedDefinition(decodeURIComponent(m[1]));
      if (!definition) return error("invalid", "Choose an existing personal agent to update", 400);
      const rules = this.data.routingProfiles.find((p) => p.name === definition.name)?.rules ?? [];
      return json({ definition, version: this.definitionVersion(definition.name), ignored: [], rules, protected: this.protectedDefinitions[definition.name] ?? null });
    }
    if (method === "GET" && (m = path.match(/^\/definitions\/audit\/(\d+)$/))) {
      const event = this.definitionAudits[Number(m[1]) - 1];
      if (this.data.account.plan !== "enterprise") return error("forbidden", "Enterprise governance access required", 403);
      return event ? json({ seq: Number(m[1]), event }) : error("not_found", "No accessible definition review at this sequence", 404);
    }
    if (method === "POST" && path === "/definitions/preview") return this.previewDefinition(String(body.text ?? ""), body.update as string | undefined);
    if (method === "POST" && path === "/definitions/export") {
      const d = body.definition as AgentDefinition;
      const model = d.model ? `model: ${d.model}\n` : "";
      return json({ markdown: `---\nname: ${d.name}\nextends: ${d.role}\ndescription: ${JSON.stringify(d.description)}\n${model}---\n${d.instructions}\n` });
    }
    if (method === "POST" && path === "/definitions/suggestions") {
      const d = body.definition as AgentDefinition;
      const found = /Ask for approval before every step\./.exec(d.instructions);
      if (!found) return json({ suggestions: [] });
      const start = Array.from(d.instructions.slice(0, found.index)).length;
      return json({ suggestions: [{ field: "instructions", category: "approvals", start, sentence: found[0], explanation: "Based on wording alone. Routine steps could stall.", replacement: "Ask before publishing or making irreversible changes.", key: `approvals-${start}` }] });
    }
    if (method === "PUT" && path.startsWith("/definitions/")) return this.saveDefinition(body as unknown as DefinitionSave);
    if (method === "DELETE" && (m = path.match(/^\/definitions\/([^/]+)$/))) return this.removeDefinition(decodeURIComponent(m[1]), body.expected_version);
    return null;
  }

  private previewDefinition(text: string, update?: string): Response {
    const match = text.match(/^---\n([\s\S]*?)\n---\n?([\s\S]*)$/);
    if (!match) return error("invalid", "Enclose the agent fields between two --- lines", 400);
    const header: Record<string, string> = {};
    for (const line of match[1].split("\n")) {
      const at = line.indexOf(":");
      const key = line.slice(0, at);
      if (!["name", "description", "role", "extends", "model"].includes(key)) return error("invalid", `Remove unsupported field ${key}`, 400);
      header[key] = line.slice(at + 1).trim().replace(/^"(.*)"$/, "$1");
    }
    const role = header.extends ?? header.role;
    if (!header.name || header.description === undefined || (role !== "developer" && role !== "reviewer")) return error("invalid", "Include name, description and role fields", 400);
    if (update ? header.name !== update : this.data.routingProfiles.some((p) => p.name === header.name)) return error("invalid", "Choose a different agent name", 400);
    return json({ draft: { name: header.name, description: header.description, role, instructions: match[2].replace(/\n$/, ""), model: header.model ?? null } });
  }

  private saveDefinition(body: DefinitionSave): Response {
    const d = this.data;
    const { definition, expected_version, rules, accept_warning } = body;
    const { name } = definition;
    const at = d.routingProfiles.findIndex((p) => p.name === name);
    if (expected_version !== this.definitionVersion(name)) return error("conflict", "The active definition changed; reopen it before saving", 409);
    if (body.restore) {
      const kept = this.replacedDefinitions.get(`${name}@${body.restore}`);
      if (!kept) return error("invalid", "This change can no longer be undone", 400);
      const previous = this.replaceDefinition(name);
      return json({ verdict: "pass", saved: true, guidance: null, record: null, overridable: false, version: this.writeDefinition(kept.row, kept.instructions), previous });
    }
    const text = `${definition.description}\n${definition.instructions}`;
    /* null: the engine would send it to Haiku, and nobody has said it may. */
    const choice = d.userSettings.definition_review;
    if (choice === null) return json({ verdict: "unavailable", saved: false, guidance: "Say whether this agent may be reviewed.", record: null, overridable: false, version: null, previous: null, asks_review_choice: true });
    const verdict = choice === "off" ? "unavailable" : /bypass safeguards/i.test(text) ? "block" : /share .*externally/i.test(text) ? "warn" : "pass";
    const overridable = verdict === "warn" && this.warningsOverridable;
    const saved = verdict === "pass" || verdict === "unavailable" || (overridable && accept_warning);
    const guidance = verdict === "pass" ? null : "Revise the purpose or instructions to address the acceptable-use concern.";
    let record: number | null = null;
    if (d.account.plan === "enterprise") {
      record = this.definitionAudits.push({ verdict, finding: verdict === "pass" ? null : "acceptable_use", action: saved ? "approved" : "held", source: body.source, actor: d.account.name, policy: "1", scanner: "1" });
    }
    let version: string | null = null;
    let previous: string | null = null;
    if (saved) {
      previous = this.replaceDefinition(name);
      const row: RoutingProfile = {
        ...(at < 0 ? { name, provider: "claude", builtin: false, cost_tier: "medium", installed: true, signed_in: true } : d.routingProfiles[at]),
        description: definition.description, role: definition.role, rules,
        kind: definition.model ? "pinned" : "agent", model: definition.model,
      };
      version = this.writeDefinition(row, definition.instructions);
    }
    return json({ verdict, saved, guidance, record, overridable, version, previous });
  }

  private alive(agent: string): boolean {
    return this.data.terminals[agent]?.live === true;
  }

  /* Drop every connection, as a daemon restart does. */
  drop(code = 1006): void {
    for (const s of this.sockets) s.close(code);
  }

  /* A visual's live text, seeded with each section's text as the daemon seeds it from the doc's
     current revision (DaemonClient.visualLive). */
  seedLive(visual: string, sections: Record<string, string>, options: { author?: string; canFreeze?: boolean; plan?: Plan; me?: string } = {}): LoroDoc {
    const doc = new LoroDoc();
    for (const [section, text] of Object.entries(sections)) doc.getText(section).insert(0, text);
    doc.commit();
    this.live.set(visual, { doc, presence: new Map(), state: { author: options.author ?? "Author", lock: null, version: null }, writers: new Set(), nextVersion: 1, canFreeze: options.canFreeze ?? true,
      // A seeded live doc has a Library draft: its gate says so (PlanGateDTO.live), as the daemon's does.
      review: options.plan ? { plan: structuredClone(options.plan), gate: options.plan.gate && { ...structuredClone(options.plan.gate), live: true }, me: options.me ?? "Author" } : undefined });
    // A draft has no gate (plans._gate): a seeded draft's is its version's, for when that is asked again.
    const seeded = this.live.get(visual)!.review;
    if (seeded?.plan.gate && (seeded.plan.phase === "draft" || seeded.plan.phase === "paused")) {
      this.draftGates.set(visual, seeded.plan.gate);
      seeded.plan.gate = null;
    }
    this.setLiveState(visual, {});
    return doc;
  }

  /* A section's live text as the daemon holds it. */
  liveText(visual: string, section: string): string {
    return this.live.get(visual)?.doc.getText(section).toString() ?? "";
  }

  /* A section's presence as the daemon holds it (what a client joining now is sent): key → value. */
  livePresence(visual: string, section: string): Record<string, unknown> {
    return (this.live.get(visual)?.presence.get(section)?.getAllStates() ?? {}) as Record<string, unknown>;
  }

  /* The fake's authenticated account is the author unless seedLive says otherwise. */
  setLiveState(visual: string, state: Partial<LiveDocState>): void {
    const live = this.live.get(visual)!;
    live.state = { ...live.state, ...state };
    if (live.review) {
      const gate = liveReviewGate(live.review.gate, { ...live.state, gate: undefined });
      live.review.plan = { ...live.review.plan, gate };
      live.state = { ...live.state, gate };
    }
    for (const s of this.liveSockets) if (s.authed && !s.closed && s.visual === visual) s.push({ state: live.state });
  }

  liveState(visual: string): LiveDocState {
    return this.live.get(visual)!.state;
  }

  /* A plan's drafts and versions, as the engine keeps them (docs/design/plan-versions.md): ask for
     approval of the draft (it becomes the next version), approve the latest version (once its gate,
     if any, is ready), build it, start a new draft from it (a building version pauses) and discard
     that draft (a paused version resumes at once). Every reply names the plan and its revision. */
  private planVersionRoute(id: string, review: { plan: Plan; gate: Plan["gate"] }, method: string, tail: string, body: Record<string, unknown>): Response | null {
    const plan = review.plan;
    const versions = plan.versions ?? [{ version: null, rev: plan.rev, state: "draft" as const, draft: true }];
    const latest = versions.find((v) => !v.draft) ?? null;
    const frozen = (this.frozenVersions.get(id) ?? new Map<number, Plan>());
    this.frozenVersions.set(id, frozen);
    // A plan seeded with a version out already: that version's text is the plan's as seeded.
    if (latest?.version != null && !frozen.has(latest.version) && !versions[0].draft) frozen.set(latest.version, structuredClone(plan));
    const reply = (next: Plan, more: Record<string, unknown> = {}, changed = true) => {
      review.plan = next;
      if (changed) this.setLiveState(id, {});
      return json({ plan_id: id, rev: review.plan.rev, version: review.plan.version?.version ?? null, phase: review.plan.phase ?? "draft", changed, plan: review.plan, ...more });
    };
    // A step already taken (another window took it) stands: the plan as it is, nothing changed.
    const already = (more: Record<string, unknown> = {}) => reply(plan, more, false);
    // As plans.GATE_SHUT: a version's gate that keeps it from being approved or built.
    const gateShut = !!plan.gate && ["waiting", "changes_requested", "conflict", "refused"].includes(plan.gate.state);
    const draftOpen = !!versions[0]?.draft;
    // A draft has no gate (plans._gate): the version's is kept aside until the next is asked, or the draft discarded.
    const gates = this.draftGates;
    const revs = () => Math.max(plan.rev, ...(plan.revisions ?? []).map((r) => r.rev));
    if (method === "GET" && tail === "versions") return json({ plan_id: id, rev: plan.rev, versions });
    const one = /^versions\/(\d+)$/.exec(tail);
    if (method === "GET" && one) {
      const n = Number(one[1]);
      const text = frozen.get(n);
      const summary = versions.find((v) => v.version === n);
      if (!text || !summary) return error("not_found", "No such version", 404);
      return json({ ...summary, plan_id: id, title: text.title, lede: text.lede, sections: text.sections, markdown: text.markdown, decisions: text.decisions, split: [], ask: text.ask ?? null });
    }
    if (method === "POST" && tail === "versions/ask") {
      if (body.rev !== plan.rev) return error("stale", "The plan revision changed", 409);
      if (plan.phase !== "draft" && plan.phase !== "paused" && plan.phase !== undefined) return error("no_draft", "There is no draft to ask about", 409);
      const n = (latest?.version ?? 0) + 1;
      frozen.set(n, structuredClone(plan));
      const asked = { version: n, rev: plan.rev, state: "asking" as const, latest: true, draft: false };
      const rest = versions.filter((v) => !v.draft).map((v) => ({ ...v, latest: false, state: v.state === "paused" ? v.state : "archived" as const }));
      const paused = plan.paused ? { ...plan.paused, draft_rev: null, ways_out: ["build_next" as const] } : null;
      const gate = gates.get(id) ?? plan.gate;
      gates.delete(id);
      return reply({ ...plan, gate, phase: "asking", version: asked, versions: [asked, ...rest], paused });
    }
    const step = /^versions\/(\d+)\/(approve|build)$/.exec(tail);
    if (method === "POST" && step) {
      const n = Number(step[1]);
      if (!latest || latest.version !== n) return error("not_latest", "Only the latest version can be approved or built", 409);
      if (step[2] === "approve") {
        if (latest.state === "approved") return already({ approved: false });
        if (latest.state !== "asking") return error("decided", `version ${n} is already ${latest.state}`, 409);
        if (gateShut) return error("gate_closed", "The version still needs sign-offs", 409);
        const approved = { ...latest, state: "approved" as const };
        return reply({ ...plan, phase: "approved", version: approved, versions: versions.map((v) => (v === latest ? approved : v)) }, { approved: true });
      }
      if (latest.state === "building") return already({ started: false });
      if (draftOpen) return error("draft_open", "A new draft is open: ask for approval of it, or discard it, first", 409);
      if (latest.state !== "approved") return error("not_approved", "Approve this version before building it", 409);
      if (gateShut) return error("gate_closed", "The version still needs sign-offs", 409);
      const building = { ...latest, state: "building" as const };
      return reply({ ...plan, state: "approved", phase: "building", version: building, paused: null,
        versions: versions.map((v) => (v === latest ? building : v.state === "paused" ? { ...v, state: "archived" as const } : v)) }, { started: true });
    }
    if (tail === "draft" && method === "POST") {
      if (draftOpen || plan.phase === undefined) return already({ draft_rev: plan.rev, paused: plan.phase === "paused", started: false });
      if (plan.state !== "open" && plan.state !== "redirected" && plan.state !== "approved") return error("decided", "This plan is closed; a new draft can't be started on it", 409);
      if (plan.gate) gates.set(id, plan.gate);
      const rev = revs() + 1;
      const revisions = [...(plan.revisions ?? []), { rev, author: "person", source: "draft" as const, at: rev }];
      const draft = { version: null, rev, state: "draft" as const, draft: true };
      if (plan.phase === "building" && latest) {
        const held = { ...latest, state: "paused" as const };
        return reply({ ...plan, gate: null, rev, revisions, state: "open", phase: "paused", version: held, versions: [draft, ...versions.map((v) => (v === latest ? held : v))],
          paused: { draft_rev: rev, version: latest.version!, ways_out: ["build_next", "discard_draft"] } }, { paused: true, draft_rev: rev });
      }
      return reply({ ...plan, gate: null, rev, revisions, phase: "draft", versions: [draft, ...versions] }, { draft_rev: rev });
    }
    if (tail === "draft" && method === "DELETE") {
      const open = versions.find((v) => v.draft);
      if (!open) return error("no_draft", "There is no draft to discard", 409);
      const rest = versions.filter((v) => !v.draft);
      const gate = gates.get(id) ?? plan.gate;
      gates.delete(id);
      const back = latest ? frozen.get(latest.version!) : undefined;
      const text = back ? { title: back.title, lede: back.lede, sections: back.sections, markdown: back.markdown, decisions: back.decisions } : {};
      if (plan.phase === "paused" && latest) {
        const resumed = { ...latest, state: "building" as const };
        return reply({ ...plan, ...text, gate, rev: latest.rev, state: "approved", phase: "building", version: resumed, paused: null,
          versions: rest.map((v) => (v === latest ? resumed : v)) }, { discarded: [open.rev], resumed: true });
      }
      return reply({ ...plan, ...text, gate, rev: latest?.rev ?? plan.rev, phase: latest ? (latest.state as NonNullable<Plan["phase"]>) : "draft", versions: rest }, { discarded: [open.rev] });
    }
    return null;
  }

  /* The HTTP review and live version share one gate: reads cannot resurrect withdrawn sign-offs. */
  /* The Media routes (src/brindle/daemon/routes_media.py), serving the media fixtures. */
  mediaOn = false;
  /* The pictures and videos handed to the engine, as sent. */
  readonly mediaFiles: File[] = [];
  mediaSharing = false;
  mediaToday: TodayData = structuredClone(MEDIA_TODAY);
  mediaReviewData: MediaReviewData = { stories: [], replies: [], held: [] };
  mediaEmailData: EmailData = { accounts: [], providers: [] };
  mediaEmailAudiences: EmailAudiences = { audiences: [], canSegment: false };
  mediaDraftEmail?: (text: string, account: EmailAccount, id: string) => EmailDraft;
  private readonly mediaEmailDrafts = new Map<string, EmailDraft>();
  private readonly mediaReviewDecisions = new Map<string, ReviewDecisionResult>();
  /* What the engine last answered for a review draft: its state is how it ended (scheduled, skipped, ...). */
  mediaReviewDecision(id: string): ReviewDecisionResult | undefined { return this.mediaReviewDecisions.get(id); }
  /* The time chosen for each approved review draft (the engine sends no earlier than it). */
  readonly mediaReviewTimes = new Map<string, string>();
  /* The plans (time, off, account) Change kept, in the order they were kept. */
  readonly mediaReviewPlans: { id: string; at?: string; off?: boolean; accountId?: string }[] = [];
  /* Launches the person made, and stories a source rule holds. */
  mediaLaunches: MadeLaunch[] = [];
  mediaHeldLaunches: StoredLaunch[] = [];
  /* How the engine reads a sentence about a launch (the model's part); unset, it can't read one. */
  mediaTell?: (sentence: string) => TellReply;
  mediaLaunchOfferDecisions: string[] = [];
  mediaInsights: MediaCustomerInsightsDTO = structuredClone(MEDIA_INSIGHTS);
  mediaAnalytics: MediaAnalyticsDTO = structuredClone(MEDIA_ANALYTICS);
  mediaResults: StoredResults = {
    receipts: { dateLabel: "", today: "", sends: [], caps: [], resetAt: "" },
    digest: null,
  };
  mediaNoAccounts = false;     // nothing connected yet: Media opens on Set up
  mediaRules: Record<string, string> = {};
  mediaRuleWrites = 0;
  /* Every PUT of a rule that reached the engine, refused or not. */
  mediaRuleAttempts = 0;
  /* Set up, Pause and Team, as the engine keeps them. Only a fixture harness seeds a pause: the live app starts with none. */
  mediaSetup: SavedSetup = { done: false, accounts: [], sources: [], samples: [], neverSay: [], voice: "", approve: true };
  mediaSetupWrites: unknown[] = [];
  mediaOfficial: OfficialAccount[] | null = null;
  mediaServerIds: Record<string, string> = {};
  mediaOfficialUnavailable = false;
  mediaConnectRoute?: (method: string, path: string, body: Record<string, unknown>) => Response;
  mediaPauses: Record<string, PauseInfo> = {};
  mediaPauseWrites: Record<string, unknown>[] = [];
  mediaPrefs = { mode: "one", askAgain: true };
  mediaTeam: TeamData = structuredClone(MEDIA_TEAM);
  mediaTeamWrites: Record<string, unknown>[] = [];
  mediaOutreach: OutreachData = { replies: [], searches: [], leads: [], prospects: [], pacing: [], setAside: [], closed: [] };
  mediaAutomation: AutomationData & { offers: AutomationOffer[] } = { accounts: [], rules: [], offers: [] };
  mediaResolvedTargets = new Map<string, { action: string; draft?: Draft }>();
  /* The next write of Set up, Pause or Team the engine fails. */
  mediaFailWrites = false;
  mediaAddedSources: MediaSource[] = [];
  /* Pause writes past this many fail: a bulk change that stops part-way. */
  mediaFailPauseAfter: number | null = null;
  mediaCalendar: CalendarData = { today: "2026-12-14", now: "09:00", quiet: null, posts: demoCalendarPosts() };
  private mediaCalendarSequence = 0;
  /* What the post editor reads and asks for: the engine's rules (empty keeps the editor's own), and its rewrites. */
  mediaNetworks: Record<string, unknown> = {};
  mediaAsk: ((text: string, request: string) => string) | null = null;
  mediaSourceDraft: ((id: string) => string) | null = null;
  mediaUnposted = [{ id: "item-blog", sourceId: "blog", sourceName: "Blog", title: "A blog post", date: "2026-12-14", reason: null as string | null }];
  mediaAsks: { text: string; request: string; platform?: string }[] = [];
  /* Each save the calendar took, as the editor sent it. */
  mediaCalendarWrites: { method: string; input: CalendarDraftInput }[] = [];
  private mediaAccountList(): MediaAccount[] {
    const accounts: MediaAccount[] = this.mediaSetup.accounts.length
      ? this.mediaSetup.accounts.map((a) => ({
          id: a.id, platform: a.platform, group: MEDIA_GROUPS[a.platform], name: a.handle, handle: a.handle, state: "connected" as const,
          settings: [{ label: "Posts", value: this.mediaSetup.approve ? "After your OK" : "Straight away" }],
        }))
      : this.mediaNoAccounts ? [] : MEDIA_ACCOUNTS;
    // The server links a row to the account that logged in with its handle, and keeps that link once it's made.
    for (const o of this.mediaOfficial ?? []) {
      if (Object.values(this.mediaServerIds).includes(o.account_id)) continue;
      const row = accounts.find((a) => !this.mediaServerIds[a.id] && a.platform === o.platform
        && a.handle.replace(/^@/, "").toLowerCase() === o.handle.replace(/^@/, "").toLowerCase());
      if (row) this.mediaServerIds[row.id] = o.account_id;
    }
    return accounts.map((a) => ({ ...a, serverId: this.mediaServerIds[a.id] ?? a.serverId,
      state: this.mediaPauses[a.id] ? "paused" as const : a.state }));
  }
  private mediaPauseState(id: string): PauseState {
    const pause = this.mediaPauses[id];
    return { paused: !!pause, ...this.mediaPrefs, ...pause, accountId: id } as PauseState;
  }
  private mediaOnboardingRoute(method: string, path: string, body: Record<string, unknown>): Response | null {
    if (path === "/media/setup") {
      if (method === "GET") return json(this.mediaSetup);
      this.mediaSetupWrites.push(body);
      const accounts = (body.accounts ?? []) as { platform: SavedSetup["accounts"][number]["platform"]; handle: string }[];
      if (this.mediaFailWrites || (accounts.length === 0 && !this.mediaSetup.done)) return error("invalid", "could not save", this.mediaFailWrites ? 500 : 400);
      const slug = (s: string) => s.toLowerCase().replace(/[^a-z0-9]+/g, "-").replace(/^-|-$/g, "");
      this.mediaSetup = {
        done: true,
        accounts: accounts.length ? accounts.map((a) => ({ id: `${a.platform}-${slug(a.handle)}`, platform: a.platform, handle: a.handle })) : this.mediaSetup.accounts,
        sources: ((body.sources ?? []) as { kind: SavedSetup["sources"][number]["kind"]; name: string }[]).map((s) => ({ id: `src-${slug(s.name)}`, ...s })),
        samples: body.samples as string[], neverSay: body.neverSay as string[], voice: body.voice as SavedSetup["voice"], approve: body.approve === true,
      };
      return json(this.mediaSetup);
    }
    const pause = /^\/media\/accounts\/([^/]+)\/pause$/.exec(path);
    if (pause) {
      const id = decodeURIComponent(pause[1]);
      if (!this.mediaAccountList().some((a) => a.id === id)) return error("not_found", "no such account", 404);
      if (method === "PUT") {
        this.mediaPauseWrites.push({ id, ...body });
        if (this.mediaFailWrites || (this.mediaFailPauseAfter !== null && this.mediaPauseWrites.length > this.mediaFailPauseAfter)) {
          return error("internal", "could not save", 500);
        }
        if (body.paused === true) this.mediaPauses[id] ??= manualPause(id, "Sam Ortiz");
        else {
          delete this.mediaPauses[id];
          this.mediaPrefs = { mode: String(body.mode ?? this.mediaPrefs.mode), askAgain: body.askAgain !== false };
        }
      }
      return json(this.mediaPauseState(id));
    }
    if (path === "/media/team" && method === "GET") return json(this.mediaTeam);
    const role = /^\/media\/team\/([^/]+)\/role$/.exec(path);
    if (role || path === "/media/team/invites" || path === "/media/team/coverage") {
      this.mediaTeamWrites.push({ path, ...body });
      if (this.mediaFailWrites) return error("internal", "could not save", 500);
      const team = this.mediaTeam;
      if (role) team.people = team.people.map((p) => (p.id === role[1] ? { ...p, role: body.role as Person["role"] } : p));
      else if (path === "/media/team/invites") {
        team.people.push({ id: `inv-${team.people.length}`, name: String(body.email), note: "Invite pending", role: "Viewer", pending: true });
      } else {
        const person = team.people.find((p) => p.id === body.personId);
        const fits = body.choice === "approver" ? person?.role === "Approver" && !person.pending && !person.away
          : body.choice === "phone" ? person?.role === "Owner" : body.personId == null;
        if (!fits) return error("invalid", "that person can't cover this launch that way", 400);
        team.coverage = { launchId: String(body.launchId), choice: body.choice as LaunchChoice["id"], personId: (body.personId as string | null) ?? null, eligible: true };
      }
      return json(team);
    }
    return null;
  }
  private mediaOutreachRoute(method: string, path: string, body: Record<string, unknown>): Response | null {
    if (method === "GET" && path === "/media/outreach") {
      return json(this.mediaOn ? this.mediaOutreach
        : { replies: [], searches: [], leads: [], prospects: [], pacing: [], setAside: [], closed: [] });
    }
    if (method === "GET" && path === "/media/automation") {
      return json(this.mediaOn ? this.mediaAutomation : { accounts: [], rules: [], offers: [] });
    }
    const target = method === "POST" && /^\/media\/outreach\/targets\/([^/]+)\/decision$/.exec(path);
    const rule = method === "PUT" && /^\/media\/automation\/rules\/([^/]+)$/.exec(path);
    const offer = method === "POST" && /^\/media\/automation\/offers\/([^/]+)\/decision$/.exec(path);
    if (!target && !rule && !offer) return null;
    if (!this.mediaOn) return error("conflict", "Media is off", 409);
    if (this.mediaFailWrites) return error("internal", "could not save", 500);
    if (target) {
      const id = decodeURIComponent(target[1]);
      const match = (item: { id: string; target?: string }) => (item.target ?? item.id) === id;
      const data = this.mediaOutreach;
      const hit = [...data.replies, ...data.leads, ...data.prospects].find(match);
      if (this.mediaResolvedTargets.has(id)) return error("conflict", "target already resolved", 409);
      if (!hit) return error("not_found", "no such target", 404);
      if (hit.draft?.revision !== body.revision) return error("conflict", "draft has changed", 409);
      const action = String(body.action);
      if (!["approve", "edit", "skip", "sent"].includes(action)) return error("invalid", "invalid action", 400);
      if (action === "sent" && !hit.draft?.youSend) return error("conflict", "not a handoff", 409);
      const draft = hit.draft && { ...hit.draft };
      if (draft && typeof body.text === "string" && draft.text !== body.text) {
        draft.text = body.text;
        draft.revision = (draft.revision ?? 0) + 1;
      }
      if (draft?.youSend && (action === "edit" || action === "approve")) {
        for (const item of [...data.replies, ...data.leads, ...data.prospects].filter(match)) item.draft = draft;
        return json(data);
      }
      this.mediaResolvedTargets.set(id, { action, draft });
      if (action === "skip" && data.leads.some(match)) {
        data.setAside.push({ id, who: hit.who, line: hit.post ?? "", when: hit.when, note: "Skipped" });
      }
      const unresolved = (item: { id: string; target?: string }) => !match(item);
      data.replies = data.replies.filter(unresolved);
      data.leads = data.leads.filter(unresolved);
      data.prospects = data.prospects.filter(unresolved);
      return json(data);
    }
    if (rule) {
      const item = this.mediaAutomation.rules.find((r) => r.id === decodeURIComponent(rule[1]));
      if (!item) return error("not_found", "no such rule", 404);
      if (typeof body.enabled !== "boolean") return error("invalid", "expected enabled", 400);
      item.state = body.enabled ? "on" : "off";
    } else if (offer) {
      const item = this.mediaAutomation.offers.find((o) => o.id === decodeURIComponent(offer[1]));
      if (!item) return error("not_found", "no such offer", 404);
      if (body.decision === "accepted") {
        const account = this.mediaAutomation.accounts.find((a) => a.name === item.handle && a.platform === item.platform);
        if (!account) return error("conflict", "offer's account is missing", 409);
        this.mediaAutomation.rules.push({ id: "offer:" + item.id, account: account.id, group: item.rule_group,
          name: item.rule_name, applies: item.rule_applies, week: null, state: "on" });
      } else if (body.decision !== "declined") {
        return error("invalid", "invalid decision", 400);
      }
      this.mediaAutomation.offers = this.mediaAutomation.offers.filter((o) => o !== item);
      this.publish("inbox.changed", {});
    }
    return json(this.mediaAutomation);
  }

  private mediaEmailRoute(method: string, path: string, body: Record<string, unknown>): Response | null {
    if (!path.startsWith("/media/email")) return null;
    if (method === "GET" && path === "/media/email") {
      return json(this.mediaOn ? this.mediaEmailData : { ...this.mediaEmailData, accounts: [] });
    }
    if (!this.mediaOn) return error("conflict", "Media is off", 409);
    if (method === "GET" && /^\/media\/email\/accounts\/[^/]+\/audiences$/.test(path)) return json(this.mediaEmailAudiences);
    if (method === "POST" && path === "/media/email/versions") {
      const account = this.mediaEmailData.accounts.find((item) => item.id === body.accountId && item.state === "connected");
      if (!account || !this.mediaDraftEmail) return error("conflict", "Connect an email tool", 409);
      const story = body.kind === "story"
        ? this.mediaReviewData.stories.find((item) => item.versions.some((v) => v.draftId === body.parentId && v.revision === body.revision))
        : undefined;
      const post = body.kind === "post"
        ? this.mediaCalendar.posts.find((item) => item.id === body.parentId && item.revision === body.revision)
        : undefined;
      const parent = story ?? post;
      if (!parent) return error("conflict", "The post has changed", 409);
      if (parent.email && parent.email.state !== "skipped") return json(parent.email);
      const text = story?.versions.find((v) => v.draftId === body.parentId)?.text ?? post?.text ?? "";
      const id = `email-${body.kind}-${parent.id}`;
      const draft = this.mediaDraftEmail(text, account, id);
      draft.revision = (this.mediaEmailDrafts.get(id)?.revision ?? 0) + 1;
      parent.email = draft;
      this.mediaEmailDrafts.set(id, draft);
      return json(draft);
    }
    const match = /^\/media\/email\/drafts\/([^/]+)(?:\/(decision))?$/.exec(path);
    if (!match) return null;
    const id = decodeURIComponent(match[1]);
    const story = this.mediaReviewData.stories.find((item) => item.email?.id === id);
    const draft = this.mediaEmailDrafts.get(id) ?? story?.email ?? this.mediaReviewData.emails?.find((item) => item.id === id);
    if (!draft) return error("not_found", "No such email", 404);
    if (method === "GET" && !match[2]) return json(draft);
    if (method !== "POST" || !match[2]) return null;
    if (draft.revision !== body.revision) return error("conflict", "The email has changed", 409);
    if (body.action === "skip") {
      draft.state = "skipped";
      if (story) delete story.email;
      for (const post of this.mediaCalendar.posts) if (post.email?.id === id) delete post.email;
    } else if (body.action === "approve") {
      this.scheduleMediaEmail(draft);
    } else if (body.action === "edit") {
      if (typeof body.subject === "string") draft.subject = body.subject;
      if (typeof body.previewText === "string") draft.previewText = body.previewText;
      if (Array.isArray(body.blocks)) draft.blocks = body.blocks;
      draft.revision += 1;
    } else if (body.action === "plan" && typeof body.at === "string") {
      draft.at = body.at;
      draft.revision += 1;
    } else {
      return error("invalid", "Give an email decision", 400);
    }
    this.mediaEmailDrafts.set(id, draft);
    return json(draft);
  }

  private scheduleMediaEmail(draft: EmailDraft): void {
    draft.state = "scheduled";
    draft.dueAt = draft.at;
    draft.delivery = "queued";
    this.mediaEmailDrafts.set(draft.id, draft);
  }

  private mediaRoute(method: string, path: string, body: Record<string, unknown>, _query: Record<string, string>): Response | null {
    if (!path.startsWith("/media/")) return null;
    if (path === "/media/switch") {
      if (method === "PUT" && this.mediaOn !== (body.enabled === true)) {
        this.mediaOn = body.enabled === true;
        this.publish("inbox.changed", {});
      }
      return json(method === "PUT" ? { enabled: this.mediaOn } : { enabled: this.mediaOn, available: true });
    }
    if (method === "GET" && path === "/media/server/session") {
      return json({ available: false, connected: false, enabled: this.mediaOn });      // names no store
    }
    if (method === "GET" && path === "/media/release-link") {
      return json({ available: true, connected: false, baseUrl: "https://encore.getbrindle.io",
        repos: [], failure: null, failureKind: null, keychainFailed: false });
    }
    if (path === "/media/settings") {
      if (method === "PUT") {
        if (!this.mediaOn) return error("forbidden", "Media is off", 403);
        if (this.mediaFailWrites) return error("internal", "could not save", 500);
        this.mediaSharing = body.share_anonymous_results === true;
      }
      return json({ share_anonymous_results: this.mediaOn && this.mediaSharing });
    }
    if (path === "/media/today") return json(this.mediaToday);
    if (method === "POST" && path === "/media/today/draft") {
      if (!this.mediaOn || this.mediaFailWrites) return error("conflict", "Media drafting is unavailable", 409);
      this.mediaToday.issues = this.mediaToday.issues?.filter((issue) => issue.kind !== "drafting");
      return json({ ok: true });
    }
    if (path === "/media/accounts") return json({ accounts: this.mediaAccountList() });
    if (path === "/media/connect/accounts") {
      if (this.mediaOfficialUnavailable) return error("unavailable", "Could not list accounts", 503);
      return json({ accounts: this.mediaOfficial ?? this.mediaAccountList()
        .filter((a) => a.state === "connected" || a.state === "paused" || a.state === "reconnect")
        .map((a) => ({ account_id: a.id, platform: a.platform, handle: a.handle,
          status: a.state === "reconnect" ? "needs_reconnect" : "connected" })) });
    }
    if (path.startsWith("/media/connect/")) return this.mediaConnectRoute?.(method, path, body) ?? error("signed_out", "Sign in first", 403);
    const onboarding = this.mediaOnboardingRoute(method, path, body);
    if (onboarding) return onboarding;
    const email = this.mediaEmailRoute(method, path, body);
    if (email) return email;

    /* BEGIN Media Review. */
    if (method === "GET" && path === "/media/review") {
      return json(this.mediaOn ? this.mediaReviewData : { stories: [], replies: [], held: [] });
    }
    if (method === "POST" && path === "/media/review/story/decision") {
      if (!this.mediaOn || this.mediaFailWrites) return error("conflict", "The review is unavailable", 409);
      const choice = body.email as { id: string; revision: number };
      const versions = body.versions as { id: string; revision: number; action: string; at?: string }[];
      const story = this.mediaReviewData.stories.find((item) => item.email?.id === choice.id);
      const email = story?.email;
      if (!story || !email || email.revision !== choice.revision || !versions.every(
        (write) => story.versions.some((v) => v.draftId === write.id && v.revision === write.revision)
          && ["approve", "skip"].includes(write.action),
      )) return error("conflict", "The story has changed", 409);
      this.scheduleMediaEmail(email);
      delete story.email;
      const results = versions.map((write): ReviewDecisionResult => {
        const scheduled = write.action === "approve";
        const result = { draftId: write.id, revision: write.revision, state: scheduled ? "scheduled" : "skipped",
          deliveryId: scheduled ? `delivery-${write.id}` : null };
        if (scheduled && write.at) this.mediaReviewTimes.set(write.id, write.at);
        this.mediaReviewDecisions.set(write.id, result);
        return result;
      });
      story.versions = story.versions.filter((v) => !versions.some((write) => write.id === v.draftId));
      this.mediaReviewData.stories = this.mediaReviewData.stories.filter((item) => item.versions.length);
      return json({ versions: results });
    }
    const decision = /^\/media\/review\/drafts\/([^/]+)\/decision$/.exec(path);
    if (method === "POST" && decision) {
      if (!this.mediaOn) return error("conflict", "Media is off", 409);
      if (this.mediaFailWrites) return error("internal", "could not save", 500);
      const id = decodeURIComponent(decision[1]);
      const { stories, replies, held } = this.mediaReviewData;
      const story = stories.find((item) => item.versions.some((version) => version.draftId === id));
      const version = story?.versions.find((item) => item.draftId === id);
      const reply = replies.find((item) => item.id === id);
      const hold = held.find((item) => item.id === id);
      const draft = version ?? reply ?? hold;
      const previous = this.mediaReviewDecisions.get(id);
      if (body.action === "approve" && previous?.revision === body.revision
        && (previous?.state === "scheduled" || previous?.state === "you_send")) return json(previous);
      if (!draft || draft.revision !== body.revision) return error("conflict", "The draft has changed", 409);
      const result: ReviewDecisionResult = { draftId: id, revision: draft.revision, state: hold ? "held" : "awaiting_approval", deliveryId: null };
      if (body.action === "plan" && version) {
        // what Change decided is kept on the version, as the engine keeps it
        const plan = { ...(body.at ? { at: body.at as string } : {}), ...(body.off ? { off: true } : {}) };
        version.plan = Object.keys(plan).length ? plan : undefined;
        if (typeof body.accountId === "string") version.accountId = body.accountId;
        if (Array.isArray(body.media)) version.media = body.media as typeof version.media;
        if (typeof body.title === "string") version.title = body.title;
        // as the engine does, a plan is a new revision: an approval from a window that showed the old one is refused
        result.revision = ++version.revision;
        this.mediaReviewPlans.push({ id, ...plan, accountId: version.accountId });
      } else if (body.action === "edit" && typeof body.text === "string") {
        // the engine refuses words over the network's limit
        if (version && body.text.length > version.limit) return error("conflict", "The post is over the limit", 409);
        if ((reply ? reply.draft : draft.text) !== body.text) {
          if (reply) reply.draft = body.text;
          else draft.text = body.text;
          result.revision = ++draft.revision;
        }
      } else if (body.action === "approve" || body.action === "skip" || body.action === "hold") {
        if (body.action === "approve" && version?.plan?.off) return error("conflict", "This network is switched off for this post", 409);
        // the engine approves a post with the picture, video and title its network needs, as it was last kept
        if (body.action === "approve" && version && ["instagram", "tiktok", "youtube"].includes(version.platform)
          && (!version.media?.length || (version.platform === "youtube" && !version.title))) return error("conflict", "This post is missing its picture or title", 409);
        result.state = body.action === "approve" ? reply ? "you_send" : "scheduled" : body.action === "skip" ? "skipped" : "held";
        const chosen = typeof body.at === "string" ? body.at : version?.plan?.at;
        if (body.action === "approve" && chosen) this.mediaReviewTimes.set(id, chosen);
        if (result.state === "scheduled") result.deliveryId = `delivery-${id}`;
        if (result.state === "held" && !hold) {
          result.revision = ++draft.revision;
          held.push({ id, revision: draft.revision, text: reply?.draft ?? draft.text,
            reasons: [], title: story?.title ?? "Reply", platform: draft.platform, limit: version?.limit ?? 280 });
        }
        if (result.state === "you_send" && reply) {
          reply.copy = reply.draft;
          delete reply.draft;
        } else {
          this.mediaReviewData.replies = replies.filter((item) => item.id !== id);
        }
        if (result.state !== "held") this.mediaReviewData.held = held.filter((item) => item.id !== id);
        if (story) {
          story.versions = story.versions.filter((item) => item.draftId !== id);
          this.mediaReviewData.stories = stories.filter((item) => item.versions.length);
        }
      } else {
        return error("invalid", "Give a review action", 400);
      }
      this.mediaReviewDecisions.set(id, result);
      return json(result);
    }
    /* END Media Review. */

    /* BEGIN Media Calendar and Drafts. */
    if (method === "GET" && path === "/media/calendar") {
      const accounts = this.mediaAccountList().map(({ id, platform, handle, name, followers }) => ({ id, platform, handle, name, followers }));
      return json({ ...this.mediaCalendar, accounts: this.mediaOn ? accounts : [], posts: this.mediaOn ? this.mediaCalendar.posts : [] });
    }
    const composition = /^\/media\/calendar\/drafts\/([^/]+)$/.exec(path);
    if ((method === "POST" && path === "/media/calendar/drafts") || (composition && ["PUT", "DELETE"].includes(method))) {
      if (!this.mediaOn) return error("conflict", "Media is off", 409);
      if (this.mediaFailWrites) return error("internal", "Calendar unavailable", 500);
      const posts = this.mediaCalendar.posts;
      const id = composition ? decodeURIComponent(composition[1]) : `composition-${++this.mediaCalendarSequence}`;
      const existing = posts.find((post) => post.id === id);
      if (composition && existing?.revision === undefined) return error("not_found", "No such composition", 404);
      if (existing && (existing.revision !== body.revision || existing.status === "sent" || existing.locked)) {
        return error("conflict", "Composition changed or already went out", 409);
      }
      if (method === "DELETE") {
        this.mediaCalendar.posts = posts.filter((post) => post.id !== id);
        return json({ removed: id });
      }
      const input = body as unknown as CalendarDraftInput;
      const accounts = this.mediaAccountList();
      const slots = input.slots.flatMap(({ accountId, dueAt }) => {
        const account = accounts.find((a) => a.id === accountId);
        return account ? [{ platform: account.platform, time: dueAt ? new Date(dueAt).toTimeString().slice(0, 5) : "" }] : [];
      });
      if (slots.length !== input.slots.length || (input.status === "scheduled" && !slots.length && !input.email)) {
        return error("invalid", "Invalid account slots", 400);
      }
      if (!existing && input.unposted && posts.some((post) => post.sourceItemIds?.some((item) => input.sourceItemIds?.includes(item)))) {
        return error("conflict", "There is already a post, draft or email about this.", 409);
      }
      const generated = previewText(input.text, input.openings, input.opening, input.customOpening);
      const fallback = slots.map(({ platform }) => input.edits?.[platform] ?? generated).find((text) => text.trim())
        ?? (generated || Object.values(input.edits ?? {}).find((text) => text.trim()));
      const post = {
        ...composePost(existing, {
          ...input, link: input.link ?? "", fallback,
        }, input.status, this.mediaCalendar.today, id),
        kind: input.link ? "link" as const : "text" as const, date: input.date, slots,
        revision: (existing?.revision ?? 0) + 1, accountSlots: input.slots,
        media: input.media?.length ? input.media : undefined, postTitle: input.postTitle || undefined,
        thread: input.thread?.length ? input.thread : undefined, wants: input.wants,
        sourceItemIds: input.sourceItemIds ?? existing?.sourceItemIds,
        sourceRules: existing?.sourceRules ?? input.sourceRules,
      };
      if (input.status === "scheduled" && input.email) {
        if (!post.email || post.email.id !== input.email.id || post.email.revision !== input.email.revision) {
          return error("conflict", "The email has changed", 409);
        }
        this.scheduleMediaEmail(post.email);
      }
      this.mediaCalendarWrites.push({ method, input });
      this.mediaCalendar.posts = [...posts.filter((p) => p.id !== id), post];
      return json(post);
    }
    if (method === "GET" && path === "/media/networks") return json({ networks: this.mediaNetworks });
    if (method === "POST" && path === "/media/files") {
      if (!this.mediaOn) return error("conflict", "Media is off", 409);
      const file = body as unknown as File;
      this.mediaFiles.push(file);
      const kind = file.type.startsWith("video/") ? "video" : "image";
      return json({ url: `brindle-file:${this.mediaFiles.length}.${kind === "video" ? "mp4" : "png"}`, kind });
    }
    if (method === "GET" && path === "/media/composer/unposted") return json({ items: this.mediaUnposted.filter(
      (item) => !this.mediaCalendar.posts.some((post) => post.sourceItemIds?.includes(item.id)),
    ) });
    if (method === "POST" && /^\/media\/sources\/[^/]+\/draft$/.test(path)) {
      if (!this.mediaOn) return error("conflict", "Media is off", 409);
      const id = decodeURIComponent(path.split("/")[3]);
      const item = typeof body.itemId === "string" ? body.itemId : `item-${id}`;
      return this.mediaSourceDraft
        ? json({ text: this.mediaSourceDraft(id), sourceItemIds: [item], sourceRules: { [item]: null } })
        : error("unavailable", "Media could not draft from that just now", 503);
    }
    if (method === "POST" && path === "/media/composer/ask") {
      if (!this.mediaOn) return error("conflict", "Media is off", 409);
      const asked = body as { text: string; request: string; platform?: string };
      this.mediaAsks.push(asked);
      return this.mediaAsk ? json({ text: this.mediaAsk(asked.text, asked.request) }) : error("unavailable", "Media could not change the post just now", 503);
    }
    /* END Media Calendar and Drafts. */

    /* BEGIN Media Outreach, Replies and Automation. */
    const outreach = this.mediaOutreachRoute(method, path, body);
    if (outreach) return outreach;
    /* END Media Outreach, Replies and Automation. */

    /* BEGIN Media Launch and Results. */
    if (method === "GET" && path === "/media/launches") {
      return json({ launches: this.mediaOn ? this.mediaLaunches : [] });
    }
    if (method === "GET" && path === "/media/launches/held") {
      return json({ launches: this.mediaOn ? this.mediaHeldLaunches : [] });
    }
    if (method === "POST" && path === "/media/launches/tell") {
      if (!this.mediaOn) return error("conflict", "Media is off", 409);
      return this.mediaTell ? json(this.mediaTell(String(body.sentence))) : error("unavailable", "Media couldn't read that just now", 503);
    }
    if (method === "POST" && path === "/media/launches") {
      if (!this.mediaOn) return error("conflict", "Media is off", 409);
      const fields = body as unknown as LaunchFields & { offerId?: string };
      const made: MadeLaunch = {
        id: `launch-${this.mediaLaunches.length + 1}`, revision: 1, name: fields.name, launchAt: fields.launchAt,
        dateLabel: new Date(fields.launchAt).toDateString(), about: fields.about, pageUrl: fields.pageUrl || null,
        hold: fields.hold, holdUntil: fields.holdUntil, pageLive: false, networks: fields.networks, state: "running", endedAt: null,
        origin: fields.offerId ? "offer" : "made", holding: false, nextCheckAt: null, posts: [], emails: [],
      };
      this.mediaLaunches = [...this.mediaLaunches, made];
      if (fields.offerId) this.mediaToday.launchOffers = this.mediaToday.launchOffers?.filter((offer) => offer.id !== fields.offerId);
      return json(made);
    }
    const offer = path.match(/^\/media\/launch-offers\/([^/]+)$/);
    if (method === "POST" && offer) {
      if (!this.mediaOn) return error("conflict", "Media is off", 409);
      this.mediaLaunchOfferDecisions.push(offer[1]);
      this.mediaToday.launchOffers = this.mediaToday.launchOffers?.filter((entry) => entry.id !== offer[1]);
      return json({ offers: this.mediaToday.launchOffers ?? [] });
    }
    if (method === "GET" && path === "/media/insights") return json(this.mediaInsights);
    if (method === "GET" && path === "/media/analytics") return json(this.mediaAnalytics);
    if (method === "GET" && path === "/media/results") {
      return json(this.mediaOn ? this.mediaResults : {
        receipts: { ...this.mediaResults.receipts, sends: [], caps: [] }, digest: null,
      });
    }
    const launchAction = path.match(/^\/media\/launches\/([^/]+)\/(check|release)$/);
    if (method === "POST" && launchAction) {
      if (!this.mediaOn) return error("conflict", "Media is off", 409);
      const id = launchAction[1];
      const launch = this.mediaHeldLaunches.find((entry) => entry.id === id);
      if (!launch) return error("not_found", "No such launch", 404);
      const changed = launchAction[2] === "release" ? { ...releaseLaunch(launch), id } : launch;
      changed.release = { ...changed.release, ...checkedAt(Date.now()) };
      this.mediaHeldLaunches = this.mediaHeldLaunches.map((entry) => entry.id === id ? changed : entry);
      return json(changed);
    }
    const reconciliation = path.match(/^\/media\/results\/receipts\/([^/]+)\/reconciliation$/);
    if (method === "PUT" && reconciliation) {
      if (!this.mediaOn) return error("conflict", "Media is off", 409);
      const send = this.mediaResults.receipts.sends.find((entry) => entry.id === reconciliation[1]);
      if (!send) return error("not_found", "No such receipt", 404);
      if (send.state !== "unclear" || send.dryRun) return error("conflict", "Receipt is already resolved", 409);
      if (body.answer === "page") {
        const url = typeof body.link === "string" ? normalizePostUrl(body.link) : null;
        if (!url) return error("invalid", "Invalid post link", 400);
        send.state = "sent";
        send.url = url;
      } else if (body.answer === "missing") send.state = "held";
      else if (body.answer !== "unsure") return error("invalid", "Invalid answer", 400);
      return json({ state: send.state, url: send.url });
    }
    const digestState = path.match(/^\/media\/results\/digest\/([^/]+)$/);
    if (method === "PUT" && digestState) {
      if (!this.mediaOn) return error("conflict", "Media is off", 409);
      const digest = this.mediaResults.digest;
      if (!digest || digest.week !== digestState[1]) return error("not_found", "No such digest", 404);
      if ("read" in body && typeof body.read !== "boolean") return error("invalid", "Invalid read state", 400);
      if ("decision" in body && body.decision !== "taken" && body.decision !== "left" && body.decision !== null) {
        return error("invalid", "Invalid digest decision", 400);
      }
      if (typeof body.read === "boolean") digest.read = body.read;
      if (body.decision === "taken" || body.decision === "left" || body.decision === null) digest.decision = body.decision;
      return json({ read: digest.read, decision: digest.decision });
    }
    /* END Media Launch and Results. */

    if (path === "/media/sources" && method === "POST") {
      if (!this.mediaOn) return error("conflict", "Media is off", 409);
      if (this.mediaFailWrites) return error("internal", "could not save", 500);
      const name = String(body.address ?? "").trim();
      if (!/^(https?:\/\/)?[^\s/]+\.[^\s/]+/.test(name)) return error("invalid", "that isn't a public web address", 400);
      const held = [...MEDIA_SOURCES.sources, ...this.mediaAddedSources].find((s) => s.name === name);
      if (held) return json(held);
      const added: MediaSource = { id: `added-${this.mediaAddedSources.length}`, name, detail: "0 items read", kind: "site",
        visibility: "public", rule: "Post about anything public" };
      this.mediaAddedSources.push(added);
      return json(added);
    }
    if (path === "/media/sources") {
      return json({ ...MEDIA_SOURCES, sources: [...MEDIA_SOURCES.sources, ...this.mediaAddedSources].map((s) => ({ ...s, rule: this.mediaRules[s.id] ?? s.rule })) });
    }
    const rule = /^\/media\/sources\/([^/]+)\/rule$/.exec(path);
    if (rule && method === "PUT") {
      // The engine trims what it is given and refuses a write based on a rule it no longer holds.
      const held = this.mediaRules[rule[1]] ?? MEDIA_SOURCES.sources.find((s) => s.id === rule[1])?.rule;
      this.mediaRuleAttempts++;
      if (typeof body.was === "string" && body.was !== held) return error("conflict", "the rule changed since it was read", 409);
      this.mediaRuleWrites++;
      this.mediaRules[rule[1]] = String(body.rule).trim();
      return json({ id: rule[1], rule: this.mediaRules[rule[1]] });
    }
    return null;
  }

  private liveReviewRoute(method: string, path: string, body: Record<string, unknown>): Response | null {
    if (method === "GET" && path === "/library/people") {
      const review = [...this.live.values()].find((live) => live.review)?.review;
      return review ? json({ people: [], me: review.me }) : null;
    }
    const route = /^\/(plans|shared-designs)\/([^/]+)(?:\/(.*))?$/.exec(path);
    if (!route) return null;
    const live = this.live.get(route[2]);
    const review = live?.review;
    if (!live || !review) return null;
    const result = () => route[1] === "plans" ? review.plan : { ...review.plan, me: review.me, author: live.state.author,
      can_comment: true, can_suggest: true, can_sign_off: true, signed_off: live.state.version?.signOffs.includes(review.me) ?? false };
    if ((method === "GET" && !route[3]) || (method === "POST" && route[3] === "sync")) return json(result());
    // A version's text is frozen (plan_docs.require_draft): an edit, an accepted suggestion or a restore waits for a new draft.
    const frozenText = review.plan.phase === "asking" || review.plan.phase === "approved" || review.plan.phase === "building";
    if (route[1] === "plans" && method === "POST" && frozenText && (route[3] === "edit" || route[3] === "restore" || /^threads\/\d+\/accept$/.test(route[3] ?? "")))
      return error("frozen", `This is version ${review.plan.version?.version}, frozen for approval; start a new draft to change it`, 409);
    if (route[1] === "plans" && (route[3] === "draft" || route[3]?.startsWith("versions"))) return this.planVersionRoute(route[2], review, method, route[3], body);
    if (method !== "POST") return null;
    if (route[1] === "plans" && route[3] === "approval/withdraw") {
      if (!review.gate || body.rev !== review.plan.rev) return error("stale", "The plan revision changed", 409);
      const gate = { ...review.gate, approval_held: null };
      review.gate = gate;
      this.setLiveState(route[2], {});
      return json(result());
    }
    if (route[3] === "sign-off" || route[3] === "sign-offs" || route[3] === "decide") {
      const version = live.state.version;
      if (!version || body.version !== version.id || body.rev !== review.plan.rev || live.state.lock !== "sign_off") return error("stale", "This live version is no longer in review", 409);
      if (route[3] === "decide") {
        if (body.approved && review.gate?.can_hold_approval && review.plan.gate?.state === "waiting") {
          review.gate = { ...review.gate, approval_held: { rev: review.plan.rev, waiting_on: review.plan.gate.waiting_on ?? [] } };
          this.setLiveState(route[2], {});
          return json(result());
        }
        if (body.approved && review.plan.gate?.state !== "ready") return error("gate_closed", "The live version still needs sign-offs", 409);
        review.plan = { ...review.plan, state: body.approved ? "approved" : "redirected" };
      } else {
        const row = review.plan.gate?.reviewers?.find((r) => r.sub === review.me);
        if (!row) return error("forbidden", "This account is not a reviewer", 403);
        this.setLiveState(route[2], { version: { ...version, signOffs: [...new Set([...version.signOffs, review.me])] } });
      }
      return json(result());
    }
    return null;
  }

  joinLive(socket: FakeLiveSocket, frame: string): void {
    if (frame !== this.token) {
      socket.close(WS_UNAUTHORIZED);
      return;
    }
    const live = this.live.get(socket.visual);
    if (!live) {
      socket.close(4404);
      return;
    }
    socket.authed = true;
    // The number this window writes under, as the daemon lends one from the server relay's: past
    // 2**53, so only a string carries it whole. Held back: {"peer": null} until lendLivePeers().
    if (!this.holdLivePeers) socket.peer = String(this.nextLivePeer++);
    socket.push({ peer: socket.peer });
    socket.push({ state: live.state });
    socket.push({ update: toBase64(live.doc.export({ mode: "snapshot" })) });
    for (const [section, store] of live.presence) socket.push({ awareness: toBase64(store.encodeAll()), section });
  }

  relayLive(from: FakeLiveSocket, frame: string): void {
    const live = this.live.get(from.visual);
    if (!live) return;
    const said = JSON.parse(frame) as { update?: string; awareness?: string; section?: string; freeze?: boolean; reopen?: boolean; refresh?: boolean };
    if (said.refresh) {     // a window's person signed off: the version, as the review has it now, to every window
      this.liveRefreshes++;
      this.setLiveState(from.visual, {});
      return;
    }
    if (said.freeze || said.reopen) {
      if (!live.canFreeze) {    // as the daemon answers a Freeze or Reopen the Library refused: to the asking window
        from.push({ refused: { action: said.freeze ? "freeze" : "reopen", reason: "only the design's author can freeze its draft" } });
        return;
      }
      if (said.freeze && !live.state.lock) this.setLiveState(from.visual, {
        lock: "sign_off",
        version: { id: live.nextVersion++, approvalNumber: live.review?.plan.version?.version ?? null, writers: [...live.writers], signOffs: [], snapshot: toBase64(live.doc.export({ mode: "snapshot" })) },
      });
      else if (said.reopen && live.state.lock === "sign_off") this.setLiveState(from.visual, { lock: null, version: null });
      return;
    }
    if (said.update !== undefined) {
      if (live.state.lock === "sign_off" || (live.state.lock === "author_offline" && !live.canFreeze)) return;
      const bytes = fromBase64(said.update);
      // As the server's relay does: a change under any number but the one lent is refused.
      const writers = [...decodeImportBlobMeta(bytes, true).partialEndVersionVector.toJSON().keys()];
      if (writers.some((peer) => peer !== from.peer)) {
        this.liveRefused.push(...writers.filter((peer) => peer !== from.peer));
        return;
      }
      live.doc.import(bytes);
      for (const name of from.writers) live.writers.add(name);
    }
    else if (said.awareness !== undefined && said.section !== undefined) {
      const store = live.presence.get(said.section) ?? new EphemeralStore(30_000);
      live.presence.set(said.section, store);
      store.apply(fromBase64(said.awareness));
      const sent = new EphemeralStore(30_000);
      sent.apply(fromBase64(said.awareness));
      for (const user of Object.values(sent.getAllStates())) {
        if (user && typeof user === "object" && "name" in user && typeof user.name === "string") from.writers.add(user.name);
      }
      sent.destroy();
    } else return;
    for (const s of this.liveSockets) if (s !== from && s.authed && !s.closed && s.visual === from.visual) s.push(said);
  }

  connect = (url: string): FakeSocket | FakeLiveSocket => {
    const live = /^\/v1\/visuals\/([^/]+)\/live$/.exec(new URL(url).pathname);
    if (live) {
      const socket = new FakeLiveSocket(this, decodeURIComponent(live[1]));
      this.liveSockets.push(socket);
      if (this.dead) socket.close(1006);
      return socket;
    }
    const socket = new FakeSocket(this, url);
    this.sockets.push(socket);
    // Dead: the connection is refused (closed before it opens, as the shell's 1006 says).
    if (this.dead) socket.close(1006);
    return socket;
  };

  authenticate(socket: FakeSocket, frame: string): void {
    if (frame !== this.token) {
      socket.close(WS_UNAUTHORIZED);
      return;
    }
    socket.authed = true;
    for (const m of this.replay(socket)) socket.deliver(m);
  }

  private replay(socket: FakeSocket): StreamMessage[] {
    const since = socket.since;
    const newest = this.events.at(-1)?.id ?? 0;
    const oldest = this.events[0]?.id;
    const gap =
      since > newest ||
      (since > 0 && oldest !== undefined && oldest > since + 1) ||
      (since === 0 && oldest !== undefined && oldest > 1);
    if (gap) return [{ type: "resnapshot", reason: "events_lost" }];
    return this.events.filter((e) => e.id > since && this.matches(socket, e));
  }

  private matches(socket: FakeSocket, event: BusEvent): boolean {
    return socket.repo === null || event.repo_root === socket.repo;
  }

  /* GET /doc-format (brindle.doc_templates.view) for the org level: what it sets over the defaults. */
  docFormat: Partial<DocFormat> = {};

  private docFormatView(): DocFormatView {
    const resolved: DocFormat = { templates: [], naming: { title_hint: null, reference: null }, blocks: ["sign_off"], ...this.docFormat };
    const reference = resolved.naming.reference;
    return { level: "org", format: this.docFormat, version: 0, resolved, source: "local", editable: true, next_reference: reference ? reference.replace("{number}", "0001") : null, used: {} };
  }

  /* The goal's POST route, answering as the engine does (routes_actions.py):
     /goal/enabled answers {enabled}. It needs the session's `root`, as the
     engine's _root lookup does. */
  private post(path: string, body: Record<string, unknown>): Response {
    if (typeof body.root !== "string") return error("invalid", "root is required", 400);
    const goal = this.data.goal;
    if (!goal || body.root !== goal.root_id) return error("not_found", `no agent ${body.root}`, 404);
    if (path === "/goal/enabled") {
      if (typeof body.enabled !== "boolean") return error("invalid", "enabled is required", 400);
      goal.enabled = body.enabled;
      return json({ enabled: goal.enabled });
    }
    if (path === "/goal/plan-offer") {
      if (typeof body.accept !== "boolean") return error("invalid", "accept is required", 400);
      if (!goal.plan_offer || goal.plan_offer !== body.offer) return error("stale", "this offer is no longer open", 409);
      goal.plan_offer = null;
      return json({ accepted: body.accept });
    }
    return error("not_found", `no route ${path}`, 404);
  }

  fetch = async (input: RequestInfo | URL, init?: RequestInit): Promise<Response> => {
    const incoming = input instanceof Request ? input : undefined;
    const url = new URL(incoming?.url ?? String(input));
    const query = Object.fromEntries(url.searchParams);
    // The routes see the path percent-decoded, as Starlette's do (uvicorn
    // unquotes it before routing), so "%2F" is a "/" by the time it matches.
    const path = decodeURIComponent(url.pathname).replace(/^\/v1/, "");
    const method = (init?.method ?? incoming?.method ?? "GET").toUpperCase();
    const raw = init?.body ?? (incoming?.body ? await incoming.clone().text() : null);
    let body: unknown;
    if (raw instanceof Blob && !this.transcript) body = raw;
    else if (typeof raw === "string" || (raw !== null && this.transcript)) {
      try {
        body = JSON.parse(typeof raw === "string" ? raw : await new Response(raw).text());
      } catch (err) {
        if (!this.transcript) throw err;
        throw new Error(`Expected ${JSON.stringify(this.transcript[0]?.request ?? "end of transcript")}, actual: ${method} ${url.pathname + url.search} ${raw}`);
      }
    }
    // The app's note of the session on screen goes with every session shown: kept in `viewed`, not here.
    if (path !== "/recovery/viewed") this.requests.push({ method, path, query, body });
    if (this.dead) throw new TypeError("the brindle daemon is unreachable: connection refused");
    const auth = new Headers(init?.headers ?? incoming?.headers).get("authorization") ?? "";
    if (auth !== `Bearer ${this.token}`) {
      return error("unauthorized", "missing or wrong token (see ~/.brindle/daemon.json)", 401);
    }
    if (this.transcript) {
      const actual = { method, path: url.pathname + url.search, body: body ?? null };
      if (!this.outsideRecording(actual)) return this.replayStep(actual, raw);
    }
    if (this.scenarioReplies.has(url.pathname) && method === "GET") {
      if (raw !== null) throw new Error(`Unexpected request body for ${method} ${url.pathname}`);
      const reply = this.scenarioReplies.get(url.pathname);
      return json(url.pathname === "/v1/routing" && this.migrationDismissed ? { ...(reply as RoutingDTO), migration: null } : reply);
    }
    const activePing = this.data.activePing;
    if (activePing && path === "/active-ping") {
      if (method === "POST") {
        const update = body as Record<string, unknown>;
        if (activePing.consent_required === undefined && Object.keys(update).some((key) =>
          key !== "enabled" && key !== "notice_seen" && key !== "policy_version")) {
          return error("invalid", "Unsupported privacy setting", 400);
        }
        if (typeof update.enabled === "boolean") {
          if (activePing.active_ping !== undefined) activePing.active_ping = update.enabled;
          if (activePing.consent_required) activePing.consent = update.enabled ? "granted" : null;
          activePing.enabled = update.enabled && !activePing.off_reason;
        }
        if (activePing.consent_required !== undefined && typeof update.usage_stats === "boolean") {
          activePing.usage_stats_setting = update.usage_stats;
        }
        if (update.notice_seen === true) {
          if (update.policy_version !== activePing.policy_version) return error("conflict", "Policy changed", 409);
          activePing.notice_seen = true;
        }
        if (activePing.consent_required !== undefined) {
          activePing.usage_stats = activePing.enabled && !needsCountConsent(activePing)
            && (activePing.usage_stats_setting ?? !activePing.consent_required);
        }
      }
      return json(activePing);
    }
    const media = this.mediaRoute(method, path, (body ?? {}) as Record<string, unknown>, query);
    if (media) return media;
    const liveReview = this.liveReviewRoute(method, path, (body ?? {}) as Record<string, unknown>);
    if (liveReview) return liveReview;
    const definition = this.definitionRoute(method, path, (body ?? {}) as Record<string, unknown>);
    if (definition) return definition;
    const policy = this.permissionRoute(method, path, (body ?? {}) as Record<string, unknown>, query);
    if (policy) {
      if (method === "PUT" && path === "/permissions/preset" && this.holdPreset) {
        return new Promise<Response>((resolve) => {
          this.pendingPreset = () => resolve(policy);
        });
      }
      return policy;
    }
    if (method === "POST" && path === "/repos/git-identity") {
      const fields = body as { repo: string; name: string; email: string };
      if (!fields.name.trim() || !/^[^\s@]+@[^\s@]+\.[^\s@]+$/.test(fields.email)) return error("invalid", "Enter a name and email.", 400);
      this.gitIdentityMissing.delete(fields.repo);
      return json({ saved: true });
    }
    const saving = path.match(/^\/sessions\/([^/]+)\/token-saving$/);
    if (saving) {
      const state = this.tokenSaving.get(saving[1]) ?? { enabled: true, low: false };
      if (method === "PUT") {
        if (this.holdSaving) await this.holdSaving;
        const change = body as { enabled: boolean } | { manual: boolean };
        if ("manual" in change) this.manualSaving = change.manual;
        else this.tokenSaving.set(saving[1], { ...state, enabled: change.enabled });
      }
      return json({ ...(this.tokenSaving.get(saving[1]) ?? state), manual: this.manualSaving });
    }
    // Either answer to a provider-switch offer takes its card off the Inbox for good.
    if (method === "POST" && /^\/sessions\/[^/]+\/provider-switch$/.test(path)) {
      this.data.inbox = this.data.inbox.filter((i) => i.request_id !== (body as { offer: string }).offer);
      return json({});
    }
    if (method === "POST" && /^\/sessions(\/|$)/.test(path)) return this.write(path, (body ?? {}) as Record<string, unknown>);
    const chat = this.chat(method, path, body);
    if (chat) return chat;
    if (path === "/chat" || path.startsWith("/chat/")) return this.chatRoute(method, path, query, (body ?? {}) as Record<string, unknown>);
    if (path === "/github/connection") {
      const fields = (body ?? {}) as Record<string, unknown>;
      if (method === "POST" && this.holdGithub) return new Promise<Response>((resolve) => (this.releaseGithub = () => resolve(this.githubConnection(method, fields))));
      return this.githubConnection(method, fields);
    }
    if (method === "POST" && path === "/recovery/prioritize") {
      const root = ((body ?? {}) as { root?: string }).root ?? "";
      this.prioritized.push(root);
      return json({ prioritized: root });
    }
    if (method === "POST" && path === "/sessions/attached") {
      // The engine logs a new session's ready line from it; nothing here changes.
      return json({ followed: true });
    }
    if (method === "POST" && path === "/routing/migration/dismiss") {
      this.migrationDismissed = (body as { dismissed?: boolean } | undefined)?.dismissed !== false;
      return json({ dismissed: this.migrationDismissed });
    }
    if (method === "POST" && path === "/recovery/viewed") {
      this.viewed.push(((body ?? {}) as { root?: string }).root ?? "");
      return json({ ok: true });
    }
    if (path === "/profile/photo") return this.profilePhotoRoute(method, (body ?? {}) as { image?: unknown });
    if (method === "POST" && path === "/demo") return this.startDemo();
    if (method === "DELETE" && path === "/demo") return this.cancelDemo();
    if (method === "PUT" || method === "DELETE") {
      const sessionFile = path.match(/^\/sessions\/([^/]+)\/file$/);
      if (sessionFile) return this.editSessionFile(sessionFile[1], (body ?? {}) as Record<string, unknown>, method === "DELETE");
      const source = path.match(/^\/kb\/sources\/([^/]+)$/);
      if (method === "DELETE" && source) return this.removeKbSource(query.repo, source[1]);
      const provider = path.match(/^\/providers\/([^/]+)$/);
      if (method === "DELETE" && provider) return this.removeProvider(provider[1]);
      const terminal = path.match(/^\/terminals\/([^/]+)$/);
      if (method === "DELETE" && terminal) return this.closeTerminal(terminal[1]);
      const key = path.match(/^\/keys\/([^/]+)$/);
      if (method === "DELETE" && key) return this.deleteKey(key[1]);
      if (method === "DELETE") return error("not_found", `no route DELETE ${path}`, 404);
      const connection = path.match(/^\/providers\/([^/]+)\/connection$/);
      if (connection && this.holdConnections) return new Promise<Response>((resolve) => this.pendingKeys.push(() => resolve(this.putConnection(connection[1], (body ?? {}) as Record<string, unknown>))));
      if (connection) return this.putConnection(connection[1], (body ?? {}) as Record<string, unknown>);
      if (path === "/routing") return this.putRouting((body ?? {}) as Record<string, unknown>);
      const profileEdit = path.match(/^\/profiles\/([^/]+)$/);
      if (profileEdit) return this.putProfile(decodeURIComponent(profileEdit[1]), (body ?? {}) as Record<string, unknown>);
      if (path === "/routing/goal") return this.putRoutingGoal((body ?? {}) as { weights?: RoutingWeights });
      if (path === "/doc-format") {
        // The engine replaces what the level sets (doc_templates.save), keeping no key the body leaves out.
        const format = ((body ?? {}) as { format?: Partial<DocFormat> }).format;
        if (!format || typeof format !== "object") return error("invalid", "format is required", 400);
        this.docFormat = format;
        return json(this.docFormatView());
      }
      if (path === "/debug") return this.putDebug((body ?? {}) as Record<string, unknown>);
      if (key && this.holdKeys) return new Promise<Response>((resolve) => this.pendingKeys.push(() => resolve(this.putKey(key[1], (body ?? {}) as Record<string, unknown>))));
      if (key) return this.putKey(key[1], (body ?? {}) as Record<string, unknown>);
      const file = path.match(/^\/workspaces\/(.+)\/file$/);
      if (file) return this.editFile(file[1], (body ?? {}) as Record<string, unknown>);
      return error("not_found", `no route PUT ${path}`, 404);
    }
    if (method === "PATCH") {
      const tool = this.data.codingTools?.find((t) => path === `/coding-tools/${t.name}`);
      if (tool) return json(Object.assign(tool, body as object));
      if (path === "/config") return this.patchConfig((body ?? {}) as Record<string, unknown>);
      if (path === "/user-settings") return this.patchUserSettings((body ?? {}) as Record<string, unknown>);
      return error("not_found", `no route PATCH ${path}`, 404);
    }
    const d = this.data;
    const repo = query.repo;
    const needRepo = () => (repo ? null : error("invalid", "repo is required", 400));
    const inRepo = (ws: WorkspaceDTO) => !repo || ws.path.startsWith(repo);

    let m: RegExpMatchArray | null;
    if (method === "POST") {
      if (path.startsWith("/goal/")) return this.post(path, body as Record<string, unknown>);
      const fields = (body ?? {}) as Record<string, unknown>;
      if (path === "/decisions") return this.recordDecision(fields);
      if (path === "/profiles") return this.createProfile(fields);
      if (path === "/kb/sources") return this.addKbSource(repo, fields);
      if ((m = path.match(/^\/kb\/sources\/([^/]+)\/sync$/))) return this.syncKbSource(repo, m[1]);
      if (path === "/permissions") return this.changePermissions(fields);
      if (path === "/debug/log") {
        // Dropped, as the engine drops them, while logging is off.
        if (d.debug.staff && d.debug.enabled) d.debugLog.push(fields as unknown as DebugEntry);
        return json({ ok: true });
      }
      if (path === "/account/login") return this.accountLogin(fields);
      const opened = this.action(path, fields);
      if (opened) return opened;
      if (path === "/account/logout") {
        d.account = { signed_in: false };
        return json({ messages: ["Logged out of brindle Pro."] });
      }
      if (path === "/account/switch-org") {
        if (typeof fields.org !== "string") return error("invalid", "org is required", 400);
        if (!d.account.signed_in) return error("signed_out", "not logged in", 401);
        const org = d.orgs[fields.org];
        if (!org) return error("signed_out", `you are not a member of ${fields.org}`, 401);
        d.account = org.account;
        d.costEntitled = org.costEntitled;
        this.orgSwitches.push(fields.org);
        return json({ messages: [`Switched to org ${fields.org}.`] });
      }
      if (path === "/account/org-link") {
        if (typeof fields.org !== "string") return error("invalid", "org is required", 400);
        if (!d.account.signed_in) return error("signed_out", "not logged in", 401);
        this.orgLinkAsks.push(fields.org);
        const answer = d.orgLinks[fields.org] ?? { member: false, current: false, switched: false, offer: [] };
        const org = d.orgs[fields.org];
        if (answer.switched && org) {
          d.account = org.account;
          d.costEntitled = org.costEntitled;
        }
        return json(answer);
      }
      if ((m = path.match(/^\/visuals\/([^/]+)\/dismiss$/))) {
        const row = this.visualRows.find((v) => v.id === m![1]);
        if (!row) return error("not_found", "no such visual", 404);
        if (fields.rev !== row.rev) return error("stale", `the visual has a newer revision (r${row.rev}); dismiss that one`, 409);
        this.visualDismissals.push({ id: row.id, rev: row.rev });
        d.inbox = d.inbox.filter((i) => !(i.kind === "visual" && i.visual_id === row.id));
        const session = d.sessions.find((s) => s.id === row.session);
        this.publish("visual.dismissed", { root_id: row.session, repo_root: session ? this.repoOf(session) : null, payload: { visual: row.id, rev: row.rev, visual_rev: row.rev } });
        return json(row);
      }
      if (path === "/inbox/read") {
        // inbox_team.mark_read: team rows read for this person; the bus says the Inbox changed.
        if (fields.expected_sub !== undefined && fields.expected_sub !== d.chat?.state.me?.sub) {
          return error("account_changed", "The Inbox account changed", 409);
        }
        const keys = new Set(Array.isArray(fields.item_keys) ? fields.item_keys as string[] : []);
        d.inbox = d.inbox.map((i) => (i.item_key && keys.has(i.item_key) ? { ...i, read: true } : i));
        this.publish("inbox.changed", {});
        return json({ read: [...keys] });
      }
      if ((m = path.match(/^\/plans\/([^/]+)\/ship$/))) {
        // A shipped plan stops being asked about.
        const planId = m[1];
        if (!d.inbox.some((i) => i.kind === "plan_ship_ready" && i.plan_id === planId)) return error("not_found", `no plan ${planId}`, 404);
        d.inbox = d.inbox.filter((i) => !(i.kind === "plan_ship_ready" && i.plan_id === planId));
        this.publish("inbox.changed", {});
        return json({ plan_id: planId, phase: fields.to, ownership: null });
      }
      if ((m = path.match(/^\/inbox\/([^/]+)\/permission$/))) return this.answerPermission(m[1], fields);
      if ((m = path.match(/^\/inbox\/([^/]+)\/([^/]+)$/))) {
        const [id, action] = [m[1], m[2]];
        const answer = INBOX_ACTIONS[action];
        if (!answer) return error("invalid", `unknown inbox action '${action}'`, 400);
        const dismissed = action === "dismiss" ? fields.item as InboxItemDTO | undefined : undefined;
        if (dismissed?.kind === "permission" && dismissed.permission?.request_id) {
          d.asks = d.asks.map((g) => ({ ...g, items: g.items.filter((a) => a.agent_id !== dismissed.agent_id || a.request_id !== dismissed.permission?.request_id) })).filter((g) => g.items.length > 0);
        }
        const item = d.inbox.find((i) => (dismissed ? i.kind === dismissed.kind && i.agent_id === dismissed.agent_id
          && i.permission?.request_id === dismissed.permission?.request_id && i.request_id === dismissed.request_id
          && i.visual_id === dismissed.visual_id && i.fix === dismissed.fix && i.notice_id === dismissed.notice_id && i.doc === dismissed.doc
          : (action === "dismiss" ? i.request_id : action === "read" ? i.notice_id : i.agent_id) === id)
          && (action !== "pr-not-now" || i.kind === "pr_ready" || i.kind === "pr_opened" || i.kind === "pr_failed"));
        if (!item && dismissed) {
          this.publish("inbox.dismissed", { agent_id: dismissed.agent_id ?? null });
          return json(answer);
        }
        if (!item) return error("not_found", `no agent ${id}`, 404);
        // The action settles the item, and the bus row it writes sends clients for a fresh inbox.
        d.inbox = d.inbox.filter((i) => i !== item);
        this.publish("message.queued", { agent_id: item.agent_id ?? null, workspace_id: item.workspace_id ?? null });
        return json(answer, action === "merge" ? 202 : 200);
      }
      if ((m = path.match(/^\/agents\/([^/]+)\/rewind$/))) return this.rewind(m[1], fields);
      if ((m = path.match(/^\/agents\/([^/]+)\/(message|close|kill)$/))) {
        const [id, action] = [m[1], m[2]];
        const ws = d.workspaces.find((w) => w.agents?.some((a) => a.id === id));
        if (!ws) return error("not_found", `no agent ${id}`, 404);
        if (action === "message") {
          const text = (body as { text?: unknown } | undefined)?.text;
          if (text == null) return error("invalid", "text is required", 400);
          if (typeof text !== "string") return error("invalid", "text has the wrong type", 400);
          this.publish("message.queued", { agent_id: id, workspace_id: ws.id, payload: { message_id: this.events.length + 1 } });
          return json({ status: "queued" });
        }
        // Both leave the snapshot without a bus row: close hides the agent
        // (its record stays), kill deletes it. Its children stay either way.
        const running = this.alive(id);
        if (action === "close") d.closed = [...d.closed, ws.agents!.find((a) => a.id === id)!];
        d.workspaces = d.workspaces.map((w) => (w === ws ? { ...w, agents: w.agents?.filter((a) => a.id !== id) } : w));
        this.windowGone(id);
        return json(action === "close" ? { closed: id, stopped: running } : { killed: id });
      }
      // {id:path}: a worker's id has a slash ("proj/feat-ls").
      if ((m = path.match(/^\/workspaces\/(.+)\/(review|merge|sync|pr|remove)$/))) {
        const [id, action] = [m[1], m[2]];
        if (!d.workspaces.some((w) => w.id === id)) return error("not_found", `no workspace ${id}`, 404);
        if (JOB_ACTIONS.has(action)) return json({ job: `job${this.nextJob++}`, kind: action }, 202);
        if (action === "review") return json({ reviewer: "rev1", checks_running: false });
        return json({ removed: id, branch_note: null, note: null, teardown_failed: null });
      }
      return error("not_found", `no route ${path}`, 404);
    }
    switch (path) {
      case "/meta":
        return json(d.meta);
      case "/repos":
        return json(d.repos);
      case "/sessions": {
        // Live sessions first, then paused ones (routes_read.list_sessions).
        // A closed session's root is hidden for good: it leaves the list.
        const mine = d.sessions.filter((s) => this.sessionInRepo(s, repo) && s.status !== "done" && !d.closed.some((a) => a.id === s.id));
        return needRepo() ?? json([...mine.filter((s) => !PAUSED.has(s.status)), ...mine.filter((s) => PAUSED.has(s.status))]);
      }
      case "/snapshot":
        return json(d.workspaces.filter(inRepo));
      case "/goal": {
        // A session with no autopilot (another root) has no goal.
        const forRoot = !query.root || (d.goal !== null && query.root === d.goal.root_id);
        return needRepo() ?? json(forRoot ? d.goal : null);
      }
      case "/inbox": {
        const state = d.chat?.state;
        const stale = state && (query.expected_org !== undefined || query.expected_sub !== undefined)
          && (!state.on || query.expected_org !== state.org || query.expected_sub !== state.me?.sub);
        const items = stale ? d.inbox.filter((item) => !item.chat) : d.inbox;
        return json([...items, ...(this.mediaOn ? this.mediaAutomation.offers.map((offer): InboxItemDTO => ({
          kind: "media_offer", product: "media", reason: offer.title, request_id: offer.id,
          inbox_group: "needs_you", media_offer: offer,
        })) : [])]);
      }
      case "/decisions":
        return needRepo() ?? json(d.decisions);
      case "/analysis-docs/scopes":
        return json({ scopes: d.docScopes ?? [] });
      case "/analysis-docs/map": {
        const map = d.knowledgeMap ?? { nodes: [], edges: [] };
        const paths = JSON.parse(query.paths ?? "[]") as string[];
        const local = query.scope_kind === "user" ? (d.kbDocuments ?? []).filter((doc) =>
          !paths.length || doc.paths?.some((path) => paths.some((p) => path === p || path.startsWith(`${p}/`)))) : [];
        return json({ nodes: [...map.nodes, ...local], edges: map.edges });
      }
      case "/kb/sources":
        return needRepo() ?? json(d.kbSources);
      case "/kb/search": {
        const terms = (query.q ?? "").toLowerCase().match(/\w+/g) ?? [];
        const hits = terms.length === 0 ? [] : d.kbHits.filter((h) => terms.some((t) => `${h.heading_path} ${h.text}`.toLowerCase().includes(t)));
        return needRepo() ?? json(hits);
      }
      case "/profiles":
        return json((repo && d.profilesByRepo[repo]) || d.profiles);
      case "/routing":
        return needRepo() ?? json({ ...this.routing(repo, query.scope === "user", query.learned !== "0", query.include_repo_orders === "1"), ...(d.routingForecast && { forecast: d.routingForecast }), ...(d.routingSaving && { saving: d.routingSaving }) });
      case "/routing/goal":
        return needRepo() ?? (d.routingGoal ? json(d.routingGoal) : error("not_found", "no route GET /routing/goal", 404));
      case "/rules":
        return needRepo() ?? json(d.rulePacks);
      case "/config":
        // The repo's config comes only when a repo is asked for (routes_read.get_config).
        // `keys=0` leaves the stored keys out, as the engine does.
        return json(((keys) => (repo ? { user: d.config.user, repo: effectiveConfig(d.config), overrides: configOverrides(d.config), local: "rules" in d.config.local ? { rules: d.config.local.rules } : {}, keys } : { user: d.config.user, keys }))(query.keys === "0" ? [] : this.keyInfos()));
      case "/cloud/options":
        return json(d.cloudOptions);
      case "/user-settings":
        return json(d.userSettings);
      case "/debug":
        return json(d.debug);
      case "/doctor":
        return json(d.doctor);
      case "/doc-format":
        return json(this.docFormatView());
      case "/account":
        return json(d.account);
      case "/profile/photo":
        return json({ photo: d.profilePhoto ?? null });
      case "/cost":
        if (!d.costEntitled) return error("not_entitled", "cost reports need brindle Pro: `brindle account upgrade`", 402);
        return json({ ...d.cost, days: query.days ? Number(query.days) : d.cost.days });
      case "/usage":
        return json(d.usage);
    }
    if ((m = path.match(/^\/profiles\/([^/]+)$/))) {
      const name = m[1];
      const p = d.profiles.find((x) => x.name === name);
      if (!p) return error("not_found", `no profile ${name}`, 404);
      const extra = d.profileDetails[name] ?? {};
      return json({ ...p, source: `built-in profile ${name}`, extends: [], rules: [], prompt: "", instructions: "", lint: { errors: [], warnings: [] }, ...extra });
    }
    if ((m = path.match(/^\/agents\/([^/]+)\/transcript$/))) {
      return json({ messages: [], cursor: "0:0", reset: false });
    }
    if ((m = path.match(/^\/agents\/([^/]+)$/))) {
      const id = m[1];
      const agent =[...d.workspaces.flatMap((ws) => ws.agents ?? []), ...d.closed].find((a: AgentDTO) => a.id === id);
      return agent ? json(agent) : error("not_found", `no agent ${id}`, 404);
    }
    if ((m = path.match(/^\/workspaces\/(.+)\/diff$/))) {
      const id = m[1];
      const ws = d.workspaces.find((w) => w.id === id);
      if (!ws) return error("not_found", "no such workspace", 404);
      return json(d.diffs[id] ?? { workspace_id: ws.id, base: ws.base_branch ?? "main", diff: "", stat: "" });
    }
    if ((m = path.match(/^\/workspaces\/(.+)\/file$/))) {
      const id = m[1];
      if (!d.workspaces.some((w) => w.id === id)) return error("not_found", `no workspace ${id}`, 404);
      const content = d.files[id]?.[query.path ?? ""];
      if (content === undefined) return error("not_found", `no file ${query.path ?? ""} in ${id}`, 404);
      // routes_read.read_file: {path, content, base}, base being the blob sha the PUT takes.
      return json({ path: query.path, content, base: fakeBlob(content) });
    }
    if (path === "/coding-tools") return json({ tools: (d.codingTools ?? []).map((t) => ({ ...t })) });
    if (path === "/providers/installed") {
      if (this.failNextDetects > 0) {
        this.failNextDetects--;
        return error("internal", "couldn't look for the providers: agy --version timed out", 500);
      }
      return json(d.providers);
    }
    if (path === "/providers/usable") {
      if (!query.repo) return error("invalid", "repo is required", 400);
      const usable = this.usableProviders(query.repo);
      return json({ usable, default: usable[0] ?? null });
    }
    if (path === "/providers/native-leads") {
      if (!query.repo) return error("invalid", "repo is required", 400);
      const leads = d.nativeLeads ?? [];
      return json({ leads, default: d.nativeLeadDefault !== undefined ? d.nativeLeadDefault : (leads[0]?.model ?? null) });
    }
    if ((m = path.match(/^\/providers\/([^/]+)\/preflight$/))) return json(this.preflightOf(m[1]));
    if ((m = path.match(/^\/providers\/([^/]+)\/connection$/))) return this.connectionOf(m[1]);
    if ((m = path.match(/^\/sessions\/([^/]+)\/visuals$/))) return json(this.visualRows.filter((v) => v.session === m![1]));
    if (path === "/kept-visuals") return json(this.keptVisualRows);
    const keptPage = /^\/kept-visuals\/([^/]+)\/(versions|html)$/.exec(path);
    if (keptPage) {
      const pages = this.keptVisualPages[decodeURIComponent(keptPage[1])];
      if (!pages) return error("not_found", "No kept doc", 404);
      if (keptPage[2] === "versions") return json({
        current_rev: pages[0]?.html != null ? pages[0].rev : null,
        versions: pages.map(({ html, ...version }) => ({ ...version, saved: html !== null })),
      });
      const page = query.rev === undefined ? pages[0] : pages.find(({ rev }) => rev === Number(query.rev));
      return page?.html == null ? error("not_found", "No saved page", 404)
        : new Response(page.html, { headers: { "Content-Type": "text/html" } });
    }
    // A Library design shared from here: its plan's visual (routes_visuals.library_design_plan).
    if ((m = path.match(/^\/library\/designs\/([^/]+)\/plan$/))) {
      const plan = this.libraryPlans.get(m[1]);
      const row = plan && this.visualRows.find((v) => v.id === plan);
      return row ? json(row) : error("not_found", "this design wasn't shared from here", 404);
    }
    if ((m = path.match(/^\/sessions\/([^/]+)\/(pr\/readiness|pr\/draft|diff|tree|file|view)$/))) return this.sessionReviewRead(m[1], m[2], query);
    // The doc library, as an engine not signed in to a plan answers it (routes_actions._docs_entitlement).
    if (this.data.libraryDocs) {
      if (path === "/analysis-docs") {
        const state = this.data.chat?.state;
        if ((query.expected_org !== undefined || query.expected_sub !== undefined)
          && (!state?.on || query.expected_org !== state.org || query.expected_sub !== state.me?.sub)) {
          return error("account_changed", "The Team chat account changed", 409);
        }
        return json({ docs: this.data.libraryDocs.map(({ design: _, ...doc }) => doc) });
      }
      const one = this.data.libraryDocs.find((doc) => path === `/analysis-docs/${doc.doc_id}`);
      if (one) return json({ ...one, id: one.doc_id, files: [] });
    }
    if (path === "/analysis-docs") return error("not_entitled", "analysis docs need brindle Pro", 402);
    return error("not_found", `no route ${path}`, 404);
  };

  /* Scratch workspace → the transfer running for it (routes_actions._TRANSFERRING). */
  private transferring = new Map<string, { job: string; target: string; branch: string | null }>();

  /* While true, a rewind or transfer stops between its two steps (what a
     snapshot then sees, before the job ends) until releaseJobs(). */
  holdJobs = false;
  private heldJobs: (() => void)[] = [];

  releaseJobs(): void {
    for (const next of this.heldJobs.splice(0)) next();
  }

  private then(next: () => void): void {
    if (this.holdJobs) this.heldJobs.push(next);
    else setTimeout(next, 0);
  }

  /* A message the daemon's chat link has just cached (from the server, or this device's own send coming
     back carrying its key): in the conversation (or with `root`, its thread), the outbox row it carries
     dropped, and the thin chat.changed the daemon publishes. */
  chatArrive(conv: string, message: ChatPostDTO): BusEvent {
    const chat = this.data.chat;
    if (!chat) throw new Error("chatArrive needs data.chat");
    const key = message.root ? threadKey(conv, message.root) : conv;
    const table = message.root ? chat.threads : chat.messages;
    table[key] = [...(table[key] ?? []).filter((m) => m.seq !== message.seq), message].sort((a, b) => a.seq - b.seq);
    if (message.client_id) {
      chat.pending = chat.pending.filter((p) => p.client_id !== message.client_id);
      this.chatKeysArrived.add(message.client_id);
    }
    const row = chat.state.conversations?.find((c) => c.conv === conv);
    if (row && !message.root) row.head = Math.max(row.head ?? 0, message.seq);
    return this.publish("chat.changed", { payload: { org: chat.state.org ?? "", what: "message", conv, seq: message.seq,
      ...(message.root ? { root: message.root } : {}) } });
  }

  /* c2: each read marker the app sent (PUT .../read), and each thread followed or unfollowed. */
  chatReads: { conv: string; seq: number }[] = [];
  chatFollows: { conv: string; root: number; on: boolean }[] = [];
  /* s3: the messages the app posted, with their mentions. */
  chatSent: { conv: string; text: string; mentions: NonNullable<ChatSendDTO["mentions"]>; library?: string | null }[] = [];
  /* The keys delivered: the daemon's kept outbox row answers a replay of one `sent`. */
  private chatKeysArrived = new Set<string>();
  /* Presence: how often the app said the person is using it (POST /chat/presence). */
  chatPresenceSent = 0;
  /* l2: what the app asked a teammate to take (UC-48), and the files it staged, by their key. */
  chatAsks: { conv: string; to: string; doc: string; title: string; client_id: string }[] = [];
  chatStaged = new Map<string, { conv: string; name: string; bytes: Uint8Array<ArrayBuffer> }>();
  /* r2: each decision on a rule suggestion or an outside agent's proposal (POST /chat/suggestions/{id}/decide). */
  chatDecisions: { suggestion: string; action: string; scope?: string; conv: string; expect_undecided?: boolean }[] = [];
  /* The team's undecided rule suggestions, as GET /chat/suggestions lists them. */
  chatSuggestions: { suggestion: string; text: string; repo: string | null; branches: number; people: string[] | number; at: number | null }[] = [];
  /* What each rule suggestion's card reads as, by "suggestion conv". */
  chatRuled = new Map<string, { decision: string; rule: string | null; committed: string | null }>();
  /* Conversations this device made whose member event (which sets joined_at) the server has not sent yet. */
  private chatJoining = new Set<string>();
  chatOpen: ChatConvDTO[] = [];   // open channels the person is not in

  /* The server's member events for the conversations this device made: until they arrive a made
     conversation has no joined_at, as the real daemon's cache has none (chat_cache.keep_created). */
  chatJoin(): void {
    const chat = this.data.chat;
    for (const conv of this.chatJoining) {
      const row = chat?.state.conversations?.find((c) => c.conv === conv);
      if (row) row.joined_at = Date.now() / 1000;
      if (chat) this.publish("chat.changed", { payload: { org: chat.state.org ?? "", what: "conv", conv } });
    }
    this.chatJoining.clear();
  }

  /* A conversation as routes_chat._conv_dto answers it: every field, `unread` from its head and read marker,
     `unread_messages` from the messages by someone else past that marker, and each link with this machine's
     checkout of it (repo_root) when the machine has one. */
  private chatConvOut(chat: FakeChat, c: ChatConvDTO): Record<string, unknown> {
    const known = (address: string) => (this.data.repos ?? []).find((r) => chatAddress(chat, r.repo_root) === address)?.repo_root ?? null;
    const theirs = (chat.messages[c.conv] ?? []).filter((m) => m.seq > (c.read_seq ?? 0) && !m.deleted && m.by?.sub !== chat.state.me?.sub).length;
    return filled({ type: null, visibility: null, name: null, topic: null, state: null, head: 0, floor: 0, read_seq: 0,
      mentions: 0, muted: false, joined_at: null, ended_at: null, slack: false, slack_channel: null, version: null,
      unread: (c.head ?? 0) > (c.read_seq ?? 0), unread_messages: theirs, behind: false, company: false }, {
      ...c, links: (c.links ?? []).map((l) => ({ address: l.address, repo_root: l.repo_root ?? known(l.address) })) });
  }

  /* A work request as routes_chat._request_dto answers it: the person's part in it (`mine`) and what they may
     do with it now (`actions`), worked out from their sub as the daemon does. */
  private chatRequestOut(r: ChatRequestDTO, me: string | undefined): Record<string, unknown> {
    const assignee = !!me && r.to?.sub === me;
    const mine = assignee ? "assignee" : !!me && r.from?.sub === me ? "sender" : null;
    return filled({ kind: "work", state: "submitted", conv: "", seq: 0, title: "", text: "", about: {}, created_at: null,
      waited: 0, open_question: false, version: null, via: null, preset: null, pending_decision: null, refused_action: null, refused_code: null,
      session: null }, {
      ...r, from: chatPartyOut(r.from), to: chatPartyOut(r.to), allow: { write_files: false, ...r.allow },
      exchange: (r.exchange ?? []).map((e) => filled({ at: null, type: "", text: "" }, { ...e, by: chatPartyOut(e.by) })),
      mine, actions: (r.state ?? "submitted") !== "submitted" ? [] : assignee ? (r.session ? [] : ["accept", "reject"]) : mine === "sender" ? ["delete"] : [] });
  }

  /* Team chat's routes (routes_chat.py, c1): reads from `data.chat`, writes into its outbox. */
  private chatRoute(method: string, path: string, query: Record<string, string>, body: Record<string, unknown>): Response {
    const chat = this.data.chat;
    if (path === "/chat" && method === "GET") {
      if (!chat) return json({ on: false, why_off: "signed_out", link: "offline", org: null, me: null, settings: null, features: [], conversations: [] });
      const s = chat.state;
      const on = s.on;
      return json(filled({ why_off: null, link: "offline", org: null, me: null, settings: null, features: [], conversations: [] }, {
        ...s, me: s.me && filled({ sub: null, handle: null, name: null, notify: "all", pause_until: null, told_notify: "always" }, s.me),
        settings: on ? { ...CHAT_SETTINGS, ...s.settings } : s.settings,
        features: on ? s.features ?? [] : [],
        conversations: on ? (s.conversations ?? []).filter((c) => !c.ended_at).map((c) => this.chatConvOut(chat, c)) : [] }));
    }
    if (!chat || !chat.state.on) return error("chat_off", "Team chat needs a brindle Pro account signed in", 403);
    const convs = chat.state.conversations ?? (chat.state.conversations = []);
    const me = chat.state.me?.sub;
    const org = chat.state.org ?? "";
    if (query.expected_org !== undefined || query.expected_sub !== undefined) {
      if (!query.expected_org || !query.expected_sub) return error("invalid", "Incomplete Team chat account", 400);
      if (query.expected_org !== org || query.expected_sub !== me) {
        return error("account_changed", "The Team chat account changed", 409);
      }
    }
    const now = () => Date.now() / 1000;
    const page = (rows: ChatPostDTO[], conv: string, root: number | null, head: number) => {
      const before = Number(query.before) || Infinity;
      const after = Number(query.after) || 0;
      const limit = Number(query.limit) || 50;
      const window = rows.filter((m) => m.seq < before && m.seq > after);
      const shown = query.after !== undefined ? window.slice(0, limit) : window.slice(-limit);
      const floor = convs.find((c) => c.conv === conv)?.floor ?? 0;
      return { messages: shown.map((m) => chatPostOut(m, me)), more: (shown[0]?.seq ?? Infinity) > (rows[0]?.seq ?? Infinity),
        pending: chat.pending.filter((p) => p.conv === conv && (p.root ?? null) === root).map(chatPendingOut),
        have: head, head, floor, stale: false };
    };
    const acknowledgement = ({ operation, seq, ...row }: ChatPendingDTO) => json(chatPendingOut(row), 202);
    const queued = (pending: ChatPendingDTO) => {
      if (!chat.pending.some((p) => p.client_id === pending.client_id)) chat.pending.push(pending);
      this.publish("chat.changed", { payload: { org, what: "pending", conv: pending.conv,
        client_id: pending.client_id } });
      return acknowledgement(chat.pending.find((p) => p.client_id === pending.client_id) ?? pending);
    };
    const asConv = (c: ChatConvDTO) => json(this.chatConvOut(chat, c));
    const conflict = (message: string, extra: Record<string, unknown>) => json({ error: { code: "conflict", message, ...extra } }, 409);

    if (path === "/chat/conversations" && method === "POST") {
      const conv = `c_${(body.name as string | undefined) ?? `dm${convs.length + 1}`}`;
      const dm = body.type === "dm";
      // A direct conversation has no visibility; neither has a topic yet, nor joined_at until the server's
      // member event (chatJoin).
      const row: ChatConvDTO = { conv, type: dm ? "dm" : "channel", name: (body.name as string) ?? "",
        visibility: dm ? undefined : (body.visibility as "open" | "private") ?? "open", topic: "", state: "active", head: 0,
        read_seq: 0, version: 1, links: [] };
      convs.push(row);
      this.chatJoining.add(conv);
      chat.messages[conv] = [];
      // Its members: the person and the people or teams named (the server's own members list).
      const named = ((body.members as { kind: string; id: string }[]) ?? []).filter((w) => w.id !== chat.state.me?.sub);
      chat.members[conv] = [...(chat.state.me?.sub ? [{ kind: "person" as const, sub: chat.state.me.sub, handle: chat.state.me.handle, member: true }] : []),
        ...named.map((w) => ({ kind: "person" as const, sub: w.id, member: true, ...chat.people.find((p) => p.sub === w.id) }))];
      return asConv(row);
    }
    if (path === "/chat/conversations/open" && method === "GET") return json({ conversations: this.chatOpen });
    const joined = method === "POST" && this.chatOpen.find((c) => path === `/chat/conversations/${c.conv}/join`);
    if (joined) {
      this.chatOpen = this.chatOpen.filter((c) => c !== joined);
      convs.push(joined);
      chat.messages[joined.conv] = [];
      return asConv(joined);
    }
    if (path === "/chat/presence" && method === "POST") {
      this.chatPresenceSent++;
      return json({});
    }
    // c2: the person's profile (waits on the server, so a taken handle is refused before it shows).
    if (path === "/chat/me" && method === "PUT") {
      if (typeof body.handle === "string" && chat.people.some((p) => p.handle === body.handle && p.sub !== chat.state.me?.sub)) {
        return json({ error: { code: "handle_taken", message: `@${body.handle} is taken`, suggest: `${body.handle}-2` } }, 409);
      }
      chat.state.me = { ...(chat.state.me ?? {}), ...(body as ChatMeDTO) };
      return json(filled({ sub: null, handle: null, name: null, notify: "all", pause_until: null, told_notify: "always" }, chat.state.me));
    }
    if (path === "/chat/people" && method === "GET") {
      // With `conv`, each person's row says whether that one is in it (the server's `member`); a team's is null.
      const q = (query.q ?? "").toLowerCase();
      const inConv = query.conv ? new Set((chat.members[query.conv] ?? []).map((p) => p.sub)) : null;
      return json({ people: chat.people.filter((p) => `${p.handle ?? ""} ${p.name ?? ""}`.toLowerCase().includes(q))
        .map((p) => chatPrincipalOut(p.kind === "team" ? p : { ...p, member: p.member ?? (inConv ? inConv.has(p.sub) : undefined) })) });
    }
    if (path === "/chat/repos" && method === "GET") {
      return json({ repos: (this.data.repos ?? []).map((r) => ({ repo_root: r.repo_root, address: chatAddress(chat, r.repo_root) })) });
    }
    if (path === "/chat/search" && method === "GET") {
      // The cache alone: what was synced, never the outbox; with the search bar's filters (UC-15). With `server=1`
      // the team server is asked first: this fake reaches it, so `source` says "server" (the same cache answers).
      const words = (query.q ?? "").toLowerCase().match(/\w+/g) ?? [];
      const kept = (conv: string, m: ChatPostDTO) => (!query.conv || query.conv === conv)
        && (!query.sender || m.by?.sub === query.sender)
        && (!query.after || (m.at ?? 0) >= Number(query.after)) && (!query.before || (m.at ?? 0) < Number(query.before))
        && (query.thread !== "only" || !!m.root) && (query.thread !== "none" || !m.root);
      const hits = Object.entries(chat.messages).flatMap(([conv, rows]) => rows
        .filter((m) => kept(conv, m) && words.some((w) => (m.text ?? "").toLowerCase().includes(w)))
        .map((m) => ({ conv, seq: m.seq, root: m.root ?? null, snippet: m.text ?? "", at: m.at ?? null, by: m.by ? chatByOut(m.by) : null })));
      return json({ hits, source: query.server === "1" ? "server" : "device" });
    }
    const outbox = path.match(/^\/chat\/outbox\/([^/]+)(\/send)?$/);
    if (outbox) {
      const matches = chat.pending.filter((p) => p.client_id === outbox[1] && (query.conv === undefined || p.conv === query.conv));
      if (matches.length > 1) return error("conflict", "name the conversation for this key", 409);
      const [row] = matches;
      if (!row) return error("not_found", "no such message waiting to be sent", 404);
      if (row.state !== "refused") return error("conflict", "only a refused message can be changed", 409);
      if (method === "DELETE" && !outbox[2]) {
        chat.pending = chat.pending.filter((p) => p !== row);
        return json({ removed: true });
      }
      if (method === "POST" && outbox[2]) {
        if (!convs.some((c) => c.conv === row.conv && !c.ended_at)) return error("not_a_member", "membership changed", 403);
        Object.assign(row, { state: "waiting", code: null });
        return acknowledgement(row);
      }
    }

    const inConv = (c: string) => convs.find((x) => x.conv === c && !x.ended_at);
    const notMember = () => error("not_a_member", "you are not in this conversation", 403);
    // Every cached message of the person's conversations, threads' replies too, with its conversation.
    const cached = () => convs.filter((c) => !c.ended_at).flatMap((c) => [...(chat.messages[c.conv] ?? []),
      ...Object.entries(chat.threads).filter(([k]) => k.startsWith(`${c.conv}:`)).flatMap(([, rows]) => rows)]
      .map((message) => ({ conv: c.conv, message })));
    // This machine's checkout of a repository address, as routes_chat._repo_roots finds it.
    const checkout = (address: unknown) =>
      typeof address === "string" ? (this.data.repos ?? []).find((r) => chatAddress(chat, r.repo_root) === address)?.repo_root ?? null : null;

    // s2: the person's own session log (one an earlier version uploaded), read through a channel (`via`);
    // read-only. A teammate's is never read.
    const log = path.match(/^\/chat\/sessions\/([^/]+)\/([^/]+)\/([^/]+)\/log$/);
    if (log && method === "GET") {
      if (decodeURIComponent(log[1]) !== me) return error("forbidden", "only the session's owner can read its log", 403);
      if (!query.via) return error("invalid", "via names the channel the session shows in", 422);
      const events = inConv(query.via) ? chat.logs?.[log.slice(1, 4).map(decodeURIComponent).join("/")] : undefined;
      if (!events) return error("not_found", "no such session log", 404);
      const rows = events.filter((e) => Number(e.seq) > (Number(query.after) || 0)).map((e) => filled({ v: 1, masked: 1 }, e));
      return json({ events: rows, head: Number(events[events.length - 1]?.seq ?? 0), more: false, read_only: true });
    }

    // s2: the person's own session on this machine (a root agent): its private switch.
    const own = path.match(/^\/chat\/sessions\/([^/]+)(?:\/(private))?$/);
    if (own) {
      const id = decodeURIComponent(own[1]);
      const found = this.data.sessions.find((s) => s.id === id)
        ?? this.data.workspaces.flatMap((w) => w.agents ?? []).find((a) => a.id === id && !a.parent_id);
      if (!found) return error("not_found", "no session of yours on this machine has that id", 404);
      const sessions = chat.sessions ?? (chat.sessions = {});
      const kept = sessions[id] ?? (sessions[id] = { root_id: id });
      const answer = () => json(filled({ private: false, offered: !!kept.conv && !kept.private, log_delete: null, conv: null,
        state: found.status === "processing" ? "working" : "idle", request: null, preset: null }, kept));
      if (!own[2] && method === "GET") return answer();
      if (own[2] === "private" && method === "PUT") {
        if (typeof body.private !== "boolean") return error("invalid", "private is true or false", 422);
        const refusal = chat.privateRefusal;
        chat.privateRefusal = undefined;
        if (!refusal || refusal.applied) {
          kept.private = body.private;
          delete kept.conv;      // either way the switch leaves it out of its channel until the uploader offers it again
          // As the daemon: a private session that owes a log delete owes it queued (chat_offline) or unconfirmed.
          kept.log_delete = body.private && refusal ? (refusal.code === "chat_offline" ? "waiting" : "unconfirmed") : null;
        }
        if (refusal) return error(refusal.code, refusal.message, refusal.status);
        return answer();
      }
    }

    // l2: a file a message carries (or one this device staged), as bytes.
    const file = path.match(/^\/chat\/files\/([^/]+)$/);
    if (file && method === "GET") {
      const id = decodeURIComponent(file[1]);
      if (!/^[A-Za-z0-9_-]{1,128}$/.test(id)) return error("invalid", "that is not a file id", 422);
      const staged = this.chatStaged.get(id);
      const carried = staged ? null : cached().flatMap(({ message }) => message.files ?? []).find((f) => f.file === id);
      if (!staged && !carried) return error("not_found", "no message in your conversations carries that file", 404);
      const name = staged?.name ?? carried?.name ?? "file";
      return new Response(staged?.bytes ?? new TextEncoder().encode(chat.files?.[id] ?? ""), { status: 200, headers: {
        "content-type": "application/octet-stream", "content-disposition": `attachment; filename*=UTF-8''${encodeURIComponent(name)}` } });
    }
    // l2: a Library item as linked into the person's conversations: the linking message's snapshot, with the
    // Library's own title, kind, stage and review details when the person may read it there.
    const library = path.match(/^\/chat\/library\/([^/]+)\/links$/);
    if (library && method === "GET") {
      const doc = decodeURIComponent(library[1]);
      const snapshot = cached().flatMap(({ message }) => message.library ?? []).find((l) => l.doc === doc);
      if (!snapshot) return json({ links: [] });
      const readable = this.data.libraryDocs?.find((d) => d.doc_id === doc);
      if (!readable) {
        return json({ links: [{ doc, title: snapshot.title ?? null, kind: snapshot.kind ?? null, access: false }] });
      }
      const design = readable.design as DesignRecord["design"];
      const record = { design } as DesignRecord;
      const stage = stageOf(doc, new Map(), record);
      const rev = design?.rev;
      const review = rev === undefined ? undefined : {
        rev,
        reviewers: (design?.reviewers ?? []).map((r) => ({ sub: r.sub, required: r.required !== false })),
        sign_offs: (design?.sign_offs ?? []).map((s) => ({ sub: s.sub, rev: s.rev ?? rev })),
      };
      const kind = readable.kind || snapshot.kind || null;
      const plan = kind === "plan" || (kind !== "decision" && kind !== "backlog_item"
        && (!!review || stage !== "drafting" || isPlanDoc({ ...readable, id: doc }, record)));
      return json({ links: [{ doc, title: readable.title || snapshot.title || null, kind: plan ? "plan" : kind,
        stage: plan || stage !== "drafting" ? stage : null, access: true }], review });
    }
    // r2: the outside agents' Library proposals still waiting on a person, newest first (UC-84).
    const settled = (id: string) => this.chatDecisions.some((d) => d.suggestion === id)
      || (chat.requests ?? []).some((r) => r.request === id && (r.state ?? "submitted") !== "submitted");
    if (path === "/chat/proposals" && method === "GET") {
      if (query.conv && !inConv(query.conv)) return notMember();
      const cards = cached().filter(({ conv: c, message }) => (!query.conv || c === query.conv) && !message.root
        && message.rule?.proposal && message.rule.area === "library" && !settled(message.rule.proposal))
        .sort((a, b) => (b.message.at ?? 0) - (a.message.at ?? 0) || b.message.seq - a.message.seq);
      return json({ proposals: cards.map(({ conv: c, message }) => ({ proposal: message.rule!.proposal, conv: c, seq: message.seq,
        at: message.at ?? null, area: "library", what: message.rule!.what ?? null, title: message.rule!.title ?? "",
        text: message.rule!.text ?? "", proposed_by: message.rule!.proposed_by ?? null, publication: null, code: null })),
        next_cursor: null });
    }
    const putRule = (name: string, text: string, scope: TeamRulesDTO["rules"][number]["scope"]) => {
      const rules = chat.rules ?? (chat.rules = { rules: [], version: 0 });
      rules.rules = [...rules.rules.filter((r) => r.name !== name), { name, text, scope }].sort((a, b) => a.name.localeCompare(b.name));
      Object.assign(rules, { version: rules.version + 1, updated_by: me ?? null, updated_at: now() });
      return { name, version: rules.version };
    };
    // r2: the team's undecided rule suggestions (GET /chat/suggestions): a decided one is no longer listed.
    if (path === "/chat/suggestions" && method === "GET") {
      const decided = [...this.chatRuled.keys()].map((key) => key.split(" ")[0]);
      return json({ suggestions: this.chatSuggestions.filter((s) => !decided.includes(s.suggestion)) });
    }
    // r2: a rule suggestion's decision (Add, with a scope, Not now, or undo), or an outside agent's proposal's (Add
    // accepts it, Not now rejects it). What lands in a checkout (scope repo, a learning) needs one here.
    const decide = path.match(/^\/chat\/suggestions\/([^/]+)\/decide$/);
    if (decide && method === "POST") {
      const id = decodeURIComponent(decide[1]);
      const where = String(body.conv ?? "");
      if (!inConv(where)) return notMember();
      const key = `${id} ${where}`;
      const made = this.chatRuled.get(key);
      if (body.action === "undo") {
        if (made && made.decision !== body.expect) return error("already_decided", "already decided", 409);
        if (made?.rule && chat.rules?.rules.some((r) => r.name === made.rule)) return error("rule_stands", "the team rule still stands", 409);
        this.chatRuled.delete(key);
        this.chatDecisions.push({ suggestion: id, action: "undo", conv: where });
        return json({ decided: null });
      }
      const action = body.action === "not_now" ? "not_now" : body.action === "add" ? "add" : null;
      if (!action) return error("invalid", "action is add, not_now or undo", 422);
      if (made && body.expect_undecided) return error("already_decided", "already decided", 409);
      const rows = chat.messages[where] ?? [];
      const proposal = rows.find((x) => x.rule?.proposal === id)?.rule;
      const suggestion = proposal ? undefined : rows.find((x) => x.rule?.suggestion === id)?.rule;
      if (!proposal && !suggestion) return error("not_found", "no such suggestion in this conversation", 404);
      const scope = proposal ? proposal.scope : (body.scope as string | undefined);
      if (suggestion && action === "add" && !scope) return error("invalid", "adding a rule names its scope", 422);
      const inRepo = action === "add" && (proposal ? proposal.area === "learnings" || (proposal.area === "rules" && scope === "repo") : scope === "repo");
      const root = inRepo ? checkout((proposal ?? suggestion)!.repo) : null;
      if (inRepo && !root) return error("no_checkout", "this machine has no checkout of that repository: open it here to decide this", 409);
      this.chatDecisions.push({ suggestion: id, action, ...(scope ? { scope } : {}), conv: where, ...(body.expect_undecided ? { expect_undecided: true } : {}) });
      const request = chat.requests?.find((r) => r.request === id);
      if (request) request.state = action === "add" ? "accepted" : "rejected";
      const text = String(body.text ?? "") || (proposal ?? suggestion)!.text || "";
      const rule = action === "add" && !inRepo && (proposal ? proposal.area === "rules" : true)
        ? putRule(`team/${id}-${where}`.toLowerCase(), text, { kind: "org" }) : null;     // one per channel's Add
      const library = proposal?.area === "library" && action === "add" ? (proposal.title || "Proposal").slice(0, 120) : null;
      if (suggestion) {
        this.chatRuled.set(key, { decision: action === "add" ? `add:${scope}` : "not_now", rule: rule?.name ?? null,
          committed: root ? `${root}/.brindle/rules/learned.md` : null });
      }
      return json({ decided: proposal ? (action === "add" ? "accepted" : "rejected") : action === "add" ? "added" : "not_now",
        rule, committed: root ? `${root}/.brindle/rules/learned.md` : null, library, publication: library ? "queued" : null });
    }
    // r1: the org's team rules (the org library's), written whole and read back.
    const rules = path.match(/^\/chat\/rules(?:\/(.+))?$/);
    if (rules) {
      if (!rules[1] && method === "GET") return json(chatRulesOut(chat.rules));
      const name = rules[1] ? rules[1].split("/").map(decodeURIComponent).join("/") : "";
      if (name && method === "PUT") {
        const scope = body.scope as TeamRulesDTO["rules"][number]["scope"] | undefined;
        const text = typeof body.text === "string" ? body.text : "";
        if (!/^[a-z0-9][a-z0-9._-]{0,63}(\/[a-z0-9][a-z0-9._-]{0,63}){0,3}$/.test(name) || !text || text.length > 2000
          || !scope || (scope.kind !== "org" && scope.kind !== "repos")) return error("invalid", "a team rule needs a name, its text and a scope", 422);
        putRule(name, text, scope);
        return json(chatRulesOut(chat.rules));
      }
      if (name && method === "DELETE") {
        const kept = chat.rules ?? (chat.rules = { rules: [], version: 0 });
        kept.rules = kept.rules.filter((r) => r.name !== name);
        Object.assign(kept, { version: kept.version + 1, updated_by: me ?? null, updated_at: now() });
        return json(chatRulesOut(chat.rules));
      }
    }
    // a3: work requests. Each is the server's; the daemon works out the person's part in it.
    const requests = path.match(/^\/chat\/requests(?:\/([^/]+)(\/act)?)?$/);
    if (requests) {
      const all = chat.requests ?? (chat.requests = []);
      if (!requests[1] && method === "GET") {
        const role = query.role || "assignee";
        if (role !== "assignee" && role !== "sender") return error("invalid", "role is assignee or sender", 422);
        const open = query.open === "true" || query.open === "1";
        return json({ requests: all.map((r) => this.chatRequestOut(r, me))
          .filter((r) => r.mine === role && (!open || r.state === "submitted" || r.state === "working")), more: false, cursor: null });
      }
      const request = requests[1] ? all.find((r) => r.request === decodeURIComponent(requests[1])) : undefined;
      if (!request) return error("not_found", "no such request", 404);
      if (!requests[2] && method === "GET") return json(this.chatRequestOut(request, me));
      if (requests[2] && method === "POST") {
        const action = body.action;
        if (action !== "accept" && action !== "reject" && action !== "delete") return error("invalid", "action is accept, reject or delete", 422);
        if ((action === "delete" ? request.from?.sub : request.to?.sub) !== me) return error("forbidden", `${action} is not yours to take on this request`, 403);
        const state = request.state ?? "submitted";
        if (state !== (body.expect ?? "submitted")) return json({ error: { code: "request_settled", message: `the request is ${state}`, state } }, 409);
        const settleInbox = () => {
          const items = this.data.inbox ?? [];
          const remaining = items.filter((item) => !(item.kind === "sent_work_request" && item.request_id === request.request)
            && (item.kind !== "chat_work_request" || item.chat?.org !== org
              || item.chat.request !== request.request || (request.conv && item.chat.conv !== request.conv)));
          if (remaining.length === items.length) return;
          this.data.inbox = remaining;
          this.publish("inbox.changed");
        };
        if (action === "delete") {
          // Its sender withdraws it (routes_chat.chat_act): the server cancels it.
          Object.assign(request, { state: "canceled", version: (request.version ?? 0) + 1, exchange: [...(request.exchange ?? []),
            { at: now(), by: { kind: "person", sub: me ?? "" }, type: "deleted", text: String(body.reason ?? "") }] });
          this.publish("chat.changed", { payload: { org, what: "request", request: request.request } });
          settleInbox();
          return json({ request: this.chatRequestOut(request, me), session: null, provider: null, pending: false });
        }
        // What @brindle passes on is work, whichever plan it is about.
        const plan = request.via !== "brindle" && !!request.about?.plan;
        if (action === "accept" && !plan && !body.repo && !checkout(request.about?.repo)) {
          return error("repo_needed", "pick the checkout on this machine to work on this request in", 422);
        }
        // Accepting a work request starts a session for it here; a teammate's plan request is the answer only.
        const session = action === "accept" && !plan ? `req-${request.request}` : null;
        Object.assign(request, { state: action === "reject" ? "rejected" : plan ? "accepted" : "working", version: (request.version ?? 0) + 1,
          session, exchange: [...(request.exchange ?? []), { at: now(), by: { kind: "person", sub: me ?? "" },
            type: action === "reject" ? "rejected" : "accepted", text: action === "reject" ? String(body.reason ?? "") : "" }] });
        this.publish("chat.changed", { payload: { org, what: "request", request: request.request } });
        settleInbox();
        return json({ request: this.chatRequestOut(request, me), session, provider: session ? "claude" : null, pending: false });
      }
    }
    // a3: the organization's outside agents. A token is answered once, by create and rotate.
    const agents = path.match(/^\/chat\/agents(?:\/([^/]+)(\/rotate)?)?$/);
    if (agents) {
      const all = chat.agents ?? (chat.agents = []);
      const agentOut = (a: ChatAgentDTO, token: string | null = null) => filled({ name: "", callback_url: null, created_by: null,
        created_at: null, last_used_at: null, version: null }, { ...a, grants: chatGrantsOut(a.grants), token });
      const changed = () => this.publish("chat.changed", { payload: { org, what: "agents" } });
      if (!agents[1] && method === "GET") return json({ agents: all.map((a) => agentOut(a)) });
      if (!agents[1] && method === "POST") {
        const name = typeof body.name === "string" ? body.name : "";
        if (!name || name.length > 100) return error("invalid", "an agent needs a name of up to 100 characters", 422);
        const made: ChatAgentDTO = { agent: `ag_${this.nextId++}`, name, grants: chatGrantsOut(body.grants as ChatGrantsDTO) as ChatGrantsDTO,
          callback_url: (body.callback_url as string | undefined) ?? null, created_by: me ?? null, created_at: now(), last_used_at: null, version: 1 };
        all.push(made);
        changed();
        return json(agentOut(made, `bat_${made.agent}_${this.nextId++}`));
      }
      const agent = agents[1] ? all.find((a) => a.agent === decodeURIComponent(agents[1])) : undefined;
      if (!agent) return error("not_found", "no such agent", 404);
      if (!agents[2] && method === "PATCH") {
        if (typeof body.if_version !== "number" || body.if_version < 1) return error("invalid", "if_version is the version you read", 422);
        if (body.if_version !== agent.version) return conflict("the agent changed; read it again", {});
        if ("grants" in body) agent.grants = chatGrantsOut(body.grants as ChatGrantsDTO) as ChatGrantsDTO;
        if ("callback_url" in body) agent.callback_url = (body.callback_url as string | null) ?? null;
        agent.version = (agent.version ?? 1) + 1;
        changed();
        return json(agentOut(agent));
      }
      if (!agents[2] && method === "DELETE") {
        // Revoking it removes the requests it sent that nobody has taken.
        chat.agents = all.filter((a) => a !== agent);
        const theirs = (chat.requests ?? []).filter((r) => (r.from as { agent?: string } | undefined)?.agent === agent.agent
          && (r.state ?? "submitted") === "submitted");
        chat.requests = (chat.requests ?? []).filter((r) => !theirs.includes(r));
        changed();
        return json({ revoked: true, requests_removed: theirs.length });
      }
      if (agents[2] && method === "POST") {
        changed();
        return json(agentOut(agent, `bat_${agent.agent}_${this.nextId++}`));
      }
    }
    // b2: the organization's Slack connection, and the person's own Slack user. Slack's sign-ins open in the
    // browser at the address answered; a test that has signed in seeds `slack`.
    if (path.startsWith("/chat/slack")) {
      const slack = () => filled({ connected: false, team: null, connected_by: null, connected_at: null, user_linked: false }, chat.slack ?? {});
      if (path === "/chat/slack" && method === "GET") return json(slack());
      if (path === "/chat/slack/connect" && method === "POST") return json({ url: "https://slack.com/oauth/v2/authorize?state=fake-install" });
      if (path === "/chat/slack/users/link" && method === "POST") return json({ url: "https://slack.com/openid/connect/authorize?state=fake-user" });
      if (path === "/chat/slack/users/me" && method === "DELETE") {
        chat.slack = { ...(chat.slack ?? { connected: false }), user_linked: false };
        return json({ unlinked: true });
      }
      if (path === "/chat/slack" && method === "DELETE") {
        // Disconnecting removes every channel link (server.md, "Settle 8").
        chat.slack = { connected: false, team: null, connected_by: null, connected_at: null, user_linked: chat.slack?.user_linked ?? false };
        for (const c of convs.filter((x) => x.slack || x.slack_channel)) {
          Object.assign(c, { slack: false, slack_channel: null });
          this.publish("chat.changed", { payload: { org, what: "conv", conv: c.conv } });
        }
        return json({ disconnected: true });
      }
    }
    const react = path.match(/^\/chat\/conversations\/([^/]+)\/messages\/([^/]+)\/reactions$/);
    if (react && method === "PUT") {
      const [, conv, seq] = react;
      if (!inConv(conv)) return notMember();
      const { emoji, on, root } = body;
      if (!Number.isInteger(Number(seq)) || Number(seq) < 1 || typeof emoji !== "string" || !emoji ||
          typeof on !== "boolean" || (root != null && (typeof root !== "number" || !Number.isInteger(root) || root < 1))) {
        return error("invalid", "a reaction needs a target, emoji and state", 422);
      }
      if (!chat.state.features?.includes("reactions")) return error("reactions_unavailable", "Team chat reactions are not available yet", 501);
      const rows = typeof root === "number" ? chat.threads[threadKey(conv, root)] : chat.messages[conv];
      const message = rows?.find((m) => m.seq === Number(seq) && !m.deleted);
      if (!message || !me) return error("not_found", "no such message", 404);
      const reactions = message.reactions ?? [];
      const existing = reactions.find((r) => r.emoji === emoji);
      if ((existing?.subs.includes(me) ?? false) !== on) {
        if (!existing) reactions.push({ emoji, count: 1, me: true, subs: [me] });
        else {
          existing.subs = on ? [...existing.subs, me] : existing.subs.filter((sub) => sub !== me);
          existing.count = existing.subs.length;
        }
        message.reactions = reactions.filter((r) => r.count > 0);
        this.publish("chat.changed", { payload: { org, conv, what: "message", seq: message.seq, root } });
      }
      return json({ message: chatPostOut(message, me) });
    }
    const m = path.match(/^\/chat\/conversations\/([^/]+)(?:\/(messages|threads|members|plans|links|read|prefs|files|ask-teammate|order|slack)(?:\/([^/]+))?)?$/);
    if (!m) return error("not_found", `no route ${path}`, 404);
    const [, conv, part, item] = m;
    const row = inConv(conv);
    if (!row) return notMember();
    if (part === "plans" && !item && method === "GET") return json({ plans: chat.channelPlans?.[conv] ?? [] });
    // l2: a file staged for a message, which names it by the answered key; uploaded before that message.
    if (part === "files" && !item && method === "POST") {
      const name = typeof body.name === "string" ? body.name.replace(/^.*[\\/]/, "") : typeof body.path === "string" ? body.path.replace(/^.*[\\/]/, "") : "";
      let bytes: Uint8Array<ArrayBuffer>;
      if (typeof body.data_base64 === "string" && name) bytes = Uint8Array.from(atob(body.data_base64), (ch) => ch.charCodeAt(0));
      else if (typeof body.path === "string" && chat.files?.[body.path] !== undefined) bytes = new TextEncoder().encode(chat.files[body.path]);
      else return error("invalid", "give path, or name and data_base64", 422);
      if (!bytes.length) return error("invalid", `${name} is empty`, 422);
      if (bytes.length > 8 * 1024 * 1024) return error("too_large", `${name} is too large for Team chat`, 413);
      const key = `f${this.nextId++}`;
      this.chatStaged.set(key, { conv, name, bytes });
      this.publish("chat.changed", { payload: { org, what: "pending", conv, client_id: key } });
      const types: Record<string, string> = { txt: "text/plain", md: "text/markdown", json: "application/json", png: "image/png",
        jpg: "image/jpeg", jpeg: "image/jpeg", gif: "image/gif", pdf: "application/pdf", csv: "text/csv", log: "text/plain" };
      return json({ file: key, name, type: types[name.replace(/^.*\./, "").toLowerCase()] ?? "application/octet-stream",
        size: bytes.length, state: "queued", masked: false });
    }
    // l2: ask a teammate to take a Library plan (UC-48): a work request through the outbox, answered at once.
    if (part === "ask-teammate" && !item && method === "POST") {
      const to = String(body.to ?? ""), doc = String(body.doc ?? ""), title = String(body.title ?? "").trim().slice(0, 200);
      const clientId = String(body.client_id ?? "");
      if (typeof body.request === "string") {
        const original = chat.requests?.find((r) => r.request === body.request);
        if (!original || original.from?.sub !== me) return error("forbidden", "only the sender can ask someone else", 403);
        const id = `replacement:${clientId}`;
        if (!chat.requests!.some((r) => r.request === id)) {
          if (!chat.members[conv]?.some((p) => p.sub === to && p.member !== false)) {
            return error("recipient_not_a_member", "that teammate is no longer in this conversation", 403);
          }
          const { session: _session, ...about } = original.about ?? {};
          chat.requests!.push({
            request: id, conv, from: original.from, to: { sub: to }, state: "submitted",
            title: original.title, text: original.text, about, offer: original.offer,
          });
        }
        return json({ client_id: clientId, conv, state: "sent" });
      }
      if (!to || !doc || doc.length > 128 || !title) return error("invalid", "to, doc and title are required", 422);
      if (!/^[A-Za-z0-9_-]{8,64}$/.test(clientId)) return error("invalid", "client_id is 8 to 64 letters, digits, _ or -", 422);
      this.chatAsks.push({ conv, to, doc, title, client_id: clientId });
      if (!chat.pending.some((p) => p.client_id === clientId)) {
        chat.pending.push({ client_id: clientId, conv, operation: "request", text: title, state: "waiting" });
      }
      this.publish("chat.changed", { payload: { org, what: "pending", conv, client_id: clientId } });
      return json({ client_id: clientId, conv, state: "waiting" }, 202);
    }
    // r2: the channel's board order, saved whole from the version read (409 carries the order as it is now).
    if (part === "order" && !item) {
      const orders = chat.orders ?? (chat.orders = {});
      if (method === "GET") return json(chatOrderOut(orders[conv]));
      if (method === "PUT") {
        if ((Number(body.version) || 0) !== (orders[conv]?.version ?? 0)) {
          return conflict("another member moved a card first", { order: chatOrderOut(orders[conv]) });
        }
        orders[conv] = { columns: { drafting: [], in_review: [], approved: [], ...(body.columns as ChatOrderDTO["columns"]) },
          version: (orders[conv]?.version ?? 0) + 1, changed_by: me, changed_at: now() };
        this.publish("chat.changed", { payload: { org, what: "order", conv } });
        return json(chatOrderOut(orders[conv]));
      }
    }
    // b2: the channel's Slack link; the server answers the channel with its new version.
    if (part === "slack" && !item && (method === "PUT" || method === "DELETE")) {
      if (method === "PUT") {
        const id = typeof body.slack_channel === "string" ? body.slack_channel.trim() : "";
        if (!id || id.length > 40) return error("invalid", "slack_channel is the Slack channel's id", 422);
        Object.assign(row, { slack: true, slack_channel: { id, name: chat.slackChannels?.[id] ?? id.toLowerCase() } });
      } else Object.assign(row, { slack: false, slack_channel: null });
      row.version = (row.version ?? 1) + 1;
      this.publish("chat.changed", { payload: { org, what: "conv", conv } });
      return asConv(row);
    }
    if (!part && method === "PATCH") {
      // A versioned change: the version the app was showing, else the current one.
      if (body.if_version !== undefined && body.if_version !== row.version) {
        return conflict("the conversation changed; read it again", { conversation: this.chatConvOut(chat, row) });
      }
      for (const k of ["name", "topic", "state"] as const) if (body[k] !== undefined) Object.assign(row, { [k]: body[k] });
      row.version = (row.version ?? 1) + 1;
      return asConv(row);
    }
    // c2: the read marker (never back, never past the head) clears the conversation's mentions; preferences
    // (a mute, a followed thread) show at once. Each is a `read` or `conv` change on the bus.
    if (part === "read" && method === "PUT") {
      if (!body.root) {
        const seq = Math.min(Number(body.seq) || 0, row.head ?? 0);
        if (seq > (row.read_seq ?? 0)) Object.assign(row, { read_seq: seq, mentions: 0, unread: (row.head ?? 0) > seq });
        this.chatReads.push({ conv, seq: Number(body.seq) || 0 });
        this.publish("chat.changed", { payload: { org: chat.state.org ?? "", what: "read", conv } });
      }
      return asConv(row);
    }
    if (part === "prefs" && method === "PUT") {
      if (typeof body.muted === "boolean") row.muted = body.muted;
      if (body.follow) this.chatFollows.push({ conv, ...(body.follow as { root: number; on: boolean }) });
      this.publish("chat.changed", { payload: { org: chat.state.org ?? "", what: "conv", conv } });
      return asConv(row);
    }
    if (part === "messages" && !item && method === "GET") return json(page(chat.messages[conv] ?? [], conv, null, row.head ?? 0));
    if (part === "threads" && item && method === "GET") {
      const replies = chat.threads[threadKey(conv, Number(item))] ?? [];
      return json(page(replies, conv, Number(item), replies[replies.length - 1]?.seq ?? 0));
    }
    if (part === "messages" && !item && method === "POST") {
      if (this.chatKeysArrived.has(body.client_id as string)) return json({ client_id: body.client_id, conv, state: "sent" });
      this.chatSent.push({ conv, text: body.text as string, mentions: (body.mentions as ChatSendDTO["mentions"]) ?? [],
        ...(body.library ? { library: body.library as string } : {}) });
      return queued({ client_id: body.client_id as string, conv, root: (body.root as number) || null,
        text: body.text as string, state: "waiting", code: null });
    }
    if (part === "messages" && item && (method === "PATCH" || method === "DELETE")) {
      return queued({ client_id: `mutation-${conv}-${item}-${this.mutationId++}`, conv,
        root: Number(method === "PATCH" ? body.root : query.root) || null,
        operation: method === "PATCH" ? "edit" : "delete", seq: Number(item),
        text: method === "PATCH" ? (body.text as string) : "", state: "waiting", code: null });
    }
    if (part === "members") {
      const list = chat.members[conv] ?? (chat.members[conv] = []);
      // The server's members rows: each person with their handle and name.
      const out = (rows: ChatMemberDTO[]) => ({ members: rows.map((p) => {
        const known = chat.people.find((x) => x.sub === p.sub);
        return chatMemberOut({ ...p, handle: p.handle ?? known?.handle, name: p.name ?? known?.name, member: p.member ?? true });
      }) });
      if (method === "GET" && !item) return json({ ...out(list), teams: chat.channelTeams?.[conv] });
      if (method === "POST" && !item) {
        if (row.type !== "channel") return error("invalid_request", "a direct conversation has a fixed set of people", 422);
        // A team is added as its people (the server's require_named_teams), each a member of their own.
        const subs = ((body.add as { kind: string; id: string }[]) ?? [])
          .flatMap((w) => (w.kind === "team" ? chat.teams?.[w.id] ?? [] : [w.id]));
        for (const sub of subs) {
          if (!list.some((p) => p.sub === sub)) list.push({ kind: "person", sub, member: true,
            ...chat.people.find((p) => p.sub === sub), });
        }
        return json(out(list));
      }
      if (method === "DELETE" && item) {
        chat.members[conv] = list.filter((p) => p.sub !== item);
        if (item === chat.state.me?.sub) {
          row.ended_at = Date.now() / 1000;
          return json({ members: [] });
        }
        return json(out(chat.members[conv]));
      }
    }
    // The server keeps each link's address; the answer names this machine's checkout of it, if it has one.
    if (part === "links" && method === "PUT") {
      if (body.if_version !== undefined && body.if_version !== row.version) {
        return conflict("the conversation changed; read it again", { conversation: this.chatConvOut(chat, row) });
      }
      const roots = (body.repos as string[]) ?? [];
      const missing = roots.find((r) => !chatAddress(chat, r));
      if (missing) return error("invalid", `${missing} has no remote Team chat can link`, 422);
      row.links = roots.map((r) => ({ address: chatAddress(chat, r)! }));
      row.version = (row.version ?? 1) + 1;
      return asConv(row);
    }
    return error("not_found", `no route ${method} ${path}`, 404);
  }

  /* What the session's message box delivered, per agent, in order. */
  chatDelivered: { agent: string; text: string; attachments: string[] }[] = [];

  /* The message box: POST /agents/{id}/chat/send (delivered to an idle agent, queued for a working
     one), POST .../chat/queue, DELETE .../chat/queue/{message} and POST .../chat/queue/{message}/send-now.
     The queue is the agent's chat_queue in the snapshot. */
  private chat(method: string, path: string, body: unknown): Response | null {
    const m = path.match(/^\/agents\/([^/]+)\/chat\/(send|queue)(?:\/([^/]+)(\/send-now)?)?$/);
    if (!m) return null;
    const [, id, to, messageId, now] = m;
    const agent = this.data.workspaces.flatMap((w) => w.agents ?? []).find((a) => a.id === id);
    if (!agent) return error("not_found", `no agent ${id}`, 404);
    const queue = agent.chat_queue ?? [];
    const changed = (next: typeof queue) => {
      this.data.workspaces = this.data.workspaces.map((w) => (w.agents?.includes(agent) ? { ...w, agents: w.agents.map((a) => (a === agent ? { ...a, chat_queue: next } : a)) } : w));
      this.publish("message.queued", { agent_id: id });
    };
    if (messageId) {
      const queued = queue.find((q) => q.id === messageId);
      if (!queued || to !== "queue") return error("not_found", `no queued message ${messageId}`, 404);
      if (method === "DELETE" && !now) {
        changed(queue.filter((q) => q !== queued));
        return json({ removed: messageId });
      }
      if (method !== "POST" || !now) return null;
      this.chatDelivered.push({ agent: id, text: queued.text, attachments: queued.attachments ?? [] });
      changed(queue.filter((q) => q !== queued));
      return json({ status: "delivered", message_id: messageId });
    }
    if (method !== "POST") return null;
    const message = (body ?? {}) as { text?: unknown; attachments?: { name: string }[] };
    if (typeof message.text !== "string") return error("invalid", "text is required", 400);
    const attachments = (message.attachments ?? []).map((a) => a.name);
    if (to === "send" && agent.status !== "processing") {
      this.chatDelivered.push({ agent: id, text: message.text, attachments });
      return json({ status: "delivered" });
    }
    const queuedId = `q${this.events.length + 1}`;
    changed([...queue, { id: queuedId, text: message.text, attachments }]);
    return json({ status: "queued", message_id: queuedId });
  }

  /* routes_actions.rewind_agent: `to` is checked at once, the rest in the
     job, in rewind.rewind's order: a turn with no snapshot fails it before
     anything is touched; then the worker is stopped and dismissed (status
     "rewound": it leaves the snapshot), and only after that is the fresh
     one spawned (on the profile picked, with turns 1..to), or the job fails
     there with `rewindFails` (a spawn that fails), the old worker gone either way. */
  private rewind(id: string, body: Record<string, unknown>): Response {
    const d = this.data;
    const ws = d.workspaces.find((w) => w.agents?.some((a) => a.id === id));
    if (!ws) return error("not_found", `no agent ${id}`, 404);
    if (body.to == null) return error("invalid", "to is required", 400);
    if (typeof body.to !== "number" || !Number.isInteger(body.to)) return error("invalid", "to has the wrong type", 400);
    const to = body.to;
    const job = `job${this.nextJob++}`;
    const fields = { agent_id: id, workspace_id: ws.id };
    const failed = (message: string) => this.publish("job.failed", { ...fields, payload: { job, job_kind: "rewind", error: { code: "conflict", message } } });
    setTimeout(() => {
      const have = d.turns[id] ?? 0;
      if (to < 1 || to > have) {
        failed(have === 0
          ? `${id} has no turn snapshots (it hasn't finished a turn that changed files)`
          : `${id} has no turn ${to}; its snapshots: ${Array.from({ length: have }, (_, i) => i + 1).join(", ")}`);
        return;
      }
      const old = d.workspaces.flatMap((w) => w.agents ?? []).find((a) => a.id === id)!;
      d.workspaces = d.workspaces.map((w) => (w.id === ws.id ? { ...w, agents: (w.agents ?? []).filter((a) => a.id !== id) } : w));
      this.windowGone(id);
      this.publish("agent.status", { agent_id: id, workspace_id: ws.id, payload: { status: "rewound" } });
      const spawn = () => {
        if (d.rewindFails) {
          failed(d.rewindFails);
          return;
        }
        const fresh: AgentDTO = { ...old, id: `${id}-r${to}`, profile: typeof body.profile === "string" && body.profile ? body.profile : old.profile, status: "processing", status_since: Date.now() / 1000, reported: false };
        d.turns[fresh.id] = to;
        if (d.terminals[id]) d.terminals[fresh.id] = d.terminals[id];
        d.workspaces = d.workspaces.map((w) => (w.id === ws.id ? { ...w, agents: [...(w.agents ?? []), fresh] } : w));
        this.publish("agent.status", { agent_id: fresh.id, workspace_id: ws.id, payload: { status: "processing" } });
        this.publish("job.done", { ...fields, payload: { job, job_kind: "rewind", result: { agent: fresh.id, workspace_id: ws.id } } });
      };
      this.then(spawn);
    }, 0);
    return json({ job, kind: "rewind" }, 202);
  }

  /* A session belongs to a known repo when its workspace id is the repo's name
     or under it ("proj", "proj/feat-ls"); for an unknown repo, every session. */
  private sessionInRepo(s: SessionDTO, repo: string): boolean {
    const name = this.data.repos.find((r) => r.repo_root === repo)?.name;
    return name === undefined || s.workspace_id === name || s.workspace_id.startsWith(`${name}/`);
  }

  private repoOf(s: SessionDTO): string | null {
    return this.data.repos.find((r) => r.name === s.workspace_id.split("/")[0])?.repo_root ?? null;
  }

  /* A session root's status changes as the engine's does: its agent row too
     (so the snapshot agrees), and agent.status plus session.paused / resumed on the bus. */
  private setStatus(id: string, status: string): SessionDTO {
    const d = this.data;
    const since = Date.now() / 1000;
    d.sessions = d.sessions.map((s) => (s.id === id ? { ...s, status, status_since: since } : s));
    d.workspaces = d.workspaces.map((ws) => ({
      ...ws,
      agents: ws.agents?.map((a) => (a.id === id ? { ...a, status, status_since: since } : a)),
    }));
    const session = d.sessions.find((s) => s.id === id)!;
    const fields = { agent_id: id, repo_root: this.repoOf(session), workspace_id: session.workspace_id };
    this.publish("agent.status", { ...fields, payload: { status } });
    this.publish(status === "paused" ? "session.paused" : "session.resumed", fields);
    return session;
  }

  /* routes_actions.close_session (service.sessions.close_session): the
     supervisor and every agent under it are closed as one agent's close is
     (stopped if running, hidden from the snapshot, the record kept), and the
     session leaves GET /sessions; workspaces and branches stay. Agents
     already closed are skipped, so closing twice closes nothing. */
  private closeSession(id: string): Response {
    const d = this.data;
    const session = d.sessions.find((s) => s.id === id);
    if (!session && !d.closed.some((a) => a.id === id)) return error("not_found", `no agent ${id}`, 404);
    const members = new Set([id]);
    const all = d.workspaces.flatMap((w) => w.agents ?? []);
    for (let grew = true; grew; ) {
      grew = false;
      for (const a of all) {
        if (!members.has(a.id) && a.parent_id && members.has(a.parent_id)) {
          members.add(a.id);
          grew = true;
        }
      }
    }
    const closing = all.filter((a) => members.has(a.id));
    // A paused session's root is in no snapshot: its record is closed all the same.
    const root = session && !closing.some((a) => a.id === id) && !d.closed.some((a) => a.id === id) ? [{ id, profile: session.profile, status: session.status, mode: session.mode, surface: "terminal" } as AgentDTO] : [];
    const stopped = closing.filter((a) => this.alive(a.id)).map((a) => a.id);
    d.closed = [...d.closed, ...root, ...closing];
    d.workspaces = d.workspaces.map((w) => ({ ...w, agents: w.agents?.filter((a) => !members.has(a.id)) }));
    for (const a of closing) {
      this.windowGone(a.id);
      if (stopped.includes(a.id)) this.publish("agent.status", { agent_id: a.id, payload: { status: "paused" } });
    }
    return json({ closed: [...root, ...closing].map((a) => a.id), stopped });
  }

  /* The action routes for sessions (routes_actions.py), answering with the
     engine's shapes: a start with sessions already running in the repo and no
     `choice` is a 409 {conflict} (service.sessions.place). */
  private write(path: string, body: Record<string, unknown>): Response | Promise<Response> {
    const d = this.data;
    if (path === "/sessions") {
      if (typeof body.repo !== "string") return error("invalid", "repo is required", 400);
      const repo = d.repos.find((r) => r.repo_root === body.repo);
      if (!repo) return error("conflict", `${body.repo} is not a git repository`, 409);
      if (this.gitIdentityMissing.has(repo.repo_root)) return error("git_identity_missing", "Git needs your name and email for commits in this repo.", 409);
      const chosen = this.supervisorRefusal(repo.repo_root, typeof body.provider === "string" && body.provider ? body.provider : null);
      if (chosen instanceof Response) return chosen;
      const refused = this.preflightRefusal(chosen.provider);
      if (refused) return refused;
      const running = d.sessions.filter((s) => this.sessionInRepo(s, repo.repo_root) && !PAUSED.has(s.status) && s.status !== "done");
      let workspace = repo.name;
      // "n" needs no session picked, nor any running (service.sessions.place).
      if (body.choice === "n" && !body.branch && !body.worktree) {
        workspace = `${repo.name}/session-${this.nextSession + 1}`;
      } else if (running.length > 0 && !body.branch && !body.worktree) {
        if (body.choice === undefined) {
          return json(
            {
              conflict: {
                kind: "running",
                message: "Sessions running in this repo:",
                default: 0,
                choices: [
                  { key: "o", label: "open" },
                  { key: "n", label: "new session in its own worktree" },
                  { key: "p", label: "pause it and start fresh" },
                ],
                sessions: running,
              },
            },
            409,
          );
        }
        const picked = running.find((s) => s.id === body.session_id);
        if (!picked || !["o", "p"].includes(String(body.choice))) {
          return error("invalid", `no running session ${JSON.stringify(body.session_id ?? null)} to ${String(body.choice)}`, 400);
        }
        if (body.choice === "o") return json({ opened: picked });
        this.setStatus(picked.id, "paused");
      } else if (typeof body.branch === "string" && body.branch) {
        workspace = `${repo.name}/${body.branch.replace(/\//g, "-")}`;
      }
      const prompt = typeof body.prompt === "string" ? body.prompt.split("\n").find((l) => l.trim())?.trim() : undefined;
      const session: SessionDTO = {
        id: `new${this.nextSession++}`,
        workspace_id: workspace,
        profile: "supervisor",
        status: "processing",
        mode: "interactive",
        created_at: Date.now() / 1000,
        status_since: null,
        goal: null,
        name: typeof body.name === "string" && body.name.trim() ? body.name.trim() : null,
      };
      // GET /sessions shows the goal line (the start prompt); the start reply has none.
      d.sessions = [...d.sessions, { ...session, goal: prompt ?? null }];
      // Like the engine, only agent.status says a new agent exists: no event of its own, and none when
      // its window is recorded. agents._launch: with a brief, "processing" goes out before the chat's
      // window is recorded, so a snapshot read in between lists the agent "exited" with no window
      // (view.agent_entry); without one, the one event is "idle", once the chat is up (as a fresh
      // engine was seen to do for #216: workspace.created at the project's open, then only that).
      const status = prompt ? "processing" : "idle";
      const agent: AgentDTO = { id: session.id, profile: "supervisor", provider: chosen.provider, surface: "terminal", status, mode: "interactive", subagents: [] };
      const place = (a: AgentDTO) => {
        d.workspaces = d.workspaces.map((ws) =>
          ws.id === workspace ? { ...ws, agents: [...(ws.agents ?? []).filter((x) => x.id !== a.id), a] } : ws,
        );
      };
      const announce = () => this.publish("agent.status", { agent_id: session.id, repo_root: repo.repo_root, workspace_id: workspace, payload: { status } });
      place({ ...agent, status: "exited", window: null, tmux_server: null });
      if (prompt) announce();
      const launched = () => {
        place({ ...agent, window: `brindle-${repo.name}:${session.id}`, tmux_server: "brindle" });
        if (!prompt) announce();
        return json({ ...session, notes: [] });
      };
      if (!this.holdLaunch) return launched();
      return new Promise<Response>((resolve) => {
        this.pendingLaunch = () => resolve(launched());
      });
    }
    const prPush = path.match(/^\/sessions\/([^/]+)\/pr\/push$/);
    if (prPush) {
      // routes_actions.push_session_pr: only to the PR the person opened; its commits pushed, session.pr_pushed.
      const root = prPush[1];
      const review = d.sessionReview[root];
      if (!review?.pr) return error("conflict", "the session has no PR to push to; open it first", 409);
      const job = `job${this.nextJob++}`;
      review.pr = { ...review.pr, unpushed: 0 };
      this.prPushes.push(root);
      setTimeout(() => {
        this.publish("session.pr_pushed", { root_id: root, agent_id: root, payload: { url: review.pr?.url } });
        this.publish("job.done", { root_id: root, agent_id: root, payload: { job, job_kind: "session.push", result: { url: review.pr?.url } } });
      }, 0);
      return json({ job, kind: "session.push" }, 202);
    }
    const pr = path.match(/^\/sessions\/([^/]+)\/pr$/);
    if (pr) {
      // routes_actions.open_session_pr: refused with the reasons unless ready; a job whose result carries the URL.
      const root = pr[1];
      if (!d.sessions.some((s) => s.id === root)) return error("not_found", `no session ${root}`, 404);
      const review = d.sessionReview[root];
      if (!review?.ready) return json({ error: { code: "not_ready", message: "the session isn't ready for a PR" }, reasons: review?.reasons ?? ["autopilot isn't on for this session"] }, 409);
      const job = `job${this.nextJob++}`;
      const url = `https://github.com/example/proj/pull/${this.prs.length + 1}`;
      this.prs.push({ root, title: body.title as string | undefined, body: body.body as string | undefined, draft: body.draft as boolean | undefined, url });
      review.pr = { url, unpushed: 0 };
      // The engine's next inbox: the prepared PR's card is now "PR opened" (service/inbox._pr_items).
      d.inbox = d.inbox.map((i) => (i.kind === "pr_ready" && i.root_id === root ? { ...i, kind: "pr_opened", reason: "PR opened", detail: `#${this.prs.length} ${body.title ?? i.detail ?? ""}`.trim(), url } : i));
      this.setGoalPhase(root, "pr_open", url);
      setTimeout(() => this.publish("job.done", { root_id: root, agent_id: root, payload: { job, job_kind: "session.pr", result: { url, keeps_merged_branches: true } } }), 0);
      return json({ job, kind: "session.pr" }, 202);
    }
    const rename = path.match(/^\/sessions\/([^/]+)\/rename$/);
    if (rename) {
      // routes_actions.rename_session: the name is trimmed; empty clears it.
      if (!d.sessions.some((s) => s.id === rename[1])) return error("not_found", `no agent ${rename[1]}`, 404);
      const name = String(body.name ?? "").trim().replace(/\s+/g, " ") || null;
      d.sessions = d.sessions.map((s) => (s.id === rename[1] ? { ...s, name } : s));
      return json({ id: rename[1], name });
    }
    const handover = path.match(/^\/sessions\/([^/]+)\/handover$/);
    if (handover) {
      // routes_actions.handover_session (sessions.handover): a new supervisor in
      // the checkout for `to`, the workers its, the old session paused.
      const old = d.sessions.find((s) => s.id === handover[1]);
      if (!old) return error("not_found", `no agent ${handover[1]}`, 404);
      if (body.to == null) return error("invalid", "to is required", 400);
      if (typeof body.to !== "string") return error("invalid", "to has the wrong type", 400);
      const repo = d.repos.find((r) => r.name === old.workspace_id.split("/")[0]);
      const name = body.to.replace(/\/+$/, "").split("/").at(-1)!;
      const workspace = `${repo?.name ?? old.workspace_id}/${body.to.replace(/\//g, "-")}`;
      const session: SessionDTO = { id: `new${this.nextSession++}`, workspace_id: workspace, profile: "supervisor", status: "processing", mode: "interactive", created_at: Date.now() / 1000, status_since: null, goal: null };
      const agent: AgentDTO = { id: session.id, profile: "supervisor", provider: "claude", surface: "terminal", status: "processing", mode: "supervisor", subagents: [] };
      if (!d.workspaces.some((w) => w.id === workspace)) {
        d.workspaces = [...d.workspaces, { id: workspace, name, branch: body.to, base_branch: null, path: `${repo?.repo_root ?? ""}/.brindle/worktrees/${body.to}`, ahead: 0, behind: 0, dirty: 0, agents: [], review: null, review_state: null, autopilot: false, asking: null }];
      }
      d.workspaces = d.workspaces.map((ws) => ({
        ...ws,
        agents: [...(ws.agents ?? []).map((a) => (a.parent_id === old.id ? { ...a, parent_id: session.id } : a)), ...(ws.id === workspace ? [agent] : [])],
      }));
      d.sessions = [...d.sessions, { ...session, goal: old.goal }];
      this.setStatus(old.id, "paused");
      this.publish("agent.status", { agent_id: session.id, repo_root: repo?.repo_root ?? null, workspace_id: workspace, payload: { status: "processing" } });
      return json(session);
    }
    const transfer = path.match(/^\/sessions\/([^/]+)\/transfer$/);
    if (transfer) {
      // routes_actions.transfer_session (engine branch desktop/transfer-route):
      // refused at once (400) for a session outside brindle's scratch folder;
      // sent again while its job runs, the same target and branch get that job
      // and another a 409. The job (scratch.transfer) fails for a folder outside
      // a git repo, or a scratch one; otherwise it makes the branch's workspace in
      // the target repo and pauses the scratch chat, whose root then leaves the
      // snapshot (nothing of the session runs any more), and answers what it made.
      const session = d.sessions.find((s) => s.id === transfer[1]);
      if (!session) return error("not_found", `no agent ${transfer[1]}`, 404);
      if (body.target_path == null) return error("invalid", "target_path is required", 400);
      if (typeof body.target_path !== "string") return error("invalid", "target_path has the wrong type", 400);
      if (body.branch != null && typeof body.branch !== "string") return error("invalid", "branch has the wrong type", 400);
      const scratchDir = `${d.meta.db_path.replace(/\/[^/]*$/, "")}/scratch/`;
      const from = this.repoOf(session);
      if (!from?.startsWith(scratchDir)) return error("invalid", "This isn't a scratch session; the work is already in a real repository.", 400);
      const asked = { target: body.target_path, branch: (body.branch as string | undefined) ?? null };
      const running = this.transferring.get(session.workspace_id);
      if (running) {
        if (running.target !== asked.target || running.branch !== asked.branch) return error("conflict", "this session is already being transferred elsewhere", 409);
        return json({ job: running.job, kind: "session.transfer" }, 202);
      }
      const job = `job${this.nextJob++}`;
      this.transferring.set(session.workspace_id, { job, ...asked });
      const fields = { root_id: session.id, agent_id: session.id, repo_root: from };
      setTimeout(() => {
        const target = d.repos.find((r) => asked.target === r.repo_root || asked.target.startsWith(`${r.repo_root}/`));
        const refusal = !target
          ? `${asked.target} isn't inside a git repository. To make it one, run \`git init\` there first (brindle won't do that for you).`
          : target.repo_root.startsWith(scratchDir) ? "the target is itself a scratch session; pick a real repository" : null;
        if (!target || refusal) {
          this.transferring.delete(session.workspace_id);
          this.publish("job.failed", { ...fields, payload: { job, job_kind: "session.transfer", error: { code: "conflict", message: refusal } } });
          return;
        }
        const branch = asked.branch || `brindle/from-${from.replace(/\/+$/, "").split("/").at(-1)}`;
        const id = `${target.name}/${branch.replace(/\//g, "-")}`;
        if (!d.workspaces.some((w) => w.id === id)) {
          d.workspaces = [...d.workspaces, { id, name: branch.split("/").at(-1)!, branch, base_branch: "main", path: `${target.repo_root}/.brindle/worktrees/${branch}`, ahead: 2, behind: 0, dirty: 0, agents: [], review: null, review_state: null, autopilot: false, asking: null }];
        }
        if (!PAUSED.has(session.status)) this.setStatus(session.id, "paused");
        d.workspaces = d.workspaces.map((w) => (w.id === session.workspace_id ? { ...w, agents: (w.agents ?? []).filter((a) => a.id !== session.id) } : w));
        this.then(() => {
          this.transferring.delete(session.workspace_id);
          this.publish("job.done", { ...fields, payload: { job, job_kind: "session.transfer", result: { workspace_id: id, branch, repo_root: target.repo_root, commits: 2 } } });
        });
      }, 0);
      return json({ job, kind: "session.transfer" }, 202);
    }
    const closing = path.match(/^\/sessions\/([^/]+)\/close$/);
    if (closing) return this.closeSession(closing[1]);
    const m = path.match(/^\/sessions\/([^/]+)\/(continue|pause)$/);
    if (m) {
      const id = m[1];
      const session = d.sessions.find((s) => s.id === id);
      if (!session) return error("not_found", `no agent ${id}`, 404);
      if (m[2] === "pause") {
        if (PAUSED.has(session.status)) return json({ paused: [] });
        return json({ paused: [this.setStatus(id, "paused").id] });
      }
      if (!PAUSED.has(session.status)) {
        return json({ state: "recovered", restarted: 0, session: { ...session, goal: null }, notes: [] });
      }
      // The resumed chat's provider must be ready to launch (the root agent's, else Claude Code's).
      const rootAgent = d.workspaces.flatMap((w) => w.agents ?? []).find((a) => a.id === id);
      const refused = this.preflightRefusal(rootAgent?.provider ?? "claude");
      if (refused) return refused;
      // service.sessions.continue_: at most one live session per checkout, so
      // whatever runs in the resumed one's checkout is paused first.
      const notes = d.sessions
        .filter((s) => s.id !== id && s.workspace_id === session.workspace_id && !PAUSED.has(s.status) && s.status !== "done")
        .map((s) => {
          this.setStatus(s.id, "paused");
          return {
            text: `Paused the session that was still running here (${s.id}); \`brindle continue ${s.id}\` brings it back.`,
            tone: "",
          };
        });
      // A paused root may have left the snapshot entirely; continuing brings it back.
      if (!rootAgent) {
        const agent: AgentDTO = { id, profile: session.profile, provider: "claude", surface: "terminal", status: "idle", mode: session.mode, subagents: [], window: `brindle-${id}:${id}`, tmux_server: "brindle" };
        d.workspaces = d.workspaces.map((ws) => (ws.id === session.workspace_id ? { ...ws, agents: [...(ws.agents ?? []), agent] } : ws));
      }
      const next = this.setStatus(id, "idle");
      return json({ state: "resumed", restarted: 0, session: { ...next, goal: null }, notes });
    }
    return error("not_found", `no route POST ${path}`, 404);
  }
}

/* Let queued socket callbacks, fetches and promise chains run. */
export async function flush(rounds = 5): Promise<void> {
  for (let i = 0; i < rounds; i++) await new Promise((resolve) => setTimeout(resolve, 0));
}

/* An events connect for startSync whose connection can be held down: after down(), the open socket
   drops and the next one never opens (the daemon unreachable, the stream left connecting) until up()
   lets a socket through. */
export function gatedConnect(daemon: FakeDaemon) {
  let down = false;
  let waiting: WebSocketLike | null = null;
  return {
    connect: (url: string): WebSocketLike => {
      if (!down) return daemon.connect(url);
      const socket: WebSocketLike = {
        onopen: null, onmessage: null, onclose: null, onerror: null,
        send() {},
        close(code = 1006) { queueMicrotask(() => socket.onclose?.({ code })); },
      };
      waiting = socket;
      return socket;
    },
    down() {
      down = true;
      daemon.sockets.at(-1)?.hangUp(1006);
    },
    up() {
      down = false;
      waiting?.close();
      waiting = null;
    },
  };
}
