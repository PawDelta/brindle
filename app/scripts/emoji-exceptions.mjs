// Colours encode the name or meaning of these emoji.
export const keepColours = new Set([...(
  "🟥🟧🟨🟩🟦🟪🟫⬛⬜◼◻◾◽▪▫🔴🟠🟡🟢🔵🟣🟤⚫⚪" +
  "❤🧡💛💚💙🩵💜🩷🤎🖤🩶🤍🥇🥈🥉🏅🎖🚥🚦♠♣♥♦"
)]);

// Lift the edges of dark symbols without turning black into a different colour.
export const darkOutlines = new Set([..."⬛◼◾▪⚫🖤🏴♠♣"]);
export const ownColours = new Map([["❤", { "#ea7550": "#e04c4e", "#cf5636": "#bb323f" }]]);

/** @type {Record<string, string>} */
export const flagAliases = { ac: "sh-ac", ta: "sh-ta", ea: "es" };
export const sark = '<rect width="640" height="480" fill="#fff"/>' +
  '<path d="M280 0h80v480h-80zM0 200h640v80H0z" fill="#cf142b"/>' +
  '<path d="M0 0h280v200H0z" fill="#cf142b"/>' +
  '<path id="lion" fill="#f8d548" d="M39 52l25-6 12-13 10 10 28 7 46 1 32-10 9-17 13 6-3 19-22 17-21 4 9 13 24 1 7 9-42 1-19-22-43 1-21 18H57l5-8 14-3 13-19-30 1-17 11-14-7 14-8z"/>' +
  '<use href="#lion" y="80"/>';

// Same paths and cuff colours as the approved hands, with five skin palettes.
export const handColours = [
  ["#fadcbc", "#e8b99a"], ["#edc29b", "#d79f78"], ["#c99468", "#aa744e"],
  ["#a36b45", "#855235"], ["#774e38", "#5b3829"],
];

// Use the same family drawing for the gendered and gender-neutral sequences.
export const familyPeople = new Map([
  ["👨", { adult: true, shirt: "#36b98a" }],
  ["👩", { adult: true, shirt: "#ea7550", longHair: true }],
  ["🧑", { adult: true, shirt: "#a99be0" }],
  ["👦", { shirt: "#6fb1ee" }],
  ["👧", { shirt: "#a99be0", longHair: true }],
  ["🧒", { shirt: "#f7c46c" }],
]);

// Standalone hair components have no source art. Draw the same four silhouettes
// that the people sequences distinguish.
export const hair = [
  '<path fill="#cf5636" d="M7 34C4 14 11 6 26 6s20 11 15 29l-8-9-1-9c-6 7-9 8-17 9l-1 10z"/>',
  '<path fill="#8a5636" d="M10 30a8 8 0 0 1-3-14 8 8 0 0 1 9-7 9 9 0 0 1 15 0 8 8 0 0 1 10 7 8 8 0 0 1-4 14l-5-8-8 3-8-3z"/>',
  '<path fill="#fff6e6" stroke="#a08c7c" stroke-width="2" d="M7 34C4 14 11 6 26 6s20 11 15 29l-8-9-1-9c-6 7-9 8-17 9l-1 10z"/>',
  '<path fill="#e0b184" d="M8 34v-8a16 16 0 0 1 32 0v8l-6-5H14z"/>',
];
