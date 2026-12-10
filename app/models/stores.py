"""Stores: every product, batch and stock movement belongs to exactly one store."""

from datetime import UTC, datetime

from sqlalchemy import String, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column, validates

from app.database import Base, UTCDateTime

STORE_NAME_MAX_LENGTH = 120
STORE_ADDRESS_MAX_LENGTH = 255

# Created at startup when the database has no stores yet; existing data is attached to it.
DEFAULT_STORE_NAME = "Демо-магазин"
DEFAULT_STORE_ADDRESS = ""


def _utc_now() -> datetime:
    return datetime.now(UTC)


class Store(Base):
    __tablename__ = "stores"
    __table_args__ = (UniqueConstraint("name_key", "address_key", name="uq_stores_name_address"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(STORE_NAME_MAX_LENGTH))
    address: Mapped[str] = mapped_column(String(STORE_ADDRESS_MAX_LENGTH), default="")
    # Case-folded copies: SQLite cannot compare Cyrillic case-insensitively on its own. Two stores
    # may share a name (a chain), but not the same name at the same address.
    name_key: Mapped[str] = mapped_column(String(STORE_NAME_MAX_LENGTH * 3))
    address_key: Mapped[str] = mapped_column(String(STORE_ADDRESS_MAX_LENGTH * 3), default="")
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=_utc_now)

    @validates("name")
    def _sync_name_key(self, _key: str, value: str) -> str:
        self.name_key = value.casefold()
        return value

    @validates("address")
    def _sync_address_key(self, _key: str, value: str) -> str:
        self.address_key = value.casefold()
        return value

    @property
    def label(self) -> str:
        """Name with the address, for lists where two stores may share a name."""
        return f"{self.name} — {self.address}" if self.address else self.name
