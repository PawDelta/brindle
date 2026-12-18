/* The two "failed" screenshot scenes, kept apart from preview.tsx (which runs on import) so a test can drive
   their routes and fixture state without a browser. session-failed: the session itself failed, its supervisor
   stopped with an error (a root the engine lists with the paused ones, no live agent). agent-failed: one worker
   of a running session stopped on its sign-in. */

import type { Route } from "../src/routes";
import type { SessionDTO } from "../src/api/schema";

export const FAILED_SESSION = "sup-39";

export const failedRoutes = (repo: string): Record<"session-failed" | "agent-failed", Route> => ({
  "session-failed": { screen: "session", root: FAILED_SESSION, repo },
  "agent-failed": { screen: "session", root: "sup-42", repo, agent: "e9a0b6c3" },
});

/* The session-failed scene's daemon state: the session's status, which is all the engine has of a dead supervisor. */
export function failSession(sessions: SessionDTO[]): void {
  const session = sessions.find((s) => s.id === FAILED_SESSION);
  if (!session) throw new Error(`session ${FAILED_SESSION} not found`);
  session.status = "failed";
}
