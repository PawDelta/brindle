import { fireEvent, render, screen } from "@testing-library/react";
import { expect, it } from "vitest";
import { InboxShelf } from "./InboxShelf";
import type { ShelfItem } from "./ShelfDetail";

it.fails("opens the selected approval from the waiting shelf", () => {
  const item: ShelfItem = {
    kind: "waiting_approval", reason: "Approval requested", detail: "Audit log export",
    waiting_approval: { plan: "audit", version: 2, waiting_on: [{ sub: "ana" }], approved_by: [] },
  };
  render(<InboxShelf items={[item]} renderDetail={(selected, mode) => <output data-testid="shelf-detail">{selected.waiting_approval.plan}:{mode}</output>} />);

  fireEvent.click(screen.getByRole("button", { name: /Audit log export/ }));

  expect(screen.getByTestId("shelf-detail").textContent).toBe("audit:details");
});
