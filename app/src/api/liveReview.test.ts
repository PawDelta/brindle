import { expect, it } from "vitest";
import type { LiveDocState, Plan } from "./client";
import { liveReviewGate } from "./liveReview";

type Gate = NonNullable<Plan["gate"]>;

it("keeps a frozen version's relay gate in charge while showing the daemon's pick note and org notice", () => {
  const relay: Gate = { state: "ready", required: 1, signed: 1, waiting_on: [], live: true,
    reviewers: [{ sub: "u_b", required: true, status: "signed_off" }, { sub: "u_c", required: false, status: "waiting" }] };
  const state: LiveDocState = { author: "u_a", lock: "sign_off", gate: relay,
    version: { id: 2, writers: [], signOffs: ["u_b"], snapshot: "" } };
  // The HTTP read is behind the relay (it still says waiting), then a refresh brings u_b's pick.
  const http = (pickedAfter: boolean): Gate => ({ state: "waiting", required: 1, signed: 0, waiting_on: ["u_b"], live: true,
    reviewers: [{ sub: "u_b", required: true, status: "waiting", picked_after: pickedAfter },
      { sub: "u_c", required: false, status: "waiting", picked_after: true }],
    unconfirmed: { reason: "other_org", message: "", approval_held: true, can_stop_sharing: false, can_edit_reviewers: true } });
  const before = liveReviewGate(http(false), state)!;
  expect([before.state, before.reviewers?.[0].status, before.reviewers?.[0].picked_after]).toEqual(["ready", "signed_off", undefined]);
  const after = liveReviewGate(http(true), state)!;
  expect(after.state).toBe("ready");
  expect(after.reviewers?.map((r) => [r.sub, r.status, !!r.picked_after])).toEqual([["u_b", "signed_off", true], ["u_c", "waiting", false]]);
  expect([after.unconfirmed?.reason, after.unconfirmed?.approval_held]).toEqual(["other_org", false]);
});
