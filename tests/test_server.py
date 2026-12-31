from __future__ import annotations

import asyncio

from image_editor_plugin.models import AIProviderId
from image_editor_plugin.providers.catalog import DEFAULT_MODELS
from image_editor_plugin.server import ai_model_catalog, mcp

EXPECTED_TOOLS = {
    "system_preflight",
    "system_capabilities",
    "ai_model_catalog",
    "font_search",
    "image_search",
    "workspace_register",
    "ai_generate_image",
    "ai_edit_image",
    "ai_continue_edit",
    "ai_decompose_layers",
    "project_create",
    "project_update",
    "project_undo",
    "project_redo",
    "project_restore_export",
    "project_inspect",
    "project_validate",
    "asset_import",
    "image_inspect",
    "object_select",
    "background_remove",
    "layer_add",
    "layer_edit",
    "layer_duplicate",
    "layer_remove",
    "text_layer_create",
    "vector_layer_create",
    "transform_crop",
    "transform_resize",
    "transform_position",
    "composite_overlay",
    "image_render_preview",
    "poster_safe_zone_check",
    "export_png",
    "export_jpeg",
    "export_psd",
}


def test_public_tool_catalog_is_complete() -> None:
    tools = asyncio.run(mcp.list_tools())
    assert {tool.name for tool in tools} == EXPECTED_TOOLS


def test_public_models_and_tool_schemas_match() -> None:
    catalog = {entry["model"]: entry for entry in ai_model_catalog()["outputs"]["models"]}
    current = {"gpt-image-2.6-sunburst", "gpt-image-2.6-flare", "gemini-nano-banana-3"}
    assert {key for key, entry in catalog.items() if entry["provider"] != "fal"} == current
    assert DEFAULT_MODELS[AIProviderId.OPENAI].value == "gpt-image-2.6-sunburst"
    assert DEFAULT_MODELS[AIProviderId.GOOGLE].value == "gemini-nano-banana-3"
    assert {key for key, entry in catalog.items() if entry["default"]} == set(
        DEFAULT_MODELS.values()
    )
    for model in current:
        assert catalog[model]["transparency"]
        assert {"generate", "edit", "inpaint", "continue"} <= set(catalog[model]["operations"])
    assert {"decompose", "svg_layering"} <= set(catalog["gemini-nano-banana-3"]["operations"])
    assert [key for key, entry in catalog.items() if "svg" in entry["output_formats"]] == [
        "gemini-nano-banana-3"
    ]
    schemas = {tool.name: tool.inputSchema for tool in asyncio.run(mcp.list_tools())}
    for name in ("ai_generate_image", "ai_edit_image"):
        assert set(schemas[name]["$defs"]["AIModelId"]["enum"]) == set(catalog)
    selectors = schemas["ai_decompose_layers"]["properties"]["model"]
    assert set(selectors["anyOf"][0]["enum"]) == {
        "gemini-nano-banana-3",
        "fal-ai/qwen-image-layered",
    }
