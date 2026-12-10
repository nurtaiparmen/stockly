"""Jinja2 environment shared by all HTML routers."""

from pathlib import Path
from typing import Any

from fastapi import Request
from fastapi.templating import Jinja2Templates

from app.assets import static_url
from app.auth import request_principal
from app.services import stores as stores_service

TEMPLATES_DIR = Path(__file__).resolve().parent / "templates"

# Pages that are safe to come back to after switching store (no record id in the address).
RETURN_PATHS = ("/", "/products", "/batches", "/movements")


def safe_return_path(value: str | None) -> str:
    """Where to go after switching store: one of the list pages, never an outside address."""
    path = (value or "").split("?", 1)[0].split("#", 1)[0]
    return path if path in RETURN_PATHS else "/"


def _store_context(request: Request) -> dict[str, Any]:
    """Variables for the store switcher in the page header, available in every template.

    A store sign-in sees only its own store: no switcher, no other store names anywhere on the page.
    """
    store = getattr(request.state, "store", None)
    session = getattr(request.state, "db", None)
    store_locked = not request_principal(request).is_owner
    if store is None or session is None:
        options = []
    elif store_locked:
        options = [store]
    else:
        options = stores_service.list_stores(session)
    return {
        "current_store": store,
        "store_locked": store_locked,
        "store_options": options,
        "store_return_path": safe_return_path(request.url.path),
        "auth_enabled": bool(request.app.state.settings.password),
    }


templates = Jinja2Templates(directory=TEMPLATES_DIR, context_processors=[_store_context])
# `{{ static_url('css/app.css') }}`: versioned address, so a deploy never leaves old files on a phone (app/assets.py).
templates.env.globals["static_url"] = static_url
