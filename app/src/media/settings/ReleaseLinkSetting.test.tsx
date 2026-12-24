import { fireEvent, render, screen } from "@testing-library/react";
import { expect, it } from "vitest";
import { FakeDaemon } from "../../test/fakeDaemon";
import type { MediaReleaseLink } from "../../api/client";
import { ReleaseLinkSetting } from "./ReleaseLinkSetting";

it("asks for a repo before showing the link as connected", async () => {
  const client = new FakeDaemon().client();
  const link: MediaReleaseLink = {
    available: true, connected: true, baseUrl: "https://media.example.org",
    repos: [], failure: null, failureKind: null, keychainFailed: false,
  };
  client.mediaReleaseLink = async () => link;
  client.setMediaReleaseRepos = async (repos) => ({ ...link, repos });
  render(<ReleaseLinkSetting client={client} />);

  await screen.findByText("Add a repo to start sending");
  expect(screen.queryByText("Connected")).toBeNull();
  fireEvent.change(screen.getByLabelText("Repos to send"), { target: { value: "team/public" } });
  fireEvent.click(screen.getByRole("button", { name: "Add repo" }));
  await screen.findByText("Connected");
  expect(screen.getByRole("button", { name: "Remove team/public" })).toBeDefined();
});
