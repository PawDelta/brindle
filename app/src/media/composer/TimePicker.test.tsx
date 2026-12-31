import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { setTimeFormat } from "../../lib/timeFormat";
import type { CalPost } from "../calendar/types";
import { CalendarComposer } from "./CalendarComposer";
import { TimePicker } from "./TimePicker";

describe("time picker", () => {
  afterEach(cleanup);

  it.each([
    "columns", "typing", "columns then Schedule", "typing then minutes", "columns then Command-Enter",
    "invalid then Schedule", "invalid then Command-Enter",
  ])("schedules a post at 2:37 PM using %s", async (method) => {
    const onSave = vi.fn<React.ComponentProps<typeof CalendarComposer>["onSave"]>(async (_existing, input, status) => ({
      id: "p1", revision: 1, date: input.date, status, text: input.text, slots: [],
      kind: "text", title: "", summary: "",
    } as CalPost));
    render(<CalendarComposer today="2026-12-15" accounts={[{ id: "x", platform: "x", handle: "@fernhill" }]}
      onSave={onSave} onDone={() => {}} />);
    fireEvent.change(screen.getByRole("textbox", { name: "Post text for X" }), {
      target: { value: "Winter Blend is back this weekend." },
    });
    fireEvent.click(screen.getByRole("button", { name: "Change" }));
    fireEvent.click(screen.getByRole("button", { name: "X time" }));
    const picker = within(screen.getByRole("dialog", { name: "X time" }));
    if (method === "typing") {
      const input = picker.getByRole("textbox");
      fireEvent.change(input, { target: { value: "2:37pm" } });
      fireEvent.keyDown(input, { key: "Enter" });
    } else if (method === "typing then minutes") {
      fireEvent.change(picker.getByRole("textbox"), { target: { value: "14:05" } });
      const minutes = within(picker.getByRole("listbox", { name: "Minute" })).getAllByRole("option");
      expect(minutes[5].getAttribute("aria-selected")).toBe("true");
      fireEvent.click(minutes[37]);
    } else {
      const twelveHour = !!picker.queryByRole("listbox", { name: "Period" });
      fireEvent.click(within(picker.getByRole("listbox", { name: "Hour" })).getByRole("option", { name: twelveHour ? "2" : "14" }));
      fireEvent.click(within(picker.getByRole("listbox", { name: "Minute" })).getByRole("option", { name: "37" }));
      if (twelveHour) fireEvent.click(within(picker.getByRole("listbox", { name: "Period" })).getAllByRole("option")[1]);
      if (method === "columns" || method.startsWith("invalid")) fireEvent.click(picker.getByRole("button", { name: "Done" }));
    }
    if (method.startsWith("invalid")) {
      fireEvent.click(screen.getByRole("button", { name: "X time" }));
      const input = screen.getByRole("textbox", { name: "Type a time" });
      fireEvent.change(input, { target: { value: "25:00" } });
      await act(async () => {
        if (method === "invalid then Command-Enter") {
          fireEvent.keyDown(input, { key: "Enter", metaKey: true });
        } else {
          const schedule = screen.getByRole("button", { name: /^Schedule/ });
          fireEvent.mouseDown(schedule);
          schedule.focus();
          fireEvent.click(schedule);
        }
      });
      expect(onSave.mock.calls.filter((call) => call[2] === "scheduled")).toEqual([]);
      expect(input.getAttribute("aria-invalid")).toBe("true");
      expect(document.activeElement).toBe(input);
      fireEvent.keyDown(input, { key: "Escape" });
      expect(screen.queryByRole("dialog", { name: "X time" })).toBeNull();
    }
    if (method === "columns then Command-Enter") {
      const done = picker.getByRole("button", { name: "Done" });
      done.focus();
      fireEvent.keyDown(done, { key: "Enter", metaKey: true });
    } else {
      const schedule = screen.getByRole("button", { name: /^Schedule/ });
      fireEvent.mouseDown(schedule);
      fireEvent.click(schedule);
    }
    await waitFor(() => expect(onSave.mock.calls.find((call) => call[2] === "scheduled")?.[1].slots)
      .toEqual([{ accountId: "x", dueAt: new Date("2026-12-16T14:37").toISOString() }]));
  });

  it("follows the time format chosen in Settings", () => {
    render(<TimePicker label="Time" value="14:37" onChange={() => {}} />);
    fireEvent.click(screen.getByRole("button", { name: "Time" }));
    const columns = () => screen.getAllByRole("listbox").map((list) => within(list).getAllByRole("option").length);
    const typed = () => screen.getByRole<HTMLInputElement>("textbox", { name: "Type a time" }).value;
    act(() => setTimeFormat("24-hour"));
    expect(columns()).toEqual([24, 60]);
    expect(typed()).toBe("14:37");
    act(() => setTimeFormat("12-hour"));
    expect(columns()).toEqual([12, 60, 2]);
    expect(typed()).toMatch(/2:37.PM/i);
    act(() => setTimeFormat("system"));
  });

  it.each(["14.37", "PM 2:37"])("reads a typed time with a localized separator or leading period (%s)", (text) => {
    const keep = vi.fn();
    render(<TimePicker label="Time" value="09:00" onChange={keep} />);
    fireEvent.click(screen.getByRole("button", { name: "Time" }));
    const input = screen.getByRole("textbox");
    fireEvent.change(input, { target: { value: text } });
    fireEvent.keyDown(input, { key: "Enter" });
    expect(keep).toHaveBeenCalledExactlyOnceWith("14:37");
  });

  it("uses the arrow keys to change the selected minute and Enter to commit it", () => {
    const keep = vi.fn();
    render(<TimePicker label="Time" value="14:36" onChange={keep} />);
    const trigger = screen.getByRole("button", { name: "Time" });
    fireEvent.click(trigger);
    const input = screen.getByRole("textbox") as HTMLInputElement;
    const original = input.value;
    expect(original.length).toBeGreaterThan(0);
    expect(input.selectionStart).toBe(0);
    expect(input.selectionEnd).toBe(original.length);
    fireEvent.keyDown(input, { key: "ArrowDown" });
    fireEvent.keyDown(document.activeElement!, { key: "ArrowRight" });
    fireEvent.keyDown(document.activeElement!, { key: "ArrowDown" });
    expect(input.value).not.toBe(original);
    fireEvent.keyDown(document.activeElement!, { key: "Enter" });
    expect(keep).toHaveBeenCalledWith("14:37");
    expect(document.activeElement).toBe(trigger);
  });

  it("keeps valid typed times on click-away and discards cancelled edits", () => {
    const keep = vi.fn();
    render(<TimePicker label="Time" value="09:00" onChange={keep} />);
    const trigger = screen.getByRole("button", { name: "Time" });
    fireEvent.click(trigger);
    const entry = screen.getByRole("textbox");
    fireEvent.change(entry, { target: { value: "25:00" } });
    fireEvent.keyDown(entry, { key: "Enter" });
    expect(entry.getAttribute("aria-invalid")).toBe("true");
    fireEvent.change(entry, { target: { value: "9:05" } });
    fireEvent.keyDown(entry, { key: "Escape" });
    expect(document.activeElement).toBe(trigger);
    expect(screen.queryByRole("dialog")).toBeNull();
    fireEvent.click(trigger);
    fireEvent.change(screen.getByRole("textbox"), { target: { value: " " } });
    fireEvent.mouseDown(document.body);
    fireEvent.click(document.body);
    expect(screen.queryByRole("dialog")).toBeNull();
    expect(keep).not.toHaveBeenCalled();
    fireEvent.click(trigger);
    fireEvent.change(screen.getByRole("textbox"), { target: { value: "9:05" } });
    fireEvent.mouseDown(document.body);
    fireEvent.click(document.body);
    expect(screen.queryByRole("dialog")).toBeNull();
    expect(keep).toHaveBeenCalledExactlyOnceWith("09:05");
  });

  it("keeps the picker above the bottom bar and inside the viewport when the window narrows", () => {
    vi.stubGlobal("innerWidth", 1280);
    vi.stubGlobal("innerHeight", 800);
    try {
      render(<TimePicker label="Time" value="09:00" onChange={() => {}} />);
      const trigger = screen.getByRole("button", { name: "Time" });
      vi.spyOn(trigger, "getBoundingClientRect").mockReturnValue(new DOMRect(1050, 700, 140, 40));
      fireEvent.click(trigger);
      const { style } = screen.getByRole("dialog");
      expect(parseFloat(style.top) + parseFloat(style.height)).toBeLessThan(700);
      expect(parseFloat(style.left) + parseFloat(style.width)).toBeLessThan(1280);
      vi.stubGlobal("innerWidth", 320);
      vi.stubGlobal("innerHeight", 480);
      vi.mocked(trigger.getBoundingClientRect).mockReturnValue(new DOMRect(12, 390, 105, 40));
      fireEvent(window, new Event("resize"));
      expect(parseFloat(style.top)).toBeGreaterThan(0);
      expect(parseFloat(style.top) + parseFloat(style.height)).toBeLessThan(390);
      expect(parseFloat(style.left)).toBeGreaterThan(0);
      expect(parseFloat(style.left) + parseFloat(style.width)).toBeLessThan(320);
    } finally {
      vi.unstubAllGlobals();
    }
  });
});
