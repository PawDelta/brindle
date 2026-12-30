import { render, screen, waitFor } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import type { DaemonClient, VisualDTO } from "../../../api/client";
import { LinkedVisual } from "./LinkedVisual";

const reader = vi.fn();
vi.mock("./VisualReader", () => ({
  VisualReader: (props: { repo?: string; visual: VisualDTO | null }) => {
    reader(props);
    return <p>{props.visual?.title}</p>;
  },
}));

const visual: VisualDTO = { id: "v_1", session: "other", title: "Elsewhere", by: "other", kind: "visual", rev: 1, kept: false, unread: false, created_at: 0, repo: "/repos/theirs" };

describe("LinkedVisual", () => {
  it("reads export policy from the visual's own repo, not the screen's", async () => {
    const client = { linkedVisual: vi.fn().mockResolvedValue(visual) } as unknown as DaemonClient;
    render(<LinkedVisual client={client} root="here" id="v_1" repo="/repos/mine" back={() => undefined} source={{ visuals: [], loading: false } as never} />);
    await waitFor(() => expect(screen.getByText("Elsewhere")).toBeTruthy());
    expect(reader).toHaveBeenLastCalledWith(expect.objectContaining({ repo: "/repos/theirs" }));
  });
});
