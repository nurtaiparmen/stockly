"""Database URL handling: SQLite for development and tests, PostgreSQL (Neon) in production."""

import pytest
from sqlalchemy import Engine

from app import database
from app.config import DEFAULT_DATABASE_URL, Settings
from app.database import create_db_engine, normalize_database_url


@pytest.mark.parametrize(
    ("given", "expected"),
    [
        ("postgres://user:pw@host/db", "postgresql://user:pw@host/db"),
        ("postgresql://user:pw@host/db", "postgresql://user:pw@host/db"),
        ("  postgres://user:pw@host/db?sslmode=require \n", "postgresql://user:pw@host/db?sslmode=require"),
        ("postgresql+psycopg2://user:pw@host/db", "postgresql+psycopg2://user:pw@host/db"),
        ("sqlite:///./local.db", "sqlite:///./local.db"),
    ],
)
def test_normalize_database_url(given: str, expected: str) -> None:
    assert normalize_database_url(given) == expected


def _capture_create_engine(monkeypatch: pytest.MonkeyPatch) -> dict:
    """Record what create_db_engine hands to SQLAlchemy, without opening any connection."""
    captured: dict = {}
    real_create_engine = database.create_engine

    def fake(url: str, **kwargs):  # noqa: ANN202
        captured["url"] = url
        captured["kwargs"] = kwargs
        return real_create_engine(url, **kwargs)

    monkeypatch.setattr(database, "create_engine", fake)
    return captured


def test_sqlite_engine_allows_use_from_other_threads(monkeypatch: pytest.MonkeyPatch) -> None:
    captured = _capture_create_engine(monkeypatch)

    engine = create_db_engine("sqlite:///./some-file.db")

    assert isinstance(engine, Engine)
    assert captured["kwargs"]["connect_args"] == {"check_same_thread": False}


def test_postgres_engine_gets_no_sqlite_arguments(monkeypatch: pytest.MonkeyPatch) -> None:
    captured = _capture_create_engine(monkeypatch)

    engine = create_db_engine("postgres://user:pw@ep-test.neon.tech/neondb?sslmode=require")

    assert engine.dialect.name == "postgresql"
    assert captured["url"].startswith("postgresql://user:pw@ep-test.neon.tech/")  # postgres:// was rewritten
    assert "connect_args" not in captured["kwargs"]  # psycopg2 rejects check_same_thread
    assert captured["kwargs"]["pool_pre_ping"] is True  # Neon closes idle connections
    assert captured["kwargs"]["pool_recycle"] > 0
    assert "poolclass" not in captured["kwargs"]


def test_in_memory_sqlite_still_shares_one_connection() -> None:
    engine = create_db_engine("sqlite://")

    assert engine.pool.__class__.__name__ == "StaticPool"


@pytest.mark.parametrize("url", ["mysql://user@host/db", "", "   ", "not a url"])
def test_unsupported_database_urls_are_rejected(url: str) -> None:
    with pytest.raises(ValueError):
        create_db_engine(url)


def test_settings_read_the_database_url_and_password_from_the_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FRESHPRICE_DATABASE_URL", "postgres://u:p@h/db")
    monkeypatch.setenv("STOCKLY_PASSWORD", "  secret  ")

    settings = Settings.from_env()

    assert settings.database_url == "postgres://u:p@h/db"  # normalised later, by create_db_engine
    assert settings.password == "secret"
    assert "secret" not in repr(settings) and "u:p@h" not in repr(settings)  # never printed by accident


def test_blank_environment_variables_fall_back_to_the_defaults(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FRESHPRICE_DATABASE_URL", "   ")
    monkeypatch.delenv("STOCKLY_PASSWORD", raising=False)

    settings = Settings.from_env()

    assert settings.database_url == DEFAULT_DATABASE_URL
    assert settings.password == ""


# --- Which database is really in use (diagnostics for "the site shows 0 products") ---


@pytest.mark.parametrize(
    ("given", "expected"),
    [
        ("postgres://neondb_owner:npg_secret@ep-x.neon.tech/neondb?sslmode=require",
         "postgresql://neondb_owner:***@ep-x.neon.tech/neondb?sslmode=require"),
        ("sqlite:///./local.db", "sqlite:///./local.db"),
        ("not a url", "<unparsable database URL>"),
    ],
)
def test_describe_database_url_hides_the_password(given: str, expected: str) -> None:
    assert database.describe_database_url(given) == expected


def test_on_render_the_app_refuses_to_start_without_postgresql() -> None:
    from app.main import DatabaseNotConfiguredError, check_production_database

    with pytest.raises(DatabaseNotConfiguredError, match="FRESHPRICE_DATABASE_URL"):
        check_production_database("sqlite", {"RENDER": "true"})
    check_production_database("postgresql", {"RENDER": "true"})  # the real setup
    check_production_database("sqlite", {})  # local development and tests
    check_production_database("sqlite", {"RENDER": " "})


def test_create_app_on_render_with_an_empty_database_variable_fails(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.main import DatabaseNotConfiguredError, create_app

    monkeypatch.setenv("RENDER", "true")
    with pytest.raises(DatabaseNotConfiguredError):
        create_app(Settings(database_url="sqlite://"))
