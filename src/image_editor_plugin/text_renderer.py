from __future__ import annotations

import math
import os
import re
from dataclasses import dataclass, field
from pathlib import Path

import numpy as np
from fontTools.ttLib import TTFont  # type: ignore[import-untyped]
from PIL import Image, ImageChops, ImageDraw, ImageFont
from PIL import __version__ as PILLOW_VERSION

from .constants import MAX_DECODED_PIXELS, MAX_DIMENSION
from .errors import EditorError, invalid
from .files import sha256_file
from .font_service import FontService
from .models import (
    ResolvedTextFont,
    RichTextLayerOptions,
    RichTextStyle,
    TextAssetContent,
    TextFontFamily,
    TextFragment,
    TextGradientStop,
)

RENDERER_NAME = "Pillow"
RENDERER_VERSION = PILLOW_VERSION


@dataclass(frozen=True, slots=True)
class RenderedText:
    width: int
    height: int
    content: TextAssetContent
    fragments: list[TextFragment] = field(default_factory=list)
    atlas: Image.Image | None = None


@dataclass(frozen=True, slots=True)
class _Token:
    text: str
    style: RichTextStyle
    font: ImageFont.FreeTypeFont
    advance: int
    run_index: int


@dataclass(slots=True)
class _Line:
    tokens: list[_Token]
    width: int = 0
    ascent: int = 0
    descent: int = 0

    def append(self, token: _Token) -> None:
        self.tokens.append(token)
        self.width += token.advance
        ascent, descent = token.font.getmetrics()
        self.ascent = max(self.ascent, ascent)
        self.descent = max(self.descent, descent)


class RichTextRenderer:
    """Render validated rich text to a transparent, portable PNG asset."""

    def __init__(self, fonts: FontService | None = None) -> None:
        self.fonts = fonts or FontService()

    def render(self, options: RichTextLayerOptions, output: Path) -> RenderedText:
        lines = self._layout(options)
        padding = options.padding
        content_width = max(line.width for line in lines)
        content_height = sum(
            max(1, math.ceil((line.ascent + line.descent) * options.line_spacing)) for line in lines
        )
        width = max(1, content_width + padding * 2)
        height = max(1, content_height + padding * 2)
        if width > MAX_DIMENSION or height > MAX_DIMENSION:
            raise invalid(f"Rendered text dimensions cannot exceed {MAX_DIMENSION} pixels.")
        if width * height > MAX_DECODED_PIXELS:
            raise invalid("Rendered text exceeds the 100 million decoded-pixel limit.")

        canvas = Image.new("RGBA", (width, height), (0, 0, 0, 0))
        capture_fragments = any(run.style.gradient is not None for run in options.runs)
        fragment_images: list[tuple[TextFragment, Image.Image]] = []
        top = padding
        for line in lines:
            available = content_width - line.width
            offset = 0
            if options.alignment.value == "center":
                offset = available // 2
            elif options.alignment.value == "right":
                offset = available
            baseline = top + line.ascent
            cursor = padding + offset
            for token in line.tokens:
                mask = Image.new("L", (width, height), 0)
                draw = ImageDraw.Draw(mask)
                left, upper, right, lower = draw.textbbox(
                    (cursor, baseline), token.text, font=token.font, anchor="ls"
                )
                draw.text((cursor, baseline), token.text, font=token.font, fill=255, anchor="ls")
                self._draw_decorations(draw, cursor, baseline, token)
                painted = self._composite_fill(
                    canvas,
                    mask,
                    token.style,
                    (left, upper, max(1, right - left), max(1, lower - upper)),
                )
                bounds = mask.getbbox()
                if bounds is None and capture_fragments and token.text.strip():
                    empty_x = min(max(0, cursor), width - 1)
                    empty_y = min(max(0, baseline), height - 1)
                    bounds = (empty_x, empty_y, empty_x + 1, empty_y + 1)
                if capture_fragments and bounds is not None:
                    fragment = TextFragment(
                        text=token.text,
                        run_index=token.run_index,
                        x=bounds[0],
                        y=bounds[1],
                        width=bounds[2] - bounds[0],
                        height=bounds[3] - bounds[1],
                        cursor_x=cursor,
                        baseline=baseline,
                        gradient_bounds=(
                            int(left),
                            int(upper),
                            max(1, int(right - left)),
                            max(1, int(lower - upper)),
                        ),
                    )
                    if token.style.gradient is not None:
                        cached = Image.new("RGBA", (fragment.width, fragment.height), "white")
                        cached.putalpha(mask.crop(bounds))
                    else:
                        cached = painted.crop(bounds)
                    fragment_images.append((fragment, cached))
                cursor += token.advance
            top += max(1, math.ceil((line.ascent + line.descent) * options.line_spacing))

        output.parent.mkdir(parents=True, exist_ok=True)
        canvas.save(output, format="PNG", optimize=False)
        fonts = []
        for run in options.runs:
            font = self._font(run.style, run.text)
            with TTFont(font.path, fontNumber=font.index, lazy=True) as face:
                postscript_name = face["name"].getDebugName(6)
            if not postscript_name:
                raise invalid("The selected font has no PostScript name for editable text export.")
            family, style = font.getname()
            if not isinstance(font.path, (str, bytes, os.PathLike)):
                raise invalid("Editable text requires a file-backed font.")
            fonts.append(
                ResolvedTextFont(
                    postscript_name=postscript_name,
                    family=family or postscript_name,
                    style=style or "Regular",
                    sha256=sha256_file(Path(os.fsdecode(font.path))),
                )
            )
        fragments, atlas = _pack_fragments(fragment_images)
        return RenderedText(
            width,
            height,
            TextAssetContent(
                options=options.model_copy(deep=True),
                fonts=fonts,
                width=width,
                height=height,
            ),
            fragments,
            atlas,
        )

    def first_baseline(self, options: RichTextLayerOptions) -> int:
        """Top-of-layer to baseline distance for SVG text placement."""
        return options.padding + self._layout(options)[0].ascent

    def _layout(self, options: RichTextLayerOptions) -> list[_Line]:
        if not "".join(run.text for run in options.runs).strip():
            raise invalid("Rich text must contain at least one non-whitespace character.")
        lines: list[_Line] = []
        current = _Line([])
        for run_index, run in enumerate(options.runs):
            font = self._font(run.style, run.text)
            for piece in re.findall(r"[^\s]+|[ \t]+|\r?\n", run.text):
                if piece in {"\n", "\r\n"}:
                    lines.append(current)
                    current = _Line([])
                    continue
                token = _Token(piece, run.style, font, math.ceil(font.getlength(piece)), run_index)
                is_space = piece.isspace()
                if is_space and not current.tokens:
                    continue
                if (
                    options.max_width is not None
                    and token.advance > options.max_width
                    and not is_space
                ):
                    raise invalid(
                        "A word is wider than max_width; increase max_width or reduce font_size."
                    )
                if (
                    options.max_width is not None
                    and current.tokens
                    and current.width + token.advance > options.max_width
                    and not is_space
                ):
                    lines.append(current)
                    current = _Line([])
                if (
                    is_space
                    and options.max_width is not None
                    and current.width + token.advance > options.max_width
                ):
                    continue
                current.append(token)
        if current.tokens or not lines:
            lines.append(current)
        for line in lines:
            if not line.tokens:
                fallback = self._font(options.runs[0].style, options.runs[0].text)
                ascent, descent = fallback.getmetrics()
                line.ascent, line.descent = ascent, descent
        return lines

    @staticmethod
    def _draw_decorations(draw: ImageDraw.ImageDraw, x: int, baseline: int, token: _Token) -> None:
        ascent, descent = token.font.getmetrics()
        thickness = max(1, token.style.font_size // 18)
        if token.style.underline:
            y = baseline + max(1, descent // 2)
            draw.line((x, y, x + token.advance, y), fill=255, width=thickness)
        if token.style.strikethrough:
            y = baseline - round(ascent * 0.32)
            draw.line((x, y, x + token.advance, y), fill=255, width=thickness)

    @staticmethod
    def _composite_fill(
        canvas: Image.Image,
        mask: Image.Image,
        style: RichTextStyle,
        gradient_bounds: tuple[float, float, float, float],
    ) -> Image.Image:
        if style.gradient is None:
            assert style.color is not None
            color = _rgba(style.color)
            alpha = mask.point(lambda value: value * color[3] // 255)
            fill = Image.new("RGBA", canvas.size, color[:3] + (0,))
            fill.putalpha(alpha)
        else:
            fill = _linear_gradient(
                canvas.size,
                style.gradient.angle_degrees,
                style.gradient.stops,
                gradient_bounds,
            )
            fill.putalpha(ImageChops.multiply(fill.getchannel("A"), mask))
        canvas.alpha_composite(fill)
        return fill

    def _font(self, style: RichTextStyle, text: str) -> ImageFont.FreeTypeFont:
        selected = self.fonts.font_for_style(style, text)
        if selected is not None:
            return selected
        for candidate in _font_candidates(style.font_family, style.bold, style.italic):
            try:
                return ImageFont.truetype(candidate, style.font_size)
            except OSError:
                continue
        raise EditorError(
            "DEPENDENCY_UNAVAILABLE",
            f"No installed font is available for the '{style.font_family.value}' family.",
            False,
            ("Install DejaVu fonts or an equivalent system sans, serif, and monospace font.",),
        )


def _pack_fragments(
    images: list[tuple[TextFragment, Image.Image]],
) -> tuple[list[TextFragment], Image.Image | None]:
    if not images:
        return [], None
    area = sum((image.width + 1) * (image.height + 1) for _, image in images)
    width = min(
        MAX_DIMENSION, max(max(image.width for _, image in images), math.ceil(math.sqrt(area)))
    )
    fragments: list[TextFragment] = []
    x = y = row_height = 0
    for fragment, image in images:
        if x and x + image.width > width:
            x = 0
            y += row_height + 1
            row_height = 0
        fragments.append(fragment.model_copy(update={"atlas_x": x, "atlas_y": y}))
        x += image.width + 1
        row_height = max(row_height, image.height)
    height = y + row_height
    if height > MAX_DIMENSION or width * height > MAX_DECODED_PIXELS:
        raise invalid("Text fragment atlas exceeds the image resource limits.")
    atlas = Image.new("RGBA", (width, height))
    for fragment, (_, image) in zip(fragments, images, strict=True):
        atlas.paste(image, (fragment.atlas_x, fragment.atlas_y))
    return fragments, atlas


def _font_candidates(family: TextFontFamily, bold: bool, italic: bool) -> tuple[str, ...]:
    suffix = "BoldOblique" if bold and italic else "Bold" if bold else "Oblique" if italic else ""
    windows_suffix = "bi" if bold and italic else "bd" if bold else "i" if italic else ""
    if family is TextFontFamily.SANS:
        base = "DejaVuSans"
        windows = f"arial{windows_suffix}.ttf" if windows_suffix else "arial.ttf"
    elif family is TextFontFamily.SERIF:
        base = "DejaVuSerif"
        windows = f"times{windows_suffix}.ttf" if windows_suffix else "times.ttf"
    else:
        base = "DejaVuSansMono"
        windows = f"consola{'z' if bold and italic else 'b' if bold else 'i' if italic else ''}.ttf"
    mac = {
        TextFontFamily.SANS: "Arial",
        TextFontFamily.SERIF: "Times New Roman",
        TextFontFamily.MONO: "Courier New",
    }[family]
    mac += (" Bold" if bold else "") + (" Italic" if italic else "") + ".ttf"
    filename = f"{base}{('-' + suffix) if suffix else ''}.ttf"
    candidates = [
        filename,
        str(Path("C:/Windows/Fonts") / windows),
        str(Path("/usr/share/fonts/truetype/dejavu") / filename),
        str(Path("/usr/local/share/fonts") / filename),
        str(Path("/Library/Fonts") / filename),
        str(Path("/System/Library/Fonts/Supplemental") / mac),
    ]
    usable: list[str] = []
    for candidate in candidates:
        path = Path(candidate)
        if not path.is_absolute() or path.is_file():
            usable.append(candidate)
    return tuple(usable)


def _rgba(value: str) -> tuple[int, int, int, int]:
    hex_value = value.removeprefix("#")
    if len(hex_value) == 6:
        hex_value += "FF"
    red, green, blue, alpha = (int(hex_value[index : index + 2], 16) for index in range(0, 8, 2))
    return red, green, blue, alpha


def _linear_gradient(
    size: tuple[int, int],
    angle_degrees: float,
    stops: list[TextGradientStop],
    bounds: tuple[float, float, float, float],
) -> Image.Image:
    typed_stops = [(item.position, _rgba(item.color)) for item in stops]
    width, height = size
    left, top, bounds_width, bounds_height = bounds
    radians = math.radians(angle_degrees)
    direction_x, direction_y = math.cos(radians), math.sin(radians)
    x = np.arange(width, dtype=np.float32)
    y = np.arange(height, dtype=np.float32)
    projection = y[:, None] * direction_y + x[None, :] * direction_x
    bounds_projection = np.array(
        [
            top * direction_y + left * direction_x,
            top * direction_y + (left + bounds_width) * direction_x,
            (top + bounds_height) * direction_y + left * direction_x,
            (top + bounds_height) * direction_y + (left + bounds_width) * direction_x,
        ],
        dtype=np.float32,
    )
    minimum, maximum = float(bounds_projection.min()), float(bounds_projection.max())
    ratio = (projection - minimum) / (maximum - minimum) if maximum > minimum else projection * 0
    positions = np.array([item[0] for item in typed_stops], dtype=np.float32)
    channels = [
        np.interp(ratio, positions, [item[1][channel] for item in typed_stops]).astype(np.uint8)
        for channel in range(4)
    ]
    return Image.fromarray(np.stack(channels, axis=-1), "RGBA")
