import { act, fireEvent, render, screen, within } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";
import { setTimeFormat } from "../../lib/timeFormat";
import { MissedReportCard } from "./MissedReportCard";
import type { MissedReport } from "./types";

afterEach(() => setTimeFormat("system"));

it("lists the report events in engine order and drafts them through the client", async () => {
  const report: MissedReport = {
    id: "overnight", start: "2026-12-14T22:40:00-05:00", end: "2026-12-15T08:15:00-05:00",
    events: [
      { kind: "launch", time: "2026-12-15T01:00:00-05:00", line: "The launch slot went by with nothing queued" },
      { kind: "release", time: "2026-12-15T02:10:00-05:00", line: "2.14.2 shipped with no post" },
    ],
    canDraft: true, interested: false,
  };
  let current = report;
  const client = {
    mediaMissed: async () => ({ report: current }),
    draftMediaMissed: vi.fn(async (_id: string) => {
      current = { ...report, canDraft: false };
      return { drafted: 2, report: current };
    }),
    dismissMediaMissed: async () => ({ report: null }),
    notifyMediaHosting: async () => ({ report: current }),
  };
  render(<MissedReportCard client={client} onDrafted={() => {}} />);
  const card = await screen.findByRole("article");
  expect(within(card).getAllByRole("listitem").map((row) => row.textContent)).toEqual(report.events.map((event) => event.line));
  // An open report follows a change of time format made in another window.
  const start = card.querySelector("time")!;
  act(() => setTimeFormat("24-hour"));
  const before = start.textContent;
  act(() => setTimeFormat("12-hour"));
  expect(start.textContent).not.toBe(before);
  fireEvent.click(within(card).getByRole("button", { name: "Draft them now" }));
  expect(await within(card).findByRole("status")).toBeTruthy();
  expect(client.draftMediaMissed).toHaveBeenCalledWith(report.id);
});
