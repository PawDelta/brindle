import { inTestStore } from "../../../test/harness";
import { act, cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, expect, it } from "vitest";
import { DaemonError, type RevisionRequest } from "../../../api/client";
import { createAppStore } from "../../../store/store";
import { PlanRevisionRequest } from "./PlanRevisionRequest";

afterEach(cleanup);

const asked: RevisionRequest = {
  id: "r_1", plan_id: "v_1", title: "Org presets", version: 2, rev: 5, state: "open", requested_at: 1,
  reason: "The API can't filter by org.", note: null,
};

it("brings back the kept note when an accepted request has to be answered again", async () => {
  const notes: string[] = [];
  const client = {
    planRevisionRequests: async () => [{ ...asked, note: "Add an org filter." }],
    resolvePlanRevisionRequest: async (_root: string, _asked: RevisionRequest, _accept: boolean, note: string) => {
      notes.push(note);
      return { accepted: true, plan_id: "v_1", version: 2, draft_rev: 6 };
    },
  };
  const { container } = render(inTestStore(<PlanRevisionRequest client={client} root="boss" />, createAppStore()));
  await act(async () => undefined);
  const box = screen.getByRole<HTMLTextAreaElement>("textbox");
  expect(box.value).toBe("Add an org filter.");
  await act(async () => { fireEvent.click(container.querySelector("[data-answer=accept]")!); });
  fireEvent.change(box, { target: { value: "" } });       // cleared: the kept note must not come back
  await act(async () => { fireEvent.click(container.querySelector("[data-answer=accept]")!); });
  expect(notes).toEqual(["Add an org filter.", ""]);
});

it("keeps the feedback available when the plan is busy", async () => {
  const answers: unknown[][] = [];
  let reachable = false;
  let open = true;
  const client = {
    planRevisionRequests: async () => (open ? [asked] : []),
    resolvePlanRevisionRequest: async (...answer: [string, RevisionRequest, boolean, string]) => {
      answers.push(answer);
      if (!reachable) throw new DaemonError("plan_busy", "An edit is in progress", 409);
      open = false;
      return { accepted: true, plan_id: "v_1", version: 2, draft_rev: 6 };
    },
  };
  const { container } = render(inTestStore(<PlanRevisionRequest client={client} root="boss" />, createAppStore()));
  await act(async () => undefined);
  const accept = () => act(async () => { fireEvent.click(container.querySelector("[data-answer=accept]")!); });

  expect(container.textContent).toContain(asked.reason);
  expect(container.querySelector("[data-answer=decline]")).not.toBeNull();
  expect(answers).toEqual([]);
  fireEvent.change(screen.getByRole("textbox"), { target: { value: "Add an org filter." } });

  await accept();
  expect(screen.getByRole("alert")).toBeTruthy();
  expect(screen.getByRole<HTMLTextAreaElement>("textbox").value).toBe("Add an org filter.");

  reachable = true;
  await accept();
  expect(answers).toEqual([["boss", asked, true, "Add an org filter."], ["boss", asked, true, "Add an org filter."]]);
  expect(container.textContent).toBe("");
});

it("shows the latest request after a stale answer, without carrying the note over", async () => {
  const next: RevisionRequest = { ...asked, id: "r_2", version: 3, rev: 7, reason: "The export format changed." };
  let shown = [asked];
  const client = {
    planRevisionRequests: async () => shown,
    resolvePlanRevisionRequest: async () => {
      shown = [next];
      throw new DaemonError("stale", "the plan has moved on", 409);
    },
  };
  const { container } = render(inTestStore(<PlanRevisionRequest client={client} root="boss" />, createAppStore()));
  await act(async () => undefined);
  fireEvent.change(screen.getByRole("textbox"), { target: { value: "Add an org filter." } });
  await act(async () => { fireEvent.click(container.querySelector("[data-answer=accept]")!); });

  expect(container.textContent).toContain(next.reason);
  expect(screen.getByRole("status")).toBeTruthy();
  expect(screen.queryByRole("alert")).toBeNull();
  expect(screen.getByRole<HTMLTextAreaElement>("textbox").value).toBe("");
  expect(container.querySelector<HTMLButtonElement>("[data-answer=accept]")!.disabled).toBe(false);
});

it("settles a pending answer after the person switched session and back", async () => {
  let fail!: () => void;
  // The other session's read stays in flight until the answer has failed, so it can't be dropped by it.
  const otherRead = new Promise<RevisionRequest[]>(() => undefined);
  const client = {
    planRevisionRequests: (root: string) => (root === "boss" ? Promise.resolve([asked]) : otherRead),
    resolvePlanRevisionRequest: () => new Promise<never>((_, reject) => { fail = () => reject(new Error("the Library can't be reached")); }),
  };
  const store = createAppStore();
  const { container, rerender } = render(inTestStore(<PlanRevisionRequest client={client} root="boss" />, store));
  await act(async () => undefined);
  await act(async () => { fireEvent.click(container.querySelector("[data-answer=accept]")!); });
  rerender(inTestStore(<PlanRevisionRequest client={client} root="other" />, store));
  await act(async () => { fail(); });
  rerender(inTestStore(<PlanRevisionRequest client={client} root="boss" />, store));
  await act(async () => undefined);

  expect(screen.getByRole("alert")).toBeTruthy();
  expect(container.querySelector<HTMLButtonElement>("[data-answer=accept]")!.disabled).toBe(false);
});

it("reads the request again when a snapshot recovers events that were missed", async () => {
  let shown: RevisionRequest[] = [];
  const client = {
    planRevisionRequests: async () => shown,
    resolvePlanRevisionRequest: async () => { throw new Error("not answered here"); },
  };
  const store = createAppStore();
  const { container } = render(inTestStore(<PlanRevisionRequest client={client} root="boss" />, store));
  await act(async () => undefined);
  shown = [asked];     // its event fell in a replay gap: only the snapshot says something changed
  await act(async () => { store.dispatch({ type: "snapshot", workspaces: [], inbox: [] }); });
  expect(container.textContent).toContain(asked.reason);
});

it("shows every plan's request, and answers the one that was pressed", async () => {
  const second: RevisionRequest = { ...asked, id: "r_2", plan_id: "v_2", title: "Exports", reason: "The format changed." };
  const answers: [string, string][] = [];
  const client = {
    planRevisionRequests: async () => [asked, second],
    resolvePlanRevisionRequest: async (_root: string, request: RevisionRequest, _accept: boolean, note: string) => {
      answers.push([request.id, note]);
      return { accepted: false, plan_id: request.plan_id, version: request.version, draft_rev: null };
    },
  };
  const { container } = render(inTestStore(<PlanRevisionRequest client={client} root="boss" />, createAppStore()));
  await act(async () => undefined);
  fireEvent.change(screen.getAllByRole("textbox")[0], { target: { value: "For the first." } });
  await act(async () => { fireEvent.click(container.querySelector('[data-request="r_2"] [data-answer=decline]')!); });
  expect(answers).toEqual([["r_2", ""]]);
});
