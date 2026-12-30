import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, expect, it } from "vitest";
import type { Route } from "../../routes";
import { question } from "../../test/fixtures";
import { ItemLinks } from "./ItemLinks";

afterEach(cleanup);

it("opens the originating session from the question's context links", () => {
  const opened: string[] = [];
  render(<ItemLinks item={question} ctx={{
    goTo: (item) => () => opened.push(item.agent_id ?? ""),
    review: () => undefined, repo: () => null, sessionTitle: () => "Invites",
  }} />);

  fireEvent.click(screen.getByRole("button", { name: /session/ }));

  expect(opened).toEqual([question.agent_id]);
});

it("opens a quoted passage at its source section", () => {
  const opened: Route[] = [];
  render(<ItemLinks item={{ kind: "shared_doc_comment", reason: "Comment", doc: 12, section: "Storage", excerpt: "One year" }} ctx={{
    goTo: () => undefined, repo: () => null, sessionTitle: () => null, onNavigate: (route) => opened.push(route),
  }} />);

  fireEvent.click(screen.getByRole("button", { name: /Storage/ }));

  expect(opened).toEqual([{ screen: "knowledge", view: "docs", doc: 12, section: "Storage" }]);
});

it("omits unavailable destinations and compare URLs", () => {
  render(<ItemLinks item={{ ...question, doc: 12, url: "https://github.com/o/r/compare/main...invites" }} ctx={{
    goTo: () => undefined, repo: () => null, sessionTitle: () => null, openUrl: async () => undefined,
  }} />);

  expect(screen.queryByRole("group", { name: "Item context" })).toBeNull();
});

it("links to the PR and session changes ahead of the session when all three exist", () => {
  const routes: Route[] = [];
  const urls: string[] = [];
  const sessions: string[] = [];
  const url = "https://github.com/o/r/pull/9";
  render(<ItemLinks item={{ kind: "pr_opened", reason: "PR opened", agent_id: "worker", file_count: 4, url }} ctx={{
    goTo: (item) => () => sessions.push(item.agent_id ?? ""), repo: () => "/repo", sessionRoot: () => "root", sessionTitle: () => "Invites",
    onNavigate: (route) => routes.push(route), openUrl: async (url) => { urls.push(url); },
  }} />);

  expect(screen.getAllByRole("button")).toHaveLength(3);
  fireEvent.click(screen.getByRole("button", { name: /GitHub/ }));
  fireEvent.click(screen.getByRole("button", { name: /Session changes/ }));
  fireEvent.click(screen.getByRole("button", { name: "Open the session" }));
  expect(sessions).toEqual(["worker"]);
  expect(urls).toEqual([url]);
  expect(routes).toEqual([{ screen: "session", root: "root", repo: "/repo", sheet: { kind: "changes" } }]);
});
