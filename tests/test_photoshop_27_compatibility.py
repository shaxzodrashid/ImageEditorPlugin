from __future__ import annotations

import io
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
from PIL import Image, ImageChops, ImageDraw
from psd_tools import PSDImage
from psd_tools.constants import Tag

from image_editor_plugin.layer_edits import edit_source_pixels, resolve_geometry
from image_editor_plugin.models import (
    CropEdit,
    DropShadowEdit,
    HueSaturationEdit,
    LevelsEdit,
    RichTextLayerOptions,
    SelectionBounds,
    ShapeLayerMask,
    VectorAssetContent,
    VectorLayerOptions,
)
from image_editor_plugin.psd_export import PsdEditSource, PsdExporter, PsdLayerSource
from image_editor_plugin.text_renderer import RichTextRenderer

RUN_NATIVE_PHOTOSHOP_TEST = "IMAGE_EDITOR_RUN_NATIVE_PHOTOSHOP_TEST"


@pytest.mark.native_photoshop
def test_photoshop_27_8_opens_layered_psd_without_repair_dialog(tmp_path: Path) -> None:
    """Use Photoshop COM as the release gate for native Photoshop compatibility.

    This test is deliberately opt-in: it starts and quits Photoshop, so it never touches an
    interactive designer session. Enable it only on a dedicated Windows 27.8 verification host.
    """

    if sys.platform != "win32":
        pytest.skip("Native Photoshop 27.8 verification is a Windows COM test.")
    if os.environ.get(RUN_NATIVE_PHOTOSHOP_TEST) != "1":
        pytest.skip(f"Set {RUN_NATIVE_PHOTOSHOP_TEST}=1 on a dedicated Photoshop 27.8 host.")
    if _photoshop_is_running():
        pytest.skip(
            "Photoshop is already running; native verification must not disrupt a user session."
        )

    lower = tmp_path / "lower.png"
    upper = tmp_path / "upper.png"
    Image.new("RGBA", (12, 8), (230, 40, 60, 180)).save(lower)
    Image.new("RGBA", (6, 11), (20, 90, 240, 255)).save(upper)
    output = tmp_path / "photoshop-27-8-contract.psd"
    PsdExporter().export(
        output,
        width=64,
        height=48,
        canvas_background="#102030",
        layers=[
            PsdLayerSource(lower, "Lower artwork", 4, 5, 0.5, True),
            PsdLayerSource(upper, "Hidden guide", 30, 20, 1.0, False),
        ],
    )

    environment = {**os.environ, "IMAGE_EDITOR_NATIVE_PSD_PATH": str(output)}
    result = subprocess.run(
        ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", _photoshop_script()],
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
        env=environment,
    )
    assert result.returncode == 0, result.stderr or result.stdout


def _photoshop_is_running() -> bool:
    result = subprocess.run(
        ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", "Get-Process Photoshop"],
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    return result.returncode == 0


def _photoshop_script() -> str:
    return """
$ErrorActionPreference = 'Stop'
$application = $null
$document = $null
try {
    $application = New-Object -ComObject Photoshop.Application
    if (-not $application.Version.StartsWith('27.8')) {
        throw "Expected Adobe Photoshop 27.8, found $($application.Version)."
    }
    # psDisplayErrorDialogs; a repair/corruption prompt fails the gate.
    $application.DisplayDialogs = 2
    $path = [Environment]::GetEnvironmentVariable('IMAGE_EDITOR_NATIVE_PSD_PATH')
    $document = $application.Open($path)
    if ($document.Width -ne 64 -or $document.Height -ne 48) {
        throw 'Photoshop opened the PSD with unexpected canvas dimensions.'
    }
    $names = @($document.Layers | ForEach-Object { $_.Name })
    foreach ($expected in @('Canvas Background', 'Lower artwork', 'Hidden guide')) {
        if ($names -notcontains $expected) {
            throw "Photoshop is missing expected layer: $expected"
        }
    }
}
finally {
    if ($null -ne $document) { $document.Close(2) } # psDoNotSaveChanges
    if ($null -ne $application) { $application.Quit() }
}
"""


@pytest.mark.native_photoshop
def test_photoshop_edits_type_and_vector_identity_and_keeps_guides(tmp_path: Path) -> None:
    """Native re-render gate; always opt-in and never uses an existing designer session."""
    if sys.platform != "win32" or os.environ.get(RUN_NATIVE_PHOTOSHOP_TEST) != "1":
        pytest.skip("Requires an opt-in idle Photoshop 27.8 Windows host")
    if _photoshop_is_running():
        pytest.skip("Photoshop is already running; do not disrupt the user's session")
    text_path = tmp_path / "text.png"
    rendered = RichTextRenderer().render(
        RichTextLayerOptions.model_validate(
            {
                "runs": [{"text": "Before", "style": {"font_size": 24, "color": "#123456"}}],
            }
        ),
        text_path,
    )
    vector = VectorLayerOptions.model_validate(
        {
            "width": 64,
            "height": 64,
            "fill": "#0000FF",
            "stroke": {"width": 4, "color": "#FF0000"},
            "kind": "icon",
            "icon_name": "square",
            "paths": [
                {
                    "knots": [
                        {"anchor": {"x": x, "y": y}}
                        for x, y in [(8, 8), (56, 8), (56, 56), (8, 56)]
                    ]
                }
            ],
        }
    )
    icon_path = tmp_path / "icon.png"
    icon = Image.new("RGBA", (64, 64))
    ImageDraw.Draw(icon).rectangle((8, 8, 56, 56), fill="#0000FF", outline="#FF0000", width=4)
    icon.save(icon_path)
    stretched_path = tmp_path / "stretched.png"
    icon.resize((128, 64)).save(stretched_path)
    gradient_path = tmp_path / "gradient.png"
    gradient_text = RichTextRenderer().render(
        RichTextLayerOptions.model_validate(
            {
                "runs": [
                    {
                        "text": "Before",
                        "style": {
                            "font_size": 24,
                            "gradient": {
                                "stops": [
                                    {"position": 0, "color": "#FF000080"},
                                    {"position": 1, "color": "#00FF00"},
                                ]
                            },
                        },
                    }
                ],
            }
        ),
        gradient_path,
    )
    output = tmp_path / "editable.psd"
    edited = tmp_path / "edited.psd"
    before_png = tmp_path / "before.png"
    after_png = tmp_path / "edited.png"
    photo_source = tmp_path / "photo.png"
    photo_crop = tmp_path / "photo-crop.png"
    photo = Image.new("RGBA", (70, 50), "#AA2E32")
    ImageDraw.Draw(photo).rectangle((10, 5, 27, 40), fill="#148EAE")
    photo.save(photo_source)
    mask = ShapeLayerMask(kind="ellipse", bounds=SelectionBounds(x=5, y=4, width=54, height=41))
    levels = LevelsEdit(gamma=0.75)
    hue = HueSaturationEdit(hue=40)
    crop = CropEdit(x=8, y=5, width=52, height=40)
    edit_source_pixels(photo, mask, None, [levels, hue]).crop((8, 5, 60, 45)).save(photo_crop)
    PsdExporter("portable").export(
        output,
        320,
        200,
        "#FFFFFF",
        [
            PsdLayerSource(
                text_path, "Type", 20, 20, 1, True, rendered.content.model_dump(mode="json")
            ),
            PsdLayerSource(
                icon_path,
                "Icon",
                200,
                60,
                1,
                True,
                vector_content=VectorAssetContent(options=vector).model_dump(mode="json"),
            ),
            PsdLayerSource(
                stretched_path,
                "Stretched icon",
                100,
                110,
                1,
                True,
                vector_content=VectorAssetContent(options=vector, scale_x=2).model_dump(
                    mode="json"
                ),
                vector_source=str(icon_path),
            ),
            PsdLayerSource(
                gradient_path,
                "Gradient Type",
                20,
                80,
                1,
                True,
                gradient_text.content.model_dump(mode="json"),
            ),
            PsdLayerSource(
                photo_crop,
                "Editable photo",
                252,
                132,
                1,
                True,
                editable_source=PsdEditSource(
                    str(photo_source),
                    resolve_geometry((70, 50), [crop]),
                    mask.model_dump(mode="json"),
                    None,
                    [levels.model_dump(mode="json"), hue.model_dump(mode="json")],
                    None,
                    None,
                    None,
                ),
                shadow=DropShadowEdit(distance=5).model_dump(mode="json"),
            ),
        ],
    )
    javascript = f"""
var d=app.activeDocument;
if(d.guides.length!==4) throw new Error('Missing safe-zone guides');
var t=d.artLayers.getByName('Type');
if(t.kind!==LayerKind.TEXT || t.textItem.contents!=='Before') throw new Error('Lost Type identity');
d.saveAs(new File({json.dumps(before_png.as_posix())}),
    new PNGSaveOptions(),true,Extension.LOWERCASE);
t.textItem.contents='After';
var v=d.artLayers.getByName('Icon');
if(v.kind!==LayerKind.SOLIDFILL) throw new Error('Lost vector fill identity');
v.resize(125,125,AnchorPosition.TOPLEFT);
var s=d.artLayers.getByName('Stretched icon');
if(s.kind!==LayerKind.SMARTOBJECT) throw new Error('Lost editable container');
d.activeLayer=s;
executeAction(stringIDToTypeID('placedLayerEditContents'),undefined,DialogModes.NO);
var inner=app.activeDocument;
if(inner.activeLayer.kind!==LayerKind.SOLIDFILL) throw new Error('Source is no longer a vector');
inner.activeLayer.name='Edited source';
inner.save();
inner.close(SaveOptions.DONOTSAVECHANGES);
var gt=d.artLayers.getByName('Gradient Type');
d.activeLayer=gt;
executeAction(stringIDToTypeID('placedLayerEditContents'),undefined,DialogModes.NO);
var gradientDocument=app.activeDocument;
if(gradientDocument.activeLayer.kind!==LayerKind.TEXT)
    throw new Error('Gradient text was rasterized');
gradientDocument.activeLayer.textItem.contents='After';
gradientDocument.save();
gradientDocument.close(SaveOptions.DONOTSAVECHANGES);
var photo=d.artLayers.getByName('Editable photo');
if(photo.kind!==LayerKind.SMARTOBJECT) throw new Error('Lost editable raster source');
d.activeLayer=photo;
function s(name) {{return stringIDToTypeID(name);}}
function disableMask() {{
    var ref=new ActionReference();
    ref.putEnumerated(s('layer'),s('ordinal'),s('targetEnum'));
    var current=executeActionGet(ref);
    if(!current.getBoolean(s('userMaskEnabled'))) throw new Error('Missing editable mask');
    var request=new ActionDescriptor();
    request.putReference(s('null'),ref);
    var settings=new ActionDescriptor();
    settings.putBoolean(s('userMaskEnabled'),false);
    request.putObject(s('to'),s('layer'),settings);
    executeAction(s('set'),request,DialogModes.NO);
}}
disableMask();
var effectsRef=new ActionReference();
effectsRef.putProperty(s('property'),s('layerEffects'));
effectsRef.putEnumerated(s('layer'),s('ordinal'),s('targetEnum'));
var effects=executeActionGet(effectsRef).getObjectValue(s('layerEffects'));
var shadow=effects.getObjectValue(s('dropShadow'));
shadow.putUnitDouble(s('distance'),s('pixelsUnit'),11);
effects.putObject(s('dropShadow'),s('dropShadow'),shadow);
var effectsChange=new ActionDescriptor();
effectsChange.putReference(s('null'),effectsRef);
effectsChange.putObject(s('to'),s('layerEffects'),effects);
executeAction(s('set'),effectsChange,DialogModes.NO);
executeAction(s('placedLayerEditContents'),undefined,DialogModes.NO);
var photoDocument=app.activeDocument;
var levels=photoDocument.artLayers.getByName('Levels');
var hue=photoDocument.artLayers.getByName('Hue/Saturation');
if(levels.kind!==LayerKind.LEVELS || hue.kind!==LayerKind.HUESATURATION)
    throw new Error('Lost native photo adjustment layers');
levels.visible=false;
hue.visible=false;
photoDocument.activeLayer=photoDocument.artLayers.getByName('Source');
disableMask();
photoDocument.save();
photoDocument.close(SaveOptions.DONOTSAVECHANGES);
d.saveAs(new File({json.dumps(edited.as_posix())}),
    new PhotoshopSaveOptions(),true,Extension.LOWERCASE);
d.saveAs(new File({json.dumps(after_png.as_posix())}),
    new PNGSaveOptions(),true,Extension.LOWERCASE);
"""
    environment = {
        **os.environ,
        "IMAGE_EDITOR_NATIVE_PSD_PATH": str(output),
        "IMAGE_EDITOR_NATIVE_PSD_SCRIPT": javascript,
    }
    script = _photoshop_script()
    start = script.index("    $names = ")
    end = script.index("\n}\nfinally", start)
    script = (
        script[:start]
        + """    $application.DoJavaScript(
        [Environment]::GetEnvironmentVariable('IMAGE_EDITOR_NATIVE_PSD_SCRIPT')
    )
"""
        + script[end:]
    )
    script = script.replace(
        "$document.Width -ne 64 -or $document.Height -ne 48",
        "$document.Width -ne 320 -or $document.Height -ne 200",
    )
    result = subprocess.run(
        ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", script],
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
        env=environment,
    )
    assert result.returncode == 0, result.stderr or result.stdout
    actual = PSDImage.open(edited)
    type_layer = next(layer for layer in actual if layer.name == "Type")
    assert type_layer.kind == "type" and type_layer.text.rstrip("\r") == "After"
    shape = next(layer for layer in actual if layer.name == "Icon")
    assert shape.kind == "shape" and shape.has_vector_mask()
    assert shape.vector_mask.bbox[2] - shape.vector_mask.bbox[0] == pytest.approx(
        60 / 320, abs=1e-5
    )
    stretched = next(layer for layer in actual if layer.name == "Stretched icon")
    assert stretched.kind == "smartobject"
    assert stretched.smart_object.transform_box == (100, 110, 228, 110, 228, 174, 100, 174)
    source = PSDImage.open(io.BytesIO(stretched.smart_object.data))
    assert source[0].kind == "shape" and source[0].name == "Edited source"
    assert source[0].stroke.line_width == 4
    gradient = next(layer for layer in actual if layer.name == "Gradient Type")
    gradient_source = PSDImage.open(io.BytesIO(gradient.smart_object.data))
    assert gradient_source[0].kind == "type" and gradient_source[0].text.rstrip("\r") == "After"
    assert Tag.OBJECT_BASED_EFFECTS_LAYER_INFO in gradient_source[0].tagged_blocks
    photo = next(layer for layer in actual if layer.name == "Editable photo")
    assert photo.mask.disabled
    assert next(photo.effects.find("DropShadow")).distance == 11
    photo_source = PSDImage.open(io.BytesIO(photo.smart_object.data))
    assert photo_source[0].mask.disabled
    assert [layer.visible for layer in photo_source[1:]] == [False, False]
    with Image.open(after_png) as image, Image.open(before_png) as before:
        assert image.getbbox() is not None
        assert image.crop((20, 20, 160, 80)).convert("RGB").getextrema() != ((255, 255),) * 3
        assert (
            ImageChops.difference(
                image.crop((20, 20, 160, 80)).convert("RGB"),
                before.crop((20, 20, 160, 80)).convert("RGB"),
            ).getbbox()
            is not None
        )
        assert (
            ImageChops.difference(
                image.crop((20, 80, 100, 115)).convert("RGB"),
                before.crop((20, 80, 100, 115)).convert("RGB"),
            ).getbbox()
            is not None
        )
