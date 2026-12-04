from __future__ import annotations

from typing import Any, cast

from PIL import Image
from psd_tools import PSDImage
from psd_tools.api import adjustments as adjustment_layers
from psd_tools.api.layers import Layer
from psd_tools.constants import Clipping, Tag
from psd_tools.psd import adjustments as adjustment_data
from psd_tools.psd.descriptor import Bool, Double, Enumerated, String, UnitFloat
from psd_tools.psd.layer_and_mask import ChannelDataList, LayerFlags, LayerRecord, MaskParameters
from psd_tools.terminology import Unit

from .models import DropShadowEdit, LayerAdjustment, LayerMaskOptions, LevelsEdit
from .psd_vector import _descriptor, _list, rgb_descriptor


def attach_source_mask(layer: Layer, options: LayerMaskOptions, pixels: Image.Image) -> None:
    layer.create_mask(pixels)
    data = layer._record.mask_data
    if data is None:
        raise ValueError("The editable PSD mask could not be created")
    data.flags.mask_disabled = not options.enabled
    if options.feather:
        data.flags.parameters_applied = True
        data.parameters = MaskParameters(user_mask_feather=options.feather)


def add_adjustment(document: PSDImage, settings: LayerAdjustment) -> Tag:
    record = LayerRecord(
        flags=LayerFlags(visible=settings.enabled, pixel_data_irrelevant=True),
        clipping=Clipping.NON_BASE,
    )
    if isinstance(settings, LevelsEdit):
        record.name = "Levels"
        master = adjustment_data.LevelRecord(
            settings.input_black,
            settings.input_white,
            settings.output_black,
            settings.output_white,
            round(settings.gamma * 100),
        )
        identity = adjustment_data.LevelRecord(0, 255, 0, 255, 100)
        record.tagged_blocks.set_data(
            Tag.LEVELS,
            version=2,
            items=[
                master,
                *([identity] * 26),
                adjustment_data.LevelRecord(),
                adjustment_data.LevelRecord(),
            ],
        )
        document.append(adjustment_layers.Levels(document, record, ChannelDataList()))
        return Tag.LEVELS

    record.name = "Hue/Saturation"
    ranges = [
        (315, 345, 15, 45),
        (15, 45, 75, 105),
        (75, 105, 135, 165),
        (135, 165, 195, 225),
        (195, 225, 255, 285),
        (255, 285, 315, 345),
    ]
    record.tagged_blocks.set_data(
        Tag.HUE_SATURATION,
        version=2,
        enable=0,
        colorization=(0, 0, 0),
        master=(settings.hue, settings.saturation, settings.lightness),
        items=[(sector, (0, 0, 0)) for sector in ranges],
    )
    document.append(adjustment_layers.HueSaturation(document, record, ChannelDataList()))
    return Tag.HUE_SATURATION


def attach_drop_shadow(layer: Layer, settings: DropShadowEdit) -> None:
    contour = _descriptor(
        {
            b"Nm  ": String("Linear"),
            b"Crv ": _list(
                [
                    _descriptor({b"Hrzn": Double(value), b"Vrtc": Double(value)}, classID=b"Pnt ")
                    for value in (0, 255)
                ]
            ),
        },
        classID=b"ShpC",
    )
    effect = _descriptor(
        {
            b"enab": Bool(settings.enabled),
            b"present": Bool(True),
            b"showInDialog": Bool(True),
            b"Md  ": Enumerated(b"BlnM", b"Nrml"),
            b"Clr ": rgb_descriptor(settings.color),
            b"Opct": UnitFloat(settings.opacity, Unit.Percent),
            b"uglg": Bool(False),
            b"lagl": UnitFloat(settings.angle, Unit.Angle),
            b"Dstn": UnitFloat(settings.distance, Unit.Pixels),
            b"Ckmt": UnitFloat(settings.spread, Unit.Pixels),
            b"blur": UnitFloat(settings.size, Unit.Pixels),
            b"Nose": UnitFloat(0, Unit.Percent),
            b"AntA": Bool(False),
            b"TrnS": contour,
            b"layerConceals": Bool(True),
        },
        classID=b"DrSh",
    )
    tag = Tag.OBJECT_BASED_EFFECTS_LAYER_INFO
    existing = layer.tagged_blocks.get_data(tag)
    if existing is None:
        layer.tagged_blocks.set_data(
            tag,
            cast(Any, {b"Scl ": UnitFloat(100, Unit.Percent), b"masterFXSwitch": Bool(True)}),
            version=0,
        )
        existing = layer.tagged_blocks.get_data(tag)
    existing[b"DrSh"] = effect
