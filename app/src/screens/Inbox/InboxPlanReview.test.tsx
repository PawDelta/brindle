import { act, fireEvent, render, screen } from "@testing-library/react";
import { expect, it } from "vitest";
import type { SharedDesignDTO } from "../../api/schema";
import { PlanReviewBody } from "./PlanReviewBody";

it.fails("approves a plan inline against the revision read and settles after it is saved", async () => {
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
