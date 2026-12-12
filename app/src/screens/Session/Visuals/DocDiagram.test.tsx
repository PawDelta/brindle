import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";
import type { PlanSectionDTO } from "../../../api/schema";
import { Diagram } from "./DocDiagram";

// mermaid draws a fixed svg that carries its own inline max-width, as the real one does, painted
// from the page's theme (a variable and currentColor), which a saved file would not have.
vi.mock("mermaid", () => ({
  default: {
    initialize: () => {},
    render: async () => ({ svg: `<svg width="100%" viewBox="0 0 400 200" style="max-width: 400px;"><rect width="10" height="10" style="fill: var(--surface-2)"/><text fill="currentColor">A</text></svg>` }),
  },
}));

afterEach(() => { cleanup(); vi.restoreAllMocks(); vi.unstubAllGlobals(); document.documentElement.removeAttribute("style"); });

const textOf = (blob: Blob) => new Promise<string>((resolve) => {
  const reader = new FileReader();
  reader.onload = () => resolve(String(reader.result));
  reader.readAsText(blob);
});

const section = (kind: "svg" | "mermaid", markdown: string): PlanSectionDTO => ({ id: "figure", title: "Figure", kind, markdown });
const SVG = `<svg xmlns="http://www.w3.org/2000/svg" width="1200" height="300" viewBox="0 0 1200 300"><rect width="10" height="10"/></svg>`;

/* The plan's zoom is CSS `zoom` on the column, which scales px with the text but narrows the column's
   layout width. A diagram sized as a share of the column therefore never grew; one sized in px does,
   and scrolls inside its figure when it is wider than the column. */
it("sizes an svg diagram in px so it scales with the plan's zoom, and scrolls when wider than the column", () => {
  const { container } = render(<Diagram section={section("svg", SVG)} figure={1} />);
  const svg = container.querySelector("svg")!;
  expect(svg.style.width).toBe("720px");
  expect(svg.classList.contains("w-full")).toBe(false);
  expect(svg.classList.contains("max-w-full")).toBe(false);
  expect(container.querySelector<HTMLElement>("[data-diagram-scroll]")!.style.overflowX).toBe("auto");
});

it("sizes a mermaid diagram in px, over the svg's own inline max-width", async () => {
  const { container } = render(<Diagram section={section("mermaid", "flowchart LR\n  A-->B")} figure={1} />);
  await waitFor(() => expect(container.querySelector("svg")).toBeTruthy());
  const box = container.querySelector<HTMLElement>("[role=img]")!;
  expect(box.style.width).toBe("400px");
  expect(box.className).toContain("max-w-none!");
  expect(container.querySelector<HTMLElement>("[data-diagram-scroll]")!.style.overflowX).toBe("auto");
});

/* The saved svg is taken from the figure's drawing, whose paint is the page's theme: the file
   carries the colours that theme resolves to instead, and a viewBox, so it opens anywhere. */
it("downloads a mermaid diagram as a standalone SVG", async () => {
  document.documentElement.style.setProperty("--surface-2", "#eeeeee");
  document.documentElement.style.color = "rgb(1, 2, 3)";
  const saved: Blob[] = [];
  vi.stubGlobal("URL", class extends URL {
    static createObjectURL(blob: Blob) { saved.push(blob); return "blob:diagram"; }
    static revokeObjectURL() {}
  });
  const names: string[] = [];
  vi.spyOn(HTMLAnchorElement.prototype, "click").mockImplementation(function (this: HTMLAnchorElement) { names.push(this.download); });
  render(<Diagram section={{ ...section("mermaid", "flowchart LR\n  A-->B"), caption: "The flow" }} figure={1} />);
  fireEvent.click(await screen.findByRole("button", { name: "Download SVG" }));
  await waitFor(() => expect(saved).toHaveLength(1));
  expect(names).toEqual(["the-flow.svg"]);
  expect(saved[0].type).toBe("image/svg+xml");
  const file = await textOf(saved[0]);
  expect(file).toContain('xmlns="http://www.w3.org/2000/svg"');
  expect(file).toContain('viewBox="0 0 400 200"');
  expect(file).toContain("#eeeeee");
  expect(file).not.toMatch(/currentColor|var\(/i);
  await waitFor(() => expect(screen.getByRole("status").textContent).not.toBe(""));
});

it("copies a diagram to the clipboard as a PNG", async () => {
  const items: Record<string, Promise<Blob>>[] = [];
  vi.stubGlobal("ClipboardItem", class { constructor(public data: Record<string, Promise<Blob>>) { items.push(data); } });
  const write = vi.fn().mockResolvedValue(undefined);
  vi.stubGlobal("navigator", { ...navigator, clipboard: { write } });
  // jsdom has no canvas, and an image loads as soon as it is given its source.
  vi.spyOn(HTMLCanvasElement.prototype, "getContext").mockReturnValue(new Proxy({} as Record<string, unknown>, { get: (target, key) => (target[key as string] ??= vi.fn()) }) as never);
  vi.spyOn(HTMLCanvasElement.prototype, "toBlob").mockImplementation((done) => done(new Blob(["png"], { type: "image/png" })));
  vi.stubGlobal("Image", class {
    onload?: () => void;
    set src(_: string) { queueMicrotask(() => this.onload?.()); }
  });
  render(<Diagram section={section("svg", SVG)} figure={1} />);
  fireEvent.click(screen.getByRole("button", { name: "Copy image" }));
  await waitFor(() => expect(write).toHaveBeenCalledTimes(1));
  expect((await items[0]["image/png"]).type).toBe("image/png");
});
