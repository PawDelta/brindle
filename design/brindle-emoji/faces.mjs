import {
  ink, gold, shade, coral, red, lavender, purple, green, jade, cream, blue, ice, tan, brown, mouth,
  path, outlined, line, oval, dot, box, group, face, pair, eye, eyes, happy, shut, squint, smile, frown,
  brows, stern, open, grin, heart, spark, drop, cloud,
} from "./parts.mjs";

const worried = brows + eyes;
const flat = line("M18 32h12");
const pout = line("M19 29q7-4 12 2");
const kiss = line("M23 28q7 0 1 4 6 2-1 4", 2.8);
const tongue = path("M22 31h10v5a5 5 0 0 1-10 0z", coral) + line("M27 33v3", 1.3, red);
const smallHeart = (x, y, size, color) => group(`translate(${x} ${y}) scale(${size})`, heart(color));
const tears = drop(7, 27, .76) + drop(41, 27, .76);
const sweat = drop(38, 14, .85);
const tissue = path("M7 26l18-6 13 8-5 14-18-1z", cream) + line("M15 29l13 3-6 6", 2, tan);
const covering = path("M14 43L9 32q-2-4 2-6l21-5q4-1 5 2t-2 4l-9 2 10-1q5 0 5 4l-3 8q-2 4-8 4z", shade) +
  line("M17 31l12-2m-10 6 16-3m-14 7 14-3", 1.8, brown);
const tinyPalm = (x, y, angle) => group(`translate(${x} ${y}) rotate(${angle})`,
  line("M-6 2v-5m4 3v-8m4 8v-9m4 10v-6", 3.2, shade) + box(-8, -1, 16, 12, 6, gold) +
  line("M-6 6q4-4 8-2", 1.6, brown));
const spiral = x => dot(x, 21, 6.2, cream) +
  line(`M${x-4} 21c-2-6 10-7 9 0-1 5-8 5-8 0 0-3 5-3 5-1`, 2.1, purple);
const glasses = (both = true) => line("M22 20h4", 2.4) +
  `<circle cx="32" cy="20" r="7" fill="none" stroke="${ink}" stroke-width="2.6"/>` +
  (both ? `<circle cx="16" cy="20" r="7" fill="none" stroke="${ink}" stroke-width="2.6"/>` : line("M37 25l5 13", 2, brown));
const steam = group("translate(15 20) scale(.7)", cloud()) + group("translate(-6 20) scale(.55)", cloud());
const horn = path("M8 21Q2 13 6 3q4 7 13 8M40 21q6-8 2-18-4 7-13 8", purple);
const helmet = (body, color, edge) => horn + face(body, color, edge);
const skull = outlined("M10 28Q3 24 6 15 9 5 24 5t18 10q3 9-4 13l-6 3v8H16v-8z") +
  pair(x => eye(x, 21, 4, 4.5)) + path("M24 26l-3 5h6z", brown) + line("M20 35v4m8-4v4", 2, tan);
const cat = body => path("M7 7l13 7h8l13-7 2 19c0 11-8 17-19 17S5 37 5 26z", gold) +
  path("M8 11l8 6-8 4zm32 0-8 6 8 4z", coral) +
  line("M4 29l6 1m-6 7 7-2m33-6-6 1m6 7-7-2", 1.8, brown) +
  path("M21 28h6l-3 4z", red) + body;
const catGrin = group("translate(4 12) scale(.83)", grin(true));
const monkey = (left, right, y) => oval(6, 22, 5, 7, brown) + oval(42, 22, 5, 7, brown) +
  dot(24, 25, 19, brown) + oval(17, 23, 9, 10, tan) + oval(31, 23, 9, 10, tan) +
  oval(24, 33, 11, 8, tan) + eyes + line("M20 34q4 4 8 0", 2) +
  tinyPalm(left, y, -22) + tinyPalm(right, y, 22);
const bubble = color => path("M11 7h26a8 8 0 0 1 8 8v11a8 8 0 0 1-8 8H19L9 42v-8a8 8 0 0 1-6-8V15a8 8 0 0 1 8-8z", color);
const dots = [14, 24, 34].map(x => dot(x, 21, 2.6, cream)).join("");
const heartShine = line("M10 17q0-5 5-6", 2.6, cream);
const ribbon = line("M24 12C5 10 13 0 19 5l5 7c19-2 11-12 5-7l-5 7", 2.7, gold) +
  line("M8 22h32M24 13v26", 3.5, gold);
const swoosh = line("M7 33c-9-7 20-23 32-21 14 2-9 21-24 24", 3.5, purple);

export const smileys = {
  "😃": face(pair(x => eye(x, 19, 3.1, 4.7)) + grin()),
  "😄": face(happy + grin()),
  "😁": face(happy + box(12, 26, 24, 11, 5, cream) + line("M14 31h20", 1.5, brown)),
  "🤣": group("rotate(24 24 24)", face(squint + grin(true) + tears)),
  "🙂": face(eyes + smile),
  "🙃": group("rotate(180 24 24)", face(eyes + smile)),
  "🫠": oval(24, 39, 22, 6, shade) + path("M8 36V20a16 16 0 0 1 32 0v15q0 8-8 7H16q-8 0-8-6z", gold) +
    eye(17, 24) + eye(30, 27) + line("M17 33q8 9 15 1"),
  "🫫": face(eyes + frown + line("M29 5l-5 7 4 4-5 5m-14 9 5 2-1 8", 2.4, brown)),
  "😇": group("translate(2 4) scale(.92)", face(happy + smile)) +
    '<ellipse cx="24" cy="8" rx="14" ry="5" fill="none" stroke="#6fb1ee" stroke-width="3.4"/>',
  "🥰": face(happy + smile) + smallHeart(0, 4, .32, red) + smallHeart(34, 3, .29, red) + smallHeart(33, 30, .32, red),
  "😗": face(eyes + kiss),
  "☺": face(happy + line("M17 28q7 12 14 0", 2.7)),
  "😚": face(shut + kiss),
  "😙": face(happy + kiss),
  "🥲": face(eyes + smile + drop(34, 26, .67)),
  "😋": face(happy + smile + group("translate(7 3) rotate(-15 25 31)", tongue)),
  "😛": face(eyes + smile + tongue),
  "🤪": face(eye(16, 19, 5, 6) + eye(32, 22, 2.3, 3.2) + group("rotate(-13 24 32)", grin() + tongue)),
  "😝": face(squint + grin() + tongue),
  "🤑": face(pair(x => line(`M${x+3} 16h-4q-4 0-3 3 1 2 5 2t2 4h-6m3-12v15`, 1.7, jade)) +
    grin() + box(19, 32, 10, 11, 3, green) + line("M22 36h4m-2-2v6", 1.5, cream)),
  "🤗": face(happy + smile) + tinyPalm(9, 35, -25) + tinyPalm(39, 35, 25),
  "🤭": face(happy + grin()) + covering,
  "🫢": face(eyes + open()) + covering,
  "🫣": face(eyes + frown) + path("M8 40l-3-17q0-5 5-4l2 8V14q0-4 4-4 2 0 2 4v9l2-10q1-4 4-3 3 1 2 5l-1 12 5-11q2-3 5-1 2 1 0 5l-4 11 7-4q4-1 4 3 0 4-7 9-14 8-27 1z", shade) +
    eye(30, 23, 3.1, 4) + line("M12 30l3 6m5-7 3 7", 2, brown),
  "🤫": face(eyes + kiss) + group("translate(14 23) scale(.5)", covering) +
    line("M24 39V26", 6, shade) + line("M22.5 35v-8", 1.4, gold),
  "🫡": group("translate(-4 4) scale(.91)", face(eyes + flat)) +
    group("translate(17 -8) rotate(-9 24 20) scale(.66)", covering),
  "😑": face(line("M12 21h8m8 0h8m-17 11h10")),
  "😶": face(pair(x => eye(x, 23, 3.1, 4.1))),
  "🫥": `<circle cx="24" cy="24" r="19" fill="#fff6e6" stroke="${brown}" stroke-width="3" stroke-dasharray="2 5" stroke-linecap="round"/>` + eyes + flat,
  "😶‍🌫": group("translate(8 0) scale(.68)", face(eyes)) +
    group("translate(1 12) scale(.95 .82)", cloud()) +
    path("M5 19a4 4 0 0 1 3-7 6 6 0 0 1 11 4 4 4 0 0 1-4 5H8z", cream),
  "😒": face(line("M11 18h10m6 0h10", 2.6) + eye(14, 21) + eye(30, 21) + line("M18 33q6-3 12-2")),
  "😮‍💨": group("translate(-1 2) scale(.85)", face(shut + open(4, 5))) +
    group("translate(18 15) scale(.62)", cloud()) + line("M26 32h8m-7 5h12", 2.3, blue),
  "🤥": face(eye(14, 20) + eye(29, 20) + flat) + box(23, 23, 24, 6, 3, brown) + box(24, 23, 22, 4, 2, tan),
  "🫨": group("translate(5 5) scale(.79)", face(eyes + open(4, 5))) +
    line("M5 9l-3 8m1 7-1 9M43 9l3 8m-1 7 1 9", 2.8, purple),
  "🙂‍↔": group("translate(6 6) scale(.75)", face(eyes + smile)) + line("M8 33l-5 5 5 4m32-9 5 5-5 4M3 38h42", 2.8, blue),
  "🙂‍↕": group("translate(2 6) scale(.75)", face(eyes + smile)) + line("M37 14l5-5 5 5m-10 20 5 5 5-5M42 9v30", 2.8, blue),
  "😌": face(shut + smile),
  "😔": face(brows + shut + line("M20 33q4-2 8 0")),
  "😪": face(shut + open(4, 4)) + oval(33, 28, 6, 8, blue) + oval(31, 26, 2, 3, ice),
  "🤤": face(eyes + grin()) + drop(32, 37, .75) + line("M32 34v8", 4, blue),
  "🫩": face(pair(x => oval(x, 24, 6, 4.5, lavender)) + pair(x => eye(x, 20, 2.8, 2.9)) + flat),
  "😷": face(eyes + line("M7 23l10 6m24-6-10 6", 2.5, cream) +
    path("M11 25l13 2 13-2-2 11q-11 9-22 0z", ice) + line("M17 31h14m-12 4h10", 1.8, blue)),
  "🤒": face(worried + frown) + group("rotate(-23 26 33)", box(23, 30, 21, 5, 2.5, cream) + box(32, 31, 9, 3, 1.5, red)),
  "🤕": face(eyes + frown) + path("M8 13Q16 1 31 5l9 8-3 5L8 16z", cream) + line("M14 9l18 5m-3-7 7 4", 1.8, tan),
  "🤢": face(worried + line("M15 33q4-5 8-1t9-1"), "#91cb8d", "#65ab79"),
  "🤮": face(squint + open(10, 7)) + path("M17 33q7-4 14 0l6 10q1 3-4 3H14q-4 0-3-3z", green) +
    line("M22 36l-2 6m7-6 2 6", 2, jade),
  "🤧": face(squint + open()) + tissue,
  "🥵": face(shut + open(8, 6) + tongue, coral, red) + sweat,
  "🥶": face(worried + box(13, 28, 22, 9, 3, cream) + line("M17 32h14", 1.5, purple), ice, blue) +
    path("M9 32l5 4-1 9zm23 5 7-5-4 14z", blue),
  "😵": face(line("M12 16l8 8m0-8-8 8m16-8 8 8m0-8-8 8") + open()),
  "😵‍💫": group("translate(3 4) scale(.88)", face(pair(spiral) + open(4, 4))) +
    spark(9, 9, 5, purple) + spark(39, 9, 6, purple),
  "🤯": path("M5 23h38c0 13-7 21-19 21S5 36 5 23z", gold) +
    path("M7 20l7-7-8-5 13 1 4-8 4 8 13-4-5 9 9 6-13 1-7 6-8-6z", coral) +
    spark(32, 5, 4, lavender) + eye(16, 29, 2.1, 2.5) + eye(32, 29, 2.1, 2.5) + open(4, 4, 37),
  "🤠": face(pair(x => eye(x, 24)) + group("translate(0 5)", grin(true))) +
    path("M11 15l4-11q4-2 9 3 5-5 9-3l4 11q8-3 9 0c0 7-44 9-44 1q1-3 9-1z", brown) + line("M14 13q10 3 20 0", 3, tan),
  "🥸": face(eyes + glasses() + line("M11 11l8 1m10 0 8-1", 3.4) +
    path("M23 30q-6-4-10 1-2 5-6 3 3 7 10 4l7-4 7 4q7 3 10-4-4 2-6-3-4-5-10-1z", ink) + oval(24, 26, 5, 6, coral)),
  "🤓": face(eyes + glasses() + grin() + box(20, 27, 8, 4, 1.4, cream)),
  "🧐": face(eyes + glasses(false) + line("M12 13l8-3m-1 22 10-2", 2.6)),
  "😕": face(eyes + line("M16 34q5-6 16-4")),
  "🫤": face(eyes + line("M17 34l14-5")),
  "😟": face(worried + pout),
  "🙁": face(eyes + line("M17 33q7-5 14 0")),
  "☹": face(eyes + line("M13 36q11-15 22 0", 3.4)),
  "😯": face(eyes + line("M13 12h7m8 0h7", 2.3) + open(3.6, 4.2)),
  "😲": face(pair(x => eye(x, 18, 3.6, 4.8)) + open(8, 9, 32) + box(20, 24, 8, 3, 1, cream)),
  "🫪": group("rotate(-9 24 24)", oval(24, 24, 21, 16, gold) + eye(12, 22, 2.1, 4.5) + eye(34, 20, 4.2, 2.6) +
    line("M14 30q12 9 23-3", 3.6)),
  "🥺": face(brows + pair(x => eye(x, 22, 5, 5.8)) + frown),
  "🥹": face(brows + pair(x => eye(x, 21, 4.6, 5.2)) + line("M12 26q4 3 8 0m8 0q4 3 8 0", 2.6, blue) + smile),
  "😦": face(eyes + path("M14 35q0-9 10-9t10 9q-10-5-20 0z", mouth)),
  "😧": face(worried + open(8, 5, 32) + box(19, 27, 10, 3, 1, cream)),
  "😨": face(path("M4 21a20 20 0 0 1 40 0Q24 12 4 21z", blue) + worried + open(7, 5) + box(20, 28, 8, 2.5, 1, cream)),
  "😰": face(worried + open(7, 5)) + sweat,
  "😥": face(brows + shut + frown + drop(34, 27, .67)),
  "😱": face(path("M4 21a20 20 0 0 1 40 0Q24 11 4 21z", blue) + pair(x => dot(x, 21, 4.7, cream)) + open(6, 9, 33)) +
    oval(8, 35, 4, 9, shade) + oval(40, 35, 4, 9, shade),
  "😖": face(squint + line("M14 33q4-5 8 0t12-1")),
  "😣": face(squint + frown),
  "😞": face(brows + pair(x => line(`M${x-4} 22q4 3 8 1`)) + frown),
  "😓": face(shut + frown) + sweat,
  "😩": face(brows + shut + open(8, 8) + box(20, 25, 8, 3, 1, cream)),
  "😫": face(squint + open(9, 8) + oval(24, 37, 5, 2.5, coral)),
  "🥱": face(shut + open(10, 9)) + group("translate(30 34) rotate(25) scale(1.2)", box(-7, -7, 14, 17, 6, shade) + line("M-4-4v5m4-6v6m4-4v4", 1.5, brown)),
  "😤": face(stern + shut + frown) + steam,
  "😠": face(stern + eyes + frown),
  "🤬": face(stern + eyes + box(8, 27, 32, 11, 3, mouth) + line("M13 31l4 4m0-4-4 4m7-2h4m-2-2v4m6-5v4m0 2h.1m4-6 4 5m0-5-4 5", 1.5, cream), coral, red),
  "😈": helmet(stern + eyes + grin(true), lavender, purple),
  "👿": helmet(stern + eyes + frown, lavender, purple),
  "☠": line("M8 30l32 12M8 42l32-12", 6.5, tan) + line("M8 30l32 12M8 42l32-12", 3.5, cream) +
    [7,41].map(x => dot(x, 30, 4, tan) + dot(x, 30, 2.7, cream) + dot(x, 42, 4, tan) + dot(x, 42, 2.7, cream)).join("") +
    group("translate(7 0) scale(.72)", skull),
  "💩": path("M7 33q-3-9 8-11-3-7 6-10 6-2 6-9 12 7 7 15 9 5 7 13 10 12-8 13H14Q-1 44 7 33z", brown) +
    line("M15 22q12 4 20-4m-25 15q9 5 25 2", 2.5, tan) + pair(x => dot(x, 29, 4, cream) + eye(x, 29, 1.8, 2.4)) +
    line("M21 37q3 3 6 0", 2, cream),
  "🤡": dot(24, 25, 17, cream) + pair(x => dot(x, 16, 6.5, coral), 7, 41) +
    pair(x => dot(x, 24, 5, blue)) + pair(x => eye(x, 24, 2.4, 3.2)) + dot(24, 29, 4, red) + line("M16 34q8 8 16 0", 3, red),
  "👹": path("M9 22L5 4l15 8m19 10L43 4l-15 8", gold) + face(stern + eyes + oval(24, 29, 5, 3, brown) +
    path("M12 33q12 4 24 0l-4 8H16z", mouth) + path("M14 34l4 5 3-4m6 0 3 4 4-5", cream), coral, red),
  "👺": face(stern + eyes + line("M15 36h18"), coral, red) +
    `<path d="M23 24q3-4 8-2l11 4q4 2 2 5-2 3-6 2l-13-3q-5-1-2-6z" fill="#f39165" stroke="${mouth}" stroke-width="2"/>`,
  "👻": path("M10 35V20a14 14 0 0 1 28 0v15l5 5q-7 7-13 1-6 8-12 0-7 6-13-1z", ice) +
    path("M11 27l-7-6q-5 6 6 13m27-7 7-6q5 6-6 13", ice) + eyes + open(4, 5),
  "👽": path("M24 4C9 4 2 17 7 27c4 9 12 17 17 17s13-8 17-17C46 17 39 4 24 4z", green) +
    pair(x => group(`rotate(${x<24 ? -27 : 27} ${x} 24)`, eye(x, 24, 4.5, 6))) + line("M20 35q4 3 8 0", 2.3),
  "👾": path("M9 7h5v5h5v5h10v-5h5V7h5v10h5v24H34v-5h-5v5H19v-5h-5v5H4V17h5z", purple) +
    box(11, 22, 8, 7, 1, cream) + box(29, 22, 8, 7, 1, cream) + box(21, 30, 6, 5, 1, lavender),
  "🤖": line("M24 12V5", 3, purple) + dot(24, 5, 3.7, red) + box(2, 21, 44, 11, 4, purple) +
    box(7, 12, 34, 30, 7, lavender) + pair(x => dot(x, 23, 4, cream) + eye(x, 23, 1.6, 2.4)) +
    box(14, 32, 20, 5, 2.5, ink) + line("M20 33v3m8-3v3", 1.8, cream),
  "😺": cat(eyes + catGrin),
  "😸": cat(happy + catGrin),
  "😹": cat(happy + catGrin + tears),
  "😻": cat(smallHeart(8, 13, .36, red) + smallHeart(23, 13, .36, red) + catGrin),
  "😼": cat(eyes + line("M18 35q8 5 15-3")),
  "😽": cat(shut + kiss),
  "🙀": cat(pair(x => dot(x, 22, 4.7, cream) + eye(x, 22, 2, 3)) + open(4, 5, 36) + oval(9, 35, 4, 7, shade) + oval(39, 35, 4, 7, shade)),
  "😿": cat(brows + eyes + frown + drop(33, 28, .72)),
  "😾": cat(stern + eyes + group("translate(0 3)", frown)),
  "🙈": monkey(16, 32, 21),
  "🙉": monkey(7, 41, 24),
  "🙊": monkey(18, 30, 35),
  "💌": box(4, 11, 40, 27, 5, ice) + line("M7 14l17 14 17-14", 2.6, blue) + smallHeart(14, 16, .42),
  "💘": heart() + line("M5 36l34-24", 3.5, gold) + path("M32 9l13-2-4 13zM5 28l7 2-1 8-8 4 2-8-3-3z", lavender),
  "💝": heart(red) + ribbon,
  "💖": heart(coral) + spark(14, 17, 7, cream) + spark(34, 26, 6, gold) + spark(38, 9, 6, lavender),
  "💗": heart("#f3a9aa") + smallHeart(6, 5, .75, coral) + smallHeart(12, 11, .5, red),
  "💓": smallHeart(5, 5, .79, red) + line("M6 10l-3 7m5 13 4 6m30-26 3 7m-5 13-4 6", 2.8, coral),
  "💞": group("rotate(-19 24 24)", smallHeart(1, 4, .52, coral) + smallHeart(20, 18, .52, red)) +
    line("M24 5q13-3 17 8m-17 30Q11 46 6 35", 2.5, purple),
  "💕": smallHeart(0, 17, .63, red) + smallHeart(25, 1, .44, coral),
  "💟": box(4, 4, 40, 40, 10, purple) + smallHeart(8, 8, .67, cream),
  "❣": smallHeart(6, -1, .75, red) + dot(24, 38, 5, red),
  "💔": heart() + path("M24 9l-6 13 8 1-6 9 4 10 6-13-7-2 7-11z", mouth),
  "❤️‍🔥": path("M14 31Q6 21 14 13q0 7 4 5Q17 9 26 2q-1 8 6 13 3 2 4 7l3-7q7 14-6 22z", gold) + smallHeart(1, 13, .94, red),
  "❤️‍🩹": heart() + group("rotate(-26 24 23)", box(7, 17, 34, 12, 4, cream) + box(19, 17, 10, 12, 1, tan) +
    dot(13, 23, 1.6, tan) + dot(35, 23, 1.6, tan)),
  "🩷": heart("#e98ca5") + heartShine,
  "🧡": heart("#eb9456") + heartShine,
  "💛": heart(gold) + heartShine,
  "💚": heart(green) + heartShine,
  "💙": heart("#5b9ad6") + heartShine,
  "🩵": heart("#99d5ec") + heartShine,
  "💜": heart(purple) + heartShine,
  "🤎": heart(brown) + heartShine,
  "🖤": heart("#3e343d") + line("M10 17q0-5 5-6", 2.6, "#ae9bab"),
  "🩶": heart("#8b929a") + heartShine,
  "🤍": heart(cream).replace("/>", ` stroke="${tan}" stroke-width="2.4" stroke-linejoin="round"/>`) + line("M10 17q0-5 5-6", 2.6, tan),
  "💋": path("M4 23q7-13 15-12l5 4 5-4q8-1 15 12-9 14-20 14T4 23z", red) + path("M8 23l16-3 16 3-16 6z", mouth),
  "💯": group("rotate(-10 24 24)", line("M5 15l5-5v17m5-12q0-5 5-5t5 5v7q0 5-5 5t-5-5zm15 0q0-5 5-5t5 5v7q0 5-5 5t-5-5zM7 34h34M10 40h26", 3.5, red)),
  "💢": line("M10 8q12 4 7 13M38 8q-12 4-7 13M10 40q12-4 7-13m21 13q-12-4-7-13", 4.5, red),
  "🫯": cloud(tan) + spark(20, 23, 9, cream) + spark(34, 14, 7, coral) + line("M4 13l6 3m30 23 5 4M20 5l2 5", 2.8, brown),
  "💥": path("M23 3l5 12 13-7-4 13 10 5-12 5 3 13-13-7-11 7 1-14-13-5 12-5-4-12 10 7z", coral) +
    spark(24, 25, 12, gold),
  "💫": swoosh + spark(36, 14, 10, gold) + spark(9, 29, 5, coral),
  "💦": drop(14, 15, .95) + drop(33, 19, 1.1) + drop(19, 35, .84),
  "💨": group("translate(10 4) scale(.85)", cloud(ice)) + line("M5 20h14M3 27h18M8 34h13", 2.7, blue),
  "🕳": oval(24, 26, 21, 13, brown) + oval(24, 24, 19, 10, ink) + line("M9 28q5 6 17 6", 2, tan),
  "👁‍🗨": bubble(lavender) + path("M9 20q15-17 30 0-15 17-30 0z", cream) + eye(24, 20, 5, 5.5),
  "🗨": bubble(blue) + dots,
  "🗯": path("M24 4l5 6 8-5 2 9 7 1-4 8 4 7-8 2 2 11-11-8-8 4-4-6-9 5 1-8-7-5 7-6-3-8 10 1z", coral) +
    line("M24 14v9m0 5v.4", 3.5, cream),
  "💭": group("translate(2 -2) scale(.95)", cloud(lavender)) + dot(13, 38, 4, purple) + dot(7, 43, 2.6, purple),
  "💤": line("M5 26h12L5 41h12m5-24h10L22 29h10m4-22h8l-8 9h8", 3.5, purple),
};
