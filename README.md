# Image Editor Plugin

An installable Codex plugin for source-attributed visual discovery, provider-neutral AI
creation, and deterministic, reproducible image work:

```text
generate/edit → immutable asset → layer/finish → preview → safe-zone review → PNG/JPEG/PSD export
```

## Local object selection and background removal

`object_select` creates an immutable foreground selection and grayscale mask.
`background_remove` applies a new or compatible saved selection and returns a transparent RGBA
cutout, optionally added as a layer. Clean, uniform borders use ImageMagick without loading an ML
model. Complex scenes use pinned `isnet-general-use` inference in a separate local worker.

Selection and removal never send the image, mask, prompt, or telemetry to a provider. Install the
optional local model runtime once (the setup itself downloads pinned packages and model weights):

```powershell
image-editor-background-model install isnet-general-use --profile auto
```

After installation, inference works offline. `auto` prefers a smoke-tested CUDA, DirectML, or
OpenVINO provider and retries recoverable accelerator failures once on CPU. `cpu` forces CPU;
`accelerator` requires the installed non-CPU provider. See
[local background removal](docs/BACKGROUND_REMOVAL.md).

## Image discovery

`image_search` uses OpenAI's hosted Image Search capability through the Responses API. It returns
canonical image URLs with their source pages, thumbnails, captions, optional supporting text, and
clickable citation metadata. Search supports agent-selected compatible models, domain filters,
approximate location, result limits, and live or cached/index-only access.

Search is intentionally read-only and does not require a registered filesystem workspace. The
plugin never downloads or imports a result automatically; review the source page and applicable
rights before using a third-party image.

The canonical source is a versioned `.image-work` project. Imported files and derived
assets are immutable and content-addressed. Every mutation is locked, revision-checked,
recorded, and committed through an atomic manifest replacement.

## AI providers

| Provider | Models | Credential |
|---|---|---|
| OpenAI | GPT Image 2 | `OPENAI_API_KEY` |
| Google | Nano Banana 2, Nano Banana Pro | `GEMINI_API_KEY` |
| Fal AI | Seedream 5.0 Pro, Grok Imagine, Qwen Image Layered | `FAL_KEY` |

GPT Image 2, both Nano Banana models, and Seedream support generation and editing.
Grok Imagine is intentionally generation-only. Qwen Image Layered has a dedicated
semantic decomposition tool. `ai_continue_edit` preserves native Google interaction state;
stateless providers continue from the latest immutable result.

Keys are read only when a provider tool runs. They are never returned, logged, or written
to project manifests. Codex product authentication is separate from an
`OPENAI_API_KEY`; the plugin can use a key inherited by the process that launches Codex.

See [AI provider configuration](docs/AI_PROVIDERS.md) for the full model and option matrix.

## Current boundary

The plugin accepts PNG and JPEG, uses ordered normal-blend pixel layers and immutable selection
masks on an 8-bit sRGB canvas, and exports PNG, explicitly flattened JPEG, or a layered 8-bit RGB
PSD. `font_search` finds installed local font families and Google Fonts. Pass a returned opaque
`font_id` to `text_layer_create` to render a selected face. The desktop plugin requests a
TrueType subset for the text. [Managed Google Fonts](#managed-google-fonts) uses full
faces cached across workers and keeps text inside the editor. `text_layer_create`
deterministically renders styled runs into a separate transparent PNG layer: use solid-color and
gradient runs in the same sentence, with portable font or selected `font_id`, size, bold, italic,
underline, and strikethrough controls. Text assets retain their full settings and resolved font
identities. Solid-fill text exports as Type layers; mixed-gradient text uses named containers of
editable Type spans and gradient effects. Saved glyph atlases allow export without installed
fonts; receiving editors still need matching fonts to edit faithfully. Spans retain the original
layout and do not reflow together. PSD exports include nonprinting safe-zone
guides by default and preserve layer names, bottom-to-top order, positions
(including negative offsets), opacity, visibility, alpha, and an opaque canvas background when
present. The required `psd-tools` backend creates and structurally reopens each staged 8-bit
RGB+alpha PSD before atomic commit. Its actual backend and validator are recorded in export
provenance. PhotoshopAPI is an optional acceleration backend only; it is probe/run in an isolated
child and any unavailable or CPU-incompatible native worker safely falls back to `psd-tools`.
Linux is portable-first unless `IMAGE_EDITOR_PSD_BACKEND=native` is explicitly set. The user confirmed successful manual
review by their graphic designer; the automated Photoshop 27.8 gate has not run here. `vector_layer_create` preserves cubic paths, compound
holes, fills, gradients, strokes, and named vector-icon identity in native PSD shape layers.
Selected Type and shape fixtures have also been opened and edited in Photopea. Designer
acceptance is user-reported; it is separate from automated native verification. Multicolor icons and unevenly resized strokes
preserve their source vectors inside embedded PSDs; double-click the container to edit them.
`layer_edit` revises existing layers, their source content, reversible transforms, masks, Levels,
Hue/Saturation, and Drop Shadow. Every new PNG and PSD export records an editable checkpoint in
the original workspace project. Use `project_restore_export` to resume from that state, or use
undo and redo to move through edits. See the [MCP editing workflow](docs/MCP_TOOLS.md#edit-an-existing-design).

Native Photoshop compatibility has a dedicated opt-in release gate. On an idle licensed Windows
host with Photoshop **27.8**, run the following in PowerShell:

```powershell
$env:IMAGE_EDITOR_RUN_NATIVE_PHOTOSHOP_TEST = '1'
uv run pytest --basetemp=.pytest-tmp tests/test_photoshop_27_compatibility.py
```

It starts Photoshop through COM, opens a layered export with error dialogs enabled, verifies its
canvas and layer names, then closes without saving. The test fails on the wrong Photoshop version,
an open/repair failure, or structural mismatch.

## Poster safe-zone validation

`poster_safe_zone_check` creates a non-mutating overlay preview and checks the rectangular bounds
of explicitly designated critical layers such as titles, logos, prices, faces, and calls to action.
The default inset scales the supplied 1080×1350 reference template's measured margins—64 px top,
65 px right, 70 px bottom, and 65 px left—to the canvas dimensions. Callers can provide a uniform
exact pixel margin when a channel has another rule.

The red perimeter may contain backgrounds and intentional full-bleed decoration. A geometry pass
never counts as final approval: the calling AI must open the returned preview and verify the
flattened content visually, because raster assets do not encode which pixels are semantically
important.

The bundled `$poster-create` skill orchestrates art direction, research, generation/editing,
deterministic composition, and delivery for branded posters and carousels. It requires visual review
of brand-book examples, divergent concept development, rough thumbnail comparison, a selected
visual thesis, source and identity review for real products, controlled campaign variation, and
anti-generic final QA. Deliberate hero reuse may preserve campaign continuity or exact-product truth;
random imagery and repeated static layouts fail. Containment from `poster_safe_zone_check` is only
one gate: planned edge-anchored logos/arrows must also be proven tangent to the returned safe-zone
boundary with zero gap and zero overflow.

## Requirements

- Python 3.12+
- [`uv`](https://docs.astral.sh/uv/)
- ImageMagick 7 available as `magick`, built with PNG, JPEG, and LCMS delegates

`system_preflight` reports missing dependencies and OS-specific remediation. It never
installs or modifies the host.

## Development

```powershell
cd D:\Shakhzod\Javascript\ImageEditorPlugin
uv sync --locked --dev
uv run image-editor-schema
uv run ruff check .
uv run mypy
uv run pytest
```

The core lock pins NumPy to `2.3.5` for legacy Linux CPU compatibility. Do not loosen that pin
without testing the release on the oldest supported CPU baseline.

ImageMagick integration tests skip when preflight fails. Provider tests use fake HTTP and
fake image results, so development verification never spends provider credits.

## Local plugin installation

The repository-local marketplace is `.agents/plugins/marketplace.json`. Add that
marketplace, install the plugin, and start a fresh session:

```powershell
cd D:\Shakhzod\Javascript\ImageEditorPlugin
codex plugin marketplace add .
codex plugin add image-editor@image-editor-local
```

After changing plugin metadata, skills, or tools, reinstall the plugin and open a new Codex thread
so the cache and MCP tool catalog refresh.

Start with `system_preflight`, then register the narrowest filesystem root with
`workspace_register`. Every subsequent path is relative to that root.

## Managed Google Fonts

The Linux MCP server started with `--managed-workspace` checks for a Unix socket at
`/run/image-editor-fonts/broker.sock`. `system_preflight.outputs.google_fonts` reports
`broker`, `disabled` (no socket), or `direct` (desktop). Google Fonts access does not
enable image generation, web search, or any other provider tools.

Run `python -I -m image_editor_plugin.font_broker` separately with a writable
`/run/image-editor-fonts` directory and persistent `/var/cache/image-editor-fonts` storage.
Give the broker no project mounts or credentials. Mount only the socket directory read-only
in editor containers. The ProboxAI repository provides the Compose file and an MCP smoke
test in `deploy/google-fonts/`. An editor without the socket retains installed fonts only.

- `font_search` filters the catalog inside the editor. Choose a returned ID and an
  available style. The current renderer supports regular (400), bold (700) and their
  italic variants. `text_layer_create` retrieves each full face by ID and style.
- The broker downloads metadata from `fonts.google.com`, styles from
  [Google Fonts CSS2](https://developers.google.com/fonts/docs/css2), and TrueType
  assets from `fonts.gstatic.com`. It accepts no custom URLs, redirects or poster text.
- The SQLite cache verifies SHA-256 on reads, refreshes the catalog after one day and
  faces after 30 days, and serves verified stale entries on temporary upstream failure.
  Face payloads are limited to 20 MiB each and 512 MiB total with least-recently-used
  eviction. The catalog, database overhead and transaction journal use additional space.
- If the broker is unreachable, `source: all` returns local results with a warning and
  `source: google` reports an error. Explicit Google IDs never silently change the font.

## Managed ProboxAI pilot

Use `image-editor-mcp --managed-workspace /workspace` from the installed runtime. The operator
launcher must map the authorized writable project to `/workspace` and keep the runtime read-only.
Run the MCP server with an isolated filesystem and network namespace. Select the project using
trusted session state and withhold the editor when a ProboxAI session lacks write permission.
The managed server registers only that exact directory and exposes deterministic tools and installed
fonts. Run the synthetic workflow with `python scripts/smoke_mcp.py --managed`.

On app2, use the operator-owned Git checkout. Fast-forward `main` with
`sudo git -C /srv/proboxai/image-editor-src pull --ff-only origin main`, then run
`sudo bash /srv/proboxai/image-editor-src/deploy/app2/stage-pilot.sh "$commit"` with the
full reviewed commit SHA. The staging script builds from a Git snapshot of that commit and runs
the synthetic workflow under Docker and Bubblewrap. When both checks pass, run
`sudo bash "$pilot_stage/source/deploy/app2/verify-pilot.sh" "$pilot_stage" "$codex" "$codex_sha256"`
with the reported `PILOT_STAGE` directory and the running service's Codex path and SHA-256.
The CLI canary uses a separate Codex home and a synthetic project. Both scripts leave the live
ProboxAI service and its Codex configuration untouched.

### Deploy to the hosted ProboxAI worker

Use the app2 root Bash console with ProboxAI `v0.4.13` active. Set `editor_commit` to the full
published Image Editor commit and run its managed rollout script.

```bash
set -euo pipefail
editor_repo=/srv/proboxai/image-editor-src
editor_commit=REPLACE_WITH_FULL_IMAGE_EDITOR_COMMIT
editor_git() { git -c safe.directory="$editor_repo" -C "$editor_repo" "$@"; }
editor_git fetch --no-tags origin refs/heads/main:refs/remotes/origin/main
editor_git merge-base --is-ancestor "$editor_commit" refs/remotes/origin/main
editor_git show "$editor_commit:deploy/app2/rollout-managed.sh" | bash -s -- "$editor_commit"
```

The rollout builds and tests the rootless worker overlay, keeps the hosted Marketplace package
identity, and uses the existing app2 cutover for the same backend commit. Wait for queued or
running turns to finish if the idle check stops the rollout. The public OpenAPI check requests a
compressed response and allows up to three attempts of 180 seconds. The rollout verifies complete
OpenAPI documents and the PSD inspection routes before printing `APP2_PSD_ROLLOUT=passed`.

## Safe workflow

1. Register a workspace.
2. Create or inspect a `.image-work` project.
3. For visual research, call `image_search`; for generation/editing, call `ai_model_catalog` and
   choose a model whose declared operations match the task.
4. Generate or edit; preserve returned candidates as generated assets.
5. Continue with the returned conversation ID or add the selected asset as a layer.
6. Apply exact crop, resize, and placement with deterministic tools.
7. Render a preview and run `poster_safe_zone_check` for poster/social deliverables.
8. Open the safe-zone preview, resolve every critical-content violation, then validate checksums.
9. Export only after both visual safe-zone review and `project_validate` pass. `export_psd` uses
   `metadata_policy: strip` only and reports its actual backend and structural compatibility tier.

Existing exports are never replaced unless `overwrite: true` is supplied.

See [MCP tools](docs/MCP_TOOLS.md), [project format](docs/PROJECT_FORMAT.md),
[security](docs/SECURITY.md), and [troubleshooting](docs/TROUBLESHOOTING.md).
