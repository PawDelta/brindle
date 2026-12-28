import { useEffect, useRef, useState } from "react";
import type { DaemonClient, PermissionPreset } from "../../api/client";
import { plain } from "../../api/wording";
import { notice, mainTone, quiet } from "../../components/ui";
import { Frame } from "./Frame";
import { Starting } from "./Starting";

const levels: { preset: PermissionPreset; name: string; about: string }[] = [
  { preset: "autonomous", name: "Autonomous", about: "Agents work from start to finish and you review the result. Commands run without asking, including ones that reach the network, so use it on code and machines you’re comfortable with." },
  { preset: "permissive", name: "Permissive", about: "Normal work inside the project runs. Unfamiliar commands, pushes and the web ask you first." },
  { preset: "standard", name: "Standard", about: "Agents look around and run tests freely. Directly changing files asks you first. Good while you’re getting to know brindle." },
  { preset: "secure", name: "Secure", about: "For sensitive code. A yes lasts 15 minutes at most. Untracked files, reads outside the project and connected (MCP) tools are blocked." },
];

// Each row groups operations with the same preset decisions. Rules can be edited later.
const groups = [
  { name: "Look and test", examples: "Tracked files, git status and configured checks.", decisions: ["Runs", "Runs", "Runs", "Runs"] },
  { name: "Everyday commands", examples: "ls, search, npm, Python, Docker, AWS and gh; some can also publish or delete.", decisions: ["Runs", "Runs", "Runs", "Asks"] },
  { name: "Edit files", examples: "Direct writes and edits inside the project.", decisions: ["Runs", "Runs", "Asks", "Asks"] },
  { name: "Commit", examples: "Plain git commit.", decisions: ["Runs", "Runs", "Asks", "Asks"] },
  { name: "Other commands and web", examples: "Other commands, printing a project .env in the terminal, web requests and pushing a work branch.", decisions: ["Runs", "Asks", "Asks", "Asks"] },
  { name: "Other access", examples: "Untracked files outside the project and connected tools.", decisions: ["Runs", "Asks", "Asks", "Blocked"] },
] as const;

export function Permissions({ client, onNext, onBack, onTools }: { client: DaemonClient; onNext(): void; onBack?(): void; onTools?(): void }) {
  const [choice, setChoice] = useState<PermissionPreset | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const refs = useRef<Record<string, HTMLButtonElement | null>>({});
  const copy = levels.find((p) => p.preset === choice) ?? levels[0];

  useEffect(() => {
    let live = true;
    client.permissions().then(
      (policy) => { if (live) setChoice(levels.find((p) => p.preset === policy.preset)?.preset ?? "autonomous"); },
      () => { if (live) onNext(); },
    );
    return () => { live = false; };
    // The destination belongs to this visit; changing it must not restart the read.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [client]);

  const apply = async () => {
    if (choice === null || busy) return;
    setBusy(true);
    setError(null);
    try {
      await client.setPermissionPreset(choice);
      onNext();
    } catch (e) {
      setError(plain(e instanceof Error ? e.message : String(e)));
      setBusy(false);
    }
  };

  if (choice === null) return <Starting />;
  return (
    <Frame standalone={!onBack} step="permissions" kicker="Permissions" title="How often should agents check with you?"
      onBack={busy ? undefined : onBack} onTools={busy ? undefined : onTools} footerNote="Change it any time in Settings › Permissions." footer={
        <div className="flex justify-end gap-s1">
          <button type="button" className={quiet} disabled={busy} onClick={onNext}>Skip for now</button>
          <button type="button" className={`inline-flex items-center gap-1 rounded-md border px-s2 py-s1 ${mainTone}`} disabled={busy} onClick={() => void apply()}>Continue with {copy.name}</button>
        </div>
      }>
      <div role="radiogroup" aria-label="Permission preset">
        <table className="w-full table-fixed border-collapse text-left">
          <colgroup><col className="w-[40%]" /><col /><col /><col /><col /></colgroup>
          <thead><tr><td />{levels.map((level, i) => (
            <th key={level.preset} scope="col" className="p-0 font-normal">
              <button ref={(el) => { refs.current[level.preset] = el; }} type="button" role="radio" aria-checked={choice === level.preset} tabIndex={choice === level.preset ? 0 : -1} disabled={busy} data-testid={`onb-preset-${level.preset}`}
                className="h-[52px] w-full rounded-t-lg text-center text-[11px] text-ink-3 aria-checked:bg-here aria-checked:text-ink sm:text-[13px]"
                onClick={() => setChoice(level.preset)} onKeyDown={(e) => {
                  const d = ({ ArrowRight: 1, ArrowDown: 1, ArrowLeft: -1, ArrowUp: -1 } as Record<string, number>)[e.key];
                  if (!d) return;
                  e.preventDefault();
                  const next = levels[(i + d + levels.length) % levels.length];
                  setChoice(next.preset);
                  refs.current[next.preset]?.focus();
                }}>
                <b className="block">{level.name}</b><span className="block h-4 text-[10px] text-pass">{i === 0 ? "Recommended" : ""}</span>
              </button>
            </th>
          ))}</tr></thead>
          <tbody>{groups.map((group) => <tr key={group.name} className="border-y border-line">
            <th scope="row" className="py-s1 pr-s1 font-normal"><b className="block text-sm font-medium">{group.name}</b><small className="block text-xs text-ink-3">{group.examples}</small></th>
            {group.decisions.map((decision, i) => <td key={levels[i].preset} className={`text-center ${choice === levels[i].preset ? "bg-here-block" : ""}`} onClick={() => { if (!busy) setChoice(levels[i].preset); }}>
              <span aria-hidden className={`inline-block size-2.5 rounded-full ${decision === "Runs" ? "bg-ink-3" : decision === "Asks" ? "border-2 border-sap" : "bg-fail"}`} /><span className="sr-only">{decision}</span>
            </td>)}
          </tr>)}</tbody>
        </table>
      </div>
      <p className="text-xs text-ink-3">● Runs on its own　 ◯ Asks you first　 <span className="text-fail">●</span> Blocked</p>
      <dl className="grid grid-cols-[104px_1fr] gap-x-s1 gap-y-1 text-xs"><dt className="text-ink-3">Asks first</dt><dd className="text-ink-2">Pushing to the default branch asks unless a saved approval applies. Release pushes and detected .env uploads require one-time approval, unless another rule blocks them.</dd><dt className="text-ink-3">Always blocked</dt><dd className="text-ink-2">Force pushes or discarding commits, reading SSH or AWS keys, opening a .env file directly, commands detected printing credentials, and recursively deleting your home or a top folder.</dd></dl>
      <p className="text-[13px]" aria-live="polite"><b>{copy.name}.</b> {copy.about}</p>
      <p className="text-[13px] text-sap">Not every “asks” is enforced yet: Claude Code and Codex can run some of these without asking you.</p>
      {error && <p className={notice} role="alert">Couldn't apply {copy.name}: {error}</p>}
    </Frame>
  );
}
