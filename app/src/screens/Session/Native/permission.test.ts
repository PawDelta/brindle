import { describe, expect, it, vi } from "vitest";
import type { InboxItemDTO } from "../../../api/schema";
import { EDIT_HELD } from "./fixtures";
import { permissionPort } from "./permission";
import { build, pendingPermission, type Step } from "./turns";

const fakeClient = () => ({
  answerNativePermission: vi.fn(async () => ({ request: "", delivered: true })),
  inboxAction: vi.fn(async () => ({})),
});

/* An Inbox permission card for the agent: the same tool and (relative) path as the held edit. */
const card = (requestId: string, target: string | null = "billing/rollup.py"): InboxItemDTO =>
  ({
    kind: "permission",
    reason: "",
    agent_id: "dev1",
    permission: { via: "hook", tool: "Edit", target, request_id: requestId, digest: "d", choices: [] },
  }) as InboxItemDTO;

const heldEdit = () => pendingPermission(build(EDIT_HELD))!;

describe("permissionPort", () => {
  it("answers an app-held edit by its request id, never by a card for the same path", async () => {
    const client = fakeClient();
    const port = permissionPort(client, "dev1", heldEdit(), [card("someone-else"), card("x", null)])!;
    await port.answer("allow_always");
    expect(client.answerNativePermission).toHaveBeenCalledWith("dev1", { request: "a3f09c1d2e4b5a67", answer: "allow_pattern" });
    expect(client.inboxAction).not.toHaveBeenCalled();
  });

  it("finds an Inbox-held request by its id alone; without an id nothing answers it", async () => {
    const inboxHeld: Step = { ...heldEdit(), request: { ...heldEdit().request!, via: "inbox" } };
    const client = fakeClient();
    // A card whose target is missing matches nothing: only the request's id does.
    expect(permissionPort(client, "dev1", inboxHeld, [card("other", null)])).toBeNull();
    await permissionPort(client, "dev1", inboxHeld, [card("other", null), card("a3f09c1d2e4b5a67")])!.answer("deny");
    expect(client.inboxAction).toHaveBeenCalledWith("dev1", "permission", expect.objectContaining({ request: "a3f09c1d2e4b5a67" }));

    const legacy: Step = { ...heldEdit(), request: { id: null, via: null, command: null, pattern: null } };
    expect(permissionPort(client, "dev1", legacy, [card("a3f09c1d2e4b5a67"), card("y", null)])).toBeNull();
  });
});
