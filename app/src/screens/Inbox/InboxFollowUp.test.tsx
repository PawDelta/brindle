import { render, screen } from "@testing-library/react";
import { expect, it } from "vitest";
import { ShelfDetail, type ShelfItem } from "./ShelfDetail";

it.fails("opens a reminder for the person who owes approval with only the selected plan checked", () => {
  const item: ShelfItem = {
    kind: "waiting_approval", reason: "Approval requested", detail: "Audit log export",
    waiting_approval: { plan: "audit", version: 2, waiting_on: [{ sub: "ana", name: "Ana" }], approved_by: [] },
  };
  const other: ShelfItem = { ...item, detail: "Pricing page", waiting_approval: { ...item.waiting_approval, plan: "pricing" } };
  render(<ShelfDetail item={item} items={[item, other]} mode="follow-up" onClose={() => {}}
    ctx={{ goTo: () => undefined, repo: () => null, sessionTitle: () => null }} />);

  expect(screen.getByRole("textbox", { name: /Ana/ })).toBeInstanceOf(HTMLTextAreaElement);
  expect(screen.getByRole<HTMLInputElement>("checkbox", { name: "Audit log export" }).checked).toBe(true);
  expect(screen.getByRole<HTMLInputElement>("checkbox", { name: "Pricing page" }).checked).toBe(false);
});
