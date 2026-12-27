/* The Library shows people by name and never by their account id. */
import { cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";
import type { AccountInfo, DaemonClient, LibraryPerson } from "../../api/client";
import { DocsView } from "../Knowledge/DocsView";
import { docs, library } from "./libraryFake";
import { Face } from "./parts";

afterEach(() => {
  cleanup();
  localStorage.clear();
});

const AUTHORS: Record<string, string> = { cloud: "u_me", coedit: "u_gone", outbox: "u_lost", release: "u_ada" };
const REVIEWS: Record<string, object> = {
  cloud: { rev: 3, ready: false, reviewers: [{ sub: "u_dana" }, { sub: "u_sam" }], sign_offs: [{ sub: "u_dana", rev: 3 }] },
  outbox: { ready: false, reviewers: [{ sub: "u_sam" }] },
  // Its author is named by the plan's own ownership block.
  release: { ready: false, ownership: { author: { id: "u_ada", name: "Ada Jane Park" }, owner: null } },
};
const DANA: LibraryPerson = { sub: "u_dana", display_name: "Dana Kim", email: "dana@x.com" };
/* The daemon names a comment's author where the record does, and else sends its placeholder. */
const COMMENTS = [
  { id: 1, author: "teammate:u_dana", author_name: "A teammate", text: "Which machine?", replies: [] },
  { id: 2, author: "teammate:u_left", author_name: "Eve Stone", text: "Both.", replies: [] },
];

function daemon() {
  const base = library();
  return {
    ...base,
    meta: async () => ({ api_version: "1.1" }) as Awaited<ReturnType<DaemonClient["meta"]>>,
    account: async () => ({ subject: "u_me" }) as AccountInfo,
    docs: async () => ({ docs: docs.map((d) => ({ ...d, created_by: AUTHORS[d.id] })) }),
    doc: async (id: string) => {
      const got = await base.doc(id);
      return REVIEWS[id] ? { ...got, threads: id === "cloud" ? COMMENTS : [], design: { ...got.design, ...REVIEWS[id] } } : got;
    },
    // Open to every member, where a plan's own people list is refused to all but its editors.
    libraryPeople: vi.fn(async (): Promise<{ people: LibraryPerson[]; me?: string }> => ({ people: [DANA], me: "u_me" })),
  };
}

const options = (name: string) => [...screen.getByRole<HTMLSelectElement>("combobox", { name }).options].slice(1).map((o) => o.textContent);
/* Everything the person can read: text, and what a hover says. */
const readable = () => [document.body.textContent, ...[...document.querySelectorAll("[title]")].map((e) => e.getAttribute("title"))].join("\n");

it("names the people in the filters, on the cards and in the reader, and shows no account id", async () => {
  const client = daemon();
  render(<DocsView client={client} />);
  fireEvent.click(within(screen.getByRole("group", { name: "View" })).getByRole("button", { name: "Board" }));
  await waitFor(() => expect(options("Author")).toEqual(["A teammate", "A teammate (2)", "Ada Jane Park", "You"]));
  await waitFor(() => expect(options("Reviewer")).toEqual(["A teammate", "Dana Kim"]));
  const card = (id: string) => screen.getByTestId("library-board").querySelector<HTMLElement>(`[data-doc="${id}"]`)!;
  expect(card("release").textContent).toContain("Ada Jane Park");
  expect(within(card("cloud")).getByTitle("Dana Kim")).toBeTruthy();
  // The first and last names' letters, as every other avatar has them.
  expect(within(card("release")).getByTitle("Ada Jane Park").textContent).toBe("AP");
  expect(readable()).not.toContain("u_");

  // The option's value is still the id: picking a name filters by that person.
  fireEvent.change(screen.getByRole("combobox", { name: "Reviewer" }), { target: { value: "u_dana" } });
  expect([...screen.getByTestId("library-board").querySelectorAll("[data-doc]")].map((c) => c.getAttribute("data-doc"))).toEqual(["cloud"]);
  fireEvent.click(card("cloud"));
  // The card's own window names no one by id either; the plan opens from it.
  const task = await screen.findByTestId("board-task-window");
  expect(readable()).not.toContain("u_");
  fireEvent.click(within(task).getByRole("button", { name: "Open the plan" }));
  const approvals = await screen.findByRole("region", { name: "Approvals" });
  expect(approvals.textContent).toContain("Dana Kim");
  const comments = screen.getByRole("region", { name: "Comments" });
  expect([...comments.querySelectorAll("b")].map((b) => b.textContent)).toEqual(["Dana Kim", "Eve Stone"]);
  expect(readable()).not.toContain("u_");
});

it("names the people in a plan opened in the design reader", async () => {
  render(<DocsView client={daemon()} doc="cloud" design designReader={() => <Face sub="u_dana" />} />);
  expect(await screen.findByTitle("Dana Kim")).toBeTruthy();
});

it("reads the member list again with the next listing after a read that failed", async () => {
  const client = daemon();
  client.libraryPeople.mockRejectedValueOnce(new Error("offline"));
  render(<DocsView client={client} />);
  await waitFor(() => expect(options("Author")).toContain("You"));
  expect(options("Reviewer")).toEqual(["A teammate", "A teammate (2)"]);

  const show = (scope: string) => fireEvent.click(within(screen.getByRole("group", { name: "Scope" })).getByRole("button", { name: scope }));
  show("Mine");
  show("Everyone's");
  await waitFor(() => expect(options("Reviewer")).toEqual(["A teammate", "Dana Kim"]));
});

