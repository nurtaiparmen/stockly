from datetime import timedelta

import pytest
from fastapi.testclient import TestClient

from tests.conftest import TEST_TODAY


def _days(offset: int) -> str:
    return (TEST_TODAY + timedelta(days=offset)).isoformat()


def _ru(offset: int) -> str:
    return (TEST_TODAY + timedelta(days=offset)).strftime("%d.%m.%Y")


@pytest.fixture
def product_id(client: TestClient) -> int:
    category = client.post("/api/v1/categories", json={"name": "Молочные", "max_discount_percent": 50})
    response = client.post(
        "/api/v1/products",
        json={"sku": "MILK-1", "name": "Молоко 1 л", "category_id": category.json()["id"], "price_minor": 45000},
    )
    return response.json()["id"]


def _form(default_product_id: int, /, **overrides) -> dict:
    values = {
        "product_id": str(default_product_id),
        "batch_code": "",
        "received_date": _days(0),
        "expiration_date": _days(10),
        "quantity_received": "20",
        "quantity_on_hand": "",
        "unit_cost": "320,50",
    }
    return values | overrides


def _receive(client: TestClient, default_product_id: int, /, **overrides):
    return client.post("/batches/new", data=_form(default_product_id, **overrides), follow_redirects=False)


def _rows(page: str) -> list[str]:
    """The <tr> blocks of the batch table body, in order."""
    body = page.split("<tbody>")[1].split("</tbody>")[0]
    return ["<tr" + chunk for chunk in body.split("<tr")[1:]]


def test_empty_list_and_navigation(client: TestClient) -> None:
    page = client.get("/batches")

    assert page.status_code == 200
    assert "Партии не найдены" in page.text
    assert "Принять партию" in page.text
    assert 'href="http://testserver/batches"' in page.text  # nav link


def test_new_form_renders_in_russian_with_today_prefilled(client: TestClient, product_id: int) -> None:
    page = client.get("/batches/new")

    assert page.status_code == 200
    assert "Приём партии" in page.text
    assert "Молоко 1 л (MILK-1)" in page.text
    assert f'value="{_days(0)}"' in page.text


def test_form_without_products_shows_warning(client: TestClient) -> None:
    assert "Нет активных товаров" in client.get("/batches/new").text


def test_receive_uses_post_redirect_get(client: TestClient, product_id: int) -> None:
    response = _receive(client, product_id, batch_code="лот 7", expiration_date=_days(20))

    assert response.status_code == 303
    assert response.headers["location"].endswith("/batches?msg=created")
    page = client.get(response.headers["location"])
    assert "Партия принята на склад." in page.text
    assert "лот 7" in page.text
    assert "320,50" in page.text
    assert _ru(20) in page.text
    saved = client.get("/api/v1/batches/1").json()
    assert (saved["unit_cost_minor"], saved["quantity_on_hand"], saved["received_date"]) == (32050, 20, _days(0))


def test_blank_received_date_means_today(client: TestClient, product_id: int) -> None:
    assert _receive(client, product_id, received_date="").status_code == 303

    assert client.get("/api/v1/batches/1").json()["received_date"] == _days(0)


def test_expired_and_critical_batches_are_red(client: TestClient, product_id: int) -> None:
    for offset in (-1, 0, 3, 4, 7, 8):
        _receive(client, product_id, received_date=_days(-30), expiration_date=_days(offset))

    rows = _rows(client.get("/batches").text)

    assert len(rows) == 6
    expected = [
        ("expired", True, "Просрочено", "просрочено на 1 дн."),
        ("critical", True, "Критично", "истекает сегодня"),
        ("critical", True, "Критично", "3 дн."),
        ("warning", False, "Скоро истекает", "4 дн."),
        ("warning", False, "Скоро истекает", "7 дн."),
        ("ok", False, "В норме", "8 дн."),
    ]
    for row, (status, red, label, days_text) in zip(rows, expected, strict=True):
        assert f'data-expiry-status="{status}"' in row
        assert ("table-danger" in row) is red
        assert ("text-bg-danger" in row) is red
        assert label in row
        assert days_text in row


def test_list_is_in_fefo_order(client: TestClient, product_id: int) -> None:
    _receive(client, product_id, batch_code="LATE", expiration_date=_days(30))
    _receive(client, product_id, batch_code="SOON", expiration_date=_days(2))
    _receive(client, product_id, batch_code="MID", expiration_date=_days(9))

    page = client.get("/batches").text

    assert page.index("SOON") < page.index("MID") < page.index("LATE")


def test_empty_batches_are_hidden_by_default_and_not_red(client: TestClient, product_id: int) -> None:
    _receive(client, product_id, batch_code="EMPTYONE", expiration_date=_days(-2), received_date=_days(-5), quantity_on_hand="0")

    assert "EMPTYONE" not in client.get("/batches").text
    row = _rows(client.get("/batches", params={"stock": "all"}).text)[0]
    assert "EMPTYONE" in row
    assert "Нет остатка" in row
    assert "table-danger" not in row
    assert "0 / 20" in row


def test_list_filters(client: TestClient, product_id: int) -> None:
    other = client.post(
        "/api/v1/products", json={"sku": "KEFIR-1", "name": "Кефир", "category_id": 1, "price_minor": 39000}
    ).json()["id"]
    _receive(client, product_id, batch_code="MILKOLD", expiration_date=_days(-1), received_date=_days(-5))
    _receive(client, product_id, batch_code="MILKSOON", expiration_date=_days(2))
    _receive(client, product_id, batch_code="MILKWARN", expiration_date=_days(6))
    _receive(client, other, batch_code="KEFIROK", expiration_date=_days(40))

    def codes(**params) -> set[str]:
        page = client.get("/batches", params=params).text
        return {code for code in ("MILKOLD", "MILKSOON", "MILKWARN", "KEFIROK") if code in page}

    assert codes() == {"MILKOLD", "MILKSOON", "MILKWARN", "KEFIROK"}
    assert codes(product_id=other) == {"KEFIROK"}
    assert codes(status_filter="expired") == {"MILKOLD"}
    assert codes(status_filter="critical") == {"MILKSOON"}
    assert codes(status_filter="alert") == {"MILKOLD", "MILKSOON"}
    assert codes(status_filter="warning") == {"MILKWARN"}
    assert codes(status_filter="ok") == {"KEFIROK"}
    assert codes(within_days="6") == {"MILKSOON", "MILKWARN"}
    assert codes(within_days="0") == set()
    assert "Партии не найдены" in client.get("/batches", params={"within_days": "0"}).text


def test_list_ignores_malformed_filters(client: TestClient, product_id: int) -> None:
    _receive(client, product_id, batch_code="STILLHERE")

    response = client.get(
        "/batches",
        params={"product_id": "abc", "status_filter": "zzz", "within_days": "-5", "stock": "q", "msg": "<script>"},
    )

    assert response.status_code == 200
    assert "STILLHERE" in response.text
    assert "<script>" not in response.text.split("<main")[1].split("</main>")[0]


@pytest.mark.parametrize(
    ("overrides", "message"),
    [
        ({"product_id": ""}, "Выберите товар."),
        ({"product_id": "999"}, "Выберите товар."),
        ({"expiration_date": ""}, "Укажите срок годности"),
        ({"expiration_date": "2026-02-30"}, "Укажите срок годности"),
        ({"received_date": "вчера"}, "Укажите дату поступления"),
        ({"expiration_date": _days(-1), "received_date": _days(0)}, "Срок годности не может быть раньше"),
        ({"expiration_date": _days(-1), "received_date": ""}, "Срок годности не может быть раньше"),
        ({"quantity_received": ""}, "Введите количество"),
        ({"quantity_received": "0"}, "Введите количество"),
        ({"quantity_received": "-3"}, "Введите количество"),
        ({"quantity_received": "2,5"}, "Введите количество"),
        ({"quantity_on_hand": "25"}, "Остаток — целое число"),
        ({"quantity_on_hand": "-1"}, "Остаток — целое число"),
        ({"quantity_on_hand": "abc"}, "Остаток — целое число"),
        ({"unit_cost": ""}, "Введите себестоимость"),
        ({"unit_cost": "0"}, "Введите себестоимость"),
        ({"unit_cost": "-5"}, "Введите себестоимость"),
        ({"unit_cost": "1,234"}, "Введите себестоимость"),
        ({"batch_code": "x" * 65}, "Код партии не должен"),
    ],
)
def test_invalid_form_is_422_and_nothing_is_saved(
    client: TestClient, product_id: int, overrides: dict, message: str
) -> None:
    response = _receive(client, product_id, **overrides)

    assert response.status_code == 422
    assert message in response.text
    assert "Партия не сохранена" in response.text
    assert client.get("/api/v1/batches").json() == []


def test_invalid_form_keeps_typed_values(client: TestClient, product_id: int) -> None:
    response = _receive(client, product_id, batch_code="ЛОТ-9", quantity_received="abc", unit_cost="12,3")

    assert response.status_code == 422
    assert 'value="ЛОТ-9"' in response.text
    assert 'value="abc"' in response.text
    assert 'value="12,3"' in response.text
    assert f'value="{_days(10)}"' in response.text


def test_inactive_product_is_reported_in_russian(client: TestClient, product_id: int) -> None:
    client.delete(f"/api/v1/products/{product_id}")

    response = _receive(client, product_id)

    assert response.status_code == 422
    assert "Товар неактивен" in response.text
    assert client.get("/api/v1/batches").json() == []


def test_user_input_is_escaped(client: TestClient, product_id: int) -> None:
    _receive(client, product_id, batch_code="<b>x</b>")

    assert "<b>x</b>" not in client.get("/batches").text
