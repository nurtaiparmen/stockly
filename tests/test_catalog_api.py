import pytest
from fastapi.testclient import TestClient

CATEGORIES = "/api/v1/categories"
PRODUCTS = "/api/v1/products"


def _category(client: TestClient, name: str = "Молочные", cap: int = 50) -> dict:
    response = client.post(CATEGORIES, json={"name": name, "max_discount_percent": cap})
    assert response.status_code == 201, response.text
    return response.json()


def _product_payload(default_category_id: int, /, **overrides) -> dict:
    values = {"sku": "MILK-1", "name": "Молоко 1 л", "category_id": default_category_id, "price_minor": 45000}
    return values | overrides


def _product(client: TestClient, category_id: int, **overrides) -> dict:
    response = client.post(PRODUCTS, json=_product_payload(category_id, **overrides))
    assert response.status_code == 201, response.text
    return response.json()


def test_category_create_list_get_update(client: TestClient) -> None:
    dairy = _category(client)
    _category(client, "Выпечка", 70)

    assert [item["name"] for item in client.get(CATEGORIES).json()] == ["Выпечка", "Молочные"]
    assert client.get(CATEGORIES, params={"q": "МОЛ"}).json() == [dairy]
    assert client.get(f"{CATEGORIES}/{dairy['id']}").json() == dairy

    updated = client.patch(f"{CATEGORIES}/{dairy['id']}", json={"max_discount_percent": 90})
    assert updated.status_code == 200
    assert updated.json() == dairy | {"max_discount_percent": 90}


def test_duplicate_category_name_is_409(client: TestClient) -> None:
    _category(client)

    response = client.post(CATEGORIES, json={"name": "молочные", "max_discount_percent": 10})

    assert response.status_code == 409
    assert response.json()["error"] == "conflict"


@pytest.mark.parametrize("cap", [0, 90])
def test_discount_cap_boundaries_are_accepted(client: TestClient, cap: int) -> None:
    assert _category(client, cap=cap)["max_discount_percent"] == cap


@pytest.mark.parametrize(
    "payload",
    [
        {"name": "A", "max_discount_percent": 91},
        {"name": "A", "max_discount_percent": -1},
        {"name": "   ", "max_discount_percent": 10},
        {"name": "x" * 101, "max_discount_percent": 10},
        {"name": "A"},
        {"name": "A", "max_discount_percent": 10, "extra": 1},
    ],
)
def test_category_validation(client: TestClient, payload: dict) -> None:
    assert client.post(CATEGORIES, json=payload).status_code == 422


def test_product_crud_and_soft_delete(client: TestClient) -> None:
    category = _category(client)
    product = _product(client, category["id"], sku="milk-1")
    url = f"{PRODUCTS}/{product['id']}"

    assert product["sku"] == "MILK-1"
    assert product["is_active"] is True
    assert client.get(url).json() == product

    updated = client.patch(url, json={"price_minor": 39900, "name": "Молоко 2 л"})
    assert updated.status_code == 200
    assert updated.json() == product | {"price_minor": 39900, "name": "Молоко 2 л"}

    deleted = client.delete(url)
    assert deleted.status_code == 204
    assert deleted.content == b""
    assert client.get(PRODUCTS).json() == []
    assert client.get(url).json()["is_active"] is False
    assert len(client.get(PRODUCTS, params={"status": "inactive"}).json()) == 1
    assert len(client.get(PRODUCTS, params={"status": "all"}).json()) == 1


def test_product_list_filters(client: TestClient) -> None:
    dairy = _category(client)
    bakery = _category(client, "Выпечка")
    _product(client, dairy["id"])
    _product(client, bakery["id"], sku="BREAD-1", name="Хлеб белый")
    _product(client, bakery["id"], sku="BUN_1", name="Булочка 100%")

    def skus(**params) -> list[str]:
        response = client.get(PRODUCTS, params=params)
        assert response.status_code == 200, response.text
        return [item["sku"] for item in response.json()]

    assert skus(category_id=bakery["id"]) == ["BUN_1", "BREAD-1"]
    assert skus(q="МОЛОКО") == ["MILK-1"]
    assert skus(q="bread") == ["BREAD-1"]
    assert skus(q="%") == ["BUN_1"]  # wildcards are matched literally
    assert skus(q="_") == ["BUN_1"]
    assert skus(limit=1, offset=1) == ["MILK-1"]


def test_duplicate_sku_is_409_on_create_and_update(client: TestClient) -> None:
    category = _category(client)
    _product(client, category["id"])
    other = _product(client, category["id"], sku="MILK-2")

    created = client.post(PRODUCTS, json=_product_payload(category["id"], sku="milk-1"))
    updated = client.patch(f"{PRODUCTS}/{other['id']}", json={"sku": "MILK-1"})
    same = client.patch(f"{PRODUCTS}/{other['id']}", json={"sku": "milk-2"})

    assert created.status_code == 409
    assert updated.status_code == 409
    assert same.status_code == 200


@pytest.mark.parametrize(
    "overrides",
    [
        {"price_minor": 0},
        {"price_minor": -1},
        {"price_minor": 450.5},
        {"price_minor": "45000"},
        {"price_minor": 10**20},
        {"sku": " "},
        {"sku": "MI LK"},
        {"name": ""},
        {"category_id": 999},
    ],
)
def test_product_validation(client: TestClient, overrides: dict) -> None:
    category = _category(client)

    response = client.post(PRODUCTS, json=_product_payload(category["id"], **overrides))

    assert response.status_code == 422
    assert client.get(PRODUCTS).json() == []


def test_patch_rejects_explicit_null(client: TestClient) -> None:
    category = _category(client)
    product = _product(client, category["id"])

    assert client.patch(f"{PRODUCTS}/{product['id']}", json={"name": None}).status_code == 422
    assert client.patch(f"{CATEGORIES}/{category['id']}", json={"name": None}).status_code == 422


@pytest.mark.parametrize("base", [CATEGORIES, PRODUCTS])
def test_unknown_and_out_of_range_ids(client: TestClient, base: str) -> None:
    assert client.get(f"{base}/999").status_code == 404
    assert client.patch(f"{base}/999", json={}).status_code == 404
    assert client.get(f"{base}/{10**30}").status_code == 422


def test_delete_unknown_product_is_404(client: TestClient) -> None:
    assert client.delete(f"{PRODUCTS}/999").status_code == 404
