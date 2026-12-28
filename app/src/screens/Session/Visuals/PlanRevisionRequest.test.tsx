import { inTestStore } from "../../../test/harness";
import { act, cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, expect, it } from "vitest";
import type { RevisionRequest } from "../../../api/client";
import { createAppStore } from "../../../store/store";
import { PlanRevisionRequest } from "./PlanRevisionRequest";

afterEach(cleanup);

/* The design's test, ahead of the code: the part that builds the component makes this a plain `it`. */
it("answers a builder's request in the session, and keeps the feedback when the answer didn't go through", async () => {
  const asked: RevisionRequest = {
    id: "r_1", plan_id: "v_1", title: "Org presets", version: 2, rev: 5, state: "open", requested_at: 1,
    reason: "The API can't filter by org.",
  };
  const answers: unknown[][] = [];
  let reachable = false;
  let open = true;
  const client = {
    planRevisionRequest: async () => (open ? asked : null),
    resolvePlanRevisionRequest: async (...answer: [string, RevisionRequest, boolean, string]) => {
      answers.push(answer);
      if (!reachable) throw new Error("the Library can't be reached");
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

it("settles a pending answer after the person switched session and back", async () => {
  const asked: RevisionRequest = {
    id: "r_2", plan_id: "v_1", title: "Org presets", version: 2, rev: 5, state: "open", requested_at: 1,
    reason: "The API can't filter by org.",
  };
  let fail!: () => void;
  // The other session's read stays in flight until the answer has failed, so it can't be dropped by it.
  const otherRead = new Promise<RevisionRequest | null>(() => undefined);
  const client = {
    planRevisionRequest: (root: string) => (root === "boss" ? Promise.resolve(asked) : otherRead),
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
