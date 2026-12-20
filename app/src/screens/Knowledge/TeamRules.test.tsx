import { act, cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { StrictMode } from "react";
import { afterEach, expect, it } from "vitest";
import { DaemonClient } from "../../api/client";
import { createAppStore } from "../../store/store";
import { StoreContext } from "../../store/useStore";
import { BASE_URL, TOKEN } from "../../test/fakeDaemon";
import { TeamRules } from "./TeamRules";

afterEach(cleanup);

const signedIn = (sub: string) => ({ on: true, org: "org_a", link: "live" as const, me: { sub }, conversations: [] });

function openRules(client: DaemonClient) {
  const store = createAppStore();
  store.dispatch({ type: "chat_state", state: signedIn("usr_a") });
  render(<StrictMode><StoreContext.Provider value={store}><TeamRules client={client} repos={[]} canEdit /></StoreContext.Provider></StrictMode>);
  return store;
}

it("drops rules, the editor and Undo across account changes, including a late Undo response", async () => {
  const rule = (name: string) => ({ name, text: name, scope: { kind: "org" } });
  let finish!: (response: Response) => void;
  const pending = new Promise<Response>((resolve) => { finish = resolve; });
  const client = new DaemonClient({ baseUrl: BASE_URL, token: TOKEN, fetch: async (input, init) => {
    if (init?.method === "PUT") return pending;
    const second = new URL(String(input)).searchParams.get("expected_sub") === "usr_b";
    const rules = second ? [rule("second")] : init?.method === "DELETE" ? [rule("first")] : [rule("first"), rule("removed")];
    return Response.json({ rules, version: 1 });
  } });
  const store = openRules(client);
  fireEvent.click(await screen.findByRole("button", { name: "Remove removed" }));
  const undo = await screen.findByTestId("team-rules-undo");
  fireEvent.click(screen.getByRole("button", { name: "Edit first" }));
  fireEvent.click(undo.querySelector("button")!);
  act(() => store.dispatch({ type: "chat_state", state: signedIn("usr_b") }));
  expect(screen.queryByRole("textbox")).toBeNull();
  expect(screen.queryByTestId("team-rules-undo")).toBeNull();
  await screen.findByRole("button", { name: "Edit second" });
  await act(async () => finish(Response.json({ rules: [rule("first")], version: 2 })));
  expect(screen.getByRole("button", { name: "Edit second" })).toBeTruthy();
  act(() => store.dispatch({ type: "chat_state", state: { on: true, org: "org_a", link: "connecting" } }));
  expect(screen.queryByRole("listitem")).toBeNull();
  expect(screen.queryByRole("button")).toBeNull();
});

it("F-library-rules-8 one open reads the rules once, though Strict Mode replays its effects", async () => {
  let reads = 0;
  const client = new DaemonClient({ baseUrl: BASE_URL, token: TOKEN, fetch: async () => {
    reads++;
    return new Response(JSON.stringify({ rules: [], version: 0 }), { headers: { "content-type": "application/json" } });
  } });
  openRules(client);
  await waitFor(() => expect(screen.getByTestId("team-rules").getAttribute("data-state")).toBe("loaded"));
  expect(reads).toBe(1);
});
