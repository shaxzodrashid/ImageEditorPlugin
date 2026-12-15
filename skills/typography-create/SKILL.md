---
name: typography-create
description: Create and place polished rich-text headlines, labels, prices, CTAs, and other typography in Image Editor projects. Use when a design needs transparent text layers with searched local/Google fonts, portable fallback families, size, solid color, per-word linear gradients, bold, italic, underline, strikethrough, wrapping, alignment, safe-zone placement, or PNG/JPEG/PSD delivery.
---

# Typography Create

Use `text_layer_create` for exact final copy. It renders the text into a separate transparent PNG
preview and retains its editable settings. Solid-fill text exports as a PSD Type layer;
gradient runs export as named containers of editable Type spans with native gradient effects.
Spans preserve layout but do not reflow together; longer edits may require adjusting the source canvas.

1. Inspect the brief, approved copy, brand book, design system, canvas, and existing project before
   writing typography. Let the brand system decide type hierarchy, colors, casing, and spacing.
2. Run `system_preflight`, register the workspace, and create or inspect the `.image-work` project.
   Carry the current `expected_revision` through every mutation.
3. If a specific typeface is required, call `font_search` before creating text. Query the desired
   name with `source: local`, `google`, or `all`; choose an exact returned `font_id`, then place it
   in the run's `style.font_id`. Never invent an ID, pass a filesystem path, or pass a font URL.
   Check `system_preflight.outputs.google_fonts`. Managed `broker` mode caches full faces across
   sessions. In `disabled` mode only installed fonts are available. Desktop `direct` mode
   downloads a glyph subset during `text_layer_create`. Check `available_styles` before applying
   bold or italic. Use `sans`, `serif`, or `mono` for a portable fallback. Keep each independently
   styled portion as an ordered `runs` item and split only where a fill or format changes.
4. Give every run a `font_size` and exactly one fill: `color` or `gradient`. Colors are
   `#RRGGBB` or `#RRGGBBAA`. A linear gradient needs two to eight strictly increasing stops from
   `0` to `1`; `angle_degrees: 0` reads left-to-right and angles increase clockwise.
5. Use `bold`, `italic`, `underline`, and `strikethrough` only when they support hierarchy or
   meaning. Set `max_width`, `alignment`, `line_spacing`, and `padding` deliberately for multiline
   text. If a word is wider than `max_width`, reduce its font size or increase the width.
6. Supply integer `x` and `y` coordinates for the new layer. Reposition a created text layer with
   `transform_position`; resize/crop it only when the resulting raster text remains legible.
7. Render and visually inspect a preview. Check copy exactly, including numbers, punctuation, and
   Uzbek/Cyrillic characters when applicable; inspect contrast, line breaks, clipping, and optical
   alignment rather than relying only on the layer rectangle.
8. Mark text, prices, logos, and CTAs as critical in `poster_safe_zone_check`. Open the overlay,
   then call `project_validate` before export. Deliver PNG for alpha, JPEG with an explicit
   flattening background, and PSD when the layer stack is needed. Inspect export warnings.

Use separate runs for a single gradient word:

```json
{
  "name": "Campaign headline",
  "expected_revision": 7,
  "x": 72,
  "y": 128,
  "text": {
    "runs": [
      {
        "text": "Summer ",
        "style": {
          "font_id": "google:9b68aef6bbcc7a584b9dc1cc9b18c283f72a0897cb35e8bf4959f5a919ecf1cc",
          "font_size": 72,
          "color": "#111827"
        }
      },
      {
        "text": "Sale",
        "style": {
          "font_size": 72,
          "bold": true,
          "gradient": {
            "angle_degrees": 0,
            "stops": [
              {"position": 0, "color": "#EC4899"},
              {"position": 1, "color": "#8B5CF6"}
            ]
          }
        }
      }
    ],
    "padding": 4
  }
}
```

The example ID is the `Roboto` result for a `font_search` query; always use the exact ID returned
by the search response for the family you selected.

Return the created layer ID, position, dimensions, preview/overlay path, exact copy reviewed,
safe-zone result, project revision, export paths, and warnings. Explain the editable-span layout for gradient text and report source/font limitations.
Do not claim native Photoshop rendering or full typography fidelity without native verification.
