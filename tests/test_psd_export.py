from __future__ import annotations

from pathlib import Path
from typing import cast

import pytest
from PIL import Image
from psd_tools import PSDImage
from psd_tools.constants import Resource

from image_editor_plugin.errors import EditorError
from image_editor_plugin.models import ImageFormat, MetadataPolicy
from image_editor_plugin.project import ProjectService
from image_editor_plugin.psd_export import (
    PSD_NATIVE_BACKEND,
    PSD_PORTABLE_BACKEND,
    PsdExporter,
    PsdExportResult,
    PsdLayerSource,
)


class StubPsdExporter:
    def __init__(self) -> None:
        self.layers: list[PsdLayerSource] | None = None

    def export(
        self,
        output: Path,
        width: int,
        height: int,
        canvas_background: str,
        layers: list[PsdLayerSource],
        *,
        include_safe_zone_guides: bool = True,
        safe_zone_margin_pixels: int | None = None,
        merged_preview: Path | None = None,
    ) -> PsdExportResult:
        self.layers = layers
        output.write_bytes(b"PSD test export")
        return PsdExportResult(PSD_PORTABLE_BACKEND, "psd-tools-roundtrip")


class FailingPsdExporter:
    def export(
        self,
        output: Path,
        width: int,
        height: int,
        canvas_background: str,
        layers: list[PsdLayerSource],
        *,
        include_safe_zone_guides: bool = True,
        safe_zone_margin_pixels: int | None = None,
        merged_preview: Path | None = None,
    ) -> PsdExportResult:
        output.write_bytes(b"partial PSD")
        raise EditorError("EXPORT_FAILED", "portable test failure", False)


def test_forced_portable_export_round_trips_pixel_layer_structure_and_alpha(tmp_path: Path) -> None:
    back = tmp_path / "back.png"
    hidden = tmp_path / "hidden.png"
    Image.new("RGBA", (3, 4), (255, 0, 0, 160)).save(back)
    Image.new("RGBA", (5, 2), (0, 0, 255, 255)).save(hidden)

    output = tmp_path / "layered.psd"
    result = PsdExporter(preference="portable").export(
        output,
        width=20,
        height=10,
        canvas_background="#102030",
        layers=[
            PsdLayerSource(back, "Base artwork", 2, 3, 0.5, True),
            PsdLayerSource(hidden, "Hidden guide", -1, 6, 1.0, False),
        ],
    )

    document = PSDImage.open(output)
    assert result == PsdExportResult(
        PSD_PORTABLE_BACKEND,
        "psd-tools-roundtrip",
        guides=((32, 0), (608, 0), (32, 1), (288, 1)),
    )
    assert (document.size, document.depth, document.color_mode, document.channels) == (
        (20, 10),
        8,
        3,
        4,
    )
    assert [layer.name for layer in document] == [
        "Canvas Background",
        "Base artwork",
        "Hidden guide",
    ]
    assert [(layer.left, layer.top) for layer in document] == [(0, 0), (2, 3), (-1, 6)]
    assert [layer.opacity for layer in document] == [255, 127, 255]
    assert [layer.visible for layer in document] == [True, True, False]
    assert document[1].topil().convert("RGBA").getpixel((0, 0)) == (255, 0, 0, 160)


def test_native_probe_or_worker_crash_falls_back_to_portable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = tmp_path / "source.png"
    Image.new("RGBA", (2, 2), (1, 2, 3, 4)).save(source)
    exporter = PsdExporter(preference="native")
    calls: list[str] = []
    original = exporter._run_export_worker

    monkeypatch.setattr(exporter, "_native_probe_succeeds", lambda: True)

    def crash_native(module: str, payload: dict[str, object]) -> bool:
        calls.append(module)
        if module == "image_editor_plugin.native_psd_worker":
            return False  # Models a SIGILL/non-zero isolated child exit.
        return original(module, payload)

    monkeypatch.setattr(exporter, "_run_export_worker", crash_native)
    result = exporter.export(
        tmp_path / "fallback.psd",
        10,
        10,
        "transparent",
        [PsdLayerSource(source, "source", 0, 0, 1.0, True)],
    )

    assert calls == ["image_editor_plugin.native_psd_worker", "image_editor_plugin.psd_worker"]
    assert result == PsdExportResult(
        PSD_PORTABLE_BACKEND,
        "psd-tools-roundtrip",
        PSD_NATIVE_BACKEND,
        ((32, 0), (288, 0), (32, 1), (288, 1)),
    )


def test_native_probe_failure_uses_portable_without_starting_native_export(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = tmp_path / "source.png"
    Image.new("RGBA", (2, 2), (1, 2, 3, 4)).save(source)
    exporter = PsdExporter(preference="native")
    monkeypatch.setattr(exporter, "_native_probe_succeeds", lambda: False)
    result = exporter.export(
        tmp_path / "probe-fallback.psd",
        10,
        10,
        "transparent",
        [PsdLayerSource(source, "source", 0, 0, 1.0, True)],
    )

    assert result == PsdExportResult(
        PSD_PORTABLE_BACKEND,
        "psd-tools-roundtrip",
        PSD_NATIVE_BACKEND,
        ((32, 0), (288, 0), (32, 1), (288, 1)),
    )


def test_project_psd_export_records_portable_provenance_and_rejects_metadata_preservation(
    service: tuple[ProjectService, str],
) -> None:
    projects, workspace_id = service
    exporter = StubPsdExporter()
    projects.psd_exporter = cast(PsdExporter, exporter)
    projects.create(workspace_id, "deliver.image-work", "Deliver", 100, 50)

    manifest, record = projects.export(
        workspace_id,
        "deliver.image-work",
        "out/final.psd",
        ImageFormat.PSD,
        expected_revision=0,
        overwrite=False,
    )
    assert manifest.revision == 1
    assert record.path == "out/final.psd"
    assert record.parameters["layered"] is True
    assert record.parameters["backend"] == PSD_PORTABLE_BACKEND
    assert record.parameters["validation"] == "psd-tools-roundtrip"
    assert record.parameters["native_fallback_from"] is None
    assert exporter.layers == []

    with pytest.raises(EditorError, match="metadata_policy=strip"):
        projects.export(
            workspace_id,
            "deliver.image-work",
            "out/another.psd",
            ImageFormat.PSD,
            expected_revision=1,
            overwrite=False,
            metadata_policy=MetadataPolicy.PRESERVE_SAFE,
        )
    assert projects.inspect(workspace_id, "deliver.image-work").revision == 1


def test_psd_export_refuses_to_overwrite_existing_delivery(
    service: tuple[ProjectService, str], tmp_path: Path
) -> None:
    projects, workspace_id = service
    projects.create(workspace_id, "no-overwrite.image-work", "No overwrite", 20, 20)
    output = tmp_path / "existing.psd"
    output.write_bytes(b"known-good")

    with pytest.raises(EditorError, match="already exists"):
        projects.export(
            workspace_id,
            "no-overwrite.image-work",
            "existing.psd",
            ImageFormat.PSD,
            expected_revision=0,
            overwrite=False,
        )

    assert output.read_bytes() == b"known-good"
    assert projects.inspect(workspace_id, "no-overwrite.image-work").revision == 0


def test_psd_export_failure_is_atomic_and_does_not_overwrite_existing_delivery(
    service: tuple[ProjectService, str], tmp_path: Path
) -> None:
    projects, workspace_id = service
    projects.psd_exporter = cast(PsdExporter, FailingPsdExporter())
    projects.create(workspace_id, "atomic.image-work", "Atomic", 20, 20)
    output = tmp_path / "existing.psd"
    output.write_bytes(b"known-good")

    with pytest.raises(EditorError, match="portable test failure"):
        projects.export(
            workspace_id,
            "atomic.image-work",
            "existing.psd",
            ImageFormat.PSD,
            expected_revision=0,
            overwrite=True,
        )

    assert output.read_bytes() == b"known-good"
    assert projects.inspect(workspace_id, "atomic.image-work").revision == 0


@pytest.mark.parametrize(
    ("width", "height", "margin", "positions"),
    [
        (1080, 1350, None, [(65, 0), (1015, 0), (64, 1), (1280, 1)]),
        (540, 675, None, [(32, 0), (508, 0), (32, 1), (640, 1)]),
        (91, 57, 7, [(7, 0), (84, 0), (7, 1), (50, 1)]),
    ],
)
def test_safe_zone_guides_are_nonprinting_and_round_trip(
    tmp_path: Path,
    width: int,
    height: int,
    margin: int | None,
    positions: list[tuple[int, int]],
) -> None:
    output = tmp_path / "guides.psd"
    result = PsdExporter("portable").export(
        output, width, height, "#123456", [], safe_zone_margin_pixels=margin
    )
    document = PSDImage.open(output)
    resource = document.image_resources.get_data(Resource.GRID_AND_GUIDES_INFO)
    assert resource.version == 1
    assert resource.data == [(position * 32, direction) for position, direction in positions]
    assert tuple(resource.data) == result.guides
    assert [layer.name for layer in document] == ["Canvas Background"]
    # Guides must not be burned into the layer or flattened thumbnail.
    assert document[0].topil().convert("RGB").getextrema() == ((18, 18), (52, 52), (86, 86))
    assert document.topil().convert("RGB").getextrema() == ((18, 18), (52, 52), (86, 86))


def test_guides_can_be_disabled_and_tiny_canvas_exports_remain_supported(tmp_path: Path) -> None:
    for size, enabled in [((100, 100), False), ((1, 2), True)]:
        output = tmp_path / f"{size[0]}.psd"
        result = PsdExporter("portable").export(
            output, *size, "transparent", [], include_safe_zone_guides=enabled
        )
        assert result.guides == ()
        assert Resource.GRID_AND_GUIDES_INFO not in PSDImage.open(output).image_resources


@pytest.mark.parametrize("margin", [0, -1, 25, True, 1.5])
def test_invalid_safe_zone_margin_does_not_replace_delivery(tmp_path: Path, margin: int) -> None:
    output = tmp_path / "preserved.psd"
    output.write_bytes(b"existing")
    with pytest.raises(EditorError, match="Safe-zone"):
        PsdExporter("portable").export(
            output, 50, 50, "transparent", [], safe_zone_margin_pixels=margin
        )
    assert output.read_bytes() == b"existing"


def test_pixel_validation_detects_rgb_corruption_with_unchanged_alpha(tmp_path: Path) -> None:
    from image_editor_plugin.psd_worker import _ExpectedLayer, _validate

    expected_image = Image.new("RGBA", (3, 4), (255, 0, 0, 160))
    document = PSDImage.new("RGBA", (20, 10))
    document.create_pixel_layer(
        Image.new("RGBA", (3, 4), (0, 0, 255, 160)), name="crop", top=2, left=-1
    )
    output = tmp_path / "wrong-rgb.psd"
    document.save(output)
    with pytest.raises(ValueError, match="pixels did not round-trip"):
        _validate(output, 20, 10, [_ExpectedLayer("crop", -1, 2, expected_image, 255, True)])


def test_cropped_image_keeps_each_pixel_and_position(tmp_path: Path) -> None:
    image = Image.new("RGBA", (13, 9))
    image.putdata(
        [(x * 17, y * 27, (x + y) * 10, 80 + x * 10) for y in range(9) for x in range(13)]
    )
    crop = image.crop((3, 2, 10, 7))
    source = tmp_path / "crop.png"
    crop.save(source)
    output = tmp_path / "crop.psd"
    PsdExporter("portable").export(
        output, 100, 100, "transparent", [PsdLayerSource(source, "Cropped photo", -2, 8, 0.4, True)]
    )
    layer = PSDImage.open(output)[0]
    assert (layer.name, layer.left, layer.top, layer.width, layer.height, layer.opacity) == (
        "Cropped photo",
        -2,
        8,
        7,
        5,
        102,
    )
    assert layer.topil().convert("RGBA").tobytes() == crop.tobytes()


def test_layer_identity_preserves_unicode_names(tmp_path: Path) -> None:
    source = tmp_path / "source.png"
    Image.new("RGBA", (2, 2), (100, 120, 140, 160)).save(source)
    names = ["Sarlavha — Oʻzbek", "Градиент", "图层🧰"]
    output = tmp_path / "unicode.psd"
    PsdExporter("portable").export(
        output,
        20,
        20,
        "transparent",
        [PsdLayerSource(source, name, index * 3, 0, 1, True) for index, name in enumerate(names)],
    )
    assert [layer.name for layer in PSDImage.open(output)] == names
