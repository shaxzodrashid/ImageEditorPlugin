from __future__ import annotations

import asyncio
import base64
from io import BytesIO
from pathlib import Path
from unittest.mock import Mock
from xml.etree import ElementTree as ET

import pytest
from PIL import Image
from psd_tools import PSDImage

from image_editor_plugin import server
from image_editor_plugin.ai_service import AIService
from image_editor_plugin.engine import ImageMagickEngine
from image_editor_plugin.errors import EditorError
from image_editor_plugin.files import sha256_file
from image_editor_plugin.layered_svg import parse_svg, project_parts
from image_editor_plugin.models import (
    AIImageOptions,
    AIModelId,
    Canvas,
    ImageFormat,
    LayerPatch,
)
from image_editor_plugin.project import ProjectService
from image_editor_plugin.providers.base import ProviderHttp, ProviderImage, ProviderResponse
from image_editor_plugin.providers.google import GoogleImageAdapter
from image_editor_plugin.providers.registry import ProviderRegistry
from image_editor_plugin.security import WorkspaceRegistry
from image_editor_plugin.text_renderer import RichTextRenderer


def png(color: str) -> bytes:
    buffer = BytesIO()
    Image.new("RGB", (120, 80), color).save(buffer, "PNG")
    return buffer.getvalue()


SVG = f"""<svg xmlns="http://www.w3.org/2000/svg" xmlns:xlink="http://www.w3.org/1999/xlink"
         width="120" height="80" viewBox="0 0 120 80">
  <style>.headline {{ font-size:12px; font-weight:700; fill:#123456 }}</style>
  <g id="Paper"><image width="120" height="80"
     xlink:href="data:image/png;base64,{base64.b64encode(png("white")).decode()}"/></g>
  <g id="Copy" transform="translate(10 5)" text-anchor="middle">
     <text id="Heading" class="headline" x="50" y="25">NEW <tspan fill="red">DAY</tspan></text>
     <text id="Date" font-size="8" x="50" y="42">June 2</text>
  </g>
  <g id="Badge"><rect x="10" y="60" width="20" height="10" fill="#00ff00"/></g>
</svg>""".encode()


def reply(svg: bytes | None = SVG) -> ProviderResponse:
    blocks = [
        {"type": "image", "mime_type": "image/png", "data": base64.b64encode(png("blue")).decode()}
    ]
    if svg is not None:
        blocks.append(
            {"type": "image", "mime_type": "image/svg+xml", "data": base64.b64encode(svg).decode()}
        )
    return ProviderResponse(
        {
            "id": "svg_1",
            "steps": [
                {"type": "user_input", "content": blocks},
                {"type": "model_output", "content": [{"type": "text", "text": "Done"}, *blocks]},
            ],
        },
        {},
    )


@pytest.fixture
def http(monkeypatch: pytest.MonkeyPatch) -> Mock:
    monkeypatch.setenv("GEMINI_API_KEY", "test-gemini-key-value")
    mock = Mock(spec=ProviderHttp)
    mock.post_json.return_value = reply()
    return mock


def test_svg_conversion_request_and_pair(http: Mock) -> None:
    options = AIImageOptions(
        output_format="svg", resolution="1K", aspect_ratio="3:2", thinking_level="high"
    )
    source = ProviderImage(png("black"), "image/png", "poster.png")
    result = GoogleImageAdapter(http).edit(
        AIModelId.NANO_BANANA_3, "Keep all copy", [source], options
    )
    url, headers, payload = http.post_json.call_args.args
    assert url.endswith("/v1beta/interactions") and headers["Api-Revision"] == "2026-05-20"
    assert payload["model"] == "gemini-nano-banana-3"
    assert payload["generation_config"] == {
        "image_config": {"task": "svg_layering"},
        "thinking_level": "high",
    }
    assert payload["response_modalities"] == ["text", "image"]
    assert payload["response_format"] == {
        "type": "image",
        "image_size": "1K",
        "aspect_ratio": "3:2",
    }
    assert not payload["store"] and "previous_interaction_id" not in payload
    assert base64.b64decode(payload["input"][0]["data"]) == source.data
    assert "Keep all copy" in payload["input"][1]["text"]
    assert result.layered_svg == SVG and result.images[0].data == png("blue")


def test_svg_requires_both_outputs_and_single_turn(http: Mock) -> None:
    adapter = GoogleImageAdapter(http)
    options = AIImageOptions(output_format="svg")
    source = ProviderImage(png("green"), "image/png", "base.png")
    for params in [{"resolution": "4K"}, {"num_images": 2}, {"background": "opaque"}]:
        with pytest.raises(EditorError):
            adapter.generate(
                AIModelId.NANO_BANANA_3, "Make", AIImageOptions(output_format="svg", **params)
            )
    for kwargs in [{"mask": source}, {"previous_request_id": "id"}]:
        with pytest.raises(EditorError):
            adapter.edit(AIModelId.NANO_BANANA_3, "Make", [source], options, **kwargs)
    http.post_json.assert_not_called()
    http.post_json.return_value = reply(None)
    with pytest.raises(EditorError, match="both"):
        adapter.generate(AIModelId.NANO_BANANA_3, "Make", options)


@pytest.mark.parametrize(
    "markup",
    [
        b"<!DOCTYPE svg><svg/>",
        b'<svg onload="x"/>',
        b"<svg><script/></svg>",
        b"<svg><foreignObject/></svg>",
        b'<svg><image href="https://example.com/a.png"/></svg>',
        b'<svg><image href="data:image/svg+xml;base64,AA=="/></svg>',
        b'<svg><rect style="fill:url(file:///missing)"/></svg>',
        b'<svg><style>@import "https://example.com/fonts"</style></svg>',
        b'<svg><g><image href="data:image/png;base64,AA=="/></g></svg>',
        b"<html/>",
        b"<svg>",
    ],
)
def test_untrusted_svg_is_rejected(markup: bytes) -> None:
    with pytest.raises(EditorError) as exc:
        parse_svg(markup)
    assert exc.value.code == "PROVIDER_REJECTED"


def test_text_spans_and_viewbox_fit() -> None:
    svg = parse_svg(b"""<svg viewBox="10 10 100 100">
      <text font-size="10" x="20" y="30"><tspan x="20">One</tspan>
        <tspan x="20" dy="1.5em">Two</tspan></text></svg>""")
    parts = list(project_parts(svg, Canvas(width=300, height=200), RichTextRenderer(), []))
    assert [(p.text.runs[0].text, p.x, p.y) for p in parts] == [("One", 70, 40), ("Two", 70, 70)]


@pytest.mark.integration
def test_layered_svg_to_project_text_and_psd(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, http: Mock
) -> None:
    engine = ImageMagickEngine()
    if not engine.preflight()["available"]:
        pytest.skip("ImageMagick 7 is required")
    projects = ProjectService(WorkspaceRegistry(), engine)
    workspace, _ = projects.registry.register(str(tmp_path))
    project = "design.image-work"
    projects.create(workspace, project, "Design", 240, 160)
    monkeypatch.setattr(server, "ai", AIService(projects, ProviderRegistry.default(http)))
    args = {
        "workspace_id": workspace,
        "project_path": project,
        "provider": "google",
        "prompt": "Design a poster",
        "options": {"output_format": "svg"},
        "expected_revision": 0,
    }

    def generate(**overrides):
        _, result = asyncio.run(server.mcp.call_tool("ai_generate_image", args | overrides))
        return result

    http.post_json.return_value = reply(b"<svg><script/></svg>")
    assert generate()["error"]["code"] == "PROVIDER_REJECTED"
    assert projects.inspect(workspace, project).revision == 0
    assert not list((tmp_path / project / "assets/generated").iterdir())
    http.post_json.return_value = reply()
    result = generate()
    assert result["ok"], result
    outputs = result["outputs"]
    assert outputs["conversation_id"] is None
    assert http.post_json.call_args.args[2]["response_format"]["image_size"] == "2K"
    manifest = projects.inspect(workspace, project)
    assert manifest.revision == 1
    assert [layer.name for layer in manifest.layers] == ["Paper", "Heading", "Date", "Badge"]
    paper, heading, date, badge = manifest.layers
    assert outputs["text_layer_ids"] == [heading.id, date.id]
    assert outputs["preview_asset_id"] not in {layer.asset_id for layer in manifest.layers}
    source = tmp_path / project / outputs["layered_svg"]["path"]
    assert source.suffix == ".svg" and sha256_file(source) == outputs["layered_svg"]["sha256"]
    assert len(ET.parse(source).findall(".//{http://www.w3.org/2000/svg}text")) == 2
    assert (badge.x, badge.y) == (20, 120)
    assets = {asset.id: asset for asset in manifest.assets}
    with Image.open(tmp_path / project / assets[paper.asset_id].path) as plate:
        assert plate.convert("RGB").getpixel((120, 50)) == (255, 255, 255)
    text = assets[heading.asset_id].text_content
    assert abs(heading.x + text.width / 2 - 120) <= 0.5
    assert heading.y + projects.text_renderer.first_baseline(text.options) == 60
    first, second = text.options.runs
    assert first.style.bold and first.style.font_size == 24
    assert first.style.color == "#123456FF" and second.style.color == "#FF0000FF"
    assert projects.validate(workspace, project)["valid"]
    patch = LayerPatch.model_validate(
        {
            "content": {
                "kind": "text",
                "text": {"runs": [{"text": "EDIT", "style": {"font_size": 20}}]},
            }
        }
    )
    projects.edit_layer(workspace, project, heading.id, patch, 1)
    projects.export(workspace, project, "design.psd", ImageFormat.PSD, 2, False)
    document = PSDImage.open(tmp_path / "design.psd")
    assert [layer.kind for layer in document] == ["pixel", "type", "type", "pixel"]
    assert document[1].text == "EDIT" and document[2].text == "June 2"
    assert sha256_file(source) == outputs["layered_svg"]["sha256"]
    saved = generate(add_as_layers=False, expected_revision=3)
    assert saved["ok"] and not saved["outputs"]["layers"]
    assert saved["outputs"]["layered_svg"] == outputs["layered_svg"]
    source.write_bytes(b"corrupt")
    assert not projects.validate(workspace, project)["valid"]
