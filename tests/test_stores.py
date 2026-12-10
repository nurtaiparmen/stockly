"""Multi-store support: the Store model, the active-store choice, and strict data isolation.

Two stores sell the same things; whatever one of them does must never show up in, change, or be
limited by the other. The checks run through every layer: services, the web UI and the JSON API.
"""

from datetime import date, timedelta
from urllib.parse import urlsplit

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import func, select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.exceptions import (
    DuplicateSkuError,
    DuplicateStoreError,
    InsufficientStockError,
    NotFoundError,
    StoreNotFoundError,
)
from app.models import Batch, Product, Store, StockMovement
from app.models.stores import DEFAULT_STORE_NAME
from app.schemas.catalog import CategoryCreate, ProductCreate
from app.schemas.inventory import BatchCreate
from app.schemas.stores import StoreCreate
from app.services import catalog as catalog_service
from app.services import dashboard as dashboard_service
from app.services import inventory as inventory_service
from app.services import movements as movement_service
from app.services import pricing as pricing_service
from app.services import stores as stores_service
from app.store_scope import (
    StoreMismatchError,
    StoreNotSelectedError,
    bind_session_to_store,
    require_store_id,
)
from tests.conftest import TEST_TODAY as TODAY

BARCODE = "4870012345674"


def _days(offset: int) -> date:
    return TODAY + timedelta(days=offset)


@pytest.fixture
def category_id(db_session: Session) -> int:
    return catalog_service.create_category(db_session, CategoryCreate(name="Молочные", max_discount_percent=50)).id


@pytest.fixture
def store_a(db_session: Session) -> Store:
    """The default store (what a request without any choice uses)."""
    return stores_service.get_default_store(db_session)


@pytest.fixture
def store_b(db_session: Session) -> Store:
    return stores_service.create_store(db_session, StoreCreate(name="Магазин Б", address="ул. Абая, 1"))


@pytest.fixture
def session_a(app: FastAPI, client: TestClient, store_a: Store) -> Session:
    session = app.state.session_factory()
    bind_session_to_store(session, store_a.id)
    yield session
    session.close()


@pytest.fixture
def session_b(app: FastAPI, client: TestClient, store_b: Store) -> Session:
    session = app.state.session_factory()
    bind_session_to_store(session, store_b.id)
    yield session
    session.close()


def _product(db: Session, category_id: int, sku: str = "MILK-1", barcode: str | None = BARCODE, price: int = 45000) -> int:
    return catalog_service.create_product(
        db, ProductCreate(sku=sku, name="Молоко 1 л", category_id=category_id, price_minor=price, barcode=barcode)
    ).id


def _batch(db: Session, product_id: int, expires_in: int, quantity: int = 10, cost: int = 30000) -> int:
    return inventory_service.receive_batch(
        db,
        BatchCreate(
            product_id=product_id,
            received_date=_days(-10),
            expiration_date=_days(expires_in),
            quantity_received=quantity,
            unit_cost_minor=cost,
        ),
        TODAY,
    ).id


def _count(db: Session, model) -> int:
    return db.scalar(select(func.count()).select_from(model))


# --- The Store model and the default store ---


def test_a_new_database_starts_with_the_demo_store(db_session: Session) -> None:
    stores = stores_service.list_stores(db_session)

    assert [(store.id, store.name, store.address) for store in stores] == [(1, DEFAULT_STORE_NAME, "")]
    assert DEFAULT_STORE_NAME == "Демо-магазин"
    assert stores[0].created_at.tzinfo is not None


def test_creating_stores_trims_text_and_rejects_duplicates(db_session: Session) -> None:
    store = stores_service.create_store(db_session, StoreCreate(name="  Магнум   Центр ", address=" ул.  Абая, 1 "))

    assert (store.name, store.address) == ("Магнум Центр", "ул. Абая, 1")
    with pytest.raises(DuplicateStoreError):  # same name and address, any letter case
        stores_service.create_store(db_session, StoreCreate(name="МАГНУМ ЦЕНТР", address="ул. абая, 1"))
    # A chain may have several stores with one name; only name + address together must differ.
    other = stores_service.create_store(db_session, StoreCreate(name="Магнум Центр", address="пр. Назарбаева, 5"))
    assert other.id != store.id


@pytest.mark.parametrize("payload", [{"name": ""}, {"name": "   "}, {"name": "x" * 121}, {"name": "a", "address": "y" * 256}])
def test_store_validation(payload: dict) -> None:
    with pytest.raises(ValueError):
        StoreCreate(**payload)


def test_unknown_store_is_not_found(db_session: Session) -> None:
    with pytest.raises(StoreNotFoundError):
        stores_service.get_store(db_session, 999)


# --- A session works in exactly one store ---


def test_the_default_store_gets_the_existing_session(db_session: Session, store_a: Store) -> None:
    assert require_store_id(db_session) == store_a.id


def test_a_session_without_a_store_cannot_read_or_write_store_data(app: FastAPI, client: TestClient, category_id: int) -> None:
    unbound = app.state.session_factory()
    try:
        with pytest.raises(StoreNotSelectedError):
            unbound.scalars(select(Product)).all()
        with pytest.raises(StoreNotSelectedError):
            unbound.scalar(select(func.count(Batch.id)))
        with pytest.raises(StoreNotSelectedError):
            unbound.get(Product, 1)
        unbound.add(Product(sku="X", name="x", name_key="x", category_id=category_id, price_minor=100))
        with pytest.raises(StoreNotSelectedError):
            unbound.flush()
        unbound.rollback()
        assert unbound.scalar(select(func.count(Store.id))) == 1  # stores themselves are not store-owned
    finally:
        unbound.close()


def test_rows_cannot_be_written_into_or_moved_to_another_store(
    session_a: Session, store_a: Store, store_b: Store, category_id: int
) -> None:
    session_a.add(Product(sku="X", name="x", name_key="x", category_id=category_id, price_minor=100, store_id=store_b.id))
    with pytest.raises(StoreMismatchError):
        session_a.flush()
    session_a.rollback()

    product_id = _product(session_a, category_id)
    product = session_a.get(Product, product_id)
    product.store_id = store_b.id
    with pytest.raises(StoreMismatchError):
        session_a.flush()
    session_a.rollback()


def test_a_session_cannot_switch_stores_with_unsaved_changes(session_a: Session, store_b: Store, category_id: int) -> None:
    session_a.add(Product(sku="X", name="x", name_key="x", category_id=category_id, price_minor=100))
    with pytest.raises(RuntimeError):
        bind_session_to_store(session_a, store_b.id)
    session_a.rollback()


def test_switching_a_clean_session_forgets_the_old_stores_objects(
    session_a: Session, store_a: Store, store_b: Store, category_id: int
) -> None:
    product_id = _product(session_a, category_id)
    assert session_a.get(Product, product_id) is not None

    bind_session_to_store(session_a, store_b.id)

    assert session_a.get(Product, product_id) is None  # not served from the identity map
    bind_session_to_store(session_a, store_a.id)
    assert session_a.get(Product, product_id) is not None


# --- Catalog isolation ---


def test_each_store_has_its_own_catalog_with_its_own_sku_and_barcode(
    session_a: Session, session_b: Session, category_id: int
) -> None:
    id_a = _product(session_a, category_id, price=45000)
    id_b = _product(session_b, category_id, price=52000)  # same SKU and barcode: allowed in another store

    assert id_a != id_b
    assert [p.id for p in catalog_service.list_products(session_a, status="all")] == [id_a]
    assert [p.id for p in catalog_service.list_products(session_b, status="all")] == [id_b]
    assert catalog_service.find_product_by_code(session_a, BARCODE).id == id_a
    assert catalog_service.find_product_by_code(session_b, BARCODE).id == id_b
    assert catalog_service.find_product_by_code(session_b, "MILK-1").price_minor == 52000
    with pytest.raises(NotFoundError):
        catalog_service.get_product(session_a, id_b)
    with pytest.raises(NotFoundError):
        catalog_service.get_product(session_b, id_a)


def test_sku_is_still_unique_inside_one_store(session_a: Session, category_id: int) -> None:
    _product(session_a, category_id)
    with pytest.raises(DuplicateSkuError):
        _product(session_a, category_id, barcode=None)


def test_another_stores_product_cannot_be_changed_or_deactivated(
    session_a: Session, session_b: Session, category_id: int
) -> None:
    product_b = _product(session_b, category_id)

    with pytest.raises(NotFoundError):
        catalog_service.deactivate_product(session_a, product_b)
    with pytest.raises(NotFoundError):
        pricing_service.set_price(session_a, product_b, 100, TODAY)
    assert session_b.get(Product, product_b).is_active is True


def test_categories_are_shared_by_all_stores(session_a: Session, session_b: Session, category_id: int) -> None:
    assert [c.id for c in catalog_service.list_categories(session_a)] == [category_id]
    assert [c.id for c in catalog_service.list_categories(session_b)] == [category_id]


# --- Inventory, FEFO and the red zone ---


def test_batches_and_fefo_are_separate_per_store(session_a: Session, session_b: Session, category_id: int) -> None:
    product_a, product_b = _product(session_a, category_id), _product(session_b, category_id)
    batch_a = _batch(session_a, product_a, expires_in=5)
    batch_b = _batch(session_b, product_b, expires_in=2)  # earlier expiry, but another store's

    assert [b.id for b in inventory_service.list_batches(session_a, TODAY)] == [batch_a]
    assert [b.id for b in inventory_service.list_batches(session_b, TODAY)] == [batch_b]
    with pytest.raises(NotFoundError):
        inventory_service.get_batch(session_a, batch_b, TODAY)


def test_a_batch_cannot_be_received_for_another_stores_product(
    session_a: Session, session_b: Session, category_id: int
) -> None:
    product_b = _product(session_b, category_id)

    with pytest.raises(Exception, match=str(product_b)):  # UnknownProductError: not a product of this store
        _batch(session_a, product_b, expires_in=5)
    assert _count(session_b, Batch) == 0


def test_red_zone_filters_only_see_their_own_store(session_a: Session, session_b: Session, category_id: int) -> None:
    _batch(session_a, _product(session_a, category_id), expires_in=1)
    _batch(session_b, _product(session_b, category_id), expires_in=-2)
    _batch(session_b, _product(session_b, category_id, sku="B-2", barcode=None), expires_in=0)

    assert len(inventory_service.list_batches(session_a, TODAY, alert=True)) == 1
    assert len(inventory_service.list_batches(session_b, TODAY, alert=True)) == 2
    assert [b.expiry_status for b in inventory_service.list_batches(session_a, TODAY, status="expired")] == []
    assert len(inventory_service.list_batches(session_b, TODAY, status="expired")) == 1


# --- Sales and write-offs ---


def test_a_sale_never_takes_stock_from_another_store(session_a: Session, session_b: Session, category_id: int) -> None:
    product_a, product_b = _product(session_a, category_id), _product(session_b, category_id)
    batch_a = _batch(session_a, product_a, expires_in=5, quantity=3)
    batch_b = _batch(session_b, product_b, expires_in=2, quantity=100)  # plenty, and expiring sooner

    with pytest.raises(InsufficientStockError):  # store A only has 3
        movement_service.record_sale(session_a, product_a, 4, today=TODAY)
    movement_service.record_sale(session_a, product_a, 3, today=TODAY)

    assert session_a.get(Batch, batch_a).quantity_on_hand == 0
    assert session_b.get(Batch, batch_b).quantity_on_hand == 100
    assert movement_service.sellable_quantity(session_b, product_b, TODAY) == 100
    assert _count(session_b, StockMovement) == 0


def test_selling_another_stores_product_is_not_found(session_a: Session, session_b: Session, category_id: int) -> None:
    product_b = _product(session_b, category_id)
    batch_b = _batch(session_b, product_b, expires_in=5)

    with pytest.raises(NotFoundError):
        movement_service.record_sale(session_a, product_b, 1, today=TODAY)
    with pytest.raises(NotFoundError):
        movement_service.record_write_off(session_a, batch_b, 1, reason="damaged", today=TODAY)
    assert session_b.get(Batch, batch_b).quantity_on_hand == 10


def test_bulk_write_off_of_expired_stock_stays_inside_the_store(
    session_a: Session, session_b: Session, category_id: int
) -> None:
    product_a, product_b = _product(session_a, category_id), _product(session_b, category_id)
    _batch(session_a, product_a, expires_in=-1, quantity=4)
    batch_b = _batch(session_b, product_b, expires_in=-1, quantity=6)

    assert movement_service.count_expired_in_stock(session_a, TODAY) == 1
    result = movement_service.write_off_all_expired(session_a, TODAY)

    assert (result.batches_count, result.units_count) == (1, 4)
    assert session_b.get(Batch, batch_b).quantity_on_hand == 6  # untouched
    assert movement_service.count_expired_in_stock(session_b, TODAY) == 1
    assert [m.product_id for m in movement_service.list_movements(session_a)] == [product_a]
    assert movement_service.list_movements(session_b) == []


# --- Pricing and the dashboard ---


def test_pricing_assistant_looks_only_at_its_own_stores_batches(
    session_a: Session, session_b: Session, category_id: int
) -> None:
    product_a, product_b = _product(session_a, category_id), _product(session_b, category_id)
    _batch(session_a, product_a, expires_in=30)
    _batch(session_b, product_b, expires_in=0)  # critical, but only in store B

    assert pricing_service.assess_expiry_risk(session_a, product_a, TODAY).level == "ok"
    assert pricing_service.assess_expiry_risk(session_b, product_b, TODAY).level == "critical"
    # B's product id seen from store A: no stock at all, not B's critical batch.
    assert pricing_service.assess_expiry_risk(session_a, product_b, TODAY).level == "no_stock"


def test_the_dashboard_adds_up_one_store_at_a_time(session_a: Session, session_b: Session, category_id: int) -> None:
    product_a, product_b = _product(session_a, category_id), _product(session_b, category_id)
    _batch(session_a, product_a, expires_in=-1, quantity=5, cost=10000)
    _batch(session_a, product_a, expires_in=20, quantity=10, cost=10000)
    _batch(session_b, product_b, expires_in=2, quantity=7, cost=20000)
    movement_service.record_sale(session_a, product_a, 2, today=TODAY)
    movement_service.record_sale(session_b, product_b, 7, today=TODAY)

    a = dashboard_service.build_dashboard(session_a, TODAY)
    b = dashboard_service.build_dashboard(session_b, TODAY)

    assert (a.active_skus, a.stock.expired_units, a.stock.total_units) == (1, 5, 13)
    assert (a.today_totals.sales_units, a.today_totals.revenue_minor) == (2, 90000)
    assert [item.product_id for item in a.attention] == [product_a] and a.attention[0].level == "expired"
    assert (b.stock.expired_units, b.stock.total_units, b.today_totals.sales_units) == (0, 0, 7)
    assert b.attention == []  # sold out: nothing left to worry about
    assert b.today_totals.revenue_minor == 7 * 45000


# --- The database itself refuses to mix stores ---


def test_database_rejects_a_batch_or_movement_pointing_at_another_stores_product(
    session_a: Session, session_b: Session, store_a: Store, store_b: Store, category_id: int
) -> None:
    product_a = _product(session_a, category_id)
    batch_a = _batch(session_a, product_a, expires_in=5)
    raw_batch = (
        "INSERT INTO batches (product_id, received_date, expiration_date, quantity_received, quantity_on_hand, "
        "unit_cost_minor, created_at, store_id) VALUES (:p, '2026-11-01', '2026-12-10', 5, 5, 100, "
        "'2026-11-01 00:00:00', :s)"
    )
    raw_movement = (
        "INSERT INTO stock_movements (product_id, batch_id, movement_type, quantity, unit_price_minor, "
        "unit_cost_minor, business_date, created_at, store_id) VALUES (:p, :b, 'sale', 1, 100, 100, "
        "'2026-12-01', '2026-12-01 00:00:00', :s)"
    )

    session_b.execute(text(raw_batch), {"p": product_a, "s": store_a.id})  # right store: fine
    for statement, values in (
        (raw_batch, {"p": product_a, "s": store_b.id}),
        (raw_movement, {"p": product_a, "b": batch_a, "s": store_b.id}),
    ):
        with pytest.raises(IntegrityError):
            session_b.execute(text(statement), values)
        session_b.rollback()


def test_a_store_with_data_cannot_be_deleted(db_session: Session, store_a: Store, category_id: int) -> None:
    _product(db_session, category_id)

    with pytest.raises(IntegrityError):
        db_session.execute(text("DELETE FROM stores WHERE id = :id"), {"id": store_a.id})
    db_session.rollback()


# --- Web: choosing the active store ---


def _web_product(client: TestClient, store_id: int, sku: str = "MILK-1", barcode: str | None = BARCODE, name: str = "Молоко 1 л") -> int:
    category = client.post(
        "/api/v1/categories", json={"name": "Молочные", "max_discount_percent": 50}, headers={"X-Store-Id": str(store_id)}
    )
    category_id = category.json()["id"] if category.status_code == 201 else 1
    response = client.post(
        "/api/v1/products",
        json={"sku": sku, "name": name, "category_id": category_id, "price_minor": 45000, "barcode": barcode},
        headers={"X-Store-Id": str(store_id)},
    )
    assert response.status_code == 201, response.text
    return response.json()["id"]


def _web_batch(client: TestClient, store_id: int, product_id: int, expires_in: int, quantity: int = 10) -> int:
    response = client.post(
        "/api/v1/batches",
        json={
            "product_id": product_id, "received_date": _days(-10).isoformat(),
            "expiration_date": _days(expires_in).isoformat(), "quantity_received": quantity, "unit_cost_minor": 30000,
        },
        headers={"X-Store-Id": str(store_id)},
    )
    assert response.status_code == 201, response.text
    return response.json()["id"]


def test_every_page_shows_the_active_store_and_the_switcher(client: TestClient, store_b: Store) -> None:
    for path in ("/", "/products", "/batches", "/movements", "/stores"):
        page = client.get(path).text
        assert 'id="store-switcher"' in page, path
        assert DEFAULT_STORE_NAME in page and store_b.name in page, path
        assert "Новый магазин" in page and 'id="new-store-modal"' in page, path


def test_without_a_choice_the_default_store_is_active(client: TestClient, store_b: Store) -> None:
    current = client.get("/api/v1/stores/current").json()

    assert (current["id"], current["name"]) == (1, DEFAULT_STORE_NAME)


def test_switching_store_remembers_it_and_returns_to_the_same_list_page(client: TestClient, store_b: Store) -> None:
    response = client.post(
        "/stores/switch", data={"store_id": str(store_b.id), "next": "/products?q=milk"}, follow_redirects=False
    )

    assert response.status_code == 303 and response.headers["location"] == "/products"
    cookie = response.headers["set-cookie"]
    assert f"stockly_store_id={store_b.id}" in cookie and "HttpOnly" in cookie and "SameSite=lax" in cookie
    assert client.get("/api/v1/stores/current").json()["id"] == store_b.id
    assert f'aria-current="true"' in client.get("/").text


@pytest.mark.parametrize(
    "target", ["https://evil.example/", "//evil.example", "/products/5", "/stores", "javascript:alert(1)", "", "/\\evil.example"]
)
def test_switching_never_redirects_outside_the_list_pages(client: TestClient, store_b: Store, target: str) -> None:
    response = client.post("/stores/switch", data={"store_id": str(store_b.id), "next": target}, follow_redirects=False)

    assert response.status_code == 303 and response.headers["location"] == "/"


@pytest.mark.parametrize("bad", ["", "abc", "0", "-1", "999", "1.5", "9" * 40])
def test_switching_to_an_unknown_store_changes_nothing(client: TestClient, bad: str) -> None:
    response = client.post("/stores/switch", data={"store_id": bad}, follow_redirects=False)

    assert response.status_code == 404 and "Такого магазина нет" in response.text
    assert "set-cookie" not in response.headers


@pytest.mark.parametrize("cookie", ["999", "abc", "", "-3", "1; Path=/", "9" * 40])
def test_a_stale_or_damaged_cookie_falls_back_to_the_default_store(client: TestClient, cookie: str) -> None:
    response = client.get("/api/v1/stores/current", headers={"Cookie": f"stockly_store_id={cookie}"})

    assert response.status_code == 200 and response.json()["id"] == 1


def test_creating_a_store_in_the_ui_selects_it(client: TestClient) -> None:
    response = client.post("/stores", data={"name": "Магнум Алмалы", "address": "ул. Фурманова, 10"}, follow_redirects=False)

    assert response.status_code == 303
    assert urlsplit(response.headers["location"])._replace(scheme="", netloc="").geturl() == "/?msg=store_created"
    assert "stockly_store_id=2" in response.headers["set-cookie"]
    dashboard = client.get("/?msg=store_created").text
    assert "Магазин создан и выбран" in dashboard and "Магнум Алмалы" in dashboard
    assert client.get("/api/v1/stores/current").json() == {
        "id": 2, "name": "Магнум Алмалы", "address": "ул. Фурманова, 10",
        "created_at": client.get("/api/v1/stores/current").json()["created_at"], "login": None,
    }


def test_store_form_errors_keep_what_was_typed(client: TestClient) -> None:
    empty = client.post("/stores", data={"name": "   ", "address": "ул. Абая"})
    assert empty.status_code == 422
    assert "Введите название магазина" in empty.text and "ул. Абая" in empty.text
    assert len(client.get("/api/v1/stores").json()) == 1

    client.post("/stores", data={"name": "Магнум", "address": "ул. Абая"})
    duplicate = client.post("/stores", data={"name": "магнум", "address": "УЛ. АБАЯ"})
    assert duplicate.status_code == 409 and "Магазин с таким названием и адресом уже есть" in duplicate.text
    assert len(client.get("/api/v1/stores").json()) == 2


def test_the_stores_page_lists_every_store_and_marks_the_active_one(client: TestClient, store_b: Store) -> None:
    page = client.get("/stores").text

    assert "Демо-магазин" in page and "Магазин Б" in page and "ул. Абая, 1" in page
    assert page.count("Активен") == 1


# --- Web: everything works inside the chosen store ---


def test_products_added_in_the_ui_land_in_the_active_store(client: TestClient, store_b: Store) -> None:
    client.post("/api/v1/categories", json={"name": "Молочные", "max_discount_percent": 50})
    client.post("/stores/switch", data={"store_id": str(store_b.id)})

    created = client.post(
        "/products/new",
        data={"sku": "MILK-1", "name": "Молоко Б", "category_id": "1", "price": "450", "barcode": BARCODE},
        follow_redirects=False,
    )

    assert created.status_code == 303
    assert "Молоко Б" in client.get("/products").text
    client.post("/stores/switch", data={"store_id": "1"})
    assert "Молоко Б" not in client.get("/products").text
    assert [p["name"] for p in client.get("/api/v1/products", headers={"X-Store-Id": str(store_b.id)}).json()] == ["Молоко Б"]


def test_barcode_scan_finds_the_product_of_the_active_store_only(client: TestClient, store_b: Store) -> None:
    product_a = _web_product(client, 1, name="Молоко А")
    product_b = _web_product(client, store_b.id, name="Молоко Б")  # same barcode, other store

    scan_a = client.get("/products/lookup", params={"code": BARCODE}, follow_redirects=False)
    assert urlsplit(scan_a.headers["location"]).path == f"/products/{product_a}"
    client.post("/stores/switch", data={"store_id": str(store_b.id)})
    scan_b = client.get("/products/lookup", params={"code": BARCODE}, follow_redirects=False)
    assert urlsplit(scan_b.headers["location"]).path == f"/products/{product_b}"
    assert "Молоко Б" in client.get(scan_b.headers["location"]).text


def test_a_code_only_the_other_store_knows_is_not_found(client: TestClient, store_b: Store) -> None:
    _web_product(client, store_b.id, sku="ONLY-B", barcode="4600000000019", name="Только у Б")

    scan = client.get("/products/lookup", params={"code": "4600000000019"}, follow_redirects=False)

    # No exact match here, so the scanner falls back to the list search - which finds nothing,
    # and offers to add the product to THIS store.
    assert urlsplit(scan.headers["location"]).path == "/products"
    result = client.get(scan.headers["location"])
    assert "Только у Б" not in result.text
    assert "Товар со штрихкодом" in result.text and "/products/new?barcode=4600000000019" in result.text


def test_product_cards_and_forms_of_another_store_are_not_found(client: TestClient, store_b: Store) -> None:
    product_b = _web_product(client, store_b.id)
    batch_b = _web_batch(client, store_b.id, product_b, expires_in=-1)  # expired: the card would offer a write-off

    assert client.get(f"/products/{product_b}").status_code == 404
    assert client.get(f"/products/{product_b}/edit").status_code == 404
    assert client.get(f"/batches/new?product_id={product_b}").status_code == 200  # form still opens ...
    assert f'<option value="{product_b}"' not in client.get("/batches/new").text  # ... but never lists the other store's product
    assert client.post(f"/products/{product_b}/sale", data={"quantity": "1"}).status_code == 404
    write_off = client.post("/movements/write-off", data={"batch_id": str(batch_b), "reason": "damaged"})
    assert write_off.status_code == 404
    assert client.post(f"/dashboard/write-off-expired/{product_b}", follow_redirects=False).headers["location"].endswith(
        "msg=expired_none"
    )
    on_hand = client.get("/api/v1/batches", headers={"X-Store-Id": str(store_b.id)}).json()[0]["quantity_on_hand"]
    assert on_hand == 10


def test_a_sale_in_the_ui_only_touches_the_active_store(client: TestClient, store_b: Store) -> None:
    product_a = _web_product(client, 1)
    product_b = _web_product(client, store_b.id)
    _web_batch(client, 1, product_a, expires_in=5, quantity=5)
    batch_b = _web_batch(client, store_b.id, product_b, expires_in=5, quantity=5)

    client.post("/stores/switch", data={"store_id": str(store_b.id)})
    sold = client.post("/movements/sale", data={"product_id": str(product_b), "quantity": "2"}, follow_redirects=False)

    assert sold.status_code == 303
    assert client.get("/api/v1/batches", headers={"X-Store-Id": "1"}).json()[0]["quantity_on_hand"] == 5
    assert client.get(f"/api/v1/batches/{batch_b}", headers={"X-Store-Id": str(store_b.id)}).json()["quantity_on_hand"] == 3
    assert "Молоко 1 л" in client.get("/movements").text
    client.post("/stores/switch", data={"store_id": "1"})
    assert "Движений пока нет" in client.get("/movements").text  # store A recorded nothing


def test_the_dashboard_follows_the_active_store(client: TestClient, store_b: Store) -> None:
    product_b = _web_product(client, store_b.id, name="Кефир Б", sku="KEF-B", barcode=None)
    _web_batch(client, store_b.id, product_b, expires_in=-2)

    assert "Кефир Б" not in client.get("/").text
    client.post("/stores/switch", data={"store_id": str(store_b.id)})
    dashboard = client.get("/").text
    assert "Кефир Б" in dashboard and "Требует внимания" in dashboard


# --- API: the X-Store-Id header ---


def test_api_store_endpoints(client: TestClient) -> None:
    created = client.post("/api/v1/stores", json={"name": "Магазин Б", "address": "ул. Абая, 1"})
    assert created.status_code == 201
    assert {"id", "name", "address", "created_at", "login"} == set(created.json())
    assert client.post("/api/v1/stores", json={"name": "магазин б", "address": "УЛ. АБАЯ, 1"}).status_code == 409
    assert client.post("/api/v1/stores", json={"name": ""}).status_code == 422
    assert client.post("/api/v1/stores", json={"name": "x", "bogus": 1}).status_code == 422
    assert [s["name"] for s in client.get("/api/v1/stores").json()] == ["Демо-магазин", "Магазин Б"]


def test_the_header_chooses_the_store_for_every_endpoint(client: TestClient, store_b: Store) -> None:
    product_b = _web_product(client, store_b.id, name="Молоко Б")
    _web_product(client, 1, name="Молоко А")
    b = {"X-Store-Id": str(store_b.id)}

    assert [p["name"] for p in client.get("/api/v1/products", headers=b).json()] == ["Молоко Б"]
    assert [p["name"] for p in client.get("/api/v1/products").json()] == ["Молоко А"]
    assert client.get(f"/api/v1/products/{product_b}").status_code == 404  # default store: not its product
    assert client.get(f"/api/v1/products/{product_b}", headers=b).status_code == 200
    assert client.get("/api/v1/stores/current", headers=b).json()["id"] == store_b.id


def test_the_header_beats_the_cookie(client: TestClient, store_b: Store) -> None:
    client.post("/stores/switch", data={"store_id": str(store_b.id)})

    assert client.get("/api/v1/stores/current").json()["id"] == store_b.id
    assert client.get("/api/v1/stores/current", headers={"X-Store-Id": "1"}).json()["id"] == 1


def test_a_wrong_header_is_an_error_not_a_silent_default(client: TestClient) -> None:
    unknown = client.get("/api/v1/products", headers={"X-Store-Id": "999"})
    assert unknown.status_code == 404 and unknown.json()["error"] == "store_not_found"
    for bad in ("abc", "0", "-1", "1.5", "9" * 40):
        response = client.get("/api/v1/products", headers={"X-Store-Id": bad})
        assert response.status_code == 422 and response.json()["error"] == "invalid_store_id", bad


def test_api_sales_and_write_offs_are_scoped_by_the_header(client: TestClient, store_b: Store) -> None:
    b = {"X-Store-Id": str(store_b.id)}
    product_a, product_b = _web_product(client, 1), _web_product(client, store_b.id)
    batch_b = _web_batch(client, store_b.id, product_b, expires_in=5, quantity=4)
    _web_batch(client, 1, product_a, expires_in=5, quantity=1)

    assert client.post("/api/v1/movements/sales", json={"product_id": product_b, "quantity": 1}).status_code == 404
    assert client.post("/api/v1/movements/sales", json={"product_id": product_a, "quantity": 2}).status_code == 409
    assert client.post("/api/v1/movements/sales", json={"product_id": product_b, "quantity": 2}, headers=b).status_code == 201
    assert client.post(
        "/api/v1/movements/write-offs", json={"batch_id": batch_b, "quantity": 1, "reason": "damaged"}
    ).status_code == 404
    assert [m["quantity"] for m in client.get("/api/v1/movements", headers=b).json()] == [2]
    assert client.get("/api/v1/movements").json() == []
    assert client.get("/api/v1/products/%d/pricing" % product_b).status_code == 404


def test_the_openapi_schema_documents_the_header(client: TestClient) -> None:
    parameters = client.get("/openapi.json").json()["paths"]["/api/v1/products"]["get"]["parameters"]

    assert any(parameter["name"] == "X-Store-Id" and parameter["in"] == "header" for parameter in parameters)


def test_health_works_whichever_store_is_chosen(client: TestClient) -> None:
    assert client.get("/api/v1/health").json()["status"] == "ok"


# --- Dynamic markdown: the suggestion and the new price stay inside the store ---


def test_a_markdown_is_applied_in_one_store_only(client: TestClient, store_b: Store) -> None:
    a, b = {"X-Store-Id": "1"}, {"X-Store-Id": str(store_b.id)}
    product_a = _web_product(client, 1)
    product_b = _web_product(client, store_b.id)  # same SKU, same price 450 ₸
    _web_batch(client, 1, product_a, expires_in=0)  # expires today: 50 % off suggested
    _web_batch(client, store_b.id, product_b, expires_in=30)  # fresh: no markdown

    suggestion_a = client.get(f"/api/v1/products/{product_a}/pricing", headers=a).json()
    suggestion_b = client.get(f"/api/v1/products/{product_b}/pricing", headers=b).json()
    assert suggestion_a["changes_price"] is True and suggestion_b["changes_price"] is False

    applied = client.post(
        f"/api/v1/products/{product_a}/pricing/apply",
        json={"suggested_price_minor": suggestion_a["suggested_price_minor"]},
        headers=a,
    )
    assert applied.status_code == 200 and applied.json()["price_minor"] < 45000
    assert client.get(f"/api/v1/products/{product_b}", headers=b).json()["price_minor"] == 45000  # untouched

    # Neither the suggestion nor the new price can be reached from the other store.
    assert client.get(f"/api/v1/products/{product_a}/pricing", headers=b).status_code == 404
    assert client.post(f"/api/v1/products/{product_a}/price", json={"price_minor": 100}, headers=b).status_code == 404
    assert client.post(
        f"/api/v1/products/{product_b}/pricing/apply", json={"suggested_price_minor": 100}, headers=a
    ).status_code == 404


def test_a_markdown_applied_from_the_dashboard_follows_the_active_store(client: TestClient, store_b: Store) -> None:
    product_a = _web_product(client, 1)
    _web_batch(client, 1, product_a, expires_in=0)
    client.post("/stores/switch", data={"store_id": str(store_b.id)})

    other_store = client.post(f"/products/{product_a}/price/apply", data={"suggested_price": "22500"})

    assert other_store.status_code == 404
    assert client.get(f"/api/v1/products/{product_a}", headers={"X-Store-Id": "1"}).json()["price_minor"] == 45000


# --- Demo data and the seed command ---


def test_seeding_one_store_leaves_the_others_alone(app: FastAPI, client: TestClient, store_b: Store, category_id: int) -> None:
    from app import seed

    own = app.state.session_factory()
    bind_session_to_store(own, 1)
    kept = _product(own, category_id, sku="REAL-1", barcode=None)
    own.close()
    seeded = app.state.session_factory()
    bind_session_to_store(seeded, store_b.id)

    report = seed.seed_demo(seeded, TODAY)

    assert report.products_created > 0
    assert _count(seeded, Product) == report.products_created
    with app.state.session_factory() as session_a:
        bind_session_to_store(session_a, 1)
        assert [p.id for p in catalog_service.list_products(session_a, status="all")] == [kept]
        assert _count(session_a, Batch) == _count(session_a, StockMovement) == 0
    removed = seed.reset_all(seeded)  # wipes store B only; categories A's product still uses survive
    assert removed.products_deleted == report.products_created
    assert _count(seeded, Product) == 0
    with app.state.session_factory() as session_a:
        bind_session_to_store(session_a, 1)
        assert _count(session_a, Product) == 1
        assert catalog_service.get_category(session_a, category_id).id == category_id
    seeded.close()


def test_seed_command_loads_the_chosen_store(tmp_path, capsys: pytest.CaptureFixture[str]) -> None:
    from app import seed
    from app.database import create_db_engine, create_session_factory, init_db

    url = f"sqlite:///{(tmp_path / 'seed.db').as_posix()}"
    engine = create_db_engine(url)
    init_db(engine)
    with create_session_factory(engine)() as session:
        stores_service.create_store(session, StoreCreate(name="Магазин Б"))
    engine.dispose()
    args = ["--database-url", url, "--today", TODAY.isoformat()]

    assert seed.main([*args, "--store-id", "2"]) == 0
    output = capsys.readouterr().out
    assert "Store id 2" in output and output.isascii()
    assert seed.main([*args, "--store-id", "99"]) == 2
    assert "store 99 does not exist" in capsys.readouterr().out

    engine = create_db_engine(url)
    with engine.connect() as connection:
        per_store = connection.execute(text("SELECT store_id, COUNT(*) FROM products GROUP BY store_id")).all()
    engine.dispose()
    assert [store_id for store_id, _count_ in per_store] == [2]  # nothing leaked into the default store
