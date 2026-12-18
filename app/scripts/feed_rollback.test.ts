// @vitest-environment node
import { execFileSync } from "node:child_process";
import { createHash, generateKeyPairSync, sign, type KeyObject } from "node:crypto";
import { copyFileSync, mkdirSync, mkdtempSync, readFileSync, renameSync, rmSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { describe, expect, it } from "vitest";
import { rollbackManifest } from "./feed_rollback.mjs";

const b64 = (bytes: Buffer | string) => Buffer.from(bytes).toString("base64");

/* A minisign key as Tauri holds it: the public key file, base64 (tauri.conf.json's pubkey). */
function minisignKey(id: number) {
  const { publicKey, privateKey } = generateKeyPairSync("ed25519");
  const raw = Buffer.from(publicKey.export({ format: "jwk" }).x!, "base64url");
  const keyId = Buffer.alloc(8, id);
  const pubkey = b64(`untrusted comment: minisign public key\n${b64(Buffer.concat([Buffer.from("Ed"), keyId, raw]))}\n`);
  return { pubkey, keyId, privateKey };
}

/* A prehashed ("ED") minisign signature of `bytes`, base64 as a .sig holds it. */
function minisignSig(key: { keyId: Buffer; privateKey: KeyObject }, bytes: Buffer): string {
  const sig = sign(null, createHash("blake2b512").update(bytes).digest(), key.privateKey);
  const trusted = "timestamp:1\tfile:bundle.app.tar.gz";
  const global = sign(null, Buffer.concat([sig, Buffer.from(trusted)]), key.privateKey);
  const line = b64(Buffer.concat([Buffer.from("ED"), key.keyId, sig]));
  return b64(`untrusted comment: signature from tauri secret key\n${line}\ntrusted comment: ${trusted}\n${b64(global)}\n`);
}

const SITE = "https://getbrindle.io/downloads/desktop";

/* Release `version` as published: both updater bundles and their .sig, signed by `signer`. */
function published(version: string, signer: ReturnType<typeof minisignKey>, tamper = false): string {
  const dir = mkdtempSync(join(tmpdir(), "feed-rollback-"));
  writeFileSync(join(dir, "current.json"), JSON.stringify({ version: "0.2.11" }));
  for (const arch of ["aarch64", "x86_64"]) {
    const bundle = Buffer.from(`bundle ${arch}`);
    writeFileSync(join(dir, `brindle_${version}_${arch}.app.tar.gz`), tamper ? Buffer.from("tampered") : bundle);
    writeFileSync(join(dir, `brindle_${version}_${arch}.app.tar.gz.sig`), minisignSig(signer, bundle));
  }
  return dir;
}

describe("rollbackManifest", () => {
  const production = minisignKey(1);

  it("names the release's own signed bundles, marked a rollback", () => {
    const dir = published("0.2.9", production);
    const manifest = rollbackManifest({ version: "0.2.9", site: SITE, dir, pubkey: production.pubkey, date: new Date("2026-11-02T10:00:00.123Z") });
    expect(manifest).toEqual({
      version: "0.2.9",
      notes: "Rolled back to 0.2.9",
      pub_date: "2026-11-02T10:00:00Z",
      rollback: true,
      rollback_floor: "0.2.11",
      platforms: Object.fromEntries(
        ["aarch64", "x86_64"].map((arch) => [
          `darwin-${arch}`,
          { signature: minisignSig(production, Buffer.from(`bundle ${arch}`)), url: `${SITE}/0.2.9/brindle_0.2.9_${arch}.app.tar.gz` },
        ]),
      ),
    });
    const older = published("0.2.8", production);
    writeFileSync(join(older, "current.json"), JSON.stringify(manifest));
    const next = rollbackManifest({ version: "0.2.8", site: SITE, dir: older, pubkey: production.pubkey });
    expect(next.rollback_floor).toBe("0.2.11");
  });

  it("leaves out a Windows installer signed with another key, which the release's feed never named", () => {
    const dir = published("0.2.9", production);
    const installer = Buffer.from("installer");
    writeFileSync(join(dir, "brindle_0.2.9_x64-setup.exe"), installer);
    writeFileSync(join(dir, "brindle_0.2.9_x64-setup.exe.sig"), minisignSig(minisignKey(2), installer));
    const manifest = rollbackManifest({ version: "0.2.9", site: SITE, dir, pubkey: production.pubkey });
    expect(Object.keys(manifest.platforms)).toEqual(["darwin-aarch64", "darwin-x86_64"]);
  });

  it("refuses a Windows installer that doesn't match its signature", () => {
    const dir = published("0.2.9", production);
    writeFileSync(join(dir, "brindle_0.2.9_x64-setup.exe"), "tampered");
    writeFileSync(join(dir, "brindle_0.2.9_x64-setup.exe.sig"), minisignSig(production, Buffer.from("installer")));
    expect(() => rollbackManifest({ version: "0.2.9", site: SITE, dir, pubkey: production.pubkey })).toThrow(/does not match/);
  });

  /* Release 0.2.9 as scripts/desktop_publish.py writes it: its release record, and its promoted record if `promoted`. */
  function writer(dir: string, promoted: boolean): string {
    writeFileSync(join(dir, "release.json"), JSON.stringify({ version: "0.2.9", record: "release.json" }));
    if (promoted) writeFileSync(join(dir, "promoted.json"), JSON.stringify({ version: "0.2.9", record: "promoted.json" }));
    return dir;
  }

  function windows(dir: string): string {
    for (const arch of ["x64", "arm64"]) {
      const installer = Buffer.from(`installer ${arch}`);
      writeFileSync(join(dir, `brindle_0.2.9_${arch}-setup.exe`), installer);
      writeFileSync(join(dir, `brindle_0.2.9_${arch}-setup.exe.sig`), minisignSig(production, installer));
    }
    return dir;
  }

  // Exercise the Ubuntu job's actual barrier, with a disposable production key.
  it.skipIf(process.platform === "win32")("release signature checks stop a stale same-key signature before planning", () => {
    const workflow = readFileSync(new URL("../../.github/workflows/app-release.yml", import.meta.url), "utf8");
    const preflight = workflow.split("id: plan")[1].split("run: |")[1].split("python3 scripts/desktop_publish.py plan")[0];
    const cwd = mkdtempSync(join(tmpdir(), "release-"));
    try {
      mkdirSync(join(cwd, "app/scripts"), { recursive: true });
      mkdirSync(join(cwd, "app/src-tauri"));
      copyFileSync(new URL("./feed_rollback.mjs", import.meta.url), join(cwd, "app/scripts/feed_rollback.mjs"));
      writeFileSync(join(cwd, "app/src-tauri/tauri.conf.json"), JSON.stringify({ plugins: { updater: { pubkey: production.pubkey } } }));
      const check = () => execFileSync("bash", ["-ec", preflight], {
        cwd, env: { ...process.env, DIR: cwd, VERSION: "0.2.9" }, stdio: "pipe",
      });
      // Stage the same four files the plan will upload.
      const staged = join(cwd, "0.2.9");
      renameSync(windows(published("0.2.9", production)), staged);
      check();
      for (const suffix of ["aarch64.app.tar.gz", "arm64-setup.exe"]) {
        const sig = join(staged, `brindle_0.2.9_${suffix}.sig`);
        const valid = readFileSync(sig);
        writeFileSync(sig, minisignSig(production, Buffer.from("previous build")));
        expect(check).toThrow();
        writeFileSync(sig, valid);
      }
    } finally {
      rmSync(cwd, { recursive: true });
    }
  });

  it("rolls back to a whole release the writer promoted", () => {
    const manifest = rollbackManifest({ version: "0.2.9", site: SITE, dir: writer(windows(published("0.2.9", production)), true), pubkey: production.pubkey });
    expect(Object.keys(manifest.platforms).sort()).toEqual(["darwin-aarch64", "darwin-x86_64", "windows-aarch64", "windows-x86_64"]);
  });

  it.each([
    ["an earlier rollback with an unknown floor", "0.2.9", () => {
      const dir = published("0.2.9", production);
      writeFileSync(join(dir, "current.json"), JSON.stringify({ version: "0.2.10", rollback: true }));
      return dir;
    }, /highest stable/],
    // The regression: a publish that stopped after the Mac uploads leaves both Mac bundles public.
    ["a release the writer staged and never promoted", "0.2.9", () => writer(published("0.2.9", production), false), /never live/],
    ["a promoted writer release missing a Windows build", "0.2.9", () => writer(published("0.2.9", production), true), /every Windows build/],
    ["a promoted record without its release record", "0.2.9", () => {
      const dir = windows(writer(published("0.2.9", production), true));
      rmSync(join(dir, "release.json"));
      return dir;
    }, /no release\.json/],
    ["a bundle that doesn't match its signature", "0.2.9", () => published("0.2.9", production, true), /does not match/],
    ["a bundle signed with another key", "0.2.9", () => published("0.2.9", minisignKey(2)), /another key/],
    ["a release not published", "0.2.9", () => published("0.2.8", production), /no brindle_0\.2\.9_aarch64/],
    ["a release candidate", "0.3.0-rc.1", () => published("0.3.0-rc.1", production), /not a stable release/],
  ])("refuses %s", (_, version, dir, error) => {
    expect(() => rollbackManifest({ version, site: SITE, dir: dir(), pubkey: production.pubkey })).toThrow(error);
  });
});
