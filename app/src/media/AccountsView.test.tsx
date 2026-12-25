import { cleanup, fireEvent, render, screen, within } from "@testing-library/react";
import { afterEach, expect, it } from "vitest";
import { ACCOUNTS } from "./fixtures";
import { AccountsView } from "./AccountsView";

afterEach(cleanup);

const groupNames = () => screen.getAllByRole("region").map((r) => r.getAttribute("aria-label")).filter((n) => !n?.endsWith("details"));

it("groups accounts by platform, narrows them by search and platform, and shows the picked one in the detail pane", () => {
  const unordered = [...ACCOUNTS.filter((a) => a.platform !== "x"), ...ACCOUNTS.filter((a) => a.platform === "x")];
  render(<AccountsView accounts={unordered} />);
  expect(groupNames()).toEqual([...new Set(ACCOUNTS.map((a) => a.group))]);
  // the first account is open
  expect(screen.getByRole("region", { name: `${ACCOUNTS[0].name} details` })).toBeTruthy();

  fireEvent.change(screen.getByRole("combobox"), { target: { value: "bluesky" } });
  expect(groupNames()).toEqual(["Bluesky"]);

  fireEvent.change(screen.getByRole("combobox"), { target: { value: "all" } });
  fireEvent.change(screen.getByRole("searchbox"), { target: { value: "wróbel" } });
  expect(groupNames()).toEqual(["LinkedIn profiles"]);
  const list = within(screen.getByRole("region", { name: "LinkedIn profiles" }));
  fireEvent.click(list.getByRole("button"));
  expect(screen.getByRole("region", { name: "Kasia Wróbel details" })).toBeTruthy();

  fireEvent.change(screen.getByRole("searchbox"), { target: { value: "no such account" } });
  expect(groupNames()).toEqual([]);
});
