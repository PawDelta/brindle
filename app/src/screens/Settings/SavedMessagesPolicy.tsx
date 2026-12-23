interface SavedMessagesPolicyProps {
  mode: "blocked" | "except" | "everyone";
  names: string[];
}

export function SavedMessagesPolicy({ mode, names }: SavedMessagesPolicyProps) {
  const readable = Array.isArray(names) && names.length > 0
    && names.every(name => typeof name === "string" && name.trim().length > 0);
  const state = mode === "everyone" ? "everyone" : mode === "except" && readable ? "except" : "blocked";

  return <div data-state={state} className="min-w-0">
    <h4 className="text-sm font-medium">Agents reading saved messages</h4>
    <p className="text-sm">
      {state === "everyone" ? "Allowed for everyone."
        : state === "except" ? "Allowed only for the people listed below and direct members of the listed teams."
        : "Blocked for everyone."}
    </p>
    {state === "except" && <ul className="list-disc pl-s3 text-sm">
      {names.map((name, index) => <li key={index} className="break-words">{name}</li>)}
    </ul>}
    {state !== "blocked" && <p className="text-xs text-ink-3">
      Each person's agents can read saved messages in every chat that person can see, including direct messages, and no other chats.
    </p>}
    <p className="text-xs text-ink-3">
      This setting controls whether agents can use brindle's chat tools to read saved messages beyond their session's linked channel; agents can read the linked channel either way. Saved messages are also kept, unencrypted, on each person's computer, where any program they run can read them.
    </p>
    <p className="text-xs text-ink-3">Organization owners, admins, and people with an Enterprise custom role granted control of this setting can change it.</p>
  </div>;
}
