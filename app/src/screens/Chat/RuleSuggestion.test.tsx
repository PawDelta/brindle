/* An outside agent's proposed rule in a message: who the finding was seen by. */

import { cleanup, render } from "@testing-library/react";
import { afterEach, expect, it } from "vitest";
import type { DaemonClient } from "../../api/client";
import type { ChatPostDTO } from "../../store/chat";
import { createAppStore } from "../../store/store";
import { StoreContext } from "../../store/useStore";
import { RuleSuggestion } from "./RuleSuggestion";

afterEach(cleanup);

const client = { chatDecide: async () => ({}) } as unknown as DaemonClient;

function card(rule: NonNullable<ChatPostDTO["rule"]>) {
  const store = createAppStore();
  store.dispatch({ type: "chat_state", state: { on: true, link: "live", org: "o_acme", me: { sub: "u_me" }, features: [],
    conversations: [{ conv: "c_general", type: "channel", name: "general", version: 1, links: [] }] } });
  const message: ChatPostDTO = { seq: 1, at: 1, kind: "message", by: { kind: "agent", name: "Ada" }, text: "Catch specific exceptions.", rule };
  return (
    <StoreContext.Provider value={store}>
      <RuleSuggestion message={message} conv="c_general" client={client} />
    </StoreContext.Provider>
  );
}

it("an outside agent's proposal's seen-on line counts the people from the names the server sends", () => {
  const { container } = render(card({ proposal: "wr_1", area: "learnings", text: "Catch specific exceptions.",
    repo: "github.com/acme/search", branches: 3, people: ["Maya Chen", "sam@example.com"] }));
  expect(container.textContent).toContain("2 people");
  expect(container.textContent).not.toContain("Maya Chen");
  expect(container.textContent).not.toContain("sam@example.com");
});
