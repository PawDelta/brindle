import { act, fireEvent, screen, within } from "@testing-library/react";
import type { Root } from "react-dom/client";
import { expect, it, vi } from "vitest";

const mounted = vi.hoisted(() => ({ root: undefined as Root | undefined }));
vi.mock("react-dom/client", async (load) => {
  const actual = await load<typeof import("react-dom/client")>();
  return {
    ...actual,
    createRoot: (node: HTMLElement) => (mounted.root = actual.createRoot(node)),
  };
});
vi.mock("../../components/PtyTerminal", () => import("../../test/panes"));

it("opens the running Winter Blend plan from the Fernhill demo launch list", async () => {
  const canvas = vi.spyOn(HTMLCanvasElement.prototype, "getContext").mockReturnValue(null);
  const root = document.createElement("div");
  root.id = "root";
  document.body.append(root);
  window.history.replaceState(null, "", "?view=launches");

  try {
    await act(async () => { await import("../../../shots/media-audit"); });

    const comingUp = await screen.findByRole("region", { name: "Coming up" });
    const ended = screen.getByRole("region", { name: "Ended" });
    expect(within(ended).getByRole("button", { name: /Gift boxes/ })).toBeTruthy();
    fireEvent.click(within(comingUp).getByRole("button", { name: /Winter Blend/ }));

    expect(screen.getByRole("complementary", { name: "Holding" }).getAttribute("data-hold")).toBe("page");
    expect(within(screen.getByRole("region", { name: "Launch day" })).getByRole("button", { name: /Winter Blend is here/ })
      .closest("[data-post]")?.getAttribute("data-status")).toBe("waiting");
  } finally {
    await act(async () => { mounted.root?.unmount(); });
    root.remove();
    window.history.replaceState(null, "", "/");
    canvas.mockRestore();
  }
});
