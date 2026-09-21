from __future__ import annotations

import io
import json
import shutil
from pathlib import Path

import pytest
from PIL import Image
from psd_tools import PSDImage
from psd_tools.constants import Tag
from pydantic import ValidationError

from image_editor_plugin.engine import ImageMagickEngine
from image_editor_plugin.errors import EditorError
from image_editor_plugin.models import (
    AspectPolicy,
    ImageFormat,
    ResizeFilter,
    TransformTarget,
    VectorAssetContent,
    VectorLayerOptions,
)
from image_editor_plugin.project import ProjectService
from image_editor_plugin.psd_export import PsdExporter, PsdLayerSource
from image_editor_plugin.security import WorkspaceRegistry
from image_editor_plugin.vector_renderer import render_vector, vector_svg


def rectangle(left: float, top: float, right: float, bottom: float) -> dict:
    return {
        "knots": [
            {"anchor": {"x": x, "y": y}}
            for x, y in [(left, top), (right, top), (right, bottom), (left, bottom)]
        ]
    }


@pytest.fixture
def engine() -> ImageMagickEngine:
    executable = shutil.which("magick")
    if not executable:
        pytest.skip("Vector preview integration requires ImageMagick")
    return ImageMagickEngine(executable)


@pytest.mark.integration
def test_compound_icon_is_native_vector_with_hole_style_and_identity(
    tmp_path: Path,
    engine: ImageMagickEngine,
) -> None:
    options = VectorLayerOptions.model_validate(
        {
            "width": 100,
            "height": 80,
            "kind": "icon",
            "icon_name": "frame",
            "paths": [rectangle(10, 10, 90, 70), rectangle(30, 30, 70, 50)],
            "fill": "#123456",
            "stroke": {
                "color": "#AABBCC80",
                "width": 4,
                "cap": "round",
                "join": "bevel",
                "miter_limit": 7,
                "dash": [12, 8],
                "dash_offset": 2,
            },
        }
    )
    source = tmp_path / "icon.png"
    render_vector(options, source, engine)
    with Image.open(source) as rendered:
        image = rendered.convert("RGBA")
    assert image.getpixel((50, 40))[3] == 0  # Even-odd hole, not a flattened colored rectangle.
    output = tmp_path / "icon.psd"
    result = PsdExporter("native").export(
        output,
        200,
        150,
        "transparent",
        [
            PsdLayerSource(
                source,
                "Frame icon",
                7,
                -3,
                0.6,
                True,
                vector_content=VectorAssetContent(options=options).model_dump(mode="json"),
            )
        ],
    )
    assert result.backend == "psd-tools" and not result.warnings
    document = PSDImage.open(output)
    layer = document[0]
    assert layer.kind == "shape"
    assert (layer.name, layer.left, layer.top, layer.width, layer.height) == (
        "Frame icon",
        7,
        -3,
        100,
        80,
    )
    assert layer.opacity == 153
    assert layer.topil().convert("RGBA").tobytes() == image.tobytes()
    paths = layer.vector_mask.paths
    assert len(paths) == 2 and all(path.is_closed() and path.operation == 0 for path in paths)
    assert paths[0][0].anchor == pytest.approx((7 / 150, 17 / 200), abs=1e-7)
    stroke = layer.stroke
    assert stroke.enabled and stroke.fill_enabled
    assert (
        stroke.line_width == 4
        and stroke.line_cap_type == "round"
        and stroke.line_join_type == "bevel"
    )
    assert float(stroke.miter_limit) == 7
    assert [float(value) for value in stroke.line_dash_set] == [3, 2]
    assert float(stroke.line_dash_offset) == 0.5
    assert float(stroke.opacity) == pytest.approx(128 / 255 * 100)
    color = layer.tagged_blocks.get_data(Tag.SOLID_COLOR_SHEET_SETTING)[b"Clr "]
    assert [float(color[key]) for key in (b"Rd  ", b"Grn ", b"Bl  ")] == [18, 52, 86]
    metadata = layer.tagged_blocks.get_data(Tag.METADATA_SETTING)[0].data
    assert json.loads(metadata[b"imageEditorVector"].value)["options"] == options.model_dump(
        mode="json"
    )
    assert document.topil().mode == "RGBA"
    assert document.topil().getpixel((0, 0))[3] == 0
    assert document.topil().getpixel((25, 20))[3] == 153


@pytest.mark.integration
def test_gradient_and_bezier_controls_round_trip(tmp_path: Path, engine: ImageMagickEngine) -> None:
    options = VectorLayerOptions.model_validate(
        {
            "width": 120,
            "height": 80,
            "fill": None,
            "gradient": {
                "angle_degrees": 30,
                "stops": [
                    {"position": 0, "color": "#FF000080"},
                    {"position": 0.25, "color": "#00FF00"},
                    {"position": 1, "color": "#0000FF"},
                ],
            },
            "paths": [
                {
                    "closed": True,
                    "knots": [
                        {"anchor": {"x": 10, "y": 40}, "leaving": {"x": 10, "y": -5}},
                        {
                            "anchor": {"x": 110, "y": 40},
                            "preceding": {"x": 110, "y": -5},
                            "leaving": {"x": 110, "y": 75},
                        },
                        {"anchor": {"x": 10, "y": 40}, "preceding": {"x": 10, "y": 75}},
                    ],
                }
            ],
        }
    )
    source = tmp_path / "curve.png"
    render_vector(options, source, engine)
    output = tmp_path / "curve.psd"
    PsdExporter("portable").export(
        output,
        240,
        160,
        "transparent",
        [
            PsdLayerSource(
                source,
                "Curve",
                3,
                9,
                1,
                True,
                vector_content=VectorAssetContent(options=options).model_dump(mode="json"),
            )
        ],
    )
    layer = PSDImage.open(output)[0]
    assert layer.kind == "shape"
    assert layer.vector_mask.paths[0][0].leaving == pytest.approx((4 / 160, 13 / 240), abs=1e-7)
    gradient = layer.tagged_blocks.get_data(Tag.GRADIENT_FILL_SETTING)
    assert float(gradient[b"Angl"]) == pytest.approx(-30)
    assert not bool(gradient[b"Algn"])
    assert float(gradient[b"Grad"][b"Intr"]) == 0
    assert float(gradient[b"Ofst"][b"Hrzn"]) == pytest.approx(-23.75)
    assert float(gradient[b"Ofst"][b"Vrtc"]) == pytest.approx(-19.375)
    assert [int(stop[b"Lctn"]) for stop in gradient[b"Grad"][b"Clrs"]] == [0, 1024, 4096]
    assert float(gradient[b"Grad"][b"Trns"][0][b"Opct"]) == pytest.approx(128 / 255 * 100)
    with Image.open(source) as image:
        assert layer.topil().convert("RGBA").tobytes() == image.convert("RGBA").tobytes()


@pytest.mark.integration
def test_vector_project_crop_resize_preserves_source_and_viewport(
    tmp_path: Path,
    engine: ImageMagickEngine,
) -> None:
    registry = WorkspaceRegistry()
    workspace, _ = registry.register(str(tmp_path))
    project = ProjectService(registry, engine)
    project.create(workspace, "vectors.image-work", "Vectors", 320, 200)
    options = VectorLayerOptions.model_validate(
        {
            "width": 100,
            "height": 80,
            "paths": [rectangle(10, 10, 90, 70)],
            "fill": "#F08010",
        }
    )
    manifest, asset, layer, _ = project.create_vector_layer(
        workspace, "vectors.image-work", "Box", options, 20, 30, 1, 0
    )
    assert asset.vector_content is not None
    with pytest.raises(EditorError):
        project.create_vector_layer(workspace, "vectors.image-work", "Stale", options, 0, 0, 1, 0)
    manifest, _, _ = project.crop(
        workspace,
        "vectors.image-work",
        TransformTarget.LAYER,
        layer.id,
        5,
        7,
        60,
        40,
        manifest.revision,
    )
    manifest, _, assets = project.resize(
        workspace,
        "vectors.image-work",
        TransformTarget.LAYER,
        layer.id,
        120,
        80,
        ResizeFilter.LANCZOS,
        AspectPolicy.EXACT,
        None,
        manifest.revision,
    )
    content = assets[0].vector_content
    assert (content.scale_x, content.scale_y, content.offset_x, content.offset_y) == (
        2,
        2,
        -10,
        -14,
    )
    _, record = project.export(
        workspace, "vectors.image-work", "vectors.psd", ImageFormat.PSD, manifest.revision, False
    )
    exported = PSDImage.open(tmp_path / record.path)[0]
    assert exported.kind == "shape"
    assert exported.vector_mask.paths[0][0].anchor == pytest.approx((36 / 200, 30 / 320), abs=1e-7)
    assert exported.mask.bbox == (20, 30, 140, 110)
    assert exported.mask.background_color == 0
    with Image.open(tmp_path / "vectors.image-work" / assets[0].path) as image:
        assert exported.topil().convert("RGBA").tobytes() == image.convert("RGBA").tobytes()
    assert project.validate(workspace, "vectors.image-work")["valid"]


@pytest.mark.parametrize(
    "changes",
    [
        {"fill": "url(https://example.com/image)"},
        {"kind": "icon"},
        {"icon_name": "wrong kind"},
        {"stroke": {"dash": [1, -2]}},
        {"stroke": {"width": float("nan")}},
        {"width": 32768, "height": 32768},
        {"paths": []},
    ],
)
def test_vector_model_rejects_invalid_or_external_content(changes: dict) -> None:
    with pytest.raises(ValidationError):
        VectorLayerOptions.model_validate(
            {
                "width": 100,
                "height": 100,
                "paths": [rectangle(0, 0, 90, 90)],
                **changes,
            }
        )


def test_generated_svg_uses_only_geometry_and_paint_values() -> None:
    options = VectorLayerOptions.model_validate(
        {
            "width": 100,
            "height": 100,
            "kind": "icon",
            "icon_name": '<script>alert("test")</script>',
            "paths": [rectangle(1, 1, 99, 99)],
        }
    )
    svg = vector_svg(options)
    assert "<script>" not in svg and "href=" not in svg
    assert 'fill-rule="evenodd"' in svg


@pytest.mark.integration
def test_alpha_fill_is_independent_of_opaque_stroke(
    tmp_path: Path, engine: ImageMagickEngine
) -> None:
    options = VectorLayerOptions.model_validate(
        {
            "width": 100,
            "height": 80,
            "paths": [rectangle(10, 10, 90, 70)],
            "fill": "#12345680",
            "stroke": {"width": 4, "color": "#FF0000"},
        }
    )
    source = tmp_path / "alpha.png"
    render_vector(options, source, engine)
    output = tmp_path / "alpha.psd"
    PsdExporter("portable").export(
        output,
        200,
        160,
        "transparent",
        [
            PsdLayerSource(
                source,
                "Alpha fill",
                5,
                7,
                1,
                True,
                vector_content=VectorAssetContent(options=options).model_dump(mode="json"),
            )
        ],
    )
    layer = PSDImage.open(output)[0]
    assert Tag.BLEND_FILL_OPACITY not in layer.tagged_blocks
    gradient = layer.tagged_blocks.get_data(Tag.GRADIENT_FILL_SETTING)[b"Grad"]
    assert [float(stop[b"Opct"]) for stop in gradient[b"Trns"]] == pytest.approx(
        [128 / 255 * 100] * 2
    )
    assert float(layer.stroke.opacity) == 100
    assert layer.topil().getpixel((50, 40))[3] == 128
    assert layer.topil().getpixel((10, 40)) == (255, 0, 0, 255)


@pytest.mark.integration
def test_unevenly_scaled_strokes_embed_editable_original_geometry(
    tmp_path: Path,
    engine: ImageMagickEngine,
) -> None:
    registry = WorkspaceRegistry()
    workspace, _ = registry.register(str(tmp_path))
    project = ProjectService(registry, engine)
    project.create(workspace, "stretch.image-work", "Stretch", 500, 300)
    options = VectorLayerOptions.model_validate(
        {
            "width": 100,
            "height": 80,
            "paths": [rectangle(10, 10, 90, 70)],
            "kind": "icon",
            "icon_name": "frame",
            "fill": "#ABCDEF",
            "stroke": {"width": 4, "color": "#102030", "dash": [12, 8], "join": "round"},
        }
    )
    manifest, _, layer, _ = project.create_vector_layer(
        workspace, "stretch.image-work", "Stretched icon", options, 20, 30, 0.75, 0
    )
    manifest, _, _ = project.crop(
        workspace,
        "stretch.image-work",
        TransformTarget.LAYER,
        layer.id,
        5,
        7,
        70,
        50,
        manifest.revision,
    )
    manifest, _, assets = project.resize(
        workspace,
        "stretch.image-work",
        TransformTarget.LAYER,
        layer.id,
        140,
        150,
        ResizeFilter.LANCZOS,
        AspectPolicy.EXACT,
        None,
        manifest.revision,
    )
    _, record = project.export(
        workspace, "stretch.image-work", "stretch.psd", ImageFormat.PSD, manifest.revision, False
    )
    assert not record.parameters["warnings"]
    document = PSDImage.open(tmp_path / record.path)
    outer = document[0]
    assert outer.kind == "smartobject"
    assert outer.opacity == 191
    assert outer.smart_object.kind == "data" and outer.smart_object.is_psd()
    assert outer.smart_object.transform_box == (10, 9, 210, 9, 210, 249, 10, 249)
    assert outer.mask.bbox == (20, 30, 160, 180) and outer.mask.background_color == 0
    with Image.open(tmp_path / "stretch.image-work" / assets[0].path) as source:
        assert outer.topil().convert("RGBA").tobytes() == source.convert("RGBA").tobytes()
    original = PSDImage.open(io.BytesIO(outer.smart_object.data))
    assert original.size == (100, 80) and len(original) == 1
    shape = original[0]
    assert shape.kind == "shape" and shape.has_vector_mask()
    assert shape.stroke.line_width == 4
    assert [float(value) for value in shape.stroke.line_dash_set] == [3, 2]
    assert shape.stroke.line_join_type == "round"
    metadata = shape.tagged_blocks.get_data(Tag.METADATA_SETTING)[0].data
    assert json.loads(metadata[b"imageEditorVector"].value)["options"] == options.model_dump(
        mode="json"
    )
    assert shape.vector_mask.paths[0][0].anchor == pytest.approx((0.125, 0.1), abs=1e-7)
    assert not list((tmp_path / "stretch.image-work" / ".staging").iterdir())


@pytest.mark.integration
def test_multicolor_icon_has_independent_editable_parts_and_instances(
    tmp_path: Path,
    engine: ImageMagickEngine,
) -> None:
    options = VectorLayerOptions.model_validate(
        {
            "width": 100,
            "height": 80,
            "kind": "icon",
            "icon_name": "camera",
            "parts": [
                {"name": "Body", "paths": [rectangle(10, 10, 90, 70)], "fill": "#FF0000"},
                {
                    "name": "Lens",
                    "paths": [rectangle(35, 25, 65, 55)],
                    "fill": "#0000FF",
                    "stroke": {"color": "#FFFFFF", "width": 4},
                },
            ],
        }
    )
    source = tmp_path / "camera.png"
    render_vector(options, source, engine)
    with Image.open(source) as preview:
        assert preview.getpixel((20, 20)) == (255, 0, 0, 255)
        assert preview.getpixel((50, 40)) == (0, 0, 255, 255)
    output = tmp_path / "camera.psd"
    content = VectorAssetContent(options=options).model_dump(mode="json")
    result = PsdExporter("portable").export(
        output,
        300,
        180,
        "transparent",
        [
            PsdLayerSource(source, "Camera", 5, 7, 1, True, vector_content=content),
            PsdLayerSource(source, "Camera", 155, 7, 0.5, True, vector_content=content),
        ],
    )
    assert not result.warnings
    document = PSDImage.open(output)
    assert [layer.kind for layer in document] == ["smartobject", "smartobject"]
    assert document[0].smart_object.unique_id != document[1].smart_object.unique_id
    assert document[0].smart_object.data == document[1].smart_object.data
    original = PSDImage.open(io.BytesIO(document[0].smart_object.data))
    assert [layer.name for layer in original] == ["Body", "Lens"]
    assert all(layer.kind == "shape" and layer.has_vector_mask() for layer in original)
    assert original[1].stroke.line_width == 4
    for layer, expected_color in zip(original, [(255, 0, 0), (0, 0, 255)], strict=True):
        color = layer.tagged_blocks.get_data(Tag.SOLID_COLOR_SHEET_SETTING)[b"Clr "]
        assert tuple(float(color[key]) for key in (b"Rd  ", b"Grn ", b"Bl  ")) == expected_color
    metadata = document[0].tagged_blocks.get_data(Tag.METADATA_SETTING)[0].data
    assert json.loads(metadata[b"imageEditorVector"].value)["options"] == options.model_dump(
        mode="json"
    )
    # Terminators and the modern PlLd block are required for independent-editor interoperability.
    config = document[0].tagged_blocks.get_data(Tag.SMART_OBJECT_LAYER_DATA1).data
    assert config[b"Idnt"].value.endswith("\0")
    assert Tag.PLACED_LAYER2 in document[0].tagged_blocks
    assert all(link.version == 7 for link in document.tagged_blocks.get_data(Tag.LINKED_LAYER2))


@pytest.mark.parametrize(
    "extra",
    [
        {"paths": [rectangle(0, 0, 1, 1)]},
        {"fill": "#FF0000"},
        {"width": 10000, "height": 10000},
    ],
)
def test_multipart_vectors_reject_ambiguous_paint_or_excessive_raster_budget(extra: dict) -> None:
    with pytest.raises(ValidationError):
        VectorLayerOptions.model_validate(
            {
                "width": 100,
                "height": 100,
                "parts": [{"paths": [rectangle(0, 0, 10, 10)]}] * 2,
                **extra,
            }
        )


@pytest.mark.integration
def test_vector_parts_preserve_opacity_and_hidden_content(
    tmp_path: Path, engine: ImageMagickEngine
) -> None:
    options = VectorLayerOptions.model_validate(
        {
            "width": 40,
            "height": 40,
            "parts": [
                {
                    "name": "Translucent red",
                    "paths": [rectangle(5, 5, 35, 35)],
                    "fill": "#FF0000",
                    "opacity": 0.6,
                },
                {
                    "name": "Hidden green",
                    "paths": [rectangle(10, 10, 30, 30)],
                    "fill": "#00FF00",
                    "visible": False,
                },
            ],
        }
    )
    source = tmp_path / "parts.png"
    render_vector(options, source, engine)
    with Image.open(source) as preview:
        assert preview.getpixel((20, 20)) == (255, 0, 0, 153)
    output = tmp_path / "parts.psd"
    PsdExporter("portable").export(
        output,
        80,
        80,
        "transparent",
        [
            PsdLayerSource(
                source,
                "Parts",
                0,
                0,
                1,
                True,
                vector_content=VectorAssetContent(options=options).model_dump(mode="json"),
            )
        ],
    )
    root = PSDImage.open(output)[0]
    inner = PSDImage.open(io.BytesIO(root.smart_object.data))
    assert [layer.opacity for layer in inner] == [153, 255]
    assert [layer.visible for layer in inner] == [True, False]
    assert inner[1].topil().getpixel((20, 20)) == (0, 255, 0, 255)
    assert inner.topil().getpixel((20, 20)) == (255, 0, 0, 153)
