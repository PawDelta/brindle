import { EMOJI } from "./emoji.mjs";
import { gold, shade, coral, lavender, purple, blue, cream, path, line, oval, box, group } from "./parts.mjs";

const approved = new Map(EMOJI.map(([emoji, , art]) => [emoji, art]));
const turn = (angle, body) => group(`rotate(${angle} 24 24)`, body);
const mirror = body => group("translate(48 0) scale(-1 1)", body);
const finger = (x, y, h, color = gold) => box(x, y, 6.5, h, 3.25, color);
const cuff = box(17, 37, 17, 8, 2.5, lavender);
const press = line("M18 31q4-5 10-4", 2, shade);
const palm = cuff + path("M13 23h24v7q0 12-10 12h-5q-6 0-9-5L6 27q-3-6 3-6l6 5z", gold) + press;
const extended = (tops, angles) => tops.map((y, i) => {
  const x = 13 + i * 6;
  return group(`rotate(${angles[i]} ${x+3} 27)`, finger(x, y, 29-y, i % 2 ? shade : gold));
}).join("");
const spread = extended([9, 5, 6, 12], [-15, -6, 7, 20]) + palm;
const back = extended([8, 4, 6, 11], [-5, -2, 3, 7]) +
  cuff + path("M14 23h24v8q0 10-10 10h-6q-7 0-10-6L7 26q-2-6 3-6l5 5z", shade) +
  box(15, 23, 21, 13, 6, gold) + line("M19 28h.1m6-1h.1m6 1h.1", 2.3, shade);
const motion = line("M5 9l-3 6m7-9-2 5m33-2 4 7", 2.3, blue);
const fist = cuff + box(11, 19, 27, 22, 9, gold) +
  [11, 17, 23, 29].map((x, i) => finger(x, i % 2 ? 13 : 15, 15, i % 2 ? shade : gold)).join("") +
  path("M14 22q5-4 12 0 4 3 1 7l-7 4-7-2q-5-5 1-9z", shade) + line("M18 24l6 1", 1.8, cream);
const point = finger(13, 4, 23) + box(12, 22, 26, 18, 8, gold) + cuff +
  [20, 26, 32].map((x, i) => finger(x, 19+i, 12, shade)).join("") + line("M14 31q5-4 11-1", 2.5, shade);
const side = path("M5 18h10l9-9q4-3 6 0 2 2-1 6l-4 4h16q5 0 5 4t-5 4H30l8 3q4 2 2 5-1 3-5 2l-7-2 3 3q2 4-2 5-2 1-8-3l-8-5H5z", gold) +
  box(3, 17, 9, 20, 3, lavender) + line("M14 24q7-6 13-6m-5 13 8 4", 2.3, shade);
const flatHand = path("M4 17h13l11-7q6-3 8 1 1 3-3 5l-6 4h15q5 0 5 4t-5 4H29l8 3q6 3 3 6-2 2-9 0l-14-5H4z", gold) +
  box(2, 16, 9, 18, 3, lavender) + line("M18 26q8-5 16-3m-8 7 9 4", 2, shade);
const push = path("M42 40H24q-9 0-11-8L7 12q-1-4 3-5 4-1 5 3l4 12-2-16q0-4 4-4 3 0 4 4l2 17 2-8q1-4 5-3t3 5l-1 10h6z", gold) +
  box(38, 25, 7, 17, 3, lavender) + line("M13 29q4-4 11-2l5 4", 2.5, shade) + line("M4 21l-2 6m3 3-2 4", 2.2, blue);
const pinch = cuff + box(11, 24, 28, 17, 8, gold) +
  line("M13 29l-4-12q-2-9 8-10l13 3", 6.5, gold) +
  line("M13 31q2-9 15-10l8-1", 6.5, shade) +
  [25,31,37].map((x,i) => finger(x, 24+i*2, 11-i, shade)).join("");
const joined = (x, angle, body) => group(`translate(${x} 23) rotate(${angle}) scale(.68) translate(-24 -24)`, body);
const two = (left, right, leftAngle, rightAngle, distance = 12) =>
  joined(24-distance, leftAngle, left) + joined(24+distance, rightAngle, mirror(right));
const praying = path("M5 40l10-16 5-17q1-4 4-2 3-2 4 2l5 17 10 16-8 5-11-12-11 12z", gold) +
  line("M24 8v25m-8-8 5-15m11 15-5-15", 2, shade) + path("M4 39l7-7 9 8-5 6H4zm40 0-7-7-9 8 5 6h11z", lavender);
const heartHands = mirror(path("M3 23l8-10Q18 7 24 17l-5 3q-4-5-7 1l12 13v8L8 32l-5-3z", gold)) +
  path("M3 23l8-10Q18 7 24 17l-5 3q-4-5-7 1l12 13v8L8 32l-5-3z", gold) +
  line("M5 25l8 6m30-6-8 6", 2.8, shade);
const cuppedPalm = path("M10 42 6 32 2 26q-2-4 1-5t6 4L7 13q0-3 2-3t4 3l2 9V8q0-3 2-3t3 3v13l1-10q1-3 3-2v22q0 5-5 11z", gold) +
  line("M8 29q5-5 11-2", 2.4, shade) + path("M9 38h13l-1 6H11z", lavender);

// The clasp has two independently colored hands, including mixed-tone sequences.
const handshake = [
  path("M2 13l10-4 14 8 6 8-9 12-11-7-10-3z", gold) + box(2, 11, 9, 21, 3, lavender),
  path("M46 12l-10-3-14 6-8 9q-2 5 4 5l8-5 9 8 11-5z", gold) +
  line("M24 24l9 9m-15-6 9 10m-13-6 8 8", 4.5, shade) + box(37, 10, 9, 21, 3, coral),
];

export const gestures = {
  "👋": turn(-14, spread) + motion,
  "🤚": back,
  "🖐": spread,
  "✋": approved.get("✋"),
  "🖖": extended([8, 4, 4, 8], [-12, -14, 14, 12]) + palm,
  "🫱": flatHand,
  "🫲": mirror(flatHand),
  "🫳": turn(13, flatHand) + line("M27 29l8 10m-5-12 11 8", 4.8, shade),
  "🫴": path("M3 26h13q7 0 10-4l10-9q4-3 6 0t-1 6l-9 12q-4 6-12 6H3z", gold) +
    line("M15 26l10 2 8-5", 2.5, shade) + box(2, 25, 9, 14, 3, lavender),
  "🫷": push,
  "🫸": mirror(push),
  "👌": extended([21, 10, 5, 11], [-14,-3,6,17]) + cuff + box(16, 24, 22, 16, 6, gold) +
    `<circle cx="14" cy="25" r="7" fill="none" stroke="${shade}" stroke-width="5.5"/>`,
  "🤌": cuff + path("M16 41 8 24q-3-5 1-8L23 5q5-3 8 1l8 15q4 8-3 15l-5 5z", gold) +
    line("M25 8l-6 13m9-13 1 13m2-10 5 10M10 23q7-7 14-7 5 0 4 4l-10 8", 2.7, shade),
  "🤏": pinch,
  "✌": extended([5, 4, 22, 23], [-23, 10, 0, 0]) + palm + line("M26 25v5m6-5v5", 2.8, shade),
  "🤞": line("M24 26l-7-18", 6.5, shade) + line("M19 26l7-21", 6.5, gold) +
    line("M18 19l4-10", 1.7, shade) + palm + line("M26 25v5m6-5v5", 2.8, shade),
  "🫰": cuff + box(11, 25, 28, 15, 7, gold) + box(25, 25, 13, 8, 4, shade) +
    line("M25 30L16 8", 8, shade) + line("M25 30L16 8", 5.5, gold) +
    line("M16 30L29 15", 9, shade) + line("M16 30L29 15", 6.5, gold),
  "🤟": extended([6, 23, 23, 8], [-2, 0, 0, 14]) + palm + line("M18 31L5 22", 7, gold) +
    line("M10 26l7 5m6-7v5m6-5v5", 2.5, shade),
  "🤘": extended([6, 22, 22, 8], [-2, 0, 0, 14]) + palm + line("M23 24v5m6-5v5m-14 3 10-4", 2.6, shade),
  "🤙": turn(-12, cuff + box(11, 24, 27, 15, 7, gold) +
    line("M15 30L5 22m31 8 6-16", 7.5, gold) +
    [13,20,27].map((x,i) => box(x, 22-i%2*2, 7, 9, 3.5, shade)).join("")),
  "👈": turn(-90, point),
  "👉": mirror(turn(-90, point)),
  "👆": point,
  "🖕": finger(22, 3, 27) + fist + box(21, 12, 8, 13, 4, gold),
  "👇": turn(180, point),
  "☝": mirror(point) + path("M34 31q-7 6-13 2l-7-4q-4-3-1-6 2-2 6 0l5 3 8-2z", gold) +
    line("M15 25l9 5", 2.3, shade),
  "🫵": cuff + box(5, 17, 38, 22, 10, shade) +
    [6,15,24,33].map(x => box(x, 14, 9, 12, 4, gold)).join("") +
    path("M15 34q-4-4 1-7l8-6 10 5q4 3 2 7-2 5-10 5-8 0-11-4z", shade) +
    oval(24, 25, 9.3, 8.1, shade) + oval(24, 24, 7.3, 6.4, gold) +
    line("M21 27q3 1 6 0", 1.8, shade),
  "👍": approved.get("👍"),
  "👎": approved.get("👎"),
  "🫹": mirror(side),
  "🫺": side,
  "✊": fist,
  "👊": box(16, 35, 17, 9, 3, lavender) + box(5, 15, 38, 24, 10, shade) +
    [6,15,24,33].map((x,i) => box(x, i ? 12 : 14, 9, 15, 4, gold)).join("") +
    path("M34 36q-7 3-17-2-5-3-1-6 2-2 7 0l10 2q7 3 1 6z", gold),
  "🤛": turn(-90, fist),
  "🤜": turn(90, fist),
  "👏": joined(24, -27, back) + joined(18, 19, spread) + line("M36 8l4-4m-2 11 6-2", 2.5, blue),
  "🙌": two(spread, spread, -9, 9) + line("M24 4v6m-4-4-3-3m11 3 3-3", 2.4, purple),
  "🫶": heartHands,
  "👐": two(spread, spread, -29, 29),
  "🤲": cuppedPalm + mirror(cuppedPalm) + line("M24 23v9", 2.1, shade),
  "🤝": handshake.join(""),
  "🙏": praying,
  "✍": box(4, 36, 33, 8, 3, cream) +
    group("rotate(44 25 24)", box(22, 3, 6, 7, 2, coral) + box(22, 9, 6, 23, 1, purple) +
      path("M22 31h6l-3 9z", "#8a5636")) +
    path("M44 34l-9-11q-7-5-13-3l-9 6q-3 3 0 5 2 1 9-2l-1 4 8 8h15z", gold) +
    line("M24 29l7-3m-5 7 8-3", 2, shade) + box(37, 32, 8, 11, 2.5, lavender),
  "💅": cuff + box(12, 21, 24, 20, 8, gold) + finger(14, 10, 22) + finger(21, 8, 23, shade) +
    finger(28, 12, 20) + box(15, 11, 4, 7, 2, coral) + box(22, 9, 4, 8, 2, coral) +
    box(29, 13, 4, 7, 2, coral) + group("rotate(30 39 25)", box(35, 21, 8, 12, 2, coral) + box(37, 15, 4, 7, 1, purple)),
  "🤳": path("M6 43l13-18 5-9q2-3 5-1t1 6l-3 7 7-3 6 5-9 7-8 1-7 8H6z", gold) +
    group("rotate(16 34 15)", box(26, 3, 17, 28, 4, purple) + box(28, 5, 13, 23, 2, cream) +
      oval(31, 9, 1.5, 1.5, purple)) + line("M28 28l8-3q4-1 4 2", 4, shade),
};

const recolor = (art, colors) => colors ? art.replaceAll(gold, colors[0]).replaceAll(shade, colors[1]) : art;

export function handArt(base, palettes) {
  if (base === "🤝") return handshake.map((part, i) => recolor(part, palettes[i] ?? palettes[0])).join("");
  const art = gestures[base];
  return art && recolor(art, palettes[0]);
}
