import { useEffect, useState } from "react";
import { act, cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, expect, it, onTestFinished, vi } from "vitest";
import { ExportButton } from "./ExportButton";
import { picturePlan } from "./planPicture";
import { PinLayer } from "./DocDiagram";
import { ReaderChrome } from "./VisualReader";
import type { VisualFrameProps } from "./frame";
import type { ExportClient } from "../../Knowledge/ExportMenu";

afterEach(() => { cleanup(); vi.restoreAllMocks(); vi.unstubAllGlobals(); });

function Page({ covered, snapshotRequest, onMessage, source }: VisualFrameProps) {
  useEffect(() => {
    if (snapshotRequest) onMessage({ type: "brindle.snapshot", attempt: snapshotRequest, html: "<p>Chart</p>" }, source);
  }, [snapshotRequest]);
  return <article hidden={covered} aria-label="Chart">Chart</article>;
}

function client(): ExportClient {
  vi.stubGlobal("URL", class extends URL {
    static createObjectURL() { return "blob:export"; }
    static revokeObjectURL() {}
  });
  vi.spyOn(HTMLAnchorElement.prototype, "click").mockImplementation(() => {});
  return {
    docPolicy: async () => ({ export_destinations: ["download"] }),
    docExportConfig: async () => ({ google_client_id: null, google_client_secret: null, microsoft_client_id: null }),
    exportDoc: vi.fn(),
    exportVisual: vi.fn().mockResolvedValue({ filename: "Chart.html", mime: "text/html", content_b64: btoa("<p>Chart</p>") }),
  };
}

it("restores the same visual after a download or export failure and keeps the result visible", async () => {
  const api = client();
  render(<ReaderChrome title="Chart" meta="r1" source={{ kind: "session", id: "v1", rev: 1 }}
    onBack={() => {}} exportClient={api} Frame={Page} />);
  const page = screen.getByRole("article");
  await act(async () => fireEvent.click(screen.getByTestId("visual-export")));
  expect(screen.queryByRole("article")).toBeNull();
  await act(async () => fireEvent.click(screen.getByRole("button", { name: "Download" })));
  expect(screen.getByRole("article")).toBe(page);
  expect(screen.getByRole("status").textContent).toContain("Chart.html");
  expect(screen.queryByTestId("export-menu")).toBeNull();

  vi.mocked(api.exportVisual!).mockRejectedValueOnce(new Error("Disk unavailable"));
  await act(async () => fireEvent.click(screen.getByTestId("visual-export")));
  await act(async () => fireEvent.click(screen.getByRole("button", { name: "Download" })));
  expect(screen.getByRole("article")).toBe(page);
  expect(screen.getByRole("status").textContent).not.toContain("Chart.html");
  expect(screen.getByRole("status").textContent).not.toBe("");
  expect(screen.queryByTestId("export-menu")).toBeNull();
});

it("keeps a plan and its Markdown export confirmation visible after closing the menu", async () => {
  const api = client();
  vi.mocked(api.exportVisual!).mockResolvedValue({ filename: "Plan.md", mime: "text/markdown", content_b64: btoa("# Plan") });
  function Plan() {
    const [open, setOpen] = useState(false);
    return <><ExportButton client={api} source={{ kind: "plan", id: "p1", rev: 1, markdown: "# Plan" }} open={open} onOpenChange={setOpen} /><article>Plan</article></>;
  }
  render(<Plan />);
  const page = screen.getByRole("article");
  await act(async () => fireEvent.click(screen.getByTestId("visual-export")));
  await act(async () => fireEvent.click(screen.getByRole("button", { name: "Download" })));
  expect(screen.getByRole("article")).toBe(page);
  expect(screen.queryByTestId("export-menu")).toBeNull();
  expect(screen.getByRole("status").textContent).toContain("Plan.md");
});

/* jsdom lays nothing out and has no canvas: every box (and every range of text) is 400 by 300, the
   canvas is a recorder, and an image loads (or, with "broken" in its source, fails) as soon as it is
   given its source. */
function drawing() {
  const box = { left: 0, top: 0, right: 400, bottom: 300, width: 400, height: 300, x: 0, y: 0 } as DOMRect;
  vi.spyOn(Element.prototype, "getBoundingClientRect").mockReturnValue(box);
  vi.spyOn(Element.prototype, "getClientRects").mockReturnValue([box] as unknown as DOMRectList);
  Object.defineProperty(Range.prototype, "getClientRects", { configurable: true, value: () => [box] });
  onTestFinished(() => { delete (Range.prototype as Partial<Range>).getClientRects; });
  const ctx = new Proxy({ measureText: () => ({ width: 40, fontBoundingBoxDescent: 4 }) } as Record<string, unknown>, {
    get: (target, key) => (target[key as string] ??= vi.fn()),
  });
  const canvas = vi.spyOn(HTMLCanvasElement.prototype, "getContext").mockReturnValue(ctx as never);
  const toBlob = vi.spyOn(HTMLCanvasElement.prototype, "toBlob").mockImplementation((done) => done(new Blob(["png"], { type: "image/png" })));
  const images: string[] = [];
  vi.stubGlobal("Image", class {
    onload?: () => void;
    onerror?: () => void;
    set src(src: string) { images.push(decodeURIComponent(src)); queueMicrotask(() => (src.includes("broken") ? this.onerror : this.onload)?.()); }
  });
  return { ctx, canvas, toBlob, images };
}

function PlanPage({ api }: { api: ExportClient }) {
  const [open, setOpen] = useState(false);
  return (
    <>
      <ExportButton client={api} source={{ kind: "plan", id: "p1", rev: 4, markdown: "# Plan" }} open={open} onOpenChange={setOpen} title="The plan"
        picture={(footer) => picturePlan(screen.getByRole("article"), 2, footer)} />
      <article>
        <h1>Plan</h1>
        <PinLayer spots={[{ pin: { id: 1, node: "A" }, at: null }]} />
        <svg viewBox="0 0 10 10"><rect width="10" height="10" /><foreignObject><p>label</p></foreignObject></svg>
      </article>
    </>
  );
}

it("downloads a PNG of the plan as shown, its diagram included, at twice its size", async () => {
  const api = client();
  vi.mocked(api.exportVisual!).mockResolvedValue({ filename: "Plan.md", mime: "text/markdown", content_b64: btoa("# Plan") });
  const { ctx, canvas, images } = drawing();
  render(<PlanPage api={api} />);
  await act(async () => fireEvent.click(screen.getByTestId("visual-export")));
  await act(async () => fireEvent.click(screen.getByRole("button", { name: "PNG image" })));
  await waitFor(() => expect(screen.getByRole("status").textContent).toContain("Plan.png"));
  expect(api.exportVisual).toHaveBeenCalledWith("p1", 4, "", "download", "# Plan");
  const drawn = canvas.mock.contexts[0] as HTMLCanvasElement;
  // The page at twice its size, with the source footer's band under it.
  expect(drawn.width).toBe(800);
  expect(drawn.height).toBeGreaterThan(600);
  expect(ctx.fillText).toHaveBeenCalledWith("Plan", expect.any(Number), expect.any(Number), expect.any(Number));
  expect(ctx.drawImage).toHaveBeenCalled();
  // Two images: the diagram, and the footer, which names the revision and, being a plan's, no figure.
  expect(images).toHaveLength(2);
  expect(images[0]).toContain("<rect");
  expect(images[0]).not.toMatch(/foreignObject/i);
  const footer = new DOMParser().parseFromString(images[1].replace(/^data:image\/svg\+xml;charset=utf-8,/, ""), "text/html").querySelector("[data-export-footer]")!;
  expect(footer.getAttribute("data-revision")).toBe("4");
  expect(footer.hasAttribute("data-figure")).toBe(false);
  // The comment pins over the page are left out of the picture.
  expect(screen.getByTestId("diagram-pins")).toBeTruthy();
  expect(ctx.fillText).not.toHaveBeenCalledWith("1", expect.any(Number), expect.any(Number), expect.any(Number));
  const saved = vi.mocked(HTMLAnchorElement.prototype.click).mock.contexts[0] as HTMLAnchorElement;
  expect(saved.download).toBe("Plan.png");
});

it("leaves a picture that won't load out of the PNG and draws the rest", async () => {
  const { ctx } = drawing();
  const { container } = render(<article><img src="data:image/png,broken" /><img src="data:image/png,fine" /><p>After</p></article>);
  await expect(picturePlan(container.querySelector("article")!)).resolves.toBeInstanceOf(Blob);
  expect(ctx.drawImage).toHaveBeenCalledTimes(1);
  expect(ctx.fillText).toHaveBeenCalledWith("After", expect.any(Number), expect.any(Number), expect.any(Number));
});

it("paints a solid colour whose last channel is 0, such as pure red", async () => {
  const { ctx } = drawing();
  const fills: unknown[] = [];
  vi.mocked(ctx.fillRect as () => void).mockImplementation(() => fills.push(ctx.fillStyle));
  const { container } = render(<article><div style={{ backgroundColor: "rgb(255, 0, 0)" }}>Red</div></article>);
  await picturePlan(container.querySelector("article")!);
  expect(fills).toContain("rgb(255, 0, 0)");
});

it("sizes text and borders by the zoom around them, as the boxes already are", async () => {
  const { ctx } = drawing();
  const { container } = render(
    <article><div style={{ zoom: 2 }}>
      <p style={{ fontSize: "10px", borderBottomStyle: "solid", borderBottomWidth: "3px", borderBottomColor: "blue" }}>Big</p>
    </div></article>,
  );
  await picturePlan(container.querySelector("article")!);
  expect(ctx.font).toContain("20px");
  // The 400 by 300 box's bottom border, 6px thick at twice the size.
  expect(ctx.fillRect).toHaveBeenCalledWith(0, 294, 400, 6);
});

it("keeps the menu open with Try again when the snapshot fails, and saves the PNG on the next go", async () => {
  const api = client();
  vi.mocked(api.exportVisual!).mockResolvedValue({ filename: "Plan.md", mime: "text/markdown", content_b64: btoa("# Plan") });
  const { toBlob } = drawing();
  // What WebKit does once a canvas is tainted.
  toBlob.mockImplementationOnce(() => { throw new DOMException("The operation is insecure.", "SecurityError"); });
  render(<PlanPage api={api} />);
  await act(async () => fireEvent.click(screen.getByTestId("visual-export")));
  await act(async () => fireEvent.click(screen.getByRole("button", { name: "PNG image" })));
  const again = await screen.findByRole("button", { name: "Try again" });
  expect(screen.getByTestId("export-menu")).toBeTruthy();
  expect(HTMLAnchorElement.prototype.click).not.toHaveBeenCalled();
  await act(async () => fireEvent.click(again));
  await waitFor(() => expect(screen.getByRole("status").textContent).toContain("Plan.png"));
  expect(screen.queryByTestId("export-menu")).toBeNull();
});
