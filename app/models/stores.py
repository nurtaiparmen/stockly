"""Stores: every product, batch and stock movement belongs to exactly one store."""

from datetime import UTC, datetime

from sqlalchemy import Index, String, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column, validates

from app.database import Base, UTCDateTime

STORE_NAME_MAX_LENGTH = 120
STORE_ADDRESS_MAX_LENGTH = 255
STORE_LOGIN_MIN_LENGTH = 3
STORE_LOGIN_MAX_LENGTH = 64
STORE_PASSWORD_HASH_MAX_LENGTH = 255

# Created at startup when the database has no stores yet; existing data is attached to it.
DEFAULT_STORE_NAME = "Демо-магазин"
DEFAULT_STORE_ADDRESS = ""


def _utc_now() -> datetime:
    return datetime.now(UTC)


class Store(Base):
    __tablename__ = "stores"
    __table_args__ = (
        UniqueConstraint("name_key", "address_key", name="uq_stores_name_address"),
        # A unique index rather than a constraint: it can be added to an existing table on both SQLite and
        # PostgreSQL (`CREATE UNIQUE INDEX IF NOT EXISTS`). NULLs (stores without a login) never collide.
        Index("uq_stores_login_key", "login_key", unique=True),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(STORE_NAME_MAX_LENGTH))
    address: Mapped[str] = mapped_column(String(STORE_ADDRESS_MAX_LENGTH), default="")
    # Case-folded copies: SQLite cannot compare Cyrillic case-insensitively on its own. Two stores
    # may share a name (a chain), but not the same name at the same address.
    name_key: Mapped[str] = mapped_column(String(STORE_NAME_MAX_LENGTH * 3))
    address_key: Mapped[str] = mapped_column(String(STORE_ADDRESS_MAX_LENGTH * 3), default="")
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=_utc_now)
    # Store sign-in (set by the owner). Both NULL = nobody can sign in as this store. Added after the
    # multi-store step, so they are the last columns (see `app/migrations.add_store_login_columns`).
    login: Mapped[str | None] = mapped_column(String(STORE_LOGIN_MAX_LENGTH), default=None)
    login_key: Mapped[str | None] = mapped_column(String(STORE_LOGIN_MAX_LENGTH * 3), default=None)
    password_hash: Mapped[str | None] = mapped_column(String(STORE_PASSWORD_HASH_MAX_LENGTH), default=None)

    @validates("name")
    def _sync_name_key(self, _key: str, value: str) -> str:
        self.name_key = value.casefold()
        return value

    @validates("address")
    def _sync_address_key(self, _key: str, value: str) -> str:
        self.address_key = value.casefold()
        return value

    @validates("login")
    def _sync_login_key(self, _key: str, value: str | None) -> str | None:
        self.login_key = value.casefold() if value is not None else None
        return value

    @property
    def can_sign_in(self) -> bool:
        return self.login is not None and self.password_hash is not None

    @property
    def label(self) -> str:
        """Name with the address, for lists where two stores may share a name."""
        return f"{self.name} — {self.address}" if self.address else self.name
