import { expect, it } from "vitest";
import type { AnalysisDoc, DocHistoryEntry } from "../../api/client";
import type { DesignRecord } from "../Library/libraryStages";
import { channelPlanLinks, groupChannelPlans, showsChannelPlan, type ChannelPlanGroups, type ChannelPlansInput } from "./channelPlans";

it("uses the first applicable group for the channel's visible plans", () => {
  const now = 1_800_000_000;
  const day = 86_400;
  const team = { kind: "group", id: "search" };
  const company = { kind: "org", id: "acme" };
  const privateScope = { kind: "user", id: "me" };
  const reviewer = { sub: "reviewer", required: true };
  const build = (age: number, id = "teammate"): DesignRecord => ({
    design: { ownership: {
      author: { id }, owner: { id, since: now - 7 * day }, can: {},
      build: { by: { id }, state: "building", rev: 1, at: now - 7 * day, last_heard: now - age * day },
    } },
  });
  const review: DesignRecord = { design: { reviewers: [reviewer], rev: 1 } };
  const approved: DesignRecord = { verdict: { approved: true } };
  const shipped: DesignRecord = { plan_phase: "shipped" };
  const returned: DocHistoryEntry = { id: "return", kind: "changes", actor: "reviewer", at: now - 5 * day, rev: 1, version: 1 };
  const rows: [string, Partial<AnalysisDoc>, DesignRecord | undefined, keyof ChannelPlanGroups | null][] = [
    ["question", {}, build(6, "me"), "waiting"],
    ["approval", {}, review, "waiting"],
    ["required-me", {}, { design: { reviewers: [{ sub: "me", required: true }], rev: 1 } }, "waiting"],
    ["my-return", { created_by: "me" }, review, "waiting"],
    ["return", {}, review, "stuck"],
    ["quiet-mine", {}, build(1, "me"), "stuck"],
    ["review-overdue", { created_at: now - 3 * day }, review, "stuck"],
    ["building", {}, build(0.5), "building"],
    ["review", {}, review, "review"],
    ["new-version", {}, { design: { ...review.design, rev: 2 } }, "review"],
    ["approved", {}, approved, "approved"],
    ["draft", {}, {}, "drafting"],
    ["shipped", { updated_at: now - 13 * day }, shipped, "shipped"],
    ["old-shipped", { updated_at: now - 14 * day }, shipped, null],
    ["company-repo", { scope: company, plan_repo: "/search" }, approved, "approved"],
    ["company-linked", { scope: company }, {}, "drafting"],
    ["company-unrelated", { scope: company, plan_repo: "/other" }, approved, null],
    ["other-org", { scope: { ...company, id: "other" }, plan_repo: "/search" }, approved, null],
    ["private-linked", { scope: privateScope }, {}, "drafting"],
    ["private-without-access", { scope: privateScope }, {}, null],
    ["private-repo", { scope: privateScope, plan_repo: "/search" }, shipped, null],
    ["other-team", { scope: { ...team, id: "other" }, plan_repo: "/search" }, {}, null],
    ["shared-into-team", { scope: privateScope }, { shared_with: [team] }, "review"],
    ["listed-team", { scope: privateScope, scopes: [team] }, {}, "drafting"],
    ["local-copy", { local_only: true }, build(5), null],
    ["linked-without-access", {}, approved, "unavailable"],
    ["listed-without-detail", {}, undefined, "unavailable"],
  ];
  const docs = rows.map(([id, fields]): AnalysisDoc => ({
    id, title: id, kind: "plan", scope: team, created_by: "teammate", created_at: now - day, ...fields,
  }));
  const records = new Map(rows.flatMap(([id, , record]) => record ? [[id, record]] : []));
  const input: ChannelPlansInput = {
    channel: { links: [{ address: "github.com/acme/search", repo_root: "/search" }] },
    teamIds: new Set(["search"]),
    ...channelPlanLinks([{ seq: 1, library: [
      { doc: "company-linked", access: true }, { doc: "private-linked", access: true },
      { doc: "private-without-access", access: false }, { doc: "linked-without-access", access: false },
    ] }]),
    org: "acme",
    docs, records, me: "me", now,
    queue: new Map([["approval", "review"]]),
    history: new Map(["return", "my-return", "new-version"].map((id) => [id, [returned]])),
    questionDocIds: new Set(["question", "private-repo"]),
  };
  const groups = groupChannelPlans(input);
  for (const [group, docs] of Object.entries(groups)) {
    const expected = rows.filter((row) => row[3] === group).map(([id]) => id);
    if (group === "shipped") expect(docs).toBe(expected.length);
    else expect((docs as AnalysisDoc[]).map((doc) => doc.id).sort()).toEqual(expected.sort());
  }
  expect(groups.stuck.map((doc) => doc.id)).toEqual(["return", "review-overdue", "quiet-mine"]);
  const withoutTeamIds = { ...input, teamIds: new Set<string>() };
  expect(docs.filter((doc) => showsChannelPlan(doc, records.get(doc.id), withoutTeamIds)).map((doc) => doc.id))
    .toEqual(["company-repo", "company-linked", "private-linked"]);
});
