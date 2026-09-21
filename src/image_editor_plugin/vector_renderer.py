from __future__ import annotations

import math
from pathlib import Path

from .engine import ImageMagickEngine
from .models import VectorLayerOptions
from .text_renderer import _rgba


def vector_svg(options: VectorLayerOptions) -> str:
    """Generate SVG solely from bounded typed values; no external resources or arbitrary XML."""
    if options.parts:
        pieces = []
        for index, (_, part) in enumerate(options.painted_parts("Part")):
            if not options.parts[index].visible:
                continue
            svg = vector_svg(part)
            body = svg.partition(">")[2].removesuffix("</svg>")
            body = body.replace('id="fill"', f'id="fill{index}"').replace(
                "url(#fill)", f"url(#fill{index})"
            )
            pieces.append(f'<g opacity="{options.parts[index].opacity:.17g}">{body}</g>')
        return (
            '<svg xmlns="http://www.w3.org/2000/svg" '
            f'width="{options.width}" height="{options.height}" '
            f'viewBox="0 0 {options.width} {options.height}">{"".join(pieces)}</svg>'
        )
    commands = []
    for path in options.paths:
        first = path.knots[0].anchor
        commands.append(f"M {first.x:.17g} {first.y:.17g}")
        pairs = list(zip(path.knots, path.knots[1:], strict=False))
        if path.closed:
            pairs.append((path.knots[-1], path.knots[0]))
        for previous, current in pairs:
            start = previous.leaving or previous.anchor
            end = current.preceding or current.anchor
            point = current.anchor
            commands.append(
                f"C {start.x:.17g} {start.y:.17g} {end.x:.17g} {end.y:.17g} "
                f"{point.x:.17g} {point.y:.17g}"
            )
        if path.closed:
            commands.append("Z")
    definitions = ""
    fill, fill_opacity = "none", 1.0
    if options.fill is not None:
        red, green, blue, alpha = _rgba(options.fill)
        fill, fill_opacity = f"#{red:02x}{green:02x}{blue:02x}", alpha / 255
    elif options.gradient is not None:
        radians = math.radians(options.gradient.angle_degrees)
        dx, dy = math.cos(radians), math.sin(radians)
        length = abs(options.width * dx) + abs(options.height * dy)
        cx, cy = options.width / 2, options.height / 2
        stops = []
        for stop in options.gradient.stops:
            red, green, blue, alpha = _rgba(stop.color)
            stops.append(
                f'<stop offset="{stop.position:.17g}" stop-color="#{red:02x}{green:02x}{blue:02x}" '
                f'stop-opacity="{alpha / 255:.12g}"/>'
            )
        definitions = (
            '<defs><linearGradient id="fill" gradientUnits="userSpaceOnUse" '
            f'x1="{cx - dx * length / 2:.12g}" y1="{cy - dy * length / 2:.12g}" '
            f'x2="{cx + dx * length / 2:.12g}" y2="{cy + dy * length / 2:.12g}">'
            + "".join(stops)
            + "</linearGradient></defs>"
        )
        fill = "url(#fill)"
    stroke = 'stroke="none"'
    if options.stroke is not None:
        style = options.stroke
        red, green, blue, alpha = _rgba(style.color)
        dash = (
            ' stroke-dasharray="' + " ".join(f"{value:.17g}" for value in style.dash) + '"'
            if style.dash
            else ""
        )
        stroke = (
            f'stroke="#{red:02x}{green:02x}{blue:02x}" stroke-opacity="{alpha / 255:.12g}" '
            f'stroke-width="{style.width:.17g}" stroke-linecap="{style.cap}" '
            f'stroke-linejoin="{style.join}" stroke-miterlimit="{style.miter_limit:.17g}" '
            f'stroke-dashoffset="{style.dash_offset:.17g}"{dash}'
        )
    return (
        '<svg xmlns="http://www.w3.org/2000/svg" '
        f'width="{options.width}" height="{options.height}" '
        f'viewBox="0 0 {options.width} {options.height}">{definitions}'
        f'<path d="{" ".join(commands)}" fill="{fill}" fill-opacity="{fill_opacity:.12g}" '
        f'fill-rule="evenodd" {stroke}/></svg>'
    )


def render_vector(options: VectorLayerOptions, output: Path, engine: ImageMagickEngine) -> None:
    source = output.with_suffix(".svg")
    try:
        source.write_text(vector_svg(options), encoding="utf-8")
        engine.run(
            [
                "-background",
                "none",
                str(source),
                "-colorspace",
                "sRGB",
                "-alpha",
                "on",
                "-depth",
                "8",
                "-strip",
                f"PNG32:{output}",
            ]
        )
    finally:
        source.unlink(missing_ok=True)
