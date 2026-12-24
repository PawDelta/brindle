import { act, cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";
import type { DaemonClient } from "../../api/client";
import type { ChatPostDTO } from "../../store/chat";
import { createAppStore } from "../../store/store";
import { StoreContext } from "../../store/useStore";
import { MessageAttachments } from "./MessageAttachments";

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
});

it("download_actor cancels the download and ignores a late blob after signout", async () => {
  const store = createAppStore();
  const state = { on: true, org: "org", me: { sub: "one", handle: "one" }, conversations: [] };
  store.dispatch({ type: "chat_state", state });
  let resolve!: (blob: Blob) => void;
  const pending = new Promise<Blob>((done) => { resolve = done; });
  let cancelled = false;
  const client = { chatFileBytes: (_file: string, _account: unknown, signal?: AbortSignal) => {
    signal?.addEventListener("abort", () => { cancelled = true; });
    return pending;
  } } as unknown as DaemonClient;
  vi.stubGlobal("URL", class extends URL {
    static createObjectURL() { return "blob:attachment"; }
    static revokeObjectURL() {}
  });
  const save = vi.spyOn(HTMLAnchorElement.prototype, "click").mockImplementation(() => {});
  const message = { files: [{ file: "f1", name: "notes.txt" }] } as ChatPostDTO;
  render(<StoreContext.Provider value={store}>
    <MessageAttachments message={message} client={client} navigate={() => undefined} />
  </StoreContext.Provider>);
  fireEvent.click(screen.getByRole("button"));
  act(() => {
    store.dispatch({ type: "account", account: { signed_in: false } });
    store.dispatch({ type: "chat_state", state });
  });
  await act(async () => { resolve(new Blob(["private"])); });
  expect(save).not.toHaveBeenCalled();
  expect(cancelled).toBe(true);
});

it("marks the files the message says were masked, and no other", () => {
  const files = [
    { file: "f1", name: "env, prod.txt" },
    { file: "f2", name: "keys.txt" },
    { file: "f3", name: "notes.txt" },
  ];
  const message = {
    text: "the env\n\n(env, prod.txt, keys.txt: secrets were masked before upload)",
    files,
  } as ChatPostDTO;
  render(<MessageAttachments message={message} client={{} as DaemonClient} navigate={() => undefined} />);

  expect(screen.getAllByTestId("chat-file").map((f) => !!f.querySelector('[data-field="masked"]')))
    .toEqual([true, true, false]);
  for (const file of files) {
    expect(screen.getByRole("button", { name: (name) => name.includes(file.name) })).toBeTruthy();
  }
});
