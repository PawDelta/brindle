import { cleanup, fireEvent, render, screen, within } from "@testing-library/react";
import { afterEach, expect, it } from "vitest";
import { DaemonClient, type Plan, type VisualDTO } from "../../api/client";
import { AppRoot } from "../../components/AppRoot";
import { LibraryDesign } from "../Session/Visuals/LibraryDesign";
import { DocsView } from "./DocsView";

afterEach(() => {
  cleanup();
  localStorage.removeItem("brindle.library.view");
});

it("lists a local draft in its repo and opens the plan reader with Share expanded", async () => {
  const repo = "/src/payments";
  const plan: Plan = {
    id: "v_checkout", title: "Checkout rollout", session: "boss", rev: 1, state: "open",
    created_at: 1, queued: 0, markdown: "", lede: "Update the checkout flow.", decisions: [], split: [],
    sections: [{ id: "rollout", title: "Rollout", markdown: "Start with one region." }],
  };
  const visual: VisualDTO = { id: plan.id, title: plan.title, session: plan.session, kind: "plan", by: "boss", rev: 1, kept: false, unread: false, created_at: 1 };
  const client = new DaemonClient({ baseUrl: "http://daemon.test", token: "t", fetch: async (input) => {
    const url = new URL(String(input));
    switch (url.pathname) {
      case "/v1/analysis-docs":
        return Response.json({ docs: url.searchParams.get("drafts") === "true" ? [
          { doc_id: plan.id, kind: "design", title: plan.title, draft: { repo, session: plan.session } },
          { doc_id: "v_other", kind: "design", title: "Another draft", draft: { repo: "/src/another", session: "other" } },
        ] : [] });
      case "/v1/sessions/boss/visuals": return Response.json([visual]);
      case `/v1/plans/${plan.id}`: return Response.json(plan);
      case "/v1/analysis-docs/scopes": return Response.json({ scopes: [] });
      case "/v1/library/folders": return Response.json({ scopes: [] });
      case "/v1/library/people": return Response.json({ people: [] });
      default: return Response.json({}, { status: 404 });
    }
  } });
  render(<AppRoot><DocsView client={client} inRepo={repo} repos={[{ name: "Payments", repo_root: repo }]}
    designReader={(id, title, onBack, place, options) => <LibraryDesign key={id} client={client} docId={id} title={title} repo={place} onBack={onBack} {...options} />}
  /></AppRoot>);

  const folder = await screen.findByRole("region", { name: "Payments" });
  const row = within(folder).getByRole("listitem");
  expect(row.dataset.doc).toBe(plan.id);
  expect(row.dataset.stage).toBe("drafting");
  expect(row.querySelector('[data-field="shared-with"]')?.textContent).toBe("Only me");
  expect(screen.queryByText("Another draft")).toBeNull();

  fireEvent.click(screen.getByRole("button", { name: "Board" }));
  const drafting = screen.getByRole("region", { name: "Drafting" });
  expect(within(drafting).getByRole("button", { name: /Checkout rollout/ })).toBeTruthy();
  fireEvent.click(screen.getByRole("button", { name: "List" }));

  fireEvent.click(within(screen.getByRole("region", { name: "Payments" })).getByRole("button", { name: "Share" }));
  const reader = await screen.findByTestId("plan-reader");
  expect(await within(reader).findByRole("complementary", { name: "Share" })).toBeTruthy();
  expect(within(reader).getByRole("button", { name: "Share" }).getAttribute("aria-expanded")).toBe("true");
});
