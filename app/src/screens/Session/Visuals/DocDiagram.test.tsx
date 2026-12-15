import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import type { PlanSectionDTO } from "../../../api/schema";
import { Diagram } from "./DocDiagram";

// mermaid draws a fixed svg that carries its own inline max-width, as the real one does, painted
// from the page's theme (a variable and currentColor), which a saved file would not have.
vi.mock("mermaid", () => ({
  default: {
    initialize: () => {},
    render: async () => ({ svg: `<svg width="100%" viewBox="0 0 400 200" style="max-width: 400px;"><rect width="10" height="10" style="fill: var(--surface-2)"/><text fill="currentColor">A</text><g class="node" data-id="A"><rect x="-20" y="-10" width="40" height="20"/></g><g class="node" data-id="B"><rect x="-20" y="-10" width="40" height="20"/></g></svg>` }),
  },
}));

beforeEach(() => {
  vi.spyOn(HTMLCanvasElement.prototype, "getContext").mockReturnValue({
    measureText: (text: string) => ({ width: text.length * 7 }),
  } as CanvasRenderingContext2D);
});
afterEach(() => { cleanup(); vi.restoreAllMocks(); vi.unstubAllGlobals(); document.documentElement.removeAttribute("style"); });

const textOf = (blob: Blob) => new Promise<string>((resolve) => {
  const reader = new FileReader();
  reader.onload = () => resolve(String(reader.result));
  reader.readAsText(blob);
});

const section = (kind: "svg" | "mermaid", markdown: string): PlanSectionDTO => ({ id: "figure", title: "Figure", kind, markdown });
const SOURCE = { title: "The plan", rev: 7 };
// jsdom's serializer repeats xmlns, which an XML parser refuses; the html parser reads the same structure.
const parse = (source: string) => new DOMParser().parseFromString(source.replace(/^data:image\/svg\+xml;charset=utf-8,/, ""), "text/html");
const SVG = `<svg xmlns="http://www.w3.org/2000/svg" width="1200" height="300" viewBox="0 0 1200 300"><rect width="10" height="10"/></svg>`;

/* The plan's zoom is CSS `zoom` on the column, which scales px with the text but narrows the column's
   layout width. A diagram sized as a share of the column therefore never grew; one sized in px does,
   and scrolls inside its figure when it is wider than the column. */
it("sizes an svg diagram in px so it scales with the plan's zoom, and scrolls when wider than the column", () => {
  const { container } = render(<Diagram section={section("svg", SVG)} figure={1} source={SOURCE} />);
  const svg = container.querySelector("svg")!;
  expect(svg.style.width).toBe("720px");
  expect(svg.classList.contains("w-full")).toBe(false);
  expect(svg.classList.contains("max-w-full")).toBe(false);
  expect(container.querySelector<HTMLElement>("[data-diagram-scroll]")!.style.overflowX).toBe("auto");
});

/* A viewBox is the drawing's own units, not px: a small one still fills the column, in a box sized
   as a share of the column times the plan's zoom, so it grows with the zoom too. */
it("fills the column with an svg diagram whose viewBox is small, scaling with the plan's zoom", () => {
  const { container } = render(<Diagram section={section("svg", `<svg viewBox="0 0 100 60"><rect width="10" height="10"/></svg>`)} figure={1} source={SOURCE} />);
  expect(container.querySelector("svg")!.style.width).toBe("100%");
  const box = container.querySelector<HTMLElement>("[data-diagram-scroll]")!.firstElementChild as HTMLElement;
  expect(box.style.width).toContain("100% * var(--doc-zoom");
  expect(box.classList.contains("w-fit")).toBe(false);
});

it("can be exported once a later revision fixes a broken diagram", () => {
  const { rerender } = render(<Diagram section={section("svg", "not a drawing")} figure={1} source={SOURCE} />);
  expect(screen.queryByRole("button", { name: "Download SVG" })).toBeNull();
  rerender(<Diagram section={section("svg", SVG)} figure={1} source={SOURCE} />);
  expect(screen.getByRole<HTMLButtonElement>("button", { name: "Download SVG" }).disabled).toBe(false);
});

it("sizes a mermaid diagram in px, over the svg's own inline max-width", async () => {
  const { container } = render(<Diagram section={section("mermaid", "flowchart LR\n  A-->B")} figure={1} source={SOURCE} />);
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
  render(<Diagram section={{ ...section("mermaid", "flowchart LR\n  A-->B"), caption: "The flow" }} figure={1} source={SOURCE} />);
  // The buttons show before mermaid has drawn, and stay disabled until the drawing is on the page.
  const download = screen.getByRole<HTMLButtonElement>("button", { name: "Download SVG" });
  expect(document.querySelector("[data-diagram] svg")).toBeNull();
  expect(download.disabled).toBe(true);
  await waitFor(() => expect(download.disabled).toBe(false));
  fireEvent.click(download);
  await waitFor(() => expect(saved).toHaveLength(1));
  expect(names).toEqual(["the-flow.svg"]);
  expect(saved[0].type).toBe("image/svg+xml");
  const file = await textOf(saved[0]);
  expect(file).toContain('xmlns="http://www.w3.org/2000/svg"');
  // The drawing's own width and origin, under a taller box: the footer's band.
  expect(file).toMatch(/viewBox="0 0 400 \d+"/);
  expect(file).toContain("#eeeeee");
  expect(file).not.toMatch(/currentColor|var\(/i);
  await waitFor(() => expect(screen.getByRole("status").textContent).not.toBe(""));
});

it("copies a small-viewBox diagram to the clipboard at its displayed size", async () => {
  const items: Record<string, Promise<Blob>>[] = [];
  vi.stubGlobal("ClipboardItem", class { constructor(public data: Record<string, Promise<Blob>>) { items.push(data); } });
  const write = vi.fn().mockResolvedValue(undefined);
  vi.stubGlobal("navigator", { ...navigator, clipboard: { write } });
  // jsdom has no canvas, and an image loads as soon as it is given its source.
  const canvas = vi.mocked(HTMLCanvasElement.prototype.getContext).mockReturnValue(new Proxy({
    measureText: (text: string) => ({ width: text.length * 7 }),
  } as Record<string, unknown>, { get: (target, key) => (target[key as string] ??= vi.fn()) }) as never);
  vi.spyOn(HTMLCanvasElement.prototype, "toBlob").mockImplementation((done) => done(new Blob(["png"], { type: "image/png" })));
  const images: string[] = [];
  vi.stubGlobal("Image", class {
    onload?: () => void;
    set src(src: string) { images.push(decodeURIComponent(src)); queueMicrotask(() => this.onload?.()); }
  });
  const { container } = render(<Diagram section={section("svg", '<svg viewBox="0 0 10 5"><rect width="10" height="5"/></svg>')} figure={1} source={SOURCE} pins={[{ id: 1, point: { x: 5, y: 2 } }]} />);
  const displayed = { width: 400, height: 200 };
  vi.spyOn(container.querySelector("[data-diagram-scroll] svg")!, "getBoundingClientRect").mockReturnValue(DOMRect.fromRect(displayed));
  expect(document.querySelector("[data-pin]")).toBeTruthy();
  fireEvent.click(screen.getByRole("button", { name: "Copy image" }));
  await waitFor(() => expect(write).toHaveBeenCalledTimes(1));
  expect((await items[0]["image/png"]).type).toBe("image/png");
  expect(canvas.mock.contexts[0]).toHaveProperty("width", displayed.width * 2);
  // What the PNG is drawn from names the plan's revision and figure, and has none of the page's pins.
  expect(images).toHaveLength(1);
  const drawn = parse(images[0]);
  const footer = drawn.querySelector("[data-export-footer]")!;
  expect([footer.getAttribute("data-revision"), footer.getAttribute("data-figure")]).toEqual(["7", "1"]);
  expect(drawn.querySelector("[data-pin]")).toBeNull();
  expect(drawn.querySelector("[data-export-box]")).toBeNull();
});

/* A mermaid figure's SVG file: the footer sits in a band added under the drawing, the boxes are
   numbered only when asked, and the pins drawn over the figure never reach the file. */
it.each([[false, 0], [true, 2]])("exports a mermaid diagram with its source footer, numbering its boxes: %s", async (numbered, boxes) => {
  const saved: Blob[] = [];
  vi.stubGlobal("URL", class extends URL {
    static createObjectURL(blob: Blob) { saved.push(blob); return "blob:diagram"; }
    static revokeObjectURL() {}
  });
  vi.spyOn(HTMLAnchorElement.prototype, "click").mockImplementation(() => {});
  render(<Diagram section={section("mermaid", "flowchart LR\n  A-->B")} figure={2} source={SOURCE} pins={[{ id: 1, node: "A" }]} />);
  // The toggle and an unplaced pin show before mermaid has drawn: export only once the button is
  // enabled, which follows the drawing reaching the page.
  const download = screen.getByRole<HTMLButtonElement>("button", { name: "Download SVG" });
  await waitFor(() => expect(download.disabled).toBe(false));
  expect(document.querySelector("[data-pin]")).toBeTruthy();
  if (numbered) fireEvent.click(screen.getByTestId("diagram-number-boxes"));
  fireEvent.click(download);
  await waitFor(() => expect(saved).toHaveLength(1));
  const file = parse(await textOf(saved[0]));
  const footer = file.querySelector("[data-export-footer]")!;
  expect([footer.getAttribute("data-revision"), footer.getAttribute("data-figure")]).toEqual(["7", "2"]);
  // The band under the drawing: its viewBox and size grow by the same footer.
  const root = file.querySelector("svg")!;
  const [w, h] = root.getAttribute("viewBox")!.split(" ").slice(2).map(Number);
  expect(w).toBe(400);
  expect(h).toBeGreaterThan(200);
  expect(Number(root.getAttribute("height"))).toBeGreaterThan(200);
  expect([...file.querySelectorAll("[data-export-box]")].map((b) => b.getAttribute("data-export-box"))).toEqual(Array.from({ length: boxes }, (_, i) => String(i + 1)));
  expect(file.querySelector("[data-pin]")).toBeNull();
});

it("offers the box numbers only on a mermaid diagram", () => {
  render(<Diagram section={section("svg", SVG)} figure={1} source={SOURCE} />);
  expect(screen.queryByTestId("diagram-number-boxes")).toBeNull();
});
