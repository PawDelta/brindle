import { act, cleanup, renderHook, waitFor } from "@testing-library/react";
import { afterEach, expect, it } from "vitest";
import { DaemonClient } from "../../api/client";
import { BASE_URL, FakeDaemon, TOKEN } from "../../test/fakeDaemon";
import { REPO } from "../../test/fixtures";
import { connectDaemon, inTestContext } from "../../test/harness";
import { useRepoChannels } from "./useRepoChannels";

afterEach(cleanup);

const address = "github.com/team/proj";
const company = { conv: "c_all", type: "channel", name: "everyone", company: true, links: [{ address }] };

/* What REPO's link reads as; `answer` stands in for the daemon's list of addresses. */
function link(answer?: () => Response) {
  const state = { on: true, org: "team", me: { sub: "me" }, conversations: [company] };
  const daemon = new FakeDaemon({ repos: [{ repo_root: REPO, name: "proj" }],
    chat: { state, addresses: { [REPO]: address }, messages: {}, threads: {}, pending: [], members: {}, people: [] } });
  let answered = 0;
  const client = new DaemonClient({ baseUrl: BASE_URL, token: TOKEN, fetch: async (input, init) => {
    if (!String(input).includes("/chat/repos")) return daemon.fetch(input, init);
    const got = answer?.() ?? await daemon.fetch(input, init);
    answered++;
    return got;
  } });
  const { store } = connectDaemon(daemon, client);
  const { result } = renderHook(() => useRepoChannels(client, [REPO]).linkOf(REPO), { wrapper: ({ children }) => <>{inTestContext(children, { client, store })}</> });
  return { state, store, result, answered: () => answered };
}

it.each([
  ["read", undefined, "none"],
  ["refused", () => new Response("{}", { status: 500 }), null],
  ["this one unread", () => Response.json({ repos: [] }), null],
] as const)("says a repository has no channel only once its address is known, the company channel aside (addresses: %s)", async (_case, answer, says) => {
  const { state, store, result, answered } = link(answer);
  await act(async () => store.dispatch({ type: "chat_state", state }));
  await waitFor(() => expect(answered()).toBeGreaterThan(0));
  await waitFor(() => expect(result.current).toBe(says));
  if (says === null) return;
  act(() => store.dispatch({ type: "chat_state", state: { ...state, conversations: [company, { conv: "c_s", type: "channel", name: "search", links: [{ address }] }] } }));
  expect(result.current).toBe("linked");
});

it("library_actor says nothing of a checkout until the app matches the daemon's account", async () => {
  const { state, store, result, answered } = link();
  await act(async () => store.dispatch({ type: "chat_state", state: { ...state, me: { sub: "old" } } }));
  await waitFor(() => expect(answered()).toBe(1));
  expect(result.current).toBeNull();
  await act(async () => store.dispatch({ type: "chat_state", state }));
  await waitFor(() => expect(result.current).toBe("none"));
});
