import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, expect, it } from "vitest";
import { DaemonError } from "../../api/errors";
import { FakeDaemon } from "../../test/fakeDaemon";
import { MEDIA_KEY, syncMediaStore } from "../enabled";
import { MediaSetting } from "../MediaSetting";

afterEach(() => {
  cleanup();
  localStorage.removeItem(MEDIA_KEY);
});

it("explains what is shared and saves the team's choice in Media settings", async () => {
  const daemon = new FakeDaemon();
  daemon.mediaOn = true;
  localStorage.setItem(MEDIA_KEY, "1");
  const client = daemon.client();
  const view = render(<MediaSetting client={client} active />);
  const sharing = screen.getByRole("switch", { name: "Help improve suggestions" });
  await waitFor(() => expect(sharing).toHaveProperty("disabled", false));

  const disclosure = screen.getByRole("button", { name: "What's shared" });
  expect(screen.queryByRole("list", { name: "What's shared" })).toBeNull();
  fireEvent.click(disclosure);
  const list = screen.getByRole("list", { name: "What's shared" });
  expect(within(list).getAllByRole("listitem")).toHaveLength(3);

  fireEvent.click(sharing);
  await waitFor(() => expect(sharing.getAttribute("aria-checked")).toBe("true"));
  view.unmount();
  render(<MediaSetting client={client} active />);
  const reopened = screen.getByRole("switch", { name: "Help improve suggestions" });
  await waitFor(() => expect(reopened.getAttribute("aria-checked")).toBe("true"));
  fireEvent.click(reopened);
  await waitFor(() => expect(reopened.getAttribute("aria-checked")).toBe("false"));
  expect((await client.mediaSettings()).share_anonymous_results).toBe(false);
});

it("shows nothing of Media in Settings until the engine offers it to this person", async () => {
  const daemon = new FakeDaemon();
  const client = daemon.client();
  const answer = client.mediaServerSession.bind(client);
  client.mediaServerSession = async () => { throw new DaemonError("forbidden", "Not offered", 403); };
  await syncMediaStore(client);
  render(<MediaSetting client={client} active />);
  expect(screen.queryByRole("switch", { name: "Encore" })).toBeNull();

  client.mediaServerSession = answer;
  await act(() => syncMediaStore(client));
  expect(screen.getByRole("switch", { name: "Encore" }).getAttribute("aria-checked")).toBe("false");
});
