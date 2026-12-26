import { join } from "node:path";
import { expect, test } from "@playwright/test";
import { drive, open, type Who } from "./library-journey";

const people = ["owner", "member"] as const;
const sessions: Partial<Record<Who, Awaited<ReturnType<typeof open>>>> = {};
const page = (who: Who) => sessions[who]!.page;
const panel = (who: Who) => page(who).getByTestId("plans-panel");
const parts = (who: Who) => panel(who).getByTestId("plan-parts");
const part = (who: Who, id: string) => parts(who).locator(`[data-part="${id}"]`);
const take = (who: Who, id: string) => part(who, id).locator('[data-action="take-part"]');
const messages = (who: Who) => page(who).getByRole("log", { name: "Messages" });
const screenshots = process.env.BRINDLE_PLAN_PARTS_SCREENSHOTS;

let plan: { doc: string; title: string };

async function capture(step: string) {
  for (const who of people) {
    const info = test.info();
    const name = `${info.project.name}-${step}-${who}.png`;
    await page(who).screenshot({ path: screenshots ? join(screenshots, name) : info.outputPath(name) });
  }
}

async function takePart(who: Who, id: string) {
  await take(who, id).click();
  for (const viewer of people) await expect(part(viewer, id)).toHaveAttribute("data-holder", who);
}

// The scripted CLI can receive the brief. Complete the cards through the engine's normal
// completion and progress reporting, which pushes the commit and sends it to the real server.
const complete = (who: Who, id: string) => drive("plan-parts/complete", { who, doc: plan.doc, part: id });

// The same plan, channel and two pages carry through all five steps.
test.describe.configure({ mode: "serial" });

test.beforeAll(async ({ browser }) => {
  const { conv } = await drive<{ conv: string }>("channel", { name: "plan-parts" });
  plan = await drive("plan-parts/plan", { title: "Migrate the index" });
  for (const who of people) {
    sessions[who] = await open(browser, who);
    const p = page(who);
    await p.getByTestId("chat-groups").locator(`button[data-conv="${conv}"]`).click();
    await p.getByTestId("channel-header").getByRole("button", { name: "Plans", exact: true }).click();
    await expect(panel(who)).toBeVisible();
  }
});

test.afterAll(async () => {
  for (const who of people) await sessions[who]?.context.close();
});

test("UC-36, UC-38 [channel, library-link] attaching an approved plan brings all three parts into both open Plans panels", async () => {
  for (const who of people) {
    const plans = panel(who);
    // The picker lists the plan only after this panel has read its Library record.
    await plans.getByRole("button", { name: "Link a plan", exact: true }).click();
    const picker = plans.getByRole("combobox", { name: "Plan to link" });
    await expect(picker.locator(`option[value="${plan.doc}"]`)).toHaveCount(1);
    await picker.press("Escape");
    await expect(picker).toHaveCount(0);
    await expect(plans.getByText(plan.title, { exact: true })).toHaveCount(0);
  }
  const owner = page("owner");
  await owner.getByRole("button", { name: "Add to message" }).click();
  await owner.getByRole("button", { name: "Link a Library document" }).click();
  await owner.getByRole("combobox", { name: "Library document to link" }).selectOption(plan.doc);
  await expect(owner.getByTestId("library-linked")).toHaveAttribute("data-doc", plan.doc);
  const draft = owner.getByTestId("composer").locator("textarea");
  await draft.fill("Let's build the index together.");
  await draft.press("Enter");

  for (const who of people) {
    const attachment = messages(who).getByTestId("chat-library-card").filter({ hasText: plan.title });
    await expect(attachment).toHaveAttribute("data-doc", plan.doc);
    await panel(who).getByRole("button", { name: plan.title, exact: true }).click();
    await expect(parts(who).locator("[data-part]")).toHaveCount(3);
    await expect(part(who, "reader").locator('[data-waits-on="schema"]')).toBeVisible();
  }
  await capture("01-attached");
});

test("UC-50 [channel] each person takes a different part and sees who holds the other part", async () => {
  await takePart("owner", "docs");
  await takePart("member", "schema");
  const others = [{ viewer: "owner", id: "schema", name: /member/i },
    { viewer: "member", id: "docs", name: /owner/i }] as const;
  for (const { viewer, id, name } of others) {
    await expect(part(viewer, id).locator('[data-field="part-holder"]')).toContainText(name);
    await expect(take(viewer, id)).toHaveCount(0);
  }
  await capture("02-taken");
});

test("UC-48, UC-49 [channel] the owner offers their part and both plans show the member holding it after acceptance", async () => {
  const offered = part("owner", "docs");
  await offered.getByRole("button", { name: "Ask a teammate", exact: true }).click();
  const picker = offered.getByRole("radiogroup", { name: "Teammate to ask" });
  await picker.locator("label").filter({ has: page("owner").locator('input[value="member"]') }).click();
  await offered.getByRole("button", { name: "Ask", exact: true }).click();
  const request = (who: Who) => messages(who).getByTestId("work-request").filter({ hasText: "Document the migration" });
  await expect(request("member")).toHaveAttribute("data-state", "submitted");
  await request("member").getByRole("button", { name: "Accept", exact: true }).click();
  for (const who of people) {
    await expect(request(who)).toHaveAttribute("data-state", "completed");
    await expect(part(who, "docs")).toHaveAttribute("data-holder", "member");
  }
  await capture("03-handed-over");
});

test("UC-50 [channel] the dependency finishing makes the waiting part ready for its holder", async () => {
  await takePart("owner", "reader");
  for (const who of people) await expect(part(who, "reader").locator('[data-waits-on="schema"]')).toBeVisible();
  await complete("member", "schema");
  for (const who of people) {
    await expect(part(who, "schema")).toHaveAttribute("data-state", "merged");
    await expect(part(who, "reader")).toHaveAttribute("data-holder", "owner");
    await expect(part(who, "reader").locator('[data-field="part-state"]')).toHaveText("Ready to start");
  }
  await capture("04-ready");
});

test("UC-45 [channel, backlog] finishing the remaining parts ships the same plan for both people", async () => {
  await complete("owner", "reader");
  for (const who of people) await expect(part(who, "reader")).toHaveAttribute("data-state", "merged");
  await complete("member", "docs");
  for (const who of people) {
    await expect(panel(who).getByText("1 shipped", { exact: true })).toBeVisible();
    await panel(who).getByRole("button", { name: "Board", exact: true }).click();
    const shipped = page(who).getByTestId("library-board").locator('[data-column="shipped"]');
    const card = shipped.locator(`[data-card="${plan.doc}"]`);
    await expect(card).toContainText(plan.title);
    await card.locator(`button[data-doc="${plan.doc}"]`).click();
    const finished = page(who).getByTestId("board-task-window").getByTestId("plan-parts");
    await expect(finished.locator('[data-part][data-state="merged"]')).toHaveCount(3);
  }
  await capture("05-shipped");
});
