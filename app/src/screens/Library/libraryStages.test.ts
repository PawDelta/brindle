import { describe, expect, it } from "vitest";
import type { AnalysisDoc, AnalysisDocDetail, FolderGroup } from "../../api/client";
import type { ChatConvDTO, ChatOrderDTO } from "../../store/chat";
import { boardChannel, boardChannels, moveCard, orderedColumn } from "./libraryStages";
import { docQueue, folderTree, groupDocs, latestRows, loadRecords, loadWorkItems, openItems, placedFolders, stageCounts, stageOf, versionLine, type DesignRecord } from "./libraryStages";

const task = (id: string, state: string) => ({ id, title: id, state });
const TEAM = { kind: "group", id: "t1", name: "Founding Team" };
const ME = { kind: "user", id: "u1" };
const inFolder = (scope: typeof TEAM | typeof ME, id: string): DesignRecord => ({ design: { folder: { scope, id } } });
const owned = (state: "claimed" | "shipped") => {
  const sam = { id: "u_sam", name: "Sam" };
  return { author: sam, owner: { ...sam, member: true, since: 1 }, can: {}, build: { by: sam, at: 1, state, rev: 1 } };
};

it("a design's stage is read from its review and its plan's tasks; Needs you marks one without moving it", () => {
  const records = new Map<string, DesignRecord>([
    ["draft", { design: null }],
    ["review", { design: { ready: false, reviewers: [{ sub: "maya" }] } }],
    ["asked", { design: null }],                                                       // only the queue knows it
    ["ready", { design: { rev: 1, ready: true, reviewers: [{ sub: "maya" }], sign_offs: [{ sub: "maya", rev: 1 }] } }],
    ["plan", { verdict: { approved: true }, tasks: [task("a", "queued")] }],           // approved, nothing started
    ["building", { design: { ready: true }, tasks: [task("a", "merged"), task("b", "in review"), task("c", "queued")] }],
    ["all-merged", { tasks: [task("a", "merged"), task("b", "cancelled"), task("c", "merged")] }],   // not shipped by itself
    // A shared plan built on another machine: no tasks here, the Library's build state decides.
    ["claimed", { design: { rev: 1, ready: true, sign_offs: [{ sub: "maya", rev: 1 }], ownership: owned("claimed") } }],
    ["shipped-elsewhere", { design: { rev: 1, ready: true, sign_offs: [{ sub: "maya", rev: 1 }], ownership: owned("shipped") } }],
  ]);
  const queue = docQueue([
    { kind: "review_requested", reason: "r", doc: "asked" },
    { kind: "changes_requested", reason: "r", doc: "building" },
    { kind: "plan", reason: "r" },                      // no doc: not a Library design
  ]);
  const stages = Object.fromEntries([...records.keys()].map((id) => [id, stageOf(id, queue, records.get(id))]));
  expect(stages).toEqual({ draft: "drafting", review: "in-review", asked: "in-review", ready: "approved", plan: "approved", building: "building", "all-merged": "building", claimed: "building", "shipped-elsewhere": "shipped" });
  const docs = [...records.keys()].map((id) => ({ id }));
  expect(stageCounts(docs, queue, records)).toEqual({ "needs-you": 2, drafting: 1, "in-review": 2, approved: 2, building: 3, shipped: 1 });
});

it("a plan marked shipped by hand is Shipped, shared or never shared", async () => {
  // A shared plan: the block's mark wins over the claim still on it.
  const marked = { ...owned("claimed"), moved: { stage: "shipped" as const, by: { id: "u_sam", name: "Sam" }, at: 2 } };
  // A never-shared one has no detail to read: its listed draft's phase says it.
  const draft = (id: string, phase: string): AnalysisDoc => ({ id, draft: { repo: "/r", session: "s", phase } });
  // Its saved copy is a document of its own, listed with that phase.
  const detail = async (id: string): Promise<AnalysisDocDetail> => ({ id }) as AnalysisDocDetail;
  const local = await loadRecords({ doc: detail }, [draft("local", "shipped"), draft("local-building", "building"), { id: "copy", plan_phase: "building" }]);
  const records = new Map<string, DesignRecord>([...local, ["shared", { design: { rev: 1, ready: true, ownership: marked } }]]);

  expect(["shared", "local", "local-building", "copy"].map((id) => stageOf(id, docQueue([]), records.get(id)))).toEqual(["shipped", "shipped", "building", "building"]);
});

it("approval clears decision and extracted question counts for a shared plan with differing picks", () => {
  const doc: AnalysisDoc = { id: "plan", kind: "design", created_by: "author", open_questions: ["Where does the work run?", "How is it queued?"] };
  const decisions = [
    { id: "runner", title: "Where does the work run?", confirmed: "daemon", votes: { daemon: ["author"], worker: ["reviewer"] } },
    { id: "queue", title: "How is it queued?", confirmed: null },
  ];
  const design = { decisions, ready: false, rev: 1, sign_offs: [{ sub: "reviewer", rev: 1 }] };

  expect(openItems(doc, { design })).toEqual({ threads: 0, decide: 1, questions: 0 });
  expect(openItems(doc, { design: { ...design, ready: true, sign_offs: [] } })).toEqual({ threads: 0, decide: 1, questions: 0 });
  expect(openItems(doc, { design: { ...design, ready: true } })).toEqual({ threads: 0, decide: 0, questions: 0 });
});

it("a shared plan with an open build gate needs a current sign-off to reach Approved", () => {
  const queue = docQueue([{ kind: "signed_off", reason: "r", doc: "plan" }]);
  const design = { rev: 2, ready: true, reviewers: [], sign_offs: [] };
  const shared = { design, shared_with: [TEAM] };
  const optional = { ...design, reviewers: [{ sub: "sam", required: false }] };
  expect(stageOf("plan", queue, shared)).toBe("in-review");
  expect(stageOf("private", queue, { design })).toBe("drafting");
  expect(stageOf("plan", queue, { ...shared, design: { ...optional, sign_offs: [{ sub: "sam", rev: 1 }] } })).toBe("in-review");
  expect(stageOf("plan", queue, { ...shared, design: { ...optional, sign_offs: [{ sub: "sam", rev: 2 }] } })).toBe("approved");
  const returned = docQueue([{ kind: "changes_requested", reason: "r", doc: "plan" }]);
  expect(stageOf("plan", returned, { ...shared, design: { ...optional, sign_offs: [{ sub: "sam", rev: 2 }] } })).toBe("in-review");
});

it("uses extracted open questions only when the plan has no structured decisions", () => {
  const doc: AnalysisDoc = { id: "plan", kind: "design", created_by: "author",
    open_questions: ["Where do jobs run?", "Who reviews the logs?"] };
  const design = {
    ready: false,
    decisions: [{ id: "runner", title: "Job runner", votes: { daemon: ["author"] } }],
  };

  expect(openItems(doc, { design })).toEqual({ threads: 0, decide: 0, questions: 0 });
  expect(openItems(doc, { design: { ...design, ready: true, rev: 1, sign_offs: [{ sub: "author", rev: 1 }] } })).toEqual({ threads: 0, decide: 0, questions: 0 });
  expect(openItems(doc, { verdict: { approved: true } }).questions).toBe(2);
});

it("uses a shared plan author's picks for the Library count while the plan is still in review", () => {
  const questions = ["Where does the work run?", "How is it queued?", "What gets logged?", "Who is alerted?", "When is it archived?"];
  const doc: AnalysisDoc = { id: "plan", kind: "design", created_by: "author", open_questions: questions };
  const decisions = questions.map((title, id) => ({ id: String(id), title, confirmed: null, votes: { a: ["author"] } }));
  const design = { ready: false, decisions };

  const asAuthor = decisions.map((d) => ({ ...d, confirmed: "a" }));
  expect(openItems(doc, { design: { ...design, decisions: asAuthor } })).toEqual({ threads: 0, decide: 0, questions: 0 });
  expect(openItems(doc, { design })).toEqual({ threads: 0, decide: 0, questions: 0 });
  const reviewerOnly = { ...decisions[0], confirmed: "b", votes: { b: ["reviewer"] } };
  expect(openItems(doc, { design: { ...design, decisions: [reviewerOnly, ...decisions.slice(1)] } }))
    .toEqual({ threads: 0, decide: 1, questions: 0 });
});

it("the list pins Needs you on top and groups the rest by folder as repo / folder, newest first, saying how many are above", () => {
  const folders = placedFolders([
    { scope: TEAM, folders: [{ id: "eng", name: "Engine", visibility: "shared", repo: "/src/pawdelta" }, { id: "sec", name: "Security", visibility: "shared", repo: "/src/pawdelta" }] },
  ] as FolderGroup[]);
  const docs: AnalysisDoc[] = [
    { id: "cloud", updated_at: 90 }, { id: "outbox", updated_at: 50 }, { id: "sandbox", updated_at: 70 }, { id: "loose", updated_at: 95 },
  ];
  const records = new Map<string, DesignRecord>([
    ["cloud", inFolder(TEAM, "eng")], ["outbox", inFolder(TEAM, "eng")], ["sandbox", inFolder(TEAM, "sec")],
  ]);
  const queue = docQueue([{ kind: "review_requested", reason: "r", doc: "cloud" }]);
  const groups = groupDocs(docs, "folder", queue, records, folders, [{ name: "pawdelta", repo_root: "/src/pawdelta" }]);
  expect(groups.map((g) => [g.label, g.docs.map((d) => d.id), g.above])).toEqual([
    ["Needs you", ["cloud"], 0],
    ["pawdelta / Engine", ["outbox"], 1],          // placed by its newest design, the one pinned above
    ["pawdelta / Security", ["sandbox"], 0],
    ["Not in a folder", ["loose"], 0],             // last, however new
  ]);
  expect(groupDocs(docs, "none", queue, records, folders).map((g) => g.docs.map((d) => d.id))).toEqual([["cloud"], ["loose", "sandbox", "outbox"]]);
});

/* A plan the Library holds as several documents (earlier approvals each left a copy), and one that isn't a plan. */
const ofPlan = (id: string, plan: string, updated_at: number, latest_version?: number): AnalysisDoc =>
  ({ id, updated_at, latest_version, source: { kind: "goal", ref: plan } });
const versions = (...states: ("asking" | "approved" | "archived" | "withdrawn")[]) =>
  states.map((state, i) => ({ version: i + 1, rev: i + 1, state }));

it("the Library has one row per plan, at its latest version, and counts it once", () => {
  const docs: AnalysisDoc[] = [
    ofPlan("cloud-1", "v_cloud", 100, 1), ofPlan("cloud-2", "v_cloud", 200, 2), ofPlan("cloud-3", "v_cloud", 300, 2),   // 2 and 3 tie on version: the newer wins
    ofPlan("outbox", "v_outbox", 150),
    { id: "analysis", updated_at: 50, source: { kind: "task", ref: "feat/x" } },                                        // not a plan: kept as is
    { id: "analysis-2", updated_at: 40, source: { kind: "task", ref: "feat/x" } },                                      // same ref, still not a plan
  ];
  const records = new Map<string, DesignRecord>([
    ["cloud-1", { design: { versions: versions("archived"), latest_version: 1 } }],
    ["cloud-2", { design: { versions: versions("archived", "approved"), latest_version: 2 } }],
    ["cloud-3", { design: { versions: versions("archived", "approved"), latest_version: 2 } }],
  ]);
  expect(latestRows(docs, records).map((d) => d.id)).toEqual(["cloud-3", "outbox", "analysis", "analysis-2"]);
  expect(groupDocs(docs, "none", docQueue([]), records, []).flatMap((g) => g.docs.map((d) => d.id))).toEqual(["cloud-3", "outbox", "analysis", "analysis-2"]);
  expect(stageCounts(docs, docQueue([]), records).drafting).toBe(4);
  // The list's own `latest_version` ranks documents before any detail is read.
  expect(latestRows(docs.slice(0, 3)).map((d) => d.id)).toEqual(["cloud-3"]);
});

it("shows the active approval number and keeps earlier versions archived, newest first", () => {
  const doc = ofPlan("p", "v_p", 1);
  const withVersions = (...states: Parameters<typeof versions>) => ({ design: { versions: versions(...states), latest_version: states.length } }) as DesignRecord;
  expect(versionLine(doc, withVersions("archived", "archived", "asking"))).toMatchObject({ latest: 3, newerPending: false, archived: [{ version: 2 }, { version: 1 }] });
  // A withdrawn ask never became a version anyone read: it is not shown as one.
  expect(versionLine(doc, withVersions("archived", "withdrawn", "approved")).archived.map((v) => v.version)).toEqual([1]);
  const sentBack = { design: { latest_version: 2, versions: versions("archived", "approved", "withdrawn", "withdrawn") } } as DesignRecord;
  expect(versionLine({ ...doc, latest_version: 4 }, sentBack)).toMatchObject({ latest: 2, newerPending: false, archived: [{ version: 1 }] });
  expect(versionLine({ ...doc, latest_version: 2 }, withVersions("withdrawn", "withdrawn"))).toMatchObject({ latest: null, archived: [] });
  expect(versionLine(doc, { design: null })).toEqual({ latest: null, newerPending: false, archived: [] });
  expect(versionLine(doc, withVersions("asking")).archived).toEqual([]);
  // The list says Version 3 but the detail read stops at 2.
  expect(versionLine({ ...doc, latest_version: 3 }, withVersions("archived", "approved"))).toMatchObject({ latest: 2, newerPending: true });
  expect(versionLine({ ...doc, latest_version: 2 }, withVersions("archived", "approved")).newerPending).toBe(false);
  // Before any detail, the list's own number is the version.
  expect(versionLine({ ...doc, latest_version: 4 }, undefined)).toMatchObject({ latest: 4, newerPending: false });
  // The author's reader opens local approval numbers, even when the Library counts differently.
  const local = { ...doc, latest_version: 7, local_versions: [{ version: 6, rev: 7 }, { version: 5, rev: 6 }] };
  expect(versionLine(local, { design: { latest_version: 7, versions: [] } })).toEqual({
    latest: 6, newerPending: false, archived: [{ version: 5, rev: 6, state: "archived" }],
  });
  // A handed-off copy uses the Library's newer approval and history instead of stale local versions.
  const handedOff: DesignRecord = {
    design: {
      latest_version: 7,
      versions: [
        { version: 5, rev: 6, state: "archived" },
        { version: 6, rev: 7, state: "archived" },
        { version: 7, rev: 8, state: "approved" },
      ],
      ownership: { author: { id: "u_author" }, owner: { id: "u_teammate" }, can: {} },
    },
  };
  expect(versionLine(local, handedOff)).toEqual({
    latest: 7,
    newerPending: false,
    archived: [
      { version: 6, rev: 7, state: "archived" },
      { version: 5, rev: 6, state: "archived" },
    ],
  });
  // The author still holding the build doesn't undo the plan handoff.
  const ownership = owned("claimed");
  ownership.owner.id = "u_teammate";
  expect(versionLine(local, { design: { ...handedOff.design, ownership } }).latest).toBe(7);
});

it("a teammate building the author's plan keeps local-only archives alongside Library versions", () => {
  const ownership = owned("claimed");
  ownership.build.by = { id: "u_builder", name: "Lee" };
  const record: DesignRecord = { design: { ownership, latest_version: 4, versions: [
    { version: 2, rev: 3, state: "archived" }, { version: 4, rev: 6, state: "approved" },
  ] } };
  // Local revision 3 and Library revision 3 are different texts.
  const doc = { ...ofPlan("p", "v_p", 1), latest_version: 4,
    local_versions: [{ version: 4, rev: 6 }, { version: 2, rev: 3 }, { version: 1, rev: 3 }] };
  expect(versionLine(doc, record).archived.map(v => v.version)).toEqual([2, 1]);
  // The list predates the Library's new approval.
  expect(versionLine({ ...doc, local_versions: doc.local_versions.slice(1) }, record))
    .toMatchObject({ latest: 4, archived: [{ version: 2, rev: 3 }] });
  // Matching numbers alone don't establish that this is the same history.
  const stale = doc.local_versions.map(v => v.version === 2 ? { ...v, rev: 2 } : v);
  expect(versionLine({ ...doc, local_versions: stale }, record).archived).toEqual([
    { version: 2, rev: 3, state: "archived" },
  ]);
});

it("a read detail's local numbers replace the list row's, its having none included", async () => {
  const doc = { ...ofPlan("p", "v_p", 1), latest_version: 8, local_versions: [{ version: 6, rev: 7 }, { version: 5, rev: 6 }] };
  const design = { latest_version: 8, versions: [7, 8].map((version) => ({ version, rev: version + 1, state: "archived" as const })) };
  const records = await loadRecords({ doc: async () => ({ design }) as never }, [doc]);
  expect(versionLine(doc, records.get(doc.id))).toMatchObject({ latest: 8, archived: [{ version: 7 }] });
  // Copies of one plan are ranked by Library numbers, not by the local ones a detail carries.
  const copies = [doc, { ...ofPlan("older", "v_p", 2), latest_version: 7 }];
  expect(latestRows(copies, new Map([[doc.id, { design, local_versions: doc.local_versions }]])).map((d) => d.id)).toEqual(["p"]);
  // A copy numbered only on this computer never beats one the Library numbered.
  const shared = { ...ofPlan("shared", "v_p", 1), latest_version: 1 };
  const localOnly = { ...ofPlan("local", "v_p", 2), local_versions: [{ version: 3, rev: 3 }] };
  expect(latestRows([localOnly, shared]).map((d) => d.id)).toEqual(["shared"]);
});

it("the sidebar groups folders by the repo each was made for, newest first, and folders of an unknown repo by their scope", () => {
  const groups = [
    { scope: ME, folders: [{ id: "rel", name: "Releases", visibility: "private", repo: "/src/brindle" }, { id: "fld_default", name: "Designs", visibility: "private", repo: null }] },
    { scope: TEAM, folders: [{ id: "eng", name: "Engine", visibility: "shared", repo: "/src/pawdelta", created_at: 1 }, { id: "app", name: "Desktop app", visibility: "shared", repo: "/src/pawdelta", created_at: 2 }] },
  ] as FolderGroup[];
  const docs: AnalysisDoc[] = [{ id: "a", updated_at: 100 }, { id: "b", updated_at: 40 }, { id: "c", updated_at: 60 }];
  const records = new Map<string, DesignRecord>([["a", inFolder(TEAM, "eng")], ["b", inFolder(ME, "rel")], ["c", inFolder(TEAM, "eng")]]);
  const tree = folderTree(placedFolders(groups), docs, records, [{ name: "brindle", repo_root: "/src/brindle" }]);
  expect(tree.map((t) => [t.label, t.count, t.folders.map((f) => [f.name, f.count, f.private])])).toEqual([
    ["pawdelta", 2, [["Engine", 2, false], ["Desktop app", 0, false]]],
    ["brindle", 1, [["Releases", 1, true]]],
    ["My folders", 0, [["Designs", 0, true]]],
  ]);
});

it("the list's and board's work item is the design's own item with the tracker's state; a failed read leaves it empty", async () => {
  const doc = (id: string) => ({ id }) as AnalysisDoc;
  const detail = { design: null, tasks: [], threads: [], decisions: [], verdict: null };
  const epic = { link_id: "wl_1", tracker: "azure_devops", key: "4810", display: "AB#4810", target: { kind: "design" }, state: "Active", done: false } as const;
  const base = { doc: async () => detail as never };
  const withItems = await loadRecords({ ...base, libraryWorkItems: async () => ({ items: { a: { epic, done: 2, total: 3 } } }) }, [doc("a"), doc("b")]);
  expect(withItems.get("a")?.work_item).toMatchObject({ key: "AB#4810", state: "Active", tone: "active" });
  expect(withItems.get("b")?.work_item).toBeUndefined();
  const failed = await loadRecords({ ...base, libraryWorkItems: async () => { throw new Error("offline"); } }, [doc("a")]);
  expect(failed.get("a")).toBeDefined();
  expect(failed.get("a")?.work_item).toBeUndefined();
});

it("a design the daemon stops listing on a later page (refused since) loses the item an earlier page gave it", async () => {
  const epic = { link_id: "wl", tracker: "azure_devops", key: "1", display: "AB#1", target: { kind: "design" }, state: "New" } as const;
  const pages = [
    { items: { a: { epic, done: 0, total: 0 }, b: { epic, done: 0, total: 0 } }, remaining: ["b"] },     // b was cached, due a read
    { items: { }, remaining: [] },                                                                         // the read of b was refused
  ];
  const got = await loadWorkItems(async () => pages.shift() as never, ["a", "b"]);
  expect(Object.keys(got)).toEqual(["a"]);
});

it("work items of a listing longer than one request are all asked for, the daemon's few reads at a time", async () => {
  const docs = Array.from({ length: 120 }, (_, n) => ({ id: `d${n}` }) as AnalysisDoc);
  const epic = { link_id: "wl", tracker: "azure_devops", key: "1", display: "AB#1", target: { kind: "design" }, state: "New" } as const;
  const unread = new Set(docs.map((d) => d.id));
  const asked: number[] = [];
  const libraryWorkItems = async (ids: string[]) => {
    asked.push(ids.length);
    if (ids.length > 50) throw new Error("too many");
    const now = ids.filter((id) => unread.has(id)).slice(0, 10);          // the daemon reads ten, names the rest
    now.forEach((id) => unread.delete(id));
    return { items: Object.fromEntries(ids.filter((id) => !unread.has(id)).map((id) => [id, { epic, done: 0, total: 0 }])), remaining: ids.filter((id) => unread.has(id)) };
  };
  const got = await loadRecords({ doc: async () => ({ design: null, tasks: [], threads: [], decisions: [], verdict: null }) as never, libraryWorkItems }, docs);
  expect([...got.values()].filter((r) => r.work_item?.key === "AB#1")).toHaveLength(120);
  expect(Math.max(...asked)).toBeLessThanOrEqual(50);
});

// Team chat r2: the stored order of a board column (docs/design/team-chat/spec.md, sections 2 and 5.6).
describe("board order", () => {
  it("r2 a card moved within its column keeps its place after reload and a drop on another column is refused", () => {
    const order: ChatOrderDTO = { columns: { drafting: ["a", "b", "c"], in_review: ["d"], approved: [] }, version: 3 };
    const moved = moveCard(order, "c", "drafting", "drafting", 0);
    expect(moved?.columns?.drafting).toEqual(["c", "a", "b"]);
    const saved = JSON.parse(JSON.stringify(moved)) as ChatOrderDTO;       // what a reload reads back
    const docs = ["a", "b", "c"].map((id) => ({ id }) as AnalysisDoc);
    expect(orderedColumn(docs, saved.columns!.drafting!).map((d) => d.id)).toEqual(["c", "a", "b"]);
    expect(moveCard(order, "a", "drafting", "in_review", 0)).toBeNull();
  });

  it("r2 a move on a filtered board keeps the cards the filter hides where they were", () => {
    const order: ChatOrderDTO = { columns: { drafting: ["a", "h1", "b", "h2", "c"], in_review: ["d"], approved: [] }, version: 3 };
    // The filter shows a, b and c; c moves to the top of what is drawn.
    expect(moveCard(order, "c", "drafting", "drafting", 0, ["a", "b", "c"])?.columns?.drafting).toEqual(["c", "a", "h1", "b", "h2"]);
  });

  it("r2 the board's order is a channel that links this repository, never the last one opened for another", () => {
    const convs: Record<string, ChatConvDTO> = {
      "c-billing": { conv: "c-billing", type: "channel", name: "billing", links: [{ address: "github.com/acme/billing", repo_root: "/src/billing" }] },
      "c-search": { conv: "c-search", type: "channel", name: "search", links: [{ address: "github.com/acme/search", repo_root: "/src/search" }] },
    };
    const order = ["c-billing", "c-search"];
    const forSearch = boardChannels(convs, order, "/src/search");
    expect(forSearch.map((c) => c.conv)).toEqual(["c-search"]);
    // #billing was opened last, but the Library is search's: its order is #search's.
    expect(boardChannel(null, null, "c-billing", forSearch)).toBe("c-search");
    // A repository no channel links: no order at all.
    expect(boardChannel(null, null, "c-billing", boardChannels(convs, order, "/src/docs"))).toBeNull();
  });

  it("r2 a channel picked in the switcher stops counting once the Library is another repository's", () => {
    const convs: Record<string, ChatConvDTO> = {
      "c-a1": { conv: "c-a1", type: "channel", name: "a1", links: [{ address: "github.com/acme/a", repo_root: "/src/a" }] },
      "c-a2": { conv: "c-a2", type: "channel", name: "a2", links: [{ address: "github.com/acme/a", repo_root: "/src/a" }] },
      "c-b": { conv: "c-b", type: "channel", name: "b", links: [{ address: "github.com/acme/b", repo_root: "/src/b" }] },
    };
    const order = ["c-a1", "c-a2", "c-b"];
    // In repository A the person picks #a2.
    expect(boardChannel("c-a2", null, null, boardChannels(convs, order, "/src/a"))).toBe("c-a2");
    // The sidebar then picks repository B: #a2 no longer orders this board, B's own channel does.
    expect(boardChannel("c-a2", null, null, boardChannels(convs, order, "/src/b"))).toBe("c-b");
  });

  it("r2 a Library with no repository shows no channel's order, unless opened from that channel", () => {
    const convs: Record<string, ChatConvDTO> = {
      "c-billing": { conv: "c-billing", type: "channel", name: "billing", links: [{ address: "github.com/acme/billing", repo_root: "/src/billing" }] },
    };
    expect(boardChannel(null, null, "c-billing", boardChannels(convs, ["c-billing"], undefined))).toBeNull();
    expect(boardChannel(null, "c-billing", null, boardChannels(convs, ["c-billing"], undefined))).toBe("c-billing");
  });
});
