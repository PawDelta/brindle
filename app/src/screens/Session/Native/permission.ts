/* How the permission card answers. The card knows its call's
   permission_request event, and answers that request by the id the event
   carries (brindle.native.asks), never by what the call touches:

   - via "app": held for the app. POST /agents/{agent}/permission
     {request: id, answer} (DaemonClient.answerNativePermission); "Always
     allow" is the engine's allow_pattern, which keeps exactly this call
     (asks.default_rule) when no pattern is sent.
   - via "inbox": the Inbox card holds it. Answered through that card
     (POST /inbox/{agent}/permission, permissionAnswer), found by the same
     request id, and only by it.

   A request with no id (a transcript from before the app could answer), or
   whose card can't be found by its id, gets no port: the card shows the
   call and sends the person to the Inbox, rather than answering something
   else. */

import type { DaemonClient } from "../../../api/client";
import type { InboxItemDTO } from "../../../api/schema";
import { permissionAnswer } from "../../Inbox/items";
import type { Step } from "./turns";

export type PermissionChoice = "allow_once" | "allow_always" | "deny";

export interface PermissionPort {
  /* What "Always allow" would allow, in that rule's words; null when it isn't offered. */
  always: string | null;
  answer(choice: PermissionChoice): Promise<unknown>;
}

type Client = Pick<DaemonClient, "answerNativePermission" | "inboxAction">;

/* The port that answers `step`'s request, or null when nothing can be answered by its id. */
export function permissionPort(client: Client, agentId: string, step: Step, inbox: InboxItemDTO[] = []): PermissionPort | null {
  const request = step.request;
  if (!request?.id) return null;
  const id = request.id;
  if (request.via === "app") {
    // The engine's default pattern is this exact call: shown as the call, and
    // not offered when the request names nothing (a bare tool would allow every call).
    const spec = (request.command ?? request.pattern ?? "").split(/\s+/).filter(Boolean).join(" ");
    return {
      always: spec || null,
      answer: (choice) =>
        client.answerNativePermission(agentId, { request: id, answer: choice === "allow_always" ? "allow_pattern" : choice }),
    };
  }
  const item = inbox.find((i) => {
    const p = i.permission;
    return i.kind === "permission" && i.agent_id === agentId && !!p && p.via === "hook" && !p.terminal && p.request_id === id;
  });
  return item ? inboxPermissionPort(client, item) : null;
}

/* "brindle's permission rule: allow bash prefix 'git push origin'" → "git push origin *": the rule's own pattern. */
export function alwaysPattern(rule: string | null | undefined): string | null {
  if (!rule) return null;
  const quoted = /'([^']+)'\s*$/.exec(rule);
  if (!quoted) return rule.replace(/^.*?:\s*/, "").replace(/^allow\s+/, "");
  return /\bprefix\b/.test(rule) ? `${quoted[1]} *` : quoted[1];
}

function inboxPermissionPort(client: Pick<DaemonClient, "inboxAction">, item: InboxItemDTO): PermissionPort {
  const always = item.permission?.choices?.find((c) => c.choice === "allow_always");
  return {
    always: always ? (alwaysPattern(always.rule) ?? "") : null,
    answer: (choice) => client.inboxAction(item.agent_id ?? "", "permission", permissionAnswer(item, choice)),
  };
}
