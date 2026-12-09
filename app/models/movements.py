"""Inventory movements: units leaving stock through a sale or a write-off."""

from datetime import UTC, date, datetime

from sqlalchemy import CheckConstraint, ForeignKey, Index, String
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.database import Base, UTCDateTime
from app.models.catalog import Product
from app.models.inventory import Batch

MOVEMENT_TYPE_MAX_LENGTH = 16
REASON_MAX_LENGTH = 64


def _utc_now() -> datetime:
    return datetime.now(UTC)


class StockMovement(Base):
    """One batch's share of a sale or write-off.

    A sale that takes units from several batches is stored as one row per batch.
    `unit_cost_minor` is copied from the batch when the movement is recorded, so the
    cost of goods sold and write-off losses stay correct even if batch data changes later.
    """

    __tablename__ = "stock_movements"
    __table_args__ = (
        CheckConstraint("movement_type IN ('sale', 'write_off')", name="movement_type_valid"),
        CheckConstraint("quantity > 0", name="quantity_positive"),
        CheckConstraint("unit_cost_minor > 0", name="unit_cost_minor_positive"),
        CheckConstraint(
            "(movement_type = 'sale' AND unit_price_minor IS NOT NULL AND unit_price_minor > 0)"
            " OR (movement_type = 'write_off' AND (unit_price_minor IS NULL OR unit_price_minor = 0))",
            name="unit_price_matches_type",
        ),
        Index("ix_stock_movements_created_at", "created_at"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    product_id: Mapped[int] = mapped_column(ForeignKey("products.id", ondelete="RESTRICT"), index=True)
    batch_id: Mapped[int] = mapped_column(ForeignKey("batches.id", ondelete="RESTRICT"), index=True)
    movement_type: Mapped[str] = mapped_column(String(MOVEMENT_TYPE_MAX_LENGTH), index=True)
    quantity: Mapped[int]
    # Selling price per unit in tiyn; NULL for write-offs.
    unit_price_minor: Mapped[int | None] = mapped_column(default=None)
    # Purchase cost per unit in tiyn, copied from the batch at movement time.
    unit_cost_minor: Mapped[int]
    reason: Mapped[str | None] = mapped_column(String(REASON_MAX_LENGTH), default=None)
    # The business day ("today") the movement was recorded for; used for expiry checks.
    business_date: Mapped[date]
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=_utc_now)

    product: Mapped[Product] = relationship()
    batch: Mapped[Batch] = relationship()
