"""Portable inspection artifacts for a single editable PSD export."""

from __future__ import annotations

import base64
import gzip
import hashlib
import json
import math
import os
import re
from pathlib import Path
from tempfile import NamedTemporaryFile, TemporaryDirectory
from typing import Literal

import numpy as np
from PIL import Image, ImageColor
from pydantic import BaseModel, Field

from .files import sha256_file
from .models import ProjectManifest
from .psd_export import PsdLayerSource

MAX_PREVIEW_EDGE = 1536
ALPHA_THRESHOLD: Literal[16] = 16
SHA256 = r"^[a-f0-9]{64}$"
ASSETS = {"manifest": "manifest.json", "preview": "preview.png", "pick-map": "pick-map.u16.gz"}


class InspectionAsset(BaseModel):
    sha256: str = Field(pattern=SHA256)


class InspectionPickMap(InspectionAsset):
    encoding: Literal["gzip-u16le-row-major"] = "gzip-u16le-row-major"
    decoded_sha256: str = Field(pattern=SHA256)


class InspectionLayer(BaseModel):
    id: str = Field(pattern=r"^lyr_[0-9a-f-]{36}$")
    ordinal: int = Field(ge=1, le=256)
    name: str = Field(min_length=1, max_length=128)
    bounds: tuple[int, int, int, int]


class LayerInspectionManifest(BaseModel):
    schema_version: Literal[1] = 1
    document_id: str = Field(pattern=r"^prj_[0-9a-f-]{36}$")
    source_revision: int = Field(ge=0)
    export_id: str = Field(pattern=r"^exp_[0-9a-f-]{36}$")
    psd_sha256: str = Field(pattern=SHA256)
    width: int = Field(ge=1, le=MAX_PREVIEW_EDGE)
    height: int = Field(ge=1, le=MAX_PREVIEW_EDGE)
    alpha_threshold: Literal[16] = ALPHA_THRESHOLD
    preview: InspectionAsset
    pick_map: InspectionPickMap
    layers: list[InspectionLayer] = Field(max_length=256)


def inspection_directory(output: Path) -> Path:
    return output.with_name(f"{output.name}.layers")


def build_inspection(
    bundle: Path,
    manifest: ProjectManifest,
    sources: list[PsdLayerSource],
    export_id: str,
    psd_sha256: str,
    *,
    merged_preview: Path | None = None,
) -> str:
    """Install a content-addressed revision. Publish its pointer after the PSD commits."""
    canvas = manifest.canvas
    scale = min(1.0, MAX_PREVIEW_EDGE / max(canvas.width, canvas.height))
    width = max(1, round(canvas.width * scale))
    height = max(1, round(canvas.height * scale))
    background = (
        (0, 0, 0, 0)
        if canvas.background == "transparent"
        else ImageColor.getcolor(canvas.background, "RGBA")
    )
    preview = Image.new("RGBA", (width, height), background)
    pick_map = np.zeros((height, width), dtype="<u2")
    layers: list[InspectionLayer] = []
    for layer, source in zip(manifest.layers, sources, strict=True):
        if not source.visible or source.opacity <= 0:
            continue
        sampled = _sample_layer(source, (canvas.width, canvas.height), (width, height))
        if sampled is None:
            continue
        pixels, left, top = sampled
        preview.alpha_composite(pixels, (left, top))
        alpha = pixels.getchannel("A")
        coverage = alpha.point([255 if value > ALPHA_THRESHOLD else 0 for value in range(256)])
        bounds = coverage.getbbox()
        if bounds is None:
            continue
        ordinal = len(layers) + 1
        x1, y1, x2, y2 = bounds
        layers.append(
            InspectionLayer(
                id=layer.id,
                ordinal=ordinal,
                name=layer.name,
                bounds=(left + x1, top + y1, x2 - x1, y2 - y1),
            )
        )
        target = pick_map[top : top + pixels.height, left : left + pixels.width]
        target[np.asarray(coverage) != 0] = ordinal

    used = np.bincount(pick_map.reshape(-1), minlength=len(layers) + 1) > 0
    if not np.all(used[1:]):
        remap = np.zeros(len(layers) + 1, dtype="<u2")
        visible: list[InspectionLayer] = []
        for item in layers:
            if used[item.ordinal]:
                visible.append(item.model_copy(update={"ordinal": len(visible) + 1}))
                remap[item.ordinal] = len(visible)
        pick_map = remap[pick_map]
        layers = visible

    with TemporaryDirectory(prefix=".stage-", dir=bundle) as temporary:
        stage = Path(temporary)
        preview_path = stage / "preview.png"
        if merged_preview is not None:
            with Image.open(merged_preview) as merged:
                preview = merged.convert("RGBA").resize((width, height), Image.Resampling.LANCZOS)
        preview.save(preview_path)
        raw = pick_map.tobytes(order="C")
        compressed = gzip.compress(raw, compresslevel=3, mtime=0)
        (stage / "pick-map.u16.gz").write_bytes(compressed)
        metadata = LayerInspectionManifest(
            document_id=manifest.project_id,
            source_revision=manifest.revision,
            export_id=export_id,
            psd_sha256=psd_sha256,
            width=width,
            height=height,
            preview=InspectionAsset(sha256=sha256_file(preview_path)),
            pick_map=InspectionPickMap(
                sha256=hashlib.sha256(compressed).hexdigest(),
                decoded_sha256=hashlib.sha256(raw).hexdigest(),
            ),
            layers=layers,
        )
        encoded = (metadata.model_dump_json() + "\n").encode("utf-8")
        (stage / "manifest.json").write_bytes(encoded)
        revision = hashlib.sha256(encoded).hexdigest()
        # TemporaryDirectory creates mode 0700. The host's authorized Files reader
        # may be a different UID in a managed workspace.
        stage.chmod(0o755)
        os.rename(stage, bundle / revision)
    return revision


def publish_inspection(bundle: Path, revision: str) -> None:
    with NamedTemporaryFile(dir=bundle, prefix=".current-", delete=False) as handle:
        temporary = Path(handle.name)
        handle.write((json.dumps({"revision_id": revision}) + "\n").encode("ascii"))
    try:
        temporary.chmod(0o644)
        os.replace(temporary, bundle / "current.json")
    finally:
        temporary.unlink(missing_ok=True)


def inspection_uris(workspace_id: str, file_path: str, revision: str) -> dict[str, str]:
    token = base64.urlsafe_b64encode(file_path.encode("utf-8")).decode("ascii").rstrip("=")
    prefix = f"image-editor://layer-inspection/{workspace_id}/{token}/{revision}"
    return {asset: f"{prefix}/{asset}" for asset in ASSETS}


def read_inspection_asset(psd: Path, revision: str, asset: str) -> bytes:
    if not re.fullmatch(SHA256, revision) or asset not in ASSETS:
        raise ValueError("Invalid layer inspection asset")
    bundle = inspection_directory(psd)
    directory = bundle / revision
    if bundle.is_symlink() or directory.is_symlink():
        raise ValueError("Layer inspection directories must be real directories")
    manifest_bytes = _read_asset(directory / ASSETS["manifest"], 512 * 1024, revision)
    if asset == "manifest":
        return manifest_bytes
    manifest = LayerInspectionManifest.model_validate_json(manifest_bytes)
    checksum = manifest.preview.sha256 if asset == "preview" else manifest.pick_map.sha256
    return _read_asset(directory / ASSETS[asset], 12 * 1024**2, checksum)


def _read_asset(path: Path, limit: int, checksum: str) -> bytes:
    if path.is_symlink() or not path.is_file():
        raise ValueError("Layer inspection asset is unavailable")
    with path.open("rb") as handle:
        content = handle.read(limit + 1)
    if len(content) > limit or hashlib.sha256(content).hexdigest() != checksum:
        raise ValueError("Invalid layer inspection asset")
    return content


def _sample_layer(
    source: PsdLayerSource,
    canvas: tuple[int, int],
    preview: tuple[int, int],
) -> tuple[Image.Image, int, int] | None:
    scale_x, scale_y = preview[0] / canvas[0], preview[1] / canvas[1]
    with Image.open(source.source) as opened:
        left = max(0, math.floor(source.x * scale_x))
        top = max(0, math.floor(source.y * scale_y))
        right = min(preview[0], math.ceil((source.x + opened.width) * scale_x))
        bottom = min(preview[1], math.ceil((source.y + opened.height) * scale_y))
        if left >= right or top >= bottom:
            return None
        # Map every layer through the same canvas pixel grid. Crop past layer
        # edges with transparent padding, including fractional downscale edges.
        box = (
            left / scale_x - source.x,
            top / scale_y - source.y,
            right / scale_x - source.x,
            bottom / scale_y - source.y,
        )
        x0, y0 = math.floor(box[0]), math.floor(box[1])
        rgba = opened.convert("RGBA").crop((x0, y0, math.ceil(box[2]), math.ceil(box[3])))
        sampled = rgba.resize(
            (right - left, bottom - top),
            Image.Resampling.LANCZOS,
            box=(box[0] - x0, box[1] - y0, box[2] - x0, box[3] - y0),
        )
    if source.opacity != 1:
        sampled.putalpha(
            sampled.getchannel("A").point([round(value * source.opacity) for value in range(256)])
        )
    return sampled, left, top
