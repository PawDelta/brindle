import { cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import type { DaemonClient } from "../../api/client";
import { OutsideAgents } from "./OutsideAgents";

afterEach(cleanup);

function setup() {
  const client = {
    chatAgents: vi.fn().mockResolvedValue({ agents: [{ agent: "a1", name: "Alpha", grants: { library: "read" }, version: 3 }] }),
    chatState: vi.fn().mockResolvedValue({ conversations: [] }),
    chatPatchAgent: vi.fn().mockResolvedValue({}),
    chatCreateAgent: vi.fn().mockResolvedValue({ agent: "a2", name: "Beta", token: "tok" }),
    chatRotateAgent: vi.fn(),
    chatRevokeAgent: vi.fn(),
  };
  render(<OutsideAgents client={client as unknown as DaemonClient} channels={[]} canControl />);
  return client;
}

/* The Rules select inside the Change form (under the agent's row) or the Register form. */
const rules = (scope: HTMLElement) => within(scope).getByLabelText("Rules") as HTMLSelectElement;

describe("OutsideAgents grant_forms", () => {
  it("grant_forms: Change and Register keep their own grants when both are open", async () => {
    const client = setup();
    const row = await screen.findByTestId("outside-agent");
    fireEvent.click(within(row).getByRole("button", { name: "Change" }));
    fireEvent.click(screen.getByRole("button", { name: "Register an agent" }));
    const register = screen.getByRole("button", { name: "Register" }).closest("form") as HTMLElement;

    // Opening Register must not wipe the Change form's grants, and its choices must not leak into Change.
    expect((within(row).getByLabelText("Library") as HTMLSelectElement).value).toBe("read");
    fireEvent.change(rules(register), { target: { value: "propose" } });
    expect(rules(row).value).toBe("none");

    fireEvent.change(rules(row), { target: { value: "read" } });
    expect(rules(register).value).toBe("propose");

    fireEvent.click(within(row).getByRole("button", { name: "Save" }));
    await waitFor(() => expect(client.chatPatchAgent).toHaveBeenCalled());
    expect(client.chatPatchAgent).toHaveBeenCalledWith("a1", { grants: { library: "read", rules: "read" }, if_version: 3 });

    fireEvent.change(within(register).getByRole("textbox", { name: "Name" }), { target: { value: "Beta" } });
    fireEvent.submit(register);
    await waitFor(() => expect(client.chatCreateAgent).toHaveBeenCalled());
    expect(client.chatCreateAgent).toHaveBeenCalledWith({ name: "Beta", grants: { rules: "propose" } });
  });
});
