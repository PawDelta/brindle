import { fireEvent, render, screen } from "@testing-library/react";
import { expect, it } from "vitest";
import type { Route } from "../../routes";
import { RelatedInfo } from "./RelatedInfo";

it.fails("shows a local search result's snippet and opens its document section", () => {
  const opened: Route[] = [];
  const snippet = "People choose which teams they join.";
  render(<RelatedInfo results={[{
    kind: "document", title: "Privacy notes", snippet, target: { kind: "document", id: 12, section: "Consent" },
  }]} onNavigate={(route) => opened.push(route)} />);

  expect(screen.getByText(snippet)).toBeTruthy();
  fireEvent.click(screen.getByRole("button", { name: /Privacy notes/ }));

  expect(opened).toEqual([{ screen: "knowledge", view: "docs", doc: 12, section: "Consent" }]);
});
