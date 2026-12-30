import { useCallback, useEffect, useRef, useState } from "react";
import { DaemonError, DISK_POLICY, GIT_LOCATIONS, isChatSetting, type ChatSettingName, type DaemonClient, type OrgSettingName, type OrgSettings, type ProviderUpdateMode } from "../../api/client";
import { plainError } from "../../api/wording";
import { notice, field, h2, label, main, quiet } from "../../components/ui";
import { GitLocationsRow } from "./GitLocationsRow";
import { OutsideAgents } from "./OutsideAgents";
import { PROVIDER_UPDATE_CHOICES } from "./ProviderUpdatesSetting";
import { DiskPolicyRow, type DiskUpdate } from "./DiskPolicyRow";
import { OrgInvite } from "./OrgInvite";

const ROWS: { id: OrgSettingName; name: string; help: string }[] = [
  { id: "share", name: "Sharing", help: "Whether plans can be shared with people, teams and everyone here. People choose who, plan by plan." },
  { id: "share_links", name: "Plan links", help: "Who a plan's link can open for." },
  { id: "prompt_analysis", name: "Prompt analysis", help: "A record of which plans people's prompts matched. Never the prompt itself." },
  { id: "store", name: "Where plans are kept", help: "On each person's computer, or encrypted on brindle servers." },
  { id: "assist", name: "Briefs", help: "New work starts with a brief from the plans that match it." },
  { id: "import_upload", name: "Imported folders", help: "Folders people add to the Library are uploaded, so briefs can draw on them." },
  { id: "provider_cli_updates", name: "Provider CLI updates", help: "How brindle updates provider CLIs when their workers are idle." },
  // Team chat r2 (UC-34, UC-91, UC-92): the chat switches and admin limits, saved for everyone.
  { id: "team_chat", name: "Team chat", help: "Channels, direct messages and threads." },
  { id: "brindle_in_channels", name: "@brindle in channels", help: "brindle's AI agent is a member of every channel. It answers from the Library board and passes questions and work requests on. Its name always carries “AI · brindle”. It never accepts work; the owner does." },
  { id: "brindle_restricted_plans", name: "@brindle can name restricted plans", help: "In a channel, it can give the name and progress of a plan or document that some people there can't open. It never shares what it says." },
  { id: "brindle_web_search", name: "@brindle can search the web", help: "Sends a short question based on the message. Your plans and the rest of the chat aren't sent." },
  { id: "slack", name: "Slack", help: "Channels can be linked to Slack channels. Slack gets channel messages only, @brindle's included; no direct messages or approvals." },
  { id: "outside_agents", name: "Outside agents", help: "Agents outside brindle can join channels with a token." },
  { id: "agent_work_requests", name: "Agent work requests", help: "An outside agent can ask a member for work; it waits in their Inbox." },
  { id: "create_channels", name: "Who creates channels", help: "Everyone, or only admins." },
  { id: "private_channels", name: "Private channels", help: "Whether channels can be private to their members." },
];

// The server's defaults (chat_settings.DEFAULTS), for a reply that leaves one out.
const CHAT_DEFAULTS: Record<ChatSettingName, string> = { team_chat: "off", brindle_in_channels: "on", brindle_restricted_plans: "on", brindle_web_search: "on", slack: "off", outside_agents: "off", agent_work_requests: "off", create_channels: "everyone", private_channels: "on" };

// What stops with Team chat, so can't be changed while it is off.
const NEEDS_CHAT: readonly OrgSettingName[] = ["brindle_in_channels", "brindle_restricted_plans", "brindle_web_search", "slack", "outside_agents", "create_channels", "private_channels"];
const OPTIONAL_CHAT_SETTINGS: readonly ChatSettingName[] = ["brindle_in_channels", "brindle_restricted_plans", "brindle_web_search"];

function chatValue(state: OrgSettings, id: ChatSettingName): string {
  const got = state.chat?.settings[id];
  if (id === "create_channels") return typeof got === "string" ? got : CHAT_DEFAULTS[id];
  return got === undefined ? CHAT_DEFAULTS[id] : got ? "on" : "off";
}

function valueOf(state: OrgSettings, id: OrgSettingName) {
  if (isChatSetting(id)) return chatValue(state, id);
  if (id === "provider_cli_updates") return state.can_edit_org ? state.policy.provider_cli_updates?.mode ?? "automatic" : "automatic";
  if (id === "share_links") return state.policy.share_links ?? "org";
  const teamPlan = "plan" in state && (state.plan === "team" || state.plan === "enterprise");
  return state.policy.switches[id] ?? (teamPlan && (id === "store" || id === "share") ? "default_on" : "off");
}
function fixed(state: OrgSettings, id: OrgSettingName) {
  if (isChatSetting(id)) return true;   // the org's own setting: members read it and never change it
  if (id === "provider_cli_updates") return state.can_edit_org && (state.policy.provider_cli_updates?.locked ?? false);
  return id === "share_links" || valueOf(state, id).startsWith("enforced_");
}
function choices(id: OrgSettingName) {
  if (id === "provider_cli_updates") return PROVIDER_UPDATE_CHOICES;
  if (id === "create_channels") return [
    { value: "everyone", name: "Everyone", help: "Any member can create a channel." },
    { value: "admins", name: "Admins only", help: "Members ask an admin for a new channel." },
  ];
  if (isChatSetting(id)) return [
    { value: "on", name: "On", help: id === "team_chat" ? "Everyone in the organization can use Team chat." : "Allowed for everyone." },
    { value: "off", name: "Off", help: id === "team_chat" ? "Team chat is turned off for everyone; channels and messages are kept." : "Turned off for everyone." },
  ];
  if (id === "share_links") return [
    { value: "org", name: "People in this organization", help: "A link requires sign-in to this organization." },
    { value: "anyone", name: "Anyone with the link", help: "Anyone who has the link can open the plan." },
    { value: "off", name: "Off", help: "Plans cannot be opened through share links." },
  ];
  if (id === "store") return [
    { value: "on", name: "brindle servers", help: "Encrypted in each person's Library, available wherever they sign in." },
    { value: "off", name: "Each person's computer", help: "Nothing is uploaded. A shared plan is sent on its own." },
  ];
  return [
    { value: "on", name: "On", help: id === "share" ? "Plans can be shared with people, teams and the organization." : "Enabled for members with their Library on brindle servers." },
    { value: "off", name: "Off", help: id === "share" ? "Sharing is turned off." : "Turned off for members." },
  ];
}
function display(state: OrgSettings, id: OrgSettingName) {
  const raw = valueOf(state, id);
  if (isChatSetting(id)) return choices(id).find(c => c.value === raw)?.name ?? raw;
  const on = raw === "default_on" || raw === "enforced_on";
  const value = id === "share_links" || id === "provider_cli_updates" ? choices(id).find(c => c.value === raw)?.name ?? raw
    : id === "store" ? on ? "brindle servers" : "Each person's computer"
    : id === "share" && on ? "People, teams and everyone here" : on ? "On" : "Off";
  return fixed(state, id) ? value : `Starts ${value.toLowerCase()}`;
}

export function Organization({ client, adminOrgId }: { client: Pick<DaemonClient, "orgSettings" | "setOrgSetting"> & Partial<Pick<DaemonClient, "chatPeople" | "inviteOrgMember">>; adminOrgId?: string }) {
  const [state, setState] = useState<OrgSettings | null>(null);
  const [editing, setEditing] = useState<OrgSettingName | typeof DISK_POLICY | typeof GIT_LOCATIONS | null>(null);
  const [selected, setSelected] = useState("off");
  const [membersChoose, setMembersChoose] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [scope, setScope] = useState("");
  const [reload, setReload] = useState(0);
  const generation = useRef(0);
  const saving = useRef(false);
  useEffect(() => {
    const current = ++generation.current;
    setState(null);
    setEditing(null);
    setError(null);
    client.orgSettings().then(got => {
      if (generation.current === current) setState(got);
    }, e => {
      if (generation.current === current) setError(plainError(e));
    });
    return () => { generation.current++; };
  }, [client, reload]);

  const organizationSwitches = state?.can_edit_org ? state.policy.switches : {};
  const view = state && scope ? { ...state, policy: { ...state.policy, switches: {
    ...organizationSwitches, ...state.policy.groups[scope]?.switches,
    ...Object.fromEntries(Object.entries(organizationSwitches).filter(([, value]) => value?.startsWith("enforced_"))),
  } } } : state;
  const canEdit = (id: OrgSettingName) => !!state && (isChatSetting(id) ? !scope && !!state.chat : scope
    ? state.can_edit_groups && !(state.can_edit_org && state.policy.switches[id as keyof typeof state.policy.switches]?.startsWith("enforced_"))
    : state.can_edit_org);
  // SettingsScreen admits owners and admins on both Team and Enterprise. Chat settings
  // remain readable when chat is off, but the daemon's agent routes require live chat.
  const chatAvailable = state?.chat?.available === true && state.chat.settings.team_chat === true;
  const loadPeople = useCallback(async (q: string) => {
    if (!state || !client.chatPeople || !chatAvailable) return [];
    return (await client.chatPeople(q, undefined, { org: state.org_id, sub: state.actor_sub })).people;
  }, [client, state, chatAvailable]);
  const canControl = !!adminOrgId && adminOrgId === state?.org_id && !scope;
  // @brindle's row shows wherever the organization has the setting: turned off, or while Team chat is,
  // the daemon reports no features.
  const brindle = view?.chat?.settings.brindle_in_channels !== undefined;
  const chatOff = !!view?.chat && valueOf(view, "team_chat") === "off";

  const open = (id: OrgSettingName) => {
    if (!view || !canEdit(id) || saving.current) return;
    const raw = valueOf(view, id);
    setSelected(id === "share_links" || id === "provider_cli_updates" || isChatSetting(id) ? raw : raw === "default_on" || raw === "enforced_on" ? "on" : "off");
    setMembersChoose(!fixed(view, id));
    setEditing(id);
    setError(null);
  };
  const save = async (update?: DiskUpdate | string[]) => {
    if (!state || !editing || saving.current) return;
    const current = generation.current;
    const id = editing;
    const sameAccount = (next: OrgSettings) => next.org_id === state.org_id && next.actor_sub === state.actor_sub;
    const applySettings = (next: OrgSettings) => {
      if (generation.current !== current) return;
      setEditing(null);
      if (!sameAccount(next)) {
        setScope("");
        setState(null);
        setError("Your active account changed. Reload these settings.");
        return;
      }
      setState(next);
      if (scope && !next.policy.groups[scope]) setScope("");
    };
    if (id === DISK_POLICY && (!state.chat?.agent_disk_policy?.can_edit || scope || !update)) return;
    const value = id === DISK_POLICY || id === GIT_LOCATIONS ? update!
      : id === "provider_cli_updates" ? { mode: selected as ProviderUpdateMode, locked: !membersChoose }
      : id === "share_links" || isChatSetting(id) ? selected : membersChoose ? selected === "on" ? "default_on" : "off" : `enforced_${selected}`;
    saving.current = true;
    setBusy(true);
    setError(null);
    try {
      let got = await client.setOrgSetting(state, id, value, scope || undefined);
      if (generation.current !== current) return;
      // Policy saves omit chat. Read its current availability before replacing the panel.
      if (sameAccount(got) && id !== DISK_POLICY && id !== GIT_LOCATIONS && !isChatSetting(id) && !got.chat) {
        try {
          got = await client.orgSettings();
        } catch (readError) {
          if (generation.current === current) setError(plainError(readError));
        }
      }
      applySettings(got);
    } catch (e) {
      if (generation.current === current) {
        if (e instanceof DaemonError && e.status === 409) {
          setEditing(null);
          try {
            const fresh = await client.orgSettings();
            if (generation.current === current) {
              setError("These settings changed. The current values are shown; open the row to make your change again.");
              applySettings(fresh);
            }
          } catch (readError) {
            if (generation.current !== current) return;
            if (id === DISK_POLICY && state.chat) {
              setState({ ...state, chat: { ...state.chat, agent_disk_policy: undefined } });
            }
            setError(plainError(readError));
          }
        } else setError(plainError(e));
      }
    } finally {
      saving.current = false;
      if (generation.current === current) setBusy(false);
    }
  };

  return <section className="flex flex-col gap-s2" aria-label="Organization settings">
    {state && adminOrgId === state.org_id && client.inviteOrgMember && <OrgInvite
      key={JSON.stringify([state.org_id, state.actor_sub])} client={client} org={state} />}
    <header className="flex flex-wrap items-baseline gap-x-s2 gap-y-0.5"><h2 className={h2}>Organization policy</h2><span className="text-xs text-ink-3">What everyone gets, as members read it. Change one setting at a time.</span></header>
    {state && Object.keys(state.policy.groups).length > 0 && <label className="flex items-baseline gap-s2 text-sm">Settings for<select className={field} aria-label="Settings for" value={scope} disabled={busy} onChange={e => { setScope(e.target.value); setEditing(null); setError(null); }}><option value="">Organization</option>{Object.keys(state.policy.groups).map(group => <option key={group} value={group}>{group}</option>)}</select></label>}
    {state && !state.can_edit_org && !scope && <p className="px-s2 text-xs text-ink-3">Organization-wide settings require Enterprise. On Team, admins can change their groups' settings.</p>}
    {!state && !error && <p role="status" className="text-sm text-ink-3">Loading organization settings…</p>}
    {view && [true, false].map(isFixed => <div key={String(isFixed)} className="flex flex-col gap-1.5">
      <div className="flex flex-wrap items-baseline gap-s2 px-s2"><h3 className={label}>{isFixed ? "Set for everyone" : "Members choose"}</h3><span className="text-xs text-ink-3">{isFixed ? "Members see the value and can't change it." : "Each person starts with the value shown."}</span></div>
      {ROWS.filter(({ id }) => {
        if (scope && (id === "share_links" || id === "provider_cli_updates" || isChatSetting(id))) return false;
        if (isChatSetting(id) && (!view.chat || (OPTIONAL_CHAT_SETTINGS.includes(id) && view.chat.settings[id] === undefined))) return false;
        return fixed(view, id) === isFixed;
      }).map(row => <div key={row.id} data-testid={`org-setting-${row.id}`} data-state={editing === row.id ? "editing" : "reading"} className={`border-t px-s2 py-s1 border-line ${editing === row.id ? "bg-here-block" : ""}`}>
        {editing === row.id ? <div className="flex flex-col gap-s1">
          <div className="flex items-baseline justify-between gap-s2"><div><h4 className="text-sm font-medium">{row.name}</h4><p className="text-xs text-ink-3">{row.help}</p></div><span className="text-xs font-medium uppercase tracking-wider text-ink">Changing</span></div>
          <fieldset disabled={busy} className="flex flex-col gap-1.5"><legend className="sr-only">{row.name}</legend>{choices(row.id).map(choice => <label key={choice.value} className="flex items-start gap-2.5 text-sm"><input type="radio" name={`org-${row.id}`} value={choice.value} checked={selected === choice.value} onChange={() => setSelected(choice.value)} className="mt-1 accent-pass" /><span>{choice.name}<span className="block text-xs text-ink-3">{choice.help}</span></span></label>)}</fieldset>
          {row.id !== "share_links" && !isChatSetting(row.id) && <label className="flex items-center gap-2.5 border-t border-line pt-s1 text-sm"><input type="checkbox" checked={membersChoose} disabled={busy} onChange={e => setMembersChoose(e.target.checked)} />Members can change this<span className="text-ink-3">· unticked, it moves to Set for everyone</span></label>}
          <p className="text-[13px] text-ink-2">{row.id === "team_chat" && selected === "off" ? `Channels, direct messages and threads are hidden for the whole organization until an organization admin turns this back on. ${brindle ? "@brindle, Slack" : "Slack"} and outside agents stop with it. Sessions keep running.` : membersChoose && row.id !== "share_links" ? "This becomes the starting value. Members keep their own choices." : row.id === "store" ? `This fixes the Library destination for ${scope ? "this group" : "everyone"}. Existing plans stay where they are; this change does not move them.` : `This applies to ${scope ? "this group" : "everyone"}. Members see the value in Settings and cannot change it.`}</p>
          <div className="flex justify-end gap-s1"><button type="button" className={quiet} disabled={busy} onClick={() => setEditing(null)}>Cancel</button><button type="button" className={main} disabled={busy} onClick={() => void save()}>{busy ? "Saving…" : row.id === "team_chat" && selected === "off" ? "Turn team chat off" : scope ? "Save for group" : "Save for everyone"}</button></div>
        </div> : <div className="grid grid-cols-[minmax(0,1fr)_minmax(120px,280px)_64px] items-center gap-x-s3"><div><h4 className="text-sm font-medium">{row.name}</h4><p className="text-xs text-ink-3">{row.help}</p>{row.id === "team_chat" && chatOff && <p className="mt-1 text-xs text-ink-2" data-state="chat-off">Team chat is off for everyone. Settings that depend on it are unavailable until it is on again.</p>}{row.id === "private_channels" && brindle && <p className="mt-1 text-xs text-ink-3">Supervisors are not channel members, and nobody addresses one from chat. Members ask @brindle, which answers from the Library board and passes questions and work requests to the people who own the work.</p>}</div><span className="text-sm">{display(view, row.id)}</span>{canEdit(row.id) ? <button type="button" className={`${quiet} justify-self-end text-xs`} aria-label={`Change ${row.name}`} disabled={busy || (chatOff && NEEDS_CHAT.includes(row.id))} onClick={() => open(row.id)}>Change</button> : <span className="text-xs text-ink-3">{scope ? "Org policy" : "Enterprise"}</span>}</div>}
      </div>)}
      {isFixed && !scope && view.chat?.settings.git_locations && <GitLocationsRow locations={view.chat.settings.git_locations}
        editing={editing === GIT_LOCATIONS} busy={busy} onEdit={() => { setEditing(GIT_LOCATIONS); setError(null); }}
        onCancel={() => setEditing(null)} onSave={(locations) => void save(locations)} />}
      {isFixed && !scope && view.chat && <DiskPolicyRow policy={view.chat.agent_disk_policy}
        editing={editing === DISK_POLICY} busy={busy} chatAvailable={chatAvailable} loadPeople={loadPeople}
        onEdit={() => { setEditing(DISK_POLICY); setError(null); }} onCancel={() => setEditing(null)} onSave={save} />}
    </div>)}
    {error && <div role="alert" className={notice}>{error} <button type="button" className={quiet} disabled={busy} onClick={() => setReload(n => n + 1)}>Reload</button></div>}
    <p className="px-s2 text-xs text-ink-3">Every change is recorded with who made it and when.</p>
    {chatAvailable && canControl && "chatAgents" in client && <OutsideAgents client={client as DaemonClient} org={state.org_id} actor={state.actor_sub} canControl={canControl} />}
  </section>;
}
