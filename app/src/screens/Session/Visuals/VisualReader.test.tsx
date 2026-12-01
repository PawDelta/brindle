import { act, cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";
import { ReaderChrome, SNAPSHOT_WAIT_MS } from "./VisualReader";
import type { VisualFrameProps } from "./frame";
import type { ExportClient } from "../../Knowledge/ExportMenu";

afterEach(() => { cleanup(); vi.useRealTimers(); });

const client: ExportClient = {
  docPolicy: async () => ({ export_destinations: ["download"] }),
  docExportConfig: async () => ({ google_client_id: null, google_client_secret: null, microsoft_client_id: null }),
  exportDoc: vi.fn(),
  exportVisual: vi.fn(),
};

it("never leaves Export preparing for ever: a page that doesn't answer, or can't, shows Try again", async () => {
  vi.useFakeTimers();
  // The page as the shell relays it: it answers only when this test says so.
  const page: { asks: number; say?: VisualFrameProps["onMessage"]; source?: VisualFrameProps["source"] } = { asks: 0 };
  function Page({ snapshotRequest = 0, onMessage, source }: VisualFrameProps) {
    page.asks = snapshotRequest;
    page.say = onMessage;
    page.source = source;
    return <article aria-label="Chart" />;
  }
  render(<ReaderChrome title="Chart" meta="r1" source={{ kind: "session", id: "v1", rev: 1 }} onBack={() => {}} exportClient={client} Frame={Page} />);

  // The page never answers (its post was refused): after the wait, the menu says so.
  fireEvent.click(screen.getByTestId("visual-export"));
  expect(page.asks).toBe(1);
  expect(screen.queryByTestId("visual-export-failed")).toBeNull();
  act(() => { vi.advanceTimersByTime(SNAPSHOT_WAIT_MS); });
  expect(screen.getByTestId("visual-export-failed")).toBeTruthy();

  // Try again asks the page anew; one that says it can't post shows failed at once, no wait.
  fireEvent.click(screen.getByRole("button", { name: "Try again" }));
  expect(page.asks).toBe(2);
  expect(screen.queryByTestId("visual-export-failed")).toBeNull();
  act(() => page.say!({ type: "brindle.snapshot.failed" }, page.source!));
  expect(screen.getByTestId("visual-export-failed")).toBeTruthy();

  // And one that answers in time gives the menu.
  fireEvent.click(screen.getByRole("button", { name: "Try again" }));
  expect(page.asks).toBe(3);
  act(() => page.say!({ type: "brindle.snapshot", html: "<p>Chart</p>" }, page.source!));
  act(() => { vi.advanceTimersByTime(SNAPSHOT_WAIT_MS); });
  expect(screen.queryByTestId("visual-export-failed")).toBeNull();
  expect(screen.getByTestId("export-menu")).toBeTruthy();
});
