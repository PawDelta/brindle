/* A supervisor's tag, owner and goal, shown on its messages (Team chat card s3;
   docs/design/team-chat/spec.md, section 5.8; UC-71). With `onOpen`, the chip is a button that opens the
   session's read-only transcript (UC-32). */

import type { ReactElement } from "react";
import { PersonAvatar } from "../../components/PersonAvatar";
import { Dot, type DotTone } from "../../components/Sidebar";

export interface SupervisorChipProps {
  tag: string;
  owner: string;
  goal?: string;
  state?: string;
  onOpen?(): void;
}

/* server.md's `Work.state` as the sidebar's dot: waiting on its owner reads as waiting, not working (UC-24). */
export function workTone(state?: string | null): DotTone {
  switch (state) {
    case "working":
      return "work";
    case "waiting_owner":
      return "wait";
    case "finished":
      return "done";
    case "offline":
      return "paused";
    default:
      return "idle";
  }
}

/* The state in plain words. */
export function workLabel(state?: string | null): string {
  switch (state) {
    case "working":
      return "working";
    case "waiting_owner":
      return "waiting on its owner";
    case "finished":
      return "finished";
    case "offline":
      return "offline";
    default:
      return "idle";
  }
}

export function SupervisorChip({ tag, owner, goal, state, onOpen }: SupervisorChipProps): ReactElement {
  const inner = (
    <>
      <PersonAvatar name={tag} kind="supervisor" size="sm" />
      <span className="font-mono text-[12px] text-ink">{tag}</span>
      {state && <Dot tone={workTone(state)} className="shrink-0" />}
      <span className="text-ink-3">· @{owner}</span>
      {goal && <span className="min-w-0 truncate text-ink-2">· {goal}</span>}
    </>
  );
  const shape = "inline-flex max-w-full items-center gap-1.5 rounded-full border border-line px-2 py-0.5 text-[12px]";
  return onOpen ? (
    <button type="button" className={`${shape} hover:bg-surface-2`} data-testid="supervisor-chip" data-state={state} title={`Open ${tag}'s transcript`} onClick={onOpen}>
      {inner}
    </button>
  ) : (
    <span className={shape} data-testid="supervisor-chip" data-state={state}>{inner}</span>
  );
}
