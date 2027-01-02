/* The typed client for the brindle daemon's v1 HTTP routes
   (brindle/daemon/app.py, routes_read.py). Every request carries the token as
   `Authorization: Bearer <token>`; an engine error arrives as
   {"error": {"code", "message"}} (brindle/service/errors.py) and is thrown as a
   DaemonError with that code. */

import type { WebSocketFactory, WebSocketLike } from "./events";
import { startupStep } from "./startup";
import { libraryReadLabel, libraryTiming } from "./libraryTiming";
import { activePing, reportFunnelStep, sendActivePingOnUse } from "./activePing";
import { fromBase64, toBase64 } from "./base64";
import type { MediaAccount, MediaSource, SourcesData, TodayData } from "../media/types";
import { mediaServerUrl } from "../media/serverClient";
import { mediaStoreChanging } from "../media/enabled";
import { recoverMediaStore } from "../media/serverSignIn";
import type { MissedData } from "../media/missed/types";
import type { PauseState, SavedSetup, TeamData } from "../media/setup/types";
import type { MediaReviewData, ReviewDecision, ReviewDecisionResult } from "../media/review/types";
import type { CalendarData, CalendarDraftInput, CalPost, SourceDraft } from "../media/calendar/types";
import type { EmailAccount, EmailAccountChanges, EmailAudiences, EmailData, EmailDecision, EmailDraft, EmailStats } from "../media/email/types";
import type { NetworkRules } from "../media/composer/rules";
import type { AutomationData, AutomationOffer, OutreachData, OutreachDecision } from "../media/outreach/types";
import type { Answer, DigestState, SendOutcome, StoredLaunch, StoredResults } from "../media/launch/model";
import type { EndChoice, LaunchFields, LaunchOffer, MadeLaunch, MovePreview, TellReply } from "../media/launch/made";
import { checkBaseline, DaemonError } from "./errors";
import { LIVE_RELOAD } from "./liveProtocol";
import type {
  ChatActedDTO,
  ChatAgentDTO,
  ChatConvDTO,
  ChatFollowedThread,
  ChatGrantsDTO,
  ChatHitDTO,
  ChatMeDTO,
  ChatSearchFilters,
  ChatMemberDTO,
  ChatPageDTO,
  ChatPendingDTO,
  ChatPostDTO,
  ChatPostResult,
  ChatPrincipalDTO,
  ChatRepoDTO,
  ChatRequestDTO,
  ChatSendDTO,
  ChatStateDTO,
  Who,
} from "../store/chat";
import type { ChatSessionDTO } from "../store/chat";   // s3
import type { ChatFileDTO, ChatLibraryLinkDTO } from "../store/chat";            // l2
import type { ChatAttachmentDTO, ChatLibraryReviewDTO } from "./schema";           // l2
import type { ChatChannelOpenPlanDTO, ChatChannelPlanTitleDTO, ChatChannelTeamDTO } from "./schema";
import type { ChatReactDTO } from "./schema";
import type { ChatOrderDTO, ChatProposalDTO } from "../store/chat";                // r2

export interface ChatChannelPlansResponse {
  plans: (ChatChannelOpenPlanDTO | ChatChannelPlanTitleDTO)[];
}
/* r2: a team rule in the org library, and where it applies. */
export type TeamRuleScope = { kind: "org"; repos?: string[] } | { kind: "repos"; repos: string[] };
export type TeamRuleScopeKind = "repo" | "channel" | "org";
export interface TeamRuleDTO { name: string; text: string; scope: TeamRuleScope }
/* A team rule suggestion nobody has decided yet (the Library's Suggested group). */
export interface ChatSuggestionCard { suggestion: string; text: string; repo: string | null; branches: number; people: string[]; at: number | null }
export interface TeamRulesDTO {
  rules: TeamRuleDTO[]; version: number; updated_by?: string | null; updated_at?: number | null;
  stale?: boolean;    // the Library couldn't be reached: this is the machine's copy
}
import type {
  AccountDTO,
  AgentDoctorFindingDTO,
  AgentDTO,
  AgentsDoctorDTO,
  AllowAllPlanDTO,
  AskDecisionDTO,
  AskGroupDTO,
  ChatMessageDTO,
  ChatResultDTO,
  CloudOptionsDTO,
  DecisionDTO,
  DefinitionAuditDTO,
  DefinitionDTO,
  DefinitionReadDTO,
  DefinitionResultDTO,
  DefinitionSuggestionDTO,
  DesignTaskDTO,
  GoalDTO,
  InboxItemDTO,
  LibraryFolderDTO,
  LocalCurrentJobDTO,
  LocalRuntimeModelsDTO,
  LocalRuntimeSettingsDTO,
  LocalRuntimeStatusDTO,
  LocalSavedModelDTO,
  LocalSavedModelsDTO,
  LocalServerDTO,
  LocalServersDTO,
  LocalSetupJobDTO,
  MediaAnalyticsDTO,
  MediaCustomerInsightsDTO,
  MediaDraftDTO,
  MediaLaunchPostActionDTO,
  MediaTopicDecisionDTO,
  MediaTopicsDTO,
  OrgApprovalPolicyDTO,
  OrgAssignmentDTO,
  OrgAssignmentRequestDTO,
  OrgLinkDTO,
  OrgPermissionsDTO,
  OrgPolicyRequestDTO,
  PermissionLimitsDTO,
  PermissionPolicyDTO,
  PermissionRuleDTO,
  PlanCommentDTO,
  PlanComparisonDTO,
  PlanDifferenceDTO,
  PlanDTO,
  PlanOwnershipDTO,
  PlanOwnershipReplyDTO,
  PlanVersionActionDTO,
  PlanVersionDTO,
  PlanVersionSummaryDTO,
  PreflightItemDTO,
  ProfileDTO,
  ProviderConnectionDTO,
  RepoDTO,
  SharedDesignDTO,
  DesignShareLinkDTO,
  ShareLinkSettingsDTO,
  SharePeopleDTO,
  SharePersonDTO,
  RoutingDTO,
  RoutingRule,
  RoutingRuleUpdateDTO,
  RoutingSavedOrderDTO,
  SavedActionDTO,
  SessionDTO,
  SessionTokenSavingDTO,
  WorkspaceDTO,
} from "./schema";
import { engineAttachment, type Attachment } from "./attachments";

export interface TranscriptMessage {
  role: "user" | "assistant" | "restart";
  text: string;
  history?: boolean;
}

export interface Transcript {
  messages: TranscriptMessage[];
  cursor: string;
  reset: boolean;
  provider_switch?: { provider: string; workers_moved: number };
}

/* PUT /routing (routes_actions.put_routing): what to write and where. The
   tiers given replace their lists in that scope's file; the others, and a
   reviewer or exclusion list not given, keep what is there. "user" is
   ~/.brindle/config.json, "local" the repo's gitignored
   .brindle/config.local.json, "repo" its committed .brindle/config.json. */
export type RoutingScope = "user" | "local" | "repo";

/* An agent's pinned order by job size; null for none. */
export type PinOrders = Record<string, { model: string; fallbacks?: string[] } | null>;

export interface RoutingPut {
  repo: string;
  scope: RoutingScope;
  tiers?: Record<string, string[]>;
  reviewer?: string;
  exclude_providers?: string[];
  /* Per kind of work (engine branch feat/routing-learned-lock): its model
     (a profile, the supervisor's too), its ordered fallbacks (every kind's,
     the reviewer's and the supervisor's included), and the lock against hosted
     learning. Choosing a model or fallbacks locks the kind unless `locked`
     is given. */
  kinds?: Record<string, KindPut>;
  /* An agent's own model for a job size (config agent_models), over the
     shared table: null for a size goes back to following the job size. */
  agents?: Record<string, { models: PinOrders }>;
  /* The pins this changes, per agent, as the caller saw them; the daemon refuses
     the change (409) if one differs now. A role's own name is its older
     review_profile / supervisor_profile pin. */
  base?: Record<string, PinOrders>;
  /* Undo: these pins were saved before, so a model no longer there is accepted. */
  undo?: true;
  /* Remove only these saved entries in scope, leaving locks and learning alone. */
  clear_orders?: Record<string, Pick<RoutingSavedOrderDTO, "setting" | "agent" | "order">[]>;
}

export interface KindPut {
  /** Save and lock the engine's current order for this job size in user scope. */
  keep_order?: true;
  model?: string;
  fallbacks?: string[];
  locked?: boolean;
  /* Ahead of the engine: the effort and the instructions added to whatever
     runs the kind (the Agents tab's "More"). */
  effort?: string;
  /* null clears them. */
  instructions?: string | null;
}

/* Ahead of the engine: what GET /routing's `kinds` carries besides
   RoutingKindDTO, the "More" a kind was given. */
export interface KindExtras {
  effort?: string | null;
  instructions?: string | null;
}

/* POST /profiles (routes_actions.create_profile): a custom agent written to
   ~/.brindle/agents/<name>.md. Without a provider and model it is an agent
   (how to work, `extends` its `works_like` role) whose model follows the job
   size; with them it pins that model. */
export type WorksLike = "developer" | "qa" | "reviewer";

export interface ProfileNew {
  repo: string;
  name: string;
  description: string;
  provider?: string;
  model?: string;
  effort?: string;
  works_like?: WorksLike;
  instructions: string;
  rules: string[];
}

/* PUT /profiles/{name} (routes_actions.put_profile): what a custom agent
   says it is for, how it works and its rules; a field left out stays. */
export interface ProfileEdit {
  repo: string;
  works_like?: WorksLike;
  description?: string;
  instructions?: string;
  rules?: string[];
}

export interface ProfileCreated {
  name: string;
  path: string;
}

/* A personal agent as its Markdown file says it (agents.Definition). */
export type AgentDefinition = Required<DefinitionDTO>;
/* The saved definition, the version a save must name, the ignored suggestions and the file's own rule packs. */
export type DefinitionRead = Required<Omit<DefinitionReadDTO, "definition">> & { definition: AgentDefinition };
export type DefinitionSuggestion = DefinitionSuggestionDTO;
export type DefinitionResult = Required<DefinitionResultDTO>;
export type DefinitionAudit = DefinitionAuditDTO;

export type DefinitionDisposition = Pick<DefinitionSuggestion, "field" | "category" | "key"> & { choice: "accept" | "ignore" | "edit" };

export interface DefinitionSave {
  repo: string;
  definition: AgentDefinition;
  /* null: a new agent. */
  expected_version: string | null;
  source: "create" | "edit" | "import" | "update";
  rules: string[];
  accept_warning: boolean;
  dispositions: DefinitionDisposition[];
  /* Undo: publish the file a save or removal replaced instead of these fields. */
  restore?: string;
}

/* GET / PUT /routing/goal (engine branch feat/routing-goal-api): what routing
   aims for, a point in the Cheaper / Faster / First try triangle. Each weight
   is 0–1 and the three sum to 1; the names match POST /learning/suggest's. */
export interface RoutingWeights {
  cost: number;
  speed: number;
  first_try: number;
}

/* One benchmark task's numbers for a setup, ready to print ("$14.54–19.65",
   "36–51", "1 of 3 runs", "—" where not measured). */
export interface RoutingGoalFigures {
  task: string;
  /* The task toggle's label ("Large feature"). */
  label: string;
  usd: string;
  minutes: string;
  first_try: string;
  /* How the figures were got ("measured, 3 runs", "estimated"). */
  basis: string;
}

/* A setup to compare against: "you" (this point's routing), or one model
   doing everything. Measured ones are solid on the triangle; estimated ones
   hollow and dashed. `point` is where it sits on the triangle (null: not placed). */
export interface RoutingGoalReference {
  key: string;
  name: string;
  measured: boolean;
  point: RoutingWeights | null;
  tasks: RoutingGoalFigures[];
}

/* A role (a size, the reviewer, the supervisor) or a setting (at once,
   review) and what it runs at this point. `was` is today's when it changes. */
export interface RoutingGoalRole {
  key: string;
  label: string;
  value: string;
  provider?: string | null;
  was?: string | null;
  note?: string | null;
}

export interface RoutingGoalPreview {
  /* The aim after org policy's clamp. */
  aim: RoutingWeights;
  /* Where what routing delivered lands ("Your routing"); null before any. */
  landed: RoutingWeights | null;
  /* The person's recent work at this point, and today's. */
  you: { usd: number; minutes: number; first_try: number; today?: { usd: number; minutes: number; first_try: number } | null } | null;
  references: RoutingGoalReference[];
  roles: RoutingGoalRole[];
  /* Lines under the comparison table and the basis of the estimates. */
  notes?: string[];
  basis?: string | null;
}

export interface RoutingGoalDTO {
  weights: RoutingWeights;
  scope: RoutingScope;
  /* The org locks it: nothing here can change. */
  locked: boolean;
  lock_reason?: string | null;
  /* What "Reset to Balanced" sets (the built-in default when missing). */
  balanced?: RoutingWeights | null;
  preview: RoutingGoalPreview;
}

export interface RoutingGoalPut {
  repo: string;
  weights: RoutingWeights;
  scope: RoutingScope;
}

/* What was written (routing, reviewer, exclude_providers) and the file it went to. */
export interface RoutingUpdated {
  updated: string[];
  path: string;
}

/* POST /providers/{p}/login and /keys/{name}/set (routes_actions.py,
   terminal.open_action; the engine's ActionTerminalDTO): the real command
   runs in a window of the daemon's own tmux session. The app's tmux client
   attaches to its pane, `target` on `server` (null: the default server),
   as to an agent's window (api/ptyView.ts); `terminal` is the id POST
   /terminals/{id}/input takes. The person types into it there (a sign-in,
   a secret): nothing passes through the API. A second press while the
   same action still runs gets its terminal again (`started` false). */
export interface ActionTerminal {
  terminal: string;
  started: boolean;
  target: string;
  server?: string | null;
  /* Ahead of the engine: for POST /terminals/shell, the shell's program
     ("zsh", $SHELL's last part), which the Terminal's bar names. */
  shell?: string | null;
}

/* DELETE /terminals/{id} (routes_actions.close_terminal): its window is gone. */
export interface TerminalClosed {
  terminal: string;
  closed: boolean;
}

/* POST /terminals/{id}/input: the line went in. */
export interface TerminalInputSent {
  terminal: string;
  sent: boolean;
}

/* PUT /keys/{name} (routes_actions.put_key): what was stored, as names and
   last four only; 403 "forbidden" when the org bans personal keys, 422
   "not_stored" when the provider refused the key. */
export interface KeyStored {
  name: string;
  last4: string;
  set: boolean;
}

/* GET /providers/{p}/preflight: what a provider's CLI needs
   before brindle can launch it, each a thing the app can settle natively:
   a sign-in (ProviderSignIn), a key (PUT /keys/{name}), the CLI's trust of
   the folder, or a consent it asks for once. A start or continue that
   would launch a provider with an item still open is refused with 409
   {error: {code: "preflight"}, preflight: PreflightItemDTO[]}.
   The client adapts those unresolved items to the card's PreflightDTO.
   "setup" (the CLI, or tmux, to install) and "off" (the CLI turned off in
   brindle) have no route: only the person settles them, outside the card. */
export type PreflightKind = "signin" | "key" | "trust" | "consent" | "setup" | "off";

export interface PreflightItem {
  id: string;
  kind: PreflightKind;
  label: string;
  detail?: string | null;
  done: boolean;
  /* The key's name (kind "key"). */
  key_name?: string | null;
  action?: PreflightItemDTO["action"];
}

export interface PreflightDTO {
  provider: string;
  ok: boolean;
  items: PreflightItem[];
}

/* The engine sends only unresolved items. The desktop's original contract
   grouped items with done flags; keep both shapes at the API boundary. */
export function preflightResult(value: PreflightDTO | PreflightItemDTO[], provider = ""): PreflightDTO {
  if (!Array.isArray(value)) return value;
  return {
    provider: provider || value[0]?.provider || "",
    ok: value.length === 0,
    items: value.map((item) => ({
      ...item, kind: item.kind as PreflightKind, label: item.title, done: false,
      key_name: item.kind === "key" && item.action?.name === "set_key"
        ? item.action.path.match(/^\/v1\/keys\/([A-Z][A-Z0-9_]*)$/)?.[1] : undefined,
    })),
  };
}

/* GET /workspaces/{id}/file?path= (engine branch desktop/review-edit,
   routes_read.read_file): a file of the worker's worktree as it stands, and
   `base`, the blob sha the PUT below takes. */
export interface FileContent {
  path: string;
  content: string;
  base: string;
}

/* PUT /workspaces/{id}/file {path, content, base} (engine branch
   desktop/review-edit): the person's edit from the review sheet, written to
   the worker's worktree and committed on its branch. 409 "stale" when the
   file changed since the diff was shown, 409 "busy" while an agent in the
   workspace is at work. */
export interface FileEdited {
  workspace_id: string;
  path: string;
  commit: string | null;
  blob: string;
  stat: string;
}

/* GET /sessions/{root}/pr/readiness (routes_read.session_readiness,
   daemon/session_review.py): whether brindle judges the supervisor session
   ready for a PR (every milestone passed, the completion audit approved,
   no worker running or task queued, nothing waiting on the person, the
   branch committed and ahead of its base), and `reasons`, what is missing
   in plain words (none when ready). `session.pr_ready` arrives on the bus
   when it flips. `pr`: once the person has opened the PR, where it is and
   `unpushed`, how many session commits aren't on it yet (brindle never
   pushes them itself: pushSessionPr does). */
export interface SessionReadiness {
  root_id: string;
  ready: boolean;
  reasons: string[];
  pr?: { url: string; unpushed: number } | null;
}

/* GET /sessions/{root}/diff (session_review.diff): the session branch
   against its PR base, each file with its hunks. The engine attributes each
   file and hunk to whoever wrote it (`authors`, `workers`); the app never
   shows that. Available independently of PR readiness. */
export interface SessionHunk {
  header: string;
  old_start: number;
  old_lines: number;
  new_start: number;
  new_lines: number;
  /* The hunk whole: its header line, then its lines. */
  text: string;
  authors?: string[];
}

export interface SessionFileDiff {
  path: string;
  old_path: string | null;
  /* git's status letter: M, A, D, R ... */
  status: string;
  binary: boolean;
  authors?: string[];
  hunks: SessionHunk[];
}

export interface SessionDiff {
  root_id: string;
  branch: string;
  base: string;
  base_sha: string;
  head: string;
  files: SessionFileDiff[];
  workers?: unknown[];
}

/* GET /sessions/{root}/tree (routes_read.session_tree): the session
   checkout's tracked files, paths only, and its branch. */
export interface SessionTree {
  root_id: string;
  branch: string;
  files: string[];
}

/* GET /sessions/{root}/pr/draft (session_review.draft): the PR's title and
   body from the goal and its milestones, to edit before opening. */
export interface PrDraft {
  title: string;
  body: string;
  base: string;
  branch: string;
}

/* PUT / DELETE /sessions/{root}/file (routes_actions._edit_session): the
   person's edit of any file on the session branch, committed there as
   "review edits: <path>"; `base` is the blob GET .../file gave (left out to
   create a file). 409 "stale" when the file moved on, "busy" while the
   supervisor is mid-turn or a merge into the branch is under way. */
export interface SessionFileEdited {
  root_id: string;
  path: string;
  commit: string | null;
  blob: string | null;
}

/* POST /sessions/{root}/pr (routes_actions.open_session_pr): pushes the
   session branch and opens its PR as `brindle pr` does; a job whose
   job.done result carries {url}. */
export interface OpenSessionPr {
  title?: string;
  body?: string;
  draft?: boolean;
}

/* The providers whose CLI has a sign-in of its own (team_policy.CLI_NAMES). */
/* GET /providers/installed (engine branch feat/provider-install): one row
   per provider CLI, as brindle detects it. brindle uses an installed CLI
   as-is, wherever it is, and the CLI keeps itself up to date
   (providers_install.status). `state`: installed (found and used), missing
   (none found) or off (the person took it out of brindle with DELETE
   /providers/{p}: still found, never used, nothing uninstalled). `path` and
   `version`: the copy found (both null when none is), an off one's too;
   `signed_in`: whether it reads as signed in (null: couldn't tell);
   `installs`: every copy found, which POST /providers/{p}/use-mine picks
   from (and turns the provider back on). */
export type ProviderState = "installed" | "missing" | "off";

export interface ProviderInstalled {
  provider: string;
  name: string;
  state: ProviderState;
  path: string | null;
  version: string | null;
  signed_in: boolean | null;
  selected?: boolean;
  installs?: { path: string; version: string | null }[];
  config_home?: string | null;
}

export const LOGIN_PROVIDERS = ["claude", "codex", "antigravity", "opencode"] as const;
export type LoginProvider = (typeof LOGIN_PROVIDERS)[number];

export interface GoalEnabledAck {
  enabled: boolean;
}

export interface Meta {
  /* This daemon has the library plan-parts routes; absent on older API-compatible engines. */
  plan_parts?: boolean;
  visuals?: boolean;
  model_choice_input_terms?: string[];
  /* The engine takes the session message box's messages (the /agents/{id}/chat routes): the app shows
     the box only when it says so. Absent on engines without them. */
  chat?: boolean;
  /* The daemon is still bringing back sessions from its previous shutdown. */
  resuming?: boolean;
  /* Unix seconds when startup recovery ended; absent on older engines. */
  recovered_at?: number | null;
  /* How far that has come: sessions finished with, of those it is bringing back. */
  recovery?: { done: number; total: number; pending?: string[] } | null;
  /* Every session the daemon's start brings back, or brought (kept once it has ended); absent on older engines. */
  recovery_sessions?: string[];
  engine_version: string;
  api_version: string;
  pid: number;
  db_path: string;
  tmux: boolean;
  airgap: boolean;
}

/* The visualizer's wave-1 contract (design/visualizer-build-plan.html §4; brindle/visuals.py,
   daemon/routes_visuals.py): a page an agent published into a session, its options when it asks
   the person to choose, and the person's answer once given. `rev` is the revision on screen; an
   answer names it, and a newer revision makes an older one's answer a 409. */
export interface VisualOption {
  id: string;
  label: string;
  detail?: string;
}

export interface VisualAnswer {
  picks?: Record<string, string> | null;
  option: string | null;
  note: string;
  at: number;
  /* Paths of the files attached to the answer. */
  attachments?: string[];
}

export interface VisualDTO {
  /* The repo it was published in. */
  repo?: string | null;
  choices?: { id: string; question: string; options: { id: string; label: string; detail?: string | null }[] }[] | null;
  inline_html?: string | null;
  id: string;
  session: string;
  /* The agent that receives the answer, and whether its provider takes files. */
  answer_agent_id?: string;
  accepts_files?: boolean;
  title: string;
  /* The agent that published it. */
  by: string;
  kind: "visual" | "plan";
  rev: number;
  question?: string;
  options?: VisualOption[];
  answer?: VisualAnswer | null;
  answered_in_chat?: boolean;
  kept: boolean;
  unread: boolean;
  created_at: number;
  /* A plan: the queued tasks it holds, 0 once it stops holding them. */
  holding?: number;
}

/* Knowledge › Kept visuals: a copy kept from a session, readable after the session is gone. */
export interface KeptVisualVersion {
  rev: number;
  at: number | null;
  by: string | null;
  saved: boolean;
}

export interface KeptVisualDTO {
  id: string;
  title: string;
  from_session_name: string;
  repo: string;
  answer?: VisualAnswer | null;
  kept_at: number;
}

/* A planning doc (brindle/plans.py): markdown the app renders itself, by section. */
export type Plan = Omit<PlanDTO, "outbox"> & { outbox?: PlanDeliveryItem[] };
export type PlanComment = PlanCommentDTO;
export type PlanDeliveryItem = Omit<import("./schema").PlanDeliveryItemDTO, "body"> & {
  body: { rev?: number; decision?: string; option?: string; parent?: number; thread_item?: number; text?: string; question?: boolean; maybe_threads?: number[];
    before?: string; after?: string; section?: string; request_changes?: boolean; anchor?: { section?: string; decision?: string } };
};
export type SharedDesign = Omit<SharedDesignDTO, "outbox"> & { outbox?: PlanDeliveryItem[] };
/* A plan's versions (brindle/plan_docs.py): the list newest first with the open draft first, one
   version read-only, and the reply to an action on one (ask, approve, build, start or discard a draft). */
export type PlanVersionSummary = PlanVersionSummaryDTO;
export type PlanVersion = PlanVersionDTO;
export type PlanVersionAction = Omit<PlanVersionActionDTO, "plan"> & { plan: Plan };
/* The latest version compared with the code (brindle/plan_as_built.py): whose turn it is, the
   differences, and the person's choice on each as it is sent. */
export type PlanComparison = PlanComparisonDTO;
export type PlanDifference = PlanDifferenceDTO;
export interface PlanDifferenceChoice {
  id: string;
  choice: "fix" | "accept";
  note?: string;
}

/* The person's verdict on the plan revision on screen: approve, or redirect with what to change. */
export interface PlanVerdict {
  withdraw?: boolean;
  /** Send new threads on a redirected revision without changing the original verdict. */
  follow_up?: boolean;
  rev: number;
  /* The frozen live version being built, when this is a live doc. */
  version?: number;
  /* The plan version on screen (null: none yet): a 409 once an ask made or withdrawn has changed it. */
  on_screen_version?: number | null;
  approved: boolean;
  picks: Record<string, string>;
  comments: PlanComment[];
  note: string;
  /* Paths of the files attached to the note. */
  attachments?: string[];
}

/* Where a new comment on the design doc is anchored (brindle/plan_docs.py): a text range of a
   section (`start` is a hint, `quote` the section's own text there), a diagram, a decision, or a
   whole part of the doc (a section, "ask", "lede", "split"). */
export type PlanAnchor =
  | { kind: "text"; section: string; start: number; quote: string }
  | { kind: "diagram"; section: string; node?: string; point?: { x: number; y: number } }
  | { kind: "decision"; decision: string; option?: string }
  | { kind: "section"; section: string };

/* A change to a section's text: `before` at `start` becomes `after` (an empty `before` inserts). */
export interface PlanChange {
  section: string;
  start: number;
  before: string;
  after: string;
}

export interface DocHistoryEntry {
  id: string;
  /* `built`, `passed`, `released`, `returned`: the plan changed hands on the Library board
     (plan_ownership: an import built here; this copy passed to its new owner, whom `actor` names,
     or released by `actor`; back with this account). A copy's `passed` and `released` ids are
     `taken:<since>:<state it left>`, `since` being the release's time for a release. */
  kind: "revision" | "freeze" | "reopen" | "sign_off" | "changes" | "pick" | "built" | "passed" | "released" | "returned";
  actor: string;
  at: number;
  rev: number | null;
  version: number | null;
  source?: string;
  changed?: string[];
  summary?: { kind: "added" | "removed" | "changed"; text: string }[];
  /* A revision of a draft that was discarded: kept in history. */
  discarded?: boolean;
  observed?: boolean;
  /* A pick's decision and the option (or own answer) picked; made after its picker approved. */
  decision?: string;
  option?: string;
  after_approval?: boolean;
}

export type DocRevision = Pick<Plan, "rev" | "lede" | "sections" | "markdown" | "decisions" | "split" | "ask">;
export interface DocRevisionComparison {
  revision: DocRevision;
  previous: DocRevision | null;
  baseline_available?: boolean;
  document?: { id: string; title: string; markdown: string }[];
  changes: {
    section: string;
    before: { title: string; markdown: string; kind?: string; caption?: string | null } | null;
    after: { title: string; markdown: string; kind?: string; caption?: string | null } | null;
    spans: { kind: string; before_start: number; before_end: number; start: number; end: number; before: string; after: string }[];
  }[];
}

export type Repo = RepoDTO;

export interface Diff {
  workspace_id: string;
  base: string;
  diff: string;
  stat: string;
}

/* A long action's answer (202): it runs on its own, and job.progress, then
   job.done or job.failed, arrive on the event stream with payload.job = `job`. */
export interface Job {
  job: string;
  kind: string;
  /* Client-side action to run after the daemon emits job.done. */
  onCompleted?: () => void;
}

export interface ReviewStarted {
  /* null while the repo's checks run first; the reviewer starts after them. */
  reviewer: string | null;
  checks_running: boolean;
}

export interface Removed {
  removed: string;
  branch_note?: string | null;
  note?: string | null;
  teardown_failed?: string | null;
}

export interface KbSource {
  id: string;
  kind: string;
  scope?: string;
  mode?: string;
  visibility?: string;
  credential_name?: string | null;
  retention_days?: number | null;
  added_at?: number;
  docs?: number;
  quarantined?: boolean;
  /* Where the folder is for the signed-in account: local (the default; it stays on this machine),
     adding, in_library (Pro) or removing (shown until every doc is deleted). */
  library_state?: "local" | "adding" | "in_library" | "removing";
  /* Files of an added folder the last upload could not send. */
  library_pending?: number;
  /* Docs of a folder being removed from the library that the server has not deleted yet. */
  library_removing?: number;
}

/* POST /kb/sources/{id}/library with dry_run: what adding a folder to the library would send. */
export interface KbLibraryPlan {
  files: { name: string; bytes: number }[];
  skipped: { name: string; reason: string }[];
  allowed: boolean;
  /* Names this exact list; adding with it uploads these files only. */
  token: string;
}

/* The answer to adding: the folder changed since the list (`changed`, with a fresh one), or it went up. */
export type KbLibraryAdded = ({ changed: true } & KbLibraryPlan) | { changed?: undefined };

/* DELETE /kb/sources/{id} (engine branch desktop/kb-sources): the source is gone. */
export interface KbSourceRemoved {
  removed: string;
}

/* GET /kb/search (kb.search): one of the best chunks for a query among the
   repo's indexed documents. */
export interface KbHit {
  chunk_id: string;
  heading_path: string;
  text: string;
  url: string | null;
  title: string | null;
  external_id: string;
  updated_at: number | null;
  /* The document's last update as a date, or null. */
  updated: string | null;
}

/* brindle Pro's Library of approved plans, proxied by the daemon (routes_read.analysis_docs).
   The Wire* types are the server's own shapes (pawdelta-web pro_api.analysis_docs: _listed,
   _view, topics); the client methods turn them into the AnalysisDoc* below. A scope is
   {kind: user | group | org, id}; the daemon's filter spells it `user`, `team:<id>` or `org:<id>`. */
export interface PlanReviewerChoice {
  sub: string;
  required: boolean;
}

export interface PlanReviewersExpectation {
  expectedVersion?: number;
  expectedReviewers?: PlanReviewerChoice[];
}

export interface LibraryPerson {
  sub: string;
  email: string;
  display_name?: string;
  first_name?: string;
  last_name?: string;
  name?: string;
}

/* An org admin's waiver of a review rule for one revision, or a stand-in for it until `until` (Unix seconds). */
export interface PlanPolicyOverride {
  rev: number;
  org_id: string;
  policy: string;
  action: "waive" | "stand_in";
  reason: string;
  stand_in?: string;
  until?: number;
}

/* An org review rule (docs/shared-designs-api.md "Review policies"). `needs.name`, `eligible`, `set_by`
   and `set_at` come back to an admin on a read; the daemon leaves them out of a save. */
export interface ReviewPolicyRule {
  id: string;
  name: string;
  when: { kind: "paths" | "label" | "any"; paths?: string[]; label?: string };
  needs: { kind: "team" | "role" | "person"; id: string; name?: string };
  approvals: number;
  note?: string | null;
  eligible?: number;
  set_by?: string;
  set_at?: number;
  reviewer_editors?: { kind: string; id?: string }[];
}

export interface ReviewPoliciesState {
  org_id: string;
  version: number;
  policies: ReviewPolicyRule[];
  directory: {
    teams: { id: string; name: string; path?: string; members?: number }[];
    roles: { id: string; name: string; builtin?: boolean; members?: number }[];
  };
  in_review: { truncated?: boolean; policies: { policy: string; count: number; designs: { doc_id: string; title: string }[] }[] };
}

/* What saving a draft list would do to the designs in review (`truncated`: count is a lower bound). */
export interface DraftImpact {
  org_id: string;
  truncated: boolean;
  count: number;
  designs: { doc_id: string; title: string }[];
  reopens_gates: boolean;
  reopened: number;
}

/* A rule that would cover a design, before it is shared. */
export interface PolicyPreviewRow {
  org_id: string;
  policy: string;
  name: string;
  note: string | null;
  when: string | null;
  label: string | null;
  paths: string[];
  matched: string[];
  needs_kind: string | null;
  needs_name: string | null;
  approvals: number;
  eligible: number | null;
}

export interface DocScope {
  kind: string;
  id: string;
  /* From GET /analysis-docs/scopes only: the team's or org's name, and whether the person may share into it. */
  name?: string;
  can_share?: boolean;
}

/* A Library folder as the server lists it: private (its creator only) or shared (the scope's
   members), with `repo`, the repo it was made for (null when this machine doesn't know). */
export type FolderVisibility = "private" | "shared";
export type LibraryFolder = LibraryFolderDTO & { visibility: FolderVisibility };
/* One scope's folders (GET /library/folders). */
export interface FolderGroup {
  scope: DocScope;
  folders: LibraryFolder[];
}

export interface DocSource {
  kind?: string;
  ref?: string;
  session?: string;
}

/* A library graph or a path neighbourhood. Paths are repo-relative. */
export interface MapNode {
  id: string;
  kind: "doc" | "path";
  title?: string;
  doc_id?: string;
  /* Indexed on this device: open the file instead of the hosted doc reader. */
  local_path?: string;
  updated_at?: number;
  topics?: string[];
  path?: string;
  paths?: string[];
  source?: DocSource;
  created_by?: string;
  scope?: DocScope;
  created_at?: number;
  /* A doc's category (see AnalysisDoc.category). */
  category?: string;
}

export interface MapEdge {
  source: string;
  target: string;
  kind: string;
}

export interface KnowledgeMap {
  nodes: MapNode[];
  edges: MapEdge[];
}

interface WireMentions {
  files?: string[];
  symbols?: string[];
  services?: string[];
}

interface WireListedDoc {
  doc_id: string;
  local_versions?: Pick<DesignVersion, "version" | "rev">[];
  draft?: LocalPlanDraft;
  local_plan_id?: string;
  archived?: boolean;
  archived_at?: number | null;
  kept_plan_id?: string;
  plan_repo?: string;
  local_only?: boolean;
  version?: number;
  latest_version?: number | null;
  title?: string;
  summary?: string;
  kind?: string;
  findings?: string[];
  open_questions?: string[];
  topics?: string[];
  category?: string;
  mentions?: WireMentions;
  related?: string[];
  supersedes?: string[];
  superseded_by?: string | null;
  stale?: boolean;
  used_in_briefs?: number;
  created_at?: number;
  updated_at?: number;
  scope?: DocScope;
  scopes?: DocScope[];
}

interface WireDoc extends Omit<WireListedDoc, "doc_id"> {
  id: string;
  files?: { name: string; md: string }[];
  /* Every scope it is shared into, its owner's (`scope`) among them. */
  scopes?: DocScope[];
}

export interface LocalPlanDraft {
  repo: string;
  session: string;
  /* Shared from this Mac, but not in the Library the org signed in now reads: listed from here so its author keeps it. */
  shared?: boolean;
  /* The org it was shared under (plan_shares.org_id), when known: the one to switch back to. */
  org?: string;
  /* The plan's phase, where the daemon says it: "shipped" once it was marked shipped. */
  phase?: string;
}

export interface AnalysisDoc {
  id: string;
  /** Newest first, in the author's local reader. */
  local_versions?: Pick<DesignVersion, "version" | "rev">[];
  /** Stage captured when a chat draft links this document. */
  chat_stage?: string;
  draft?: LocalPlanDraft;
  /* The plan this device can archive or restore from the Library. */
  local_plan_id?: string;
  archived?: boolean;
  /* When the person archived it on the server (null: they haven't). Absent for a local draft, a doc
     kept on this device, and from a server that keeps no archive. */
  archived_at?: number | null;
  /* The retained local plan this row can delete, including any approval record. */
  kept_plan_id?: string;
  /* Origin of a plan filed or shared from this Mac. */
  plan_repo?: string;
  /* The phase of the never-shared plan of this Mac that this is the saved copy of, once it is approved, and
     the plan's latest version on this Mac (`latest_version` is the Library's count). */
  plan_phase?: Plan["phase"];
  plan_version?: number;
  /* The plan those two are of: of two copies of the document here, `local_plan_id` may name the other. */
  shown_plan_id?: string;
  /* That copy's Library revision holding `plan_version`; absent when it isn't known to hold it. */
  copy_rev?: number;
  /* A draft's row with a saved copy, which nothing reads for the row: no new shipped mark from it. */
  copy_unchecked?: boolean;
  /* The plan is kept on this device and has no server copy to put in a folder. */
  local_only?: boolean;
  /* The caller's effective grants, computed by the Library. */
  can_edit?: boolean;
  can_comment?: boolean;
  title?: string;
  kind?: string;
  scope?: DocScope;
  scopes?: DocScope[];
  summary?: string;
  topics?: string[];
  /* A short label ("Security", "Desktop updates") the server's reader model
     picks when the doc is created and reuses across the scope; absent when
     the server gave none. */
  category?: string;
  version?: number;
  /* The plan's newest frozen version (Version N), when the server counts them: absent before its first. */
  latest_version?: number | null;
  created_at?: number;
  updated_at?: number;
  created_by?: string;
  source?: DocSource;
  used_in_briefs?: number;
  findings?: string[];
  open_questions?: string[];
  stale?: boolean;
  /* Other docs' ids. */
  related?: string[];
  supersedes?: string[];
  superseded_by?: string | null;
  /* The tracker item (Azure Boards, Jira) the design is linked to, with its state as last read:
     absent until a link is made. */
  work_item?: WorkItemLink | null;
}

/* A linked work item: its key ("AB#4810", "BRN-88"), the tracker's own word for its state, and
   whether that state is active or done (for its dot). */
export interface WorkItemLink {
  key: string;
  state?: string | null;
  tone?: "active" | "done" | null;
  title?: string | null;
}

export type TrackerName = "jira" | "azure_devops";

/* One item linked to a design (GET /library/designs/{id}/work-items): what the tracker said when it
   was last read. `target` is what it is linked to; `done` is the org's own list of done states. */
export interface TrackerLink {
  link_id: string;
  tracker: TrackerName;
  key: string;
  /* "AB#4810" or "BRN-88": what people say. */
  display: string;
  title?: string | null;
  type?: string | null;
  target: { kind: "design" | "section" | "task" | "passage"; id?: string | null };
  url?: string | null;
  state?: string | null;
  done?: boolean;
  /* Not read just now: the last known state. */
  stale?: boolean;
  created?: boolean;
  linked_by?: string;
  linked_at?: number;
  read_at?: number | null;
}

/* A design's share link: who it opens for under the org's policy now (`off`: the org turned links off). */
export type ShareLinkScope = ShareLinkSettingsDTO;
export type DesignShareLink = DesignShareLinkDTO;
export type SharePerson = SharePersonDTO;
export type PeopleQuery = { q?: string; team?: string; role?: string; on_plan?: string; include_unshared?: string };

/* What a person or scope may do with a shared plan. Sign-off is separate. */
export type ShareAccessLevel = "view" | "comment" | "edit";
/* Who has a plan (brindle/pro/share_access.py): the teams and org it is shared into, each person
   given it or asked to sign off (never its owner), and, before its first share, whether that share
   uploads a plan kept on this Mac (null: can't be said). A person whose change the daemon is still
   sending carries it (ShareQueued's op, state and error); once it lands the Library's own row, with
   no state, is listed. */
export interface ShareAccess {
  shared: boolean;
  kept_here: boolean | null;
  /* `name`: the team's or org's, when the host knows it. */
  scopes: { kind: string; id: string; name?: string; access?: ShareAccessLevel }[];
  people: ({ sub: string; name: string | null; access: ShareAccessLevel; sign_off: "required" | "optional" | null }
    & Partial<Pick<ShareQueued, "op" | "state" | "error">>)[];
}
/* A change to one person the daemon sends in the background (brindle/pro/share_invites.py), kept on
   this Mac: an invite (op invite) or Stop sharing (op remove), still being sent (state sharing or
   removing; `error`: why it hasn't landed yet) or refused (state failed; `error`: the reason).
   `receipt`: until the app sends it back (ackPlanInvites), the daemon doesn't send the change. */
export interface ShareQueued {
  sub: string;
  name: null;
  access: ShareAccessLevel;
  sign_off: "required" | null;
  op: "invite" | "remove";
  state: "sharing" | "removing" | "failed";
  error: string | null;
  receipt: string | null;
  /* This change, as Dismiss / Discard name it: refused when the person was changed again since. */
  rev: number;
}

export interface DesignWorkItems {
  items: TrackerLink[];
  connected: Partial<Record<TrackerName, boolean>>;
  read_at?: number | null;
  /* The design's own item, and how many of the others are done. */
  epic: TrackerLink | null;
  done: number;
  total: number;
  /* The tracker or the Library couldn't be reached: this is the last read. */
  unreachable?: boolean;
}

export interface TrackerConnection {
  tracker: TrackerName;
  label: string;
  configured: boolean;
  connected: boolean;
  site?: string | null;
  connected_by?: string | null;
  connected_at?: number | null;
  last_error?: { at: number; error: string } | null;
}

export interface TrackerSettings {
  repos: { repo_key: string; repo: string; tracker: TrackerName; project: string; area?: string | null }[];
  types: Partial<Record<TrackerName, { design: string; task: string; passage: string }>>;
  done_states: Partial<Record<TrackerName, string[]>>;
  allow: { create_items: boolean; link_back: boolean; close_on_merge: boolean; include_text: boolean };
  who_can_create: "authors_and_reviewers" | "editors" | "members" | "admins";
}

export interface TrackerIntegrations {
  org_id: string;
  settings: Partial<TrackerSettings>;
  trackers: Record<TrackerName, TrackerConnection>;
  /* Where an admin signs in to a tracker: a page on the Library's site. */
  connect_url: string;
  /* The repos on this machine, by the key the Library knows a design's repo by. */
  repos: { repo: string; repo_key: string; repo_root: string }[];
}

/* A design's folder, as its review state names it: the scope and the folder's id. */
export interface DesignFolderRef {
  scope: DocScope;
  id: string;
}

/* One frozen version of a design (GET /design `versions`): kept for good, a later one archives it. */
export interface DesignVersion {
  version: number;
  rev: number;
  frozen_at?: number;
  by?: string;
  state: "asking" | "approved" | "archived" | "withdrawn";
}

/* GET /analysis-docs/{id}: the files as written and what the server read from them. */
export interface AnalysisDocDetail extends AnalysisDoc {
  plan_phase?: Plan["phase"];
  /* This machine's plan is as the code has it and was never built. */
  as_built?: boolean;
  files: { name: string; md: string }[];
  /* The files, symbols and services it names, in that order. */
  mentions: string[];
  /* The scopes it is shared into besides its owner's. */
  shared_with: DocScope[];
  /* Optional plan record fields, using the plan engine's DTO names. */
  revisions?: { rev: number; author: string; source: string; title?: string | null; changed: string[]; at: number }[];
  threads?: { id: number; author: string; author_name?: string | null; text: string; replies: { text: string }[]; status?: string }[];
  decisions?: { id: string; title: string; mine?: string | null; confirmed?: string | null; options: { id: string; label: string }[] }[];
  verdict?: { approved: boolean; picks?: Record<string, string> } | null;
  /* A shared design's review state (shared-designs-api.md: GET /analysis-docs/{id} `design`):
     the revision on screen, who is asked to review (`required` or optional) and who has signed it. */
  design?: { rev?: number; reviewers?: { sub: string; required?: boolean }[]; sign_offs?: { sub: string; rev?: number }[]; pending_reviewers?: unknown[]; pending_policies?: unknown[]; ready?: boolean; folder?: DesignFolderRef | null; threads?: { status?: string }[];
    can_edit?: boolean; can_comment?: boolean;
    /* Its owner updated the approved plan to match the code: this version is never built, and asks nobody's sign-off. */
    as_built?: boolean;
    /* What the Library offers for this design ("plan_parts": its parts can be shared out). */
    features?: string[];
    /* Every version frozen so far, and the newest one's number. */
    versions?: DesignVersion[]; latest_version?: number;
    /* `confirmed` belongs to this reader. `votes` maps options to voter subjects. */
    decisions?: { id: string; title?: string; confirmed?: string | null; votes?: Record<string, string[]> }[];
    /* Who owns and who builds an approved shared plan, and what this viewer may do to it
       (docs/design/plan-ownership/spec.md). Absent from an older server: the board behaves as before. */
    ownership?: PlanOwnershipDTO | null } | null;
  /* The plan's tasks when the design is a plan on this machine, in their board state (GET /analysis-docs/{id} `tasks`). */
  tasks?: DesignTaskDTO[];
}

export interface DocTopic {
  name: string;
  count?: number;
}

const sameScope = (a: DocScope, b: DocScope) => a.kind === b.kind && a.id === b.id;

const ownershipPath = (docId: string) => `/library/designs/${encodeURIComponent(docId)}/ownership`;
/* How a release or an assign hands the plan over (spec section 2.2): of a build held here, `push` is
   left out until a 409 "unpushed" asks, then true or false. `expectedOwner`: the owner the card showed
   when the person pressed the button (a person id, or UNOWNED); the Library refuses the request 409
   "conflict", with the plan's block now, when someone else has it by then. `takeOver`: the token a 409
   "release_running" gave for an earlier release or assign brindle can't tell has ended; sent, the person's
   press takes that one over. */
export type PlanHandOver = { stopWorkers?: boolean; push?: boolean; expectedOwner?: string; takeOver?: string };
/* `expected_owner` of a plan nobody owns (plan_ownership.UNOWNED). */
export const UNOWNED = "~unowned";
const handOver = (o: PlanHandOver) => ({
  ...(o.stopWorkers ? { stop_workers: true } : {}),
  ...(typeof o.push === "boolean" ? { push: o.push } : {}),
  ...(o.expectedOwner ? { expected_owner: o.expectedOwner } : {}),
  ...(o.takeOver ? { take_over: o.takeOver } : {}),
});

/* A blank or non-text category is no category. */
export function categoryOf(raw: unknown): { category?: string } {
  return typeof raw === "string" && raw.trim() ? { category: raw.trim() } : {};
}

export function listedDoc({ doc_id, mentions: _, category, ...rest }: WireListedDoc): AnalysisDoc {
  return { ...rest, id: doc_id, ...categoryOf(category) };
}

export function docDetail({ mentions, scopes, files, category, ...rest }: WireDoc): AnalysisDocDetail {
  return {
    ...rest,
    ...categoryOf(category),
    files: files ?? [],
    mentions: [...(mentions?.files ?? []), ...(mentions?.symbols ?? []), ...(mentions?.services ?? [])],
    shared_with: (scopes ?? []).filter((s) => !rest.scope || !sameScope(s, rest.scope)),
  };
}

/* GET /analysis-docs/results (analysis_brief.results): review rounds of finished tasks
   whose brief got a doc block, against similar ones (same repo, kind and size) without;
   the averages are null until each side has `minimum` tasks. */
export interface DocResults {
  days: number;
  minimum: number;
  enough: boolean;
  briefed: number;
  large: number;
  compared: number;
  similar: number;
  with_brief: number | null;
  without_brief: number | null;
}

export interface DocSessionSummary {
  total: number;
  writing: number;
  updated: number;
  using: number;
}

/* POST /analysis-docs/{id}/export: the file's path in a picked folder, or the file itself. */
export interface DocExport {
  filename: string;
  path?: string;
  content_b64?: string;
}

export type ExportDestination = "download" | "google_docs" | "sharepoint";

export interface BulkDocsRequest {
  action: "delete" | "move" | "share" | "unshare";
  ids: string[];
  folder?: string;
  scope?: string;
  confirm?: boolean;
  repo?: string;
}

export interface BulkDocResult {
  id: string;
  ok: boolean;
  code?: string;
  error?: string;
}

export interface BulkDocExport extends DocExport {
  content_b64: string;
  skipped: { id: string; code: string }[];
}

function* libraryDocBatches(ids: string[]) {
  const batchSize = 500;
  for (let start = 0; start < ids.length; start += batchSize) {
    yield ids.slice(start, start + batchSize);
  }
}

/* GET /analysis-docs/policy (the rest of the org's policy passes through untouched). */
export interface DocPolicy {
  export_destinations?: ExportDestination[];
  share_links?: "anyone" | "org" | "off";
}

export type DocSwitchName = "store" | "share" | "assist" | "prompt_analysis" | "import_upload";

export type ProviderUpdateMode = "automatic" | "ask" | "off";
export type ProviderUpdatePolicy = { mode: ProviderUpdateMode; locked: boolean };
export type OrgSettingName = DocSwitchName | "share_links" | "provider_cli_updates" | ChatSettingName;
/* Team chat r2: the chat switches and admin limits (the server's chat settings, saved for everyone). */
export type ChatSwitchName = "team_chat" | "brindle_in_channels" | "brindle_restricted_plans" | "brindle_web_search" | "slack" | "outside_agents" | "agent_work_requests" | "private_channels";
export type ChatSettingName = ChatSwitchName | "create_channels";
export const CHAT_SETTING_NAMES: readonly ChatSettingName[] = ["team_chat", "brindle_in_channels", "brindle_restricted_plans", "brindle_web_search", "slack", "outside_agents", "agent_work_requests", "create_channels", "private_channels"];
export const isChatSetting = (name: string): name is ChatSettingName => (CHAT_SETTING_NAMES as readonly string[]).includes(name);
export const DISK_EXCEPTIONS = "agent_disk_access_exceptions";
export const DISK_POLICY = "agent_disk_policy";
/* The Git organizations the company's code is in, a list saved with the chat settings. */
export const GIT_LOCATIONS = "git_locations";
export interface DiskPolicy {
  mode: "blocked" | "selected" | "everyone";
  principals: (Who & { label: string })[];
  can_edit: boolean;
  authority: "control";
}
type DiskPolicyUpdate = { mode: DiskPolicy["mode"]; principals: Who[] };
export interface ChatOrgSettings {
  agent_disk_access_exceptions?: Who[];
  agent_disk_policy?: DiskPolicy;
  settings: Partial<Record<ChatSwitchName, boolean>> & { create_channels?: "everyone" | "admins"; git_locations?: string[] };
  version: number;
  available?: boolean;
  why_off?: string | null;
}
export type OrgSwitchState = "off" | "default_on" | "enforced_on" | "enforced_off";
export interface OrgSettings {
  org_id: string;
  actor_sub: string;
  can_edit_org: boolean;
  can_edit_groups: boolean;
  /* r2: present when an account is signed in here and its chat settings could be read. */
  chat?: ChatOrgSettings;
  policy: {
    switches: Partial<Record<DocSwitchName, OrgSwitchState>>;
    groups: Record<string, { switches: Partial<Record<DocSwitchName, OrgSwitchState>> }>;
    share_links?: "anyone" | "org" | "off";
    provider_cli_updates?: ProviderUpdatePolicy;
  };
}

/* GET /analysis-docs/switches: one of the person's own switches. `choice` is
   theirs (null while unset), `on` what applies, `locked` whether their org
   enforces it (`org` then says which way). */
export interface DocSwitch {
  name: DocSwitchName;
  on: boolean;
  choice: "on" | "off" | null;
  locked: boolean;
  org: "enforced_on" | "enforced_off" | null;
  reason?: string | null;
}

/* PUT /analysis-docs/switches: the switches after the change, and for `store` (the library
   location) how many plans moved and how many are left where they were. */
export interface DocSwitchesSet {
  switches: DocSwitch[];
  moved?: number;
  left?: number;
}

/* Settings › Doc format (brindle.doc_templates): a template's sections in
   order, each with its kind, whether it is required, and the line the
   supervisor is told; naming; and what an empty required section stops. */
export type DocSectionKind = "text" | "diagram" | "table";
export type DocFormatBlock = "sign_off" | "share";

export interface DocTemplateSection {
  title: string;
  kind: DocSectionKind;
  required: boolean;
  hint: string | null;
}

export interface DocTemplate {
  id: string;
  name: string;
  default: boolean;
  sections: DocTemplateSection[];
}

export interface DocFormat {
  templates: DocTemplate[];
  naming: { title_hint: string | null; reference: string | null };
  blocks: DocFormatBlock[];
}

/* GET /doc-format: what `level` sets (only its own keys), the format in
   force there, the reference the next new doc gets, and how many docs each
   template wrote. */
export interface DocFormatView {
  level: string;
  format: Partial<DocFormat>;
  /* The version a save names back: the Library refuses one saved over a change made since. */
  version: number;
  resolved: DocFormat;
  /* Where it is kept: the person's own config, or their org's in the Library (its admins save it). */
  source: "local" | "org";
  editable: boolean;
  next_reference: string | null;
  used: Record<string, number>;
}

/* GET /analysis-docs/export-config */
export interface DocExportConfig {
  google_client_id: string | null;
  google_client_secret: string | null;
  microsoft_client_id: string | null;
}

export type TeamDestinationKind = "sharepoint" | "google_drive";

/* GET /analysis-docs/destination */
export interface TeamDestination {
  kind: TeamDestinationKind | null;
  target_name: string | null;
  connected_at: number | string | null;
}

export interface DocsQuery {
  expected_org?: string;
  expected_sub?: string;
  repo?: string;
  scope?: string;
  topic?: string;
  kind?: string;
  session?: string;
  drafts?: boolean;
  archived?: boolean;
}

/* GET /profiles/{name} (routes_read.get_profile): a profile as `brindle
   profile show` resolves it, with `brindle profile lint`'s findings. */
export interface RulePackInfo {
  name: string;
  description: string;
  source: string;
}

export interface ProfileDetail extends ProfileDTO {
  /* Where it is read from: a path, or "built-in profile <name>". */
  source: string | null;
  /* The extends chain, nearest parent first. */
  extends: string[];
  rules: RulePackInfo[];
  /* The prompt with the rule packs' text, as the agent gets it. */
  prompt: string;
  /* The file's own body: its instructions without what it extends or its
     rule packs, what PUT /profiles/{name} replaces. Absent from older engines. */
  instructions?: string;
  lint: { errors: string[]; warnings: string[] };
}

/* GET /account: AccountDTO, and when signed in the entitlement's details
   (routes_read.account), never a token. `learning` is whether hosted
   learning is on; `learning_note` the learner's kept note for the repo. */
export interface AccountInfo extends AccountDTO {
  /* The signed entitlement's account ID, available offline. */
  subject?: string;
  /* Opaque identity of the local Claude subscription, when confirmed. */
  claude_usage_scope?: string | null;
  /* Opaque identity of the local Codex subscription, when confirmed. */
  codex_usage_scope?: string | null;
  org_id?: string;
  status?: string;
  features?: string[];
  seats?: number;
  role?: string | null;
  expires_at?: number;
  in_grace?: boolean;
  grace_until?: number | null;
  learning?: boolean;
  learning_note?: string | null;
}

/* A secret leaves the daemon only as its name and last 4 characters. */
export interface KeyInfo {
  name: string;
  set: boolean;
  last4: string;
  provider?: string | null;
  /* How the last check came out; null while no key is stored. */
  status?: "verified" | "rejected" | "unchecked" | null;
  checked_at?: number | null;
  /* Where to get a key. */
  key_page?: string | null;
  /* Storing it makes a signed-in subscription's agents bill the key instead. */
  bills?: boolean;
  personal_keys_denied?: boolean;
  /* Set in the daemon's environment but not stored (POST /keys/{name}/import). */
  importable?: boolean;
}

/* Whether the provider can launch the way it connects (engine branch
   feat/connection-readiness): when not, why, and the one action that fixes it. */
export interface ConnectionReady {
  ok: boolean;
  reason: string | null;
  action: "install" | "sign_in" | "sign_out" | "renew" | "set_key" | null;
}

/* GET /providers/{p}/connection with its readiness: `blocked_by` "codex_login"
   when Codex's ChatGPT login wins over its API key, and the agents that
   stopped on this provider's credentials. */
export type ProviderConnection = ProviderConnectionDTO & {
  ready?: ConnectionReady | null;
  blocked_by?: "codex_login" | null;
  stopped_agents?: { id: string; name: string; profile: string }[];
};

export interface KeyTested {
  name: string;
  status: "verified" | "rejected" | "unchecked";
  checked_at: number | null;
}

export interface Config {
  user: Record<string, unknown>;
  repo?: Record<string, unknown>;
  /* Settings this project's own files set over the person's: key -> the file's scope. */
  overrides?: Record<string, "local" | "repo">;
  /* What the repo's local file itself sets for the keys whose effective value unions every scope's (rules). */
  local?: Record<string, unknown>;
  keys: KeyInfo[];
}

export interface DoctorCheck {
  level: string;
  name: string;
  detail: string;
}

/* POST /decisions (routes_actions.record_decision): a decision agents in the
   repo must follow, scoped to `paths` (none: the whole repo). An accepted
   decision on the same topic over the same paths refuses it (409) unless
   `supersedes` names that one (its id, or a unique prefix). */
export interface DecisionPut {
  repo: string;
  topic: string;
  decision: string;
  rationale?: string;
  paths?: string[];
  supersedes?: string;
}

/* The decision as recorded, and which sessions were told of it. */
export interface DecisionRecorded {
  decision: DecisionDTO & Record<string, unknown>;
  told: string[];
}

/* PATCH /config (routes_actions.patch_config): `values` into
   ~/.brindle/config.json ("user") or the repo's gitignored
   .brindle/config.local.json ("repo") or its committed .brindle/config.json
   ("shared"); only the repo config's own keys,
   each a value of its default's type, or null to unset it. `unset` (scope
   "repo") removes keys from the local file: a project's override, cleared. */
export interface ConfigPatch {
  scope: "user" | "repo" | "shared";
  repo?: string;
  values?: Record<string, unknown>;
  unset?: string[];
}

export interface ConfigUpdated {
  updated: string[];
  path: string;
}

/* GET and PATCH /user-settings (engine branch desktop/user-settings): the
   person's own settings that are not a repo's. `claude_permission_mode`
   (config.claude_permission_mode): "default" holds Claude's permission
   requests for the Inbox; "auto" lets Claude approve most commands itself.
   `opencode_permission_mode` (config.opencode_permission_mode), for OpenCode
   sessions whose profile sets none: "ask" keeps OpenCode's own prompts;
   "auto" lets edits run; "autonomous" asks nothing and brindle's rules decide
   each call, refusing what they can't check (asking again with the rules off).
   A PATCH with any other value is refused (400). */
export type ClaudePermissionMode = "default" | "auto";
export type OpenCodePermissionMode = "ask" | "auto" | "autonomous";

export interface VisualOffer {
  id: string;
  kind: string;
  counts: Record<string, number>;
  expires_at: number;
}

/* A builder's request to revise the plan version it is building (brindle.plan_revision_requests).
   "accepting": the person accepted, and the builder hasn't been sent their feedback yet. */
export interface RevisionRequest {
  id: string;
  plan_id: string;
  title: string;
  version: number;
  rev: number;
  reason: string;
  state: "open" | "accepting";
  /** The note kept with an Accept, still here if the request came back to be answered again. */
  note: string | null;
  requested_at: number;
}

export interface UserSettings {
  paused_session_retention?: "7" | "30" | "forever";
  provider_cli_updates?: ProviderUpdateMode;
  provider_cli_updates_locked?: boolean;
  visuals?: "on" | "off";
  /* The visuals feature itself (on unless turned off); `visuals` above is only the offers. */
  visuals_enabled?: "on" | "off";
  claude_permission_mode: ClaudePermissionMode;
  /* Absent from an engine older than this setting. */
  opencode_permission_mode?: OpenCodePermissionMode;
  /* Whether launched CLIs get the login shell's proxy and certificate settings
     (on unless turned off). Absent from an engine older than this setting. */
  login_shell_env?: "on" | "off";
  /* Whether a saved agent's instructions go to Claude Haiku for review: null until the person has said. */
  definition_review?: "on" | "off" | null;
}

/* GET /coding-tools: one declarative coding CLI and what the person chose for it
   (`auth` null: not set up). PATCH /coding-tools/{name} takes a CodingToolChange. */
export interface CodingToolDTO {
  name: string;
  title: string;
  allowed_auth: string[];
  /* It asks to trust brindle's worktrees before it runs there. */
  worktree_consent: boolean;
  auth: string | null;
  trust_worktree: boolean;
}

export type CodingToolChange = { auth?: string; trust_worktree?: boolean };

/* GET and PUT /debug (staff-only debug logging, owner decision): whether
   this account is staff, and whether debug logs upload to brindle. Only
   staff may turn it on. */
export interface DebugState {
  staff: boolean;
  enabled: boolean;
}

export type DebugLevel = "debug" | "info" | "warning" | "error";

/* POST /debug/log: one of the app's own events, uploaded with the engine's
   while debug logging is on. */
export interface DebugEntry {
  source: string;
  level: DebugLevel;
  message: string;
  detail?: Record<string, unknown>;
  app_version?: string;
}

/* POST /permissions (routes_actions.change_permissions). */
export type PermissionChange =
  | { op: "allow" | "deny"; kind: string; match: string; match_type?: string }
  | { op: "forget" | "accept"; id: string }
  | { op: "reset" };

export type PermissionChanged = { rule: string; describe: string } | { reset: true };

/* The permission policy (engine: brindle/permissions.py, brindle/permission_grants.py;
   routes in daemon/routes_read.py and routes_actions.py). Nothing is built in:
   every rule, the chosen preset's included, can be edited or removed. */
export type PermissionPreset = "autonomous" | "permissive" | "standard" | "secure";
/* What a request no rule covers does. */
export type PermissionUnmatched = "ask" | "allow" | "deny";
/* GET /permissions/report (permission_asks.report): how often requests asked over the last `days`, and why. */
export interface PermissionReport {
  days: number;
  decisions: number;
  asks: number;
  ask_rate: number;
  avg_wait_seconds: number | null;
  causes: { reason: string; count: number; kinds: string[]; avg_wait_seconds: number | null; example: string }[];
}
export type PermissionDecision = "allow" | "deny" | "ask";
export type PermissionKind = "read" | "write" | "edit" | "bash" | "fetch" | "mcp" | "other";
/* A saved action's kind: a request kind, or a git push. */
export type SavedActionKind = PermissionKind | "push";
/* exact | prefix | glob, or a named matcher: tracked, check, git-readonly, git-push, git-force (a force
   flag, a +refspec or a branch deletion), push ("<source> → <destination>[ @ <remote>]", @default for
   the repo's default branch; a saved push action's pattern always carries its remote), worktree,
   readonly-pipeline, rm-destructive. */
export type PermissionMatchType = "exact" | "prefix" | "glob" | "tracked" | "check" | "git-readonly" | "git-push"
  | "git-force" | "push" | "worktree" | "readonly-pipeline" | "rm-destructive";
export type PermissionLife = "session" | "time" | "forever";
/* How far a saved push approval may reach, narrowest first. */
export type PermissionLevel = "branch" | "destination" | "remote" | "repository" | "all";

/* POST /permissions/rules and PUT /permissions/rules/{id}: a PUT changes only the fields given
   (a preset's rule becomes the person's). `minutes` makes a timed rule, expiring that long from
   now; `expires: null` clears one. `limits` belongs to an ask rule. */
export interface PermissionRulePut {
  kind?: PermissionKind;
  match?: string;
  match_type?: PermissionMatchType;
  decision?: PermissionDecision;
  label?: string;
  limits?: PermissionLimitsDTO | null;
  minutes?: number | null;
  expires?: number | null;
}

/* POST /permissions/rules/{id}/exceptions: requests the rule stops applying to (a deny's exception). */
export interface PermissionExceptionPut {
  kind: PermissionKind;
  match: string;
  match_type?: "exact" | "prefix" | "glob";
}

/* POST /permissions/saved and PUT /permissions/saved/{id}: a saved allow or deny with its
   structured scope. A timed one (`life` "time") takes `minutes` and restarts its expiry on
   every PUT; one for a session takes `session` (the root agent); `repo` null means every repo. */
export interface SavedActionPut {
  kind?: SavedActionKind;
  pattern?: string;
  decision?: "allow" | "deny";
  scope?: string;
  level?: PermissionLevel | null;
  request?: Record<string, unknown>;
  life?: PermissionLife;
  minutes?: number | null;
  session?: string | null;
  repo?: string | null;
  note?: string;
}

/* POST /permissions/asks/decide: one decision on an Inbox item (AskGroupDTO.key). `scope` is one
   of the item's scope values; `mode` once | session | timed (with `minutes`) | forever | deny |
   always-deny, from the item's `modes`. */
export interface AskDecide {
  key: string;
  scope: string;
  mode: "once" | "session" | "timed" | "forever" | "deny" | "always-deny";
  minutes?: number;
}

export interface PermissionDeleted {
  deleted: string;
  describe?: string;
}

/* What an account action said (the CLI's own lines). */
export interface AccountSaid {
  messages: string[];
}

export interface CostBucket {
  dollars: number;
  tokens: number;
  unknown: number;
  free: number;
}

export interface Cost {
  days: number;
  total: CostBucket;
  by_model: Record<string, CostBucket>;
}

/* One quota window a provider reports (quota.Window): percent used, when it
   resets (epoch seconds), its length in minutes. `name` and `short` are the
   window's words ("5-hour", "5h"), or for a one-model cap its model's name
   in both ("Fable"). */
export interface UsageWindow {
  used: number;
  resets_at: number | null;
  minutes: number | null;
  name: string;
  short: string;
}

/* A provider's entry in GET /usage: `known` false when brindle has nothing
   current about it; `limited` while it refuses work, until `limited_until`. */
export interface ProviderUsage {
  provider: string;
  known: boolean;
  limited: boolean;
  limited_until: number | null;
  updated_at: number | null;
  windows: UsageWindow[];
}

/* A provider near its limit: refusing work, at 97% of its fullest window (provider_health.CLOSING_PERCENT),
   or resetting a window within the hour; `resets_at` is when that ends. */
export interface UsageNear {
  provider: string;
  reason: "limited" | "high" | "resets_soon";
  used: number | null;
  resets_at: number | null;
}

/* GET /usage (routes_read.get_usage): every provider, and the near ones worst first. */
export interface Usage {
  providers: ProviderUsage[];
  near: UsageNear[];
  claude_usage_scope?: string | null;
  codex_usage_scope?: string | null;
}

/* POST /sessions (routes_actions.start_session → service.sessions.start). */
export interface StartSession {
  repo: string;
  chat_private?: boolean;
  /* The supervisor's CLI (claude, codex ...); the repo's default when omitted. */
  provider?: string;
  prompt?: string;
  /* Files the first message comes with. */
  attachments?: { name: string; data_base64: string }[];
  /* The new session's name, kept with it (listed instead of its goal). */
  name?: string;
  watch?: boolean;
  /* The repo's default when omitted. */
  autopilot?: boolean;
  /* Start in this branch's (or this worktree's) checkout instead of the repo's. */
  branch?: string;
  worktree?: string;
  /* The answer to a "running" SessionConflict: a choice key and the session it applies to. */
  choice?: string;
  session_id?: string;
  /* With provider "native": the lead's model and the native profile it comes from (a NativeLead's). */
  model?: string;
  profile?: string;
}

/* A model a session's lead can run on in brindle's own loop (native.leads.Lead). */
export interface NativeLead {
  /* What POST /sessions takes with provider "native". */
  model: string;
  label: string;
  /* What pays for it: "Anthropic key", "Bedrock", "This machine"… */
  pays: string;
  profile: string | null;
}

/* What the CLI prints along the way (service.sessions.Note). */
export interface Note {
  text: string;
  tone: "" | "ok" | "warn";
}

/* A started session, or (choice "o") the running one to open instead. */
export type StartResult = (SessionDTO & { notes: Note[] }) | { opened: SessionDTO };

/* POST /demo (routes_actions.start_demo): the session started in `brindle demo`'s practice repo, and that repo's root. */
export type DemoResult = SessionDTO & { repo: string; notes: Note[] };

export interface ContinueResult {
  state: "recovered" | "running" | "resumed";
  restarted: number;
  session: SessionDTO;
  notes: Note[];
}

/* A 409 that asks the person to choose before anything happens
   (service.sessions.Conflict): e.g. sessions already running in the repo. */
export interface SessionConflict {
  kind: "running" | "paused";
  message: string;
  /* Index into `sessions` of the default pick. */
  default: number;
  choices: { key: string; label: string }[];
  sessions: SessionDTO[];
}

/* POST /inbox/{id}/{action} (daemon/routes_actions.py inbox_action).
   "permission" (engine branch desktop/permission-items) takes {request,
   digest, choice}: the person's answer to the request the item showed.
   "choose" takes {token, choice} or {token, text}: one of a question item's `choices`, or the person's own words,
   given in the agent's question menu; `token` is the item's request_id (a newer question refuses it with a 409). */
export type InboxAction = "answer" | "choose" |"approve" | "reject" | "accept" | "decline" | "review" | "merge" | "read" | "permission" | "dismiss" | "pr-not-now" | "provider-update" | "media-approve" | "media-edit" | "media-skip";

/* What an action answers: a message or status, a reviewer, or a job id. */
export interface InboxActionResult {
  message?: string;
  revision?: number;
  status?: string;
  reviewer?: string | null;
  checks_running?: boolean;
  job?: string;
  kind?: string;
  read?: unknown;
  /* A permission answer: how it went in, and whether the request then cleared. */
  choice?: string;
  via?: string;
  cleared?: boolean;
  rule?: string | null;
}

/* POST /agents/{id}/message, /close, /kill (routes_actions.py). `status` is
   agents.send_message's own word for how the message went (queued, delivered ...). */
export interface MessageResult {
  status: string;
}

/* POST /agents/{id}/permission: allow_pattern keeps `pattern` (an allowed_tools
   entry covering the call; the exact call when left out) for the agent's profile. */
export interface NativePermissionAnswer {
  request: string;
  answer: "allow_once" | "allow_pattern" | "deny";
  pattern?: string;
}

/* `delivered`: the loop has it; `ignored`: the request was answered already or no longer held. */
export interface NativePermissionResult {
  request: string;
  answer?: string;
  rule?: string | null;
  delivered?: boolean;
  ignored?: boolean;
  outcome?: string | null;
}

/* `stopped`: the agent was still running and had to be stopped first. */
export interface CloseResult {
  closed: string;
  stopped: boolean;
}

export interface KillResult {
  killed: string;
}

/* POST /agents/{id}/rewind (routes_actions.rewind_agent, brindle/rewind.py):
   the worktree back to how it was after turn `to`, the worker stopped and a
   fresh one started there (on `profile`, default the same) with a brief of
   turns 1..to and `note`. A job; job.done's result is the fresh worker. */
export interface Rewind {
  to: number;
  profile?: string;
  note?: string;
}

export interface Rewound {
  agent: string;
  workspace_id: string;
}

export interface SwitchProviderTarget {
  billing_revision?: string;
  workers: number;
  provider: string;
  installed: boolean;
  signed_in: boolean;
  percent_left: number | null;
  per_token: boolean;
  current: boolean;
  available: boolean;
  /* Excluded from automatic routing: listed, but the person has to pick it. */
  excluded?: boolean;
}

/* POST /sessions/{root}/handover (routes_actions.handover_session): `to` is a
   branch name or a worktree path (workspaces.checkout_for_target); `note`
   becomes the new supervisor's first message. */
export interface Handover {
  to: string;
  note?: string;
}

/* POST /sessions/{root}/transfer (routes_actions.transfer_session, engine
   branch desktop/transfer-route): a scratch session's commits replayed onto
   a new branch of the repo at `target_path` (scratch.transfer_to_repo);
   `branch` defaults to brindle/from-<scratch>. Refused at once (400
   "invalid") for a session that isn't scratch; otherwise a job
   ("session.transfer") whose failure says why (a folder outside a git
   repo, a conflict replaying the work). Sent again while it runs, the same
   target and branch get the same job, another target a 409. */
export interface Transfer {
  target_path: string;
  branch?: string;
}

/* job.done's result: the workspace made in the target repo, and how many commits moved. */
export interface Transferred {
  workspace_id: string;
  branch: string;
  repo_root: string;
  commits: number;
}

/* GET /storage (disk.storage_report): brindle's disk use. A worktree is
   Tree.to_json: `removable` false with `reason` (uncommitted changes, a live
   session, not brindle's, still in use) when Clean would keep it. */
export type StorageState = "merged" | "abandoned" | "active";

export interface StorageWorktree {
  path: string;
  repo_root: string;
  branch: string;
  sha: string;
  state: StorageState;
  /* Epoch seconds: its last commit, checkout or creation. */
  last_activity: number;
  dirty: boolean;
  live: boolean;
  owned: boolean;
  size: number;
  build_size: number;
  workspace_id: string | null;
  removable: boolean;
  reason: string | null;
}

export interface StorageCategory {
  name: string;
  size: number;
  detail: string;
}

export interface StorageReport {
  worktrees: StorageWorktree[];
  categories: StorageCategory[];
  /* Bytes Clean and retention could give back. */
  reclaimable: number;
  free_bytes: number | null;
  low_disk: string | null;
  dead_branches: { repo_root: string; name: string; sha: string; last_commit: number; merged: boolean }[];
  /* Epoch seconds the report shown was measured; null: none yet (the fields
     above are then empty). Older engines leave both fields out. */
  measured_at?: number | null;
  /* A measurement is under way or queued (on its own thread): read again for its result. */
  refreshing?: boolean;
  /* Why the last measurement failed (the report shown, if any, is the last good one);
     the engine tries again only when asked (`fresh`) or a while later. */
  error?: string | null;
}

/* A report about to be replaced, or with nothing measured and no failure: read again shortly. */
export function storagePending(r: StorageReport): boolean {
  return r.refreshing === true || (r.measured_at === null && !r.error);
}

/* POST /storage/clean (disk.clean): what went, and what was kept and why
   (the engine refuses a dirty or live worktree). */
export interface StorageCleaned {
  removed: { path: string; repo_root: string; branch: string; state: StorageState; size: number; archived: string | null; branch_kept: string | null }[];
  kept: { path: string; reason: string }[];
}

export interface DaemonConfig {
  /* Where the daemon listens, e.g. http://127.0.0.1:47321 (routes live under /v1). */
  baseUrl: string;
  /* The per-start token from ~/.brindle/daemon.json. */
  token: string;
  fetch?: typeof fetch;
  /* Opens the client's own sockets (visualLive); a DOM WebSocket when absent. */
  connect?: WebSocketFactory;
}

export interface LiveDocState {
  author: string;
  lock: "sign_off" | "author_offline" | null;
  version: {
    /* The frozen Library revision used by review requests, and its approval number when known. */
    id: number;
    approvalNumber?: number | null;
    /* This computer's own number for the version it holds at that revision, null when it holds none. */
    localVersion?: number | null;
    writers: string[];
    signOffs: string[];
    /* Signers whose approval is optional, when sent by the daemon. */
    optionalSignOffs?: string[];
    snapshot: string;
  } | null;
  /* The gate for this live version, including any org policy checks. */
  gate?: Plan["gate"];
}

/* A Freeze or Reopen the daemon couldn't do, sent to the window that asked. */
export interface LiveRefusal {
  action: "freeze" | "reopen";
  reason: string;
}

/* What a shared design doc's live channel delivers (DaemonClient.visualLive). */
export interface LiveHandlers {
  /* Loro update bytes to import: the doc as it is first (a snapshot), then each other writer's change. */
  onUpdate(bytes: Uint8Array): void;
  /* Another writer's presence in one section's text: Loro EphemeralStore bytes to apply. */
  onAwareness(section: string, bytes: Uint8Array): void;
  onState?(state: LiveDocState): void;
  /* The number this window writes under, a decimal string (relay numbers pass 2**53): set it with
     LoroDoc.setPeerId once the snapshot is in and before the first edit. null: none is free yet,
     so the text stays read only until one arrives. Never sent: write under the doc's own number. */
  onPeer?(peer: `${number}` | null): void;
  /* This window's Freeze or Reopen didn't happen (refused, or its edits couldn't reach the relay
     first): the lock and the text stay as they were, and `reason` says why. */
  onRefused?(refused: LiveRefusal): void;
  /* The channel closed: 4401 a wrong token, 4404 no live text for this visual,
     1006 the connection dropped, LIVE_RELOAD the daemon replaced the text (open the channel
     again for the new one). Locks arrive as state and keep the channel open. */
  onClose?(code: number): void;
}

/* The live channel's close code when the daemon replaced the doc's text (api/liveProtocol.ts). */
export { LIVE_RELOAD };

export interface LiveChannel {
  /* A local change, as LoroDoc.subscribeLocalUpdates hands it over. */
  sendUpdate(bytes: Uint8Array): void;
  /* This writer's caret and name in `section`, as EphemeralStore.subscribeLocalUpdates hands them over. */
  sendAwareness(section: string, bytes: Uint8Array): void;
  freeze(): void;
  reopen(): void;
  /* This window's person changed the review (signed off): every window is told the frozen version again. */
  refresh(): void;
  close(): void;
}

/* Bytes as base64 and back (api/base64.ts): the live channel's frames are text. */
export { fromBase64, toBase64 };

/* GET/POST/DELETE /github/connection. `expires_at` is an ISO date or unix seconds (the contract doesn't say), or null. */
export interface GithubConnection {
  connected: boolean;
  login: string | null;
  route: "gh" | "token" | "device" | null;
  storage: "keychain" | "file" | null;
  expires_at: string | number | null;
  needs_reconnect: boolean;
  gh_available: boolean;
  /* GitHub's device flow can be offered (absent from an older engine). */
  device_available?: boolean;
  /* Where a device flow's repositories are chosen. */
  install_url?: string | null;
  /* A device flow still waiting on the person: all of it when started, then only the interval. */
  device?: { interval: number; user_code?: string | null; verification_uri?: string | null; device_code?: string | null; expires_in?: number | null } | null;
}

export interface MediaReleaseLink {
  available: boolean;
  connected: boolean;
  baseUrl: string;
  repos: string[];
  failure: string | null;
  failureKind: "keychain" | "send" | null;
  keychainFailed: boolean;
}

export type GithubConnect = { route: "gh" } | { route: "token"; token: string } | { route: "device"; device_code?: string; interval?: number; cancel?: boolean };

/* `store` is the daemon's opaque name for the store Media uses now, and `enabled` that store's own switch: null when it
   can't say. An older daemon sends neither, or only the store. */
export type MediaServerSession = { available: boolean; connected: boolean; store?: string; enabled?: boolean | null; saved?: string };

/* A server's refusal (api/errors.ts). */
export { DaemonError };

type Query = Record<string, string | number | null | undefined>;

/* A bus event as DaemonClient.onBus hands it over: its kind and payload (a "resnapshot" kind for a gap
   in the stream, with its reason). */
export interface BusNote {
  kind: string;
  payload: Record<string, unknown>;
}

/* GET /v1/chat/slack (b2): the organization's Slack connection, and whether the person's own Slack user is linked. */
export interface ChatSlackState {
  connected: boolean;
  team?: { id: string; name?: string | null } | null;
  connected_by?: string | null;
  connected_at?: number | null;
  user_linked?: boolean;
}

function chatConvPath(conv: string): string {
  return `/chat/conversations/${encodeURIComponent(conv)}`;
}

export interface ChatOpenChannelDTO {
  conv: string;
  name: string;
  topic: string;
}

type ChatAccount = { org: string; sub: string };

function expectedAccount(account?: ChatAccount): Query {
  if (!account) return {};
  if (!account.org || !account.sub) throw new Error("Missing Team chat account");
  return { expected_org: account.org, expected_sub: account.sub };
}

export class DaemonClient {
  // Before any reads on this connection, including sync's first snapshot.
  readonly createdAt = Date.now() / 1000;
  readonly baseUrl: string;
  readonly token: string;
  private readonly fetchImpl: typeof fetch;
  private readonly connect?: WebSocketFactory;
  private inboxAcknowledgements = 0;
  /* Sessions this client started whose terminal hasn't attached yet (sessionAttached): when each was asked for. */
  private readonly starting = new Map<string, number>();
  private readonly busListeners = new Set<(event: BusNote) => void>();
  /* Sync reads begun before an action settled cannot restore its old card.
     Ordinary stream traffic leaves this generation alone. */
  get inboxGeneration(): number {
    return this.inboxAcknowledgements;
  }

  constructor(config: DaemonConfig) {
    this.baseUrl = config.baseUrl.replace(/\/+$/, "");
    this.token = config.token;
    this.fetchImpl = config.fetch ?? ((input, init) => fetch(input, init));
    this.connect = config.connect;
  }

  meta() {
    return this.get<Meta>("/meta");
  }

  activePing() {
    return activePing(this.get.bind(this), this.post.bind(this));
  }

  /* Ask the engine to bring this session back next (a no-op when it already has). */
  prioritize(root: string) {
    return this.post<unknown>("/recovery/prioritize", { root });
  }

  /* Tell the engine which session is on screen: after a restart, it brings that one back first. */
  viewed(root: string) {
    return this.post<unknown>("/recovery/viewed", { root });
  }

  repos() {
    return this.get<Repo[]>("/repos");
  }

  /* `git clone url` into `parent_dir` (engine branch feat/repo-clone-route),
     a job (repo.clone): job.progress carries each `line` git prints,
     job.done the clone's `path`, job.failed git's own message (an auth
     failure among them). */
  cloneRepo(url: string, parent_dir: string) {
    return this.post<Job>("/repos/clone", { url, parent_dir });
  }

  /* Starts Apple's installer for the Command Line Developer Tools (`xcode-select --install`);
     only ever from a click. */
  installDeveloperTools() {
    return this.post<{ started: boolean }>("/developer-tools/install", {});
  }

  /* Connect GitHub (engine branch feat/connect-github): how brindle reaches private
     repositories over HTTPS. Typed here by hand until api-schema.json has the routes.
     POST throws a DaemonError coded github_token_invalid or github_gh_unavailable. */
  githubConnection() {
    return this.get<GithubConnection>("/github/connection");
  }

  connectGithub(body: GithubConnect) {
    return this.post<GithubConnection>("/github/connection", body);
  }

  disconnectGithub() {
    return this.delete<GithubConnection>("/github/connection", {});
  }

  /* A folder on this machine, as a repo brindle works in. */
  openRepo(path: string, init = false) {
    return this.post<Repo>("/repos/open", { path, ...(init ? { init: true } : {}) });
  }

  sessions(repo: string) {
    return this.get<SessionDTO[]>("/sessions", { repo });
  }

  /* Throws a DaemonError with `conflict` set when sessions already run in the
     repo: ask, then call again with `choice` and `session_id`. */
  /* `clicked`: when the person asked for this start (epoch seconds; now unless given). A start answering
     another's conflict passes that start's, so the session's ready line runs from the one click. */
  async startSession(body: StartSession, { clicked = Date.now() / 1000 }: { clicked?: number } = {}) {
    const started = await this.post<StartResult>("/sessions", body);
    if (!("opened" in started)) {
      this.starting.set(started.id, clicked);
      void reportFunnelStep(this, "first_session");
      void sendActivePingOnUse(this);
    }
    return started;
  }

  /* Session `root`'s terminal has attached to its pane. For one this client started (startSession), the engine
     hears it with when that start was asked for: the end of its "ready detail" log line. Once per start; a
     failure is only a missed log line. */
  sessionAttached(root: string): void {
    const clicked = this.starting.get(root);
    if (clicked === undefined) return;
    this.starting.delete(root);
    void this.post<unknown>("/sessions/attached", { root, at: Date.now() / 1000, clicked }).catch(() => undefined);
  }

  setRepoGitIdentity(repo: string, name: string, email: string) {
    return this.post<{ saved: boolean }>("/repos/git-identity", { repo, name, email });
  }

  /* `brindle demo` from the app: a practice repo of brindle's own (never one of the person's)
     and a session started there, on the CLI this Mac is signed in to. Throws a DaemonError with
     `preflight` set as startSession does, and `repo` the practice repo kept for it (the next
     start launches there), and code "airgap" in air-gap mode. */
  async startDemo() {
    const result = await this.post<DemoResult>("/demo", {});
    void reportFunnelStep(this, "first_session");
    void sendActivePingOnUse(this);
    return result;
  }

  /* DELETE /demo: the practice repo a held demo kept goes (the person didn't go on with it). */
  cancelDemo() {
    return this.delete<{ removed: string[] }>("/demo", {});
  }

  /* Resume a paused session (or recover its chat if it has stopped). */
  continueSession(root: string) {
    return this.post<ContinueResult>(`/sessions/${encodeURIComponent(root)}/continue`);
  }

  /* POST /sessions/{root}/rename (routes_actions.rename_session): an empty
     name clears it, and the session is listed by its goal again. */
  renameSession(root: string, name: string) {
    return this.post<{ id: string; name: string | null }>(`/sessions/${encodeURIComponent(root)}/rename`, { name });
  }

  /* The ids of the agents it paused. */
  pauseSession(root: string) {
    return this.post<{ paused: string[] }>(`/sessions/${encodeURIComponent(root)}/pause`);
  }

  /* Closes the whole session: its supervisor and every agent under it are
     stopped and hidden (the session leaves GET /sessions); branches and
     worktrees stay. `closed`: the agents it closed; `stopped`: those of them
     that were running. Closing twice closes nothing more. */
  closeSession(root: string) {
    return this.post<{ closed: string[]; stopped: string[] }>(`/sessions/${encodeURIComponent(root)}/close`);
  }

  switchProviderTargets(root: string) {
    return this.get<{ targets: SwitchProviderTarget[]; workers: number }>(`/sessions/${encodeURIComponent(root)}/switch-provider`);
  }

  /* `excluded`: the form showed that this provider is excluded from automatic routing. */
  switchProvider(root: string, provider: string, per_token: boolean, billing_revision?: string, excluded?: boolean) {
    return this.post<{ root_id: string; workers_moved: number }>(`/sessions/${encodeURIComponent(root)}/switch-provider`, { provider, per_token, billing_revision, excluded });
  }

  /* The new supervisor's session: the goal, milestones, workers and queued
     tasks move to it, and this one is paused. */
  handover(root: string, body: Handover) {
    return this.post<SessionDTO>(`/sessions/${encodeURIComponent(root)}/handover`, body);
  }

  /* A scratch session's work into a real repo: a job whose result is a Transferred. */
  transfer(root: string, body: Transfer) {
    return this.post<Job>(`/sessions/${encodeURIComponent(root)}/transfer`, body);
  }

  /* Whether brindle judges the session ready for a PR, and what is missing when not. */
  prReadiness(root: string) {
    return this.get<SessionReadiness>(`${this.sessionPath(root)}/pr/readiness`);
  }

  /* The session branch against its PR base, including work still in progress. */
  sessionDiff(root: string) {
    return this.get<SessionDiff>(`${this.sessionPath(root)}/diff`);
  }

  /* The PR's title and body as brindle drafts them. */
  prDraft(root: string) {
    return this.get<PrDraft>(`${this.sessionPath(root)}/pr/draft`);
  }

  /* Every tracked file of the session's checkout. */
  sessionTree(root: string) {
    return this.get<SessionTree>(`${this.sessionPath(root)}/tree`);
  }

  /* Any file of the session's checkout, with the blob the edit below takes. */
  sessionFile(root: string, path: string) {
    return this.get<FileContent>(`${this.sessionPath(root)}/file`, { path });
  }

  /* The edit, committed on the session branch; without `base`, a new file. */
  putSessionFile(root: string, body: { path: string; content: string; base?: string }) {
    return this.put<SessionFileEdited>(`${this.sessionPath(root)}/file`, body);
  }

  deleteSessionFile(root: string, body: { path: string; base: string }) {
    return this.delete<SessionFileEdited>(`${this.sessionPath(root)}/file`, body);
  }

  /* Pushes the session branch and opens its PR: a job whose result carries the URL. */
  openSessionPr(root: string, body: OpenSessionPr = {}) {
    return this.post<Job>(`${this.sessionPath(root)}/pr`, body);
  }

  /* Pushes the session's commits not on its open PR yet, through the same checks: a job. */
  pushSessionPr(root: string) {
    return this.post<Job>(`${this.sessionPath(root)}/pr/push`, {});
  }

  snapshot(repo?: string) {
    return this.get<WorkspaceDTO[]>("/snapshot", { repo });
  }

  /* A session's chat alone, in its workspace's row as the snapshot gives it (routes_read.session_view):
     read without queueing behind the snapshot's rendering, which takes seconds while sessions come back. */
  sessionView(root: string) {
    return this.get<WorkspaceDTO>(`${this.sessionPath(root)}/view`);
  }

  /* The session's tokens so far, finished workers and reviewers included; null from an older engine.
     Read when asked (it reads transcripts), never with the snapshot. */
  sessionTokens(root: string) {
    return this.get<WorkspaceDTO>(`${this.sessionPath(root)}/view`, { tokens: "1" }).then((ws) => ws.session_tokens ?? null);
  }

  /* null when the session has no goal set. */
  goal(repo: string, root?: string) {
    return this.get<GoalDTO | null>("/goal", { repo, root });
  }

  /* Autopilot on or off for the session's goal. */
  setGoalEnabled(root: string, enabled: boolean) {
    return this.post<GoalEnabledAck>("/goal/enabled", { root, enabled });
  }

  resolvePlanOffer(root: string, offer: string, accept: boolean) {
    return this.postInbox<{ accepted: boolean }>("/goal/plan-offer", { root, offer, accept });
  }

  /* A handover card's answer (engine brindle.handover.answer): one of the
     card's `choices` ids. A second answer finds the card taken. */
  answerHandover(id: string, choice: string) {
    return this.postInbox<{ done: string }>(`/handovers/${encodeURIComponent(id)}`, { choice });
  }

  inbox(repo?: string, account?: ChatAccount) {
    return this.get<InboxItemDTO[]>("/inbox", { repo, ...expectedAccount(account) });
  }

  /* `id` is the item's agent_id (an org notice's notice_id for "read"). A long
     action (merge) answers with a job, whose end arrives on the bus. */
  inboxAction(id: string, action: InboxAction, body: Record<string, unknown> = {}) {
    return this.postInbox<InboxActionResult>(
      `/inbox/${encodeURIComponent(id)}/${encodeURIComponent(action)}`,
      body,
    );
  }

  /* POST /inbox/read (routes_actions.inbox_read): team rows read by their item_keys, for this person on every machine. */
  markInboxRead(keys: string[], expectedSub?: string) {
    return this.postInbox<{ read: string[] }>("/inbox/read", { item_keys: keys, expected_sub: expectedSub });
  }

  agent(id: string) {
    return this.get<AgentDTO>(`/agents/${encodeURIComponent(id)}`);
  }

  transcript(id: string, after = "0") {
    return this.get<Transcript>(`/agents/${encodeURIComponent(id)}/transcript?after=${encodeURIComponent(after)}`);
  }

  /* The person's message, queued until the agent is idle. */
  message(id: string, text: string, typed?: boolean) {
    return this.post<MessageResult>(`/agents/${encodeURIComponent(id)}/message`, { text, typed });
  }

  /* POST /agents/{id}/permission (routes_actions.answer_native_permission): the
     person's answer to native agent `id`'s permission_request `request`, held
     for the app. The first answer wins; a later one comes back `ignored`. */
  answerNativePermission(id: string, body: NativePermissionAnswer) {
    return this.post<NativePermissionResult>(`/agents/${encodeURIComponent(id)}/permission`, body);
  }

  /* POST /agents/{id}/resend (routes_actions.resend_native_request): send native agent `id`'s
     waiting model request now, cutting short the wait of its `backoff` event `request`. */
  resendNative(id: string, request: string) {
    return this.post<{ delivered: boolean }>(`/agents/${encodeURIComponent(id)}/resend`, { request });
  }

  /* POST /agents/{id}/stop (routes_actions.stop_agent_turn): the person's Stop for
     native agent `id`'s running turn. `stopped` false: no turn was running. */
  stopAgent(id: string) {
    return this.post<{ stopped: boolean; status: string }>(`/agents/${encodeURIComponent(id)}/stop`, {});
  }

  /* Chat stubs (501 until implemented). The queue is AgentDTO.chat_queue in
     snapshots. Byte attachments are part of the message, with no source path. */
  /* `typed`: the person keyed the whole message in (see Composer). */
  chatSend(id: string, message: ChatMessageDTO, typed = false) {
    return this.post<ChatResultDTO>(`/agents/${encodeURIComponent(id)}/chat/send`, typed ? { ...message, typed } : message);
  }

  chatEnqueue(id: string, message: ChatMessageDTO, typed = false) {
    return this.post<ChatResultDTO>(`/agents/${encodeURIComponent(id)}/chat/queue`, typed ? { ...message, typed } : message);
  }

  chatRemove(id: string, messageId: string) {
    return this.delete<{ removed: string }>(`/agents/${encodeURIComponent(id)}/chat/queue/${encodeURIComponent(messageId)}`, {});
  }

  chatSendNow(id: string, messageId: string) {
    return this.post<ChatResultDTO>(`/agents/${encodeURIComponent(id)}/chat/queue/${encodeURIComponent(messageId)}/send-now`, {});
  }

  /* Team chat (routes_chat.py; docs/design/team-chat/spec.md 5.6). Reads answer from the daemon's
     cache; a send, edit or delete is queued in its outbox and answered 202 with the pending row; the
     rest wait on the server. A refusal carries the server's code (DaemonError). */
  chatState() {
    return this.get<ChatStateDTO>("/chat");
  }

  /* A window of a conversation: the newest `limit`, or those before or after a seq. */
  chatMessages(conv: string, query: { before?: number; after?: number; limit?: number } = {}, account?: ChatAccount) {
    return this.get<ChatPageDTO>(`${chatConvPath(conv)}/messages`, { ...query, ...expectedAccount(account) });
  }

  /* A thread, filled from the server on open; `stale` when the server could not be asked. */
  chatThread(conv: string, root: number, query: { before?: number; after?: number; limit?: number } = {}, account?: ChatAccount) {
    return this.get<ChatPageDTO>(`${chatConvPath(conv)}/threads/${root}`, { ...query, ...expectedAccount(account) });
  }

  chatPost(conv: string, send: ChatSendDTO, account?: ChatAccount) {
    return this.post<ChatPostResult>(`${chatConvPath(conv)}/messages`, send, expectedAccount(account));
  }

  /* Team chat l2: a file's bytes ({name, data_base64}, never a path) into the outbox; a message names it by the
     returned `file` key in `files`, and it is uploaded (masked, if text) before that message. */
  chatUpload(conv: string, attachment: ChatAttachmentDTO, account?: ChatAccount) {
    return this.post<ChatFileDTO>(`${chatConvPath(conv)}/files`, attachment, expectedAccount(account));
  }

  /* A file a message carries, by its server id, as bytes (kept on this machine once fetched). */
  async chatFileBytes(file: string, account?: ChatAccount, signal?: AbortSignal, maxBytes?: number): Promise<Blob> {
    let response: Response;
    try {
      response = await this.fetchImpl(this.url(`/chat/files/${encodeURIComponent(file)}`, expectedAccount(account)), {
        signal,
        headers: { Authorization: `Bearer ${this.token}` } });
    } catch (e) {
      throw new DaemonError("unreachable", e instanceof Error ? e.message : String(e), 0);
    }
    if (!response.ok) {
      const got = (await response.json().catch(() => undefined)) as { error?: { code?: string; message?: string } } | undefined;
      throw new DaemonError(got?.error?.code ?? "http", got?.error?.message ?? response.statusText, response.status);
    }
    if (maxBytes === undefined) return response.blob();
    if (Number(response.headers.get("content-length")) > maxBytes || !response.body) {
      await response.body?.cancel();
      throw new Error("File preview unavailable");
    }
    const reader = response.body.getReader();
    const chunks: Uint8Array<ArrayBuffer>[] = [];
    let size = 0;
    try {
      for (;;) {
        const { done, value } = await reader.read();
        if (done) return new Blob(chunks);
        size += value.byteLength;
        if (size > maxBytes) throw new Error("File preview unavailable");
        chunks.push(new Uint8Array(value));
      }
    } finally {
      await reader.cancel().catch(() => {});
      reader.releaseLock();
    }
  }

  /* Ask a teammate (UC-48): a request to take Library plan `doc`, sent to `to` (a sub) in conversation `conv`. */
  chatAskTeammate(conv: string, ask: { to: string; client_id: string } &
    ({ doc: string; title: string; text?: string } | { request: string }), account?: ChatAccount) {
    return this.post<ChatPostResult>(`${chatConvPath(conv)}/ask-teammate`, ask, expectedAccount(account));
  }

  /* A Library document as a chat message shows it: title and kind, its stage, and whether this person may open it. */
  chatLibraryLinks(doc: string, account?: ChatAccount) {
    return this.get<{ links: ChatLibraryLinkDTO[]; review?: ChatLibraryReviewDTO | null }>(
      `/chat/library/${encodeURIComponent(doc)}/links`, expectedAccount(account));
  }

  /* The same for several documents in one request: `docs` answers each one the engine could read. An engine
     without `also` answers for the first alone, with no `docs` (api/libraryReads). */
  chatLibraryLinksMany(docs: string[], account?: ChatAccount) {
    const [first, ...also] = docs;
    return this.get<Awaited<ReturnType<DaemonClient["chatLibraryLinks"]>>
      & { docs?: Record<string, Awaited<ReturnType<DaemonClient["chatLibraryLinks"]>>> }>(
      `/chat/library/${encodeURIComponent(first)}/links`, { ...expectedAccount(account), also: also.join(",") });
  }

  /* Team chat r2: a channel's board order (saved whole from the version read; 409 `conflict` carries the
     current one as `order`), a rule suggestion's decision, and the org's team rules. */
  chatOrder(conv: string, account?: ChatAccount) {
    return this.get<ChatOrderDTO>(`${chatConvPath(conv)}/order`, expectedAccount(account));
  }

  chatPutOrder(conv: string, order: ChatOrderDTO, account?: ChatAccount) {
    return this.put<ChatOrderDTO>(`${chatConvPath(conv)}/order`, order, expectedAccount(account));
  }

  /* The team's undecided rule suggestions. A server without the list answers 404: none to show, not an error. */
  chatSuggestions(account?: ChatAccount) {
    return this.get<{ suggestions: ChatSuggestionCard[] }>("/chat/suggestions", expectedAccount(account))
      .catch((e: unknown) => {
        if (e instanceof DaemonError && e.status === 404) return { suggestions: [] };
        throw e;
      });
  }

  /* A team suggestion takes no `conv`: the server answers one with a 409. An outside agent's proposal id (UC-84,
     UC-85) takes its `conv`: Add accepts it, Not now rejects it (`text`: the reason); `library` is the title of
     the Library item an accepted proposal queued. */
  chatDecide(suggestion: string, body: { action: "add" | "not_now" | "undo"; scope?: TeamRuleScopeKind; text?: string; conv?: string; expect_undecided?: boolean; expect?: string }, account?: ChatAccount) {
    return this.post<{ decided?: string; rule?: { name?: string; version?: number } | null; committed?: string | null; library?: string | null; publication?: "queued" | "published" | null }>(
      `/chat/suggestions/${encodeURIComponent(suggestion)}/decide`, body, expectedAccount(account));
  }

  /* The outside agents' Library proposals waiting on a person, in one conversation or all of the person's. */
  chatProposals(conv?: string, account?: ChatAccount, proposal?: string, cursor?: string) {
    return this.get<{ proposals: ChatProposalDTO[]; next_cursor?: string | null }>("/chat/proposals", {
      conv, proposal, cursor, ...expectedAccount(account),
    });
  }

  chatRules(account?: ChatAccount, { fresh = false } = {}) {
    return this.get<TeamRulesDTO>("/chat/rules", { ...expectedAccount(account), fresh: fresh ? 1 : undefined });
  }

  chatPutRule(name: string, rule: { text: string; scope: TeamRuleScope }, account?: ChatAccount, ifVersion?: number) {
    return this.put<TeamRulesDTO>(`/chat/rules/${name.split("/").map(encodeURIComponent).join("/")}`, rule,
      { ...expectedAccount(account), if_version: ifVersion });
  }

  chatDeleteRule(name: string, account?: ChatAccount, ifVersion?: number) {
    const path = `/chat/rules/${name.split("/").map(encodeURIComponent).join("/")}`;
    return this.request<TeamRulesDTO>(this.url(path, { ...expectedAccount(account), if_version: ifVersion }), { method: "DELETE" });
  }

  chatEdit(conv: string, seq: number, text: string, root?: number, account?: ChatAccount) {
    return this.patch<ChatPendingDTO>(`${chatConvPath(conv)}/messages/${seq}`, { text, ...(root ? { root } : {}) }, expectedAccount(account));
  }

  chatReact(conv: string, seq: number, reaction: ChatReactDTO, account?: ChatAccount) {
    return this.put<{ message: ChatPostDTO }>(`${chatConvPath(conv)}/messages/${seq}/reactions`, reaction, expectedAccount(account));
  }

  chatDelete(conv: string, seq: number, root?: number, account?: ChatAccount) {
    return this.request<ChatPendingDTO>(this.url(`${chatConvPath(conv)}/messages/${seq}`, { root, ...expectedAccount(account) }), { method: "DELETE" });
  }

  chatCreate(body: { type: "channel" | "dm"; name?: string; visibility?: "open" | "private"; members?: Who[] }, account?: ChatAccount) {
    return this.post<ChatConvDTO>("/chat/conversations", body, expectedAccount(account));
  }

  /* The open channels the person is not in, and joining one. */
  chatOpenChannels(account: ChatAccount) {
    return this.get<{ conversations: ChatOpenChannelDTO[] }>("/chat/conversations/open", expectedAccount(account));
  }

  chatThreads(account?: ChatAccount) {
    return this.get<{ threads: ChatFollowedThread[] }>("/chat/threads", expectedAccount(account));
  }

  chatJoin(conv: string, account: ChatAccount) {
    return this.post<ChatConvDTO>(`${chatConvPath(conv)}/join`, {}, expectedAccount(account));
  }

  /* `if_version`: the version the app was showing (ChatConvDTO.version); a 409 conflict carries the
     conversation as it is now (`conversation`). */
  chatPatch(conv: string, change: { name?: string; topic?: string; state?: "active" | "archived"; if_version?: number }, account?: ChatAccount) {
    return this.patch<ChatConvDTO>(chatConvPath(conv), change, expectedAccount(account));
  }

  chatMembers(conv: string, account?: ChatAccount, plan?: string) {
    return this.get<{ members: ChatMemberDTO[]; teams?: ChatChannelTeamDTO[] }>(`${chatConvPath(conv)}/members`, { ...expectedAccount(account), plan });
  }

  chatChannelPlans(conv: string, account: ChatAccount) {
    return this.get<ChatChannelPlansResponse>(`${chatConvPath(conv)}/plans`, expectedAccount(account));
  }

  /* The person is using brindle: the daemon's next presence heartbeat counts it. */
  chatPresence(account?: ChatAccount) {
    return this.post<Record<string, never>>("/chat/presence", {}, expectedAccount(account));
  }

  chatAddMembers(conv: string, add: Who[], notifySeq?: number, account?: ChatAccount) {
    return this.post<{ members: ChatMemberDTO[] }>(`${chatConvPath(conv)}/members`,
      { add, ...(notifySeq ? { notify_seq: notifySeq } : {}) }, expectedAccount(account));
  }

  chatRemoveMember(conv: string, sub: string, account?: ChatAccount) {
    return this.delete<{ members: ChatMemberDTO[] }>(`${chatConvPath(conv)}/members/${encodeURIComponent(sub)}`, {}, expectedAccount(account));
  }

  chatLinks(conv: string, repos: string[], ifVersion?: number, account?: ChatAccount) {
    return this.put<ChatConvDTO>(`${chatConvPath(conv)}/links`, { repos, ...(ifVersion ? { if_version: ifVersion } : {}) }, expectedAccount(account));
  }

  chatPeople(q: string, conv?: string, account?: ChatAccount) {
    return this.get<{ people: ChatPrincipalDTO[] }>("/chat/people", { q, conv, ...expectedAccount(account) });
  }

  chatPersonPhoto(sub: string, account: ChatAccount) {
    return this.get<{ photo: string | null }>(`/chat/people/${encodeURIComponent(sub)}/photo`, expectedAccount(account));
  }

  /* This machine's checkouts with a chat address: which channel, if any, holds a session's repository. */
  chatRepos(account?: ChatAccount) {
    return this.get<{ repos: ChatRepoDTO[] }>("/chat/repos", expectedAccount(account));
  }

  /* Search this device's cache; `server: 1` asks the team server first (`source` says which answered). */
  chatSearch(q: string, query: ChatSearchFilters & { limit?: number; server?: 1 } = {}, account?: ChatAccount) {
    return this.get<{ hits: ChatHitDTO[]; source: "device" | "server" }>("/chat/search", { q, ...query, ...expectedAccount(account) });
  }

  chatDiscard(conv: string, clientId: string, account?: ChatAccount) {
    return this.delete<{ removed: boolean }>(`/chat/outbox/${encodeURIComponent(clientId)}`, {}, { conv, ...expectedAccount(account) });
  }

  chatSendAgain(conv: string, clientId: string, account?: ChatAccount) {
    return this.post<ChatPendingDTO>(`/chat/outbox/${encodeURIComponent(clientId)}/send`, {}, { conv, ...expectedAccount(account) });
  }

  /* c2: the read marker (never moves back; `root`: a followed thread's) and the conversation's preferences
     show at once and leave through the outbox; the profile waits on the server (a taken handle is refused
     with `handle_taken` and a `suggest`). */
  chatRead(conv: string, seq: number, root?: number, account?: ChatAccount) {
    return this.put<ChatConvDTO>(`${chatConvPath(conv)}/read`, { seq, ...(root ? { root } : {}) }, expectedAccount(account));
  }

  chatPrefs(conv: string, prefs: { muted?: boolean; follow?: { root: number; on: boolean } }, account?: ChatAccount) {
    return this.put<ChatConvDTO>(`${chatConvPath(conv)}/prefs`, prefs, expectedAccount(account));
  }

  chatMe(change: { handle?: string; notify?: "all" | "mentions" | "nothing"; pause_until?: number | null; told_notify?: "always" | "asked" }, account?: ChatAccount) {
    return this.put<ChatMeDTO>("/chat/me", change, expectedAccount(account));
  }

  /* a3: work requests and outside agents. Each waits on the server. Accepting starts a session under
     the restricted preset (`session`); `pending` (202) means the server could not be reached and
     nothing has started yet. An agent's token comes back once, from create and rotate. */
  chatRequests(query: { role?: "assignee" | "sender"; open?: boolean; cursor?: string } = {}, account?: ChatAccount) {
    return this.get<{ requests: ChatRequestDTO[]; more: boolean; cursor?: string | null }>("/chat/requests",
      { role: query.role, open: query.open ? "true" : undefined, cursor: query.cursor, ...expectedAccount(account) });
  }

  chatRequest(request: string, account?: ChatAccount) {
    return this.get<ChatRequestDTO>(`/chat/requests/${encodeURIComponent(request)}`, expectedAccount(account));
  }

  chatAct(request: string, act: { action: "accept" | "reject" | "delete" | "stop"; expect?: "submitted" | "working"; reason?: string; repo?: string }, account?: ChatAccount) {
    return this.post<ChatActedDTO>(`/chat/requests/${encodeURIComponent(request)}/act`, { expect: "submitted", ...act }, expectedAccount(account));
  }

  chatAgents(account?: ChatAccount) {
    return this.get<{ agents: ChatAgentDTO[] }>("/chat/agents", expectedAccount(account));
  }

  chatCreateAgent(body: { name: string; grants: ChatGrantsDTO; callback_url?: string }, account?: ChatAccount) {
    return this.post<ChatAgentDTO>("/chat/agents", body, expectedAccount(account));
  }

  chatPatchAgent(agent: string, change: { grants?: ChatGrantsDTO; callback_url?: string | null; if_version: number }, account?: ChatAccount) {
    return this.patch<ChatAgentDTO>(`/chat/agents/${encodeURIComponent(agent)}`, change, expectedAccount(account));
  }

  chatRevokeAgent(agent: string, account?: ChatAccount) {
    return this.delete<{ revoked: boolean; requests_removed: number }>(`/chat/agents/${encodeURIComponent(agent)}`, {}, expectedAccount(account));
  }

  chatRotateAgent(agent: string, account?: ChatAccount) {
    return this.post<ChatAgentDTO>(`/chat/agents/${encodeURIComponent(agent)}/rotate`, {}, expectedAccount(account));
  }

  /* s3: the private switch of the person's own sessions on this machine (`root`: its root agent's id). */
  chatSession(root: string, account?: ChatAccount) {
    return this.get<ChatSessionDTO>(`/chat/sessions/${encodeURIComponent(root)}`, expectedAccount(account));
  }

  chatSessionPrivate(root: string, isPrivate: boolean, account?: ChatAccount) {
    return this.put<ChatSessionDTO>(`/chat/sessions/${encodeURIComponent(root)}/private`, { private: isPrivate }, expectedAccount(account));
  }

  /* b2: Slack. Connecting the workspace and linking the person's own Slack user are Slack's sign-ins, in
     the browser, at the address the server gives (`url`); every call waits on the server. */
  chatSlack(account?: ChatAccount) {
    return this.get<ChatSlackState>("/chat/slack", expectedAccount(account));
  }

  chatSlackConnect(account?: ChatAccount) {
    return this.post<{ url: string }>("/chat/slack/connect", {}, expectedAccount(account));
  }

  chatSlackDisconnect(account?: ChatAccount) {
    return this.delete<{ disconnected: boolean }>("/chat/slack", {}, expectedAccount(account));
  }

  /* `slackChannel`: the Slack channel's id (C0123ABCD). Answers the channel as it is now. */
  chatSlackLink(conv: string, slackChannel: string, account?: ChatAccount) {
    return this.put<ChatConvDTO>(`${chatConvPath(conv)}/slack`, { slack_channel: slackChannel }, expectedAccount(account));
  }

  chatSlackUnlink(conv: string, account?: ChatAccount) {
    return this.delete<ChatConvDTO>(`${chatConvPath(conv)}/slack`, {}, expectedAccount(account));
  }

  chatSlackLinkUser(account?: ChatAccount) {
    return this.post<{ url: string }>("/chat/slack/users/link", {}, expectedAccount(account));
  }

  chatSlackUnlinkUser(account?: ChatAccount) {
    return this.delete<{ unlinked: boolean }>("/chat/slack/users/me", {}, expectedAccount(account));
  }

  /* The bus events this client's sync hears (store/sync.ts hands each one over), for a chat screen shown
     without the app's store: it keeps a store of its own and listens here (Chat/useChat.ts). */
  onBus(listener: (event: BusNote) => void): () => void {
    this.busListeners.add(listener);
    return () => void this.busListeners.delete(listener);
  }

  emitBus(event: BusNote): void {
    for (const listener of [...this.busListeners]) listener(event);
  }

  async attach(id: string, file: Attachment) {
    return this.post<{ paths: string[]; text: string }>(`/agents/${encodeURIComponent(id)}/attachments`, await engineAttachment(file));
  }

  /* Hide the agent for good, stopping it first if it runs; its record and work stay. */
  close(id: string) {
    return this.post<CloseResult>(`/agents/${encodeURIComponent(id)}/close`, {});
  }

  /* Stop the agent and delete its record. */
  kill(id: string) {
    return this.post<KillResult>(`/agents/${encodeURIComponent(id)}/kill`, {});
  }

  /* A job (its result a Rewound); a 409 preflight when the fresh worker's provider can't launch. */
  rewind(id: string, body: Rewind) {
    return this.post<Job>(`/agents/${encodeURIComponent(id)}/rewind`, body);
  }

  diff(workspaceId: string) {
    return this.get<Diff>(`${this.workspacePath(workspaceId)}/diff`);
  }

  /* A file of the worker's worktree, for an inline edit in the review sheet. */
  readFile(workspaceId: string, path: string) {
    return this.get<FileContent>(`${this.workspacePath(workspaceId)}/file`, { path });
  }

  /* The edit, committed on the worker's branch; `base` is the blob the
     app showed (throws DaemonError "stale" or "busy" on a 409). */
  editFile(workspaceId: string, body: { path: string; content: string; base: string }) {
    return this.put<FileEdited>(`${this.workspacePath(workspaceId)}/file`, body);
  }

  /* What a provider's CLI still needs before brindle can launch it. */
  async preflight(provider: string, repo?: string | null, context?: Record<string, unknown> | null) {
    const path = `/providers/${encodeURIComponent(provider)}/preflight`;
    const result = context?.repo && context?.profile
      ? await this.post<PreflightItemDTO[]>(path, context)
      : await this.get<PreflightDTO | PreflightItemDTO[]>(path, { repo });
    return preflightResult(result, provider);
  }

  /* A trust or consent item settled by the person here. */
  async settlePreflight(provider: string, item: string, action?: PreflightItemDTO["action"], repo?: string | null) {
    if (action?.name === "check") return this.preflight(provider, repo, action.body);
    if (action) {
      await this.request(this.url(action.path.replace(/^\/v1(?=\/)/, "")), {
        method: action.method,
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ ...action.body, accept: true }),
      });
      return this.preflight(provider, repo);
    }
    return this.post<PreflightDTO>(`/providers/${encodeURIComponent(provider)}/preflight/${encodeURIComponent(item)}`, { accept: true });
  }

  /* Starts a reviewer on a worker's branch; its verdict arrives as review.submitted. */
  review(workspaceId: string, body: { profile?: string; focus?: string } = {}) {
    return this.post<ReviewStarted>(`${this.workspacePath(workspaceId)}/review`, body);
  }

  merge(workspaceId: string, body: { squash?: boolean } = {}) {
    return this.post<Job>(`${this.workspacePath(workspaceId)}/merge`, body);
  }

  /* Rebases on the base branch, or merges it in with `merge: true`. */
  sync(workspaceId: string, body: { merge?: boolean } = {}) {
    return this.post<Job>(`${this.workspacePath(workspaceId)}/sync`, body);
  }

  pr(workspaceId: string, body: { title?: string; draft?: boolean } = {}) {
    return this.post<Job>(`${this.workspacePath(workspaceId)}/pr`, body);
  }

  remove(workspaceId: string, body: { force?: boolean; delete_branch?: boolean } = {}) {
    return this.post<Removed>(`${this.workspacePath(workspaceId)}/remove`, body);
  }

  /* The repo's accepted decisions, oldest first. */
  decisions(repo: string) {
    return this.get<DecisionDTO[]>("/decisions", { repo });
  }

  /* Throws a DaemonError "conflict" naming the decision in the way (its id's
     first 8 characters in the message) when one already covers the topic. */
  recordDecision(body: DecisionPut) {
    return this.post<DecisionRecorded>("/decisions", body);
  }

  kbSources(repo: string) {
    return this.get<KbSource[]>("/kb/sources", { repo });
  }

  /* The best chunks of the repo's documents for `q`; none for an empty query. */
  /* One indexed document's whole text (GET /kb/docs/{id}); id is the number in a map node's `local:kb:<id>`. */
  kbDoc(repo: string, id: string) {
    return this.get<{ id: number; title: string | null; url: string | null; text: string }>(`/kb/docs/${encodeURIComponent(id)}`, { repo });
  }

  kbSearch(repo: string, q: string) {
    return this.get<KbHit[]>("/kb/search", { repo, q });
  }

  /* Adds a folder of documents to the repo's knowledge and indexes it
     (engine branch desktop/kb-sources: POST /kb/sources?repo=, a job whose
     job.done means the folder is indexed). `isPrivate`: the folder is this
     person's, not the team's. */
  addKbSource(repo: string, path: string, isPrivate = false) {
    return this.post<Job>(`/kb/sources?repo=${encodeURIComponent(repo)}`, isPrivate ? { path, private: true } : { path });
  }

  /* Removes a source with everything indexed from it (DELETE /kb/sources/{id}?repo=). */
  removeKbSource(repo: string, id: string) {
    return this.delete<KbSourceRemoved>(`/kb/sources/${encodeURIComponent(id)}?repo=${encodeURIComponent(repo)}`, {});
  }

  /* Indexes a source again (POST /kb/sources/{id}/sync?repo=): a job, done when the index is current. */
  syncKbSource(repo: string, id: string) {
    return this.post<Job>(`/kb/sources/${encodeURIComponent(id)}/sync?repo=${encodeURIComponent(repo)}`, {});
  }

  /* The files adding a folder to the library would upload, and the ones skipped; nothing is sent. */
  kbLibraryPlan(repo: string, id: string) {
    return this.post<KbLibraryPlan>(`/kb/sources/${encodeURIComponent(id)}/library?repo=${encodeURIComponent(repo)}`, { dry_run: true });
  }

  /* Uploads exactly the files `token` (from kbLibraryPlan) listed (403 not_allowed when uploading is off,
     502 when a file was rejected). */
  addKbToLibrary(repo: string, id: string, token: string) {
    return this.post<KbLibraryAdded>(`/kb/sources/${encodeURIComponent(id)}/library?repo=${encodeURIComponent(repo)}`, { token });
  }

  /* Deletes the folder's docs from the library; the folder stays. */
  removeKbFromLibrary(repo: string, id: string) {
    return this.delete<{ left: number }>(`/kb/sources/${encodeURIComponent(id)}/library?repo=${encodeURIComponent(repo)}`, {});
  }

  /* A session's visuals, newest first. An engine without the visualizer answers 404. */
  async visuals(root: string): Promise<VisualDTO[]> {
    const got = await this.get<VisualDTO[] | { visuals?: VisualDTO[] }>(`${this.sessionPath(root)}/visuals`);
    return Array.isArray(got) ? got : (got.visuals ?? []);
  }

  linkedVisual(root: string, id: string): Promise<VisualDTO> {
    return this.get<VisualDTO>(`/visuals/${encodeURIComponent(id)}/linked?session=${encodeURIComponent(root)}`);
  }

  /* One revision's page, as the engine serves it: the list leaves pages out. */
  visualPage(id: string, rev: number): Promise<string> {
    return this.pageHtml(`/visuals/${encodeURIComponent(id)}/r/${rev}`);
  }

  private async pageHtml(path: string, query?: Query): Promise<string> {
    const response = await this.fetchImpl(this.url(path, query), {
      headers: { Authorization: `Bearer ${this.token}` },
    });
    if (!response.ok) throw new DaemonError("not_found", response.statusText, response.status);
    return response.text();
  }

  visualOffer(root: string) {
    return this.get<VisualOffer | null>(`${this.sessionPath(root)}/visual-offer`);
  }

  beginVisualInput(root: string, expiresAt: number, signal?: AbortSignal) {
    return this.request<{ generation: number }>(this.url(`${this.sessionPath(root)}/visual-input`), {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ begin: true, expires_at: expiresAt }), signal,
    });
  }

  visualInput(root: string, text: string, expiresAt?: number, signal?: AbortSignal,
              observation?: { generation: number; sequence: number; submitted_at: number; typed?: boolean }) {
    return this.request<{ observed: boolean }>(this.url(`${this.sessionPath(root)}/visual-input`), {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ text, expires_at: expiresAt, ...observation }), signal,
    });
  }

  /* `text` null: an Enter whose words the app didn't see; `typed` false: one that sent a paste. */
  visualTypedWords(root: string, text: string | null, expiresAt: number, submittedAt: number, signal?: AbortSignal, typed = true) {
    return this.request<{ observed: boolean }>(this.url(`${this.sessionPath(root)}/visual-input`), {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ typed_words: text, typed, expires_at: expiresAt, submitted_at: submittedAt }), signal,
    });
  }

  refreshVisualInput(root: string, observer: number, expiresAt: number, signal: AbortSignal | undefined, submittedAt: number) {
    return this.request<{ generation: number }>(this.url(`${this.sessionPath(root)}/visual-input`), {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ refresh: observer, expires_at: expiresAt, submitted_at: submittedAt }), signal,
    });
  }

  resolveVisualOffer(root: string, offer: string, accept: boolean) {
    return this.post<{ accepted: boolean }>(`${this.sessionPath(root)}/visual-offer`, { offer, accept });
  }

  planRevisionRequests(root: string) {
    return this.get<RevisionRequest[]>(`${this.sessionPath(root)}/plan-revision-request`);
  }

  /* The person's answer to the request on screen; a plan that has moved on makes this a 409. */
  resolvePlanRevisionRequest(root: string, asked: RevisionRequest, accept: boolean, note: string) {
    return this.post<{ accepted: boolean; plan_id: string; version: number; draft_rev: number | null }>(
      `${this.sessionPath(root)}/plan-revision-request`,
      { request: asked.id, version: asked.version, rev: asked.rev, accept, ...(note ? { note } : {}) });
  }

  /* The person's answer to the revision on screen; a newer revision makes this a 409. */
  answerVisual(id: string, rev: number, option: string | undefined, note: string, attachments?: string[], picks?: Record<string, string>) {
    return this.postInbox<VisualDTO>(`/visuals/${encodeURIComponent(id)}/answer`, { rev, option, note, ...(attachments?.length ? { attachments } : {}), ...(picks ? { picks } : {}) });
  }

  /* The person won't answer the revision on screen; the agent is told, the Inbox card clears. */
  dismissVisual(id: string, rev: number) {
    return this.postInbox<VisualDTO>(`/visuals/${encodeURIComponent(id)}/dismiss`, { rev });
  }

  exportVisual(id: string, rev: number, html: string, destination: ExportDestination = "download", markdown?: string) {
    return this.post<{ filename: string; mime: string; content_b64: string }>(`/visuals/${encodeURIComponent(id)}/snapshot`, { rev, html, destination, markdown });
  }

  keepVisual(id: string) {
    return this.post<VisualDTO>(`/visuals/${encodeURIComponent(id)}/keep`, {});
  }

  unkeepVisual(id: string) {
    return this.delete<VisualDTO>(`/visuals/${encodeURIComponent(id)}/keep`, {});
  }

  markVisualRead(id: string, rev: number) {
    return this.postInbox<unknown>(`/visuals/${encodeURIComponent(id)}/read`, { rev });
  }

  /* WS /v1/visuals/{id}/live: a shared design doc's text, edited live by everyone writing in it
     (DocEditor.tsx). The daemon implements this later; test/fakeDaemon.ts serves it now.

     The text is one Loro document per visual (loro-crdt). Each text section is the root LoroText
     named by the section's id ("lede" for the overview), positions in UTF-16 units as Loro's JS
     API and CodeMirror count them. The daemon owns the document: it seeds it from the doc's
     current revision, keeps every update, and is the only one that turns the live text into a
     revision. A client never seeds a section itself (two would each insert the same text).

     Frames, all text (the shell's stream carries text: src-tauri/src/daemon.rs):
     - client → daemon: the token first, as on /v1/events (a wrong one closes with 4401). Then
       {"update": base64} for each local Loro change (LoroDoc.subscribeLocalUpdates), and
       {"awareness": base64, "section": id} for this writer's caret and name in a section
       (an EphemeralStore per section, keyed `<peer>-cm-cursor` / `<peer>-cm-user` by
       loro-codemirror).
     - daemon → client: first, when the doc is co-edited through the server's relay, {"peer": "n"}:
       the relay-issued number this window writes under (a decimal string; numbers pass 2**53).
       The relay refuses a change under any number it did not issue, so the client sets it with
       LoroDoc.setPeerId after importing the snapshot and before its first edit. {"peer": null}:
       none is free yet; the text stays read only until a later {"peer": "n"}. No peer frame: the
       doc is only on this machine, and the client writes under its own number.
     - daemon → client: then state, then {"update": base64}, the whole document (a snapshot); then every
       other client's frames as they were sent, update or awareness, and on joining each
       section's last-known awareness. A visual with no live text closes with 4404. Closing with
       LIVE_RELOAD (4205) means the daemon replaced the text (it took the relay's draft): open the
       channel again and load the new snapshot.
     - daemon → client: {"state": LiveDocState} on joining and whenever the lock or version
       changes. `author` is the author's display name. `lock` is null, "sign_off" (read only
       for everyone), or "author_offline" (read only for others; comments and suggestions
       remain available). Locked channels stay open for reading, awareness and state changes.
       A version contains an increasing id, credited writers, signOffs (account subjects) and
       a base64 snapshot. `gate` is the associated review gate; reopening invalidates its
       sign-offs too. Sign-off and build HTTP requests include `version`, so an old request
       cannot sign or build a withdrawn version. No version means sign-off/build are disabled.
       Readers publish their user awareness in section "__document__", refresh it while open,
       and delete it on departure. Section editors continue to own their own caret awareness.
       An initial 4404 means the document has no live text: keep its HTTP review controls.
       Other connection failures, and any loss after live text/state was received, keep live
       review controls blocked until the channel is available again.
     - author → daemon: {"freeze": true} snapshots the text and credits its writers, then
       locks it for sign-off; {"reopen": true} withdraws that version and its sign-offs.
       The daemon authorizes these commands and rejects text updates while locked. One it can't
       do (refused, or this machine's edits couldn't reach the relay first) is answered to the
       window that sent it with {"refused": {"action": "freeze" | "reopen", "reason": text}}.
     Importing is idempotent, so a frame relayed twice (or echoed back) changes nothing. */
  visualLive(id: string, handlers: LiveHandlers): LiveChannel {
    const url = new URL(this.url(`/visuals/${encodeURIComponent(id)}/live`));
    url.protocol = url.protocol === "https:" ? "wss:" : "ws:";
    const socket: WebSocketLike = this.connect ? this.connect(url.toString()) : (new WebSocket(url) as unknown as WebSocketLike);
    let open = false;
    let closed = false;
    const queued: string[] = [];
    const send = (frame: object) => {
      if (closed) return;
      const text = JSON.stringify(frame);
      if (open) socket.send(text);
      else queued.push(text);
    };
    socket.onopen = () => {
      socket.send(this.token);
      open = true;
      for (const text of queued.splice(0)) socket.send(text);
    };
    socket.onmessage = (ev) => {
      if (closed || typeof ev.data !== "string") return;
      let said: { update?: string; awareness?: string; section?: string; state?: LiveDocState; peer?: string | null; refused?: LiveRefusal };
      try {
        said = JSON.parse(ev.data) as typeof said;
      } catch {
        return;
      }
      if ("peer" in said) {
        const peer = said.peer;
        if (peer === null) handlers.onPeer?.(null);
        else if (typeof peer === "string" && /^\d+$/.test(peer)) handlers.onPeer?.(peer as `${number}`);
      } else if (typeof said.update === "string") handlers.onUpdate(fromBase64(said.update));
      else if (typeof said.awareness === "string" && typeof said.section === "string") handlers.onAwareness(said.section, fromBase64(said.awareness));
      else if (said.state) handlers.onState?.(said.state);
      else if (said.refused && (said.refused.action === "freeze" || said.refused.action === "reopen")) {
        handlers.onRefused?.({ action: said.refused.action, reason: typeof said.refused.reason === "string" ? said.refused.reason : "" });
      }
    };
    socket.onclose = (ev) => {
      if (closed) return;
      closed = true;
      handlers.onClose?.(ev.code);
    };
    socket.onerror = () => {};
    return {
      sendUpdate: (bytes) => send({ update: toBase64(bytes) }),
      sendAwareness: (section, bytes) => send({ awareness: toBase64(bytes), section }),
      freeze: () => send({ freeze: true }),
      reopen: () => send({ reopen: true }),
      refresh: () => send({ refresh: true }),
      close() {
        if (closed) return;
        closed = true;
        socket.close(1000);
      },
    };
  }

  /* A planning doc: the visual of kind "plan" with the same id. */
  plan(id: string) {
    return this.get<Plan>(`/plans/${encodeURIComponent(id)}`);
  }

  planHistory(id: string) {
    return this.get<{ events: DocHistoryEntry[] }>(`/plans/${encodeURIComponent(id)}/history`);
  }

  /* What `rev` changed: from the earlier revision `against`, or without it from the one before. */
  async planRevisionChanges(id: string, rev: number, against?: number) {
    checkBaseline(against);
    return this.get<DocRevisionComparison>(`/plans/${encodeURIComponent(id)}/revisions/${rev}/changes`, { against });
  }

  /* Approve or redirect the revision on screen; a newer revision, or a second verdict, is a 409. */
  decidePlan(id: string, verdict: PlanVerdict) {
    if (verdict.withdraw) return this.withdrawPlanApproval(id, verdict.rev);
    return this.postInbox<Plan>(`/plans/${encodeURIComponent(id)}/decide`, verdict);
  }

  withdrawPlanApproval(planId: string, rev: number) {
    return this.postInbox<Plan>(`/plans/${encodeURIComponent(planId)}/approval/withdraw`, { rev });
  }

  /* Cancel an open or redirected plan without approving it (brindle/plans.py cancel): a 409 once decided. */
  cancelPlan(id: string, rev: number) {
    return this.postInbox<Plan>(`/plans/${encodeURIComponent(id)}/cancel`, { rev });
  }

  /* Plan drafts and versions (docs/design/plan-versions.md). Each action answers with the plan id and
     revision it answers (PlanVersionAction), so a reply for a plan or revision the reader has moved
     on from can be dropped, and with the plan as it is now. A 409 names the conflict
     (stale, no_draft, not_latest, not_approved,
     draft_open, gate_closed). */
  /* One version read-only: its frozen text, state, who asked, who approved and when it built. */
  planVersion(id: string, version: number) {
    return this.get<PlanVersion>(`/plans/${encodeURIComponent(id)}/versions/${version}`);
  }

  /* Ask for approval of the draft on screen: freezes it as the next version. */
  askPlanApproval(id: string, rev: number) {
    return this.postInbox<PlanVersionAction>(`/plans/${encodeURIComponent(id)}/versions/ask`, { rev });
  }

  approvePlanVersion(id: string, version: number) {
    return this.postInbox<PlanVersionAction>(`/plans/${encodeURIComponent(id)}/versions/${version}/approve`, {});
  }

  withdrawPlanAsk(id: string, version: number) {
    return this.postInbox<PlanVersionAction>(`/plans/${encodeURIComponent(id)}/versions/${version}/withdraw`, {});
  }

  /* Build the latest version once it is approved and no draft is open; releases the plan's held work. */
  buildPlanVersion(id: string, version: number) {
    return this.postInbox<PlanVersionAction>(`/plans/${encodeURIComponent(id)}/versions/${version}/build`, {});
  }

  /* Open a new draft from the latest version; a building version pauses. `onScreen`: what the
     caller's window shows, so one that is out of date is refused (409). */
  startPlanDraft(id: string, onScreen: Partial<Pick<PlanVerdict, "rev" | "on_screen_version">> = {}) {
    return this.postInbox<PlanVersionAction>(`/plans/${encodeURIComponent(id)}/draft`, onScreen);
  }

  /* Discard the open draft: the plan goes back to its latest version, a paused one resumes. */
  discardPlanDraft(id: string) {
    return this.delete<PlanVersionAction>(`/plans/${encodeURIComponent(id)}/draft`, {});
  }

  /* Compare the latest version with the code, review the differences, update the plan to as-built
     (brindle/plan_as_built.py). `turn` is the comparison's on screen (0 before the first Compare):
     another is a 409 (stale). Each answers with the plan as it is now, its `comparison` with it. */
  comparePlan(id: string, version: number, turn: number) {
    return this.postInbox<PlanVersionAction>(`/plans/${encodeURIComponent(id)}/versions/${version}/compare`, { turn });
  }

  /* The person's choices, one for every open difference. */
  choosePlanDifferences(id: string, version: number, turn: number, choices: PlanDifferenceChoice[]) {
    return this.postInbox<PlanVersionAction>(`/plans/${encodeURIComponent(id)}/versions/${version}/compare/choices`, { turn, choices });
  }

  /* Ask for the as-built text; `note` says what to write differently in the one on screen. */
  updatePlanAsBuilt(id: string, version: number, turn: number, note?: string) {
    return this.postInbox<PlanVersionAction>(`/plans/${encodeURIComponent(id)}/versions/${version}/as-built`, { turn, note });
  }

  /* The as-built text waiting for the person, against the version. */
  planAsBuiltChanges(id: string, version: number) {
    return this.get<DocRevisionComparison>(`/plans/${encodeURIComponent(id)}/versions/${version}/as-built`);
  }

  /* The as-built text becomes the next version; the build goes on as it is. */
  approvePlanAsBuilt(id: string, version: number, turn: number) {
    return this.postInbox<PlanVersionAction>(`/plans/${encodeURIComponent(id)}/versions/${version}/as-built/approve`, { turn });
  }

  /* The design doc's writes (brindle/plan_docs.py). Each names the revision on screen where the
     engine checks it (a newer one is a 409) and answers with the plan as it is now. */
  commentPlan(id: string, rev: number, anchor: PlanAnchor, text: string, question = false, submissionId?: string) {
    return this.post<Plan>(`/plans/${encodeURIComponent(id)}/comments`, { rev, anchor, text, ...(question ? { question } : {}), submission_id: submissionId });
  }

  replyPlan(id: string, thread: number, text: string, question = false, submissionId?: string) {
    return this.post<Plan>(`/plans/${encodeURIComponent(id)}/comments`, { parent: thread, text, ...(question ? { question } : {}), submission_id: submissionId });
  }

  /* Resolve a comment thread, or (resolved false) reopen it. */
  resolvePlanThread(id: string, thread: number, resolved = true) {
    return this.post<Plan>(`/plans/${encodeURIComponent(id)}/threads/${thread}/resolve`, { resolved });
  }

  suggestPlan(id: string, rev: number, change: PlanChange, text = "") {
    return this.post<Plan>(`/plans/${encodeURIComponent(id)}/suggestions`, { rev, ...change, text });
  }

  /* Accepting a suggestion makes its change: a new revision. */
  acceptPlanSuggestion(id: string, thread: number, rev: number) {
    return this.post<Plan>(`/plans/${encodeURIComponent(id)}/threads/${thread}/accept`, { rev });
  }

  rejectPlanSuggestion(id: string, thread: number) {
    return this.post<Plan>(`/plans/${encodeURIComponent(id)}/threads/${thread}/reject`, {});
  }

  /* The person's direct edit: a new revision. */
  editPlan(id: string, rev: number, change: PlanChange) {
    return this.post<Plan>(`/plans/${encodeURIComponent(id)}/edit`, { rev, ...change });
  }

  restorePlan(id: string, rev: number, from_rev: number) {
    return this.post<Plan>(`/plans/${encodeURIComponent(id)}/restore`, { rev, from_rev });
  }

  /* The person's pick on one decision (Confirm A); the verdict starts from these. */
  confirmPlan(id: string, rev: number, decision: string, option: string) {
    return this.post<Plan>(`/plans/${encodeURIComponent(id)}/confirm`, { rev, decision, option });
  }

  /* The person's own answer on a decision (brindle/plan_answers.py), picked as it is added. */
  addPlanAnswer(id: string, rev: number, decision: string, text: string) {
    return this.post<Plan>(`/plans/${encodeURIComponent(id)}/answers`, { rev, decision, text });
  }

  /* Reword the person's own answer ({ text }) or take it back ({ remove: true }), until someone else picks it. */
  changePlanAnswer(id: string, rev: number, answer: string, change: { text: string } | { remove: true }) {
    return this.post<Plan>(`/plans/${encodeURIComponent(id)}/answers/${encodeURIComponent(answer)}`, { rev, ...change });
  }

  /* Team review through the Library (brindle/pro/shared_docs.py): each answers with the plan, its build gate included. */
  sharePlan(id: string, scope: { kind: string; id: string }, reviewers?: PlanReviewerChoice[], access?: ShareAccessLevel, onlyIfExists?: boolean, includeAccess?: boolean) {
    return this.post<Plan & { access?: ShareAccess | null }>(`/plans/${encodeURIComponent(id)}/share`, { scope, reviewers, access, only_if_exists: onlyIfExists, include_access: includeAccess || undefined });
  }

  setPlanReviewers(id: string, reviewers: PlanReviewerChoice[], expect: PlanReviewersExpectation = {}) {
    return this.post<Plan>(`/plans/${encodeURIComponent(id)}/reviewers`, {
      reviewers,
      ...(expect.expectedVersion !== undefined ? { expected_version: expect.expectedVersion } : {}),
      ...(expect.expectedReviewers !== undefined ? { expected_reviewers: expect.expectedReviewers } : {}),
    });
  }

  planPeople(id: string, query: PeopleQuery = {}) {
    return this.get<SharePeopleDTO>(`/plans/${encodeURIComponent(id)}/people`, query);
  }

  setPlanReviewer(id: string, sub: string, required: boolean) {
    return this.put<Plan>(`/plans/${encodeURIComponent(id)}/reviewers/${encodeURIComponent(sub)}`, { required });
  }

  removePlanReviewer(id: string, sub: string) {
    return this.delete<Plan>(`/plans/${encodeURIComponent(id)}/reviewers/${encodeURIComponent(sub)}`, {});
  }

  /* The share panel (brindle/pro/share_access.py): who has the plan, and one person or scope at a time.
     Adding the first person uploads the plan and shares it. */
  planAccess(id: string) {
    return this.get<ShareAccess>(`/plans/${encodeURIComponent(id)}/access`);
  }

  /* Answered at once (202) with the plan as it is and the person's queued row; the daemon sends the
     invite once that answer arrives. */
  invitePlanPerson(id: string, sub: string, access: ShareAccessLevel, signOff: boolean) {
    return this.post<Plan & { invite?: ShareQueued }>(`/plans/${encodeURIComponent(id)}/people`, { sub, access, sign_off: signOff });
  }

  /* The changes to people still on their way to the Library, read from this Mac alone. */
  planInvites(id: string) {
    return this.get<{ people: ShareQueued[] }>(`/plans/${encodeURIComponent(id)}/invites`);
  }

  /* The app has the answers that named these receipts: the daemon may send those changes now. */
  ackPlanInvites(id: string, receipts: string[]) {
    return this.post<{ acknowledged: number }>(`/plans/${encodeURIComponent(id)}/invites/receipts`, { receipts });
  }

  /* Let the refused or unconfirmed change shown (`rev`) to one person go (the Library keeps what it
     has): refused (409) when they were changed again since. */
  dismissPlanInvite(id: string, sub: string, rev: number) {
    return this.delete<Plan>(`/plans/${encodeURIComponent(id)}/invites/${encodeURIComponent(sub)}?rev=${rev}`, {});
  }

  /* One person's access; the Library keeps their sign-off as it is, in the same write. */
  setPlanPersonAccess(id: string, sub: string, access: ShareAccessLevel) {
    return this.put<Plan>(`/plans/${encodeURIComponent(id)}/people/${encodeURIComponent(sub)}`, { access });
  }

  setPlanPersonSignOff(id: string, sub: string, must: boolean) {
    return this.put<Plan>(`/plans/${encodeURIComponent(id)}/people/${encodeURIComponent(sub)}/sign-off`, { must });
  }

  removePlanPerson(id: string, sub: string) {
    return this.delete<Plan>(`/plans/${encodeURIComponent(id)}/people/${encodeURIComponent(sub)}`, {});
  }

  removePlanScope(id: string, scope: { kind: string; id: string }) {
    return this.delete<Plan>(`/plans/${encodeURIComponent(id)}/scopes/${encodeURIComponent(scope.kind)}/${encodeURIComponent(scope.id)}`, {});
  }

  /* Stop sharing with every person and scope; the owner keeps it. */
  unsharePlan(id: string) {
    return this.delete<Plan>(`/plans/${encodeURIComponent(id)}/access`, {});
  }

  designAccess(id: string, repo?: string) {
    return this.get<ShareAccess>(`/library/designs/${encodeURIComponent(id)}/access`, { repo });
  }

  inviteDesignPerson(id: string, sub: string, access: ShareAccessLevel, signOff: boolean, repo?: string, account?: ChatAccount) {
    return this.post<SharedDesign>(`/library/designs/${encodeURIComponent(id)}/people`, { sub, access, sign_off: signOff, ...(repo ? { repo } : {}) }, expectedAccount(account));
  }

  setDesignPersonAccess(id: string, sub: string, access: ShareAccessLevel, repo?: string) {
    return this.put<SharedDesign>(`/library/designs/${encodeURIComponent(id)}/people/${encodeURIComponent(sub)}`, { access, ...(repo ? { repo } : {}) });
  }

  setDesignPersonSignOff(id: string, sub: string, must: boolean, repo?: string) {
    return this.put<SharedDesign>(`/library/designs/${encodeURIComponent(id)}/people/${encodeURIComponent(sub)}/sign-off`, { must, ...(repo ? { repo } : {}) });
  }

  removeDesignPerson(id: string, sub: string, repo?: string) {
    return this.delete<SharedDesign>(`/library/designs/${encodeURIComponent(id)}/people/${encodeURIComponent(sub)}${repo ? `?repo=${encodeURIComponent(repo)}` : ""}`, {});
  }

  removeDesignScope(id: string, scope: { kind: string; id: string }, repo?: string) {
    return this.delete<SharedDesign>(`/library/designs/${encodeURIComponent(id)}/scopes/${encodeURIComponent(scope.kind)}/${encodeURIComponent(scope.id)}${repo ? `?repo=${encodeURIComponent(repo)}` : ""}`, {});
  }

  designPeople(id: string, query: PeopleQuery = {}, repo?: string) {
    return this.get<SharePeopleDTO>(`/library/designs/${encodeURIComponent(id)}/people`, { ...query, repo });
  }

  /* Plan ownership on the Library board (docs/design/plan-ownership/spec.md section 2.2), by Library
     document: each answers with the plan's ownership block as the Library left it. A refusal is a
     DaemonError whose `holder` names who has the plan, where the server said. */
  takePlan(docId: string) {
    return this.post<PlanOwnershipReplyDTO>(`${ownershipPath(docId)}/take`, {});
  }

  /* Of a build held here: `stopWorkers` stops its running workers first; `push` answers a 409
     "unpushed" (true pushes the session branch, false records those workers unfinished). */
  assignPlan(docId: string, to: string, options: PlanHandOver = {}) {
    return this.post<PlanOwnershipReplyDTO>(`${ownershipPath(docId)}/assign`, { to, ...handOver(options) });
  }

  /* Claims the build at `rev`, imports the approved plan and starts its session (`plan_id`, `session`). */
  buildFromBoard(docId: string, rev: number) {
    return this.post<PlanOwnershipReplyDTO>(`${ownershipPath(docId)}/build`, { rev });
  }

  /* Parts of a plan several people build: takes the named ones, or with none named every part nobody
     has, and starts their work here as Build does. `rev` is the parts' own (PlanPartsDTO). */
  takeParts(docId: string, rev: number, parts?: string[]) {
    return this.post<PlanOwnershipReplyDTO>(`${ownershipPath(docId)}/parts/take`, { rev, ...(parts ? { parts } : {}) });
  }

  /* `stopWorkers` answers a 409 "task_running": the parts' own workers are stopped first. */
  putBackParts(docId: string, parts: string[], stopWorkers = false) {
    return this.post<PlanOwnershipReplyDTO>(`${ownershipPath(docId)}/parts/put-back`, { parts, ...(stopWorkers ? { stop_workers: true } : {}) });
  }

  /* Asks the teammate `to`, in conversation `conv`, to take over parts held here; they move once accepted. */
  offerParts(docId: string, parts: string[], to: string, conv: string) {
    return this.post<PlanOwnershipReplyDTO>(`${ownershipPath(docId)}/parts/offer`, { parts, to, conv });
  }

  releasePlan(docId: string, options: PlanHandOver & { note?: string } = {}) {
    return this.post<PlanOwnershipReplyDTO>(`${ownershipPath(docId)}/release`, {
      ...(options.note ? { note: options.note } : {}),
      ...handOver(options),
    });
  }

  /* `expectedOwner` as a release's (PlanHandOver). */
  adminReleasePlan(docId: string, reason: string, expectedOwner?: string) {
    return this.post<PlanOwnershipReplyDTO>(`${ownershipPath(docId)}/admin-release`, { reason, ...(expectedOwner ? { expected_owner: expectedOwner } : {}) });
  }

  /* Mark a shared plan shipped, or undo that. `expected`: the column the card showed;
     the Library refuses 409 "conflict", with the block now, when the card is elsewhere by then.
     `rev`: the revision it showed; refused too when a newer one is approved. */
  movePlan(docId: string, to: "approved" | "shipped", expected?: string, rev?: number | null) {
    return this.post<PlanOwnershipReplyDTO>(`${ownershipPath(docId)}/move`, { to, ...(expected ? { expected } : {}), ...(rev != null ? { rev } : {}) });
  }

  /* Mark this machine's plan shipped, or move it back, by its plan id (shared or not): the Inbox's
     "Ready to ship?", and a never-shared one's card and reader.
     `version`: the one the person was shown; refused when the plan has a newer one. */
  shipPlan(planId: string, to: "approved" | "shipped", version?: number | null) {
    return this.post<unknown>(`/plans/${encodeURIComponent(planId)}/ship`, { to, ...(version != null ? { version } : {}) });
  }

  setDesignReviewer(id: string, sub: string, required: boolean, repo?: string) {
    return this.put<SharedDesign>(`/library/designs/${encodeURIComponent(id)}/reviewers/${encodeURIComponent(sub)}`, { required, ...(repo ? { repo } : {}) });
  }

  removeDesignReviewer(id: string, sub: string, repo?: string) {
    return this.delete<SharedDesign>(`/library/designs/${encodeURIComponent(id)}/reviewers/${encodeURIComponent(sub)}${repo ? `?repo=${encodeURIComponent(repo)}` : ""}`, {});
  }

  /* Bring back what teammates wrote; what changed reaches the reader as an event. */
  syncPlan(id: string) {
    return this.post<Plan>(`/plans/${encodeURIComponent(id)}/sync`, {});
  }

  syncPlanAccess(id: string) {
    return this.post<Plan & { access?: ShareAccess }>(`/plans/${encodeURIComponent(id)}/sync`, { include_access: true });
  }

  /* Make a plan the Library can't confirm a personal doc. The engine says when it may be offered. */
  stopSharingPlan(id: string, rev: number) {
    return this.post<Plan>(`/plans/${encodeURIComponent(id)}/stop-sharing`, { rev });
  }

  /* The person's own sign-off, as one of the plan's reviewers, on the revision on screen. */
  signOffPlan(id: string, rev: number, version?: number) {
    return this.post<Plan>(`/plans/${encodeURIComponent(id)}/sign-off`, { rev, ...(version === undefined ? {} : { version }) });
  }

  /* An org admin's waiver of a review rule, or a stand-in for it. The Library checks they are an admin. */
  overridePlanPolicy(id: string, override: PlanPolicyOverride) {
    return this.post<Plan>(`/plans/${encodeURIComponent(id)}/policy-override`, override);
  }

  /* An org admin asks the people a waiting rule counts again, on revision `rev`. */
  askPlanPolicyAgain(id: string, ask: { rev: number; org_id: string; policy: string }) {
    return this.post<Plan>(`/plans/${encodeURIComponent(id)}/policy-ask`, ask);
  }

  /* The org rules that would cover the plan once it is shared. */
  previewPlanPolicies(id: string) {
    return this.post<{ policies: PolicyPreviewRow[] }>(`/plans/${encodeURIComponent(id)}/policy-preview`, {});
  }

  /* A design someone else shared (brindle/pro/shared_reader.py), by its Library doc id: read from the
     Library each time and held only in memory. A write answers with the design as it is now. */
  sharedDesign(doc: string, repo?: string) {
    return this.get<SharedDesign>(`/shared-designs/${encodeURIComponent(doc)}`, { repo });
  }

  acknowledgeDesignReceipts(doc: string, owner: string, clientIds: string[], repo?: string) {
    return this.post(`/shared-designs/${encodeURIComponent(doc)}/receipts`, { owner, client_ids: clientIds, repo });
  }

  /* A design opened from its share link (the app's brindle://plan/… deep link, lib/deeplink.ts), read
     through the link as the account signed in now: read only, and held only in memory. The token goes
     in the body, never a path. */
  shareLinkDesign(token: string) {
    return this.post<SharedDesign>("/share-links/design", { token });
  }

  sharedDesignHistory(doc: string, repo?: string) {
    return this.get<{ events: DocHistoryEntry[] }>(`/shared-designs/${encodeURIComponent(doc)}/history`, { repo });
  }

  async sharedDesignRevisionChanges(doc: string, rev: number, repo?: string, against?: number) {
    checkBaseline(against);
    return this.get<DocRevisionComparison>(`/shared-designs/${encodeURIComponent(doc)}/revisions/${rev}/changes`, { repo, against });
  }

  /* The plan a Library design was shared from, when it was shared from this machine (its visual):
     the author's own design, opened in the author's reader. A 404 for anyone else's. */
  libraryDesignPlan(doc: string) {
    return this.get<VisualDTO>(`/library/designs/${encodeURIComponent(doc)}/plan`);
  }

  /* A design's share link (brindle/pro/share_links.py): `available` is false below Pro (nothing asked of
     the Library). Copying answers the design's link, made only when it has none; revoking turns it off. A
     refusal by an org's link policy keeps the Library's own reason as the error's message. */
  designShareLink(doc: string, repo?: string) {
    return this.get<DesignShareLink>(`/library/designs/${encodeURIComponent(doc)}/share-link`, { repo });
  }

  copyDesignShareLink(doc: string, repo?: string, scope?: ShareLinkScope) {
    return this.post<DesignShareLink>(`/library/designs/${encodeURIComponent(doc)}/share-link`, { ...(repo ? { repo } : {}), ...scope });
  }

  updateDesignShareLink(doc: string, settings: ShareLinkScope, repo?: string) {
    return this.put<DesignShareLink>(`/library/designs/${encodeURIComponent(doc)}/share-link`, { ...settings, ...(repo ? { repo } : {}) });
  }

  revokeDesignShareLink(doc: string, repo?: string) {
    return this.delete<DesignShareLink>(`/library/designs/${encodeURIComponent(doc)}/share-link${repo ? `?repo=${encodeURIComponent(repo)}` : ""}`, {});
  }

  /* The same link for a plan, by its id: its Library doc when this account shared it from here
     (`available` false for a plan that isn't in the Library). */
  planShareLink(id: string, repo?: string) {
    return this.get<DesignShareLink>(`/plans/${encodeURIComponent(id)}/share-link`, { repo });
  }

  copyPlanShareLink(id: string, repo?: string, scope?: ShareLinkScope) {
    return this.post<DesignShareLink>(`/plans/${encodeURIComponent(id)}/share-link`, { ...(repo ? { repo } : {}), ...scope });
  }

  updatePlanShareLink(id: string, settings: ShareLinkScope, repo?: string) {
    return this.put<DesignShareLink>(`/plans/${encodeURIComponent(id)}/share-link`, { ...settings, ...(repo ? { repo } : {}) });
  }

  revokePlanShareLink(id: string, repo?: string) {
    return this.delete<DesignShareLink>(`/plans/${encodeURIComponent(id)}/share-link${repo ? `?repo=${encodeURIComponent(repo)}` : ""}`, {});
  }

  /* Work items (Jira, Azure DevOps) on a design. Reads answer the last read with `unreachable` when the
     tracker or Library can't be reached; writes raise (the Library's refusal keeps its own status). */
  designWorkItems(doc: string, repo?: string) {
    return this.get<DesignWorkItems>(`/library/designs/${encodeURIComponent(doc)}/work-items`, { repo });
  }

  createWorkItems(doc: string, body: { kind: "design" | "task" | "passage"; task?: string; section?: string; quote?: string; title?: string }, repo?: string) {
    return this.post<{ created: TrackerLink[]; remaining?: number }>(`/library/designs/${encodeURIComponent(doc)}/work-items`, { ...body, ...(repo ? { repo } : {}) });
  }

  linkWorkItem(doc: string, item: string, target: TrackerLink["target"] = { kind: "design" }, repo?: string) {
    return this.post<TrackerLink>(`/library/designs/${encodeURIComponent(doc)}/work-items/links`, { item, target, ...(repo ? { repo } : {}) });
  }

  unlinkWorkItem(doc: string, linkId: string, repo?: string) {
    return this.delete<{ unlinked: boolean }>(`/library/designs/${encodeURIComponent(doc)}/work-items/links/${encodeURIComponent(linkId)}${repo ? `?repo=${encodeURIComponent(repo)}` : ""}`, {});
  }

  /* For the Library list and board: each design's own item with how many others are done, from what was
     read before, reading some never-read or old ones now (at most 50 ids). `remaining` are due a read this
     answer didn't make: ask again with them. */
  libraryWorkItems(ids: string[], repo?: string) {
    return this.get<{ items: Record<string, { epic: TrackerLink | null; done: number; total: number }>; remaining?: string[] }>("/library/work-items", { ids: ids.join(","), repo });
  }

  /* Settings › Integrations (org admins). */
  trackerIntegrations(repo?: string) {
    return this.get<TrackerIntegrations>("/integrations/trackers", { repo });
  }

  /* `org` is the organization the page was loaded for: the daemon refuses (409) when the active one has
     changed since, so a draft for one org never lands on another. */
  saveTrackerSettings(settings: Partial<TrackerSettings>, org: string) {
    return this.put<TrackerIntegrations>("/integrations/trackers/settings", { ...settings, org_id: org });
  }

  testTracker(tracker: TrackerName, org: string) {
    return this.post<{ tracker: TrackerName; ok: boolean }>(`/integrations/trackers/${tracker}/test`, { org_id: org });
  }

  disconnectTracker(tracker: TrackerName, org: string) {
    return this.delete<{ provider_grant?: string }>(`/integrations/trackers/${tracker}`, { org_id: org });
  }

  writeSharedDesign(doc: string, tail: string, body: Record<string, unknown>, account?: ChatAccount) {
    return this.post<SharedDesign>(`/shared-designs/${encodeURIComponent(doc)}/${tail}`, body, expectedAccount(account));
  }

  restoreSharedDesign(doc: string, rev: number, from_rev: number, repo?: string) {
    return this.writeSharedDesign(doc, "restore", { rev, from_rev, repo });
  }

  /* An org admin's review rules, with the teams and roles they can name and the designs each covers now. */
  reviewPolicies() {
    return this.get<ReviewPoliciesState>("/review-policies");
  }

  /* What saving `policies` as `org_id`'s list would do to the designs in review; writes nothing. */
  reviewPolicyImpact(org_id: string, policies: ReviewPolicyRule[]) {
    return this.post<DraftImpact>("/review-policies/draft-impact", { org_id, policies });
  }

  /* Replaces the rules of `org_id`, the org they were read for (another active org is a 409, nothing written);
     `version` is the one last read (a stale one is a 409). */
  saveReviewPolicies(org_id: string, version: number, policies: ReviewPolicyRule[]) {
    return this.put<{ version: number; policies: ReviewPolicyRule[] }>("/review-policies", { org_id, version, policies });
  }

  /* The people of the person's org, to pick reviewers from, without the person (me); admin_org, the org whose rules they can override. */
  libraryPeople(repo?: string) {
    return this.get<{ people: LibraryPerson[]; me?: string; admin_org?: string | null }>("/library/people", repo ? { repo } : {});
  }

  async keptVisuals(): Promise<KeptVisualDTO[]> {
    const got = await this.get<KeptVisualDTO[] | { visuals?: KeptVisualDTO[] }>("/kept-visuals");
    return Array.isArray(got) ? got : (got.visuals ?? []);
  }

  keptVisual(id: string) {
    return this.get<KeptVisualDTO>(`/kept-visuals/${encodeURIComponent(id)}`);
  }

  keptVisualVersions(id: string) {
    return this.get<{ current_rev?: number | null; versions: KeptVisualVersion[] }>(`/kept-visuals/${encodeURIComponent(id)}/versions`);
  }

  keptVisualPage(id: string, rev?: number) {
    return this.pageHtml(`/kept-visuals/${encodeURIComponent(id)}/html`, { rev });
  }

  /* The Library's saved plans, with local session drafts when requested. */
  async docs({ drafts, archived, ...query }: DocsQuery = {}): Promise<{ docs: AnalysisDoc[] }> {
    const got = await this.get<{ docs?: WireListedDoc[] }>("/analysis-docs", { ...query, drafts: drafts ? "true" : undefined, archived: archived ? "1" : undefined });
    return { docs: (got.docs ?? []).map(listedDoc) };
  }

  docSessionSummary(session: string) {
    return this.get<DocSessionSummary>("/analysis-docs/session-summary", { session });
  }

  async docTopics(query: { repo?: string; scope?: string } = {}): Promise<{ topics: DocTopic[] }> {
    const got = await this.get<{ topics?: { topic: string; count?: number }[] }>("/analysis-docs/topics", { ...query });
    return { topics: (got.topics ?? []).map((t) => ({ name: t.topic, count: t.count })) };
  }

  /* Every scope the person reads (their own, their teams', their org's), with or without docs. */
  docScopes(repo?: string) {
    return this.get<{ scopes: DocScope[] }>("/analysis-docs/scopes", { repo });
  }

  /* The folders the person can see, per scope they read (GET /library/folders). */
  libraryFolders() {
    return this.get<{ scopes: FolderGroup[] }>("/library/folders", {});
  }

  /* `scope` is the daemon's spelling: user, team:<id> or org:<id>. */
  createLibraryFolder(scope: string, name: string, visibility: FolderVisibility, canAdd: "owner" | "members" = "owner", repo?: string) {
    return this.post<LibraryFolder>("/library/folders", { scope, name, visibility, can_add: canAdd, ...(repo ? { repo } : {}) });
  }

  moveDocToFolder(id: string, scope: string, folder: string) {
    return this.put<unknown>(`/analysis-docs/${encodeURIComponent(id)}/folder`, { scope, folder });
  }

  async knowledgeMap(repo: string, scope: DocScope, paths: string[] = []): Promise<KnowledgeMap> {
    const got = await this.get<KnowledgeMap>("/analysis-docs/map", { repo, scope_kind: scope.kind, scope_id: scope.id, paths: JSON.stringify(paths), depth: 1 });
    return { ...got, nodes: got.nodes.map(({ category, ...node }) => ({ ...node, ...categoryOf(category) })) };
  }

  /* The reader can show saved text as soon as the document arrives. List and
     search callers await the complete record, including current placement. */
  async doc(id: string, repo?: string, onContent?: (doc: AnalysisDocDetail) => void): Promise<AnalysisDocDetail> {
    const doc = docDetail(await this.get<WireDoc>(`/analysis-docs/${encodeURIComponent(id)}`, { repo, view: onContent ? "reader" : undefined }));
    onContent?.(doc);
    // Approved plans already link their local record through source.ref. The
    // saved text stays readable when that session is no longer on this device.
    if (doc.source?.kind === "goal" && doc.source.ref?.startsWith("v_")) {
      const plan = await this.plan(doc.source.ref).catch(() => null);
      if (plan?.state === "approved" && plan.session === doc.source.session && plan.markdown && doc.files.some((f) => f.md === plan.markdown || f.md.startsWith(`${plan.markdown.trimEnd()}\n\n## What the person approved (r${plan.rev})`))) {
        const record = plan as Plan & Pick<AnalysisDocDetail, "revisions" | "threads">;
        return { ...doc, revisions: record.revisions, threads: record.threads, decisions: plan.decisions, verdict: plan.verdict };
      }
    }
    return doc;
  }

  /* Computed on this machine from its own records; needs no plan. */
  docResults(repo?: string) {
    return this.get<DocResults>("/analysis-docs/results", { repo });
  }

  shareDoc(id: string, scope: string) {
    return this.post<unknown>(`/analysis-docs/${encodeURIComponent(id)}/share`, { scope });
  }

  unshareDoc(id: string, scope: string) {
    return this.delete<unknown>(`/analysis-docs/${encodeURIComponent(id)}/share`, { scope });
  }

  /* Shared docs require `confirm` (409 shared_plan). Deletion ends sharing. */
  deleteDoc(id: string, confirm = false) {
    return this.delete<unknown>(`/analysis-docs/${encodeURIComponent(id)}`, confirm ? { confirm } : {});
  }

  deleteKeptPlan(id: string) {
    return this.delete<{ deleted: string }>(`/plans/${encodeURIComponent(id)}`, {});
  }

  archiveDoc(id: string) {
    return this.post(`/analysis-docs/${encodeURIComponent(id)}/archive`, {});
  }

  unarchiveDoc(id: string) {
    return this.post(`/analysis-docs/${encodeURIComponent(id)}/unarchive`, {});
  }

  archivePlan(id: string) {
    return this.post(`/plans/${encodeURIComponent(id)}/archive`, {});
  }

  unarchivePlan(id: string) {
    return this.post(`/plans/${encodeURIComponent(id)}/unarchive`, {});
  }

  async bulkDocs(request: BulkDocsRequest) {
    const results: BulkDocResult[] = [];
    for (const ids of libraryDocBatches(request.ids)) {
      try {
        const batch = await this.post<{ results: BulkDocResult[] }>("/library/docs/bulk", { ...request, ids });
        results.push(...batch.results);
      } catch (error) {
        if (!(error instanceof DaemonError)) throw error;
        results.push(...ids.map((id) => ({ id, ok: false, code: error.code, error: error.message })));
      }
    }
    return { results };
  }

  /* With `dir` the daemon writes the file there; without, it comes back as base64. */
  exportDoc(id: string, format: "md" | "docx" | "zip", dir?: string, destination: ExportDestination = "download") {
    return this.post<DocExport>(`/analysis-docs/${encodeURIComponent(id)}/export`, { format, destination, ...(dir ? { dir } : {}) });
  }

  async exportDocs(ids: string[], format: "md" | "zip", destination: ExportDestination = "download", repo?: string) {
    const downloads: Pick<BulkDocExport, "filename" | "content_b64">[] = [];
    const skipped: Omit<BulkDocResult, "ok">[] = [];
    for (const batch of libraryDocBatches(ids)) {
      try {
        const archive = await this.post<BulkDocExport>("/library/docs/export", { ids: batch, format, destination, repo });
        skipped.push(...archive.skipped);
        if (archive.skipped.length < batch.length) {
          downloads.push({ filename: archive.filename, content_b64: archive.content_b64 });
        }
      } catch (error) {
        if (!(error instanceof DaemonError)) throw error;
        skipped.push(...batch.map((id) => ({ id, code: error.code, error: error.message })));
      }
    }
    return { downloads, skipped };
  }

  /* The org's doc policy: which export destinations it allows. */
  docPolicy(repo?: string) {
    return this.get<DocPolicy>("/analysis-docs/policy", { repo });
  }

  /* The person's own doc switches, and which their org has locked. */
  async docSwitches(repo?: string) {
    return (await this.get<{ switches: DocSwitch[] }>("/analysis-docs/switches", { repo })).switches;
  }

  orgSettings() {
    return this.get<OrgSettings>("/org-settings");
  }

  inviteOrgMember(state: Pick<OrgSettings, "org_id" | "actor_sub">, email: string) {
    return this.post<{ email_sent: boolean; join_url?: string | null; join_command?: string }>("/account/org-invite", {
      org_id: state.org_id, actor_sub: state.actor_sub, email,
    });
  }

  diskPolicy() {
    return this.get<{ org_id: string; actor_sub: string; version: number; agent_disk_policy: DiskPolicy | null }>("/org-settings", { disk: 1 });
  }

  setOrgSetting(state: OrgSettings, name: OrgSettingName | typeof DISK_EXCEPTIONS | typeof DISK_POLICY | typeof GIT_LOCATIONS, value: string | string[] | ProviderUpdatePolicy | Who[] | DiskPolicyUpdate, group?: string) {
    if (name === DISK_POLICY || name === DISK_EXCEPTIONS || name === GIT_LOCATIONS || isChatSetting(name)) return this.put<OrgSettings>("/org-settings", { org_id: state.org_id, actor_sub: state.actor_sub, name, value, previous: state.chat?.version });
    const switches = group ? state.policy.groups[group].switches : state.policy.switches;
    const previous = name === "provider_cli_updates" ? state.policy.provider_cli_updates ?? { mode: "automatic", locked: false }
      : name === "share_links" ? state.policy.share_links ?? "org" : switches[name] ?? ((name === "store" || name === "share") && "plan" in state && (state.plan === "team" || state.plan === "enterprise") ? "default_on" : "off");
    return this.put<OrgSettings>("/org-settings", { org_id: state.org_id, actor_sub: state.actor_sub, name, value, previous, group });
  }

  /* Sets one of the person's own switches; the daemon refuses (403) one the org has locked.
     `store` is the library location (on: brindle servers, off: this Mac); setting it moves
     the plans, and `left` counts those not moved yet. */
  async setDocSwitch(name: DocSwitchName, on: boolean) {
    return this.put<DocSwitchesSet>("/analysis-docs/switches", { name, on });
  }

  /* Settings › Doc format for one level (org, or team:<id>). */
  docFormat(level = "org") {
    return this.get<DocFormatView>("/doc-format", { level });
  }

  /* Replaces what one level of the doc format sets. */
  setDocFormat(format: Partial<DocFormat>, version: number, level = "org") {
    return this.put<DocFormatView>("/doc-format", { level, format, version });
  }

  /* brindle's disk use as last measured, at once; `fresh` measures again
     (the daemon measures every worktree on a thread of its own). */
  storage(repo?: string, opts: { fresh?: boolean } = {}) {
    return this.get<StorageReport>("/storage", { repo, fresh: opts.fresh ? 1 : undefined });
  }

  /* Removes one worktree (merged or abandoned; the engine checks it again),
     its branch tip archived first. The app asks the person before calling
     this, and sends one call per confirmed path: never the route's
     `abandoned`, which removes whatever the engine lists at that moment. */
  cleanStorage(target: { path: string }) {
    return this.post<StorageCleaned>("/storage/clean", target);
  }

  /* The public client ids for the in-app Google / Microsoft sign-in; null hides that button. */
  docExportConfig(repo?: string) {
    return this.get<DocExportConfig>("/analysis-docs/export-config", { repo });
  }

  /* The team's export destination (kind null when none). Changing it is admin only. */
  docDestination(repo?: string) {
    return this.get<TeamDestination>("/analysis-docs/destination", { repo });
  }

  setDocDestination(body: { kind: TeamDestinationKind; target: { drive_id: string; folder_id?: string } | { site: string; folder?: string }; credential: string | { tenant_id: string; client_id: string; client_secret: string } }) {
    return this.put<TeamDestination>("/analysis-docs/destination", body);
  }

  clearDocDestination() {
    return this.delete<unknown>("/analysis-docs/destination", {});
  }

  profile(name: string, repo?: string) {
    return this.get<ProfileDetail>(`/profiles/${encodeURIComponent(name)}`, { repo });
  }

  patchConfig(body: ConfigPatch) {
    return this.patch<ConfigUpdated>("/config", body);
  }

  /* The person's own settings (~/.brindle/config.json's claude_ and opencode_permission_mode). */
  userSettings() {
    return this.get<UserSettings>("/user-settings");
  }

  patchUserSettings(body: Partial<UserSettings>) {
    return this.patch<UserSettings>("/user-settings", body);
  }

  /* The declarative coding CLIs and the person's setup of each (routes_coding_tools.py). */
  codingTools() {
    return this.get<{ tools: CodingToolDTO[] }>("/coding-tools");
  }

  patchCodingTool(name: string, change: CodingToolChange) {
    return this.patch<CodingToolDTO>(`/coding-tools/${encodeURIComponent(name)}`, change);
  }

  debug(appVersion?: string) {
    return this.get<DebugState>("/debug", appVersion ? { app_version: appVersion } : undefined);
  }

  setDebug(enabled: boolean) {
    return this.put<DebugState>("/debug", { enabled });
  }

  debugLog(entry: DebugEntry) {
    return this.post<{ recorded: boolean }>("/debug/log", entry);
  }

  changePermissions(body: PermissionChange) {
    return this.post<PermissionChanged>("/permissions", body);
  }

  /* The permission policy: the chosen preset, the unmatched setting, every rule
     with its 24-hour prompt count, and the saved actions. */
  permissions() {
    return this.get<PermissionPolicyDTO>("/permissions");
  }

  /* The ask rate and top causes of permission asks over the last `days` (default 7). */
  permissionReport(days?: number) {
    return this.get<PermissionReport>(`/permissions/report${days ? `?days=${days}` : ""}`);
  }

  /* Start over from a preset; the person's own and learned rules stay. Answers the whole policy. */
  setPermissionPreset(preset: PermissionPreset) {
    return this.put<PermissionPolicyDTO>("/permissions/preset", { preset });
  }

  /* PUT /permissions/groups: change capability group baselines and subcategory answers
     (allow | ask | deny | inherit); the rest stay. Answers the whole policy. */
  setPermissionGroups(groups: Record<string, { baseline?: string; subcategories?: Record<string, string> }>) {
    return this.put<PermissionPolicyDTO>("/permissions/groups", { groups });
  }

  setPermissionUnmatched(unmatched: PermissionUnmatched) {
    return this.patch<PermissionPolicyDTO>("/permissions", { unmatched });
  }

  createPermissionRule(body: PermissionRulePut & { kind: PermissionKind; match: string; decision: PermissionDecision }) {
    return this.post<PermissionRuleDTO>("/permissions/rules", body);
  }

  updatePermissionRule(id: string, body: PermissionRulePut) {
    return this.put<PermissionRuleDTO>(`/permissions/rules/${encodeURIComponent(id)}`, body);
  }

  deletePermissionRule(id: string) {
    return this.delete<PermissionDeleted>(`/permissions/rules/${encodeURIComponent(id)}`, {});
  }

  addPermissionException(id: string, body: PermissionExceptionPut) {
    return this.post<PermissionRuleDTO>(`/permissions/rules/${encodeURIComponent(id)}/exceptions`, body);
  }

  createSavedAction(body: SavedActionPut & { kind: SavedActionKind; pattern: string; decision: "allow" | "deny" }) {
    return this.post<SavedActionDTO>("/permissions/saved", body);
  }

  updateSavedAction(id: string, body: SavedActionPut) {
    return this.put<SavedActionDTO>(`/permissions/saved/${encodeURIComponent(id)}`, body);
  }

  deleteSavedAction(id: string) {
    return this.delete<PermissionDeleted>(`/permissions/saved/${encodeURIComponent(id)}`, {});
  }

  /* The requests waiting on the person, one item per kind and general form (`repo` narrows). */
  permissionAsks(repo?: string) {
    return this.get<AskGroupDTO[]>("/permissions/asks", { repo });
  }

  decidePermissionAsks(body: AskDecide) {
    return this.post<AskDecisionDTO>("/permissions/asks/decide", body);
  }

  /* What allowing everything waiting would grant, within each request's own policy. */
  permissionAllowAllPlan(repo?: string, forever = false) {
    return this.get<AllowAllPlanDTO>("/permissions/asks/plan", { repo, forever: forever ? "1" : undefined });
  }

  permissionAllowAll(repo?: string, forever = false) {
    return this.post<AllowAllPlanDTO>("/permissions/asks/allow-all", { repo, forever });
  }

  /* Except the blocked requests from the deny rules that block them, then allow them. */
  permissionUnblock(repo?: string, forever = false) {
    return this.post<AllowAllPlanDTO>("/permissions/asks/unblock", { repo, forever });
  }

  /* The organization's approval administration (routes_org_permissions): its members' roles
     and the approval policy. */
  orgPermissions() {
    return this.get<OrgPermissionsDTO>("/org-permissions");
  }

  assignOrgRole(body: OrgAssignmentRequestDTO) {
    return this.put<OrgAssignmentDTO>("/org-permissions/role-assignment", body);
  }

  saveOrgApprovalPolicy(body: OrgPolicyRequestDTO) {
    return this.put<OrgApprovalPolicyDTO>("/org-permissions/policy", body);
  }

  /* Starts a sign-in as a job: a job.progress event carries the URL to open
     in the system browser (or, with `device`, the code to type); job.done
     means the daemon stored the tokens. */
  /* `restart`: a sign-in still running is ended and a fresh one started (Try again). */
  async accountLogin(device = false, restart = false): Promise<Job> {
    const job = await this.post<Job>("/account/login", restart ? { device, restart } : { device });
    return { ...job, onCompleted: () => void reportFunnelStep(this, "signed_in") };
  }

  accountLogout() {
    return this.post<AccountSaid>("/account/logout", {});
  }

  switchOrg(org: string) {
    return this.post<AccountSaid>("/account/switch-org", { org });
  }

  /* A brindle://org/<id> link: the engine switches to that team when it's safe, else says to offer it. */
  orgLink(org: string) {
    return this.post<OrgLinkDTO>("/account/org-link", { org });
  }

  profiles(repo?: string) {
    return this.get<ProfileDTO[]>("/profiles", { repo });
  }

  createProfile(body: ProfileNew) {
    return this.post<ProfileCreated>("/profiles", body);
  }

  updateProfile(name: string, body: ProfileEdit) {
    return this.put<ProfileCreated>(`/profiles/${encodeURIComponent(name)}`, body);
  }

  definition(repo: string, name: string) {
    return this.get<DefinitionRead>(`/profiles/${encodeURIComponent(name)}/definition`, { repo });
  }

  /* An imported file as a draft; an invalid one is refused with what to correct. */
  previewDefinition(repo: string, text: string, update?: string) {
    return this.post<{ draft: AgentDefinition }>("/definitions/preview", { repo, text, update });
  }

  exportDefinition(repo: string, definition: AgentDefinition) {
    return this.post<{ markdown: string }>("/definitions/export", { repo, definition });
  }

  definitionSuggestions(repo: string, definition: AgentDefinition) {
    return this.post<{ suggestions: DefinitionSuggestion[] }>("/definitions/suggestions", { repo, definition });
  }

  saveDefinition(body: DefinitionSave) {
    return this.put<DefinitionResult>(`/definitions/${encodeURIComponent(body.definition.name)}`, body);
  }

  /* A personal agent only; the revision it returns restores the file. */
  removeDefinition(repo: string, name: string, expected_version: string) {
    return this.delete<{ previous: string }>(`/definitions/${encodeURIComponent(name)}`, { repo, expected_version });
  }

  definitionAudit(repo: string, seq: number) {
    return this.get<DefinitionAudit>(`/definitions/audit/${seq}`, { repo });
  }

  /* Every rule pack that would load for the repo (profiles.list_rule_packs),
     each with its one-line description. Ahead of the engine: GET /rules. */
  rulePacks(repo: string) {
    return this.get<RulePackInfo[]>("/rules", { repo });
  }

  /* `keys: false`: without the stored keys, which take the engine the longest to read. */
  config(repo?: string, opts: { keys?: boolean } = {}) {
    return this.get<Config>("/config", { repo, keys: opts.keys === false ? 0 : undefined });
  }

  /* Which profiles each weight tier tries, the reviewer, the excluded
     providers (each with the scope it comes from) and every profile's
     model, provider, availability and cost tier. `scope: "user"`: the
     person's own settings and library, as every repo starts from them (`repo`
     still gives the org policy). `learned: false`: each kind's `learned` is
     null, without the seconds working it out takes. */
  routing(repo: string, opts: { scope?: "user"; learned?: boolean; includeRepoOrders?: boolean } = {}) {
    return this.get<RoutingDTO>("/routing", {
      repo, scope: opts.scope, learned: opts.learned === false ? 0 : undefined,
      include_repo_orders: opts.includeRepoOrders ? 1 : undefined,
    });
  }

  putRouting(body: RoutingPut) {
    return this.put<RoutingUpdated>("/routing", body);
  }

  /* Keep the "What's changed" notice (RoutingDTO.migration) closed, in every repo;
     `false` brings it back (Undo). */
  dismissRoutingMigration(dismissed = true) {
    return this.post<{ dismissed: boolean }>("/routing/migration/dismiss", { dismissed });
  }

  /* `base`: the rule the change was made against; the daemon refuses it (409) if that has changed.
     `restore`: given for Undo only, what the save being undone answered in `was`. */
  putRoutingRule(repo: string, size: string, rule: RoutingRule | null, scope?: RoutingScope, base?: RoutingRule, restore?: RoutingRuleUpdateDTO["was"]) {
    return this.put<RoutingRuleUpdateDTO>(`/routing/rules/${encodeURIComponent(size)}`, { repo, scope, rule, base, restore: restore ?? undefined, undo: restore !== undefined || undefined });
  }

  agentsDoctor(repo: string, scope?: "user") {
    return this.get<AgentsDoctorDTO>("/agents/doctor", { repo, scope });
  }

  acknowledgeAgentsDoctor(repo: string, finding: AgentDoctorFindingDTO, scope?: "user") {
    const params = new URLSearchParams({ repo });
    if (scope) params.set("scope", scope);
    return this.put<AgentsDoctorDTO>(`/agents/doctor?${params}`, finding);
  }

  // A different session may open before a global change settles.
  private savingWrite?: Promise<unknown>;

  async sessionTokenSaving(root: string) {
    if (this.savingWrite) await this.savingWrite.catch(() => {});
    return this.get<SessionTokenSavingDTO>(`/sessions/${encodeURIComponent(root)}/token-saving`);
  }

  async putSessionTokenSaving(root: string, setting: { enabled: boolean } | { manual: boolean }) {
    const write = this.put<SessionTokenSavingDTO>(`/sessions/${encodeURIComponent(root)}/token-saving`, setting);
    this.savingWrite = write;
    try {
      return await write;
    } finally {
      if (this.savingWrite === write) this.savingWrite = undefined;
    }
  }

  /* What routing aims for in the repo, with the preview at that point. */
  routingGoal(repo: string) {
    return this.get<RoutingGoalDTO>("/routing/goal", { repo });
  }

  /* Sets the aim; the reply is the goal as stored (org policy may clamp it) with its preview. */
  putRoutingGoal(body: RoutingGoalPut) {
    return this.put<RoutingGoalDTO>("/routing/goal", body);
  }

  /* brindle Media (routes_media.py): the engine's switch, and what the Media screens show. */
  mediaSwitch() {
    return this.get<{ enabled: boolean; available: boolean }>("/media/switch");
  }

  // Sign-in on an older engine can enable its confirmed new store while other writes are still held.
  setMediaSwitch(enabled: boolean, switchStore?: string) {
    return this.put<{ enabled: boolean }>("/media/switch", { enabled }, undefined, switchStore);
  }

  mediaReleaseLink() {
    return this.get<MediaReleaseLink>("/media/release-link");
  }

  setMediaReleaseLink(key: string, baseUrl: string) {
    return this.put<MediaReleaseLink>("/media/release-link", { key, baseUrl });
  }

  disconnectMediaReleaseLink() {
    return this.delete<MediaReleaseLink>("/media/release-link", {});
  }

  setMediaReleaseRepos(repos: string[]) {
    return this.put<MediaReleaseLink>("/media/release-link/repos", { repos });
  }

  dismissMediaReleaseLinkFailure(failure: string) {
    return this.post<MediaReleaseLink>("/media/release-link/dismiss", { failure });
  }

  mediaServerSession() {
    return this.get<MediaServerSession>("/media/server/session");
  }

  exchangeMediaSession(code: string, verifier: string, enable: boolean) {
    return this.post<MediaServerSession>("/media/server/session", { code, code_verifier: verifier, enable });
  }

  disconnectMediaServer() {
    return this.delete<MediaServerSession>("/media/server/session", {});
  }

  mediaSettings() {
    return this.get<{ share_anonymous_results: boolean }>("/media/settings");
  }

  setMediaSharing(enabled: boolean) {
    return this.put<{ share_anonymous_results: boolean }>("/media/settings", { share_anonymous_results: enabled });
  }

  mediaToday() {
    return this.get<TodayData>("/media/today");
  }

  rerunMediaDrafts() {
    return this.post<{ ok: boolean }>("/media/today/draft");
  }

  mediaTopics() {
    return this.get<MediaTopicsDTO>("/media/topics");
  }

  decideMediaTopic(id: string, decision: MediaTopicDecisionDTO["decision"]) {
    return this.put<MediaTopicDecisionDTO>(`/media/topics/${encodeURIComponent(id)}/decision`, { decision });
  }

  /* Drafts an accepted suggestion on this Mac, or queues it behind the current pass. */
  draftMediaTopic(id: string) {
    return this.post<MediaDraftDTO | { status: "queued" }>(`/media/topics/${encodeURIComponent(id)}/draft`);
  }

  mediaMissed() {
    return this.get<MissedData>("/media/missed");
  }

  dismissMediaMissed(id: string) {
    return this.post<MissedData>(`/media/missed/${encodeURIComponent(id)}/dismiss`);
  }

  draftMediaMissed(id: string) {
    return this.post<MissedData & { drafted: number }>(`/media/missed/${encodeURIComponent(id)}/draft`);
  }

  notifyMediaHosting() {
    return this.post<MissedData>("/media/missed/interest");
  }

  mediaSources() {
    return this.get<SourcesData>("/media/sources");
  }

  /* The engine reads the address as a feed, a website or a GitHub repository; one it already holds comes back as it is. */
  addMediaSource(address: string) {
    return this.post<MediaSource>("/media/sources", { address });
  }

  unpostedMediaItems() {
    return this.get<{ items: { id: string; sourceId: string; sourceName: string; title: string; date: string; reason: string | null }[] }>("/media/composer/unposted");
  }

  /* A first version of a post from what the source holds. */
  draftFromMediaSource(id: string, itemId?: string) {
    return this.post<SourceDraft>(`/media/sources/${encodeURIComponent(id)}/draft`, { itemId });
  }

  /* `was` is the rule the screen last saw: the engine refuses (409) when it holds a newer one. */
  setMediaSourceRule(id: string, rule: string, was?: string) {
    return this.put<{ id: string; rule: string }>(`/media/sources/${encodeURIComponent(id)}/rule`, { rule, was });
  }

  mediaAccounts() {
    return this.get<{ accounts: MediaAccount[] }>("/media/accounts");
  }

  mediaOfficialAccounts() {
    return this.get<{ accounts: import("../media/connect/officialConnect").OfficialAccount[] }>("/media/connect/accounts");
  }

  startMediaConnect(platform: string) {
    return this.post<{ authorize_url: string; expires_at: number; state: string; session: string }>(`/media/connect/${encodeURIComponent(platform)}`);
  }

  finishMediaConnect(body: { state: string; code: string; timezone: string; session: string }) {
    return this.post<{ account: import("../media/connect/officialConnect").OfficialAccount }>("/media/connect/finish", body);
  }

  /* Set up, saved whole: the reply is what the engine now holds, and `done` is true only once all of it is. */
  mediaSetup() {
    return this.get<SavedSetup>("/media/setup");
  }

  saveMediaSetup(body: Omit<SavedSetup, "done" | "accounts" | "sources"> & { accounts: { platform: string; handle: string }[]; sources: { kind: string; name: string }[] }) {
    return this.put<SavedSetup>("/media/setup", body);
  }

  /* An account's pause, from the engine's store. Pausing and resuming are written before the reply. */
  mediaPause(accountId: string) {
    return this.get<PauseState>(`/media/accounts/${encodeURIComponent(accountId)}/pause`);
  }

  setMediaPause(accountId: string, body: { paused: boolean; reason?: string; mode?: string; askAgain?: boolean }) {
    return this.put<PauseState>(`/media/accounts/${encodeURIComponent(accountId)}/pause`, body);
  }

  mediaTeam() {
    return this.get<TeamData>("/media/team");
  }

  setMediaRole(personId: string, role: string) {
    return this.put<TeamData>(`/media/team/${encodeURIComponent(personId)}/role`, { role });
  }

  /* Records a pending invite: no mail is sent. */
  inviteMediaPerson(email: string) {
    return this.post<TeamData>("/media/team/invites", { email });
  }

  /* Who covers a launch; the engine refuses (400) a person who can't approve it. */
  saveMediaCoverage(launchId: string, choice: string, personId: string | null) {
    return this.put<TeamData>("/media/team/coverage", { launchId, choice, personId });
  }

  /* BEGIN Media Email. The person's own email tool sends; the key is kept by the engine and never comes back. */
  mediaEmail() {
    return this.get<EmailData>("/media/email");
  }

  connectMediaEmail(provider: string, key: string, baseUrl?: string) {
    return this.post<EmailAccount>("/media/email/accounts", { provider, key, baseUrl });
  }

  updateMediaEmailAccount(id: string, changes: EmailAccountChanges) {
    return this.put<EmailAccount>(`/media/email/accounts/${encodeURIComponent(id)}`, changes);
  }

  disconnectMediaEmail(id: string) {
    return this.delete<EmailAccount>(`/media/email/accounts/${encodeURIComponent(id)}`, {});
  }

  mediaEmailAudiences(id: string) {
    return this.get<EmailAudiences>(`/media/email/accounts/${encodeURIComponent(id)}/audiences`);
  }

  /* Starts an OAuth sign-in; the engine answers 501 for a tool that does not sign in this way yet. */
  startMediaEmailSignIn(provider: string, redirectUri: string, state: string) {
    return this.post<{ url: string }>(`/media/email/providers/${encodeURIComponent(provider)}/oauth/start`, { redirectUri, state });
  }

  /* Writes a newsletter from the stories not yet in one; null when there is nothing to send. */
  draftMediaEmail(accountId: string, itemIds?: string[]) {
    return this.post<EmailDraft | null>("/media/email/drafts", { accountId, itemIds });
  }

  draftMediaEmailVersion(kind: "post" | "story", accountId: string, parentId: string, revision: number) {
    return this.post<EmailDraft>("/media/email/versions", { kind, accountId, parentId, revision });
  }

  mediaEmailDraft(id: string) {
    return this.get<EmailDraft>(`/media/email/drafts/${encodeURIComponent(id)}`);
  }

  decideMediaEmail(id: string, revision: number, decision: EmailDecision) {
    return this.post<EmailDraft>(`/media/email/drafts/${encodeURIComponent(id)}/decision`, { ...decision, revision });
  }

  mediaEmailStats(id: string) {
    return this.post<{ stats: EmailStats | null }>(`/media/email/drafts/${encodeURIComponent(id)}/stats`, {});
  }
  /* END Media Email. */

  /* BEGIN Media Review. */
  mediaReview() {
    return this.get<MediaReviewData>("/media/review");
  }

  decideMediaReviewDraft(id: string, body: ReviewDecision & { revision: number }) {
    return this.post<ReviewDecisionResult>(
      `/media/review/drafts/${encodeURIComponent(id)}/decision`, body,
    );
  }

  decideMediaReviewStory(versions: (ReviewDecision & { id: string; revision: number })[], email: Pick<EmailDraft, "id" | "revision">) {
    return this.post<{ versions: ReviewDecisionResult[] }>("/media/review/story/decision", { versions, email });
  }
  /* END Media Review. */

  /* BEGIN Media Calendar and Drafts. */
  mediaCalendar() {
    return this.get<CalendarData>("/media/calendar");
  }

  saveMediaCalendarDraft(body: CalendarDraftInput, existing?: { id: string; revision: number }) {
    return existing
      ? this.put<CalPost>(`/media/calendar/drafts/${encodeURIComponent(existing.id)}`, { ...body, revision: existing.revision })
      : this.post<CalPost>("/media/calendar/drafts", body);
  }

  deleteMediaCalendarDraft(id: string, revision: number) {
    return this.delete<{ removed: string }>(`/media/calendar/drafts/${encodeURIComponent(id)}`, { revision });
  }

  /* What each network accepts, for the post editor's previews and checks. */
  mediaNetworks() {
    return this.get<{ networks: Record<string, Partial<NetworkRules>> }>("/media/networks");
  }

  /* The post as a plain request asks it changed ("Make it shorter"). */
  askMediaComposer(body: { text: string; request: string; platform?: string }) {
    return this.post<{ text: string }>("/media/composer/ask", body);
  }

  /* A picture or video from this computer: the engine keeps its bytes and answers what a post carries for it. */
  addMediaFile(file: Blob) {
    return this.request<{ url: string; kind: "image" | "video" }>(this.url("/media/files"), {
      method: "POST",
      headers: { "Content-Type": "application/octet-stream" },
      body: file,
    });
  }

  async mediaFile(name: string): Promise<Blob> {
    const response = await this.fetchImpl(mediaServerUrl(this.url(`/media/files/${encodeURIComponent(name)}`)), {
      headers: { Authorization: `Bearer ${this.token}` },
    });
    if (!response.ok) throw new DaemonError("not_found", response.statusText, response.status);
    return response.blob();
  }
  /* END Media Calendar and Drafts. */

  /* BEGIN Media Outreach, Replies and Automation. */
  mediaOutreach() {
    return this.get<OutreachData>("/media/outreach");
  }

  decideMediaOutreachTarget(id: string, body: OutreachDecision) {
    return this.post<OutreachData>(`/media/outreach/targets/${encodeURIComponent(id)}/decision`, body);
  }

  mediaAutomation() {
    return this.get<AutomationData & { offers: AutomationOffer[] }>("/media/automation");
  }

  setMediaAutomationRule(id: string, enabled: boolean) {
    return this.put<AutomationData & { offers: AutomationOffer[] }>(`/media/automation/rules/${encodeURIComponent(id)}`, { enabled });
  }

  async decideMediaAutomationOffer(id: string, decision: "accepted" | "declined") {
    const data = await this.post<AutomationData & { offers: AutomationOffer[] }>(
      `/media/automation/offers/${encodeURIComponent(id)}/decision`, { decision },
    );
    this.inboxAcknowledgements++;
    return data;
  }
  /* END Media Outreach, Replies and Automation. */

  /* BEGIN Media Launch and Results. */
  /* Launches the person makes. */
  mediaLaunches() {
    return this.get<{ launches: MadeLaunch[] }>("/media/launches");
  }

  createMediaLaunch(fields: LaunchFields & { offerId?: string; origin?: "made" | "offer" | "sentence" }) {
    return this.post<MadeLaunch>("/media/launches", fields);
  }

  updateMediaLaunch(id: string, revision: number, fields: Partial<LaunchFields> & { keepLines?: boolean }) {
    return this.put<MadeLaunch>(`/media/launches/${encodeURIComponent(id)}`, { ...fields, revision });
  }

  previewMediaLaunchMove(id: string, launchAt: string) {
    return this.post<MovePreview>(`/media/launches/${encodeURIComponent(id)}/move-preview`, { launchAt });
  }

  endMediaLaunch(id: string, revision: number, choice: EndChoice) {
    return this.post<MadeLaunch>(`/media/launches/${encodeURIComponent(id)}/end`, { revision, choice });
  }

  mediaLaunchPageLive(id: string) {
    return this.post<MadeLaunch>(`/media/launches/${encodeURIComponent(id)}/live`);
  }

  mediaLaunchPost(id: string, post: string, action: "approve" | "send-now", revision: number) {
    const body: MediaLaunchPostActionDTO = { revision };
    return this.post<MadeLaunch>(`/media/launches/${encodeURIComponent(id)}/posts/${encodeURIComponent(post)}/${action}`, body);
  }

  moveMediaLaunchPost(id: string, post: string, at: string) {
    return this.post<MadeLaunch>(`/media/launches/${encodeURIComponent(id)}/posts/${encodeURIComponent(post)}/move`, { at });
  }

  tellMediaLaunch(sentence: string) {
    return this.post<TellReply>("/media/launches/tell", { sentence });
  }

  dismissMediaLaunchOffer(id: string) {
    return this.post<{ offers: LaunchOffer[] }>(`/media/launch-offers/${encodeURIComponent(id)}`, { decision: "dismissed" });
  }

  /* Stories a rule holds until a release or a date. */
  mediaHeldLaunches() {
    return this.get<{ launches: StoredLaunch[] }>("/media/launches/held");
  }

  checkMediaLaunch(id: string) {
    return this.post<StoredLaunch>(`/media/launches/${encodeURIComponent(id)}/check`);
  }

  releaseMediaLaunch(id: string) {
    return this.post<StoredLaunch>(`/media/launches/${encodeURIComponent(id)}/release`);
  }

  mediaInsights() {
    return this.get<MediaCustomerInsightsDTO>("/media/insights");
  }

  mediaAnalytics(range: { from: string; to: string; timeZone?: string; platform?: string }) {
    return this.get<MediaAnalyticsDTO>("/media/analytics", range);
  }

  mediaResults(week?: string, delivery?: string) {
    return this.get<StoredResults>("/media/results", { week, delivery });
  }

  reconcileMediaReceipt(id: string, answer: Answer, link?: string) {
    return this.put<SendOutcome>(`/media/results/receipts/${encodeURIComponent(id)}/reconciliation`, { answer, link });
  }

  saveMediaDigestState(week: string, body: Partial<DigestState>) {
    return this.put<DigestState>(`/media/results/digest/${encodeURIComponent(week)}`, body);
  }
  /* END Media Launch and Results. */

  /* Local models (routes_local_models.py). Refusals are DaemonErrors with a
     stable code. A setup or download reports through `local_models.job` events. */
  localServers(repo?: string) {
    return this.get<LocalServersDTO>("/local-models/servers", { repo });
  }

  /* `confirmed`: the person agreed to use a server that isn't this machine. */
  checkLocalServer(url: string, confirmed = false, repo?: string) {
    return this.post<LocalServerDTO>("/local-models/servers/check", { url, confirmed, repo });
  }

  /* A job; job.done's result is a LocalToolTestDTO. */
  testLocalToolCall(url: string, model: string, confirmed = false, repo?: string) {
    return this.post<Job>("/local-models/servers/tool-test", { url, model, confirmed, repo });
  }

  savedLocalServers(repo?: string) {
    return this.get<LocalServersDTO>("/local-models/saved-servers", { repo });
  }

  saveLocalServer(url: string, confirmed = false, repo?: string) {
    return this.post<LocalServerDTO>("/local-models/saved-servers", { url, confirmed, repo });
  }

  forgetLocalServer(baseUrl: string) {
    return this.delete<{ removed: boolean }>("/local-models/saved-servers", { base_url: baseUrl });
  }

  savedLocalModels(repo?: string) {
    return this.get<LocalSavedModelsDTO>("/local-models/saved", { repo });
  }

  /* `expected`: the saved models the person was looking at. Refused as `changed` when this
     model, or who has a task size it takes or lets go of, is no longer as there. */
  saveLocalModel(body: { url: string; model: string; sizes: string[]; repo?: string; confirmed?: boolean; context_tokens?: number; expected?: LocalSavedModelDTO[] }) {
    return this.post<LocalSavedModelDTO>("/local-models/saved", body);
  }

  forgetLocalModel(expected: LocalSavedModelDTO, repo?: string) {
    return this.delete<{ removed: boolean }>(`/local-models/saved/${encodeURIComponent(expected.profile)}`, { expected }, { repo });
  }

  localRuntime(repo?: string, model?: string) {
    return this.get<LocalRuntimeStatusDTO>("/local-models/runtime", { repo, model });
  }

  localRuntimeModels(repo?: string) {
    return this.get<LocalRuntimeModelsDTO>("/local-models/runtime/models", { repo });
  }

  stopLocalModel(model: string) {
    return this.post<{ stopped: boolean }>(`/local-models/runtime/models/${encodeURIComponent(model)}/stop`);
  }

  localRuntimeSettings(repo?: string) {
    return this.get<LocalRuntimeSettingsDTO>("/local-models/runtime/settings", { repo });
  }

  /* null puts a setting back to brindle's default. `expected`: the values being changed, as the
     person saw them; refused as `changed` when one is another by now. */
  saveLocalRuntimeSettings(changes: Partial<Omit<LocalRuntimeSettingsDTO, "problem">>, expected?: Partial<Omit<LocalRuntimeSettingsDTO, "problem">>) {
    return this.put<LocalRuntimeSettingsDTO>("/local-models/runtime/settings", { changes, expected });
  }

  localSetupJob() {
    return this.get<LocalCurrentJobDTO>("/local-models/runtime/job");
  }

  cancelLocalSetupJob(id: string) {
    return this.post<LocalSetupJobDTO>(`/local-models/runtime/job/${encodeURIComponent(id)}/cancel`);
  }

  startLocalSetup(body: { offer_id: string; model?: string; repo?: string }) {
    return this.post<LocalSetupJobDTO>("/local-models/runtime/setup", body);
  }

  startLocalDownload(model: string, repo?: string) {
    return this.post<LocalSetupJobDTO>("/local-models/runtime/download", { model, repo });
  }

  /* Hash the person's own model file in the background; the done job carries its file_id. */
  startLocalIdentify(path: string) {
    return this.post<LocalSetupJobDTO>("/local-models/runtime/identify", { path });
  }

  /* `expected`: the built-in model the person saw this size assigned to, null for none. */
  turnOnLocalRouting(body: { offer_id: string; model?: string; size?: string; repo?: string; expected?: string | null }) {
    return this.put<{ saved: boolean }>("/local-models/runtime/routing", body);
  }

  /* `model`: only while the size is still that model's. */
  turnOffLocalRouting(size = "light", model?: string) {
    return this.delete<{ saved: boolean }>("/local-models/runtime/routing", { size, model });
  }

  /* A job; job.done's result is a LocalRemovalPlanDTO. No model: everything brindle downloaded. */
  planLocalRemoval(model?: string) {
    return this.post<Job>("/local-models/runtime/removal-plan", { model });
  }

  removeLocalDownloads(planId: string) {
    return this.post<{ removed: boolean }>("/local-models/runtime/remove", { plan_id: planId });
  }

  /* The app's effective theme, so Claude Code panes launch in the matching ANSI theme. */
  putAppTheme(theme: "light" | "dark") {
    return this.put<{ theme: string }>("/app/theme", { theme });
  }

  /* The person's profile photo, as a data URL (null: none), and keeping or removing it. */
  profilePhoto(account?: ChatAccount) {
    return this.get<{ photo: string | null; team_pending?: boolean; team_unshared?: boolean }>("/profile/photo", expectedAccount(account));
  }

  saveProfilePhoto(image: string, account?: ChatAccount) {
    return this.put<{ photo: string | null; team_pending?: boolean; team_unshared?: boolean }>("/profile/photo", { image }, expectedAccount(account));
  }

  removeProfilePhoto(account?: ChatAccount) {
    return this.delete<{ photo: string | null; team_pending?: boolean; team_unshared?: boolean }>("/profile/photo", {}, expectedAccount(account));
  }

  doctor(repo?: string) {
    return this.get<DoctorCheck[]>("/doctor", { repo });
  }

  /* With `repo`, the learner's kept note for it comes too. */
  account(repo?: string) {
    return this.get<AccountInfo>("/account", { repo });
  }

  /* The provider CLI's own sign-in (claude auth login, codex login ...), in a
     terminal of the daemon's: the browser and the CLI do the signing in.
     `method`, where the CLI has a flag for it (picker.LOGIN_METHODS:
     claude's claudeai / console / sso, codex's device). `restart`: a login
     still running is ended and the CLI started afresh, rather than its
     terminal handed back (Try again). */
  providerLogin(provider: string, method?: string, restart = false, context?: Record<string, unknown> | null) {
    return this.post<ActionTerminal>(`/providers/${encodeURIComponent(provider)}/login`, { ...context, ...(method ? { method } : {}), ...(restart ? { restart } : {}) });
  }

  /* The CLIs a new supervisor session in `repo` can run on, in preference order (engine: GET /providers/usable). */
  usableProviders(repo: string) {
    return this.get<{ usable: string[]; default: string | null }>("/providers/usable", { repo });
  }

  /* The models a new session's lead can run on in brindle's own loop, New session's "In brindle"
     group (engine: GET /providers/native-leads). Started with provider "native" and the row's model. */
  nativeLeads(repo: string) {
    return this.get<{ leads: NativeLead[]; default: string | null }>("/providers/native-leads", { repo });
  }

  /* Each provider CLI as brindle detects it: where it is, its version, whether it's signed in. */
  providersInstalled() {
    return this.get<ProviderInstalled[]>("/providers/installed");
  }

  /* Runs the maker's official installer as-is, into its normal location, a
     job (provider.install): job.progress carries each `line` it prints,
     job.done the CLI as detected afterwards, job.failed with why. One per
     provider: a second press gets the running job back. */
  installProvider(provider: string) {
    return this.post<Job>(`/providers/${encodeURIComponent(provider)}/install`, {});
  }

  /* Takes the provider out of brindle: it stops using the CLI, which stays
     installed (brindle never uninstalls); answers the provider, now off. */
  removeProvider(provider: string) {
    return this.delete<ProviderInstalled>(`/providers/${encodeURIComponent(provider)}`, {});
  }

  /* Signs brindle's own copy of Claude Code or Codex out (`claude auth logout`,
     `codex logout`); the person's own CLI login stays. Answers the provider, not signed in. */
  signOutProvider(provider: string) {
    return this.post<ProviderInstalled>(`/providers/${encodeURIComponent(provider)}/logout`, {});
  }

  /* How the provider connects (brindle.connections): its own sign-in, an API
     key or the person's cloud, and for a cloud its settings and login. */
  providerConnection(provider: string, repo?: string) {
    return this.get<ProviderConnection>(`/providers/${encodeURIComponent(provider)}/connection`, { repo });
  }

  /* Saves how the provider connects: `method` auto | sign_in | api_key | cloud,
     and for cloud the route (`cloud`) and its non-secret `settings`. 403 when
     the org decides instead, with why. */
  setProviderConnection(provider: string, choice: { method: string; cloud?: string; settings?: Record<string, string>; repo?: string }) {
    return this.put<ProviderConnection>(`/providers/${encodeURIComponent(provider)}/connection`, choice);
  }

  /* Signs Codex's ChatGPT login out so its API key is used (ready.action
     "sign_out"), a job like cloudSignIn: job.done's result is the connection after. */
  codexSignOut() {
    return this.post<Job>("/providers/codex/sign-out", {});
  }

  /* What this machine's cloud CLIs are set up with: AWS profiles, gcloud, the Azure tenant, usual regions. */
  cloudOptions() {
    return this.get<CloudOptionsDTO>("/cloud/options");
  }

  /* The cloud sign-in (or its renewal) for the provider's saved route, a job
     (provider.cloud_sign_in): the CLI's lines as job.progress, job.done's
     result {result: "signed in" | "failed" | "waiting" | "manual"}. */
  cloudSignIn(provider: string) {
    return this.post<Job>(`/providers/${encodeURIComponent(provider)}/cloud-sign-in`, {});
  }

  /* Runs `path`, one of the copies found, and turns the provider back on
     (an off one comes back without running any installer); answers the provider. */
  pickProviderInstall(provider: string, path: string) {
    return this.post<ProviderInstalled>(`/providers/${encodeURIComponent(provider)}/use-mine`, { path });
  }

  /* One line the person typed or pasted (a sign-in's code, a choice), typed
     into a running action terminal, then Enter unless `submit` is false. */
  terminalInput(terminal: string, text: string, submit = true) {
    return this.post<TerminalInputSent>(`/terminals/${encodeURIComponent(terminal)}/input`, submit ? { text } : { text, submit });
  }

  /* The person's own login shell ($SHELL -l) in `cwd`, a repo's root or one
     of brindle's worktrees of it (routes_actions.shell_terminal): a new
     terminal of the daemon's each call, attached to as any action's. */
  openShell(cwd: string) {
    return this.post<ActionTerminal>("/terminals/shell", { cwd });
  }

  /* Ends a terminal's command and its window (a shell's, an action's). */
  closeTerminal(terminal: string) {
    return this.delete<TerminalClosed>(`/terminals/${encodeURIComponent(terminal)}`, {});
  }

  /* Stores a key as `brindle keys set NAME` does (PUT /keys/{name}): write-only,
     the answer carries the last four characters and never the value. */
  putKey(name: string, value: string, repo?: string) {
    return this.put<KeyStored>(`/keys/${encodeURIComponent(name)}`, repo ? { value, repo } : { value });
  }

  /* `brindle keys unset NAME` (DELETE /keys/{name}). */
  deleteKey(name: string) {
    return this.delete<{ name: string; set: false }>(`/keys/${encodeURIComponent(name)}`, {});
  }

  /* Re-checks the stored key with its provider (POST /keys/{name}/test). */
  testKey(name: string) {
    return this.post<KeyTested>(`/keys/${encodeURIComponent(name)}/test`);
  }

  /* Stores the daemon's own environment value of `name` (POST /keys/{name}/import). */
  importKey(name: string, repo?: string) {
    return this.post<KeyStored>(`/keys/${encodeURIComponent(name)}/import`, repo ? { repo } : {});
  }

  /* `brindle keys set NAME` in a terminal of the daemon's: the value is typed
     there, hidden; the app never sees it. */
  setKey(name: string, repo?: string) {
    return this.post<ActionTerminal>(`/keys/${encodeURIComponent(name)}/set`, repo ? { repo } : {});
  }

  /* `uv tool upgrade brindle` on the engine itself, a job
     (routes_actions.upgrade_engine): job.progress while it runs, then
     job.done, or job.failed with uv's last lines in the error's `tail`. The
     engine exits after a success, and the shell starts the new one on the
     next request. A press while one runs gets that job back. */
  upgradeEngine() {
    return this.post<Job>("/engine/upgrade", {});
  }

  /* What `brindle permissions install-codex-hook --yes` does, on the engine,
     in the background (routes_actions.setup_codex_hook: the inbox's
     "codex_hook_trust" setup item): Codex trusts brindle's permission hook
     again. A job; job.done ends it, or job.failed with why. A press while
     one runs gets that job back. */
  setupCodexHook() {
    return this.post<Job>("/setup/codex-hook", {});
  }

  cost(repo?: string, days?: number) {
    return this.get<Cost>("/cost", { repo, days });
  }

  /* Each provider's subscription windows as its own CLI reports them, and the near ones. */
  usage(fresh = true, claudeScope?: string | null) {
    return this.get<Usage>("/usage", fresh ? { fresh: 1, claude_scope: claudeScope === null ? "none" : claudeScope } : { scope_only: 1 });
  }

  codexAccountUsage(scope: string) {
    return this.get<Usage>("/usage", { codex_account_scope: scope });
  }

  /* The URL of WS /v1/events. The token is never in it: the stream sends it
     as its first frame (see events.ts). */
  eventsUrl(since: number, repo?: string, follow?: { agent: string; since: number }): string {
    /* `follow`: also native agent `agent`'s transcript events after seq `since` (agent_events). */
    const url = new URL(this.url("/events", { since, repo, agent: follow?.agent, agent_since: follow?.since }));
    url.protocol = url.protocol === "https:" ? "wss:" : "ws:";
    return url.toString();
  }

  private url(path: string, query: Query = {}): string {
    const params = new URLSearchParams();
    for (const [k, v] of Object.entries(query)) {
      if (v !== undefined && v !== null && v !== "") params.set(k, String(v));
    }
    const qs = params.toString();
    return `${this.baseUrl}/v1${path}${qs ? `?${qs}` : ""}`;
  }

  private workspacePath(id: string): string {
    return `/workspaces/${encodeURIComponent(id)}`;
  }

  private sessionPath(root: string): string {
    return `/sessions/${encodeURIComponent(root)}`;
  }

  private delete<T>(path: string, body: unknown, query?: Query): Promise<T> {
    return this.request<T>(this.url(path, query), {
      method: "DELETE",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body),
    });
  }

  private get<T>(path: string, query?: Query): Promise<T> {
    return this.request<T>(this.url(path, query), {});
  }

  /* All decisions that can remove an Inbox card invalidate older reads,
     including refusals that say the request has already moved on. */
  private postInbox<T>(path: string, body: unknown): Promise<T> {
    return this.post<T>(path, body).finally(() => {
      this.inboxAcknowledgements++;
    });
  }

  private post<T>(path: string, body: unknown = {}, query?: Query): Promise<T> {
    return this.request<T>(this.url(path, query), {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body),
    });
  }

  private put<T>(path: string, body: unknown, query?: Query, switchStore?: string): Promise<T> {
    return this.request<T>(this.url(path, query), {
      method: "PUT",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body),
    }, switchStore);
  }

  private patch<T>(path: string, body: unknown, query?: Query): Promise<T> {
    return this.request<T>(this.url(path, query), {
      method: "PATCH",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body),
    });
  }

  private async request<T>(url: string, init: RequestInit, switchStore?: string): Promise<T> {
    const routed = mediaServerUrl(url, switchStore);
    // Store-bound actions can also come from an editor continuation or a browser callback.
    if ((init.method ?? "GET") !== "GET" && routed !== url && !switchStore && mediaStoreChanging(this)) {
      throw new DaemonError("media_store_changing", "Encore is changing stores.", 409);
    }
    const label = libraryReadLabel(url, init.method);
    const started = label ? performance.now() : 0;
    let response: Response;
    try {
      response = await this.fetchImpl(routed, {
        ...init,
        headers: { ...init.headers, Authorization: `Bearer ${this.token}`, Accept: "application/json" },
      });
    } catch (e) {
      if (label) libraryTiming(label, started, performance.now() - started, 0, 0);
      if (e instanceof DaemonError) throw e;
      throw new DaemonError("unreachable", e instanceof Error ? e.message : String(e), 0);
    }
    const fetched = label ? performance.now() : 0;
    const body: unknown = await response.json().catch(() => undefined);
    if (label) libraryTiming(label, started, fetched - started, performance.now() - fetched, response.status);
    if (!response.ok) {
      const got = body as { error?: { code?: string; message?: string; lane?: string; holder?: unknown; workers?: unknown[]; take_over?: unknown; sign_in?: unknown; ownership?: unknown; refused_changes?: DaemonError["refusedChanges"];
        unconfirmed_changes?: DaemonError["unconfirmedChanges"] }; conflict?: SessionConflict; preflight?: PreflightDTO | PreflightItemDTO[]; reasons?: string[]; repo?: string } | undefined;
      if (got?.conflict) throw new DaemonError("conflict", got.conflict.message, response.status, got.conflict);
      const err = got?.error;
      if (response.status === 409 && err?.code === "media_store_changing" && (init.method ?? "GET") !== "GET" && routed !== url) { void recoverMediaStore(this, routed); }
      if (got?.preflight) {
        const preflight = preflightResult(got.preflight);
        const held = new DaemonError("preflight", err?.message ?? `${preflight.provider} needs setting up first`, response.status, undefined, preflight);
        if (typeof got.repo === "string") held.repo = got.repo;
        throw held;
      }
      const failure = new DaemonError(err?.code ?? "http", err?.message ?? response.statusText, response.status, undefined, undefined, Array.isArray(got?.reasons) ? got.reasons : undefined);
      if (Array.isArray(err?.refused_changes)) failure.refusedChanges = err.refused_changes;
      if (Array.isArray(err?.unconfirmed_changes)) failure.unconfirmedChanges = err.unconfirmed_changes;
      if (typeof err?.lane === "string") failure.lane = err.lane;
      const holder = err?.holder as { id?: unknown; name?: unknown } | null | undefined;
      if (holder && typeof holder.id === "string") failure.holder = { id: holder.id, name: typeof holder.name === "string" ? holder.name : null };
      if (Array.isArray(err?.workers)) failure.workers = err.workers.filter((w): w is string => typeof w === "string");
      if (typeof err?.take_over === "string") failure.takeOver = err.take_over;
      if (err?.sign_in === true || err?.code === "signed_out") failure.signIn = true;
      if (err?.ownership && typeof err.ownership === "object") failure.ownership = err.ownership as PlanOwnershipDTO;
      const conversation = (err as { conversation?: unknown } | undefined)?.conversation;
      if (conversation && typeof conversation === "object") failure.conversation = conversation as Record<string, unknown>;
      const suggest = (err as { suggest?: unknown } | undefined)?.suggest;   // s3: a taken tag's free one
      if (typeof suggest === "string") failure.suggest = suggest;
      throw failure;
    }
    const route = new URL(url).pathname;
    if (route === "/v1/meta") startupStep("meta");
    if (route === "/v1/snapshot") startupStep("snapshot");
    return body as T;
  }
}
