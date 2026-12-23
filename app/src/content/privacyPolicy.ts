// Policy text from pawdelta-web's web/app/privacy/page.tsx. Update it with the daemon policy version.
export type PolicyText = string | readonly (string | { text: string; href: string })[];

type PolicyBlock = { paragraph: PolicyText } | { list: readonly PolicyText[] };

type PolicySection = {
  id: string;
  heading: string;
  blocks: readonly PolicyBlock[];
};

export const privacyPolicy: {
  title: string;
  lastUpdated: string;
  version: string;
  webUrl: string;
  introduction: PolicyText;
  sections: readonly PolicySection[];
} = {
  title: "Privacy policy",
  lastUpdated: "December 2, 2026",
  version: "2026-12-02", // Shared telemetry release version from the engine and site contract.
  webUrl: "https://getbrindle.io/privacy/",
  introduction: [
    "What brindle sends to PawDelta, what we keep, and how it's protected. With or without an account, brindle can send an active-install count and, from the desktop app, first-use steps. In the EU/EEA and the UK, you opt in to those first (see ",
    { text: "Active-install count", href: "#active-install" },
    "). Usage counts are on by default outside the EU/EEA and the UK, where you opt in to them separately. When signed in, brindle refreshes the signed license about every ten minutes, naming the agent CLIs you are signed in to. On your machine, the paid plans send counts, keyed hashes, profile and model names, allowlisted synced settings, Enterprise repo owner/name for cost centers, and any org profiles or rule packs an admin publishes. Local sessions do not upload repositories, diffs or commits, but code can reach us in task text, analysis documents, or admin-published profiles and rule packs. Task text and file paths are sent only for the analysis-doc features, whose client switches start off unless you or team/org policy enable them (see ",
    { text: "What the paid plans send", href: "#paid-plans" },
    "). The short version is at the top of ",
    { text: "Security", href: "https://getbrindle.io/security/#sends" },
    ".",
  ],
  sections: [
    {
      id: "free",
      heading: "Free brindle",
      blocks: [
        { paragraph: [
          "With or without an account, the brindle app and command line can each send an ",
          { text: "active-install count", href: "#active-install" },
          " at most once a day. The app can also report its first-use steps. Without an account, the command line can send PawDelta the active-install count, a forget request if you ask brindle to forget the install or turn the count off, a forget request for the old id when it replaces the id after 12 months, if that id was ever sent, and ",
          { text: "usage counts", href: "#usage-counts" },
          " unless you turn them off (in the EU/EEA and the UK, only if you turn them on). It checks PyPI once a day for a newer release (set BRINDLE_NO_UPDATE_CHECK or air-gap mode to stop it), and a native profile that names its model as provider/model fetches the public models.dev catalog once a day. Your agents talk only to the model providers you configure, under those providers' terms.",
        ] },
        { paragraph: [
          "The desktop app signs in with a free account. When signed in with a free account (in the desktop app or the command line), brindle refreshes the signed license about every ten minutes while it runs, naming the agent CLIs this machine is signed in to (see ",
          { text: "Signing in", href: "#signing-in" },
          "). If app update checks are enabled, the app fetches its update feed (latest.json) each time it starts and when you ask from Settings. It fetches the feed from getbrindle.io. The request carries no account or install identifier; we count it as one download-feed hit per day, like any other download. Set \"app_updates\": false (or air-gap mode) in ~/.brindle/config.json to stop the check; BRINDLE_NO_UPDATE_CHECK does not stop it. Updates are verified against a signing key built into the app before they install. The CLI never upgrades itself unless you set \"auto_update\": true.",
        ] },
      ],
    },
    {
      id: "active-install",
      heading: "Active-install count",
      blocks: [
        { paragraph: "To estimate how many people use brindle, the desktop app can send a count when it opens, and the command line can send one when you run a command. Each can send at most once a day per install. The request carries a random 32-character install id made on your machine and kept in ~/.brindle. When available, it includes whether it came from the app or command line, the brindle version, the operating system family (mac, linux, windows or other), whether this is the install’s first day, the days since its first day (0, 1 to 7, 8 to 30, or over 30), and whether you are signed in to a brindle account. Pings that support rolling counts carry the number of days since the install’s previous count from the app or the command line (0 to 31 days by UTC date, 0 meaning one was already counted that day and 31 meaning 31 or more or none yet). That interval carries across a forget request or a yearly install id change, using the counted day kept on your machine. The server keeps no link between the old and new ids. The request excludes your account id, email, repository, path, prompt, code and usage counts. Telemetry uses https_proxy (http_proxy for a plain-HTTP server) or falls back to ALL_PROXY, with exceptions for hosts listed in no_proxy. Brindle accepts these names in upper or lower case and connects to proxies over http://. An invalid or unsupported proxy address prevents the send." },
        { paragraph: "When it starts, the app's background service runs your login shell once. That shell reads your login profile (.zprofile, .profile and similar) and anything the profile sources (for example .bashrc from .bash_profile; fish reads config.fish). The service honours the opt-outs below and these proxy settings from its own environment and from that read, plus any opt-out a command-line run has already remembered. With \"login_shell_env\": \"off\" in ~/.brindle/config.json, nothing is read, and the app's telemetry stays off. If you set an opt-out only in ~/.zshrc, run any brindle command once from a shell that has it, or run brindle privacy off. A proxy set only in ~/.zshrc reaches the command line but not the background service, so set it in your login profile too." },
        { paragraph: "The count is pseudonymous because the id identifies the same installation while the id is in use. Starting with the release that introduced this policy, brindle replaces the id the next time you use brindle after the id reaches 12 months. It also replaces the id when you run brindle privacy off or brindle privacy forget or switch the count off in the app. When the id reaches 12 months and is replaced, brindle queues a forget request if it has tried to send the old id. The debug log uses a separate id that we never link to this one." },
        { paragraph: "For the overall count the server computes a keyed hash of the hour, day, week, month or year with the id in memory, keeps a bucket number from 0 to 65535, and discards the rest. Hourly counts expire after 14 days. The server keeps unique-install estimates by day, week and month for each field value separately. Version estimates are grouped by the surface that sent them (app or command line). The server keeps no estimates for other combinations of values. For each surface it counts released versions by their major.minor.patch part and counts other versions as ‘other’. The server uses the days since the previous count only to update daily totals for rolling 7- and 30-day counts of active installs, and keeps no id with those totals. Its answer tells brindle when the rolling count is confirmed, and brindle updates its record of the previous count only on confirmation. Because those totals hold no id, they can’t be changed for one installation. After a forget request or after you turn the count off, an installation already counted stays in them for up to 7 and 30 days. Each rolling row expires 25 months after the end of its own UTC day, which can be up to 30 days after the ping’s UTC day. The other non-hourly counts and estimates expire after 25 months." },
        { paragraph: "With the count on, the app can report four first-use steps once each with the same install id. The steps are the first time it opens, shows the sign-in screen, completes a sign-in or starts a brindle session. The server keeps unique-install estimates for each step by day, week, month and year for 25 months. PawDelta staff installs send the same requests marked as staff and are excluded from every product figure. Brindle marks a request as staff only if it already has a successful answer from the account server identifying the account as staff." },
        { paragraph: [
          "Where you are decides whether the count starts on. Outside the EU/EEA and the UK, the active-install count and the app's first-use steps are on by default after the notice below. In the EU/EEA and the UK, you opt in: nothing is sent and no install record is created until you turn the count on: by answering y when brindle asks in your terminal, with brindle privacy on, or with Turn on in the app's notice or in Settings › Privacy. Seeing the notice isn't consent. If you say no, the count stays off on that install until you turn it on, even if your region changes. Your other installs aren't affected. Brindle decides the region on your machine, from the system time zone and locale. If it's unclear, brindle treats you as being in a region where you opt in. Brindle doesn't look up where you are from your IP address. ",
          { text: "Usage counts", href: "#usage-counts" },
          " follow the same rule: on by default after the notice, except in the EU/EEA and the UK, where they need their own opt-in.",
        ] },
        { paragraph: "Before any of these counts or steps are sent, brindle shows a short notice linking this page. It shows the notice again when a brindle release updates the policy version. If you saw the notice before brindle asked you to opt in, it asks you once in the terminal, or in the app until you answer. Brindle can send the first count and first-use steps after a random delay. If a first-use step happens with the count on before you see the notice, it waits on your machine until the notice is shown and the delay has passed. Turning the count off deletes unsent steps. The notice counts as seen only when shown in a terminal or in the desktop app. If the Windows app uses an engine running in WSL, the notice is shown in your WSL terminal instead, where you can turn on the active-install count with brindle privacy on and usage counts with brindle usage-stats on. The command line shows and records it only when its standard output and standard error are both terminals. Brindle doesn’t show or record it when it detects a continuous integration (CI) environment or a known coding-agent environment. The command line enforces this itself, from the environment it runs in. The background service accepts requests to record the notice, turn on the active-install count or usage counts, or record consent only from the brindle desktop app. It refuses those requests when it detects a coding agent. The brindle CLI changes the settings locally and refuses agents it can detect. These checks are best effort. An agent can still get around them by hiding how it was started, for example by running the command in the background or using a detached terminal session, SSH or a scheduled job, by running a program that passes itself off as the brindle app, or by editing brindle’s settings file. Internal commands for hooks, the status line, the background service, the MCP server and privacy never trigger a count or first-use step. The only request privacy commands can send is a forget request. When brindle detects a continuous integration (CI) environment, it sends no active-install counts, first-use steps or usage counts. In CI, only an explicit brindle privacy off or brindle privacy forget command can send a forget request." },
        { paragraph: [
          "In the EU/EEA and the UK, our lawful basis for the daily count, first-use steps, install records and usage counts is your consent, which you give by turning each on and can withdraw at any time by turning it off. Elsewhere, it is our legitimate interest in knowing how many installs are in use, which versions and platforms to support, where new installs stop, whether they come back and which features are used. We use a random id and a few coarse values only to produce counts and estimates across installs, without storing your IP address with them or collecting your account identity, email, code or repository. Those estimates are not anonymous for an install whose id is known: someone with our secret key and the install id could test whether it was counted (see ",
          { text: "Install records", href: "#install-records" },
          "). We show you the notice before sending counts, and turning them off does not affect how brindle works.",
        ] },
        { paragraph: "You can object at any time by turning off the count in Settings › Privacy, running brindle privacy off, or setting DO_NOT_TRACK=1 or BRINDLE_NO_ACTIVE_PING=1. Turning it off with the command or in Settings also asks the server to erase the install record if the install has tried to send a count or a first-use step. Air-gap mode in your own settings also stops sending. Brindle remembers both kinds of opt-outs across processes, including the app’s background service, until you explicitly turn the count on with brindle privacy on or the app’s switch." },
        { paragraph: "Air-gap or active_ping: false in a repository’s .brindle config turns off telemetry from that repository and its worktrees, including CLI commands run there and sends the app’s background service makes for it. Before sending telemetry, the service checks every repository it knows. Air-gap in any of them stops all telemetry sends from that service, including the app’s launch count and first-use steps. For a missing repository, such as one on an unmounted drive, the service uses its last air-gap verdict. A repository that does not answer the check can pause all sends from the service. A repository with active_ping: false sends no first-use step for sessions in it. The launch count and other first-use steps have no individual repository context and otherwise follow your user settings and environment opt-outs." },
        { paragraph: "If the background service pauses sending because it could not read your login profile or a repository it knows is air-gapped or isn’t answering, the command line can still send under its own checks. Those checks use your settings, environment opt-outs and the repository you run it in. Turn off the active-install count to stop counts on both." },
      ],
    },
    {
      id: "install-records",
      heading: "Install records",
      blocks: [
        { paragraph: "The server can create one pseudonymous record per new install when it pings on its first day, identified by a keyed hash of the install id. It stores no raw id, account, email or IP address. Someone with both the id and our secret key could find the record and in principle link it to other data carrying that id. We keep the key secret and do not make those links. Someone with access to the installs table who knows roughly when a person installed brindle could narrow their record down to the installs that began in the same week." },
        { paragraph: "The record holds only that hash, the ISO week the install began, flags for use in weeks one, two, four and eight and on a second day, the date of the latest ping up to the end of the eighth week, the staff flag, the expiration time and a random token (rev) that changes on each write to guard concurrent updates. Pings after the eighth week leave the date and expiration time unchanged. The first ping marked as staff sets the staff flag for the lifetime of the record. We use the records only to count how many installs from each starting week return in those weeks. An install is included only once it has pinged on two separate days." },
        { paragraph: "Records expire 25 months after the last ping up to the end of the eighth week, so at most about 27 months after the install began. A daily sweep deletes expired records, and the database’s background deletion typically clears expired rows within a few days. Deleted records can remain in backups for up to 35 days." },
        { paragraph: [
          "To ask for access to your record, email ",
          { text: "support@pawdelta.com", href: "mailto:support@pawdelta.com?subject=brindle%20privacy" },
          ". We need the corresponding install id from ~/.brindle/active-ping.json to find it.",
        ] },
        { paragraph: "To erase your record, run brindle privacy forget. This leaves your count setting as it is. The brindle privacy off command and the Settings switch also request erasure when you turn the count off. Brindle replaces the install id and requests erasure of the old id if the install has tried to send a count or a first-use step with it. If erasure cannot go through, brindle keeps the old id locally and tries again at most once a day on the next app launch or command that can reach the network. Settings shows when a forget request is pending. A pending forget can be sent even with DO_NOT_TRACK or BRINDLE_NO_ACTIVE_PING set. Air-gap mode always blocks it. If the app’s background service can’t read your login profile, so its proxy settings are unknown, a forget you ask for in the app’s Settings waits, Settings says so, and running brindle privacy forget in a terminal sends it. The same happens when reading your login profile is turned off, and when a repository brindle knows doesn’t answer or its settings can’t be read, so whether air-gap mode is on there is unknown. In a continuous integration (CI) job, a waiting forget is sent only when brindle privacy forget or brindle privacy off is run there. Each server accepts at most five forget requests an hour from one address (an IPv6 address by its /64 network) and carries out at most 20 forget requests a day from one sender (an IPv4 address or IPv6 /48 network). The service defers further requests to forget existing records once it has recorded about 10,000 such requests in a day. Requests arriving together can take it slightly past that threshold. Any of these limits can delay a forget until a later day. When the server processes the request, it deletes the record and its usage markers at once. The keyed hash of the old id serves as a tombstone and expires after 42 to 43 days (at the end of the UTC day 42 days later), or after two days if there was no record. Forgetting a record that has already expired deletes it at once. The database typically clears expired tombstones within a few days, and deleted rows may remain in backups for up to 35 days. Tombstones and usage markers live in the site-stats table alongside the website’s counts. Install records have a table of their own. Before sending traffic to a restored installs table, an operator runs scripts/reapply_forgets.py against that table and the current site-stats table to delete records with live tombstones." },
        { paragraph: "In the active-install, first-use and usage estimates, a keyed hash of the install id chooses the bucket each install contributes to. Installs can share buckets. Someone with our secret key and an install id could test whether the id was counted for as long as those estimates are kept, up to 25 months. The estimates retain no install ids, and individual contributions cannot be removed. Past contributions stay until the estimates expire even after a forget request." },
      ],
    },
    {
      id: "usage-counts",
      heading: "Usage counts",
      blocks: [
        { paragraph: "Outside the EU/EEA and the UK, usage reporting is on by default after the notice; you can turn it off in the app's Settings › Privacy or with brindle usage-stats off. In the EU/EEA and the UK, it is off unless you turn it on there or with brindle usage-stats on, separately from the count. A repo's config can force usage counts off for that repo. Turning off the active-install count also turns off usage reporting, including in air-gap mode or with DO_NOT_TRACK=1 or BRINDLE_NO_ACTIVE_PING=1." },
        { paragraph: "When enabled, brindle sends the install id and daily counts of sessions started, workers started, reviews run, branches merged, plans proposed and milestone checks run. It sends at most once a day and each batch can cover up to two days of use. It carries no repository, branch, task, model, profile or text." },
        { paragraph: "The server keeps a daily total per event and a unique-install estimate per event by day, week and month for 25 months, without storing the install id with them. A deduplication marker uses a keyed hash of the install id and the event day. It expires two days after the last UTC day on which counts for that day of use are accepted, about 12 days after that day. The database typically clears expired markers within a few days, and deleted markers can remain in backups for up to 35 days. Turning usage counts off stops sending and deletes the local counts, including counts waiting to be sent." },
        { paragraph: [
          "The active-install, first-use, weekly return and usage figures are advisory estimates from clients that can send without signing in. We use them for product measurement and never for billing, limits or access. The routes require the application/json content type and refuse requests with an Origin or Sec-Fetch-Site header. A shared daily cap of 150,000 sketch writes across per-field, first-use and usage sketches can cause those estimates to undercount on days that reach it. Each server permits 3,000 of those writes a day per sending IP address (an IPv6 address by its /48). A cap of 40,000 updates a day to the daily totals for rolling 7- and 30-day counts can leave that day’s counts out of them; the installation’s next counted request makes up for it, so only a rolling count whose 7 or 30 days end before that next request can undercount. Other daily caps can also cause undercounts. The overall active-install estimates allow 20,000 writes. Usage markers and daily totals allow 20,000 writes, with two writes for each install’s day of use. The service drops further usage batches for that day once the cap is reached. The service also allows 1,000 new install records across all servers, and each server permits five new records per sending IP address per day (an IPv6 address by its /48). New installs beyond those limits get no record and are left out of weekly return counts. Each server counts at most 50 distinct installs per sending IP address or IPv6 /48 each day across active-install, first-use and usage figures. For each per-address daily cap and the per-sender forget cap, each server tracks at most 10,000 sending addresses per day. Once all tracked addresses have reached that cap, the server treats any further address as over the cap for the rest of the day. Each server also accepts at most 60 active-install counts a minute, 30 first-use steps a minute, 10 usage batches a minute and 30 an hour, and five forget requests an hour from one address (an IPv6 address by its /64). The limits that can delay erasure are described under ",
          { text: "Install records", href: "#install-records" },
          ".",
        ] },
        { paragraph: "The internal Usage console displays figures with 1 to 4 contributing installs as <5, even when an event total is higher. Zero contributors appear as 0 when the event total is zero or absent. A positive usage total without a contributor estimate is treated as one contributor. Groups are field values per period (version values per surface), first-use steps per period, cohort counts per starting week and events per day. Missing values are skipped. If exactly one figure in a group qualifies, the remaining figure with the fewest nonzero contributors is also shown as <5 if one exists, even without a displayed total. A cohort return rate is hidden if its numerator or denominator is hidden." },
      ],
    },
    {
      id: "signing-in",
      heading: "Signing in",
      blocks: [
        {
          list: [
            "Sign in from the terminal with brindle account login and approve it in your browser. Credentials go in your OS keychain (macOS Keychain or the Linux Secret Service). Where neither exists, they go in a file only your user can read.",
            "Your plan is a signed license (entitlement) that brindle checks offline. While brindle runs it refreshes the license about every ten minutes so plan and policy changes reach your machine. The refresh sends which agent CLIs this machine is signed in to (names such as claude or codex, never their tokens). An expired license keeps working for a grace period, so a brief outage or a flight doesn't interrupt work.",
            "The license refresh can also report the model IDs available to those agents. PawDelta stores this report on your organization membership so organization admins can see which models members have available to enable.",
            "If you or your org sign in through Google, GitHub or an OIDC identity provider, we keep the provider's name, the opaque subject id it gives us and your email, and nothing else from your profile. With SCIM, your identity provider sends us usernames, display names and group memberships to create and deactivate members and set their roles. Admins can set a member's display name.",
            "Access tokens last 15 minutes, and refresh tokens rotate on every use (30-day token lifetime, up to a 90-day session family). brindle account logout deletes this machine's sign-in and federation credentials and makes a best-effort call to revoke the session on our servers (if you are offline when you log out, revoke the device from your account page or wait for the token to expire). The org's learning key cache, an offline license and the policy cache stay until you remove ~/.brindle/pro.",
          ],
        },
      ],
    },
    {
      id: "paid-plans",
      heading: "What the paid plans send",
      blocks: [
        {
          list: [
            "Hosted learning (Pro and up) sends a summary of each finished task: its kind and size, the profile and weight that ran it, whether it was approved and passed its checks, review rounds, escalations, tokens and time, plus opaque ids for the repo and the task. Each record is logged with your account id and IP address. A finished task also records whether learning made the pick and the relative cost rank of the profile it would otherwise have used, so admins can see what learning gained. A learning record itself never carries task text, prompts, code, file or repo paths, branch names, or a provider or model field (though a profile's name, which is sent as written, often says which model it runs, such as developer-codex). Asking for a suggestion sends the new task's kind, size and weight, with the candidate profile names and their relative cost. The learner runs only on PawDelta's servers, never on your machine.",
            "Learning across your company is off unless an org's owner or admin turns it on. Then that org's learning records, the same ones listed above, are pooled only with the other orgs its owner linked into the same company, never with another company. Profile names are pooled as written, including your own, so give private profiles neutral names. Turning it off stops new contributions. Two aggregates cross customers and carry no text, ids or names: how often a worker profile finishes tasks of each size, and whether tasks that got an analysis brief needed fewer review rounds. Enterprise orgs are left out of the second.",
            "Analysis briefs (Pro and up, with the analysis-docs feature) start off unless you or your team or org policy enable them. With assist on, only a branch review sends the worker's task text together with the branch's changed file paths, so the server can find earlier analysis documents that cover the same files. The server matches that text against an encrypted index and keeps only the ids and topics of the documents it matched, never the task text or the paths. Where policy allows, turn it off with brindle docs off --switch assist. In air-gap mode nothing is sent.",
            "Analysis documents are available on Pro and up with the analysis-docs feature. Library storage on brindle servers and sharing start on for Team and Enterprise organizations. Team admins can turn them off for specific groups. Enterprise admins can turn them off for the whole organization. For other plans, both start off. Agents write a document only when one is requested. A document is a short Markdown analysis (what was built, decisions, how it was verified, open questions) in a folder outside your repo. When enabled, approved plans upload when saved to the library, and branch documents upload when the branch merges, with the branch name and a keyed hash of the repo; the local copy is then deleted. Edits to library documents send drafts before merge, which publish on merge, and shared plans and designs (and later edits to them) reach the library when you share them. Sharing and editing library documents are separate actions from the automatic uploads. These documents are written by agents and can name files, functions and services and quote code, so they can carry parts of your code. Uploaded generated documents have secret-shaped values redacted. Each document is encrypted with its own key under your scope's key (Enterprise can bring its own KMS key). A small Claude model, called through Anthropic's API, reads each document once, subject to a reading budget, to derive its summary, findings and topics, and that reading is stored encrypted too; an Enterprise model route uses your own provider instead. The first upload prints a notice; where policy allows, turn automatic uploads off with brindle docs off (documents then stay on your machine as a local Knowledge source). In air-gap mode nothing is sent. Local Knowledge folders (brindle kb) stay on your machine unless you add one to your library; an imported folder then uploads, skipping files whose name or text looks like a secret or agent instructions, and uploads again when it syncs. Where policy allows, turn that off with brindle docs off --switch import_upload.",
            "Federated cloud credentials (Pro and up): each request for a short-lived AWS, Google Cloud or Azure credential is recorded with your account id, IP address and the cloud, and we keep the network block of the IP you last used so admins are told when a sign-in moves. When an admin tests the setup, the server briefly holds the test credential it receives. Remote shutdown and throttle (Enterprise): when brindle on your machine confirms it stopped, it sends a session name derived from your computer's hostname.",
            "Settings sync (Pro and up) stores the brindle preferences you set for every repo, from a fixed list such as delegation and sidebar position, with your account so they follow you to other machines. It never stores command lists, paths or repo settings.",
            "Repos and agents are identified by keyed hashes (HMAC-SHA256 under a key PawDelta keeps for your organization), not by name. The hashes hide a repo from anyone without that key, including other customers, but PawDelta, which holds the key, could match a hash against a repo it already knows. The exception is on Enterprise with cost centers on, where every team event also carries the origin remote's owner/name so the server can charge it to the right cost center. The name is used for that attribution and is not written to the audit feed (with or without zero_data_retention). A cost-approval request also carries the repo name and the note you type.",
            "Team events (Team and up) add the provider, model and who acted, and with budgets on, the spend per model, so admins can see delegations, reviews, merges and spend in the audit feed, with the member's account id and IP address.",
            "Profile names, organization names, invite emails, CI token names, and any org profiles or rule packs an admin publishes with brindle account org profiles push are sent as you write them. Keep secrets out of them (publishing refuses literal model credentials in env.NAME).",
          ],
        },
      ],
    },
    {
      id: "storage",
      heading: "How it's stored",
      blocks: [
        {
          list: [
            [
              "Everything we store is encrypted at rest under a key we manage in AWS KMS, and every table has point-in-time recovery. Each organization's records are kept under its own id and reachable only by its members (except for the organization summary and owner emails visible in PawDelta's owner console described under ",
              { text: "Who at PawDelta sees it", href: "#staff" },
              ", and pooled learning priors when an owner or admin opts in to company learning across linked orgs). Learning data is also encrypted separately per organization. The API refuses any request that reaches it over plain HTTP, and the site tells browsers to use HTTPS only.",
            ],
            "Secrets such as refresh and CI tokens are stored only as hashes.",
            "Learning data, analysis documents and CI repo knowledge are encrypted again under a separate key whose policy lets only the running service use it. PawDelta staff can't read them without changing that key's policy, or the service's code or permissions, and AWS CloudTrail records each of those changes.",
            "The audit feed is kept for one year. On every plan it records the account id and IP address of sign-ins, token refreshes, license checks and learning records. Sign-in codes and expired sessions are removed automatically.",
            [
              "Your account, organizations, settings and encrypted learning state are kept until you delete them (see ",
              { text: "Your account", href: "#account" },
              "; within learning state, evidence decays with a 60-day half-life, drops negligible entries, and keeps at most 200 repos and 2,000 open tasks per organization). Deleting them removes them right away, except the audit feed and the other records listed under ",
              { text: "Your account", href: "#account" },
              ". The audit feed keeps its entries until they expire and shows a deleted person as \"deleted-user\" and a random-looking id instead of their name or email (an entry recording an invitation keeps the address it was sent to). Revoked sessions expire on their own. Expired records are usually gone within two days, and backups keep deleted data for up to 35 days.",
            ],
            "Org policy is enforced by the brindle client. Pair it with your Git host's branch protection when you need a guarantee that can't be bypassed.",
          ],
        },
      ],
    },
    {
      id: "staff",
      heading: "Who at PawDelta sees it",
      blocks: [
        { paragraph: "To run the service and answer support requests, PawDelta's owner console shows totals (accounts, plans, revenue) and each organization's id, plan, seats, member count, billing status and creation date. To act on an organization, the owner can look it up by its name, its id or an owner's email; that organization's page shows its name and its owners' emails, and no other member's email or name. The owner can change an organization's plan, for example to grant a free upgrade or an Enterprise contract (with its seats, end date and a contract note only the owner sees), set an Enterprise organization's CI limits, and issue an Enterprise organization an offline license. Every change is logged, including in that organization's own audit log. The owner can also mark an account as PawDelta staff. Only a staff account's own brindle then uploads its debug log (paths and messages from that machine, secrets redacted, kept 30 days), which the owner console shows. That flag is logged in PawDelta's own audit, not in the account's org. The console also shows the site's daily view, referrer and download counts, the unique-count estimates described under This website and the active-install count, and PawDelta's AWS bill. Your other data is read only to answer a request you make or when the law requires it." },
      ],
    },
    {
      id: "website",
      heading: "This website",
      blocks: [
        { paragraph: "pawdelta.com keeps daily counts: views of its main sections (home, tempo, brindle), fetches of the brindle install script, downloads of the desktop app and its update feed by file name, the domain of the site that linked you here when your browser sends one (the domain only, never the full address), a ?ref= tag from a short fixed list when a link carries one, and views of each public page by source (that tag or that domain, or neither when no source is sent; links within pawdelta.com are left out of this one). Each is one number per day; views of the main sections and fetches of the install script are also kept as one number per hour and per month." },
        { paragraph: "It also estimates how many different people those numbers represent: unique visitors, unique fetchers of the install script and unique downloaders of the desktop app's installer files per hour, day, week, month and year, unique visitors by source per day and per week (the ?ref= tag, or else a domain from a short fixed list that maps to those same tags, such as reddit.com or news.ycombinator.com; other domains get no count of their own), unique visitors per day for each of those sources on each public page, and signed-in users of the brindle app or command line per hour, day, week, month and year, from sign-ins and token refreshes. To do this the server computes a keyed hash in memory, of the period (the hour, day, week, month or year) together with your IP address and user agent (or, for signed-in users, your account id), keeps only a bucket number from 0 to 65535 taken from that hash, and discards the rest. Because the period is part of the hash, buckets can't be matched from one period to another, and a visitor's bucket isn't tied to an account or a sign-up. These are estimates: people sharing a network may count once, and one person on two devices may count twice." },
        { paragraph: "It sets no cookies for this and writes no IP address, user agent, account id, hash or other identifier to the analytics store (requests still carry the standard headers in memory, used to route them, to skip crawlers and to compute those buckets). Hourly counts and buckets expire after 14 days; other counts and estimates expire after 25 months. The site loads no third-party scripts, fonts or pixels, with one exception: brindle's own sign-up, sign-in, confirm-code and forgot-password pages load Google reCAPTCHA, described next." },
        { paragraph: [
          "brindle's own sign-up, sign-in, confirm-code and forgot-password pages use Google reCAPTCHA to stop automated sign-ups and password guessing. On those pages, and nowhere else on the site, your browser loads a script from Google, which checks your browser, sets Google's own cookies and learns your IP address; Google's ",
          { text: "Privacy Policy", href: "https://policies.google.com/privacy" },
          " and ",
          { text: "Terms of Service", href: "https://policies.google.com/terms" },
          " apply to it. Our server sends Google only the token its widget produced, to check it, and not your email address, your password or your IP address. The sign-in page loads it only when a sign-in needs the check, which is after a failed attempt unless we have set it to ask every time.",
        ] },
        { paragraph: "Signing in to your account sets a session cookie that lasts an hour or until you sign out, plus a cookie holding only \"signed in\" so these pages can show your account button. The sign-in page (Amazon Cognito) sets its own cookies. Its sign-up and password-reset pages may also show a CAPTCHA from AWS WAF, which checks your browser and sets its own cookie, aws-waf-token. Signing in through an identity provider sets a second signed session cookie (your account id, email and which provider) for an hour, and a ten-minute cookie while the sign-in is in progress. Starting an export sets a ten-minute cookie holding only that attempt's id. Signing out clears all of them. brindle's own sign-in pages set three more, none of which holds your email or anything you typed: a random token that guards their forms (one hour), a random token while a sign-up or password reset is in progress (up to an hour), and for 15 minutes after a failed sign-in a cookie holding only \"1\"." },
      ],
    },
    {
      id: "payments",
      heading: "Payments",
      blocks: [
        { paragraph: "Stripe handles checkout and billing. Your card details go to Stripe and never reach PawDelta. We give Stripe your account email, and keep your Stripe customer and subscription ids and your subscription's plan, seats, status and renewal date." },
      ],
    },
    {
      id: "export",
      heading: "Google and Microsoft export",
      blocks: [
        {
          list: [
            "When you export a generated document to Google Docs or Microsoft SharePoint, brindle asks for the least it needs. On the website: the Google Drive drive.file scope (https://www.googleapis.com/auth/drive.file) or the delegated Microsoft Graph Files.ReadWrite.All scope, with no refresh token. In the desktop app: the same Google drive.file scope, and for Microsoft Files.ReadWrite.All plus Sites.Read.All (to list the sites you may export to, so you can pick one) and offline_access; the app also asks Google for an offline grant. Both providers then return a refresh token that the app keeps only in memory for that session, never on disk and never sent to PawDelta; closing the app forgets it.",
            "brindle uses that access only to create the file you chose to export in your Google Drive or SharePoint site. It does not read, modify or delete any other files; in the desktop app it lists your SharePoint sites only to let you choose one.",
            "In the website flow, the OAuth access token is used once in that request to upload the file and is not stored, set as a cookie or logged. In the desktop app, the tokens are kept only in memory and are not written to disk or sent to PawDelta.",
            "An Enterprise admin can connect one team destination (a SharePoint site through an Entra app granted Sites.Selected, or a Google shared drive through a service account). That credential is stored encrypted under the org's document key and used by PawDelta's server to sync shared documents; removing the destination revokes it.",
            "No Google Drive data is read, shared, sold, used for advertising, or used to train AI or machine-learning models.",
            [
              "brindle's use and transfer to any other app of information received from Google APIs will adhere to the ",
              { text: "Google API Services User Data Policy", href: "https://developers.google.com/terms/api-services-user-data-policy" },
              ", including the Limited Use requirements.",
            ],
          ],
        },
      ],
    },
    {
      id: "processors",
      heading: "Who else is involved",
      blocks: [
        { paragraph: "The service runs on Amazon Web Services in the US (us-east-1), which also handles sign-in (Amazon Cognito). Payments go through Stripe, which receives your email, your account id and your org id. Email we send you (invites, spend alerts, a notice if GitHub sign-in is connected to your account automatically, and occasional product updates if you opt in) goes through Google Workspace. Product updates are off unless you choose them, using the switch on your account home page or in your organization's Settings; we keep only your yes or no, when you chose and where, and every one carries an unsubscribe link, so you can unsubscribe anytime. If you sign in with Google, GitHub or your organization's identity provider, that provider tells us your email and an opaque subject id, and we keep both. Each analysis document you upload is read once by a Claude model at Anthropic, subject to a reading budget (an Enterprise model route uses your provider instead). Exports go to Google Drive or Microsoft Graph only when you ask. We don't sell your data or use it for advertising." },
        { paragraph: [
          "Google also provides the reCAPTCHA check on brindle's own sign-up and sign-in pages (see ",
          { text: "This website", href: "#website" },
          "). You can also choose product updates when you create an account there: the box starts unticked, and ticking it is recorded the same way, once you have confirmed your email.",
        ] },
      ],
    },
    {
      id: "account",
      heading: "Your account",
      blocks: [
        { paragraph: [
          "You can delete your account yourself: on your account page choose Delete account and type your email to confirm. That cancels your subscription immediately (not at the end of the billing period), removes you from your organizations, ends every sign-in, and deletes your account, your sign-in with Amazon Cognito, your settings, invites, debug logs and company learning pool. Some records outlive the account: the audit feed keeps its entries until they expire (up to a year) and shows you as \"deleted-user\" with a random-looking id; revoked sign-ins expire within about 90 days; a team org you belonged to keeps your spend totals in its history for up to 24 months; your analysis documents stay in the library until you delete them with brindle docs (do that first); and if you signed in through an identity provider, the link between that identity and your old account stays until we remove it. If you're the only owner of an organization, first make someone else an owner or delete the organization; its owners can delete an organization from its Settings, which cancels its subscription immediately and deletes its records. Stripe keeps its own billing records. For a copy of your data, email ",
          { text: "support@pawdelta.com", href: "mailto:support@pawdelta.com?subject=brindle%20privacy" },
          ". For agents that should never reach us at all, see ",
          { text: "air-gap mode in brindle Enterprise", href: "https://getbrindle.io/enterprise/" },
          ".",
        ] },
      ],
    },
    {
      id: "who-we-are",
      heading: "Who we are",
      blocks: [
        { paragraph: [
          "brindle and pawdelta.com are run by PawDelta LLC. For the account data described on this page, PawDelta LLC decides what is collected and why. Where an organization uses brindle for its members, the organization decides who is a member and what its policy allows. To reach us, email ",
          { text: "support@pawdelta.com", href: "mailto:support@pawdelta.com?subject=brindle%20privacy" },
          ".",
        ] },
      ],
    },
    {
      id: "location",
      heading: "Where your data is kept",
      blocks: [
        { paragraph: "Your data is kept on AWS in the US (us-east-1). If you are in the EU or UK, your data is transferred to the US; ask us for our transfer terms. Enterprise customers can ask for a data processing agreement." },
      ],
    },
    {
      id: "logs",
      heading: "Server logs",
      blocks: [
        { paragraph: "Our application’s request logs keep each request’s IP address, path and status for 90 days. They omit the query string and user agent and mask share-link tokens wherever they appear in a path segment. Paths can include organization, document and account identifiers. The logs do not contain bearer tokens, document text or task text. The logs exclude active-install count, first-use step, usage and forget requests, and never hold the install id. The analytics store holds neither the raw install id nor the IP address. Install records use a keyed hash of the id." },
        { paragraph: "Our lawful basis for logging IP addresses is our legitimate interest in keeping the service secure and investigating abuse. We may derive aggregate country counts later and would update this policy first. Site and brindle counts, including signed-in account estimates, exclude PawDelta’s own networks when we configure them." },
        { paragraph: "The logged address is the one that reached our load balancer, which may belong to a VPN, proxy or shared network. Requests with duplicate forwarding headers are logged with a fixed marker in place of an address. Those lines are excluded from IP lookups. Logs are kept in AWS US East (N. Virginia), region us-east-1. The logs are not sold or shared." },
        { paragraph: ["You can object by emailing ", { text: "support@pawdelta.com", href: "mailto:support@pawdelta.com?subject=brindle%20privacy" }, ". Individual log lines cannot be deleted on request and expire after 90 days. During that time you can ask what the logs hold for an IP address. We provide the lines if you show you controlled the address for the entire period you request. Otherwise we provide only counts (requests per day, without paths or times)."] },
        { paragraph: "Like every request to pawdelta.com, brindle’s requests pass through Amazon’s web firewall (AWS WAF), which keeps a small sample of requests with IP addresses and request headers for up to three hours to spot attacks. The headers can include the user agent and cookies." },
      ],
    },
    {
      id: "rights",
      heading: "Your rights",
      blocks: [
        { paragraph: [
          "You can delete your account yourself (see ",
          { text: "Your account", href: "#account" },
          "). To see, correct or export the data we hold about you, or to object to how we use it, email ",
          { text: "support@pawdelta.com", href: "mailto:support@pawdelta.com?subject=brindle%20privacy" },
          " from the address on your account. Organization admins can remove members and delete the organization from its Settings. brindle is a developer tool and is not directed at children.",
        ] },
      ],
    },
    {
      id: "incidents",
      heading: "If something goes wrong",
      blocks: [
        { paragraph: [
          "If we learn that personal data we hold has been exposed, we will tell the affected account owners and organization owners by email and say what happened and what we are doing about it. To report a vulnerability, see ",
          { text: "Security", href: "https://getbrindle.io/security/#report" },
          ".",
        ] },
      ],
    },
    {
      id: "changes",
      heading: "Changes to this page",
      blocks: [
        { paragraph: "When this page changes in a way that matters, we update the date above, and for material changes affecting active paid subscriptions we email the account owner." },
        { paragraph: "What changed on December 2, 2026: The active-install count can now include the app or command line, version, operating system, whether this is the first day, install age range, whether you're signed in and the days since the install's previous count. The app can report first-use steps, and brindle can send daily usage counts. Installs signed in to a brindle staff account can mark their counts as staff so we can measure our own use separately. Product figures exclude staff and are advisory. The internal Usage console suppresses small figures and can hide a second figure in the same group. An install id is replaced when brindle is next used after 12 months. Pseudonymous install records let us measure weekly returns. They expire 25 months after the last ping up to the end of the install's eighth week, and deleted records can remain in backups for up to 35 days. You can ask brindle to erase a record with brindle privacy forget or by turning the count off with the command or app switch. A tombstone kept for 42 to 43 days lets us remove forgotten records from restored backups before they take traffic. We explain our legitimate interest in the count, first-use steps and records, when settings stop sends, and how to object or ask for access. Outside the EU/EEA and the UK, the count, first-use steps and usage counts are on by default after the notice, on our legitimate interest. In the EU/EEA and the UK, you opt in: they rest on your consent, and nothing is sent and no install record is created until you turn the count on. Brindle decides the region on your machine from the system time zone and locale, treats you as opting in when it's unclear, and doesn't use your IP address to locate you. Usage counts are on by default outside the EU/EEA and the UK and opt-in there. Application logs keep best-effort IP addresses for 90 days for security and abuse investigations. They omit query strings and telemetry requests. Receiving log lines in a lookup requires proof you controlled the address for the full period. AWS WAF keeps a small request sample, including headers, for up to three hours. Site and brindle counts exclude PawDelta's own networks when we configure them. The new policy version shows the privacy notice again in the app and on the command line, and brindle can send its first count and first-use steps after a random delay." },
        { paragraph: "What changed on November 28, 2026: brindle now sends an anonymous active-install count once a day at most: a random install id and nothing else, so we can tell how many people use it. You see a notice before the first one, and you can turn it off. The site's anonymous counts and unique estimates are now also kept per hour, month and year: hourly counts expire after 14 days, and other counts and estimates after 25 months instead of 90 days." },
        { paragraph: "What changed on November 15, 2026: corrected how analysis briefs and documents work: their client switches start off unless you or your team or org policy enable them, and we now say what each sends and when. We also clarified that signed-in Free brindle refreshes its license about every ten minutes, and that local sessions do not upload repositories, diffs or commits although code can reach us in task text, analysis documents, or admin-published profiles and rule packs." },
        { paragraph: "What changed on November 6, 2026: brindle's own sign-up, sign-in, confirm-code and forgot-password pages, where they are in use, load Google reCAPTCHA, which sets Google's own cookies; those pages set three short-lived cookies of their own; and the sign-up page has an unticked box for product update emails." },
        { paragraph: "What changed on November 5, 2026: the website now estimates unique visitors, unique install-script fetchers and unique desktop app downloaders without storing identifiers, and the sign-up and password reset pages may show an AWS WAF CAPTCHA, which sets its own cookie. You can also opt in to occasional brindle product update emails. They are off unless you choose them, and you can unsubscribe anytime." },
        { paragraph: "What changed on November 2, 2026: analysis briefs and documents, federated credentials, the desktop update check, identity-provider sign-in and cookies, the processor list, what account deletion leaves behind, how data is encrypted, and the sections above on who we are, where data is kept, logs, rights and incidents." },
      ],
    },
  ],
};
