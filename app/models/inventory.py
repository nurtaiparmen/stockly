"""Inventory models: stock batches received for a product."""

from datetime import UTC, date, datetime

from sqlalchemy import CheckConstraint, ForeignKeyConstraint, Index, String, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.database import Base, MoneyMinor, UTCDateTime
from app.models.catalog import Product
from app.store_scope import StoreScoped

BATCH_CODE_MAX_LENGTH = 64


def _utc_now() -> datetime:
    return datetime.now(UTC)


class Batch(StoreScoped, Base):
    """One delivery of a product with a single expiration date.

    The expiry status (ok / warning / critical / expired) is deliberately NOT a column:
    it depends on today's date and is calculated on demand (see app/services/inventory.py).
    A batch belongs to the same store as its product (enforced by the composite foreign key).
    """

    __tablename__ = "batches"
    __table_args__ = (
        CheckConstraint("quantity_received > 0", name="quantity_received_positive"),
        CheckConstraint(
            "quantity_on_hand >= 0 AND quantity_on_hand <= quantity_received",
            name="quantity_on_hand_range",
        ),
        CheckConstraint("unit_cost_minor > 0", name="unit_cost_minor_positive"),
        CheckConstraint("expiration_date >= received_date", name="expiration_not_before_received"),
        ForeignKeyConstraint(
            ["store_id", "product_id"], ["products.store_id", "products.id"], ondelete="RESTRICT"
        ),
        # Target of the (store_id, batch_id) foreign key of stock movements.
        UniqueConstraint("store_id", "id", name="uq_batches_store_id_id"),
        Index("ix_batches_expiration_date", "expiration_date"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    product_id: Mapped[int] = mapped_column(index=True)
    batch_code: Mapped[str | None] = mapped_column(String(BATCH_CODE_MAX_LENGTH), default=None)
    received_date: Mapped[date]
    expiration_date: Mapped[date]
    quantity_received: Mapped[int]
    quantity_on_hand: Mapped[int]
    # Purchase (cost) price per unit, in tiyn.
    unit_cost_minor: Mapped[int] = mapped_column(MoneyMinor)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=_utc_now)

    product: Mapped[Product] = relationship()
