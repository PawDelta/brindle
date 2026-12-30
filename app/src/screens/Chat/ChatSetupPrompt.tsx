import { button } from "../../components/ui";
import type { Route } from "../../routes";
import { useAppState } from "../../store/useStore";

export function ChatSetupPrompt({ navigate }: { navigate(route: Route): void }) {
  const role = useAppState(({ account, chat }) =>
    account?.signed_in && account.org_id === chat.org ? account.role : undefined);
  const admin = role === "admin" || role === "owner";

  return <div className="space-y-3 text-sm text-ink-2" data-state="chat-off">
    <p role="status">Team chat is off for your organization. {admin
      ? "You can turn it on in Organization settings."
      : role ? "Ask an organization admin to turn it on." : "An organization admin can turn it on."}</p>
    {admin && <button type="button" className={button} onClick={() => navigate({ screen: "settings", tab: "organization" })}>
      Open Organization settings
    </button>}
  </div>;
}
