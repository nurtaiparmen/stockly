from collections.abc import Iterator
from datetime import date

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from app.config import Settings
from app.dependencies import get_today
from app.main import create_app
from app.services import stores as stores_service

TEST_TODAY = date(2026, 12, 1)


@pytest.fixture
def app() -> FastAPI:
    """Fresh app with an isolated in-memory SQLite database per test."""
    application = create_app(Settings(database_url="sqlite://"))
    application.dependency_overrides[get_today] = lambda: TEST_TODAY
    return application


@pytest.fixture
def client(app: FastAPI) -> Iterator[TestClient]:
    # Context manager runs the lifespan, which creates the tables.
    with TestClient(app) as test_client:
        yield test_client


@pytest.fixture
def db_session(app: FastAPI, client: TestClient) -> Iterator[Session]:
    """Direct session on the same database the client uses."""
    session: Session = app.state.session_factory()
    stores_service.use_default_store(session)  # same store as a web/API request without a choice
    try:
        yield session
    finally:
        session.close()
