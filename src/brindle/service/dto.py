"""JSON shapes for the desktop app. Each model is built from what
``view.snapshot`` / ``view.agent_entry`` or a db row already holds, so the
field names are the engine's own and the drift test keeps them in step."""

from __future__ import annotations

from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, StrictBool, StrictInt, model_serializer

from brindle.db import Agent, Autopilot, Milestone
from brindle.profiles import Profile
from brindle.quota import Forecast
from brindle.routing_rules import RoutingRule


class _DTO(BaseModel):
    # Extra keys from the engine are ignored, never sent on.
    model_config = ConfigDict(extra="ignore", frozen=True)

    def to_json(self) -> dict[str, Any]:
        return self.model_dump(mode="json")


class RepoDTO(_DTO):
    """A repo brindle has worked in. ``demo``: brindle's practice repo (under the
    demo folder), which the app does not offer as a project to start in.
    ``last_used``: when brindle last worked there (epoch seconds), for the
    pickers' recent-first order; the list itself keeps first-opened order."""

    repo_root: str
    name: str
    demo: bool = False
    last_used: float | None = None


class OrgIdentityDTO(_DTO):
    sub: str
    org_id: str
    role: str | None
    policy_role: str | None


class OrgRoleDTO(_DTO):
    name: str
    builtin: bool
    permissions: list[str]
    holders: list[str] = []
    okta_group: str | None = None
    team_weight: float = 1


class OrgMemberDTO(_DTO):
    sub: str
    email: str
    role: str
    policy_role: str | None = None


class OrgControlDTO(_DTO):
    """team_policy.OrgControl: Block (deny) or Ask for one grouping
    (permission_grants.ORG_GROUPINGS) or one pattern ("<kind> <match_type> <match>")."""
    model_config = ConfigDict(extra="forbid", frozen=True)
    decision: Literal["deny", "ask"]
    reason: Annotated[str, Field(max_length=300)] = ""
    group: str | None = None
    rule: str | None = None


class OrgGrantPolicyDTO(_DTO):
    """Account GrantPolicy (account-api 8fd09374); a complete replacement block."""
    model_config = ConfigDict(extra="forbid", frozen=True)
    allow: StrictBool
    kinds: list[Literal["read", "write", "edit", "bash", "fetch", "mcp", "other"]]
    overridable: list[Literal["git-push", "env"]]
    max_minutes: Annotated[StrictInt, Field(ge=1, le=1440)]
    max_uses: Annotated[StrictInt, Field(ge=1, le=1000)]
    deny: list[str] = []
    allow_persistent: StrictBool = False
    lifetimes: list[Literal["session", "time", "forever"]] = ["session", "time"]
    scopes: list[Literal["branch", "remote", "repo", "all"]] = ["branch"]
    controls: list[OrgControlDTO] = []
    org_name: Annotated[str, Field(max_length=100)] = ""


class OrgApprovalPolicyDTO(_DTO):
    version: int
    permission_grants: OrgGrantPolicyDTO | None
    roles: dict[str, OrgGrantPolicyDTO | None]


class OrgPermissionsDTO(_DTO):
    identity: OrgIdentityDTO
    roles: list[OrgRoleDTO]
    members: list[OrgMemberDTO]
    inventory_error: str | None = None
    policy: OrgApprovalPolicyDTO
    can_edit_policy: bool
    policy_readonly_reason: str | None


class OrgAssignmentRequestDTO(_DTO):
    model_config = ConfigDict(extra="forbid", frozen=True)
    org_id: str
    actor_sub: str
    sub: Annotated[str, Field(min_length=1, max_length=128)]
    role: Annotated[str, Field(pattern=r"^[a-z][a-z0-9_-]{0,31}$")]


class OrgAssignmentDTO(_DTO):
    org_id: str
    sub: str
    role: str


class OrgPolicyRequestDTO(_DTO):
    model_config = ConfigDict(extra="forbid", frozen=True)
    org_id: str
    actor_sub: str
    if_version: Annotated[StrictInt, Field(ge=0)]
    role: str | None
    permission_grants: OrgGrantPolicyDTO | None


class NativeSubagentDTO(_DTO):
    id: str
    agent_type: str
    started_at: float
    ended_at: float | None = None


# Chat contracts: send owns request/result, attach owns bytes, queue owns entries.
class ChatAttachmentDTO(_DTO):
    name: str
    data_base64: str


class ChatMessageDTO(_DTO):
    """Full user text (typed text then expanded paste chips) and attachment bytes."""

    text: str
    attachments: list[ChatAttachmentDTO] = []


class ChatResultDTO(_DTO):
    status: Literal["delivered", "queued"]
    message_id: str | None = None


class QueuedChatMessageDTO(_DTO):
    """Snapshot display data; attachment contents remain in the daemon queue."""

    id: str
    text: str
    attachments: list[str] = []


class AgentDTO(_DTO):
    id: str
    profile: str
    provider: str
    provider_switch_done: bool | None = None
    conversation: str | None = None
    surface: Literal["native", "terminal"]
    accepts_files: bool = False
    status: str
    # Set while a "waiting" agent's permission request is still brindle's or its supervisor's to
    # decide (permission_routing.being_decided): it doesn't need the person yet.
    deciding: bool | None = None
    mode: str
    dismissed_at: float | None = None
    # Set (instead of the rest) when another identity holds the session.
    locked: str | None = None
    tokens: str | None = None
    # A drawn (native surface) agent's header (view._native_meter): where its requests go ("Bedrock
    # us-east-1"), whether that is this machine, its tokens so far, and an estimate of what they cost at
    # the route's list price (absent when the price isn't known or nothing is billed) with the rates' date.
    route: str | None = None
    local: bool | None = None
    tokens_total: int | None = None
    cost_usd: float | None = None
    cost_as_of: str | None = None
    # The model its transcript last ran on (the usage meter names it); absent until it has run.
    model: str | None = None
    # The job size its task was routed as (light, medium, heavy, advanced); absent for a supervisor or reviewer.
    weight: str | None = None
    # Its model as a person reads it (brindle.model_names): "Claude Opus", or the provider's family before it has run.
    model_display: str | None = None
    # Its profile's role (profiles.base_role): developer, reviewer, supervisor, helper or a custom role; absent when the profile is gone.
    role: str | None = None
    # Title of the milestone current when the worker was assigned; absent for a supervisor or when none.
    milestone: str | None = None
    unread: int | None = None
    hooks_off: str | None = None
    # "launch: <why>" for a session whose CLI couldn't be started, after its start had answered.
    failed_why: str | None = None
    parent_id: str | None = None
    status_since: float | None = None
    pending: int | None = None
    reported: bool | None = None
    window: str | None = None
    tmux_server: str | None = None
    headless: bool | None = None
    subagents: list[NativeSubagentDTO] = []
    chat_queue: list[QueuedChatMessageDTO] = []


class WorkspaceDTO(_DTO):
    id: str
    name: str
    branch: str
    base_branch: str | None = None
    path: str
    ahead: int | None = None
    behind: int | None = None
    dirty: int | None = None
    agents: list[AgentDTO] = []
    review: str | None = None
    review_state: str | None = None
    autopilot: bool = False
    asking: str | None = None
    # Only on GET /v1/sessions/{root}/view?tokens=1 (history.session_tokens).
    session_tokens: int | None = None


class QuotaWaitDTO(_DTO):
    """A session at its provider's limit that no other provider can take."""
    reset: float                 # when the limit lifts (epoch seconds); 0: not known
    stays: bool = False          # it works on an accepted request, so it stays on its provider


class SessionDTO(_DTO):
    id: str
    workspace_id: str
    profile: str
    status: str
    mode: str
    created_at: float
    status_since: float | None = None
    goal: str | None = None
    request: str | None = None   # full startup prompt, before the goal is derived
    name: str | None = None      # the person's name for the session; shown instead of the goal
    quota_wait: QuotaWaitDTO | None = None   # a live session's, in the session list only

    @classmethod
    def from_agent(cls, a: Agent, goal: str | None = None, quota_wait: dict | None = None) -> SessionDTO:
        return cls(id=a.id, workspace_id=a.workspace_id, profile=a.profile, status=a.status,
                   mode=a.mode, created_at=a.created_at, status_since=a.status_since, goal=goal,
                   name=a.name, request=a.task, quota_wait=quota_wait)


class PermissionChoiceDTO(_DTO):
    choice: str                  # allow_once | allow_always | deny
    label: str
    rule: str | None = None      # allow_always: the rule it writes, and whose


class PermissionDTO(_DTO):
    """A tool-permission request waiting on the person. ``via``: "hook"
    (brindle's hook holds the request: POST /inbox/{agent_id}/permission
    {request: request_id, digest, choice} answers it until ``hold_until``,
    refused for any request but the one shown, exactly as shown; choice
    "terminal" ends the hold so the CLI's own prompt asks instead) or
    "prompt" (it is at the CLI's own prompt: ``terminal`` says so, and the
    app's "Go to it", with the item's root_id and agent_id, is the way to
    answer it; no ``choices``)."""
    via: str
    request_id: str | None = None
    digest: str | None = None         # of the exact request and suggested rule shown
    hold_until: float | None = None   # when the hook stops holding it (epoch seconds)
    hold_note: str | None = None      # the same for the person: "waiting for you" while over an hour is left
    # Whether the CLI's own prompt shows in its terminal meanwhile too (None: not known).
    terminal_prompt_visible: bool | None = None
    terminal: str | None = None
    tool: str | None = None
    kind: str | None = None      # brindle.permissions.KINDS
    target: str | None = None    # the command, path or URL, complete
    wording: str | None = None   # the prompt as the provider words it
    choices: list[PermissionChoiceDTO] = []


class InboxActionDTO(_DTO):
    """A route the app can call to act on the item itself."""
    method: str
    path: str


class InboxChoiceDTO(_DTO):
    """One answer a card offers: posted to its ``action`` as ``{"choice": id}``."""
    id: str
    label: str


class PlanOfferMilestoneDTO(_DTO):
    title: str
    verified: bool


class PlanOfferDTO(_DTO):
    """Current session context for deciding whether to plan the goal first."""
    session_name: str
    goal: str
    detail: str | None = None
    milestones: list[PlanOfferMilestoneDTO]
    workers: int
    repos: int
    reasons: list[str]


class PersonDTO(_DTO):
    """A teammate: the Library's account id, and their profile name (None when they set none)."""
    sub: str
    name: str | None = None


class SignoffDTO(_DTO):
    """A design's sign-off progress, as of its newest sign-off: ``signed`` of
    ``required`` required reviewers on revision ``rev``, and who is still to sign."""
    rev: int
    signed: int
    required: int
    waiting: list[PersonDTO] = []


class ChatSenderDTO(_DTO):
    """A chat Inbox row's sender (the server's ``from``; Team chat card c2)."""
    kind: str = "person"
    sub: str | None = None
    handle: str | None = None
    tag: str | None = None


class ChatInboxDTO(_DTO):
    """A chat Inbox row's own fields (docs/design/team-chat/spec.md 5.9): the server's chat Inbox item,
    its ``from`` as ``sender``. ``waiting``: an open question, work request or permission."""
    key: str
    org: str
    conv: str
    conv_name: str | None = None
    seq: int | None = None
    root: int | None = None
    thread_seq: int | None = None  # a thread's row: the reply it is about (``seq`` is the channel's)
    sender: ChatSenderDTO | None = None
    sender_kind: str | None = None
    count: int = 1
    waiting: bool = False
    request: str | None = None   # a work_request row's request
    request_role: Literal["assignee", "sender"] | None = None  # the person's side of it (an older server: None)
    via: str | None = None       # a work_request sent through @brindle: "brindle"
    offer: Literal["plan", "part"] | None = None
    session: str | None = None   # a permission row's session
    id: str | None = None        # a permission row's request id in that session's hold
    suggestion: str | None = None  # a rule_suggestion row's card


class MediaLaunchPostActionDTO(_DTO):
    revision: StrictInt | None = None


class MediaDraftDTO(_DTO):
    id: str
    platform: str
    text: str
    revision: int


class MediaStoryDTO(_DTO):
    id: str
    title: str
    drafts: list[MediaDraftDTO]


class MediaPostingChoicesDTO(_DTO):
    platform: str
    format: Literal["text", "image", "video", "thread", "link"]
    weekday: int
    hour: int
    length: int
    hashtagCount: int
    mentionCount: int
    tone: str | None


class MediaTopicSuggestionDTO(_DTO):
    id: str
    topicId: str
    title: str
    kind: Literal["trending", "evergreen"]
    reason: str
    choices: MediaPostingChoicesDTO
    score: float
    decision: Literal["accepted"] | None = None   # an accepted suggestion stays listed so it can be drafted


class MediaTopicsDTO(_DTO):
    suggestions: list[MediaTopicSuggestionDTO]


class MediaTopicDecisionDTO(_DTO):
    id: str
    decision: Literal["accepted", "dismissed"]


MediaSure = Literal["very sure", "fairly sure", "early sign", "too early to say"]


class MediaInsightWeekDTO(_DTO):
    start: str                  # its Monday
    ratio: float | None         # the week's typical views over usual; null with nothing measured
    posts: int


class MediaBestTimeDTO(_DTO):
    weekday: int                # Monday is 0
    hour: int
    ratio: float
    days: list[float | None]    # each weekday's typical ratio, Monday first
    nextWeekday: int | None
    sure: MediaSure
    posts: int


class MediaFindingDTO(_DTO):
    """A claim about the posts sharing one choice: how far from usual they land, and how sure that is."""
    feature: str                # format, topic_kind, weekday, length or hashtag_count
    bucket: str
    ratio: float | None
    otherBucket: str | None     # what it is compared with, when it is a comparison
    otherRatio: float | None
    sure: MediaSure
    posts: int


class MediaInsightPostDTO(_DTO):
    id: str
    title: str
    platform: str
    sentAt: str
    format: Literal["text", "image", "video", "thread", "link"]
    topicKind: str | None
    picture: str | None
    ratio: float | None
    likes: int | None
    replies: int | None
    usualLikes: float | None    # only for an idea on a network that reports no views
    url: str | None = None      # the live post, where the network gave its address


class MediaNetworkInsightDTO(_DTO):
    platform: str
    measure: Literal["reach", "likes"]
    posts: int
    line: list[float | None]    # the last four full weeks: views over usual, or likes a post
    finding: MediaFindingDTO | None
    best: MediaInsightPostDTO | None


class MediaInsightIdeaDTO(_DTO):
    """An accepted suggestion that went out. ``score`` is the result over usual, null until it can be judged."""
    post: MediaInsightPostDTO
    score: float | None


class MediaCustomerInsightsDTO(_DTO):
    through: str                # the last day covered
    weeks: list[MediaInsightWeekDTO]
    weeksAbove: int             # how many of the latest weeks in a row beat usual
    bestTime: MediaBestTimeDTO | None
    networks: list[MediaNetworkInsightDTO]
    ideas: list[MediaInsightIdeaDTO]
    ideasDidWell: int
    ideasJudged: int
    notes: list[MediaFindingDTO]


class MediaAnalyticsPostDTO(_DTO):
    """A live post in the range (``period`` "this") or the equal period before it ("before"). Null where a network
    reports no such measure, or none has been collected yet."""
    id: str
    platform: str
    title: str
    sentAt: str
    format: str
    period: str
    impressions: int | None
    likes: int | None
    reposts: int | None
    replies: int | None
    clicks: int | None
    url: str | None


class MediaAnalyticsTakeawayDTO(_DTO):
    """How two groups of this period's posts compare on reach. ``clear`` is false when the averages differ by less
    than the threshold; ``sure`` and ``smallerSide`` are null then."""
    dimension: str
    best: str
    worst: str
    bestValue: float
    worstValue: float
    gap: float
    smallerSide: int | None
    sure: str | None
    clear: bool


class MediaAnalyticsDTO(_DTO):
    start: str
    end: str
    priorStart: str
    priorEnd: str
    posts: list[MediaAnalyticsPostDTO]
    takeaways: list[MediaAnalyticsTakeawayDTO]


class MediaOfferExampleDTO(_DTO):
    handle: str
    text: str
    when: str
    tone: int | None = None   # which colouring of the faces the person wears


class MediaOfferDTO(_DTO):
    """An offer to stop asking about one kind of Media message: what was approved as written so far, what would go
    out by itself and what would still ask. Accepting it adds ``rule_name`` to the account's automation rules."""

    id: str
    title: str
    platform: str
    handle: str
    when: str
    examples: list[MediaOfferExampleDTO]
    more: int      # approved as written beyond the examples shown
    sends: list[str]
    asks: list[str]
    rule_group: str
    rule_name: str
    rule_applies: str


class WaitingApprovalDTO(_DTO):
    """What the person waits for on a specific version of a plan: an approval, or its author's revision."""

    plan: int | str
    version: int
    waiting_on: list[PersonDTO]
    approved_by: list[PersonDTO]
    asked_at: float | None = None  # epoch seconds, when the source knows
    holding_up: str | None = None  # what this approval blocks, when known
    # "revision": the person requested changes and waits for the author (waiting_on) to revise it.
    needs: Literal["approval", "revision"] = "approval"
    requested: str | None = None  # what the person asked to change, when known


class InboxRelatedTargetDTO(_DTO):
    """A local_plan opens the local plan reader by repo-local v_… id.
    A shared_plan opens by its Library document id.
    """

    kind: Literal["document", "local_plan", "shared_plan", "session"]
    id: int | str
    section: str | None = None
    repo: str | None = None
    revision: int | None = None


class InboxRelatedDTO(_DTO):
    kind: Literal["document", "plan", "session"]
    title: str
    snippet: str
    target: InboxRelatedTargetDTO


class InboxItemDTO(_DTO):
    kind: str
    reason: str
    created_at: int | None = None  # Unix seconds, when the daemon has a timestamp for the row
    chat: ChatInboxDTO | None = None   # a Team chat row (c2): kind chat_* or permission
    product: Literal["media"] | None = None
    media_stories: list[MediaStoryDTO] | None = None
    media_offer: MediaOfferDTO | None = None   # a media_offer item's offer
    # Which part of the Inbox the row belongs in: "needs_you" or "from_team".
    # Unrelated to ``section``, a document request's heading.
    inbox_group: str | None = None
    from_person: PersonDTO | None = None   # a teammate's row: who asked for the review, signed or commented
    to_person: PersonDTO | None = None     # a plan-ownership notice's owner now (None: unassigned)
    read: bool | None = None       # a team row's read state, kept per person in the Library
    item_key: str | None = None    # a team row's key: POST /v1/inbox/read marks it read
    thread_id: int | None = None   # a shared-doc comment's thread in the design
    excerpt: str | None = None     # a shared-doc comment's newest words
    related: list[InboxRelatedDTO] | None = Field(default=None, exclude_if=lambda value: value is None)
    signoff: SignoffDTO | None = None
    waiting_approval: WaitingApprovalDTO | None = Field(default=None, exclude_if=lambda value: value is None)
    set_aside: bool | None = Field(default=None, exclude_if=lambda value: value is None)
    set_aside_at: str | None = Field(default=None, exclude_if=lambda value: value is None)
    set_aside_until: str | None = Field(default=None, exclude_if=lambda value: value is None)
    set_aside_note: str | None = Field(default=None, exclude_if=lambda value: value is None)
    access_role: Literal["comment", "edit"] | None = None
    share_role: Literal["view", "comment", "edit", "reviewer"] | None = None
    decision_count: int | None = None  # the requested plan's decisions, when known
    from_name: str | None = None       # an org notice's sender, when supplied
    file_count: int | None = None      # files changed against the session's PR base
    checks_state: Literal["passed", "failed", "running"] | None = None
    # An org notice belongs to no agent or workspace.
    agent_id: str | None = None
    workspace_id: str | None = None
    root_id: str | None = None     # the agent's session: with agent_id, where the app links to
    session_title: str | None = Field(default=None, exclude_if=lambda value: value is None)
    session_repo: str | None = Field(default=None, exclude_if=lambda value: value is None)
    session_goal: str | None = Field(default=None, exclude_if=lambda value: value is None)
    worker_name: str | None = Field(default=None, exclude_if=lambda value: value is None)
    worker_task: str | None = Field(default=None, exclude_if=lambda value: value is None)
    detail: str | None = None
    notice_id: str | None = None   # an org notice's: POST /inbox/{notice_id}/read
    request_id: str | None = None  # a doc request's id, or a recurring notification's source occurrence
    doc: int | str | None = None   # integer kb_docs id or opaque analysis-doc library id
    section: str | None = None     # a document request's heading in ``doc``
    # A part_ready's or part_moved's: the part of the plan ``doc`` it is about.
    part: str | None = Field(default=None, exclude_if=lambda value: value is None)
    fix: str | None = None        # a setup item's: what the app's fix button repairs (codex_hook_trust)
    preflight: PreflightItemDTO | None = None  # a worker's first-run consent, or a credentials card's repair
    permission: PermissionDTO | None = None
    action: InboxActionDTO | None = None
    choices: list[InboxChoiceDTO] | None = None   # a handover card's answers, each posted to ``action``
    visual_id: str | None = None   # a visual's open question: GET /v1/sessions/{root_id}/visuals
    visual_kind: Literal["plan", "visual"] | None = None
    visual_rev: int | None = None  # a "visual" item's: the revision whose read or answer clears this card
    visual_has_choice: bool | None = Field(default=None, exclude_if=lambda value: value is None)
    held_tasks: int | None = Field(default=None, exclude_if=lambda value: value is None)
    # A provider switch's: when the limited provider resets (Unix seconds; none: unknown).
    limited_until: float | None = Field(default=None, exclude_if=lambda value: value is None)
    plan_writing: bool | None = None    # an empty plan draft awaiting its first proposal
    # A plan_approved item's: the version ``from_person`` approved. A plan_compare's: the version
    # compared; a plan_compared's: that one, or the as-built version made from it.
    plan_version: int | None = None
    plan_offer: PlanOfferDTO | None = None
    url: str | None = None         # a pr_opened or github_review item's: the open PR on GitHub
    # A github_review item's: the pull request's repository, "owner/name".
    repository: str | None = Field(default=None, exclude_if=lambda value: value is None)
    pr_head_sha: str | None = None  # a pr_failed item's: the head on GitHub
    # a plan_ship_ready item's ("Ready to ship?"): the plan, its Library doc (None: never shared),
    # its split cards merged of the total, and the titles of the ones not done
    plan_id: str | None = None
    doc_id: str | None = None
    title: str | None = None   # also what a pr_failed, review, merge_failed or job_incident card is about
    merged: int | None = None
    total: int | None = None
    not_done: list[str] | None = None


class VisualOptionDTO(_DTO):
    id: str
    label: str
    detail: str | None = None


class VisualAnswerDTO(_DTO):
    option: str | None
    note: str | None = None
    at: float
    attachments: list[str] = []
    picks: dict[str, str] | None = None


class VisualChoiceDTO(_DTO):
    id: str
    question: str
    options: list[VisualOptionDTO]


class VisualDTO(_DTO):
    """A visual in a session (brindle.visuals). ``rev``: its current revision,
    served at /v1/visuals/{id}/r/{rev}; an answer names the revision it read.
    ``unread``: a revision the person hasn't opened yet. ``holding``: the queued
    tasks a plan holds (0 for any other row, and once the plan is decided)."""

    id: str
    session: str
    answer_agent_id: str
    accepts_files: bool
    title: str
    by: str
    kind: Literal["visual", "plan"]
    rev: int
    question: str | None = None
    options: list[VisualOptionDTO] | None = None
    choices: list[VisualChoiceDTO] | None = None
    inline_html: str | None = None
    answer: VisualAnswerDTO | None = None
    answered_in_chat: bool = False
    kept: bool
    unread: bool
    created_at: float
    holding: int = 0
    repo: str | None = None    # the repo it was published in: whose export policy applies


class PlanSectionDTO(_DTO):
    """One section of a plan's revision: what a comment anchors to.
    ``kind``: markdown, or a diagram (``markdown`` then holds its mermaid or
    SVG source, and ``caption`` its figure caption)."""

    id: str
    title: str
    kind: Literal["markdown", "mermaid", "svg"] = "markdown"
    markdown: str
    caption: str | None = None


class PlanOptionDTO(VisualOptionDTO):
    """One alternative of a plan's decision, as its card shows it: trade-offs
    as + (``pros``) and − (``cons``) lines, and the files it ``touches``."""

    pros: list[str] = []
    cons: list[str] = []
    touches: list[str] = []


class PlanAnswerDTO(_DTO):
    """An own answer on a decision (brindle.plan_answers): a row someone typed
    under the options, picked like one. ``locked`` once someone other than
    its author picked it: from then on it stays as written."""

    id: str
    text: str
    author: str
    at: float = 0.0
    locked: bool = False


class PlanDecisionDTO(_DTO):
    """A decision that shapes the plan: its alternatives and the supervisor's pick."""

    id: str
    title: str
    options: list[PlanOptionDTO]
    mine: str | None = None
    challenge: str | None = None
    # The section whose end shows this decision's card; older plans have none.
    section: str = "open-questions"
    # Who voted for which option ({option: [voter]}), and the person's own
    # confirmed pick, which their verdict starts from.
    votes: dict[str, list[str]] = {}
    confirmed: str | None = None
    # Own answers, oldest first; a vote or pick may name one by its id.
    answers: list[PlanAnswerDTO] = []


class PlanWorkerDTO(_DTO):
    """One worker of the proposed split: the files it expects to change and
    the one test that proves its task done."""

    id: str
    title: str
    after: list[str] = []
    files: list[str] = []
    test: str | None = None
    task_id: str | None = None
    agent_id: str | None = None
    state: Literal["queued", "working", "in review", "merged", "cancelled"] = "queued"
    test_state: Literal["not run", "failing", "passing"] = "not run"
    # A plan several people build (brindle.plan_parts): who took this part, and whether this
    # machine's account did. Absent for a plan one person builds; ``held`` false with no ``holder``: free.
    holder: PlanPersonDTO | None = Field(default=None, exclude_if=lambda value: value is None)
    held: bool | None = Field(default=None, exclude_if=lambda value: value is None)


class PlanAlongsideDTO(_DTO):
    """A task the supervisor assigned outside an open plan (assign's
    outside_plan): it ran at once instead of waiting on the plan. ``reason``:
    the supervisor's. ``can_stop``: Stop still has something to cancel or remove."""

    task_id: str
    title: str
    state: Literal["queued", "working", "in review", "merged", "cancelled"]
    reason: str
    can_stop: bool


class PlanCommentDTO(_DTO):
    section: str
    text: str


class PlanVerdictDTO(_DTO):
    approved: bool
    picks: dict[str, str] = {}
    comments: list[PlanCommentDTO] = []
    note: str | None = None
    at: float
    rev: int
    attachments: list[str] = []
    # {decision: text} for picks that named an own answer.
    answers: dict[str, str] = {}


class PlanPointDTO(_DTO):
    """A spot in a diagram's drawing, in its viewBox units."""

    x: float
    y: float


class PlanAnchorDTO(_DTO):
    """Where a thread is anchored (brindle.plan_docs): a text range of a
    section (``text``: ``quote`` between ``start`` and ``end``), a diagram
    section (optionally one ``node`` of it, or a ``point`` in its drawing),
    a decision (optionally one option) or a whole section, the ask, the
    lede or the split. ``state``: where it is in the current revision:
    ``current``, ``moved`` (found elsewhere) or ``detached`` (gone). A diagram
    pin is kept when the diagram changes: ``removed`` says its node is no
    longer in the diagram, ``changed`` that a point's drawing was edited."""

    kind: Literal["text", "diagram", "decision", "section"]
    section: str | None = None
    start: int | None = None
    end: int | None = None
    quote: str | None = None
    decision: str | None = None
    option: str | None = None
    node: str | None = None
    point: PlanPointDTO | None = None
    removed: bool = False
    changed: bool = False
    state: Literal["current", "moved", "detached"] = "current"


class PlanReplyDTO(_DTO):
    id: int
    author: str
    author_name: str | None = None
    text: str
    attachments: list[str] = []
    at: float
    sent: bool = False
    from_supervisor: bool = False
    # Asked of the supervisor (it said @brindle): sent at once, not with the next Send back.
    question: bool = False
    failed_question_id: int | None = None


class PlanThreadDTO(_DTO):
    """A comment thread, or a suggestion (``before`` becomes ``after`` when
    the author accepts it). ``sent``: a verdict carried it to the supervisor."""

    id: int
    kind: Literal["comment", "suggestion"]
    rev: int
    author: str
    author_name: str | None = None
    text: str
    anchor: PlanAnchorDTO
    before: str | None = None
    after: str | None = None
    attachments: list[str] = []
    status: Literal["open", "resolved", "accepted", "rejected"]
    resolved_by: str | None = None
    resolved_by_name: str | None = None
    resolved_at: float | None = None
    sent: bool = False
    at: float
    replies: list[PlanReplyDTO] = []
    question: bool = False


class PlanRevisionDTO(_DTO):
    """One revision of a plan: the supervisor's proposal, the person's edit
    or accepted suggestion, a teammate's text from the Library (``author``
    is teammate:<sub>), a new draft opened from a version (``draft``, the
    version's text unchanged), a teammate's approved plan this machine built
    from the Library board (``import``), or the plan updated to what the code
    does (``as_built``); ``changed``, the sections it changed."""

    rev: int
    author: str
    source: Literal["proposal", "edit", "suggestion", "restore", "draft", "import", "as_built"]
    changed: list[str] = []
    at: float
    title: str | None = None


class PlanRevisionDetailDTO(PlanRevisionDTO):
    """An earlier revision's content: GET /v1/plans/{id}/revisions/{n}."""

    lede: str
    sections: list[PlanSectionDTO]
    markdown: str
    decisions: list[PlanDecisionDTO]
    split: list[PlanWorkerDTO]
    ask: str | None = None


class PlanGateRowDTO(_DTO):
    """One row of a plan's build gate: a reviewer (``sub``) or an org review
    rule no one on the list meets (``name``). ``meets``: the rules this
    reviewer's sign-off also counts for. ``met_by``: who met a rule.
    ``changes_by``: the rule's signers who have since asked for changes.
    ``picked_after``: the Library revision a reviewer approved and then
    changed a decision pick on (the approval stands); None if they didn't."""

    sub: str | None = None
    name: str | None = None
    required: bool
    status: Literal["signed_off", "changes_requested", "waiting", "waived"]
    met_by: list[str] = []
    changes_by: list[str] = []
    meets: list[str] = []
    you: bool = False
    picked_after: int | None = None


class PlanPolicyWaiverDTO(_DTO):
    """An org admin's waiver of a review rule, for the revision on screen."""

    by: str
    at: float | None = None
    reason: str


class PlanPolicyStandInDTO(_DTO):
    """Someone an org admin named to sign for a review rule until ``until``."""

    stand_in: str
    until: float
    by: str | None = None
    at: float | None = None


class PlanPolicyOpenDTO(_DTO):
    """Someone a review rule counts who has read the doc, and when they last did."""

    sub: str
    at: float | None = None


class PlanGatePolicyDTO(_DTO):
    """An org review rule covering a shared plan, which nobody on the doc can
    remove. ``when``: paths, label or any; ``matched``: what in this revision
    set it off; ``needs_kind``: team, role or person; ``eligible``: how many
    people can meet it today; ``asked_at``: the last Ask again; ``opened_by``:
    who the rule counts has read the doc."""

    org_id: str
    policy: str
    name: str
    note: str | None = None
    when: str | None = None
    label: str | None = None
    paths: list[str] = []
    matched: list[str] = []
    needs_kind: str | None = None
    needs_name: str | None = None
    approvals: int
    eligible: int | None = None
    status: Literal["signed_off", "changes_requested", "waiting", "waived"]
    met_by: list[str] = []
    changes_by: list[str] = []
    waiver: PlanPolicyWaiverDTO | None = None
    stand_ins: list[PlanPolicyStandInDTO] = []
    asked_at: float | None = None
    opened_by: list[PlanPolicyOpenDTO] = []
    set_by: str | None = None
    set_at: float | None = None


class PlanUnconfirmedDTO(_DTO):
    """Why the Library couldn't confirm a shared plan's review when the person
    tried to approve it. ``approval_held``: their Approve applies by itself
    once it can; ``can_stop_sharing``: they may make it a personal doc instead;
    ``can_edit_reviewers``: they may change who reviews it (the Library refused
    the share, ``access_refused``, or the review can't be confirmed)."""

    reason: Literal["offline", "sign_in", "key_unavailable", "library_error", "other_account", "other_org",
                    "access_refused", "text_refused"]
    message: str
    approval_held: bool = False
    can_stop_sharing: bool = False
    can_edit_reviewers: bool = False


class HeldApprovalDTO(_DTO):
    rev: int
    waiting_on: list[str]


class PlanGateDTO(_DTO):
    """A shared plan's build gate (brindle.plans.gate). ``reason``: why it
    can't build now; ``signed`` of ``required`` sign-offs are in. ``policies``:
    every org review rule covering it, including those a listed reviewer meets.
    ``approval_refused``: why an Approve held for the Library wasn't applied.
    ``live``: the Library holds a live draft of it, so approvals go to its
    frozen versions; otherwise sign-offs on the head revision count.
    ``live_restore``: with a live draft, the Library also takes a restore of
    an earlier revision into it."""

    state: Literal["waiting", "changes_requested", "conflict", "refused", "ready", "closed"]
    reason: str | None = None
    required: int
    signed: int
    waiting_on: list[str] = []
    # Active explicit requests, by reader thread ID, including requests from optional reviewers.
    change_request_threads: list[int] = []
    reviewers: list[PlanGateRowDTO] = []
    policies: list[PlanGatePolicyDTO] = []
    unconfirmed: PlanUnconfirmedDTO | None = None
    approval_refused: str | None = None
    can_hold_approval: bool = False
    approval_held: HeldApprovalDTO | None = None
    live: bool = False
    live_restore: bool = False


class LibraryFolderDTO(_DTO):
    """A Library folder (GET /v1/library/folders): the server's, plus ``repo``,
    the repo it was made for as this machine recorded it (None: not known here)."""
    id: str
    name: str
    visibility: Literal["private", "shared"] = "private"
    repo: str | None = None
    created_at: float | None = None


class DesignTaskDTO(_DTO):
    """One task of a design's plan (GET /v1/analysis-docs/{id} ``tasks``), in
    its board state: queued, working, in review, merged or cancelled."""
    id: str
    title: str
    state: str


class PlanPersonDTO(_DTO):
    """A person on a shared plan's ownership block (brindle.plan_ownership): an account id
    and the name the Library knows them by."""
    id: str
    name: str | None = None


class PlanOwnerDTO(PlanPersonDTO):
    """The plan's owner. ``member``: still a member of the organization. ``since``: when
    they became the owner (server time, whole seconds)."""
    member: bool = True
    since: int | None = None


class PlanAssignedDTO(_DTO):
    """How the current owner got the plan, when it was by assignment."""
    by: PlanPersonDTO
    at: int


class PlanBuildDTO(_DTO):
    """The build claim. ``by`` is always the owner. ``merged`` / ``total`` / ``last_heard`` /
    ``session`` (the building supervisor's agent id) come from the progress the building
    machine published for this claim (``at``, whole seconds, echoed unchanged as its ``claim``)."""
    by: PlanPersonDTO
    at: int
    state: Literal["claimed", "building", "shipped"]
    rev: int
    merged: int = 0
    total: int = 0
    last_heard: int | None = None
    session: str | None = None


class PlanReleaseBranchDTO(_DTO):
    """Unfinished work a released build left on its machine's branch."""
    worker: str
    name: str
    pushed: bool


class PlanLastReleaseDTO(_DTO):
    """The last build given up: the split workers already merged (``done``) and the branches
    of unfinished ones, for the next builder. ``note`` is the releaser's own; ``reason`` is
    set only by an admin release (whose ``note`` is None)."""
    by: PlanPersonDTO
    at: int
    note: str | None = None
    done: list[str] = []
    branches: list[PlanReleaseBranchDTO] = []
    reason: str | None = None


class PlanOwnershipCanDTO(_DTO):
    """What this viewer may do to the plan now, worked out by the server from the same
    checks its routes enforce: the app shows these actions and holds no rules of its own."""
    take: bool = False
    assign: bool = False
    build: bool = False
    release: bool = False
    admin_release: bool = False
    move: list[Literal["approved", "shipped"]] = []   # the columns it may be moved to now, never its own

    @model_serializer(mode="wrap")
    def _as_sent(self, handler):
        out = handler(self)         # a Library without ``move`` answers none: the block goes on as it came
        if "move" not in self.model_fields_set:
            out.pop("move", None)
        return out


class PlanMovedDTO(_DTO):
    """A shared plan marked shipped by hand: who did it, and when (the server's seconds)."""
    stage: Literal["shipped"]
    by: PlanPersonDTO
    at: int


class PlanLastMoveDTO(_DTO):
    """A shared plan's last move by hand, to shipped or back (``stage``): who did it, and when
    (the server's seconds)."""
    stage: Literal["shipped", "approved"]
    by: PlanPersonDTO
    at: int


class PlanPartWaitDTO(_DTO):
    """An earlier part this one waits on, and who holds it."""
    id: str
    holder: PlanPersonDTO | None = None


class PlanPartCodeDTO(_DTO):
    """A part's code on the repository's own remote. ``merged``: the part is finished."""
    branch: str
    sha: str
    merged: bool = False


class PlanPartCanDTO(_DTO):
    """What this viewer may do to the part now, by the server's own checks."""
    take: bool = False
    put_back: bool = False
    offer: bool = False


class PlanPartDTO(_DTO):
    """One part of a shared plan: who took it (None: nobody), where it stands and its code."""
    id: str
    title: str
    after: list[str] = []
    holder: PlanPersonDTO | None = None
    since: int | None = None
    state: Literal["free", "queued", "working", "in review", "merged", "cancelled"] = "free"
    ready: bool = False
    waits_on: list[PlanPartWaitDTO] = []
    code: PlanPartCodeDTO | None = None
    can: PlanPartCanDTO = Field(default_factory=PlanPartCanDTO)


class PlanPartsCanDTO(_DTO):
    build: bool = False


class PlanPartsDTO(_DTO):
    """The parts of a shared plan's approved (or building) revision ``rev``. ``newer_rev``: a
    later approved revision than the one being built."""
    rev: int
    items: list[PlanPartDTO] = []
    ready_to_ship: bool = False
    newer_rev: int | None = None
    can: PlanPartsCanDTO = Field(default_factory=PlanPartsCanDTO)


class PlanOwnershipDTO(_DTO):
    """A shared plan's ownership block (the Library's design detail ``ownership``): its author,
    its owner (None: unassigned), the build claim and the last release. ``awaiting_owner_sync``:
    approved before ownership existed, and locked until its owner's upgraded app syncs it.
    ``parts``: None from a Library that doesn't offer them, or with nothing approved."""
    author: PlanPersonDTO
    owner: PlanOwnerDTO | None
    assigned: PlanAssignedDTO | None = None
    build: PlanBuildDTO | None = None
    last_release: PlanLastReleaseDTO | None = None
    awaiting_owner_sync: bool = False
    can: PlanOwnershipCanDTO
    moved: PlanMovedDTO | None = None
    last_move: PlanLastMoveDTO | None = None
    parts: PlanPartsDTO | None = None

    @model_serializer(mode="wrap")
    def _as_sent(self, handler):
        out = handler(self)         # as PlanOwnershipCanDTO's: absent stays absent, null stays null
        for field in ("moved", "last_move"):
            if field not in self.model_fields_set:
                out.pop(field, None)
        return out


class PlanShipReplyDTO(_DTO):
    """The answer to POST /v1/plans/{plan_id}/ship: the plan's phase after it (``shipped``,
    ``building`` or ``approved``) and, for a shared plan, its ownership block. ``plan_id``: the
    local copy, None when this machine has none."""
    plan_id: str | None
    phase: Literal["draft", "asking", "approved", "building", "paused", "shipped"]
    ownership: PlanOwnershipDTO | None = None


class PlanLinkReplyDTO(_DTO):
    """The answer to POST /v1/plans/{plan_id}/link: the plan now held by ``session``, at
    revision ``rev``, with the split workers already merged (``done``)."""
    plan_id: str
    rev: int
    done: list[str]
    session: str


class PlanOwnershipReplyDTO(_DTO):
    """The daemon's answer to a board action (take, assign, build, release, admin release):
    the plan's ownership block as the Library left it. A Build also names the local plan it
    imported and the session it started. A release or assign that stopped workers names those whose
    uncommitted edits it committed on their branch (``work_saved``) and those whose edits went to the
    trash because that commit couldn't be made (``work_trashed``), with the trash entry each one's
    went to where one was made (``work_trashed_entries``: ``{"worker", "entry"}``, the id
    ``brindle trash restore`` takes), and the paths of the stopped workers' worktrees it left in
    place because something was in them (``worktrees_left``)."""
    ownership: PlanOwnershipDTO
    client_id: str | None = None
    conv: str | None = None
    state: Literal["waiting", "sent"] | None = None
    plan_id: str | None = None
    session: str | None = None
    work_saved: list[str] = Field(default_factory=list)
    work_trashed: list[str] = Field(default_factory=list)
    work_trashed_entries: list[dict[str, str]] = Field(default_factory=list)
    worktrees_left: list[str] = Field(default_factory=list)

    def to_json(self) -> dict[str, Any]:
        # Only an offer of parts names its chat request (``client_id``, ``conv``, ``state``).
        return {k: v for k, v in super().to_json().items()
                if v is not None or k not in ("client_id", "conv", "state")}


class PlanDeliveryItemDTO(_DTO):
    client_id: str
    tail: str
    state: Literal["waiting", "waiting_on_text", "sending", "refused", "unconfirmed", "sent"]
    body: dict[str, Any]
    # Why it was refused or is unconfirmed. "firewall": the firewall in front of the Library
    # refused its content (HTML or SVG markup) before the Library read it.
    code: Literal["forbidden", "stale", "invalid", "firewall"] | None = None


class PlanPausedDTO(_DTO):
    """"Building paused" (plans.pause_notice): version ``version`` was building when a new
    draft (now ``draft_rev``; None once the next version is asked) opened, so the plan's
    queued work waits. ``ways_out``: build the next version (ask, approve, build), or discard
    the draft so ``version`` resumes."""

    version: int
    draft_rev: int | None
    ways_out: list[Literal["build_next", "discard_draft"]]


class PlanDraftReviewerDTO(_DTO):
    """A reviewer named on a shared plan's draft (plans.sharing): asked to sign off when the
    person asks for approval, not before."""

    sub: str
    required: bool


class PlanVersionSummaryDTO(_DTO):
    """One entry of a plan's version list (a plan's ``versions``), newest first. The
    open draft is the first entry, ``draft`` true with no ``version`` and ``state`` ``draft``.
    ``state``: every version but the latest reads ``archived``. ``latest``: the version that
    approves and builds. ``asked_by`` / ``approved_by``: the person or teammate:<sub>.
    ``as_built``: the earlier version updated to what the code does (brindle.plan_as_built),
    which is never built again; ``as_built_commit``, the commit it was checked against, and
    ``as_built_by``, the session that wrote it. ``approved_by`` and ``approved_at`` are who
    approved it as built, and when."""

    version: int | None = None
    rev: int
    state: Literal["draft", "asking", "approved", "building", "paused", "shipped", "archived"]
    draft: bool = False
    latest: bool = False
    asked_by: str | None = None
    asked_at: float | None = None
    approved_by: str | None = None
    approved_at: float | None = None
    built_at: float | None = None
    as_built: bool = False
    as_built_commit: str | None = None
    as_built_by: str | None = None


class PlanDifferenceDTO(_DTO):
    """One difference between a plan version and the code (brindle.plan_as_built). The plan's
    session writes ``kind``, ``plan_says``, ``code_does`` and ``refs`` (``src/a.py:12``); only the
    person writes ``choice`` and ``note``. ``section``: the plan section's id, None when the plan
    has nothing about it. ``state``: open (the person hasn't chosen), to_fix, accepted or fixed.
    ``choice`` on an open one: what they chose before a fix came back unfixed."""

    id: str
    section: str | None = None
    kind: Literal["missing", "different", "extra"]
    plan_says: str
    code_does: str
    refs: list[str] = []
    state: Literal["open", "to_fix", "accepted", "fixed"]
    choice: Literal["fix", "accept"] | None = None
    note: str | None = None


class PlanComparisonDTO(_DTO):
    """The latest version compared with the code (brindle.plan_as_built), and whose turn it is.
    ``state``: comparing (the session compares or re-checks), review (the person chooses),
    updating (the session writes the as-built text), proposed (that text, ``as_built_rev``,
    changes more than the person accepted, so it waits for them) or closed (a new draft ended it;
    Compare opens it again). ``turn`` names this screen: every action sends it back, and an older
    one is refused (``stale``). ``commit_sha``: the commit last checked, and ``as_built_by``, the
    session that wrote the text. ``session_stopped``: the turn is the session's (comparing,
    updating) and the plan's session isn't running."""

    version: int
    state: Literal["comparing", "review", "updating", "proposed", "closed"]
    turn: int
    asked_at: float
    reported_at: float | None = None
    commit_sha: str | None = None
    differences: list[PlanDifferenceDTO] = []
    as_built_rev: int | None = None
    as_built_by: str | None = None
    session_stopped: bool = False


class PlanVersionDTO(PlanVersionSummaryDTO):
    """A version as the reader shows it, read-only (GET /v1/plans/{id}/versions/{n}): the
    text frozen when it was asked for approval (``rev`` is that revision's number)."""

    plan_id: str
    lede: str
    sections: list[PlanSectionDTO]
    markdown: str
    decisions: list[PlanDecisionDTO]
    split: list[PlanWorkerDTO]
    ask: str | None = None
    title: str | None = None


class PlanDTO(_DTO):
    """A planning doc (brindle.plans): markdown brindle renders itself, split
    into its ``##`` sections. ``state``: open (the person hasn't decided),
    redirected (their comments went back; a new revision is coming) or
    approved. While open or redirected, the plan's own work queues (assigns
    linked to its split or to a goal milestone); ``alongside`` is the work
    the supervisor declared outside it, which runs at once."""

    id: str
    session: str
    title: str
    rev: int
    # taken: a shared plan's copy this person no longer owns (brindle.plan_ownership.TAKEN).
    state: Literal["open", "redirected", "approved", "writing", "superseded", "cancelled", "closed", "taken"]
    # The person's request as the supervisor restated it; a comment on it
    # names the section "ask".
    ask: str | None = None
    markdown: str
    lede: str
    sections: list[PlanSectionDTO]
    decisions: list[PlanDecisionDTO]
    outbox: list[PlanDeliveryItemDTO] = []
    split: list[PlanWorkerDTO]
    verdict: PlanVerdictDTO | None = None
    queued: int
    created_at: float
    # When the plan's text, revision or state last changed: of two replies, the later is the one to show.
    updated_at: float | None = None
    revisions: list[PlanRevisionDTO] = []
    threads: list[PlanThreadDTO] = []
    teammate_names: dict[str, str] = {}
    # The person may change the text now (direct edits, accepting suggestions): only while open.
    can_edit: bool = False
    # Its reference from Settings › Doc format's naming (DES-0042), shown beside the
    # title; null for a plan written without one (brindle.doc_templates).
    reference: str | None = None
    # Whether the plan is shared (brindle.pro.shared_docs), its draft included, which has no gate.
    shared: bool = False
    # A never-shared plan's saved copy in the Library, which may be shared or marked shipped there.
    library_doc: str | None = None
    # That copy's Library revision holding the plan's latest version; None when it isn't known to hold it.
    library_rev: int | None = None
    # A shared draft's reviewers, asked to sign off once the person asks for approval.
    draft_reviewers: list[PlanDraftReviewerDTO] = []
    # A shared plan's Library has a live draft, draft or not (the gate's ``live``, which a draft lacks).
    live: bool = False
    # ... and takes a restore of a whole revision into it (the gate's ``live_restore``).
    live_restore: bool = False
    # The build gate of a shared plan's version out for approval or decided; None on a draft.
    gate: PlanGateDTO | None = None
    # The Team plan it was shared under has ended: a personal doc, with no gate, until it comes back.
    team_ended: bool = False
    # Someone besides the person must approve (a required reviewer or an org rule): the reader
    # then keeps Ask for approval, Approve and Build as their own presses.
    needs_approvers: bool = False
    # "Running alongside this plan": tasks assigned outside it while it was open, oldest first.
    alongside: list[PlanAlongsideDTO] = []
    # Set while a new draft pauses the version that was building: the reader's banner.
    paused: PlanPausedDTO | None = None
    # Where the plan is (plans.phase): draft, or its latest version's state. ``version``: that
    # latest version (None before the first ask); ``versions``: all of them, newest first, the
    # open draft first (plan_docs._version_summaries). A version's text is read with GET .../versions/{n}.
    phase: Literal["draft", "asking", "approved", "building", "paused", "shipped"] = "draft"
    version: PlanVersionSummaryDTO | None = None
    versions: list[PlanVersionSummaryDTO] = []
    # The latest version compared with the code (brindle.plan_as_built); None before the first Compare.
    comparison: PlanComparisonDTO | None = None


class PlanVersionActionDTO(_DTO):
    """The reply to a version action (ask, approve, build, start or discard a draft):
    ``plan_id`` and ``rev`` (the plan's current revision after the action) name what it
    answers, so a reply that arrives after the reader moved on to another plan or revision
    can be discarded. ``version``: the version it acted on (for a start or discard, the one
    the draft follows; None on a plan with no version yet). ``phase``: the plan's phase now.
    ``plan``: the plan as it is now."""

    plan_id: str
    rev: int
    version: int | None = None
    phase: Literal["draft", "asking", "approved", "building", "paused", "shipped"]
    # approve: this call approved it; build: this call started the build (False: already building);
    # start: it opened the draft (False: one was open already).
    changed: bool = True
    # build: the earlier versions it archived. discard: the draft revisions kept as discarded history.
    archived: list[int] = []
    discarded: list[int] = []
    # start: the draft's revision, and whether it paused a building version. discard: it resumed one.
    draft_rev: int | None = None
    paused: bool = False
    resumed: bool = False
    # discard of a shared plan's draft: the Library (an older one) has no way to take its live draft
    # back, so the draft was discarded here only and stays open there for teammates.
    library_draft_kept: bool = False
    plan: PlanDTO


class ShareTeamDTO(_DTO):
    id: str
    name: str


class SharePersonDTO(_DTO):
    id: str
    display_name: str
    email: str
    teams: list[ShareTeamDTO]
    role: str
    on_plan: bool
    on_plan_role: Literal["author", "required", "optional", "editor", "suggester", "commenter"] | None = None


class SharePeopleDTO(_DTO):
    people: list[SharePersonDTO]


class ShareLinkSettingsDTO(_DTO):
    scope: Literal["org", "team"] | None = None
    team: str | None = None
    permission: Literal["view", "comment", "edit"] = "comment"


class DesignLinkScopeDTO(_DTO):
    kind: Literal["org", "team"]
    org_id: str
    team: str | None = None


class DesignLinkDTO(_DTO):
    url: str
    created_at: float | None = None
    access: Literal["anyone", "org", "off"]
    permission: Literal["view", "comment", "edit"] = "view"
    scope: DesignLinkScopeDTO | None = None


class DesignShareLinkDTO(_DTO):
    available: bool
    scoped: bool = False
    access: Literal["anyone", "org", "off"] | None = None
    reason: str | None = None
    link: DesignLinkDTO | None = None


class DesignAccessRequestDTO(_DTO):
    role: Literal["comment", "edit"]
    status: Literal["pending", "granted", "declined"]


class DesignSignOffDTO(_DTO):
    sub: str
    rev: int
    at: float
    optional: bool | None = None


class SharedDesignDTO(PlanDTO):
    """A design someone else shared, as the person reviewing it reads it
    (brindle.pro.shared_reader): ``id`` is its Library doc id and it has no
    plan on this machine. ``can_*``: what the Library lets this account do now.
    ``sign_off``: whether this account's sign-off is required or optional.
    ``author``: who wrote it, ``person`` if that is this account."""

    me: str
    author: str | None = None
    can_comment: bool = False
    can_suggest: bool = False
    can_sign_off: bool = False
    sign_off: Literal["required", "optional"] | None = None
    sign_offs: list[DesignSignOffDTO] = []
    signed_off: bool = False
    access_request: DesignAccessRequestDTO | None = None


class KeptVisualDTO(_DTO):
    """A kept visual: outlives its session. Its page: /v1/kept-visuals/{id}/html."""

    id: str
    title: str
    from_session_name: str
    repo: str
    answer: VisualAnswerDTO | None = None
    kept_at: float


class MilestoneDTO(_DTO):
    id: int
    position: int
    title: str
    status: str
    detail: str | None = None
    check_cmd: str | None = None
    profile: str | None = None
    repo: str | None = None
    checked_at: float | None = None
    output: str | None = None
    state: str | None = None       # passed | not_done | regressed | failed (couldn't run); None: never checked
    state_why: str | None = None
    label: str | None = None       # plain words for state: "not done yet", "regressed", "couldn't run: <why>"
    phase: str = "in_progress"     # done | in_review | in_progress (autopilot.milestone_phases)
    phase_name: str | None = None  # the goal's phase it is grouped under (goals.md `phase:`); None: no phases

    @classmethod
    def from_row(cls, m: Milestone, phase: str = "in_progress") -> MilestoneDTO:
        from brindle.autopilot import state_text

        return cls.model_validate({**vars(m), "label": state_text(m), "phase": phase})


class PrStateDTO(_DTO):
    """The sidebar's PR line (session_review.session_pr_state): state is
    ci | ready | failed | unknown; ``done`` of ``total`` checks have finished."""
    number: int
    state: str
    done: int = 0
    total: int = 0
    unpushed: int = 0
    failed_checks: list[str] = []


class GoalDTO(_DTO):
    root_id: str
    enabled: bool
    plan_offer: str | None = None   # id of brindle's open offer to plan this goal first
    goal: str | None = None
    summary: str | None = None
    detail: str | None = None
    state: str
    note: str | None = None
    progress: int
    usage_resets_at: float | None = None
    goal_phase: str = "in_progress"  # in_progress | in_review | ready_for_pr | pr_open | done (session_review.goal_phase)
    pr_url: str | None = None        # the session's PR, from pr_open on
    pr_state: PrStateDTO | None = None   # where its checks stand; None: no open PR
    drifting: bool = False
    # What runs now (autopilot.goal_activity): the active step's stage, working | checks | review |
    # merging (None: nothing runs), the session's commits, and seconds left when history allows.
    stage: str | None = None
    commits_last_hour: int = 0
    last_commit_at: float | None = None
    eta_seconds: float | None = None
    checking: bool = False           # milestone checks run now
    auditing: bool = False           # the completion audit runs now
    milestones: list[MilestoneDTO] = []

    @classmethod
    def from_autopilot(cls, ap: Autopilot, milestones: list[Milestone],
                       phases: dict[int, str] | None = None,
                       goal_phase: tuple[str, str | None] = ("in_progress", None),
                       activity: dict | None = None, pr_state: dict | None = None,
                       drifting: bool = False) -> GoalDTO:
        from brindle.autopilot import person_note
        from brindle.plans import open_offer_id

        phases = phases or {}
        return cls(**(activity or {}), root_id=ap.root_id, enabled=bool(ap.enabled),
                   plan_offer=open_offer_id(ap.plan_offer),
                   goal=ap.goal, summary=ap.summary, detail=ap.detail,
                   state=ap.state, note=person_note(ap), progress=ap.progress,
                   usage_resets_at=ap.usage_resets_at,
                   goal_phase=goal_phase[0], pr_url=goal_phase[1], pr_state=pr_state, drifting=drifting,
                   milestones=[MilestoneDTO.from_row(m, phases.get(m.id, "in_progress"))
                               for m in milestones])


class DecisionDTO(_DTO):
    id: str
    repo_key: str
    topic: str
    body: str
    rationale: str
    scope: list[str]
    status: str
    created_at: float
    author_session: str | None = None
    not_shared: str | None = None       # why it never reached the team's Library, when it should have

    @classmethod
    def from_row(cls, d: dict[str, Any]) -> DecisionDTO:
        return cls.model_validate(d)


class ProfileDTO(_DTO):
    name: str
    description: str
    provider: str
    model: str | None = None
    permission_mode: str | None = None
    effort: str | None = None
    headless: bool = False
    local: bool = False
    fallback: list[str] = []
    lint_errors: list[str] = []     # the profile's automatic check (`brindle profile lint`)
    lint_warnings: list[str] = []

    @classmethod
    def from_profile(cls, p: Profile, lint_errors: list[str] = (), lint_warnings: list[str] = ()) -> ProfileDTO:
        # env is left out: its values can be secrets.
        return cls(name=p.name, description=p.description, provider=p.provider, model=p.model,
                   permission_mode=p.permission_mode, effort=p.effort, headless=p.headless,
                   local=p.local, fallback=list(p.fallback),
                   lint_errors=list(lint_errors), lint_warnings=list(lint_warnings))


class DefinitionDTO(_DTO):
    """A personal agent's definition, as its Markdown file says it."""

    name: str
    description: str
    role: Literal["developer", "reviewer"]
    instructions: str
    model: str | None = None


class DefinitionReadDTO(_DTO):
    definition: DefinitionDTO
    version: str                   # a save names the version it read
    ignored: list[str] = []        # wording suggestions ignored before, by key
    rules: list[str] = []          # the file's own rule packs
    protected: str | None = None   # why it can't be changed here: show it read-only


class DefinitionRemovedDTO(_DTO):
    previous: str                  # a save restores the removed file by it


class DefinitionPreviewDTO(_DTO):
    draft: DefinitionDTO


class DefinitionMarkdownDTO(_DTO):
    markdown: str


class DefinitionSuggestionDTO(_DTO):
    field: Literal["description", "instructions"]
    category: str
    start: int                     # in code points
    sentence: str
    explanation: str
    replacement: str
    key: str


class DefinitionSuggestionsDTO(_DTO):
    suggestions: list[DefinitionSuggestionDTO]


class DefinitionResultDTO(_DTO):
    """What a save did. ``unchecked``: saved with no scanner to review it."""

    verdict: Literal["pass", "warn", "block", "unavailable", "unchecked"]
    saved: bool
    guidance: str | None = None
    record: int | None = None      # the audit record's sequence (Enterprise)
    version: str | None = None
    overridable: bool = False      # a warning the actor may accept
    previous: str | None = None    # the replaced file, which a save can restore
    asks_review_choice: bool = False  # nothing saved: the person hasn't said if Haiku may review it


class DefinitionAuditDTO(_DTO):
    seq: int
    event: dict[str, Any]


class RoutingSettingDTO(_DTO):
    values: list[str]
    source: str              # "default", "user", "repo" or "local"


class RoutingTierModelDTO(_DTO):
    """One of a tier's profiles in model terms, as the website names them:
    the model id the org's policy is checked against and the agent's name."""
    profile: str
    provider: str | None = None
    provider_name: str | None = None     # "Claude Code", "Codex", ...
    model: str | None = None
    allowed: bool = True
    skip_reason: str | None = None


class RoutingTierDTO(RoutingSettingDTO):
    models: list[RoutingTierModelDTO] = []


class RoutingProfileDTO(_DTO):
    name: str
    kind: Literal["model", "agent", "pinned"] = "pinned"
    description: str = ""
    rules: list[str] = []
    provider: str
    provider_name: str | None = None
    model: str | None = None
    # How the model is named to a person (brindle.model_names): "Claude Opus",
    # who made it, the tool that runs it, and the profile's effort.
    display: str | None = None
    maker: str | None = None
    tool: str | None = None
    effort: str | None = None
    builtin: bool = False    # one of brindle's own profiles; any other is the person's custom agent
    # The base of its extends chain (profiles.base_role): developer, reviewer, supervisor, helper or a custom role.
    role: str | None = None
    installed: bool
    signed_in: bool
    excluded: bool
    cost_tier: str           # "low", "medium", "high" or "unknown"
    allowed: bool = True     # whether the org's policy lets a worker run on it
    refusal: str | None = None
    skip_reason: str | None = None
    lint_errors: list[str] = []     # the profile's automatic check (`brindle profile lint`)
    lint_warnings: list[str] = []


class RoutingModelOrderDTO(_DTO):
    """The configured model order and its current learning state."""
    model: str | None = None
    fallbacks: list[str] = []
    locked: bool = False
    learned: str | None = None


class RoutingKindDTO(RoutingModelOrderDTO):
    """Routing for a size or a legacy reviewer or supervisor slot."""
    effort: str | None = None          # the owner's effort for whatever runs this kind (None: its profile's own)
    instructions: str | None = None    # text added to the prompt of whatever runs this kind


class RoutingAgentDTO(_DTO):
    kind: Literal["agent"] = "agent"
    description: str
    rules: list[str]
    role: str | None
    builtin: bool
    models: dict[str, RoutingModelOrderDTO] = {}


class RuleDTO(_DTO):
    """A rule pack that can be given to an agent."""
    name: str
    description: str
    source: str


class RoutingLockDTO(_DTO):
    kind: str                # "provider" (not allowed), "route" (managed by the org) or "keys"
    name: str
    reason: str


class RoutingPolicyDTO(_DTO):
    """The org policy routing answers to. ``applies``: a Team or Enterprise
    org's policy covers this person; ``editable``: they may change routing
    at all (not when the policy applies but can't be read: ``reason``).
    ``models``: each model the org allows (every model the profiles run, with
    no list) -> the local profiles that run it."""
    applies: bool = False
    org_id: str | None = None
    editable: bool = True
    reason: str | None = None
    allowed_providers: list[str] | None = None
    allowed_models: list[str] | None = None
    allowed_profiles: list[str] | None = None
    deny_personal_keys: bool = False
    models: dict[str, list[str]] = {}
    locked: list[RoutingLockDTO] = []


class RoutingSavedOrderDTO(_DTO):
    scope: Literal["user", "repo", "local"]
    setting: Literal["routing", "picker", "agent_models"]
    agent: str | None = None
    order: list[str]
    locked: bool = False


class RoutingSizeOrdersDTO(_DTO):
    recommended: list[str]
    saved: list[RoutingSavedOrderDTO]


class SkippedModelDTO(_DTO):
    model: str
    reason: str


class RoutingPickDTO(_DTO):
    pick: str | None
    fallback: str | None
    source: Literal["table", "learned", "rule", "saving"]
    rule: RoutingRule
    skipped: list[SkippedModelDTO]
    pin_reason: str | None = None


class RoutingPlanDTO(_DTO):
    plan: Literal["free", "pro", "team", "enterprise"]
    learning_entitled: bool
    learned_picks: int


class RoutingRuleUpdateDTO(_DTO):
    previous: RoutingRule | None
    # What this scope's routing_rules held when it wasn't a set of rules: turned
    # off, or not set. Undo sends it back as ``restore``.
    was: Literal["off", "unset"] | None = None


class SessionTokenSavingDTO(_DTO):
    """``manual``: the person's own switch, the same for every session; ``enabled``
    and ``low`` are this session's."""
    enabled: bool
    low: bool
    manual: bool = False


class AgentDoctorFindingDTO(_DTO):
    agent: str | None
    sizes: list[str]
    model: str
    reason: str
    fallback: dict[str, str | None]
    alternatives: list[str]
    acknowledged: bool


class AgentsDoctorDTO(_DTO):
    findings: list[AgentDoctorFindingDTO]


class RoutingConvertedDTO(_DTO):
    """A saved tier list the upgrade replaced. ``rule``: what it became (None: brindle picks now)."""
    models: list[str]
    rule: RoutingRule | None


class RoutingMigrationDTO(_DTO):
    """The "What's changed" notice for someone who had tier lists."""
    converted: dict[str, RoutingConvertedDTO]     # by job size, or "reviewer"
    pins: dict[str, dict[str, list[str]]] = {}    # kept: agent -> size (or "supervisor") -> pinned order


class RoutingDTO(_DTO):
    migration: RoutingMigrationDTO | None = None  # None: nothing was converted, or it was dismissed
    tiers: dict[str, RoutingTierDTO]
    reviewer: RoutingSettingDTO
    exclude_providers: RoutingSettingDTO
    profiles: list[RoutingProfileDTO]
    policy: RoutingPolicyDTO = RoutingPolicyDTO()
    kinds: dict[str, RoutingKindDTO] = {}
    agents: dict[str, RoutingAgentDTO] = {}
    orders: dict[str, RoutingSizeOrdersDTO] = {}
    sizes: dict[str, RoutingPickDTO] = {}
    plan_status: RoutingPlanDTO | None = None
    forecast: list[Forecast] = []
    saving: list[str] = []      # providers token saving moves new work off now


class AccountOrgDTO(_DTO):
    id: str
    name: str
    role: str
    plan: str
    personal: bool
    current: bool            # the org this account is using now


class AccountDTO(_DTO):
    signed_in: bool
    name: str | None = None
    email: str | None = None
    plan: str | None = None
    orgs: list[AccountOrgDTO] = []
    # Team org ids to offer switching to: on the personal org, not chosen explicitly, and
    # brindle didn't switch on its own (brindle.pro.team_seat).
    team_offer: list[str] = []


class OrgLinkDTO(_DTO):
    """A ``brindle://org/<id>`` link, answered (POST /v1/account/org-link): ``member``, whether
    the account is in that org; ``current``, whether it works under it now (after any switch);
    ``switched``, whether brindle switched to it; ``offer``, the team to offer switching to."""
    member: bool
    current: bool = False
    switched: bool = False
    offer: list[str] = []


class GitHubDeviceDTO(_DTO):
    """A device flow that isn't done. Starting one gives all of it; a poll only
    ``interval``, the seconds to wait before the next."""
    interval: int
    user_code: str | None = None
    verification_uri: str | None = None
    device_code: str | None = None
    expires_in: int | None = None


class GitHubConnectionDTO(_DTO):
    """brindle's own GitHub sign-in (brindle.github_connect), as every
    /v1/github/connection route answers. ``route``: how the person connected (a
    copy of the GitHub CLI's sign-in, a token they pasted, or GitHub's device
    flow). ``needs_reconnect``: GitHub no longer takes it. ``gh_available``: a
    copy of gh's sign-in can be offered; ``device_available``: the device flow
    can. ``install_url``: where a device flow's repositories are chosen.
    ``device``: a flow still waiting on the person. Never the token."""
    connected: bool
    login: str | None = None
    route: Literal["gh", "token", "device"] | None = None
    storage: Literal["keychain", "file"] | None = None
    expires_at: float | None = None
    needs_reconnect: bool = False
    gh_available: bool = False
    device_available: bool = False
    install_url: str | None = None
    device: GitHubDeviceDTO | None = None


class ActionTerminalDTO(_DTO):
    """An action terminal (a sign-in, ``brindle keys set``; see
    brindle.daemon.terminal.open_action). The app's tmux client attaches to
    the pane ``target`` on ``server`` (``tmux -L server``; None: the default
    server); ``terminal`` is the id POST /terminals/{id}/input takes.
    ``started`` is False when a press found one still running."""
    terminal: str
    started: bool
    target: str
    server: str | None = None


class PreflightActionDTO(_DTO):
    name: str                # login | set_key | trust | consent | open_provider_once
    method: str
    path: str
    body: dict[str, Any] = {}


class PreflightItemDTO(_DTO):
    """One thing a provider's CLI would stop on before a session (brindle.preflight)."""
    kind: str                # signin | key | trust | consent | setup
    id: str
    provider: str
    title: str
    detail: str
    action: PreflightActionDTO | None = None
    link: str | None = None


# -- how each provider connects (brindle.connections) -------------------------------------------


class CloudLoginDTO(_DTO):
    """A cloud login's state (brindle.cloud_login.status): ``valid`` now,
    ``expires_at`` (epoch seconds, None when unknown), ``expired`` when only
    ``renew_command`` (the person) can renew it."""
    valid: bool
    expired: bool
    expires_at: float | None = None
    renew_command: str = ""
    note: str = ""


class ProviderChoiceDTO(_DTO):
    """The person's saved choice (PUT /providers/{p}/connection)."""
    method: str
    cloud: str | None = None
    settings: dict[str, str] = {}


class ConnectionReadyDTO(_DTO):
    """Whether an agent of the provider would launch with its method now
    (connections.ready); if not, ``reason`` and the ``action`` the app can
    offer: install | sign_in | sign_out | renew | set_key."""
    ok: bool
    reason: str | None = None
    action: Literal["install", "sign_in", "sign_out", "renew", "set_key"] | None = None


class StoppedAgentDTO(_DTO):
    """An agent stopped because the provider's credentials were refused (failed_why auth)."""
    id: str
    name: str
    profile: str


class ProviderConnectionDTO(_DTO):
    """How a provider connects now: ``method`` auto | sign_in | api_key |
    cloud | org (the org decides, with no cloud route here), and for cloud the
    route (``cloud``: bedrock, vertex, foundry, azure), its non-secret
    ``settings`` (variable -> value) and the ``login`` it uses. An org's route
    wins over ``choice``, the person's saved choice; ``managed`` says why.
    ``clouds``: the routes the person can choose for this provider.
    ``blocked_by`` "codex_login": Codex's ChatGPT login keeps an API key from
    being used until POST /providers/codex/sign-out."""
    provider: str
    method: str
    choice: ProviderChoiceDTO | None = None
    cloud: str | None = None
    settings: dict[str, str] = {}
    login: CloudLoginDTO | None = None
    managed: str | None = None
    clouds: list[str] = []
    ready: ConnectionReadyDTO
    blocked_by: Literal["codex_login"] | None = None
    stopped_agents: list[StoppedAgentDTO] = []


class AwsProfileDTO(_DTO):
    name: str
    sso: bool
    region: str | None = None


class GcloudOptionsDTO(_DTO):
    adc: bool
    project: str | None = None
    region: str | None = None


class AzureOptionsDTO(_DTO):
    tenant_id: str
    subscription_id: str | None = None
    subscription_name: str | None = None


class CloudOptionsDTO(_DTO):
    """What this machine's cloud CLIs are set up with, read from their files
    (never a secret): AWS profiles, gcloud's application-default login and
    default project, the Azure CLI's signed-in tenant (None when signed out),
    and the usual ``regions`` per route."""
    aws_profiles: list[AwsProfileDTO]
    gcloud: GcloudOptionsDTO
    azure: AzureOptionsDTO | None = None
    regions: dict[str, list[str]] = {}


# -- permissions (brindle.permissions, brindle.permission_grants) ------------------------------


class PermissionLimitsDTO(_DTO):
    """An ask rule's limits on saved approvals: how far (``max_scope``, a
    LEVELS entry for pushes or a pattern) and how long (``life`` session |
    time | forever, with ``minutes`` for time)."""
    max_scope: str | None = None
    life: str | None = None
    minutes: float | None = None


class PermissionExceptionDTO(_DTO):
    """Requests a rule doesn't apply to (a deny's exception): matched like a rule."""
    kind: str
    match: str
    match_type: str
    describe: str


class PermissionRuleDTO(_DTO):
    """One rule of the person's store (GET /permissions). ``decision`` allow |
    deny | ask; ``source`` preset | user | learned; ``match_type`` exact |
    prefix | glob or a named matcher (permissions.BUILTIN_MATCHERS; a
    ``push`` rule's match is "<source> → <destination>"). ``repo_root``: the
    one repo it applies in (None: every repo). ``prompts``: asks it caused
    in the last day."""
    id: str
    kind: str
    match: str
    match_type: str
    decision: str
    source: str
    describe: str
    created: float = 0.0
    label: str = ""
    limits: PermissionLimitsDTO | None = None
    expires: float | None = None
    expired: bool = False
    exclusions: list[PermissionExceptionDTO] = []
    repo_root: str | None = None
    prompts: int = 0


class PermissionPresetDTO(_DTO):
    name: str                # autonomous | permissive | standard | secure
    description: str
    unmatched: str           # what the preset does with a request no rule covers
    current: bool


class SavedActionDTO(_DTO):
    """A decision saved from the Inbox (permissions.SavedAction). ``kind``: a
    permissions.KINDS entry or ``push``; ``scope`` the ladder rung (exact,
    general, repository, ...) and ``pattern`` what it covers; ``request`` the
    exact request it was saved from; ``life`` session | time | forever."""
    id: str
    kind: str
    pattern: str
    decision: str            # allow | deny
    scope: str
    level: str | None = None
    request: dict[str, Any] = {}
    life: str = "forever"
    minutes: float | None = None
    expires: float | None = None
    expired: bool = False
    session: str | None = None
    repo: str | None = None
    created: float = 0.0
    note: str = ""


class PermissionGroupDTO(_DTO):
    """A capability group (brindle.permission_groups): what it answers for a
    request no rule covers, unless one of its subcategories says otherwise."""
    name: str                # files | shell | git | network | mcp
    baseline: str            # allow | ask | deny
    subcategories: dict[str, str] = {}   # subcategory -> inherit | allow | ask | deny


class PermissionPolicyDTO(_DTO):
    """GET /permissions: the chosen preset, the unmatched setting, every rule
    (editable, the preset's included), the saved actions, per-rule prompt
    counts ("unmatched" for asks no rule caused) and the capability groups."""
    preset: str | None
    unmatched: str
    presets: list[PermissionPresetDTO]
    rules: list[PermissionRuleDTO]
    saved: list[SavedActionDTO]
    prompt_counts: dict[str, int] = {}
    groups: list[PermissionGroupDTO] = []
    # What the person's org sets over all of it (locked rows; GET /permissions?repo=).
    org_controls: list[OrgControlViewDTO] = []
    # Whether brindle answers from any of this at all (permission_policy): for
    # that repo with ?repo=, else as the person's own settings have it. Off, no
    # preset is ``current``. policy_source: repo, user, or default (nobody set it).
    policy_on: bool = True
    policy_source: str = "default"


class AskScopeDTO(_DTO):
    """One rung of an ask's scope ladder: ``value`` exact | general |
    repository | remote | server | all, ``pattern`` what a grant of it covers.
    ``modes`` lists the decisions this request accepts at this scope."""
    value: str
    pattern: str
    label: str
    level: str | None = None
    modes: list[str] | None = None


class AskResultDTO(_DTO):
    agent_id: str
    request_id: str
    exact: str
    why: str | None = None


class AskDTO(_DTO):
    """One pending request, generalized. ``blocked``: a deny rule covers it
    (its ``rule``); else ``rule`` is the ask rule that asked, with its
    ``limits`` (None: no rule covers it, and unmatched actions ask)."""
    agent_id: str
    root_id: str
    request_id: str
    digest: str
    repo: str
    kind: str
    tool: str
    exact: str
    summary: str
    waiting_since: float
    worker: str = ""
    blocked: bool = False
    rule: str | None = None
    limits: PermissionLimitsDTO | None = None
    reason: str = ""
    # Why the worker's supervisor, which had it first, left it to the person
    # ("Supervisor escalated: ...", "Supervisor didn't answer in 2 min"); "" when it never had it.
    escalation: str = ""


class OrgControlViewDTO(_DTO):
    """An org control as a member sees it (permission_grants.org_control_view):
    the org's name, what it covers in plain words, Block (deny) or Ask, and why."""
    name: str
    what: str
    decision: str = "ask"
    reason: str = ""


class AskGroupDTO(_DTO):
    """GET /permissions/asks: one Inbox item per repo, kind and general form,
    generalized from its oldest request. ``policy``: the tightest limits
    among its requests (a deny blocks the whole item). ``modes``: what
    POST /permissions/asks/decide accepts for it. ``org``: the org control
    that asks for (or blocks) it, when one does."""
    key: str
    repo: str
    kind: str
    title: str
    general: AskScopeDTO
    scopes: list[AskScopeDTO]
    items: list[AskDTO]
    blocked: bool = False
    rule: str | None = None
    limits: PermissionLimitsDTO | None = None
    modes: list[str] = []
    # Why the card offers no saved approval, when its own request cannot take one.
    save_reason: str | None = None
    org: OrgControlViewDTO | None = None


class AskDecisionDTO(_DTO):
    """POST /permissions/asks/decide: what one decision did."""
    mode: str
    scope: AskScopeDTO
    grant: SavedActionDTO | None = None
    resumed: list[AskResultDTO] = []
    stopped: list[AskResultDTO] = []
    skipped: list[AskResultDTO] = []
    failed: list[AskResultDTO] = []


class AllowAllGrantDTO(_DTO):
    group: str
    kind: str
    scope: AskScopeDTO
    mode: str
    minutes: float | None = None
    requests: list[str] = []


class AllowAllPlanDTO(_DTO):
    """GET /permissions/asks/plan (what allowing everything waiting would
    grant) and the result of POST /permissions/asks/allow-all and
    /unblock (``saved``, ``resumed``, ``failed`` filled in; ``excepted``,
    ``added``, ``locked`` for unblock)."""
    grants: list[AllowAllGrantDTO]
    resumes: int
    skipped: list[AskResultDTO] = []
    saved: list[SavedActionDTO] = []
    resumed: list[AskResultDTO] = []
    failed: list[AskResultDTO] = []
    excepted: int | None = None
    added: int | None = None
    locked: list[AskResultDTO] = []


class ActivePingStatusDTO(_DTO):
    """GET and POST /v1/active-ping: the privacy notice and the activity
    ping's and usage counts' state (brindle.active_ping.status).
    ``enabled`` and ``usage_stats`` are what is in effect; ``active_ping``
    and ``usage_stats_setting`` the person's own switches, and
    ``off_reason`` why the sends are off while their switch is on (one of
    brindle.active_ping.OFF_REASONS). ``forget_pending``: a request to
    forget an old id is still waiting to be sent; ``forget_blocked``, why
    it can't be sent from here (brindle.active_ping.FORGET_BLOCKS): "ci",
    "airgap", a repo whose air gap is unknown because it doesn't answer or
    its settings can't be read or parsed ("repo_unreadable"), settings that can't be read ("unreadable"),
    or the daemon's read of the login profile failed
    ("login_profile_unread") or is turned off ("login_profile_off"), so
    the person runs `brindle privacy forget` in a terminal; else None.
    ``notice_due``: the app
    shows the notice (unseen, or seen without the opt-in this region needs,
    and only that opt-in, if anything, holds the sends). ``consent_required``:
    this machine's region sends nothing without an explicit opt-in (then
    ``active_ping`` is on only once given); ``consent``: "granted" once the
    person turned it on (``consent_at``, the local day), else None.
    ``notice_in_terminal``: this daemon can't take the notice's record from
    the caller (the Windows app, over TCP into WSL), so the notice is shown
    in the WSL terminal only, and the app shows none. ``notice_held``: the
    sign-in kept changing while its account was asked whether its person saw
    the notice elsewhere: the app shows none until a later status says."""
    notice_seen: bool
    enabled: bool
    active_ping: bool
    off_reason: str | None = None
    notice_due: bool = False
    notice_in_terminal: bool = False
    notice_held: bool = False
    consent_required: bool = False
    consent: str | None = None
    consent_at: str | None = None
    environment_opt_out: bool
    usage_stats: bool
    usage_stats_setting: bool
    forget_pending: bool
    forget_blocked: str | None = None
    policy_url: str
    policy_version: str
    supports_legacy_decline: bool = False


# -- Team chat (docs/design/team-chat/spec.md, 5.6) ------------------------------------------------
# The daemon's chat routes for the app (daemon/routes_chat.py). A field named after server.md's
# shapes (ConvRow, Message, ...) keeps the server's name and meaning; brindle's own are marked.
# One section per card (section 3.1).

# -- c1


class ChatMeDTO(_DTO):
    sub: str | None = None
    handle: str | None = None
    name: str | None = None
    photo: str | int | None = None
    notify: str | None = None
    pause_until: float | None = None
    told_notify: str | None = None


class ChatConvLinkDTO(_DTO):
    """A linked repository: its address, and ``repo_root`` when this machine has a checkout of it."""
    address: str
    repo_root: str | None = None


class ChatSlackChannelDTO(_DTO):
    """The Slack channel a channel is linked to (card b2): its id, and its name as Slack gave it."""
    id: str
    name: str | None = None


class ChatConvDTO(_DTO):
    """A ``ConvRow`` (or a ``Conv``), with brindle's ``unread`` (``head > read_seq``), ``behind``
    (``head > have``: still catching up) and ``links`` with the local checkout. ``unread_messages``:
    the messages by someone else past ``read_seq`` that the cache holds, a deleted one not counted;
    a minimum while ``behind``, and none when the cache was not read. ``slack``: linked to
    a Slack channel, ``slack_channel`` (b2). ``company``: the organization's company channel, with
    everyone in it: nobody leaves it, or is added or removed by hand."""
    conv: str
    type: str | None = None
    visibility: str | None = None
    name: str | None = None
    topic: str | None = None
    state: str | None = None
    head: int = 0
    floor: int = 0
    read_seq: int = 0
    mentions: int = 0
    muted: bool = False
    joined_at: float | None = None
    ended_at: float | None = None
    links: list[ChatConvLinkDTO] = []
    slack: bool = False
    slack_channel: ChatSlackChannelDTO | None = None
    version: int | None = None
    unread: bool = False
    unread_messages: int | None = None
    behind: bool = False
    company: bool = False


class ChatOpenChannelDTO(_DTO):
    """The discoverable fields of a server ``Conv``. The server list has no count or activity timestamp."""
    conv: str
    name: str
    topic: str


class ChatStateDTO(_DTO):
    """``GET /v1/chat``. ``why_off`` while ``on`` is false: ``signed_out``, or the server's
    ``chat_off`` or ``entitlement_required``; none while the daemon has not yet read who is signed
    in. ``link`` ``unavailable``: the server has no Team chat. ``was_on`` (while off): this computer held
    Team chat data for ``org`` before."""
    on: bool
    why_off: str | None = None
    was_on: bool = False
    link: Literal["live", "connecting", "offline", "unavailable"] = "offline"
    org: str | None = None
    me: ChatMeDTO | None = None
    settings: dict[str, Any] | None = None
    features: list[str] = []     # what the server offers ("l1", "brindle"); empty from an older one
    conversations: list[ChatConvDTO] = []


class ChatByDTO(_DTO):
    """server.md's ``By``: who wrote a message. ``kind`` is the server's (``person``, ``supervisor``,
    ``agent``, ``slack``, ``brindle``, or one added later, shown generically)."""
    kind: str = "person"
    sub: str | None = None
    device: str | None = None
    session: str | None = None
    handle: str | None = None
    name: str | None = None


class ChatMentionDTO(_DTO):
    handle: str
    sub: str
    session: str | None = None
    tag: str | None = None


class ChatFileDTO(_DTO):
    file: str
    name: str | None = None
    type: str | None = None
    size: int | None = None
    state: Literal["queued", "sent", "refused"] | None = None
    masked: bool = False


class ChatLibraryLinkDTO(_DTO):
    doc: str
    title: str | None = None
    kind: str | None = None
    stage: str | None = None
    access: bool | None = None
    summary: str | None = None
    author: str | None = None
    builder: str | None = None
    parts_built: int | None = None
    parts_total: int | None = None


class ChatLibrarySignOffDTO(_DTO):
    sub: str
    rev: int


class ChatLibraryReviewDTO(_DTO):
    rev: int
    reviewers: list[PlanDraftReviewerDTO]
    sign_offs: list[ChatLibrarySignOffDTO]
    can_sign_off: bool | None = None
    changes_requested: bool = False


class ChatLibraryLinksDTO(_DTO):
    links: list[ChatLibraryLinkDTO]
    review: ChatLibraryReviewDTO | None = None


class ChatSourceDTO(_DTO):
    """One thing an @brindle answer was taken from. ``linked``: the reader may open it; a source they
    may not open is named only."""
    kind: str
    id: str
    title: str | None = None
    detail: str | None = None
    linked: bool = False


class ChatReactionDTO(_DTO):
    emoji: str
    count: int
    me: bool
    subs: list[str]


class ChatPostDTO(_DTO):
    """A ``Message``, with brindle's ``mine`` (sent by this account), ``files``, ``library`` and
    ``notices`` (the ``Notice`` list of a message this device sent). ``client_id`` is the idempotency
    key the server echoes to the message's sender. A reply's ``seq`` is its thread sequence."""
    id: str | None = None
    seq: int
    root: int | None = None
    at: float | None = None
    by: ChatByDTO | None = None
    to: list[dict[str, Any]] = []
    text: str = ""
    kind: str | None = None
    mentions: list[ChatMentionDTO] = []
    session: dict[str, Any] | None = None
    files: list[ChatFileDTO] = []
    library: list[ChatLibraryLinkDTO] = []
    sources: list[ChatSourceDTO] = []
    replies: int = 0
    last_reply_at: float | None = None
    edited_at: float | None = None
    reactions: list[ChatReactionDTO] = Field(default_factory=list, exclude_if=lambda value: not value)
    deleted: bool = False
    via: str | None = None
    request: str | None = None
    client_id: str | None = None
    mine: bool = False
    notices: list[dict[str, Any]] = []
    # s3: where the message's addressee passed it on (``{handle, tag, session, as, at}``).
    passed: list[dict[str, Any]] = []
    # r2: a `suggestion` message's rule (``{suggestion, text, repo, branches, people}``).
    rule: dict[str, Any] | None = None


class ChatPendingDTO(_DTO):
    """An outbox row not yet in the cache: ``waiting``, or ``refused`` with the server's ``code``."""
    client_id: str
    conv: str
    root: int | None = None
    text: str = ""
    state: Literal["waiting", "refused"] = "waiting"
    code: str | None = None
    at: float | None = None
    # Present for mutations of an existing message. Ordinary posts keep their original shape.
    operation: Literal["post", "edit", "delete", "request"] | None = Field(None, exclude_if=lambda value: value is None)
    seq: int | None = Field(None, exclude_if=lambda value: value is None)


class ChatPageDTO(_DTO):
    """A window of a conversation (or of a thread) from the cache. ``stale``: a thread the server
    could not be asked about just now, so newer replies may be missing."""
    messages: list[ChatPostDTO] = []
    pending: list[ChatPendingDTO] = []
    more: bool = False
    have: int = 0
    head: int = 0
    floor: int = 0
    stale: bool = False


CHAT_TEXT_MAX = 16384


class ChatSendDTO(_DTO):
    """``POST /v1/chat/conversations/{conv}/messages``. ``client_id``: the idempotency key, 32 hex
    made by the app, so a double click is one row. ``library``: one Library doc id."""
    text: Annotated[str, Field(min_length=1, max_length=CHAT_TEXT_MAX)]
    client_id: Annotated[str, Field(pattern=r"^[A-Za-z0-9_-]{8,64}$")]
    root: int | None = None
    mentions: list[ChatMentionDTO] = []
    here: bool = False
    files: list[str] = []
    library: str | None = None
    expects_answer: bool = False


class ChatEditDTO(_DTO):
    """``PATCH …/messages/{seq}``: the new text; ``root`` for a reply in a thread."""
    text: Annotated[str, Field(min_length=1, max_length=CHAT_TEXT_MAX)]
    root: int | None = None


class ChatReactDTO(_DTO):
    emoji: Annotated[str, Field(min_length=1)]
    on: Annotated[bool, Field(strict=True)]
    root: Annotated[int, Field(gt=0)] | None = None


class ChatReactResultDTO(_DTO):
    message: ChatPostDTO


class ChatWhoDTO(_DTO):
    """server.md's ``Who``, as the app may name one: a person or a team (r1) to add. The server's other
    kinds (``role``, ``author``) are passed through where it sends them, never asked for here."""
    kind: Literal["person", "team"]
    id: str


class ChatCreateConvDTO(_DTO):
    """``POST /v1/chat/conversations``: a channel (``name``, ``visibility``) or a direct message."""
    type: Literal["channel", "dm"]
    name: str | None = None
    visibility: Literal["open", "private"] | None = None
    members: list[ChatWhoDTO] = []


class ChatPatchConvDTO(_DTO):
    """``PATCH /v1/chat/conversations/{conv}``. ``if_version``: the version the app was showing
    (``ChatConvDTO.version``); without it the daemon reads the current one."""
    name: str | None = None
    topic: str | None = None
    state: Literal["active", "archived"] | None = None
    if_version: int | None = None


class ChatAddMembersDTO(_DTO):
    add: list[ChatWhoDTO]
    notify_seq: int | None = None


class ChatLinksDTO(_DTO):
    """``PUT …/links``: local checkouts, each turned into its address by the daemon. ``if_version``:
    the conversation's version the app read; without it the daemon reads the current one."""
    repos: list[str]
    if_version: int | None = None


class ChatSlackTeamDTO(_DTO):
    id: str
    name: str | None = None


class ChatSlackDTO(_DTO):
    """``GET /v1/chat/slack`` (card b2): the organization's Slack connection, and whether the person's own
    Slack user is linked."""
    connected: bool = False
    team: ChatSlackTeamDTO | None = None
    connected_by: str | None = None
    connected_at: float | None = None
    user_linked: bool = False


class ChatSlackUrlDTO(_DTO):
    """``POST /v1/chat/slack/connect`` and ``…/slack/users/link``: the address to open in the person's
    browser (Slack's own sign-in)."""
    url: str


class ChatSlackLinkDTO(_DTO):
    """``PUT /v1/chat/conversations/{conv}/slack``: the Slack channel's id (``C0123ABCD``)."""
    slack_channel: Annotated[str, Field(min_length=1, max_length=40)]


class ChatPrincipalDTO(_DTO):
    """A row of the picker or of Members. ``member``: whether in the conversation named by
    ``conv``; ``size``: how many people a team has (a team's ``sub`` is its id); ``ai``: @brindle."""
    kind: Literal["person", "team"] = "person"
    sub: str | None = None
    handle: str | None = None
    name: str | None = None
    photo: str | int | None = None
    member: bool | None = None
    size: int | None = None
    ai: bool = False


class ChatMemberDTO(ChatPrincipalDTO):
    """A member's row. ``presence``: ``active`` or ``away``; None where the server says neither.
    ``added_by``: the sub of whoever added them (or ``brindle``), where the server says."""
    presence: str | None = None
    added_by: str | None = None


class ChatChannelTeamDTO(_DTO):
    id: str
    name: str


class ChatChannelPlanTitleDTO(_DTO):
    id: str
    title: str
    can_open: Literal[False]


class ChatChannelOpenPlanDTO(_DTO):
    id: str
    title: str
    can_open: Literal[True]
    stage: Literal["drafting", "in_review", "approved", "building", "shipped"]


class ChatRepoDTO(_DTO):
    """A checkout on this machine and its chat address: its origin remote as ``host/owner/name``, the
    server's own rule (UC-70's suggested channel is one per address, however many checkouts share it).
    None: it has none."""
    repo_root: str
    address: str | None = None


class ChatHitDTO(_DTO):
    conv: str
    seq: int
    root: int | None = None
    snippet: str = ""
    at: float | None = None
    by: ChatByDTO | None = None


# -- c2


class ChatReadDTO(_DTO):
    """``PUT /v1/chat/conversations/{conv}/read``: the newest message read (``root``: a thread's)."""
    seq: int = Field(ge=0)
    root: int | None = Field(None, ge=1)


class ChatFollowDTO(_DTO):
    root: int = Field(ge=1)
    on: bool


class ChatPrefsDTO(_DTO):
    """``PUT /v1/chat/conversations/{conv}/prefs``: mute the conversation, or follow a thread in it."""
    muted: bool | None = None
    follow: ChatFollowDTO | None = None


class ChatSetMeDTO(_DTO):
    """``PUT /v1/chat/me``: the person's handle and notification settings. ``pause_until`` (epoch
    seconds) 0 or null ends a pause."""
    handle: str | None = None
    notify: Literal["all", "mentions", "nothing"] | None = None
    pause_until: int | None = Field(None, ge=0)
    told_notify: Literal["always", "asked"] | None = None


# -- a3


class ChatPartyDTO(_DTO):
    """A request's ``from`` or ``to``: server.md's ``By`` (an outside agent is ``kind`` ``agent`` with
    its ``agent`` id; the server sends no name for one), or ``{"sub"}`` for the assignee."""
    kind: str = "person"
    sub: str | None = None
    agent: str | None = None
    session: str | None = None
    handle: str | None = None
    name: str | None = None


class ChatExchangeDTO(_DTO):
    at: float | None = None
    by: ChatPartyDTO | None = None
    type: str = ""
    text: str = ""


class ChatRequestDTO(_DTO):
    """server.md's ``Request`` (a work request), with brindle's ``mine`` (the signed-in person is its
    ``assignee`` or its ``sender``), ``actions`` (what the person may do with it now) and ``session``
    (the session this machine started for it, when there is one)."""
    request: str
    kind: str = "work"
    state: str = "submitted"
    from_: ChatPartyDTO = Field(default_factory=ChatPartyDTO, alias="from", serialization_alias="from")
    to: ChatPartyDTO = Field(default_factory=ChatPartyDTO)
    conv: str = ""
    seq: int = 0
    title: str = ""
    text: str = ""
    about: dict[str, Any] = {}
    allow: dict[str, Any] = {}
    created_at: float | None = None
    waited: float = 0
    open_question: bool = False
    exchange: list[ChatExchangeDTO] = []
    version: int | None = None
    via: str | None = None      # "brindle": the sender asked @brindle to send it
    offer: Literal["plan", "part"] | None = None
    preset: str | None = None
    mine: Literal["assignee", "sender"] | None = None
    actions: list[Literal["accept", "reject", "delete", "stop"]] = []
    pending_decision: Literal["accept", "reject"] | None = None
    # This account's latest act on the request that the server refused, with its code.
    refused_action: str | None = None
    refused_code: str | None = None
    refused_detail: str | None = None
    session: str | None = None

    def to_json(self) -> dict[str, Any]:
        return self.model_dump(mode="json", by_alias=True)


class ChatFollowedThreadDTO(_DTO):
    conv: str
    conv_name: str = ""                     # "" for a direct conversation
    root: int
    excerpt: str = ""
    replies: int = 0
    last_reply_at: float | None = None      # None with no replies yet


class ChatThreadsDTO(_DTO):
    """``GET /v1/chat/threads``: the threads the person follows, newest reply first."""
    threads: list[ChatFollowedThreadDTO] = []


class ChatRequestsDTO(_DTO):
    """``GET /v1/chat/requests``: the work requests sent to the person (``role`` assignee) or by them."""
    requests: list[ChatRequestDTO] = []
    more: bool = False
    cursor: str | None = None

    def to_json(self) -> dict[str, Any]:
        return self.model_dump(mode="json", by_alias=True)


class ChatActDTO(_DTO):
    """``POST /v1/chat/requests/{request}/act``: accept (``repo``: the checkout to start the session in)
    or reject (``reason``), the assignee's; or delete, its sender's; or stop, the assignee's for the
    session working on an outside request here. If the request is still in the state ``expect`` the
    person saw."""
    action: Literal["accept", "reject", "delete", "stop"]
    expect: Literal["submitted", "working"] = "submitted"
    reason: str = Field("", max_length=280)       # the server's own limit for a decline
    repo: str | None = None


class ChatActedDTO(_DTO):
    """What accept or reject answers: the request as the server now has it and, after an accept, the
    session started for it. ``pending``: the server could not be reached; the act is in the outbox and
    nothing has started."""
    request: ChatRequestDTO
    session: str | None = None
    provider: str | None = None
    pending: bool = False

    def to_json(self) -> dict[str, Any]:
        return self.model_dump(mode="json", by_alias=True)


class ChatGrantsDTO(_DTO):
    channels: list[str] = []
    chat: bool = False
    work_requests: bool = False
    library: Literal["none", "read", "propose"] = "none"
    rules: Literal["none", "read", "propose"] = "none"
    learnings: Literal["none", "read", "propose"] = "none"


class ChatAgentDTO(_DTO):
    """server.md's ``Agent``: an outside agent the organization registered (never its token, except
    ``token`` once, in the answer that made it)."""
    agent: str
    name: str = ""
    grants: ChatGrantsDTO = Field(default_factory=ChatGrantsDTO)
    callback_url: str | None = None
    created_by: str | None = None
    created_at: float | None = None
    last_used_at: float | None = None
    version: int | None = None
    token: str | None = None


class ChatAgentsDTO(_DTO):
    agents: list[ChatAgentDTO] = []


class ChatCreateAgentDTO(_DTO):
    name: str = Field(min_length=1, max_length=100)
    grants: ChatGrantsDTO = Field(default_factory=ChatGrantsDTO)
    callback_url: str | None = Field(None, max_length=2048)


class ChatPatchAgentDTO(_DTO):
    grants: ChatGrantsDTO | None = None
    callback_url: str | None = Field(None, max_length=2048)
    if_version: int = Field(ge=1)


# -- s2


class ChatSessionDTO(_DTO):
    """A local session as Team chat sees it (spec.md 5.11): ``private`` (the person's stored switch, which
    holds whether or not the session is offered), ``offered`` (whether it is offered to the team now: not
    private, in a channel the person is in), ``log_delete`` (the delete of the uploaded log a private
    session owes: ``waiting`` is queued and goes when the server answers, ``unconfirmed`` is not known to be
    queued or was refused, and switching private again repeats it; null when nothing is owed), ``conv`` (the
    channel it shows in; empty when not offered), ``state`` (the server's: working, waiting_owner or
    idle). ``request`` and ``preset`` are card a3's."""
    root_id: str
    private: bool = False
    offered: bool = False
    log_delete: Literal["waiting", "unconfirmed"] | None = None
    conv: str | None = None
    state: str | None = None
    request: str | None = None
    preset: str | None = None


class ChatLogDTO(_DTO):
    """The person's own session log (one an earlier version uploaded), the server's page unchanged.
    ``read_only`` is always true: nothing in it offers an answer to a permission request."""
    events: list[dict[str, Any]] = []
    head: int = 0
    more: bool = False
    read_only: Literal[True] = True


class ChatPrivateDTO(_DTO):
    """``PUT /v1/chat/sessions/{root}/private``."""
    private: StrictBool


# -- r2: the board order and rule suggestions ----------------------------------------------------------


class ChatOrderColumnsDTO(_DTO):
    drafting: list[str] = []
    in_review: list[str] = []
    approved: list[str] = []


class ChatOrderDTO(_DTO):
    """A channel's Library board order, saved whole by compare-and-set on ``version``."""
    columns: ChatOrderColumnsDTO = ChatOrderColumnsDTO()
    version: int = 0
    changed_by: str | None = None
    changed_at: float | None = None


class ChatDecideDTO(_DTO):
    """``POST /v1/chat/suggestions/{suggestion}/decide``: Add as a team rule (with a scope), Not now, or
    undo. A team suggestion takes no ``conv`` (the Library decides it); an outside agent's proposal names
    the conversation its card is in."""
    action: Literal["add", "not_now", "undo"]
    scope: Literal["repo", "channel", "org"] | None = None
    text: Annotated[str, Field(max_length=2000)] | None = None
    conv: str | None = None
    # A first decision: refused as ``already_decided`` when someone got there first.
    expect_undecided: bool | None = None
    expect: str | None = None   # undo: the decision it takes back


class ChatDecidedDTO(_DTO):
    """What the decision did: ``rule`` for a team rule the server wrote; ``committed`` is the learned
    rule's file for scope ``repo``, written in the repository for the person to commit."""
    decided: str | None = None
    rule: dict[str, Any] | None = None
    committed: str | None = None
    # An accepted Library proposal (UC-84): the title of the item queued for the organization's Library.
    library: str | None = None
    publication: Literal["queued", "published"] | None = None


class ChatProposalDTO(_DTO):
    """An outside agent's Library proposal still waiting on a person (UC-84), from its card in ``conv``:
    the board shows it as a Drafting card marked with ``proposed_by``. ``title`` and ``text`` are the
    agent's words."""
    proposal: str
    conv: str
    seq: int = 0
    at: float | None = None
    area: str = "library"
    what: str | None = None
    title: str = ""
    text: str = ""
    proposed_by: str | None = None
    publication: Literal["unfinished", "queued", "refused", "published"] | None = None
    code: str | None = None


class ChatProposalsDTO(_DTO):
    """``GET /v1/chat/proposals?conv=``: the open Library proposals, newest first."""
    proposals: list[ChatProposalDTO] = []
    next_cursor: str | None = None


class ChatTeamRuleDTO(_DTO):
    """A team rule in the org library: ``scope`` is ``{"kind": "org"}`` or ``{"kind": "repos",
    "repos": [address]}``. ``PUT /v1/chat/rules/{name}`` takes ``text`` and ``scope``."""
    name: Annotated[str, Field(pattern=r"^[a-z0-9][a-z0-9._-]{0,63}(/[a-z0-9][a-z0-9._-]{0,63}){0,3}$")]
    text: Annotated[str, Field(min_length=1, max_length=2000)]
    scope: dict[str, Any]


class ChatTeamRulesDTO(_DTO):
    """The org's team rules, with who last changed the library and when (the server keeps no author
    per rule). ``stale``: the library couldn't be fetched, so this is the copy kept on this machine."""
    rules: list[ChatTeamRuleDTO] = []
    version: int = 0
    updated_by: str | None = None
    updated_at: float | None = None
    stale: bool = False


class ChatSuggestionCardDTO(_DTO):
    """One undecided team rule suggestion (``GET /v1/chat/suggestions``): ``repo`` is the repository it is
    about, ``branches`` and ``people`` say where the finding was seen."""
    suggestion: str
    text: str = ""
    repo: str | None = None
    branches: int = 0
    people: list[str] = []
    at: float | None = None


class ChatSuggestionsDTO(_DTO):
    """``GET /v1/chat/suggestions``: the team's undecided rule suggestions; none when the server has no list."""
    suggestions: list[ChatSuggestionCardDTO] = []


class LocalServerDTO(_DTO):
    """A model server the person runs (brindle.native.local_models.LocalServer). ``problem`` with ``code``:
    why its models couldn't be listed. ``installed``: only for the usual ports; null can't be told."""
    name: str
    base_url: str
    models: list[str] = []
    problem: str | None = None
    code: str = ""
    installed: bool | None = None
    blocked_by_org: bool = False


class LocalServersDTO(_DTO):
    servers: list[LocalServerDTO]


class LocalToolTestDTO(_DTO):
    """The result of the ``local_models.tool_test`` job."""
    ok: bool
    code: str = ""
    reason: str = ""


class LocalSavedModelDTO(_DTO):
    profile: str
    base_url: str
    model: str
    sizes: list[str]
    context_tokens: int | None = None
    refused: str | None = None


class LocalSavedModelsDTO(_DTO):
    models: list[LocalSavedModelDTO]


class LocalSetupJobDTO(_DTO):
    """A background setup, model download or own-file identification; also the payload (``job``) of
    ``local_models.job`` events. ``file_id``: a done identify job's."""
    id: str
    model: str
    kind: Literal["setup", "download", "identify"]
    state: Literal["running", "done", "failed"]
    phase: str
    file: str | None = None
    received: int = 0
    total: int | None = None
    code: str = ""
    reason: str = ""
    cause: str = ""
    free: int | None = None
    needed: int | None = None
    file_id: str | None = None


class LocalCurrentJobDTO(_DTO):
    job: LocalSetupJobDTO | None


class LocalOfferDTO(_DTO):
    id: str
    model: str
    custom: bool
    size: int | None


class LocalRefusalDTO(_DTO):
    code: str
    reason: str


class LocalSizeRoutingDTO(_DTO):
    routed: bool | None
    configured: bool | None
    overridden: bool | None


class LocalRuntimeStatusDTO(_DTO):
    offer: LocalOfferDTO | None
    refusal: LocalRefusalDTO | None
    engine: bool | None
    installed: bool | None
    size: int | None
    removable: bool | None
    running: bool | None
    memory: int | None
    routing: dict[str, LocalSizeRoutingDTO]
    overrides: dict[str, Any] | None
    job: LocalSetupJobDTO | None
    machine_memory: int | None = None


class LocalRuntimeModelDTO(_DTO):
    name: str
    size: int
    min_memory_gb: float
    fits: bool | None
    installed: bool | None
    on_disk: int | None
    in_use: bool | None
    sizes: list[str]
    assigned: list[str] | None
    running: bool | None = None
    starting: bool | None = None
    memory: int | None = None
    agents: int | None = None
    refused: str | None = None
    file_id: str | None = None      # the person's own file, once identified: the id an org admin allows
    path: str | None = None


class LocalRuntimeModelsDTO(_DTO):
    models: list[LocalRuntimeModelDTO]


class LocalRuntimeSettingsDTO(_DTO):
    """The person's own runtime settings; null is brindle's default."""
    model_path: Any = None
    lora_path: Any = None
    context_tokens: Any = None
    parallel: Any = None
    extra: Any = None
    problem: str | None = None


class LocalRemovalPlanDTO(_DTO):
    """The result of the ``local_models.removal_plan`` job."""
    id: str
    size: int
    files: int
