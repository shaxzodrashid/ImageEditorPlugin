from __future__ import annotations

import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path

import httpx
import pytest
from starlette.testclient import TestClient

from image_editor_plugin import font_broker, server
from image_editor_plugin.errors import EditorError
from image_editor_plugin.font_broker import FontBroker
from image_editor_plugin.font_service import FontService, _font_id, _local_font_paths
from image_editor_plugin.models import (
    FontSearchOptions,
    FontSource,
    RichTextLayerOptions,
    RichTextStyle,
)
from image_editor_plugin.security import WorkspaceRegistry
from image_editor_plugin.text_renderer import RichTextRenderer

FONT_ID = _font_id("google", "Example Sans")
REGULAR = f"/v1/faces/{FONT_ID[7:]}/400"
ASSET = "https://fonts.gstatic.com/s/examplesans/v3/regular.ttf"


@pytest.fixture(scope="module")
def face() -> bytes:
    for path in _local_font_paths():
        if path.suffix.lower() == ".ttf":
            data = path.read_bytes()
            try:
                font_broker._validate_face(data)
            except EditorError:
                continue
            return data
    pytest.fail("No renderable system TTF")


class Google:
    def __init__(self, face: bytes):
        self.face = face
        self.url = ASSET
        self.requests: list[httpx.Request] = []
        self.offline = False

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if self.offline:
            raise httpx.ConnectError("no network")
        if str(request.url) == "https://fonts.google.com/metadata/fonts":
            return httpx.Response(
                200,
                json={
                    "familyMetadataList": [
                        {"family": "Example Sans", "fonts": {"400": {}, "700": {}, "700i": {}}},
                        {"family": "illegal:text", "fonts": {"400": {}}},
                    ]
                },
            )
        if request.url.host == "fonts.googleapis.com" and request.url.path == "/css2":
            family = request.url.params["family"]
            style = "italic" if "@1," in family else "normal"
            return httpx.Response(
                200,
                text=(
                    f"@font-face {{font-style: {style}; font-weight: {family[-3:]}; "
                    f"src: url({self.url}) format('truetype');}}"
                ),
            )
        assert str(request.url) == ASSET
        return httpx.Response(200, content=self.face)


def managed(broker: httpx.Client | None) -> FontService:
    def unexpected(request: httpx.Request) -> httpx.Response:
        pytest.fail(f"Managed editor made a direct HTTP request to {request.url.host}")

    service = FontService(httpx.Client(transport=httpx.MockTransport(unexpected)))
    service.configure_managed(broker)
    service._local_faces = []
    return service


def test_managed_search_render_and_restart_offline(
    tmp_path: Path, face: bytes, monkeypatch: pytest.MonkeyPatch
) -> None:
    google = Google(face)
    registry = WorkspaceRegistry()
    registry.bind_managed_root(str(tmp_path))
    monkeypatch.setattr(server, "registry", registry)
    with httpx.Client(transport=httpx.MockTransport(google)) as upstream:
        for attempt, text in enumerate(("private first poster", "second design")):
            with TestClient(FontBroker(tmp_path, upstream).app()) as client:
                service = managed(client)
                monkeypatch.setattr(server, "font_service", service)
                assert (
                    "installed and Google Fonts search"
                    in (server.system_capabilities()["outputs"]["operations"])
                )
                for source in [FontSource.ALL, FontSource.GOOGLE]:
                    result = server.font_search("Example", FontSearchOptions(source=source))
                    assert result["ok"] and not result["warnings"]
                    assert result["outputs"]["source"] == source
                    assert result["outputs"]["results"][0]["font_id"] == FONT_ID
                text_options = RichTextLayerOptions.model_validate(
                    {"runs": [{"text": text, "style": {"font_id": FONT_ID, "font_size": 22}}]}
                )
                rendered = RichTextRenderer(service).render(text_options, tmp_path / "text.png")
                assert rendered.width > 0 and rendered.content.fonts[0].postscript_name
                assert len(google.requests) == 3
                assert google.requests[1].url.params == httpx.QueryParams(
                    {"family": "Example Sans:ital,wght@0,400", "display": "block"}
                )
                if attempt == 0:
                    google.offline = True
    assert b"private first poster" not in (tmp_path / "fonts-v1.sqlite3").read_bytes()


def test_cache_deduplicates_concurrent_fetches_and_repairs_corruption(
    tmp_path: Path, face: bytes
) -> None:
    google = Google(face)
    with httpx.Client(transport=httpx.MockTransport(google)) as upstream:
        broker = FontBroker(tmp_path, upstream)
        with TestClient(broker.app()) as client, ThreadPoolExecutor(4) as workers:
            responses = list(workers.map(client.get, [REGULAR] * 4))
            assert all(response.content == face for response in responses)
            assert len(google.requests) == 3
            with closing(sqlite3.connect(broker.db)) as db, db:
                db.execute("UPDATE cache SET body=x'00' WHERE key!='catalog'")
            assert client.get(REGULAR).content == face
            assert len(google.requests) == 5
            with closing(sqlite3.connect(broker.db)) as db, db:
                db.execute("UPDATE cache SET updated=0")
            google.offline = True
            assert client.get("/v1/catalog").is_success
            assert client.get(REGULAR).content == face
            assert len(google.requests) == 7
            assert client.get(REGULAR).content == face
            assert len(google.requests) == 7


def test_cache_separates_styles_and_bounds_storage(
    tmp_path: Path, face: bytes, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(font_broker, "_MAX_FACE_BYTES", len(face))
    google = Google(face)
    with (
        httpx.Client(transport=httpx.MockTransport(google)) as upstream,
        TestClient(FontBroker(tmp_path, upstream).app()) as client,
    ):
        assert client.get(REGULAR).is_success
        editor = managed(client)
        assert editor.font_for_style(RichTextStyle(font_id=FONT_ID, bold=True, italic=True), "x")
        assert google.requests[-2].url.params["family"] == "Example Sans:ital,wght@1,700"
        google.offline = True
        assert client.get(REGULAR.replace("/400", "/700i")).is_success
        assert client.get(REGULAR).status_code == 503


@pytest.mark.parametrize(
    "asset",
    [
        "http://fonts.gstatic.com/s/examplesans/v3/regular.ttf",
        "https://fonts.gstatic.com.other.invalid/s/examplesans/v3/regular.ttf",
        "https://fonts.gstatic.com:443/s/examplesans/v3/regular.ttf",
        ASSET + "?query=unsafe",
    ],
)
def test_rejects_unapproved_urls_and_non_catalog_requests(tmp_path: Path, asset: str) -> None:
    google = Google(b"")
    google.url = asset
    with (
        httpx.Client(transport=httpx.MockTransport(google)) as upstream,
        TestClient(FontBroker(tmp_path, upstream).app()) as client,
    ):
        assert client.get(REGULAR + "?text=private").status_code == 400
        assert client.get("/v1/faces/custom/400").status_code == 404
        assert client.post(REGULAR).status_code == 405
        assert not google.requests
        assert client.get(f"/v1/faces/{'0' * 64}/400").status_code == 404
        assert client.get(REGULAR + "i").status_code == 404
        assert client.get(REGULAR).status_code == 503
        assert len(google.requests) == 2


def test_rejects_redirect_and_invalid_or_oversized_face(
    tmp_path: Path, face: bytes, monkeypatch: pytest.MonkeyPatch
) -> None:
    google = Google(b"invalid")
    redirect = True

    def handler(request: httpx.Request) -> httpx.Response:
        if redirect:
            assert request.url.host == "fonts.google.com"
            return httpx.Response(302, headers={"location": "https://other.invalid/"})
        return google(request)

    with (
        httpx.Client(transport=httpx.MockTransport(handler), follow_redirects=True) as upstream,
        TestClient(FontBroker(tmp_path, upstream).app()) as client,
    ):
        assert client.get("/v1/catalog").status_code == 503
        redirect = False
        assert client.get(REGULAR).status_code == 503
        google.face = face
        with monkeypatch.context() as m:
            m.setattr(font_broker, "_MAX_FONT_DOWNLOAD_BYTES", 8)
            assert client.get(REGULAR).status_code == 503
        assert client.get(REGULAR).content == face


def test_managed_outage_keeps_local_search_and_never_uses_direct_google(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def outage(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("private diagnostic")

    with httpx.Client(base_url="http://broker", transport=httpx.MockTransport(outage)) as broker:
        service = managed(broker)
        monkeypatch.setattr(server, "font_service", service)
        response = server.font_search("Example")
        assert response["ok"] and response["warnings"]
        assert response["outputs"]["source"] == "local"
        failed = server.font_search("Example", FontSearchOptions(source=FontSource.GOOGLE))
        assert failed["error"]["code"] == "PROVIDER_UNAVAILABLE"
        assert failed["error"]["retryable"] and "private diagnostic" not in str(failed)
        with pytest.raises(EditorError, match="service is unavailable"):
            service.font_for_style(RichTextStyle(font_id=FONT_ID), "Hello")
        service.use_local_fonts_only()
        disabled = server.font_search("Example")
        assert disabled["outputs"]["source"] == "local" and disabled["warnings"]
        assert service.google_mode == "disabled"
        assert (
            server.font_search("Example", FontSearchOptions(source=FontSource.GOOGLE))["error"][
                "code"
            ]
            == "UNSUPPORTED_FEATURE"
        )
