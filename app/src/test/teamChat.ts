/* `teamChat("<card>")` in place of `describe` for a Team chat card's test, which fails until
   the card is built (docs/design/team-chat/spec.md, section 8). It is `describe` when
   TEAM_CHAT_CHECK is 1 (scripts/team_chat_check.py sets it) and a describe that does not run
   otherwise, so `npx vitest run` passes over it. A card's finish line turns its
   `teamChat("<card>")(` back into `describe(`; card z1 deletes this module. */

import { describe } from "vitest";

const CARDS = ["f3", "c1", "c2", "s2", "s3", "l2", "r2", "a3", "b2", "z1"];

export function teamChat(card: string): (title: string, body: () => void) => void {
  if (!CARDS.includes(card)) throw new Error(`no Team chat card ${card}`);
  const run = process.env.TEAM_CHAT_CHECK === "1";
  return (title, body) => (run ? describe : describe.skip)(title, body);
}
