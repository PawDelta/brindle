#!/usr/bin/env node
/* npm run notices: writes src-tauri/notices/THIRD_PARTY_NOTICES.txt, which the
   bundle carries beside brindle's own LICENSE and SCHEDULE-A (tauri.conf.json's
   bundle.resources). It lists everything else the bundle ships, each with its
   license field, then every license text they come with, each text once with
   the packages it covers:
   - the npm packages the front end ships (package-lock.json's non-dev ones),
   - the artwork compiled into the emoji set from three dev-only packages,
   - the Rust crates the shell links (`cargo metadata`'s normal dependencies,
     for TAURI_ENV_TARGET_TRIPLE when Tauri sets it),
   - when src-tauri/engine/ exists (macOS: scripts/build_engine.sh; Windows:
     ../scripts/build_engine_windows.py), the engine's Python packages (their
     *.dist-info) and what else it carries (engine/licenses/: Python, and
     tmux, libevent and utf8proc on macOS, psmux on Windows, where the engine
     is in engine/<BUILD>/).
   Tauri's beforeBuildCommand runs it before every bundle. */

import { execFileSync } from "node:child_process";
import { existsSync, mkdirSync, readFileSync, readdirSync, statSync, writeFileSync } from "node:fs";
import { basename, dirname, join, resolve } from "node:path";
import { fileURLToPath } from "node:url";

const HERE = dirname(fileURLToPath(import.meta.url));
const APP = resolve(HERE, "..");
const OUT = join(APP, "src-tauri/notices/THIRD_PARTY_NOTICES.txt");
const LICENSE_FILE = /^(licen[cs]e|copying|notice|copyright)/i;
// The Iconify packages link to the upstream licenses in info.json. Their
// tarballs contain no license files, so keep the upstream notices with the app.
const EMOJI_ART = {
  "@iconify-json/fluent-emoji-flat": { license: "MIT", files: ["fluentui-emoji-MIT.txt"] },
  "@iconify-json/flag": { license: "MIT", files: ["flag-icons-MIT.txt"] },
  "@iconify-json/noto": { license: "Apache-2.0", files: ["noto-emoji-Apache-2.0.txt", "noto-emoji-svg-NOTICE.txt"] },
};

/** @typedef {{ kind: string, name: string, version: string, license: string, texts: string[] }} Entry */

/**
 * The license files directly in `dir` (or, with `deep`, every file anywhere under it).
 * @param {string} dir @param {boolean} [deep] @returns {string[]}
 */
function licenseTexts(dir, deep = false) {
  if (!existsSync(dir)) return [];
  return readdirSync(dir)
    .sort()
    .flatMap((name) => {
      const path = join(dir, name);
      if (statSync(path).isDirectory()) return deep ? licenseTexts(path, true) : [];
      return deep || LICENSE_FILE.test(name) ? [readFileSync(path, "utf8").trim()] : [];
    });
}

/** @param {string} app @returns {Entry[]} */
function npmEntries(app) {
  const lock = JSON.parse(readFileSync(join(app, "package-lock.json"), "utf8"));
  /** @param {string} name */
  const emojiNotice = (name) => Object.entries(EMOJI_ART).find(([pkg]) => pkg === name)?.[1];
  return Object.entries(lock.packages ?? {})
    .flatMap(([path, pkg]) => {
      if (!path.startsWith("node_modules/")) return [];
      const name = path.slice(path.lastIndexOf("node_modules/") + "node_modules/".length);
      const art = emojiNotice(name);
      if (!art && (pkg.dev || pkg.devOptional)) return [];
      const texts = licenseTexts(join(app, path));
      if (art) {
        const { license, files } = art;
        if (pkg.license !== license) throw new Error(`Emoji artwork licence changed for ${name}`);
        for (const file of files) {
          texts.push(readFileSync(join(app, "../design/brindle-emoji/licenses", file), "utf8").trim());
        }
        if (name === "@iconify-json/noto") {
          texts.push("Brindle modified the Noto Emoji SVG artwork by recolouring and repackaging it.");
        }
      }
      return [{ kind: "npm", name, version: pkg.version ?? "", license: pkg.license ?? "unknown", texts }];
    });
}

/** The crates the root package links: its normal (not dev or build) dependencies, transitively. */
/** @param {any} metadata @returns {Entry[]} */
function cargoEntries(metadata) {
  const nodes = new Map(metadata.resolve.nodes.map((/** @type {any} */ n) => [n.id, n]));
  const packages = new Map(metadata.packages.map((/** @type {any} */ p) => [p.id, p]));
  const seen = new Set();
  const queue = [metadata.resolve.root];
  while (queue.length) {
    const node = nodes.get(queue.pop());
    for (const dep of node?.deps ?? []) {
      if (seen.has(dep.pkg) || !dep.dep_kinds.some((/** @type {any} */ k) => k.kind === null)) continue;
      seen.add(dep.pkg);
      queue.push(dep.pkg);
    }
  }
  return [...seen].map((id) => {
    const pkg = packages.get(id);
    return {
      kind: "crate",
      name: pkg.name,
      version: pkg.version,
      license: pkg.license ?? (pkg.license_file ? `see ${pkg.license_file}` : "unknown"),
      texts: licenseTexts(dirname(pkg.manifest_path)),
    };
  });
}

/** @param {string} engine @returns {Entry[]} */
function engineEntries(engine) {
  // macOS's lib/python3.x/site-packages, else Windows' Lib/site-packages.
  const lib = join(engine, "python/lib");
  const pylib = existsSync(lib) ? readdirSync(lib).find((d) => /^python3\.\d+$/.test(d)) : undefined;
  const site = pylib ? join(lib, pylib, "site-packages") : join(engine, "python/Lib/site-packages");
  const python = (site && existsSync(site) ? readdirSync(site) : [])
    .filter((d) => d.endsWith(".dist-info"))
    .map((d) => {
      const meta = readFileSync(join(site, d, "METADATA"), "utf8");
      const field = (/** @type {string} */ key) => meta.match(new RegExp(`^${key}: (.*)$`, "m"))?.[1]?.trim();
      return {
        kind: "python",
        name: field("Name") ?? d,
        version: field("Version") ?? "",
        license: field("License-Expression") ?? field("License") ?? "unknown",
        texts: [...licenseTexts(join(site, d)), ...licenseTexts(join(site, d, "licenses"), true)],
      };
    })
    .filter((e) => e.name !== "brindle");
  const licenses = join(engine, "licenses");
  const bundled = (existsSync(licenses) ? readdirSync(licenses).sort() : []).map((f) => ({
    kind: "engine",
    name: basename(f, ".txt"),
    version: "",
    license: "see its text",
    texts: [readFileSync(join(licenses, f), "utf8").trim()],
  }));
  return [...bundled, ...python];
}

/** The notices file: every entry with its license field, then each distinct license text once. */
/** @param {string} title @param {Entry[]} entries */
export function render(title, entries) {
  const label = (/** @type {Entry} */ e) => `${e.name}${e.version ? ` ${e.version}` : ""} (${e.kind})`;
  const sorted = [...entries].sort((a, b) => a.kind.localeCompare(b.kind) || a.name.localeCompare(b.name));
  /** @type {Map<string, string[]>} */
  const byText = new Map();
  for (const e of sorted) for (const text of new Set(e.texts)) byText.set(text, [...(byText.get(text) ?? []), label(e)]);
  const rule = "-".repeat(78);
  return [
    title,
    "",
    "brindle itself is under the Brindle License (LICENSE and SCHEDULE-A, beside this file).",
    "It ships the third-party software below, under these licenses.",
    "",
    ...sorted.map((e) => `${label(e)}: ${e.license}${e.texts.length ? "" : " (no license file shipped)"}`),
    "",
    ...[...byText].flatMap(([text, who]) => [rule, `${who.join(", ")}:`, "", text, ""]),
  ].join("\n");
}

/**
 * The engine in `dir`: Windows keeps it in a folder named after its build,
 * which `dir`/BUILD names (build_engine_windows.py); macOS's is `dir` itself.
 * @param {string} dir @returns {string}
 */
function engineIn(dir) {
  const pointer = join(dir, "BUILD");
  const build = existsSync(pointer) ? readFileSync(pointer, "utf8").trim() : "";
  return /^[0-9a-f]{1,64}$/i.test(build) && existsSync(join(dir, build, "python")) ? join(dir, build) : dir;
}

/** @param {string} app @param {any} metadata */
export function collect(app, metadata) {
  const engine = join(app, "src-tauri/engine");
  return [...npmEntries(app), ...cargoEntries(metadata), ...(existsSync(engine) ? engineEntries(engineIn(engine)) : [])];
}

function main() {
  const target = process.env.TAURI_ENV_TARGET_TRIPLE;
  const metadata = JSON.parse(
    execFileSync(
      "cargo",
      ["metadata", "--format-version", "1", "--manifest-path", join(APP, "src-tauri/Cargo.toml"), ...(target ? ["--filter-platform", target] : [])],
      { encoding: "utf8", maxBuffer: 256 * 1024 * 1024 },
    ),
  );
  const version = JSON.parse(readFileSync(join(APP, "package.json"), "utf8")).version;
  const entries = collect(APP, metadata);
  mkdirSync(dirname(OUT), { recursive: true });
  writeFileSync(OUT, render(`Third-party notices for brindle ${version}`, entries));
  console.log(`notices: wrote ${OUT} (${entries.length} packages)`);
}

if (process.argv[1] && resolve(process.argv[1]) === fileURLToPath(import.meta.url)) {
  main();
}
