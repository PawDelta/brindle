import { act, cleanup, fireEvent, render, screen, within } from "@testing-library/react";
import { afterEach, expect, it } from "vitest";
import type { DaemonClient } from "../../api/client";
import { FakeDaemon } from "../../test/fakeDaemon";
import { useCalendar } from "../calendar/state";
import { InsightsArea } from "./InsightsArea";

afterEach(cleanup);

function Page({ client }: { client: DaemonClient }) {
  const calendar = useCalendar(client, true);
  return <InsightsArea client={client} calendar={calendar} onWentOut={() => {}} />;
}

async function open(daemon: FakeDaemon) {
  daemon.mediaOn = true;
  render(<Page client={daemon.client()} />);
  await act(async () => {});
}

it("draws the engine's cards", async () => {
  const daemon = new FakeDaemon();
  await open(daemon);

  for (const region of ["How you’re doing", "Your best time", "LinkedIn", "Ideas from Encore that became posts", "Also worth knowing"]) {
    expect(screen.getByRole("region", { name: region })).toBeTruthy();
  }
  // Bluesky reports no views: its card reads likes
  expect(screen.getByRole("region", { name: "Bluesky" }).textContent).toContain("34 likes");
  expect(document.querySelectorAll("[data-idea]")).toHaveLength(daemon.mediaInsights.ideas.length);
});

const pictureSlot = () => document.querySelector('[data-wants="image"]');
const secondPost = () => screen.queryByRole("textbox", { name: "Post 2 of the thread" });
const reel = () => document.querySelector('[data-format="reel"]');

/* The sample's best posts have no video: Instagram's is one. */
function withInstagramVideo(daemon: FakeDaemon) {
  const [linkedin] = daemon.mediaInsights.networks;
  daemon.mediaInsights.networks.push({ ...linkedin, platform: "instagram", best: { ...linkedin.best!, id: "reel", platform: "instagram", format: "video" } });
}

it("Post more like this for a network with no account leaves the draft aimed nowhere", async () => {
  const daemon = new FakeDaemon();
  daemon.mediaSetup.accounts = [{ id: "x-1", platform: "x", handle: "@fernhill" }];
  await open(daemon);

  await act(async () => { fireEvent.click(within(screen.getByRole("region", { name: "LinkedIn" })).getByRole("button", { name: "Post more like this" })); });

  expect(daemon.mediaCalendarWrites[0].input.slots).toEqual([]);
});

it.each([
  { network: "LinkedIn", platform: "linkedin", answer: "Twelve kilos at a time.", wants: "image", room: pictureSlot },
  // Media gives no answer: the draft holds the topic, and still opens in the best post's shape
  { network: "LinkedIn", platform: "linkedin", answer: null, wants: "image", room: pictureSlot },
  { network: "X", platform: "x", answer: null, wants: "thread", room: secondPost },
  { network: "Instagram", platform: "instagram", answer: null, wants: "video", room: reel, prepare: withInstagramVideo },
])("Post more like this opens a $network draft with room for its $wants (answer: $answer)", async ({ network, platform, answer, wants, room, prepare }) => {
  const daemon = new FakeDaemon();
  prepare?.(daemon);
  daemon.mediaAsk = () => {
    if (answer === null) throw new Error("no writer");
    return answer;
  };
  await open(daemon);
  const best = daemon.mediaInsights.networks.find((n) => n.platform === platform)!.best!;

  await act(async () => { fireEvent.click(within(screen.getByRole("region", { name: network })).getByRole("button", { name: "Post more like this" })); });

  const words = screen.getByRole("textbox", { name: /^Post text for/ }) as HTMLTextAreaElement;
  expect(words.value).toBe(answer ?? best.title);
  expect(room()).toBeTruthy();
  const [written] = daemon.mediaCalendarWrites;
  expect([written.input.status, written.input.wants]).toEqual(["draft", wants]);
  const accounts = (await daemon.client().mediaAccounts()).accounts;
  expect(written.input.slots.map((slot) => accounts.find((a) => a.id === slot.accountId)?.platform)).toEqual([platform]);

  // the next save from the editor keeps the shape
  fireEvent.change(words, { target: { value: "Changed." } });
  await act(async () => { fireEvent.blur(words); });
  expect(daemon.mediaCalendarWrites.at(-1)!.input).toMatchObject({ text: "Changed.", wants });
});
