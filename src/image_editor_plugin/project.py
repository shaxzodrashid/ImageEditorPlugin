from __future__ import annotations

import os
import shutil
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from statistics import median
from tempfile import TemporaryDirectory
from time import perf_counter
from typing import Any, Literal
from xml.etree import ElementTree as ET

from filelock import FileLock, Timeout
from PIL import Image

from .background_runtime import BackgroundRuntime, RuntimeSelectionResult
from .constants import (
    ALLOWED_INPUT_EXTENSIONS,
    BACKGROUND_MODEL_ID,
    MAX_ASSETS,
    MAX_LAYERS,
    PLUGIN_VERSION,
    SAFE_ZONE_REFERENCE_BOTTOM,
    SAFE_ZONE_REFERENCE_HEIGHT,
    SAFE_ZONE_REFERENCE_LEFT,
    SAFE_ZONE_REFERENCE_RIGHT,
    SAFE_ZONE_REFERENCE_TOP,
    SAFE_ZONE_REFERENCE_WIDTH,
    SCHEMA_VERSION,
)
from .engine import ImageInfo, ImageMagickEngine
from .errors import EditorError, conflict, invalid, not_found, selection_failed, unsupported
from .files import atomic_write_json, sha256_file, sha256_json
from .ids import IdProvider, TimeProvider, new_id, utc_now
from .layer_edits import (
    RESIZE_MODIFIERS,
    edit_source_pixels,
    render_shadow,
    resolve_geometry,
    shadow_placement,
)
from .layer_inspection import build_inspection, inspection_directory, publish_inspection
from .layered_svg import parse_svg, project_parts
from .models import (
    AIConversationRecord,
    AIConversationTurn,
    AIModelId,
    AIProvenance,
    AIProviderId,
    AspectPolicy,
    AssetKind,
    AssetRecord,
    AssetRole,
    Canvas,
    ContentPolicy,
    CropEdit,
    DocumentSnapshot,
    EditHistory,
    ExecutionPolicy,
    ExportRecord,
    ImageFormat,
    ImageLayerContent,
    LayerEdits,
    LayeredSVGSource,
    LayerPatch,
    LayerRecord,
    LayerTransform,
    MetadataPolicy,
    OperationRecord,
    ProjectManifest,
    ResizeEdit,
    ResizeFilter,
    RichTextLayerOptions,
    RotateEdit,
    SelectionBounds,
    SelectionLayerMask,
    SelectionMethod,
    SelectionRecord,
    TextAssetContent,
    TextLayerContent,
    TransformTarget,
    VectorAssetContent,
    VectorLayerContent,
    VectorLayerOptions,
)
from .psd_export import PsdEditSource, PsdExporter, PsdLayerSource
from .safe_zone import resolve_safe_zone_margins
from .security import WorkspaceRegistry, relative_to_root
from .text_renderer import RENDERER_NAME, RENDERER_VERSION, RenderedText, RichTextRenderer
from .vector_renderer import render_vector

MANIFEST_NAME = "manifest.json"


@dataclass(slots=True)
class SelectionCommit:
    manifest: ProjectManifest
    selection: SelectionRecord
    mask_asset: AssetRecord
    operation: OperationRecord
    warnings: list[str]


@dataclass(slots=True)
class BackgroundRemovalCommit:
    manifest: ProjectManifest
    selection: SelectionRecord
    mask_asset: AssetRecord
    cutout_asset: AssetRecord
    layer: LayerRecord | None
    operation: OperationRecord
    warnings: list[str]


@dataclass(slots=True)
class _SelectionBuild:
    selection: SelectionRecord
    mask_asset: AssetRecord
    new_paths: list[Path]
    warnings: list[str]
    engine_name: str
    engine_version: str
    deterministic: bool


class ProjectService:
    def __init__(
        self,
        registry: WorkspaceRegistry,
        engine: ImageMagickEngine,
        id_provider: IdProvider = new_id,
        time_provider: TimeProvider = utc_now,
        background_runtime: BackgroundRuntime | None = None,
        psd_exporter: PsdExporter | None = None,
        text_renderer: RichTextRenderer | None = None,
    ) -> None:
        self.registry = registry
        self.engine = engine
        self.id_provider = id_provider
        self.time_provider = time_provider
        self.background_runtime = background_runtime or BackgroundRuntime()
        self.psd_exporter = psd_exporter or PsdExporter()
        self.text_renderer = text_renderer or RichTextRenderer()

    def create(
        self,
        workspace_id: str,
        project_path: str,
        name: str,
        width: int,
        height: int,
        background: str = "transparent",
    ) -> ProjectManifest:
        project_dir = self._project_dir(workspace_id, project_path, must_exist=False)
        if project_dir.exists():
            raise conflict("The project path already exists.")
        canvas = Canvas(width=width, height=height, background=_validate_color(background, True))
        now = self.time_provider()
        manifest = ProjectManifest(
            project_id=self.id_provider("prj"),
            name=name,
            created_at=now,
            updated_at=now,
            canvas=canvas,
        )
        self._history(manifest)
        project_dir.mkdir(parents=True)
        try:
            for directory in (
                "assets/imported",
                "assets/derived",
                "assets/generated",
                "previews",
                "exports",
                ".staging",
                "logs",
            ):
                project_dir.joinpath(directory).mkdir(parents=True)
            atomic_write_json(project_dir / MANIFEST_NAME, manifest.model_dump(mode="json"))
        except Exception:
            shutil.rmtree(project_dir, ignore_errors=True)
            raise
        return manifest

    def inspect(self, workspace_id: str, project_path: str) -> ProjectManifest:
        project_dir = self._project_dir(workspace_id, project_path, must_exist=True)
        return self._load(project_dir)

    def inspect_layer_edits(self, manifest: ProjectManifest) -> dict[str, LayerEdits]:
        producers = self._legacy_edit_producers(manifest)
        return {
            layer.id: self._layer_edits(manifest, layer, producers) for layer in manifest.layers
        }

    def update_project(
        self,
        workspace_id: str,
        project_path: str,
        expected_revision: int,
        name: str | None,
        background: str | None,
    ) -> tuple[ProjectManifest, OperationRecord]:
        if name is None and background is None:
            raise invalid("Supply a project name or canvas background.")
        project_dir = self._project_dir(workspace_id, project_path, must_exist=True)
        with self._lock(project_dir):
            manifest = self._load(project_dir)
            self._expect_revision(manifest, expected_revision)
            if name is not None:
                manifest.name = name
            if background is not None:
                manifest.canvas.background = _validate_color(background, True)
            operation = self._operation(
                "project_update",
                [manifest.project_id],
                [],
                [],
                {"name": name, "background": background},
            )
            manifest.operations.append(operation)
            self._commit(project_dir, manifest)
            return manifest, operation

    def restore_document(
        self,
        workspace_id: str,
        project_path: str,
        expected_revision: int,
        action: Literal["undo", "redo", "restore_export"],
        export_id: str | None = None,
    ) -> tuple[ProjectManifest, OperationRecord]:
        project_dir = self._project_dir(workspace_id, project_path, must_exist=True)
        with self._lock(project_dir):
            manifest = self._load(project_dir)
            self._expect_revision(manifest, expected_revision)
            history = self._history(manifest)
            if action == "restore_export":
                record = next((item for item in manifest.exports if item.id == export_id), None)
                if record is None:
                    raise not_found("The export does not exist in this project.")
                if record.snapshot_id is None:
                    raise unsupported("This export predates edit snapshots. Re-export the design.")
                key = record.snapshot_id
            else:
                cursor = history.cursor + (-1 if action == "undo" else 1)
                if not 0 <= cursor < len(history.timeline):
                    raise not_found(f"There is no project edit to {action}.")
                key = history.timeline[cursor]
                history.cursor = cursor
            snapshot = history.snapshots[key].model_copy(deep=True)
            if sha256_json(snapshot.model_dump(mode="json")) != key:
                raise EditorError("PROJECT_INVALID", "The edit snapshot checksum does not match.")
            asset_ids = {layer.asset_id for layer in snapshot.layers}
            producers = self._legacy_edit_producers(manifest)
            for layer in snapshot.layers:
                edits = self._layer_edits(manifest, layer, producers)
                asset_ids.add(edits.source_asset_id)
                if isinstance(edits.mask, SelectionLayerMask):
                    selection = self._find_selection(manifest, edits.mask.selection_id)
                    asset_ids.add(selection.mask_asset_id)
            for asset_id in tuple(asset_ids):
                text = self._find_asset(manifest, asset_id).text_content
                if text is not None and text.atlas_asset_id is not None:
                    asset_ids.add(text.atlas_asset_id)
            for asset_id in asset_ids:
                asset = self._find_asset(manifest, asset_id)
                if sha256_file(self._asset_path(project_dir, asset.path)) != asset.sha256:
                    raise EditorError("PROJECT_INVALID", f"Snapshot asset {asset_id} is damaged.")
            manifest.name, manifest.canvas, manifest.layers = (
                snapshot.name,
                snapshot.canvas,
                snapshot.layers,
            )
            operation = self._operation(
                f"project_{action}",
                [manifest.project_id],
                [],
                [],
                {"snapshot_id": key, "export_id": export_id},
            )
            manifest.operations.append(operation)
            self._commit(project_dir, manifest)
            return manifest, operation

    def validate(self, workspace_id: str, project_path: str) -> dict[str, Any]:
        project_dir = self._project_dir(workspace_id, project_path, must_exist=True)
        manifest = self._load(project_dir)
        issues: list[str] = []
        checked = 0
        for asset in manifest.assets:
            try:
                path = self._asset_path(project_dir, asset.path)
                checked += 1
                if asset.layered_svg:
                    svg = self._asset_path(project_dir, asset.layered_svg.path)
                    if sha256_file(svg) != asset.layered_svg.sha256:
                        issues.append(f"Layered SVG checksum mismatch for {asset.id}.")
                if sha256_file(path) != asset.sha256:
                    issues.append(f"Checksum mismatch for asset {asset.id}.")
            except EditorError:
                issues.append(f"Missing or unsafe asset path for {asset.id}.")
        return {
            "manifest": manifest,
            "valid": not issues,
            "issues": issues,
            "assets_checked": checked,
        }

    def import_asset(
        self,
        workspace_id: str,
        project_path: str,
        source_path: str,
        expected_revision: int,
    ) -> tuple[ProjectManifest, AssetRecord, OperationRecord | None, list[str]]:
        project_dir = self._project_dir(workspace_id, project_path, must_exist=True)
        source = self.registry.resolve(workspace_id, source_path, must_exist=True)
        if source.suffix.casefold() not in ALLOWED_INPUT_EXTENSIONS:
            raise invalid("Only .png, .jpg, and .jpeg inputs are allowed.")
        info = self.engine.inspect(source)
        checksum = sha256_file(source)
        warning = (
            [] if info.has_icc_profile else ["RGB input has no ICC profile; sRGB was assumed."]
        )

        with self._lock(project_dir):
            manifest = self._load(project_dir)
            self._expect_revision(manifest, expected_revision)
            existing = next((item for item in manifest.assets if item.sha256 == checksum), None)
            if existing is not None:
                return manifest, existing, None, ["Identical content was already imported."]
            if len(manifest.assets) >= MAX_ASSETS:
                raise invalid("The project has reached its 1,024-asset limit.")
            extension = ".png" if info.format.upper() == "PNG" else ".jpg"
            relative = f"assets/imported/{checksum}{extension}"
            destination = project_dir / relative
            new_paths: list[Path] = []
            stage = self._stage_path(project_dir, extension)
            normalized = self._stage_path(project_dir, ".png")
            try:
                if not destination.exists():
                    shutil.copyfile(source, stage)
                    if sha256_file(stage) != checksum:
                        raise conflict("The input changed during import.")
                    os.replace(stage, destination)
                    new_paths.append(destination)
                elif sha256_file(self._asset_path(project_dir, relative)) != checksum:
                    raise EditorError("PROJECT_INVALID", "The existing imported asset is damaged.")
                asset = self._asset_record(
                    AssetKind.IMPORTED,
                    relative,
                    destination,
                    info,
                    source.name,
                    warnings=warning,
                )
                manifest.assets.append(asset)
                working_asset = asset
                if info.depth != 8 or info.colorspace.casefold() != "srgb":
                    self.engine.normalize(destination, normalized)
                    working_asset = self._store_rendered_asset(
                        project_dir,
                        manifest,
                        normalized,
                        new_paths,
                        self.engine.inspect(normalized),
                        None,
                        sha256_json(
                            {
                                "input_sha256": checksum,
                                "operation": "normalize",
                                "engine": "ImageMagick",
                                "engine_version": self.engine.version,
                            }
                        ),
                    )
                    warning.append("A normalized 8-bit sRGB working derivative was created.")
                output_ids = [asset.id]
                if working_asset.id != asset.id:
                    output_ids.append(working_asset.id)
                operation = self._operation(
                    "asset_import",
                    [],
                    [],
                    output_ids,
                    {"source_sha256": checksum, "source_name": source.name},
                    warning,
                )
                manifest.operations.append(operation)
                self._commit(project_dir, manifest)
                return manifest, working_asset, operation, warning
            except Exception:
                _remove_files(new_paths)
                raise
            finally:
                stage.unlink(missing_ok=True)
                normalized.unlink(missing_ok=True)

    def image_inspect(
        self, workspace_id: str, project_path: str, asset_id: str
    ) -> tuple[ProjectManifest, AssetRecord]:
        project_dir = self._project_dir(workspace_id, project_path, must_exist=True)
        manifest = self._load(project_dir)
        return manifest, self._find_asset(manifest, asset_id)

    def read_ai_assets(
        self,
        workspace_id: str,
        project_path: str,
        asset_ids: list[str],
        expected_revision: int,
    ) -> tuple[ProjectManifest, list[tuple[AssetRecord, bytes]]]:
        project_dir = self._project_dir(workspace_id, project_path, must_exist=True)
        manifest = self._load(project_dir)
        self._expect_revision(manifest, expected_revision)
        assets: list[tuple[AssetRecord, bytes]] = []
        for asset_id in asset_ids:
            asset = self._find_asset(manifest, asset_id)
            assets.append((asset, self._asset_path(project_dir, asset.path).read_bytes()))
        return manifest, assets

    def commit_ai_result(
        self,
        workspace_id: str,
        project_path: str,
        expected_revision: int,
        *,
        provider: AIProviderId,
        model: AIModelId,
        operation_type: str,
        prompt: str,
        input_asset_ids: list[str],
        mask_asset_id: str | None,
        output_images: list[tuple[bytes, str]],
        layered_svg: bytes | None = None,
        provider_request_id: str | None,
        provider_session_id: str | None,
        parameters: dict[str, Any],
        conversation_id: str | None,
        record_conversation: bool,
        add_as_layers: bool,
    ) -> tuple[
        ProjectManifest,
        list[AssetRecord],
        AIConversationRecord | None,
        OperationRecord,
        list[LayerRecord],
    ]:
        project_dir = self._project_dir(workspace_id, project_path, must_exist=True)
        with self._lock(project_dir):
            manifest = self._load(project_dir)
            self._expect_revision(manifest, expected_revision)
            for asset_id in [*input_asset_ids, *([mask_asset_id] if mask_asset_id else [])]:
                self._find_asset(manifest, asset_id)
            if len(manifest.assets) + len(output_images) > MAX_ASSETS:
                raise invalid("The AI result would exceed the 1,024-asset project limit.")
            if add_as_layers and len(manifest.layers) + len(output_images) > MAX_LAYERS:
                raise invalid("The AI result would exceed the 256-layer project limit.")
            if layered_svg is not None and (
                model is not AIModelId.NANO_BANANA_3
                or len(output_images) != 1
                or output_images[0][1] != "image/png"
                or record_conversation
            ):
                raise invalid("A layered SVG requires a single Nano Banana 3 PNG preview.")
            if not output_images:
                raise EditorError("PROVIDER_REJECTED", "The provider produced no usable image.")
            if any(
                mime_type.casefold() not in {"image/png", "image/jpeg"}
                for _, mime_type in output_images
            ):
                raise invalid("AI working assets must be PNG or JPEG.")

            conversation: AIConversationRecord | None = None
            if record_conversation:
                if conversation_id is None:
                    now = self.time_provider()
                    conversation = AIConversationRecord(
                        id=self.id_provider("cnv"),
                        provider=provider,
                        model=model,
                        provider_session_id=provider_session_id,
                        created_at=now,
                        updated_at=now,
                    )
                    manifest.ai_conversations.append(conversation)
                else:
                    conversation = self._find_conversation(manifest, conversation_id)
                    if conversation.provider is not provider or conversation.model is not model:
                        raise conflict("The conversation provider or model no longer matches.")
                    # Without a new interaction ID, continue from the new asset, never a stale turn.
                    conversation.provider_session_id = provider_session_id

            created_assets: list[AssetRecord] = []
            created_layers: list[LayerRecord] = []
            new_destinations: list[Path] = []
            provenance_parameters = _safe_provider_parameters(parameters)
            stack_source = None
            if operation_type == "ai_decompose_layers" and model is AIModelId.NANO_BANANA_3:
                stack_source = self._find_asset(manifest, input_asset_ids[0])
            for index, (data, mime_type) in enumerate(output_images):
                suffix = ".png" if mime_type.casefold() == "image/png" else ".jpg"
                stage = self._stage_path(project_dir, suffix)
                try:
                    stage.write_bytes(data)
                    info = self.engine.inspect(stage)
                    actual = "image/png" if info.format.upper() == "PNG" else "image/jpeg"
                    if stack_source and (
                        actual != "image/png" or (index > 0 and not info.has_alpha)
                    ):
                        raise EditorError(
                            "PROVIDER_REJECTED",
                            "Nano Banana 3 layers require PNGs with alpha on every foreground.",
                        )
                    if actual != mime_type.casefold():
                        raise EditorError(
                            "PROVIDER_REJECTED",
                            "The provider image content did not match its declared media type.",
                        )
                    checksum = sha256_file(stage)
                    relative = f"assets/generated/{checksum}{suffix}"
                    destination = project_dir / relative
                    if not destination.exists():
                        os.replace(stage, destination)
                        new_destinations.append(destination)
                    warnings = (
                        []
                        if info.has_icc_profile
                        else ["Generated RGB asset has no ICC profile; sRGB was assumed."]
                    )
                    provenance = AIProvenance(
                        provider=provider,
                        model=model,
                        operation=operation_type,
                        prompt=prompt,
                        input_asset_ids=input_asset_ids,
                        mask_asset_id=mask_asset_id,
                        provider_request_id=provider_request_id,
                        conversation_id=conversation.id if conversation else None,
                        parent_asset_ids=input_asset_ids,
                        parameters=provenance_parameters,
                        created_at=self.time_provider(),
                    )
                    asset = self._asset_record(
                        AssetKind.GENERATED,
                        relative,
                        destination,
                        info,
                        f"{model.value}-{index + 1}{suffix}",
                        warnings=warnings,
                        ai_provenance=provenance,
                    )
                    manifest.assets.append(asset)
                    created_assets.append(asset)
                    if layered_svg is not None:
                        created_layers = self._store_layered_svg(
                            project_dir,
                            manifest,
                            asset,
                            layered_svg,
                            new_destinations,
                            add_as_layers,
                        )
                        ids = {layer.asset_id for layer in created_layers}
                        created_assets.extend(item for item in manifest.assets if item.id in ids)
                    elif add_as_layers:
                        name = f"{model.value} {index + 1}"
                        if stack_source:
                            name = "Background" if index == 0 else f"Foreground {index}"
                        layer = LayerRecord(
                            id=self.id_provider("lyr"), name=name, asset_id=asset.id
                        )
                        # Preserve the original PNG when fitting layers to the source frame.
                        if stack_source and (asset.width, asset.height) != (
                            stack_source.width,
                            stack_source.height,
                        ):
                            self._append_transform(
                                project_dir,
                                manifest,
                                layer,
                                ResizeEdit(width=stack_source.width, height=stack_source.height),
                                new_destinations,
                            )
                        manifest.layers.append(layer)
                        created_layers.append(layer)
                except Exception:
                    _remove_files(new_destinations)
                    raise
                finally:
                    stage.unlink(missing_ok=True)

            now = self.time_provider()
            if conversation is not None:
                conversation.turns.append(
                    AIConversationTurn(
                        id=self.id_provider("trn"),
                        prompt=prompt,
                        input_asset_ids=input_asset_ids,
                        output_asset_ids=[asset.id for asset in created_assets],
                        mask_asset_id=mask_asset_id,
                        provider_request_id=provider_request_id,
                        created_at=now,
                    )
                )
                conversation.updated_at = now
            operation = OperationRecord(
                id=self.id_provider("op"),
                type=operation_type,
                target_ids=[
                    *([conversation.id] if conversation else []),
                    *[layer.id for layer in created_layers],
                ],
                input_asset_ids=[
                    *input_asset_ids,
                    *([mask_asset_id] if mask_asset_id else []),
                ],
                output_asset_ids=[asset.id for asset in created_assets],
                parameters=provenance_parameters,
                engine=provider.value,
                engine_version=model.value,
                deterministic=False,
                created_at=now,
                warnings=[warning for asset in created_assets for warning in asset.warnings],
            )
            manifest.operations.append(operation)
            try:
                self._commit(project_dir, manifest)
            except Exception:
                _remove_files(new_destinations)
                raise
            return manifest, created_assets, conversation, operation, created_layers

    def _store_layered_svg(
        self,
        project_dir: Path,
        manifest: ProjectManifest,
        preview: AssetRecord,
        data: bytes,
        new_paths: list[Path],
        add_as_layers: bool,
    ) -> list[LayerRecord]:
        root = parse_svg(data)
        stage = self._stage_path(project_dir, ".svg")
        try:
            ET.ElementTree(root).write(stage, encoding="utf-8", xml_declaration=True)
            digest = sha256_file(stage)
            relative = f"assets/generated/{digest}.svg"
            destination = project_dir / relative
            if destination.exists():
                if sha256_file(self._asset_path(project_dir, relative)) != digest:
                    raise EditorError("PROJECT_INVALID", "A stored SVG is damaged.")
            else:
                os.replace(stage, destination)
                new_paths.append(destination)
            preview.layered_svg = LayeredSVGSource(
                path=relative, sha256=digest, text_count=sum(1 for _ in root.iter("text"))
            )
        finally:
            stage.unlink(missing_ok=True)

        if not preview.layered_svg.text_count:
            preview.warnings.append("Google returned an SVG without live text elements.")
        layers: list[LayerRecord] = []
        if not add_as_layers:
            return layers
        for part in project_parts(root, manifest.canvas, self.text_renderer, preview.warnings):
            if len(manifest.layers) >= MAX_LAYERS:
                raise invalid("The SVG would exceed the project layer limit.")
            if part.text:
                asset = self._store_text_asset(
                    project_dir, manifest, part.text, part.name, new_paths
                )
                baseline = self.text_renderer.first_baseline(part.text)
            else:
                assert part.pixels is not None
                baseline = 0
                plate = self._stage_path(project_dir, ".png")
                try:
                    part.pixels.save(plate, format="PNG")
                    asset = self._store_rendered_asset(
                        project_dir,
                        manifest,
                        plate,
                        new_paths,
                        self.engine.inspect(plate),
                        part.name,
                        sha256_json({"svg": digest, "layer": len(layers)}),
                    )
                finally:
                    plate.unlink(missing_ok=True)
            layer = LayerRecord(id=self.id_provider("lyr"), name=part.name, asset_id=asset.id)
            placed = asset
            if part.angle:
                placed = self._append_transform(
                    project_dir, manifest, layer, RotateEdit(degrees=part.angle), new_paths
                )
            layer.x, layer.y = part.origin(
                asset.width, asset.height, baseline, (placed.width, placed.height)
            )
            manifest.layers.append(layer)
            layers.append(layer)
        if not layers:
            raise EditorError("PROVIDER_REJECTED", "Google returned no visible SVG layers.")
        preview.warnings = list(dict.fromkeys(preview.warnings))
        return layers

    def find_ai_conversation(
        self,
        workspace_id: str,
        project_path: str,
        conversation_id: str,
        expected_revision: int,
    ) -> tuple[ProjectManifest, AIConversationRecord]:
        project_dir = self._project_dir(workspace_id, project_path, must_exist=True)
        manifest = self._load(project_dir)
        self._expect_revision(manifest, expected_revision)
        return manifest, self._find_conversation(manifest, conversation_id)

    def add_layer(
        self,
        workspace_id: str,
        project_path: str,
        asset_id: str,
        name: str,
        x: int,
        y: int,
        opacity: float,
        expected_revision: int,
        *,
        operation_type: str = "layer_add",
    ) -> tuple[ProjectManifest, LayerRecord, OperationRecord]:
        project_dir = self._project_dir(workspace_id, project_path, must_exist=True)
        with self._lock(project_dir):
            manifest = self._load(project_dir)
            self._expect_revision(manifest, expected_revision)
            asset = self._find_asset(manifest, asset_id)
            if asset.role is not AssetRole.IMAGE:
                raise invalid("Selection masks cannot be added as pixel layers.")
            if len(manifest.layers) >= MAX_LAYERS:
                raise invalid("The project has reached its 256-layer limit.")
            layer = LayerRecord(
                id=self.id_provider("lyr"),
                name=name,
                asset_id=asset_id,
                x=x,
                y=y,
                opacity=opacity,
            )
            operation = self._operation(
                operation_type,
                [layer.id],
                [asset_id],
                [],
                {"name": name, "x": x, "y": y, "opacity": opacity, "blend_mode": "normal"},
            )
            manifest.layers.append(layer)
            manifest.operations.append(operation)
            self._commit(project_dir, manifest)
            return manifest, layer, operation

    def create_text_layer(
        self,
        workspace_id: str,
        project_path: str,
        name: str,
        text: RichTextLayerOptions,
        x: int,
        y: int,
        opacity: float,
        expected_revision: int,
    ) -> tuple[ProjectManifest, AssetRecord, LayerRecord, OperationRecord]:
        """Render rich text to an immutable transparent PNG and add it as a project layer."""

        project_dir = self._project_dir(workspace_id, project_path, must_exist=True)
        with self._lock(project_dir):
            manifest = self._load(project_dir)
            self._expect_revision(manifest, expected_revision)
            if len(manifest.layers) >= MAX_LAYERS:
                raise invalid("The project has reached its 256-layer limit.")
            new_paths: list[Path] = []
            try:
                asset = self._store_text_asset(project_dir, manifest, text, name, new_paths)
                layer = LayerRecord(
                    id=self.id_provider("lyr"),
                    name=name,
                    asset_id=asset.id,
                    x=x,
                    y=y,
                    opacity=opacity,
                )
                operation = self._operation(
                    "text_layer_create",
                    [layer.id],
                    [],
                    [asset.id],
                    {
                        "name": name,
                        "x": x,
                        "y": y,
                        "opacity": opacity,
                        "text": text.model_dump(mode="json"),
                    },
                    engine_name=RENDERER_NAME,
                    engine_version=RENDERER_VERSION,
                )
                manifest.layers.append(layer)
                manifest.operations.append(operation)
                self._commit(project_dir, manifest)
                return manifest, asset, layer, operation
            except Exception:
                _remove_files(new_paths)
                raise

    def _store_text_asset(
        self,
        project_dir: Path,
        manifest: ProjectManifest,
        text: RichTextLayerOptions,
        name: str,
        new_paths: list[Path],
    ) -> AssetRecord:
        stage = self._stage_path(project_dir, ".png")
        try:
            rendered = self.text_renderer.render(text, stage)
            content, atlas_created = self._store_text_atlas(project_dir, manifest, rendered, name)
            if atlas_created is not None:
                new_paths.append(atlas_created)
            return self._store_rendered_asset(
                project_dir,
                manifest,
                stage,
                new_paths,
                ImageInfo("PNG", rendered.width, rendered.height, "srgba", "sRGB", "", 8),
                name,
                sha256_json(
                    {
                        "operation": "text_layer_create",
                        "parameters": text.model_dump(mode="json"),
                        "renderer": RENDERER_NAME,
                        "renderer_version": RENDERER_VERSION,
                    }
                ),
                text_content=content,
            )
        finally:
            stage.unlink(missing_ok=True)

    def _store_text_atlas(
        self, project_dir: Path, manifest: ProjectManifest, rendered: RenderedText, name: str
    ) -> tuple[TextAssetContent, Path | None]:
        if rendered.atlas is None:
            return rendered.content, None
        stage = self._stage_path(project_dir, ".png")
        created: Path | None = None
        try:
            rendered.atlas.save(stage, format="PNG", optimize=False)
            checksum = sha256_file(stage)
            asset = next(
                (
                    item
                    for item in manifest.assets
                    if item.sha256 == checksum
                    and item.role is AssetRole.IMAGE
                    and item.text_content is None
                    and item.vector_content is None
                ),
                None,
            )
            if asset is None:
                if len(manifest.assets) >= MAX_ASSETS:
                    raise invalid("The project has reached its 1,024-asset limit.")
                relative = f"assets/derived/{checksum}.png"
                destination = project_dir / relative
                if not destination.exists():
                    os.replace(stage, destination)
                    created = destination
                asset = self._asset_record(
                    AssetKind.DERIVED,
                    relative,
                    destination,
                    ImageInfo(
                        "PNG", rendered.atlas.width, rendered.atlas.height, "srgba", "sRGB", "", 8
                    ),
                    f"{name}-text-atlas.png",
                )
                manifest.assets.append(asset)
            content = TextAssetContent.model_validate(
                {
                    **rendered.content.model_dump(mode="json"),
                    "atlas_asset_id": asset.id,
                    "fragments": [
                        fragment.model_dump(mode="json") for fragment in rendered.fragments
                    ],
                }
            )
            return content, created
        except Exception:
            if created is not None:
                created.unlink(missing_ok=True)
            raise
        finally:
            stage.unlink(missing_ok=True)

    def create_vector_layer(
        self,
        workspace_id: str,
        project_path: str,
        name: str,
        vector: VectorLayerOptions,
        x: int,
        y: int,
        opacity: float,
        expected_revision: int,
    ) -> tuple[ProjectManifest, AssetRecord, LayerRecord, OperationRecord]:
        """Create an editable vector shape or icon with an immutable transparent preview."""

        project_dir = self._project_dir(workspace_id, project_path, must_exist=True)
        with self._lock(project_dir):
            manifest = self._load(project_dir)
            self._expect_revision(manifest, expected_revision)
            if len(manifest.layers) >= MAX_LAYERS:
                raise invalid("The project has reached its 256-layer limit.")
            new_paths: list[Path] = []
            try:
                asset = self._store_vector_asset(project_dir, manifest, vector, name, new_paths)
                layer = LayerRecord(
                    id=self.id_provider("lyr"),
                    name=name,
                    asset_id=asset.id,
                    x=x,
                    y=y,
                    opacity=opacity,
                )
                operation = self._operation(
                    "vector_layer_create",
                    [layer.id],
                    [],
                    [asset.id],
                    {
                        "name": name,
                        "x": x,
                        "y": y,
                        "opacity": opacity,
                        "vector": vector.model_dump(mode="json"),
                    },
                )
                manifest.layers.append(layer)
                manifest.operations.append(operation)
                self._commit(project_dir, manifest)
                return manifest, asset, layer, operation
            except Exception:
                _remove_files(new_paths)
                raise

    def _store_vector_asset(
        self,
        project_dir: Path,
        manifest: ProjectManifest,
        vector: VectorLayerOptions,
        name: str,
        new_paths: list[Path],
    ) -> AssetRecord:
        stage = self._stage_path(project_dir, ".png")
        try:
            render_vector(vector, stage, self.engine)
            info = self.engine.inspect(stage)
            if (info.width, info.height) != (vector.width, vector.height):
                raise invalid("Vector renderer produced an unexpected viewport size.")
            return self._store_rendered_asset(
                project_dir,
                manifest,
                stage,
                new_paths,
                info,
                name,
                sha256_json(
                    {
                        "operation": "vector_layer_create",
                        "parameters": vector.model_dump(mode="json"),
                        "renderer": "ImageMagick",
                        "renderer_version": self.engine.version,
                    }
                ),
                vector_content=VectorAssetContent(options=vector.model_copy(deep=True)),
            )
        finally:
            stage.unlink(missing_ok=True)

    def _store_rendered_asset(
        self,
        project_dir: Path,
        manifest: ProjectManifest,
        stage: Path,
        new_paths: list[Path],
        info: ImageInfo,
        name: str | None,
        operation_hash: str,
        *,
        text_content: TextAssetContent | None = None,
        vector_content: VectorAssetContent | None = None,
    ) -> AssetRecord:
        checksum = sha256_file(stage)
        for asset in manifest.assets:
            if (
                asset.kind is AssetKind.DERIVED
                and asset.role is AssetRole.IMAGE
                and asset.sha256 == checksum
                and asset.text_content == text_content
                and asset.vector_content == vector_content
                and asset.operation_hash == operation_hash
            ):
                if sha256_file(self._asset_path(project_dir, asset.path)) != checksum:
                    raise EditorError("PROJECT_INVALID", f"Asset {asset.id} is damaged.")
                return asset
        if len(manifest.assets) >= MAX_ASSETS:
            raise invalid("The project has reached its 1,024-asset limit.")
        relative = f"assets/derived/{checksum}.png"
        destination = project_dir / relative
        if not destination.exists():
            os.replace(stage, destination)
            new_paths.append(destination)
        elif sha256_file(self._asset_path(project_dir, relative)) != checksum:
            raise EditorError("PROJECT_INVALID", "An existing rendered asset is damaged.")
        warnings = []
        if text_content is not None or vector_content is not None:
            kind = "Text" if text_content is not None else "Vector preview"
            warnings.append(f"{kind} is rendered in sRGB without an embedded ICC profile.")
        asset = self._asset_record(
            AssetKind.DERIVED,
            relative,
            destination,
            info,
            f"{name}.png" if name is not None else None,
            operation_hash,
            warnings=warnings,
        )
        asset.text_content = text_content
        asset.vector_content = vector_content
        manifest.assets.append(asset)
        return asset

    def position_layer(
        self,
        workspace_id: str,
        project_path: str,
        layer_id: str,
        x: int,
        y: int,
        expected_revision: int,
    ) -> tuple[ProjectManifest, LayerRecord, OperationRecord]:
        project_dir = self._project_dir(workspace_id, project_path, must_exist=True)
        with self._lock(project_dir):
            manifest = self._load(project_dir)
            self._expect_revision(manifest, expected_revision)
            layer = self._find_layer(manifest, layer_id)
            previous = {"x": layer.x, "y": layer.y}
            layer.x, layer.y = x, y
            operation = self._operation(
                "transform_position",
                [layer.id],
                [layer.asset_id],
                [],
                {"x": x, "y": y, "previous": previous},
            )
            manifest.operations.append(operation)
            self._commit(project_dir, manifest)
            return manifest, layer, operation

    def edit_layer(
        self,
        workspace_id: str,
        project_path: str,
        layer_id: str,
        changes: LayerPatch,
        expected_revision: int,
    ) -> tuple[ProjectManifest, LayerRecord, OperationRecord]:
        project_dir = self._project_dir(workspace_id, project_path, must_exist=True)
        with self._lock(project_dir):
            manifest = self._load(project_dir)
            self._expect_revision(manifest, expected_revision)
            layer = self._find_layer(manifest, layer_id)
            old_asset = layer.asset_id
            updates = changes.model_dump(exclude_unset=True, mode="json")
            new_paths: list[Path] = []
            try:
                for key in ("name", "x", "y", "opacity", "visible"):
                    if key in updates:
                        setattr(layer, key, updates[key])
                if changes.index is not None:
                    if changes.index >= len(manifest.layers):
                        raise invalid("Layer index must be within the bottom-to-top layer order.")
                    manifest.layers.remove(layer)
                    manifest.layers.insert(changes.index, layer)
                if {"content", "transforms", "mask", "adjustments", "shadow"} & updates.keys():
                    edits = self._layer_edits(manifest, layer)
                    content = changes.content
                    if isinstance(content, TextLayerContent):
                        edits.source_asset_id = self._store_text_asset(
                            project_dir, manifest, content.text, layer.name, new_paths
                        ).id
                    elif isinstance(content, VectorLayerContent):
                        edits.source_asset_id = self._store_vector_asset(
                            project_dir, manifest, content.vector, layer.name, new_paths
                        ).id
                    elif isinstance(content, ImageLayerContent):
                        replacement = self._find_asset(manifest, content.asset_id)
                        if replacement.role is not AssetRole.IMAGE:
                            raise invalid("Layer content requires an image asset.")
                        edits.source_asset_id = replacement.id
                    for key in ("transforms", "mask", "adjustments", "shadow"):
                        if key in updates:
                            setattr(edits, key, getattr(changes, key))
                    layer.asset_id = self._render_edit(
                        project_dir, manifest, layer, edits, new_paths
                    ).id
                    layer.edits = edits
                    updates["edits"] = edits.model_dump(mode="json")
                operation = self._operation(
                    "layer_edit",
                    [layer.id],
                    [old_asset],
                    [layer.asset_id]
                    if layer.edits is not None
                    and layer.asset_id not in {old_asset, layer.edits.source_asset_id}
                    else [],
                    updates,
                )
                manifest.operations.append(operation)
                self._commit(project_dir, manifest)
                return manifest, layer, operation
            except Exception:
                _remove_files(new_paths)
                raise

    def change_layer_stack(
        self,
        workspace_id: str,
        project_path: str,
        layer_id: str,
        expected_revision: int,
        action: Literal["duplicate", "remove"],
        name: str | None = None,
    ) -> tuple[ProjectManifest, LayerRecord, OperationRecord]:
        project_dir = self._project_dir(workspace_id, project_path, must_exist=True)
        with self._lock(project_dir):
            manifest = self._load(project_dir)
            self._expect_revision(manifest, expected_revision)
            layer = self._find_layer(manifest, layer_id)
            if action == "duplicate":
                if len(manifest.layers) >= MAX_LAYERS:
                    raise invalid("The project has reached its 256-layer limit.")
                index = manifest.layers.index(layer)
                layer = layer.model_copy(deep=True)
                layer.id = self.id_provider("lyr")
                layer.name = name or f"{layer.name[:123]} copy"
                manifest.layers.insert(index + 1, layer)
            else:
                manifest.layers.remove(layer)
            operation = self._operation(
                f"layer_{action}", [layer.id], [layer.asset_id], [], {"source_layer_id": layer_id}
            )
            manifest.operations.append(operation)
            self._commit(project_dir, manifest)
            return manifest, layer, operation

    @staticmethod
    def _legacy_edit_producers(manifest: ProjectManifest) -> dict[str, OperationRecord]:
        producers: dict[str, OperationRecord] = {}
        for operation in manifest.operations:
            if operation.type in {
                "background_remove",
                "transform_crop",
                "transform_resize",
                "layer_edit",
            }:
                for asset_id in operation.output_asset_ids:
                    if asset_id not in operation.input_asset_ids:
                        producers.setdefault(asset_id, operation)
        return producers

    def _layer_edits(
        self,
        manifest: ProjectManifest,
        layer: LayerRecord,
        producers: dict[str, OperationRecord] | None = None,
    ) -> LayerEdits:
        if layer.edits is not None:
            return layer.edits.model_copy(deep=True)
        # Trace known operations when a legacy layer's source or geometry needs editing.
        if producers is None:
            producers = self._legacy_edit_producers(manifest)
        transforms: list[LayerTransform] = []
        current = layer.asset_id
        seen = set()
        while current in producers:
            if current in seen:
                raise invalid("Layer source history is cyclic.")
            seen.add(current)
            operation = producers[current]
            parameters = operation.parameters
            if operation.type == "background_remove":
                return LayerEdits(
                    source_asset_id=operation.input_asset_ids[0],
                    transforms=list(reversed(transforms)),
                    mask=SelectionLayerMask(selection_id=parameters["selection_id"]),
                )
            if operation.type == "layer_edit":
                edits = LayerEdits.model_validate(parameters["edits"])
                edits.transforms.extend(reversed(transforms))
                edits.shadow = None
                return edits
            if operation.type == "transform_crop":
                transforms.append(
                    CropEdit.model_validate(
                        {key: parameters[key] for key in ("x", "y", "width", "height")}
                    )
                )
            else:
                asset = self._find_asset(manifest, current)
                document = parameters["target"] == TransformTarget.DOCUMENT.value
                transforms.append(
                    ResizeEdit(
                        width=asset.width if document else parameters["width"],
                        height=asset.height if document else parameters["height"],
                        filter=parameters["filter"],
                        aspect_policy=AspectPolicy.EXACT
                        if document
                        else parameters["aspect_policy"],
                    )
                )
            index = operation.output_asset_ids.index(current)
            if index >= len(operation.input_asset_ids):
                raise invalid("Layer transform history is missing its source asset.")
            current = operation.input_asset_ids[index]
        return LayerEdits(source_asset_id=current, transforms=list(reversed(transforms)))

    def _selection_path(
        self, project_dir: Path, manifest: ProjectManifest, edits: LayerEdits
    ) -> Path | None:
        if not isinstance(edits.mask, SelectionLayerMask):
            return None
        selection = self._find_selection(manifest, edits.mask.selection_id)
        if selection.source_asset_id != edits.source_asset_id:
            raise invalid("The mask selection must belong to the layer's untransformed source.")
        return self._asset_path(
            project_dir, self._find_asset(manifest, selection.mask_asset_id).path
        )

    def _render_edit(
        self,
        project_dir: Path,
        manifest: ProjectManifest,
        layer: LayerRecord,
        edits: LayerEdits,
        new_paths: list[Path],
    ) -> AssetRecord:
        asset = self._find_asset(manifest, edits.source_asset_id)
        source = self._asset_path(project_dir, asset.path)
        selector = self._selection_path(project_dir, manifest, edits)
        geometry = resolve_geometry((asset.width, asset.height), edits.transforms)
        if edits.shadow is not None and edits.shadow.enabled and edits.shadow.opacity:
            shadow_placement(geometry.size, edits.shadow)
        source_effects = (edits.mask is not None and edits.mask.enabled) or any(
            adjustment.enabled for adjustment in edits.adjustments
        )
        with TemporaryDirectory(prefix="layer-", dir=project_dir / ".staging") as temporary:
            directory = Path(temporary)
            if source_effects or edits.mask is not None:
                with Image.open(source) as opened:
                    pixels = edit_source_pixels(
                        opened.convert("RGBA"), edits.mask, selector, edits.adjustments
                    )
                if source_effects:
                    source = directory / "source.png"
                    pixels.save(source)
            if not edits.transforms and not source_effects:
                return asset
            for index, step in enumerate(edits.transforms):
                stage = directory / f"transform-{index}.png"
                if isinstance(step, CropEdit):
                    self.engine.crop(source, stage, step.x, step.y, step.width, step.height)
                elif isinstance(step, ResizeEdit):
                    self.engine.resize(
                        source,
                        stage,
                        step.width,
                        step.height,
                        step.filter,
                        RESIZE_MODIFIERS[step.aspect_policy],
                    )
                else:
                    with Image.open(source) as opened:
                        opened.convert("RGBA").rotate(
                            -step.degrees, resample=Image.Resampling.BICUBIC, expand=True
                        ).save(stage)
                source = stage
            info = self.engine.inspect(source)
            if geometry.size != (info.width, info.height):
                raise invalid("The rendered transform and its editable geometry disagree.")
            text = None
            vector = None
            if not source_effects and not any(
                isinstance(step, RotateEdit) for step in edits.transforms
            ):
                text = self._recover_text_content(project_dir, manifest, asset, set())
                vector = asset.vector_content
                offset_x, offset_y = geometry.corners[0]
                scale_x = (geometry.corners[1][0] - offset_x) / asset.width
                scale_y = (geometry.corners[3][1] - offset_y) / asset.height
                if text is not None:
                    text = text.model_copy(
                        update={
                            "scale_x": text.scale_x * scale_x,
                            "scale_y": text.scale_y * scale_y,
                            "offset_x": text.offset_x * scale_x + offset_x,
                            "offset_y": text.offset_y * scale_y + offset_y,
                        }
                    )
                if vector is not None:
                    vector = vector.model_copy(
                        update={
                            "scale_x": vector.scale_x * scale_x,
                            "scale_y": vector.scale_y * scale_y,
                            "offset_x": vector.offset_x * scale_x + offset_x,
                            "offset_y": vector.offset_y * scale_y + offset_y,
                        }
                    )
            return self._store_rendered_asset(
                project_dir,
                manifest,
                source,
                new_paths,
                info,
                layer.name,
                sha256_json({"edits": edits.model_dump(mode="json", exclude={"shadow"})}),
                text_content=text,
                vector_content=vector,
            )

    def _append_transform(
        self,
        project_dir: Path,
        manifest: ProjectManifest,
        layer: LayerRecord,
        step: LayerTransform,
        new_paths: list[Path],
    ) -> AssetRecord:
        edits = self._layer_edits(manifest, layer)
        edits.transforms.append(step)
        asset = self._render_edit(project_dir, manifest, layer, edits, new_paths)
        layer.asset_id = asset.id
        layer.edits = edits
        return asset

    def crop(
        self,
        workspace_id: str,
        project_path: str,
        target: TransformTarget,
        target_id: str | None,
        x: int,
        y: int,
        width: int,
        height: int,
        expected_revision: int,
    ) -> tuple[ProjectManifest, OperationRecord, AssetRecord | None]:
        project_dir = self._project_dir(workspace_id, project_path, must_exist=True)
        with self._lock(project_dir):
            manifest = self._load(project_dir)
            self._expect_revision(manifest, expected_revision)
            parameters = {"target": target.value, "x": x, "y": y, "width": width, "height": height}
            step = CropEdit(x=x, y=y, width=width, height=height)
            new_paths: list[Path] = []
            try:
                if target is TransformTarget.DOCUMENT:
                    if target_id is not None:
                        raise invalid("target_id must be omitted for a document crop.")
                    if x + width > manifest.canvas.width or y + height > manifest.canvas.height:
                        raise invalid("Document crop bounds must stay within the canvas.")
                    manifest.canvas.width, manifest.canvas.height = width, height
                    for layer in manifest.layers:
                        layer.x -= x
                        layer.y -= y
                    operation = self._operation(
                        "transform_crop", [manifest.project_id], [], [], parameters
                    )
                    derived = None
                else:
                    layer = self._require_layer_target(manifest, target_id)
                    prior = layer.asset_id
                    derived = self._append_transform(project_dir, manifest, layer, step, new_paths)
                    operation = self._operation(
                        "transform_crop", [layer.id], [prior], [derived.id], parameters
                    )
                manifest.operations.append(operation)
                self._commit(project_dir, manifest)
                return manifest, operation, derived
            except Exception:
                _remove_files(new_paths)
                raise

    def resize(
        self,
        workspace_id: str,
        project_path: str,
        target: TransformTarget,
        target_id: str | None,
        width: int,
        height: int,
        resize_filter: ResizeFilter,
        aspect_policy: AspectPolicy,
        content_policy: ContentPolicy | None,
        expected_revision: int,
    ) -> tuple[ProjectManifest, OperationRecord, list[AssetRecord]]:
        project_dir = self._project_dir(workspace_id, project_path, must_exist=True)
        with self._lock(project_dir):
            manifest = self._load(project_dir)
            self._expect_revision(manifest, expected_revision)
            parameters = {
                "target": target.value,
                "width": width,
                "height": height,
                "filter": resize_filter.value,
                "aspect_policy": aspect_policy.value,
                "content_policy": content_policy.value if content_policy else None,
            }
            step = ResizeEdit(
                width=width, height=height, filter=resize_filter, aspect_policy=aspect_policy
            )
            derived_assets: list[AssetRecord] = []
            input_ids: list[str] = []
            new_paths: list[Path] = []
            try:
                if target is TransformTarget.LAYER:
                    if content_policy is not None:
                        raise invalid("content_policy is only valid for document resize.")
                    layer = self._require_layer_target(manifest, target_id)
                    input_ids.append(layer.asset_id)
                    derived_assets.append(
                        self._append_transform(project_dir, manifest, layer, step, new_paths)
                    )
                    targets = [layer.id]
                else:
                    if target_id is not None:
                        raise invalid("target_id must be omitted for document resize.")
                    if content_policy is None:
                        raise invalid("Document resize requires content_policy.")
                    canvas = Canvas(
                        width=width, height=height, background=manifest.canvas.background
                    )
                    if content_policy is ContentPolicy.SCALE_ALL:
                        factor_x = width / manifest.canvas.width
                        factor_y = height / manifest.canvas.height
                        for layer in manifest.layers:
                            asset = self._find_asset(manifest, layer.asset_id)
                            layer_step = ResizeEdit(
                                width=max(1, round(asset.width * factor_x)),
                                height=max(1, round(asset.height * factor_y)),
                                filter=resize_filter,
                            )
                            input_ids.append(asset.id)
                            derived_assets.append(
                                self._append_transform(
                                    project_dir, manifest, layer, layer_step, new_paths
                                )
                            )
                            layer.x = round(layer.x * factor_x)
                            layer.y = round(layer.y * factor_y)
                    manifest.canvas = canvas
                    targets = [manifest.project_id]
                operation = self._operation(
                    "transform_resize",
                    targets,
                    input_ids,
                    [item.id for item in derived_assets],
                    parameters,
                )
                manifest.operations.append(operation)
                self._commit(project_dir, manifest)
                return manifest, operation, derived_assets
            except Exception:
                _remove_files(new_paths)
                raise

    def object_select(
        self,
        workspace_id: str,
        project_path: str,
        source_asset_id: str,
        expected_revision: int,
        method: SelectionMethod,
        execution_policy: ExecutionPolicy,
        background_color: str | None,
        tolerance_percent: float,
        feather_radius: float,
    ) -> SelectionCommit:
        project_dir = self._project_dir(workspace_id, project_path, must_exist=True)
        with self._lock(project_dir):
            manifest = self._load(project_dir)
            self._expect_revision(manifest, expected_revision)
            source = self._find_asset(manifest, source_asset_id)
            if source.role is not AssetRole.IMAGE:
                raise invalid("Object selection requires an image asset.")
            build = self._build_selection(
                project_dir,
                manifest,
                source,
                method,
                execution_policy,
                background_color,
                tolerance_percent,
                feather_radius,
            )
            parameters = build.selection.parameters | {
                "requested_method": method.value,
                "resolved_method": build.selection.resolved_method.value,
                "execution_policy": execution_policy.value,
                "runtime_profile": build.selection.runtime_profile,
                "execution_provider": build.selection.execution_provider,
                "cpu_fallback": build.selection.cpu_fallback,
                "fallback_reason": build.selection.fallback_reason,
                "local_inference": True,
            }
            operation = self._operation(
                "object_select",
                [build.selection.id],
                [source.id],
                [build.mask_asset.id],
                parameters,
                build.warnings,
                engine_name=build.engine_name,
                engine_version=build.engine_version,
                deterministic=build.deterministic,
            )
            manifest.assets.append(build.mask_asset)
            manifest.selections.append(build.selection)
            manifest.operations.append(operation)
            try:
                self._commit(project_dir, manifest)
            except Exception:
                _remove_files(build.new_paths)
                raise
            return SelectionCommit(
                manifest, build.selection, build.mask_asset, operation, build.warnings
            )

    def background_remove(
        self,
        workspace_id: str,
        project_path: str,
        source_asset_id: str,
        expected_revision: int,
        selection_id: str | None,
        method: SelectionMethod,
        execution_policy: ExecutionPolicy,
        background_color: str | None,
        tolerance_percent: float,
        feather_radius: float,
        add_as_layer: bool,
    ) -> BackgroundRemovalCommit:
        project_dir = self._project_dir(workspace_id, project_path, must_exist=True)
        with self._lock(project_dir):
            manifest = self._load(project_dir)
            self._expect_revision(manifest, expected_revision)
            source = self._find_asset(manifest, source_asset_id)
            if source.role is not AssetRole.IMAGE:
                raise invalid("Background removal requires an image asset.")
            new_paths: list[Path] = []
            if selection_id is None:
                build = self._build_selection(
                    project_dir,
                    manifest,
                    source,
                    method,
                    execution_policy,
                    background_color,
                    tolerance_percent,
                    feather_radius,
                )
                selection = build.selection
                mask_asset = build.mask_asset
                manifest.assets.append(mask_asset)
                manifest.selections.append(selection)
                new_paths.extend(build.new_paths)
                warnings = list(build.warnings)
                engine_name = build.engine_name
                engine_version = build.engine_version
                deterministic = build.deterministic
            else:
                if background_color is not None or tolerance_percent != 6 or feather_radius != 1:
                    raise invalid(
                        "Selection-generation options must be omitted when selection_id "
                        "is supplied."
                    )
                selection = self._find_selection(manifest, selection_id)
                if selection.source_asset_id != source.id:
                    raise invalid("The selection belongs to a different source asset.")
                mask_asset = self._find_asset(manifest, selection.mask_asset_id)
                warnings = []
                engine_name = "ImageMagick"
                engine_version = self.engine.version
                deterministic = True

            required_assets = 1
            if len(manifest.assets) + required_assets > MAX_ASSETS:
                _remove_files(new_paths)
                raise invalid("Background removal would exceed the 1,024-asset project limit.")
            if add_as_layer and len(manifest.layers) >= MAX_LAYERS:
                _remove_files(new_paths)
                raise invalid("Background removal would exceed the 256-layer project limit.")

            cutout_parameters = {
                "selection_id": selection.id,
                "mask_sha256": mask_asset.sha256,
                "source_sha256": source.sha256,
                "alpha_policy": "source_alpha_times_selection",
            }
            operation_hash = sha256_json(
                {
                    "operation": "background_remove",
                    "parameters": cutout_parameters,
                    "engine": "ImageMagick",
                    "engine_version": self.engine.version,
                }
            )
            relative = f"assets/derived/{operation_hash}.png"
            destination = project_dir / relative
            stage = self._stage_path(project_dir, ".png")
            try:
                try:
                    self.engine.apply_selection_mask(
                        self._asset_path(project_dir, source.path),
                        self._asset_path(project_dir, mask_asset.path),
                        stage,
                    )
                    info = self.engine.inspect(stage)
                    if (info.width, info.height) != (
                        source.width,
                        source.height,
                    ) or not info.has_alpha:
                        raise selection_failed("The transparent cutout failed output validation.")
                    if not destination.exists():
                        os.replace(stage, destination)
                        new_paths.append(destination)
                finally:
                    stage.unlink(missing_ok=True)
                cutout = self._asset_record(
                    AssetKind.DERIVED,
                    relative,
                    destination,
                    self.engine.inspect(destination),
                    None,
                    operation_hash,
                )
            except Exception:
                _remove_files(new_paths)
                raise
            layer: LayerRecord | None = None
            if add_as_layer:
                layer = LayerRecord(
                    id=self.id_provider("lyr"),
                    name=f"{(source.source_name or 'Subject')[:121]} cutout",
                    asset_id=cutout.id,
                    edits=LayerEdits(
                        source_asset_id=source.id,
                        mask=SelectionLayerMask(selection_id=selection.id),
                    ),
                )
                manifest.layers.append(layer)
            parameters = (
                selection.parameters
                | cutout_parameters
                | {
                    "requested_method": selection.requested_method.value,
                    "resolved_method": selection.resolved_method.value,
                    "execution_policy": selection.execution_policy.value,
                    "runtime_profile": selection.runtime_profile,
                    "execution_provider": selection.execution_provider,
                    "cpu_fallback": selection.cpu_fallback,
                    "fallback_reason": selection.fallback_reason,
                    "local_inference": True,
                    "add_as_layer": add_as_layer,
                }
            )
            operation = self._operation(
                "background_remove",
                [selection.id, *([layer.id] if layer else [])],
                [source.id, mask_asset.id],
                [*([mask_asset.id] if selection_id is None else []), cutout.id],
                parameters,
                warnings,
                engine_name=engine_name,
                engine_version=engine_version,
                deterministic=deterministic,
            )
            manifest.assets.append(cutout)
            manifest.operations.append(operation)
            try:
                self._commit(project_dir, manifest)
            except Exception:
                _remove_files(new_paths)
                raise
            return BackgroundRemovalCommit(
                manifest, selection, mask_asset, cutout, layer, operation, warnings
            )

    def _build_selection(
        self,
        project_dir: Path,
        manifest: ProjectManifest,
        source: AssetRecord,
        method: SelectionMethod,
        execution_policy: ExecutionPolicy,
        background_color: str | None,
        tolerance_percent: float,
        feather_radius: float,
    ) -> _SelectionBuild:
        if len(manifest.assets) >= MAX_ASSETS:
            raise invalid("The project has reached its 1,024-asset limit.")
        if not 0 <= tolerance_percent <= 25:
            raise invalid("tolerance_percent must be between 0 and 25.")
        if not 0 <= feather_radius <= 10:
            raise invalid("feather_radius must be between 0 and 10 pixels.")
        parsed_background = _parse_rgb(background_color) if background_color else None
        source_path = self._asset_path(project_dir, source.path)
        stage = self._stage_path(project_dir, ".png")
        started = perf_counter()
        resolved = method
        runtime_result: RuntimeSelectionResult | None = None
        warnings: list[str] = []
        border_reason: str | None = None
        try:
            if method in {SelectionMethod.AUTO, SelectionMethod.BORDER}:
                candidate, border_ratio = self._border_candidate(
                    source_path,
                    source.width,
                    source.height,
                    tolerance_percent,
                    parsed_background,
                )
                if candidate is not None and border_ratio >= 0.90:
                    self.engine.selection_mask_border(
                        source_path, stage, candidate, tolerance_percent, feather_radius
                    )
                    coverage, _ = self.engine.selection_metrics(stage)
                    if 0.05 <= coverage <= 0.95:
                        resolved = SelectionMethod.BORDER
                    else:
                        border_reason = "foreground_coverage_out_of_range"
                        stage.unlink(missing_ok=True)
                else:
                    border_reason = "border_not_uniform"
                if method is SelectionMethod.BORDER and resolved is not SelectionMethod.BORDER:
                    raise selection_failed(
                        "The image border is not suitable for deterministic background removal.",
                        "Use method=auto or method=local_model.",
                    )
            if resolved is not SelectionMethod.BORDER:
                raw = self._stage_path(project_dir, ".png")
                try:
                    runtime_result = self.background_runtime.select_mask(
                        source_path, raw, execution_policy
                    )
                    self.engine.refine_selection_mask(raw, stage, feather_radius)
                finally:
                    raw.unlink(missing_ok=True)
                resolved = SelectionMethod.LOCAL_MODEL
                warnings.extend(runtime_result.warnings)

            coverage, bounds_tuple = self.engine.selection_metrics(stage)
            if not 0.05 <= coverage <= 0.95:
                raise selection_failed(
                    "The foreground selection coverage is outside the safe 5-95% range."
                )
            info = self.engine.inspect(stage)
            if info.format.upper() != "PNG" or (info.width, info.height) != (
                source.width,
                source.height,
            ):
                raise selection_failed("The selection mask failed output validation.")

            elapsed = max(0, round((perf_counter() - started) * 1000))
            if resolved is SelectionMethod.BORDER:
                runtime_profile = "imagemagick"
                execution_provider = None
            else:
                if runtime_result is None:
                    raise selection_failed("The local selection runtime returned no result.")
                runtime_profile = runtime_result.runtime_profile
                execution_provider = runtime_result.execution_provider
            cpu_fallback = False if runtime_result is None else runtime_result.cpu_fallback
            fallback_reason = None if runtime_result is None else runtime_result.fallback_reason
            model_id = None if runtime_result is None else BACKGROUND_MODEL_ID
            model_sha256 = None if runtime_result is None else runtime_result.model_sha256
            parameters: dict[str, Any] = {
                "background_color": background_color,
                "tolerance_percent": tolerance_percent,
                "feather_radius": feather_radius,
                "border_match_ratio": (
                    border_ratio
                    if method in {SelectionMethod.AUTO, SelectionMethod.BORDER}
                    else None
                ),
                "border_fallback_reason": border_reason,
            }
            operation_hash = sha256_json(
                {
                    "input_sha256": source.sha256,
                    "operation": "object_select",
                    "requested_method": method.value,
                    "resolved_method": resolved.value,
                    "parameters": parameters,
                    "engine": runtime_profile,
                    "engine_version": (
                        self.engine.version
                        if runtime_result is None
                        else runtime_result.model_sha256
                    ),
                }
            )
            relative = f"assets/derived/{operation_hash}.png"
            destination = project_dir / relative
            new_paths: list[Path] = []
            if not destination.exists():
                os.replace(stage, destination)
                new_paths.append(destination)
            try:
                mask = self._asset_record(
                    AssetKind.DERIVED,
                    relative,
                    destination,
                    self.engine.inspect(destination),
                    None,
                    operation_hash,
                    role=AssetRole.SELECTION_MASK,
                )
                x, y, width, height = bounds_tuple
                selection = SelectionRecord(
                    id=self.id_provider("sel"),
                    source_asset_id=source.id,
                    mask_asset_id=mask.id,
                    requested_method=method,
                    resolved_method=resolved,
                    execution_policy=execution_policy,
                    runtime_profile=runtime_profile,
                    execution_provider=execution_provider,
                    cpu_fallback=cpu_fallback,
                    fallback_reason=fallback_reason,
                    model_id=model_id,
                    model_sha256=model_sha256,
                    elapsed_ms=elapsed,
                    bounds=SelectionBounds(x=x, y=y, width=width, height=height),
                    coverage_ratio=coverage,
                    parameters=parameters,
                    created_at=self.time_provider(),
                )
                engine_name = "ImageMagick" if runtime_result is None else "rembg"
                engine_version = (
                    self.engine.version
                    if runtime_result is None
                    else f"2.0.77/{runtime_result.model_sha256[:12]}"
                )
                return _SelectionBuild(
                    selection,
                    mask,
                    new_paths,
                    warnings,
                    engine_name,
                    engine_version,
                    runtime_result is None,
                )
            except Exception:
                _remove_files(new_paths)
                raise
        finally:
            stage.unlink(missing_ok=True)

    def _border_candidate(
        self,
        source: Path,
        width: int,
        height: int,
        tolerance_percent: float,
        explicit: tuple[int, int, int] | None,
    ) -> tuple[tuple[int, int, int] | None, float]:
        corners = [(0, 0), (width - 1, 0), (0, height - 1), (width - 1, height - 1)]
        corner_colors = self.engine.pixel_colors(source, corners)
        tolerance = round(tolerance_percent * 2.55)
        candidate = explicit
        if candidate is not None:
            agreeing_corners = sum(
                _colors_close(candidate, color, tolerance) for color in corner_colors
            )
            if agreeing_corners < 3:
                return None, 0.0
        if candidate is None:
            agreeing: list[tuple[int, int, int]] = []
            for color in corner_colors:
                cluster = [item for item in corner_colors if _colors_close(color, item, tolerance)]
                if len(cluster) >= 3:
                    agreeing = cluster
                    break
            if not agreeing:
                return None, 0.0
            candidate = (
                round(median(item[0] for item in agreeing)),
                round(median(item[1] for item in agreeing)),
                round(median(item[2] for item in agreeing)),
            )
        coordinates = _perimeter_samples(width, height, 64)
        samples = self.engine.pixel_colors(source, coordinates)
        matching = sum(_colors_close(candidate, color, tolerance) for color in samples)
        return candidate, matching / len(samples)

    def render_preview(
        self,
        workspace_id: str,
        project_path: str,
        max_dimension: int,
    ) -> tuple[ProjectManifest, Path, str]:
        if not 64 <= max_dimension <= 4096:
            raise invalid("Preview max_dimension must be between 64 and 4,096.")
        project_dir = self._project_dir(workspace_id, project_path, must_exist=True)
        manifest = self._load(project_dir)
        output = project_dir / "previews" / f"preview-r{manifest.revision}.png"
        stage = self._stage_path(project_dir, ".png")
        try:
            with TemporaryDirectory(prefix="preview-", dir=project_dir / ".staging") as temporary:
                self.engine.render(
                    manifest.canvas.width,
                    manifest.canvas.height,
                    manifest.canvas.background,
                    self._render_layers(project_dir, manifest, Path(temporary)),
                    stage,
                    preview_max=max_dimension,
                )
            os.replace(stage, output)
        finally:
            stage.unlink(missing_ok=True)
        return manifest, output, sha256_file(output)

    def check_safe_zone(
        self,
        workspace_id: str,
        project_path: str,
        max_dimension: int,
        margin_pixels: int | None = None,
        critical_layer_ids: list[str] | None = None,
    ) -> tuple[ProjectManifest, Path, str, dict[str, Any]]:
        """Render a safe-zone guide and conservatively check designated critical layers."""
        if not 64 <= max_dimension <= 4096:
            raise invalid("Safe-zone preview max_dimension must be between 64 and 4,096.")
        project_dir = self._project_dir(workspace_id, project_path, must_exist=True)
        manifest = self._load(project_dir)
        resolved_margins = resolve_safe_zone_margins(
            manifest.canvas.width, manifest.canvas.height, margin_pixels
        )
        margin_source = "scaled_reference_template" if margin_pixels is None else "explicit_pixels"

        requested_ids = critical_layer_ids or []
        if len(requested_ids) > MAX_LAYERS:
            raise invalid("Safe-zone checks cannot include more than 256 critical layers.")
        if len(set(requested_ids)) != len(requested_ids):
            raise invalid("Safe-zone critical_layer_ids must be unique.")

        safe_left = resolved_margins["left"]
        safe_top = resolved_margins["top"]
        safe_right = manifest.canvas.width - resolved_margins["right"]
        safe_bottom = manifest.canvas.height - resolved_margins["bottom"]
        checked_layers: list[dict[str, Any]] = []
        violations: list[dict[str, Any]] = []
        for layer_id in requested_ids:
            layer = self._find_layer(manifest, layer_id)
            if not layer.visible or layer.opacity <= 0:
                raise invalid(f"Critical layer {layer.id} must be visible with positive opacity.")
            asset = self._find_asset(manifest, layer.asset_id)
            bounds = {
                "x": layer.x,
                "y": layer.y,
                "width": asset.width,
                "height": asset.height,
            }
            overflow = {
                "left": max(0, safe_left - layer.x),
                "top": max(0, safe_top - layer.y),
                "right": max(0, layer.x + asset.width - safe_right),
                "bottom": max(0, layer.y + asset.height - safe_bottom),
            }
            item = {
                "layer_id": layer.id,
                "name": layer.name,
                "asset_id": asset.id,
                "bounds": bounds,
                "inside_safe_zone": not any(overflow.values()),
            }
            checked_layers.append(item)
            if any(overflow.values()):
                violations.append({**item, "overflow_pixels": overflow})

        output = (
            project_dir
            / "previews"
            / (
                f"safe-zone-r{manifest.revision}"
                f"-t{resolved_margins['top']}-r{resolved_margins['right']}"
                f"-b{resolved_margins['bottom']}-l{resolved_margins['left']}.png"
            )
        )
        stage = self._stage_path(project_dir, ".png")
        try:
            with TemporaryDirectory(prefix="preview-", dir=project_dir / ".staging") as temporary:
                self.engine.render(
                    manifest.canvas.width,
                    manifest.canvas.height,
                    manifest.canvas.background,
                    self._render_layers(project_dir, manifest, Path(temporary)),
                    stage,
                    preview_max=max_dimension,
                    safe_zone_margins=(
                        resolved_margins["top"],
                        resolved_margins["right"],
                        resolved_margins["bottom"],
                        resolved_margins["left"],
                    ),
                )
            os.replace(stage, output)
        finally:
            stage.unlink(missing_ok=True)

        result = {
            "status": "fail" if violations else "review_required",
            "geometry_passed": not violations,
            "safe_zone": {
                "bounds": {
                    "x": safe_left,
                    "y": safe_top,
                    "width": safe_right - safe_left,
                    "height": safe_bottom - safe_top,
                },
                "margins": resolved_margins,
                "margin_source": margin_source,
                "reference_template": {
                    "width": SAFE_ZONE_REFERENCE_WIDTH,
                    "height": SAFE_ZONE_REFERENCE_HEIGHT,
                    "margins": {
                        "top": SAFE_ZONE_REFERENCE_TOP,
                        "right": SAFE_ZONE_REFERENCE_RIGHT,
                        "bottom": SAFE_ZONE_REFERENCE_BOTTOM,
                        "left": SAFE_ZONE_REFERENCE_LEFT,
                    },
                },
            },
            "critical_layers_checked": checked_layers,
            "violations": violations,
            "visual_review_required": True,
            "review_instructions": [
                "Open the overlay preview and confirm that all text, logos, faces, prices, "
                "and calls to action stay inside the clear inner area.",
                "Backgrounds and intentional full-bleed decoration may extend through the "
                "red perimeter.",
                "A geometry pass is not a semantic approval; flattened raster content still "
                "requires visual review.",
            ],
        }
        return manifest, output, sha256_file(output), result

    def export(
        self,
        workspace_id: str,
        project_path: str,
        output_path: str,
        image_format: ImageFormat,
        expected_revision: int,
        overwrite: bool,
        *,
        quality: int | None = None,
        background: str | None = None,
        metadata_policy: MetadataPolicy = MetadataPolicy.STRIP,
        include_safe_zone_guides: bool = True,
        safe_zone_margin_pixels: int | None = None,
        include_layer_inspection: bool = True,
    ) -> tuple[ProjectManifest, ExportRecord]:
        project_dir = self._project_dir(workspace_id, project_path, must_exist=True)
        output = self.registry.resolve(workspace_id, output_path, must_exist=False)
        root = self.registry.root(workspace_id)
        parts = output.relative_to(root).parts
        if any(
            directory.casefold().endswith(".image-work")
            and child.casefold() in {"assets", ".staging"}
            for directory, child in zip(parts, parts[1:], strict=False)
        ):
            raise invalid(
                "Choose a delivery path outside the project's immutable assets and staging."
            )
        expected_suffixes = {
            ImageFormat.PNG: {".png"},
            ImageFormat.JPEG: {".jpg", ".jpeg"},
            ImageFormat.PSD: {".psd"},
        }[image_format]
        if output.suffix.casefold() not in expected_suffixes:
            raise invalid(f"{image_format.value} export path has the wrong extension.")
        if output.exists() and not overwrite:
            raise conflict("The export already exists; set overwrite to true to replace it.")
        if image_format is ImageFormat.JPEG:
            if quality is None or not 1 <= quality <= 100:
                raise invalid("JPEG quality must be between 1 and 100.")
            background = _validate_color(background or "", False)
        if image_format is ImageFormat.PSD and metadata_policy is not MetadataPolicy.STRIP:
            raise invalid("PSD export only supports metadata_policy=strip.")
        output.parent.mkdir(parents=True, exist_ok=True)
        export_id = self.id_provider("exp")
        with self._lock(project_dir), self._delivery_lock(output):
            manifest = self._load(project_dir)
            self._expect_revision(manifest, expected_revision)
            if output.exists() and not overwrite:
                raise conflict("The export already exists; explicit overwrite is required.")
            with TemporaryDirectory(prefix=".image-export-", dir=output.parent) as temporary:
                directory = Path(temporary)
                stage = directory / f"delivery{output.suffix.casefold()}"
                parameters: dict[str, Any] = {
                    "quality": quality,
                    "chroma_subsampling": "4:2:0" if image_format is ImageFormat.JPEG else None,
                    "background": background,
                    "metadata_policy": metadata_policy.value,
                }
                inspection_pointer = None
                inspection_revision = None
                if image_format is ImageFormat.PSD:
                    sources = self._psd_layers(project_dir, manifest)
                    merged = None
                    if any(layer.editable_source or layer.shadow for layer in sources):
                        merged = directory / "merged.png"
                        self.engine.render(
                            manifest.canvas.width,
                            manifest.canvas.height,
                            manifest.canvas.background,
                            self._render_layers(project_dir, manifest, directory),
                            merged,
                        )
                    psd_result = self.psd_exporter.export(
                        stage,
                        manifest.canvas.width,
                        manifest.canvas.height,
                        manifest.canvas.background,
                        sources,
                        include_safe_zone_guides=include_safe_zone_guides,
                        safe_zone_margin_pixels=safe_zone_margin_pixels,
                        merged_preview=merged,
                    )
                    digest = sha256_file(stage)
                    inspection, inspection_pointer = self._stage_psd_inspection(
                        root,
                        output,
                        manifest,
                        sources,
                        export_id,
                        digest,
                        include_layer_inspection,
                        merged,
                    )
                    inspection_revision = inspection.get("revision_id")
                    parameters.update(
                        {
                            "layered": True,
                            "layer_count": len(manifest.layers),
                            "backend": psd_result.backend,
                            "validation": psd_result.validation,
                            "native_fallback_from": psd_result.fallback_from,
                            "layer_inspection": inspection,
                            "warnings": list(psd_result.warnings),
                            "safe_zone_guides": [
                                {
                                    "position_pixels": position / 32,
                                    "orientation": "horizontal" if direction else "vertical",
                                }
                                for position, direction in psd_result.guides
                            ],
                        }
                    )
                else:
                    self.engine.render(
                        manifest.canvas.width,
                        manifest.canvas.height,
                        manifest.canvas.background,
                        self._render_layers(project_dir, manifest, directory),
                        stage,
                        jpeg_quality=quality if image_format is ImageFormat.JPEG else None,
                        jpeg_background=background,
                        metadata_strip=metadata_policy is MetadataPolicy.STRIP,
                    )
                    digest = sha256_file(stage)
                history = self._history(manifest)
                snapshot_id = (
                    history.timeline[history.cursor]
                    if image_format is not ImageFormat.JPEG
                    else None
                )
                record = ExportRecord(
                    id=export_id,
                    format=image_format,
                    path=relative_to_root(output, root),
                    sha256=digest,
                    width=manifest.canvas.width,
                    height=manifest.canvas.height,
                    parameters=parameters,
                    created_at=self.time_provider(),
                    source_revision=manifest.revision if snapshot_id is not None else None,
                    snapshot_id=snapshot_id,
                )
                operation = self._operation(
                    f"export_{image_format.value.casefold()}",
                    [manifest.project_id],
                    [layer.asset_id for layer in manifest.layers],
                    [],
                    record.parameters,
                )
                manifest.exports.append(record)
                manifest.operations.append(operation)
                with self._publish_delivery(
                    stage, output, overwrite, inspection_pointer, inspection_revision
                ):
                    self._commit(project_dir, manifest)
                return manifest, record

    def _stage_psd_inspection(
        self,
        root: Path,
        output: Path,
        manifest: ProjectManifest,
        sources: list[PsdLayerSource],
        export_id: str,
        digest: str,
        include_inspection: bool,
        merged: Path | None,
    ) -> tuple[dict[str, Any], Path | None]:
        bundle = inspection_directory(output)
        status = {"status": "unavailable" if include_inspection else "disabled"}
        current = bundle / "current.json"
        if not include_inspection and not bundle.exists():
            return status, None
        try:
            if bundle.resolve() != bundle or current.resolve() != current:
                raise invalid("The PSD inspection directory or pointer must not be a symlink.")
            bundle.mkdir(exist_ok=True)
        except OSError:
            return status, None
        if not include_inspection:
            return status, current
        try:
            revision = build_inspection(
                bundle, manifest, sources, export_id, digest, merged_preview=merged
            )
        except (OSError, ValueError, Image.DecompressionBombError):
            return status, current
        return {
            "status": "ready",
            "schema_version": 1,
            "revision_id": revision,
            "manifest_path": relative_to_root(bundle / revision / "manifest.json", root),
            "preview_path": relative_to_root(bundle / revision / "preview.png", root),
            "pick_map_path": relative_to_root(bundle / revision / "pick-map.u16.gz", root),
        }, current

    @contextmanager
    def _publish_delivery(
        self,
        stage: Path,
        output: Path,
        overwrite: bool,
        inspection_pointer: Path | None,
        inspection_revision: str | None,
    ) -> Iterator[None]:
        backup = stage.parent / "previous-delivery"
        if overwrite and output.exists():
            shutil.copyfile(output, backup)
        previous_pointer = stage.parent / "previous-inspection"
        if inspection_pointer is not None and inspection_pointer.exists():
            shutil.copyfile(inspection_pointer, previous_pointer)
        self._commit_export_file(stage, output, overwrite)
        try:
            if inspection_pointer is not None:
                if inspection_revision is None:
                    inspection_pointer.unlink(missing_ok=True)
                else:
                    publish_inspection(inspection_pointer.parent, inspection_revision)
            yield
        except Exception:
            if backup.exists():
                os.replace(backup, output)
            else:
                output.unlink(missing_ok=True)
            if inspection_pointer is not None:
                if previous_pointer.exists():
                    os.replace(previous_pointer, inspection_pointer)
                else:
                    inspection_pointer.unlink(missing_ok=True)
            raise

    @contextmanager
    def _delivery_lock(self, output: Path) -> Iterator[None]:
        locks = output.parent / ".image-editor-locks"
        if locks.resolve() != locks:
            raise invalid("The workspace export lock directory must not be a symlink.")
        locks.mkdir(exist_ok=True)
        lock_path = locks / (sha256_json(os.path.normcase(str(output))) + ".lock")
        if lock_path.resolve() != lock_path:
            raise invalid("The workspace export lock must not be a symlink.")
        try:
            with FileLock(str(lock_path), timeout=30):
                yield
        except Timeout as exc:
            raise conflict("Another export is publishing to the same destination.") from exc

    def _asset_record(
        self,
        kind: AssetKind,
        relative: str,
        path: Path,
        info: ImageInfo,
        source_name: str | None,
        operation_hash: str | None = None,
        warnings: list[str] | None = None,
        ai_provenance: AIProvenance | None = None,
        role: AssetRole = AssetRole.IMAGE,
    ) -> AssetRecord:
        normalized_format = ImageFormat.PNG if info.format.upper() == "PNG" else ImageFormat.JPEG
        return AssetRecord(
            id=self.id_provider("ast"),
            kind=kind,
            role=role,
            path=relative,
            sha256=sha256_file(path),
            format=normalized_format,
            mime_type="image/png" if normalized_format is ImageFormat.PNG else "image/jpeg",
            width=info.width,
            height=info.height,
            bit_depth=info.depth,
            has_alpha=info.has_alpha,
            color_space=info.colorspace,
            has_icc_profile=info.has_icc_profile,
            source_name=source_name,
            operation_hash=operation_hash,
            created_at=self.time_provider(),
            warnings=warnings or [],
            ai_provenance=ai_provenance,
        )

    def _operation(
        self,
        operation_type: str,
        targets: list[str],
        inputs: list[str],
        outputs: list[str],
        parameters: dict[str, Any],
        warnings: list[str] | None = None,
        *,
        engine_name: str | None = None,
        engine_version: str | None = None,
        deterministic: bool = True,
    ) -> OperationRecord:
        project_operation = operation_type in {
            "layer_add",
            "layer_edit",
            "layer_duplicate",
            "layer_remove",
            "composite_overlay",
            "transform_position",
        } or operation_type.startswith("project_")
        return OperationRecord(
            id=self.id_provider("op"),
            type=operation_type,
            target_ids=targets,
            input_asset_ids=inputs,
            output_asset_ids=outputs,
            parameters=parameters,
            engine=engine_name or ("project" if project_operation else "ImageMagick"),
            engine_version=engine_version or ("1" if project_operation else self.engine.version),
            deterministic=deterministic,
            created_at=self.time_provider(),
            warnings=warnings or [],
        )

    def _commit(self, project_dir: Path, manifest: ProjectManifest) -> None:
        history = self._history(manifest)
        snapshot, key = self._snapshot(manifest)
        if key != history.timeline[history.cursor]:
            history.snapshots.setdefault(key, snapshot)
            history.timeline = [*history.timeline[: history.cursor + 1], key]
            history.cursor = len(history.timeline) - 1
        manifest.schema_version = SCHEMA_VERSION
        manifest.plugin_version = PLUGIN_VERSION
        manifest.revision += 1
        manifest.updated_at = self.time_provider()
        validated = ProjectManifest.model_validate(manifest.model_dump(mode="python"))
        atomic_write_json(project_dir / MANIFEST_NAME, validated.model_dump(mode="json"))

    @staticmethod
    def _snapshot(manifest: ProjectManifest) -> tuple[DocumentSnapshot, str]:
        state = DocumentSnapshot(
            name=manifest.name, canvas=manifest.canvas, layers=manifest.layers
        ).model_copy(deep=True)
        return state, sha256_json(state.model_dump(mode="json"))

    @classmethod
    def _history(cls, manifest: ProjectManifest) -> EditHistory:
        if manifest.edit_history is None:
            snapshot, key = cls._snapshot(manifest)
            manifest.edit_history = EditHistory(snapshots={key: snapshot}, timeline=[key])
        return manifest.edit_history

    def _project_dir(self, workspace_id: str, project_path: str, *, must_exist: bool) -> Path:
        if not project_path.endswith(".image-work"):
            raise invalid("project_path must end with .image-work.")
        path = self.registry.resolve(workspace_id, project_path, must_exist=must_exist)
        if must_exist and not path.is_dir():
            raise not_found("The project directory does not exist.")
        return path

    @classmethod
    def _load(cls, project_dir: Path) -> ProjectManifest:
        manifest_path = project_dir / MANIFEST_NAME
        try:
            manifest = ProjectManifest.model_validate_json(
                manifest_path.read_text(encoding="utf-8")
            )
            history = cls._history(manifest)
            current = history.snapshots[history.timeline[history.cursor]]
            if (current.name, current.canvas, current.layers) != (
                manifest.name,
                manifest.canvas,
                manifest.layers,
            ):
                raise ValueError("The active document does not match its history entry")
            return manifest
        except FileNotFoundError as exc:
            raise not_found("The project manifest does not exist.") from exc
        except ValueError as exc:
            raise EditorError(
                "PROJECT_INVALID",
                "The project manifest is invalid.",
                False,
                ("Run project_validate or restore a known-good manifest.",),
            ) from exc

    @staticmethod
    def _expect_revision(manifest: ProjectManifest, expected: int) -> None:
        if manifest.revision != expected:
            raise conflict(
                f"Expected revision {expected}, but the project is at revision {manifest.revision}."
            )

    @staticmethod
    def _find_asset(manifest: ProjectManifest, asset_id: str) -> AssetRecord:
        asset = next((item for item in manifest.assets if item.id == asset_id), None)
        if asset is None:
            raise not_found("The requested asset does not exist.")
        return asset

    @staticmethod
    def _find_selection(manifest: ProjectManifest, selection_id: str) -> SelectionRecord:
        selection = next(
            (item for item in manifest.selections if item.id == selection_id),
            None,
        )
        if selection is None:
            raise not_found("The requested selection does not exist.")
        return selection

    @staticmethod
    def _find_layer(manifest: ProjectManifest, layer_id: str) -> LayerRecord:
        layer = next((item for item in manifest.layers if item.id == layer_id), None)
        if layer is None:
            raise not_found("The requested layer does not exist.")
        return layer

    @staticmethod
    def _find_conversation(manifest: ProjectManifest, conversation_id: str) -> AIConversationRecord:
        conversation = next(
            (item for item in manifest.ai_conversations if item.id == conversation_id),
            None,
        )
        if conversation is None:
            raise not_found("The requested AI conversation does not exist.")
        return conversation

    def _require_layer_target(
        self, manifest: ProjectManifest, target_id: str | None
    ) -> LayerRecord:
        if target_id is None:
            raise invalid("A layer target requires target_id.")
        return self._find_layer(manifest, target_id)

    @staticmethod
    def _asset_path(project_dir: Path, relative: str) -> Path:
        assets_root = project_dir / "assets"
        try:
            candidate = project_dir.joinpath(*Path(relative).parts).resolve(strict=True)
        except FileNotFoundError as exc:
            raise not_found("The asset file does not exist.") from exc
        try:
            candidate.relative_to(assets_root)
        except ValueError as exc:
            raise EditorError("PATH_OUTSIDE_PROJECT", "An asset path escapes the project.") from exc
        if not candidate.is_file():
            raise not_found("The asset file does not exist.")
        return candidate

    def _render_layers(
        self, project_dir: Path, manifest: ProjectManifest, staging: Path
    ) -> list[tuple[Path, int, int, float]]:
        result = []
        for layer in manifest.layers:
            if not layer.visible:
                continue
            asset = self._find_asset(manifest, layer.asset_id)
            source = self._asset_path(project_dir, asset.path)
            x, y = layer.x, layer.y
            shadow = layer.edits.shadow if layer.edits is not None else None
            if shadow is not None and shadow.enabled and shadow.opacity > 0:
                styled = staging / f"{layer.id}-shadow.png"
                dx, dy = render_shadow(source, styled, shadow)
                source = styled
                x, y = x + dx, y + dy
            result.append((source, x, y, layer.opacity))
        return result

    def _psd_layers(self, project_dir: Path, manifest: ProjectManifest) -> list[PsdLayerSource]:
        result = []
        producers = self._legacy_edit_producers(manifest)
        for layer in manifest.layers:
            asset = self._find_asset(manifest, layer.asset_id)
            edits = self._layer_edits(manifest, layer, producers)
            base = self._find_asset(manifest, edits.source_asset_id)
            base_text = self._recover_text_content(project_dir, manifest, base, set())
            editable_source = None
            if (
                edits.mask is not None
                or edits.adjustments
                or any(isinstance(step, RotateEdit) for step in edits.transforms)
                or (edits.transforms and base_text is None and base.vector_content is None)
            ):
                geometry = resolve_geometry((base.width, base.height), edits.transforms)
                if geometry.size != (asset.width, asset.height):
                    raise unsupported(f"Layer {layer.name} has inconsistent editable geometry.")
                selection = self._selection_path(project_dir, manifest, edits)
                editable_source = PsdEditSource(
                    source=str(self._asset_path(project_dir, base.path)),
                    geometry=geometry,
                    mask=edits.mask.model_dump(mode="json") if edits.mask is not None else None,
                    selection_source=str(selection) if selection is not None else None,
                    adjustments=[item.model_dump(mode="json") for item in edits.adjustments],
                    text_content=base_text.model_dump(mode="json") if base_text else None,
                    vector_content=base.vector_content.model_dump(mode="json")
                    if base.vector_content
                    else None,
                    text_atlas_source=self._atlas_path(project_dir, manifest, base_text),
                )
            content = (
                None
                if editable_source
                else self._recover_text_content(project_dir, manifest, asset, set())
            )
            vector = None if editable_source else asset.vector_content
            result.append(
                PsdLayerSource(
                    source=self._asset_path(project_dir, asset.path),
                    name=layer.name,
                    x=layer.x,
                    y=layer.y,
                    opacity=layer.opacity,
                    visible=layer.visible,
                    text_content=content.model_dump(mode="json") if content else None,
                    text_atlas_source=self._atlas_path(project_dir, manifest, content),
                    vector_content=vector.model_dump(mode="json") if vector else None,
                    vector_source=next(
                        (
                            str(self._asset_path(project_dir, candidate.path))
                            for candidate in manifest.assets
                            if vector is not None
                            and candidate.vector_content is not None
                            and candidate.vector_content.options == vector.options
                            and candidate.vector_content.scale_x == 1
                            and candidate.vector_content.scale_y == 1
                            and candidate.vector_content.offset_x == 0
                            and candidate.vector_content.offset_y == 0
                        ),
                        None,
                    ),
                    editable_source=editable_source,
                    shadow=edits.shadow.model_dump(mode="json")
                    if edits.shadow is not None
                    else None,
                )
            )
        return result

    def _atlas_path(
        self, project_dir: Path, manifest: ProjectManifest, content: TextAssetContent | None
    ) -> str | None:
        if content is None or content.atlas_asset_id is None:
            return None
        atlas = self._find_asset(manifest, content.atlas_asset_id)
        return str(self._asset_path(project_dir, atlas.path))

    def _recover_text_content(
        self, project_dir: Path, manifest: ProjectManifest, asset: AssetRecord, seen: set[str]
    ) -> TextAssetContent | None:
        """Recover pre-1.4 text only when its original render can be reproduced exactly."""
        if asset.text_content is not None:
            return asset.text_content
        if asset.id in seen or len(seen) >= 256:
            raise invalid("Asset operation history is cyclic or too deep to recover text identity.")
        seen = seen | {asset.id}
        operation = next(
            (item for item in reversed(manifest.operations) if asset.id in item.output_asset_ids),
            None,
        )
        if operation is None:
            return None
        if operation.type == "text_layer_create":
            options = RichTextLayerOptions.model_validate(operation.parameters["text"])
            stage = self._stage_path(project_dir, ".png")
            try:
                rendered = self.text_renderer.render(options, stage)
                if sha256_file(stage) != asset.sha256:
                    raise EditorError(
                        "UNSUPPORTED_FEATURE",
                        "Legacy text cannot be reconstructed with the currently installed fonts.",
                        False,
                        ("Restore the original font files before exporting editable text.",),
                    )
                return rendered.content
            finally:
                stage.unlink(missing_ok=True)
        if operation.type not in {"transform_crop", "transform_resize"}:
            return None
        index = operation.output_asset_ids.index(asset.id)
        if index >= len(operation.input_asset_ids):
            raise invalid("Text transform history is missing its source asset.")
        source = self._find_asset(manifest, operation.input_asset_ids[index])
        original = self._recover_text_content(project_dir, manifest, source, seen)
        if original is None:
            return None
        content = original.model_copy(deep=True)
        if operation.type == "transform_crop":
            content.offset_x -= operation.parameters["x"]
            content.offset_y -= operation.parameters["y"]
        else:
            factor_x, factor_y = asset.width / source.width, asset.height / source.height
            content.scale_x *= factor_x
            content.scale_y *= factor_y
            content.offset_x *= factor_x
            content.offset_y *= factor_y
        return content

    @contextmanager
    def _lock(self, project_dir: Path) -> Iterator[None]:
        lock = FileLock(project_dir / ".project.lock", timeout=10)
        try:
            lock.acquire()
        except Timeout as exc:
            raise EditorError(
                "PROJECT_BUSY", "The project is locked by another operation.", True
            ) from exc
        try:
            yield
        finally:
            lock.release()

    def _stage_path(self, project_dir: Path, suffix: str) -> Path:
        return project_dir / ".staging" / f"{self.id_provider('tmp')}{suffix}"

    @staticmethod
    def _commit_export_file(stage: Path, output: Path, overwrite: bool) -> None:
        if overwrite:
            os.replace(stage, output)
            return
        try:
            if os.name == "nt":
                os.rename(stage, output)
                return
            os.link(stage, output)
        except FileExistsError as exc:
            raise conflict("The export already exists; explicit overwrite is required.") from exc
        stage.unlink()


def _validate_color(value: str, allow_transparent: bool) -> str:
    if allow_transparent and value == "transparent":
        return value
    lowered = value.casefold()
    named = {"black", "white", "red", "green", "blue", "gray", "grey"}
    if lowered in named:
        return lowered
    if len(value) in {4, 7} and value.startswith("#"):
        try:
            int(value[1:], 16)
        except ValueError:
            pass
        else:
            return value
    raise invalid("Background must be a supported color name or #RGB/#RRGGBB.")


def _safe_provider_parameters(value: dict[str, Any]) -> dict[str, Any]:
    safe: dict[str, Any] = {}
    for key, item in value.items():
        if key.casefold() in {"api_key", "authorization", "credentials", "token"}:
            continue
        is_scalar = item is None or isinstance(item, (str, int, float, bool))
        is_safe_list = isinstance(item, list) and all(
            nested is None or isinstance(nested, (str, int, float, bool)) for nested in item
        )
        is_safe_dict = isinstance(item, dict) and all(
            isinstance(nested_key, str)
            and (nested_value is None or isinstance(nested_value, (str, int, float, bool)))
            for nested_key, nested_value in item.items()
        )
        if is_scalar or is_safe_list or is_safe_dict:
            safe[key] = item
    return safe


def _remove_files(paths: list[Path]) -> None:
    for path in paths:
        path.unlink(missing_ok=True)


def _parse_rgb(value: str) -> tuple[int, int, int]:
    normalized = _validate_color(value, False)
    named = {
        "black": (0, 0, 0),
        "white": (255, 255, 255),
        "red": (255, 0, 0),
        "green": (0, 128, 0),
        "blue": (0, 0, 255),
        "gray": (128, 128, 128),
        "grey": (128, 128, 128),
    }
    if normalized in named:
        return named[normalized]
    value_hex = normalized[1:]
    if len(value_hex) == 3:
        value_hex = "".join(character * 2 for character in value_hex)
    return (
        int(value_hex[0:2], 16),
        int(value_hex[2:4], 16),
        int(value_hex[4:6], 16),
    )


def _colors_close(
    left: tuple[int, int, int],
    right: tuple[int, int, int],
    tolerance: int,
) -> bool:
    return max(abs(left[index] - right[index]) for index in range(3)) <= tolerance


def _perimeter_samples(width: int, height: int, target_per_edge: int) -> list[tuple[int, int]]:
    horizontal_count = min(width, target_per_edge)
    vertical_count = min(height, target_per_edge)
    horizontal = {
        round(index * (width - 1) / max(1, horizontal_count - 1))
        for index in range(horizontal_count)
    }
    vertical = {
        round(index * (height - 1) / max(1, vertical_count - 1)) for index in range(vertical_count)
    }
    return list(
        dict.fromkeys(
            [*((x, 0) for x in horizontal), *((x, height - 1) for x in horizontal)]
            + [*((0, y) for y in vertical), *((width - 1, y) for y in vertical)]
        )
    )
