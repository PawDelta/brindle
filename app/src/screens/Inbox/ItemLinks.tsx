import type { InboxItemDTO } from "../../api/schema";
import { BranchIcon, FileIcon, TerminalIcon } from "../../components/icons";
import type { QueueContext } from "./InboxQueue";
import { isPlan, opensVisual, PLAN_CARD_KINDS } from "./items";

export interface ItemLinksProps {
  item: InboxItemDTO;
  ctx: Pick<QueueContext, "goTo" | "repo" | "sessionTitle" | "onNavigate" | "openUrl"> & Partial<Pick<QueueContext, "review" | "sessionRoot">>;
  showDocument?: boolean;
  primary?: boolean;
  /* The row spans several sessions: each link names its own. */
  named?: boolean;
  onOpenDocument?(): void;
}

/** Context links at the start of an open row, using the screen's navigation. */
export function ItemLinks({ item, ctx, showDocument = true, primary, named, onOpenDocument }: ItemLinksProps) {
  const links: { target: string; label: string; open(): void; testId?: string }[] = [];
  const navigate = ctx.onNavigate;
  const openUrl = ctx.openUrl;
  const go = item.root_id || item.agent_id ? ctx.goTo(item) : undefined;
  const root = ctx.sessionRoot ? ctx.sessionRoot(item) : item.root_id;
  const localPlan = item.visual_id && (isPlan(item) || PLAN_CARD_KINDS.includes(item.kind));

  if (go && localPlan && !item.section) {
    links.push({ target: "plan", label: "Open plan", open: go });
  } else if (showDocument && navigate && item.doc != null && item.doc !== "") {
    const doc = item.doc;
    const section = item.section || undefined;
    links.push({
      target: "document",
      label: section ? `${section}, in the plan` : item.kind === "doc" ? "Open document" : item.detail ? `${item.detail} plan` : "Open plan",
      testId: "row-go",
      open: onOpenDocument ?? (() => navigate(section || item.kind === "doc" || item.kind === "signed_off" || item.kind === "changes_requested"
        ? { screen: "knowledge", view: "docs", doc, section }
        : { screen: "shared-design", doc: String(doc), title: item.detail ?? undefined, sessionRoot: root ?? undefined })),
    });
  }

  if (openUrl && isPullRequest(item.url)) {
    const url = item.url;
    links.push({ target: "pr", label: "PR on GitHub", open: () => { void openUrl(url); } });
  }

  const repo = go && root && navigate && (item.file_count ?? 0) > 0 ? ctx.repo(item) : null;
  if (repo && root && navigate) {
    links.push({ target: "changes", label: "Session changes", open: () => navigate({ screen: "session", root, repo, sheet: { kind: "changes" } }) });
  }

  if (go) {
    const open = opensVisual(item) ? ctx.goTo({ ...item, visual_id: null }) : go;
    // The row's second line already names a single session.
    if (open) links.push({ target: "session", label: (named && ctx.sessionTitle(item)) || "Open the session", testId: opensVisual(item) ? undefined : "open-session", open });
  }

  return links.length > 0 && (
    <div className="iq-links" role="group" aria-label="Item context">
      {links.filter(({ target }, index) => index < 2 || target === "session").map(({ target, label, open, testId }) => <ItemActionLink key={target} label={label} onOpen={open} testId={testId}
        primary={primary && (target === "plan" || target === "document")}
        icon={target === "session" ? TerminalIcon : target === "pr" || target === "changes" ? BranchIcon : FileIcon} />)}
    </div>
  );
}

function isPullRequest(url: InboxItemDTO["url"]): url is string {
  return !!url && /^https:\/\/github\.com\/[^/?#]+\/[^/?#]+\/pull\/\d+(?:[/?#]|$)/i.test(url);
}

/** Context links already shown alongside the row's actions. */
export function ItemActionLink({ label, onOpen, testId, primary, icon: Icon = FileIcon }: {
  label: string; onOpen(): void; testId?: string; primary?: boolean; icon?: typeof FileIcon;
}) {
  return <button type="button" className="iq-link" data-testid={testId} data-primary={primary || undefined} onClick={onOpen}><Icon size={14} /><span>{label}</span></button>;
}
