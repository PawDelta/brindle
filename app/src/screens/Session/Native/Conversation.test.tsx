import { cleanup, fireEvent, render, screen, within } from "@testing-library/react";
import type { ComponentProps } from "react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { teamChat } from "../../../test/teamChat";
import { Conversation } from "./Conversation";
import type { NativeEvent } from "./events";
import { BUSY, FAILED, LEAD, LONG, WAITING, WORKER_BUSY, WORKING, log } from "./fixtures";
import { setNoteStyle } from "./notes";
import { build } from "./turns";

afterEach(cleanup);

describe("native conversation", () => {
  it("marks the credential card resolved when the resent turn completes", () => {
    const events = log([
      { type: "turn_start", content: "Inspect the repository." },
      { type: "error", kind: "CredentialError", credential: "aws", message: "Credentials unavailable." },
      { type: "turn_end", reason: "error", steps: 0 },
      { type: "turn_start", content: "Inspect the repository." },
      { type: "assistant", content: "Done.", stop_reason: "stop" },
      { type: "turn_end", reason: "done", steps: 1 },
    ]);
    const { rerender } = render(<Conversation conversation={build(events.slice(0, 3))} agent="developer" />);
    expect(screen.getByTestId("stopped").dataset.state).toBe("credentials");

    rerender(<Conversation conversation={build(events)} agent="developer" />);
    const previous = screen.getByTestId("folded-work");
    expect(previous.dataset.state).toBe("resolved");
    fireEvent.click(previous);
    const card = screen.getByTestId("stopped");
    expect(card.dataset.state).toBe("resolved");
    expect(card.querySelector("code, button")).toBeNull();
  });

  it("resent message shows once", () => {
    const sent = "Run the check, then fix the greeting in app.py.";
    // Also when the resumed turn summarises its context, which folds the stopped turn away.
    for (const fold of [false, true]) {
      const events = log([
        { type: "turn_start", content: sent },
        { type: "error", kind: "CredentialError", credential: "aws", message: "Credentials unavailable." },
        { type: "turn_end", reason: "error", steps: 0 },
        { type: "turn_start", content: sent, resumed: true },
        ...(fold ? [{ type: "note" as const, kind: "fold", text: "Summary." }] : []),
        { type: "assistant", content: "Running the check.", stop_reason: "stop" },
      ]);
      render(<Conversation conversation={build(events)} agent="developer" />);
      expect(screen.getAllByText(sent)).toHaveLength(1);
      cleanup();
    }
  });

  it("brindle notes render as events", () => {
    // What the worker wrote is its own: a commit hash and an indented command stay as written.
    const summary = "The farewell line is in app.py. ".repeat(12) + "Commit 1a2b3c4d adds it. Check with:\n    pytest  -q tests/test_app.py";
    const events = log([
      { type: "turn_start", content: "Started worker 0ca045c4 (developer) for task 54af50d5 on branch feat/farewell.", sender: "brindle" },
      { type: "assistant", content: "Noted.", stop_reason: "end_turn" },
      { type: "turn_end", reason: "done", steps: 1 },
      {
        type: "turn_start",
        content: "[developer 0ca045c4] Assigned task finished on branch `feat/farewell`: The farewell line is in app.py. (full text: read_messages(message_id=42))",
        sender: "developer agent 0ca045c4",
        display_content: `Assigned task finished on branch \`feat/farewell\` (workspace 7e1b09c2): The farewell line is in app.py.\n\n<details><summary>Details</summary>\n\n${summary}\n\n</details>`,
      },
      { type: "turn_end", reason: "done", steps: 0 },
      { type: "turn_start", content: "[brindle pipeline] Worker 0ca045c4 needs attention on feat/farewell.", sender: "developer agent 0ca045c4" },
      { type: "tool_call", id: "r1", name: "Read", arguments: { path: "app.py" } },
      { type: "assistant", content: "Noted.", stop_reason: "end_turn" },
      { type: "turn_end", reason: "done", steps: 2 },
      { type: "turn_start", content: "brindle delivered this message: How is it going?", sender: "person" },
    ]);
    render(<Conversation conversation={build(events)} agent="supervisor" />);
    const [started, pipeline] = screen.getAllByTestId("notice");
    expect(started.textContent).toContain("feat/farewell");
    expect(started.closest('[data-testid="turn"]')).toBeNull();
    expect(within(pipeline.closest<HTMLElement>('[data-testid="turn"]')!).getByText("Noted.")).toBeTruthy();
    const report = screen.getByTestId("worker-report");
    expect(report.textContent).toContain("feat/farewell");
    expect(report.textContent).toContain("app.py");
    expect(report.querySelector("details")?.open).toBe(false);
    fireEvent.click(report.querySelector("summary")!);
    expect(report.querySelector("details")?.open).toBe(true);
    expect(report.querySelector("details > p")?.textContent).toBe(summary);
    for (const item of [started.querySelector("summary"), pipeline.querySelector("summary"), report.firstElementChild]) {
      expect(item?.textContent).not.toMatch(/0ca045c4|54af50d5/);
    }
    const bubble = screen.getByTestId("message");
    expect(bubble.textContent).toContain("brindle delivered this message:");
  });

  // The lead fixture: one worker assigned, "started" noted, its report read and answered.
  it.each([
    ["line", { "worker-line": 1, "folded-work": 1, "worker-state": 0 }],
    ["turn", { "worker-line": 0, "folded-work": 2, "worker-state": 0 }],
    ["chip", { "worker-line": 0, "folded-work": 1, "worker-state": 1 }],
  ] as const)("condenses a worker's notes as %s", (style, drawn) => {
    setNoteStyle(style);
    try {
      render(<Conversation conversation={build(LEAD)} agent="brindle" />);
      for (const [id, n] of Object.entries(drawn)) expect(screen.queryAllByTestId(id), id).toHaveLength(n);
      expect(screen.queryAllByTestId("notice")).toHaveLength(0);
      expect(screen.queryAllByTestId("worker-report")).toHaveLength(0);
      expect(screen.queryByText("Noted.")).toBeNull();
      expect(screen.queryByTestId("worker-line")?.dataset.state ?? screen.queryByTestId("worker-state")?.dataset.state ?? "finished").toBe("finished");
      cleanup();
      // brindle's "started" note while the lead is still answering it: what it is writing stays drawn.
      const open = LEAD.slice(0, LEAD.findIndex((e) => e.type === "assistant" && e.content === "Noted."));
      const { seq, ts } = open[open.length - 1];
      render(<Conversation conversation={build(open, [{ v: 1, type: "delta", after: seq, dseq: 1, ts, text: "Checking on it" }])} agent="brindle" />);
      expect(screen.getByText("Checking on it")).toBeTruthy();
    } finally {
      setNoteStyle("cards");
    }
  });

  it("behind the scenes hidden: a lead's view keeps the person's words and the lead's answers", () => {
    render(<Conversation conversation={build(BUSY)} agent="brindle" role="lead" />);
    // Only the person's two messages and the lead's two real answers are drawn.
    expect(screen.getAllByTestId("message")).toHaveLength(2);
    expect(screen.getAllByTestId("turn")).toHaveLength(3);
    for (const id of ["notice", "worker-report", "steps", "step", "folded-work"]) expect(screen.queryAllByTestId(id), id).toHaveLength(0);
    expect(screen.queryByText("Noted.")).toBeNull();
    // The answer to the pipeline's merge note (it carries the worker's report) is credited to the
    // worker as brindle recorded it: profile, branch, start to report.
    const [credit] = screen.getAllByTestId("credit");
    expect(credit.textContent).toMatch(/developer.*on feat\/farewell.*1m 25s/);
    expect(credit.parentElement!.textContent).toContain("reviewed, merged");
    expect(screen.getByText(/prints the farewell line on exit/).closest("[data-testid=turn]")!.querySelector("[data-testid=credit]")).toBeNull();
    cleanup();

    // A turn brindle started that is still running stays drawn: what the lead is writing shows.
    const open = BUSY.slice(0, BUSY.findIndex((e) => e.type === "tool_call" && e.id === "b5"));
    const { seq, ts } = open[open.length - 1];
    render(<Conversation conversation={build(open, [{ v: 1, type: "delta", after: seq, dseq: 1, ts, text: "Merging it" }])} agent="brindle" role="lead" />);
    expect(screen.getByText("Merging it")).toBeTruthy();
    expect(screen.queryAllByTestId("notice")).toHaveLength(0);
    cleanup();

    // Only a report credits: not a worker's question, and not a later turn after a bare "Noted.".
    const plain = log([
      { type: "turn_start", content: "Should the farewell go to stderr?", sender: "developer agent 0ca045c4", at: 0 },
      { type: "assistant", content: "The worker asked where the farewell goes: stderr.", stop_reason: "end_turn", tool_calls: [], at: 1 },
      { type: "turn_end", reason: "done", steps: 1, at: 1 },
      { type: "turn_start", content: "0ca045c4 reported on branch feat/farewell: done.", sender: "developer agent 0ca045c4", worker: { who: "developer", branch: "feat/farewell", seconds: 85 }, at: 90 },
      { type: "assistant", content: "Noted.", stop_reason: "end_turn", tool_calls: [], at: 91 },
      { type: "turn_end", reason: "done", steps: 1, at: 91 },
      { type: "turn_start", content: "Milestone 2 failed: tests/test_app.py fails.", sender: "brindle", at: 120 },
      { type: "assistant", content: "Milestone 2 is failing; I'm looking into it.", stop_reason: "end_turn", tool_calls: [], at: 121 },
      { type: "turn_end", reason: "done", steps: 1, at: 121 },
    ]);
    render(<Conversation conversation={build(plain)} agent="brindle" role="lead" />);
    expect(screen.getByText(/stderr\.$/)).toBeTruthy();
    expect(screen.getByText(/Milestone 2 is failing/)).toBeTruthy();
    expect(screen.queryAllByTestId("credit")).toHaveLength(0);
  });

  it("behind the scenes hidden: a resumed internal turn keeps its stopped steps and acknowledgement hidden", () => {
    const report = "0ca045c4 reported on branch feat/farewell: done.";
    const answer = "The farewell change is ready for review.";
    const events = log([
      { type: "turn_start", content: report, sender: "developer agent 0ca045c4" },
      { type: "tool_call", id: "read", name: "Read", arguments: { path: "app.py" } },
      { type: "tool_result", tool_call_id: "read", name: "Read", content: "print('Farewell')", is_error: false },
      { type: "assistant", content: "Noted.", stop_reason: "tool_use" },
      { type: "error", kind: "CredentialError", credential: "aws", message: "Credentials unavailable." },
      { type: "turn_end", reason: "error", steps: 1 },
      { type: "turn_start", content: report, resumed: true },
      { type: "assistant", content: answer, stop_reason: "end_turn" },
      { type: "turn_end", reason: "done", steps: 1 },
    ]);
    render(<Conversation conversation={build(events)} agent="brindle" role="lead" />);
    expect(screen.getByText(answer)).toBeTruthy();

    const previous = screen.getByTestId("folded-work");
    fireEvent.click(previous);
    expect(screen.getByTestId("stopped").dataset.state).toBe("resolved");
    expect.soft(screen.queryByTestId("step")).toBeNull();
    expect(screen.queryByText("Noted.")).toBeNull();
  });

  it("brindle pill: a worker's chat draws brindle's messages as pills, its steps as a line, and keeps its own work", () => {
    render(<Conversation conversation={build(WORKER_BUSY)} agent="developer" role="worker" />);
    // Its task, the review's findings and the verdict: one pill each, none drawn as the person's.
    const lines = screen.getAllByTestId("brindle-line");
    expect(lines.map((l) => l.dataset.state)).toEqual(["task", "note", "note"]);
    for (const id of ["message", "notice"]) expect(screen.queryAllByTestId(id), id).toHaveLength(0);
    // A pill is the braid and the words: the braid says whose it is, so no "brindle" label.
    for (const pill of lines) {
      expect(pill.querySelector("summary svg")).toBeTruthy();
      expect(pill.querySelector("summary")!.textContent).not.toMatch(/brindle/);
    }
    // The Task pill opens in place on the full task.
    const task = lines[0] as HTMLDetailsElement;
    expect(task.open).toBe(false);
    fireEvent.click(task.querySelector("summary")!);
    expect(task.open).toBe(true);
    expect(task.textContent).toContain("Constraints: no new dependencies");
    // The worker's words and steps stay; its report_result calls and its "Noted." don't.
    expect(screen.getByText(/^Added the farewell line/)).toBeTruthy();
    expect(screen.getByText(/^Fixed: the farewell prints once/)).toBeTruthy();
    expect(screen.queryByText("Noted.")).toBeNull();
    // Each round's steps are a quiet line, no card; clicked, the line still opens on its steps.
    const folds = screen.getAllByTestId("folded-work");
    expect(folds.map((f) => f.parentElement!.dataset.look)).toEqual(["line", "line"]);
    for (const fold of folds) fireEvent.click(fold);
    const steps = screen.getAllByTestId("step");
    expect(steps).toHaveLength(6);
    expect(steps.some((s) => /report/i.test(s.textContent ?? ""))).toBe(false);
    cleanup();

    // The lead's chat keeps its steps cards.
    const lead = log([
      { type: "turn_start", content: "What does app.py print on exit?", sender: "person" },
      { type: "tool_call", id: "read", name: "Read", arguments: { path: "app.py" } },
      { type: "tool_result", tool_call_id: "read", name: "Read", content: "print('Farewell')", is_error: false },
      { type: "assistant", content: "It prints the farewell line.", stop_reason: "end_turn" },
      { type: "turn_end", reason: "done", steps: 1 },
      { type: "turn_start", content: "Thanks.", sender: "person" },
      { type: "assistant", content: "Any time.", stop_reason: "end_turn" },
      { type: "turn_end", reason: "done", steps: 1 },
    ]);
    render(<Conversation conversation={build(lead)} agent="brindle" role="lead" />);
    expect(screen.getAllByTestId("folded-work").map((f) => f.parentElement!.dataset.look)).toEqual(["card"]);
    cleanup();

    // As the runner records them: a task brindle sends on its own (no sending agent) is brindle's
    // line; the person's words are theirs, mid-turn (after the model's generic delivery line) too.
    const last = WORKER_BUSY[WORKER_BUSY.length - 1];
    const more = log([
      { type: "turn_start", content: "Merging brindle/session-71 into feat/farewell conflicts in app.py. Resolve it, commit, and call report_result.", sender: "brindle", at: 0 },
      { type: "note", kind: "message", text: "brindle delivered this message:\n\nKeep the farewell on stderr.", sender: "person", display_content: "Keep the farewell on stderr.", at: 1 },
      { type: "assistant", content: "Resolved; the farewell stays on stderr.", stop_reason: "end_turn", tool_calls: [], at: 2 },
      { type: "turn_end", reason: "done", steps: 1, at: 2 },
      { type: "turn_start", content: "Why stderr?", sender: "person", at: 5 },
      { type: "assistant", content: "So piped output stays clean.", stop_reason: "end_turn", tool_calls: [], at: 6 },
      { type: "turn_end", reason: "done", steps: 1, at: 6 },
    ], last.ts + 10, last.seq + 1);
    render(<Conversation conversation={build([...WORKER_BUSY, ...more])} agent="developer" role="worker" />);
    expect(screen.getAllByTestId("brindle-line").map((l) => l.dataset.state)).toEqual(["task", "note", "note", "note"]);
    for (const fold of screen.getAllByTestId("folded-work")) fireEvent.click(fold);
    expect(screen.getAllByTestId("message").map((m) => m.textContent)).toEqual([
      expect.stringContaining("Keep the farewell on stderr."), expect.stringContaining("Why stderr?"),
    ]);
  });

  it.each(["lead", "worker"] as const)("behind the scenes hidden: the %s answers a person who writes mid-turn", (role) => {
    const opening = role === "lead"
      ? {
          type: "turn_start" as const,
          content: "Assigned task finished on branch feat/farewell.",
          sender: "developer agent 0ca045c4",
          worker: { who: "developer", branch: "feat/farewell", seconds: 85 },
        }
      : { type: "turn_start" as const, content: "Check the farewell change.", sender: "brindle" };
    const events = log([
      opening,
      { type: "note", kind: "message", text: "Which check passed?", sender: "person" },
      { type: "assistant", content: "The lint check passed.", stop_reason: "end_turn" },
      { type: "turn_end", reason: "done", steps: 1 },
      opening,
      { type: "note", kind: "message", text: "Can you stop here?", sender: "person" },
      { type: "assistant", content: "Okay.", stop_reason: "end_turn" },
      { type: "turn_end", reason: "done", steps: 1 },
    ]);
    render(<Conversation conversation={build(events)} agent="brindle" role={role} />);
    expect(screen.getByText("The lint check passed.")).toBeTruthy();
    expect(screen.queryAllByTestId("credit")).toHaveLength(0);
    expect(screen.getByText("Okay.")).toBeTruthy();
  });

  it("behind the scenes hidden: preserves a sender-less historical prompt that looks like a notice", () => {
    const content = "[brindle pipeline] What does this message mean?";
    const events = log([
      { type: "turn_start", content },
      { type: "assistant", content: "It describes the merge.", stop_reason: "end_turn" },
      { type: "turn_end", reason: "done", steps: 1 },
    ]);
    render(<Conversation conversation={build(events)} agent="brindle" role="lead" />);
    expect(screen.getByTestId("message").textContent).toContain(content);
  });

  it.each([
    ["inline code", "`topic/", "code", "`"],
    ["bold text", "**working", "strong", "**"],
    ["italic text", "_almost", "em", "_"],
  ])("renders unfinished %s in a streaming reply", (_, fragment, tag, marker) => {
    const events = log([{ type: "turn_start", content: "What's the status?" }]);
    const [{ seq, ts }] = events;
    const text = `Current status: ${fragment}`;
    const live = build(events, [{ v: 1, type: "delta", after: seq, dseq: 1, ts, text }]);
    const { rerender } = render(<Conversation conversation={live} agent="developer" />);
    const turn = screen.getByTestId("turn");
    expect(turn.textContent).not.toContain(marker);
    expect(turn.querySelector(tag)?.textContent).toBe(fragment.slice(marker.length));

    const finished = log([
      { type: "turn_start", content: "What's the status?" },
      { type: "assistant", content: text, stop_reason: "end_turn" },
      { type: "turn_end", reason: "done", steps: 0 },
    ]);
    rerender(<Conversation conversation={build(finished)} agent="developer" />);
    expect(screen.getByTestId("turn").textContent).toContain(fragment);
  });

  it("keeps a streamed reply visible and marked as stopped, including after the next prompt", () => {
    const text = "I found the source of the error";
    const events = log([
      { type: "turn_start", content: "Find the error." },
      { type: "assistant", content: text, stop_reason: "stopped" },
      { type: "turn_end", reason: "stopped", steps: 0 },
      { type: "turn_start", content: "What did you find?" },
    ]);
    const [{ seq, ts }] = events;
    const live = build(events.slice(0, 1), [{ v: 1, type: "delta", after: seq, dseq: 1, ts, text }]);
    const { rerender } = render(<Conversation conversation={live} agent="developer" />);
    expect(screen.getByText(text)).toBeTruthy();

    for (const count of [3, 4]) {
      rerender(<Conversation conversation={build(events.slice(0, count))} agent="developer" />);
      const reply = screen.getByTestId("stopped-reply");
      expect(within(reply).getByText(text)).toBeTruthy();
      expect(within(reply).getByText("Stopped by you")).toBeTruthy();
      expect(screen.getAllByText(text)).toHaveLength(1);
    }
  });

  it("draws a running call with how long it has run", () => {
    const c = build(WORKING);
    render(<Conversation conversation={c} agent="developer" now={WORKING[WORKING.length - 1].ts + 12} />);
    const running = screen.getAllByTestId("step").filter((r) => r.dataset.state === "running");
    expect(running).toHaveLength(1);
    expect(running[0].textContent).toContain("pytest -q");
    expect(running[0].textContent).toContain("12s");
  });

  it("draws a failed call as a red result, open on what came back", () => {
    render(<Conversation conversation={build(FAILED)} agent="developer" />);
    const failed = screen.getAllByTestId("step").filter((r) => r.dataset.state === "failed");
    expect(failed.map((r) => within(r).queryByTestId("output") !== null)).toEqual([true, true]);
    expect(within(failed[1]).getByTestId("output").textContent).toMatch(/old_string was not found/);
  });

  it("opens a call that fails while it is drawn running, and keeps it closed once closed by hand", () => {
    const at = WORKING[WORKING.length - 1];
    const fail: NativeEvent = { v: 1, seq: at.seq + 1, ts: at.ts + 3, type: "tool_result", tool_call_id: "t2", name: "Bash", content: "2 failed, 212 passed\n[exit code 1]", is_error: true };
    const next: NativeEvent = { v: 1, seq: at.seq + 2, ts: at.ts + 4, type: "tool_call", id: "r7", name: "Read", arguments: { path: "billing/money.py" } };
    const row = () => screen.getAllByTestId("step").find((r) => r.textContent?.includes("pytest -q") && !r.textContent.includes("test_rollup"))!;
    const { rerender } = render(<Conversation conversation={build(WORKING)} agent="developer" />);
    expect(within(row()).queryByTestId("output")).toBeNull();
    rerender(<Conversation conversation={build([...WORKING, fail])} agent="developer" />);
    expect(row().dataset.state).toBe("failed");
    expect(within(row()).queryByTestId("output")).not.toBeNull();
    fireEvent.click(within(row()).getAllByRole("button")[0]);
    rerender(<Conversation conversation={build([...WORKING, fail, next])} agent="developer" />);
    expect(within(row()).queryByTestId("output")).toBeNull();
  });

  it("opens reads in a row into a row per read, and numbers an edit's diff from where it applied", () => {
    render(<Conversation conversation={build(WORKING)} agent="developer" />);
    const reads = screen.getByTestId("reads");
    fireEvent.click(within(reads).getAllByRole("button")[0]);
    const each = within(reads).getAllByTestId("step");
    expect(each).toHaveLength(6);
    fireEvent.click(within(each[2]).getAllByRole("button")[0]);
    expect(within(each[2]).getByTestId("output").textContent).toContain("billing/money.py");

    const edit = screen.getAllByTestId("step").find((r) => r.textContent?.includes("billing/rollup.py") && r.textContent.includes("+2"))!;
    fireEvent.click(within(edit).getAllByRole("button")[0]);
    const removed = within(edit).getByTestId("diff").querySelectorAll("[data-line=del]");
    expect([...removed].map((l) => l.firstElementChild?.textContent)).toEqual(["40", "41"]);
    cleanup();

    // The line comes after the path the call named, never from words inside that path.
    const path = "notes from line 99.txt";
    render(
      <Conversation
        conversation={build(log([
          { type: "turn_start", content: "Fix the typo." },
          { type: "tool_call", id: "n1", name: "Edit", arguments: { path, old_string: "teh\n", new_string: "the\n" } },
          { type: "tool_result", tool_call_id: "n1", name: "Edit", content: `edited ${path}: 1 replacement from line 2`, is_error: false },
        ]))}
        agent="developer"
      />,
    );
    fireEvent.click(within(screen.getByTestId("step")).getAllByRole("button")[0]);
    expect(screen.getByTestId("diff").querySelector("[data-line=del]")?.firstElementChild?.textContent).toBe("2");
  });

  it("answers the permission from its buttons and keys, and holds the call off the steps", async () => {
    const answer = vi.fn(async () => ({}));
    render(<Conversation conversation={build(WAITING)} agent="developer" where="ledger · fix/rollup-rounding" permission={{ always: "git push origin *", answer }} />);
    const card = screen.getByTestId("permission");
    expect(card.textContent).toContain("git push origin fix/rollup-rounding");
    expect(screen.getAllByTestId("step").some((r) => r.textContent?.includes("git push"))).toBe(false);
    fireEvent.click(within(card).getByRole("button", { name: /Always allow/ }));
    expect(answer).toHaveBeenLastCalledWith("allow_always");
    cleanup();

    const keyed = vi.fn(async () => ({}));
    render(<Conversation conversation={build(WAITING)} agent="developer" permission={{ always: null, answer: keyed }} />);
    fireEvent.keyDown(window, { key: "Escape" });
    expect(keyed).toHaveBeenLastCalledWith("deny");
  });

  it("folds a finished turn's work when the next turn starts, and earlier turns into one chip", () => {
    render(<Conversation conversation={build(LONG)} agent="brindle" />);
    expect(screen.getByTestId("earlier-turns").textContent).toContain("1 earlier turn");
    expect(screen.getByTestId("summarised")).toBeTruthy();
    // Two finished turns below the rule fold; the running one keeps its rows.
    const folded = screen.getAllByTestId("folded-work");
    expect(folded).toHaveLength(2);
    // Each says what its work did: the worker it handed the task to, then the branch it merged and its edit.
    expect(folded.map((f) => [...f.querySelectorAll("[data-did]")].map((d) => (d as HTMLElement).dataset.did))).toEqual([["assign"], ["merge", "edit"]]);
    expect(folded.map((f) => f.textContent)).toEqual([expect.stringMatching(/developer.*feat\/invoice-csv/), expect.stringContaining("feat/invoice-csv")]);
    expect(screen.getAllByTestId("turn").at(-1)!.querySelectorAll("[data-testid=step]").length).toBe(2);
  });
});

// Team chat s3: `readOnly` and `told` are s3's props on Conversation (docs/design/team-chat/spec.md, section 5.8).
teamChat("s3")("native conversation, Team chat", () => {
  it("s3 a Told-by card stays in view when its turn folds and a teammate reading sees no answer buttons", () => {
    const told = [{ by: "jon", text: "The index moved to v2.", at: 1_764_756_010 }];
    const props = { conversation: build(LONG), agent: "brindle", told } as unknown as ComponentProps<typeof Conversation>;
    render(<Conversation {...props} />);
    expect(screen.getByTestId("told").textContent).toContain("The index moved to v2.");
    expect(screen.getByTestId("told").closest("[data-testid=folded-work]")).toBeNull();
    cleanup();

    const reading = { conversation: build(WAITING), agent: "developer", readOnly: true,
                      permission: { always: null, answer: vi.fn(async () => ({})) } } as unknown as ComponentProps<typeof Conversation>;
    render(<Conversation {...reading} />);
    expect(within(screen.getByTestId("permission")).queryAllByRole("button")).toHaveLength(0);
  });
});
