"""Google Fonts for managed editors. Run separately, with no workspace or credentials."""

from __future__ import annotations

import hashlib
import io
import json
import re
import sqlite3
import threading
import time
from collections.abc import Callable
from contextlib import closing
from pathlib import Path
from urllib.parse import urlencode

import httpx
import uvicorn
from fontTools.ttLib import TTFont  # type: ignore[import-untyped]
from PIL import ImageFont
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import Response
from starlette.routing import Route

from .errors import EditorError, dependency
from .font_service import (
    _GOOGLE_CSS_URL,
    _GOOGLE_METADATA_URL,
    _MAX_FONT_DOWNLOAD_BYTES,
    _MAX_FONT_RESPONSE_BYTES,
    FONT_SOCKET,
    _font_id,
    _select_google_ttf,
    bounded_get,
)

CACHE_DIRECTORY = Path("/var/cache/image-editor-fonts")
_CATALOG_TTL = 24 * 3600
_FACE_TTL = 30 * _CATALOG_TTL
_MAX_FACE_BYTES = 512 * 1024 * 1024
_FACE_PATH = re.compile(r"/v1/faces/([a-f0-9]{64})/(400i?|700i?)")
_FONT_URL = re.compile(r"https://fonts\.gstatic\.com/s/[\w-]+/v[0-9]+/[\w.-]+\.ttf", re.ASCII)


def _catalog(data: bytes) -> bytes:
    # Only keep fields used by font_search. In particular, never take a URL from
    # metadata or a family name from an editor.
    payload = json.loads(data.decode().removeprefix(")]}'\n"))
    if not isinstance(payload, dict) or not isinstance(payload.get("familyMetadataList"), list):
        raise dependency("Invalid Google Fonts metadata.")
    families = []
    for item in payload["familyMetadataList"]:
        if not isinstance(item, dict):
            continue
        family, fonts = item.get("family"), item.get("fonts")
        if (
            not isinstance(family, str)
            or not re.fullmatch(r"[\w .&'’-]{1,128}", family)
            or not isinstance(fonts, dict)
        ):
            continue
        variants = dict.fromkeys(v for v in ("400", "400i", "700", "700i") if v in fonts)
        if not variants:
            continue
        subsets = item.get("subsets")
        families.append(
            {
                "family": family,
                "fonts": variants,
                "axes": bool(item.get("axes")),
                "subsets": [
                    s for s in subsets if isinstance(s, str) and re.fullmatch(r"[\w-]{1,64}", s)
                ]
                if isinstance(subsets, list)
                else [],
            }
        )
    if not families:
        raise dependency("Empty Google Fonts metadata.")
    return json.dumps({"familyMetadataList": families}, separators=(",", ":")).encode()


def _validate_face(data: bytes) -> None:
    # Both consumers must work: Pillow for the preview, fontTools for editable PSD.
    try:
        if not data.startswith(b"\x00\x01\x00\x00"):
            raise ValueError("Expected TrueType")
        with TTFont(io.BytesIO(data)) as font:
            if not font["name"].getDebugName(6) or not font.getBestCmap():
                raise ValueError("Missing font metadata")
        ImageFont.truetype(io.BytesIO(data), 12).getmetrics()
    except Exception as exc:
        raise dependency("Unusable Google Fonts response.") from exc


class FontBroker:
    """Single broker per cache. SQLite commits only verified complete entries."""

    def __init__(self, directory: Path, upstream: httpx.Client) -> None:
        self.upstream = upstream
        self.db = directory / "fonts-v1.sqlite3"
        self.catalog_lock = threading.Lock()
        self.face_locks = [threading.Lock() for _ in range(16)]
        self.retry_at: dict[str, float] = {}
        with closing(sqlite3.connect(self.db)) as db:
            db.execute(
                "CREATE TABLE IF NOT EXISTS cache (key TEXT PRIMARY KEY, "
                "body BLOB NOT NULL, digest BLOB NOT NULL, "
                "updated REAL NOT NULL, used REAL NOT NULL)"
            )

    def _cached(self, key: str, ttl: int, fetch: Callable[[], bytes]) -> bytes:
        # Keep network requests out of database transactions. A bad refresh
        # cannot replace a working copy or prevent another family being read.
        now = time.time()
        with closing(sqlite3.connect(self.db)) as db:
            row = db.execute("SELECT body,digest,updated FROM cache WHERE key=?", (key,)).fetchone()
            if row and hashlib.sha256(row[0]).digest() != row[1]:
                row = None
            if row and (now - row[2] < ttl or now < self.retry_at.get(key, 0)):
                if key != "catalog":
                    with db:
                        db.execute("UPDATE cache SET used=? WHERE key=?", (now, key))
                return bytes(row[0])
            try:
                body = fetch()
            except (EditorError, httpx.HTTPError, ValueError):
                if not row:
                    raise
                self.retry_at[key] = now + 300
                return bytes(row[0])
            self.retry_at.pop(key, None)
            with db:
                db.execute(
                    "INSERT OR REPLACE INTO cache VALUES(?,?,?,?,?)",
                    (key, body, hashlib.sha256(body).digest(), now, now),
                )
                if key != "catalog":
                    # Evict least recently used faces. SQLite reuses freed pages.
                    db.execute(
                        "DELETE FROM cache WHERE key IN (SELECT key FROM "
                        "(SELECT key, sum(length(body)) OVER (ORDER BY used DESC, key) AS size "
                        "FROM cache WHERE key != 'catalog') WHERE size > ?)",
                        (_MAX_FACE_BYTES,),
                    )
            return body

    def catalog(self) -> bytes:
        with self.catalog_lock:
            return self._cached(
                "catalog",
                _CATALOG_TTL,
                lambda: _catalog(
                    bounded_get(self.upstream, _GOOGLE_METADATA_URL, _MAX_FONT_RESPONSE_BYTES)
                ),
            )

    def _download(self, key: str, variant: str) -> bytes:
        for item in json.loads(self.catalog())["familyMetadataList"]:
            if _font_id("google", item["family"]) == "google:" + key:
                break
        else:
            raise KeyError
        if variant not in item["fonts"]:
            raise KeyError
        italic = variant.endswith("i")
        weight = variant[:3]
        query = urlencode(
            {
                "family": f"{item['family']}:ital,wght@{int(italic)},{weight}",
                "display": "block",
            }
        )
        css = bounded_get(self.upstream, f"{_GOOGLE_CSS_URL}?{query}", 256 * 1024)
        url = _select_google_ttf(css.decode(), weight == "700", italic)
        if not _FONT_URL.fullmatch(url):
            raise dependency("Unexpected Google Fonts asset URL.")
        body = bounded_get(self.upstream, url, _MAX_FONT_DOWNLOAD_BYTES)
        _validate_face(body)
        return body

    def get(self, request: Request) -> Response:
        path = request.scope["path"]
        if request.scope["query_string"] or request.method != "GET":
            return Response(status_code=400)
        try:
            if path == "/v1/catalog":
                return Response(self.catalog(), media_type="application/json")
            match = _FACE_PATH.fullmatch(path)
            if match is None:
                return Response(status_code=404)
            key, variant = match.groups()
            with self.face_locks[int(key[0], 16)]:
                data = self._cached(
                    f"{key}-{variant}", _FACE_TTL, lambda: self._download(key, variant)
                )
            return Response(data, media_type="font/ttf")
        except KeyError:
            return Response(status_code=404)
        except (sqlite3.Error, EditorError, httpx.HTTPError, ValueError):
            return Response(status_code=503)

    def app(self) -> Starlette:
        return Starlette(routes=[Route("/{path:path}", self.get, methods=["GET"])])


def main() -> None:
    # Only the broker has write access to the socket and cache volumes.
    with httpx.Client(timeout=10, trust_env=False, follow_redirects=False) as client:
        broker = FontBroker(CACHE_DIRECTORY, client)
        uvicorn.run(
            broker.app(),
            uds=str(FONT_SOCKET),
            access_log=False,
            proxy_headers=False,
            ws="none",
            limit_concurrency=12,
            timeout_keep_alive=2,
        )


if __name__ == "__main__":
    main()
