// OKLCH conversion and palette from design/brindle-emoji/suite.mjs.
/** @param {number} c */
const linear = (c) => c <= .04045 ? c / 12.92 : ((c + .055) / 1.055) ** 2.4;
/** @param {number} c */
const gamma = (c) => c <= .0031308 ? 12.92 * c : 1.055 * c ** (1 / 2.4) - .055;

/** @param {string} hex */
function toLch(hex) {
  const [r, g, b] = [1, 3, 5].map((i) => linear(parseInt(hex.slice(i, i + 2), 16) / 255));
  const l = Math.cbrt(.4122214708 * r + .5363325363 * g + .0514459929 * b);
  const m = Math.cbrt(.2119034982 * r + .6806995451 * g + .1073969566 * b);
  const s = Math.cbrt(.0883024619 * r + .2817188376 * g + .6299787005 * b);
  const a = 1.9779984951 * l - 2.428592205 * m + .4505937099 * s;
  const b2 = .0259040371 * l + .7827717662 * m - .808675766 * s;
  return [.2104542553 * l + .793617785 * m - .0040720468 * s, Math.hypot(a, b2),
    (Math.atan2(b2, a) * 180 / Math.PI + 360) % 360];
}

/** @param {number[]} lch */
function toHex([L, C, H]) {
  const a = C * Math.cos(H * Math.PI / 180);
  const b = C * Math.sin(H * Math.PI / 180);
  const l = (L + .3963377774 * a + .2158037573 * b) ** 3;
  const m = (L - .1055613458 * a - .0638541728 * b) ** 3;
  const s = (L - .0894841775 * a - 1.291485548 * b) ** 3;
  const rgb = [4.0767416621 * l - 3.3077115913 * m + .2309699292 * s,
    -1.2684380046 * l + 2.6097574011 * m - .3413193965 * s,
    -.0041960863 * l - .7034186147 * m + 1.707614701 * s];
  return "#" + rgb.map((c) => Math.round(Math.min(1, Math.max(0, gamma(c))) * 255)
    .toString(16).padStart(2, "0")).join("");
}

const anchors = ["#f7c46c", "#ea7550", "#cf5636", "#a99be0", "#8877cc",
  "#36b98a", "#6fb1ee", "#e0b184"].map(toLch);

/** @param {string} hex */
function recolour(hex) {
  const [L, C, H] = toLch(hex);
  if (C < .035) return L < .5 ? toHex([Math.max(.42, L), .035, 50])
    : toHex([Math.min(.975, L), L > .9 ? .02 : .018, 80]);
  const [, near] = anchors.reduce(([best, chosen], anchor) => {
    const distance = Math.abs(((anchor[2] - H + 540) % 360) - 180) + Math.abs(anchor[0] - L) * 18;
    return distance < best ? [distance, anchor] : [best, chosen];
  }, [Infinity, anchors[0]]);
  return toHex([Math.max(.42, L * .8 + near[0] * .2),
    Math.min(near[1] * 1.05, C * .55 + near[1] * .4), near[2]]);
}

/** @param {string} body */
export function paint(body) {
  return body.replace(/((?:fill|stroke|stop-color)=")(#[\da-f]{6}|#[\da-f]{3})"/gi,
    (_, attribute, hex) => {
      const full = hex.length === 4 ? "#" + [...hex.slice(1)].map((c) => c + c).join("") : hex;
      return attribute + recolour(full) + '"';
    });
}
