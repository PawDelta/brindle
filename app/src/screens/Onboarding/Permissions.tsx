import { useEffect, useRef, useState } from "react";
import type { DaemonClient, PermissionPreset } from "../../api/client";
import { plain } from "../../api/wording";
import { notice, mainTone, quiet } from "../../components/ui";
import { Frame, type Results } from "./Frame";
import { Starting } from "./Starting";

const levels: { preset: PermissionPreset; name: string; about: string }[] = [
  { preset: "autonomous", name: "Autonomous", about: "Agents work from start to finish and you review the result. Commands run without asking, including ones that reach the network, so use it on code and machines you’re comfortable with." },
  { preset: "permissive", name: "Permissive", about: "Normal work inside the project runs. Unfamiliar commands, pushes and the web ask you first." },
  { preset: "standard", name: "Standard", about: "Agents look around and run tests freely. Changing or committing files asks you first. Good while you’re getting to know brindle." },
  { preset: "secure", name: "Secure", about: "For sensitive code. A yes lasts 15 minutes at most. Also blocked: files git doesn’t track yet, reading files outside the project, and other connected (MCP) tools." },
];

// Each row groups operations with the same preset decisions. Rules can be edited later.
const groups = [
  { name: "Look and test", examples: "ls, search, git status. npm, Python, Docker, AWS, gh, which can also publish or delete.", decisions: ["Runs", "Runs", "Runs", "Asks"] },
  { name: "Edit and commit", examples: "Files inside the project.", decisions: ["Runs", "Runs", "Asks", "Asks"] },
  { name: "Reach further", examples: "Other commands (rm, pip install, ./build.sh), files outside the project (Secure blocks reading them), the web, pushing a work branch, printing a .env file in the terminal.", decisions: ["Runs", "Asks", "Asks", "Asks"] },
] as const;

function Mark({ runs, chosen = false }: { runs: boolean; chosen?: boolean }) {
  return <span aria-hidden className={`inline-block shrink-0 rounded-full align-middle ${runs ? `size-2.5 ${chosen ? "bg-ink" : "bg-ink-3"}` : "size-[11px] border-2 border-sap"}`} />;
}

export function Permissions({ client, results, onNext, onBack, onTools }: {
  client: DaemonClient;
  results?: Results;
  /* `applied`: the level's name, when one was applied here. */
  onNext(applied?: string): void;
  onBack?(): void;
  onTools?(): void;
}) {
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
      onNext(copy.name);
    } catch (e) {
      setError(plain(e instanceof Error ? e.message : String(e)));
      setBusy(false);
    }
  };

  if (choice === null) return <Starting />;
  return (
    <Frame standalone={!onBack} step="permissions" title="How often should agents check with you?" results={results}
      aside={<button type="button" className={`${quiet} shrink-0 self-center text-xs`} disabled={busy} onClick={() => onNext()}>Skip for now</button>}
      onBack={busy ? undefined : onBack} onTools={busy ? undefined : onTools} footerNote="Change it any time in Settings › Permissions." footer={
        <button type="button" className={`${mainTone} h-8 w-[176px] justify-center overflow-hidden px-2`} disabled={busy} onClick={() => void apply()}>Continue with {copy.name}</button>
      }>
      <div role="radiogroup" aria-label="Permission preset" className="mt-5">
        <table className="w-full table-fixed border-collapse text-left">
          <colgroup><col className="w-[44%] sm:w-[40%]" /><col /><col /><col /><col /></colgroup>
          <thead><tr><td />{levels.map((level, i) => (
            <th key={level.preset} scope="col" className="p-0 font-normal">
              <button ref={(el) => { refs.current[level.preset] = el; }} type="button" role="radio" aria-checked={choice === level.preset} tabIndex={choice === level.preset ? 0 : -1} disabled={busy} data-testid={`onb-preset-${level.preset}`}
                className="block h-[52px] w-full rounded-t-lg py-2 text-center text-ink-3 hover:text-ink aria-checked:bg-here aria-checked:text-ink"
                onClick={() => setChoice(level.preset)} onKeyDown={(e) => {
                  const d = ({ ArrowRight: 1, ArrowDown: 1, ArrowLeft: -1, ArrowUp: -1 } as Record<string, number>)[e.key];
                  if (!d) return;
                  e.preventDefault();
                  const next = levels[(i + d + levels.length) % levels.length];
                  setChoice(next.preset);
                  refs.current[next.preset]?.focus();
                }}>
                <b className="block text-[11.5px] font-semibold sm:text-[13px]">{level.name}</b><span className="block h-4 text-[9.5px] leading-4 text-pass sm:text-[11px]">{i === 0 ? "Recommended" : ""}</span>
              </button>
            </th>
          ))}</tr></thead>
          <tbody>{groups.map((group) => <tr key={group.name} className="border-y border-line">
            <th scope="row" className="py-3 pr-2 font-normal sm:pr-s2"><b className="block text-sm font-medium">{group.name}</b><small className="mt-0.5 block text-xs leading-[1.45] text-ink-3">{group.examples}</small></th>
            {group.decisions.map((decision, i) => <td key={levels[i].preset} className={`cursor-pointer text-center ${choice === levels[i].preset ? "bg-here-block" : ""}`} onClick={() => { if (!busy) setChoice(levels[i].preset); }}>
              <Mark runs={decision === "Runs"} chosen={choice === levels[i].preset} /><span className="sr-only">{decision}</span>
            </td>)}
          </tr>)}</tbody>
        </table>
      </div>
      <p aria-hidden className="mt-2 flex gap-s2 text-xs text-ink-3">
        <span className="flex items-center gap-1.5"><Mark runs chosen />Runs on its own</span>
        <span className="flex items-center gap-1.5"><Mark runs={false} />Asks you first</span>
      </p>
      <dl className="mt-5 grid grid-cols-[104px_minmax(0,1fr)] gap-x-3 gap-y-1.5 text-xs leading-normal"><dt className="text-ink-3">Asks first</dt><dd className="text-ink-2">Pushing to the default or a release branch, and uploading a .env file. Only a default-branch approval can be saved.</dd><dt className="text-ink-3">Always blocked</dt><dd className="text-ink-2">Force push or throwing away commits, reading your SSH or AWS keys, opening a .env file directly, printing credentials, recursively deleting your home or a top folder.</dd></dl>
      <p className="mt-5 text-[13px] leading-[1.55]" aria-live="polite"><b>{copy.name}.</b> {copy.about}</p>
      <p className="mt-1 text-[13px] text-sap">Not every “asks” is enforced yet: Claude Code and Codex can run some of these without asking you.</p>
      {error && <p className={`${notice} mt-s1`} role="alert">Couldn't apply {copy.name}: {error}</p>}
    </Frame>
  );
}
