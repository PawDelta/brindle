// @vitest-environment node
import { execFileSync, spawnSync as spawnProgram, type SpawnSyncOptionsWithStringEncoding } from "node:child_process";
import { chmodSync, existsSync, mkdirSync, mkdtempSync, readFileSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { delimiter, dirname, join } from "node:path";
import { fileURLToPath } from "node:url";
import { describe, expect, it } from "vitest";
import { gunzipSync } from "node:zlib";

const gate = fileURLToPath(new URL("./publish_gate.sh", import.meta.url));
const retry = fileURLToPath(new URL("./retry.sh", import.meta.url));
const notarizeDmg = fileURLToPath(new URL("./notarize_dmg.sh", import.meta.url));
const packageMacos = fileURLToPath(new URL("./package_macos.sh", import.meta.url));
const buildEngine = fileURLToPath(new URL("./build_engine.sh", import.meta.url));
const workflow = fileURLToPath(new URL("../../.github/workflows/app-release.yml", import.meta.url));
const engineWorkflow = (name: string) => fileURLToPath(new URL(`../../.github/workflows/${name}`, import.meta.url));
const prePush = fileURLToPath(new URL("../../.githooks/pre-push", import.meta.url));

/**
 * The bash these scripts run under, and on Windows the folder of the tools it needs. There it is
 * Git for Windows' own, the one git runs hooks with, found beside git (<Git>/<mingw64|clangarm64>/
 * libexec/git-core → <Git>/usr/bin/bash.exe): a person's PATH need not have it, and System32's
 * bash.exe is WSL's. Not <Git>/bin/bash.exe: that puts Git's tools ahead of the test's fakes.
 */
const [bash, gitTools] = (() => {
  if (process.platform !== "win32") return ["bash", ""];
  let dir = execFileSync("git", ["--exec-path"], { encoding: "utf8" }).trim();
  while (!existsSync(join(dir, "usr", "bin", "bash.exe")) && dirname(dir) !== dir) dir = dirname(dir);
  return [join(dir, "usr", "bin", "bash.exe"), join(dir, "usr", "bin")];
})();

/** node's spawnSync, where "bash" is the bash above, with Git's tools after the PATH it is given. */
function spawnSync(program: string, args: string[], options: SpawnSyncOptionsWithStringEncoding) {
  if (program !== "bash" || !gitTools) return spawnProgram(program === "bash" ? bash : program, args, options);
  const env: Record<string, string | undefined> = { ...(options.env ?? process.env) };
  const names = Object.keys(env).filter((name) => name.toUpperCase() === "PATH");
  const path = env.PATH ?? env[names[0]] ?? "";   // a PATH the test set, over the Path Windows gave
  for (const name of names) delete env[name];
  return spawnProgram(bash, args, { ...options, env: { ...env, PATH: `${path}${delimiter}${gitTools}` } });
}

/**
 * A folder with a stand-in `jq`, for PATH: jq need not be installed (Git for Windows ships none).
 * It takes the forms the release scripts use: `jq -r '.a.b' [file]`, which node answers, and
 * notarize_dmg.sh's `jq -r '.key // empty'` on the fake xcrun's flat answers, which bash answers
 * itself: that one runs at every try, and each process started costs on Windows.
 */
const fakeJq = (() => {
  let bin = "";
  return () => {
    if (bin) return bin;
    bin = mkdtempSync(join(tmpdir(), "jq-"));
    writeFileSync(join(bin, "jq.cjs"), `const filter = process.argv[2];
const form = /^((?:\\.[A-Za-z_]\\w*)+)( \\/\\/ empty)?$/.exec(filter);
if (!form) { console.error("fake jq: no form for " + filter); process.exit(2); }
let value;
try { value = JSON.parse(process.env.JQ_INPUT); } catch { console.error("fake jq: not JSON"); process.exit(5); }
for (const key of form[1].slice(1).split(".")) value = value == null ? null : value[key];
if (value != null) console.log(typeof value === "string" ? value : JSON.stringify(value));
else if (!form[2]) console.log("null");
`);
    writeFileSync(join(bin, "jq"), `#!/usr/bin/env bash
[ "$1" = -r ] && [ $# -ge 2 ] && [ $# -le 3 ] || { echo "fake jq: only jq -r FILTER [FILE]" >&2; exit 2; }
if [ $# = 3 ]; then IFS= read -r -d '' JQ_INPUT < "$3"; else IFS= read -r -d '' JQ_INPUT; fi
if [[ $2 =~ ^\\.([A-Za-z_][A-Za-z0-9_]*)\\ //\\ empty$ ]]; then
  value="\\"\${BASH_REMATCH[1]}\\"[[:space:]]*:[[:space:]]*\\"([^\\"]*)\\""
  if [[ $JQ_INPUT =~ $value ]]; then printf '%s\\n' "\${BASH_REMATCH[1]}"; fi
  exit 0
fi
export JQ_INPUT
exec node "\${0%/*}/jq.cjs" "$2"
`);
    chmodSync(join(bin, "jq"), 0o755);
    return bin;
  };
})();

const ready = { SIGNED: "true", NOTARIZED: "true", ROLE: "arn:aws:iam::1:role/r", BUCKET: "b" };
const branch = { EVENT: "push", REF_TYPE: "branch", REF: "refs/heads/main" };

/** The workflow's job `name`, up to the next job. */
function jobOf(text: string, name: string): string {
  const start = text.indexOf(`\n  ${name}:\n`);
  const next = text.slice(start + 1).search(/\n {2}[a-z-]+:\n/);
  return text.slice(start + 1, next < 0 ? undefined : start + 1 + next);
}

function decide(env: Record<string, string>): { status: number | null; stdout: string } {
  const { GITHUB_OUTPUT: _, ...inherited } = process.env;
  const run = spawnSync("bash", [gate], { env: { ...inherited, ...env }, encoding: "utf8" });
  return { status: run.status, stdout: run.stdout.trim() };
}

describe("app-release publish gate", () => {
  it("isolates staff object writes and OIDC trust from production", () => {
    const template = JSON.parse(readFileSync(new URL("../../deploy/aws/desktop-release.json", import.meta.url), "utf8"));
    const roles = template.Resources;
    const parameters: Record<string, string> = { "AWS::Partition": "aws", "AWS::AccountId": "1", GitHubRepo: "o/r", DownloadsBucket: "b" };
    const resolve = (value: string | { "Fn::Sub": string }) =>
      typeof value === "string" ? value : value["Fn::Sub"].replace(/\$\{([^}]+)\}/g, (_, key: string) => parameters[key] ?? key);
    const trust = (role: string, subject: string) => {
      const statement = roles[role].Properties.AssumeRolePolicyDocument.Statement[0];
      return statement.Action === "sts:AssumeRoleWithWebIdentity"
        && resolve(statement.Principal.Federated) === "arn:aws:iam::1:oidc-provider/token.actions.githubusercontent.com"
        && statement.Condition.StringEquals["token.actions.githubusercontent.com:aud"] === "sts.amazonaws.com"
        && resolve(statement.Condition.StringEquals["token.actions.githubusercontent.com:sub"]) === subject;
    };
    expect(trust("StaffRole", "repo:o/r:environment:desktop-staff-release")).toBe(true);
    expect(trust("ProductionRole", "repo:o/r:environment:desktop-staff-release")).toBe(false);
    expect(trust("ProductionRole", "repo:o/r:environment:desktop-release")).toBe(true);
    expect(trust("StaffRole", "repo:other/r:environment:desktop-staff-release")).toBe(false);
    const permits = (role: string, action: string, key: string) => {
      const statements = roles[role].Properties.Policies[0].PolicyDocument.Statement;
      const matches = statements.filter((s: { Action: string[]; Resource: { "Fn::Sub": string } }) =>
        s.Action.includes(action) && new RegExp(`^${resolve(s.Resource).replace(/[.*+?^${}()|[\]\\]/g, "\\$&").replace(/\\\*/g, ".*")}$`).test(`arn:aws:s3:::b/${key}`));
      return matches.some((s: { Effect: string }) => s.Effect === "Allow")
        && !matches.some((s: { Effect: string }) => s.Effect === "Deny");
    };
    expect(permits("StaffRole", "s3:PutObject", "brindle/downloads/desktop/release/42.1-abc/bundle.dmg")).toBe(true);
    expect(permits("StaffRole", "s3:GetObject", "brindle/downloads/desktop/release/latest.json")).toBe(true);
    for (const key of ["latest.json", "rc/latest.json", "brindle.dmg", "../outside"]) {
      expect(permits("StaffRole", "s3:PutObject", `brindle/downloads/desktop/${key}`), key).toBe(false);
    }
    expect(permits("ProductionRole", "s3:PutObject", "brindle/downloads/desktop/latest.json")).toBe(true);
    expect(permits("ProductionRole", "s3:PutObject", "brindle/downloads/desktop/rc/latest.json")).toBe(true);
    expect(permits("ProductionRole", "s3:PutObject", "brindle/downloads/desktop/release/latest.json")).toBe(false);
    // desktop_publish.py reads back every object it writes, each stable name before replacing it,
    // and each channel's feed before moving it; a feed not yet there answers 403,
    // which it confirms by listing that exact key, under the desktop prefix only.
    for (const key of ["latest.json", "rc/latest.json", "0.7.0/brindle_0.7.0_x64-setup.exe"]) {
      expect(permits("ProductionRole", "s3:GetObject", `brindle/downloads/desktop/${key}`), key).toBe(true);
    }
    expect(permits("ProductionRole", "s3:GetObject", "brindle/other/secret.json")).toBe(false);
    const statements = roles.ProductionRole.Properties.Policies[0].PolicyDocument.Statement;
    const listing = statements.filter((s: { Action: string[] }) => s.Action.includes("s3:ListBucket"));
    expect(listing).toEqual([expect.objectContaining({
      Effect: "Allow", Condition: { StringLike: { "s3:prefix": ["brindle/downloads/desktop/*"] } } })]);
    expect(resolve(listing[0].Resource)).toBe("arn:aws:s3:::b");
  });
  it.each(["release-publish", "desktop-publish"])("preserves each %s attempt's artifact after a later S3 failure", (jobName) => {
    const publish = jobOf(readFileSync(workflow, "utf8"), jobName);
    const artifact = publish.match(/name: (brindle-desktop-.*)/)?.[1] ?? "";
    const names = [1, 2].map((attempt) => artifact.replace("${{ github.run_attempt }}", String(attempt)));
    expect(new Set(names).size).toBe(2);
  });
  it.each<[string, Record<string, string>, string, number?]>([
    ["a pushed tag, signed, notarized, bucket set", { EVENT: "push", REF_TYPE: "tag", ...ready }, "go=true"],
    ["a manual run on a branch", { EVENT: "workflow_dispatch", REF_TYPE: "branch", ...ready }, "go=false"],
    ["a manual run on an existing tag", { EVENT: "workflow_dispatch", REF_TYPE: "tag", ...ready }, "go=false"],
    ["the nightly job", { EVENT: "schedule", REF_TYPE: "branch", ...ready }, "go=false"],
    ["a pushed tag, unsigned", { EVENT: "push", REF_TYPE: "tag", ...ready, SIGNED: "false" }, "go=false"],
    ["a pushed tag, not notarized", { EVENT: "push", REF_TYPE: "tag", ...ready, NOTARIZED: "false" }, "go=false"],
    ["a pushed tag, no role", { EVENT: "push", REF_TYPE: "tag", ...ready, ROLE: "" }, "::error::", 1],
    ["a pushed tag, no bucket", { EVENT: "push", REF_TYPE: "tag", ...ready, BUCKET: "" }, "::error::", 1],
    ["Linux: a pushed tag, nothing to sign", { PLATFORM: "linux", EVENT: "push", REF_TYPE: "tag", ROLE: "r", BUCKET: "b" }, "go=true"],
    ["Linux: a manual run on an existing tag", { PLATFORM: "linux", EVENT: "workflow_dispatch", REF_TYPE: "tag", ROLE: "r", BUCKET: "b" }, "go=false"],
    ["staff build: a push of main", { CHANNEL: "release", ...branch, ...ready }, "go=true", 0],
    ["staff main push missing bucket", { CHANNEL: "release", ...branch, ...ready, BUCKET: "" }, "::error::", 1],
    ["dispatch missing both", { EVENT: "workflow_dispatch", REF_TYPE: "branch", ROLE: "", BUCKET: "" }, "go=false", 0],
    ["staff build: a manual run on it", { CHANNEL: "release", ...branch, EVENT: "workflow_dispatch", ...ready }, "go=false"],
    ["staff build: a tag", { CHANNEL: "release", EVENT: "push", REF_TYPE: "tag", REF: "refs/tags/app-v0.2.0", ...ready }, "go=false"],
    ["staff build: another branch (the old release/desktop)", { CHANNEL: "release", ...branch, REF: "refs/heads/release/desktop", ...ready }, "go=false"],
    ["staff build: unsigned", { CHANNEL: "release", ...branch, ...ready, SIGNED: "false" }, "go=false"],
    ["Windows: a pushed tag, signature verified", { PLATFORM: "windows", EVENT: "push", REF_TYPE: "tag", SIGNED: "true", ROLE: "r", BUCKET: "b" }, "go=true"],
    ["Windows: a pushed tag, unsigned", { PLATFORM: "windows", EVENT: "push", REF_TYPE: "tag", SIGNED: "", ROLE: "r", BUCKET: "b" }, "go=false"],
  ])("%s: %s", (_case, env, expected, status) => {
    const result = decide(env);
    if (expected === "::error::") {
      expect(result.status).toBe(1);
      expect(result.stdout).toContain("::error::");
    } else {
      expect(result.status).toBe(status ?? 0);
      expect(result.stdout.split("\n").at(-1)).toBe(expected);
    }
  });

  it("guards every AWS step of the publishing jobs with the push event and the gate, and feeds each gate the event", () => {
    const text = readFileSync(workflow, "utf8");
    const guard = "if: github.event_name == 'push' && steps.publish.outputs.go == 'true'";
    const aws = text.split(/\n(?= {6}- )/).filter((step) => /\baws (s3|s3api|sts) /.test(step));
    expect(aws.length).toBeGreaterThan(0);
    for (const step of aws) expect(step.split("\n").slice(0, 2).join("\n"), step.split("\n")[0]).toContain(guard);
    for (const name of ["desktop-publish", "release-publish"]) {
      expect(jobOf(text, name), name).toContain("EVENT: ${{ github.event_name }}");
      expect(jobOf(text, name), name).toContain("run: bash app/scripts/publish_gate.sh");
    }
    // The builds hand over and publish nothing: a tag's one writer is desktop-publish.
    for (const name of ["macos", "linux", "windows"]) {
      expect(jobOf(text, name), name).not.toMatch(/run: bash app\/scripts\/publish_gate\.sh|\baws (s3|s3api|sts) |AWS_DESKTOP_RELEASE_ROLE_ARN/);
    }
  });

  it("builds both Mac architectures on Apple Silicon and publishes only after both, with one bundle each in latest.json", () => {
    const text = readFileSync(workflow, "utf8");
    expect(text).not.toContain("universal-apple-darwin");
    // Releases build both Macs; a staff build (staff-identity ran) builds Apple Silicon only.
    expect(text).toContain(`arch: \${{ fromJSON(needs.staff-identity.result == 'success' && '["aarch64"]' || '["aarch64","x86_64"]') }}`);
    expect(text).toContain("TARGET: ${{ matrix.arch }}-apple-darwin");
    expect(text).toMatch(/name: macos \(\$\{\{ matrix\.arch \}\}\)\n[\s\S]*?runs-on: macos-latest\n/);
    const publish = jobOf(text, "desktop-publish");
    // The one writer of latest.json waits for every build (scripts/desktop_manifest.py builds it).
    expect(publish).toContain("    needs: [release-gate, staff-gate, macos, linux, windows]\n");
    expect(publish).toContain("python3 scripts/desktop_manifest.py");
    const build = text.slice(text.indexOf("\n  macos:\n"), text.indexOf("\n  desktop-publish:\n"));
    expect(build).not.toContain("publish_gate.sh");
    expect(build).toContain('run: bash app/scripts/notarize_dmg.sh "$DMG"');
    expect(build).toContain("assess app -t exec \"$APP\"");
    expect(build).toContain("assess DMG -t open --context context:primary-signature \"$DMG\"");
  });

  it("separates staff and production environments, keeps the schedule on nightly, and a release candidate off latest.json", () => {
    const text = readFileSync(workflow, "utf8");
    expect(text).toMatch(/^\s+schedule:/m);
    const env = "environment: ${{ github.event_name == 'push' && 'desktop-release' || '' }}";
    const job = (name: string) => {
      const start = text.indexOf(`\n  ${name}:\n`);
      return text.slice(start + 1, text.indexOf("\n  ", text.indexOf("steps:", start)));
    };
    expect(job("desktop-publish")).toContain(env);
    // Linux hands over and reads no secrets: no credential environment.
    expect(job("linux")).not.toContain("environment:");
    for (const name of ["macos", "windows"]) {
      expect(job(name), name).toContain("(github.ref_type == 'tag' && 'desktop-release' || 'desktop-staff-release')");
    }
    const staff = jobOf(text, "release-publish");
    expect(staff).toContain("environment: desktop-staff-release\n");
    expect(staff).not.toContain("secrets.AWS_DESKTOP_RELEASE_ROLE_ARN");
    expect(staff).toContain("ROLE: ${{ secrets.AWS_DESKTOP_STAFF_RELEASE_ROLE_ARN }}");
    expect(staff).toContain("ROLE_ARN: ${{ secrets.AWS_DESKTOP_STAFF_RELEASE_ROLE_ARN }}");
    // The macos job's updater key: production for a tag, the staff key (never production) for a release-branch build.
    const keyCheck = text.slice(text.indexOf('production="$(jq'), text.indexOf("fi\n", text.indexOf("::error::the TAURI_UPDATER_PUBKEY")) + 2);
    const conf = readFileSync(new URL("../src-tauri/tauri.conf.json", import.meta.url), "utf8");
    const production: string = JSON.parse(conf).plugins.updater.pubkey;
    const staffPub = readFileSync(new URL("../src-tauri/staff-updater.pub", import.meta.url), "utf8");
    const updaterKey = (env: Record<string, string>, staffFile: string) => {
      const dir = mkdtempSync(join(tmpdir(), "pubkey-"));
      mkdirSync(join(dir, "app/src-tauri"), { recursive: true });
      writeFileSync(join(dir, "app/src-tauri/tauri.conf.json"), conf);
      writeFileSync(join(dir, "app/src-tauri/staff-updater.pub"), staffFile);
      const run = spawnSync("bash", ["-c", `${keyCheck}\necho "$pubkey"`], { cwd: dir, env: { PATH: `${fakeJq()}${delimiter}${process.env.PATH ?? ""}`, ...env }, encoding: "utf8" });
      return run.status === 0 ? run.stdout.trim() : null;
    };
    const branchBuild = { RELEASE_VERSION: "0.2.0+release.5.abc" };
    const keys: [Record<string, string>, string, string | null][] = [
      [{}, staffPub, production],
      [{ TAURI_UPDATER_PUBKEY: staffPub.trim() }, staffPub, null],
      [branchBuild, staffPub, staffPub.trim()],
      [{ ...branchBuild, TAURI_UPDATER_PUBKEY: production }, staffPub, null],
      [branchBuild, production, null],
    ];
    for (const [env, staffFile, key] of keys) expect(updaterKey(env, staffFile), JSON.stringify(env)).toBe(key);
    // A scheduled run builds no release (and so signs and publishes nothing): only the nightly smoke runs.
    // A release-branch push builds the Apple Silicon Mac and Windows at once, and publishes them only from release-publish, past staff-gate's go.
    // A pushed tag builds only past release-gate: its commit on main, approved in the secret-free release-gate environment.
    const release = "(github.event_name == 'push' && github.ref_type == 'tag' && needs.release-gate.result == 'success') || (github.event_name == 'workflow_dispatch' && !inputs.nightly)";
    for (const name of ["macos", "desktop-publish", "linux", "windows"]) {
      expect(job(name), name).toContain(release.split(" || ")[0].slice(0, -1));
      expect(job(name), name).toMatch(/\n {4}needs: (release-gate|\[.*\brelease-gate\b.*\])\n/);
    }
    expect(job("release-gate")).toContain("if: github.event_name == 'push' && github.ref_type == 'tag'\n");
    // On a partial re-run GitHub can carry forward auto=true from the first attempt.
    expect(job("release-gate")).toContain("environment: ${{ (github.run_attempt != '1' || needs.rc-automation.outputs.auto != 'true') && 'release-gate' || '' }}\n");
    expect(jobOf(text, "release-gate")).toContain('git merge-base --is-ancestor "$GITHUB_SHA" origin/main');
    expect(job("linux")).toContain(release);
    for (const name of ["macos", "windows"]) {
      expect(job(name), name).toContain("|| needs.staff-identity.result == 'success')");
      expect(job(name), name).toContain("    needs: [staff-identity, release-gate]\n");
    }
    expect(job("release-publish")).toContain("needs.staff-gate.outputs.go == 'true'");
    expect(job("staff-identity")).toContain("if: github.event_name == 'push' && github.ref == 'refs/heads/main'");
    expect(job("staff-gate")).toContain("&& github.event_name == 'push' && github.ref == 'refs/heads/main'");
    expect(job("nightly")).toContain("if: github.event_name == 'schedule' || (github.event_name == 'workflow_dispatch' && inputs.nightly)");
    expect(text).toContain('[ "$REF_NAME" != "app-v$version" ]');
    const channel = text.match(/^\s+(case "\$version" in .*esac)$/m)?.[1] ?? "";
    expect(channel).not.toBe("");
    const pathOf = (version: string) =>
      spawnSync("bash", ["-c", `version=${version}; ${channel}; echo "$rc $path"`], { encoding: "utf8" }).stdout.trim();
    expect(pathOf("0.2.0")).toBe("false 0.2.0");
    expect(pathOf("0.2.0-rc.1")).toBe("true rc/0.2.0-rc.1");
    // A release candidate's manifest stays in its own directory; the publish follows the plan, whose
    // order (rc/<version>/latest.json then rc/latest.json, never latest.json) tests/test_desktop_release_gate.py checks.
    expect(text).toContain('[ "$RC" != true ] || manifest="$dir/$VERSION/latest.json"');
    const publish = text.slice(text.indexOf("- name: Publish to getbrindle.io/downloads/desktop/"));
    expect(publish).toContain('python3 scripts/desktop_publish.py publish --plan "$PLAN" --bucket "$BUCKET"');
    // A release-branch build writes its own directory, then only release/latest.json, conditionally.
    const branchPublish = jobOf(text, "release-publish");
    expect(branchPublish).not.toMatch(/\$dest|\/rc\/|brindle\.dmg/);
    expect(branchPublish).toContain('key="$S3_PREFIX/release/latest.json"');
    expect(branchPublish.indexOf("aws s3 cp --recursive")).toBeLessThan(branchPublish.indexOf("aws s3api put-object"));
    expect(branchPublish).toContain('--cache-control no-cache --content-type application/json "${condition[@]}"');
  });

  it("gates the job that can mint the RC App token", () => {
    const tagger = jobOf(readFileSync(engineWorkflow("app-auto-rc.yml"), "utf8"), "tag");
    expect(tagger).toMatch(/\n    environment: [^\n]+\n/);
    expect(tagger).toContain("secrets.DESKTOP_RC_APP_PRIVATE_KEY");
  });

  it("keeps app tags away from the engine's PyPI release and app changes out of the engine's CI", () => {
    // No GitHub Release for an app tag, and publish.yml (on release: published) skips any tag but v*.
    expect(readFileSync(workflow, "utf8")).not.toMatch(/contents: write|gh release/);
    const publish = readFileSync(engineWorkflow("publish.yml"), "utf8");
    const jobs = publish.slice(publish.indexOf("\njobs:\n")).split("\n").filter((line) => /^ {2}[a-z-]+:$/.test(line));
    // A job switched off (`if: false`, the deploy templates until brindle CI launches) runs for no tag at all.
    const guards = publish.split(/\n {4}if: (?:startsWith\(github\.event\.release\.tag_name, 'v'\)|false)\n/).length - 1;
    expect(jobs.length).toBeGreaterThan(0);
    expect(guards).toBe(jobs.length);
    const ci = readFileSync(engineWorkflow("ci.yml"), "utf8");
    expect(ci).toMatch(/paths-ignore: \[[^\]]*"app\/\*\*"/);
    expect(ci).toMatch(/\*\.md\|docs\/\*\|[^)]*\|app\/\*\) ;;/);
  });

  it("has the versioned pre-push hook refuse an app-v* tag or release/desktop unless BRINDLE_RELEASE_TAG_OK=1", () => {
    const sha = "a".repeat(40);
    const push = (ref: string, env: Record<string, string>) =>
      spawnSync("bash", [prePush], {
        input: `${ref} ${sha} ${ref} ${"0".repeat(40)}\n`,
        env: { ...process.env, BRINDLE_RELEASE_TAG_OK: "", SKIP_LOCAL_CI: "1", ...env },
        encoding: "utf8",
      });
    expect(push("refs/tags/app-v0.2.0-rc.1", {}).status).toBe(1);
    expect(push("refs/tags/app-v0.2.0-rc.1", { BRINDLE_RELEASE_TAG_OK: "1" }).status).toBe(0);
    expect(push("refs/tags/v0.4.5", {}).status).toBe(0);
    expect(push("refs/heads/release/desktop", {}).status).toBe(1);
    expect(push("refs/heads/release/desktop", { BRINDLE_RELEASE_TAG_OK: "1" }).status).toBe(0);
    expect(push("refs/heads/release/desktop-notes", {}).status).toBe(0);
  });
});

describe("app-release retries (app/docs/release-failures.md)", () => {
  /** retry.sh running a command that fails until its `succeedAt`th run (never, when 0) with `code`. */
  function retried(args: string[], succeedAt: number, code = 7) {
    const dir = mkdtempSync(join(tmpdir(), "retry-"));
    const count = join(dir, "count");
    const cmd = `n=$(( $(cat '${count}' 2>/dev/null || echo 0) + 1 )); echo $n > '${count}'; [ ${succeedAt} != 0 ] && [ $n -ge ${succeedAt} ] || exit ${code}`;
    const run = spawnSync("bash", [retry, ...args, "-d", "0", "bash", "-c", cmd], { encoding: "utf8" });
    return { status: run.status, runs: Number(readFileSync(count, "utf8")), out: run.stdout };
  }

  it("retry.sh runs a failing command again until it succeeds, and fails as its last try did", () => {
    expect(retried(["-n", "3"], 1)).toMatchObject({ status: 0, runs: 1, out: "" });
    const flaky = retried(["-n", "3"], 3);
    expect(flaky).toMatchObject({ status: 0, runs: 3 });
    expect(flaky.out).toContain("::warning::bash failed (exit 7, try 1 of 3)");
    const broken = retried(["-n", "2"], 0, 68);
    expect(broken).toMatchObject({ status: 68, runs: 2 });
    expect(broken.out).toContain("::error::bash failed 2 times (last exit 68)");
  });

  /**
   * notarize_dmg.sh against a fake xcrun: the first `submitFails` uploads and `stapleFails` staples fail as a
   * dropped connection does, and each `notarytool wait` answers the next of `waits` ("none": no answer at all).
   */
  function notarize(opts: { submitFails?: number; waits?: string[]; stapleFails?: number; stapleOnly?: boolean; packageAfter?: boolean; env?: Record<string, string> }) {
    const fake = mkdtempSync(join(tmpdir(), "notarize-"));
    const script = (name: string, body: string) => {
      writeFileSync(join(fake, name), `#!/usr/bin/env bash\n${body}\n`);
      chmodSync(join(fake, name), 0o755);
    };
    script("codesign", 'echo "codesign $*" >> "$FAKE/calls"');
    script("mktemp", 'mkdir -p "$FAKE/package"; echo "$FAKE/package"');
    script("hdiutil", `echo "hdiutil $*" >> "$FAKE/calls"
if [ "$1" = create ]; then
  [ "$(cat "$PACKAGE_CONTENTS/brindle.app/ticket")" = stapled ] || exit 1
  touch "\${@: -1}"
fi`);
    script("ditto", 'mkdir -p "$2"; cp -R "$1/." "$2/"');
    script("tauri", 'echo "tauri $*" >> "$FAKE/calls"; touch "\${@: -1}.sig"');
    script(
      "xcrun",
      `echo "$*" >> "$FAKE/calls"
# Counted with bash builtins alone: each process started costs on Windows.
count() { counted=0; [ ! -f "$FAKE/$1" ] || read -r counted < "$FAKE/$1"; counted=$((counted + 1)); echo $counted > "$FAKE/$1"; }
case "$1 $2" in
  "notarytool submit") count submit; [ "$counted" -gt "$SUBMIT_FAILS" ] || { echo "The network connection was lost." >&2; exit 1; }
    echo '{"id": "sub-1", "message": "Successfully uploaded file"}' ;;
  "notarytool wait") count wait; IFS=, read -r -a waits <<< "$WAITS"; s="\${waits[counted - 1]}"
    [ "$s" != none ] || { echo "The network connection was lost." >&2; exit 1; }
    echo "{\\"id\\": \\"$3\\", \\"status\\": \\"$s\\"}" ;;
  "notarytool log") echo "the log of $3" ;;
  "stapler staple") count staple; [ "$counted" -gt "$STAPLE_FAILS" ] || { echo "The staple and validate action failed! Error 68." >&2; exit 68; }
    if [ -d "$3" ]; then echo stapled > "$3/ticket"; fi ;;
esac`,
    );
    const env = {
      ...process.env,
      PATH: [fake, fakeJq(), process.env.PATH].join(delimiter),
      FAKE: fake,
      SUBMIT_FAILS: String(opts.submitFails ?? 0),
      WAITS: (opts.waits ?? ["Accepted"]).join(","),
      STAPLE_FAILS: String(opts.stapleFails ?? 0),
      NOTARY_PAUSE: "0",
      STAPLE_PAUSE: "0",
      STAPLE_TRIES: "5",
      APPLE_API_KEY_PATH: "/k/AuthKey_K.p8",
      APPLE_API_KEY: "K",
      APPLE_API_ISSUER: "I",
      APPLE_ID: "",
      APPLE_PASSWORD: "",
      APPLE_TEAM_ID: "",
      ...opts.env,
    };
    const app = join(fake, "brindle.app");
    mkdirSync(app);
    writeFileSync(join(app, "ticket"), "unstapled");
    const bundle = join(fake, "bundle");
    mkdirSync(join(bundle, "macos"), { recursive: true });
    const run = spawnSync("bash", ["-c", 'bash "$1" "${@:2}" && if [ "$PACKAGE_AFTER" = true ]; then bash "$PACKAGE_SCRIPT"; fi',
      "test", notarizeDmg, ...(opts.stapleOnly ? ["--staple-only", app] : ["/out/brindle_0.1.0_x86_64.dmg"])], {
      env: { ...env, PACKAGE_AFTER: String(opts.packageAfter ?? false), PACKAGE_SCRIPT: packageMacos,
        APP: app, BUNDLE: bundle, DMG: join(fake, "release.dmg"), VERSION: "0.1.0", UPDATER: "true",
        APPLE_SIGNING_IDENTITY: "Developer ID", TAURI_CLI: join(fake, "tauri"),
        RUNNER_TEMP: fake, PACKAGE_CONTENTS: join(fake, "package/contents") }, encoding: "utf8",
    });
    let calls: string[] = [];
    try {
      calls = readFileSync(join(fake, "calls"), "utf8").trim().split("\n");
    } catch {}
    const of = (what: string) => calls.filter((c) => c.startsWith(what));
    const archive = opts.packageAfter && run.status === 0
      ? gunzipSync(readFileSync(join(bundle, "macos/brindle.app.tar.gz"))).toString() : "";
    return { status: run.status, out: run.stdout + run.stderr, calls, of, archive };
  }

  it("notarizes and staples the DMG through dropped connections at every call to Apple", () => {
    const run = notarize({ submitFails: 2, waits: ["none", "In Progress", "Accepted"], stapleFails: 3 });
    expect(run.status, run.out).toBe(0);
    expect(run.of("notarytool submit")).toHaveLength(3);
    expect(run.of("notarytool wait")).toHaveLength(3);
    expect(run.of("notarytool wait sub-1 ")).toHaveLength(3);
    expect(run.of("stapler staple /out/brindle_0.1.0_x86_64.dmg")).toHaveLength(4);
    expect(run.of("stapler validate /out/brindle_0.1.0_x86_64.dmg")).toHaveLength(1);
    expect(run.of("notarytool submit")[0]).toContain("--key /k/AuthKey_K.p8 --key-id K --issuer I");
  });

  // Each test runs the scripts once: on Windows every process they start is slow.
  it("staples an accepted app through dropped connections, then packages and signs it", () => {
    const recovered = notarize({ stapleOnly: true, stapleFails: 2, packageAfter: true,
      env: { APPLE_API_KEY_PATH: "", APPLE_API_KEY: "", APPLE_API_ISSUER: "" } });
    expect(recovered.status, recovered.out).toBe(0);
    expect(recovered.of("notarytool")).toHaveLength(0);
    expect(recovered.of("stapler staple")).toHaveLength(3);
    expect(recovered.of("hdiutil create")).toHaveLength(1);
    expect(recovered.archive).toContain("stapled\n");
    expect(recovered.archive).not.toContain("unstapled");
    expect(recovered.of("tauri signer sign --app-version 0.1.0")).toHaveLength(1);
    expect(recovered.calls.findIndex(c => c.startsWith("hdiutil create")))
      .toBeGreaterThan(recovered.calls.findIndex(c => c.startsWith("stapler validate")));
  });

  it("fails at once, with Apple's log, when Apple rejects the DMG", () => {
    const run = notarize({ waits: ["Invalid"] });
    expect(run.status).toBe(1);
    expect(run.out).toContain("::error::notarization of brindle_0.1.0_x86_64.dmg ended 'Invalid'");
    expect(run.out).toContain("the log of sub-1");
    expect(run.of("notarytool wait")).toHaveLength(1);
    expect(run.of("stapler")).toHaveLength(0);
  });

  it("gives up after its tries when Apple never takes the upload", () => {
    const submit = notarize({ submitFails: 99, env: { NOTARY_TRIES: "4" } });
    expect(submit.status).toBe(1);
    expect(submit.of("notarytool submit")).toHaveLength(4);
    expect(submit.of("notarytool wait")).toHaveLength(0);
  });

  it("gives up after its tries when Apple never answers, and staples nothing", () => {
    const wait = notarize({ waits: ["none", "none", "none", "none", "none"] });
    expect(wait.status).toBe(1);
    expect(wait.of("notarytool wait")).toHaveLength(5);
    expect(wait.of("stapler")).toHaveLength(0);
  });

  it("gives up after its tries when the DMG's ticket never staples", () => {
    const staple = notarize({ stapleFails: 99 });
    expect(staple.status).toBe(1);
    expect(staple.of("stapler staple")).toHaveLength(5);
  });

  it("packages nothing when the app's ticket never staples", () => {
    const app = notarize({ stapleOnly: true, stapleFails: 99, packageAfter: true,
      env: { APPLE_API_KEY_PATH: "", APPLE_API_KEY: "", APPLE_API_ISSUER: "" } });
    expect(app.status).toBe(1);
    expect(app.of("stapler staple")).toHaveLength(5);
    expect(app.of("notarytool")).toHaveLength(0);
    expect(app.of("hdiutil create")).toHaveLength(0);
  });

  it("notarizes with an Apple ID instead of an API key", () => {
    const id = notarize({ env: { APPLE_API_KEY_PATH: "", APPLE_ID: "a@b", APPLE_PASSWORD: "p", APPLE_TEAM_ID: "T" } });
    expect(id.status).toBe(0);
    expect(id.of("notarytool submit")[0]).toContain("--apple-id a@b --password p --team-id T");
  });

  it("puts every download and every call to Apple in the workflow through a retry", () => {
    const text = readFileSync(workflow, "utf8");
    const lines = text.split("\n");
    const network = /rustup (toolchain install|target add)|npm --prefix app (ci|run tauri)|npx tauri build|apt-get (update|install)|brew install|uv tool install/;
    const found = lines.filter((line) => network.test(line) && !line.trim().startsWith("#"));
    expect(found.length).toBeGreaterThanOrEqual(12);
    for (const line of found) expect(line, line.trim()).toMatch(/bash (app\/)?scripts\/retry\.sh /);
    // Apple: notarytool only through notarize_dmg.sh, each stapler call and spctl in a retry loop.
    expect(lines.filter((line) => line.includes("notarytool") && !line.trim().startsWith("#"))).toEqual([]);
    const step = (name: string) => text.slice(text.indexOf(`- name: ${name}\n`), text.indexOf("\n      - ", text.indexOf(`- name: ${name}\n`) + 1));
    expect(step("Staple the app")).toContain('bash app/scripts/notarize_dmg.sh --staple-only "$APP"');
    expect(step("Gatekeeper")).toMatch(/for attempt in 1 2 3; do\n\s+out="\$\(spctl -a -vvv/);
    expect(step("Gatekeeper")).toMatch(/for attempt in 1 2 3 4 5; do\n\s+if xcrun stapler validate "\$APP"/);
    for (const curl of lines.filter((line) => /\bcurl /.test(line))) expect(curl).toContain("--retry 5 --retry-all-errors");
    expect(text).toContain("AWS_RETRY_MODE: adaptive");
    // The engine's downloads and its timestamped signatures.
    const engine = readFileSync(buildEngine, "utf8");
    expect(engine).toContain('curl -fsSL --retry 5 --retry-delay 5 --retry-all-errors -o "$file.part" "$url"');
    expect(engine).toMatch(/for attempt in 1 2 3 4 5; do\n\s+out="\$\(codesign --force --options runtime "\$ts"/);
  });
});
