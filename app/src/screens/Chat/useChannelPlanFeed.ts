import { useEffect, useState } from "react";
import type { DaemonClient } from "../../api/client";
import { DaemonError } from "../../api/errors";
import { shared } from "../../api/libraryReads";
import type { ChatConvDTO } from "../../store/chat";
import { useLibraryChanges, useLibraryPlanChanges } from "../../store/libraryReader";
import type { LibraryChat } from "../Library/useLibraryChat";

export type ChannelPlanClient = Partial<Pick<DaemonClient, "chatMembers" | "chatChannelPlans">>;

const NO_TEAMS: ReadonlySet<string> = new Set();
type Feed = { teamIds: ReadonlySet<string>; titleOnly: ReadonlyMap<string, string> };

export function useChannelPlanFeed(client: ChannelPlanClient, chat: LibraryChat | null, channel?: ChatConvDTO) {
  const { conv, head, version } = channel ?? {};
  const fresh = !!(conv && chat?.fresh(conv));
  const changes = useLibraryChanges();
  const planChanges = useLibraryPlanChanges(fresh);
  const scope = fresh && chat && conv ? JSON.stringify([chat.account, conv, chat.membership(conv)]) : null;
  const [read, setRead] = useState<{ client: ChannelPlanClient; scope: string; feed: Feed | null }>();

  useEffect(() => {
    if (!scope || !conv || !chat || !client.chatMembers || !client.chatChannelPlans) return;
    let live = true;
    const current = () => live && chat.fresh(conv);
    const key = JSON.stringify(["channel-plans", scope, head, version, changes, planChanges]);
    void shared(client, key, () => Promise.all([client.chatMembers!(conv, chat.account), client.chatChannelPlans!(conv, chat.account)]))
      .then(([roster, { plans }]) => {
        if (!current()) return;
        const titleOnly = new Map<string, string>();
        for (const plan of plans) if (!plan.can_open) titleOnly.set(plan.id, plan.title);
        setRead({ client, scope, feed: { teamIds: new Set(roster.teams?.map((team) => team.id)), titleOnly } });
      }, (error: unknown) => {
        if (current() && error instanceof DaemonError &&
          ([401, 403].includes(error.status) || error.code === "account_changed" ||
            (error.status === 404 && error.code === "not_found"))) setRead({ client, scope, feed: null });
      });
    return () => { live = false; };
  }, [client, chat, scope, conv, head, version, changes, planChanges]);

  const feed = read?.scope === scope && read.client === client ? read.feed : undefined;
  return { active: fresh && feed !== null, teamIds: feed?.teamIds ?? NO_TEAMS, titleOnly: feed?.titleOnly };
}
