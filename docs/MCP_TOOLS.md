# MCP tool reference

All tools return one envelope with `ok`, `job_id: null`, identifiers, `outputs`,
`warnings`, `duration_ms`, and a stable `error` on failure.

| Tool | Effect |
|---|---|
| `system_preflight` | Checks ImageMagick, local selection runtime/resources, and credentials |
| `system_capabilities` | Lists implemented features, deferred work, and limits |
| `ai_model_catalog` | Lists model IDs, operations, formats, limits, and credential names |
| `image_search` | Finds current source-attributed images through OpenAI hosted web search |
| `font_search` | Finds installed local font families and Google Fonts for text layers |
| `workspace_register` | Authorizes one session-local filesystem root |
| `ai_generate_image` | Generates candidates and starts a provenance-linked conversation |
| `ai_edit_image` | Edits one or more immutable assets, optionally with a supported mask |
| `ai_continue_edit` | Continues from provider state or the latest generated asset |
| `ai_decompose_layers` | Splits one asset into ordered PNG layers with Nano Banana 3 or Qwen Image Layered |
| `project_create` | Creates a revision-zero `.image-work` directory |
| `project_inspect` | Returns the validated manifest and current layer edit settings |
| `project_update` | Changes the name or canvas background |
| `project_undo` / `project_redo` | Moves through the project's edit history |
| `project_restore_export` | Restores a PNG or PSD export's workspace snapshot as an edit |
| `project_validate` | Checks manifest, asset paths, and checksums |
| `asset_import` | Copies a PNG/JPEG into immutable content-addressed storage |
| `image_inspect` | Returns recorded image metadata and provenance |
| `object_select` | Creates a local immutable foreground selection and mask |
| `background_remove` | Applies a new/existing selection and creates a transparent cutout |
| `layer_add` | Adds a topmost pixel layer |
| `layer_edit` | Revises content, settings, and position on the existing layer ID |
| `layer_duplicate` / `layer_remove` | Duplicates immediately above the source or removes a layer through history |
| `text_layer_create` | Creates rich text with an immutable PNG preview and retained text identity |
| `vector_layer_create` | Creates an editable shape or named vector icon with an immutable PNG preview |
| `transform_crop` | Crops one layer or document bounds |
| `transform_resize` | Resizes one layer or a document |
| `transform_position` | Sets integer top-left layer coordinates |
| `composite_overlay` | Adds a positioned normal-blend overlay |
| `image_render_preview` | Writes a bounded PNG without changing revision |
| `poster_safe_zone_check` | Renders a safe-zone overlay and checks critical layer bounds |
| `export_png` / `export_jpeg` / `export_psd` | Writes and records an atomic delivery export |

PSD exports expose a [portable layer inspection bundle](PSD_LAYER_INSPECTION.md)
with workspace paths and MCP resources.

Every project tool requires `workspace_id` and workspace-relative `project_path`.
Mutations require `expected_revision`; stale callers receive `CONFLICT`. Document resize
requires `content_policy: scale_all | canvas_only`. JPEG requires an explicit background.

## Edit an existing design

Read `project_inspect` and select a layer ID. Its `layer_edits` entry gives the source asset ID,
ordered transforms, optional mask, adjustments, and shadow. Look up the source asset in the
manifest for full `text_content.options`, `vector_content.options`, or image provenance.

Call `layer_edit` with `workspace_id`, `project_path`, `layer_id`, `expected_revision`, and
`changes`. Supply only the fields you want to update. `index` is zero-based from the bottom.

| Change | Input |
|---|---|
| Layer properties | `name`, `x`, `y`, `opacity`, `visible`, `index` |
| Image, text, or vector content | `content` with `kind: image` and `asset_id`, `kind: text` and `text`, or `kind: vector` and `vector`. Text and vector accept their complete creation payloads. |
| Geometry | `transforms` replaces the ordered list. Use `crop` with `x/y/width/height`, `resize` with `width/height/filter/aspect_policy`, or `rotate` with clockwise `degrees`. Rotation expands the viewport around its center. Supply `[]` to restore the original geometry. |
| Mask | Supply `kind: selection` and a `selection_id` for the source asset, or `kind: rectangle` or `ellipse` with source-pixel `bounds`. Controls include `enabled`, `invert`, and `feather` in pixels. Pass `null` to remove the mask. |
| Adjustments | `adjustments` replaces the ordered list. `levels` accepts `input_black`, `input_white`, `gamma`, `output_black`, and `output_white`. `hue_saturation` accepts `hue`, `saturation`, and `lightness`. Each accepts `enabled`. Supply `[]` to remove adjustments. |
| Drop Shadow | `shadow` accepts `enabled`, `color`, `opacity`, `angle`, `distance`, `size`, and `spread`. Pass `null` to remove it. |

Transforms are evaluated in order from the current untransformed source. A replacement can
include new geometry and a new mask in the same call. Run the existing AI tools explicitly to
generate another candidate, then assign that asset to the layer. For a local cutout, attach or
replace its selection on the original source layer to adjust the mask.

To resume from an export, register the original workspace and inspect the project for its latest
revision. Pass that revision and the returned export `id` to `project_restore_export`. The PNG and
PSD export results include `project_path` and `export.source_revision`. Undoing the restore returns
to the previous edit. Fresh exports save a checkpoint without adding an undo step.

`vector_layer_create` takes `workspace_id`, `project_path`, `name`, `vector`,
`expected_revision`, and optional `x=0`, `y=0`, `opacity=1`. It returns the immutable preview
asset, positioned layer and operation, with the incremented project revision. For example,
the `vector` below creates an editable close icon:

```json
{
  "width": 120,
  "height": 120,
  "kind": "icon",
  "icon_name": "close",
  "fill": null,
  "stroke": {"color": "#111111", "width": 8, "cap": "round"},
  "paths": [
    {"closed": false, "knots": [{"anchor": {"x": 20, "y": 20}}, {"anchor": {"x": 100, "y": 100}}]},
    {"closed": false, "knots": [{"anchor": {"x": 20, "y": 100}}, {"anchor": {"x": 100, "y": 20}}]}
  ]
}
```

Paths use viewport-local pixel coordinates and even-odd filling. Each knot has an `anchor` and
optional `preceding`/`leaving` cubic control points; omitted controls coincide with the anchor.
Use `kind=shape` (default) without `icon_name` for ordinary shapes. Use either `paths` with one
paint configuration, or `parts` for a multicolor icon or illustration.
Each part has `name`, `paths`, `fill`/`gradient`, optional `stroke`, `opacity=1`, and `visible=true`.
Parts are ordered bottom-to-top and share the outer viewport. Configure paints on the parts;
the container must not also specify paths, gradient, stroke, or a nondefault fill. Up to 64 parts
are accepted, with a combined preview budget of 100 million pixels and 4096 knots total.
Arbitrary SVG import remains outside this API.
Colors are `#RRGGBB` or `#RRGGBBAA`. Fill defaults to black; set `fill=null` when selecting a
`gradient` (the same stops/angle contract as text) or making a stroke-only shape. At least one
fill or stroke is required. Stroke settings include positive `width` (up to 1024 pixels),
`cap=butt|round|square`, `join=miter|round|bevel`, `miter_limit` (1–100), an even-length
`dash` array of positive pixel dash/gap pairs, and signed `dash_offset`. Strokes are centered.
Limits are 128 subpaths per painted part, 2048 knots per path, 4096 knots total, and a combined
100-million-pixel budget for all part previews.
SVG preview generation uses only validated geometry/paint; no arbitrary markup or URLs are accepted.

PSD export preserves native paths, gradients, stroke settings and the full source/icon metadata.
Crop adds a viewport mask. Gradient coordinates track the original viewport through transforms.
Multicolor icons and nonuniformly scaled strokes use embedded PSD sources with native shape
layers. Their outer smart-object transform preserves unequal x/y scaling without changing the
source stroke configuration. Crops use a viewport mask. Double-click the container in the editor
to edit its vector parts; identical instances have independent sources. Source metadata alone
must not be described as proof of native edit fidelity.

`font_search` is read-only. Supply a nonblank `query` and optional `{ "source": "local" |
"google" | "all", "limit": 1..50 }` (defaults: `all`, 20). It returns display-safe families,
available styles, and opaque `font_id` values. Local searches inspect installed fonts only; Google
searches read the Google Fonts catalog. The tool never returns local file paths or accepts an
arbitrary font path/URL.

Set a search result's exact `font_id` on `text_layer_create`'s `runs[].style` to apply it. For a
Google result, creation fetches only the requested regular/bold and normal/italic TrueType subset
for that run's text from Google Fonts and caches it under the OS temporary directory. Network or
unsupported-font failures return a stable error; retry or select a local/portable font. Without
`font_id`, the existing portable `font_family` (`sans`, `serif`, or `mono`) behavior is unchanged.

`text_layer_create` accepts ordered runs with `font_size`, exactly one solid `color` or linear
`gradient`, and `bold`, `italic`, `underline`, and `strikethrough` controls. A gradient uses 2-8
ordered stops with positions from 0 to 1; angle 0 is left-to-right and increases clockwise. The
renderer writes one transparent PNG asset, then immediately adds it as a normal-blend layer at `x`
and `y`, with optional opacity. It supports a solid sentence plus a gradient word by making them
separate runs:

```json
{
  "name": "Campaign title",
  "expected_revision": 4,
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
    ]
  }
}
```

The example ID is the `Roboto` result for a `font_search` query; always use the exact ID returned
by the search response for the family you selected.

Text remains a transparent raster layer: it can be repositioned, resized, cropped, previewed,
and delivered in PNG/JPEG/PSD. Its immutable asset retains full options and resolved font identities. Solid-fill paragraphs
export as Type layers; gradient paragraphs use named containers of editable Type spans with
gradient effects, retaining the original layout without automatic paragraph reflow.

`export_psd` writes an 8-bit RGB PSD, preserving layer names, order, positions, opacity,
visibility, exact alpha/pixels, and the optional canvas background. Solid-fill text becomes Type
layers; cropped text retains its characters behind a viewport mask. Text containing gradient runs
exports as an editable Type-span container with native gradient effects and its original layout. Vector shapes and named
vector icons export as shape layers with editable paths, paint and stroke settings. Multicolor icons and unevenly scaled strokes retain their original vectors inside embedded PSD
sources with exact outer transforms. See [PSD layer fidelity](PSD_LAYER_FIDELITY.md).

PSD-specific arguments are `include_safe_zone_guides: bool = true` and
`safe_zone_margin_pixels: int | null = null`. Defaults use the existing scaled safe-zone template;
a positive integer requests uniform margins. Margins must leave a nonempty inner area. Supplying
a margin while disabling guides is invalid. Canvases below three pixels in either dimension omit
automatic guides; an explicit invalid margin still fails. Guides do not add layers or print into
pixels. The export record lists their positions and orientations.

The staged file is reopened before atomic commit. Only `metadata_policy: strip` is accepted.
Export records include `backend`, `validation`, `native_fallback_from`, and `warnings`. Editable
text and vectors use the portable backend even when native acceleration is requested, because the optional
native worker only writes pixels. Native-worker crashes remain isolated from MCP.

The `psd-tools-roundtrip` record is not a native Photoshop claim. A rare optional
`photoshopapi-roundtrip` record is also not a native Photoshop claim. The release-only
`tests/test_photoshop_27_compatibility.py` gate must pass on an idle licensed Photoshop 27.8
Windows host before an export is labelled `photoshop-opened`.

`poster_safe_zone_check` is read-only with respect to the manifest and writes only a replaceable
preview under `previews/`. By default it scales the supplied 1080×1350 reference's measured
top/right/bottom/left margins of 64/65/70/65 px to the canvas dimensions. Set `margin_pixels` for
an exact uniform platform or campaign rule. Pass only semantically critical foreground layer IDs
in `critical_layer_ids`; intentional
background/full-bleed layers should not be included. The result contains resolved bounds, layer
bounds, per-edge overflow, an overlay path/checksum, and `visual_review_required: true`.

`status: fail` means at least one designated critical layer crosses the inset. Otherwise the tool
returns `status: review_required`, never an automatic semantic pass: the caller must open the
overlay and verify text, logos, faces, prices, and calls to action in flattened raster content.

`object_select` and `background_remove` accept `method: auto | border | local_model` and
`execution_policy: auto | cpu | accelerator`. Auto selection tries connected border removal first
and dispatches to the installed local model only when the border is unsuitable. Results record
requested/resolved method, runtime profile, actual provider, CPU fallback and reason, model hash,
elapsed time, bounds, coverage, and `local_inference: true`. A supplied `selection_id` must belong
to the same source. Selection, mask/cutout, optional layer, operation, and revision commit atomically.

`image_search` does not require a workspace or mutate projects. Its optional `model` defaults to
`gpt-5.6`, and the calling agent may choose another Responses model that supports `web_search`
image results. Options control 1-20 results, captions, supporting text, search context, hostname
allow/block lists, approximate location, and live versus cached/index-only access. Results retain
canonical image, source-page, and thumbnail URLs. The tool never downloads them automatically.

AI tools never accept raw keys or arbitrary provider URLs. `provider` plus optional `model`
is validated against the catalog before a network request. `AIImageOptions` provides common
format, quality, aspect, resolution, and candidate-count controls; unsupported combinations
return `UNSUPPORTED_FEATURE` or `INVALID_ARGUMENT` rather than silently dropping options.

For Google [layered SVG](AI_PROVIDERS.md#layered-svg-with-editable-text), set
`options.output_format` to `svg` on `ai_generate_image` or a single-input `ai_edit_image`.
The result includes `layered_svg`, `preview_asset_id` and `text_layer_ids`. Editable layers
are added by default for SVG. Set `add_as_layers: false` to keep only the source and preview.

By default, generated raster candidates remain assets until the caller selects one. Set
`add_as_layers: true` only when every returned image should be inserted immediately.
For `ai_decompose_layers`, choose `provider: "google"` for Nano Banana 3. Selecting
`model: "gemini-nano-banana-3"` alone also works. Omitting both selectors keeps Fal Qwen.
Decomposition inserts the full stack by default. Set `options.add_as_layers` to `false`
to save only assets. See [native layer options](AI_PROVIDERS.md#native-png-layers).

Gradient text created with schema 1.7 retains an auxiliary glyph atlas, so PSD export does not
need to load the original fonts. The receiving editor still needs matching fonts for faithful
text editing. Older gradient assets without an atlas are rebuilt only with matching recorded
font fingerprints/layout; unavailable source data returns `TEXT_SOURCE_UNAVAILABLE`. There is
no successful raster fallback for known editable text. The exported spans retain styles and
positions, but edits do not reflow other spans; long replacement text can require adjusting the
embedded canvas/layout. Metadata retains the original paragraph configuration.
