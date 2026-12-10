"""Pydantic schemas for sales and write-offs. Money is an integer in tiyn, quantities in units."""

from datetime import date, datetime
from typing import Annotated, Literal

from pydantic import AfterValidator, BaseModel, ConfigDict, Field

from app.models.movements import REASON_MAX_LENGTH
from app.schemas.catalog import MAX_DB_ID, PriceMinor
from app.schemas.inventory import MAX_QUANTITY
from app.schemas.text import reject_control_characters

MovementType = Literal["sale", "write_off"]

DEFAULT_WRITE_OFF_REASON = "expired"


def _clean_reason(value: str | None) -> str | None:
    """Trim and collapse whitespace; a blank reason means "no reason"."""
    if value is None:
        return None
    return " ".join(value.split()) or None


Quantity = Annotated[int, Field(strict=True, gt=0, le=MAX_QUANTITY)]
EntityId = Annotated[int, Field(strict=True, ge=1, le=MAX_DB_ID)]
Reason = Annotated[
    str | None,
    Field(max_length=REASON_MAX_LENGTH),
    AfterValidator(reject_control_characters),
    AfterValidator(_clean_reason),
]


class SaleCreate(BaseModel):
    """Sell units of a product. Omitted `unit_price_minor` means the product's current price."""

    model_config = ConfigDict(extra="forbid")

    product_id: EntityId
    quantity: Quantity
    unit_price_minor: PriceMinor | None = None


class WriteOffCreate(BaseModel):
    """Write off units of one batch. Omitted `quantity` means everything on hand."""

    model_config = ConfigDict(extra="forbid")

    batch_id: EntityId
    quantity: Quantity | None = None
    reason: Reason = DEFAULT_WRITE_OFF_REASON


class MovementRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    product_id: int
    product_sku: str
    product_name: str
    batch_id: int
    batch_code: str | None
    batch_expiration_date: date
    movement_type: MovementType
    quantity: int
    unit_price_minor: int | None
    unit_cost_minor: int
    # quantity * unit_price_minor for a sale, 0 for a write-off.
    revenue_minor: int
    # quantity * unit_cost_minor: cost of goods sold, or the loss of a write-off.
    cost_minor: int
    reason: str | None
    business_date: date
    created_at: datetime


class SaleRead(BaseModel):
    """A whole sale: totals plus one movement per batch it took units from (FEFO order)."""

    model_config = ConfigDict(from_attributes=True)

    product_id: int
    quantity: int
    unit_price_minor: int
    revenue_minor: int
    cost_minor: int
    movements: list[MovementRead]


class ExpiredWriteOffSummary(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    batches_count: int
    units_count: int
    loss_minor: int
    movements: list[MovementRead]
