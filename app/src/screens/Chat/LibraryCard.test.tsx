import { act, cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import type { DaemonClient } from "../../api/client";
import type { ChatPostDTO } from "../../store/chat";
import { AskTeammate, type AskClient } from "../Library/AskTeammate";
import { MessageRow } from "./MessageRow";

afterEach(cleanup);

const ME = "usr_me";
const message: ChatPostDTO = {
  id: "c_general:4", seq: 4, at: 1, text: "the plan", by: { kind: "person", sub: "usr_maya", name: "Maya" },
  library: [{ doc: "doc_plan", title: "Billing plan", kind: "plan" }],
};

describe("l2 Library in chat", () => {
  it("shares a document read across cards and keeps it when channel messages are rebuilt", async () => {
    const chatLibraryLinks = vi.fn(async () => ({ links: [{ doc: "doc_plan", access: false }] }));
    const client = { chatLibraryLinks } as unknown as DaemonClient;
    const navigate = vi.fn();
    const rows = (ids: string[]) => ids.map((id) => (
      <MessageRow key={id} message={{ ...message, id, library: message.library!.map((link) => ({ ...link })) }}
        me={ME} client={client} navigate={navigate} />
    ));
    const { rerender } = render(rows(["first", "second"]));
    await waitFor(() => expect(screen.getAllByTestId("chat-library-card").map((card) => card.dataset.access))
      .toEqual(["closed", "closed"]));
    await act(async () => rerender(rows(["first", "second"])));

    expect(screen.getAllByTestId("chat-library-card").map((card) => card.dataset.access))
      .toEqual(["closed", "closed"]);
    expect(chatLibraryLinks).toHaveBeenCalledTimes(1);
  });

  it("l2 a member without access sees the title and kind, no Open, and asks for access", async () => {
    const client = {
      chatLibraryLinks: vi.fn(async () => ({ links: [{ doc: "doc_plan", title: "Billing plan", kind: "plan", access: false }] })),
      writeSharedDesign: vi.fn(async () => ({ access_request: { role: "comment" } })),
    } as unknown as DaemonClient;
    render(<MessageRow message={message} me={ME} client={client} navigate={vi.fn()} />);
    const card = await screen.findByTestId("chat-library-card");
    await waitFor(() => expect(card.dataset.access).toBe("closed"));
    expect(card.textContent).toContain("Billing plan");
    expect(card.querySelector("[data-action=library-open]")).toBeNull();
    fireEvent.click(card.querySelector<HTMLElement>("[data-action=library-ask]")!);
    await waitFor(() => expect(card.querySelector<HTMLElement>("[data-action=library-ask]")!.dataset.state).toBe("asked"));
  });

  it("l2 Ask a teammate sends a request to take the plan to the teammate picked", async () => {
    const client = {
      chatMembers: vi.fn(async () => ({ members: [{ kind: "person", sub: "usr_jon", name: "Jon" }, { kind: "person", sub: ME, name: "Me" }] })),
      chatAskTeammate: vi.fn(async () => ({ client_id: "k", state: "waiting" })),
    } as unknown as AskClient;
    render(<AskTeammate client={client} docId="doc_plan" title="Billing plan" me={ME}
      convs={[{ conv: "c_backlog", type: "channel", name: "backlog" }]} />);
    fireEvent.click(screen.getByRole("button", { name: "Ask a teammate…" }));
    fireEvent.change(screen.getByLabelText("Conversation to ask in"), { target: { value: "c_backlog" } });
    const who = screen.getByLabelText<HTMLSelectElement>("Teammate to ask");
    await waitFor(() => expect(who.disabled).toBe(false));
    expect([...who.options].map((o) => o.value)).toEqual(["", "usr_jon"]);      // never the person themselves
    fireEvent.change(who, { target: { value: "usr_jon" } });
    fireEvent.click(screen.getByRole("button", { name: "Ask" }));
    expect((await screen.findByRole("status")).dataset.state).toBe("asked");
  });
});
