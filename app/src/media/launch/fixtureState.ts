import { useState } from "react";
import { launchAt } from "./fixtures";
import { checkedAt, releaseLaunch, type Answer, type ChangeDecision, type LaunchData, type SendOutcome } from "./model";

/* State for the shot harness and offline demo. */
export function useFixtureLaunch(clock: () => number = Date.now) {
  const [launch, setLaunch] = useState<LaunchData>(() => launchAt(clock()));
  return {
    data: launch,
    clock,
    /* The person says the release is out. */
    onRelease: () => setLaunch(releaseLaunch),
    /* Look at the release again now: the check time and the deadline follow the clock. */
    onCheck: () => {
      const at = clock();
      setLaunch((l) => ({ ...l, release: { ...l.release, ...checkedAt(at) } }));
    },
  };
}

export function useFixtureResults() {
  const [outcomes, setOutcomes] = useState<Record<string, SendOutcome>>({});
  const [decision, setDecision] = useState<ChangeDecision | null>(null);
  const [read, setRead] = useState(false);
  return {
    outcomes,
    decision,
    read,
    /* A link makes the send sent; "it isn't there" sends it again, so it is held; unsure changes nothing. */
    onRecord: (id: string, answer: Answer, link: string) => {
      if (answer === "page") setOutcomes((o) => ({ ...o, [id]: { state: "sent", url: link } }));
      if (answer === "missing") setOutcomes((o) => ({ ...o, [id]: { state: "held" } }));
    },
    onDecide: setDecision,
    onMarkRead: () => setRead(true),
  };
}
