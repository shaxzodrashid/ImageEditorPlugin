from __future__ import annotations

import math
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path

import numpy as np
from PIL import Image, ImageChops, ImageColor, ImageDraw, ImageFilter

from .constants import MAX_DECODED_PIXELS, MAX_DIMENSION
from .errors import invalid
from .models import (
    AspectPolicy,
    CropEdit,
    DropShadowEdit,
    HueSaturationEdit,
    LayerAdjustment,
    LayerMaskOptions,
    LayerTransform,
    LevelsEdit,
    ResizeEdit,
    SelectionLayerMask,
)

RESIZE_MODIFIERS = {AspectPolicy.EXACT: "!", AspectPolicy.FIT: "", AspectPolicy.FILL: "^"}

Point = tuple[float, float]


def validate_size(width: int, height: int) -> None:
    if max(width, height) > MAX_DIMENSION or width * height > MAX_DECODED_PIXELS:
        raise invalid("The edited layer exceeds the supported image dimensions or pixel limit.")


def resize_placement(
    size: tuple[int, int], edit: ResizeEdit
) -> tuple[tuple[int, int], float, float, int, int]:
    width, height = size
    if edit.aspect_policy is AspectPolicy.EXACT:
        return (edit.width, edit.height), edit.width / width, edit.height / height, 0, 0
    ratios = edit.width / width, edit.height / height
    scale = min(ratios) if edit.aspect_policy is AspectPolicy.FIT else max(ratios)
    scaled_width = max(1, math.floor(width * scale + 0.5))
    scaled_height = max(1, math.floor(height * scale + 0.5))
    if edit.aspect_policy is AspectPolicy.FIT:
        return (scaled_width, scaled_height), scaled_width / width, scaled_height / height, 0, 0
    # ImageMagick's centered extent places odd differences on the right or bottom.
    return (
        (edit.width, edit.height),
        scaled_width / width,
        scaled_height / height,
        -((scaled_width - edit.width) // 2),
        -((scaled_height - edit.height) // 2),
    )


def rotation_placement(
    size: tuple[int, int], degrees: float
) -> tuple[tuple[int, int], Callable[[Point], Point]]:
    width, height = size
    radians = math.radians(degrees)
    cosine, sine = round(math.cos(radians), 15), round(math.sin(radians), 15)

    def rotate(point: Point) -> Point:
        x, y = point[0] - width / 2, point[1] - height / 2
        return x * cosine - y * sine, x * sine + y * cosine

    if degrees % 90 == 0:
        output = (height, width) if degrees % 180 else size
    else:
        corners = [rotate(point) for point in _rectangle(size)]
        left, right = min(x for x, _ in corners), max(x for x, _ in corners)
        top, bottom = min(y for _, y in corners), max(y for _, y in corners)
        output = (
            math.ceil(right + width / 2) - math.floor(left + width / 2),
            math.ceil(bottom + height / 2) - math.floor(top + height / 2),
        )

    def place(point: Point) -> Point:
        x, y = rotate(point)
        return x + output[0] / 2, y + output[1] / 2

    return output, place


@dataclass(frozen=True, slots=True)
class LayerGeometry:
    size: tuple[int, int]
    corners: tuple[Point, ...]
    crops: tuple[tuple[Point, ...], ...]

    def viewport_mask(self) -> Image.Image | None:
        if not self.crops:
            return None
        mask = Image.new("L", self.size, 255)
        for crop in self.crops:
            shape = Image.new("L", self.size)
            ImageDraw.Draw(shape).polygon([(x - 0.5, y - 0.5) for x, y in crop], fill=255)
            mask = ImageChops.multiply(mask, shape)
        return mask


def resolve_geometry(size: tuple[int, int], transforms: Sequence[LayerTransform]) -> LayerGeometry:
    corners = _rectangle(size)
    crops: list[tuple[Point, ...]] = []
    for step in transforms:
        size, mapping, crops_viewport = _transform_mapping(size, step)
        validate_size(*size)
        corners = tuple(map(mapping, corners))
        crops = [tuple(map(mapping, crop)) for crop in crops]
        if crops_viewport:
            crops.append(_rectangle(size))
    return LayerGeometry(size, corners, tuple(crops))


def _transform_mapping(
    size: tuple[int, int], step: LayerTransform
) -> tuple[tuple[int, int], Callable[[Point], Point], bool]:
    if isinstance(step, CropEdit):
        if step.x + step.width > size[0] or step.y + step.height > size[1]:
            raise invalid("Layer crop bounds must stay within the source asset at that step.")
        return (step.width, step.height), lambda point: (point[0] - step.x, point[1] - step.y), True
    if isinstance(step, ResizeEdit):
        target, sx, sy, dx, dy = resize_placement(size, step)
        return (
            target,
            lambda point: (point[0] * sx + dx, point[1] * sy + dy),
            (
                step.aspect_policy is AspectPolicy.FILL
                and (dx != 0 or dy != 0 or (round(size[0] * sx), round(size[1] * sy)) != target)
            ),
        )
    target, rotation = rotation_placement(size, step.degrees)
    return target, rotation, False


def _rectangle(size: tuple[int, int]) -> tuple[Point, ...]:
    width, height = size
    return (0, 0), (width, 0), (width, height), (0, height)


def mask_pixels(
    mask: LayerMaskOptions, size: tuple[int, int], selection_path: Path | None
) -> Image.Image:
    if isinstance(mask, SelectionLayerMask):
        if selection_path is None:
            raise invalid("The layer mask selection is unavailable.")
        with Image.open(selection_path) as opened:
            if opened.size != size:
                raise invalid("The layer mask dimensions must match the source image.")
            pixels = opened.convert("L")
    else:
        bounds = mask.bounds
        right, bottom = bounds.x + bounds.width, bounds.y + bounds.height
        if right > size[0] or bottom > size[1]:
            raise invalid("Layer mask bounds must stay within the untransformed source.")
        pixels = Image.new("L", size)
        draw = ImageDraw.Draw(pixels)
        box = (bounds.x, bounds.y, right - 1, bottom - 1)
        if mask.kind == "rectangle":
            draw.rectangle(box, fill=255)
        else:
            draw.ellipse(box, fill=255)
    return ImageChops.invert(pixels) if mask.invert else pixels


def edit_source_pixels(
    image: Image.Image,
    mask: LayerMaskOptions | None,
    selection_path: Path | None,
    adjustments: Sequence[LayerAdjustment],
) -> Image.Image:
    for adjustment in adjustments:
        if adjustment.enabled:
            image = (
                _levels(image, adjustment)
                if isinstance(adjustment, LevelsEdit)
                else (_hue_saturation(image, adjustment))
            )
    if mask is not None:
        pixels = mask_pixels(mask, image.size, selection_path)
        if mask.enabled:
            if mask.feather:
                pixels = pixels.filter(ImageFilter.GaussianBlur(mask.feather))
            image.putalpha(ImageChops.multiply(image.getchannel("A"), pixels))
    return image


def _levels(image: Image.Image, levels: LevelsEdit) -> Image.Image:
    span = levels.input_white - levels.input_black
    output_span = levels.output_white - levels.output_black
    colors = [
        round(
            levels.output_black
            + output_span
            * (min(1.0, max(0.0, (value - levels.input_black) / span)) ** (1 / levels.gamma))
        )
        for value in range(256)
    ]
    return image.point(colors * 3 + list(range(256)))


def _hue_saturation(image: Image.Image, edit: HueSaturationEdit) -> Image.Image:
    result = Image.new("RGBA", image.size)
    band_height = max(1, 262_144 // image.width)
    for top in range(0, image.height, band_height):
        band = image.crop((0, top, image.width, min(top + band_height, image.height)))
        rgba = np.array(band)
        rgb = rgba[:, :, :3].astype(np.float32) / 255
        high, low = rgb.max(axis=2), rgb.min(axis=2)
        delta = high - low
        light = (high + low) / 2
        chromatic = delta > 0
        denominator = np.where(chromatic, delta, 1)
        red, green, blue = rgb[:, :, 0], rgb[:, :, 1], rgb[:, :, 2]
        hue = np.where(
            red == high,
            (green - blue) / denominator,
            np.where(
                green == high, (blue - red) / denominator + 2, (red - green) / denominator + 4
            ),
        )
        hue = (hue + edit.hue / 60) % 6
        span = 1 - np.abs(2 * light - 1)
        saturation = delta / np.where(span > 0, span, 1)
        saturation_shift = edit.saturation / 100
        saturation += (1 - saturation if saturation_shift > 0 else saturation) * saturation_shift
        saturation = np.where(chromatic, saturation, 0)
        lightness_shift = edit.lightness / 100
        light += (1 - light if lightness_shift > 0 else light) * lightness_shift
        chroma = (1 - np.abs(2 * light - 1)) * saturation
        middle = light - chroma / 2
        for index, peak in enumerate((0, 2, 4)):
            distance = np.abs((hue - peak + 3) % 6 - 3)
            rgb_value = middle + chroma * np.clip(2 - distance, 0, 1)
            rgba[:, :, index] = np.rint(np.clip(rgb_value, 0, 1) * 255).astype(np.uint8)
        result.paste(Image.fromarray(rgba), (0, top))
    return result


def shadow_placement(
    size: tuple[int, int], shadow: DropShadowEdit
) -> tuple[tuple[int, int], int, int, int, int]:
    theta = math.radians(shadow.angle)
    dx = round(-shadow.distance * math.cos(theta))
    dy = round(shadow.distance * math.sin(theta))
    padding = shadow.size * 2
    left, top = min(0, dx - padding), min(0, dy - padding)
    width = size[0] + max(0, dx + padding) - left
    height = size[1] + max(0, dy + padding) - top
    validate_size(width, height)
    return (width, height), left, top, dx, dy


def render_shadow(path: Path, output: Path, shadow: DropShadowEdit) -> tuple[int, int]:
    with Image.open(path) as opened:
        base = opened.convert("RGBA")
    composite, left, top = composite_shadow(base, shadow)
    composite.save(output)
    return left, top


def composite_shadow(base: Image.Image, shadow: DropShadowEdit) -> tuple[Image.Image, int, int]:
    size, left, top, dx, dy = shadow_placement(base.size, shadow)
    alpha = Image.new("L", size)
    alpha.paste(base.getchannel("A"), (dx - left, dy - top))
    if shadow.size:
        alpha = alpha.filter(ImageFilter.GaussianBlur(shadow.size / 2))
    boost = 1 / max(0.02, 1 - shadow.spread / 100)
    alpha = alpha.point(
        [round(min(255, value * boost) * shadow.opacity / 100) for value in range(256)]
    )
    composite = Image.new("RGBA", size, ImageColor.getrgb(shadow.color))
    composite.putalpha(alpha)
    composite.alpha_composite(base, (-left, -top))
    return composite, left, top
