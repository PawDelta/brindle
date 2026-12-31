// Coverage of the standard emoji list, and a recoloured sheet in brindle's palette.
import { readFileSync, writeFileSync } from "node:fs";
import { EMOJI } from "./emoji.mjs";
const J = (p) => JSON.parse(readFileSync(new URL("./node_modules/" + p, import.meta.url)));
const data = J("emojibase-data/en/data.json");
const src = (n) => { const i = J(`@iconify-json/${n}/icons.json`), c = J(`@iconify-json/${n}/chars.json`); return { i, c, get: (k) => { const name = c[k]; if (!name) return; const a = i.aliases?.[name]; const it = i.icons[a?.parent ?? name]; return it && { body: it.body, w: it.width ?? i.width ?? 16, h: it.height ?? i.height ?? 16 }; } }; };
const fluent = src("fluent-emoji-flat"), noto = src("noto");
const key = (u) => [...u].map((c) => c.codePointAt(0).toString(16)).filter((h) => h !== "fe0f").join("-");
const raw = (u) => [...u].map((c) => c.codePointAt(0).toString(16)).join("-");
const find = (s, u) => s.get(key(u)) ?? s.get(raw(u)) ?? s.get(key(u).replace(/^([0-9a-f]+)$/, "$1-fe0f"));
const flags = J("@iconify-json/flag/icons.json").icons;
const country = (u) => { const c = [...u].map((x) => x.codePointAt(0)); if (c.length === 2 && c.every((x) => x >= 0x1f1e6 && x <= 0x1f1ff)) return String.fromCharCode(...c.map((x) => x - 0x1f1e6 + 97)); if (c[0] === 0x1f3f4 && c.length > 3) { const t = String.fromCharCode(...c.slice(1, -1).map((x) => x - 0xe0000)); return t.slice(0, 2) + "-" + t.slice(2); } };
let fid = 0;
const flag = (u) => { const c = country(u); const f = c && flags[c + "-4x3"]; if (!f) return; const id = "fc" + fid++; return { w: 48, h: 48, body: `<clipPath id="${id}"><rect x="2" y="8" width="44" height="33" rx="5"/></clipPath><g clip-path="url(#${id})"><svg x="2" y="8" width="44" height="33" viewBox="0 0 640 480">${f.body}</svg></g><rect x="2.500" y="8.500" width="43" height="32" rx="4.500" fill="none" stroke="#3a2618" stroke-opacity=".25"/>` }; };
const drawn = (u) => { const t = [...u][0]; if (u.includes("\u20e3") || /[©®]/.test(t)) return { w: 48, h: 48, body: `<rect x="4" y="4" width="40" height="40" rx="11" fill="#a99be0"/><path d="M44 20v13c0 6-5 11-11 11H15C6 44 4 38 4 33c4 4 9 5 15 5 14 0 22-7 25-18z" fill="#8877cc"/><text x="24" y="34" text-anchor="middle" font-family="ui-sans-serif,system-ui,sans-serif" font-weight="700" font-size="28" fill="#fff6e6">${t}</text>` }; };
const art = (u) => { const f = flag(u) ?? drawn(u); if (f) return { ...f, keep: true }; return find(fluent, u) ?? find(noto, u); };
const own = new Map(EMOJI.map(([u, , svg]) => [key(u), svg]));

const all = data.filter((e) => e.group !== undefined && e.group !== 2).flatMap((e) => [{ u: e.emoji, n: e.label, g: e.group, v: e.version, base: true }, ...(e.skins ?? []).map((s) => ({ u: s.emoji, n: s.label, g: e.group, v: s.version ?? e.version }))]);
const tally = {};
for (const e of all) {
  e.from = own.has(key(e.u)) ? "own" : flag(e.u) ? "flag" : drawn(e.u) ? "drawn" : find(fluent, e.u) ? "fluent" : find(noto, e.u) ? "noto" : "none";
  const k = (e.base ? "base " : "skin ") + e.from; tally[k] = (tally[k] ?? 0) + 1;
}
console.log("list:", all.length, "base:", all.filter((e) => e.base).length, tally);
console.log("noto by group:", Object.entries(Object.groupBy(all.filter((e) => e.base && e.from === "noto"), (e) => e.g)).map(([g, l]) => `${g}:${l.length}`).join(" "));
console.log("noto not flags:", all.filter((e) => e.base && e.from === "noto" && e.g !== 9).map((e) => `${e.u}${e.v}`).join(" "));
console.log("none:", all.filter((e) => e.from === "none").map((e) => `${e.u} ${e.n} v${e.v}`).slice(0, 60).join("; "));

// OKLCH recolour: keep lightness, move hue and chroma to the nearest colour of the palette.
const lin = (c) => (c <= 0.04045 ? c / 12.92 : ((c + 0.055) / 1.055) ** 2.4), gam = (c) => (c <= 0.0031308 ? 12.92 * c : 1.055 * Math.max(c, 0) ** (1 / 2.4) - 0.055);
const toLch = (hex) => { const [r, g, b] = [1, 3, 5].map((i) => lin(parseInt(hex.slice(i, i + 2), 16) / 255)); const l = Math.cbrt(.4122214708 * r + .5363325363 * g + .0514459929 * b), m = Math.cbrt(.2119034982 * r + .6806995451 * g + .1073969566 * b), s = Math.cbrt(.0883024619 * r + .2817188376 * g + .6299787005 * b); const A = 1.9779984951 * l - 2.428592205 * m + .4505937099 * s, B = .0259040371 * l + .7827717662 * m - .808675766 * s; return [.2104542553 * l + .793617785 * m - .0040720468 * s, Math.hypot(A, B), (Math.atan2(B, A) * 180 / Math.PI + 360) % 360]; };
const toHex = ([L, C, H]) => { const A = C * Math.cos(H * Math.PI / 180), B = C * Math.sin(H * Math.PI / 180); const l = (L + .3963377774 * A + .2158037573 * B) ** 3, m = (L - .1055613458 * A - .0638541728 * B) ** 3, s = (L - .0894841775 * A - 1.291485548 * B) ** 3; return "#" + [4.0767416621 * l - 3.3077115913 * m + .2309699292 * s, -1.2684380046 * l + 2.6097574011 * m - .3413193965 * s, -.0041960863 * l - .7034186147 * m + 1.707614701 * s].map((c) => Math.round(Math.min(1, Math.max(0, gam(c))) * 255).toString(16).padStart(2, "0")).join(""); };
const ANCHOR = ["#f7c46c", "#ea7550", "#cf5636", "#a99be0", "#8877cc", "#36b98a", "#6fb1ee", "#e0b184"].map(toLch);
export const recolour = (hex) => {
  const [L, C, H] = toLch(hex);
  if (C < 0.035) return L < 0.5 ? toHex([Math.max(0.42, L), 0.035, 50]) : toHex([Math.min(0.975, L), L > 0.9 ? 0.02 : 0.018, 80]);
  const near = ANCHOR.reduce((best, a) => { const d = Math.abs(((a[2] - H + 540) % 360) - 180) + Math.abs(a[0] - L) * 18; return d < best[0] ? [d, a] : best; }, [1e9])[1];
  return toHex([L * 0.8 + near[0] * 0.2, Math.min(near[1] * 1.05, C * 0.55 + near[1] * 0.4), near[2]]);
};
const six = (h) => (h.length === 4 ? "#" + [...h.slice(1)].map((c) => c + c).join("") : h);
const paint = (body) => body.replace(/#[0-9a-fA-F]{6}\b|#[0-9a-fA-F]{3}\b/g, (h) => recolour(six(h).toLowerCase()));
let uid = 0;
const ids = (b) => { const p = `u${uid++}`; return b.replace(/id="([^"]+)"/g, `id="${p}$1"`).replace(/url\(#([^)]+)\)/g, `url(#${p}$1)`).replace(/href="#([^"]+)"/g, `href="#${p}$1"`); };
export const svg = (e, s = 28) => { const mine = own.get(key(e.u)); if (mine) return `<svg width="${s}" height="${s}" viewBox="0 0 48 48">${mine}</svg>`; const f = art(e.u); if (!f) return `<span>${e.u}</span>`; const keep = f.keep || !e.base; return `<svg width="${s}" height="${s}" viewBox="0 0 ${f.w} ${f.h}">${ids(keep ? f.body : paint(f.body))}</svg>`; };
export { all };
if (process.argv[2] === "sheet") {
  const pick = Object.values(Object.groupBy(all.filter((e) => e.base), (e) => e.g)).flatMap((l) => l.filter((_, i) => i % Math.ceil(l.length / 48) === 0));
  writeFileSync("sheet.html", `<!DOCTYPE html><meta charset="utf-8"><style>body{margin:0;display:grid;grid-template-columns:1fr 1fr}div{padding:12px;display:flex;flex-wrap:wrap;gap:9px;align-content:start}.l{background:#f4f6f6}.d{background:#0b110e}</style>${["l", "d"].map((c) => `<div class="${c}">${pick.map((e) => svg(e, 30)).join("")}</div>`).join("")}`);
}
