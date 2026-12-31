export const ink = "#3a2618", gold = "#f7c46c", shade = "#eda94e", coral = "#ea7550",
  red = "#cf5636", lavender = "#a99be0", purple = "#8877cc", green = "#36b98a",
  jade = "#24976e", cream = "#fff6e6", blue = "#6fb1ee", ice = "#cfe5fa",
  tan = "#e0b184", brown = "#8a5636", mouth = "#7c2d22";

export const path = (d, fill) => `<path d="${d}" fill="${fill}"/>`;
export const outlined = (d, fill = cream) =>
  `<path d="${d}" fill="${fill}" stroke="${tan}" stroke-width="2.2" stroke-linejoin="round"/>`;
export const line = (d, width = 3, stroke = ink) =>
  `<path d="${d}" fill="none" stroke="${stroke}" stroke-width="${width}" stroke-linecap="round" stroke-linejoin="round"/>`;
export const oval = (x, y, rx, ry, fill) => `<ellipse cx="${x}" cy="${y}" rx="${rx}" ry="${ry}" fill="${fill}"/>`;
export const dot = (x, y, r, fill) => oval(x, y, r, r, fill);
export const box = (x, y, w, h, r, fill) => `<rect x="${x}" y="${y}" width="${w}" height="${h}" rx="${r}" fill="${fill}"/>`;
export const group = (transform, body) => `<g transform="${transform}">${body}</g>`;
export const ball = (fill = gold, edge = shade) =>
  dot(24, 24, 20, fill) + path("M43.6 20Q41 38 22 38 12 38 5.5 31.5A20 20 0 0 0 43.6 20z", edge);
export const face = (body, fill, edge) => ball(fill, edge) + body;
export const pair = (part, left = 16.5, right = 31.5) => part(left) + part(right);
export const eye = (x, y = 20, rx = 2.8, ry = 3.7) =>
  oval(x, y, rx, ry, ink) + dot(x - rx * .32, y - ry * .35, Math.max(1, rx * .37), "#fff");
export const eyes = pair(x => eye(x));
export const happy = pair(x => line(`M${x-4} 21q4-5 8 0`));
export const shut = pair(x => line(`M${x-4} 20q4 4 8 0`));
export const squint = line("M12 17l7 4-7 3m24-7-7 4 7 3");
export const smile = line("M16 29q8 8 16 0");
export const frown = line("M17 34q7-7 14 0");
export const brows = line("M12 15q4 0 7-3m10 0q3 3 7 3", 2.5);
export const stern = line("M12 14l7 3m10 0 7-3", 2.8);
export const open = (rx = 5, ry = 6, y = 32) => oval(24, y, rx, ry, mouth);
export const grin = (teeth = false) => path("M13 27h22q-1 12-11 12T13 27z", mouth) +
  oval(24, 36, 5, 2.3, coral) + (teeth ? path("M15 27h18v2q0 2-2 2H17q-2 0-2-2z", cream) : "");
export const heart = (color = coral) => path("M24 42C11 33 4 26 4 17 4 6 18 3 24 13 30 3 44 6 44 17c0 9-7 16-20 25z", color);
export const spark = (x, y, r, color = gold) =>
  path(`M${x} ${y-r}q1 ${r-1} ${r} ${r}q${1-r} 1 ${-r} ${r}q-1 ${1-r} ${-r} ${-r}q${r-1}-1 ${r}-${r}z`, color);
export const drop = (x, y, s = 1, color = blue) => group(`translate(${x} ${y}) scale(${s})`,
  path("M0-6q5 7 5 10a5 5 0 0 1-10 0q0-3 5-10z", color));
export const cloud = (color = ice) => path("M12 37a9 9 0 1 1 1-18 12 12 0 0 1 23 3 8 8 0 1 1 1 15z", color);
