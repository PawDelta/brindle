import { useRef, useState, type FormEvent } from "react";
import type { DaemonClient, OrgSettings } from "../../api/client";
import { plainError } from "../../api/wording";
import { field, h2, main, notice } from "../../components/ui";

type Invite = DaemonClient["inviteOrgMember"];

export function OrgInvite({ client, org }: { client: { inviteOrgMember?: Invite }; org: OrgSettings }) {
  const [email, setEmail] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [result, setResult] = useState<(Awaited<ReturnType<Invite>> & { to: string }) | null>(null);
  const sending = useRef(false);

  async function invite(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (sending.current || !email.trim() || !client.inviteOrgMember) return;
    sending.current = true;
    setBusy(true);
    setError(null);
    try {
      const to = email.trim();
      setResult({ ...await client.inviteOrgMember(org, to), to });
      setEmail("");
    } catch (e) {
      setError(plainError(e));
    } finally {
      sending.current = false;
      setBusy(false);
    }
  }

  return <form aria-label="Invite a teammate" className="flex flex-col gap-s1" onSubmit={invite}>
    <h2 className={h2}>Invite a teammate</h2>
    <div className="flex flex-wrap items-end gap-s1">
      <label className="flex flex-col gap-1 text-sm">Email address
        <input className={`${field} w-72 max-w-full`} type="email" autoComplete="off" required disabled={busy}
          value={email} onChange={e => setEmail(e.target.value)} />
      </label>
      <button type="submit" className={main} disabled={busy || !email.trim()}>{busy ? "Sending…" : "Send invite"}</button>
    </div>
    {error && <p role="alert" className={notice}>{error}</p>}
    {result && <p role="status" className="text-sm">{result.email_sent ? `Invitation emailed to ${result.to}.`
      : result.join_url ? `Invitation for ${result.to} created. Share the link below with them.`
      : `Invitation for ${result.to} created, but not emailed. Send them the command below; it is shown once.`}</p>}
    {result?.join_command && <label className="flex flex-col gap-1 text-sm">Join command
      <input className={field} readOnly value={result.join_command} onFocus={e => e.currentTarget.select()} />
    </label>}
    {result && !result.email_sent && result.join_url && <label className="flex flex-col gap-1 text-sm">Invitation link
      <input className={field} readOnly value={result.join_url} onFocus={e => e.currentTarget.select()} />
    </label>}
  </form>;
}
