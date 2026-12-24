#!/usr/bin/env node
/* feed_rollback.mjs — the stable feed's rollback manifest (app-feed-rollback.yml).

   `node feed_rollback.mjs --verify-release VERSION DIR` checks all four
   staged updater bundles before planning a stable or RC tag publish.

   `node feed_rollback.mjs VERSION SITE DIR` reads release VERSION's published
   updater bundles and their signatures from DIR (both Macs'
   brindle_<VERSION>_<arch>.app.tar.gz and each Windows build's
   brindle_<VERSION>_<x64|arm64>-setup.exe, with their .sig, as app-release.yml
   publishes them under SITE/<VERSION>/), checks each one's minisign signature
   against the production updater key (tauri.conf.json
   `plugins.updater.pubkey`, the one installed apps check with), and writes
   DIR/latest.json: Tauri's manifest naming those same bundles, preserving
   the highest stable version from the bucket snapshot DIR/current.json, marked
   `"rollback": true` with the notes "Rolled back to VERSION". Nothing is
   rebuilt or re-signed. The app offers an older release only from a manifest
   so marked (src-tauri/src/updates.rs `update_wanted`). It refuses a VERSION
   that isn't a plain X.Y.Z release, a missing Mac file, a signature that
   doesn't verify, or a release scripts/desktop_publish.py staged and never
   promoted (DIR has its release.json and not its promoted.json; a release
   published before that writer has neither, and keeps these rules). A Windows build the release doesn't have (no installer or no
   .sig, or one signed with another key, which the release's own feed left out
   too: scripts/desktop_manifest.py) is left out with a warning. */

import { createHash, createPublicKey, verify as verifySignature } from "node:crypto";
import { existsSync, readFileSync, writeFileSync } from "node:fs";
import { join } from "node:path";
import { fileURLToPath } from "node:url";

const ARCHES = ["aarch64", "x86_64"];
// The Tauri updater's {arch} of each Windows build -> the arch in its NSIS installer's name.
const WINDOWS_ARCHES = { x86_64: "x64", aarch64: "arm64" };
const STABLE = /^\d+\.\d+\.\d+$/;

class OtherKey extends Error {}

/** @param {string} a @param {string} b */
function newer(a, b) {
  const right = b.split(".").map(BigInt);
  for (const [i, part] of a.split(".").map(BigInt).entries()) {
    if (part !== right[i]) return part > right[i];
  }
  return false;
}

/** @param {string} dir @param {string} version */
function rollbackFloor(dir, version) {
  const current = JSON.parse(readFileSync(join(dir, "current.json"), "utf8"));
  const live = current?.version;
  const floor = current?.rollback === true ? current.rollback_floor : live;
  if (typeof live !== "string" || !STABLE.test(live) || typeof floor !== "string" || !STABLE.test(floor)
      || (current.rollback !== undefined && typeof current.rollback !== "boolean") || newer(live, floor)) {
    throw new Error("Cannot determine the highest stable release from the current feed");
  }
  return newer(version, floor) ? version : floor;
}

/**
 * A minisign file's base64 line (the first not a comment) decoded.
 * @param {string} text
 */
function payload(text) {
  const line = text.split("\n").map((l) => l.trim()).find((l) => l && !l.includes(":"));
  if (!line) throw new Error("not a minisign file");
  return Buffer.from(line, "base64");
}

/** @param {Buffer} raw an Ed25519 public key's 32 bytes */
function ed25519(raw) {
  return createPublicKey({ key: { kty: "OKP", crv: "Ed25519", x: raw.toString("base64url") }, format: "jwk" });
}

/**
 * Throw unless `signature` (base64 of a minisign signature file, as a .sig and
 * a manifest hold it) signs `bytes` with `pubkey` (base64 of a minisign
 * public key file, as tauri.conf.json holds it), its trusted comment included.
 * @param {string} pubkey
 * @param {string} signature
 * @param {Buffer} bytes
 */
export function checkSignature(pubkey, signature, bytes) {
  const key = payload(Buffer.from(pubkey.trim(), "base64").toString("utf8"));
  const file = Buffer.from(signature.trim(), "base64").toString("utf8");
  const sig = payload(file);
  if (key.length !== 42 || key.subarray(0, 2).toString() !== "Ed") throw new Error("not a minisign Ed25519 public key");
  if (sig.length !== 74) throw new Error("not a minisign signature");
  if (!sig.subarray(2, 10).equals(key.subarray(2, 10))) throw new OtherKey("signed with another key");
  const algorithm = sig.subarray(0, 2).toString();
  // "ED" signs the file's BLAKE2b-512 hash, "Ed" (legacy) the file itself.
  const signed = algorithm === "ED" ? createHash("blake2b512").update(bytes).digest() : algorithm === "Ed" ? bytes : null;
  if (!signed) throw new Error(`unknown signature algorithm ${algorithm}`);
  const pk = ed25519(key.subarray(10));
  if (!verifySignature(null, signed, pk, sig.subarray(10))) throw new Error("the signature does not match the bundle");
  // The trusted comment, then the global signature over the signature and that comment.
  const lines = file.split("\n").map((l) => l.replace(/\r$/, ""));
  const at = lines.findIndex((l) => l.startsWith("trusted comment: "));
  const global = at < 0 ? undefined : lines[at + 1]?.trim();
  if (!global) throw new Error("the signature has no trusted comment");
  const comment = Buffer.concat([sig.subarray(10), Buffer.from(lines[at].slice("trusted comment: ".length), "utf8")]);
  if (!verifySignature(null, comment, pk, Buffer.from(global, "base64"))) throw new Error("the signature's trusted comment does not verify");
}

/** @param {string} pubkey @param {string} dir @param {string} bundle */
function verifiedSignature(pubkey, dir, bundle) {
  const signature = readFileSync(join(dir, `${bundle}.sig`), "utf8").trim();
  try {
    checkSignature(pubkey, signature, readFileSync(join(dir, bundle)));
  } catch (e) {
    const why = `${bundle}: ${e instanceof Error ? e.message : e}`;
    throw e instanceof OtherKey ? new OtherKey(why) : new Error(why);
  }
  return signature;
}

/**
 * The rollback manifest for release `version`, from its bundles in `dir`,
 * each checked against `pubkey`; `warn` hears why a Windows build is left out.
 * @param {{ version: string, site: string, dir: string, pubkey: string, date?: Date, warn?: (why: string) => void }} rollback
 */
export function rollbackManifest({ version, site, dir, pubkey, date = new Date(), warn = () => {} }) {
  if (!STABLE.test(version)) throw new Error(`${JSON.stringify(version)} is not a stable release version (X.Y.Z)`);
  // A version scripts/desktop_publish.py wrote has its release record from its first write, and
  // its promoted record only once the stable feed named it. The first without the second is a
  // publish that stopped part-way (some platforms' files and not others) or one the feed never
  // took: never live, so never a rollback target. A release from before that writer has neither.
  const record = (/** @type {string} */ name) => {
    const path = join(dir, name);
    if (!existsSync(path)) return undefined;
    try {
      return JSON.parse(readFileSync(path, "utf8"));
    } catch {
      throw new Error(`${version}'s ${name} is not readable`);
    }
  };
  // DIR's records come from the bucket itself (desktop_publish.py markers), never through the site.
  const staged = record("release.json");
  const promoted = record("promoted.json");
  if (staged === undefined && promoted !== undefined) throw new Error(`${version} has promoted.json and no release.json`);
  if (staged !== undefined) {
    if (staged?.version !== version) throw new Error(`${version}'s release.json is not ${version}'s`);
    if (promoted?.version !== version) {
      throw new Error(`${version} was never live: its publish stopped before the feed named it (no promoted.json)`);
    }
  }
  /** @type {Record<string, { signature: string, url: string }>} */
  const platforms = {};
  /** @param {string} bundle */
  const missing = (bundle) => [bundle, `${bundle}.sig`].find((file) => !existsSync(join(dir, file)));
  /** @param {string} bundle */
  const entry = (bundle) => ({ signature: verifiedSignature(pubkey, dir, bundle), url: `${site}/${version}/${bundle}` });
  for (const arch of ARCHES) {
    const bundle = `brindle_${version}_${arch}.app.tar.gz`;
    const file = missing(bundle);
    if (file) throw new Error(`no ${file}: is ${version} published?`);
    platforms[`darwin-${arch}`] = entry(bundle);
  }
  for (const [arch, setupArch] of Object.entries(WINDOWS_ARCHES)) {
    const installer = `brindle_${version}_${setupArch}-setup.exe`;
    const file = missing(installer);
    // That writer publishes every Windows build or nothing: one of its releases without one is not whole.
    if (file && staged !== undefined) throw new Error(`no ${file}: ${version} was published with every Windows build`);
    if (file) {
      warn(`latest.json leaves out windows-${arch}: ${version} has no ${file}`);
      continue;
    }
    try {
      platforms[`windows-${arch}`] = entry(installer);
    } catch (e) {
      if (!(e instanceof OtherKey) || staged !== undefined) throw e;
      warn(`latest.json leaves out windows-${arch}: ${e.message}`);
    }
  }
  return {
    version,
    notes: `Rolled back to ${version}`,
    pub_date: date.toISOString().replace(/\.\d+Z$/, "Z"),
    rollback: true,
    rollback_floor: rollbackFloor(dir, version),
    platforms,
  };
}

if (process.argv[1] === fileURLToPath(import.meta.url)) {
  const conf = JSON.parse(readFileSync(new URL("../src-tauri/tauri.conf.json", import.meta.url), "utf8"));
  const pubkey = conf.plugins.updater.pubkey;
  if (process.argv[2] === "--verify-release") {
    const [version, dir] = process.argv.slice(3);
    for (const arch of ARCHES) verifiedSignature(pubkey, dir, `brindle_${version}_${arch}.app.tar.gz`);
    for (const arch of Object.values(WINDOWS_ARCHES)) verifiedSignature(pubkey, dir, `brindle_${version}_${arch}-setup.exe`);
  } else {
    const [version = "", site = "", dir = ""] = process.argv.slice(2);
    const warn = (/** @type {string} */ why) => console.log(`::warning::${why}`);
    const manifest = rollbackManifest({ version, site, dir, pubkey, warn });
    const text = `${JSON.stringify(manifest, null, 2)}\n`;
    writeFileSync(join(dir, "latest.json"), text);
    process.stdout.write(text);
  }
}
