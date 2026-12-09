"""Pricing JSON API: GET /products/{id}/pricing, POST /products/{id}/price, POST /products/{id}/pricing/apply."""

from datetime import timedelta

import pytest
from fastapi.testclient import TestClient

from tests.conftest import TEST_TODAY


def _days(offset: int) -> str:
    return (TEST_TODAY + timedelta(days=offset)).isoformat()


def _product(client: TestClient, price: int = 45000, market: int | None = 48000) -> int:
    category = client.post("/api/v1/categories", json={"name": "Молочные", "max_discount_percent": 50})
    payload = {"sku": "MILK-1", "name": "Молоко 1 л", "category_id": category.json()["id"], "price_minor": price}
    if market is not None:
        payload["market_price_minor"] = market
    return client.post("/api/v1/products", json=payload).json()["id"]


def _batch(client: TestClient, product_id: int, expires_in: int, quantity: int = 10, cost: int = 30000) -> int:
    response = client.post(
        "/api/v1/batches",
        json={
            "product_id": product_id,
            "received_date": _days(-30),
            "expiration_date": _days(expires_in),
            "quantity_received": quantity,
            "unit_cost_minor": cost,
        },
    )
    assert response.status_code == 201, response.text
    return response.json()["id"]


@pytest.fixture
def product_id(client: TestClient) -> int:
    return _product(client)


def test_get_pricing_with_urgent_batch(client: TestClient, product_id: int) -> None:
    expired = _batch(client, product_id, -1, quantity=2)
    urgent = _batch(client, product_id, 2)
    response = client.get(f"/api/v1/products/{product_id}/pricing")

    assert response.status_code == 200
    body = response.json()
    assert body["action"] == "discount"
    assert body["changes_price"] is True
    assert body["current_price_minor"] == 45000
    assert body["suggested_price_minor"] == 31500
    assert body["suggested_discount_bp"] == 3000
    assert body["unit_cost_minor"] == 30000
    assert body["markup_bp"] == 5000 and body["margin_bp"] == 3333
    assert body["market_diff_minor"] == -3000 and body["market_diff_bp"] == -625
    assert body["write_off_loss_minor"] == 300000
    risk = body["risk"]
    assert risk["level"] == "expired" and risk["is_red_alert"] is True
    assert risk["expired_units"] == 2 and risk["sellable_units"] == 10
    assert risk["earliest_batch_id"] == urgent != expired
    assert risk["days_left"] == 2 and risk["earliest_status"] == "critical"
    assert risk["earliest_expiration_date"] == _days(2)
    assert isinstance(body["explanation"], list) and body["explanation"]
    assert all(isinstance(value, int) for key, value in body.items() if key.endswith(("_bp", "_minor")) and value is not None)


def test_get_pricing_no_stock(client: TestClient, product_id: int) -> None:
    body = client.get(f"/api/v1/products/{product_id}/pricing").json()
    assert body["action"] == "keep"
    assert body["changes_price"] is False
    assert body["risk"]["level"] == "no_stock"
    assert body["unit_cost_minor"] is None and body["impact_units"] is None


def test_get_pricing_uses_injected_today(app, client: TestClient, product_id: int) -> None:
    from app.dependencies import get_today

    _batch(client, product_id, 10)
    assert client.get(f"/api/v1/products/{product_id}/pricing").json()["action"] == "keep"
    app.dependency_overrides[get_today] = lambda: TEST_TODAY + timedelta(days=10)
    body = client.get(f"/api/v1/products/{product_id}/pricing").json()
    assert body["risk"]["days_left"] == 0
    assert body["suggested_price_minor"] == 30000  # 50 % would be 22500 -> held at cost
    assert body["cost_floor_applied"] is True


def test_get_pricing_unknown_product(client: TestClient) -> None:
    response = client.get("/api/v1/products/999/pricing")
    assert response.status_code == 404
    assert response.json()["error"] == "not_found"


@pytest.mark.parametrize("bad_id", ["0", "abc", str(2**63)])
def test_get_pricing_bad_id(client: TestClient, bad_id: str) -> None:
    assert client.get(f"/api/v1/products/{bad_id}/pricing").status_code == 422


def test_set_price(client: TestClient, product_id: int) -> None:
    _batch(client, product_id, 10)
    response = client.post(f"/api/v1/products/{product_id}/price", json={"price_minor": 39900})
    assert response.status_code == 200
    assert response.json()["price_minor"] == 39900
    assert client.get(f"/api/v1/products/{product_id}").json()["price_minor"] == 39900


def test_set_price_below_cost_refused_then_confirmed(client: TestClient, product_id: int) -> None:
    _batch(client, product_id, 10, cost=30000)
    refused = client.post(f"/api/v1/products/{product_id}/price", json={"price_minor": 25000})
    assert refused.status_code == 422
    assert refused.json()["error"] == "price_below_cost"
    assert client.get(f"/api/v1/products/{product_id}").json()["price_minor"] == 45000

    confirmed = client.post(
        f"/api/v1/products/{product_id}/price", json={"price_minor": 25000, "allow_below_cost": True}
    )
    assert confirmed.status_code == 200
    assert confirmed.json()["price_minor"] == 25000
    assert client.get(f"/api/v1/products/{product_id}/pricing").json()["price_below_cost"] is True


@pytest.mark.parametrize(
    "payload",
    [
        {},
        {"price_minor": 0},
        {"price_minor": -5},
        {"price_minor": 100_000_000_001},
        {"price_minor": "450"},
        {"price_minor": 450.5},
        {"price_minor": 45000, "allow_below_cost": "yes"},
        {"price_minor": 45000, "extra": 1},
    ],
)
def test_set_price_validation(client: TestClient, product_id: int, payload: dict) -> None:
    assert client.post(f"/api/v1/products/{product_id}/price", json=payload).status_code == 422


def test_set_price_unknown_product(client: TestClient) -> None:
    assert client.post("/api/v1/products/999/price", json={"price_minor": 100}).status_code == 404


def test_apply_suggested_price(client: TestClient, product_id: int) -> None:
    _batch(client, product_id, 2)
    suggested = client.get(f"/api/v1/products/{product_id}/pricing").json()["suggested_price_minor"]
    response = client.post(
        f"/api/v1/products/{product_id}/pricing/apply", json={"suggested_price_minor": suggested}
    )
    assert response.status_code == 200
    assert response.json()["price_minor"] == 31500
    # After applying, the price is already discounted; a further step is computed from the new price.
    assert client.get(f"/api/v1/products/{product_id}").json()["price_minor"] == 31500


def test_apply_stale_suggestion_conflict(client: TestClient, product_id: int) -> None:
    _batch(client, product_id, 2)
    response = client.post(f"/api/v1/products/{product_id}/pricing/apply", json={"suggested_price_minor": 30000})
    assert response.status_code == 409
    assert response.json()["error"] == "suggestion_changed"
    assert client.get(f"/api/v1/products/{product_id}").json()["price_minor"] == 45000


def test_apply_when_nothing_to_change(client: TestClient, product_id: int) -> None:
    _batch(client, product_id, 30)
    response = client.post(f"/api/v1/products/{product_id}/pricing/apply", json={"suggested_price_minor": 45000})
    assert response.status_code == 409
    assert response.json()["error"] == "no_price_change"


def test_apply_validation_and_unknown_product(client: TestClient, product_id: int) -> None:
    assert client.post(f"/api/v1/products/{product_id}/pricing/apply", json={}).status_code == 422
    assert client.post("/api/v1/products/999/pricing/apply", json={"suggested_price_minor": 100}).status_code == 404


def test_match_market_suggestion_via_api(client: TestClient) -> None:
    product_id = _product(client, price=50000, market=45000)
    _batch(client, product_id, 30)
    body = client.get(f"/api/v1/products/{product_id}/pricing").json()
    assert body["action"] == "match_market"
    assert body["suggested_price_minor"] == 45000
    applied = client.post(f"/api/v1/products/{product_id}/pricing/apply", json={"suggested_price_minor": 45000})
    assert applied.status_code == 200


def test_existing_product_contract_unchanged(client: TestClient, product_id: int) -> None:
    body = client.get(f"/api/v1/products/{product_id}").json()
    assert set(body) == {"id", "sku", "name", "category_id", "barcode", "price_minor", "market_price_minor", "is_active"}
    patched = client.patch(f"/api/v1/products/{product_id}", json={"price_minor": 100})
    assert patched.status_code == 200  # PATCH keeps working without the cost check


def test_pricing_endpoints_in_openapi(client: TestClient) -> None:
    paths = client.get("/openapi.json").json()["paths"]
    assert "/api/v1/products/{product_id}/pricing" in paths
    assert "/api/v1/products/{product_id}/price" in paths
    assert "/api/v1/products/{product_id}/pricing/apply" in paths
