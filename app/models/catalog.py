"""Catalog models: product categories and products."""

from sqlalchemy import CheckConstraint, ForeignKey, String
from sqlalchemy.orm import Mapped, mapped_column, relationship, validates

from app.database import Base

MAX_DISCOUNT_CAP_PERCENT = 90


class Category(Base):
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


class Product(Base):
    __tablename__ = "products"
    __table_args__ = (CheckConstraint("price_minor > 0", name="price_minor_positive"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    sku: Mapped[str] = mapped_column(String(64), unique=True)
    name: Mapped[str] = mapped_column(String(200))
    name_key: Mapped[str] = mapped_column(String(600))
    category_id: Mapped[int] = mapped_column(ForeignKey("categories.id", ondelete="RESTRICT"), index=True)
    price_minor: Mapped[int]
    is_active: Mapped[bool] = mapped_column(default=True)

    category: Mapped[Category] = relationship()

    @validates("name")
    def _sync_name_key(self, _key: str, value: str) -> str:
        self.name_key = value.casefold()
        return value
