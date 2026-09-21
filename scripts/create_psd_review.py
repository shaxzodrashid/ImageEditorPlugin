"""Create a self-contained, synthetic PSD review pack for a Photoshop reviewer."""

from __future__ import annotations

import argparse
import io
import json
import shutil
import zipfile
from pathlib import Path
from typing import Any

import numpy as np
from PIL import Image
from psd_tools import PSDImage

from image_editor_plugin.engine import ImageMagickEngine
from image_editor_plugin.files import sha256_file
from image_editor_plugin.models import (
    AspectPolicy,
    ImageFormat,
    ResizeFilter,
    RichTextLayerOptions,
    TransformTarget,
    VectorLayerOptions,
)
from image_editor_plugin.project import ProjectService
from image_editor_plugin.psd_export import PsdExporter
from image_editor_plugin.security import WorkspaceRegistry


def rectangle(x: float, y: float, w: float, h: float) -> dict[str, Any]:
    return {
        "knots": [
            {"anchor": {"x": a, "y": b}}
            for a, b in [(x, y), (x + w, y), (x + w, y + h), (x, y + h)]
        ]
    }


def ellipse(cx: float, cy: float, rx: float, ry: float) -> dict[str, Any]:
    k = 0.5522847498307936
    points = [
        ((cx + rx, cy), (cx + rx, cy - ry * k), (cx + rx, cy + ry * k)),
        ((cx, cy + ry), (cx + rx * k, cy + ry), (cx - rx * k, cy + ry)),
        ((cx - rx, cy), (cx - rx, cy + ry * k), (cx - rx, cy - ry * k)),
        ((cx, cy - ry), (cx - rx * k, cy - ry), (cx + rx * k, cy - ry)),
    ]
    return {
        "knots": [
            {
                "anchor": {"x": a[0], "y": a[1]},
                "preceding": {"x": p[0], "y": p[1]},
                "leaving": {"x": q[0], "y": q[1]},
            }
            for a, p, q in points
        ]
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path, help="An empty destination directory")
    root = parser.parse_args().output.resolve()
    root.mkdir(parents=True, exist_ok=True)
    if any(root.iterdir()):
        raise ValueError("Choose an empty review directory; existing files will not be replaced.")
    registry = WorkspaceRegistry()
    workspace, _ = registry.register(str(root))
    service = ProjectService(registry, ImageMagickEngine(), psd_exporter=PsdExporter("portable"))
    project = "Review.image-work"
    manifest = service.create(workspace, project, "Editable layer review", 1600, 1200, "#F3F6FA")
    critical: list[str] = []

    def text(name: str, x: int, y: int, options: dict[str, Any], check: bool = False) -> str:
        nonlocal manifest
        manifest, _, layer, _ = service.create_text_layer(
            workspace,
            project,
            name,
            RichTextLayerOptions.model_validate(options),
            x,
            y,
            1,
            manifest.revision,
        )
        if check:
            critical.append(layer.id)
        return layer.id

    def label(value: str, x: int, y: int, size: int = 18, bold: bool = False) -> None:
        text(
            "Label - " + value[:90],
            x,
            y,
            {
                "padding": 0,
                "runs": [
                    {
                        "text": value,
                        "style": {
                            "font_size": size,
                            "color": "#526077" if size < 30 else "#15233A",
                            "bold": bold,
                        },
                    }
                ],
            },
        )

    def vector(name: str, x: int, y: int, options: dict[str, Any], check: bool = False) -> str:
        nonlocal manifest
        manifest, _, layer, _ = service.create_vector_layer(
            workspace,
            project,
            name,
            VectorLayerOptions.model_validate(options),
            x,
            y,
            1,
            manifest.revision,
        )
        if check:
            critical.append(layer.id)
        return layer.id

    def resize(layer: str, width: int, height: int) -> None:
        nonlocal manifest
        manifest, _, _ = service.resize(
            workspace,
            project,
            TransformTarget.LAYER,
            layer,
            width,
            height,
            ResizeFilter.LANCZOS,
            AspectPolicy.EXACT,
            None,
            manifest.revision,
        )

    label("Editable PSD / layer review", 100, 78, 44, True)
    label("Six checks. Real editable sources. Please return an edited PSD and PNG.", 100, 146, 21)
    headings = [
        "01  RICH TEXT",
        "02  GRADIENT TEXT",
        "03  CROPPED IMAGE",
        "04  VECTOR PATH",
        "05  UNEVEN VECTOR SCALE",
        "06  MULTICOLOR ICONS",
    ]
    panels = [
        (100, 210, 650, 260),
        (850, 210, 650, 260),
        (100, 505, 650, 260),
        (850, 505, 650, 260),
        (100, 800, 650, 285),
        (850, 800, 650, 285),
    ]
    for index, (x, y, w, h) in enumerate(panels):
        vector(
            f"Panel {index + 1}",
            x,
            y,
            {
                "width": w,
                "height": h,
                "paths": [rectangle(1, 1, w - 2, h - 2)],
                "fill": "#FFFFFF",
                "stroke": {"color": "#DCE3ED", "width": 1},
            },
        )
        label(headings[index], x + 28, y + 22, 15, True)
    text(
        "CHECK 01 - Rich editable text",
        130,
        280,
        {
            "padding": 2,
            "line_spacing": 1.15,
            "max_width": 560,
            "runs": [
                {"text": "Editable ", "style": {"font_size": 44, "color": "#17253E", "bold": True}},
                {"text": "type\n", "style": {"font_size": 44, "color": "#2563EB", "italic": True}},
                {
                    "text": "Underline",
                    "style": {"font_size": 28, "color": "#17253E", "underline": True},
                },
                {"text": "  +  ", "style": {"font_size": 28, "color": "#738096"}},
                {
                    "text": "strike",
                    "style": {"font_size": 28, "color": "#D44A59", "strikethrough": True},
                },
            ],
        },
        True,
    )
    label("Edit the text; check fonts and decorations.", 130, 422)
    text(
        "CHECK 02 - Editable gradient spans",
        880,
        288,
        {
            "padding": 4,
            "runs": [
                {"text": "Color ", "style": {"font_size": 52, "color": "#183663", "bold": True}},
                {
                    "text": "flow",
                    "style": {
                        "font_size": 52,
                        "bold": True,
                        "underline": True,
                        "gradient": {
                            "stops": [
                                {"position": 0, "color": "#EF476FA0"},
                                {"position": 0.5, "color": "#9561E2"},
                                {"position": 1, "color": "#00B4E8"},
                            ]
                        },
                    },
                },
            ],
        },
        True,
    )
    label("Open the container; edit a Type span.", 880, 398)
    label("Gradient Overlay should remain editable.", 880, 428)

    yy, xx = np.indices((180, 580))
    rgba = np.stack(
        (
            40 + xx * 170 // 580,
            80 + yy * 140 // 180,
            110 + ((xx // 24 + yy // 24) % 2) * 65,
            160 + xx * 95 // 580,
        ),
        axis=-1,
    ).astype(np.uint8)
    Image.fromarray(rgba).save(root / "Raster-Source.png")
    manifest, image_asset, _, _ = service.import_asset(
        workspace, project, "Raster-Source.png", manifest.revision
    )
    manifest, image_layer, _ = service.add_layer(
        workspace,
        project,
        image_asset.id,
        "CHECK 03 - Cropped RGBA image",
        130,
        572,
        1,
        manifest.revision,
    )
    manifest, _, _ = service.crop(
        workspace,
        project,
        TransformTarget.LAYER,
        image_layer.id,
        40,
        24,
        500,
        128,
        manifest.revision,
    )
    critical.append(image_layer.id)
    label("500 x 128 px crop, with original transparency.", 130, 716)
    vector(
        "CHECK 04 - Editable vector fill and stroke",
        885,
        567,
        {
            "width": 270,
            "height": 150,
            "paths": [ellipse(135, 75, 112, 54)],
            "fill": None,
            "gradient": {
                "angle_degrees": 30,
                "stops": [{"position": 0, "color": "#DBEAFE"}, {"position": 1, "color": "#93C5FD"}],
            },
            "stroke": {"color": "#2563EB", "width": 5, "dash": [12, 6], "cap": "round"},
        },
        True,
    )
    label("Native path", 1190, 586, 23, True)
    label("Gradient fill", 1190, 626)
    label("5 px dashed stroke", 1190, 658)
    label("Change the path or its stroke color.", 880, 716)
    stretched = vector(
        "CHECK 05 - Uneven scale, editable source",
        135,
        875,
        {
            "width": 130,
            "height": 95,
            "paths": [ellipse(65, 47.5, 50, 32)],
            "fill": "#EEE8FF",
            "stroke": {"color": "#8558D7", "width": 5},
        },
        True,
    )
    resize(stretched, 360, 125)
    label("Open source: stroke remains 5 px.", 130, 1030)
    camera = {
        "width": 140,
        "height": 105,
        "kind": "icon",
        "icon_name": "camera",
        "parts": [
            {"name": "Body", "paths": [rectangle(10, 25, 120, 65)], "fill": "#2563EB"},
            {"name": "Viewfinder", "paths": [rectangle(30, 12, 42, 18)], "fill": "#60A5FA"},
            {"name": "Lens rim", "paths": [ellipse(70, 58, 26, 26)], "fill": "#FFFFFF"},
            {"name": "Lens glass", "paths": [ellipse(70, 58, 18, 18)], "fill": "#163F91"},
            {"name": "Status light", "paths": [ellipse(110, 39, 5, 5)], "fill": "#FB7185"},
        ],
    }
    for suffix, x in [("A", 900), ("B", 1190)]:
        icon = vector(f"CHECK 06{suffix} - Independent camera icon", x, 860, camera, True)
        resize(icon, 196, 147)
        label(suffix, x + 85, 1005, 18, True)
    label("Edit A's source. B should stay unchanged.", 880, 1041)
    label("1600 x 1200 / RGB 8-bit / safe-zone guides included", 100, 1113, 15)
    hidden = text(
        "OPTIONAL - Hidden editable text",
        135,
        410,
        {
            "runs": [
                {
                    "text": "Hidden layer is editable",
                    "style": {"font_size": 22, "color": "#008C68"},
                }
            ]
        },
    )
    # Fixture authoring includes an intentionally hidden canonical layer.
    next(layer for layer in manifest.layers if layer.id == hidden).visible = False
    manifest.operations.append(
        service._operation("review_visibility", [hidden], [], [], {"visible": False})
    )
    service._commit(root / project, manifest)
    if not service.validate(workspace, project)["valid"]:
        raise ValueError("Review project validation failed")
    manifest, _, _, safe_zone = service.check_safe_zone(
        workspace, project, 1600, critical_layer_ids=critical
    )
    safe_preview = next((root / project / "previews").glob("safe-zone-*.png"))
    shutil.copyfile(safe_preview, root / "Safe-Zone-Reference.png")
    manifest, png = service.export(
        workspace, project, "Reference.png", ImageFormat.PNG, manifest.revision, False
    )
    manifest, psd = service.export(
        workspace, project, "Editable-Layer-Review.psd", ImageFormat.PSD, manifest.revision, False
    )
    fonts = sorted(
        {
            font.postscript_name
            for asset in manifest.assets
            if asset.text_content
            for font in asset.text_content.fonts
        }
    )
    document = PSDImage.open(root / psd.path)
    checks = []
    for layer in document:
        if not layer.name.startswith("CHECK"):
            continue
        item: dict[str, Any] = {"name": layer.name, "kind": layer.kind}
        if layer.kind == "smartobject":
            inner = PSDImage.open(io.BytesIO(layer.smart_object.data))
            item["editable_contents"] = [
                {"name": child.name, "kind": child.kind} for child in inner
            ]
        checks.append(item)
    checklist = (
        """EDITABLE PSD REVIEW

Open Editable-Layer-Review.psd and compare it with Reference.png.
Safe-Zone-Reference.png shows where the nonprinting guides should be.
Use sRGB for the RGB document comparison. Please note your Photoshop version.

Find the layers whose names begin with CHECK:
[ ] 01: Edit the text. Confirm bold, italic, underline and strike remain text settings.
[ ] 02: Open the container, edit 'flow' to 'hue', and adjust its Gradient Overlay.
         Save the inner document. The result should still be editable gradient text.
         Spans do not reflow together. Longer text can require layout/canvas edits.
[ ] 03: Move the cropped image. Its 500 x 128 crop and transparency should remain intact.
[ ] 04: Edit the vector path or change the stroke color; do not rasterize it.
[ ] 05: Open the source. Confirm the stroke is 5 px; change it to 8 px and save.
         The outer shape should stay stretched while its source remains a native vector.
[ ] 06: Open icon A, edit the Lens glass fill, and save. Icon B must stay unchanged.
[ ] Optional: Toggle the hidden editable-text layer on and off.
[ ] Guides: View / Show / Guides should show x=96,1504 and y=57,1138.

Please return:
- A copy saved as Edited-Review.psd, with layers preserved.
- An exported Edited-Review.png.
- Photoshop version and any font substitution, repair, missing-layer or unexpected-layout warnings.

Original fonts: """
        + ", ".join(fonts)
        + "\n"
    )
    (root / "Review-Checklist.txt").write_text(checklist, encoding="utf-8")
    info = {
        "canvas": [1600, 1200],
        "fonts": fonts,
        "checks": checks,
        "safe_zone": safe_zone,
        "psd_sha256": psd.sha256,
        "png_sha256": png.sha256,
    }
    (root / "Review-Info.json").write_text(json.dumps(info, indent=2) + "\n", encoding="utf-8")
    pack = root / "PSD-Review-Pack.zip"
    with zipfile.ZipFile(pack, "w", zipfile.ZIP_DEFLATED) as archive:
        for name in [
            psd.path,
            png.path,
            "Safe-Zone-Reference.png",
            "Review-Checklist.txt",
            "Review-Info.json",
        ]:
            archive.write(root / name, name)
    print(
        json.dumps(
            {
                "psd": str(root / psd.path),
                "reference": str(root / png.path),
                "pack": str(pack),
                "pack_sha256": sha256_file(pack),
                "checks": checks,
            },
            indent=2,
        )
    )


if __name__ == "__main__":
    main()
