import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { useContext } from "react";
import { expect, it, vi } from "vitest";
import { DaemonClient } from "../../../api/client";
import { BASE_URL, FakeDaemon, TOKEN } from "../../../test/fakeDaemon";
import { connectDaemon, inTestContext } from "../../../test/harness";
import { LibraryDesign } from "./LibraryDesign";
import { VisualLinkContext } from "./link";

vi.mock("./PlanReader", () => ({
  PlanReader() {
    const open = useContext(VisualLinkContext)!;
    return <button onClick={() => open("v_other")}>Diagram</button>;
  },
}));

it("opens a linked visual outside the Library plan's session and returns to the plan", async () => {
  const daemon = new FakeDaemon();
  const plan = { id: "v_plan", session: "sup1", title: "Plan", by: "supervisor", kind: "plan" as const,
    rev: 1, answer: null, kept: false, unread: false, created_at: 1 };
  daemon.visualRows.push(plan);
  const other = { ...plan, id: "v_other", session: "sup2", kind: "visual", title: "Diagram from elsewhere" };
  let status = 404;
  const client = new DaemonClient({ baseUrl: BASE_URL, token: TOKEN, fetch: async (input, init) => {
    if (String(input).endsWith("/visuals/v_other/linked?session=sup1")) return status === 200 ? Response.json(other) : new Response(null, { status });
    if (String(input).endsWith("/visuals/v_other/r/1")) return new Response("<p>Diagram</p>");
    return daemon.fetch(input, init);
  } });
  render(inTestContext(<LibraryDesign client={client} docId={plan.id} draft={{ session: plan.session, repo: "repo" }} onBack={() => {}} />, connectDaemon(daemon, client)));
  fireEvent.click(await screen.findByRole("button", { name: "Diagram" }));
  await waitFor(() => expect(screen.getByTestId("visual-reader").querySelector('[data-state="unavailable"]')).toBeTruthy());
  fireEvent.click(screen.getByTestId("visual-back"));
  status = 500;
  fireEvent.click(screen.getByRole("button", { name: "Diagram" }));
  expect(await screen.findByRole("alert")).toBeTruthy();
  fireEvent.click(screen.getByTestId("visual-back"));
  status = 200;
  fireEvent.click(screen.getByRole("button", { name: "Diagram" }));
  expect(await screen.findByRole("heading", { name: other.title })).toBeTruthy();
  fireEvent.click(screen.getByTestId("visual-back"));
  expect(screen.getByRole("button", { name: "Diagram" })).toBeTruthy();
});
