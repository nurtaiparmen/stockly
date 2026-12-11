"""Database engine, session factory and declarative base."""

from datetime import UTC, datetime

from sqlalchemy import BigInteger, DateTime, Engine, Integer, MetaData, create_engine, event, func, make_url, select
from sqlalchemy.exc import ArgumentError, IntegrityError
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


# Money in minor units (tiyn). PostgreSQL INTEGER is only 32 bits (about 21 million KZT) while the API
# accepts up to 10^11 tiyn, so money columns are BIGINT there. SQLite keeps its native INTEGER, so the
# SQLite schema is unchanged and existing database files need no upgrade.
MoneyMinor = BigInteger().with_variant(Integer(), "sqlite")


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


def normalize_database_url(database_url: str) -> str:
    """Trim the URL and turn the legacy `postgres://` scheme (Render, Heroku, Neon) into `postgresql://`."""
    url = database_url.strip()
    if url.startswith("postgres://"):
        url = "postgresql://" + url[len("postgres://") :]
    return url


def describe_database_url(database_url: str) -> str:
    """The URL with the password hidden: safe to print in logs and the seed output."""
    url = normalize_database_url(database_url)
    try:
        return make_url(url).render_as_string(hide_password=True)
    except ArgumentError:
        return "<unparsable database URL>"


def create_db_engine(database_url: str) -> Engine:
    """Engine for SQLite (local development, tests) or PostgreSQL (production, e.g. Neon)."""
    url = normalize_database_url(database_url)
    try:
        backend = make_url(url).get_backend_name()
    except ArgumentError as error:
        raise ValueError("Unsupported database URL: use sqlite:///... or postgresql://...") from error

    if backend == "sqlite":
        # SQLite needs check_same_thread=False because FastAPI runs sync endpoints in a thread pool.
        kwargs: dict = {"connect_args": {"check_same_thread": False}}
        if url in ("sqlite://", "sqlite:///:memory:"):
            # One shared connection, so an in-memory database survives across sessions (tests).
            kwargs["poolclass"] = StaticPool
        engine = create_engine(url, **kwargs)
        event.listen(engine, "connect", _enable_sqlite_foreign_keys)
        return engine

    if backend == "postgresql":
        # No connect_args: psycopg2 rejects SQLite's check_same_thread. Serverless Postgres (Neon) closes idle
        # connections, so check a pooled connection before use and recycle old ones.
        return create_engine(url, pool_pre_ping=True, pool_recycle=300)

    raise ValueError("Unsupported database URL: use sqlite:///... or postgresql://...")


def create_session_factory(engine: Engine) -> sessionmaker[Session]:
    return sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)


# Arbitrary constant: serializes schema setup when several app instances start at the same moment.
_SCHEMA_LOCK_ID = 7_274_001


def init_db(engine: Engine) -> None:
    """Create or upgrade the schema, and make sure at least one store exists."""
    # Import models so every table is registered on Base.metadata.
    import app.models  # noqa: F401
    from app.migrations import ensure_default_store, upgrade_schema

    if engine.dialect.name != "postgresql":
        _prepare_schema(engine, upgrade_schema, ensure_default_store)
        return
    # PostgreSQL: a transaction-level advisory lock (works through PgBouncer too) keeps two instances that
    # start together (a rolling deploy) from creating the tables at the same time.
    with engine.connect() as lock_connection:
        lock_connection.execute(select(func.pg_advisory_xact_lock(_SCHEMA_LOCK_ID)))
        try:
            _prepare_schema(engine, upgrade_schema, ensure_default_store)
        finally:
            lock_connection.rollback()


def _prepare_schema(engine: Engine, upgrade_schema, ensure_default_store) -> None:  # noqa: ANN001
    from app.migrations import add_store_login_columns

    upgrade_schema(engine)  # a single-store SQLite database becomes multi-store (existing rows -> default store)
    Base.metadata.create_all(engine)
    add_store_login_columns(engine)  # stores created before store sign-in get login / password_hash columns
    try:
        ensure_default_store(engine)
    except IntegrityError:
        pass  # another instance created the default store first
