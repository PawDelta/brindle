import { stateAppearance } from "../../components/StateMark";
import type { CliStatus } from "../../store/overview";

/* What an action's answer looks like on the session screens: a line, red when it failed. */
export type Notice = { text: string; failed: boolean } | null;

export const failure = (e: unknown): Notice => ({ text: e instanceof Error ? e.message : String(e), failed: true });

/* The stage a branch's review_state says it is at. */
export function pipelineStage(reviewState: string | null | undefined) {
  const state = reviewState ?? "";
  if (/^(waiting for checks|checks running|checks waiting for room)/.test(state)) return "checks";
  if (/^reviewer running/.test(state)) return "review";
  if (/^approved, (merging|waiting to merge)/.test(state)) return "merging";
  return null;
}

/* Preserve the display status's liveness, review and lock overrides. */
export function sessionAppearance(status: CliStatus, state: string, reviewState?: string | null, mode?: string) {
  if (status.style === "bad" || (state === "failed" && status.needs)) return stateAppearance("stopped");
  if (status.style === "dim" && status.glyph === "·") return stateAppearance("idle");
  const pipeline = status.label === reviewState ? pipelineStage(reviewState) : null;
  if (pipeline) return stateAppearance(pipeline);
  if (status.needs) return stateAppearance("waiting");
  if (status.glyph === "◇") return stateAppearance("pending");   // its supervisor's to review, not the person's
  if (status.glyph === "✓") return stateAppearance("done");
  return stateAppearance(status.style === "busy" && mode === "review" ? "review" : state);
}
