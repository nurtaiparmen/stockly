import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.exceptions import BusinessRuleError, ConflictError, NotFoundError


def test_health_endpoint(client: TestClient) -> None:
    response = client.get("/api/v1/health")

    assert response.status_code == 200
    assert response.json() == {"status": "ok", "database": "ok", "foreign_keys": True, "backend": "sqlite"}


def test_sqlite_foreign_keys_are_enforced(db_session: Session) -> None:
    db_session.execute(text("CREATE TABLE parent (id INTEGER PRIMARY KEY)"))
    db_session.execute(
        text("CREATE TABLE child (id INTEGER PRIMARY KEY, parent_id INTEGER NOT NULL REFERENCES parent(id))")
    )
    db_session.commit()

    with pytest.raises(IntegrityError):
        db_session.execute(text("INSERT INTO child (id, parent_id) VALUES (1, 999)"))
        db_session.commit()
    db_session.rollback()


def test_dashboard_renders_in_russian(client: TestClient) -> None:
    response = client.get("/")

    assert response.status_code == 200
    assert "text/html" in response.headers["content-type"]
    assert '<html lang="ru">' in response.text
    assert "Панель управления" in response.text
    assert "/static/vendor/bootstrap/bootstrap.min.css" in response.text


def test_bootstrap_is_served_locally(client: TestClient) -> None:
    css = client.get("/static/vendor/bootstrap/bootstrap.min.css")
    js = client.get("/static/vendor/bootstrap/bootstrap.bundle.min.js")

    assert css.status_code == 200
    assert js.status_code == 200


@pytest.mark.parametrize(
    ("error", "status_code", "code"),
    [
        (NotFoundError("Batch 1 not found"), 404, "not_found"),
        (ConflictError("Insufficient stock"), 409, "conflict"),
        (BusinessRuleError("Batch is expired"), 422, "business_rule_violation"),
    ],
)
def test_domain_errors_map_to_http(app: FastAPI, error, status_code: int, code: str) -> None:
    @app.get("/api/_test/raise")
    def _raise() -> None:
        raise error

    @app.get("/_test/raise")
    def _raise_on_a_page() -> None:
        raise error

    with TestClient(app) as test_client:
        response = test_client.get("/api/_test/raise")
        page = test_client.get("/_test/raise")

    assert response.status_code == status_code
    assert response.json() == {"error": code, "detail": error.message}
    # Outside /api/ the same error is a Russian page, not JSON.
    assert page.status_code == status_code
    assert page.headers["content-type"].startswith("text/html") and 'id="error-page"' in page.text
