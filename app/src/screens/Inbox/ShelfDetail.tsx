import { useLayoutEffect, useRef, useState } from "react";
import type { Plan, PlanReviewerChoice } from "../../api/client";
import { useDaemon } from "../../api/context";
import type { InboxItemDTO, PersonDTO, SharePersonDTO, WaitingApprovalDTO } from "../../api/schema";
import { useAppState, useStore } from "../../store/useStore";
import type { QueueContext } from "./InboxQueue";
import { ItemLinks } from "./ItemLinks";

export type ShelfItem = InboxItemDTO & { waiting_approval: WaitingApprovalDTO };

export interface ShelfDetailProps {
  item: ShelfItem;
  items?: readonly ShelfItem[];
  mode?: "details" | "follow-up";
  onClose?(): void;
  ctx: Pick<QueueContext, "goTo" | "repo" | "sessionTitle" | "onNavigate" | "openUrl"> & Partial<Pick<QueueContext, "sessionRoot">>;
}

function peopleKey(subs: string[]): string {
  return JSON.stringify(subs.sort());
}

const nameOf = (person: PersonDTO) => person.name?.trim() || "A teammate";
const roster = (plan: Plan) => (plan.gate?.reviewers ?? []).flatMap((row) => row.sub ? [{ ...row, sub: row.sub }] : []);
const reviewerKey = (reviewers: PlanReviewerChoice[]) => peopleKey(reviewers.map(({ sub, required }) => JSON.stringify([sub, required])));

interface ApproverPicker {
  plan: Plan;
  people: SharePersonDTO[];
  waiting: PersonDTO[];
}

export function ShelfDetail(props: ShelfDetailProps) {
  const approval = props.item.waiting_approval;
  const accountGeneration = useAppState((state) => state.chatAccount.generation);
  if (approval.needs === "revision") return (
    <div className="mb-2 ml-10 grid gap-2 p-3">
      <ItemLinks item={props.item} ctx={props.ctx} />
      {approval.requested && <dl className="grid gap-1 text-xs text-ink-2">
        <div className="flex gap-2"><dt className="font-medium">You asked</dt><dd>{approval.requested}</dd></div>
      </dl>}
    </div>
  );
  return <OpenShelfDetail key={JSON.stringify([approval.plan, approval.version, accountGeneration])} {...props} />;
}

function OpenShelfDetail({ item, ctx }: ShelfDetailProps) {
  const client = useDaemon();
  const store = useStore();
  const approval = item.waiting_approval;
  const { version, waiting_on, approved_by } = approval;
  const id = String(approval.plan);
  const observed = JSON.stringify([peopleKey(waiting_on.map(({ sub }) => sub)), peopleKey(approved_by.map(({ sub }) => sub))]);
  const current = useRef<{ observed: string; client: typeof client } | null>(null);
  useLayoutEffect(() => {
    current.current = { observed, client };
    return () => { current.current = null; };
  }, [observed, client]);
  const running = useRef(false);
  const [busy, setBusy] = useState(false);
  const [picker, setPicker] = useState<ApproverPicker>();
  const [replacing, setReplacing] = useState("");
  const [notice, setNotice] = useState<{ text: string; failed: boolean }>();
  const [confirmed, setConfirmed] = useState<string>();

  const eligible = (plan: Plan, people: SharePersonDTO[], viewer: string | undefined) => {
    const named = new Set([viewer, ...roster(plan).map(({ sub }) => sub), ...approved_by.map(({ sub }) => sub)]);
    return people.filter((person) => person.id && person.on_plan_role !== "author" && !named.has(person.id));
  };

  async function act(action: "choose" | "replace" | "withdraw", replacement?: string) {
    if (running.current || confirmed === observed) return;
    running.current = true;
    setBusy(true);
    setNotice(undefined);
    const { account, chatAccount } = store.getState();
    const viewer = account?.signed_in ? account.subject : undefined;
    const active = () => {
      const now = store.getState();
      return current.current?.client === client && now.chatAccount.generation === chatAccount.generation
        && now.account?.subject === account?.subject;
    };
    try {
      if (action !== "withdraw" && !viewer) throw new Error("Sign in to change the approver.");
      // Pull the Library's current review before comparing it to the request on screen.
      // The replacement list preserves the other reviewers and their required flags.
      const people = action === "withdraw" ? [] : (await client.planPeople(id, { include_unshared: "true" })).people;
      if (!active()) return;
      const plan = await client.syncPlan(id);
      if (!active()) return;
      if (plan.id !== id || plan.version?.version !== version) {
        throw new Error("This approval request is no longer current.");
      }
      const reviewers = roster(plan);
      const waiting = reviewers.filter((row) => row.required && row.status === "waiting" && !row.you);
      if (plan.team_ended || plan.can_edit === false || plan.gate?.unconfirmed || plan.gate?.state === "refused") {
        throw new Error("This approval request can't be changed under the current sharing settings.");
      }
      const shownWaiting = picker?.waiting ?? waiting_on;
      const answered = reviewers.find((row) => row.status !== "waiting" && shownWaiting.some(({ sub }) => sub === row.sub));
      if (answered || plan.gate?.state === "ready" || plan.gate?.state === "changes_requested") {
        const person = shownWaiting.find(({ sub }) => sub === answered?.sub);
        throw new Error(person ? `${nameOf(person)} has already answered.` : "The approval request has already been answered.");
      }
      if (plan.state !== "open" || plan.gate?.state !== "waiting" || (action === "withdraw" && plan.phase !== "asking")) {
        throw new Error("This approval request is no longer current.");
      }
      const alreadySigned = new Set(approved_by.map(({ sub }) => sub));
      if (current.current?.observed !== observed || peopleKey(waiting.map(({ sub }) => sub)) !== peopleKey(shownWaiting.map(({ sub }) => sub))
        || reviewers.some((row) => !row.you && (row.status === "signed_off") !== alreadySigned.has(row.sub))
        || (picker && (plan.rev !== picker.plan.rev || reviewerKey(reviewers) !== reviewerKey(roster(picker.plan))))) {
        throw new Error("The reviewer list or its approvals changed. Check the current request before trying again.");
      }

      if (action === "choose") {
        setPicker({ plan, people: eligible(plan, people, viewer), waiting: waiting_on });
        setReplacing(waiting_on[0]?.sub ?? "");
        return;
      }
      if (action === "replace") {
        const replaced = waiting.find(({ sub }) => sub === replacing);
        if (!picker || !replacement || !replaced
          || !eligible(plan, people, viewer).some(({ id }) => id === replacement)) {
          throw new Error("That person is no longer available for this approval request.");
        }
        const expectedReviewers = reviewers.map(({ sub, required }) => ({ sub, required }));
        const requested = reviewers.map(({ sub, required }) => ({ sub: sub === replacing ? replacement : sub, required }));
        const changed = await client.setPlanReviewers(id, requested, { expectedVersion: version, expectedReviewers });
        const after = roster(changed);
        if (changed.id !== id || changed.version?.version !== version || changed.gate?.unconfirmed || changed.gate?.state === "refused"
          || after.some(({ sub }) => sub === replacing)
          || !after.some(({ sub, required }) => sub === replacement && required === replaced.required)) {
          throw new Error("The Library didn't confirm the reviewer change.");
        }
        if (active()) setNotice({ text: "Approver changed.", failed: false });
      } else {
        const result = await client.withdrawPlanAsk(id, version);
        if (result.plan_id !== id || result.version !== version || result.phase !== "draft" || !result.changed) {
          throw new Error("The Library didn't confirm the withdrawal.");
        }
        if (active()) setNotice({ text: "Withdrawn. The plan is a draft again.", failed: false });
      }
      if (active()) {
        setConfirmed(observed);
        setPicker(undefined);
      }
    } catch (error) {
      if (active()) {
        setPicker(undefined);
        setNotice({ text: error instanceof Error ? error.message : "Couldn't update the approval request.", failed: true });
      }
    } finally {
      running.current = false;
      if (current.current !== null) setBusy(false);
    }
  }

  return (
    <div className="mb-2 ml-10 grid gap-2 p-3" aria-busy={busy || undefined}>
      <ItemLinks item={item} ctx={ctx} />
      <dl className="grid gap-2 text-[13.5px] text-ink-2 [&>div]:grid [&>div]:grid-cols-[minmax(72px,128px)_1fr] [&_dt]:text-ink-3">
        <div className="flex gap-2"><dt className="font-medium">Holding up</dt><dd>{approval.holding_up || "The next step on this plan"}</dd></div>
        <div className="flex gap-2"><dt className="font-medium">Approvals</dt><dd>
          {[...approved_by.map((person) => `${nameOf(person)} approved`), ...waiting_on.map((person) => `${nameOf(person)} hasn’t answered`)].join(", ")}
        </dd></div>
      </dl>
      {notice && <p className={`text-xs ${notice.failed ? "text-fail" : "text-pass"}`} role={notice.failed ? "alert" : "status"}>{notice.text}</p>}
      {waiting_on.length > 0 && confirmed !== observed && (picker ? (
        <div className="grid gap-2 text-xs">
          {waiting_on.length > 1 && <label className="flex items-center gap-2">Replace
            <select value={replacing} disabled={busy} onChange={(event) => setReplacing(event.currentTarget.value)}>
              {waiting_on.map((person) => <option key={person.sub} value={person.sub}>{nameOf(person)}</option>)}
            </select>
          </label>}
          <p className="font-medium">Who should approve it instead?</p>
          {picker.people.length === 0 && <p className="text-ink-2">No other reviewers are available.</p>}
          <div className="iq-acts">
            {picker.people.map((person) => <button key={person.id} type="button" className="btn btn-secondary text-xs" disabled={busy}
              onClick={() => void act("replace", person.id)}>{person.display_name || person.email}</button>)}
            <button type="button" className="btn btn-quiet text-xs" disabled={busy} onClick={() => setPicker(undefined)}>Cancel</button>
          </div>
        </div>
      ) : (
        <div className="iq-acts">
          <button type="button" className="btn btn-secondary text-xs" disabled={busy} onClick={() => void act("choose")}>Change approver</button>
          <button type="button" className="btn btn-quiet text-xs" disabled={busy} onClick={() => void act("withdraw")}>Withdraw</button>
        </div>
      ))}
    </div>
  );
}
