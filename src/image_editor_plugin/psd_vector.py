from __future__ import annotations

import json
import math
from typing import Any, cast

from PIL import Image
from psd_tools.api.layers import Layer
from psd_tools.constants import Tag
from psd_tools.psd.descriptor import (
    Bool,
    Descriptor,
    DescriptorBlock,
    Double,
    Enumerated,
    Integer,
    List,
    String,
    UnitFloat,
)
from psd_tools.psd.tagged_blocks import MetadataSetting
from psd_tools.psd.vector import (
    ClosedKnotUnlinked,
    ClosedPath,
    InitialFillRule,
    OpenKnotUnlinked,
    OpenPath,
    Path,
    PathFillRule,
)
from psd_tools.terminology import Unit

from .models import TextGradient, TextGradientStop, VectorAssetContent, VectorPoint
from .text_renderer import _rgba


def rgb_descriptor(color: str) -> Descriptor:
    red, green, blue, _ = _rgba(color)
    return _descriptor(
        {b"Rd  ": Double(red), b"Grn ": Double(green), b"Bl  ": Double(blue)}, classID=b"RGBC"
    )


def gradient_descriptor(gradient: TextGradient) -> DescriptorBlock:
    colors, transparency = [], []
    for stop in gradient.stops:
        location = round(stop.position * 4096)
        colors.append(
            _descriptor(
                {
                    b"Clr ": rgb_descriptor(stop.color),
                    b"Type": Enumerated(b"Clry", b"UsrS"),
                    b"Lctn": Integer(location),
                    b"Mdpn": Integer(50),
                },
                classID=b"Clrt",
            )
        )
        transparency.append(
            _descriptor(
                {
                    b"Opct": UnitFloat(_rgba(stop.color)[3] / 255 * 100, Unit.Percent),
                    b"Lctn": Integer(location),
                    b"Mdpn": Integer(50),
                },
                classID=b"TrnS",
            )
        )
    definition = _descriptor(
        {
            b"Nm  ": String("Image Editor gradient\0"),
            b"GrdF": Enumerated(b"GrdF", b"CstS"),
            # Source gradients use linear channel interpolation, not Photoshop's smooth ramp.
            b"Intr": Double(0),
            b"Clrs": _list(colors),
            b"Trns": _list(transparency),
        },
        classID=b"Grdn",
    )
    return _block(
        {
            b"Grad": definition,
            b"Angl": UnitFloat(-gradient.angle_degrees, Unit.Angle),
            b"Type": Enumerated(b"GrdT", b"Lnr "),
            b"Rvrs": Bool(False),
            b"Dthr": Bool(False),
            b"Algn": Bool(True),
            b"Scl ": UnitFloat(100, Unit.Percent),
            b"Ofst": _descriptor(
                {b"Hrzn": UnitFloat(0, Unit.Percent), b"Vrtc": UnitFloat(0, Unit.Percent)},
                classID=b"Pnt ",
            ),
        },
        classID=b"null",
    )


def attach_vector(
    layer: Layer, content: VectorAssetContent, canvas_width: int, canvas_height: int
) -> None:
    options = content.options

    def point(value: VectorPoint) -> tuple[float, float]:
        coordinates = (
            (layer.top + content.offset_y + value.y * content.scale_y) / canvas_height,
            (layer.left + content.offset_x + value.x * content.scale_x) / canvas_width,
        )
        if any(coordinate < -128 or coordinate >= 128 for coordinate in coordinates):
            raise ValueError("Vector coordinates exceed PSD's signed 8.24 path range")
        return coordinates

    records: list[Any] = [PathFillRule(), InitialFillRule(0)]
    for subpath in options.paths:
        knot_type = ClosedKnotUnlinked if subpath.closed else OpenKnotUnlinked
        knots: list[Any] = [
            knot_type(
                preceding=point(knot.preceding or knot.anchor),
                anchor=point(knot.anchor),
                leaving=point(knot.leaving or knot.anchor),
            )
            for knot in subpath.knots
        ]
        path_type = ClosedPath if subpath.closed else OpenPath
        records.append(path_type(knots, operation=0))  # SVG even-odd compound path.
    layer.tagged_blocks.set_data(Tag.VECTOR_MASK_SETTING1, path=Path(records))
    layer._record.flags.pixel_data_irrelevant = True
    gradient = options.gradient
    if gradient is None and options.fill is not None and _rgba(options.fill)[3] != 255:
        # Native fill-opacity also attenuates the stroke. A constant-color gradient
        # carries fill alpha independently, while metadata retains the original solid paint.
        gradient = TextGradient(
            stops=[
                TextGradientStop(color=options.fill, position=0),
                TextGradientStop(color=options.fill, position=1),
            ]
        )
    if gradient is not None:
        descriptor = gradient_descriptor(gradient)
        radians = math.radians(gradient.angle_degrees)
        dx, dy = math.cos(radians), math.sin(radians)
        source_length = abs(options.width * dx) + abs(options.height * dy)
        # The gradient is anchored to the original viewport, including after a crop.
        # Photoshop's 100% ramp meets the first edge along its axis; SVG spans the
        # projection of all four corners. Express the ramp in document coordinates
        # so native shape bounds do not change it when cached pixels are regenerated.
        tx, ty = dx / content.scale_x, dy / content.scale_y
        magnitude = math.hypot(tx, ty)
        tx, ty = tx / magnitude, ty / magnitude
        reference_length = min(
            canvas_width / abs(tx) if abs(tx) > 1e-12 else math.inf,
            canvas_height / abs(ty) if abs(ty) > 1e-12 else math.inf,
        )
        center_x = layer.left + content.offset_x + options.width * content.scale_x / 2
        center_y = layer.top + content.offset_y + options.height * content.scale_y / 2
        descriptor[b"Algn"] = Bool(False)
        descriptor[b"Angl"] = UnitFloat(-math.degrees(math.atan2(ty, tx)), Unit.Angle)
        descriptor[b"Scl "] = UnitFloat(
            source_length / magnitude / reference_length * 100, Unit.Percent
        )
        descriptor[b"Ofst"] = _descriptor(
            {
                b"Hrzn": UnitFloat((center_x / canvas_width - 0.5) * 100, Unit.Percent),
                b"Vrtc": UnitFloat((center_y / canvas_height - 0.5) * 100, Unit.Percent),
            },
            classID=b"Pnt ",
        )
        layer.tagged_blocks.set_data(Tag.GRADIENT_FILL_SETTING, descriptor.items())
    else:
        layer.tagged_blocks.set_data(
            Tag.SOLID_COLOR_SHEET_SETTING, {b"Clr ": rgb_descriptor(options.fill or "#000000")}
        )

    style = options.stroke
    # Photoshop expresses dash lengths as multiples of the stroke width.
    scale = math.sqrt(content.scale_x * content.scale_y)
    stroke: dict[bytes, Any] = {
        b"strokeStyleVersion": Integer(2),
        b"strokeEnabled": Bool(style is not None),
        b"fillEnabled": Bool(options.fill is not None or options.gradient is not None),
        b"strokeStyleLineWidth": UnitFloat((style.width if style else 1) * scale, Unit.Pixels),
        b"strokeStyleLineDashOffset": UnitFloat(
            style.dash_offset / style.width if style else 0, Unit.Points
        ),
        b"strokeStyleMiterLimit": Double(style.miter_limit if style else 4),
        b"strokeStyleLineCapType": Enumerated(
            b"strokeStyleLineCapType",
            {
                "butt": b"strokeStyleButtCap",
                "round": b"strokeStyleRoundCap",
                "square": b"strokeStyleSquareCap",
            }[style.cap if style else "butt"],
        ),
        b"strokeStyleLineJoinType": Enumerated(
            b"strokeStyleLineJoinType",
            {
                "miter": b"strokeStyleMiterJoin",
                "round": b"strokeStyleRoundJoin",
                "bevel": b"strokeStyleBevelJoin",
            }[style.join if style else "miter"],
        ),
        b"strokeStyleLineAlignment": Enumerated(
            b"strokeStyleLineAlignment", b"strokeStyleAlignCenter"
        ),
        b"strokeStyleScaleLock": Bool(False),
        b"strokeStyleStrokeAdjust": Bool(False),
        b"strokeStyleLineDashSet": _list(
            [UnitFloat(value / style.width, Unit.Points) for value in style.dash] if style else []
        ),
        b"strokeStyleBlendMode": Enumerated(b"BlnM", b"Nrml"),
        b"strokeStyleOpacity": UnitFloat(
            _rgba(style.color)[3] / 255 * 100 if style else 100, Unit.Percent
        ),
        b"strokeStyleContent": _descriptor(
            {b"Clr ": rgb_descriptor(style.color if style else "#000000")},
            classID=b"solidColorLayer",
        ),
        b"strokeStyleResolution": Double(72),
    }
    layer.tagged_blocks.set_data(Tag.VECTOR_STROKE_DATA, stroke, classID=b"strokeStyle")
    attach_vector_metadata(layer, content)
    # Keep cropped geometry editable outside the visible viewport.
    if (
        content.offset_x != 0
        or content.offset_y != 0
        or abs(options.width * content.scale_x - layer.width) > 0.01
        or abs(options.height * content.scale_y - layer.height) > 0.01
    ):
        layer.create_mask(Image.new("L", (layer.width, layer.height), 255))


def attach_vector_metadata(layer: Layer, content: VectorAssetContent) -> None:
    metadata = _block(
        {
            b"imageEditorVector": String(
                json.dumps(content.model_dump(mode="json"), sort_keys=True)
            ),
        }
    )
    data: Any = metadata
    layer.tagged_blocks.set_data(
        Tag.METADATA_SETTING, [MetadataSetting(key=b"cust", copy_on_sheet=True, data=data)]
    )


def _descriptor(items: dict[bytes, Any], *, classID: bytes = b"null") -> Descriptor:
    # psd-tools attrs-generated constructor hints retain unbound generic type variables.
    return Descriptor(cast(Any, items), classID=classID)


def _block(items: dict[bytes, Any], *, classID: bytes = b"null") -> DescriptorBlock:
    return DescriptorBlock(cast(Any, items), classID=classID)


def _list(items: list[Any]) -> List:
    return List(items)
