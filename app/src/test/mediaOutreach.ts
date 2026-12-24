import type { AutomationData, AutomationOffer } from "../media/outreach/types";

export const automationOffer: AutomationOffer = {
  id: "thanks",
  title: "Send thank-yous without asking?",
  platform: "bluesky",
  handle: "@team.example",
  when: "09:00",
  examples: [{ handle: "@reader.example", text: "Thanks for reading!", when: "Mon" }],
  more: 0,
  sends: ["Replies to thanks"],
  asks: ["Questions"],
  rule_group: "Replies",
  rule_name: "Thank people",
  rule_applies: "Replies to thanks",
};

export const automationData: AutomationData = {
  accounts: [{ id: "team", name: automationOffer.handle, platform: "bluesky" }],
  rules: [{ id: "support", account: "team", group: "Replies", name: "Answer install questions",
    applies: "Mentions", week: null, state: "asking" }],
};
