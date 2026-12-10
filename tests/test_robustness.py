"""The main inventory cycle never answers 500, and every mistake gets an understandable answer.

Browsers (every path outside /api/) get Russian HTML pages; the API keeps answering JSON.
Covers empty lists, ids and barcodes that do not exist, malformed ids in the address, wrong
methods, and control characters (PostgreSQL cannot store NUL; see also tests/test_postgres.py).
"""

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.schemas.text import CONTROL_CHARACTERS_MESSAGE, has_control_characters, strip_control_characters
from tests.conftest import TEST_TODAY

NUL = "\x00"


@pytest.fixture
def lenient(app: FastAPI, client: TestClient) -> TestClient:
    """A client that returns 500 responses instead of raising (what a browser would see)."""
    return TestClient(app, raise_server_exceptions=False, follow_redirects=False)


def _is_html_page(response) -> bool:  # noqa: ANN001
    return response.headers["content-type"].startswith("text/html") and '<html lang="ru">' in response.text


def _category(client: TestClient) -> int:
    response = client.post("/api/v1/categories", json={"name": "Молочные", "max_discount_percent": 50})
    return response.json()["id"]


def _product(client: TestClient, sku: str = "MILK-1", barcode: str | None = "4870012345674") -> int:
    response = client.post(
        "/api/v1/products",
        json={"sku": sku, "name": "Молоко 1 л", "category_id": _category(client), "price_minor": 45000, "barcode": barcode},
    )
    assert response.status_code == 201, response.text
    return response.json()["id"]


# --------------------------------------------------------------------------- empty store


@pytest.mark.parametrize("path", ["/", "/products", "/batches", "/batches/new", "/movements", "/products/new", "/stores"])
def test_every_page_works_on_an_empty_store(client: TestClient, path: str) -> None:
    response = client.get(path)

    assert response.status_code == 200 and _is_html_page(response)


@pytest.mark.parametrize("path", ["/api/v1/products", "/api/v1/batches", "/api/v1/movements", "/api/v1/categories"])
def test_api_lists_are_empty_not_errors(client: TestClient, path: str) -> None:
    assert client.get(path).json() == []


def test_bulk_write_off_on_an_empty_store_is_a_no_op(client: TestClient) -> None:
    assert client.post("/api/v1/movements/write-offs/expired").status_code == 200
    page = client.post("/movements/write-off-expired", follow_redirects=False)
    assert page.status_code == 303


# --------------------------------------------------------------------------- things that do not exist


@pytest.mark.parametrize(
    ("method", "path", "data"),
    [
        ("GET", "/products/999", None),
        ("GET", "/products/999/edit", None),
        ("POST", "/products/999/edit", {"sku": "X", "name": "X", "category_id": "1", "price": "1"}),
        ("POST", "/products/999/sale", {"quantity": "1"}),
        ("POST", "/products/999/write-off", {"batch_id": "1", "quantity": "1", "reason": "damaged"}),
        ("POST", "/products/999/price", {"price": "100"}),
        ("POST", "/products/999/price/apply", {"suggested_price": "100"}),
    ],
)
def test_a_product_that_does_not_exist_gets_a_russian_page(lenient: TestClient, method: str, path: str, data) -> None:  # noqa: ANN001
    response = lenient.request(method, path, data=data)

    assert response.status_code == 404 and _is_html_page(response)
    assert "Товар не найден" in response.text


def test_sales_and_write_offs_of_unknown_records_explain_the_problem(client: TestClient) -> None:
    sale = client.post("/movements/sale", data={"product_id": "999", "quantity": "1"})
    write_off = client.post("/movements/write-off", data={"batch_id": "999", "quantity": "1", "reason": "damaged"})

    assert sale.status_code == 404 and "Товар не найден." in sale.text
    assert write_off.status_code == 404 and _is_html_page(write_off)
    assert client.post("/batches/new", data={"product_id": "999", "expiration_date": "2026-12-10",
                                              "quantity_received": "5", "unit_cost": "100"}).status_code in (404, 422)


@pytest.mark.parametrize(
    "path", ["/api/v1/products/999", "/api/v1/batches/999", "/api/v1/categories/999", "/api/v1/products/999/pricing"]
)
def test_api_records_that_do_not_exist_are_json_404(client: TestClient, path: str) -> None:
    response = client.get(path)

    assert response.status_code == 404 and response.json()["error"] == "not_found"


@pytest.mark.parametrize("code", ["4870000000000", "NO-SUCH-SKU", "  ", "", "молоко"])
def test_an_unknown_barcode_or_sku_falls_back_to_the_list_search(client: TestClient, code: str) -> None:
    response = client.get("/products/lookup", params={"code": code}, follow_redirects=False)

    assert response.status_code == 303
    page = client.get(response.headers["location"])
    assert page.status_code == 200 and "Товары не найдены." in page.text


def test_a_scanned_barcode_with_spaces_still_opens_the_card(client: TestClient) -> None:
    product_id = _product(client)

    response = client.get("/products/lookup", params={"code": " 4870 0123 45674 "}, follow_redirects=False)

    assert response.headers["location"].endswith(f"/products/{product_id}")


# --------------------------------------------------------------------------- malformed addresses and methods


@pytest.mark.parametrize(
    "path", ["/products/abc", "/products/0", "/products/-1", "/products/1.5", "/products/" + "9" * 30, "/products/abc/edit"]
)
def test_a_malformed_id_in_the_address_is_a_russian_page(lenient: TestClient, path: str) -> None:
    response = lenient.get(path)

    assert response.status_code == 422 and _is_html_page(response)
    assert "Неверная ссылка или данные" in response.text and 'id="error-page"' in response.text


def test_a_malformed_id_in_a_form_address_is_a_russian_page(lenient: TestClient) -> None:
    response = lenient.post("/products/abc/sale", data={"quantity": "1"})

    assert response.status_code == 422 and _is_html_page(response)


def test_a_malformed_id_in_the_api_stays_json(client: TestClient) -> None:
    response = client.get("/api/v1/products/abc")

    assert response.status_code == 422 and response.headers["content-type"] == "application/json"


def test_an_unknown_page_is_a_russian_404(lenient: TestClient) -> None:
    response = lenient.get("/no-such-page")

    assert response.status_code == 404 and _is_html_page(response)
    assert "Страница не найдена" in response.text


def test_an_unknown_api_path_stays_json(client: TestClient) -> None:
    response = client.get("/api/v1/no-such-thing")

    assert response.status_code == 404 and response.json() == {"detail": "Not Found"}


def test_opening_a_form_action_directly_is_explained(lenient: TestClient) -> None:
    response = lenient.get("/products/1/sale")

    assert response.status_code == 405 and _is_html_page(response)
    assert "Действие недоступно" in response.text and "POST" in response.headers["allow"]


def test_an_unexpected_failure_is_a_russian_page_or_json(app: FastAPI, client: TestClient) -> None:
    @app.get("/_boom")
    def _boom() -> None:
        raise RuntimeError("boom")

    @app.get("/api/_boom")
    def _api_boom() -> None:
        raise RuntimeError("boom")

    lenient = TestClient(app, raise_server_exceptions=False)
    page, api = lenient.get("/_boom"), lenient.get("/api/_boom")

    assert page.status_code == 500 and _is_html_page(page) and "Что-то пошло не так" in page.text
    assert "boom" not in page.text  # no internals shown
    assert api.status_code == 500 and api.json() == {"error": "internal_error", "detail": "Unexpected server error."}


# --------------------------------------------------------------------------- control characters


@pytest.mark.parametrize(
    ("field", "value"),
    [("sku", f"AB{NUL}C"), ("name", f"Молоко{NUL}"), ("sku", "A\x07B"), ("name", "Хлеб\x1b[31m")],
)
def test_product_form_rejects_control_characters(client: TestClient, field: str, value: str) -> None:
    _category(client)
    data = {"sku": "MILK-1", "name": "Молоко", "category_id": "1", "price": "450"} | {field: value}

    response = client.post("/products/new", data=data)

    assert response.status_code == 422
    assert CONTROL_CHARACTERS_MESSAGE in response.text
    assert client.get("/api/v1/products").json() == []


def test_batch_form_rejects_a_control_character_in_the_code(client: TestClient) -> None:
    product_id = _product(client)

    response = client.post("/batches/new", data={
        "product_id": str(product_id), "batch_code": f"L1{NUL}", "received_date": TEST_TODAY.isoformat(),
        "expiration_date": "2026-12-10", "quantity_received": "5", "unit_cost": "100",
    })

    assert response.status_code == 422 and CONTROL_CHARACTERS_MESSAGE in response.text
    assert client.get("/api/v1/batches").json() == []


def test_store_form_rejects_control_characters(client: TestClient) -> None:
    response = client.post("/stores", data={"name": f"Магазин{NUL}", "address": ""})

    assert response.status_code == 422 and CONTROL_CHARACTERS_MESSAGE in response.text


@pytest.mark.parametrize(
    ("path", "body"),
    [
        ("/api/v1/categories", {"name": f"Хлеб{NUL}", "max_discount_percent": 10}),
        ("/api/v1/products", {"sku": f"X{NUL}", "name": "Хлеб", "category_id": 1, "price_minor": 100}),
        ("/api/v1/products", {"sku": "X", "name": f"Хлеб{NUL}", "category_id": 1, "price_minor": 100}),
        ("/api/v1/stores", {"name": f"Магазин{NUL}"}),
        ("/api/v1/stores", {"name": "Магазин", "address": f"ул.{NUL}"}),
    ],
)
def test_api_rejects_control_characters_with_422(client: TestClient, path: str, body: dict) -> None:
    _category(client)

    response = client.post(path, json=body)

    assert response.status_code == 422
    assert any(error["type"] == "control_characters" for error in response.json()["detail"])


def test_api_rejects_control_characters_in_batch_codes_and_reasons(client: TestClient) -> None:
    product_id = _product(client)
    batch = {"product_id": product_id, "expiration_date": "2026-12-10", "quantity_received": 5, "unit_cost_minor": 100}
    assert client.post("/api/v1/batches", json=batch | {"batch_code": f"L{NUL}"}).status_code == 422
    batch_id = client.post("/api/v1/batches", json=batch).json()["id"]

    response = client.post("/api/v1/movements/write-offs", json={"batch_id": batch_id, "quantity": 1, "reason": f"x{NUL}"})

    assert response.status_code == 422
    assert client.get(f"/api/v1/batches/{batch_id}").json()["quantity_on_hand"] == 5


def test_api_patch_rejects_control_characters(client: TestClient) -> None:
    product_id = _product(client)

    assert client.patch(f"/api/v1/products/{product_id}", json={"name": f"a{NUL}"}).status_code == 422
    assert client.patch("/api/v1/categories/1", json={"name": f"a{NUL}"}).status_code == 422


def test_tabs_and_line_breaks_are_still_just_whitespace(client: TestClient) -> None:
    _category(client)

    response = client.post(
        "/api/v1/products", json={"sku": "BREAD-1", "name": "Хлеб\tбелый\nнарезной", "category_id": 1, "price_minor": 100}
    )

    assert response.status_code == 201 and response.json()["name"] == "Хлеб белый нарезной"


@pytest.mark.parametrize(
    ("path", "params"),
    [
        ("/products", {"q": NUL}),
        ("/products", {"q": f"мол{NUL}око"}),
        ("/products/lookup", {"code": NUL}),
        ("/products/lookup", {"code": f"4870012345674{NUL}"}),
        ("/api/v1/products", {"q": NUL}),
        ("/api/v1/products", {"barcode": NUL}),
        ("/api/v1/categories", {"q": NUL}),
    ],
)
def test_control_characters_in_searches_are_dropped(client: TestClient, path: str, params: dict) -> None:
    _product(client)

    response = client.get(path, params=params, follow_redirects=False)

    assert response.status_code in (200, 303)


def test_a_search_still_finds_what_the_visible_characters_match(client: TestClient) -> None:
    product_id = _product(client)

    assert [p["id"] for p in client.get("/api/v1/products", params={"q": f"мол{NUL}око"}).json()] == [product_id]
    lookup = client.get("/products/lookup", params={"code": f"4870012345674{NUL}"}, follow_redirects=False)
    assert lookup.headers["location"].endswith(f"/products/{product_id}")
    assert client.get("/api/v1/products", params={"barcode": NUL}).json() == []  # an exact filter matches nothing


def test_text_helpers() -> None:
    assert has_control_characters("a\x00b") and has_control_characters("\x7f") and has_control_characters("\x9b")
    assert not has_control_characters("Молоко 3,2 %\t\n«Простоквашино»")
    assert strip_control_characters("4870\x00012\x07") == "4870012"
    assert strip_control_characters("a\tb") == "a\tb"


# --------------------------------------------------------------------------- the main cycle, end to end


def test_main_cycle_through_the_web_forms(client: TestClient) -> None:
    category_id = _category(client)
    created = client.post("/products/new", data={
        "sku": "kef-1", "name": "Кефир 1 л", "category_id": str(category_id), "price": "520", "barcode": "4870012345674",
    }, follow_redirects=False)
    assert created.status_code == 303
    product_id = client.get("/api/v1/products").json()[0]["id"]

    edited = client.post(f"/products/{product_id}/edit", data={
        "sku": "KEF-1", "name": "Кефир 2,5 % 1 л", "category_id": str(category_id), "price": "540,50",
        "barcode": "4870012345674", "is_active": "true",
    }, follow_redirects=False)
    assert edited.status_code == 303
    assert client.get(f"/api/v1/products/{product_id}").json()["price_minor"] == 54050

    batches = [("2026-11-28", "5"), ("2026-12-02", "3"), ("2026-12-20", "10")]  # expired, critical, ok on 2026-12-01
    for expires, quantity in batches:
        response = client.post("/batches/new", data={
            "product_id": str(product_id), "received_date": "2026-11-20", "expiration_date": expires,
            "quantity_received": quantity, "unit_cost": "350",
        }, follow_redirects=False)
        assert response.status_code == 303, response.text
    statuses = [b["expiry_status"] for b in client.get("/api/v1/batches", params={"product_id": product_id}).json()]
    assert statuses == ["expired", "critical", "ok"]
    dashboard = client.get("/").text
    assert "Кефир 2,5 % 1 л" in dashboard  # in "Требует внимания"

    too_many = client.post(f"/products/{product_id}/sale", data={"quantity": "14"})
    assert too_many.status_code == 409 and "Недостаточно" in too_many.text
    sold = client.post(f"/products/{product_id}/sale", data={"quantity": "4"}, follow_redirects=False)
    assert sold.status_code == 303
    on_hand = {b["expiration_date"]: b["quantity_on_hand"] for b in client.get("/api/v1/batches").json()}
    assert on_hand == {"2026-11-28": 5, "2026-12-02": 0, "2026-12-20": 9}  # FEFO, expired stock never sold

    written_off = client.post("/movements/write-off-expired", follow_redirects=False)
    assert written_off.status_code == 303
    assert {b["expiration_date"]: b["quantity_on_hand"] for b in client.get("/api/v1/batches").json()}["2026-11-28"] == 0
    history = client.get("/movements").text
    assert "Кефир 2,5 % 1 л" in history


@pytest.mark.parametrize(
    "data",
    [
        {"quantity": ""}, {"quantity": "0"}, {"quantity": "-1"}, {"quantity": "abc"}, {"quantity": "1.5"},
        {"quantity": "9" * 30}, {"quantity": "1", "unit_price": "abc"}, {"quantity": "1", "unit_price": "-5"},
    ],
)
def test_bad_sale_input_gets_a_message_not_an_error(client: TestClient, data: dict) -> None:
    product_id = _product(client)

    response = client.post(f"/products/{product_id}/sale", data=data)

    assert response.status_code in (409, 422) and _is_html_page(response)
    assert "invalid-feedback" in response.text or "alert-danger" in response.text


@pytest.mark.parametrize(
    "overrides",
    [
        {"expiration_date": ""}, {"expiration_date": "2026-13-01"}, {"expiration_date": "01.12.2026"},
        {"expiration_date": "2026-11-01"},  # before the received date
        {"quantity_received": "0"}, {"quantity_received": "abc"}, {"quantity_received": "9" * 20},
        {"unit_cost": ""}, {"unit_cost": "-1"}, {"quantity_on_hand": "99"}, {"product_id": "abc"},
    ],
)
def test_bad_batch_input_gets_a_message_not_an_error(client: TestClient, overrides: dict) -> None:
    product_id = _product(client)
    data = {"product_id": str(product_id), "received_date": "2026-11-20", "expiration_date": "2026-12-10",
            "quantity_received": "5", "unit_cost": "100"} | overrides

    response = client.post("/batches/new", data=data)

    assert response.status_code == 422 and "invalid-feedback" in response.text
    assert client.get("/api/v1/batches").json() == []


# --------------------------------------------------------------------------- no leaked database connections

LEAK_PROBES = [
    ("GET", "/", {}),
    ("GET", "/products/abc", {}),  # 422 page rendered after the session was closed
    ("POST", "/products/abc/sale", {"data": {"quantity": "1"}}),
    ("POST", "/products/new", {"data": {"is_active": "maybe"}}),
    ("GET", "/products/999", {}),
    ("POST", "/products/1/sale", {"data": {"quantity": "999"}}),  # 409 inside the endpoint
    ("GET", "/products", {"headers": {"X-Store-Id": "999"}}),  # business error page outside /api/
    ("GET", "/api/v1/products/abc", {}),
    ("GET", "/no-such-page", {}),
]


def test_error_pages_never_leave_a_database_connection_open(tmp_path) -> None:  # noqa: ANN001
    from app.config import Settings
    from app.main import create_app

    application = create_app(Settings(database_url=f"sqlite:///{(tmp_path / 'leak.db').as_posix()}"))
    with TestClient(application, raise_server_exceptions=False) as client:
        _product(client)
        for method, path, kwargs in LEAK_PROBES:
            response = client.request(method, path, **kwargs)
            assert response.status_code < 500, path
            assert application.state.engine.pool.checkedout() == 0, (method, path, response.status_code)
