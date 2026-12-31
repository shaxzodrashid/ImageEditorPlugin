from __future__ import annotations

import asyncio
import base64
from io import BytesIO
from pathlib import Path
from typing import Any

import pytest
from PIL import Image
from psd_tools import PSDImage

from image_editor_plugin import server
from image_editor_plugin.ai_service import AIService
from image_editor_plugin.engine import ImageMagickEngine
from image_editor_plugin.errors import EditorError
from image_editor_plugin.models import (
    AIImageOptions,
    AIModelId,
    AIOutputFormat,
    AIResolution,
    ImageFormat,
)
from image_editor_plugin.project import ProjectService
from image_editor_plugin.providers.base import ProviderImage, ProviderResponse
from image_editor_plugin.providers.fal import FalImageAdapter
from image_editor_plugin.providers.google import GoogleImageAdapter
from image_editor_plugin.providers.openai import OpenAIImageAdapter
from image_editor_plugin.providers.registry import ProviderRegistry
from image_editor_plugin.security import WorkspaceRegistry


class FakeHttp:
    def __init__(self, responses: list[ProviderResponse]) -> None:
        self.responses = responses
        self.calls: list[tuple[str, str, dict[str, Any]]] = []

    def post_json(
        self, url: str, headers: dict[str, str], payload: dict[str, Any]
    ) -> ProviderResponse:
        self.calls.append(("json", url, {"headers": headers, "payload": payload}))
        return self.responses.pop(0)

    def post_multipart(
        self,
        url: str,
        headers: dict[str, str],
        fields: dict[str, str],
        files: list[tuple[str, tuple[str, bytes, str]]],
    ) -> ProviderResponse:
        self.calls.append(
            (
                "multipart",
                url,
                {"headers": headers, "fields": fields, "files": files},
            )
        )
        return self.responses.pop(0)

    def get_bytes(self, url: str, allowed_hosts: frozenset[str]) -> tuple[bytes, str]:
        self.calls.append(("get", url, {"allowed_hosts": sorted(allowed_hosts)}))
        return b"remote-image", "image/png"


def encoded(value: bytes = b"image") -> str:
    return base64.b64encode(value).decode("ascii")


def test_openai_generation_maps_unified_options(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OPENAI_API_KEY", "test-openai-key-value")
    http = FakeHttp(
        [
            ProviderResponse(
                {"data": [{"b64_json": encoded(), "revised_prompt": "refined"}]},
                {"request-id": "req_123"},
            )
        ]
    )
    adapter = OpenAIImageAdapter(http)
    result = adapter.generate(
        AIModelId.GPT_IMAGE_2_6_SUNBURST,
        "A studio product photo",
        AIImageOptions(
            width=1024,
            height=1024,
            quality="xhigh",
            complexity="medium",
            output_format=AIOutputFormat.PNG,
        ),
    )

    _, url, call = http.calls[0]
    assert url.endswith("/v1/images/generations")
    assert call["payload"]["model"] == "gpt-image-2.6-sunburst"
    assert call["payload"]["size"] == "1024x1024"
    assert call["payload"]["quality"] == "xhigh"
    assert call["payload"]["complexity"] == "medium"
    assert result.request_id == "req_123"
    assert result.revised_prompt == "refined"
    assert result.images[0].data == b"image"


def test_missing_credential_fails_before_network(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    http = FakeHttp([])
    adapter = OpenAIImageAdapter(http)
    with pytest.raises(EditorError) as caught:
        adapter.generate(AIModelId.GPT_IMAGE_2_6_SUNBURST, "A safe prompt", AIImageOptions())
    assert caught.value.code == "CONFIGURATION_ERROR"
    assert "OPENAI_API_KEY" not in caught.value.safe_message
    assert http.calls == []


def test_google_native_continuation_uses_interaction_id(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("GEMINI_API_KEY", "test-gemini-key-value")
    http = FakeHttp(
        [
            ProviderResponse(
                {
                    "id": "interaction_2",
                    "steps": [
                        {
                            "type": "model_output",
                            "content": [
                                {
                                    "type": "image",
                                    "mime_type": "image/png",
                                    "data": encoded(),
                                }
                            ],
                        }
                    ],
                },
                {},
            )
        ]
    )
    adapter = GoogleImageAdapter(http)
    result = adapter.edit(
        AIModelId.NANO_BANANA_3,
        "Keep everything but translate the headline",
        [],
        AIImageOptions(resolution=AIResolution.TWO_K, aspect_ratio="16:9"),
        previous_request_id="interaction_1",
    )

    payload = http.calls[0][2]["payload"]
    assert payload["previous_interaction_id"] == "interaction_1"
    assert payload["input"].startswith("Keep everything")
    assert payload["response_format"]["image_size"] == "2K"
    assert result.request_id == "interaction_2"


def test_fal_seedream_and_qwen_use_sync_data_uris(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("FAL_KEY", "test-fal-key-value")
    data_uri = f"data:image/png;base64,{encoded()}"
    http = FakeHttp(
        [
            ProviderResponse({"images": [{"url": data_uri}]}, {}),
            ProviderResponse(
                {
                    "images": [{"url": data_uri}, {"url": data_uri}],
                    "seed": 42,
                },
                {},
            ),
        ]
    )
    adapter = FalImageAdapter(http)
    generated = adapter.generate(
        AIModelId.SEEDREAM_5_PRO,
        "Campaign visual",
        AIImageOptions(output_format="png"),
    )
    decomposed = adapter.decompose(
        AIModelId.QWEN_IMAGE_LAYERED,
        ProviderImage(b"source", "image/png", "source.png"),
        {
            "prompt": "Separate the subject",
            "negative_prompt": "",
            "num_inference_steps": 28,
            "guidance_scale": 5.0,
            "num_layers": 2,
            "safety_filter": True,
            "seed": 42,
        },
    )

    generation_payload = http.calls[0][2]["payload"]
    layered_payload = http.calls[1][2]["payload"]
    assert generation_payload["sync_mode"] is True
    assert generation_payload["image_size"] == "auto_2K"
    assert layered_payload["image_url"].startswith("data:image/png;base64,")
    assert layered_payload["num_layers"] == 2
    assert len(generated.images) == 1
    assert len(decomposed.images) == 2
    assert decomposed.metadata["seed"] == 42


def test_grok_is_generation_only(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FAL_KEY", "test-fal-key-value")
    adapter = FalImageAdapter(FakeHttp([]))
    with pytest.raises(EditorError) as caught:
        adapter.edit(
            AIModelId.GROK_IMAGINE,
            "Change it",
            [ProviderImage(b"x", "image/png", "x.png")],
            AIImageOptions(),
        )
    assert caught.value.code == "UNSUPPORTED_FEATURE"


def test_openai_flare_multipart_edit_uses_26_options(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OPENAI_API_KEY", "test-openai-key-value")
    http = FakeHttp([ProviderResponse({"data": [{"b64_json": encoded()}]}, {})])
    image = ProviderImage(b"source", "image/png", "source.png")
    mask = ProviderImage(b"mask", "image/png", "mask.png")
    OpenAIImageAdapter(http).edit(
        AIModelId.GPT_IMAGE_2_6_FLARE,
        "Change the lettering",
        [image],
        AIImageOptions(quality="max", complexity="low", background="transparent"),
        mask=mask,
    )
    method, url, call = http.calls[0]
    assert method == "multipart" and url.endswith("/v1/images/edits")
    assert call["fields"] == {
        "model": "gpt-image-2.6-flare",
        "prompt": "Change the lettering",
        "quality": "max",
        "complexity": "low",
        "background": "transparent",
        "output_format": "png",
        "n": "1",
    }
    assert [part[0] for part in call["files"]] == ["image[]", "mask"]


@pytest.mark.parametrize(
    ("adapter", "model", "params"),
    [
        (OpenAIImageAdapter, AIModelId.GPT_IMAGE_2_6_FLARE, {"resolution": "8K"}),
        (OpenAIImageAdapter, AIModelId.GPT_IMAGE_2_6_SUNBURST, {"aspect_ratio": "1:0"}),
        (OpenAIImageAdapter, AIModelId.GPT_IMAGE_2_6_SUNBURST, {"thinking_level": "high"}),
        (GoogleImageAdapter, AIModelId.NANO_BANANA_3, {"resolution": "0.5K"}),
        (GoogleImageAdapter, AIModelId.NANO_BANANA_3, {"quality": "xhigh"}),
        (GoogleImageAdapter, AIModelId.NANO_BANANA_3, {"complexity": "low"}),
        (GoogleImageAdapter, AIModelId.NANO_BANANA_3, {"num_images": 2}),
        *[
            (adapter, model, {"background": "transparent", "output_format": "jpeg"})
            for adapter, model in [
                (OpenAIImageAdapter, AIModelId.GPT_IMAGE_2_6_FLARE),
                (GoogleImageAdapter, AIModelId.NANO_BANANA_3),
            ]
        ],
    ],
)
def test_incompatible_options_never_reach_network(adapter, model, params) -> None:
    http = FakeHttp([])
    with pytest.raises(EditorError) as error:
        adapter(http).generate(model, "A label", AIImageOptions(**params))
    assert error.value.code == "INVALID_ARGUMENT"
    assert not http.calls


def test_nano_banana_3_transparent_generation(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GEMINI_API_KEY", "test-gemini-key-value")
    http = FakeHttp(
        [ProviderResponse({"output_image": {"data": encoded()}}, {"request-id": "http-id"})]
    )
    result = GoogleImageAdapter(http).generate(
        AIModelId.NANO_BANANA_3,
        "A cutout",
        AIImageOptions(resolution="8K", background="transparent", thinking_level="high"),
    )
    _, url, call = http.calls[0]
    assert url.endswith("/v1beta/interactions")
    assert call["headers"]["Api-Revision"] == "2026-05-20"
    payload = call["payload"]
    assert payload["model"] == "gemini-nano-banana-3"
    assert payload["generation_config"] == {"thinking_level": "high"}
    assert payload["response_format"] == {
        "type": "image",
        "mime_type": "image/png",
        "image_size": "8K",
        "background": "transparent",
    }
    assert result.request_id is None


def _png(mode: str, color: Any, size: tuple[int, int] = (512, 512)) -> bytes:
    stream = BytesIO()
    Image.new(mode, size, color).save(stream, "PNG")
    return stream.getvalue()


def test_nano_banana_3_mask_annotations_and_polarity(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GEMINI_API_KEY", "test-gemini-key-value")
    http = FakeHttp([ProviderResponse({"output_image": {"data": encoded()}}, {})])
    adapter = GoogleImageAdapter(http)
    base = ProviderImage(_png("RGB", "red"), "image/png", "base.png")
    for color in [0, 255]:
        mask = ProviderImage(_png("L", color), "image/png", "mask.png")
        if not color:
            with pytest.raises(EditorError, match="white pixel"):
                adapter.edit(
                    AIModelId.NANO_BANANA_3, "Change it", [base], AIImageOptions(), mask=mask
                )
            assert not http.calls
        else:
            adapter.edit(AIModelId.NANO_BANANA_3, "Change it", [base], AIImageOptions(), mask=mask)
    inputs = http.calls[0][2]["payload"]["input"]
    assert inputs[0]["annotations"] == [{"type": "image_metadata", "reference_type": "base_image"}]
    assert inputs[1]["annotations"] == [{"type": "image_metadata", "reference_type": "mask"}]


def _block(data: bytes, mime: str = "image/png") -> dict[str, str]:
    return {"type": "image", "mime_type": mime, "data": encoded(data)}


def _layer_response(blocks: list[dict[str, str]]) -> ProviderResponse:
    return ProviderResponse(
        {
            "id": "layer_interaction",
            "steps": [
                {"type": "user_input", "content": [_block(b"input")]},
                {"type": "thought", "content": [_block(b"draft")]},
                {
                    "type": "model_output",
                    "content": [{"type": "text", "text": "Layers"}, *blocks[:1]],
                },
                {"type": "model_output", "content": blocks[1:]},
            ],
            "output_image": blocks[-1],
        },
        {},
    )


def test_nano_banana_native_png_stack(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GEMINI_API_KEY", "test-gemini-key-value")
    http = FakeHttp([_layer_response([_block(b"base"), _block(b"prop"), _block(b"title")])])
    result = GoogleImageAdapter(http).decompose(
        AIModelId.NANO_BANANA_3,
        ProviderImage(b"source", "image/jpeg", "source.jpg", (1080, 1350)),
        {
            "num_layers": 3,
            "prompt": "Separate the prop and title.",
            "resolution": "2K",
            "thinking_level": "high",
        },
    )
    payload = http.calls[0][2]["payload"]
    assert payload["store"] is False
    assert payload["response_format"] == {
        "type": "image",
        "aspect_ratio": "4:5",
        "mime_type": "image/png",
        "image_size": "2K",
    }
    assert payload["generation_config"] == {"thinking_level": "high"}
    assert payload["input"][0] == _block(b"source", "image/jpeg")
    prompt = payload["input"][1]["text"]
    assert "3 separate" in prompt and "Separate the prop and title." in prompt
    assert [image.data for image in result.images] == [b"base", b"prop", b"title"]
    assert result.request_id == "layer_interaction"


@pytest.mark.parametrize(
    "blocks",
    [
        [_block(b"flat")],
        [_block(b"too many")] * 7,
        [_block(b"base"), _block(b"jpeg", "image/jpeg"), _block(b"prop")],
        [_block(b"base"), {"type": "image"}, _block(b"other")],
    ],
)
def test_invalid_native_layer_stacks_are_rejected(monkeypatch, blocks) -> None:
    monkeypatch.setenv("GEMINI_API_KEY", "test-gemini-key-value")
    http = FakeHttp([_layer_response(blocks)])
    with pytest.raises(EditorError) as error:
        GoogleImageAdapter(http).decompose(
            AIModelId.NANO_BANANA_3, ProviderImage(b"source", "image/png", "source.png"), {}
        )
    assert error.value.code == "PROVIDER_REJECTED"


@pytest.mark.integration
def test_mcp_nano_banana_layers_round_trip_psd_and_undo(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    engine = ImageMagickEngine()
    if not engine.preflight()["available"]:
        pytest.skip("ImageMagick 7 is required")
    monkeypatch.setenv("GEMINI_API_KEY", "test-gemini-key-value")
    projects = ProjectService(WorkspaceRegistry(), engine)
    workspace, _ = projects.registry.register(str(tmp_path))
    project = "layers.image-work"
    projects.create(workspace, project, "Layers", 64, 64)
    (tmp_path / "input.png").write_bytes(_png("RGB", "white", (64, 64)))
    _, source, *_ = projects.import_asset(workspace, project, "input.png", 0)
    back = _block(_png("RGB", "red", (128, 128)))
    prop = _block(_png("RGBA", (0, 255, 0, 128), (128, 128)))
    title = _block(_png("RGBA", (0, 0, 255, 64), (128, 128)))
    http = FakeHttp([_layer_response([back, prop, back]), _layer_response([back, prop, title])])
    monkeypatch.setattr(server, "ai", AIService(projects, ProviderRegistry.default(http)))
    args = {
        "workspace_id": workspace,
        "project_path": project,
        "expected_revision": 1,
        "source_asset_id": source.id,
        "provider": "google",
        "options": {"num_layers": 3},
    }
    _, error = asyncio.run(server.mcp.call_tool("ai_decompose_layers", args))
    assert error["error"]["code"] == "PROVIDER_REJECTED"
    assert projects.inspect(workspace, project).revision == 1
    for directory in ("generated", "derived"):
        assert not list((tmp_path / project / "assets" / directory).iterdir())

    _, result = asyncio.run(server.mcp.call_tool("ai_decompose_layers", args))
    assert result["ok"] and result["revision"] == 2
    assert result["outputs"]["conversation_id"] is None
    manifest = projects.inspect(workspace, project)
    assert manifest.operations[-1].engine == "google"
    assert manifest.operations[-1].parameters["returned_layers"] == 3
    assert len(manifest.layers) == 3
    for layer, asset in zip(manifest.layers, result["outputs"]["assets"], strict=True):
        assert asset["width"] == 128 and layer.edits.source_asset_id == asset["id"]
        assert asset["ai_provenance"]["model"] == "gemini-nano-banana-3"
        assert asset["ai_provenance"]["input_asset_ids"] == [source.id]
    assert projects.validate(workspace, project)["valid"]
    projects.export(workspace, project, "layers.psd", ImageFormat.PSD, 2, False)
    psd = PSDImage.open(tmp_path / "layers.psd")
    assert [layer.name for layer in psd] == ["Background", "Foreground 1", "Foreground 2"]
    assert [layer.size for layer in psd] == [(64, 64)] * 3
    assert psd[2].topil().convert("RGBA").getpixel((20, 20)) == (0, 0, 255, 64)
    undone, _ = projects.restore_document(workspace, project, 3, "undo")
    assert not undone.layers
    redone, _ = projects.restore_document(workspace, project, 4, "redo")
    assert redone.layers == manifest.layers


@pytest.mark.parametrize("count", [2, 7])
def test_google_layer_count_is_checked_before_network(count: int) -> None:
    http = FakeHttp([])
    with pytest.raises(EditorError, match="3–6 layers"):
        GoogleImageAdapter(http).decompose(
            AIModelId.NANO_BANANA_3,
            ProviderImage(b"photo", "image/jpeg", "photo.jpg"),
            {"num_layers": count},
        )
    assert not http.calls


def test_incomplete_google_stack_is_rejected(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GEMINI_API_KEY", "test-gemini-key-value")
    partial = _layer_response([_block(b"layer")] * 3)
    partial.body["status"] = "failed"
    with pytest.raises(EditorError, match="completed interaction"):
        GoogleImageAdapter(FakeHttp([partial])).decompose(
            AIModelId.NANO_BANANA_3, ProviderImage(b"input", "image/png", "photo.png"), {}
        )
