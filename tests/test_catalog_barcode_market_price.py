"""Barcode and market price: validation, uniqueness, search, API, web pages and DB upgrade."""

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError
from sqlalchemy import inspect, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.database import create_db_engine, init_db
from app.exceptions import DuplicateBarcodeError, DuplicateSkuError
from app.schemas.catalog import (
    MAX_PRICE_MINOR,
    CategoryCreate,
    ProductCreate,
    ProductUpdate,
    normalize_barcode,
)
from app.services import catalog
from app.services.money import format_minor

CATEGORIES = "/api/v1/categories"
PRODUCTS = "/api/v1/products"
MILK_BARCODE = "4870012345678"
KEFIR_BARCODE = "4870012399991"


# --- Schema validation ---


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (None, None),
        ("", None),
        ("   ", None),
        (MILK_BARCODE, MILK_BARCODE),
        ("  4870012345678\t", MILK_BARCODE),
        ("4870 0123 4567 8", MILK_BARCODE),
        ("12345678", "12345678"),  # EAN-8
        ("12345678901234", "12345678901234"),  # GTIN-14
    ],
)
def test_barcode_is_trimmed_and_normalized(raw: str | None, expected: str | None) -> None:
    assert normalize_barcode(raw) == expected


@pytest.mark.parametrize(
    "raw",
    ["1234567", "123456789012345", "abc12345", "1234-5678", "4870012345678x", "١٢٣٤٥٦٧٨"],
)
def test_invalid_barcode_is_rejected(raw: str) -> None:
    with pytest.raises(ValueError):
        normalize_barcode(raw)
    with pytest.raises(ValidationError):
        ProductCreate(sku="A", name="A", category_id=1, price_minor=100, barcode=raw)


@pytest.mark.parametrize("value", [0, -1, 1.5, "100", True, MAX_PRICE_MINOR + 1])
def test_invalid_market_price_is_rejected(value) -> None:
    with pytest.raises(ValidationError):
        ProductCreate(sku="A", name="A", category_id=1, price_minor=100, market_price_minor=value)


def test_new_fields_are_optional_and_default_to_none() -> None:
    data = ProductCreate(sku="A", name="A", category_id=1, price_minor=100)

    assert data.barcode is None
    assert data.market_price_minor is None


def test_patch_allows_null_only_for_the_optional_fields() -> None:
    cleared = ProductUpdate(barcode=None, market_price_minor=None)
    assert cleared.model_dump(exclude_unset=True) == {"barcode": None, "market_price_minor": None}
    with pytest.raises(ValidationError):
        ProductUpdate(price_minor=None)


# --- Service layer ---


@pytest.fixture
def dairy(db_session: Session):
    return catalog.create_category(db_session, CategoryCreate(name="Молочные", max_discount_percent=50))


def _product(category_id: int, **overrides) -> ProductCreate:
    values = {"sku": "milk-1", "name": "Молоко 1 л", "category_id": category_id, "price_minor": 45000}
    return ProductCreate(**(values | overrides))


def test_product_is_stored_with_barcode_and_market_price(db_session: Session, dairy) -> None:
    product = catalog.create_product(
        db_session, _product(dairy.id, barcode=" 4870 0123 45678 ", market_price_minor=49900)
    )

    stored = catalog.get_product(db_session, product.id)
    assert stored.barcode == MILK_BARCODE
    assert stored.market_price_minor == 49900


def test_existing_behavior_without_new_fields_still_works(db_session: Session, dairy) -> None:
    product = catalog.create_product(db_session, _product(dairy.id))

    assert (product.barcode, product.market_price_minor) == (None, None)


def test_barcode_is_unique_when_provided(db_session: Session, dairy) -> None:
    catalog.create_product(db_session, _product(dairy.id, barcode=MILK_BARCODE))

    with pytest.raises(DuplicateBarcodeError):
        catalog.create_product(
            db_session, _product(dairy.id, sku="kefir-1", barcode=f" {MILK_BARCODE[:4]} {MILK_BARCODE[4:]}")
        )
    db_session.rollback()
    assert len(catalog.list_products(db_session, status="all")) == 1


def test_products_without_barcode_do_not_conflict(db_session: Session, dairy) -> None:
    catalog.create_product(db_session, _product(dairy.id, sku="a"))
    catalog.create_product(db_session, _product(dairy.id, sku="b", barcode="  "))
    catalog.create_product(db_session, _product(dairy.id, sku="c", barcode=None))

    assert len(catalog.list_products(db_session)) == 3


def test_duplicate_sku_is_still_reported_as_sku_error(db_session: Session, dairy) -> None:
    catalog.create_product(db_session, _product(dairy.id, barcode=MILK_BARCODE))

    with pytest.raises(DuplicateSkuError):
        catalog.create_product(db_session, _product(dairy.id, barcode=KEFIR_BARCODE))


def test_update_barcode_rules(db_session: Session, dairy) -> None:
    milk = catalog.create_product(db_session, _product(dairy.id, barcode=MILK_BARCODE))
    kefir = catalog.create_product(db_session, _product(dairy.id, sku="kefir-1"))

    with pytest.raises(DuplicateBarcodeError):
        catalog.update_product(db_session, kefir.id, ProductUpdate(barcode=MILK_BARCODE))
    db_session.rollback()
    assert catalog.get_product(db_session, kefir.id).barcode is None

    # Saving a product with its own barcode is not a conflict.
    same = catalog.update_product(db_session, milk.id, ProductUpdate(barcode=MILK_BARCODE, name="Молоко"))
    assert (same.barcode, same.name) == (MILK_BARCODE, "Молоко")

    # Clearing frees the barcode for another product.
    assert catalog.update_product(db_session, milk.id, ProductUpdate(barcode=None)).barcode is None
    assert catalog.update_product(db_session, kefir.id, ProductUpdate(barcode=MILK_BARCODE)).barcode == MILK_BARCODE


def test_update_market_price_set_change_and_clear(db_session: Session, dairy) -> None:
    product = catalog.create_product(db_session, _product(dairy.id))

    assert catalog.update_product(db_session, product.id, ProductUpdate(market_price_minor=50000)).market_price_minor == 50000
    # Omitted fields stay unchanged.
    assert catalog.update_product(db_session, product.id, ProductUpdate(name="Другое")).market_price_minor == 50000
    assert catalog.update_product(db_session, product.id, ProductUpdate(market_price_minor=None)).market_price_minor is None


def test_soft_deleted_product_keeps_its_barcode_reserved(db_session: Session, dairy) -> None:
    product = catalog.create_product(db_session, _product(dairy.id, barcode=MILK_BARCODE))
    catalog.deactivate_product(db_session, product.id)

    with pytest.raises(DuplicateBarcodeError):
        catalog.create_product(db_session, _product(dairy.id, sku="other", barcode=MILK_BARCODE))


# --- Search ---


@pytest.fixture
def catalog_items(db_session: Session, dairy):
    milk = catalog.create_product(db_session, _product(dairy.id, barcode=MILK_BARCODE))
    kefir = catalog.create_product(
        db_session, _product(dairy.id, sku="kefir-1", name="Кефир 1%", barcode=KEFIR_BARCODE)
    )
    plain = catalog.create_product(db_session, _product(dairy.id, sku="cheese-1", name="Сыр"))
    return milk, kefir, plain


def test_q_finds_by_full_and_partial_barcode(db_session: Session, catalog_items) -> None:
    milk, kefir, _plain = catalog_items

    assert catalog.list_products(db_session, q=MILK_BARCODE) == [milk]
    assert catalog.list_products(db_session, q="12345678") == [milk]
    assert catalog.list_products(db_session, q="99991") == [kefir]
    assert set(catalog.list_products(db_session, q="48700123")) == {milk, kefir}
    assert catalog.list_products(db_session, q="000000") == []


def test_q_with_spaces_in_barcode_still_matches(db_session: Session, catalog_items) -> None:
    milk, _kefir, _plain = catalog_items

    assert catalog.list_products(db_session, q="4870 0123 4567 8") == [milk]


def test_q_still_searches_name_and_sku(db_session: Session, catalog_items) -> None:
    milk, kefir, plain = catalog_items

    assert catalog.list_products(db_session, q="кефир") == [kefir]
    assert catalog.list_products(db_session, q="cheese") == [plain]
    assert catalog.list_products(db_session, q="молоко") == [milk]


def test_barcode_filter_is_exact(db_session: Session, catalog_items) -> None:
    milk, _kefir, _plain = catalog_items

    assert catalog.list_products(db_session, barcode=MILK_BARCODE) == [milk]
    assert catalog.list_products(db_session, barcode=" 4870 0123 4567 8 ") == [milk]
    assert catalog.list_products(db_session, barcode="4870012345") == []
    assert catalog.list_products(db_session, barcode="not-a-barcode") == []
    assert len(catalog.list_products(db_session, barcode="   ")) == 3  # blank means no filter


def test_barcode_filter_combines_with_other_filters(db_session: Session, catalog_items) -> None:
    milk, _kefir, _plain = catalog_items

    assert catalog.list_products(db_session, barcode=MILK_BARCODE, category_id=milk.category_id) == [milk]
    assert catalog.list_products(db_session, barcode=MILK_BARCODE, category_id=999) == []
    catalog.deactivate_product(db_session, milk.id)
    assert catalog.list_products(db_session, barcode=MILK_BARCODE) == []
    assert catalog.list_products(db_session, barcode=MILK_BARCODE, status="inactive") == [milk]


def test_search_treats_like_wildcards_literally(db_session: Session, catalog_items) -> None:
    _milk, kefir, _plain = catalog_items

    assert catalog.list_products(db_session, q="%") == [kefir]  # only the name containing a literal "%"
    assert catalog.list_products(db_session, q="_") == []


# --- Database constraints ---


def test_database_backs_up_barcode_and_market_price_rules(db_session: Session, dairy) -> None:
    catalog.create_product(db_session, _product(dairy.id, barcode=MILK_BARCODE))
    catalog.create_product(db_session, _product(dairy.id, sku="kefir-1"))

    for statement in (
        "UPDATE products SET market_price_minor = 0",
        "UPDATE products SET market_price_minor = -5",
        f"UPDATE products SET barcode = '{MILK_BARCODE}' WHERE sku = 'KEFIR-1'",
    ):
        with pytest.raises(IntegrityError):
            db_session.execute(text(statement))
        db_session.rollback()


# --- API ---


def _category(client: TestClient) -> int:
    response = client.post(CATEGORIES, json={"name": "Молочные", "max_discount_percent": 50})
    return response.json()["id"]


def _payload(category_id: int, **overrides) -> dict:
    values = {"sku": "MILK-1", "name": "Молоко 1 л", "category_id": category_id, "price_minor": 45000}
    return values | overrides


def _create(client: TestClient, category_id: int, **overrides):
    return client.post(PRODUCTS, json=_payload(category_id, **overrides))


def test_api_create_returns_new_fields(client: TestClient) -> None:
    category_id = _category(client)

    response = _create(client, category_id, barcode=" 4870 0123 45678", market_price_minor=49900)

    assert response.status_code == 201
    body = response.json()
    assert (body["barcode"], body["market_price_minor"]) == (MILK_BARCODE, 49900)
    assert client.get(f"{PRODUCTS}/{body['id']}").json() == body


def test_api_new_fields_default_to_null(client: TestClient) -> None:
    category_id = _category(client)

    body = _create(client, category_id).json()

    assert (body["barcode"], body["market_price_minor"]) == (None, None)


@pytest.mark.parametrize(
    "overrides",
    [
        {"barcode": "123"},
        {"barcode": "abcdefgh"},
        {"barcode": "1" * 15},
        {"barcode": 12345678},
        {"market_price_minor": 0},
        {"market_price_minor": -100},
        {"market_price_minor": 10.5},
        {"market_price_minor": "100"},
        {"market_price_minor": MAX_PRICE_MINOR + 1},
    ],
)
def test_api_rejects_invalid_new_fields(client: TestClient, overrides: dict) -> None:
    category_id = _category(client)

    assert _create(client, category_id, **overrides).status_code == 422
    assert client.get(PRODUCTS).json() == []


def test_api_duplicate_barcode_is_409(client: TestClient) -> None:
    category_id = _category(client)
    _create(client, category_id, barcode=MILK_BARCODE)

    response = _create(client, category_id, sku="KEFIR-1", barcode=MILK_BARCODE)

    assert response.status_code == 409
    assert response.json()["error"] == "conflict"
    assert "barcode" in response.json()["detail"]
    assert len(client.get(PRODUCTS).json()) == 1


def test_api_patch_barcode_and_market_price(client: TestClient) -> None:
    category_id = _category(client)
    milk = _create(client, category_id, barcode=MILK_BARCODE, market_price_minor=49900).json()
    url = f"{PRODUCTS}/{milk['id']}"

    changed = client.patch(url, json={"market_price_minor": 47000}).json()
    assert (changed["barcode"], changed["market_price_minor"]) == (MILK_BARCODE, 47000)

    cleared = client.patch(url, json={"barcode": None, "market_price_minor": None}).json()
    assert (cleared["barcode"], cleared["market_price_minor"]) == (None, None)

    assert client.patch(url, json={"market_price_minor": 0}).status_code == 422
    assert client.patch(url, json={"barcode": "12"}).status_code == 422
    assert client.patch(url, json={"price_minor": None}).status_code == 422


def test_api_patch_duplicate_barcode_is_409(client: TestClient) -> None:
    category_id = _category(client)
    _create(client, category_id, barcode=MILK_BARCODE)
    kefir = _create(client, category_id, sku="KEFIR-1").json()

    response = client.patch(f"{PRODUCTS}/{kefir['id']}", json={"barcode": MILK_BARCODE})

    assert response.status_code == 409
    assert client.get(f"{PRODUCTS}/{kefir['id']}").json()["barcode"] is None


def test_api_search_by_barcode(client: TestClient) -> None:
    category_id = _category(client)
    milk = _create(client, category_id, barcode=MILK_BARCODE).json()
    _create(client, category_id, sku="KEFIR-1", name="Кефир", barcode=KEFIR_BARCODE)
    _create(client, category_id, sku="CHEESE-1", name="Сыр")

    by_q = client.get(PRODUCTS, params={"q": "12345678"}).json()
    by_barcode = client.get(PRODUCTS, params={"barcode": MILK_BARCODE}).json()

    assert by_q == by_barcode == [milk]
    assert client.get(PRODUCTS, params={"barcode": "4870012345"}).json() == []
    assert client.get(PRODUCTS, params={"barcode": "x" * 65}).status_code == 422
    assert [item["sku"] for item in client.get(PRODUCTS, params={"q": "кефир"}).json()] == ["KEFIR-1"]
    assert len(client.get(PRODUCTS).json()) == 3


# --- Web pages (Russian UI) ---


def _form(category_id: int, **overrides) -> dict:
    values = {
        "sku": "milk-1",
        "name": "Молоко 1 л",
        "category_id": str(category_id),
        "price": "450,50",
        "barcode": "",
        "market_price": "",
    }
    return values | overrides


def _post_new(client: TestClient, category_id: int, **overrides):
    return client.post("/products/new", data=_form(category_id, **overrides), follow_redirects=False)


def test_web_form_shows_new_russian_fields(client: TestClient) -> None:
    _category(client)

    page = client.get("/products/new").text

    assert "Штрихкод" in page
    assert "Рыночная цена" in page


def test_web_create_with_barcode_and_market_price(client: TestClient) -> None:
    category_id = _category(client)

    response = _post_new(client, category_id, barcode="4870 0123 4567 8", market_price="499,90")

    assert response.status_code == 303
    saved = client.get(f"{PRODUCTS}/1").json()
    assert (saved["barcode"], saved["market_price_minor"]) == (MILK_BARCODE, 49990)
    listing = client.get("/products").text
    assert MILK_BARCODE in listing
    assert "499,90" in listing
    assert "Рыночная цена" in listing


def test_web_blank_optional_fields_are_stored_as_null(client: TestClient) -> None:
    category_id = _category(client)

    assert _post_new(client, category_id, barcode="  ", market_price=" ").status_code == 303
    saved = client.get(f"{PRODUCTS}/1").json()
    assert (saved["barcode"], saved["market_price_minor"]) == (None, None)


@pytest.mark.parametrize(
    ("overrides", "message"),
    [
        ({"barcode": "12ab"}, "Штрихкод должен состоять только из цифр"),
        ({"barcode": "123"}, "Штрихкод должен состоять только из цифр"),
        ({"market_price": "abc"}, "Введите рыночную цену"),
        ({"market_price": "0"}, "Введите рыночную цену"),
        ({"market_price": "-5"}, "Введите рыночную цену"),
        ({"market_price": "1,234"}, "Введите рыночную цену"),
    ],
)
def test_web_invalid_new_fields_keep_values_and_show_errors(
    client: TestClient, overrides: dict, message: str
) -> None:
    category_id = _category(client)

    response = _post_new(client, category_id, **overrides)

    assert response.status_code == 422
    assert message in response.text
    assert next(iter(overrides.values())) in response.text  # typed value is shown again
    assert client.get(PRODUCTS).json() == []


def test_web_invalid_barcode_and_price_are_reported_together(client: TestClient) -> None:
    category_id = _category(client)

    response = _post_new(client, category_id, barcode="12ab", market_price="abc", price="x")

    assert response.status_code == 422
    for message in ("Штрихкод должен", "Введите рыночную цену", "Введите цену больше нуля"):
        assert message in response.text


def test_web_duplicate_barcode_is_reported_in_russian(client: TestClient) -> None:
    category_id = _category(client)
    _post_new(client, category_id, barcode=MILK_BARCODE)

    response = _post_new(client, category_id, sku="kefir-1", barcode=MILK_BARCODE)

    assert response.status_code == 409
    assert "Товар с таким штрихкодом уже есть" in response.text
    assert len(client.get(PRODUCTS).json()) == 1


def test_web_edit_prefills_and_clears_optional_fields(client: TestClient) -> None:
    category_id = _category(client)
    _post_new(client, category_id, barcode=MILK_BARCODE, market_price="1250,50")
    url = "/products/1/edit"

    page = client.get(url).text
    assert f'value="{MILK_BARCODE}"' in page
    assert f'value="{format_minor(125050)}"' in page

    client.post(url, data=_form(category_id, is_active="true", barcode="", market_price=""))
    saved = client.get(f"{PRODUCTS}/1").json()
    assert (saved["barcode"], saved["market_price_minor"]) == (None, None)


def test_web_edit_keeps_own_barcode_without_conflict(client: TestClient) -> None:
    category_id = _category(client)
    _post_new(client, category_id, barcode=MILK_BARCODE)

    response = client.post(
        "/products/1/edit",
        data=_form(category_id, is_active="true", barcode=MILK_BARCODE, name="Молоко 2 л"),
        follow_redirects=False,
    )

    assert response.status_code == 303
    assert client.get(f"{PRODUCTS}/1").json()["name"] == "Молоко 2 л"


def test_web_search_finds_product_by_barcode(client: TestClient) -> None:
    category_id = _category(client)
    _post_new(client, category_id, barcode=MILK_BARCODE)
    _post_new(client, category_id, sku="kefir-1", name="Кефир", barcode=KEFIR_BARCODE)

    page = client.get("/products", params={"q": "4870012399"}).text

    assert "KEFIR-1" in page
    assert "MILK-1" not in page
    assert "Название, артикул или штрихкод" in page
    assert "Товар со штрихкодом" in client.get("/products", params={"q": "00000000"}).text  # offers to add it


# --- Existing databases ---


def test_init_db_upgrades_a_database_created_before_the_new_columns(tmp_path) -> None:
    url = f"sqlite:///{(tmp_path / 'old.db').as_posix()}"
    engine = create_db_engine(url)
    with engine.begin() as connection:
        connection.execute(
            text(
                "CREATE TABLE categories (id INTEGER PRIMARY KEY, name VARCHAR(100) NOT NULL, "
                "name_key VARCHAR(300) NOT NULL UNIQUE, max_discount_percent INTEGER NOT NULL)"
            )
        )
        connection.execute(
            text(
                "CREATE TABLE products (id INTEGER PRIMARY KEY, sku VARCHAR(64) NOT NULL UNIQUE, "
                "name VARCHAR(200) NOT NULL, name_key VARCHAR(600) NOT NULL, "
                "category_id INTEGER NOT NULL REFERENCES categories (id), price_minor INTEGER NOT NULL, "
                "is_active BOOLEAN NOT NULL, CONSTRAINT ck_products_price_minor_positive CHECK (price_minor > 0))"
            )
        )
        connection.execute(text("INSERT INTO categories VALUES (1, 'Молочные', 'молочные', 50)"))
        connection.execute(text("INSERT INTO products VALUES (1, 'MILK-1', 'Молоко', 'молоко', 1, 45000, 1)"))

    init_db(engine)
    init_db(engine)  # running it again is harmless

    columns = {column["name"] for column in inspect(engine).get_columns("products")}
    assert {"barcode", "market_price_minor"} <= columns
    with engine.connect() as connection:
        row = connection.execute(text("SELECT sku, price_minor, barcode, market_price_minor FROM products")).one()
    assert tuple(row) == ("MILK-1", 45000, None, None)

    with engine.begin() as connection:
        connection.execute(text(f"UPDATE products SET barcode = '{MILK_BARCODE}', market_price_minor = 100"))
        connection.execute(
            text(
                "INSERT INTO products (id, sku, name, name_key, category_id, price_minor, is_active, store_id) "
                "VALUES (2, 'B', 'b', 'b', 1, 100, 1, (SELECT MIN(id) FROM stores))"
            )
        )
    with pytest.raises(IntegrityError):
        with engine.begin() as connection:
            connection.execute(text(f"UPDATE products SET barcode = '{MILK_BARCODE}' WHERE id = 2"))
    with pytest.raises(IntegrityError):
        with engine.begin() as connection:
            connection.execute(text("UPDATE products SET market_price_minor = 0 WHERE id = 2"))
    engine.dispose()


# --- Branding ---


def test_pages_and_api_use_the_stockly_brand(client: TestClient) -> None:
    for path in ("/", "/products", "/products/new"):
        page = client.get(path).text
        assert "Stockly" in page
        assert "FreshPrice" not in page
    assert client.get("/openapi.json").json()["info"]["title"] == "Stockly"
