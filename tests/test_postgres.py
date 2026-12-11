"""The same application on a real PostgreSQL database (what runs in production on Neon).

These tests need a PostgreSQL server and are skipped unless TEST_POSTGRES_URL is set, for example:

    TEST_POSTGRES_URL=postgresql://postgres@127.0.0.1:5432/stockly_test pytest tests/test_postgres.py

WARNING: the schema `public` of that database is dropped before every test. Use an empty throwaway database.
"""

import os
import threading
from collections.abc import Iterator
from datetime import date

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import Engine, inspect, text
from sqlalchemy.exc import IntegrityError

from app import seed
from app.config import Settings
from app.database import create_db_engine, init_db
from app.dependencies import get_today
from app.main import create_app
from tests.test_store_migration import LOGIN_COLUMNS, ddl_statements, strip_store_login

POSTGRES_URL = os.getenv("TEST_POSTGRES_URL", "")
pytestmark = pytest.mark.skipif(not POSTGRES_URL, reason="TEST_POSTGRES_URL is not set")

TODAY = date(2026, 12, 1)
HUGE_PRICE_MINOR = 99_000_000_000  # 990 million KZT, far beyond a 32-bit INTEGER


def _wipe(engine: Engine) -> None:
    with engine.begin() as connection:
        connection.execute(text("DROP SCHEMA public CASCADE"))
        connection.execute(text("CREATE SCHEMA public"))


@pytest.fixture
def engine() -> Iterator[Engine]:
    engine = create_db_engine(POSTGRES_URL)
    _wipe(engine)
    yield engine
    _wipe(engine)
    engine.dispose()


@pytest.fixture
def app(engine: Engine) -> FastAPI:
    # postgres:// is what Render and Neon hand out; the app rewrites it itself.
    application = create_app(Settings(database_url=POSTGRES_URL.replace("postgresql://", "postgres://", 1)))
    application.dependency_overrides[get_today] = lambda: TODAY
    return application


@pytest.fixture
def client(app: FastAPI) -> Iterator[TestClient]:
    with TestClient(app) as test_client:  # runs the lifespan: tables and the default store
        yield test_client


def _category(client: TestClient) -> int:
    """Categories are shared by all stores, so create the one used by the tests only once."""
    existing = client.get("/api/v1/categories").json()
    if existing:
        return existing[0]["id"]
    created = client.post("/api/v1/categories", json={"name": "Молочка", "max_discount_percent": 40})
    assert created.status_code == 201, created.text
    return created.json()["id"]


def _product(client: TestClient, sku: str = "kef-1", price_minor: int = 45_000, headers: dict | None = None) -> dict:
    product = client.post(
        "/api/v1/products",
        json={"sku": sku, "name": "Кефир", "category_id": _category(client), "price_minor": price_minor},
        headers=headers,
    )
    assert product.status_code == 201, product.text
    return product.json()


def _batch(client: TestClient, product_id: int, quantity: int = 100, cost: int = 30_000, expires: str = "2026-12-03", headers: dict | None = None) -> dict:
    response = client.post(
        "/api/v1/batches",
        json={
            "product_id": product_id,
            "quantity_received": quantity,
            "unit_cost_minor": cost,
            "received_date": "2026-11-01",
            "expiration_date": expires,
        },
        headers=headers,
    )
    assert response.status_code == 201, response.text
    return response.json()


# --------------------------------------------------------------------------- startup on a clean database


def test_clean_database_gets_its_tables_and_the_default_store(client: TestClient, engine: Engine) -> None:
    tables = set(inspect(engine).get_table_names())
    assert {"stores", "categories", "products", "batches", "stock_movements"} <= tables

    stores = client.get("/api/v1/stores").json()
    assert [(store["name"], store["address"]) for store in stores] == [("Демо-магазин", "")]
    assert client.get("/api/v1/stores/current").json()["name"] == "Демо-магазин"


def test_money_columns_are_bigint(engine: Engine, client: TestClient) -> None:
    columns = {
        (table, column["name"]): str(column["type"])
        for table in ("products", "batches", "stock_movements")
        for column in inspect(engine).get_columns(table)
    }

    for key in [("products", "price_minor"), ("products", "market_price_minor"), ("batches", "unit_cost_minor"),
                ("stock_movements", "unit_price_minor"), ("stock_movements", "unit_cost_minor")]:
        assert columns[key] == "BIGINT", key


def test_starting_again_changes_nothing(engine: Engine) -> None:
    init_db(engine)
    init_db(engine)

    with engine.connect() as connection:
        assert connection.execute(text("SELECT count(*) FROM stores")).scalar_one() == 1


def test_instances_starting_together_create_one_default_store(engine: Engine) -> None:
    errors: list[BaseException] = []

    def start() -> None:
        try:
            init_db(create_db_engine(POSTGRES_URL))
        except BaseException as error:  # noqa: BLE001
            errors.append(error)

    threads = [threading.Thread(target=start) for _ in range(6)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert errors == []
    with engine.connect() as connection:
        assert connection.execute(text("SELECT count(*) FROM stores")).scalar_one() == 1


def test_a_store_that_already_exists_is_kept(engine: Engine) -> None:
    init_db(engine)
    with engine.begin() as connection:
        connection.execute(text("UPDATE stores SET name = 'Мой магазин', name_key = 'мой магазин'"))

    init_db(engine)

    with engine.connect() as connection:
        assert connection.execute(text("SELECT name FROM stores")).scalars().all() == ["Мой магазин"]


def test_health_reports_a_working_database(client: TestClient) -> None:
    assert client.get("/api/v1/health").json() == {"status": "ok", "database": "ok", "foreign_keys": True, "backend": "postgresql"}


# --------------------------------------------------------------------------- the business flow


def test_sale_fefo_and_write_off_work_on_postgres(client: TestClient) -> None:
    product = _product(client)
    soon = _batch(client, product["id"], quantity=10, expires="2026-12-02")
    later = _batch(client, product["id"], quantity=10, expires="2026-12-20")

    sale = client.post("/api/v1/movements/sales", json={"product_id": product["id"], "quantity": 15})
    assert sale.status_code == 201, sale.text
    assert [(m["batch_id"], m["quantity"]) for m in sale.json()["movements"]] == [(soon["id"], 10), (later["id"], 5)]  # FEFO

    too_many = client.post("/api/v1/movements/sales", json={"product_id": product["id"], "quantity": 6})
    assert too_many.status_code == 409 and too_many.json()["error"] == "insufficient_stock"

    written_off = client.post(
        "/api/v1/movements/write-offs", json={"batch_id": later["id"], "quantity": 2, "reason": "damaged"}
    )
    assert written_off.status_code == 201, written_off.text
    assert client.get(f"/api/v1/batches/{later['id']}").json()["quantity_on_hand"] == 3


def test_amounts_beyond_32_bits_are_stored_and_summed(client: TestClient) -> None:
    product = _product(client, price_minor=HUGE_PRICE_MINOR)
    _batch(client, product["id"], quantity=1000, cost=HUGE_PRICE_MINOR - 1, expires="2026-12-30")

    sale = client.post("/api/v1/movements/sales", json={"product_id": product["id"], "quantity": 900})

    assert sale.status_code == 201, sale.text
    assert sale.json()["revenue_minor"] == 900 * HUGE_PRICE_MINOR
    page = client.get("/")  # dashboard: sums of quantity * price come back as exact integers
    assert page.status_code == 200 and "Traceback" not in page.text
    assert client.get(f"/api/v1/products/{product['id']}").json()["price_minor"] == HUGE_PRICE_MINOR


def test_every_page_renders(client: TestClient) -> None:
    product = _product(client)
    _batch(client, product["id"], expires="2026-11-30")  # expired: the red zone
    _batch(client, product["id"], expires="2026-12-02")
    client.post("/api/v1/movements/sales", json={"product_id": product["id"], "quantity": 3})

    for path in ["/", "/products", f"/products/{product['id']}", "/products?q=кефир", "/batches", "/batches/new",
                 "/movements", "/stores", "/products/lookup?code=kef-1", f"/api/v1/products/{product['id']}/pricing"]:
        response = client.get(path, follow_redirects=True)
        assert response.status_code == 200, path

    expired = client.post("/api/v1/movements/write-offs/expired")
    assert expired.status_code == 200, expired.text


def test_search_and_unique_sku_per_store(client: TestClient) -> None:
    _product(client, sku="dup-1")
    duplicate = client.post(
        "/api/v1/products", json={"sku": "DUP-1", "name": "Другой", "category_id": _category(client), "price_minor": 100}
    )

    assert duplicate.status_code == 409
    assert [p["sku"] for p in client.get("/api/v1/products", params={"q": "ЕФИР"}).json()] in ([], ["DUP-1"])


# --------------------------------------------------------------------------- stores never mix


def test_stores_are_isolated(client: TestClient) -> None:
    second = client.post("/api/v1/stores", json={"name": "Магазин 2", "address": "ул. Тест, 2"}).json()
    other = {"X-Store-Id": str(second["id"])}

    first_product = _product(client, sku="same-sku")
    second_product = _product(client, sku="same-sku", headers=other)  # the same SKU in another store is fine
    _batch(client, first_product["id"])
    _batch(client, second_product["id"], quantity=7, headers=other)

    assert [p["id"] for p in client.get("/api/v1/products").json()] == [first_product["id"]]
    assert [p["id"] for p in client.get("/api/v1/products", headers=other).json()] == [second_product["id"]]
    assert client.get(f"/api/v1/products/{second_product['id']}").status_code == 404
    assert client.get(f"/api/v1/products/{first_product['id']}", headers=other).status_code == 404
    assert len(client.get("/api/v1/batches", headers=other).json()) == 1
    cross = client.post("/api/v1/movements/sales", json={"product_id": first_product["id"], "quantity": 1}, headers=other)
    assert cross.status_code == 404


def test_the_database_itself_refuses_to_mix_stores(client: TestClient, engine: Engine) -> None:
    second = client.post("/api/v1/stores", json={"name": "Магазин 2"}).json()
    product = _product(client)

    with pytest.raises(IntegrityError), engine.begin() as connection:
        connection.execute(
            text(
                "INSERT INTO batches (product_id, quantity_received, quantity_on_hand, unit_cost_minor, "
                "received_date, expiration_date, created_at, store_id) "
                "VALUES (:product, 1, 1, 100, '2026-12-01', '2026-12-10', now(), :store)"
            ),
            {"product": product["id"], "store": second["id"]},  # the product belongs to store 1
        )


# --------------------------------------------------------------------------- demo seed


def test_demo_seed_loads_on_postgres(engine: Engine) -> None:
    assert seed.main(["--database-url", POSTGRES_URL, "--today", TODAY.isoformat()]) == 0

    with engine.connect() as connection:
        assert connection.execute(text("SELECT count(*) FROM products")).scalar_one() == 35
        assert connection.execute(text("SELECT count(*) FROM stock_movements")).scalar_one() > 100

    assert seed.main(["--database-url", POSTGRES_URL, "--today", TODAY.isoformat(), "--reset-all", "--yes"]) == 0


# --------------------------------------------------------------------------- store sign-in on PostgreSQL
# A Neon database created by the previous deploy has no login columns: the next start adds them; every
# later start (Render restarts, rolling deploys with two instances) must be a no-op.


def _previous_deploy(engine: Engine) -> None:
    init_db(engine)
    with engine.begin() as connection:
        connection.execute(
            text("INSERT INTO stores (name, address, name_key, address_key, created_at) "
                 "VALUES ('Магнум', '', 'магнум', '', now())")
        )
    strip_store_login(engine)


def _login_index(engine: Engine) -> dict | None:
    return next((i for i in inspect(engine).get_indexes("stores") if i["name"] == "uq_stores_login_key"), None)


def test_previous_deploy_database_gets_the_sign_in_columns(engine: Engine) -> None:
    _previous_deploy(engine)
    statements = ddl_statements(engine)

    init_db(engine)

    columns = {c["name"]: str(c["type"]) for c in inspect(engine).get_columns("stores")}
    assert columns["login"] == "VARCHAR(64)" and columns["password_hash"] == "VARCHAR(255)"
    assert all("ADD COLUMN IF NOT EXISTS" in s for s in statements if s.startswith("ALTER"))
    assert any(s.startswith("CREATE UNIQUE INDEX IF NOT EXISTS uq_stores_login_key") for s in statements)
    index = _login_index(engine)
    assert index is not None and index["unique"] and index["column_names"] == ["login_key"]
    with engine.connect() as connection:
        rows = connection.execute(text("SELECT name, login, password_hash FROM stores ORDER BY id")).all()
    assert rows == [("Демо-магазин", None, None), ("Магнум", None, None)]


def test_restarts_after_the_upgrade_run_no_schema_statements(engine: Engine) -> None:
    _previous_deploy(engine)
    init_db(engine)
    statements = ddl_statements(engine)

    init_db(engine)
    init_db(engine)

    assert statements == []


def test_instances_starting_together_upgrade_the_old_database_once(engine: Engine) -> None:
    _previous_deploy(engine)
    errors: list[BaseException] = []

    def start() -> None:
        try:
            other = create_db_engine(POSTGRES_URL)
            init_db(other)
            other.dispose()
        except BaseException as error:  # noqa: BLE001
            errors.append(error)

    threads = [threading.Thread(target=start) for _ in range(6)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert errors == []
    assert [c["name"] for c in inspect(engine).get_columns("stores")][-3:] == list(LOGIN_COLUMNS)
    assert _login_index(engine) is not None


def test_the_statements_themselves_are_idempotent_on_postgres(engine: Engine) -> None:
    """Even without the advisory lock and the checks, running the DDL twice cannot fail."""
    init_db(engine)
    with engine.begin() as connection:
        for _ in range(2):
            connection.execute(text("ALTER TABLE stores ADD COLUMN IF NOT EXISTS login VARCHAR(64)"))
            connection.execute(text("CREATE UNIQUE INDEX IF NOT EXISTS uq_stores_login_key ON stores (login_key)"))


def test_login_index_is_unique_and_case_folded_on_postgres(engine: Engine) -> None:
    _previous_deploy(engine)
    init_db(engine)
    with engine.begin() as connection:
        connection.execute(text("UPDATE stores SET login = 'Abay', login_key = 'abay' WHERE name = 'Магнум'"))

    with pytest.raises(IntegrityError), engine.begin() as connection:
        connection.execute(text("UPDATE stores SET login = 'ABAY', login_key = 'abay' WHERE name = 'Демо-магазин'"))


def test_store_sign_in_works_on_postgres(engine: Engine) -> None:
    import base64

    _previous_deploy(engine)
    application = create_app(Settings(database_url=POSTGRES_URL, password="owner-password"))
    owner = {"Authorization": "Basic " + base64.b64encode(b"x:owner-password").decode()}
    with TestClient(application, follow_redirects=False) as client:
        stores = client.get("/api/v1/stores", headers=owner).json()
        magnum = next(store["id"] for store in stores if store["name"] == "Магнум")
        assert client.put(
            f"/api/v1/stores/{magnum}/credentials", json={"login": "magnum", "password": "12345678"}, headers=owner
        ).status_code == 200
        duplicate = client.put("/api/v1/stores/1/credentials", json={"login": "MAGNUM", "password": "12345678"}, headers=owner)
        assert duplicate.status_code == 409

        assert client.post("/login", data={"login": "Magnum", "password": "12345678"}).status_code == 303
        assert [store["name"] for store in client.get("/api/v1/stores").json()] == ["Магнум"]
        assert client.get("/api/v1/products", headers={"X-Store-Id": "1"}).status_code == 403
        assert "Демо-магазин" not in client.get("/").text
        assert client.post("/logout").status_code == 303
        assert client.get("/api/v1/products").status_code == 401


# --------------------------------------------------------------------------- NUL and other control characters
# PostgreSQL refuses text containing NUL (SQLite accepts it), so these once answered 500 on Neon only.

NUL = "\x00"


@pytest.mark.parametrize(
    ("method", "path", "kwargs", "expected"),
    [
        ("GET", "/products", {"params": {"q": NUL}}, 200),
        ("GET", "/products/lookup", {"params": {"code": NUL}, "follow_redirects": False}, 303),
        ("GET", "/api/v1/products", {"params": {"q": NUL}}, 200),
        ("GET", "/api/v1/products", {"params": {"barcode": NUL}}, 200),
        ("GET", "/api/v1/categories", {"params": {"q": NUL}}, 200),
        ("POST", "/products/new", {"data": {"sku": NUL, "name": "x", "category_id": "1", "price": "100"}}, 422),
        ("POST", "/stores", {"data": {"name": NUL}}, 422),
        ("POST", "/api/v1/stores", {"json": {"name": NUL}}, 422),
        ("POST", "/api/v1/categories", {"json": {"name": NUL, "max_discount_percent": 5}}, 422),
        ("POST", "/batches/new", {"data": {"product_id": "1", "batch_code": NUL, "expiration_date": "2026-12-10",
                                           "quantity_received": "5", "unit_cost": "100"}}, 422),
        ("POST", "/login", {"data": {"login": NUL, "password": "x"}, "follow_redirects": False}, 303),  # no site password: just goes home
    ],
)
def test_control_characters_never_reach_postgres(client: TestClient, method: str, path: str, kwargs: dict, expected: int) -> None:
    _product(client)

    response = client.request(method, path, **kwargs)

    assert response.status_code == expected, response.text[:300]


def test_store_sign_in_with_a_nul_login_is_just_a_wrong_login(engine: Engine) -> None:
    import base64

    application = create_app(Settings(database_url=POSTGRES_URL, password="owner-password"))
    with TestClient(application, follow_redirects=False) as client:
        page = client.post("/login", data={"login": f"shop{NUL}", "password": "x"})
        api = client.get("/api/v1/products", headers={
            "Authorization": "Basic " + base64.b64encode(f"shop{NUL}:x".encode()).decode()})

    assert page.status_code == 401 and "Неверный логин или пароль." in page.text
    assert api.status_code == 401


def test_error_pages_never_leave_a_connection_open_on_postgres(engine: Engine) -> None:
    """A closed Session reused by an error page used to open a transaction nobody closed (pool exhausted)."""
    from tests.test_robustness import LEAK_PROBES

    application = create_app(Settings(database_url=POSTGRES_URL))
    with TestClient(application, raise_server_exceptions=False) as client:
        _product(client)
        for method, path, kwargs in LEAK_PROBES * 3:
            response = client.request(method, path, **kwargs)
            assert response.status_code < 500, path
            assert application.state.engine.pool.checkedout() == 0, (method, path, response.status_code)
    with engine.connect() as connection:
        idle = connection.execute(
            text("SELECT count(*) FROM pg_stat_activity WHERE datname = current_database() AND state = 'idle in transaction'")
        ).scalar_one()
    assert idle == 0


def test_seed_cli_explains_a_wrong_password(capsys: pytest.CaptureFixture[str]) -> None:
    from sqlalchemy import make_url

    from app import seed

    wrong = make_url(POSTGRES_URL).set(password="definitely-not-the-password").render_as_string(hide_password=False)

    assert seed.main(["--database-url", wrong, "--list-stores"]) == 2

    out = capsys.readouterr().out
    assert "definitely-not-the-password" not in out  # the URL is shown with ***
    assert "Error: cannot connect to the database" in out
