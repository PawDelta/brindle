import { describe, expect, it } from "vitest";
import { FakeDaemon } from "../test/fakeDaemon";
import type { ChatPostDTO } from "./chat";
import { chatWindow } from "./chat";
import { type Action, type AppState, initialState, reduce } from "./store";

const ME = { kind: "person", sub: "usr_me", handle: "me" };
const K1 = "1".repeat(32);

function daemonWithChat(): FakeDaemon {
  const first: ChatPostDTO = { seq: 1, at: 1, by: { kind: "person", sub: "usr_maya", handle: "maya" }, text: "morning" };
  return new FakeDaemon({ chat: {
    state: { on: true, org: "org_a", link: "live", me: { sub: "usr_me", handle: "me" }, conversations: [
      { conv: "c_general", type: "channel", name: "general", head: 1, read_seq: 1, version: 1 },
      { conv: "c_random", type: "channel", name: "random", head: 0, read_seq: 0, version: 1 },
    ] },
    messages: { c_general: [first], c_random: [] },
    threads: { "c_general:1": [{ seq: 1, root: 1, at: 2, by: ME, text: "it is" }] },
    pending: [], members: {}, people: [],
  } });
}

describe("the chat slice", () => {
  it("c1 a message arriving by event lands in the open channel once, and an answer for a window since left or moved from is dropped", async () => {
    const daemon = daemonWithChat();
    const client = daemon.client();
    let s: AppState = initialState;
    const dispatch = (a: Action) => (s = reduce(s, a));
    dispatch({ type: "chat_state", state: await client.chatState() });

    // The screen opens the channel, reads it, and sends a message, which waits in the outbox.
    dispatch({ type: "chat_open", conv: "c_general" });
    const read = async (after?: number) => {
      const w = chatWindow(s.chat, "c_general")!;
      const asked = s.chat.convs.c_general.head ?? 0;
      const page = await client.chatMessages("c_general", after ? { after } : {});
      dispatch({ type: "chat_page", conv: "c_general", page, gen: s.chat.gen, asked, opened: w.opened });
    };
    await read();
    await client.chatPost("c_general", { text: "the cache is warm", client_id: K1 });
    await read();
    expect(chatWindow(s.chat, "c_general")!.pending.map((p) => p.client_id)).toEqual([K1]);

    // It comes back from the server carrying its key; the bus says so, twice (a replay after a drop).
    const mine: ChatPostDTO = { seq: 2, at: 3, by: ME, text: "the cache is warm", client_id: K1, mine: true };
    const event = daemon.chatArrive("c_general", mine);
    dispatch({ type: "stream", message: event });
    expect(chatWindow(s.chat, "c_general")!.stale).toBe(true);
    await read(chatWindow(s.chat, "c_general")!.newest);
    dispatch({ type: "stream", message: event });
    await read(1);
    const w = chatWindow(s.chat, "c_general")!;
    expect(w.messages.map((m) => m.text)).toEqual(["morning", "the cache is warm"]);    // once, in order
    expect(w.pending).toEqual([]);
    expect(w.stale).toBe(false);

    // An answer for a channel the person has left is dropped, and so is one for a thread they moved from.
    dispatch({ type: "chat_open", conv: "c_random" });
    const opened = chatWindow(s.chat, "c_random")!.opened;
    const late = client.chatMessages("c_random");
    await client.chatRemoveMember("c_random", "usr_me");
    dispatch({ type: "chat_conv", conv: "c_random", row: null });
    dispatch({ type: "chat_page", conv: "c_random", page: await late, gen: s.chat.gen, asked: 0, opened });
    expect(chatWindow(s.chat, "c_random")).toBeUndefined();

    dispatch({ type: "chat_open", conv: "c_general", root: 1 });
    const thread = chatWindow(s.chat, "c_general", 1)!.opened;
    const lateThread = client.chatThread("c_general", 1);
    dispatch({ type: "chat_close", conv: "c_general", root: 1 });
    dispatch({ type: "chat_open", conv: "c_general", root: 2 });
    dispatch({ type: "chat_open", conv: "c_general", root: 1 });                     // and back again: a new opening
    dispatch({ type: "chat_page", conv: "c_general", root: 1, page: await lateThread, gen: s.chat.gen, asked: 0, opened: thread });
    expect(chatWindow(s.chat, "c_general", 1)!.messages).toEqual([]);
  });
});
