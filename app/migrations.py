"""Schema upgrades for databases created by earlier versions (the MVP has no migration tool).

`upgrade_schema` brings a single-store database to the multi-store layout:

- products / batches / stock_movements get a `store_id` column and composite foreign keys, so a
  batch or movement can only point at a product of its own store;
- SKU and barcode become unique inside a store instead of across the whole database;
- a default store «Демо-магазин» is created and every existing row is attached to it.

SQLite cannot change those constraints in place, so the three tables are rebuilt: old rows are
copied aside, the tables are recreated from the current models, and the rows are copied back with
their ids unchanged. All of it runs in ONE transaction with foreign keys switched off (the
recommended SQLite procedure) and is checked with `PRAGMA foreign_key_check` before it commits;
any failure rolls everything back and leaves the database as it was.

Databases that already have the multi-store layout, and brand-new ones, are left alone.

`add_store_login_columns` adds the store sign-in columns (`login`, `login_key`, `password_hash`) and the
unique index on `login_key` to a `stores` table created before them. It runs on SQLite and PostgreSQL at
every start and is idempotent: missing pieces are added, existing ones are left untouched.
"""

from datetime import UTC, datetime
from sqlite3 import Cursor

from sqlalchemy import Engine, Table, exists, inspect, literal, select, text
from sqlalchemy.engine import Dialect
from sqlalchemy.schema import CreateIndex, CreateTable

from app.models.stores import DEFAULT_STORE_ADDRESS, DEFAULT_STORE_NAME

# Store sign-in columns, in table order. All nullable, so adding them never touches existing rows.
STORE_LOGIN_COLUMNS = ("login", "login_key", "password_hash")
STORE_LOGIN_INDEX = "uq_stores_login_key"

# Parents first. Dropping goes in reverse, so no table is dropped while another still points at it.
STORE_OWNED_TABLES = ("products", "batches", "stock_movements")


class MigrationError(RuntimeError):
    """The upgrade could not be completed; the database was left unchanged."""


def _timestamp() -> str:
    """Current UTC time in the text format SQLAlchemy's SQLite DateTime reads back."""
    return datetime.now(UTC).strftime("%Y-%m-%d %H:%M:%S.%f")


def _default_store_values() -> dict[str, str]:
    return {
        "name": DEFAULT_STORE_NAME,
        "address": DEFAULT_STORE_ADDRESS,
        "name_key": DEFAULT_STORE_NAME.casefold(),
        "address_key": DEFAULT_STORE_ADDRESS.casefold(),
        "created_at": _timestamp(),
    }


def ensure_default_store(engine: Engine) -> None:
    """Create the default store when the stores table is empty (one statement, works on SQLite and PostgreSQL)."""
    from app.database import UTCDateTime  # imported late: app.database imports this module lazily
    from app.models.stores import Store

    stores = Store.__table__
    values = (
        literal(DEFAULT_STORE_NAME),
        literal(DEFAULT_STORE_ADDRESS),
        literal(DEFAULT_STORE_NAME.casefold()),
        literal(DEFAULT_STORE_ADDRESS.casefold()),
        literal(datetime.now(UTC), type_=UTCDateTime()),
    )
    with engine.begin() as connection:
        connection.execute(
            stores.insert().from_select(
                ["name", "address", "name_key", "address_key", "created_at"],
                select(*values).where(~exists().where(stores.c.id.is_not(None))),
            )
        )


def upgrade_schema(engine: Engine) -> None:
    """Rebuild a single-store database into the multi-store layout. A no-op when not needed."""
    if engine.dialect.name != "sqlite":
        return  # PostgreSQL databases are created by the multi-store version; there is no older layout
    inspector = inspect(engine)
    existing = set(inspector.get_table_names())
    if "products" not in existing:
        return  # brand-new database: create_all builds the final schema
    if "store_id" in {column["name"] for column in inspector.get_columns("products")}:
        return  # already multi-store
    _rebuild_with_stores(engine, [name for name in STORE_OWNED_TABLES if name in existing])


def add_store_login_columns(engine: Engine) -> None:
    """Give a `stores` table from an earlier version the sign-in columns and the unique login index.

    Safe to run at every start, also by several instances at once:
    - only what is missing is added (checked first, so a normal restart issues no DDL and takes no lock);
    - the statements themselves are idempotent too: PostgreSQL uses `ADD COLUMN IF NOT EXISTS`, both
      dialects use `CREATE UNIQUE INDEX IF NOT EXISTS`; on PostgreSQL `init_db` also holds an advisory
      lock around schema setup;
    - everything runs in one transaction (PostgreSQL and SQLite both have transactional DDL), so a failure
      leaves the table as it was.
    The new columns are NULL for every existing store: nobody can sign in as a store until the owner sets
    a login and password.
    """
    from app.models.stores import Store

    table = Store.__table__
    preparer = engine.dialect.identifier_preparer
    with engine.begin() as connection:
        inspector = inspect(connection)
        if not inspector.has_table(table.name):
            return  # create_all builds it complete
        present = {column["name"] for column in inspector.get_columns(table.name)}
        for name in STORE_LOGIN_COLUMNS:
            if name in present:
                continue
            column_type = table.c[name].type.compile(dialect=engine.dialect)
            if_not_exists = "IF NOT EXISTS " if engine.dialect.name == "postgresql" else ""
            connection.execute(
                text(
                    f"ALTER TABLE {preparer.quote(table.name)} "
                    f"ADD COLUMN {if_not_exists}{preparer.quote(name)} {column_type}"
                )
            )
        if STORE_LOGIN_INDEX not in {index["name"] for index in inspect(connection).get_indexes(table.name)}:
            index = next(index for index in table.indexes if index.name == STORE_LOGIN_INDEX)
            connection.execute(CreateIndex(index, if_not_exists=True))


def _statements(table: Table, dialect: Dialect, *, if_not_exists: bool = False) -> list[str]:
    """CREATE TABLE plus CREATE INDEX statements for a model table, as SQLite will run them."""
    statements = [str(CreateTable(table, if_not_exists=if_not_exists).compile(dialect=dialect))]
    for index in sorted(table.indexes, key=lambda item: item.name or ""):
        statements.append(str(CreateIndex(index, if_not_exists=if_not_exists).compile(dialect=dialect)))
    return statements


def _rebuild_with_stores(engine: Engine, present: list[str]) -> None:
    from app.database import Base  # imported late: app.database imports this module lazily

    import app.models  # noqa: F401  (register every table on Base.metadata)

    tables = Base.metadata.tables
    raw = engine.raw_connection()
    connection = raw.driver_connection
    previous_isolation_level = connection.isolation_level
    # Autocommit mode: BEGIN / COMMIT below are issued by hand, so PRAGMA foreign_keys (a no-op
    # inside a transaction) really takes effect and everything else is one atomic unit.
    connection.isolation_level = None
    cursor = connection.cursor()
    try:
        cursor.execute("PRAGMA foreign_keys=OFF")
        cursor.execute("BEGIN IMMEDIATE")
        try:
            _copy_tables_into_new_layout(cursor, engine.dialect, tables, present)
            cursor.execute("PRAGMA foreign_key_check")
            broken = cursor.fetchall()
            if broken:
                raise MigrationError(f"foreign key check failed after the upgrade: {broken[:5]}")
            cursor.execute("COMMIT")
        except BaseException:
            cursor.execute("ROLLBACK")
            raise
    finally:
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.close()
        connection.isolation_level = previous_isolation_level
        raw.close()


def _copy_tables_into_new_layout(
    cursor: Cursor, dialect: Dialect, tables: dict[str, Table], present: list[str]
) -> None:
    # 1. The default store everything existing is attached to.
    for statement in _statements(tables["stores"], dialect, if_not_exists=True):
        cursor.execute(statement)
    cursor.execute("SELECT MIN(id) FROM stores")
    store_id = cursor.fetchone()[0]
    if store_id is None:
        cursor.execute(
            "INSERT INTO stores (name, address, name_key, address_key, created_at) "
            "VALUES (:name, :address, :name_key, :address_key, :created_at)",
            _default_store_values(),
        )
        store_id = cursor.lastrowid

    # 2. Keep the old rows aside, then drop the old tables (children first).
    old_columns: dict[str, list[str]] = {}
    for name in present:
        cursor.execute(f'PRAGMA table_info("{name}")')
        old_columns[name] = [row[1] for row in cursor.fetchall()]
        cursor.execute(f'CREATE TABLE "_old_{name}" AS SELECT * FROM "{name}"')
    for name in reversed(STORE_OWNED_TABLES):
        if name in present:
            cursor.execute(f'DROP TABLE "{name}"')

    # 3. Recreate all three tables from the current models, then put the rows back.
    for name in STORE_OWNED_TABLES:
        for statement in _statements(tables[name], dialect):
            cursor.execute(statement)
    for name in present:
        shared = [
            column.name
            for column in tables[name].columns
            if column.name != "store_id" and column.name in old_columns[name]
        ]
        columns = ", ".join(f'"{column}"' for column in shared)
        cursor.execute(
            f'INSERT INTO "{name}" ({columns}, "store_id") SELECT {columns}, ? FROM "_old_{name}"',
            (store_id,),
        )
        cursor.execute(f'DROP TABLE "_old_{name}"')
