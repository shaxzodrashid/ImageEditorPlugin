"""Validate provider SVGs and separate artwork from live text without loading remote resources."""

from __future__ import annotations

import math
import re
from collections.abc import Iterator
from dataclasses import dataclass
from io import BytesIO
from typing import cast
from xml.etree import ElementTree as ET

from defusedxml import ElementTree as safe_xml  # type: ignore[import-untyped]
from defusedxml.common import DefusedXmlException  # type: ignore[import-untyped]
from fontTools.misc.transform import Transform  # type: ignore[import-untyped]
from PIL import Image, ImageColor
from resvg_py import svg_to_bytes

from .constants import MAX_DECODED_PIXELS, MAX_DIMENSION, MAX_LAYERS
from .errors import EditorError, resource_limit
from .models import (
    Canvas,
    FontSearchOptions,
    FontSource,
    RichTextLayerOptions,
    RichTextRun,
    RichTextStyle,
    TextFontFamily,
)
from .providers.utils import decode_base64_image
from .text_renderer import RichTextRenderer

_SVG = "http://www.w3.org/2000/svg"
_XLINK = "{http://www.w3.org/1999/xlink}href"
_LABEL = "{http://www.inkscape.org/namespaces/inkscape}label"
_NONPAINT = {
    "title",
    "desc",
    "defs",
    "style",
    "linearGradient",
    "radialGradient",
    "clipPath",
    "mask",
    "filter",
}
_TAGS = _NONPAINT | {
    "svg",
    "g",
    "image",
    "path",
    "rect",
    "circle",
    "ellipse",
    "line",
    "polygon",
    "polyline",
    "text",
    "tspan",
    "stop",
    "feGaussianBlur",
    "feDropShadow",
    "feColorMatrix",
    "feOffset",
    "feFlood",
    "feBlend",
    "feComposite",
    "feMerge",
    "feMergeNode",
}
_URL = re.compile(r"url\(\s*['\"]?#[\w.:-]+['\"]?\s*\)", re.I)
_NUMBER = re.compile(r"[-+]?(?:\d+\.?\d*|\.\d+)(?:[eE][-+]?\d+)?")
_FONT_OPTIONS = FontSearchOptions(source=FontSource.LOCAL)


def _reject(message: str) -> EditorError:
    return EditorError("PROVIDER_REJECTED", f"Layered SVG: {message}")


def _check_embedded_image(value: str) -> int:
    header, _, data = value.partition(",")
    formats = {
        "data:image/png;base64": "PNG",
        "data:image/jpeg;base64": "JPEG",
        "data:image/webp;base64": "WEBP",
    }
    if header.lower() not in formats:
        raise _reject("only embedded PNG, JPEG and WebP plates are allowed.")
    raw = decode_base64_image("".join(data.split()), "Google SVG")
    try:
        with Image.open(BytesIO(raw), formats=[formats[header.lower()]]) as plate:
            if max(plate.size) > MAX_DIMENSION or getattr(plate, "is_animated", False):
                raise _reject("invalid embedded image dimensions or animation.")
            plate.verify()
            return plate.width * plate.height
    except (OSError, SyntaxError, Image.DecompressionBombError) as exc:
        raise _reject("invalid embedded raster.") from exc


def _check_css(value: str) -> None:
    # CSS escapes, imports and comments can hide external references.
    if any(token in value for token in ("@", "\\", "/*")) or re.search(
        r"url\s*\(|expression\s*\(|image-set\s*\(|://", _URL.sub("", value), re.I
    ):
        raise _reject("external resources and active styles are disabled.")


def parse_svg(data: bytes) -> ET.Element:
    """Re-serialize only a bounded, passive SVG tree. Never render the raw response."""
    try:
        root: ET.Element = safe_xml.fromstring(data, forbid_dtd=True)
    except (ET.ParseError, DefusedXmlException, LookupError, ValueError) as exc:
        raise _reject("unsafe or malformed XML.") from exc
    if root.tag not in {"svg", f"{{{_SVG}}}svg"}:
        raise _reject("expected an SVG root.")
    pending = [(root, 0)]
    pixels = 0
    count = 0
    while pending:
        node, depth = pending.pop()
        count += 1
        if depth > 32 or count > 4096:
            raise resource_limit("SVG exceeds the element or nesting limit.")
        node.tag = node.tag.removeprefix(f"{{{_SVG}}}")
        if node.tag not in _TAGS or (node is not root and node.tag == "svg"):
            raise _reject("unsupported or active SVG element.")
        if node.tag == "style":
            if len(node.text or "") > 16_384:
                raise resource_limit("SVG stylesheet is too large.")
            _check_css(node.text or "")
            if len(node):
                raise _reject("invalid stylesheet.")
        for key, value in list(node.attrib.items()):
            if key == _XLINK:
                if "href" in node.attrib and node.attrib["href"] != value:
                    raise _reject("conflicting image references.")
                del node.attrib[key]
                node.set("href", value)
                key = "href"
            if key == "href":
                if node.tag == "image":
                    pixels += _check_embedded_image(value)
                elif node.tag not in {"linearGradient", "radialGradient"} or not re.fullmatch(
                    r"#[\w.:-]+", value
                ):
                    raise _reject("external links are disabled.")
            else:
                if (
                    key.lower().startswith("on")
                    or key.lower() in {"src", "base"}
                    or (
                        key.startswith("{")
                        and key
                        not in {
                            _LABEL,
                            _LABEL.replace("label", "groupmode"),
                            "{http://www.w3.org/XML/1998/namespace}space",
                        }
                    )
                ):
                    raise _reject("unsupported attribute or event handler.")
                if len(value) > (2_000_000 if key in {"d", "points"} else 16_384):
                    raise resource_limit("SVG attribute is too large.")
                _check_css(value)
        if pixels > MAX_DECODED_PIXELS:
            raise resource_limit("SVG embedded images exceed the decoded pixel limit.")
        pending.extend((child, depth + 1) for child in node)
    root.set("xmlns", _SVG)
    return root


@dataclass(frozen=True)
class SVGPart:
    name: str
    x: float
    y: float
    pixels: Image.Image | None = None
    text: RichTextLayerOptions | None = None
    anchor: float = 0.0
    angle: float = 0.0
    vertical_align: str = "alphabetic"

    def origin(
        self, width: int, height: int, baseline: int, size: tuple[int, int]
    ) -> tuple[int, int]:
        if not self.text:
            return round(self.x), round(self.y)
        dx = (0.5 - self.anchor) * (width - 2 * self.text.padding)
        if self.vertical_align in {"middle", "central"}:
            dy = 0.0
        elif self.vertical_align in {"hanging", "text-before-edge", "text-top"}:
            dy = height / 2 - self.text.padding
        else:
            dy = height / 2 - baseline
        angle = math.radians(self.angle)
        return (
            round(self.x + dx * math.cos(angle) - dy * math.sin(angle) - size[0] / 2),
            round(self.y + dx * math.sin(angle) + dy * math.cos(angle) - size[1] / 2),
        )


def _number(value: str, reference: float = 1.0) -> float:
    token = value.strip().split()[0].split(",")[0] if value.strip() else "0"
    if token.endswith("%"):
        result = float(token[:-1]) * reference / 100
    elif token.endswith("em"):
        result = float(token[:-2]) * reference
    else:
        result = float(token.removesuffix("px"))
    if not math.isfinite(result) or abs(result) > 1e7:
        raise _reject("invalid length.")
    return result


def _transform(parent: Transform, value: str) -> Transform:
    for name, args in re.findall(r"(\w+)\s*\(([^)]*)\)", value):
        values = [_number(v) for v in _NUMBER.findall(args)]
        if name == "translate" and len(values) in {1, 2}:
            parent = parent.translate(*values)
        elif name == "scale" and len(values) in {1, 2}:
            parent = parent.scale(*values)
        elif name == "matrix" and len(values) == 6:
            parent = parent.transform(values)
        elif name == "rotate" and len(values) in {1, 3}:
            x, y = values[1:] or (0, 0)
            parent = parent.translate(x, y).rotate(math.radians(values[0])).translate(-x, -y)
        else:
            raise _reject("unsupported text transform.")
    return parent


def _declarations(style: str) -> dict[str, str]:
    return {
        k.strip(): v.strip()
        for rule in style.split(";")
        for k, sep, v in [rule.partition(":")]
        if sep
    }


def _styles(root: ET.Element) -> dict[str, dict[str, str]]:
    rules: dict[str, dict[str, str]] = {}
    for sheet in root.iter("style"):
        for selectors, body in re.findall(r"([^{}]+)\{([^{}]*)\}", sheet.text or ""):
            for selector in selectors.split(","):
                rules.setdefault(selector.strip(), {}).update(_declarations(body))
    return rules


def _style(
    node: ET.Element, inherited: dict[str, str], rules: dict[str, dict[str, str]]
) -> dict[str, str]:
    local = dict(node.attrib)
    local.update(rules.get(node.tag, {}))
    for name in node.get("class", "").split():
        local.update(rules.get("." + name, {}))
    local.update(rules.get("#" + node.get("id", ""), {}))
    local.update(_declarations(node.get("style", "")))
    local["opacity"] = str(
        _number(inherited.get("opacity", "1")) * _number(local.get("opacity", "1"))
    )
    if "font-size" in local:
        local["font-size"] = str(
            _number(local["font-size"], _number(inherited.get("font-size", "16")))
        )
    return inherited | local


def _run(
    text: str, attrs: dict[str, str], scale: float, renderer: RichTextRenderer, warnings: list[str]
) -> RichTextRun:
    family = attrs.get("font-family", "sans-serif").split(",")[0].strip(" '\"")
    generic = {
        "monospace": TextFontFamily.MONO,
        "serif": TextFontFamily.SERIF,
        "sans-serif": TextFontFamily.SANS,
    }
    font_id = None
    if family and family.lower() not in generic:
        matches = renderer.fonts.search(family, _FONT_OPTIONS)
        font_id = next(
            (item["font_id"] for item in matches if item["family"].casefold() == family.casefold()),
            None,
        )
        if not font_id:
            warnings.append(f"Font {family[:80]} unavailable locally. Using a portable font.")
    fill = attrs.get("fill", "black")
    if fill == "currentColor":
        fill = attrs.get("color", "black")
    try:
        r, g, b, a = cast(tuple[int, int, int, int], ImageColor.getcolor(fill, "RGBA"))
    except ValueError:
        warnings.append("Complex SVG text fill preserved in the SVG. Project text uses black.")
        r, g, b, a = 0, 0, 0, 255
    alpha = _number(attrs.get("opacity", "1")) * _number(attrs.get("fill-opacity", "1"))
    weight = attrs.get("font-weight", "normal")
    size = round(_number(attrs.get("font-size", "16")) * scale)
    if not 4 <= size <= 512:
        warnings.append("Project font sizes were limited to 4–512 pixels.")
    return RichTextRun(
        text=text,
        style=RichTextStyle(
            font_family=generic.get(family.lower(), TextFontFamily.SANS),
            font_id=font_id,
            font_size=min(512, max(4, size)),
            color=f"#{r:02X}{g:02X}{b:02X}{round(a * min(1, max(0, alpha))):02X}",
            bold=weight in {"bold", "bolder", "600", "700", "800", "900"},
            italic=attrs.get("font-style") in {"italic", "oblique"},
            underline="underline" in attrs.get("text-decoration", ""),
            strikethrough="line-through" in attrs.get("text-decoration", ""),
        ),
    )


def _text_parts(
    node: ET.Element,
    name: str,
    matrix: Transform,
    style: dict[str, str],
    rules: dict[str, dict[str, str]],
    view: tuple[float, float],
    renderer: RichTextRenderer,
    warnings: list[str],
) -> Iterator[SVGPart]:
    x = _number(node.get("x", "0"), view[0]) + _number(node.get("dx", "0"))
    y = _number(node.get("y", "0"), view[1]) + _number(node.get("dy", "0"))
    angle = math.degrees(math.atan2(matrix.xy, matrix.xx))
    scale = math.hypot(matrix.yx, matrix.yy)
    runs: list[RichTextRun] = []
    anchor = style.get("text-anchor", "start")

    def line() -> SVGPart:
        tx, ty = matrix.transformPoint((x, y))
        return SVGPart(
            name or "".join(r.text for r in runs)[:128],
            tx,
            ty,
            text=RichTextLayerOptions(runs=runs),
            anchor={"middle": 0.5, "end": 1.0}.get(anchor, 0.0),
            angle=angle,
            vertical_align=style.get("dominant-baseline", "alphabetic"),
        )

    if node.text and node.text.strip():
        runs.append(_run(node.text, style, scale, renderer, warnings))
    for span in node:
        if span.tag != "tspan":
            continue
        attrs = _style(span, style, rules)
        if any(k in span.attrib for k in ("x", "y", "dy")):
            if runs:
                yield line()
                runs = []
            anchor = attrs.get("text-anchor", "start")
            x = _number(span.get("x", str(x)), view[0]) + _number(span.get("dx", "0"))
            y = _number(span.get("y", str(y)), view[1]) + _number(
                span.get("dy", "0"), _number(attrs.get("font-size", "16"))
            )
        content = "".join(span.itertext())
        if content.strip():
            runs.append(_run(content, attrs, scale, renderer, warnings))
        if span.tail and span.tail.strip():
            runs.append(_run(span.tail, style, scale, renderer, warnings))
    if runs:
        yield line()


def _name(node: ET.Element) -> str:
    return (
        node.get(_LABEL)
        or node.get("data-layer-name")
        or node.get("data-name")
        or node.get("aria-label")
        or node.findtext("title")
        or node.get("id")
        or ""
    ).strip()[:128]


def _artwork(
    root: ET.Element,
    parents: tuple[ET.Element, ...],
    node: ET.Element,
    canvas: Canvas,
    viewbox: str,
) -> SVGPart | None:
    # Only this subtree is visible. In particular, never render the composite behind live text.
    frame = ET.Element("svg", root.attrib)
    frame.attrib.update(
        width=str(canvas.width),
        height=str(canvas.height),
        viewBox=viewbox,
        preserveAspectRatio="xMidYMid meet",
    )
    frame.extend(child for child in root if child.tag in _NONPAINT)
    group = frame
    for parent in parents:
        group = ET.SubElement(group, "g", parent.attrib)
        group.extend(child for child in parent if child.tag in _NONPAINT)
    group.append(node)
    png = svg_to_bytes(
        svg_string=ET.tostring(frame, encoding="unicode"),
        skip_system_fonts=True,
        width=canvas.width,
        height=canvas.height,
        max_depth=64,
    )
    with Image.open(BytesIO(png)) as rendered:
        bounds = rendered.getbbox()
        if bounds is None:
            return None
        return SVGPart(_name(node) or "Artwork", bounds[0], bounds[1], pixels=rendered.crop(bounds))


def project_parts(
    root: ET.Element, canvas: Canvas, renderer: RichTextRenderer, warnings: list[str]
) -> Iterator[SVGPart]:
    """Map both graphics and text from the SVG viewBox into the same project coordinates."""
    try:
        if "viewBox" in root.attrib:
            left, top, width, height = [
                _number(v) for v in re.split(r"[\s,]+", root.attrib["viewBox"].strip())
            ]
        else:
            left = top = 0.0
            width = _number(root.get("width", str(canvas.width)), canvas.width)
            height = _number(root.get("height", str(canvas.height)), canvas.height)
        if min(width, height) < 0.001:
            raise _reject("empty viewBox.")
        viewbox = f"{left} {top} {width} {height}"
        scale = min(canvas.width / width, canvas.height / height)
        base = Transform().translate(
            (canvas.width - width * scale) / 2, (canvas.height - height * scale) / 2
        )
        base = base.scale(scale).translate(-left, -top)
        rules = _styles(root)
        rendered_pixels = 0

        def visit(
            node: ET.Element,
            parents: tuple[ET.Element, ...],
            matrix: Transform,
            inherited: dict[str, str],
        ) -> Iterator[SVGPart]:
            nonlocal rendered_pixels
            if node.tag in _NONPAINT:
                return
            style = _style(node, inherited, rules)
            if style.get("display") == "none" or style.get("visibility") == "hidden":
                return
            if node.tag == "text":
                yield from _text_parts(
                    node,
                    _name(node) or (_name(parents[-1]) if parents else ""),
                    _transform(matrix, node.get("transform", "")),
                    style,
                    rules,
                    (width, height),
                    renderer,
                    warnings,
                )
            elif node is root or (
                node.tag == "g" and (node.find(".//text") is not None or node.find("g") is not None)
            ):
                matrix = _transform(matrix, node.get("transform", ""))
                chain = (*parents, node) if node is not root else parents
                for child in node:
                    yield from visit(child, chain, matrix, style)
            else:
                rendered_pixels += canvas.width * canvas.height
                if rendered_pixels > MAX_DECODED_PIXELS * 4:
                    raise resource_limit("Too many SVG plates for this canvas size.")
                part = _artwork(root, parents, node, canvas, viewbox)
                if part:
                    yield part

        for index, part in enumerate(visit(root, (), base, {})):
            if index >= MAX_LAYERS:
                raise resource_limit("SVG exceeds the project layer limit.")
            yield part
    except (ValueError, OSError, OverflowError) as exc:
        raise _reject(
            "unable to import SVG geometry or text. Save with add_as_layers=false."
        ) from exc
