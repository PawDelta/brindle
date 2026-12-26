/** The three ChatBox owners, through user events and the state they leave, not mocks.
 * send: composer; queue: option A; paste|drop: attachments and large text.
 */
import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, describe, expect, it } from "vitest";
import { DaemonClient, DaemonError } from "../../../api/client";
import type { ChatMessageDTO, ChatResultDTO, QueuedChatMessageDTO } from "../../../api/schema";
import { useState } from "react";
import { nativeChat } from "../Native/chat";
import { ChatBox, clearChatDrafts } from "./ChatBox";
import { Composer, useDraftText } from "./Composer";
import type { MentionScope } from "../Visuals/Mentions";

afterEach(() => {
  cleanup();
  clearChatDrafts();
});

class ChatServer {
  delivered: ChatMessageDTO[] = [];
  queue: QueuedChatMessageDTO[] = [];
  busy = false;
  fail = false;
  private nextId = 0;

  async chatSend(_agent: string, message: ChatMessageDTO): Promise<ChatResultDTO> {
    if (this.fail) throw new Error("unavailable");
    if (this.busy) return this.chatEnqueue(_agent, message);
    this.delivered.push(message);
    return { status: "delivered" };
  }
  async chatEnqueue(_agent: string, message: ChatMessageDTO): Promise<ChatResultDTO> {
    const id = String(++this.nextId);
    this.queue.push({ id, text: message.text, attachments: message.attachments?.map((a) => a.name) ?? [] });
    return { status: "queued", message_id: id };
  }
  async chatRemove(_agent: string, id: string) {
    this.queue = this.queue.filter((item) => item.id !== id);
    return { removed: id };
  }
  async chatSendNow(_agent: string, id: string): Promise<ChatResultDTO> {
    const item = this.queue.find((item) => item.id === id)!;
    this.delivered.push({ text: item.text });
    await this.chatRemove(_agent, id);
    return { status: "delivered", message_id: id };
  }
}

function mount(server = new ChatServer(), activityClient?: DaemonClient) {
  const props = () => ({ client: server, activityClient, agentId: "a", busy: server.busy, queue: [...server.queue], onChanged: refresh });
  const view = render(<ChatBox {...props()} />);
  function refresh() { view.rerender(<ChatBox {...props()} />); }
  return { server, view };
}
const editor = () => screen.getByRole("textbox") as HTMLTextAreaElement;
const type = (text: string) => fireEvent.change(editor(), { target: { value: text } });
const send = () => fireEvent.click(screen.getByRole("button", { name: /^send$/i }));
const paste = (text: string) => fireEvent.paste(editor(), { clipboardData: { getData: () => text, files: [] } });

it("attests keyboard input in native chat and leaves pasted drafts unattested", async () => {
  const typed: string[] = [];
  const client = new DaemonClient({
    baseUrl: "http://daemon.test", token: "test",
    fetch: async (_input, request) => {
      const message = JSON.parse(String(request?.body));
      if (message.typed) typed.push(message.text);
      return Response.json({ status: "delivered" });
    },
  });
  render(<ChatBox client={nativeChat(client)} native agentId="a" busy={false} queue={[]} />);
  type("Use Opus");
  send();
  await waitFor(() => expect(editor().value).toBe(""));
  paste("Use Sonnet");
  send();
  await waitFor(() => expect(editor().value).toBe(""));
  expect(typed).toEqual(["Use Opus"]);
});

it.each([false, true])("counts app activity after a supervisor message is accepted (busy: %s)", async (busy) => {
  const requests: string[] = [];
  const activityClient = new DaemonClient({
    baseUrl: "http://daemon.test", token: "test",
    fetch: async (input) => {
      requests.push(new URL(String(input)).pathname);
      return Response.json({ ok: true });
    },
  });
  const server = new ChatServer();
  server.busy = busy;
  mount(server, activityClient);
  type("Check the logs");
  expect(requests).toEqual([]);
  send();
  await waitFor(() => expect(editor().value).toBe(""));
  expect((busy ? server.queue : server.delivered).map((message) => message.text)).toEqual(["Check the logs"]);
  expect(requests).toEqual(["/v1/active-ping/send"]);
});

describe("ChatBox send owner", () => {
  it("send submits a multiline draft once and clears it after success", async () => {
    const { server } = mount();
    type("First\nSecond");
    fireEvent.keyDown(editor(), { key: "Enter", shiftKey: true });
    expect(server.delivered).toEqual([]);
    fireEvent.keyDown(editor(), { key: "Enter", isComposing: true });
    expect(server.delivered).toEqual([]);
    fireEvent.keyDown(editor(), { key: "Enter" });
    await waitFor(() => expect(server.delivered.map((m) => m.text)).toEqual(["First\nSecond"]));
    expect(editor().value).toBe("");
  });

  it("send stays locked for a request in flight when an earlier one finishes its refresh", async () => {
    const server = new ChatServer();
    const sent: string[] = [];
    let deliver!: () => void;
    let refreshed!: () => void;
    const client = {
      // The first message is delivered at once; the second waits on the engine.
      chatSend: (agent: string, message: ChatMessageDTO) => {
        sent.push(message.text);
        return sent.length === 1 ? server.chatSend(agent, message) : new Promise<ChatResultDTO>((done) => { deliver = () => done(server.chatSend(agent, message)); });
      },
      chatEnqueue: (agent: string, message: ChatMessageDTO) => server.chatEnqueue(agent, message),
      chatRemove: (agent: string, id: string) => server.chatRemove(agent, id),
      chatSendNow: (agent: string, id: string) => server.chatSendNow(agent, id),
    };
    // The first message's snapshot refresh is slow; later ones come at once.
    let refreshes = 0;
    const onChanged = () => (++refreshes === 1 ? new Promise<void>((done) => { refreshed = done; }) : Promise.resolve());
    render(<ChatBox client={client} agentId="a" busy={false} queue={[]} onChanged={onChanged} />);
    type("One");
    send();
    await waitFor(() => expect(editor().value).toBe(""));
    type("Two");
    fireEvent.keyDown(editor(), { key: "Enter" });
    await waitFor(() => expect(sent).toEqual(["One", "Two"]));
    // The first request ends while the second is still out: Enter must not send the second again.
    await act(async () => refreshed());
    fireEvent.keyDown(editor(), { key: "Enter" });
    await act(async () => {});
    expect(sent).toEqual(["One", "Two"]);
    await act(async () => deliver());
    await waitFor(() => expect(server.delivered.map((m) => m.text)).toEqual(["One", "Two"]));
    expect(editor().value).toBe("");
  });

  it("send failure preserves the draft and exposes an error state", async () => {
    const server = new ChatServer();
    server.fail = true;
    mount(server);
    type("Keep my draft");
    send();
    await screen.findByRole("alert");
    expect(editor().value).toBe("Keep my draft");
    expect(server.delivered).toEqual([]);
  });

  it("send keeps long typed text editable with a bounded scrolling composer", () => {
    mount();
    const text = Array.from({ length: 60 }, (_, i) => `typed line ${i}`).join("\n");
    type(text);
    expect(editor().value).toBe(text);
    expect(screen.queryByTestId("paste-chip")).toBeNull();
    // The declared limit: this jsdom computes vh against its own window, so the computed value is in px.
    expect(screen.getByTestId("chat-composer").style.maxHeight).toBe("40vh");
    expect(getComputedStyle(editor()).overflowY).toBe("auto");
  });
});

describe("ChatBox Stop", () => {
  it("Stop cancels the running turn once, however often it is clicked while that is on its way", async () => {
    let stops = 0;
    let finish!: () => void;
    const onStop = () => {
      stops += 1;
      return new Promise<void>((resolve) => { finish = resolve; });
    };
    const server = new ChatServer();
    const { view } = mount(server);
    expect(screen.queryByTestId("chat-stop")).toBeNull();    // nothing is running
    view.rerender(<ChatBox client={server} agentId="a" busy queue={[]} agent="developer" onStop={onStop} />);
    fireEvent.click(screen.getByTestId("chat-stop"));
    fireEvent.click(screen.getByTestId("chat-stop"));
    expect(stops).toBe(1);
    await act(async () => finish());
    fireEvent.click(screen.getByTestId("chat-stop"));
    expect(stops).toBe(2);
  });
});

describe("ChatBox queue owner", () => {
  it("queue busy Send holds the full draft and shows a compact chip inside the box", async () => {
    const server = new ChatServer();
    server.busy = true;
    mount(server);
    const text = "Next task\n" + "more context\n".repeat(24);
    type(text);
    send();
    await waitFor(() => expect(server.queue.map((m) => m.text)).toEqual([text]));
    expect(server.delivered).toEqual([]);
    const chip = within(screen.getByTestId("chat-composer")).getByTestId("queue-chip");
    expect(chip.getAttribute("data-lines")).toBe("25");
    expect(getComputedStyle(within(chip).getByTestId("queue-preview")).whiteSpace).toBe("nowrap");
    expect(editor().value).toBe("");
  });

  it("queue remove deletes only its chip without sending it", async () => {
    const server = new ChatServer();
    await server.chatEnqueue("a", { text: "Remove" });
    await server.chatEnqueue("a", { text: "Keep" });
    mount(server);
    const chip = screen.getAllByTestId("queue-chip")[0];
    fireEvent.click(within(chip).getByRole("button", { name: /remove/i }));
    await waitFor(() => expect(server.queue.map((m) => m.text)).toEqual(["Keep"]));
    expect(server.delivered).toEqual([]);
    expect(screen.getAllByTestId("queue-chip")).toHaveLength(1);
  });

  it("queue Send now sends the selected chip and preserves the others", async () => {
    const server = new ChatServer();
    await server.chatEnqueue("a", { text: "Keep waiting" });
    await server.chatEnqueue("a", { text: "Urgent" });
    mount(server);
    fireEvent.click(within(screen.getAllByTestId("queue-chip")[1]).getByRole("button", { name: /send now/i }));
    await waitFor(() => expect(server.delivered.map((m) => m.text)).toEqual(["Urgent"]));
    expect(server.queue.map((m) => m.text)).toEqual(["Keep waiting"]);
  });

  it("queue Send now refused for an unanswered permission request marks that chip, not an error", async () => {
    const server = new ChatServer();
    await server.chatEnqueue("a", { text: "Other" });
    await server.chatEnqueue("a", { text: "Blocked" });
    server.chatSendNow = async () => { throw new DaemonError("permission_pending", "answer it first", 409); };
    mount(server);
    fireEvent.click(within(screen.getAllByTestId("queue-chip")[1]).getByRole("button", { name: /send now/i }));
    const note = await within(screen.getAllByTestId("queue-chip")[1]).findByTestId("queue-note");
    expect(note.getAttribute("data-state")).toBe("permission-pending");
    expect(within(screen.getAllByTestId("queue-chip")[0]).queryByTestId("queue-note")).toBeNull();
    expect(screen.queryByRole("alert")).toBeNull();
    expect(server.queue.map((m) => m.text)).toEqual(["Other", "Blocked"]);
  });
});

describe("ChatBox paste/drop owner", () => {
  it.each([
    ["line threshold", "line\n".repeat(31)],
    ["UTF-8 byte threshold", "✓".repeat(1400)],
  ])("paste above the %s previews and sends the entire content", async (_case, text) => {
    const { server } = mount();
    type("Please inspect");
    paste(text);
    const chip = screen.getByTestId("paste-chip");
    expect(editor().value).toBe("Please inspect");
    fireEvent.click(within(chip).getByRole("button", { name: /preview/i }));
    const preview = screen.getByRole("dialog");
    expect(preview.textContent).toContain(text.split("\n")[0]);
    expect(within(preview).queryByRole("textbox")).toBeNull();
    fireEvent.keyDown(preview, { key: "Escape" });
    expect(screen.queryByRole("dialog")).toBeNull();
    send();
    await waitFor(() => expect(server.delivered.map((m) => m.text)).toEqual([`Please inspect\n${text}`]));
  });

  it("paste at both limits stays inline at the current selection", () => {
    mount();
    type("Before after");
    editor().setSelectionRange(7, 7);
    const text = "x".repeat(4067) + "\n".repeat(29); // 4096 bytes, 30 lines.
    paste(text);
    expect(editor().value).toBe(`Before ${text}after`);
    expect(screen.queryByTestId("paste-chip")).toBeNull();
  });

  it("paste chip removal preserves the typed draft", () => {
    mount();
    type("Keep this");
    paste("x".repeat(4097));
    fireEvent.click(within(screen.getByTestId("paste-chip")).getByRole("button", { name: /remove/i }));
    expect(screen.queryByTestId("paste-chip")).toBeNull();
    expect(editor().value).toBe("Keep this");
  });

  it.each(["paste", "picker", "drop"])("attaching an image by %s keeps the typed draft", async (how) => {
    const server = new ChatServer();
    const image = new File([new Uint8Array([137, 80, 78, 71])], "shot.png", { type: "image/png" });
    const props = (droppedFiles?: File[]) => ({ client: server, agentId: "a", busy: false, queue: [], droppedFiles });
    const view = render(<ChatBox {...props()} />);
    type("Look at this");
    if (how === "paste") fireEvent.paste(editor(), { clipboardData: { getData: () => "", files: [image] } });
    else if (how === "picker") fireEvent.change(screen.getByTestId("chat-file-picker"), { target: { files: [image] } });
    else view.rerender(<ChatBox {...props([image])} />);
    await screen.findByTestId("attachment-chip");
    expect(editor().value).toBe("Look at this");
  });

  it("a box unmounted and mounted again for the same agent keeps its text and chips, another agent's stays apart, and a send empties them", async () => {
    const server = new ChatServer();
    const image = new File([new Uint8Array([137, 80, 78, 71])], "shot.png", { type: "image/png" });
    const box = (agentId: string) => <ChatBox client={server} agentId={agentId} busy={false} queue={[]} />;
    const first = render(box("a"));
    type("Keep me");
    fireEvent.change(screen.getByTestId("chat-file-picker"), { target: { files: [image] } });
    await screen.findByTestId("attachment-chip");
    first.unmount();
    const second = render(box("b"));
    expect(editor().value).toBe("");
    second.unmount();
    render(box("a"));
    expect(editor().value).toBe("Keep me");
    expect(screen.getAllByTestId("attachment-chip")).toHaveLength(1);
    send();
    await waitFor(() => expect(server.delivered).toHaveLength(1));
    cleanup();
    render(box("a"));
    expect(editor().value).toBe("");
    expect(screen.queryByTestId("attachment-chip")).toBeNull();
  });

  it("a send that ends after the box remounted empties the new box, blocks a second send meanwhile", async () => {
    const sent: ChatMessageDTO[] = [];
    let deliver!: () => void;
    const client = {
      chatSend: (_agent: string, message: ChatMessageDTO) => {
        sent.push(message);
        return new Promise<ChatResultDTO>((done) => { deliver = () => done({ status: "delivered" }); });
      },
      chatEnqueue: async (): Promise<ChatResultDTO> => ({ status: "delivered" }),
      chatRemove: async (_a: string, id: string) => ({ removed: id }),
      chatSendNow: async (): Promise<ChatResultDTO> => ({ status: "delivered" }),
    };
    const box = <ChatBox client={client} agentId="a" busy={false} queue={[]} />;
    const image = new File([new Uint8Array([137, 80, 78, 71])], "shot.png", { type: "image/png" });
    const first = render(box);
    type("Sent text");
    fireEvent.change(screen.getByTestId("chat-file-picker"), { target: { files: [image] } });
    await screen.findByTestId("attachment-chip");
    send();
    expect(sent).toHaveLength(1);
    first.unmount();
    render(box);
    expect(editor().value).toBe("Sent text");
    expect((screen.getByRole("button", { name: /^send$/i }) as HTMLButtonElement).disabled).toBe(true);
    fireEvent.keyDown(editor(), { key: "Enter" });
    expect(sent).toHaveLength(1);
    await act(async () => deliver());
    await waitFor(() => expect(editor().value).toBe(""));
    expect(screen.queryByTestId("attachment-chip")).toBeNull();
    cleanup();
    render(box);
    expect(editor().value).toBe("");
    expect(screen.queryByTestId("attachment-chip")).toBeNull();
  });

  it("UC-20 the mention picker opens on words typed before the people arrived", () => {
    const people = { repliesReach: false, people: [{ key: "u_maya", name: "maya", group: "member" as const }] };
    function Box({ loaded }: { loaded?: typeof people }) {
      const [text, setText] = useState("");
      return <Composer value={text} onText={setText} onSend={async () => undefined} placeholder="Message #general" draftKey="f1-picker" attach={false} people={loaded} />;
    }
    const view = render(<Box />);
    const box = screen.getByPlaceholderText("Message #general");
    act(() => box.focus());
    fireEvent.change(box, { target: { value: "@may", selectionStart: 4, selectionEnd: 4 } });
    view.rerender(<Box loaded={people} />);
    expect(screen.getByTestId("mention-list").querySelectorAll("[role=option]")).toHaveLength(1);
  });

  it("UC-20 the mention picker finds a person by their full name, over two words", async () => {
    const people = { repliesReach: false, people: [{ key: "u_sam", name: "sam", full: "Sam Okafor", group: "member" as const },
      { key: "u_maya", name: "maya", group: "member" as const }] };
    function Box({ scope }: { scope: MentionScope }) {
      const [text, setText] = useDraftText("full-name");
      return <Composer value={text} onText={setText} onSend={async () => undefined} placeholder="Message #general" draftKey="full-name" attach={false} people={scope} />;
    }
    const view = render(<Box scope={people} />);
    const box = screen.getByPlaceholderText("Message #general");
    fireEvent.change(box, { target: { value: "@sam oka", selectionStart: 8, selectionEnd: 8 } });
    expect([...screen.getByTestId("mention-list").querySelectorAll("[role=option]")].map((o) => o.getAttribute("data-key"))).toEqual(["u_sam"]);
    // In a direct message where @brindle exists, nobody is offered: it says where to ask.
    view.rerender(<Box scope={{ ...people, askElsewhere: true }} />);
    fireEvent.change(box, { target: { value: "@", selectionStart: 1, selectionEnd: 1 } });
    expect(screen.getByTestId("mention-none").dataset.none).toBe("direct");
    expect(screen.queryByTestId("mention-list")).toBeNull();
    // Enter closes it for that "@" alone: once the send empties the box, a new "@" says it again.
    await act(async () => { fireEvent.keyDown(box, { key: "Enter" }); });
    fireEvent.change(box, { target: { value: "@", selectionStart: 1, selectionEnd: 1 } });
    expect(screen.getByTestId("mention-none").dataset.none).toBe("direct");
  });

  it("Enter on a word that matches only @here sends it as typed, and never picks @here", async () => {
    const sent: string[] = [];
    function Box() {
      const [text, setText] = useDraftText("only-here");       // what the channel's composer keeps its text in
      return <Composer value={text} onText={setText} onSend={async (m) => { sent.push(m.text); }} placeholder="Message #general" draftKey="only-here" attach={false}
        people={{ repliesReach: false, here: true, people: [{ key: "u_maya", name: "maya", group: "member" }] }} />;
    }
    render(<Box />);
    const box = screen.getByPlaceholderText("Message #general") as HTMLTextAreaElement;
    const type = () => fireEvent.change(box, { target: { value: "@all", selectionStart: 4, selectionEnd: 4 } });
    type();
    expect(screen.getByRole("option").getAttribute("aria-selected")).toBe("false");
    // The key is released while the send is still in flight and the box still holds the text.
    act(() => { fireEvent.keyDown(box, { key: "Enter" }); fireEvent.keyUp(box, { key: "Enter" }); });
    expect(screen.queryByTestId("mention-list")).toBeNull();
    await act(async () => {});
    expect(sent).toEqual(["@all"]);
    expect(screen.queryByTestId("mention-list")).toBeNull();
    // Arrowing to it first is a choice.
    type();
    fireEvent.keyDown(box, { key: "ArrowDown" });
    fireEvent.keyDown(box, { key: "Enter" });
    expect(box.value).toBe("@here ");
  });

  it("drop screenshot bytes without a path waits for Send", async () => {
    const server = new ChatServer();
    const file = new File([new Uint8Array([137, 80, 78, 71])], "Screenshot.png", { type: "image/png" });
    render(<ChatBox client={server} agentId="a" busy={false} queue={[]} droppedFiles={[file]} />);
    await screen.findByTestId("attachment-chip");
    expect(server.delivered).toEqual([]);
    send();
    await waitFor(() => expect(server.delivered).toHaveLength(1));
    expect(server.delivered[0].attachments).toEqual([{ name: "Screenshot.png", data_base64: "iVBORw==" }]);
  });
});
