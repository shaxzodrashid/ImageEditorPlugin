from __future__ import annotations

import hashlib
import json
import os
import re
import tempfile
from dataclasses import dataclass
from pathlib import Path
from threading import Lock
from typing import Any
from urllib.parse import urlencode, urlparse

import httpx
from PIL import ImageFont

from .errors import EditorError, dependency, invalid, resource_limit, unsupported
from .models import FontSearchOptions, FontSource, RichTextStyle

_GOOGLE_METADATA_URL = "https://fonts.google.com/metadata/fonts"
_GOOGLE_CSS_URL = "https://fonts.googleapis.com/css2"
_GOOGLE_FONT_HOST = "fonts.gstatic.com"
_GOOGLE_CSS_HOST = "fonts.googleapis.com"
_MAX_FONT_DOWNLOAD_BYTES = 20 * 1024 * 1024
_MAX_FONT_RESPONSE_BYTES = 20 * 1024 * 1024
_FONT_SUFFIXES = {".otf", ".ttf", ".ttc"}
_FONT_CACHE_DIRECTORY = Path(tempfile.gettempdir()) / "image-editor-fonts"
_GOOGLE_USER_AGENT = "Mozilla/5.0 (ImageEditorPlugin; font renderer)"
FONT_SOCKET = Path("/run/image-editor-fonts/broker.sock")


def bounded_get(client: httpx.Client, url: str, limit: int) -> bytes:
    """Read at most limit bytes, including when the provider omits Content-Length."""
    with client.stream(
        "GET",
        url,
        headers={"User-Agent": _GOOGLE_USER_AGENT, "Accept-Encoding": "identity"},
        follow_redirects=False,
    ) as response:
        response.raise_for_status()
        if response.headers.get("content-encoding", "identity") != "identity":
            raise dependency("Unexpected compressed font response.")
        data = bytearray()
        for chunk in response.iter_bytes(chunk_size=65536):
            if len(data) + len(chunk) > limit:
                raise resource_limit("Font response exceeded the permitted size.")
            data.extend(chunk)
        return bytes(data)


@dataclass(frozen=True, slots=True)
class _LocalFace:
    family: str
    style: str
    path: Path


class FontService:
    """Search approved local/Google font catalogs and resolve safe font IDs for Pillow."""

    def __init__(self, client: httpx.Client | None = None) -> None:
        self._client = client or httpx.Client(timeout=httpx.Timeout(30), follow_redirects=False)
        self._local_faces: list[_LocalFace] | None = None
        self._google_families: list[dict[str, Any]] | None = None
        self._allow_direct_google = True
        self._broker: httpx.Client | None = None
        self._render_files: tempfile.TemporaryDirectory[str] | None = None
        self._render_lock = Lock()

    def configure_managed(self, broker: httpx.Client | None) -> None:
        """A managed editor has no direct provider access, even if its broker fails."""
        self._allow_direct_google = False
        self._broker = broker
        self._google_families = None

    def use_local_fonts_only(self) -> None:
        self.configure_managed(None)

    @property
    def google_mode(self) -> str:
        if self._broker is not None:
            return "broker"
        return "direct" if self._allow_direct_google else "disabled"

    def search(
        self, query: str, options: FontSearchOptions, *, warnings: list[str] | None = None
    ) -> list[dict[str, Any]]:
        normalized = query.strip()
        if not normalized:
            raise invalid("font search query cannot be blank")
        results: list[dict[str, Any]] = []
        if options.source in {FontSource.LOCAL, FontSource.ALL}:
            results.extend(self._search_local(normalized))
        if options.source in {FontSource.GOOGLE, FontSource.ALL}:
            if self.google_mode != "disabled":
                try:
                    results.extend(self._search_google(normalized))
                except EditorError:
                    if self._broker is None or options.source != FontSource.ALL or warnings is None:
                        raise
                    warnings.append("Google Fonts unavailable. Only installed fonts were searched.")
            elif options.source == FontSource.GOOGLE:
                raise _google_disabled()
        results.sort(
            key=lambda item: (_rank(normalized, item["family"]), item["family"].casefold())
        )
        return results[: options.limit]

    def font_for_style(self, style: RichTextStyle, text: str) -> ImageFont.FreeTypeFont | None:
        """Return a selected custom font, or None to preserve portable-family rendering."""

        if style.font_id is None:
            return None
        source, key = _split_font_id(style.font_id)
        if source == FontSource.LOCAL.value:
            return self._local_font(key, style)
        if self._broker is not None:
            return self._managed_font(key, style)
        if not self._allow_direct_google:
            raise _google_disabled()
        return self._google_font(key, style, text)

    def _broker_get(self, path: str) -> bytes:
        assert self._broker is not None
        try:
            return bounded_get(self._broker, path, _MAX_FONT_RESPONSE_BYTES)
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code == 404:
                raise invalid(
                    "Unknown Google font ID or unavailable style. Search fonts again."
                ) from exc
            raise _broker_unavailable() from exc
        except httpx.HTTPError as exc:
            raise _broker_unavailable() from exc

    def _managed_font(self, key: str, style: RichTextStyle) -> ImageFont.FreeTypeFont:
        # The broker owns the durable cache. Pillow and editable PSD metadata need a
        # private, file-backed copy for the lifetime of this editor process.
        variant = ("700" if style.bold else "400") + ("i" if style.italic else "")
        with self._render_lock:
            if self._render_files is None:
                self._render_files = tempfile.TemporaryDirectory(prefix="image-editor-faces-")
            path = Path(self._render_files.name) / f"{key}-{variant}.ttf"
            if not path.is_file():
                data = self._broker_get(f"/v1/faces/{key}/{variant}")
                with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as temp:
                    temp.write(data)
                os.replace(temp.name, path)
            try:
                return ImageFont.truetype(path, style.font_size)
            except OSError as exc:
                path.unlink(missing_ok=True)
                raise dependency("The managed font could not be opened.") from exc

    def _search_local(self, query: str) -> list[dict[str, Any]]:
        families: dict[str, list[_LocalFace]] = {}
        for face in self._discover_local_faces():
            if query.casefold() in face.family.casefold():
                families.setdefault(face.family, []).append(face)
        return [
            {
                "font_id": _font_id(FontSource.LOCAL.value, family),
                "family": family,
                "source": FontSource.LOCAL.value,
                "available_styles": _available_styles(faces),
            }
            for family, faces in families.items()
        ]

    def _search_google(self, query: str) -> list[dict[str, Any]]:
        results: list[dict[str, Any]] = []
        for item in self._google_catalog():
            family = item.get("family")
            if not isinstance(family, str) or query.casefold() not in family.casefold():
                continue
            fonts = item.get("fonts")
            variants = fonts.keys() if isinstance(fonts, dict) else ()
            results.append(
                {
                    "font_id": _font_id(FontSource.GOOGLE.value, family),
                    "family": family,
                    "source": FontSource.GOOGLE.value,
                    "available_styles": _google_styles(variants),
                    "subsets": item.get("subsets", []),
                    "variable": bool(item.get("axes")),
                }
            )
        return results

    def _local_font(self, key: str, style: RichTextStyle) -> ImageFont.FreeTypeFont:
        faces = [
            face
            for face in self._discover_local_faces()
            if _font_id(FontSource.LOCAL.value, face.family).removeprefix("local:") == key
        ]
        if not faces:
            raise invalid("The selected local font is no longer installed; search fonts again.")
        ordered = sorted(
            faces,
            key=lambda face: _style_distance(face.style, style.bold, style.italic),
        )
        for face in ordered:
            try:
                return ImageFont.truetype(face.path, style.font_size)
            except OSError:
                continue
        raise dependency("The selected local font cannot be opened by Pillow; choose another font.")

    def _google_font(self, key: str, style: RichTextStyle, text: str) -> ImageFont.FreeTypeFont:
        family = next(
            (
                item["family"]
                for item in self._google_catalog()
                if isinstance(item.get("family"), str)
                and _font_id(FontSource.GOOGLE.value, item["family"]).removeprefix("google:") == key
            ),
            None,
        )
        if family is None:
            raise invalid("The selected Google Font is unavailable; search fonts again.")
        cache_path = _google_cache_path(family, style.bold, style.italic, text)
        if not cache_path.is_file():
            query = urlencode(
                {
                    "family": _google_family_request(family, style),
                    "text": text,
                    "display": "block",
                }
            )
            css = self._get_text(f"{_GOOGLE_CSS_URL}?{query}", _GOOGLE_CSS_HOST)
            font_url = _select_google_ttf(css, style.bold, style.italic)
            data = self._get_bytes(font_url, _GOOGLE_FONT_HOST)
            if len(data) > _MAX_FONT_DOWNLOAD_BYTES:
                raise resource_limit("The selected Google Font exceeds the 20 MiB download limit.")
            cache_path.parent.mkdir(parents=True, exist_ok=True)
            cache_path.write_bytes(data)
        try:
            return ImageFont.truetype(cache_path, style.font_size)
        except OSError as exc:
            cache_path.unlink(missing_ok=True)
            raise dependency(
                "Google Fonts returned a font Pillow cannot render; choose another font."
            ) from exc

    def _discover_local_faces(self) -> list[_LocalFace]:
        if self._local_faces is not None:
            return self._local_faces
        faces: list[_LocalFace] = []
        seen: set[tuple[str, str, str]] = set()
        for path in _local_font_paths():
            try:
                font = ImageFont.truetype(path, 12)
                family, style = font.getname()
            except OSError:
                continue
            if not isinstance(family, str) or not isinstance(style, str):
                continue
            identity = (family.casefold(), style.casefold(), str(path).casefold())
            if identity not in seen:
                seen.add(identity)
                faces.append(_LocalFace(family, style, path))
        self._local_faces = faces
        return faces

    def _google_catalog(self) -> list[dict[str, Any]]:
        if self._google_families is not None:
            return self._google_families
        try:
            response = (
                self._broker_get("/v1/catalog").decode("utf-8")
                if self._broker is not None
                else self._get_text(_GOOGLE_METADATA_URL, "fonts.google.com")
            )
            payload = json.loads(response.removeprefix(")]}'\n"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise dependency("Google Fonts returned an invalid font catalog; retry later.") from exc
        families = payload.get("familyMetadataList") if isinstance(payload, dict) else None
        if not isinstance(families, list):
            raise dependency("Google Fonts returned an invalid font catalog; retry later.")
        self._google_families = [item for item in families if isinstance(item, dict)]
        return self._google_families

    def _get_text(self, url: str, expected_host: str) -> str:
        response = self._request(url, expected_host)
        if len(response.content) > _MAX_FONT_RESPONSE_BYTES:
            raise resource_limit("The font provider response exceeds the 20 MiB limit.")
        return response.content.decode("utf-8")

    def _get_bytes(self, url: str, expected_host: str) -> bytes:
        return self._request(url, expected_host).content

    def _request(self, url: str, expected_host: str) -> httpx.Response:
        parsed = urlparse(url)
        if (
            parsed.scheme != "https"
            or parsed.hostname != expected_host
            or parsed.username
            or parsed.password
            or parsed.port
        ):
            raise invalid("Font URLs must use the approved HTTPS font providers.")
        try:
            response = self._client.get(url, headers={"User-Agent": _GOOGLE_USER_AGENT})
            response.raise_for_status()
        except httpx.HTTPError as exc:
            raise EditorError(
                "PROVIDER_UNAVAILABLE",
                "The font provider could not be reached.",
                True,
                ("Retry the font search or choose a local font.",),
            ) from exc
        return response


def _google_disabled() -> EditorError:
    return unsupported(
        "Google Fonts are disabled in the managed workspace.",
        "Choose an installed font or ask the operator to enable the managed font service.",
    )


def _broker_unavailable() -> EditorError:
    return EditorError(
        "PROVIDER_UNAVAILABLE",
        "The managed Google Fonts service is unavailable.",
        True,
        ("Retry or choose an installed font.",),
    )


def _local_font_paths() -> list[Path]:
    roots = (
        Path("C:/Windows/Fonts"),
        Path("/usr/share/fonts"),
        Path("/usr/local/share/fonts"),
        Path("/System/Library/Fonts/Supplemental"),
        Path("/Library/Fonts"),
    )
    paths: list[Path] = []
    for root in roots:
        if root.is_dir():
            paths.extend(
                path for path in root.rglob("*") if path.suffix.casefold() in _FONT_SUFFIXES
            )
    return paths


def _font_id(source: str, family: str) -> str:
    digest = hashlib.sha256(family.casefold().encode("utf-8")).hexdigest()
    return f"{source}:{digest}"


def _split_font_id(font_id: str) -> tuple[str, str]:
    source, _, key = font_id.partition(":")
    if source not in {FontSource.LOCAL.value, FontSource.GOOGLE.value} or not re.fullmatch(
        r"[0-9a-f]{64}", key
    ):
        raise invalid("font_id must be a value returned by font_search")
    return source, key


def _rank(query: str, family: str) -> tuple[int, int]:
    needle, value = query.casefold(), family.casefold()
    if value == needle:
        return (0, len(value))
    if value.startswith(needle):
        return (1, len(value))
    return (2, len(value))


def _available_styles(faces: list[_LocalFace]) -> list[str]:
    styles = {face.style for face in faces}
    return sorted(styles, key=str.casefold)


def _google_styles(variants: Any) -> list[str]:
    values = {str(item) for item in variants}
    result: list[str] = []
    for key, label in (
        ("400", "Regular"),
        ("400i", "Italic"),
        ("700", "Bold"),
        ("700i", "Bold Italic"),
    ):
        if key in values:
            result.append(label)
    return result or ["Regular"]


def _style_distance(face_style: str, bold: bool, italic: bool) -> int:
    value = face_style.casefold()
    has_bold = "bold" in value or "semibold" in value or "black" in value
    has_italic = "italic" in value or "oblique" in value
    return (has_bold != bold) * 2 + (has_italic != italic)


def _google_family_request(family: str, style: RichTextStyle) -> str:
    italic, weight = (1 if style.italic else 0), (700 if style.bold else 400)
    return f"{family}:ital,wght@{italic},{weight}"


def _google_cache_path(family: str, bold: bool, italic: bool, text: str) -> Path:
    digest = hashlib.sha256(f"{family}\0{int(bold)}\0{int(italic)}\0{text}".encode()).hexdigest()
    return _FONT_CACHE_DIRECTORY / f"google-{digest}.ttf"


def _select_google_ttf(css: str, bold: bool, italic: bool) -> str:
    desired_style = "italic" if italic else "normal"
    desired_weight = "700" if bold else "400"
    for block in re.findall(r"@font-face\s*\{(.*?)\}", css, flags=re.DOTALL):
        style_match = re.search(r"font-style:\s*([^;]+);", block)
        weight_match = re.search(r"font-weight:\s*([^;]+);", block)
        url_match = re.search(r"src:\s*url\(([^)]+)\)\s*format\(['\"]truetype['\"]\)", block)
        if (
            style_match
            and weight_match
            and url_match
            and style_match.group(1).strip() == desired_style
            and desired_weight in weight_match.group(1).split()
        ):
            return url_match.group(1).strip().strip("'\"")
    raise dependency(
        "Google Fonts did not provide a TrueType file for the selected style; choose another font."
    )
