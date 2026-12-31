import {
  ink, gold, shade, coral, red, lavender, purple, green, jade, cream, blue, ice, tan, brown,
  path, outlined, line, oval, dot, box, group, eye, spark, cloud,
} from "./parts.mjs";

const check = line("M12 25l8 8 16-18", 5.5, cream);
const arrow = line("M9 24h28M26 13l11 11-11 11", 5, cream);
const badge = color => box(4, 4, 40, 40, 10, color);
const note = box(8, 4, 30, 40, 4, tan) + box(11, 6, 25, 34, 3, cream) +
  line("M17 15h13m-13 8h13m-13 8h9", 2.4, brown);
const pencil = group("rotate(38 24 24)", box(20, 5, 8, 7, 2, coral) +
  box(20, 11, 8, 24, 1, gold) + path("M20 35h8l-4 10z", tan) + path("M22 41h4l-2 4z", ink));
const screen = box(5, 8, 38, 25, 4, purple) + box(8, 11, 32, 19, 2, ice);
const folder = path("M4 12q0-4 4-4h11l5 5h16q4 0 4 4v20q0 4-4 4H8q-4 0-4-4z", shade);
const clock = dot(24, 24, 20, lavender) + dot(24, 24, 16, cream) +
  line("M24 12v12l9 4", 3.5, brown) + dot(24, 24, 2.3, coral);
const glass = (fill, color) => path("M12 6h24l-2 19q-1 10-10 10t-10-10z", color) +
  path("M15 16h18l-1 9q-1 7-8 7t-8-7z", fill) + line("M24 34v8m-8 2h16", 3.6, color);
const book = color => box(7, 4, 33, 40, 5, brown) + box(10, 5, 31, 35, 4, color) +
  box(12, 37, 27, 5, 2, cream) + line("M17 14h16m-16 6h12", 2.4, cream);
const tree = path("M21 26h6v18h-6z", brown) + path("M24 3l13 16h-6l12 17H5l12-17h-6z", jade) +
  path("M24 3l13 16h-6l7 10q-13 4-25 0l4-10h-6z", green);
const musicNote = path("M16 32V10l25-6v25h-5V13l-15 4v15z", purple) + oval(13, 34, 8, 6, purple) + oval(33, 29, 8, 6, purple);

export const everyday = {
  "🐈": path("M9 10l5 4 5-4 3 11q11-5 16 3l1 6q8-1 3-10-3-4 1-6 7 1 4 15-1 7-9 8l-3 6h-6v-7H19l-3 7h-6l2-12q-8-5-3-21z", gold) + eye(13, 22, 1.8, 2.3),
  "🦊": path("M5 5l15 9h8L43 5l-2 22q-4 9-17 16Q11 36 7 27z", coral) +
    path("M7 25q10-3 17 10 7-13 17-10-4 12-17 18Q11 37 7 25z", cream) + eye(15, 24) + eye(33, 24) + oval(24, 36, 4, 2.6, ink),
  "🐙": path("M10 27a14 14 0 1 1 28 0q0 5 5 6 5 1 2 6-5 6-12-2 1 12-8 8l-2-8q-5 12-11 7-2-2 0-7-7 7-11 1-2-4 3-5 6-2 6-6z", coral) +
    [18,30].map(x => dot(x, 21, 4.6, cream) + eye(x, 21, 2.5, 3.3)).join(""),
  "🦋": path("M23 24C17 2 1 2 4 17q1 8 12 10C1 30 8 47 18 40l6-9 6 9c10 7 17-10 2-13q11-2 12-10C47 2 31 2 25 24z", lavender) +
    line("M24 20v17m0-17-5-7m5 7 5-7", 3, brown) + oval(12, 17, 4, 5, purple) + oval(36, 17, 4, 5, purple),
  "🌱": line("M23 42q4-14 1-23", 3.5, jade) + path("M24 26Q7 26 5 10q20-2 19 16zm1 0q0-18 19-19-1 16-19 19z", green),
  "🌲": tree,
  "🌻": Array.from({length: 8}, (_, i) => group(`rotate(${i*45} 24 24)`, oval(24, 12, 6, 9, gold))).join("") + dot(24, 24, 10, brown) + dot(21, 21, 2.5, tan),
  "🍀": line("M24 22q7 12 0 23", 3.7, jade) +
    [0,90,180,270].map(angle => group(`rotate(${angle} 24 22)`,
      path("M24 22C13 16 16 4 24 4s11 12 0 18z", green))).join(""),
  "☁": cloud(blue) + group("translate(1 0) scale(.94)", cloud(ice)),
  "⛈": group("translate(0 -4)", cloud(purple)) + path("M24 24l-8 11h8l-3 11 14-15h-9l4-7z", gold) + line("M10 36l-3 6m34-6-3 6", 2.7, blue),
  "❄": [0,60,120].map(a => group(`rotate(${a} 24 24)`, line("M24 4v40M17 10l7 6 7-6m-14 28 7-6 7 6", 2.8, blue))).join(""),
  "⚡": path("M23 3h15L27 20h12L16 46l5-19H9z", gold) + path("M38 3 27 20h12L16 46l16-22H22z", shade),
  "🌍": dot(24, 24, 20, blue) + path("M9 13l8-7 7-2 2 6-5 6 2 5-8 2-3 7-5-5zm17 9 10-8 7 4 1 9-6 10-7 4-3-9-5-3z", jade),
  "🍌": path("M7 10q8 22 32 14l4-5 3 4q-8 18-24 16C10 37 4 25 4 13z", gold) + line("M9 20q8 17 26 12", 2.5, shade) + box(4, 7, 5, 7, 2, brown),
  "🍓": path("M7 17q0-9 17-9t17 9c0 10-10 26-17 26S7 27 7 17z", coral) +
    path("M11 11l9 1 4-8 4 8 9-1-7 8-6-4-6 4z", jade) + [15,24,33].map(x => dot(x, 24, 1.7, cream)).join("") + dot(24, 33, 1.7, cream),
  "🥑": path("M24 4c8 0 9 10 15 20q11 20-15 20T9 24C15 14 16 4 24 4z", jade) +
    path("M24 8c5 0 7 10 12 18q8 14-12 14T12 26C17 18 19 8 24 8z", "#b9d36e") + dot(24, 29, 8, brown) + dot(21, 26, 2, tan),
  "🍔": path("M5 20a19 15 0 0 1 38 0z", gold) + box(5, 25, 38, 16, 7, shade) +
    box(4, 25, 40, 8, 4, brown) + path("M4 22h40l-5 6-7-2-7 3-8-3-8 2z", green) +
    line("M16 13l2-1m6-2 2 1m6 2 2 1", 2.3, cream),
  "🍟": line("M10 23L7 8m11 13L16 5m8 18V7m6 15 3-17m3 20 6-14", 5.5, gold) +
    path("M5 20h38l-5 21q-1 4-6 4H16q-5 0-6-4z", red) + line("M19 25q5 5 10 0", 2.8, cream),
  "🥐": path("M4 33q3-17 20-23 17 6 20 23l-9-2-5-7-6 3-6-3-5 7z", shade) +
    path("M10 17l11-7h6l11 7-6 9-8 3-8-3z", gold) + line("M18 14l3 11m9-11-3 11", 2.2, shade),
  "🍪": path("M34 6q-2 11 10 13 4 20-15 25C10 49 0 34 5 20 8 9 21 2 34 6z", tan) +
    [[15,17],[26,14],[31,25],[13,29],[23,35],[36,33]].map(([x,y]) => dot(x,y,2.8,brown)).join(""),
  "🍿": [8,16,24,32,40].map((x,i)=>dot(x,15-i%2*5,6.7,tan) +
    dot(x,15-i%2*5,5.4,i%2 ? gold : cream)).join("") +
    path("M5 18h38l-6 26H11z", coral) + path("M12 18h6l3 26h-6zm18 0h6l-3 26h-6z", cream),
  "🍵": oval(24, 38, 21, 5, lavender) + path("M6 19h36q-2 20-18 20T6 19z", jade) +
    oval(24, 19, 18, 5, green) + line("M19 12q-4-3 1-7m8 7q-4-3 1-7", 2.4, tan),
  "🍷": glass(red, lavender),
  "🍺": line("M34 15h6q8 1 5 10-2 5-11 6", 4.5, tan) + box(7, 10, 29, 33, 4, gold) +
    outlined("M8 15q-8-9 2-10 5-5 10 0 8-6 13 0 8-1 5 10z") + line("M15 22v13m9-13v13", 3.3, shade),
  "🥂": group("rotate(-22 13 24) translate(-2 8) scale(.63 .78)", glass(gold,tan)) +
    group("rotate(22 34 24) translate(20 8) scale(.63 .78)", glass(gold,tan)) + spark(24, 8, 6, coral),
  "🗺": outlined("M4 9l13-4 14 5 13-4v33l-13 4-14-5-13 4z") +
    path("M17 5l14 5v33l-14-5z", tan) + line("M8 31l6-9 10 6 9-13 7 4", 3.3, jade),
  "🧭": dot(24, 24, 20, purple) + dot(24, 24, 16, cream) +
    path("M33 13l-5 15-13 7 5-15z", coral) + path("M15 35l5-15 8 8z", blue) + dot(24, 24, 2, cream),
  "✈": path("M22 5q2-4 4 0l2 12 16 9v5l-16-4v11l5 5v3l-9-3-9 3v-3l5-5V27L4 31v-5l16-9z", blue) +
    line("M24 9v24", 2.2, ice),
  "🚗": path("M8 22l5-12q1-3 5-3h12q4 0 5 3l5 12z", blue) + path("M13 20l4-9h14l4 9z", ice) +
    box(4, 20, 40, 17, 6, coral) + box(7, 33, 8, 9, 3, brown) + box(33, 33, 8, 9, 3, brown) +
    dot(12, 28, 3, cream) + dot(36, 28, 3, cream),
  "🚲": oval(11, 32, 9, 9, brown) + oval(37, 32, 9, 9, brown) + oval(11, 32, 6.3, 6.3, cream) + oval(37, 32, 6.3, 6.3, cream) +
    line("M11 32l8-15h13L22 32H11m11 0-6-17m21 17-6-21h7", 3.1, jade) + line("M12 14h9", 3, ink),
  "🚧": box(8, 26, 5, 15, 2, brown) + box(35, 26, 5, 15, 2, brown) + box(4, 12, 40, 18, 4, gold) +
    path("M10 12h7L8 30H5v-7zm14 0h7l-9 18h-7zm14 0h3l3 3-8 15h-7z", brown),
  "🏖": oval(24, 38, 21, 7, tan) + line("M26 15l-8 23", 3.4, brown) +
    path("M6 20a18 16 0 0 1 34 11z", coral) + path("M17 24q4-11 12-12 7 7 2 16z", cream),
  "🎆": spark(24, 22, 12, gold) + [0,60,120,180,240,300].map(a=>group(`rotate(${a} 24 22)`, line("M24 4v5",3,coral))).join("") + spark(7, 38, 5, purple) + spark(39, 40, 5, jade),
  "🎊": path("M8 34q16 17 32 0L24 15z", lavender) + line("M24 17v23", 2.5, purple) +
    line("M5 8l5 3m7-8 2 5m14-2-3 5m10 5 5-3m-39 9 5 1m29 1 5 2", 3.3, jade) + spark(25, 8, 5, gold),
  "🏅": path("M9 4h12l9 21H18zm30 0H27l-9 21h12z", lavender) + dot(24, 32, 13, shade) +
    dot(24, 31, 10, gold) + spark(24, 31, 6, cream),
  "⚽": dot(24, 24, 20, cream) + path("M24 15l9 7-3 11H18l-3-11zm-17-2 8-7 4 4-7 8zm26-7 8 7-4 5-7-8zm-29 20 7 1 3 9-5 2zm40 0-7 1-3 9 5 2zM18 42l6-6 6 6z", brown) +
    line("M24 15V9m-9 13-8-5m26 5 8-5M18 33l-5 5m17-5 5 5", 1.8, tan),
  "🎮": path("M14 13h20q7 0 9 8l3 12q1 6-5 6l-9-8H16l-9 8q-6 0-5-6l3-12q2-8 9-8z", purple) +
    line("M10 23h10m-5-5v10", 3.2, cream) + dot(34, 21, 2.7, green) + dot(38, 26, 2.7, coral),
  "🧩": path("M9 9h11a5 5 0 1 1 8 0h11v11a5 5 0 1 1 0 8v11H28a5 5 0 1 0-8 0H9V28a5 5 0 1 0 0-8z", green) +
    line("M13 13h6m16 20v2h-7", 2.3, jade),
  "🎨": path("M24 5C7 5 2 16 4 28s14 18 25 14c4-2 0-7 4-10 4-4 11 1 12-7C47 14 37 5 24 5z", tan) +
    [[12,22,green],[17,13,blue],[27,12,purple],[36,17,red],[15,31,cream]].map(([x,y,c])=>dot(x,y,3.8,c)).join(""),
  "🎵": musicNote,
  "🎧": line("M7 28V22a17 17 0 0 1 34 0v6", 5.3, purple) + box(4, 24, 12, 17, 5, lavender) +
    box(32, 24, 12, 17, 5, lavender) + box(11, 25, 6, 15, 3, purple) + box(31, 25, 6, 15, 3, purple),
  "🎬": box(5, 18, 38, 25, 4, purple) + group("rotate(-13 6 18)", box(5, 8, 38, 10, 2, lavender) +
    path("M10 8h6l6 10h-6zm15 0h6l6 10h-6z", cream)) + line("M14 29h20m-20 6h14", 2.3, cream),
  "💻": screen + path("M5 33h38l5 7q0 3-4 3H4q-4 0-4-3z", lavender) + box(17, 37, 14, 3, 1.5, purple),
  "🖥": screen + box(21, 32, 6, 8, 2, purple) + box(12, 39, 24, 4, 2, lavender),
  "📱": box(12, 3, 24, 42, 5, purple) + box(15, 6, 18, 34, 3, ice) + box(20, 7, 8, 2, 1, purple) +
    dot(24, 42, 1.5, cream),
  "🔋": box(18, 2, 12, 6, 2, brown) + box(13, 7, 22, 38, 5, jade) + box(16, 10, 16, 30, 3, green) +
    path("M24 15h5l-5 10h5l-9 10 3-10h-4z", cream),
  "🔧": path("M44 11q-1 12-12 14l-5-1-15 18q-4 4-8 0t0-8l17-16-1-5Q22 2 34 3l-6 8 7 6z", purple) +
    line("M8 38l14-14", 2.4, lavender),
  "🔨": group("rotate(31 24 24)", box(20, 15, 8, 29, 3, brown) + path("M9 6h22q8 0 10 9l-9-2-5 6H9z", lavender) + box(7, 5, 9, 15, 2, purple)),
  "⚙": path("M20 3h8l2 6 4 2 6-2 4 7-4 5v6l4 5-4 7-6-2-4 2-2 6h-8l-2-6-4-2-6 2-4-7 4-5v-6l-4-5 4-7 6 2 4-2zM24 16a8 8 0 1 0 0 16 8 8 0 0 0 0-16z", purple).replace("/>", ' fill-rule="evenodd"/>'),
  "🧪": group("rotate(33 24 24)", path("M17 7h14v29a7 7 0 0 1-14 0z", ice) +
    path("M19 23h10v13a5 5 0 0 1-10 0z", green) + box(15, 5, 18, 5, 2.5, purple) + dot(24, 28, 2.2, cream)),
  "🔍": line("M28 28l13 13", 7, purple) + dot(19, 19, 15, lavender) + dot(19, 19, 11, ice) + line("M12 17q1-5 6-6", 2.5, cream),
  "🔗": group("rotate(-46 24 24)", line("M22 29q-1 2-5 2h-9a7 7 0 0 1 0-14h9q4 0 6 4", 4.2, purple) +
    line("M26 18q1-1 5-1h9a7 7 0 0 1 0 14h-9q-5 0-7-5", 4.2, purple) +
    line("M16 24h15", 4.2, lavender)),
  "📎": group("rotate(26 24 24)", line("M31 14v21a8 8 0 0 1-16 0V12a6 6 0 0 1 12 0v22a2.5 2.5 0 0 1-5 0V15", 3.5, purple)),
  "📁": folder + path("M4 20h40v17q0 4-4 4H8q-4 0-4-4z", gold),
  "📄": path("M9 4h21l10 10v26q0 4-4 4H12q-4 0-4-4z", tan) +
    path("M10 4h19l11 11v24H10z", cream) + path("M29 4v11h11z", tan) + line("M16 21h17m-17 6h17m-17 6h11", 2.1, brown),
  "📝": note + group("translate(7 4) scale(.92)", pencil),
  "✏": pencil,
  "📚": group("translate(0 1) scale(.73)", book(coral)) + group("translate(32 5) rotate(12) scale(.37 .81)", book(purple)) +
    box(3, 32, 40, 11, 3, jade) + box(8, 34, 35, 6, 2, cream),
  "📖": path("M3 9q11-4 21 4 10-8 21-4v29q-11-4-21 4-10-8-21-4z", tan) +
    path("M5 8q11-3 19 5 8-8 19-5v27q-11-3-19 5-8-8-19-5z", cream) +
    line("M24 14v24m-14-22 8 2m-8 5 8 2m12-7 8-2m-8 9 8-2", 2, tan),
  "📊": box(5, 5, 38, 38, 5, cream) + box(11, 25, 6, 11, 1, coral) + box(21, 13, 6, 23, 1, green) + box(31, 20, 6, 16, 1, purple),
  "📈": badge(cream) + line("M10 36h28M10 36V11", 2.1, tan) + line("M13 32l8-11 7 4 10-14m-8 1 8-1v8", 3.3, jade),
  "📉": badge(cream) + line("M10 36h28M10 36V11", 2.1, tan) + line("M13 14l8 10 7-4 10 13m-8-1 8 1v-8", 3.3, red),
  "📋": box(8, 7, 32, 37, 5, tan) + box(12, 11, 24, 29, 3, cream) + box(16, 4, 16, 9, 3, purple) +
    line("M17 21h14m-14 7h14m-14 7h10", 2.2, brown),
  "📆": badge(cream) + box(4, 6, 40, 13, 4, coral) + line("M14 4v8m20-8v8", 3.5, brown) +
    path("M33 42v-9h10z", tan) + line("M17 26h14m-10 7h6", 3, purple),
  "🕒": dot(24, 24, 20, lavender) + dot(24, 24, 16, cream) + line("M24 12v12h11", 3.5, brown) + dot(24, 24, 2.3, coral),
  "⏰": line("M12 37l-4 7m28-7 4 7", 4, brown) + group("translate(2 3) scale(.92)", clock) +
    group("rotate(-35 10 10)", oval(10, 10, 9, 4.5, coral)) + group("rotate(35 38 10)", oval(38, 10, 9, 4.5, coral)),
  "⏳": path("M11 7h26q0 12-9 17 9 5 9 17H11q0-12 9-17-9-5-9-17z", ice) +
    path("M15 13h18q-2 6-9 10-7-4-9-10zm0 25q4-8 9-9 5 1 9 9z", gold) + line("M10 6h28m-28 36h28", 4.5, brown),
  "📣": path("M5 20h11l19-10v28L16 28H5z", gold) + path("M10 27h8l4 14h-7z", shade) +
    box(32, 7, 6, 34, 3, purple) + line("M41 17l5-4m-4 11h4m-5 7 5 4", 2.5, coral),
  "🔓": line("M16 22v-8a8 8 0 0 1 16 0", 4.4, purple) + box(9, 20, 30, 24, 6, gold) + dot(24, 29, 3.5, brown) +
    line("M24 31v5", 3, brown),
  "📷": box(5, 13, 38, 28, 6, purple) + box(11, 8, 12, 7, 2, lavender) + dot(25, 27, 9, ice) + dot(25, 27, 5.5, blue) +
    dot(36, 18, 2.3, gold),
  "🖼": badge(brown) + box(8, 8, 32, 32, 3, ice) + dot(31, 17, 4.5, gold) + path("M9 36l12-17 7 10 5-5 6 12z", jade),
  "🧹": group("rotate(34 24 24)", line("M24 5v23", 5, brown) + path("M17 24h14l6 20H11z", gold) +
    line("M16 30h16m-12 2-2 10m10-10 2 10", 2.3, shade)),
  "🗑": path("M9 14h30l-3 26q0 4-4 4H16q-4 0-4-4z", lavender) +
    line("M6 13h36m-23-2V6h10v5m-10 8 1 17m9-17-1 17", 3, purple),
  "☑": badge(purple) + check,
  "✔": line("M8 25l11 11 21-23", 7, jade),
  "❗": badge(red) + line("M24 13v14", 5, cream) + dot(24, 35, 3, cream),
  "🚫": dot(24, 24, 20, red) + dot(24, 24, 14, cream) + line("M13 13l22 22", 5.5, red),
  "🔴": dot(24, 24, 19, red) + oval(18, 15, 7, 4, coral),
  "🟢": dot(24, 24, 19, jade) + oval(18, 15, 7, 4, green),
  "➡": badge(purple) + arrow,
  "🔄": badge(purple) + line("M11 22a13 13 0 0 1 23-6l3 4m-9 0h9v-9m0 15a13 13 0 0 1-23 6l-3-4m9 0h-9v9",3,cream),
  "➕": line("M24 9v30M9 24h30", 7, purple),
  "➖": line("M9 24h30", 7, purple),
  "♻": [0,120,240].map(a=>group(`rotate(${a} 24 25)`, line("M13 18l6-10q5-6 10 0l5 7m-8-3 8 3 1-8",4.6,jade))).join(""),
};
