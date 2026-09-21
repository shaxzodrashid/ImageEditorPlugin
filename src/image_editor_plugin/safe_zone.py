from __future__ import annotations

from .constants import (
    SAFE_ZONE_REFERENCE_BOTTOM,
    SAFE_ZONE_REFERENCE_HEIGHT,
    SAFE_ZONE_REFERENCE_LEFT,
    SAFE_ZONE_REFERENCE_RIGHT,
    SAFE_ZONE_REFERENCE_TOP,
    SAFE_ZONE_REFERENCE_WIDTH,
)
from .errors import invalid


def resolve_safe_zone_margins(
    width: int, height: int, margin_pixels: int | None = None
) -> dict[str, int]:
    """One geometry contract for the QA preview and PSD's nonprinting guides."""
    if margin_pixels is None:
        margins = {
            "top": max(1, round(height * SAFE_ZONE_REFERENCE_TOP / SAFE_ZONE_REFERENCE_HEIGHT)),
            "right": max(1, round(width * SAFE_ZONE_REFERENCE_RIGHT / SAFE_ZONE_REFERENCE_WIDTH)),
            "bottom": max(
                1, round(height * SAFE_ZONE_REFERENCE_BOTTOM / SAFE_ZONE_REFERENCE_HEIGHT)
            ),
            "left": max(1, round(width * SAFE_ZONE_REFERENCE_LEFT / SAFE_ZONE_REFERENCE_WIDTH)),
        }
    else:
        if isinstance(margin_pixels, bool) or not isinstance(margin_pixels, int):
            raise invalid("Safe-zone margin_pixels must be an integer.")
        margins = dict.fromkeys(("top", "right", "bottom", "left"), margin_pixels)
    if any(value < 1 for value in margins.values()):
        raise invalid("Safe-zone margin_pixels must be at least 1.")
    if margins["left"] + margins["right"] >= width or margins["top"] + margins["bottom"] >= height:
        raise invalid("Safe-zone margins must leave a non-empty inner area.")
    return margins


def safe_zone_guides(
    width: int, height: int, margin_pixels: int | None = None
) -> list[tuple[int, int]]:
    """PSD resource 1032: position in 1/32 pixel; direction 0=vertical, 1=horizontal."""
    margins = resolve_safe_zone_margins(width, height, margin_pixels)
    return [
        (margins["left"] * 32, 0),
        ((width - margins["right"]) * 32, 0),
        (margins["top"] * 32, 1),
        ((height - margins["bottom"]) * 32, 1),
    ]
