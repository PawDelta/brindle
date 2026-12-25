/* The Library shows people by name and never by their account id. */
import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";
import type { AccountInfo, DaemonClient } from "../../api/client";
import type { SharePersonDTO } from "../../api/schema";
import { createAppStore } from "../../store/store";
import { inTestStore } from "../../test/harness";
import { DocsView } from "../Knowledge/DocsView";
import { docs, library } from "./libraryFake";

afterEach(() => {
  cleanup();
  localStorage.clear();
});

const AUTHORS: Record<string, string> = { cloud: "u_me", coedit: "u_gone", outbox: "u_lost", release: "u_ada" };
const REVIEWS: Record<string, object> = {
  cloud: { rev: 3, ready: false, reviewers: [{ sub: "u_dana" }, { sub: "u_sam" }], sign_offs: [{ sub: "u_dana", rev: 3 }] },
  outbox: { ready: false, reviewers: [{ sub: "u_sam" }] },
  // Its author is named by the plan's own ownership block.
  release: { ready: false, ownership: { author: { id: "u_ada", name: "Ada Park" }, owner: null } },
};
const DANA = { id: "u_dana", display_name: "Dana Kim", email: "dana@x.com" } as SharePersonDTO;

function daemon() {
  const base = library();
  return {
    ...base,
    meta: async () => ({ api_version: "1.1" }) as Awaited<ReturnType<DaemonClient["meta"]>>,
    account: async () => ({ subject: "u_me" }) as AccountInfo,
    docs: async () => ({ docs: docs.map((d) => ({ ...d, created_by: AUTHORS[d.id] })) }),
    doc: async (id: string) => {
      const got = await base.doc(id);
      return REVIEWS[id] ? { ...got, design: { ...got.design, ...REVIEWS[id] } } : got;
    },
    designPeople: vi.fn(async (id: string) => ({ people: id === "cloud" ? [DANA] : [] })),
  };
}

const options = (name: string) => [...screen.getByRole<HTMLSelectElement>("combobox", { name }).options].slice(1).map((o) => o.textContent);
/* Everything the person can read: text, and what a hover says. */
const readable = () => [document.body.textContent, ...[...document.querySelectorAll("[title]")].map((e) => e.getAttribute("title"))].join("\n");

it("names the people in the filters, on the cards and in the reader, and shows no account id", async () => {
  const client = daemon();
  render(<DocsView client={client} />);
  fireEvent.click(within(screen.getByRole("group", { name: "View" })).getByRole("button", { name: "Board" }));
  await waitFor(() => expect(options("Author")).toEqual(["A teammate", "A teammate (2)", "Ada Park", "You"]));
  await waitFor(() => expect(options("Reviewer")).toEqual(["A teammate", "Dana Kim"]));
  const card = (id: string) => screen.getByTestId("library-board").querySelector<HTMLElement>(`[data-doc="${id}"]`)!;
  expect(card("release").textContent).toContain("Ada Park");
  expect(within(card("cloud")).getByTitle("Dana Kim")).toBeTruthy();
  expect(readable()).not.toContain("u_");
  // One read a plan with someone unnamed, and none for the plan whose record already names its author.
  await waitFor(() => expect(client.designPeople.mock.calls.map(([id]) => id).sort()).toEqual(["cloud", "coedit", "outbox"]));

  // The option's value is still the id: picking a name filters by that person.
  fireEvent.change(screen.getByRole("combobox", { name: "Reviewer" }), { target: { value: "u_dana" } });
  expect([...screen.getByTestId("library-board").querySelectorAll("[data-doc]")].map((c) => c.getAttribute("data-doc"))).toEqual(["cloud"]);
  fireEvent.click(card("cloud"));
  const approvals = await screen.findByRole("region", { name: "Approvals" });
  expect(approvals.textContent).toContain("Dana Kim");
  expect(readable()).not.toContain("u_");
});

it("drops the answer to an earlier listing, and asks only once about an id however often the plans are listed again", async () => {
  const client = daemon();
  const list = client.docs;
  client.docs = async (query?: { scope?: string }) => (query?.scope === "user" ? { docs: [] } : list());
  let late: ((got: { people: SharePersonDTO[] }) => void) | undefined;
  client.designPeople.mockImplementation(async () => ({ people: [] }));
  client.designPeople.mockImplementationOnce(() => new Promise((resolve) => { late = resolve; }));
  render(<DocsView client={client} />);
  const asked = () => client.designPeople.mock.calls.map(([id]) => id).sort();
  const show = (scope: string) => fireEvent.click(within(screen.getByRole("group", { name: "Scope" })).getByRole("button", { name: scope }));
  const listed = async () => {
    await waitFor(() => expect(options("Reviewer")).toEqual(["A teammate", "A teammate (2)"]));
    await act(async () => {});
  };
  await waitFor(() => expect(late).toBeDefined());

  show("Mine");
  await waitFor(() => expect(screen.queryByRole("combobox", { name: "Reviewer" })).toBeNull());
  await act(async () => late!({ people: [{ ...DANA, id: "u_gone", display_name: "Gil Roy" }] }));
  show("Everyone's");
  await listed();
  // The answer no listing took is asked for again, and the one that came too late is not shown.
  await waitFor(() => expect(asked()).toEqual(["cloud", "coedit", "coedit", "outbox"]));
  expect(readable()).not.toContain("Gil Roy");

  show("Mine");
  await waitFor(() => expect(screen.queryByRole("combobox", { name: "Reviewer" })).toBeNull());
  show("Everyone's");
  await listed();
  expect(asked()).toHaveLength(4);
});

it("drops a name that arrives after the account changed", async () => {
  const store = createAppStore();
  const signIn = (org: string) => store.dispatch({ type: "account", account: { signed_in: true, org_id: org } as AccountInfo });
  signIn("one");
  const client = daemon();
  let late: ((got: { people: SharePersonDTO[] }) => void) | undefined;
  client.designPeople.mockImplementation(async () => ({ people: [] }));
  client.designPeople.mockImplementationOnce(() => new Promise((resolve) => { late = resolve; }));
  render(inTestStore(<DocsView client={client} />, store));
  await waitFor(() => expect(late).toBeDefined());

  act(() => signIn("two"));
  // The new account reads for itself rather than joining the read still out for the old one.
  await waitFor(() => expect(client.designPeople.mock.calls.length).toBeGreaterThan(1));
  await act(async () => late!({ people: [DANA] }));
  await waitFor(() => expect(options("Reviewer")).toEqual(["A teammate", "A teammate (2)"]));
  expect(readable()).not.toContain("Dana Kim");
});
