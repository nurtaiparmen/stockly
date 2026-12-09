"""Database engine, session factory and declarative base."""

from datetime import UTC, datetime

from sqlalchemy import DateTime, Engine, MetaData, create_engine, event, inspect, text
from sqlalchemy.engine import Dialect
from sqlalchemy.orm import DeclarativeBase, Session, sessionmaker
from sqlalchemy.pool import StaticPool
from sqlalchemy.types import TypeDecorator

# Deterministic constraint names make schema errors readable and stable.
NAMING_CONVENTION = {
    "ix": "ix_%(column_0_label)s",
    "uq": "uq_%(table_name)s_%(column_0_name)s",
    "ck": "ck_%(table_name)s_%(constraint_name)s",
    "fk": "fk_%(table_name)s_%(column_0_name)s_%(referred_table_name)s",
    "pk": "pk_%(table_name)s",
}


class Base(DeclarativeBase):
    metadata = MetaData(naming_convention=NAMING_CONVENTION)


class UTCDateTime(TypeDecorator[datetime]):
    """Timezone-aware UTC datetimes. SQLite drops tzinfo, so it is restored on read."""

    impl = DateTime
    cache_ok = True

    def process_bind_param(self, value: datetime | None, dialect: Dialect) -> datetime | None:
        if value is None:
            return None
        if value.tzinfo is None:
            raise ValueError("datetime must be timezone-aware")
        return value.astimezone(UTC).replace(tzinfo=None)

    def process_result_value(self, value: datetime | None, dialect: Dialect) -> datetime | None:
        return None if value is None else value.replace(tzinfo=UTC)


def _enable_sqlite_foreign_keys(dbapi_connection, _connection_record) -> None:
    """SQLite ignores foreign keys unless enabled on every new connection."""
    cursor = dbapi_connection.cursor()
    try:
        cursor.execute("PRAGMA foreign_keys=ON")
    finally:
        cursor.close()


def create_db_engine(database_url: str) -> Engine:
    if not database_url.startswith("sqlite"):
        raise ValueError("The MVP supports SQLite only.")

    kwargs: dict = {"connect_args": {"check_same_thread": False}}
    if database_url in ("sqlite://", "sqlite:///:memory:"):
        # One shared connection, so an in-memory database survives across sessions (tests).
        kwargs["poolclass"] = StaticPool

    engine = create_engine(database_url, **kwargs)
    event.listen(engine, "connect", _enable_sqlite_foreign_keys)
    return engine


def create_session_factory(engine: Engine) -> sessionmaker[Session]:
    return sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)


def init_db(engine: Engine) -> None:
    # Import models so every table is registered on Base.metadata.
    import app.models  # noqa: F401

    Base.metadata.create_all(engine)
    _upgrade_products_table(engine)


def _upgrade_products_table(engine: Engine) -> None:
    """Add the barcode and market price columns to a products table created before they existed.

    `create_all` never alters existing tables, and the MVP has no migration tool.
    """
    columns = {column["name"] for column in inspect(engine).get_columns("products")}
    with engine.begin() as connection:
        if "barcode" not in columns:
            connection.execute(text("ALTER TABLE products ADD COLUMN barcode VARCHAR(14)"))
            connection.execute(text("CREATE UNIQUE INDEX uq_products_barcode ON products (barcode)"))
        if "market_price_minor" not in columns:
            connection.execute(
                text(
                    "ALTER TABLE products ADD COLUMN market_price_minor INTEGER "
                    "CONSTRAINT ck_products_market_price_minor_positive "
                    "CHECK (market_price_minor IS NULL OR market_price_minor > 0)"
                )
            )
