from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from image_editor_plugin.ai_service import AIService
from image_editor_plugin.errors import EditorError
from image_editor_plugin.models import (
    AIImageOptions,
    AIModelId,
    AIProviderId,
    AssetKind,
    LayerDecompositionOptions,
)
from image_editor_plugin.project import ProjectService
from image_editor_plugin.providers.base import ProviderImage, ProviderResult
from image_editor_plugin.providers.registry import ProviderRegistry


class FakeAdapter:
    provider_id = AIProviderId.GOOGLE

    def __init__(self) -> None:
        self.edits: list[dict[str, Any]] = []

    def generate(self, model: AIModelId, prompt: str, options: AIImageOptions) -> ProviderResult:
        return ProviderResult(
            (ProviderImage(b"20x10;icc", "image/png", "generated.png"),),
            request_id="interaction_1",
        )

    def edit(
        self,
        model: AIModelId,
        prompt: str,
        images: list[ProviderImage],
        options: AIImageOptions,
        *,
        mask: ProviderImage | None = None,
        previous_request_id: str | None = None,
    ) -> ProviderResult:
        self.edits.append(
            {
                "model": model,
                "prompt": prompt,
                "images": images,
                "mask": mask,
                "previous_request_id": previous_request_id,
            }
        )
        return ProviderResult(
            (ProviderImage(b"20x10;icc", "image/png", "edited.png"),),
            request_id="interaction_2",
        )

    def decompose(
        self, model: AIModelId, image: ProviderImage, options: dict[str, Any]
    ) -> ProviderResult:
        return ProviderResult(
            tuple(
                ProviderImage(b"20x10;icc", "image/png", f"layer-{i}.png")
                for i in range(options["num_layers"])
            ),
            request_id="provider_1",
            metadata={"seed": 7} if model is AIModelId.QWEN_IMAGE_LAYERED else {},
        )


def test_generation_and_native_conversation_are_persisted(
    service: tuple[ProjectService, str],
) -> None:
    projects, workspace_id = service
    projects.create(workspace_id, "ai.image-work", "AI", 100, 50)
    google = FakeAdapter()
    ai = AIService(projects, ProviderRegistry({AIProviderId.GOOGLE: google}))

    generated = ai.generate(
        workspace_id,
        "ai.image-work",
        AIProviderId.GOOGLE,
        AIModelId.NANO_BANANA_3,
        "Create a campaign image",
        0,
        AIImageOptions(),
        add_as_layers=False,
    )
    assert generated.manifest.revision == 1
    assert generated.assets[0].kind is AssetKind.GENERATED
    assert generated.assets[0].ai_provenance is not None
    assert generated.assets[0].ai_provenance.provider is AIProviderId.GOOGLE
    assert generated.operation.deterministic is False
    assert generated.conversation is not None
    assert generated.conversation.provider_session_id == "interaction_1"

    continued = ai.continue_edit(
        workspace_id,
        "ai.image-work",
        generated.conversation.id,
        "Translate only the headline",
        1,
        AIImageOptions(),
        add_as_layers=True,
    )
    assert continued.manifest.revision == 2
    assert len(continued.conversation.turns) == 2 if continued.conversation else False
    assert continued.layers[0].asset_id == continued.assets[0].id
    assert google.edits[0]["images"] == []
    assert google.edits[0]["previous_request_id"] == "interaction_1"


def test_unsupported_model_operation_fails_before_provider_call(
    service: tuple[ProjectService, str],
) -> None:
    projects, workspace_id = service
    projects.create(workspace_id, "ai.image-work", "AI", 100, 50)
    ai = AIService(projects, ProviderRegistry({}))
    with pytest.raises(EditorError) as caught:
        ai.edit(
            workspace_id,
            "ai.image-work",
            AIProviderId.FAL,
            AIModelId.GROK_IMAGINE,
            "Change it",
            ["ast_missing"],
            0,
            AIImageOptions(),
            mask_asset_id=None,
            add_as_layers=False,
        )
    assert caught.value.code == "UNSUPPORTED_FEATURE"
    assert projects.inspect(workspace_id, "ai.image-work").revision == 0


def test_qwen_decomposition_commits_semantic_layers(
    tmp_path: Any,
    service: tuple[ProjectService, str],
) -> None:
    projects, workspace_id = service
    projects.create(workspace_id, "layers.image-work", "Layers", 100, 50)
    source = tmp_path / "source.png"
    source.write_text("20x10;icc", encoding="ascii")
    manifest, asset, _, _ = projects.import_asset(
        workspace_id, "layers.image-work", "source.png", 0
    )
    fal = FakeAdapter()
    ai = AIService(projects, ProviderRegistry({AIProviderId.FAL: fal}))

    result = ai.decompose_layers(
        workspace_id,
        "layers.image-work",
        asset.id,
        manifest.revision,
        LayerDecompositionOptions(num_layers=2, seed=7),
    )
    assert result.manifest.revision == 2
    assert len(result.assets) == 2
    assert len(result.layers) == 2
    assert result.conversation is None
    assert result.operation.parameters["seed"] == 7


@pytest.mark.parametrize("old_id", ["gpt-image-2", "gemini-3.1-flash-image", "gemini-3-pro-image"])
def test_retired_project_records_remain_readable_but_cannot_resume(
    service: tuple[ProjectService, str], tmp_path: Path, old_id: str
) -> None:
    projects, workspace = service
    project = "old.image-work"
    projects.create(workspace, project, "Old", 100, 50)
    provider = AIProviderId.OPENAI if old_id.startswith("gpt") else AIProviderId.GOOGLE
    adapter = FakeAdapter()
    ai = AIService(projects, ProviderRegistry({provider: adapter}))
    initial = ai.generate(
        workspace, project, provider, None, "Label", 0, AIImageOptions(), add_as_layers=True
    )
    path = tmp_path / project / "manifest.json"
    path.write_text(path.read_text().replace(initial.conversation.model.value, old_id))
    saved = projects.inspect(workspace, project)
    assert saved.assets[0].ai_provenance.model.value == old_id
    assert saved.ai_conversations[0].model.value == old_id
    assert saved.layers[0].asset_id == saved.assets[0].id
    with pytest.raises(EditorError, match="retired"):
        ai.continue_edit(
            workspace,
            project,
            saved.ai_conversations[0].id,
            "Edit",
            1,
            AIImageOptions(),
            add_as_layers=False,
        )
    assert not adapter.edits


def test_decomposition_by_model_can_keep_native_layers_as_assets(
    service: tuple[ProjectService, str], tmp_path: Path
) -> None:
    projects, workspace = service
    project = "native.image-work"
    projects.create(workspace, project, "Layers", 20, 10)
    (tmp_path / "source.png").write_text("20x10;icc")
    _, asset, *_ = projects.import_asset(workspace, project, "source.png", 0)
    ai = AIService(projects, ProviderRegistry({AIProviderId.GOOGLE: FakeAdapter()}))
    result = ai.decompose_layers(
        workspace,
        project,
        asset.id,
        1,
        LayerDecompositionOptions(num_layers=3, add_as_layers=False),
        model=AIModelId.NANO_BANANA_3,
    )
    assert not result.layers and not result.manifest.layers
    assert len(result.assets) == 3 and result.operation.engine == "google"
    assert "guidance_scale" not in result.operation.parameters
    assert result.operation.parameters["num_layers"] == 3
    assert result.conversation is None


@pytest.mark.parametrize(
    ("provider", "model", "options"),
    [
        (AIProviderId.GOOGLE, AIModelId.QWEN_IMAGE_LAYERED, {}),
        (AIProviderId.FAL, AIModelId.NANO_BANANA_3, {}),
        (AIProviderId.GOOGLE, None, {"seed": 5}),
        (AIProviderId.FAL, None, {"thinking_level": "high"}),
    ],
)
def test_invalid_decomposition_options_fail_before_access(
    service, provider, model, options
) -> None:
    projects, workspace = service
    ai = AIService(projects, ProviderRegistry({}))
    with pytest.raises(EditorError) as error:
        ai.decompose_layers(
            workspace,
            "absent.image-work",
            "missing",
            0,
            LayerDecompositionOptions(**options),
            provider=provider,
            model=model,
        )
    assert error.value.code in {"UNSUPPORTED_FEATURE", "INVALID_ARGUMENT"}
