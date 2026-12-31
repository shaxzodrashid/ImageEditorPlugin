# Project format

Each project is a `<name>.image-work/` directory:

```text
manifest.json
assets/imported/<sha256>.<extension>
assets/derived/<operation-hash>.png
assets/generated/<sha256>.<extension>
previews/
exports/
.staging/
logs/
```

`manifest.json` follows the authoritative Pydantic model and records schema/plugin
versions, project revision, 8-bit sRGB canvas settings, immutable assets, bottom-to-top
pixel layers, immutable selections, append-only operations, AI conversations, and exports with
checksums and provenance. Schema `1.8.0` adds optional layer edit settings and document history.
Older manifests load with their current design as the starting checkpoint. Known crop, resize,
and cutout operations can recover their source relationships from the operation log.

`layer.asset_id` identifies the current pixels. `layer.edits` links the original asset to ordered
geometry, an optional mask, adjustments, and a drop shadow. Editing a layer keeps its ID and
creates or reuses immutable pixels. Source masks and adjustments apply before geometry, and the
shadow uses the resulting silhouette. Text and vector assets retain their full creation settings.

History snapshots contain the name, canvas, and ordered layers with their asset references. The
history cursor tracks undo and redo independently of the monotonically increasing revision.
PNG and PSD exports record their source revision and snapshot ID. Restore uses that checkpoint
in the original workspace, keeps the previous state available to undo, and retains all export records.

Each selection links one immutable source asset to a same-dimension grayscale mask asset. It
records the requested/resolved method, execution policy, installed runtime profile, provider
actually used, fallback status/reason, local model ID/hash, elapsed time, foreground bounds and
coverage, and safe parameters. Applying a selection never modifies the source: output alpha is
the original alpha multiplied by the selection mask.

Generated assets include provider, resolved model, operation, prompt, input/mask IDs,
sanitized provider request ID, conversation ID, parent assets, non-secret parameters, and
timestamp. Conversations contain ordered turns and the provider session identifier needed
for native continuity. API keys and authorization headers are never project data.
Schema `1.9.0` separates current image model IDs from historical IDs in provenance and
conversations. Old models remain readable. To continue work from a retired model, start a
new edit using its last output asset and a current model.

Schema `1.10.0` adds optional `layered_svg` metadata to a generated PNG preview. It records
the project-relative SVG path under `assets/generated/`, SHA-256, MIME type and live text
element count. Project validation checks both files. SVG imports use the existing image and
rich-text layer formats, so undo and redo apply to the entire insertion in one step.

Rich-text assets are deterministic derived PNGs with transparent backgrounds. Their
`text_layer_create` operation stores the validated ordered text runs (portable font family or a
`font_id` from `font_search`, size, solid color or gradient, bold, italic, underline,
strikethrough, wrapping, alignment, and padding), placement, opacity, and Pillow renderer version.
Each new text asset also retains `text_content`: the complete options, resolved PostScript font
names, font checksums, original dimensions, scale, and offset. This keeps the text identity tied
to its immutable preview. Crop changes its viewport offset; resize scales the mapping using the
actual output dimensions. Identical pixels with different text settings remain distinct assets.

Vector source options contain viewport dimensions, cubic knots with optional control handles,
open/closed compound paths, even-odd fill, solid/gradient paint, stroke configuration, and optional
icon identity. Multi-part sources also retain names, paint, opacity and visibility for each part.
Crop/resize retain the original source plus its scale and offset. Source metadata
is preserved in the PSD alongside native geometry; it is not a replacement for native paths.

Gradient text also retains `atlas_asset_id` and positioned `fragments` in `text_content`. The
atlas is an immutable image asset; fragments reference validated atlas rectangles, source run
indices, glyph bounds and baselines. Glyph masks for gradient spans exclude the gradient paint,
which is encoded as a native PSD effect. Atlas and text preview files are committed atomically
with the project. The full source configuration and atlas survive crop/resize unchanged, with
only their viewport mapping updated. Fonts are not loaded when exporting saved atlases.

The checked-in schema is [project-manifest.schema.json](../schemas/project-manifest.schema.json).
Derived identity hashes the input checksum, resolved parameters, engine name, and engine version.

PSD delivery exports preserve names, order, positions, opacity, visibility, and exact RGBA
preview pixels. Solid-fill text assets become Type layers with character styles and paragraph
settings. Cropped text adds a viewport mask. Transformed raster layers preserve their original
pixels in embedded Smart Objects. Source masks and clipped adjustments travel inside the object,
and the crop viewport and Drop Shadow are native controls on the outer layer. Text
containing gradient runs uses a named container of native Type spans and gradient effects; all
original settings remain in the project. Vector assets retain paths and paint in `vector_content` and export
as native shape layers. Named vector icons also retain `kind=icon` and `icon_name` in project
content and PSD layer metadata. Multi-part icons and unevenly resized strokes export as embedded
PSDs containing native vector layers; outer transforms and viewport masks preserve their geometry. The merged PSD preview preserves transparency and is independent of optional compositors.

Older text assets can be recovered from operation history only if their original render checksum
matches using the currently installed fonts. A mismatch fails export instead of inventing a font.
The staged file is reopened before atomic commit, and export records store the backend, validator,
optional native fallback, warnings, and safe-zone guide positions. Guides use the same geometry as
`poster_safe_zone_check`; they are nonprinting resources and do not alter layer pixels.
Native Adobe Photoshop rendering and text editing have not been verified. See
[PSD layer fidelity](PSD_LAYER_FIDELITY.md) for the current implementation and acceptance gaps.

Normal previews use `preview-r<revision>.png`. Safe-zone reviews use
`safe-zone-r<revision>-t<top>-r<right>-b<bottom>-l<left>.png`. Both are derived, replaceable views that do not increment
the manifest revision and are not delivery exports. Safe-zone reports are returned to the caller;
they are not persisted as manifest approval because final semantic approval requires AI visual
inspection of that exact preview.
