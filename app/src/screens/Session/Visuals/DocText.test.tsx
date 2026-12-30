import { cleanup, fireEvent, render } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";
import { VisualLinkContext } from "./link";
import { SectionText } from "./PlanDesignDoc";

afterEach(() => { cleanup(); window.getSelection()?.removeAllRanges(); });

it("opens a bare or Markdown visual link, keeping source offsets and other addresses inert", () => {
  const body = [
    "See brindle://visual/v_bare1. Or [the *mock*](brindle://visual/v_named2).",
    "[brindle://visual/v_label](brindle://visual/v_label)",
    "Not [web](https://example.com) [js](javascript:alert) [deep](brindle://visual/v_x/extra)",
    "brindle://plan/p1 brindle://visual/v_x?run=1 https://e.com/?u=brindle://visual/v_x `brindle://visual/v_code`",
  ].join("\n\n");
  const open = vi.fn();
  const edit = vi.fn();
  const { container } = render(<VisualLinkContext.Provider value={open}><SectionText section="s" body={body} marks={[]} onOpen={edit} /></VisualLinkContext.Provider>);

  const links = [...container.querySelectorAll("a")];
  expect(links.map((a) => [a.getAttribute("href"), a.textContent])).toEqual([
    ["brindle://visual/v_bare1", "brindle://visual/v_bare1"],
    ["brindle://visual/v_named2", "the mock"],
    ["brindle://visual/v_label", "brindle://visual/v_label"],
  ]);
  for (const leaf of container.querySelectorAll<HTMLElement>("[data-o]")) {
    const at = Number(leaf.dataset.o);
    expect(body.slice(at, at + leaf.textContent!.length)).toBe(leaf.textContent);
  }
  // A drag over the link's words ends in a click: that selects them, for a comment.
  window.getSelection()!.selectAllChildren(links[0]);
  expect(fireEvent.click(links[0])).toBe(false);
  expect(open).not.toHaveBeenCalled();
  window.getSelection()!.removeAllRanges();
  for (const link of links) expect(fireEvent.click(link)).toBe(false);
  expect(open.mock.calls).toEqual([["v_bare1"], ["v_named2"], ["v_label"]]);
  expect(edit).not.toHaveBeenCalled();
});
