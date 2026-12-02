import { expect, it } from "vitest";
import type { LiveDocState, Plan } from "./client";
import { liveReviewGate } from "./liveReview";

type Gate = NonNullable<Plan["gate"]>;

/* The live channel on frozen version `id`, u_b approved there; with or without the relay's gate. */
const live = (id: number, withGate = true): LiveDocState => ({ author: "u_a", lock: "sign_off",
  gate: withGate ? { state: "ready", required: 1, signed: 1, waiting_on: [], live: true,
    reviewers: [{ sub: "u_b", required: true, status: "signed_off" }, { sub: "u_c", required: false, status: "waiting" }] } : undefined,
  version: { id, writers: [], signOffs: ["u_b"], snapshot: "" } });
/* The daemon's HTTP read: u_b changed a pick after approving revision `pickedOn` (none: no such pick). */
const http = (pickedOn: number | null): Gate => ({ state: "waiting", required: 1, signed: 0, waiting_on: ["u_b"], live: true,
  reviewers: [{ sub: "u_b", required: true, status: "waiting", picked_after: pickedOn },
    { sub: "u_c", required: false, status: "waiting", picked_after: pickedOn }],
  unconfirmed: { reason: "other_org", message: "", approval_held: true, can_stop_sharing: false, can_edit_reviewers: true } });
const marks = (gate: Plan["gate"]) => gate?.reviewers?.map((r) => [r.sub, r.status, r.picked_after ?? null]);

it("keeps a frozen version's relay gate in charge while showing the daemon's pick note and org notice", () => {
  // The HTTP read is behind the relay (it still says waiting), then a refresh brings u_b's pick.
  const before = liveReviewGate(http(null), live(2))!;
  expect([before.state, ...marks(before)!]).toEqual(["ready", ["u_b", "signed_off", null], ["u_c", "waiting", null]]);
  const after = liveReviewGate(http(2), live(2))!;
  expect(after.state).toBe("ready");
  expect(marks(after)).toEqual([["u_b", "signed_off", 2], ["u_c", "waiting", null]]);
  expect([after.unconfirmed?.reason, after.unconfirmed?.approval_held]).toEqual(["other_org", false]);
});

it("shows a pick note only on the version it was made on, whichever read is ahead", () => {
  for (const withGate of [true, false]) {
    // The live channel moved on to version 3 (u_b approved it too) before the HTTP read caught up, and the other way round.
    expect(marks(liveReviewGate(http(2), live(3, withGate)))![0]).toEqual(["u_b", "signed_off", null]);
    expect(marks(liveReviewGate(http(3), live(2, withGate)))![0]).toEqual(["u_b", "signed_off", null]);
    expect(marks(liveReviewGate(http(3), live(3, withGate)))![0]).toEqual(["u_b", "signed_off", 3]);
  }
});
