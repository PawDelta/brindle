import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";
import type { DaemonClient } from "../../api/client";
import type { ChatPostDTO, ChatWorkDTO } from "../../store/chat";
import { teamChat } from "../../test/teamChat";
import { ActiveWork } from "./ActiveWork";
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

teamChat("s3")("Active work", () => {
  it("s3 Active work lists a teammate's session", async () => {
    render(<ActiveWork client={client()} conv="c_general" onTell={vi.fn()} onStatus={vi.fn()} onOpenLog={vi.fn()} navigate={vi.fn()} />);
    expect((await screen.findByTestId("work-row")).textContent).toContain("maya.cache");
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

  it("s3 the chip shows the tag and the goal", () => {
    render(<SupervisorChip tag="maya.cache" owner="maya" goal="Cache the index" />);
    const chip = screen.getByTestId("supervisor-chip");
    expect(chip.textContent).toContain("maya.cache");
    expect(chip.textContent).toContain("Cache the index");
  });

  it("s3 a tag rename leaves earlier messages unchanged", () => {
    const earlier: ChatPostDTO = {
      seq: 3, text: "@maya.cache what is left?", kind: "tell", by: { kind: "person", sub: "usr_me" },
      mentions: [{ handle: "maya.cache", sub: "usr_maya", session: "s_cache", tag: "maya.index" }],
    };
    render(<MessageRow message={earlier} me="usr_me" client={client()} navigate={vi.fn()} />);
    expect(screen.getByText(/@maya\.cache/)).toBeTruthy();
  });
});
