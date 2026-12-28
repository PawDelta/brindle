import type { DaemonClient } from "../../../api/client";

type Client = Pick<DaemonClient, "planRevisionRequest" | "resolvePlanRevisionRequest">;

/* A builder's request to revise the plan it is building, answered in the session without opening the plan
   (brindle.plan_revision_requests). Not built yet: it renders nothing and isn't mounted. When built:
   - It goes beside OfferChip in SessionScreen and, like it, reads again on each "visual." event of `root` and
     drops an answer that arrives for another session or after a newer read.
   - It shows the plan's title, the version and the reason, an optional feedback box, and one button each for
     [data-answer=accept] and [data-answer=decline]. Both are disabled while an answer is on its way.
   - Accepting pauses the build and starts a draft; the text says so before the press.
   - An answer that fails shows role="alert" and keeps the feedback. A "stale" one also reads the request again.
   - state "accepting": the person accepted already, so it offers only to finish, with no feedback box. */
export function PlanRevisionRequest(_props: { client: Client; root: string }) {
  return null;
}
