"""PWA endpoints served from the site root: the web app manifest and the service worker.

The service worker must live at `/sw.js` (not under `/static/`) so that its scope covers the whole site.
"""

import hashlib
from functools import cache
from pathlib import Path

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse, Response

router = APIRouter()

SERVICE_WORKER_FILE = Path(__file__).resolve().parents[2] / "pwa" / "sw.js"
STATIC_DIR = Path(__file__).resolve().parents[2] / "static"
VERSION_PLACEHOLDER = "__BUILD_VERSION__"

THEME_COLOR = "#198754"  # Bootstrap "success", the navbar colour
BACKGROUND_COLOR = "#f8f9fa"  # Bootstrap "body-tertiary", the page background

# Browsers must re-check these on every load so that updates reach installed apps quickly.
NO_CACHE_HEADERS = {"Cache-Control": "no-cache"}


@router.get("/manifest.json", name="pwa_manifest")
def manifest(request: Request) -> JSONResponse:
    def static(path: str) -> str:
        return request.url_for("static", path=path).path

    def icon(path: str, sizes: str, mime: str = "image/png", purpose: str = "any") -> dict[str, str]:
        return {"src": static(path), "sizes": sizes, "type": mime, "purpose": purpose}

    root = request.url_for("dashboard").path
    content = {
        "id": root,
        "name": "Stockly",
        "short_name": "Stockly",
        "description": "Учёт остатков, сроков годности и цен в продуктовом магазине: меньше списаний, больше продаж.",
        "lang": "ru",
        "dir": "ltr",
        "start_url": root,
        "scope": root,
        "display": "standalone",
        "theme_color": THEME_COLOR,
        "background_color": BACKGROUND_COLOR,
        "categories": ["business", "productivity"],
        "icons": [
            icon("icons/icon.svg", "any", mime="image/svg+xml"),
            icon("icons/icon-192.png", "192x192"),
            icon("icons/icon-512.png", "512x512"),
            icon("icons/icon-maskable-512.png", "512x512", purpose="maskable"),
        ],
    }
    return JSONResponse(content, media_type="application/manifest+json", headers=NO_CACHE_HEADERS)


@cache
def build_version() -> str:
    """Short hash of the service worker and every static file: it changes whenever a deploy changes any of them."""
    digest = hashlib.sha256()
    files = [SERVICE_WORKER_FILE, *sorted(path for path in STATIC_DIR.rglob("*") if path.is_file())]
    for path in files:
        digest.update(path.name.encode())
        digest.update(path.read_bytes())
    return digest.hexdigest()[:12]


@router.get("/sw.js", name="pwa_service_worker")
def service_worker() -> Response:
    script = SERVICE_WORKER_FILE.read_text(encoding="utf-8").replace(VERSION_PLACEHOLDER, build_version())
    return Response(script, media_type="text/javascript", headers=NO_CACHE_HEADERS)
