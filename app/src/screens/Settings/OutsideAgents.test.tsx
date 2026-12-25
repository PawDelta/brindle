import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import type { DaemonClient } from "../../api/client";
import type { ChatAgentDTO, ChatGrantsDTO } from "../../store/chat";
import { createAppStore } from "../../store/store";
import { StoreContext } from "../../store/useStore";
import { OutsideAgents } from "./OutsideAgents";

afterEach(cleanup);

/* A fake daemon that keeps its agents: a save or a registration changes what the next refresh returns. */
function setup(grants: ChatGrantsDTO = { library: "read" }) {
  let agents: ChatAgentDTO[] = [{ agent: "a1", name: "Alpha", grants, version: 3 }];
  const client = {
    chatAgents: vi.fn(async () => ({ agents: agents.map((a) => ({ ...a })) })),
    chatPatchAgent: vi.fn(async (id: string, body: { grants: ChatGrantsDTO; if_version: number }) => {
      agents = agents.map((a) => (a.agent === id ? { ...a, grants: body.grants, version: body.if_version + 1 } : a));
      return {};
    }),
    chatCreateAgent: vi.fn(async (body: { name: string; grants: ChatGrantsDTO }) => {
      agents = [...agents, { agent: "a2", name: body.name, grants: body.grants, version: 1 }];
      return { agent: "a2", name: body.name, token: "tok" };
    }),
    chatRotateAgent: vi.fn(),
    chatRevokeAgent: vi.fn(async () => ({})),
  };
  const store = createAppStore();
  const channels = [{ conv: "general", type: "channel" as const }];
  const chat = (sub: string) => ({ on: true, org: "o1", me: { sub }, link: "live" as const, conversations: channels });
  const props = { client: client as unknown as DaemonClient, channels, canControl: true, org: "o1" };
  const panel = (sub: string) => <StoreContext.Provider value={store}>
    <OutsideAgents {...props} actor={sub} />
  </StoreContext.Provider>;
  store.dispatch({ type: "chat_state", state: chat("alice") });
  const { rerender } = render(panel("alice"));
  return { client, revokeLibrary() {
    agents = agents.map((a) => a.agent === "a1" ? { ...a, grants: {}, version: 4 } : a);
  }, switchActor(sub: string) {
    store.dispatch({ type: "chat_state", state: chat(sub) });
    rerender(panel(sub));
  } };
}

const select = (scope: HTMLElement, area: string) => within(scope).getByLabelText(area) as HTMLSelectElement;
const rowOf = (agent: string) => waitFor(() => {
  const row = screen.queryAllByTestId("outside-agent").find((r) => r.dataset.agent === agent);
  if (!row) throw new Error(`no row for ${agent}`);
  return row;
});

describe("OutsideAgents grant_forms", () => {
  it("can remove an unavailable channel while keeping a listed grant", async () => {
    const { client } = setup({ chat: true, channels: ["general", "unlisted-id"] });
    const row = within(await rowOf("a1"));
    fireEvent.click(row.getByRole("button", { name: "Change" }));
    fireEvent.click(row.getByRole("checkbox", { name: /unlisted-id/ }));
    fireEvent.click(row.getByRole("button", { name: "Save" }));
    await waitFor(() => expect(row.queryByRole("button", { name: "Save" })).toBeNull());
    expect((await client.chatAgents()).agents[0].grants?.channels).toEqual(["general"]);
  });

  it("requires reopening a grant draft when a refresh reveals a revocation", async () => {
    const { revokeLibrary } = setup();
    const row = await rowOf("a1");
    fireEvent.click(within(row).getByRole("button", { name: "Change" }));
    expect(select(row, "Library").value).toBe("read");
    revokeLibrary();
    fireEvent.click(screen.getByRole("button", { name: "Register an agent" }));
    const form = screen.getByRole("button", { name: "Register" }).closest("form")!;
    fireEvent.change(within(form).getByRole("textbox", { name: "Name" }), { target: { value: "Beta" } });
    fireEvent.click(within(form).getByRole("checkbox", { name: "#general" }));
    fireEvent.submit(form);
    await rowOf("a2");
    expect((within(row).getByRole("button", { name: "Save" }) as HTMLButtonElement).disabled).toBe(true);
    fireEvent.click(within(row).getByRole("button", { name: "Cancel" }));
    fireEvent.click(within(row).getByRole("button", { name: "Change" }));
    expect(select(row, "Library").value).toBe("none");
  });

  it("revokes only after a confirm, and registers nothing without a channel", async () => {
    const { client } = setup();
    const row = await rowOf("a1");
    fireEvent.click(within(row).getByRole("button", { name: "Revoke" }));
    expect(client.chatRevokeAgent).not.toHaveBeenCalled();
    fireEvent.click(row.querySelector<HTMLButtonElement>("[data-action=revoke-confirm]")!);
    expect(client.chatRevokeAgent).toHaveBeenCalledWith("a1", expect.anything());

    await waitFor(() => expect(row.querySelector("[data-state=confirm-revoke]")).toBeNull());
    fireEvent.click(screen.getByRole("button", { name: "Register an agent" }));
    const form = screen.getByRole("button", { name: "Register" }).closest("form")!;
    fireEvent.change(within(form).getByRole("textbox", { name: "Name" }), { target: { value: "Beta" } });
    fireEvent.submit(form);
    expect(screen.getByRole("alert")).toBeTruthy();
    expect(client.chatCreateAgent).not.toHaveBeenCalled();
  });

  it("discards a deferred token and open form when the actor changes", async () => {
    const { client, switchActor } = setup();
    let finish!: (agent: ChatAgentDTO) => void;
    const rotation = new Promise<ChatAgentDTO>((resolve) => { finish = resolve; });
    client.chatRotateAgent.mockReturnValueOnce(rotation);
    const row = await rowOf("a1");
    fireEvent.click(screen.getByRole("button", { name: "Register an agent" }));
    fireEvent.change(screen.getByRole("textbox", { name: "Name" }), { target: { value: "private draft" } });
    fireEvent.click(within(row).getByRole("button", { name: "New token" }));
    await act(async () => switchActor("bob"));
    await act(async () => finish({ agent: "a1", token: "alice-token" }));
    expect(screen.queryByTestId("agent-token")).toBeNull();
    expect(screen.queryByRole("textbox")).toBeNull();
    expect(await rowOf("a1")).toBeTruthy();
  });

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
    fireEvent.click(within(register).getByRole("checkbox", { name: "#general" }));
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
