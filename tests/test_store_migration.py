"""Upgrading a single-store database (every earlier Stockly version) to the multi-store layout."""

import sqlite3
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import inspect, text
from sqlalchemy.exc import IntegrityError

from app.config import Settings
from app.database import create_db_engine, create_session_factory, init_db
from app.dependencies import get_today
from app.main import create_app
from app.migrations import MigrationError
from app.models import Batch, Product, StockMovement
from app.services import movements as movement_service
from app.services import stores as stores_service
from tests.conftest import TEST_TODAY

# The exact tables earlier versions created (copied from a real demo database).
LEGACY_SCHEMA = """
CREATE TABLE categories (
    id INTEGER NOT NULL, name VARCHAR(100) NOT NULL, name_key VARCHAR(300) NOT NULL,
    max_discount_percent INTEGER NOT NULL,
    CONSTRAINT pk_categories PRIMARY KEY (id),
    CONSTRAINT ck_categories_max_discount_percent_range CHECK (max_discount_percent BETWEEN 0 AND 90),
    CONSTRAINT uq_categories_name_key UNIQUE (name_key));
CREATE TABLE products (
    id INTEGER NOT NULL, sku VARCHAR(64) NOT NULL, name VARCHAR(200) NOT NULL, name_key VARCHAR(600) NOT NULL,
    category_id INTEGER NOT NULL, barcode VARCHAR(14), price_minor INTEGER NOT NULL, market_price_minor INTEGER,
    is_active BOOLEAN NOT NULL,
    CONSTRAINT pk_products PRIMARY KEY (id),
    CONSTRAINT ck_products_price_minor_positive CHECK (price_minor > 0),
    CONSTRAINT ck_products_market_price_minor_positive CHECK (market_price_minor IS NULL OR market_price_minor > 0),
    CONSTRAINT uq_products_sku UNIQUE (sku),
    CONSTRAINT fk_products_category_id_categories FOREIGN KEY(category_id) REFERENCES categories (id) ON DELETE RESTRICT,
    CONSTRAINT uq_products_barcode UNIQUE (barcode));
CREATE INDEX ix_products_category_id ON products (category_id);
CREATE TABLE batches (
    id INTEGER NOT NULL, product_id INTEGER NOT NULL, batch_code VARCHAR(64), received_date DATE NOT NULL,
    expiration_date DATE NOT NULL, quantity_received INTEGER NOT NULL, quantity_on_hand INTEGER NOT NULL,
    unit_cost_minor INTEGER NOT NULL, created_at DATETIME NOT NULL,
    CONSTRAINT pk_batches PRIMARY KEY (id),
    CONSTRAINT ck_batches_quantity_received_positive CHECK (quantity_received > 0),
    CONSTRAINT ck_batches_quantity_on_hand_range CHECK (quantity_on_hand >= 0 AND quantity_on_hand <= quantity_received),
    CONSTRAINT ck_batches_unit_cost_minor_positive CHECK (unit_cost_minor > 0),
    CONSTRAINT ck_batches_expiration_not_before_received CHECK (expiration_date >= received_date),
    CONSTRAINT fk_batches_product_id_products FOREIGN KEY(product_id) REFERENCES products (id) ON DELETE RESTRICT);
CREATE INDEX ix_batches_expiration_date ON batches (expiration_date);
CREATE INDEX ix_batches_product_id ON batches (product_id);
CREATE TABLE stock_movements (
    id INTEGER NOT NULL, product_id INTEGER NOT NULL, batch_id INTEGER NOT NULL, movement_type VARCHAR(16) NOT NULL,
    quantity INTEGER NOT NULL, unit_price_minor INTEGER, unit_cost_minor INTEGER NOT NULL, reason VARCHAR(64),
    business_date DATE NOT NULL, created_at DATETIME NOT NULL,
    CONSTRAINT pk_stock_movements PRIMARY KEY (id),
    CONSTRAINT ck_stock_movements_movement_type_valid CHECK (movement_type IN ('sale', 'write_off')),
    CONSTRAINT ck_stock_movements_quantity_positive CHECK (quantity > 0),
    CONSTRAINT ck_stock_movements_unit_cost_minor_positive CHECK (unit_cost_minor > 0),
    CONSTRAINT ck_stock_movements_unit_price_matches_type CHECK ((movement_type = 'sale' AND unit_price_minor IS NOT NULL AND unit_price_minor > 0) OR (movement_type = 'write_off' AND (unit_price_minor IS NULL OR unit_price_minor = 0))),
    CONSTRAINT fk_stock_movements_product_id_products FOREIGN KEY(product_id) REFERENCES products (id) ON DELETE RESTRICT,
    CONSTRAINT fk_stock_movements_batch_id_batches FOREIGN KEY(batch_id) REFERENCES batches (id) ON DELETE RESTRICT);
CREATE INDEX ix_stock_movements_batch_id ON stock_movements (batch_id);
CREATE INDEX ix_stock_movements_created_at ON stock_movements (created_at);
CREATE INDEX ix_stock_movements_movement_type ON stock_movements (movement_type);
CREATE INDEX ix_stock_movements_product_id ON stock_movements (product_id);
"""

LEGACY_DATA = """
INSERT INTO categories VALUES (1, 'Молочные', 'молочные', 50), (2, 'Хлеб', 'хлеб', 30);
INSERT INTO products VALUES
    (1, 'MILK-1', 'Молоко 1 л', 'молоко 1 л', 1, '4870012345674', 45000, 50000, 1),
    (2, 'BREAD-1', 'Хлеб белый', 'хлеб белый', 2, NULL, 15000, NULL, 1);
INSERT INTO batches VALUES
    (1, 1, 'L1', '2026-11-20', '2026-12-05', 20, 12, 30000, '2026-11-20 08:00:00.000000'),
    (2, 1, 'L2', '2026-11-25', '2026-12-20', 10, 10, 31000, '2026-11-25 08:00:00.000000'),
    (3, 2, NULL, '2026-11-30', '2026-12-02', 8, 8, 9000, '2026-11-30 08:00:00.000000');
INSERT INTO stock_movements VALUES
    (1, 1, 1, 'sale', 5, 45000, 30000, NULL, '2026-11-28', '2026-11-28 12:00:00.000000'),
    (2, 1, 1, 'sale', 2, 45000, 30000, NULL, '2026-11-29', '2026-11-29 12:00:00.000000'),
    (3, 1, 1, 'write_off', 1, NULL, 30000, 'damaged', '2026-11-30', '2026-11-30 12:00:00.000000');
"""


def _legacy_db(tmp_path: Path, data: str = LEGACY_DATA, foreign_keys: bool = True) -> str:
    path = tmp_path / "legacy.db"
    connection = sqlite3.connect(path)
    connection.execute(f"PRAGMA foreign_keys={'ON' if foreign_keys else 'OFF'}")
    connection.executescript(LEGACY_SCHEMA + data)
    connection.commit()
    connection.close()
    return f"sqlite:///{path.as_posix()}"


def _rows(url: str, table: str) -> list[tuple]:
    path = url.removeprefix("sqlite:///")
    connection = sqlite3.connect(path)
    try:
        columns = [row[1] for row in connection.execute(f"PRAGMA table_info({table})") if row[1] != "store_id"]
        return connection.execute(f"SELECT {', '.join(columns)} FROM {table} ORDER BY id").fetchall()
    finally:
        connection.close()


def test_an_existing_database_is_attached_to_the_default_store(tmp_path: Path) -> None:
    url = _legacy_db(tmp_path)
    before = {table: _rows(url, table) for table in ("categories", "products", "batches", "stock_movements")}
    engine = create_db_engine(url)

    init_db(engine)

    assert {table: _rows(url, table) for table in before} == before  # nothing lost, ids and values unchanged
    with engine.connect() as connection:
        assert connection.execute(text("SELECT id, name, address FROM stores")).all() == [(1, "Демо-магазин", "")]
        for table in ("products", "batches", "stock_movements"):
            count = connection.execute(text(f"SELECT COUNT(*) FROM {table} WHERE store_id = 1")).scalar_one()
            assert count == len(before[table]), table
        assert connection.execute(text("PRAGMA foreign_key_check")).all() == []
        assert connection.execute(text("PRAGMA integrity_check")).scalar_one() == "ok"
        assert connection.execute(text("PRAGMA foreign_keys")).scalar_one() == 1  # switched back on
        leftovers = connection.execute(text("SELECT name FROM sqlite_master WHERE name LIKE '%old%'")).all()
        assert leftovers == []
    engine.dispose()


def test_upgrading_twice_is_harmless(tmp_path: Path) -> None:
    url = _legacy_db(tmp_path)
    engine = create_db_engine(url)

    init_db(engine)
    snapshot = {table: _rows(url, table) for table in ("products", "batches", "stock_movements", "stores")}
    init_db(engine)
    init_db(engine)

    assert {table: _rows(url, table) for table in snapshot} == snapshot
    engine.dispose()


def test_the_upgraded_schema_equals_a_fresh_one(tmp_path: Path) -> None:
    migrated = create_db_engine(_legacy_db(tmp_path))
    fresh = create_db_engine("sqlite://")
    init_db(migrated)
    init_db(fresh)

    for table in ("stores", "products", "batches", "stock_movements"):
        for kind in ("get_columns", "get_foreign_keys", "get_unique_constraints", "get_indexes", "get_check_constraints"):
            def describe(engine, kind=kind, table=table):
                items = getattr(inspect(engine), kind)(table)
                return sorted(repr(sorted(item.items(), key=lambda pair: pair[0])) for item in items)

            assert describe(migrated) == describe(fresh), f"{table}: {kind}"
    migrated.dispose()
    fresh.dispose()


def test_the_upgraded_database_works_in_the_app(tmp_path: Path) -> None:
    url = _legacy_db(tmp_path)
    application = create_app(Settings(database_url=url))
    application.dependency_overrides[get_today] = lambda: TEST_TODAY

    with TestClient(application) as client:
        products = client.get("/api/v1/products").json()
        batches = client.get("/api/v1/batches").json()
        dashboard = client.get("/")
        stores = client.get("/api/v1/stores").json()
        sold = client.post("/api/v1/movements/sales", json={"product_id": 1, "quantity": 3})

    assert [p["sku"] for p in products] == ["MILK-1", "BREAD-1"]  # by name, as before the upgrade
    assert [(b["id"], b["quantity_on_hand"]) for b in batches] == [(3, 8), (1, 12), (2, 10)]  # FEFO order
    assert dashboard.status_code == 200 and "Демо-магазин" in dashboard.text
    assert [s["name"] for s in stores] == ["Демо-магазин"]
    assert sold.status_code == 201
    with sqlite3.connect(url.removeprefix("sqlite:///")) as connection:
        assert connection.execute("SELECT store_id FROM stock_movements WHERE id = 4").fetchone() == (1,)


def test_sku_and_barcode_become_unique_per_store_after_the_upgrade(tmp_path: Path) -> None:
    url = _legacy_db(tmp_path)
    engine = create_db_engine(url)
    init_db(engine)
    insert = (
        "INSERT INTO products (sku, name, name_key, category_id, barcode, price_minor, is_active, store_id) "
        "VALUES ('MILK-1', 'Молоко', 'молоко', 1, '4870012345674', 100, 1, :store)"
    )
    with engine.begin() as connection:
        connection.execute(text("INSERT INTO stores (name, address, name_key, address_key, created_at) "
                                "VALUES ('Б', '', 'б', '', '2026-12-01 00:00:00.000000')"))

    with engine.begin() as connection:
        connection.execute(text(insert), {"store": 2})  # same SKU and barcode, other store: fine
    with pytest.raises(IntegrityError):
        with engine.begin() as connection:
            connection.execute(text(insert), {"store": 2})  # twice in one store: refused
    engine.dispose()


def test_a_failed_upgrade_changes_nothing(tmp_path: Path) -> None:
    # A batch that points at a product that does not exist (foreign keys were off when it was written).
    broken = LEGACY_DATA + "INSERT INTO batches VALUES (9, 99, NULL, '2026-11-01', '2026-12-01', 1, 1, 100, '2026-11-01 00:00:00.000000');"
    url = _legacy_db(tmp_path, broken, foreign_keys=False)
    before = {table: _rows(url, table) for table in ("products", "batches", "stock_movements")}
    engine = create_db_engine(url)

    with pytest.raises(MigrationError, match="foreign key check failed"):
        init_db(engine)

    assert {table: _rows(url, table) for table in before} == before
    inspector = inspect(engine)
    assert "stores" not in inspector.get_table_names()  # the whole attempt was rolled back
    assert "store_id" not in {column["name"] for column in inspector.get_columns("products")}
    assert not [name for name in inspector.get_table_names() if name.startswith("_old")]
    with engine.connect() as connection:
        assert connection.execute(text("PRAGMA foreign_keys")).scalar_one() == 1
    engine.dispose()


def test_an_emptied_stores_table_gets_the_default_store_back() -> None:
    engine = create_db_engine("sqlite://")
    init_db(engine)
    with engine.begin() as connection:
        connection.execute(text("DELETE FROM stores"))

    init_db(engine)

    with engine.connect() as connection:
        assert connection.execute(text("SELECT name FROM stores")).all() == [("Демо-магазин",)]
    engine.dispose()


def test_existing_stores_are_never_replaced_by_the_default_one() -> None:
    engine = create_db_engine("sqlite://")
    init_db(engine)
    with engine.begin() as connection:
        connection.execute(text("UPDATE stores SET name = 'Мой магазин', name_key = 'мой магазин'"))

    init_db(engine)

    with engine.connect() as connection:
        assert connection.execute(text("SELECT name FROM stores")).all() == [("Мой магазин",)]
    engine.dispose()


def test_migrated_data_is_visible_only_through_its_store(tmp_path: Path) -> None:
    url = _legacy_db(tmp_path)
    engine = create_db_engine(url)
    init_db(engine)
    with create_session_factory(engine)() as session:
        stores_service.use_default_store(session)
        old_products = session.query(Product).count()
        movement_service.record_sale(session, 1, 1, today=TEST_TODAY)
        assert (session.query(Product).count(), session.query(Batch).count(), session.query(StockMovement).count()) == (
            old_products, 3, 4,
        )
    engine.dispose()


# --------------------------------------------------------------------------- store sign-in columns
# Databases made by the multi-store version (before store sign-in) have no login / login_key /
# password_hash columns and no unique login index. Every start must add what is missing, and only that.

LOGIN_COLUMNS = ("login", "login_key", "password_hash")


def strip_store_login(engine) -> None:  # noqa: ANN001
    """Turn a current database back into the multi-store layout from before store sign-in."""
    with engine.begin() as connection:
        connection.execute(text("DROP INDEX IF EXISTS uq_stores_login_key"))
        for column in reversed(LOGIN_COLUMNS):
            connection.execute(text(f"ALTER TABLE stores DROP COLUMN {column}"))


def ddl_statements(engine):  # noqa: ANN001, ANN201
    """Collects every ALTER / CREATE / DROP the engine runs (to prove a restart runs none)."""
    from sqlalchemy import event

    seen: list[str] = []

    def record(_conn, _cursor, statement, *_args) -> None:  # noqa: ANN001
        if statement.lstrip().upper().startswith(("ALTER", "CREATE", "DROP")):
            seen.append(statement)

    event.listen(engine, "before_cursor_execute", record)
    return seen


def _multi_store_db_without_login(tmp_path: Path) -> str:
    url = f"sqlite:///{(tmp_path / 'multi.db').as_posix()}"
    engine = create_db_engine(url)
    init_db(engine)
    with engine.begin() as connection:
        connection.execute(
            text("INSERT INTO stores (name, address, name_key, address_key, created_at) "
                 "VALUES ('Магнум', 'ул. Абая, 1', 'магнум', 'ул. абая, 1', '2026-12-01 08:00:00.000000')")
        )
    strip_store_login(engine)
    engine.dispose()
    return url


def _store_columns(engine) -> list[str]:  # noqa: ANN001
    return [column["name"] for column in inspect(engine).get_columns("stores")]


def test_old_multi_store_database_gets_the_sign_in_columns(tmp_path: Path) -> None:
    url = _multi_store_db_without_login(tmp_path)
    engine = create_db_engine(url)
    assert not set(LOGIN_COLUMNS) & set(_store_columns(engine))
    stores_before = _rows(url, "stores")

    init_db(engine)

    assert _store_columns(engine)[-3:] == list(LOGIN_COLUMNS)
    index = next(i for i in inspect(engine).get_indexes("stores") if i["name"] == "uq_stores_login_key")
    assert index["unique"] and index["column_names"] == ["login_key"]
    assert [row[:6] for row in _rows(url, "stores")] == [row[:6] for row in stores_before]
    with engine.connect() as connection:
        assert connection.execute(text("SELECT login, login_key, password_hash FROM stores")).all() == [(None,) * 3] * 2
    engine.dispose()


def test_a_restart_after_the_upgrade_runs_no_schema_statements(tmp_path: Path) -> None:
    engine = create_db_engine(_multi_store_db_without_login(tmp_path))
    statements = ddl_statements(engine)
    init_db(engine)
    assert sum("ALTER TABLE" in s for s in statements) == 3
    assert any("CREATE UNIQUE INDEX IF NOT EXISTS uq_stores_login_key" in s for s in statements)
    statements.clear()

    init_db(engine)
    init_db(engine)

    assert statements == []
    engine.dispose()


def test_a_half_finished_upgrade_is_completed(tmp_path: Path) -> None:
    url = _multi_store_db_without_login(tmp_path)
    engine = create_db_engine(url)
    with engine.begin() as connection:  # e.g. someone added one column by hand
        connection.execute(text("ALTER TABLE stores ADD COLUMN login VARCHAR(64)"))

    init_db(engine)

    assert _store_columns(engine)[-3:] == list(LOGIN_COLUMNS)
    assert "uq_stores_login_key" in {index["name"] for index in inspect(engine).get_indexes("stores")}
    engine.dispose()


def test_the_index_is_created_even_when_the_columns_already_exist(tmp_path: Path) -> None:
    engine = create_db_engine(_multi_store_db_without_login(tmp_path))
    init_db(engine)
    with engine.begin() as connection:
        connection.execute(text("DROP INDEX uq_stores_login_key"))

    init_db(engine)

    assert "uq_stores_login_key" in {index["name"] for index in inspect(engine).get_indexes("stores")}
    engine.dispose()


def test_the_sign_in_upgrade_gives_the_same_schema_as_a_fresh_database(tmp_path: Path) -> None:
    upgraded = create_db_engine(_multi_store_db_without_login(tmp_path))
    fresh = create_db_engine("sqlite://")
    init_db(upgraded)
    init_db(fresh)

    for kind in ("get_columns", "get_unique_constraints", "get_indexes", "get_check_constraints"):
        def describe(engine, kind=kind):  # noqa: ANN001, ANN202
            items = getattr(inspect(engine), kind)("stores")
            return sorted(repr(sorted(item.items(), key=lambda pair: pair[0])) for item in items)

        assert describe(upgraded) == describe(fresh), kind
    upgraded.dispose()
    fresh.dispose()


def test_the_upgraded_login_index_is_unique_but_allows_many_stores_without_login(tmp_path: Path) -> None:
    engine = create_db_engine(_multi_store_db_without_login(tmp_path))
    init_db(engine)
    with engine.begin() as connection:
        connection.execute(text("UPDATE stores SET login = 'Abay', login_key = 'abay' WHERE id = 1"))

    with pytest.raises(IntegrityError), engine.begin() as connection:
        connection.execute(text("UPDATE stores SET login = 'ABAY', login_key = 'abay' WHERE id = 2"))
    with engine.begin() as connection:
        connection.execute(text("INSERT INTO stores (name, address, name_key, address_key, created_at) "
                                "VALUES ('Третий', '', 'третий', '', '2026-12-01 08:00:00.000000')"))
        assert connection.execute(text("SELECT count(*) FROM stores WHERE login_key IS NULL")).scalar_one() == 2
    engine.dispose()


def test_a_store_can_sign_in_on_an_upgraded_database(tmp_path: Path) -> None:
    import base64

    url = _multi_store_db_without_login(tmp_path)
    application = create_app(Settings(database_url=url, password="owner-password"))
    owner = {"Authorization": "Basic " + base64.b64encode(b"x:owner-password").decode()}
    with TestClient(application, follow_redirects=False) as client:
        assert client.put(
            "/api/v1/stores/2/credentials", json={"login": "magnum", "password": "12345678"}, headers=owner
        ).status_code == 200
        assert client.post("/login", data={"login": "magnum", "password": "12345678"}).status_code == 303
        assert [store["name"] for store in client.get("/api/v1/stores").json()] == ["Магнум"]
