import { act, cleanup, fireEvent, render, screen, within } from "@testing-library/react";
import { afterEach, expect, it } from "vitest";
import { DaemonError } from "../../api/errors";
import type { SharedDesignDTO } from "../../api/schema";
import { PlanReviewBody } from "./PlanReviewBody";

afterEach(cleanup);

it("approves a plan inline against the revision read and settles after it is saved", async () => {
  let design: SharedDesignDTO = {
    id: "ad_csv", title: "CSV export", rev: 2, signed_off: false, can_sign_off: true,
    created_at: 0, decisions: [], lede: "", markdown: "# CSV export", me: "reviewer",
    queued: 0, sections: [], session: "csv", split: [], state: "open",
  };
  const client = {
    sharedDesign: async () => design,
    writeSharedDesign: async (_doc: string, tail: string, body: Record<string, unknown>) => {
      if (tail !== "sign-offs" || body.rev !== design.rev) throw new Error("Review is stale");
      design = { ...design, signed_off: true };
      return design;
    },
  };
  const settled: boolean[] = [];
  render(<PlanReviewBody
    items={[{ kind: "review_requested", reason: "Review requested", doc: design.id, detail: design.title }]}
    client={client} senderName="Ana" repoOf={() => null} triage={null} onReviewed={() => settled.push(!!design.signed_off)} />);

  await act(async () => {});
  await act(async () => fireEvent.click(screen.getByRole("button", { name: /approve/i })));

  expect(settled).toEqual([true]);
});

it("keeps a review message when the server refuses the revision shown", async () => {
  let design: SharedDesignDTO = {
    id: "ad_csv", title: "CSV export", rev: 2, signed_off: false, can_sign_off: true,
    can_comment: true, created_at: 0, decisions: [], lede: "", markdown: "# CSV export",
    me: "reviewer", queued: 0, sections: [], session: "csv", split: [], state: "open",
  };
  const client = {
    sharedDesign: async () => design,
    writeSharedDesign: async (_doc: string, tail: string, body: Record<string, unknown>) => {
      if (body.rev !== design.rev) throw new DaemonError("stale", "The plan changed", 409);
      if (tail === "sign-offs") design = { ...design, signed_off: true };
      return design;
    },
  };
  const settled: string[] = [];
  render(<PlanReviewBody
    items={[{ kind: "review_requested", reason: "Review requested", doc: design.id, detail: design.title }]}
    client={client} senderName="Ana" repoOf={() => null} triage={null} onReviewed={(verdict) => settled.push(verdict)} />);

  fireEvent.click(await screen.findByRole("button", { name: "Request changes" }));
  fireEvent.change(screen.getByRole("textbox", { name: "Review message" }), { target: { value: "Please handle archived rows." } });
  fireEvent.click(screen.getByRole("button", { name: "Cancel" }));
  design = { ...design, rev: 3, title: "Revised CSV export" };
  await act(async () => fireEvent.click(screen.getByRole("button", { name: "Approve" })));

  expect(screen.getByRole("heading", { name: design.title })).toBeTruthy();
  fireEvent.click(screen.getByRole("button", { name: "Request changes" }));
  expect((screen.getByRole("textbox", { name: "Review message" }) as HTMLTextAreaElement).value).toBe("Please handle archived rows.");
  expect(settled).toEqual([]);
});

it("collects votes and finished comments in a draft before sending a change request", async () => {
  let design: SharedDesignDTO = {
    id: "ad_csv", title: "CSV export", rev: 2, signed_off: false, can_sign_off: true, can_comment: true,
    created_at: 0, author: "ana", decisions: [{
      id: "rows", title: "Which rows?", options: [{ id: "all", label: "All rows" }, { id: "visible", label: "Visible rows" }],
      mine: "all", votes: { all: ["ana"] },
    }], lede: "Download a CSV report.", markdown: "# CSV export", me: "reviewer",
    queued: 0, sections: [], session: "csv", split: [], state: "open",
  };
  const sent: string[] = [];
  const client = {
    sharedDesign: async () => design,
    writeSharedDesign: async (_doc: string, tail: string, body: Record<string, unknown>) => {
      if (body.rev !== design.rev) throw new DaemonError("stale", "The plan changed", 409);
      if (tail === "votes") design = { ...design, decisions: [{ ...design.decisions[0], confirmed: String(body.option) }] };
      if (tail === "comments" && body.request_changes === true) {
        sent.push(String(body.text));
        design = { ...design, outbox: [{ tail: "/comments", state: "sent", client_id: String(body.client_id), body }] };
      }
      return design;
    },
  };
  const settled: string[] = [];
  render(<PlanReviewBody items={[{ kind: "review_requested", reason: "Review requested", doc: design.id }]}
    client={client} senderName="Ana" repoOf={() => null} triage={null} onReviewed={verdict => settled.push(verdict)} />);

  const request = await screen.findByRole("button", { name: "Request changes" });
  fireEvent.click(request);
  fireEvent.click(screen.getByRole("button", { name: "Send" }));
  expect(screen.getByRole("alert")).toBeTruthy();
  expect(document.activeElement).toBe(screen.getByRole("textbox", { name: "Review message" }));
  expect(sent).toEqual([]);
  fireEvent.click(screen.getByRole("button", { name: "Cancel" }));

  await act(async () => fireEvent.click(within(screen.getByRole("radiogroup")).getByRole("radio", { name: "Visible rows" })));
  fireEvent.click(within(screen.getByRole("heading", { name: "Overview" }).parentElement!).getByRole("button", { name: "Comment" }));
  expect((screen.getByRole("button", { name: "Approve" }) as HTMLButtonElement).disabled).toBe(true);
  expect((screen.getByRole("button", { name: "Request changes" }) as HTMLButtonElement).disabled).toBe(true);
  fireEvent.change(screen.getByRole("textbox", { name: "Your comment" }), { target: { value: "Specify a size limit." } });
  fireEvent.click(screen.getByRole("button", { name: "Add comment" }));

  fireEvent.click(screen.getByRole("button", { name: "Request changes" }));
  expect(sent).toEqual([]);
  await act(async () => fireEvent.click(screen.getByRole("button", { name: "Send" })));
  expect(sent).toHaveLength(1);
  expect(sent[0]).toContain("Visible rows");
  expect(sent[0]).toContain("Specify a size limit.");
  expect(settled).toEqual(["changes_requested"]);
});
