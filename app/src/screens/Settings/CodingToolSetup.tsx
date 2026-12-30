/* The setup of a declarative coding CLI (GET and PATCH /coding-tools), in its
   row under Coding tools: the sign-in type, and, for a tool that asks for it,
   whether brindle may trust its own worker folders. Saved as soon as picked. */

import { useCallback, useEffect, useId, useState } from "react";
import { DaemonError, type CodingToolChange, type CodingToolDTO, type DaemonClient } from "../../api/client";
import { plain } from "../../api/wording";
import { Toggle } from "../../components/Toggle";
import { field, notice } from "../../components/ui";

const AUTH_NAME: Record<string, string> = { api_key: "API key", cloud: "Your cloud", local: "Local model", individual_pat: "Personal token", login: "Account sign-in" };
export const authName = (auth: string) => AUTH_NAME[auth] ?? auth;
/* The row's one line: "API key, your cloud or local model". */
export const authChoices = (auths: string[]) => {
  const names = auths.map((a, i) => (i && a !== "api_key" ? authName(a).toLowerCase() : authName(a)));
  return names.length > 1 ? `${names.slice(0, -1).join(", ")} or ${names[names.length - 1]}` : (names[0] ?? "");
};

/* The person has made the choices a launch needs: a sign-in type, and the trust where the
   tool asks. Not that it can launch: the credential itself is only checked at launch. */
export const toolChosen = (tool: CodingToolDTO) => !!tool.auth && (!tool.worktree_consent || tool.trust_worktree);

const words = (e: unknown) => plain(e instanceof Error ? e.message : String(e));

export function useCodingTools(client: DaemonClient) {
  const [tools, setTools] = useState<CodingToolDTO[]>([]);
  const [error, setError] = useState<string | null>(null);
  const [attempt, setAttempt] = useState(0);
  const reload = useCallback(() => {
    setError(null);
    setAttempt((n) => n + 1);
  }, []);
  useEffect(() => {
    let live = true;
    client.codingTools().then(
      (got) => live && setTools(got.tools),
      // An engine older than the route has no setup to offer.
      (e: unknown) => live && !(e instanceof DaemonError && e.status === 404) && setError(words(e)),
    );
    return () => {
      live = false;
    };
  }, [client, attempt]);
  const save = useCallback(
    async (name: string, change: CodingToolChange) => {
      const saved = await client.patchCodingTool(name, change);
      setTools((all) => all.map((t) => (t.name === saved.name ? saved : t)));
    },
    [client],
  );
  return { tools, error, reload, save };
}

export function CodingToolSetup({ tool, onSave }: { tool: CodingToolDTO; onSave(change: CodingToolChange): Promise<void> }) {
  const id = useId();
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const save = async (change: CodingToolChange) => {
    setSaving(true);
    setError(null);
    try {
      await onSave(change);
    } catch (e) {
      setError(words(e));
    } finally {
      setSaving(false);
    }
  };
  return (
    <div className="flex w-full flex-col items-start gap-2" data-testid={`coding-setup-${tool.name}`}>
      <label className="flex items-center gap-s1 text-xs text-ink-2">
        Sign-in type
        <select className={field} value={tool.auth ?? ""} disabled={saving} onChange={(e) => void save({ auth: e.target.value })}>
          <option value="" disabled>
            Not set up
          </option>
          {tool.allowed_auth.map((auth) => (
            <option key={auth} value={auth}>
              {authName(auth)}
            </option>
          ))}
        </select>
      </label>
      {tool.worktree_consent && (
        <div className="flex items-center gap-s1 text-xs text-ink-2">
          <Toggle id={id} label="Let brindle trust its own worker folders" describedBy={`${id}-help`} checked={tool.trust_worktree} disabled={saving} onChange={(on) => void save({ trust_worktree: on })} />
          <span>
            <label htmlFor={id} className="block">Let brindle trust its own worker folders</label>
            <span id={`${id}-help`} className="block text-ink-3">
              Only the worktrees brindle makes for agents. {tool.title} agents can't start while this is off.
            </span>
          </span>
        </div>
      )}
      {error && (
        <p className={notice} role="alert">
          Couldn't save the {tool.title} setup: {error}
        </p>
      )}
    </div>
  );
}
