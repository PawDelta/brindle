import { cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { useState } from "react";
import { afterEach, describe, expect, it, vi } from "vitest";
import type { DaemonClient } from "../../api/client";
import type { ChatPostDTO, ChatWorkDTO } from "../../store/chat";
import { SessionsContext, type SessionsFeed } from "../../store/sessions";
import { Composer, type ComposerSend } from "../Session/Chat/Composer";
import type { MentionScope } from "../Session/Visuals/Mentions";
import { ActiveWork, ActiveWorkPanel } from "./ActiveWork";
import { MessageRow } from "./MessageRow";
import { SupervisorChip } from "./SupervisorChip";

afterEach(cleanup);

const WORK: ChatWorkDTO = {
  people: [{ sub: "usr_maya", handle: "maya", name: "Maya", sessions: [
    { session: "s_cache", tag: "maya.cache", goal: "Cache the index", state: "working", branch: "feat/cache", repo: "github.com/acme/search" },
  ] }],
  finished: [],
};

const client = () => ({ chatWork: vi.fn(async () => WORK) }) as unknown as DaemonClient;

describe("Active work", () => {
  it("s3 Active work lists a teammate's session", async () => {
    render(<ActiveWork client={client()} conv="c_general" onTell={vi.fn()} onStatus={vi.fn()} onOpenLog={vi.fn()} navigate={vi.fn()} />);
    expect((await screen.findByTestId("work-row")).textContent).toContain("maya.cache");
  });

  it("s3 a channel whose repository has no sessions shows Active work's empty line", async () => {
    // # billing: the person is listed, with no session in the channel's repository.
    const none = { chatWork: vi.fn(async (): Promise<ChatWorkDTO> => ({ people: [{ sub: "usr_me", handle: "me", sessions: [] }], finished: [] })) } as unknown as DaemonClient;
    render(<ActiveWork client={none} conv="c_billing" onTell={vi.fn()} onStatus={vi.fn()} onOpenLog={vi.fn()} navigate={vi.fn()} />);
    await waitFor(() => expect(screen.getByTestId("active-work").dataset.state).toBe("loaded"));
    expect(screen.getByTestId("work-empty")).toBeTruthy();
    expect(screen.queryByTestId("work-person")).toBeNull();
    expect(screen.queryByTestId("work-row")).toBeNull();
  });

  it("s3 Tell and Check status work from a row", async () => {
    const onTell = vi.fn();
    const onStatus = vi.fn();
    render(<ActiveWork client={client()} conv="c_general" onTell={onTell} onStatus={onStatus} onOpenLog={vi.fn()} navigate={vi.fn()} />);
    fireEvent.click(await screen.findByTestId("work-tell"));
    fireEvent.click(screen.getByTestId("work-status"));
    expect(onTell).toHaveBeenCalledWith(expect.objectContaining({ session: "s_cache" }));
    expect(onStatus).toHaveBeenCalledWith(expect.objectContaining({ session: "s_cache" }));
  });

  it("UC-66 one's own session on this machine opens as itself from its row, not as a transcript", async () => {
    const feed = { repoOf: (root: string) => (root === "s_mine" ? "/repos/search" : null) } as unknown as SessionsFeed;
    const mine: ChatWorkDTO = { people: [{ sub: "usr_me", handle: "me", sessions: [
      { session: "s_mine", root_id: "s_mine", mine: true, sub: "usr_me", device: "d_me", tag: "me.migrate", state: "working" },
    ] }], finished: [] };
    const work = { chatWork: vi.fn(async () => mine) } as unknown as DaemonClient;
    const navigate = vi.fn();
    render(<SessionsContext.Provider value={feed}><ActiveWorkPanel client={work} conv="c_general" navigate={navigate} onClose={vi.fn()} /></SessionsContext.Provider>);
    fireEvent.click(await screen.findByTestId("work-open"));
    expect(navigate).toHaveBeenCalledWith({ screen: "session", root: "s_mine", repo: "/repos/search" });
  });

  it("s3 the chip shows the tag and the goal", () => {
    render(<SupervisorChip tag="maya.cache" owner="maya" goal="Cache the index" />);
    const chip = screen.getByTestId("supervisor-chip");
    expect(chip.textContent).toContain("maya.cache");
    expect(chip.textContent).toContain("Cache the index");
  });

  it("s3 the picker finds a teammate's session by its goal, and picking it mentions the session", async () => {
    const people: MentionScope = { repliesReach: false, here: true, people: [
      { key: "usr_maya", name: "maya", group: "member" },
      { key: "s_cache", name: "maya.cache", group: "supervisor", session: { sub: "usr_maya", owner: "maya", tag: "cache", goal: "Cache the index" } },
      { key: "s_layout", name: "maya.layout", group: "supervisor", session: { sub: "usr_maya", owner: "maya", tag: "layout", goal: "Lay out the results page" } },
    ] };
    const onSend = vi.fn(async () => undefined);
    function Box() {
      const [text, setText] = useState("");
      return <Composer value={text} onText={setText} onSend={onSend} placeholder="Message #general" draftKey="s3-picker" attach={false} people={people} />;
    }
    render(<Box />);
    const box = screen.getByPlaceholderText("Message #general") as HTMLTextAreaElement;
    // "@maya lay": Maya's supervisor whose goal has a word starting "lay", and nothing else.
    fireEvent.change(box, { target: { value: "@maya lay", selectionStart: 9, selectionEnd: 9 } });
    const options = within(screen.getByTestId("mention-list")).getAllByRole("option");
    expect(options.map((o) => o.dataset.key)).toEqual(["s_layout"]);
    fireEvent.click(options[0]);
    fireEvent.change(box, { target: { value: `${box.value}is it done?` } });
    fireEvent.keyDown(box, { key: "Enter" });
    await waitFor(() => expect(onSend).toHaveBeenCalled());
    expect((onSend.mock.calls[0] as unknown as [ComposerSend])[0].mentions).toEqual([{ handle: "maya.layout", sub: "usr_maya", session: "s_layout", tag: "layout" }]);
  });

  it("s3 a tag rename leaves earlier messages unchanged", () => {
    const earlier: ChatPostDTO = {
      seq: 3, text: "@maya.cache what is left?", kind: "tell", by: { kind: "person", sub: "usr_me" },
      mentions: [{ handle: "maya.cache", sub: "usr_maya", session: "s_cache", tag: "maya.index" }],
    };
    render(<MessageRow message={earlier} me="usr_me" client={client()} navigate={vi.fn()} />);
    expect(screen.getByText(/@maya\.cache/)).toBeTruthy();
  });

  it("UC-23 a passed-on message says which session got it and how, to everyone (F-inbox-supervisors-2)", () => {
    const passed: ChatPostDTO = {
      seq: 4, text: "can the rewrite keep the old doc ids?", kind: "message", by: { kind: "person", sub: "usr_jon", handle: "jon" },
      passed: [{ handle: "me", tag: "index", session: "s_index", as: "instruction" }],
    };
    render(<MessageRow message={passed} me="usr_maya" client={client()} navigate={vi.fn()} />);
    expect(document.querySelector("[data-passed=instruction]")?.textContent).toContain("@me.index");
  });
});
