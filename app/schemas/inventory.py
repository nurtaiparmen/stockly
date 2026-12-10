"""Pydantic schemas for inventory batches. Money is an integer in tiyn, quantities in units."""

import re
from datetime import date, datetime
from typing import Annotated, Literal

from pydantic import (
    AfterValidator,
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    ValidationInfo,
    field_validator,
)
from pydantic_core import PydanticCustomError

from app.models.inventory import BATCH_CODE_MAX_LENGTH
from app.schemas.catalog import MAX_DB_ID, PriceMinor
from app.schemas.text import reject_control_characters

MAX_QUANTITY = 1_000_000

ExpiryStatus = Literal["expired", "critical", "warning", "ok"]

_ISO_DATE = re.compile(r"\d{4}-\d{2}-\d{2}")


def _parse_iso_date(value: object) -> date:
    """Accept a date or a 'YYYY-MM-DD' string only (no timestamps, no datetimes)."""
    if isinstance(value, datetime):
        raise ValueError("must be a date, not a datetime")
    if isinstance(value, date):
        return value
    if isinstance(value, str) and _ISO_DATE.fullmatch(value.strip()):
        return date.fromisoformat(value.strip())
    raise ValueError("must be a date in YYYY-MM-DD format")


def _clean_batch_code(value: str | None) -> str | None:
    """Trim and collapse whitespace; a blank code means "no code"."""
    if value is None:
        return None
    return " ".join(value.split()) or None


IsoDate = Annotated[date, BeforeValidator(_parse_iso_date)]
BatchCode = Annotated[
    str | None,
    Field(max_length=BATCH_CODE_MAX_LENGTH),
    AfterValidator(reject_control_characters),
    AfterValidator(_clean_batch_code),
]
QuantityReceived = Annotated[int, Field(strict=True, gt=0, le=MAX_QUANTITY)]
QuantityOnHand = Annotated[int, Field(strict=True, ge=0, le=MAX_QUANTITY)]
ProductId = Annotated[int, Field(strict=True, ge=1, le=MAX_DB_ID)]


class BatchCreate(BaseModel):
    """Receive a batch. Field order matters: later validators look at earlier fields."""

    model_config = ConfigDict(extra="forbid")

    product_id: ProductId
    batch_code: BatchCode = None
    received_date: IsoDate | None = None  # omitted -> today
    expiration_date: IsoDate
    quantity_received: QuantityReceived
    quantity_on_hand: QuantityOnHand | None = None  # omitted -> everything received
    unit_cost_minor: PriceMinor

    @field_validator("expiration_date")
    @classmethod
    def _not_before_received(cls, value: date, info: ValidationInfo) -> date:
        received = info.data.get("received_date")
        if received is not None and value < received:
            raise PydanticCustomError(
                "expiration_before_received", "expiration_date must not be earlier than received_date"
            )
        return value

    @field_validator("quantity_on_hand")
    @classmethod
    def _not_above_received(cls, value: int | None, info: ValidationInfo) -> int | None:
        received = info.data.get("quantity_received")
        if value is not None and received is not None and value > received:
            raise PydanticCustomError(
                "on_hand_above_received", "quantity_on_hand must not exceed quantity_received"
            )
        return value


class BatchRead(BaseModel):
    """A batch plus its expiry status as of the requested "today" (never stored)."""

    model_config = ConfigDict(from_attributes=True)

    id: int
    product_id: int
    product_sku: str
    product_name: str
    batch_code: str | None
    received_date: date
    expiration_date: date
    quantity_received: int
    quantity_on_hand: int
    unit_cost_minor: int
    created_at: datetime
    days_left: int
    expiry_status: ExpiryStatus
    is_red_alert: bool
