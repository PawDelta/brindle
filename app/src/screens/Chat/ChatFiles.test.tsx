import { act, cleanup, fireEvent, render, renderHook, screen, within } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";
import type { DaemonClient } from "../../api/client";
import type { ChatConvDTO, ChatPendingDTO, ChatPostDTO } from "../../store/chat";
import { createAppStore } from "../../store/store";
import { StoreContext } from "../../store/useStore";
import { clearChatDrafts, Composer } from "../Session/Chat/Composer";
import { ChannelView } from "./ChannelView";
import { MessageRow } from "./MessageRow";
import { useChatSend } from "./Pending";

const conversation = { conv: "c", type: "channel" as const, name: "general" };
const post: ChatPostDTO = { id: "c:1", seq: 1, at: 1, kind: "message" };
const pending: ChatPendingDTO = { conv: "c", client_id: "queued", state: "waiting" };
const accountStore = (rows: ChatConvDTO[] = [conversation]) => {
  const store = createAppStore();
  store.dispatch({ type: "chat_state", state: { on: true, link: "live", org: "org", me: { sub: "me" }, conversations: rows } });
  return store;
};
const noop = () => {};

afterEach(() => {
  cleanup();
  clearChatDrafts();
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
});

it("opens a raster preview larger, keeps download available, and releases the preview on signout", async () => {
  const store = accountStore();
  const revoked: string[] = [];
  let urls = 0;
  vi.stubGlobal("URL", class extends URL {
    static createObjectURL() { return `blob:preview-${++urls}`; }
    static revokeObjectURL(url: string) { revoked.push(url); }
  });
  const saved = vi.spyOn(HTMLAnchorElement.prototype, "click").mockImplementation(noop);
  const client = { chatFileBytes: async () => new Blob(["bytes"]) } as unknown as DaemonClient;
  render(<StoreContext.Provider value={store}>
    <MessageRow message={{ ...post, files: [
      { file: "png", name: "shot.png", type: "image/png" },
      { file: "svg", name: "drawing.svg", type: "image/svg+xml" },
    ] }} me="me" client={client} navigate={noop} />
  </StoreContext.Provider>);
  const preview = await screen.findByRole("button", { name: "Open shot.png" });
  expect(screen.queryByRole("img", { name: "drawing.svg" })).toBeNull();
  fireEvent.click(preview);
  expect(within(screen.getByRole("dialog")).getByRole("img", { name: "shot.png" })).toBeTruthy();
  await act(async () => { fireEvent.click(screen.getByRole("button", { name: "Download shot.png" })); });
  expect(saved).toHaveBeenCalledOnce();
  act(() => store.dispatch({ type: "chat_state", state: { on: false } }));
  expect(screen.queryByRole("dialog")).toBeNull();
  expect(revoked).toContain("blob:preview-1");
});

it("shows a preview that could not load while offline once chat is back", async () => {
  const store = accountStore();
  const link = (link: "offline" | "live") => act(async () => store.dispatch({ type: "chat_state",
    state: { on: true, link, org: "org", me: { sub: "me" }, conversations: [conversation] } }));
  await link("offline");
  vi.stubGlobal("URL", class extends URL {
    static createObjectURL() { return "blob:preview"; }
    static revokeObjectURL() {}
  });
  const chatFileBytes = vi.fn(async () => new Blob(["bytes"])).mockRejectedValueOnce(new Error("offline"));
  await act(async () => { render(<StoreContext.Provider value={store}>
    <MessageRow message={{ ...post, files: [{ file: "png", name: "shot.png", type: "image/png" }] }}
      me="me" client={{ chatFileBytes } as unknown as DaemonClient} navigate={noop} />
  </StoreContext.Provider>); });
  expect(screen.queryByRole("img", { name: "shot.png" })).toBeNull();
  await link("live");
  expect(screen.getByRole("img", { name: "shot.png" })).toBeTruthy();
  await link("offline");
  await link("live");
  expect(chatFileBytes).toHaveBeenCalledTimes(2);   // a preview that is showing is not read again
});

it("reads an image as its message comes near and lets it go as it leaves, unless it is open", async () => {
  let near: IntersectionObserverCallback = noop;
  const revoked = vi.fn();
  const moves = (isIntersecting: boolean) => act(async () => near([{ isIntersecting } as IntersectionObserverEntry], {} as IntersectionObserver));
  vi.stubGlobal("IntersectionObserver", class {
    constructor(callback: IntersectionObserverCallback) { near = callback; }
    observe() {}
    disconnect() {}
  });
  vi.stubGlobal("URL", class extends URL {
    static createObjectURL() { return "blob:preview"; }
    static revokeObjectURL = revoked;
  });
  const chatFileBytes = vi.fn(async () => new Blob(["bytes"]));
  await act(async () => { render(<StoreContext.Provider value={accountStore()}>
    <MessageRow message={{ ...post, files: [{ file: "png", name: "shot.png", type: "image/png" }] }}
      me="me" client={{ chatFileBytes } as unknown as DaemonClient} navigate={noop} />
  </StoreContext.Provider>); });
  expect(chatFileBytes).not.toHaveBeenCalled();
  await moves(true);
  fireEvent.click(screen.getByRole("button", { name: "Open shot.png" }));
  await moves(false);
  expect(revoked).not.toHaveBeenCalled();
  await act(async () => { fireEvent.keyDown(screen.getByRole("dialog"), { key: "Escape" }); });
  expect(revoked).toHaveBeenCalledOnce();
  expect(screen.queryByRole("img", { name: "shot.png" })).toBeNull();
  await moves(true);
  expect(screen.getByRole("img", { name: "shot.png" })).toBeTruthy();
});

it("posts the staged names for a file-only draft and hides the duplicate body with a masking note", async () => {
  const store = accountStore();
  const files = [{ file: "one", name: "screen_shot.png" }, { file: "two", name: "notes.txt" }];
  let posted!: ChatPostDTO;
  let uploads = 0;
  const client = {
    chatUpload: async (_conv: string, file: { name: string }) => { uploads++; return file.name.endsWith(".png") ? files[0] : files[1]; },
    chatPost: async (_conv: string, body: { text: string; files: string[]; client_id: string }) => {
      if (!body.text.trim()) throw new Error("Missing message body");
      posted = { ...post, text: body.text + "\n\n(notes.txt: secrets were masked before upload)",
        files: body.files.map((id) => files.find((file) => file.file === id)!) };
      return { ...pending, client_id: body.client_id };
    },
  } as unknown as DaemonClient;
  const { result } = renderHook(() => useChatSend(client, "c"), {
    wrapper: ({ children }) => <StoreContext.Provider value={store}>{children}</StoreContext.Provider>,
  });
  const empty = { text: "", files: [], mentions: [], here: false };
  await expect(result.current(empty)).rejects.toThrow();
  // Their names fit, but not beside the daemon's notice that names them again.
  const tooMany = Array.from({ length: 60 }, (_, i) => ({ name: `${i}`.padEnd(160, "x"), data_base64: "YQ==" }));
  await expect(result.current({ ...empty, files: tooMany })).rejects.toThrow();
  expect(uploads).toBe(0);
  await act(async () => { await result.current({ ...empty, files: [{ name: " ", data_base64: "YQ==" }] }); });   // stored as "attachment"
  await act(async () => {
    await result.current({ ...empty, files: ["screen shot.png", "notes.txt"].map((name) => ({ name, data_base64: "YQ==" })) });
  });
  const show = (message: ChatPostDTO) => <MessageRow message={message} me="me" client={client} navigate={noop} />;
  const view = render(show(posted));
  expect(screen.getAllByTestId("chat-file")).toHaveLength(2);
  expect(screen.getByTestId("message-row").textContent).not.toContain("secrets were masked before upload");
  expect(screen.getByTestId("message-row").querySelector('[data-field="masked"]')).toBeTruthy();
  view.rerender(show({ ...posted, text: "screen_shot.png\nnotes.txt" }));
  expect(screen.getByTestId("message-row").textContent?.match(/notes\.txt/g)).toHaveLength(1);
  view.rerender(show({ ...posted, text: "Please check notes.txt" }));
  expect(screen.getByText("Please check notes.txt")).toBeTruthy();
});

it("drops files onto a channel, thread and DM and sends them from the respective drafts", async () => {
  vi.stubGlobal("innerWidth", 1280);
  const store = accountStore([conversation, { conv: "dm", type: "dm", name: "Maya" }]);
  const sent: Array<{ conv: string; root?: number; files: string[] }> = [];
  const client = {
    docs: async () => ({ docs: [] }),
    chatMessages: async () => ({ messages: [post], pending: [], more: false }),
    chatThread: async () => ({ messages: [], pending: [], more: false }),
    chatPeople: async () => ({ people: [] }),
    chatChannelPlans: async () => ({ plans: [] }),
    chatRead: async () => ({}),
    chatUpload: async (_conv: string, file: { name: string }) => ({ file: file.name, name: file.name }),
    chatPost: async (conv: string, body: { root?: number; files: string[]; client_id: string }) => {
      sent.push({ conv, root: body.root, files: body.files });
      return { ...pending, conv, client_id: body.client_id };
    },
  } as unknown as DaemonClient;
  const show = (conv: string, thread?: number) => <StoreContext.Provider value={store}>
    <ChannelView client={client} conv={conv} thread={thread} navigate={noop} />
  </StoreContext.Provider>;
  const view = render(show("c", 1));
  const dropAndSend = async (list: string, composer: string, file: string) => {
    fireEvent.drop(screen.getByRole("log", { name: list }), { dataTransfer: { types: ["Files"], files: [new File(["a"], file)] } });
    const box = within(screen.getByTestId(composer));
    await box.findByTestId("attachment-chip");
    await act(async () => { fireEvent.keyDown(box.getByRole("textbox"), { key: "Enter" }); });
    expect(box.queryByTestId("attachment-chip")).toBeNull();
  };
  await dropAndSend("Messages", "composer", "channel.txt");
  await dropAndSend("Replies", "thread-composer", "thread.txt");
  view.rerender(show("dm"));
  await dropAndSend("Messages", "composer", "direct.txt");
  expect(sent).toEqual([
    { conv: "c", files: ["channel.txt"] },
    { conv: "c", root: 1, files: ["thread.txt"] },
    { conv: "dm", files: ["direct.txt"] },
  ]);
});

it("holds a message while its screenshot is still shrinking, and keeps the screenshot in that draft", async () => {
  let decoded: (image: unknown) => void = noop;
  vi.stubGlobal("createImageBitmap", () => new Promise((done) => { decoded = done; }));
  vi.spyOn(HTMLCanvasElement.prototype, "getContext").mockReturnValue({ drawImage: noop } as unknown as CanvasRenderingContext2D);
  vi.spyOn(HTMLCanvasElement.prototype, "toBlob").mockImplementation((done, type) => done(new Blob(["fit"], { type })));
  const send = vi.fn();
  const box = (key: string) => <Composer compact="message" teamChatFiles value="look" onText={noop} onSend={send} placeholder="Message" draftKey={key} />;
  const { rerender } = render(box("slow"));
  const screenshot = new File([new Uint8Array(8 * 1024 * 1024 + 1)], "screenshot.jpg", { type: "image/jpeg" });
  await act(async () => { fireEvent.paste(screen.getByRole("textbox"), { clipboardData: { getData: () => "", files: [screenshot] } }); });
  await act(async () => { fireEvent.keyDown(screen.getByRole("textbox"), { key: "Enter" }); });
  expect(send).not.toHaveBeenCalled();
  rerender(box("elsewhere"));
  await act(async () => { decoded({ width: 3000, height: 2000, close: noop }); });
  expect(screen.queryByTestId("attachment-chip")).toBeNull();
  rerender(box("slow"));
  await screen.findByTestId("attachment-chip");
  await act(async () => { fireEvent.keyDown(screen.getByRole("textbox"), { key: "Enter" }); });
  expect(send.mock.calls[0][0].files).toHaveLength(1);
});

it("fits an oversized screenshot, preserves a small image's bytes, and keeps both when another file is refused", async () => {
  vi.stubGlobal("createImageBitmap", async () => ({ width: 3000, height: 2000, close: noop }));
  vi.spyOn(HTMLCanvasElement.prototype, "getContext").mockReturnValue({ drawImage: noop } as unknown as CanvasRenderingContext2D);
  vi.spyOn(HTMLCanvasElement.prototype, "toBlob").mockImplementation((done, type) => done(new Blob(["fit"], { type })));
  const send = vi.fn();
  render(<Composer compact="message" teamChatFiles value="" onText={noop} onSend={send} placeholder="Message" draftKey="fit" />);
  const bytes = new Uint8Array(8 * 1024 * 1024 + 1);
  bytes.set([73, 68, 65, 84], 12); // IDAT marker in the header of the mocked still PNG
  const screenshot = new File([bytes], "screenshot.png", { type: "image/png" });
  screenshot.arrayBuffer = async () => bytes.buffer;
  fireEvent.paste(screen.getByRole("textbox"), { clipboardData: { getData: () => "", files: [
    screenshot,
    new File(["small"], "small.png", { type: "image/png" }),
    new File([bytes], "archive.zip"),
  ] } });
  await screen.findByRole("alert");
  expect(screen.getAllByTestId("attachment-chip")).toHaveLength(2);
  await act(async () => { fireEvent.keyDown(screen.getByRole("textbox"), { key: "Enter" }); });
  expect(send.mock.calls[0][0].files).toEqual([
    { name: "screenshot.png", data_base64: btoa("fit") },
    { name: "small.png", data_base64: btoa("small") },
  ]);
});
