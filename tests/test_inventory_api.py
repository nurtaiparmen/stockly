from datetime import date, datetime, timedelta

import pytest
from fastapi.testclient import TestClient

from app.dependencies import get_today
from tests.conftest import TEST_TODAY

CATEGORIES = "/api/v1/categories"
PRODUCTS = "/api/v1/products"
BATCHES = "/api/v1/batches"


def _days(offset: int) -> str:
    return (TEST_TODAY + timedelta(days=offset)).isoformat()


def _product(client: TestClient, sku: str = "MILK-1", name: str = "Молоко 1 л") -> int:
    category = client.post(CATEGORIES, json={"name": "Молочные", "max_discount_percent": 50})
    category_id = category.json()["id"] if category.status_code == 201 else 1
    response = client.post(
        PRODUCTS, json={"sku": sku, "name": name, "category_id": category_id, "price_minor": 45000}
    )
    assert response.status_code == 201, response.text
    return response.json()["id"]


def _payload(product_id: int, **overrides) -> dict:
    values = {
        "product_id": product_id,
        "expiration_date": _days(10),
        "quantity_received": 20,
        "unit_cost_minor": 32000,
    }
    return values | overrides


def _batch(client: TestClient, product_id: int, **overrides) -> dict:
    response = client.post(BATCHES, json=_payload(product_id, **overrides))
    assert response.status_code == 201, response.text
    return response.json()


def test_receive_batch_returns_201_with_status(client: TestClient) -> None:
    product_id = _product(client)

    response = client.post(BATCHES, json=_payload(product_id, batch_code=" lot 1 ", expiration_date=_days(2)))

    assert response.status_code == 201
    body = response.json()
    assert body | {"id": None, "created_at": None} == {
        "id": None,
        "product_id": product_id,
        "product_sku": "MILK-1",
        "product_name": "Молоко 1 л",
        "batch_code": "lot 1",
        "received_date": TEST_TODAY.isoformat(),
        "expiration_date": _days(2),
        "quantity_received": 20,
        "quantity_on_hand": 20,
        "unit_cost_minor": 32000,
        "created_at": None,
        "days_left": 2,
        "expiry_status": "critical",
        "is_red_alert": True,
    }
    created = datetime.fromisoformat(body["created_at"])
    assert created.tzinfo is not None
    assert client.get(f"{BATCHES}/{body['id']}").json() == body


def test_explicit_dates_and_on_hand_are_kept(client: TestClient) -> None:
    product_id = _product(client)

    body = _batch(
        client, product_id, received_date=_days(-5), expiration_date=_days(-1), quantity_on_hand=3
    )

    assert (body["received_date"], body["quantity_on_hand"]) == (_days(-5), 3)
    assert (body["days_left"], body["expiry_status"], body["is_red_alert"]) == (-1, "expired", True)


@pytest.mark.parametrize(
    ("offset", "status", "red"),
    [(-1, "expired", True), (0, "critical", True), (3, "critical", True), (4, "warning", False),
     (7, "warning", False), (8, "ok", False)],
)  # fmt: skip
def test_status_boundaries_over_the_api(client: TestClient, offset: int, status: str, red: bool) -> None:
    product_id = _product(client)

    body = _batch(client, product_id, received_date=_days(-30), expiration_date=_days(offset))

    assert (body["expiry_status"], body["is_red_alert"], body["days_left"]) == (status, red, offset)


def test_status_follows_the_injected_today(app, client: TestClient) -> None:
    product_id = _product(client)
    batch = _batch(client, product_id, expiration_date=_days(5))
    assert client.get(f"{BATCHES}/{batch['id']}").json()["expiry_status"] == "warning"

    app.dependency_overrides[get_today] = lambda: date(2026, 12, 6)

    later = client.get(f"{BATCHES}/{batch['id']}").json()
    assert (later["expiry_status"], later["days_left"]) == ("critical", 0)
    app.dependency_overrides[get_today] = lambda: date(2026, 12, 7)
    assert client.get(f"{BATCHES}/{batch['id']}").json()["expiry_status"] == "expired"


@pytest.mark.parametrize(
    "overrides",
    [
        {"quantity_received": 0},
        {"quantity_received": -1},
        {"quantity_received": 1.5},
        {"quantity_received": "5"},
        {"quantity_on_hand": -1},
        {"quantity_on_hand": 21},
        {"unit_cost_minor": 0},
        {"unit_cost_minor": -5},
        {"unit_cost_minor": 9.99},
        {"expiration_date": "2026-02-30"},
        {"expiration_date": "tomorrow"},
        {"expiration_date": None},
        {"received_date": _days(3), "expiration_date": _days(2)},
        {"batch_code": "x" * 65},
        {"product_id": 0},
        {"product_id": "abc"},
        {"extra": 1},
    ],
)
def test_invalid_batch_is_422_and_nothing_is_saved(client: TestClient, overrides: dict) -> None:
    product_id = _product(client)
    payload = _payload(product_id) | overrides
    if overrides.get("product_id") is not None:
        payload["product_id"] = overrides["product_id"]

    assert client.post(BATCHES, json=payload).status_code == 422
    assert client.get(BATCHES).json() == []


@pytest.mark.parametrize("missing", ["product_id", "expiration_date", "quantity_received", "unit_cost_minor"])
def test_missing_required_field_is_422(client: TestClient, missing: str) -> None:
    payload = _payload(_product(client))
    del payload[missing]

    assert client.post(BATCHES, json=payload).status_code == 422


def test_unknown_product_is_422_business_rule(client: TestClient) -> None:
    response = client.post(BATCHES, json=_payload(999))

    assert response.status_code == 422
    assert response.json()["error"] == "business_rule_violation"


def test_inactive_product_is_422(client: TestClient) -> None:
    product_id = _product(client)
    client.delete(f"{PRODUCTS}/{product_id}")

    response = client.post(BATCHES, json=_payload(product_id))

    assert response.status_code == 422
    assert "inactive" in response.json()["detail"]


def test_default_received_date_after_expiration_is_422(client: TestClient) -> None:
    product_id = _product(client)

    response = client.post(BATCHES, json=_payload(product_id, expiration_date=_days(-1)))

    assert response.status_code == 422
    assert response.json()["error"] == "business_rule_violation"


def test_get_unknown_batch_is_404(client: TestClient) -> None:
    response = client.get(f"{BATCHES}/999")

    assert response.status_code == 404
    assert response.json()["error"] == "not_found"


@pytest.mark.parametrize("batch_id", ["0", "-1", "abc", str(10**30)])
def test_malformed_batch_id_is_422(client: TestClient, batch_id: str) -> None:
    assert client.get(f"{BATCHES}/{batch_id}").status_code == 422


def test_list_is_fefo_and_filterable(client: TestClient) -> None:
    milk = _product(client)
    kefir = _product(client, sku="KEFIR-1", name="Кефир")
    late = _batch(client, milk, expiration_date=_days(30))
    soon = _batch(client, kefir, expiration_date=_days(2))
    today = _batch(client, milk, expiration_date=_days(0))
    expired = _batch(client, milk, expiration_date=_days(-1), received_date=_days(-9))
    warning = _batch(client, kefir, expiration_date=_days(6))

    def ids(**params) -> list[int]:
        response = client.get(BATCHES, params=params)
        assert response.status_code == 200, response.text
        return [item["id"] for item in response.json()]

    assert ids() == [expired["id"], today["id"], soon["id"], warning["id"], late["id"]]
    assert ids(product_id=kefir) == [soon["id"], warning["id"]]
    assert ids(status="expired") == [expired["id"]]
    assert ids(status="critical") == [today["id"], soon["id"]]
    assert ids(status="warning") == [warning["id"]]
    assert ids(status="ok") == [late["id"]]
    assert ids(alert="true") == [expired["id"], today["id"], soon["id"]]
    assert ids(alert="false") == [warning["id"], late["id"]]
    assert ids(expiring_within_days=0) == [today["id"]]
    assert ids(expiring_within_days=6) == [today["id"], soon["id"], warning["id"]]
    assert ids(product_id=milk, expiring_within_days=6) == [today["id"]]
    assert ids(limit=2, offset=1) == [today["id"], soon["id"]]


def test_in_stock_filter(client: TestClient) -> None:
    product_id = _product(client)
    full = _batch(client, product_id)
    empty = _batch(client, product_id, quantity_on_hand=0)

    assert {item["id"] for item in client.get(BATCHES).json()} == {full["id"], empty["id"]}
    assert [item["id"] for item in client.get(BATCHES, params={"in_stock_only": "true"}).json()] == [full["id"]]


@pytest.mark.parametrize(
    "params",
    [
        {"status": "bogus"},
        {"alert": "maybe"},
        {"expiring_within_days": -1},
        {"expiring_within_days": "soon"},
        {"expiring_within_days": 4000},
        {"product_id": 0},
        {"limit": 0},
        {"limit": 501},
        {"offset": -1},
    ],
)
def test_invalid_list_filters_are_422(client: TestClient, params: dict) -> None:
    assert client.get(BATCHES, params=params).status_code == 422


def test_batches_appear_in_openapi(client: TestClient) -> None:
    paths = client.get("/openapi.json").json()["paths"]

    assert set(paths["/api/v1/batches"]) == {"get", "post"}
    assert set(paths["/api/v1/batches/{batch_id}"]) == {"get"}
