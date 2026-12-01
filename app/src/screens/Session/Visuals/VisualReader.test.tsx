import { act, cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";
import { ReaderChrome } from "./VisualReader";
import type { VisualFrameProps } from "./frame";
import type { ExportClient } from "../../Knowledge/ExportMenu";

afterEach(cleanup);

const client: ExportClient = {
  docPolicy: async () => ({ export_destinations: ["download"] }),
  docExportConfig: async () => ({ google_client_id: null, google_client_secret: null, microsoft_client_id: null }),
  exportDoc: vi.fn(),
  exportVisual: vi.fn(),
};

it("shows a snapshot that can't come with Try again, and a late answer to an earlier ask never touches the newer one", async () => {
  // The page as the shell relays it: it answers only when this test says so, for the ask it names.
  const page: { asks: number; say?: VisualFrameProps["onMessage"]; source?: VisualFrameProps["source"] } = { asks: 0 };
  function Page({ snapshotRequest = 0, onMessage, source }: VisualFrameProps) {
    page.asks = snapshotRequest;
    page.say = onMessage;
    page.source = source;
    return <article aria-label="Chart" />;
  }
  render(<ReaderChrome title="Chart" meta="r1" source={{ kind: "session", id: "v1", rev: 1 }} onBack={() => {}} exportClient={client} Frame={Page} />);
  const say = (message: object) => act(() => page.say!(message, page.source!));
  const failed = () => screen.queryByTestId("visual-export-failed");

  // Attempt A: the page can't post its snapshot and says so. Try again asks anew (attempt B).
  fireEvent.click(screen.getByTestId("visual-export"));
  const a = page.asks;
  say({ type: "brindle.snapshot.failed", attempt: a });
  expect(failed()).toBeTruthy();
  fireEvent.click(screen.getByRole("button", { name: "Try again" }));
  const b = page.asks;
  expect(b).toBeGreaterThan(a);
  expect(failed()).toBeNull();

  // A's answers arriving late, while B is asked: neither a failure nor a snapshot of A stands for B.
  say({ type: "brindle.snapshot.failed", attempt: a });
  expect(failed()).toBeNull();
  say({ type: "brindle.snapshot", attempt: a, html: "<p>A</p>" });
  expect(screen.queryByTestId("export-menu")).toBeNull();
  // Waiting, Esc still closes the menu.
  fireEvent.keyDown(screen.getByTestId("visual-export"), { key: "Escape" });
  expect(screen.getByTestId("visual-export").getAttribute("aria-expanded")).toBe("false");

  // Asked again, the page's answer to this ask gives the menu.
  fireEvent.click(screen.getByTestId("visual-export"));
  say({ type: "brindle.snapshot", attempt: page.asks, html: "<p>Chart</p>" });
  expect(screen.getByTestId("export-menu")).toBeTruthy();

  // The reader goes (its page parked) and comes back on the same page: its first ask is not the
  // old reader's first ask, so the old reader's late reply never stands for the new one's.
  cleanup();
  render(<ReaderChrome title="Chart" meta="r1" source={{ kind: "session", id: "v1", rev: 1 }} onBack={() => {}} exportClient={client} Frame={Page} />);
  fireEvent.click(screen.getByTestId("visual-export"));
  expect(page.asks).not.toBe(a);
  say({ type: "brindle.snapshot.failed", attempt: a });
  expect(failed()).toBeNull();
  say({ type: "brindle.snapshot", attempt: page.asks, html: "<p>Chart</p>" });
  expect(screen.getByTestId("export-menu")).toBeTruthy();
});
