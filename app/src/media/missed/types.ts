export type MissedEvent = {
  kind: "launch" | "question" | "release" | "mention";
  time: string;
  line: string;
};

export type MissedReport = {
  id: string;
  start: string;
  end: string;
  events: MissedEvent[];
  canDraft: boolean;
  interested: boolean;
};

export type MissedData = { report: MissedReport | null };
