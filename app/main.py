"""Stockly application factory.

Run locally:  uvicorn app.main:app --reload
"""

import logging
import os
from collections.abc import AsyncIterator, Mapping
from contextlib import asynccontextmanager

from fastapi import FastAPI

from app.assets import STATIC_DIR, VersionedStaticFiles
from app.auth import install_auth
from app.config import Settings
from app.database import create_db_engine, create_session_factory, describe_database_url, init_db
from app.errors import install_error_handlers
from app.routers.api import api_router
from app.routers.web import web_router


logger = logging.getLogger("uvicorn.error")  # uvicorn prints this logger, so the line shows up in Render's logs


class DatabaseNotConfiguredError(RuntimeError):
    """The app runs on Render but would silently use a throw-away SQLite file instead of Neon."""


def check_production_database(backend: str, environ: Mapping[str, str] | None = None) -> None:
    """On Render (which sets RENDER=true) an empty or misspelled FRESHPRICE_DATABASE_URL would fall back
    to SQLite on the service's temporary disk: the site opens with an empty «Демо-магазин» and loses
    everything on the next deploy. Refuse to start instead, so the mistake shows up at once."""
    environ = os.environ if environ is None else environ
    if environ.get("RENDER", "").strip() and backend != "postgresql":
        raise DatabaseNotConfiguredError(
            "FRESHPRICE_DATABASE_URL is empty or not PostgreSQL on Render: set it to the Neon connection "
            "string (Dashboard -> Environment). Refusing to start on a temporary SQLite file."
        )


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or Settings.from_env()
    engine = create_db_engine(settings.database_url)
    check_production_database(engine.dialect.name)

    @asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
        logger.info("Stockly database: %s", describe_database_url(settings.database_url))
        init_db(engine)
        yield
        engine.dispose()

    app = FastAPI(title=settings.app_name, debug=settings.debug, lifespan=lifespan)
    app.state.settings = settings
    app.state.engine = engine
    app.state.session_factory = create_session_factory(engine)

    install_error_handlers(app)  # JSON for /api/, Russian HTML pages for everything else

    install_auth(app, settings.password)
    app.mount("/static", VersionedStaticFiles(directory=STATIC_DIR), name="static")
    app.include_router(api_router)
    app.include_router(web_router)
    return app


app = create_app()
