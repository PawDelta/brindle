import { afterEach, expect, it, onTestFinished, vi } from "vitest";
import { diagramSvg, pictureDiagram, picturePlan } from "./planPicture";

afterEach(() => { vi.restoreAllMocks(); vi.unstubAllGlobals(); });

// Layout and painting are recorded in jsdom, where neither is implemented.
function drawing() {
  const ctx = new Proxy({
    measureText: (text: string) => ({ width: text.length * 7, fontBoundingBoxDescent: 4 }),
  } as Record<string, unknown>, {
    get: (target, key) => (target[key as string] ??= vi.fn()),
  });
  const canvases: HTMLCanvasElement[] = [];
  vi.spyOn(HTMLCanvasElement.prototype, "getContext").mockReturnValue(ctx as never);
  vi.spyOn(HTMLCanvasElement.prototype, "toBlob").mockImplementation(function (this: HTMLCanvasElement, done) {
    canvases.push(this);
    done(new Blob(["png"], { type: "image/png" }));
  });
  const images: string[] = [];
  vi.stubGlobal("Image", class {
    onload?: () => void;
    set src(src: string) {
      images.push(decodeURIComponent(src.slice(src.indexOf(",") + 1)));
      queueMicrotask(() => this.onload?.());
    }
  });
  return { ctx, canvases, images };
}

function element<T extends Element>(markup: string): T {
  const host = document.createElement("div");
  host.innerHTML = markup;
  document.body.appendChild(host);
  onTestFinished(() => host.remove());
  return host.firstElementChild as T;
}

function layout(el: Element, x: number, width: number) {
  const box = new DOMRect(x, 0, width, 100);
  vi.spyOn(el, "getBoundingClientRect").mockReturnValue(box);
  vi.spyOn(el, "getClientRects").mockReturnValue([box] as unknown as DOMRectList);
}

it("keeps linked Mermaid nodes and their transforms and numbering in exports", async () => {
  const { images } = drawing();
  const plan = element<HTMLElement>(`<article><svg viewBox="0 0 400 100">
    <a href="https://example.com" xlink:href="https://example.com" transform="translate(10 20)" data-linked>
      <g class="node" data-id="A"><rect width="20" height="20"/></g>
    </a>
    <g class="node" data-id="B"><rect width="20" height="20"/></g>
  </svg></article>`);
  const svg = plan.querySelector("svg")!;
  layout(plan, 0, 400);
  layout(svg, 0, 400);
  const source = diagramSvg(svg, { number: true });
  await pictureDiagram(svg, 1, { number: true });
  await picturePlan(plan, 1);
  for (const exported of [source, ...images]) {
    const parsed = element<SVGSVGElement>(exported);
    const linked = parsed.querySelector("g[data-linked]");
    expect(linked?.getAttribute("transform")).toBe("translate(10 20)");
    expect(linked?.querySelector('g[data-id="A"] rect')).toBeTruthy();
    expect(parsed.querySelector("a, [href], [xlink\\:href]")).toBeNull();
  }
  for (const exported of [source, images[0]]) {
    expect([...element(exported).querySelectorAll("[data-export-box]")].map((box) => box.getAttribute("data-export-box")))
      .toEqual(["1", "2"]);
  }
});

it("draws the whole horizontally scrolled content and widens the plan PNG", async () => {
  const { ctx, canvases } = drawing();
  const plan = element<HTMLElement>(`<article><div data-diagram-scroll style="overflow-x:auto">
    <svg viewBox="0 0 700 100"><rect width="700" height="100"/></svg>
  </div></article>`);
  const scroll = plan.firstElementChild!;
  const svg = plan.querySelector("svg")!;
  layout(plan, 0, 400);
  layout(scroll, 20, 360);
  layout(svg, -60, 700);
  Object.defineProperties(scroll, {
    scrollLeft: { value: 80 },
    clientWidth: { value: 360 },
    scrollWidth: { value: 700 },
  });
  await picturePlan(plan, 1);
  expect(canvases[0].width).toBeGreaterThanOrEqual(720);
  expect(ctx.drawImage).toHaveBeenCalledWith(expect.anything(), 20, 0, 700, 100);
  expect(ctx.rect).toHaveBeenCalledWith(20, 0, 700, 100);
});

it("keeps the far end of a wide code block separate from the margin note beside it", async () => {
  const { ctx, canvases } = drawing();
  const plan = element<HTMLElement>(`<article>
    <div><pre style="overflow-x:auto">far-end</pre></div>
    <div data-testid="plan-margin"><aside>note</aside></div>
  </article>`);
  const column = plan.firstElementChild!;
  const code = plan.querySelector("pre")!;
  const margin = column.nextElementSibling!;
  layout(plan, 0, 640);
  layout(column, 20, 360);
  layout(code, 20, 360);
  layout(margin, 400, 220);
  layout(margin.firstElementChild!, 400, 220);
  Object.defineProperties(code, {
    scrollLeft: { value: 80 },
    clientWidth: { value: 360 },
    scrollWidth: { value: 700 },
  });
  Object.defineProperty(Range.prototype, "getClientRects", {
    configurable: true,
    value(this: Range) {
      if (this.startContainer.parentElement === code) return [new DOMRect(590, 0, 50, 20)];
      if (this.startContainer.parentElement === margin.firstElementChild) return [new DOMRect(400, 0, 30, 20)];
      return [];
    },
  });
  onTestFinished(() => { delete (Range.prototype as Partial<Range>).getClientRects; });
  await picturePlan(plan, 1);
  const textRuns = vi.mocked(ctx.fillText as CanvasRenderingContext2D["fillText"]).mock.calls;
  const farEnd = textRuns.find(([label]) => label === "far-end")!;
  const note = textRuns.find(([label]) => label === "note")!;
  expect(farEnd[1]).toBe(670);
  expect(ctx.rect).toHaveBeenCalledWith(20, 0, 700, 100);
  expect(note[1]).toBeGreaterThan(farEnd[1] + farEnd[3]!);
  expect(canvases[0].width).toBeGreaterThanOrEqual(note[1] + 220);
});

it("fits the complete footer under a narrow diagram in both SVG and PNG", async () => {
  const { canvases, images } = drawing();
  const svg = element<SVGSVGElement>('<svg viewBox="-4 -6 24 24"><rect x="-4" y="-6" width="24" height="24"/></svg>');
  const extra = { footer: { title: "A small diagram", figure: 12, rev: 34 } };
  const source = diagramSvg(svg, extra);
  await pictureDiagram(svg, 1, extra);
  for (const exported of [source, images[0]]) {
    const parsed = element<SVGSVGElement>(exported);
    const [x, , width] = parsed.getAttribute("viewBox")!.split(" ").map(Number);
    const footer = parsed.querySelector("[data-export-footer] text")!;
    const line = footer.textContent!;
    expect(line).toContain("Figure 12");
    expect(line).toContain("revision 34");
    const end = Number(footer.getAttribute("x")) + line.length * 7;
    expect(x + width).toBeGreaterThanOrEqual(end);
    expect(Number(parsed.getAttribute("width"))).toBe(width);
    expect(canvases[0].width).toBe(width);
  }
});
