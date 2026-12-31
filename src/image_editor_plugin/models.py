from __future__ import annotations

import re
from datetime import datetime
from enum import StrEnum
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from .constants import (
    DEFAULT_IMAGE_SEARCH_MODEL,
    MAX_ASSETS,
    MAX_DIMENSION,
    MAX_IMAGE_SEARCH_DOMAINS,
    MAX_IMAGE_SEARCH_RESULTS,
    MAX_LAYERS,
    PLUGIN_VERSION,
    SCHEMA_VERSION,
)


class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid", validate_assignment=True)


class AssetKind(StrEnum):
    IMPORTED = "imported"
    DERIVED = "derived"
    GENERATED = "generated"


class AssetRole(StrEnum):
    IMAGE = "image"
    SELECTION_MASK = "selection_mask"


class ImageFormat(StrEnum):
    PNG = "PNG"
    JPEG = "JPEG"
    PSD = "PSD"


class ResizeFilter(StrEnum):
    POINT = "point"
    BOX = "box"
    TRIANGLE = "triangle"
    MITCHELL = "mitchell"
    LANCZOS = "lanczos"


class AspectPolicy(StrEnum):
    EXACT = "exact"
    FIT = "fit"
    FILL = "fill"


class TransformTarget(StrEnum):
    LAYER = "layer"
    DOCUMENT = "document"


class ContentPolicy(StrEnum):
    SCALE_ALL = "scale_all"
    CANVAS_ONLY = "canvas_only"


class MetadataPolicy(StrEnum):
    STRIP = "strip"
    PRESERVE_SAFE = "preserve_safe"


class BlendMode(StrEnum):
    NORMAL = "normal"


class TextFontFamily(StrEnum):
    """Portable font families supplied by the local rich-text renderer."""

    SANS = "sans"
    SERIF = "serif"
    MONO = "mono"


class FontSource(StrEnum):
    LOCAL = "local"
    GOOGLE = "google"
    ALL = "all"


class TextAlignment(StrEnum):
    LEFT = "left"
    CENTER = "center"
    RIGHT = "right"


_HEX_COLOR = re.compile(r"^#[0-9a-fA-F]{6}(?:[0-9a-fA-F]{2})?$")


class TextGradientStop(StrictModel):
    color: str = Field(description="An opaque or alpha hex color: #RRGGBB or #RRGGBBAA.")
    position: float = Field(ge=0.0, le=1.0)

    @field_validator("color")
    @classmethod
    def valid_color(cls, value: str) -> str:
        if not _HEX_COLOR.fullmatch(value):
            raise ValueError("color must be #RRGGBB or #RRGGBBAA")
        return value.upper()


class TextGradient(StrictModel):
    """A linear gradient rendered inside a single text run's glyphs."""

    stops: list[TextGradientStop] = Field(min_length=2, max_length=8)
    angle_degrees: float = Field(
        default=0.0,
        ge=0.0,
        lt=360.0,
        description="0 is left-to-right; angles increase clockwise.",
    )

    @model_validator(mode="after")
    def increasing_stops(self) -> TextGradient:
        positions = [item.position for item in self.stops]
        if positions != sorted(positions) or len(set(positions)) != len(positions):
            raise ValueError("gradient stop positions must be strictly increasing")
        return self


class RichTextStyle(StrictModel):
    font_family: TextFontFamily = TextFontFamily.SANS
    font_id: str | None = Field(
        default=None,
        pattern=r"^(?:local|google):[0-9a-f]{64}$",
        description="Optional opaque font ID returned by font_search. It overrides font_family.",
    )
    font_size: int = Field(default=64, ge=4, le=512)
    color: str | None = None
    gradient: TextGradient | None = None
    bold: bool = False
    italic: bool = False
    underline: bool = False
    strikethrough: bool = False

    @field_validator("color")
    @classmethod
    def valid_optional_color(cls, value: str | None) -> str | None:
        if value is not None and not _HEX_COLOR.fullmatch(value):
            raise ValueError("color must be #RRGGBB or #RRGGBBAA")
        return value.upper() if value is not None else None

    @model_validator(mode="after")
    def require_one_fill(self) -> RichTextStyle:
        if self.color is None and self.gradient is None:
            self.color = "#000000"
        if self.color is not None and self.gradient is not None:
            raise ValueError("choose either color or gradient for a text run")
        return self


class FontSearchOptions(StrictModel):
    source: FontSource = FontSource.ALL
    limit: int = Field(default=20, ge=1, le=50)


class RichTextRun(StrictModel):
    text: str = Field(min_length=1, max_length=4_096)
    style: RichTextStyle = Field(default_factory=RichTextStyle)


class RichTextLayerOptions(StrictModel):
    """Rich text retained as editable content alongside a transparent PNG preview."""

    runs: list[RichTextRun] = Field(min_length=1, max_length=200)
    max_width: int | None = Field(
        default=None,
        ge=1,
        le=MAX_DIMENSION,
        description="Optional wrapping width in pixels before padding.",
    )
    alignment: TextAlignment = TextAlignment.LEFT
    line_spacing: float = Field(default=1.2, ge=0.8, le=3.0)
    padding: int = Field(default=2, ge=0, le=256)

    @model_validator(mode="after")
    def bounded_text(self) -> RichTextLayerOptions:
        if sum(len(item.text) for item in self.runs) > 16_000:
            raise ValueError("rich text cannot exceed 16,000 characters")
        return self


class ResolvedTextFont(StrictModel):
    postscript_name: str = Field(min_length=1, max_length=256)
    family: str = Field(min_length=1, max_length=256)
    style: str = Field(min_length=1, max_length=256)
    sha256: str = Field(pattern=r"^[0-9a-f]{64}$")


class TextFragment(StrictModel):
    text: str = Field(min_length=1, max_length=4096)
    run_index: int = Field(ge=0, lt=200)
    x: int = Field(ge=0, le=MAX_DIMENSION)
    y: int = Field(ge=0, le=MAX_DIMENSION)
    width: int = Field(ge=1, le=MAX_DIMENSION)
    height: int = Field(ge=1, le=MAX_DIMENSION)
    cursor_x: int
    baseline: int
    gradient_bounds: tuple[int, int, int, int]
    atlas_x: int = Field(default=0, ge=0, le=MAX_DIMENSION)
    atlas_y: int = Field(default=0, ge=0, le=MAX_DIMENSION)


class TextAssetContent(StrictModel):
    """Editable text identity and its mapping into the current raster viewport."""

    kind: Literal["text"] = "text"
    options: RichTextLayerOptions
    fonts: list[ResolvedTextFont] = Field(min_length=1, max_length=200)
    width: int = Field(ge=1, le=MAX_DIMENSION)
    height: int = Field(ge=1, le=MAX_DIMENSION)
    scale_x: float = Field(default=1, gt=0, allow_inf_nan=False)
    scale_y: float = Field(default=1, gt=0, allow_inf_nan=False)
    offset_x: float = Field(default=0, allow_inf_nan=False)
    offset_y: float = Field(default=0, allow_inf_nan=False)
    atlas_asset_id: str | None = Field(default=None, pattern=r"^ast_[0-9a-f-]{36}$")
    fragments: list[TextFragment] = Field(default_factory=list, max_length=16_000)

    @model_validator(mode="after")
    def font_for_every_run(self) -> TextAssetContent:
        if len(self.fonts) != len(self.options.runs):
            raise ValueError("text content requires one resolved font per run")
        if bool(self.fragments) != (self.atlas_asset_id is not None):
            raise ValueError("text fragments require their preview atlas")
        for fragment in self.fragments:
            if fragment.run_index >= len(self.options.runs):
                raise ValueError("text fragment references an unknown style run")
            if (
                fragment.x + fragment.width > self.width
                or fragment.y + fragment.height > self.height
            ):
                raise ValueError("text fragment exceeds its original viewport")
            if min(fragment.gradient_bounds[2:]) < 1:
                raise ValueError("text fragment gradient bounds must be nonempty")
        return self


class VectorPoint(StrictModel):
    x: float = Field(ge=-MAX_DIMENSION, le=MAX_DIMENSION, allow_inf_nan=False)
    y: float = Field(ge=-MAX_DIMENSION, le=MAX_DIMENSION, allow_inf_nan=False)


class VectorKnot(StrictModel):
    anchor: VectorPoint
    preceding: VectorPoint | None = None
    leaving: VectorPoint | None = None


class VectorSubpath(StrictModel):
    knots: list[VectorKnot] = Field(min_length=2, max_length=2048)
    closed: bool = True


class VectorStroke(StrictModel):
    color: str = "#000000"
    width: float = Field(default=1, gt=0, le=1024, allow_inf_nan=False)
    cap: Literal["butt", "round", "square"] = "butt"
    join: Literal["miter", "round", "bevel"] = "miter"
    miter_limit: float = Field(default=4, ge=1, le=100, allow_inf_nan=False)
    dash: list[float] = Field(default_factory=list, max_length=32)
    dash_offset: float = Field(default=0, ge=-32768, le=32768, allow_inf_nan=False)

    @field_validator("color")
    @classmethod
    def valid_color(cls, value: str) -> str:
        if not _HEX_COLOR.fullmatch(value):
            raise ValueError("stroke color must be #RRGGBB or #RRGGBBAA")
        return value.upper()

    @field_validator("dash")
    @classmethod
    def valid_dash(cls, values: list[float]) -> list[float]:
        if any(not 0 < value <= 32768 for value in values):
            raise ValueError("dash lengths must be finite positive pixel values")
        if len(values) % 2:
            raise ValueError("dash must contain alternating dash/gap pairs")
        return values


class VectorPaint(StrictModel):
    fill: str | None = "#000000"
    gradient: TextGradient | None = None
    stroke: VectorStroke | None = None

    @field_validator("fill")
    @classmethod
    def valid_fill(cls, value: str | None) -> str | None:
        if value is not None and not _HEX_COLOR.fullmatch(value):
            raise ValueError("fill must be #RRGGBB or #RRGGBBAA")
        return value.upper() if value else None

    @model_validator(mode="after")
    def exclusive_fill(self) -> VectorPaint:
        if self.gradient is not None and self.fill is not None:
            raise ValueError(
                "choose either a solid fill or a gradient; set fill=null for gradients"
            )
        return self


class VectorPart(VectorPaint):
    name: str = Field(default="Part", min_length=1, max_length=128)
    opacity: float = Field(default=1, ge=0, le=1, allow_inf_nan=False)
    visible: bool = True
    paths: list[VectorSubpath] = Field(min_length=1, max_length=128)

    @model_validator(mode="after")
    def visible_paint(self) -> VectorPart:
        if self.fill is None and self.gradient is None and self.stroke is None:
            raise ValueError("vector part requires a fill or stroke")
        return self


class VectorLayerOptions(VectorPaint):
    """One compound shape or a collection of independently painted vector parts."""

    width: int = Field(ge=1, le=MAX_DIMENSION)
    height: int = Field(ge=1, le=MAX_DIMENSION)
    paths: list[VectorSubpath] = Field(default_factory=list, max_length=128)
    parts: list[VectorPart] = Field(default_factory=list, max_length=64)
    kind: Literal["shape", "icon"] = "shape"
    icon_name: str | None = Field(default=None, min_length=1, max_length=128)

    @model_validator(mode="after")
    def valid_vector(self) -> VectorLayerOptions:
        if bool(self.paths) == bool(self.parts):
            raise ValueError("provide either paths or parts")
        if self.width * self.height * max(1, len(self.parts)) > 100_000_000:
            raise ValueError("vector part previews exceed 100 million decoded pixels")
        paths = [path for part in self.parts for path in part.paths] if self.parts else self.paths
        if sum(len(path.knots) for path in paths) > 4096:
            raise ValueError("vector layer exceeds 4096 knots")
        if self.parts:
            if (
                self.gradient is not None
                or self.stroke is not None
                or self.fill not in (None, "#000000")
            ):
                raise ValueError("configure paint on each part, not the multipart container")
        elif self.fill is None and self.gradient is None and self.stroke is None:
            raise ValueError("vector layer requires a fill or stroke")
        if (self.kind == "icon") != (self.icon_name is not None):
            raise ValueError("icon_name is required only for kind=icon")
        return self

    def painted_parts(self, default_name: str) -> list[tuple[str, VectorLayerOptions]]:
        if not self.parts:
            return [(default_name, self)]
        return [
            (
                part.name,
                VectorLayerOptions(
                    width=self.width,
                    height=self.height,
                    **part.model_dump(exclude={"name", "opacity", "visible"}),
                ),
            )
            for part in self.parts
        ]


class VectorAssetContent(StrictModel):
    options: VectorLayerOptions
    scale_x: float = Field(default=1, gt=0, allow_inf_nan=False)
    scale_y: float = Field(default=1, gt=0, allow_inf_nan=False)
    offset_x: float = Field(default=0, allow_inf_nan=False)
    offset_y: float = Field(default=0, allow_inf_nan=False)


class SelectionMethod(StrEnum):
    AUTO = "auto"
    BORDER = "border"
    LOCAL_MODEL = "local_model"


class ExecutionPolicy(StrEnum):
    AUTO = "auto"
    CPU = "cpu"
    ACCELERATOR = "accelerator"


class RuntimeProfile(StrEnum):
    AUTO = "auto"
    CPU = "cpu"
    CUDA = "cuda"
    DIRECTML = "directml"
    OPENVINO = "openvino"


class AIProviderId(StrEnum):
    OPENAI = "openai"
    GOOGLE = "google"
    FAL = "fal"


class AIModelId(StrEnum):
    GPT_IMAGE_2_6_SUNBURST = "gpt-image-2.6-sunburst"
    GPT_IMAGE_2_6_FLARE = "gpt-image-2.6-flare"
    NANO_BANANA_3 = "gemini-nano-banana-3"
    SEEDREAM_5_PRO = "bytedance/seedream/v5/pro"
    GROK_IMAGINE = "xai/grok-imagine-image"
    QWEN_IMAGE_LAYERED = "fal-ai/qwen-image-layered"


class RetiredAIModelId(StrEnum):
    """Readable in saved projects, never offered as a tool input."""

    GPT_IMAGE_2 = "gpt-image-2"
    NANO_BANANA_2 = "gemini-3.1-flash-image"
    NANO_BANANA_PRO = "gemini-3-pro-image"


class AIOutputFormat(StrEnum):
    PNG = "png"
    JPEG = "jpeg"
    SVG = "svg"


class AIQuality(StrEnum):
    AUTO = "auto"
    LOW = "low"
    MEDIUM = "medium"
    HIGH = "high"
    XHIGH = "xhigh"
    MAX = "max"


class AIResolution(StrEnum):
    HALF_K = "0.5K"
    ONE_K = "1K"
    TWO_K = "2K"
    FOUR_K = "4K"
    EIGHT_K = "8K"


class AIBackground(StrEnum):
    AUTO = "auto"
    OPAQUE = "opaque"
    TRANSPARENT = "transparent"


class SearchContextSize(StrEnum):
    LOW = "low"
    MEDIUM = "medium"
    HIGH = "high"


class ImageSearchLocation(StrictModel):
    country: str | None = Field(default=None, pattern=r"^[A-Za-z]{2}$")
    city: str | None = Field(default=None, min_length=1, max_length=128)
    region: str | None = Field(default=None, min_length=1, max_length=128)
    timezone: str | None = Field(
        default=None,
        min_length=3,
        max_length=128,
        pattern=r"^[A-Za-z0-9._+-]+(?:/[A-Za-z0-9._+-]+)+$",
    )

    @field_validator("country")
    @classmethod
    def normalize_country(cls, value: str | None) -> str | None:
        return value.upper() if value is not None else None

    @model_validator(mode="after")
    def at_least_one_field(self) -> ImageSearchLocation:
        if not any((self.country, self.city, self.region, self.timezone)):
            raise ValueError("location must contain at least one field")
        return self


class ImageSearchOptions(StrictModel):
    model: str = Field(
        default=DEFAULT_IMAGE_SEARCH_MODEL,
        pattern=r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$",
        description=(
            "Responses model used to drive OpenAI web_search. The calling agent may override "
            "the default with another model that supports image search results."
        ),
    )
    max_results: int = Field(
        default=5,
        ge=1,
        le=MAX_IMAGE_SEARCH_RESULTS,
        description="Maximum source-attributed image results requested from OpenAI.",
    )
    caption: bool = Field(default=True, description="Request a short caption for each image.")
    include_supporting_text: bool = Field(
        default=True,
        description="Also search text sources for a grounded summary and citations.",
    )
    search_context_size: SearchContextSize = Field(
        default=SearchContextSize.LOW,
        description="Amount of web context available to the model: low, medium, or high.",
    )
    allowed_domains: list[str] = Field(default_factory=list, max_length=MAX_IMAGE_SEARCH_DOMAINS)
    blocked_domains: list[str] = Field(default_factory=list, max_length=MAX_IMAGE_SEARCH_DOMAINS)
    location: ImageSearchLocation | None = None
    live_web_access: bool = Field(
        default=True,
        description="Use the live web; false restricts search to cached/indexed results.",
    )

    @field_validator("allowed_domains", "blocked_domains")
    @classmethod
    def normalize_domains(cls, values: list[str]) -> list[str]:
        normalized: list[str] = []
        for value in values:
            domain = value.strip().casefold().rstrip(".")
            if (
                not domain
                or "://" in domain
                or "/" in domain
                or "@" in domain
                or ":" in domain
                or "*" in domain
                or len(domain) > 253
            ):
                raise ValueError(
                    "domains must be hostnames without schemes, paths, ports, or wildcards"
                )
            labels = domain.split(".")
            if len(labels) < 2 or any(
                not label
                or len(label) > 63
                or label.startswith("-")
                or label.endswith("-")
                or not all(
                    character.isascii() and (character.isalnum() or character == "-")
                    for character in label
                )
                for label in labels
            ):
                raise ValueError("domains must be valid DNS hostnames")
            if domain not in normalized:
                normalized.append(domain)
        return normalized

    @model_validator(mode="after")
    def disjoint_domain_filters(self) -> ImageSearchOptions:
        overlap = set(self.allowed_domains) & set(self.blocked_domains)
        if overlap:
            raise ValueError("the same domain cannot be both allowed and blocked")
        return self


class ImageSearchResult(StrictModel):
    image_url: str
    source_website_url: str
    thumbnail_url: str | None = None
    caption: str | None = Field(default=None, max_length=2_000)


class ImageSearchCitation(StrictModel):
    url: str
    title: str | None = Field(default=None, max_length=1_000)


class AIImageOptions(StrictModel):
    width: int | None = Field(default=None, ge=256, le=4096)
    height: int | None = Field(default=None, ge=256, le=4096)
    aspect_ratio: str | None = Field(default=None, pattern=r"^\d+(?:\.\d+)?:\d+(?:\.\d+)?$")
    resolution: AIResolution | None = None
    quality: AIQuality = AIQuality.AUTO
    complexity: Literal["low", "medium", "high"] | None = Field(
        default=None, description="GPT-Image-2.6 planning effort."
    )
    thinking_level: Literal["minimal", "medium", "high"] | None = Field(
        default=None, description="Nano Banana 3 thinking level."
    )
    output_format: AIOutputFormat = Field(
        default=AIOutputFormat.PNG,
        description="SVG uses Nano Banana 3 single-turn layering with a PNG preview and live text.",
    )
    background: AIBackground = AIBackground.AUTO
    num_images: int = Field(default=1, ge=1, le=4)
    safety_filter: bool = True

    @model_validator(mode="after")
    def paired_dimensions(self) -> AIImageOptions:
        if (self.width is None) != (self.height is None):
            raise ValueError("width and height must be supplied together")
        return self


class LayerDecompositionOptions(StrictModel):
    prompt: str | None = Field(default=None, max_length=4_000)
    negative_prompt: str = Field(default="", max_length=4_000)
    num_layers: int = Field(
        default=4,
        ge=1,
        le=10,
        description="Target count including background. Google 3–6, Fal 1–10.",
    )
    resolution: Literal["1K", "2K", "4K", "8K"] | None = Field(
        default=None, description="Nano Banana 3 output tier. Omit to follow the source."
    )
    thinking_level: Literal["minimal", "medium", "high"] | None = Field(
        default=None, description="Nano Banana 3 only."
    )
    num_inference_steps: int = Field(default=28, ge=1, le=100)
    guidance_scale: float = Field(default=5.0, ge=0.0, le=20.0)
    seed: int | None = Field(default=None, ge=0)
    safety_filter: bool = True
    add_as_layers: bool = True


class AIProvenance(StrictModel):
    provider: AIProviderId
    model: AIModelId | RetiredAIModelId
    operation: str
    prompt: str
    input_asset_ids: list[str] = Field(default_factory=list)
    mask_asset_id: str | None = None
    provider_request_id: str | None = Field(default=None, max_length=256)
    conversation_id: str | None = None
    parent_asset_ids: list[str] = Field(default_factory=list)
    parameters: dict[str, Any] = Field(default_factory=dict)
    created_at: datetime


class AIConversationTurn(StrictModel):
    id: str = Field(pattern=r"^trn_[0-9a-f-]{36}$")
    prompt: str = Field(min_length=1, max_length=32_000)
    input_asset_ids: list[str]
    output_asset_ids: list[str]
    mask_asset_id: str | None = None
    provider_request_id: str | None = Field(default=None, max_length=256)
    created_at: datetime


class AIConversationRecord(StrictModel):
    id: str = Field(pattern=r"^cnv_[0-9a-f-]{36}$")
    provider: AIProviderId
    model: AIModelId | RetiredAIModelId
    provider_session_id: str | None = Field(default=None, max_length=256)
    turns: list[AIConversationTurn] = Field(default_factory=list)
    created_at: datetime
    updated_at: datetime


class Canvas(StrictModel):
    width: int = Field(ge=1, le=MAX_DIMENSION)
    height: int = Field(ge=1, le=MAX_DIMENSION)
    color_space: Literal["sRGB"] = "sRGB"
    bit_depth: Literal[8] = 8
    mode: Literal["RGB"] = "RGB"
    background: str = "transparent"

    @model_validator(mode="after")
    def validate_pixels(self) -> Canvas:
        if self.width * self.height > 100_000_000:
            raise ValueError("canvas exceeds 100 million pixels")
        return self


class LayeredSVGSource(StrictModel):
    """Immutable native design paired with the generated PNG preview."""

    path: str = Field(pattern=r"^assets/generated/[0-9a-f]{64}\.svg$")
    sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    mime_type: Literal["image/svg+xml"] = "image/svg+xml"
    text_count: int = Field(ge=0)


class AssetRecord(StrictModel):
    id: str = Field(pattern=r"^ast_[0-9a-f-]{36}$")
    kind: AssetKind
    role: AssetRole = AssetRole.IMAGE
    path: str
    sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    format: ImageFormat
    mime_type: Literal["image/png", "image/jpeg"]
    width: int = Field(ge=1, le=MAX_DIMENSION)
    height: int = Field(ge=1, le=MAX_DIMENSION)
    bit_depth: int = Field(ge=1, le=32)
    has_alpha: bool
    color_space: str
    has_icc_profile: bool
    source_name: str | None = None
    operation_hash: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    created_at: datetime
    warnings: list[str] = Field(default_factory=list)
    ai_provenance: AIProvenance | None = None
    layered_svg: LayeredSVGSource | None = None
    text_content: TextAssetContent | None = None
    vector_content: VectorAssetContent | None = None

    @model_validator(mode="after")
    def validate_pixels(self) -> AssetRecord:
        if self.width * self.height > 100_000_000:
            raise ValueError("asset exceeds 100 million decoded pixels")
        if self.text_content is not None and self.role is not AssetRole.IMAGE:
            raise ValueError("text content requires an image asset")
        if self.vector_content is not None and (
            self.role is not AssetRole.IMAGE or self.text_content is not None
        ):
            raise ValueError("vector content requires an image asset with no text content")
        return self


class SelectionBounds(StrictModel):
    x: int = Field(ge=0)
    y: int = Field(ge=0)
    width: int = Field(ge=1)
    height: int = Field(ge=1)


class SelectionRecord(StrictModel):
    id: str = Field(pattern=r"^sel_[0-9a-f-]{36}$")
    source_asset_id: str
    mask_asset_id: str
    requested_method: SelectionMethod
    resolved_method: SelectionMethod
    execution_policy: ExecutionPolicy
    runtime_profile: str | None = None
    execution_provider: str | None = None
    cpu_fallback: bool = False
    fallback_reason: str | None = Field(default=None, max_length=128)
    local_inference: bool = True
    model_id: str | None = None
    model_sha256: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    elapsed_ms: int = Field(ge=0)
    bounds: SelectionBounds
    coverage_ratio: float = Field(ge=0.0, le=1.0)
    parameters: dict[str, Any] = Field(default_factory=dict)
    created_at: datetime


class CropEdit(StrictModel):
    kind: Literal["crop"] = "crop"
    x: int = Field(ge=0)
    y: int = Field(ge=0)
    width: int = Field(ge=1, le=MAX_DIMENSION)
    height: int = Field(ge=1, le=MAX_DIMENSION)


class ResizeEdit(StrictModel):
    kind: Literal["resize"] = "resize"
    width: int = Field(ge=1, le=MAX_DIMENSION)
    height: int = Field(ge=1, le=MAX_DIMENSION)
    filter: ResizeFilter = ResizeFilter.LANCZOS
    aspect_policy: AspectPolicy = AspectPolicy.EXACT


class RotateEdit(StrictModel):
    kind: Literal["rotate"] = "rotate"
    degrees: float = Field(ge=-180, le=180, description="Clockwise about the layer center.")


LayerTransform = Annotated[CropEdit | ResizeEdit | RotateEdit, Field(discriminator="kind")]


class LayerMask(StrictModel):
    enabled: bool = True
    invert: bool = False
    feather: float = Field(default=0, ge=0, le=250)


class SelectionLayerMask(LayerMask):
    kind: Literal["selection"] = "selection"
    selection_id: str = Field(pattern=r"^sel_[0-9a-f-]{36}$")


class ShapeLayerMask(LayerMask):
    kind: Literal["rectangle", "ellipse"]
    bounds: SelectionBounds


LayerMaskOptions = Annotated[SelectionLayerMask | ShapeLayerMask, Field(discriminator="kind")]


class LevelsEdit(StrictModel):
    kind: Literal["levels"] = "levels"
    enabled: bool = True
    input_black: int = Field(default=0, ge=0, le=253)
    input_white: int = Field(default=255, ge=2, le=255)
    gamma: float = Field(default=1, ge=0.1, le=9.99, multiple_of=0.01)
    output_black: int = Field(default=0, ge=0, le=255)
    output_white: int = Field(default=255, ge=0, le=255)

    @model_validator(mode="after")
    def increasing_input(self) -> LevelsEdit:
        if self.input_black >= self.input_white:
            raise ValueError("Levels input_black must be less than input_white.")
        return self


class HueSaturationEdit(StrictModel):
    kind: Literal["hue_saturation"] = "hue_saturation"
    enabled: bool = True
    hue: int = Field(default=0, ge=-180, le=180)
    saturation: int = Field(default=0, ge=-100, le=100)
    lightness: int = Field(default=0, ge=-100, le=100)


LayerAdjustment = Annotated[LevelsEdit | HueSaturationEdit, Field(discriminator="kind")]


class DropShadowEdit(StrictModel):
    enabled: bool = True
    color: str = Field(default="#000000", pattern=r"^#[0-9a-fA-F]{6}$")
    opacity: int = Field(default=50, ge=0, le=100)
    angle: int = Field(default=135, ge=-180, le=180)
    distance: int = Field(default=5, ge=0, le=250)
    size: int = Field(default=5, ge=0, le=250)
    spread: int = Field(default=0, ge=0, le=100)


class LayerEdits(StrictModel):
    source_asset_id: str = Field(pattern=r"^ast_[0-9a-f-]{36}$")
    transforms: list[LayerTransform] = Field(default_factory=list)
    mask: LayerMaskOptions | None = None
    adjustments: list[LayerAdjustment] = Field(default_factory=list, max_length=16)
    shadow: DropShadowEdit | None = None


class ImageLayerContent(StrictModel):
    kind: Literal["image"]
    asset_id: str = Field(pattern=r"^ast_[0-9a-f-]{36}$")


class TextLayerContent(StrictModel):
    kind: Literal["text"]
    text: RichTextLayerOptions


class VectorLayerContent(StrictModel):
    kind: Literal["vector"]
    vector: VectorLayerOptions


class LayerPatch(StrictModel):
    name: str | None = Field(default=None, min_length=1, max_length=128)
    x: int | None = None
    y: int | None = None
    opacity: float | None = Field(default=None, ge=0, le=1)
    visible: bool | None = None
    index: int | None = Field(default=None, ge=0, le=MAX_LAYERS - 1)
    content: (
        Annotated[
            ImageLayerContent | TextLayerContent | VectorLayerContent, Field(discriminator="kind")
        ]
        | None
    ) = None
    transforms: list[LayerTransform] | None = None
    mask: LayerMaskOptions | None = None
    adjustments: list[LayerAdjustment] | None = Field(default=None, max_length=16)
    shadow: DropShadowEdit | None = None

    @model_validator(mode="after")
    def supplied_changes(self) -> LayerPatch:
        if not self.model_fields_set:
            raise ValueError("Supply at least one layer change.")
        for key in self.model_fields_set - {"mask", "shadow"}:
            if getattr(self, key) is None:
                raise ValueError(f"{key} cannot be null.")
        return self


class LayerRecord(StrictModel):
    id: str = Field(pattern=r"^lyr_[0-9a-f-]{36}$")
    name: str = Field(min_length=1, max_length=128)
    asset_id: str
    x: int = 0
    y: int = 0
    opacity: float = Field(default=1.0, ge=0.0, le=1.0)
    visible: bool = True
    blend_mode: BlendMode = BlendMode.NORMAL
    edits: LayerEdits | None = None


class DocumentSnapshot(StrictModel):
    name: str = Field(min_length=1, max_length=128)
    canvas: Canvas
    layers: list[LayerRecord] = Field(max_length=MAX_LAYERS)


class EditHistory(StrictModel):
    snapshots: dict[str, DocumentSnapshot]
    timeline: list[str] = Field(min_length=1)
    cursor: int = Field(default=0, ge=0)

    @model_validator(mode="after")
    def valid_timeline(self) -> EditHistory:
        if self.cursor >= len(self.timeline) or any(
            key not in self.snapshots for key in self.timeline
        ):
            raise ValueError("Edit history references an invalid snapshot.")
        return self


class OperationRecord(StrictModel):
    id: str = Field(pattern=r"^op_[0-9a-f-]{36}$")
    type: str
    target_ids: list[str]
    input_asset_ids: list[str]
    output_asset_ids: list[str]
    parameters: dict[str, Any]
    engine: str
    engine_version: str
    deterministic: bool = True
    created_at: datetime
    warnings: list[str] = Field(default_factory=list)


class ExportRecord(StrictModel):
    id: str = Field(pattern=r"^exp_[0-9a-f-]{36}$")
    format: ImageFormat
    path: str
    sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    width: int
    height: int
    parameters: dict[str, Any]
    created_at: datetime
    source_revision: int | None = Field(default=None, ge=0)
    snapshot_id: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")


class ProjectManifest(StrictModel):
    schema_version: str = SCHEMA_VERSION
    plugin_version: str = PLUGIN_VERSION
    project_id: str = Field(pattern=r"^prj_[0-9a-f-]{36}$")
    name: str = Field(min_length=1, max_length=128)
    revision: int = Field(default=0, ge=0)
    created_at: datetime
    updated_at: datetime
    canvas: Canvas
    assets: list[AssetRecord] = Field(default_factory=list, max_length=MAX_ASSETS)
    layers: list[LayerRecord] = Field(default_factory=list, max_length=MAX_LAYERS)
    selections: list[SelectionRecord] = Field(default_factory=list, max_length=MAX_ASSETS)
    operations: list[OperationRecord] = Field(default_factory=list)
    exports: list[ExportRecord] = Field(default_factory=list)
    ai_conversations: list[AIConversationRecord] = Field(default_factory=list)
    edit_history: EditHistory | None = None

    @field_validator("assets")
    @classmethod
    def unique_assets(cls, value: list[AssetRecord]) -> list[AssetRecord]:
        if len({item.id for item in value}) != len(value):
            raise ValueError("asset IDs must be unique")
        return value

    @model_validator(mode="after")
    def validate_references(self) -> ProjectManifest:
        by_id = {asset.id: asset for asset in self.assets}
        asset_ids = by_id.keys()
        for asset in self.assets:
            content = asset.text_content
            if content is not None and content.atlas_asset_id is not None:
                atlas = by_id.get(content.atlas_asset_id)
                if atlas is None or atlas.id == asset.id or atlas.role is not AssetRole.IMAGE:
                    raise ValueError("text preview atlas references an invalid image asset")
                for fragment in content.fragments:
                    if (
                        fragment.atlas_x + fragment.width > atlas.width
                        or fragment.atlas_y + fragment.height > atlas.height
                    ):
                        raise ValueError("text fragment exceeds its preview atlas")
        if len({selection.id for selection in self.selections}) != len(self.selections):
            raise ValueError("selection IDs must be unique")
        selections = {selection.id: selection for selection in self.selections}
        layer_lists = [self.layers]
        if self.edit_history is not None:
            layer_lists.extend(snapshot.layers for snapshot in self.edit_history.snapshots.values())
        for layers in layer_lists:
            if len({layer.id for layer in layers}) != len(layers):
                raise ValueError("layer IDs must be unique")
            for layer in layers:
                image = by_id.get(layer.asset_id)
                if image is None or image.role is not AssetRole.IMAGE:
                    raise ValueError("layer references an invalid image asset")
                if layer.edits is None:
                    continue
                source = by_id.get(layer.edits.source_asset_id)
                if source is None or source.role is not AssetRole.IMAGE:
                    raise ValueError("layer references an invalid source asset")
                mask_edit = layer.edits.mask
                if isinstance(mask_edit, SelectionLayerMask):
                    selection = selections.get(mask_edit.selection_id)
                    if selection is None or selection.source_asset_id != source.id:
                        raise ValueError("layer mask belongs to a different source asset")
        for export in self.exports:
            if export.snapshot_id is not None and (
                self.edit_history is None
                or export.snapshot_id not in self.edit_history.snapshots
                or export.source_revision is None
            ):
                raise ValueError("export references an invalid edit snapshot")
        for selection in self.selections:
            if (
                selection.source_asset_id not in asset_ids
                or selection.mask_asset_id not in asset_ids
            ):
                raise ValueError("selection references an unknown asset")
            mask = by_id[selection.mask_asset_id]
            source = by_id[selection.source_asset_id]
            if mask.role is not AssetRole.SELECTION_MASK:
                raise ValueError("selection mask asset has the wrong role")
            if (mask.width, mask.height) != (source.width, source.height):
                raise ValueError("selection mask dimensions must match its source")
        conversation_ids = {conversation.id for conversation in self.ai_conversations}
        if len(conversation_ids) != len(self.ai_conversations):
            raise ValueError("AI conversation IDs must be unique")
        for conversation in self.ai_conversations:
            for turn in conversation.turns:
                references = {
                    *turn.input_asset_ids,
                    *turn.output_asset_ids,
                    *([turn.mask_asset_id] if turn.mask_asset_id else []),
                }
                if not references <= asset_ids:
                    raise ValueError("AI conversation turn references an unknown asset")
        for asset in self.assets:
            provenance = asset.ai_provenance
            if provenance is None:
                continue
            references = {
                *provenance.input_asset_ids,
                *provenance.parent_asset_ids,
                *([provenance.mask_asset_id] if provenance.mask_asset_id else []),
            }
            if not references <= asset_ids:
                raise ValueError("AI provenance references an unknown asset")
            if (
                provenance.conversation_id is not None
                and provenance.conversation_id not in conversation_ids
            ):
                raise ValueError("AI provenance references an unknown conversation")
        return self


class ErrorDetail(StrictModel):
    code: str
    message: str
    retryable: bool = False
    remediation: list[str] = Field(default_factory=list)


class ToolEnvelope(StrictModel):
    ok: bool
    job_id: None = None
    project_id: str | None = None
    revision: int | None = None
    operation_id: str | None = None
    outputs: dict[str, Any] = Field(default_factory=dict)
    warnings: list[str] = Field(default_factory=list)
    duration_ms: int = Field(ge=0)
    error: ErrorDetail | None = None

    @model_validator(mode="after")
    def error_matches_status(self) -> ToolEnvelope:
        if self.ok == (self.error is not None):
            raise ValueError("successful envelopes cannot have errors and failures must have one")
        return self
