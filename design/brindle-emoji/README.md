# brindle's emoji set

The approved look for emoji in Team chat: every standard emoji, in the logo's tan, coral, lavender and green.

- `original.json`: 49 emoji in the approved original style (faces, skull, objects, animals, food), including the final 🤐 😬 🥴. These win over every other source. 🥴 has swirl eyes, so 😵‍💫 needs a clearly different drawing.
- `emoji.mjs`: the first 28 drawn for brindle (48 x 48 SVG), keyed by their Unicode character. They win over the outside sources.
- `suite.mjs`: the prototype that finds art for the rest of the standard list and recolours it (`recolour`, in OKLCH: lightness is kept, hue and chroma move to the nearest palette colour). It needs the packages below beside it in `node_modules`; `node suite.mjs sheet` writes a sample page and prints coverage.

| Source | Package | Used for | Licence |
|---|---|---|---|
| Drawn for brindle | none | `original.json`, the first 28, number keys, © and ® | original, drawn by AI; whether they can be reserved is uncertain |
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

## The original style

Chosen on 2026-12-30 over the recoloured art and a set of dog faces. Common emoji are drawn in it first; rarer ones keep the recoloured art until they are redrawn. Flags are not redrawn.

The app generator uses `original.json` first, then the drawings in `emoji.mjs`, `faces.mjs`, `hands.mjs`, and `everyday.mjs`. The new drawings share shapes in `parts.mjs`. Hand variants use the same geometry with the generator's skin palettes.

Run `node scripts/gen-emoji.mjs --original-sheet` from `app` to regenerate the app artwork and the self-contained `sheet-original.html`. The sheet shows the actual generated artwork at 44px and 20px on light and dark backgrounds. The same command writes SVG grids to `app/node_modules/.cache/brindle-emoji` for raster inspection.

- Flat shapes on a 48 x 48 grid, round line ends, no gradients. Faces are one gold ball with a darker lower edge.
- Eyes always have one small light in them. Without it a face looks dead.
- Each must read at 20px, in light and dark, as the standard emoji it stands for.
- What was rejected, and why: stitched lips (horror), a curved lavender zip (looked like something in the mouth), coral-edged teeth with blush (clown), droopy uneven eyes (drunk), small outlined stars for eyes, a blank stare with a flat mouth, a tiny party hat.
- Keep it simple: two eyes and one mouth say it. Add brows, sweat, blush or props only where the standard emoji has them. Extra detail was rejected on the grimace four times.
- Never trace or adapt another set's drawing.
