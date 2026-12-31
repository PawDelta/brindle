import { EditorView } from "@codemirror/view";
import { act, fireEvent, render, screen, within } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";
import type { DaemonClient } from "../../api/client";
import type { ChatPostDTO } from "../../store/chat";
import { createAppStore } from "../../store/store";
import { StoreContext } from "../../store/useStore";
import { clearChatDrafts, Composer } from "../Session/Chat/Composer";
import { ChatProse } from "./ChatProse";
import { MessageAttachments } from "./MessageAttachments";
import { useChatSend } from "./Pending";
import "./codeLanguages";   // loaded before the tests: the first preview would wait for it

const noop = () => {};
const conv = { conv: "c", type: "channel" as const, name: "general" };
const post: ChatPostDTO = { id: "c:1", seq: 1, at: 1, kind: "message" };

function accountStore() {
  const store = createAppStore();
  store.dispatch({ type: "chat_state", state: { on: true, link: "live", org: "org", me: { sub: "me" }, conversations: [conv] } });
  return store;
}

afterEach(() => {
  clearChatDrafts();
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
});

it("edits an attached draft and sends the replacement as a normal file", async () => {
  const uploads = new Map<string, { name: string; text: string }>();
  let received: { name: string; text: string }[] = [];
  const client = {
    chatUpload: async (_: string, file: { name: string; data_base64: string }) => {
      const id = `file-${uploads.size}`;
      uploads.set(id, { name: file.name, text: Buffer.from(file.data_base64, "base64").toString("utf8") });
      return { file: id, name: file.name };
    },
    chatPost: async (_: string, body: { files: string[]; client_id: string }) => {
      received = body.files.map((id) => uploads.get(id)!);
      return { conv: "c", client_id: body.client_id, state: "waiting" };
    },
  } as unknown as DaemonClient;
  function Draft() {
    const send = useChatSend(client, "c");
    return <Composer compact="reply" teamChatFiles value="" onText={noop} onSend={send} placeholder="Reply" draftKey="chat:c:1" />;
  }
  render(<StoreContext.Provider value={accountStore()}><Draft /></StoreContext.Provider>);
  fireEvent.click(screen.getByRole("button", { name: "Add to message" }));
  fireEvent.click(screen.getByRole("button", { name: "Code" }));
  const dialog = await screen.findByRole("dialog");
  const typing = () => within(dialog).getByRole("textbox", { name: "Code" });
  const replace = (element: HTMLElement, text: string) => {
    const view = EditorView.findFromDOM(element.closest<HTMLElement>(".cm-editor")!)!;
    act(() => view.dispatch({ changes: { from: 0, to: view.state.doc.length, insert: text } }));
  };
  const name = within(dialog).getByRole<HTMLInputElement>("textbox", { name: "File name" });
  const language = within(dialog).getByRole<HTMLSelectElement>("combobox", { name: "Language" });
  fireEvent.change(language, { target: { value: "TypeScript" } });
  expect(name.value).toBe("snippet.ts");
  fireEvent.change(name, { target: { value: "cafe" } });
  fireEvent.change(language, { target: { value: "Dockerfile" } });
  expect(within(dialog).getByRole("status").textContent).toContain("Dockerfile");
  fireEvent.change(language, { target: { value: "CMake" } });
  expect(within(dialog).getByRole("status").textContent).toContain("CMakeLists.txt");
  fireEvent.change(language, { target: { value: "Python" } });
  expect(within(dialog).getByRole("status").textContent).toContain("cafe.py");
  replace(typing(), 'print("before")');
  fireEvent.keyDown(typing(), { key: "Escape" });
  expect(screen.getByRole("alertdialog")).toBeTruthy();
  fireEvent.click(screen.getByRole("button", { name: "Keep editing" }));
  await act(async () => { fireEvent.click(within(dialog).getByRole("button", { name: "Attach" })); });
  const chip = await screen.findByTestId("attachment-chip");
  expect(document.activeElement).toBe(screen.getByRole("textbox", { name: "Reply" }));
  fireEvent.click(within(chip).getByRole("button", { name: /^cafe\.py/ }));
  const reopened = screen.getByRole("dialog");
  const reopenedLanguage = within(reopened).getByRole<HTMLSelectElement>("combobox", { name: "Language" });
  expect(reopenedLanguage.value).toBe("Python");
  expect(reopenedLanguage.disabled).toBe(true);
  const code = within(reopened).getByRole("textbox", { name: "Code" });
  expect(code.textContent).toBe('print("before")');
  // A changed name is work too: closing asks first.
  const reopenedName = within(reopened).getByRole<HTMLInputElement>("textbox", { name: "File name" });
  fireEvent.change(reopenedName, { target: { value: "other.py" } });
  fireEvent.keyDown(reopenedName, { key: "Escape" });
  fireEvent.click(within(reopened).getByRole("button", { name: "Keep editing" }));
  fireEvent.change(reopenedName, { target: { value: "cafe.py" } });
  replace(code, 'print("café")');
  await act(async () => { fireEvent.click(within(reopened).getByRole("button", { name: "Attach" })); });
  const send = await screen.findByRole("button", { name: "Send" });
  await vi.waitFor(() => expect((send as HTMLButtonElement).disabled).toBe(false));
  await act(async () => { fireEvent.click(send); });
  expect(received).toEqual([{ name: "cafe.py", text: 'print("café")' }]);
  expect(screen.queryByTestId("attachment-chip")).toBeNull();
});

function files(entries: NonNullable<ChatPostDTO["files"]>, read: DaemonClient["chatFileBytes"], store = accountStore()) {
  return render(<StoreContext.Provider value={store}>
    <MessageAttachments message={{ ...post, files: entries }} client={{ chatFileBytes: read } as DaemonClient} navigate={noop} />
  </StoreContext.Provider>);
}

it("fetches near the viewport, expands in place, and copies the complete source", async () => {
  const observers = new Map<Element, IntersectionObserverCallback>();
  vi.stubGlobal("IntersectionObserver", class {
    constructor(private callback: IntersectionObserverCallback) {}
    observe(element: Element) { observers.set(element, this.callback); }
    disconnect() {}
  });
  const text = Array.from({ length: 14 }, (_, i) => `const line_${i + 1} = true;`).join("\n");
  const reads: string[] = [];
  const clipboard: string[] = [];
  vi.stubGlobal("navigator", Object.assign(Object.create(navigator), { clipboard: {
    writeText: async (value: string) => { clipboard.push(value); },
  } }));
  files([{ file: "source", name: "snippet.ts", type: "video/mp2t", size: text.length }], async (file) => {
    reads.push(file);
    return new Blob([text]);
  });
  expect(reads).toEqual([]);
  const row = screen.getByTestId("chat-file");
  act(() => observers.get(row)!([{ isIntersecting: true } as IntersectionObserverEntry], {} as IntersectionObserver));
  const card = await screen.findByTestId("chat-code-card");
  const expand = within(card).getByRole("button", { expanded: false });
  expect(card.textContent).toContain("line_12 = true");
  expect(card.textContent).not.toContain("line_13 = true");
  await act(async () => { fireEvent.click(within(card).getByRole("button", { name: "Copy" })); });
  expect(clipboard).toEqual([text]);
  fireEvent.click(expand);
  expect(within(row).getByTestId("chat-code-card")).toBe(card);
  expect(card.textContent).toContain("line_14 = true");
});

it("leaves oversized and binary source files downloadable without previewing them", async () => {
  const reads: string[] = [];
  const binary = new Blob([new Uint8Array([65, 0, 66])]);
  const readBytes = binary.arrayBuffer.bind(binary);
  let finished!: () => void;
  const decoded = new Promise<void>((resolve) => { finished = resolve; });
  vi.spyOn(binary, "arrayBuffer").mockImplementation(async () => {
    const bytes = await readBytes();
    finished();
    return bytes;
  });
  files([
    { file: "large", name: "large.py", size: 256 * 1024 + 1 },
    { file: "binary", name: "recording.ts", type: "video/mp2t", size: 3 },
  ], async (file) => {
    reads.push(file);
    return binary;
  });
  await act(async () => { await decoded; });
  expect(reads).toEqual(["binary"]);
  expect(screen.getAllByTestId("chat-file")).toHaveLength(2);
  expect(screen.queryByTestId("chat-code-card")).toBeNull();
});

it("shows a named plain-text snippet in place", async () => {
  files([{ file: "notes", name: "notes.txt", type: "text/plain" }], async () => new Blob(["one\ntwo"]));
  expect((await screen.findByTestId("chat-code-card")).querySelector("code")?.textContent).toBe("one\ntwo");
});

it.each([["source.py", "text/plain"], ["shot.png", "image/png"]])(
  "reads %s again when chat dropped and came back before the read failed", async (name, type) => {
    const store = accountStore();
    const link = (link: "live" | "offline") => act(() => store.dispatch({ type: "chat_state",
      state: { on: true, link, org: "org", me: { sub: "me" }, conversations: [conv] } }));
    const fail: (() => void)[] = [];
    files([{ file: "f", name, type }], () => new Promise((_, reject) => { fail.push(() => reject(new Error("dropped"))); }), store);
    await vi.waitFor(() => expect(fail).toHaveLength(1));
    link("offline");
    link("live");
    await act(async () => { fail[0](); });
    await vi.waitFor(() => expect(fail).toHaveLength(2));
  });

it("renders markup in attachments and fenced code as literal text", async () => {
  const source = '<img src="invalid" onerror="alert(1)">';
  files([{ file: "html", name: "source.html" }], async () => new Blob([source]));
  const card = await screen.findByTestId("chat-code-card");
  expect(card.querySelector("code")?.textContent).toBe(source);
  expect(card.querySelector("img")).toBeNull();
  const fence = ["~~~html", ...Array<string>(20).fill("<!-- line -->"), source, "~~~"].join("\n");
  const { container } = render(<ChatProse text={fence} />);
  const fenced = within(container).getByTestId("chat-code-card");
  fireEvent.click(within(fenced).getByRole("button", { expanded: false }));
  expect(fenced.querySelector("code")?.textContent).toContain(source);
  expect(fenced.querySelector("img")).toBeNull();
});
