# brindle's emoji set

The approved look for emoji in Team chat: every standard emoji, in the logo's tan, coral, lavender and green.

- `emoji.mjs`: 28 emoji drawn for brindle (48 x 48 SVG), keyed by their Unicode character. These win over any other source.
- `suite.mjs`: the prototype that finds art for the rest of the standard list and recolours it (`recolour`, in OKLCH: lightness is kept, hue and chroma move to the nearest palette colour). It needs the packages below beside it in `node_modules`; `node suite.mjs sheet` writes a sample page and prints coverage.

| Source | Package | Used for | Licence |
|---|---|---|---|
| Drawn for brindle | none | the 28, number keys, © and ® | ours |
| Microsoft Fluent Emoji (flat) | `@iconify-json/fluent-emoji-flat` | most of the set, skin tones included | MIT |
| Google Noto Emoji | `@iconify-json/noto` | newer emoji, families, couples, some skin tones | Apache 2.0 |
| flag-icons | `@iconify-json/flag` | country flags, in their real colours | MIT |

The standard list is `emojibase-data` (MIT), already a dependency: 1,923 emoji, 3,963 with skin tones.

Rules:

- A message always carries the standard Unicode character. Only the drawing is brindle's, so older apps, Slack and copied text keep working.
- Skin tones and flags are not recoloured. Neutrals are kept light enough to be seen on the dark canvas.
- The licence notices of all three outside sources ship with the app, and Noto's say that the art was changed.

## Licence texts

`licenses/` holds the originals, fetched from each project on 2026-12-30, because the Iconify packages leave them out.

- Fluent Emoji: `LICENSE` in microsoft/fluentui-emoji.
- flag-icons: `LICENSE` in lipis/flag-icons.
- Noto: the drawings are covered by `2D/svg/LICENSE` in googlefonts/noto-emoji (Apache 2.0; `svg/LICENSE` before September 2026). That repository's top-level `LICENSE` is the Open Font License and is for the fonts, which we don't use. `noto-emoji-svg-NOTICE.txt` is the notice, `noto-emoji-Apache-2.0.txt` the full licence.
