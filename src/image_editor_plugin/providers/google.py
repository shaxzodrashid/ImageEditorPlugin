from __future__ import annotations

import base64
from fractions import Fraction
from io import BytesIO
from typing import Any

from PIL import Image

from image_editor_plugin.errors import EditorError, invalid, unsupported
from image_editor_plugin.models import (
    AIBackground,
    AIImageOptions,
    AIModelId,
    AIOutputFormat,
    AIProviderId,
    AIQuality,
    AIResolution,
)

from .base import ProviderHttp, ProviderImage, ProviderResult
from .utils import decode_base64_image, filename_for, require_credential, safe_request_id

_INTERACTIONS_URL = "https://generativelanguage.googleapis.com/v1beta/interactions"
_RATIOS = {
    "1:1",
    "1:4",
    "1:8",
    "2:3",
    "3:2",
    "3:4",
    "4:1",
    "4:3",
    "4:5",
    "5:4",
    "8:1",
    "9:16",
    "16:9",
    "21:9",
}


class GoogleImageAdapter:
    provider_id = AIProviderId.GOOGLE

    def __init__(self, http: ProviderHttp) -> None:
        self._http = http

    def generate(self, model: AIModelId, prompt: str, options: AIImageOptions) -> ProviderResult:
        payload = _parameters(model, options)
        payload["input"] = [_prompt_block(prompt, options)]
        return self._request(payload)

    def edit(
        self,
        model: AIModelId,
        prompt: str,
        images: list[ProviderImage],
        options: AIImageOptions,
        *,
        mask: ProviderImage | None = None,
        previous_request_id: str | None = None,
    ) -> ProviderResult:
        payload = _parameters(model, options)
        if options.output_format is AIOutputFormat.SVG and (
            previous_request_id or mask or len(images) != 1
        ):
            raise invalid("SVG conversion requires one input, without a mask or prior interaction.")
        if previous_request_id:
            if images or mask:
                raise invalid("Continue with the interaction ID alone or start a new edit.")
            payload.update(input=prompt, previous_interaction_id=previous_request_id)
        else:
            if not 1 <= len(images) <= 14:
                raise invalid("Nano Banana 3 editing requires 1–14 input images.")
            if mask is not None:
                if len(images) != 1 or options.resolution in {
                    AIResolution.FOUR_K,
                    AIResolution.EIGHT_K,
                }:
                    raise invalid(
                        "Hard-mask editing requires one base image and at most 2K output."
                    )
                _validate_mask(images[0], mask)
                blocks = [_image_block(images[0], "base_image"), _image_block(mask, "mask")]
                payload["response_modalities"] = ["text", "image"]
            else:
                blocks = [_image_block(image) for image in images]
            payload["input"] = [*blocks, _prompt_block(prompt, options)]
        return self._request(payload)

    def decompose(
        self, model: AIModelId, image: ProviderImage, options: dict[str, Any]
    ) -> ProviderResult:
        _require_model(model)
        count = options.get("num_layers", 4)
        if not 3 <= count <= 6:
            raise invalid(
                "Nano Banana 3 decomposition requires 3–6 layers including the background."
            )
        # Raster decomposition is prompted. Forcing transparency would also remove layer 0.
        prompt = (
            f"Decompose the input into {count} separate full-canvas PNG layers. "
            "Return the opaque, fully inpainted background first, then individual transparent "
            "RGBA foreground layers in back-to-front order. Preserve original positions and "
            "scale on every layer. Do not crop, recenter, or include a merged preview."
        )
        if options.get("prompt"):
            prompt += " " + options["prompt"].strip()
        output = {"type": "image", "mime_type": "image/png"}
        if image.size:
            ratio = Fraction(*image.size)
            for candidate in _RATIOS:
                if Fraction(candidate.replace(":", "/")) == ratio:
                    output["aspect_ratio"] = candidate
                    break
        if options.get("resolution"):
            output["image_size"] = options["resolution"]
        return self._request(
            {
                "model": model.value,
                "store": False,
                "input": [_image_block(image), {"type": "text", "text": prompt}],
                "generation_config": {"thinking_level": options.get("thinking_level") or "medium"},
                "response_format": output,
            },
            layers=True,
        )

    def _request(self, payload: dict[str, Any], *, layers: bool = False) -> ProviderResult:
        key = require_credential(("GEMINI_API_KEY",), "Google Gemini")
        response = self._http.post_json(
            _INTERACTIONS_URL,
            {
                "x-goog-api-key": key,
                "Content-Type": "application/json",
                "Api-Revision": "2026-05-20",
            },
            payload,
        )
        if (
            payload.get("generation_config", {}).get("image_config", {}).get("task")
            == "svg_layering"
        ):
            return _svg_result(response.body)
        images = _extract_images(response.body, payload["response_format"]["mime_type"], layers)
        # A transport request ID cannot be used as previous_interaction_id.
        return ProviderResult(
            images=tuple(images), request_id=safe_request_id(response.body.get("id"))
        )


def _require_model(model: AIModelId) -> None:
    if model is not AIModelId.NANO_BANANA_3:
        raise unsupported("The Google image adapter supports Nano Banana 3.")


def _parameters(model: AIModelId, options: AIImageOptions) -> dict[str, Any]:
    _require_model(model)
    if options.num_images != 1:
        raise invalid("Request one image per turn. Use ai_decompose_layers for layer stacks.")
    if options.width is not None or options.height is not None:
        raise invalid("Use aspect_ratio and resolution for Google Interactions image requests.")
    if options.quality is not AIQuality.AUTO or options.complexity is not None:
        raise invalid("Use thinking_level for Nano Banana 3.")
    if options.resolution is AIResolution.HALF_K:
        raise invalid("Nano Banana 3 supports 1K, 2K, 4K, or 8K output.")
    if options.aspect_ratio and options.aspect_ratio not in _RATIOS:
        raise invalid(
            "Unsupported Nano Banana 3 aspect ratio. Choose " + ", ".join(sorted(_RATIOS))
        )
    if (
        options.background is AIBackground.TRANSPARENT
        and options.output_format is not AIOutputFormat.PNG
    ):
        raise invalid("Transparent backgrounds require PNG output.")
    if options.output_format is AIOutputFormat.SVG:
        if options.background is not AIBackground.AUTO or options.resolution not in (
            None,
            AIResolution.ONE_K,
            AIResolution.TWO_K,
        ):
            raise invalid("Layered SVG requires background auto and 1K or 2K resolution.")
        output = {"type": "image", "image_size": (options.resolution or AIResolution.TWO_K).value}
        if options.aspect_ratio:
            output["aspect_ratio"] = options.aspect_ratio
        return {
            "model": model.value,
            "store": False,
            "response_modalities": ["text", "image"],
            "generation_config": {
                "image_config": {"task": "svg_layering"},
                "thinking_level": options.thinking_level or "medium",
            },
            "response_format": output,
        }
    output = {
        "type": "image",
        "mime_type": f"image/{options.output_format.value}",
        "background": options.background.value,
    }
    if options.resolution:
        output["image_size"] = options.resolution.value
    if options.aspect_ratio:
        output["aspect_ratio"] = options.aspect_ratio
    payload: dict[str, Any] = {"model": model.value, "response_format": output, "store": True}
    if options.thinking_level:
        payload["generation_config"] = {"thinking_level": options.thinking_level}
    return payload


def _image_block(image: ProviderImage, reference: str | None = None) -> dict[str, Any]:
    block: dict[str, Any] = {
        "type": "image",
        "mime_type": image.mime_type,
        "data": base64.b64encode(image.data).decode("ascii"),
    }
    if reference:
        block["annotations"] = [{"type": "image_metadata", "reference_type": reference}]
    return block


def _validate_mask(image: ProviderImage, mask: ProviderImage) -> None:
    if mask.mime_type != "image/png":
        raise invalid("Nano Banana 3 requires a white-on-black PNG mask.")
    try:
        with Image.open(BytesIO(image.data), formats=["PNG", "JPEG"]) as base:
            width, height = base.size
            if base.getexif().get(274) in {5, 6, 7, 8}:
                width, height = height, width
        if not 512**2 <= width * height <= 2048**2 or max(width, height) > 8 * min(width, height):
            raise invalid("Hard masks require a 512²–2K² base image with at most an 8:1 ratio.")
        with Image.open(BytesIO(mask.data), formats=["PNG"]) as png:
            if png.size != (width, height):
                raise invalid("The mask must match the oriented base image dimensions.")
            if not any(png.convert("L").histogram()[128:]):
                raise invalid(
                    "The mask needs at least one white pixel to mark the editable region."
                )
    except (OSError, Image.DecompressionBombError) as exc:
        raise invalid("Could not read the base image or PNG mask.") from exc


def _prompt_block(prompt: str, options: AIImageOptions) -> dict[str, str]:
    if options.output_format is AIOutputFormat.SVG:
        prompt += (
            "\nCreate a self-contained layered SVG with separate named groups for the "
            "background and movable objects. Keep all copy verbatim in live <text> elements "
            "with explicit positions and inline styling. Do not bake text into images or paths. "
            "Embed raster layers as base64 data. Do not link external resources."
        )
    return {"type": "text", "text": prompt}


def _image_blocks(body: dict[str, Any]) -> list[dict[str, Any]]:
    # Inputs and thought summaries may also contain images. Only consume final model output.
    steps = body.get("steps", [])
    if body.get("status", "completed") != "completed" or not isinstance(steps, list):
        raise EditorError("PROVIDER_REJECTED", "Google did not return a completed interaction.")
    blocks: list[dict[str, Any]] = []
    for step in steps:
        if not isinstance(step, dict) or step.get("type") != "model_output":
            continue
        content = step.get("content")
        if not isinstance(content, list):
            raise EditorError("PROVIDER_REJECTED", "Google returned invalid model output.")
        blocks.extend(
            block for block in content if isinstance(block, dict) and block.get("type") == "image"
        )
    return blocks


def _svg_result(body: dict[str, Any]) -> ProviderResult:
    parts: dict[str, bytes] = {}
    for block in _image_blocks(body):
        mime = block.get("mime_type")
        data = block.get("data")
        if mime not in ("image/svg+xml", "image/png") or mime in parts or not isinstance(data, str):
            raise EditorError("PROVIDER_REJECTED", "Invalid Google layered SVG response.")
        parts[mime] = decode_base64_image(data, "Google")
    if len(parts) != 2:
        raise EditorError(
            "PROVIDER_REJECTED",
            "Nano Banana 3 did not return both a layered SVG and its PNG preview.",
            remediation=("Request explicit live text and separate named groups, then retry.",),
        )
    return ProviderResult(
        images=(ProviderImage(parts["image/png"], "image/png", "preview.png"),),
        request_id=safe_request_id(body.get("id")),
        layered_svg=parts["image/svg+xml"],
        metadata={"task": "svg_layering"},
    )


def _extract_images(body: dict[str, Any], default_mime: str, layers: bool) -> list[ProviderImage]:
    blocks = _image_blocks(body)
    if not blocks and not layers and isinstance(body.get("output_image"), dict):
        blocks = [body["output_image"]]
    if layers and not 3 <= len(blocks) <= 6:
        raise EditorError("PROVIDER_REJECTED", "Expected 3–6 full-canvas Nano Banana 3 layers.")
    if not blocks:
        raise EditorError("PROVIDER_REJECTED", "Google returned no generated image.")
    images = []
    for index, block in enumerate(blocks):
        mime = block.get("mime_type", default_mime)
        data = block.get("data")
        if (
            not isinstance(data, str)
            or mime not in ("image/png", "image/jpeg")
            or (layers and mime != "image/png")
        ):
            raise EditorError("PROVIDER_REJECTED", "Google returned an invalid image block.")
        images.append(
            ProviderImage(decode_base64_image(data, "Google"), mime, filename_for(index, mime))
        )
    return images
