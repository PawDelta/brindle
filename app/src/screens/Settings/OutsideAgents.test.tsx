import { cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import type { DaemonClient } from "../../api/client";
import type { ChatAgentDTO, ChatGrantsDTO } from "../../store/chat";
import { OutsideAgents } from "./OutsideAgents";

afterEach(cleanup);

/* A fake daemon that keeps its agents: a save or a registration changes what the next refresh returns. */
function setup() {
  let agents: ChatAgentDTO[] = [{ agent: "a1", name: "Alpha", grants: { library: "read" }, version: 3 }];
  const client = {
    chatAgents: vi.fn(async () => ({ agents: agents.map((a) => ({ ...a })) })),
    chatState: vi.fn().mockResolvedValue({ conversations: [] }),
    chatPatchAgent: vi.fn(async (id: string, body: { grants: ChatGrantsDTO; if_version: number }) => {
      agents = agents.map((a) => (a.agent === id ? { ...a, grants: body.grants, version: body.if_version + 1 } : a));
      return {};
    }),
    chatCreateAgent: vi.fn(async (body: { name: string; grants: ChatGrantsDTO }) => {
      agents = [...agents, { agent: "a2", name: body.name, grants: body.grants, version: 1 }];
      return { agent: "a2", name: body.name, token: "tok" };
    }),
    chatRotateAgent: vi.fn(),
    chatRevokeAgent: vi.fn(),
  };
  render(<OutsideAgents client={client as unknown as DaemonClient} channels={[]} canControl />);
  return client;
}

const select = (scope: HTMLElement, area: string) => within(scope).getByLabelText(area) as HTMLSelectElement;
const rowOf = (agent: string) => waitFor(() => {
  const row = screen.queryAllByTestId("outside-agent").find((r) => r.dataset.agent === agent);
  if (!row) throw new Error(`no row for ${agent}`);
  return row;
});

describe("OutsideAgents grant_forms", () => {
  it("grant_forms: Change and Register keep their own grants when both are open", async () => {
    setup();
    const row = await rowOf("a1");
    fireEvent.click(within(row).getByRole("button", { name: "Change" }));
    fireEvent.click(screen.getByRole("button", { name: "Register an agent" }));
    const register = screen.getByRole("button", { name: "Register" }).closest("form") as HTMLElement;

    // Opening Register must not wipe the Change form's grants, and neither form shows the other's choices.
    expect(select(row, "Library").value).toBe("read");
    fireEvent.change(select(register, "Rules"), { target: { value: "propose" } });
    expect(select(row, "Rules").value).toBe("none");
    fireEvent.change(select(row, "Rules"), { target: { value: "read" } });
    expect(select(register, "Rules").value).toBe("propose");

    // Saving each form stores only that form's grants.
    fireEvent.click(within(row).getByRole("button", { name: "Save" }));
    await waitFor(() => expect(within(row).queryByRole("button", { name: "Save" })).toBeNull());
    fireEvent.change(within(register).getByRole("textbox", { name: "Name" }), { target: { value: "Beta" } });
    fireEvent.submit(register);
    const beta = await rowOf("a2");

    fireEvent.click(within(await rowOf("a1")).getByRole("button", { name: "Change" }));
    const alpha = await rowOf("a1");
    expect([select(alpha, "Library").value, select(alpha, "Rules").value]).toEqual(["read", "read"]);
    fireEvent.click(within(beta).getByRole("button", { name: "Change" }));
    const created = await rowOf("a2");
    expect([select(created, "Library").value, select(created, "Rules").value]).toEqual(["none", "propose"]);
  });
});
