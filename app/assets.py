"""Static files with versioned addresses, so a deploy never leaves old scripts or styles on a phone.

Every page links static files as `/static/<path>?v=<build version>`. The build version is a short hash
of every static file and of the service worker, so any deploy that changes one of them changes every
address, and browsers (and the service worker) fetch the new files instead of reusing old copies.

Caching headers:
- a file asked for with the current version -> `public, max-age=31536000, immutable` (it can never change
  under that address);
- anything else (no version, an old version, the offline page, manifest icons) -> `no-cache`: the browser
  must check with the server every time (a cheap 304 when nothing changed), never guess from the file age.
"""

import hashlib
from functools import cache
from pathlib import Path
from urllib.parse import parse_qs

from fastapi.staticfiles import StaticFiles
from jinja2 import pass_context
from starlette.responses import Response
from starlette.types import Scope

APP_DIR = Path(__file__).resolve().parent
STATIC_DIR = APP_DIR / "static"
SERVICE_WORKER_FILE = APP_DIR / "pwa" / "sw.js"
VERSION_PARAM = "v"

IMMUTABLE = "public, max-age=31536000, immutable"
REVALIDATE = "no-cache"


@cache
def build_version() -> str:
    """Short hash of the service worker and every static file: it changes whenever a deploy changes any of them."""
    digest = hashlib.sha256()
    files = [SERVICE_WORKER_FILE, *sorted(path for path in STATIC_DIR.rglob("*") if path.is_file())]
    for path in files:
        digest.update(path.name.encode())
        digest.update(path.read_bytes())
    return digest.hexdigest()[:12]


@pass_context
def static_url(context: dict, path: str) -> str:
    """Jinja global: `{{ static_url('css/app.css') }}` -> `/static/css/app.css?v=<build version>`."""
    url = context["request"].url_for("static", path=path).include_query_params(**{VERSION_PARAM: build_version()})
    return str(url)


class VersionedStaticFiles(StaticFiles):
    """StaticFiles that sets Cache-Control from the `v` query parameter (see the module docstring)."""

    async def get_response(self, path: str, scope: Scope) -> Response:
        response = await super().get_response(path, scope)
        query = parse_qs(scope.get("query_string", b"").decode("latin-1"))
        current = query.get(VERSION_PARAM, [""])[0] == build_version()
        response.headers["Cache-Control"] = IMMUTABLE if current and response.status_code in (200, 304) else REVALIDATE
        return response
