from __future__ import annotations

from pathlib import Path

import httpx
import pytest
from PIL import ImageFont

from image_editor_plugin import font_service as font_module
from image_editor_plugin.errors import EditorError
from image_editor_plugin.font_service import FontService, _local_font_paths, _LocalFace
from image_editor_plugin.models import FontSearchOptions, FontSource, RichTextStyle


def _fixture_font() -> tuple[Path, str, str]:
    for path in _local_font_paths():
        try:
            font = ImageFont.truetype(path, 12)
            family, style = font.getname()
        except OSError:
            continue
        if isinstance(family, str) and isinstance(style, str):
            return path, family, style
    raise AssertionError("A usable system font is required for rich-text rendering tests.")


def test_searches_and_applies_a_local_font() -> None:
    path, family, style_name = _fixture_font()
    service = FontService()
    service._local_faces = [_LocalFace(family, style_name, path)]

    result = service.search(family, FontSearchOptions(source=FontSource.LOCAL))

    assert result[0]["source"] == "local"
    selected = service.font_for_style(
        RichTextStyle(font_id=result[0]["font_id"], font_size=37), "Local"
    )
    assert selected.getname()[0] == family


def test_managed_font_service_uses_only_installed_fonts() -> None:
    def reject_request(request: httpx.Request) -> httpx.Response:
        raise AssertionError(f"Managed font request made a network call to {request.url.host}")

    path, family, style_name = _fixture_font()
    with httpx.Client(transport=httpx.MockTransport(reject_request)) as client:
        service = FontService(client)
        service._local_faces = [_LocalFace(family, style_name, path)]
        service.use_local_fonts_only()

        assert service.search(family, FontSearchOptions())[0]["source"] == "local"
        with pytest.raises(EditorError, match="Google Fonts are disabled"):
            service.search(family, FontSearchOptions(source=FontSource.GOOGLE))
        with pytest.raises(EditorError, match="Google Fonts are disabled"):
            service.font_for_style(RichTextStyle(font_id="google:" + "a" * 64), "Managed")


def test_searches_and_downloads_a_google_font_subset(tmp_path: Path, monkeypatch) -> None:
    path, _, _ = _fixture_font()
    font_bytes = path.read_bytes()
    metadata = b'{"familyMetadataList":[{"family":"Example Sans","fonts":{"400":{},"700":{}}}]}'
    css = (
        b"@font-face { font-family: 'Example Sans'; font-style: normal; font-weight: 400; "
        b"src: url(https://fonts.gstatic.com/s/example.ttf) format('truetype'); }"
    )
    calls: list[str] = []

    class FakeClient:
        def get(self, url: str, *, headers: dict[str, str]) -> httpx.Response:
            calls.append(url)
            content = (
                metadata
                if url == "https://fonts.google.com/metadata/fonts"
                else css
                if url.startswith("https://fonts.googleapis.com/css2?")
                else font_bytes
            )
            return httpx.Response(200, content=content, request=httpx.Request("GET", url))

    monkeypatch.setattr(font_module, "_FONT_CACHE_DIRECTORY", tmp_path / "fonts")
    service = FontService(FakeClient())
    result = service.search("example", FontSearchOptions(source=FontSource.GOOGLE))

    assert result == [
        {
            "font_id": result[0]["font_id"],
            "family": "Example Sans",
            "source": "google",
            "available_styles": ["Regular", "Bold"],
            "subsets": [],
            "variable": False,
        }
    ]
    selected = service.font_for_style(
        RichTextStyle(font_id=result[0]["font_id"], font_size=31), "Online text"
    )
    assert selected.getlength("Online text") > 0
    assert any("fonts.gstatic.com" in url for url in calls)
