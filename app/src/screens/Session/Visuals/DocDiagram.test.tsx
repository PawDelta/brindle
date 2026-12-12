import { cleanup, render, waitFor } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";
import type { PlanSectionDTO } from "../../../api/schema";
import { Diagram } from "./DocDiagram";

// mermaid draws a fixed svg that carries its own inline max-width, as the real one does.
vi.mock("mermaid", () => ({
  default: {
    initialize: () => {},
    render: async () => ({ svg: `<svg width="100%" viewBox="0 0 400 200" style="max-width: 400px;"><g></g></svg>` }),
  },
}));

afterEach(cleanup);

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
