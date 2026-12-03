import { cleanup, fireEvent, render, screen, within } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { Conversation } from "./Conversation";
import { FAILED, LONG, WAITING, WORKING } from "./fixtures";
import { build } from "./turns";

afterEach(cleanup);

describe("native conversation", () => {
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
    expect(screen.getAllByTestId("folded-work")).toHaveLength(2);
    expect(screen.getAllByTestId("turn").at(-1)!.querySelectorAll("[data-testid=step]").length).toBe(2);
  });
});
