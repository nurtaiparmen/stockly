"""Movements JSON API: /api/v1/movements status codes, payloads and filters."""

from datetime import timedelta

import pytest
from fastapi.testclient import TestClient

from tests.conftest import TEST_TODAY

CATEGORIES = "/api/v1/categories"
PRODUCTS = "/api/v1/products"
BATCHES = "/api/v1/batches"
MOVEMENTS = "/api/v1/movements"
SALES = f"{MOVEMENTS}/sales"
WRITE_OFFS = f"{MOVEMENTS}/write-offs"
WRITE_OFF_EXPIRED = f"{MOVEMENTS}/write-offs/expired"


def _days(offset: int) -> str:
    return (TEST_TODAY + timedelta(days=offset)).isoformat()


def _product(client: TestClient, sku: str = "MILK-1", price: int = 45000) -> int:
    category = client.post(CATEGORIES, json={"name": "Молочные", "max_discount_percent": 50})
    category_id = category.json()["id"] if category.status_code == 201 else 1
    response = client.post(
        PRODUCTS, json={"sku": sku, "name": f"Товар {sku}", "category_id": category_id, "price_minor": price}
    )
    assert response.status_code == 201, response.text
    return response.json()["id"]


def _batch(client: TestClient, product_id: int, expires_in: int, quantity: int = 10, cost: int = 30000) -> int:
    response = client.post(
        BATCHES,
        json={
            "product_id": product_id,
            "received_date": _days(-10),
            "expiration_date": _days(expires_in),
            "quantity_received": quantity,
            "unit_cost_minor": cost,
        },
    )
    assert response.status_code == 201, response.text
    return response.json()["id"]


def _on_hand(client: TestClient, batch_id: int) -> int:
    return client.get(f"{BATCHES}/{batch_id}").json()["quantity_on_hand"]


@pytest.fixture
def product_id(client: TestClient) -> int:
    return _product(client)


# --- Sales ---


def test_sale_single_batch(client: TestClient, product_id: int) -> None:
    batch_id = _batch(client, product_id, expires_in=5, cost=31000)

    response = client.post(SALES, json={"product_id": product_id, "quantity": 3})

    assert response.status_code == 201, response.text
    body = response.json()
    assert body["product_id"] == product_id
    assert (body["quantity"], body["unit_price_minor"]) == (3, 45000)
    assert (body["revenue_minor"], body["cost_minor"]) == (135000, 93000)
    [movement] = body["movements"]
    assert movement["movement_type"] == "sale"
    assert (movement["batch_id"], movement["quantity"], movement["unit_cost_minor"]) == (batch_id, 3, 31000)
    assert movement["product_sku"] == "MILK-1"
    assert movement["batch_expiration_date"] == _days(5)
    assert movement["business_date"] == TEST_TODAY.isoformat()
    assert movement["created_at"]
    assert _on_hand(client, batch_id) == 7


def test_sale_multi_batch_fefo_split(client: TestClient, product_id: int) -> None:
    late = _batch(client, product_id, expires_in=8, quantity=10, cost=33000)
    early = _batch(client, product_id, expires_in=1, quantity=2, cost=30000)

    response = client.post(SALES, json={"product_id": product_id, "quantity": 5, "unit_price_minor": 40000})

    assert response.status_code == 201
    body = response.json()
    assert [(m["batch_id"], m["quantity"]) for m in body["movements"]] == [(early, 2), (late, 3)]
    assert body["unit_price_minor"] == 40000
    assert body["revenue_minor"] == 200000
    assert body["cost_minor"] == 2 * 30000 + 3 * 33000
    assert (_on_hand(client, early), _on_hand(client, late)) == (0, 7)


def test_sale_refuses_expired_stock_with_409(client: TestClient, product_id: int) -> None:
    expired = _batch(client, product_id, expires_in=-1, quantity=10)

    response = client.post(SALES, json={"product_id": product_id, "quantity": 1})

    assert response.status_code == 409
    assert response.json()["error"] == "insufficient_stock"
    assert "expired" in response.json()["detail"]
    assert _on_hand(client, expired) == 10
    assert client.get(MOVEMENTS).json() == []


def test_sale_insufficient_stock_rolls_back(client: TestClient, product_id: int) -> None:
    first = _batch(client, product_id, expires_in=2, quantity=4)
    second = _batch(client, product_id, expires_in=6, quantity=3)

    response = client.post(SALES, json={"product_id": product_id, "quantity": 8})

    assert response.status_code == 409
    assert (_on_hand(client, first), _on_hand(client, second)) == (4, 3)
    assert client.get(MOVEMENTS).json() == []


def test_sale_unknown_product_is_404(client: TestClient, product_id: int) -> None:
    response = client.post(SALES, json={"product_id": 999, "quantity": 1})

    assert response.status_code == 404
    assert response.json()["error"] == "not_found"


def test_sale_of_inactive_product_is_422(client: TestClient, product_id: int) -> None:
    _batch(client, product_id, expires_in=5)
    client.delete(f"{PRODUCTS}/{product_id}")

    response = client.post(SALES, json={"product_id": product_id, "quantity": 1})

    assert response.status_code == 422
    assert response.json()["error"] == "business_rule_violation"


@pytest.mark.parametrize(
    "payload",
    [
        {"product_id": 1, "quantity": 0},
        {"product_id": 1, "quantity": "2"},
        {"product_id": 1, "quantity": 2, "unit_price_minor": 0},
        {"product_id": 1, "quantity": 2, "extra": True},
        {"product_id": 1},
    ],
)
def test_sale_validation_errors_are_422(client: TestClient, product_id: int, payload: dict) -> None:
    assert client.post(SALES, json=payload).status_code == 422


# --- Write-offs ---


def test_write_off_whole_expired_batch_by_default(client: TestClient, product_id: int) -> None:
    batch_id = _batch(client, product_id, expires_in=-1, quantity=6, cost=25000)

    response = client.post(WRITE_OFFS, json={"batch_id": batch_id})

    assert response.status_code == 201, response.text
    body = response.json()
    assert body["movement_type"] == "write_off"
    assert (body["quantity"], body["reason"], body["unit_price_minor"]) == (6, "expired", None)
    assert (body["cost_minor"], body["revenue_minor"]) == (150000, 0)
    assert _on_hand(client, batch_id) == 0


def test_partial_write_off_with_reason(client: TestClient, product_id: int) -> None:
    batch_id = _batch(client, product_id, expires_in=5, quantity=10)

    response = client.post(WRITE_OFFS, json={"batch_id": batch_id, "quantity": 2, "reason": "damaged"})

    assert response.status_code == 201
    assert response.json()["reason"] == "damaged"
    assert _on_hand(client, batch_id) == 8


def test_write_off_expired_reason_on_fresh_batch_is_422(client: TestClient, product_id: int) -> None:
    batch_id = _batch(client, product_id, expires_in=5)

    response = client.post(WRITE_OFFS, json={"batch_id": batch_id})

    assert response.status_code == 422
    assert response.json()["error"] == "batch_not_expired"
    assert _on_hand(client, batch_id) == 10


def test_write_off_more_than_on_hand_is_409(client: TestClient, product_id: int) -> None:
    batch_id = _batch(client, product_id, expires_in=-1, quantity=3)

    response = client.post(WRITE_OFFS, json={"batch_id": batch_id, "quantity": 4})

    assert response.status_code == 409
    assert _on_hand(client, batch_id) == 3


def test_write_off_unknown_batch_is_404(client: TestClient) -> None:
    assert client.post(WRITE_OFFS, json={"batch_id": 999}).status_code == 404


@pytest.mark.parametrize("payload", [{"batch_id": 1, "quantity": 0}, {"batch_id": "x"}, {}])
def test_write_off_validation_errors_are_422(client: TestClient, payload: dict) -> None:
    assert client.post(WRITE_OFFS, json=payload).status_code == 422


# --- Bulk expired write-off ---


def test_bulk_write_off_expired(client: TestClient, product_id: int) -> None:
    other = _product(client, "KEFIR-1")
    old_one = _batch(client, product_id, expires_in=-2, quantity=4, cost=20000)
    old_two = _batch(client, other, expires_in=-1, quantity=5, cost=30000)
    fresh = _batch(client, product_id, expires_in=0, quantity=7)

    response = client.post(WRITE_OFF_EXPIRED)

    assert response.status_code == 200
    body = response.json()
    assert (body["batches_count"], body["units_count"], body["loss_minor"]) == (2, 9, 230000)
    assert [m["batch_id"] for m in body["movements"]] == [old_one, old_two]
    assert [_on_hand(client, b) for b in (old_one, old_two, fresh)] == [0, 0, 7]

    again = client.post(WRITE_OFF_EXPIRED).json()
    assert (again["batches_count"], again["units_count"], again["loss_minor"], again["movements"]) == (0, 0, 0, [])


# --- Listing ---


def test_list_movements_with_filters(client: TestClient, product_id: int) -> None:
    other = _product(client, "KEFIR-1")
    _batch(client, product_id, expires_in=5)
    expired = _batch(client, other, expires_in=-1)
    client.post(SALES, json={"product_id": product_id, "quantity": 2})
    client.post(WRITE_OFFS, json={"batch_id": expired})

    everything = client.get(MOVEMENTS).json()
    assert [m["movement_type"] for m in everything] == ["write_off", "sale"]

    sales = client.get(MOVEMENTS, params={"movement_type": "sale"}).json()
    assert [m["product_id"] for m in sales] == [product_id]
    by_product = client.get(MOVEMENTS, params={"product_id": other}).json()
    assert [m["batch_id"] for m in by_product] == [expired]
    assert client.get(MOVEMENTS, params={"product_id": other, "movement_type": "sale"}).json() == []
    assert len(client.get(MOVEMENTS, params={"limit": 1}).json()) == 1


@pytest.mark.parametrize(
    "params", [{"movement_type": "refund"}, {"product_id": 0}, {"limit": 0}, {"limit": 501}, {"offset": -1}]
)
def test_list_movements_rejects_bad_filters(client: TestClient, params: dict) -> None:
    assert client.get(MOVEMENTS, params=params).status_code == 422
