import { act, cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, expect, it } from "vitest";
import { sharedDesign } from "./libraryView";
import { CSRF_HEADER, webReaderClient } from "./webClient";
import { WebReader } from "./WebReader";

afterEach(cleanup);

const API = "/brindle/account/api";
const DOC = "doc_1";
const ME = "u_me";

/* A Library design view (docs/shared-designs-api.md), written by `author`, reviewed by Kai. */
const view = (author: string, extra: Record<string, unknown> = {}) => ({
  rev: 2, title: "Cloud workers", lede: "Why workers move.", decisions: [], threads: [], policy_reviewers: [], sign_offs: [], draft: null,
  sections: [{ id: "context", title: "Context", markdown: "Workers run on your machine." }],
  revisions: [{ rev: 1, author, source: "proposal", at: 1 }, { rev: 2, author, source: "edit", at: 2 }],
  reviewers: [{ sub: "u_kai", required: true }], can_edit: true, can_comment: true, can_suggest: true, can_sign_off: true,
  ...extra,
});

/* The website's server: answers by method and path, and keeps every request it was sent. */
function server(design: Record<string, unknown>) {
  const sent: { method: string; url: string; init: RequestInit }[] = [];
  const fetch = async (input: RequestInfo | URL, init: RequestInit = {}) => {
    const url = String(input), method = init.method ?? "GET";
    sent.push({ method, url, init });
    const path = url.slice(API.length).split("?")[0];
    const answer = method !== "GET" || path === `/analysis-docs/${DOC}/design` ? design
      : path.endsWith("/people") ? { people: [] } : path.endsWith("/members") ? { members: [] } : null;
    return new Response(JSON.stringify(answer ?? { error: "not_found" }), { status: answer ? 200 : 404 });
  };
  return { sent, fetch: fetch as typeof globalThis.fetch };
}

it("sends a review write to its Library route with the sign-in cookie and the site's CSRF token", async () => {
  const site = server(view("u_sam"));
  const client = webReaderClient({ api: API, csrf: "tok_1", me: ME, org: "org_1", fetch: site.fetch }, DOC);

  const shown = await client.writeSharedDesign(DOC, "comments", { rev: 2, anchor: { kind: "section", section: "context" }, text: "Why here?", client_id: "c1", repo: "/r" });

  const write = site.sent.find((r) => r.method === "POST")!;
  expect(write.url).toBe(`${API}/analysis-docs/${DOC}/design/comments`);
  expect(write.init.credentials).toBe("include");
  expect((write.init.headers as Record<string, string>)[CSRF_HEADER]).toBe("tok_1");
  // The reader's delivery id is the Library's idempotency key; nothing local goes up.
  expect(JSON.parse(write.init.body as string)).toEqual({ rev: 2, anchor: { kind: "section", section: "context" }, text: "Why here?", idempotency_key: "c1" });
  expect(shown.rev).toBe(2);
});

it("counts a required reviewer's open comment after their approval as changes requested", () => {
  const signedThenAsked = view("u_sam", {
    sign_offs: [{ sub: "u_kai", rev: 2, at: 10 }],
    threads: [{ id: 7, kind: "comment", status: "open", author: "u_kai", text: "Not yet", at: 20, rev: 2, anchor: { kind: "section", section: "context" } }],
  });

  const gate = sharedDesign(DOC, signedThenAsked, ME).gate!;

  expect(gate.state).toBe("changes_requested");
  expect(gate.reviewers?.find((r) => r.sub === "u_kai")?.status).toBe("changes_requested");
});

it("offers the author's app-only action as a brindle://doc link, in the bar and in the Viewing menu", async () => {
  const site = server(view(ME));
  const opened: string[] = [];
  render(<WebReader doc={DOC} org="org_1" me={ME} api={API} csrf="tok_1" back="/brindle/account/docs" fetch={site.fetch} open={(url) => opened.push(url)} />);

  // Build is the app's: in its place, the doc opens in brindle.
  fireEvent.click(await screen.findByTestId("plan-open-in-app"));
  expect(screen.queryByTestId("plan-build")).toBeNull();
  // The reader's Viewing menu opens it there too.
  fireEvent.click(screen.getByRole("button", { name: /Viewing/ }));
  fireEvent.click(await screen.findByTestId("doc-open-in-app"));
  expect(opened).toEqual([`brindle://doc/${DOC}?org=org_1`, `brindle://doc/${DOC}?org=org_1`]);
  await act(async () => {});
});
