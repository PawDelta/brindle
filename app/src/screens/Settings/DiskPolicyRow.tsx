import { useCallback, useEffect, useRef, useState } from "react";
import { DaemonError, DISK_POLICY, type DaemonClient, type DiskPolicy } from "../../api/client";
import { PrincipalPicker, type PrincipalPickerProps } from "../../components/PrincipalPicker";
import type { Who } from "../../store/chat";
import { plainError } from "../../api/wording";
import { notice, main, quiet } from "../../components/ui";
import { SavedMessagesPolicy } from "./SavedMessagesPolicy";

const DISK_CHOICES = [
  { value: "blocked", name: "Block everyone" },
  { value: "selected", name: "Allow selected people and direct members of selected teams" },
  { value: "everyone", name: "Allow everyone" },
] as const;

function readableDiskPolicy(policy?: DiskPolicy | null) {
  if (policy?.authority !== "control" || typeof policy.can_edit !== "boolean"
    || !DISK_CHOICES.some(choice => choice.value === policy.mode) || !Array.isArray(policy.principals)) return;
  if (policy.mode !== "selected") return policy.principals.length === 0 ? policy : undefined;
  if (!policy.principals.length || !policy.principals.every(p =>
    (p?.kind === "person" || p?.kind === "team") && typeof p.id === "string" && p.id.trim()
    && typeof p.label === "string" && p.label.trim())) return;
  return policy;
}

export type DiskUpdate = { mode: DiskPolicy["mode"]; principals: Who[] };

interface RowProps {
  policy?: DiskPolicy | null;
  editing: boolean;
  busy: boolean;
  chatAvailable: boolean;
  loadPeople: PrincipalPickerProps["load"];
  onEdit(): void;
  onCancel(): void;
  onSave(value: DiskUpdate): void;
}

export function DiskPolicyRow({ policy, busy, chatAvailable, loadPeople, onEdit, onCancel, onSave, ...props }: RowProps) {
  const disk = readableDiskPolicy(policy);
  const editing = props.editing && disk?.can_edit;
  const [diskMode, setDiskMode] = useState<DiskPolicy["mode"]>("blocked");
  const [principals, setPrincipals] = useState<Who[]>([]);
  const invalidSelection = diskMode === "selected" && (!chatAvailable || !principals.length || principals.length > 50);
  return <div data-testid={`org-setting-${DISK_POLICY}`} data-state={editing ? "editing" : "reading"} className="flex flex-col gap-s1 border-t border-line px-s2 py-s1">
    {!editing ? <div className="flex items-center justify-between gap-s2">
      <SavedMessagesPolicy mode={disk?.mode === "selected" ? "except" : disk?.mode ?? "blocked"} names={disk?.principals.map(p => p.label) ?? []} />
      {disk?.can_edit && <button type="button" className={quiet} disabled={busy} aria-label="Change agents reading saved messages"
        onClick={() => {
          setDiskMode(disk.mode);
          setPrincipals(disk.principals.map(({ kind, id }) => ({ kind, id })));
          onEdit();
        }}>Change</button>}
    </div> : <fieldset disabled={busy} className="flex flex-col gap-s1">
      <legend className="text-sm font-medium">Agents reading saved messages</legend>
      <p className="text-xs text-ink-3">Each allowed person's agents can read saved messages in every chat they can see, including direct messages.</p>
      {DISK_CHOICES.map(choice => <label key={choice.value} className="flex items-center gap-2.5 text-sm">
        <input type="radio" name={DISK_POLICY} value={choice.value} checked={diskMode === choice.value}
          onChange={() => setDiskMode(choice.value)} className="accent-pass" />{choice.name}
      </label>)}
      {diskMode === "selected" && (chatAvailable ? <>
        <PrincipalPicker label="Allowed people and teams" value={principals} onChange={setPrincipals} load={loadPeople} kinds={["person", "team"]} />
        <span className="text-xs">{principals.length} / 50</span>
      </> : <p className="text-xs text-ink-3">Turn on Team chat to choose people and teams.</p>)}
      <div className="flex items-center justify-end gap-s1">
        <button type="button" className={quiet} onClick={onCancel}>Cancel</button>
        <button type="button" className={main} disabled={invalidSelection} onClick={() => onSave({ mode: diskMode, principals: diskMode === "selected" ? principals : [] })}>{busy ? "Saving…" : "Save for everyone"}</button>
      </div>
    </fieldset>}
  </div>;
}

interface MemberProps {
  client: Pick<DaemonClient, "diskPolicy" | "setOrgSetting"> & Partial<Pick<DaemonClient, "chatPeople">>;
  response: Awaited<ReturnType<DaemonClient["diskPolicy"]>>;
  chatAvailable: boolean;
}

export function validDiskResponse(response: MemberProps["response"], org: string, subject: string) {
  return response.org_id === org && response.actor_sub === subject
    && Number.isInteger(response.version) && response.version >= 0;
}

// A custom role can control this one setting without access to organization settings.
export function MemberDiskPolicyEditor(props: MemberProps) {
  const { org_id, actor_sub, version, agent_disk_policy } = props.response;
  return <MemberEditor key={JSON.stringify([org_id, actor_sub, version, agent_disk_policy])} {...props} />;
}

function MemberEditor({ client, response, chatAvailable }: MemberProps) {
  const [current, setCurrent] = useState(response);
  const [editing, setEditing] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const generation = useRef(0);
  const saving = useRef(false);
  useEffect(() => {
    saving.current = false;
    setBusy(false);
    return () => { generation.current++; };
  }, [client]);
  const { org_id, actor_sub, version, agent_disk_policy } = current;
  const loadPeople = useCallback(async (q: string) => {
    if (!client.chatPeople || !chatAvailable) return [];
    return (await client.chatPeople(q, undefined, { org: org_id, sub: actor_sub })).people;
  }, [client, chatAvailable, org_id, actor_sub]);

  const save = async (value: DiskUpdate) => {
    if (saving.current || !readableDiskPolicy(agent_disk_policy)?.can_edit) return;
    const request = generation.current;
    saving.current = true;
    setBusy(true);
    setError(null);
    try {
      let conflict = false;
      try {
        // setOrgSetting only sends the identity and chat version for this policy.
        await client.setOrgSetting({
          org_id, actor_sub, chat: { version, settings: {} },
          can_edit_org: false, can_edit_groups: false, policy: { switches: {}, groups: {} },
        }, DISK_POLICY, value);
      } catch (e) {
        if (request !== generation.current) return;
        if (!(e instanceof DaemonError && e.status === 409)) {
          setError(plainError(e));
          return;
        }
        conflict = true;
      }
      if (request !== generation.current) return;
      const fresh = await client.diskPolicy();
      if (request !== generation.current) return;
      setEditing(false);
      if (!validDiskResponse(fresh, org_id, actor_sub)) {
        setCurrent({ ...current, agent_disk_policy: null });
        setError("Reload settings to check your current account.");
        return;
      }
      setCurrent(fresh);
      if (conflict) setError("These settings changed. Review the current policy before editing again.");
    } catch (e) {
      if (request === generation.current) {
        setEditing(false);
        setCurrent({ ...current, agent_disk_policy: null });
        setError(plainError(e));
      }
    } finally {
      if (request === generation.current) {
        saving.current = false;
        setBusy(false);
      }
    }
  };

  return <>
    <DiskPolicyRow policy={agent_disk_policy} editing={editing} busy={busy} chatAvailable={chatAvailable}
      loadPeople={loadPeople} onEdit={() => { setEditing(true); setError(null); }}
      onCancel={() => setEditing(false)} onSave={save} />
    {error && <div role="alert" className={notice}>{error}</div>}
  </>;
}
