/* How the permission card answers. A native call that needs a person is held
   by the engine like a hook's (native/runner.ask_person → agents._hold_for_app),
   so it is answered the way the Inbox answers one: POST /inbox/{agent}/permission
   with the request exactly as shown (permissionAnswer). The card only knows the
   event; this finds the inbox item that is that call, and answers it. */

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

/* What the engine shows as a request's target (permissions.Request.target): a command, else a path. */
const targetOf = (step: Step) => {
  const a = step.args;
  return typeof a.command === "string" ? a.command : typeof a.path === "string" ? a.path : null;
};

/* The agent's permission item that is this call: same tool and target, answerable here. */
export function permissionItemFor(items: InboxItemDTO[], agentId: string, step: Step): InboxItemDTO | null {
  const target = targetOf(step);
  return (
    items.find((i) => {
      const p = i.permission;
      if (i.kind !== "permission" || i.agent_id !== agentId || !p || p.via !== "hook" || p.terminal) return false;
      if (p.tool && p.tool !== step.name) return false;
      return target === null || p.target == null || p.target === target;
    }) ?? null
  );
}

/* "brindle's permission rule: allow bash prefix 'git push origin'" → "git push origin *": the rule's own pattern. */
export function alwaysPattern(rule: string | null | undefined): string | null {
  if (!rule) return null;
  const quoted = /'([^']+)'\s*$/.exec(rule);
  if (!quoted) return rule.replace(/^.*?:\s*/, "").replace(/^allow\s+/, "");
  return /\bprefix\b/.test(rule) ? `${quoted[1]} *` : quoted[1];
}

export function inboxPermissionPort(client: Pick<DaemonClient, "inboxAction">, item: InboxItemDTO): PermissionPort {
  const always = item.permission?.choices?.find((c) => c.choice === "allow_always");
  return {
    always: always ? (alwaysPattern(always.rule) ?? "") : null,
    answer: (choice) => client.inboxAction(item.agent_id ?? "", "permission", permissionAnswer(item, choice)),
  };
}
