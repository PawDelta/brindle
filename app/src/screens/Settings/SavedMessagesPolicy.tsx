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
      {state === "everyone" ? "Everyone's agents can read saved messages in the linked channel."
        : state === "except" ? "Agents can read saved messages in the linked channel only for the people listed below and direct members of the listed teams."
        : "Blocked for everyone."}
    </p>
    {state === "except" && <ul className="list-disc pl-s3 text-sm">
      {names.map((name, index) => <li key={index} className="break-words">{name}</li>)}
    </ul>}
    <p className="text-xs text-ink-3">Only organization owners and admins can change this setting.</p>
  </div>;
}
