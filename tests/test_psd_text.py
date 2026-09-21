from __future__ import annotations

import io
import shutil
from dataclasses import asdict
from pathlib import Path

import pytest
from PIL import Image
from psd_tools import PSDImage
from psd_tools.api.layers import TypeLayer
from psd_tools.constants import Tag

from image_editor_plugin.errors import EditorError
from image_editor_plugin.models import RichTextLayerOptions
from image_editor_plugin.psd_export import PsdExporter, PsdLayerSource
from image_editor_plugin.text_renderer import RichTextRenderer


@pytest.mark.integration
def test_project_text_crop_resize_export_and_legacy_recovery(tmp_path: Path) -> None:
    from image_editor_plugin.engine import ImageMagickEngine
    from image_editor_plugin.files import atomic_write_json
    from image_editor_plugin.models import AspectPolicy, ImageFormat, ResizeFilter, TransformTarget
    from image_editor_plugin.project import ProjectService
    from image_editor_plugin.security import WorkspaceRegistry

    executable = shutil.which("magick")
    if executable is None:
        pytest.skip("ImageMagick is required")
    registry = WorkspaceRegistry()
    workspace, _ = registry.register(str(tmp_path))
    projects = ProjectService(registry, ImageMagickEngine(executable))
    project_path = "text.image-work"
    projects.create(workspace, project_path, "Text", 400, 300)
    options = RichTextLayerOptions.model_validate(
        {
            "runs": [{"text": "Editable heading", "style": {"font_size": 24, "bold": True}}],
            "padding": 8,
        }
    )
    manifest, original, layer, _ = projects.create_text_layer(
        workspace, project_path, "Text", options, 11, 12, 1, 0
    )
    assert original.text_content is not None
    assert original.text_content.options == options
    manifest, _, crop = projects.crop(
        workspace, project_path, TransformTarget.LAYER, layer.id, 5, 3, 70, 20, manifest.revision
    )
    assert crop is not None and crop.text_content is not None
    assert (crop.text_content.offset_x, crop.text_content.offset_y) == (-5, -3)
    manifest, _, resized = projects.resize(
        workspace,
        project_path,
        TransformTarget.LAYER,
        layer.id,
        140,
        60,
        ResizeFilter.LANCZOS,
        AspectPolicy.EXACT,
        None,
        manifest.revision,
    )
    content = resized[0].text_content
    assert content is not None and content.options == options
    assert (content.scale_x, content.scale_y, content.offset_x, content.offset_y) == (2, 3, -10, -9)
    # Simulate an existing schema 1.3 project with only its original operation history.
    for asset in manifest.assets:
        asset.text_content = None
    atomic_write_json(tmp_path / project_path / "manifest.json", manifest.model_dump(mode="json"))
    manifest, record = projects.export(
        workspace, project_path, "legacy.psd", ImageFormat.PSD, manifest.revision, False
    )
    recovered = PSDImage.open(tmp_path / record.path)[0]
    assert recovered.kind == "type" and recovered.text == "Editable heading"
    assert recovered.transform == (2, 0, 0, 3, 1, 3)
    assert recovered.mask.bbox == (11, 12, 151, 72)
    assert not record.parameters["warnings"]
    assert record.parameters["safe_zone_guides"] == [
        {"position_pixels": 24, "orientation": "vertical"},
        {"position_pixels": 376, "orientation": "vertical"},
        {"position_pixels": 14, "orientation": "horizontal"},
        {"position_pixels": 284, "orientation": "horizontal"},
    ]


def test_gradient_text_exports_editable_type_and_gradient_effects(tmp_path: Path) -> None:
    options = RichTextLayerOptions.model_validate(
        {
            "runs": [
                {
                    "text": "Gradient",
                    "style": {
                        "font_size": 24,
                        "gradient": {
                            "angle_degrees": 30,
                            "stops": [
                                {"position": 0, "color": "#FF000080"},
                                {"position": 1, "color": "#00FF00FF"},
                            ],
                        },
                    },
                }
            ]
        }
    )
    source = tmp_path / "gradient.png"
    rendered = RichTextRenderer().render(options, source)
    assert rendered.content.options == options
    output = tmp_path / "gradient.psd"
    result = PsdExporter("portable").export(
        output,
        320,
        200,
        "transparent",
        [
            PsdLayerSource(
                source, "Gradient", 10, 10, 1, True, rendered.content.model_dump(mode="json")
            )
        ],
    )
    assert not result.warnings
    layer = PSDImage.open(output)[0]
    assert layer.kind == "smartobject"
    child = PSDImage.open(io.BytesIO(layer.smart_object.data))
    assert len(child) == 1 and child[0].kind == "type"
    assert child[0].text == "Gradient"
    effects = child[0].tagged_blocks.get_data(Tag.OBJECT_BASED_EFFECTS_LAYER_INFO)
    assert bool(effects[b"masterFXSwitch"])
    gradient = effects[b"GrFl"]
    assert float(gradient[b"Angl"]) == -30
    assert len(gradient[b"Grad"][b"Clrs"]) == 2
    assert float(gradient[b"Grad"][b"Trns"][0][b"Opct"]) == pytest.approx(128 / 255 * 100)
    assert child[0].tagged_blocks.get_data(Tag.BLEND_FILL_OPACITY) == 0
    with Image.open(source) as original:
        assert layer.topil().convert("RGBA").tobytes() == original.tobytes()


def test_editable_type_preserves_unicode_styles_font_names_and_pixels(tmp_path: Path) -> None:
    options = RichTextLayerOptions.model_validate(
        {
            "runs": [
                {"text": "A😀 ", "style": {"font_size": 32, "color": "#12345680", "bold": True}},
                {
                    "text": "Привет\nWorld",
                    "style": {
                        "font_size": 24,
                        "color": "#987654",
                        "italic": True,
                        "underline": True,
                        "strikethrough": True,
                    },
                },
            ],
            "alignment": "center",
            "line_spacing": 1.5,
            "max_width": 300,
            "padding": 6,
        }
    )
    source = tmp_path / "text.png"
    rendered = RichTextRenderer().render(options, source)
    output = tmp_path / "type.psd"
    result = PsdExporter("native").export(
        output,
        640,
        480,
        "transparent",
        [
            PsdLayerSource(
                source,
                "Editable heading",
                17,
                23,
                0.5,
                False,
                rendered.content.model_dump(mode="json"),
            )
        ],
    )
    assert result.backend == "psd-tools"  # Pixel-only native backend cannot erase identity.
    assert not result.warnings
    layer = PSDImage.open(output)[0]
    assert isinstance(layer, TypeLayer)
    assert layer.text == "A😀 Привет\rWorld"
    assert layer.transform == (1, 0, 0, 1, 17, 23)
    assert layer.opacity == 127 and not layer.visible
    styles = layer.engine_dict["StyleRun"]
    assert [item.value for item in styles["RunLengthArray"]] == [4, 13]
    assert styles["RunArray"][0]["StyleSheet"]["StyleSheetData"]["FontSize"].value == 32
    second = styles["RunArray"][1]["StyleSheet"]["StyleSheetData"]
    assert second["Underline"].value and second["Strikethrough"].value
    assert second["FillColor"]["Values"][1].value == round(152 / 255, 8)
    fonts = layer.resource_dict["FontSet"]
    assert [item["Name"].value for item in fonts] == [
        font.postscript_name for font in rendered.content.fonts
    ]
    paragraph = layer.engine_dict["ParagraphRun"]["RunArray"][0]["ParagraphSheet"]["Properties"]
    assert paragraph["Justification"].value == 2
    assert paragraph["AutoLeading"].value == 1.5
    with Image.open(source) as original:
        assert layer.topil().convert("RGBA").tobytes() == original.tobytes()


def test_cropped_scaled_type_retains_text_and_editable_viewport_mask(tmp_path: Path) -> None:
    source = tmp_path / "text.png"
    rendered = RichTextRenderer().render(
        RichTextLayerOptions.model_validate(
            {"runs": [{"text": "Cropped heading", "style": {"font_size": 24}}]}
        ),
        source,
    )
    content = rendered.content.model_copy(deep=True)
    content.scale_x, content.scale_y = 2, 1.5
    content.offset_x, content.offset_y = -10, -3
    with Image.open(source) as original:
        transformed = original.resize((original.width * 2, round(original.height * 1.5)))
        transformed = transformed.crop((10, 3, 110, 33))
    transformed.save(source)
    output = tmp_path / "crop.psd"
    PsdExporter("portable").export(
        output,
        320,
        200,
        "transparent",
        [PsdLayerSource(source, "Text viewport", -5, 20, 1, True, content.model_dump(mode="json"))],
    )
    layer = PSDImage.open(output)[0]
    assert layer.kind == "type" and layer.text == "Cropped heading"
    assert layer.transform == (2, 0, 0, 1.5, -15, 17)
    assert layer.mask is not None
    assert layer.mask.bbox == (-5, 20, 95, 50)
    assert layer.mask.background_color == 0
    assert layer.mask.topil().getextrema() == (255, 255)
    assert layer.topil().convert("RGBA").tobytes() == transformed.tobytes()


@pytest.mark.integration
def test_saved_gradient_atlas_exports_without_loading_fonts_after_crop_and_resize(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from image_editor_plugin.engine import ImageMagickEngine
    from image_editor_plugin.models import AspectPolicy, ResizeFilter, TransformTarget
    from image_editor_plugin.project import ProjectService
    from image_editor_plugin.psd_worker import _write_and_validate
    from image_editor_plugin.security import WorkspaceRegistry

    executable = shutil.which("magick")
    if executable is None:
        pytest.skip("ImageMagick is required")
    registry = WorkspaceRegistry()
    workspace, _ = registry.register(str(tmp_path))
    projects = ProjectService(registry, ImageMagickEngine(executable))
    projects.create(workspace, "atlas.image-work", "Atlas", 400, 240)
    options = RichTextLayerOptions.model_validate(
        {
            "runs": [
                {"text": "New ", "style": {"font_size": 32, "color": "#123456", "bold": True}},
                {
                    "text": "Now",
                    "style": {
                        "font_size": 32,
                        "italic": True,
                        "underline": True,
                        "strikethrough": True,
                        "gradient": {
                            "angle_degrees": 45,
                            "stops": [
                                {"position": 0, "color": "#FF000080"},
                                {"position": 1, "color": "#00FF00"},
                            ],
                        },
                    },
                },
            ],
            "alignment": "right",
            "padding": 8,
            "line_spacing": 1.4,
        }
    )
    manifest, original, layer, _ = projects.create_text_layer(
        workspace, "atlas.image-work", "Headline", options, 12, 14, 0.6, 0
    )
    assert original.text_content.atlas_asset_id is not None
    assert [fragment.text for fragment in original.text_content.fragments] == ["New", "Now"]
    manifest, _, _ = projects.crop(
        workspace,
        "atlas.image-work",
        TransformTarget.LAYER,
        layer.id,
        2,
        3,
        original.width - 4,
        original.height - 6,
        manifest.revision,
    )
    manifest, _, resized = projects.resize(
        workspace,
        "atlas.image-work",
        TransformTarget.LAYER,
        layer.id,
        (original.width - 4) * 2,
        (original.height - 6) * 3,
        ResizeFilter.LANCZOS,
        AspectPolicy.EXACT,
        None,
        manifest.revision,
    )

    def font_use_forbidden(*args: object, **kwargs: object) -> None:
        raise AssertionError("Saved gradient export must not regenerate text or load fonts")

    monkeypatch.setattr(RichTextRenderer, "render", font_use_forbidden)
    output = tmp_path / "atlas.psd"
    _write_and_validate(
        {
            "output": str(output),
            "width": 400,
            "height": 240,
            "canvas_background": "transparent",
            "layers": [
                asdict(item)
                for item in projects._psd_layers(tmp_path / "atlas.image-work", manifest)
            ],
        }
    )
    exported = PSDImage.open(output)[0]
    assert exported.kind == "smartobject" and exported.opacity == 153
    assert exported.smart_object.transform_box == (
        8,
        5,
        8 + original.width * 2,
        5,
        8 + original.width * 2,
        5 + original.height * 3,
        8,
        5 + original.height * 3,
    )
    inner = PSDImage.open(io.BytesIO(exported.smart_object.data))
    assert [span.kind for span in inner] == ["type", "type"]
    assert [span.text for span in inner] == ["New", "Now"]
    assert Tag.OBJECT_BASED_EFFECTS_LAYER_INFO not in inner[0].tagged_blocks
    assert Tag.OBJECT_BASED_EFFECTS_LAYER_INFO in inner[1].tagged_blocks
    for span, fragment in zip(inner, original.text_content.fragments, strict=True):
        assert span.transform == (1, 0, 0, 1, fragment.cursor_x, fragment.baseline)
    decorations = inner[1].engine_dict["StyleRun"]["RunArray"][0]["StyleSheet"]["StyleSheetData"]
    assert decorations["Underline"].value and decorations["Strikethrough"].value
    with Image.open(tmp_path / "atlas.image-work" / resized[0].path) as expected:
        assert exported.topil().convert("RGBA").tobytes() == expected.convert("RGBA").tobytes()
    assert projects.validate(workspace, "atlas.image-work")["valid"]


def test_gradient_atlas_and_main_preview_are_rolled_back_on_commit_failure(
    service: tuple,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    projects, workspace = service
    projects.create(workspace, "rollback.image-work", "Rollback", 100, 100)

    def reject_commit(*args: object) -> None:
        raise RuntimeError("injected commit failure")

    monkeypatch.setattr(projects, "_commit", reject_commit)
    options = RichTextLayerOptions.model_validate(
        {
            "runs": [
                {
                    "text": "Gradient",
                    "style": {
                        "font_size": 20,
                        "gradient": {
                            "stops": [
                                {"position": 0, "color": "#FF0000"},
                                {"position": 1, "color": "#0000FF"},
                            ]
                        },
                    },
                }
            ]
        }
    )
    with pytest.raises(RuntimeError, match="injected commit"):
        projects.create_text_layer(workspace, "rollback.image-work", "Title", options, 0, 0, 1, 0)
    assert projects.inspect(workspace, "rollback.image-work").revision == 0
    assert not list((tmp_path / "rollback.image-work" / "assets" / "derived").iterdir())
    assert not list((tmp_path / "rollback.image-work" / ".staging").iterdir())


def test_legacy_gradient_font_mismatch_is_actionable_and_never_rasterized(tmp_path: Path) -> None:
    source = tmp_path / "source.png"
    options = RichTextLayerOptions.model_validate(
        {
            "runs": [
                {
                    "text": "Legacy",
                    "style": {
                        "font_size": 24,
                        "gradient": {
                            "stops": [
                                {"position": 0, "color": "#FF0000"},
                                {"position": 1, "color": "#00FF00"},
                            ]
                        },
                    },
                }
            ]
        }
    )
    rendered = RichTextRenderer().render(options, source)
    content = rendered.content.model_copy(deep=True)
    content.fonts[0].sha256 = "0" * 64
    output = tmp_path / "preserved.psd"
    output.write_bytes(b"existing delivery")
    with pytest.raises(EditorError) as failure:
        PsdExporter("portable").export(
            output,
            200,
            100,
            "transparent",
            [PsdLayerSource(source, "Legacy", 0, 0, 1, True, content.model_dump(mode="json"))],
        )
    assert failure.value.code == "TEXT_SOURCE_UNAVAILABLE"
    assert failure.value.remediation
    assert output.read_bytes() == b"existing delivery"


def test_invisible_gradient_character_still_has_editable_text_identity(tmp_path: Path) -> None:
    options = RichTextLayerOptions.model_validate(
        {
            "padding": 0,
            "runs": [
                {
                    "text": "\u200b",
                    "style": {
                        "font_size": 20,
                        "gradient": {
                            "stops": [
                                {"position": 0, "color": "#FF0000"},
                                {"position": 1, "color": "#00FF00"},
                            ]
                        },
                    },
                }
            ],
        }
    )
    source = tmp_path / "empty.png"
    rendered = RichTextRenderer().render(options, source)
    assert rendered.width >= 1 and rendered.fragments
    output = tmp_path / "empty.psd"
    PsdExporter("portable").export(
        output,
        100,
        100,
        "transparent",
        [
            PsdLayerSource(
                source, "Invisible type", 0, 0, 1, True, rendered.content.model_dump(mode="json")
            )
        ],
    )
    root = PSDImage.open(output)[0]
    child = PSDImage.open(io.BytesIO(root.smart_object.data))[0]
    assert child.kind == "type" and child.text == "\u200b"
    assert root.topil().getchannel("A").getbbox() is None
