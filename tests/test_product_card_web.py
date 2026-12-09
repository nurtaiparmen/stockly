"""Unified product card (/products/{id}): details, FEFO batches, price assistant and quick actions."""

from datetime import timedelta

import pytest
from fastapi.testclient import TestClient

from tests.conftest import TEST_TODAY


def _days(offset: int) -> str:
    return (TEST_TODAY + timedelta(days=offset)).isoformat()


def _product(
    client: TestClient, sku: str = "MILK-1", price: int = 45000, market: int | None = 48000, barcode: str | None = "4870001234567"
) -> int:
    category = client.post("/api/v1/categories", json={"name": "Молочные", "max_discount_percent": 50})
    category_id = category.json()["id"] if category.status_code == 201 else 1
    payload = {"sku": sku, "name": "Молоко 1 л", "category_id": category_id, "price_minor": price, "barcode": barcode}
    if market is not None:
        payload["market_price_minor"] = market
    response = client.post("/api/v1/products", json=payload)
    assert response.status_code == 201, response.text
    return response.json()["id"]


def _batch(client: TestClient, product_id: int, expires_in: int, quantity: int = 10, code: str | None = None, cost: int = 30000) -> int:
    response = client.post(
        "/api/v1/batches",
        json={
            "product_id": product_id,
            "batch_code": code,
            "received_date": _days(-30),
            "expiration_date": _days(expires_in),
            "quantity_received": quantity,
            "unit_cost_minor": cost,
        },
    )
    assert response.status_code == 201, response.text
    return response.json()["id"]


def _price(client: TestClient, product_id: int) -> int:
    return client.get(f"/api/v1/products/{product_id}").json()["price_minor"]


def _on_hand(client: TestClient, batch_id: int) -> int:
    return client.get(f"/api/v1/batches/{batch_id}").json()["quantity_on_hand"]


def _batch_rows(page: str) -> list[str]:
    body = page.split('id="batches-table"')[1].split("<tbody>")[1].split("</tbody>")[0]
    return ["<tr" + chunk for chunk in body.split("<tr")[1:]]


@pytest.fixture
def product_id(client: TestClient) -> int:
    return _product(client)


def test_card_shows_details_prices_and_margin(client: TestClient, product_id: int) -> None:
    _batch(client, product_id, 20)
    page = client.get(f"/products/{product_id}")

    assert page.status_code == 200
    text = page.text
    assert "Молоко 1 л" in text and "MILK-1" in text and "4870001234567" in text
    assert "450,00 ₸" in text and "480,00 ₸" in text
    assert "ниже на 30,00 ₸ (6,3 %)" in text
    assert "50,0 % / 33,3 %" in text  # markup / margin
    assert "Помощник по цене и сроку" in text
    assert "Цену менять не нужно" in text
    assert 'id="apply-price-form"' not in text  # nothing to apply
    assert "Принять партию" in text and f"/batches/new?product_id={product_id}" in text


def test_card_batches_fefo_with_red_highlight(client: TestClient, product_id: int) -> None:
    late = _batch(client, product_id, 20, code="LATE")
    expired = _batch(client, product_id, -2, code="OLD")
    critical = _batch(client, product_id, 1, code="SOON")
    page = client.get(f"/products/{product_id}").text

    rows = _batch_rows(page)
    assert [f'data-batch-id="{batch}"' in row for row, batch in zip(rows, (expired, critical, late))] == [True] * 3
    assert "table-danger" in rows[0] and "просрочено на 2 дн." in rows[0] and "Списать просрочку" in rows[0]
    assert "table-danger" in rows[1] and "1 дн." in rows[1] and "Списать просрочку" not in rows[1]
    assert "table-danger" not in rows[2]
    assert 'id="red-alert"' in page


def test_card_without_risk_has_no_red_alert(client: TestClient, product_id: int) -> None:
    _batch(client, product_id, 20)
    assert 'id="red-alert"' not in client.get(f"/products/{product_id}").text


def test_card_hides_empty_batches_by_default(client: TestClient, product_id: int) -> None:
    batch = _batch(client, product_id, 5, quantity=2)
    client.post("/api/v1/movements/sales", json={"product_id": product_id, "quantity": 2})
    page = client.get(f"/products/{product_id}").text
    assert f'data-batch-id="{batch}"' not in page
    assert f'data-batch-id="{batch}"' in client.get(f"/products/{product_id}?batches=all").text


def test_card_assistant_shows_discount_and_explanation(client: TestClient, product_id: int) -> None:
    _batch(client, product_id, 2, quantity=10)
    page = client.get(f"/products/{product_id}").text
    assert "Скидка 30,0 %" in page
    assert "Почему такая цена" in page
    assert "осталось 2 дн." in page
    assert "Применить 315,00 ₸" in page
    assert 'name="suggested_price" value="31500"' in page


def test_card_one_click_apply(client: TestClient, product_id: int) -> None:
    _batch(client, product_id, 2)
    response = client.post(f"/products/{product_id}/price/apply", data={"suggested_price": "31500"}, follow_redirects=False)
    assert response.status_code == 303
    assert response.headers["location"].endswith(f"/products/{product_id}?msg=price_applied")
    assert _price(client, product_id) == 31500
    assert "Рекомендованная цена применена." in client.get(response.headers["location"]).text


def test_card_apply_stale_suggestion(client: TestClient, product_id: int) -> None:
    _batch(client, product_id, 2)
    response = client.post(f"/products/{product_id}/price/apply", data={"suggested_price": "40000"})
    assert response.status_code == 409
    assert "Рекомендация изменилась" in response.text
    assert _price(client, product_id) == 45000


def test_card_apply_when_nothing_to_apply(client: TestClient, product_id: int) -> None:
    _batch(client, product_id, 20)
    response = client.post(f"/products/{product_id}/price/apply", data={"suggested_price": "45000"})
    assert response.status_code == 409
    assert "применять нечего" in response.text


@pytest.mark.parametrize("value", ["", "abc", "-1", "1.5"])
def test_card_apply_bad_form(client: TestClient, product_id: int, value: str) -> None:
    response = client.post(f"/products/{product_id}/price/apply", data={"suggested_price": value})
    assert response.status_code == 422
    assert _price(client, product_id) == 45000


def test_card_custom_price(client: TestClient, product_id: int) -> None:
    _batch(client, product_id, 20)
    response = client.post(f"/products/{product_id}/price", data={"price": "399,90"}, follow_redirects=False)
    assert response.status_code == 303
    assert _price(client, product_id) == 39990


def test_card_custom_price_below_cost_needs_checkbox(client: TestClient, product_id: int) -> None:
    _batch(client, product_id, 20, cost=30000)
    refused = client.post(f"/products/{product_id}/price", data={"price": "250"})
    assert refused.status_code == 422
    assert "ниже себестоимости ближайшей партии (300,00 ₸)" in refused.text
    assert 'value="250"' in refused.text
    assert _price(client, product_id) == 45000

    confirmed = client.post(
        f"/products/{product_id}/price", data={"price": "250", "allow_below_cost": "true"}, follow_redirects=False
    )
    assert confirmed.status_code == 303
    assert _price(client, product_id) == 25000
    page = client.get(f"/products/{product_id}").text
    assert "каждая продажа в убыток" in page and "Убыток" in page


@pytest.mark.parametrize("value", ["", "0", "abc", "1,234"])
def test_card_custom_price_validation(client: TestClient, product_id: int, value: str) -> None:
    response = client.post(f"/products/{product_id}/price", data={"price": value})
    assert response.status_code == 422
    assert "Введите цену больше нуля" in response.text


def test_card_sale(client: TestClient, product_id: int) -> None:
    first = _batch(client, product_id, 3, quantity=2)
    second = _batch(client, product_id, 10, quantity=5)
    response = client.post(f"/products/{product_id}/sale", data={"quantity": "3"}, follow_redirects=False)
    assert response.status_code == 303
    assert response.headers["location"].endswith("?msg=sale")
    assert (_on_hand(client, first), _on_hand(client, second)) == (0, 4)
    page = client.get(response.headers["location"]).text
    assert "Продажа проведена." in page and 'data-movement-type="sale"' in page


def test_card_sale_does_not_sell_expired(client: TestClient, product_id: int) -> None:
    _batch(client, product_id, -1, quantity=5)
    _batch(client, product_id, 5, quantity=1)
    response = client.post(f"/products/{product_id}/sale", data={"quantity": "2"})
    assert response.status_code == 409
    assert "можно продать 1 шт." in response.text


def test_card_sale_validation(client: TestClient, product_id: int) -> None:
    response = client.post(f"/products/{product_id}/sale", data={"quantity": "0"})
    assert response.status_code == 422
    assert "Продажа не проведена" in response.text


def test_card_sale_inactive_product(client: TestClient, product_id: int) -> None:
    _batch(client, product_id, 5)
    client.delete(f"/api/v1/products/{product_id}")
    response = client.post(f"/products/{product_id}/sale", data={"quantity": "1"})
    assert response.status_code == 422
    assert "неактивен" in response.text


def test_card_quick_write_off_expired_batch(client: TestClient, product_id: int) -> None:
    expired = _batch(client, product_id, -1, quantity=4)
    response = client.post(
        f"/products/{product_id}/write-off", data={"batch_id": str(expired), "reason": "expired"}, follow_redirects=False
    )
    assert response.status_code == 303
    assert response.headers["location"].endswith("?msg=write_off")
    assert _on_hand(client, expired) == 0
    page = client.get(f"/products/{product_id}").text
    assert 'id="red-alert"' not in page
    assert 'data-movement-type="write_off"' in page


def test_card_write_off_selected_batch_partial(client: TestClient, product_id: int) -> None:
    batch = _batch(client, product_id, 10, quantity=5)
    response = client.post(
        f"/products/{product_id}/write-off",
        data={"batch_id": str(batch), "quantity": "2", "reason": "damaged"},
        follow_redirects=False,
    )
    assert response.status_code == 303
    assert _on_hand(client, batch) == 3


def test_card_write_off_not_expired_with_reason_expired(client: TestClient, product_id: int) -> None:
    batch = _batch(client, product_id, 0)
    response = client.post(f"/products/{product_id}/write-off", data={"batch_id": str(batch), "reason": "expired"})
    assert response.status_code == 422
    assert "ещё не просрочена" in response.text
    assert _on_hand(client, batch) == 10


def test_card_cannot_write_off_other_products_batch(client: TestClient, product_id: int) -> None:
    other = _product(client, sku="BREAD-1", barcode=None)
    foreign = _batch(client, other, -1)
    response = client.post(f"/products/{product_id}/write-off", data={"batch_id": str(foreign), "reason": "expired"})
    assert response.status_code == 404
    assert "Партия этого товара не найдена" in response.text
    assert _on_hand(client, foreign) == 10


def test_card_write_off_too_many(client: TestClient, product_id: int) -> None:
    batch = _batch(client, product_id, 5, quantity=2)
    response = client.post(
        f"/products/{product_id}/write-off", data={"batch_id": str(batch), "quantity": "3", "reason": "damaged"}
    )
    assert response.status_code == 409
    assert _on_hand(client, batch) == 2


def test_card_unknown_product(client: TestClient) -> None:
    assert client.get("/products/999").status_code == 404
    for path, data in (
        ("price", {"price": "1"}),
        ("price/apply", {"suggested_price": "100"}),
        ("sale", {"quantity": "1"}),
        ("write-off", {"batch_id": "1", "reason": "expired"}),
    ):
        response = client.post(f"/products/999/{path}", data=data)
        assert response.status_code == 404
        assert "Товар не найден" in response.text


def test_product_list_links_to_card(client: TestClient, product_id: int) -> None:
    page = client.get("/products").text
    assert f'href="http://testserver/products/{product_id}"' in page
    assert 'id="lookup-form"' in page


@pytest.mark.parametrize("code", ["4870001234567", "4870 0012 34567", "milk-1", " MILK-1 "])
def test_lookup_opens_card(client: TestClient, product_id: int, code: str) -> None:
    response = client.get("/products/lookup", params={"code": code}, follow_redirects=False)
    assert response.status_code == 303
    assert response.headers["location"] == f"http://testserver/products/{product_id}"


def test_lookup_finds_inactive_product(client: TestClient, product_id: int) -> None:
    client.delete(f"/api/v1/products/{product_id}")
    response = client.get("/products/lookup", params={"code": "4870001234567"}, follow_redirects=False)
    assert response.headers["location"].endswith(f"/products/{product_id}")


@pytest.mark.parametrize("code", ["Молоко", "48700012", ""])
def test_lookup_without_exact_match_falls_back_to_search(client: TestClient, product_id: int, code: str) -> None:
    response = client.get("/products/lookup", params={"code": code}, follow_redirects=False)
    assert response.status_code == 303
    assert "/products?" in response.headers["location"]


def test_receive_batch_link_preselects_product(client: TestClient, product_id: int) -> None:
    page = client.get(f"/batches/new?product_id={product_id}").text
    assert f'<option value="{product_id}" selected>' in page
    assert client.get("/batches/new?product_id=abc").status_code == 200


def test_card_movements_include_only_this_product(client: TestClient, product_id: int) -> None:
    other = _product(client, sku="BREAD-1", barcode=None)
    _batch(client, product_id, 5)
    _batch(client, other, 5)
    client.post("/api/v1/movements/sales", json={"product_id": other, "quantity": 1})
    assert "Движений пока нет." in client.get(f"/products/{product_id}").text
