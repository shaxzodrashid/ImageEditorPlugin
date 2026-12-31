from __future__ import annotations

import argparse
import asyncio
import base64
import gzip
import hashlib
import io
import json
import sys
from datetime import timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from mcp.types import BlobResourceContents, TextContent
from PIL import Image
from psd_tools import PSDImage
from pydantic import AnyUrl

EXPECTED = {
    "system_preflight",
    "system_capabilities",
    "ai_model_catalog",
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
    "font_search",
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
MANAGED_EXCLUDED = {
    "ai_model_catalog",
    "ai_generate_image",
    "ai_edit_image",
    "ai_continue_edit",
    "ai_decompose_layers",
    "image_search",
}


async def call_editor(
    session: ClientSession,
    tool: str,
    arguments: dict[str, Any],
    *,
    expected_error: str | None = None,
) -> dict[str, Any]:
    result = await session.call_tool(tool, arguments)
    if result.isError:
        raise RuntimeError(f"{tool} returned an MCP protocol error")
    envelope = result.structuredContent
    if envelope is None:
        text = next(
            (block.text for block in result.content if isinstance(block, TextContent)), None
        )
        if text is None:
            raise RuntimeError(f"{tool} returned no tool envelope")
        envelope = json.loads(text)
    if expected_error is not None:
        if envelope["ok"] or envelope["error"]["code"] != expected_error:
            raise RuntimeError(f"{tool} did not return {expected_error}")
    elif not envelope["ok"]:
        raise RuntimeError(f"{tool} failed: {envelope['error']['code']}")
    return envelope


async def smoke(root: Path, workspace: Path | None = None) -> None:
    if workspace is None:
        parameters = StdioServerParameters(
            command="uv",
            args=["run", "--project", ".", "image-editor-mcp"],
            cwd=str(root),
        )
    else:
        # Use the already-installed interpreter and prove the launcher is independent of cwd.
        parameters = StdioServerParameters(
            command=sys.executable,
            args=["-m", "image_editor_plugin.server", "--managed-workspace", str(workspace)],
            cwd=str(workspace.parent),
        )
    async with (
        stdio_client(parameters) as (read, write),
        ClientSession(read, write, read_timeout_seconds=timedelta(seconds=45)) as session,
    ):
        await session.initialize()
        catalog = await session.list_tools()
        names = {tool.name for tool in catalog.tools}
        expected = EXPECTED if workspace is None else EXPECTED - MANAGED_EXCLUDED
        if names != expected:
            raise RuntimeError(f"Unexpected MCP catalog: {sorted(names)}")
        psd_schema = next(tool.inputSchema for tool in catalog.tools if tool.name == "export_psd")
        psd_properties = psd_schema["properties"]
        if psd_properties["include_safe_zone_guides"]["default"] is not True:
            raise RuntimeError("PSD export did not expose default safe-zone guides")
        if "safe_zone_margin_pixels" not in psd_properties:
            raise RuntimeError("PSD export did not expose custom safe-zone margins")
        if psd_properties["include_layer_inspection"]["default"] is not True:
            raise RuntimeError("PSD export did not expose default layer inspection")
        vector_schema = next(
            tool.inputSchema for tool in catalog.tools if tool.name == "vector_layer_create"
        )
        if "parts" not in vector_schema["$defs"]["VectorLayerOptions"]["properties"]:
            raise RuntimeError("Vector authoring did not expose independently painted parts")
        preflight = (await call_editor(session, "system_preflight", {}))["outputs"]
        if workspace is not None:
            managed = preflight["workspace_mode"] == "managed"
            imagemagick_available = preflight["imagemagick"]["available"]
            if not managed or not imagemagick_available:
                raise RuntimeError("Managed runtime or required ImageMagick delegates unavailable")
            capabilities = (await call_editor(session, "system_capabilities", {}))["outputs"]
            if preflight["ai_providers"]["configured"] or "SVG" in capabilities["outputs"]:
                raise RuntimeError("Managed runtime advertised provider credentials or SVG output")
            await managed_workflow(session, workspace)
        print(f"MCP stdio smoke passed with {len(names)} tools.")


async def managed_workflow(session: ClientSession, workspace: Path) -> None:
    await call_editor(
        session,
        "workspace_register",
        {"root": str(workspace.parent)},
        expected_error="WORKSPACE_OUTSIDE_SCOPE",
    )
    registration = await call_editor(session, "workspace_register", {"root": str(workspace)})
    project = {
        "workspace_id": registration["outputs"]["workspace_id"],
        "project_path": "pilot.image-work",
    }
    state = await call_editor(
        session,
        "project_create",
        {**project, "name": "Pilot", "width": 240, "height": 160},
    )
    state = await call_editor(
        session,
        "text_layer_create",
        {
            **project,
            "name": "Pilot heading",
            "text": {"runs": [{"text": "Pilot", "style": {"font_size": 24}}]},
            "x": 20,
            "y": 20,
            "expected_revision": state["revision"],
        },
    )
    state = await call_editor(
        session,
        "vector_layer_create",
        {
            **project,
            "name": "Pilot backing",
            "vector": {
                "width": 40,
                "height": 40,
                "fill": "#C05B2D",
                "paths": [
                    {
                        "knots": [
                            {"anchor": {"x": x, "y": y}}
                            for x, y in [(2, 2), (38, 2), (38, 38), (2, 38)]
                        ]
                    }
                ],
            },
            "x": 20,
            "y": 70,
            "expected_revision": state["revision"],
        },
    )
    state = await call_editor(
        session,
        "vector_layer_create",
        {
            **project,
            "name": "Pilot shape",
            "vector": {
                "width": 40,
                "height": 40,
                "fill": "#163D77",
                "paths": [
                    {"knots": [{"anchor": {"x": x, "y": y}} for x, y in rect]}
                    for rect in (
                        [(2, 2), (38, 2), (38, 38), (2, 38)],
                        [(12, 12), (28, 12), (28, 28), (12, 28)],
                    )
                ],
            },
            "x": 20,
            "y": 70,
            "expected_revision": state["revision"],
        },
    )
    await call_editor(session, "project_validate", project)
    export_ids = {}
    for extension in ("png", "psd"):
        state = await call_editor(
            session,
            f"export_{extension}",
            {
                **project,
                "output_path": f"pilot.{extension}",
                "expected_revision": state["revision"],
            },
        )
        export_ids[extension] = state["outputs"]["export"]["id"]
    with Image.open(workspace / "pilot.png") as preview:
        if preview.size != (240, 160):
            raise RuntimeError("Pilot PNG canvas dimensions changed")
    psd = PSDImage.open(workspace / "pilot.psd")
    if psd.size != (240, 160) or {layer.kind for layer in psd} != {"type", "shape"}:
        raise RuntimeError("Pilot PSD lost its editable heading or shape")
    inspection = state["outputs"]["layer_inspection"]
    if inspection["status"] != "ready":
        raise RuntimeError("Expected a portable inspection bundle from PSD export")

    async def resource(asset: str) -> bytes:
        result = await session.read_resource(AnyUrl(inspection["resources"][asset]))
        content = result.contents[0]
        if not isinstance(content, BlobResourceContents):
            raise RuntimeError("Inspection asset must use the binary resource transport")
        return base64.b64decode(content.blob)

    manifest_bytes, png, map_gzip = await asyncio.gather(
        resource("manifest"), resource("preview"), resource("pick-map")
    )
    manifest = json.loads(manifest_bytes)
    if hashlib.sha256(manifest_bytes).hexdigest() != inspection["revision_id"]:
        raise RuntimeError("Portable manifest revision mismatch")
    if hashlib.sha256((workspace / "pilot.psd").read_bytes()).hexdigest() != manifest["psd_sha256"]:
        raise RuntimeError("Inspection bundle does not match the committed PSD")
    shape = next(layer for layer in manifest["layers"] if layer["name"] == "Pilot shape")
    backing = next(layer for layer in manifest["layers"] if layer["name"] == "Pilot backing")
    pick_map = gzip.decompress(map_gzip)
    width, height = manifest["width"], manifest["height"]
    if len(pick_map) != 2 * width * height:
        raise RuntimeError("Bad pick map size")
    ring = 2 * (75 * width + 25)
    hole = 2 * (90 * width + 40)
    if int.from_bytes(pick_map[ring : ring + 2], "little") != shape["ordinal"]:
        raise RuntimeError("Standalone pick map did not locate the shape")
    if int.from_bytes(pick_map[hole : hole + 2], "little") != backing["ordinal"]:
        raise RuntimeError("A transparent hole did not pass through to the underlying layer")
    with Image.open(io.BytesIO(png)) as preview:
        if (
            preview.size != psd.size
            or preview.getpixel((25, 75)) != (22, 61, 119, 255)
            or preview.getpixel((40, 90)) != (192, 91, 45, 255)
        ):
            raise RuntimeError("Standalone preview did not agree with the selected shape")
    moved = await call_editor(
        session,
        "transform_position",
        {
            **project,
            "layer_id": shape["id"],
            "x": 80,
            "y": 70,
            "expected_revision": state["revision"],
        },
    )
    new_export = await call_editor(
        session,
        "export_psd",
        {**project, "output_path": "moved.psd", "expected_revision": moved["revision"]},
    )
    next_metadata = json.loads(
        (workspace / new_export["outputs"]["layer_inspection"]["manifest_path"]).read_bytes()
    )
    new_shape = next(layer for layer in next_metadata["layers"] if layer["name"] == "Pilot shape")
    if new_shape["id"] != shape["id"] or new_shape["bounds"] == shape["bounds"]:
        raise RuntimeError("The moved layer did not retain its identity and change its bounds")
    state = await call_editor(
        session,
        "layer_edit",
        {
            **project,
            "layer_id": shape["id"],
            "expected_revision": new_export["revision"],
            "changes": {
                "mask": {"kind": "ellipse", "bounds": {"x": 2, "y": 2, "width": 36, "height": 36}},
                "transforms": [{"kind": "rotate", "degrees": 12}],
                "adjustments": [{"kind": "levels", "gamma": 0.75}],
                "shadow": {"distance": 5, "size": 3},
            },
        },
    )
    state = await call_editor(
        session,
        "export_psd",
        {
            **project,
            "output_path": "effects.psd",
            "expected_revision": state["revision"],
        },
    )
    effects = PSDImage.open(workspace / "effects.psd")
    editable = next(layer for layer in effects if layer.name == "Pilot shape")
    child = PSDImage.open(io.BytesIO(editable.smart_object.data))
    if [layer.kind for layer in child] != ["shape", "levels"] or not child[0].has_mask():
        raise RuntimeError("PSD lost its editable shape, mask, or adjustment")
    for export_id in export_ids.values():
        state = await call_editor(
            session,
            "project_restore_export",
            {
                **project,
                "export_id": export_id,
                "expected_revision": state["revision"],
            },
        )
        inspection = (await call_editor(session, "project_inspect", project))["outputs"]
        original = next(
            layer for layer in inspection["manifest"]["layers"] if layer["id"] == shape["id"]
        )
        if original["x"] != 20 or inspection["layer_edits"][shape["id"]]["adjustments"]:
            raise RuntimeError("Restoring a delivery changed its original layer state")


def main() -> None:
    parser = argparse.ArgumentParser(description="Verify the Image Editor MCP runtime.")
    parser.add_argument("root", nargs="?", type=Path, default=Path(__file__).resolve().parents[1])
    parser.add_argument(
        "--managed", action="store_true", help="Verify a throwaway managed project."
    )
    options = parser.parse_args()
    root = options.root.resolve()
    if options.managed:
        with TemporaryDirectory(prefix="image-editor-pilot-") as directory:
            asyncio.run(smoke(root, Path(directory).resolve()))
    else:
        asyncio.run(smoke(root))


if __name__ == "__main__":
    main()
