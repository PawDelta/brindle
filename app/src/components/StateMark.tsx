import { CheckIcon } from "./icons";

export type DotTone = "work" | "wait" | "done" | "idle" | "fail" | "paused";
/* "needs": a person must act on this very row (the Inbox count's orange). "waiting": open, or new, but not
   held up on this person. */
export type Mark = "needs" | "working" | "done" | "waiting" | "stopped" | "neutral" | "none";

export interface StateMarkProps {
  mark: Mark;
  fraction?: number;
  shape?: "dot";
  label?: string;
  className?: string;
}

export interface StateAppearance {
  mark: Mark;
  wordClass: "text-work" | "text-pass" | "text-ink" | "text-ink-2";
  fraction?: number;
}

/** Maps agent and session states, goal stages, and Library stages to their shared appearance. */
export function stateAppearance(state: string, fraction?: number): StateAppearance {
  switch (state) {
    case "processing":
    case "starting":
    case "resuming":
    case "working":
    case "running":
    case "in_progress":
    case "code":
    case "building":
      return { mark: "working", wordClass: "text-work", fraction: fraction ?? 0.25 };
    case "checks":
    case "checking":
      return { mark: "working", wordClass: "text-work", fraction: fraction ?? 0.5 };
    case "review":
    case "reviewing":
    case "in_review":
    case "merging":
      return { mark: "working", wordClass: "text-work", fraction: fraction ?? 0.75 };
    case "done":
    case "passed":
    case "merged":
    case "approved":
    case "shipped":
      return { mark: "done", wordClass: "text-pass" };
    case "waiting":
      return { mark: "needs", wordClass: "text-ink" };
    case "attention":   // open or worth a look, but nothing is held up on this person
    case "in-review":
    case "in review":
      return { mark: "waiting", wordClass: "text-ink" };
    case "stopped":
    case "failed":
    case "exited":
    case "cancelled":
      return { mark: "stopped", wordClass: "text-ink" };
    // At rest, or waiting its turn (pending, queued): its word says so.
    default:
      return { mark: "none", wordClass: "text-ink-2" };
  }
}

const markInk: Record<Mark, string> = {
  needs: "text-sap",
  working: "text-work",
  done: "text-pass",
  waiting: "text-ink",
  stopped: "text-fail",
  neutral: "text-ink-3",
  none: "",
};

export function StateMark(props: StateMarkProps | { tone: DotTone; className?: string }) {
  const { className = "" } = props;
  // Keep the existing Dot callers on their current styling until their screens switch over.
  if ("tone" in props) return <span className={`side-dot ${className}`} data-tone={props.tone} aria-hidden />;

  const { mark, fraction = 0.25, shape, label } = props;
  const working = mark === "working" && shape !== "dot";
  const dot = mark !== "none" && (shape === "dot" || mark === "waiting" || mark === "neutral");
  const fill = Number.isFinite(fraction) ? Math.max(0, Math.min(1, fraction)) : 0.25;
  return (
    <span
      className={`inline-grid size-2.5 shrink-0 place-items-center ${markInk[mark]} ${dot ? "rounded-full bg-current" : working ? "rounded-full" : ""} ${className}`}
      style={working ? {
        backgroundImage: `conic-gradient(currentColor ${fill}turn, color-mix(in srgb, currentColor 28%, transparent) 0)`,
        maskImage: "radial-gradient(closest-side, transparent calc(100% - 2.5px), black calc(100% - 2px) calc(100% - 0.5px), transparent)",
      } : undefined}
      data-mark={mark}
      data-state={shape === "dot" ? (dot ? "dot" : "none") : undefined}
      role={label ? "img" : undefined}
      aria-label={label}
      aria-hidden={label ? undefined : true}
    >
      {mark === "needs" && !dot && <span className="size-3/4 rounded-full bg-current" />}
      {mark === "done" && !dot && <CheckIcon className="size-full [stroke-width:4.5]" aria-hidden />}
      {/* Drawn to the mark's own box, where CloseIcon's cross would be half the size. */}
      {mark === "stopped" && !dot && (
        <svg viewBox="0 0 10 10" className="size-full" fill="none" stroke="currentColor" strokeWidth="1.5" strokeLinecap="round" aria-hidden>
          <path d="m2.2 2.2 5.6 5.6M7.8 2.2 2.2 7.8" />
        </svg>
      )}
    </span>
  );
}
