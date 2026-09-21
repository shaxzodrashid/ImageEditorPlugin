# PSD layer fidelity

The PSD layer-fidelity goal is accepted. After the colleague review, the user confirmed:
“Everything is good. Confirmed by our Graphic Designer”. This closes the outstanding manual
acceptance of the review pack, including editable text, gradient spans, cropped images, vectors,
multicolor icons and safe-zone guides.

Acceptance is based on the user's report of the graphic designer's review, alongside the local
checks and independent Photopea checks below. No edited files or Photoshop version were supplied
back to this workspace, and the automated Photoshop 27.8 gate was not run here.

| Requirement | Current implementation | Evidence / verification scope |
| --- | --- | --- |
| Cropped image as displayed | Independent pixel layers, original RGBA, position, opacity, visibility | Exact-byte crop regression and corruption detection in `test_psd_export.py` |
| Solid-fill text | Type records with Unicode UTF-16 runs, resolved font names, size, color/alpha, weight/style, decorations, paragraph alignment/leading and transform | `test_psd_text.py` reopens actual PSDs and checks settings plus cached pixels; manual designer review confirmed by the user |
| Cropped/resized text | Text identity retained on immutable assets, affine mapping plus crop viewport mask | Real ImageMagick project create/crop/resize/export test, including legacy operation recovery |
| Inline gradient text | Named editable container with positioned Type spans and native gradient-overlay effects | Glyph atlas is saved at creation; crop/resize and font-independent export tested; Photopea edited and re-rendered a gradient Type span |
| Shapes as vectors | `vector_layer_create` stores cubic source paths, paint and stroke; PSD writes native shape records | Compound holes, Bézier controls, gradients, stroke settings and crop/resize are tested; uneven strokes use an embedded native-vector document plus an exact outer transform |
| Icons as icons | Named vector icons use editable shapes; multicolor icons contain separate native vector parts in an embedded PSD | Single-paint and multicolor icons were edited in Photopea; duplicate instances remain independently editable; arbitrary SVG import is not implemented |
| Safe-zone edges | Four nonprinting resource-1032 guides by default; optional uniform margin or disable | Exact position/orientation readback, reference scaling, tiny-canvas behavior and unchanged pixels tested |

`export_psd` adds `include_safe_zone_guides` (default true) and `safe_zone_margin_pixels`
(default null). The default guide positions match `poster_safe_zone_check` exactly. A 1080×1350
canvas has vertical guides at x=65 and x=1015, and horizontal guides at y=64 and y=1280.
Guide visibility is controlled by the receiving editor's View settings. The export record reports
guide positions and any layer degradation warnings.

Text asset identity records the full options and PostScript name, family, style, and SHA-256 of
each resolved font. Fonts are referenced, not embedded. The receiving editor needs the matching
fonts for faithful editing. New assets include a glyph atlas when needed, so export does not require installed fonts; older
assets without identity/atlas require matching fonts and a compatible recreation of their original
layout. A mismatch is reported as `TEXT_SOURCE_UNAVAILABLE`, never a silent raster fallback.
Changing the current font installation cannot silently invent a legacy text identity.

The merged PSD preview is composed from immutable layer previews and checked channel by channel.
It carries the PSD transparency marker and white-matted composite RGB; individual layer RGBA is
preserved exactly. This avoids optional compositor dependencies and double application of vector
edge masks.

The PSD preview channel data preserves the project rendering. Native editors can regenerate Type
layer pixels when text changes, so cached-pixel equality alone does not verify native typography
layout. The Photoshop 27.8 opt-in gates cover raster opening plus Type editing, vector-icon
resizing, opening/editing embedded vector and gradient-Type sources, guide count, native PSD save
and before/after PNG rendering. These gates have not run on the current
host. These automated checks remain available for future release verification; manual designer
acceptance has been confirmed by the user.
The current Windows host has no registered `Photoshop.Application` COM server, so the native
gate requires a configured Photoshop verification host.
The user chose colleague review instead: `output/psd-review/PSD-Review-Pack.zip` contains a
1600×1200 synthetic review document, references and a checklist. Its seven CHECK layers (six
panels, two independent icon instances) have been re-opened and inspected locally. The initial
Photopea-rendered sheet differs from the PNG reference by at most one RGB level per channel.
The user confirmed that the graphic designer's review passed. Returned edited files were not
provided; this is recorded as user-reported manual acceptance.

An independent Photopea check on 2026-09-19 recognized solid text as Type (kind 2) and the frame
icon as a shape (kind 3). Text content was changed successfully, but Arial was substituted with
Liberation Sans, so that check does not prove font/layout fidelity. The frame icon's initial
white-background render matched the project exactly. A 125% resize followed by 80% restored the
bounds and hole, with mean RGB differences below one level per channel. The check exposed and
fixed gradient interpolation and anchoring: the corrected edited gradient had mean RGB
differences of 0.126/0.211/0.327 levels in the synthetic fixture. A separate translucent-fill
fixture retained center RGBA (18,52,86,128) and opaque red stroke (255,0,0,255) after editing.
A further smart-object check opened the unscaled 100×80 native shape inside an unevenly resized
layer, edited it, saved it back, and independently reopened Photopea's saved parent PSD. Its
transform remained (10,9,210,9,210,249,10,249), viewport mask remained (20,30,160,180), and the
editable stroke remained 4 pixels. A multicolor camera icon retained separate Body and Lens
shape layers; editing the second of two instances left the first instance's parts unchanged.
The writer now uses the modern PlLd block, terminated smart-object identifiers and linked-data
version 7, following the independent-editor interoperability checks.
These are selected independent-editor checks, not native Adobe Photoshop acceptance or proof for
all possible settings. Browser artifacts are under `output/playwright/` in the working tree.

Implementation references: [Adobe file-format specification](https://www.adobe.com/devnet-apps/photoshop/fileformatashtml/),
[psd-tools layer API](https://psd-tools.readthedocs.io/en/stable/reference/psd_tools.api.layers.html).
The runtime requires psd-tools 1.19 or newer for the mask-authoring API used here. Optional
PhotoshopAPI remains isolated in a child process and is bypassed for text/vector identities.

Multicolor icons and nonuniformly scaled strokes are genuine embedded PSD documents containing
native vector shape layers, not flattened image payloads. Double-click the container to edit its
source shapes and strokes. The outer transform handles the scaling; a linked raster viewport
mask preserves crops. Source content, names, order, per-part opacity and visibility are retained.
Identical-looking project layers receive independent smart-object source identities.

Gradient paragraphs use the user-selected editable-span representation: each painted word/span
is a native Type layer, with font/style/decoration settings and a native Gradient Overlay where
needed. The named container retains the original full paragraph options and layout; spans edit
independently and do not reflow as one paragraph. The container uses the original text viewport;
longer edits may require adjusting its canvas/layout. Only explicit crops add an outer viewport
mask. Type caches store glyph coverage, while the editable effect preserves gradient stops,
angle, interpolation and alpha. The glyph atlas is an immutable auxiliary PNG asset, validated
by the manifest and carried through crop/resize. It contains only glyphs used in the text, not
font files. Atlas and main-preview creation roll back together if the project commit fails.

An independent Photopea check opened a gradient Type span, changed its characters, saved the
embedded source back, and reopened the saved parent PSD. The changed text retained its Type
identity and Gradient Overlay, and the rendered pixels changed with the gradient and alpha.
The first scripted save occurred before asynchronous font loading completed; the check was
repeated after the font engine was ready and the PNG was visually inspected. Font substitution
in that editor means this is not proof of exact font metrics in Adobe Photoshop.

The implementation paths cover all requested layer kinds, and the user has accepted the graphic
designer review. The automated native gate remains a separate, unrun check; manual acceptance
must not be described as an automated Photoshop 27.8 pass. See
[native verification](NATIVE_PSD_VERIFICATION.md).

Local verification:

```powershell
uv run pytest --basetemp=.pytest-psd-full
uv run ruff check .
uv run mypy src
uv run python scripts/check_generated.py
uv run python scripts/smoke_mcp.py .
```
