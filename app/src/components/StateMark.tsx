import { CheckIcon } from "./icons";

export type DotTone = "work" | "wait" | "done" | "idle" | "fail" | "paused";
type Mark = "working" | "done" | "waiting" | "stopped" | "none";

export interface StateMarkProps {
  mark: Mark;
  fraction?: number;
  label?: string;
  className?: string;
}

interface StateAppearance {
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
    case "pending":
    case "in-review":
    case "in review":
      return { mark: "waiting", wordClass: "text-ink" };
    case "stopped":
    case "failed":
    case "exited":
    case "cancelled":
      return { mark: "stopped", wordClass: "text-ink" };
    default:
      return { mark: "none", wordClass: "text-ink-2" };
  }
}

const markClass: Record<Mark, string> = {
  working: "rounded-full text-work",
  done: "text-pass",
  waiting: "rounded-full bg-ink",
  stopped: "rounded-full bg-fail",
  none: "",
};

export function StateMark(props: StateMarkProps | { tone: DotTone; className?: string }) {
  const { className = "" } = props;
  // Keep the existing Dot callers on their current styling until their screens switch over.
  if ("tone" in props) return <span className={`side-dot ${className}`} data-tone={props.tone} aria-hidden />;

  const { mark, fraction = 0.25, label } = props;
  const fill = Number.isFinite(fraction) ? Math.max(0, Math.min(1, fraction)) : 0.25;
  return (
    <span
      className={`inline-grid size-2.5 shrink-0 place-items-center ${markClass[mark]} ${className}`}
      style={mark === "working" ? {
        backgroundImage: `conic-gradient(currentColor ${fill}turn, color-mix(in srgb, currentColor 28%, transparent) 0)`,
        maskImage: "radial-gradient(closest-side, transparent calc(100% - 2.5px), black calc(100% - 2px) calc(100% - 0.5px), transparent)",
      } : undefined}
      role={label ? "img" : undefined}
      aria-label={label}
      aria-hidden={label ? undefined : true}
    >
      {mark === "done" && <CheckIcon className="size-full" aria-hidden />}
    </span>
  );
}
