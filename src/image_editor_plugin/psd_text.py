"""Portable Photoshop Type records, independent of a PhotoshopAPI native wheel.

The channel data remains the exact project preview. TySh carries the editable
text, while EngineData carries UTF-16 style ranges and paragraph configuration.
"""

from __future__ import annotations

import math
from typing import Any, cast

from PIL import Image
from psd_tools.api.layers import Layer
from psd_tools.constants import Tag
from psd_tools.psd import engine_data as ed
from psd_tools.psd.descriptor import (
    Bool,
    DescriptorBlock,
    Double,
    Enumerated,
    Integer,
    RawData,
    String,
    UnitFloat,
)
from psd_tools.terminology import Unit

from .models import TextAssetContent, TextGradient
from .psd_vector import _descriptor, gradient_descriptor
from .text_renderer import _rgba


def requires_text_spans(content: TextAssetContent) -> bool:
    return any(run.style.gradient is not None for run in content.options.runs)


def attach_text(
    layer: Layer, content: TextAssetContent, point_origin: tuple[float, float] | None = None
) -> None:
    if requires_text_spans(content):
        raise ValueError("Gradient text requires an editable Type-span container")
    options = content.options
    text = "".join(run.text for run in options.runs).replace("\r\n", "\r").replace("\n", "\r")
    engine = _engine_data(content, point_origin)
    descriptor = DescriptorBlock(classID=b"TxLr")
    descriptor[b"Txt "] = String(text)
    descriptor[b"textGridding"] = Enumerated(b"textGridding", b"None")
    descriptor[b"Ornt"] = Enumerated(b"Ornt", b"Hrzn")
    descriptor[b"AntA"] = Enumerated(b"Annt", b"AnSm")
    descriptor[b"TextIndex"] = Integer(0)
    descriptor[b"EngineData"] = RawData(engine.tobytes())
    warp = DescriptorBlock(classID=b"warp")
    warp[b"warpStyle"] = Enumerated(b"warpStyle", b"warpNone")
    warp[b"warpValue"] = Double(0)
    warp[b"warpPerspective"] = Double(0)
    warp[b"warpPerspectiveOther"] = Double(0)
    warp[b"warpRotate"] = Enumerated(b"Ornt", b"Hrzn")
    layer.tagged_blocks.set_data(
        Tag.TYPE_TOOL_OBJECT_SETTING,
        text_version=50,
        transform=(
            content.scale_x,
            0.0,
            0.0,
            content.scale_y,
            layer.left
            + content.offset_x
            + (point_origin[0] * content.scale_x if point_origin else 0),
            layer.top
            + content.offset_y
            + (point_origin[1] * content.scale_y if point_origin else 0),
        ),
        text_data=descriptor,
        warp=warp,
        left=0,
        top=0,
        right=content.width,
        bottom=content.height,
    )
    # A crop is a viewport, not a destructive change to the editable characters.
    if (
        content.offset_x != 0
        or content.offset_y != 0
        or abs(content.width * content.scale_x - layer.width) > 0.01
        or abs(content.height * content.scale_y - layer.height) > 0.01
    ):
        layer.create_mask(Image.new("L", (layer.width, layer.height), 255))


def _utf16_length(text: str) -> int:
    return len(text.encode("utf-16-be")) // 2


def _engine_data(
    content: TextAssetContent, point_origin: tuple[float, float] | None = None
) -> ed.EngineData:
    options = content.options
    fonts: list[dict[str, Any]] = []
    names: list[str] = []
    styles: list[dict[str, Any]] = []
    lengths: list[int] = []
    for run, font in zip(options.runs, content.fonts, strict=True):
        if font.postscript_name not in names:
            names.append(font.postscript_name)
            fonts.append({"Name": font.postscript_name, "Script": 0, "FontType": 0, "Synthetic": 0})
        style = run.style
        red, green, blue, alpha = _rgba(style.color or "#000000")
        styles.append(
            {
                "StyleSheet": {
                    "StyleSheetData": {
                        "Font": names.index(font.postscript_name),
                        "FontSize": float(style.font_size),
                        "FauxBold": style.bold and "bold" not in font.style.casefold(),
                        "FauxItalic": style.italic
                        and not any(
                            word in font.style.casefold() for word in ("italic", "oblique")
                        ),
                        "AutoLeading": True,
                        "Leading": 0.0,
                        "HorizontalScale": 1.0,
                        "VerticalScale": 1.0,
                        "Tracking": 0,
                        "AutoKerning": True,
                        "Kerning": 0,
                        "BaselineShift": 0.0,
                        "FontCaps": 0,
                        "FontBaseline": 0,
                        "Underline": style.underline,
                        "Strikethrough": style.strikethrough,
                        "Ligatures": True,
                        "FillColor": {
                            "Type": 1,
                            "Values": [alpha / 255, red / 255, green / 255, blue / 255],
                        },
                        "FillFlag": True,
                        "StrokeFlag": False,
                        "FillFirst": True,
                    }
                }
            }
        )
        lengths.append(_utf16_length(run.text.replace("\r\n", "\r").replace("\n", "\r")))
    lengths[-1] += 1  # Photoshop's terminal paragraph character has a style too.
    text = (
        "".join(run.text for run in options.runs).replace("\r\n", "\r").replace("\n", "\r") + "\r"
    )
    paragraph = {
        "DefaultStyleSheet": 0,
        "Properties": {
            "Justification": {"left": 0, "right": 1, "center": 2}[options.alignment.value],
            "FirstLineIndent": 0.0,
            "StartIndent": 0.0,
            "EndIndent": 0.0,
            "SpaceBefore": 0.0,
            "SpaceAfter": 0.0,
            "AutoHyphenate": False,
            "WordSpacing": [1.0, 1.0, 1.0],
            "LetterSpacing": [0.0, 0.0, 0.0],
            "GlyphSpacing": [1.0, 1.0, 1.0],
            "AutoLeading": options.line_spacing,
            "LeadingType": 0,
            "EveryLineComposer": False,
        },
    }
    paragraph_lengths = [_utf16_length(part) + 1 for part in text.split("\r")[:-1]]
    resources = {
        "FontSet": fonts,
        "TheNormalStyleSheet": 0,
        "TheNormalParagraphSheet": 0,
        "StyleSheetSet": [{"Name": "Normal RGB", **styles[0]["StyleSheet"]}],
        "ParagraphSheetSet": [{"Name": "Normal RGB", **paragraph}],
        "KinsokuSet": [],
        "MojiKumiSet": [],
        "SuperscriptSize": 0.583,
        "SuperscriptPosition": 0.333,
        "SubscriptSize": 0.583,
        "SubscriptPosition": 0.333,
        "SmallCapSize": 0.7,
    }
    bounds = [
        float(options.padding),
        float(options.padding),
        float(content.width - options.padding),
        float(content.height - options.padding),
    ]
    engine_dict = {
        "Editor": {"Text": text},
        "ParagraphRun": {
            "DefaultRunData": {
                "ParagraphSheet": {"DefaultStyleSheet": 0, "Properties": {}},
                "Adjustments": {"Axis": [1.0, 0.0, 1.0], "XY": [0.0, 0.0]},
            },
            "RunArray": [
                {
                    "ParagraphSheet": paragraph,
                    "Adjustments": {"Axis": [1.0, 0.0, 1.0], "XY": [0.0, 0.0]},
                }
                for _ in paragraph_lengths
            ],
            "RunLengthArray": paragraph_lengths,
            "IsJoinable": 1,
        },
        "StyleRun": {
            "DefaultRunData": {"StyleSheet": {"StyleSheetData": {}}},
            "RunArray": styles,
            "RunLengthArray": lengths,
            "IsJoinable": 2,
        },
        "AntiAlias": 3,
        "UseFractionalGlyphWidths": True,
        "Rendered": {
            "Version": 1,
            "Shapes": {
                "WritingDirection": 0,
                "Children": [
                    {
                        "ShapeType": 1,
                        "Procession": 0,
                        "Lines": {"WritingDirection": 0, "Children": []},
                        "Cookie": {
                            "Photoshop": {
                                "ShapeType": 1,
                                "BoxBounds": bounds,
                                "Base": {
                                    "ShapeType": 1,
                                    "TransformPoint0": [1.0, 0.0],
                                    "TransformPoint1": [0.0, 1.0],
                                    "TransformPoint2": [0.0, 0.0],
                                },
                            }
                        },
                    }
                ],
            },
        },
    }
    if point_origin is not None:
        node = engine_dict["Rendered"]["Shapes"]["Children"][0]  # type: ignore[index]
        node["ShapeType"] = 0
        node["Cookie"]["Photoshop"] = {
            "ShapeType": 0,
            "PointBase": [0.0, 0.0],
            "Base": {
                "ShapeType": 0,
                "TransformPoint0": [1.0, 0.0],
                "TransformPoint1": [0.0, 1.0],
                "TransformPoint2": [0.0, 0.0],
            },
        }
    result = ed.EngineData()
    for key, value in {
        "EngineDict": engine_dict,
        "ResourceDict": resources,
        "DocumentResources": resources,
    }.items():
        result[key] = _encode(value)
    return result


def attach_gradient_overlay(
    layer: Layer, gradient: TextGradient, bounds: tuple[float, float, float, float]
) -> None:
    """Use a native layer effect on editable Type; cache holds the unpainted glyph mask."""
    descriptor = gradient_descriptor(gradient)
    dx, dy = (
        math.cos(math.radians(gradient.angle_degrees)),
        math.sin(math.radians(gradient.angle_degrees)),
    )
    length = abs(bounds[2] * dx) + abs(bounds[3] * dy)
    reference = min(
        layer.width / abs(dx) if abs(dx) > 1e-12 else math.inf,
        layer.height / abs(dy) if abs(dy) > 1e-12 else math.inf,
    )
    descriptor[b"Scl "] = UnitFloat(length / reference * 100, Unit.Percent)
    descriptor[b"Ofst"] = _descriptor(
        {
            b"Hrzn": UnitFloat(
                ((bounds[0] + bounds[2] / 2) / layer.width - 0.5) * 100, Unit.Percent
            ),
            b"Vrtc": UnitFloat(
                ((bounds[1] + bounds[3] / 2) / layer.height - 0.5) * 100, Unit.Percent
            ),
        },
        classID=b"Pnt ",
    )
    effect = _descriptor(
        {
            **dict(descriptor),
            b"enab": Bool(True),
            b"present": Bool(True),
            b"showInDialog": Bool(True),
            b"Md  ": Enumerated(b"BlnM", b"Nrml"),
            b"Opct": UnitFloat(100, Unit.Percent),
        },
        classID=b"GrFl",
    )
    layer.tagged_blocks.set_data(
        Tag.OBJECT_BASED_EFFECTS_LAYER_INFO,
        cast(
            Any,
            {b"Scl ": UnitFloat(100, Unit.Percent), b"masterFXSwitch": Bool(True), b"GrFl": effect},
        ),
        version=0,
    )
    layer.tagged_blocks.set_data(Tag.BLEND_FILL_OPACITY, 0)


def _encode(value: Any) -> Any:
    if isinstance(value, dict):
        result = ed.Dict()
        for key, child in value.items():
            result[key] = _encode(child)
        return result
    if isinstance(value, list):
        return ed.List([_encode(child) for child in value])
    if isinstance(value, bool):
        return ed.Bool(value)
    if isinstance(value, int):
        return ed.Integer(value)
    if isinstance(value, float):
        return ed.Float(value)
    if isinstance(value, str):
        return ed.String(value)
    raise TypeError(f"Unsupported EngineData value: {type(value).__name__}")
