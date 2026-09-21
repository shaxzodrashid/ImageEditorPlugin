"""Embedded editable documents with an independent outer affine transform."""

from __future__ import annotations

from hashlib import sha256
from typing import Any, cast
from uuid import NAMESPACE_URL, uuid5

from psd_tools import PSDImage
from psd_tools.api.layers import Layer
from psd_tools.constants import LinkedLayerType, PlacedLayerType, Tag
from psd_tools.psd.descriptor import (
    DescriptorBlock2,
    Double,
    Enumerated,
    Integer,
    String,
    UnitFloat,
)
from psd_tools.psd.linked_layer import LinkedLayer
from psd_tools.terminology import Unit

from .psd_vector import _block, _descriptor, _list


def attach_embedded_document(
    document: PSDImage,
    layer: Layer,
    data: bytes,
    width: int,
    height: int,
    transform: tuple[float, ...],
) -> None:
    """Embed actual PSD source layers, never a flattened PNG masquerading as vectors."""
    # Independent project layers must not accidentally share an editable smart-object source.
    identifier = str(
        uuid5(NAMESPACE_URL, "image-editor:" + sha256(data).hexdigest() + f":{len(document)}")
    )
    placed = str(uuid5(NAMESPACE_URL, identifier + layer.name + repr(transform)))
    bounds = _descriptor(
        {
            b"Top ": UnitFloat(0, Unit.Pixels),
            b"Left": UnitFloat(0, Unit.Pixels),
            b"Btom": UnitFloat(height, Unit.Pixels),
            b"Rght": UnitFloat(width, Unit.Pixels),
        },
        classID=b"Rctn",
    )
    warp_items: dict[bytes, Any] = {
        b"warpStyle": Enumerated(b"warpStyle", b"warpNone"),
        b"warpValue": Double(0),
        b"warpPerspective": Double(0),
        b"warpPerspectiveOther": Double(0),
        b"warpRotate": Enumerated(b"Ornt", b"Hrzn"),
        b"bounds": bounds,
        b"uOrder": Integer(4),
        b"vOrder": Integer(4),
    }
    transform_values = _list([Double(value) for value in transform])
    descriptor = _block(
        {
            b"Idnt": String(identifier + "\0"),
            b"placed": String(placed + "\0"),
            b"PgNm": Integer(1),
            b"totalPages": Integer(1),
            b"frameStep": _descriptor({b"numerator": Integer(0), b"denominator": Integer(600)}),
            b"duration": _descriptor({b"numerator": Integer(0), b"denominator": Integer(600)}),
            b"frameCount": Integer(1),
            b"Annt": Integer(16),
            b"Type": Integer(2),
            b"Trnf": transform_values,
            b"nonAffineTransform": transform_values,
            b"warp": _descriptor(warp_items, classID=b"warp"),
            b"Sz  ": _descriptor(
                {b"Wdth": Double(width), b"Hght": Double(height)}, classID=b"Pnt "
            ),
            b"Rslt": UnitFloat(72, Unit.Density),
        }
    )
    layer.tagged_blocks.set_data(Tag.SMART_OBJECT_LAYER_DATA1, version=4, data=descriptor)
    layer.tagged_blocks.set_data(
        Tag.PLACED_LAYER2,
        uuid=identifier.encode("ascii"),
        page=1,
        total_pages=1,
        anti_alias=16,
        layer_type=PlacedLayerType.RASTER,
        transform=transform,
        warp=DescriptorBlock2(cast(Any, warp_items), version=0, classID=b"warp"),
    )
    if document.tagged_blocks is None:
        raise ValueError("Document has no tagged-block container")
    links = document.tagged_blocks.get_data(Tag.LINKED_LAYER2)
    if links is None:
        document.tagged_blocks.set_data(Tag.LINKED_LAYER2, [])
        links = document.tagged_blocks.get_data(Tag.LINKED_LAYER2)
    if not any(item.uuid == identifier for item in links):
        links.append(
            LinkedLayer(
                kind=LinkedLayerType.DATA,
                version=7,
                uuid=identifier,
                filename="Editable source.psd\0",
                child_id="\0",
                mod_time=0.0,
                lock_state=0,
                filetype=b"8BPS",
                creator=b"8BIM",
                data=data,
            )
        )
