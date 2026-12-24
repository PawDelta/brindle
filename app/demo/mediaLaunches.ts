import { fromInput, type TellReply } from "../src/media/launch/made";
import { MADE_LAUNCHES, OFFER } from "../src/media/launch/madeFixtures";
import type { FakeDaemon } from "../src/test/fakeDaemon";

const FEBRUARY_BLEND: Omit<Extract<TellReply, { kind: "new" }>, "sentence"> = {
  kind: "new",
  launch: {
    name: "February Blend",
    launchAt: fromInput("2027-02-06T09:00"),
    dateLabel: "Saturday 6 February",
    about: "",
    pageUrl: "https://fernhill.coffee/february-blend",
    hold: "page",
    holdUntil: null,
    networks: ["x", "bluesky", "linkedin", "email"],
  },
};

export function seedDemoLaunches(daemon: FakeDaemon, showOffer = true): void {
  daemon.mediaLaunches = structuredClone(MADE_LAUNCHES);
  daemon.mediaTell = (sentence) => ({ ...structuredClone(FEBRUARY_BLEND), sentence });
  if (showOffer) daemon.mediaToday = { ...daemon.mediaToday, launchOffers: [structuredClone(OFFER)] };
}
