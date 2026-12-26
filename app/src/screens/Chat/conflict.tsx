/* A rename or a change of linked repositories that lost to another member's change: the daemon answers
   409 `conflict` with the conversation as it is now, and never sends the change again (spec.md 5.6,
   "Versioned changes"). The screen shows what changed and keeps the person's edit to make again. */

import type { ReactElement } from "react";
import { DaemonError } from "../../api/client";
import type { ChatConvDTO } from "../../store/chat";

/* The conversation as it is now, when `e` is that 409. */
export function conflictOf(e: unknown): ChatConvDTO | null {
  if (!(e instanceof DaemonError) || e.code !== "conflict" || !e.conversation) return null;
  const now = e.conversation as Partial<ChatConvDTO>;
  return typeof now.conv === "string" ? (now as ChatConvDTO) : null;
}

const linksOf = (c: ChatConvDTO) => (c.links ?? []).map((l) => l.address).sort().join(", ");

/* What another member changed, between the version shown and the one the server has now. */
export function ConflictNote({ was, now }: { was: ChatConvDTO; now: ChatConvDTO }): ReactElement {
  const changed: string[] = [];
  if ((was.name ?? "") !== (now.name ?? "")) changed.push(`renamed it to ${now.name ? `#${now.name}` : "no name"}`);
  if ((was.topic ?? "") !== (now.topic ?? "")) changed.push(now.topic ? `set the topic to "${now.topic}"` : "cleared the topic");
  if (linksOf(was) !== linksOf(now)) changed.push(now.links?.length ? `linked ${linksOf(now)}` : "unlinked its repositories");
  if ((was.state ?? "active") !== (now.state ?? "active")) changed.push(now.state === "archived" ? "archived it" : "brought it back");
  return (
    <p role="alert" data-state="conflict" className="text-[12.5px] text-sap">
      Someone changed this conversation first{changed.length ? `: they ${changed.join(", ")}` : ""}. Your change wasn't made; make it again if you still want it.
    </p>
  );
}
