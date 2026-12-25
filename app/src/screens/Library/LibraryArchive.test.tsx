import { cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { useState } from "react";
import { afterEach, beforeEach, expect, it } from "vitest";
import { DaemonClient } from "../../api/client";
import { LibraryRail } from "../../components/LibraryRail";
import { useLibraryDocs } from "../../components/useLibraryDocs";
import type { Route } from "../../routes";
import { useLibraryChanges } from "../../store/libraryReader";
import { DocsView } from "../Knowledge/DocsView";
import { stageCounts } from "./libraryStages";

beforeEach(() => localStorage.setItem("brindle.library.view", "list"));
afterEach(() => {
  cleanup();
  localStorage.removeItem("brindle.library.view");
});

it("archives a shipped plan from its row and restores it from the Archived view", async () => {
  const plan = { doc_id: "saved", local_plan_id: "v_rollout", title: "Checkout rollout", kind: "design" };
  let archived = false;
  const client = new DaemonClient({ baseUrl: "http://daemon.test", token: "t", fetch: async (input, init) => {
    const url = new URL(String(input));
    switch (url.pathname) {
      case "/v1/analysis-docs":
        return Response.json({ docs: (url.searchParams.get("archived") === "1") === archived ? [{ ...plan, archived }] : [] });
      case "/v1/analysis-docs/saved":
        return Response.json({ id: plan.doc_id, plan_phase: "shipped", tasks: [{ id: "task", state: "merged" }] });
      case "/v1/plans/v_rollout/archive":
      case "/v1/plans/v_rollout/unarchive":
        if (init?.method !== "POST") return Response.json({}, { status: 405 });
        archived = url.pathname.endsWith("/archive");
        return Response.json({ plan_id: plan.local_plan_id, archived });
      default:
        return Response.json({}, { status: 404 });
    }
  } });
  function Library() {
    const [route, navigate] = useState<Route>({ screen: "knowledge" });
    const { docs, records } = useLibraryDocs(client, true, useLibraryChanges());
    if (route.screen !== "knowledge") throw new Error("Expected the Library route");
    return <>
      <LibraryRail route={route} navigate={navigate} onBack={() => undefined} docs={docs} records={records}
        counts={{ all: docs.length, stages: stageCounts(docs, new Map(), records) }} />
      <DocsView client={client} archived={route.archived} stage={route.stage} />
    </>;
  }
  render(<Library />);

  const rail = within(screen.getByTestId("library-rail"));
  const shipped = () => within(rail.getByRole("button", { name: /Shipped/ }));
  const all = () => within(rail.getByRole("button", { name: /All plans/ }));
  const row = () => screen.getByText(plan.title).closest("li");

  await waitFor(() => {
    expect(shipped().getByText("1")).toBeTruthy();
    expect(row()?.getAttribute("data-stage")).toBe("shipped");
  });
  fireEvent.click(within(row()!).getByRole("button", { name: "Archive" }));
  await waitFor(() => {
    expect(screen.queryByText(plan.title)).toBeNull();
    expect(shipped().queryByText("1")).toBeNull();
    expect(all().queryByText("1")).toBeNull();
  });

  fireEvent.click(rail.getByRole("button", { name: "Archived" }));
  await screen.findByText(plan.title);
  expect(row()?.hasAttribute("data-stage")).toBe(false);
  fireEvent.click(within(row()!).getByRole("button", { name: "Unarchive" }));
  await waitFor(() => expect(screen.queryByText(plan.title)).toBeNull());

  fireEvent.click(rail.getByRole("button", { name: /All plans/ }));
  await screen.findByText(plan.title);
  await waitFor(() => expect(shipped().getByText("1")).toBeTruthy());
});
