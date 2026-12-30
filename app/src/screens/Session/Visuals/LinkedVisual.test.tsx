import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { useEffect } from "react";
import { afterEach, describe, expect, it, vi } from "vitest";
import type { DaemonClient, VisualDTO } from "../../../api/client";
import type { VisualFrameProps } from "./frame";
import { LinkedVisual } from "./LinkedVisual";

// The sandboxed page itself can't run here: this one only answers the snapshot Export asks for.
vi.mock("./frame", async (original) => ({
  ...(await original<typeof import("./frame")>()),
  VisualFrame: ({ source, snapshotRequest, onMessage }: VisualFrameProps) => {
    useEffect(() => {
      if (snapshotRequest) onMessage?.({ type: "brindle.snapshot", attempt: snapshotRequest, html: "<p>page</p>" }, source);
    }, [snapshotRequest]);
    return <article />;
  },
}));

afterEach(cleanup);

const visual: VisualDTO = { id: "v_1", session: "other", title: "Elsewhere", by: "other", kind: "visual", rev: 1, kept: false, unread: false, created_at: 0 };
const MINE = "/repos/mine";
const THEIRS = "/repos/theirs";

describe("LinkedVisual", () => {
  it.each([
    { allows: THEIRS, offered: true },
    { allows: MINE, offered: false },
  ])("offers Export what the visual's own repo allows (Drive allowed in $allows)", async ({ allows, offered }) => {
    const client = {
      linkedVisual: async () => ({ ...visual, repo: THEIRS }),
      markVisualRead: async () => visual,
      // Every repo allows a second destination, so the menu shows when its policy has been read.
      docPolicy: async (repo?: string) => ({ export_destinations: ["download", repo === allows ? "google_docs" : "sharepoint"] }),
      docExportConfig: async () => ({ google_client_id: "g", google_client_secret: null, microsoft_client_id: "m" }),
      exportDoc: vi.fn(),
      exportVisual: vi.fn(),
    } as unknown as DaemonClient;
    render(<LinkedVisual client={client} root="here" id="v_1" repo={MINE} back={() => undefined} source={{ visuals: [], loading: false } as never} />);
    fireEvent.click(await screen.findByTestId("visual-export"));
    await screen.findByText(offered ? "Google Drive" : "SharePoint");
    expect(!!screen.queryByText("Google Drive")).toBe(offered);
  });
});
