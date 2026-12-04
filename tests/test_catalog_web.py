import pytest
from fastapi.testclient import TestClient


@pytest.fixture
def category_id(client: TestClient) -> int:
    response = client.post("/api/v1/categories", json={"name": "Молочные", "max_discount_percent": 50})
    return response.json()["id"]


def _form(default_category_id: int, /, **overrides) -> dict:
    values = {"sku": "milk-1", "name": "Молоко 1 л", "category_id": str(default_category_id), "price": "450,50"}
    return values | overrides


def _create(client: TestClient, default_category_id: int, /, **overrides):
    return client.post("/products/new", data=_form(default_category_id, **overrides), follow_redirects=False)


def test_empty_list_and_new_form_render_in_russian(client: TestClient) -> None:
    listing = client.get("/products")
    form = client.get("/products/new")

    assert listing.status_code == 200
    assert "Товары не найдены" in listing.text
    assert form.status_code == 200
    assert "Новый товар" in form.text
    assert "Пока нет ни одной категории" in form.text


def test_create_uses_post_redirect_get(client: TestClient, category_id: int) -> None:
    response = _create(client, category_id)

    assert response.status_code == 303
    assert response.headers["location"].endswith("/products?msg=created")
    page = client.get(response.headers["location"])
    assert "Товар добавлен." in page.text
    assert "MILK-1" in page.text
    assert "450,50" in page.text
    assert client.get("/api/v1/products").json()[0]["price_minor"] == 45050


def test_invalid_form_keeps_values_and_shows_errors(client: TestClient, category_id: int) -> None:
    response = _create(client, category_id, name="", price="abc", category_id="")

    assert response.status_code == 422
    assert 'value="milk-1"' in response.text
    assert 'value="abc"' in response.text
    assert "Введите название" in response.text
    assert "Введите цену" in response.text
    assert "Выберите категорию." in response.text
    assert client.get("/api/v1/products").json() == []


def test_duplicate_sku_is_reported_in_russian(client: TestClient, category_id: int) -> None:
    _create(client, category_id)

    response = _create(client, category_id)

    assert response.status_code == 409
    assert "Товар с таким артикулом уже есть" in response.text


def test_edit_deactivate_and_restore(client: TestClient, category_id: int) -> None:
    _create(client, category_id)
    url = "/products/1/edit"
    page = client.get(url)
    assert "Изменить товар" in page.text
    assert 'value="450,50"' in page.text

    # An unchecked checkbox is not submitted, which deactivates the product.
    response = client.post(url, data=_form(category_id, price="400"), follow_redirects=False)
    assert response.status_code == 303
    saved = client.get("/api/v1/products/1").json()
    assert (saved["price_minor"], saved["is_active"]) == (40000, False)
    assert "MILK-1" not in client.get("/products").text
    assert "MILK-1" in client.get("/products", params={"status_filter": "inactive"}).text

    client.post(url, data=_form(category_id, is_active="true"))
    assert client.get("/api/v1/products/1").json()["is_active"] is True


def test_list_ignores_malformed_filters(client: TestClient, category_id: int) -> None:
    _create(client, category_id)

    response = client.get(
        "/products", params={"category_id": "abc", "status_filter": "zzz", "msg": "<script>"}
    )

    assert response.status_code == 200
    assert "MILK-1" in response.text
    assert "<script>" not in response.text.split("<main")[1].split("</main>")[0]


def test_user_input_is_escaped(client: TestClient, category_id: int) -> None:
    _create(client, category_id, name="<b>x</b>")

    assert "<b>x</b>" not in client.get("/products").text


def test_unknown_product_page_is_russian_404(client: TestClient, category_id: int) -> None:
    for response in (
        client.get("/products/999/edit"),
        client.post("/products/999/edit", data=_form(category_id)),
    ):
        assert response.status_code == 404
        assert "Товар не найден" in response.text
