// Run from app with node scripts/gen-emoji.mjs [--sheets].
import { mkdirSync, readFileSync, writeFileSync } from "node:fs";
import { gzipSync } from "node:zlib";
// @ts-expect-error jsdom ships no types in this project.
import { JSDOM } from "jsdom";
import { darkOutlines, familyPeople, flagAliases, hair, handColours, keepColours, sark } from "./emoji-exceptions.mjs";
import { key, originalArt, tones } from "./emoji-original.mjs";
import { paint } from "./emoji-palette.mjs";

/** @typedef {{ emoji: string, label: string }} ListedEmoji */
/** @typedef {ListedEmoji & { group?: number, skins?: ListedEmoji[] }} Entry */
/** @typedef {import("@iconify/types").IconifyJSON & { chars: Record<string, string> }} Source */
/** @typedef {{ body: string, w: number, h: number }} Tile */

/** @param {string} path */
const read = (path) => JSON.parse(readFileSync(new URL("../node_modules/" + path, import.meta.url), "utf8"));
/** @type {Entry[]} */
const data = read("emojibase-data/en/data.json");
/** @param {string} name @param {string} license @returns {Source} */
function source(name, license) {
  const path = `@iconify-json/${name}`;
  if (read(path + "/info.json").license.spdx !== license) {
    throw new Error(`Unexpected artwork licence for ${name}`);
  }
  return { ...read(path + "/icons.json"), chars: read(path + "/chars.json") };
}
const fluent = source("fluent-emoji-flat", "MIT");
const noto = source("noto", "Apache-2.0");
const flags = source("flag", "MIT");
/** @param {string} emoji */
const hex = (emoji) => [...emoji].map((c) => c.codePointAt(0)?.toString(16)).join("-");
/** @param {string} body @returns {Tile} */
const tile = (body, w = 48, h = w) => ({ body, w, h });

/** @param {Source} set @param {string} emoji */
function find(set, emoji) {
  const normalized = hex(key(emoji));
  const name = set.chars[normalized] ?? set.chars[hex(emoji)] ?? set.chars[normalized + "-fe0f"];
  const alias = set.aliases?.[name];
  const icon = set.icons[alias?.parent ?? name];
  if (!icon) return;
  if (alias && Object.keys(alias).some((prop) => prop !== "parent")) {
    throw new Error(`Unsupported Iconify alias: ${name}`);
  }
  return tile(icon.body, icon.width ?? set.width ?? 16, icon.height ?? set.height ?? 16);
}

/** @param {string} emoji */
function country(emoji) {
  const points = [...emoji].map((c) => c.codePointAt(0) ?? 0);
  if (points.length === 2 && points.every((cp) => cp >= 0x1f1e6 && cp <= 0x1f1ff)) {
    return String.fromCharCode(...points.map((cp) => cp - 0x1f1e6 + 97));
  }
  if (points[0] === 0x1f3f4 && points.at(-1) === 0xe007f) {
    const tag = String.fromCharCode(...points.slice(1, -1).map((cp) => cp - 0xe0000));
    return tag.slice(0, 2) + "-" + tag.slice(2);
  }
}

/** @param {string} code */
function flag(code) {
  const art = code === "cq" ? sark : flags.icons[(flagAliases[code] ?? code) + "-4x3"]?.body;
  if (!art) throw new Error(`Missing flag: ${code}`);
  return tile('<clipPath id="brindle-flag"><rect x="2" y="8" width="44" height="33" rx="5"/></clipPath>' +
    '<g clip-path="url(#brindle-flag)"><svg x="2" y="8" width="44" height="33" viewBox="0 0 640 480">' +
    art + '</svg></g><rect x="2.5" y="8.5" width="43" height="32" rx="4.5" fill="none" stroke="#8f7b6b" stroke-opacity=".65"/>');
}

/** @param {string} letter */
function letterTile(letter) {
  return tile('<rect x="4" y="4" width="40" height="40" rx="11" fill="#a99be0"/>' +
    '<path d="M44 20v13c0 6-5 11-11 11H15C6 44 4 38 4 33c4 4 9 5 15 5 14 0 22-7 25-18z" fill="#8877cc"/>' +
    `<text x="24" y="33" text-anchor="middle" font-family="sans-serif" font-weight="700" font-size="27" fill="#fff6e6">${letter}</text>`);
}

/** @param {string[]} members */
function family(members) {
  const people = members.map((member) => familyPeople.get(member)).filter((person) => person !== undefined);
  /** @param {typeof people} people @param {number} y @param {number} scale */
  const row = (people, y, scale) => people.map(({ shirt, longHair }, i) => {
    const x = 24 + (i - (people.length - 1) / 2) * 20;
    return `<g transform="translate(${x} ${y}) scale(${scale})">` +
      `<rect x="-7" y="-1" width="14" height="${longHair ? 17 : 11}" rx="7" fill="#805338"/>` +
      `<path d="M-11 25v-4a11 11 0 0 1 22 0v4z" fill="${shirt}"/><circle cy="7" r="5.6" fill="#e0b184"/>` +
      '<path d="M-6 6a6 6 0 0 1 12 0Q0 7-2 3q-2 3-4 3" fill="#805338"/></g>';
  }).join("");
  return tile(row(people.filter((person) => person.adult), 4, 1) +
    row(people.filter((person) => !person.adult), 24, .75));
}

/** @param {string} emoji @param {number} group @param {boolean} isSkin */
function artwork(emoji, group, isSkin) {
  const original = originalArt(emoji);
  if (original) return tile(original);
  const normalized = key(emoji);
  const code = country(normalized);
  if (code) return flag(code);
  const members = normalized === "👪" ? ["👨", "👩", "🧒"] : normalized.split("\u200d");
  if (members.length > 1 && members.every((member) => familyPeople.has(member))) return family(members);
  const cp = normalized.codePointAt(0) ?? 0;
  if (normalized.length === 2 && cp >= 0x1f1e6 && cp <= 0x1f1ff) {
    return letterTile(String.fromCharCode(cp - 0x1f1e6 + 65));
  }
  if (/^[#*0-9]\u20e3$|^[©®]$/u.test(normalized)) return letterTile(normalized[0]);
  if (cp >= 0x1f3fb && cp <= 0x1f3ff) {
    const [light, shade] = handColours[cp - 0x1f3fb];
    return tile(`<rect x="5" y="5" width="38" height="38" rx="10" fill="${light}" stroke="${shade}" stroke-width="2"/>`);
  }
  if (cp >= 0x1f9b0 && cp <= 0x1f9b3) return tile(hair[cp - 0x1f9b0]);
  // All flag art comes from flag-icons, our Sark drawing or Fluent's non-country flags.
  const art = find(fluent, emoji) ?? (group === 9 ? undefined : find(noto, emoji));
  if (!art) throw new Error(`Missing emoji: ${emoji} (${hex(emoji)})`);
  if (!isSkin && group !== 9 && !keepColours.has(normalized)) art.body = paint(art.body);
  if (darkOutlines.has(normalized)) {
    art.body = `<g stroke="#a08c7c" stroke-width="${art.w / 20}" paint-order="stroke">${art.body}</g>`;
  }
  return art;
}

const { DOMParser } = new JSDOM().window;
const parser = new DOMParser();
const tags = new Set(("svg path g use defs circle clipPath ellipse rect linearGradient stop radialGradient marker " +
  "symbol filter feFlood feColorMatrix feOffset feGaussianBlur feBlend text").split(" "));
const attributes = new Set(("viewBox fill d stroke stroke-linejoin stroke-width stroke-linecap transform id width height " +
  "href y fill-rule x stroke-miterlimit cx cy r clip-path rx ry color stroke-opacity fill-opacity clip-rule paint-order " +
  "stroke-dasharray x1 x2 y1 y2 gradientTransform gradientUnits offset stop-color fx fy stop-opacity stroke-dashoffset " +
  "opacity display markerHeight markerWidth marker-mid filter color-interpolation-filters filterUnits flood-opacity result " +
  "in values dy stdDeviation in2 text-anchor font-family font-weight font-size").split(" "));
const fragment = /^#[\w.-]+$/;
const localUrl = /^url\(#[\w.-]+\)$/;
const referenceAttributes = new Set(["clip-path", "filter", "marker-mid"]);
const colourAttributes = new Set(["fill", "stroke", "stop-color", "color"]);
const colour = /^(?:#[\da-f]{3,8}|[a-z]+|rgba?\([\d.,% ]+\))$/i;

/** @param {Tile} tile */
function svg({ body, w, h }) {
  const art = `<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 ${w} ${h}">${body.replaceAll("xlink:href", "href")}</svg>`;
  if (art.includes("<!") || art.includes("<?")) throw new Error("Unexpected SVG declaration");
  const root = parser.parseFromString(art, "image/svg+xml").documentElement;
  const ids = new Set();
  /** @type {string[]} */
  const refs = [];
  for (const element of [root, ...root.querySelectorAll("*")]) {
    if (element.namespaceURI !== "http://www.w3.org/2000/svg" || !tags.has(element.localName)) {
      throw new Error(`Unexpected SVG element: ${element.localName}`);
    }
    for (const { name, value } of element.attributes) {
      if (element === root && name === "xmlns") continue;
      if (!attributes.has(name) || (name === "href" && !fragment.test(value)) ||
        (referenceAttributes.has(name) && value !== "none" && !localUrl.test(value)) ||
        (colourAttributes.has(name) && !colour.test(value) && !localUrl.test(value)) ||
        (/url\s*\(/i.test(value) && !localUrl.test(value))) {
        throw new Error(`Unexpected SVG attribute: ${name}="${value}"`);
      }
      if (name === "id") {
        if (ids.has(value)) throw new Error(`Duplicate SVG id: ${value}`);
        ids.add(value);
      }
      if (name === "href") refs.push(value.slice(1));
      if (localUrl.test(value)) refs.push(value.slice(5, -1));
    }
  }
  if (refs.some((id) => !ids.has(id))) throw new Error("Missing local SVG reference");
  return art;
}

/** @type {Record<number, Record<string, string>>} */
const groups = {};
/** @type {Record<string, number>} */
const index = {};
/** @type {Record<string, Record<string, string>>} */
const variants = {};
/** @type {{ emoji: string, label: string, art: string, group: number }[]} */
const originals = [];
for (const entry of data) {
  const group = entry.group ?? 2;
  for (const item of [entry, ...(entry.skins ?? [])]) {
    const normalized = key(item.emoji);
    // Keep the large people skin-tone set out of the default people grid.
    const chunk = item === entry ? group : group + 10;
    groups[chunk] ??= {};
    try {
      groups[chunk][normalized] = svg(artwork(item.emoji, group, item !== entry));
      if (process.argv.includes("--original-sheet") && originalArt(item.emoji)) {
        originals.push({ ...item, art: groups[chunk][normalized], group });
      }
    } catch (error) {
      throw new Error(`${item.emoji} (${item.label}): ${error instanceof Error ? error.message : String(error)}`, { cause: error });
    }
    index[normalized] = chunk;
  }
  if (entry.skins) {
    variants[key(entry.emoji)] = Object.fromEntries(entry.skins.flatMap(({ emoji }) => {
      const modifiers = emoji.match(tones);
      return modifiers?.every((tone) => tone === modifiers[0]) ? [[modifiers[0], emoji]] : [];
    }));
  }
}

const output = new URL("../src/emoji/art/", import.meta.url);
mkdirSync(output, { recursive: true });

// Deduplicate repeated SVG markup and path data within a group, especially
// across skin tones. Each image can be expanded independently when displayed.
/** @param {Record<string, string>} entries */
function pack(entries) {
  const fragments = /<[^>]*?(?= d=")| d="[^"]*"|<\/?[a-zA-Z][^>]*>/g;
  const counts = new Map();
  for (const svg of Object.values(entries)) {
    if (svg.includes("~")) throw new Error("SVG uses the reserved dictionary delimiter");
    for (const [part] of svg.matchAll(fragments)) counts.set(part, (counts.get(part) ?? 0) + 1);
  }
  const dictionary = [];
  const indices = new Map();
  for (const [part, count] of counts) {
    if ((part.length - 6) * (count - 1) < 12) continue;
    indices.set(part, dictionary.length.toString(36));
    dictionary.push(part);
  }
  return [dictionary, Object.fromEntries(Object.entries(entries).map(([emoji, art]) => [
    emoji, art.replace(fragments, (part) => indices.has(part) ? `~${indices.get(part)}~` : part),
  ]))];
}

let bytes = 0;
let gzipBytes = 0;
const files = { ...Object.fromEntries(Object.entries(groups).map(([group, entries]) => [group, pack(entries)])), index, variants };
for (const [name, value] of Object.entries(files)) {
  const file = JSON.stringify(value) + "\n";
  writeFileSync(new URL(name + ".json", output), file);
  const size = Buffer.byteLength(file);
  const gzip = gzipSync(file).length;
  bytes += size;
  gzipBytes += gzip;
  console.log(`${name}: ${size} bytes, ${gzip} gzip`);
}
console.log(`${Object.keys(index).length} emoji: ${bytes} bytes, ${gzipBytes} gzip`);

if (process.argv.includes("--original-sheet")) {
  /** @param {string} text */
  const escape = text => text.replaceAll("&", "&amp;").replaceAll("<", "&lt;").replaceAll('"', "&quot;");
  const sheetLabels = new Map([["😪", "drowsy face"], ["😴", "dozing face"]]);
  const sections = [...new Set(originals.map(item => item.group))].map(group => {
    const label = ["Smileys", "Hands and gestures", "", "Animals and nature", "Food and drink",
      "Travel and places", "Activities", "Objects", "Symbols"][group];
    const cells = originals.filter(item => item.group === group).map(({ emoji, label, art }) => {
      const caption = escape(sheetLabels.get(emoji) ?? label);
      return `<figure title="${caption}"><div class="light"><i>${art}</i><i>${art}</i></div><div class="dark"><i>${art}</i><i>${art}</i></div><figcaption>${escape(emoji)} ${caption}</figcaption></figure>`;
    });
    return `<section><h2>${label}</h2><div class="grid">\n${cells.join("\n")}\n</div></section>`;
  });
  writeFileSync(new URL("../../design/brindle-emoji/sheet-original.html", import.meta.url), `<!doctype html>
<html lang="en"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Brindle original emoji</title>
<style>
body{margin:24px;background:#f4f6f6;color:#25211d;font:14px system-ui}
.grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(164px,1fr));gap:8px}
figure{margin:0;background:#fff;border-radius:8px;overflow:hidden}
figure div{display:inline-flex;width:50%;height:50px;align-items:center;justify-content:center;gap:4px}
.light{background:#f4f6f6}.dark{background:#0b110e}
i{display:block;width:44px;height:44px}i+i{width:20px;height:20px}
svg{display:block;width:100%;height:100%}figcaption{padding:4px 8px;font-size:12px}
</style>
<h1>Brindle original emoji</h1>
<p>Each drawing appears at 44px and 20px in light and dark.</p>
${sections.join("\n")}
</html>\n`);

  // Rasterize these grids with an SVG renderer for inspection without a browser.
  const preview = new URL("../node_modules/.cache/brindle-emoji/", import.meta.url);
  mkdirSync(preview, { recursive: true });
  const columns = 8;
  const pageSize = 64;
  for (let start = 0; start < originals.length; start += pageSize) {
    const page = originals.slice(start, start + pageSize);
    const cells = page.map(({ art }, i) => {
      const x = i % columns * 144;
      const y = Math.floor(i / columns) * 50;
      return ["#f4f6f6", "#0b110e"].map((color, theme) => {
        const left = x + theme * 72;
        return `<rect x="${left}" y="${y}" width="72" height="50" fill="${color}"/>` +
          art.replace("<svg ", `<svg x="${left+2}" y="${y+3}" width="44" height="44" `) +
          art.replace("<svg ", `<svg x="${left+49}" y="${y+15}" width="20" height="20" `);
      }).join("");
    });
    const width = columns * 144;
    const height = Math.ceil(page.length / columns) * 50;
    writeFileSync(new URL(`original-${start / pageSize}.svg`, preview),
      `<svg xmlns="http://www.w3.org/2000/svg" width="${width}" height="${height}" viewBox="0 0 ${width} ${height}">${cells.join("")}</svg>`);
  }
}

if (process.argv.includes("--sheets")) {
  const sheets = new URL("../node_modules/.cache/brindle-emoji/", import.meta.url);
  mkdirSync(sheets, { recursive: true });
  for (const [group, entries] of Object.entries(groups)) {
    const tiles = Object.values(entries);
    const columns = 32;
    const size = 28;
    for (const [theme, background] of [["light", "#f4f6f6"], ["dark", "#0b110e"]]) {
      for (let start = 0; start < tiles.length; start += columns * 16) {
        const page = tiles.slice(start, start + columns * 16);
        const width = columns * size;
        const height = Math.ceil(page.length / columns) * size;
        const cells = page.map((art, i) => {
          const x = i % columns * size + 2;
          const y = Math.floor(i / columns) * size + 2;
          const isolated = art.replace(/(id="|url\(#|href="#)([\w.-]+)/g, `$1tile${i}-$2`);
          return isolated.replace("<svg ", `<svg x="${x}" y="${y}" width="24" height="24" `);
        });
        writeFileSync(new URL(`${group}-${theme}-${start}.svg`, sheets),
          `<svg xmlns="http://www.w3.org/2000/svg" width="${width}" height="${height}"><rect width="100%" height="100%" fill="${background}"/>${cells.join("")}</svg>`);
      }
    }
  }
}
