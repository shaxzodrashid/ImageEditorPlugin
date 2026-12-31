# AI provider configuration

The plugin uses one provider-neutral project contract and model-specific adapters. Call
`ai_model_catalog` at runtime instead of assuming a model supports an operation.

## OpenAI Image Search

`image_search` is a separate read-only discovery tool built on the Responses API hosted
`web_search` tool. It requests `search_content_types` containing `image`, always includes
`web_search_call.results`, and requires a search call so invocation cannot silently produce an
unsearched answer. The default model is `gpt-5.6`; the caller may choose another compatible
Responses model through `options.model` without changing plugin configuration.

Returned `image_result` records include the canonical image URL, source-page URL, optional
thumbnail, and optional caption. Supporting text and URL citations are returned when enabled.
The plugin filters malformed or non-HTTPS URLs, deduplicates images, and does not download or
assert usage rights over third-party content.

## Credentials

Set credentials in the environment that launches Codex:

| Provider | Environment variable |
|---|---|
| OpenAI | `OPENAI_API_KEY` |
| Google Gemini | `GEMINI_API_KEY` |
| Fal AI | `FAL_KEY` (preferred) or `FAL_API_KEY` |

Provider keys are optional until that provider is invoked. `system_preflight` and
`ai_model_catalog` report only whether a usable value is present. Codex/ChatGPT product
authentication is not an OpenAI Platform API key and is not exposed to plugins.

## Capability matrix

| Model ID | Generate | Edit | Continue | Mask | Special |
|---|---:|---:|---:|---:|---|
| `gpt-image-2.6-sunburst` | Yes | Yes | Asset-based | Alpha PNG | OpenAI default for precision |
| `gpt-image-2.6-flare` | Yes | Yes | Asset-based | Alpha PNG | Faster iteration |
| `gemini-nano-banana-3` | Yes | Yes | Native interaction | Binary PNG | Google default, PNG decomposition, layered SVG with live text |
| `bytedance/seedream/v5/pro` | Yes | Yes | Asset-based | No | Fal generation/edit endpoints; up to 10 references |
| `xai/grok-imagine-image` | Yes | No | No | No | Generation-only plugin policy |
| `fal-ai/qwen-image-layered` | No | No | No | No | Decomposes one image into 1-10 RGBA layers |

Google raster continuation stores the returned interaction ID and sends it as
`previous_interaction_id`. OpenAI and Seedream continuation resubmit the latest immutable
result, so the project itself remains the durable conversation record.

## Image options

The plugin accepts PNG and JPEG working assets. Use `background: "transparent"` with PNG
on either OpenAI or Google. Both also accept `auto` and `opaque`.

- **GPT-Image-2.6** accepts up to 16 references and 1–4 outputs per call. Set `quality` to
  `auto`, `low`, `medium`, `high`, `xhigh`, or `max`. The separate `complexity` control accepts
  `low`, `medium`, or `high`. Choose a tier (1K, 2K or 4K) and aspect ratio, or specify both
  dimensions in multiples of 16, up to 3840 px per edge, at most 3:1 and 655,360–8,294,400
  total pixels. For inpainting, supply an alpha PNG matching the first input.
- **Nano Banana 3** accepts up to 14 references. Use one candidate, a supported
  `aspect_ratio`, and an optional `resolution` of `1K`, `2K`, `4K`, or `8K`. Set
  `thinking_level` to `minimal`, `medium`, or `high`. For a hard-mask edit, use one base
  image within the 512²–2K² pixel budget and a matching binary PNG mask. White marks the
  area to change. Black protects the rest. Match the oriented base dimensions.
- **Fal** supports up to ten references for Seedream and generation only for Grok.
  The safety checker defaults to enabled on Seedream and Qwen.

## Layered SVG with editable text

Call `ai_generate_image` with the following arguments for a new design. Use a registered
workspace and the latest project revision.

```json
{
  "workspace_id": "<workspace_id>",
  "project_path": "poster.image-work",
  "provider": "google",
  "prompt": "Design a cream and green poster with a separate leaf illustration. Set the live headline to 'OPEN HOUSE' and the date to 'May 5'.",
  "expected_revision": 0,
  "options": {
    "output_format": "svg",
    "aspect_ratio": "4:5",
    "resolution": "2K",
    "thinking_level": "medium"
  }
}
```

To convert an existing design, use `ai_edit_image` with the same options and one entry in
`input_asset_ids`. Ask for the exact text, a clean background and separate named groups.
The Google Interactions request uses `generation_config.image_config.task = "svg_layering"`.
This is a single turn with one result. Masks and continuation are unavailable. Select
`1K` or `2K` (default). Allow at least 300 seconds. A preview alone fails the request.

- `outputs.layered_svg.path` points to the validated, self-contained SVG relative to the
  project directory. Keep this file for vector paths, named groups and original typography.
- `outputs.preview_asset_id` identifies Google's flattened PNG for visual comparison.
  The plugin keeps it off the layer stack.
- `outputs.text_layer_ids` lists editable text layers. Use `layer_edit` with a text content
  patch to replace a title or restyle a run. The plugin reads live SVG text and spans.
  It cannot recover text already painted into pixels or converted to outlines.
- SVG generation defaults to `add_as_layers: true`. The plugin fits the design to the
  canvas, renders artwork groups to separate pixel layers, and converts text to local
  rich text. Basic positions, transforms, anchor alignment and run styles are supported.
  Fonts, effects and complex layouts can differ. Check warnings and compare with the PNG.
- Set top-level `add_as_layers: false` to save only the source and preview. Local edits
  update the project and its exports. The original SVG remains immutable. Use `export_psd`
  to deliver an edited design with Type layers.

## Native PNG layers

Call `ai_decompose_layers` with a project asset from import, generation, or editing.
For example, replace the workspace and asset IDs and use the current revision.

```json
{
  "workspace_id": "<workspace_id>",
  "project_path": "poster.image-work",
  "source_asset_id": "<asset_id>",
  "expected_revision": 1,
  "provider": "google",
  "options": {
    "num_layers": 3,
    "prompt": "Separate the tabletop, the mug with its shadow, and the flowers.",
    "thinking_level": "high",
    "add_as_layers": true
  }
}
```

Nano Banana 3 uses the prompt to target 3–6 layers including the background (default 4).
The plugin saves the actual count as `returned_layers`. It reads image blocks in model
output order, starting with the inpainted background, then the transparent foregrounds.
These are raster layers. Any text in them remains pixels. Choose SVG conversion for
live text or use `text_layer_create` to typeset new copy. Review the composite because inpainting can change background details.

The plugin retains original PNGs. When inserted layers need to match the source size, it
adds reversible resize transforms. One undo removes the inserted stack. Set
`options.add_as_layers` to `false` to save just the PNGs. Omit `resolution` to follow the
source or choose a Google tier. Allow at least 300 seconds for complex decompositions.

Omitting both provider and model preserves Fal Qwen decomposition (1–10 layers).
`negative_prompt`, `guidance_scale`, `num_inference_steps`, `seed` and `safety_filter`
are Qwen controls. A provider error never triggers a switch to a different service.

## Primary API references

- [OpenAI GPT-Image-2.6 options](https://developers.openai.com/api/docs/guides/image-prompting?model=gpt-image-2.6)
- [OpenAI image generation and editing](https://developers.openai.com/api/docs/guides/image-generation)
- [OpenAI web and image search](https://developers.openai.com/api/docs/guides/tools-web-search#image-search-results)
- [Google Nano Banana image generation](https://aistudio.google.com/docs/image-generation)
- [Google SVG layering](https://aistudio.google.com/docs/image-generation#svg-layering)
- [Google SVG generation and conversion](https://docs.cloud.google.com/gemini/platform/models/capabilities/svg-layering)
- [Google layer decomposition](https://aistudio.google.com/docs/image-generation#layer-decomposition)
- [Fal Seedream 5.0 Pro](https://fal.ai/seedream-5.0)
- [Fal Grok Imagine image API](https://fal.ai/docs/model-api-reference/image-generation-api/xai-grok-imagine-image)
- [Fal Qwen Image Layered API](https://fal.ai/models/fal-ai/qwen-image-layered/api)
