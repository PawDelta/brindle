/* Dev-only render of the Launches the person makes (shots/media-launches-built-shots.mjs): Media's own sidebar beside
   the view, over the demo launches and the app's tokens. ?theme=light|dark  &screen=<one of SCREENS> */

import { createRoot } from "react-dom/client";
import { applyTheme } from "../src/components/ThemeToggle";
import { MediaSidebar } from "../src/media/MediaSidebar";
import { TODAY } from "../src/media/fixtures";
import { LaunchForm } from "../src/media/launch/LaunchForms";
import { blankLaunch, LaunchesView, type LaunchStart } from "../src/media/launch/LaunchesPage";
import { fieldsOf } from "../src/media/launch/made";
import { CHANGE, MADE_LAUNCHES, OFFER, READ_BACK, useFixtureMadeLaunches, WINTER } from "../src/media/launch/madeFixtures";
import { TodayView } from "../src/media/TodayView";
import "../src/styles.css";

const params = new URLSearchParams(location.search);
applyTheme(params.get("theme") === "light" ? "light" : "dark");
const screen = params.get("screen") ?? "list";

const STARTS: Record<string, LaunchStart> = {
  list: {},
  new: { dialog: { kind: "new", initial: fieldsOf(WINTER) } },
  plan: { open: WINTER.id },
  "send-now": { open: WINTER.id, post: "day" },
  edit: { open: WINTER.id, dialog: { kind: "edit" } },
  end: { open: WINTER.id, dialog: { kind: "end" } },
  tell: {},
  "read-back": { tell: READ_BACK },
  change: { tell: CHANGE },
};

function Launches() {
  const fixture = useFixtureMadeLaunches(screen === "tell" ? [] : MADE_LAUNCHES);
  return <LaunchesView launches={fixture.launches} actions={fixture.actions} onSaved={fixture.saved} start={STARTS[screen]} />;
}

function Today() {
  const data = { ...TODAY, launchOffers: [OFFER] };
  return <>
    <TodayView data={data} onLaunchOffer={() => {}} />
    {screen === "offer-setup" && (
      <LaunchForm initial={{ ...blankLaunch(), name: OFFER.name, launchAt: OFFER.launchAt, about: OFFER.about }} onCancel={() => {}} onSubmit={async () => {}} />
    )}
  </>;
}

function Page() {
  const today = screen.startsWith("offer");
  return (
    <div className="flex h-screen bg-canvas text-ink">
      <MediaSidebar view={today ? "today" : "launches"} onView={() => {}} onDev={() => {}} onSettings={() => {}} />
      <main data-media className="flex min-h-0 min-w-0 flex-1">{today ? <Today /> : <Launches />}</main>
    </div>
  );
}

createRoot(document.getElementById("root")!).render(<Page />);
document.fonts.ready.then(() => requestAnimationFrame(() => { document.documentElement.dataset.ready = "1"; }));
