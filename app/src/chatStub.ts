/* The Team chat not-built marker (docs/design/team-chat/spec.md, section 8). A specified
   component or function that is not built yet is one line:
   `throw new NotBuilt(<card>, <what>)`, e.g. card "c1", what "ChannelView". scripts/team_chat_check.py looks for the lines
   that remain; card z1 deletes this module once none does. */

export class NotBuilt extends Error {
  readonly card: string;
  readonly what: string;

  constructor(card: string, what: string) {
    super(`${what} is built by card ${card}`);
    this.name = "NotBuilt";
    this.card = card;
    this.what = what;
  }
}
