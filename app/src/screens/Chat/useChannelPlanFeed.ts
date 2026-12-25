import { useContext, useEffect, useMemo, useState, useSyncExternalStore } from "react";
import type { DaemonClient } from "../../api/client";
import { DaemonError } from "../../api/errors";
import { useLibraryChanges, useLibraryPlanChanges } from "../../store/libraryReader";
import { StoreContext } from "../../store/useStore";
import type { LibraryChat } from "../Library/useLibraryChat";

export type ChannelPlanFeedClient = Pick<DaemonClient, "chatMembers" | "chatChannelPlans">;

export interface ChannelPlanFeed {
  teamIds: ReadonlySet<string>;
  openableIds: ReadonlySet<string>;
  titles: ReadonlyMap<string, string>;
  denied: boolean;
}

const empty: ChannelPlanFeed = { teamIds: new Set(), openableIds: new Set(), titles: new Map(), denied: false };
const denied: ChannelPlanFeed = { ...empty, denied: true };
const noSubscribe = () => () => undefined;

/* The channel's team shares, links outside the loaded conversation, and titles
   its members may see. Openable plans are read through the Library. */
export function useChannelPlanFeed(client: Partial<ChannelPlanFeedClient> | null | undefined,
  conv: string | null | undefined, chat: LibraryChat | null): ChannelPlanFeed {
  const store = useContext(StoreContext);
  const row = useSyncExternalStore(store?.subscribe ?? noSubscribe, () => conv ? store?.getState().chat.convs[conv] : undefined);
  const fresh = !!conv && !!chat?.fresh(conv);
  const membership = conv && chat?.membership(conv);
  const { org, sub, gen } = chat?.account ?? {};
  const scope = useMemo(() => ({ client, store, conv, org, sub, gen, membership, fresh }),
    [client, store, conv, org, sub, gen, membership, fresh]);
  const changes = useLibraryChanges();
  const planChanges = useLibraryPlanChanges(fresh);
  const [read, setRead] = useState<{ scope: typeof scope; feed: ChannelPlanFeed }>();

  useEffect(() => {
    const { client, conv, fresh } = scope;
    if (!fresh || !conv || !chat || !client?.chatMembers || !client.chatChannelPlans) return;
    let live = true;
    const current = () => live && chat.fresh(conv);
    void Promise.all([client.chatMembers(conv, chat.account), client.chatChannelPlans(conv, chat.account)]).then(
      ([roster, { plans }]) => {
        if (!current()) return;
        const openableIds = new Set<string>();
        const titles = new Map<string, string>();
        for (const plan of plans ?? []) {
          if (plan.can_open === true) openableIds.add(plan.id);
          if (plan.can_open === false) titles.set(plan.id, plan.title);
        }
        setRead({ scope, feed: { teamIds: new Set(roster.teams?.map((team) => team.id)), openableIds, titles, denied: false } });
      },
      (error: unknown) => {
        if (current() && error instanceof DaemonError &&
          ([401, 403].includes(error.status) || error.code === "account_changed" ||
            (error.status === 404 && error.code === "not_found"))) setRead({ scope, feed: denied });
      },
    );
    return () => { live = false; };
  }, [scope, chat, row?.head, row?.version, changes, planChanges]);

  if (conv && !fresh) return denied;
  return read?.scope === scope ? read.feed : empty;
}
