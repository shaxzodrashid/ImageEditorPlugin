from __future__ import annotations

import io
import json
from pathlib import Path

import pytest
from PIL import Image, ImageDraw
from psd_tools import PSDImage
from psd_tools.constants import Tag

from image_editor_plugin.engine import ImageMagickEngine
from image_editor_plugin.errors import EditorError
from image_editor_plugin.files import atomic_write_json, sha256_file
from image_editor_plugin.models import (
    ImageFormat,
    LayerPatch,
    RichTextLayerOptions,
    TransformTarget,
)
from image_editor_plugin.project import ProjectService
from image_editor_plugin.psd_export import PsdExporter
from image_editor_plugin.security import WorkspaceRegistry

PROJECT = "edit.image-work"


def _open(root: Path) -> tuple[ProjectService, str]:
    registry = WorkspaceRegistry()
    workspace, _ = registry.register(str(root))
    engine = ImageMagickEngine()
    if not engine.preflight()["available"]:
        pytest.skip("ImageMagick 7 with PNG, JPEG and LCMS is required")
    return ProjectService(registry, engine, psd_exporter=PsdExporter("portable")), workspace


def _sample(root: Path) -> None:
    image = Image.new("RGBA", (80, 60))
    ImageDraw.Draw(image).rectangle((6, 8, 72, 53), fill="#E01040")
    image.save(root / "source.png")


def _image_layer(root: Path, project: ProjectService, workspace: str) -> tuple[int, str, str]:
    project.create(workspace, PROJECT, "Edits", 220, 180)
    _sample(root)
    manifest, asset, *_ = project.import_asset(workspace, PROJECT, "source.png", 0)
    manifest, layer, _ = project.add_layer(
        workspace, PROJECT, asset.id, "Photo", 12, 20, 1, manifest.revision
    )
    return manifest.revision, layer.id, asset.id


def _text(value: str) -> RichTextLayerOptions:
    return RichTextLayerOptions.model_validate(
        {
            "runs": [{"text": value, "style": {"font_size": 22, "bold": True, "color": "#122D50"}}],
        }
    )


@pytest.mark.integration
def test_png_and_psd_checkpoints_restore_and_remain_editable(tmp_path: Path) -> None:
    project, workspace = _open(tmp_path)
    revision, photo_id, source_id = _image_layer(tmp_path, project, workspace)
    manifest, heading, title, _ = project.create_text_layer(
        workspace, PROJECT, "Heading", _text("First"), 10, 100, 1, revision
    )
    manifest, png = project.export(
        workspace, PROJECT, "first.png", ImageFormat.PNG, manifest.revision, False
    )
    text_patch = LayerPatch.model_validate({"content": {"kind": "text", "text": _text("Edited")}})
    manifest, updated, _ = project.edit_layer(
        workspace, PROJECT, title.id, text_patch, manifest.revision
    )
    assert updated.id == title.id and updated.asset_id != heading.id
    photo_patch = LayerPatch.model_validate(
        {
            "transforms": [
                {"kind": "crop", "x": 5, "y": 4, "width": 63, "height": 45},
                {"kind": "rotate", "degrees": 23},
            ],
            "mask": {
                "kind": "ellipse",
                "bounds": {"x": 4, "y": 3, "width": 63, "height": 48},
                "feather": 3,
            },
            "adjustments": [
                {"kind": "levels", "input_black": 10, "gamma": 0.75},
                {"kind": "hue_saturation", "hue": 90, "saturation": 40},
            ],
            "shadow": {"size": 6, "distance": 10, "opacity": 75, "angle": 135},
        }
    )
    manifest, photo, _ = project.edit_layer(
        workspace, PROJECT, photo_id, photo_patch, manifest.revision
    )
    assert photo.edits is not None and photo.edits.source_asset_id == source_id
    manifest, psd = project.export(
        workspace, PROJECT, "edited.psd", ImageFormat.PSD, manifest.revision, False
    )
    assert png.source_revision is not None and psd.source_revision == manifest.revision - 1
    assert psd.snapshot_id != png.snapshot_id
    document = PSDImage.open(tmp_path / "edited.psd")
    assert document[1].kind == "type" and document[1].text == "Edited"
    smart = document[0]
    assert smart.kind == "smartobject" and smart.has_mask()
    shadow = smart.effects.find("dropshadow")
    assert next(shadow).distance == 10
    embedded = PSDImage.open(io.BytesIO(smart.smart_object.data))
    assert embedded.size == (80, 60)
    assert embedded[0].mask and embedded[0]._record.mask_data.parameters.user_mask_feather == 3
    assert (
        embedded[0].topil().convert("RGBA").tobytes()
        == Image.open(tmp_path / "source.png").tobytes()
    )
    assert [layer.kind for layer in embedded] == ["pixel", "levels", "huesaturation"]
    assert all(layer.clipping for layer in embedded[1:])
    assert embedded[1].tagged_blocks.get_data(Tag.LEVELS)[0].gamma == 75
    assert embedded[2].tagged_blocks.get_data(Tag.HUE_SATURATION).master == (90, 40, 0)

    reopened, workspace = _open(tmp_path)
    state, _ = reopened.restore_document(
        workspace, PROJECT, manifest.revision, "restore_export", png.id
    )
    assert state.layers[0].asset_id == source_id and state.layers[1].asset_id == heading.id
    state, repeated = reopened.export(
        workspace, PROJECT, "restored.png", ImageFormat.PNG, state.revision, False
    )
    assert repeated.sha256 == png.sha256
    assert reopened.inspect(workspace, PROJECT).edit_history is not None
    state, _ = reopened.restore_document(workspace, PROJECT, state.revision, "undo")
    assert state.layers[0].edits == photo.edits
    state, _ = reopened.restore_document(workspace, PROJECT, state.revision, "redo")
    assert state.layers[0].asset_id == source_id
    state, _ = reopened.restore_document(
        workspace, PROJECT, state.revision, "restore_export", psd.id
    )
    assert state.layers[0].edits == photo.edits
    state, unchanged_source, _ = reopened.edit_layer(
        workspace,
        PROJECT,
        photo_id,
        LayerPatch(transforms=[], adjustments=[], mask=None, shadow=None, opacity=0.5),
        state.revision,
    )
    assert unchanged_source.asset_id == source_id
    assert sha256_file(tmp_path / "first.png") == png.sha256
    assert sha256_file(tmp_path / "edited.psd") == psd.sha256
    assert reopened.validate(workspace, PROJECT)["valid"]


@pytest.mark.integration
def test_legacy_crop_and_layer_stack_survive_undo_and_redo(tmp_path: Path) -> None:
    project, workspace = _open(tmp_path)
    revision, layer_id, source_id = _image_layer(tmp_path, project, workspace)
    manifest, _, crop = project.crop(
        workspace, PROJECT, TransformTarget.LAYER, layer_id, 10, 10, 35, 25, revision
    )
    manifest_path = tmp_path / PROJECT / "manifest.json"
    old = json.loads(manifest_path.read_text(encoding="utf-8"))
    old["schema_version"] = "1.7.0"
    old.pop("edit_history")
    old["layers"][0].pop("edits")
    atomic_write_json(manifest_path, old)

    assert crop is not None
    reopened, workspace = _open(tmp_path)
    state = reopened.inspect(workspace, PROJECT)
    assert reopened.inspect_layer_edits(state)[layer_id].source_asset_id == source_id
    state, copy, _ = reopened.change_layer_stack(
        workspace, PROJECT, layer_id, manifest.revision, "duplicate"
    )
    state, changed, _ = reopened.edit_layer(
        workspace,
        PROJECT,
        copy.id,
        LayerPatch(transforms=[], index=0, visible=False),
        state.revision,
    )
    assert [layer.id for layer in state.layers] == [copy.id, layer_id]
    assert changed.asset_id == source_id and state.layers[1].asset_id == crop.id
    with pytest.raises(EditorError) as stale:
        reopened.change_layer_stack(workspace, PROJECT, copy.id, manifest.revision, "remove")
    assert stale.value.code == "CONFLICT"
    state, _, _ = reopened.change_layer_stack(workspace, PROJECT, copy.id, state.revision, "remove")
    state, _ = reopened.restore_document(workspace, PROJECT, state.revision, "undo")
    assert state.layers[0].id == copy.id and not state.layers[0].visible
    state, _ = reopened.restore_document(workspace, PROJECT, state.revision, "redo")
    assert [layer.id for layer in state.layers] == [layer_id]


@pytest.mark.integration
def test_failed_edits_and_export_commit_preserve_existing_delivery(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    project, workspace = _open(tmp_path)
    revision, layer_id, source_id = _image_layer(tmp_path, project, workspace)
    _, original = project.image_inspect(workspace, PROJECT, source_id)
    with pytest.raises(EditorError, match="immutable assets"):
        project.export(
            workspace, PROJECT, f"{PROJECT}/{original.path}", ImageFormat.PNG, revision, True
        )
    state, output = project.export(workspace, PROJECT, "out.psd", ImageFormat.PSD, revision, False)
    delivery = tmp_path / "out.psd"
    inspection = tmp_path / "out.psd.layers" / "current.json"
    previous_pointer = inspection.read_bytes()
    before = (tmp_path / PROJECT / "manifest.json").read_bytes()
    invalid_edit = LayerPatch.model_validate(
        {
            "content": {"kind": "text", "text": _text("Uncommitted")},
            "transforms": [{"kind": "crop", "x": 1000, "y": 0, "width": 5, "height": 10}],
        }
    )
    assets = list((tmp_path / PROJECT / "assets" / "derived").iterdir())
    with pytest.raises(EditorError, match="crop bounds"):
        project.edit_layer(workspace, PROJECT, layer_id, invalid_edit, state.revision)
    assert assets == list((tmp_path / PROJECT / "assets" / "derived").iterdir())

    def fail_commit(*_: object) -> None:
        raise OSError("write failed")

    monkeypatch.setattr(project, "_commit", fail_commit)
    with pytest.raises(OSError, match="write failed"):
        project.export(workspace, PROJECT, "out.psd", ImageFormat.PSD, state.revision, True)
    assert sha256_file(delivery) == output.sha256
    assert inspection.read_bytes() == previous_pointer
    assert (tmp_path / PROJECT / "manifest.json").read_bytes() == before
