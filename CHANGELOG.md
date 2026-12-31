# Changelog

## 0.11.0 — Layered SVG with editable text

- Generate a native Nano Banana 3 SVG from a prompt or convert one project image.
- Keep the SVG and PNG preview together. Import named artwork and live text into the
  project in one revision. Edit the text locally and retain Type layers in PSD exports.
- Resolve local macOS fonts for imported typography. Report font substitutions.
- Update the app2 worker rollout for ProboxAI v0.24.0. Managed workspaces keep the
  existing offline tool set and marketplace launcher.

## 0.10.0 — GPT-Image-2.6 and Nano Banana 3

- Replace the OpenAI and Google image choices with GPT-Image-2.6 Sunburst and Flare
  and Nano Banana 3. Schema 1.9 keeps historical model records readable.
- Support transparent PNGs, model-specific planning controls and Nano Banana 3 hard masks.
- Add Google to `ai_decompose_layers` for native ordered PNG stacks with editable placement.
  Calls without a provider or model still use Fal Qwen.

## 0.9.4 — Managed Google Fonts

- Search and render Google Fonts through a separate service in managed Linux
  workspaces. A persistent cache reuses full font faces across editor restarts.
  The service never receives poster text. Editors without the socket keep local fonts.
- Include editable project revisions and restoration of earlier exports.

## 0.9.3 — Marketplace version metadata

- Restore the required timestamp suffix in the Codex plugin manifest. The
  portable PSD inspection contract is the same as v0.9.2.

## 0.9.2 — portable PSD layer inspection

- Emit a versioned inspection manifest, PNG preview and gzip pick map
  from the editable PSD's source snapshot.
- Make pinned inspection artifacts available through MCP resources and
  workspace-relative paths.

## 0.9.1 (pilot candidate)

- Add an opt-in managed MCP mode scoped to an operator-selected project directory, with local tools
  and installed fonts only.
- Verify workspace restrictions and editable PNG/PSD delivery through the managed MCP entry point.
- Package the Linux pilot runtime with Python 3.12 and ImageMagick 7.

## 0.9.0 - 2026-09-21

- Record user-confirmed graphic designer acceptance of the PSD review pack. The automated
  Photoshop 27.8 gate remains unrun on the development host.

- Preserve non-Latin and supplementary Unicode PSD layer names using the Unicode name block.
- Add a reproducible PSD review pack with six labeled checks and a colleague checklist.

- Export mixed-gradient text as positioned native Type spans with editable gradient effects inside
  a named container. Preserve full paragraph settings and layout without promising joint reflow.
- Save immutable glyph atlases with text (schema 1.7); export and crop/resize no longer depend on
  installed fonts. Roll back atlas/preview files together on commit failure.
- Remove gradient-text raster fallback. Legacy font/layout mismatches produce an actionable
  `TEXT_SOURCE_UNAVAILABLE` error through the isolated worker.
- Extend native acceptance to edit gradient Type contents and verify before/after rendered pixels.

- Preserve unevenly scaled strokes using embedded PSDs containing their original native vector
  geometry and styles, with an exact outer transform and crop mask; remove the width approximation.
- Add independently painted vector `parts` for multicolor icons, including names, order, opacity
  and visibility. Separate instances have independent embedded source identities (schema 1.6).
- Verify embedded-vector editing and independent multicolor-icon instances in Photopea and add
  embedded-source editing to the opt-in Photoshop acceptance gate.

- Add `vector_layer_create` for native PSD paths, solid/linear-gradient fills, compound holes,
  configurable strokes, and named vector-icon identity; retain sources through crop/resize.
- Anchor vector gradients to source geometry with linear interpolation and independent fill alpha.
  Unevenly scaled strokes now use editable embedded vector sources.
- Write and validate the PSD merged preview directly, including the signed-layer-count alpha
  marker, without requiring an optional vector compositor.
- Add an opt-in Photoshop gate for editing text, resizing a vector icon, and checking guides.

- Retain complete text identity and resolved font fingerprints in schema 1.4 assets; preserve
  crop/resize mappings and recover older text only after a matching render checksum.
- Export solid-fill text as portable PSD Type layers with styles, paragraph settings, and crop
  viewport masks. Gradient text now uses editable spans; manual graphic designer review is now confirmed by the user.
- Add nonprinting PSD safe-zone guides with shared preview geometry and export readback.
- Fix PSD pixel validation to compare RGB channels even when alpha values are identical.

- Add read-only `font_search` for installed local font families and Google Fonts. Its opaque,
  provider-scoped `font_id` can be supplied per rich-text run; local faces are resolved from the
  installed catalog and Google Fonts are downloaded as bounded cached TrueType glyph subsets.
- Preserve the portable `sans`/`serif`/`mono` fallback while documenting the search-then-apply
  typography workflow and rejecting arbitrary font paths and URLs.

## 0.8.0 - 2026-08-01

- Add `text_layer_create`: deterministic rich text rasterization into a transparent PNG asset and
  separate positionable pixel layer. Ordered runs support portable sans/serif/mono fonts, size,
  solid colors or linear gradients, bold, italic, underline, strikethrough, wrapping, alignment,
  and line spacing.
- Preserve the resulting text layer in project previews, safe-zone validation, PNG/JPEG delivery,
  and layered PSD export. PSD text remains a raster pixel layer, not a native Photoshop Type layer.

## 0.7.1 - 2026-07-31

- Make layered PSD export portable by default with `psd-tools`, including structural reopen
  validation for 8-bit RGB+alpha pixel layers, names/order, offsets (including negative offsets),
  opacity, visibility, canvas background, and source alpha.
- Pin the core NumPy dependency to `2.3.5`, the known-compatible release for legacy SSE2 Linux
  hosts, and add a lockfile regression guard against CPU-baseline dependency drift.
- Move PhotoshopAPI to the `photoshopapi` optional extra. Its probe and export remain bounded,
  isolated child processes: native import crashes (including SIGILL) safely fall back to the
  portable exporter without corrupting staged or existing deliveries.
- Record the actual PSD backend, structural validator, and any native fallback in export provenance.
  Linux remains portable-first unless the optional native backend is explicitly requested.

## 0.7.0 - 2026-07-31

- Add atomic layered PSD export for the canonical 8-bit sRGB pixel-layer model. It preserves layer
  names/order/positions/opacity/visibility/alpha, writes a nontransparent canvas background as a
  named pixel layer, reopens staged files for structural validation, records compatibility limits,
  and requires explicit overwrite authorization. Bump the plugin to 0.7.0 and the project schema
  to 1.3.0.
- Add an opt-in Adobe Photoshop 27.8 COM acceptance test. It opens a real layered export with
  repair/error dialogs enabled, verifies its canvas/layers, and closes it without saving; this is the only gate
  that can label an export `photoshop-opened`.
- Add a model-robust creative-direction stage to `poster-create`: rendered brand-example review,
  four-to-six concept territories, three rough thumbnails, visual-thesis selection, anti-generic
  tests, and concept-level iteration before production polish.
- Replace absolute asset/layout uniqueness with controlled campaign coherence and variation.
  Deliberate exact-product or continuity reuse is allowed; unrelated imagery, lazy derivatives,
  generic beauty shots, and repeated static placements fail. Bump the plugin patch version to
  0.6.1; the project schema remains 1.2.0.
- Add the `poster-create` workflow skill for brand-book-first planning, source-verified imagery,
  per-placement asset uniqueness, distinct carousel layouts, exact safe-zone anchoring, pixel-perfect
  alignment, navigation restraint, and final render QA.
- Bump the plugin minor version to 0.6.0; the project schema remains 1.2.0.

## 0.5.1 - 2026-07-29

- Create the Linux worker environment with a copied managed Python interpreter so strict runtime
  path containment accepts the standard venv layout. Bump the plugin patch version to 0.4.3.
- Replace the malformed embedded smoke-test PNG with a structurally validated image and pin NumPy
  2.3.5 for compatibility with legacy x86 VPS CPUs so runtime activation reaches real ONNX
  inference. Bump the plugin patch version to 0.4.2.
- Fix local runtime installation by using a Python 3.12 worker and pinning the compatible
  NumPy/PyMatting/Numba/llvmlite stack instead of allowing uv to backtrack to an obsolete
  llvmlite source release. Installer failures now report a sanitized failing phase and reason.
- Update the MCP smoke catalog for the two background-selection tools introduced in 0.4.0.
- Bump the plugin patch version to 0.4.1; project schema remains 1.2.0.

- Add local-only `object_select` and `background_remove` with connected-border selection, pinned
  isnet/rembg fallback, immutable masks/cutouts, reusable selections, and atomic revision commits.
- Add isolated CPU/CUDA/DirectML/OpenVINO installation, runtime resource checks, actual provider
  and fallback provenance, bounded subprocess execution, model hashing, and offline inference.
- Bump the plugin to 0.4.0 and project schema to 1.2.0; editable per-layer masks remain deferred.

- Add `image_search`, a read-only OpenAI Responses API Image Search integration with
  agent-selectable models, canonical image/source/thumbnail URLs, captions, supporting text,
  citations, domain filters, approximate location, live/cache-only control, and bounded output.
- Force the hosted `web_search` tool when image discovery is invoked, sanitize returned URLs and
  request IDs, deduplicate results, avoid third-party downloads, and preserve stable provider
  errors without exposing credentials or raw responses.
- Add provider-neutral AI generation and conversational editing for GPT Image 2,
  Nano Banana 2, Nano Banana Pro, and Seedream 5.0 Pro.
- Add generation-only Grok Imagine and Qwen Image Layered semantic decomposition.
- Add native Google interaction continuation and asset-based continuation for stateless
  providers.
- Persist generated assets, provider/model provenance, conversations, parent lineage,
  sanitized request IDs, and non-deterministic operations atomically.
- Add capability-gated model discovery, credential-presence preflight, fixed provider host
  allowlists, bounded provider media handling, and stable provider error mapping.
- Add fake-HTTP adapter tests and mock-provider project integration tests with no live calls.
- Fixed `asset_import` on ImageMagick 7 by placing the `identify` subcommand before
  resource-limit options.
- Added safe, failure-specific remediation for decoder, corrupt-input, and resource-limit
  engine errors.
- Added unit and real-ImageMagick regression coverage for metadata inspection.

## 0.1.0 - 2026-07-24

- Add the deterministic Image Editor MVP with 15 synchronous MCP tools.
- Add immutable project assets, revisions, locking, atomic manifests, previews, validation,
  and PNG/JPEG exports.
- Add Windows, Linux, and macOS CI plus edit, compose, and delivery skills.
