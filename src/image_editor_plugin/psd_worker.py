from __future__ import annotations

import io
import json
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any, cast

from PIL import Image, ImageChops, ImageColor
from psd_tools import PSDImage
from psd_tools.constants import BlendMode, Resource, Tag
from psd_tools.psd.descriptor import String
from psd_tools.psd.image_resources import GridGuidesInfo, ImageResource
from psd_tools.psd.tagged_blocks import MetadataSetting
from pydantic import TypeAdapter

from .errors import EditorError, unsupported
from .layer_edits import LayerGeometry, composite_shadow, edit_source_pixels, mask_pixels
from .models import (
    DropShadowEdit,
    LayerAdjustment,
    LayerMaskOptions,
    RichTextLayerOptions,
    RichTextRun,
    TextAssetContent,
    TextGradient,
    VectorAssetContent,
)
from .psd_edits import add_adjustment, attach_drop_shadow, attach_source_mask
from .psd_export import PSD_MAX_DIMENSION
from .psd_smart_object import attach_embedded_document
from .psd_text import _engine_data, attach_gradient_overlay, attach_text, requires_text_spans
from .psd_vector import _block, attach_vector, attach_vector_metadata
from .text_renderer import RichTextRenderer, _linear_gradient

PSD_MAX_BYTES = 2 * 1024**3 - 1
MASK_OPTIONS: TypeAdapter[LayerMaskOptions] = TypeAdapter(LayerMaskOptions)
ADJUSTMENTS: TypeAdapter[list[LayerAdjustment]] = TypeAdapter(list[LayerAdjustment])


@dataclass(frozen=True, slots=True)
class _ExpectedLayer:
    name: str
    x: int
    y: int
    image: Image.Image
    opacity: int
    visible: bool
    text_content: TextAssetContent | None = None
    vector_content: VectorAssetContent | None = None
    semantic_tags: dict[Tag, bytes] | None = None
    embedded: bytes | None = None
    embedded_transform: tuple[float, ...] | None = None
    point_origin: tuple[float, float] | None = None
    preview_image: Image.Image | None = None
    embedded_kinds: tuple[str, ...] | None = None
    embedded_size: tuple[int, int] | None = None
    viewport_mask: Image.Image | None = None
    shadow: DropShadowEdit | None = None


def main() -> int:
    try:
        payload = json.loads(sys.stdin.read())
        _write_and_validate(payload)
    except EditorError as exc:
        print(
            json.dumps(
                {
                    "error": {
                        "code": exc.code,
                        "message": exc.safe_message,
                        "retryable": exc.retryable,
                        "remediation": list(exc.remediation),
                    }
                }
            )
        )
        return 1
    except (OSError, RuntimeError, ValueError, KeyError, TypeError):
        return 1
    return 0


def _write_and_validate(payload: dict[str, Any]) -> None:
    output = Path(cast(str, payload["output"]))
    width = cast(int, payload["width"])
    height = cast(int, payload["height"])
    canvas_background = cast(str, payload["canvas_background"])
    layers = cast(list[dict[str, Any]], payload["layers"])
    document = PSDImage.new(mode="RGBA", size=(width, height), depth=8)
    expected: list[_ExpectedLayer] = []

    if canvas_background != "transparent":
        background = cast(tuple[int, int, int, int], ImageColor.getcolor(canvas_background, "RGBA"))
        image = Image.new("RGBA", (width, height), background)
        document.create_pixel_layer(image, name="Canvas Background", top=0, left=0, opacity=255)
        expected.append(_ExpectedLayer("Canvas Background", 0, 0, image, 255, True))

    for source in layers:
        path = Path(cast(str, source["source"]))
        with Image.open(path) as opened:
            image = opened.convert("RGBA")
            image.load()
        x = cast(int, source["x"])
        y = cast(int, source["y"])
        opacity = int(cast(float, source["opacity"]) * 255)
        visible = cast(bool, source["visible"])
        name = cast(str, source["name"])
        layer = document.create_pixel_layer(image, name=name, top=y, left=x, opacity=opacity)
        # The legacy Pascal name is MacRoman; preserve the complete identity in the Unicode tag.
        layer.tagged_blocks.set_data(Tag.UNICODE_LAYER_NAME, name)
        layer._record.name = name.encode("macroman", errors="replace").decode("macroman")[:255]
        layer.visible = visible
        content = (
            TextAssetContent.model_validate(source["text_content"])
            if source.get("text_content")
            else None
        )
        vector = (
            VectorAssetContent.model_validate(source["vector_content"])
            if source.get("vector_content")
            else None
        )
        embedded = None
        embedded_transform = None
        embedded_kinds = None
        embedded_size = None
        viewport_mask = None
        point_origin = (
            tuple(source["point_origin"]) if source.get("point_origin") is not None else None
        )
        preview_image = None
        if source.get("preview_source"):
            with Image.open(source["preview_source"]) as opened_preview:
                preview_image = opened_preview.convert("RGBA")
            if preview_image.size != image.size:
                raise ValueError("Layer preview dimensions do not match the cache")
        editable = source.get("editable_source")
        if editable is not None:
            embedded, embedded_size, embedded_kinds = _edited_document(editable, output.parent)
            raw_geometry = editable["geometry"]
            geometry = LayerGeometry(
                size=tuple(raw_geometry["size"]),
                corners=tuple(map(tuple, raw_geometry["corners"])),
                crops=tuple(tuple(map(tuple, polygon)) for polygon in raw_geometry["crops"]),
            )
            embedded_transform = tuple(
                coordinate for px, py in geometry.corners for coordinate in (x + px, y + py)
            )
            attach_embedded_document(document, layer, embedded, *embedded_size, embedded_transform)
            viewport_mask = geometry.viewport_mask()
        elif content is not None:
            if not requires_text_spans(content):
                attach_text(layer, content, point_origin)
                if source.get("text_gradient"):
                    attach_gradient_overlay(
                        layer,
                        TextGradient.model_validate(source["text_gradient"]),
                        tuple(source["gradient_bounds"]),
                    )
            else:
                embedded, count = _text_document(
                    content, source.get("text_atlas_source"), path, output.parent
                )
                embedded_kinds = ("type",) * count
                embedded_size = (content.width, content.height)
                left, top = x + content.offset_x, y + content.offset_y
                right, bottom = (
                    left + content.width * content.scale_x,
                    top + content.height * content.scale_y,
                )
                embedded_transform = (left, top, right, top, right, bottom, left, bottom)
                attach_embedded_document(
                    document, layer, embedded, content.width, content.height, embedded_transform
                )
                metadata: Any = _block({b"imageEditorText": String(content.model_dump_json())})
                layer.tagged_blocks.set_data(
                    Tag.METADATA_SETTING,
                    [MetadataSetting(key=b"cust", copy_on_sheet=True, data=metadata)],
                )
                if _is_cropped(content, image.size):
                    viewport_mask = Image.new("L", image.size, 255)
        if vector is not None:
            if source.get("text_content"):
                raise ValueError("A layer cannot have both text and vector identities")
            if vector.options.parts or (
                vector.options.stroke is not None and abs(vector.scale_x - vector.scale_y) > 1e-9
            ):
                embedded = _vector_document(
                    vector, source.get("vector_source"), name, output.parent
                )
                embedded_kinds = ("shape",) * len(vector.options.painted_parts(name))
                embedded_size = (vector.options.width, vector.options.height)
                left, top = x + vector.offset_x, y + vector.offset_y
                right = left + vector.options.width * vector.scale_x
                bottom = top + vector.options.height * vector.scale_y
                embedded_transform = (left, top, right, top, right, bottom, left, bottom)
                attach_embedded_document(
                    document,
                    layer,
                    embedded,
                    vector.options.width,
                    vector.options.height,
                    embedded_transform,
                )
                attach_vector_metadata(layer, vector)
                if _is_cropped(vector, image.size):
                    viewport_mask = Image.new("L", image.size, 255)
            else:
                attach_vector(layer, vector, width, height)
        if viewport_mask is not None:
            layer.create_mask(viewport_mask)
        shadow = None
        if source.get("shadow") is not None:
            shadow = DropShadowEdit.model_validate(source["shadow"])
            attach_drop_shadow(layer, shadow)
        tags = (
            {
                key: layer.tagged_blocks[key].data.tobytes()
                for key in (
                    Tag.VECTOR_MASK_SETTING1,
                    Tag.VECTOR_STROKE_DATA,
                    Tag.SOLID_COLOR_SHEET_SETTING,
                    Tag.GRADIENT_FILL_SETTING,
                    Tag.BLEND_FILL_OPACITY,
                    Tag.METADATA_SETTING,
                    Tag.OBJECT_BASED_EFFECTS_LAYER_INFO,
                )
                if key in layer.tagged_blocks
            }
            if vector is not None or content is not None or source.get("shadow") is not None
            else None
        )
        expected.append(
            _ExpectedLayer(
                name,
                x,
                y,
                image,
                opacity,
                visible,
                content,
                vector,
                tags,
                embedded,
                embedded_transform,
                point_origin,
                preview_image,
                embedded_kinds,
                embedded_size,
                viewport_mask,
                shadow,
            )
        )

    guides = [tuple(item) for item in payload.get("guides", [])]
    _set_guides(document, guides)
    # Preserve the exact project preview without psd-tools' optional vector compositor.
    # That compositor can reapply the vector mask to cached, already-antialiased pixels.
    if payload.get("merged_preview") is None:
        preview = _composite_preview(width, height, expected)
    else:
        with Image.open(payload["merged_preview"]) as merged:
            if merged.size != (width, height):
                raise ValueError("The project preview has the wrong PSD canvas dimensions")
            preview = merged.convert("RGBA")
    _save_preview(document, preview, output)
    _validate(output, width, height, expected)
    _validate_guides(output, guides)


def _save_preview(document: PSDImage, preview: Image.Image, output: Path) -> None:
    encoded_preview = Image.new("RGBA", preview.size, "white")
    encoded_preview.alpha_composite(preview)
    encoded_preview.putalpha(preview.getchannel("A"))
    document._update_record()
    layer_info = document._record.layer_and_mask_information.layer_info
    if layer_info is not None:
        # A negative count identifies merged alpha as transparency, not a spare channel.
        layer_info.layer_count = -abs(layer_info.layer_count)
    document._record.image_data.set_data(
        [channel.tobytes() for channel in encoded_preview.split()], document._record.header
    )
    document._updated = False
    document.save(output)
    if output.stat().st_size > PSD_MAX_BYTES:
        raise ValueError("PSD exceeds file-size limit")
    reopened = PSDImage.open(output)
    # Compare stored channels: unmatting 8-bit RGB can introduce unavoidable rounding at low alpha.
    for index, channel in enumerate(encoded_preview.split()):
        actual_channel = reopened.topil(channel=index)
        if actual_channel is None or actual_channel.tobytes() != channel.tobytes():
            raise ValueError("PSD merged preview did not round-trip")


def _edited_document(
    source: dict[str, Any], staging: Path
) -> tuple[bytes, tuple[int, int], tuple[str, ...]]:
    original = Path(source["source"])
    with Image.open(original) as opened:
        size = opened.size
        if max(size) > PSD_MAX_DIMENSION:
            raise unsupported("The editable source exceeds the PSD canvas dimension limit.")
        pixels = opened.convert("RGBA")
    with tempfile.TemporaryDirectory(prefix="editable-", dir=staging) as temporary:
        output = Path(temporary) / "source.psd"
        document = PSDImage.new(mode="RGBA", size=size, depth=8)
        if source.get("text_content") or source.get("vector_content"):
            _write_and_validate(
                {
                    "output": str(output),
                    "width": size[0],
                    "height": size[1],
                    "canvas_background": "transparent",
                    "layers": [
                        {
                            "source": str(original),
                            "name": "Source",
                            "x": 0,
                            "y": 0,
                            "opacity": 1.0,
                            "visible": True,
                            "text_content": source.get("text_content"),
                            "text_atlas_source": source.get("text_atlas_source"),
                            "vector_content": source.get("vector_content"),
                            "vector_source": str(original),
                        }
                    ],
                }
            )
            document = PSDImage.open(output)
        else:
            document.create_pixel_layer(pixels, name="Source", top=0, left=0)
        base = document[0]
        mask = MASK_OPTIONS.validate_python(source["mask"]) if source.get("mask") else None
        mask_source = Path(source["selection_source"]) if source.get("selection_source") else None
        expected_mask = None
        if mask is not None:
            if base.has_mask():
                base = document.create_group([base], name="Masked source")
                base.blend_mode = BlendMode.NORMAL
            expected_mask = mask_pixels(mask, size, mask_source)
            attach_source_mask(base, mask, expected_mask)
        adjustments = ADJUSTMENTS.validate_python(source["adjustments"])
        adjustment_tags = [add_adjustment(document, settings) for settings in adjustments]
        tag_bytes = [
            layer.tagged_blocks[tag].data.tobytes()
            for layer, tag in zip(list(document)[1:], adjustment_tags, strict=True)
        ]
        expected_kinds = tuple(layer.kind for layer in document)
        _save_preview(document, edit_source_pixels(pixels, mask, mask_source, adjustments), output)
        reopened = PSDImage.open(output)
        if reopened.size != size or tuple(layer.kind for layer in reopened) != expected_kinds:
            raise ValueError("Editable source layer kinds did not round-trip")
        if mask is not None and expected_mask is not None:
            mask_record = reopened[0]._record.mask_data
            read_mask = reopened[0].mask
            mask_image = read_mask.topil() if read_mask is not None else None
            if (
                mask_image is None
                or mask_record is None
                or mask_record.flags.mask_disabled == mask.enabled
                or (
                    mask.feather
                    and (
                        mask_record.parameters is None
                        or mask_record.parameters.user_mask_feather != mask.feather
                    )
                )
                or mask_image.tobytes() != expected_mask.tobytes()
            ):
                raise ValueError("Editable source mask did not round-trip")
        for layer, settings, tag, data in zip(
            list(reopened)[1:], adjustments, adjustment_tags, tag_bytes, strict=True
        ):
            if (
                not layer.clipping
                or layer.visible != settings.enabled
                or (
                    tag not in layer.tagged_blocks
                    or layer.tagged_blocks[tag].data.tobytes() != data
                )
            ):
                raise ValueError("Editable adjustment settings did not round-trip")
        return output.read_bytes(), size, expected_kinds


def _is_cropped(content: TextAssetContent | VectorAssetContent, size: tuple[int, int]) -> bool:
    width, height = (
        (content.width, content.height)
        if isinstance(content, TextAssetContent)
        else (content.options.width, content.options.height)
    )
    return (
        content.offset_x != 0
        or content.offset_y != 0
        or abs(width * content.scale_x - size[0]) > 0.01
        or abs(height * content.scale_y - size[1]) > 0.01
    )


def _composite_preview(width: int, height: int, layers: list[_ExpectedLayer]) -> Image.Image:
    preview = Image.new("RGBA", (width, height))
    for layer in layers:
        if not layer.visible or layer.opacity == 0:
            continue
        image = (layer.preview_image if layer.preview_image is not None else layer.image).copy()
        x, y = layer.x, layer.y
        if layer.shadow is not None and layer.shadow.enabled and layer.shadow.opacity:
            image, dx, dy = composite_shadow(image, layer.shadow)
            x, y = x + dx, y + dy
        if layer.opacity != 255:
            image.putalpha(
                image.getchannel("A").point(
                    lambda value, opacity=layer.opacity: round(value * opacity / 255)
                )
            )
        preview.alpha_composite(image, (x, y))
    return preview


def _vector_document(
    content: VectorAssetContent, original_source: str | None, name: str, staging: Path
) -> bytes:
    """Store an unscaled native shape document inside the transformed layer."""
    with tempfile.TemporaryDirectory(prefix="vector-", dir=staging) as temporary:
        directory = Path(temporary)
        layers = []
        for index, (part_name, options) in enumerate(content.options.painted_parts(name)):
            if original_source is not None and not content.options.parts:
                source = Path(original_source)
            else:
                from .engine import ImageMagickEngine
                from .vector_renderer import render_vector

                source = directory / f"part-{index}.png"
                render_vector(options, source, ImageMagickEngine())
            with Image.open(source) as original:
                if original.size != (options.width, options.height):
                    raise ValueError("Original vector preview dimensions do not match its source")
            layers.append(
                {
                    "source": str(source),
                    "name": part_name,
                    "x": 0,
                    "y": 0,
                    "opacity": content.options.parts[index].opacity
                    if content.options.parts
                    else 1.0,
                    "visible": content.options.parts[index].visible
                    if content.options.parts
                    else True,
                    "vector_content": VectorAssetContent(options=options).model_dump(mode="json"),
                }
            )
        output = directory / "source.psd"
        _write_and_validate(
            {
                "width": content.options.width,
                "height": content.options.height,
                "output": str(output),
                "canvas_background": "transparent",
                "layers": layers,
            }
        )
        return output.read_bytes()


def _set_guides(document: PSDImage, guides: list[tuple[int, int]]) -> None:
    if guides:
        # psd-tools annotates parsed resource data as bytes despite supporting BaseElement.
        data: Any = GridGuidesInfo(horizontal=576, vertical=576)
        data.data = guides
        document.image_resources[Resource.GRID_AND_GUIDES_INFO] = ImageResource(
            key=Resource.GRID_AND_GUIDES_INFO,
            data=data,
        )


def _text_document(
    content: TextAssetContent, atlas_source: str | None, current_source: Path, staging: Path
) -> tuple[bytes, int]:
    """Build positioned, editable Type spans with native gradient effects."""
    with tempfile.TemporaryDirectory(prefix="text-", dir=staging) as temporary:
        directory = Path(temporary)
        atlas: Image.Image | None
        if atlas_source is not None and content.fragments:
            with Image.open(atlas_source) as opened:
                atlas = opened.convert("RGBA")
            fragments = content.fragments
        else:
            # Older projects did not retain a glyph atlas. Recover only with identical font files.
            try:
                rendered = RichTextRenderer().render(content.options, directory / "original.png")
            except EditorError as exc:
                raise EditorError(
                    "TEXT_SOURCE_UNAVAILABLE",
                    "Legacy gradient text needs its original fonts.",
                    False,
                    ("Restore the original fonts or recreate the text layer with a glyph atlas.",),
                ) from exc
            if rendered.content.fonts != content.fonts or (rendered.width, rendered.height) != (
                content.width,
                content.height,
            ):
                raise EditorError(
                    "TEXT_SOURCE_UNAVAILABLE",
                    "Original text fonts/layout do not match the saved project.",
                    False,
                    ("Restore the original fonts or recreate the text layer.",),
                )
            if (
                content.scale_x == content.scale_y == 1
                and content.offset_x == content.offset_y == 0
            ):
                with (
                    Image.open(current_source) as original,
                    Image.open(directory / "original.png") as rebuilt,
                ):
                    if original.convert("RGBA").tobytes() != rebuilt.convert("RGBA").tobytes():
                        raise ValueError("Legacy text preview cannot be reproduced exactly")
            atlas = rendered.atlas
            fragments = rendered.fragments
        if atlas is None or not fragments:
            raise ValueError("Gradient text has no editable glyph geometry")
        layers = []
        for index, fragment in enumerate(fragments):
            if (
                fragment.atlas_x + fragment.width > atlas.width
                or fragment.atlas_y + fragment.height > atlas.height
            ):
                raise ValueError("Text fragment exceeds its saved atlas")
            cached = atlas.crop(
                (
                    fragment.atlas_x,
                    fragment.atlas_y,
                    fragment.atlas_x + fragment.width,
                    fragment.atlas_y + fragment.height,
                )
            )
            original_style = content.options.runs[fragment.run_index].style
            style = original_style.model_copy(deep=True)
            gradient = style.gradient
            if gradient is not None:
                style = style.model_copy(update={"gradient": None, "color": "#FFFFFF"})
            child = TextAssetContent(
                options=RichTextLayerOptions(
                    runs=[RichTextRun(text=fragment.text, style=style)],
                    padding=0,
                    line_spacing=content.options.line_spacing,
                ),
                fonts=[content.fonts[fragment.run_index]],
                width=fragment.width,
                height=fragment.height,
            )
            source = directory / f"span-{index}.png"
            cached.save(source)
            item: dict[str, Any] = {
                "source": str(source),
                "name": f"{index + 1}: {fragment.text}"[:128],
                "x": fragment.x,
                "y": fragment.y,
                "opacity": 1.0,
                "visible": True,
                "text_content": child.model_dump(mode="json"),
                "point_origin": [fragment.cursor_x - fragment.x, fragment.baseline - fragment.y],
            }
            if gradient is not None:
                left, top, width, height = fragment.gradient_bounds
                bounds = (left - fragment.x, top - fragment.y, width, height)
                painted = _linear_gradient(
                    cached.size, gradient.angle_degrees, gradient.stops, bounds
                )
                painted.putalpha(
                    ImageChops.multiply(painted.getchannel("A"), cached.getchannel("A"))
                )
                preview = directory / f"preview-{index}.png"
                painted.save(preview)
                item.update(
                    {
                        "preview_source": str(preview),
                        "text_gradient": gradient.model_dump(mode="json"),
                        "gradient_bounds": bounds,
                    }
                )
            layers.append(item)
        output = directory / "source.psd"
        _write_and_validate(
            {
                "output": str(output),
                "width": content.width,
                "height": content.height,
                "canvas_background": "transparent",
                "layers": layers,
            }
        )
        return output.read_bytes(), len(layers)


def _validate_guides(output: Path, guides: list[tuple[int, int]]) -> None:
    resource = PSDImage.open(output).image_resources.get_data(Resource.GRID_AND_GUIDES_INFO)
    actual = resource.data if resource is not None else []
    if actual != guides:
        raise ValueError("PSD safe-zone guides did not round-trip")


def _validate(output: Path, width: int, height: int, expected: list[_ExpectedLayer]) -> None:
    document = PSDImage.open(output)
    actual = list(document)
    if (
        document.size != (width, height)
        or document.depth != 8
        or document.color_mode != 3  # Photoshop RGB color mode.
        or document.channels != 4  # RGB plus alpha channels preserve transparent pixel layers.
        or len(actual) != len(expected)
    ):
        raise ValueError("PSD document did not round-trip")

    for actual_layer, expected_layer in zip(actual, expected, strict=True):
        content = expected_layer.text_content
        if expected_layer.embedded is not None:
            from psd_tools.api.layers import SmartObjectLayer

            if not isinstance(actual_layer, SmartObjectLayer):
                raise ValueError("PSD embedded editable identity did not round-trip")
            embedded = actual_layer.smart_object
            if (
                embedded.kind != "data"
                or embedded.data != expected_layer.embedded
                or embedded.transform_box != expected_layer.embedded_transform
            ):
                raise ValueError("PSD editable source or transform did not round-trip")
            child = PSDImage.open(io.BytesIO(embedded.data))
            if (
                child.size != expected_layer.embedded_size
                or tuple(item.kind for item in child) != expected_layer.embedded_kinds
            ):
                raise ValueError("Embedded source viewport or editable layer kinds changed")
            mask = actual_layer.mask
            mask_pixels = mask.topil() if mask is not None else None
            viewport = expected_layer.viewport_mask
            if viewport is not None and (
                mask is None
                or mask.background_color != 0
                or mask.bbox
                != (
                    expected_layer.x,
                    expected_layer.y,
                    expected_layer.x + expected_layer.image.width,
                    expected_layer.y + expected_layer.image.height,
                )
                or mask_pixels is None
                or mask_pixels.tobytes() != viewport.tobytes()
            ):
                raise ValueError("Embedded source viewport mask did not round-trip")
            if viewport is None and mask is not None:
                raise ValueError("Uncropped embedded source has an unexpected viewport mask")
        elif content is not None:
            from psd_tools.api.layers import TypeLayer
            from psd_tools.psd.engine_data import EngineData

            if not isinstance(actual_layer, TypeLayer):
                raise ValueError("PSD text identity did not round-trip")
            expected_text = "".join(run.text for run in content.options.runs)
            expected_text = expected_text.replace("\r\n", "\r").replace("\n", "\r")
            if (
                actual_layer.text != expected_text
                or actual_layer._engine_data
                != EngineData.frombytes(
                    _engine_data(content, expected_layer.point_origin).tobytes()
                )
            ):
                raise ValueError("PSD text settings did not round-trip")
            if actual_layer.transform != (
                content.scale_x,
                0.0,
                0.0,
                content.scale_y,
                expected_layer.x
                + content.offset_x
                + (
                    expected_layer.point_origin[0] * content.scale_x
                    if expected_layer.point_origin
                    else 0
                ),
                expected_layer.y
                + content.offset_y
                + (
                    expected_layer.point_origin[1] * content.scale_y
                    if expected_layer.point_origin
                    else 0
                ),
            ):
                raise ValueError("PSD text transform did not round-trip")
        elif expected_layer.vector_content is not None:
            vector = expected_layer.vector_content
            if actual_layer.kind != "shape" or not actual_layer.has_vector_mask():
                raise ValueError("PSD vector identity did not round-trip")
            metadata = actual_layer.tagged_blocks.get_data(Tag.METADATA_SETTING)
            if not metadata or json.loads(
                metadata[0].data[b"imageEditorVector"].value
            ) != vector.model_dump(mode="json"):
                raise ValueError("PSD vector settings did not round-trip")
            if (
                actual_layer.stroke is None
                or actual_layer.vector_mask is None
                or len(actual_layer.vector_mask.paths) != len(vector.options.paths)
            ):
                raise ValueError("PSD vector paths or stroke did not round-trip")
        elif actual_layer.kind != "pixel":
            raise ValueError("PSD pixel identity did not round-trip")
        for key, data in (expected_layer.semantic_tags or {}).items():
            if (
                key not in actual_layer.tagged_blocks
                or actual_layer.tagged_blocks[key].data.tobytes() != data
            ):
                raise ValueError("PSD vector geometry, paint or source metadata did not round-trip")
        if (
            actual_layer.name != expected_layer.name
            or actual_layer.left != expected_layer.x
            or actual_layer.top != expected_layer.y
            or actual_layer.width != expected_layer.image.width
            or actual_layer.height != expected_layer.image.height
            or actual_layer.opacity != expected_layer.opacity
            or actual_layer.visible != expected_layer.visible
        ):
            raise ValueError("PSD layer structure did not round-trip")
        actual_image = actual_layer.topil()
        if actual_image is None:
            raise ValueError("PSD layer pixels were unavailable")
        actual_image = actual_image.convert("RGBA")
        if (
            actual_image.size != expected_layer.image.size
            or ImageChops.difference(actual_image, expected_layer.image).getbbox(alpha_only=False)
            is not None
        ):
            raise ValueError("PSD layer pixels did not round-trip")


if __name__ == "__main__":
    raise SystemExit(main())
