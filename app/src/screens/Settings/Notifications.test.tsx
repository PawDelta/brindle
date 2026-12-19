import { act, cleanup, fireEvent, render } from "@testing-library/react";
import { afterEach, describe, expect, it } from "vitest";
import type { ChatMeDTO } from "../../store/chat";
import { createAppStore } from "../../store/store";
import { FakeDaemon } from "../../test/fakeDaemon";
import { inTestStore } from "../../test/harness";
import { Notifications } from "./Notifications";

afterEach(cleanup);

describe("stale_notifications", () => {
  const original: ChatMeDTO = { sub: "u_me", notify: "all", told_notify: "always" };

  async function saveAcrossRefresh(current: ChatMeDTO) {
    const store = createAppStore();
    const refresh = (me: ChatMeDTO) => store.dispatch({ type: "chat_state", state: { on: true, org: "o_team", me } });
    refresh(original);
    const client = new FakeDaemon().client();
    let finish!: (me: ChatMeDTO) => void;
    client.chatMe = () => new Promise<ChatMeDTO>((resolve) => { finish = resolve; });
    const { container } = render(inTestStore(<Notifications client={client} />, store));
    fireEvent.click(container.querySelector('input[value="mentions"]')!);
    act(() => refresh(current));
    await act(async () => finish({ ...original, notify: "mentions" }));
    return store.getState().chat.me;
  }

  it("discards a save after a direct account switch", async () => {
    const other: ChatMeDTO = { sub: "u_other", notify: "nothing" };
    expect(await saveAcrossRefresh(other)).toEqual(other);
  });

  it("applies the saved level without reverting a concurrent preference update", async () => {
    const current: ChatMeDTO = { ...original, told_notify: "asked" };
    expect(await saveAcrossRefresh(current)).toEqual({ ...current, notify: "mentions" });
  });

  it("keeps a newer level received while the save was pending", async () => {
    const current: ChatMeDTO = { ...original, notify: "nothing" };
    expect(await saveAcrossRefresh(current)).toEqual(current);
  });
});
