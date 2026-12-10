"""Catalog models: product categories and products."""

from sqlalchemy import CheckConstraint, ForeignKey, ForeignKeyConstraint, String, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column, relationship, validates

from app.database import Base, MoneyMinor
from app.store_scope import StoreScoped

MAX_DISCOUNT_CAP_PERCENT = 90
BARCODE_MIN_LENGTH = 8  # EAN-8
BARCODE_MAX_LENGTH = 14  # GTIN-14


class Category(Base):
    """Shared by all stores: a category only carries the discount policy, not any stock."""

    __tablename__ = "categories"
    __table_args__ = (
        CheckConstraint(
            f"max_discount_percent BETWEEN 0 AND {MAX_DISCOUNT_CAP_PERCENT}",
            name="max_discount_percent_range",
        ),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(100))
    # Case-folded name: SQLite cannot compare Cyrillic case-insensitively on its own.
    name_key: Mapped[str] = mapped_column(String(300), unique=True)
    max_discount_percent: Mapped[int]

    @validates("name")
    def _sync_name_key(self, _key: str, value: str) -> str:
        self.name_key = value.casefold()
        return value


class Product(StoreScoped, Base):
    """A product of one store. SKU and barcode are unique inside the store, not across stores."""

    __tablename__ = "products"
    __table_args__ = (
        CheckConstraint("price_minor > 0", name="price_minor_positive"),
        CheckConstraint(
            "market_price_minor IS NULL OR market_price_minor > 0",
            name="market_price_minor_positive",
        ),
        ForeignKeyConstraint(["store_id"], ["stores.id"], ondelete="RESTRICT"),
        UniqueConstraint("store_id", "sku", name="uq_products_store_sku"),
        UniqueConstraint("store_id", "barcode", name="uq_products_store_barcode"),
        # Target of the (store_id, product_id) foreign keys: a batch or movement can only point
        # at a product of its own store.
        UniqueConstraint("store_id", "id", name="uq_products_store_id_id"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    sku: Mapped[str] = mapped_column(String(64))
    name: Mapped[str] = mapped_column(String(200))
    name_key: Mapped[str] = mapped_column(String(600))
    category_id: Mapped[int] = mapped_column(ForeignKey("categories.id", ondelete="RESTRICT"), index=True)
    # Digits only (see schemas); several products may have no barcode at all.
    barcode: Mapped[str | None] = mapped_column(String(BARCODE_MAX_LENGTH), default=None)
    price_minor: Mapped[int] = mapped_column(MoneyMinor)
    # Reference (competitor) price around the store, in tiyn. Optional.
    market_price_minor: Mapped[int | None] = mapped_column(MoneyMinor, default=None)
    is_active: Mapped[bool] = mapped_column(default=True)

    category: Mapped[Category] = relationship()

    @validates("name")
    def _sync_name_key(self, _key: str, value: str) -> str:
        self.name_key = value.casefold()
        return value
