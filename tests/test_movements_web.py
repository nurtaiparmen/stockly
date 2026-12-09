"""Movements web page (/movements): Russian UI, quick forms, bulk write-off and history."""

from datetime import timedelta

import pytest
from fastapi.testclient import TestClient

from tests.conftest import TEST_TODAY


def _days(offset: int) -> str:
    return (TEST_TODAY + timedelta(days=offset)).isoformat()


def _product(client: TestClient, sku: str = "MILK-1", name: str = "Молоко 1 л") -> int:
    category = client.post("/api/v1/categories", json={"name": "Молочные", "max_discount_percent": 50})
    category_id = category.json()["id"] if category.status_code == 201 else 1
    response = client.post(
        "/api/v1/products", json={"sku": sku, "name": name, "category_id": category_id, "price_minor": 45000}
    )
    return response.json()["id"]


def _batch(client: TestClient, product_id: int, expires_in: int, quantity: int = 10, code: str | None = None) -> int:
    response = client.post(
        "/api/v1/batches",
        json={
            "product_id": product_id,
            "batch_code": code,
            "received_date": _days(-10),
            "expiration_date": _days(expires_in),
            "quantity_received": quantity,
            "unit_cost_minor": 30000,
        },
    )
    assert response.status_code == 201, response.text
    return response.json()["id"]


def _on_hand(client: TestClient, batch_id: int) -> int:
    return client.get(f"/api/v1/batches/{batch_id}").json()["quantity_on_hand"]


def _rows(page: str) -> list[str]:
    if "<tbody>" not in page:
        return []
    body = page.split("<tbody>")[1].split("</tbody>")[0]
    return ["<tr" + chunk for chunk in body.split("<tr")[1:]]


@pytest.fixture
def product_id(client: TestClient) -> int:
    return _product(client)


def test_empty_page_renders_in_russian_with_nav_link(client: TestClient) -> None:
    page = client.get("/movements")

    assert page.status_code == 200
    assert "Продажи и списания" in page.text
    assert "Движений пока нет" in page.text
    assert "Провести продажу" in page.text
    assert "Списание партии" in page.text
    assert 'href="http://testserver/movements"' in page.text
    assert 'id="write-off-expired"' in page.text
    assert "disabled" in page.text.split('id="write-off-expired"')[1].split(">")[0]


def test_nav_link_is_present_on_other_pages(client: TestClient) -> None:
    assert 'href="http://testserver/movements"' in client.get("/batches").text


def test_sale_form_records_fefo_sale_and_shows_history(client: TestClient, product_id: int) -> None:
    early = _batch(client, product_id, expires_in=2, quantity=2, code="EARLY")
    late = _batch(client, product_id, expires_in=6, quantity=5, code="LATE")

    response = client.post(
        "/movements/sale", data={"product_id": str(product_id), "quantity": "3", "unit_price": ""},
        follow_redirects=False,
    )

    assert response.status_code == 303
    assert response.headers["location"].endswith("/movements?msg=sale")
    page = client.get(response.headers["location"])
    assert "Продажа проведена." in page.text
    rows = _rows(page.text)
    assert len(rows) == 2
    assert all('data-movement-type="sale"' in row for row in rows)
    assert any("EARLY" in row for row in rows) and any("LATE" in row for row in rows)
    assert "450,00" in page.text
    assert (_on_hand(client, early), _on_hand(client, late)) == (0, 4)


def test_sale_form_accepts_a_custom_price(client: TestClient, product_id: int) -> None:
    _batch(client, product_id, expires_in=5)

    client.post("/movements/sale", data={"product_id": str(product_id), "quantity": "2", "unit_price": "399,90"})

    [movement] = client.get("/api/v1/movements").json()
    assert movement["unit_price_minor"] == 39990


def test_sale_form_refuses_expired_stock_with_russian_message(client: TestClient, product_id: int) -> None:
    expired = _batch(client, product_id, expires_in=-1, quantity=10)
    _batch(client, product_id, expires_in=3, quantity=2)

    page = client.post("/movements/sale", data={"product_id": str(product_id), "quantity": "5", "unit_price": ""})

    assert page.status_code == 409
    assert "Продажа не проведена" in page.text
    assert "можно продать 2 шт." in page.text
    assert "Просроченные партии не продаются" in page.text
    assert 'value="5"' in page.text  # typed value kept
    assert _on_hand(client, expired) == 10
    assert client.get("/api/v1/movements").json() == []


@pytest.mark.parametrize(
    ("form", "message"),
    [
        ({"product_id": "", "quantity": "1", "unit_price": ""}, "Выберите товар."),
        ({"product_id": "1", "quantity": "0", "unit_price": ""}, "Введите количество"),
        ({"product_id": "1", "quantity": "abc", "unit_price": ""}, "Введите количество"),
        ({"product_id": "1", "quantity": "1", "unit_price": "-5"}, "Введите цену больше нуля"),
        ({"product_id": "999", "quantity": "1", "unit_price": ""}, "Товар не найден."),
    ],
)
def test_sale_form_errors(client: TestClient, product_id: int, form: dict, message: str) -> None:
    _batch(client, product_id, expires_in=5)

    page = client.post("/movements/sale", data=form)

    assert page.status_code in (404, 422)
    assert message in page.text
    assert client.get("/api/v1/movements").json() == []


def test_write_off_form_full_batch(client: TestClient, product_id: int) -> None:
    batch_id = _batch(client, product_id, expires_in=-2, quantity=4)

    response = client.post(
        "/movements/write-off", data={"batch_id": str(batch_id), "quantity": "", "reason": "expired"},
        follow_redirects=False,
    )

    assert response.status_code == 303
    page = client.get(response.headers["location"])
    assert "Списание проведено." in page.text
    [row] = _rows(page.text)
    assert 'data-movement-type="write_off"' in row
    assert "Истёк срок годности" in row
    assert "−1\u00a0200,00" in row  # loss = 4 × 300,00 (non-breaking space)
    assert _on_hand(client, batch_id) == 0


def test_write_off_form_lists_batches_and_marks_expired(client: TestClient, product_id: int) -> None:
    _batch(client, product_id, expires_in=-1, code="OLD")
    _batch(client, product_id, expires_in=5, code="NEW")

    page = client.get("/movements").text
    select = page.split('id="write_off_batch_id"')[1].split("</select>")[0]

    assert "[ПРОСРОЧЕНО] Молоко 1 л · OLD" in select
    assert "Молоко 1 л · NEW" in select and "[ПРОСРОЧЕНО] Молоко 1 л · NEW" not in select


def test_write_off_form_refuses_expired_reason_for_fresh_batch(client: TestClient, product_id: int) -> None:
    batch_id = _batch(client, product_id, expires_in=5)

    page = client.post("/movements/write-off", data={"batch_id": str(batch_id), "quantity": "", "reason": "expired"})

    assert page.status_code == 422
    assert "Партия ещё не просрочена" in page.text
    assert _on_hand(client, batch_id) == 10


def test_write_off_form_damaged_partial(client: TestClient, product_id: int) -> None:
    batch_id = _batch(client, product_id, expires_in=5)

    client.post("/movements/write-off", data={"batch_id": str(batch_id), "quantity": "3", "reason": "damaged"})

    assert _on_hand(client, batch_id) == 7
    assert "Повреждение" in client.get("/movements").text


@pytest.mark.parametrize(
    ("form", "status_code", "message"),
    [
        ({"batch_id": "", "quantity": "", "reason": "expired"}, 422, "Выберите партию."),
        ({"batch_id": "1", "quantity": "x", "reason": "expired"}, 422, "Введите количество"),
        ({"batch_id": "1", "quantity": "", "reason": "stolen"}, 422, "Выберите причину"),
        ({"batch_id": "1", "quantity": "99", "reason": "expired"}, 409, "Нельзя списать больше"),
        ({"batch_id": "999", "quantity": "", "reason": "expired"}, 404, "Партия не найдена."),
    ],
)
def test_write_off_form_errors(
    client: TestClient, product_id: int, form: dict, status_code: int, message: str
) -> None:
    _batch(client, product_id, expires_in=-1)

    page = client.post("/movements/write-off", data=form)

    assert page.status_code == status_code
    assert message in page.text
    assert _on_hand(client, 1) == 10


def test_bulk_write_off_button(client: TestClient, product_id: int) -> None:
    first = _batch(client, product_id, expires_in=-1, quantity=4)
    second = _batch(client, product_id, expires_in=-3, quantity=2)
    fresh = _batch(client, product_id, expires_in=0, quantity=5)

    before = client.get("/movements").text
    assert "Списать всю просрочку (2)" in before
    assert "Просроченных партий с остатком: 2." in before

    response = client.post("/movements/write-off-expired", follow_redirects=False)
    assert response.status_code == 303
    page = client.get(response.headers["location"]).text

    assert "партий — 2, единиц — 6" in page
    assert "1\u00a0800,00 ₸" in page  # 6 × 300,00
    assert [_on_hand(client, b) for b in (first, second, fresh)] == [0, 0, 5]
    assert "disabled" in page.split('id="write-off-expired"')[1].split(">")[0]


def test_bulk_write_off_with_nothing_expired(client: TestClient, product_id: int) -> None:
    _batch(client, product_id, expires_in=3)

    page = client.post("/movements/write-off-expired").text

    assert "Просроченных партий с остатком нет" in page
    assert client.get("/api/v1/movements").json() == []


def test_history_filters(client: TestClient, product_id: int) -> None:
    other = _product(client, "KEFIR-1", "Кефир")
    _batch(client, product_id, expires_in=5)
    expired = _batch(client, other, expires_in=-1)
    client.post("/api/v1/movements/sales", json={"product_id": product_id, "quantity": 1})
    client.post("/api/v1/movements/write-offs", json={"batch_id": expired})

    assert len(_rows(client.get("/movements").text)) == 2
    sales = _rows(client.get("/movements", params={"movement_type": "sale"}).text)
    assert len(sales) == 1 and 'data-movement-type="sale"' in sales[0]
    kefir = _rows(client.get("/movements", params={"product_id": other}).text)
    assert len(kefir) == 1 and "Кефир" in kefir[0]
    # Junk in the address bar means "no filter", never an error.
    junk = client.get("/movements", params={"product_id": "abc", "movement_type": "refund"})
    assert junk.status_code == 200 and len(_rows(junk.text)) == 2


def test_forged_success_message_params_are_ignored(client: TestClient) -> None:
    page = client.get("/movements", params={"msg": "expired", "n": "<b>", "units": "1", "loss": "1"})

    assert page.status_code == 200
    assert "Списана вся просрочка" not in page.text
    assert "<b>" not in page.text
