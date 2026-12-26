import { act, cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { ChatMemberDTO } from "../../store/chat";
import { createAppStore } from "../../store/store";
import { StoreContext } from "../../store/useStore";
import { FakeDaemon } from "../../test/fakeDaemon";
import { Members } from "./Members";
import { MessageRow } from "./MessageRow";
import { ChatPeopleProvider } from "./people";
import { PRESENCE_READ_MS, PRESENCE_REPORT_MS, usePresenceReport } from "./presence";

beforeEach(() => {
  vi.useFakeTimers();
  vi.spyOn(document, "hasFocus").mockReturnValue(true);
});
afterEach(() => {
  cleanup();
  vi.useRealTimers();
  vi.restoreAllMocks();
});

const row = { conv: "c", type: "channel", version: 1, name: "search" };

function setup({ features = ["presence"], on = true } = {}) {
  const state = { on, org: "org", me: { sub: "one", handle: "one" }, conversations: [row], features };
  const members: ChatMemberDTO[] = [
    { sub: "maya", name: "Maya", presence: "active" },
    { sub: "jon", name: "Jon", presence: "away" },
  ];
  const daemon = new FakeDaemon({ chat: { state, members: { c: members }, messages: { c: [] }, threads: {},
    pending: [], people: [] } });
  const client = daemon.client();
  const reads = vi.spyOn(client, "chatMembers");
  const store = createAppStore();
  store.dispatch({ type: "chat_state", state: structuredClone(state) });
  const show = (children: React.ReactNode) => render(<StoreContext.Provider value={store}>{children}</StoreContext.Provider>);
  return { daemon, client, store, members, reads, show };
}

const pass = (ms = 0) => act(async () => { await vi.advanceTimersByTimeAsync(ms); });
const dots = (within: Element) => [...within.querySelectorAll("[data-presence]")].map((d) => d.getAttribute("data-presence"));
const list = () => screen.getByRole("list", { name: "Members" });
const card = () => screen.getByTestId("person-card");
const sheet = (client: ReturnType<typeof setup>["client"]) => <Members client={client} conv={row} onClose={vi.fn()} />;

describe("presence dots", () => {
  it("show what the members reply says in Members and its card, and follow the next read", async () => {
    const { client, members, show } = setup();
    show(sheet(client));
    await pass();
    fireEvent.click(screen.getByRole("button", { name: "Maya" }));
    expect(dots(list())).toEqual(["active", "away"]);
    expect(dots(card())).toEqual(["active"]);
    expect(screen.getAllByRole("img", { name: "Active" })).toHaveLength(2);
    members[0] = { ...members[0], presence: "away" };
    await pass(PRESENCE_READ_MS);
    expect(dots(list())).toEqual(["away", "away"]);
    expect(dots(card())).toEqual(["away"]);
  });

  it("drop a read that answers after the roster changed", async () => {
    const { client, members, reads, show } = setup();
    show(sheet(client));
    await pass();
    const before = [...members];
    let answer!: () => void;
    reads.mockImplementationOnce(() => new Promise((resolve) => { answer = () => resolve({ members: before }); }));
    await pass(PRESENCE_READ_MS);
    await act(async () => { fireEvent.click(screen.getByRole("button", { name: "Remove Maya" })); });
    await pass();
    await act(async () => { answer(); });
    expect(dots(list())).toEqual(["away"]);
  });

  it("are read for a card opened from a message, only while it is open", async () => {
    const { client, members, reads, show } = setup();
    show(
      <ChatPeopleProvider client={client} conv="c" channel="search">
        <MessageRow client={client} me="one" navigate={vi.fn()}
          message={{ seq: 1, by: { kind: "person", sub: "maya", name: "Maya" }, text: "hello" }} />
      </ChatPeopleProvider>,
    );
    await pass();
    fireEvent.click(screen.getByRole("button", { name: "Maya" }));
    await pass();
    expect(dots(card())).toEqual(["active"]);
    members[0] = { ...members[0], presence: "away" };
    await pass(PRESENCE_READ_MS);
    expect(dots(card())).toEqual(["away"]);
    fireEvent.click(screen.getByRole("button", { name: "Maya" }));
    const asked = reads.mock.calls.length;
    await pass(2 * PRESENCE_READ_MS);
    expect(reads.mock.calls).toHaveLength(asked);
  });

  it("are neither shown nor asked for without the feature", async () => {
    const { client, reads, show } = setup({ features: ["brindle"] });
    show(sheet(client));
    await pass();
    await pass(2 * PRESENCE_READ_MS);
    expect(dots(list())).toEqual([]);
    expect(reads).toHaveBeenCalledTimes(1);
  });
});

function Reporter({ client }: { client: ReturnType<typeof setup>["client"] }) {
  usePresenceReport(client);
  return null;
}

const use = () => {
  fireEvent.keyDown(window, { key: "a" });
  fireEvent.pointerDown(window);
  fireEvent.wheel(window);
};

describe("the presence report", () => {
  it("is sent for use of the window in front, once every while, and a failure says nothing", async () => {
    const { daemon, client, show } = setup();
    const sent = vi.spyOn(client, "chatPresence").mockRejectedValueOnce(new Error("offline"));
    show(<Reporter client={client} />);
    use();
    await pass();
    expect(sent).toHaveBeenCalledTimes(1);
    await pass(PRESENCE_REPORT_MS - 1);
    use();
    expect(sent).toHaveBeenCalledTimes(1);
    await pass(1);
    use();
    await pass();
    expect(daemon.chatPresenceSent).toBe(1);        // the first one failed
    vi.mocked(document.hasFocus).mockReturnValue(false);
    await pass(PRESENCE_REPORT_MS);
    use();
    expect(sent).toHaveBeenCalledTimes(2);
  });

  it.each([{ features: ["brindle"] }, { on: false }])("is never sent with %o", async (without) => {
    const { daemon, client, show } = setup(without);
    show(<Reporter client={client} />);
    use();
    await pass();
    expect(daemon.chatPresenceSent).toBe(0);
  });
});
